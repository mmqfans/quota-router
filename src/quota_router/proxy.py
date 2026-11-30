"""Protocol-preserving multithreaded HTTP/1.1 streaming proxy with pre-first-byte failover and local console API."""

from __future__ import annotations

import email.utils
import hmac
import http.client
import http.server
import json
import os
import socketserver
import ssl
import time
import urllib.parse
from datetime import datetime, timezone
from typing import Any

from quota_router import __version__
from quota_router.config import PoolConfig, RouterConfig
from quota_router.config_writer import (
    apply_pool_delete,
    apply_pool_upsert,
    build_pool_from_payload,
    write_config_toml,
)
from quota_router.credentials import mask_secret, redact_secrets, resolve_credential
from quota_router.dashboard import DASHBOARD_HTML
from quota_router.discovery import detect_endpoint, discover_local_configs
from quota_router.models import CandidateScore, utc_now_iso
from quota_router.pacing import PacingRouter, derive_session_id
from quota_router.probes import create_default_registry
from quota_router.probes.base import ProbeScheduler
from quota_router.probes.manual import calibrate_manual_pool
from quota_router.store import StateStore

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "accept-encoding",
    "authorization",
    "x-api-key",
    "x-quota-tier",
    "x-model-override",
    "x-pool-override",
}

PROTOCOL_ENDPOINTS: dict[str, tuple[str, str]] = {
    "/v1/chat/completions": ("chat_completions", "/chat/completions"),
    "/chat/completions": ("chat_completions", "/chat/completions"),
    "/v1/responses": ("responses", "/responses"),
    "/responses": ("responses", "/responses"),
    "/v1/messages": ("messages", "/messages"),
    "/messages": ("messages", "/messages"),
}

RETRYABLE_STATUSES = {429, 500, 502, 503, 504, 529}
MAX_COOLDOWN_SECONDS = 3600.0


