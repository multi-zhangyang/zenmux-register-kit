#!/usr/bin/env python3
"""Finish ZenMux needVerify via reCAPTCHA audio (whisper) and create PAYG api key."""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

from camoufox.async_api import AsyncCamoufox

OUT = Path("/path/to/zenmux-register-kit")
SESSION = json.loads((OUT / "result_partial.json").read_text())
COOKIES = dict(SESSION["cookies"])
HTTP_PROXY = "http://USER:PASS@127.0.0.1:31014"
BASE = "https://zenmux.ai"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
API_VER = "2026-04-20"
FREE_MODELS = [
    "z-ai/glm-4.7-flash-free",
    "x-ai/grok-4.5-free",
    "stepfun/step-3.7-flash-free",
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


def offline(method: str, path: str, cookies: dict, data: dict | None = None):
    ctoken = cookies.get("ctoken") or ""
    url = BASE + path
    if ctoken:
        url += ("&" if "?" in url else "?") + "ctoken=" + urllib.parse.quote(ctoken)
    headers = {
        "User-Agent": UA,
        "Accept": "application/json",
        "Origin": BASE,
        "Referer": BASE + "/platform/pay-as-you-go",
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


def extract_key(text: str) -> str | None:
    m = re.search(r"(sk-(?:ai|ss|mg)-[A-Za-z0-9_\-]{8,})", text or "")
    if m:
        return m.group(1)
    m = re.search(r"(sk-[A-Za-z0-9_\-]{16,})", text or "")
    return m.group(1) if m else None


def asr_candidates(path: str) -> list[str]:
    """Return multiple transcription candidates (vosk + whisper)."""
    cands: list[str] = []

    # vosk
    try:
        import subprocess
        import wave
        from vosk import KaldiRecognizer, Model

        wav = path + ".wav"
        subprocess.check_call(
            ["ffmpeg", "-y", "-i", path, "-ac", "1", "-ar", "16000", wav],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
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

    # whisper
    try:
        import whisper

        model = whisper.load_model("tiny")
        r = model.transcribe(path, language="en")
        text = (r.get("text") or "").strip().lower()
        text = re.sub(r"[^a-z0-9\s]", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        if text:
            cands.append(text)
            # also without common filler words
            cleaned = " ".join(w for w in text.split() if w not in {"the", "a", "an", "and"})
            if cleaned and cleaned != text:
                cands.append(cleaned)
    except Exception as e:
        log(t="whisper_err", e=str(e)[:120])

    # unique preserve order
    out = []
    for c in cands:
        if c and c not in out:
            out.append(c)
    return out


async def wait_frames(page, needle: str, timeout_s: int = 30):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        for f in page.frames:
            if needle in (f.url or ""):
                return f
        await page.wait_for_timeout(400)
    return None


async def solve_recaptcha(page) -> str | None:
    await page.goto(f"{BASE}/verify?method=unknown", wait_until="domcontentloaded")
    await page.wait_for_timeout(5000)
    await page.screenshot(path=str(OUT / "v1.png"), full_page=True)

    anchor = await wait_frames(page, "api2/anchor", 35)
    if not anchor:
        log(t="no_anchor")
        return None
    box = await anchor.locator("body").bounding_box()
    log(t="anchor", box=box)
    if box:
        # checkbox left side
        await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
        await page.wait_for_timeout(1500)
        await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
    await page.wait_for_timeout(3500)
    await page.screenshot(path=str(OUT / "v2.png"), full_page=True)

    # maybe already solved
    tok = await page.evaluate(
        """() => {
          const el=document.querySelector('#g-recaptcha-response, textarea[name="g-recaptcha-response"]');
          return el && el.value && el.value.length>40 ? el.value : null;
        }"""
    )
    if tok:
        return tok

    bframe = await wait_frames(page, "api2/bframe", 15)
    if not bframe:
        # force challenge by clicking again
        if box:
            await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
        bframe = await wait_frames(page, "api2/bframe", 15)
    log(t="bframe", has=bool(bframe), url=(bframe.url[:90] if bframe else None))
    if not bframe:
        return None

    # open audio via JS click (bframe widgets often outside viewport for Playwright)
    try:
        clicked = await bframe.evaluate(
            """() => {
              const sels = ['#recaptcha-audio-button','.rc-button-audio','button[title*="audio" i]','#recaptcha-audio-button'];
              for (const s of sels) {
                const el = document.querySelector(s);
                if (el) { el.click(); return s; }
              }
              // fallback: buttons with audio icon
              const btns = [...document.querySelectorAll('button')];
              for (const b of btns) {
                if ((b.id||'').includes('audio') || (b.className||'').includes('audio') || (b.title||'').toLowerCase().includes('audio')) {
                  b.click(); return b.id||b.className;
                }
              }
              return null;
            }"""
        )
        log(t="audio_js_click", clicked=clicked)
    except Exception as e:
        log(t="audio_js_err", e=str(e)[:160])
    await page.wait_for_timeout(3000)

    src = None
    for _ in range(8):
        try:
            src = await bframe.evaluate(
                """() => {
                  const a=document.querySelector('audio');
                  if(a && a.src) return a.src;
                  const link=document.querySelector('.rc-audiochallenge-tdownload-link, a[href*="payload"]');
                  return link ? link.href : null;
                }"""
            )
        except Exception as e:
            log(t="src_err", e=str(e)[:100])
            src = None
        if src:
            break
        # reload audio
        try:
            await bframe.locator("#recaptcha-reload-button, .rc-button-reload").first.click(force=True, timeout=1500)
        except Exception:
            pass
        await page.wait_for_timeout(1000)
    log(t="src", src=(src or "")[:180])
    if not src:
        await page.screenshot(path=str(OUT / "v_noaudio.png"), full_page=True)
        return None

    audio_path = str(OUT / "rc2.mp3")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": HTTP_PROXY, "https": HTTP_PROXY})
    )
    req = urllib.request.Request(src, headers={"User-Agent": UA, "Referer": "https://www.recaptcha.net/"})
    with opener.open(req, timeout=60) as r:
        open(audio_path, "wb").write(r.read())
    answers = await asyncio.to_thread(asr_candidates, audio_path)
    log(t="answers", answers=answers)
    if not answers:
        return None

    async def submit_answer(ans: str) -> str | None:
        try:
            filled = await bframe.evaluate(
                """(a) => {
                  const inp = document.querySelector('#audio-response, input#audio-response');
                  if (!inp) return {ok:false, reason:'no-input'};
                  inp.focus();
                  inp.value = a;
                  inp.dispatchEvent(new Event('input', {bubbles:true}));
                  inp.dispatchEvent(new Event('change', {bubbles:true}));
                  const btn = document.querySelector('#recaptcha-verify-button');
                  if (btn) btn.click();
                  return {ok:true, value:inp.value, hasBtn:!!btn};
                }""",
                ans,
            )
            log(t="fill_verify_js", ans=ans, filled=filled)
        except Exception as e:
            log(t="fill_verify_err", e=str(e)[:180])
        await page.wait_for_timeout(4500)
        tok = await page.evaluate(
            """() => {
              const el=document.querySelector('#g-recaptcha-response, textarea[name="g-recaptcha-response"]');
              return el && el.value && el.value.length>40 ? el.value : null;
            }"""
        )
        if tok:
            return tok
        try:
            err = await bframe.evaluate(
                "() => (document.querySelector('.rc-audiochallenge-error-message, .rc-error')||{}).innerText || document.body.innerText.slice(0,200)"
            )
            log(t="rc_err", err=str(err)[:200])
        except Exception:
            pass
        return None

    # try each transcription candidate
    for ans in answers:
        tok = await submit_answer(ans)
        if tok:
            return tok

    # reload audio and try new clip a few times
    for attempt in range(4):
        try:
            await bframe.evaluate(
                """() => {
                  const b=document.querySelector('#recaptcha-reload-button, .rc-button-reload');
                  if (b) b.click();
                }"""
            )
        except Exception:
            pass
        await page.wait_for_timeout(2000)
        try:
            src2 = await bframe.evaluate(
                """() => {
                  const a=document.querySelector('audio');
                  if(a && a.src) return a.src;
                  const link=document.querySelector('.rc-audiochallenge-tdownload-link, a[href*="payload"]');
                  return link ? link.href : null;
                }"""
            )
        except Exception:
            src2 = None
        if not src2:
            continue
        with opener.open(
            urllib.request.Request(src2, headers={"User-Agent": UA, "Referer": "https://www.recaptcha.net/"}),
            timeout=60,
        ) as r:
            open(audio_path, "wb").write(r.read())
        answers = await asyncio.to_thread(asr_candidates, audio_path)
        log(t="answers_retry", attempt=attempt, answers=answers)
        for ans in answers:
            tok = await submit_answer(ans)
            if tok:
                return tok
    await page.screenshot(path=str(OUT / "v3.png"), full_page=True)
    return None


async def main():
    if not os.environ.get("DISPLAY"):
        os.environ["DISPLAY"] = ":99"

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
        page.set_default_timeout(45000)
        # prevent playwright driver crash on pageerror with empty location
        page.on("pageerror", lambda e: None)
        await page.context.add_cookies(
            [{"name": k, "value": v, "domain": ".zenmux.ai", "path": "/"} for k, v in COOKIES.items()]
        )

        token = None
        for i in range(4):
            log(t="attempt", n=i + 1)
            try:
                token = await solve_recaptcha(page)
            except Exception as e:
                log(t="solve_err", e=str(e)[:250])
                token = None
            if token:
                break
            # refresh session cookies from browser
            for c in await page.context.cookies():
                COOKIES[c["name"]] = c["value"]
            await page.wait_for_timeout(1000)

        if not token:
            raise RuntimeError("recaptcha token not obtained")
        log(t="token", n=len(token))

        # submit verification
        res = await page.evaluate(
            """async (token) => {
              const r = await fetch('/api/login/recaptcha/verification', {
                method:'POST', credentials:'include',
                headers:{'Content-Type':'application/json'},
                body: JSON.stringify({token})
              });
              return {st:r.status, body: await r.text(), url: location.href};
            }""",
            token,
        )
        log(t="submit", res=res)
        await page.wait_for_timeout(1500)
        info = await page.evaluate(
            """async () => {
              const r = await fetch('/api/user/info', {credentials:'include'});
              return await r.json();
            }"""
        )
        data = info.get("data") or {}
        log(
            t="user",
            needVerify=data.get("needVerify"),
            inWhiteList=data.get("inWhiteList"),
            email=data.get("email"),
        )
        for c in await page.context.cookies():
            COOKIES[c["name"]] = c["value"]
        (OUT / "session_cookies.json").write_text(json.dumps(COOKIES, indent=2), encoding="utf-8")
        (OUT / "after_recaptcha_info.json").write_text(
            json.dumps({"submit": res, "info": info}, indent=2)[:80000], encoding="utf-8"
        )

        if data.get("needVerify") is True:
            # offline retry
            st, raw = offline("POST", "/api/login/recaptcha/verification", COOKIES, {"token": token})
            log(t="offline_submit", st=st, body=raw[:300])
            st, raw = offline("GET", "/api/user/info", COOKIES)
            try:
                info = json.loads(raw)
                data = info.get("data") or {}
                log(t="user2", needVerify=data.get("needVerify"), inWhiteList=data.get("inWhiteList"))
            except Exception:
                pass

        if data.get("needVerify") is True:
            raise RuntimeError(f"still needVerify after recaptcha: {res}")

        # create PAYG key
        key = None
        # check if turnstile required for key create
        st, raw = offline("GET", "/api/api_key/create_turnstile_required", COOKIES)
        log(t="turnstile_required", st=st, body=raw[:300])
        need_ts = False
        try:
            need_ts = bool(json.loads(raw).get("data"))
        except Exception:
            pass

        create_body = {"name": "payg-auto"}
        if need_ts:
            # solve turnstile on payg page and include token if required
            await page.goto(f"{BASE}/platform/pay-as-you-go", wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)
            # click create to render captcha if any
            for sel in ['button:has-text("Create")', 'button:has-text("创建")', "button.ant-btn-primary"]:
                try:
                    loc = page.locator(sel)
                    if await loc.count():
                        await loc.first.click(timeout=2500)
                        break
                except Exception:
                    pass
            # wait turnstile
            for _ in range(30):
                ts = await page.evaluate(
                    """() => {
                      const el=document.querySelector('[name=cf-turnstile-response]');
                      return el && el.value && el.value.length>20 ? el.value : null;
                    }"""
                )
                if ts:
                    create_body["token"] = ts
                    break
                # click turnstile iframe
                for f in page.frames:
                    if "challenges.cloudflare.com" in (f.url or ""):
                        try:
                            box = await f.locator("body").bounding_box()
                            if box:
                                await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
                        except Exception:
                            pass
                await page.wait_for_timeout(1000)

        # create via page fetch (cookies/csrf intact)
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
        log(t="create_key", created=str(created)[:500])
        key = extract_key((created or {}).get("body") or "")
        if not key:
            # offline
            st, raw = offline("POST", "/api/api_key/create", COOKIES, create_body)
            log(t="create_offline", st=st, body=raw[:500])
            key = extract_key(raw)
        if not key:
            # list keys maybe already present
            st, raw = offline("GET", "/api/api_key/list", COOKIES)
            log(t="list", st=st, body=raw[:500])
            key = extract_key(raw)

        if not key:
            raise RuntimeError(f"key create failed: {created}")

        # free model call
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
                    "body": body[:600],
                }
                log(t="chat_fail", model=model, status=chat["status"], body=body[:220])

        final = {
            "ok": bool(chat and chat.get("ok")),
            "email": SESSION.get("email"),
            "key": key,
            "chat": chat,
            "needVerify": data.get("needVerify"),
            "inWhiteList": data.get("inWhiteList"),
            "recaptcha_submit": res,
        }
        (OUT / "success.json").write_text(json.dumps(final, indent=2)[:120000], encoding="utf-8")
        (OUT / "api_key.txt").write_text(key + "\n", encoding="utf-8")
        print("===SUCCESS===")
        print(json.dumps(final, indent=2)[:5000])
        if not final["ok"]:
            raise SystemExit(2)


if __name__ == "__main__":
    asyncio.run(main())
