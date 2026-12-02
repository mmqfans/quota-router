"""Protocol-preserving multithreaded HTTP/1.1 streaming proxy with pre-first-byte failover and local console API."""

from __future__ import annotations

import email.utils
import hmac
import http.client
import http.server
import json
import math
import os
import socketserver
import ssl
import time
import urllib.parse
from datetime import datetime, timezone
from typing import Any

from quota_router import __version__
from quota_router.catalog import load_builtin_catalog, load_user_catalog, resolve_model_profile
from quota_router.config import PoolConfig, RouterConfig, is_loopback_host
from quota_router.config_writer import (
    apply_pool_delete,
    apply_pool_upsert,
    build_pool_from_payload,
    write_config_toml,
)
from quota_router.credentials import mask_secret, redact_secrets, resolve_credential
from quota_router.dashboard import DASHBOARD_HTML
from quota_router.discovery import detect_endpoint, discover_local_configs
from quota_router.models import (
    CandidateScore,
    assert_all_finite,
    normalize_session_id,
    reject_non_finite_constant,
    utc_now_iso,
)
from quota_router.pacing import PacingRouter, derive_session_id, resolve_tier_preview_protocol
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
            if math.isfinite(val):
                snap.windows["five_hour"].used_percent = min(100.0, max(0.0, val * 100.0 if val <= 1.0 else val))
                updated = True
        except ValueError:
            pass
    if wk_util and "weekly" in snap.windows:
        try:
            val = float(wk_util)
            if math.isfinite(val):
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
    """Apply configured lightweight error normalization rules (enforces allow_nan=False)."""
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
            return status_code, json.dumps(normalized, ensure_ascii=False, allow_nan=False).encode("utf-8"), True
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
        recs = self.router.recommend_all_pools(task="general", now_utc=now_u)
        builtin_cat = load_builtin_catalog()
        user_cat, _ = load_user_catalog()
        for pool_id, pool in self.config.pools.items():
            snap = snaps.get(pool_id)
            secret, cred_src = resolve_credential(pool.credential)
            rec = recs.get(pool_id)
            active_model = str(pool.options.get("active_model") or "").strip()
            if active_model and pool.supports_model(active_model):
                active_model = pool.resolve_canonical_model(active_model)
            else:
                active_model = ""
                for tier in self.config.tiers.values():
                    for cand in tier.candidates:
                        if cand.pool == pool_id and cand.model and pool.supports_model(cand.model):
                            active_model = pool.resolve_canonical_model(cand.model)
                            break
                    if active_model:
                        break
                if not active_model and pool.models:
                    active_model = next(iter(pool.models.keys()))
            is_payg = (pool.probe == "metering") and (not pool.control_plane_only)
            pool_kind = "payg_api" if is_payg else "quota_plan"
            api_usage: dict[str, Any] | None = None
            if is_payg:
                u24 = self.store.get_window_token_usage(pool_id, 86400.0)
                u30 = self.store.get_window_token_usage(pool_id, 30.0 * 86400.0)
                ref_model = active_model or (next(iter(pool.models.keys())) if pool.models else "default-model")
                prof = resolve_model_profile(
                    ref_model,
                    pool_overrides=pool.model_overrides,
                    pool_costs=pool.model_costs,
                    user_catalog=user_cat,
                    builtin_catalog=builtin_cat,
                )
                in_rate = float(prof.input_price_per_mtok)
                out_rate = float(prof.output_price_per_mtok)
                cost_24h = (u24["prompt_tokens"] * in_rate + u24["completion_tokens"] * out_rate) / 1_000_000.0
                cost_30d = (u30["prompt_tokens"] * in_rate + u30["completion_tokens"] * out_rate) / 1_000_000.0
                snap_meta = (snap.metadata if snap else {}) or {}
                api_usage = {
                    "requests_24h": u24["requests"],
                    "prompt_tokens_24h": u24["prompt_tokens"],
                    "completion_tokens_24h": u24["completion_tokens"],
                    "total_tokens_24h": u24["total_tokens"],
                    "est_cost_usd_24h": round(cost_24h, 4),
                    "requests_30d": u30["requests"],
                    "prompt_tokens_30d": u30["prompt_tokens"],
                    "completion_tokens_30d": u30["completion_tokens"],
                    "total_tokens_30d": u30["total_tokens"],
                    "est_cost_usd_30d": round(cost_30d, 4),
                    "unit_input_per_mtok": round(in_rate, 4),
                    "unit_output_per_mtok": round(out_rate, 4),
                    "balance": snap_meta.get("balance"),
                    "balance_error": snap_meta.get("balance_error"),
                }
            pools_out[pool_id] = {
                "display_name": pool.display_name,
                "probe": pool.probe,
                "pool_kind": pool_kind,
                "protocols": pool.protocols,
                "base_url": pool.base_url,
                "control_plane_only": pool.control_plane_only,
                "enabled": pool.enabled,
                "expires_at": pool.expires_at,
                "credential_ref": pool.credential.describe(),
                "credential_ready": True if pool.control_plane_only else bool(secret),
                "credential_hint": "control-plane" if pool.control_plane_only else f"{mask_secret(secret)} ({cred_src})",
                "models": pool.models,
                "active_model": active_model or None,
                "api_usage": api_usage,
                "burn_rate_5h_pct_per_hour": round(self.store.get_burn_rate(pool_id, "five_hour"), 3),
                "snapshot": snap.to_dict() if snap else None,
                "model_recommendation": rec.to_dict() if rec else None,
            }

        tier_recs: dict[str, Any] = {}
        for tname, tier_cfg in self.config.tiers.items():
            sim_proto = resolve_tier_preview_protocol(tier_cfg, self.config.pools)
            dec = self.router.route(
                f"auto:{tname}",
                protocol=sim_proto,
                include_control_plane=True,
                now_utc=now_u,
            )
            dec_dict = dec.to_dict()
            sel_fam = dec.selected.family if dec.selected else None
            avoided = list(dec.avoided_families)
            if not tier_cfg.avoid_same_family_as:
                cf_status = "none"
            elif dec.error_code == "cross_family_exhausted":
                cf_status = "exhausted"
            elif not avoided:
                cf_status = "no_peer_active"
            elif sel_fam and sel_fam in avoided:
                cf_status = "fallback_same_family"
            else:
                cf_status = "avoided"
            dec_dict["simulated_protocol"] = sim_proto
            dec_dict["task"] = tier_cfg.task
            dec_dict["avoid_same_family_as"] = list(tier_cfg.avoid_same_family_as)
            dec_dict["selected_family"] = sel_fam
            dec_dict["cross_family_status"] = cf_status
            tier_recs[tname] = dec_dict

        return {
            "service": "quota-router",
            "version": __version__,
            "started_at": self.started_at,
            "now_utc": now_u.isoformat(timespec="seconds"),
            "preference_bias": round(self.router.get_effective_preference_bias(), 4),
            "pools": pools_out,
            "model_recommendations": {k: v.to_dict() for k, v in recs.items()},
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

    def _allowed_exact_origins(self) -> set[str]:
        """Exact scheme+host+port allowlist (for loopback, allows only exact-port loopback aliases)."""
        host = self.srv.config.server.host.strip()
        port = int(self.srv.config.server.port)
        formatted_host = f"[{host}]" if (":" in host and not host.startswith("[")) else host
        origins = {f"http://{formatted_host}:{port}"}
        if is_loopback_host(host):
            origins.add(f"http://localhost:{port}")
            origins.add("http://" + "127.0.0.1" + f":{port}")
            origins.add("http://" + "[::1]" + f":{port}")
        return origins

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
        """CSRF guard for legacy /_api/* console endpoints: reject cross-origin browser requests."""
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        parsed = urllib.parse.urlsplit(origin)
        allowed_hosts = {"localhost", "127.0.0.1", "::1", self.srv.config.server.host}
        if parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() in allowed_hosts:
            return True
        self._send_json(403, {"error": {"type": "forbidden", "message": "Cross-origin request rejected"}})
        return False

    def _check_strict_csrf(self, *, require_json: bool = True) -> bool:
        """Hardened CSRF guard for new write endpoints: exact-port Origin + JSON Content-Type + X-QRouter-CSRF: 1."""
        origin = (self.headers.get("Origin") or "").strip()
        sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip()
        if origin:
            if origin.rstrip("/") not in self._allowed_exact_origins():
                self._send_json(403, {"error": {"type": "forbidden", "message": "Origin not in exact-port allowlist"}})
                return False
        elif sec_fetch_site:
            self._send_json(403, {"error": {"type": "forbidden", "message": "Missing Origin on browser fetch"}})
            return False

        if (self.headers.get("X-QRouter-CSRF") or "").strip() != "1":
            self._send_json(403, {"error": {"type": "forbidden", "message": "Missing or invalid X-QRouter-CSRF header"}})
            return False

        if require_json:
            ct = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ct != "application/json":
                self._send_json(415, {"error": {"type": "invalid_request_error", "message": "Content-Type must be application/json"}})
                return False
        return True

    def _read_json_body(self) -> dict[str, Any] | None:
        """Read and strictly validate JSON object body (universal RFC 8259 finite check across /_api/* and /v1/*)."""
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
            body_obj = json.loads(raw_body.decode("utf-8"), parse_constant=reject_non_finite_constant)
            if not isinstance(body_obj, dict):
                raise ValueError("JSON root must be an object")
            assert_all_finite(body_obj)
            return body_obj
        except Exception as exc:
            self._send_json(400, {"error": {"type": "invalid_request_error", "message": f"Invalid JSON: {exc}"}})
            return None

    def _drain_request_body(self) -> None:
        """Consume bounded request body bytes on keep-alive POST endpoints that ignore payloads."""
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            return
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return
        try:
            length = int(raw_len.strip())
        except ValueError:
            self.close_connection = True
            return
        if length <= 0:
            return
        if length > self.srv.config.server.max_body_bytes:
            self.close_connection = True
            return
        try:
            self.rfile.read(length)
        except OSError:
            self.close_connection = True

    def _send_json(self, status: int, payload: dict[str, Any], extra_headers: dict[str, str] | None = None) -> None:
        try:
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except ValueError:
            status = 500
            body = json.dumps(
                {"error": {"type": "internal_error", "message": "Non-finite numeric value in response"}},
                ensure_ascii=False,
                allow_nan=False,
            ).encode("utf-8")
            extra_headers = None
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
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
                    "preference_bias": round(self.srv.router.get_effective_preference_bias(), 4),
                },
            )
            return
        if path == "/_api/recommend":
            if not self._check_auth():
                return
            self._handle_recommend_get(parsed.query)
            return
        if path in ("/v1/models", "/models"):
            if not self._check_auth():
                return
            self._send_json(200, self.srv.build_models_payload())
            return
        self._send_json(404, {"error": {"type": "not_found", "message": f"Unknown path: {path}"}})

    def _handle_recommend_get(self, raw_query: str) -> None:
        qs = urllib.parse.parse_qs(raw_query, keep_blank_values=False)

        def _first(k: str) -> str | None:
            vals = qs.get(k)
            return vals[0] if vals else None

        pool_id = _first("pool")
        task = _first("task") or "general"
        tier = _first("tier")
        ctx_raw = _first("context_tokens")
        context_tokens = 0
        if ctx_raw is not None:
            try:
                context_tokens = int(ctx_raw)
                if context_tokens < 0 or context_tokens > 10_000_000:
                    raise ValueError("out of bounds")
            except ValueError:
                self._send_json(400, {"error": {"type": "invalid_request_error", "message": "context_tokens must be int in [0, 10000000]"}})
                return

        current_model = _first("current_model")
        if current_model is not None and len(current_model) > 256:
            self._send_json(400, {"error": {"type": "invalid_request_error", "message": "current_model exceeds 256 chars"}})
            return

        session_raw = _first("session_id")
        try:
            norm_sid = normalize_session_id(session_raw, strict=True) if session_raw is not None else None
        except ValueError as exc:
            self._send_json(400, {"error": {"type": "invalid_request_error", "message": str(exc)}})
            return

        if pool_id:
            if pool_id not in self.srv.config.pools:
                self._send_json(404, {"error": {"type": "not_found", "message": f"Unknown pool: {pool_id}"}})
                return
            pool = self.srv.config.pools[pool_id]
            if current_model is not None and not pool.supports_model(current_model):
                self._send_json(
                    400,
                    {"error": {"type": "invalid_request_error", "message": f"Model '{current_model}' is not configured in pool '{pool_id}'"}},
                )
                return
            rec = self.srv.router.recommend_pool_models(
                pool_id,
                task=task,
                tier=tier,
                context_tokens=context_tokens,
                current_model=current_model,
                session_id=norm_sid,
            )
            self._send_json(200, rec.to_dict())
            return

        recs = self.srv.router.recommend_all_pools(task=task, context_tokens=context_tokens)
        self._send_json(
            200,
            {
                "preference_bias": round(self.srv.router.get_effective_preference_bias(), 4),
                "recommendations": {k: v.to_dict() for k, v in recs.items()},
            },
        )

    def do_DELETE(self) -> None:
        if not self._check_auth():
            return
        path = urllib.parse.urlsplit(self.path).path
        if path == "/_api/preferences/preference_bias":
            if not self._check_strict_csrf(require_json=False):
                return
            existed = self.srv.store.delete_runtime_preference("preference_bias")
            self._send_json(
                200,
                {
                    "ok": True,
                    "reset": existed,
                    "preference_bias": round(self.srv.router.get_effective_preference_bias(), 4),
                },
            )
            return
        if not self._check_same_origin():
            return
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

        # New hardened endpoints with exact-port Origin + JSON Content-Type + X-QRouter-CSRF: 1
        if path == "/_api/preferences":
            if not self._check_strict_csrf(require_json=True):
                return True
            body_obj = self._read_json_body()
            if body_obj is None:
                return True
            if "preference_bias" not in body_obj:
                self._send_json(400, {"error": {"type": "invalid_request_error", "message": "Missing preference_bias"}})
                return True
            val = body_obj["preference_bias"]
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                self._send_json(400, {"error": {"type": "invalid_request_error", "message": "preference_bias must be a finite number"}})
                return True
            fval = float(val)
            if fval < -1.0 or fval > 1.0:
                self._send_json(400, {"error": {"type": "invalid_request_error", "message": "preference_bias must be in [-1.0, 1.0]"}})
                return True
            rev = self.srv.store.set_runtime_preference("preference_bias", fval)
            self._send_json(200, {"ok": True, "preference_bias": round(fval, 4), "revision": rev})
            return True

        if path == "/_api/sessions/ack-switch":
            if not self._check_strict_csrf(require_json=True):
                return True
            body_obj = self._read_json_body()
            if body_obj is None:
                return True
            pool_id = str(body_obj.get("pool_id") or "").strip()
            model = str(body_obj.get("model") or "").strip()
            raw_sid = body_obj.get("session_id")
            if pool_id not in self.srv.config.pools:
                self._send_json(404, {"error": {"type": "not_found", "message": f"Unknown pool_id: {pool_id}"}})
                return True
            if not model or len(model) > 256 or not self.srv.config.pools[pool_id].supports_model(model):
                self._send_json(400, {"error": {"type": "invalid_request_error", "message": f"Invalid model '{model}' for pool '{pool_id}'"}})
                return True
            try:
                norm_sid = normalize_session_id(raw_sid, strict=True)
            except ValueError as exc:
                self._send_json(400, {"error": {"type": "invalid_request_error", "message": str(exc)}})
                return True
            if not norm_sid:
                self._send_json(400, {"error": {"type": "invalid_request_error", "message": "Non-empty session_id is required"}})
                return True
            canon = self.srv.config.pools[pool_id].resolve_canonical_model(model)
            rec = self.srv.store.record_session_switch(
                norm_sid,
                pool_id,
                canon,
                explicit_ack=True,
                session_ttl_seconds=self.srv.config.pacing.session_ttl_seconds,
            )
            self._send_json(200, {"ok": True, "state": rec})
            return True

        if path.startswith("/_api/pools/") and path.endswith("/switch-model"):
            if not self._check_strict_csrf(require_json=True):
                return True
            pool_id = urllib.parse.unquote(path[len("/_api/pools/") : -len("/switch-model")]).strip("/")
            pool = self.srv.config.pools.get(pool_id)
            if pool is None:
                self._send_json(404, {"error": {"type": "not_found", "message": f"Unknown pool: {pool_id}"}})
                return True
            body_obj = self._read_json_body()
            if body_obj is None:
                return True
            model = str(body_obj.get("model") or "").strip()
            if not model or len(model) > 256 or not pool.supports_model(model):
                self._send_json(
                    400,
                    {"error": {"type": "invalid_request_error", "message": f"Invalid model '{model}' for pool '{pool_id}'"}},
                )
                return True
            canon = pool.resolve_canonical_model(model)
            pool.options["active_model"] = canon
            updated_tiers: list[str] = []
            for tname, tier in self.srv.config.tiers.items():
                changed = False
                for cand in tier.candidates:
                    if cand.pool == pool_id and cand.model != canon:
                        cand.model = canon
                        changed = True
                if changed:
                    updated_tiers.append(tname)
            saved_path = write_config_toml(self.srv.config)
            self._send_json(
                200,
                {
                    "ok": True,
                    "pool_id": pool_id,
                    "active_model": canon,
                    "updated_tiers": updated_tiers,
                    "config_saved": str(saved_path) if saved_path else None,
                },
            )
            return True

        if not self._check_same_origin():
            return True

        if path == "/_api/refresh":
            self._drain_request_body()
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
            self._drain_request_body()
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
            try:
                state = calibrate_manual_pool(
                    self.srv.store,
                    pool_id,
                    five_hour_pct=body_obj.get("five_hour_pct"),
                    weekly_pct=body_obj.get("weekly_pct"),
                    monthly_pct=body_obj.get("monthly_pct"),
                    throttled_minutes=body_obj.get("throttled_minutes"),
                    reset=bool(body_obj.get("reset", False)),
                )
            except ValueError as exc:
                self._send_json(400, {"error": {"type": "invalid_request_error", "message": str(exc)}})
                return True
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
            err_payload: dict[str, Any] = {
                "type": "quota_exhausted",
                "message": f"No eligible pool available for model='{requested_model}' (tier='{decision.resolved_tier}', protocol='{protocol}')",
                "tier": decision.resolved_tier,
                "candidates": [c.to_dict() for c in decision.ranked_candidates],
            }
            if decision.error_code == "cross_family_exhausted":
                err_payload["code"] = "cross_family_exhausted"
                err_payload["avoided_families"] = list(decision.avoided_families)
            self._send_json(
                503,
                {"error": err_payload},
                extra_headers={"Retry-After": str(retry_after)},
            )
            return

        max_attempts = max(1, min(len(eligible), self.srv.config.server.max_failover_attempts))
        last_status = 502
        last_body = b'{"error":{"type":"upstream_error","message":"All upstream attempts failed"}}'
        last_content_type = "application/json"
        last_retry_after: str | None = None

        fam_token = self.srv.router.begin_tier_family(decision.resolved_tier, eligible[0].family)
        try:
            for attempt_idx, cand in enumerate(eligible[:max_attempts]):
                if attempt_idx > 0:
                    self.srv.router.update_tier_family(decision.resolved_tier, fam_token, cand.family)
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
                    self.srv.router.confirm_tier_family(decision.resolved_tier, fam_token, cand.family)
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
        finally:
            # Idempotent cleanup: removes in_flight token on failure/disconnect without ever overwriting confirmed
            self.srv.router.rollback_tier_family(decision.resolved_tier, fam_token)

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
        payload_bytes = json.dumps(outbound_body, ensure_ascii=False, allow_nan=False).encode("utf-8")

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
                if session_id:
                    self.srv.store.record_session_switch(
                        session_id,
                        pool.pool_id,
                        cand.model,
                        explicit_ack=False,
                        session_ttl_seconds=self.srv.config.pacing.session_ttl_seconds,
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
            if session_id:
                self.srv.store.record_session_switch(
                    session_id,
                    pool.pool_id,
                    cand.model,
                    explicit_ack=False,
                    session_ttl_seconds=self.srv.config.pacing.session_ttl_seconds,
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
            err_bytes = json.dumps(
                {"error": {"type": "upstream_connection_error", "message": err_txt}},
                ensure_ascii=False,
                allow_nan=False,
            ).encode("utf-8")
            return False, False, 502, err_bytes, "application/json", {}, err_txt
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
