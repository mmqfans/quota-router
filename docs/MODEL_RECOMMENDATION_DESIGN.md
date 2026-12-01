# Design Proposal (v9): Burn-Rate-Aware Per-Pool Model Recommendation Engine

> **Scope (v1):** **Advisory-only.** This engine computes transparent, mathematically grounded per-pool model recommendations for Web Console, CLI, and MCP. It does **not** silently rewrite `PacingRouter.route()` model selection or break existing sticky session pins; `X-Model-Override`, `X-Pool-Override`, and explicit concrete model requests always retain full precedence. `recommend_all_pools()` returns independent per-pool advisories (each pool has its own $C_{\text{ref}}$, so cross-pool `normalized_cost` values are never compared directly).

## 1. Problem Statement & Design Goals

`quota-router` currently routes across multiple pools for a given task tier (`auto:long`, `auto:fast`, `auto:boss`) using multi-window pace gap, expiring-plan urgency, EWMA burn-rate wall prediction, peak pricing, and sticky sessions.

This design adds a per-pool advisory engine that answers:
> **Given the current quota consumption speed of Pool P, which specific model inside Pool P should be used for a new session — and if the user is already in an active long-context session, should they keep the current model, switch intra-pool, or switch pools?**

### Design Goals
1. **Model-Agnostic & Zero Mandatory Dependencies**: Pure Python 3.11+ standard library; offline-first built-in JSON catalog (`src/quota_router/data/catalog.json` with `data/__init__.py` + `[tool.setuptools.package-data]`, loaded via `importlib.resources.files("quota_router").joinpath("data/catalog.json")`) + optional local user catalog + token-boundary heuristic fallback + per-pool overrides.
2. **Dimensionally Consistent & Numerically Safe Cost Normalization**: Never mix billing units (`credits` vs `usd`). Always normalize by a finite positive pool reference cost $C_{\text{ref}}$ so scoring is mathematically scale-invariant (within `rtol=1e-9` for practical positive scales $k \in [10^{-6}, 10^6]$), while keeping human-readable `display_cost` separate for UI rendering.
3. **Multi-Dimensional Capability Modeling**: Score models across 3 coding-relevant dimensions (`coding`, `reasoning`, `speed` in `0..100`) plus explicit `max_context_tokens` (fail-closed when unknown for non-zero contexts).
4. **Continuous Burn-Rate-Driven Pareto Selection**:
   - Separate physical safety (`B_physical`) from user preference (`B_score`); preference sliders can never override throttling, cutoffs, or wall-imminent protection.
   - Use strict mathematical Pareto dominance (zero epsilon elimination), globally continuous $\lambda(B)$ and `exp_boost`, window-reset-aware `will_hit_wall_before_reset`, and deterministic tie-breaking.
5. **Closed-Form Long-Context & Prompt-Cache Safety**:
   - Hard capacity guard (`ceil(context * margin) + reserved_output + protocol_overhead <= max_context_tokens`); never fall back to an overflowing model.
   - Itemized per-turn `StayCost` vs `SwitchCost` (tracking input, output, prefix growth, cache support/scope/write overhead, and per-turn long-context pricing thresholds), with safety-first precedence and strictly `SELECT`-only recommendation queries.
6. **Hardened Local Security & Universal RFC 8259 Finiteness**: Shared SQLite `runtime_preferences` across Proxy/CLI/MCP; exact-port loopback Origin allowlist + `Content-Type: application/json` + `X-QRouter-CSRF: 1` on new write endpoints; `_check_auth()` on all read/write endpoints; strict fail-closed rejection on missing/errored/non-finite snapshots (while stale/fallback snapshots with `ok=True` intentionally use last-known-value gating with `confidence="none"`); universal rejection of non-finite JSON numbers (`NaN`/`Infinity`/`1e999` -> `HTTP 400`) on all HTTP JSON bodies (both `/_api/*` and `/v1/*`) and universal `allow_nan=False` across every `json.dumps` call site (storage, audit JSONL with pre-serialization `None` sanitization, HTTP responses & upstream forwarding, CLI `--json`, and MCP) with zero exemptions.

---

## 2. Architecture, Config Schema & SQLite Migrations

### 2.1 Module Changes & Acyclic Dependency Graph

