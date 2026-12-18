# AgentCost Lens — 使用与口径详细说明

> 本文是从 v0.12.0 的项目首页 README 迁出的详细说明，命令示例默认在仓库根目录执行。内容包含历史验收过程、合成样例与本机结果；部分功能仅在合成/模拟数据上测过，不应当作官方账单、独立安全审计，或视为已在其他 Agent、供应商和操作系统上得到验证。返回 [项目首页](../README.md)。


**本地优先、轻量的 Agent Token 成本与上下文浪费透视工具。**

> v0.12.0 · Python 3.11+ · SQLite · 本地优先（历史说明文案）

AgentCost Lens 回答三个具体问题：

1. Token 和估算费用花在了哪些 **会话 / 任务 / 模型 / 工具** 上？
2. 请求中注入了多少 **工具 Schema**，其中有多少注入后从未被调用？
3. 重试、循环、缓存和本地推理各占多少，**插件自身**又增加了多少开销？

所有 Token、费用、占比和节省项都由确定性代码计算（供应商 usage、本地 tokenizer、运行时 hook 与纯规则聚合）。**统计不依赖生成模型自报，也不会让模型在回答里附带 Token 数字。** 可选本地小模型只生成不与统计混用的建议摘要，默认关闭。除 CLI 与本地 Web Dashboard 外，还提供一个**原生桌面置顶悬浮窗**，默认每 **10 秒**自动刷新；悬浮窗标题栏和 CLI 都带有**实时采集总开关**，可随时暂停 / 恢复记录新请求。

![AgentCost Lens 本地 Dashboard](dashboard.png)

更多画面见 [规则发现与上下文构成](dashboard-findings.png)。截图使用内置合成示例数据。

---

## 当前交付与验收对照

