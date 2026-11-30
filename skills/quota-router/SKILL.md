---
name: quota-router
description: >-
  Universal multi-pool quota awareness and dynamic routing skill for AI coding
  harnesses (Antigravity, Hermes, Codex, Claude Code, DSH). Use before dispatching
  subagents, choosing a model tier, or handling rate limits across multiple AI
  subscriptions and API pools.
---

# quota-router: Multi-Pool Dynamic Routing & Orchestration Guide

Use `quota-router` as the shared control plane before choosing a model tier,
spawning worker sessions, or dispatching tasks to closed consumer/OAuth pools.

## 1. Check Live Pool Quotas & Pacing Before Dispatch

Call the `quota-router` MCP tools directly (preferred), or run the CLI:

- **MCP**:
  1. `get_quota_status(refresh=false)` — inspect 5h / weekly / monthly utilization, EWMA burn rates, active cooldowns, and the clickable `console_url`.
  2. `recommend_route(tier="long" | "fast" | "boss" | "heavy_package", include_control_plane=true)` — get the highest-scoring `(pool, model)` candidate with full pacing rationale.
  3. `get_console_url()` — return the clickable Web Console URL and proxy health status so the user can add/edit pools visually.
- **CLI / UI**:
  ```bash
  qrouter ui              # start proxy if needed and open the Web Console
  qrouter status --json
  qrouter route auto:long --include-control-plane
  ```

## 2. Task Tiering Rules

| Virtual Model / Tier | Intended Workload | Session Stickiness |
|---|---|---|
| `auto:long` | Multi-turn coding, debugging, iterative test loops, long-context sessions | **Sticky** (preserves prompt cache; fails over only on hard 429/5xx) |
| `auto:fast` | Short single-shot edits, scripts, unit tests, small refactors | **Per-request** (balances burn rate dynamically across pools) |
| `auto:boss` | Architecture design, cross-family code audit, escalated hard bugs | **Per-request** (protects scarce high-tier quotas) |
| `auto:heavy_package` | Control-plane tier for heavy multi-file packages including closed pools | **Sticky** |

## 3. Two-Round Stop-Loss Escalation

1. Start routine implementation on `auto:long` (multi-turn) or `auto:fast` (short single-shot).
2. If the same subtask fails verification **2 consecutive rounds**, stop spinning on the same tier.
3. Trim context to the exact failing files and error trace, call `recommend_route(tier="boss")`, and escalate once.
4. For closed consumer/OAuth pools, check `recommend_route(tier="heavy_package", include_control_plane=true)` before dispatching.

## 4. Calibrating Closed Pools & Reporting Rate Limits

- **MCP**: `report_pool_event(pool_id="closed_pool", throttled_minutes=300)`
- **CLI**:
  ```bash
  qrouter calibrate closed_pool --throttled-minutes 300
  qrouter calibrate closed_pool --five-hour 45 --weekly 20
  ```

## 5. Temporary Per-Request Overrides

When routing through the local proxy (`http://localhost:41580/v1`), override per request with:
- `X-Quota-Tier: boss` — force a specific tier
- `X-Model-Override: model-strong` — force a specific model
- `X-Pool-Override: provider_a` — pin a specific pool