| Module | Responsibility |
|---|---|
| `pyproject.toml` | Add `[tool.setuptools.package-data] quota_router = ["data/*.json"]` so built wheels and editable installs always include `catalog.json`. |
| `src/quota_router/data/__init__.py` & `catalog.json` *(new)* | Packaged built-in model capability/price/context catalog loaded via `importlib.resources.files("quota_router").joinpath("data/catalog.json")`. |
| `src/quota_router/catalog.py` *(new)* | Four-tier model profile resolution (`pool override -> user catalog -> built-in catalog -> token-boundary heuristic`), schema/size/finite validation, task-weight synthesis, and unit-safe intra-pool cost normalization. |
| `src/quota_router/config.py` | Extend `PacingConfig` & `PoolConfig` with all recommendation parameters, `known_keys`, finite/range validation (including `peak_pricing.multiplier in [1.0, 20.0]` and `min_switch_dwell_seconds <= session_ttl_seconds`), and parser support. |
| `src/quota_router/config_writer.py` | Preserve and round-trip serialize `billing_mode`, `model_costs`, `model_overrides`, and all `PacingConfig` fields cleanly. |
| `src/quota_router/store.py` | Set `isolation_level=None` on SQLite connection and wrap all multi-step writes (`save_snapshot` + EWMA read-modify-write, `update_pace_hysteresis`, `record_session_switch`) in explicit `BEGIN IMMEDIATE ... COMMIT/ROLLBACK`; replace `MIN_BURN_DT_HOURS` with unified `MIN_EWMA_INTERVAL_SECONDS = 30.0`; idempotent `ALTER TABLE` migration for `burn_rates` catching duplicate-column races; fail-closed non-finite rejection in `save_snapshot()` BEFORE `json.dumps(..., allow_nan=False)`; per-pool corrupt-row isolation (`parse_constant` + recursive finite check) inside `get_snapshot()` and `get_all_snapshots()`; new tables `runtime_preferences`, `pace_hysteresis`, `session_switch_state` with write-path-only TTL pruning. |
| `src/quota_router/models.py` | Update `QuotaSnapshot.source` comment to include `"error"`; add `ModelProfile`, `WindowBudgetStatus`, `NormalizedModelEval`, `ActiveSessionAdvice`, `PoolModelRecommendation`, `cutoff_sig()`, and `normalize_session_id()`. |
| `src/quota_router/pacing.py` | Fix `derive_session_id()` to strip header values before truthiness check and call `normalize_session_id()`; add strictly read-only (`SELECT`-only, zero write SQL) `recommend_pool_models(...)` and `recommend_all_pools(...)`, plus pure helper `compute_pace_transition(...)`. |
| `src/quota_router/probes/base.py` | In `ProbeScheduler.refresh_pool()` (already owns `config` + `store`, zero circular imports), execute strict sequence: (1) `probe.fetch()`, (2) `store.save_snapshot(snap)` (atomic upsert + EWMA), (3) if snapshot is fresh and `confidence != "none"`, compute `(B_physical, time_to_wall)` for pool-level `cutoff_sig` and each distinct tier-candidate `cutoff_sig` referencing `pool_id` and call `store.update_pace_hysteresis(...)` + write-path TTL prune; if `confidence == "none"` or snapshot is stale/fallback/errored, **skip** `update_pace_hysteresis` so prior hysteresis state is preserved. |
| `src/quota_router/proxy.py` | Enforce `allow_nan=False` across ALL `json.dumps` call sites (`_send_json`, `apply_error_normalization`, `_forward_candidate` outbound body & error response); enforce strict finite JSON parsing (`parse_constant` + recursive `math.isfinite` -> `HTTP 400`) inside `_read_json_body()` for ALL JSON endpoints (both `/_api/*` and `/v1/*`); include `model_recommendations` in `/_status`; add authenticated read-only `GET /_api/recommend`, hardened `POST/DELETE /_api/preferences`, and `POST /_api/sessions/ack-switch`; record observed model switches + write-path TTL prune on successful proxy responses. |
| `src/quota_router/dashboard.py` | Render per-pool pace badge, `new_session` + `active_session` advice, collapsible transparent Pareto table, and debounced preference slider (with Reset button, sending `X-QRouter-CSRF: 1`) using safe DOM APIs (zero `innerHTML`). |
| `src/quota_router/cli.py` | Enforce `allow_nan=False` on all `--json` outputs (`status`, `route`, `calibrate`, `recommend`); show per-pool recommendation in `qrouter status`; add `qrouter recommend [--pool P] [--tier T] [--task long|fast|boss|general] [--context-tokens N] [--current-model M] [--session S] [--json]`. |
| `src/quota_router/mcp_server.py` | Enforce `allow_nan=False` & strict recursive non-finite input check; include `model_recommendation` in `get_quota_status`; add `recommend_pool_models` and `ack_model_switch` MCP tools. |

### 2.2 Complete Configuration Fields & Validation Bounds

**Existing cutoff fields now strictly range-validated in `RouterConfig.validate()` (`finite` and `(0.0, 100.0]`):**
- `PacingConfig.default_5h_cutoff_pct`, `default_weekly_cutoff_pct`, `default_monthly_cutoff_pct`
- `PoolConfig.five_hour_cutoff_pct`, `weekly_cutoff_pct`, `monthly_cutoff_pct` (when non-None)
- `TierCandidate.max_5h_pct`, `max_weekly_pct`, `max_monthly_pct` (when non-None)

**`PacingConfig` additions (all validated finite on load and serialized by `config_writer.py`):**
- `preference_bias: float = 0.0` — range `[-1.0, 1.0]`
- `context_safety_margin: float = 1.3` — range `[1.0, 3.0]`
- `reserved_output_tokens: int = 4096` — range `[0, 1_000_000]`
- `protocol_overhead_tokens: int = 2048` — range `[0, 1_000_000]`
- `stale_snapshot_seconds: float = 900.0` — range `[30.0, 86400.0]`
- `switch_horizon_turns: int = 4` — range `[1, 50]`
- `switch_delta_input_tokens: int = 3000` — range `[0, 1_000_000]`
- `switch_delta_output_tokens: int = 1000` — range `[0, 1_000_000]`
- `cache_switch_min_gain: float = 0.15` — range `[0.0, 1.0]` (relative savings fraction)
- `cache_switch_min_abs_gain: float = 0.005` — range `[0.0, 100.0]` (normalized M-token cost units)
- `min_switch_dwell_seconds: float = 300.0` — range `[0.0, session_ttl_seconds]` (validated `<= session_ttl_seconds`)

**`PoolConfig` additions (added to `known_keys` in `config.py` and preserved by `config_writer.py`):**
- `billing_mode: str = "auto"` — one of `"auto"`, `"credits"`, `"usd"`
- `model_costs: dict[str, float] = {}` — canonical `model_id -> credit_multiplier` (`0.0 <= v <= 1e12`, finite)
- `model_overrides: dict[str, dict[str, Any]] = {}` — canonical `model_id -> partial ModelProfile dict`
- `peak_pricing.multiplier` — validated finite in `[1.0, 20.0]`

