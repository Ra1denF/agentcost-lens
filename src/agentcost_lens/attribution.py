"""Deterministic request analysis, usage normalization and record building.

No function in this module calls a language model. Usage reported by a
provider is preferred; only when usage is unavailable does the tokenizer fill
in values, and those values are marked with ``is_estimated=True``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass, field
from typing import Any, Mapping

from .models import (
    ContextBreakdown,
    LLMRequest,
    LLMResponse,
    LensValidationError,
    RequestRecord,
    ToolCall,
    ToolDefinition,
    clean_id,
    new_request_id,
    normalize_timestamp,
    normalize_tool_calls,
    now_iso,
    optional_nonneg_float,
    safe_metadata,
)
from .pricing import PriceTable
from .tokens import TokenCounter, compact_json


@dataclass(slots=True)
class UsageInfo:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    measured: bool = False
    source: str = "none"
    local_compute_seconds: float | None = None


def _strict_nonneg_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if value != value or value < 0 or not value.is_integer():
            return None
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _nonneg_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return None
    else:
        return None
    if number != number or number < 0 or number in (float("inf"), float("-inf")):
        return None
    return number


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _first_int(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        if key in mapping:
            parsed = _strict_nonneg_int(mapping.get(key))
            if parsed is not None:
                return parsed
    return None


def _local_compute(usage: Mapping[str, Any]) -> float | None:
    explicit = _nonneg_number(usage.get("local_compute_seconds"))
    if explicit is not None:
        return explicit
    nested = _mapping(usage.get("timings"))
    for container in (usage, nested):
        explicit = _nonneg_number(container.get("local_compute_seconds"))
        if explicit is not None:
            return explicit
    # Ollama native timings are nanoseconds. Prefer actual inference compute
    # (prompt evaluation + generation) over wall-clock total which includes load.
    for container in (usage, nested):
        prompt_ns = _nonneg_number(container.get("prompt_eval_duration"))
        eval_ns = _nonneg_number(container.get("eval_duration"))
        if prompt_ns is not None or eval_ns is not None:
            return ((prompt_ns or 0.0) + (eval_ns or 0.0)) / 1_000_000_000
        total_ns = _nonneg_number(container.get("total_duration"))
        if total_ns is not None:
            return total_ns / 1_000_000_000
    return None


def _clamp_cache(total_input: int, read: int, write: int) -> tuple[int, int, int]:
    read = min(max(read, 0), total_input)
    write = min(max(write, 0), total_input - read)
    return total_input - read - write, read, write


def normalize_usage(
    usage: Mapping[str, Any] | None,
    *,
    usage_format: str = "auto",
) -> UsageInfo:
    """Normalize common provider usage shapes to canonical token buckets.

    Canonical invariant: ``input_tokens`` excludes cache reads and writes;
    ``total prompt tokens = input + cache_read + cache_write``. OpenAI-style
    ``prompt_tokens`` includes cached tokens, so cached counts are subtracted.
    Anthropic ``input_tokens`` excludes its explicit cache buckets. Reasoning
    tokens are always a subset of output tokens and are never billed twice.
    """

    raw = usage if isinstance(usage, Mapping) else {}
    fmt = (usage_format or "auto").strip().lower()
    local_compute = _local_compute(raw)

    def finish(
        *,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        reasoning_tokens: int = 0,
        measured: bool,
        source: str,
    ) -> UsageInfo:
        return UsageInfo(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            reasoning_tokens=reasoning_tokens,
            measured=measured,
            source=source,
            local_compute_seconds=local_compute,
        )

    # Ollama native /api/chat or /api/generate fields.
    native_ollama = (
        fmt == "ollama"
        or (
            fmt == "auto"
            and ("prompt_eval_count" in raw or "eval_count" in raw)
            and "prompt_tokens" not in raw
            and "input_tokens" not in raw
        )
    )
    if native_ollama:
        prompt_count = _strict_nonneg_int(raw.get("prompt_eval_count"))
        eval_count = _strict_nonneg_int(raw.get("eval_count"))
        if prompt_count is not None and eval_count is not None:
            return finish(
                input_tokens=prompt_count,
                output_tokens=eval_count,
                measured=True,
                source="ollama:native_usage",
            )
        return finish(input_tokens=0, output_tokens=0, measured=False, source="ollama:native_missing")

    # OpenAI chat completions and most OpenAI-compatible engines (vLLM, Ollama /v1, ...).
    if "prompt_tokens" in raw and fmt not in {"anthropic", "openai_responses", "canonical"}:
        prompt_total = _strict_nonneg_int(raw.get("prompt_tokens"))
        completion = _strict_nonneg_int(raw.get("completion_tokens"))
        if prompt_total is not None and completion is not None:
            p_details = _mapping(raw.get("prompt_tokens_details"))
            c_details = _mapping(raw.get("completion_tokens_details"))
            read = _first_int(
                p_details,
                ("cached_tokens", "cache_read_tokens", "cache_hit_tokens"),
            )
            if read is None:
                read = _first_int(
                    raw,
                    ("cached_tokens", "cache_read_tokens", "prompt_cache_hit_tokens"),
                )
            write = _first_int(
                p_details,
                ("cache_creation_tokens", "cache_write_tokens"),
            )
            if write is None:
                write = _first_int(raw, ("cache_write_tokens", "cache_creation_tokens"))
            reasoning = _first_int(c_details, ("reasoning_tokens",))
            if reasoning is None:
                reasoning = _first_int(raw, ("reasoning_tokens",))
            uncached, read, write = _clamp_cache(prompt_total, read or 0, write or 0)
            return finish(
                input_tokens=uncached,
                output_tokens=completion,
                cache_read_tokens=read,
                cache_write_tokens=write,
                reasoning_tokens=min(reasoning or 0, completion),
                measured=True,
                source="openai:prompt_tokens",
            )
        return finish(input_tokens=0, output_tokens=0, measured=False, source="openai:incomplete")

    # Anthropic Messages API: input_tokens excludes cache buckets and cache
    # fields use *_input_tokens names.
    anthropic_style = fmt == "anthropic" or (
        fmt == "auto"
        and "input_tokens" in raw
        and (
            "cache_read_input_tokens" in raw
            or "cache_creation_input_tokens" in raw
        )
    )
    if anthropic_style:
        prompt_uncached = _strict_nonneg_int(raw.get("input_tokens"))
        output = _strict_nonneg_int(raw.get("output_tokens"))
        if prompt_uncached is not None and output is not None:
            read = _strict_nonneg_int(raw.get("cache_read_input_tokens")) or 0
            write = _strict_nonneg_int(raw.get("cache_creation_input_tokens")) or 0
            reasoning = _first_int(raw, ("reasoning_tokens",)) or 0
            return finish(
                input_tokens=prompt_uncached,
                output_tokens=output,
                cache_read_tokens=read,
                cache_write_tokens=write,
                reasoning_tokens=min(reasoning, output),
                measured=True,
                source="anthropic:usage",
            )
        return finish(input_tokens=0, output_tokens=0, measured=False, source="anthropic:incomplete")

    # OpenAI Responses API / input_tokens-shaped usage. In the standard
    # Responses shape input_tokens includes cached tokens, so subtract details.
    # A custom engine may send already-canonical root cache_* buckets together
    # with input_tokens; those are exclusive (fmt=canonical or auto without details).
    input_total = _strict_nonneg_int(raw.get("input_tokens"))
    output = _strict_nonneg_int(raw.get("output_tokens"))
    if input_total is not None and output is not None:
        in_details = _mapping(raw.get("input_tokens_details"))
        prompt_details = _mapping(raw.get("prompt_tokens_details"))
        out_details = _mapping(raw.get("output_tokens_details"))
        read = _first_int(in_details, ("cached_tokens", "cache_read_tokens"))
        if read is None:
            read = _first_int(prompt_details, ("cached_tokens", "cache_read_tokens"))
        if read is None:
            read = _first_int(raw, ("cached_tokens", "cache_read_tokens"))
        write = _first_int(in_details, ("cache_creation_tokens", "cache_write_tokens"))
        if write is None:
            write = _first_int(prompt_details, ("cache_creation_tokens", "cache_write_tokens"))
        if write is None:
            write = _first_int(raw, ("cache_write_tokens", "cache_creation_tokens"))
        reasoning = _first_int(out_details, ("reasoning_tokens",))
        if reasoning is None:
            reasoning = _first_int(raw, ("reasoning_tokens",))
        exclusive_custom = (
            fmt in {"canonical", "exclusive"}
            or (
                fmt == "auto"
                and not in_details
                and not prompt_details
                and ("cache_read_tokens" in raw or "cache_write_tokens" in raw)
            )
        )
        if exclusive_custom:
            uncached = input_total
            read_count = read or 0
            write_count = write or 0
        else:
            uncached, read_count, write_count = _clamp_cache(input_total, read or 0, write or 0)
        return finish(
            input_tokens=uncached,
            output_tokens=output,
            cache_read_tokens=read_count,
            cache_write_tokens=write_count,
            reasoning_tokens=min(reasoning or 0, output),
            measured=True,
            source="openai:input_tokens" if not exclusive_custom else "custom:canonical_usage",
        )

    return finish(input_tokens=0, output_tokens=0, measured=False, source="missing")


@dataclass(slots=True)
class RequestAnalysis:
    """Safe, prompt-free result of transiently analyzing one request."""

    request_id: str
    session_id: str
    task_id: str
    model: str
    provider: str
    timestamp: str
    tools: list[ToolDefinition] = field(default_factory=list)
    tool_schema_tokens: int = 0
    context_breakdown: ContextBreakdown = field(default_factory=ContextBreakdown)
    request_fingerprint: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def estimated_prompt_tokens(self) -> int:
        return self.context_breakdown.total()


def request_fingerprint(request: LLMRequest, key: bytes) -> str:
    """Keyed fingerprint for retry matching. Raw prompts never leave memory."""

    payload = {
        "model": request.model,
        "messages": request.messages,
        "tools": request.tools,
        "memory": request.memory,
        "retrieved": request.retrieved,
    }
    data = compact_json(payload).encode("utf-8", errors="replace")
    return hmac.new(key, data, hashlib.sha256).hexdigest()


def _canonical_arguments(arguments: Any) -> Any:
    if arguments is None:
        return {}
    if isinstance(arguments, str):
        if not arguments.strip():
            return {}
        try:
            return json.loads(arguments)
        except (ValueError, TypeError):
            return arguments
    return arguments


def hash_tool_arguments(arguments: Any, key: bytes) -> str:
    """Keyed hash of normalized tool arguments (defaults/empty -> ``{}``)."""

    data = compact_json(_canonical_arguments(arguments)).encode("utf-8", errors="replace")
    return hmac.new(key, data, hashlib.sha256).hexdigest()


def _message_kind(message: Mapping[str, Any]) -> str:
    role = clean_id(message.get("role"), "", max_len=64).lower()
    kind = clean_id(message.get("context_type") or message.get("kind"), "", max_len=64).lower()
    channel = clean_id(message.get("channel"), "", max_len=64).lower()
    metadata = _mapping(message.get("metadata"))
    meta_kind = clean_id(metadata.get("context_type") or metadata.get("kind"), "", max_len=64).lower()
    meta_channel = clean_id(metadata.get("channel"), "", max_len=64).lower()
    labels = {kind, channel, meta_kind, meta_channel}
    message_type = clean_id(message.get("type"), "", max_len=64).lower()
    labels.add(message_type)

    if role in {"memory", "long_term_memory"} or labels & {"memory", "long_term_memory", "memory_context"}:
        return "memory"
    if role in {"retrieved", "retrieval", "retrieved_context"} or labels & {
        "retrieved",
        "retrieval",
        "retrieved_context",
        "rag",
        "rag_context",
    }:
        return "retrieved"
    if role in {"system", "developer"} or labels & {"system", "developer"}:
        return "system"
    return "history"


def analyze_request(
    request: LLMRequest,
    tokenizer: TokenCounter,
    *,
    fingerprint_key: bytes | None = None,
    request_id: str | None = None,
) -> RequestAnalysis:
    """Compute tool-schema tokens, context composition and a keyed fingerprint."""

    rid = clean_id(request_id or request.request_id, "", max_len=200) or new_request_id()
    tool_tokens_by_name: dict[str, int] = {}
    for index, raw_tool in enumerate(request.tools or []):
        tokens = tokenizer.count_json(raw_tool)
        raw_name: Any = None
        if isinstance(raw_tool, Mapping):
            raw_name = raw_tool.get("name")
            if raw_name is None:
                fn = raw_tool.get("function")
                if isinstance(fn, Mapping):
                    raw_name = fn.get("name")
        name = clean_id(raw_name, f"tool_{index + 1}", max_len=200)
        # Duplicate definitions with one name are combined; every injected
        # definition still contributes to total schema tokens.
        tool_tokens_by_name[name] = tool_tokens_by_name.get(name, 0) + tokens
    tools = [ToolDefinition(name=name, schema_tokens=tokens) for name, tokens in tool_tokens_by_name.items()]
    tool_schema_tokens = sum(tool.schema_tokens for tool in tools)

    buckets = {"system": 0, "history": 0, "memory": 0, "retrieved": 0}
    messages = request.messages if isinstance(request.messages, (list, tuple)) else []
    for message in messages:
        if isinstance(message, Mapping):
            kind = _message_kind(message)
            buckets[kind] += tokenizer.count_json(message)
        elif isinstance(message, str):
            buckets["history"] += tokenizer.count_text(message)
        else:
            buckets["history"] += tokenizer.count_json(message)
    if request.memory:
        buckets["memory"] += tokenizer.count_json(request.memory)
    if request.retrieved:
        buckets["retrieved"] += tokenizer.count_json(request.retrieved)
    breakdown = ContextBreakdown(
        system=buckets["system"],
        tools=tool_schema_tokens,
        history=buckets["history"],
        memory=buckets["memory"],
        retrieved=buckets["retrieved"],
    )
    fingerprint = (
        request_fingerprint(request, fingerprint_key) if fingerprint_key is not None else None
    )
    return RequestAnalysis(
        request_id=rid,
        session_id=clean_id(request.session_id, "unassigned"),
        task_id=clean_id(request.task_id, "unassigned"),
        model=clean_id(request.model, "unknown"),
        provider=clean_id(request.provider, "unknown"),
        timestamp=normalize_timestamp(request.timestamp),
        tools=tools,
        tool_schema_tokens=tool_schema_tokens,
        context_breakdown=breakdown,
        request_fingerprint=fingerprint,
        metadata=safe_metadata(request.metadata),
    )


def estimate_output_tokens(response: LLMResponse, tokenizer: TokenCounter) -> tuple[int, int]:
    """Return (output_tokens, reasoning_tokens_subset) for tokenizer fallback."""

    output = tokenizer.count_text(response.output_text or "")
    reasoning = tokenizer.count_text(response.reasoning_text or "")
    tool_tokens = 0
    for raw_call in normalize_tool_calls(response.tool_calls):
        # Only name + arguments are output tokens; skip local ids/types.
        tool_tokens += tokenizer.count_json({"name": raw_call.name, "arguments": raw_call.arguments or {}})
    output += tool_tokens
    return output, min(reasoning, output)


def _elapsed_ms(started_monotonic: float | None, received_monotonic: float | None) -> float | None:
    if started_monotonic is None or received_monotonic is None:
        return None
    return max(0.0, (received_monotonic - started_monotonic) * 1000.0)


def finalize_record(
    analysis: RequestAnalysis,
    response: LLMResponse,
    *,
    tokenizer: TokenCounter,
    price_table: PriceTable,
    fingerprint_key: bytes,
    started_monotonic: float | None = None,
    received_monotonic: float | None = None,
) -> RequestRecord:
    """Combine a transient request analysis with a transient response.

    The returned record is fully prompt-free and safe to persist asynchronously.
    """

    usage = normalize_usage(response.usage, usage_format=response.usage_format)
    status = clean_id(response.status, "ok", max_len=32).lower()
    reasoning_tokens = usage.reasoning_tokens
    if usage.measured:
        input_tokens = usage.input_tokens
        output_tokens = usage.output_tokens
        cache_read = usage.cache_read_tokens
        cache_write = usage.cache_write_tokens
        is_estimated = False
        usage_source = usage.source
    elif status != "ok":
        # An error call normally has no billable usage. Do not fabricate billable
        # prompt tokens just to fill the fields; keep zeroes and state why.
        input_tokens = output_tokens = cache_read = cache_write = reasoning_tokens = 0
        is_estimated = True
        usage_source = f"unavailable:{clean_id(response.error_class, status, max_len=64)}"
    else:
        input_tokens = analysis.estimated_prompt_tokens
        output_tokens, reasoning_tokens = estimate_output_tokens(response, tokenizer)
        cache_read = cache_write = 0
        is_estimated = True
        usage_source = f"tokenizer:{tokenizer.name}"

    normalized_calls = normalize_tool_calls(response.tool_calls)
    calls: list[ToolCall] = []
    for index, raw_call in enumerate(normalized_calls):
        call_id = raw_call.safe_call_id or f"call_{analysis.request_id}_{index + 1}"
        calls.append(
            ToolCall(
                call_id=call_id,
                name=raw_call.name,
                args_hash=hash_tool_arguments(raw_call.arguments, fingerprint_key),
            )
        )
    called_names = {call.name for call in calls}
    called_schema = sum(tool.schema_tokens for tool in analysis.tools if tool.name in called_names)
    unused_schema = max(analysis.tool_schema_tokens - called_schema, 0)

    quote = price_table.quote(
        analysis.model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
    )
    local_seconds = response.local_compute_seconds
    if local_seconds is None:
        local_seconds = usage.local_compute_seconds
    else:
        local_seconds = optional_nonneg_float(local_seconds, "local_compute_seconds")
    latency = optional_nonneg_float(response.latency_ms, "latency_ms")
    if latency is None:
        latency = _elapsed_ms(started_monotonic, received_monotonic)
    ttft = optional_nonneg_float(response.time_to_first_token_ms, "time_to_first_token_ms")

    return RequestRecord(
        request_id=analysis.request_id,
        session_id=analysis.session_id,
        task_id=analysis.task_id,
        timestamp=analysis.timestamp,
        model=analysis.model,
        provider=analysis.provider,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        reasoning_tokens=reasoning_tokens,
        tool_schema_tokens=analysis.tool_schema_tokens,
        unused_tool_schema_tokens=unused_schema,
        called_tool_schema_tokens=called_schema,
        tools=list(analysis.tools),
        tool_calls=calls,
        context_breakdown=ContextBreakdown(
            system=analysis.context_breakdown.system,
            tools=analysis.context_breakdown.tools,
            history=analysis.context_breakdown.history,
            memory=analysis.context_breakdown.memory,
            retrieved=analysis.context_breakdown.retrieved,
        ),
        estimated_cost=quote.cost_float if quote is not None else None,
        currency=quote.currency if quote is not None else price_table.currency,
        price_source=quote.source if quote is not None else "unpriced",
        latency_ms=latency,
        time_to_first_token_ms=ttft,
        local_compute_seconds=local_seconds,
        is_estimated=is_estimated,
        usage_source=usage_source,
        status=status,
        error_class=(clean_id(response.error_class, "", max_len=100) or None),
        finish_reason=(clean_id(response.finish_reason, "", max_len=100) or None),
        streamed=bool(response.streamed),
        request_fingerprint=analysis.request_fingerprint,
        metadata=dict(analysis.metadata),
    )


def analyze_and_finalize(
    request: LLMRequest,
    response: LLMResponse,
    *,
    tokenizer: TokenCounter,
    price_table: PriceTable,
    fingerprint_key: bytes,
) -> RequestRecord:
    """Convenience synchronous path for importers and tests."""

    analysis = analyze_request(
        request,
        tokenizer,
        fingerprint_key=fingerprint_key,
        request_id=response.request_id,
    )
    return finalize_record(
        analysis,
        response,
        tokenizer=tokenizer,
        price_table=price_table,
        fingerprint_key=fingerprint_key,
    )

