# quota-router

> [English](README.md) | **简体中文**

**面向多款 AI 编程 Harness 的通用额度感知路由器、可视化本地控制台、零依赖流式代理与跨工具原生插件。**

原生适配 **Hermes（桌面端 + CLI）**、**Antigravity (`agy`) / Gemini CLI**、**OpenAI Codex**、**Claude Code (`cc`)**、**OpenCode**、**Cursor / Windsurf**、**DSH** 及任何兼容 OpenAI / Anthropic 协议的客户端。

---

## 这个插件能做什么？

如果你手上同时有多个 AI 订阅套餐、API 中转或不同厂商的额度，`quota-router` 可以帮你把它们统一管起来，充当所有 AI 编程工具共享的本地额度大脑：

1. **可视化网页控制台，不用手改配置文件**
   - 运行 `qrouter ui`（或在 **Hermes 桌面端左侧边栏**直接点击 **Quota Router**）即可打开内置控制台 `http://localhost:41580/_dashboard`。
   - 点击「扫描本机已有配置」即可一键导入已配好的接口与环境变量引用；也可以只填一个接口地址，自动探测协议类型、可用模型列表和最合适的额度统计方式。
2. **自动挑选最健康的套餐池，少撞限流、不浪费临期额度**
   - 按任务场景划分虚拟档位（`auto:long` 长对话编程、`auto:fast` 短单发快改、`auto:boss` 疑难升级、`auto` 自动）。
   - 实时综合 **5 小时 / 周 / 月多窗口时间进度差**、**临期套餐紧迫度**、**EWMA 燃速撞墙预测** 和 **高峰时段倍率** 动态打分，优先把快过期或余量充足的额度用起来。
3. **首字节前无感故障转移，长会话不丢缓存**
   - 首个有效字节返回前如果遇到 `429 / 5xx / 空流 / 断连`，代理自动记录冷却并切换下一个候选池重试，对话不中断。
   - 长会话档位（`auto:long`）默认保持会话粘性，避免中途乱切击穿 Prompt Cache；短单发档位（`auto:fast`）按请求实时均衡。
4. **把无法走代理的封闭 OAuth / App 套餐也纳入统一调度**
   - 封闭客户端或 OAuth 订阅可以作为控制面池录入，在网页控制台一键校准已用比例或标记限流冷却，AI 调度时一并纳入决策。
5. **根据实时消耗速率推荐池内最优模型，支持一键切换**
   - 综合多窗口燃速、四维模型能力（`coding` / `reasoning` / `speed` / `writing`）与池内单位一致的相对成本，基于严格 Pareto 前沿为新会话推荐最优模型；对已有长上下文的活跃会话，提供兼顾 Prompt Cache 重建成本的闭式 `StayCost` vs. `SwitchCost` 切换建议。
   - 在每个套餐池卡片上直接对比**当前模型 vs. 推荐模型**并一键切换，同时提供**模型偏好滑块**（`-1.0` 省额度 ～ `+1.0` 优先质量），绝不覆盖硬限流或撞墙保护。
6. **角色感知多档位路由与跨家族审阅（Cross-Family Review）**
   - 支持为不同角色（`engineer` / `auditor` / `analyst` / `scribe` / `life`）匹配最合适的模型家族与套餐池；审阅档位可配置 `avoid_same_family_as`，自动避开开发档位当前使用的模型家族，避免同家族模型「自己审自己」的盲区。
7. **单窗口重置时间倒计时与按量计费 API 卡片统一纳管**
   - 订阅套餐的 5 小时 / 周 / 月进度条旁实时展示**精确重置时间与倒计时**；按量付费（Pay-As-You-Go）API 独立分区展示实时账户余额、单价费率与 24h / 30d 美元消费估算。
8. **让任意 AI 助手直接感知额度与模型建议（MCP + 斜杠命令）**
   - 通过内置 MCP 服务，AI 助手可以在派发任务前主动查额度（`get_quota_status`）、选最优池（`recommend_route`）、查询单池模型推荐（`recommend_pool_models`）、确认模型切换（`ack_model_switch`）、上报限流校准（`report_pool_event`），并直接给出可点击的控制台入口（`get_console_url`）。

