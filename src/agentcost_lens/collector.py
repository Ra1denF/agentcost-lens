"""Non-blocking runtime hooks with an async SQLite writer.

All five public hooks return immediately after bounded in-memory work and a
``put_nowait`` into a bounded queue. If the queue is full the event is dropped
and counted; the host LLM call is never slowed down to wait for SQLite.
"""

from __future__ import annotations

import queue
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Mapping

from .attribution import (
    RequestAnalysis,
    analyze_request,
    finalize_record,
    hash_tool_arguments,
)
from .config import LensConfig
from .db import Database
from .models import (
    LLMRequest,
    LLMResponse,
    RequestRecord,
    clean_id,
    new_request_id,
    now_iso,
    safe_metadata,
)
from .pricing import PriceTable
from .tokens import TokenCounter, get_tokenizer


@dataclass(slots=True)
class _Pending:
    analysis: RequestAnalysis
    started_monotonic: float


def coerce_request(value: LLMRequest | Mapping[str, Any]) -> LLMRequest:
    if isinstance(value, LLMRequest):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("request must be LLMRequest or a mapping")
    metadata = value.get("metadata")
    metadata = dict(metadata) if isinstance(metadata, Mapping) else {}
    session_id = value.get("session_id") or metadata.get("session_id") or value.get("sessionId")
    task_id = value.get("task_id") or metadata.get("task_id") or value.get("taskId")
    messages = value.get("messages")
    tools = value.get("tools")
    ctx = value.get("context")
    retrieved = value.get("retrieved", value.get("retrieved_context"))
    if retrieved is None and isinstance(ctx, Mapping):
        retrieved = ctx.get("retrieved")
    memory = value.get("memory")
    if memory is None and isinstance(ctx, Mapping):
        memory = ctx.get("memory")
    return LLMRequest(
        session_id=clean_id(session_id, "unassigned"),
        task_id=clean_id(task_id, "unassigned"),
        model=clean_id(value.get("model"), "unknown"),
        provider=clean_id(value.get("provider"), "openai"),
        request_id=(str(value.get("request_id"))[:200] if value.get("request_id") else None),
        timestamp=(str(value.get("timestamp")) if value.get("timestamp") else None),
        messages=list(messages) if isinstance(messages, (list, tuple)) else [],
        tools=list(tools) if isinstance(tools, (list, tuple)) else [],
        metadata=metadata,
        memory=memory,
        retrieved=retrieved,
    )


def coerce_response(value: LLMResponse | Mapping[str, Any]) -> LLMResponse:
    if isinstance(value, LLMResponse):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("response must be LLMResponse or a mapping")
    usage = value.get("usage")
    output_text = value.get("output_text", value.get("content", value.get("text", "")))
    reasoning_text = value.get("reasoning_text", value.get("reasoning_content", ""))
    return LLMResponse(
        request_id=(str(value.get("request_id"))[:200] if value.get("request_id") else None),
        usage=usage if isinstance(usage, Mapping) else None,
        output_text=output_text if isinstance(output_text, str) else "",
        reasoning_text=reasoning_text if isinstance(reasoning_text, str) else "",
        tool_calls=list(value.get("tool_calls") or [])
        if isinstance(value.get("tool_calls"), (list, tuple))
        else [],
        finish_reason=(str(value.get("finish_reason")) if value.get("finish_reason") else None),
        timestamp=(str(value.get("timestamp")) if value.get("timestamp") else None),
        latency_ms=value.get("latency_ms"),
        time_to_first_token_ms=value.get("time_to_first_token_ms"),
        local_compute_seconds=value.get("local_compute_seconds"),
        status=str(value.get("status", "ok")),
        error_class=(str(value.get("error_class")) if value.get("error_class") else None),
        model=(str(value.get("model")) if value.get("model") else None),
        provider=(str(value.get("provider")) if value.get("provider") else None),
        usage_format=str(value.get("usage_format", "auto")),
        streamed=bool(value.get("streamed", False)),
    )


