#!/usr/bin/env python3
"""Fast session-first farming from the local cookie inventory.

This is the preferred high-throughput route when usable sessions already
exist: validate snapshots concurrently, start one persistent Turnstile mint
worker, then farm the live sessions without registering new accounts or
entering reCAPTCHA again.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import multiprocessing as mp
import os
import time
from pathlib import Path

import batch_api as ba
from farm_keys import farm_from_cookies
from session_inventory import discover_live_sessions, mask_email, record_session_outcome

RAW = ba.RAW
KEYS = ba.KEYS
KEYS_RUN = ba.KEYS_RUN
MULTI = RAW / "keys_multifarm.txt"


async def start_pool() -> mp.Process | None:
    """Start and warm the single persistent minter while inventory scans."""
    health = await asyncio.to_thread(ba.activate_remote_token_pool)
    if health:
        ba.log(
            t="wl_pool_remote",
            url=ba.TS_POOL_SERVICE_URL,
            qsize=health.get("queue_size"),
            worker_pid=health.get("worker_pid"),
        )
        return None
    try:
        try:
            mp.set_start_method("spawn", force=True)
        except RuntimeError:
            pass
        ba.TS_POOL = mp.Queue(maxsize=4)
        ba.TS_POOL_STOP = mp.Event()
        proc = mp.Process(
            target=ba._mint_pool_process_main,
            args=(ba.TS_POOL, ba.TS_POOL_STOP, ba.ROTATE_PROXY, 1),
            daemon=True,
        )
        proc.start()
        ba.TS_POOL_PROC = proc
        ba.log(t="wl_pool_start", pid=proc.pid)
        return proc
    except Exception as exc:
        ba.log(t="wl_pool_start_err", e=str(exc)[:160])
        return None


async def stop_pool(proc: mp.Process | None) -> None:
    if proc is None:
        if not ba.TS_POOL_REMOTE_ACTIVE:
            ba.close_token_pool_handles()
        return
    try:
        if ba.TS_POOL_STOP is not None:
            ba.TS_POOL_STOP.set()
        proc.join(timeout=4)
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=2)
        if proc.is_alive():
            proc.kill()
    except Exception as exc:
        ba.log(t="wl_pool_stop_err", e=str(exc)[:120])
    finally:
        ba.close_token_pool_handles()


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keys-per-session", type=int, default=10)
    parser.add_argument("--max-sessions", type=int, default=8)
    parser.add_argument("--scan-limit", type=int, default=120, help="cookie snapshots to inspect")
    parser.add_argument("--scan-workers", type=int, default=4, help="bounded status-check workers")
    args = parser.parse_args()
    if args.keys_per_session < 1:
        parser.error("--keys-per-session must be at least 1")
    if args.max_sessions < 1 or args.scan_limit < 1 or args.scan_workers < 1:
        parser.error("session/scan limits must be at least 1")

    if not os.environ.get("DISPLAY"):
        os.environ["DISPLAY"] = ":99"
    ba.ensure_ipp_pool()
    for path in (KEYS, KEYS_RUN, MULTI):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)

    # The scan is HTTP-bound.  Start token production first so its browser
    # launch is hidden behind the session inventory latency.
    pool_proc = await start_pool()
    t0 = time.time()
    try:
        sessions, records = await discover_live_sessions(
            RAW,
            limit=args.scan_limit,
            workers=args.scan_workers,
            max_sessions=args.max_sessions,
        )
        inventory = {
            "run_tag": ba.RUN_TAG,
            "checked": len(records),
            "live": len(sessions),
            "records": records,
        }
        (RAW / "last_session_inventory.json").write_text(
            json.dumps(inventory, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        ba.log(t="wl_sessions", checked=len(records), live=len(sessions))
        if not sessions:
            print(json.dumps({"ok": 0, "error": "no live whitelist sessions"}), flush=True)
            return

        total = 0
        outcomes = []
        for index, session in enumerate(sessions, 1):
            ba.log(
                t="farm_sess_start",
                n=index,
                of=len(sessions),
                email=mask_email(session.email),
                file=session.path.name,
                target=args.keys_per_session,
            )
            started = time.time()
            farm_stats: dict = {}
            keys = await farm_from_cookies(
                session.cookies,
                args.keys_per_session,
                email=session.email,
                stats=farm_stats,
            )
            count = len(keys)
            total += count
            health = record_session_outcome(RAW, session.path, count, farm_stats)
            outcomes.append(
                {
                    "file": session.path.name,
                    "email": mask_email(session.email),
                    "keys": count,
                    "wall_s": round(time.time() - started, 1),
                    "farm": farm_stats,
                    "health_score": health.get("score"),
                }
            )
            ba.log(t="farm_sess_done", n=index, keys=count)

        summary = {
            "run_tag": ba.RUN_TAG,
            "sessions": len(sessions),
            "keys_per_session": args.keys_per_session,
            "keys": total,
            "wall_s": round(time.time() - t0, 1),
            "sec_per_key": round((time.time() - t0) / total, 1) if total else None,
            "keys_file": str(KEYS),
            "outcomes": outcomes,
        }
        (RAW / "last_wl_farm_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(json.dumps(summary, ensure_ascii=False), flush=True)
    finally:
        await stop_pool(pool_proc)
        # A persistent-service browser belongs to systemd and must survive.
        ba.cleanup_orphan_browsers(kill_camoufox=not ba.TS_POOL_REMOTE_ACTIVE)


if __name__ == "__main__":
    asyncio.run(main())