## 核心功能一览

### 暗色遥测控制台、窗口重置倒计时与一键切模型
- **多种一键打开方式**：Hermes 桌面端侧边栏 / 底部状态栏绿点 / Plugins 设置页内直接点击，或终端运行 `qrouter ui`，或在聊天框输入 `/quota-console`。
- **每窗口重置时间与倒计时**：5 小时 / 周 / 月每条进度条旁实时展示重置时刻与剩余倒计时，内置服务端 `now_utc` 时钟偏移校准、日历合法性校验、`fixed` / `rolling_idle` / `unknown` 语义兜底、本地时区悬停提示，以及 `visibilitychange` 后台页面降频轮询。
- **按量付费 API 专属卡片**：将 Pay-As-You-Go API 与订阅套餐清晰分区，直观展示输入/输出 Token 单价、实时账户余额（如 DeepSeek `/user/balance`）、24h / 30d 美元消费估算与池内模型直选。
- **一键切换推荐模型**：每张套餐池卡片采用双行**当前模型 vs. 推荐模型**对比布局，点击即可通过严格同源 CSRF 保护的 `POST /_api/pools/<id>/switch-model` 完成切换，并支持展开查看透明 Pareto 候选表。
- **本机配置与 `.env` 变量名一键扫描**：只读扫描本机常见工具配置与 `.env` 环境变量名（绝不回显明文 Key），并自动探测 `/models` 推断 OpenAI / Anthropic 协议与探针模式。
- **实时校准与热管理**：在页面内直接刷新探针、校准 5h/周/月已用比例、标记临时限流、增删套餐池，改动即时生效无需重启。

### 角色感知多档位路由与跨家族审阅（Cross-Family Review）
- **四维能力画像与 12 大家族自动识别**：模型目录扩展至四维能力（`coding` / `reasoning` / `speed` / `writing`），完整覆盖传统任务（`long` / `fast` / `boss` / `general`）与 5 类角色任务（`engineer` / `auditor` / `analyst` / `scribe` / `life`），自动识别 12 个主流模型家族（`claude`、`gpt`、`gemini`、`glm`、`minimax`、`kimi`、`deepseek`、`qwen`、`doubao`、`llama`、`mistral`、`grok`）。
- **按需开启的无偏跨池融合打分**：档位可配置 `role_score_weight`，将多窗口额度健康度与角色适配度平滑融合，在额度充裕时保持跨池零价格偏置。
- **并发安全的跨家族审阅机制**：通过 `avoid_same_family_as`（搭配 `family_conflict_penalty` 软惩罚或 `strict_cross_family = true` 严格互斥）让审阅档位自动避开开发档位当前使用的模型家族；基于原子 CAS 状态机同时支持**跨协议隔离**与**同协议自动避让**，严格模式下无可用异家族池时返回明确的 `503 cross_family_exhausted`。
- **多协议 `/_status` 实时预览**：控制台与 `/_status` 中的档位卡片直观展示角色徽章、跨家族约束与按 `preferred_protocol` 计算的实时主选池。

### 多 Harness 原生插件体验
- **Hermes（桌面端 + CLI）**：内置 `plugin.yaml`、`__init__.py`、`desktop/plugin.js` 统一插件——在 Hermes 桌面端直接增加**左侧边栏入口**、**应用内嵌控制台页面**、**底部状态栏实时绿点**、**Settings ▸ Plugins 快捷按钮**、`⌘K` 命令面板入口，以及 `/quota-console`、`/quota-status` 对话命令。
- **Gemini CLI / Antigravity**：内置 `gemini-extension.json`、`AGENTS.md` 与 `commands/quota-*.toml`（提供 `/quota-console`、`/quota-status`、`/quota-route`）。
- **OpenCode / Cursor / Windsurf 等通用工具**：内置 `opencode.json`、`.mcp.json`、`plugin.json` 与通用跨工具技能 `skills/quota-router/SKILL.md`。
- **安全可逆的 CLI 集成**：提供零侵入启动器 `qrouter run <harness>`，以及默认 `--dry-run` 预览、自动备份、随时 `qrouter revert` 一键还原的持久化集成。

