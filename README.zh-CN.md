# quota-router

> [English](README.md) | **简体中文**

**面向多款 AI 编程 Harness 的通用额度感知路由器、零依赖本地流式代理与 MCP 控制面。**

原生适配 **Antigravity (`agy`)**、**Hermes Agent**、**OpenAI Codex**、**Claude Code (`cc`)**、**DSH**、**OpenCode** 及任何兼容 OpenAI / Anthropic 协议的客户端。

## 为什么做 quota-router？

同时持有多个 AI 订阅与 API 套餐时，常遇到三大痛点：

- 某个套餐的短周期滚动窗刚限流，另一个套餐的月度额度却快过期白白浪费。
- 手工切套餐打断心流、容易改坏客户端配置，长对话中途硬切更会击穿长上下文 Prompt Cache。
- 重型跨协议网关常出现 `usage` 丢失、思考字段污染、上游错误码不识别或静默 502。

`quota-router` 采用**混合双层 + 零强制第三方依赖**设计：

- **数据面**：轻量本地 HTTP/1.1 流式代理（`/v1/chat/completions`、`/v1/responses`、`/v1/messages`、`/v1/models`、`/readyz`、`/_status`、`/_dashboard`），同协议零损耗透传 + 首字节前自动故障转移。
- **控制面**：标准 stdio JSON-RPC 2.0 MCP 服务、CLI 与通用 `SKILL.md`，与代理共享同一套 SQLite 状态与 Pacing 引擎，将无法走代理的封闭 OAuth/App 池统一纳入调度。

## 核心特性

- **零强制依赖**：纯 Python 3.11+ 标准库运行（`tomllib`、`sqlite3`、`http.client`、`ssl`），告别依赖冲突；需要 YAML 可选装 `PyYAML`。
- **同协议零损耗透传**：只路由到原生支持同一协议的上游；SSE 逐块转发，完整保留 `usage`，支持可选的轻量错误码归一化。
- **任务分层 × 速率均衡（Tiered Pacing）**：支持 `auto:long`、`auto:fast`、`auto:boss`、`auto` 及具体模型名跨池路由；按多窗口时间进度差、临期紧迫度、EWMA 撞墙预测与时段倍率动态打分。
- **分层会话粘性**：长会话档位（`auto:long`）保持粘性护住 Prompt Cache；短单发档位（`auto:fast`）按请求实时均衡。
- **首字节前故障转移**：首个有效字节发出前遇 `429 / 5xx / 空流 / 断连` 自动切次优池并记录冷却；`400/413/422` 直通不重试；全池耗尽返回带 `Retry-After` 的 `503`，绝不静默越档切高价模型。
- **三级融合探针**：后台 Pull 探针（CLI/HTTP 适配器）+ 本地 SQLite 代理记账与响应头反哺（`metering`）+ 封闭池 CLI/MCP 手动校准（`manual`）。
- **安全接入**：零侵入启动器 `qrouter run <harness>` + 默认 `--dry-run`、自动备份与一键 `revert` 的 `qrouter integrate <agy|hermes|codex>`。
- **内置交互式本地控制台与可观测性**：终端 `status` / `watch`、零前端构建的交互式网页控制台 `/_dashboard`（支持一键扫描本机已有配置、零术语向导录入与自动协议/模型探测、封闭池快捷校准与同源 CSRF 防护）、SQLite 轨迹与脱敏 JSONL 审计日志。
- **凭证安全优先**：`config.toml` 绝不落盘明文 Key，仅存 `env` / `env_file` / `command` 引用；网页表单明确强烈建议使用引用方式，若选择粘贴 Key 则仅写入本机 `0600` 权限 `.env` 且永不回显。

## 快速上手

```bash
# 从 GitHub 或本地安装（需 Python 3.11+）
uv tool install git+https://github.com/mmqfans/quota-router.git
# 或本地开发安装：uv tool install -e .

# 初始化配置并自检凭证与探针
qrouter init
qrouter doctor --probe

# 启动守护进程并查看看板
qrouter start
qrouter status
```

浏览器打开 `http://localhost:41580/_dashboard` 即可查看实时配额与路由看板。

### 接入各类 Harness

```bash
# 零侵入试用（不改动原配置文件）
qrouter run codex --tier long
qrouter run claude --tier fast

# 预览持久化集成（默认 dry-run）
qrouter integrate agy
qrouter integrate hermes
qrouter integrate codex

# 确认写入（自动备份，可随时 `qrouter revert <harness>` 还原）
qrouter integrate codex --apply
```

## 完整文档

- [架构设计与协议边界](docs/ARCHITECTURE.md)
- [Tiered Pacing 与 EWMA 算法](docs/PACING_ALGORITHM.md)
- [多 Harness 接入指南](docs/HARNESS_INTEGRATION.md)
- [自定义套餐探针开发指南](docs/ADAPTER_GUIDE.md)
- [通用跨 Harness 技能（SKILL.md）](skills/quota-router/SKILL.md)
- [贡献指南](CONTRIBUTING.md) | [变更日志](CHANGELOG.md)

## 开源协议

[MIT](LICENSE)
