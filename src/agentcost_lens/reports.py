"""Deterministic aggregation and human/machine-readable reports."""

from __future__ import annotations

import csv
import io
import json
import unicodedata
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterable, Mapping, Sequence

from .budget import compute_budget
from .db import Database
from .insights import build_findings
from .models import RequestRecord, now_iso
from .pricing import PriceTable
from .tokens import get_tokenizer

REPORT_SCHEMA = "agentcost-lens.report.v1"
_MILLION = Decimal(1_000_000)
_Q12 = Decimal("0.000000000001")
_CALL_OK = {"succeeded", "requested", "running"}

REPORT_NOTES = [
    "input_tokens 是未缓存输入；总输入 Token = input_tokens + cache_read_tokens + cache_write_tokens。",
    "cache_read_share = 缓存读取 / 全部 Token；cache_hit_rate = 缓存读取 / 总输入 Token。",
    "聚合的上下文/Schema 指标只计入 total_input_tokens > 0 的请求；无 usage 的错误/未完成请求仍计入请求数、延迟、重试与循环，但不会虚增 Schema 浪费或上下文覆盖率。",
    "tool_schema_tokens 与 context_breakdown 均由本地 tokenizer 确定性估算，始终是估算值，不来自模型自报。",
    "上下文浪费率 context_waste_rate = 注入但未调用工具 Schema Token / 总输入 Token；未使用 Schema 占比 = 未使用 / 已注入 Schema。",
    "工具费用 allocated_cost = 调用该工具的请求估算费用，在该请求所有不同被调工具间均分；是归因口径，不是边际成本，也不与未用 Schema 可节省估算相加。",
    "未用 Schema 可节省估算 = 未用 Schema Token × 该模型基础输入单价；未考虑缓存折扣和实际调用差异，属于优化上限提示。",
    "重试/循环费用口径为被规则标记请求的估算费用；重试基于同会话同请求指纹的时间窗重现，循环基于同工具同参数哈希重复达到阈值。",
    "实际 API Token 额外开销为 0；plugin_overhead_tokens 仅统计插件自身可选本地小模型的 Token，默认关闭时恒为 0。",
    "默认只存长度、Token、哈希和规则派生元数据；不保存 prompt、response、工具参数或工具返回原文。",
]


def _ratio(numerator: float | int, denominator: float | int) -> float | None:
    if not denominator:
        return None
    return float(numerator) / float(denominator)


def _new_group() -> dict[str, Any]:
    return {
        "requests": 0,
        "ok_requests": 0,
        "error_requests": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
        "tool_schema_tokens": 0,
        "unused_tool_schema_tokens": 0,
        "called_tool_schema_tokens": 0,
        "tool_result_tokens": 0,
        "total_input_tokens": 0,
        "total_tokens": 0,
        "priced_requests": 0,
        "unpriced_requests": 0,
        "estimated_usage_requests": 0,
        "measured_usage_requests": 0,
        "retry_requests": 0,
        "loop_requests": 0,
        "retry_loop_requests": 0,
        "priced_retry_loop_requests": 0,
        "tool_calls": 0,
        "failed_tool_calls": 0,
        "loop_calls": 0,
        "latency_ms_sum": 0.0,
        "latency_count": 0,
        "local_compute_seconds": 0.0,
        "context_system": 0,
        "context_tools": 0,
        "context_history": 0,
        "context_memory": 0,
        "context_retrieved": 0,
        "context_total": 0,
        "_estimated_cost": Decimal(0),
        "_retry_loop_cost": Decimal(0),
    }


def _add_group(group: dict[str, Any], record: RequestRecord) -> None:
    group["requests"] += 1
    if record.status == "ok":
        group["ok_requests"] += 1
    else:
        group["error_requests"] += 1
    group["input_tokens"] += record.input_tokens
    group["output_tokens"] += record.output_tokens
    group["cache_read_tokens"] += record.cache_read_tokens
    group["cache_write_tokens"] += record.cache_write_tokens
    group["reasoning_tokens"] += record.reasoning_tokens
    has_context_usage = record.total_input_tokens > 0
    if has_context_usage:
        group["tool_schema_tokens"] += record.tool_schema_tokens
        group["unused_tool_schema_tokens"] += record.unused_tool_schema_tokens
        group["called_tool_schema_tokens"] += record.called_tool_schema_tokens
    group["tool_result_tokens"] += record.tool_result_tokens
    group["total_input_tokens"] += record.total_input_tokens
    group["total_tokens"] += record.total_tokens
    if record.estimated_cost is None:
        group["unpriced_requests"] += 1
    else:
        group["priced_requests"] += 1
        cost = Decimal(str(record.estimated_cost))
        group["_estimated_cost"] += cost
        flagged = bool(record.is_retry or record.is_loop)
        if flagged:
            group["priced_retry_loop_requests"] += 1
            group["_retry_loop_cost"] += cost
    if record.is_estimated:
        group["estimated_usage_requests"] += 1
    else:
        group["measured_usage_requests"] += 1
    if record.is_retry:
        group["retry_requests"] += 1
    if record.is_loop:
        group["loop_requests"] += 1
    if record.is_retry or record.is_loop:
        group["retry_loop_requests"] += 1
    group["tool_calls"] += len(record.tool_calls)
    for call in record.tool_calls:
        if call.status not in _CALL_OK:
            group["failed_tool_calls"] += 1
        if call.is_loop:
            group["loop_calls"] += 1
    if record.latency_ms is not None:
        group["latency_ms_sum"] += record.latency_ms
        group["latency_count"] += 1
    if record.local_compute_seconds is not None:
        group["local_compute_seconds"] += record.local_compute_seconds
    if has_context_usage:
        breakdown = record.context_breakdown
        group["context_system"] += breakdown.system
        group["context_tools"] += breakdown.tools
        group["context_history"] += breakdown.history
        group["context_memory"] += breakdown.memory
        group["context_retrieved"] += breakdown.retrieved
        group["context_total"] += breakdown.total()


def _record_input_rate(record: RequestRecord, price_table: PriceTable) -> Decimal | None:
    """Time-of-day aware input rate for a record, falling back to the price table."""

    raw = (record.metadata or {}).get("input_rate_per_million")
    if raw is not None and not isinstance(raw, bool):
        try:
            rate = Decimal(str(raw))
        except Exception:
            rate = None
        if rate is not None and rate.is_finite() and rate >= 0:
            return rate
    return price_table.input_rate(record.model)


def _record_cache_adjusted_input_rate(record: RequestRecord) -> Decimal | None:
    """Input rate under the call's observed cache mix, when supplied by an import."""

    raw = (record.metadata or {}).get("cache_adjusted_input_rate_per_million")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        rate = Decimal(str(raw))
    except Exception:
        return None
    return rate if rate.is_finite() and rate >= 0 else None


