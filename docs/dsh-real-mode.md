# DSH 真实 usage 模式（CNY，含工具 Schema 浪费）

2026-12-18 实机接入并完成 Schema 归因。目标：让 AgentCost Lens 悬浮窗显示**当前 DSH 会话实际产生的 Token、费用和工具 Schema 浪费**，不再读取合成 demo 账本；同时不把 prompt / response / 工具正文写入 Lens 数据库。

## 数据来源

- 本机 DSH 会话日志：`%USERPROFILE%\.dsh\sessions\<workspace>\<session-id>\session.v4.jsonl.zstd`。
- 逐次调用的真实 usage：每个 `assistant/message` 事件里的 `data.usage`：
  `inputTokens`、`outputTokens`、`cacheReadTokens`、`cacheWriteTokens`、`reasoningTokens`。
- 当前模型 / 供应商：`request/header` / `request/context` 的路由（并在事件中提供 `message.source` 交叉核对）。
- 注入工具 Schema：该请求生效的 `request/header.data.header.tools`（当前会话为 88 个工具）。
- 当轮实际调用工具：同一 `assistant/message` 内容中的 `tool-call` 块（`name` / `id`）。
- 参照总账：本机第三方用量插件 `@linxin666/dsh-usage` 的 `dsh-usage/usage-ledger.json` 与其 `src/core/pricing.ts` 费率表。

DSH 日志使用多个连续 zstd frame。`scripts/dsh_usage_bridge.mjs` 在 Node 中逐 frame 解压，发给 Python 的只有：

| 字段 | 说明 |
|---|---|
| `request_id` | `dsh:<session-id>:<event-seq>`（幂等） |
| `session_id` / `task_id` | 当前 DSH 会话 id |
| `timestamp` / `time_ms` | 该次 assistant 消息事件时间（UTC ISO / epoch ms） |
| `provider` / `model` | 例如 `deepseek-official` / `deepseek-flash` |
| `usage.*` | 上述真实 Token 分桶，不估算、不回填 |
| `tool_set_id` | 该请求注入的工具定义集合（按内容哈希，会话间去重） |
| `called_tools` | 当轮 assistant 工具调用块里的 `id` / `name` |
| `tool_sets` | 唯一工具定义列表，仅在导入进程内存中用于分词计数 |

**写入 Lens 数据库的内容**：Token 桶、模型、时间、每工具名称 + schema token 数（不存工具描述 / parameters）、当轮工具名、未用 Schema token、按记录计算的输入单价。**不写入**：prompt、assistant 文本、reasoning 文本、工具参数、工具返回、工具 Schema 原文、附件或凭据。`tool_sets` 定义只在 Node → Python 的本地管道中传递用于计数，不落盘、不入库。

## 工具 Schema 与上下文浪费口径

- 每个请求注入 Schema Token = 该 `tool_set` 所有工具定义经 `compact_json`（排序键、UTF-8、紧凑分隔符）后用本地 `heuristic-v2` 计数的总和。**这是 tokenizer 估算**，不是提供商实测，但与真实 BPE 对照的误差见下。
- 当轮被调用的工具名集合来自该 assistant 消息的 `tool-call` 块；**未用 Schema Token** = 注入总量 − 当轮被调用工具的 schema token。
- `上下文浪费率 = 未用 Schema Token / 该请求真实总输入 Token（input + cache_read + cache_write）`。这里只统计工具 Schema 这一项浪费；系统提示、历史消息、memory、retrieved 的构成未从 DSH 日志重建，报告里 `context_coverage` 仅反映工具 Schema 部分（当前约 5%），剩余未分解部分**不要当作已测量的其他开销**。
- `tool_calls` 只有当轮 `tool-call` 的名称 / id / `requested` 状态；没有把 DSH 工具结果成功或失败、重试、循环、延迟导入，因此失败 / 重试指标不能作为真实结论。
- 可节省上限（原项目口径）：`未用 Schema Token × 该次请求基础输入单价（高峰 / 空闲按请求时刻取）`。**未考虑缓存折扣**。DSH 会话缓存命中率约 99%，因此这个“不计缓存的理论上限”会远高于真实可节省空间，甚至高于总费用；此时 HUD / 规则发现会把它标成 **“未计缓存理论上限”**，不再称为可节省金额。报告仍保留“按输入单价上限估算”的说明。
- **按当前缓存结构的参考估算**：把每次调用的实际输入侧费用（cache-read 费用 + 未缓存 input / cache-write 费用）除以真实总输入 Token，得到该次调用的混合输入单价，再乘以未用 Schema Token。每条 DSH 记录保存 `cache_adjusted_input_rate_per_million` 元数据，报告 totals / tools / 请求明细输出 `unused_schema_cost_cache_adjusted`。HUD 现在同时展示 **参考可省** 与 **未计缓存上限**（例：`未用 Schema 参考可省 ¥0.591323 · 未计缓存上限 ¥22.051290`）；Dashboard 规则发现和工具表也有同一参考值。缓存被移除后 Prompt Cache 是否失效、后续前缀是否变化无法由 usage 反推，**这不是账单承诺**。

