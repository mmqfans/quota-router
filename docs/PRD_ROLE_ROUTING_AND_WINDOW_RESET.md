# PRD：quota-router 角色感知多 Profile 路由、异族审查与窗口刷新时间展示

- **版本**：v3.3（最终审定版，独立架构与工程审核结论：**VERDICT: `PASS`**）
- **目标仓库**：`quota-router`
- **适用范围**：`src/quota_router/`（核心路由、模型目录、配置校验、探针、代理与 Web 控制台）、`tests/`
- **架构原则**：Python 3.11+ 零第三方依赖、协议保持型代理（protocol-preserving，不做跨协议转译）、向后兼容存量配置与测试、XSS-safe DOM（零 `innerHTML`）、严格同源 CSRF 与 RFC 8259 有限数值约束

---

## 1. 背景与目标

### 1.1 业务背景
1. **多 Profile 角色差异化**：在多 Agent / 多 Profile 工作流中（如 `engineer`、`auditor`、`analyst`、`scribe`、`life` 等不同职责角色），现有路由仅按池级余量评分，未区分不同角色对编程/推理/速度/写作的能力偏好，也未考虑不同模型在不同套餐中的消耗倍率差异。
2. **异族交叉审查（Cross-Family Review）**：工程实现（`engineer`）与代码/方案审核（`auditor`）应避免使用同一模型家族（如均落入 `deepseek` 或 `claude`），降低同源盲区风险；在多协议混合池环境下（如 CommandCode 仅支持 Anthropic `/v1/messages`，而 OpenCode Go / 火山方舟支持 OpenAI `/v1/chat/completions`），需明确协议边界与确定性跨协议感知。
3. **配额窗口刷新时间可视化**：Web 控制台（含 Hermes Desktop 内嵌页）当前仅展示 `5小时窗口`、`周窗口`、`月窗口` 的已用百分比进度条，未展示各窗口的刷新/重置时间，用户无法直观判断距离额度回满还有多久。

### 1.2 核心目标
- **G1 角色感知路由**：支持按角色档位（`auto:engineer`、`auto:auditor`、`auto:analyst`、`auto:scribe`、`auto:life` 等）结合 4D 能力档案、池内消耗倍率与实时余量进行无偏置跨池选型。
- **G2 并发安全异族审查**：支持 1-hop 异族避让与可选严格异族模式，在并发请求与 failover 场景下无竞态、无跨协议误判。
- **G3 窗口刷新时间展示**：在每个套餐卡片的 `5小时窗口`、`周窗口`、`月窗口` 进度条标签后展示精准的本地刷新时间与相对倒计时，支持服务端时钟补偿、跨年/过期处理与语义准确的空值降级。
- **G4 零回归向后兼容**：默认 `role_score_weight = 0.0`（显式 opt-in），存量 4 个任务（`long` / `fast` / `boss` / `general`）与全部 48 项既有测试行为零漂移。

---

## 2. 功能需求详述

### FR-1：4D 能力档案与模型家族识别（`models.py`、`catalog.py`、`catalog.json`）

#### 1.1 `ModelProfile` 扩展
- 新增可选字段：
  - `writing: float = 75.0`（合法范围 `[0.0, 100.0]`）
  - `family: str = "unknown"`（归一化为 `.strip().lower()`，合法正则 `^[a-z0-9_-]{1,32}$`）
- **4 层合并管线显式字段追踪**：
  - 合并顺序：`heuristic` -> `builtin_catalog` -> `user_catalog` -> `pool_overrides`。
  - 维护 `explicit_fields: set[str]`，**仅**由 `builtin_catalog`、`user_catalog`、`pool_overrides` 写入（`heuristic` 层绝不写入 `explicit_fields`，避免污染显式优先级或误触发推导）。
  - 任意非启发式层显式提供合法 `writing`（非 `None`、非 `bool`、有限且在 `[0, 100]`）时记录 `"writing" in explicit_fields`；更高层仅修改 `coding`/`reasoning` 时不得覆盖已显式设置的 `writing`。
  - `user_catalog` 单条非法 `writing`/`family` 沿用 `load_user_catalog()` 的 per-entry skip + error log 策略，不影响其他有效条目。
  - 4 层合并完成后，仅当 `"writing" not in explicit_fields` 且（`"coding" in explicit_fields` 或 `"reasoning" in explicit_fields`）时推导：`writing = round(0.5 * coding + 0.5 * reasoning, 2)`。

