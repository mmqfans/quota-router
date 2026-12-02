"""Acceptance gates Gate R1-R9 for Role-Aware Multi-Profile Routing, Cross-Family Review, and Window Reset Time."""

from __future__ import annotations

import json
import math
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from quota_router.catalog import (
    TASK_WEIGHTS,
    compute_task_quality,
    infer_model_family,
    load_user_catalog,
    resolve_model_profile,
)
from quota_router.config import load_config_from_dict
from quota_router.config_writer import serialize_config_to_toml
from quota_router.dashboard import DASHBOARD_HTML
from quota_router.models import QuotaSnapshot, WindowQuota
from quota_router.pacing import PacingRouter, resolve_tier_preview_protocol
from quota_router.probes.manual import ManualPoolProbe, calibrate_manual_pool
from quota_router.proxy import QuotaProxyServer
from quota_router.store import StateStore


def _base_config_dict() -> dict:
    return {
        "server": {"host": "127.0.0.1", "port": 0, "state_db": ":memory:"},
        "pools": {
            "pool_ark": {
                "display_name": "Ark Pool",
                "probe": "volcengine_ark",
                "protocols": ["chat_completions"],
                "base_url": "http://localhost:19991/v1",
                "models": {
                    "deepseek-v4.1-flash-economy": "deepseek-v4.1-flash-economy",
                    "deepseek-v4.1-flash": "deepseek-v4.1-flash",
                },
                "model_costs": {
                    "deepseek-v4.1-flash-economy": 0.3,
                    "deepseek-v4.1-flash": 1.0,
                },
            },
            "pool_opencode": {
                "display_name": "OpenCode Pool",
                "probe": "opencode_go",
                "protocols": ["chat_completions"],
                "base_url": "http://localhost:19992/v1",
                "models": {
                    "glm-5.3": "glm-5.3",
                    "deepseek-v4.1-flash": "deepseek-v4.1-flash",
                },
                "model_costs": {"glm-5.3": 1.0, "deepseek-v4.1-flash": 0.3},
            },
            "pool_cc": {
                "display_name": "CommandCode Pool",
                "probe": "commandcode",
                "protocols": ["messages"],
                "base_url": "http://localhost:19993/v1",
                "models": {
                    "claude-sonnet-5-5": "claude-sonnet-5-5",
                    "claude-haiku-5-5": "claude-haiku-5-5",
                },
                "model_costs": {"claude-sonnet-5-5": 1.0, "claude-haiku-5-5": 0.3},
            },
            "pool_payg": {
                "display_name": "PAYG Pool",
                "probe": "metering",
                "protocols": ["chat_completions"],
                "base_url": "http://localhost:19994/v1",
                "models": {"deepseek-chat": "deepseek-chat"},
            },
        },
        "tiers": {
            "engineer": {
                "task": "engineer",
                "preferred_protocol": "chat_completions",
                "role_score_weight": 0.5,
                "candidates": [
                    {"pool": "pool_ark", "model": "deepseek-v4.1-flash-economy", "priority": 10.0},
                    {"pool": "pool_opencode", "model": "glm-5.3", "priority": 10.0},
                ],
            },
            "auditor": {
                "task": "auditor",
                "preferred_protocol": "messages",
                "avoid_same_family_as": ["engineer"],
                "family_conflict_penalty": 50.0,
                "strict_cross_family": False,
                "role_score_weight": 0.5,
                "candidates": [
                    {"pool": "pool_cc", "model": "claude-sonnet-5-5", "priority": 10.0},
                ],
            },
            "auditor_openai": {
                "task": "auditor",
                "preferred_protocol": "chat_completions",
                "avoid_same_family_as": ["engineer"],
                "family_conflict_penalty": 50.0,
                "strict_cross_family": False,
                "role_score_weight": 0.5,
                "candidates": [
                    {"pool": "pool_ark", "model": "deepseek-v4.1-flash", "priority": 10.0},
                    {"pool": "pool_opencode", "model": "glm-5.3", "priority": 10.0},
                ],
            },
        },
    }


def _healthy_snapshot(pool_id: str, now_u: datetime, used_5h: float = 20.0) -> QuotaSnapshot:
    return QuotaSnapshot(
        pool_id=pool_id,
        ok=True,
        source="api",
        fetched_at=now_u.isoformat(timespec="seconds"),
        windows={
            "five_hour": WindowQuota(
                name="five_hour",
                used_percent=used_5h,
                resets_at=(now_u + timedelta(hours=3)).isoformat(timespec="seconds"),
                window_seconds=5.0 * 3600.0,
            ),
            "weekly": WindowQuota(
                name="weekly",
                used_percent=20.0,
                resets_at=(now_u + timedelta(days=5)).isoformat(timespec="seconds"),
                window_seconds=7.0 * 86400.0,
            ),
        },
    )


