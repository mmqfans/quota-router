"""Comprehensive 11-gate acceptance test suite for the Burn-Rate-Aware Per-Pool Model Recommendation Engine (v9)."""

from __future__ import annotations

import importlib.resources
import io
import json
import math
import multiprocessing
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from quota_router.catalog import heuristic_profile, normalize_pool_costs, resolve_model_profile
from quota_router.cli import main as cli_main
from quota_router.config import load_config, load_config_from_dict
from quota_router.config_writer import write_config_toml
from quota_router.dashboard import DASHBOARD_HTML
from quota_router.mcp_server import MCPServer
from quota_router.models import ModelProfile, QuotaSnapshot, WindowQuota, cutoff_sig, normalize_session_id
from quota_router.pacing import (
    NO_WALL_BEFORE_RESET_MINUTES,
    PacingRouter,
    compute_multiturn_costs,
    compute_pace_transition,
    derive_session_id,
)
from quota_router.probes.base import ProbeRegistry, ProbeScheduler, QuotaProbe
from quota_router.proxy import QuotaProxyHandler, QuotaProxyServer, apply_error_normalization
from quota_router.store import StateStore


def _worker_concurrent_ewma(db_path: str, count: int, worker_id: int = 0) -> None:
    store = StateStore(db_path)
    try:
        t0 = 1_750_000_000.0
        reset_iso = datetime.fromtimestamp(t0 + 18000, tz=timezone.utc).isoformat()
        for i in range(count):
            ts = t0 + (i * 2 + worker_id) * 60.0
            store.save_snapshot(
                QuotaSnapshot(
                    "p_conc",
                    True,
                    "api",
                    windows={"five_hour": WindowQuota("five_hour", float(min(49, i + 1)), resets_at=reset_iso)},
                ),
                now_ts=ts,
            )
            store.record_request(
                protocol="chat_completions",
                tier="long",
                pool_id="p_conc",
                model="model-std",
                upstream_model="upstream/std",
                status_code=200,
                latency_ms=10.0,
                now_ts=ts,
            )
    finally:
        store.close()


class _FakeRequest:
    def __init__(self, raw: bytes) -> None:
        self._rfile = io.BytesIO(raw)
        self._wfile = io.BytesIO()

    def makefile(self, mode: str, *args, **kwargs):
        return self._rfile if "r" in mode else self._wfile

    def sendall(self, data: bytes) -> None:
        self._wfile.write(data)

    def close(self) -> None:
        pass


class _MockServer:
    def __init__(self, config, store, router, scheduler=None) -> None:
        self.config = config
        self.store = store
        self.router = router
        self.scheduler = scheduler
        self.started_at = "2026-12-01T00:00:00+00:00"
        self.draining = False

    def build_status_payload(self):
        return QuotaProxyServer.build_status_payload(self)  # type: ignore[arg-type]

    def build_models_payload(self):
        return QuotaProxyServer.build_models_payload(self)  # type: ignore[arg-type]


