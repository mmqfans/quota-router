"""Audit test suite 1: Proxy, Protocol, Security, Dashboard XSS & Daemon hardening."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
from email.message import Message
from pathlib import Path
from typing import Any
from unittest.mock import patch

from quota_router import daemon, dashboard
from quota_router.config import load_config_from_dict
from quota_router.pacing import PacingRouter
from quota_router.proxy import QuotaProxyHandler, QuotaProxyServer, extract_usage_tokens, parse_retry_after
from quota_router.store import StateStore


class FakeResp:
    def __init__(self, status: int, chunks: list[bytes], headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._chunks = list(chunks)
        self._headers = headers or {"Content-Type": "application/json"}

    def getheaders(self) -> list[tuple[str, str]]:
        return list(self._headers.items())

    def read(self) -> bytes:
        out = b"".join(self._chunks)
        self._chunks.clear()
        return out

    def read1(self, n: int = -1) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""


class FakeConn:
    queue: dict[int, list[FakeResp | Exception]] = {}
    calls: list[dict[str, Any]] = []

    def __init__(self, host: str, port: int, timeout: float = 60.0) -> None:
        self.port = port
        self._resp: FakeResp | None = None

    def request(self, method: str, path: str, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
        self.calls.append({"port": self.port, "path": path, "headers": dict(headers or {}), "body": json.loads(body.decode()) if body else None})
        nxt = self.queue[self.port].pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        self._resp = nxt

    def getresponse(self) -> FakeResp:
        assert self._resp is not None
        return self._resp

    def close(self) -> None:
        return


class InMemServer:
    def __init__(self, cfg: Any, store: StateStore, router: PacingRouter, draining: bool = False) -> None:
        self.config = cfg
        self.store = store
        self.router = router
        self.started_at = "2026-11-30T00:00:00+00:00"
        self.draining = draining

    def build_status_payload(self) -> dict[str, Any]:
        return QuotaProxyServer.build_status_payload(self)  # type: ignore[arg-type]

    def build_models_payload(self) -> dict[str, Any]:
        return QuotaProxyServer.build_models_payload(self)  # type: ignore[arg-type]


def _call(srv: InMemServer, method: str, path: str, raw_body: bytes = b"", headers: dict[str, str] | None = None, auto_cl: bool = True) -> tuple[int, dict[str, str], bytes]:
    msg = Message()
    hdrs = dict(headers or {})
    if method == "POST" and auto_cl and "Content-Length" not in hdrs:
        hdrs["Content-Length"] = str(len(raw_body))
    for k, v in hdrs.items():
        msg[k] = v

    h = QuotaProxyHandler.__new__(QuotaProxyHandler)
    h.server = srv  # type: ignore[assignment]
    h.path = path
    h.command = method
    h.request_version = "HTTP/1.1"
    h.requestline = f"{method} {path} HTTP/1.1"
    h.headers = msg
    h.rfile = io.BytesIO(raw_body)
    h.wfile = io.BytesIO()
    h.close_connection = False
    if method == "GET":
        h.do_GET()
    else:
        h.do_POST()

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


class TestAuditProxyProtocol(unittest.TestCase):
    def setUp(self) -> None:
        FakeConn.queue = {}
        FakeConn.calls = []
        self.cfg = load_config_from_dict(
            {
                "server": {"host": "127.0.0.1", "port": 41580, "max_body_bytes": 1024, "max_failover_attempts": 2},
                "pools": {
                    "p1": {
                        "display_name": "P1",
                        "probe": "metering",
                        "protocols": ["chat_completions", "responses", "messages"],
                        "base_url": "http://localhost:19101/v1",
                        "models": {"m": "p1/m"},
                    },
                    "p2": {
                        "display_name": "P2",
                        "probe": "metering",
                        "protocols": ["chat_completions", "responses", "messages"],
                        "base_url": "http://localhost:19102/v1",
                        "models": {"m": "p2/m"},
                    },
                },
                "tiers": {
                    "fast": {
                        "sticky": False,
                        "candidates": [
                            {"pool": "p1", "model": "m", "priority": 12},
                            {"pool": "p2", "model": "m", "priority": 8},
                        ],
                    }
                },
            }
        )
        self.store = StateStore(":memory:")
        self.router = PacingRouter(self.cfg, self.store)
        self.srv = InMemServer(self.cfg, self.store, self.router)

    def tearDown(self) -> None:
        self.store.close()

    def test_readyz_draining_returns_503(self) -> None:
        self.srv.draining = True
        code, _, body = _call(self.srv, "GET", "/readyz")
        self.assertEqual(code, 503)
        self.assertFalse(json.loads(body)["ready"])

    def test_malformed_and_oversized_content_length(self) -> None:
        code, _, _ = _call(self.srv, "POST", "/v1/chat/completions", b'{"model":"auto:fast"}', {"Content-Length": "abc"}, auto_cl=False)
        self.assertEqual(code, 400)

        code_big, _, _ = _call(self.srv, "POST", "/v1/chat/completions", b"x" * 2048, {"Content-Length": "2048"}, auto_cl=False)
        self.assertEqual(code_big, 413)

        code_te, _, _ = _call(self.srv, "POST", "/v1/chat/completions", b"{}", {"Transfer-Encoding": "chunked", "Content-Length": "2"}, auto_cl=False)
        self.assertEqual(code_te, 400)

    def test_auth_token_enforced_on_status_dashboard_and_post(self) -> None:
        self.cfg.server.auth_token_env = "QROUTER_AUDIT_TOK"
        with patch.dict(os.environ, {"QROUTER_AUDIT_TOK": "topsecret123"}, clear=False):
            for path in ("/_status", "/_dashboard", "/v1/models"):
                c_unauth, _, _ = _call(self.srv, "GET", path)
                self.assertEqual(c_unauth, 401, f"{path} must require auth")
                c_ok, _, _ = _call(self.srv, "GET", path, headers={"Authorization": "bearer topsecret123"})
                self.assertEqual(c_ok, 200, f"{path} should accept case-insensitive bearer token")

        # Fail-closed when auth_token_env is configured but unset
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("QROUTER_AUDIT_TOK", None)
            c_fail, _, _ = _call(self.srv, "GET", "/_status")
            self.assertEqual(c_fail, 401)

    def test_dashboard_uses_safe_dom_and_security_headers(self) -> None:
        self.assertNotIn("innerHTML", dashboard.DASHBOARD_HTML)
        code, hdrs, _ = _call(self.srv, "GET", "/_dashboard")
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        csp = hdrs.get("content-security-policy", "")
        self.assertIn("frame-ancestors 'self'", csp)
        self.assertNotIn("*", csp.split("frame-ancestors", 1)[1].replace(":*", ""))

    def test_internal_and_dynamic_hop_headers_stripped(self) -> None:
        FakeConn.queue[19101] = [FakeResp(200, [b'{"model":"p1/m"}'])]
        with patch("quota_router.proxy.http.client.HTTPConnection", FakeConn):
            code, _, _ = _call(
                self.srv,
                "POST",
                "/v1/messages",
                json.dumps({"model": "auto:fast", "messages": [{"role": "user", "content": "hi"}]}).encode(),
                headers={
                    "X-Quota-Tier": "fast",
                    "X-Model-Override": "m",
                    "X-Pool-Override": "p1",
                    "Connection": "X-Custom-Hop",
                    "X-Custom-Hop": "drop-me",
                    "Accept-Encoding": "gzip, br",
                },
            )
        self.assertEqual(code, 200)
        sent = {k.lower(): v for k, v in FakeConn.calls[-1]["headers"].items()}
        for forbidden in ("x-quota-tier", "x-model-override", "x-pool-override", "x-custom-hop"):
            self.assertNotIn(forbidden, sent)
        self.assertEqual(sent.get("accept-encoding"), "identity")

    def test_anthropic_split_sse_usage_merges_input_and_output_tokens(self) -> None:
        sse = (
            b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":123}}}\n\n'
            + (b'data: {"type":"content_block_delta","delta":{"text":"' + b"a" * 300 + b'"}}\n\n') * 40
            + b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":45}}\n\n'
        )
        FakeConn.queue[19101] = [FakeResp(200, [sse[:1000], sse[1000:]], {"Content-Type": "text/event-stream"})]
        with patch("quota_router.proxy.http.client.HTTPConnection", FakeConn):
            code, _, _ = _call(
                self.srv,
                "POST",
                "/v1/messages",
                json.dumps({"model": "auto:fast", "stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode(),
            )
        self.assertEqual(code, 200)
        usage = self.store.get_window_token_usage("p1", 3600)
        self.assertEqual(usage["prompt_tokens"], 123)
        self.assertEqual(usage["completion_tokens"], 45)

    def test_all_pools_exhausted_returns_503_with_retry_after(self) -> None:
        self.store.set_cooldown("p1", "m", 120, "429")
        self.store.set_cooldown("p2", "m", 60, "429")
        code, hdrs, _ = _call(self.srv, "POST", "/v1/chat/completions", b'{"model":"auto:fast"}')
        self.assertEqual(code, 503)
        self.assertIn("retry-after", hdrs)

    def test_parse_retry_after_http_date_and_clamping(self) -> None:
        self.assertEqual(parse_retry_after({"Retry-After": "999999"}, 30.0), 3600.0)
        self.assertGreaterEqual(parse_retry_after({"Retry-After": "Wed, 21 Oct 2099 07:28:00 GMT"}, 30.0), 1.0)
        self.assertEqual(extract_usage_tokens(b'data: {"message":{"usage":{"input_tokens":7}}}\ndata: {"usage":{"output_tokens":9}}\n'), (7, 9))

    def test_daemon_plist_xml_escaping_and_pid_guard(self) -> None:
        plist_xml = daemon.generate_launchd_plist(config_path="/tmp/a&b<c>/config.toml", python_bin="/usr/bin/python3")
        parsed = ET.fromstring(plist_xml)
        self.assertEqual(parsed.tag, "plist")
        self.assertIn("/tmp/a&amp;b&lt;c&gt;/config.toml", plist_xml)

        with tempfile.TemporaryDirectory() as td:
            pid_file = Path(td) / "proxy.pid"
            pid_file.write_text("0\n", encoding="utf-8")
            self.assertIsNone(daemon.read_pid(pid_file))
            pid_file.write_text("-1\n", encoding="utf-8")
            self.assertIsNone(daemon.read_pid(pid_file))

    def test_keep_alive_post_refresh_drains_body_before_next_get(self) -> None:
        import http.client
        import threading
        from quota_router.proxy import QuotaProxyServer

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "keepalive.db"
            cfg = load_config_from_dict(
                {
                    "server": {"host": "127.0.0.1", "port": 0, "state_db": str(db_path)},
                    "pools": {"m1": {"control_plane_only": True, "probe": "manual"}},
                }
            )
            store = StateStore(str(db_path))
            router = PacingRouter(cfg, store)
            srv = QuotaProxyServer(cfg, store, router)
            host, port = srv.server_address
            cfg.server.port = port
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            conn = http.client.HTTPConnection(host, port, timeout=5)
            try:
                conn.request(
                    "POST",
                    "/_api/refresh",
                    body=b"{}",
                    headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"},
                )
                r1 = conn.getresponse()
                b1 = r1.read()
                self.assertEqual(r1.status, 200)
                self.assertTrue(json.loads(b1.decode("utf-8"))["ok"])

                # Reusing the same keep-alive connection must NOT fail with HTTP 501 ('{}GET')
                conn.request("GET", "/_status")
                r2 = conn.getresponse()
                b2 = r2.read()
                self.assertEqual(r2.status, 200)
                self.assertIn("pools", json.loads(b2.decode("utf-8")))
            finally:
                conn.close()
                srv.shutdown()
                srv.server_close()
                store.close()


if __name__ == "__main__":
    unittest.main()