def _finalize_group(group: dict[str, Any]) -> dict[str, Any]:
    g = dict(group)
    estimated = g.pop("_estimated_cost")
    retry_cost = g.pop("_retry_loop_cost")
    g["estimated_cost"] = float(estimated.quantize(_Q12, rounding=ROUND_HALF_UP))
    g["retry_loop_cost"] = float(retry_cost.quantize(_Q12, rounding=ROUND_HALF_UP))
    total_input = g["total_input_tokens"]
    total_tokens = g["total_tokens"]
    total_schema = g["tool_schema_tokens"]
    g["cache_read_share"] = _ratio(g["cache_read_tokens"], total_tokens)
    g["cache_hit_rate"] = _ratio(g["cache_read_tokens"], total_input)
    g["tool_schema_token_share"] = _ratio(total_schema, total_input)
    g["unused_schema_token_share"] = _ratio(g["unused_tool_schema_tokens"], total_schema)
    g["context_waste_rate"] = _ratio(g["unused_tool_schema_tokens"], total_input)
    g["retry_loop_cost_share"] = (
        _ratio(g["retry_loop_cost"], g["estimated_cost"]) if g["estimated_cost"] > 0 else None
    )
    g["priced_coverage"] = _ratio(g["priced_requests"], g["requests"])
    g["estimated_usage_share"] = _ratio(g["estimated_usage_requests"], g["requests"])
    g["latency_ms_avg"] = (
        g["latency_ms_sum"] / g["latency_count"] if g["latency_count"] else None
    )
    g["context_coverage"] = _ratio(g["context_total"], total_input)
    return g


def _new_tool(name: str) -> dict[str, Any]:
    return {
        "tool_name": name,
        "injections": 0,
        "called_injections": 0,
        "unused_injections": 0,
        "calls": 0,
        "failed_calls": 0,
        "loop_calls": 0,
        "called_requests": 0,
        "schema_tokens_injected": 0,
        "used_schema_tokens": 0,
        "unused_schema_tokens": 0,
        "cache_adjusted_unused_schema_tokens": 0,
        "priced_unused_schema_tokens": 0,
        "unpriced_unused_schema_tokens": 0,
        "result_tokens": 0,
        "_schema_cost": Decimal(0),
        "_schema_cache_cost": Decimal(0),
        "_alloc_cost": Decimal(0),
        "_alloc_input": Decimal(0),
        "_alloc_output": Decimal(0),
        "_alloc_cache_read": Decimal(0),
        "_alloc_cache_write": Decimal(0),
        "_alloc_reasoning": Decimal(0),
        "_alloc_total": Decimal(0),
        "_latency_sum": 0.0,
        "_latency_count": 0,
    }


def _finalize_tool(tool: dict[str, Any]) -> dict[str, Any]:
    t = dict(tool)
    schema_cost = t.pop("_schema_cost")
    schema_cache_cost = t.pop("_schema_cache_cost")
    alloc_cost = t.pop("_alloc_cost")
    alloc_input = t.pop("_alloc_input")
    alloc_output = t.pop("_alloc_output")
    alloc_cache_read = t.pop("_alloc_cache_read")
    alloc_cache_write = t.pop("_alloc_cache_write")
    alloc_reasoning = t.pop("_alloc_reasoning")
    alloc_total = t.pop("_alloc_total")
    latency_sum = t.pop("_latency_sum")
    latency_count = t.pop("_latency_count")
    if t["unused_schema_tokens"] == 0:
        t["unused_schema_cost_estimate"] = 0.0
    elif t["priced_unused_schema_tokens"] > 0:
        t["unused_schema_cost_estimate"] = float(schema_cost.quantize(_Q12, rounding=ROUND_HALF_UP))
    else:
        t["unused_schema_cost_estimate"] = None
    if t["unused_schema_tokens"] == 0:
        t["unused_schema_cost_cache_adjusted"] = 0.0
    elif t["cache_adjusted_unused_schema_tokens"] > 0:
        t["unused_schema_cost_cache_adjusted"] = float(schema_cache_cost.quantize(_Q12, rounding=ROUND_HALF_UP))
    else:
        t["unused_schema_cost_cache_adjusted"] = None
    t["unused_schema_share"] = _ratio(t["unused_schema_tokens"], t["schema_tokens_injected"])
    t["allocated_input_tokens"] = float(alloc_input.quantize(_Q12, rounding=ROUND_HALF_UP))
    t["allocated_output_tokens"] = float(alloc_output.quantize(_Q12, rounding=ROUND_HALF_UP))
    t["allocated_cache_read_tokens"] = float(alloc_cache_read.quantize(_Q12, rounding=ROUND_HALF_UP))
    t["allocated_cache_write_tokens"] = float(alloc_cache_write.quantize(_Q12, rounding=ROUND_HALF_UP))
    t["allocated_reasoning_tokens"] = float(alloc_reasoning.quantize(_Q12, rounding=ROUND_HALF_UP))
    t["allocated_total_tokens"] = float(alloc_total.quantize(_Q12, rounding=ROUND_HALF_UP))
    t["allocated_cost"] = float(alloc_cost.quantize(_Q12, rounding=ROUND_HALF_UP))
    t["avg_tool_latency_ms"] = latency_sum / latency_count if latency_count else None
    return t