### 2.3 Canonical `cutoff_sig`, `session_id`, and Strict SQLite Atomicity Contract

- **Canonical `cutoff_sig(c5h: float, cwk: float, cmo: float) -> str`**:
  - `f"{c5h:.2f}|{cwk:.2f}|{cmo:.2f}"` (e.g., `"80.00|88.00|90.00"`). Rounding to 2 decimal places intentionally merges sub-0.01% cutoff differences (e.g. `80.001` and `80.0`) into one physical hysteresis key.

- **Unified `normalize_session_id(raw: str | None) -> str | None`**:
  - `None` or whitespace-only -> `None`.
  - If `raw.strip()` matches `^[A-Za-z0-9_.:-]{1,128}$`: return `raw.strip()` verbatim (idempotent on `sid:<24-hex>`).
  - Otherwise: return deterministic hash `f"sid:{hashlib.sha256(raw.strip().encode('utf-8')).hexdigest()[:24]}"`.
  - **Per-surface contract**:
    - **HTTP API (`GET /_api/recommend`, `POST /_api/sessions/ack-switch`) & MCP**: reject `len(raw) > 512` or ASCII control chars (`ord < 32`) with `HTTP 400` / MCP error; otherwise pass through `normalize_session_id(raw)`.
    - **Proxy (`derive_session_id()` in `pacing.py`) & CLI (`qrouter recommend --session`)**: strip header value *before* truthiness check (`val = (lowered.get(key) or "").strip(); if val: return normalize_session_id(val)`). Never reject upstream proxy traffic on overlong/special-char headers — hash deterministically via `normalize_session_id()`.

- **Idempotent SQLite Schema, Explicit Transactions & EWMA Rules (`store.py`)**:
  1. **Connection & Transactions**: open SQLite with `isolation_level=None` (autocommit) and use a context manager wrapping multi-statement writes in `BEGIN IMMEDIATE ... COMMIT` (with `ROLLBACK` on exception), eliminating both implicit-transaction conflicts and cross-process read-modify-write lost updates on `burn_rates` / `pace_hysteresis`.
  2. **`burn_rates` migration & EWMA rules**:
     - Inspect `PRAGMA table_info(burn_rates)` and `ALTER TABLE` each missing column (`sample_count INTEGER NOT NULL DEFAULT 0`, `last_observed_at REAL`, `window_reset_at TEXT`) inside `try ... except sqlite3.OperationalError` ignoring `"duplicate column name"`. Legacy rows backfill `sample_count = 0` (never fresh).
     - Replace `MIN_BURN_DT_HOURS` with a single constant `MIN_EWMA_INTERVAL_SECONDS = 30.0`.
     - **`resets_at is None` (rolling window)**: never increment `sample_count` (stays `0`, never fresh EWMA); only record `last_used_pct` and `window_reset_at = NULL` baseline.
     - **Cycle change or rolling-to-active transition (`old_reset_ts is None and new_reset_ts is not None`, OR `abs(new_reset_ts - old_reset_ts) > 120.0`)**: reset `last_used_pct = current_used_pct`, `ewma_rate = 0.0`, `sample_count = 0`, `last_observed_at = now_ts`, `window_reset_at = new_resets_at` (no cross-cycle negative delta!).
     - **Sub-threshold interval (`dt < 30.0s`)**: return early WITHOUT updating `last_observed_at` or `last_used_pct` so elapsed time accumulates cleanly until `dt >= 30.0s`.
     - **Same-cycle unexpected drop (`delta < -1.0` when `sample_count == 0` or `>= 1`)**: reset baseline (`last_used_pct = current_used_pct`, `last_observed_at = now_ts`) without computing a negative rate.
     - **First-sample direct seeding**: when `sample_count == 0` and first valid positive interval (`dt >= 30.0s`, `delta >= -1.0`) arrives, seed `ewma_rate = max(0.0, inst_rate)` directly and set `sample_count = 1`. (Noise note: `0.01%` quantization at `30s` gives `~1.2%/h` single-sample step; mitigated by `v_effective = max(v_actual, 0.5)` and 2-sample hysteresis.)
  3. **Fail-Closed Non-Finite Write & Read Isolation**:
     - **Write (`save_snapshot()`)**: recursively validate all floats in `snapshot.to_dict()` (covering both `from_dict()` and direct `WindowQuota(...)` constructors in `volcengine_ark.py` / `manual.py`). If ANY float is non-finite (`NaN`, `±Inf`, `1e999` overflow), replace with `QuotaSnapshot(pool_id=snapshot.pool_id, ok=False, source="error", fetched_at=snapshot.fetched_at, windows={}, error="non_finite_metric")`, persist with `json.dumps(..., allow_nan=False)`, and skip EWMA.
     - **Read (`get_snapshot()` / `get_all_snapshots()`)**: parse `snapshot_json` with `parse_constant=_reject_non_finite` + recursive `math.isfinite`. If any legacy corrupt row fails, isolate that single pool by returning `QuotaSnapshot(pool_id=pool_id, ok=False, source="error", windows={}, error="non_finite_metric")` without affecting other pools or causing HTTP 500 on `/_status`.
  4. **`runtime_preferences`**: `(key TEXT PRIMARY KEY, value_json TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1, updated_at REAL NOT NULL)`. Supports `POST /_api/preferences` and `DELETE /_api/preferences/preference_bias`.
  5. **`pace_hysteresis`**: `(pool_id TEXT NOT NULL, cutoff_sig TEXT NOT NULL, state TEXT NOT NULL, pending_state TEXT, pending_hits INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL, PRIMARY KEY (pool_id, cutoff_sig))`. Updated ONLY by `ProbeScheduler.refresh_pool()` AFTER `save_snapshot()` commits, and **skipped** when `confidence == "none"` or snapshot is stale/fallback/errored. Recovery semantics: `save_snapshot()` and `update_pace_hysteresis()` are intentionally separate transactions; if step (3) fails after step (2) commits, the fresh snapshot and EWMA remain durable, reads safely use the last persisted hysteresis row (or stateless fallback if absent), and the next `refresh_pool()` reconciles idempotently.
  6. **`session_switch_state`**: `(session_id TEXT NOT NULL, pool_id TEXT NOT NULL, last_model TEXT NOT NULL, last_switch_at REAL NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY (session_id, pool_id))`. First observed request inserts baseline `(last_model=model, last_switch_at=0.0)`.
  7. **Strict Read/Write Separation**: `recommend_pool_models()`, `recommend_all_pools()`, and `GET /_api/recommend` execute **strictly `SELECT`-only SQL**. TTL pruning executes **exclusively** inside write paths (`record_session_switch()` and `ProbeScheduler.refresh_pool()`).

