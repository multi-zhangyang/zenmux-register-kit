#!/usr/bin/env python3
"""Host-local persistent Turnstile token broker for ZenMux jobs.

The browser is intentionally owned by this service rather than by each batch
command.  Clients only receive short-lived tokens over a loopback-only HTTP
API; cookies, account sessions and API keys never enter this process.
"""
from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import queue
import signal
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import batch_api as ba


class PoolState:
    def __init__(self) -> None:
        try:
            mp.set_start_method("spawn", force=True)
        except RuntimeError:
            pass
        self.queue = mp.Queue(maxsize=4)
        self.stop_event = mp.Event()
        self.proc: mp.Process | None = None
        self.lock = threading.RLock()
        self.started_at = time.time()
        self.worker_started_at = 0.0
        self.tokens_served = 0
        self.stale_dropped = 0
        self.worker_restarts = 0
        self.last_take_at = 0.0
        self.last_error = ""
        self.stopping = False

    def ensure_worker(self) -> bool:
        with self.lock:
            if self.stopping:
                return False
            if self.proc is not None and self.proc.is_alive():
                return True
            if self.proc is not None:
                self.worker_restarts += 1
                self.last_error = f"worker exitcode={self.proc.exitcode}"
                # Do not replace only the multiprocessing child: a hard child
                # crash can leave its Node/Camoufox/Xvfb descendants alive in
                # the systemd cgroup.  Let the main service exit instead;
                # systemd then tears down the whole cgroup and restarts from a
                # clean browser tree.
                return False
            self.proc = mp.Process(
                target=ba._mint_pool_process_main,
                args=(self.queue, self.stop_event, ba.ROTATE_PROXY, 1),
                daemon=True,
            )
            self.proc.start()
            self.worker_started_at = time.time()
            ba.log(
                t="ts_service_worker_start",
                pid=self.proc.pid,
                restarts=self.worker_restarts,
                proxy=ba.ROTATE_PROXY.split("@")[-1],
            )
            return True

    def worker_alive(self) -> bool:
        with self.lock:
            try:
                return bool(self.proc and self.proc.is_alive())
            except (AssertionError, ValueError):
                return False

    def health(self) -> dict:
        with self.lock:
            proc = self.proc
            return {
                "ok": self.worker_alive() and not self.stopping,
                "service_uptime_s": round(time.time() - self.started_at, 1),
                "worker_pid": proc.pid if proc else None,
                "worker_alive": self.worker_alive(),
                "worker_uptime_s": round(time.time() - self.worker_started_at, 1)
                if self.worker_started_at
                else 0,
                "worker_restarts": self.worker_restarts,
                "queue_size": ba.queue_size(self.queue),
                "tokens_served": self.tokens_served,
                "stale_dropped": self.stale_dropped,
                "last_take_age_s": round(time.time() - self.last_take_at, 1)
                if self.last_take_at
                else None,
                "last_error": self.last_error or None,
                "token_max_age_s": ba.TOKEN_MAX_AGE,
                "ready_max_age_s": ba.POOL_TOKEN_MAX_AGE,
                "atomic_refresh": ba.POOL_ATOMIC_REFRESH,
                "refresh_age_s": ba.POOL_TOKEN_REFRESH_AGE,
            }

    def take(self, timeout_s: float) -> tuple[dict | None, str | None]:
        deadline = time.time() + max(0.0, min(timeout_s, 120.0))
        while time.time() < deadline and not self.stopping:
            if not self.worker_alive():
                return None, self.last_error or "worker unavailable"
            try:
                item = self.queue.get(timeout=min(0.5, max(0.01, deadline - time.time())))
            except queue.Empty:
                continue
            except (EOFError, OSError, ValueError) as exc:
                with self.lock:
                    self.last_error = f"queue: {str(exc)[:120]}"
                return None, self.last_error
            fresh = ba.fresh_token_item(item)
            if not fresh:
                with self.lock:
                    self.stale_dropped += 1
                continue
            token, age = fresh
            with self.lock:
                self.tokens_served += 1
                self.last_take_at = time.time()
            return {
                "token": token,
                "ts": float(item.get("ts") or time.time()),
                "age_s": round(age, 3),
                "source": "persistent-service",
            }, None
        return None, "token timeout"

    def close(self) -> None:
        with self.lock:
            if self.stopping:
                return
            self.stopping = True
            self.stop_event.set()
            proc = self.proc
        if proc is not None:
            proc.join(timeout=5)
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=3)
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=1)
        try:
            self.queue.close()
            self.queue.join_thread()
        except (AttributeError, RuntimeError, OSError, ValueError):
            pass


class Handler(BaseHTTPRequestHandler):
    state: PoolState
    server_version = "ZenMuxTurnstilePool/1"

    def log_message(self, _format: str, *_args) -> None:
        # Pool/browser events already use structured JSON logs.  Suppress the
        # default per-poll access noise and never log token responses.
        return

    def _json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        path = urllib.parse.urlparse(self.path).path
        if path != "/health":
            self._json(404, {"ok": False, "error": "not found"})
            return
        health = self.state.health()
        self._json(200 if health["ok"] else 503, health)

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/token":
            self._json(404, {"ok": False, "error": "not found"})
            return
        try:
            timeout_s = float((urllib.parse.parse_qs(parsed.query).get("timeout") or ["45"])[0])
        except ValueError:
            timeout_s = 45.0
        item, error = self.state.take(timeout_s)
        if item is None:
            self._json(504, {"ok": False, "error": error or "token unavailable"})
            return
        self._json(200, {"ok": True, **item})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=17861)
    args = parser.parse_args()
    if args.host not in {"127.0.0.1", "::1", "localhost"}:
        parser.error("the token broker must remain loopback-only")

    os.environ.setdefault("DISPLAY", ":99")
    ba.ensure_ipp_pool()
    state = PoolState()
    Handler.state = state
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    server.timeout = 0.5
    stopping = threading.Event()

    def request_stop(_signum=None, _frame=None) -> None:
        stopping.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, request_stop)

    state.ensure_worker()
    ba.log(t="ts_service_up", host=args.host, port=args.port, pid=os.getpid())
    try:
        while not stopping.is_set():
            if not state.ensure_worker():
                ba.log(t="ts_service_worker_dead", error=state.last_error)
                raise RuntimeError(state.last_error or "turnstile worker died")
            server.handle_request()
    finally:
        server.server_close()
        state.close()
        ba.cleanup_orphan_browsers(kill_camoufox=True)
        ba.log(t="ts_service_down")


if __name__ == "__main__":
    main()
