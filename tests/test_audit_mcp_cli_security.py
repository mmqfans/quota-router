"""Audit test suite 3: Config security, extended secret redaction, MCP JSON-RPC 2.0, integration revert & CLI."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from quota_router import daemon
from quota_router.cli import build_parser
from quota_router.config import load_config_from_dict
from quota_router.credentials import CredentialRef, redact_secrets
from quota_router.daemon import check_readyz, start_daemon, stop_daemon
from quota_router.discovery import infer_probe_from_url
from quota_router.integrate import integrate_harness, revert_harness, run_harness
from quota_router.mcp_server import MCPServer
from quota_router.store import StateStore


class TestAuditMCPCLISecurity(unittest.TestCase):
    def test_non_loopback_rejects_blank_token_and_invalid_base_url(self) -> None:
        cfg = load_config_from_dict(
            {
                "server": {"host": "0.0.0.0", "port": 41580, "auth_token_env": "QROUTER_BLANK_TOK"},
                "pools": {"bad": {"display_name": "Bad", "probe": "metering", "base_url": "file:///etc/passwd"}},
            }
        )
        with patch.dict(os.environ, {"QROUTER_BLANK_TOK": "   "}, clear=False):
            errs = cfg.validate()
        self.assertTrue(any("Non-loopback" in e for e in errs))
        self.assertTrue(any("invalid base_url" in e for e in errs))

    def test_extended_secret_redaction_and_utf8_bom_env_file(self) -> None:
        samples = [
            ("x-api-key: oc_live_9876543210abcdef", "oc_live_9876543210abcdef"),
            ("token=tok_live_1234567890abcdef", "tok_live_1234567890abcdef"),
            ("sk-ant-api03-ABCDEF1234567890", "ABCDEF1234567890"),
            ("ghp_1234567890abcdef1234567890abcdef", "ghp_1234567890abcdef1234567890abcdef"),
        ]
        for text, secret in samples:
            self.assertNotIn(secret, redact_secrets(text))

        with tempfile.TemporaryDirectory() as td:
            ef = Path(td) / ".env"
            ef.write_bytes(b"\xef\xbb\xbfexport MY_BOM_KEY='bom_secret_val=123=='\n")
            os.environ.pop("MY_BOM_KEY", None)
            ref = CredentialRef(env="MY_BOM_KEY", env_file=str(ef))
            self.assertEqual(ref.resolve(), "bom_secret_val=123==")

    def test_mcp_jsonrpc_compliance_id0_notification_and_parse_errors(self) -> None:
        cfg = load_config_from_dict(
            {
                "pools": {
                    "manual_pool": {
                        "display_name": "Manual",
                        "probe": "manual",
                        "protocols": [],
                        "control_plane_only": True,
                        "models": {"m": "m"},
                    }
                },
                "tiers": {"heavy": {"sticky": True, "candidates": [{"pool": "manual_pool", "model": "m"}]}},
            }
        )
        store = StateStore(":memory:")
        try:
            mcp = MCPServer(cfg, store)
            # Notification (no "id") -> None
            self.assertIsNone(mcp.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}))
            # id == 0 is a valid request ID and MUST produce a response
            resp0 = mcp.handle_request({"jsonrpc": "2.0", "id": 0, "method": "ping"})
            self.assertIsNotNone(resp0)
            self.assertEqual(resp0["id"], 0)
            # Non-dict JSON -> -32600
            bad_req = mcp.handle_request([1, 2, 3])
            self.assertEqual(bad_req["error"]["code"], -32600)
            # Unknown method -> -32601
            unk = mcp.handle_request({"jsonrpc": "2.0", "id": 9, "method": "no/such"})
            self.assertEqual(unk["error"]["code"], -32601)
            # Missing pool_id -> isError=True (not raw KeyError)
            miss = mcp.handle_request(
                {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "report_pool_event", "arguments": {}}}
            )
            self.assertTrue(miss["result"]["isError"])

            # serve_stdio: blank lines ignored, invalid JSON emits -32700, subsequent valid ping succeeds
            stdin = io.StringIO('\n{not-json\n{"jsonrpc":"2.0","id":7,"method":"ping"}\n')
            stdout = io.StringIO()
            mcp.serve_stdio(stdin=stdin, stdout=stdout)
            lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
            self.assertEqual(lines[0]["error"]["code"], -32700)
            self.assertEqual(lines[1]["id"], 7)
        finally:
            store.close()

    def test_first_apply_when_target_absent_reverts_cleanly_and_is_idempotent(self) -> None:
        cfg = load_config_from_dict({"server": {"host": "127.0.0.1", "port": 41580}})
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            bak_dir = home / "backups"
            target = home / ".codex" / "config.toml"
            self.assertFalse(target.exists())

            # First apply creates file
            res1 = integrate_harness("codex", cfg, apply=True, home_dir=home, backup_dir=bak_dir)
            self.assertTrue(res1["applied"])
            self.assertTrue(target.is_file())

            # Re-apply does not duplicate managed block
            integrate_harness("codex", cfg, apply=True, home_dir=home, backup_dir=bak_dir)
            text = target.read_text(encoding="utf-8")
            self.assertEqual(text.count("[model_providers.quota-router]"), 1)

            # Revert removes newly created file when it did not exist before first apply
            # (Test fresh harness where target did not exist on latest apply)
            target_h = home / ".hermes" / "profiles" / "quota-router" / "config.yaml"
            integrate_harness("hermes", cfg, apply=True, home_dir=home, backup_dir=bak_dir)
            self.assertTrue(target_h.is_file())
            ok, msg = revert_harness("hermes", backup_dir=bak_dir)
            self.assertTrue(ok, msg)
            self.assertFalse(target_h.exists())

    def test_run_harness_rejects_unsafe_tier_and_missing_binary_returns_127(self) -> None:
        cfg = load_config_from_dict({"server": {"host": "127.0.0.1", "port": 41580}})
        self.assertEqual(run_harness("codex", [], cfg, tier='long" -c evil=1', auto_start=False), 2)
        with patch("quota_router.integrate.check_readyz", return_value={"ready": True}):
            rc = run_harness("definitely-missing-harness-bin-xyz", [], cfg, tier="long", auto_start=False)
            self.assertEqual(rc, 127)

    def test_repo_docs_contain_no_real_secrets(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        for rel in ("README.md", "README.zh-CN.md", "config.example.toml", "skills/quota-router/SKILL.md"):
            content = (repo / rel).read_text(encoding="utf-8")
            self.assertEqual(redact_secrets(content), content, f"Possible secret leaked in {rel}")

    def test_global_and_subcommand_config_flag_both_parse(self) -> None:
        # Regression: `serve --config X` used to fail with "unrecognized arguments" because -c existed only
        # on the top-level parser. Both positions must populate args.config without clobbering each other.
        parser = build_parser()
        for cmd in ("serve", "mcp"):
            top = parser.parse_args(["--config", "/tmp/a.toml", cmd])
            sub = parser.parse_args([cmd, "--config", "/tmp/a.toml"])
            self.assertEqual(top.config, "/tmp/a.toml", cmd)
            self.assertEqual(sub.config, "/tmp/a.toml", cmd)
        # Unlike the top-level default None, the subcommand copy must not reset an earlier top-level value.
        self.assertEqual(parser.parse_args(["-c", "/tmp/a.toml", "serve"]).config, "/tmp/a.toml")
        self.assertIsNone(parser.parse_args(["serve"]).config)

    def test_run_harness_passthrough_dash_c_is_not_eaten_as_config(self) -> None:
        # `run` forwards unknown flags to the harness via REMAINDER; adding -c to every subparser must not
        # capture a harness's own `-c key=value` override.
        ns = build_parser().parse_args(["run", "codex", "-c", "model=x"])
        self.assertIsNone(ns.config)
        self.assertEqual(ns.extra_args, ["-c", "model=x"])

    def test_daemon_and_integrations_emit_config_before_subcommand(self) -> None:
        cfg_path = "/tmp/a.toml"
        plist = daemon.generate_launchd_plist(config_path=cfg_path, python_bin="/usr/bin/python3")
        self.assertLess(plist.index("<string>--config</string>"), plist.index("<string>serve</string>"))

        cfg = load_config_from_dict({"server": {"host": "127.0.0.1", "port": 41580}})
        cfg.config_path = cfg_path
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            res = integrate_harness("codex", cfg, apply=False, home_dir=home, backup_dir=home / "bak")
            self.assertIn('args = ["-m", "quota_router", "--config", "/tmp/a.toml", "mcp"]', res["preview"])
            agy = integrate_harness("agy", cfg, apply=False, home_dir=home, backup_dir=home / "bak")
            self.assertEqual(
                agy["mcp_config_snippet"]["mcpServers"]["quota-router"]["args"],
                ["-m", "quota_router", "--config", cfg_path, "mcp"],
            )

    def test_start_stop_daemon_lifecycle_on_ephemeral_port(self) -> None:
        # Real subprocess: start_daemon must return ready, /readyz must answer 200, and stop_daemon must stop it.
        import socket

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_file = root / "config.toml"
            cfg_file.write_text(
                f'[server]\nhost = "127.0.0.1"\nport = {port}\n'
                f'state_db = "{root / "state.db"}"\naudit_log = "{root / "audit.jsonl"}"\n',
                encoding="utf-8",
            )
            pid_file = root / "proxy.pid"
            log_file = root / "proxy.log"
            ok, msg = start_daemon(
                config_path=str(cfg_file),
                host="127.0.0.1",
                port=port,
                pid_file=pid_file,
                log_file=log_file,
                wait_seconds=15,
            )
            try:
                self.assertTrue(ok, msg)
                self.assertTrue(pid_file.is_file())
                ready = check_readyz("127.0.0.1", port, timeout=2.0)
                self.assertIsNotNone(ready)
                self.assertTrue((ready or {}).get("ready"))
            finally:
                stopped, stop_msg = stop_daemon(pid_file)
            self.assertTrue(stopped, stop_msg)
            self.assertFalse(pid_file.exists())
            self.assertIsNone(check_readyz("127.0.0.1", port, timeout=0.5))

    def test_infer_probe_word_boundary_for_ark(self) -> None:
        # Substring "ark" must not match "spark"/"dark"/"benchmark"; real Volcengine Ark hosts/env names must match.
        self.assertEqual(infer_probe_from_url("https://api.spark.example.com/v1"), "metering")
        self.assertEqual(infer_probe_from_url("https://api.dark.example.com/v1"), "metering")
        self.assertEqual(infer_probe_from_url("https://api.benchmark.example.com/v1"), "metering")
        self.assertEqual(infer_probe_from_url("https://ark.cn-beijing.volces.com/api/v3"), "volcengine_ark")
        self.assertEqual(infer_probe_from_url("https://ark.cn-beijing.volces.com/api/plan/v3"), "volcengine_ark")
        self.assertEqual(infer_probe_from_url("https://api.example.com/v3", "ARK_API_KEY"), "volcengine_ark")

    def test_check_readyz_brackets_ipv6_literal(self) -> None:
        # IPv6 hosts must be bracketed in the URL, or urlopen builds an invalid authority.
        with patch("quota_router.daemon.urllib.request.urlopen", side_effect=OSError("refused")) as mocked:
            self.assertIsNone(check_readyz("::1", 41580, timeout=0.1))
        self.assertEqual(mocked.call_args.args[0], "http://[::1]:41580/readyz")
        with patch("quota_router.daemon.urllib.request.urlopen", side_effect=OSError("refused")) as mocked:
            check_readyz("127.0.0.1", 41580, timeout=0.1)
        self.assertEqual(mocked.call_args.args[0], "http://127.0.0.1:41580/readyz")

    def test_stop_daemon_timeout_keeps_pid_file(self) -> None:
        # A process that survives SIGTERM must not be reported as stopped, and the pid file must be kept so
        # the next `qrouter stop` can still find and retry it.
        import subprocess
        import sys

        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import signal,sys,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "print('ready', flush=True); time.sleep(60)",
            ],
            stdout=subprocess.PIPE,
        )
        try:
            # Wait for the child to install its SIG_IGN handler; signalling earlier would kill it outright.
            assert child.stdout is not None
            self.assertEqual(child.stdout.readline().strip(), b"ready")
            with tempfile.TemporaryDirectory() as td:
                pid_file = Path(td) / "proxy.pid"
                pid_file.write_text(f"{child.pid}\n", encoding="utf-8")
                ok, msg = stop_daemon(pid_file)
                self.assertFalse(ok)
                self.assertEqual(msg, f"Proxy (pid={child.pid}) did not exit within timeout.")
                self.assertTrue(pid_file.is_file())
        finally:
            child.kill()
            child.wait()

    def test_bundled_assets_match_repo_root_byte_for_byte(self) -> None:
        # Installed wheels only ship data/bundled/, so every bundled copy must stay identical to its source.
        repo = Path(__file__).resolve().parents[1]
        bundled = repo / "src" / "quota_router" / "data" / "bundled"
        files = sorted(p.relative_to(bundled).as_posix() for p in bundled.rglob("*") if p.is_file())
        self.assertTrue(files, "bundled assets directory is empty")
        for rel in files:
            root_src = repo / rel
            self.assertTrue(root_src.is_file(), f"no repo counterpart for bundled asset {rel}")
            self.assertEqual(
                (bundled / rel).read_bytes(), root_src.read_bytes(), f"bundled {rel} drifted from repo root"
            )


if __name__ == "__main__":
    unittest.main()