class Collector:
    """Runtime middleware hooks + bounded asynchronous persistence."""

    def __init__(
        self,
        config: LensConfig,
        *,
        db: Database | None = None,
        price_table: PriceTable | None = None,
        tokenizer: TokenCounter | None = None,
        enricher: Any | None = None,
    ) -> None:
        self.config = config
        self.db = db or Database(config.db_path)
        self.price_table = price_table if price_table is not None else PriceTable(source="no-prices")
        self.tokenizer = tokenizer or get_tokenizer()
        self._enricher = enricher
        try:
            self._capture_enabled = bool(self.db.is_capture_enabled())
        except Exception:
            self._capture_enabled = True
        self._key = self.db.fingerprint_key()
        self._queue: queue.Queue[tuple[str, Any]] = queue.Queue(
            maxsize=config.guardrails.max_queue_size
        )
        self._pending: "OrderedDict[str, _Pending]" = OrderedDict()
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._inflight = 0
        self._closed = False
        self._stop_event = threading.Event()
        self._stats: dict[str, Any] = {
            "recorded": 0,
            "dropped": 0,
            "errors": 0,
            "pending_evicted": 0,
            "overhead_latency_ms": 0.0,
            "worker_busy_ms": 0.0,
            "hook_calls": 0,
            "skipped_disabled": 0,
            "last_worker_error": None,
        }
        self._last_request_id: str | None = None
        self._worker = threading.Thread(
            target=self._worker_loop, name="agentcost-lens-writer", daemon=True
        )
        self._worker.start()

    # -- lifecycle ---------------------------------------------------------
    @property
    def queue_depth(self) -> int:
        return self._queue.qsize()

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            result = dict(self._stats)
            result["queue_depth"] = self._queue.qsize()
            result["pending"] = len(self._pending)
            result["inflight"] = self._inflight
            result["closed"] = self._closed
            return result

    def sync_switch(self) -> bool:
        """Re-read the persisted live-capture switch (background polls call this).

        Hooks themselves only read the in-memory boolean, so toggling the switch
        never adds SQLite I/O to the host LLM request path.
        """

        try:
            enabled = bool(self.db.is_capture_enabled())
        except Exception:
            return bool(self._capture_enabled)
        self._capture_enabled = enabled
        return enabled

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait up to ``timeout`` seconds for queued writes to finish."""

        deadline = time.monotonic() + max(timeout, 0.0)
        with self._cond:
            while self._inflight > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
            return True

    def close(self, timeout: float = 5.0) -> bool:
        with self._lock:
            if self._closed:
                return True
            self._closed = True
        flushed = self.flush(timeout)
        self._stop_event.set()
        self._worker.join(timeout=max(timeout, 0.2))
        return flushed and not self._worker.is_alive()

    def __enter__(self) -> "Collector":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # -- internal helpers --------------------------------------------------
    def _open(self) -> bool:
        with self._lock:
            return not self._closed

    def _drop(self) -> None:
        with self._lock:
            self._stats["dropped"] += 1

    def _error(self) -> None:
        with self._lock:
            self._stats["errors"] += 1

    def _add_overhead(self, start: float) -> None:
        elapsed_ms = max(0.0, (time.perf_counter() - start) * 1000.0)
        with self._lock:
            self._stats["overhead_latency_ms"] += elapsed_ms
            self._stats["hook_calls"] += 1

    def _enqueue(self, op: str, payload: Any) -> bool:
        with self._lock:
            if self._closed:
                self._stats["dropped"] += 1
                return False
            self._inflight += 1
        try:
            self._queue.put_nowait((op, payload))
            return True
        except queue.Full:
            with self._cond:
                self._inflight -= 1
                self._stats["dropped"] += 1
                if self._inflight == 0:
                    self._cond.notify_all()
            return False

    def _worker_loop(self) -> None:
        last_switch_check = time.monotonic()
        while True:
            now = time.monotonic()
            if now - last_switch_check >= 0.25:
                self.sync_switch()
                last_switch_check = now
            if self._stop_event.is_set() and self._queue.empty():
                break
            try:
                op, payload = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            started = time.perf_counter()
            try:
                self._process(op, payload)
                # Metrics are emitted from the background thread, never the host path.
                # Keep this inside the tracked unit of work so flush() includes it.
                self.snapshot_metrics(self.db)
            except Exception as exc:  # worker must survive malformed single events
                with self._lock:
                    self._stats["errors"] += 1
                    self._stats["last_worker_error"] = type(exc).__name__
            finally:
                elapsed = (time.perf_counter() - started) * 1000.0
                with self._lock:
                    self._stats["worker_busy_ms"] += elapsed
                self._queue.task_done()
                with self._cond:
                    self._inflight -= 1
                    if self._inflight == 0:
                        self._cond.notify_all()

    def _process(self, op: str, payload: Any) -> None:
        if op == "record":
            result = self.db.apply_record(payload, policy=self.config.guardrails)
            if result.inserted:
                with self._lock:
                    self._stats["recorded"] += 1
        elif op == "tool_call":
            self.db.apply_tool_call(**payload, policy=self.config.guardrails)
        elif op == "tool_result":
            self.db.apply_tool_result(**payload)
        elif op == "session_end":
            self.db.apply_session_end(**payload)

    def snapshot_metrics(self, db: Database | None = None) -> None:
        """Persist cumulative self-overhead metrics and apply guardrail degradation.

        This method does synchronous DB work; live hooks never call it directly.
        The background worker calls it after each processed batch item. CLI/tests
        may call it explicitly when no collector worker is running.
        """

        database = db or self.db
        storage_mb = database.storage_mb()
        with self._lock:
            latency_ms = float(self._stats["overhead_latency_ms"])
            dropped = int(self._stats["dropped"])
            recorded = int(self._stats["recorded"])
            hook_calls = int(self._stats["hook_calls"])
            worker_busy_ms = float(self._stats["worker_busy_ms"])
        token_total, gpu_total = database.enrichment_overhead_totals()
        state = database.get_degrade_state()
        guard = self.config.guardrails
        if not state.get("degraded"):
            if storage_mb > guard.max_storage_mb:
                state = database.set_degrade_state(
                    reason=(
                        f"storage {storage_mb:.3f} MB exceeds limit {guard.max_storage_mb:.3f} MB; "
                        "optional LLM enrichment disabled, deterministic rules remain active"
                    ),
                    metric="plugin_storage_mb",
                )
            elif latency_ms > guard.max_total_overhead_latency_ms:
                state = database.set_degrade_state(
                    reason=(
                        f"cumulative hook latency {latency_ms:.3f} ms exceeds limit "
                        f"{guard.max_total_overhead_latency_ms:.3f} ms; optional LLM enrichment disabled"
                    ),
                    metric="plugin_overhead_latency_ms",
                )
            elif gpu_total > guard.max_total_overhead_gpu_seconds:
                state = database.set_degrade_state(
                    reason=(
                        f"cumulative local-enrichment inference seconds {gpu_total:.3f} s exceed limit "
                        f"{guard.max_total_overhead_gpu_seconds:.3f} s; optional LLM enrichment disabled"
                    ),
                    metric="plugin_overhead_gpu_seconds",
                )
        database.record_metrics(
            overhead_tokens=float(token_total),
            overhead_latency_ms=latency_ms,
            overhead_gpu_seconds=float(gpu_total),
            queue_depth=self._queue.qsize(),
            dropped_events=dropped,
            recorded_requests=recorded,
            details={
                "degraded": bool(state.get("degraded")),
                "degrade_reason": state.get("reason"),
                "degrade_metric": state.get("metric"),
                "hook_calls": hook_calls,
                "skipped_disabled": int(self._stats.get("skipped_disabled", 0)),
                "capture_enabled": bool(self._capture_enabled),
                "worker_busy_ms": round(worker_busy_ms, 3),
                "latency_scope": "cumulative foreground hook time (blocking); background writes excluded",
                "token_scope": "optional local enrichment tokens only; API token overhead is always 0",
                "gpu_scope": "reported inference seconds of optional local enrichment; 0 when disabled",
                "queue_depth": self._queue.qsize(),
            },
        )

    # -- public runtime hooks ---------------------------------------------
    def on_llm_request(
        self,
        request: LLMRequest | Mapping[str, Any],
        *,
        request_id: str | None = None,
    ) -> str | None:
        """Start tracking an LLM call. Returns a request id, or ``None`` on a drop.

        When the master capture switch is off, new requests are skipped (counted
        in ``skipped_disabled``) and the host call continues untouched.
        """

        if not self._open():
            return None
        started = time.perf_counter()
        try:
            if not self._capture_enabled:
                with self._lock:
                    self._stats["skipped_disabled"] += 1
                return None
            req = coerce_request(request)
            rid = request_id or req.request_id
            analysis = analyze_request(
                req,
                self.tokenizer,
                fingerprint_key=self._key,
                request_id=rid,
            )
            pending = _Pending(analysis=analysis, started_monotonic=started)
            with self._lock:
                if self._closed:
                    return None
                if analysis.request_id in self._pending:
                    self._stats["dropped"] += 1
                while len(self._pending) >= self.config.guardrails.max_pending:
                    self._pending.popitem(last=False)
                    self._stats["pending_evicted"] += 1
                    self._stats["dropped"] += 1
                self._pending[analysis.request_id] = pending
                self._last_request_id = analysis.request_id
            return analysis.request_id
        except Exception:
            self._error()
            return None
        finally:
            self._add_overhead(started)

    def on_llm_response(
        self,
        response: LLMResponse | Mapping[str, Any],
        *,
        request_id: str | None = None,
    ) -> bool:
        """Finalize a tracked call and enqueue its metadata-only record."""

        if not self._open():
            return False
        started = time.perf_counter()
        try:
            resp = coerce_response(response)
            rid = request_id or resp.request_id
            with self._lock:
                if rid is None:
                    rid = self._last_request_id
                pending = self._pending.pop(rid, None) if rid is not None else None
            if pending is None:
                self._drop()
                return False
            received = time.perf_counter()
            record = finalize_record(
                pending.analysis,
                resp,
                tokenizer=self.tokenizer,
                price_table=self.price_table,
                fingerprint_key=self._key,
                started_monotonic=pending.started_monotonic,
                received_monotonic=received,
            )
            return self._enqueue("record", record)
        except Exception:
            self._error()
            return False
        finally:
            self._add_overhead(started)

    def on_tool_call(
        self,
        request_id: str,
        call_id: str,
        tool_name: str,
        *,
        arguments: Any = None,
        args_hash: str | None = None,
    ) -> bool:
        """Record that a requested tool is actually being invoked.

        Provide ``arguments`` to enable deterministic loop detection; arguments
        are hashed with the installation's key and never stored or logged.
        """

        if not self._open():
            return False
        started = time.perf_counter()
        try:
            if args_hash:
                effective_hash: str | None = "ext:" + clean_id(args_hash, "", max_len=128)
            elif arguments is not None:
                effective_hash = hash_tool_arguments(arguments, self._key)
            else:
                effective_hash = None
            return self._enqueue(
                "tool_call",
                {
                    "request_id": request_id,
                    "call_id": call_id,
                    "tool_name": tool_name,
                    "args_hash": effective_hash,
                },
            )
        except Exception:
            self._error()
            return False
        finally:
            self._add_overhead(started)

    def on_tool_result(
        self,
        request_id: str,
        call_id: str,
        *,
        success: bool | None = None,
        status: str | None = None,
        error_class: str | None = None,
        latency_ms: float | None = None,
        result: Any = None,
        result_tokens: int | None = None,
    ) -> bool:
        """Record completion metadata. ``result`` is counted then immediately dropped."""

        if not self._open():
            return False
        started = time.perf_counter()
        try:
            if result_tokens is None and result is not None:
                result_tokens = self.tokenizer.count_json(result)
            if status is None:
                if success is not None:
                    status = "succeeded" if success else "failed"
                elif error_class:
                    status = "failed"
                else:
                    status = "succeeded"
            return self._enqueue(
                "tool_result",
                {
                    "request_id": request_id,
                    "call_id": call_id,
                    "status": status,
                    "error_class": error_class,
                    "latency_ms": latency_ms,
                    "result_tokens": result_tokens,
                },
            )
        except Exception:
            self._error()
            return False
        finally:
            self._add_overhead(started)

    def on_session_end(
        self,
        session_id: str,
        *,
        status: str = "completed",
        timestamp: str | None = None,
        task_id: str | None = None,
    ) -> bool:
        """Close a session. Unanswered pending requests become zero-token ``incomplete``."""

        if not self._open():
            return False
        started = time.perf_counter()
        try:
            sid = clean_id(session_id, "", max_len=200)
            if not sid:
                self._error()
                return False
            with self._lock:
                orphans = [
                    (rid, pending)
                    for rid, pending in self._pending.items()
                    if pending.analysis.session_id == sid
                ]
                for rid, _ in orphans:
                    self._pending.pop(rid, None)
            end_timestamp = timestamp or now_iso()
            for rid, pending in orphans:
                response = LLMResponse(
                    request_id=rid,
                    status="incomplete",
                    error_class="session_ended_without_response",
                    timestamp=end_timestamp,
                )
                record = finalize_record(
                    pending.analysis,
                    response,
                    tokenizer=self.tokenizer,
                    price_table=self.price_table,
                    fingerprint_key=self._key,
                    started_monotonic=pending.started_monotonic,
                    received_monotonic=time.perf_counter(),
                )
                if not self._enqueue("record", record):
                    break
            queued = self._enqueue(
                "session_end",
                {
                    "session_id": sid,
                    "status": status,
                    "ended_at": end_timestamp,
                    "task_id": task_id,
                },
            )
            if queued and self._enricher is not None:
                try:
                    # Optional implementation contract: non-blocking notify. The
                    # EnrichmentService only enqueues and a separate worker calls
                    # the local model after sampling/guardrail checks.
                    self._enricher.notify_session_end(sid, status=status)
                except Exception:
                    self._error()
            return queued
        except Exception:
            self._error()
            return False
        finally:
            self._add_overhead(started)
