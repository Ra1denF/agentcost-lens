"""Before/after comparison of two Lens sessions (including subagents)."""

from __future__ import annotations

from typing import Any, Callable

from .db import Database
from .models import now_iso
from .pricing import PriceTable
from .reports import build_report
from .tokens import get_tokenizer

COMPARISON_SCHEMA = "agentcost-lens.comparison.v1"


def _ratio(numerator: float | None, denominator: float | None) -> float | None:
    if numerator is None or denominator is None or denominator == 0:
        return None
    return numerator / denominator


def _row(
    key: str,
    label: str,
    kind: str,
    before: float | int | None,
    after: float | int | None,
) -> dict[str, Any]:
    delta: float | int | None = None
    delta_pct: float | None = None
    if before is not None and after is not None:
        delta = after - before
        if before != 0:
            delta_pct = (after - before) / abs(before)
        elif after == 0:
            delta_pct = 0.0
    return {
        "key": key,
        "label": label,
        "kind": kind,
        "before": before,
        "after": after,
        "delta": delta,
        "delta_pct": delta_pct,
    }


def build_comparison(
    db: Database,
    *,
    before_session: str,
    after_session: str,
    price_table: PriceTable | None = None,
    tokenizer_name: str | None = None,
) -> dict[str, Any]:
    """Compare cost, usage, cache and Schema metrics for two conversations."""

    table = price_table or PriceTable(source="no-prices")
    tokenizer = tokenizer_name or get_tokenizer().name
    before = build_report(db, session_id=before_session, price_table=table, tokenizer_name=tokenizer)
    after = build_report(db, session_id=after_session, price_table=table, tokenizer_name=tokenizer)
    bt, at = before["totals"], after["totals"]

    def per_request(totals: dict[str, Any], key: str) -> float | None:
        return _ratio(float(totals.get(key, 0) or 0), float(totals.get("requests", 0) or 0))

    rows = [
        _row("requests", "请求数", "int", bt["requests"], at["requests"]),
        _row("estimated_cost", "估算费用", "money", bt["estimated_cost"], at["estimated_cost"]),
        _row(
            "cost_per_request",
            "每次请求费用",
            "money",
            per_request(bt, "estimated_cost"),
            per_request(at, "estimated_cost"),
        ),
        _row("total_input_tokens", "总输入 Token", "tokens", bt["total_input_tokens"], at["total_input_tokens"]),
        _row("output_tokens", "总输出 Token", "tokens", bt["output_tokens"], at["output_tokens"]),
        _row(
            "avg_input_per_request",
            "平均输入 Token/请求",
            "tokens",
            per_request(bt, "total_input_tokens"),
            per_request(at, "total_input_tokens"),
        ),
        _row("cache_hit_rate", "缓存命中率", "percent", bt["cache_hit_rate"], at["cache_hit_rate"]),
        _row(
            "schema_tokens_per_request",
            "工具 Schema Token/请求",
            "tokens",
            per_request(bt, "tool_schema_tokens"),
            per_request(at, "tool_schema_tokens"),
        ),
        _row(
            "unused_schema_tokens_per_request",
            "未用 Schema Token/请求",
            "tokens",
            per_request(bt, "unused_tool_schema_tokens"),
            per_request(at, "unused_tool_schema_tokens"),
        ),
        _row("context_waste_rate", "上下文浪费率", "percent", bt["context_waste_rate"], at["context_waste_rate"]),
        _row(
            "unused_schema_cost_cache_adjusted",
            "未用 Schema 缓存结构参考可省",
            "money",
            bt.get("unused_schema_cost_cache_adjusted"),
            at.get("unused_schema_cost_cache_adjusted"),
        ),
        _row("unpriced_requests", "未定价请求", "int", bt["unpriced_requests"], at["unpriced_requests"]),
    ]

    def summary(report: dict[str, Any]) -> dict[str, Any]:
        totals = report["totals"]
        return {
            "filters": report.get("filters", {}),
            "period": report.get("period", {}),
            "session_scope": report.get("session_scope"),
            "requests": totals.get("requests", 0),
            "estimated_cost": totals.get("estimated_cost", 0.0),
            "currency": report.get("currency", table.currency),
            "unused_tool_schema_tokens": totals.get("unused_tool_schema_tokens", 0),
        }

    return {
        "schema_version": COMPARISON_SCHEMA,
        "generated_at": now_iso(),
        "before": summary(before),
        "after": summary(after),
        "rows": rows,
        "note": (
            "对比包含每个会话的全部子代理；费用为本地估算。路径/会话 filters 分别独立，"
            "成本下降或 Schema 减少不自动代表因果，请结合是否同一任务与同等请求量判断。"
        ),
    }

