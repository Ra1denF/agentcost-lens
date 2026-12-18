"""Optional, guarded local small-model enrichment.

Default state is off. The module never participates in token, cost or savings
statistics; it only generates an advisory summary from aggregate metadata.
Only loopback model endpoints are allowed unless the operator explicitly opts in.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import queue
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping
from urllib.parse import urlsplit

from .config import LensConfig
from .db import Database
from .models import clean_id, now_iso
from .pricing import PriceTable
from .reports import build_report
from .tokens import TokenCounter, get_tokenizer

_MAX_MODEL_RESPONSE_BYTES = 1_000_000
_MAX_ENDPOINT_HISTORY_ITEMS = 4

SYSTEM_PROMPT = """你是 AgentCost Lens 的可选本地分析小模型。你只做语义归纳、异常解释和建议摘要，不是统计器。
你只会收到聚合元数据 JSON（数值、规则发现标题和工具名的计数），不会收到 prompt、response、工具参数或用户原文。
规则：
1. 不要自行计算、推断或编造 Token 数、百分比、费用、节省金额或价格。只能复述快照中已经存在的数字，并保留其“估算/上限”限定。
2. 异常只能基于快照中的证据；证据不足时明确说“当前快照不足以判断”。不要猜测原因。
3. 建议必须可人工执行、低风险，不自动修改任何 Agent 配置、工具或价格表。
4. 只输出一个严格 JSON 对象，不要 Markdown、代码块或额外解释。格式：
   {"summary": "不超过 220 字的中文摘要", "anomalies": ["最多3条，每条不超过160字"], "suggestions": ["最多3条，每条不超过160字"]}
