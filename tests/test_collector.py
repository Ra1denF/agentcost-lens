from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from agentcost_lens.collector import Collector
from agentcost_lens.config import load_config
from agentcost_lens.db import Database
from agentcost_lens.models import LLMRequest, LLMResponse
from agentcost_lens.pricing import PriceTable


TOOLS = [
    {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}},
    {"type": "function", "function": {"name": "search", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}}}},
    {"type": "function", "function": {"name": "delete_file", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}},
]
PRICES = PriceTable.from_mapping(
    {"models": {"demo": {"input": 2, "output": 8, "cache_read": 0.5, "cache_write": 2.5}}}
)


class CollectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = load_config(db_path=self.root / "lens.sqlite3")
        self.db = Database(self.config.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _collector(self, **changes: object) -> Collector:
        self.db = Database(self.config.db_path)
        if changes:
            for key, value in changes.items():
                setattr(self.config.guardrails, key, value)
        return Collector(self.config, db=self.db, price_table=PRICES)

    def test_hooks_capture_complete_call_and_attribute_tool_results(self) -> None:
        collector = self._collector()
        request = LLMRequest(
            session_id="sess-complete",
            task_id="fix-bug",
            model="demo",
            provider="openai",
            timestamp="2026-01-01T00:00:00.000Z",
            messages=[{"role": "system", "content": "be concise"}, {"role": "user", "content": "hello"}],
            tools=TOOLS,
            metadata={"feature": "tests", "prompt": "must not persist"},
        )
        rid = collector.on_llm_request(request)
        assert rid is not None
        self.assertEqual(collector.pending_count, 1)
        accepted = collector.on_llm_response(
            LLMResponse(
                request_id=rid,
                usage={
                    "prompt_tokens": 410,
                    "completion_tokens": 35,
                    "prompt_tokens_details": {"cached_tokens": 290},
                    "completion_tokens_details": {"reasoning_tokens": 10},
                },
                output_text="done",
                tool_calls=[{"id": "call-1", "type": "function", "function": {"name": "read_file", "arguments": "{\"path\":\"secret-file\"}"}}],
                finish_reason="tool_calls",
            )
        )
        self.assertTrue(accepted)
        self.assertTrue(collector.on_tool_call(rid, "call-1", "read_file", arguments={"path": "secret-file"}))
        self.assertTrue(collector.on_tool_result(rid, "call-1", success=True, latency_ms=42.5, result={"content": "SECRET_TOOL_RESULT"}))
        self.assertTrue(collector.on_session_end("sess-complete"))
        self.assertTrue(collector.flush(5))
        self.assertTrue(collector.close(5))

        records = self.db.get_records(session_id="sess-complete")
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record.input_tokens, 120)
        self.assertEqual(record.cache_read_tokens, 290)
        self.assertEqual(record.output_tokens, 35)
        self.assertEqual(record.reasoning_tokens, 10)
        self.assertEqual(record.total_input_tokens, 410)
        # 120 uncached * $2/M + 290 cached * $0.50/M + 35 output * $8/M
        self.assertEqual(record.estimated_cost, 0.000665)
        self.assertEqual(record.task_id, "fix-bug")
        self.assertEqual(record.tools and record.tool_schema_tokens, sum(t.schema_tokens for t in record.tools))
        self.assertGreater(record.unused_tool_schema_tokens, 0)
        self.assertEqual(record.unused_tool_schema_tokens, sum(t.schema_tokens for t in record.tools if t.name != "read_file"))
        self.assertEqual(record.called_tool_schema_tokens, sum(t.schema_tokens for t in record.tools if t.name == "read_file"))
        self.assertEqual(len(record.tool_calls), 1)
        call = record.tool_calls[0]
        self.assertEqual(call.name, "read_file")
        self.assertEqual(call.status, "succeeded")
        self.assertEqual(call.latency_ms, 42.5)
        self.assertGreater(call.result_tokens, 0)
        self.assertEqual(record.tool_result_tokens, call.result_tokens)
        self.assertFalse(record.is_estimated)
        self.assertEqual(record.usage_source, "openai:prompt_tokens")
        self.assertEqual(record.metadata, {"feature": "tests"})
        self.assertGreaterEqual(record.latency_ms or 0.0, 0.0)

        sessions = {s["session_id"]: s for s in self.db.get_sessions()}
        self.assertEqual(sessions["sess-complete"]["status"], "completed")
        self.assertIsNotNone(sessions["sess-complete"]["ended_at"])
        self.assertEqual(sessions["sess-complete"]["request_count"], 1)

        metrics = self.db.latest_metrics()
        assert metrics is not None
        self.assertEqual(metrics["plugin_overhead_tokens"], 0.0)
        self.assertGreater(metrics["plugin_overhead_latency_ms"], 0)
        self.assertEqual(metrics["plugin_overhead_gpu_seconds"], 0.0)
        self.assertGreater(metrics["plugin_storage_mb"], 0)
        self.assertEqual(metrics["dropped_events"], 0)
        self.assertEqual(metrics["recorded_requests"], 1)
        self.assertFalse(metrics["details"]["degraded"])
        self.assertEqual(metrics["details"]["latency_scope"].split()[0], "cumulative")

        raw_db = self.db.path.read_bytes()
        wal = Path(str(self.db.path) + "-wal")
        blobs = [raw_db] + ([wal.read_bytes()] if wal.exists() else [])
        for secret in (b"SECRET_TOOL_RESULT", b"secret-file", b"must not persist", b"be concise"):
            for blob in blobs:
                self.assertNotIn(secret, blob)

    def test_missing_usage_falls_back_to_local_tokenizer_estimate(self) -> None:
        collector = self._collector()
        rid = collector.on_llm_request(
            LLMRequest(session_id="s-est", model="demo", messages=[{"role": "user", "content": "hello world"}], tools=TOOLS)
        )
        assert rid is not None
        collector.on_llm_response(
            LLMResponse(
                request_id=rid,
                output_text="some generated answer " * 3,
                tool_calls=[{"id": "c-est", "type": "function", "function": {"name": "search", "arguments": "{\"query\":\"abc\"}"}}],
            )
        )
        collector.flush(5)
        collector.close(5)
        record = self.db.get_records()[0]
        self.assertTrue(record.is_estimated)
        self.assertEqual(record.usage_source, "tokenizer:heuristic-v2")
        self.assertEqual(record.input_tokens, record.context_breakdown.total())
        self.assertEqual(record.cache_read_tokens, 0)
        self.assertGreater(record.output_tokens, 10)
        self.assertIsNotNone(record.estimated_cost)
        self.assertTrue(record.price_source and record.price_source.startswith("table:demo"))
        self.assertEqual(record.input_tokens, record.tool_schema_tokens + record.context_breakdown.history + record.context_breakdown.system)

    def test_retry_and_loop_detection_are_deterministic(self) -> None:
        collector = self._collector()
        base = {
            "session_id": "s-loop",
            "model": "demo",
            "messages": [{"role": "user", "content": "same prompt"}],
            "tools": TOOLS,
        }
        for index in range(4):
            request = LLMRequest(**base, timestamp=f"2026-01-01T00:00:0{index}.000Z")
            rid = collector.on_llm_request(request)
            assert rid is not None
            collector.on_llm_response(
                LLMResponse(
                    request_id=rid,
                    usage={"prompt_tokens": 100, "completion_tokens": 10},
                    tool_calls=[{"id": f"same-{index}", "type": "function", "function": {"name": "read_file", "arguments": "{\"path\":\"same.txt\"}"}}],
                )
            )
        # Same tool, different arguments must not join the loop; after the
        # retry window a repeated request is no longer considered a retry.
        later = LLMRequest(**base, timestamp="2026-01-01T01:00:00.000Z")
        rid = collector.on_llm_request(later)
        assert rid is not None
        collector.on_llm_response(
            LLMResponse(
                request_id=rid,
                usage={"prompt_tokens": 100, "completion_tokens": 10},
                tool_calls=[{"id": "different", "type": "function", "function": {"name": "read_file", "arguments": "{\"path\":\"other.txt\"}"}}],
            )
        )
        collector.flush(5)
        collector.close(5)
        records = self.db.get_records(session_id="s-loop")
        by_ts = sorted(records, key=lambda r: (r.timestamp, r.attempt))
        self.assertEqual([r.timestamp for r in by_ts], sorted(r.timestamp for r in by_ts))
        first_four = [r for r in records if r.timestamp.startswith("2026-01-01T00:00:0")]
        first_four.sort(key=lambda r: r.attempt)
        self.assertEqual([r.attempt for r in first_four], [1, 2, 3, 4])
        self.assertFalse(first_four[0].is_retry)
        self.assertTrue(first_four[1].is_retry)
        self.assertEqual(first_four[1].retry_of, first_four[0].request_id)
        self.assertEqual(first_four[1].retry_reason, "repeated_request_in_window")
        self.assertEqual([r.is_loop for r in first_four], [False, False, True, True])
        self.assertFalse(first_four[1].tool_calls[0].is_loop)
        self.assertTrue(first_four[2].tool_calls[0].is_loop)
        self.assertTrue(first_four[3].loop_signature)
        later_record = next(r for r in records if r.timestamp.startswith("2026-01-01T01:00"))
        self.assertFalse(later_record.is_retry)
        self.assertFalse(later_record.is_loop)
        self.assertEqual(later_record.attempt, 1)

    def test_early_tool_call_and_result_update_request_when_response_arrives_later(self) -> None:
        collector = self._collector()
        rid = collector.on_llm_request(
            LLMRequest(session_id="s-early", model="demo", messages=[{"role": "user", "content": "read"}], tools=TOOLS, timestamp="2026-01-01T00:00:00.000Z")
        )
        assert rid is not None
        collector.on_tool_call(rid, "early-call", "search", arguments={"query": "x"})
        collector.on_tool_result(rid, "early-call", status="succeeded", latency_ms=7, result_tokens=11)
        collector.on_llm_response(
            LLMResponse(request_id=rid, usage={"prompt_tokens": 100, "completion_tokens": 5})
        )
        collector.flush(5)
        collector.close(5)
        record = self.db.get_records()[0]
        self.assertEqual([call.name for call in record.tool_calls], ["search"])
        self.assertEqual(record.tool_calls[0].status, "succeeded")
        self.assertEqual(record.tool_calls[0].latency_ms, 7.0)
        self.assertEqual(record.tool_calls[0].result_tokens, 11)
        self.assertEqual(record.unused_tool_schema_tokens, sum(t.schema_tokens for t in record.tools if t.name != "search"))
        self.assertEqual(record.tool_result_tokens, 11)
        self.assertEqual(record.called_tool_schema_tokens, sum(t.schema_tokens for t in record.tools if t.name == "search"))

    def test_unknown_tool_call_after_response_marks_schema_called(self) -> None:
        collector = self._collector()
        rid = collector.on_llm_request(
            LLMRequest(session_id="s-late", model="demo", messages=[{"role": "user", "content": "hi"}], tools=TOOLS)
        )
        assert rid is not None
        collector.on_llm_response(LLMResponse(request_id=rid, usage={"prompt_tokens": 100, "completion_tokens": 5}))
        collector.flush(5)
        before = self.db.get_records()[0]
        self.assertEqual(before.unused_tool_schema_tokens, before.tool_schema_tokens)
        collector.on_tool_call(rid, "late-id", "search", arguments={"query": "x"})
        collector.on_tool_result(rid, "late-id", success=True, latency_ms=12.0, result_tokens=9)
        collector.flush(5)
        collector.close(5)
        after = self.db.get_records()[0]
        self.assertEqual([call.name for call in after.tool_calls], ["search"])
        self.assertEqual(after.tool_calls[0].status, "succeeded")
        self.assertEqual(after.tool_calls[0].latency_ms, 12.0)
        self.assertEqual(after.tool_result_tokens, 9)
        self.assertLess(after.unused_tool_schema_tokens, before.unused_tool_schema_tokens)

    def test_unanswered_pending_request_is_recorded_as_incomplete_without_fabricated_cost(self) -> None:
        collector = self._collector()
        collector.on_llm_request(LLMRequest(session_id="s-incomplete", model="demo", messages=[{"role": "user", "content": "hi"}]))
        collector.on_session_end("s-incomplete", status="aborted")
        collector.flush(5)
        collector.close(5)
        records = self.db.get_records(session_id="s-incomplete")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].status, "incomplete")
        self.assertEqual(records[0].error_class, "session_ended_without_response")
        self.assertEqual(records[0].input_tokens, 0)
        self.assertEqual(records[0].output_tokens, 0)
        self.assertTrue(records[0].usage_source.startswith("unavailable:"))
        self.assertEqual(collector.pending_count, 0)
        sessions = {s["session_id"]: s for s in self.db.get_sessions()}
        self.assertEqual(sessions["s-incomplete"]["status"], "aborted")

    def test_small_priority_queue_drops_events_without_blocking(self) -> None:
        self.db = Database(self.config.db_path)
        self.config.guardrails.max_queue_size = 1
        entered = threading.Event()
        release = threading.Event()

        class SlowDatabase(Database):
            def apply_record(self, record, *, policy=None):  # type: ignore[no-untyped-def, override]
                entered.set()
                release.wait(timeout=5)
                return super().apply_record(record, policy=policy)

        slow_db = SlowDatabase(self.config.db_path)
        collector = Collector(self.config, db=slow_db, price_table=PRICES)
        durations: list[float] = []
        for index in range(3):
            rid = collector.on_llm_request(LLMRequest(session_id="s-full", model="demo", messages=[{"role": "user", "content": str(index)}]))
            assert rid is not None
            started = time.perf_counter()
            collector.on_llm_response(LLMResponse(request_id=rid, usage={"prompt_tokens": 20, "completion_tokens": 2}))
            durations.append(time.perf_counter() - started)
            if index == 0:
                self.assertTrue(entered.wait(2), "worker did not start the slow write")
        self.assertTrue(release.is_set() is False)
        self.assertEqual(collector.stats()["dropped"], 1)
        self.assertLess(max(durations), 0.15, "hooks must not wait for the slow SQLite write")
        release.set()
        self.assertTrue(collector.flush(5))
        self.assertTrue(collector.close(5))
        stats = collector.stats()
        self.assertEqual(stats["recorded"], 2)
        self.assertEqual(stats["dropped"], 1)
        self.assertEqual(self.db.count_requests(), 2)
        metrics = self.db.latest_metrics()
        assert metrics is not None
        self.assertEqual(metrics["dropped_events"], 1)

    def test_storage_threshold_degrades_to_rule_mode_with_reason(self) -> None:
        collector = self._collector(max_storage_mb=0.0001)
        rid = collector.on_llm_request(LLMRequest(session_id="s-degrade", model="demo", messages=[{"role": "user", "content": "hi"}]))
        assert rid is not None
        collector.on_llm_response(LLMResponse(request_id=rid, usage={"prompt_tokens": 10, "completion_tokens": 2}))
        collector.flush(5)
        state = self.db.get_degrade_state()
        self.assertTrue(state["degraded"])
        self.assertEqual(state["metric"], "plugin_storage_mb")
        self.assertIn("storage", state["reason"])
        metrics = self.db.latest_metrics()
        assert metrics is not None
        self.assertTrue(metrics["details"]["degraded"])
        # Rule-based collection keeps working after degradation.
        rid = collector.on_llm_request(LLMRequest(session_id="s-degrade", model="demo", messages=[{"role": "user", "content": "next"}]))
        assert rid is not None
        collector.on_llm_response(LLMResponse(request_id=rid, usage={"prompt_tokens": 11, "completion_tokens": 2}))
        collector.flush(5)
        collector.close(5)
        self.assertEqual(self.db.count_requests(), 2)

    def test_latency_threshold_degrades_and_can_be_reset(self) -> None:
        collector = self._collector(max_total_overhead_latency_ms=0.0)
        rid = collector.on_llm_request(LLMRequest(session_id="s-latency", model="demo", messages=[{"role": "user", "content": "hi"}]))
        assert rid is not None
        collector.on_llm_response(LLMResponse(request_id=rid, usage={"prompt_tokens": 10, "completion_tokens": 2}))
        collector.flush(5)
        state = self.db.get_degrade_state()
        self.assertTrue(state["degraded"])
        self.assertEqual(state["metric"], "plugin_overhead_latency_ms")
        # Rule collection remains available after degradation.
        rid = collector.on_llm_request(LLMRequest(session_id="s-latency", model="demo", messages=[{"role": "user", "content": "still collected"}]))
        assert rid is not None
        collector.on_llm_response(LLMResponse(request_id=rid, usage={"prompt_tokens": 15, "completion_tokens": 3}))
        collector.flush(5)
        collector.close(5)
        self.assertEqual(self.db.count_requests(), 2)
        self.db.clear_degrade_state()
        self.assertFalse(self.db.get_degrade_state()["degraded"])

    def test_malformed_hook_payload_is_counted_not_raised(self) -> None:
        collector = self._collector()
        bad_id = collector.on_llm_request(12345)  # type: ignore[arg-type]
        self.assertIsNone(bad_id)
        self.assertFalse(collector.on_llm_response(LLMResponse(request_id="not-pending"), request_id="not-pending"))
        collector.flush(2)
        stats = collector.stats()
        self.assertGreaterEqual(stats["errors"], 1)
        self.assertGreaterEqual(stats["dropped"], 1)
        collector.close(5)
        self.assertEqual(self.db.count_requests(), 0)


if __name__ == "__main__":
    unittest.main()
