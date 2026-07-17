#!/usr/bin/env python3
"""Produce a redacted, dependency-free health report from ``out/``.

The automation already persists JSONL records, but those records were hard to
compare across batches and contained sensitive session/key material.  This
tool reports only aggregate outcomes, error families, domain performance and
key-file counts; it never emits a key, cookie, mailbox id, or full email.
"""
from __future__ import annotations

import argparse
import collections
import json
from pathlib import Path
from typing import Any


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            # Preserve evidence of a damaged append without exposing its body.
            rows.append({"ok": False, "_parse_error": line_no})
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows


def error_family(record: dict[str, Any]) -> str:
    if record.get("ok"):
        return "ok"
    if record.get("_parse_error"):
        return "corrupt_jsonl"
    message = str(record.get("error") or "unknown").lower()
    if "recaptcha" in message or "whitelist" in message:
        return "recaptcha_or_whitelist"
    if "too many requests" in message or "rate limit" in message or " 423" in message:
        return "rate_limited"
    if "validation failed" in message or "turnstile" in message or "token" in message:
        return "turnstile_or_token"
    if "otp" in message or "code" in message:
        return "otp_or_mail"
    if "connection closed" in message or "target closed" in message or "driver" in message:
        return "browser_driver"
    if "unauthorized" in message or " 401" in message:
        return "session_or_auth"
    return "other"


def ratio(ok: int, total: int) -> float | None:
    return round(ok * 100 / total, 1) if total else None


def account_file_report(path: Path) -> dict[str, Any]:
    rows = read_jsonl(path)
    total = len(rows)
    ok = sum(bool(row.get("ok")) for row in rows)
    failures = collections.Counter(error_family(row) for row in rows if not row.get("ok"))
    domains: dict[str, list[int]] = {}
    runs = collections.Counter()
    for row in rows:
        if row.get("run_tag"):
            runs[str(row["run_tag"])] += 1
        domain = str(row.get("domain") or "unknown")
        stat = domains.setdefault(domain, [0, 0])
        stat[0] += 1
        stat[1] += int(bool(row.get("ok")))
    domain_rows = [
        {"domain": domain, "total": stat[0], "ok": stat[1], "ok_pct": ratio(stat[1], stat[0])}
        for domain, stat in domains.items()
    ]
    domain_rows.sort(
        key=lambda item: (item["ok_pct"] is not None, item["ok_pct"] or -1, item["total"]),
        reverse=True,
    )
    return {
        "file": path.name,
        "records": total,
        "ok": ok,
        "fail": total - ok,
        "ok_pct": ratio(ok, total),
        "failure_families": dict(sorted(failures.items())),
        "latest_run_tags": dict(runs.most_common(5)),
        "domains": domain_rows,
    }


def key_file_report(path: Path) -> dict[str, Any]:
    keys = [line.strip() for line in path.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()]
    return {
        "file": path.name,
        "keys": len(keys),
        "unique": len(set(keys)),
        "duplicates": len(keys) - len(set(keys)),
    }


def farm_session_report(path: Path) -> dict[str, Any]:
    rows = read_jsonl(path)
    farmed = [int(row.get("farmed") or 0) for row in rows]
    return {
        "file": path.name,
        "sessions_recorded": len(rows),
        "registered_ok": sum(bool(row.get("ok")) for row in rows),
        "keys_farmed": sum(farmed),
        "zero_key_sessions": sum(value == 0 for value in farmed),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parent / "out")
    parser.add_argument("--compact", action="store_true", help="omit per-domain detail")
    args = parser.parse_args()
    out = args.out
    account_files = sorted(out.glob("accounts*.jsonl"))
    key_files = sorted(
        path
        for path in out.glob("keys*.txt")
        if not (path.name.startswith("keys_api_v2_") and path.name != "keys_api_v2.txt")
    )
    report: dict[str, Any] = {
        "out": str(out),
        "accounts": [account_file_report(path) for path in account_files],
        "key_files": [key_file_report(path) for path in key_files],
    }
    sessions = out / "farm_sessions.jsonl"
    if sessions.exists():
        report["farm_sessions"] = farm_session_report(sessions)
    if args.compact:
        for item in report["accounts"]:
            item.pop("domains", None)
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
