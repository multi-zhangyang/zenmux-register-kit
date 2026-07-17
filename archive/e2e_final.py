#!/usr/bin/env python3
"""ZenMux final: phase1 login cookies -> phase2 recaptcha+key -> free model."""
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
HTTP_PROXY = "http://USER:PASS@127.0.0.1:31014"
MOEMAIL_KEY = "YOUR_TEMP_MAIL_API_KEY"
MOEMAIL = "https://YOUR_TEMP_MAIL_API_BASE"
BASE = "https://zenmux.ai"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
API_VER = "2026-04-20"
DOMAINS = ["fofa.dev", "turn.email", "ordinalize.me", "educations.me", "cardinalize.me", "zyzy.dev"]
FREE_MODELS = ["z-ai/glm-4.7-flash-free", "x-ai/grok-4.5-free", "stepfun/step-3.7-flash-free"]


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
                    return json.loads(r.read().decode())
            with urllib.request.urlopen(req, timeout=45) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            last = e
    raise last  # type: ignore


def create_mailbox():
    name = "zx" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    for domain in DOMAINS:
        try:
            data = moemail(
                "POST",
                "/api/emails/generate",
                {"name": name, "domain": domain, "expiryTime": 3600000},
            )
            if data.get("email") and data.get("id"):
                log(t="mailbox", email=data["email"], id=data["id"])
                return data["email"], data["id"]
        except Exception:
            pass
    raise RuntimeError("mailbox failed")


def delete_mailbox(mid: str):
    try:
        moemail("DELETE", f"/api/emails/{mid}")
    except Exception:
        pass


def poll_code(mid: str, timeout_s: int = 180) -> str:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        data = moemail("GET", f"/api/emails/{mid}")
        msgs = data.get("messages") or []

        def k(m):
            return m.get("sent_at") or m.get("received_at") or 0

        for m in sorted(msgs, key=k, reverse=True):
            blob = " ".join(str(m.get(x) or "") for x in ("subject", "text", "html"))
            codes = re.findall(r"\b(\d{6})\b", blob)
            if codes:
                log(t="otp", code=codes[0], subject=(m.get("subject") or "")[:80])
                return codes[0]
        log(t="otp_wait", n=len(msgs))
        time.sleep(3)
    raise TimeoutError("otp")


def extract_key(text: str) -> str | None:
    m = re.search(r"(sk-(?:ai|ss|mg)-[A-Za-z0-9_\-]{8,})", text or "")
    return m.group(1) if m else None


def offline(method: str, path: str, cookies: dict, data: dict | None = None):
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


def asr_candidates(path: str) -> list[str]:
    cands = []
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
        log(t="vosk_err", e=str(e)[:100])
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
        log(t="whisper_err", e=str(e)[:100])
    out = []
    for c in cands:
        if c and c not in out:
            out.append(c)
    return out


async def wait_turnstile(page, timeout_s=55) -> str | None:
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
        for f in page.frames:
            if "challenges.cloudflare.com" in (f.url or ""):
                try:
                    box = await f.locator("body").bounding_box()
                    if box:
                        await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
                except Exception:
                    pass
        await page.wait_for_timeout(900)
    return None


async def make_browser():
    proxy = parse_proxy(HTTP_PROXY)
    browser_cm = AsyncCamoufox(
        headless="virtual",
        humanize=True,
        os="windows",
        geoip=True,
        proxy=proxy,
        window=(1280, 900),
    )
    browser = await browser_cm.__aenter__()
    page = await browser.new_page(no_viewport=True)
    page.set_default_timeout(60000)
    await page.add_init_script(
        """
        window.addEventListener('error', e => { try{e.preventDefault();e.stopImmediatePropagation();}catch(_){} }, true);
        window.addEventListener('unhandledrejection', e => { try{e.preventDefault();e.stopImmediatePropagation();}catch(_){} }, true);
        Object.defineProperty(window, 'confetti', {configurable:true, writable:true, value:function(){}});
        """
    )
    return browser_cm, browser, page


async def hard_close(browser_cm, browser):
    try:
        await browser_cm.__aexit__(None, None, None)
    except Exception as e:
        log(t="close_err", e=str(e)[:120])
        try:
            # last resort
            if browser and getattr(browser, "process", None):
                browser.process.kill()
        except Exception:
            pass


