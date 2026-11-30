"""Tests for the zero-dependency JSON-RPC 2.0 stdio MCP server."""

from __future__ import annotations

import json
import unittest

from quota_router.config import load_config_from_dict
from quota_router.mcp_server import MCPServer
from quota_router.store import StateStore


class TestMCPServer(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config_from_dict(
            {
                "pools": {
                    "gemini_app_task": {
                        "display_name": "Closed Pool",
                        "probe": "manual",
                        "protocols": [],
                        "control_plane_only": True,
                        "models": {"gemini-pro": "gemini-pro"},
                    }
                },
                "tiers": {
                    "heavy": {
                        "sticky": True,
                        "candidates": [{"pool": "gemini_app_task", "model": "gemini-pro", "priority": 10}],
                    }
                },
            }
        )
        self.store = StateStore(":memory:")
        self.mcp = MCPServer(self.cfg, self.store)

    def tearDown(self) -> None:
        self.store.close()

    def test_initialize_and_tools_list(self) -> None:
        init_resp = self.mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "quota-router")

        list_resp = self.mcp.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tool_names = {t["name"] for t in list_resp["result"]["tools"]}
        self.assertIn("get_quota_status", tool_names)
        self.assertIn("recommend_route", tool_names)
        self.assertIn("report_pool_event", tool_names)

    def test_report_event_and_recommend_route(self) -> None:
        rec1 = self.mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "recommend_route", "arguments": {"tier": "heavy", "include_control_plane": True}},
            }
        )
        data1 = json.loads(rec1["result"]["content"][0]["text"])
        self.assertEqual(data1["selected"]["pool_id"], "gemini_app_task")

        # Mark throttled -> should become ineligible
        self.mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "report_pool_event",
                    "arguments": {"pool_id": "gemini_app_task", "throttled_minutes": 180},
                },
            }
        )
        rec2 = self.mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "recommend_route", "arguments": {"tier": "heavy", "include_control_plane": True}},
            }
        )
        data2 = json.loads(rec2["result"]["content"][0]["text"])
        self.assertIsNone(data2["selected"])


if __name__ == "__main__":
    unittest.main()
