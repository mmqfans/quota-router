# quota-router

> **English** | [简体中文](README.zh-CN.md)

**Universal quota-aware LLM router, interactive local Web Console, zero-dependency streaming proxy, and multi-harness native plugin for AI coding assistants.**

Works with **Hermes (Desktop + CLI)**, **Antigravity (`agy`) / Gemini CLI**, **OpenAI Codex**, **Claude Code (`cc`)**, **OpenCode**, **Cursor / Windsurf**, **DSH**, and any OpenAI- or Anthropic-compatible client.

---

## What Can This Plugin Do?

If you use more than one AI subscription, coding plan, or API provider, `quota-router` acts as a single local traffic controller across all of your AI coding tools:

1. **Manage all your plans in one visual Web Console — without hand-editing config files**
   - Run `qrouter ui` (or click **Quota Router** right inside the Hermes Desktop sidebar) to open the built-in local console at `http://localhost:41580/_dashboard`.
   - Click **Scan Local Configs** to auto-import existing endpoints and credential references already configured on your machine, or paste any API base URL to auto-detect its protocol, available models, and best quota tracking mode.
2. **Automatically pick the healthiest pool before you hit a rate limit**
   - Group your plans into task tiers (`auto:long` for multi-turn coding, `auto:fast` for quick single-shot edits, `auto:boss` for hard escalations, or `auto`).
   - Scores every candidate in real time by **multi-window pace gap** (5-hour / weekly / monthly), **expiring-plan urgency**, **EWMA burn-rate wall prediction**, and **peak-hour pricing multipliers**.
3. **Fail over seamlessly before the first token arrives**
   - When an upstream returns `429`, `5xx`, an empty stream, or drops the connection before the first chunk is sent, the proxy records a cooldown and transparently retries the next-best pool.
   - Sticky tiers (`auto:long`) keep each conversation pinned to the same pool to preserve prompt caching, while burst tiers (`auto:fast`) rebalance every request.
4. **Keep closed OAuth / App subscriptions in the same schedule**
   - Even subscriptions that cannot route through a local API proxy can be tracked as control-plane pools, calibrated in one click from the Web Console or via MCP, and included in AI routing recommendations.
5. **Recommend the right model inside each pool based on live burn rate**
   - Automatically weighs multi-window burn rate, 3D model capabilities (`coding`, `reasoning`, `speed`), and unit-safe intra-pool cost on a strict Pareto frontier to recommend the best model for new sessions — plus cache-aware `StayCost` vs. `SwitchCost` advice for active long-context sessions.
   - Adjust the **Preference Bias slider** (`-1.0` Save Quota to `+1.0` Max Quality) in the Web Console without ever weakening hard rate-limit or wall-imminent safety gates.
6. **Give every AI coding harness live quota & model awareness via MCP & slash commands**
   - Your AI assistant can check remaining quota (`get_quota_status`), pick the best pool (`recommend_route`), get per-pool model recommendations (`recommend_pool_models`), acknowledge switches (`ack_model_switch`), calibrate throttled pools (`report_pool_event`), and surface a clickable link to the Web Console (`get_console_url`).

## Feature Highlights

### Interactive Web Console & Zero-Jargon Setup
- **One-click open**: Launch from the Hermes Desktop sidebar / status bar / Plugins page, run `qrouter ui`, or type `/quota-console` in chat.
- **Local config auto-discovery**: Reads existing local harness configs (metadata and env variable names only — never echoes raw secrets) so you can import pools in one click.
- **Automatic endpoint detection**: Probes `/models` and endpoint URLs to infer OpenAI vs. Anthropic protocol, model lists, and the right quota adapter automatically.
- **Live pool calibration & controls**: Refresh probes, calibrate 5h/weekly/monthly usage, mark temporary throttling, and add or remove pools live without restarting.

### Native Multi-Harness Plugin Support
- **Hermes (Desktop + CLI)**: Ships `plugin.yaml`, `__init__.py`, and `desktop/plugin.js` — adds a **Quota Router** sidebar item, an in-app embedded console page, a live status-bar indicator dot, a **Settings ▸ Plugins** page with quick-open buttons, `⌘K` palette entry, and `/quota-console` / `/quota-status` slash commands.
- **Gemini CLI / Antigravity**: Ships `gemini-extension.json`, `AGENTS.md`, and `commands/quota-*.toml` (`/quota-console`, `/quota-status`, `/quota-route`).
- **OpenCode & Generic MCP Harnesses**: Ships `opencode.json`, `.mcp.json`, `plugin.json`, and universal `skills/quota-router/SKILL.md`.
- **Safe CLI Integration**: Zero-invasion `qrouter run <harness>` launcher plus `--dry-run`, automatic backup, and one-command `qrouter revert <harness>`.

### Burn-Rate-Aware Per-Pool Model Recommendation
- **Model-agnostic 4-tier catalog**: Built-in packaged model catalog (`data/catalog.json`), optional user catalog (`~/.config/quota-router/catalog.json`), token-boundary heuristic fallback, and per-pool `billing_mode` (`credits` / `usd`), `model_costs`, and `model_overrides`.
- **Strict Pareto frontier & continuous burn-rate pacing**: Normalizes intra-pool costs without mixing billing units, computes continuous headroom budget (`fast_burn` / `balanced` / `slow_burn`) with hysteresis, and picks the best Pareto-optimal model for `long`, `fast`, `boss`, or `general` tasks.
- **Long-context & Prompt Cache safety**: Enforces hard context-window guards (fail-closed on overflow or unknown capacity) and closed-form multi-turn `StayCost` vs. `SwitchCost` analysis so active long-context sessions do not waste quota rebuilding prompt caches unnecessarily.
- **Unified across Web Console, CLI, HTTP API, and MCP**: Inspect per-pool pace badges and collapsible Pareto tables in `/_dashboard`, tune the debounced preference slider (`POST/DELETE /_api/preferences`), query `qrouter recommend` or `GET /_api/recommend`, or call `recommend_pool_models` via MCP.

