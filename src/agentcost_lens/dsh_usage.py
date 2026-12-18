"""DSH real-usage import helpers.

The bridge script (``scripts/dsh_usage_bridge.mjs``) reads local DSH session
transcripts in Node and emits *metadata only*: one item per
``assistant/message`` with reported usage. This module prices those measured
tokens with the DeepSeek peak/off-peak schedule used by the installed DSH
usage plugin and builds ordinary AgentCost Lens records.

This is usage-only capture: no prompts, responses, tool contents, or tool
schemas are copied into AgentCost Lens. Consequently context-composition and
unused-schema metrics are not available for these records.

The rate schedule mirrors @linxin666/dsh-usage
(src/core/pricing.ts, observed 2026-12-18): DeepSeek Flash CNY per million
tokens, off-peak cache-hit 0.02 / input-miss 1.0 / output 4.0, doubled during
Beijing weekday peak windows 09:00-12:00 and 14:00-18:00 and not on public
holidays. It is an estimate, not a vendor invoice.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterable, Mapping, Sequence

from .db import Database
from .models import (
    ContextBreakdown,
    RequestRecord,
    ToolCall,
    ToolDefinition,
    normalize_timestamp,
)
from .tokens import TokenCounter, get_tokenizer


BEIJING = timezone(timedelta(hours=8))
PRICE_SOURCE = "dsh-usage-plugin:deepseek:2026-12"

_FLASH = {
    "cache_hit": {"off_peak": Decimal("0.02"), "peak": Decimal("0.04")},
    "input_miss": {"off_peak": Decimal("1.0"), "peak": Decimal("2.0")},
    "output": {"off_peak": Decimal("4.0"), "peak": Decimal("8.0")},
}
_PRO = {
    "cache_hit": {"off_peak": Decimal("0.15"), "peak": Decimal("0.3")},
    "input_miss": {"off_peak": Decimal("4.5"), "peak": Decimal("9.0")},
    "output": {"off_peak": Decimal("13.5"), "peak": Decimal("27.0")},
}
_V4_PRO_FOLDED_INTO_FLASH = datetime(2026, 9, 14, 4, 0, tzinfo=timezone.utc).timestamp() * 1000

# State Council holiday dates used by the DSH usage plugin (its table ends at
# 2026). Dates outside this table fall back to weekday-only peak pricing.
_CN_PUBLIC_HOLIDAYS_2026 = frozenset(
    {
        "2026-01-01", "2026-01-02", "2026-01-03",
        "2026-02-15", "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19",
        "2026-02-20", "2026-02-21", "2026-02-22", "2026-02-23",
        "2026-04-04", "2026-04-05", "2026-04-06",
        "2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04", "2026-05-05",
        "2026-06-19", "2026-06-20", "2026-06-21",
        "2026-09-25", "2026-09-26", "2026-09-27",
        "2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04", "2026-10-05",
        "2026-10-06", "2026-10-07",
    }
)


def is_deepseek_peak(time_ms: float | int) -> bool:
    """Whether the DSH usage plugin prices this instant at the peak rate."""

    moment = datetime.fromtimestamp(float(time_ms) / 1000.0, tz=timezone.utc).astimezone(BEIJING)
    if moment.weekday() >= 5:
        return False
    if moment.date().isoformat() in _CN_PUBLIC_HOLIDAYS_2026:
        return False
    minute = moment.hour * 60 + moment.minute
    return 9 * 60 <= minute < 12 * 60 or 14 * 60 <= minute < 18 * 60


def _usage_int(usage: Mapping[str, Any], camel: str, snake: str) -> int:
    value = usage.get(camel, usage.get(snake, 0))
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def deepseek_cost_cny(usage: Mapping[str, Any], model: str, time_ms: float | int) -> float:
    """Price one measured DSH call in CNY using the DSH usage plugin schedule."""

    pro = "v4-pro" in model.lower() and float(time_ms) < _V4_PRO_FOLDED_INTO_FLASH
    price = _PRO if pro else _FLASH
    column = "peak" if is_deepseek_peak(time_ms) else "off_peak"
    input_tokens = _usage_int(usage, "inputTokens", "input_tokens")
    output_tokens = _usage_int(usage, "outputTokens", "output_tokens")
    cache_read = _usage_int(usage, "cacheReadTokens", "cache_read_tokens")
    cache_write = _usage_int(usage, "cacheWriteTokens", "cache_write_tokens")
    spend = (
        Decimal(cache_read) * price["cache_hit"][column]
        + Decimal(input_tokens + cache_write) * price["input_miss"][column]
        + Decimal(output_tokens) * price["output"][column]
    ) / Decimal(1_000_000)
    return float(spend.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))


def deepseek_input_rate_cny(model: str, time_ms: float | int) -> float:
    """Uncached input rate (CNY per 1M tokens) active for this call."""

    pro = "v4-pro" in model.lower() and float(time_ms) < _V4_PRO_FOLDED_INTO_FLASH
    price = _PRO if pro else _FLASH
    column = "peak" if is_deepseek_peak(time_ms) else "off_peak"
    return float(price["input_miss"][column])


def deepseek_cache_adjusted_input_rate_cny(
    usage: Mapping[str, Any], model: str, time_ms: float | int
) -> float | None:
    """Input-side CNY per 1M tokens under this call's actual cache mix.

    Used only for a cache-aware *reference* saving, not an invoice or a
    guarantee of what removing schema text would save if prompt caching changed.
    """

    total_input = (
        _usage_int(usage, "inputTokens", "input_tokens")
        + _usage_int(usage, "cacheReadTokens", "cache_read_tokens")
        + _usage_int(usage, "cacheWriteTokens", "cache_write_tokens")
    )
    if total_input <= 0:
        return None
    pro = "v4-pro" in model.lower() and float(time_ms) < _V4_PRO_FOLDED_INTO_FLASH
    price = _PRO if pro else _FLASH
    column = "peak" if is_deepseek_peak(time_ms) else "off_peak"
    uncached_input = _usage_int(usage, "inputTokens", "input_tokens") + _usage_int(
        usage, "cacheWriteTokens", "cache_write_tokens"
    )
    input_side_cost = (
        Decimal(uncached_input) * price["input_miss"][column]
        + Decimal(_usage_int(usage, "cacheReadTokens", "cache_read_tokens")) * price["cache_hit"][column]
    ) / Decimal(1_000_000)
    return float(input_side_cost * Decimal(1_000_000) / Decimal(total_input))


def record_from_dsh_metadata(
    item: Mapping[str, Any],
    *,
    tools: Sequence[ToolDefinition] | None = None,
    tool_calls: Sequence[ToolCall] | None = None,
) -> RequestRecord:
    """Convert one bridge metadata item into a usage-only Lens record."""

    usage = item.get("usage") or {}
    if not isinstance(usage, Mapping):
        usage = {}
    provider = str(item.get("provider") or "unknown")
    model = str(item.get("model") or "unknown")
    time_ms = item.get("time_ms")
    if time_ms is None:
        time_ms = item.get("time")
    if time_ms is None:
        # Bridge always supplies ISO timestamp + epoch ms; fall back to timestamp.
        time_ms = datetime.fromisoformat(str(item.get("timestamp", "")).replace("Z", "+00:00")).timestamp() * 1000
    timestamp = str(item.get("timestamp") or normalize_timestamp(time_ms))
    cost = deepseek_cost_cny(usage, model, time_ms) if provider == "deepseek-official" else None
    definitions = list(tools or [])
    calls = list(tool_calls or [])
    called_names = {call.name for call in calls}
    schema_total = sum(definition.schema_tokens for definition in definitions)
    called_schema = sum(definition.schema_tokens for definition in definitions if definition.name in called_names)
    unused_schema = max(0, schema_total - called_schema)
    metadata: dict[str, Any] = {"source": "dsh-session-usage"}
    parent_session = item.get("parent_session_id") or item.get("parentSession")
    if parent_session:
        metadata["parent_session_id"] = str(parent_session)
    origin = item.get("session_origin") or item.get("origin")
    if origin:
        metadata["session_origin"] = str(origin)
    depth = item.get("delegation_depth")
    if isinstance(depth, int) and not isinstance(depth, bool) and depth >= 0:
        metadata["delegation_depth"] = depth
    if cost is not None:
        metadata["input_rate_per_million"] = deepseek_input_rate_cny(model, time_ms)
        cache_adjusted_rate = deepseek_cache_adjusted_input_rate_cny(usage, model, time_ms)
        if cache_adjusted_rate is not None:
            metadata["cache_adjusted_input_rate_per_million"] = cache_adjusted_rate
    return RequestRecord(
        request_id=str(item["request_id"]),
        session_id=str(item.get("session_id") or "unassigned"),
        task_id=str(item.get("task_id") or item.get("session_id") or "unassigned"),
        timestamp=timestamp,
        model=model,
        provider=provider,
        input_tokens=_usage_int(usage, "inputTokens", "input_tokens"),
        output_tokens=_usage_int(usage, "outputTokens", "output_tokens"),
        cache_read_tokens=_usage_int(usage, "cacheReadTokens", "cache_read_tokens"),
        cache_write_tokens=_usage_int(usage, "cacheWriteTokens", "cache_write_tokens"),
        reasoning_tokens=_usage_int(usage, "reasoningTokens", "reasoning_tokens"),
        tool_schema_tokens=schema_total,
        unused_tool_schema_tokens=unused_schema,
        called_tool_schema_tokens=called_schema,
        tools=definitions,
        tool_calls=calls,
        context_breakdown=ContextBreakdown(tools=schema_total),
        estimated_cost=cost,
        currency="CNY",
        price_source=PRICE_SOURCE if cost is not None else None,
        is_estimated=False,
        usage_source="dsh:assistant/message.usage",
        status="ok",
        metadata=metadata,
    )


def import_dsh_metadata(
    db: Database,
    items: Iterable[Mapping[str, Any]],
    *,
    session_id: str | None = None,
    tool_sets: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    tokenizer: TokenCounter | None = None,
) -> dict[str, Any]:
    """Insert only new bridge items; returns counts and accumulated CNY cost.

    ``tool_sets`` contains the tool definitions that were injected for a
    request. Definitions are tokenized in memory and only per-tool names and
    token counts are persisted, preserving AgentCost Lens' metadata boundary.
    """

    existing = {record.request_id for record in db.get_records(session_id=session_id)}
    counter = tokenizer or get_tokenizer()
    tool_sets = tool_sets or {}
    definition_cache: dict[str, list[ToolDefinition]] = {}

    def definitions_for(tool_set_id: Any) -> list[ToolDefinition]:
        key = str(tool_set_id or "")
        if not key or key not in tool_sets:
            return []
        if key not in definition_cache:
            built: list[ToolDefinition] = []
            for raw in tool_sets.get(key, []):
                if not isinstance(raw, Mapping):
                    continue
                name = str(raw.get("name") or "").strip()
                if not name:
                    continue
                built.append(ToolDefinition(name=name, schema_tokens=counter.count_json(raw)))
            definition_cache[key] = built
        return list(definition_cache[key])

    inserted = skipped = 0
    cost = Decimal(0)
    for item in items:
        calls: list[ToolCall] = []
        for index, raw_call in enumerate(item.get("called_tools") or []):
            if isinstance(raw_call, Mapping):
                name = str(raw_call.get("name") or "").strip()
                call_id = str(raw_call.get("id") or f"{item.get('request_id')}:call:{index}")
            else:
                name, call_id = str(raw_call or "").strip(), f"{item.get('request_id')}:call:{index}"
            if name:
                # A tool-call block is a requested invocation; DSH's tool
                # result/failure status is not part of this usage-only bridge.
                calls.append(ToolCall(call_id=call_id, name=name, status="requested"))
        record = record_from_dsh_metadata(
            item,
            tools=definitions_for(item.get("tool_set_id")),
            tool_calls=calls,
        )
        if record.request_id in existing:
            skipped += 1
            continue
        result = db.apply_record(record)
        if not result.inserted:
            skipped += 1
            continue
        existing.add(record.request_id)
        inserted += 1
        if record.estimated_cost is not None:
            cost += Decimal(str(record.estimated_cost))
    return {"inserted": inserted, "skipped": skipped, "inserted_cost_cny": float(cost)}


def scope_cost_cny(db: Database, *, session_id: str | None = None) -> tuple[int, float]:
    """Return record count and stored CNY cost for the requested scope."""

    records = db.get_records(session_id=session_id)
    total = sum((Decimal(str(r.estimated_cost)) for r in records if r.estimated_cost is not None), Decimal(0))
    return len(records), float(total)
