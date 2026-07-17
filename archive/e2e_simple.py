#!/usr/bin/env python3
"""ZenMux: register + recaptcha + PAYG key + free model (single robust flow)."""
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
        except Exception as e:
            log(t="mailbox_err", domain=domain, e=str(e)[:80])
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
    raise TimeoutError("otp timeout")


def extract_key(text: str) -> str | None:
    m = re.search(r"(sk-(?:ai|ss|mg)-[A-Za-z0-9_\-]{8,})", text or "")
    return m.group(1) if m else None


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


async def wait_turnstile(page, timeout_s=60) -> str | None:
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


async def solve_recaptcha(page) -> str | None:
    # ensure on verify
    if "/verify" not in page.url:
        await page.goto(f"{BASE}/verify?method=unknown", wait_until="domcontentloaded")
        await page.wait_for_timeout(4000)

    anchor = None
    for _ in range(45):
        for f in page.frames:
            if "api2/anchor" in (f.url or ""):
                anchor = f
                break
        if anchor:
            break
        await page.wait_for_timeout(400)
    if not anchor:
        txt = await page.evaluate("() => (document.body.innerText||'').slice(0,200)")
        log(t="no_anchor", url=page.url, text=txt)
        return None

    box = await anchor.locator("body").bounding_box()
    if box:
        await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
        await page.wait_for_timeout(1000)
        await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
    await page.wait_for_timeout(3000)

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
        return None

    await bframe.evaluate(
        "() => { const el=document.querySelector('#recaptcha-audio-button,.rc-button-audio'); if(el) el.click(); }"
    )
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

    for rnd in range(6):
        src = await get_src()
        if not src:
            await bframe.evaluate(
                "() => { const el=document.querySelector('#recaptcha-audio-button,.rc-button-audio'); if(el) el.click(); }"
            )
            await page.wait_for_timeout(1500)
            src = await get_src()
        log(t="src", rnd=rnd, src=(src or "")[:140])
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


