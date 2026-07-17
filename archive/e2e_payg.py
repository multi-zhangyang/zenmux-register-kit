#!/usr/bin/env python3
"""ZenMux end-to-end: temp email signup -> email OTP -> reCAPTCHA verify -> PAYG key -> free model."""
from __future__ import annotations

import asyncio
import json
import os
import random
import re
import string
import subprocess
import time
import urllib.parse
import urllib.request
import wave
from pathlib import Path

from camoufox.async_api import AsyncCamoufox

OUT = Path("/path/to/zenmux-register-kit")
OUT.mkdir(parents=True, exist_ok=True)
HTTP_PROXY = os.environ.get(
    "ZENMUX_HTTP_PROXY", "http://USER:PASS@127.0.0.1:31014"
)
MOEMAIL_KEY = os.environ.get("MOEMAIL_KEY", "YOUR_TEMP_MAIL_API_KEY")
MOEMAIL = "https://YOUR_TEMP_MAIL_API_BASE"
BASE = "https://zenmux.ai"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
)
API_VER = "2026-04-20"
DOMAINS = [
    "fofa.dev",
    "turn.email",
    "ordinalize.me",
    "educations.me",
    "cardinalize.me",
    "zyzy.dev",
    "juanle.me",
    "zmaster.dev",
]
FREE_MODELS = [
    "z-ai/glm-4.7-flash-free",
    "x-ai/grok-4.5-free",
    "stepfun/step-3.7-flash-free",
    "z-ai/glm-4.6v-flash-free",
]


def log(**kw):
    kw["ts"] = round(time.time(), 2)
    print(json.dumps(kw, ensure_ascii=False)[:1200], flush=True)


def parse_proxy(url: str) -> dict:
    u = urllib.parse.urlparse(url)
    return {
        "server": f"http://{u.hostname}:{u.port}",
        "username": urllib.parse.unquote(u.username or ""),
        "password": urllib.parse.unquote(u.password or ""),
    }


def moemail(method: str, path: str, data: dict | None = None):
    headers = {"X-API-Key": MOEMAIL_KEY, "User-Agent": UA, "Accept": "application/json"}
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
                    return r.status, json.loads(r.read().decode())
            with urllib.request.urlopen(req, timeout=45) as r:
                return r.status, json.loads(r.read().decode())
        except Exception as e:
            last = e
    raise last  # type: ignore


def create_mailbox():
    name = "zx" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    last = None
    for domain in DOMAINS:
        try:
            st, data = moemail(
                "POST",
                "/api/emails/generate",
                {"name": name, "domain": domain, "expiryTime": 3600000},
            )
            if st == 200 and data.get("email") and data.get("id"):
                log(t="mailbox", email=data["email"], id=data["id"], domain=domain)
                return data["email"], data["id"], domain
            last = data
        except Exception as e:
            last = e
    raise RuntimeError(f"mailbox failed: {last}")


def delete_mailbox(mid: str):
    try:
        moemail("DELETE", f"/api/emails/{mid}")
    except Exception:
        pass


def poll_code(mid: str, timeout_s: int = 180) -> str:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            st, data = moemail("GET", f"/api/emails/{mid}")
            msgs = data.get("messages") or []

            def key(m):
                return m.get("sent_at") or m.get("received_at") or m.get("createdAt") or 0

            for m in sorted(msgs, key=key, reverse=True):
                blob = " ".join(str(m.get(k) or "") for k in ("subject", "text", "html", "body"))
                codes = re.findall(r"\b(\d{6})\b", blob)
                if codes:
                    log(t="otp", code=codes[0], subject=(m.get("subject") or "")[:80])
                    return codes[0]
            log(t="otp_wait", n=len(msgs))
        except Exception as e:
            log(t="otp_err", e=str(e)[:120])
        time.sleep(3)
    raise TimeoutError("otp timeout")


def extract_key(text: str) -> str | None:
    m = re.search(r"(sk-(?:ai|ss|mg)-[A-Za-z0-9_\-]{8,})", text or "")
    if m:
        return m.group(1)
    m = re.search(r"(sk-[A-Za-z0-9_\-]{16,})", text or "")
    return m.group(1) if m else None


