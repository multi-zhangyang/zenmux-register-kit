#!/usr/bin/env python3
"""Test if Camoufox mint process + Playwright recaptcha process can run truly in parallel."""
import asyncio
import json
import multiprocessing as mp
import os
import sys
import time
import urllib.request

os.environ.setdefault("DISPLAY", ":99")
sys.path.insert(0, os.path.dirname(__file__))


def mint_worker(q):
    from batch_api import PROXY_POOL, mint_turnstile

    proxy = next(p for p in PROXY_POOL if p[0] == "JP")[1]
    t0 = time.time()
    try:
        tok = asyncio.run(mint_turnstile(proxy, count=1))
        q.put({"role": "mint", "ok": True, "n": len(tok), "wall": round(time.time() - t0, 1)})
    except Exception as e:
        q.put({"role": "mint", "ok": False, "e": str(e)[:160], "wall": round(time.time() - t0, 1)})


def pw_worker(q):
    """Just open zenmux verify page via playwright and wait a bit - no full solve."""
    async def run():
        from playwright.async_api import async_playwright
        from batch_api import PROXY_POOL, proxy_dict_playwright, UA_FF, BASE

        proxy = next(p for p in PROXY_POOL if p[0] == "JP")[1]
        t0 = time.time()
        async with async_playwright() as p:
            browser = await p.firefox.launch(headless=True)
            try:
                ctx = await browser.new_context(
                    proxy=proxy_dict_playwright(proxy),
                    user_agent=UA_FF,
                    viewport={"width": 1280, "height": 900},
                )
                page = await ctx.new_page()
                await page.goto(BASE + "/login?source=web", wait_until="domcontentloaded")
                await page.wait_for_timeout(8000)
                title = await page.title()
                return {"role": "pw", "ok": True, "title": title[:40], "wall": round(time.time() - t0, 1)}
            finally:
                await browser.close()

    t0 = time.time()
    try:
        q.put(asyncio.run(run()))
    except Exception as e:
        q.put({"role": "pw", "ok": False, "e": str(e)[:160], "wall": round(time.time() - t0, 1)})


def main():
    mp.set_start_method("spawn", force=True)
    q = mp.Queue()
    a = mp.Process(target=mint_worker, args=(q,))
    b = mp.Process(target=pw_worker, args=(q,))
    t0 = time.time()
    a.start(); b.start()
    a.join(timeout=120); b.join(timeout=120)
    out = []
    while not q.empty():
        out.append(q.get())
    print(json.dumps({"results": out, "wall": round(time.time() - t0, 1)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