## 费用口径

按本机 DSH usage 插件的 DeepSeek 规则计算（2026-12-18 观察）：

- DeepSeek Flash（CNY / 百万 Token，空闲时段）：cache hit `0.02`、cache miss input `1.0`、output `4.0`。
- 北京时间工作日 `09:00–12:00` 与 `14:00–18:00` 为高峰，以上单价 × 2；周末及 2026 年法定节假日按空闲价（`dsh_usage.py` 内置 2026 节假日表的 31 个日期）。
- `deepseek-v4-pro` 在 2026-09-14 12:00（北京时间）之前使用旧 Pro 费率，之后按 DSH 插件规则折算为 Flash 费率。
- 每条记录按事件时间单独计算并四舍五入到 1e-6 CNY；`input + cache_write` 走 input miss，`reasoning` 未在此模式单列，不重复计费；每条记录还保存该次输入单价（`input_rate_per_million`），用于真实峰谷下的未用 Schema 上限计算。
- 非 `deepseek-official` 路由不强行套价，`estimated_cost=None`（未定价）。

费率来自本机已安装的第三方 DSH usage 插件（`src/core/pricing.ts`），**不是 DeepSeek 官方发票或合同价**。如供应商调价，需要更新 [agentcost_lens/dsh_usage.py](../src/agentcost_lens/dsh_usage.py) 的费率与 [prices/deepseek-cn.toml](../prices/deepseek-cn.toml)。

## 实测核验（2026-12-18）

### Usage / 费用

1. **逐日对照**：2026-12-16 重算 **¥2.742681**、2026-12-17 **¥4.091292**，与 DSH usage ledger 当日 cost 完全一致；2026-12-18 11:09 当前会话重算 **388 次 / ¥13.646308**，与同一时刻 ledger 的 `calls=388, cost=13.646308` **完全一致（到 6 位小数）**。
2. 带入缓存结构参考重新导入后，11:34 验收时当前会话 **505 次 / ¥16.349766**，DSH ledger 同为 **505 次 / ¥16.349766**（此时任务仍在继续，新调用会在后续周期继续增加）。截图抓取于 11:33:49，为 502 次 / ¥16.290468、参考可省 ¥0.588543、未计缓存上限 ¥21.915510。
3. 12-15 说明：ledger 的 12-15 只有插件首次启用后的 ¥0.373843；本地会话日志包含更早完整历史，因此全量导入得到 ¥4.049864。当前会话/启用后的对照不受影响。
4. 悬浮窗筛选 `--session $env:DSH_SESSION_ID`；未筛选时数据库还有本工作区的 14 个 DSH 会话（1,900+ 条）历史。

### 工具 Schema Token 准确率

将当前 DSH 会话实际注入的 **88 个工具定义**（`request/header.data.header.tools`）与 [准确率核验报告](accuracy-report.md) 中同一个本地 32K 字节级 BPE 参考逐项比较：