def parse_retry_after(headers: dict[str, str], default_seconds: float) -> float:
    lowered = {k.lower(): v for k, v in headers.items()}
    raw = lowered.get("retry-after")
    if raw:
        raw_s = raw.strip()
        try:
            return min(MAX_COOLDOWN_SECONDS, max(1.0, float(raw_s)))
        except ValueError:
            try:
                dt = email.utils.parsedate_to_datetime(raw_s)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                delta = (dt.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()
                return min(MAX_COOLDOWN_SECONDS, max(1.0, delta))
            except Exception:
                pass
    for key in ("x-ratelimit-reset-requests", "x-ratelimit-reset-tokens", "anthropic-ratelimit-unified-reset"):
        val = lowered.get(key)
        if not val:
            continue
        try:
            num = float(val.strip().rstrip("s"))
            if num > 1_000_000_000:
                return min(MAX_COOLDOWN_SECONDS, max(5.0, num - time.time()))
            return min(MAX_COOLDOWN_SECONDS, max(5.0, num))
        except ValueError:
            continue
    return min(MAX_COOLDOWN_SECONDS, max(1.0, default_seconds))


def feedback_ratelimit_headers(store: StateStore, pool_id: str, resp_headers: dict[str, str]) -> None:
    """Passively calibrate pool quota when upstream exposes unified rate-limit utilization headers."""
    lowered = {k.lower(): v for k, v in resp_headers.items()}
    fh_util = lowered.get("anthropic-ratelimit-unified-5h-utilization") or lowered.get("x-ratelimit-5h-utilization")
    wk_util = lowered.get("anthropic-ratelimit-unified-7d-utilization") or lowered.get("x-ratelimit-7d-utilization")
    if not fh_util and not wk_util:
        return
    snap = store.get_snapshot(pool_id)
    if snap is None:
        return
    updated = False
    if fh_util and "five_hour" in snap.windows:
        try:
            val = float(fh_util)
            snap.windows["five_hour"].used_percent = min(100.0, max(0.0, val * 100.0 if val <= 1.0 else val))
            updated = True
        except ValueError:
            pass
    if wk_util and "weekly" in snap.windows:
        try:
            val = float(wk_util)
            snap.windows["weekly"].used_percent = min(100.0, max(0.0, val * 100.0 if val <= 1.0 else val))
            updated = True
        except ValueError:
            pass
    if updated:
        snap.source = "header"
        store.save_snapshot(snap)


def extract_usage_tokens(raw_bytes: bytes) -> tuple[int, int]:
    """Extract and merge (prompt_tokens, completion_tokens) across JSON or split SSE events (e.g. Anthropic)."""
    if not raw_bytes:
        return 0, 0
    text = raw_bytes.decode("utf-8", errors="replace")
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            return _usage_from_obj(obj)
        except Exception:
            pass

    best_prompt = 0
    best_completion = 0
    for line in text.splitlines():
        s = line.strip()
        if not s.startswith("data:"):
            continue
        payload = s[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
            p, c = _usage_from_obj(obj)
            if p > best_prompt:
                best_prompt = p
            if c > best_completion:
                best_completion = c
        except Exception:
            continue
    return best_prompt, best_completion


def _usage_from_obj(obj: Any) -> tuple[int, int]:
    if not isinstance(obj, dict):
        return 0, 0
    usage = obj.get("usage")
    if not isinstance(usage, dict) and isinstance(obj.get("response"), dict):
        usage = obj["response"].get("usage")
    if not isinstance(usage, dict) and isinstance(obj.get("message"), dict):
        usage = obj["message"].get("usage")
    if not isinstance(usage, dict):
        return 0, 0
    prompt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    completion = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    return prompt, completion


def build_upstream_url(base_url: str, suffix: str) -> str:
    base = base_url.rstrip("/")
    if base.endswith(suffix):
        return base
    return f"{base}{suffix}"


def apply_error_normalization(
    config: RouterConfig,
    status_code: int,
    body_bytes: bytes,
) -> tuple[int, bytes, bool]:
    """Apply configured lightweight error normalization rules."""
    if not config.error_normalizations or status_code < 400:
        return status_code, body_bytes, False
    text = body_bytes.decode("utf-8", errors="replace")
    for rule in config.error_normalizations:
        if status_code == rule.match_status and rule.match_substring and rule.match_substring in text:
            normalized = {
                "error": {
                    "type": "invalid_request_error",
                    "code": rule.rewrite_code,
                    "message": rule.rewrite_message,
                }
            }
            return status_code, json.dumps(normalized, ensure_ascii=False).encode("utf-8"), True
    return status_code, body_bytes, False


class QuotaProxyServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        config: RouterConfig,
        store: StateStore,
        router: PacingRouter,
        scheduler: ProbeScheduler | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.router = router
        self.scheduler = scheduler or ProbeScheduler(config, store, create_default_registry())
        self.started_at = utc_now_iso()
        self.draining = False
        super().__init__((config.server.host, config.server.port), QuotaProxyHandler)

    def build_status_payload(self) -> dict[str, Any]:
        now_u = datetime.now(timezone.utc)
        snaps = self.store.get_all_snapshots()
        pools_out: dict[str, Any] = {}
        for pool_id, pool in self.config.pools.items():
            snap = snaps.get(pool_id)
            secret, cred_src = resolve_credential(pool.credential)
            pools_out[pool_id] = {
                "display_name": pool.display_name,
                "probe": pool.probe,
                "protocols": pool.protocols,
                "base_url": pool.base_url,
                "control_plane_only": pool.control_plane_only,
                "enabled": pool.enabled,
                "expires_at": pool.expires_at,
                "credential_ref": pool.credential.describe(),
                "credential_ready": True if pool.control_plane_only else bool(secret),
                "credential_hint": "control-plane" if pool.control_plane_only else f"{mask_secret(secret)} ({cred_src})",
                "models": pool.models,
                "burn_rate_5h_pct_per_hour": round(self.store.get_burn_rate(pool_id, "five_hour"), 3),
                "snapshot": snap.to_dict() if snap else None,
            }

        tier_recs: dict[str, Any] = {}
        for tname in self.config.tiers:
            dec = self.router.route(
                f"auto:{tname}",
                protocol="chat_completions",
                include_control_plane=True,
                now_utc=now_u,
            )
            tier_recs[tname] = dec.to_dict()

        return {
            "service": "quota-router",
            "version": __version__,
            "started_at": self.started_at,
            "now_utc": now_u.isoformat(timespec="seconds"),
            "pools": pools_out,
            "tiers": list(self.config.tiers.keys()),
            "tier_recommendations": tier_recs,
            "cooldowns": self.store.list_active_cooldowns(),
            "recent_events": self.store.get_recent_events(limit=30),
        }

    def build_models_payload(self) -> dict[str, Any]:
        now_ts = int(time.time())
        seen: set[str] = set()
        items: list[dict[str, Any]] = []

        def add(model_id: str, owned_by: str) -> None:
            if model_id in seen:
                return
            seen.add(model_id)
            items.append({"id": model_id, "object": "model", "created": now_ts, "owned_by": owned_by})

        add("auto", "quota-router")
        for tname in self.config.tiers:
            add(f"auto:{tname}", "quota-router")
        for pool in self.config.pools.values():
            if not pool.enabled or pool.control_plane_only:
                continue
            for canonical in pool.models:
                add(canonical, pool.pool_id)
        return {"object": "list", "data": items}


class QuotaProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    @property
    def srv(self) -> QuotaProxyServer:
        return self.server  # type: ignore[return-value]

    def _check_auth(self) -> bool:
        token_env = self.srv.config.server.auth_token_env
        if not token_env:
            return True
        expected = os.environ.get(token_env, "").strip()
        if not expected:
            self._send_json(401, {"error": {"type": "authentication_error", "message": "Proxy auth token env is unset"}})
            return False
        auth = (self.headers.get("Authorization") or "").strip()
        xkey = (self.headers.get("x-api-key") or "").strip()
        bearer_token = ""
        if auth.lower().startswith("bearer "):
            bearer_token = auth[7:].strip()
        if (bearer_token and hmac.compare_digest(bearer_token, expected)) or (
            xkey and hmac.compare_digest(xkey, expected)
        ):
            return True
        self._send_json(401, {"error": {"type": "authentication_error", "message": "Invalid proxy auth token"}})
        return False

    def _check_same_origin(self) -> bool:
        """CSRF guard for mutating /_api/* console endpoints: reject cross-origin browser requests."""
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        parsed = urllib.parse.urlsplit(origin)
        allowed_hosts = {"localhost", "127.0.0.1", "::1", self.srv.config.server.host}
        if parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() in allowed_hosts:
            return True
        self._send_json(403, {"error": {"type": "forbidden", "message": "Cross-origin request rejected"}})
        return False

    def _read_json_body(self) -> dict[str, Any] | None:
        if self.headers.get("Transfer-Encoding") and self.headers.get("Content-Length"):
            self._send_json(
                400,
                {"error": {"type": "invalid_request_error", "message": "Conflicting Transfer-Encoding and Content-Length"}},
            )
            return None
        cl_raw = self.headers.get("Content-Length")
        if cl_raw is None:
            self._send_json(400, {"error": {"type": "invalid_request_error", "message": "Missing Content-Length"}})
            return None
        try:
            raw_len = int(cl_raw.strip())
        except ValueError:
            self._send_json(400, {"error": {"type": "invalid_request_error", "message": "Invalid Content-Length header"}})
            return None
        if raw_len <= 0:
            self._send_json(400, {"error": {"type": "invalid_request_error", "message": "Empty request body"}})
            return None
        if raw_len > self.srv.config.server.max_body_bytes:
            self._send_json(413, {"error": {"type": "invalid_request_error", "message": "Request body exceeds max_body_bytes"}})
            return None
        raw_body = self.rfile.read(raw_len)
        try:
            body_obj = json.loads(raw_body.decode("utf-8"))
            if not isinstance(body_obj, dict):
                raise ValueError("JSON root must be an object")
            return body_obj
        except Exception as exc:
            self._send_json(400, {"error": {"type": "invalid_request_error", "message": f"Invalid JSON: {exc}"}})
            return None

    def _send_json(self, status: int, payload: dict[str, Any], extra_headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        if path == "/readyz":
            cors_headers = {"Access-Control-Allow-Origin": "*"}
            if self.srv.draining:
                self._send_json(503, {"service": "quota-router", "ready": False, "reason": "draining"}, extra_headers=cors_headers)
            else:
                self._send_json(
                    200,
                    {"service": "quota-router", "ready": True, "version": __version__, "started_at": self.srv.started_at},
                    extra_headers=cors_headers,
                )
            return
        if path == "/_dashboard":
            if not self._check_auth():
                return
            data = DASHBOARD_HTML.encode("utf-8")
            loopback_anc = "http://" + "127.0.0.1:*"
            csp = f"frame-ancestors 'self' http://localhost:* {loopback_anc} app: file: hermes:;"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", csp)
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/_status":
            if not self._check_auth():
                return
            self._send_json(200, self.srv.build_status_payload())
            return
        if path == "/_api/discover":
            if not self._check_auth():
                return
            items = discover_local_configs()
            self._send_json(200, {"discovered": items})
            return
        if path == "/_api/config":
            if not self._check_auth():
                return
            self._send_json(
                200,
                {
                    "config_path": self.srv.config.config_path,
                    "tiers": list(self.srv.config.tiers.keys()),
                    "pools": list(self.srv.config.pools.keys()),
                },
            )
            return
        if path in ("/v1/models", "/models"):
            if not self._check_auth():
                return
            self._send_json(200, self.srv.build_models_payload())
            return
        self._send_json(404, {"error": {"type": "not_found", "message": f"Unknown path: {path}"}})

    def do_DELETE(self) -> None:
        if not self._check_auth() or not self._check_same_origin():
            return
        path = urllib.parse.urlsplit(self.path).path
        if path.startswith("/_api/pools/"):
            pool_id = urllib.parse.unquote(path[len("/_api/pools/") :]).strip("/")
            if not apply_pool_delete(self.srv.config, pool_id):
                self._send_json(404, {"error": {"type": "not_found", "message": f"Unknown pool: {pool_id}"}})
                return
            write_config_toml(self.srv.config)
            self._send_json(200, {"ok": True, "deleted": pool_id})
            return
        self._send_json(404, {"error": {"type": "not_found", "message": f"Unsupported DELETE path: {path}"}})

    def _handle_console_post(self, path: str) -> bool:
        if not path.startswith("/_api/"):
            return False
        if not self._check_same_origin():
            return True

        if path == "/_api/refresh":
            snaps = self.srv.scheduler.refresh_all()
            self._send_json(200, {"ok": True, "refreshed": list(snaps.keys())})
            return True

        if path == "/_api/detect":
            body_obj = self._read_json_body()
            if body_obj is None:
                return True
            secret = str(body_obj.get("pasted_secret") or "").strip() or None
            if not secret and body_obj.get("env"):
                from quota_router.credentials import CredentialRef

                secret, _ = resolve_credential(
                    CredentialRef(env=str(body_obj.get("env")), env_file=body_obj.get("env_file"))
                )
            result = detect_endpoint(
                str(body_obj.get("base_url") or ""),
                secret=secret,
                auth_header=str(body_obj.get("auth_header") or "Authorization"),
                auth_prefix=str(body_obj.get("auth_prefix") if body_obj.get("auth_prefix") is not None else "Bearer "),
            )
            self._send_json(200 if result.get("ok") else 400, result)
            return True

        if path == "/_api/pools":
            body_obj = self._read_json_body()
            if body_obj is None:
                return True
            try:
                pool, tiers = build_pool_from_payload(body_obj)
            except ValueError as exc:
                self._send_json(400, {"error": {"type": "invalid_request_error", "message": str(exc)}})
                return True
            apply_pool_upsert(self.srv.config, pool, tiers)
            saved_path = write_config_toml(self.srv.config)
            snap = self.srv.scheduler.refresh_pool(pool)
            self._send_json(
                200,
                {
                    "ok": True,
                    "pool_id": pool.pool_id,
                    "config_saved": str(saved_path) if saved_path else None,
                    "snapshot": snap.to_dict(),
                },
            )
            return True

        if path.startswith("/_api/pools/") and path.endswith("/refresh"):
            pool_id = urllib.parse.unquote(path[len("/_api/pools/") : -len("/refresh")]).strip("/")
            pool = self.srv.config.pools.get(pool_id)
            if pool is None:
                self._send_json(404, {"error": {"type": "not_found", "message": f"Unknown pool: {pool_id}"}})
                return True
            snap = self.srv.scheduler.refresh_pool(pool)
            self._send_json(200, {"ok": True, "pool_id": pool_id, "snapshot": snap.to_dict()})
            return True

        if path.startswith("/_api/pools/") and path.endswith("/calibrate"):
            pool_id = urllib.parse.unquote(path[len("/_api/pools/") : -len("/calibrate")]).strip("/")
            pool = self.srv.config.pools.get(pool_id)
            if pool is None:
                self._send_json(404, {"error": {"type": "not_found", "message": f"Unknown pool: {pool_id}"}})
                return True
            body_obj = self._read_json_body()
            if body_obj is None:
                return True
            state = calibrate_manual_pool(
                self.srv.store,
                pool_id,
                five_hour_pct=body_obj.get("five_hour_pct"),
                weekly_pct=body_obj.get("weekly_pct"),
                monthly_pct=body_obj.get("monthly_pct"),
                throttled_minutes=body_obj.get("throttled_minutes"),
                reset=bool(body_obj.get("reset", False)),
            )
            snap = self.srv.scheduler.refresh_pool(pool) if pool.probe == "manual" else self.srv.store.get_snapshot(pool_id)
            self._send_json(200, {"ok": True, "pool_id": pool_id, "state": state, "snapshot": snap.to_dict() if snap else None})
            return True

        self._send_json(404, {"error": {"type": "not_found", "message": f"Unknown console API path: {path}"}})
        return True

    def do_POST(self) -> None:
        if not self._check_auth():
            return
        path = urllib.parse.urlsplit(self.path).path
        if self._handle_console_post(path):
            return

        proto_info = PROTOCOL_ENDPOINTS.get(path)
        if proto_info is None:
            self._send_json(404, {"error": {"type": "not_found", "message": f"Unsupported endpoint: {path}"}})
            return

        protocol, upstream_suffix = proto_info
        body_obj = self._read_json_body()
        if body_obj is None:
            return

        req_headers = {k: v for k, v in self.headers.items()}
        requested_model = str(body_obj.get("model") or "auto")
        explicit_tier = self.headers.get("X-Quota-Tier")
        override_model = self.headers.get("X-Model-Override")
        override_pool = self.headers.get("X-Pool-Override")
        session_id = derive_session_id(req_headers, body_obj)

        decision = self.srv.router.route(
            requested_model,
            protocol=protocol,
            explicit_tier=explicit_tier,
            override_model=override_model,
            override_pool=override_pool,
            session_id=session_id,
            body=body_obj,
            include_control_plane=False,
        )

        eligible = [c for c in decision.ranked_candidates if c.eligible]
        if not eligible:
            retry_after = decision.retry_after_seconds or self.srv.config.pacing.default_cooldown_seconds
            self._send_json(
                503,
                {
                    "error": {
                        "type": "quota_exhausted",
                        "message": f"No eligible pool available for model='{requested_model}' (tier='{decision.resolved_tier}', protocol='{protocol}')",
                        "tier": decision.resolved_tier,
                        "candidates": [c.to_dict() for c in decision.ranked_candidates],
                    }
                },
                extra_headers={"Retry-After": str(retry_after)},
            )
            return

        max_attempts = max(1, min(len(eligible), self.srv.config.server.max_failover_attempts))
        last_status = 502
        last_body = b'{"error":{"type":"upstream_error","message":"All upstream attempts failed"}}'
        last_content_type = "application/json"
        last_retry_after: str | None = None

        for attempt_idx, cand in enumerate(eligible[:max_attempts]):
            pool = self.srv.config.pools[cand.pool_id]
            start_t = time.monotonic()
            ok, committed, status_code, resp_body, resp_ct, resp_headers, err_msg = self._forward_candidate(
                pool=pool,
                cand=cand,
                protocol=protocol,
                upstream_suffix=upstream_suffix,
                body_obj=body_obj,
                req_headers=req_headers,
                failover_count=attempt_idx,
                session_id=session_id,
                start_t=start_t,
            )
            if committed:
                return

            last_status = status_code
            last_body = resp_body
            last_content_type = resp_ct
            if resp_headers.get("retry-after"):
                last_retry_after = resp_headers["retry-after"]

            if status_code in RETRYABLE_STATUSES or not ok:
                cooldown_s = parse_retry_after(resp_headers, self.srv.config.pacing.default_cooldown_seconds)
                self.srv.store.set_cooldown(
                    pool.pool_id,
                    cand.model,
                    cooldown_s,
                    f"http_{status_code}:{err_msg or 'retryable'}",
                )
                continue

            norm_status, norm_body, changed = apply_error_normalization(self.srv.config, status_code, resp_body)
            out_ct = "application/json; charset=utf-8" if changed else resp_ct
            self._write_raw_response(norm_status, norm_body, out_ct, pool_id=pool.pool_id, upstream_model=cand.upstream_model)
            return

        extra = {"Retry-After": last_retry_after} if last_retry_after else None
        self._write_raw_response(last_status, last_body, last_content_type, extra_headers=extra)

    def _forward_candidate(
        self,
        *,
        pool: PoolConfig,
        cand: CandidateScore,
        protocol: str,
        upstream_suffix: str,
        body_obj: dict[str, Any],
        req_headers: dict[str, str],
        failover_count: int,
        session_id: str | None,
        start_t: float,
    ) -> tuple[bool, bool, int, bytes, str, dict[str, str], str | None]:
        secret, cred_src = resolve_credential(pool.credential)
        if pool.credential.is_configured() and not secret:
            latency_ms = (time.monotonic() - start_t) * 1000.0
            self.srv.store.record_request(
                protocol=protocol,
                tier=cand.tier,
                pool_id=pool.pool_id,
                model=cand.model,
                upstream_model=cand.upstream_model,
                status_code=500,
                latency_ms=latency_ms,
                failover_count=failover_count,
                session_id=session_id,
                error=f"missing_credential:{cred_src}",
            )
            return False, False, 502, b'{"error":{"type":"credential_error","message":"Pool credential unavailable"}}', "application/json", {}, cred_src

        outbound_body = dict(body_obj)
        outbound_body["model"] = cand.upstream_model
        payload_bytes = json.dumps(outbound_body, ensure_ascii=False).encode("utf-8")

        url = build_upstream_url(pool.base_url, upstream_suffix)
        parsed = urllib.parse.urlsplit(url)
        upstream_path = parsed.path or "/"
        if parsed.query:
            upstream_path = f"{upstream_path}?{parsed.query}"

        dynamic_hop: set[str] = set()
        for k, v in req_headers.items():
            if k.lower() == "connection":
                for tok in v.split(","):
                    if tok.strip():
                        dynamic_hop.add(tok.strip().lower())

        out_headers: dict[str, str] = {}
        for k, v in req_headers.items():
            kl = k.lower()
            if kl in HOP_BY_HOP_HEADERS or kl in dynamic_hop:
                continue
            out_headers[k] = v
        out_headers["Content-Type"] = "application/json"
        out_headers["Content-Length"] = str(len(payload_bytes))
        out_headers["Accept-Encoding"] = "identity"
        for k, v in pool.extra_headers.items():
            out_headers[k] = v
        if secret:
            out_headers[pool.auth_header] = f"{pool.auth_prefix}{secret}"

        timeout = self.srv.config.server.request_timeout_seconds
        conn: http.client.HTTPConnection | None = None
        try:
            if parsed.scheme == "https":
                ctx = ssl.create_default_context()
                conn = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=timeout, context=ctx)
            else:
                conn = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=timeout)

            conn.request("POST", upstream_path, body=payload_bytes, headers=out_headers)
            resp = conn.getresponse()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            feedback_ratelimit_headers(self.srv.store, pool.pool_id, resp_headers)
            content_type = resp_headers.get("content-type", "application/json")

            if resp.status >= 400:
                err_body = resp.read()
                latency_ms = (time.monotonic() - start_t) * 1000.0
                self.srv.store.record_request(
                    protocol=protocol,
                    tier=cand.tier,
                    pool_id=pool.pool_id,
                    model=cand.model,
                    upstream_model=cand.upstream_model,
                    status_code=resp.status,
                    latency_ms=latency_ms,
                    failover_count=failover_count,
                    session_id=session_id,
                    error=redact_secrets(err_body.decode("utf-8", errors="replace"))[:200],
                )
                is_definitive_client_err = (400 <= resp.status < 500) and (resp.status not in RETRYABLE_STATUSES)
                return is_definitive_client_err, False, resp.status, err_body, content_type, resp_headers, f"HTTP {resp.status}"

            is_stream = (outbound_body.get("stream") is True) or ("text/event-stream" in content_type.lower())
            if is_stream:
                first_chunk = resp.read1(8192)
                if not first_chunk:
                    latency_ms = (time.monotonic() - start_t) * 1000.0
                    self.srv.store.record_request(
                        protocol=protocol,
                        tier=cand.tier,
                        pool_id=pool.pool_id,
                        model=cand.model,
                        upstream_model=cand.upstream_model,
                        status_code=502,
                        latency_ms=latency_ms,
                        failover_count=failover_count,
                        session_id=session_id,
                        error="empty_stream_before_first_byte",
                    )
                    return False, False, 502, b'{"error":{"type":"empty_stream","message":"Upstream returned empty SSE stream"}}', "application/json", resp_headers, "empty_stream"

                self.send_response(resp.status)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Quota-Router-Pool", pool.pool_id)
                self.send_header("X-Quota-Router-Model", cand.upstream_model)
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

                head_buf = bytearray(first_chunk[:8192])
                tail_buf = bytearray(first_chunk[-8192:])
                self.wfile.write(first_chunk)
                self.wfile.flush()

                while True:
                    chunk = resp.read1(8192)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    if len(head_buf) < 8192:
                        head_buf.extend(chunk[: 8192 - len(head_buf)])
                    tail_buf.extend(chunk)
                    if len(tail_buf) > 24576:
                        del tail_buf[:-16384]

                prompt_toks, comp_toks = extract_usage_tokens(bytes(head_buf) + b"\n" + bytes(tail_buf))
                latency_ms = (time.monotonic() - start_t) * 1000.0
                self.srv.store.record_request(
                    protocol=protocol,
                    tier=cand.tier,
                    pool_id=pool.pool_id,
                    model=cand.model,
                    upstream_model=cand.upstream_model,
                    status_code=resp.status,
                    latency_ms=latency_ms,
                    prompt_tokens=prompt_toks,
                    completion_tokens=comp_toks,
                    failover_count=failover_count,
                    session_id=session_id,
                )
                return True, True, resp.status, b"", content_type, resp_headers, None

            full_body = resp.read()
            prompt_toks, comp_toks = extract_usage_tokens(full_body)
            latency_ms = (time.monotonic() - start_t) * 1000.0
            self.srv.store.record_request(
                protocol=protocol,
                tier=cand.tier,
                pool_id=pool.pool_id,
                model=cand.model,
                upstream_model=cand.upstream_model,
                status_code=resp.status,
                latency_ms=latency_ms,
                prompt_tokens=prompt_toks,
                completion_tokens=comp_toks,
                failover_count=failover_count,
                session_id=session_id,
            )
            self._write_raw_response(
                resp.status,
                full_body,
                content_type,
                pool_id=pool.pool_id,
                upstream_model=cand.upstream_model,
            )
            return True, True, resp.status, full_body, content_type, resp_headers, None

        except Exception as exc:
            latency_ms = (time.monotonic() - start_t) * 1000.0
            err_txt = redact_secrets(f"{type(exc).__name__}: {exc}")
            self.srv.store.record_request(
                protocol=protocol,
                tier=cand.tier,
                pool_id=pool.pool_id,
                model=cand.model,
                upstream_model=cand.upstream_model,
                status_code=502,
                latency_ms=latency_ms,
                failover_count=failover_count,
                session_id=session_id,
                error=err_txt,
            )
            return False, False, 502, json.dumps({"error": {"type": "upstream_connection_error", "message": err_txt}}).encode("utf-8"), "application/json", {}, err_txt
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _write_raw_response(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        pool_id: str | None = None,
        upstream_model: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if pool_id:
            self.send_header("X-Quota-Router-Pool", pool_id)
        if upstream_model:
            self.send_header("X-Quota-Router-Model", upstream_model)
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)
