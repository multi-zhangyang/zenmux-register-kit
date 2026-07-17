#!/usr/bin/env python3
"""ZenMux: MoEmail signup -> Turnstile -> email code -> PAYG key -> free model call."""
from __future__ import annotations

import asyncio
import json
import os
import random
import re
import string
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from camoufox.async_api import AsyncCamoufox

OUT = Path(os.environ.get("ZENMUX_OUT", "/path/to/zenmux-register-kit"))
OUT.mkdir(parents=True, exist_ok=True)

MOEMAIL_KEY = os.environ.get("MOEMAIL_KEY", "YOUR_TEMP_MAIL_API_KEY")
MOEMAIL = "https://YOUR_TEMP_MAIL_API_BASE"
HTTP_PROXY = os.environ.get(
    "ZENMUX_HTTP_PROXY",
    "http://USER:PASS@127.0.0.1:31014",
)
BASE = "https://zenmux.ai"
SITEKEY = "0x4AAAAAAB3vWB8HhhtIcASj"
API_VER = "2026-04-20"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
)
DOMAINS = [
    "fofa.dev",
    "turn.email",
    "ordinalize.me",
    "educations.me",
    "cardinalize.me",
    "zyzy.dev",
    "juanle.me",
    "zmaster.dev",
    "11408.me",
    "9527.email",
]
FREE_MODELS = [
    "z-ai/glm-4.7-flash-free",
    "xiaomi/mimo-v2-flash",
    "google/gemini-3-flash-preview-free",
    "x-ai/grok-4.5-free",
    "z-ai/glm-4.6v-flash-free",
]


def extract_key(text: str) -> str | None:
    if not text:
        return None
    m = re.search(r"(sk-(?:ai|ss|mg)-[A-Za-z0-9_\-]{8,})", text)
    if m:
        return m.group(1)
    m = re.search(r"(sk-[A-Za-z0-9_\-]{16,})", text)
    return m.group(1) if m else None


def offline_request(
    method: str,
    path: str,
    cookies: dict,
    data: dict | None = None,
    timeout: int = 45,
):
    ctoken = cookies.get("ctoken") or ""
    url = BASE + path
    if ctoken:
        joiner = "&" if "?" in url else "?"
        url = f"{url}{joiner}ctoken={urllib.parse.quote(ctoken)}"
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
        with opener.open(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return r.status, raw
    except Exception as e:
        raw = e.read().decode("utf-8", "replace") if hasattr(e, "read") else str(e)
        return getattr(e, "code", None), raw


def offline_get_key(cookies: dict) -> tuple[str | None, dict]:
    out = {}
    # accept agreement if needed
    st, raw = offline_request("GET", "/api/user/agreement/status", cookies)
    out["agreement_status"] = {"st": st, "body": raw[:500]}
    try:
        j = json.loads(raw)
        if j.get("success") and isinstance(j.get("data"), dict):
            # if not accepted, try accept
            if not j["data"].get("accepted", True):
                st2, raw2 = offline_request(
                    "POST",
                    "/api/user/agreement/accept",
                    cookies,
                    {"accepted": True},
                )
                out["agreement_accept"] = {"st": st2, "body": raw2[:300]}
    except Exception:
        pass

    st, raw = offline_request("GET", "/api/user/access_token", cookies)
    out["access_token"] = {"st": st, "body": raw[:1000]}
    key = extract_key(raw)
    if key:
        return key, out

    # probe common key endpoints
    probes = [
        ("GET", "/api/user/access_token"),
        ("POST", "/api/user/access_token", {"name": "payg-auto"}),
        ("GET", "/api/v1/management/keys"),
        ("POST", "/api/v1/management/keys", {"name": "payg-auto"}),
        ("GET", "/api/payment/transtion/get_credits"),
        ("GET", "/api/user/info"),
    ]
    for item in probes:
        method, path = item[0], item[1]
        data = item[2] if len(item) > 2 else None
        st, raw = offline_request(method, path, cookies, data)
        out[f"{method}:{path}"] = {"st": st, "body": raw[:500]}
        k = extract_key(raw)
        if k:
            return k, out
    return None, out


def log(**kw):
    kw["ts"] = round(time.time(), 2)
    print(json.dumps(kw, ensure_ascii=False)[:900], flush=True)


def parse_proxy(url: str) -> dict:
    u = urllib.parse.urlparse(url)
    d = {"server": f"http://{u.hostname}:{u.port}"}
    if u.username:
        d["username"] = urllib.parse.unquote(u.username)
    if u.password:
        d["password"] = urllib.parse.unquote(u.password)
    return d


def moemail(method: str, path: str, data: dict | None = None, timeout: int = 45):
    headers = {
        "X-API-Key": MOEMAIL_KEY,
        "User-Agent": UA,
        "Accept": "application/json",
    }
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        MOEMAIL + path, data=body, headers=headers, method=method
    )
    # MoEmail often blocks datacenter; try direct first, then proxy
    for use_proxy in (False, True):
        try:
            if use_proxy:
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler(
                        {"http": HTTP_PROXY, "https": HTTP_PROXY}
                    )
                )
                with opener.open(req, timeout=timeout) as r:
                    return r.status, json.loads(r.read().decode())
            else:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return r.status, json.loads(r.read().decode())
        except Exception as e:
            last = e
            continue
    raise last  # type: ignore


