# AgentCost Lens

**本地优先的 Agent Token 成本与上下文浪费观察工具（早期原型）**

> v0.13.1 · Python 3.11+ · MIT
>
> 主要在当前 Windows 11 + DeepSeek Harness（DSH）环境自用验证。其他 Agent 框架、操作系统、供应商计费口径和真实账单尚未充分验证。这里的金额与归因是本地观测/估算，不是供应商官方结论。

AgentCost Lens 通过旁路采集或导入，将请求用量、模型、会话、工具 Schema 与费用估算汇总到本地 SQLite，并提供 CLI、只读 Web Dashboard 和桌面悬浮窗。它关注三个问题：Token 与费用花在哪里、注入了多少工具 Schema 及其中多少未被调用、缓存/重试/本地推理各占多少。

![AgentCost Lens local Dashboard](docs/dashboard.png)

> 截图使用内置合成示例数据。当前版本与完整口径见文末文档。

## 当前可做的事

- **导入与采集**：支持 JSONL 日志、通用 SQLite 日志、OpenAI 兼容代理和 Python 运行时 hooks；在测试中使用合成或模拟数据覆盖。DSH 另有专用的 usage 会话导入模式。
- **报告与 Dashboard**：CLI、Markdown、JSON、CSV，以及只读的本地 Web Dashboard；按会话、任务、模型、工具和请求明细汇总。
- **DSH usage 模式**：从本机 DSH 会话日志读取 usage、按 DeepSeek CNY 峰谷规则估算费用，并分析工具 Schema 注入与未用情况。曾与本机 `usage-ledger` 做有限时点对照，但这不等于官方账单验证。
- **桌面 HUD**：置顶、默认每 10 秒刷新，可切换会话、查看工具榜、设置日/月预算提醒和查看成本对比。支持最小化后在鼠标悬停时展开小条。
- **会话标题**：从 DSH 工作区的 `session/title` 事件读取会话标题；切换会话菜单、HUD 顶部范围文字和“总数据总览”大表优先显示标题，只有标题缺失时才回退到短会话 ID。标题可能由首个提示截断或由 DSH 生成，会保存在本地 `session_titles` 表用于识别；不保存完整提示。
- **总览窗口开关**：在 HUD 费用行点击“总览”，会直接打开 HUD 内的“总数据总览”窗口，显示全部会话的汇总卡片与按会话明细大表（不跟随 HUD 的当前会话筛选）。窗口内另有“浏览器打开完整 Dashboard”按钮：启动本地只读 Dashboard 服务并尝试在浏览器打开；无论是否成功，地址都会复制到剪贴板。关闭总览窗口或 HUD 会停止该服务。
- **费用与预算**：人类可读金额保留两位小数；数据库、JSON、CSV 保存完整精度。预算和提醒仅基于本地估算，不会限制或中断供应商调用。

## 快速开始

```powershell
git clone https://github.com/Ra1denF/agentcost-lens.git
cd agentcost-lens
$env:PYTHONPATH = "src"

# 导入合成示例并启动悬浮窗
python -m agentcost_lens demo --out-dir .agentcost-out
python -m agentcost_lens floating --db .agentcost-out/demo.sqlite3 --prices examples/prices.toml
```

Bash / macOS / Linux 下可把环境变量写为一行：`PYTHONPATH=src python3 -m agentcost_lens demo --out-dir .agentcost-out`。缺少 Tk 或图形桌面时，悬浮窗命令会给出明确错误并退出。

本仓库当前主要在 `PYTHONPATH=src` 的源码模式下运行和验收；标准打包安装流程（`pip install -e .`、发布到 PyPI）尚未完成完整验收。

## 验证状态（请保守解读）

- 本机有 **120 个自动化测试通过**（Windows 11、Python 3.11）；多数测试使用合成/模拟数据、临时 SQLite 和本地 loopback 服务，不代表独立安全审计或生产环境验证。
- DSH 的金额、工具 Schema 和 HUD 数值只在本机历史样本上核对过；DSH 版本、价格表、tokenizer 或使用方式变化后需要重新核对。库内缓存、上下文分类和费用仍可能不完整或有偏差。
- 工具 Schema 的 `heuristic-v2` 只对照过本地 32K BPE 参考语料；对供应商官方 tokenizer 和其他模型的表现未验证。“参考可省 / 未计缓存上限”都是带假设的估算，未做实际移除工具 Schema 的 A/B 验证，不能当作可保证的节省。
- 子代理汇总目前只有合成 `lead → child → grandchild` 测试，本地历史中尚未观察到真实子代理会话。
- 其他 Agent、macOS/Linux、更多供应商计价、长期运行与大规模数据性能尚未系统验证。未做独立隐私/安全审计；默认不保存 prompt、response 和工具参数原文，但本地数据库文件本身未加密。

未验证过的能力先保留意见；具体证据、口径和边界见下面的详细文档。

## 文档

- [完整使用与口径说明](docs/guide.md)（原首页详细内容，含历史验收记录和大量细节）
- [DSH 真实 usage 模式](docs/dsh-real-mode.md)
- [估算准确率核验报告](docs/accuracy-report.md)
- 截图：[Dashboard](docs/dashboard.png)、[真实 DSH HUD](docs/dsh-real-hud.png)、[总数据总览窗口](docs/hud-overview-window.png)、[工具优化排行榜](docs/hud-tool-leaderboard.png)、[最小化胶囊](docs/hud-minimized-pill.png)

## 仓库结构

```text
src/agentcost_lens/   CLI、导入器、报告、Dashboard、HUD 与 DSH 适配
scripts/              DSH usage bridge、导入/同步及桌面启动脚本
tests/                120 个 unittest（合成/模拟数据为主）
docs/                 详细说明、真实模式笔记、核验报告与截图
examples/             合成日志、示例价格与配置
```

## 许可证与状态

MIT License，见 [LICENSE](LICENSE)。

这是一个仍在演进的本地原型：接口、报告字段和 HUD 行为可能调整。欢迎通过 [Issues](https://github.com/Ra1denF/agentcost-lens/issues) 反馈问题或修正口径；在用于财务、合规或生产决策前，请以供应商官方账单、独立核验结果和你的实际环境测试为准。
