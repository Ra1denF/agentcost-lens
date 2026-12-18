from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

from agentcost_lens.cli import main as cli_main
from agentcost_lens.collector import Collector
from agentcost_lens.config import LensConfig, load_config
from agentcost_lens.db import Database
from agentcost_lens.enrich import (
    EnrichmentService,
    EndpointNotAllowed,
    build_enrichment_snapshot,
    enrich_session,
    parse_model_output,
    run_manual_enrichment,
    should_sample,
    validate_endpoint,
)
from agentcost_lens.importers import import_jsonl
from agentcost_lens.models import LLMRequest, LLMResponse
from agentcost_lens.pricing import PriceTable
from agentcost_lens.reports import build_report
from agentcost_lens.tokens import HeuristicTokenizer

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
PRICES = PriceTable.from_toml(EXAMPLES / "prices.toml")
SESSION = "sess-refactor-0412"
MODEL_JSON = json.dumps(
    {
        "summary": "约 19% 的输入 Token 落在未调用工具 schema 上；估算费用中重试/循环占比较高，应优先复核工具注入与重复搜索。",
        "anomalies": ["未调用 schema 集中在少数工具上；缺少 usage 的请求使费用置信度下降。"],
        "suggestions": ["先在同一任务中按需注入或延迟加载未调用工具，再复采对比。", "检查重试与循环命中的请求，区分工具失败与重复查询。"],
    },
    ensure_ascii=False,
)


class _ModelStub(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _ModelHandler)
        self.captured: list[dict[str, Any]] = []
        self.mode = "ok"
        self.output_text = MODEL_JSON
        self.delay = 0.0

    def reset(self) -> None:
        self.captured.clear()
        self.mode = "ok"
        self.output_text = MODEL_JSON
        self.delay = 0.0


