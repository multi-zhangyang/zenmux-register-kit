from __future__ import annotations

import asyncio
import json
import queue
import tempfile
import unittest
from pathlib import Path
import json
from unittest import mock

import batch_api as ba
import farm_keys
import session_inventory


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.original_pool = ba.TS_POOL
        self.original_pool_proc = ba.TS_POOL_PROC
        self.original_remote_pool = ba.TS_POOL_REMOTE_ACTIVE
        self.original_paths = (ba.ACCOUNTS, ba.KEYS, ba.KEYS_RUN, ba.OUTPUT_LOCK)
        self.original_farm_paths = (farm_keys.KEYS, farm_keys.KEYS_RUN, farm_keys.MULTI, farm_keys.SESSIONS)

    def tearDown(self):
        ba.TS_POOL = self.original_pool
        ba.TS_POOL_PROC = self.original_pool_proc
        ba.TS_POOL_REMOTE_ACTIVE = self.original_remote_pool
        ba.ACCOUNTS, ba.KEYS, ba.KEYS_RUN, ba.OUTPUT_LOCK = self.original_paths
        farm_keys.KEYS, farm_keys.KEYS_RUN, farm_keys.MULTI, farm_keys.SESSIONS = self.original_farm_paths

    def test_take_ts_token_drops_stale_then_returns_fresh(self):
        q: queue.Queue[dict[str, object]] = queue.Queue()
        q.put({"token": "s" * 48, "ts": 1})
        q.put({"token": "f" * 48, "ts": __import__("time").time()})
        ba.TS_POOL = q
        token = asyncio.run(ba.take_ts_token(timeout_s=1, allow_local_mint=False, pool_grace_s=0))
        self.assertEqual(token, "f" * 48)

    def test_take_ts_token_pool_only_fails_without_waiting_extra(self):
        ba.TS_POOL = queue.Queue()
        with self.assertRaisesRegex(RuntimeError, "no turnstile token"):
            asyncio.run(ba.take_ts_token(timeout_s=0, allow_local_mint=False, pool_grace_s=0))

    def test_take_ts_token_never_direct_mints_while_pool_is_alive(self):
        ba.TS_POOL = queue.Queue()
        direct_mint = mock.AsyncMock(return_value="x" * 48)
        with (
            mock.patch.object(ba, "token_pool_alive", return_value=True),
            mock.patch.object(ba, "mint_turnstile", new=direct_mint),
        ):
            with self.assertRaisesRegex(RuntimeError, "no turnstile token"):
                asyncio.run(
                    ba.take_ts_token(
                        timeout_s=0, allow_local_mint=True, pool_grace_s=0
                    )
                )
        direct_mint.assert_not_awaited()

    def test_take_ts_token_prefers_persistent_remote_broker(self):
        ba.TS_POOL = None
        ba.TS_POOL_REMOTE_ACTIVE = True
        item = {"token": "r" * 48, "ts": __import__("time").time()}
        with mock.patch.object(ba, "_take_remote_token", return_value=item) as take:
            token = asyncio.run(
                ba.take_ts_token(timeout_s=1, allow_local_mint=False, pool_grace_s=0)
            )
        self.assertEqual(token, "r" * 48)
        take.assert_called_once()

    def test_token_pool_configured_accepts_remote_or_local(self):
        ba.TS_POOL = None
        ba.TS_POOL_REMOTE_ACTIVE = True
        self.assertTrue(ba.token_pool_configured())
        ba.TS_POOL_REMOTE_ACTIVE = False
        self.assertFalse(ba.token_pool_configured())
        ba.TS_POOL = queue.Queue()
        self.assertTrue(ba.token_pool_configured())

    def test_fresh_token_item_rejects_expired_and_malformed_items(self):
        now = 100.0
        self.assertIsNone(ba.fresh_token_item({"token": "x" * 48, "ts": 70}, max_age=20, now=now))
        self.assertIsNone(ba.fresh_token_item({"token": "short", "ts": 99}, now=now))
        self.assertEqual(
            ba.fresh_token_item({"token": "x" * 48, "ts": 95}, max_age=20, now=now),
            ("x" * 48, 5.0),
        )

    def test_default_rc_route_is_country_and_rotate_mode_is_available(self):
        original = ba.RC_PROXY_STRATEGY
        original_rr = ba._rc_proxy_rr
        try:
            ba._rc_proxy_rr = 0
            ba.RC_PROXY_STRATEGY = "country-first"
            label, _ = ba.pick_rc_proxy(attempt=0)
            self.assertNotEqual(label, "ROTATE")
            ba.RC_PROXY_STRATEGY = "rotate-only"
            label, _ = ba.pick_rc_proxy(attempt=0)
            self.assertEqual(label, "ROTATE")
        finally:
            ba.RC_PROXY_STRATEGY = original
            ba._rc_proxy_rr = original_rr

    def test_rc_round_robin_stays_inside_explicit_country_set(self):
        original_strategy = ba.RC_PROXY_STRATEGY
        original_rr = ba._rc_proxy_rr
        original_pool = ba.PROXY_POOL
        original_order = ba.RC_COUNTRY_ORDER
        original_blocks = dict(ba._RC_BLOCKED)
        try:
            ba.RC_PROXY_STRATEGY = "country-first"
            ba._rc_proxy_rr = 0
            ba._RC_BLOCKED.clear()
            ba.RC_COUNTRY_ORDER = ["JP", "CA"]
            ba.PROXY_POOL = [
                ("ROTATE", ba.ROTATE_PROXY),
                ("JP", "http://ipp:test@127.0.0.1:31000"),
                ("CA", "http://ipp:test@127.0.0.1:31012"),
                ("AU", "http://ipp:test@127.0.0.1:31009"),
            ]
            labels = [ba.pick_rc_proxy()[0] for _ in range(6)]
            self.assertEqual(labels, ["JP", "CA", "JP", "CA", "JP", "CA"])
        finally:
            ba.RC_PROXY_STRATEGY = original_strategy
            ba._rc_proxy_rr = original_rr
            ba.PROXY_POOL = original_pool
            ba.RC_COUNTRY_ORDER = original_order
            ba._RC_BLOCKED.clear()
            ba._RC_BLOCKED.update(original_blocks)

    def test_vpg_retries_do_not_skip_a_node_and_first_mode_falls_back(self):
        original_strategy = ba.RC_PROXY_STRATEGY
        original_rr = ba._rc_proxy_rr
        original_health = ba.healthy_vpg_labels
        original_blocks = dict(ba._RC_BLOCKED)
        try:
            ba.healthy_vpg_labels = lambda max_age=90.0: None
            ba._RC_BLOCKED.clear()
            ba._rc_proxy_rr = 0
            ba.RC_PROXY_STRATEGY = "vpg-only"
            first = ba.pick_rc_proxy(attempt=0)
            second = ba.pick_rc_proxy(attempt=1, exclude={first[1]})
            self.assertEqual((first[0], second[0]), ("VPG_N0", "VPG_N1"))

            ba._rc_proxy_rr = 0
            ba.RC_PROXY_STRATEGY = "vpg-first"
            self.assertTrue(ba.pick_rc_proxy(attempt=0)[0].startswith("VPG_"))
            self.assertFalse(ba.pick_rc_proxy(attempt=ba.VPG_RC_ATTEMPTS)[0].startswith("VPG_"))
        finally:
            ba.RC_PROXY_STRATEGY = original_strategy
            ba._rc_proxy_rr = original_rr
            ba.healthy_vpg_labels = original_health
            ba._RC_BLOCKED.clear()
            ba._RC_BLOCKED.update(original_blocks)

    def test_rc_circuit_breaker_persists_across_runs(self):
        original_path = ba.RC_BLOCK_FILE
        original_blocks = dict(ba._RC_BLOCKED)
        try:
            with tempfile.TemporaryDirectory() as td:
                ba.RC_BLOCK_FILE = Path(td) / "blocks.json"
                ba._RC_BLOCKED.clear()
                url = ba.VPG_RESIDENTIAL_POOL[0][1]
                ba.mark_rc_blocked(url, "unit_test", ttl=30)
                saved = json.loads(ba.RC_BLOCK_FILE.read_text())
                self.assertIn(ba._rc_block_key(url), saved["blocked"])
                self.assertTrue(ba.is_rc_blocked(url))
        finally:
            ba.RC_BLOCK_FILE = original_path
            ba._RC_BLOCKED.clear()
            ba._RC_BLOCKED.update(original_blocks)

    def test_login_transport_keeps_rotate_primary_and_vpg_fallback(self):
        original_strategy = ba.LOGIN_PROXY_STRATEGY
        original_ranked = ba.ranked_healthy_vpg
        try:
            ba.ranked_healthy_vpg = lambda max_age=90.0: [("VPG_N2", "http://vpg.test:41085")]
            ba.LOGIN_PROXY_STRATEGY = "rotate-first"
            routes = ba.login_proxy_candidates()
            self.assertEqual(routes[0], ("ROTATE", ba.ROTATE_PROXY))
            self.assertEqual(routes[1][0], "VPG_N2")
            ba.LOGIN_PROXY_STRATEGY = "vpg-first"
            self.assertEqual(ba.login_proxy_candidates()[0][0], "VPG_N2")
        finally:
            ba.LOGIN_PROXY_STRATEGY = original_strategy
            ba.ranked_healthy_vpg = original_ranked

    def test_rate_limit_classifier(self):
        self.assertTrue(ba.is_send_rate_limited('send failed: 423 {"message":"Too many requests"}'))
        self.assertFalse(ba.is_send_rate_limited("send failed: 500 validation failed"))

    def test_farm_stops_after_create_failure_budget(self):
        q: queue.Queue[dict[str, object]] = queue.Queue()
        q.put({"token": "f" * 48, "ts": __import__("time").time()})
        ba.TS_POOL = q
        ba.TS_POOL_PROC = None
        stats: dict = {}
        user = json.dumps({"data": {"needVerify": False, "inWhiteList": True}})
        with (
            mock.patch.dict("os.environ", {"FARM_MAX_CONSECUTIVE_FAILURES": "1"}),
            mock.patch.object(ba, "api_create_key", side_effect=RuntimeError("create failed: 500")),
            mock.patch.object(ba, "http", return_value=(200, user, {})),
        ):
            keys = asyncio.run(
                farm_keys.farm_from_cookies({}, 5, email="test@example.com", stats=stats)
            )
        self.assertEqual(keys, [])
        self.assertEqual(stats["stop_reason"], "create_failure_budget")
        self.assertEqual(stats["attempts"], 1)

    def test_farm_does_not_launch_direct_browser_while_pool_is_alive(self):
        ba.TS_POOL = queue.Queue()
        stats: dict = {}
        direct_mint = mock.AsyncMock()
        with (
            mock.patch.object(
                ba, "take_ts_token", new=mock.AsyncMock(side_effect=RuntimeError("pool timeout"))
            ),
            mock.patch.object(ba, "token_pool_alive", return_value=True),
            mock.patch.object(ba, "mint_turnstile", new=direct_mint),
        ):
            keys = asyncio.run(farm_keys.farm_from_cookies({}, 1, stats=stats))
        self.assertEqual(keys, [])
        self.assertEqual(stats["stop_reason"], "token_pool_timeout")
        direct_mint.assert_not_awaited()

    def test_session_inventory_stops_after_first_sufficient_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = []
            for index in range(12):
                path = root / f"cookies_api_{index}.json"
                path.write_text("{}")
                paths.append(path)
            calls: list[str] = []

            def inspect(path: Path):
                calls.append(path.name)
                return path, {
                    "live": True,
                    "status": 200,
                    "cookies": {"sessionId": "test"},
                    "email": f"{path.stem}@example.com",
                    "user_id": path.stem,
                    "account_id": path.stem,
                    "need_verify": False,
                    "in_whitelist": True,
                }

            with (
                mock.patch.object(session_inventory, "cookie_candidates", return_value=paths),
                mock.patch.object(session_inventory, "_inspect_one", side_effect=inspect),
            ):
                sessions, records = asyncio.run(
                    session_inventory.discover_live_sessions(
                        root, limit=12, workers=4, max_sessions=1
                    )
                )
            self.assertEqual(len(sessions), 1)
            self.assertEqual(len(records), 4)
            self.assertEqual(len(calls), 4)

    def test_session_health_prioritizes_success_and_disables_expired(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = root / "farm_cookies_good.json"
            bad = root / "farm_cookies_bad.json"
            unknown = root / "cookies_api_unknown.json"
            for path in (good, bad, unknown):
                path.write_text("{}")
            session_inventory.record_session_outcome(
                root, good, 5, {"stop_reason": "target_reached"}
            )
            session_inventory.record_session_outcome(
                root, bad, 0, {"stop_reason": "session_not_whitelisted"}
            )
            candidates = session_inventory.cookie_candidates(root)
            self.assertEqual(candidates[0].name, good.name)
            self.assertNotIn(bad, candidates)
            health = session_inventory.load_session_health(root)
            self.assertGreater(health[good.name]["score"], 0)
            self.assertTrue(health[bad.name]["disabled"])

    def test_append_account_uses_all_output_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ba.ACCOUNTS = root / "accounts.jsonl"
            ba.KEYS = root / "keys.txt"
            ba.KEYS_RUN = root / "keys_run.txt"
            ba.OUTPUT_LOCK = root / ".output.lock"
            ba.append_account({"idx": 1, "ok": True, "key": "sk-ai-test"})
            self.assertEqual(json.loads(ba.ACCOUNTS.read_text())["idx"], 1)
            self.assertEqual(ba.KEYS.read_text(), "sk-ai-test\n")
            self.assertEqual(ba.KEYS_RUN.read_text(), "sk-ai-test\n")

    def test_farm_metadata_is_saved_without_a_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ba.OUTPUT_LOCK = root / ".output.lock"
            farm_keys.KEYS = root / "keys.txt"
            farm_keys.KEYS_RUN = root / "keys_run.txt"
            farm_keys.MULTI = root / "multi.txt"
            farm_keys.SESSIONS = root / "farm_sessions.jsonl"
            farm_keys.save_keys([], meta={"run_tag": "test", "ok": True, "farmed": 0})
            self.assertEqual(json.loads(farm_keys.SESSIONS.read_text())["run_tag"], "test")
            self.assertFalse(farm_keys.KEYS.exists())


if __name__ == "__main__":
    unittest.main()
