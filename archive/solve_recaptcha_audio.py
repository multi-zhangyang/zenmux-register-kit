#!/usr/bin/env python3
"""ZenMux needVerify: solve reCAPTCHA audio with Vosk, then mint PAYG key + free model call."""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path

from pydoll.browser import Chrome
from pydoll.browser.options import ChromiumOptions
from pydoll.protocol.fetch.events import FetchEvent

OUT = Path("/path/to/zenmux-register-kit")
SESSION_PATH = OUT / "result_partial.json"
SESSION = json.loads(SESSION_PATH.read_text())
COOKIES = SESSION["cookies"]
HTTP_PROXY = os.environ.get(
    "ZENMUX_HTTP_PROXY",
    "http://USER:PASS@127.0.0.1:8080",
)
PROXY_USER = "ipp"
PROXY_PASS = os.environ.get("PROXY_PASS","")
PROXY_SERVER = "127.0.0.1:31014"
VOSK_MODEL = "./models/vosk-model-small"
BASE = "https://zenmux.ai"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
)
API_VER = "2026-04-20"
FREE_MODELS = [
    "z-ai/glm-4.7-flash-free",
    "x-ai/grok-4.5-free",
    "z-ai/glm-4.6v-flash-free",
]


def log(**kw):
    kw["ts"] = round(time.time(), 2)
    print(json.dumps(kw, ensure_ascii=False)[:1000], flush=True)


def offline_request(method: str, path: str, cookies: dict, data: dict | None = None):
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


def extract_key(text: str) -> str | None:
    m = re.search(r"(sk-(?:ai|ss|mg)-[A-Za-z0-9_\-]{8,})", text or "")
    if m:
        return m.group(1)
    m = re.search(r"(sk-[A-Za-z0-9_\-]{16,})", text or "")
    return m.group(1) if m else None


