"""Tests for QuotaProxyHandler & proxy helpers (passthrough, SSE, pre-first-byte failover, 1261 normalization)."""

from __future__ import annotations

import io
import json
import unittest
from email.message import Message
from typing import Any
from unittest.mock import patch

from quota_router.config import load_config_from_dict
from quota_router.models import QuotaSnapshot, WindowQuota
from quota_router.pacing import PacingRouter
from quota_router.proxy import (
    QuotaProxyHandler,
    QuotaProxyServer,
    apply_error_normalization,
    extract_usage_tokens,
    feedback_ratelimit_headers,
    parse_retry_after,
)
from quota_router.store import StateStore


class FakeUpstreamResponse:
    def __init__(self, status: int, body_chunks: list[bytes], headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._chunks = list(body_chunks)
        self._headers = headers or {"Content-Type": "application/json"}

    def getheaders(self) -> list[tuple[str, str]]:
        return list(self._headers.items())

    def read(self) -> bytes:
        data = b"".join(self._chunks)
        self._chunks.clear()
        return data

    def read1(self, n: int = -1) -> bytes:
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


class FakeUpstreamConnection:
    registry: dict[int, list[FakeUpstreamResponse]] = {}
    recorded_calls: list[dict[str, Any]] = []

    def __init__(self, host: str, port: int, timeout: float = 60.0) -> None:
        self.host = host
        self.port = port
        self._resp: FakeUpstreamResponse | None = None

    def request(self, method: str, path: str, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
        self.recorded_calls.append(
            {
                "port": self.port,
                "method": method,
                "path": path,
                "body": json.loads(body.decode("utf-8")) if body else None,
                "headers": dict(headers or {}),
            }
        )
        queue = self.registry.get(self.port, [])
        self._resp = queue.pop(0)

    def getresponse(self) -> FakeUpstreamResponse:
        assert self._resp is not None
        return self._resp

    def close(self) -> None:
        return


class InMemoryServer:
    """Lightweight stand-in for QuotaProxyServer without binding a TCP socket."""

    def __init__(self, cfg: Any, store: StateStore, router: PacingRouter) -> None:
        self.config = cfg
        self.store = store
        self.router = router
        self.started_at = "2026-11-30T00:00:00+00:00"
        self.draining = False

    def build_status_payload(self) -> dict[str, Any]:
        return QuotaProxyServer.build_status_payload(self)  # type: ignore[arg-type]

    def build_models_payload(self) -> dict[str, Any]:
        return QuotaProxyServer.build_models_payload(self)  # type: ignore[arg-type]


def _dispatch_handler(
    server: InMemoryServer,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    raw_body = json.dumps(payload).encode("utf-8") if payload is not None else b""
    hdrs = Message()
    if payload is not None:
        hdrs["Content-Type"] = "application/json"
        hdrs["Content-Length"] = str(len(raw_body))
    for k, v in (extra_headers or {}).items():
        hdrs[k] = v

    handler = QuotaProxyHandler.__new__(QuotaProxyHandler)
    handler.server = server  # type: ignore[assignment]
    handler.path = path
    handler.command = method
    handler.request_version = "HTTP/1.1"
    handler.requestline = f"{method} {path} HTTP/1.1"
    handler.headers = hdrs
    handler.rfile = io.BytesIO(raw_body)
    handler.wfile = io.BytesIO()
    handler.close_connection = False

    if method == "GET":
        handler.do_GET()
    else:
        handler.do_POST()

    raw_resp = handler.wfile.getvalue()
    head, _, body = raw_resp.partition(b"\r\n\r\n")
    lines = head.decode("utf-8", errors="ignore").split("\r\n")
    status_code = int(lines[0].split(" ")[1])
    resp_headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            resp_headers[k.strip().lower()] = v.strip()
    return status_code, resp_headers, body


class TestProxyHelpersAndHandler(unittest.TestCase):
    def setUp(self) -> None:
        FakeUpstreamConnection.registry = {}
        FakeUpstreamConnection.recorded_calls = []
        self.cfg = load_config_from_dict(
            {
                "server": {"host": "127.0.0.1", "port": 41580, "max_failover_attempts": 2},
                "error_normalizations": [
                    {
                        "match_status": 400,
                        "match_substring": "1261",
                        "rewrite_code": "context_length_exceeded",
                        "rewrite_message": "Normalized 1261 overflow",
                    }
                ],
                "pools": {
                    "primary": {
                        "display_name": "Primary",
                        "probe": "metering",
                        "protocols": ["chat_completions", "responses"],
                        "base_url": "http://localhost:19001/v1",
                        "models": {"ds": "primary/ds-v4"},
                    },
                    "backup": {
                        "display_name": "Backup",
                        "probe": "metering",
                        "protocols": ["chat_completions", "responses"],
                        "base_url": "http://localhost:19002/v1",
                        "models": {"ds": "backup/ds-v4"},
                    },
                },
                "tiers": {
                    "fast": {
                        "sticky": False,
                        "candidates": [
                            {"pool": "primary", "model": "ds", "priority": 12},
                            {"pool": "backup", "model": "ds", "priority": 8},
                        ],
                    }
                },
            }
        )
        self.store = StateStore(":memory:")
        self.router = PacingRouter(self.cfg, self.store)
        self.srv = InMemoryServer(self.cfg, self.store, self.router)

    def tearDown(self) -> None:
        self.store.close()

    def test_helper_functions(self) -> None:
        self.assertEqual(parse_retry_after({"Retry-After": "45"}, 90.0), 45.0)
        self.assertEqual(parse_retry_after({}, 90.0), 90.0)

        p, c = extract_usage_tokens(b'{"usage":{"prompt_tokens":12,"completion_tokens":8}}')
        self.assertEqual((p, c), (12, 8))

        p2, c2 = extract_usage_tokens(b'data: {"usage":{"input_tokens":30,"output_tokens":10}}\n\ndata: [DONE]\n\n')
        self.assertEqual((p2, c2), (30, 10))

        self.store.save_snapshot(QuotaSnapshot("primary", True, "api", windows={"five_hour": WindowQuota("five_hour", 10.0)}))
        feedback_ratelimit_headers(self.store, "primary", {"anthropic-ratelimit-unified-5h-utilization": "0.62"})
        self.assertAlmostEqual(self.store.get_snapshot("primary").windows["five_hour"].used_percent, 62.0)

        st, body, changed = apply_error_normalization(self.cfg, 400, b'{"error":{"code":"1261"}}')
        self.assertTrue(changed)
        self.assertEqual(st, 400)
        self.assertEqual(json.loads(body)["error"]["code"], "context_length_exceeded")

    def test_health_models_status_and_dashboard(self) -> None:
        code, _, body = _dispatch_handler(self.srv, "GET", "/readyz")
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)["ready"])

        code, _, body = _dispatch_handler(self.srv, "GET", "/v1/models")
        self.assertEqual(code, 200)
        ids = {m["id"] for m in json.loads(body)["data"]}
        self.assertIn("auto:fast", ids)
        self.assertIn("ds", ids)

        code, _, body = _dispatch_handler(self.srv, "GET", "/_dashboard")
        self.assertEqual(code, 200)
        self.assertIn(b"quota-router", body)

        code, _, body = _dispatch_handler(self.srv, "GET", "/_status")
        self.assertEqual(code, 200)
        self.assertIn("pools", json.loads(body))

    def test_chat_completions_passthrough_and_metering(self) -> None:
        FakeUpstreamConnection.registry[19001] = [
            FakeUpstreamResponse(
                200,
                [json.dumps({"model": "primary/ds-v4", "usage": {"prompt_tokens": 15, "completion_tokens": 5}}).encode()],
            )
        ]
        with patch("quota_router.proxy.http.client.HTTPConnection", FakeUpstreamConnection):
            code, hdrs, body = _dispatch_handler(
                self.srv, "POST", "/v1/chat/completions", {"model": "auto:fast", "messages": [{"role": "user", "content": "hi"}]}
            )
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("x-quota-router-pool"), "primary")
        self.assertEqual(json.loads(body)["model"], "primary/ds-v4")
        self.assertEqual(self.store.get_window_token_usage("primary", 3600)["total_tokens"], 20)

    def test_pre_first_byte_429_failover_to_backup(self) -> None:
        FakeUpstreamConnection.registry[19001] = [
            FakeUpstreamResponse(429, [b'{"error":"rate limited"}'], {"Content-Type": "application/json", "Retry-After": "60"})
        ]
        FakeUpstreamConnection.registry[19002] = [
            FakeUpstreamResponse(200, [json.dumps({"model": "backup/ds-v4", "usage": {"prompt_tokens": 5, "completion_tokens": 3}}).encode()])
        ]
        with patch("quota_router.proxy.http.client.HTTPConnection", FakeUpstreamConnection):
            code, hdrs, body = _dispatch_handler(
                self.srv, "POST", "/v1/chat/completions", {"model": "auto:fast", "messages": [{"role": "user", "content": "hi"}]}
            )
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("x-quota-router-pool"), "backup")
        self.assertGreater(self.store.get_cooldown_remaining("primary", "ds"), 0)

    def test_sse_streaming_and_empty_stream_failover(self) -> None:
        FakeUpstreamConnection.registry[19001] = [
            FakeUpstreamResponse(200, [], {"Content-Type": "text/event-stream"})
        ]
        FakeUpstreamConnection.registry[19002] = [
            FakeUpstreamResponse(
                200,
                [
                    b'data: {"model":"backup/ds-v4","choices":[{"delta":{"content":"ok"}}]}\n\n',
                    b'data: {"usage":{"prompt_tokens":9,"completion_tokens":4}}\n\ndata: [DONE]\n\n',
                ],
                {"Content-Type": "text/event-stream"},
            )
        ]
        with patch("quota_router.proxy.http.client.HTTPConnection", FakeUpstreamConnection):
            code, hdrs, body = _dispatch_handler(
                self.srv, "POST", "/v1/chat/completions", {"model": "auto:fast", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
            )
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("x-quota-router-pool"), "backup")
        self.assertIn(b"[DONE]", body)
        self.assertEqual(self.store.get_window_token_usage("backup", 3600)["total_tokens"], 13)

    def test_400_is_not_retried_and_1261_is_normalized(self) -> None:
        FakeUpstreamConnection.registry[19001] = [
            FakeUpstreamResponse(400, [b'{"error":{"code":"1261","message":"overflow"}}'])
        ]
        with patch("quota_router.proxy.http.client.HTTPConnection", FakeUpstreamConnection):
            code, _, body = _dispatch_handler(
                self.srv, "POST", "/v1/chat/completions", {"model": "auto:fast", "messages": [{"role": "user", "content": "huge"}]}
            )
        self.assertEqual(code, 400)
        self.assertEqual(json.loads(body)["error"]["code"], "context_length_exceeded")
        self.assertEqual(len(FakeUpstreamConnection.recorded_calls), 1)

    def test_responses_endpoint_supported(self) -> None:
        FakeUpstreamConnection.registry[19001] = [
            FakeUpstreamResponse(200, [json.dumps({"id": "resp_1", "model": "primary/ds-v4"}).encode()])
        ]
        with patch("quota_router.proxy.http.client.HTTPConnection", FakeUpstreamConnection):
            code, hdrs, _ = _dispatch_handler(self.srv, "POST", "/v1/responses", {"model": "auto:fast", "input": "hello"})
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("x-quota-router-pool"), "primary")
        self.assertEqual(FakeUpstreamConnection.recorded_calls[-1]["path"], "/v1/responses")


if __name__ == "__main__":
    unittest.main()