async def phase1_login(email: str, mid: str) -> tuple[dict, dict]:
    browser_cm, browser, page = await make_browser()
    nets = []

    async def on_response(resp):
        try:
            if any(k in resp.url for k in ("code/send", "code/verify", "user/info")):
                body = ""
                try:
                    body = await resp.text()
                except Exception:
                    pass
                nets.append({"url": resp.url, "st": resp.status, "body": body[:1000]})
                log(t="net", st=resp.status, url=resp.url[:110], body=body[:160])
        except Exception:
            pass

    page.on("response", on_response)
    try:
        await page.goto(f"{BASE}/login", wait_until="domcontentloaded")
        await page.wait_for_timeout(2500)
        await page.locator("button.emailMethod-7IbOUqfl").click(force=True)
        await page.wait_for_timeout(1000)
        await page.fill('input[type="email"], input[name="email"], input[placeholder*="mail" i]', email)
        ts = await wait_turnstile(page, 50)
        log(t="ts", has=bool(ts), n=len(ts or ""))
        for sel in ['button:has-text("Send Email")', 'button:has-text("Enviar Correo")', 'button:has-text("Send")']:
            loc = page.locator(sel)
            if await loc.count() and not await loc.first.is_disabled():
                await loc.first.click()
                log(t="send", sel=sel)
                break
        for _ in range(40):
            if await page.locator('input[name="code"], input[maxlength="6"]').count():
                break
            await page.wait_for_timeout(300)

        code = await asyncio.to_thread(poll_code, mid, 180)
        await page.fill('input[name="code"], input[maxlength="6"]', code)
        await page.wait_for_timeout(200)
        # click verify button if present
        for sel in ['button:has-text("Verify")', 'button:has-text("Continue")', 'button[type="submit"]', "button.ant-btn-primary"]:
            try:
                loc = page.locator(sel)
                if await loc.count():
                    txt = (await loc.first.inner_text()).lower()
                    if any(x in txt for x in ("google", "github", "send", "email")):
                        continue
                    await loc.first.click(timeout=1500)
                    break
            except Exception:
                pass

        # wait for verify 200
        udata = {}
        for _ in range(50):
            for n in nets:
                if "code/verify" in n["url"] and n["st"] == 200:
                    # grab cookies immediately
                    cookies = {c["name"]: c["value"] for c in await page.context.cookies()}
                    # try parse user info from nets
                    for n2 in nets:
                        if "user/info" in n2["url"] and n2["st"] == 200:
                            try:
                                udata = json.loads(n2["body"]).get("data") or {}
                            except Exception:
                                pass
                    if not udata:
                        try:
                            info = await page.evaluate(
                                """async () => {
                                  const r=await fetch('/api/user/info',{credentials:'include'});
                                  return await r.json();
                                }"""
                            )
                            udata = (info or {}).get("data") or {}
                        except Exception as e:
                            log(t="info_err", e=str(e)[:100])
                    cookies = {c["name"]: c["value"] for c in await page.context.cookies()}
                    (OUT / "session_cookies.json").write_text(json.dumps(cookies, indent=2), encoding="utf-8")
                    (OUT / "user_info.json").write_text(json.dumps(udata, indent=2)[:20000], encoding="utf-8")
                    log(
                        t="phase1_done",
                        needVerify=udata.get("needVerify"),
                        email=udata.get("email"),
                        n_cookies=len(cookies),
                    )
                    return cookies, udata
            await page.wait_for_timeout(200)
        # fallback cookies even if no verify seen
        cookies = {c["name"]: c["value"] for c in await page.context.cookies()}
        (OUT / "session_cookies.json").write_text(json.dumps(cookies, indent=2), encoding="utf-8")
        return cookies, udata
    finally:
        await hard_close(browser_cm, browser)