def transcribe(path: str) -> str:
    wav = path + ".wav"
    subprocess.check_call(
        ["ffmpeg", "-y", "-i", path, "-ac", "1", "-ar", "16000", wav],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    from vosk import Model, KaldiRecognizer

    model = Model(VOSK_MODEL)
    wf = wave.open(wav, "rb")
    rec = KaldiRecognizer(model, wf.getframerate())
    parts = []
    while True:
        data = wf.readframes(4000)
        if not data:
            break
        if rec.AcceptWaveform(data):
            parts.append(json.loads(rec.Result()).get("text", ""))
    parts.append(json.loads(rec.FinalResult()).get("text", ""))
    text = " ".join(p for p in parts if p).strip().lower()
    # map spoken digits
    word_map = {
        "zero": "0",
        "one": "1",
        "two": "2",
        "three": "3",
        "four": "4",
        "five": "5",
        "six": "6",
        "seven": "7",
        "eight": "8",
        "nine": "9",
    }
    out = []
    for w in text.split():
        if w in word_map:
            out.append(word_map[w])
        elif re.fullmatch(r"[0-9]+", w):
            out.append(w)
        elif re.fullmatch(r"[a-z]+", w):
            out.append(w)
    # prefer alnum sequence without spaces for recaptcha audio
    joined = "".join(out) if out else re.sub(r"[^a-z0-9]", "", text)
    return joined or re.sub(r"\s+", "", text)


async def setup_proxy_auth(tab):
    await tab.enable_fetch_events(handle_auth=True)

    async def on_auth(event):
        try:
            params = event.get("params") or event
            request_id = params.get("requestId")
            if not request_id:
                return
            await tab.continue_with_auth(
                request_id=request_id,
                auth_challenge_response="ProvideCredentials",
                proxy_username=PROXY_USER,
                proxy_password=PROXY_PASS,
            )
        except Exception as e:
            log(t="auth_err", e=str(e)[:160])

    # pydoll event names may vary; register a few
    for ev in (
        getattr(FetchEvent, "AUTH_REQUIRED", None),
        "Fetch.authRequired",
        "auth_required",
    ):
        if not ev:
            continue
        try:
            await tab.on(ev, on_auth)
            log(t="auth_handler", ev=str(ev))
        except Exception as e:
            log(t="auth_on_err", ev=str(ev), e=str(e)[:100])


async def set_cookies(tab):
    cookie_params = []
    for name, value in COOKIES.items():
        cookie_params.append(
            {
                "name": name,
                "value": value,
                "domain": ".zenmux.ai",
                "path": "/",
                "url": BASE + "/",
            }
        )
    try:
        await tab.set_cookies(cookie_params)
        log(t="cookies_set", n=len(cookie_params))
    except Exception as e:
        log(t="cookies_err", e=str(e)[:200])
        # fallback navigate+js
        await tab.go_to(BASE + "/")
        for name, value in COOKIES.items():
            try:
                await tab.execute_script(
                    f"document.cookie={json.dumps(name+'='+value+'; path=/; domain=.zenmux.ai')}"
                )
            except Exception:
                pass


async def page_eval(tab, js: str, *args):
    # pydoll execute_script may accept function body
    return await tab.execute_script(js)


async def solve_once(tab) -> str | None:
    await tab.go_to(BASE + "/verify?method=unknown")
    await asyncio.sleep(6)
    await tab.take_screenshot(path=str(OUT / "recaptcha_start.png"))

    # wait for anchor iframe
    for i in range(40):
        try:
            src = await tab.page_source
        except Exception:
            src = ""
        if "api2/anchor" in (src or "") or "recaptcha" in (src or "").lower():
            break
        await asyncio.sleep(1)
    await tab.take_screenshot(path=str(OUT / "recaptcha_loaded.png"))

    # find iframe elements
    try:
        frames = await tab.find(tag_name="iframe", find_all=True, timeout=5, raise_exc=False)
    except Exception:
        frames = []
    log(t="iframe_count", n=len(frames or []))
    anchor_el = None
    for el in frames or []:
        try:
            src = await el.get_attribute("src")
        except Exception:
            src = ""
        log(t="iframe", src=(src or "")[:120])
        if src and "api2/anchor" in src:
            anchor_el = el
            break
    if not anchor_el and frames:
        # first recaptcha iframe
        for el in frames:
            try:
                src = await el.get_attribute("src")
            except Exception:
                src = ""
            if src and "recaptcha" in src:
                anchor_el = el
                break

    if anchor_el:
        try:
            # click checkbox area: left side of iframe
            box = await anchor_el.bounds
            # bounds may be property/method
            if callable(box):
                box = await box()
            log(t="anchor_bounds", box=str(box)[:200])
        except Exception as e:
            log(t="bounds_err", e=str(e)[:120])
            box = None
        try:
            await anchor_el.click()
            log(t="anchor_click")
        except Exception as e:
            log(t="anchor_click_err", e=str(e)[:160])
            # coordinate click
            try:
                await tab.mouse.click(640, 390)
            except Exception:
                pass
    else:
        # blind click center-ish
        try:
            await tab.mouse.click(640, 390)
            log(t="blind_click")
        except Exception as e:
            log(t="blind_click_err", e=str(e)[:120])

    await asyncio.sleep(4)
    await tab.take_screenshot(path=str(OUT / "recaptcha_after_check.png"))

    # open bframe and click audio button
    try:
        frames = await tab.find(tag_name="iframe", find_all=True, timeout=5, raise_exc=False)
    except Exception:
        frames = []
    bframe_el = None
    for el in frames or []:
        try:
            src = await el.get_attribute("src")
        except Exception:
            src = ""
        if src and "api2/bframe" in src:
            bframe_el = el
            break
    log(t="bframe", has=bool(bframe_el))

    if bframe_el:
        try:
            frame = await tab.get_frame(bframe_el)
            log(t="got_frame")
            # click audio button
            for sel_text in ("audio", "Audio"):
                try:
                    btn = await frame.find(id="recaptcha-audio-button", timeout=3, raise_exc=False)
                    if btn:
                        await btn.click()
                        log(t="audio_btn_id")
                        break
                except Exception as e:
                    log(t="audio_btn_err", e=str(e)[:120])
            try:
                btn = await frame.find(class_name="rc-button-audio", timeout=3, raise_exc=False)
                if btn:
                    await btn.click()
                    log(t="audio_btn_class")
            except Exception as e:
                log(t="audio_class_err", e=str(e)[:120])
            await asyncio.sleep(3)
            # download audio source
            try:
                audio = await frame.find(tag_name="audio", timeout=5, raise_exc=False)
                src = None
                if audio:
                    src = await audio.get_attribute("src")
                if not src:
                    # look for <a class="rc-audiochallenge-tdownload-link">
                    a = await frame.find(class_name="rc-audiochallenge-tdownload-link", timeout=3, raise_exc=False)
                    if a:
                        src = await a.get_attribute("href")
                log(t="audio_src", src=(src or "")[:180])
            except Exception as e:
                log(t="audio_src_err", e=str(e)[:160])
                src = None

            if src:
                # download via requests with proxy
                audio_path = str(OUT / "rc_audio.mp3")
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({"http": HTTP_PROXY, "https": HTTP_PROXY})
                )
                req = urllib.request.Request(src, headers={"User-Agent": UA, "Referer": "https://www.recaptcha.net/"})
                with opener.open(req, timeout=60) as r:
                    open(audio_path, "wb").write(r.read())
                log(t="audio_saved", path=audio_path, size=os.path.getsize(audio_path))
                answer = transcribe(audio_path)
                log(t="transcript", answer=answer)
                # type answer
                try:
                    inp = await frame.find(id="audio-response", timeout=5, raise_exc=False)
                    if inp:
                        await inp.click()
                        await inp.type_text(answer)
                        log(t="typed")
                    verify = await frame.find(id="recaptcha-verify-button", timeout=5, raise_exc=False)
                    if verify:
                        await verify.click()
                        log(t="verify_clicked")
                except Exception as e:
                    log(t="type_err", e=str(e)[:200])
                await asyncio.sleep(3)
        except Exception as e:
            log(t="frame_flow_err", e=str(e)[:250])

    await tab.take_screenshot(path=str(OUT / "recaptcha_after_audio.png"))
    # get token from page
    try:
        tok = await tab.execute_script(
            "() => { const el=document.querySelector('#g-recaptcha-response, textarea[name=\"g-recaptcha-response\"]'); return el && el.value ? el.value : null; }"
        )
    except Exception as e:
        log(t="token_err", e=str(e)[:160])
        tok = None
    # unwrap pydoll result shapes
    if isinstance(tok, dict):
        tok = tok.get("result") or tok.get("value") or tok.get("data") or str(tok)
        if isinstance(tok, dict) and "value" in tok:
            tok = tok["value"]
    log(t="g_token", has=bool(tok), n=len(tok) if isinstance(tok, str) else 0)
    return tok if isinstance(tok, str) and len(tok) > 40 else None


