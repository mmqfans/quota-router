"""Zero-dependency JSON-RPC 2.0 stdio MCP server for cross-harness control-plane integration."""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from quota_router import __version__
from quota_router.config import RouterConfig
from quota_router.daemon import check_readyz
from quota_router.pacing import PacingRouter
from quota_router.probes import create_default_registry
from quota_router.probes.base import ProbeScheduler
from quota_router.probes.manual import calibrate_manual_pool
from quota_router.store import StateStore

MCP_PROTOCOL_VERSION = "2024-11-05"

TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "get_quota_status",
        "description": "Fetch live quota status, 5h/weekly/monthly utilization, EWMA burn rates, active cooldowns, and alerts across all configured subscription and API pools.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "refresh": {
                    "type": "boolean",
                    "description": "If true, refresh live probe adapters before returning status (default: false).",
                }
            },
        },
    },
    {
        "name": "recommend_route",
        "description": "Recommend the optimal (pool, model) candidate for a task tier or model name using Tiered Pacing and EWMA burn-rate scoring.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tier": {"type": "string", "description": "Tier name (e.g., 'long', 'fast', 'boss', 'heavy_package')."},
                "model": {"type": "string", "description": "Optional requested model or virtual alias."},
                "protocol": {"type": "string", "description": "Protocol filter ('chat_completions', 'responses', 'messages')."},
                "include_control_plane": {"type": "boolean", "description": "Include closed OAuth/App pools (default: true)."},
                "session_id": {"type": "string", "description": "Optional session identifier for sticky pinning."},
            },
        },
    },
    {
        "name": "report_pool_event",
        "description": "Calibrate a closed/manual pool or report a rate-limit/throttle event.",
        "inputSchema": {
            "type": "object",
            "required": ["pool_id"],
            "properties": {
                "pool_id": {"type": "string", "description": "Configured pool ID."},
                "five_hour_pct": {"type": "number", "description": "Observed 5h used percentage (0-100)."},
                "weekly_pct": {"type": "number", "description": "Observed weekly used percentage (0-100)."},
                "monthly_pct": {"type": "number", "description": "Observed monthly used percentage (0-100)."},
                "throttled_minutes": {"type": "number", "description": "Mark pool throttled for N minutes."},
                "reset": {"type": "boolean", "description": "Reset manual counters and cooldowns for this pool."},
            },
        },
    },
    {
        "name": "reset_pool_cooldown",
        "description": "Clear active 429/error cooldowns for a pool (or a specific model within a pool).",
        "inputSchema": {
            "type": "object",
            "required": ["pool_id"],
            "properties": {
                "pool_id": {"type": "string"},
                "model": {"type": "string", "description": "Optional specific model name."},
            },
        },
    },
    {
        "name": "list_tiers",
        "description": "List all configured routing tiers, virtual model aliases, stickiness settings, and candidate pools.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_console_url",
        "description": "Return the clickable URL of the local Quota Router Web Console and whether the proxy is currently online.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class MCPServer:
    """Handles MCP JSON-RPC 2.0 requests over stdio."""

    def __init__(self, config: RouterConfig, store: StateStore) -> None:
        self.config = config
        self.store = store
        self.router = PacingRouter(config, store)
        self.scheduler = ProbeScheduler(config, store, create_default_registry())

    def handle_request(self, req: Any) -> dict[str, Any] | None:
        if not isinstance(req, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request: expected JSON object"},
            }

        # Strict JSON-RPC 2.0 notification check: notifications omit "id" (id=0 IS a valid request id)
        if "id" not in req:
            return None

        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}

        if method == "initialize":
            return self._ok(
                req_id,
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "quota-router", "version": __version__},
                },
            )
        if method == "ping":
            return self._ok(req_id, {})
        if method == "tools/list":
            return self._ok(req_id, {"tools": TOOLS_SPEC})
        if method == "tools/call":
            if not isinstance(params, dict):
                return self._ok(
                    req_id,
                    {"content": [{"type": "text", "text": json.dumps({"error": "Invalid params"})}], "isError": True},
                )
            name = str(params.get("name") or "")
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                return self._ok(
                    req_id,
                    {"content": [{"type": "text", "text": json.dumps({"error": "arguments must be an object"})}], "isError": True},
                )
            try:
                result_obj = self._call_tool(name, args)
                return self._ok(
                    req_id,
                    {
                        "content": [{"type": "text", "text": json.dumps(result_obj, indent=2, ensure_ascii=False)}],
                        "isError": False,
                    },
                )
            except Exception as exc:
                return self._ok(
                    req_id,
                    {
                        "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
                        "isError": True,
                    },
                )

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "get_quota_status":
            if args.get("refresh"):
                self.scheduler.refresh_all()
            snaps = self.store.get_all_snapshots()
            pools_out = {}
            for pool_id, pool in self.config.pools.items():
                snap = snaps.get(pool_id)
                pools_out[pool_id] = {
                    "display_name": pool.display_name,
                    "probe": pool.probe,
                    "control_plane_only": pool.control_plane_only,
                    "protocols": pool.protocols,
                    "burn_rate_5h_pct_per_hour": round(self.store.get_burn_rate(pool_id, "five_hour"), 3),
                    "snapshot": snap.to_dict() if snap else None,
                }
            host_display = "localhost" if self.config.server.host in ("127.0.0.1", "0.0.0.0", "::1") else self.config.server.host
            return {
                "console_url": f"http://{host_display}:{self.config.server.port}/_dashboard",
                "pools": pools_out,
                "cooldowns": self.store.list_active_cooldowns(),
            }

        if name == "recommend_route":
            tier = args.get("tier")
            model = str(args.get("model") or (f"auto:{tier}" if tier else "auto"))
            protocol = str(args.get("protocol") or "chat_completions")
            include_cp = bool(args.get("include_control_plane", True))
            session_id = args.get("session_id")
            dec = self.router.route(
                model,
                protocol=protocol,
                explicit_tier=tier,
                session_id=session_id,
                include_control_plane=include_cp,
            )
            return dec.to_dict()

        if name == "report_pool_event":
            pool_id = args.get("pool_id")
            if not pool_id or not isinstance(pool_id, str):
                raise ValueError("Missing required string parameter: pool_id")
            if pool_id not in self.config.pools:
                raise ValueError(f"Unknown pool_id: {pool_id}")
            state = calibrate_manual_pool(
                self.store,
                pool_id,
                five_hour_pct=args.get("five_hour_pct"),
                weekly_pct=args.get("weekly_pct"),
                monthly_pct=args.get("monthly_pct"),
                throttled_minutes=args.get("throttled_minutes"),
                reset=bool(args.get("reset", False)),
            )
            pool = self.config.pools[pool_id]
            snap = self.scheduler.refresh_pool(pool) if pool.probe == "manual" else self.store.get_snapshot(pool_id)
            return {"pool_id": pool_id, "state": state, "snapshot": snap.to_dict() if snap else None}

        if name == "reset_pool_cooldown":
            pool_id = args.get("pool_id")
            if not pool_id or not isinstance(pool_id, str):
                raise ValueError("Missing required string parameter: pool_id")
            cleared = self.store.clear_cooldown(pool_id, model=args.get("model"))
            return {"pool_id": pool_id, "cleared_entries": cleared}

        if name == "list_tiers":
            return {
                "tiers": {
                    tname: {
                        "virtual_model": f"auto:{tname}",
                        "description": t.description,
                        "sticky": t.sticky,
                        "max_context_tokens": t.max_context_tokens,
                        "candidates": [{"pool": c.pool, "model": c.model, "priority": c.priority} for c in t.candidates],
                    }
                    for tname, t in self.config.tiers.items()
                }
            }

        if name == "get_console_url":
            host_display = "localhost" if self.config.server.host in ("127.0.0.1", "0.0.0.0", "::1") else self.config.server.host
            url = f"http://{host_display}:{self.config.server.port}/_dashboard"
            ready = bool(check_readyz(self.config.server.host, self.config.server.port, timeout=0.6))
            return {
                "console_url": url,
                "ready": ready,
                "cli_open_command": "qrouter ui",
                "start_command": "qrouter start",
            }

        raise ValueError(f"Unknown tool: {name}")

    @staticmethod
    def _ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def serve_stdio(self, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> None:
        for raw_line in stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                }
                stdout.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
                stdout.flush()
                continue
            resp = self.handle_request(req)
            if resp is not None:
                stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                stdout.flush()
