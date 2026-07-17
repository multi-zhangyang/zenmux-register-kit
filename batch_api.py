#!/usr/bin/env python3
"""ZenMux batch register — API-first hybrid.

New plan (vs full UI automation):
  1) HTTP bootstrap cookies (ctoken/session)
  2) Camoufox mint Turnstile (login page native widget)
  3) HTTP POST /api/login/email/code/send  {email, source, token}
  4) MoEmail poll OTP
  5) HTTP POST /api/login/email/code/verify {email, code}
  6) Playwright reCAPTCHA audio (only if needVerify)
  7) Parallel mint Turnstile while solving reCAPTCHA
  8) HTTP POST /api/api_key/create {name, tags, cfTurnstileToken}

Browser is only used for Turnstile + reCAPTCHA. Login fill/click races are gone.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import multiprocessing as mp
import queue as queue_mod
import asyncio
import json
import os
import random
import re
import string
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path

from camoufox.async_api import AsyncCamoufox
from playwright.async_api import async_playwright

BASE = "https://zenmux.ai"
API_VER = "1"
# IPP proxy:
# - :8080 is the TRUE rotating front: each request can get a different exit IP
# - fixed country ports still rotate within country, but less diverse
IPP_PROXY_HOST = os.environ.get("IPP_PROXY_HOST", "127.0.0.1")
IPP_PROXY_USER = os.environ.get("IPP_PROXY_USER", "user")
IPP_PROXY_PASS = os.environ.get("IPP_PROXY_PASS", "pass")
IPP_HEALTH_FILE = Path(
    os.environ.get(
        "IPP_HEALTH_FILE",
        "./config/proxy-health.json",
    )
)
def _ipp_url(port: int) -> str:
    return f"http://{IPP_PROXY_USER}:{IPP_PROXY_PASS}@{IPP_PROXY_HOST}:{port}"

ROTATE_PROXY = os.environ.get("HTTP_PROXY") or _ipp_url(int(os.environ.get("IPP_ROTATE_PORT", "8080")))
# Optional sticky residential exit for harder challenges. Provide via env only.
HOME_PROXY_RAW = os.environ.get("HOME_PROXY", "")
# Playwright often rejects SOCKS auth; use a local no-auth bridge when needed.
HOME_BRIDGE = os.environ.get("HOME_BRIDGE", "socks5://127.0.0.1:11081")
HOME_PROXY = HOME_PROXY_RAW
def _load_ipp_http_pool() -> list[tuple[str, str]]:
    """Load exported country HTTP endpoints from a local health JSON file."""
    try:
        rows = json.loads(IPP_HEALTH_FILE.read_text())
        pool = []
        for item in rows:
            if not item.get("http_ok"):
                continue
            country = str(item.get("country") or "").upper()
            port = int(item.get("http_port") or 0)
            if country and port:
                pool.append((country, _ipp_url(port)))
        if pool:
            return pool
    except Exception:
        pass
    # Fallback static country ports (override via health file in production)
    return [
        ("JP", _ipp_url(31000)),
        ("SG", _ipp_url(31001)),
        ("CA", _ipp_url(31012)),
        ("US", _ipp_url(31014)),
    ]


PROXY_POOL = [("ROTATE", ROTATE_PROXY), *_load_ipp_http_pool()]
# Optional alternate sticky exits for reCAPTCHA diagnostics.
# Prefer localhost when the proxy pool is co-located with this process.
VPG_PROXY_HOST = os.environ.get("VPG_PROXY_HOST", "127.0.0.1")
VPG_HEALTH_FILE = Path(
    os.environ.get("VPG_HEALTH_FILE", "./config/vpg-health.json")
)
_VPG_NODES = {
    # Country is intentionally not embedded in the label: the proxy
    # supervisor may replace a failed peer while preserving the published
    # node port.
    0: ("VPG_N0", 41081),
    1: ("VPG_N1", 41083),
    2: ("VPG_N2", 41085),
    3: ("VPG_N3", 41087),
}
try:
    _VPG_NODE_ORDER = [
        int(x) for x in os.environ.get("VPG_NODE_ORDER", "0,1,2,3").split(",")
        if int(x) in _VPG_NODES
    ]
except ValueError:
    _VPG_NODE_ORDER = [0, 1, 2, 3]
VPG_RESIDENTIAL_POOL = [
    (label, f"http://{os.environ.get('VPG_PROXY_USER','user')}:{os.environ.get('VPG_PROXY_PASS','pass')}@{VPG_PROXY_HOST}:{port}")
    for node in _VPG_NODE_ORDER
    for label, port in [_VPG_NODES[node]]
]
HTTP_PROXY = os.environ.get("HTTP_PROXY", ROTATE_PROXY)
_proxy_rr = 0
_rc_proxy_rr = 0
# Live anchor probes on 2026-07-16 override the older aggregate field:
# ROTATE produced 0/2 anchors, while US and JP fixed exits produced anchors in
# about 13 seconds.  Use country-first by default; keep the alternate modes
# for controlled comparisons and emergency fallback.
RC_PROXY_STRATEGY = os.environ.get("RC_PROXY_STRATEGY", "country-first").strip().lower()
RC_ROTATE_ATTEMPTS = max(1, int(os.environ.get("RC_ROTATE_ATTEMPTS", "2")))
RC_ATTEMPTS = max(1, int(os.environ.get("RC_ATTEMPTS", "2")))
VPG_RC_ATTEMPTS = max(1, int(os.environ.get("VPG_RC_ATTEMPTS", "1")))
RC_COUNTRY_ORDER = [
    x.strip().upper()
    for x in os.environ.get("RC_COUNTRY_ORDER", "JP,CA,SG,US").split(",")
    if x.strip()
]
LOGIN_PROXY_STRATEGY = os.environ.get("LOGIN_PROXY_STRATEGY", "rotate-first").strip().lower()
LOGIN_VPG_ATTEMPTS = max(1, int(os.environ.get("LOGIN_VPG_ATTEMPTS", "1")))
BOOTSTRAP_TIMEOUT = float(os.environ.get("BOOTSTRAP_TIMEOUT", "15"))


def healthy_vpg_labels(max_age: float = 90.0) -> set[str] | None:
    """Return fresh healthy node labels, or None when no health data exists."""
    try:
        data = json.loads(VPG_HEALTH_FILE.read_text())
        now = time.time()
        labels = set()
        fresh = 0
        for node_s, item in (data.get("nodes") or {}).items():
            if now - float(item.get("checked_at", 0) or 0) > max_age:
                continue
            fresh += 1
            if item.get("ok"):
                node = int(node_s)
                if node in _VPG_NODES:
                    labels.add(_VPG_NODES[node][0])
        return labels if fresh else None
    except Exception:
        return None


def ranked_healthy_vpg(max_age: float = 90.0) -> list[tuple[str, str]]:
    """Return fresh VPG nodes ordered by measured end-to-end latency."""
    try:
        data = json.loads(VPG_HEALTH_FILE.read_text())
        now = time.time()
        by_label = {label: url for label, url in VPG_RESIDENTIAL_POOL}
        ranked = []
        for node_s, item in (data.get("nodes") or {}).items():
            node = int(node_s)
            if node not in _VPG_NODES or not item.get("ok"):
                continue
            if now - float(item.get("checked_at", 0) or 0) > max_age:
                continue
            label = _VPG_NODES[node][0]
            if label in by_label:
                ranked.append((float(item.get("elapsed_s", 99) or 99), label, by_label[label]))
        return [(label, url) for _, label, url in sorted(ranked)]
    except Exception:
        return []


def login_proxy_candidates() -> list[tuple[str, str]]:
    """Transport routes for bootstrap/API; RC reputation is irrelevant here."""
    vpg = ranked_healthy_vpg()[:LOGIN_VPG_ATTEMPTS]
    if LOGIN_PROXY_STRATEGY in {"vpg", "vpg-only", "vpg-first"}:
        ordered = vpg + ([] if LOGIN_PROXY_STRATEGY in {"vpg", "vpg-only"} else [("ROTATE", ROTATE_PROXY)])
    else:
        ordered = [("ROTATE", ROTATE_PROXY)] + vpg
    seen = set()
    out = []
    for label, url in ordered:
        if url not in seen:
            seen.add(url)
            out.append((label, url))
    return out or [("ROTATE", ROTATE_PROXY)]

def pick_proxy(exclude: set[str] | None = None) -> tuple[str, str]:
    """Prefer rotating front (8080). Fixed ports are fallback only."""
    global _proxy_rr
    exclude = exclude or set()
    if ROTATE_PROXY not in exclude:
        return "ROTATE", ROTATE_PROXY
    n = len(PROXY_POOL)
    for _ in range(n):
        label, url = PROXY_POOL[_proxy_rr % n]
        _proxy_rr += 1
        if url not in exclude:
            return label, url
    return "ROTATE", ROTATE_PROXY


def _is_vpg_proxy(proxy_url: str) -> bool:
    return any(proxy_url == url for _, url in VPG_RESIDENTIAL_POOL)


def _vpg_egress_for_proxy(proxy_url: str) -> str:
    """Resolve a VPG published port to its current egress identity."""
    try:
        port = urllib.parse.urlparse(proxy_url).port or 0
        node = (port - 41081) // 2
        if port != 41081 + node * 2 or node not in _VPG_NODES:
            return ""
        data = json.loads(VPG_HEALTH_FILE.read_text())
        item = (data.get("nodes") or {}).get(str(node), {})
        return str(item.get("egress") or "") if item.get("ok") else ""
    except Exception:
        return ""


def _rc_block_key(proxy_url: str) -> str:
    # VPG ports can be reassigned to a replacement peer after self-healing.
    # Reputation belongs to the egress IP, not to local port 4108x.
    if _is_vpg_proxy(proxy_url):
        egress = _vpg_egress_for_proxy(proxy_url)
        if egress:
            return f"vpg-egress:{egress}"
    try:
        parsed = urllib.parse.urlparse(proxy_url)
        if parsed.username == "ipp" and parsed.port and parsed.port != 8080:
            return f"ipp-http-port:{parsed.port}"
    except Exception:
        pass
    return proxy_url or ""


def mark_rc_blocked(proxy_url: str, reason: str = "ip_blocked", ttl: float | None = None):
    key = _rc_block_key(proxy_url)
    # NEVER circuit-break the rotating front: each request/browser gets a new exit IP.
    # Blocking 8080 after one bad exit kills overall success rate.
    if proxy_url == ROTATE_PROXY or proxy_url.rstrip("/").endswith(":8080"):
        log(t="rc_block_skip_rotate", proxy=proxy_url.split("@")[-1], reason=reason)
        return
    # A VPG port is a sticky single exit, unlike the country pools.  Google's
    # audio rejection therefore remains meaningful for much longer.
    ttl = float(ttl if ttl is not None else (_RC_VPG_BLOCK_TTL if _is_vpg_proxy(proxy_url) else _RC_BLOCK_TTL))
    _RC_BLOCKED[key] = time.time() + ttl
    _persist_rc_blocks()
    log(
        t="rc_block_mark",
        proxy=proxy_url.split("@")[-1],
        block_key=key if key != proxy_url else None,
        reason=reason,
        ttl=ttl,
    )


def is_rc_blocked(proxy_url: str) -> bool:
    key = _rc_block_key(proxy_url)
    exp = _RC_BLOCKED.get(key, 0)
    if not exp:
        return False
    if exp <= time.time():
        _RC_BLOCKED.pop(key, None)
        _persist_rc_blocks()
        return False
    return True


def pick_rc_proxy(attempt: int = 0, exclude: set[str] | None = None) -> tuple[str, str]:
    """Choose a reCAPTCHA exit according to the configured runtime strategy.

    ``country-first`` is the default because the current live anchor probe
    observed 0/2 anchors on ROTATE but anchors on US and JP fixed exits in
    about 13 seconds.  Each rotating browser context still gets a fresh exit,
    so ``rotate-first`` / ``rotate-then-country`` remain available for a
    controlled comparison or an emergency fallback.
    """
    global _rc_proxy_rr
    exclude = exclude or set()

    vpg_healthy = healthy_vpg_labels()

    def _ok(url: str, label: str | None = None) -> bool:
        if url in exclude or is_rc_blocked(url):
            return False
        if label and label.startswith("VPG_") and vpg_healthy is not None:
            return label in vpg_healthy
        return True

    # Fixed country / edge ports only (skip ROTATE).  The IPP health export
    # currently contains 15 countries, but only the four explicitly listed in
    # RC_COUNTRY_ORDER have repeated audio-challenge evidence.  Previously the
    # round-robin silently continued into every merely HTTP-healthy endpoint
    # after four jobs; those unqualified ports were 0/N in RC diagnostics.
    # Keep them as exhaustion fallback, not as normal rotation members.
    all_countries = [(label, url) for label, url in PROXY_POOL if label != "ROTATE"]
    if not all_countries:
        all_countries = list(PROXY_POOL[1:])
    order = {label: i for i, label in enumerate(RC_COUNTRY_ORDER)}
    preferred = [item for item in all_countries if item[0] in order]
    preferred.sort(key=lambda item: order[item[0]])
    countries = preferred or list(all_countries)
    fallback_countries = [item for item in all_countries if item[0] not in order]

    rotate_first = RC_PROXY_STRATEGY in {"rotate", "rotate-only", "rotate-first", "rotate-then-country"}
    if rotate_first and (RC_PROXY_STRATEGY in {"rotate", "rotate-only"} or attempt < RC_ROTATE_ATTEMPTS):
        # ROTATE is deliberately never circuit-broken: a new browser gets a
        # new exit instead of retrying the same IP.
        return "ROTATE", ROTATE_PROXY

    use_vpg = RC_PROXY_STRATEGY in {"vpg", "vpg-only"} or (
        RC_PROXY_STRATEGY in {"vpg-first", "residential-first"}
        and attempt < VPG_RC_ATTEMPTS
    )
    if use_vpg and VPG_RESIDENTIAL_POOL:
        start_vpg = _rc_proxy_rr % len(VPG_RESIDENTIAL_POOL)
        for i in range(len(VPG_RESIDENTIAL_POOL)):
            label, url = VPG_RESIDENTIAL_POOL[(start_vpg + i) % len(VPG_RESIDENTIAL_POOL)]
            if _ok(url, label):
                _rc_proxy_rr += 1
                return label, url
        if RC_PROXY_STRATEGY in {"vpg", "vpg-only"}:
            return VPG_RESIDENTIAL_POOL[start_vpg]

    # round-robin start so consecutive jobs don't stick to one burned country exit
    start = _rc_proxy_rr % max(1, len(countries))
    _rc_proxy_rr += 1

    # 1) country exits (default first only when strategy=country-first)
    for i in range(len(countries)):
        label, url = countries[(start + i) % len(countries)]
        if _ok(url):
            return label, url

    # Explicit countries can all be temporarily blocked/excluded. Prefer
    # residential/ROTATE before unproven IPP countries — those fallbacks are
    # HTTP-healthy but often fail to mount reCAPTCHA anchors (IT/IE 0/N).
    # 2) home residential (iframe works; audio may be blocked)
    if HOME_BRIDGE and _ok(HOME_BRIDGE):
        return "HOME", HOME_BRIDGE

    # 3) rotator before unproven country ports
    if _ok(ROTATE_PROXY):
        return "ROTATE", ROTATE_PROXY

    # 4) only then broaden to the rest of the live HTTP pool
    for label, url in fallback_countries:
        if _ok(url):
            return label, url

    # everything blocked: still return a preferred country port (fresh browser
    # may get a new IP within country even if the port key is cooling down)
    if countries:
        return countries[start % len(countries)]
    return "ROTATE", ROTATE_PROXY


def ensure_home_bridge() -> bool:
    """Start local socks5 no-auth bridge to home residential if needed."""
    if not HOME_BRIDGE:
        return False
    u = urllib.parse.urlparse(HOME_BRIDGE)
    host = u.hostname or "127.0.0.1"
    port = int(u.port or 11081)
    # probe existing bridge
    import socket as _socket

    try:
        s = _socket.create_connection((host, port), timeout=1.0)
        s.close()
        log(t="home_bridge_up", host=host, port=port, reused=True)
        return True
    except Exception:
        pass
    script = Path(__file__).resolve().parent / "home_socks_bridge.py"
    env = os.environ.copy()
    env["HOME_PROXY"] = HOME_PROXY_RAW
    env["HOME_BRIDGE_HOST"] = host
    env["HOME_BRIDGE_PORT"] = str(port)
    py = os.environ.get("PYTHON") or sys.executable or "python3"
    try:
        subprocess.Popen(
            [py, str(script)],
            stdout=open(str(RAW / "home_bridge.log"), "a"),
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
    except Exception as e:
        log(t="home_bridge_start_err", e=str(e)[:140])
        return False
    for _ in range(20):
        try:
            s = _socket.create_connection((host, port), timeout=0.5)
            s.close()
            log(t="home_bridge_up", host=host, port=port, reused=False)
            return True
        except Exception:
            time.sleep(0.15)
    log(t="home_bridge_fail", host=host, port=port)
    return False


def ensure_ipp_pool() -> bool:
    """Verify/restart the local Firefox IP Protection HTTP pool."""
    import socket as _socket

    parsed = urllib.parse.urlparse(ROTATE_PROXY)
    host = parsed.hostname or "127.0.0.1"
    port = int(parsed.port or 8080)

    def _up() -> bool:
        try:
            sock = _socket.create_connection((host, port), timeout=0.8)
            sock.close()
            return True
        except OSError:
            return False

    if _up():
        log(t="ipp_pool_up", host=host, port=port, reused=True)
        return True
    # Only manage the known local service; a remote IPP deployment is merely
    # reported unavailable and can still fall back through login routes.
    if host not in {"127.0.0.1", "localhost", "::1"}:
        log(t="ipp_pool_down", host=host, port=port, managed=False)
        return False
    try:
        subprocess.run(
            ["systemctl", "restart", "ipp-pool.service"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
    except Exception as e:
        log(t="ipp_pool_restart_err", e=str(e)[:120])
    for _ in range(40):
        if _up():
            log(t="ipp_pool_up", host=host, port=port, reused=False)
            return True
        time.sleep(0.25)
    log(t="ipp_pool_down", host=host, port=port, managed=True)
    return False


MOEMAIL = os.environ.get("MOEMAIL_BASE", "https://example-temp-mail.invalid")
MOEMAIL_KEY = os.environ.get("MOEMAIL_KEY", "")
# Prefer historically higher success domains first (fofa.dev had more send/rc fails)
DOMAINS_DEFAULT = [
    "11408.me",
    "9527.email",
    "inkfold.dev",
    "juanle.me",
    "ordinal.page",
    "educations.me",
    "ordinalize.me",
    "turn.email",
    "cardinalize.me",
    "zyzy.dev",
    "zmaster.dev",
    "fofa.dev",
]
UA_FF = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) "
    "Gecko/20100101 Firefox/133.0"
)
TURNSTILE_SITEKEY = "0x4AAAAAAB3vWB8HhhtIcASj"
RECAPTCHA_SITEKEY = os.environ.get(
    "RECAPTCHA_SITEKEY", "6LdN_REsAAAAAKSlH2k4VNXoCT-Fi1bv_Ufaf86t"
)
FREE_MODELS = [
    "stepfun/step-3.7-flash-free",
    "z-ai/glm-4.7-flash-free",
    "x-ai/grok-4.5-free",
]
RAW = Path(__file__).resolve().parent / "out"
RAW.mkdir(parents=True, exist_ok=True)
# New batch outputs (old keys_api.txt already consumed).  A PID suffix avoids
# two independently launched supervisors silently sharing a per-run snapshot.
RUN_TAG = os.environ.get("ZENMUX_RUN_TAG") or f"{time.strftime('%Y%m%d_%H%M%S')}_{os.getpid()}"
SUMMARY = RAW / f"last_summary_api_v2.json"
ACCOUNTS = RAW / f"accounts_api_v2.jsonl"
KEYS = RAW / f"keys_api_v2.txt"
KEYS_RUN = RAW / f"keys_api_v2_{RUN_TAG}.txt"  # per-run snapshot file + append to KEYS
OUTPUT_LOCK = RAW / ".output.lock"
RC_BLOCK_FILE = RAW / "rc_proxy_blocks.json"

CAMOUFOX_LOCK = asyncio.Lock()
BROWSER_SEM = asyncio.Semaphore(1)  # 1 RC at a time: less Try-again-later thrash
TS_POOL = None  # multiprocessing.Queue filled by mint worker process
TS_POOL_STOP = None
TS_POOL_PROC = None
TS_POOL_SERVICE_URL = os.environ.get(
    "TS_POOL_SERVICE_URL", "http://127.0.0.1:17861"
).rstrip("/")
TS_POOL_REMOTE_ACTIVE = False
_TS_REMOTE_HEALTH: tuple[float, dict | None] = (0.0, None)
_VOSK_MODEL = None
_KEY_LOCK = None  # set in main to threading/mp lock if needed
TOKEN_MAX_AGE = float(os.environ.get("TOKEN_MAX_AGE", "28.0"))
# The worker keeps a *ready* token only while it remains comfortably fresh.
# This is intentionally lower than TOKEN_MAX_AGE: a token consumed after a
# long reCAPTCHA solve still needs time for the create-key request itself.
POOL_TOKEN_MAX_AGE = min(
    TOKEN_MAX_AGE,
    float(os.environ.get("POOL_TOKEN_MAX_AGE", "18.0")),
)
TOKEN_POOL_TARGET = max(1, int(os.environ.get("TOKEN_POOL_TARGET", "1")))
TOKEN_POOL_REFILL_DELAY = max(
    0.0, float(os.environ.get("TOKEN_POOL_REFILL_DELAY", "2.5"))
)
POOL_ATOMIC_REFRESH = os.environ.get("POOL_ATOMIC_REFRESH", "0").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
POOL_TOKEN_REFRESH_AGE = max(
    1.0,
    min(
        TOKEN_MAX_AGE - 2.0,
        float(os.environ.get("POOL_TOKEN_REFRESH_AGE", "10.0")),
    ),
)
SEND_RETRIES = max(1, int(os.environ.get("SEND_RETRIES", "3")))
SEND_RATE_COOLDOWN = max(1.0, float(os.environ.get("SEND_RATE_COOLDOWN", "20.0")))
_SEND_COOLDOWN_UNTIL = 0.0
_SEND_COOLDOWN_LOCK = asyncio.Lock()
# Serialize writes so multi-worker append never interleaves lines.  The
# thread lock protects callers in one interpreter; flock protects batch_api,
# farm_keys and farm_from_wl when they run as separate processes.
_FILE_LOCK = threading.Lock()
# Proxy circuit breaker for reCAPTCHA ("Try again later")
_RC_BLOCK_TTL = float(os.environ.get("RC_BLOCK_TTL", "900"))
_RC_VPG_BLOCK_TTL = float(os.environ.get("RC_VPG_BLOCK_TTL", "21600"))


def _load_rc_blocks() -> dict[str, float]:
    try:
        data = json.loads(RC_BLOCK_FILE.read_text())
        now = time.time()
        return {
            str(url): float(until)
            for url, until in (data.get("blocked") or {}).items()
            if float(until) > now
        }
    except Exception:
        return {}


_RC_BLOCKED: dict[str, float] = _load_rc_blocks()


def _persist_rc_blocks() -> None:
    """Persist cross-run circuit breakers using an atomic replace."""
    try:
        now = time.time()
        live = {url: until for url, until in _RC_BLOCKED.items() if until > now}
        tmp = RC_BLOCK_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"updated_at": now, "blocked": live}, indent=2) + "\n")
        tmp.replace(RC_BLOCK_FILE)
    except Exception as e:
        # Circuit breaking is an optimization; never fail a registration for
        # an unwritable health cache.
        try:
            log(t="rc_block_save_err", e=str(e)[:120])
        except Exception:
            pass


def cleanup_orphan_browsers(kill_camoufox: bool = True):
    """Best-effort cleanup of stale browser children.

    The Turnstile pool intentionally owns a long-lived Camoufox process.  A
    reCAPTCHA/Playwright recovery must therefore kill only Playwright unless
    the pool has already been stopped; otherwise one flaky RC attempt also
    kills token production for every worker.
    """
    # Do not use ``pkill -f`` here.  A shell running a diagnostic such as
    # ``pgrep -f camoufox-bin`` contains that same text in its command line
    # and can be terminated by an unrelated service shutdown.  Match the
    # executable argv[0] from /proc instead.
    victims: list[int] = []
    try:
        proc_entries = list(Path("/proc").iterdir())
    except OSError:
        proc_entries = []
    for entry in proc_entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid in {os.getpid(), os.getppid()}:
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
            exe = argv[0].decode("utf-8", "replace") if argv and argv[0] else ""
        except (OSError, PermissionError):
            continue
        name = os.path.basename(exe)
        is_camoufox = name == "camoufox-bin"
        is_playwright_firefox = name in {"firefox", "firefox-bin"} and (
            "/ms-playwright/" in exe or "/playwright/" in exe
        )
        if is_playwright_firefox or (kill_camoufox and is_camoufox):
            victims.append(pid)
    for sig in (15, 9):
        for pid in victims:
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        if sig == 15 and victims:
            time.sleep(0.25)


def log(**kw):
    kw.setdefault("ts", round(time.time(), 2))
    print(json.dumps(kw, ensure_ascii=False), flush=True)


@contextmanager
def output_lock():
    """Acquire the shared output lock for durable multi-process appends."""
    OUTPUT_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with _FILE_LOCK:
        with OUTPUT_LOCK.open("a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                lock_file.flush()
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def queue_size(q) -> int | None:
    """Best-effort queue size; multiprocessing qsize is not portable."""
    if q is None:
        return None
    try:
        return int(q.qsize())
    except (AttributeError, NotImplementedError, OSError):
        return None


def token_pool_alive() -> bool | None:
    """Return pool process health when the supervisor has a process handle."""
    if TS_POOL_REMOTE_ACTIVE:
        health = remote_token_pool_health()
        return bool(health and health.get("ok"))
    if TS_POOL_PROC is None:
        return None
    try:
        return bool(TS_POOL_PROC.is_alive())
    except (AttributeError, AssertionError, ValueError):
        return False


def token_pool_configured() -> bool:
    """Whether a local queue or the loopback persistent broker is selected."""
    return bool(TS_POOL_REMOTE_ACTIVE or TS_POOL is not None)


def _remote_pool_json(
    method: str,
    path: str,
    timeout: float,
) -> dict:
    """Call the loopback broker without inheriting ambient proxy settings."""
    req = urllib.request.Request(
        TS_POOL_SERVICE_URL + path,
        data=b"" if method == "POST" else None,
        method=method,
        headers={"Accept": "application/json", "Connection": "close"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=max(0.5, timeout)) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def remote_token_pool_health(force: bool = False) -> dict | None:
    """Return cached broker health; cache avoids a request per queue poll."""
    global _TS_REMOTE_HEALTH
    checked_at, cached = _TS_REMOTE_HEALTH
    if not force and time.time() - checked_at < 1.0:
        return cached
    try:
        health = _remote_pool_json("GET", "/health", timeout=1.5)
    except Exception:
        health = None
    _TS_REMOTE_HEALTH = (time.time(), health)
    return health


def activate_remote_token_pool() -> dict | None:
    """Select the persistent loopback broker when its worker is live."""
    global TS_POOL_REMOTE_ACTIVE
    health = remote_token_pool_health(force=True)
    TS_POOL_REMOTE_ACTIVE = bool(health and health.get("ok"))
    return health if TS_POOL_REMOTE_ACTIVE else None


def _take_remote_token(timeout_s: float) -> dict:
    timeout_s = max(0.1, min(float(timeout_s), 120.0))
    query = urllib.parse.urlencode({"timeout": round(timeout_s, 2)})
    return _remote_pool_json(
        "POST",
        f"/token?{query}",
        timeout=timeout_s + 3.0,
    )


def close_token_pool_handles() -> None:
    """Release parent-side multiprocessing queue/semaphore resources."""
    global TS_POOL, TS_POOL_STOP, TS_POOL_PROC
    q, TS_POOL = TS_POOL, None
    if q is not None:
        try:
            q.close()
        except (AttributeError, OSError, ValueError):
            pass
        try:
            q.join_thread()
        except (AttributeError, RuntimeError, OSError, ValueError):
            pass
    TS_POOL_STOP = None
    TS_POOL_PROC = None


def fresh_token_item(
    item: object,
    max_age: float = TOKEN_MAX_AGE,
    now: float | None = None,
) -> tuple[str, float] | None:
    """Return ``(token, age)`` only for a well-formed fresh pool item."""
    if not isinstance(item, dict):
        return None
    try:
        token = str(item.get("token") or "")
        age = (time.time() if now is None else now) - float(item.get("ts") or 0)
    except (TypeError, ValueError):
        return None
    if len(token) <= 20 or age < 0 or age > max_age:
        return None
    return token, age


def is_send_rate_limited(message: object) -> bool:
    text = str(message or "").lower()
    return "423" in text or "too many requests" in text or "rate limit" in text


async def wait_send_cooldown() -> None:
    """Hold new send-code calls during a process-wide server cooldown."""
    while True:
        delay = _SEND_COOLDOWN_UNTIL - time.time()
        if delay <= 0:
            return
        log(t="send_cooldown_wait", remain=round(delay, 1))
        await asyncio.sleep(min(delay, 2.0))


async def apply_send_cooldown(reason: str, multiplier: int = 1) -> None:
    """Extend the shared send-code backoff without serializing HTTP work."""
    global _SEND_COOLDOWN_UNTIL
    seconds = SEND_RATE_COOLDOWN * max(1, multiplier)
    async with _SEND_COOLDOWN_LOCK:
        _SEND_COOLDOWN_UNTIL = max(_SEND_COOLDOWN_UNTIL, time.time() + seconds)
        remain = _SEND_COOLDOWN_UNTIL - time.time()
    log(t="send_cooldown_set", reason=reason, remain=round(remain, 1))


def parse_proxy(url: str | None = None) -> dict:
    u = urllib.parse.urlparse(url or HTTP_PROXY)
    scheme = (u.scheme or "http").lower()
    # camoufox/playwright: socks5h -> socks5
    if scheme in ("socks5h", "socks5"):
        scheme = "socks5"
    elif scheme in ("socks4a", "socks4"):
        scheme = "socks4"
    return {
        "server": f"{scheme}://{u.hostname}:{u.port}",
        "username": urllib.parse.unquote(u.username or ""),
        "password": urllib.parse.unquote(u.password or ""),
    }


def proxy_dict_playwright(url: str | None = None) -> dict:
    u = urllib.parse.urlparse(url or HTTP_PROXY)
    scheme = (u.scheme or "http").lower()
    if scheme in ("socks5h", "socks5"):
        scheme = "socks5"
    elif scheme in ("socks4a", "socks4"):
        scheme = "socks4"
    d = {"server": f"{scheme}://{u.hostname}:{u.port}"}
    if u.username:
        d["username"] = urllib.parse.unquote(u.username)
        d["password"] = urllib.parse.unquote(u.password or "")
    return d


def _build_opener(proxy: str | None = None):
    """HTTP opener with http/https/socks5 proxy support."""
    proxy = proxy or HTTP_PROXY
    u = urllib.parse.urlparse(proxy)
    scheme = (u.scheme or "http").lower()
    if scheme.startswith("socks"):
        try:
            import socks
            from sockshandler import SocksiPyHandler

            stype = socks.SOCKS5 if "5" in scheme else socks.SOCKS4
            handler = SocksiPyHandler(
                stype,
                u.hostname,
                u.port or 1080,
                username=urllib.parse.unquote(u.username or "") or None,
                password=urllib.parse.unquote(u.password or "") or None,
            )
            return urllib.request.build_opener(handler)
        except Exception as e:
            log(t="socks_opener_err", e=str(e)[:120])
            # fall through to plain proxy handler (may fail)
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    )


def moemail(method: str, path: str, data: dict | None = None):
    headers = {
        "X-API-Key": MOEMAIL_KEY,
        "User-Agent": UA_FF,
        "Accept": "application/json",
    }
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(MOEMAIL + path, data=body, headers=headers, method=method)
    last = None
    for use_proxy in (False, True):
        try:
            if use_proxy:
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({"http": HTTP_PROXY, "https": HTTP_PROXY})
                )
                with opener.open(req, timeout=45) as r:
                    return json.loads(r.read().decode())
            with urllib.request.urlopen(req, timeout=45) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            last = e
    raise last  # type: ignore


def live_domains() -> list[str]:
    try:
        cfg = moemail("GET", "/api/config")
        ds = cfg.get("emailDomains") or []
        if isinstance(ds, str):
            ds = [x.strip() for x in ds.split(",") if x.strip()]
        if ds:
            pref = [d for d in DOMAINS_DEFAULT if d in ds]
            rest = [d for d in ds if d not in pref]
            random.shuffle(rest)
            return pref + rest
    except Exception as e:
        log(t="domains_err", e=str(e)[:100])
    d = list(DOMAINS_DEFAULT)
    random.shuffle(d)
    return d


def create_mailbox(domains: list[str] | None = None) -> tuple[str, str, str]:
    domains = domains or live_domains()
    name = "zx" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    last = None
    for domain in domains:
        try:
            data = moemail(
                "POST",
                "/api/emails/generate",
                {"name": name, "domain": domain, "expiryTime": 3600000},
            )
            if data.get("email") and data.get("id"):
                return data["email"], data["id"], domain
            last = data
        except Exception as e:
            last = str(e)
    raise RuntimeError(f"mailbox failed: {last}")


def delete_mailbox(mid: str):
    try:
        moemail("DELETE", f"/api/emails/{mid}")
    except Exception:
        pass


def poll_code(mid: str, timeout_s: int = 40) -> str:
    deadline = time.time() + timeout_s
    # first poll immediately; email often arrives in 1-3s
    while time.time() < deadline:
        try:
            data = moemail("GET", f"/api/emails/{mid}")
            msgs = (
                data.get("messages")
                or data.get("emails")
                or data.get("data")
                or []
            )
            if isinstance(data, dict) and data.get("message"):
                msgs = [data] + (msgs if isinstance(msgs, list) else [])
            if isinstance(msgs, dict):
                msgs = [msgs]

            def k(m):
                return str(m.get("receivedAt") or m.get("createdAt") or m.get("date") or "")

            for m in sorted(msgs or [], key=k, reverse=True):
                text = " ".join(
                    str(m.get(x) or "")
                    for x in ("subject", "text", "html", "body", "content", "message")
                )
                if not text.strip():
                    text = json.dumps(m, ensure_ascii=False)
                mm = re.search(r"\b(\d{6})\b", text)
                if mm:
                    return mm.group(1)
            blob = json.dumps(data, ensure_ascii=False)
            mm = re.search(r"\b(\d{6})\b", blob)
            if mm and ("zenmux" in blob.lower() or "code" in blob.lower() or "验证" in blob):
                return mm.group(1)
        except Exception:
            pass
        time.sleep(0.9)
    raise TimeoutError("otp timeout")


def extract_key(text: str) -> str | None:
    m = re.search(r"sk-ai-[A-Za-z0-9_-]+", text or "")
    return m.group(0) if m else None


def http(
    method: str,
    path: str,
    cookies: dict,
    data: dict | None = None,
    timeout: int = 40,
    extra_headers: dict | None = None,
    proxy: str | None = None,
) -> tuple[int | None, str, dict]:
    """HTTP call; optional per-call proxy. Merges Set-Cookie into cookies dict."""
    proxy = proxy or HTTP_PROXY
    ctoken = cookies.get("ctoken") or ""
    url = BASE + path
    if ctoken and "ctoken=" not in url:
        url += ("&" if "?" in url else "?") + "ctoken=" + urllib.parse.quote(ctoken)
    headers = {
        "User-Agent": UA_FF,
        "Accept": "application/json, text/plain, */*",
        "Origin": BASE,
        "Referer": BASE + "/login?source=web",
        "x-api-version": API_VER,
        "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items()),
    }
    if extra_headers:
        headers.update(extra_headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    opener = _build_opener(proxy)
    try:
        with opener.open(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            # merge set-cookie
            for sc in r.headers.get_all("Set-Cookie") or []:
                try:
                    part = sc.split(";", 1)[0]
                    if "=" in part:
                        k, v = part.split("=", 1)
                        cookies[k.strip()] = v.strip()
                except Exception:
                    pass
            return r.status, raw, cookies
    except Exception as e:
        raw = e.read().decode("utf-8", "replace") if hasattr(e, "read") else str(e)
        code = getattr(e, "code", None)
        return code, raw, cookies


def bootstrap_cookies(proxy: str | None = None) -> dict:
    """Hit login page to mint base cookies (ctoken/session/acw_tc)."""
    import http.cookiejar

    proxy = proxy or HTTP_PROXY
    cj = http.cookiejar.CookieJar()
    base = _build_opener(proxy)
    opener = urllib.request.build_opener(
        *base.handlers,
        urllib.request.HTTPCookieProcessor(cj),
    )
    req = urllib.request.Request(
        BASE + "/login?source=web",
        headers={"User-Agent": UA_FF, "Accept": "text/html,application/xhtml+xml"},
    )
    with opener.open(req, timeout=BOOTSTRAP_TIMEOUT) as r:
        r.read(2000)
    cookies = {c.name: c.value for c in cj}
    if not cookies.get("ctoken"):
        with opener.open(req, timeout=BOOTSTRAP_TIMEOUT) as r:
            r.read(1000)
        cookies = {c.name: c.value for c in cj}
    if not cookies.get("ctoken"):
        raise RuntimeError(f"bootstrap missing ctoken: {list(cookies)}")
    log(t="boot", keys=list(cookies.keys()), proxy=proxy.split("@")[-1])
    return cookies


def _vosk_model():
    global _VOSK_MODEL
    if _VOSK_MODEL is None:
        from vosk import Model

        _VOSK_MODEL = Model("./models/vosk-model-small")
    return _VOSK_MODEL


_STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "with", "is", "are",
    "this", "that", "it", "its", "be", "as", "at", "by", "from", "was", "were", "will",
}


def _normalize_asr(text: str) -> str:
    text = (text or "").strip().lower()
    # spoken digits occasionally appear as words
    repl = {
        "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
        "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
    }
    for k, v in repl.items():
        text = re.sub(rf"\b{k}\b", v, text)
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def asr_candidates(path: str) -> list[str]:
    cands: list[str] = []
    try:
        wav = path + ".wav"
        subprocess.check_call(
            ["ffmpeg", "-y", "-i", path, "-ac", "1", "-ar", "16000", wav],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        from vosk import KaldiRecognizer

        wf = wave.open(wav, "rb")
        rec = KaldiRecognizer(_vosk_model(), wf.getframerate())
        rec.SetWords(True)
        parts = []
        while True:
            data = wf.readframes(4000)
            if not data:
                break
            if rec.AcceptWaveform(data):
                parts.append(json.loads(rec.Result()).get("text", ""))
        parts.append(json.loads(rec.FinalResult()).get("text", ""))
        text = _normalize_asr(" ".join(p for p in parts if p))
        if text:
            cands.append(text)
            words = text.split()
            if len(words) > 2:
                cands.append(" ".join(words[1:]))
                cands.append(" ".join(words[:-1]))
                cands.append(" ".join(w for w in words if w not in _STOPWORDS))
                # drop first+last filler
                if len(words) > 3:
                    cands.append(" ".join(words[1:-1]))
            # no-space variant sometimes accepted for short phrases
            joined = re.sub(r"\s+", "", text)
            if 3 <= len(joined) <= 24:
                cands.append(joined)
    except Exception as e:
        log(t="vosk_err", e=str(e)[:80])
    out = []
    for c in cands:
        c = (c or "").strip()
        if c and c not in out:
            out.append(c)
    return out


async def wait_turnstile(page, timeout_s: int = 35) -> str | None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        tok = await page.evaluate(
            """() => {
              const el=document.querySelector('[name=cf-turnstile-response]');
              return el && el.value && el.value.length>20 ? el.value : null;
            }"""
        )
        if tok:
            return tok
        for f in page.frames:
            if "challenges.cloudflare.com" in (f.url or ""):
                try:
                    box = await f.locator("body").bounding_box()
                    if box:
                        await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
                except Exception:
                    pass
        await page.wait_for_timeout(250)
    return None


async def _open_login_email_and_wait_ts(page, timeout_s: int = 28) -> str:
    """On an already-open page: ensure email method, wait Turnstile token."""
    txt = ""
    clicked = False
    # A healthy cached page exposes the method almost immediately.  On a new
    # Firefox IP Protection circuit the SPA chunks can take several seconds;
    # the former 2.9 s loop misclassified that as a broken browser and paid a
    # full restart.  Try the existing document, then one cache-busted reload.
    for phase in range(2):
        for _ in range(60):
            txt = await page.evaluate("() => (document.body && document.body.innerText) || ''")
            if re.search(r"email|correo|邮箱", txt, re.I):
                break
            await page.wait_for_timeout(150)

        clicked = await page.evaluate(
            """() => {
              const btns=[...document.querySelectorAll('button')];
              const methods=btns.filter(b=>/continue with email|continuar con email|email|correo|邮箱/i.test(b.innerText||''));
              const el=methods[methods.length-1] || btns.find(b=>/email|correo|邮箱/i.test((b.innerText||'')+' '+(b.className||'')));
              if(!el) return false; el.click(); return true;
            }"""
        )
        if not clicked:
            btns = page.locator(
                "button.methodButton-e3IB1W41, button.methodButton, div.methodList button, button.emailMethod-7IbOUqfl, button[class*=emailMethod]"
            )
            n = await btns.count()
            if n >= 3:
                await btns.nth(2).click(force=True)
                clicked = True
            elif n:
                await btns.first.click(force=True)
                clicked = True
        if clicked:
            break
        if phase == 0:
            try:
                await page.goto(
                    f"{BASE}/login?source=web&r={random.randint(1000,9999)}",
                    wait_until="domcontentloaded",
                    timeout=16000,
                )
            except Exception:
                pass
            await page.wait_for_timeout(500)
    if not clicked:
        # Surface enough served-state evidence to distinguish an empty/failed
        # SPA from a selector drift without dumping cookies or page source.
        try:
            state = await page.evaluate(
                """() => ({
                  title: document.title || '',
                  text: ((document.body && document.body.innerText) || '').slice(0,120),
                  buttons: [...document.querySelectorAll('button')].slice(0,8).map(b=>(b.innerText||'').trim())
                })"""
            )
        except Exception:
            state = {}
        raise RuntimeError(f"mint: cannot open email method state={state}")
    try:
        await page.wait_for_selector("input#email", timeout=8000)
        await page.fill("input#email", f"ts{random.randint(10000,99999)}@example.com")
    except Exception:
        pass
    ts = await wait_turnstile(page, timeout_s)
    if not ts:
        raise RuntimeError("mint turnstile timeout")
    return ts


async def mint_turnstile(proxy_url: str | None = None, count: int = 1) -> str | list[str]:
    """Mint 1+ Turnstile tokens in ONE Camoufox session (reload between tokens).

    count=2 saves a full browser launch (~15-20s) by reusing session.
    """
    proxy_url = proxy_url or HTTP_PROXY
    proxy = parse_proxy(proxy_url)
    count = max(1, min(int(count), 3))
    tokens: list[str] = []

    # No BROWSER_LOCK here: mint runs in dedicated process so it can overlap Playwright RC.
    await CAMOUFOX_LOCK.acquire()
    try:
        browser_cm = AsyncCamoufox(
            headless="virtual",
            humanize=False,
            os="windows",
            geoip=True,
            proxy=proxy,
            window=(1280, 800),
        )
        browser = await browser_cm.__aenter__()
    finally:
        CAMOUFOX_LOCK.release()
    try:
        page = await browser.new_page(no_viewport=True)
        page.set_default_timeout(25000)
        await page.goto(f"{BASE}/login?source=web", wait_until="domcontentloaded")
        for i in range(count):
            if i > 0:
                try:
                    await page.goto(
                        f"{BASE}/login?source=web&r={random.randint(1000,9999)}",
                        wait_until="domcontentloaded",
                        timeout=15000,
                    )
                except Exception:
                    await page.reload(wait_until="domcontentloaded")
                await page.wait_for_timeout(300)
            ts = await _open_login_email_and_wait_ts(page, 24)
            tokens.append(ts)
            log(t="mint_ok", n=len(ts), i=i + 1, total=count, proxy=proxy_url.split("@")[-1])
    finally:
        try:
            await browser_cm.__aexit__(None, None, None)
        except Exception as e:
            log(t="mint_close_err", e=str(e)[:100])

    return tokens[0] if count == 1 else tokens


async def mint_turnstile_one(proxy_url: str | None = None) -> str:
    return await mint_turnstile(proxy_url, count=1)  # type: ignore


def _mint_pool_process_main(out_q, stop_ev, proxy_url: str, batch: int = 1):
    """Spawn-safe entrypoint into mint_worker.main (long-lived Camoufox)."""
    from mint_worker import main as mint_main
    mint_main(out_q, stop_ev, proxy_url, batch)


async def take_ts_token(
    timeout_s: float = 75.0,
    allow_local_mint: bool = True,
    pool_grace_s: float = 20.0,
) -> str:
    """Take a pre-minted Turnstile token from pool; optional local mint fallback.

    Avoid local mint while Playwright RC holds the machine — it crashes drivers on 2C/8G.
    ``pool_grace_s=0`` is useful to callers that have their own direct-mint
    fallback and must not wait an additional fixed 20 seconds.
    """
    global TS_POOL, TS_POOL_REMOTE_ACTIVE
    if TS_POOL_REMOTE_ACTIVE:
        remote_timeout = max(0.1, timeout_s + max(0.0, pool_grace_s))
        try:
            item = await asyncio.to_thread(_take_remote_token, remote_timeout)
            fresh = fresh_token_item(item)
            if not fresh:
                raise RuntimeError("remote pool returned stale/malformed token")
            token, age = fresh
            log(t="pool_get_remote", age=round(age, 1), source="persistent-service")
            return token
        except Exception as e:
            health = await asyncio.to_thread(remote_token_pool_health, True)
            still_alive = bool(health and health.get("ok"))
            log(
                t="pool_remote_err",
                e=str(e)[:140],
                alive=still_alive,
            )
            if still_alive:
                # An alive persistent producer timing out must not cause a
                # second Camoufox to start beside it on this 2C machine.
                raise RuntimeError("no remote turnstile token") from e
            TS_POOL_REMOTE_ACTIVE = False

    deadline = time.time() + timeout_s
    stale_n = 0
    while time.time() < deadline:
        if TS_POOL is not None:
            if token_pool_alive() is False:
                log(t="pool_dead")
                TS_POOL = None
                break
            try:
                item = TS_POOL.get_nowait()
            except queue_mod.Empty:
                await asyncio.sleep(0.1)
                continue
            except (EOFError, OSError, ValueError) as e:
                log(t="pool_get_err", e=str(e)[:100])
                TS_POOL = None
                break
            fresh = fresh_token_item(item)
            if fresh:
                tok, age = fresh
                log(t="pool_get", age=round(age, 1), qsize=queue_size(TS_POOL))
                return tok
            stale_n += 1
            if stale_n <= 6 or stale_n % 5 == 0:
                age = None
                if isinstance(item, dict):
                    try:
                        age = round(time.time() - float(item.get("ts") or 0), 1)
                    except (TypeError, ValueError):
                        pass
                log(t="pool_stale", age=age, n=stale_n)
            continue
        break
    pool_healthy = TS_POOL is not None and token_pool_alive() is not False
    if allow_local_mint and not pool_healthy and not BROWSER_SEM.locked():
        log(t="pool_fallback_mint", stale=stale_n)
        tok = await mint_turnstile(ROTATE_PROXY, count=1)
        return tok  # type: ignore
    # last resort: wait a bit more for pool only
    extra = time.time() + max(0.0, pool_grace_s)
    while time.time() < extra:
        if TS_POOL is not None:
            try:
                item = TS_POOL.get_nowait()
            except queue_mod.Empty:
                await asyncio.sleep(0.15)
                continue
            except (EOFError, OSError, ValueError) as e:
                log(t="pool_get_late_err", e=str(e)[:100])
                TS_POOL = None
                break
            fresh = fresh_token_item(item)
            if fresh:
                tok, age = fresh
                log(t="pool_get_late", age=round(age, 1))
                return tok
            stale_n += 1
            await asyncio.sleep(0.15)
            continue
    raise RuntimeError(f"no turnstile token (stale={stale_n}, local_mint={allow_local_mint})")




def api_send_code(cookies: dict, email: str, token: str, proxy: str | None = None) -> dict:
    token = (token or "").strip()
    if len(token) < 20:
        raise RuntimeError(f"send aborted: empty/short turnstile token len={len(token)}")
    payloads = [
        {"email": email, "source": "web", "token": token},
        {"email": email, "source": "web", "token": token, "cfTurnstileToken": token},
        {"email": email, "source": "web", "cfTurnstileToken": token, "token": token},
    ]
    last = (None, "")
    for i, body in enumerate(payloads):
        st, raw, cookies = http("POST", "/api/login/email/code/send", cookies, body, timeout=25, proxy=proxy)
        log(t="api_send", n=i + 1, st=st, body=raw[:180], tlen=len(token))
        if st == 200:
            return cookies
        last = (st, raw)
        # hard fail shapes that won't be fixed by alt payload names
        if st in (401, 403) or (raw and "rate" in raw.lower()):
            break
    raise RuntimeError(f"send failed: {last[0]} {last[1][:200]}")


def api_verify_code(cookies: dict, email: str, code: str, proxy: str | None = None) -> tuple[dict, dict]:
    st, raw, cookies = http(
        "POST",
        "/api/login/email/code/verify",
        cookies,
        {"email": email, "code": code, "source": "web"},
        timeout=30,
        proxy=proxy,
    )
    log(t="api_verify", st=st, body=raw[:220])
    if st != 200:
        st, raw, cookies = http(
            "POST",
            "/api/login/email/code/verify",
            cookies,
            {"email": email, "code": code},
            timeout=30,
            proxy=proxy,
        )
        log(t="api_verify2", st=st, body=raw[:220])
    if st != 200:
        raise RuntimeError(f"verify failed: {st} {raw[:200]}")
    st2, raw2, cookies = http("GET", "/api/user/info", cookies, timeout=25, proxy=proxy)
    udata = {}
    try:
        udata = json.loads(raw2).get("data") or {}
    except Exception:
        pass
    log(
        t="api_user",
        st=st2,
        need=udata.get("needVerify"),
        wl=udata.get("inWhiteList"),
        email=udata.get("email"),
        sid=bool(cookies.get("sessionId")),
    )
    if not udata.get("userId") and not cookies.get("sessionId"):
        raise RuntimeError("verify ok but no session/user")
    return cookies, udata


def api_create_key(cookies: dict, ts: str, proxy: str | None = None) -> str:
    body = {
        "name": f"payg-{random.randint(1000,9999)}",
        "tags": [],
        "cfTurnstileToken": ts,
    }
    st, raw, cookies = http("POST", "/api/api_key/create", cookies, body, timeout=30, proxy=proxy)
    log(t="api_create", st=st, body=raw[:280])
    key = extract_key(raw)
    if not key:
        raise RuntimeError(f"create failed: {st} {raw[:200]}")
    return key


def call_free_model(key: str) -> dict:
    opener = _build_opener(HTTP_PROXY)
    last = {}
    for model in FREE_MODELS[:1]:
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": "pong"}],
            "max_tokens": 16,
            "temperature": 0,
        }
        req = urllib.request.Request(
            BASE + "/api/v1/chat/completions",
            data=json.dumps(payload).encode(),
            method="POST",
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "User-Agent": UA_FF,
            },
        )
        try:
            with opener.open(req, timeout=35) as r:
                body = r.read().decode()
                return {"ok": r.status == 200, "model": model, "status": r.status, "body": body[:400]}
        except Exception as e:
            body = e.read().decode() if hasattr(e, "read") else str(e)
            last = {"ok": False, "model": model, "status": getattr(e, "code", None), "body": body[:300]}
    return last


async def solve_recaptcha(cookies: dict, proxy_url: str | None = None) -> tuple[bool, dict]:
    """Playwright FF audio reCAPTCHA; submit token via HTTP (more reliable than page fetch)."""
    proxy_url = proxy_url or HTTP_PROXY
    log(t="rc_proxy", proxy=proxy_url.split("@")[-1])
    async with BROWSER_SEM:
        return await _solve_recaptcha_unlocked(cookies, proxy_url)


async def force_recaptcha_widget(page) -> dict:
    """Render the explicit widget when the SPA stays on "Loading verification...".

    The current served page often loads ``window.grecaptcha`` but never calls
    ``grecaptcha.render``.  Historical working code already carried the same
    site key; forcing explicit render restores the actual anchor/bframe path
    without waiting for the stalled SPA state machine.
    """
    return await page.evaluate(
        """(sitekey) => {
          const result={loaded:typeof window.grecaptcha, rendered:false, error:null};
          const render=()=>{
            if (!(window.grecaptcha && typeof window.grecaptcha.render==='function')) return false;
            let host=document.querySelector('#zenmux-rc-host');
            if (!host){
              host=document.createElement('div');
              host.id='zenmux-rc-host';
              host.style.cssText='position:fixed;left:24px;top:100px;z-index:2147483647;background:#fff;padding:12px';
              document.body.appendChild(host);
            }
            if (host.dataset.rendered==='1') return true;
            try {
              window.__zenmuxRcWidget=window.grecaptcha.render(host, {
                sitekey,
                callback:(token)=>{window.__rcToken=token;},
                'expired-callback':()=>{window.__rcToken=null;}
              });
              host.dataset.rendered='1';
              return true;
            } catch(e) { result.error=String(e); return false; }
          };
          result.rendered=render();
          if (!result.rendered && !document.querySelector('script[data-zenmux-recaptcha]')) {
            const script=document.createElement('script');
            script.dataset.zenmuxRecaptcha='1';
            script.src='https://www.recaptcha.net/recaptcha/api.js?render=explicit';
            script.async=true; script.defer=true;
            script.onload=()=>{try{render();}catch(_){}};
            document.head.appendChild(script);
            result.injected=true;
          }
          return result;
        }""",
        RECAPTCHA_SITEKEY,
    )


async def _solve_recaptcha_unlocked(cookies: dict, proxy_url: str) -> tuple[bool, dict]:
    async with async_playwright() as p:
        browser = await p.firefox.launch(headless=True)
        context = await browser.new_context(
            proxy=proxy_dict_playwright(proxy_url),
            user_agent=UA_FF,
            viewport={"width": 1280, "height": 900},
            locale="en-US",
            # help recaptcha assets load over flaky proxy
            ignore_https_errors=True,
            service_workers="block",
        )
        await context.add_cookies(
            [
                {"name": k, "value": v, "domain": ".zenmux.ai", "path": "/"}
                for k, v in cookies.items()
            ]
        )
        # also set host-only cookies (some sessions bind without leading dot)
        try:
            await context.add_cookies(
                [
                    {"name": k, "value": v, "domain": "zenmux.ai", "path": "/"}
                    for k, v in cookies.items()
                ]
            )
        except Exception:
            pass

        def _ignore_pageerror(err):
            try:
                log(t="pageerror_swallowed", e=str(err)[:120])
            except Exception:
                pass

        context.on("pageerror", _ignore_pageerror)
        page = await context.new_page()
        page.on("pageerror", _ignore_pageerror)
        page.set_default_timeout(45000)
        await page.add_init_script(
            """
            window.addEventListener('error', e=>{try{e.preventDefault();e.stopImmediatePropagation()}catch(_){}}, true);
            window.addEventListener('unhandledrejection', e=>{try{e.preventDefault();e.stopImmediatePropagation()}catch(_){}}, true);
            Object.defineProperty(window,'confetti',{configurable:true,writable:true,value:function(){}});
            """
        )
        try:
            try:
                await page.goto(
                    f"{BASE}/verify?method=unknown&r={random.randint(1000,9999)}",
                    wait_until="domcontentloaded",
                    timeout=22000,
                )
            except Exception as e:
                log(t="rc_goto_err", e=str(e)[:120])
            await page.wait_for_timeout(700)

            # wait anchor — FAIL FAST: bad exits rarely recover after ~8-10s
            anchor = None
            box = None
            for i in range(18):
                url = page.url or ""
                if "/verify" not in url and "login" not in url:
                    try:
                        await page.goto(
                            f"{BASE}/verify?method=unknown&r={random.randint(1000,9999)}",
                            wait_until="domcontentloaded",
                            timeout=15000,
                        )
                    except Exception:
                        pass
                    await page.wait_for_timeout(300)
                st = await page.evaluate(
                    """() => ({
                      g: typeof window.grecaptcha,
                      ifr: document.querySelectorAll('iframe').length,
                      text: (document.body.innerText||'').slice(0,100),
                      url: location.href,
                      hasRc: !!document.querySelector('iframe[src*="recaptcha"],iframe[src*="anchor"]')
                    })"""
                )
                if i % 6 == 0:
                    log(t="rc_wait", i=i, **st)
                txt = (st.get("text") or "")
                if "Try again later" in txt or "automated queries" in txt:
                    mark_rc_blocked(proxy_url, "page_try_again")
                    return False, cookies
                if "dashboard" in url or "api-keys" in url:
                    return True, cookies
                for f in page.frames:
                    fu = f.url or ""
                    if "api2/anchor" in fu or ("recaptcha" in fu and "anchor" in fu):
                        anchor = f
                        break
                if anchor:
                    try:
                        box = await anchor.locator("body").bounding_box()
                    except Exception:
                        box = None
                    if box:
                        break
                # The live SPA currently reaches grecaptcha=object but can
                # remain on "Loading verification..." forever without calling
                # render.  Force the explicit widget before considering a
                # reload; retry once in case the script was only just loaded.
                if i in (8, 13) and not st.get("hasRc"):
                    try:
                        forced = await force_recaptcha_widget(page)
                        log(t="rc_force_render", i=i, result=forced)
                    except Exception as e:
                        log(t="rc_force_render_err", i=i, e=str(e)[:120])
                    await page.wait_for_timeout(700)
                await page.wait_for_timeout(180)
            if not anchor or not box:
                log(t="rc_no_anchor", proxy=proxy_url.split("@")[-1])
                if _is_vpg_proxy(proxy_url):
                    mark_rc_blocked(proxy_url, "no_anchor", ttl=1800)
                return False, cookies

            await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
            await page.wait_for_timeout(900)

            async def token_present():
                return await page.evaluate(
                    """() => {
                      if (window.__rcToken) return window.__rcToken;
                      const el=document.querySelector('#g-recaptcha-response, textarea[name="g-recaptcha-response"]');
                      return el && el.value && el.value.length>40 ? el.value : null;
                    }"""
                )

            tok = await token_present()
            if tok:
                ok, cookies = submit_rc_http(cookies, tok, proxy=proxy_url)
                return ok, cookies

            # open bframe / audio — fail fast
            bframe = None
            for i in range(16):
                for f in page.frames:
                    u = f.url or ""
                    if "api2/bframe" in u or "bframe" in u:
                        bframe = f
                        break
                if bframe:
                    break
                if box and i % 3 == 0:
                    await page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
                await page.wait_for_timeout(220)
            if not bframe:
                # checkbox-only pass?
                tok = await token_present()
                if tok:
                    ok, cookies = submit_rc_http(cookies, tok, proxy=proxy_url)
                    if ok:
                        return True, cookies
                log(t="rc_no_bframe", frames=[(f.url or "")[:90] for f in page.frames])
                return False, cookies
            log(t="rc_bframe", url=(bframe.url or "")[:120])

            await page.wait_for_timeout(350 + random.randint(0, 250))
            for attempt in range(2):
                # if already blocked text, fail fast
                try:
                    pre = await bframe.evaluate("() => (document.body && document.body.innerText) || ''")
                    if "Try again later" in (pre or "") or "automated queries" in (pre or ""):
                        mark_rc_blocked(proxy_url, "try_again_later_pre")
                        log(t="rc_ip_blocked", proxy=proxy_url.split("@")[-1], stage="pre_audio")
                        return False, cookies
                except Exception:
                    pass
                clicked = False
                for sel in [
                    "#recaptcha-audio-button",
                    ".rc-button-audio",
                    "button#recaptcha-audio-button",
                    'button[title*="audio" i]',
                    "#audio-button",
                ]:
                    try:
                        loc = bframe.locator(sel)
                        if await loc.count():
                            await loc.first.click(force=True, timeout=2000)
                            clicked = True
                            log(t="rc_audio_click", sel=sel, attempt=attempt)
                            break
                    except Exception as e:
                        log(t="rc_audio_click_err", sel=sel, e=str(e)[:80])
                if not clicked:
                    try:
                        await bframe.evaluate(
                            """() => {
                              const sels=['#recaptcha-audio-button','.rc-button-audio','button[title*="audio" i]','#audio-button'];
                              for (const s of sels){ const el=document.querySelector(s); if(el){ el.click(); return s; } }
                              const bs=[...document.querySelectorAll('button')];
                              const hit=bs.find(b=>/audio/i.test(b.id+b.className+(b.title||'')+(b.getAttribute('aria-label')||'')));
                              if(hit){ hit.click(); return 'fallback'; }
                              return null;
                            }"""
                        )
                    except Exception:
                        pass
                await page.wait_for_timeout(650)
                try:
                    src0 = await bframe.evaluate(
                        """() => {
                          const a=document.querySelector('audio');
                          if (a && a.src) return a.src;
                          const l=document.querySelector('.rc-audiochallenge-tdownload-link,a[href*="payload"]');
                          return l ? l.href : null;
                        }"""
                    )
                except Exception:
                    src0 = None
                if src0:
                    log(t="rc_audio_ready", attempt=attempt)
                    break
                try:
                    info = await bframe.evaluate(
                        """() => ({
                          text:(document.body.innerText||'').slice(0,160),
                          ids:[...document.querySelectorAll('button,a')].map(e=>e.id||e.className).slice(0,8)
                        })"""
                    )
                    log(t="rc_bframe_info", attempt=attempt, info=info)
                    txt = (info or {}).get("text") or ""
                    if "Try again later" in txt or "automated queries" in txt:
                        log(t="rc_ip_blocked", proxy=proxy_url.split("@")[-1])
                        mark_rc_blocked(proxy_url, "try_again_later")
                        return False, cookies
                except Exception as e:
                    log(t="rc_bframe_info_err", e=str(e)[:80])

            opener = _build_opener(proxy_url)
            audio_path = str(RAW / f"rcapi_{int(time.time())}_{random.randint(1000,9999)}.mp3")

            async def get_src():
                try:
                    return await bframe.evaluate(
                        """() => {
                          const a=document.querySelector('audio');
                          if (a && a.src) return a.src;
                          const l=document.querySelector('.rc-audiochallenge-tdownload-link,a[href*="payload"]');
                          return l ? l.href : null;
                        }"""
                    )
                except Exception:
                    return None

            # 2 audio rounds max; first good answer usually works
            for rnd in range(2):
                src = await get_src()
                if not src:
                    try:
                        await bframe.evaluate(
                            "() => { const el=document.querySelector('#recaptcha-audio-button,.rc-button-audio'); if(el) el.click(); }"
                        )
                    except Exception:
                        pass
                    await page.wait_for_timeout(700)
                    src = await get_src()
                log(t="rc_src", rnd=rnd, has=bool(src))
                if not src:
                    tok = await token_present()
                    if tok:
                        ok, cookies = submit_rc_http(cookies, tok, proxy=proxy_url)
                        if ok:
                            return True, cookies
                    continue
                try:
                    req = urllib.request.Request(
                        src,
                        headers={
                            "User-Agent": UA_FF,
                            "Referer": "https://www.recaptcha.net/",
                        },
                    )
                    with opener.open(req, timeout=25) as r:
                        open(audio_path, "wb").write(r.read())
                except Exception as e:
                    log(t="audio_err", e=str(e)[:100])
                    continue
                answers = await asyncio.to_thread(asr_candidates, audio_path)
                # try top 3 candidates only
                answers = answers[:3]
                log(t="rc_ans", answers=answers)
                for ans in answers:
                    try:
                        await bframe.evaluate(
                            """(a) => {
                              const inp=document.querySelector('#audio-response');
                              if(!inp) return false;
                              inp.focus(); inp.value=a;
                              inp.dispatchEvent(new Event('input',{bubbles:true}));
                              inp.dispatchEvent(new Event('change',{bubbles:true}));
                              const btn=document.querySelector('#recaptcha-verify-button');
                              if(btn) btn.click();
                              return true;
                            }""",
                            ans,
                        )
                    except Exception as e:
                        log(t="rc_submit_frame", e=str(e)[:80])
                    await page.wait_for_timeout(800)
                    tok = await token_present()
                    if tok:
                        ok, cookies = submit_rc_http(cookies, tok, proxy=proxy_url)
                        if ok:
                            for c in await context.cookies():
                                cookies[c["name"]] = c["value"]
                            return True, cookies
                    st, raw, cookies = http("GET", "/api/user/info", cookies, timeout=12, proxy=proxy_url)
                    try:
                        ud = json.loads(raw).get("data") or {}
                        if ud.get("needVerify") is False or ud.get("inWhiteList") is True:
                            for c in await context.cookies():
                                cookies[c["name"]] = c["value"]
                            return True, cookies
                    except Exception:
                        pass
                try:
                    await bframe.evaluate(
                        "() => { const b=document.querySelector('#recaptcha-reload-button,.rc-button-reload'); if(b) b.click(); }"
                    )
                except Exception:
                    pass
                await page.wait_for_timeout(400)
            # final cookie sync
            for c in await context.cookies():
                cookies[c["name"]] = c["value"]
            st, raw, cookies = http("GET", "/api/user/info", cookies, timeout=20, proxy=proxy_url)
            try:
                ud = json.loads(raw).get("data") or {}
                if ud.get("needVerify") is False or ud.get("inWhiteList") is True:
                    return True, cookies
            except Exception:
                pass
            return False, cookies
        finally:
            try:
                await browser.close()
            except Exception:
                pass


def submit_rc_http(cookies: dict, token: str, proxy: str | None = None) -> tuple[bool, dict]:
    st, raw, cookies = http(
        "POST",
        "/api/login/recaptcha/verification",
        cookies,
        {"token": token},
        timeout=30,
        proxy=proxy,
    )
    log(t="rc_http", st=st, body=raw[:180])
    if st == 200:
        return True, cookies
    return False, cookies


def append_account(rec: dict):
    """Append account JSONL + write new keys to keys_api_v2.txt and per-run file."""
    with output_lock():
        with ACCOUNTS.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        key = rec.get("key")
        if key:
            line = key.strip() + "\n"
            for path in (KEYS, KEYS_RUN):
                with path.open("a", encoding="utf-8") as f:
                    f.write(line)
                    f.flush()
                    os.fsync(f.fileno())
            log(t="key_saved", key=key[:28] + "...", file=str(KEYS.name), run=str(KEYS_RUN.name))


async def run_one(idx: int, domains: list[str], skip_chat: bool = True) -> dict:
    t0 = time.time()
    rec: dict = {
        "idx": idx,
        "ok": False,
        "ts": time.time(),
        "mode": "api-pool-v2",
        "run_tag": RUN_TAG,
    }
    mid = None
    try:
        email, mid, domain = create_mailbox(domains)
        rec.update({"email": email, "mailbox_id": mid, "domain": domain})
        log(t="start", idx=idx, email=email)

        # Login/API transport normally uses ROTATE, with a health-ranked VPG
        # fallback.  This uses the repaired proxy pool without confusing
        # ordinary reachability with Google's separate reCAPTCHA reputation.
        cookies = None
        label = ""
        proxy_url = ""
        last_boot_error = None
        for route_n, (candidate_label, candidate_url) in enumerate(login_proxy_candidates(), 1):
            label, proxy_url = candidate_label, candidate_url
            rec["proxy_login"] = f"{label}:{proxy_url.split('@')[-1]}"
            log(
                t="proxy_login",
                n=route_n,
                label=label,
                proxy=proxy_url.split("@")[-1],
                strategy=LOGIN_PROXY_STRATEGY,
            )
            try:
                cookies = await asyncio.to_thread(bootstrap_cookies, proxy_url)
                break
            except Exception as e:
                last_boot_error = e
                log(t="boot_route_fail", label=label, e=str(e)[:140])
        if cookies is None:
            raise RuntimeError(f"all bootstrap routes failed: {last_boot_error}")
        # Send-code retries are globally rate-aware.  A 423 from one worker
        # used to make the other worker immediately spend another fresh token
        # on the same cooldown window.
        last_send_err = None
        for attempt in range(SEND_RETRIES):
            await wait_send_cooldown()
            # With two workers, a newly minted token may be consumed by a
            # just-whitelisted account before the second login wakes.  The old
            # 25+20s budget then failed a perfectly healthy account during one
            # transient pool mint retry.  A longer pool-only budget costs
            # nothing on the healthy path and prevents starvation.
            ts_login = await take_ts_token(
                35 if attempt else 45,
                pool_grace_s=30,
            )
            try:
                cookies = await asyncio.to_thread(api_send_code, cookies, email, ts_login, proxy_url)
                last_send_err = None
                break
            except Exception as e:
                last_send_err = e
                msg = str(e)
                log(t="send_retry", n=attempt + 1, e=msg[:140])
                if is_send_rate_limited(msg):
                    await apply_send_cooldown("423", multiplier=min(attempt + 1, 2))
                    try:
                        cookies = await asyncio.to_thread(bootstrap_cookies, proxy_url)
                    except Exception:
                        pass
                    continue
                if "token" in msg.lower() or "Validation" in msg or "403" in msg or "401" in msg:
                    try:
                        cookies = await asyncio.to_thread(bootstrap_cookies, proxy_url)
                    except Exception as be:
                        log(t="boot_retry_err", e=str(be)[:100])
                await asyncio.sleep(0.2)
        if last_send_err is not None:
            raise last_send_err

        code = await asyncio.to_thread(poll_code, mid, 35)
        log(t="otp", code=code)
        cookies, udata = await asyncio.to_thread(api_verify_code, cookies, email, code, proxy_url)
        rec["user_id"] = udata.get("userId")
        rec["account_id"] = udata.get("accountId")
        rec["needVerify_after_login"] = udata.get("needVerify")
        if not cookies.get("sessionId"):
            raise RuntimeError("no sessionId after verify")
        needed_rc = udata.get("needVerify") is not False

        # skip heavy cookie dumps for speed (keep only occasional)
        if idx % 10 == 0:
            (RAW / f"cookies_api_{idx}_{int(time.time())}.json").write_text(
                json.dumps(cookies, indent=2), encoding="utf-8"
            )

        if needed_rc:
            ok = False
            used_proxies: set[str] = set()
            # Default: two fixed country exits.  The live route probe shows
            # they mount the anchor while ROTATE did not; retry selection is
            # still configurable with RC_PROXY_STRATEGY.
            for i in range(RC_ATTEMPTS):
                plabel, pxy = pick_rc_proxy(attempt=i, exclude=used_proxies)
                if plabel != "ROTATE":
                    used_proxies.add(pxy)
                log(
                    t="rc_try",
                    n=i + 1,
                    label=plabel,
                    proxy=pxy.split("@")[-1],
                    strategy=RC_PROXY_STRATEGY,
                )
                try:
                    ok, cookies = await solve_recaptcha(cookies, proxy_url=pxy)
                except Exception as e:
                    log(t="rc_ex", e=str(e)[:160])
                    ok = False
                    if "Connection closed" in str(e) or "Target closed" in str(e):
                        # The mint worker remains alive while an RC attempt is
                        # retried; do not take its Camoufox down with Playwright.
                        cleanup_orphan_browsers(kill_camoufox=False)
                        await asyncio.sleep(0.2)
                check_proxy = HOME_PROXY_RAW if plabel == "HOME" else pxy
                st, raw, cookies = await asyncio.to_thread(
                    http, "GET", "/api/user/info", cookies, None, 12, None, check_proxy or proxy_url
                )
                if st not in (200, None) or not raw:
                    st, raw, cookies = await asyncio.to_thread(
                        http, "GET", "/api/user/info", cookies, None, 12, None, proxy_url
                    )
                try:
                    udata = json.loads(raw).get("data") or udata
                except Exception:
                    pass
                log(
                    t="rc_check",
                    ok=ok,
                    need=udata.get("needVerify"),
                    wl=udata.get("inWhiteList"),
                    proxy=pxy.split("@")[-1],
                    label=plabel,
                )
                if udata.get("needVerify") is False or udata.get("inWhiteList") is True:
                    ok = True
                    rec["proxy_rc"] = f"{plabel}:{pxy.split('@')[-1]}"
                    break
            if udata.get("needVerify") is True and udata.get("inWhiteList") is not True:
                raise RuntimeError("recaptcha/whitelist not cleared")

        # Do not prefetch this before a potentially minute-long reCAPTCHA
        # solve.  The prefetch was often valid when dequeued but expired by
        # /api/api_key/create, forcing a second slow request.  The rotating
        # mint worker maintains one <POOL_TOKEN_MAX_AGE ready token instead.
        rec["key_token_deferred"] = needed_rc
        ts_key = await take_ts_token(
            45,
            allow_local_mint=True,
            pool_grace_s=30,
        )

        try:
            key = await asyncio.to_thread(api_create_key, cookies, ts_key, proxy_url)
        except Exception as e:
            log(t="create_retry", e=str(e)[:120])
            ts_key = await take_ts_token(30, allow_local_mint=True)
            key = await asyncio.to_thread(api_create_key, cookies, ts_key, proxy_url)

        rec["key"] = key
        rec["chat"] = {"ok": True, "model": "skipped", "status": 0} if skip_chat else call_free_model(key)
        rec["needVerify"] = udata.get("needVerify")
        rec["inWhiteList"] = udata.get("inWhiteList")
        rec["ok"] = True
        rec["wall_s"] = round(time.time() - t0, 1)
        log(t="done", idx=idx, key=key[:28] + "...", wall=rec["wall_s"], proxy=rec.get("proxy_login"), rc=rec.get("proxy_rc"))
        return rec
    except Exception as e:
        rec["error"] = str(e)[:300]
        rec["wall_s"] = round(time.time() - t0, 1)
        log(t="fail", idx=idx, error=rec["error"], wall=rec["wall_s"])
        return rec
    finally:
        if mid:
            delete_mailbox(mid)
        # do NOT pkill browsers here: mint pool process is long-lived


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=3)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--sleep", type=float, default=0.25)
    ap.add_argument("--domain", default=None)
    ap.add_argument("--skip-chat", action="store_true", default=True)
    ap.add_argument("--chat", action="store_true", help="probe free model")
    args = ap.parse_args()
    skip_chat = not args.chat

    if not os.environ.get("DISPLAY"):
        if not Path("/tmp/.X11-unix/X99").exists():
            subprocess.Popen(
                ["Xvfb", ":99", "-screen", "0", "1920x1080x24", "-ac"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(1)
        os.environ["DISPLAY"] = ":99"

    try:
        _vosk_model()
        log(t="vosk_ready")
    except Exception as e:
        log(t="vosk_err", e=str(e)[:80])

    ensure_ipp_pool()
    # Reuse the host-local persistent minter when available.  Its Camoufox is
    # intentionally long-lived, so startup cleanup must not kill it.
    remote_health = activate_remote_token_pool()
    remote_pool = bool(remote_health)
    cleanup_orphan_browsers(kill_camoufox=not remote_pool)
    log(
        t="cleanup_done",
        pool_source="persistent-service" if remote_pool else "local-process",
    )
    # Playwright cannot do socks5+auth; bridge home residential to local no-auth socks
    ensure_home_bridge()

    n = max(1, args.count)
    # on 2C/8G: workers=2 is ok because only 1 Playwright RC + 1 Camoufox mint
    workers = max(1, min(args.workers, n, 2))
    domains = [args.domain] if args.domain else live_domains()

    # ensure key files exist (new batch; do not touch old keys_api.txt)
    KEYS.touch(exist_ok=True)
    KEYS_RUN.touch(exist_ok=True)
    log(
        t="out_files",
        keys=str(KEYS),
        keys_run=str(KEYS_RUN),
        accounts=str(ACCOUNTS),
        home=bool(HOME_PROXY),
        token_max_age=TOKEN_MAX_AGE,
        pool_token_max_age=POOL_TOKEN_MAX_AGE,
        pool_target=TOKEN_POOL_TARGET,
        pool_refill_delay=TOKEN_POOL_REFILL_DELAY,
        rc_strategy=RC_PROXY_STRATEGY,
        rc_attempts=RC_ATTEMPTS,
        ipp_host=IPP_PROXY_HOST,
        login_proxy_strategy=LOGIN_PROXY_STRATEGY,
        pool_source="persistent-service" if remote_pool else "local-process",
    )

    global TS_POOL, TS_POOL_STOP, TS_POOL_PROC
    try:
        mp.set_start_method("spawn", force=True)
    except RuntimeError:
        pass
    mint_proc = None
    if remote_pool:
        TS_POOL = TS_POOL_STOP = TS_POOL_PROC = None
        log(
            t="pool_remote",
            url=TS_POOL_SERVICE_URL,
            qsize=remote_health.get("queue_size"),
            worker_pid=remote_health.get("worker_pid"),
            service_uptime=remote_health.get("service_uptime_s"),
        )
    else:
        TS_POOL = mp.Queue(maxsize=4)  # small: tokens expire fast
        TS_POOL_STOP = mp.Event()
        mint_proxy = ROTATE_PROXY
        mint_proc = mp.Process(
            target=_mint_pool_process_main,
            args=(TS_POOL, TS_POOL_STOP, mint_proxy, 1),
            daemon=True,
        )
        mint_proc.start()
        TS_POOL_PROC = mint_proc
        log(t="pool_start", pid=mint_proc.pid, proxy=mint_proxy.split("@")[-1])
        # warm until first token (persistent browser ~12-20s)
        warm_deadline = time.time() + 30
        while time.time() < warm_deadline:
            if (queue_size(TS_POOL) or 0) >= 1:
                break
            await asyncio.sleep(0.2)
        log(t="pool_warm", qsize=queue_size(TS_POOL))

    log(t="batch_start", count=n, workers=workers, domains=domains, mode="api-pool-v2")

    q: asyncio.Queue = asyncio.Queue()
    for i in range(n):
        q.put_nowait(i)
    results: list = [None] * n

    async def worker(wid: int):
        await asyncio.sleep(0.15 * wid)
        while True:
            try:
                idx = q.get_nowait()
            except asyncio.QueueEmpty:
                return
            ds = domains[idx % len(domains) :] + domains[: idx % len(domains)]
            rec = await run_one(idx, ds, skip_chat=skip_chat)
            rec["worker"] = wid
            results[idx] = rec
            append_account(rec)
            print(
                json.dumps({k: rec[k] for k in rec if k != "chat"}, ensure_ascii=False)[
                    :500
                ],
                flush=True,
            )
            if not q.empty():
                await asyncio.sleep(args.sleep)

    try:
        await asyncio.gather(*[worker(w) for w in range(workers)])
    finally:
        if mint_proc is not None:
            try:
                TS_POOL_STOP.set()
                mint_proc.join(timeout=4)
                if mint_proc.is_alive():
                    mint_proc.terminate()
                    mint_proc.join(timeout=2)
                if mint_proc.is_alive():
                    mint_proc.kill()
            except Exception:
                pass
            close_token_pool_handles()
        # A remote Camoufox belongs to the service and survives this batch.
        cleanup_orphan_browsers(kill_camoufox=not remote_pool)
        log(t="shutdown_cleanup", pool_source="remote" if remote_pool else "local")

    results = [
        r if r is not None else {"idx": i, "ok": False, "error": "missing"}
        for i, r in enumerate(results)
    ]
    ok = sum(1 for r in results if r.get("ok"))
    summary = {
        "run_tag": RUN_TAG,
        "total": len(results),
        "ok": ok,
        "fail": len(results) - ok,
        "workers": workers,
        "mode": "api-pool-v2",
        "keys_file": str(KEYS),
        "keys_run_file": str(KEYS_RUN),
        "home_proxy": bool(HOME_PROXY),
        "results": results,
    }
    SUMMARY.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    # also mirror keys count
    try:
        kcount = sum(1 for line in KEYS.read_text(encoding="utf-8").splitlines() if line.strip())
    except Exception:
        kcount = 0
    print(
        json.dumps(
            {
                "total": summary["total"],
                "ok": ok,
                "fail": summary["fail"],
                "mode": "api-pool-v2",
                "run_tag": RUN_TAG,
                "keys_file": str(KEYS),
                "keys_run_file": str(KEYS_RUN),
                "keys_total": kcount,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )


if __name__ == "__main__":
    asyncio.run(main())
