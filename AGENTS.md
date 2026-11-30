# quota-router Agent Instructions

Use the `quota-router` MCP server to check pool quotas, choose optimal routing tiers, and open the local Web Console:

- **Open Web Console**: call `get_console_url()` and present the clickable link (`http://localhost:41580/_dashboard`), or advise the user to run `qrouter ui`.
- **Check live quotas**: call `get_quota_status(refresh=false)` before spawning subagents or long multi-turn tasks.
- **Pick optimal pool/model**: call `recommend_route(tier="long" | "fast" | "boss" | "heavy_package", include_control_plane=true)`.
- **Report throttling / calibrate closed pools**: call `report_pool_event(pool_id=..., throttled_minutes=...)`.

Follow `skills/quota-router/SKILL.md` for full tiering and two-round stop-loss escalation rules.
