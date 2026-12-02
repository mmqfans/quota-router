"""Hermes agent-side plugin for quota-router (registers skill and /quota-console, /quota-status commands)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
SKILL_MD = ROOT / "skills" / "quota-router" / "SKILL.md"


def _console_base_url() -> str:
    raw = os.environ.get("QROUTER_CONSOLE_URL", "").strip()
    if raw:
        return raw.rstrip("/")
    port = os.environ.get("QROUTER_PORT", "41580").strip() or "41580"
    return f"http://localhost:{port}"


def _dashboard_url() -> str:
    return f"{_console_base_url()}/_dashboard"


def _fetch_json(url: str, timeout: float = 2.0) -> dict[str, Any] | None:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _handle_quota_console(raw_args: str = "") -> str:
    url = _dashboard_url()
    ready = _fetch_json(f"{_console_base_url()}/readyz", timeout=1.5)
    arg = (raw_args or "").strip().lower()
    if arg in ("open", "browser", "launch"):
        try:
            webbrowser.open(url)
            status = "online" if ready and ready.get("ready") else "offline — start it with `qrouter start`"
            return f"Opened Quota Router Console in your browser: {url} (proxy: {status})"
        except Exception:
            pass
    if ready and ready.get("ready"):
        return (
            f"Quota Router Console is online: {url}\n"
            "Tip: In Hermes Desktop, you can also click **Quota Router** in the sidebar or status bar, "
            "or run `/quota-console open` to launch in your default browser."
        )
    return (
        f"Quota Router Console URL: {url}\n"
        "The local proxy is not running yet. Start it with `qrouter start` (or `qrouter ui`), "
        "then open the link above."
    )


def _handle_quota_status(raw_args: str = "") -> str:
    base = _console_base_url()
    data = _fetch_json(f"{base}/_status", timeout=2.5)
    if not data:
        return (
            f"Quota Router proxy is offline ({base}).\n"
            "Run `qrouter start` to start it, or open the console via `qrouter ui`."
        )
    pools = data.get("pools") or {}
    if not pools:
        return f"Quota Router is online with no pools configured yet. Open {base}/_dashboard to add your first pool."
    lines = [f"Quota Router Status ({base}/_dashboard):"]
    for pid, info in pools.items():
        name = info.get("display_name") or pid
        snap = info.get("snapshot") or {}
        wins = snap.get("windows") or {}
        parts = []
        for key, label in (("five_hour", "5h"), ("weekly", "wk"), ("monthly", "mo")):
            val = (wins.get(key) or {}).get("used_percent")
            if val is not None:
                parts.append(f"{label} {float(val):.0f}%")
        summary = ", ".join(parts) if parts else (snap.get("source") or "ready")
        lines.append(f"- {name} (`{pid}`): {summary}")
    return "\n".join(lines)


def register(ctx: Any) -> None:
    """Register quota-router skill and slash commands with Hermes."""
    if SKILL_MD.is_file() and hasattr(ctx, "register_skill"):
        ctx.register_skill("quota-router", SKILL_MD)

    if hasattr(ctx, "register_command"):
        ctx.register_command(
            "quota-console",
            _handle_quota_console,
            description="Show or open the Quota Router Web Console.",
            args_hint="[open]",
        )
        ctx.register_command(
            "quota-status",
            _handle_quota_status,
            description="Show live Quota Router pool utilization and console link.",
            args_hint="",
        )