#### 1.2 模型家族推断 `infer_model_family(model_id)`
- 剥离 provider 前缀：`base = model_id.rsplit("/", 1)[-1].strip().lower()`，按 `_TOKEN_SPLIT_RE` 分词为有序列表 `tokens`。
- **空词元保护**：若 `not tokens`（空串或纯分隔符），立即返回 `"unknown"`，严禁访问 `tokens[0]` 或触发空迭代误判。
- **匹配规则**：
  - 对常规词干 `kw`，支持精确匹配或词干紧跟纯数字版本尾缀：`tok == kw or (tok.startswith(kw) and tok[len(kw):].isdigit())`（覆盖 `qwen2.5`、`llama3.1`、`glm4`、`gemma2` -> `gemini`）。
  - 对 `gpt` 额外支持 `re.match(r"^gpt\d+[a-z]?$", tok)`（覆盖 `gpt4o`）。
  - `o1` / `o3` / `o4` 仅精确匹配 `tokens[0]`；`seed` 仅匹配 `tokens[:2]`，防止通用英文词误伤。
- **左到右首次命中胜出**（确保 `deepseek-r1-distill-qwen-32b` 确定性归属 `deepseek`）：
  - `claude`: `claude`, `sonnet`, `haiku`, `opus`
  - `deepseek`: `deepseek`
  - `glm`: `glm`, `chatglm`, `zhipu`
  - `gpt`: `gpt`, `chatgpt`, `codex`, `o1`/`o3`/`o4`（仅 `tokens[0]`）
  - `gemini`: `gemini`, `gemma`（`gemma` / `gemma2` 统一归入 `gemini` 家族）
  - `qwen`: `qwen`, `qwq`
  - `llama`: `llama`
  - `doubao`: `doubao`, `seed`（仅 `tokens[:2]`）
  - `kimi`: `kimi`, `moonshot`
  - `minimax`: `minimax`
  - `mistral`: `mistral`, `mixtral`, `codestral`
  - `grok`: `grok`
- 无匹配返回 `"unknown"`；`catalog.json` 与 `model_overrides` 中显式配置的 `family` 优先于启发式。

#### 1.3 向后兼容的 4D `TASK_WEIGHTS` 与 `TASK_INPUT_RATIO`
- **存量任务**（`writing = 0.00`，与 3D 评分完全等价）：
  - `long`: `(0.55, 0.30, 0.15, 0.00)`
  - `fast`: `(0.40, 0.15, 0.45, 0.00)`
  - `boss`: `(0.35, 0.60, 0.05, 0.00)`
  - `general`: `(0.45, 0.35, 0.20, 0.00)`
- **新增角色任务**（四维权重和严格为 `1.00`）：
  - `engineer`: `(0.50, 0.25, 0.15, 0.10)`，`TASK_INPUT_RATIO = 0.80`
  - `auditor`: `(0.30, 0.55, 0.05, 0.10)`，`TASK_INPUT_RATIO = 0.80`
  - `analyst`: `(0.35, 0.45, 0.10, 0.10)`，`TASK_INPUT_RATIO = 0.75`
  - `scribe`: `(0.10, 0.20, 0.20, 0.50)`，`TASK_INPUT_RATIO = 0.60`
  - `life`: `(0.15, 0.20, 0.35, 0.30)`，`TASK_INPUT_RATIO = 0.60`

---

### FR-2：档位角色 Schema、严格校验与 TOML 持久化（`config.py`、`config_writer.py`）

#### 2.1 `TierConfig` 新增可选字段
| 字段 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `task` | `str` | `"general"` | 角色任务类型，须属于 `TASK_WEIGHTS` |
| `preferred_protocol` | `str \| None` | `None` | 仅用于 `/_status` 模拟预览与 `active_family(peer)` 静态回退的首选协议（`chat_completions` / `responses` / `messages`）；**绝不**改变或覆盖运行时实际 HTTP 端点协议 |
| `avoid_same_family_as` | `list[str]` | `[]` | 异族避让的目标 peer tier 列表 |
| `family_conflict_penalty` | `float` | `50.0` | 同族软惩罚分值（`[0.0, 200.0]`） |
| `strict_cross_family` | `bool` | `False` | 为 `True` 时硬过滤同族候选，无可用池返回 503 |
| `role_score_weight` | `float` | `0.0` | 角色评分融合权重（`[0.0, 1.0]`，默认 `0.0` 显式 opt-in） |

