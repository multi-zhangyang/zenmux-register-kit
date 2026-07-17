#!/usr/bin/env python3
"""ZenMux FAST path: register+RC once, then farm many keys per whitelist session.

Why this is faster:
  - Old: every key pays full register+recaptcha (~90-120s)
  - New: one whitelist session farms N keys with only Turnstile (~10-15s/key amortized)

Outputs append to:
  - out/keys_api_v2.txt
  - out/keys_api_v2_<timestamp>.txt
  - out/keys_multifarm.txt
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from pathlib import Path

import batch_api as ba

RAW = ba.RAW
KEYS = ba.KEYS
KEYS_RUN = ba.KEYS_RUN
MULTI = RAW / "keys_multifarm.txt"
SESSIONS = RAW / "farm_sessions.jsonl"


def save_keys(keys: list[str], meta: dict | None = None):
    """Durably save newly minted keys and/or an outcome record.

    Metadata-only calls are intentional: a failed or zero-key session is
    still decisive evidence when tuning the registration/farming split.
    """
    if not keys and meta is None:
        return
    with ba.output_lock():
        if keys:
            for path in (KEYS, KEYS_RUN, MULTI):
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as f:
                    for k in keys:
                        f.write(k.strip() + "\n")
                    f.flush()
                    os.fsync(f.fileno())
        if meta is not None:
            SESSIONS.parent.mkdir(parents=True, exist_ok=True)
            with SESSIONS.open("a", encoding="utf-8") as f:
                f.write(json.dumps(meta, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
    ba.log(t="farm_saved", n=len(keys), keys_file=str(KEYS.name), multi=str(MULTI.name))


async def farm_from_cookies(
    cookies: dict,
    n_keys: int,
    email: str = "",
    stats: dict | None = None,
) -> list[str]:
    """Mint turnstile tokens and create keys from an already-whitelisted session."""
    keys: list[str] = []
    t0 = time.time()
    attempts = 0
    consecutive_failures = 0
    total_create_failures = 0
    max_failures = max(1, int(os.environ.get("FARM_MAX_CONSECUTIVE_FAILURES", "3")))
    max_attempts = max(n_keys, int(os.environ.get("FARM_MAX_ATTEMPTS", str(n_keys * 3))))
    stop_reason = "target_reached"
    while len(keys) < n_keys and attempts < max_attempts:
        need = min(3, n_keys - len(keys))
        toks: list[str] = []
        token_source = "direct"
        # During a supervised run the long-lived pool is already producing
        # fresh tokens.  Consume one-at-a-time so a token is never held while
        # two older siblings are being created; this is both faster and less
        # susceptible to the observed turnstile expiry tail.
        if ba.token_pool_configured():
            try:
                toks.append(
                    await ba.take_ts_token(
                        timeout_s=35, allow_local_mint=False, pool_grace_s=0
                    )
                )
                token_source = "pool"
            except Exception as e:
                ba.log(t="farm_pool_empty", e=str(e)[:140], have=len(keys))
                # Never start a second Camoufox while the persistent minter is
                # alive.  The old 12/20-second timeout raced the first token by
                # milliseconds in live runs, then launched a direct browser in
                # parallel and turned an 8.7s create into a 49s create.
                if ba.token_pool_alive() is True:
                    stop_reason = "token_pool_timeout"
                    if stats is not None:
                        stats.update(
                            attempts=attempts,
                            create_failures=total_create_failures,
                            stop_reason=stop_reason,
                            wall_s=round(time.time() - t0, 1),
                        )
                    return keys
        # Keep the old three-at-once Camoufox path as a standalone/resume
        # fallback (farm_from_wl does not start a pool).
        if not toks:
            try:
                minted = await ba.mint_turnstile(ba.ROTATE_PROXY, count=need)
                toks = [minted] if isinstance(minted, str) else list(minted)
            except Exception as e:
                ba.log(t="farm_mint_err", e=str(e)[:160], have=len(keys))
                await asyncio.sleep(1.0)
                try:
                    minted = await ba.mint_turnstile(ba.ROTATE_PROXY, count=1)
                    toks = [minted] if isinstance(minted, str) else list(minted)
                except Exception as e2:
                    ba.log(t="farm_mint_err2", e=str(e2)[:160])
                    stop_reason = "mint_failed"
                    break
        for ts in toks:
            attempts += 1
            try:
                key = await asyncio.to_thread(ba.api_create_key, cookies, ts, ba.ROTATE_PROXY)
                keys.append(key)
                consecutive_failures = 0
                ba.log(
                    t="farm_key",
                    n=len(keys),
                    target=n_keys,
                    key=key[:28] + "...",
                    email=email,
                    token_source=token_source,
                    wall=round(time.time() - t0, 1),
                )
                # incremental save so crashes don't lose keys
                save_keys([key])
            except Exception as e:
                consecutive_failures += 1
                total_create_failures += 1
                ba.log(t="farm_create_err", e=str(e)[:180], email=email)
                # session may have expired / rate limited
                st, raw, cookies = ba.http(
                    "GET", "/api/user/info", cookies, timeout=12, proxy=ba.ROTATE_PROXY
                )
                try:
                    ud = json.loads(raw).get("data") or {}
                except Exception:
                    ud = {}
                ba.log(
                    t="farm_session",
                    st=st,
                    need=ud.get("needVerify"),
                    wl=ud.get("inWhiteList"),
                )
                if ud.get("needVerify") is True and ud.get("inWhiteList") is not True:
                    stop_reason = "session_not_whitelisted"
                    if stats is not None:
                        stats.update(
                            attempts=attempts,
                            create_failures=total_create_failures,
                            stop_reason=stop_reason,
                            wall_s=round(time.time() - t0, 1),
                        )
                    return keys
                if consecutive_failures >= max_failures:
                    stop_reason = "create_failure_budget"
                    ba.log(
                        t="farm_abort",
                        reason=stop_reason,
                        failures=consecutive_failures,
                        attempts=attempts,
                        keys=len(keys),
                    )
                    if stats is not None:
                        stats.update(
                            attempts=attempts,
                            create_failures=total_create_failures,
                            stop_reason=stop_reason,
                            wall_s=round(time.time() - t0, 1),
                        )
                    return keys
                await asyncio.sleep(min(6.0, 0.8 * consecutive_failures))
            if attempts >= max_attempts:
                break
    if len(keys) < n_keys and stop_reason == "target_reached":
        stop_reason = "attempt_budget"
    if stats is not None:
        stats.update(
            attempts=attempts,
            create_failures=total_create_failures,
            stop_reason=stop_reason,
            wall_s=round(time.time() - t0, 1),
        )
    return keys


async def register_one_whitelisted(idx: int, domains: list[str]) -> tuple[dict, dict] | None:
    """Run login+RC only; return (cookies, rec) if whitelisted."""
    rec = await ba.run_one(idx, domains, skip_chat=True)
    # run_one already creates 1 key and appends account; we re-load cookies from disk if ok
    if not rec.get("ok"):
        return None
    # find newest cookies for this idx if saved, else reconstruct not possible
    # Better: modify flow to return cookies. For now re-login is expensive;
    # we patch by reading last cookies dump or by storing in rec.
    return rec  # cookies not in rec currently


async def register_keep_cookies(idx: int, domains: list[str]) -> tuple[dict, dict] | None:
    """Custom register path that keeps cookies for farming (does NOT create key yet)."""
    t0 = time.time()
    rec: dict = {
        "idx": idx,
        "ok": False,
        "ts": time.time(),
        "mode": "farm-register",
        "run_tag": ba.RUN_TAG,
    }
    mid = None
    try:
        email, mid, domain = ba.create_mailbox(domains)
        rec.update({"email": email, "mailbox_id": mid, "domain": domain})
        ba.log(t="farm_start", idx=idx, email=email)

        proxy_url = ba.ROTATE_PROXY
        rec["proxy_login"] = f"ROTATE:{proxy_url.split('@')[-1]}"
        cookies = await asyncio.to_thread(ba.bootstrap_cookies, proxy_url)

        last_send_err = None
        for attempt in range(3):
            ts_login = await ba.take_ts_token(30, allow_local_mint=True)
            try:
                cookies = await asyncio.to_thread(
                    ba.api_send_code, cookies, email, ts_login, proxy_url
                )
                last_send_err = None
                break
            except Exception as e:
                last_send_err = e
                ba.log(t="send_retry", n=attempt + 1, e=str(e)[:140])
                if "423" in str(e):
                    await asyncio.sleep(4)
                try:
                    cookies = await asyncio.to_thread(ba.bootstrap_cookies, proxy_url)
                except Exception:
                    pass
                await asyncio.sleep(0.2)
        if last_send_err:
            raise last_send_err

        code = await asyncio.to_thread(ba.poll_code, mid, 35)
        ba.log(t="otp", code=code)
        cookies, udata = await asyncio.to_thread(
            ba.api_verify_code, cookies, email, code, proxy_url
        )
        rec["user_id"] = udata.get("userId")
        rec["account_id"] = udata.get("accountId")
        rec["needVerify_after_login"] = udata.get("needVerify")
        if not cookies.get("sessionId"):
            raise RuntimeError("no sessionId")

        if udata.get("needVerify") is not False:
            used = set()
            # Match batch_api's evidence-driven RC policy.  The previous four
            # fixed-exit attempts consumed minutes before farming could even
            # begin; ``RC_ATTEMPTS`` is configurable for a deliberate probe.
            for i in range(ba.RC_ATTEMPTS):
                plabel, pxy = ba.pick_rc_proxy(attempt=i, exclude=used)
                # always exclude sticky country/home after a try; never exclude forever only rotate
                if plabel != "ROTATE":
                    used.add(pxy)
                ba.log(
                    t="rc_try",
                    n=i + 1,
                    label=plabel,
                    proxy=pxy.split("@")[-1],
                    strategy=ba.RC_PROXY_STRATEGY,
                )
                try:
                    ok, cookies = await ba.solve_recaptcha(cookies, proxy_url=pxy)
                except Exception as e:
                    ba.log(t="rc_ex", e=str(e)[:160])
                    ok = False
                check = ba.HOME_PROXY_RAW if plabel == "HOME" else pxy
                st, raw, cookies = await asyncio.to_thread(
                    ba.http, "GET", "/api/user/info", cookies, None, 12, None, check or proxy_url
                )
                if st not in (200, None) or not raw:
                    st, raw, cookies = await asyncio.to_thread(
                        ba.http, "GET", "/api/user/info", cookies, None, 12, None, proxy_url
                    )
                try:
                    udata = json.loads(raw).get("data") or udata
                except Exception:
                    pass
                ba.log(
                    t="rc_check",
                    ok=ok,
                    need=udata.get("needVerify"),
                    wl=udata.get("inWhiteList"),
                    label=plabel,
                    proxy=pxy.split("@")[-1],
                )
                if udata.get("needVerify") is False or udata.get("inWhiteList") is True:
                    rec["proxy_rc"] = f"{plabel}:{pxy.split('@')[-1]}"
                    break
                # if blocked, mark and continue next country
                if not ok:
                    await asyncio.sleep(0.15)
            if udata.get("needVerify") is True and udata.get("inWhiteList") is not True:
                raise RuntimeError("recaptcha/whitelist not cleared")

        rec["needVerify"] = udata.get("needVerify")
        rec["inWhiteList"] = udata.get("inWhiteList")
        rec["ok"] = True
        rec["wall_s"] = round(time.time() - t0, 1)
        # persist cookies for resume
        cpath = RAW / f"farm_cookies_{idx}_{int(time.time())}.json"
        cpath.write_text(json.dumps(cookies, indent=2), encoding="utf-8")
        rec["cookies_path"] = str(cpath)
        ba.log(t="farm_reg_ok", idx=idx, email=email, wall=rec["wall_s"])
        return cookies, rec
    except Exception as e:
        rec["error"] = str(e)[:300]
        rec["wall_s"] = round(time.time() - t0, 1)
        ba.log(t="farm_reg_fail", idx=idx, error=rec["error"], wall=rec["wall_s"])
        return None
    finally:
        if mid:
            ba.delete_mailbox(mid)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sessions", type=int, default=3, help="how many whitelist sessions to open")
    ap.add_argument("--keys-per-session", type=int, default=10, help="keys to farm per session")
    ap.add_argument(
        "--workers",
        type=int,
        default=1,
        help="requested session workers (currently clamped to 1 for browser/pool stability)",
    )
    ap.add_argument("--resume-cookies", default=None, help="path to whitelist cookies json")
    ap.add_argument("--resume-n", type=int, default=10)
    args = ap.parse_args()
    effective_workers = 1
    if args.workers != effective_workers:
        # Registration may overlap cheap HTTP work, but browser RC is globally
        # serialized and the shared token pool is intentionally tiny.  Being
        # explicit is safer than accepting a flag that has no effect.
        ba.log(t="workers_clamped", requested=args.workers, effective=effective_workers)

    if not os.environ.get("DISPLAY"):
        if not Path("/tmp/.X11-unix/X99").exists():
            import subprocess

            subprocess.Popen(
                ["Xvfb", ":99", "-screen", "0", "1920x1080x24", "-ac"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(1)
        os.environ["DISPLAY"] = ":99"

    try:
        ba._vosk_model()
        ba.log(t="vosk_ready")
    except Exception as e:
        ba.log(t="vosk_err", e=str(e)[:80])

    ba.cleanup_orphan_browsers()
    ba.ensure_home_bridge()
    KEYS.touch(exist_ok=True)
    KEYS_RUN.touch(exist_ok=True)
    MULTI.touch(exist_ok=True)

    # start turnstile mint pool for register phase
    try:
        import multiprocessing as mp

        try:
            mp.set_start_method("spawn", force=True)
        except RuntimeError:
            pass
        ba.TS_POOL = mp.Queue(maxsize=4)
        ba.TS_POOL_STOP = mp.Event()
        mint_proc = mp.Process(
            target=ba._mint_pool_process_main,
            args=(ba.TS_POOL, ba.TS_POOL_STOP, ba.ROTATE_PROXY, 1),
            daemon=True,
        )
        mint_proc.start()
        ba.TS_POOL_PROC = mint_proc
        ba.log(t="pool_start", pid=mint_proc.pid)
        # warm
        deadline = time.time() + 25
        while time.time() < deadline:
            if (ba.queue_size(ba.TS_POOL) or 0) >= 1:
                break
            await asyncio.sleep(0.2)
        ba.log(t="pool_warm", qsize=ba.queue_size(ba.TS_POOL))
    except Exception as e:
        ba.log(t="pool_start_err", e=str(e)[:120])
        mint_proc = None

    total_keys = 0
    t_all = time.time()
    try:
        if args.resume_cookies:
            cookies = json.loads(Path(args.resume_cookies).read_text())
            st, raw, cookies = ba.http(
                "GET", "/api/user/info", cookies, timeout=15, proxy=ba.ROTATE_PROXY
            )
            ud = {}
            try:
                ud = json.loads(raw).get("data") or {}
            except Exception:
                pass
            ba.log(t="resume", need=ud.get("needVerify"), wl=ud.get("inWhiteList"), email=ud.get("email"))
            if ud.get("inWhiteList") is True or ud.get("needVerify") is False:
                farm_stats: dict = {}
                keys = await farm_from_cookies(
                    cookies,
                    args.resume_n,
                    email=ud.get("email") or "",
                    stats=farm_stats,
                )
                total_keys += len(keys)
                save_keys(
                    [],
                    meta={
                        "mode": "resume",
                        "email": ud.get("email"),
                        "n": len(keys),
                        "cookies": args.resume_cookies,
                        "farm": farm_stats,
                    },
                )
            else:
                ba.log(t="resume_not_wl")
        else:
            domains = ba.live_domains()
            for i in range(args.sessions):
                ba.log(t="session_i", i=i + 1, of=args.sessions)
                got = await register_keep_cookies(i, domains)
                if not got:
                    continue
                cookies, rec = got
                # stop mint pool pressure while farming? keep it for create tokens via local mint
                farm_stats = {}
                keys = await farm_from_cookies(
                    cookies,
                    args.keys_per_session,
                    email=rec.get("email") or "",
                    stats=farm_stats,
                )
                total_keys += len(keys)
                rec["farmed"] = len(keys)
                rec["farm"] = farm_stats
                rec["keys_sample"] = [k[:24] for k in keys[:3]]
                save_keys([], meta=rec)
                # small gap between sessions to reduce 423
                await asyncio.sleep(1.0)
    finally:
        try:
            if mint_proc is not None:
                ba.TS_POOL_STOP.set()
                mint_proc.join(timeout=3)
                if mint_proc.is_alive():
                    mint_proc.terminate()
                    mint_proc.join(timeout=2)
                if mint_proc.is_alive():
                    mint_proc.kill()
        except Exception:
            pass
        ba.close_token_pool_handles()
        ba.cleanup_orphan_browsers()

    summary = {
        "run_tag": ba.RUN_TAG,
        "sessions": args.sessions,
        "keys_per_session": args.keys_per_session,
        "workers_requested": args.workers,
        "workers_effective": effective_workers,
        "keys_total_this_run": total_keys,
        "wall_s": round(time.time() - t_all, 1),
        "keys_file": str(KEYS),
        "multi_file": str(MULTI),
        "sec_per_key": round((time.time() - t_all) / total_keys, 1) if total_keys else None,
    }
    (RAW / "last_farm_summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
