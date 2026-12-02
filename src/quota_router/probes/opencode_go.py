"""CLI rolling-window quota probe adapter (via configurable CLI command)."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess

from quota_router.config import PoolConfig
from quota_router.models import QuotaSnapshot, WindowQuota
from quota_router.probes.base import QuotaProbe
from quota_router.store import StateStore


class OpenCodeGoProbe(QuotaProbe):
    """Fetches 5h/weekly/monthly usage JSON via CLI or custom `probe_command`."""

    adapter_name = "opencode_go"

    def fetch(self, pool: PoolConfig, store: StateStore) -> QuotaSnapshot:
        cmd_override = pool.options.get("probe_command")
        if cmd_override:
            cmd = shlex.split(str(cmd_override))
        else:
            hermes_bin = shutil.which("hermes")
            if not hermes_bin:
                return QuotaSnapshot(
                    pool_id=pool.pool_id,
                    ok=False,
                    source="cli",
                    error="hermes CLI not found on PATH (set pool.probe_command to override)",
                )
            cmd = [hermes_bin, "usage", "--provider", "opencode-go", "--json"]

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25, check=False)
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
                return QuotaSnapshot(pool_id=pool.pool_id, ok=False, source="cli", error=err[:240])
            raw = json.loads(proc.stdout)
        except Exception as exc:
            return QuotaSnapshot(pool_id=pool.pool_id, ok=False, source="cli", error=str(exc)[:240])

        windows: dict[str, WindowQuota] = {}
        for item in raw.get("windows") or []:
            label = str(item.get("label", "")).lower()
            used_pct = float(item.get("used_percent") or 0.0)
            resets_at = item.get("resets_at")
            if "rolling" in label or "5" in label:
                windows["five_hour"] = WindowQuota(
                    name="five_hour",
                    used_percent=used_pct,
                    resets_at=resets_at,
                    window_seconds=5.0 * 3600.0,
                    reset_mode="fixed" if resets_at else "rolling_idle",
                )
            elif "week" in label:
                windows["weekly"] = WindowQuota(
                    name="weekly",
                    used_percent=used_pct,
                    resets_at=resets_at,
                    window_seconds=7.0 * 86400.0,
                    reset_mode="fixed" if resets_at else "unknown",
                )
            elif "month" in label:
                windows["monthly"] = WindowQuota(
                    name="monthly",
                    used_percent=used_pct,
                    resets_at=resets_at,
                    window_seconds=30.0 * 86400.0,
                    reset_mode="fixed" if resets_at else "unknown",
                )

        return QuotaSnapshot(
            pool_id=pool.pool_id,
            ok=True,
            source="cli",
            windows=windows,
            expires_at=pool.expires_at,
            metadata={"provider": raw.get("provider", "opencode-go")},
        )