def _aggregate_records(
    records: Sequence[RequestRecord],
    price_table: PriceTable,
    session_meta: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    total_group = _new_group()
    sessions: dict[str, dict[str, Any]] = {}
    tasks: dict[str, dict[str, Any]] = {}
    models: dict[str, dict[str, Any]] = {}
    tools: dict[str, dict[str, Any]] = {}
    total_tool_alloc = Decimal(0)
    total_no_tool = Decimal(0)
    total_tool_requests = 0
    total_no_tool_requests = 0

    for record in records:
        _add_group(total_group, record)
        _add_group(sessions.setdefault(record.session_id, _new_group()), record)
        _add_group(tasks.setdefault(record.task_id, _new_group()), record)
        _add_group(models.setdefault(record.model, _new_group()), record)
        cost = Decimal(str(record.estimated_cost)) if record.estimated_cost is not None else Decimal(0)
        input_rate = _record_input_rate(record, price_table)
        cache_adjusted_input_rate = _record_cache_adjusted_input_rate(record)
        called_names = {call.name for call in record.tool_calls}
        # Error/unanswered calls with no recorded input usage did not consume a
        # prompt; counting their injected schemas as waste would overstate savings.
        context_definitions = record.tools if record.total_input_tokens > 0 else []
        for definition in context_definitions:
            tool = tools.setdefault(definition.name, _new_tool(definition.name))
            tool["injections"] += 1
            tool["schema_tokens_injected"] += definition.schema_tokens
            if definition.name in called_names:
                tool["called_injections"] += 1
                tool["used_schema_tokens"] += definition.schema_tokens
            else:
                tool["unused_injections"] += 1
                tool["unused_schema_tokens"] += definition.schema_tokens
                if input_rate is not None:
                    tool["priced_unused_schema_tokens"] += definition.schema_tokens
                    tool["_schema_cost"] += Decimal(definition.schema_tokens) * input_rate / _MILLION
                else:
                    tool["unpriced_unused_schema_tokens"] += definition.schema_tokens
                if cache_adjusted_input_rate is not None:
                    tool["cache_adjusted_unused_schema_tokens"] += definition.schema_tokens
                    tool["_schema_cache_cost"] += (
                        Decimal(definition.schema_tokens) * cache_adjusted_input_rate / _MILLION
                    )
        for call in record.tool_calls:
            tool = tools.setdefault(call.name, _new_tool(call.name))
            tool["calls"] += 1
            if call.status not in _CALL_OK:
                tool["failed_calls"] += 1
            if call.is_loop:
                tool["loop_calls"] += 1
            tool["result_tokens"] += call.result_tokens
            if call.latency_ms is not None:
                tool["_latency_sum"] += call.latency_ms
                tool["_latency_count"] += 1
        if called_names:
            total_tool_requests += 1
            total_tool_alloc += cost
            weight = Decimal(len(called_names))
            for name in called_names:
                tool = tools.setdefault(name, _new_tool(name))
                tool["called_requests"] += 1
                tool["_alloc_cost"] += cost / weight
                tool["_alloc_input"] += Decimal(record.input_tokens) / weight
                tool["_alloc_output"] += Decimal(record.output_tokens) / weight
                tool["_alloc_cache_read"] += Decimal(record.cache_read_tokens) / weight
                tool["_alloc_cache_write"] += Decimal(record.cache_write_tokens) / weight
                tool["_alloc_reasoning"] += Decimal(record.reasoning_tokens) / weight
                tool["_alloc_total"] += Decimal(record.total_tokens) / weight
        else:
            total_no_tool_requests += 1
            total_no_tool += cost

    tool_rows = [_finalize_tool(tool) for tool in tools.values()]
    tool_rows.sort(
        key=lambda t: (
            -int(t["unused_schema_tokens"]),
            -float(t["allocated_cost"]),
            str(t["tool_name"]),
        )
    )
    total_group["requests_with_tool_calls"] = total_tool_requests
    total_group["requests_without_tool_calls"] = total_no_tool_requests
    total_group["tool_attributed_cost"] = float(total_tool_alloc.quantize(_Q12, rounding=ROUND_HALF_UP))
    total_group["no_tool_cost"] = float(total_no_tool.quantize(_Q12, rounding=ROUND_HALF_UP))
    total_group["priced_unused_schema_tokens"] = sum(t["priced_unused_schema_tokens"] for t in tool_rows)
    total_group["unpriced_unused_schema_tokens"] = sum(t["unpriced_unused_schema_tokens"] for t in tool_rows)
    if total_group["unused_tool_schema_tokens"] == 0:
        total_group["unused_schema_cost_estimate"] = 0.0
    elif total_group["priced_unused_schema_tokens"] > 0:
        total_group["unused_schema_cost_estimate"] = float(
            sum(
                (Decimal(str(t["unused_schema_cost_estimate"])) for t in tool_rows if t["priced_unused_schema_tokens"] > 0),
                Decimal(0),
            ).quantize(_Q12, rounding=ROUND_HALF_UP)
        )
    else:
        total_group["unused_schema_cost_estimate"] = None
    cache_tool_rows = [t for t in tool_rows if t["cache_adjusted_unused_schema_tokens"] > 0]
    if total_group["unused_tool_schema_tokens"] == 0:
        total_group["unused_schema_cost_cache_adjusted"] = 0.0
    elif cache_tool_rows:
        total_group["unused_schema_cost_cache_adjusted"] = float(
            sum(
                (Decimal(str(t["unused_schema_cost_cache_adjusted"])) for t in cache_tool_rows),
                Decimal(0),
            ).quantize(_Q12, rounding=ROUND_HALF_UP)
        )
    else:
        total_group["unused_schema_cost_cache_adjusted"] = None
    totals = _finalize_group(total_group)

    def _finalize_groups(groups: dict[str, dict[str, Any]], key: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for name, group in groups.items():
            row = {key: name}
            row.update(_finalize_group(group))
            row["estimated_cost"] = round(float(row["estimated_cost"]), 12)
            if key == "session_id" and session_meta is not None:
                meta = session_meta.get(name, {})
                row["started_at"] = meta.get("started_at")
                row["ended_at"] = meta.get("ended_at")
                row["session_status"] = meta.get("status") or "unknown"
            result.append(row)
        result.sort(key=lambda row: (-float(row["estimated_cost"]), -int(row["total_tokens"]), str(row[key])))
        return result

    return {
        "totals": totals,
        "sessions": _finalize_groups(sessions, "session_id"),
        "tasks": _finalize_groups(tasks, "task_id"),
        "models": _finalize_groups(models, "model"),
        "tools": tool_rows,
    }


def _request_detail(record: RequestRecord, price_table: PriceTable) -> dict[str, Any]:
    data = record.to_dict()
    unused = record.unused_tool_schema_tokens
    rate = _record_input_rate(record, price_table)
    cache_adjusted_rate = _record_cache_adjusted_input_rate(record)
    if unused == 0:
        unused_cost: float | None = 0.0
    elif rate is not None:
        unused_cost = float(
            (Decimal(unused) * rate / _MILLION).quantize(_Q12, rounding=ROUND_HALF_UP)
        )
    else:
        unused_cost = None
    if unused == 0:
        cache_adjusted_unused_cost: float | None = 0.0
    elif cache_adjusted_rate is not None:
        cache_adjusted_unused_cost = float(
            (Decimal(unused) * cache_adjusted_rate / _MILLION).quantize(_Q12, rounding=ROUND_HALF_UP)
        )
    else:
        cache_adjusted_unused_cost = None
    data.update(
        {
            "cache_read_share": _ratio(record.cache_read_tokens, record.total_tokens),
            "cache_hit_rate": _ratio(record.cache_read_tokens, record.total_input_tokens),
            "tool_schema_token_share": _ratio(record.tool_schema_tokens, record.total_input_tokens),
            "context_waste_rate": _ratio(unused, record.total_input_tokens),
            "unused_schema_cost_estimate": unused_cost,
            "unused_schema_cost_cache_adjusted": cache_adjusted_unused_cost,
            "is_retry_or_loop": bool(record.is_retry or record.is_loop),
            "tool_call_count": len(record.tool_calls),
            "called_tools": [call.name for call in record.tool_calls],
        }
    )
    return data


def build_report(
    db: Database,
    *,
    session_id: str | None = None,
    task_id: str | None = None,
    model: str | None = None,
    price_table: PriceTable | None = None,
    tokenizer_name: str | None = None,
) -> dict[str, Any]:
    """Aggregate stored metadata into the complete report JSON structure."""

    table = price_table or PriceTable(source="no-prices")
    all_records = db.get_records()
    included_sessions: set[str] | None = None
    if session_id is not None:
        # A session's stats include its subagent descendants. The relation is
        # carried by subagent records (metadata.parent_session_id).
        children: dict[str, set[str]] = {}
        for record in all_records:
            parent = (record.metadata or {}).get("parent_session_id")
            if parent:
                children.setdefault(str(parent), set()).add(record.session_id)
        included_sessions = {session_id}
        stack = [session_id]
        while stack:
            current = stack.pop()
            for child in children.get(current, set()):
                if child not in included_sessions:
                    included_sessions.add(child)
                    stack.append(child)
        records = [
            record
            for record in all_records
            if record.session_id in included_sessions
            and (task_id is None or record.task_id == task_id)
            and (model is None or record.model == model)
        ]
    else:
        records = [
            record
            for record in all_records
            if (task_id is None or record.task_id == task_id)
            and (model is None or record.model == model)
        ]
    session_meta = {str(row["session_id"]): row for row in db.get_sessions()}
    aggregation = _aggregate_records(records, table, session_meta)
    session_scope: dict[str, Any] | None = None
    if session_id is not None:
        subagent_ids = {
            record.session_id
            for record in records
            if (record.metadata or {}).get("parent_session_id")
        }
        subagent_records = [record for record in records if record.session_id in subagent_ids]
        lead_records = [record for record in records if record.session_id == session_id]

        def _cost(items: Sequence[RequestRecord]) -> float:
            total = sum(
                (Decimal(str(item.estimated_cost)) for item in items if item.estimated_cost is not None),
                Decimal(0),
            )
            return float(total.quantize(_Q12, rounding=ROUND_HALF_UP))

        session_scope = {
            "requested_session_id": session_id,
            "included_session_ids": sorted(included_sessions or {session_id}),
            "subagent_session_ids": sorted(subagent_ids),
            "subagent_session_count": len(subagent_ids),
            "lead_requests": len(lead_records),
            "subagent_requests": len(subagent_records),
            "lead_estimated_cost": _cost(lead_records),
            "subagent_estimated_cost": _cost(subagent_records),
            "includes_subagents": bool(subagent_ids),
        }
    requests = [_request_detail(record, table) for record in records]
    latest = db.latest_metrics()
    token_total, gpu_total = db.enrichment_overhead_totals()
    degrade = db.get_degrade_state()
    details = latest.get("details", {}) if latest else {}
    self_monitor: dict[str, Any] = {
        "plugin_overhead_tokens": float(latest["plugin_overhead_tokens"]) if latest else float(token_total),
        "plugin_overhead_latency_ms": float(latest["plugin_overhead_latency_ms"]) if latest else 0.0,
        "plugin_overhead_gpu_seconds": float(latest["plugin_overhead_gpu_seconds"]) if latest else float(gpu_total),
        "plugin_storage_mb": float(latest["plugin_storage_mb"]) if latest else float(db.storage_mb()),
        "queue_depth": int(latest["queue_depth"]) if latest else 0,
        "dropped_events": int(latest["dropped_events"]) if latest else 0,
        "recorded_requests_total": int(latest["recorded_requests"]) if latest else 0,
        "hook_calls": int(details.get("hook_calls", 0)) if latest else 0,
        "worker_busy_ms": float(details.get("worker_busy_ms", 0.0)) if latest else 0.0,
        "samples": int(latest["id"]) if latest else 0,
        "last_snapshot_at": latest["timestamp"] if latest else None,
        "degraded": bool(degrade.get("degraded", False)),
        "degrade_reason": degrade.get("reason"),
        "degrade_metric": degrade.get("metric"),
        "degrade_at": degrade.get("at"),
        "mode": "degraded-rule-only" if degrade.get("degraded") else ("rules-only" if token_total == 0 else "rules-plus-local-enrichment"),
        "capture_enabled": db.is_capture_enabled(),
        "api_token_overhead": 0,
        "latency_scope": "cumulative foreground hook time; background SQLite writes excluded",
        "token_scope": "optional local model enrichment tokens only; host API traffic is never modified",
    }
    periods = [record.timestamp for record in records]
    daily_budget_limit, monthly_budget_limit = db.get_budget_limits()
    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA,
        "generated_at": now_iso(),
        "filters": {"session_id": session_id, "task_id": task_id, "model": model},
        "currency": table.currency,
        "price_table_loaded": bool(table.patterns),
        "tokenizer": tokenizer_name or get_tokenizer().name,
        "period": {"start": min(periods) if periods else None, "end": max(periods) if periods else None},
        **aggregation,
        "session_scope": session_scope,
        "requests": requests,
        "budget": {
            **compute_budget(
                all_records,
                daily_limit=daily_budget_limit,
                monthly_limit=monthly_budget_limit,
            ),
            "currency": table.currency,
        },
        "self_monitor": self_monitor,
        "notes": list(REPORT_NOTES),
    }
    report["findings"] = build_findings(report)
    return report


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def _display_width(text: str) -> int:
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1
    return width


def _pad(text: str, width: int, *, right: bool = False) -> str:
    padding = max(width - _display_width(text), 0)
    return (" " * padding + text) if right else (text + " " * padding)


def _clip(text: str, max_width: int) -> str:
    if _display_width(text) <= max_width:
        return text
    target = max(max_width - 1, 0)
    result = ""
    for ch in text:
        if _display_width(result + ch) > target:
            break
        result += ch
    return result + "…"


def _fmt_int(value: Any) -> str:
    return f"{int(value or 0):,}"


def _fmt_alloc(value: Any) -> str:
    number = float(value or 0.0)
    if abs(number - round(number)) < 1e-9:
        return _fmt_int(round(number))
    return f"{number:,.1f}"


def _fmt_pct(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value) * 100:.1f}%"