| 指标 | heuristic-v2 |
|---|---:|
| 工具数 | 88 |
| 参考 BPE Token 合计 | 23,031 |
| heuristic-v2 估算合计 | 23,224 |
| 加权偏差 | **+0.84%** |
| WAPE | 3.59% |
| MAPE | 3.51% |
| 中位 APE | 3.29% |
| 单工具 APE 范围 | 0%–13.89% |

这个结果优于 demo Schema 的 +4.6% 偏差；仍只代表与本地 DeepSeek-Coder 系 32K BPE 的对照，**不是 OpenAI cl100k/o200k 的验证**。工具 Schema 的去重和 token 数均在 Python 导入进程完成；对实际 provider usage 的计费不受 tokenizer 误差影响。

### Schema / 上下文浪费（同一 505 次请求快照）

| 指标 | 数值 |
|---|---:|
| 真实总输入 Token（含缓存） | 222,604,116 |
| 注入工具 Schema Token（heuristic-v2 估算） | 11,728,120（约 5.27% 输入） |
| 当轮实际调用工具的 Schema Token | 约 248,019 |
| 未用工具 Schema Token | 11,480,101（占注入 97.89%） |
| 上下文浪费率（未用 / 真实总输入） | 5.16% |
| 未计缓存理论上限 | ¥22.051290 |
| 同一快照实际总费用（DSH 对齐） | ¥16.349766 |
| 按当前缓存结构参考（非承诺值） | ¥0.591323 |

**结论**：Schema 浪费的主要来源是每轮重复注入的 88 个工具定义；由于该 DSH 会话缓存命中率约 99%，未计缓存的理论上限明显高于总费用。HUD 现在以“参考可省”呈现缓存结构折算值，并明确区分“未计缓存上限”；两者都不是实际账单折扣后的承诺值。真实可节省额取决于缓存是否被破坏与后续调用方式，不能从 usage 单独确定。

截图：[docs/dsh-real-hud.png](dsh-real-hud.png)

## 使用

```powershell
cd agentcost-lens
$env:PYTHONPATH = "src"

# 1) 新建真实账本并一次性导入全部 DSH 会话（可省略，只做一次）
py -3.11 scripts\import_dsh_usage.py --db .agentcost-out\real\dsh.sqlite3

# 2) 常驻同步当前会话；每 5 秒检查新增 assistant usage 与 Schema 归因
py -3.11 scripts\import_dsh_usage.py --db .agentcost-out\real\dsh.sqlite3 --session $env:DSH_SESSION_ID --watch 5

# 3) 另一个终端启动真实 CNY 悬浮窗，只看当前会话
py -3.11 -m agentcost_lens floating --db .agentcost-out\real\dsh.sqlite3 --prices prices\deepseek-cn.toml --session $env:DSH_SESSION_ID
```

本机当前已经运行第 2、3 步的后台作业。要求本机 Node 22.15+/24（对 `zlib.zstdDecompressSync` 的支持）；本机使用 Node v24.16.0。Python 端仍是零第三方依赖。要重新导入已有账本，需要先停止写入并删除旧库（本命令不会更新已存在的同 `request_id` 记录，以保证幂等）。

**重启电脑 / DSH 后**：后台进程不会自动恢复。双击桌面“打开 AgentCost Lens 窗口”快捷方式即可——它会通过 [scripts/open_hud.pyw](../scripts/open_hud.pyw) 重新启动 HUD，并自动在后台启动当前会话的 5 秒同步 watcher（Windows 命名互斥量防止重复启动）。如果 `.agentcost-out/real/dsh.sqlite3` 丢失，快捷方式会先从本地 DSH 会话日志恢复导入再打开；旧账本不会因重启丢失。同步日志在 `.agentcost-out/real/sync.log`。