#### 2.2 `RouterConfig.validate()` 校验清单
1. 全部数值字段（`writing`、`family_conflict_penalty`、`role_score_weight`）复用 `_is_finite_num()`，严格拒绝 `bool`、NaN、Inf。
2. `tier.task` 必须存在于 `TASK_WEIGHTS`。
3. `tier.avoid_same_family_as` 必须满足 `isinstance(v, list)`（拒绝裸字符串），元素均为非空 `str`、无重复、均存在于 `self.tiers`、禁止自引用，并通过 DFS 校验无环。
4. `tier.preferred_protocol` 若非 `None`：必须属于 `{"chat_completions", "responses", "messages"}`；且若该 tier 存在非 `control_plane_only` 的启用候选池，至少一个启用候选池需支持 `preferred_protocol`。
5. `pool.model_overrides[m]["family"]` 若非 `None`：必须为 `str`，归一化后匹配 `^[a-z0-9_-]{1,32}$`。
6. `pool.model_costs` 语义明确为相对该池标准主力模型 `1.0` 的无量纲消耗倍率。

#### 2.3 TOML 持久化（`config_writer.py`）
- `serialize_config_to_toml()` 显式写出全部 6 个 `TierConfig` 新字段与 `model_overrides` 中的 `writing`/`family`。
- `preferred_protocol is None` 时省略该键（TOML 无 `null` 字面量）；协议集合按有序 `list[str]`（非 `set`）写出；布尔值使用小写 `true`/`false`，写前执行 `assert_all_finite`。

---

### FR-3：跨池无偏置融合评分算法（`pacing.py`）

保留全部既有硬门控与 `S_pool` 计算不变；仅当 `tier_cfg is not None` 且 `tier_cfg.role_score_weight > 0` 时叠加 `S_role`。

#### 3.1 统一对数超额代价公式（满足 IIA，跨池零偏置，无低余量饱和悬崖）
- **配额池（`pool.probe != "metering"`）**：
  - `m_cost = max(0.0, pool.model_costs.get(cand.model, prof.credit_multiplier))`
  - `c_fixed = clamp(m_cost * peak_mult * ctx_mult, 0.0, 20.0)`
  - `b_safe = max(0.25, B_score)`
  - `over = max(0.0, (c_fixed - b_safe) / b_safe)`
  - `cost_pen = min(45.0, (4.0 / b_safe) * math.log1p(over) + (3.0 / max(0.5, b_safe)) * math.log1p(c_fixed))`
- **按量 API 池（`pool.probe == "metering"`）**：
  - `r_in = TASK_INPUT_RATIO.get(tier_cfg.task, 0.70)`
  - `raw_usd = max(0.0, r_in * prof.input_price_per_mtok + (1.0 - r_in) * prof.output_price_per_mtok)`
  - `c_usd_norm = clamp(raw_usd / 3.0, 0.0, 20.0)`（固定全局锚点 `C_USD_REF = $3.0/M`）
  - `over_usd = max(0.0, c_usd_norm - 1.0)`
  - `cost_pen = min(45.0, 4.0 * math.log1p(over_usd) + 3.0 * math.log1p(c_usd_norm))`
- **角色分与总分**：
  - `S_role = tier_cfg.role_score_weight * clamp((Q_task - 75.0) - cost_pen, -35.0, 25.0)`（推荐启用权重 `0.5`）
  - `score = S_pool + S_role + S_family`，结果强制经过 `math.isfinite` 校验。

#### 3.2 关键数值基线（已通过独立复算）
| 相对倍率 | `B=1.0` 配额池 | 按量 API 池 | 跨池差值 | `B=0.25`（极度快耗）配额池 |
| :--- | ---: | ---: | ---: | ---: |
| `0.2x` | 0.55 | 0.55 | 0.00 | 1.09 |
| `0.3x` | 0.79 | 0.79 | 0.00 | 4.49 |
| `0.5x` | 1.22 | 1.22 | 0.00 | 13.52 |
| `1.0x` | 2.08 | 2.08 | 0.00 | 26.34 |
| `1.5x` | 4.37 | 4.37 | 0.00 | 34.17 |
| `3.0x` | 8.55 | 8.55 | 0.00 | 45.00 |
| `5.0x` | 11.81 | 11.81 | 0.00 | 45.00 |

---