### 基于消耗速率的单池模型推荐引擎
- **模型无关的四级能力目录**：内置打包模型目录（`data/catalog.json`）、可选本地自定义目录（`~/.config/quota-router/catalog.json`）、词边界启发式兜底，以及池级 `billing_mode`（`credits` / `usd`）、`model_costs` 与 `model_overrides` 覆盖。
- **严格 Pareto 前沿与连续燃速节流**：池内成本按同一计费单位无量纲归一化（不混算积分与美元），结合多窗口滞回状态（`fast_burn` / `balanced` / `slow_burn`），按任务类型（`long` / `fast` / `boss` / `general`）推荐帕累托最优模型。
- **长上下文与 Prompt Cache 安全护栏**：强制校验上下文容量上限（超限或未知容量 Fail-Closed），并通过多轮闭式成本模型计算留守与切换收益，防止长对话中途盲目切模型击穿缓存。
- **Web / CLI / HTTP API / MCP 全端一致**：在控制台 `/_dashboard` 查看各池燃速徽章、可折叠透明 Pareto 候选表与模型偏好滑块（`POST/DELETE /_api/preferences`），或在终端运行 `qrouter recommend`、调用 `GET /_api/recommend` 与 MCP `recommend_pool_models`。

### 零依赖流式代理 & Pacing 调度引擎
- **零强制第三方依赖**：纯 Python 3.11+ 标准库运行（`tomllib`、`sqlite3`、`http.client`、`ssl`），告别依赖冲突；需要 `.yaml` 配置时可选装 `PyYAML`。
- **同协议零损耗透传**：原生支持 `/v1/chat/completions`、`/v1/responses`、`/v1/messages`、`/v1/models`；SSE 逐块转发，完整保留 `usage`（含 Anthropic 分段 SSE 合并），支持可选的轻量错误码归一化。
- **三级融合额度感知**：后台 Pull 探针（可扩展 CLI/HTTP 适配器）+ 本地 SQLite 代理记账与响应头反哺（`metering`）+ 封闭池手动/MCP 校准（`manual`）。

### 本地优先的隐私与安全设计
- **强烈推荐凭据引用，配置绝不落盘明文 Key**：`config.toml` 只保存 `env` / `env_file` / `command` 引用；网页表单明确提示优先用引用方式，若用户选择直接粘贴 Key，也只会写入本机 `0600` 权限的 `~/.config/quota-router/.env`，且绝不回显给前端或写入日志。
- **严格本地边界**：默认仅监听本机回环地址；若监听非本机地址，必须配置 `server.auth_token_env` 才允许启动，变量为空时 Fail-Closed 拒绝访问。
- **控制台安全加固**：前端零 `innerHTML`（全量安全 DOM API 防 XSS）、`Content-Security-Policy: frame-ancestors` 仅允许本机和 Hermes 桌面端内嵌、所有 `/_api/*` 写接口强制同源 CSRF 校验。

## 快速上手

```bash
# 1. 安装（需 Python 3.11+）
uv tool install git+https://github.com/mmqfans/quota-router.git
# 或本地开发安装：uv tool install -e .

# 2. 初始化配置并一键打开网页控制台
qrouter init
qrouter ui
```

运行 `qrouter ui` 会自动拉起本地代理并在浏览器打开 `http://localhost:41580/_dashboard`，直接在界面里扫描或添加你的套餐池即可。

### 各 Harness 原生接入方式

