"""SQLite storage. All writes are short, explicit transactions.

The collector's background thread is the only writer on the live path. The
same operations are exposed synchronously for importers, CLI maintenance and
tests. WAL mode permits reads while the background writer is active.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

from .config import GuardrailsConfig
from .models import (
    ContextBreakdown,
    LensValidationError,
    RequestRecord,
    ToolCall,
    ToolDefinition,
    clean_id,
    normalize_timestamp,
    now_iso,
    optional_nonneg_float,
    timestamp_seconds,
)

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
  session_id TEXT PRIMARY KEY,
  started_at TEXT NOT NULL,
  ended_at TEXT,
  task_id TEXT NOT NULL DEFAULT 'unassigned',
  status TEXT NOT NULL DEFAULT 'active',
  metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS session_titles (
  session_id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS requests (
  request_id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  task_id TEXT NOT NULL DEFAULT 'unassigned',
  timestamp TEXT NOT NULL,
  model TEXT NOT NULL,
  provider TEXT NOT NULL,
  input_tokens INTEGER NOT NULL DEFAULT 0 CHECK(input_tokens >= 0),
  output_tokens INTEGER NOT NULL DEFAULT 0 CHECK(output_tokens >= 0),
  cache_read_tokens INTEGER NOT NULL DEFAULT 0 CHECK(cache_read_tokens >= 0),
  cache_write_tokens INTEGER NOT NULL DEFAULT 0 CHECK(cache_write_tokens >= 0),
  reasoning_tokens INTEGER NOT NULL DEFAULT 0 CHECK(reasoning_tokens >= 0),
  tool_schema_tokens INTEGER NOT NULL DEFAULT 0 CHECK(tool_schema_tokens >= 0),
  unused_tool_schema_tokens INTEGER NOT NULL DEFAULT 0 CHECK(unused_tool_schema_tokens >= 0),
  called_tool_schema_tokens INTEGER NOT NULL DEFAULT 0 CHECK(called_tool_schema_tokens >= 0),
  tool_result_tokens INTEGER NOT NULL DEFAULT 0 CHECK(tool_result_tokens >= 0),
  context_breakdown_json TEXT NOT NULL DEFAULT '{}',
  estimated_cost REAL,
  currency TEXT NOT NULL DEFAULT 'USD',
  price_source TEXT,
  latency_ms REAL,
  time_to_first_token_ms REAL,
  local_compute_seconds REAL,
  is_estimated INTEGER NOT NULL DEFAULT 1,
  usage_source TEXT NOT NULL DEFAULT 'unknown',
  status TEXT NOT NULL DEFAULT 'ok',
  error_class TEXT,
  attempt INTEGER NOT NULL DEFAULT 1,
  retry_of TEXT,
  retry_reason TEXT,
  loop_signature TEXT,
  is_retry INTEGER NOT NULL DEFAULT 0,
  is_loop INTEGER NOT NULL DEFAULT 0,
  finish_reason TEXT,
  streamed INTEGER NOT NULL DEFAULT 0,
  request_fingerprint TEXT,
  metadata_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_requests_session_time
  ON requests(session_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_requests_task_time
  ON requests(task_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_requests_model_time
  ON requests(model, timestamp);
CREATE INDEX IF NOT EXISTS idx_requests_fingerprint
  ON requests(session_id, request_fingerprint, timestamp);

CREATE TABLE IF NOT EXISTS request_tools (
  request_id TEXT NOT NULL,
  tool_name TEXT NOT NULL,
  schema_tokens INTEGER NOT NULL DEFAULT 0 CHECK(schema_tokens >= 0),
  called INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(request_id, tool_name),
  FOREIGN KEY(request_id) REFERENCES requests(request_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_request_tools_name
  ON request_tools(tool_name);

CREATE TABLE IF NOT EXISTS tool_invocations (
  request_id TEXT NOT NULL,
  call_id TEXT NOT NULL,
  tool_name TEXT NOT NULL,
  args_hash TEXT,
  status TEXT NOT NULL DEFAULT 'requested',
  error_class TEXT,
  latency_ms REAL,
  result_tokens INTEGER NOT NULL DEFAULT 0 CHECK(result_tokens >= 0),
  is_loop INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(request_id, call_id)
);

CREATE INDEX IF NOT EXISTS idx_invocations_tool
  ON tool_invocations(tool_name);
CREATE INDEX IF NOT EXISTS idx_invocations_loop
  ON tool_invocations(tool_name, args_hash);

CREATE TABLE IF NOT EXISTS plugin_metrics (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  timestamp TEXT NOT NULL,
  plugin_overhead_tokens REAL NOT NULL DEFAULT 0,
  plugin_overhead_latency_ms REAL NOT NULL DEFAULT 0,
  plugin_overhead_gpu_seconds REAL NOT NULL DEFAULT 0,
  plugin_storage_mb REAL NOT NULL DEFAULT 0,
  queue_depth INTEGER NOT NULL DEFAULT 0,
  dropped_events INTEGER NOT NULL DEFAULT 0,
  recorded_requests INTEGER NOT NULL DEFAULT 0,
  details_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS enrichment_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  timestamp TEXT NOT NULL,
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  endpoint_host TEXT NOT NULL,
  status TEXT NOT NULL,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  latency_ms REAL,
  gpu_seconds REAL,
  summary TEXT,
  suggestions_json TEXT,
  error_class TEXT,
  sampled INTEGER NOT NULL DEFAULT 1,
  manual INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_enrichment_time
  ON enrichment_runs(timestamp);
"""


