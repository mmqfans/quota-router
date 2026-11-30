"""Local metering quota probe for API-key pools without a public billing/quota endpoint."""

from __future__ import annotations

from quota_router.config import PoolConfig
from quota_router.models import QuotaSnapshot, WindowQuota
from quota_router.probes.base import QuotaProbe
from quota_router.store import StateStore


class MeteringPoolProbe(QuotaProbe):
    """Estimates 5h/weekly/monthly usage from proxy-observed token metering stored in SQLite."""

    adapter_name = "metering"

    def fetch(self, pool: PoolConfig, store: StateStore) -> QuotaSnapshot:
        fh_budget = float(pool.options.get("five_hour_token_budget") or 5_000_000)
        wk_budget = float(pool.options.get("weekly_token_budget") or 30_000_000)
        mo_budget = float(pool.options.get("monthly_token_budget") or 120_000_000)

        fh_use = store.get_window_token_usage(pool.pool_id, 5.0 * 3600.0)
        wk_use = store.get_window_token_usage(pool.pool_id, 7.0 * 86400.0)
        mo_use = store.get_window_token_usage(pool.pool_id, 30.0 * 86400.0)

        windows = {
            "five_hour": WindowQuota(
                name="five_hour",
                used_percent=min(100.0, (fh_use["total_tokens"] / fh_budget) * 100.0) if fh_budget > 0 else 0.0,
                used=float(fh_use["total_tokens"]),
                cap=fh_budget,
                window_seconds=5.0 * 3600.0,
            ),
            "weekly": WindowQuota(
                name="weekly",
                used_percent=min(100.0, (wk_use["total_tokens"] / wk_budget) * 100.0) if wk_budget > 0 else 0.0,
                used=float(wk_use["total_tokens"]),
                cap=wk_budget,
                window_seconds=7.0 * 86400.0,
            ),
            "monthly": WindowQuota(
                name="monthly",
                used_percent=min(100.0, (mo_use["total_tokens"] / mo_budget) * 100.0) if mo_budget > 0 else 0.0,
                used=float(mo_use["total_tokens"]),
                cap=mo_budget,
                window_seconds=30.0 * 86400.0,
            ),
        }
        return QuotaSnapshot(
            pool_id=pool.pool_id,
            ok=True,
            source="metering",
            windows=windows,
            expires_at=pool.expires_at,
            metadata={"requests_5h": fh_use["requests"]},
        )
