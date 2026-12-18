from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

from agentcost_lens.config import GuardrailsConfig
from agentcost_lens.db import Database
from agentcost_lens.importers import (
    import_jsonl,
    import_lens_db,
    import_rows,
    import_sqlite_log,
)
from agentcost_lens.models import RequestRecord
from agentcost_lens.pricing import PriceTable
from agentcost_lens.tokens import HeuristicTokenizer

PRICES = PriceTable.from_mapping(
    {
        "models": {
            "demo": {"input": 2, "output": 8, "cache_read": 0.5, "cache_write": 2.5},
            "local-*": {"input": 1, "output": 2},
        }
    }
)


def _records() -> list[dict[str, Any]]:
    tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "read a file " + "PRIVATE_DESCRIPTION",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "search",
                "description": "search the web",
                "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
            },
        },
    ]
    openai_row = {
        "session_id": "import-openai",
        "task_id": "refactor",
        "timestamp": "2026-01-02T00:00:00.000Z",
        "latency_ms": 1200.0,
        "request": {
            "model": "demo",
            "messages": [
                {"role": "system", "content": "PRIVATE_SYSTEM_PROMPT"},
                {"role": "user", "content": "PRIVATE_USER_PROMPT"},
            ],
            "tools": tools,
        },
        "response": {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "PRIVATE_ASSISTANT_OUTPUT",
                        "tool_calls": [
                            {
                                "id": "call-a",
                                "type": "function",
                                "function": {"name": "read_file", "arguments": "{\"path\":\"PRIVATE_PATH\"}"},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 100,
                "prompt_tokens_details": {"cached_tokens": 600},
                "completion_tokens_details": {"reasoning_tokens": 20},
            },
        },
    }
    ollama_row = {
        "session_id": "import-ollama",
        "task_id": "local-qa",
        "timestamp": "2026-01-02T00:01:00.000Z",
        "provider": "ollama",
        "request": {"model": "local-demo", "messages": [{"role": "user", "content": "PRIVATE_OLLAMA_PROMPT"}], "tools": tools},
        "response": {
            "model": "local-demo",
            "done": True,
            "done_reason": "stop",
            "message": {
                "role": "assistant",
                "content": "PRIVATE_OLLAMA_OUTPUT",
                "tool_calls": [{"function": {"name": "search", "arguments": {"query": "PRIVATE_QUERY"}}}],
            },
            "prompt_eval_count": 90,
            "eval_count": 12,
            "total_duration": 9_000_000_000,
            "prompt_eval_duration": 1_500_000_000,
            "eval_duration": 500_000_000,
            "load_duration": 2_000_000_000,
        },
    }
    anthropic_row = {
        "session_id": "import-anthropic",
        "task_id": "write",
        "timestamp": "2026-01-02T00:02:00.000Z",
        "provider": "anthropic",
        "request": {"model": "demo", "messages": [{"role": "user", "content": "PRIVATE_ANTHROPIC_PROMPT"}], "tools": tools},
        "response": {
            "type": "message",
            "role": "assistant",
            "content": [
                {"type": "text", "text": "PRIVATE_ANTHROPIC_OUTPUT"},
                {"type": "tool_use", "id": "toolu-1", "name": "search", "input": {"query": "PRIVATE_ANTHROPIC_QUERY"}},
            ],
            "stop_reason": "tool_use",
            "usage": {
                "input_tokens": 100,
                "output_tokens": 30,
                "cache_read_input_tokens": 500,
                "cache_creation_input_tokens": 50,
            },
        },
    }
    fallback_row = {
        "session_id": "import-estimated",
        "task_id": "chat",
        "timestamp": "2026-01-02T00:03:00.000Z",
        "model": "demo",
        "messages": [{"role": "user", "content": "PRIVATE_FALLBACK_PROMPT"}],
        "tools": tools,
        "response": "PRIVATE_FALLBACK_OUTPUT " * 4,
    }
    canonical_record = RequestRecord.from_mapping(
        {
            "request_id": "canon-1",
            "session_id": "import-canon",
            "task_id": "canonical",
            "timestamp": "2026-01-02T00:04:00.000Z",
            "model": "demo",
            "provider": "openai",
            "input_tokens": 200,
            "output_tokens": 10,
            "cache_read_tokens": 50,
            "cache_write_tokens": 0,
            "reasoning_tokens": 0,
            "tool_schema_tokens": 30,
            "tools": [{"name": "search", "schema_tokens": 30}],
            "tool_calls": [
                {
                    "call_id": "canon-call",
                    "name": "search",
                    "args_hash": "abc",
                    "status": "succeeded",
                    "latency_ms": 3.5,
                    "result_tokens": 7,
                    "is_loop": False,
                }
            ],
            "context_breakdown": {"system": 0, "tools": 30, "history": 200, "memory": 0, "retrieved": 0},
            "estimated_cost": 0.00056,
            "currency": "USD",
            "price_source": "table:demo",
            "latency_ms": 100,
            "is_estimated": False,
            "usage_source": "openai:prompt_tokens",
        }
    )
    return [openai_row, ollama_row, anthropic_row, fallback_row, canonical_record.to_dict()]


class ImporterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "lens.sqlite3")
        self.tokenizer = HeuristicTokenizer()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_jsonl(self, rows: list[dict[str, Any]], *, extra_lines: list[str] | None = None) -> Path:
        path = self.root / "session.jsonl"
        lines = [json.dumps(row, ensure_ascii=False) for row in rows]
        lines.extend(extra_lines or [])
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def test_import_jsonl_mixed_shapes_and_duplicate_reimport(self) -> None:
        path = self._write_jsonl(
            _records(),
            extra_lines=["{not valid json", json.dumps({"hello": "world"})],
        )
        stats = import_jsonl(path, self.db, tokenizer=self.tokenizer, price_table=PRICES)
        self.assertEqual(stats.format, "jsonl")
        self.assertEqual(stats.rows_seen, 7)
        self.assertEqual(stats.imported, 5)
        self.assertEqual(stats.duplicates, 0)
        self.assertEqual(stats.skipped, 2)
        self.assertEqual(len(stats.errors), 2)
        self.assertIn("invalid JSON", stats.errors[0])
        self.assertEqual(self.db.count_requests(), 5)

        by_session = {r.session_id: r for r in self.db.get_records()}
        self.assertEqual(set(by_session), {"import-openai", "import-ollama", "import-anthropic", "import-estimated", "import-canon"})

        openai = by_session["import-openai"]
        self.assertEqual((openai.input_tokens, openai.cache_read_tokens, openai.output_tokens), (400, 600, 100))
        self.assertEqual(openai.reasoning_tokens, 20)
        self.assertEqual(openai.total_input_tokens, 1000)
        self.assertFalse(openai.is_estimated)
        self.assertEqual(openai.usage_source, "openai:prompt_tokens")
        self.assertEqual(openai.estimated_cost, 0.0019)
        self.assertEqual(openai.task_id, "refactor")
        self.assertEqual(openai.latency_ms, 1200.0)
        self.assertEqual(openai.finish_reason, "tool_calls")
        self.assertEqual([call.name for call in openai.tool_calls], ["read_file"])
        self.assertEqual(openai.tool_calls[0].call_id, "call-a")
        self.assertGreater(openai.tool_schema_tokens, 0)
        self.assertGreater(openai.unused_tool_schema_tokens, 0)
        self.assertEqual(openai.unused_tool_schema_tokens, sum(t.schema_tokens for t in openai.tools if t.name == "search"))

        ollama = by_session["import-ollama"]
        self.assertEqual((ollama.input_tokens, ollama.output_tokens), (90, 12))
        self.assertEqual(ollama.local_compute_seconds, 2.0)
        self.assertEqual(ollama.provider, "ollama")
        self.assertEqual(ollama.usage_source, "ollama:native_usage")
        self.assertEqual(ollama.estimated_cost, 0.000114)
        self.assertEqual(ollama.tool_calls[0].name, "search")
        self.assertEqual(ollama.unused_tool_schema_tokens, sum(t.schema_tokens for t in ollama.tools if t.name == "read_file"))
        self.assertEqual(ollama.usage_source, "ollama:native_usage")

        anthropic = by_session["import-anthropic"]
        self.assertEqual((anthropic.input_tokens, anthropic.cache_read_tokens, anthropic.cache_write_tokens, anthropic.output_tokens), (100, 500, 50, 30))
        self.assertEqual(anthropic.usage_source, "anthropic:usage")
        self.assertEqual(anthropic.estimated_cost, 0.000815)
        self.assertEqual(anthropic.tool_calls[0].name, "search")

        estimated = by_session["import-estimated"]
        self.assertTrue(estimated.is_estimated)
        self.assertEqual(estimated.usage_source, "tokenizer:heuristic-v1")
        self.assertEqual(estimated.input_tokens, estimated.context_breakdown.total())
        self.assertGreater(estimated.output_tokens, 0)
        self.assertIsNotNone(estimated.estimated_cost)

        canonical = by_session["import-canon"]
        self.assertEqual(canonical.tool_calls[0].status, "succeeded")
        self.assertEqual(canonical.tool_calls[0].latency_ms, 3.5)
        self.assertEqual(canonical.tool_calls[0].result_tokens, 7)
        self.assertEqual(canonical.tool_result_tokens, 7)
        self.assertEqual(canonical.unused_tool_schema_tokens, 0)
        self.assertEqual(canonical.estimated_cost, 0.00056)

        raw_blob = self.db.path.read_bytes()
        wal = Path(str(self.db.path) + "-wal")
        blobs = [raw_blob] + ([wal.read_bytes()] if wal.exists() else [])
        for secret in (
            b"PRIVATE_SYSTEM_PROMPT",
            b"PRIVATE_USER_PROMPT",
            b"PRIVATE_ASSISTANT_OUTPUT",
            b"PRIVATE_PATH",
            b"PRIVATE_OLLAMA_OUTPUT",
            b"PRIVATE_ANTHROPIC_OUTPUT",
            b"PRIVATE_FALLBACK_OUTPUT",
            b"PRIVATE_DESCRIPTION",
        ):
            for blob in blobs:
                self.assertNotIn(secret, blob)

        again = import_jsonl(path, self.db, tokenizer=self.tokenizer, price_table=PRICES)
        self.assertEqual(again.imported, 0)
        self.assertEqual(again.duplicates, 5)
        self.assertEqual(again.skipped, 2)
        self.assertEqual(self.db.count_requests(), 5)

    def test_explicit_row_request_id_and_bad_canonical_rows_do_not_leak(self) -> None:
        rows = [
            {
                "request_id": "explicit-id",
                "session_id": "s",
                "model": "demo",
                "messages": [{"role": "user", "content": "PRIVATE_SECRET"}],
                "response": {"choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 2}},
            },
            {"request_id": "bad-canon", "input_tokens": -4, "metadata": {"prompt": "PRIVATE_BAD_METADATA"}},
            {"request_id": "missing-model", "input_tokens": 5, "output_tokens": 2, "session_id": "s"},
            "not-an-object",
        ]
        stats = import_rows(rows, self.db, source_name="unit-memory", price_table=PRICES)
        self.assertEqual(stats.rows_seen, 4)
        self.assertEqual(stats.imported, 2)
        self.assertEqual(stats.skipped, 2)
        self.assertTrue(all("PRIVATE" not in error for error in stats.errors))
        self.assertEqual(self.db.get_records(session_id="s")[0].request_id, "explicit-id")
        self.assertTrue(any(r.request_id == "missing-model" for r in self.db.get_records()))

    def test_retries_may_be_detected_on_chronological_imports(self) -> None:
        base = {
            "session_id": "s-retry-import",
            "timestamp": "2026-01-02T00:00:00.000Z",
            "request": {"model": "demo", "messages": [{"role": "user", "content": "same"}]},
            "response": {"choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 10, "completion_tokens": 2}},
        }
        rows = []
        for minute in (0, 1):
            row = json.loads(json.dumps(base))
            row["timestamp"] = f"2026-01-02T00:0{minute}:00.000Z"
            rows.append(row)
        stats = import_rows(rows, self.db)
        self.assertEqual(stats.imported, 2)
        records = self.db.get_records(session_id="s-retry-import")
        self.assertEqual(len(records), 2)
        self.assertEqual([r.attempt for r in records], [1, 2])
        self.assertTrue(records[1].is_retry)
        self.assertEqual(records[1].retry_of, records[0].request_id)

    def test_import_sqlite_generic_table_with_payload_column(self) -> None:
        source = self.root / "app-logs.sqlite3"
        conn = sqlite3.connect(source)
        conn.execute("CREATE TABLE logs (id INTEGER PRIMARY KEY, session_id TEXT, payload TEXT)")
        exchange = _records()[0]
        payload = {"request": exchange["request"], "response": exchange["response"], "timestamp": exchange["timestamp"]}
        conn.execute("INSERT INTO logs(id, session_id, payload) VALUES (1, 'sqlite-session', ?)", (json.dumps(payload),))
        conn.execute("INSERT INTO logs(id, session_id, payload) VALUES (2, 'sqlite-session', ?)", ("not json",))
        conn.commit()
        conn.close()
        stats = import_sqlite_log(source, self.db, table="logs", column="payload", price_table=PRICES)
        self.assertEqual(stats.imported, 1)
        self.assertEqual(stats.skipped, 1)
        self.assertEqual(stats.rows_seen, 2)
        record = self.db.get_records(session_id="sqlite-session")[0]
        self.assertEqual(record.input_tokens, 400)
        self.assertEqual(record.cache_read_tokens, 600)
        self.assertEqual(record.estimated_cost, 0.0019)

        # Entire row as exchange when no payload column is supplied.
        conn = sqlite3.connect(source)
        conn.execute(
            "CREATE TABLE exchanges (request TEXT, response TEXT, session_id TEXT, task_id TEXT, timestamp TEXT)"
        )
        conn.execute(
            "INSERT INTO exchanges VALUES (?, ?, 'sqlite-row-session', 'row-task', '2026-01-03T00:00:00.000Z')",
            (json.dumps(exchange["request"]), json.dumps(exchange["response"])),
        )
        conn.commit()
        conn.close()
        stats = import_sqlite_log(source, self.db, table="exchanges", price_table=PRICES)
        self.assertEqual(stats.imported, 1)
        record = self.db.get_records(session_id="sqlite-row-session")[0]
        self.assertEqual(record.task_id, "row-task")
        self.assertEqual((record.input_tokens, record.cache_read_tokens), (400, 600))

    def test_import_sqlite_validates_table_and_column(self) -> None:
        source = self.root / "empty.sqlite3"
        conn = sqlite3.connect(source)
        conn.execute("CREATE TABLE logs (payload TEXT)")
        conn.commit()
        conn.close()
        with self.assertRaises(ValueError):
            import_sqlite_log(source, self.db, table="does_not_exist")
        with self.assertRaises(ValueError):
            import_sqlite_log(source, self.db, table="logs", column="nope")
        with self.assertRaises(ValueError):
            import_sqlite_log(self.root / "missing.sqlite3", self.db, table="logs")

    def test_import_lens_database_copies_records_and_tool_details(self) -> None:
        import_jsonl(self._write_jsonl(_records()), self.db, price_table=PRICES)
        target = Database(self.root / "copy.sqlite3")
        stats = import_lens_db(self.db.path, target)
        self.assertEqual(stats.imported, 5)
        self.assertEqual(stats.duplicates, 0)
        original = {r.request_id: r.to_dict() for r in self.db.get_records()}
        copied = {r.request_id: r.to_dict() for r in target.get_records()}
        self.assertEqual(original, copied)
        canonical = copied["canon-1"]
        self.assertEqual(canonical["tool_calls"][0]["status"], "succeeded")
        self.assertEqual(canonical["tool_result_tokens"], 7)
        again = import_lens_db(self.db.path, target)
        self.assertEqual(again.imported, 0)
        self.assertEqual(again.duplicates, 5)
        with self.assertRaises(ValueError):
            import_lens_db(target.path, target)

    def test_import_rows_respects_pattern_policy_for_loops(self) -> None:
        rows = []
        for index in range(3):
            rows.append(
                {
                    "session_id": "s-import-loop",
                    "timestamp": f"2026-01-04T00:00:0{index}.000Z",
                    "request": {"model": "demo", "messages": [{"role": "user", "content": "go"}], "tools": [{"type": "function", "function": {"name": "search"}}]},
                    "response": {
                        "choices": [{"message": {"tool_calls": [{"id": f"c{index}", "type": "function", "function": {"name": "search", "arguments": "{\"query\":\"x\"}"}}]}}],
                        "usage": {"prompt_tokens": 20, "completion_tokens": 2},
                    },
                }
            )
        stats = import_rows(rows, self.db, policy=GuardrailsConfig(loop_repeat_threshold=3), price_table=PRICES)
        self.assertEqual(stats.imported, 3)
        records = self.db.get_records(session_id="s-import-loop")
        self.assertEqual([r.is_loop for r in records], [False, False, True])
        self.assertEqual([r.is_retry for r in records], [False, True, True])
        self.assertTrue(records[2].tool_calls[0].is_loop)


if __name__ == "__main__":
    unittest.main()