def _fmt_cost(value: Any, currency: str = "USD") -> str:
    if value is None:
        return "—"
    number = float(value)
    if currency.upper() == "USD":
        if abs(number) >= 1:
            return f"${number:,.2f}"
        if abs(number) >= 0.01:
            return f"${number:,.4f}"
        if abs(number) >= 0.000001:
            return f"${number:.6f}"
        return f"${number:.8f}"
    return f"{number:,.6f} {currency}"


def _fmt_ms(value: Any) -> str:
    return "—" if value is None else f"{float(value):,.1f} ms"


def _table(
    headers: Sequence[str],
    rows: Iterable[Sequence[Any]],
    *,
    right_cols: set[int] | None = None,
    max_widths: Mapping[int, int] | None = None,
) -> str:
    right_cols = right_cols or set()
    max_widths = max_widths or {}
    string_rows = [[("" if cell is None else str(cell)) for cell in row] for row in rows]
    all_rows = [list(headers)] + string_rows
    widths: list[int] = []
    for index, header in enumerate(headers):
        widest = max(_display_width(row[index]) for row in all_rows) if all_rows else _display_width(header)
        limit = max_widths.get(index)
        if limit is not None:
            widest = min(widest, max(limit, _display_width(header)))
        widths.append(widest)
    def render(row: Sequence[str]) -> str:
        cells: list[str] = []
        for index, cell in enumerate(row):
            clipped = _clip(cell, widths[index])
            cells.append(_pad(clipped, widths[index], right=index in right_cols))
        return "  ".join(cells).rstrip()
    header_line = render(list(headers))
    separator = "  ".join("-" * widths[i] for i in range(len(widths)))
    lines = [header_line, separator]
    lines.extend(render(row) for row in string_rows)
    return "\n".join(lines)


def _filter_line(report: Mapping[str, Any]) -> str:
    filters = report.get("filters", {})
    parts = []
    if filters.get("session_id"):
        parts.append(f"session={filters['session_id']}")
    if filters.get("task_id"):
        parts.append(f"task={filters['task_id']}")
    if filters.get("model"):
        parts.append(f"model={filters['model']}")
    return " · ".join(parts) if parts else "全部记录"


def _mode_label(monitor: Mapping[str, Any]) -> str:
    if monitor.get("degraded"):
        return f"已降级为纯规则模式（{monitor.get('degrade_reason') or '超过阈值'}）"
    if monitor.get("plugin_overhead_tokens", 0):
        return "规则 + 可选本地小模型增强（本地处理）"
    return "规则模式（小模型增强未产生调用；默认关闭）"


def _saving_line(finding: Mapping[str, Any], currency: str) -> str | None:
    if finding.get("id") == "unused_tool_schemas" and finding.get("savings_tokens") is not None:
        parts = [f"可减少 {_fmt_int(finding['savings_tokens'])} Token"]
        if finding.get("savings_cost_estimate") is not None:
            parts.append(f"按基础输入单价上限估算 {_fmt_cost(finding['savings_cost_estimate'], currency)}")
        else:
            parts.append("费用未知（模型未定价）")
        parts.append("非账单承诺，未考虑缓存折扣")
        return "；".join(parts)
    if finding.get("id") == "retry_and_loops" and finding.get("savings_cost_estimate") is not None:
        return (
            f"命中请求估算费用 {_fmt_cost(finding['savings_cost_estimate'], currency)}"
            "（上限提示，不等同于全部可节省金额）"
        )
    return None


