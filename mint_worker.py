#!/usr/bin/env python3
"""Long-lived Camoufox Turnstile minter for batch_api.py (spawn-safe)."""
from __future__ import annotations

import asyncio
import os
import queue
import random
import signal
import sys
import time

os.environ.setdefault("DISPLAY", ":99")


def main(out_q, stop_ev, proxy_url: str, batch: int = 1):
    # import after path setup
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import batch_api as ba

    # multiprocessing.Process.terminate() sends SIGTERM.  Convert that into
    # the same cooperative stop used by the supervisor so Camoufox can close
    # its driver and, critically, its attached virtual X display.
    try:
        signal.signal(signal.SIGTERM, lambda _signum, _frame: stop_ev.set())
    except (AttributeError, ValueError):
        pass

    async def mint_loop():
        class PoolStopping(Exception):
            pass

        browser_cm = None
        browser = None
        page = None
        fails = 0

        # The current ZenMux SPA occasionally throws an exception without a
        # Firefox ``location.url`` field.  Playwright 1.61 validates that
        # protocol field before user ``pageerror`` handlers run and otherwise
        # kills the whole Node driver.  Preventing page errors in the document
        # is therefore materially different from merely subscribing to the
        # Playwright event.
        PAGE_ERROR_GUARD = """
            window.addEventListener('error', e => {
              try { e.preventDefault(); e.stopImmediatePropagation(); } catch (_) {}
            }, true);
            window.addEventListener('unhandledrejection', e => {
              try { e.preventDefault(); e.stopImmediatePropagation(); } catch (_) {}
            }, true);
            try {
              Object.defineProperty(window, 'confetti', {
                configurable: true, writable: true, value: function(){}
              });
            } catch (_) {}
        """

        async def stop_aware_sleep(seconds: float) -> None:
            deadline = time.time() + max(0.0, seconds)
            while not stop_ev.is_set() and time.time() < deadline:
                await asyncio.sleep(min(0.1, max(0.0, deadline - time.time())))

        async def interruptible(awaitable):
            """Cancel a long Playwright operation promptly when supervisor stops."""
            task = asyncio.create_task(awaitable)
            while not task.done():
                if stop_ev.is_set():
                    task.cancel()
                    try:
                        await task
                    except BaseException:
                        pass
                    raise PoolStopping()
                await asyncio.sleep(0.1)
            return task.result()

        async def new_guarded_page():
            """Create an isolated page and install the crash guard pre-nav."""
            nonlocal page
            page = await browser.new_page(no_viewport=True)
            page.set_default_timeout(22000)
            await page.add_init_script(PAGE_ERROR_GUARD)

            def _ignore_pageerror(_err):
                # The init script should consume these.  Keep a listener for
                # errors with a valid protocol location so they do not become
                # unhandled Python events.
                return None

            page.on("pageerror", _ignore_pageerror)
            return page

        async def ensure_browser():
            nonlocal browser_cm, browser, page
            if page is not None:
                return
            if browser_cm is not None:
                try:
                    await browser_cm.__aexit__(None, None, None)
                except Exception:
                    pass
                browser_cm = browser = page = None
            proxy = ba.parse_proxy(proxy_url)
            browser_cm = ba.AsyncCamoufox(
                headless="virtual",
                humanize=False,
                os="windows",
                geoip=True,
                proxy=proxy,
                window=(1100, 720),
            )
            browser = await browser_cm.__aenter__()
            await new_guarded_page()
            ba.log(t="pool_browser_up", proxy=proxy_url.split("@")[-1])

        async def reset_page(reason: str) -> bool:
            """Recover the SPA in a fresh context without restarting Firefox."""
            nonlocal page
            try:
                if page is not None:
                    await page.close()
            except Exception:
                pass
            page = None
            if browser is None:
                return False
            try:
                await new_guarded_page()
                ba.log(t="pool_page_reset", reason=reason[:80])
                return True
            except Exception as e:
                ba.log(t="pool_page_reset_err", e=str(e)[:120])
                page = None
                return False

        async def kill_browser():
            nonlocal browser_cm, browser, page
            try:
                if browser_cm is not None:
                    await browser_cm.__aexit__(None, None, None)
            except Exception as e:
                ba.log(t="pool_browser_close_err", e=str(e)[:100])
            finally:
                # Camoufox's virtual-display wrapper only terminates Xvfb
                # *after* an awaited browser.close().  If the Playwright
                # driver has already crashed, close raises first and leaves a
                # detached ~60 MB Xvfb behind.  Retain the wrapper's own
                # handle and always terminate that exact display here.
                try:
                    vd = getattr(browser, "_virtual_display", None)
                    if vd is not None:
                        proc = getattr(vd, "proc", None)
                        display = getattr(vd, "_display", None)
                        vd.kill()
                        if proc is not None:
                            try:
                                proc.wait(timeout=1.0)
                            except Exception:
                                try:
                                    proc.kill()
                                    proc.wait(timeout=0.5)
                                except Exception:
                                    pass
                        # Xvfb normally unlinks these on SIGTERM, but a
                        # driver-crash/forced-close path occasionally leaves
                        # a dead PID lock and socket.  Remove only artifacts
                        # belonging to this worker's now-dead Xvfb.
                        if display is not None and (
                            proc is None or proc.poll() is not None
                        ):
                            lock_path = os.path.join(
                                os.environ.get("TMPDIR", "/tmp"),
                                f".X{display}-lock",
                            )
                            try:
                                lock_pid = int(open(lock_path).read().strip())
                            except Exception:
                                lock_pid = None
                            if proc is None or lock_pid == proc.pid:
                                for artifact in (
                                    lock_path,
                                    f"/tmp/.X11-unix/X{display}",
                                ):
                                    try:
                                        os.unlink(artifact)
                                    except FileNotFoundError:
                                        pass
                except Exception:
                    pass
            browser_cm = browser = page = None

        def refresh_pool() -> tuple[int, float | None]:
            """Drop aged ready tokens and retain only a tiny fresh buffer.

            A reCAPTCHA solve can last longer than a token's useful life.  The
            previous qsize-only policy stopped minting as soon as two tokens
            existed, leaving the consumer to drain stale tokens and wait for
            a completely new browser cycle.  Here the sole producer rotates
            the idle buffer before it becomes unusable.
            """
            kept = []
            dropped = 0
            first = True
            while True:
                try:
                    # multiprocessing.Queue has a feeder thread; a tiny
                    # first wait makes a just-written item observable instead
                    # of minting an unnecessary second token.
                    item = out_q.get(timeout=0.05) if first else out_q.get_nowait()
                    first = False
                except queue.Empty:
                    break
                except (EOFError, OSError, ValueError):
                    break
                # In persistent-service mode an aging token remains
                # consumable while its replacement is minted.  The normal
                # per-command worker keeps the stricter ready-age behavior.
                keep_age = (
                    ba.TOKEN_MAX_AGE
                    if ba.POOL_ATOMIC_REFRESH
                    else ba.POOL_TOKEN_MAX_AGE
                )
                if ba.fresh_token_item(item, keep_age):
                    kept.append(item)
                else:
                    dropped += 1
            # Keep the newest item only.  The consumer needs one immediate
            # token, not a FIFO backlog approaching expiry.
            kept.sort(key=lambda item: float(item.get("ts") or 0), reverse=True)
            kept = kept[: ba.TOKEN_POOL_TARGET]
            for item in reversed(kept):
                try:
                    out_q.put_nowait(item)
                except queue.Full:
                    break
            if dropped:
                ba.log(t="pool_drop_stale", n=dropped, kept=len(kept))
            newest_age = None
            if kept:
                try:
                    newest_age = max(0.0, time.time() - float(kept[0].get("ts") or 0))
                except (TypeError, ValueError):
                    pass
            return len(kept), newest_age

        def replace_ready_token() -> int:
            """Atomically supersede the aging ready item after mint succeeds.

            The old token stays visible to broker clients during the entire
            browser solve.  Only after a new token exists do we drain it,
            leaving at most a millisecond-scale queue handoff rather than a
            12–50 second empty refresh window.
            """
            removed = 0
            first = True
            while True:
                try:
                    out_q.get(timeout=0.05) if first else out_q.get_nowait()
                    first = False
                    removed += 1
                except queue.Empty:
                    break
                except (EOFError, OSError, ValueError):
                    break
            return removed

        while not stop_ev.is_set():
            try:
                # Keep one actively fresh token rather than a stale FIFO.
                ready, ready_age = refresh_pool()
                proactive_refresh = bool(
                    ba.POOL_ATOMIC_REFRESH
                    and ready >= ba.TOKEN_POOL_TARGET
                    and ready_age is not None
                    and ready_age >= ba.POOL_TOKEN_REFRESH_AGE
                )
                if ready >= ba.TOKEN_POOL_TARGET and not proactive_refresh:
                    await asyncio.sleep(0.35)
                    continue
                if proactive_refresh:
                    ba.log(t="pool_refresh_start", age=round(ready_age, 1))
            except (AttributeError, OSError):
                # qsize is advisory only; a bounded put below is authoritative.
                pass
            try:
                await ensure_browser()
                try:
                    await interruptible(
                        page.goto(
                            f"{ba.BASE}/login?source=web&r={random.randint(1000,9999)}",
                            wait_until="domcontentloaded",
                            timeout=16000,
                        )
                    )
                except PoolStopping:
                    break
                except Exception as e:
                    raise RuntimeError(f"pool goto: {str(e)[:120]}") from e
                tok = await interruptible(ba._open_login_email_and_wait_ts(page, 28))
                replaced = 0
                if ba.POOL_ATOMIC_REFRESH:
                    replaced = replace_ready_token()
                else:
                    # Drop if the consumer refilled the fresh target while
                    # the page was solving the widget.
                    try:
                        ready, _ = refresh_pool()
                        if ready >= ba.TOKEN_POOL_TARGET:
                            await asyncio.sleep(0.15)
                            continue
                    except (AttributeError, OSError):
                        pass
                try:
                    # Never block shutdown forever if a consumer disappeared
                    # between qsize() and put().
                    out_q.put({"token": tok, "ts": time.time(), "proxy": proxy_url}, timeout=0.75)
                except queue.Full:
                    ba.log(t="pool_drop_full")
                    await asyncio.sleep(0.15)
                    continue
                ba.log(
                    t="pool_put",
                    qsize=ba.queue_size(out_q),
                    replaced=replaced if ba.POOL_ATOMIC_REFRESH else None,
                )
                fails = 0
                # Give the consumer enough time to use the ready token and,
                # for single-key runs, signal shutdown before this worker
                # enters another uninterruptible browser navigation.  This
                # avoids forced termination and leaked semaphore warnings.
                await stop_aware_sleep(ba.TOKEN_POOL_REFILL_DELAY)
            except PoolStopping:
                break
            except Exception as e:
                fails += 1
                ba.log(t="pool_mint_err", e=str(e)[:160], fails=fails)
                # A Turnstile timeout or a transient SPA render failure does
                # not imply that the expensive Camoufox process is bad.  Try
                # one clean page/context first; rebuild the browser only after
                # two consecutive failures or a dead Playwright connection.
                msg = str(e)
                connection_dead = any(
                    marker in msg
                    for marker in (
                        "Connection closed",
                        "Target closed",
                        "Browser has been closed",
                        "closed while reading from the driver",
                    )
                )
                recovered = False
                if not connection_dead and fails < 2:
                    recovered = await reset_page(msg)
                if connection_dead or fails >= 2 or not recovered:
                    await kill_browser()
                await asyncio.sleep(min(1.6, 0.3 * fails))
                if fails >= 8:
                    await asyncio.sleep(2.0)
                    fails = 0
        await kill_browser()

    try:
        asyncio.run(mint_loop())
    except Exception as e:
        try:
            ba.log(t="pool_proc_die", e=str(e)[:160])
        except Exception:
            print("pool_proc_die", e, flush=True)


if __name__ == "__main__":
    # not used directly
    pass