@dataclass(slots=True)
class ApplyResult:
    inserted: bool
    is_retry: bool = False
    is_loop: bool = False
    retry_of: str | None = None
    unused_tool_schema_tokens: int = 0


def _cutoff_iso(at_timestamp: str, window_seconds: float) -> str:
    epoch = timestamp_seconds(at_timestamp)
    if epoch is None:
        epoch = datetime.now(timezone.utc).timestamp()
    return datetime.fromtimestamp(epoch - max(window_seconds, 0.0), tz=timezone.utc).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


class Database:
    def __init__(self, path: str | Path, *, initialize: bool = True) -> None:
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if initialize:
            self._initialize()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 10000")
            conn.execute("PRAGMA foreign_keys = ON")
            # Keep ORDER BY / GROUP BY scratch data in memory. Under hosted
            # runners (and some restricted Windows sessions) TEMP may point
            # to a directory the current process cannot write, which surfaces
            # as SQLite's "unable to open database file" once a query is
            # large enough to need a temporary index.
            conn.execute("PRAGMA temp_store = MEMORY")
            yield conn
        finally:
            conn.close()

    def _initialize(self) -> None:
        with self._connection() as conn:
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
            except sqlite3.DatabaseError:
                # Some read-only/odd filesystems do not support WAL; the normal
                # journal still gives correct durable imports.
                pass
            conn.executescript(SCHEMA)
            row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if row is None:
                conn.execute(
                    "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
            elif str(row["value"]) != str(SCHEMA_VERSION):
                raise LensValidationError(
                    f"unsupported schema version {row['value']} (this build expects {SCHEMA_VERSION})"
                )
            key_row = conn.execute("SELECT value FROM meta WHERE key='fingerprint_key'").fetchone()
            if key_row is None:
                conn.execute(
                    "INSERT OR IGNORE INTO meta(key, value) VALUES('fingerprint_key', ?)",
                    (secrets.token_hex(32),),
                )
            conn.commit()

    def fingerprint_key(self) -> bytes:
        with self._connection() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key='fingerprint_key'").fetchone()
        if row is None:
            raise LensValidationError("database is missing its fingerprint key")
        try:
            return bytes.fromhex(str(row["value"]))
        except ValueError as exc:
            raise LensValidationError("database fingerprint key is corrupted") from exc

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._connection() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return default if row is None else str(row["value"])

    def set_meta(self, key: str, value: str) -> None:
        with self._connection() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            conn.commit()

    # -- self-monitor degradation state -----------------------------------
    def is_capture_enabled(self) -> bool:
        """Whether live capture (proxy/hooks) is enabled; default is on."""

        raw = self.get_meta("capture_enabled")
        if raw is None:
            return True
        return str(raw).strip().lower() not in {"0", "false", "off", "no"}

    def set_capture_enabled(self, enabled: bool) -> None:
        """Persist the master live-capture switch for all local processes."""

        self.set_meta("capture_enabled", "1" if enabled else "0")

    def get_budget_limits(self) -> tuple[float | None, float | None]:
        """Daily and monthly spend limits stored for this database (or None)."""

        values: list[float | None] = []
        for key in ("budget_daily_limit", "budget_monthly_limit"):
            raw = self.get_meta(key)
            if raw is None or str(raw).strip() == "":
                values.append(None)
                continue
            try:
                number = float(raw)
            except (TypeError, ValueError):
                values.append(None)
                continue
            values.append(number if number > 0 and number == number and abs(number) != float("inf") else None)
        return values[0], values[1]

    def set_budget_limits(self, daily_limit: float | None, monthly_limit: float | None) -> None:
        """Persist budget limits; None/blank clears that window."""

        from .budget import parse_budget_limit

        daily = parse_budget_limit(daily_limit)
        monthly = parse_budget_limit(monthly_limit)
        self.set_meta("budget_daily_limit", "" if daily is None else str(daily))
        self.set_meta("budget_monthly_limit", "" if monthly is None else str(monthly))

    def get_degrade_state(self) -> dict[str, Any]:
        raw = self.get_meta("degraded_state")
        if not raw:
            return {"degraded": False, "reason": None, "metric": None, "at": None}
        try:
            value = json.loads(raw)
        except ValueError:
            return {"degraded": False, "reason": None, "metric": None, "at": None}
        if not isinstance(value, dict):
            return {"degraded": False, "reason": None, "metric": None, "at": None}
        return {
            "degraded": bool(value.get("degraded", False)),
            "reason": value.get("reason"),
            "metric": value.get("metric"),
            "at": value.get("at"),
        }

    def set_degrade_state(self, *, reason: str, metric: str, at: str | None = None) -> dict[str, Any]:
        state = {
            "degraded": True,
            "reason": str(reason)[:300],
            "metric": str(metric)[:100],
            "at": normalize_timestamp(at),
        }
        self.set_meta("degraded_state", json.dumps(state, ensure_ascii=False, sort_keys=True))
        return state

    def clear_degrade_state(self) -> None:
        self.set_meta(
            "degraded_state",
            json.dumps({"degraded": False, "reason": None, "metric": None, "at": None}),
        )

    def storage_mb(self) -> float:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(self.path) + suffix)
            try:
                total += candidate.stat().st_size
            except OSError:
                pass
        return round(total / (1024 * 1024), 6)

    def set_fingerprint_key(self, key: bytes) -> None:
        """Test/advanced helper. Never rotate a key on a populated database."""

        self.set_meta("fingerprint_key", key.hex())

    # -- write path --------------------------------------------------------
    def apply_record(
        self,
        record: RequestRecord,
        *,
        policy: GuardrailsConfig | None = None,
    ) -> ApplyResult:
        policy = policy or GuardrailsConfig()
        timestamp = normalize_timestamp(record.timestamp)
        with self._connection() as conn:
            existing = conn.execute(
                "SELECT is_retry, is_loop, retry_of, unused_tool_schema_tokens "
                "FROM requests WHERE request_id=?",
                (record.request_id,),
            ).fetchone()
            if existing is not None:
                return ApplyResult(
                    inserted=False,
                    is_retry=bool(existing["is_retry"]),
                    is_loop=bool(existing["is_loop"]),
                    retry_of=existing["retry_of"],
                    unused_tool_schema_tokens=int(existing["unused_tool_schema_tokens"]),
                )
            try:
                conn.execute("BEGIN IMMEDIATE")
                is_retry = bool(record.is_retry)
                retry_of = record.retry_of
                retry_reason = record.retry_reason
                attempt = max(record.attempt, 1)
                if not is_retry and record.request_fingerprint and policy.retry_window_seconds >= 0:
                    cutoff = _cutoff_iso(timestamp, policy.retry_window_seconds)
                    previous = conn.execute(
                        "SELECT request_id, status, attempt FROM requests "
                        "WHERE session_id=? AND request_fingerprint=? "
                        "AND timestamp >= ? AND timestamp <= ? "
                        "ORDER BY timestamp DESC, rowid DESC LIMIT 1",
                        (
                            record.session_id,
                            record.request_fingerprint,
                            cutoff,
                            timestamp,
                        ),
                    ).fetchone()
                    if previous is not None:
                        is_retry = True
                        retry_of = str(previous["request_id"])
                        retry_reason = (
                            "retry_after_error"
                            if str(previous["status"]) != "ok"
                            else "repeated_request_in_window"
                        )
                        attempt = max(attempt, int(previous["attempt"]) + 1)

                context_json = json.dumps(
                    record.context_breakdown.to_dict(),
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                )
                metadata_json = json.dumps(
                    record.metadata, ensure_ascii=False, separators=(",", ":"), sort_keys=True
                )
                conn.execute(
                    """
                    INSERT INTO requests(
                      request_id, session_id, task_id, timestamp, model, provider,
                      input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
                      reasoning_tokens, tool_schema_tokens, unused_tool_schema_tokens,
                      called_tool_schema_tokens, tool_result_tokens, context_breakdown_json,
                      estimated_cost, currency, price_source, latency_ms, time_to_first_token_ms,
                      local_compute_seconds, is_estimated, usage_source, status, error_class,
                      attempt, retry_of, retry_reason, loop_signature, is_retry, is_loop,
                      finish_reason, streamed, request_fingerprint, metadata_json, created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        record.request_id,
                        record.session_id,
                        record.task_id,
                        timestamp,
                        record.model,
                        record.provider,
                        record.input_tokens,
                        record.output_tokens,
                        record.cache_read_tokens,
                        record.cache_write_tokens,
                        record.reasoning_tokens,
                        record.tool_schema_tokens,
                        record.unused_tool_schema_tokens,
                        record.called_tool_schema_tokens,
                        record.tool_result_tokens,
                        context_json,
                        record.estimated_cost,
                        record.currency,
                        record.price_source,
                        record.latency_ms,
                        record.time_to_first_token_ms,
                        record.local_compute_seconds,
                        1 if record.is_estimated else 0,
                        record.usage_source,
                        record.status,
                        record.error_class,
                        attempt,
                        retry_of,
                        retry_reason,
                        record.loop_signature,
                        1 if is_retry else 0,
                        1 if record.is_loop else 0,
                        record.finish_reason,
                        1 if record.streamed else 0,
                        record.request_fingerprint,
                        metadata_json,
                        now_iso(),
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO sessions(session_id, started_at, task_id, status)
                    VALUES (?, ?, ?, 'active')
                    ON CONFLICT(session_id) DO UPDATE SET
                      started_at = CASE WHEN excluded.started_at < sessions.started_at
                                        THEN excluded.started_at ELSE sessions.started_at END,
                      task_id = CASE WHEN sessions.task_id = 'unassigned'
                                     THEN excluded.task_id ELSE sessions.task_id END
                    """,
                    (record.session_id, timestamp, record.task_id),
                )
                conn.executemany(
                    "INSERT INTO request_tools(request_id, tool_name, schema_tokens, called) "
                    "VALUES (?, ?, ?, 0) "
                    "ON CONFLICT(request_id, tool_name) DO UPDATE SET "
                    "schema_tokens = MAX(request_tools.schema_tokens, excluded.schema_tokens)",
                    [
                        (record.request_id, tool.name, tool.schema_tokens)
                        for tool in record.tools
                    ],
                )

                existing_invocations = {
                    str(row["call_id"]): row
                    for row in conn.execute(
                        "SELECT * FROM tool_invocations WHERE request_id=?",
                        (record.request_id,),
                    ).fetchall()
                }
                # Invocations may have arrived early from on_tool_call hooks.
                incoming: dict[str, dict[str, Any]] = {}
                for call in record.tool_calls:
                    prior = existing_invocations.get(call.call_id)
                    if prior is not None:
                        incoming[call.call_id] = {
                            "tool_name": str(prior["tool_name"]),
                            "args_hash": prior["args_hash"] or call.args_hash,
                            "status": str(prior["status"]),
                            "error_class": prior["error_class"],
                            "latency_ms": prior["latency_ms"],
                            "result_tokens": int(prior["result_tokens"]),
                            "is_loop": bool(prior["is_loop"] or call.is_loop),
                        }
                    else:
                        incoming[call.call_id] = {
                            "tool_name": call.name,
                            "args_hash": call.args_hash,
                            "status": call.status or "requested",
                            "error_class": call.error_class,
                            "latency_ms": call.latency_ms,
                            "result_tokens": call.result_tokens,
                            "is_loop": bool(call.is_loop),
                        }
                for call_id, row in existing_invocations.items():
                    if call_id not in incoming:
                        incoming[call_id] = {
                            "tool_name": str(row["tool_name"]),
                            "args_hash": row["args_hash"],
                            "status": str(row["status"]),
                            "error_class": row["error_class"],
                            "latency_ms": row["latency_ms"],
                            "result_tokens": int(row["result_tokens"]),
                            "is_loop": bool(row["is_loop"]),
                        }

                is_loop = bool(record.is_loop)
                loop_signature = record.loop_signature
                for call_id, call_data in incoming.items():
                    tool_name = call_data["tool_name"]
                    args_hash = call_data["args_hash"]
                    already_loop = call_data["is_loop"]
                    prior = existing_invocations.get(call_id)
                    if prior is None:
                        conn.execute(
                            "INSERT INTO tool_invocations("
                            "request_id, call_id, tool_name, args_hash, status, error_class, latency_ms, "
                            "result_tokens, is_loop) VALUES (?,?,?,?,?,?,?,?,?)",
                            (
                                record.request_id,
                                call_id,
                                tool_name,
                                args_hash,
                                call_data["status"],
                                call_data["error_class"],
                                call_data["latency_ms"],
                                call_data["result_tokens"],
                                1 if already_loop else 0,
                            ),
                        )
                    else:
                        conn.execute(
                            "UPDATE tool_invocations SET tool_name=?, args_hash=COALESCE(args_hash, ?) "
                            "WHERE request_id=? AND call_id=?",
                            (tool_name, args_hash, record.request_id, call_id),
                        )
                    loop_flag = already_loop
                    if not loop_flag and args_hash:
                        previous_count = self._previous_call_count(
                            conn,
                            session_id=record.session_id,
                            tool_name=tool_name,
                            args_hash=args_hash,
                            at_timestamp=timestamp,
                            window_seconds=policy.loop_window_seconds,
                            exclude_request_id=record.request_id,
                            exclude_call_id=call_id,
                        )
                        if previous_count + 1 >= policy.loop_repeat_threshold:
                            loop_flag = True
                    if loop_flag:
                        conn.execute(
                            "UPDATE tool_invocations SET is_loop=1 WHERE request_id=? AND call_id=?",
                            (record.request_id, call_id),
                        )
                        is_loop = True
                        loop_signature = loop_signature or args_hash

                if is_loop != bool(record.is_loop) or loop_signature != record.loop_signature:
                    conn.execute(
                        "UPDATE requests SET is_loop=?, loop_signature=? WHERE request_id=?",
                        (1 if is_loop else 0, loop_signature, record.request_id),
                    )
                self._refresh_tool_columns(conn, record.request_id)
                unused = conn.execute(
                    "SELECT unused_tool_schema_tokens FROM requests WHERE request_id=?",
                    (record.request_id,),
                ).fetchone()
                conn.commit()
                return ApplyResult(
                    inserted=True,
                    is_retry=is_retry,
                    is_loop=is_loop,
                    retry_of=retry_of,
                    unused_tool_schema_tokens=int(unused[0]) if unused else 0,
                )
            except Exception:
                conn.rollback()
                raise

    def _previous_call_count(
        self,
        conn: sqlite3.Connection,
        *,
        session_id: str,
        tool_name: str,
        args_hash: str,
        at_timestamp: str,
        window_seconds: float,
        exclude_request_id: str,
        exclude_call_id: str,
    ) -> int:
        cutoff = _cutoff_iso(at_timestamp, window_seconds)
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM tool_invocations ti "
            "JOIN requests r ON r.request_id = ti.request_id "
            "WHERE r.session_id=? AND ti.tool_name=? AND ti.args_hash=? "
            "AND r.timestamp >= ? AND r.timestamp <= ? "
            "AND NOT (ti.request_id=? AND ti.call_id=?)",
            (
                session_id,
                tool_name,
                args_hash,
                cutoff,
                at_timestamp,
                exclude_request_id,
                exclude_call_id,
            ),
        ).fetchone()
        return int(row["n"]) if row else 0

    def _refresh_tool_columns(self, conn: sqlite3.Connection, request_id: str) -> None:
        conn.execute(
            """
            UPDATE request_tools SET called = CASE WHEN EXISTS (
              SELECT 1 FROM tool_invocations ti
              WHERE ti.request_id=request_tools.request_id AND ti.tool_name=request_tools.tool_name
            ) THEN 1 ELSE 0 END
            WHERE request_id=?
            """,
            (request_id,),
        )
        tool_rows = conn.execute(
            "SELECT schema_tokens, called FROM request_tools WHERE request_id=?",
            (request_id,),
        ).fetchall()
        if tool_rows:
            total = sum(int(row["schema_tokens"]) for row in tool_rows)
            unused = sum(
                int(row["schema_tokens"]) for row in tool_rows if not int(row["called"])
            )
            conn.execute(
                "UPDATE requests SET tool_schema_tokens=?, unused_tool_schema_tokens=?, "
                "called_tool_schema_tokens=? WHERE request_id=?",
                (total, unused, total - unused, request_id),
            )
        inv = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(result_tokens), 0) AS tokens "
            "FROM tool_invocations WHERE request_id=?",
            (request_id,),
        ).fetchone()
        if inv is not None and int(inv["n"]) > 0:
            conn.execute(
                "UPDATE requests SET tool_result_tokens=? WHERE request_id=?",
                (int(inv["tokens"]), request_id),
            )

    def apply_tool_call(
        self,
        *,
        request_id: str,
        call_id: str,
        tool_name: str,
        args_hash: str | None = None,
        policy: GuardrailsConfig | None = None,
    ) -> bool:
        """Upsert a tool-call event. Returns whether the parent request exists."""

        policy = policy or GuardrailsConfig()
        rid = clean_id(request_id, "", max_len=200)
        cid = clean_id(call_id, "", max_len=200)
        tool = clean_id(tool_name, "", max_len=200)
        if not rid or not cid or not tool:
            return False
        with self._connection() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                parent = conn.execute(
                    "SELECT session_id, timestamp FROM requests WHERE request_id=?", (rid,)
                ).fetchone()
                existing = conn.execute(
                    "SELECT args_hash, is_loop FROM tool_invocations WHERE request_id=? AND call_id=?",
                    (rid, cid),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO tool_invocations(request_id, call_id, tool_name, args_hash, "
                        "status, is_loop) VALUES (?, ?, ?, ?, 'running', 0)",
                        (rid, cid, tool, args_hash),
                    )
                else:
                    conn.execute(
                        "UPDATE tool_invocations SET tool_name=?, args_hash=COALESCE(args_hash, ?), "
                        "status=CASE WHEN status='requested' THEN 'running' ELSE status END "
                        "WHERE request_id=? AND call_id=?",
                        (tool, args_hash, rid, cid),
                    )
                loop_flag = bool(existing is not None and existing["is_loop"])
                effective_hash = (
                    existing["args_hash"]
                    if existing is not None and existing["args_hash"]
                    else args_hash
                )
                if not loop_flag and parent is not None and effective_hash:
                    prev = self._previous_call_count(
                        conn,
                        session_id=str(parent["session_id"]),
                        tool_name=tool,
                        args_hash=effective_hash,
                        at_timestamp=str(parent["timestamp"]),
                        window_seconds=policy.loop_window_seconds,
                        exclude_request_id=rid,
                        exclude_call_id=cid,
                    )
                    if prev + 1 >= policy.loop_repeat_threshold:
                        loop_flag = True
                        conn.execute(
                            "UPDATE tool_invocations SET is_loop=1 WHERE request_id=? AND call_id=?",
                            (rid, cid),
                        )
                        conn.execute(
                            "UPDATE requests SET is_loop=1, loop_signature=COALESCE(loop_signature, ?) "
                            "WHERE request_id=?",
                            (effective_hash, rid),
                        )
                if parent is not None:
                    self._refresh_tool_columns(conn, rid)
                conn.commit()
                return parent is not None
            except Exception:
                conn.rollback()
                raise

    def apply_tool_result(
        self,
        *,
        request_id: str,
        call_id: str,
        status: str = "succeeded",
        error_class: str | None = None,
        latency_ms: float | None = None,
        result_tokens: int | None = None,
    ) -> bool:
        rid = clean_id(request_id, "", max_len=200)
        cid = clean_id(call_id, "", max_len=200)
        if not rid or not cid:
            return False
        normalized_status = clean_id(status, "succeeded", max_len=32).lower()
        try:
            latency = optional_nonneg_float(latency_ms, "latency_ms")
        except LensValidationError:
            latency = None
        if result_tokens is not None:
            try:
                tokens = max(int(result_tokens), 0)
            except (TypeError, ValueError):
                tokens = None
        else:
            tokens = None
        with self._connection() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT tool_name FROM tool_invocations WHERE request_id=? AND call_id=?",
                    (rid, cid),
                ).fetchone()
                if existing is None:
                    conn.rollback()
                    return False
                conn.execute(
                    "UPDATE tool_invocations SET status=?, error_class=COALESCE(?, error_class), "
                    "latency_ms=COALESCE(?, latency_ms), result_tokens=COALESCE(?, result_tokens) "
                    "WHERE request_id=? AND call_id=?",
                    (
                        normalized_status,
                        clean_id(error_class, "", max_len=100) or None,
                        latency,
                        tokens,
                        rid,
                        cid,
                    ),
                )
                self._refresh_tool_columns(conn, rid)
                conn.commit()
                return True
            except Exception:
                conn.rollback()
                raise

    def apply_session_end(
        self,
        session_id: str,
        *,
        status: str = "completed",
        ended_at: str | None = None,
        task_id: str | None = None,
    ) -> None:
        sid = clean_id(session_id, "", max_len=200)
        if not sid:
            return
        ts = normalize_timestamp(ended_at)
        clean_status = clean_id(status, "completed", max_len=32).lower()
        with self._connection() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT session_id FROM sessions WHERE session_id=?", (sid,)
                ).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO sessions(session_id, started_at, ended_at, task_id, status) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (sid, ts, ts, clean_id(task_id, "unassigned"), clean_status),
                    )
                else:
                    conn.execute(
                        "UPDATE sessions SET ended_at=?, status=?, "
                        "task_id=CASE WHEN ? IS NOT NULL THEN ? ELSE task_id END "
                        "WHERE session_id=?",
                        (ts, clean_status, task_id, clean_id(task_id, "unassigned"), sid),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    # -- read path ---------------------------------------------------------
    @staticmethod
    def _filters(
        *,
        session_id: str | None = None,
        task_id: str | None = None,
        model: str | None = None,
        alias: str = "r",
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if session_id is not None:
            clauses.append(f"{alias}.session_id = ?")
            params.append(session_id)
        if task_id is not None:
            clauses.append(f"{alias}.task_id = ?")
            params.append(task_id)
        if model is not None:
            clauses.append(f"{alias}.model = ?")
            params.append(model)
        return (" AND ".join(clauses) if clauses else "1=1"), params

    def get_records(
        self,
        *,
        session_id: str | None = None,
        task_id: str | None = None,
        model: str | None = None,
    ) -> list[RequestRecord]:
        where, params = self._filters(
            session_id=session_id, task_id=task_id, model=model
        )
        with self._connection() as conn:
            rows = conn.execute(
                f"SELECT r.* FROM requests r WHERE {where} ORDER BY r.timestamp, r.request_id",
                params,
            ).fetchall()
            tool_rows = conn.execute(
                "SELECT t.request_id, t.tool_name, t.schema_tokens FROM request_tools t "
                f"JOIN requests r ON r.request_id=t.request_id WHERE {where} "
                "ORDER BY t.request_id, t.rowid",
                params,
            ).fetchall()
            call_rows = conn.execute(
                "SELECT ti.request_id, ti.call_id, ti.tool_name, ti.args_hash, ti.status, "
                "ti.error_class, ti.latency_ms, ti.result_tokens, ti.is_loop "
                "FROM tool_invocations ti JOIN requests r ON r.request_id=ti.request_id "
                f"WHERE {where} ORDER BY r.timestamp, r.request_id, ti.rowid",
                params,
            ).fetchall()
        tools_by_request: dict[str, list[ToolDefinition]] = {}
        for row in tool_rows:
            tools_by_request.setdefault(str(row["request_id"]), []).append(
                ToolDefinition(name=str(row["tool_name"]), schema_tokens=int(row["schema_tokens"]))
            )
        calls_by_request: dict[str, list[ToolCall]] = {}
        for row in call_rows:
            calls_by_request.setdefault(str(row["request_id"]), []).append(
                ToolCall(
                    call_id=str(row["call_id"]),
                    name=str(row["tool_name"]),
                    args_hash=row["args_hash"],
                    status=str(row["status"]),
                    error_class=row["error_class"],
                    latency_ms=row["latency_ms"],
                    result_tokens=int(row["result_tokens"]),
                    is_loop=bool(row["is_loop"]),
                )
            )
        records: list[RequestRecord] = []
        for row in rows:
            data = dict(row)
            rid = str(data["request_id"])
            try:
                context = json.loads(data.pop("context_breakdown_json") or "{}")
            except ValueError:
                context = {}
            try:
                metadata = json.loads(data.pop("metadata_json") or "{}")
            except ValueError:
                metadata = {}
            data.update(
                {
                    "context_breakdown": ContextBreakdown.from_mapping(context),
                    "metadata": metadata,
                    "tools": tools_by_request.get(rid, []),
                    "tool_calls": calls_by_request.get(rid, []),
                }
            )
            data.pop("created_at", None)
            records.append(RequestRecord.from_mapping(data))
        return records

    def get_request(self, request_id: str) -> RequestRecord | None:
        records = self.get_records()
        return next((record for record in records if record.request_id == request_id), None)

    def get_sessions(self) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT s.session_id, s.started_at, s.ended_at, s.task_id, s.status, "
                "COUNT(r.request_id) AS request_count "
                "FROM sessions s LEFT JOIN requests r ON r.session_id=s.session_id "
                "GROUP BY s.session_id ORDER BY s.started_at DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def get_session_choices(self) -> list[dict[str, Any]]:
        """Read-only session picker data: newest conversation first."""

        try:
            with self._connection() as conn:
                rows = conn.execute(
                    "SELECT r.session_id, COUNT(*) AS requests, "
                    "MIN(r.timestamp) AS first_at, MAX(r.timestamp) AS last_at, "
                    "COALESCE(SUM(CASE WHEN r.estimated_cost IS NULL THEN 0 ELSE r.estimated_cost END), 0) AS estimated_cost, "
                    "SUM(CASE WHEN r.estimated_cost IS NULL THEN 1 ELSE 0 END) AS unpriced_requests, "
                    "COALESCE(t.title, '') AS title "
                    "FROM requests r LEFT JOIN session_titles t ON t.session_id=r.session_id "
                    "GROUP BY r.session_id ORDER BY MAX(r.timestamp) DESC, r.session_id"
                ).fetchall()
        except sqlite3.OperationalError:
            # Older databases may not have the optional title table until the
            # DSH importer next initializes/updates the schema.
            with self._connection() as conn:
                rows = conn.execute(
                    "SELECT session_id, COUNT(*) AS requests, "
                    "MIN(timestamp) AS first_at, MAX(timestamp) AS last_at, "
                    "COALESCE(SUM(CASE WHEN estimated_cost IS NULL THEN 0 ELSE estimated_cost END), 0) AS estimated_cost, "
                    "SUM(CASE WHEN estimated_cost IS NULL THEN 1 ELSE 0 END) AS unpriced_requests "
                    "FROM requests GROUP BY session_id ORDER BY MAX(timestamp) DESC, session_id"
                ).fetchall()
        return [dict(row) for row in rows]

    def set_session_titles(self, titles: Mapping[str, str]) -> int:
        """Persist display titles from DSH session/title events (local metadata only)."""

        cleaned: list[tuple[str, str, str]] = []
        stamp = now_iso()
        for session_id, title in titles.items():
            sid = str(session_id or "").strip()
            value = " ".join(str(title or "").split())[:300]
            if sid and value:
                cleaned.append((sid, value, stamp))
        if not cleaned:
            return 0
        with self._connection() as conn:
            conn.executemany(
                "INSERT INTO session_titles(session_id, title, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET title=excluded.title, updated_at=excluded.updated_at",
                cleaned,
            )
            conn.commit()
        return len(cleaned)

    def get_session_titles(self) -> dict[str, str]:
        """Return stored session_id -> display title; empty when unavailable."""

        try:
            with self._connection() as conn:
                rows = conn.execute("SELECT session_id, title FROM session_titles").fetchall()
        except sqlite3.OperationalError:
            return {}
        return {str(row["session_id"]): str(row["title"]) for row in rows if row["title"]}

    def count_requests(self) -> int:
        with self._connection() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM requests").fetchone()
        return int(row["n"]) if row else 0

    def has_session_requests(self, session_id: str) -> bool:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM requests WHERE session_id=? LIMIT 1", (session_id,)
            ).fetchone()
        return row is not None

    def get_filter_options(self) -> dict[str, list[str]]:
        with self._connection() as conn:
            sessions = [str(row[0]) for row in conn.execute("SELECT DISTINCT session_id FROM requests ORDER BY session_id").fetchall()]
            tasks = [str(row[0]) for row in conn.execute("SELECT DISTINCT task_id FROM requests ORDER BY task_id").fetchall()]
            models = [str(row[0]) for row in conn.execute("SELECT DISTINCT model FROM requests ORDER BY model").fetchall()]
        return {"session_ids": sessions, "task_ids": tasks, "models": models}

    # -- metrics -----------------------------------------------------------
    def record_metrics(
        self,
        *,
        overhead_tokens: float,
        overhead_latency_ms: float,
        overhead_gpu_seconds: float,
        queue_depth: int = 0,
        dropped_events: int = 0,
        recorded_requests: int = 0,
        details: Mapping[str, Any] | None = None,
        timestamp: str | None = None,
    ) -> None:
        with self._connection() as conn:
            conn.execute(
                "INSERT INTO plugin_metrics(timestamp, plugin_overhead_tokens, "
                "plugin_overhead_latency_ms, plugin_overhead_gpu_seconds, plugin_storage_mb, "
                "queue_depth, dropped_events, recorded_requests, details_json) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    normalize_timestamp(timestamp),
                    float(overhead_tokens),
                    float(overhead_latency_ms),
                    float(overhead_gpu_seconds),
                    float(self.storage_mb()),
                    int(queue_depth),
                    int(dropped_events),
                    int(recorded_requests),
                    json.dumps(dict(details or {}), ensure_ascii=False, sort_keys=True),
                ),
            )
            conn.commit()

    def latest_metrics(self) -> dict[str, Any] | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM plugin_metrics ORDER BY id DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        data = dict(row)
        try:
            data["details"] = json.loads(data.pop("details_json") or "{}")
        except ValueError:
            data["details"] = {}
        return data

    def metrics_history(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM plugin_metrics ORDER BY id DESC LIMIT ?", (max(int(limit), 1),)
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in reversed(rows):
            item = dict(row)
            try:
                item["details"] = json.loads(item.pop("details_json") or "{}")
            except ValueError:
                item["details"] = {}
            result.append(item)
        return result

    # -- optional enrichment persistence ----------------------------------
    def daily_enrichment_usage(self, day: str) -> tuple[int, int]:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS calls, COALESCE(SUM(input_tokens + output_tokens), 0) AS tokens "
                "FROM enrichment_runs WHERE timestamp LIKE ? "
                "AND status IN ('ok', 'error', 'ok_estimated')",
                (f"{day}%",),
            ).fetchone()
        return (int(row["calls"]) if row else 0, int(row["tokens"]) if row else 0)

    def enrichment_overhead_totals(self) -> tuple[int, float]:
        """All-time tokens and inference seconds spent by the plugin's own model."""

        with self._connection() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(input_tokens + output_tokens), 0) AS tokens, "
                "COALESCE(SUM(COALESCE(gpu_seconds, 0)), 0) AS seconds FROM enrichment_runs"
            ).fetchone()
        return (int(row["tokens"]) if row else 0, float(row["seconds"]) if row else 0.0)

    def save_enrichment_run(self, run: Mapping[str, Any]) -> int:
        with self._connection() as conn:
            cursor = conn.execute(
                "INSERT INTO enrichment_runs(session_id, timestamp, provider, model, endpoint_host, "
                "status, input_tokens, output_tokens, latency_ms, gpu_seconds, summary, "
                "suggestions_json, error_class, sampled, manual) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    clean_id(run.get("session_id"), "unassigned"),
                    normalize_timestamp(run.get("timestamp")),
                    clean_id(run.get("provider"), "unknown", max_len=64),
                    clean_id(run.get("model"), "unknown", max_len=200),
                    clean_id(run.get("endpoint_host"), "", max_len=200),
                    clean_id(run.get("status"), "ok", max_len=32),
                    int(run.get("input_tokens", 0) or 0),
                    int(run.get("output_tokens", 0) or 0),
                    optional_nonneg_float(run.get("latency_ms"), "latency_ms"),
                    optional_nonneg_float(run.get("gpu_seconds"), "gpu_seconds"),
                    str(run.get("summary"))[:20000] if run.get("summary") is not None else None,
                    json.dumps(run.get("suggestions") or [], ensure_ascii=False)[:20000],
                    (str(run.get("error_class"))[:100] if run.get("error_class") else None),
                    1 if run.get("sampled", True) else 0,
                    1 if run.get("manual", False) else 0,
                ),
            )
            conn.commit()
            return int(cursor.lastrowid)

    def latest_enrichments(self, *, session_id: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        with self._connection() as conn:
            if session_id is None:
                rows = conn.execute(
                    "SELECT * FROM enrichment_runs ORDER BY id DESC LIMIT ?", (int(limit),)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM enrichment_runs WHERE session_id=? ORDER BY id DESC LIMIT ?",
                    (session_id, int(limit)),
                ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["suggestions"] = json.loads(item.pop("suggestions_json") or "[]")
            except ValueError:
                item["suggestions"] = []
            results.append(item)
        return results
