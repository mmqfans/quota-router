"""Tiered Pacing routing engine and burn-rate-aware per-pool model recommendation engine (v9)."""

from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from quota_router.catalog import (
    TASK_INPUT_RATIO,
    compute_task_quality,
    load_builtin_catalog,
    load_user_catalog,
    normalize_pool_costs,
    resolve_model_profile,
)
from quota_router.config import PacingConfig, PeakPricingConfig, PoolConfig, RouterConfig, TierCandidate, TierConfig
from quota_router.models import (
    ActiveSessionAdvice,
    CandidateScore,
    ModelProfile,
    NormalizedModelEval,
    PoolModelRecommendation,
    QuotaSnapshot,
    RouteDecision,
    WindowBudgetStatus,
    WindowQuota,
    cutoff_sig,
    normalize_session_id,
)
from quota_router.store import RESET_CYCLE_TOLERANCE_SECONDS, StateStore

DEFAULT_WINDOW_SECONDS: dict[str, float] = {
    "five_hour": 5.0 * 3600.0,
    "weekly": 7.0 * 86400.0,
    "monthly": 30.0 * 86400.0,
}

NO_WALL_BEFORE_RESET_MINUTES = 100_800.0  # 70-day named sentinel when window resets before hitting wall
EWMA_FRESH_MAX_AGE_SECONDS = 1800.0
EWMA_MIN_EFFECTIVE_FLOOR = 0.5  # Continuous floor (%/h) preventing 0.05 discontinuity
C_USD_REF = 3.0  # Fixed global USD/1M anchor for cross-pool IIA symmetry at B=1.0


def resolve_tier_preview_protocol(tier: TierConfig, pools: dict[str, PoolConfig]) -> str:
    """Deterministic 4-step protocol resolver for /_status tier preview (never mutates runtime routing)."""
    if tier.preferred_protocol:
        return tier.preferred_protocol
    enabled_cands: list[tuple[float, PoolConfig]] = []
    supported_all: set[str] = set()
    for cand in tier.candidates:
        pool = pools.get(cand.pool)
        if pool is None or not pool.enabled or pool.control_plane_only:
            continue
        protos = list(pool.protocols or [])
        if protos:
            enabled_cands.append((float(cand.priority), pool))
            supported_all.update(protos)
    if "chat_completions" in supported_all:
        return "chat_completions"
    if enabled_cands:
        enabled_cands.sort(key=lambda item: item[0], reverse=True)
        for _, pool in enabled_cands:
            protos = list(pool.protocols or [])
            if protos:
                return protos[0]
    return "chat_completions"


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def parse_iso_dt(value: str | None, fallback_tz: timezone | ZoneInfo = timezone.utc) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=fallback_tz)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def compute_peak_multiplier(
    peak: PeakPricingConfig | None,
    canonical_model: str,
    now_local: datetime,
) -> float:
    if peak is None or not math.isfinite(peak.multiplier) or peak.multiplier <= 1.0:
        return 1.0
    if peak.models and canonical_model not in peak.models:
        return 1.0
    iso_day = now_local.isoweekday()
    prev_iso_day = 7 if iso_day == 1 else iso_day - 1
    now_hm = now_local.hour * 60 + now_local.minute
    for win in peak.windows:
        if "-" not in win:
            continue
        start_s, end_s = win.split("-", 1)
        try:
            sh, sm = (int(x) for x in start_s.strip().split(":"))
            eh, em = (int(x) for x in end_s.strip().split(":"))
        except ValueError:
            continue
        start_hm = sh * 60 + sm
        end_hm = eh * 60 + em
        if start_hm <= end_hm:
            if (not peak.days or iso_day in peak.days) and (start_hm <= now_hm < end_hm):
                return _clamp(float(peak.multiplier), 1.0, 20.0)
        else:
            if now_hm >= start_hm and (not peak.days or iso_day in peak.days):
                return _clamp(float(peak.multiplier), 1.0, 20.0)
            if now_hm < end_hm and (not peak.days or prev_iso_day in peak.days):
                return _clamp(float(peak.multiplier), 1.0, 20.0)
    return 1.0


def compute_window_progress(win: WindowQuota, now_utc: datetime) -> float | None:
    """Return fraction of window elapsed in [0.0, 1.0], or None if resets_at is unavailable."""
    resets_dt = parse_iso_dt(win.resets_at)
    duration = win.window_seconds or DEFAULT_WINDOW_SECONDS.get(win.name)
    if resets_dt is None or not duration or duration <= 0:
        return None
    remaining_s = max(0.0, (resets_dt - now_utc).total_seconds())
    elapsed_ratio = 1.0 - min(1.0, remaining_s / duration)
    return max(0.0, min(1.0, elapsed_ratio))


def is_window_reset_elapsed(win: WindowQuota, now_utc: datetime) -> bool:
    """True when a window has a resets_at timestamp strictly in the past (snapshot predates reset)."""
    resets_dt = parse_iso_dt(win.resets_at)
    return resets_dt is not None and now_utc >= resets_dt