### FR-4：CAS 令牌并发安全的 1-hop 异族审查（`pacing.py`、`proxy.py`）

#### 4.1 并发安全状态机
- `PacingRouter` 维护严格作为**叶子锁**的 `self._tier_family_lock = threading.RLock()`（仅包裹纯内存操作，绝不跨网络/SQLite I/O 持有）：
  - `_family_seq: int = 0`（单调递增 CAS 令牌）
  - `_tier_confirmed_family: dict[str, tuple[str, float, int]]`（`tier -> (family, ts, seq)`，启动时从 SQLite `request_events` 最近 2xx 预热）
  - `_tier_inflight_family: dict[str, dict[int, tuple[str, float]]]`（`tier -> {token: (family, ts)}`）
- 生命周期方法：
  - `begin_tier_family(tier, family, now_ts) -> token`
  - `update_tier_family(tier, token, family, now_ts)`（failover 切换候选前刷新）
  - `confirm_tier_family(tier, token, family, now_ts)`（移除 `token`，仅当 `(now_ts, token) > (existing_ts, existing_seq)` 时更新 `confirmed`）
  - `rollback_tier_family(tier, token)`（**仅**执行 `pop(token, None)`，绝不覆写 `confirmed`，多次调用幂等无异常；在 `proxy.py` 请求路径中置于 `try...finally` 防止客户端断连或流式中断造成 `in_flight` 滞留）
- 内存读取 `get_active_tier_family(tier, now_ts, ttl)`：先清过期 `in_flight` 取最新 `(ts, token)`；若无则取未过期 `confirmed`；若独立 MCP/CLI 进程只读且内存无新鲜记录，可按 `request_events` 最近 2xx 回查兜底。

#### 4.2 1-hop 确定性 `active_family(peer)` 4 步解析
1. 若带 `session_id` 且 `session_pins` 命中 `f"{peer}:{session_id}"` -> 返回 pinned model 的 `family`。
2. 调用 `get_active_tier_family(peer, now_ts, session_ttl)`。
3. **唯一确定性静态回退（严禁代入调用方协议）**：对 `peer_tier.candidates` 按 `priority` 降序遍历；若 `peer_tier.preferred_protocol` 非空则过滤支持该协议且健康的池，否则不过滤协议仅按健康度筛选；取首个命中候选的 `cand.model or pool.options.get("active_model")` 解析 `family`。
4. 若解析为 `"unknown"` 则跳过惩罚。

#### 4.3 503 可观测性
- 当 `strict_cross_family=True` 导致全池被过滤时，503 响应 JSON 返回 `"code": "cross_family_exhausted"` 与 `"avoided_families": [...]`。

---

### FR-5：多协议 `/_status` 实时预览与档位看板（`proxy.py`、`dashboard.py`）

- `_resolve_tier_preview_protocol(tier, pools)` 4 步唯一规则：
  1. 若 `tier.preferred_protocol` 非空 -> 返回 `tier.preferred_protocol`。
  2. 收集 `tier.candidates` 中所有启用非控制面池支持的协议；若包含 `"chat_completions"` -> 返回 `"chat_completions"`。
  3. 按 `priority` 降序取首个启用非控制面且 `pool.protocols` 非空的候选池的 `pool.protocols[0]`（保证有序 `list[str]`）。
  4. 兜底返回 `"chat_completions"`。
- `/_status` 的 `tier_recommendations[tier]` 新增返回：`simulated_protocol`、`task`、`avoid_same_family_as`、`selected_family`、`cross_family_status`。
- 看板「档位实时推荐」表展示角色标签、模拟协议与异族避让状态（全部使用安全 DOM 构造）。

---

### FR-6：配额窗口刷新时间展示（`models.py`、`probes/`、`dashboard.py`）

#### 6.1 统一后端数据契约（Python 侧归一化，前端零探针耦合）
- 所有探针必须在 Python 侧将各自的重置时间统一映射为 `WindowQuota.resets_at: str | None`（**带明确时区偏移的 RFC 3339 / ISO 8601 字符串**，如 `2026-12-02T22:30:00+00:00`），前端严禁感知任何探针私有字段名（`reset_at` / `resetAt` 等）。
- `WindowQuota` 新增可选字段 `reset_mode: str = "unknown"`（合法值：`"fixed"` | `"rolling_idle"` | `"unknown"`，写入 `to_dict()` / `from_dict()`）：
  - 当 `resets_at` 非空且解析为有效时间戳时，归一化为 `"fixed"`；
  - 仅当已知为滚动窗口且当前处于闲置未激活态（如 `opencode_go` 5h 滚动窗返回 `resets_at = None`）时，显式设为 `"rolling_idle"`；
  - 其余缺少 `resets_at` 的场景（如 `manual` 未填、`commandcode` 月窗口接口未返回）保持 `"unknown"`，严禁伪造为滚动窗口。
