"""Local metering quota probe for pay-as-you-go API-key pools (with optional DeepSeek balance check)."""

from __future__ import annotations

import json
import math
import urllib.error
import urllib.request
from typing import Any

from quota_router.config import PoolConfig
from quota_router.credentials import resolve_credential
from quota_router.models import QuotaSnapshot, WindowQuota
from quota_router.probes.base import QuotaProbe
from quota_router.store import StateStore


def _fetch_deepseek_balance(pool: PoolConfig) -> tuple[dict[str, Any] | None, str | None]:
    """Query DeepSeek /user/balance when configured or inferred from base_url (never raises)."""
    balance_url = str(pool.options.get("balance_url") or "").strip()
    if not balance_url:
        if "deepseek.com" not in (pool.base_url or "").lower():
            return None, None
        balance_url = "https://api.deepseek.com/user/balance"

    secret, src = resolve_credential(pool.credential)
    if not secret:
        return None, f"missing_credential({src})"

    req = urllib.request.Request(
        balance_url,
        headers={
            "Authorization": f"Bearer {secret}",
            "Accept": "application/json",
            "User-Agent": "quota-router/0.1",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        return None, f"HTTP {exc.code}"
    except Exception as exc:
        return None, str(exc)[:160]

    if not isinstance(raw, dict):
        return None, "invalid_balance_response"

    infos = raw.get("balance_infos")
    chosen: dict[str, Any] | None = None
    if isinstance(infos, list) and infos:
        chosen = next((i for i in infos if isinstance(i, dict) and str(i.get("currency", "")).upper() == "CNY"), None)
        if chosen is None:
            chosen = next((i for i in infos if isinstance(i, dict)), None)

    if chosen is None:
        return {"available": bool(raw.get("is_available", False)), "currency": "USD", "total": 0.0}, None

    def _safe_float(val: Any) -> float:
        try:
            f = float(val)
            return round(f, 4) if math.isfinite(f) else 0.0
        except (TypeError, ValueError):
            return 0.0

    return (
        {
            "available": bool(raw.get("is_available", True)),
            "currency": str(chosen.get("currency") or "USD").upper(),
            "total": _safe_float(chosen.get("total_balance")),
            "granted": _safe_float(chosen.get("granted_balance")),
            "topped_up": _safe_float(chosen.get("topped_up_balance")),
        },
        None,
    )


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

        meta: dict[str, Any] = {"requests_5h": fh_use["requests"]}
        bal, bal_err = _fetch_deepseek_balance(pool)
        if bal is not None:
            meta["balance"] = bal
        elif bal_err is not None:
            meta["balance_error"] = bal_err

        return QuotaSnapshot(
            pool_id=pool.pool_id,
            ok=True,
            source="metering",
            windows=windows,
            expires_at=pool.expires_at,
            metadata=meta,
        )