async def solve_recaptcha(page) -> str | None:
    await page.goto(f"{BASE}/verify?method=unknown", wait_until="domcontentloaded")
    await page.wait_for_timeout(5000)
    await page.screenshot(path=str(OUT / "p2_verify.png"), full_page=True)

    anchor = None
    for _ in range(50):
        for f in page.frames:
            if "api2/anchor" in (f.url or ""):
                anchor = f
                break
        if anchor:
            break
        await page.wait_for_timeout(400)
    if not anchor:
        txt = await page.evaluate("() => (document.body.innerText||'').slice(0,250)")
        log(t="no_anchor", text=txt, url=page.url)
        return None
    box = await anchor.locator("body").bounding_box()
    log(t="anchor", box=box)
    if box:
        await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
        await page.wait_for_timeout(1000)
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

    await bframe.evaluate(
        "() => { const el=document.querySelector('#recaptcha-audio-button,.rc-button-audio'); if(el) el.click(); }"
    )
    await page.wait_for_timeout(2500)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": HTTP_PROXY, "https": HTTP_PROXY})
    )
    audio_path = str(OUT / "p2_audio.mp3")

    async def get_src():
        return await bframe.evaluate(
            """() => {
              const a=document.querySelector('audio');
              if(a && a.src) return a.src;
              const link=document.querySelector('.rc-audiochallenge-tdownload-link,a[href*=\"payload\"]');
              return link?link.href:null;
            }"""
        )

    async def submit(ans: str):
        await bframe.evaluate(
            """(a)=>{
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

    for rnd in range(7):
        src = await get_src()
        if not src:
            await bframe.evaluate(
                "() => { const el=document.querySelector('#recaptcha-audio-button,.rc-button-audio'); if(el) el.click(); }"
            )
            await page.wait_for_timeout(1500)
            src = await get_src()
        log(t="src", rnd=rnd, src=(src or "")[:150])
        if not src:
            continue
        req = urllib.request.Request(src, headers={"User-Agent": UA, "Referer": "https://www.recaptcha.net/"})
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
        await bframe.evaluate(
            "() => { const b=document.querySelector('#recaptcha-reload-button,.rc-button-reload'); if(b) b.click(); }"
        )
        await page.wait_for_timeout(1200)
    return None


async def phase2(cookies: dict, udata: dict) -> dict:
    browser_cm, browser, page = await make_browser()
    try:
        await page.context.add_cookies(
            [{"name": k, "value": v, "domain": ".zenmux.ai", "path": "/"} for k, v in cookies.items()]
        )
        # confirm session
        st, raw = offline("GET", "/api/user/info", cookies)
        log(t="p2_user_offline", st=st, body=raw[:250])
        try:
            udata = json.loads(raw).get("data") or udata
        except Exception:
            pass

        if udata.get("needVerify") is not False:
            rc = None
            for i in range(4):
                log(t="rc_try", n=i + 1)
                try:
                    rc = await solve_recaptcha(page)
                except Exception as e:
                    log(t="rc_exception", e=str(e)[:180])
                    rc = None
                if rc:
                    break
            if not rc:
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
                rc,
            )
            log(t="rc_submit", res=res)
            await page.wait_for_timeout(1200)
            # refresh cookies
            cookies = {c["name"]: c["value"] for c in await page.context.cookies()}
            st, raw = offline("GET", "/api/user/info", cookies)
            try:
                udata = json.loads(raw).get("data") or {}
            except Exception:
                pass
            log(t="after_rc", needVerify=udata.get("needVerify"), inWhiteList=udata.get("inWhiteList"))
            if udata.get("needVerify") is True:
                raise RuntimeError(f"still needVerify: {res}")

        # create key
        create_body = {"name": "payg-auto"}
        try:
            await page.goto(f"{BASE}/platform/pay-as-you-go", wait_until="domcontentloaded")
            await page.wait_for_timeout(2500)
            ts = await wait_turnstile(page, 20)
            if ts:
                create_body["token"] = ts
        except Exception as e:
            log(t="payg_err", e=str(e)[:120])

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
            cookies = {c["name"]: c["value"] for c in await page.context.cookies()}
            st, raw = offline("POST", "/api/api_key/create", cookies, create_body)
            log(t="create_offline", st=st, body=raw[:500])
            key = extract_key(raw)
        if not key:
            st, raw = offline("GET", "/api/api_key/list", cookies)
            log(t="list", st=st, body=raw[:500])
            key = extract_key(raw)
        if not key:
            raise RuntimeError(f"no key: {created}")

        # free model
        chat = None
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": HTTP_PROXY, "https": HTTP_PROXY})
        )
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
                    chat = {"ok": True, "model": model, "status": r.status, "body": body}
                    log(t="chat_ok", model=model, body=body[:300])
                    break
            except Exception as e:
                body = e.read().decode() if hasattr(e, "read") else str(e)
                chat = {
                    "ok": False,
                    "model": model,
                    "status": getattr(e, "code", None),
                    "body": body[:500],
                }
                log(t="chat_fail", model=model, status=chat["status"], body=body[:200])
        return {"key": key, "chat": chat, "user": udata, "cookies": cookies}
    finally:
        await hard_close(browser_cm, browser)


async def main():
    if not os.environ.get("DISPLAY"):
        os.environ["DISPLAY"] = ":99"
    email, mid = create_mailbox()
    try:
        cookies, udata = await phase1_login(email, mid)
        if not cookies.get("sessionId"):
            raise RuntimeError("no session cookie after login")
        result = await phase2(cookies, udata)
        final = {
            "ok": bool(result.get("chat") and result["chat"].get("ok")),
            "email": email,
            "key": result.get("key"),
            "chat": result.get("chat"),
            "needVerify": (result.get("user") or {}).get("needVerify"),
            "inWhiteList": (result.get("user") or {}).get("inWhiteList"),
        }
        (OUT / "success.json").write_text(json.dumps(final, indent=2)[:100000], encoding="utf-8")
        (OUT / "api_key.txt").write_text((result.get("key") or "") + "\n", encoding="utf-8")
        print("===SUCCESS===")
        print(json.dumps(final, indent=2)[:5000])
        if not final["ok"]:
            raise SystemExit(2)
    finally:
        delete_mailbox(mid)


if __name__ == "__main__":
    asyncio.run(main())
