from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agentcost_lens.cli import build_parser, main
from agentcost_lens.collector import Collector
from agentcost_lens.config import load_config
from agentcost_lens.db import Database
from agentcost_lens.enrich import EnrichmentService, run_manual_enrichment
from agentcost_lens.floating import FloatingModel, floating_view
from agentcost_lens.importers import import_jsonl, import_rows
from agentcost_lens.models import LLMRequest, LLMResponse
from agentcost_lens.pricing import PriceTable
from agentcost_lens.proxy import ProxyServer
from agentcost_lens.reports import build_report
from tests.test_proxy import _StubUpstream, _http_request

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
PRICES_PATH = EXAMPLES / "prices.toml"
PRICES = PriceTable.from_toml(PRICES_PATH)
TOOLS = [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}]


class CaptureSwitchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "lens.sqlite3"
        self.env_patch = mock.patch.dict(
            os.environ,
            {"AGENTCOST_LENS_HOME": str(self.root / "home")},
            clear=False,
        )
        self.env_patch.start()
        for key in ("AGENTCOST_LENS_CONFIG", "AGENTCOST_LENS_DB", "AGENTCOST_LENS_PRICES"):
            os.environ.pop(key, None)

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def _run(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def _config(self, **guardrail_changes: object):
        cfg = load_config(db_path=self.db_path, prices_path=PRICES_PATH)
        for key, value in guardrail_changes.items():
            setattr(cfg.guardrails, key, value)
        return cfg

    def test_switch_is_persisted_per_database_and_cli_status_reflects_it(self) -> None:
        parser = build_parser()
        self.assertEqual(parser.parse_args(["switch", "--db", str(self.db_path)]).state, "status")
        db = Database(self.db_path)
        self.assertTrue(db.is_capture_enabled())  # default is ON

        code, out, err = self._run("switch", "off", "--db", str(self.db_path))
        self.assertEqual(code, 0, err)
        self.assertIn("实时采集已暂停", out)
        self.assertIn("仍正常转发", out)
        self.assertFalse(db.is_capture_enabled())
        # Persisted in the database, not process memory.
        self.assertFalse(Database(self.db_path).is_capture_enabled())
        self.assertTrue(Database(self.root / "other.sqlite3").is_capture_enabled())

        code, out, err = self._run("switch", "status", "--db", str(self.db_path))
        self.assertEqual(code, 0, err)
        self.assertIn("已暂停", out)
        code, out, err = self._run("status", "--db", str(self.db_path))
        self.assertEqual(code, 0, err)
        self.assertIn("采集开关: 已暂停", out)
        code, out, err = self._run("metrics", "--json", "--db", str(self.db_path))
        self.assertEqual(code, 0, err)
        self.assertIs(json.loads(out)["capture_enabled"], False)

        code, out, err = self._run("switch", "on", "--db", str(self.db_path))
        self.assertEqual(code, 0, err)
        self.assertIn("实时采集已开启", out)
        self.assertTrue(db.is_capture_enabled())
        code, out, err = self._run("status", "--db", str(self.db_path))
        self.assertEqual(code, 0, err)
        self.assertIn("采集开关: 开启", out)

    def test_paused_report_keeps_history_and_imports_still_work(self) -> None:
        db = Database(self.db_path)
        self.assertEqual(import_jsonl(EXAMPLES / "session.jsonl", db, price_table=PRICES).imported, 11)
        cfg = self._config()
        before = build_report(db, price_table=PRICES)
        db.set_capture_enabled(False)
        paused = build_report(db, price_table=PRICES)
        self.assertIs(paused["self_monitor"]["capture_enabled"], False)
        self.assertEqual(paused["totals"], before["totals"])
        self.assertTrue(any(f["id"] == "capture_paused" for f in paused["findings"]))
        paused_finding = next(f for f in paused["findings"] if f["id"] == "capture_paused")
        self.assertIn("agentcost switch on", paused_finding["recommendation"])
        snap = FloatingModel(cfg).refresh()
        self.assertFalse(snap.capture_enabled)
        self.assertEqual(floating_view(snap)["badge"], "已暂停采集")
        self.assertEqual(floating_view(snap)["cost"], "$0.0267")

        # Explicit backfills/imports are not blocked by the live-capture switch.
        extra = {
            "session_id": "sess-import-while-paused",
            "request": {"model": "gpt-4o", "messages": [{"role": "user", "content": "backfill"}]},
            "response": {"choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 50, "completion_tokens": 5}},
        }
        self.assertEqual(import_rows([extra], db, price_table=PRICES).imported, 1)
        self.assertEqual(db.count_requests(), 12)
        self.assertFalse(db.is_capture_enabled())
        self.assertEqual(floating_view(FloatingModel(cfg).refresh())["badge"], "已暂停采集")

    def test_collector_pauses_new_requests_but_finishes_inflight_and_resumes(self) -> None:
        cfg = self._config()
        db = Database(cfg.db_path)
        collector = Collector(cfg, db=db, price_table=PRICES)
        try:
            request = LLMRequest(
                session_id="sess-switch",
                model="gpt-4o",
                messages=[{"role": "user", "content": "hello"}],
                tools=TOOLS,
            )
            first = collector.on_llm_request(request)
            assert first is not None
            inflight = collector.on_llm_request(
                LLMRequest(
                    session_id="sess-switch",
                    model="gpt-4o",
                    messages=[{"role": "user", "content": "started before pause"}],
                    tools=TOOLS,
                )
            )
            assert inflight is not None
            collector.on_llm_response(
                LLMResponse(request_id=first, usage={"prompt_tokens": 100, "completion_tokens": 10})
            )
            db.set_capture_enabled(False)
            self.assertFalse(collector.sync_switch())
            # New LLM calls are skipped without parsing/analyzing or raising.
            self.assertIsNone(collector.on_llm_request(request))
            self.assertEqual(collector.stats()["skipped_disabled"], 1)
            self.assertEqual(collector.pending_count, 1)  # only the in-flight call
            # The call that started before the switch turned off is finalized normally.
            accepted = collector.on_llm_response(
                LLMResponse(request_id=inflight, usage={"prompt_tokens": 120, "completion_tokens": 12})
            )
            self.assertTrue(accepted)
            self.assertTrue(collector.flush(5))
            self.assertEqual(db.count_requests(), 2)
            # Both calls that started before the pause were finalized; the later
            # request that was skipped never entered the database.
            self.assertEqual({r.request_id for r in db.get_records()}, {first, inflight})

            db.set_capture_enabled(True)
            self.assertTrue(collector.sync_switch())
            resumed = collector.on_llm_request(request)
            assert resumed is not None
            collector.on_llm_response(
                LLMResponse(request_id=resumed, usage={"prompt_tokens": 110, "completion_tokens": 11})
            )
            self.assertTrue(collector.flush(5))
            self.assertEqual(db.count_requests(), 3)
            self.assertEqual(collector.stats()["skipped_disabled"], 1)
        finally:
            collector.close(5)

    def test_running_collector_polls_switch_without_manual_sync(self) -> None:
        cfg = self._config()
        db = Database(cfg.db_path)
        collector = Collector(cfg, db=db, price_table=PRICES)
        try:
            request = LLMRequest(
                session_id="sess-poll", model="gpt-4o",
                messages=[{"role": "user", "content": "hello"}], tools=TOOLS,
            )
            first = collector.on_llm_request(request)
            assert first is not None
            collector.on_llm_response(LLMResponse(request_id=first, usage={"prompt_tokens": 10, "completion_tokens": 1}))
            self.assertTrue(collector.flush(3))
            db.set_capture_enabled(False)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and getattr(collector, "_capture_enabled", True):
                time.sleep(0.03)
            self.assertFalse(getattr(collector, "_capture_enabled", True))
            self.assertIsNone(collector.on_llm_request(request))
            db.set_capture_enabled(True)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not getattr(collector, "_capture_enabled", False):
                time.sleep(0.03)
            self.assertTrue(getattr(collector, "_capture_enabled", False))
            resumed = collector.on_llm_request(request)
            assert resumed is not None
            collector.on_llm_response(LLMResponse(request_id=resumed, usage={"prompt_tokens": 10, "completion_tokens": 1}))
            self.assertTrue(collector.flush(3))
            self.assertEqual(db.count_requests(), 2)
        finally:
            collector.close(5)

    def test_proxy_keeps_forwarding_byte_identically_while_capture_is_off(self) -> None:
        upstream = _StubUpstream()
        thread = threading.Thread(target=upstream.serve_forever, kwargs={"poll_interval": 0.03}, daemon=True)
        thread.start()
        cfg = self._config()
        cfg.proxy.upstream = f"http://127.0.0.1:{upstream.server_address[1]}"
        db = Database(cfg.db_path)
        collector = Collector(cfg, db=db, price_table=PRICES)
        proxy = ProxyServer(cfg, collector=collector, port=0).start_background()
        try:
            body = {"model": "demo", "messages": [{"role": "user", "content": "PRIVATE_SWITCH_BODY"}], "tools": TOOLS}
            headers = {"Content-Type": "application/json", "X-AgentCost-Session-Id": "switch-proxy", "X-AgentCost-Task-Id": "t"}
            status, _, _ = _http_request(proxy.port, "POST", "/v1/chat/completions", body=body, headers=headers)
            self.assertEqual(status, 200)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and db.count_requests() < 1:
                collector.flush(0.1)
                time.sleep(0.01)
            self.assertEqual(db.count_requests(), 1)
            self.assertEqual(json.loads(upstream.captured[-1]["raw"]), body)

            db.set_capture_enabled(False)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and getattr(collector, "_capture_enabled", True):
                time.sleep(0.03)
            self.assertFalse(getattr(collector, "_capture_enabled", True))
            status2, _, _ = _http_request(proxy.port, "POST", "/v1/chat/completions", body=body, headers=headers)
            self.assertEqual(status2, 200)
            self.assertEqual(json.loads(upstream.captured[-1]["raw"]), body)  # still forwarded unmodified
            self.assertTrue(collector.flush(0.5))
            time.sleep(0.1)
            self.assertTrue(collector.flush(0.5))
            self.assertEqual(db.count_requests(), 1)  # paused request was not recorded
            self.assertGreaterEqual(collector.stats()["skipped_disabled"], 1)
            self.assertFalse(collector.pending_count)
            self.assertNotIn(b"PRIVATE_SWITCH_BODY", db.path.read_bytes())

            db.set_capture_enabled(True)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not getattr(collector, "_capture_enabled", False):
                time.sleep(0.03)
            self.assertTrue(getattr(collector, "_capture_enabled", False))
            status3, _, _ = _http_request(proxy.port, "POST", "/v1/chat/completions", body=body, headers=headers)
            self.assertEqual(status3, 200)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and db.count_requests() < 2:
                collector.flush(0.1)
                time.sleep(0.01)
            self.assertEqual(db.count_requests(), 2)
        finally:
            proxy.stop()
            collector.close(3)
            upstream.shutdown()
            upstream.server_close()

    def test_paused_switch_blocks_manual_and_automatic_local_enrichment(self) -> None:
        db = Database(self.db_path)
        self.assertEqual(import_jsonl(EXAMPLES / "session.jsonl", db, price_table=PRICES).imported, 11)
        cfg = self._config()
        cfg.enrichment.provider = "ollama"
        cfg.enrichment.model = "local-summary:test"
        cfg.enrichment.endpoint = "http://127.0.0.1:1"  # no server should ever be contacted
        cfg.enrichment.enabled = True
        cfg.enrichment.auto_on_session_end = True
        cfg.enrichment.sample_rate = 1.0
        db.set_capture_enabled(False)
        manual = run_manual_enrichment(cfg, db, "sess-refactor-0412", PRICES)
        self.assertEqual(manual, {"status": "skipped", "reason": "capture_disabled"})
        self.assertEqual(db.latest_enrichments(), [])
        service = EnrichmentService(cfg, db, PRICES)
        try:
            self.assertTrue(service.notify_session_end("sess-refactor-0412"))
            self.assertTrue(service.flush(2))
            self.assertEqual(service.stats()["completed"], 0)
            self.assertGreaterEqual(service.stats()["skipped"], 1)
            self.assertEqual(db.latest_enrichments(), [])
        finally:
            service.close(2)
        # Re-enabling allows manual enrichment to proceed (with no model endpoint
        # listening this returns a recorded transport error rather than a skip).
        db.set_capture_enabled(True)
        cfg.enrichment.timeout_seconds = 0.2
        attempt = run_manual_enrichment(cfg, db, "sess-refactor-0412", PRICES)
        self.assertEqual(attempt["status"], "error")
        self.assertNotEqual(attempt.get("reason"), "capture_disabled")


if __name__ == "__main__":
    unittest.main()