def offline_req(method: str, path: str, cookies: dict, data: dict | None = None):
    ctoken = cookies.get("ctoken") or ""
    url = BASE + path
    if ctoken:
        url += ("&" if "?" in url else "?") + "ctoken=" + urllib.parse.quote(ctoken)
    headers = {
        "User-Agent": UA,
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
        with opener.open(req, timeout=60) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except Exception as e:
        raw = e.read().decode("utf-8", "replace") if hasattr(e, "read") else str(e)
        return getattr(e, "code", None), raw


def offline_user(cookies: dict) -> dict:
    st, raw = offline_req("GET", "/api/user/info", cookies)
    log(t="offline_user", st=st, body=raw[:250])
    try:
        return (json.loads(raw).get("data") or {}) if raw else {}
    except Exception:
        return {}


def call_free_model(key: str) -> dict:
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": HTTP_PROXY, "https": HTTP_PROXY})
    )
    last = {}
    for model in FREE_MODELS:
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": "Reply with exactly: pong"}],
            "max_tokens": 32,
            "temperature": 0,
        }
        req = urllib.request.Request(
            BASE + "/api/v1/chat/completions",
            data=json.dumps(payload).encode(),
            method="POST",
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "User-Agent": UA,
            },
        )
        try:
            with opener.open(req, timeout=90) as r:
                body = r.read().decode()
                log(t="chat_ok", model=model, body=body[:300])
                return {"ok": True, "model": model, "status": r.status, "body": body}
        except Exception as e:
            body = e.read().decode() if hasattr(e, "read") else str(e)
            last = {
                "ok": False,
                "model": model,
                "status": getattr(e, "code", None),
                "body": body[:600],
            }
            log(t="chat_fail", model=model, status=last["status"], body=body[:220])
    return last


