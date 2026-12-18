"""Import local JSONL logs, generic SQLite log tables, and other Lens databases.

No importer performs network I/O. Raw log rows are transformed transiently;
only the metadata-only canonical record is written to the destination database.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from .attribution import analyze_request, finalize_record
from .config import GuardrailsConfig
from .db import Database
from .models import LLMRequest, RequestRecord, clean_id, new_request_id, now_iso
from .pricing import PriceTable
from .protocol import llm_request_from_payload, llm_response_from_payload
from .tokens import TokenCounter, compact_json, get_tokenizer


@dataclass(slots=True)
class ImportStats:
    source: str = ""
    format: str = "auto"
    rows_seen: int = 0
    imported: int = 0
    duplicates: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)

    def add_error(self, message: str, *, limit: int = 20) -> None:
        if len(self.errors) < limit:
            self.errors.append(message[:300])

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "format": self.format,
            "rows_seen": self.rows_seen,
            "imported": self.imported,
            "duplicates": self.duplicates,
            "skipped": self.skipped,
            "errors": list(self.errors),
        }


def _parse_jsonish(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.lstrip()
        if stripped.startswith(("{", "[")):
            try:
                return json.loads(value)
            except (ValueError, TypeError):
                return value
    return value


def _extract_exchange(row: Mapping[str, Any]) -> tuple[Mapping[str, Any], Mapping[str, Any]] | None:
    """Recognize exchange envelopes and flat OpenAI/Ollama-style log rows."""

    for req_key, resp_key in (
        ("request", "response"),
        ("request_body", "response_body"),
        ("llm_request", "llm_response"),
    ):
        if req_key in row and resp_key in row:
            req = _parse_jsonish(row.get(req_key))
            resp = _parse_jsonish(row.get(resp_key))
            if isinstance(req, Mapping) and (isinstance(resp, Mapping) or resp is None):
                return req, (resp if isinstance(resp, Mapping) else {})
    request_markers = ("messages", "input", "prompt")
    response_markers = (
        "choices",
        "output",
        "usage",
        "eval_count",
        "prompt_eval_count",
        "message",
        "response",
    )
    if any(key in row for key in request_markers) and any(key in row for key in response_markers):
        return row, row
    if "choices" in row or (
        isinstance(row.get("output"), (list, tuple)) and "usage" in row
    ) or (
        isinstance(row.get("message"), Mapping)
        and any(key in row for key in ("eval_count", "prompt_eval_count", "done"))
    ):
        return {"model": row.get("model")}, row
    return None


def _wrap_simple_response(response_payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """Allow simple generic logs: {messages, response: 'answer', usage: {...}}."""

    if (
        not response_payload.get("choices")
        and not response_payload.get("output")
        and isinstance(response_payload.get("response"), str)
        and not any(
            key in response_payload
            for key in ("eval_count", "prompt_eval_count", "done")
        )
    ):
        wrapped = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": response_payload["response"],
                        "tool_calls": response_payload.get("tool_calls") or [],
                    },
                    "finish_reason": response_payload.get("finish_reason"),
                }
            ],
            "model": response_payload.get("model"),
        }
        if isinstance(response_payload.get("usage"), Mapping):
            wrapped["usage"] = response_payload["usage"]
        return wrapped
    return response_payload


def _infer_provider(
    row: Mapping[str, Any], request_payload: Mapping[str, Any], response_payload: Mapping[str, Any], fallback: str | None
) -> str:
    if fallback:
        return fallback
    for candidate in (row.get("provider"), request_payload.get("provider")):
        if candidate:
            return clean_id(candidate, "openai", max_len=64)
    if any(k in response_payload for k in ("eval_count", "prompt_eval_count", "total_duration")) and (
        "message" in response_payload or "response" in response_payload
    ):
        return "ollama"
    if response_payload.get("type") == "message" and (
        "cache_read_input_tokens" in response_payload
        or "cache_creation_input_tokens" in response_payload
        or any(
            isinstance(block, Mapping) and block.get("type") == "tool_use"
            for block in (response_payload.get("content") or [])
            if isinstance(response_payload.get("content"), (list, tuple))
        )
    ):
        return "anthropic"
    return "openai"


def _row_status(row: Mapping[str, Any]) -> tuple[str, str | None]:
    raw_status = str(row.get("status", "ok") or "ok").strip().lower()
    status = "ok" if raw_status in {"ok", "success", "succeeded", "completed", "200"} else raw_status
    if raw_status in {"error", "failed", "failure", "timeout", "cancelled", "aborted"}:
        status = "error"
    error_class = row.get("error_class")
    if error_class:
        error_class = clean_id(error_class, "", max_len=100) or None
    return status, error_class


class _Importer:
    def __init__(
        self,
        db: Database,
        *,
        tokenizer: TokenCounter | None,
        price_table: PriceTable | None,
        policy: GuardrailsConfig | None,
        session_id: str | None,
        task_id: str | None,
        provider: str | None,
        source_name: str,
        source_format: str,
    ) -> None:
        self.db = db
        self.tokenizer = tokenizer or get_tokenizer()
        self.price_table = price_table or PriceTable(source="no-prices")
        self.policy = policy or GuardrailsConfig()
        self.key = db.fingerprint_key()
        self.session_id = clean_id(session_id, f"import:{Path(source_name).name or 'logs'}") if session_id else None
        self.task_id = clean_id(task_id, "unassigned") if task_id else "unassigned"
        self.provider = provider
        self.source_name = source_name
        self.source_format = source_format
        self.stats = ImportStats(source=source_name, format=source_format)
        self._seen_this_import: set[str] = set()

    def _fallback_id(self, index: int, row: Mapping[str, Any]) -> str:
        material = f"{self.source_name}|{index}|{compact_json(row)}"
        return "imp_" + hashlib.sha256(material.encode("utf-8", errors="replace")).hexdigest()[:24]

    def _default_session(self, row: Mapping[str, Any], request_payload: Mapping[str, Any]) -> str:
        if self.session_id:
            return self.session_id
        if row.get("session_id"):
            return clean_id(row.get("session_id"), "unassigned")
        metadata = request_payload.get("metadata")
        if isinstance(metadata, Mapping) and metadata.get("session_id"):
            return clean_id(metadata.get("session_id"), "unassigned")
        return f"import:{Path(self.source_name).name or 'logs'}"

    def _import_exchange(
        self,
        row: Mapping[str, Any],
        request_payload: Mapping[str, Any],
        response_payload: Mapping[str, Any],
        *,
        index: int,
    ) -> bool:
        response_payload = _wrap_simple_response(response_payload)
        provider = _infer_provider(row, request_payload, response_payload, self.provider)
        session_id = self._default_session(row, request_payload)
        meta = request_payload.get("metadata") if isinstance(request_payload.get("metadata"), Mapping) else {}
        task_id = (
            row.get("task_id")
            or request_payload.get("task_id")
            or meta.get("task_id")
            or self.task_id
        )
        request_id = row.get("request_id") or request_payload.get("request_id") or meta.get("request_id")
        if not request_id:
            request_id = self._fallback_id(index, row)
        request_id = clean_id(request_id, "", max_len=200)
        if not request_id:
            request_id = self._fallback_id(index, row)
        timestamp = row.get("timestamp") or request_payload.get("timestamp") or now_iso()
        row_metadata = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
        request = llm_request_from_payload(
            request_payload,
            session_id=session_id,
            task_id=str(task_id),
            provider=provider,
            request_id=request_id,
            timestamp=str(timestamp),
            metadata=row_metadata,
        )
        status, error_class = _row_status(row)
        latency = row.get("latency_ms")
        if latency is None:
            latency = request_payload.get("latency_ms")
        ttft = row.get("time_to_first_token_ms", row.get("ttft_ms"))
        if ttft is None:
            ttft = request_payload.get("time_to_first_token_ms")
        local_compute_seconds = row.get("local_compute_seconds")
        response = llm_response_from_payload(
            response_payload,
            request_id=request_id,
            provider=provider,
            latency_ms=latency,
            time_to_first_token_ms=ttft,
            local_compute_seconds=local_compute_seconds,
            status=status,
            streamed=bool(row.get("streamed", False)),
            timestamp=(str(row.get("response_timestamp")) if row.get("response_timestamp") else None),
            error_class=error_class,
        )
        analysis = analyze_request(
            request,
            self.tokenizer,
            fingerprint_key=self.key,
            request_id=request_id,
        )
        record = finalize_record(
            analysis,
            response,
            tokenizer=self.tokenizer,
            price_table=self.price_table,
            fingerprint_key=self.key,
        )
        result = self.db.apply_record(record, policy=self.policy)
        return result.inserted

    def _import_canonical(self, row: Mapping[str, Any], *, index: int) -> bool:
        data = dict(row)
        data.pop("record_type", None)
        data.pop("schema", None)
        if not data.get("timestamp"):
            data["timestamp"] = now_iso()
        if not data.get("session_id"):
            data["session_id"] = self.session_id or f"import:{Path(self.source_name).name or 'logs'}"
        if not data.get("task_id"):
            data["task_id"] = self.task_id
        if not data.get("request_id"):
            data["request_id"] = self._fallback_id(index, row)
        record = RequestRecord.from_mapping(data)
        if record.estimated_cost is None:
            quote = self.price_table.quote(
                record.model,
                input_tokens=record.input_tokens,
                output_tokens=record.output_tokens,
                cache_read_tokens=record.cache_read_tokens,
                cache_write_tokens=record.cache_write_tokens,
            )
            if quote is not None:
                record.estimated_cost = quote.cost_float
                record.currency = quote.currency
                record.price_source = quote.source
        result = self.db.apply_record(record, policy=self.policy)
        return result.inserted

    def _import_one(self, row: Any, *, index: int) -> bool:
        if not isinstance(row, Mapping):
            raise ValueError("log row must be a JSON object")
        exchange = _extract_exchange(row)
        if exchange is not None:
            request_payload, response_payload = exchange
            return self._import_exchange(row, request_payload, response_payload, index=index)
        is_canonical = (
            str(row.get("record_type", "")).lower().startswith("agentcost.request")
            or "input_tokens" in row
            or "output_tokens" in row
            or (
                "request_id" in row
                and "estimated_cost" in row
                and "tool_schema_tokens" in row
            )
        )
        if is_canonical:
            return self._import_canonical(row, index=index)
        raise ValueError("unrecognized record shape")

    def process(self, index: int, row: Any) -> None:
        self.stats.rows_seen += 1
        try:
            inserted = self._import_one(row, index=index)
        except Exception as exc:
            self.stats.skipped += 1
            self.stats.add_error(f"row {index}: {type(exc).__name__}: {str(exc)[:160]}")
            return
        if inserted:
            self.stats.imported += 1
        else:
            self.stats.duplicates += 1


def import_rows(
    rows: Iterable[Any],
    db: Database,
    *,
    source_name: str = "memory",
    tokenizer: TokenCounter | None = None,
    price_table: PriceTable | None = None,
    policy: GuardrailsConfig | None = None,
    session_id: str | None = None,
    task_id: str | None = None,
    provider: str | None = None,
    start_index: int = 1,
) -> ImportStats:
    importer = _Importer(
        db,
        tokenizer=tokenizer,
        price_table=price_table,
        policy=policy,
        session_id=session_id,
        task_id=task_id,
        provider=provider,
        source_name=source_name,
        source_format="rows",
    )
    for offset, row in enumerate(rows):
        importer.process(start_index + offset, row)
    return importer.stats


def import_jsonl(
    path: str | Path,
    db: Database,
    *,
    tokenizer: TokenCounter | None = None,
    price_table: PriceTable | None = None,
    policy: GuardrailsConfig | None = None,
    session_id: str | None = None,
    task_id: str | None = None,
    provider: str | None = None,
    max_line_bytes: int = 32 * 1024 * 1024,
) -> ImportStats:
    log_path = Path(path).expanduser()
    importer = _Importer(
        db,
        tokenizer=tokenizer,
        price_table=price_table,
        policy=policy,
        session_id=session_id,
        task_id=task_id,
        provider=provider,
        source_name=log_path.name,
        source_format="jsonl",
    )
    try:
        file_handle = log_path.open("rb")
    except OSError as exc:
        raise ValueError(f"cannot open JSONL log {log_path}: {exc}") from exc
    with file_handle:
        line_number = 0
        while True:
            raw_line = file_handle.readline(max_line_bytes + 1)
            if not raw_line:
                break
            line_number += 1
            if len(raw_line) > max_line_bytes:
                importer.stats.rows_seen += 1
                importer.stats.skipped += 1
                importer.stats.add_error(f"line {line_number}: line exceeds size limit")
                # Drain any remainder of this oversized physical line.
                while raw_line and not raw_line.endswith(b"\n"):
                    raw_line = file_handle.readline(max_line_bytes + 1)
                continue
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                row = json.loads(stripped.decode("utf-8-sig"))
            except (UnicodeDecodeError, ValueError):
                importer.stats.rows_seen += 1
                importer.stats.skipped += 1
                importer.stats.add_error(f"line {line_number}: invalid JSON")
                continue
            importer.process(line_number, row)
    return importer.stats


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def import_sqlite_log(
    path: str | Path,
    db: Database,
    *,
    table: str,
    column: str | None = None,
    limit: int | None = None,
    tokenizer: TokenCounter | None = None,
    price_table: PriceTable | None = None,
    policy: GuardrailsConfig | None = None,
    session_id: str | None = None,
    task_id: str | None = None,
    provider: str | None = None,
) -> ImportStats:
    """Import rows from a local SQLite table.

    Rows may be exchange objects, canonical records, or JSON payloads stored in
    ``column``. Table/column names are validated against the source schema; they
    are never interpolated from arbitrary unverified input.
    """

    source_path = Path(path).expanduser()
    if not source_path.exists():
        raise ValueError(f"SQLite log not found: {source_path}")
    source = sqlite3.connect(str(source_path), timeout=5.0)
    source.row_factory = sqlite3.Row
    importer = _Importer(
        db,
        tokenizer=tokenizer,
        price_table=price_table,
        policy=policy,
        session_id=session_id,
        task_id=task_id,
        provider=provider,
        source_name=source_path.name,
        source_format="sqlite",
    )
    try:
        source.execute("PRAGMA query_only = ON")
        exists = source.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?", (table,)
        ).fetchone()
        if exists is None:
            raise ValueError(f"table not found in source SQLite database: {table}")
        columns = [str(row["name"]) for row in source.execute(f"PRAGMA table_info({_quote_identifier(table)})")]
        if column is not None and column not in columns:
            raise ValueError(f"column not found in table {table}: {column}")
        query = f"SELECT * FROM {_quote_identifier(table)}"
        params: tuple[Any, ...] = ()
        if limit is not None:
            query += " LIMIT ?"
            params = (max(0, int(limit)),)
        cursor = source.execute(query, params)
        for index, raw_row in enumerate(cursor, start=1):
            row_dict = dict(raw_row)
            if column is not None:
                payload = row_dict.get(column)
                if isinstance(payload, bytes):
                    try:
                        payload = payload.decode("utf-8")
                    except UnicodeDecodeError:
                        importer.stats.rows_seen += 1
                        importer.stats.skipped += 1
                        importer.stats.add_error(f"row {index}: payload is not UTF-8")
                        continue
                try:
                    parsed = _parse_jsonish(payload)
                except Exception:
                    parsed = payload
                if isinstance(parsed, Mapping):
                    merged = dict(parsed)
                    for key, value in row_dict.items():
                        if key != column and key not in merged:
                            merged[key] = value
                    row_obj: Any = merged
                else:
                    importer.stats.rows_seen += 1
                    importer.stats.skipped += 1
                    importer.stats.add_error(f"row {index}: payload is not a JSON object")
                    continue
            else:
                row_obj = row_dict
            importer.process(index, row_obj)
    finally:
        source.close()
    return importer.stats


def import_lens_db(
    source_path: str | Path,
    db: Database,
    *,
    policy: GuardrailsConfig | None = None,
) -> ImportStats:
    """Copy metadata records from another AgentCost Lens database."""

    source = Path(source_path).expanduser()
    stats = ImportStats(source=source.name, format="lens-sqlite")
    if not source.exists():
        raise ValueError(f"Lens database not found: {source}")
    try:
        if source.resolve() == db.path.resolve():
            raise ValueError("source and destination are the same database")
        source_db = Database(source)
        records = source_db.get_records()
    except (sqlite3.DatabaseError, OSError) as exc:
        raise ValueError(f"cannot read Lens database: {exc}") from exc
    for record in records:
        stats.rows_seen += 1
        try:
            result = db.apply_record(record, policy=policy)
        except Exception as exc:
            stats.skipped += 1
            stats.add_error(f"record {record.request_id}: {type(exc).__name__}")
            continue
        if result.inserted:
            stats.imported += 1
        else:
            stats.duplicates += 1
    return stats