---

## 3. Model Catalog & Token-Boundary Heuristic (`catalog.py`)

### 3.1 Schema (`ModelProfile`)
```python
@dataclass
class ModelProfile:
    model_id: str                           # Canonical model ID
    coding: float = 72.0                    # [0.0, 100.0], finite
    reasoning: float = 72.0                 # [0.0, 100.0], finite
    speed: float = 72.0                     # [0.0, 100.0], finite
    max_context_tokens: int | None = None   # None = unknown (fail-closed when context_tokens > 0)
    credit_multiplier: float = 1.0          # [0.0, 1e12], finite
    input_price_per_mtok: float = 3.0       # [0.0, 1e12], finite (USD / 1M uncached input tokens)
    output_price_per_mtok: float = 15.0     # [0.0, 1e12], finite (USD / 1M output tokens)
    cache_supported: bool = True
    cache_scope: str = "model"              # "model" | "pool" | "none"
    cache_read_discount: float = 0.85       # [0.0, 1.0]
    cache_write_multiplier: float = 1.25    # [1.0, 3.0]
    long_context_threshold: int | None = None
    long_context_multiplier: float = 1.0    # [1.0, 20.0]
    source: str = "heuristic"               # "override" | "user_catalog" | "builtin_catalog" | "heuristic"
```

### 3.2 Four-Level Resolution & Token-Boundary Heuristic
Upstream slugs map back to canonical `model_id` via `pool.models` before lookup. Merge order:
1. **`heuristic`**: tokenize `canonical_model_id.lower()` via `tokens = set(re.split(r"[^a-z0-9]+", canonical_model_id.lower())) - {""}`. Exact token match ONLY (never substring `in`, so `"gemini-2.5-pro"`, `"minimax-m1"`, `"minicpm-v"` NEVER match `"mini"`, while `"gpt-4o-mini"` and `"o1-mini"` DO match `"mini"`):
   - Lightweight `{"mini", "flash", "lite", "nano", "small", "fast", "haiku"}` -> `credit=0.3, in=0.6, out=3.0, 70/68/92`
   - Frontier `{"opus", "max", "ultra", "o1", "o3", "r1", "thinking", "reasoner", "high"}` -> `credit=3.5, in=12.0, out=48.0, 93/96/52`
   - Standard `{"sonnet", "pro", "coder", "plus", "medium", "chat"}` -> `credit=1.0, in=3.0, out=15.0, 86/84/78`
   - Precedence: lightweight > frontier > standard > unknown baseline (`72/72/72`, `credit=1.0, in=3.0, out=15.0`). All heuristic-only profiles keep **`max_context_tokens=None`**.
2. **`builtin_catalog`**: `importlib.resources.files("quota_router").joinpath("data/catalog.json")`.
3. **`user_catalog`**: optional `~/.config/quota-router/catalog.json` (validated: size `<= 2 MiB`, entries `<= 2000`, recursive finite check).
4. **`override`**: `pool.model_overrides[canonical_id]` and `pool.model_costs[canonical_id]`.

### 3.3 Task-Weighted Capability Score $Q_{\text{task}}(m)$
```python
TASK_WEIGHTS = {
    "long":    (0.55, 0.30, 0.15),  # (coding, reasoning, speed)
    "fast":    (0.40, 0.15, 0.45),
    "boss":    (0.35, 0.60, 0.05),
    "general": (0.45, 0.35, 0.20),
}
```
$Q_{\text{task}}(m) = w_c \cdot \text{coding} + w_r \cdot \text{reasoning} + w_s \cdot \text{speed} \in [0.0, 100.0]$.

---

## 4. Unit-Safe, Scale-Invariant Intra-Pool Cost Normalization

1. **Unified `cost_basis`**: `"credits"` if `pool.billing_mode == "credits"` or (`"auto"` and `pool.model_costs` non-empty); else `"usd"`.
   - `"credits"`: EVERY model uses `raw_cost = profile.credit_multiplier`; `display_cost = f"{raw_cost:g}x"`.
   - `"usd"`: EVERY model uses `raw_cost = r_in * P_in + (1 - r_in) * P_out` (`r_in = 0.80` `long`, `0.65` `fast`, `0.70` `boss`/`general`); `display_cost = f"${raw_cost:.2f}/M"`.
   - Any non-finite, `< 0`, or `> 1e12` `raw_cost` immediately aborts with `status = "cost_model_error"`.
