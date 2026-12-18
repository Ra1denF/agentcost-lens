"""Adapters for OpenAI-compatible, Anthropic, Ollama and vLLM payload shapes.

These helpers only transform transient data. They never persist prompts or
outputs; ``StreamAccumulator`` keeps bounded text transiently solely to make a
tokenizer estimate when a stream does not include a usage chunk.
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

from .models import LLMRequest, LLMResponse, clean_id, safe_metadata
from .tokens import compact_json


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, (list, tuple)):
        return list(value)
    return []


def _text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        texts: list[str] = []
        for part in content:
            if isinstance(part, str):
                texts.append(part)
            elif isinstance(part, Mapping):
                text = part.get("text")
                if isinstance(text, str):
                    texts.append(text)
        return "".join(texts)
    return ""


def _safe_top_metadata(payload: Mapping[str, Any]) -> dict[str, Any]:
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), Mapping) else {}
    result = dict(metadata)
    for key in (
        "client",
        "feature",
        "environment",
        "source",
        "route",
        "endpoint",
        "sdk",
        "tags",
        "request_kind",
        "finish_reason",
    ):
        if key in payload and key not in result:
            result[key] = payload[key]
    return safe_metadata(result)


def llm_request_from_payload(
    payload: Mapping[str, Any],
    *,
    session_id: str = "unassigned",
    task_id: str = "unassigned",
    provider: str = "openai",
    request_id: str | None = None,
    timestamp: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> LLMRequest:
    """Build a transient LLMRequest from a chat, Responses API or Ollama body."""

    if not isinstance(payload, Mapping):
        payload = {}
    messages: list[Any] = []
    raw_messages = payload.get("messages")
    if isinstance(raw_messages, (list, tuple)):
        messages.extend(raw_messages)
    elif isinstance(raw_messages, str):
        messages.append({"role": "user", "content": raw_messages})
    if "input" in payload:
        instructions = payload.get("instructions")
        if isinstance(instructions, str) and instructions:
            messages.insert(0, {"role": "system", "content": instructions})
        raw_input = payload.get("input")
        if isinstance(raw_input, str):
            messages.append({"role": "user", "content": raw_input})
        elif isinstance(raw_input, (list, tuple)):
            for item in raw_input:
                if isinstance(item, str):
                    messages.append({"role": "user", "content": item})
                elif isinstance(item, Mapping):
                    if item.get("role") in {"system", "developer", "user", "assistant", "tool"}:
                        messages.append(item)
                    elif item.get("type") == "function_call_output":
                        messages.append(
                            {"role": "tool", "content": item.get("output"), "tool_call_id": item.get("call_id")}
                        )
                    elif item.get("type") == "function_call":
                        messages.append(
                            {
                                "role": "assistant",
                                "tool_calls": [
                                    {
                                        "id": item.get("call_id") or item.get("id"),
                                        "type": "function",
                                        "function": {
                                            "name": item.get("name"),
                                            "arguments": item.get("arguments"),
                                        },
                                    }
                                ],
                            }
                        )
                    else:
                        messages.append({"role": "user", "content": item})
    elif "prompt" in payload and isinstance(payload.get("prompt"), str):  # legacy completion
        messages.append({"role": "user", "content": payload["prompt"]})

    raw_tools = _as_list(payload.get("tools"))
    for legacy_fn in _as_list(payload.get("functions")):
        if isinstance(legacy_fn, Mapping):
            raw_tools.append({"type": "function", "function": legacy_fn})
    context = payload.get("context") if isinstance(payload.get("context"), Mapping) else {}
    memory = payload.get("memory", context.get("memory"))
    retrieved = payload.get("retrieved", payload.get("retrieved_context", context.get("retrieved")))
    merged_metadata = _safe_top_metadata(payload)
    if isinstance(metadata, Mapping):
        merged_metadata.update(safe_metadata(metadata))
    return LLMRequest(
        session_id=clean_id(session_id, "unassigned"),
        task_id=clean_id(task_id, "unassigned"),
        model=clean_id(payload.get("model"), "unknown"),
        provider=clean_id(provider, "unknown", max_len=64),
        request_id=request_id,
        timestamp=timestamp,
        messages=messages,
        tools=raw_tools,
        metadata=merged_metadata,
        memory=memory,
        retrieved=retrieved,
    )


def _number_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number < 0 or number in (float("inf"), float("-inf")):
        return None
    return number


def _parse_responses_payload(payload: Mapping[str, Any]) -> tuple[str, str, list[dict[str, Any]], str | None, str]:
    output_text_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for item in _as_list(payload.get("output")):
        if not isinstance(item, Mapping):
            continue
        item_type = str(item.get("type", ""))
        if item_type == "message":
            for part in _as_list(item.get("content")):
                if isinstance(part, Mapping) and isinstance(part.get("text"), str):
                    output_text_parts.append(part["text"])
        elif item_type == "function_call":
            tool_calls.append(
                {
                    "id": item.get("call_id") or item.get("id"),
                    "type": "function",
                    "function": {
                        "name": item.get("name", ""),
                        "arguments": item.get("arguments", ""),
                    },
                }
            )
        elif item_type in {"reasoning", "reasoning_summary"}:
            for key in ("text", "summary"):
                value = item.get(key)
                if isinstance(value, str):
                    reasoning_parts.append(value)
                elif isinstance(value, (list, tuple)):
                    for part in value:
                        if isinstance(part, Mapping) and isinstance(part.get("text"), str):
                            reasoning_parts.append(part["text"])
                        elif isinstance(part, str):
                            reasoning_parts.append(part)
    output_text = payload.get("output_text")
    if not isinstance(output_text, str) or not output_text:
        output_text = "".join(output_text_parts)
    finish_reason = None
    incomplete = payload.get("incomplete_details")
    if isinstance(incomplete, Mapping) and incomplete.get("reason"):
        finish_reason = str(incomplete["reason"])
    if not finish_reason and isinstance(payload.get("status"), str):
        finish_reason = str(payload["status"])
    status = str(payload.get("status", "completed"))
    error_class: str | None = None
    if status in {"failed", "cancelled", "error"}:
        error = payload.get("error")
        if isinstance(error, Mapping):
            error_class = clean_id(error.get("code") or error.get("type") or "response_error", "response_error", max_len=100)
        else:
            error_class = clean_id(status, "response_error", max_len=100)
    return output_text, "".join(reasoning_parts), tool_calls, finish_reason, error_class or ""


def llm_response_from_payload(
    payload: Mapping[str, Any],
    *,
    request_id: str | None,
    provider: str = "openai",
    latency_ms: float | None = None,
    time_to_first_token_ms: float | None = None,
    local_compute_seconds: float | None = None,
    status: str = "ok",
    streamed: bool = False,
    timestamp: str | None = None,
    error_class: str | None = None,
) -> LLMResponse:
    """Parse a non-stream response body or a completed response object."""

    if not isinstance(payload, Mapping):
        return LLMResponse(
            request_id=request_id,
            latency_ms=latency_ms,
            time_to_first_token_ms=time_to_first_token_ms,
            local_compute_seconds=local_compute_seconds,
            status=status if status != "ok" else "error",
            error_class=error_class or "invalid_response_payload",
            provider=provider,
            streamed=streamed,
            timestamp=timestamp,
        )
    effective_status = status
    effective_error = error_class
    error = payload.get("error")
    if isinstance(error, Mapping) and status == "ok" and not payload.get("choices") and not payload.get("output"):
        effective_status = "error"
        effective_error = clean_id(error.get("code") or error.get("type") or "api_error", "api_error", max_len=100)
    elif error and status == "ok" and not payload.get("choices") and not payload.get("output"):
        effective_status = "error"
        effective_error = clean_id(error, "api_error", max_len=100)

    usage = payload.get("usage") if isinstance(payload.get("usage"), Mapping) else None
    output_text = ""
    reasoning_text = ""
    tool_calls: list[Any] = []
    finish_reason: str | None = None
    usage_format = "auto"

    # Ollama native /api/chat or /api/generate response.
    is_ollama_native = (
        "message" in payload
        and any(key in payload for key in ("eval_count", "done", "prompt_eval_count", "total_duration"))
    ) or (
        "response" in payload
        and isinstance(payload.get("response"), str)
        and any(key in payload for key in ("eval_count", "done", "prompt_eval_count"))
    )
    if is_ollama_native:
        message = payload.get("message") if isinstance(payload.get("message"), Mapping) else {}
        output_text = _text_from_content(message.get("content", payload.get("response", "")))
        reasoning_text = _text_from_content(message.get("thinking", message.get("reasoning", "")))
        tool_calls = _as_list(message.get("tool_calls"))
        finish_reason = str(payload.get("done_reason")) if payload.get("done_reason") else None
        usage = {
            key: payload[key]
            for key in (
                "prompt_eval_count",
                "eval_count",
                "total_duration",
                "load_duration",
                "prompt_eval_duration",
                "eval_duration",
                "local_compute_seconds",
            )
            if key in payload
        }
        usage_format = "ollama"
    # OpenAI Responses API (also completed objects inside Responses SSE).
    elif payload.get("object") == "response" or (
        "output" in payload and isinstance(payload.get("output"), (list, tuple)) and "choices" not in payload and "message" not in payload
    ):
        output_text, reasoning_text, tool_calls, finish_reason, response_error = _parse_responses_payload(payload)
        if response_error and effective_status == "ok":
            effective_status = "error"
            effective_error = effective_error or response_error
    # Anthropic Messages API.
    elif payload.get("type") == "message" and isinstance(payload.get("content"), (list, tuple)):
        text_parts: list[str] = []
        for block in _as_list(payload.get("content")):
            if not isinstance(block, Mapping):
                continue
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                text_parts.append(block["text"])
            elif block.get("type") == "tool_use":
                tool_calls.append(
                    {
                        "id": block.get("id"),
                        "type": "function",
                        "function": {
                            "name": block.get("name", ""),
                            "arguments": block.get("input", {}),
                        },
                    }
                )
            elif block.get("type") == "thinking" and isinstance(block.get("thinking"), str):
                reasoning_text += block["thinking"]
        output_text = "".join(text_parts)
        finish_reason = str(payload.get("stop_reason")) if payload.get("stop_reason") else None
        usage_format = "anthropic"
    else:
        choices = _as_list(payload.get("choices"))
        if choices and isinstance(choices[0], Mapping):
            choice = choices[0]
            finish_reason = str(choice.get("finish_reason")) if choice.get("finish_reason") is not None else None
            message = choice.get("message") if isinstance(choice.get("message"), Mapping) else {}
            output_text = _text_from_content(message.get("content", ""))
            reasoning_text = _text_from_content(message.get("reasoning_content", message.get("reasoning", "")))
            tool_calls = _as_list(message.get("tool_calls"))
            legacy_call = message.get("function_call")
            if isinstance(legacy_call, Mapping):
                tool_calls.append({"type": "function", "function": legacy_call})
        elif "content" in payload and isinstance(payload.get("content"), str):
            # Anthropic-like error/simple body fallback.
            output_text = payload["content"]

    if local_compute_seconds is None:
        local_compute_seconds = _number_or_none(payload.get("local_compute_seconds"))
    if time_to_first_token_ms is None:
        timings = payload.get("timings")
        if isinstance(timings, Mapping):
            time_to_first_token_ms = _number_or_none(timings.get("time_to_first_token_ms"))

    return LLMResponse(
        request_id=request_id,
        usage=usage,
        output_text=output_text,
        reasoning_text=reasoning_text,
        tool_calls=tool_calls,
        finish_reason=finish_reason,
        timestamp=timestamp,
        latency_ms=latency_ms,
        time_to_first_token_ms=time_to_first_token_ms,
        local_compute_seconds=local_compute_seconds,
        status=effective_status,
        error_class=effective_error,
        model=(str(payload.get("model")) if payload.get("model") else None),
        provider=provider,
        usage_format=usage_format,
        streamed=streamed,
    )


class StreamAccumulator:
    """Incrementally parse SSE output for usage, tool calls and fallback estimates.

    Text/argument accumulation is capped by ``max_output_chars`` and exists only
    in memory. It is discarded after the final record is built.
    """

    def __init__(self, *, max_output_chars: int = 500_000) -> None:
        self.max_output_chars = max(int(max_output_chars), 1000)
        self._budget = self.max_output_chars
        self.usage: Mapping[str, Any] | None = None
        self._output_parts: list[str] = []
        self._reasoning_parts: list[str] = []
        self._tool_calls: dict[int, dict[str, Any]] = {}
        self._response_tool_calls: dict[str, dict[str, Any]] = {}
        self.finish_reason: str | None = None
        self.model: str | None = None
        self.complete_response: Mapping[str, Any] | None = None
        self.error_class: str | None = None
        self._buffer = ""
        self._raw_event = False
        self.local_compute_seconds: float | None = None

    def _bounded_append(self, target: list[str], text: Any) -> None:
        if not isinstance(text, str) or not text or self._budget <= 0:
            return
        piece = text[: self._budget]
        target.append(piece)
        self._budget -= len(piece)

    def feed_bytes(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._buffer += chunk.decode("utf-8", errors="replace")
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._feed_line(line.rstrip("\r"))

    def finish_buffer(self) -> None:
        if self._buffer:
            line = self._buffer.rstrip("\r\n")
            self._buffer = ""
            self._feed_line(line)

    def _feed_line(self, line: str) -> None:
        if not line:
            return
        if line.startswith(":"):
            return
        if line.startswith("data:"):
            self._raw_event = False
            data = line[5:].strip()
            if not data or data == "[DONE]":
                return
            try:
                obj = json.loads(data)
            except ValueError:
                return
            if isinstance(obj, Mapping):
                self.feed_event(obj)
            return
        # Some local gateways use newline-delimited JSON instead of SSE framing.
        if line.lstrip().startswith("{"):
            try:
                obj = json.loads(line)
            except ValueError:
                return
            if isinstance(obj, Mapping):
                self._raw_event = True
                self.feed_event(obj)

    def feed_event(self, obj: Mapping[str, Any]) -> None:
        if isinstance(obj.get("usage"), Mapping):
            self.usage = obj["usage"]
        if obj.get("model"):
            self.model = str(obj["model"])
        error = obj.get("error")
        if isinstance(error, Mapping):
            self.error_class = clean_id(error.get("code") or error.get("type") or "stream_error", "stream_error", max_len=100)
        elif error:
            self.error_class = clean_id(error, "stream_error", max_len=100)
        response = obj.get("response")
        if isinstance(response, Mapping):
            # Responses API completed event.
            self.complete_response = response
            if isinstance(response.get("usage"), Mapping):
                self.usage = response["usage"]
            if response.get("model"):
                self.model = str(response["model"])
            if response.get("status") in {"completed", "incomplete", "failed"}:
                return

        event_type = str(obj.get("type", ""))
        if event_type == "response.output_text.delta":
            self._bounded_append(self._output_parts, obj.get("delta"))
            return
        if event_type in {"response.reasoning_text.delta", "response.reasoning_summary_text.delta"}:
            self._bounded_append(self._reasoning_parts, obj.get("delta"))
            return
        if event_type == "response.output_item.added":
            item = obj.get("item")
            if isinstance(item, Mapping) and item.get("type") == "function_call":
                key = str(item.get("id") or item.get("call_id") or len(self._response_tool_calls))
                self._response_tool_calls[key] = {
                    "id": item.get("call_id") or item.get("id"),
                    "type": "function",
                    "function": {
                        "name": str(item.get("name", ""))[:200],
                        "arguments": str(item.get("arguments", "") or ""),
                    },
                }
            return
        if event_type == "response.function_call_arguments.delta":
            key = str(obj.get("item_id") or obj.get("call_id") or "")
            if key in self._response_tool_calls:
                current = self._response_tool_calls[key]["function"]["arguments"]
                delta = obj.get("delta")
                if isinstance(delta, str) and len(current) < 262_144:
                    self._response_tool_calls[key]["function"]["arguments"] = current + delta[: 262_144 - len(current)]
            return

        choices = obj.get("choices")
        if not isinstance(choices, (list, tuple)):
            return
        for choice in choices:
            if not isinstance(choice, Mapping):
                continue
            if choice.get("finish_reason") is not None:
                self.finish_reason = str(choice["finish_reason"])
            delta = choice.get("delta")
            if not isinstance(delta, Mapping):
                # Non-stream-shaped payload in a proxy chunk.
                delta = choice.get("message") if isinstance(choice.get("message"), Mapping) else {}
            content = delta.get("content")
            if isinstance(content, str):
                self._bounded_append(self._output_parts, content)
            elif isinstance(content, (list, tuple)):
                self._bounded_append(self._output_parts, _text_from_content(content))
            reasoning = delta.get("reasoning_content", delta.get("reasoning"))
            if isinstance(reasoning, str):
                self._bounded_append(self._reasoning_parts, reasoning)
            raw_tool_calls = delta.get("tool_calls")
            if isinstance(raw_tool_calls, (list, tuple)):
                for position, raw_call in enumerate(raw_tool_calls):
                    if not isinstance(raw_call, Mapping):
                        continue
                    index = raw_call.get("index", position)
                    try:
                        index = int(index)
                    except (TypeError, ValueError):
                        index = position
                    target = self._tool_calls.setdefault(
                        index,
                        {
                            "id": None,
                            "type": "function",
                            "function": {"name": "", "arguments": ""},
                        },
                    )
                    if raw_call.get("id"):
                        target["id"] = str(raw_call["id"])[:200]
                    fn = raw_call.get("function")
                    if isinstance(fn, Mapping):
                        name_delta = fn.get("name")
                        if isinstance(name_delta, str) and len(target["function"]["name"]) < 200:
                            target["function"]["name"] = (
                                target["function"]["name"] + name_delta
                            )[:200]
                        arg_delta = fn.get("arguments")
                        if isinstance(arg_delta, Mapping):
                            arg_delta = compact_json(arg_delta)
                        if isinstance(arg_delta, str):
                            current = target["function"]["arguments"]
                            if len(current) < 262_144:
                                target["function"]["arguments"] = current + arg_delta[: 262_144 - len(current)]

    def to_response(
        self,
        *,
        request_id: str,
        provider: str = "openai",
        latency_ms: float | None = None,
        time_to_first_token_ms: float | None = None,
        status: str = "ok",
        timestamp: str | None = None,
    ) -> LLMResponse:
        self.finish_buffer()
        if self.complete_response is not None:
            complete = dict(self.complete_response)
            if not isinstance(complete.get("usage"), Mapping) and self.usage is not None:
                complete["usage"] = dict(self.usage)
            response = llm_response_from_payload(
                complete,
                request_id=request_id,
                provider=provider,
                latency_ms=latency_ms,
                time_to_first_token_ms=time_to_first_token_ms,
                status=status if status != "ok" else ("error" if self.error_class else "ok"),
                streamed=True,
                timestamp=timestamp,
                error_class=self.error_class,
            )
            if not response.output_text and self._output_parts:
                response.output_text = "".join(self._output_parts)
            return response
        calls = list(self._tool_calls.values())
        calls.extend(self._response_tool_calls.values())
        return LLMResponse(
            request_id=request_id,
            usage=self.usage,
            output_text="".join(self._output_parts),
            reasoning_text="".join(self._reasoning_parts),
            tool_calls=calls,
            finish_reason=self.finish_reason,
            timestamp=timestamp,
            latency_ms=latency_ms,
            time_to_first_token_ms=time_to_first_token_ms,
            local_compute_seconds=self.local_compute_seconds,
            status=status if status != "ok" else ("error" if self.error_class else "ok"),
            error_class=self.error_class,
            model=self.model,
            provider=provider,
            usage_format="auto",
            streamed=True,
        )

