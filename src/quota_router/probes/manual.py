"""Manual / event-calibrated quota probe for closed consumer/OAuth pools."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from quota_router.config import PoolConfig
from quota_router.models import QuotaSnapshot, WindowQuota
from quota_router.pacing import parse_iso_dt
from quota_router.probes.base import QuotaProbe
from quota_router.store import StateStore


class ManualPoolProbe(QuotaProbe):
    """Builds a QuotaSnapshot from user/MCP-calibrated percentages with automatic 5h throttle expiry."""

    adapter_name = "manual"

    def fetch(self, pool: PoolConfig, store: StateStore) -> QuotaSnapshot:
        now = datetime.now(timezone.utc)
        state = store.get_manual_state(pool.pool_id)

        fh_pct = float(state.get("five_hour_pct", 0.0))
        wk_pct = float(state.get("weekly_pct", 0.0))
        mo_pct = float(state.get("monthly_pct", 0.0))
        throttled_until = state.get("throttled_until")
        fh_resets_at = state.get("five_hour_resets_at")
        wk_resets_at = state.get("weekly_resets_at")
        mo_resets_at = state.get("monthly_resets_at")

        # Auto-expire 5h throttle / reading once window has passed
        th_dt = parse_iso_dt(throttled_until)
        if th_dt and now >= th_dt:
            throttled_until = None
            fh_pct = 0.0
        elif not th_dt and fh_resets_at:
            fh_dt = parse_iso_dt(fh_resets_at)
            if fh_dt and now >= fh_dt:
                fh_pct = 0.0
                fh_resets_at = None

        wk_dt = parse_iso_dt(wk_resets_at)
        if wk_dt and now >= wk_dt:
            wk_pct = 0.0
            wk_resets_at = None

        mo_dt = parse_iso_dt(mo_resets_at)
        if mo_dt and now >= mo_dt:
            mo_pct = 0.0
            mo_resets_at = None

        windows = {
            "five_hour": WindowQuota(
                name="five_hour",
                used_percent=min(100.0, max(0.0, fh_pct)),
                resets_at=fh_resets_at,
                window_seconds=5.0 * 3600.0,
                exceeded=bool(throttled_until),
                reset_mode="fixed" if fh_resets_at else "unknown",
            ),
            "weekly": WindowQuota(
                name="weekly",
                used_percent=min(100.0, max(0.0, wk_pct)),
                resets_at=wk_resets_at,
                window_seconds=7.0 * 86400.0,
                reset_mode="fixed" if wk_resets_at else "unknown",
            ),
            "monthly": WindowQuota(
                name="monthly",
                used_percent=min(100.0, max(0.0, mo_pct)),
                resets_at=mo_resets_at,
                window_seconds=30.0 * 86400.0,
                reset_mode="fixed" if mo_resets_at else "unknown",
            ),
        }
        return QuotaSnapshot(
            pool_id=pool.pool_id,
            ok=True,
            source="manual",
            windows=windows,
            expires_at=pool.expires_at,
            throttled_until=throttled_until,
            metadata={
                "dispatch_hint": pool.dispatch_hint,
                "control_plane_only": pool.control_plane_only,
            },
        )


def calibrate_manual_pool(
    store: StateStore,
    pool_id: str,
    *,
    five_hour_pct: float | None = None,
    weekly_pct: float | None = None,
    monthly_pct: float | None = None,
    monthly_resets_at: str | None = None,
    throttled_minutes: float | None = None,
    reset: bool = False,
) -> dict:
    """Update stored manual calibration state for a closed pool."""
    now = datetime.now(timezone.utc)
    if reset:
        state = {
            "five_hour_pct": 0.0,
            "weekly_pct": 0.0,
            "monthly_pct": 0.0,
            "throttled_until": None,
            "five_hour_resets_at": None,
            "weekly_resets_at": None,
            "monthly_resets_at": None,
            "updated_at": now.isoformat(timespec="seconds"),
        }
        store.save_manual_state(pool_id, state)
        store.clear_cooldown(pool_id)
        return state

    state = store.get_manual_state(pool_id)
    if five_hour_pct is not None:
        state["five_hour_pct"] = min(100.0, max(0.0, float(five_hour_pct)))
        state["five_hour_resets_at"] = (now + timedelta(hours=5)).isoformat(timespec="seconds")
        if state["five_hour_pct"] < 80.0:
            state["throttled_until"] = None
    if weekly_pct is not None:
        state["weekly_pct"] = min(100.0, max(0.0, float(weekly_pct)))
        state.setdefault("weekly_resets_at", (now + timedelta(days=7)).isoformat(timespec="seconds"))
    if monthly_pct is not None:
        state["monthly_pct"] = min(100.0, max(0.0, float(monthly_pct)))
    if monthly_resets_at is not None:
        cleaned_mo = str(monthly_resets_at).strip() or None
        if cleaned_mo is not None and parse_iso_dt(cleaned_mo) is None:
            raise ValueError(f"Invalid monthly_resets_at ISO timestamp: {monthly_resets_at!r}")
        state["monthly_resets_at"] = cleaned_mo
    if throttled_minutes is not None and throttled_minutes > 0:
        state["five_hour_pct"] = 100.0
        state["throttled_until"] = (now + timedelta(minutes=float(throttled_minutes))).isoformat(timespec="seconds")
        store.set_cooldown(pool_id, "*", throttled_minutes * 60.0, "manual_throttle")

    state["updated_at"] = now.isoformat(timespec="seconds")
    store.save_manual_state(pool_id, state)
    return state