2. **Overflow-Safe Reference Cost $C_{\text{ref}}$**:
   - Sorted positive raw costs $R^+ = [r_1 \le \dots \le r_k]$.
   - If $R^+$ empty: $C_{\text{ref}} = 0.0$, `normalized_cost = 0.0` for all models.
   - Else `C_ref = R+[mid]` if odd else `R+[mid-1] + (R+[mid] - R+[mid-1]) / 2.0`; validate `math.isfinite(C_ref) and C_ref > 0`.
   - `normalized_cost(m) = 0.0` if `raw_cost == 0` else `raw_cost / C_ref`.
   - Scale invariance holds within `rtol = 1e-9` for practical positive scales $k \in [10^{-6}, 10^6]$.
3. **Dynamic Multipliers**:
   - `peak_mult = compute_peak_multiplier(pool.peak_pricing, canonical_model_id, now_local)` in `[1.0, 20.0]`.
   - `ctx_mult = profile.long_context_multiplier` if (`profile.long_context_threshold is not None` and actual `context_tokens >= profile.long_context_threshold`) else `1.0` in `[1.0, 20.0]`.
   - `effective_cost(m) = normalized_cost(m) * peak_mult * ctx_mult` (validated `math.isfinite`).

---

## 5. Hard Eligibility Gates, Window Pacing & Continuous Boost

### 5.1 Hard Eligibility Gates (Fail-Closed on Missing/Errored Snapshots; Last-Known Gating on Stale)
- **`snapshot_unavailable`**: `snap is None or not snap.ok` (includes probe errors and `non_finite_metric`). **Strictly fail-closed**: sets `pool_exhausted = True` and `route_eligible = False` for all candidates (`status = "pool_exhausted"`, `reason = "snapshot_unavailable_or_error"`).
- **Stale/Fallback Snapshot Policy (Explicit Decision — Scheme A)**: Define `snapshot_age_seconds = max(0.0, (now_utc - parse_iso_dt(snap.fetched_at)).total_seconds())` (if `fetched_at` unparseable, treat as stale). When `snap.ok == True` and (`snap.source == "fallback"` or `snapshot_age_seconds > stale_snapshot_seconds`), we **intentionally choose last-known-value gating** (superseding the earlier "always fail-closed on stale" phrasing so a brief probe outage does not blackhole a healthy subscription pool): strict fail-closed applies strictly to missing/errored (`snapshot_unavailable`) snapshots, whereas stale/fallback snapshots still enforce last-known `used_percent < cutoff` while setting `confidence = "none"` and **skipping** `pace_hysteresis` updates and optional upgrades/downgrades.
- **`candidate_cutoff_w(m)`** (exact field mapping matching `pacing.py:303-331`, validated in `(0.0, 100.0]`):
  - `five_hour`: `TierCandidate.max_5h_pct -> PoolConfig.five_hour_cutoff_pct -> PacingConfig.default_5h_cutoff_pct`
  - `weekly`: `TierCandidate.max_weekly_pct -> PoolConfig.weekly_cutoff_pct -> PacingConfig.default_weekly_cutoff_pct`
  - `monthly`: `TierCandidate.max_monthly_pct -> PoolConfig.monthly_cutoff_pct -> PacingConfig.default_monthly_cutoff_pct`
- **`cooldown_remaining(pool_id, canonical_model)`**: `store.get_cooldown_remaining(pool_id, canonical_model, now_ts=now_utc.timestamp())`.
- **`pool_expired`**: `exp_dt is not None and now_utc >= exp_dt` where `exp_str = (snap.expires_at if snap and snap.expires_at else None) or pool.expires_at`.
- **`pool_throttled`**: `snap is not None and snap.throttled_until is not None and parse_iso_dt(snap.throttled_until) > now_utc`.
- **`any_window_exceeded`**: any non-expired window in `snap.windows` has `win.exceeded == True`.
- **Candidate `route_eligible`**: True iff `pool.enabled` AND not `snapshot_unavailable` AND not `pool_expired` AND not `pool_throttled` AND not `any_window_exceeded` AND (`include_control_plane` or `protocol in pool.protocols`) AND `cooldown_remaining(pool_id, canonical_model) == 0` AND every non-expired window satisfies `win.used_percent < candidate_cutoff_w(m)`.
- **Pool-level `pool_exhausted`**: True iff `not pool.enabled` OR `snapshot_unavailable` OR `pool_expired` OR `pool_throttled` OR `any_window_exceeded` OR **zero** candidates are `route_eligible`. (All candidates in active cooldown intentionally returns `pool_exhausted` -> `switch_pool` with `reason="all_candidates_in_cooldown"` and `PoolModelRecommendation.retry_after_seconds: int | None = math.ceil(min_cooldown)`.)
- **Candidate `context_eligible`**: True iff `context_tokens == 0` OR (`profile.max_context_tokens is not None` AND `profile.max_context_tokens >= math.ceil(context_tokens * context_safety_margin) + reserved_output_tokens + protocol_overhead_tokens`).

### 5.2 Window Pacing, Window-Reset-Aware Wall & Continuous `exp_boost`
If `snap.source == "fallback"` or `snapshot_age_seconds > stale_snapshot_seconds`: `B_physical = 1.0`, `confidence = "none"`, `time_to_wall_minutes = None`, `will_hit_wall_before_reset = False`.

For each non-expired, non-stale window $w \in \{\text{five\_hour}, \text{weekly}, \text{monthly}\}$:
- `"rolling_no_reset"` if `resets_at` absent; `"active"` if `resets_at > now_utc`.
- For each `"active"` window under `cutoffs`:
  - `headroom_w = max(0.0, cutoffs[w] - win.used_percent)`
  - `remaining_min_w = max(15.0, (resets_dt - now_utc).total_seconds() / 60.0)`
  - `v_target_w = headroom_w / (remaining_min_w / 60.0)`
  - EWMA is **fresh** iff `sample_count >= 1`, `ewma_reset_ts is not None`, `abs(reset_ts - ewma_reset_ts) <= 120.0`, and `now - last_observed_at <= 1800.0`.
  - If `w == "five_hour"` and EWMA is fresh: `v_effective = max(v_actual, 0.5)`, `B_w = v_target_w / v_effective`.
  - Else: `B_w = max(0.02, headroom_w / cutoffs[w]) / max(0.05, 1.0 - progress_w)`.