- 各探针映射矩阵：

| 探针 | `five_hour` | `weekly` | `monthly` | 空值与 `reset_mode` 规则 |
| :--- | :--- | :--- | :--- | :--- |
| `volcengine_ark` | `reset_at` -> `resets_at` | `reset_at` -> `resets_at` | `reset_at` -> `resets_at` | 有值设 `"fixed"`；无值设 `"unknown"` |
| `opencode_go` | `resets_at` -> `resets_at` | `resets_at` -> `resets_at` | `resets_at` -> `resets_at` | 5h 窗口无值时设 `"rolling_idle"`；周/月无值设 `"unknown"` |
| `commandcode` | `fiveHour.resetAt` -> ISO | `weekly.resetAt` -> ISO | 检查 `credits.monthlyResetAt` / `windowLimits.monthly.resetAt` | 有值设 `"fixed"`；月窗口无值设 `"unknown"`（不伪造，UI 按 `expires_at` 规则兜底） |
| `manual` | `five_hour_resets_at` | `weekly_resets_at` | 新增可选 `monthly_resets_at` | 有值设 `"fixed"`；无值设 `"unknown"`（月窗口无值时 UI 按 `expires_at` 规则兜底） |

#### 6.2 服务端时钟偏移补偿与日期安全解析
- **时钟偏移补偿**：`/_status` 已返回服务端 `now_utc`（UTC ISO 8601）。前端每次拉取 `/_status` 成功时解析 `serverMs`；若 `Number.isFinite(serverMs)` 则更新 `clockOffsetMs = serverMs - Date.now()`，否则**显式归零** `clockOffsetMs = 0`（严防 `NaN` 污染或沿用陈旧偏移），所有倒计时均基于 `nowMs = Date.now() + clockOffsetMs`。
- **严格 ISO 8601 与公历合法性校验 `parseIsoSafe(raw)`**：
  - 拒绝非字符串、超长（> 64 字符）或含控制字符输入；
  - 统一先提取前缀 `YYYY-MM-DD`，用 `new Date(Date.UTC(y, m - 1, d))` 反查 `getUTCFullYear() === y && getUTCMonth() === m - 1 && getUTCDate() === d` 验证真实公历日期（彻底拦截 `"2026-02-30"` 与 V8 下 `"2026-02-30T00:00:00Z"` 静默滚转为 `2026-03-02`）；
  - 若匹配纯日期 `/^\d{4}-\d{2}-\d{2}$/`，按本地日历日期构造 `new Date(y, m - 1, d, 23, 59, 59)`（彻底避免负时区 UTC-8 回退一天 Bug）；
  - 若匹配带时区的 ISO 8601 时间戳（含 `T` 及 `Z` 或 `±HH:MM`），使用 `new Date(raw)` 解析并校验 `Number.isFinite(dt.getTime())`；其余格式返回 `null`。

#### 6.3 分级格式化规范 `formatWindowReset(w, snap, wname, nowMs)`
1. **存在有效 `w.resets_at`**：
   - `diffSec = Math.floor((dt.getTime() - nowMs) / 1000)`；
   - 是否跨年：`sameYear = dt.getFullYear() === new Date(nowMs).getFullYear()`；日期片段为 `sameYear ? "${MM}-${DD}" : "${YYYY}-${MM}-${DD}"`；时间片段为 `${HH}:${MM}`。
   - **分级显示（省略低位零值）**：
     - `diffSec <= -300`：显示 `待刷新`（与 `w.stale` 解耦；若 `w.stale` 为真则在 `title` 附注“数据已过期”）。
     - `-300 < diffSec <= 0`：显示 `即将刷新`。
     - `0 < diffSec < 60`：显示 `<1m后 · ${HH}:${MM}`（不显示秒数，避免 8s 轮询抖动）。
     - `60 <= diffSec < 3600`：`mins = Math.floor(diffSec / 60)`，显示 `${mins}m后 · ${HH}:${MM}`。
     - `3600 <= diffSec < 86400`：`hrs = Math.floor(diffSec / 3600)`，`mins = Math.floor((diffSec % 3600) / 60)`，显示 `mins > 0 ? "${hrs}h${mins}m后 · ${HH}:${MM}" : "${hrs}h后 · ${HH}:${MM}"`。
     - `diffSec >= 86400`：`days = Math.floor(diffSec / 86400)`，`hrs = Math.floor((diffSec % 86400) / 3600)`，显示 `hrs > 0 ? "${dateStr} ${HH}:${MM} (${days}d${hrs}h)" : "${dateStr} ${HH}:${MM} (${days}d)"`。