def create_mailbox() -> tuple[str, str, str]:
    name = "zx" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    last_err = None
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
            last_err = data
        except Exception as e:
            last_err = str(e)
    raise RuntimeError(f"mailbox failed: {last_err}")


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
            # sort by sent_at/received_at if present
            def key(m):
                return m.get("sent_at") or m.get("received_at") or m.get("createdAt") or 0

            msgs = sorted(msgs, key=key, reverse=True)
            for m in msgs:
                blob = " ".join(
                    str(m.get(k) or "")
                    for k in ("subject", "text", "html", "body", "content")
                )
                codes = re.findall(r"\b(\d{6})\b", blob)
                if codes:
                    log(t="otp", code=codes[0], subject=(m.get("subject") or "")[:80])
                    return codes[0]
            log(t="otp_wait", n=len(msgs))
        except Exception as e:
            log(t="otp_err", e=str(e)[:160])
        time.sleep(4)
    raise TimeoutError("otp timeout")


async def click_turnstile(page) -> None:
    # Prefer geometric click on CF challenge iframe (checkbox is left side).
    for frame in page.frames:
        if "challenges.cloudflare.com" not in (frame.url or ""):
            continue
        try:
            box = await frame.locator("body").bounding_box()
            if box:
                x = box["x"] + 28
                y = box["y"] + box["height"] / 2
                await page.mouse.click(x, y)
                log(t="ts_click_frame", x=x, y=y, url=(frame.url or "")[:80])
                return
        except Exception as e:
            log(t="ts_frame_err", e=str(e)[:100])
    try:
        host = page.locator(
            'iframe[src*="challenges.cloudflare.com"], .cf-turnstile, [data-sitekey]'
        )
        if await host.count():
            box = await host.first.bounding_box()
            if box:
                await page.mouse.click(box["x"] + 30, box["y"] + box["height"] / 2)
                log(t="ts_click_host", box=box)
    except Exception as e:
        log(t="ts_host_err", e=str(e)[:100])


async def wait_turnstile_token(page, timeout_s: int = 90) -> str | None:
    deadline = time.time() + timeout_s
    clicked = False
    while time.time() < deadline:
        try:
            token = await page.evaluate(
                """() => {
                  const sels = [
                    'input[name="cf-turnstile-response"]',
                    'textarea[name="cf-turnstile-response"]',
                    '[name="cf-turnstile-response"]'
                  ];
                  for (const s of sels) {
                    const el = document.querySelector(s);
                    if (el && el.value && el.value.length > 20) return el.value;
                  }
                  if (window.__turnstileToken) return window.__turnstileToken;
                  return null;
                }"""
            )
            if token:
                return token
        except Exception:
            pass
        if not clicked or int(time.time()) % 4 == 0:
            await click_turnstile(page)
            clicked = True
        await asyncio.sleep(1.0)
    return None


