"""Tests for Tiered Pacing, EWMA burn-rate wall prediction, peak pricing, and sticky sessions."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from quota_router.config import load_config_from_dict
from quota_router.models import QuotaSnapshot, WindowQuota
from quota_router.pacing import PacingRouter
from quota_router.store import StateStore


def _make_config() -> dict:
    return {
        "server": {"timezone": "Asia/Shanghai"},
        "pacing": {
            "ewma_alpha": 0.5,
            "wall_horizon_minutes": 30.0,
            "default_5h_cutoff_pct": 80.0,
            "default_weekly_cutoff_pct": 85.0,
            "default_monthly_cutoff_pct": 90.0,
            "session_ttl_seconds": 3600,
        },
        "pools": {
            "pool_a": {
                "display_name": "Pool A",
                "probe": "manual",
                "protocols": ["chat_completions"],
                "base_url": "http://localhost:19991/v1",
                "models": {"ds-flash": "ds-flash-a"},
                "peak_pricing": {
                    "days": [1, 2, 3, 4, 5],
                    "windows": ["09:00-12:00"],
                    "multiplier": 2.0,
                    "models": ["ds-flash"],
                },
            },
            "pool_b": {
                "display_name": "Pool B",
                "probe": "manual",
                "protocols": ["chat_completions"],
                "base_url": "http://localhost:19992/v1",
                "models": {"ds-flash": "ds-flash-b"},
            },
            "closed_pool": {
                "display_name": "Closed Pool",
                "probe": "manual",
                "protocols": [],
                "control_plane_only": True,
                "models": {"gemini-task": "gemini-task"},
            },
        },
        "tiers": {
            "long": {
                "sticky": True,
                "candidates": [
                    {"pool": "pool_a", "model": "ds-flash", "priority": 10},
                    {"pool": "pool_b", "model": "ds-flash", "priority": 10},
                ],
            },
            "fast": {
                "sticky": False,
                "candidates": [
                    {"pool": "pool_a", "model": "ds-flash", "priority": 10},
                    {"pool": "pool_b", "model": "ds-flash", "priority": 10},
                ],
            },
            "heavy": {
                "sticky": True,
                "candidates": [
                    {"pool": "closed_pool", "model": "gemini-task", "priority": 12},
                    {"pool": "pool_b", "model": "ds-flash", "priority": 10},
                ],
            },
        },
    }


class TestPacingRouter(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config_from_dict(_make_config())
        self.store = StateStore(":memory:")
        self.router = PacingRouter(self.cfg, self.store)

    def tearDown(self) -> None:
        self.store.close()

    def test_pace_gap_prefers_underutilized_pool(self) -> None:
        now = datetime(2026, 11, 30, 12, 30, tzinfo=timezone.utc)
        resets_mo = (now + timedelta(days=5)).isoformat()
        self.store.save_snapshot(
            QuotaSnapshot(
                pool_id="pool_a",
                ok=True,
                source="api",
                windows={"monthly": WindowQuota("monthly", used_percent=75.0, resets_at=resets_mo, window_seconds=30 * 86400)},
            )
        )
        self.store.save_snapshot(
            QuotaSnapshot(
                pool_id="pool_b",
                ok=True,
                source="api",
                windows={"monthly": WindowQuota("monthly", used_percent=20.0, resets_at=resets_mo, window_seconds=30 * 86400)},
            )
        )
        dec = self.router.route("auto:fast", protocol="chat_completions", now_utc=now)
        self.assertIsNotNone(dec.selected)
        self.assertEqual(dec.selected.pool_id, "pool_b")

    def test_peak_pricing_penalizes_peak_pool(self) -> None:
        now = datetime(2026, 11, 30, 2, 0, tzinfo=timezone.utc)
        for pid in ("pool_a", "pool_b"):
            self.store.save_snapshot(
                QuotaSnapshot(
                    pool_id=pid,
                    ok=True,
                    source="api",
                    windows={"five_hour": WindowQuota("five_hour", used_percent=20.0)},
                )
            )
        dec = self.router.route("auto:fast", protocol="chat_completions", now_utc=now)
        self.assertEqual(dec.selected.pool_id, "pool_b")

    def test_ewma_burn_rate_penalizes_pool_approaching_wall(self) -> None:
        now = datetime(2026, 11, 30, 12, 30, tzinfo=timezone.utc)
        t0 = now.timestamp() - 600
        self.store.save_snapshot(
            QuotaSnapshot("pool_a", True, "api", windows={"five_hour": WindowQuota("five_hour", 40.0)}),
            ewma_alpha=1.0,
            now_ts=t0,
        )
        self.store.save_snapshot(
            QuotaSnapshot("pool_a", True, "api", windows={"five_hour": WindowQuota("five_hour", 70.0)}),
            ewma_alpha=1.0,
            now_ts=now.timestamp(),
        )
        self.store.save_snapshot(
            QuotaSnapshot("pool_b", True, "api", windows={"five_hour": WindowQuota("five_hour", 50.0)}),
            ewma_alpha=1.0,
            now_ts=now.timestamp(),
        )
        dec = self.router.route("auto:fast", protocol="chat_completions", now_utc=now)
        self.assertEqual(dec.selected.pool_id, "pool_b")

    def test_sticky_tier_preserves_session_pin(self) -> None:
        now = datetime(2026, 11, 30, 12, 30, tzinfo=timezone.utc)
        self.store.save_snapshot(QuotaSnapshot("pool_a", True, "api", windows={"five_hour": WindowQuota("five_hour", 10.0)}))
        self.store.save_snapshot(QuotaSnapshot("pool_b", True, "api", windows={"five_hour": WindowQuota("five_hour", 40.0)}))

        first = self.router.route("auto:long", session_id="sess-1", now_utc=now)
        self.assertEqual(first.selected.pool_id, "pool_a")

        self.store.save_snapshot(QuotaSnapshot("pool_a", True, "api", windows={"five_hour": WindowQuota("five_hour", 45.0)}))
        self.store.save_snapshot(QuotaSnapshot("pool_b", True, "api", windows={"five_hour": WindowQuota("five_hour", 10.0)}))
        second = self.router.route("auto:long", session_id="sess-1", now_utc=now)
        self.assertEqual(second.selected.pool_id, "pool_a")
        self.assertTrue(second.selected.sticky_hit)

    def test_control_plane_only_pool_excluded_from_proxy_included_in_mcp(self) -> None:
        now = datetime(2026, 11, 30, 12, 30, tzinfo=timezone.utc)
        dec_proxy = self.router.route("auto:heavy", include_control_plane=False, now_utc=now)
        self.assertEqual(dec_proxy.selected.pool_id, "pool_b")

        dec_cp = self.router.route("auto:heavy", include_control_plane=True, now_utc=now)
        self.assertEqual(dec_cp.selected.pool_id, "closed_pool")


if __name__ == "__main__":
    unittest.main()
