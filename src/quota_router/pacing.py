"""Tiered Pacing routing engine: time-progress gap, EWMA wall prediction, peak pricing, and sticky sessions."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from quota_router.config import PeakPricingConfig, RouterConfig, TierCandidate
from quota_router.models import CandidateScore, QuotaSnapshot, RouteDecision, WindowQuota
from quota_router.store import StateStore

DEFAULT_WINDOW_SECONDS: dict[str, float] = {
    "five_hour": 5.0 * 3600.0,
    "weekly": 7.0 * 86400.0,
    "monthly": 30.0 * 86400.0,
}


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
    if peak is None or peak.multiplier <= 1.0:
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
                return peak.multiplier
        else:
            # Overnight window (e.g. 22:00-02:00): evening half uses today's weekday, post-midnight uses yesterday's
            if now_hm >= start_hm and (not peak.days or iso_day in peak.days):
                return peak.multiplier
            if now_hm < end_hm and (not peak.days or prev_iso_day in peak.days):
                return peak.multiplier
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
    """Derive a stable session identifier from headers or initial conversation prefix (stable across turns)."""
    lowered = {k.lower(): v for k, v in headers.items()}
    for key in ("x-quota-session", "x-opencode-session", "x-session-id", "x-conversation-id"):
        if lowered.get(key):
            return lowered[key].strip()
    if not body:
        return None
    seed_parts: list[str] = []
    if isinstance(body.get("system"), str):
        seed_parts.append(body["system"][:512])
    elif isinstance(body.get("instructions"), str):
        seed_parts.append(body["instructions"][:512])

    messages = body.get("messages")
    if isinstance(messages, list) and messages:
        # Use ONLY the first message so turn 1 and turn 2+ hash identically and preserve prompt cache!
        first = messages[0]
        if isinstance(first, dict):
            role = str(first.get("role", ""))
            content = first.get("content", "")
            if isinstance(content, list):
                content = json.dumps(content[:2], ensure_ascii=False)
            seed_parts.append(f"{role}:{str(content)[:256]}")
    elif "input" in body:
        inp = body["input"]
        if isinstance(inp, str) and inp:
            seed_parts.append(f"input:{inp[:512]}")
        elif isinstance(inp, list) and inp:
            first = inp[0]
            seed_parts.append(f"input0:{json.dumps(first, ensure_ascii=False)[:256]}")

    if not seed_parts:
        return None
    digest = hashlib.sha256("|".join(seed_parts).encode("utf-8", errors="ignore")).hexdigest()[:16]
    return f"fp:{digest}"


def estimate_context_tokens(body: dict[str, Any] | None) -> int:
    """Fast character-based token estimate (~3.5 chars/token) supporting Chat, Responses, and Messages."""
    if not body:
        return 0
    try:
        payload = body.get("messages") if body.get("messages") is not None else body.get("input", "")
        sys_part = body.get("system") if body.get("system") is not None else body.get("instructions", "")
        raw_len = len(json.dumps(payload, ensure_ascii=False))
        sys_len = len(json.dumps(sys_part, ensure_ascii=False))
        return int((raw_len + sys_len) / 3.5)
    except Exception:
        return 0


class PacingRouter:
    """Scores and selects (pool, model) candidates using Tiered Pacing + EWMA burn-rate prediction."""

    def __init__(self, config: RouterConfig, store: StateStore) -> None:
        self.config = config
        self.store = store
        try:
            self.tz = ZoneInfo(config.server.timezone)
        except Exception:
            self.tz = timezone.utc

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

        # Virtual model aliases: auto:<tier> or tier/<tier> (fail closed if unknown)
        for prefix in ("auto:", "tier/"):
            if requested_model.startswith(prefix):
                tname = requested_model[len(prefix) :].strip()
                if tname in self.config.tiers:
                    tier = self.config.tiers[tname]
                    return tier.name, tier.sticky, list(tier.candidates)
                return f"unknown:{tname}", False, []

        # Bare "auto": classify by estimated context length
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

        # Concrete model name: gather all pools that expose this canonical model or upstream slug
        concrete_cands: list[TierCandidate] = []
        for pool_id, pool in self.config.pools.items():
            if not pool.enabled:
                continue
            if pool.control_plane_only and not include_control_plane:
                continue
            if not include_control_plane and protocol not in pool.protocols:
                continue
            if pool.supports_model(requested_model):
                canonical = requested_model
                for k, v in pool.models.items():
                    if k == requested_model or v == requested_model:
                        canonical = k
                        break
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
                )

        cutoffs = {
            "five_hour": (
                cand.max_5h_pct
                if cand.max_5h_pct is not None
                else (
                    pool.five_hour_cutoff_pct
                    if pool.five_hour_cutoff_pct is not None
                    else self.config.pacing.default_5h_cutoff_pct
                )
            ),
            "weekly": (
                cand.max_weekly_pct
                if cand.max_weekly_pct is not None
                else (
                    pool.weekly_cutoff_pct
                    if pool.weekly_cutoff_pct is not None
                    else self.config.pacing.default_weekly_cutoff_pct
                )
            ),
            "monthly": (
                cand.max_monthly_pct
                if cand.max_monthly_pct is not None
                else (
                    pool.monthly_cutoff_pct
                    if pool.monthly_cutoff_pct is not None
                    else self.config.pacing.default_monthly_cutoff_pct
                )
            ),
        }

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
                )

        # --- Compute Tiered Pacing Score ---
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
            if progress is None:
                gap = (1.0 - used_ratio) - 0.5
            else:
                gap = progress - used_ratio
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
            # Reduce sticky bonus if pool is about to hit its 5h wall so traffic shifts proactively
            sticky_bonus = 20.0 if (time_to_wall_min is not None and time_to_wall_min < self.config.pacing.wall_horizon_minutes) else 50.0
            score += sticky_bonus
            reasons.append(f"sticky=+{sticky_bonus:g}")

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
            )
            for c in candidates
        ]
        scored.sort(key=lambda s: (s.eligible, s.score), reverse=True)
        eligible = [s for s in scored if s.eligible]
        selected = eligible[0] if eligible else None

        retry_after: int | None = None
        if selected is None:
            cooldowns = [s.cooldown_remaining_seconds for s in scored if s.cooldown_remaining_seconds > 0]
            retry_after = int(math.ceil(min(cooldowns))) if cooldowns else self.config.pacing.default_cooldown_seconds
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
        )