class _ModelHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        body = json.loads(raw.decode("utf-8"))
        server: _ModelStub = self.server  # type: ignore[assignment]
        server.captured.append(
            {"path": self.path, "headers": {str(k).lower(): str(v) for k, v in self.headers.items()}, "body": body}
        )
        if server.delay:
            time.sleep(server.delay)
        if server.mode == "error":
            self._send(500, {"error": {"message": "PRIVATE_MODEL_ERROR_BODY", "type": "server_error"}})
            return
        if self.path.endswith("/api/chat"):
            payload: dict[str, Any] = {
                "model": body.get("model", "local"),
                "message": {"role": "assistant", "content": server.output_text},
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 120,
                "eval_count": 36,
                "total_duration": 510_000_000,
                "load_duration": 10_000_000,
                "prompt_eval_duration": 200_000_000,
                "eval_duration": 300_000_000,
            }
            if server.mode == "no_usage":
                for key in ("prompt_eval_count", "eval_count", "total_duration", "load_duration", "prompt_eval_duration", "eval_duration"):
                    payload.pop(key, None)
            self._send(200, payload)
            return
        if self.path.endswith("/v1/chat/completions") or self.path.endswith("/chat/completions"):
            payload = {
                "choices": [{"message": {"role": "assistant", "content": server.output_text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 80, "completion_tokens": 20},
                "timings": {"prompt_ms": 50.0, "predicted_ms": 150.0},
                "model": body.get("model", "local"),
            }
            self._send(200, payload)
            return
        self._send(404, {"error": {"message": "not found"}})


class EnrichmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.stub = _ModelStub()
        self.stub_thread = threading.Thread(
            target=self.stub.serve_forever, kwargs={"poll_interval": 0.03}, daemon=True
        )
        self.stub_thread.start()
        self.endpoint = f"http://127.0.0.1:{self.stub.server_address[1]}"
        self.db = self._fresh_db("lens.sqlite3")
        self.config = self._config(self.db.path)

    def tearDown(self) -> None:
        self.stub.shutdown()
        self.stub.server_close()
        self.tmp.cleanup()

    def _fresh_db(self, name: str) -> Database:
        db = Database(self.root / name)
        import_jsonl(EXAMPLES / "session.jsonl", db, price_table=PRICES)
        return db

    def _config(self, db_path: Path, **enrichment: Any) -> LensConfig:
        cfg = load_config(db_path=db_path)
        cfg.enrichment.enabled = False
        cfg.enrichment.auto_on_session_end = False
        cfg.enrichment.provider = "ollama"
        cfg.enrichment.model = "local-summary:test"
        cfg.enrichment.endpoint = self.endpoint
        cfg.enrichment.sample_rate = 1.0
        cfg.enrichment.daily_limit = 5
        cfg.enrichment.timeout_seconds = 2.0
        cfg.enrichment.allow_remote_endpoint = False
        for key, value in enrichment.items():
            setattr(cfg.enrichment, key, value)
        cfg.guardrails.max_daily_enrichment_calls = 5
        cfg.guardrails.max_daily_enrichment_tokens = 50_000
        cfg.guardrails.max_total_overhead_gpu_seconds = 30.0
        cfg.guardrails.max_storage_mb = 100.0
        cfg.guardrails.max_total_overhead_latency_ms = 5000.0
        return cfg

    def test_manual_ollama_enrichment_aggregate_only_and_overhead_accounting(self) -> None:
        before_report = build_report(self.db, price_table=PRICES, tokenizer_name=HeuristicTokenizer.name)
        result = run_manual_enrichment(self.config, self.db, SESSION, PRICES)
        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["is_estimated"])
        self.assertEqual(result["provider"], "ollama")
        self.assertEqual(result["model"], "local-summary:test")
        self.assertEqual((result["input_tokens"], result["output_tokens"]), (120, 36))
        self.assertEqual(result["gpu_seconds"], 0.5)
        self.assertIn("19%", result["summary"])
        self.assertTrue(any(item.startswith("异常解释：") for item in result["suggestions"]))
        self.assertTrue(any(item.startswith("建议：") for item in result["suggestions"]))
        self.assertFalse(result["degraded"])

        self.assertEqual(len(self.stub.captured), 1)
        sent = self.stub.captured[0]
        self.assertEqual(sent["path"], "/api/chat")
        body = sent["body"]
        self.assertEqual(body["model"], "local-summary:test")
        self.assertFalse(body["stream"])
        self.assertEqual(body["format"], "json")
        self.assertEqual(body["options"]["temperature"], 0)
        self.assertEqual(body["messages"][0]["role"], "system")
        self.assertIn("不是统计器", body["messages"][0]["content"])
        user_text = body["messages"][1]["content"]
        self.assertIn("agentcost-lens.enrichment-snapshot.v1", user_text)
        snapshot = json.loads(user_text[user_text.index("{") :])
        self.assertEqual(snapshot["totals"]["requests"], 4)
        self.assertIn("unused_tool_schema_tokens", snapshot["totals"])
        self.assertTrue(any(item["tool"] == "search_docs" for item in snapshot["tools"]))
        serialized = json.dumps(body, ensure_ascii=False)
        for forbidden in (
            "WORKSPACE HANDBOOK",
            "The login endpoint sometimes refreshes",
            "call_edit_1",
            "src/auth/session.py",
            SESSION,
            "PRIVATE_",
            "request_fingerprint",
        ):
            self.assertNotIn(forbidden, serialized)
        self.assertNotIn("authorization", sent["headers"])

        stored = self.db.latest_enrichments(session_id=SESSION)
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["status"], "ok")
        self.assertEqual(stored[0]["provider"], "ollama")
        self.assertEqual(stored[0]["model"], "local-summary:test")
        self.assertEqual(stored[0]["endpoint_host"], "127.0.0.1")
        self.assertEqual((stored[0]["input_tokens"], stored[0]["output_tokens"]), (120, 36))
        self.assertEqual(stored[0]["gpu_seconds"], 0.5)
        self.assertEqual(stored[0]["manual"], 1)
        self.assertIn("19%", stored[0]["summary"])
        self.assertGreater(stored[0]["latency_ms"], 0)
        self.assertEqual(self.db.daily_enrichment_usage(stored[0]["timestamp"][:10]), (1, 156))
        self.assertEqual(self.db.enrichment_overhead_totals(), (156, 0.5))

        metrics = self.db.latest_metrics()
        assert metrics is not None
        self.assertEqual(metrics["plugin_overhead_tokens"], 156.0)
        self.assertEqual(metrics["plugin_overhead_gpu_seconds"], 0.5)
        self.assertEqual(metrics["plugin_overhead_latency_ms"], 0.0)
        self.assertTrue(metrics["details"].get("enrichment_snapshot"))

        after_report = build_report(self.db, price_table=PRICES, tokenizer_name=HeuristicTokenizer.name)
        self.assertEqual(before_report["totals"], after_report["totals"])
        self.assertEqual(before_report["findings"], after_report["findings"])
        self.assertEqual(after_report["self_monitor"]["plugin_overhead_tokens"], 156.0)
        self.assertEqual(after_report["self_monitor"]["plugin_overhead_gpu_seconds"], 0.5)
        self.assertEqual(after_report["self_monitor"]["mode"], "rules-plus-local-enrichment")
        raw_db = self.db.path.read_bytes()
        wal = Path(str(self.db.path) + "-wal")
        for blob in [raw_db] + ([wal.read_bytes()] if wal.exists() else []):
            self.assertNotIn(b"WORKSPACE HANDBOOK", blob)
            self.assertNotIn(b"PRIVATE_MODEL_ERROR_BODY", blob)

    def test_provider_error_is_saved_counts_as_attempt_and_does_not_raise(self) -> None:
        self.stub.mode = "error"
        result = run_manual_enrichment(self.config, self.db, SESSION, PRICES)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error_class"], "http_500")
        self.assertEqual(result["reason"], "http_500")
        self.assertEqual((result["input_tokens"], result["output_tokens"]), (0, 0))
        self.assertIsNone(result["summary"])
        self.assertFalse(result["degraded"])
        stored = self.db.latest_enrichments(session_id=SESSION)
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["status"], "error")
        self.assertEqual(stored[0]["error_class"], "http_500")
        self.assertEqual(stored[0]["summary"], None)
        self.assertGreater(stored[0]["latency_ms"], 0)
        metrics = self.db.latest_metrics()
        assert metrics is not None
        self.assertEqual(metrics["plugin_overhead_tokens"], 0.0)
        self.assertEqual(metrics["plugin_overhead_gpu_seconds"], 0.0)
        # Failed attempts count against the daily call budget, preventing retry loops.
        day = stored[0]["timestamp"][:10]
        self.assertEqual(self.db.daily_enrichment_usage(day), (1, 0))
        raw = self.db.path.read_bytes()
        wal = Path(str(self.db.path) + "-wal")
        for blob in [raw] + ([wal.read_bytes()] if wal.exists() else []):
            self.assertNotIn(b"PRIVATE_MODEL_ERROR_BODY", blob)

    def test_timeout_and_malformed_output_are_saved_errors(self) -> None:
        self.stub.delay = 0.3
        cfg = self._config(self.db.path, timeout_seconds=0.05)
        result = run_manual_enrichment(cfg, self.db, SESSION, PRICES)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error_class"], "timeout")
        self.assertEqual(result["input_tokens"], 0)
        stored = self.db.latest_enrichments(session_id=SESSION)[0]
        self.assertEqual(stored["status"], "error")
        self.assertEqual(stored["error_class"], "timeout")

        self.stub.delay = 0.0
        self.stub.output_text = "THIS IS NOT JSON PRIVATE_MODEL_OUTPUT"
        db2 = self._fresh_db("invalid.sqlite3")
        cfg2 = self._config(db2.path)
        result2 = run_manual_enrichment(cfg2, db2, SESSION, PRICES)
        self.assertEqual(result2["status"], "error")
        self.assertEqual(result2["error_class"], "invalid_model_output")
        # The model actually ran, so its measured tokens are still overhead.
        self.assertEqual((result2["input_tokens"], result2["output_tokens"]), (120, 36))
        stored2 = db2.latest_enrichments(session_id=SESSION)[0]
        self.assertEqual(stored2["status"], "error")
        self.assertEqual(stored2["error_class"], "invalid_model_output")
        self.assertEqual((stored2["input_tokens"], stored2["output_tokens"]), (120, 36))
        day = stored2["timestamp"][:10]
        self.assertEqual(db2.daily_enrichment_usage(day), (1, 156))
        metrics = db2.latest_metrics()
        assert metrics is not None
        self.assertEqual(metrics["plugin_overhead_tokens"], 156.0)
        raw = db2.path.read_bytes()
        wal = Path(str(db2.path) + "-wal")
        for blob in [raw] + ([wal.read_bytes()] if wal.exists() else []):
            self.assertNotIn(b"PRIVATE_MODEL_OUTPUT", blob)

    def test_llamacpp_provider_uses_openai_compatible_endpoint(self) -> None:
        cfg = self._config(self.db.path, provider="llamacpp", model="llama-local.gguf")
        result = run_manual_enrichment(cfg, self.db, SESSION, PRICES)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["provider"], "llamacpp")
        self.assertEqual((result["input_tokens"], result["output_tokens"]), (80, 20))
        self.assertEqual(result["gpu_seconds"], 0.2)
        self.assertEqual(result["model"], "llama-local.gguf")
        self.assertEqual(self.stub.captured[0]["path"], "/v1/chat/completions")
        body = self.stub.captured[0]["body"]
        self.assertEqual(body["model"], "llama-local.gguf")
        self.assertEqual(body["max_tokens"], 360)
        self.assertEqual(body["temperature"], 0)
        stored = self.db.latest_enrichments(session_id=SESSION)[0]
        self.assertEqual(stored["provider"], "llamacpp")
        self.assertEqual(stored["gpu_seconds"], 0.2)

    def test_missing_provider_usage_is_estimated_and_labelled(self) -> None:
        self.stub.mode = "no_usage"
        result = run_manual_enrichment(self.config, self.db, SESSION, PRICES)
        self.assertEqual(result["status"], "ok_estimated")
        self.assertTrue(result["is_estimated"])
        self.assertGreater(result["input_tokens"], 100)
        self.assertGreater(result["output_tokens"], 20)
        self.assertEqual(result["gpu_seconds"], 0.0)
        stored = self.db.latest_enrichments(session_id=SESSION)[0]
        self.assertEqual(stored["status"], "ok_estimated")
        self.assertEqual(stored["input_tokens"], result["input_tokens"])
        self.assertEqual(stored["output_tokens"], result["output_tokens"])
        metrics = self.db.latest_metrics()
        assert metrics is not None
        self.assertEqual(
            metrics["plugin_overhead_tokens"], result["input_tokens"] + result["output_tokens"]
        )
        day = stored["timestamp"][:10]
        self.assertEqual(
            self.db.daily_enrichment_usage(day),
            (1, result["input_tokens"] + result["output_tokens"]),
        )

    def test_daily_call_cap_auto_degrades_and_rule_mode_continues(self) -> None:
        cfg = self._config(self.db.path, daily_limit=1)
        first = run_manual_enrichment(cfg, self.db, SESSION, PRICES)
        self.assertEqual(first["status"], "ok")
        self.assertTrue(first["degraded"])
        state = self.db.get_degrade_state()
        self.assertTrue(state["degraded"])
        self.assertEqual(state["metric"], "daily_enrichment_calls")
        self.assertIn("daily local enrichment calls", state["reason"])
        self.assertEqual(len(self.stub.captured), 1)

        second = run_manual_enrichment(cfg, self.db, SESSION, PRICES)
        self.assertEqual(second["status"], "skipped")
        self.assertEqual(second["reason"], "degraded_rule_only")
        self.assertEqual(len(self.stub.captured), 1)
        self.assertEqual(len(self.db.latest_enrichments()), 1)

        self.db.clear_degrade_state()
        third = run_manual_enrichment(cfg, self.db, SESSION, PRICES)
        self.assertEqual(third["status"], "skipped")
        self.assertEqual(third["reason"], "daily_enrichment_calls_limit")
        self.assertEqual(len(self.stub.captured), 1)
        self.assertTrue(self.db.get_degrade_state()["degraded"])
        self.assertEqual(len(self.db.latest_enrichments()), 1)
        report = build_report(self.db, session_id=SESSION, price_table=PRICES, tokenizer_name=HeuristicTokenizer.name)
        self.assertEqual(report["totals"]["requests"], 4)
        self.assertTrue(report["self_monitor"]["degraded"])
        self.assertEqual(report["self_monitor"]["plugin_overhead_tokens"], 156.0)
        self.assertTrue(any(f["id"] == "degraded_rule_mode" for f in report["findings"]))
        # Rule-based collection/import/report continues after degradation.
        self.assertEqual(report["totals"]["retry_requests"], 1)

    def test_daily_token_budget_and_gpu_budget_auto_degrade(self) -> None:
        db2 = self._fresh_db("tokens.sqlite3")
        cfg2 = self._config(db2.path)
        cfg2.guardrails.max_daily_enrichment_tokens = 100
        result = run_manual_enrichment(cfg2, db2, SESSION, PRICES)
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["degraded"])
        state = db2.get_degrade_state()
        self.assertEqual(state["metric"], "daily_enrichment_tokens")
        self.assertIn("156/100", state["reason"])
        self.assertEqual(len(self.stub.captured), 1)
        skipped = run_manual_enrichment(cfg2, db2, SESSION, PRICES)
        self.assertEqual(skipped["status"], "skipped")
        self.assertEqual(skipped["reason"], "degraded_rule_only")
        self.assertEqual(len(self.stub.captured), 1)

        db3 = self._fresh_db("gpu.sqlite3")
        cfg3 = self._config(db3.path)
        cfg3.guardrails.max_total_overhead_gpu_seconds = 0.4
        result3 = run_manual_enrichment(cfg3, db3, SESSION, PRICES)
        self.assertEqual(result3["status"], "ok")
        self.assertTrue(result3["degraded"])
        state3 = db3.get_degrade_state()
        self.assertEqual(state3["metric"], "plugin_overhead_gpu_seconds")
        self.assertIn("0.500", state3["reason"])
        self.assertEqual(db3.latest_metrics()["plugin_overhead_gpu_seconds"], 0.5)
        skipped3 = run_manual_enrichment(cfg3, db3, SESSION, PRICES)
        self.assertEqual(skipped3["reason"], "degraded_rule_only")

    def test_zero_call_limit_blocks_before_network(self) -> None:
        cfg = self._config(self.db.path, daily_limit=0)
        result = run_manual_enrichment(cfg, self.db, SESSION, PRICES)
        self.assertEqual(result["status"], "skipped")
        self.assertIn(result["reason"], {"daily_enrichment_calls_limit", "degraded_rule_only"})
        self.assertEqual(self.stub.captured, [])
        self.assertTrue(self.db.get_degrade_state()["degraded"])

    def test_missing_model_and_remote_endpoint_are_refused_without_network(self) -> None:
        cfg = self._config(self.db.path, model="")
        no_model = run_manual_enrichment(cfg, self.db, SESSION, PRICES)
        self.assertEqual(no_model, {"status": "skipped", "reason": "no_model_configured"})
        cfg = self._config(self.db.path, endpoint="http://192.0.2.10:11434")
        remote = run_manual_enrichment(cfg, self.db, SESSION, PRICES)
        self.assertEqual(remote, {"status": "skipped", "reason": "remote_endpoint_not_allowed"})
        self.assertEqual(self.stub.captured, [])
        self.assertEqual(self.db.latest_enrichments(), [])

        with self.assertRaises(EndpointNotAllowed):
            validate_endpoint("http://192.0.2.10:11434", allow_remote=False)
        host, loopback = validate_endpoint("http://192.0.2.10:11434", allow_remote=True)
        self.assertEqual(host, "192.0.2.10")
        self.assertFalse(loopback)
        self.assertEqual(validate_endpoint("http://localhost:11434"), ("localhost", True))
        self.assertEqual(validate_endpoint("http://[::1]:11434"), ("::1", True))
        for bad in (
            "ftp://localhost:11434",
            "http://user:pass@localhost:11434",
            "http://localhost:11434/v1?x=1",
            "not-a-url",
        ):
            with self.assertRaises(EndpointNotAllowed, msg=bad):
                validate_endpoint(bad)

    def test_snapshot_contains_only_aggregate_metadata(self) -> None:
        report = build_report(self.db, price_table=PRICES)
        snapshot = build_enrichment_snapshot(report)
        serialized = json.dumps(snapshot, ensure_ascii=False)
        self.assertIn("unused_tool_schema_tokens", serialized)
        self.assertIn("rule_findings", serialized)
        self.assertEqual(snapshot["totals"]["requests"], 11)
        self.assertEqual(
            set(snapshot),
            {"schema", "currency", "totals", "tools", "rule_findings", "tokenizer", "privacy"},
        )
        for forbidden in ("WORKSPACE", "sess-", "call-", "PRIVATE", "request_id", "https://example.com"):
            self.assertNotIn(forbidden, serialized)
        self.assertIn("aggregate metadata only", snapshot["privacy"])
        # Helper for full report: no raw text through build_enrichment_snapshot.
        only_session = build_report(self.db, session_id=SESSION, price_table=PRICES)
        snapshot2 = build_enrichment_snapshot(only_session)
        self.assertEqual(snapshot2["totals"]["requests"], 4)
        self.assertNotIn("edit_file", json.dumps(snapshot2["rule_findings"], ensure_ascii=False))

    def test_parse_model_output_is_bounded_and_strict(self) -> None:
        summary, anomalies, suggestions = parse_model_output("```json\n" + MODEL_JSON + "\n```", max_output_chars=80)
        self.assertLessEqual(len(summary), 80)
        self.assertEqual(len(anomalies), 1)
        self.assertEqual(len(suggestions), 2)
        big = json.dumps(
            {
                "summary": "  x " * 1000 + "\x00",
                "anomalies": ["a" * 1000, "b" * 1000, "c" * 1000, "d" * 1000, 123],
                "suggestions": ["s1", "", "s2", "s3", "s4"],
            }
        )
        summary2, anomalies2, suggestions2 = parse_model_output(big, max_output_chars=250)
        self.assertLessEqual(len(summary2), 250)
        self.assertEqual(len(anomalies2), 3)
        self.assertEqual(len(suggestions2), 3)
        self.assertTrue(all(len(item) <= 250 for item in anomalies2 + suggestions2))
        self.assertNotIn("\x00", summary2)
        for bad in ("", "not json", "[]", '{"anomalies": []}', '{"summary": "  "}'):
            with self.assertRaises(ValueError, msg=bad):
                parse_model_output(bad)

    def test_deterministic_sampling(self) -> None:
        key = b"k" * 32
        self.assertFalse(should_sample("s1", 0.0, key))
        self.assertTrue(should_sample("s1", 1.0, key))
        first = [should_sample(f"session-{i}", 0.25, key) for i in range(200)]
        second = [should_sample(f"session-{i}", 0.25, key) for i in range(200)]
        self.assertEqual(first, second)
        self.assertGreater(sum(first), 20)
        self.assertLess(sum(first), 90)

    def test_auto_service_is_nonblocking_sampled_and_guarded(self) -> None:
        self.stub.delay = 0.35
        db = self._fresh_db("auto.sqlite3")
        cfg = self._config(db.path, enabled=True, auto_on_session_end=True, sample_rate=1.0)
        service = EnrichmentService(cfg, db, PRICES)
        collector = Collector(cfg, db=db, price_table=PRICES, enricher=service)
        try:
            rid = collector.on_llm_request(
                LLMRequest(
                    session_id="sess-auto",
                    task_id="auto-task",
                    model="gpt-4o",
                    provider="openai",
                    messages=[{"role": "user", "content": "PRIVATE_AUTO_PROMPT"}],
                    tools=[{"type": "function", "function": {"name": "search", "parameters": {"type": "object"}}}],
                )
            )
            assert rid is not None
            collector.on_llm_response(
                LLMResponse(
                    request_id=rid,
                    usage={"prompt_tokens": 200, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 150}},
                )
            )
            started = time.perf_counter()
            accepted = collector.on_session_end("sess-auto")
            hook_elapsed = time.perf_counter() - started
            self.assertTrue(accepted)
            self.assertLess(hook_elapsed, 0.15, "session_end hook must not wait for the local model")
            stats = service.stats()
            self.assertEqual(stats["submitted"], 1)
            self.assertGreaterEqual(stats["pending"], 1)
            self.assertEqual(len(self.stub.captured), 0, "the local model should still be running in background")
            self.assertTrue(service.flush(5))
            self.assertTrue(collector.flush(5))
            stats = service.stats()
            self.assertEqual(stats["completed"], 1)
            self.assertEqual(stats["errors"], 0)
            self.assertEqual(len(self.stub.captured), 1)
            stored = db.latest_enrichments(session_id="sess-auto")
            self.assertEqual(len(stored), 1)
            self.assertEqual(stored[0]["status"], "ok")
            self.assertEqual(stored[0]["manual"], 0)
            self.assertGreater(db.latest_metrics()["plugin_overhead_latency_ms"], 0)
            self.assertEqual(db.latest_metrics()["plugin_overhead_tokens"], 156.0)
            self.assertEqual(db.latest_metrics()["plugin_overhead_gpu_seconds"], 0.5)
            self.assertEqual(db.count_requests(), 12)
            self.assertNotIn(b"PRIVATE_AUTO_PROMPT", db.path.read_bytes())
        finally:
            collector.close(5)
            service.close(5)

        # Disabled service never contacts an endpoint or samples.
        stub_before = len(self.stub.captured)
        db2 = self._fresh_db("disabled.sqlite3")
        cfg2 = self._config(db2.path, enabled=False, auto_on_session_end=True, sample_rate=1.0)
        service2 = EnrichmentService(cfg2, db2, PRICES)
        try:
            self.assertFalse(service2.notify_session_end("sess-refactor-0412"))
            self.assertEqual(service2.stats()["submitted"], 0)
            self.assertEqual(len(self.stub.captured), stub_before)
            self.assertEqual(db2.latest_enrichments(), [])
        finally:
            service2.close(2)

        db3 = self._fresh_db("sampled.sqlite3")
        cfg3 = self._config(db3.path, enabled=True, auto_on_session_end=True, sample_rate=0.0)
        service3 = EnrichmentService(cfg3, db3, PRICES)
        try:
            # Sampling decision is made on the worker so the host hook never
            # touches SQLite. The job is queued, then deterministically dropped.
            self.assertTrue(service3.notify_session_end("sess-refactor-0412"))
            self.assertTrue(service3.flush(2))
            self.assertEqual(service3.stats()["sampled_out"], 1)
            self.assertEqual(service3.stats()["completed"], 0)
            self.assertEqual(len(self.stub.captured), stub_before)
            self.assertEqual(db3.latest_enrichments(), [])
        finally:
            service3.close(2)

    def test_cli_enrich_command_end_to_end(self) -> None:
        with mock.patch.dict(os.environ, {"AGENTCOST_LENS_HOME": str(self.root / "home")}, clear=False):
            for key in ("AGENTCOST_LENS_CONFIG", "AGENTCOST_LENS_DB", "AGENTCOST_LENS_PRICES"):
                os.environ.pop(key, None)
            out = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli_main(
                    [
                        "enrich",
                        "--session",
                        SESSION,
                        "--db",
                        str(self.db.path),
                        "--prices",
                        str(EXAMPLES / "prices.toml"),
                        "--provider",
                        "ollama",
                        "--model",
                        "local-summary:test",
                        "--endpoint",
                        self.endpoint,
                    ]
                )
            self.assertEqual(code, 0, err.getvalue())
            self.assertIn("本地小模型摘要完成", out.getvalue())
            self.assertIn("19%", out.getvalue())
            self.assertIn("不参与任何 Token 或费用统计", out.getvalue())
            self.assertEqual(len(self.db.latest_enrichments(session_id=SESSION)), 1)
            self.assertEqual(len(self.stub.captured), 1)

            # A second call with no model configured is a safe no-op with guidance.
            out2 = io.StringIO()
            with contextlib.redirect_stdout(out2):
                code2 = cli_main(
                    [
                        "enrich",
                        "--session",
                        SESSION,
                        "--db",
                        str(self.db.path),
                        "--prices",
                        str(EXAMPLES / "prices.toml"),
                    ]
                )
            self.assertEqual(code2, 0)
            self.assertIn("未运行本地小模型", out2.getvalue())
            self.assertEqual(len(self.stub.captured), 1)


if __name__ == "__main__":
    unittest.main()