async def browser_login_and_key(email: str, mailbox_id: str) -> dict:
    proxy = parse_proxy(HTTP_PROXY)
    events: list = []
    result: dict = {"email": email, "mailbox_id": mailbox_id}

    async with AsyncCamoufox(
        headless="virtual",
        humanize=True,
        os="windows",
        geoip=True,
        proxy=proxy,
        window=(1280, 720),
    ) as browser:
        page = await browser.new_page(no_viewport=True)
        page.set_default_timeout(60000)

        # capture network for access_token / code verify
        captured: dict = {}

        async def on_response(resp):
            try:
                url = resp.url
                if any(
                    k in url
                    for k in (
                        "/api/login/email/code/",
                        "/api/user/",
                        "/api/login/recaptcha",
                        "access_token",
                    )
                ):
                    try:
                        body = await resp.text()
                    except Exception:
                        body = ""
                    captured.setdefault("resps", []).append(
                        {
                            "url": url,
                            "st": resp.status,
                            "body": body[:2000],
                        }
                    )
                    log(t="net", url=url[:120], st=resp.status, clip=body[:180])
            except Exception:
                pass

        page.on("response", on_response)

        log(t="goto_login")
        await page.goto(f"{BASE}/login", wait_until="domcontentloaded")
        await page.wait_for_timeout(2500)
        await page.screenshot(path=str(OUT / "login.png"), full_page=True)

        # step1: choose email login (UI may be en/es/zh)
        chosen = False
        for sel in [
            'button.emailMethod-7IbOUqfl',
            'button.methodButton-e3IB1W41.emailMethod-7IbOUqfl',
            'button:has-text("Email")',
            'button:has-text("email")',
            'button:has-text("邮箱")',
            'button:has-text("Correo")',
        ]:
            try:
                loc = page.locator(sel)
                if await loc.count():
                    await loc.first.click(timeout=5000, force=True)
                    log(t="choose_email", sel=sel)
                    chosen = True
                    break
            except Exception as e:
                log(t="choose_email_err", sel=sel, e=str(e)[:80])
        if not chosen:
            # click third method button by index
            try:
                btns = page.locator("button.methodButton-e3IB1W41")
                n = await btns.count()
                log(t="method_btns", n=n)
                if n >= 3:
                    await btns.nth(2).click(force=True, timeout=5000)
                    chosen = True
                    log(t="choose_email", sel="nth(2)")
            except Exception as e:
                log(t="choose_email_nth_err", e=str(e)[:100])
        await page.wait_for_timeout(2000)
        await page.screenshot(path=str(OUT / "login_email_step.png"), full_page=True)

        # fill email
        email_sel = (
            'input[type="email"], input[name="email"], #email, input[placeholder*="mail" i]'
        )
        await page.wait_for_selector(email_sel, timeout=45000)
        await page.fill(email_sel, email)
        await page.wait_for_timeout(800)

        # wait turnstile token after render
        token = await wait_turnstile_token(page, 50)
        log(t="turnstile", has=bool(token), n=len(token or ""))

        # ensure turnstile solved first (send button disabled until then)
        if not token:
            token = await wait_turnstile_token(page, 50)
            log(t="turnstile2", has=bool(token), n=len(token or ""))
        await page.wait_for_timeout(800)

        async def click_send() -> bool:
            for sel in [
                'button:has-text("Enviar Correo")',
                'button:has-text("Send Email")',
                'button:has-text("Send")',
                'button:has-text("发送")',
                'button:has-text("发送邮件")',
                'button:has-text("Continue")',
                'button:has-text("继续")',
                'button[type="submit"]',
                "button.ant-btn-primary",
            ]:
                try:
                    loc = page.locator(sel)
                    if not await loc.count():
                        continue
                    txt = (await loc.first.inner_text()).lower()
                    if any(k in txt for k in ("google", "github", "back", "atrás", "返回")):
                        continue
                    disabled = await loc.first.is_disabled()
                    log(t="send_btn", sel=sel, txt=txt[:40], disabled=disabled)
                    if disabled:
                        continue
                    await loc.first.click(timeout=3000)
                    return True
                except Exception as e:
                    log(t="click_err", sel=sel, e=str(e)[:80])
            return False

        clicked = await click_send()
        if not clicked and token:
            # re-enable wait then try again
            await page.wait_for_timeout(1500)
            clicked = await click_send()
        if not clicked:
            await page.press(email_sel, "Enter")

        # wait for code input or network send success
        code_sel = (
            'input[name="code"], input[placeholder*="code" i], input[placeholder*="验证" i], '
            'input[maxlength="6"]'
        )
        got_send = False
        for _ in range(50):
            for r in captured.get("resps", []):
                if "code/send" in r["url"]:
                    log(t="send_resp", st=r["st"], body=(r.get("body") or "")[:180])
                    if r["st"] in (200, 201):
                        got_send = True
            if await page.locator(code_sel).count():
                got_send = True
                break
            await page.wait_for_timeout(1000)
        log(t="send_state", got=got_send, nets=len(captured.get("resps", [])))
        await page.screenshot(path=str(OUT / "after_send.png"), full_page=True)
        if not got_send:
            # dump page text for debug
            try:
                txt = await page.inner_text("body")
                log(t="page_text", clip=txt[:300])
            except Exception:
                pass

        # poll email OTP outside browser (blocking in thread)
        code = await asyncio.to_thread(poll_code, mailbox_id, 180)
        result["code"] = code

        # Prefer pure API verify with browser cookies to avoid SPA crash after login.
        cookies = await page.context.cookies()
        cookie_map = {c["name"]: c["value"] for c in cookies}
        ctoken = cookie_map.get("ctoken")
        result["cookies_before_verify"] = cookie_map
        result["ctoken"] = ctoken

        # fill code in UI (may auto-verify)
        try:
            if await page.locator(code_sel).count():
                await page.fill(code_sel, code)
            else:
                await page.keyboard.type(code, delay=50)
        except Exception as e:
            log(t="fill_code_err", e=str(e)[:120])

        # also fire verify API from page context (same session / csrf)
        try:
            verify = await page.evaluate(
                """async (payload) => {
                  const r = await fetch('/api/login/email/code/verify', {
                    method: 'POST',
                    credentials: 'include',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify(payload)
                  });
                  return {st:r.status, body: await r.text()};
                }""",
                {"email": email, "code": code},
            )
            log(t="verify_api", st=verify.get("st"), body=(verify.get("body") or "")[:250])
            result["verify_api"] = verify
        except Exception as e:
            log(t="verify_api_err", e=str(e)[:160])

        # wait briefly for set-cookie / session upgrade
        for _ in range(15):
            ok = any(
                "code/verify" in r["url"] and r["st"] == 200
                for r in captured.get("resps", [])
            ) or bool(result.get("verify_api", {}).get("st") == 200)
            if ok:
                break
            await page.wait_for_timeout(500)

        # refresh cookies ASAP before SPA navigates / confetti crash
        try:
            cookies = await page.context.cookies()
        except Exception as e:
            log(t="cookie_refresh_err", e=str(e)[:120])
        cookie_map = {c["name"]: c["value"] for c in cookies}
        cookie_hdr = "; ".join(f"{k}={v}" for k, v in cookie_map.items())
        ctoken = cookie_map.get("ctoken") or ctoken
        result["cookies"] = cookie_map
        result["ctoken"] = ctoken
        result["cookie_hdr"] = cookie_hdr
        (OUT / "session_cookies.json").write_text(
            json.dumps(cookie_map, indent=2), encoding="utf-8"
        )

        # fetch access token + user info via page, but tolerate browser death
        key = None
        try:
            access = await page.evaluate(
                """async () => {
                  const r = await fetch('/api/user/access_token', {credentials:'include'});
                  return {st:r.status, body: await r.text()};
                }"""
            )
            log(t="access_token", st=access.get("st"), body=(access.get("body") or "")[:400])
            result["access_raw"] = access
            key = extract_key(access.get("body") or "")
        except Exception as e:
            log(t="access_token_err", e=str(e)[:160])

        try:
            info = await page.evaluate(
                """async () => {
                  const r = await fetch('/api/user/info', {credentials:'include'});
                  return {st:r.status, body: await r.text()};
                }"""
            )
            result["user_info"] = info
            log(t="user_info", st=info.get("st"), body=(info.get("body") or "")[:300])
        except Exception as e:
            log(t="user_info_err", e=str(e)[:160])

        # UI create key if still missing and browser alive
        if not key:
            try:
                log(t="goto_payg")
                await page.goto(
                    f"{BASE}/platform/pay-as-you-go",
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
                await page.wait_for_timeout(2500)
                await page.screenshot(path=str(OUT / "payg.png"), full_page=True)
                for sel in [
                    'button:has-text("Create")',
                    'button:has-text("创建")',
                    'button:has-text("Generate")',
                    'button:has-text("API Key")',
                    "button.ant-btn-primary",
                ]:
                    try:
                        loc = page.locator(sel)
                        if await loc.count():
                            await loc.first.click(timeout=2500)
                            log(t="create_click", sel=sel)
                            await page.wait_for_timeout(2000)
                            break
                    except Exception:
                        pass
                html = await page.content()
                key = extract_key(html)
                access2 = await page.evaluate(
                    """async () => {
                      const r = await fetch('/api/user/access_token', {credentials:'include'});
                      return {st:r.status, body: await r.text()};
                    }"""
                )
                result["access_raw2"] = access2
                log(
                    t="access_token2",
                    st=access2.get("st"),
                    body=(access2.get("body") or "")[:400],
                )
                if not key:
                    key = extract_key(access2.get("body") or "")
            except Exception as e:
                log(t="payg_ui_err", e=str(e)[:200])

        # offline cookie-based fallback for access_token / possible key endpoints
        if not key and cookie_hdr:
            key, offline = offline_get_key(cookie_map)
            result["offline"] = offline
            log(t="offline_key", has=bool(key), offline=str(offline)[:300])

        result["key"] = key
        result["nets"] = captured.get("resps", [])[-30:]
        (OUT / "result_partial.json").write_text(
            json.dumps(result, indent=2, ensure_ascii=False)[:80000], encoding="utf-8"
        )
        return result


def call_free_model(key: str) -> dict:
    proxy = urllib.request.ProxyHandler({"http": HTTP_PROXY, "https": HTTP_PROXY})
    opener = urllib.request.build_opener(proxy)
    last = {}
    for model in FREE_MODELS:
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": "Reply with exactly: pong"}],
            "max_tokens": 32,
            "temperature": 0,
        }
        req = urllib.request.Request(
            f"{BASE}/api/v1/chat/completions",
            data=json.dumps(payload).encode(),
            method="POST",
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "User-Agent": UA,
                "Accept": "application/json",
            },
        )
        try:
            with opener.open(req, timeout=90) as r:
                body = r.read().decode()
                log(t="chat_ok", model=model, st=r.status, body=body[:300])
                return {"ok": True, "model": model, "status": r.status, "body": body}
        except Exception as e:
            body = e.read().decode() if hasattr(e, "read") else str(e)
            last = {
                "ok": False,
                "model": model,
                "status": getattr(e, "code", None),
                "body": body[:800],
            }
            log(t="chat_fail", **{k: last[k] for k in last if k != "body"}, body=body[:200])
    return last


async def main():
    if not os.environ.get("DISPLAY"):
        os.environ["DISPLAY"] = ":99"
    email, mid, domain = create_mailbox()
    try:
        rec = await browser_login_and_key(email, mid)
        key = rec.get("key")
        if not key:
            # last chance: parse nets
            for r in rec.get("nets") or []:
                m = re.search(r"(sk-(?:ai|ss|mg)-[A-Za-z0-9_\-]+)", r.get("body") or "")
                if m:
                    key = m.group(1)
                    break
        if not key:
            raise RuntimeError(f"no key; access={rec.get('access_raw')}")
        chat = call_free_model(key)
        final = {
            "ok": bool(chat.get("ok")),
            "email": email,
            "domain": domain,
            "key": key,
            "chat": chat,
            "user_info": rec.get("user_info"),
        }
        (OUT / "success.json").write_text(
            json.dumps(final, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        (OUT / "api_key.txt").write_text(key + "\n", encoding="utf-8")
        print("===SUCCESS===")
        print(json.dumps(final, indent=2, ensure_ascii=False)[:4000])
    finally:
        delete_mailbox(mid)


if __name__ == "__main__":
    asyncio.run(main())