- **Reset-Aware `time_to_wall_minutes` & `will_hit_wall_before_reset`**:
  - `NO_WALL_BEFORE_RESET_MINUTES = 100_800.0` (named sentinel; UI/MCP MUST display `"safe (resets before wall)"` when `will_hit_wall_before_reset == False`, never `"70 days"`!).
  - If `five_hour` is `"active"` and EWMA is fresh:
    - `raw_wall_min = NO_WALL_BEFORE_RESET_MINUTES` if `v_actual <= 0.0` else `min(NO_WALL_BEFORE_RESET_MINUTES, (headroom_5h / v_actual) * 60.0)`
    - `will_hit_wall_before_reset = (raw_wall_min < remaining_min_5h)`
    - `time_to_wall_minutes = raw_wall_min` if `will_hit_wall_before_reset` else `NO_WALL_BEFORE_RESET_MINUTES`
  - Else: `time_to_wall_minutes = None`, `will_hit_wall_before_reset = False`.
- **Continuous `exp_boost`**:
  - `rem_pct` = `monthly.remaining_percent` (fallback `weekly`; else `0.0`).
  - `time_factor = clamp((14.0 - days_left) / 14.0, 0.0, 1.0)`
  - `rem_factor = clamp((rem_pct - 15.0) / 85.0, 0.0, 1.0)`
  - `wall_guard = 0.0` if `time_to_wall_minutes is None` else `clamp((time_to_wall_minutes - 30.0) / 60.0, 0.0, 1.0)`.
  - `exp_boost = 1.0 + 0.5 * time_factor * rem_factor * wall_guard`.
- `B_physical = clamp(min_w(B_w) * exp_boost, 0.25, 4.0)`; `B_score = clamp(B_physical * (2.0 ** (0.6 * preference_bias)), 0.25, 4.0)`.

### 5.3 Strict Pace-State Hysteresis (`compute_pace_transition`)
Strict precedence (`fast_burn` ALWAYS beats `slow_burn`):
- Only invoked when `confidence != "none"` (stale/fallback/error snapshots NEVER advance `pending_hits` or exit `fast_burn`!).
- `wall_fast = (will_hit_wall_before_reset and time_to_wall_minutes is not None and time_to_wall_minutes < 45.0)`.
- Target state:
  - If `wall_fast` or `B_physical < 0.75` (or staying in `fast_burn` while `B_physical <= 0.90`): `"fast_burn"`.
  - Else if `B_physical > 1.35` (or staying in `slow_burn` while `B_physical >= 1.20`): `"slow_burn"`.
  - Else: `"balanced"`.
- Transition rule: entering `fast_burn` via `wall_fast` applies immediately; all other transitions require 2 consecutive valid `ProbeScheduler.refresh_pool()` observations (`pending_hits >= 2`).

---

## 6. Unique Status Priority Table, Strict Pareto & Smooth Utility

### 6.1 Unique Status Priority Table
1. **`cost_model_error`**: invalid/negative/non-finite/`>1e12` raw cost or non-finite `C_ref` → `status = "cost_model_error"`, `new_session_model = None`, `active_session.action = "keep"`.
2. **`pool_exhausted`**: `pool_exhausted == True` (including `snapshot_unavailable`) → `status = "pool_exhausted"`, `new_session_model = None`, `active_session.action = "switch_pool"`.
3. **`context_overflow`**: not `pool_exhausted`, zero `route_eligible` candidates satisfy `context_eligible` → `status = "context_overflow"`, `new_session_model = None`, `active_session.action = "context_overflow"`.
4. **`ok`**: at least one candidate is both `route_eligible` and `context_eligible`.

