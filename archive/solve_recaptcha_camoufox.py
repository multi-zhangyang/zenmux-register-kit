#!/usr/bin/env python3
"""Solve ZenMux /verify reCAPTCHA audio via Camoufox + Vosk, then create PAYG key."""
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

from camoufox.async_api import AsyncCamoufox

OUT = Path("/path/to/zenmux-register-kit")
SESSION = json.loads((OUT / "result_partial.json").read_text())
COOKIES = dict(SESSION["cookies"])
HTTP_PROXY = "http://USER:PASS@127.0.0.1:31014"
VOSK_MODEL = "./models/vosk-model-small"
BASE = "https://zenmux.ai"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
API_VER = "2026-04-20"
FREE_MODELS = [
    "z-ai/glm-4.7-flash-free",
    "x-ai/grok-4.5-free",
    "z-ai/glm-4.6v-flash-free",
    "stepfun/step-3.7-flash-free",
]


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
        elif re.fullmatch(r"[0-9a-z]+", w):
            out.append(w)
    return "".join(out) if out else re.sub(r"[^a-z0-9]", "", text)


async def get_token(page) -> str | None:
    return await page.evaluate(
        """() => {
          const el = document.querySelector('#g-recaptcha-response, textarea[name="g-recaptcha-response"]');
          return el && el.value && el.value.length > 40 ? el.value : null;
        }"""
    )


