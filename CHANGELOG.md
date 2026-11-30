# Changelog

All notable changes to `quota-router` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-11-30

### Added
- **Core Tiered Pacing engine**: Multi-window time-progress gap scoring, expiring-plan urgency boost, EWMA burn-rate time-to-wall prediction, peak-hour pricing multiplier penalty, and tiered sticky session pinning.
- **Zero-dependency streaming HTTP/1.1 proxy**: Protocol-preserving passthrough for `/v1/chat/completions`, `/v1/responses`, `/v1/messages`, plus `/v1/models`, `/readyz`, `/_status`, and `/_dashboard`.
- **Pre-first-byte failover**: Automatic failover on `429 / 5xx / empty stream / connection drop` before the first chunk is written, direct passthrough on `400 / 413 / 422`, upstream `Retry-After` / `*-ratelimit-*` header feedback, and configurable error-code normalization.
- **Five built-in quota probe adapters**: `opencode_go`, `commandcode`, `volcengine_ark`, `manual` (closed OAuth/App pools with auto-expiry), and `metering` (local SQLite token budgeting).
- **MCP Server**: Zero-dependency JSON-RPC 2.0 stdio MCP exposing `get_quota_status`, `recommend_route`, `report_pool_event`, `reset_pool_cooldown`, and `list_tiers`.
- **Multi-harness integration**: Zero-invasion `qrouter run <harness>` launcher with `/readyz` auto-start, plus `--dry-run` + auto-backup + `revert` persistent integrators for `agy`, `hermes`, and `codex`.
- **Observability & Daemon**: SQLite telemetry store, redacted JSONL audit logs, `qrouter status` / `watch`, zero-build embedded Web Dashboard (`/_dashboard`), and optional macOS `launchd` plist generator.
- **Documentation & Universal Skill**: English & Chinese READMEs, architecture/pacing/integration/adapter docs, and universal `skills/quota-router/SKILL.md`.
