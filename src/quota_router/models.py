"""Core domain models, finite-value helpers, and recommendation schemas for quota-router."""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f]")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().isoformat(timespec="seconds")


def reject_non_finite_constant(val: str) -> Any:
    """`json.loads(..., parse_constant=...)` hook rejecting NaN/Infinity/-Infinity."""
    raise ValueError(f"Non-finite JSON constant not allowed: {val}")


def assert_all_finite(obj: Any, path: str = "$") -> None:
    """Recursively assert that no float in `obj` is NaN or infinite (catches `1e999` overflow)."""
    if isinstance(obj, bool) or obj is None or isinstance(obj, (str, int)):
        return
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float at {path}: {obj}")
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert_all_finite(v, f"{path}.{k}")
        return
    if isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            assert_all_finite(item, f"{path}[{idx}]")
        return


def sanitize_non_finite(obj: Any) -> Any:
    """Recursively replace non-finite floats with None (used for audit JSONL resilience)."""
    if isinstance(obj, bool) or obj is None or isinstance(obj, (str, int)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: sanitize_non_finite(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_non_finite(item) for item in obj]
    if isinstance(obj, tuple):
        return [sanitize_non_finite(item) for item in obj]
    return obj


def cutoff_sig(c5h: float, cwk: float, cmo: float) -> str:
    """Canonical 3-window cutoff signature rounded to 2 decimals (intentionally merges sub-0.01% diffs)."""
    return f"{c5h:.2f}|{cwk:.2f}|{cmo:.2f}"


def normalize_session_id(raw: str | None, *, strict: bool = False) -> str | None:
    """Canonical session_id normalizer shared across proxy, API, CLI, and MCP.

    - `None` or whitespace-only -> `None`.
    - When `strict=True` (HTTP API & MCP): rejects `len > 512` or ASCII control chars (`ord < 32`) with ValueError.
    - Valid `^[A-Za-z0-9_.:-]{1,128}$` -> returned verbatim (idempotent on `sid:<24-hex>`).
    - Otherwise -> deterministic hash `sid:<sha256[:24]>`.
    """
    if raw is None:
        return None
    if not isinstance(raw, str):
        if strict:
            raise ValueError("session_id must be a string")
        return None
    if strict:
        if len(raw) > 512:
            raise ValueError("session_id exceeds maximum length of 512 characters")
        if _CONTROL_CHAR_RE.search(raw):
            raise ValueError("session_id must not contain ASCII control characters")
    cleaned = raw.strip()
    if not cleaned:
        return None
    if _SAFE_SESSION_ID_RE.match(cleaned):
        return cleaned
    digest = hashlib.sha256(cleaned.encode("utf-8", errors="replace")).hexdigest()[:24]
    return f"sid:{digest}"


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
    reset_mode: str = "unknown"  # "fixed" | "rolling_idle" | "unknown"

    def __post_init__(self) -> None:
        mode = str(self.reset_mode or "unknown").strip().lower()
        if mode not in ("fixed", "rolling_idle", "unknown"):
            mode = "unknown"
        if self.resets_at and mode == "unknown":
            mode = "fixed"
        self.reset_mode = mode

    @property
    def remaining_percent(self) -> float:
        return round(max(0.0, 100.0 - self.used_percent), 2)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "used_percent": round(self.used_percent, 2) if math.isfinite(self.used_percent) else self.used_percent,
            "remaining_percent": self.remaining_percent if math.isfinite(self.used_percent) else self.used_percent,
            "used": self.used,
            "cap": self.cap,
            "resets_at": self.resets_at,
            "window_seconds": self.window_seconds,
            "exceeded": self.exceeded,
            "stale": self.stale,
            "reset_mode": self.reset_mode,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WindowQuota:
        raw_mode = data.get("reset_mode")
        if raw_mode is None:
            raw_mode = "fixed" if data.get("resets_at") else "unknown"
        return cls(
            name=str(data.get("name", "five_hour")),
            used_percent=float(data.get("used_percent", 0.0)),
            used=float(data["used"]) if data.get("used") is not None else None,
            cap=float(data["cap"]) if data.get("cap") is not None else None,
            resets_at=data.get("resets_at"),
            window_seconds=float(data["window_seconds"]) if data.get("window_seconds") is not None else None,
            exceeded=bool(data.get("exceeded", False)),
            stale=bool(data.get("stale", False)),
            reset_mode=str(raw_mode),
        )


@dataclass
class QuotaSnapshot:
    """Normalized snapshot returned by any QuotaProbe adapter."""

    pool_id: str
    ok: bool
    source: str  # "api", "cli", "manual", "metering", "header", "fallback", "error"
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
    family: str = "unknown"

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
            "family": self.family,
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
    error_code: str | None = None
    avoided_families: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "requested_model": self.requested_model,
            "resolved_tier": self.resolved_tier,
            "protocol": self.protocol,
            "session_id": self.session_id,
            "selected": self.selected.to_dict() if self.selected else None,
            "ranked_candidates": [c.to_dict() for c in self.ranked_candidates],
            "override_used": self.override_used,
            "retry_after_seconds": self.retry_after_seconds,
        }
        if self.error_code is not None:
            out["error_code"] = self.error_code
        if self.avoided_families:
            out["avoided_families"] = list(self.avoided_families)
        return out


