"""CLI multi-window plan quota probe adapter with cached fallback."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
from pathlib import Path

from quota_router.config import PoolConfig
from quota_router.models import QuotaSnapshot, WindowQuota
from quota_router.probes.base import QuotaProbe
from quota_router.store import StateStore


class VolcengineArkProbe(QuotaProbe):
    """Fetches Volcengine Ark plan periods via `arkcli usage plan --format json`, falling back to cached state."""

    adapter_name = "volcengine_ark"

    def fetch(self, pool: PoolConfig, store: StateStore) -> QuotaSnapshot:
        cmd_override = pool.options.get("probe_command")
        if cmd_override:
            cmd = shlex.split(str(cmd_override))
        else:
            arkcli_bin = shutil.which("arkcli") or str(Path.home() / ".local" / "bin" / "arkcli")
            if not Path(arkcli_bin).exists():
                return self._fallback_snapshot(pool, store, "arkcli binary not found")
            cmd = [arkcli_bin, "usage", "plan", "--format", "json"]

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
                return self._fallback_snapshot(pool, store, err[:200])
            raw = json.loads(proc.stdout)
            if raw.get("ok") is False:
                err_msg = (raw.get("error") or {}).get("message") or str(raw)
                return self._fallback_snapshot(pool, store, str(err_msg)[:200])
        except Exception as exc:
            return self._fallback_snapshot(pool, store, str(exc)[:200])

        items = raw.get("items") or []
        chosen = next(
            (it for it in items if it.get("product") == "agent-plan" and it.get("subscribed")),
            next((it for it in items if it.get("subscribed")), items[0] if items else None),
        )
        if not chosen:
            return self._fallback_snapshot(pool, store, "no subscribed plan item in arkcli output")

        periods = {str(p.get("label", "")).lower(): p for p in (chosen.get("periods") or [])}
        mapping = [
            ("5h", "five_hour", 5.0 * 3600.0),
            ("weekly", "weekly", 7.0 * 86400.0),
            ("monthly", "monthly", 30.0 * 86400.0),
        ]
        windows: dict[str, WindowQuota] = {}
        expires_at = pool.expires_at
        for key, wname, wsec in mapping:
            p = periods.get(key)
            if not p:
                continue
            used = float(p.get("used") or 0.0)
            cap = float(p.get("total") or 0.0)
            used_pct = min(100.0, max(0.0, (used / cap) * 100.0)) if cap > 0 else 0.0
            resets_at = p.get("reset_at")
            if wname == "monthly" and resets_at and not expires_at:
                expires_at = resets_at
            windows[wname] = WindowQuota(
                name=wname,
                used_percent=used_pct,
                used=round(used, 3),
                cap=cap if cap > 0 else None,
                resets_at=resets_at,
                window_seconds=wsec,
            )

        return QuotaSnapshot(
            pool_id=pool.pool_id,
            ok=True,
            source="cli",
            windows=windows,
            expires_at=expires_at,
            metadata={"tier": chosen.get("tier"), "edition": chosen.get("edition")},
        )

    def _fallback_snapshot(self, pool: PoolConfig, store: StateStore, err: str) -> QuotaSnapshot:
        prev = store.get_snapshot(pool.pool_id)
        if prev and prev.ok:
            for w in prev.windows.values():
                w.stale = True
            prev.source = "fallback"
            prev.error = err
            return prev
        return QuotaSnapshot(pool_id=pool.pool_id, ok=False, source="cli", error=err, expires_at=pool.expires_at)