def asr_candidates(path: str) -> list[str]:
    cands: list[str] = []
    try:
        wav = path + ".wav"
        subprocess.check_call(
            ["ffmpeg", "-y", "-i", path, "-ac", "1", "-ar", "16000", wav],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        from vosk import KaldiRecognizer, Model

        wf = wave.open(wav, "rb")
        rec = KaldiRecognizer(Model("./models/vosk-model-small"), wf.getframerate())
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
    except Exception as e:
        log(t="vosk_err", e=str(e)[:120])
    try:
        import whisper

        model = whisper.load_model("tiny")
        r = model.transcribe(path, language="en")
        text = (r.get("text") or "").strip().lower()
        text = re.sub(r"[^a-z0-9\s]", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        if text:
            cands.append(text)
            cleaned = " ".join(w for w in text.split() if w not in {"the", "a", "an", "and"})
            if cleaned and cleaned not in cands:
                cands.append(cleaned)
    except Exception as e:
        log(t="whisper_err", e=str(e)[:120])
    out = []
    for c in cands:
        if c and c not in out:
            out.append(c)
    return out


async def click_turnstile(page):
    for frame in page.frames:
        if "challenges.cloudflare.com" not in (frame.url or ""):
            continue
        try:
            box = await frame.locator("body").bounding_box()
            if box:
                await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
                log(t="ts_click")
                return
        except Exception:
            pass


async def wait_ts_token(page, timeout_s=60) -> str | None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        tok = await page.evaluate(
            """() => {
              const el=document.querySelector('[name=cf-turnstile-response]');
              return el && el.value && el.value.length>20 ? el.value : null;
            }"""
        )
        if tok:
            return tok
        await click_turnstile(page)
        await page.wait_for_timeout(1000)
    return None


async def solve_recaptcha_on_page(page) -> str | None:
    # assume already on /verify or will navigate
    if "/verify" not in page.url:
        await page.goto(f"{BASE}/verify?method=unknown", wait_until="domcontentloaded")
        await page.wait_for_timeout(4000)

    # wait anchor
    anchor = None
    for i in range(40):
        for f in page.frames:
            if "api2/anchor" in (f.url or ""):
                anchor = f
                break
        if anchor:
            break
        # maybe recaptcha still loading
        await page.wait_for_timeout(500)
    if not anchor:
        # dump state
        txt = await page.evaluate("() => (document.body.innerText||'').slice(0,300)")
        log(t="no_anchor", url=page.url, text=txt)
        await page.screenshot(path=str(OUT / "e2e_no_anchor.png"), full_page=True)
        return None

    box = await anchor.locator("body").bounding_box()
    log(t="anchor", box=box)
    if box:
        await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
        await page.wait_for_timeout(1200)
        await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
    await page.wait_for_timeout(3500)

    tok = await page.evaluate(
        """() => {
          const el=document.querySelector('#g-recaptcha-response, textarea[name=\"g-recaptcha-response\"]');
          return el && el.value && el.value.length>40 ? el.value : null;
        }"""
    )
    if tok:
        return tok

    bframe = None
    for f in page.frames:
        if "api2/bframe" in (f.url or ""):
            bframe = f
            break
    if not bframe:
        log(t="no_bframe")
        return None

    # audio
    clicked = await bframe.evaluate(
        """() => {
          const el=document.querySelector('#recaptcha-audio-button, .rc-button-audio');
          if(el){el.click(); return true;} return false;
        }"""
    )
    log(t="audio_click", clicked=clicked)
    await page.wait_for_timeout(2500)

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": HTTP_PROXY, "https": HTTP_PROXY})
    )
    audio_path = str(OUT / "e2e_audio.mp3")

    async def get_src():
        return await bframe.evaluate(
            """() => {
              const a=document.querySelector('audio');
              if(a && a.src) return a.src;
              const link=document.querySelector('.rc-audiochallenge-tdownload-link, a[href*=\"payload\"]');
              return link ? link.href : null;
            }"""
        )

    async def submit(ans: str) -> str | None:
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
        await page.wait_for_timeout(4500)
        return await page.evaluate(
            """() => {
              const el=document.querySelector('#g-recaptcha-response, textarea[name=\"g-recaptcha-response\"]');
              return el && el.value && el.value.length>40 ? el.value : null;
            }"""
        )

    for round_i in range(6):
        src = await get_src()
        if not src:
            await bframe.evaluate(
                "() => { const b=document.querySelector('#recaptcha-audio-button,.rc-button-audio'); if(b) b.click(); }"
            )
            await page.wait_for_timeout(1500)
            src = await get_src()
        log(t="audio_src", round=round_i, src=(src or "")[:160])
        if not src:
            continue
        req = urllib.request.Request(
            src, headers={"User-Agent": UA, "Referer": "https://www.recaptcha.net/"}
        )
        with opener.open(req, timeout=60) as r:
            open(audio_path, "wb").write(r.read())
        answers = await asyncio.to_thread(asr_candidates, audio_path)
        log(t="answers", answers=answers)
        for ans in answers:
            tok = await submit(ans)
            if tok:
                return tok
            try:
                err = await bframe.evaluate(
                    "() => (document.querySelector('.rc-audiochallenge-error-message,.rc-error')||{}).innerText||''"
                )
                log(t="rc_err", err=err)
            except Exception:
                pass
        # reload
        await bframe.evaluate(
            "() => { const b=document.querySelector('#recaptcha-reload-button,.rc-button-reload'); if(b) b.click(); }"
        )
        await page.wait_for_timeout(1500)
    await page.screenshot(path=str(OUT / "e2e_rc_fail.png"), full_page=True)
    return None


async def main():
    if not os.environ.get("DISPLAY"):
        os.environ["DISPLAY"] = ":99"
    email, mid, domain = create_mailbox()
    try:
        proxy = parse_proxy(HTTP_PROXY)
        async with AsyncCamoufox(
            headless="virtual",
            humanize=True,
            os="windows",
            geoip=True,
            proxy=proxy,
            window=(1280, 900),
        ) as browser:
            page = await browser.new_page(no_viewport=True)
            page.set_default_timeout(60000)
            # Harden against SPA pageerror that crashes Playwright driver.
            await page.add_init_script(
                """
                window.addEventListener('error', e => { e.preventDefault(); e.stopImmediatePropagation(); }, true);
                window.addEventListener('unhandledrejection', e => { e.preventDefault(); e.stopImmediatePropagation(); }, true);
                // confetti used after login can throw
                Object.defineProperty(window, 'confetti', {configurable:true, set(){}, get(){ return ()=>{}; }});
                """
            )

            # login
            await page.goto(f"{BASE}/login", wait_until="domcontentloaded")
            await page.wait_for_timeout(2500)
            await page.locator("button.emailMethod-7IbOUqfl").click(force=True, timeout=8000)
            await page.wait_for_timeout(1500)
            await page.fill(
                'input[type="email"], input[name="email"], input[placeholder*="mail" i]',
                email,
            )
            tok = await wait_ts_token(page, 50)
            log(t="login_ts", has=bool(tok), n=len(tok or ""))
            for sel in [
                'button:has-text("Send Email")',
                'button:has-text("Enviar Correo")',
                'button:has-text("Send")',
                'button[type="submit"]',
            ]:
                try:
                    loc = page.locator(sel)
                    if await loc.count() and not await loc.first.is_disabled():
                        await loc.first.click(timeout=3000)
                        log(t="send_click", sel=sel)
                        break
                except Exception:
                    pass
            for _ in range(30):
                if await page.locator('input[name="code"], input[maxlength="6"]').count():
                    break
                await page.wait_for_timeout(500)

            code = await asyncio.to_thread(poll_code, mid, 180)

            # Verify via API first, then dump cookies immediately before SPA celebration crash.
            verify = None
            try:
                verify = await page.evaluate(
                    """async (p) => {
                      const r = await fetch('/api/login/email/code/verify', {
                        method:'POST', credentials:'include',
                        headers:{'Content-Type':'application/json'},
                        body: JSON.stringify(p)
                      });
                      const body = await r.text();
                      return {st:r.status, body};
                    }""",
                    {"email": email, "code": code},
                )
                log(t="verify_api", verify=str(verify)[:300])
            except Exception as e:
                log(t="verify_api_err", e=str(e)[:160])

            cookies = {}
            try:
                for c in await page.context.cookies():
                    cookies[c["name"]] = c["value"]
            except Exception as e:
                log(t="cookie_err", e=str(e)[:120])
            (OUT / "session_cookies.json").write_text(json.dumps(cookies, indent=2), encoding="utf-8")
            log(t="cookies_saved", n=len(cookies), keys=list(cookies.keys())[:12])

            # Try get user info quickly
            data = {}
            try:
                info = await page.evaluate(
                    """async () => {
                      const r=await fetch('/api/user/info',{credentials:'include'});
                      return await r.json();
                    }"""
                )
                data = (info or {}).get("data") or {}
                log(
                    t="after_login",
                    needVerify=data.get("needVerify"),
                    inWhiteList=data.get("inWhiteList"),
                    email=data.get("email"),
                )
            except Exception as e:
                log(t="info_err", e=str(e)[:160])
                # offline info with cookies
                data = offline_user(cookies)

            # Close this browser ASAP if unstable; continue with cookies.
            try:
                await page.close()
            except Exception:
                pass

        # Phase 2: recaptcha + key create in a fresh browser using saved cookies
        cookies = json.loads((OUT / "session_cookies.json").read_text())
        data = data or offline_user(cookies)
        log(t="phase2", needVerify=data.get("needVerify"), n_cookies=len(cookies))

        async with AsyncCamoufox(
            headless="virtual",
            humanize=True,
            os="windows",
            geoip=True,
            proxy=proxy,
            window=(1280, 900),
        ) as browser2:
            page = await browser2.new_page(no_viewport=True)
            page.set_default_timeout(60000)
            await page.add_init_script(
                """
                window.addEventListener('error', e => { e.preventDefault(); e.stopImmediatePropagation(); }, true);
                window.addEventListener('unhandledrejection', e => { e.preventDefault(); e.stopImmediatePropagation(); }, true);
                Object.defineProperty(window, 'confetti', {configurable:true, set(){}, get(){ return ()=>{}; }});
                """
            )
            await page.context.add_cookies(
                [{"name": k, "value": v, "domain": ".zenmux.ai", "path": "/"} for k, v in cookies.items()]
            )

            # refresh user state
            await page.goto(f"{BASE}/verify?method=unknown", wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)
            info = await page.evaluate(
                """async () => {
                  try {
                    const r=await fetch('/api/user/info',{credentials:'include'});
                    return await r.json();
                  } catch(e) { return {err:String(e)} }
                }"""
            )
            data = (info or {}).get("data") or data
            log(
                t="phase2_user",
                needVerify=data.get("needVerify"),
                inWhiteList=data.get("inWhiteList"),
                email=data.get("email"),
                url=page.url,
            )

            if data.get("needVerify") is not False:
                rc_token = None
                for i in range(4):
                    log(t="rc_attempt", n=i + 1)
                    try:
                        rc_token = await solve_recaptcha_on_page(page)
                    except Exception as e:
                        log(t="rc_err", e=str(e)[:200])
                        rc_token = None
                    if rc_token:
                        break
                    try:
                        await page.goto(f"{BASE}/verify?method=unknown", wait_until="domcontentloaded")
                        await page.wait_for_timeout(2000)
                    except Exception:
                        pass
                if not rc_token:
                    raise RuntimeError("recaptcha failed")
                res = await page.evaluate(
                    """async (token) => {
                      const r=await fetch('/api/login/recaptcha/verification',{
                        method:'POST', credentials:'include',
                        headers:{'Content-Type':'application/json'},
                        body: JSON.stringify({token})
                      });
                      return {st:r.status, body: await r.text()};
                    }""",
                    rc_token,
                )
                log(t="rc_submit", res=res)
                await page.wait_for_timeout(1500)
                info = await page.evaluate(
                    """async () => {
                      const r=await fetch('/api/user/info',{credentials:'include'});
                      return await r.json();
                    }"""
                )
                data = (info or {}).get("data") or {}
                log(t="after_rc", needVerify=data.get("needVerify"), inWhiteList=data.get("inWhiteList"))
                if data.get("needVerify") is True:
                    raise RuntimeError(f"still needVerify: {res}")

            # refresh cookies after verify
            for c in await page.context.cookies():
                cookies[c["name"]] = c["value"]
            (OUT / "session_cookies.json").write_text(json.dumps(cookies, indent=2), encoding="utf-8")

            # create PAYG key
            st_req = await page.evaluate(
                """async () => {
                  const r=await fetch('/api/api_key/create_turnstile_required',{credentials:'include'});
                  return {st:r.status, body: await r.text()};
                }"""
            )
            log(t="ts_required", st_req=st_req)
            create_body = {"name": "payg-auto"}
            try:
                need_ts = bool(json.loads(st_req.get("body") or "{}").get("data"))
            except Exception:
                need_ts = False
            if need_ts or True:
                # always try to get a turnstile token on payg page if present
                try:
                    await page.goto(f"{BASE}/platform/pay-as-you-go", wait_until="domcontentloaded")
                    await page.wait_for_timeout(2500)
                    ts = await wait_ts_token(page, 25)
                    if ts:
                        create_body["token"] = ts
                except Exception as e:
                    log(t="payg_nav_err", e=str(e)[:120])

            created = await page.evaluate(
                """async (body) => {
                  const r=await fetch('/api/api_key/create',{
                    method:'POST', credentials:'include',
                    headers:{'Content-Type':'application/json'},
                    body: JSON.stringify(body)
                  });
                  return {st:r.status, body: await r.text()};
                }""",
                create_body,
            )
            log(t="create", created=str(created)[:700])
            key = extract_key((created or {}).get("body") or "")
            if not key:
                listed = await page.evaluate(
                    """async () => {
                      const r=await fetch('/api/api_key/list',{credentials:'include'});
                      return await r.text();
                    }"""
                )
                log(t="list", body=(listed or "")[:500])
                key = extract_key(listed or "")
            if not key:
                # offline create
                st, raw = offline_req("POST", "/api/api_key/create", cookies, create_body)
                log(t="create_offline", st=st, body=raw[:500])
                key = extract_key(raw)
            if not key:
                raise RuntimeError(f"no key: {created}")

            chat = call_free_model(key)
            final = {
                "ok": bool(chat and chat.get("ok")),
                "email": email,
                "domain": domain,
                "key": key,
                "chat": chat,
                "user": {
                    "needVerify": data.get("needVerify"),
                    "inWhiteList": data.get("inWhiteList"),
                    "email": data.get("email"),
                },
            }
            (OUT / "success.json").write_text(json.dumps(final, indent=2)[:120000], encoding="utf-8")
            (OUT / "api_key.txt").write_text(key + "\n", encoding="utf-8")
            print("===SUCCESS===")
            print(json.dumps(final, indent=2)[:5000])
            if not final["ok"]:
                raise SystemExit(2)
    finally:
        delete_mailbox(mid)


if __name__ == "__main__":
    asyncio.run(main())