def submit_token(token: str, cookies: dict) -> dict:
    st, raw = offline_request(
        "POST", "/api/login/recaptcha/verification", cookies, {"token": token}
    )
    log(t="recaptcha_api", st=st, body=raw[:300])
    st2, info = offline_request("GET", "/api/user/info", cookies)
    need = None
    try:
        need = json.loads(info).get("data", {}).get("needVerify")
        wl = json.loads(info).get("data", {}).get("inWhiteList")
    except Exception:
        wl = None
    log(t="user_after", needVerify=need, inWhiteList=wl, body=info[:250])
    return {"verify": {"st": st, "body": raw}, "info": info, "needVerify": need, "inWhiteList": wl}


def create_key_and_chat(cookies: dict) -> dict:
    # probe key endpoints after verify
    probes = [
        ("GET", "/api/user/access_token"),
        ("GET", "/api/v1/management/keys"),
        ("POST", "/api/v1/management/keys", {"name": "payg-auto"}),
        ("GET", "/api/keys"),
        ("POST", "/api/keys", {"name": "payg-auto"}),
        ("GET", "/api/payment/transtion/get_credits"),
        ("GET", "/api/frontend/keys"),
        ("POST", "/api/frontend/keys", {"name": "payg-auto"}),
        ("GET", "/api/user/info"),
    ]
    found = {}
    key = None
    for item in probes:
        method, path = item[0], item[1]
        data = item[2] if len(item) > 2 else None
        st, raw = offline_request(method, path, cookies, data)
        found[f"{method} {path}"] = {"st": st, "body": raw[:500]}
        log(t="probe", path=path, st=st, body=raw[:160])
        k = extract_key(raw)
        if k:
            key = k
            break
    if not key:
        return {"ok": False, "probes": found}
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
                log(t="chat_ok", model=model, body=body[:250])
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
    return {"ok": bool(chat and chat.get("ok")), "key": key, "chat": chat, "probes": found}


async def main():
    if not os.environ.get("DISPLAY"):
        os.environ["DISPLAY"] = ":99"

    opts = ChromiumOptions()
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument(f"--proxy-server=http://{PROXY_SERVER}")
    opts.add_argument("--window-size=1280,900")
    opts.add_argument("--lang=en-US")

    async with Chrome(options=opts) as browser:
        tab = await browser.start()
        await setup_proxy_auth(tab)
        await set_cookies(tab)

        token = None
        for attempt in range(3):
            log(t="attempt", n=attempt + 1)
            try:
                token = await solve_once(tab)
            except Exception as e:
                log(t="solve_err", e=str(e)[:250])
                token = None
            if token:
                break
            await asyncio.sleep(2)

        if not token:
            # still try to read cookies and status
            try:
                cks = await tab.get_cookies()
                log(t="browser_cookies", n=len(cks or []))
            except Exception:
                pass
            raise RuntimeError("failed to obtain recaptcha token")

        result = submit_token(token, COOKIES)
        if result.get("needVerify") is True:
            # maybe success:true data:false means fail
            raise RuntimeError(f"still needVerify: {result}")

        # refresh cookies from browser if possible
        try:
            cks = await tab.get_cookies()
            for c in cks or []:
                if isinstance(c, dict) and c.get("name") and c.get("value"):
                    COOKIES[c["name"]] = c["value"]
        except Exception:
            pass

        final = create_key_and_chat(COOKIES)
        final["email"] = SESSION.get("email")
        final["recaptcha"] = result
        (OUT / "success.json").write_text(json.dumps(final, indent=2)[:100000], encoding="utf-8")
        if final.get("key"):
            (OUT / "api_key.txt").write_text(final["key"] + "\n", encoding="utf-8")
        print("===FINAL===")
        print(json.dumps(final, indent=2)[:4000])


if __name__ == "__main__":
    asyncio.run(main())
