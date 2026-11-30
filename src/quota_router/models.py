"""Core domain models for quota-router."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().isoformat(timespec="seconds")


@dataclass
class WindowQuota:
    """Normalized quota state for a single reset window (e.g., 5h, weekly, monthly)."""

    name: str  # "five_hour", "weekly", "monthly"
    used_percent: float = 0.0
    used: float | None = None
    cap: float | None = None
    resets_at: str | None = None  # ISO-8601 timestamp
    window_seconds: float | None = None  # Duration of window for pacing math
    exceeded: bool = False
    stale: bool = False

    @property
    def remaining_percent(self) -> float:
        return round(max(0.0, 100.0 - self.used_percent), 2)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "used_percent": round(self.used_percent, 2),
            "remaining_percent": self.remaining_percent,
            "used": self.used,
            "cap": self.cap,
            "resets_at": self.resets_at,
            "window_seconds": self.window_seconds,
            "exceeded": self.exceeded,
            "stale": self.stale,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WindowQuota:
        return cls(
            name=str(data.get("name", "five_hour")),
            used_percent=float(data.get("used_percent", 0.0)),
            used=float(data["used"]) if data.get("used") is not None else None,
            cap=float(data["cap"]) if data.get("cap") is not None else None,
            resets_at=data.get("resets_at"),
            window_seconds=float(data["window_seconds"]) if data.get("window_seconds") is not None else None,
            exceeded=bool(data.get("exceeded", False)),
            stale=bool(data.get("stale", False)),
        )


@dataclass
class QuotaSnapshot:
    """Normalized snapshot returned by any QuotaProbe adapter."""

    pool_id: str
    ok: bool
    source: str  # "api", "cli", "manual", "metering", "header", "fallback"
    fetched_at: str = field(default_factory=utc_now_iso)
    windows: dict[str, WindowQuota] = field(default_factory=dict)
    expires_at: str | None = None
    throttled_until: str | None = None
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pool_id": self.pool_id,
            "ok": self.ok,
            "source": self.source,
            "fetched_at": self.fetched_at,
            "windows": {k: v.to_dict() for k, v in self.windows.items()},
            "expires_at": self.expires_at,
            "throttled_until": self.throttled_until,
            "error": self.error,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> QuotaSnapshot:
        raw_windows = data.get("windows") or {}
        windows = {
            k: WindowQuota.from_dict({**v, "name": v.get("name", k)})
            for k, v in raw_windows.items()
            if isinstance(v, dict)
        }
        return cls(
            pool_id=str(data["pool_id"]),
            ok=bool(data.get("ok", False)),
            source=str(data.get("source", "unknown")),
            fetched_at=str(data.get("fetched_at") or utc_now_iso()),
            windows=windows,
            expires_at=data.get("expires_at"),
            throttled_until=data.get("throttled_until"),
            error=data.get("error"),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass
class CandidateScore:
    """Detailed pacing score explanation for one (pool, model) candidate."""

    pool_id: str
    model: str
    upstream_model: str
    tier: str
    eligible: bool
    score: float
    reason: str
    pace_gap: float = 0.0
    burn_rate_pct_per_hour: float = 0.0
    time_to_wall_minutes: float | None = None
    peak_multiplier: float = 1.0
    sticky_hit: bool = False
    control_plane_only: bool = False
    cooldown_remaining_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "pool_id": self.pool_id,
            "model": self.model,
            "upstream_model": self.upstream_model,
            "tier": self.tier,
            "eligible": self.eligible,
            "score": round(self.score, 4),
            "reason": self.reason,
            "pace_gap": round(self.pace_gap, 4),
            "burn_rate_pct_per_hour": round(self.burn_rate_pct_per_hour, 3),
            "time_to_wall_minutes": (
                round(self.time_to_wall_minutes, 1) if self.time_to_wall_minutes is not None else None
            ),
            "peak_multiplier": self.peak_multiplier,
            "sticky_hit": self.sticky_hit,
            "control_plane_only": self.control_plane_only,
            "cooldown_remaining_seconds": round(self.cooldown_remaining_seconds, 1),
        }


@dataclass
class RouteDecision:
    """Routing result containing ranked eligible candidates and diagnostics."""

    requested_model: str
    resolved_tier: str
    protocol: str
    session_id: str | None
    selected: CandidateScore | None
    ranked_candidates: list[CandidateScore] = field(default_factory=list)
    override_used: bool = False
    retry_after_seconds: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_model": self.requested_model,
            "resolved_tier": self.resolved_tier,
            "protocol": self.protocol,
            "session_id": self.session_id,
            "selected": self.selected.to_dict() if self.selected else None,
            "ranked_candidates": [c.to_dict() for c in self.ranked_candidates],
            "override_used": self.override_used,
            "retry_after_seconds": self.retry_after_seconds,
        }