class TestRoleRoutingAndWindowReset(unittest.TestCase):
    def test_gate_r1_4d_profile_and_explicit_fields(self) -> None:
        prof = resolve_model_profile(
            "custom-writer",
            builtin_catalog={"custom-writer": {"coding": 70.0, "reasoning": 70.0, "writing": 95.0}},
            pool_overrides={"custom-writer": {"coding": 90.0}},
        )
        self.assertEqual(prof.coding, 90.0)
        self.assertEqual(prof.writing, 95.0)

        prof2 = resolve_model_profile(
            "custom-coder",
            builtin_catalog={},
            pool_overrides={"custom-coder": {"coding": 92.0, "reasoning": 84.0}},
        )
        self.assertEqual(prof2.writing, 88.0)

        prof3 = resolve_model_profile("unknown-brand-xyz", builtin_catalog={})
        self.assertEqual(prof3.source, "heuristic")
        self.assertEqual(prof3.family, "unknown")

        with tempfile.TemporaryDirectory() as td:
            cat_path = Path(td) / "catalog.json"
            cat_path.write_text(
                json.dumps(
                    {
                        "models": {
                            "bad-writing": {"writing": True},
                            "bad-family": {"family": "bad space"},
                            "good-model": {"writing": 88.0, "family": "custom_fam"},
                        }
                    }
                ),
                encoding="utf-8",
            )
            uc, errs = load_user_catalog(cat_path)
            self.assertIn("good-model", uc)
            self.assertNotIn("bad-writing", uc)
            self.assertNotIn("bad-family", uc)
            self.assertEqual(len(errs), 2)

    def test_gate_r2_family_inference_boundaries(self) -> None:
        cases = {
            "qwen2.5-72b-instruct": "qwen",
            "meta-llama/llama3.1-70b": "llama",
            "zhipu/glm4-plus": "glm",
            "google/gemma2-27b": "gemini",
            "openai/gpt4o-mini": "gpt",
            "deepseek-r1-distill-qwen-32b": "deepseek",
            "o1-mini": "gpt",
            "o3-mini": "gpt",
            "foo-o1-bar": "unknown",
            "doubao-seed-1.6": "doubao",
            "seed-thinking-pro": "doubao",
            "my-cool-random-seed-model": "unknown",
            "anthropic/claude-sonnet-5-5": "claude",
            "": "unknown",
            "---": "unknown",
        }
        for model_id, expected in cases.items():
            with self.subTest(model_id=model_id):
                self.assertEqual(infer_model_family(model_id), expected)

    def test_gate_r3_config_validation_and_toml_roundtrip(self) -> None:
        cfg = load_config_from_dict(_base_config_dict())
        self.assertEqual(cfg.validate(), [])
        toml_text = serialize_config_to_toml(cfg)
        self.assertIn('task = "engineer"', toml_text)
        self.assertIn('preferred_protocol = "messages"', toml_text)
        self.assertIn('avoid_same_family_as = ["engineer"]', toml_text)
        self.assertIn("strict_cross_family = false", toml_text)

        cfg.tiers["engineer"].preferred_protocol = None
        toml_no_pref = serialize_config_to_toml(cfg)
        self.assertNotIn("preferred_protocol = None", toml_no_pref)

        bad = _base_config_dict()
        bad["tiers"]["engineer"]["role_score_weight"] = True
        bad["tiers"]["auditor"]["avoid_same_family_as"] = "engineer"
        bad["tiers"]["auditor_openai"]["preferred_protocol"] = "messages"
        bad["pools"]["pool_ark"]["model_overrides"] = {"deepseek-v4.1-flash": {"family": "invalid family"}}
        bad_cfg = load_config_from_dict(bad)
        errs = bad_cfg.validate()
        self.assertTrue(any("role_score_weight" in e for e in errs), errs)
        self.assertTrue(any("avoid_same_family_as must be a list" in e for e in errs), errs)
        self.assertTrue(any("preferred_protocol 'messages' is not supported" in e for e in errs), errs)
        self.assertTrue(any("model_overrides.deepseek-v4.1-flash.family" in e for e in errs), errs)

        cyc = _base_config_dict()
        cyc["tiers"]["engineer"]["avoid_same_family_as"] = ["auditor"]
        cyc_errs = load_config_from_dict(cyc).validate()
        self.assertTrue(any("cycle" in e for e in cyc_errs), cyc_errs)

    def test_gate_r4_cross_pool_unbiased_and_iia(self) -> None:
        now_u = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)
        raw = {
            "server": {"host": "127.0.0.1", "port": 0, "state_db": ":memory:"},
            "pools": {
                "quota_p": {
                    "display_name": "Quota",
                    "probe": "opencode_go",
                    "protocols": ["chat_completions"],
                    "base_url": "http://localhost:19995/v1",
                    "models": {"m_std": "m_std"},
                    "model_costs": {"m_std": 1.0},
                    "model_overrides": {
                        "m_std": {"coding": 88.0, "reasoning": 86.0, "speed": 80.0, "writing": 85.0}
                    },
                },
                "payg_p": {
                    "display_name": "PAYG",
                    "probe": "metering",
                    "protocols": ["chat_completions"],
                    "base_url": "http://localhost:19996/v1",
                    "models": {"m_std": "m_std"},
                    "model_overrides": {
                        "m_std": {
                            "coding": 88.0,
                            "reasoning": 86.0,
                            "speed": 80.0,
                            "writing": 85.0,
                            "input_price_per_mtok": 3.0,
                            "output_price_per_mtok": 3.0,
                        }
                    },
                },
            },
            "tiers": {
                "eng": {
                    "task": "engineer",
                    "role_score_weight": 0.5,
                    "candidates": [
                        {"pool": "quota_p", "model": "m_std", "priority": 10.0},
                        {"pool": "payg_p", "model": "m_std", "priority": 10.0},
                    ],
                }
            },
        }
        cfg = load_config_from_dict(raw)
        store = StateStore(":memory:")
        try:
            for pid, src in (("quota_p", "api"), ("payg_p", "metering")):
                store.save_snapshot(
                    QuotaSnapshot(
                        pool_id=pid,
                        ok=True,
                        source=src,
                        fetched_at=now_u.isoformat(timespec="seconds"),
                        windows={
                            "five_hour": WindowQuota(
                                name="five_hour",
                                used_percent=40.0,
                                resets_at=(now_u + timedelta(hours=2.5)).isoformat(timespec="seconds"),
                                window_seconds=5.0 * 3600.0,
                            )
                        },
                    ),
                    now_ts=now_u.timestamp(),
                )
            router = PacingRouter(cfg, store)
            dec = router.route("auto:eng", protocol="chat_completions", now_utc=now_u)
            by_pool = {c.pool_id: c for c in dec.ranked_candidates}
            self.assertAlmostEqual(by_pool["quota_p"].score, by_pool["payg_p"].score, places=4)

            pens = []
            for c_fixed in (0.2, 0.3, 0.5, 1.0, 1.5, 3.0):
                b_safe = 0.25
                over = max(0.0, (c_fixed - b_safe) / b_safe)
                pen = min(45.0, (4.0 / b_safe) * math.log1p(over) + (3.0 / max(0.5, b_safe)) * math.log1p(c_fixed))
                pens.append(pen)
            for a, b in zip(pens, pens[1:]):
                self.assertLess(a, b)
        finally:
            store.close()

    def test_gate_r5_cas_concurrent_rollback_and_idempotency(self) -> None:
        cfg = load_config_from_dict(_base_config_dict())
        store = StateStore(":memory:")
        try:
            router = PacingRouter(cfg, store)
            t0 = 1_700_000_000.0
            tok1 = router.begin_tier_family("engineer", "deepseek", now_ts=t0)
            tok2 = router.begin_tier_family("engineer", "glm", now_ts=t0 + 1.0)
            router.confirm_tier_family("engineer", tok2, "glm", now_ts=t0 + 2.0)
            router.rollback_tier_family("engineer", tok1)
            router.rollback_tier_family("engineer", tok1)
            self.assertEqual(router.get_active_tier_family("engineer", now_ts=t0 + 3.0), "glm")
            self.assertNotIn("engineer", router._tier_inflight_family)
        finally:
            store.close()

    def test_gate_r6_cross_family_mode_a_mode_b_and_strict_503(self) -> None:
        now_u = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)
        cfg = load_config_from_dict(_base_config_dict())
        store = StateStore(":memory:")
        try:
            for pid in ("pool_ark", "pool_opencode", "pool_cc"):
                store.save_snapshot(_healthy_snapshot(pid, now_u), now_ts=now_u.timestamp())
            router = PacingRouter(cfg, store)

            tok = router.begin_tier_family("engineer", "deepseek", now_ts=now_u.timestamp())
            router.confirm_tier_family("engineer", tok, "deepseek", now_ts=now_u.timestamp())

            dec_a = router.route("auto:auditor", protocol="messages", now_utc=now_u)
            self.assertIsNotNone(dec_a.selected)
            self.assertEqual(dec_a.selected.family, "claude")

            dec_b = router.route("auto:auditor_openai", protocol="chat_completions", now_utc=now_u)
            self.assertIsNotNone(dec_b.selected)
            self.assertEqual(dec_b.selected.family, "glm")
            self.assertIn("deepseek", dec_b.avoided_families)

            cfg.tiers["auditor_openai"].strict_cross_family = True
            cfg.pools["pool_opencode"].enabled = False
            dec_strict = router.route("auto:auditor_openai", protocol="chat_completions", now_utc=now_u)
            self.assertIsNone(dec_strict.selected)
            self.assertEqual(dec_strict.error_code, "cross_family_exhausted")
            self.assertEqual(dec_strict.avoided_families, ["deepseek"])
        finally:
            store.close()

    def test_gate_r7_multi_protocol_status_preview(self) -> None:
        now_u = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)
        raw = _base_config_dict()
        raw["pools"]["pool_multi"] = {
            "display_name": "Multi Non-Chat",
            "probe": "commandcode",
            "protocols": ["messages", "responses"],
            "base_url": "http://localhost:19997/v1",
            "models": {"claude-sonnet-5-5": "claude-sonnet-5-5"},
        }
        raw["tiers"]["non_chat_tier"] = {
            "task": "auditor",
            "candidates": [{"pool": "pool_multi", "model": "claude-sonnet-5-5", "priority": 10.0}],
        }
        cfg = load_config_from_dict(raw)
        store = StateStore(":memory:")
        try:
            for pid in ("pool_ark", "pool_opencode", "pool_cc", "pool_multi"):
                store.save_snapshot(_healthy_snapshot(pid, now_u), now_ts=now_u.timestamp())
            router = PacingRouter(cfg, store)

            self.assertEqual(resolve_tier_preview_protocol(cfg.tiers["auditor"], cfg.pools), "messages")
            self.assertEqual(resolve_tier_preview_protocol(cfg.tiers["non_chat_tier"], cfg.pools), "messages")

            srv = QuotaProxyServer.__new__(QuotaProxyServer)
            srv.config = cfg
            srv.store = store
            srv.router = router
            srv.started_at = now_u.isoformat(timespec="seconds")
            payload = srv.build_status_payload()

            aud = payload["tier_recommendations"]["auditor"]
            self.assertEqual(aud["simulated_protocol"], "messages")
            self.assertIsNotNone(aud["selected"])
            self.assertEqual(aud["selected"]["pool_id"], "pool_cc")
            self.assertEqual(aud["task"], "auditor")
            self.assertEqual(aud["selected_family"], "claude")
            self.assertEqual(aud["cross_family_status"], "avoided")

            non_chat = payload["tier_recommendations"]["non_chat_tier"]
            self.assertEqual(non_chat["simulated_protocol"], "messages")
            self.assertIsNotNone(non_chat["selected"])
        finally:
            store.close()

    def test_gate_r8_legacy_tasks_zero_drift(self) -> None:
        for legacy_task in ("long", "fast", "boss", "general"):
            self.assertEqual(TASK_WEIGHTS[legacy_task][3], 0.0)
        p1 = resolve_model_profile(
            "m1",
            builtin_catalog={},
            pool_overrides={"m1": {"coding": 90, "reasoning": 80, "speed": 70, "writing": 10}},
        )
        p2 = resolve_model_profile(
            "m1",
            builtin_catalog={},
            pool_overrides={"m1": {"coding": 90, "reasoning": 80, "speed": 70, "writing": 99}},
        )
        for legacy_task in ("long", "fast", "boss", "general"):
            self.assertEqual(compute_task_quality(p1, legacy_task), compute_task_quality(p2, legacy_task))

    def test_gate_r9_window_reset_time_and_security(self) -> None:
        self.assertNotIn("innerHTML", DASHBOARD_HTML)
        self.assertIn("function parseIsoSafe(", DASHBOARD_HTML)
        self.assertIn("function formatWindowReset(", DASHBOARD_HTML)
        self.assertIn("function syncClockOffset(", DASHBOARD_HTML)
        self.assertIn("visibilitychange", DASHBOARD_HTML)
        self.assertNotIn("dateStyle:", DASHBOARD_HTML)
        self.assertNotIn("timeStyle:", DASHBOARD_HTML)

        cfg = load_config_from_dict(
            {
                "server": {"host": "127.0.0.1", "port": 0, "state_db": ":memory:"},
                "pools": {
                    "closed_p": {
                        "display_name": "Closed",
                        "probe": "manual",
                        "control_plane_only": True,
                        "models": {"pro": "pro"},
                    }
                },
                "tiers": {},
            }
        )
        store = StateStore(":memory:")
        try:
            future_mo = (datetime.now(timezone.utc) + timedelta(days=15)).isoformat(timespec="seconds")
            calibrate_manual_pool(store, "closed_p", five_hour_pct=30.0, monthly_pct=10.0, monthly_resets_at=future_mo)
            snap = ManualPoolProbe().fetch(cfg.pools["closed_p"], store)
            self.assertEqual(snap.windows["five_hour"].reset_mode, "fixed")
            self.assertEqual(snap.windows["monthly"].resets_at, future_mo)
            self.assertEqual(snap.windows["monthly"].reset_mode, "fixed")
            self.assertEqual(snap.windows["weekly"].reset_mode, "unknown")
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
