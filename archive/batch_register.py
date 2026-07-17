#!/usr/bin/env python3
"""ZenMux batch register: MoEmail + Camoufox login + Playwright reCAPTCHA + PAYG key + free model.

Usage:
  python batch_register.py --count 5 --workers 1
  python batch_register.py --count 10 --workers 2 --sleep 15

Env:
  ZENMUX_HTTP_PROXY   default http://ipp:...@127.0.0.1:31014
  MOEMAIL_KEY         default provided key
  DISPLAY             default :99
"""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import random
import re
import string
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path

from camoufox.async_api import AsyncCamoufox
from playwright.async_api import async_playwright

HERE = Path(__file__).resolve().parent
OUT = HERE
RAW = OUT / "out"
RAW.mkdir(parents=True, exist_ok=True)
ACCOUNTS = RAW / "accounts.jsonl"
KEYS = RAW / "keys.txt"
SUMMARY = RAW / "last_summary.json"
LOCK = RAW / ".batch.lock"

HTTP_PROXY = os.environ.get(
    "ZENMUX_HTTP_PROXY", "http://USER:PASS@127.0.0.1:31014"
)
MOEMAIL_KEY = os.environ.get("MOEMAIL_KEY", "YOUR_TEMP_MAIL_API_KEY")
MOEMAIL = "https://YOUR_TEMP_MAIL_API_BASE"
BASE = "https://zenmux.ai"
API_VER = "2026-04-20"
UA_CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
)
UA_FF = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) Gecko/20100101 Firefox/128.0"
RECAPTCHA_SITEKEY = "6LdN_REsAAAAAKSlH2k4VNXoCT-Fi1bv_Ufaf86t"
FREE_MODELS = [
    "stepfun/step-3.7-flash-free",
    "z-ai/glm-4.7-flash-free",
    "x-ai/grok-4.5-free",
    "z-ai/glm-4.6v-flash-free",
]
# prefer less-used domains first; rotate randomly per attempt
DOMAINS_DEFAULT = [
    "cardinalize.me",
    "educations.me",
    "ordinalize.me",
    "turn.email",
    "zyzy.dev",
    "zmaster.dev",
    "juanle.me",
    "11408.me",
    "9527.email",
    "ordinal.page",
    "fofa.dev",
    "inkfold.dev",
]


# serialize Camoufox launches (parallel instances often blank-page)
CAMOUFOX_LOCK = asyncio.Lock()


def log(**kw):
    kw["ts"] = round(time.time(), 2)
    print(json.dumps(kw, ensure_ascii=False)[:1000], flush=True)


def parse_proxy(url: str) -> dict:
    u = urllib.parse.urlparse(url)
    return {
        "server": f"http://{u.hostname}:{u.port}",
        "username": urllib.parse.unquote(u.username or ""),
        "password": urllib.parse.unquote(u.password or ""),
    }


def proxy_dict_playwright() -> dict:
    u = urllib.parse.urlparse(HTTP_PROXY)
    return {
        "server": f"http://{u.hostname}:{u.port}",
        "username": urllib.parse.unquote(u.username or ""),
        "password": urllib.parse.unquote(u.password or ""),
    }


def moemail(method: str, path: str, data: dict | None = None):
    headers = {
        "X-API-Key": MOEMAIL_KEY,
        "User-Agent": UA_CHROME,
        "Accept": "application/json",
    }
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(MOEMAIL + path, data=body, headers=headers, method=method)
    last = None
    for use_proxy in (False, True):
        try:
            if use_proxy:
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({"http": HTTP_PROXY, "https": HTTP_PROXY})
                )
                with opener.open(req, timeout=45) as r:
                    return json.loads(r.read().decode())
            with urllib.request.urlopen(req, timeout=45) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            last = e
    raise last  # type: ignore


def live_domains() -> list[str]:
    try:
        cfg = moemail("GET", "/api/config")
        ds = cfg.get("emailDomains") or []
        if isinstance(ds, str):
            ds = [x.strip() for x in ds.split(",") if x.strip()]
        if ds:
            # shuffle but keep preferred order bias
            pref = [d for d in DOMAINS_DEFAULT if d in ds]
            rest = [d for d in ds if d not in pref]
            random.shuffle(rest)
            return pref + rest
    except Exception as e:
        log(t="domains_err", e=str(e)[:100])
    d = list(DOMAINS_DEFAULT)
    random.shuffle(d)
    return d


def create_mailbox(domains: list[str] | None = None) -> tuple[str, str, str]:
    domains = domains or live_domains()
    name = "zx" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    last = None
    # try up to all domains
    for domain in domains:
        try:
            data = moemail(
                "POST",
                "/api/emails/generate",
                {"name": name, "domain": domain, "expiryTime": 3600000},
            )
            if data.get("email") and data.get("id"):
                return data["email"], data["id"], domain
            last = data
        except Exception as e:
            last = str(e)
    raise RuntimeError(f"mailbox failed: {last}")


def delete_mailbox(mid: str):
    try:
        moemail("DELETE", f"/api/emails/{mid}")
    except Exception:
        pass


def poll_code(mid: str, timeout_s: int = 60) -> str:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        data = moemail("GET", f"/api/emails/{mid}")
        msgs = data.get("messages") or []

        def k(m):
            return m.get("sent_at") or m.get("received_at") or 0

        for m in sorted(msgs, key=k, reverse=True):
            blob = " ".join(str(m.get(x) or "") for x in ("subject", "text", "html", "body"))
            codes = re.findall(r"\b(\d{6})\b", blob)
            if codes:
                return codes[0]
        time.sleep(2)
    raise TimeoutError("otp timeout")