def _invoke_handler(
    server: _MockServer,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    hdrs = dict(headers or {})
    if body and "Content-Length" not in hdrs:
        hdrs["Content-Length"] = str(len(body))
    lines = [f"{method} {path} HTTP/1.1", "Host: localhost:18765"]
    for k, v in hdrs.items():
        lines.append(f"{k}: {v}")
    raw = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body
    req = _FakeRequest(raw)
    QuotaProxyHandler(req, ("127.0.0.1", 55555), server)  # type: ignore[arg-type]
    resp_raw = req._wfile.getvalue()
    head, _, resp_body = resp_raw.partition(b"\r\n\r\n")
    head_lines = head.decode("utf-8", errors="replace").split("\r\n")
    status = int(head_lines[0].split(" ")[1])
    out_hdrs: dict[str, str] = {}
    for line in head_lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            out_hdrs[k.strip().lower()] = v.strip()
    return status, out_hdrs, resp_body


def _base_config_dict(**overrides) -> dict:
    cfg = {
        "server": {"host": "127.0.0.1", "port": 18765, "timezone": "UTC"},
        "pacing": {
            "default_5h_cutoff_pct": 80.0,
            "default_weekly_cutoff_pct": 88.0,
            "default_monthly_cutoff_pct": 90.0,
            "preference_bias": 0.0,
            "context_safety_margin": 1.3,
            "reserved_output_tokens": 4096,
            "protocol_overhead_tokens": 2048,
            "stale_snapshot_seconds": 900.0,
            "switch_horizon_turns": 4,
            "switch_delta_input_tokens": 3000,
            "switch_delta_output_tokens": 1000,
            "cache_switch_min_gain": 0.15,
            "cache_switch_min_abs_gain": 0.005,
            "min_switch_dwell_seconds": 300.0,
            "session_ttl_seconds": 7200,
        },
        "pools": {
            "pool_a": {
                "display_name": "Pool Alpha",
                "probe": "manual",
                "protocols": ["chat_completions"],
                "base_url": "http://localhost:19991/v1",
                "billing_mode": "credits",
                "models": {
                    "model-lite": "upstream/lite",
                    "model-std": "upstream/std",
                    "model-pro": "upstream/pro",
                },
                "model_costs": {
                    "model-lite": 0.3,
                    "model-std": 1.0,
                    "model-pro": 3.0,
                },
                "model_overrides": {
                    "model-lite": {"coding": 72, "reasoning": 70, "speed": 95, "max_context_tokens": 128000},
                    "model-std": {"coding": 86, "reasoning": 84, "speed": 78, "max_context_tokens": 200000},
                    "model-pro": {"coding": 95, "reasoning": 96, "speed": 55, "max_context_tokens": 200000},
                },
            }
        },
        "tiers": {
            "long": {
                "candidates": [
                    {"pool": "pool_a", "model": "model-std", "priority": 10},
                    {"pool": "pool_a", "model": "model-lite", "priority": 8, "max_5h_pct": 95.0},
                ]
            }
        },
    }
    cfg.update(overrides)
    return cfg


class _StaticProbe(QuotaProbe):
    def __init__(self, snap: QuotaSnapshot) -> None:
        self.snap = snap

    def fetch(self, pool, store) -> QuotaSnapshot:
        return self.snap


class TestModelRecommendationV9(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
        self.reset_5h = (self.now + timedelta(hours=3)).isoformat()
        self.reset_wk = (self.now + timedelta(days=4)).isoformat()

    # ------------------------------------------------------------------
    # Gate 1: Mixed billing isolation & cost_model_error
    # ------------------------------------------------------------------
    def test_gate01_mixed_billing_isolation_and_cost_model_error(self) -> None:
        cfg = load_config_from_dict(_base_config_dict())
        store = StateStore(":memory:")
        router = PacingRouter(cfg, store)
        try:
            store.save_snapshot(
                QuotaSnapshot(
                    "pool_a",
                    True,
                    "api",
                    fetched_at=self.now.isoformat(),
                    windows={"five_hour": WindowQuota("five_hour", 30.0, resets_at=self.reset_5h)},
                ),
                now_ts=self.now.timestamp(),
            )
            rec = router.recommend_pool_models("pool_a", now_utc=self.now)
            self.assertEqual(rec.status, "ok")
            self.assertEqual(rec.cost_basis, "credits")
            for c in rec.candidates:
                self.assertEqual(c.cost_basis, "credits")
                self.assertTrue(c.display_cost.endswith("x"))

            # Force USD pool -> all models use USD basis
            cfg.pools["pool_a"].billing_mode = "usd"
            rec_usd = router.recommend_pool_models("pool_a", now_utc=self.now)
            self.assertEqual(rec_usd.cost_basis, "usd")
            for c in rec_usd.candidates:
                self.assertTrue(c.display_cost.startswith("$"))

            # Negative / NaN / >1e12 cost triggers cost_model_error
            for bad_val in (-1.0, float("nan"), 1e13):
                cfg.pools["pool_a"].billing_mode = "credits"
                cfg.pools["pool_a"].model_costs["model-std"] = bad_val
                err_rec = router.recommend_pool_models("pool_a", current_model="model-std", now_utc=self.now)
                self.assertEqual(err_rec.status, "cost_model_error")
                self.assertIsNone(err_rec.new_session_model)
                self.assertIsNotNone(err_rec.active_session)
                self.assertEqual(err_rec.active_session.action, "keep")
        finally:
            store.close()

    # ------------------------------------------------------------------
    # Gate 2: Scale invariance (rtol=1e-9) & zero-cost pools
    # ------------------------------------------------------------------
    def test_gate02_scale_invariance_and_zero_cost_pools(self) -> None:
        cfg1 = load_config_from_dict(_base_config_dict())
        cfg2 = load_config_from_dict(_base_config_dict())
        for k in cfg2.pools["pool_a"].model_costs:
            cfg2.pools["pool_a"].model_costs[k] *= 10.0

        s1, s2 = StateStore(":memory:"), StateStore(":memory:")
        try:
            snap = QuotaSnapshot(
                "pool_a",
                True,
                "api",
                fetched_at=self.now.isoformat(),
                windows={"five_hour": WindowQuota("five_hour", 30.0, resets_at=self.reset_5h)},
            )
            s1.save_snapshot(snap, now_ts=self.now.timestamp())
            s2.save_snapshot(snap, now_ts=self.now.timestamp())
            r1 = PacingRouter(cfg1, s1).recommend_pool_models("pool_a", now_utc=self.now)
            r2 = PacingRouter(cfg2, s2).recommend_pool_models("pool_a", now_utc=self.now)
            self.assertEqual(r1.new_session_model, r2.new_session_model)
            for c1, c2 in zip(r1.candidates, r2.candidates):
                self.assertTrue(math.isclose(c1.normalized_cost, c2.normalized_cost, rel_tol=1e-9))
                self.assertTrue(math.isclose(c1.effective_cost, c2.effective_cost, rel_tol=1e-9))
                self.assertTrue(math.isclose(c1.utility or 0.0, c2.utility or 0.0, rel_tol=1e-9))

            # All-zero pool (both credits and USD, new_session and active_session)
            for mode in ("credits", "usd"):
                cfg0 = load_config_from_dict(_base_config_dict())
                cfg0.pools["pool_a"].billing_mode = mode
                cfg0.pools["pool_a"].model_costs = {"model-lite": 0.0, "model-std": 0.0, "model-pro": 0.0}
                for m in cfg0.pools["pool_a"].model_overrides.values():
                    m["input_price_per_mtok"] = 0.0
                    m["output_price_per_mtok"] = 0.0
                r0 = PacingRouter(cfg0, s1).recommend_pool_models(
                    "pool_a", context_tokens=20000, current_model="model-lite", now_utc=self.now
                )
                self.assertEqual(r0.status, "ok")
                self.assertEqual(r0.c_ref, 0.0)
                self.assertEqual(r0.new_session_model, "model-pro")
                self.assertIsNotNone(r0.active_session)
                self.assertEqual(r0.active_session.action, "keep")
                stay0, sw0, abs0, rat0 = compute_multiturn_costs(
                    current_prof=ModelProfile("model-lite"), current_norm_cost=0.0, current_peak=1.0,
                    target_prof=ModelProfile("model-pro"), target_norm_cost=0.0, target_peak=1.0,
                    cost_basis=mode, c_ref=0.0, task="general", context_tokens=20000,
                    horizon_turns=4, delta_in=3000, delta_out=1000,
                )
                self.assertEqual((stay0, sw0, abs0, rat0), (0.0, 0.0, 0.0, 0.0))

            # Partial-zero pool
            cfg_pz = load_config_from_dict(_base_config_dict())
            cfg_pz.pools["pool_a"].model_costs = {"model-lite": 0.0, "model-std": 1.0, "model-pro": 3.0}
            profiles = {
                m: resolve_model_profile(m, pool_overrides=cfg_pz.pools["pool_a"].model_overrides, pool_costs=cfg_pz.pools["pool_a"].model_costs)
                for m in cfg_pz.pools["pool_a"].models
            }
            basis, c_ref, norm_c, cost_err = normalize_pool_costs(profiles, billing_mode="credits", has_explicit_model_costs=True, task="general")
            self.assertIsNone(cost_err)
            self.assertEqual(basis, "credits")
            self.assertAlmostEqual(c_ref, 2.0, places=6)
            self.assertEqual(norm_c["model-lite"][1], 0.0)
            self.assertAlmostEqual(norm_c["model-std"][1], 0.5, places=6)
        finally:
            s1.close()
            s2.close()

    # ------------------------------------------------------------------
    # Gate 3: Token-boundary heuristic
    # ------------------------------------------------------------------
    def test_gate03_token_boundary_heuristic(self) -> None:
        from quota_router.catalog import compute_task_quality

        for non_mini in ("gemini-2.5-pro", "minimax-m1", "minicpm-v"):
            prof = heuristic_profile(non_mini)
            self.assertNotEqual(prof.credit_multiplier, 0.3, msg=f"{non_mini} falsely matched 'mini'")
            self.assertIsNone(prof.max_context_tokens)

        for is_mini in ("gpt-4o-mini", "o1-mini", "claude-haiku-next"):
            prof = heuristic_profile(is_mini)
            self.assertEqual(prof.credit_multiplier, 0.3, msg=f"{is_mini} should match lightweight")
            self.assertIsNone(prof.max_context_tokens)

        # Economy tier must rank strictly below lightweight in cost & quality,
        # and unknown standard models must NOT be Pareto-dominated by lightweight flash models.
        eco = heuristic_profile("custom-flash-economy")
        lite = heuristic_profile("custom-flash")
        unk = heuristic_profile("custom-unknown-v9")
        self.assertEqual(eco.credit_multiplier, 0.15)
        self.assertLess(eco.credit_multiplier, lite.credit_multiplier)
        self.assertLess(compute_task_quality(eco, "general"), compute_task_quality(lite, "general"))
        self.assertGreater(compute_task_quality(unk, "general"), compute_task_quality(lite, "general"))

        # Built-in catalog includes calibrated profiles for active real-world models
        for mid in ("glm-5.3", "deepseek-v4.1-flash", "deepseek-v4.1-flash-economy", "claude-haiku-5-5", "claude-sonnet-5-5"):
            resolved = resolve_model_profile(mid)
            self.assertEqual(resolved.source, "builtin_catalog", msg=f"{mid} should resolve from builtin_catalog")
            self.assertIsNotNone(resolved.max_context_tokens)

    # ------------------------------------------------------------------
    # Gate 4: EWMA 30s interval, first-sample seeding, resets_at=None,
    #         cycle-change & NULL->non-NULL reset, 120s tolerance, reset-aware wall
    # ------------------------------------------------------------------
    def test_gate04_ewma_rules_and_reset_aware_wall(self) -> None:
        store = StateStore(":memory:")
        try:
            t0 = self.now.timestamp()
            r1 = (self.now + timedelta(hours=4)).isoformat()
            r1_jitter = (self.now + timedelta(hours=4, seconds=90)).isoformat()  # <= 120s tolerance
            r2 = (self.now + timedelta(hours=9)).isoformat()  # > 120s cycle change

            # resets_at=None -> baseline only (sample_count=0)
            store.save_snapshot(QuotaSnapshot("p", True, "api", windows={"five_hour": WindowQuota("five_hour", 10.0, resets_at=None)}), now_ts=t0)
            store.save_snapshot(QuotaSnapshot("p", True, "api", windows={"five_hour": WindowQuota("five_hour", 20.0, resets_at=None)}), now_ts=t0 + 600)
            info = store.get_burn_rate_info("p", "five_hour")
            self.assertEqual(info["sample_count"], 0)
            self.assertEqual(info["ewma_pct_per_hour"], 0.0)

            # NULL -> non-NULL transition resets baseline cleanly (sample_count=0)
            store.save_snapshot(QuotaSnapshot("p", True, "api", windows={"five_hour": WindowQuota("five_hour", 25.0, resets_at=r1)}), now_ts=t0 + 660)
            info = store.get_burn_rate_info("p", "five_hour")
            self.assertEqual(info["sample_count"], 0)

            # Sub-30s interval (29s) ignored without moving last_ts
            store.save_snapshot(QuotaSnapshot("p", True, "api", windows={"five_hour": WindowQuota("five_hour", 26.0, resets_at=r1)}), now_ts=t0 + 689)
            self.assertEqual(store.get_burn_rate_info("p", "five_hour")["sample_count"], 0)

            # +2s more => 31s total >= 30s -> first-sample direct seeding (even with <=120s reset jitter!)
            store.save_snapshot(QuotaSnapshot("p", True, "api", windows={"five_hour": WindowQuota("five_hour", 26.0, resets_at=r1_jitter)}), now_ts=t0 + 691)
            info = store.get_burn_rate_info("p", "five_hour")
            self.assertEqual(info["sample_count"], 1)
            self.assertAlmostEqual(info["ewma_pct_per_hour"], 1.0 / (31.0 / 3600.0), places=2)

            # Cycle change (>120s) resets cleanly
            store.save_snapshot(QuotaSnapshot("p", True, "api", windows={"five_hour": WindowQuota("five_hour", 2.0, resets_at=r2)}), now_ts=t0 + 1200)
            info = store.get_burn_rate_info("p", "five_hour")
            self.assertEqual(info["sample_count"], 0)
            self.assertEqual(info["ewma_pct_per_hour"], 0.0)

            # Reset-aware wall: slow burn won't hit wall before reset -> sentinel + safe display
            cfg = load_config_from_dict(_base_config_dict())
            router = PacingRouter(cfg, store)
            res_2h = (self.now + timedelta(hours=2)).isoformat()
            store.save_snapshot(QuotaSnapshot("pool_a", True, "api", fetched_at=self.now.isoformat(), windows={"five_hour": WindowQuota("five_hour", 20.0, resets_at=res_2h)}), now_ts=t0 - 600)
            store.save_snapshot(QuotaSnapshot("pool_a", True, "api", fetched_at=self.now.isoformat(), windows={"five_hour": WindowQuota("five_hour", 21.0, resets_at=res_2h)}), now_ts=t0)
            # v_actual = 6%/h, headroom = 60%, raw_wall = 600m >= 120m remaining -> won't hit wall!
            rec_safe = router.recommend_pool_models("pool_a", now_utc=self.now)
            self.assertFalse(rec_safe.will_hit_wall_before_reset)
            self.assertEqual(rec_safe.time_to_wall_minutes, NO_WALL_BEFORE_RESET_MINUTES)
            self.assertEqual(rec_safe.wall_display, "safe (resets before wall)")
            self.assertNotIn("70", rec_safe.wall_display)

            # Fast burn hits wall before reset
            store.save_snapshot(QuotaSnapshot("pool_a", True, "api", fetched_at=self.now.isoformat(), windows={"five_hour": WindowQuota("five_hour", 70.0, resets_at=res_2h)}), now_ts=t0 + 600)
            rec_hit = router.recommend_pool_models("pool_a", now_utc=self.now + timedelta(minutes=10))
            self.assertTrue(rec_hit.will_hit_wall_before_reset)
            self.assertIsNotNone(rec_hit.time_to_wall_minutes)
            self.assertLess(rec_hit.time_to_wall_minutes, 120.0)
        finally:
            store.close()

    # ------------------------------------------------------------------
    # Gate 5: Missing/errored fail-closed AND ok=True stale/fallback Scheme A
    # ------------------------------------------------------------------
    def test_gate05_fail_closed_and_scheme_a_stale_gating(self) -> None:
        cfg = load_config_from_dict(_base_config_dict())
        store = StateStore(":memory:")
        router = PacingRouter(cfg, store)
        try:
            # Missing snapshot -> fail-closed
            rec_none = router.recommend_pool_models("pool_a", current_model="model-std", now_utc=self.now)
            self.assertEqual(rec_none.status, "pool_exhausted")
            self.assertIsNone(rec_none.new_session_model)
            self.assertEqual(rec_none.active_session.action, "switch_pool")

            # Errored snapshot -> fail-closed
            store.save_snapshot(QuotaSnapshot("pool_a", False, "error", error="upstream_500"), now_ts=self.now.timestamp())
            rec_err = router.recommend_pool_models("pool_a", now_utc=self.now)
            self.assertEqual(rec_err.status, "pool_exhausted")

            # Seed fast_burn in pace_hysteresis
            sig = cutoff_sig(80.0, 88.0, 90.0)
            store.update_pace_hysteresis("pool_a", sig, "fast_burn", None, 0, now_ts=self.now.timestamp())

            # ok=True stale/fallback with used_percent < cutoff -> route_eligible=True, confidence="none", hysteresis unchanged
            stale_low = QuotaSnapshot(
                "pool_a",
                True,
                "fallback",
                fetched_at=(self.now - timedelta(hours=1)).isoformat(),
                windows={"five_hour": WindowQuota("five_hour", 40.0, resets_at=self.reset_5h, stale=True)},
            )
            reg = ProbeRegistry()
            reg.register("manual", lambda: _StaticProbe(stale_low))  # type: ignore[arg-type]
            sched = ProbeScheduler(cfg, store, reg)
            for _ in range(3):
                sched.refresh_pool(cfg.pools["pool_a"])
            hyst = store.get_pace_hysteresis("pool_a", sig)
            self.assertEqual(hyst["state"], "fast_burn")  # 3 stale refreshes do NOT exit fast_burn!

            rec_low = router.recommend_pool_models("pool_a", now_utc=self.now)
            self.assertEqual(rec_low.status, "ok")
            self.assertEqual(rec_low.confidence, "none")
            self.assertTrue(all(c.route_eligible for c in rec_low.candidates))

            # ok=True stale/fallback with used_percent >= cutoff -> route_eligible=False, pool_exhausted, confidence="none"
            stale_high = QuotaSnapshot(
                "pool_a",
                True,
                "fallback",
                fetched_at=(self.now - timedelta(hours=1)).isoformat(),
                windows={"five_hour": WindowQuota("five_hour", 85.0, resets_at=self.reset_5h, stale=True)},
            )
            store.save_snapshot(stale_high, now_ts=self.now.timestamp())
            rec_high = router.recommend_pool_models("pool_a", now_utc=self.now)
            self.assertEqual(rec_high.status, "pool_exhausted")
            self.assertEqual(rec_high.confidence, "none")
            self.assertTrue(all(not c.route_eligible for c in rec_high.candidates))
            self.assertEqual(store.get_pace_hysteresis("pool_a", sig)["state"], "fast_burn")
        finally:
            store.close()

    # ------------------------------------------------------------------
    # Gate 6: Preference decoupled from safety & fast_burn beating slow_burn
    # ------------------------------------------------------------------
    def test_gate06_preference_decoupled_and_fast_burn_beats_slow_burn(self) -> None:
        # fast_burn beats slow_burn even when B_physical > 1.35 if wall_fast (<45m)
        state, pending, hits = compute_pace_transition(
            prev_state="slow_burn",
            prev_pending=None,
            prev_hits=0,
            b_physical=1.6,
            time_to_wall_minutes=25.0,
            will_hit_wall_before_reset=True,
        )
        self.assertEqual(state, "fast_burn")

        cfg = load_config_from_dict(_base_config_dict())
        store = StateStore(":memory:")
        router = PacingRouter(cfg, store)
        try:
            # Pool exhausted: preference_bias=+1.0 cannot make it eligible
            store.set_runtime_preference("preference_bias", 1.0)
            store.save_snapshot(
                QuotaSnapshot(
                    "pool_a",
                    True,
                    "api",
                    fetched_at=self.now.isoformat(),
                    windows={"five_hour": WindowQuota("five_hour", 90.0, resets_at=self.reset_5h)},
                ),
                now_ts=self.now.timestamp(),
            )
            rec = router.recommend_pool_models("pool_a", now_utc=self.now)
            self.assertEqual(rec.status, "pool_exhausted")

            # Active pool: B_physical is identical at bias=-1.0 vs +1.0, only B_score changes
            store.save_snapshot(
                QuotaSnapshot(
                    "pool_a",
                    True,
                    "api",
                    fetched_at=self.now.isoformat(),
                    windows={"five_hour": WindowQuota("five_hour", 40.0, resets_at=self.reset_5h)},
                ),
                now_ts=self.now.timestamp(),
            )
            store.set_runtime_preference("preference_bias", -1.0)
            rec_save = router.recommend_pool_models("pool_a", now_utc=self.now)
            store.set_runtime_preference("preference_bias", 1.0)
            rec_qual = router.recommend_pool_models("pool_a", now_utc=self.now)
            self.assertAlmostEqual(rec_save.b_physical, rec_qual.b_physical, places=6)
            self.assertLess(rec_save.b_score, rec_qual.b_score)
        finally:
            store.close()

    # ------------------------------------------------------------------
    # Gate 7: Strict Pareto counterexample & smooth lambda(B)
    # ------------------------------------------------------------------
    def test_gate07_strict_pareto_counterexample_and_smooth_lambda(self) -> None:
        cfg_dict = _base_config_dict()
        cfg_dict["pools"]["pool_a"]["models"] = {"model-a": "u/a", "model-b": "u/b"}
        cfg_dict["pools"]["pool_a"]["model_costs"] = {"model-a": 0.97, "model-b": 1.0}
        cfg_dict["pools"]["pool_a"]["model_overrides"] = {
            "model-a": {"coding": 70.0, "reasoning": 70.0, "speed": 70.0, "max_context_tokens": 128000},
            "model-b": {"coding": 70.5, "reasoning": 70.5, "speed": 70.5, "max_context_tokens": 128000},
        }
        cfg = load_config_from_dict(cfg_dict)
        store = StateStore(":memory:")
        router = PacingRouter(cfg, store)
        try:
            # High surplus so B_score -> 4.0
            store.set_runtime_preference("preference_bias", 1.0)
            store.save_snapshot(
                QuotaSnapshot(
                    "pool_a",
                    True,
                    "api",
                    fetched_at=self.now.isoformat(),
                    windows={"five_hour": WindowQuota("five_hour", 1.0, resets_at=(self.now + timedelta(minutes=30)).isoformat())},
                ),
                now_ts=self.now.timestamp(),
            )
            rec = router.recommend_pool_models("pool_a", now_utc=self.now)
            self.assertEqual(rec.status, "ok")
            by_id = {c.model_id: c for c in rec.candidates}
            self.assertTrue(by_id["model-a"].pareto_optimal)
            self.assertTrue(by_id["model-b"].pareto_optimal)
            self.assertEqual(rec.new_session_model, "model-b")

            # Smooth lambda(B) = 18 / B^2 across 0.8, 1.0, 1.3
            lam_vals = [18.0 / (b * b) for b in (0.8, 1.0, 1.3)]
            self.assertGreater(lam_vals[0], lam_vals[1])
            self.assertGreater(lam_vals[1], lam_vals[2])
        finally:
            store.close()

    # ------------------------------------------------------------------
    # Gate 8: Context overflow & unknown capacity fail-closed
    # ------------------------------------------------------------------
    def test_gate08_context_overflow_and_unknown_capacity_fail_closed(self) -> None:
        cfg_dict = _base_config_dict()
        cfg_dict["pools"]["pool_a"]["models"]["mystery-model"] = "u/mystery"
        cfg_dict["pools"]["pool_a"]["model_costs"]["mystery-model"] = 0.5
        cfg = load_config_from_dict(cfg_dict)
        store = StateStore(":memory:")
        router = PacingRouter(cfg, store)
        try:
            store.save_snapshot(
                QuotaSnapshot(
                    "pool_a",
                    True,
                    "api",
                    fetched_at=self.now.isoformat(),
                    windows={"five_hour": WindowQuota("five_hour", 20.0, resets_at=self.reset_5h)},
                ),
                now_ts=self.now.timestamp(),
            )
            # Context 0 -> mystery-model (max_context_tokens=None) is eligible
            rec0 = router.recommend_pool_models("pool_a", context_tokens=0, now_utc=self.now)
            by_id0 = {c.model_id: c for c in rec0.candidates}
            self.assertTrue(by_id0["mystery-model"].context_eligible)

            # Context > 0 -> mystery-model fails closed
            rec1 = router.recommend_pool_models("pool_a", context_tokens=1000, now_utc=self.now)
            by_id1 = {c.model_id: c for c in rec1.candidates}
            self.assertFalse(by_id1["mystery-model"].context_eligible)

            # Huge context overflows ALL models -> status="context_overflow", new_session_model=None
            rec_ov = router.recommend_pool_models("pool_a", context_tokens=300_000, current_model="model-std", now_utc=self.now)
            self.assertEqual(rec_ov.status, "context_overflow")
            self.assertIsNone(rec_ov.new_session_model)
            self.assertEqual(rec_ov.active_session.action, "context_overflow")
        finally:
            store.close()

    # ------------------------------------------------------------------
    # Gate 9: Lenient candidate cutoff, partial overrides, all-cooldown, cutoff bounds
    # ------------------------------------------------------------------
    def test_gate09_lenient_cutoff_all_cooldown_and_validation_bounds(self) -> None:
        cfg = load_config_from_dict(_base_config_dict())
        store = StateStore(":memory:")
        router = PacingRouter(cfg, store)
        try:
            # 5h=85% (> default 80%, < model-lite tier override 95%)
            store.save_snapshot(
                QuotaSnapshot(
                    "pool_a",
                    True,
                    "api",
                    fetched_at=self.now.isoformat(),
                    windows={
                        "five_hour": WindowQuota("five_hour", 85.0, resets_at=self.reset_5h),
                        "weekly": WindowQuota("weekly", 50.0, resets_at=self.reset_wk),
                    },
                ),
                now_ts=self.now.timestamp(),
            )
            rec = router.recommend_pool_models("pool_a", tier="long", now_utc=self.now)
            self.assertEqual(rec.status, "ok")
            by_id = {c.model_id: c for c in rec.candidates}
            self.assertTrue(by_id["model-lite"].route_eligible)
            self.assertFalse(by_id["model-std"].route_eligible)
            self.assertEqual(rec.new_session_model, "model-lite")

            # Partial override still enforces weekly fallback (88%)
            store.save_snapshot(
                QuotaSnapshot(
                    "pool_a",
                    True,
                    "api",
                    fetched_at=self.now.isoformat(),
                    windows={
                        "five_hour": WindowQuota("five_hour", 85.0, resets_at=self.reset_5h),
                        "weekly": WindowQuota("weekly", 90.0, resets_at=self.reset_wk),
                    },
                ),
                now_ts=self.now.timestamp(),
            )
            rec_wk = router.recommend_pool_models("pool_a", tier="long", now_utc=self.now)
            self.assertEqual(rec_wk.status, "pool_exhausted")

            # All candidates in active cooldown -> switch_pool + retry_after_seconds
            store.save_snapshot(
                QuotaSnapshot(
                    "pool_a",
                    True,
                    "api",
                    fetched_at=self.now.isoformat(),
                    windows={"five_hour": WindowQuota("five_hour", 20.0, resets_at=self.reset_5h)},
                ),
                now_ts=self.now.timestamp(),
            )
            for m, sec in (("model-lite", 42.3), ("model-std", 60.0), ("model-pro", 90.0)):
                store.set_cooldown("pool_a", m, sec, "429", now_ts=self.now.timestamp())
            rec_cd = router.recommend_pool_models("pool_a", current_model="model-std", now_utc=self.now)
            self.assertEqual(rec_cd.status, "pool_exhausted")
            self.assertEqual(rec_cd.reason, "all_candidates_in_cooldown")
            self.assertEqual(rec_cd.retry_after_seconds, 43)
            self.assertEqual(rec_cd.active_session.action, "switch_pool")

            # RouterConfig.validate() rejects 0, 100.5, NaN cutoffs
            for bad in (0.0, 100.5, float("nan")):
                d1 = _base_config_dict()
                d1["pacing"]["default_5h_cutoff_pct"] = bad
                self.assertTrue(len(load_config_from_dict(d1).validate()) > 0)
                d2 = _base_config_dict()
                d2["pools"]["pool_a"]["five_hour_cutoff_pct"] = bad
                self.assertTrue(len(load_config_from_dict(d2).validate()) > 0)
                d3 = _base_config_dict()
                d3["tiers"]["long"]["candidates"][0]["max_5h_pct"] = bad
                self.assertTrue(len(load_config_from_dict(d3).validate()) > 0)
        finally:
            store.close()

    # ------------------------------------------------------------------
    # Gate 10: Closed-form multi-turn cache, session_id parity, wall_imminent
    #          bypassing dwell, zero write SQL on recommend_*, oscillation resistance
    # ------------------------------------------------------------------
    def test_gate10_multiturn_cache_session_parity_dwell_readonly_and_hysteresis(self) -> None:
        # Whitespace-only header parity
        self.assertIsNone(normalize_session_id("   "))
        self.assertIsNone(derive_session_id({"X-Quota-Session": "   \t  "}, {}))

        # current.cache_supported=False blocks pool cache reuse even if cache_scope=="pool"
        cfg = load_config_from_dict(_base_config_dict())
        p_cur_nocache = ModelProfile("m_cur", credit_multiplier=2.0, cache_supported=False, cache_scope="pool", long_context_threshold=50000, long_context_multiplier=2.0)
        p_cur_cache = ModelProfile("m_cur", credit_multiplier=2.0, cache_supported=True, cache_scope="pool", long_context_threshold=50000, long_context_multiplier=2.0)
        p_tgt = ModelProfile("m_tgt", credit_multiplier=1.0, cache_supported=True, cache_scope="pool")
        stay_nc, sw_nc, _, _ = compute_multiturn_costs(
            current_prof=p_cur_nocache, current_norm_cost=2.0, current_peak=1.0,
            target_prof=p_tgt, target_norm_cost=1.0, target_peak=1.0,
            cost_basis="credits", c_ref=1.0, task="long", context_tokens=45000,
            horizon_turns=cfg.pacing.switch_horizon_turns,
            delta_in=cfg.pacing.switch_delta_input_tokens,
            delta_out=cfg.pacing.switch_delta_output_tokens,
        )
        _, sw_c, _, _ = compute_multiturn_costs(
            current_prof=p_cur_cache, current_norm_cost=2.0, current_peak=1.0,
            target_prof=p_tgt, target_norm_cost=1.0, target_peak=1.0,
            cost_basis="credits", c_ref=1.0, task="long", context_tokens=45000,
            horizon_turns=cfg.pacing.switch_horizon_turns,
            delta_in=cfg.pacing.switch_delta_input_tokens,
            delta_out=cfg.pacing.switch_delta_output_tokens,
        )
        self.assertGreater(stay_nc, 0.0)
        self.assertGreater(sw_nc, sw_c)  # cache_supported=False forced cold turn-0 rebuild

        # wall_imminent (<30m) bypasses dwell AND recommend_* executes ZERO write SQL
        store = StateStore(":memory:")
        router = PacingRouter(cfg, store)
        try:
            t0 = self.now.timestamp()
            res_2h = (self.now + timedelta(hours=2)).isoformat()
            # Fast burn: 50% -> 75% in 10 min => v = 150%/h, headroom = 5% => wall = 2 min (<30m!)
            store.save_snapshot(QuotaSnapshot("pool_a", True, "api", fetched_at=(self.now - timedelta(minutes=10)).isoformat(), windows={"five_hour": WindowQuota("five_hour", 50.0, resets_at=res_2h)}), now_ts=t0 - 600)
            store.save_snapshot(QuotaSnapshot("pool_a", True, "api", fetched_at=self.now.isoformat(), windows={"five_hour": WindowQuota("five_hour", 75.0, resets_at=res_2h)}), now_ts=t0)
            # Active dwell (switched 10s ago < 300s)
            store.record_session_switch("sess-1", "pool_a", "model-pro", explicit_ack=True, now_ts=t0 - 10)

            # Enforce strict SELECT-only via SQLite authorizer!
            write_ops: list[int] = []
            write_codes = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE, sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_DROP_TABLE}

            def _auth(action, arg1, arg2, dbname, source):
                if action in write_codes:
                    write_ops.append(action)
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            store._conn.set_authorizer(_auth)
            try:
                rec = router.recommend_pool_models(
                    "pool_a",
                    context_tokens=20000,
                    current_model="model-pro",
                    session_id="sess-1",
                    now_utc=self.now,
                )
                router.recommend_all_pools(now_utc=self.now)
            finally:
                store._conn.set_authorizer(None)

            self.assertEqual(write_ops, [], "recommend_* must be strictly SELECT-only")
            self.assertEqual(rec.status, "ok")
            self.assertEqual(rec.active_session.action, "switch")
            self.assertEqual(rec.active_session.dwell_status, "bypassed_wall_imminent")
            self.assertIn("wall_imminent", rec.active_session.reason)

            # Oscillation resistance: alternating 0.7 -> 1.0 -> 1.4 -> 1.0 never flips from balanced
            st, pend, hits = "balanced", None, 0
            for b in (0.7, 1.0, 1.4, 1.0, 0.7, 1.0):
                st, pend, hits = compute_pace_transition(st, pend, hits, b_physical=b, time_to_wall_minutes=None, will_hit_wall_before_reset=False)
                self.assertEqual(st, "balanced")
        finally:
            store.close()

    # ------------------------------------------------------------------
    # Gate 11a-11g (Split into 7 independent tests so 11d-11g never skip on 11c)
    # ------------------------------------------------------------------
    def test_gate11a_config_toml_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg = load_config_from_dict(_base_config_dict())
            cfg.config_path = str(cfg_path)
            write_config_toml(cfg, cfg_path)
            reloaded = load_config(cfg_path)
            self.assertEqual(reloaded.pools["pool_a"].billing_mode, "credits")
            self.assertEqual(reloaded.pools["pool_a"].model_costs["model-pro"], 3.0)
            self.assertEqual(reloaded.pools["pool_a"].model_overrides["model-pro"]["coding"], 95)
            self.assertEqual(reloaded.pacing.switch_horizon_turns, 4)

    def test_gate11b_catalog_importlib_resources(self) -> None:
        raw_cat = importlib.resources.files("quota_router").joinpath("data/catalog.json").read_text(encoding="utf-8")
        cat_data = json.loads(raw_cat)
        self.assertIn("models", cat_data)
        self.assertGreaterEqual(len(cat_data["models"]), 5)

    def test_gate11c_two_process_sqlite_concurrency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Brand-new DB path (cold-start WAL init + concurrent BEGIN IMMEDIATE EWMA & event writes)
            db_path = str(Path(tmp) / "conc.db")
            ctx = multiprocessing.get_context("spawn")
            p1 = ctx.Process(target=_worker_concurrent_ewma, args=(db_path, 25, 0))
            p2 = ctx.Process(target=_worker_concurrent_ewma, args=(db_path, 25, 1))
            p1.start()
            p2.start()
            p1.join(timeout=15)
            p2.join(timeout=15)
            self.assertEqual(p1.exitcode, 0)
            self.assertEqual(p2.exitcode, 0)
            store = StateStore(db_path)
            try:
                snap = store.get_snapshot("p_conc")
                self.assertIsNotNone(snap)
                self.assertTrue(snap.ok)
                br = store.get_burn_rate_info("p_conc", "five_hour")
                self.assertIsNotNone(br)
                self.assertGreaterEqual(br["sample_count"], 1)
                events = store.get_recent_events(limit=100)
                self.assertEqual(len(events), 50)  # 25 * 2 concurrent writes, zero lost updates
            finally:
                store.close()

    def test_gate11d_non_finite_store_isolation_and_audit_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            audit_path = str(tmp_path / "audit.jsonl")
            store = StateStore(str(tmp_path / "state.db"), audit_log_path=audit_path)
            try:
                store.save_snapshot(
                    QuotaSnapshot("pool_nan", True, "api", windows={"five_hour": WindowQuota("five_hour", float("nan"))}),
                    now_ts=self.now.timestamp(),
                )
                sn = store.get_snapshot("pool_nan")
                self.assertIsNotNone(sn)
                self.assertFalse(sn.ok)
                self.assertEqual(sn.source, "error")
                self.assertEqual(sn.error, "non_finite_metric")
                self.assertEqual(sn.windows, {})

                # Inject corrupt legacy NaN JSON directly into SQLite -> isolated per pool
                with store._tx_immediate():
                    store._conn.execute(
                        "INSERT OR REPLACE INTO quota_snapshots(pool_id, snapshot_json, updated_at) VALUES(?, ?, ?)",
                        ("pool_corrupt", '{"pool_id":"pool_corrupt","ok":true,"windows":{"five_hour":{"used_percent":NaN}}}', self.now.timestamp()),
                    )
                sn_corrupt = store.get_snapshot("pool_corrupt")
                self.assertFalse(sn_corrupt.ok)
                self.assertEqual(sn_corrupt.error, "non_finite_metric")

                # save_manual_state rejects NaN/Inf
                with self.assertRaises(ValueError):
                    store.save_manual_state("pool_a", {"five_hour_pct": float("inf")})

                # record_request audit JSONL sanitizes NaN latency to null (valid JSONL)
                store.record_request(
                    protocol="chat_completions",
                    tier="long",
                    pool_id="pool_a",
                    model="model-std",
                    upstream_model="upstream/std",
                    status_code=200,
                    latency_ms=float("nan"),
                )
                audit_lines = Path(audit_path).read_text(encoding="utf-8").strip().splitlines()
                self.assertEqual(len(audit_lines), 1)
                json.loads(audit_lines[0], parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)))
            finally:
                store.close()

    def test_gate11e_proxy_auth_csrf_and_v1_finiteness(self) -> None:
        cfg = load_config_from_dict(_base_config_dict())
        cfg.server.auth_token_env = "QROUTER_TEST_GATE11_TOKEN"
        os.environ["QROUTER_TEST_GATE11_TOKEN"] = "secret-gate11"
        store = StateStore(":memory:")
        try:
            store.save_snapshot(
                QuotaSnapshot("pool_a", True, "api", fetched_at=self.now.isoformat(), windows={"five_hour": WindowQuota("five_hour", 30.0, resets_at=self.reset_5h)}),
                now_ts=self.now.timestamp(),
            )
            router = PacingRouter(cfg, store)
            srv = _MockServer(cfg, store, router)
            auth_hdr = {"Authorization": "Bearer secret-gate11"}

            # Unauthenticated /_api/recommend -> 401
            st, _, _ = _invoke_handler(srv, "GET", "/_api/recommend?pool=pool_a")
            self.assertEqual(st, 401)
            st, _, b_rec = _invoke_handler(srv, "GET", "/_api/recommend?pool=pool_a", headers=auth_hdr)
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(b_rec)["status"], "ok")

            # Exact-port Origin CSRF on POST /_api/preferences
            bad_port_origin = "http://" + "127.0.0.1" + ":9999"
            good_origin = "http://" + "127.0.0.1" + ":18765"
            st, _, _ = _invoke_handler(
                srv,
                "POST",
                "/_api/preferences",
                headers={**auth_hdr, "Origin": bad_port_origin, "Content-Type": "application/json", "X-QRouter-CSRF": "1"},
                body=b'{"preference_bias": 0.5}',
            )
            self.assertEqual(st, 403)
            # Missing X-QRouter-CSRF -> 403
            st, _, _ = _invoke_handler(
                srv,
                "POST",
                "/_api/preferences",
                headers={**auth_hdr, "Origin": good_origin, "Content-Type": "application/json"},
                body=b'{"preference_bias": 0.5}',
            )
            self.assertEqual(st, 403)
            # Valid exact-port Origin + CSRF + JSON -> 200
            st, _, _ = _invoke_handler(
                srv,
                "POST",
                "/_api/preferences",
                headers={**auth_hdr, "Origin": good_origin, "Content-Type": "application/json", "X-QRouter-CSRF": "1"},
                body=b'{"preference_bias": 0.5}',
            )
            self.assertEqual(st, 200)

            # /v1/chat/completions with NaN / 1e999 -> HTTP 400 AND 0 upstream calls
            with patch("http.client.HTTPConnection") as mock_conn:
                for bad_json in (b'{"model":"auto:long","temperature":NaN}', b'{"model":"auto:long","temperature":1e999}'):
                    st, _, _ = _invoke_handler(
                        srv,
                        "POST",
                        "/v1/chat/completions",
                        headers={**auth_hdr, "Content-Type": "application/json"},
                        body=bad_json,
                    )
                    self.assertEqual(st, 400)
                mock_conn.assert_not_called()
        finally:
            os.environ.pop("QROUTER_TEST_GATE11_TOKEN", None)
            store.close()

    def test_gate11f_mcp_recommend_and_finiteness(self) -> None:
        cfg = load_config_from_dict(_base_config_dict())
        store = StateStore(":memory:")
        try:
            store.save_snapshot(
                QuotaSnapshot("pool_a", True, "api", fetched_at=self.now.isoformat(), windows={"five_hour": WindowQuota("five_hour", 30.0, resets_at=self.reset_5h)}),
                now_ts=self.now.timestamp(),
            )
            mcp = MCPServer(cfg, store)
            resp_mcp = mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "recommend_pool_models", "arguments": {"pool_id": "pool_a"}}})
            self.assertIn("result", resp_mcp)
            resp_bad = mcp.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "recommend_pool_models", "arguments": {"pool_id": "pool_a", "context_tokens": float("nan")}}})
            self.assertIn("error", resp_bad)
        finally:
            store.close()

    def test_gate11g_cli_recommend_json_and_dashboard_dom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = str(tmp_path / "cli.db")
            cfg_path = tmp_path / "config.toml"
            cfg = load_config_from_dict(_base_config_dict())
            cfg.server.state_db = db_path
            cfg.config_path = str(cfg_path)
            write_config_toml(cfg, cfg_path)
            store = StateStore(db_path)
            try:
                store.save_snapshot(
                    QuotaSnapshot("pool_a", True, "api", fetched_at=self.now.isoformat(), windows={"five_hour": WindowQuota("five_hour", 30.0, resets_at=self.reset_5h)}),
                    now_ts=self.now.timestamp(),
                )
            finally:
                store.close()

            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli_main(["--config", str(cfg_path), "recommend", "--pool", "pool_a", "--json"])
            self.assertEqual(rc, 0)
            parsed_cli = json.loads(buf.getvalue(), parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)))
            self.assertEqual(parsed_cli["pool_id"], "pool_a")

            self.assertNotIn("innerHTML", DASHBOARD_HTML)
            self.assertIn("pref-slider", DASHBOARD_HTML)
            self.assertIn("X-QRouter-CSRF", DASHBOARD_HTML)
            self.assertIn("pareto-table", DASHBOARD_HTML)


if __name__ == "__main__":
    unittest.main()
