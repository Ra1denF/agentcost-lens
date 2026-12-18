# DSH 真实 usage 模式（CNY）

2026-12-18 实机接入。目标：让 AgentCost Lens 悬浮窗显示**当前 DSH 会话实际产生的 Token 与费用**，不再读取合成 demo 账本；同时不把 prompt / response / 工具内容复制进 Lens 数据库。

## 数据来源

- 本机 DSH 会话日志：`C:\Users\77831\.dsh\sessions\<workspace>\<session-id>\session.v4.jsonl.zstd`。
- 逐次调用的真实 usage：每个 `assistant/message` 事件里的 `data.usage`：
  `inputTokens`、`outputTokens`、`cacheReadTokens`、`cacheWriteTokens`、`reasoningTokens`。
- 当前模型 / 供应商：`request/header` / `request/context` 的路由（并在事件中提供 `message.source` 交叉校验）。
- 参照总账：本机第三方用量插件 `@linxin666/dsh-usage` 的 `dsh-usage/usage-ledger.json` 与其 `src/core/pricing.ts` 费率表。

DSH 日志使用多个连续 zstd frame。`scripts/dsh_usage_bridge.mjs` 在 Node 中逐 frame 解压并只导出下表中的元数据，然后立即丢弃正文：

| 字段 | 说明 |
|---|---|
| `request_id` | `dsh:<session-id>:<event-seq>`（幂等） |
| `session_id` / `task_id` | 当前 DSH 会话 id |
| `timestamp` | 该次 assistant 消息事件时间（UTC ISO） |
| `provider` / `model` | 例如 `deepseek-official` / `deepseek-flash` |
| `usage.*` | 上述真实 Token 分桶，不估算、不回填 |

**不导出、不写入**：prompt、assistant 文本、reasoning 文本、工具参数、工具返回、工具 Schema、附件或凭据。

## 费用口径

按本机 DSH usage 插件的 DeepSeek 规则计算（2026-12-18 观察）：

- DeepSeek Flash（CNY / 百万 Token，空闲时段）：cache hit `0.02`、cache miss input `1.0`、output `4.0`。
- 北京时间工作日 `09:00–12:00` 与 `14:00–18:00` 为高峰，以上单价 × 2；周末及 2026 年法定节假日按空闲价（`dsh_usage.py` 内置 2026 节假日表的 31 个日期）。
- `deepseek-v4-pro` 在 2026-09-14 12:00（北京时间）之前使用旧 Pro 费率，之后按 DSH 插件规则折算为 Flash 费率。
- 每条记录按事件时间单独计算并四舍五入到 1e-6 CNY；`input + cache_write` 走 input miss，`reasoning` 未在此模式单列，不重复计费。
- 非 `deepseek-official` 路由不强行套价，`estimated_cost=None`（未定价）。

费率来自本机已安装的第三方 DSH usage 插件（`src/core/pricing.ts`），**不是 DeepSeek 官方发票或合同价**。如供应商调价，需要更新 [agentcost_lens/dsh_usage.py](../src/agentcost_lens/dsh_usage.py) 的费率与 [prices/deepseek-cn.toml](../prices/deepseek-cn.toml)。

## 实测核验（2026-12-18）

1. **逐日对照**：完整导入后，2026-12-16 重算 **¥2.742681**、2026-12-17 **¥4.091292**，与 DSH usage ledger 的当日 cost 完全一致；2026-12-18 11:09 当前会话重算 **388 次 / ¥13.646308**，与同一时刻 ledger 的 `calls=388, cost=13.646308` **完全一致（到 6 位小数）**。
2. **12-15 说明**：ledger 的 12-15 只有插件首次启用后的 ¥0.373843；本地会话日志包含更早的完整历史，因此全量导入得到 ¥4.049864。当前会话/启用后的对照不受影响。
3. 悬浮窗截图（11:10:46）：当前会话 **403 次 / ¥13.900845 CNY**，与当时的 ledger 快照一致；随后本任务继续调用模型，ledger 变为 **405 次 / ¥13.929663 CNY**，sync watcher 下一周期会继续更新。**费用会随本任务继续运行而增长**，不再固定为演示值或 12 元。
4. 悬浮窗筛选 `--session $env:DSH_SESSION_ID`；未筛选时数据库还有本工作区的 14 个 DSH 会话（1,877 条）历史。
5. 验收末尾（11:12 左右）：Lens 当前会话 **418 次 / ¥14.188424**，DSH ledger 同为 **418 次 / ¥14.188424**，零差额；证明同步进程在任务执行期间保持更新。

截图：[docs/dsh-real-hud.png](dsh-real-hud.png)

## 使用

```powershell
cd C:\Users\77831\Desktop\lea\clauwork\agentcost-lens
$env:PYTHONPATH = "src"

# 1) 新建真实账本并一次性导入全部 DSH 会话（可省略，只做一次）
py -3.11 scripts\import_dsh_usage.py --db .agentcost-out\real\dsh.sqlite3

# 2) 常驻同步当前会话；每 5 秒检查新增 assistant usage
py -3.11 scripts\import_dsh_usage.py --db .agentcost-out\real\dsh.sqlite3 --session $env:DSH_SESSION_ID --watch 5

# 3) 另一个终端启动真实 CNY 悬浮窗，只看当前会话
py -3.11 -m agentcost_lens floating --db .agentcost-out\real\dsh.sqlite3 --prices prices\deepseek-cn.toml --session $env:DSH_SESSION_ID
```

本机当前已经运行第 2、3 步的后台作业。要求本机 Node 22.15+/24（对 `zlib.zstdDecompressSync` 的支持）；本机使用 Node v24.16.0。Python 端仍是零第三方依赖。

## 边界与注意事项

- **这是 usage-only 真实模式，不是完整请求代理采集。** 它可以准确显示已发生调用的 Token、缓存和费用，但不含工具 Schema、上下文构成、工具调用/重试等信息。因此：
  - 悬浮窗显示 `未采集工具 Schema · 当前仅统计真实 usage`，Schema 卡显示 `—`，不再显示误导性的“未发现浪费”或节省上限；
  - 报告会给出 `context_not_collected` 提示，不生成未用 Schema 浪费结论；
  - 缓存占比 / 命中率、费用、请求数、模型分布仍来自实测 usage，可靠。
- 真实费用约每 5 秒同步一次，HUD 每 10 秒刷新，因此显示最多可能有 ~15 秒延迟；可点刷新。
- **总开关**：本数据库的 `capture_enabled` 仍生效。关闭后 importer 不再插入新记录；但 DSH 平台消耗不会停止，也不会补记暂停期间的 usage。恢复后继续同步。
- usage 来自 DSH 日志中已经完成的调用；进行中的调用在 assistant message 落盘后才计入。没有成功 assistant message 的失败调用不在 `assistant/message.usage` 里。
- 被模型摘要、压缩或其他 adapter 产生的调用只有在其产生 `assistant/message` usage 时才会统计；非 DeepSeek 路由会被列为未定价。
- 该模式不会改变 DSH 的请求路径、不会增加模型 API Token；只增加一个本地后台 Node/Python 同步进程及 HUD。