@dataclass
class ModelProfile:
    """Capability, context capacity, family, and reference cost profile for a canonical model."""

    model_id: str
    coding: float = 72.0
    reasoning: float = 72.0
    speed: float = 72.0
    writing: float = 75.0
    family: str = "unknown"
    max_context_tokens: int | None = None
    credit_multiplier: float = 1.0
    input_price_per_mtok: float = 3.0
    output_price_per_mtok: float = 15.0
    cache_supported: bool = True
    cache_scope: str = "model"  # "model" | "pool" | "none"
    cache_read_discount: float = 0.85
    cache_write_multiplier: float = 1.25
    long_context_threshold: int | None = None
    long_context_multiplier: float = 1.0
    source: str = "heuristic"  # "override" | "user_catalog" | "builtin_catalog" | "heuristic"

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "coding": round(self.coding, 2),
            "reasoning": round(self.reasoning, 2),
            "speed": round(self.speed, 2),
            "writing": round(self.writing, 2),
            "family": self.family,
            "max_context_tokens": self.max_context_tokens,
            "credit_multiplier": round(self.credit_multiplier, 4),
            "input_price_per_mtok": round(self.input_price_per_mtok, 4),
            "output_price_per_mtok": round(self.output_price_per_mtok, 4),
            "cache_supported": self.cache_supported,
            "cache_scope": self.cache_scope,
            "cache_read_discount": round(self.cache_read_discount, 4),
            "cache_write_multiplier": round(self.cache_write_multiplier, 4),
            "long_context_threshold": self.long_context_threshold,
            "long_context_multiplier": round(self.long_context_multiplier, 4),
            "source": self.source,
        }


@dataclass
class WindowBudgetStatus:
    """Per-window pacing status for transparent diagnostics."""

    name: str
    status: str  # "active" | "rolling_no_reset" | "expired" | "stale"
    used_percent: float
    cutoff_percent: float
    b_window: float | None = None
    remaining_minutes: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "used_percent": round(self.used_percent, 2),
            "cutoff_percent": round(self.cutoff_percent, 2),
            "b_window": round(self.b_window, 4) if self.b_window is not None else None,
            "remaining_minutes": round(self.remaining_minutes, 1) if self.remaining_minutes is not None else None,
        }


