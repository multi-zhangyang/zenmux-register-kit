#!/usr/bin/env python3
"""Find reusable whitelisted sessions without exposing their secrets.

The registration/reCAPTCHA path is necessarily slow and volatile.  This
module makes existing cookie snapshots a first-class inventory: validate them
with bounded concurrent `/api/user/info` requests, deduplicate by account,
and hand live sessions to the fast farming path.  Cookie values never appear
in its report or stdout.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import batch_api as ba

HEALTH_FILE = "session_health.json"


@dataclass
class LiveSession:
    path: Path
    cookies: dict[str, str]
    email: str
    user_id: str
    account_id: str
    modified: float


def load_session_health(raw: Path) -> dict[str, dict[str, Any]]:
    path = raw / HEALTH_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return {}


def save_session_health(raw: Path, health: dict[str, dict[str, Any]]) -> None:
    path = raw / HEALTH_FILE
    tmp = path.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(health, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def record_session_outcome(
    raw: Path,
    cookie_path: Path,
    keys: int,
    stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Update a redacted health score used to prioritize future inventory scans."""
    health = load_session_health(raw)
    name = cookie_path.name
    item = dict(health.get(name) or {})
    stats = stats or {}
    reason = str(stats.get("stop_reason") or "unknown")
    now = time.time()
    item["last_checked"] = now
    item["last_reason"] = reason
    item["last_keys"] = int(keys)
    item["runs"] = int(item.get("runs") or 0) + 1
    score = float(item.get("score") or 0)
    if keys > 0:
        item["successes"] = int(item.get("successes") or 0) + 1
        item["keys_total"] = int(item.get("keys_total") or 0) + int(keys)
        item["last_success"] = now
        item["disabled"] = False
        score = min(100.0, score + 10.0 + min(keys, 10))
    elif reason == "session_not_whitelisted":
        item["disabled"] = True
        score = -100.0
    elif reason == "create_failure_budget":
        item["cooldown_until"] = now + 900
        score -= 10.0
    # Pool/mint timeouts are infrastructure failures; do not punish a session.
    item["score"] = round(score, 1)
    health[name] = item
    save_session_health(raw, health)
    return item


def cookie_candidates(raw: Path) -> list[Path]:
    health = load_session_health(raw)
    now = time.time()
    candidates = list(raw.glob("cookies_api_*.json")) + list(raw.glob("farm_cookies_*.json"))

    def rank(path: Path):
        item = health.get(path.name) or {}
        disabled = bool(item.get("disabled"))
        cooling = float(item.get("cooldown_until") or 0) > now
        score = float(item.get("score") or 0)
        # Enabled, known-good, non-cooling sessions first; newest snapshot is
        # still the tie breaker when no runtime outcome exists.
        return (not disabled, not cooling, score, path.stat().st_mtime)

    return [
        path
        for path in sorted(candidates, key=rank, reverse=True)
        if not bool((health.get(path.name) or {}).get("disabled"))
    ]


def mask_email(email: str) -> str:
    if "@" not in email:
        return "***" if email else ""
    name, domain = email.split("@", 1)
    return f"{name[:2]}***@{domain}"


def _inspect_one(path: Path) -> tuple[Path, dict[str, Any]]:
    try:
        cookies = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(cookies, dict) or not cookies.get("sessionId"):
            return path, {"live": False, "reason": "no_session"}
        status, raw, updated = ba.http(
            "GET", "/api/user/info", cookies, timeout=12, proxy=ba.ROTATE_PROXY
        )
        try:
            user = json.loads(raw).get("data") or {}
        except (TypeError, ValueError, json.JSONDecodeError):
            user = {}
        live = bool(user.get("inWhiteList") is True or user.get("needVerify") is False)
        return path, {
            "live": live,
            "status": status,
            "cookies": updated,
            "email": str(user.get("email") or ""),
            "user_id": str(user.get("userId") or ""),
            "account_id": str(user.get("accountId") or ""),
            "need_verify": user.get("needVerify"),
            "in_whitelist": user.get("inWhiteList"),
        }
    except Exception as exc:
        return path, {"live": False, "reason": str(exc)[:140]}


async def discover_live_sessions(
    raw: Path | None = None,
    *,
    limit: int = 120,
    workers: int = 4,
    max_sessions: int = 8,
) -> tuple[list[LiveSession], list[dict[str, Any]]]:
    """Return live sessions plus redacted inspection records.

    Requests are bounded because every candidate is an external state check.
    Results are deduplicated after collection so the newest valid cookie for
    each email wins without serially probing hundreds of old snapshots.
    """
    raw = raw or ba.RAW
    candidates = cookie_candidates(raw)[: max(0, limit)]
    sessions: list[LiveSession] = []
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    # Inspect newest snapshots in bounded windows and stop as soon as enough
    # usable accounts are found.  The previous gather-all implementation still
    # issued every request in --scan-limit even when the first few files
    # already satisfied --max-sessions.
    width = max(1, workers)
    for offset in range(0, len(candidates), width):
        batch = candidates[offset : offset + width]
        inspected = await asyncio.gather(
            *(asyncio.to_thread(_inspect_one, path) for path in batch)
        )
        for path, info in inspected:
            email = str(info.get("email") or "")
            record = {
                "file": path.name,
                "live": bool(info.get("live")),
                "status": info.get("status"),
                "email": mask_email(email),
                "need_verify": info.get("need_verify"),
                "in_whitelist": info.get("in_whitelist"),
                "reason": info.get("reason"),
            }
            records.append(record)
            if not info.get("live") or not email or email in seen or len(sessions) >= max_sessions:
                continue
            cookies = info.get("cookies")
            if not isinstance(cookies, dict):
                continue
            seen.add(email)
            sessions.append(
                LiveSession(
                    path=path,
                    cookies=cookies,
                    email=email,
                    user_id=str(info.get("user_id") or ""),
                    account_id=str(info.get("account_id") or ""),
                    modified=path.stat().st_mtime,
                )
            )
        if len(sessions) >= max_sessions:
            break
    return sessions, records


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=120, help="cookie files to inspect")
    parser.add_argument("--workers", type=int, default=4, help="bounded status-check workers")
    parser.add_argument("--max-sessions", type=int, default=8, help="live sessions to retain")
    parser.add_argument("--out", type=Path, default=ba.RAW / "session_inventory.json")
    args = parser.parse_args()
    sessions, records = await discover_live_sessions(
        limit=args.limit, workers=args.workers, max_sessions=args.max_sessions
    )
    summary = {
        "candidates_checked": len(records),
        "live_sessions": len(sessions),
        "live": [
            {
                "file": session.path.name,
                "email": mask_email(session.email),
                "user_id": session.user_id,
                "account_id": session.account_id,
            }
            for session in sessions
        ],
        "records": records,
    }
    args.out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"checked": len(records), "live": len(sessions), "out": str(args.out)}))


if __name__ == "__main__":
    asyncio.run(main())
