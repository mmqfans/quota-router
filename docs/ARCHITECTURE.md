# Architecture & Protocol Design

`quota-router` separates **data-plane traffic routing** from **control-plane quota orchestration** while sharing one SQLite state store and one Tiered Pacing engine.

## 1. Dual-Plane Design

- **Data Plane (`proxy.py`)**: A multithreaded HTTP/1.1 streaming proxy listening on `127.0.0.1:<port>`. Handles all API-compatible subscription pools with transparent `model` slug rewriting, credential injection, and chunk-by-chunk SSE forwarding.
- **Control Plane (`mcp_server.py`, `cli.py`, `skills/quota-router/SKILL.md`)**: Exposes live quota status, pacing recommendations, and calibration tools over stdio JSON-RPC 2.0 MCP and CLI. This allows harnesses like Antigravity (`agy`), Hermes, Codex, and Claude Code to orchestrate closed OAuth/App pools alongside API pools.

## 2. Protocol-Preserving Passthrough

Rather than performing lossy cross-protocol translation (which frequently drops `usage`, corrupts reasoning/thinking blocks, or breaks tool calls), `quota-router` preserves the incoming wire protocol:

| Inbound Endpoint | Protocol Key | Routed Upstreams |
|---|---|---|
| `POST /v1/chat/completions` | `chat_completions` | Pools declaring `"chat_completions"` |
| `POST /v1/responses` | `responses` | Pools declaring `"responses"` |
| `POST /v1/messages` | `messages` | Pools declaring `"messages"` |
| `GET /v1/models` | Discovery | Lists `auto`, `auto:<tier>`, and canonical models |
| `GET /readyz` | Health | Returns `200` when ready, `503` while draining |
| `GET /_status` | Telemetry | Sanitized JSON snapshot of pools, burn rates, cooldowns, recent events |
| `GET /_dashboard` | Web UI | Zero-build embedded live dashboard |

### Error Code Normalization

Providers sometimes return non-standard error codes (for example, HTTP 400 containing code `1261` for context overflow). `[[error_normalizations]]` in `config.toml` allows lightweight, opt-in rewriting into standard OpenAI error codes (`context_length_exceeded`) without altering healthy responses.

## 3. Pre-First-Byte Failover State Machine

1. Route the incoming request to an ordered list of eligible `(pool, model)` candidates.
2. Attempt up to `server.max_failover_attempts` candidates:
   - **HTTP 429 / 5xx / connection error / empty SSE stream before first byte**: record a cooldown (using `Retry-After` or `*-ratelimit-*` headers if present, else `default_cooldown_seconds`) and immediately try the next candidate.
   - **HTTP 400 / 401 / 403 / 413 / 422**: client/request-level error—pass through immediately (after optional error normalization) without burning quota on other pools.
   - **First valid chunk received**: commit to this upstream, write response headers (`X-Quota-Router-Pool`, `X-Quota-Router-Model`), and relay all subsequent SSE chunks via `read1(8192)` + `flush()`. Never splice a partial stream.
3. If every candidate fails or is in cooldown, return HTTP `503` with a `Retry-After` header and structured diagnostics. Never silently escalate to an out-of-tier expensive model.

## 4. Persistence & Telemetry (`store.py`)

All state lives in a single SQLite database in WAL mode (`~/.local/share/quota-router/state.db`):
- `quota_snapshots`: Latest normalized `QuotaSnapshot` per pool.
- `burn_rates`: EWMA `% per hour` burn rate per `(pool_id, window_name)`.
- `cooldowns`: Active per-`(pool, model)` cooldown expiry timestamps.
- `session_pins`: Sticky session pins (`tier:session_id -> (pool_id, model)` with TTL).
- `request_events`: Sanitized per-request latency, status, failover count, and token usage (no prompts, no API keys).
- `manual_states`: Calibration state for closed pools.

## 5. Security Boundaries

- Loopback-only by default (`127.0.0.1`). Non-loopback binding requires `server.auth_token_env` unless `allow_no_auth = true` is explicitly set.
- Credentials are resolved in memory via `env`, `env_file`, or `command` references and redacted from all error strings, SQLite records, JSONL logs, and HTTP/MCP responses.