2. **`w.resets_at` 为空或非法时的语义降级**：
   - 若 `wname === 'monthly'` 且 `snap.expires_at` 经 `parseIsoSafe` 有效：
     - `expDt.getTime() <= nowMs` -> 显示 `周期已到期 ${dateStr}`（告警样式 `var(--amber)`）；
     - `expDt.getTime() > nowMs` -> 显示 `周期至 ${dateStr}`。
   - 否则若 `w.reset_mode === 'rolling_idle'` -> 显示 `闲置滚动`。
   - 否则 -> 显示 `未提供刷新时间`（弱化样式 `var(--dim)`）。
3. **悬停 `title` 与 DOM 渲染规范（ECMA-402 安全）**：
   - `title` 使用纯显式分量选项（严禁与 `dateStyle`/`timeStyle` 混用）：
     `new Intl.DateTimeFormat(undefined, { year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', timeZoneName: 'short' }).format(dt)`，并包裹 `try/catch` 降级为 `dt.toLocaleString()`，后附脱敏限长 40 字符的原始 ISO 字符串。
   - 严格使用 `document.createElement` + `textContent`，零 `innerHTML`。
   - 轮询优化：监听 `document.visibilitychange`，页面切后台时暂停 8s 定时器、切回前台立即刷新；对窗口刷新时间节点按 `pool_id + wname` 复用并原地更新 `textContent` / `title`。

---

## 3. 多 Profile 接入映射示例（协议保持约束）

### 3.1 协议保持原则与异族审查拓扑
`quota-router` 是**协议保持型代理**（请求发到 `/v1/chat/completions` 只路由到支持 `chat_completions` 的池，发到 `/v1/messages` 只路由到支持 `messages` 的池，不做跨协议转译）。`TierConfig.preferred_protocol` 仅用于 `/_status` 模拟预览与 `active_family(peer)` 静态回退。

| 部署模式 | `engineer` 配置 | `auditor` 配置 | 异族保障与故障降级路径 |
| :--- | :--- | :--- | :--- |
| **模式 A：跨协议天然异族** | `auto:engineer`（`chat_completions`，候选 OpenAI 协议池，主力 `deepseek`/`glm`） | `auto:auditor`（`messages`，`preferred_protocol = "messages"`，候选 Anthropic 协议池，主力 `claude`，`avoid_same_family_as = ["engineer"]`） | 正常态天然异族（DeepSeek/GLM vs Claude）；Anthropic 池耗尽时返回 503，可切换至模式 B 档位或通过 MCP 决策 |
| **模式 B：同协议双池自动故障转移** | `auto:engineer`（`chat_completions`，多池候选） | `auto:auditor_openai`（`chat_completions`，`preferred_protocol = "chat_completions"`，双族候选，`avoid_same_family_as = ["engineer"]`，`strict_cross_family = false`） | 单一 `chat_completions` 协议内闭环：`engineer` 使用某家族时自动优选异族模型；异族池不可用且 `strict_cross_family = false` 时可软降级 |

其余常见角色映射：`analyst` -> `auto:analyst`、`scribe` -> `auto:scribe`、`life` -> `auto:life`（均为 `chat_completions`）。

---

## 4. 非功能需求与安全红线

1. **安全红线**：前端零 `innerHTML`；所有写接口严格精确端口 `Origin`/`Host` + `X-QRouter-CSRF: 1`；永不在前端/日志/`/_status` 暴露任何 API Key 明文。
2. **数值与并发安全**：所有对外 JSON 与配置写盘严格 RFC 8259 有限性（`allow_nan=False`，拒绝 `bool`/NaN/Inf）；`PacingRouter._tier_family_lock` 严禁跨网络或 SQLite I/O 持有。
3. **资源同步**：UI 改动集中在 `dashboard.py`（Hermes Desktop 通过 iframe 加载 `/_dashboard`），若后续改动 `desktop/plugin.js` 须同步更新 `src/quota_router/data/bundled/desktop/plugin.js` 保持字节一致。

