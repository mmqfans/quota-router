"""Tests for interactive Web Console API, local config auto-discovery, 0600 .env secret writer, and CSRF guard."""

from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import tomllib
import unittest
from email.message import Message
from pathlib import Path
from typing import Any
from unittest.mock import patch

from quota_router import dashboard
from quota_router.config import load_config, load_config_from_dict
from quota_router.config_writer import (
    apply_pool_delete,
    apply_pool_upsert,
    build_pool_from_payload,
    save_secret_to_local_env,
    serialize_config_to_toml,
    write_config_toml,
)
from quota_router.discovery import discover_local_configs, infer_probe_from_url
from quota_router.pacing import PacingRouter
from quota_router.probes import create_default_registry
from quota_router.probes.base import ProbeScheduler
from quota_router.proxy import QuotaProxyHandler, QuotaProxyServer
from quota_router.store import StateStore


class InMemConsoleServer:
    def __init__(self, cfg: Any, store: StateStore, router: PacingRouter) -> None:
        self.config = cfg
        self.store = store
        self.router = router
        self.scheduler = ProbeScheduler(cfg, store, create_default_registry())
        self.started_at = "2026-11-30T00:00:00+00:00"
        self.draining = False

    def build_status_payload(self) -> dict[str, Any]:
        return QuotaProxyServer.build_status_payload(self)  # type: ignore[arg-type]

    def build_models_payload(self) -> dict[str, Any]:
        return QuotaProxyServer.build_models_payload(self)  # type: ignore[arg-type]