**选择工作区对话窗口**：悬浮窗费用行右侧有“切换会话”按钮，弹出当前数据库的 DSH 会话列表（按最近活动倒序，优先显示工作区会话标题，并显示请求数与该会话累计费用，当前项带 ●），另有“全部会话”。标题来自 DSH 会话日志的 `session/title` 事件（最后一个标题为准，通过 bridge 的 `session_titles` 输出并幂等写入本地 `session_titles` 表）；标题可能由首个提示截断或由 DSH 生成，不保存完整提示。标题缺失时回退到短会话 ID。选中后立即切换统计范围并刷新，HUD 顶部范围文字和“总数据总览”大表也优先显示标题；选择写入 `.agentcost-out/real/hud-launch.json` 的 `session_id`，下次从快捷方式打开仍保持。`sync_session_id` 独立记录实时同步目标，因此查看历史会话不会停止当前会话的 usage 同步（两者分开持久化；由 watcher 自动写入/保留）。

**最小化到屏幕边角**：标题栏 `–` 按钮会按当前窗口位置把 HUD 吸附到最近的屏幕工作区边角（避让任务栏），隐藏大窗，只保留费用胶囊；鼠标移入胶囊后自动展开为一条小横条（费用、缓存命中、未用 Schema、请求数、“展开 ▸”），鼠标移出收回，点击胶囊/小条恢复完整窗口。最小化期间刷新和同步继续；小条上的估算同样不是账单。

**总览开关**：HUD 费用行右侧新增“总览”开关。打开后直接在 HUD 内显示“总数据总览”窗口：四张汇总卡片（估算费用、缓存命中率、工具 Schema 占比、上下文浪费率）加全部会话大表，数据来自该数据库全部记录、不受 HUD 当前会话筛选影响。窗口内“浏览器打开完整 Dashboard”按钮按需启动仅绑定 `127.0.0.1` 随机空闲端口的只读 Dashboard 服务并尝试用浏览器打开完整 Dashboard（即 `docs/dashboard.png` 的页面），地址会同时复制到剪贴板；若浏览器没有弹出，可手动粘贴地址。关闭总览窗口时会停止该服务；Dashboard 每次 API 请求都重新读库。

## 预算提醒、子代理汇总与优化对照

### 每日 / 月度预算提醒

- 预算设置按数据库持久化，币种沿用 HUD/价格表币种。覆盖**该数据库全部记录**（不受“切换会话”筛选影响），按本机本地日期 / 月份汇总。
- 在悬浮窗点击费用下方的 **预算行**（未设置时显示“预算未设置 · 今日… · 本月… · 点此设置”）可打开设置框，填写每日 / 月度预算或清除；也可用 CLI：

```powershell
agentcost budget --db .agentcost-out\real\dsh.sqlite3 --prices prices\deepseek-cn.toml --daily 30 --monthly 300
agentcost budget --db .agentcost-out\real\dsh.sqlite3 --prices prices\deepseek-cn.toml   # 查看当前预算和已用
agentcost budget --db .agentcost-out\real\dsh.sqlite3 --clear                             # 清除预算
```

- 使用率达到 80% 进入 `warning`（HUD 预算行 / 规则发现变琥珀色），超过 100% 进入 `over`（红色，并显示超支金额）；最小化胶囊的状态点也会变为琥珀 / 红色，展开小条约摘要加“预算提醒 / 预算超支”。**只是本地提醒，不会限制或中断供应商调用。**

### 子代理费用汇总

- DSH 子会话头里的 `parentSession` / `origin: "subagent"` / `delegationDepth` 通过 bridge 写入 Lens 记录元数据（仅 ID / 分类，不含内容）。
- 选择某个父会话统计时，会自动递归包含它的所有子代理会话（以及孙代理）；报告的 `session_scope` 给出 `included_session_ids`、`subagent_session_count`、`subagent_requests`、`lead_estimated_cost`、`subagent_estimated_cost`。HUD 费用标签会显示“含 N 子代理”，费用 = lead + 子代理合计。
- 注意：本地当前历史里没有实际子代理会话（全部 `delegationDepth=0`），所以现有数字不含子代理；该行为已用合成父→子→孙会话测试覆盖，未来 DSH 产生子会话后自动生效。

### 工具优化排行榜与优化前后对比