def render_terminal(
    report: Mapping[str, Any],
    *,
    color: bool = False,
    max_detail_rows: int = 12,
) -> str:
    totals = report["totals"]
    monitor = report.get("self_monitor", {})
    currency = str(report.get("currency", "USD"))

    def style(text: str, code: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if color else text

    def heading(text: str) -> str:
        return style(text, "1;36")

    def kv(label: str, value: str) -> str:
        return f"{_pad(label, 26)}{value}"

    lines: list[str] = []
    lines.append(style("AgentCost Lens · Token 成本与上下文浪费报告", "1;36"))
    lines.append(
        f"生成时间 {report.get('generated_at')}  ·  筛选 {_filter_line(report)}  ·  币种 {currency}"
    )
    lines.append(
        f"记录区间 {report.get('period', {}).get('start') or '—'} → {report.get('period', {}).get('end') or '—'}"
    )
    lines.append("=" * 96)
    lines.append(heading("核心指标"))
    requests_count = totals["requests"]
    if requests_count == 0:
        lines.append("没有匹配的请求记录。可先用 import-log / import-sqlite 导入，或运行 demo 生成示例数据。")
    lines.append(
        kv(
            "请求数",
            f"{_fmt_int(requests_count)}（实测 {_fmt_int(totals['measured_usage_requests'])} · "
            f"估算 {_fmt_int(totals['estimated_usage_requests'])} · 未定价 {_fmt_int(totals['unpriced_requests'])} · "
            f"非 ok {_fmt_int(totals['error_requests'])}）",
        )
    )
    cost_text = (
        f"{_fmt_cost(totals['estimated_cost'], currency)}（已定价 {totals['priced_requests']}/{requests_count} 个请求；费用为估算，不是账单）"
        if totals["priced_requests"] > 0
        else ("—（无已定价请求，请配置价格表）" if requests_count else "—")
    )
    lines.append(kv("估算费用", cost_text))
    lines.append(
        kv(
            "缓存读取 Token 占比",
            f"{_fmt_int(totals['cache_read_tokens'])}  ({_fmt_pct(totals['cache_read_share'])} 占全部 Token；"
            f"输入缓存命中率 {_fmt_pct(totals['cache_hit_rate'])}）",
        )
    )
    lines.append(
        kv(
            "工具 Schema Token 占比",
            f"{_fmt_int(totals['tool_schema_tokens'])}  ({_fmt_pct(totals['tool_schema_token_share'])} 占输入 Token；"
            "schema 为 tokenizer 估算）",
        )
    )
    saving = ""
    if totals["unused_tool_schema_tokens"] > 0:
        if totals.get("unused_schema_cost_estimate") is not None:
            saving = f" · 按输入单价上限估算 {_fmt_cost(totals['unused_schema_cost_estimate'], currency)}"
        else:
            saving = " · 费用未知（未定价）"
    lines.append(
        kv(
            "注入但未调用 Schema 浪费",
            f"{_fmt_int(totals['unused_tool_schema_tokens'])}  (占输入 Token {_fmt_pct(totals['context_waste_rate'])}；"
            f"占已注入 Schema {_fmt_pct(totals['unused_schema_token_share'])}){saving}",
        )
    )
    lines.append(kv("上下文浪费率", f"{_fmt_pct(totals['context_waste_rate'])}  (未使用 Schema Token / 总输入 Token)"))
    lines.append(
        kv(
            "上下文构成",
            f"system {_fmt_int(totals['context_system'])} · tools {_fmt_int(totals['context_tools'])} · "
            f"history {_fmt_int(totals['context_history'])} · memory {_fmt_int(totals['context_memory'])} · "
            f"retrieved {_fmt_int(totals['context_retrieved'])}",
        )
    )
    coverage = totals.get("context_coverage")
    if coverage is not None:
        residual = max(0.0, 1.0 - coverage)
        lines.append(
            " " * 26
            + f"显式上下文覆盖总输入 Token 的 {_fmt_pct(coverage)}；未分解约 {_fmt_pct(residual)}（可能来自估算偏差、工具调用/包装层或图片）"
        )
    retry_cost_known = totals.get("priced_retry_loop_requests", 0) > 0
    if totals["retry_loop_requests"] > 0:
        retry_text = (
            f"{_fmt_int(totals['retry_loop_requests'])} 个请求（重试 {_fmt_int(totals['retry_requests'])} · "
            f"循环 {_fmt_int(totals['loop_requests'])}；重叠只计一次）"
        )
        if retry_cost_known:
            retry_text += (
                f"；命中费用 {_fmt_cost(totals['retry_loop_cost'], currency)}"
                f"（占已定价费用 {_fmt_pct(totals['retry_loop_cost_share'])}）"
            )
        else:
            retry_text += "；费用未知（未定价或零 Token）"
    else:
        retry_text = "0（未命中重试或循环规则）"
    lines.append(kv("重试/循环成本", retry_text))
    lines.append(
        kv(
            "工具调用",
            f"{_fmt_int(totals['tool_calls'])} 次（失败 {_fmt_int(totals['failed_tool_calls'])} · 循环 {_fmt_int(totals['loop_calls'])}；"
            f"结果上下文估算 {_fmt_int(totals['tool_result_tokens'])} Token）",
        )
    )
    lines.append(
        kv(
            "延迟与本地算力",
            f"平均延迟 {_fmt_ms(totals.get('latency_ms_avg'))}（{_fmt_int(totals['latency_count'])} 个样本） · "
            f"本地推理算力 {float(totals['local_compute_seconds']):.2f} s",
        )
    )
    lines.append(
        kv(
            "插件自身开销",
            f"额外 API Token 0 · 本地增强 {float(monitor.get('plugin_overhead_tokens', 0)):,.0f} Token · "
            f"阻塞延迟 {float(monitor.get('plugin_overhead_latency_ms', 0)):.3f} ms · "
            f"GPU {float(monitor.get('plugin_overhead_gpu_seconds', 0)):.3f} s · "
            f"存储 {float(monitor.get('plugin_storage_mb', 0)):.3f} MB · 丢弃事件 {_fmt_int(monitor.get('dropped_events', 0))}",
        )
    )
    lines.append(" " * 26 + f"模式：{_mode_label(monitor)}")
    lines.append(" " * 26 + "自监控为累计值；额外 API Token 为 0 来自旁路设计，本地增强默认关闭且失败不影响采集。")

    lines.append("")
    lines.append(heading("规则发现与可节省项"))
    badges = {"actionable": "[可节省/可行动]", "warning": "[注意]", "info": "[信息]"}
    for index, finding in enumerate(report.get("findings", []), start=1):
        lines.append(f"{index}. {badges.get(finding.get('severity'), '[信息]')} {finding.get('title')}")
        lines.append(f"   {finding.get('detail')}")
        save = _saving_line(finding, currency)
        if save:
            lines.append(f"   节省口径：{save}")
        lines.append(f"   建议：{finding.get('recommendation')}")

    lines.append("")
    lines.append(heading("按会话"))
    session_rows = [
        (
            row["session_id"],
            _fmt_int(row["requests"]),
            _fmt_int(row["input_tokens"]),
            _fmt_int(row["output_tokens"]),
            _fmt_int(row["cache_read_tokens"]),
            _fmt_pct(row["cache_hit_rate"]),
            _fmt_int(row["tool_schema_tokens"]),
            _fmt_int(row["unused_tool_schema_tokens"]),
            _fmt_int(row["retry_loop_requests"]),
            _fmt_cost(row["estimated_cost"], currency) if row["priced_requests"] else "—",
        )
        for row in report["sessions"]
    ]
    lines.append(
        _table(
            ["session", "req", "input", "output", "cache_rd", "cache_hit", "schema", "unused", "retry/loop", f"cost ({currency})"],
            session_rows,
            right_cols={1, 2, 3, 4, 5, 6, 7, 8, 9},
            max_widths={0: 30},
        )
    )

    lines.append("")
    lines.append(heading("按任务"))
    task_rows = [
        (
            row["task_id"],
            _fmt_int(row["requests"]),
            _fmt_int(row["input_tokens"]),
            _fmt_int(row["output_tokens"]),
            _fmt_int(row["cache_read_tokens"]),
            _fmt_pct(row["cache_hit_rate"]),
            _fmt_int(row["tool_schema_tokens"]),
            _fmt_int(row["unused_tool_schema_tokens"]),
            _fmt_int(row["retry_loop_requests"]),
            _fmt_cost(row["estimated_cost"], currency) if row["priced_requests"] else "—",
        )
        for row in report["tasks"]
    ]
    lines.append(
        _table(
            ["task", "req", "input", "output", "cache_rd", "cache_hit", "schema", "unused", "retry/loop", f"cost ({currency})"],
            task_rows,
            right_cols={1, 2, 3, 4, 5, 6, 7, 8, 9},
            max_widths={0: 26},
        )
    )

    lines.append("")
    lines.append(heading("按模型"))
    model_rows = [
        (
            row["model"],
            _fmt_int(row["requests"]),
            _fmt_int(row["input_tokens"]),
            _fmt_int(row["output_tokens"]),
            _fmt_int(row["cache_read_tokens"]),
            _fmt_int(row["cache_write_tokens"]),
            _fmt_int(row["reasoning_tokens"]),
            _fmt_int(row["unused_tool_schema_tokens"]),
            _fmt_pct(row["priced_coverage"]),
            _fmt_cost(row["estimated_cost"], currency) if row["priced_requests"] else "—",
        )
        for row in report["models"]
    ]
    lines.append(
        _table(
            ["model", "req", "input", "output", "cache_rd", "cache_wr", "reason", "unused", "priced", f"cost ({currency})"],
            model_rows,
            right_cols={1, 2, 3, 4, 5, 6, 7, 8, 9},
            max_widths={0: 28},
        )
    )

    lines.append("")
    lines.append(heading("按工具"))
    if report["tools"]:
        tool_rows = [
            (
                row["tool_name"],
                _fmt_int(row["injections"]),
                _fmt_int(row["calls"]),
                _fmt_int(row["failed_calls"]),
                _fmt_int(row["schema_tokens_injected"]),
                _fmt_int(row["unused_schema_tokens"]),
                _fmt_cost(row["unused_schema_cost_estimate"], currency) if row["unused_schema_cost_estimate"] is not None else "未定价",
                _fmt_cost(row["allocated_cost"], currency),
                _fmt_alloc(row["allocated_total_tokens"]),
            )
            for row in report["tools"]
        ]
        lines.append(
            _table(
                ["tool", "inject", "calls", "fail", "schema_tok", "unused_tok", "unused_cost", f"alloc_cost ({currency})", "alloc_tokens"],
                tool_rows,
                right_cols={1, 2, 3, 4, 5, 6, 7, 8},
                max_widths={0: 24},
            )
        )
        lines.append(
            "  工具归因费用：调用该工具的请求估算费用，在该请求不同被调工具间均分；无工具调用请求的费用归入“未归属工具”，不代表边际成本。"
        )
        lines.append(
            f"  已分配给工具 {_fmt_cost(totals['tool_attributed_cost'], currency)}；未归属工具（无工具调用的请求）"
            f" {_fmt_cost(totals['no_tool_cost'], currency)}；两者之和等于已定价估算费用。"
        )
        lines.append(
            "  未使用 Schema 可节省估算按各模型基础输入单价计算，与工具归因费用是两个不同口径，不可相加。"
        )
    else:
        lines.append("样本中没有注入或调用任何工具。")

    lines.append("")
    detail = report["requests"]
    shown = detail[-max_detail_rows:] if max_detail_rows > 0 else []
    lines.append(heading(f"最近请求（显示 {len(shown)} / {len(detail)} 条；完整数据见 JSON/CSV 导出）"))
    if shown:
        req_rows = []
        for row in shown:
            ts = str(row.get("timestamp", ""))[:19].replace("T", " ")
            flags = []
            if row.get("is_retry"):
                flags.append(f"retry#{row.get('attempt', 1)}")
            if row.get("is_loop"):
                flags.append("loop")
            if row.get("is_estimated"):
                flags.append("est")
            if row.get("status") != "ok":
                flags.append(str(row.get("status")))
            req_rows.append(
                (
                    ts,
                    str(row.get("request_id", ""))[-12:],
                    row.get("session_id", ""),
                    row.get("task_id", ""),
                    row.get("model", ""),
                    _fmt_int(row.get("total_input_tokens")),
                    _fmt_int(row.get("output_tokens")),
                    _fmt_int(row.get("cache_read_tokens")),
                    _fmt_cost(row.get("estimated_cost"), row.get("currency", currency)) if row.get("estimated_cost") is not None else "—",
                    ",".join(flags) or "ok",
                )
            )
        lines.append(
            _table(
                ["time (UTC)", "request", "session", "task", "model", "in_tok", "out", "cache_rd", "cost", "flags"],
                req_rows,
                right_cols={5, 6, 7, 8},
                max_widths={1: 14, 2: 18, 3: 14, 4: 18, 9: 14},
            )
        )
    else:
        lines.append("（无请求）")

    lines.append("")
    lines.append(heading("口径与隐私"))
    for note in report.get("notes", []):
        lines.append(f"• {note}")
    return "\n".join(lines)


def _md_cell(value: Any) -> str:
    if value is None:
        return "—"
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _md_table(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> str:
    header = "| " + " | ".join(_md_cell(cell) for cell in headers) + " |"
    separator = "| " + " | ".join("---" for _ in headers) + " |"
    body = ["| " + " | ".join(_md_cell(cell) for cell in row) + " |" for row in rows]
    return "\n".join([header, separator, *body])


def render_markdown(report: Mapping[str, Any], *, max_detail_rows: int = 100) -> str:
    totals = report["totals"]
    monitor = report.get("self_monitor", {})
    currency = str(report.get("currency", "USD"))
    lines: list[str] = []
    lines.append("# AgentCost Lens · Token 成本与上下文浪费报告")
    lines.append("")
    lines.append(f"- 生成时间：{report.get('generated_at')}")
    lines.append(f"- 筛选：{_filter_line(report)}")
    lines.append(f"- 币种：{currency}；费用为估算，不是供应商账单。")
    lines.append(
        f"- 记录区间：{report.get('period', {}).get('start') or '—'} → {report.get('period', {}).get('end') or '—'}"
    )
    lines.append(f"- 自监控模式：{_mode_label(monitor)}")
    lines.append("")
    if totals["requests"] == 0:
        lines.append("> 没有匹配的请求记录。可先导入 JSONL/SQLite 日志，或运行 `agentcost demo` 生成示例报告。")
        lines.append("")
    lines.append("## 核心指标（首屏）")
    lines.append("")
    unused_savings_text = (
        "—"
        if totals["unused_tool_schema_tokens"] == 0
        else (
            _fmt_cost(totals.get("unused_schema_cost_estimate"), currency)
            if totals.get("unused_schema_cost_estimate") is not None
            else "费用未知（未定价）"
        )
    )
    kpis: list[tuple[str, str, str]] = [
        ("请求数", f"{_fmt_int(totals['requests'])}", f"实测 {_fmt_int(totals['measured_usage_requests'])} · 估算 {_fmt_int(totals['estimated_usage_requests'])} · 非 ok {_fmt_int(totals['error_requests'])}"),
        ("估算费用", _fmt_cost(totals["estimated_cost"], currency) if totals["priced_requests"] else "—", f"已定价 {totals['priced_requests']}/{totals['requests']}；未定价 {totals['unpriced_requests']}；不是账单"),
        ("缓存读取 Token 占比", _fmt_pct(totals["cache_read_share"]), f"缓存读取 {_fmt_int(totals['cache_read_tokens'])}，占全部 Token；输入缓存命中率 {_fmt_pct(totals['cache_hit_rate'])}"),
        ("工具 Schema Token 占比", _fmt_pct(totals["tool_schema_token_share"]), f"注入 Schema {_fmt_int(totals['tool_schema_tokens'])} Token，占输入 Token；本地 tokenizer 估算"),
        ("注入但未调用 Schema 浪费", _fmt_int(totals["unused_tool_schema_tokens"]), f"占输入 Token {_fmt_pct(totals['context_waste_rate'])}；占注入 Schema {_fmt_pct(totals['unused_schema_token_share'])}；按输入单价上限估算节省 {unused_savings_text}"),
        ("上下文浪费率", _fmt_pct(totals["context_waste_rate"]), "未使用工具 Schema Token / 总输入 Token"),
        ("重试/循环成本", _fmt_cost(totals["retry_loop_cost"], currency) if totals.get("priced_retry_loop_requests", 0) > 0 else ("—" if totals["retry_loop_requests"] else _fmt_cost(0, currency)), f"命中 {totals['retry_loop_requests']} 个请求（重试 {totals['retry_requests']}，循环 {totals['loop_requests']}），占已定价费用 {_fmt_pct(totals['retry_loop_cost_share'])}"),
        ("缓存命中率", _fmt_pct(totals["cache_hit_rate"]), "缓存读取 Token / 总输入 Token（input + cache_read + cache_write）"),
        ("插件自身开销", f"额外 API Token 0", f"本地增强 Token {float(monitor.get('plugin_overhead_tokens', 0)):,.0f} · 阻塞延迟 {float(monitor.get('plugin_overhead_latency_ms', 0)):.3f} ms · GPU {float(monitor.get('plugin_overhead_gpu_seconds', 0)):.3f} s · 存储 {float(monitor.get('plugin_storage_mb', 0)):.3f} MB · 丢弃 {_fmt_int(monitor.get('dropped_events', 0))}"),
        ("延迟与本地算力", f"{_fmt_ms(totals.get('latency_ms_avg'))}", f"{_fmt_int(totals['latency_count'])} 个延迟样本 · 本地推理算力合计 {float(totals['local_compute_seconds']):.2f} s"),
    ]
    lines.append(_md_table(["指标", "值", "口径 / 说明"], kpis))
    lines.append("")
    lines.append("### 上下文构成")
    lines.append("")
    lines.append(_md_table(
        ["system", "tools", "history", "memory", "retrieved", "显式覆盖"],
        [(
            _fmt_int(totals["context_system"]),
            _fmt_int(totals["context_tools"]),
            _fmt_int(totals["context_history"]),
            _fmt_int(totals["context_memory"]),
            _fmt_int(totals["context_retrieved"]),
            _fmt_pct(totals.get("context_coverage")),
        )],
    ))
    lines.append("")
    lines.append("## 规则发现与可节省项")
    lines.append("")
    for index, finding in enumerate(report.get("findings", []), start=1):
        badge = {"actionable": "可节省/可行动", "warning": "注意", "info": "信息"}.get(finding.get("severity"), "信息")
        lines.append(f"### {index}. [{badge}] {finding.get('title')}")
        lines.append("")
        lines.append(finding.get("detail", ""))
        lines.append("")
        saving = _saving_line(finding, currency)
        if saving:
            lines.append(f"- 节省口径：{saving}")
        lines.append(f"- 建议：{finding.get('recommendation', '')}")
        lines.append("")
    lines.append("## 成本归因")
    lines.append("")
    lines.append("### 按会话")
    lines.append("")
    lines.append(_md_table(
        ["session_id", "请求", "输入", "输出", "缓存读取", "缓存命中率", "Schema Token", "未使用 Schema", "重试/循环请求", f"估算费用 ({currency})"],
        [(
            row["session_id"], _fmt_int(row["requests"]), _fmt_int(row["input_tokens"]), _fmt_int(row["output_tokens"]),
            _fmt_int(row["cache_read_tokens"]), _fmt_pct(row["cache_hit_rate"]), _fmt_int(row["tool_schema_tokens"]),
            _fmt_int(row["unused_tool_schema_tokens"]), _fmt_int(row["retry_loop_requests"]),
            _fmt_cost(row["estimated_cost"], currency) if row["priced_requests"] else "—",
        ) for row in report["sessions"]],
    ))
    lines.append("")
    lines.append("### 按任务")
    lines.append("")
    lines.append(_md_table(
        ["task_id", "请求", "输入", "输出", "缓存读取", "缓存命中率", "Schema Token", "未使用 Schema", "重试/循环请求", f"估算费用 ({currency})"],
        [(
            row["task_id"], _fmt_int(row["requests"]), _fmt_int(row["input_tokens"]), _fmt_int(row["output_tokens"]),
            _fmt_int(row["cache_read_tokens"]), _fmt_pct(row["cache_hit_rate"]), _fmt_int(row["tool_schema_tokens"]),
            _fmt_int(row["unused_tool_schema_tokens"]), _fmt_int(row["retry_loop_requests"]),
            _fmt_cost(row["estimated_cost"], currency) if row["priced_requests"] else "—",
        ) for row in report["tasks"]],
    ))
    lines.append("")
    lines.append("### 按模型")
    lines.append("")
    lines.append(_md_table(
        ["model", "请求", "输入", "输出", "缓存读取", "缓存写入", "推理 Token", "Schema Token", "未使用 Schema", "已定价请求", f"估算费用 ({currency})"],
        [(
            row["model"], _fmt_int(row["requests"]), _fmt_int(row["input_tokens"]), _fmt_int(row["output_tokens"]),
            _fmt_int(row["cache_read_tokens"]), _fmt_int(row["cache_write_tokens"]), _fmt_int(row["reasoning_tokens"]),
            _fmt_int(row["tool_schema_tokens"]), _fmt_int(row["unused_tool_schema_tokens"]), f"{row['priced_requests']}/{row['requests']}",
            _fmt_cost(row["estimated_cost"], currency) if row["priced_requests"] else "—",
        ) for row in report["models"]],
    ))
    lines.append("")
    lines.append("### 按工具")
    lines.append("")
    if report["tools"]:
        lines.append(_md_table(
            ["tool", "注入次数", "调用请求", "调用次数", "失败", "Schema Token(注入)", "未使用 Schema", "未使用 Schema 费用上限估算", "工具归因费用", "归因 Token"],
            [(
                row["tool_name"], _fmt_int(row["injections"]), _fmt_int(row["called_requests"]), _fmt_int(row["calls"]),
                _fmt_int(row["failed_calls"]), _fmt_int(row["schema_tokens_injected"]), _fmt_int(row["unused_schema_tokens"]),
                _fmt_cost(row["unused_schema_cost_estimate"], currency) if row["unused_schema_cost_estimate"] is not None else "未定价",
                _fmt_cost(row["allocated_cost"], currency), _fmt_alloc(row["allocated_total_tokens"]),
            ) for row in report["tools"]],
        ))
        lines.append("")
        lines.append(
            "工具归因费用 = 调用该工具的请求估算费用，在该请求所有不同被调工具之间均分；无工具调用的请求费用不分配给任何工具。"
            f" 工具归因费用合计 {_fmt_cost(totals['tool_attributed_cost'], currency)}，未归属工具费用 {_fmt_cost(totals['no_tool_cost'], currency)}。"
            "未使用 Schema 的可节省估算是另一个口径，两者不可相加。"
        )
    else:
        lines.append("样本中没有注入或调用任何工具。")
    lines.append("")
    lines.append("## 请求明细")
    lines.append("")
    detail = report["requests"]
    shown = detail[-max_detail_rows:] if max_detail_rows > 0 else []
    if len(shown) < len(detail):
        lines.append(f"仅显示最近 {len(shown)} / {len(detail)} 条；完整明细在 JSON 和 CSV requests 数据集中。")
        lines.append("")
    lines.append(_md_table(
        ["timestamp", "request_id", "session_id", "task_id", "model", "status", "input", "cache_read", "cache_write", "output", "Schema", "未使用 Schema", "重试/循环", "标记", f"估算费用 ({currency})"],
        [(
            row["timestamp"], row["request_id"], row["session_id"], row["task_id"], row["model"], row["status"],
            _fmt_int(row["input_tokens"]), _fmt_int(row["cache_read_tokens"]), _fmt_int(row["cache_write_tokens"]), _fmt_int(row["output_tokens"]),
            _fmt_int(row["tool_schema_tokens"]), _fmt_int(row["unused_tool_schema_tokens"]),
            ("retry" if row["is_retry"] else "") + ("+loop" if row["is_loop"] else ""),
            "估算" if row["is_estimated"] else "实测 usage",
            _fmt_cost(row["estimated_cost"], currency) if row["estimated_cost"] is not None else "—",
        ) for row in shown],
    ))
    lines.append("")
    lines.append("## 自监控")
    lines.append("")
    lines.append(_md_table(
        ["指标", "值", "说明"],
        [
            ("plugin_overhead_tokens", f"{float(monitor.get('plugin_overhead_tokens', 0)):,.0f}", "仅插件自身可选本地增强消耗的 Token；额外 API Token 恒为 0"),
            ("plugin_overhead_latency_ms", f"{float(monitor.get('plugin_overhead_latency_ms', 0)):.3f}", "主流程 hook 累计阻塞耗时；不包含后台 SQLite 写入时间"),
            ("plugin_overhead_gpu_seconds", f"{float(monitor.get('plugin_overhead_gpu_seconds', 0)):.3f}", "可选本地增强上报的推理秒数；默认关闭为 0"),
            ("plugin_storage_mb", f"{float(monitor.get('plugin_storage_mb', 0)):.3f}", "SQLite 主文件、WAL 与 SHM 合计估算"),
            ("dropped_events", _fmt_int(monitor.get("dropped_events", 0)), "队列满或无法关联的丢弃事件；主流程不被阻塞"),
            ("采样数", _fmt_int(monitor.get("samples", 0)), "自监控快照条数"),
            ("降级状态", "已降级为纯规则模式" if monitor.get("degraded") else "正常", str(monitor.get("degrade_reason") or "未超过护栏阈值")),
        ],
    ))
    lines.append("")
    lines.append("## 口径与隐私")
    lines.append("")
    for note in report.get("notes", []):
        lines.append(f"- {note}")
    lines.append("")
    return "\n".join(lines)


def render_json(report: Mapping[str, Any], *, indent: int = 2) -> str:
    return json.dumps(report, ensure_ascii=False, indent=indent, sort_keys=False, allow_nan=False)


REQUEST_CSV_FIELDS = [
    "request_id",
    "timestamp",
    "session_id",
    "task_id",
    "model",
    "provider",
    "status",
    "error_class",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "total_input_tokens",
    "total_tokens",
    "cache_hit_rate",
    "cache_read_share",
    "tool_schema_tokens",
    "tool_schema_token_share",
    "unused_tool_schema_tokens",
    "context_waste_rate",
    "unused_schema_cost_estimate",
    "tool_result_tokens",
    "tool_call_count",
    "called_tools",
    "estimated_cost",
    "currency",
    "price_source",
    "is_estimated",
    "usage_source",
    "latency_ms",
    "time_to_first_token_ms",
    "local_compute_seconds",
    "is_retry",
    "is_loop",
    "attempt",
    "retry_of",
    "retry_reason",
    "finish_reason",
    "streamed",
    "context_system",
    "context_tools",
    "context_history",
    "context_memory",
    "context_retrieved",
]


def render_csv(report: Mapping[str, Any], *, dataset: str = "requests") -> str:
    """Render one tidy CSV table. JSON/Markdown contain all sections together."""

    dataset = dataset.lower()
    if dataset == "requests":
        fields = list(REQUEST_CSV_FIELDS)
        rows: list[dict[str, Any]] = []
        for request in report["requests"]:
            row = {field: request.get(field) for field in fields}
            for field in ("cache_hit_rate", "cache_read_share", "tool_schema_token_share", "context_waste_rate"):
                row[field] = "" if row[field] is None else f"{row[field]:.8f}"
            row["called_tools"] = "|".join(request.get("called_tools", []))
            breakdown = request.get("context_breakdown", {})
            row["context_system"] = breakdown.get("system", 0)
            row["context_tools"] = breakdown.get("tools", 0)
            row["context_history"] = breakdown.get("history", 0)
            row["context_memory"] = breakdown.get("memory", 0)
            row["context_retrieved"] = breakdown.get("retrieved", 0)
            rows.append(row)
    elif dataset in {"sessions", "tasks", "models", "tools"}:
        source = report.get(dataset, [])
        if not source:
            fields = [dataset[:-1] + "_id"] if dataset != "models" else ["model"]
            if dataset == "tools":
                fields = ["tool_name"]
            rows = []
        else:
            fields = [key for key, value in source[0].items() if not isinstance(value, (dict, list))]
            rows = [{key: row.get(key) for key in fields} for row in source]
    else:
        raise ValueError("dataset must be one of: requests, sessions, tasks, models, tools")
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({key: ("" if row.get(key) is None else row.get(key)) for key in fields})
    return buffer.getvalue()
