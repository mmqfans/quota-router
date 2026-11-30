"""Tests for built-in quota probe adapters (manual, metering, opencode_go, volcengine_ark)."""

from __future__ import annotations

import json
import subprocess
import unittest
from unittest.mock import patch

from quota_router.config import PoolConfig
from quota_router.probes import create_default_registry
from quota_router.probes.manual import ManualPoolProbe, calibrate_manual_pool
from quota_router.probes.metering import MeteringPoolProbe
from quota_router.probes.opencode_go import OpenCodeGoProbe
from quota_router.probes.volcengine_ark import VolcengineArkProbe
from quota_router.store import StateStore


class TestProbes(unittest.TestCase):
    def setUp(self) -> None:
        self.store = StateStore(":memory:")

    def tearDown(self) -> None:
        self.store.close()

    def test_default_registry_has_all_five_adapters(self) -> None:
        reg = create_default_registry()
        self.assertEqual(
            reg.list_adapters(),
            ["commandcode", "manual", "metering", "opencode_go", "volcengine_ark"],
        )

    def test_manual_probe_calibration_and_reset(self) -> None:
        pool = PoolConfig(pool_id="gemini_app", display_name="Gemini", probe="manual", control_plane_only=True)
        calibrate_manual_pool(self.store, "gemini_app", five_hour_pct=45.0, weekly_pct=20.0)
        snap = ManualPoolProbe().fetch(pool, self.store)
        self.assertTrue(snap.ok)
        self.assertEqual(snap.windows["five_hour"].used_percent, 45.0)
        self.assertEqual(snap.windows["weekly"].used_percent, 20.0)

        calibrate_manual_pool(self.store, "gemini_app", throttled_minutes=120)
        snap2 = ManualPoolProbe().fetch(pool, self.store)
        self.assertIsNotNone(snap2.throttled_until)
        self.assertTrue(snap2.windows["five_hour"].exceeded)

        calibrate_manual_pool(self.store, "gemini_app", reset=True)
        snap3 = ManualPoolProbe().fetch(pool, self.store)
        self.assertIsNone(snap3.throttled_until)
        self.assertEqual(snap3.windows["five_hour"].used_percent, 0.0)

    def test_metering_probe_counts_recorded_tokens(self) -> None:
        pool = PoolConfig(
            pool_id="glm",
            display_name="GLM",
            probe="metering",
            base_url="https://example.invalid/v1",
            options={"five_hour_token_budget": 1000, "weekly_token_budget": 10000},
        )
        self.store.record_request(
            protocol="chat_completions",
            tier="boss",
            pool_id="glm",
            model="model-strong",
            upstream_model="model-strong",
            status_code=200,
            latency_ms=100.0,
            prompt_tokens=300,
            completion_tokens=200,
        )
        snap = MeteringPoolProbe().fetch(pool, self.store)
        self.assertTrue(snap.ok)
        self.assertEqual(snap.windows["five_hour"].used_percent, 50.0)
        self.assertEqual(snap.windows["weekly"].used_percent, 5.0)

    def test_opencode_go_probe_with_mock_subprocess(self) -> None:
        mock_json = json.dumps(
            {
                "provider": "opencode-go",
                "windows": [
                    {"label": "5h rolling", "used_percent": 32.5},
                    {"label": "weekly", "used_percent": 18.0},
                    {"label": "monthly", "used_percent": 12.0},
                ],
            }
        )
        pool = PoolConfig(
            pool_id="go",
            display_name="CLI Quota Provider",
            probe="opencode_go",
            base_url="https://example.invalid/v1",
            options={"probe_command": "mock-opencode"},
        )
        fake_proc = subprocess.CompletedProcess(args=["mock-opencode"], returncode=0, stdout=mock_json, stderr="")
        with patch("quota_router.probes.opencode_go.subprocess.run", return_value=fake_proc):
            snap = OpenCodeGoProbe().fetch(pool, self.store)
        self.assertTrue(snap.ok)
        self.assertEqual(snap.windows["five_hour"].used_percent, 32.5)
        self.assertEqual(snap.windows["monthly"].used_percent, 12.0)

    def test_volcengine_ark_probe_with_mock_subprocess(self) -> None:
        mock_json = json.dumps(
            {
                "ok": True,
                "items": [
                    {
                        "product": "agent-plan",
                        "subscribed": True,
                        "tier": "medium",
                        "periods": [
                            {"label": "5h", "used": 2500, "total": 10000},
                            {"label": "weekly", "used": 7000, "total": 35000},
                            {"label": "monthly", "used": 20000, "total": 100000},
                        ],
                    }
                ],
            }
        )
        pool = PoolConfig(
            pool_id="ark",
            display_name="Ark",
            probe="volcengine_ark",
            base_url="https://example.invalid/v1",
            options={"probe_command": "mock-arkcli"},
        )
        fake_proc = subprocess.CompletedProcess(args=["mock-arkcli"], returncode=0, stdout=mock_json, stderr="")
        with patch("quota_router.probes.volcengine_ark.subprocess.run", return_value=fake_proc):
            snap = VolcengineArkProbe().fetch(pool, self.store)
        self.assertTrue(snap.ok)
        self.assertEqual(snap.windows["five_hour"].used_percent, 25.0)
        self.assertEqual(snap.windows["weekly"].used_percent, 20.0)


if __name__ == "__main__":
    unittest.main()