async def solve(page) -> str | None:
    await page.goto(f"{BASE}/verify?method=unknown", wait_until="domcontentloaded")
    await page.wait_for_timeout(6000)
    await page.screenshot(path=str(OUT / "cfx_verify1.png"), full_page=True)

    # wait for anchor iframe
    for i in range(40):
        urls = [f.url for f in page.frames]
        if any("api2/anchor" in (u or "") for u in urls):
            log(t="anchor_ready", i=i)
            break
        await page.wait_for_timeout(500)

    # click checkbox in anchor frame by geometry
    for f in page.frames:
        if "api2/anchor" not in (f.url or ""):
            continue
        try:
            box = await f.locator("body").bounding_box()
            log(t="anchor_box", box=box)
            if box:
                # checkbox is left
                await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
                log(t="clicked_anchor")
        except Exception as e:
            log(t="anchor_err", e=str(e)[:160])
    await page.wait_for_timeout(4000)
    await page.screenshot(path=str(OUT / "cfx_verify2.png"), full_page=True)

    tok = await get_token(page)
    if tok:
        return tok

    # open audio challenge in bframe
    bframe = None
    for f in page.frames:
        if "api2/bframe" in (f.url or ""):
            bframe = f
            break
    if not bframe:
        # try clicking anchor again
        for f in page.frames:
            if "api2/anchor" in (f.url or ""):
                try:
                    box = await f.locator("body").bounding_box()
                    if box:
                        await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
                except Exception:
                    pass
        await page.wait_for_timeout(3000)
        for f in page.frames:
            if "api2/bframe" in (f.url or ""):
                bframe = f
                break
    log(t="bframe", has=bool(bframe), url=(bframe.url[:100] if bframe else None))
    if not bframe:
        return await get_token(page)

    # click audio button
    for sel in ["#recaptcha-audio-button", "button#recaptcha-audio-button", ".rc-button-audio", "#audio-button"]:
        try:
            loc = bframe.locator(sel)
            if await loc.count():
                await loc.first.click(timeout=3000, force=True)
                log(t="audio_click", sel=sel)
                break
        except Exception as e:
            log(t="audio_click_err", sel=sel, e=str(e)[:100])
    # also try geometry: audio button is usually left toolbar
    try:
        box = await bframe.locator("body").bounding_box()
        if box:
            # audio icon roughly bottom-left controls
            await page.mouse.click(box["x"] + 40, box["y"] + box["height"] - 40)
            log(t="audio_geom")
    except Exception:
        pass
    await page.wait_for_timeout(3000)
    await page.screenshot(path=str(OUT / "cfx_audio.png"), full_page=True)

    # get audio src
    src = None
    try:
        src = await bframe.evaluate(
            """() => {
              const a = document.querySelector('audio');
              if (a && a.src) return a.src;
              const link = document.querySelector('.rc-audiochallenge-tdownload-link, a[href*="payload/audio"]');
              return link ? link.href : null;
            }"""
        )
    except Exception as e:
        log(t="audio_src_err", e=str(e)[:160])
    log(t="audio_src", src=(src or "")[:200])
    if not src:
        # reload audio button once more
        try:
            await bframe.locator("#recaptcha-audio-button").click(force=True, timeout=2000)
            await page.wait_for_timeout(2000)
            src = await bframe.evaluate(
                """() => {
                  const a = document.querySelector('audio');
                  if (a && a.src) return a.src;
                  const link = document.querySelector('.rc-audiochallenge-tdownload-link, a[href*="payload/audio"]');
                  return link ? link.href : null;
                }"""
            )
            log(t="audio_src2", src=(src or "")[:200])
        except Exception as e:
            log(t="audio_retry_err", e=str(e)[:120])

    if not src:
        return await get_token(page)

    # download audio
    audio_path = str(OUT / "rc_audio.mp3")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": HTTP_PROXY, "https": HTTP_PROXY})
    )
    req = urllib.request.Request(
        src, headers={"User-Agent": UA, "Referer": "https://www.recaptcha.net/"}
    )
    with opener.open(req, timeout=60) as r:
        open(audio_path, "wb").write(r.read())
    log(t="audio_saved", size=os.path.getsize(audio_path))
    answer = await asyncio.to_thread(transcribe, audio_path)
    log(t="answer", answer=answer)
    if not answer:
        return None

    # fill and verify
    try:
        await bframe.fill("#audio-response", answer)
    except Exception:
        try:
            await bframe.locator("input#audio-response, #audio-response").fill(answer)
        except Exception as e:
            log(t="fill_err", e=str(e)[:120])
            # type via keyboard after focus
            try:
                await bframe.click("#audio-response")
                await page.keyboard.type(answer, delay=40)
            except Exception as e2:
                log(t="type_err", e=str(e2)[:120])
    try:
        await bframe.click("#recaptcha-verify-button", force=True, timeout=3000)
        log(t="verify_click")
    except Exception as e:
        log(t="verify_click_err", e=str(e)[:120])
    await page.wait_for_timeout(4000)
    await page.screenshot(path=str(OUT / "cfx_after_verify.png"), full_page=True)
    return await get_token(page)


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
        page.set_default_timeout(30000)
        # set cookies
        await page.context.add_cookies(
            [
                {
                    "name": k,
                    "value": v,
                    "domain": ".zenmux.ai",
                    "path": "/",
                }
                for k, v in COOKIES.items()
            ]
        )

        token = None
        for attempt in range(4):
            log(t="attempt", n=attempt + 1)
            try:
                token = await solve(page)
            except Exception as e:
                log(t="solve_err", e=str(e)[:250])
                token = None
            if token:
                break
            # reload challenge
            try:
                await page.reload()
            except Exception:
                pass
            await page.wait_for_timeout(1500)

        if not token:
            raise RuntimeError("no recaptcha token")
        log(t="token_ok", n=len(token))

        # refresh cookies
        for c in await page.context.cookies():
            COOKIES[c["name"]] = c["value"]

        # submit token via page fetch to keep same browser fingerprint/session
        res = await page.evaluate(
            """async (token) => {
              const r = await fetch('/api/login/recaptcha/verification', {
                method: 'POST', credentials: 'include',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({token})
              });
              return {st:r.status, body: await r.text()};
            }""",
            token,
        )
        log(t="recaptcha_submit", res=res)
        info = await page.evaluate(
            """async () => {
              const r = await fetch('/api/user/info', {credentials:'include'});
              return await r.json();
            }"""
        )
        need = (info.get("data") or {}).get("needVerify")
        wl = (info.get("data") or {}).get("inWhiteList")
        log(t="user", needVerify=need, inWhiteList=wl, email=(info.get("data") or {}).get("email"))
        (OUT / "after_recaptcha_info.json").write_text(
            json.dumps({"submit": res, "info": info}, indent=2)[:50000], encoding="utf-8"
        )

        # update cookies again
        for c in await page.context.cookies():
            COOKIES[c["name"]] = c["value"]
        (OUT / "session_cookies.json").write_text(json.dumps(COOKIES, indent=2), encoding="utf-8")

        if need is True:
            # try offline submit too
            st, raw = offline_request(
                "POST",
                "/api/login/recaptcha/verification",
                COOKIES,
                {"token": token},
            )
            log(t="offline_submit", st=st, body=raw[:300])
            st, raw = offline_request("GET", "/api/user/info", COOKIES)
            try:
                info2 = json.loads(raw)
                need = (info2.get("data") or {}).get("needVerify")
                wl = (info2.get("data") or {}).get("inWhiteList")
                log(t="user2", needVerify=need, inWhiteList=wl)
            except Exception:
                pass

        # create key: go to payg UI and/or probe APIs
        key = None
        if need is not True:
            # UI
            try:
                await page.goto(f"{BASE}/platform/pay-as-you-go", wait_until="domcontentloaded")
                await page.wait_for_timeout(3000)
                await page.screenshot(path=str(OUT / "payg_unlocked.png"), full_page=True)
                for sel in [
                    'button:has-text("Create")',
                    'button:has-text("创建")',
                    'button:has-text("Generate")',
                    "button.ant-btn-primary",
                ]:
                    try:
                        loc = page.locator(sel)
                        if await loc.count():
                            await loc.first.click(timeout=3000)
                            log(t="create_click", sel=sel)
                            await page.wait_for_timeout(2500)
                            break
                    except Exception:
                        pass
                html = await page.content()
                key = extract_key(html)
                # access_token page
                access = await page.evaluate(
                    """async () => {
                      const r = await fetch('/api/user/access_token', {credentials:'include'});
                      return await r.text();
                    }"""
                )
                log(t="access", body=(access or "")[:300])
                if not key:
                    key = extract_key(access or "")
            except Exception as e:
                log(t="payg_err", e=str(e)[:200])

            # API probes
            if not key:
                for method, path, data in [
                    ("GET", "/api/user/access_token", None),
                    ("GET", "/api/v1/management/keys", None),
                    ("POST", "/api/v1/management/keys", {"name": "payg-auto"}),
                    ("GET", "/api/keys", None),
                    ("POST", "/api/keys", {"name": "payg-auto"}),
                    ("POST", "/api/frontend/keys", {"name": "payg-auto"}),
                    ("GET", "/api/payment/transtion/get_credits", None),
                ]:
                    st, raw = offline_request(method, path, COOKIES, data)
                    log(t="probe", path=path, st=st, body=raw[:180])
                    k = extract_key(raw)
                    if k:
                        key = k
                        break
                    # maybe keys list empty -> create via page fetch unknown endpoints from network while on payg
                # while on payg, intercept network by evaluating create if UI exposes
                if not key:
                    # try page fetch common patterns
                    created = await page.evaluate(
                        """async () => {
                          const paths = [
                            ['POST','/api/v1/management/keys', {name:'payg-auto'}],
                            ['POST','/api/keys', {name:'payg-auto'}],
                            ['POST','/api/frontend/api_keys', {name:'payg-auto'}],
                            ['POST','/api/frontend/keys/create', {name:'payg-auto'}],
                            ['GET','/api/user/access_token', null],
                          ];
                          const out=[];
                          for (const [m,p,d] of paths) {
                            try {
                              const r = await fetch(p, {
                                method:m, credentials:'include',
                                headers: d?{'Content-Type':'application/json'}:{},
                                body: d?JSON.stringify(d):undefined
                              });
                              out.push({m,p,st:r.status, body:(await r.text()).slice(0,500)});
                            } catch(e) { out.push({m,p,err:String(e)}); }
                          }
                          return out;
                        }"""
                    )
                    log(t="page_probes", created=str(created)[:800])
                    for item in created or []:
                        k = extract_key(item.get("body") or "")
                        if k:
                            key = k
                            break

        # free model call
        chat = None
        if key:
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

        final = {
            "ok": bool(key and chat and chat.get("ok")),
            "email": SESSION.get("email"),
            "needVerify": need,
            "inWhiteList": wl,
            "key": key,
            "chat": chat,
            "recaptcha_submit": res,
        }
        (OUT / "success.json").write_text(json.dumps(final, indent=2)[:100000], encoding="utf-8")
        if key:
            (OUT / "api_key.txt").write_text(key + "\n", encoding="utf-8")
        print("===FINAL===")
        print(json.dumps(final, indent=2)[:5000])
        if not final["ok"]:
            raise SystemExit(2)


if __name__ == "__main__":
    asyncio.run(main())
