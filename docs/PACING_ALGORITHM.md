# Tiered Pacing & EWMA Burn-Rate Algorithm

`quota-router` replaces static phase switching and manual thresholds with a general **Tiered Pacing** scoring engine (`src/quota_router/pacing.py`).

## 1. Eligibility Gates (Hard Constraints)

Before scoring, a candidate `(pool, model)` is filtered out if any hard constraint fails:
- Pool is disabled, expired (`now >= expires_at`), or incompatible with the request protocol.
- Pool or `(pool, model)` has an active 429/error cooldown or manual throttle (`now < throttled_until`).
- Any active window exceeds its safety cutoff (`five_hour`, `weekly`, or `monthly`, configurable per-candidate, per-pool, or globally).

## 2. Composite Pacing Score

Every eligible candidate starts from its base priority (`priority * 10`) and adds five normalized signals:

### A. Multi-Window Pace Gap (Use-It-or-Lose-It)

For each active window (`monthly` weight `0.45`, `weekly` weight `0.35`, `five_hour` weight `0.20`):

```text
elapsed_ratio = 1 - clamp(remaining_seconds / window_duration, 0, 1)
used_ratio    = clamp(used_percent / 100, 0, 1)
gap           = elapsed_ratio - used_ratio
```

- **Positive `gap`** means time has progressed faster than quota usage (the pool is under-utilized and risks expiring unused) -> **score boost** (`+40 * weighted_gap`).
- **Negative `gap`** means quota is being burned faster than the calendar pace -> **score reduction**.

### B. Expiring Plan Urgency Boost

When a pool defines `expires_at` within the next 30 days and still has remaining monthly quota (`rem_ratio > 0.05`):

```text
urgency = min(35, (rem_ratio / max(1, days_left / 7)) * 18)
```

This naturally prioritizes expiring subscriptions without hardcoding manual phase dates—and once `now >= expires_at`, the pool exits routing automatically.

### C. EWMA Burn-Rate Wall Prediction

Each time a new `QuotaSnapshot` is recorded for a pool's 5-hour window, the store updates an Exponentially Weighted Moving Average of `% used per hour`:

```text
ewma_new = alpha * max(0, delta_pct / dt_hours) + (1 - alpha) * ewma_prev
```

When a window resets (`delta_pct < -1%`), the EWMA decays smoothly without negative spikes. During routing:

```text
time_to_wall_minutes = ((cutoff_5h - used_5h) / ewma_pct_per_hour) * 60
```

If `time_to_wall_minutes < wall_horizon_minutes` (default 20 min), the candidate receives a proportional penalty up to `-45`, shifting traffic to healthier pools *before* hitting a hard 429.

### D. Peak Pricing Multiplier Penalty

If `peak_pricing` matches the current local day/time and model (e.g., 2x weekday peak hours):

```text
peak_penalty = (multiplier - 1.0) * 28.0
```

### E. Tiered Session Stickiness

If the tier has `sticky = true` (e.g., `auto:long`) and the request carries a session identifier (`X-Quota-Session`, `x-opencode-session`, or derived conversation prefix fingerprint), the previously pinned `(pool, model)` receives `+50`—preserving prompt cache unless that pool hits a hard cutoff or 429 cooldown.
