#!/usr/bin/env python3
import asyncio
import multiprocessing as mp
import os
import sys
import time

os.environ.setdefault("DISPLAY", ":99")
sys.path.insert(0, os.path.dirname(__file__))


def mint_proc(i, q):
    from batch_api import PROXY_POOL, mint_turnstile

    proxy = next(p for p in PROXY_POOL if p[0] == "JP")[1]
    t0 = time.time()
    try:
        tok = asyncio.run(mint_turnstile(proxy, count=1))
        q.put({"i": i, "ok": True, "n": len(tok), "wall": round(time.time() - t0, 1)})
    except Exception as e:
        q.put({"i": i, "ok": False, "e": str(e)[:160], "wall": round(time.time() - t0, 1)})


def main():
    mp.set_start_method("spawn", force=True)
    q = mp.Queue()
    ps = [mp.Process(target=mint_proc, args=(i, q)) for i in range(2)]
    t0 = time.time()
    for p in ps:
        p.start()
    for p in ps:
        p.join(timeout=120)
    out = []
    while not q.empty():
        out.append(q.get())
    print({"results": out, "wall": round(time.time() - t0, 1)})


if __name__ == "__main__":
    main()
