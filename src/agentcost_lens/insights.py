"""Pure rule-based findings. No generative model is involved."""

from __future__ import annotations

from typing import Any, Mapping


def _pct(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value) * 100:.1f}%"


def _money(value: Any, currency: str) -> str:
    if value is None:
        return "未定价"
    number = float(value)
    if currency.upper() == "USD":
        if abs(number) >= 1:
            return f"${number:,.2f}"
        if abs(number) >= 0.01:
            return f"${number:,.4f}"
        if abs(number) >= 0.000001:
            return f"${number:.6f}"
        return f"${number:.8f}"
    if currency.upper() in {"CNY", "RMB"}:
        return f"¥{number:,.2f}"
    return f"{number:,.2f} {currency}"


def build_findings(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    totals = report.get("totals", {})
    tools = report.get("tools", [])
    currency = str(report.get("currency", "USD"))
    findings: list[dict[str, Any]] = []

    unused_tokens = int(totals.get("unused_tool_schema_tokens", 0) or 0)
    if unused_tokens > 0:
        unused_tools = sorted(
            [tool for tool in tools if int(tool.get("unused_schema_tokens", 0) or 0) > 0],
            key=lambda tool: (-int(tool.get("unused_schema_tokens", 0)), str(tool.get("tool_name", ""))),
        )
        top = [
            {"tool": str(tool["tool_name"]), "unused_schema_tokens": int(tool["unused_schema_tokens"])}
            for tool in unused_tools[:3]
        ]
        priced_tokens = int(totals.get("priced_unused_schema_tokens", 0) or 0)
        unpriced_tokens = int(totals.get("unpriced_unused_schema_tokens", 0) or 0)
        savings_cost = (
            totals.get("unused_schema_cost_estimate") if priced_tokens > 0 else None
        )
        cache_adjusted_savings = (
            totals.get("unused_schema_cost_cache_adjusted") if priced_tokens > 0 else None
        )
        top_text = "、".join(f"{item['tool']}（{item['unused_schema_tokens']:,}）" for item in top)
        if savings_cost is None:
            cost_text = ""
        elif float(savings_cost) > float(totals.get("estimated_cost", 0) or 0) > 0:
            cost_text = (
                f"；未计缓存理论上限约 {_money(savings_cost, currency)}"
                "（高于当前估算总费用，不能当作实际可节省额）"
            )
        else:
            cost_text = f"；按基础输入单价上限估算约 {_money(savings_cost, currency)}"
        if cache_adjusted_savings is not None:
            cost_text += (
                f"；按当前缓存结构参考约 {_money(cache_adjusted_savings, currency)}"
                "（缓存被移除后的真实行为未知，非承诺值）"
            )
        detail = (
            f"注入但未调用的工具 schema 共 {unused_tokens:,} Token，占全部输入 Token 的 "
            f"{_pct(totals.get('context_waste_rate'))}，占已注入 schema 的 "
            f"{_pct(totals.get('unused_schema_token_share'))}{cost_text}。"
            f"最大来源：{top_text or '—'}。"
        )
        if unpriced_tokens > 0:
            detail += f" 另有 {unpriced_tokens:,} Token 因模型未定价而未计费用。"
        findings.append(
            {
                "id": "unused_tool_schemas",
                "severity": "actionable",
                "title": (
                    f"未使用工具 Schema 占输入 Token 的 {_pct(totals.get('context_waste_rate'))}"
                    f"：可减少 {unused_tokens:,} Token 的重复注入"
                ),
                "detail": detail,
                "recommendation": (
                    "对未调用工具的请求按需注入或延迟加载 schema，然后重新采集同一任务复测。"
                    "本版本只报告，不会自动修改 Agent 配置或裁剪工具。"
                ),
                "savings_tokens": unused_tokens,
                "savings_cost_estimate": float(savings_cost) if savings_cost is not None else None,
                "savings_cost_reference": (
                    float(cache_adjusted_savings) if cache_adjusted_savings is not None else None
                ),
                "evidence": {
                    "unused_tool_schema_tokens": unused_tokens,
                    "total_input_tokens": int(totals.get("total_input_tokens", 0) or 0),
                    "context_waste_rate": totals.get("context_waste_rate"),
                    "unused_schema_token_share": totals.get("unused_schema_token_share"),
                    "priced_unused_schema_tokens": priced_tokens,
                    "unpriced_unused_schema_tokens": unpriced_tokens,
                    "top_tools": top,
                    "cache_adjusted_savings_cost_estimate": (
                        float(cache_adjusted_savings) if cache_adjusted_savings is not None else None
                    ),
                    "cost_basis": (
                        "upper bound: unused schema tokens × base input rate per model (cache discount not modeled); "
                        "reference: unused schema tokens × input-side cost / total input tokens under actual cache mix"
                    ),
                },
            }
        )

    budget = report.get("budget") or {}
    if isinstance(budget, Mapping) and budget.get("state") in {"warning", "over"}:
        alerts = [alert for alert in budget.get("alerts", []) if isinstance(alert, Mapping)]
        pieces: list[str] = []
        labels = {"daily": "今日预算", "monthly": "本月预算"}
        for alert in alerts:
            label = labels.get(str(alert.get("period")), str(alert.get("period")))
            spent = _money(alert.get("spent"), currency)
            limit = _money(alert.get("limit"), currency)
            pieces.append(f"{label}已用 {spent} / {limit}（{_pct(alert.get('ratio'))}）")
        over = budget.get("state") == "over"
        findings.append(
            {
                "id": "budget_alert",
                "severity": "warning",
                "title": "预算提醒：" + "；".join(pieces),
                "detail": (
                    "预算使用情况按本机本地日 / 月统计当前数据库的全部记录（不受会话筛选影响）；"
                    "达到 80% 提示、超过 100% 标记超支。这是本地估算提醒，不会阻止或限制供应商调用。"
                ),
                "recommendation": (
                    "核对当前预算与模型价格；可切换较便宜的模型、减少不必要上下文，或在悬浮窗点击预算行调整限额。"
                ),
                "savings_tokens": None,
                "savings_cost_estimate": None,
                "evidence": {"budget_state": "over" if over else "warning", "alerts": alerts},
            }
        )

    flagged = int(totals.get("retry_loop_requests", 0) or 0)
    if flagged > 0:
        flagged_cost = float(totals.get("retry_loop_cost", 0.0) or 0.0)
        cost_known = int(totals.get("priced_retry_loop_requests", 0) or 0) > 0
        cost_text = (
            f"，涉及已定价费用 {_money(flagged_cost, currency)}"
            f"（占已定价费用 {_pct(totals.get('retry_loop_cost_share'))}）"
            if cost_known
            else ""
        )
        detail = (
            f"确定性规则标记了 {flagged} 个重试/循环请求（重试 {int(totals.get('retry_requests', 0) or 0)}，"
            f"循环 {int(totals.get('loop_requests', 0) or 0)}，重叠只计一次）{cost_text}。"
            "重试按相同请求指纹在时间窗内再次出现识别；循环按同工具、同参数哈希重复达到阈值识别。"
        )
        findings.append(
            {
                "id": "retry_and_loops",
                "severity": "actionable" if flagged_cost > 0 else "warning",
                "title": f"重试/循环命中 {flagged} 次请求" + (f"，涉及费用 {_money(flagged_cost, currency)}" if flagged_cost > 0 else ""),
                "detail": detail,
                "recommendation": (
                    "检查相同请求指纹与参数哈希对应的重试原因和工具返回；把工具失败与重复请求分开处理，"
                    "再复测同任务。费用口径是命中请求的估算费用，不等同于全部可节省金额。"
                ),
                "savings_tokens": None,
                "savings_cost_estimate": flagged_cost if flagged_cost > 0 and cost_known else None,
                "evidence": {
                    "retry_loop_requests": flagged,
                    "retry_requests": int(totals.get("retry_requests", 0) or 0),
                    "loop_requests": int(totals.get("loop_requests", 0) or 0),
                    "retry_loop_cost": flagged_cost,
                    "loop_calls": int(totals.get("loop_calls", 0) or 0),
                    "cost_basis": "estimated cost of flagged requests; upper bound, not guaranteed savings",
                },
            }
        )

    failed_calls = int(totals.get("failed_tool_calls", 0) or 0)
    if failed_calls > 0:
        failing = sorted(
            [tool for tool in tools if int(tool.get("failed_calls", 0) or 0) > 0],
            key=lambda tool: (-int(tool.get("failed_calls", 0)), str(tool.get("tool_name", ""))),
        )
        top_text = "、".join(f"{tool['tool_name']}（{tool['failed_calls']}）" for tool in failing[:3])
        findings.append(
            {
                "id": "tool_failures",
                "severity": "warning",
                "title": f"工具调用失败 {failed_calls} 次",
                "detail": f"失败工具：{top_text or '—'}。失败结果会在下一轮上下文中重放，可能诱发重试。",
                "recommendation": "按工具检查 error_class；在失败时返回可操作的错误摘要，避免把完整错误栈反复送回模型。",
                "savings_tokens": None,
                "savings_cost_estimate": None,
                "evidence": {"failed_tool_calls": failed_calls, "tools": top_text},
            }
        )

    estimated_requests = int(totals.get("estimated_usage_requests", 0) or 0)
    if estimated_requests > 0:
        share = (
            estimated_requests / int(totals.get("requests", 0) or 1)
            if int(totals.get("requests", 0) or 0) > 0
            else None
        )
        findings.append(
            {
                "id": "estimated_usage",
                "severity": "warning",
                "title": f"{estimated_requests} 个请求缺少 usage，Token 为本地估算值",
                "detail": (
                    f"估算请求占全部请求的 {_pct(share)}。估算来自 {report.get('tokenizer', 'local tokenizer')}，"
                    "只用于趋势和归因，不应作为账单或精确计费依据。"
                ),
                "recommendation": "检查上游是否返回 usage；流式调用可让客户端启用 include_usage，再由代理解析。",
                "savings_tokens": None,
                "savings_cost_estimate": None,
                "evidence": {"estimated_usage_requests": estimated_requests},
            }
        )

    unpriced = int(totals.get("unpriced_requests", 0) or 0)
    if unpriced > 0:
        models = sorted(
            {str(model.get("model")) for model in report.get("models", []) if int(model.get("unpriced_requests", 0) or 0) > 0}
        )
        findings.append(
            {
                "id": "unpriced_requests",
                "severity": "warning",
                "title": f"{unpriced} 个请求未匹配价格表，费用未计入",
                "detail": "未定价模型：" + ("、".join(models) if models else "—") + "。未知模型不会被当成 $0。",
                "recommendation": "在价格表 TOML 中补充这些模型的 input/output/cache 单价，再用它重新导入或采集；费用是估算而非账单。",
                "savings_tokens": None,
                "savings_cost_estimate": None,
                "evidence": {"unpriced_requests": unpriced, "models": models},
            }
        )

    monitor = report.get("self_monitor", {})
    if monitor.get("capture_enabled") is False:
        findings.append(
            {
                "id": "capture_paused",
                "severity": "warning",
                "title": "实时采集开关已关闭，当前仅展示历史数据",
                "detail": (
                    "新到达的 LLM 请求不会进入统计，但代理与运行时 hooks 仍正常转发 / 执行，"
                    "不会阻塞宿主请求。已有记录、导入、报告与 Dashboard 仍可查看；已开始处理的请求会正常完成记录。"
                ),
                "recommendation": (
                    "需要重新采集时，在悬浮窗点击“采集”开关，或运行 `agentcost switch on` / "
                    "`agentcost float` 再点开关；关闭期间不会调用本地小模型增强。"
                ),
                "savings_tokens": None,
                "savings_cost_estimate": None,
                "evidence": {"capture_enabled": False},
            }
        )
    if monitor.get("degraded"):
        findings.append(
            {
                "id": "degraded_rule_mode",
                "severity": "warning",
                "title": "插件已自动降级为纯规则模式",
                "detail": f"{monitor.get('degrade_reason') or '阈值已超过'}。可选本地小模型增强已禁用，采集与规则归因继续运行。",
                "recommendation": "检查自监控指标；确认 0 额外 API Token 和低开销后，可显式清理降级状态再观察。",
                "savings_tokens": None,
                "savings_cost_estimate": None,
                "evidence": {"metric": monitor.get("degrade_metric"), "reason": monitor.get("degrade_reason")},
            }
        )

    dropped = int(monitor.get("dropped_events", 0) or 0)
    if dropped > 0:
        findings.append(
            {
                "id": "dropped_events",
                "severity": "warning",
                "title": f"采集队列丢弃了 {dropped} 个事件",
                "detail": "为保证不阻塞主流程，队列满时事件会被丢弃并计数；这些请求没有进入当前报告，实际用量可能更高。",
                "recommendation": "检查 SQLite 写入延迟、磁盘状态和队列大小；不要通过阻塞请求线程来消除丢弃。",
                "savings_tokens": None,
                "savings_cost_estimate": None,
                "evidence": {"dropped_events": dropped},
            }
        )

    if int(totals.get("total_input_tokens", 0) or 0) > 0 and int(totals.get("context_total", 0) or 0) == 0:
        findings.append(
            {
                "id": "context_not_collected",
                "severity": "info",
                "title": "仅采集了真实 usage，未采集工具 Schema 与上下文构成",
                "detail": (
                    "当前记录包含实测输入 / 输出 / 缓存 Token 与费用，因此不会计算或猜测未使用工具 Schema、"
                    "上下文浪费率及可节省上限；这些维度显示“未采集”是数据边界，不代表没有浪费。"
                ),
                "recommendation": (
                    "真实 usage 模式用于准确看已发生费用；如需上下文浪费分析，请使用代理 / hooks 采集完整请求，"
                    "或保留 usage-only 模式并仅参考用量与费用。"
                ),
                "savings_tokens": None,
                "savings_cost_estimate": None,
                "evidence": {"usage_only_or_missing_context": True},
            }
        )

    if not findings:
        findings.append(
            {
                "id": "no_quantified_savings",
                "severity": "info",
                "title": "当前样本未发现可量化的工具 Schema 浪费或重试/循环",
                "detail": "这不代表没有优化空间：未注入工具、缺少 usage、上下文标记不完整或样本太小都可能让规则无法给出结论。",
                "recommendation": "继续采集更多会话；可显式标记 memory/retrieved 上下文并保证 usage 可读，以提升归因覆盖率。",
                "savings_tokens": None,
                "savings_cost_estimate": None,
                "evidence": {"requests": int(totals.get("requests", 0) or 0)},
            }
        )
    return findings