def derive_session_id(headers: dict[str, str], body: dict[str, Any] | None) -> str | None:
    """Derive a canonical session identifier (strips whitespace before truthiness check and normalizes)."""
    lowered = {k.lower(): v for k, v in headers.items()}
    for key in ("x-quota-session", "x-opencode-session", "x-session-id", "x-conversation-id"):
        raw_val = lowered.get(key)
        if raw_val is not None:
            cleaned = str(raw_val).strip()
            if cleaned:
                return normalize_session_id(cleaned, strict=False)
    if not body:
        return None
    seed_parts: list[str] = []
    if isinstance(body.get("system"), str):
        seed_parts.append(body["system"][:512])
    elif isinstance(body.get("instructions"), str):
        seed_parts.append(body["instructions"][:512])

    messages = body.get("messages")
    if isinstance(messages, list) and messages:
        first = messages[0]
        if isinstance(first, dict):
            role = str(first.get("role", ""))
            content = first.get("content", "")
            if isinstance(content, list):
                content = json.dumps(content[:2], ensure_ascii=False, allow_nan=False)
            seed_parts.append(f"{role}:{str(content)[:256]}")
    elif "input" in body:
        inp = body["input"]
        if isinstance(inp, str) and inp:
            seed_parts.append(f"input:{inp[:512]}")
        elif isinstance(inp, list) and inp:
            first = inp[0]
            seed_parts.append(f"input0:{json.dumps(first, ensure_ascii=False, allow_nan=False)[:256]}")

    if not seed_parts:
        return None
    digest = hashlib.sha256("|".join(seed_parts).encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"fp:{digest}"


def estimate_context_tokens(body: dict[str, Any] | None) -> int:
    """Fast character-based token estimate (~3.5 chars/token) supporting Chat, Responses, and Messages."""
    if not body:
        return 0
    try:
        payload = body.get("messages") if body.get("messages") is not None else body.get("input", "")
        sys_part = body.get("system") if body.get("system") is not None else body.get("instructions", "")
        raw_len = len(json.dumps(payload, ensure_ascii=False, allow_nan=False))
        sys_len = len(json.dumps(sys_part, ensure_ascii=False, allow_nan=False))
        return int((raw_len + sys_len) / 3.5)
    except Exception:
        return 0


def resolve_effective_cutoffs(
    pacing_cfg: PacingConfig,
    pool: PoolConfig,
    tier_cand: TierCandidate | None = None,
) -> dict[str, float]:
    """Exact 3-window field mapping matching pacing.py:303-331."""
    c5h = (
        tier_cand.max_5h_pct
        if (tier_cand is not None and tier_cand.max_5h_pct is not None)
        else (pool.five_hour_cutoff_pct if pool.five_hour_cutoff_pct is not None else pacing_cfg.default_5h_cutoff_pct)
    )
    cwk = (
        tier_cand.max_weekly_pct
        if (tier_cand is not None and tier_cand.max_weekly_pct is not None)
        else (pool.weekly_cutoff_pct if pool.weekly_cutoff_pct is not None else pacing_cfg.default_weekly_cutoff_pct)
    )
    cmo = (
        tier_cand.max_monthly_pct
        if (tier_cand is not None and tier_cand.max_monthly_pct is not None)
        else (pool.monthly_cutoff_pct if pool.monthly_cutoff_pct is not None else pacing_cfg.default_monthly_cutoff_pct)
    )
    return {"five_hour": float(c5h), "weekly": float(cwk), "monthly": float(cmo)}


def compute_pace_transition(
    prev_state: str | None,
    prev_pending: str | None,
    prev_hits: int,
    *,
    b_physical: float,
    time_to_wall_minutes: float | None,
    will_hit_wall_before_reset: bool,
) -> tuple[str, str | None, int]:
    """Pure pace-state hysteresis transition (strict precedence: fast_burn > slow_burn > balanced).

    - Entering `fast_burn` via `wall_fast` (<45m and resets after wall) applies immediately.
    - All other state transitions require 2 consecutive valid observations (`pending_hits >= 2`).
    """
    wall_fast = will_hit_wall_before_reset and time_to_wall_minutes is not None and time_to_wall_minutes < 45.0
    cur = prev_state if prev_state in ("fast_burn", "balanced", "slow_burn") else None

    if wall_fast or b_physical < 0.75 or (cur == "fast_burn" and b_physical <= 0.90):
        target = "fast_burn"
    elif b_physical > 1.35 or (cur == "slow_burn" and b_physical >= 1.20):
        target = "slow_burn"
    else:
        target = "balanced"

    if cur is None:
        return target, None, 0
    if target == cur:
        return cur, None, 0
    if target == "fast_burn" and wall_fast:
        return "fast_burn", None, 0

    hits = (prev_hits + 1) if prev_pending == target else 1
    if hits >= 2:
        return target, None, 0
    return cur, target, hits


def evaluate_window_budgets(
    *,
    pool: PoolConfig,
    snap: QuotaSnapshot | None,
    cutoffs: dict[str, float],
    pacing_cfg: PacingConfig,
    ewma_info: dict[str, Any] | None,
    now_utc: datetime,
    tz: timezone | ZoneInfo,
) -> dict[str, Any]:
    """Evaluate per-window pacing, continuous B_physical, reset-aware wall, and continuous exp_boost."""
    if snap is None or not snap.ok:
        return {
            "confidence": "none",
            "b_physical": 1.0,
            "bottleneck_window": None,
            "time_to_wall_minutes": None,
            "will_hit_wall_before_reset": False,
            "wall_display": "unknown",
            "windows": [],
            "is_stale_or_fallback": True,
        }

    fetched_dt = parse_iso_dt(snap.fetched_at, fallback_tz=timezone.utc)
    if fetched_dt is None:
        snapshot_age = float("inf")
    else:
        snapshot_age = max(0.0, (now_utc - fetched_dt).total_seconds())
    is_stale_or_fallback = (snap.source == "fallback") or (snapshot_age > pacing_cfg.stale_snapshot_seconds)

    win_statuses: list[WindowBudgetStatus] = []
    active_b: list[tuple[str, float]] = []
    now_ts = now_utc.timestamp()

    time_to_wall_minutes: float | None = None
    will_hit_wall_before_reset = False
    wall_display = "unknown"

    for wname in ("five_hour", "weekly", "monthly"):
        win = snap.windows.get(wname)
        if win is None:
            continue
        cutoff_w = cutoffs[wname]
        used_w = _clamp(float(win.used_percent), 0.0, 100.0)

        if win.stale:
            win_statuses.append(WindowBudgetStatus(wname, "stale", used_w, cutoff_w))
            continue
        if is_window_reset_elapsed(win, now_utc):
            win_statuses.append(WindowBudgetStatus(wname, "expired", used_w, cutoff_w))
            continue

        resets_dt = parse_iso_dt(win.resets_at)
        if resets_dt is None:
            win_statuses.append(WindowBudgetStatus(wname, "rolling_no_reset", used_w, cutoff_w))
            continue

        remaining_min_w = max(15.0, (resets_dt - now_utc).total_seconds() / 60.0)
        headroom_w = max(0.0, cutoff_w - used_w)
        v_target_w = headroom_w / (remaining_min_w / 60.0)

        ewma_fresh = False
        v_actual = 0.0
        if wname == "five_hour" and ewma_info is not None and not is_stale_or_fallback:
            ewma_reset_dt = parse_iso_dt(ewma_info.get("window_reset_at"))
            last_obs = ewma_info.get("last_observed_at")
            if (
                int(ewma_info.get("sample_count", 0)) >= 1
                and ewma_reset_dt is not None
                and abs(resets_dt.timestamp() - ewma_reset_dt.timestamp()) <= RESET_CYCLE_TOLERANCE_SECONDS
                and last_obs is not None
                and (now_ts - float(last_obs)) <= EWMA_FRESH_MAX_AGE_SECONDS
            ):
                ewma_fresh = True
                v_actual = max(0.0, float(ewma_info.get("ewma_pct_per_hour", 0.0)))

        if ewma_fresh:
            v_effective = max(v_actual, EWMA_MIN_EFFECTIVE_FLOOR)
            b_w = v_target_w / v_effective
            raw_wall = (
                NO_WALL_BEFORE_RESET_MINUTES
                if v_actual <= 0.0
                else min(NO_WALL_BEFORE_RESET_MINUTES, (headroom_w / v_actual) * 60.0)
            )
            will_hit_wall_before_reset = raw_wall < remaining_min_w
            time_to_wall_minutes = raw_wall if will_hit_wall_before_reset else NO_WALL_BEFORE_RESET_MINUTES
            wall_display = (
                f"{round(time_to_wall_minutes)}m" if will_hit_wall_before_reset else "safe (resets before wall)"
            )
        else:
            prog = compute_window_progress(win, now_utc)
            rem_time_ratio = max(0.05, 1.0 - prog) if prog is not None else 0.5
            b_w = max(0.02, headroom_w / max(1e-6, cutoff_w)) / rem_time_ratio

        win_statuses.append(WindowBudgetStatus(wname, "active", used_w, cutoff_w, b_w, remaining_min_w))
        active_b.append((wname, b_w))

    if is_stale_or_fallback or not active_b:
        return {
            "confidence": "none",
            "b_physical": 1.0,
            "bottleneck_window": None,
            "time_to_wall_minutes": None,
            "will_hit_wall_before_reset": False,
            "wall_display": "unknown",
            "windows": win_statuses,
            "is_stale_or_fallback": is_stale_or_fallback,
        }

    bottleneck_window, b_raw = min(active_b, key=lambda kv: kv[1])

    # Continuous expiring-plan boost (zero jump at 0.01, 14d, 15%, 30m, 90m)
    exp_boost = 1.0
    exp_str = (snap.expires_at if snap.expires_at else None) or pool.expires_at
    exp_dt = parse_iso_dt(exp_str, fallback_tz=tz)
    if exp_dt is not None and exp_dt > now_utc:
        days_left = (exp_dt - now_utc).total_seconds() / 86400.0
        mo_or_wk = snap.windows.get("monthly") or snap.windows.get("weekly")
        rem_pct = mo_or_wk.remaining_percent if mo_or_wk is not None else 0.0
        time_factor = _clamp((14.0 - days_left) / 14.0, 0.0, 1.0)
        rem_factor = _clamp((rem_pct - 15.0) / 85.0, 0.0, 1.0)
        wall_guard = (
            0.0
            if time_to_wall_minutes is None
            else _clamp((time_to_wall_minutes - 30.0) / 60.0, 0.0, 1.0)
        )
        exp_boost = 1.0 + 0.5 * time_factor * rem_factor * wall_guard

    b_physical = _clamp(b_raw * exp_boost, 0.25, 4.0)
    confidence = "high" if time_to_wall_minutes is not None else "medium"
    return {
        "confidence": confidence,
        "b_physical": b_physical,
        "bottleneck_window": bottleneck_window,
        "time_to_wall_minutes": time_to_wall_minutes,
        "will_hit_wall_before_reset": will_hit_wall_before_reset,
        "wall_display": wall_display,
        "windows": win_statuses,
        "is_stale_or_fallback": False,
    }


def compute_multiturn_costs(
    *,
    current_prof: ModelProfile,
    current_norm_cost: float,
    current_peak: float,
    target_prof: ModelProfile,
    target_norm_cost: float,
    target_peak: float,
    cost_basis: str,
    c_ref: float,
    task: str,
    context_tokens: int,
    horizon_turns: int,
    delta_in: int,
    delta_out: int,
) -> tuple[float, float, float, float]:
    """Closed-form per-turn StayCost vs SwitchCost (returns stay, switch, abs_savings, net_savings_ratio)."""
    if c_ref == 0.0:
        return 0.0, 0.0, 0.0, 0.0

    r_in = TASK_INPUT_RATIO.get(task, TASK_INPUT_RATIO["general"])

    def _unit_rates(prof: ModelProfile, norm_c: float, peak: float, prompt_in: int) -> tuple[float, float]:
        ctx_mult = (
            prof.long_context_multiplier
            if (prof.long_context_threshold is not None and prompt_in >= prof.long_context_threshold)
            else 1.0
        )
        scale = peak * ctx_mult
        if cost_basis == "usd":
            return (prof.input_price_per_mtok / c_ref) * scale, (prof.output_price_per_mtok / c_ref) * scale
        rho = (
            _clamp(prof.output_price_per_mtok / prof.input_price_per_mtok, 1.0, 10.0)
            if prof.input_price_per_mtok > 0.0
            else 4.0
        )
        u_in = (norm_c * scale) / (r_in + (1.0 - r_in) * rho)
        return u_in, rho * u_in

    def _warm_turn(prof: ModelProfile, norm_c: float, peak: float, prefix_i: int) -> float:
        prompt_in_i = prefix_i + delta_in
        u_in, u_out = _unit_rates(prof, norm_c, peak, prompt_in_i)
        s = 1.0 if prof.cache_supported else 0.0
        d = prof.cache_read_discount
        w = prof.cache_write_multiplier if prof.cache_supported else 1.0
        in_cost = ((1.0 - s * d) * prefix_i + w * delta_in) * u_in
        out_cost = delta_out * u_out
        return (in_cost + out_cost) / 1_000_000.0

    def _cold_turn0(prof: ModelProfile, norm_c: float, peak: float, prefix_0: int) -> float:
        prompt_in_0 = prefix_0 + delta_in
        u_in, u_out = _unit_rates(prof, norm_c, peak, prompt_in_0)
        w = prof.cache_write_multiplier if prof.cache_supported else 1.0
        in_cost = (w * prompt_in_0) * u_in
        out_cost = delta_out * u_out
        return (in_cost + out_cost) / 1_000_000.0

    preserve = (
        current_prof.cache_supported
        and target_prof.cache_supported
        and current_prof.cache_scope == "pool"
        and target_prof.cache_scope == "pool"
    )

    stay_total = 0.0
    switch_total = 0.0
    for i in range(horizon_turns):
        prefix_i = context_tokens + i * (delta_in + delta_out)
        stay_total += _warm_turn(current_prof, current_norm_cost, current_peak, prefix_i)
        if i == 0 and not preserve:
            switch_total += _cold_turn0(target_prof, target_norm_cost, target_peak, prefix_i)
        else:
            switch_total += _warm_turn(target_prof, target_norm_cost, target_peak, prefix_i)

    abs_savings = stay_total - switch_total
    net_ratio = 0.0 if stay_total <= 0.0 else (abs_savings / stay_total)
    return stay_total, switch_total, abs_savings, net_ratio


class PacingRouter:
    """Scores and selects (pool, model) candidates using Tiered Pacing + EWMA burn-rate prediction."""

    def __init__(self, config: RouterConfig, store: StateStore) -> None:
        self.config = config
        self.store = store
        try:
            self.tz: timezone | ZoneInfo = ZoneInfo(config.server.timezone)
        except Exception:
            self.tz = timezone.utc
        # Strict leaf lock: guards pure in-memory family state only, never held across network or SQLite I/O.
        self._tier_family_lock = threading.RLock()
        self._family_seq: int = 0
        self._tier_confirmed_family: dict[str, tuple[str, float, int]] = {}
        self._tier_inflight_family: dict[str, dict[int, tuple[str, float]]] = {}
        self._warmup_confirmed_families()

    def _resolve_model_family(
        self,
        pool: PoolConfig | None,
        model_id: str,
        *,
        builtin_catalog: dict[str, dict[str, Any]] | None = None,
        user_catalog: dict[str, dict[str, Any]] | None = None,
    ) -> str:
        if not model_id:
            return "unknown"
        try:
            prof = resolve_model_profile(
                model_id,
                pool_overrides=pool.model_overrides if pool else None,
                pool_costs=pool.model_costs if pool else None,
                user_catalog=user_catalog,
                builtin_catalog=builtin_catalog,
            )
            return prof.family or "unknown"
        except Exception:
            return "unknown"

    def _warmup_confirmed_families(self) -> None:
        """Warm up confirmed tier families from recent 2xx SQLite events (outside leaf lock)."""
        ttl = float(self.config.pacing.session_ttl_seconds)
        now_ts = time.time()
        builtin_cat = load_builtin_catalog()
        user_cat, _ = load_user_catalog()
        for tname in self.config.tiers:
            try:
                latest = self.store.get_latest_tier_2xx_model(tname, min_ts=now_ts - ttl)
            except Exception:
                latest = None
            if not latest:
                continue
            pool_id, model_id, ts = latest
            fam = self._resolve_model_family(
                self.config.pools.get(pool_id),
                model_id,
                builtin_catalog=builtin_cat,
                user_catalog=user_cat,
            )
            if fam and fam != "unknown":
                with self._tier_family_lock:
                    self._family_seq += 1
                    self._tier_confirmed_family[tname] = (fam, ts, self._family_seq)

    def begin_tier_family(self, tier: str, family: str, now_ts: float | None = None) -> int:
        """Allocate a monotonic CAS token and record an in-flight tier family."""
        ts = now_ts if now_ts is not None else time.time()
        with self._tier_family_lock:
            self._family_seq += 1
            token = self._family_seq
            if family and family != "unknown":
                bucket = self._tier_inflight_family.setdefault(tier, {})
                bucket[token] = (family, ts)
            return token

    def update_tier_family(self, tier: str, token: int, family: str, now_ts: float | None = None) -> None:
        """Update the active family for an in-flight CAS token during failover."""
        ts = now_ts if now_ts is not None else time.time()
        with self._tier_family_lock:
            bucket = self._tier_inflight_family.setdefault(tier, {})
            if family and family != "unknown":
                bucket[token] = (family, ts)
            else:
                bucket.pop(token, None)

    def confirm_tier_family(self, tier: str, token: int, family: str, now_ts: float | None = None) -> None:
        """Remove in-flight token and monotonically advance confirmed family on 2xx."""
        ts = now_ts if now_ts is not None else time.time()
        with self._tier_family_lock:
            bucket = self._tier_inflight_family.get(tier)
            if bucket is not None:
                bucket.pop(token, None)
                if not bucket:
                    self._tier_inflight_family.pop(tier, None)
            if not family or family == "unknown":
                return
            existing = self._tier_confirmed_family.get(tier)
            if existing is None or ts > existing[1] or (ts == existing[1] and token > existing[2]):
                self._tier_confirmed_family[tier] = (family, ts, token)

    def rollback_tier_family(self, tier: str, token: int) -> None:
        """Idempotently drop an in-flight CAS token; NEVER overwrites confirmed family."""
        with self._tier_family_lock:
            bucket = self._tier_inflight_family.get(tier)
            if bucket is not None:
                bucket.pop(token, None)
                if not bucket:
                    self._tier_inflight_family.pop(tier, None)

    def get_active_tier_family(
        self,
        tier: str,
        now_ts: float | None = None,
        ttl: float | None = None,
        *,
        builtin_catalog: dict[str, dict[str, Any]] | None = None,
        user_catalog: dict[str, dict[str, Any]] | None = None,
    ) -> str | None:
        """Read active family: fresh in_flight -> fresh confirmed -> cross-process SQLite 2xx fallback."""
        ts = now_ts if now_ts is not None else time.time()
        eff_ttl = float(ttl if ttl is not None else self.config.pacing.session_ttl_seconds)
        with self._tier_family_lock:
            bucket = self._tier_inflight_family.get(tier)
            if bucket:
                expired_tokens = [tok for tok, (_, t0) in bucket.items() if (ts - t0) > eff_ttl]
                for tok in expired_tokens:
                    bucket.pop(tok, None)
                if bucket:
                    best_tok = max(bucket.keys(), key=lambda tok: (bucket[tok][1], tok))
                    return bucket[best_tok][0]
                self._tier_inflight_family.pop(tier, None)
            conf = self._tier_confirmed_family.get(tier)
            if conf is not None and (ts - conf[1]) <= eff_ttl:
                return conf[0]

        # Cross-process read fallback outside leaf lock
        try:
            latest = self.store.get_latest_tier_2xx_model(tier, min_ts=ts - eff_ttl)
        except Exception:
            latest = None
        if latest:
            pool_id, model_id, _ = latest
            fam = self._resolve_model_family(
                self.config.pools.get(pool_id),
                model_id,
                builtin_catalog=builtin_catalog,
                user_catalog=user_catalog,
            )
            if fam and fam != "unknown":
                return fam
        return None

    def _is_pool_statically_healthy(
        self,
        pool: PoolConfig,
        cand: TierCandidate,
        snapshots: dict[str, QuotaSnapshot],
        now_utc: datetime,
    ) -> bool:
        if not pool.enabled:
            return False
        now_ts = now_utc.timestamp()
        if self.store.get_cooldown_remaining(pool.pool_id, cand.model, now_ts=now_ts) > 0:
            return False
        snap = snapshots.get(pool.pool_id)
        exp_str = (snap.expires_at if snap and snap.expires_at else None) or pool.expires_at
        exp_dt = parse_iso_dt(exp_str, fallback_tz=self.tz)
        if exp_dt is not None and now_utc >= exp_dt:
            return False
        if snap and snap.throttled_until:
            th_dt = parse_iso_dt(snap.throttled_until, fallback_tz=self.tz)
            if th_dt and now_utc < th_dt:
                return False
        cutoffs = resolve_effective_cutoffs(self.config.pacing, pool, cand)
        windows = snap.windows if (snap and snap.ok) else {}
        for wname, cutoff in cutoffs.items():
            win = windows.get(wname)
            if win is None or is_window_reset_elapsed(win, now_utc):
                continue
            if win.exceeded or win.used_percent >= cutoff:
                return False
        return True

    def resolve_peer_active_family(
        self,
        peer: str,
        *,
        session_id: str | None,
        snapshots: dict[str, QuotaSnapshot],
        now_utc: datetime,
        builtin_catalog: dict[str, dict[str, Any]] | None = None,
        user_catalog: dict[str, dict[str, Any]] | None = None,
    ) -> str | None:
        """1-hop deterministic peer family resolver (never substitutes caller's protocol)."""
        peer_tier = self.config.tiers.get(peer)
        if peer_tier is None:
            return None
        now_ts = now_utc.timestamp()

        # Step 1: session_pins hit for peer:session_id
        if session_id:
            pin = self.store.get_session_pin(f"{peer}:{session_id}", now_ts=now_ts)
            if pin:
                fam = self._resolve_model_family(
                    self.config.pools.get(pin[0]),
                    pin[1],
                    builtin_catalog=builtin_catalog,
                    user_catalog=user_catalog,
                )
                if fam and fam != "unknown":
                    return fam

        # Step 2: in_flight -> confirmed -> cross-process SQLite fallback
        fam = self.get_active_tier_family(
            peer,
            now_ts=now_ts,
            ttl=float(self.config.pacing.session_ttl_seconds),
            builtin_catalog=builtin_catalog,
            user_catalog=user_catalog,
        )
        if fam and fam != "unknown":
            return fam

        # Step 3: deterministic static fallback using peer's own preferred_protocol (or protocol-agnostic health)
        sorted_cands = sorted(peer_tier.candidates, key=lambda c: float(c.priority), reverse=True)
        for cand in sorted_cands:
            pool = self.config.pools.get(cand.pool)
            if pool is None or not self._is_pool_statically_healthy(pool, cand, snapshots, now_utc):
                continue
            if peer_tier.preferred_protocol and not pool.control_plane_only:
                if peer_tier.preferred_protocol not in (pool.protocols or []):
                    continue
            model_name = cand.model or str(pool.options.get("active_model") or "")
            fam = self._resolve_model_family(
                pool,
                model_name,
                builtin_catalog=builtin_catalog,
                user_catalog=user_catalog,
            )
            if fam and fam != "unknown":
                return fam

        # Step 4: unknown -> skip penalty
        return None

    def get_effective_preference_bias(self) -> float:
        """Read runtime_preferences['preference_bias'] from SQLite (overriding config.toml default)."""
        val = self.store.get_runtime_preference("preference_bias", None)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
            return _clamp(float(val), -1.0, 1.0)
        return _clamp(float(self.config.pacing.preference_bias), -1.0, 1.0)

    def resolve_tier_and_candidates(
        self,
        requested_model: str,
        *,
        protocol: str,
        explicit_tier: str | None = None,
        body: dict[str, Any] | None = None,
        include_control_plane: bool = False,
    ) -> tuple[str, bool, list[TierCandidate]]:
        """Resolve (tier_name, sticky, candidates); fails closed on unknown explicit tiers."""
        if explicit_tier is not None and explicit_tier != "":
            if explicit_tier in self.config.tiers:
                tier = self.config.tiers[explicit_tier]
                return tier.name, tier.sticky, list(tier.candidates)
            return f"unknown:{explicit_tier}", False, []

        for prefix in ("auto:", "tier/"):
            if requested_model.startswith(prefix):
                tname = requested_model[len(prefix) :].strip()
                if tname in self.config.tiers:
                    tier = self.config.tiers[tname]
                    return tier.name, tier.sticky, list(tier.candidates)
                return f"unknown:{tname}", False, []

        if requested_model in ("auto", ""):
            est_tokens = estimate_context_tokens(body)
            if est_tokens >= 32000 and "long" in self.config.tiers:
                tier = self.config.tiers["long"]
                return tier.name, tier.sticky, list(tier.candidates)
            if "fast" in self.config.tiers:
                tier = self.config.tiers["fast"]
                return tier.name, tier.sticky, list(tier.candidates)
            if self.config.tiers:
                first_tier = next(iter(self.config.tiers.values()))
                return first_tier.name, first_tier.sticky, list(first_tier.candidates)

        concrete_cands: list[TierCandidate] = []
        for pool_id, pool in self.config.pools.items():
            if not pool.enabled:
                continue
            if pool.control_plane_only and not include_control_plane:
                continue
            if not include_control_plane and protocol not in pool.protocols:
                continue
            if pool.supports_model(requested_model):
                canonical = pool.resolve_canonical_model(requested_model)
                concrete_cands.append(TierCandidate(pool=pool_id, model=canonical, priority=10.0))
        if concrete_cands:
            return f"model:{requested_model}", True, concrete_cands

        return "unmatched", False, []

    def score_candidate(
        self,
        cand: TierCandidate,
        *,
        tier_name: str,
        protocol: str,
        include_control_plane: bool,
        snapshots: dict[str, QuotaSnapshot],
        now_utc: datetime,
        now_local: datetime,
        sticky_target: tuple[str, str] | None = None,
        tier_cfg: TierConfig | None = None,
        avoided_families: set[str] | None = None,
        context_tokens: int = 0,
        builtin_catalog: dict[str, dict[str, Any]] | None = None,
        user_catalog: dict[str, dict[str, Any]] | None = None,
    ) -> CandidateScore:
        pool = self.config.pools.get(cand.pool)
        if pool is None or not pool.enabled:
            return CandidateScore(
                pool_id=cand.pool,
                model=cand.model,
                upstream_model=cand.model,
                tier=tier_name,
                eligible=False,
                score=-1e9,
                reason="pool_disabled_or_missing",
            )

        upstream_model = pool.resolve_upstream_model(cand.model)
        prof = resolve_model_profile(
            cand.model,
            pool_overrides=pool.model_overrides,
            pool_costs=pool.model_costs,
            user_catalog=user_catalog,
            builtin_catalog=builtin_catalog,
        )
        cand_family = prof.family or "unknown"

        if pool.control_plane_only and not include_control_plane:
            return CandidateScore(
                pool_id=pool.pool_id,
                model=cand.model,
                upstream_model=upstream_model,
                tier=tier_name,
                eligible=False,
                score=-1e9,
                reason="control_plane_only",
                control_plane_only=True,
                family=cand_family,
            )

        if not pool.control_plane_only and not include_control_plane and protocol not in pool.protocols:
            return CandidateScore(
                pool_id=pool.pool_id,
                model=cand.model,
                upstream_model=upstream_model,
                tier=tier_name,
                eligible=False,
                score=-1e9,
                reason=f"protocol_unsupported({protocol})",
                family=cand_family,
            )

        now_ts = now_utc.timestamp()
        cooldown_rem = self.store.get_cooldown_remaining(pool.pool_id, cand.model, now_ts=now_ts)
        if cooldown_rem > 0:
            return CandidateScore(
                pool_id=pool.pool_id,
                model=cand.model,
                upstream_model=upstream_model,
                tier=tier_name,
                eligible=False,
                score=-1e6,
                reason=f"cooldown({int(math.ceil(cooldown_rem))}s)",
                control_plane_only=pool.control_plane_only,
                cooldown_remaining_seconds=cooldown_rem,
                family=cand_family,
            )

        snap = snapshots.get(pool.pool_id)
        exp_str = (snap.expires_at if snap and snap.expires_at else None) or pool.expires_at
        exp_dt = parse_iso_dt(exp_str, fallback_tz=self.tz)
        if exp_dt is not None and now_utc >= exp_dt:
            return CandidateScore(
                pool_id=pool.pool_id,
                model=cand.model,
                upstream_model=upstream_model,
                tier=tier_name,
                eligible=False,
                score=-1e9,
                reason="plan_expired",
                control_plane_only=pool.control_plane_only,
                family=cand_family,
            )

        if snap and snap.throttled_until:
            th_dt = parse_iso_dt(snap.throttled_until, fallback_tz=self.tz)
            if th_dt and now_utc < th_dt:
                rem = (th_dt - now_utc).total_seconds()
                return CandidateScore(
                    pool_id=pool.pool_id,
                    model=cand.model,
                    upstream_model=upstream_model,
                    tier=tier_name,
                    eligible=False,
                    score=-1e6,
                    reason=f"throttled({int(math.ceil(rem))}s)",
                    control_plane_only=pool.control_plane_only,
                    cooldown_remaining_seconds=rem,
                    family=cand_family,
                )

        cutoffs = resolve_effective_cutoffs(self.config.pacing, pool, cand)
        windows = snap.windows if (snap and snap.ok) else {}
        for wname, cutoff in cutoffs.items():
            win = windows.get(wname)
            if win is None or is_window_reset_elapsed(win, now_utc):
                continue
            if win.exceeded or win.used_percent >= cutoff:
                return CandidateScore(
                    pool_id=pool.pool_id,
                    model=cand.model,
                    upstream_model=upstream_model,
                    tier=tier_name,
                    eligible=False,
                    score=-1e5,
                    reason=f"{wname}_cutoff({win.used_percent:.1f}%>={cutoff:.1f}%)",
                    control_plane_only=pool.control_plane_only,
                    family=cand_family,
                )

        # Cross-family hard gate (strict_cross_family=True)
        family_conflict = bool(avoided_families and cand_family != "unknown" and cand_family in avoided_families)
        if family_conflict and tier_cfg is not None and tier_cfg.strict_cross_family:
            return CandidateScore(
                pool_id=pool.pool_id,
                model=cand.model,
                upstream_model=upstream_model,
                tier=tier_name,
                eligible=False,
                score=-1e5,
                reason=f"cross_family_conflict({cand_family})",
                control_plane_only=pool.control_plane_only,
                family=cand_family,
            )

        score = float(cand.priority) * 10.0
        reasons: list[str] = [f"prio={cand.priority:g}"]

        window_weights = {"monthly": 0.45, "weekly": 0.35, "five_hour": 0.20}
        weighted_gap = 0.0
        total_w = 0.0
        for wname, weight in window_weights.items():
            win = windows.get(wname)
            if win is None or is_window_reset_elapsed(win, now_utc):
                continue
            used_ratio = max(0.0, min(1.0, win.used_percent / 100.0))
            progress = compute_window_progress(win, now_utc)
            gap = ((1.0 - used_ratio) - 0.5) if progress is None else (progress - used_ratio)
            weighted_gap += weight * gap
            total_w += weight

        pace_gap = (weighted_gap / total_w) if total_w > 0 else 0.0
        score += pace_gap * 40.0
        reasons.append(f"pace_gap={pace_gap:+.2f}")

        if exp_dt is not None:
            days_left = max(0.1, (exp_dt - now_utc).total_seconds() / 86400.0)
            mo_win = windows.get("monthly")
            rem_ratio = (mo_win.remaining_percent / 100.0) if mo_win else 0.5
            if days_left <= 30.0 and rem_ratio > 0.05:
                urgency = min(35.0, (rem_ratio / max(1.0, days_left / 7.0)) * 18.0)
                score += urgency
                reasons.append(f"exp_boost=+{urgency:.1f}({days_left:.0f}d)")

        burn_rate = self.store.get_burn_rate(pool.pool_id, "five_hour")
        time_to_wall_min: float | None = None
        fh_win = windows.get("five_hour")
        if fh_win is not None and not is_window_reset_elapsed(fh_win, now_utc) and burn_rate > 0.01:
            headroom_to_cutoff = max(0.0, cutoffs["five_hour"] - fh_win.used_percent)
            time_to_wall_min = (headroom_to_cutoff / burn_rate) * 60.0
            horizon = self.config.pacing.wall_horizon_minutes
            if time_to_wall_min < horizon:
                wall_penalty = ((horizon - time_to_wall_min) / max(1.0, horizon)) * 45.0
                score -= wall_penalty
                reasons.append(f"wall_pen=-{wall_penalty:.1f}({time_to_wall_min:.0f}m)")

        peak_mult = compute_peak_multiplier(pool.peak_pricing, cand.model, now_local)
        if peak_mult > 1.0:
            peak_penalty = (peak_mult - 1.0) * 28.0
            score -= peak_penalty
            reasons.append(f"peak_{peak_mult:g}x=-{peak_penalty:.1f}")

        if snap is None or not snap.ok:
            score -= 8.0
            reasons.append("probe_unverified=-8")

        sticky_hit = False
        if sticky_target is not None and sticky_target == (pool.pool_id, cand.model):
            sticky_hit = True
            sticky_bonus = (
                20.0
                if (time_to_wall_min is not None and time_to_wall_min < self.config.pacing.wall_horizon_minutes)
                else 50.0
            )
            score += sticky_bonus
            reasons.append(f"sticky=+{sticky_bonus:g}")

        # Role-aware unbiased cross-pool fusion (explicit opt-in via role_score_weight > 0)
        if tier_cfg is not None and tier_cfg.role_score_weight > 0.0:
            q_task = compute_task_quality(prof, tier_cfg.task)
            if pool.probe == "metering":
                r_in = TASK_INPUT_RATIO.get(tier_cfg.task, 0.70)
                raw_usd = max(0.0, r_in * prof.input_price_per_mtok + (1.0 - r_in) * prof.output_price_per_mtok)
                c_usd_norm = _clamp(raw_usd / C_USD_REF, 0.0, 20.0)
                over_usd = max(0.0, c_usd_norm - 1.0)
                cost_pen = min(45.0, 4.0 * math.log1p(over_usd) + 3.0 * math.log1p(c_usd_norm))
            else:
                m_cost = max(0.0, float(pool.model_costs.get(cand.model, prof.credit_multiplier)))
                ctx_mult = (
                    _clamp(prof.long_context_multiplier, 1.0, 20.0)
                    if (prof.long_context_threshold is not None and context_tokens >= prof.long_context_threshold)
                    else 1.0
                )
                c_fixed = _clamp(m_cost * peak_mult * ctx_mult, 0.0, 20.0)
                ewma_info = self.store.get_burn_rate_info(pool.pool_id, "five_hour")
                b_info = evaluate_window_budgets(
                    pool=pool,
                    snap=snap,
                    cutoffs=cutoffs,
                    pacing_cfg=self.config.pacing,
                    ewma_info=ewma_info,
                    now_utc=now_utc,
                    tz=self.tz,
                )
                eff_bias = self.get_effective_preference_bias()
                b_score = _clamp(b_info["b_physical"] * (2.0 ** (0.6 * eff_bias)), 0.25, 4.0)
                b_safe = max(0.25, b_score)
                over = max(0.0, (c_fixed - b_safe) / b_safe)
                cost_pen = min(
                    45.0,
                    (4.0 / b_safe) * math.log1p(over) + (3.0 / max(0.5, b_safe)) * math.log1p(c_fixed),
                )
            s_role = tier_cfg.role_score_weight * _clamp((q_task - 75.0) - cost_pen, -35.0, 25.0)
            if math.isfinite(s_role):
                score += s_role
                reasons.append(f"role({tier_cfg.task})={s_role:+.1f}")

        # Cross-family soft penalty
        if family_conflict and tier_cfg is not None:
            s_family = -float(tier_cfg.family_conflict_penalty)
            if math.isfinite(s_family):
                score += s_family
                reasons.append(f"family_conflict({cand_family})={s_family:+.1f}")

        if not math.isfinite(score):
            score = -1e9
            reasons.append("non_finite_score_clamped")

        return CandidateScore(
            pool_id=pool.pool_id,
            model=cand.model,
            upstream_model=upstream_model,
            tier=tier_name,
            eligible=True,
            score=score,
            reason=", ".join(reasons),
            pace_gap=pace_gap,
            burn_rate_pct_per_hour=burn_rate,
            time_to_wall_minutes=time_to_wall_min,
            peak_multiplier=peak_mult,
            sticky_hit=sticky_hit,
            control_plane_only=pool.control_plane_only,
            family=cand_family,
        )

    def route(
        self,
        requested_model: str,
        *,
        protocol: str = "chat_completions",
        explicit_tier: str | None = None,
        override_model: str | None = None,
        override_pool: str | None = None,
        session_id: str | None = None,
        body: dict[str, Any] | None = None,
        include_control_plane: bool = False,
        now_utc: datetime | None = None,
    ) -> RouteDecision:
        now_u = now_utc or datetime.now(timezone.utc)
        now_l = now_u.astimezone(self.tz)
        snapshots = self.store.get_all_snapshots()
        builtin_cat = load_builtin_catalog()
        user_cat, _ = load_user_catalog()

        if override_pool and override_pool in self.config.pools:
            pool = self.config.pools[override_pool]
            model_name = override_model or requested_model
            cand = TierCandidate(pool=pool.pool_id, model=model_name, priority=100.0)
            cs = self.score_candidate(
                cand,
                tier_name="override",
                protocol=protocol,
                include_control_plane=include_control_plane,
                snapshots=snapshots,
                now_utc=now_u,
                now_local=now_l,
                builtin_catalog=builtin_cat,
                user_catalog=user_cat,
            )
            return RouteDecision(
                requested_model=requested_model,
                resolved_tier="override",
                protocol=protocol,
                session_id=session_id,
                selected=cs if cs.eligible else None,
                ranked_candidates=[cs],
                override_used=True,
            )

        effective_model = override_model or requested_model
        tier_name, sticky, candidates = self.resolve_tier_and_candidates(
            effective_model,
            protocol=protocol,
            explicit_tier=explicit_tier,
            body=body,
            include_control_plane=include_control_plane,
        )
        tier_cfg = self.config.tiers.get(tier_name)
        ctx_tokens = estimate_context_tokens(body)

        avoided_families: set[str] = set()
        if tier_cfg is not None and tier_cfg.avoid_same_family_as:
            for peer in tier_cfg.avoid_same_family_as:
                pfam = self.resolve_peer_active_family(
                    peer,
                    session_id=session_id,
                    snapshots=snapshots,
                    now_utc=now_u,
                    builtin_catalog=builtin_cat,
                    user_catalog=user_cat,
                )
                if pfam and pfam != "unknown":
                    avoided_families.add(pfam)

        sticky_target: tuple[str, str] | None = None
        if sticky and session_id:
            sticky_target = self.store.get_session_pin(f"{tier_name}:{session_id}", now_ts=now_u.timestamp())

        scored = [
            self.score_candidate(
                c,
                tier_name=tier_name,
                protocol=protocol,
                include_control_plane=include_control_plane,
                snapshots=snapshots,
                now_utc=now_u,
                now_local=now_l,
                sticky_target=sticky_target,
                tier_cfg=tier_cfg,
                avoided_families=avoided_families,
                context_tokens=ctx_tokens,
                builtin_catalog=builtin_cat,
                user_catalog=user_cat,
            )
            for c in candidates
        ]
        scored.sort(key=lambda s: (s.eligible, s.score), reverse=True)
        eligible = [s for s in scored if s.eligible]
        selected = eligible[0] if eligible else None

        retry_after: int | None = None
        error_code: str | None = None
        if selected is None:
            cooldowns = [s.cooldown_remaining_seconds for s in scored if s.cooldown_remaining_seconds > 0]
            retry_after = int(math.ceil(min(cooldowns))) if cooldowns else self.config.pacing.default_cooldown_seconds
            if (
                tier_cfg is not None
                and tier_cfg.strict_cross_family
                and avoided_families
                and any(s.reason.startswith("cross_family_conflict(") for s in scored)
            ):
                error_code = "cross_family_exhausted"
        elif sticky and session_id:
            self.store.set_session_pin(
                f"{tier_name}:{session_id}",
                tier_name,
                selected.pool_id,
                selected.model,
                self.config.pacing.session_ttl_seconds,
                now_ts=now_u.timestamp(),
            )

        return RouteDecision(
            requested_model=requested_model,
            resolved_tier=tier_name,
            protocol=protocol,
            session_id=session_id,
            selected=selected,
            ranked_candidates=scored,
            override_used=bool(override_model),
            retry_after_seconds=retry_after,
            error_code=error_code,
            avoided_families=sorted(avoided_families),
        )

    # --- Per-Pool Advisory Model Recommendation Engine (v9, strictly SELECT-only) ---

    def recommend_pool_models(
        self,
        pool_id: str,
        *,
        task: str = "general",
        tier: str | None = None,
        protocol: str | None = None,
        include_control_plane: bool = True,
        context_tokens: int = 0,
        current_model: str | None = None,
        session_id: str | None = None,
        preference_bias: float | None = None,
        now_utc: datetime | None = None,
        user_catalog: dict[str, dict[str, Any]] | None = None,
    ) -> PoolModelRecommendation:
        """Strictly read-only (SELECT-only) per-pool burn-rate & Pareto model advisor."""
        if pool_id not in self.config.pools:
            raise KeyError(f"Unknown pool: {pool_id}")

        pool = self.config.pools[pool_id]
        pacing_cfg = self.config.pacing
        now_u = now_utc or datetime.now(timezone.utc)
        now_l = now_u.astimezone(self.tz)
        now_ts = now_u.timestamp()
        eff_bias = (
            _clamp(float(preference_bias), -1.0, 1.0)
            if preference_bias is not None
            else self.get_effective_preference_bias()
        )
        eff_task = task if task in TASK_INPUT_RATIO else "general"
        norm_sid = normalize_session_id(session_id, strict=False)

        # Build candidate map (canonical_id -> TierCandidate | None)
        tier_cand_map: dict[str, TierCandidate] = {}
        if tier and tier in self.config.tiers:
            for tc in self.config.tiers[tier].candidates:
                if tc.pool == pool_id:
                    canon = pool.resolve_canonical_model(tc.model)
                    tier_cand_map[canon] = tc

        canonical_models = list(tier_cand_map.keys()) if (tier and tier_cand_map) else list(pool.models.keys())
        if not canonical_models:
            return PoolModelRecommendation(
                pool_id=pool_id,
                display_name=pool.display_name,
                task=eff_task,
                status="pool_exhausted",
                pace_state="throttled_or_exhausted",
                confidence="none",
                b_physical=1.0,
                b_score=1.0,
                preference_bias=eff_bias,
                reason="no_models_configured",
                active_session=(
                    ActiveSessionAdvice(action="switch_pool", current_model=current_model, reason="no_models_configured")
                    if current_model
                    else None
                ),
            )

        builtin_cat = load_builtin_catalog()
        user_cat = user_catalog if user_catalog is not None else load_user_catalog()[0]

        # Resolve profiles & normalize costs first (Status Priority #1: cost_model_error)
        profiles: dict[str, ModelProfile] = {}
        try:
            for mid in canonical_models:
                profiles[mid] = resolve_model_profile(
                    mid,
                    pool_overrides=pool.model_overrides,
                    pool_costs=pool.model_costs,
                    user_catalog=user_cat,
                    builtin_catalog=builtin_cat,
                )
        except ValueError as exc:
            return PoolModelRecommendation(
                pool_id=pool_id,
                display_name=pool.display_name,
                task=eff_task,
                status="cost_model_error",
                pace_state="balanced",
                confidence="none",
                b_physical=1.0,
                b_score=1.0,
                preference_bias=eff_bias,
                reason=f"cost_model_error:{exc}",
                active_session=(
                    ActiveSessionAdvice(action="keep", current_model=current_model, reason=f"cost_model_error:{exc}")
                    if current_model
                    else None
                ),
            )

        cost_basis, c_ref, norm_costs, cost_err = normalize_pool_costs(
            profiles,
            billing_mode=pool.billing_mode,
            has_explicit_model_costs=bool(pool.model_costs),
            task=eff_task,
        )
        if cost_err:
            return PoolModelRecommendation(
                pool_id=pool_id,
                display_name=pool.display_name,
                task=eff_task,
                status="cost_model_error",
                pace_state="balanced",
                confidence="none",
                b_physical=1.0,
                b_score=1.0,
                preference_bias=eff_bias,
                cost_basis=cost_basis,
                c_ref=c_ref,
                reason=cost_err,
                active_session=(
                    ActiveSessionAdvice(action="keep", current_model=current_model, reason=cost_err)
                    if current_model
                    else None
                ),
            )

        snap = self.store.get_snapshot(pool_id)
        ewma_info = self.store.get_burn_rate_info(pool_id, "five_hour")
        pool_cutoffs = resolve_effective_cutoffs(pacing_cfg, pool, None)
        pool_budget = evaluate_window_budgets(
            pool=pool,
            snap=snap,
            cutoffs=pool_cutoffs,
            pacing_cfg=pacing_cfg,
            ewma_info=ewma_info,
            now_utc=now_u,
            tz=self.tz,
        )

        # Pool-level hard gates
        snapshot_unavailable = snap is None or not snap.ok
        exp_str = (snap.expires_at if (snap and snap.expires_at) else None) or pool.expires_at
        exp_dt = parse_iso_dt(exp_str, fallback_tz=self.tz)
        pool_expired = exp_dt is not None and now_u >= exp_dt
        th_dt = parse_iso_dt(snap.throttled_until, fallback_tz=self.tz) if (snap and snap.throttled_until) else None
        pool_throttled = th_dt is not None and now_u < th_dt
        any_window_exceeded = False
        if snap and snap.ok:
            for win in snap.windows.values():
                if not is_window_reset_elapsed(win, now_u) and win.exceeded:
                    any_window_exceeded = True
                    break

        # Cache per-cutoff budget evaluations
        budget_cache: dict[str, dict[str, Any]] = {
            cutoff_sig(pool_cutoffs["five_hour"], pool_cutoffs["weekly"], pool_cutoffs["monthly"]): pool_budget
        }

        def _budget_for_cutoffs(cutoffs: dict[str, float]) -> dict[str, Any]:
            sig = cutoff_sig(cutoffs["five_hour"], cutoffs["weekly"], cutoffs["monthly"])
            if sig not in budget_cache:
                budget_cache[sig] = evaluate_window_budgets(
                    pool=pool,
                    snap=snap,
                    cutoffs=cutoffs,
                    pacing_cfg=pacing_cfg,
                    ewma_info=ewma_info,
                    now_utc=now_u,
                    tz=self.tz,
                )
            return budget_cache[sig]

        def _pace_state_for_cutoffs(cutoffs: dict[str, float], b_info: dict[str, Any]) -> str:
            sig = cutoff_sig(cutoffs["five_hour"], cutoffs["weekly"], cutoffs["monthly"])
            row = self.store.get_pace_hysteresis(pool_id, sig)
            if row is not None and row["state"] in ("fast_burn", "balanced", "slow_burn"):
                return row["state"]
            st, _, _ = compute_pace_transition(
                None,
                None,
                0,
                b_physical=b_info["b_physical"],
                time_to_wall_minutes=b_info["time_to_wall_minutes"],
                will_hit_wall_before_reset=b_info["will_hit_wall_before_reset"],
            )
            return st

        req_ctx = (
            math.ceil(context_tokens * pacing_cfg.context_safety_margin)
            + pacing_cfg.reserved_output_tokens
            + pacing_cfg.protocol_overhead_tokens
            if context_tokens > 0
            else 0
        )

        evals: list[NormalizedModelEval] = []
        cand_cutoffs_by_model: dict[str, dict[str, float]] = {}
        cand_budget_by_model: dict[str, dict[str, Any]] = {}
        cooldowns_seen: list[float] = []

        for mid in canonical_models:
            prof = profiles[mid]
            tc = tier_cand_map.get(mid)
            c_cutoffs = resolve_effective_cutoffs(pacing_cfg, pool, tc)
            cand_cutoffs_by_model[mid] = c_cutoffs
            c_budget = _budget_for_cutoffs(c_cutoffs)
            cand_budget_by_model[mid] = c_budget

            raw_c, norm_c, disp_c = norm_costs[mid]
            peak_m = compute_peak_multiplier(pool.peak_pricing, mid, now_l)
            ctx_m = (
                _clamp(prof.long_context_multiplier, 1.0, 20.0)
                if (prof.long_context_threshold is not None and context_tokens >= prof.long_context_threshold)
                else 1.0
            )
            eff_c = norm_c * peak_m * ctx_m
            if not math.isfinite(eff_c):
                return PoolModelRecommendation(
                    pool_id=pool_id,
                    display_name=pool.display_name,
                    task=eff_task,
                    status="cost_model_error",
                    pace_state="balanced",
                    confidence="none",
                    b_physical=1.0,
                    b_score=1.0,
                    preference_bias=eff_bias,
                    cost_basis=cost_basis,
                    c_ref=c_ref,
                    reason=f"cost_model_error:non_finite_effective_cost({mid})",
                )

            q_task = compute_task_quality(prof, eff_task)
            cd_rem = self.store.get_cooldown_remaining(pool_id, mid, now_ts=now_ts)
            if cd_rem > 0:
                cooldowns_seen.append(cd_rem)

            # Route eligibility
            route_ok = True
            reasons: list[str] = []
            if not pool.enabled:
                route_ok = False
                reasons.append("pool_disabled")
            elif snapshot_unavailable:
                route_ok = False
                reasons.append(f"snapshot_unavailable({snap.error if snap else 'missing'})")
            elif pool_expired:
                route_ok = False
                reasons.append("plan_expired")
            elif pool_throttled:
                route_ok = False
                reasons.append("pool_throttled")
            elif any_window_exceeded:
                route_ok = False
                reasons.append("window_exceeded")
            elif protocol and not include_control_plane and protocol not in pool.protocols:
                route_ok = False
                reasons.append(f"protocol_unsupported({protocol})")
            elif cd_rem > 0:
                route_ok = False
                reasons.append(f"cooldown({int(math.ceil(cd_rem))}s)")
            elif snap and snap.ok:
                for wname, cutoff_w in c_cutoffs.items():
                    win = snap.windows.get(wname)
                    if win is None or is_window_reset_elapsed(win, now_u):
                        continue
                    if win.used_percent >= cutoff_w:
                        route_ok = False
                        reasons.append(f"{wname}_cutoff({win.used_percent:.1f}%>={cutoff_w:.1f}%)")
                        break

            # Context eligibility (unknown max_context_tokens fails closed when context_tokens > 0)
            if context_tokens == 0:
                ctx_ok = True
            elif prof.max_context_tokens is None:
                ctx_ok = False
                reasons.append("unknown_context_capacity")
            elif prof.max_context_tokens < req_ctx:
                ctx_ok = False
                reasons.append(f"context_limit({prof.max_context_tokens}<{req_ctx})")
            else:
                ctx_ok = True

            b_phys_m = c_budget["b_physical"]
            b_score_m = _clamp(b_phys_m * (2.0 ** (0.6 * eff_bias)), 0.25, 4.0)

            evals.append(
                NormalizedModelEval(
                    model_id=mid,
                    upstream_model=pool.resolve_upstream_model(mid),
                    cost_basis=cost_basis,
                    display_cost=disp_c,
                    raw_cost=raw_c,
                    normalized_cost=norm_c,
                    peak_multiplier=peak_m,
                    context_multiplier=ctx_m,
                    effective_cost=eff_c,
                    task_quality=q_task,
                    max_context_tokens=prof.max_context_tokens,
                    route_eligible=route_ok,
                    context_eligible=ctx_ok,
                    pareto_optimal=False,
                    b_physical=b_phys_m,
                    b_score=b_score_m,
                    reason=", ".join(reasons) if reasons else "eligible",
                    profile_source=prof.source,
                )
            )

        route_eligible_evals = [e for e in evals if e.route_eligible]
        pool_exhausted = (
            not pool.enabled
            or snapshot_unavailable
            or pool_expired
            or pool_throttled
            or any_window_exceeded
            or len(route_eligible_evals) == 0
        )

        pool_b_phys = pool_budget["b_physical"]
        pool_b_score = _clamp(pool_b_phys * (2.0 ** (0.6 * eff_bias)), 0.25, 4.0)
        pool_pace_state = "throttled_or_exhausted" if pool_exhausted else _pace_state_for_cutoffs(pool_cutoffs, pool_budget)

        # Status Priority #2: pool_exhausted
        if pool_exhausted:
            all_cd = (
                not snapshot_unavailable
                and not pool_expired
                and not pool_throttled
                and not any_window_exceeded
                and pool.enabled
                and len(cooldowns_seen) == len(evals)
                and len(cooldowns_seen) > 0
            )
            retry_after = int(math.ceil(min(cooldowns_seen))) if all_cd else None
            ex_reason = (
                "all_candidates_in_cooldown"
                if all_cd
                else (
                    "snapshot_unavailable_or_error"
                    if snapshot_unavailable
                    else ("plan_expired" if pool_expired else ("pool_throttled" if pool_throttled else "pool_exhausted"))
                )
            )
            return PoolModelRecommendation(
                pool_id=pool_id,
                display_name=pool.display_name,
                task=eff_task,
                status="pool_exhausted",
                pace_state="throttled_or_exhausted",
                confidence=pool_budget["confidence"],
                b_physical=pool_b_phys,
                b_score=pool_b_score,
                preference_bias=eff_bias,
                bottleneck_window=pool_budget["bottleneck_window"],
                time_to_wall_minutes=pool_budget["time_to_wall_minutes"],
                will_hit_wall_before_reset=pool_budget["will_hit_wall_before_reset"],
                wall_display=pool_budget["wall_display"],
                cost_basis=cost_basis,
                c_ref=c_ref,
                new_session_model=None,
                active_session=(
                    ActiveSessionAdvice(action="switch_pool", current_model=current_model, reason=ex_reason)
                    if current_model
                    else None
                ),
                retry_after_seconds=retry_after,
                reason=ex_reason,
                windows=pool_budget["windows"],
                candidates=evals,
            )

        # Status Priority #3: context_overflow
        eligible_both = [e for e in route_eligible_evals if e.context_eligible]
        if not eligible_both:
            return PoolModelRecommendation(
                pool_id=pool_id,
                display_name=pool.display_name,
                task=eff_task,
                status="context_overflow",
                pace_state=pool_pace_state,
                confidence=pool_budget["confidence"],
                b_physical=pool_b_phys,
                b_score=pool_b_score,
                preference_bias=eff_bias,
                bottleneck_window=pool_budget["bottleneck_window"],
                time_to_wall_minutes=pool_budget["time_to_wall_minutes"],
                will_hit_wall_before_reset=pool_budget["will_hit_wall_before_reset"],
                wall_display=pool_budget["wall_display"],
                cost_basis=cost_basis,
                c_ref=c_ref,
                new_session_model=None,
                active_session=(
                    ActiveSessionAdvice(
                        action="context_overflow",
                        current_model=current_model,
                        reason=f"no_model_fits_required_context({req_ctx})",
                    )
                    if current_model
                    else None
                ),
                reason=f"context_overflow(required={req_ctx})",
                windows=pool_budget["windows"],
                candidates=evals,
            )

        # Status Priority #4: ok — Strict Pareto Dominance (zero epsilon elimination)
        for b in eligible_both:
            dominators = sorted(
                a.model_id
                for a in eligible_both
                if a.model_id != b.model_id
                and a.task_quality >= b.task_quality
                and a.effective_cost <= b.effective_cost
                and (a.task_quality > b.task_quality or a.effective_cost < b.effective_cost)
            )
            b.dominated_by = dominators
            b.pareto_optimal = len(dominators) == 0

        # Smooth Budget-Aware Utility (globally continuous lambda(B) = 18 / B^2)
        for e in eligible_both:
            bm = e.b_score
            lam = 18.0 / (bm * bm)
            beta = 4.0 / max(0.5, bm)
            over_ratio = max(0.0, (e.effective_cost - bm) / bm)
            util = e.task_quality - lam * over_ratio - beta * math.log1p(e.effective_cost)
            e.utility = util

        pareto_front = [e for e in eligible_both if e.pareto_optimal]
        pareto_front.sort(
            key=lambda e: (-round(e.utility or 0.0, 6), e.effective_cost, -e.task_quality, e.model_id)
        )
        new_session_model = pareto_front[0].model_id if pareto_front else eligible_both[0].model_id

        # Sort all candidates for clean display (Pareto optimal first, then eligible, then ineligible)
        evals.sort(
            key=lambda e: (
                not (e.route_eligible and e.context_eligible and e.pareto_optimal),
                not (e.route_eligible and e.context_eligible),
                -round(e.utility, 6) if e.utility is not None else 1e9,
                e.effective_cost,
                -e.task_quality,
                e.model_id,
            )
        )

        # Active-session advice (if current_model provided)
        active_advice: ActiveSessionAdvice | None = None
        if current_model is not None:
            canon_cur = pool.resolve_canonical_model(current_model)
            eval_by_id = {e.model_id: e for e in evals}
            cur_eval = eval_by_id.get(canon_cur)
            targets = [e for e in eligible_both if e.model_id != canon_cur]
            assumptions = {
                "horizon_turns": pacing_cfg.switch_horizon_turns,
                "delta_input_tokens": pacing_cfg.switch_delta_input_tokens,
                "delta_output_tokens": pacing_cfg.switch_delta_output_tokens,
                "context_tokens": context_tokens,
            }

            dwell_active = False
            dwell_status = "stateless_no_session_id"
            if norm_sid is not None:
                sw_row = self.store.get_session_switch_state(norm_sid, pool_id)
                if sw_row and sw_row["last_switch_at"] > 0.0:
                    elapsed = now_ts - sw_row["last_switch_at"]
                    if elapsed < pacing_cfg.min_switch_dwell_seconds:
                        dwell_active = True
                        dwell_status = f"dwell_active({int(math.ceil(pacing_cfg.min_switch_dwell_seconds - elapsed))}s_left)"
                    else:
                        dwell_status = "dwell_ready"
                else:
                    dwell_status = "baseline_no_prior_switch"

            # 1. Hard Switch (bypasses dwell)
            if cur_eval is None or not cur_eval.route_eligible or not cur_eval.context_eligible:
                best_t = pareto_front[0] if pareto_front else eligible_both[0]
                active_advice = ActiveSessionAdvice(
                    action="switch",
                    current_model=canon_cur,
                    target_model=best_t.model_id,
                    reason="hard_switch_current_ineligible",
                    dwell_active=dwell_active,
                    dwell_status=dwell_status,
                    assumptions=assumptions,
                )
            elif not targets:
                active_advice = ActiveSessionAdvice(
                    action="keep",
                    current_model=canon_cur,
                    target_model=canon_cur,
                    reason="no_alternative_eligible_target",
                    dwell_active=dwell_active,
                    dwell_status=dwell_status,
                    assumptions=assumptions,
                )
            else:
                cur_budget = cand_budget_by_model[canon_cur]
                cur_cutoffs = cand_cutoffs_by_model[canon_cur]
                cur_pace = _pace_state_for_cutoffs(cur_cutoffs, cur_budget)
                cur_prof = profiles[canon_cur]

                # Evaluate multi-turn costs for every eligible target
                target_costs: list[tuple[NormalizedModelEval, float, float, float, float]] = []
                for t in targets:
                    stay_c, sw_c, abs_sav, net_rat = compute_multiturn_costs(
                        current_prof=cur_prof,
                        current_norm_cost=cur_eval.normalized_cost,
                        current_peak=cur_eval.peak_multiplier,
                        target_prof=profiles[t.model_id],
                        target_norm_cost=t.normalized_cost,
                        target_peak=t.peak_multiplier,
                        cost_basis=cost_basis,
                        c_ref=c_ref,
                        task=eff_task,
                        context_tokens=context_tokens,
                        horizon_turns=pacing_cfg.switch_horizon_turns,
                        delta_in=pacing_cfg.switch_delta_input_tokens,
                        delta_out=pacing_cfg.switch_delta_output_tokens,
                    )
                    target_costs.append((t, stay_c, sw_c, abs_sav, net_rat))

                def _best_downgrade() -> tuple[NormalizedModelEval, float, float, float, float] | None:
                    qualifying = [
                        item
                        for item in target_costs
                        if item[4] >= pacing_cfg.cache_switch_min_gain
                        and item[3] >= pacing_cfg.cache_switch_min_abs_gain
                    ]
                    if not qualifying:
                        return None
                    qualifying.sort(key=lambda x: (-x[3], -x[0].task_quality, x[0].model_id))
                    return qualifying[0]

                wall_imminent = (
                    cur_budget["will_hit_wall_before_reset"]
                    and cur_budget["time_to_wall_minutes"] is not None
                    and cur_budget["time_to_wall_minutes"] < 30.0
                )

                # 2. Wall-Imminent Safety Downgrade (bypasses dwell!)
                if wall_imminent:
                    best_dg = _best_downgrade()
                    if best_dg is not None:
                        t, stay_c, sw_c, abs_sav, net_rat = best_dg
                        active_advice = ActiveSessionAdvice(
                            action="switch",
                            current_model=canon_cur,
                            target_model=t.model_id,
                            reason=f"wall_imminent({round(cur_budget['time_to_wall_minutes'])}m)_downgrade",
                            stay_cost=stay_c,
                            switch_cost=sw_c,
                            abs_savings=abs_sav,
                            net_savings_ratio=net_rat,
                            dwell_active=dwell_active,
                            dwell_status="bypassed_wall_imminent",
                            assumptions=assumptions,
                        )
                    else:
                        active_advice = ActiveSessionAdvice(
                            action="keep_for_current_session",
                            current_model=canon_cur,
                            target_model=new_session_model,
                            reason="wall_imminent_but_cache_rebuild_exceeds_savings",
                            dwell_active=dwell_active,
                            dwell_status=dwell_status,
                            assumptions=assumptions,
                        )
                # 3. Insufficient window data -> keep
                elif cur_budget["confidence"] == "none":
                    active_advice = ActiveSessionAdvice(
                        action="keep",
                        current_model=canon_cur,
                        target_model=canon_cur,
                        reason="insufficient_window_data",
                        dwell_active=dwell_active,
                        dwell_status=dwell_status,
                        assumptions=assumptions,
                    )
                # 4. Dwell active -> keep
                elif dwell_active:
                    active_advice = ActiveSessionAdvice(
                        action="keep",
                        current_model=canon_cur,
                        target_model=canon_cur,
                        reason="switch_dwell_active",
                        dwell_active=True,
                        dwell_status=dwell_status,
                        assumptions=assumptions,
                    )
                # 5. Fast-burn optional downgrade
                elif cur_pace == "fast_burn":
                    best_dg = _best_downgrade()
                    if best_dg is not None:
                        t, stay_c, sw_c, abs_sav, net_rat = best_dg
                        active_advice = ActiveSessionAdvice(
                            action="switch",
                            current_model=canon_cur,
                            target_model=t.model_id,
                            reason="fast_burn_net_savings_exceeds_cache_cost",
                            stay_cost=stay_c,
                            switch_cost=sw_c,
                            abs_savings=abs_sav,
                            net_savings_ratio=net_rat,
                            dwell_active=False,
                            dwell_status=dwell_status,
                            assumptions=assumptions,
                        )
                    else:
                        active_advice = ActiveSessionAdvice(
                            action="keep_for_current_session",
                            current_model=canon_cur,
                            target_model=new_session_model,
                            reason="fast_burn_keep_to_preserve_cache_switch_next_session",
                            dwell_active=False,
                            dwell_status=dwell_status,
                            assumptions=assumptions,
                        )
                # 6. Surplus optional upgrade
                elif cur_pace == "slow_burn":
                    best_up: tuple[float, NormalizedModelEval, float, float, float, float] | None = None
                    for t, stay_c, sw_c, abs_sav, net_rat in target_costs:
                        lam_t = 18.0 / (t.b_score * t.b_score)
                        if stay_c == 0.0 and sw_c == 0.0:
                            extra_ratio = 0.0
                        else:
                            extra_ratio = max(0.0, (sw_c - stay_c) / max(1e-6, stay_c))
                        net_gain = (t.task_quality - cur_eval.task_quality) - lam_t * extra_ratio
                        if best_up is None or net_gain > best_up[0]:
                            best_up = (net_gain, t, stay_c, sw_c, abs_sav, net_rat)
                    if best_up is not None and best_up[0] >= 8.0:
                        _, t, stay_c, sw_c, abs_sav, net_rat = best_up
                        active_advice = ActiveSessionAdvice(
                            action="switch",
                            current_model=canon_cur,
                            target_model=t.model_id,
                            reason="slow_burn_surplus_upgrade",
                            stay_cost=stay_c,
                            switch_cost=sw_c,
                            abs_savings=abs_sav,
                            net_savings_ratio=net_rat,
                            dwell_active=False,
                            dwell_status=dwell_status,
                            assumptions=assumptions,
                        )
                    else:
                        active_advice = ActiveSessionAdvice(
                            action="keep_for_current_session",
                            current_model=canon_cur,
                            target_model=new_session_model,
                            reason="slow_burn_upgrade_gain_below_threshold",
                            dwell_active=False,
                            dwell_status=dwell_status,
                            assumptions=assumptions,
                        )
                # 7. Balanced -> keep
                else:
                    active_advice = ActiveSessionAdvice(
                        action="keep",
                        current_model=canon_cur,
                        target_model=canon_cur,
                        reason="balanced_keep_current",
                        dwell_active=False,
                        dwell_status=dwell_status,
                        assumptions=assumptions,
                    )

        return PoolModelRecommendation(
            pool_id=pool_id,
            display_name=pool.display_name,
            task=eff_task,
            status="ok",
            pace_state=pool_pace_state,
            confidence=pool_budget["confidence"],
            b_physical=pool_b_phys,
            b_score=pool_b_score,
            preference_bias=eff_bias,
            bottleneck_window=pool_budget["bottleneck_window"],
            time_to_wall_minutes=pool_budget["time_to_wall_minutes"],
            will_hit_wall_before_reset=pool_budget["will_hit_wall_before_reset"],
            wall_display=pool_budget["wall_display"],
            cost_basis=cost_basis,
            c_ref=c_ref,
            new_session_model=new_session_model,
            active_session=active_advice,
            reason=f"pace={pool_pace_state}, B_phys={pool_b_phys:.2f}, B_score={pool_b_score:.2f}",
            windows=pool_budget["windows"],
            candidates=evals,
        )

    def recommend_all_pools(
        self,
        *,
        task: str = "general",
        context_tokens: int = 0,
        preference_bias: float | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, PoolModelRecommendation]:
        """Return independent per-pool model recommendations (never compares cross-pool C_ref)."""
        user_cat, _ = load_user_catalog()
        out: dict[str, PoolModelRecommendation] = {}
        for pid, pool in self.config.pools.items():
            if not pool.enabled:
                continue
            out[pid] = self.recommend_pool_models(
                pid,
                task=task,
                context_tokens=context_tokens,
                preference_bias=preference_bias,
                now_utc=now_utc,
                user_catalog=user_cat,
            )
        return out
