"""Domain models shared by collectors, importers and reports.

The models deliberately contain only metadata. Raw prompts, responses, tool
arguments and credentials never belong in a persisted record.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence
from uuid import uuid4


class LensValidationError(ValueError):
    """Raised when a record violates the local schema."""


def new_request_id() -> str:
    return f"req_{uuid4().hex}"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def normalize_timestamp(value: Any) -> str:
    """Return a sortable UTC ISO-8601 timestamp with a trailing ``Z``.

    Naive datetimes and timestamps without an offset are interpreted as UTC so
    imports behave identically across machines.
    """

    if value is None or value == "":
        return now_iso()
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, bool):
        raise LensValidationError("timestamp must not be boolean")
    elif isinstance(value, (int, float)):
        seconds = float(value)
        if abs(seconds) > 100_000_000_000:  # epoch milliseconds
            seconds /= 1000.0
        try:
            dt = datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError) as exc:
            raise LensValidationError("timestamp is out of range") from exc
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return now_iso()
        if text.replace(".", "", 1).replace("-", "", 1).isdigit():
            try:
                return normalize_timestamp(float(text))
            except ValueError:
                pass
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError as exc:
            raise LensValidationError(f"invalid timestamp: {value!r}") from exc
    else:
        raise LensValidationError("timestamp must be an ISO string or epoch number")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def timestamp_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def clean_id(value: Any, default: str = "unassigned", *, max_len: int = 200) -> str:
    """Sanitize a label used as an identifier, never as executable content."""

    if value is None:
        return default
    text = str(value).strip()
    # Strip control characters and bound length so a malicious log cannot bloat
    # indexes or corrupt terminal output.
    text = "".join(ch for ch in text if ch.isprintable() and ch not in "\r\n\t")
    text = text[:max_len].strip()
    return text or default


_SAFE_METADATA_KEYS = {
    "source",
    "client",
    "feature",
    "environment",
    "endpoint",
    "route",
    "tags",
    "request_kind",
    "http_status",
    "finish_reason",
    "sdk",
    # Per-record input unit price (currency per 1M tokens), used for the
    # unused-schema savings upper bound when a time-of-day tariff applied.
    "input_rate_per_million",
    # Cache-mix-adjusted input unit price (currency per 1M input tokens) for
    # a realistic reference saving; None/absent when not supplied.
    "cache_adjusted_input_rate_per_million",
    # DSH subagent lineage metadata (only IDs / classification; never content).
    "parent_session_id",
    "session_origin",
    "delegation_depth",
}


def safe_metadata(value: Any) -> dict[str, Any]:
    """Keep a tiny, documented allowlist of non-content metadata.

    Arbitrary log metadata can contain prompts or credentials. Persisting it
    wholesale would break the default privacy contract, so only allowlisted
    scalar keys are copied.
    """

    if not isinstance(value, Mapping):
        return {}
    result: dict[str, Any] = {}
    for key in _SAFE_METADATA_KEYS:
        item = value.get(key)
        if item is None:
            continue
        if isinstance(item, (bool, int, float)):
            if isinstance(item, float) and (item != item or abs(item) == float("inf")):
                continue
            result[key] = item
        elif isinstance(item, str):
            result[key] = clean_id(item, "", max_len=160)
        elif key == "tags" and isinstance(item, (list, tuple)):
            result[key] = [clean_id(tag, "", max_len=40) for tag in item[:8] if str(tag).strip()]
    return result


def nonneg_int(value: Any, name: str, default: int = 0) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise LensValidationError(f"{name} must be a non-negative integer")
    try:
        if isinstance(value, float):
            if not value.is_integer():
                raise ValueError
            number = int(value)
        else:
            number = int(value)
    except (TypeError, ValueError) as exc:
        raise LensValidationError(f"{name} must be a non-negative integer") from exc
    if number < 0:
        raise LensValidationError(f"{name} must be a non-negative integer")
    if number > 10**15:
        raise LensValidationError(f"{name} is unrealistically large")
    return number


def optional_nonneg_float(value: Any, name: str) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise LensValidationError(f"{name} must be a non-negative number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise LensValidationError(f"{name} must be a non-negative number") from exc
    if number != number or number in (float("inf"), float("-inf")) or number < 0:
        raise LensValidationError(f"{name} must be a finite non-negative number")
    return number


@dataclass(slots=True)
class ContextBreakdown:
    """Tokenizer-estimated composition of the *current* prompt."""

    system: int = 0
    tools: int = 0
    history: int = 0
    memory: int = 0
    retrieved: int = 0

    def total(self) -> int:
        return self.system + self.tools + self.history + self.memory + self.retrieved

    def to_dict(self) -> dict[str, int]:
        return {
            "system": self.system,
            "tools": self.tools,
            "history": self.history,
            "memory": self.memory,
            "retrieved": self.retrieved,
        }

    @classmethod
    def from_mapping(cls, value: Any) -> "ContextBreakdown":
        if value is None:
            return cls()
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise LensValidationError("context_breakdown must be an object")
        return cls(
            system=nonneg_int(value.get("system"), "context_breakdown.system"),
            tools=nonneg_int(value.get("tools"), "context_breakdown.tools"),
            history=nonneg_int(value.get("history"), "context_breakdown.history"),
            memory=nonneg_int(value.get("memory"), "context_breakdown.memory"),
            retrieved=nonneg_int(value.get("retrieved"), "context_breakdown.retrieved"),
        )


@dataclass(slots=True)
class ToolDefinition:
    """An injected tool schema; only its name and deterministic token count persist."""

    name: str
    schema_tokens: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "schema_tokens": self.schema_tokens}

    @classmethod
    def from_mapping(cls, value: Any) -> "ToolDefinition":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise LensValidationError("tool definition must be an object")
        name = clean_id(value.get("name"), "", max_len=200)
        if not name:
            raise LensValidationError("tool definition is missing a name")
        return cls(name=name, schema_tokens=nonneg_int(value.get("schema_tokens"), "schema_tokens"))


@dataclass(slots=True)
class ToolCallInput:
    """Transient normalized tool call. Arguments are hashed, never persisted."""

    call_id: str | None
    name: str
    arguments: Any = None

    @property
    def safe_call_id(self) -> str:
        return clean_id(self.call_id, "", max_len=200)


@dataclass(slots=True)
class ToolCall:
    """Persisted tool invocation metadata without arguments or result content."""

    call_id: str
    name: str
    args_hash: str | None = None
    status: str = "requested"
    error_class: str | None = None
    latency_ms: float | None = None
    result_tokens: int = 0
    is_loop: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "name": self.name,
            "args_hash": self.args_hash,
            "status": self.status,
            "error_class": self.error_class,
            "latency_ms": self.latency_ms,
            "result_tokens": self.result_tokens,
            "is_loop": self.is_loop,
        }

    @classmethod
    def from_mapping(cls, value: Any) -> "ToolCall":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise LensValidationError("tool call must be an object")
        name = clean_id(value.get("name"), "", max_len=200)
        if not name:
            raise LensValidationError("tool call is missing a name")
        return cls(
            call_id=clean_id(value.get("call_id") or value.get("id"), "", max_len=200),
            name=name,
            args_hash=(str(value.get("args_hash"))[:128] if value.get("args_hash") else None),
            status=clean_id(value.get("status"), "requested", max_len=32),
            error_class=(clean_id(value.get("error_class"), "", max_len=100) or None),
            latency_ms=optional_nonneg_float(value.get("latency_ms"), "latency_ms"),
            result_tokens=nonneg_int(value.get("result_tokens"), "result_tokens"),
            is_loop=bool(value.get("is_loop", False)),
        )


def normalize_tool_calls(raw_calls: Any) -> list[ToolCallInput]:
    """Normalize OpenAI, Anthropic and Ollama tool-call shapes.

    Malformed entries are skipped: a malformed tool call must not discard the
    usage already reported for the enclosing LLM response.
    """

    if not raw_calls:
        return []
    if isinstance(raw_calls, (str, bytes, Mapping)):
        return []
    result: list[ToolCallInput] = []
    for item in raw_calls:
        if isinstance(item, ToolCallInput):
            result.append(item)
            continue
        if not isinstance(item, Mapping):
            continue
        raw_fn = item.get("function")
        if isinstance(raw_fn, Mapping):
            name = clean_id(raw_fn.get("name"), "", max_len=200)
            arguments = raw_fn.get("arguments")
            call_id = item.get("id")
        else:
            name = clean_id(item.get("name"), "", max_len=200)
            arguments = item.get("arguments", item.get("input"))
            call_id = item.get("id") or item.get("call_id")
        if not name:
            continue
        result.append(
            ToolCallInput(
                call_id=str(call_id)[:200] if call_id is not None else None,
                name=name,
                arguments=arguments,
            )
        )
    return result


@dataclass(slots=True)
class LLMRequest:
    """Transient request passed to collector hooks."""

    session_id: str = "unassigned"
    model: str = "unknown"
    messages: list[Any] = field(default_factory=list)
    tools: list[Any] = field(default_factory=list)
    task_id: str = "unassigned"
    provider: str = "unknown"
    request_id: str | None = None
    timestamp: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    memory: Any = None
    retrieved: Any = None


@dataclass(slots=True)
class LLMResponse:
    """Transient response passed to collector hooks.

    ``output_text`` and ``reasoning_text`` are used only to estimate tokens when
    usage is absent, then dropped. They are never stored.
    """

    request_id: str | None = None
    usage: Mapping[str, Any] | None = None
    output_text: str = ""
    reasoning_text: str = ""
    tool_calls: list[Any] = field(default_factory=list)
    finish_reason: str | None = None
    timestamp: str | None = None
    latency_ms: float | None = None
    time_to_first_token_ms: float | None = None
    local_compute_seconds: float | None = None
    status: str = "ok"
    error_class: str | None = None
    model: str | None = None
    provider: str | None = None
    usage_format: str = "auto"
    streamed: bool = False


@dataclass(slots=True)
class RequestRecord:
    """Canonical persisted LLM request record."""

    request_id: str
    session_id: str = "unassigned"
    task_id: str = "unassigned"
    timestamp: str = field(default_factory=now_iso)
    model: str = "unknown"
    provider: str = "unknown"
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    tool_schema_tokens: int = 0
    unused_tool_schema_tokens: int = 0
    called_tool_schema_tokens: int = 0
    tool_result_tokens: int = 0
    tools: list[ToolDefinition] = field(default_factory=list)
    tool_calls: list[ToolCall] = field(default_factory=list)
    context_breakdown: ContextBreakdown = field(default_factory=ContextBreakdown)
    estimated_cost: float | None = None
    currency: str = "USD"
    price_source: str | None = None
    latency_ms: float | None = None
    time_to_first_token_ms: float | None = None
    local_compute_seconds: float | None = None
    is_estimated: bool = True
    usage_source: str = "unknown"
    status: str = "ok"
    error_class: str | None = None
    attempt: int = 1
    retry_of: str | None = None
    retry_reason: str | None = None
    loop_signature: str | None = None
    is_retry: bool = False
    is_loop: bool = False
    finish_reason: str | None = None
    streamed: bool = False
    request_fingerprint: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def total_input_tokens(self) -> int:
        """Uncached input + cache reads + cache writes."""

        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens

    @property
    def total_tokens(self) -> int:
        return self.total_input_tokens + self.output_tokens

    def to_dict(self, *, internal: bool = False) -> dict[str, Any]:
        value: dict[str, Any] = {
            "request_id": self.request_id,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "timestamp": self.timestamp,
            "model": self.model,
            "provider": self.provider,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "tool_schema_tokens": self.tool_schema_tokens,
            "unused_tool_schema_tokens": self.unused_tool_schema_tokens,
            "called_tool_schema_tokens": self.called_tool_schema_tokens,
            "tool_result_tokens": self.tool_result_tokens,
            "tools": [tool.to_dict() for tool in self.tools],
            "tool_calls": [call.to_dict() for call in self.tool_calls],
            "context_breakdown": self.context_breakdown.to_dict(),
            "total_input_tokens": self.total_input_tokens,
            "total_tokens": self.total_tokens,
            "estimated_cost": self.estimated_cost,
            "currency": self.currency,
            "price_source": self.price_source,
            "latency_ms": self.latency_ms,
            "time_to_first_token_ms": self.time_to_first_token_ms,
            "local_compute_seconds": self.local_compute_seconds,
            "is_estimated": self.is_estimated,
            "usage_source": self.usage_source,
            "status": self.status,
            "error_class": self.error_class,
            "attempt": self.attempt,
            "retry_of": self.retry_of,
            "retry_reason": self.retry_reason,
            "loop_signature": self.loop_signature,
            "is_retry": self.is_retry,
            "is_loop": self.is_loop,
            "finish_reason": self.finish_reason,
            "streamed": self.streamed,
            "metadata": self.metadata,
        }
        if internal:
            value["request_fingerprint"] = self.request_fingerprint
        return value

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "RequestRecord":
        if not isinstance(value, Mapping):
            raise LensValidationError("request record must be an object")
        request_id = clean_id(
            value.get("request_id") or value.get("id"), "", max_len=200
        )
        if not request_id:
            raise LensValidationError("request_id is required")
        tool_schema_tokens = nonneg_int(value.get("tool_schema_tokens"), "tool_schema_tokens")
        tools: list[ToolDefinition] = []
        raw_tools = value.get("tools") or []
        if isinstance(raw_tools, Sequence) and not isinstance(raw_tools, (str, bytes)):
            for raw_tool in raw_tools:
                try:
                    tools.append(ToolDefinition.from_mapping(raw_tool))
                except LensValidationError:
                    continue
        calls: list[ToolCall] = []
        raw_calls = value.get("tool_calls") or []
        if isinstance(raw_calls, Sequence) and not isinstance(raw_calls, (str, bytes)):
            for raw_call in raw_calls:
                try:
                    calls.append(ToolCall.from_mapping(raw_call))
                except LensValidationError:
                    continue
        if tools and not tool_schema_tokens:
            tool_schema_tokens = sum(tool.schema_tokens for tool in tools)
        called = {call.name for call in calls}
        called_schema = sum(tool.schema_tokens for tool in tools if tool.name in called)
        unused_schema = (
            nonneg_int(value.get("unused_tool_schema_tokens"), "unused_tool_schema_tokens")
            if "unused_tool_schema_tokens" in value
            else max(tool_schema_tokens - called_schema, 0)
        )
        metadata = value.get("metadata")
        if not isinstance(metadata, Mapping):
            metadata = {}
        attempt = nonneg_int(value.get("attempt", 1), "attempt")
        return cls(
            request_id=request_id,
            session_id=clean_id(value.get("session_id"), "unassigned"),
            task_id=clean_id(value.get("task_id"), "unassigned"),
            timestamp=normalize_timestamp(value.get("timestamp")),
            model=clean_id(value.get("model"), "unknown"),
            provider=clean_id(value.get("provider"), "unknown"),
            input_tokens=nonneg_int(value.get("input_tokens"), "input_tokens"),
            output_tokens=nonneg_int(value.get("output_tokens"), "output_tokens"),
            cache_read_tokens=nonneg_int(value.get("cache_read_tokens"), "cache_read_tokens"),
            cache_write_tokens=nonneg_int(value.get("cache_write_tokens"), "cache_write_tokens"),
            reasoning_tokens=nonneg_int(value.get("reasoning_tokens"), "reasoning_tokens"),
            tool_schema_tokens=tool_schema_tokens,
            unused_tool_schema_tokens=unused_schema,
            called_tool_schema_tokens=called_schema,
            tool_result_tokens=nonneg_int(value.get("tool_result_tokens"), "tool_result_tokens"),
            tools=tools,
            tool_calls=calls,
            context_breakdown=ContextBreakdown.from_mapping(value.get("context_breakdown")),
            estimated_cost=optional_nonneg_float(value.get("estimated_cost"), "estimated_cost"),
            currency=clean_id(value.get("currency"), "USD", max_len=12),
            price_source=(str(value.get("price_source"))[:200] if value.get("price_source") else None),
            latency_ms=optional_nonneg_float(value.get("latency_ms"), "latency_ms"),
            time_to_first_token_ms=optional_nonneg_float(
                value.get("time_to_first_token_ms"), "time_to_first_token_ms"
            ),
            local_compute_seconds=optional_nonneg_float(
                value.get("local_compute_seconds"), "local_compute_seconds"
            ),
            is_estimated=bool(value.get("is_estimated", True)),
            usage_source=clean_id(value.get("usage_source"), "unknown", max_len=100),
            status=clean_id(value.get("status"), "ok", max_len=32),
            error_class=(clean_id(value.get("error_class"), "", max_len=100) or None),
            attempt=max(attempt, 1),
            retry_of=(clean_id(value.get("retry_of"), "", max_len=200) or None),
            retry_reason=(clean_id(value.get("retry_reason"), "", max_len=100) or None),
            loop_signature=(str(value.get("loop_signature"))[:128] if value.get("loop_signature") else None),
            is_retry=bool(value.get("is_retry", False)),
            is_loop=bool(value.get("is_loop", False)),
            finish_reason=(clean_id(value.get("finish_reason"), "", max_len=100) or None),
            streamed=bool(value.get("streamed", False)),
            request_fingerprint=(str(value.get("request_fingerprint"))[:128] if value.get("request_fingerprint") else None),
            metadata=safe_metadata(metadata),
        )