def _call_console(
    srv: InMemConsoleServer,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
    hdrs = dict(headers or {})
    if payload is not None:
        hdrs.setdefault("Content-Type", "application/json")
        hdrs.setdefault("Content-Length", str(len(raw)))
    msg = Message()
    for k, v in hdrs.items():
        msg[k] = v

    h = QuotaProxyHandler.__new__(QuotaProxyHandler)
    h.server = srv  # type: ignore[assignment]
    h.path = path
    h.command = method
    h.request_version = "HTTP/1.1"
    h.requestline = f"{method} {path} HTTP/1.1"
    h.headers = msg
    h.rfile = io.BytesIO(raw)
    h.wfile = io.BytesIO()
    h.close_connection = False

    if method == "GET":
        h.do_GET()
    elif method == "POST":
        h.do_POST()
    elif method == "DELETE":
        h.do_DELETE()

    out = h.wfile.getvalue()
    head, _, body = out.partition(b"\r\n\r\n")
    lines = head.decode("utf-8", errors="replace").split("\r\n")
    code = int(lines[0].split(" ")[1])
    rh = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            rh[k.strip().lower()] = v.strip()
    return code, rh, body


class TestUIAndDiscovery(unittest.TestCase):
    def test_dashboard_html_has_no_innerhtml_and_shows_key_reference_warning(self) -> None:
        self.assertNotIn("innerHTML", dashboard.DASHBOARD_HTML)
        self.assertIn("强烈建议", dashboard.DASHBOARD_HTML)
        self.assertIn("引用", dashboard.DASHBOARD_HTML)
        self.assertIn("扫描本机已有配置", dashboard.DASHBOARD_HTML)

    def test_discover_local_configs_reads_codex_and_hermes_without_leaking_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            codex_cfg = home / ".codex" / "config.toml"
            codex_cfg.parent.mkdir(parents=True)
            codex_cfg.write_text(
                '[model_providers.demo_api]\nname = "Demo API"\nbase_url = "https://api.demo-provider.example/v1"\nwire_api = "responses"\nenv_key = "DEMO_API_KEY"\n',
                encoding="utf-8",
            )
            hermes_cfg = home / ".hermes" / "config.yaml"
            hermes_cfg.parent.mkdir(parents=True)
            hermes_cfg.write_text(
                "model:\n  default: fast-model\n  base_url: https://api.second-provider.example/v1\n  key_env: SECOND_API_KEY\n  api_mode: chat_completions\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"DEMO_API_KEY": "sk-super-secret-value-12345"}, clear=True):
                items = discover_local_configs(home_dir=home)
            serialized = json.dumps(items)
            self.assertNotIn("sk-super-secret-value-12345", serialized)
            urls = {it["base_url"] for it in items}
            self.assertIn("https://api.demo-provider.example/v1", urls)
            self.assertIn("https://api.second-provider.example/v1", urls)

    def test_infer_probe_from_url(self) -> None:
        self.assertEqual(infer_probe_from_url("https://api.example.com/v1"), "metering")
        self.assertEqual(infer_probe_from_url("https://api.commandcode.ai/provider/v1"), "commandcode")

    def test_save_secret_to_0600_env_and_never_in_config_toml(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            cfg_path = Path(td) / "config.toml"
            secret = "sk-test-pasted-secret-99999"

            pool, tiers = build_pool_from_payload(
                {
                    "pool_id": "my_pool",
                    "display_name": "My Pool",
                    "mode": "api",
                    "base_url": "https://api.example.com/v1",
                    "pasted_secret": secret,
                    "models": ["m1"],
                    "tiers": ["long"],
                },
                local_env_path=env_path,
            )
            self.assertEqual(stat.S_IMODE(env_path.stat().st_mode), 0o600)
            self.assertIn(secret, env_path.read_text(encoding="utf-8"))

            cfg = load_config_from_dict({"tiers": {"long": {"sticky": True, "candidates": []}}})
            cfg.config_path = str(cfg_path)
            apply_pool_upsert(cfg, pool, tiers)
            write_config_toml(cfg, target_path=cfg_path)

            toml_text = cfg_path.read_text(encoding="utf-8")
            self.assertNotIn(secret, toml_text)
            self.assertIn("MY_POOL_API_KEY", toml_text)
            # Ensure serialized TOML parses cleanly and validates
            reloaded = load_config(str(cfg_path))
            self.assertEqual(reloaded.validate(), [])
            self.assertIn("my_pool", reloaded.pools)

    def test_console_api_crud_calibrate_and_csrf_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.toml"
            cfg = load_config_from_dict({"tiers": {"long": {"sticky": True, "candidates": []}, "heavy": {"sticky": True, "candidates": []}}})
            cfg.config_path = str(cfg_path)
            store = StateStore(":memory:")
            srv = InMemConsoleServer(cfg, store, PacingRouter(cfg, store))
            try:
                # Cross-origin POST must be rejected with 403
                code_csrf, _, _ = _call_console(
                    srv,
                    "POST",
                    "/_api/pools",
                    {"pool_id": "evil", "mode": "closed"},
                    headers={"Origin": "https://evil.example"},
                )
                self.assertEqual(code_csrf, 403)

                # Same-origin POST creates closed pool & persists TOML
                code_add, _, body_add = _call_console(
                    srv,
                    "POST",
                    "/_api/pools",
                    {"pool_id": "my_closed", "display_name": "My Closed Sub", "mode": "closed", "tiers": ["heavy"]},
                    headers={"Origin": "http://localhost:41580"},
                )
                self.assertEqual(code_add, 200)
                self.assertTrue(json.loads(body_add)["ok"])
                self.assertIn("my_closed", cfg.pools)

                # Calibrate closed pool via API
                code_cal, _, body_cal = _call_console(
                    srv,
                    "POST",
                    "/_api/pools/my_closed/calibrate",
                    {"five_hour_pct": 55.0, "weekly_pct": 20.0},
                    headers={"Origin": "http://localhost:41580"},
                )
                self.assertEqual(code_cal, 200)
                self.assertEqual(json.loads(body_cal)["snapshot"]["windows"]["five_hour"]["used_percent"], 55.0)

                # Delete pool via API
                code_del, _, _ = _call_console(
                    srv,
                    "DELETE",
                    "/_api/pools/my_closed",
                    headers={"Origin": "http://localhost:41580"},
                )
                self.assertEqual(code_del, 200)
                self.assertNotIn("my_closed", cfg.pools)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