### Core Proxy & Pacing Engine
- **Zero mandatory dependencies**: Pure Python 3.11+ standard library (`tomllib`, `sqlite3`, `http.client`, `ssl`). Optional `PyYAML` extra for `.yaml` configs.
- **Protocol-preserving streaming passthrough**: Supports `/v1/chat/completions`, `/v1/responses`, `/v1/messages`, and `/v1/models`; relays SSE chunk-by-chunk, preserves `usage` (including split SSE events), and supports opt-in error-code normalization.
- **Three-tier quota sensing**: Background Pull probes (extensible CLI/HTTP adapters), passive local SQLite metering + `Retry-After` / `*-ratelimit-*` header feedback (`metering`), and manual/MCP calibration for closed pools (`manual`).

### Local-First Security & Privacy
- **Credentials by reference first**: Config files store `env`, `env_file`, or `command` references — never plaintext keys. The Web Console explicitly warns users to prefer references; if a user chooses to paste a key, it is written only to a local `0600`-permission `.env` file and never stored in `config.toml` or echoed back.
- **Strict local boundary**: Binds to loopback (`localhost`) by default; non-loopback hosts refuse to start unless `server.auth_token_env` is set and non-empty.
- **Hardened Web Console**: Zero `innerHTML` (safe DOM APIs only), `Content-Security-Policy: frame-ancestors` restricting embedding strictly to localhost / Hermes Desktop, and same-origin CSRF checks on all `/_api/*` write endpoints.

## Quickstart

```bash
# 1. Install (Python 3.11+)
uv tool install git+https://github.com/mmqfans/quota-router.git
# or from a local checkout: uv tool install -e .

# 2. Initialize starter config and open the interactive Web Console
qrouter init
qrouter ui
```

`qrouter ui` starts the local proxy if needed and opens `http://localhost:41580/_dashboard` in your browser so you can scan existing configs or add your first pool visually.

### Native Plugin Installation by Harness

| Harness | How to Install / Connect | What You Get |
|---|---|---|
| **Hermes Desktop / CLI** | Add `mmqfans/quota-router` in **Plugins**, or run `qrouter integrate hermes --apply` | Sidebar button, in-app console page, status-bar live dot, Plugins settings shortcuts, `/quota-console`, `/quota-status`, Skill |
| **Gemini CLI / Antigravity** | `gemini extensions install https://github.com/mmqfans/quota-router` or `qrouter integrate agy --apply` | Auto-registered MCP server, `AGENTS.md` context, `/quota-console`, `/quota-status`, `/quota-route`, Skill |
| **OpenCode** | Point OpenCode to `opencode.json` / `.mcp.json` or launch via `qrouter run opencode` | Local MCP control plane + universal Skill |
| **Codex / Claude Code** | Zero-invasion `qrouter run codex --tier long` / `qrouter run claude --tier fast`, or `qrouter integrate codex --apply` | Pre-configured proxy provider, MCP tools, and reversible backup (`qrouter revert`) |
| **Any OpenAI / Anthropic Client** | Point base URL to `http://localhost:41580/v1` (OpenAI) or `http://localhost:41580` (Anthropic) | Virtual models `auto`, `auto:long`, `auto:fast`, `auto:boss` |

## CLI Reference

| Command | Description |
|---|---|
| `qrouter ui` / `open` | Start proxy if needed and open the interactive Web Console |
| `qrouter init` | Create starter `~/.config/quota-router/config.toml` |
| `qrouter doctor [--probe]` | Validate config, credential presence (masked), and probe health |
| `qrouter start` / `stop` | Manage background proxy daemon |
| `qrouter serve` | Run proxy in foreground |
| `qrouter status [--refresh] [--json]` | Show pool quotas, 5h burn rates, per-pool model picks, cooldowns, and tier picks |
| `qrouter recommend [--pool P] [--task long\|fast\|boss\|general] [--context-tokens N] [--current-model M] [--json]` | Inspect burn-rate-aware per-pool model recommendations, Pareto frontier, and active-session switch advice |
| `qrouter watch [-n 5]` | Live refreshing terminal dashboard |
| `qrouter route <model_or_tier>` | Inspect exact pacing scores for a model or `auto:<tier>` |
| `qrouter calibrate <pool> ...` | Calibrate closed/manual pools or mark throttling |
| `qrouter run <harness> [--tier long]` | Zero-invasion harness launcher with auto-start |
| `qrouter integrate <harness> [--apply]` | Preview or apply harness integration (`agy`, `hermes`, `codex`) |
| `qrouter revert <harness>` | Restore original harness config from latest backup |
| `qrouter mcp` | Start stdio JSON-RPC 2.0 MCP server |
| `qrouter launchd [--write]` | Generate optional macOS LaunchAgent plist |

## Documentation

- [Architecture & Protocol Design](docs/ARCHITECTURE.md)
- [Tiered Pacing & EWMA Algorithm](docs/PACING_ALGORITHM.md)
- [Burn-Rate-Aware Model Recommendation Spec](docs/MODEL_RECOMMENDATION_DESIGN.md)
- [Harness Integration Guide](docs/HARNESS_INTEGRATION.md)
- [Writing Custom Probe Adapters](docs/ADAPTER_GUIDE.md)
- [Universal Cross-Harness Skill](skills/quota-router/SKILL.md)
- [Contributing](CONTRIBUTING.md) | [Changelog](CHANGELOG.md)

## License

[MIT](LICENSE)