---

## 5. 分阶段实施计划与测试验收门禁

### 实施阶段
- **Phase 1（数据模型与配置层）**：更新 `models.py`（`ModelProfile` + `WindowQuota.reset_mode`）、`catalog.py`、`catalog.json`、`config.py`、`config_writer.py`。
- **Phase 2（路由评分与并发状态机）**：在 `pacing.py` 实现跨池无偏置 `S_role` 融合、CAS 令牌 `in_flight`/`confirmed` 状态机与 1-hop 异族避让；在 `proxy.py` 接入 `try...finally` 幂等回滚、`cross_family_exhausted` 503 响应及 `_resolve_tier_preview_protocol`。
- **Phase 3（探针归一化与看板 UI）**：统一各探针 `resets_at` 与 `reset_mode`（含 `manual` 可选 `monthly_resets_at`、`commandcode` 月重置探测）；在 `dashboard.py` 实现服务端时钟补偿、`parseIsoSafe`、`formatWindowReset`、DOM 原地更新与 `visibilitychange` 节流，以及档位角色/异族状态列。
- **Phase 4（验收门禁与本地配置接入）**：跑通 `Gate R1`–`Gate R9` 及全部既有 48 项测试。

### 验收测试门禁（`Gate R1` – `Gate R9`）
- **Gate R1（4D 档案与显式字段保护）**：验证 `writing` 4 层合并优先级、`heuristic` 不写入 `explicit_fields`、非法 `user_catalog` 单条跳过。
- **Gate R2（家族推断边界）**：验证 `qwen2.5`、`llama3.1`、`glm4`、`gemma2` -> `gemini`、`gpt4o`、`deepseek-r1-distill-qwen-32b`、`o1-mini`、非头部 `seed`、空串/纯分隔符与 provider 前缀。
- **Gate R3（配置校验与 TOML 往返）**：验证 `bool`/NaN/Inf 拒绝、裸字符串 `avoid_same_family_as` 拒绝、自引用/环路拒绝、`preferred_protocol` 不可达拒绝、`None` 键省略、协议有序列表写出与 TOML 往返一致。
- **Gate R4（跨池无偏置与 IIA）**：验证 `B=1.0` 配额池与按量池惩罚差值 `== 0.0`、`B=0.25` 严格单调无提前饱和、增删无关候选池不改变排序（IIA）。
- **Gate R5（CAS 并发回滚竞态与幂等清理）**：模拟 R1/R2 并发执行、R2 先 2xx 确认而 R1 后失败回滚（含二次重复调用 `rollback_tier_family`），断言 `_tier_confirmed_family` 保留 R2 家族且 `in_flight` 清空、不抛异常。
- **Gate R6（协议保持下的 1-hop 异族审查与 503）**：验证模式 A（`chat_completions` vs `messages` 不串协议）与模式 B（同协议 `deepseek` vs `glm` 自动切族及软降级），以及 `strict_cross_family=True` 返回 `cross_family_exhausted`。
- **Gate R7（多协议 `/_status` 预览）**：验证仅支持 `messages` 或 `{"messages", "responses"}` 的档位在 `/_status` 中正确选用对应协议而非误报 503。
- **Gate R8（存量零回归）**：`role_score_weight = 0.0` 下全部既有 48 项测试零失败、存量 4 任务评分零漂移。
- **Gate R9（窗口刷新时间全边界与安全）**：验证探针 `reset_mode` 映射（`fixed` / `rolling_idle` / `unknown`）、`manual` `monthly_resets_at`，以及在 JS 运行时实跑 `formatWindowReset()` / `parseIsoSafe()` 全边界（`diffSec = -600/-300/-10/0/1/59/60/3599/3600/3660/86400/90000`、跨年、UTC-8 纯日期、已过期 `expires_at`、非法日期 `"2026-02-30"` 与 `"2026-02-30T00:00:00Z"` 拒绝、`"12345"` 拒绝、`now_utc: null` 时 `clockOffsetMs` 归零、合法 `Intl.DateTimeFormat` 零异常且含本地时区、`visibilitychange` 节流、零 `innerHTML` 静态扫描）。
