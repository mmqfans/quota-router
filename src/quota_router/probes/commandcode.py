"""HTTP billing credits quota probe adapter."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import datetime, timezone

from quota_router.config import PoolConfig
from quota_router.credentials import resolve_credential
from quota_router.models import QuotaSnapshot, WindowQuota
from quota_router.probes.base import QuotaProbe
from quota_router.store import StateStore


def _ms_to_iso(ms_val: float | int | None) -> str | None:
    if not ms_val:
        return None
    return datetime.fromtimestamp(float(ms_val) / 1000.0, tz=timezone.utc).isoformat(timespec="seconds")


class CommandCodeProbe(QuotaProbe):
    """Fetches CommandCode billing credits and 5h/weekly/monthly window limits."""

    adapter_name = "commandcode"

    def fetch(self, pool: PoolConfig, store: StateStore) -> QuotaSnapshot:
        secret, src = resolve_credential(pool.credential)
        if not secret:
            return QuotaSnapshot(
                pool_id=pool.pool_id,
                ok=False,
                source="api",
                error=f"Missing credential ({src})",
            )

        billing_url = str(pool.options.get("billing_url", "https://api.commandcode.ai/alpha/billing/credits"))
        req = urllib.request.Request(
            billing_url,
            headers={
                "Authorization": f"Bearer {secret}",
                "User-Agent": "quota-router/0.1",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            return QuotaSnapshot(pool_id=pool.pool_id, ok=False, source="api", error=f"HTTP {exc.code}")
        except Exception as exc:
            return QuotaSnapshot(pool_id=pool.pool_id, ok=False, source="api", error=str(exc)[:240])

        credits = raw.get("credits") or {}
        wl = raw.get("windowLimits") or {}
        fh = wl.get("fiveHour") or {}
        wk = wl.get("weekly") or {}

        fh_cap = max(0.001, float(fh.get("cap") or pool.options.get("five_hour_cap") or 14.0))
        fh_used = max(0.0, float(fh.get("used") or 0.0))
        wk_cap = max(0.001, float(wk.get("cap") or pool.options.get("weekly_cap") or 35.0))
        wk_used = max(0.0, float(wk.get("used") or 0.0))

        windows: dict[str, WindowQuota] = {
            "five_hour": WindowQuota(
                name="five_hour",
                used_percent=min(100.0, max(0.0, (fh_used / fh_cap) * 100.0)),
                used=round(fh_used, 4),
                cap=fh_cap,
                resets_at=_ms_to_iso(fh.get("resetAt")),
                window_seconds=5.0 * 3600.0,
                exceeded=bool(fh.get("exceeded")),
            ),
            "weekly": WindowQuota(
                name="weekly",
                used_percent=min(100.0, max(0.0, (wk_used / wk_cap) * 100.0)),
                used=round(wk_used, 4),
                cap=wk_cap,
                resets_at=_ms_to_iso(wk.get("resetAt")),
                window_seconds=7.0 * 86400.0,
                exceeded=bool(wk.get("exceeded")),
            ),
        }

        mo_cap_raw = pool.options.get("monthly_cap", 70.0)
        mo_cap = float(mo_cap_raw) if mo_cap_raw is not None else 0.0
        if mo_cap > 0:
            mo_rem = max(0.0, float(credits.get("monthlyCredits") or 0.0))
            mo_used = max(0.0, mo_cap - mo_rem)
            mo_pct = min(100.0, max(0.0, (mo_used / mo_cap) * 100.0))
            raw_mo_reset = credits.get("monthlyResetAt") or (wl.get("monthly") or {}).get("resetAt")
            if isinstance(raw_mo_reset, (int, float)) and not isinstance(raw_mo_reset, bool):
                mo_resets_at = _ms_to_iso(raw_mo_reset)
            elif isinstance(raw_mo_reset, str) and raw_mo_reset.strip():
                mo_resets_at = raw_mo_reset.strip()
            else:
                mo_resets_at = None
            windows["monthly"] = WindowQuota(
                name="monthly",
                used_percent=mo_pct,
                used=round(mo_used, 4),
                cap=mo_cap,
                resets_at=mo_resets_at,
                window_seconds=30.0 * 86400.0,
                exceeded=(mo_rem <= 0.0),
                reset_mode="fixed" if mo_resets_at else "unknown",
            )

        return QuotaSnapshot(
            pool_id=pool.pool_id,
            ok=True,
            source="api",
            windows=windows,
            expires_at=pool.expires_at,
            metadata={"purchased_credits": float(credits.get("purchasedCredits") or 0.0)},
        )