def extract_key(text: str) -> str | None:
    m = re.search(r"(sk-(?:ai|ss|mg)-[A-Za-z0-9_\-]{10,})", text or "")
    return m.group(1) if m else None


def offline(method: str, path: str, cookies: dict, data: dict | None = None, timeout: int = 60):
    ctoken = cookies.get("ctoken") or ""
    url = BASE + path
    if ctoken:
        url += ("&" if "?" in url else "?") + "ctoken=" + urllib.parse.quote(ctoken)
    headers = {
        "User-Agent": UA_FF,
        "Accept": "application/json",
        "Origin": BASE,
        "Referer": BASE + "/",
        "x-api-version": API_VER,
        "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items()),
    }
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": HTTP_PROXY, "https": HTTP_PROXY})
    )
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except Exception as e:
        raw = e.read().decode("utf-8", "replace") if hasattr(e, "read") else str(e)
        return getattr(e, "code", None), raw


def call_free_model(key: str) -> dict:
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": HTTP_PROXY, "https": HTTP_PROXY})
    )
    last = {}
    for model in FREE_MODELS[:2]:  # only first two for speed
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": "pong"}],
            "max_tokens": 16,
            "temperature": 0,
        }
        req = urllib.request.Request(
            BASE + "/api/v1/chat/completions",
            data=json.dumps(payload).encode(),
            method="POST",
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "User-Agent": UA_FF,
            },
        )
        try:
            with opener.open(req, timeout=35) as r:
                body = r.read().decode()
                d = json.loads(body)
                msg = ((d.get("choices") or [{}])[0].get("message") or {})
                content = msg.get("content") or ""
                ok = r.status == 200  # 200 is enough for probe
                return {
                    "ok": ok,
                    "model": model,
                    "status": r.status,
                    "content": content[:200],
                    "body": body[:800],
                }
        except Exception as e:
            body = e.read().decode() if hasattr(e, "read") else str(e)
            last = {
                "ok": False,
                "model": model,
                "status": getattr(e, "code", None),
                "body": body[:300],
            }
    return last


_VOSK_MODEL = None

def _vosk_model():
    global _VOSK_MODEL
    if _VOSK_MODEL is None:
        from vosk import Model
        _VOSK_MODEL = Model("./models/vosk-model-small")
    return _VOSK_MODEL


