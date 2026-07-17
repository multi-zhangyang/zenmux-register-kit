#!/usr/bin/env python3
import multiprocessing as mp
import os
import time

from mint_worker import main as mint_main
import batch_api as ba


def main():
    try:
        mp.set_start_method("spawn", force=True)
    except RuntimeError:
        pass
    q = mp.Queue(maxsize=4)
    stop = mp.Event()
    proxy = ba.ROTATE_PROXY
    ba.TS_POOL = q
    ba.TS_POOL_STOP = stop
    p = mp.Process(target=mint_main, args=(q, stop, proxy, 1), daemon=True)
    p.start()
    ba.TS_POOL_PROC = p
    print("pid", p.pid, flush=True)
    t0 = time.time()
    target = max(1, int(os.environ.get("POOL_TOKEN_COUNT", "1")))
    timeout = max(50.0, float(os.environ.get("POOL_TEST_TIMEOUT", str(45 * target))))
    tokens = 0
    while time.time() - t0 < timeout and tokens < target:
        print("tick", round(time.time() - t0, 1), "q", q.qsize(), "alive", p.is_alive(), flush=True)
        if q.qsize() >= 1:
            item = q.get()
            tokens += 1
            print("TOKEN", tokens, len(item["token"]), "elapsed", round(time.time() - t0, 1), flush=True)
        time.sleep(1)
    delay = float(os.environ.get("POOL_STOP_DELAY", "0"))
    if delay:
        print("stop_delay", delay, flush=True)
        time.sleep(delay)
    stop.set()
    p.join(timeout=6)
    if p.is_alive():
        p.terminate()
        p.join(timeout=2)
    ba.close_token_pool_handles()
    print("result", tokens == target, "tokens", tokens, "target", target, flush=True)
    if tokens != target:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
