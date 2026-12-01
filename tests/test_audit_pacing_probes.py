"""Audit test suite 2: Pacing math, overnight peak, expired windows, stale EWMA guard & probes."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from quota_router.config import PeakPricingConfig, PoolConfig, load_config_from_dict
from quota_router.models import QuotaSnapshot, WindowQuota
from quota_router.pacing import PacingRouter, compute_peak_multiplier, derive_session_id, estimate_context_tokens
from quota_router.probes.commandcode import CommandCodeProbe
from quota_router.store import StateStore


class TestAuditPacingAndProbes(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config_from_dict(
            {
                "server": {"timezone": "Asia/Shanghai"},
                "pools": {
                    "pa": {
                        "display_name": "Pool A",
                        "probe": "manual",
                        "protocols": ["chat_completions"],
                        "base_url": "http://localhost:19201/v1",
                        "models": {"ds": "pa/ds"},
                    },
                    "pb": {
                        "display_name": "Pool B",
                        "probe": "manual",
                        "protocols": ["chat_completions"],
                        "base_url": "http://localhost:19202/v1",
                        "models": {"ds": "pb/ds"},
                    },
                },
                "tiers": {
                    "long": {
                        "sticky": True,
                        "candidates": [
                            {"pool": "pa", "model": "ds", "priority": 10},
                            {"pool": "pb", "model": "ds", "priority": 10},
                        ],
                    },
                    "fast": {
                        "sticky": False,
                        "candidates": [
                            {"pool": "pa", "model": "ds", "priority": 10},
                            {"pool": "pb", "model": "ds", "priority": 10},
                        ],
                    },
                },
            }
        )
        self.store = StateStore(":memory:")
        self.router = PacingRouter(self.cfg, self.store)

    def tearDown(self) -> None:
        self.store.close()

    def test_overnight_peak_pricing_window_and_weekday_rollover(self) -> None:
        peak = PeakPricingConfig(days=[5], windows=["22:00-02:00"], multiplier=2.0, models=["ds"])
        tz = ZoneInfo("Asia/Shanghai")
        # Friday 23:00 -> active
        self.assertEqual(compute_peak_multiplier(peak, "ds", datetime(2026, 12, 4, 23, 0, tzinfo=tz)), 2.0)
        # Saturday 01:00 (post-midnight half of Friday's window) -> active
        self.assertEqual(compute_peak_multiplier(peak, "ds", datetime(2026, 12, 5, 1, 0, tzinfo=tz)), 2.0)
        # Friday 01:00 (belongs to Thursday) -> inactive
        self.assertEqual(compute_peak_multiplier(peak, "ds", datetime(2026, 12, 4, 1, 0, tzinfo=tz)), 1.0)

    def test_unknown_explicit_tier_fails_closed(self) -> None:
        dec1 = self.router.route("auto:nonexistent", protocol="chat_completions")
        self.assertIsNone(dec1.selected)
        dec2 = self.router.route("ds", protocol="chat_completions", explicit_tier="nonexistent")
        self.assertIsNone(dec2.selected)

    def test_expired_window_does_not_block_reset_pool(self) -> None:
        now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        past_reset = (now - timedelta(minutes=10)).isoformat()
        self.store.save_snapshot(
            QuotaSnapshot("pa", True, "api", windows={"five_hour": WindowQuota("five_hour", 99.0, resets_at=past_reset)})
        )
        dec = self.router.route("auto:fast", now_utc=now)
        eligible_ids = [c.pool_id for c in dec.ranked_candidates if c.eligible]
        self.assertIn("pa", eligible_ids)

    def test_stale_fallback_snapshot_and_subsecond_dt_do_not_pollute_ewma(self) -> None:
        t0 = 1_700_000_000.0
        reset_iso = datetime.fromtimestamp(t0 + 18000, tz=timezone.utc).isoformat()
        self.store.save_snapshot(
            QuotaSnapshot("pa", True, "api", windows={"five_hour": WindowQuota("five_hour", 20.0, resets_at=reset_iso)}),
            ewma_alpha=0.5,
            now_ts=t0,
        )
        # 10 min later: 30% -> inst rate = 60%/h -> first-sample direct seeding = 60%/h
        self.store.save_snapshot(
            QuotaSnapshot("pa", True, "api", windows={"five_hour": WindowQuota("five_hour", 30.0, resets_at=reset_iso)}),
            ewma_alpha=0.5,
            now_ts=t0 + 600,
        )
        rate1 = self.store.get_burn_rate("pa", "five_hour")
        self.assertAlmostEqual(rate1, 60.0, places=2)

        # Sub-second jitter (0.5s later, < 30s unified threshold) must be ignored
        self.store.save_snapshot(
            QuotaSnapshot("pa", True, "api", windows={"five_hour": WindowQuota("five_hour", 31.0, resets_at=reset_iso)}),
            ewma_alpha=0.5,
            now_ts=t0 + 600.5,
        )
        self.assertAlmostEqual(self.store.get_burn_rate("pa", "five_hour"), rate1, places=2)

        # Stale fallback 1 hour later must NOT decay burn rate to 0
        self.store.save_snapshot(
            QuotaSnapshot("pa", True, "fallback", windows={"five_hour": WindowQuota("five_hour", 30.0, resets_at=reset_iso, stale=True)}),
            ewma_alpha=0.5,
            now_ts=t0 + 4200,
        )
        self.assertAlmostEqual(self.store.get_burn_rate("pa", "five_hour"), rate1, places=2)

    def test_derive_session_id_stable_between_turn1_and_turn2(self) -> None:
        body_t1 = {"system": "You are helpful.", "messages": [{"role": "user", "content": "Hello"}]}
        body_t2 = {
            "system": "You are helpful.",
            "messages": [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": "Hi there!"},
                {"role": "user", "content": "Follow-up"},
            ],
        }
        self.assertEqual(derive_session_id({}, body_t1), derive_session_id({}, body_t2))
        self.assertEqual(derive_session_id({"X-Quota-Session": "s-42"}, body_t1), "s-42")
        self.assertGreater(estimate_context_tokens({"input": "a" * 3500}), 900)

    def test_commandcode_probe_zero_credits_marks_exceeded_and_clamps(self) -> None:
        pool = PoolConfig(
            pool_id="billing_pool",
            display_name="Billing Pool",
            probe="commandcode",
            base_url="https://example.invalid/v1",
            options={"monthly_cap": 70.0},
        )
        payload = json.dumps(
            {
                "credits": {"monthlyCredits": 0.0, "purchasedCredits": 5.0},
                "windowLimits": {"fiveHour": {"used": 1.0, "cap": 14.0}, "weekly": {"used": 2.0, "cap": 35.0}},
            }
        ).encode()
        fake_cm = MagicMock()
        fake_cm.__enter__.return_value.read.return_value = payload
        with patch("quota_router.probes.commandcode.resolve_credential", return_value=("tok", "env")), patch(
            "quota_router.probes.commandcode.urllib.request.urlopen", return_value=fake_cm
        ):
            snap = CommandCodeProbe().fetch(pool, self.store)
        self.assertTrue(snap.ok)
        self.assertTrue(snap.windows["monthly"].exceeded)
        self.assertEqual(snap.windows["monthly"].used_percent, 100.0)


if __name__ == "__main__":
    unittest.main()