### 6.2 Strict Pareto Dominance & Smooth Utility
- **Strict Dominance**: $A$ dominates $B$ iff `(Q(A) >= Q(B) and C_eff(A) <= C_eff(B)) and (Q(A) > Q(B) or C_eff(A) < C_eff(B))`. Zero epsilon elimination. Deterministic sorted `dominated_by`.
- **Smooth Utility** (per candidate's own $B_m = B_{\text{score}}(p, m)$):
  - $C_{\text{afford}}(m) = B_m$, $\lambda(B_m) = 18.0 / (B_m^2)$, $\beta(B_m) = 4.0 / \max(0.5, B_m)$.
  - $\text{Utility}(m) = Q_{\text{task}}(m) - \lambda(B_m)\cdot\max(0, (C_{\text{eff}}(m) - C_{\text{afford}}(m)) / C_{\text{afford}}(m)) - \beta(B_m)\cdot\ln(1 + C_{\text{eff}}(m))$.
  - Deterministic sort key: `(-round(utility, 6), C_eff, -Q_task, canonical_model_id)`.

---

## 7. Closed-Form Multi-Turn Active-Session Cost & Switch Decision

Let $L = \text{context\_tokens}$, $N = \text{switch\_horizon\_turns}$, $\Delta_{\text{in}} = \text{switch\_delta\_input\_tokens}$, $\Delta_{\text{out}} = \text{switch\_delta\_output\_tokens}$.

### 7.1 Closed-Form Per-Turn Cost Model
For turn $i \in \{0, \dots, N-1\}$:
- $\text{prefix}_i = L + i\cdot(\Delta_{\text{in}} + \Delta_{\text{out}})$, $\text{prompt\_in}_i = \text{prefix}_i + \Delta_{\text{in}}$.
- $\text{ctx\_mult}_i(m) = \text{long\_context\_multiplier}(m)$ iff `long_context_threshold is not None` and $\text{prompt\_in}_i \ge \text{long\_context\_threshold}$ else `1.0`.
- $\text{scale}_i(m) = \text{peak\_mult}(m)\cdot\text{ctx\_mult}_i(m)$.
- Unit rates per 1M tokens:
  - If $C_{\text{ref}} == 0.0$: $u_{\text{in}}(m, i) = 0.0,\ u_{\text{out}}(m, i) = 0.0$.
  - Else if `cost_basis == "usd"`: $u_{\text{in}}(m, i) = (P_{\text{in}}(m)/C_{\text{ref}})\cdot\text{scale}_i(m)$, $u_{\text{out}}(m, i) = (P_{\text{out}}(m)/C_{\text{ref}})\cdot\text{scale}_i(m)$.
  - Else (`cost_basis == "credits"`): $\rho = \text{clamp}(P_{\text{out}}(m)/P_{\text{in}}(m), 1.0, 10.0)$ if $P_{\text{in}}(m) > 0$ else $4.0$; $u_{\text{in}}(m, i) = \frac{\text{normalized\_cost}(m)\cdot\text{scale}_i(m)}{r_{\text{in}} + (1 - r_{\text{in}})\rho}$, $u_{\text{out}}(m, i) = \rho\cdot u_{\text{in}}(m, i)$.
- Warm turn cost:
  $$\text{WarmTurn}(m, i) = \frac{1}{10^6}\Big[\big((1 - s\cdot d)\cdot\text{prefix}_i + (w \text{ if } s \text{ else } 1.0)\cdot\Delta_{\text{in}}\big)\cdot u_{\text{in}}(m, i) + \Delta_{\text{out}}\cdot u_{\text{out}}(m, i)\Big]$$
- Cold switch turn-0 cost:
  $$\text{ColdTurn0}(m) = \frac{1}{10^6}\Big[(w \text{ if } s \text{ else } 1.0)\cdot\text{prompt\_in}_0\cdot u_{\text{in}}(m, 0) + \Delta_{\text{out}}\cdot u_{\text{out}}(m, 0)\Big]$$
- `preserve = current.cache_supported and target.cache_supported and current.cache_scope == "pool" and target.cache_scope == "pool"`.
- $\text{StayCost} = \sum_{i=0}^{N-1}\text{WarmTurn}(m_0, i)$; $\text{SwitchCost}(m_1) = (\text{WarmTurn}(m_1, 0) \text{ if preserve else } \text{ColdTurn0}(m_1)) + \sum_{i=1}^{N-1}\text{WarmTurn}(m_1, i)$.
- `abs_savings = StayCost - SwitchCost(m_1)`; `net_savings_ratio = 0.0` if `StayCost <= 0.0` else `abs_savings / StayCost`.

### 7.2 Active-Session Action Enum & Decision Priority
Action enum: `{"keep", "keep_for_current_session", "switch", "switch_pool", "context_overflow"}`.
When `status == "ok"` and `current_model` is provided, traverse every `route_eligible & context_eligible` target $m_1 \ne m_0$:
1. **Hard Switch (bypasses dwell)**: `current_model` not `route_eligible` OR not `context_eligible` → `switch` to highest-utility eligible target.
2. **Wall-Imminent Safety Downgrade (bypasses dwell)**: `will_hit_wall_before_reset(current)` AND `time_to_wall_minutes(current) < 30.0` → pick eligible target maximizing `abs_savings` subject to `net_savings_ratio >= cache_switch_min_gain` and `abs_savings >= cache_switch_min_abs_gain`; if found → `switch`, else `keep_for_current_session`.
3. **Insufficient Window Data (`confidence == "none"`)**: `keep`.
4. **Dwell Active (`session_id` present AND `last_switch_at > 0` AND `now - last_switch_at < min_switch_dwell_seconds`)**: `keep`.
5. **Fast-Burn Optional Downgrade (`pace_state(current) == "fast_burn"`)**: pick best eligible target meeting both relative & absolute savings thresholds → `switch`, else `keep_for_current_session`.
6. **Surplus Optional Upgrade (`pace_state(current) == "slow_burn"`)**: pick eligible target maximizing net gain `G = (Q(m_1) - Q(m_0)) - lambda(B_score(m_1)) * (0.0 if StayCost == 0 and SwitchCost == 0 else max(0.0, (SwitchCost - StayCost) / max(1e-6, StayCost)))`; if `G >= 8.0` → `switch`, else `keep_for_current_session`.
7. **Otherwise**: `keep`.

---

## 8. API Security, Exact Call-Site Finiteness & Acceptance Test Matrix

### 8.1 Exact-Port Origin Allowlist, `_read_json_body` Call Sites & Finiteness
- **Allowed Origins (for new endpoints `POST/DELETE /_api/preferences`, `POST /_api/sessions/ack-switch`)**: exact `http://{host}:{port}` (bracketing IPv6 literals) plus, when `is_loopback_host(host)`, ONLY exact-port loopback aliases (`localhost`, IPv4 loopback, IPv6 loopback on `{port}`). Existing `/_api/*` endpoints retain backward-compatible `_check_same_origin()` unless upgraded together with dedicated regression tests.
- **Universal Strict Finite `_read_json_body()` (All Endpoints, Zero Exemptions)**:
  - `_read_json_body()` enforces `parse_constant=_reject_non_finite` AND recursive `math.isfinite` validation on ALL JSON request bodies — both `/_api/*` (`/_api/detect`, `/_api/pools`, `/_api/pools/<id>/calibrate`, `/_api/preferences`, `/_api/sessions/ack-switch`) AND `/v1/*` (`do_POST` for `/v1/chat/completions`, `/v1/responses`, `/v1/messages`). Any `NaN`, `Infinity`, or float-overflowing literal (e.g., `1e999`) is rejected with `HTTP 400` so RFC 8259-invalid `Infinity` tokens are never forwarded to upstream LLM APIs.
- **`POST /_api/preferences`** (`{"preference_bias": float}`), **`DELETE /_api/preferences/preference_bias`**, **`POST /_api/sessions/ack-switch`** (`{"pool_id": str, "session_id": str, "model": str}`):
  1. Enforce `_check_auth()`.
  2. Enforce exact-port Origin allowlist; reject missing `Origin` whenever browser fetch metadata (`Sec-Fetch-Site`) is present; allow missing `Origin` only for non-browser CLI/curl clients that have passed `_check_auth()`.
  3. Require `Content-Type: application/json` (for POST) AND `X-QRouter-CSRF: 1`.
  4. Strict type/range validation (`HTTP 400`, no silent clamping).
- **`GET /_api/recommend`**: enforces `_check_auth()`; strictly `SELECT`-only; validates `0 <= context_tokens <= 10_000_000`, `current_model` (`len <= 256`, pool member), and `session_id` (`len <= 512`, no control chars -> `normalize_session_id()`).
- **Exhaustive `json.dumps(..., allow_nan=False)` Coverage (Zero Exemptions)**:
  - `store.py::StateStore.save_snapshot`: fail-closed conversion to `ok=False, error="non_finite_metric"`, then `allow_nan=False`.
  - `store.py::StateStore.save_manual_state`: recursive finite check (`ValueError` -> `HTTP 400`), then `allow_nan=False`.
  - `store.py::StateStore.record_request` (audit JSONL writer): sanitize any non-finite metric to `None` before serializing with `allow_nan=False` (guarantees audit lines are never dropped and always valid JSONL).
  - `proxy.py::apply_error_normalization`: `allow_nan=False`.
  - `proxy.py::QuotaProxyHandler._send_json` (covers `/_status`, `/_api/*`, and all JSON consumed by `dashboard.py`): `allow_nan=False`.
  - `proxy.py::QuotaProxyHandler._forward_candidate` (both `outbound_body` forwarding AND exception error response body): `allow_nan=False`.
  - `mcp_server.py::MCPServer`: `allow_nan=False`.
  - `cli.py` (`--json` outputs across `status`, `route`, `calibrate`, `recommend`): `allow_nan=False`.
  - Legacy corrupt rows in SQLite are isolated per-pool inside `store.get_snapshot()` / `get_all_snapshots()` so `/_status` never 500s on a single dirty pool.

### 8.2 Minimum Acceptance Test Matrix (Pre-Merge Gate)
1. **Mixed billing isolation & `cost_model_error`**.
2. **Scale invariance (`rtol=1e-9`) & zero-cost pools** (both `new_session` and `active_session` USD/credits).
3. **Token-boundary heuristic**: `"gemini-2.5-pro"`, `"minimax-m1"`, `"minicpm-v"` do NOT match `"mini"`; `"gpt-4o-mini"` and `"o1-mini"` DO match `"mini"`.
4. **EWMA continuity, 30s unified interval, first-sample seeding, `resets_at=None` baseline, cycle-change reset, reset tolerance (`<=120s`), and reset-aware `will_hit_wall_before_reset`**.
5. **Missing/errored fail-closed (`ok=False` -> `pool_exhausted`) AND `ok=True` stale/fallback Scheme A last-known gating**: assert `used_percent < cutoff` -> `route_eligible=True, confidence="none"`, hysteresis unchanged; `used_percent >= cutoff` -> `route_eligible=False, pool_exhausted=True, confidence="none"`, hysteresis unchanged; 3 stale refreshes in `fast_burn` do NOT exit `fast_burn`.
6. **Preference decoupled from safety** & **`fast_burn` beating `slow_burn`**.
7. **Strict Pareto counterexample** (`A=(70,0.97)` vs `B=(70.5,1.0)` -> picks `B`) & **smooth $\lambda(B)$**.
8. **Context overflow & unknown capacity fail-closed**.
9. **Pool exhaustion, lenient candidate cutoff, partial overrides, and cutoff bounds**: `TierCandidate` setting only `max_5h_pct=95` uses `95` for `five_hour` while `weekly`/`monthly` fall back; at 85% stays eligible; all-cooldown -> intentional `switch_pool` with `retry_after_seconds`; `RouterConfig.validate()` rejects `0`, `100.5`, and `NaN` cutoffs.
10. **Closed-form multi-turn cache, `session_id` normalization parity (including whitespace-only header -> `None`), `wall_imminent` bypassing dwell, zero write SQL on `recommend_*`, and oscillation resistance**.
11. **Config round-trip, two-process SQLite `BEGIN IMMEDIATE` concurrency, wheel `catalog.json` loading via `importlib.resources`, exact-port Origin CSRF, auth on `/_api/recommend`, direct `WindowQuota` non-finite fail-closed in `save_snapshot()` + read isolation in `get_snapshot()`, `/v1/chat/completions` with `NaN`/`1e999` rejected with `HTTP 400` (never forwarding invalid `Infinity`), and exhaustive `allow_nan=False` across `store.py` (`save_snapshot`, `save_manual_state`, `record_request` audit JSONL), `proxy.py` (`_send_json`, `apply_error_normalization`, `_forward_candidate` outbound & error response), `cli.py` (`--json`), and `mcp_server.py`**.
