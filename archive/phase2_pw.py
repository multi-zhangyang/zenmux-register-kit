#!/usr/bin/env python3
"""Phase2 with Playwright Firefox: reCAPTCHA audio -> create PAYG key -> free model."""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import time
import urllib.parse
import urllib.request
import wave
from pathlib import Path

from playwright.async_api import async_playwright

OUT = Path("/path/to/zenmux-register-kit")
HTTP_PROXY = "http://USER:PASS@127.0.0.1:8080"
BASE = "https://zenmux.ai"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) Gecko/20100101 Firefox/128.0"
API_VER = "2026-04-20"
FREE_MODELS = ["z-ai/glm-4.7-flash-free", "x-ai/grok-4.5-free", "stepfun/step-3.7-flash-free"]
SITEKEY = "6LdN_REsAAAAAKSlH2k4VNXoCT-Fi1bv_Ufaf86t"


def log(**kw):
    kw["ts"] = round(time.time(), 2)
    print(json.dumps(kw, ensure_ascii=False)[:1200], flush=True)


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
        "Referer": BASE + "/verify?method=unknown",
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


async def solve_recaptcha(page) -> str | None:
    await page.goto(f"{BASE}/verify?method=unknown", wait_until="domcontentloaded")
    await page.wait_for_timeout(4000)
    # wait for grecaptcha
    for i in range(40):
        st = await page.evaluate(
            """() => ({
              g: typeof window.grecaptcha,
              ifr: [...document.querySelectorAll('iframe')].map(f=>f.src),
              text: (document.body.innerText||'').slice(0,120)
            })"""
        )
        log(t="rc_wait", i=i, st=st)
        if st.get("g") != "undefined" and any("anchor" in (x or "") for x in st.get("ifr") or []):
            break
        # if still loading, wait
        await page.wait_for_timeout(500)
    else:
        # force render if needed
        try:
            await page.evaluate(
                f"""() => new Promise((resolve) => {{
                  const go = () => {{
                    if (!(window.grecaptcha && grecaptcha.render)) return setTimeout(go, 200);
                    let host = document.querySelector('#rc-host');
                    if (!host) {{
                      host = document.createElement('div');
                      host.id = 'rc-host';
                      document.body.appendChild(host);
                    }}
                    try {{
                      grecaptcha.render(host, {{
                        sitekey: '{SITEKEY}',
                        callback: (t) => {{ window.__rcToken = t; }}
                      }});
                    }} catch (e) {{}}
                    resolve(true);
                  }};
                  go();
                }})"""
            )
            await page.wait_for_timeout(3000)
        except Exception as e:
            log(t="force_render_err", e=str(e)[:120])

    # click checkbox
    anchor = None
    for f in page.frames:
        if "api2/anchor" in (f.url or ""):
            anchor = f
            break
    if not anchor:
        log(t="no_anchor")
        await page.screenshot(path=str(OUT / "pw_no_anchor.png"), full_page=True)
        return None
    box = await anchor.locator("body").bounding_box()
    log(t="anchor_box", box=box)
    if box:
        await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
    await page.wait_for_timeout(2500)

    # maybe solved already
    tok = await page.evaluate(
        """() => {
          if (window.__rcToken) return window.__rcToken;
          const el=document.querySelector('#g-recaptcha-response, textarea[name="g-recaptcha-response"]');
          return el && el.value && el.value.length>40 ? el.value : null;
        }"""
    )
    if tok:
        return tok

    # bframe audio
    bframe = None
    for _ in range(20):
        for f in page.frames:
            if "api2/bframe" in (f.url or ""):
                bframe = f
                break
        if bframe:
            break
        # click again
        if box:
            await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
        await page.wait_for_timeout(500)
    if not bframe:
        log(t="no_bframe", frames=[f.url[:80] for f in page.frames])
        return None

    # open audio challenge
    await bframe.evaluate(
        """() => {
          const el = document.querySelector('#recaptcha-audio-button, .rc-button-audio, button[title*="audio" i]');
          if (el) el.click();
        }"""
    )
    await page.wait_for_timeout(2500)
    await page.screenshot(path=str(OUT / "pw_audio.png"), full_page=True)

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": HTTP_PROXY, "https": HTTP_PROXY})
    )
    audio_path = str(OUT / "pw_audio.mp3")

    async def get_src():
        return await bframe.evaluate(
            """() => {
              const a=document.querySelector('audio');
              if (a && a.src) return a.src;
              const l=document.querySelector('.rc-audiochallenge-tdownload-link, a[href*="payload"]');
              return l ? l.href : null;
            }"""
        )

    async def submit(ans: str):
        await bframe.evaluate(
            """(a) => {
              const inp=document.querySelector('#audio-response');
              if(!inp) return false;
              inp.focus();
              inp.value = a;
              inp.dispatchEvent(new Event('input', {bubbles:true}));
              inp.dispatchEvent(new Event('change', {bubbles:true}));
              const btn=document.querySelector('#recaptcha-verify-button');
              if (btn) btn.click();
              return true;
            }""",
            ans,
        )
        await page.wait_for_timeout(4500)
        return await page.evaluate(
            """() => {
              if (window.__rcToken) return window.__rcToken;
              const el=document.querySelector('#g-recaptcha-response, textarea[name="g-recaptcha-response"]');
              return el && el.value && el.value.length>40 ? el.value : null;
            }"""
        )

    for rnd in range(8):
        src = await get_src()
        if not src:
            await bframe.evaluate(
                "() => { const el=document.querySelector('#recaptcha-audio-button,.rc-button-audio'); if(el) el.click(); }"
            )
            await page.wait_for_timeout(1500)
            src = await get_src()
        log(t="src", rnd=rnd, src=(src or "")[:160])
        if not src:
            # maybe image challenge / blocked
            try:
                txt = await bframe.evaluate("() => document.body.innerText.slice(0,300)")
                log(t="bframe_text", txt=txt)
            except Exception:
                pass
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
                    "() => (document.querySelector('.rc-audiochallenge-error-message,.rc-error')||{}).innerText || ''"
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
    cookies = json.loads((OUT / "session_cookies.json").read_text())
    st, raw = offline("GET", "/api/user/info", cookies)
    log(t="user", st=st, body=raw[:300])
    udata = {}
    try:
        udata = json.loads(raw).get("data") or {}
    except Exception:
        pass
    if not udata:
        raise RuntimeError("session invalid; rerun login")

    async with async_playwright() as p:
        browser = await p.firefox.launch(headless=True)
        context = await browser.new_context(
            proxy={
                "server": "http://127.0.0.1:31014",
                "username": "ipp",
                "password": "PASS",
            },
            user_agent=UA,
            viewport={"width": 1280, "height": 900},
        )
        # cookies
        await context.add_cookies(
            [
                {
                    "name": k,
                    "value": v,
                    "domain": ".zenmux.ai",
                    "path": "/",
                }
                for k, v in cookies.items()
            ]
        )
        page = await context.new_page()
        page.set_default_timeout(60000)
        await page.add_init_script(
            """
            window.addEventListener('error', e=>{try{e.preventDefault();e.stopImmediatePropagation()}catch(_){}}, true);
            window.addEventListener('unhandledrejection', e=>{try{e.preventDefault();e.stopImmediatePropagation()}catch(_){}}, true);
            Object.defineProperty(window,'confetti',{configurable:true,writable:true,value:function(){}});
            """
        )

        if udata.get("needVerify") is not False:
            token = None
            for i in range(4):
                log(t="rc_try", n=i + 1)
                try:
                    token = await solve_recaptcha(page)
                except Exception as e:
                    log(t="rc_ex", e=str(e)[:200])
                    token = None
                if token:
                    break
            if not token:
                await page.screenshot(path=str(OUT / "pw_fail.png"), full_page=True)
                raise RuntimeError("recaptcha failed")
            log(t="token", n=len(token))
            res = await page.evaluate(
                """async (token) => {
                  const r = await fetch('/api/login/recaptcha/verification', {
                    method:'POST', credentials:'include',
                    headers:{'Content-Type':'application/json'},
                    body: JSON.stringify({token})
                  });
                  return {st:r.status, body: await r.text()};
                }""",
                token,
            )
            log(t="rc_submit", res=res)
            await page.wait_for_timeout(1500)
            # refresh cookies
            cookies = {c["name"]: c["value"] for c in await context.cookies()}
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
        # optional turnstile on payg page
        try:
            await page.goto(f"{BASE}/platform/pay-as-you-go", wait_until="domcontentloaded")
            await page.wait_for_timeout(2500)
            # click create maybe
            for sel in ['button:has-text("Create")', 'button:has-text("创建")', "button.ant-btn-primary"]:
                try:
                    loc = page.locator(sel)
                    if await loc.count():
                        await loc.first.click(timeout=2000)
                        break
                except Exception:
                    pass
            # turnstile token if present
            for _ in range(20):
                ts = await page.evaluate(
                    """() => {
                      const el=document.querySelector('[name=cf-turnstile-response]');
                      return el && el.value && el.value.length>20 ? el.value : null;
                    }"""
                )
                if ts:
                    create_body["token"] = ts
                    break
                for f in page.frames:
                    if "challenges.cloudflare.com" in (f.url or ""):
                        try:
                            box = await f.locator("body").bounding_box()
                            if box:
                                await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
                        except Exception:
                            pass
                await page.wait_for_timeout(800)
        except Exception as e:
            log(t="payg_err", e=str(e)[:120])

        created = await page.evaluate(
            """async (body) => {
              const r = await fetch('/api/api_key/create', {
                method:'POST', credentials:'include',
                headers:{'Content-Type':'application/json'},
                body: JSON.stringify(body)
              });
              return {st:r.status, body: await r.text()};
            }""",
            create_body,
        )
        log(t="create", created=str(created)[:800])
        key = extract_key((created or {}).get("body") or "")
        if not key:
            cookies = {c["name"]: c["value"] for c in await context.cookies()}
            st, raw = offline("POST", "/api/api_key/create", cookies, create_body)
            log(t="create_off", st=st, body=raw[:500])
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

        final = {
            "ok": bool(chat and chat.get("ok")),
            "email": udata.get("email"),
            "key": key,
            "chat": chat,
            "needVerify": udata.get("needVerify"),
            "inWhiteList": udata.get("inWhiteList"),
        }
        (OUT / "success.json").write_text(json.dumps(final, indent=2)[:100000], encoding="utf-8")
        (OUT / "api_key.txt").write_text(key + "\n", encoding="utf-8")
        print("===SUCCESS===")
        print(json.dumps(final, indent=2)[:5000])
        await browser.close()
        if not final["ok"]:
            raise SystemExit(2)


if __name__ == "__main__":
    asyncio.run(main())