- 悬浮窗费用行新增 **“工具榜”** 按钮：以对齐的表格（排名 / 工具 / 注入次数 / 调用次数 / 未用 Token / 未用 / 注入 / 参考可省 / 未计缓存上限）列出当前筛选下未用 Schema Token 最多的 15 个工具，窗口底部写明计算口径。表内“参考可省”和“未计缓存上限”均为估算，不是账单或节省承诺。
- 表格截图：[工具优化排行榜](hud-tool-leaderboard.png)。
- CLI 增加会话对比（自动包含各自子代理）：

```powershell
agentcost compare --db .agentcost-out\real\dsh.sqlite3 --prices prices\deepseek-cn.toml `
  --before <优化前会话ID> `
  --after <当前会话ID>
```

  输出请求数、总费用、每次请求费用、总输入 / 输出、平均输入、缓存命中率、每请求 Schema 注入 / 未用、上下文浪费率、缓存结构参考可省、未定价请求的变化；可用 `--json` 获取完整结果。对比是描述性差异，不自动证明因果（请求量、任务难度、模型可能不同）。

**工具榜两列金额的标准（均为 CNY / 百万 Token 费率）**

- **参考可省** = Σ（该工具当次未用 Schema Token × 该次调用的输入侧混合单价 ÷ 1,000,000）。输入侧混合单价 = 该次调用实际输入侧费用 ÷ 该次总输入 Token，其中输入侧费用 = 未缓存 input × 未缓存 input 单价 + cache_read × cache 命中单价（cache_write 同未缓存 input 价）。它假设未用 Schema 的缓存 / 未缓存构成与该次整体输入相同。
- **未计缓存上限**（不是“预计缓存上限”）= Σ（该工具当次未用 Schema Token × 该次请求当时的未缓存基础输入单价 ÷ 1,000,000）。高峰时段（北京时间工作日 09–12、14–18，2026 节假日规则）使用峰价。它假设这些 Token 全部按未缓存输入计费，**故意不扣缓存折扣**；缓存命中率高时它会明显高于实际总费用，因此只作为理论上限。
- 两个口径共用同一套 `heuristic-v2` Schema Token 估算（截至 2026-12-18，88 个真实 DSH 工具相对本地 32K BPE 加权偏差 +0.84%）。若调用时间、实际缓存结构或工具集改变，两侧金额都会变化；移除 Schema 后 Prompt Cache 是否失效无法从 usage 反推。

## 边界与注意事项

- **真实 usage + 本地估算 Schema 的混合模式**：费用、Token、缓存来自真实 usage；工具 Schema 归属来自 DSH 日志，其 token 数是 heuristic-v2 估算（88 工具对照误差 +0.84%）。未采集系统提示、历史消息等上下文构成；`context_coverage` 仅约 5%，其余不要当作已测量内容。
- 工具调用仅记录 `requested`，未导入工具结果的成功/失败、重试/循环、延迟；这些指标为零不代表真实为零。
- 真实费用约每 5 秒同步一次，HUD 每 10 秒刷新，因此显示最多约 15 秒延迟；可点刷新。
- **总开关**：本数据库的 `capture_enabled` 仍生效。关闭后 importer 不再插入新记录；但 DSH 平台消耗不会停止，也不会补记暂停期间的 usage。
- 显示精度：HUD、Dashboard、CLI 的人类可读费用把 CNY 金额显示为两位小数；数据库、报告 JSON、CSV 仍保存完整精度。验证脚本里的六位小数对照针对原始数据，不受显示格式影响。
- usage 来自 DSH 日志中已经完成的调用；进行中的调用在 assistant message 落盘后才计入。没有成功 assistant message 的失败调用不在 `assistant/message.usage` 里。
- 非 DeepSeek 路由会被列为未定价；`deepseek-v4-pro` 的历史档期与折价按 DSH 插件规则处理。
- 该模式不改变 DSH 的请求路径、不增加模型 API Token；只增加本地后台 Node/Python 同步进程及 HUD。
- 若 DSH 调整 `request/header` 或 `tool-call` 事件结构，`scripts/dsh_usage_bridge.mjs` 需要同步更新；`tests/test_dsh_usage.py` 覆盖价格、日费率与工具归因的纯逻辑部分。