| 验收项 | 实现与证据 |
|---|---|
| 采集或导入至少一次完整会话并生成 CLI 报告 | 内置 11 条请求的合成会话；`agentcost demo` 一条命令跑通“导入 → 归因 → CLI 报告”；`tests/test_cli.py` 端到端覆盖 |
| 按 session / task / tool / model 展示 Token 与费用 | CLI、Markdown、JSON、CSV（`--dataset sessions/tasks/models/tools/requests`）与 Dashboard 五个视图；`tests/test_reports.py` 验证聚合可相加 |
| 指出至少一个可节省项 | 规则发现首项：“未使用工具 Schema 占输入 Token 的 X%：可减少 N Token 的重复注入”，并给出按基础输入单价的上限估算 |
| 插件自身额外 API Token 为 0 | 代理、hooks 与导入器只做旁路解析；不向上游注入提示、工具或统计要求，代理请求体逐字节透传；`tests/test_proxy.py`、`tests/test_collector.py` 断言额外 API Token 为 0 |
| 默认不保存 prompt 全文 | 仅写元数据、长度、Token、HMAC 指纹与哈希；测试直接检查 SQLite 主文件与 WAL 不包含 prompt / response / 工具参数 / 密钥 |
| 本地小模型增强可关闭且不阻塞主流程 | 默认 `enabled=false`；手动 `enrich` 才显式调用；自动模式仅在会话结束后由独立后台线程 + 有界队列执行；`tests/test_enrich.py` 用延迟 0.35s 的假模型验证 `on_session_end` 不等待 |
| 自监控指标与降级策略 | `plugin_overhead_tokens`、`plugin_overhead_latency_ms`、`plugin_overhead_gpu_seconds`、`plugin_storage_mb`；存储 / 延迟 / 本地推理秒数 / 每日调用数 / 每日 Token 超限后自动降级为纯规则模式 |
| 桌面悬浮窗 | `agentcost floating`（别名 `float`）启动置顶无边框 HUD，默认每 10 秒自动刷新；展示费用、缓存读取/命中、Schema 占比/未用、重试循环、插件开销；启动时支持 `--session / --task / --model` 筛选，窗口内“切换会话”菜单可选 DSH 工作区会话；`–` 按钮可最小化并吸附到最近屏幕边角，鼠标移入从费用胶囊展开为小条、移出收起、点击恢复窗口；`tests/test_floating.py` 覆盖数据刷新、格式、会话切换、最小化/悬停与真实 Tk 定时器 |
| 总览窗口开关 | HUD 费用行“总览”独立开关：在 HUD 内打开“总数据总览”窗口，显示全部会话的汇总卡片与按会话明细大表，不跟随 HUD 当前会话筛选；窗口内“浏览器打开完整 Dashboard”会按需启动本地只读 Dashboard 服务（`127.0.0.1` 随机空闲端口）并尝试在浏览器打开，同时把地址复制到剪贴板。关闭窗口或 HUD 会停止服务；`tests/test_floating.py` 验证总览窗口、全量数据与浏览器 Dashboard 启动/关闭 |
| 实时采集总开关 | 悬浮窗标题栏“采集”开关 + `agentcost switch on\|off\|status`；关闭时代理仍正常转发、hooks 仍执行但不记录新 LLM 请求，历史报告保持可读，本地增强不调用；`tests/test_switch.py` 覆盖代理、collector、CLI、导入、enrich 与轮询同步 |
| DSH 真实 usage 模式 | [scripts/import_dsh_usage.py](../scripts/import_dsh_usage.py) + [scripts/dsh_usage_bridge.mjs](../scripts/dsh_usage_bridge.mjs) 从本机 DSH 会话日志提取真实 usage、工具调用与注入 Schema（正文与工具定义原文不入库），按 DSH usage 插件 DeepSeek 峰谷 CNY 费率逐次计价；费用与 `usage-ledger.json` 持续一致（验收时 505 次 / ¥16.349766）；同时计算工具 Schema 注入、未用 Token、上下文浪费率、按当前缓存结构参考可省与未计缓存理论上限；88 个 DSH 工具 schema 估算相对参考 BPE 偏差 +0.84%；详见 [真实模式文档](dsh-real-mode.md) |
| 预算与费用提醒 | 每日 / 月度预算（数据库全部记录，本机本地日 / 月）；HUD 费用下预算行点击设置；达到 80% 黄色提醒、超过 100% 红色超支并显示超支金额；最小化胶囊状态点同步变色；`agentcost budget --daily/--monthly/--clear`；`budget_alert` 规则发现；仅提醒不拦截调用 |
| 子代理费用汇总 | DSH 子会话的 `parentSession` / `origin` / `delegationDepth` 进入记录元数据；会话筛选自动递归包含所有子代理，报告 `session_scope` 分离 lead 与 subagent 请求数 / 费用；HUD 显示“含 N 子代理”并把子代理费用计入总额；`build_comparison` 同样包含 |
| 优化前后对照 + 工具排行榜 | HUD“工具榜”按钮以整齐表格列出当前筛选未用 Schema 最多 Top 15 工具（注入/调用/未用 Token/未用率/缓存结构参考可省/未计缓存上限）并附公式说明；`agentcost compare --before SESSION --after SESSION` 对比请求数、总费用、每请求费用、输入输出、缓存命中、每请求 Schema/未用、浪费率、参考可省与未定价请求；支持 `--json` |
| README、示例日志、测试与运行说明 | 本文件、[examples/session.jsonl](../examples/session.jsonl)、[examples/app_logs.sqlite3](../examples/app_logs.sqlite3)、[examples/prices.toml](../examples/prices.toml)、[examples/config.toml](../examples/config.toml)、120 个自动化测试 |
| 估算准确率核验 | 用本地真实 32K BPE 参考量化并校准出 `heuristic-v2`；默认实现相对参考的 Schema 加权偏差约 +4.6%，详细边界见 [估算准确率核验](#估算准确率核验v030) 与 [核验报告](accuracy-report.md) |

技术栈说明：原建议中的 Typer/Rich、FastAPI 并非硬性要求。为了让 MVP 真正轻量、可完全离线运行，本项目只用 Python 标准库实现了 CLI（`argparse`）、本地 Web Dashboard（`http.server` + 内嵌 HTML/CSS/JS）和本地模型 HTTP 客户端；SQLite 也是标准库自带。保持模块边界清晰，后续可直接在 TypeScript/IDE 插件中复用 HTTP API 与报告 JSON。

---

## 快速开始

GitHub 仓库：<https://github.com/Ra1denF/agentcost-lens>。首次获取源码：

```powershell
git clone https://github.com/Ra1denF/agentcost-lens.git
cd agentcost-lens
```

### 方式 A：零安装源码模式（本仓库已按此方式验证）

只需要 Python 3.11+，没有网络也能运行：

```powershell
cd agentcost-lens
$env:PYTHONPATH = "src"
python -m agentcost_lens demo --out-dir .agentcost-out

# 启动置顶桌面悬浮窗（默认每 10 秒自动刷新；点 × 或按 Esc 关闭）
python -m agentcost_lens floating --db .agentcost-out/demo.sqlite3 --prices examples/prices.toml

# 实时采集总开关（也可直接点击悬浮窗标题栏的“采集”开关）
python -m agentcost_lens switch status
python -m agentcost_lens switch off   # 暂停记录新的实时请求，历史数据仍可看
python -m agentcost_lens switch on    # 恢复实时采集
```

`python` 不可用时，把 `python` 换成 `py -3.11`。运行测试：

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -v
```

在 bash / macOS / Linux 下对应：

```bash
cd agentcost-lens
PYTHONPATH=src python3 -m agentcost_lens demo --out-dir .agentcost-out
PYTHONPATH=src python3 -m agentcost_lens floating --db .agentcost-out/demo.sqlite3 --prices examples/prices.toml
PYTHONPATH=src python3 -m unittest discover -s tests -q
```

后续命令示例使用安装后的 `agentcost`；未安装时把 `agentcost` 替换为 `python -m agentcost_lens`（并设置 `PYTHONPATH=src`）即可。

### 方式 B：标准安装

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
agentcost demo --out-dir .agentcost-out
```

运行时零第三方依赖，可选开发/分词依赖在 `pyproject.toml` 的 extras 中：

```powershell
python -m pip install -e ".[dev,tiktoken]"
```

> 本工作环境无法连接 PyPI，且虚拟环境缺少 `wheel`，因此未执行在线 `pip install -e .`；所有验收均在 `PYTHONPATH=src` 源码模式下通过。`pyproject.toml` 使用标准 setuptools 构建与 `agentcost` / `agentcost-lens` 两个入口。

### 示例输出（合成数据）

`demo` 导入 11 条请求并打印 CLI 报告，同时可写出 `report.md`、`report.json`、`requests.csv`、`tools.csv`。内置示例价格仅为演示，不是实时报价或账单依据。

在合成示例中，首屏应看到：

- 估算费用约 **$0.0267**；11 个请求全部已定价；其中 2 个请求因缺少 usage 被明确标记为本地估算值。
- 缓存读取占全部 Token 约 **50.0%**，输入缓存命中率约 **54.8%**。
- 工具 Schema 占输入 Token 约 **23.7%**；**未使用 Schema 占输入 Token 约 16.5%**（4,455 Token，占已注入 Schema 的 69.5%），按基础输入单价上限估算可节省约 **$0.003752**。
- 重试 / 循环命中 2 个请求，涉及已定价费用约 **$0.009842**（占已定价估算费用 36.9%）；这是一个上限提示，不等于全部可节省金额。
- 本地 Ollama 推理算力合计 **10.20 s**（通过 `prompt_eval_duration + eval_duration` 或 `total_duration` 读取）。
- 插件额外 API Token **0**，本地增强 Token 0，阻塞延迟为微秒级，SQLite 存储约 0.10 MB。

Dashboard 中还有可切换的“按会话 / 按任务 / 按模型 / 按工具 / 请求明细”视图和筛选器；桌面悬浮窗可直接置顶盯着同一组核心指标，默认每 10 秒刷新一次。

---

## 采集方式

### 1. OpenAI 兼容旁路代理

```powershell
agentcost proxy --db .agentcost-out/live.sqlite3 --prices examples/prices.toml `
  --upstream https://api.openai.com --provider openai --host 127.0.0.1 --port 8787
```

把客户端的 `base_url` 改成 `http://127.0.0.1:8787/v1`。例如使用 OpenAI Python SDK 时：

```python
import os
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8787/v1",
    api_key=os.environ["OPENAI_API_KEY"],
    default_headers={
        "X-AgentCost-Session-Id": "sess-2026-0412-auth",
        "X-AgentCost-Task-Id": "refactor-auth",
    },
)
```

本地引擎同样可用 OpenAI 兼容端点：

```powershell
# Ollama 的 OpenAI 兼容层（需要 Ollama 自身支持 /v1/chat/completions）
agentcost proxy --db .agentcost-out/local.sqlite3 --prices examples/prices.toml `
  --upstream http://127.0.0.1:11434 --provider ollama

# vLLM（OpenAI 兼容服务），按实际端口调整
agentcost proxy --db .agentcost-out/vllm.sqlite3 --prices examples/prices.toml `
  --upstream http://127.0.0.1:8000 --provider vllm
```

**代理行为与边界**

- 只在 POST 路径以 `/chat/completions`、`/completions` 或 `/responses` 结尾时捕获；其他端点（如 `/v1/models`、`/v1/embeddings`）直接透明转发，不记录 LLM 请求。
- 发往上游的请求体与客户端请求体**逐字节一致**；不会添加 `stream_options`、提示词、工具或任何字段。若流式响应没有 usage 分片，代理会用本地 tokenizer 估算输出并标记 `is_estimated=true`、`usage_source=tokenizer:...`；不会偷偷改写请求以索取 usage。
- 流式 SSE 响应边转发边解析，不等待完整生成；测试验证首块在 0.45s 内到达，而上游完整流约 0.9s。
- 识别 Chat Completions（`prompt_tokens` / `completion_tokens` / `prompt_tokens_details`）、Responses API（`input_tokens` / `output_tokens` / details）、Anthropic 风格 usage 导入、vLLM 常见扩展缓存字段、Ollama 原生 `prompt_eval_count` / `eval_count` 与时序字段；流式代理还会聚合 `delta.tool_calls` 以匹配 schema。
- 会话与任务来源优先级：`X-AgentCost-Session-Id` / `X-AgentCost-Task-Id` → `X-Session-Id`（仅会话）→ body 的 `metadata.session_id` / `metadata.task_id` → `user` 字段（仅会话）→ `unassigned`。建议总是显式传两个 `X-AgentCost-*` 请求头。
- `X-AgentCost-*` 与 `X-Session-Id` 只供本代理使用，**不会转发给上游**；`Authorization` 正常转发给上游，但从不写入数据库或日志。代理默认没有访问日志。
- 响应头会附带 `X-AgentCost-Request-Id` 供关联；上游响应体（SSE 为逐块内容）原样转发，仅重新分帧并移除逐跳头。
- 上游连接失败 / 超时返回 `502` / `504`（JSON 错误码 `upstream_connection_error` / `upstream_timeout`），并记录无 usage 的错误请求供重试归因；上游 4xx/5xx 原样透传并记录 `http_<status>`。失败请求不会凭空估算可计费 Token。
- 捕获上限：请求体默认 16 MiB（超出返回 413）；非流式响应捕获上限默认 16 MiB；超大或压缩响应直接流式透传、跳过解析，并对该请求记录无 usage 的保守估算条目。可通过顶层 `max_request_bytes`、`max_response_capture_bytes`、`max_stream_output_chars` 配置。
- 仅代理 HTTP JSON / SSE，不代理 WebSocket。`/v1/embeddings` 等未捕获端点不在 MVP 统计范围内。

### 2. 运行时 hooks / middleware

适用于自己的 Agent 循环或 Python 应用；hooks 默认非阻塞，SQLite 写入在独立后台线程完成。

```python
from agentcost_lens.collector import Collector
from agentcost_lens.config import load_config
from agentcost_lens.models import LLMRequest, LLMResponse
from agentcost_lens.pricing import PriceTable

config = load_config(db_path=".agentcost-out/hooks.sqlite3")
collector = Collector(
    config,
    price_table=PriceTable.from_toml("examples/prices.toml"),
)

try:
    request_id = collector.on_llm_request(LLMRequest(
        session_id="sess-hooks",
        task_id="fix-bug",
        model="gpt-4o",
        provider="openai",
        messages=[
            {"role": "system", "content": "You are a careful engineer."},
            {"role": "user", "content": "Fix the failing test."},
        ],
        tools=[
            {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "deploy", "parameters": {"type": "object"}}},
        ],
    ))
    if request_id is not None:
        # usage 传供应商返回的原始 usage 结构；不要自己手写统计数字。
        collector.on_llm_response(LLMResponse(
            request_id=request_id,
            usage={"prompt_tokens": 1200, "completion_tokens": 80,
                   "prompt_tokens_details": {"cached_tokens": 900}},
            output_text="I will inspect the file.",        # 仅当 usage 缺失时用于估算，随即丢弃
            tool_calls=[{"id": "call-1", "type": "function",
                         "function": {"name": "read_file", "arguments": "{\"path\":\"a.py\"}"}}],
        ))
        collector.on_tool_call(request_id, "call-1", "read_file", arguments={"path": "a.py"})
        collector.on_tool_result(request_id, "call-1", success=True, latency_ms=12.3,
                                 result={"content": "..."})
    collector.on_session_end("sess-hooks")
    collector.flush(timeout=5)       # 进程退出 / 测试前等待队列落盘
finally:
    collector.close(timeout=5)
```

也可以向 hook 传字典：请求字典接受 `session_id`、`task_id`、`model`、`provider`、`messages`、`tools`、`memory`、`retrieved`、`context` 等；响应字典接受 `request_id`、`usage`、`output_text`、`reasoning_text`、`tool_calls`、`latency_ms`、`local_compute_seconds`、`status`、`error_class` 等。`on_llm_request` 返回生成的 request id（失败返回 `None`），其余 hooks 返回是否成功入队。

| Hook | 作用 |
|---|---|
| `on_llm_request(request)` | 分析并暂存上下文构成与工具 schema token；不写库、不记录原文 |
| `on_llm_response(response)` | 归一化 usage / 缺失时估算；生成纯元数据记录异步入队 |
| `on_tool_call(request_id, call_id, tool_name, *, arguments=None, args_hash=None)` | 标记工具实际被调用；参数只做带本机密钥的 HMAC，用于循环检测 |
| `on_tool_result(request_id, call_id, *, success=None, status=None, error_class=None, latency_ms=None, result=None, result_tokens=None)` | 记录工具结果状态与耗时；`result` 只用于临时计数，不存储 |
| `on_session_end(session_id, *, status="completed", timestamp=None, task_id=None)` | 关闭会话；未收到响应的 pending 请求记为 `incomplete`，Token 为 0、不虚构费用 |

**异步与丢弃语义**：队列有界（默认 4096），pending 有界（默认 2048，超出淘汰最旧并计数）；入队使用 `put_nowait`，队列满时丢弃事件、累加 `dropped_events`，并可在报告自监控和规则发现中看到，**绝不阻塞主 LLM 请求**。进程被强杀时队列内事件可能丢失；正常退出请调用 `flush()` 或 `close()`。`on_tool_call` 支持先于 `on_llm_response` 到达，晚到事件会重新计算请求的工具 schema 使用情况。

### 3. 本地 JSONL / SQLite 日志导入

```powershell
agentcost import-log examples/session.jsonl --db .agentcost-out/imported.sqlite3 --prices examples/prices.toml
agentcost import-sqlite examples/app_logs.sqlite3 --table logs --column payload `
  --db .agentcost-out/sqlite-imported.sqlite3 --prices examples/prices.toml
agentcost report --db .agentcost-out/sqlite-imported.sqlite3 --prices examples/prices.toml
```

`import-sqlite --lens` 可复制另一个 AgentCost Lens 数据库的全部请求与工具调用元数据：

```powershell
agentcost import-sqlite .agentcost-out/demo.sqlite3 --lens --db .agentcost-out/copy.sqlite3
```

**JSONL 识别形状**

1. **交换信封（推荐）**：`{"request": {...}, "response": {...}}`，行级或请求 `metadata` 中带 `session_id` / `task_id` / `timestamp` / `latency_ms` / `provider` / `status`。`request` 支持 OpenAI Chat、Responses API（`instructions` + `input`）、Ollama 原生；`response` 支持 OpenAI Chat/Responses、Ollama 原生 `message` + `prompt_eval_count`/`eval_count`/时长字段、Anthropic `type=message`。
2. **扁平日志**：`{"session_id": ..., "model": ..., "messages": [...], "tools": [...], "response": "文本", "usage": {...}}`；没有 usage 时用 tokenizer 估算。
3. **规范化记录**：`input_tokens` / `output_tokens` / `cache_*` / `tool_schema_tokens` / `tools` / `tool_calls` / `estimated_cost` 等字段；Lens 报告导出的 JSON 是报告，不是单条记录，不能直接当 JSONL 导入。

没有 `request_id` 的行会基于“来源文件名 + 行号 + 行内容”生成确定性的 `imp_...` ID，因此**同一文件重复导入是幂等的**；非法 JSON、负数 Token、未知形状会跳过并计数，错误摘要最多保留 20 条且不回显正文。原始行仅在内存中解析，落库前已转换成元数据记录。

示例：

```json
{"session_id":"demo-openai","task_id":"coding","timestamp":"2026-04-12T01:00:00Z","latency_ms":4120,
 "request":{"model":"gpt-4o","messages":[{"role":"system","content":"Be concise."},{"role":"user","content":"Fix the bug."}],
            "tools":[{"type":"function","function":{"name":"read_file","parameters":{"type":"object"}}}]},
 "response":{"choices":[{"message":{"role":"assistant","content":"I will inspect it.","tool_calls":[]},"finish_reason":"stop"}],
             "usage":{"prompt_tokens":1000,"completion_tokens":80,"prompt_tokens_details":{"cached_tokens":700}}}}
```

Ollama 原生响应示例（同一信封的 `response`）：

```json
{"message":{"role":"assistant","content":"..."},"done":true,"prompt_eval_count":90,"eval_count":12,
 "total_duration":9000000000,"prompt_eval_duration":1500000000,"eval_duration":500000000}
```

对 Ollama 原生 `prompt_eval_count` / `eval_count` 按实测 usage 处理；本地算力秒数优先 `prompt_eval_duration + eval_duration`，否则 `total_duration`（纳秒换算为秒）。OpenAI 兼容 usage 中的 `cache_read_tokens` 等扩展字段在自动模式下也会识别。

`import-sqlite` 的通用日志表既可以直接把整行当作交换对象（`request` / `response` 可为 JSON 文本），也可用 `--column payload` 指定 JSON 列并合并其它列作为行级元数据。表名与列名先通过 SQLite schema 校验。示例文件 `examples/app_logs.sqlite3` 的 `logs.payload` 就包含完整会话，并且重新导入后重试/循环归因与 JSONL 一致。

---

## CLI 参考

所有命令的 `--config FILE`、`--db FILE`、`--prices FILE` 可覆盖配置文件或环境变量（`demo` 使用内置示例价格，不接受 `--prices`）。帮助：`agentcost <command> --help`。

| 命令 | 说明 |
|---|---|
| `agentcost init` | 初始化本地 SQLite（建表、生成仅本机的 HMAC 指纹密钥） |
| `agentcost demo [--out-dir DIR]` | 导入内置合成会话并打印报告；可选写出 Markdown / JSON / CSV |
| `agentcost import-log PATH [--session S] [--task T] [--provider P]` | 导入 JSONL 日志 |
| `agentcost import-sqlite PATH --table T [--column C] [--limit N]` / `--lens` | 导入通用 SQLite 日志表或复制 Lens 数据库 |
| `agentcost report [--session S] [--task T] [--model M] [--format terminal\|markdown\|json] [--output FILE] [--no-color] [--max-detail-rows N]` | 生成并打印 / 写出报告 |
| `agentcost export --format json\|csv\|markdown --output FILE [--dataset requests\|sessions\|tasks\|models\|tools] [filters]` | 导出报告；CSV 一次导出一个整洁数据集，JSON/Markdown 包含全部视图 |
| `agentcost proxy --upstream URL [--provider P] [--host H] [--port N]` | 启动 OpenAI 兼容旁路代理；默认 `127.0.0.1:8787` |
| `agentcost dashboard [--host H] [--port N]` | 启动本地 Web Dashboard；默认 `127.0.0.1:8788` |
| `agentcost dashboard-data [filters] [--output FILE]` | 不启动服务器，只输出 Dashboard 使用的完整报告 JSON |
| `agentcost floating [--interval SECONDS] [filters]`（别名 `float`） | 启动桌面置顶悬浮窗；默认每 **10 秒**自动刷新，可加 `--session / --task / --model` 筛选 |
| `agentcost switch [on\|off\|status]` | 查看 / 设置实时采集总开关（默认 `status`）；也可在悬浮窗标题栏点击“采集”开关 |
| `agentcost status` | 数据库位置、请求/会话数、降级状态、最新自监控 |
| `agentcost metrics [--json] [--history N]` | 查看累计插件开销与最近 N 条快照 |
| `agentcost reset-degrade` | 显式清除自动降级状态（不清数据、不改配置）；若仍达上限会再次降级 |
| `agentcost enrich --session S [--provider ollama\|llamacpp] [--model M] [--endpoint URL] [--allow-remote-endpoint]` | 手动触发一次受护栏约束的本地小模型建议摘要 |

**退出码**：`0` 成功；`2` 配置 / 输入错误（例如价格文件缺失、路径不存在）；`1` 本地小模型运行错误；`130` 中断。`report` / `export` 在空库时仍输出合法的空报告。

报告与 CSV 中的金额始终是估算；未匹配价格表的模型费用为 `null`（显示为“—” / “未定价”），不会当作 $0。一个价格表只使用一种 `currency`，本版本不做汇率转换。CSV 的 `--dataset tools` / `sessions` 等用于电子表格分析，完整叙述与全部数据在 JSON / Markdown 中。

---

## 本地 Web Dashboard

```powershell
$env:PYTHONPATH = "src"
python -m agentcost_lens dashboard --db .agentcost-out/demo.sqlite3 --prices examples/prices.toml --port 8788
```

打开 `http://127.0.0.1:8788`。默认只绑定 loopback，服务器只读 SQLite；页面与 API 同源，无 CDN、无外部字体/脚本、无遥测。显式 `--host 0.0.0.0` 时 CLI 会警告它不是 loopback。

Dashboard 提供：

- 首屏指标卡：估算费用、缓存读取占比、缓存命中率、工具 Schema 占比、上下文浪费率、重试/循环成本、请求/延迟与插件自身开销；
- 规则发现与可节省项、上下文构成堆叠条与覆盖率、自监控与降级状态；
- 按会话 / 任务 / 模型 / 工具 / 请求明细切换表，支持按会话、任务、模型组合筛选与重置；
- “下载当前报告 JSON”按钮（浏览器本地 `Blob`，不发出网络请求）；
- 响应式布局、键盘可聚焦控件、减少动效偏好支持。

API：`GET /api/health`、`GET /api/meta`、`GET /api/report?session_id=&task_id=&model=`。HTML 设置了 CSP（`default-src 'none'; script-src 'unsafe-inline'; connect-src 'self'`）、`nosniff`、`no-referrer`、`no-store`；所有报告派生字符串在写入 `innerHTML` 前通过 `esc()` 转义或使用 `textContent`。没有 HTML 表单提交或文件上传入口。

Dashboard 在读取时重新运行确定性聚合；若价格表只更新了未用 Schema 的可节省估算，已保存的请求费用不会被重写（重新采集 / 重新导入才会按新价格计算）。数据库路径和价格文件路径由启动命令决定。

---

## 实时采集总开关（暂停 / 恢复）

开关状态保存在当前 Lens 数据库的 `meta.capture_enabled` 中（默认开启，按数据库独立，所有使用同一数据库的代理 / hooks / 悬浮窗共享）。两种操作方式：

```powershell
agentcost switch status     # 查看当前状态（省略 state 时也是 status）
agentcost switch off        # 暂停新的实时采集
agentcost switch on         # 恢复实时采集
```

或直接点击**悬浮窗标题栏的“采集”开关**：绿色 / 圆钮在右 = 开启；灰色 / 圆钮在左且徽标变为“已暂停采集” = 暂停。开关写入在后台线程完成，不阻塞浮窗界面；其他运行中的代理 / hooks 由各自后台 worker 轮询数据库，约 **0.3 秒内**同步（新建进程启动时立即读取）。

| 场景 | 开关 **开启**（默认） | 开关 **关闭（暂停）** |
|---|---|---|
| OpenAI 兼容代理 | 解析并记录新 LLM 请求 | **继续原样转发请求与响应**，只跳过新请求的分析 / 记录；不修改请求体、不增加 API Token |
| 运行时 hooks | 分析并入队新请求 | `on_llm_request` 直接返回 `None` 并累计 `skipped_disabled`；不解析 prompt、不写请求行；不抛异常 |
| 已开始但未结束的请求 | 正常记录 | **仍会正常完成记录**（含晚到的工具调用事件）；不丢正在进行的请求 |
| 本地小模型增强（手动 / 自动） | 按配置与护栏运行 | 不调用模型，`enrich` 返回 `capture_disabled` 跳过，自动服务计入 `skipped`；不消耗模型调用次数 |
| 显式回填 `import-log` / `import-sqlite` | 可用 | **仍可用**（显式导入不算实时采集） |
| 历史报告 / Dashboard / 悬浮窗 10 秒刷新 | 正常读取 | **仍可读取**；报告 self_monitor 返回 `capture_enabled=false`，并追加“实时采集开关已关闭”的规则发现；悬浮窗仍每 10 秒刷新历史指标并显示“已暂停采集” |
| 暂停期间的请求 | 记录 | **不会补记**；恢复后只记录开关开启后新到达的请求 |

实现细节：

- 主流程 hooks 只读内存中的布尔值，**切换开关不会在宿主 LLM 请求路径上增加 SQLite 查询**；后台 worker 约每 0.25 秒读取一次 `meta.capture_enabled`，所以跨进程切换最多约 0.3 秒生效。暂停期间主流程统计里仍能看到少量 `skipped_disabled` 与 hook 调用计时。
- 数据库不存在时，在悬浮窗点击开关或运行 `agentcost switch` 会创建数据库并持久化开关（悬浮窗的周期刷新仍是只读的）。
- Dashboard 是只读视图，不提供写接口；暂停时顶部徽标显示“已暂停采集”，说明文字提示在悬浮窗或 CLI 恢复。`agentcost status` / `agentcost metrics` 也会显示开关状态。`self_monitor.details.skipped_disabled / capture_enabled` 可在最新自监控快照中查看。
- 开关按数据库隔离：HUD 切换的是它启动时 `--db` 指定的库；要让代理 / hooks 受控，请让它们使用同一 `--db`。恢复不会重放或补记暂停窗口内的调用。

---

## DSH 真实 usage 模式（CNY，含工具 Schema 浪费）

用于本机 **DeepSeek Harness**：不经过 demo 数据，直接读取 DSH 会话日志里的真实 `assistant/message.usage`、请求头注入的 `tools` 与 assistant 的 `tool-call` 块，按本机 DSH usage 插件的 DeepSeek 峰谷 CNY 费率逐次计价，并估算工具 Schema 注入 / 未用浪费 / 可节省理论上限。详细方法与边界见 [docs/dsh-real-mode.md](dsh-real-mode.md)。

```powershell
cd agentcost-lens
$env:PYTHONPATH = "src"

# 一次性真实账本（本机当前已有该库；可重新运行，已导入条目幂等跳过）
py -3.11 scripts\import_dsh_usage.py --db .agentcost-out\real\dsh.sqlite3

# 运行中每 5 秒同步当前会话新增的真实 usage
py -3.11 scripts\import_dsh_usage.py --db .agentcost-out\real\dsh.sqlite3 --session $env:DSH_SESSION_ID --watch 5

# 启动真实 CNY 悬浮窗，只显示当前会话（真实任务）
py -3.11 -m agentcost_lens floating --db .agentcost-out\real\dsh.sqlite3 --prices prices\deepseek-cn.toml --session $env:DSH_SESSION_ID
```

**实测（2026-12-18）**

- **真实费用**：11:34 带 Schema 与缓存参考的真实账本重算 **505 次 / ¥16.349766**，与同一时刻 DSH `usage-ledger.json` 完全一致；12-16、12-17 的当日重算也分别匹配 ¥2.742681、¥4.091292。任务继续运行会继续增加（截图 11:33:49 为 502 次 / ¥16.290468）；不再显示 demo 的 `$0.0267`。
- **工具 Schema 准确率**：把当前 DSH 实际注入的 88 个工具定义与本地真实 32K BPE 参考比较，heuristic-v2 估算合计 23,224 vs 参考 23,031，**加权偏差 +0.84%，WAPE 3.59%，单工具最大 APE 13.89%**（仍非 OpenAI tokenizer 的验证）。
- **上下文浪费（505 请求快照）**：真实总输入 222,604,116 Token；注入 Schema 估算 11,728,120（约 **5.27%** 输入），未用 **11,480,101**（占注入 97.89%），**上下文浪费率 5.16%**；未计缓存理论上限 **¥22.051290**，高于实际总费用 ¥16.349766；按当前缓存结构参考可省 **¥0.591323**。HUD 同时显示“参考可省 · 未计缓存上限”，不再把上限当实际金额；缓存参考也不当作账单承诺。

**真实模式覆盖什么**

- 覆盖：真实请求数、input / output / cache-read / cache-write Token、缓存占比与命中率、模型、真实峰谷 CNY 费用（实测 usage，`is_estimated=False`）；工具 Schema 注入 Token、当轮调用工具、未用 Schema Token、上下文浪费率、每工具归因与可节省理论上限（Schema 为 heuristic-v2 **估算**）。
- 不覆盖：系统提示 / 历史消息 / memory / retrieved 的上下文构成、工具失败 / 重试 / 循环 / 延迟、真实缓存被移除后的行为。`context_coverage` 只覆盖工具 Schema 部分（约 5%）；工具调用仅记为 `requested`，不能当成功率或重试结论；缓存命中约 99% 时“未计缓存上限”会高于总费用，不是实际可节省金额。
- 数据隐私：Node 桥在内存读取 DSH 日志；prompt、response、reasoning、工具参数与返回不入库。工具定义只在本地 Node → Python 进程间传递用于计数，数据库只保存工具名称与 schema token 数，不保存描述或 parameters。
- 总开关仍生效：关闭该数据库的“采集”开关后同步进程暂停写入新记录；但 DSH 平台扣费不会因此停止，恢复也不会补记关闭期间的费用。
- 依赖：Python 标准库 + 本机 Node 22.15+/24（本机 v24.16.0，支持 zstd）；DSH usage 插件费率不是 DeepSeek 官方发票/合同价，且其记录从首次启用起算。2026-12-15 的 ledger 只含启用后部分，本插件读会话日志会包含更早历史。
- 截图：[docs/dsh-real-hud.png](dsh-real-hud.png)（当前会话真实 CNY 数据）。

---

## 预算提醒、子代理汇总与优化对照

完整字段和边界见 [DSH 真实模式文档](dsh-real-mode.md)。

```powershell
# 每日 / 月度预算（留空可不设；也可直接在悬浮窗点击预算行填写）
agentcost budget --db .agentcost-out\real\dsh.sqlite3 --prices prices\deepseek-cn.toml --daily 30 --monthly 300
agentcost budget --db .agentcost-out\real\dsh.sqlite3 --prices prices\deepseek-cn.toml
agentcost budget --db .agentcost-out\real\dsh.sqlite3 --clear

# 对比两个会话（自动包含各自所有子代理；--json 可给程序读取）
agentcost compare --db .agentcost-out\real\dsh.sqlite3 --prices prices\deepseek-cn.toml `
  --before <优化前会话ID> `
  --after <当前会话ID>
```

- **预算**：按数据库保存，按本机本地日 / 月统计**全部记录**，不受会话筛选影响；80% 变琥珀色“预算提醒”，>100% 变红并显示超支金额；HUD 最小化胶囊也带琥珀 / 红状态点与摘要。只做本地提醒，绝不限制供应商调用。报告 `budget` 块包含日 / 月限额、已用、比例、剩余、状态与 alerts；触发时规则发现增加 `budget_alert`。
- **子代理**：bridge 已读取 DSH session 头里的 `parentSession`、`origin`、`delegationDepth`（只有继承信息，无内容）。选中含子代理的会话时，报告会自动递归包含所有后代会话（`included_session_ids`），并给出 `lead_estimated_cost`、`subagent_estimated_cost`、`subagent_session_count`；HUD 费用标签显示“含 N 子代理”。当前本地历史全是 `delegationDepth=0`，没有实际子代理，已有验证来自合成的 lead→child→grandchild 测试，未来子会话出现即生效。
- **工具排行**：HUD 费用行“工具榜”弹出当前筛选的 Top 15 未用 Schema 工具表格（注入次数、调用次数、未用 Token、未用比例、缓存结构参考可省、未计缓存上限），窗口内附计算口径。截图：[工具优化排行榜](hud-tool-leaderboard.png)。
- **会话对比**：CLI 输出请求数、总费用、每请求费用、总输入 / 输出、平均输入、缓存命中率、每请求 Schema 注入 / 未用、上下文浪费率、缓存参考可省、未定价请求的 before / after / 变化；对比是描述性指标，不自动证明因果（任务难度、请求量、模型可能不同）。

---

## 桌面悬浮窗（默认每 10 秒刷新）

![AgentCost Lens 桌面悬浮窗](floating-widget.png)

悬浮窗使用 Python 标准库 Tkinter 实现，是一个**无边框、始终置顶**的本地桌面 HUD。启动后默认停靠屏幕右上角，直接读取与 CLI / Dashboard 相同的 SQLite 数据库和价格表，不会开启浏览器，也不会发起网络请求。

```powershell
$env:PYTHONPATH = "src"
python -m agentcost_lens floating --db .agentcost-out/demo.sqlite3 --prices examples/prices.toml

# 也可以按会话 / 任务 / 模型筛选，或临时调整刷新间隔
python -m agentcost_lens floating --db .agentcost-out/demo.sqlite3 --prices examples/prices.toml `
  --session sess-refactor-0412 --interval 10
```

安装后命令为 `agentcost floating ...`，别名 `agentcost float ...`。参数：

| 参数 | 说明 |
|---|---|
| `--db FILE` / `--prices FILE` / `--config FILE` | 与其他命令相同，选择要观察的本地数据库与价格表 |
| `--session S` / `--task T` / `--model M` | 仅显示匹配记录；窗口内“估算费用 · 会话 …”会标明筛选范围 |
| `--interval SECONDS` | 自动刷新间隔，**默认 `10` 秒**；范围 `0.5–86400` 秒。非数字、`true`、NaN、∞ 或越界值会以退出码 2 拒绝 |

**窗口内容**

- 顶部：品牌与实时状态徽标（正常 `LIVE · 10s`；暂停采集时 `已暂停采集`；降级时 `已降级 · 纯规则`；刷新失败时 `同步异常`）、**“采集”开关**（绿色 / 圆钮在右 = 开启；灰色 / 圆钮在左 = 暂停）、`刷新` 按钮、`×` 关闭按钮；
- 顶部新增 **`–` 最小化按钮**：点击后隐藏大窗，按窗口当前所在位置自动吸附到最近的**屏幕工作区边角**（Windows 会避让任务栏）。最小化后只显示一个小费用胶囊（状态点 + 当前范围费用，如 `● ¥19.22 ▸`）；鼠标移上去后展开为一条小横条，显示 `AgentCost Lens`、费用、缓存命中率、未用 Schema 比例与请求数及“展开 ▸”。鼠标移出后自动收回到胶囊；点击胶囊或横条可恢复完整窗口（仍吸附在原边角附近）。窗口处于最小化时每 10 秒刷新照常更新费用与摘要。
- 费用行右侧：**“总览”开关**、**“工具榜”**（当前筛选未用 Schema 最多的 Top 15 工具表格）与 **“切换会话”** 按钮。点击“总览”开关会打开 HUD 内的“总数据总览”窗口：顶部是全部会话的费用、缓存命中率、工具 Schema 占比和上下文浪费率卡片，下方是按 session 分列的大表（排名、会话、请求数、总输入 / 输出 Token、估算费用、缓存命中率、Schema 占比、未用/注入、未用 Token）。窗口的数据来自数据库全部记录，不跟随 HUD 当前会话筛选；窗口内另有一个“浏览器打开完整 Dashboard”按钮，点击后才启动本地只读 Dashboard 服务并尝试用浏览器打开完整 Dashboard 页面（KPI、规则发现、上下文构成和明细表），地址同时复制到剪贴板。关闭总览窗口或 HUD 会停止该服务。点击“切换会话”弹出当前数据库里的会话列表（按最近活动倒序，优先显示来自 DSH `session/title` 事件的工作区会话标题，并显示 `请求数 · 费用`，最多展示最近 40 个；当前项带 `●`），另含“全部会话”。标题可能由首个提示截断或由 DSH 生成，仅保存在本地 `session_titles` 表用于识别；缺失时回退到短会话 ID。HUD 顶部范围文字和总览表也优先显示标题。选中后立即只统计该工作区会话及其子代理，再点“全部会话”可恢复。选择结果写入 `hud-launch.json` 的 `session_id`，下次从桌面快捷方式打开仍保持；DSH 实时同步目标由独立的 `sync_session_id` 保持，不会因为查看历史会话而停止当前任务采集。
- 费用下方新增 **预算提醒行**：无预算时显示“预算未设置 · 今日 … · 本月 … · 点此设置”；点击打开每日 / 月度预算设置框（也可清除）。有预算时显示限额、已用与比例，达到 80% 变琥珀色、超过 100% 变红色并显示超支金额；最小化胶囊状态点 / 摘要同步提示。预算按数据库全部记录计算，不受会话选择影响，只提醒不限制调用。
- 金额显示统一保留 **两位小数**（CNY 与 Dashboard / CLI 中的人类可读金额；USD 示例为保留小额可读性仍采用自适应精度）；数据库、JSON、CSV 中的费用仍保留完整精度，不做提前舍入。
- 估算费用主数字与“已定价 x/y · 估算费用，不是账单”，缺 usage 时显示估算请求数；未定价模型显示 `—` 而不是 $0；
- 浅绿高亮条：未用工具 Schema 可节省上限与未使用 Token 数（未定价时提示“模型未定价”）；
- 2×2 指标格：缓存读取占比 / 命中率、工具 Schema 占比 / 未用 Token / 占输入比例、重试/循环费用与占比、插件自身开销（额外 API Token 0、本地增强 Token、阻塞延迟）；
- 底部：绿色状态点、`已更新 HH:MM:SS · 每 10 秒刷新`、`GPU x.xxxs · y.yyy MB`（累计本地推理秒数与数据库存储）。

**刷新与交互行为**

- 默认 `interval_seconds=10.0`，Tk 事件循环用 `after(10000, ...)` 调度下一次刷新；每次刷新**重新打开 SQLite 并重新读取价格表**，不使用内存缓存，因此代理 / hooks / 导入器写入的新请求会在下一次刷新时反映出来。
- 点击标题栏“采集”开关会把新状态在后台线程写入当前数据库的 `meta.capture_enabled`（不冻结界面），立即切换开关外观与徽标；其他进程中的 collector / enrich 随后自动同步。暂停期间 HUD 仍然每 10 秒刷新，只是展示历史指标，不会继续记录新请求。
- 数据读取在独立的 daemon 线程中完成，通过 `queue.Queue` + Tk `after(60ms)` 轮询结果；磁盘或数据库慢时窗口不会卡住。刷新按钮在读取期间变成 `…`，完成后恢复；下一次刷新从本次完成后重新计时，不会堆叠并发刷新（如果一次读取超过间隔，会延迟最多 0.5 秒再触发）。
- **周期刷新为纯只读路径**：每 10 秒的刷新不对数据库执行 schema 初始化、WAL 切换或任何写入；只有用户显式点击“采集”开关时才会写 `meta` 开关状态。若数据库文件尚不存在，窗口显示“暂无请求”，不创建文件，等采集开始后自动载入；此时点击开关会创建数据库以保存开关状态。
- 拖拽标题栏空白处或品牌文字可移动窗口（限制在当前屏幕内）；`刷新` 立即手动刷新并重置计时；`×` 或 `Esc` 关闭并取消定时器。窗口位置不持久化，每次启动回到右上角。
- 刷新失败时保留上次成功数据，仅将徽标改为“同步异常”、状态点转红并在底部显示截断后的错误摘要；下一周期会继续自动重试，恢复后自动清除错误状态。`已降级 · 纯规则` 时仍继续显示规则指标，不调用本地小模型。
- 支持 Windows 高 DPI（启动时设置 DPI awareness；新增预算行后的实际窗口尺寸见最新截图）。最小化时用 120ms 轮询鼠标位置判断悬停（避免依赖 Tk 子控件的 Enter/Leave 事件）；底部边角优先使用 Windows 工作区，不会压到任务栏。截图：[最小化胶囊](hud-minimized-pill.png)、[悬停展开小条](hud-minimized-bar.png)。

**环境要求与验证**

- Tkinter 属于 Python 标准库；Windows 官方 Python 3.11 自带（本机 `tk 8.6` 已验证）。Debian/Ubuntu 如果缺少 Tk 可安装 `python3-tk`。没有可用 Tk / 图形桌面时命令会给出明确中文错误并以退出码 2 结束，不会留下异常堆栈。
- 自动化测试使用 0.5 秒间隔驱动**真实 Tk 事件循环**验证连续刷新与关闭；另外做了真实 10 秒刷新验收：校准后的 HUD 显示 11 个请求 / `$0.0267`（更新于 10:24:52），在 10:24:56 向同一 SQLite 插入第 12 个请求后，10:25:08 再截图时已自动显示 12 个请求 / `$0.0298`（更新于 10:25:02），无需手动刷新或重启。
- 开关实机验证：在悬浮窗运行时通过 CLI 执行 `agentcost switch off`，下一次 10 秒刷新后悬浮窗自动变为“已暂停采集”、开关圆钮到左侧并保持历史数字；再执行 `switch on`，下一次刷新恢复 `LIVE · 10s` 与绿色开关。另通过真实 Tk 测试验证点击开关路径的往返与数据库持久化。
- 截图：开启状态见 [docs/floating-widget.png](floating-widget.png)，暂停状态见 [docs/floating-widget-paused.png](floating-widget-paused.png)（均为合成的 11 请求 demo 数据）。

**手动打开 / 唤起窗口（桌面快捷方式）**

- Windows 桌面已创建快捷方式 **`打开 AgentCost Lens 窗口.lnk`**（使用 [docs/agentcost-lens.ico](agentcost-lens.ico) 图标）。它通过 `.venv\Scripts\pythonw.exe` 无控制台运行 [scripts/open_hud.pyw](../scripts/open_hud.pyw)。
- 没打开时：点击即按真实 DSH 模式启动当前会话的 CNY 悬浮窗，并**自动确保每 5 秒的 DSH usage 同步进程在后台运行**（pythonw 无控制台，不需要另开终端）。同步日志追加到 `.agentcost-out/real/sync.log`。
- 已打开时：点击把现有窗口恢复到桌面最上层，同时检查/确保同步进程存在，不会重复启动第二份 HUD 或第二份同步（Windows 命名互斥量防重）。
- 重启电脑 / DSH 后：后台 job 不会自行恢复；双击快捷方式会重新拉起真实账本同步并显示数据。若数据库文件不存在，会先按 DSH 会话日志执行一次恢复导入。历史记录在 `.agentcost-out/real/dsh.sqlite3` 中，不会因重启丢失。
- 目标会话 / 数据库 / 价格表保存在 `.agentcost-out/real/hud-launch.json`：`scripts/import_dsh_usage.py --session ... --watch` 启动时会自动写入当前会话；如果从 DSH 终端手动运行，`DSH_SESSION_ID` 优先。默认回退为真实库 `.agentcost-out/real/dsh.sqlite3` 与 `prices/deepseek-cn.toml`。
- 检查解析结果：`.venv\Scripts\python.exe scripts\open_hud.pyw --dry-run`。也可在项目目录运行 `.venv\Scripts\pythonw.exe scripts\open_hud.pyw` 手动启动。
- 实机验证：通过该快捷方式启动后只有 1 个置顶 HUD，后台自动启动同步（实际从 549 条追到 571+ 条并与 ledger 对齐）；再次运行启动器不会新增 HUD/同步进程。关闭 HUD 后后台同步仍存活并继续更新；重启后再次双击可恢复。

---

## 可选本地小模型增强

> 默认关闭；不参与任何统计、Token 计数、费用或节省项计算。

```powershell
# 使用 Ollama（示例）
ollama serve
ollama pull qwen2.5:7b
$env:PYTHONPATH = "src"
python -m agentcost_lens enrich --db .agentcost-out/demo.sqlite3 --prices examples/prices.toml `
  --session sess-refactor-0412 --provider ollama --model qwen2.5:7b --endpoint http://127.0.0.1:11434

# 使用 llama.cpp server 的 OpenAI 兼容接口
llama-server -m .\models\your-model.gguf --port 8080
python -m agentcost_lens enrich --db .agentcost-out/demo.sqlite3 --prices examples/prices.toml `
  --session sess-refactor-0412 --provider llamacpp --model local-model --endpoint http://127.0.0.1:8080
```

### 发送什么、不发送什么

小模型只收到一段**聚合快照**：

- `totals` 中的数值型 Token / 费用 / 占比 / 命中率 / 重试成本等指标；
- 未使用 Schema 最多的至多 8 个工具的**名称**及其注入、调用、未用成本、归因费用、失败次数；
- 纯规则发现的 `id`、`severity`、`title` 和已有节省估算（不含自由文本详情）；
- 币种、tokenizer 名称和隐私声明。

**不发送**：prompt、response、系统提示、工具参数、工具返回、会话/任务 ID、时间戳、请求 ID、API 密钥、文件路径或指纹。快照不依赖原文即可生成，专门避免把对话内容交给模型。

模型输出被要求为严格 JSON：`{"summary", "anomalies": [...], "suggestions": [...]}`。本地代码校验结构、去除控制字符、限制条数与长度（最多 3 条异常、3 条建议，每条有上限）；非法输出记为 `invalid_model_output` 错误并保存为失败运行，不展示半成品。摘要和建议只保存到 `enrichment_runs` 并在 `enrich` 命令输出，**不会回流到任何统计字段或核心分析**。展示时会明确标注“语义摘要 / 建议，不参与统计”。

### 触发条件、采样与每日上限

- `enrichment.enabled` 默认 `false`、`auto_on_session_end` 默认 `false`。
- **手动** `agentcost enrich` 是显式按需开启：不因 `enabled=false` 被拒，也不被采样率过滤，但仍受降级状态、每日调用上限、每日 Token 上限、GPU/存储/延迟护栏、每日调用预算、本地端点限制与超时约束。
- **自动**只在 `enabled=true` 且 `auto_on_session_end=true` 时由内置代理进程的 `on_session_end` 通知；通知本身只把 `session_id` 放入内存有界队列，采样、降级检查、等待异步记录落盘和模型调用全部由 `EnrichmentService` 独立 daemon 线程执行。Python 嵌入方也可把自己的 `EnrichmentService` 作为 `Collector(..., enricher=service)` 传入。
- 自动模式用密钥化的确定性采样：`HMAC-SHA256(fingerprint_key, "enrichment:" + session_id)` 映射到 `[0,1)`，小于 `sample_rate` 才运行。相同会话在相同数据库上可复现。手动触发不受采样率影响。
- 每日计时按 **UTC 日期**；有效调用上限 = `min(enrichment.daily_limit, guardrails.max_daily_enrichment_calls)`。每次真实尝试（成功、估算成功、模型输出非法、HTTP 超时/失败）都计 1 次调用；成功响应即使输出非法也计入实际消耗的 Token。护栏跳过不会写模型运行行，也不消耗调用次数。
- 达到任一上限后自动写入降级状态（纯规则模式），后续 `enrich` 返回 `degraded_rule_only` 跳过。`agentcost reset-degrade` 可以清除状态，但当天计数仍存在，因此再次调用还会被上限阻断，不会绕过护栏。
- 本地模型 HTTP 客户端使用标准库 `urllib`，显式禁用环境代理与自动重定向；只允许 `http/https`，拒绝 URL 内凭据、查询串、片段。

### 本地端点与隐私

- 默认只允许 **loopback**（`localhost`、`127.0.0.0/8`、`::1`）端点。其他主机名或 IP 一律视为远程并拒绝，不探测 DNS。
- 只有显式设置 `enrichment.allow_remote_endpoint=true` 或 `enrich --allow-remote-endpoint` 才允许远程端点；这意味着聚合元数据会离开本机，请确认符合你的政策。远程端点仍不支持 URL 内凭据。
- `provider=ollama`：`POST <endpoint>/api/chat`，`stream=false`、`format="json"`，读取 `message.content`、`prompt_eval_count`、`eval_count`、时长字段。
- `provider=llamacpp`：`POST <endpoint>/v1/chat/completions`（或 `/chat/completions`），`stream=false`，读取 `choices[0].message.content`、`usage`、可选 `timings.{prompt_ms,predicted_ms}`。
- 引擎未返回 usage 时，用本地 tokenizer 估算并把运行状态标为 `ok_estimated`；`is_estimated` 也在命令输出中说明。不把缺失 usage 伪装成实测。
- 验证方式说明：测试使用本机 loopback 的 HTTP 假模型服务器覆盖成功、缺失 usage、超时、HTTP 失败、非法输出、采样、上限与降级；没有在自动化测试中启动真实 Ollama / llama.cpp 权重，部署到你的模型时请先用一个会话核对引擎响应格式与耗时字段。

**当前范围**：本地模型仅实现“规则摘要 + 异常解释 + 建议”。它不负责任务分类、上下文重要性打分或自动修改配置；这些不在本版实现中。

---

## 指标、费用与归因口径

### Token 归一化

规范记录保证：

```text
input_tokens         未缓存输入 Token
cache_read_tokens    缓存读取 Token（通常有折扣）
cache_write_tokens   缓存写入 Token
reasoning_tokens     推理 Token，是 output_tokens 的子集
output_tokens        总输出 Token（包含 reasoning_tokens）
total_input_tokens   input_tokens + cache_read_tokens + cache_write_tokens
total_tokens         total_input_tokens + output_tokens
```

- OpenAI Chat 的 `prompt_tokens` 已包含缓存 Token：`input_tokens = prompt_tokens − cached_tokens − cache_write_tokens`。
- OpenAI Responses 的 `input_tokens` 同样按包含缓存处理并从 details 扣除。
- Anthropic Messages 的 `input_tokens` 不含缓存桶（`cache_read_input_tokens` / `cache_creation_input_tokens` 单列），直接作为未缓存输入。
- Ollama 原生用 `prompt_eval_count`、`eval_count`；支持 `prompt_eval_duration` / `eval_duration` / `total_duration`（纳秒 → 秒）。
- 缺失或不完整/非法 usage：仅在成功响应上用本地 tokenizer 估算全部输入/输出，写 `is_estimated=true`、`usage_source=tokenizer:<name>`。错误且无 usage 的请求记为 0 Token、`usage_source=unavailable:<error>`，不虚构可计费 Token。有 usage 的错误请求仍按实测记录。
- 估算值、实测 usage 与未定价状态各自独立；报告同时展示实测/估算请求数和已定价/未定价请求数。

### 费用

价格表为每百万 Token 的单价（TOML），例如：

```toml
currency = "USD"
[models."gpt-4o"]
input = 2.50
output = 10.00
cache_read = 1.25       # 省略时回退到 input
cache_write = 2.50      # 省略时回退到 input
```

```text
estimated_cost =
  input_tokens × input_rate
  + cache_read_tokens × cache_read_rate
  + cache_write_tokens × cache_write_rate
  + output_tokens × output_rate
  全部 ÷ 1,000,000
```

- `reasoning_tokens` 已含在输出单价中，**不重复计费**。
- 精确模型名优先，其次最长通配模式（如 `local-*`）；未匹配到就 `estimated_cost=null`、`price_source="unpriced"`。报告中的总费用只汇总已定价请求，并显示 `已定价 x/y`。
- 估算费用不是供应商账单；价格是操作者配置的静态表，不是实时报价 API。示例中的三组价格均为合成演示用，请替换为你的实际合同价。
- `examples/prices.toml` 与 `examples/example_prices.toml` 相同；`demo` 使用包内同一份示例价格。

### 首屏指标公式

| 指标 | 公式 / 含义 |
|---|---|
| 缓存读取 Token 占比 | `cache_read_tokens / total_tokens`（全部输入 + 输出中的占比） |
| 缓存命中率 | `cache_read_tokens / total_input_tokens`（输入侧的 Token 加权命中率） |
| 工具 Schema Token 占比 | `tool_schema_tokens / total_input_tokens` |
| 上下文浪费率 | `unused_tool_schema_tokens / total_input_tokens`（未使用 Schema 造成的浪费率；本版定义） |
| 未使用 Schema 占已注入比例 | `unused_tool_schema_tokens / tool_schema_tokens` |
| 重试/循环费用 | 被规则标记（`is_retry or is_loop`）的请求的估算费用合计；可用已定价的命中请求数判断费用是否部分未知 |
| 插件自身开销 | 见下方自监控指标；额外 API Token 结构上恒为 0 |

**聚合的上下文/Schema 指标只计入 `total_input_tokens > 0` 的请求。** 失败且没有 usage 的错误请求仍计入请求数、延迟、重试/循环，但不会把其注入的工具 schema 计为“浪费”或虚增上下文覆盖率。报告明细中仍可看到该请求自身的 `context_breakdown` 与 `tool_schema_tokens` 分析值。

### 工具 Schema Token 与未调用浪费

- 对请求中每个 `tools` 定义做规范紧凑 JSON 序列化（排序键、UTF-8、无多余空白），再用本地 tokenizer 计数后求和。**工具 schema token 与上下文构成始终是 tokenizer 估算**，不来自提供商或模型。
- 默认 `heuristic-v2` 是校准后的纯 Python 近似：字母词片约 5 字符/token、连续标点/符号约 3 个/token、数字约 3 位/token、CJK 字符约 1 个/token。它仍不是模型真实 tokenizer，具体实测偏差与适用边界见下方“估算准确率核验”。旧版 `heuristic-v1` 可设 `AGENTCOST_LENS_TOKENIZER=heuristic-v1` 复现旧数据或做对照，但已知对英文与工具 Schema 严重高估（Schema +75%），不应再用于新数据。
- 可选 `tiktoken` 后端：设置 `AGENTCOST_LENS_TOKENIZER=tiktoken` 且安装 `tiktoken` 并配置 `TIKTOKEN_CACHE_DIR`，或显式设置 `AGENTCOST_LENS_TIKTOKEN_DOWNLOAD=1` 允许首次下载；加载失败自动回退到 `heuristic-v2`。默认从不悄悄联网下载。需要严格计费对账时，优先使用实测 usage 或与模型匹配的 tokenizer。
- 在**同一请求**内，按实际 `tool_calls` 的 `name` 匹配注入工具：未匹配上的工具 schema token 计为未使用。工具调用可在响应中、也可通过 `on_tool_call` 补充；重复定义同名会合并 token。未定义的工具调用仍被记录与归因。
- 未使用 Schema 的可节省估算 = 未使用 schema token × 该模型基础输入单价（按模型分别计价），再汇总。它未建模缓存折扣、是否可被真正移除、以及移除后的行为变化，是**上限提示**，不是账单承诺，也不自动执行任何裁剪。
- `context_breakdown`：`system`（`system`/`developer` 消息与标签）、`tools`（工具 schema token）、`history`（其余消息，包括 tool 消息）、`memory`（`role=memory`、显式 `context_type/kind/channel=memory` 消息或顶层请求 `memory`）、`retrieved`（同理的 `retrieved/retrieval/rag` 或顶层 `retrieved`）。无法确定的 RAG 文本不会被模型猜测分类；请用显式标签。显式上下文覆盖率 = `context_total / total_input_tokens`，报告会展示未分解比例（估算偏差、包装层、图片、未标记内容等）。

### 重试、循环与工具成本分配

- **重试**：同会话、同请求指纹（请求内容规范化 + 本机 HMAC 密钥，原文不落库）在 `retry_window_seconds`（默认 600s）内再次出现，且时间戳不早于前一次。`attempt=prev.attempt+1`；前一次状态非 `ok` 时原因为 `retry_after_error`，否则为 `repeated_request_in_window`。这一定义也会把短时间内完全相同的成功请求标为疑似重试；它是确定性启发式，不是提供商重试日志。
- **循环**：同会话、同工具、同参数哈希在 `loop_window_seconds`（默认 600s）内，包含当前调用的重复次数达到 `loop_repeat_threshold`（默认 3）时，把当前工具调用和所属请求标为 `is_loop=true`，记录 `loop_signature`（HMAC）。未提供参数时按空对象 `{}` 规范化；外部传入的 `args_hash` 或导入的哈希以 `ext:` 区分，不与本机 HMAC 混比。流式参数累积超过 262,144 字符时会截断，可能影响极长参数的精确哈希。
- **重试/循环成本**只汇总被标记请求的估算费用，是上限提示；不代表前面所有关联请求都可避免。标记不是批评或中断请求，也不会自动干预 Agent。
- **工具归因费用**：一个有工具调用的请求，其 `estimated_cost` 与各 Token 桶（输入/输出/缓存读/缓存写/推理）在**不同被调工具**之间**均分**；同一请求内重复调用同一工具不重复计份额。没有工具调用的请求费用归入 `no_tool_cost`。因此 `Σ allocated_cost + no_tool_cost = estimated_cost`（仅已定价费用）。这是可相加的归因口径，不是边际成本，不能与“未使用 Schema 可节省估算”相加。
- 工具表还展示注入次数、调用请求数、调用次数、失败次数、注入 Schema、未用 Schema、未用费用上限估算、归因费用与归因 Token。工具调用失败 = 工具结果状态不在 `requested/running/succeeded`（如 `failed` / `error` / `timeout`）；仅发起未返回结果的调用不算失败。
- 本地推理算力 `local_compute_seconds`：记录的本地引擎推理时间之和；平均延迟只对有延迟样本的请求取平均。

---

## 数据模型与 SQLite

核心持久化记录（`requests` 表，其余字段为清晰归因而扩展）：

```text
request_id, session_id, task_id, model, provider, timestamp
input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens
tool_schema_tokens, unused_tool_schema_tokens, called_tool_schema_tokens, tool_result_tokens
context_breakdown_json {system, tools, history, memory, retrieved}
estimated_cost, currency, price_source
latency_ms, time_to_first_token_ms, local_compute_seconds
is_estimated, usage_source, status, error_class
attempt, retry_of, retry_reason, loop_signature, is_retry, is_loop
finish_reason, streamed, request_fingerprint, metadata_json, created_at
```

关联表：

- `request_tools(request_id, tool_name, schema_tokens, called)`：每次注入的工具 schema 大小与是否被调用（无原文）。
- `tool_invocations(request_id, call_id, tool_name, args_hash, status, error_class, latency_ms, result_tokens, is_loop)`：工具调用元数据。
- `sessions(session_id, started_at, ended_at, task_id, status, ...)`：会话状态。
- `plugin_metrics`：自监控快照累计值、队列深度、丢弃事件、已记录请求数、hook 调用次数、后台 worker 忙碌时间等。
- `enrichment_runs`：本地增强尝试（状态、provider、model、端点主机名、Token、延迟、推理秒数、摘要、建议、错误类、是否手动）。
- `meta`：schema 版本、本机随机 `fingerprint_key`、降级状态。

SQLite 使用 WAL 与 `busy_timeout=10000`；采集热路径仅在后台线程执行短事务写入；导入 / CLI 走相同写接口。索引覆盖 session/task/model、指纹与工具哈希。当前 schema 版本为 1，遇到未知未来版本会明确拒绝。

**默认不保存**：prompt / system / user / assistant / tool 内容、工具参数、工具返回、Authorization / Cookie / API key、任意请求或响应头。`metadata` 只保留白名单扁平键（`source`、`client`、`feature`、`environment`、`endpoint`、`route`、`tags`、`request_kind`、`http_status`、`finish_reason`、`sdk`），单个值有长度上限。`request_fingerprint` 与 `args_hash` 是用每库随机密钥计算的 HMAC-SHA256，不是原始明文哈希；更换数据库后相同输入的指纹不同。数据库本身未加密，请用你的操作系统文件权限保护。

---

## 自监控与降级护栏

所有指标均在本地 SQLite `plugin_metrics` 中保留时间序列快照（后台 worker 每次处理事件后写入，或在手动增强后刷新）。报告 / Dashboard 展示累计值。

| 指标 | 精确定义 | 默认关闭增强时 |
|---|---|---|
| `plugin_overhead_tokens` | **仅可选本地增强**消耗的 Token（输入 + 输出，来自引擎 usage 或本地 tokenizer 估算）；`enrichment_runs` 实际尝试汇总。包含输出非法但已真实消耗的 Token；传输失败记 0。 | 0 |
| `plugin_overhead_latency_ms` | 主流程 hook 的**累计阻塞耗时**（`on_llm_request`、`on_llm_response`、`on_tool_call`、`on_tool_result`、`on_session_end`，包括内存分析、HMAC、入队和 `put_nowait`）；不包含后台 SQLite 写入与本地模型调用时间。后台 worker 忙碌时间另存于快照 `details.worker_busy_ms`。 | 微秒到毫秒级，实测由测试断言 |
| `plugin_overhead_gpu_seconds` | 可选本地增强上报的推理秒数：Ollama 优先 `prompt_eval_duration + eval_duration`（否则 `total_duration`），llama.cpp 使用 `timings.prompt_ms + timings.predicted_ms`；缺失时为 0。这是 GPU 占用的**代理指标**，不读取显卡计数器，CPU 推理也计入。 | 0 |
| `plugin_storage_mb` | SQLite 主文件 + `-wal` + `-shm` 的磁盘大小（MiB）。 | 约 0.1 MB 起 |

其它可观测字段：`queue_depth`、`dropped_events`、`recorded_requests`、`hook_calls`、`worker_busy_ms`、`samples`。

**自动降级触发**（任一）：

1. `plugin_storage_mb > guardrails.max_storage_mb`（默认 100 MB）；
2. 累计 `plugin_overhead_latency_ms > guardrails.max_total_overhead_latency_ms`（默认 5000 ms；达到后禁用可选小模型，规则采集继续）；
3. 累计 `plugin_overhead_gpu_seconds > guardrails.max_total_overhead_gpu_seconds`（默认 120 s）；
4. 当日本地增强实际尝试数 `>= min(enrichment.daily_limit, guardrails.max_daily_enrichment_calls)`（默认 20）；
5. 当日本地增强 Token `>= guardrails.max_daily_enrichment_tokens`（默认 30000）。

触发后 `meta.degraded_state` 记录原因、指标、时间；`enrich` 和自动服务跳过本地模型，返回 `degraded_rule_only`；收集、导入、规则归因、报告与 Dashboard 继续可用，报告追加“已自动降级为纯规则模式”的规则发现。`agentcost reset-degrade` 显式清除状态；若日限额未到且队列未超阈值即可重新手动运行；若仍超限会立即重新降级。状态在数据库全局生效，不是按会话分开的上限。

额外 API Token 为 0 的保证来自结构：代理和 hooks 从不修改 / 追加发往上游 LLM 的提示或工具；小模型调用只访问你配置的本地（或显式允许的远程）模型端点，绝不复用上游 LLM 通道。本地增强每次调用自身消耗的 Token 通过 `plugin_overhead_tokens` 透明记录，不做“隐藏的免费模型调用”。如果本地模型开销阈值超限，降级停止它，从机制上避免成本“不减反升”。

---

## 配置

完整示例见 [examples/config.toml](../examples/config.toml)。默认配置文件位于 `~/.agentcost-lens/config.toml`（可选）；TOML 中相对路径相对于配置文件所在目录解析。优先级：显式 CLI 参数 / 指定配置文件 > 环境变量 > TOML > 默认值。

| 环境变量 | 含义 |
|---|---|
| `AGENTCOST_LENS_HOME` | 默认数据目录（默认 `~/.agentcost-lens`） |
| `AGENTCOST_LENS_CONFIG` | 配置文件路径 |
| `AGENTCOST_LENS_DB` | SQLite 数据库路径 |
| `AGENTCOST_LENS_PRICES` | 价格表 TOML 路径 |
| `AGENTCOST_LENS_TOKENIZER` | `heuristic` / `heuristic-v2`（默认）、旧版 `heuristic-v1`（不推荐新数据），或 `tiktoken` / `o200k_base` / `cl100k_base`；未知值安全回退 `heuristic-v2` |
| `AGENTCOST_LENS_TIKTOKEN_DOWNLOAD` | `1/true` 允许 tiktoken 首次联网下载编码文件（默认不允许） |
| `TIKTOKEN_CACHE_DIR` | tiktoken 的本地编码缓存目录；未显式允许下载时必须已有本地缓存 |
| `NO_COLOR` | 禁用终端颜色（与 `--no-color` 等效；非 TTY 自动无色） |

配置校验失败（负数、越界采样率、非法布尔/数字、未知数字类型等）会给出明确错误并退出，不会静默使用危险值。`allow_remote_endpoint` 默认 false；采样率必须在 `[0,1]`。未显式指定不存在的配置文件会报错；默认用户配置文件不存在则使用安全默认值。

---

## 隐私与安全设计

- **本地优先**：除代理按你的请求访问配置的上游 LLM、以及 `enrich` 按你的显式配置访问本地模型（或显式允许的远程模型）外，AgentCost Lens 不发起任何网络请求，不包含遥测、更新检查、CDN 资源或遥测 SDK。
- **最小数据**：默认只存元数据、Token 数、费用估算、上下文分类计数、哈希、工具名与状态；不存 prompt/response/参数/返回/凭据。报告导出与 Dashboard 数据同样来自这些元数据。
- **HMAC 而非裸哈希**：请求指纹和参数哈希均使用每库随机生成的 HMAC 密钥，降低离线字典比对风险；密钥只存本地 meta 表。
- **导入器防御**：JSONL 单行默认上限 32 MiB；数值类型、布尔混淆、负数、超大值、非法时间戳都会被拒绝；SQLite 表 / 列名先经 schema 校验；导入错误不回显原行内容；元数据白名单过滤。
- **代理防御**：默认仅 loopback 监听，无访问日志；捕获上限与严格 Content-Length / chunked 读取；请求头去除 AgentCost 跟踪头；响应头过滤逐跳头与 CR/LF 注入；仅捕获明确 LLM POST 路径；不在错误响应里泄漏上游正文或凭据；HTTPS 上游验证使用系统默认证书上下文。
- **Dashboard 防御**：默认仅 loopback；只读本地 SQLite；内嵌脚本样式、无外部资源；CSP、`nosniff`、`no-referrer`、`no-store`；所有派生数据转义后进入 DOM；仅接受白名单筛选参数并限制长度。
- **悬浮窗数据边界**：本地 Tkinter 小窗，仅对 SQLite 做只读查询并读取价格表，不访问网络、不写数据库、不开启浏览器；数据更新完全沿用后端的确定性聚合与脱敏元数据。刷新失败只保留上次数据显示状态错误，不记录正文或请求头。
- **本地增强防御**：默认关闭；默认仅 loopback 端点、禁用环境代理/重定向；不发送原文；严格 JSON 输出校验与长度上限；限额与自动降级；摘要仅供人阅读，不参与任何计算。
- **透明性**：报告注释、CLI 与 Dashboard 都会明确标注“估算”“不是账单”“模拟 / 上限口径”。

如果你在不可信的多用户机器上运行，请注意本地 SQLite 和默认配置没有多租户隔离，也不内置数据库加密；请依靠操作系统账户和文件 ACL 保护数据目录。不要将没有额外认证的 `proxy` / `dashboard` 暴露到不可信网络。

---

## 估算准确率核验（v0.3.0）

完整报告、样本说明与字段级结果见 [docs/accuracy-report.md](accuracy-report.md)。核验使用本地真实 BPE tokenizer 作为参考；**该参考不是 OpenAI 的 cl100k/o200k，也不是供应商账单**，结果不能无条件外推到其他模型。

- **参考**：本机开发工具扩展附带的 32K 字节级 BPE `tokenizer.json`（`vocab=32000`、`merges=31757`，DeepSeek-Coder 家族），SHA-256 `ef48ebdc…b02ce141`。它不打包进 AgentCost Lens，核验脚本需显式指定或在本机自动发现。
- **已确认**：受支持形状的 usage 归一化与费用公式是确定性的；120 个自动化测试通过。此报告的历史结论针对本地 32K BPE 参考；真实 DSH usage 模式、88 个 DSH 工具 Schema 的二次对照与 DSH usage-ledger 的逐日对齐见 [DSH 真实 usage 模式](dsh-real-mode.md)。**没有真实供应商发票可对账**，所以真实金额准确率仍不能确认。
- **发现并修复**：旧版默认 `heuristic-v1` 在参考上把英文高估约 42%、工具 Schema 高估约 75%；这使 Schema 占比与未使用浪费显著偏高。v0.3.0 默认切换为校准后的 `heuristic-v2`，并保留 `AGENTCOST_LENS_TOKENIZER=heuristic-v1` 仅用于复现旧结果。

| 样本类别 | 样本数 | v1 加权偏差 | v2 加权偏差 | v2 WAPE | v2 单样本 APE 范围 |
|---|---:|---:|---:|---:|---:|
| demo 英文自然文本 | 63 | +41.9% | **+6.2%** | 8.0% | 0–27.6% |
| 中文混合技术文本（README） | 183 | +7.9% | **−0.5%** | 9.5% | 0–34.5% |
| demo 工具 Schema（JSON） | 11 | +75.1% | **+4.6%** | 4.9% | 2.0–8.3% |
| demo 工具返回 | 6 | +26.2% | −7.5% | 11.2% | 3.1–16.7% |
| 补充英文（小样本） | 8 | +53.9% | +10.0% | 10.0% | 0–23.1% |
| 补充纯中文段落（小样本） | 5 | +29.7% | **+29.3%** | 29.3% | 20.8–38.6% |
| 补充工具 Schema（小样本） | 4 | +84.5% | **+3.5%** | 3.5% | 2.5–4.3% |

**Demo 聚合指标对比**（同一份重新生成的 demo，输入总量 27,037 Token；reference 用真实 BPE 重算工具 Schema）：

| 指标 | v1 | v2（当前） | reference | v2 相对 reference |
|---|---:|---:|---:|---:|
| 注入工具 Schema Token | 10,677 | 6,407 | 6,129 | +4.5% |
| 工具 Schema 占输入 | 39.49% | **23.70%** | 22.67% | +4.5% |
| 未用 Schema Token | 7,401 | 4,455 | 4,248 | +4.9% |
| 上下文浪费率 | 27.37% | **16.48%** | 15.71% | +4.9% |
| 未用 Schema 可节省上限 | $0.006228 | **$0.003752** | $0.003565 | +5.2% |

无 usage 的 fallback 请求（`sess-report-0412`）：v1 输入估算 2,774 vs 参考 1,860（+49.1%）；v2 为 1,988 vs 1,860（**+6.9%**）。输出 v2 为 49 vs 46（+6.5%）。

**解读与边界**

- 工具 Schema 是未用浪费与可节省上限的核心来源；v2 在 15 个工具样本上的绝对误差约 2%–8.3%，明显优于 v1。英文与工具返回平均误差约 6%–11%，但个别样本可达 ~28%。
- 中文**不能笼统承诺低误差**：混合中英技术文本平均接近无偏，但纯中文小样本仍高估约 29%；中文占比高的负载请自行抽样对照你的模型 tokenizer。
- 仍未验证：OpenAI/Anthropic/其他模型专属 tokenizer 的偏差；真实本地模型输出的 usage 采集；真实供应商账单。价格表是操作者配置的，demo 价格是合成演示。需要精确时请用供应商 usage、`AGENTCOST_LENS_TOKENIZER=tiktoken`（本机缓存词表）或自定义 `TokenCounter`，不要把估算用于财务对账。
- 复现：`py -3.11 scripts\verify_accuracy.py --json .agentcost-out\accuracy-probe.json`（脚本位于 [scripts/verify_accuracy.py](../scripts/verify_accuracy.py)，冻结语料见 [scripts/accuracy_corpus.json](../scripts/accuracy_corpus.json)）。

---

## 测试与验证

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -v
```

当前共 **120 个测试**（约 35–40 秒，纯本地、无外部网络、无第三方测试依赖）。也可以使用 pytest（若已安装）：`pytest -q`。测试使用标准库 `unittest`，并在本机启动线程化的假上游、假本地模型服务器和真实 Tk 事件循环，不向真实 API 发送请求。

| 测试文件 | 重点覆盖 |
|---|---|
| `tests/test_scaffold.py` | 规范化 usage（OpenAI/Responses/Anthropic/Ollama）、缓存桶不重复、Clamp、估算标注、费用、配置校验、HMAC 指纹、SQLite 主文件与 WAL 无 prompt 泄漏 |
| `tests/test_collector.py` | 五个 hooks 完整生命周期、重试/循环、提前/晚到工具事件、未完成请求、队列满不阻塞与丢弃计数、阈值降级、reset、错误不外抛、元数据白名单 |
| `tests/test_importers.py` | 混合 JSONL 形状、无用量估算、Ollama 原生算力、Anthropic 缓存、重复导入幂等、坏行跳过且不回显、泛型 SQLite 列与整行、Lens DB 复制、导入触发循环/重试检测 |
| `tests/test_proxy.py` | 请求逐字节透传、头部剥离、非流式与 SSE usage、SSE 工具调用累积、无 usage 估算、首块即时到达、错误透传与重试、上游连接失败、非 LLM 端点不采集、DB 无原文 / 密钥 |
| `tests/test_reports.py` | 汇总指标公式、分层聚合可相加、零 Token 错误不虚增上下文浪费、工具均分归因、未定价模型不按 $0、规则发现、四种输出、CSV 数据集、空库与筛选、敏感内容不泄漏 |
| `tests/test_cli.py` | demo 全流程与重复幂等、导入→筛选报告→导出、空库报告、init/status/metrics/reset-degrade、用户错误非零退出、Lens DB 复制、示例 SQLite 导入、dashboard-data |
| `tests/test_dashboard.py` | 内嵌页面与安全头 / 无外部资源、health/meta/report API、筛选与参数校验、只读数据库不改变文件、暂停采集状态与规则发现 |
| `tests/test_floating.py` | 悬浮窗默认 10 秒间隔与参数校验、快照与完整报告一致、首屏文案、每次刷新重新读盘、会话筛选、会话选择器切换范围与持久化、最小化边角吸附与悬停展开/移出收起/恢复、总览窗口打开全会话数据、浏览器 Dashboard 启动与关闭、空库与未定价/降级显示、刷新失败保留旧值、只读刷新不初始化库/不被活跃写事务阻塞、采集开关在模型/真实 Tk 开关路径的往返与持久化、CLI 参数、真实 Tk 定时器连续刷新与关闭 |
| `tests/test_switch.py` | 采集开关默认开启并按数据库持久化、CLI switch/status/metrics、暂停报告保留历史并生成规则发现、导入不暂停、collector 跳过新请求但完成在途请求、后台轮询自动同步、代理暂停时逐字节透传且不记录、手动/自动本地增强暂停 |
| `tests/test_dsh_usage.py` | DSH DeepSeek Flash CNY 峰谷/节假日/周末/pro 折叠费率、逐 token 舍入、真实 usage 记录幂等导入、CNY 格式化、工具 Schema 注入/调用/未用归因、按请求峰谷输入单价计算上限、按真实缓存结构参考可省、高于总费用时的 HUD 限定语、未采集上下文时不虚报浪费 |
| `tests/test_budget_compare.py` | 本地日/月预算窗口与 80%/100% 提醒级别、预算校验与数据库持久化、CLI budget、报告/HUD 预算提醒；DSH 子代理递归汇总（lead→child→grandchild）、会话过滤自动包含后代与 `session_scope`；两会话对比指标及 CLI `compare --json` |
| `tests/test_enrich.py` | 手动 Ollama / llama.cpp 成功、仅聚合快照、缺失 usage 估算并标注、超时 / HTTP 失败 / 非法输出、日调用上限与 Token / GPU 预算自动降级、零调用上限、远程端点拒绝、采样确定性、自动服务不阻塞且先等异步记录落库、CLI 集成 |

Dashboard 还通过真实浏览器人工验收了 1280×800 桌面视图、规则发现与上下文构成、工具视图切换和模型筛选（截图见 `docs/`）；JS 内嵌脚本经 Node 语法检查，浏览器控制台无错误。悬浮窗在 Windows 150% 缩放的本地桌面完成真实 Tk 渲染验证，并用“运行中向同一 SQLite 插入一条请求 → 不手动刷新、等待下一个 10 秒周期 → 数字与更新时间自动变化”的流程实测了定时刷新（截图见 [docs/floating-widget.png](floating-widget.png)）。

---

## 里程碑状态

| 里程碑 | 状态 | 内容 |
|---|---|---|
| M0 脚手架 | 完成 | 包结构、领域模型、配置、价格表、tokenizer、SQLite schema、测试基础 |
| M1 采集层 | 完成 | 异步 hooks、代理与流式转发、JSONL/SQLite 导入、usage 归一化与估算、重试/循环、首次归因测试 |
| M2 归因与报告 | 完成 | 规则发现、会话/任务/模型/工具聚合、CLI、JSON/CSV/Markdown 导出、合成示例、CLI 端到端测试 |
| M3 可选增强 | 完成 | 零依赖本地 Dashboard、桌面悬浮窗（默认每 10 秒自动刷新）、带聚合快照与护栏的本地 Ollama/llama.cpp 摘要、采样、每日上限、自动降级 |
| M4 发布打磨 | 完成（v0.12.1） | README、示例配置 / SQLite 日志、截图、隐私/异常/边界测试、准确率核验与 `heuristic-v2` 校准、实时采集总开关、DSH 真实 usage（CNY）+ 工具 Schema 浪费与缓存结构参考模式、桌面手动启动入口（自动恢复同步）、悬浮窗会话选择器、边角吸附最小化与悬停展开、预算提醒、子代理费用汇总、工具优化榜表格与会话对比、人类可读金额两位小数显示、HUD“总览”窗口与按需浏览器 Dashboard；未发布到 PyPI |

后续可扩展方向：TypeScript / IDE 插件接入 `/api/report` 或本地 SQLite；更多价格表导入与重新计价；任务自动分类与上下文重要性（必须仍为可选、可解释、默认关闭）；本地价格刷新；Dashboard 上直接显示最近一次本地增强结果；企业级导出 / 多租户不在范围内。

---

## 已知限制与非目标

- 不是账单或财务对账系统；价格表静态，估算可能有偏差，最终以供应商账单为准。
- 默认 `heuristic-v2` tokenizer 仍是近似值：对本地 32K BPE 参考，英文约高估 6%–10%、工具 Schema 约高估 3.5%–4.6%、混合中文技术文本接近无偏，但纯中文补充样本约高估 29%；对其他模型系列（尤其 OpenAI cl100k/o200k）未实测。需要精确估算时显式启用 tiktoken 缓存、注入自定义 `TokenCounter`，或直接用供应商 usage；不要用估算值对账。
- 代理只捕获 OpenAI 兼容的 HTTP JSON / SSE 端点；不捕获嵌入、图像、语音、WebSocket，且不解析压缩的上游响应（捕获不到 usage 时保守处理，转发不受影响）。
- 自动“重试 / 循环”是确定性启发式，不读取供应商内部状态，也不理解语义级重复；可能产生假阳性 / 假阴性，报告均给出触发规则与上限口径。
- 工具归因费用为均分口径，不是每个工具调用真实的边际成本；未使用 schema 可节省估算按基础输入单价，不建模缓存折扣与实际行为变化。
- 本地小模型只提供摘要、异常解释、建议；不分类任务、不打上下文重要性分；自动会话结束触发仅在启用且由内置 proxy 进程或嵌入方传入 `EnrichmentService` 时生效，`import-log` 导入器不会自动调用模型。Dashboard 不内置手动 enrich 按钮，用 CLI。
- 实时 Dashboard 在每次请求时重新聚合并读取当前 SQLite；海量历史数据（数十万请求）尚未做分页、归档或增量物化，可能变慢。CSV `requests` 与 JSON 含全量明细；Dashboard 请求表只显示最近 100 条。
- 桌面悬浮窗依赖 Python 的 Tkinter 与可用图形桌面，当前只展示首屏核心指标，不包含规则发现全文、明细表或历史曲线；窗口位置每次启动回到右上角，不持久化；不支持点击穿透或系统托盘折叠。其只读刷新沿用报告聚合，因此在海量数据下同样可能随记录数增长而变慢。
- 实时采集总开关按数据库独立，不是机器级或用户级全局设置；暂停只影响新到达的实时 LLM 请求，显式导入不被阻断，已开始处理的请求仍会完成记录；运行中的 collector 由后台轮询同步，最长约 0.3 秒的生效延迟。Dashboard 只读显示暂停状态，切换入口在悬浮窗与 CLI。
- 数据库无加密、无多租户、无用户认证；默认监听 loopback，若覆盖绑定地址请自行承担网络边界风险。
- `demo` 中的内容、供应商名称与价格完全是合成演示，不代表真实产品价格或真实用户数据。

**明确非目标**：不做企业级多租户平台；不自动修改 Agent 配置、工具集或提示；不让模型在回答中附带自身 Token 统计；不默认实时调用小模型分析请求；不默认上传任何数据；不自动执行优化或部署。

---

## 项目结构

```text
agentcost-lens/
├─ README.md
├─ LICENSE
├─ pyproject.toml
├─ src/agentcost_lens/
│  ├─ models.py        领域模型、输入校验、元数据白名单
│  ├─ config.py        TOML / 环境变量配置
│  ├─ tokens.py        校准 heuristic-v2 / 旧版 v1 与可选显式 tiktoken
│  ├─ pricing.py       可配置价格表（Decimal 计算、未定价为 null）
│  ├─ attribution.py   usage 归一化、上下文/schema 分析、记录构建
│  ├─ protocol.py      OpenAI / Responses / Anthropic / Ollama 与 SSE 累积
│  ├─ collector.py     五个运行时 hooks、后台 SQLite 写线程、自监控/降级
│  ├─ proxy.py         标准库 OpenAI 兼容旁路代理
│  ├─ importers.py     JSONL、SQLite、Lens DB 导入
│  ├─ db.py            SQLite schema、事务、模式检测、自监控/增强存储
│  ├─ insights.py      纯规则可节省项
│  ├─ reports.py       聚合、终端 / Markdown / JSON / CSV 报告
│  ├─ dashboard.py     标准库本地只读 Dashboard（内嵌页面）
│  ├─ floating.py      置顶桌面悬浮窗（Tkinter，默认每 10 秒刷新，含采集开关）
│  ├─ dsh_usage.py     DSH 真实 usage 计价、工具 Schema 归因、元数据转记录与幂等导入
│  ├─ budget.py        本地日/月预算与提醒级别（80% / 100%）
│  ├─ comparison.py    两个会话的 before/after 指标对比（含子代理）
│  ├─ enrich.py        可选本地 Ollama / llama.cpp 摘要与护栏
│  ├─ cli.py           argparse CLI（python -m agentcost_lens 入口）
│  ├─ data/            包内合成示例 JSONL / 示例价格
│  └─ __main__.py
├─ examples/
│  ├─ session.jsonl / example_session.jsonl   11 条合成会话
│  ├─ prices.toml / example_prices.toml       合成演示价格（非实时）
│  ├─ app_logs.sqlite3                        SQLite logs 表示例
│  └─ config.toml                             完整配置模板
├─ prices/deepseek-cn.toml                    真实模式 CNY 价格/币种元数据（DSH usage 插件费率）
├─ scripts/generate_examples.py               可复现生成示例 JSONL / SQLite
├─ scripts/verify_accuracy.py                 与本地真实 BPE 对照的准确率核验脚本
├─ scripts/accuracy_corpus.json               冻结的中文 / 补充核验语料（不随 README 变化）
├─ scripts/dsh_usage_bridge.mjs               从 DSH zstd 会话日志只导出 usage 元数据的 Node 桥
├─ scripts/import_dsh_usage.py                真实 DSH usage → CNY 账本的同步/一次性导入脚本
├─ scripts/open_hud.pyw                      桌面快捷方式使用的 HUD 手动启动 / 单实例唤起器
├─ docs/agentcost-lens.ico                    桌面快捷方式图标（从 HUD 品牌图标生成）
├─ docs/dashboard.png, docs/dashboard-findings.png, docs/floating-widget.png, docs/floating-widget-paused.png, docs/dsh-real-hud.png
├─ docs/hud-minimized-pill.png, docs/hud-minimized-bar.png  最小化胶囊与悬停展开小条实测截图
├─ docs/hud-tool-leaderboard.png              工具优化排行榜表格与计算口径截图（Top 15）
├─ docs/guide.md                              本文：完整使用与口径说明（从首页 README 迁出）
├─ docs/accuracy-report.md                    完整准确率核验报告、方法与限制
├─ docs/dsh-real-mode.md                      DSH 真实 usage 模式方法、实测核对、隐私与边界
└─ tests/                                     12 个 unittest 文件，共 120 个测试
```

---

## 许可证

MIT。见 [LICENSE](../LICENSE)。