async def main():
    if not os.environ.get("DISPLAY"):
        os.environ["DISPLAY"] = ":99"
    email, mid = create_mailbox()
    try:
        proxy = parse_proxy(HTTP_PROXY)
        nets = []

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

            # block confetti / celebration assets that crash driver
            async def route_handler(route):
                url = route.request.url
                if any(k in url.lower() for k in ("confetti", "canvas-confetti", "party")):
                    await route.abort()
                else:
                    await route.continue_()

            await page.route("**/*", route_handler)
            await page.add_init_script(
                """
                window.addEventListener('error', e => { try{e.preventDefault(); e.stopImmediatePropagation();}catch(_){} }, true);
                window.addEventListener('unhandledrejection', e => { try{e.preventDefault(); e.stopImmediatePropagation();}catch(_){} }, true);
                Object.defineProperty(window, 'confetti', {configurable:true, writable:true, value: function(){}});
                """
            )

            async def on_response(resp):
                try:
                    if "/api/" in resp.url:
                        body = ""
                        try:
                            body = await resp.text()
                        except Exception:
                            pass
                        nets.append({"url": resp.url, "st": resp.status, "body": body[:800]})
                        if any(
                            k in resp.url
                            for k in (
                                "code/send",
                                "code/verify",
                                "recaptcha/verification",
                                "api_key",
                                "user/info",
                            )
                        ):
                            log(t="net", st=resp.status, url=resp.url[:120], body=body[:180])
                except Exception:
                    pass

            page.on("response", on_response)

            # LOGIN
            await page.goto(f"{BASE}/login", wait_until="domcontentloaded")
            await page.wait_for_timeout(2500)
            await page.locator("button.emailMethod-7IbOUqfl").click(force=True)
            await page.wait_for_timeout(1200)
            await page.fill('input[type="email"], input[name="email"], input[placeholder*="mail" i]', email)
            ts = await wait_turnstile(page, 50)
            log(t="login_ts", has=bool(ts), n=len(ts or ""))
            # send
            for sel in ['button:has-text("Send Email")', 'button:has-text("Enviar Correo")', 'button:has-text("Send")']:
                loc = page.locator(sel)
                if await loc.count() and not await loc.first.is_disabled():
                    await loc.first.click()
                    log(t="send", sel=sel)
                    break
            for _ in range(40):
                if await page.locator('input[name="code"], input[maxlength="6"]').count():
                    break
                await page.wait_for_timeout(400)

            code = await asyncio.to_thread(poll_code, mid, 180)
            # fill code and let UI submit (includes ctoken interceptor)
            code_sel = 'input[name="code"], input[maxlength="6"]'
            await page.fill(code_sel, code)
            await page.wait_for_timeout(300)
            for sel in [
                'button:has-text("Verify")',
                'button:has-text("Continue")',
                'button:has-text("Sign")',
                'button[type="submit"]',
                "button.ant-btn-primary",
            ]:
                try:
                    loc = page.locator(sel)
                    if await loc.count():
                        txt = (await loc.first.inner_text()).lower()
                        if any(x in txt for x in ("google", "github", "send")):
                            continue
                        await loc.first.click(timeout=2000)
                        log(t="verify_click", sel=sel)
                        break
                except Exception:
                    pass

            # wait verify network
            verified = False
            for _ in range(40):
                for n in nets:
                    if "code/verify" in n["url"] and n["st"] == 200 and "success" in (n.get("body") or ""):
                        verified = True
                        break
                if verified:
                    break
                # if navigated to verify page, good
                if "/verify" in page.url:
                    verified = True
                    break
                await page.wait_for_timeout(250)
            log(t="verified", ok=verified, url=page.url)

            # cookies
            cookies = {c["name"]: c["value"] for c in await page.context.cookies()}
            (OUT / "session_cookies.json").write_text(json.dumps(cookies, indent=2), encoding="utf-8")

            # user info
            info = await page.evaluate(
                """async () => {
                  const r=await fetch('/api/user/info',{credentials:'include'});
                  return {st:r.status, body: await r.text()};
                }"""
            )
            log(t="user_info", body=(info.get("body") or "")[:300])
            try:
                udata = json.loads(info.get("body") or "{}").get("data") or {}
            except Exception:
                udata = {}

            # RECAPTCHA if needed
            if udata.get("needVerify") is not False:
                if "/verify" not in page.url:
                    await page.goto(f"{BASE}/verify?method=unknown", wait_until="domcontentloaded")
                    await page.wait_for_timeout(3000)
                rc = None
                for i in range(4):
                    log(t="rc_try", n=i + 1, url=page.url)
                    rc = await solve_recaptcha(page)
                    if rc:
                        break
                    await page.goto(f"{BASE}/verify?method=unknown", wait_until="domcontentloaded")
                    await page.wait_for_timeout(2000)
                if not rc:
                    raise RuntimeError("recaptcha not solved")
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
                info = await page.evaluate(
                    """async () => {
                      const r=await fetch('/api/user/info',{credentials:'include'});
                      return await r.json();
                    }"""
                )
                udata = (info or {}).get("data") or {}
                log(t="after_rc", needVerify=udata.get("needVerify"), inWhiteList=udata.get("inWhiteList"))
                if udata.get("needVerify") is True:
                    raise RuntimeError(f"still needVerify: {res}")

            cookies = {c["name"]: c["value"] for c in await page.context.cookies()}
            (OUT / "session_cookies.json").write_text(json.dumps(cookies, indent=2), encoding="utf-8")

            # CREATE KEY
            # get turnstile if required on payg
            create_body = {"name": "payg-auto"}
            try:
                await page.goto(f"{BASE}/platform/pay-as-you-go", wait_until="domcontentloaded")
                await page.wait_for_timeout(2500)
                ts = await wait_turnstile(page, 20)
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
                log(t="list", body=(listed or "")[:400])
                key = extract_key(listed or "")
            if not key:
                raise RuntimeError(f"key create failed: {created}")

            # FREE MODEL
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

            final = {
                "ok": bool(chat and chat.get("ok")),
                "email": email,
                "key": key,
                "chat": chat,
                "needVerify": udata.get("needVerify"),
                "inWhiteList": udata.get("inWhiteList"),
            }
            (OUT / "success.json").write_text(json.dumps(final, indent=2)[:100000], encoding="utf-8")
            (OUT / "api_key.txt").write_text(key + "\n", encoding="utf-8")
            print("===SUCCESS===")
            print(json.dumps(final, indent=2)[:5000])
            if not final["ok"]:
                raise SystemExit(2)
    finally:
        delete_mailbox(mid)


if __name__ == "__main__":
    asyncio.run(main())