@dataclass
class NormalizedModelEval:
    """Transparent per-model evaluation inside a pool."""

    model_id: str
    upstream_model: str
    cost_basis: str  # "credits" | "usd"
    display_cost: str
    raw_cost: float
    normalized_cost: float
    peak_multiplier: float
    context_multiplier: float
    effective_cost: float
    task_quality: float
    max_context_tokens: int | None
    route_eligible: bool
    context_eligible: bool
    pareto_optimal: bool
    dominated_by: list[str] = field(default_factory=list)
    utility: float | None = None
    b_physical: float = 1.0
    b_score: float = 1.0
    reason: str = ""
    profile_source: str = "heuristic"

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "upstream_model": self.upstream_model,
            "cost_basis": self.cost_basis,
            "display_cost": self.display_cost,
            "raw_cost": round(self.raw_cost, 6),
            "normalized_cost": round(self.normalized_cost, 6),
            "peak_multiplier": round(self.peak_multiplier, 4),
            "context_multiplier": round(self.context_multiplier, 4),
            "effective_cost": round(self.effective_cost, 6),
            "task_quality": round(self.task_quality, 2),
            "max_context_tokens": self.max_context_tokens,
            "route_eligible": self.route_eligible,
            "context_eligible": self.context_eligible,
            "pareto_optimal": self.pareto_optimal,
            "dominated_by": list(self.dominated_by),
            "utility": round(self.utility, 4) if self.utility is not None else None,
            "b_physical": round(self.b_physical, 4),
            "b_score": round(self.b_score, 4),
            "reason": self.reason,
            "profile_source": self.profile_source,
        }


@dataclass
class ActiveSessionAdvice:
    """Cache-aware and dwell-aware recommendation for an ongoing session."""

    action: str  # "keep" | "keep_for_current_session" | "switch" | "switch_pool" | "context_overflow"
    current_model: str | None = None
    target_model: str | None = None
    reason: str = ""
    stay_cost: float | None = None
    switch_cost: float | None = None
    abs_savings: float | None = None
    net_savings_ratio: float | None = None
    dwell_active: bool = False
    dwell_status: str = "stateless_no_session_id"
    assumptions: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "current_model": self.current_model,
            "target_model": self.target_model,
            "reason": self.reason,
            "stay_cost": round(self.stay_cost, 6) if self.stay_cost is not None else None,
            "switch_cost": round(self.switch_cost, 6) if self.switch_cost is not None else None,
            "abs_savings": round(self.abs_savings, 6) if self.abs_savings is not None else None,
            "net_savings_ratio": round(self.net_savings_ratio, 4) if self.net_savings_ratio is not None else None,
            "dwell_active": self.dwell_active,
            "dwell_status": self.dwell_status,
            "assumptions": self.assumptions,
        }


@dataclass
class PoolModelRecommendation:
    """Complete per-pool burn-rate-aware model recommendation result."""

    pool_id: str
    display_name: str
    task: str
    status: str  # "ok" | "cost_model_error" | "pool_exhausted" | "context_overflow"
    pace_state: str  # "throttled_or_exhausted" | "fast_burn" | "balanced" | "slow_burn"
    confidence: str  # "high" | "medium" | "none"
    b_physical: float
    b_score: float
    preference_bias: float
    bottleneck_window: str | None = None
    time_to_wall_minutes: float | None = None
    will_hit_wall_before_reset: bool = False
    wall_display: str = "unknown"
    cost_basis: str = "usd"
    c_ref: float = 1.0
    new_session_model: str | None = None
    active_session: ActiveSessionAdvice | None = None
    retry_after_seconds: int | None = None
    reason: str = ""
    windows: list[WindowBudgetStatus] = field(default_factory=list)
    candidates: list[NormalizedModelEval] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pool_id": self.pool_id,
            "display_name": self.display_name,
            "task": self.task,
            "status": self.status,
            "pace_state": self.pace_state,
            "confidence": self.confidence,
            "b_physical": round(self.b_physical, 4),
            "b_score": round(self.b_score, 4),
            "preference_bias": round(self.preference_bias, 4),
            "bottleneck_window": self.bottleneck_window,
            "time_to_wall_minutes": (
                round(self.time_to_wall_minutes, 1) if self.time_to_wall_minutes is not None else None
            ),
            "will_hit_wall_before_reset": self.will_hit_wall_before_reset,
            "wall_display": self.wall_display,
            "cost_basis": self.cost_basis,
            "c_ref": round(self.c_ref, 6),
            "new_session_model": self.new_session_model,
            "active_session": self.active_session.to_dict() if self.active_session else None,
            "retry_after_seconds": self.retry_after_seconds,
            "reason": self.reason,
            "windows": [w.to_dict() for w in self.windows],
            "candidates": [c.to_dict() for c in self.candidates],
        }