def asr_candidates(path: str, use_whisper: bool = False) -> list[str]:
    """Fast path: vosk only. Whisper optional fallback (slow cold start)."""
    cands: list[str] = []
    try:
        wav = path + ".wav"
        subprocess.check_call(
            ["ffmpeg", "-y", "-i", path, "-ac", "1", "-ar", "16000", wav],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        from vosk import KaldiRecognizer
        wf = wave.open(wav, "rb")
        rec = KaldiRecognizer(_vosk_model(), wf.getframerate())
        parts = []
        while True:
            data = wf.readframes(4000)
            if not data:
                break
            if rec.AcceptWaveform(data):
                parts.append(json.loads(rec.Result()).get("text", ""))
        parts.append(json.loads(rec.FinalResult()).get("text", ""))
        text = " ".join(p for p in parts if p).strip().lower()
        text = re.sub(r"[^a-z0-9\s]", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        if text:
            cands.append(text)
            # also no-space variant
            ns = text.replace(" ", "")
            if ns and ns not in cands:
                cands.append(ns)
    except Exception as e:
        log(t="vosk_err", e=str(e)[:80])
    if use_whisper or not cands:
        try:
            import whisper
            model = whisper.load_model("tiny")
            r = model.transcribe(path, language="en")
            text = (r.get("text") or "").strip().lower()
            text = re.sub(r"[^a-z0-9\s]", " ", text)
            text = re.sub(r"\s+", " ", text).strip()
            if text and text not in cands:
                cands.append(text)
        except Exception as e:
            log(t="whisper_err", e=str(e)[:80])
    out = []
    for c in cands:
        if c and c not in out:
            out.append(c)
    return out


def append_account(rec: dict):
    with open(LOCK, "a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            with open(ACCOUNTS, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if rec.get("ok") and rec.get("key"):
                with open(KEYS, "a", encoding="utf-8") as f:
                    f.write(rec["key"] + "\n")
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


async def wait_turnstile(page, timeout_s: int = 35) -> str | None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        tok = await page.evaluate(
            """() => {
              const el=document.querySelector('[name=cf-turnstile-response]');
              if (el && el.value && el.value.length>20) return el.value;
              // some widgets stash token elsewhere
              if (window.__cf_ts && String(window.__cf_ts).length>20) return window.__cf_ts;
              return null;
            }"""
        )
        if tok:
            return tok
        for f in page.frames:
            if "challenges.cloudflare.com" in (f.url or ""):
                try:
                    box = await f.locator("body").bounding_box()
                    if box:
                        await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
                except Exception:
                    pass
        await page.wait_for_timeout(250)
    return None


async def phase1_login(email: str, mid: str) -> tuple[dict, dict]:
    """Camoufox login -> cookies + user info. Close ASAP after verify."""
    proxy = parse_proxy(HTTP_PROXY)
    nets: list[dict] = []
    cookies_box: dict = {"cookies": {}, "udata": {}}
    await CAMOUFOX_LOCK.acquire()
    try:
        browser_cm = AsyncCamoufox(
            headless="virtual",
            humanize=False,  # speed: no human delay
            os="windows",
            geoip=True,
            proxy=proxy,
            window=(1280, 800),
        )
        browser = await browser_cm.__aenter__()
    finally:
        CAMOUFOX_LOCK.release()
    try:
        page = await browser.new_page(no_viewport=True)
        page.set_default_timeout(35000)
        await page.add_init_script(
            """
            window.addEventListener('error', e=>{try{e.preventDefault();e.stopImmediatePropagation()}catch(_){}}, true);
            window.addEventListener('unhandledrejection', e=>{try{e.preventDefault();e.stopImmediatePropagation()}catch(_){}}, true);
            Object.defineProperty(window,'confetti',{configurable:true,writable:true,value:function(){}});
            window.confetti = function(){};
            // Force source=web on email code send (and verify)
            const _fetch = window.fetch.bind(window);
            window.fetch = async (input, init={}) => {
              try {
                const url = (typeof input === 'string') ? input : (input && input.url) || '';
                const method = ((init && init.method) || (input && input.method) || 'GET').toUpperCase();
                if (method==='POST' && (url.includes('/api/login/email/code/send') || url.includes('/api/login/email/code/verify'))) {
                  let obj = {};
                  const body = init && init.body;
                  if (typeof body === 'string') {
                    try { obj = JSON.parse(body || '{}'); } catch(e) { obj = {}; }
                  } else if (body && typeof body === 'object') {
                    try { obj = JSON.parse(JSON.stringify(body)); } catch(e) { obj = {}; }
                  }
                  if (!obj.source) obj.source = 'web';
                  if (!obj.ctoken) {
                    const m = document.cookie.match(/(?:^|; )ctoken=([^;]+)/);
                    if (m) obj.ctoken = decodeURIComponent(m[1]);
                  }
                  init = Object.assign({}, init || {}, {
                    method: 'POST',
                    body: JSON.stringify(obj),
                    headers: Object.assign({}, (init && init.headers) || {}, {'Content-Type':'application/json'})
                  });
                }
              } catch(e) {}
              return _fetch(input, init);
            };
            // also patch XHR
            const _open = XMLHttpRequest.prototype.open;
            const _send = XMLHttpRequest.prototype.send;
            XMLHttpRequest.prototype.open = function(m,u){ this.__m=m; this.__u=u; return _open.apply(this, arguments); };
            XMLHttpRequest.prototype.send = function(body){
              try {
                if ((this.__m||'').toUpperCase()==='POST' && String(this.__u||'').includes('/api/login/email/code/send')) {
                  let obj={}; try{obj=JSON.parse(body||'{}')}catch(e){obj={}}
                  if(!obj.source) obj.source='web';
                  body=JSON.stringify(obj);
                  this.setRequestHeader('Content-Type','application/json');
                }
              } catch(e) {}
              return _send.call(this, body);
            };
            """
        )

        async def on_response(resp):
            try:
                if any(k in resp.url for k in ("code/send", "code/verify", "user/info")):
                    body = ""
                    try:
                        body = await resp.text()
                    except Exception:
                        pass
                    nets.append({"url": resp.url, "st": resp.status, "body": body[:1200]})
                    # snapshot cookies ASAP on successful verify / user info
                    if resp.status == 200 and ("code/verify" in resp.url or "user/info" in resp.url):
                        try:
                            cookies_box["cookies"] = {
                                c["name"]: c["value"] for c in await page.context.cookies()
                            }
                            if "user/info" in resp.url:
                                try:
                                    cookies_box["udata"] = json.loads(body).get("data") or {}
                                except Exception:
                                    pass
                        except Exception:
                            pass
            except Exception:
                pass

        page.on("response", on_response)

        # route-level guarantee: email code send always has source+token shape
        async def _force_source(route, request):
            try:
                if request.method.upper() == "POST" and "/api/login/email/code/send" in request.url:
                    body = request.post_data or "{}"
                    try:
                        obj = json.loads(body)
                    except Exception:
                        obj = {}
                    if not obj.get("source"):
                        obj["source"] = "web"
                    # keep existing token fields
                    await route.continue_(post_data=json.dumps(obj), headers={**request.headers, "content-type": "application/json"})
                    return
            except Exception:
                pass
            await route.continue_()
        await page.route("**/api/login/email/code/**", _force_source)

        # source query helps frontend too
        await page.goto(f"{BASE}/login?source=web", wait_until="domcontentloaded")
        # wait for method buttons to render
        for _ in range(20):
            txt = await page.evaluate("() => (document.body && document.body.innerText) || ''")
            if "Email" in txt or "Correo" in txt or "email" in txt.lower():
                break
            await page.wait_for_timeout(150)
        await page.wait_for_timeout(300)

        # email method: class may change; prefer text + nth fallback
        clicked_email = False
        # 1) JS click by text content (most robust across locales)
        try:
            clicked_email = await page.evaluate(
                """() => {
                  const btns = [...document.querySelectorAll('button')];
                  const hit = btns.find(b => /email|correo|邮箱/i.test((b.innerText||'') + ' ' + (b.className||'')));
                  if (!hit) return false;
                  // prefer the method button containing Email, not invite etc
                  const methods = btns.filter(b => /continue with email|continuar con email|email|correo|邮箱/i.test(b.innerText||''));
                  const el = methods[methods.length-1] || hit;
                  el.click();
                  return true;
                }"""
            )
            if clicked_email:
                log(t="email_method", sel="js-text")
        except Exception as e:
            log(t="email_js_err", e=str(e)[:80])

        if not clicked_email:
            for sel in [
                'button.emailMethod-7IbOUqfl',
                'button:has-text("Continue with Email")',
                'button:has-text("Continuar con Email")',
                'button:has-text("with Email")',
                'button:has-text("Email")',
            ]:
                try:
                    loc = page.locator(sel)
                    if await loc.count():
                        await loc.first.click(force=True, timeout=4000)
                        clicked_email = True
                        log(t="email_method", sel=sel)
                        break
                except Exception as e:
                    log(t="email_method_err", sel=sel, e=str(e)[:80])

        if not clicked_email:
            # third method button is email in current UI
            for cls in ("button.methodButton-e3IB1W41", "button.methodButton", "div.methodList button", "button"):
                btns = page.locator(cls)
                n = await btns.count()
                if n >= 3:
                    try:
                        # find by text among first few
                        for i in range(min(n, 6)):
                            t = (await btns.nth(i).inner_text()).lower()
                            if "email" in t or "correo" in t:
                                await btns.nth(i).click(force=True, timeout=4000)
                                clicked_email = True
                                log(t="email_method", sel=f"{cls}[{i}]")
                                break
                        if not clicked_email and n >= 3:
                            await btns.nth(2).click(force=True, timeout=4000)
                            clicked_email = True
                            log(t="email_method", sel=f"{cls}.nth(2)")
                    except Exception as e:
                        log(t="email_nth_err", e=str(e)[:80])
                if clicked_email:
                    break

        if not clicked_email:
            snap = await page.evaluate(
                """() => ({
                  url: location.href,
                  text: (document.body.innerText||'').slice(0,250),
                  btns: [...document.querySelectorAll('button')].map(b=>(b.innerText||'').trim()).slice(0,10)
                })"""
            )
            raise RuntimeError(f"cannot open email login method: {snap}")

        # input is type=text id=email placeholder "Enter your email"
        email_sel = 'input#email, input[placeholder*="email" i], input[placeholder*="correo" i]'
        await page.wait_for_selector(email_sel, timeout=20000)
        await page.fill(email_sel, email)
        await page.wait_for_timeout(500)

        ts = await wait_turnstile(page, 30)
        if not ts:
            raise RuntimeError("login turnstile timeout")

        sent = False
        for sel in [
            'button:has-text("Send Email")',
            'button:has-text("Enviar Correo")',
            'button:has-text("发送")',
            'button:has-text("Send")',
            'button[type="submit"]',
        ]:
            loc = page.locator(sel)
            if await loc.count() and not await loc.first.is_disabled():
                await loc.first.click(timeout=3000)
                sent = True
                log(t="send", sel=sel)
                break
        if not sent:
            await page.keyboard.press("Enter")

        # wait send success network; offline fallback with forced source
        send_ok = False
        for _ in range(40):
            if any("code/send" in n["url"] and n["st"] == 200 for n in nets):
                log(t="send_ok")
                send_ok = True
                break
            bad = [n for n in nets if "code/send" in n["url"] and n["st"] not in (200, 0, None)]
            if bad:
                log(t="send_bad", st=bad[-1].get("st"), body=(bad[-1].get("body") or "")[:160])
                break
            await page.wait_for_timeout(250)
        if not send_ok:
            cookies_tmp = {c["name"]: c["value"] for c in await page.context.cookies()}
            # backend expects token (turnstile) + source
            st, raw = offline(
                "POST",
                "/api/login/email/code/send",
                cookies_tmp,
                {"email": email, "source": "web", "token": ts},
                timeout=30,
            )
            if st != 200:
                st, raw = offline(
                    "POST",
                    "/api/login/email/code/send",
                    cookies_tmp,
                    {"email": email, "source": "web", "cfTurnstileToken": ts, "token": ts},
                    timeout=30,
                )
            log(t="send_offline", st=st, body=raw[:200])
            if st != 200:
                raise RuntimeError(f"send failed: {st} {raw[:160]}")
            send_ok = True
            log(t="send_ok")

        # wait UI transition to code step (antd may keep #code in DOM but hidden until then)
        for _ in range(40):
            ready = await page.evaluate(
                """() => {
                  const el=document.querySelector('input#code');
                  if (!el) return false;
                  // visible self or wrapped ant input
                  const r=el.getBoundingClientRect();
                  if (r.width>0 && r.height>0) return true;
                  // any visible text input that is not email/invite
                  return [...document.querySelectorAll('input')].some(i=>{
                    if (i.id==='email'||i.id==='inviteCode'||i.type==='hidden') return false;
                    const br=i.getBoundingClientRect(); return br.width>0 && br.height>0 && i.offsetParent!==null;
                  });
                }"""
            )
            if ready:
                break
            await page.wait_for_timeout(250)

        code = await asyncio.to_thread(poll_code, mid, 60)
        filled = await page.evaluate(
            """(code) => {
              function setNative(el, val){
                const proto = window.HTMLInputElement.prototype;
                const desc = Object.getOwnPropertyDescriptor(proto, 'value');
                if (desc && desc.set) desc.set.call(el, val); else el.value = val;
                el.dispatchEvent(new Event('input', {bubbles:true}));
                el.dispatchEvent(new Event('change', {bubbles:true}));
              }
              // prefer #code even if css-hidden
              let el = document.querySelector('input#code');
              if (el) { setNative(el, code); return {ok:true, via:'#code', value:el.value}; }
              const candidates = [...document.querySelectorAll('input')].filter(i => {
                if (i.type==='hidden') return false;
                if (i.id==='email' || i.id==='inviteCode') return false;
                if ((i.name||'').includes('turnstile')) return false;
                const br=i.getBoundingClientRect();
                return br.width>0 && br.height>0;
              });
              if (candidates[0]) {
                setNative(candidates[0], code);
                return {ok:true, via:'visible', id:candidates[0].id, value:candidates[0].value};
              }
              return {ok:false};
            }""",
            code,
        )
        log(t="code_fill", filled=filled)
        if not (filled or {}).get("ok"):
            # last resort: type into focused visible field
            try:
                await page.keyboard.type(code, delay=40)
                filled = {"ok": True, "via": "keyboard"}
            except Exception:
                dump = await page.evaluate(
                    """() => [...document.querySelectorAll('input')].map(i=>({id:i.id,name:i.name,type:i.type,ph:i.placeholder,vis:!!(i.offsetParent),w:i.getBoundingClientRect().width}))"""
                )
                raise RuntimeError(f"code input missing: {dump}")
        try:
            if await page.locator("input#code").count():
                await page.locator("input#code").fill(code, force=True, timeout=3000)
        except Exception:
            pass
        await page.wait_for_timeout(200)
        for sel in [
            'button:has-text("Verify")',
            'button:has-text("Continue")',
            'button:has-text("Sign")',
            'button[type="submit"]',
            "button.ant-btn-primary",
        ]:
            try:
                loc = page.locator(sel)
                if not await loc.count():
                    continue
                txt = (await loc.first.inner_text()).lower()
                if any(x in txt for x in ("google", "github", "send", "email", "correo", "invite")):
                    continue
                await loc.first.click(timeout=2000)
                break
            except Exception:
                pass

        udata: dict = {}
        cookies: dict = {}
        for _ in range(60):
            if any("code/verify" in n["url"] and n["st"] == 200 for n in nets):
                # prefer snapshot captured in response handler (survives later crash)
                cookies = dict(cookies_box.get("cookies") or {})
                udata = dict(cookies_box.get("udata") or {})
                if not cookies.get("sessionId"):
                    try:
                        cookies = {c["name"]: c["value"] for c in await page.context.cookies()}
                    except Exception as e:
                        log(t="cookie_snap_err", e=str(e)[:100])
                for n in nets:
                    if "user/info" in n["url"] and n["st"] == 200:
                        try:
                            udata = json.loads(n["body"]).get("data") or udata
                        except Exception:
                            pass
                if not udata and cookies.get("sessionId"):
                    st, raw = offline("GET", "/api/user/info", cookies)
                    try:
                        udata = json.loads(raw).get("data") or {}
                    except Exception:
                        pass
                if cookies.get("sessionId"):
                    return cookies, udata
            # also accept response-handler snapshot alone
            if (cookies_box.get("cookies") or {}).get("sessionId") and any(
                "code/verify" in n["url"] and n["st"] == 200 for n in nets
            ):
                return dict(cookies_box["cookies"]), dict(cookies_box.get("udata") or {})
            await page.wait_for_timeout(200)
        cookies = dict(cookies_box.get("cookies") or {})
        if not cookies.get("sessionId"):
            try:
                cookies = {c["name"]: c["value"] for c in await page.context.cookies()}
            except Exception:
                pass
        if not cookies.get("sessionId"):
            raise RuntimeError("login verify timeout / no session")
        st, raw = offline("GET", "/api/user/info", cookies)
        try:
            udata = json.loads(raw).get("data") or {}
        except Exception:
            pass
        return cookies, udata
    finally:
        try:
            await browser_cm.__aexit__(None, None, None)
        except Exception as e:
            log(t="camoufox_close_err", e=str(e)[:100])


async def solve_recaptcha_pw(page) -> bool:
    """Return True only after recaptcha token path or clear off-verify success signal.

    IMPORTANT: do NOT treat mere URL change as success; caller re-checks needVerify.
    SPA may bounce /verify -> / when user state is still hydrating; force back to /verify.
    """
    async def ensure_verify_url():
        if "/verify" not in page.url:
            await page.goto(f"{BASE}/verify?method=unknown", wait_until="domcontentloaded")
            await page.wait_for_timeout(800)

    await ensure_verify_url()
    await page.wait_for_timeout(600)

    # wait until anchor frame is actually available in page.frames
    anchor = None
    box = None
    for i in range(36):
        await ensure_verify_url()
        st = await page.evaluate(
            """() => ({
              g: typeof window.grecaptcha,
              ifr: [...document.querySelectorAll('iframe')].map(f=>f.src),
              text: (document.body.innerText||'').slice(0,120),
              url: location.href
            })"""
        )
        if i % 5 == 0:
            log(
                t="rc_wait",
                i=i,
                g=st.get("g"),
                ifr=len(st.get("ifr") or []),
                frames=len(page.frames),
                text=(st.get("text") or "")[:60],
                url=(st.get("url") or "")[:70],
            )
        anchor = None
        for f in page.frames:
            if "api2/anchor" in (f.url or ""):
                anchor = f
                break
        if anchor:
            try:
                box = await anchor.locator("body").bounding_box()
            except Exception:
                box = None
            if box:
                break
        # soft reload if stuck loading too long
        if i in (20, 40, 60) and (
            "Loading verification" in (st.get("text") or "") or not st.get("ifr")
        ):
            await page.goto(f"{BASE}/verify?method=unknown", wait_until="domcontentloaded")
            await page.wait_for_timeout(800)
        await page.wait_for_timeout(200)
    if not anchor or not box:
        log(t="rc_no_widget", url=page.url, frames=[(f.url or "")[:80] for f in page.frames])
        return False
    box = await anchor.locator("body").bounding_box()
    if box:
        await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
        await page.wait_for_timeout(500)
        await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
    await page.wait_for_timeout(700)

    # already solved?
    async def token_present() -> str | None:
        return await page.evaluate(
            """() => {
              if (window.__rcToken) return window.__rcToken;
              const el=document.querySelector('#g-recaptcha-response, textarea[name="g-recaptcha-response"]');
              return el && el.value && el.value.length>40 ? el.value : null;
            }"""
        )

    tok = await token_present()
    if tok:
        ok = await submit_rc_token(page, tok)
        return ok

    # bframe
    bframe = None
    for _ in range(25):
        for f in page.frames:
            if "api2/bframe" in (f.url or ""):
                bframe = f
                break
        if bframe:
            break
        if box:
            await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
        await page.wait_for_timeout(250)
    if not bframe:
        # checkbox-only success sometimes navigates away
        if "/verify" not in page.url:
            return True
        return False

    await bframe.evaluate(
        """() => {
          const el=document.querySelector('#recaptcha-audio-button,.rc-button-audio,button[title*="audio" i]');
          if (el) el.click();
        }"""
    )
    await page.wait_for_timeout(700)

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": HTTP_PROXY, "https": HTTP_PROXY})
    )
    audio_path = str(RAW / f"rc_{int(time.time())}_{random.randint(1000,9999)}.mp3")

    async def get_src():
        try:
            return await bframe.evaluate(
                """() => {
                  const a=document.querySelector('audio');
                  if (a && a.src) return a.src;
                  const l=document.querySelector('.rc-audiochallenge-tdownload-link,a[href*="payload"]');
                  return l ? l.href : null;
                }"""
            )
        except Exception:
            return None

    async def try_submit_answer(ans: str) -> bool:
        try:
            await bframe.evaluate(
                """(a) => {
                  const inp=document.querySelector('#audio-response');
                  if(!inp) return false;
                  inp.focus(); inp.value=a;
                  inp.dispatchEvent(new Event('input',{bubbles:true}));
                  inp.dispatchEvent(new Event('change',{bubbles:true}));
                  const btn=document.querySelector('#recaptcha-verify-button');
                  if(btn) btn.click();
                  return true;
                }""",
                ans,
            )
        except Exception as e:
            # frame often detaches on success
            log(t="submit_frame_err", e=str(e)[:80])
        await page.wait_for_timeout(1000)
        # success signals
        if "/verify" not in page.url:
            return True
        tok = await token_present()
        if tok:
            return await submit_rc_token(page, tok)
        # check user info via page
        try:
            info = await page.evaluate(
                """async () => {
                  const r=await fetch('/api/user/info',{credentials:'include'});
                  return await r.json();
                }"""
            )
            need = ((info or {}).get("data") or {}).get("needVerify")
            if need is False:
                return True
        except Exception:
            pass
        return False

    for rnd in range(6):
        src = await get_src()
        if not src:
            try:
                await bframe.evaluate(
                    "() => { const el=document.querySelector('#recaptcha-audio-button,.rc-button-audio'); if(el) el.click(); }"
                )
            except Exception:
                # detached?
                if "/verify" not in page.url:
                    return True
            await page.wait_for_timeout(1200)
            src = await get_src()
        log(t="rc_src", rnd=rnd, has=bool(src))
        if not src:
            if "/verify" not in page.url:
                return True
            continue
        try:
            req = urllib.request.Request(
                src, headers={"User-Agent": UA_FF, "Referer": "https://www.recaptcha.net/"}
            )
            with opener.open(req, timeout=60) as r:
                open(audio_path, "wb").write(r.read())
        except Exception as e:
            log(t="audio_dl_err", e=str(e)[:100])
            continue
        answers = await asyncio.to_thread(asr_candidates, audio_path, False)
        log(t="rc_ans", answers=answers)
        for ans in answers:
            if await try_submit_answer(ans):
                return True
        try:
            await bframe.evaluate(
                "() => { const b=document.querySelector('#recaptcha-reload-button,.rc-button-reload'); if(b) b.click(); }"
            )
        except Exception:
            if "/verify" not in page.url:
                return True
        await page.wait_for_timeout(600)
    return False


async def submit_rc_token(page, token: str) -> bool:
    try:
        res = await page.evaluate(
            """async (token) => {
              const r=await fetch('/api/login/recaptcha/verification',{
                method:'POST', credentials:'include',
                headers:{'Content-Type':'application/json'},
                body: JSON.stringify({token})
              });
              const body=await r.text();
              return {st:r.status, body};
            }""",
            token,
        )
        log(t="rc_submit", res=str(res)[:250])
    except Exception as e:
        log(t="rc_submit_err", e=str(e)[:120])
        return "/verify" not in page.url
    await page.wait_for_timeout(1000)
    try:
        info = await page.evaluate(
            """async () => {
              const r=await fetch('/api/user/info',{credentials:'include'});
              return await r.json();
            }"""
        )
        need = ((info or {}).get("data") or {}).get("needVerify")
        log(t="rc_user", needVerify=need)
        return need is False
    except Exception:
        return "/verify" not in page.url


async def phase2_key(cookies: dict, udata: dict, mint_task: "asyncio.Task|None" = None, skip_chat: bool = False) -> tuple[str, dict, dict]:
    """Playwright Firefox: recaptcha if needed, create key, return key/chat/user."""
    async with async_playwright() as p:
        browser = await p.firefox.launch(headless=True)
        context = await browser.new_context(
            proxy=proxy_dict_playwright(),
            user_agent=UA_FF,
            viewport={"width": 1280, "height": 900},
        )
        await context.add_cookies(
            [{"name": k, "value": v, "domain": ".zenmux.ai", "path": "/"} for k, v in cookies.items()]
        )
        page = await context.new_page()
        page.set_default_timeout(45000)
        await page.add_init_script(
            """
            window.addEventListener('error', e=>{try{e.preventDefault();e.stopImmediatePropagation()}catch(_){}}, true);
            window.addEventListener('unhandledrejection', e=>{try{e.preventDefault();e.stopImmediatePropagation()}catch(_){}}, true);
            Object.defineProperty(window,'confetti',{configurable:true,writable:true,value:function(){}});
            """
        )
        try:
            st, raw = offline("GET", "/api/user/info", cookies, timeout=25)
            try:
                udata = json.loads(raw).get("data") or udata
            except Exception:
                pass
            log(
                t="p2_user",
                needVerify=udata.get("needVerify"),
                wl=udata.get("inWhiteList"),
                email=udata.get("email"),
            )

            if udata.get("needVerify") is not False:
                ok = False
                for i in range(3):  # max 3 recaptcha attempts
                    log(t="rc_try", n=i + 1)
                    try:
                        ok = await solve_recaptcha_pw(page)
                    except Exception as e:
                        log(t="rc_ex", e=str(e)[:160])
                        ok = False
                    cookies = {c["name"]: c["value"] for c in await context.cookies()}
                    st, raw = offline("GET", "/api/user/info", cookies, timeout=25)
                    try:
                        udata = json.loads(raw).get("data") or udata
                    except Exception:
                        pass
                    log(
                        t="rc_check",
                        ok_solve=ok,
                        needVerify=udata.get("needVerify"),
                        wl=udata.get("inWhiteList"),
                    )
                    if udata.get("needVerify") is False or udata.get("inWhiteList") is True:
                        ok = True
                        break
                if udata.get("needVerify") is True and udata.get("inWhiteList") is not True:
                    raise RuntimeError("recaptcha/whitelist not cleared")

            cookies = {c["name"]: c["value"] for c in await context.cookies()}
            try:
                await browser.close()
            except Exception:
                pass
            key, chat, udata = await create_key_fast(cookies, udata, mint_task=mint_task, skip_chat=skip_chat)
            return key, chat, udata
        finally:
            try:
                await browser.close()
            except Exception:
                pass


async def mint_login_turnstile_token() -> str:
    """Solve native login-page Turnstile in CLEAN Camoufox session (Playwright often has empty iframe)."""
    proxy = parse_proxy(HTTP_PROXY)
    await CAMOUFOX_LOCK.acquire()
    try:
        browser_cm = AsyncCamoufox(
            headless="virtual",
            humanize=False,
            os="windows",
            geoip=True,
            proxy=proxy,
            window=(1280, 800),
        )
        browser = await browser_cm.__aenter__()
    finally:
        CAMOUFOX_LOCK.release()
    try:
        page = await browser.new_page(no_viewport=True)
        page.set_default_timeout(30000)
        await page.goto(f"{BASE}/login?source=web", wait_until="domcontentloaded")
        for _ in range(40):
            txt = await page.evaluate("() => (document.body && document.body.innerText) || ''")
            if "Email" in txt or "Correo" in txt or "email" in txt.lower():
                break
            await page.wait_for_timeout(200)
        if not txt or len(txt) < 10:
            await page.reload(wait_until="domcontentloaded")
            await page.wait_for_timeout(1000)
            for _ in range(20):
                txt = await page.evaluate("() => (document.body && document.body.innerText) || ''")
                if "Email" in txt or "Correo" in txt or "email" in txt.lower():
                    break
                await page.wait_for_timeout(200)
        clicked = await page.evaluate(
            """() => {
              const btns=[...document.querySelectorAll('button')];
              const methods=btns.filter(b=>/continue with email|continuar con email|email|correo|邮箱/i.test(b.innerText||''));
              const el=methods[methods.length-1] || btns.find(b=>/email|correo|邮箱/i.test((b.innerText||'')+' '+(b.className||'')));
              if(!el) return false; el.click(); return true;
            }"""
        )
        if not clicked:
            btns = page.locator("button.methodButton-e3IB1W41, button.methodButton, div.methodList button")
            n = await btns.count()
            if n >= 3:
                await btns.nth(2).click(force=True)
                clicked = True
        if not clicked:
            raise RuntimeError("mint: cannot open email method")
        try:
            await page.wait_for_selector("input#email", timeout=8000)
            await page.fill("input#email", f"ts{random.randint(10000,99999)}@example.com")
        except Exception:
            pass
        ts = await wait_turnstile(page, 32)
        if not ts:
            dbg = await page.evaluate(
                """() => ({
                  url: location.href,
                  text:(document.body.innerText||'').slice(0,180),
                  ifr:[...document.querySelectorAll('iframe')].map(f=>f.src).slice(0,5),
                  ts:(document.querySelector('[name=cf-turnstile-response]')||{}).value||null
                })"""
            )
            log(t="mint_ts_debug", dbg=dbg)
            raise RuntimeError("mint turnstile timeout")
        log(t="mint_ts", n=len(ts))
        return ts
    finally:
        try:
            await browser_cm.__aexit__(None, None, None)
        except Exception as e:
            log(t="mint_ts_close_err", e=str(e)[:100])


async def create_key_fast(cookies: dict, udata: dict, mint_task: "asyncio.Task|None" = None, skip_chat: bool = False) -> tuple[str, dict, dict]:
    """Use pre-started mint task when available; retry once more if needed."""
    last_err = None
    tokens: list[str] = []

    async def take_token(task, label: str):
        if task is None:
            return None
        try:
            ts = await asyncio.wait_for(task, timeout=40)
            if ts:
                tokens.append(ts)
                log(t="mint_got", via=label, n=len(ts))
            return ts
        except Exception as e:
            log(t="mint_task_fail", via=label, e=str(e)[:120])
            return None

    # consume parallel mint first (should already be ready if started at login)
    await take_token(mint_task, "parallel")

    # if empty, mint now (1 attempt only for speed)
    for attempt in range(1 if tokens else 2):
        if not tokens:
            try:
                ts = await mint_login_turnstile_token()
                tokens.append(ts)
            except Exception as e:
                last_err = e
                log(t="mint_ts_fail", attempt=attempt + 1, e=str(e)[:120])
                continue
        ts = tokens.pop(0)
        create_body = {
            "name": f"payg-{random.randint(1000,9999)}",
            "tags": [],
            "cfTurnstileToken": ts,
        }
        st, raw = offline("POST", "/api/api_key/create", cookies, create_body, timeout=30)
        log(t="create_with_minted_ts", attempt=attempt + 1, st=st, body=raw[:300])
        key = extract_key(raw)
        if key:
            if skip_chat:
                chat = {"ok": True, "model": "skipped", "status": 0, "content": ""}
            else:
                chat = call_free_model(key)
            try:
                st2, raw2 = offline("GET", "/api/user/info", cookies, timeout=20)
                udata = json.loads(raw2).get("data") or udata
            except Exception:
                pass
            return key, chat, udata
        last_err = RuntimeError(f"create failed: {st} {raw[:200]}")
        if "TURNSTILE" not in (raw or ""):
            break
        # token rejected -> mint another
        tokens.clear()
    raise RuntimeError(f"create key failed after turnstile: {last_err}")


# backward-compat alias
async def create_key_with_camoufox(cookies: dict, udata: dict, reqd: bool = True) -> tuple[str, dict, dict]:
    return await create_key_fast(cookies, udata, mint_task=None)


async def run_one(idx: int, domains: list[str] | None = None, skip_chat: bool = False) -> dict:
    t0 = time.time()
    rec: dict = {"idx": idx, "ok": False, "ts": time.time()}
    mid = None
    mint_task = None
    try:
        email, mid, domain = create_mailbox(domains)
        rec.update({"email": email, "mailbox_id": mid, "domain": domain})
        log(t="start", idx=idx, email=email)

        cookies, udata = await phase1_login(email, mid)
        rec["needVerify_after_login"] = udata.get("needVerify")
        rec["user_id"] = udata.get("userId")
        rec["account_id"] = udata.get("accountId")
        if not cookies.get("sessionId"):
            raise RuntimeError("no session after login")
        # persist cookies per account
        (RAW / f"cookies_{idx}_{int(time.time())}.json").write_text(
            json.dumps(cookies, indent=2), encoding="utf-8"
        )

        # mint during recaptcha (overlaps biggest remaining serial cost)
        mint_task = asyncio.create_task(mint_login_turnstile_token())
        log(t="mint_parallel_start")

        key, chat, udata2 = await phase2_key(cookies, udata, mint_task=mint_task, skip_chat=skip_chat)
        mint_task = None  # consumed / finished
        rec["key"] = key
        rec["chat"] = {
            "ok": chat.get("ok"),
            "model": chat.get("model"),
            "status": chat.get("status"),
            "content": chat.get("content"),
        }
        rec["needVerify"] = udata2.get("needVerify")
        rec["inWhiteList"] = udata2.get("inWhiteList")
        # success if key minted; chat is best-effort probe
        rec["ok"] = bool(key) and (bool(chat.get("ok")) or skip_chat or chat.get("status") == 200)
        if key and not rec["ok"]:
            # key exists even if free model flaky
            rec["ok"] = True
            rec["chat_warn"] = chat
        rec["wall_s"] = round(time.time() - t0, 1)
        log(t="done", idx=idx, ok=rec["ok"], key=key[:24] + "...", wall=rec["wall_s"])
        return rec
    except Exception as e:
        rec["error"] = str(e)[:300]
        rec["wall_s"] = round(time.time() - t0, 1)
        log(t="fail", idx=idx, error=rec["error"], wall=rec["wall_s"])
        return rec
    finally:
        if mint_task and not mint_task.done():
            mint_task.cancel()
            try:
                await mint_task
            except Exception:
                pass
        if mid:
            delete_mailbox(mid)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=3)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--sleep", type=float, default=2.0, help="sleep between jobs per worker")
    ap.add_argument("--domain", default=None, help="force one domain")
    ap.add_argument("--skip-chat", action="store_true", help="skip free-model probe for speed")
    args = ap.parse_args()

    if not os.environ.get("DISPLAY"):
        os.makedirs("/tmp", exist_ok=True)
        if not Path("/tmp/.X11-unix/X99").exists():
            subprocess.Popen(
                ["Xvfb", ":99", "-screen", "0", "1920x1080x24", "-ac"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(1)
        os.environ["DISPLAY"] = ":99"

    # preload vosk once (saves ~1-2s per job after first)
    try:
        _vosk_model()
        log(t="vosk_ready")
    except Exception as e:
        log(t="vosk_preload_err", e=str(e)[:80])

    n = max(1, args.count)
    workers = max(1, min(args.workers, n, 3))
    domains = [args.domain] if args.domain else live_domains()
    log(t="batch_start", count=n, workers=workers, domains=domains, skip_chat=args.skip_chat)

    q: asyncio.Queue = asyncio.Queue()
    for i in range(n):
        q.put_nowait(i)
    results: list = [None] * n

    async def worker(wid: int):
        await asyncio.sleep(0.3 * wid)
        while True:
            try:
                idx = q.get_nowait()
            except asyncio.QueueEmpty:
                return
            # domain rotation: rotate list per job
            ds = domains[idx % len(domains) :] + domains[: idx % len(domains)]
            rec = await run_one(idx, ds, skip_chat=args.skip_chat)
            rec["worker"] = wid
            results[idx] = rec
            append_account(rec)
            print(json.dumps({k: rec[k] for k in rec if k != "chat"}, ensure_ascii=False)[:500], flush=True)
            if not q.empty():
                await asyncio.sleep(args.sleep)

    await asyncio.gather(*[worker(w) for w in range(workers)])
    results = [r if r is not None else {"idx": i, "ok": False, "error": "missing"} for i, r in enumerate(results)]
    ok = sum(1 for r in results if r.get("ok"))
    summary = {"total": len(results), "ok": ok, "fail": len(results) - ok, "workers": workers, "results": results}
    SUMMARY.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"total": summary["total"], "ok": ok, "fail": summary["fail"]}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
