# Multi-Harness Integration Guide

`quota-router` supports three progressive levels of integration so you can start with zero risk and graduate to persistent setup.

## Level 1: Zero-Invasion Launcher (`qrouter run`)

Does not modify any harness configuration file. Automatically checks `GET /readyz`, starts the local proxy if needed, and injects temporary overrides for the session:

```bash
qrouter run codex --tier long
qrouter run claude --tier fast
qrouter run hermes --tier long
qrouter run dsh --tier long
```

## Level 2: Persistent Integration (`qrouter integrate` + `qrouter revert`)

Every persistent integration defaults to `--dry-run`. Passing `--apply` automatically saves a timestamped backup to `~/.local/share/quota-router/backups/`.

### Antigravity (`agy`)

```bash
qrouter integrate agy          # preview
qrouter integrate agy --apply  # installs universal SKILL.md to ~/.agents/skills/quota-router/SKILL.md
```

Register the printed `mcpServers.quota-router` block in Antigravity MCP settings so `agy` can call `get_quota_status`, `recommend_route`, and `report_pool_event` before dispatching subagents or closed-pool tasks.

### Hermes Agent (`hermes`)

```bash
qrouter integrate hermes          # preview
qrouter integrate hermes --apply  # creates isolated ~/.hermes/profiles/quota-router/config.yaml
```

Your existing Hermes profiles remain untouched. Test with `hermes -p quota-router chat`.

### OpenAI Codex (`codex`)

```bash
qrouter integrate codex          # preview
qrouter integrate codex --apply  # appends [model_providers.quota-router] & [mcp_servers.quota-router]
```

Your default `model_provider` in `~/.codex/config.toml` is not changed. Activate per session via `codex -c model_provider=quota-router -c model=auto:long`, or revert anytime via `qrouter revert codex`.

## Level 3: Claude Code (`cc`), DSH, OpenCode & Generic Clients

- **OpenAI Chat Completions / Responses clients**: set `OPENAI_BASE_URL=http://localhost:41580/v1`, `OPENAI_API_KEY=qrouter-local`, and `model=auto:long` (or `auto:fast`, `auto:boss`, `auto`).
- **Anthropic Messages clients (Claude Code)**: set `ANTHROPIC_BASE_URL=http://localhost:41580`, `ANTHROPIC_API_KEY=qrouter-local`, `CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY=1`.
- **Per-request override headers**: `X-Quota-Tier`, `X-Model-Override`, `X-Pool-Override`.