5. 如果快照里没有明显异常，anomalies 返回空数组。不要输出 URL、凭据或与快照无关的内容。"""


class EnrichmentTransportError(RuntimeError):
    def __init__(self, error_class: str) -> None:
        super().__init__(error_class)
        self.error_class = error_class


class EndpointNotAllowed(ValueError):
    pass


@dataclass(slots=True)
class _ModelReply:
    text: str
    input_tokens: int | None
    output_tokens: int | None
    inference_seconds: float


def validate_endpoint(endpoint: str, *, allow_remote: bool = False) -> tuple[str, bool]:
    """Validate a local model endpoint and return ``(host, is_loopback)``."""

    text = str(endpoint or "").strip()
    try:
        parsed = urlsplit(text)
        _ = parsed.port
    except ValueError as exc:
        raise EndpointNotAllowed("invalid endpoint URL") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise EndpointNotAllowed("endpoint must be an http:// or https:// URL with a host")
    if parsed.username is not None or parsed.password is not None:
        raise EndpointNotAllowed("credentials in endpoint URLs are not supported")
    if parsed.query or parsed.fragment:
        raise EndpointNotAllowed("endpoint URL must not contain a query or fragment")
    host = parsed.hostname.rstrip(".").lower()
    is_loopback = host == "localhost"
    if not is_loopback:
        try:
            is_loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            is_loopback = False
    if not is_loopback and not allow_remote:
        raise EndpointNotAllowed(
            "remote endpoint blocked: only loopback endpoints are allowed by default "
            "(set enrichment.allow_remote_endpoint or --allow-remote-endpoint explicitly)"
        )
    return parsed.hostname, is_loopback


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


def _post_json(url: str, payload: Mapping[str, Any], timeout: float) -> Mapping[str, Any]:
    # Disable environment HTTP proxies so loopback model traffic never detours
    # through a corporate proxy and remote endpoints are contacted directly.
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect()
    )
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 200))
            raw = response.read(_MAX_MODEL_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        code = int(exc.code or 0)
        try:
            exc.close()
        except Exception:
            pass
        raise EnrichmentTransportError(f"http_{code}") from None
    except (socket.timeout, TimeoutError):
        raise EnrichmentTransportError("timeout") from None
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (socket.timeout, TimeoutError)):
            raise EnrichmentTransportError("timeout") from None
        raise EnrichmentTransportError("connection_error") from None
    except Exception:
        raise EnrichmentTransportError("transport_error") from None
    if status < 200 or status >= 300:
        raise EnrichmentTransportError(f"http_{status}")
    if len(raw) > _MAX_MODEL_RESPONSE_BYTES:
        raise EnrichmentTransportError("response_too_large")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise EnrichmentTransportError("invalid_json") from None
    if not isinstance(parsed, Mapping):
        raise EnrichmentTransportError("invalid_response_shape")
    return parsed


def _strict_token(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    number = int(value)
    return number if number >= 0 else None


def _seconds(value: Any, *, divisor: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    number = float(value)
    if number != number or number < 0 or number in (float("inf"), float("-inf")):
        return 0.0
    return number / divisor


def _call_ollama(
    endpoint: str, model: str, messages: list[dict[str, str]], timeout: float
) -> _ModelReply:
    base = endpoint.rstrip("/")
    url = base if base.endswith("/api/chat") else base + "/api/chat"
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        "format": "json",
        "options": {"temperature": 0, "num_predict": 320},
    }
    data = _post_json(url, payload, timeout)
    message = data.get("message")
    if not isinstance(message, Mapping) or not isinstance(message.get("content"), str):
        raise EnrichmentTransportError("invalid_response_shape")
    input_tokens = _strict_token(data.get("prompt_eval_count"))
    output_tokens = _strict_token(data.get("eval_count"))
    prompt_ns = data.get("prompt_eval_duration")
    eval_ns = data.get("eval_duration")
    inference_seconds = 0.0
    if isinstance(prompt_ns, (int, float)) or isinstance(eval_ns, (int, float)):
        inference_seconds = _seconds(prompt_ns, divisor=1_000_000_000) + _seconds(
            eval_ns, divisor=1_000_000_000
        )
    elif "total_duration" in data:
        inference_seconds = _seconds(data.get("total_duration"), divisor=1_000_000_000)
    return _ModelReply(
        text=str(message["content"]),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        inference_seconds=inference_seconds,
    )


def _call_llamacpp(
    endpoint: str, model: str, messages: list[dict[str, str]], timeout: float
) -> _ModelReply:
    base = endpoint.rstrip("/")
    if base.endswith("/chat/completions"):
        url = base
    elif base.endswith("/v1"):
        url = base + "/chat/completions"
    else:
        url = base + "/v1/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0,
        "max_tokens": 360,
        "stream": False,
    }
    data = _post_json(url, payload, timeout)
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
        raise EnrichmentTransportError("invalid_response_shape")
    message = choices[0].get("message")
    if not isinstance(message, Mapping) or not isinstance(message.get("content"), str):
        raise EnrichmentTransportError("invalid_response_shape")
    usage = data.get("usage") if isinstance(data.get("usage"), Mapping) else {}
    input_tokens = _strict_token(usage.get("prompt_tokens"))
    output_tokens = _strict_token(usage.get("completion_tokens"))
    timings = data.get("timings") if isinstance(data.get("timings"), Mapping) else {}
    inference_seconds = 0.0
    if "predicted_ms" in timings or "prompt_ms" in timings:
        inference_seconds = _seconds(timings.get("predicted_ms"), divisor=1000.0) + _seconds(
            timings.get("prompt_ms"), divisor=1000.0
        )
    return _ModelReply(
        text=str(message["content"]),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        inference_seconds=inference_seconds,
    )


def _clean_model_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = "".join(ch if (ch.isprintable() or ch.isspace()) else " " for ch in value)
    cleaned = " ".join(cleaned.split())
    return cleaned[:limit]


def parse_model_output(raw_text: str, *, max_output_chars: int = 4000) -> tuple[str, list[str], list[str]]:
    """Validate and bound model-produced advisory text; reject malformed output."""

    text = (raw_text or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("model output is not a JSON object")
    try:
        parsed = json.loads(text[start : end + 1])
    except ValueError as exc:
        raise ValueError("model output is not valid JSON") from exc
    if not isinstance(parsed, Mapping):
        raise ValueError("model output must be a JSON object")
    summary = _clean_model_text(parsed.get("summary"), min(max_output_chars, 600))
    if not summary:
        raise ValueError("model output is missing summary")
    limits = max_output_chars
    anomalies: list[str] = []
    suggestions: list[str] = []
    for source, target in ((parsed.get("anomalies"), anomalies), (parsed.get("suggestions"), suggestions)):
        if isinstance(source, list):
            for item in source:
                cleaned = _clean_model_text(item, min(limits, 400))
                if cleaned and len(target) < 3:
                    target.append(cleaned)
                if len(target) >= 3:
                    break
    return summary, anomalies, suggestions


def build_enrichment_snapshot(report: Mapping[str, Any]) -> dict[str, Any]:
    """Small aggregate-only payload safe to send to the optional local model."""

    totals = report.get("totals", {})
    total_keys = (
        "requests",
        "measured_usage_requests",
        "estimated_usage_requests",
        "priced_requests",
        "unpriced_requests",
        "error_requests",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "total_input_tokens",
        "total_tokens",
        "tool_schema_tokens",
        "unused_tool_schema_tokens",
        "called_tool_schema_tokens",
        "context_waste_rate",
        "cache_hit_rate",
        "cache_read_share",
        "tool_schema_token_share",
        "unused_schema_token_share",
        "estimated_cost",
        "unused_schema_cost_estimate",
        "retry_loop_requests",
        "retry_requests",
        "loop_requests",
        "retry_loop_cost",
        "failed_tool_calls",
        "local_compute_seconds",
        "latency_ms_avg",
        "context_system",
        "context_tools",
        "context_history",
        "context_memory",
        "context_retrieved",
        "context_coverage",
    )
    totals_snapshot = {key: totals.get(key) for key in total_keys if key in totals}
    tools = report.get("tools", [])
    top_tools = sorted(
        tools,
        key=lambda t: (-int(t.get("unused_schema_tokens", 0)), -float(t.get("allocated_cost", 0)), str(t.get("tool_name", ""))),
    )[:8]
    tool_names_snapshot = [
        {
            "tool": str(tool.get("tool_name", ""))[:80],
            "injections": tool.get("injections", 0),
            "calls": tool.get("calls", 0),
            "unused_schema_tokens": tool.get("unused_schema_tokens", 0),
            "unused_schema_cost_estimate": tool.get("unused_schema_cost_estimate"),
            "allocated_cost": tool.get("allocated_cost", 0.0),
            "failed_calls": tool.get("failed_calls", 0),
        }
        for tool in top_tools
    ]
    findings = [
        {
            "id": str(f.get("id", ""))[:60],
            "severity": str(f.get("severity", ""))[:20],
            "title": str(f.get("title", ""))[:240],
            "savings_tokens": f.get("savings_tokens"),
            "savings_cost_estimate": f.get("savings_cost_estimate"),
        }
        for f in report.get("findings", [])
        if isinstance(f, Mapping)
    ]
    return {
        "schema": "agentcost-lens.enrichment-snapshot.v1",
        "currency": report.get("currency", "USD"),
        "totals": totals_snapshot,
        "tools": tool_names_snapshot,
        "rule_findings": findings,
        "tokenizer": report.get("tokenizer"),
        "privacy": "aggregate metadata only; no prompts, responses, arguments, timestamps or session identifiers",
    }


def _messages_for_snapshot(snapshot: Mapping[str, Any]) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": "请只根据以下聚合快照生成摘要、异常解释和建议，输出严格 JSON：\n"
            + json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")),
        },
    ]


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _effective_daily_cap(config: LensConfig) -> int:
    return min(int(config.enrichment.daily_limit), int(config.guardrails.max_daily_enrichment_calls))


def _refresh_enrichment_metrics(db: Database) -> None:
    """Write a new self-monitor snapshot after manual/background enrichment."""

    latest = db.latest_metrics() or {}
    tokens_total, gpu_total = db.enrichment_overhead_totals()
    details = dict(latest.get("details") or {})
    state = db.get_degrade_state()
    details.update(
        {
            "degraded": bool(state.get("degraded")),
            "degrade_reason": state.get("reason"),
            "degrade_metric": state.get("metric"),
            "enrichment_snapshot": True,
        }
    )
    db.record_metrics(
        overhead_tokens=float(tokens_total),
        overhead_latency_ms=float(latest.get("plugin_overhead_latency_ms", 0.0)),
        overhead_gpu_seconds=float(gpu_total),
        queue_depth=int(latest.get("queue_depth", 0)),
        dropped_events=int(latest.get("dropped_events", 0)),
        recorded_requests=int(latest.get("recorded_requests", 0)),
        details=details,
    )


def _set_degrade_if_breached(db: Database, config: LensConfig, *, calls: int, tokens: int) -> dict[str, Any]:
    state = db.get_degrade_state()
    if state.get("degraded"):
        return state
    guard = config.guardrails
    effective_calls = _effective_daily_cap(config)
    if calls >= effective_calls:
        state = db.set_degrade_state(
            reason=(
                f"daily local enrichment calls reached cap {calls}/{effective_calls}; "
                "optional LLM enrichment disabled, deterministic rules remain active"
            ),
            metric="daily_enrichment_calls",
        )
    elif tokens >= int(guard.max_daily_enrichment_tokens):
        state = db.set_degrade_state(
            reason=(
                f"daily local enrichment tokens reached limit {tokens}/{guard.max_daily_enrichment_tokens}; "
                "optional LLM enrichment disabled, deterministic rules remain active"
            ),
            metric="daily_enrichment_tokens",
        )
    else:
        _, gpu_total = db.enrichment_overhead_totals()
        if gpu_total > guard.max_total_overhead_gpu_seconds:
            state = db.set_degrade_state(
                reason=(
                    f"local enrichment inference seconds {gpu_total:.3f}s exceed limit "
                    f"{guard.max_total_overhead_gpu_seconds:.3f}s; optional LLM enrichment disabled"
                ),
                metric="plugin_overhead_gpu_seconds",
            )
        elif db.storage_mb() > guard.max_storage_mb:
            state = db.set_degrade_state(
                reason=(
                    f"storage {db.storage_mb():.3f} MB exceeds limit {guard.max_storage_mb:.3f} MB; "
                    "optional LLM enrichment disabled, deterministic rules remain active"
                ),
                metric="plugin_storage_mb",
            )
        else:
            latest = db.latest_metrics()
            if latest is not None and float(latest.get("plugin_overhead_latency_ms", 0.0)) > guard.max_total_overhead_latency_ms:
                state = db.set_degrade_state(
                    reason=(
                        f"cumulative hook latency {latest['plugin_overhead_latency_ms']:.3f} ms exceeds limit "
                        f"{guard.max_total_overhead_latency_ms:.3f} ms; optional LLM enrichment disabled"
                    ),
                    metric="plugin_overhead_latency_ms",
                )
    return db.get_degrade_state()


def _estimate_messages_tokens(messages: list[dict[str, str]], tokenizer: TokenCounter) -> int:
    return sum(tokenizer.count_text(str(message.get("content", ""))) for message in messages)


def enrich_session(
    config: LensConfig,
    db: Database,
    session_id: str,
    price_table: PriceTable | None = None,
    *,
    manual: bool = False,
    tokenizer: TokenCounter | None = None,
) -> dict[str, Any]:
    """Run one guardrailed enrichment. Never raises for expected runtime errors.

    Returns a dict with ``status`` in ``ok``, ``ok_estimated``, ``skipped`` or
    ``error``. Only actual model attempts are persisted in ``enrichment_runs``;
    guardrail skips return immediately without a row.
    """

    cfg = config.enrichment
    guard = config.guardrails
    if not manual and not cfg.enabled:
        return {"status": "skipped", "reason": "disabled"}
    if not db.is_capture_enabled():
        return {"status": "skipped", "reason": "capture_disabled"}
    model = clean_id(cfg.model, "", max_len=200)
    if not model:
        return {"status": "skipped", "reason": "no_model_configured"}
    provider = str(cfg.provider).lower()
    if provider not in {"ollama", "llamacpp"}:
        return {"status": "skipped", "reason": "unsupported_provider"}
    try:
        endpoint_host, _ = validate_endpoint(cfg.endpoint, allow_remote=bool(cfg.allow_remote_endpoint))
    except EndpointNotAllowed:
        return {"status": "skipped", "reason": "remote_endpoint_not_allowed"}

    state = db.get_degrade_state()
    if state.get("degraded"):
        return {"status": "skipped", "reason": "degraded_rule_only", "degrade_reason": state.get("reason")}

    day = _today_utc()
    used_calls, used_tokens = db.daily_enrichment_usage(day)
    effective_calls = _effective_daily_cap(config)
    if used_calls >= effective_calls:
        db.set_degrade_state(
            reason=(
                f"daily local enrichment calls reached cap {used_calls}/{effective_calls}; "
                "optional LLM enrichment disabled, deterministic rules remain active"
            ),
            metric="daily_enrichment_calls",
        )
        _refresh_enrichment_metrics(db)
        return {"status": "skipped", "reason": "daily_enrichment_calls_limit"}
    if used_tokens >= int(guard.max_daily_enrichment_tokens):
        db.set_degrade_state(
            reason=(
                f"daily local enrichment tokens reached limit {used_tokens}/{guard.max_daily_enrichment_tokens}; "
                "optional LLM enrichment disabled, deterministic rules remain active"
            ),
            metric="daily_enrichment_tokens",
        )
        _refresh_enrichment_metrics(db)
        return {"status": "skipped", "reason": "daily_enrichment_tokens_limit"}

    report = build_report(
        db,
        session_id=session_id,
        price_table=price_table or PriceTable(source="no-prices"),
        tokenizer_name=get_tokenizer().name,
    )
    if report["totals"]["requests"] == 0:
        return {"status": "skipped", "reason": "session_not_found_or_empty"}
    snapshot = build_enrichment_snapshot(report)
    messages = _messages_for_snapshot(snapshot)
    local_tokenizer = tokenizer or get_tokenizer()
    input_estimate = _estimate_messages_tokens(messages, local_tokenizer)
    started = time.perf_counter()
    reply: _ModelReply | None = None
    output_text = ""
    error_class: str | None = None
    latency_ms = 0.0
    try:
        if provider == "ollama":
            reply = _call_ollama(cfg.endpoint, model, messages, float(cfg.timeout_seconds))
        else:
            reply = _call_llamacpp(cfg.endpoint, model, messages, float(cfg.timeout_seconds))
    except EnrichmentTransportError as exc:
        error_class = exc.error_class
    except Exception:
        error_class = "unexpected_transport_error"
    latency_ms = max(0.0, (time.perf_counter() - started) * 1000.0)

    input_tokens = 0
    output_tokens = 0
    gpu_seconds = 0.0
    summary: str | None = None
    anomalies: list[str] = []
    suggestions: list[str] = []
    stored_suggestions: list[str] = []
    run_status = "error"
    is_estimated = False
    if reply is not None:
        output_text = reply.text
        if reply.input_tokens is not None and reply.output_tokens is not None:
            input_tokens = reply.input_tokens
            output_tokens = reply.output_tokens
            is_estimated = False
        else:
            input_tokens = input_estimate
            output_tokens = local_tokenizer.count_text(output_text)
            is_estimated = True
        gpu_seconds = max(0.0, float(reply.inference_seconds or 0.0))
        try:
            summary, anomalies, suggestions = parse_model_output(
                output_text, max_output_chars=int(cfg.max_output_chars)
            )
        except ValueError:
            error_class = "invalid_model_output"
        else:
            error_class = None
            run_status = "ok_estimated" if is_estimated else "ok"
            stored_suggestions = [f"异常解释：{item}" for item in anomalies] + [
                f"建议：{item}" for item in suggestions
            ]
    else:
        # No reply: no provider usage is available. Keep attempt tokens at zero.
        input_tokens = 0
        output_tokens = 0
        gpu_seconds = 0.0

    db.save_enrichment_run(
        {
            "session_id": session_id,
            "timestamp": now_iso(),
            "provider": provider,
            "model": model,
            "endpoint_host": endpoint_host,
            "status": run_status,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "latency_ms": latency_ms,
            "gpu_seconds": gpu_seconds,
            "summary": summary,
            "suggestions": stored_suggestions,
            "error_class": error_class,
            "sampled": True,
            "manual": bool(manual),
        }
    )
    new_calls, new_tokens = db.daily_enrichment_usage(day)
    state = _set_degrade_if_breached(db, config, calls=new_calls, tokens=new_tokens)
    _refresh_enrichment_metrics(db)
    base_result: dict[str, Any] = {
        "status": run_status,
        "provider": provider,
        "model": model,
        "summary": summary,
        "anomalies": anomalies,
        "suggestions": stored_suggestions,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "latency_ms": latency_ms,
        "gpu_seconds": gpu_seconds,
        "is_estimated": is_estimated,
        "error_class": error_class,
        "degraded": bool(state.get("degraded")),
        "degrade_reason": state.get("reason"),
        "degrade_metric": state.get("metric"),
    }
    if run_status == "error":
        base_result["reason"] = error_class or "local_enrichment_failed"
    return base_result


def run_manual_enrichment(
    config: LensConfig,
    db: Database,
    session_id: str,
    price_table: PriceTable | None = None,
) -> dict[str, Any]:
    """Manually triggered enrichment is explicit opt-in for sampling but not for caps."""

    return enrich_session(config, db, session_id, price_table, manual=True)


def should_sample(session_id: str, sample_rate: float, key: bytes) -> bool:
    """Deterministic HMAC-based sampling for automatic post-session enrichment."""

    rate = float(sample_rate)
    if rate <= 0:
        return False
    if rate >= 1:
        return True
    digest = hmac.new(key, ("enrichment:" + session_id).encode("utf-8"), hashlib.sha256).digest()
    value = int.from_bytes(digest[:8], "big") / float(1 << 64)
    return value < rate


class EnrichmentService:
    """Optional background worker notified (non-blocking) after session end.

    Disabled and non-auto configurations return immediately without network or
    queue work. When enabled with ``auto_on_session_end=true`` the method only
    appends to a bounded queue; the local model call runs on its own daemon
    thread, never on the host request path.
    """

    def __init__(
        self,
        config: LensConfig,
        db: Database,
        price_table: PriceTable | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.price_table = price_table or PriceTable(source="no-prices")
        self._queue: queue.Queue[str | None] = queue.Queue(
            maxsize=max(1, min(64, int(config.guardrails.max_queue_size)))
        )
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._pending = 0
        self._closed = False
        self._stats: dict[str, Any] = {
            "submitted": 0,
            "sampled_out": 0,
            "skipped": 0,
            "dropped": 0,
            "completed": 0,
            "errors": 0,
            "results": [],
        }
        self._worker = threading.Thread(
            target=self._worker_loop, name="agentcost-lens-enrichment", daemon=True
        )
        self._worker.start()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            result = dict(self._stats)
            result["results"] = list(self._stats["results"])
            result["pending"] = self._pending
            return result

    def notify_session_end(self, session_id: str, *, status: str = "completed") -> bool:
        cfg = self.config.enrichment
        if self._closed or not cfg.enabled or not cfg.auto_on_session_end:
            return False
        # Hot-path contract: this method only appends to an in-memory bounded
        # queue. Sampling, degrade checks, session-data wait and all SQLite/HTTP
        # work happen on the dedicated worker thread.
        with self._cond:
            if self._closed:
                return False
            self._pending += 1
        try:
            self._queue.put_nowait(session_id)
        except queue.Full:
            with self._cond:
                self._pending -= 1
                self._stats["dropped"] += 1
                if self._pending == 0:
                    self._cond.notify_all()
            return False
        with self._lock:
            self._stats["submitted"] += 1
        return True

    def _worker_loop(self) -> None:
        while True:
            try:
                session_id = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if session_id is None:
                self._queue.task_done()
                break
            try:
                if not self.db.is_capture_enabled():
                    with self._lock:
                        self._stats["skipped"] += 1
                    continue
                try:
                    sampled = should_sample(
                        session_id,
                        float(self.config.enrichment.sample_rate),
                        self.db.fingerprint_key(),
                    )
                except Exception:
                    sampled = False
                if not sampled:
                    with self._lock:
                        self._stats["sampled_out"] += 1
                    continue
                if self.db.get_degrade_state().get("degraded"):
                    with self._lock:
                        self._stats["skipped"] += 1
                    continue
                # The collector writes asynchronously; give its FIFO writer a
                # bounded moment to persist this session before summarizing. This
                # wait lives only on the enrichment worker, never on a host hook.
                deadline = time.monotonic() + 0.75
                while (
                    not self._closed
                    and not self.db.has_session_requests(session_id)
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.02)
                result = enrich_session(
                    self.config,
                    self.db,
                    session_id,
                    self.price_table,
                    manual=False,
                )
                with self._lock:
                    if result.get("status") in {"ok", "ok_estimated"}:
                        self._stats["completed"] += 1
                    elif result.get("status") == "error":
                        self._stats["errors"] += 1
                    else:
                        self._stats["skipped"] += 1
                    self._stats["results"] = (self._stats["results"] + [result])[-20:]
            except Exception:
                with self._lock:
                    self._stats["errors"] += 1
            finally:
                self._queue.task_done()
                with self._cond:
                    self._pending -= 1
                    if self._pending == 0:
                        self._cond.notify_all()

    def flush(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + max(timeout, 0.0)
        with self._cond:
            while self._pending > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
            return True

    def close(self, timeout: float = 5.0) -> bool:
        with self._cond:
            if self._closed:
                return True
            self._closed = True
        flushed = self.flush(timeout)
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        self._worker.join(timeout=max(timeout, 0.2))
        return flushed and not self._worker.is_alive()