| Harness | 安装 / 接入方式 | 获得的能力 |
|---|---|---|
| **Hermes 桌面端 / CLI** | 在 Hermes **Plugins** 页填入 `mmqfans/quota-router`，或执行 `qrouter integrate hermes --apply` | 侧边栏入口、应用内嵌控制台页、状态栏绿点、Plugins 设置快捷按钮、`/quota-console`、`/quota-status`、Skill |
| **Gemini CLI / Antigravity** | `gemini extensions install https://github.com/mmqfans/quota-router` 或 `qrouter integrate agy --apply` | 自动注册 MCP、`AGENTS.md` 上下文、`/quota-console` `/quota-status` `/quota-route` 命令、Skill |
| **OpenCode** | 使用仓库内 `opencode.json` / `.mcp.json` 或执行 `qrouter run opencode` | 本地 MCP 控制面 + 通用 Skill |
| **Codex / Claude Code** | 零侵入试用 `qrouter run codex --tier long` / `qrouter run claude --tier fast`，或 `qrouter integrate codex --apply` | 自动配置代理 Provider、MCP 工具与可回滚备份（`qrouter revert`） |
| **任意 OpenAI / Anthropic 客户端** | 将 Base URL 指向 `http://localhost:41580/v1`（OpenAI）或 `http://localhost:41580`（Anthropic） | 直接使用虚拟模型 `auto`、`auto:long`、`auto:fast`、`auto:boss` 及自定义角色档位（如 `auto:engineer`、`auto:auditor`、`auto:analyst`、`auto:scribe`、`auto:life`） |

## 常用 CLI 命令

| 命令 | 说明 |
|---|---|
| `qrouter ui` / `open` | 自动拉起代理并在浏览器打开交互式网页控制台 |
| `qrouter init` | 生成初始配置文件 `~/.config/quota-router/config.toml` |
| `qrouter doctor [--probe]` | 校验配置、凭证可用性（脱敏）与探针健康状态 |
| `qrouter start` / `stop` | 启动 / 停止后台代理守护进程 |
| `qrouter serve` | 前台运行代理服务 |
| `qrouter status [--refresh] [--json]` | 查看各池配额、5h 燃速、单池推荐模型、冷却与各档位推荐 |
| `qrouter recommend [--pool P] [--task long\|fast\|boss\|general] [--context-tokens N] [--current-model M] [--json]` | 查看基于消耗速率的单池模型推荐、Pareto 前沿与长会话切换建议 |
| `qrouter watch [-n 5]` | 终端实时刷新看板 |
| `qrouter route <model_or_tier>` | 查看指定模型或 `auto:<tier>` 的详细 Pacing 评分 |
| `qrouter calibrate <pool> ...` | 手动校准封闭池用量或标记限流冷却 |
| `qrouter run <harness> [--tier long]` | 零侵入启动器（不改原配置，自动拉起代理） |
| `qrouter integrate <harness> [--apply]` | 预览或应用持久化集成（`agy` / `hermes` / `codex`） |
| `qrouter revert <harness>` | 从最近一次备份一键还原原客户端配置 |
| `qrouter mcp` | 启动标准 stdio JSON-RPC 2.0 MCP 服务 |
| `qrouter launchd [--write]` | 生成可选的 macOS LaunchAgent 自启配置 |

## 完整文档

- [架构设计与协议边界](docs/ARCHITECTURE.md)
- [Tiered Pacing 与 EWMA 算法](docs/PACING_ALGORITHM.md)
- [单池消耗速率模型推荐设计规范](docs/MODEL_RECOMMENDATION_DESIGN.md)
- [角色感知路由、跨家族审阅与窗口重置时间 PRD](docs/PRD_ROLE_ROUTING_AND_WINDOW_RESET.md)
- [多 Harness 接入指南](docs/HARNESS_INTEGRATION.md)
- [自定义套餐探针开发指南](docs/ADAPTER_GUIDE.md)
- [通用跨 Harness 技能（SKILL.md）](skills/quota-router/SKILL.md)
- [贡献指南](CONTRIBUTING.md) | [变更日志](CHANGELOG.md)

## 开源协议

[MIT](LICENSE)
