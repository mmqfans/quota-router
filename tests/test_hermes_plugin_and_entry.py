"""Tests for Hermes unified plugin (Agent + Desktop), qrouter ui, MCP get_console_url, and safe iframe CSP."""

from __future__ import annotations

import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from quota_router.cli import main as cli_main
from quota_router.config import PoolConfig, RouterConfig, ServerConfig, TierCandidate, TierConfig
from quota_router.integrate import integrate_harness
from quota_router.mcp_server import MCPServer
from quota_router.pacing import PacingRouter
from quota_router.probes import create_default_registry
from quota_router.probes.base import ProbeScheduler
from quota_router.proxy import QuotaProxyHandler
from quota_router.store import StateStore

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeServer:
    def __init__(self, cfg: RouterConfig, store: StateStore) -> None:
        self.config = cfg
        self.store = store
        self.router = PacingRouter(cfg, store)
        self.scheduler = ProbeScheduler(cfg, store, create_default_registry())
        self.started_at = "2026-11-30T00:00:00Z"
        self.draining = False

    def build_status_payload(self):
        return {"pools": {}, "tiers": list(self.config.tiers.keys())}


def _dispatch_get(server: _FakeServer, path: str) -> tuple[int, dict[str, str], bytes]:
    raw_req = f"GET {path} HTTP/1.1\r\nHost: localhost:41580\r\n\r\n".encode("utf-8")

    class _FakeSocket:
        def __init__(self, data: bytes) -> None:
            self._r = io.BytesIO(data)
            self._w = io.BytesIO()

        def makefile(self, mode: str, *args, **kwargs):
            return self._r if "r" in mode else self._w

        def sendall(self, data: bytes) -> None:
            self._w.write(data)

        def close(self) -> None:
            pass

    sock = _FakeSocket(raw_req)
    QuotaProxyHandler(sock, ("127.0.0.1", 55555), server)
    raw_resp = sock._w.getvalue()
    head, _, body = raw_resp.partition(b"\r\n\r\n")
    lines = head.decode("utf-8", errors="replace").split("\r\n")
    status = int(lines[0].split(" ")[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status, headers, body


class HermesPluginAndEntryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "state.db"
        self.cfg_path = Path(self.tmp.name) / "config.toml"
        self.cfg = RouterConfig(
            config_path=str(self.cfg_path),
            server=ServerConfig(host="127.0.0.1", port=41580, state_db=str(self.db_path)),
            pools={
                "p1": PoolConfig(
                    pool_id="p1",
                    display_name="Pool 1",
                    probe="manual",
                    base_url="https://api.example.com/v1",
                    models={"fast-model": "fast-model"},
                )
            },
            tiers={"fast": TierConfig(name="fast", candidates=[TierCandidate(pool="p1", model="fast-model")])},
        )
        self.store = StateStore(self.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_hermes_plugin_files_and_register(self) -> None:
        yaml_path = REPO_ROOT / "plugin.yaml"
        py_path = REPO_ROOT / "__init__.py"
        js_path = REPO_ROOT / "desktop" / "plugin.js"
        self.assertTrue(yaml_path.is_file())
        self.assertTrue(py_path.is_file())
        self.assertTrue(js_path.is_file())

        yaml_text = yaml_path.read_text(encoding="utf-8")
        self.assertIn("name: quota-router", yaml_text)
        self.assertIn("quota-console", yaml_text)

        js_text = js_path.read_text(encoding="utf-8")
        for token in (
            "SIDEBAR_NAV_AREA",
            "ROUTES_AREA",
            "STATUSBAR_AREAS",
            "PALETTE_AREA",
            "registerSettingsPage",
            "/_dashboard",
        ):
            self.assertIn(token, js_text)

        # Dynamically import root __init__.py as Hermes plugin loader does
        spec = importlib.util.spec_from_file_location("quota_router_hermes_plugin", py_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        registered_skills = {}
        registered_commands = {}

        class _FakeCtx:
            def register_skill(self, name, path):
                registered_skills[name] = path

            def register_command(self, name, fn, description="", args_hint=""):
                registered_commands[name] = fn

        mod.register(_FakeCtx())
        self.assertIn("quota-router", registered_skills)
        self.assertIn("quota-console", registered_commands)
        self.assertIn("quota-status", registered_commands)

        with mock.patch.object(mod, "_fetch_json", return_value={"ready": True}):
            out = registered_commands["quota-console"]("")
            self.assertIn("/_dashboard", out)
            self.assertIn("online", out)

    def test_dashboard_csp_allows_local_desktop_embedding_and_readyz_cors(self) -> None:
        srv = _FakeServer(self.cfg, self.store)
        st, hdrs, _ = _dispatch_get(srv, "/readyz")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("access-control-allow-origin"), "*")

        st2, hdrs2, _ = _dispatch_get(srv, "/_dashboard")
        self.assertEqual(st2, 200)
        self.assertNotIn("x-frame-options", hdrs2)
        csp = hdrs2.get("content-security-policy", "")
        self.assertIn("frame-ancestors", csp)
        self.assertIn("http://localhost:*", csp)
        self.assertIn("app:", csp)
        self.assertIn("hermes:", csp)

    def test_mcp_get_console_url_and_status_url(self) -> None:
        mcp = MCPServer(self.cfg, self.store)
        with mock.patch("quota_router.mcp_server.check_readyz", return_value=True):
            resp = mcp.handle_request(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_console_url", "arguments": {}}}
            )
            assert resp is not None
            payload = json.loads(resp["result"]["content"][0]["text"])
            self.assertEqual(payload["console_url"], "http://localhost:41580/_dashboard")
            self.assertTrue(payload["ready"])
            self.assertEqual(payload["cli_open_command"], "qrouter ui")

            resp2 = mcp.handle_request(
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_quota_status", "arguments": {}}}
            )
            assert resp2 is not None
            payload2 = json.loads(resp2["result"]["content"][0]["text"])
            self.assertEqual(payload2["console_url"], "http://localhost:41580/_dashboard")

    def test_cli_ui_command_prints_url(self) -> None:
        self.cfg_path.write_text('[server]\nhost = "127.0.0.1"\nport = 41580\n', encoding="utf-8")
        buf = io.StringIO()
        with (
            mock.patch("quota_router.cli.check_readyz", return_value=True),
            mock.patch("sys.stdout", buf),
        ):
            rc = cli_main(["-c", str(self.cfg_path), "ui", "--no-start", "--no-browser"])
        self.assertEqual(rc, 0)
        self.assertIn("http://localhost:41580/_dashboard", buf.getvalue())

    def test_integrate_hermes_installs_unified_plugin(self) -> None:
        fake_home = Path(self.tmp.name) / "home"
        fake_backup = Path(self.tmp.name) / "backups"
        res = integrate_harness("hermes", self.cfg, apply=True, home_dir=fake_home, backup_dir=fake_backup)
        self.assertTrue(res["applied"])
        plugin_dir = fake_home / ".hermes" / "plugins" / "quota-router"
        self.assertTrue((plugin_dir / "plugin.yaml").is_file())
        self.assertTrue((plugin_dir / "__init__.py").is_file())
        self.assertTrue((plugin_dir / "desktop" / "plugin.js").is_file())
        self.assertTrue((plugin_dir / "skills" / "quota-router" / "SKILL.md").is_file())

    def test_multi_harness_native_manifests_valid(self) -> None:
        mcp = json.loads((REPO_ROOT / ".mcp.json").read_text(encoding="utf-8"))
        self.assertIn("quota-router", mcp["mcpServers"])

        gem = json.loads((REPO_ROOT / "gemini-extension.json").read_text(encoding="utf-8"))
        self.assertEqual(gem["name"], "quota-router")
        self.assertEqual(gem["contextFileName"], "AGENTS.md")
        self.assertIn("quota-router", gem["mcpServers"])

        oc = json.loads((REPO_ROOT / "opencode.json").read_text(encoding="utf-8"))
        self.assertIn("quota-router", oc["mcp"])

        pj = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(pj["name"], "quota-router")

        self.assertTrue((REPO_ROOT / "AGENTS.md").is_file())
        for cmd in ("quota-console.toml", "quota-status.toml", "quota-route.toml"):
            p = REPO_ROOT / "commands" / cmd
            self.assertTrue(p.is_file(), f"Missing {p}")
            txt = p.read_text(encoding="utf-8")
            self.assertIn("description =", txt)
            self.assertIn("prompt =", txt)


if __name__ == "__main__":
    unittest.main()
