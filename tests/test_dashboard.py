from __future__ import annotations

import http.client
import json
import tempfile
import time
import unittest
from pathlib import Path

from agentcost_lens.config import load_config
from agentcost_lens.dashboard import DashboardServer, HTML_PAGE
from agentcost_lens.db import Database
from agentcost_lens.importers import import_jsonl
from agentcost_lens.pricing import PriceTable
from agentcost_lens.reports import build_report

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"


class DashboardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = load_config(db_path=self.root / "lens.sqlite3")
        self.db = Database(self.config.db_path)
        self.prices = PriceTable.from_toml(EXAMPLES / "prices.toml")
        import_jsonl(EXAMPLES / "session.jsonl", self.db, price_table=self.prices)
        self.server = DashboardServer(self.config, self.prices, port=0).start_background()

    def tearDown(self) -> None:
        self.server.stop()
        self.tmp.cleanup()

    def _get(self, path: str) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=5)
        try:
            conn.request("GET", path)
            response = conn.getresponse()
            return response.status, {str(k).lower(): str(v) for k, v in response.getheaders()}, response.read()
        finally:
            conn.close()

    def test_index_is_self_contained_page_with_security_headers(self) -> None:
        status, headers, body = self._get("/")
        self.assertEqual(status, 200)
        self.assertTrue(headers["content-type"].startswith("text/html"))
        self.assertIn("default-src 'none'", headers["content-security-policy"])
        self.assertIn("connect-src 'self'", headers["content-security-policy"])
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers.get("referrer-policy"), "no-referrer")
        self.assertEqual(headers.get("cache-control"), "no-store")
        html = body.decode("utf-8")
        self.assertEqual(html, HTML_PAGE)
        for marker in (
            "AgentCost Lens",
            "缓存读取占比",
            "缓存命中率",
            "工具 Schema 占比",
            "上下文浪费率",
            "重试 / 循环成本",
            "插件自身开销",
            "规则发现与可节省项",
            "上下文构成",
            "成本归因明细",
            'getJSON("/api/report"',
            "plugin_overhead_tokens",
            "plugin_overhead_latency_ms",
            "plugin_overhead_gpu_seconds",
            "plugin_storage_mb",
        ):
            self.assertIn(marker, html)
        self.assertNotIn('<script src=', html)
        self.assertNotIn('<link rel="stylesheet"', html)
        self.assertNotIn("https://", html)
        # The only http:// occurrence permitted is the SVG XML namespace inside
        # the embedded data: URI select arrow; it is not a network reference.
        self.assertEqual(html.count("http://"), html.count("http://www.w3.org/2000/svg"))
        self.assertNotIn("cdn.", html.lower())
        # The page uses textContent or explicit esc() for every report-derived
        # string before assigning innerHTML.
        self.assertIn("function esc(value)", html)
        self.assertIn("const sev = safeSeverity(f.severity)", html)
        self.assertEqual(self.server.host, "127.0.0.1")

    def test_health_meta_and_unfiltered_report_api(self) -> None:
        status, _, body = self._get("/api/health")
        self.assertEqual(status, 200)
        cross = json.loads(body)
        self.assertEqual(cross["status"], "ok")
        self.assertTrue(cross["local_first"])

        status, _, body = self._get("/api/meta")
        self.assertEqual(status, 200)
        meta = json.loads(body)
        self.assertEqual(meta["requests"], 11)
        self.assertEqual(
            set(meta["filters"]["session_ids"]),
            {"sess-refactor-0412", "sess-research-0412", "sess-local-0412", "sess-report-0412"},
        )
        self.assertIn("gpt-4o", meta["filters"]["models"])
        self.assertIn("market-research", meta["filters"]["task_ids"])
        self.assertTrue(meta["prices_configured"])
        self.assertFalse(meta["degraded"])
        self.assertIs(meta["capture_enabled"], True)

        status, headers, body = self._get("/api/report")
        self.assertEqual(status, 200)
        self.assertTrue(headers["content-type"].startswith("application/json"))
        payload = json.loads(body)
        expected = build_report(self.db, price_table=self.prices, tokenizer_name="heuristic-v2")
        # generated_at and self_monitor.samples can differ by time; all analysis must match.
        for key in ("schema_version", "currency", "totals", "sessions", "tasks", "models", "tools", "findings", "notes"):
            self.assertEqual(payload[key], expected[key], key)
        self.assertEqual(len(payload["requests"]), 11)
        self.assertEqual(payload["self_monitor"]["api_token_overhead"], 0)
        self.assertEqual(payload["self_monitor"]["degraded"], False)

    def test_report_api_filters_and_validation(self) -> None:
        status, _, body = self._get("/api/report?session_id=sess-refactor-0412")
        self.assertEqual(status, 200)
        filtered = json.loads(body)
        self.assertEqual(filtered["totals"]["requests"], 4)
        self.assertEqual(filtered["filters"]["session_id"], "sess-refactor-0412")
        self.assertEqual([row["session_id"] for row in filtered["sessions"]], ["sess-refactor-0412"])
        self.assertEqual(filtered["totals"]["retry_requests"], 1)
        self.assertGreater(filtered["totals"]["unused_tool_schema_tokens"], 0)

        status, _, body = self._get("/api/report?session_id=sess-research-0412&model=gpt-4o-mini")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["totals"]["requests"], 4)
        status, _, body = self._get("/api/report?model=nonexistent-model")
        self.assertEqual(status, 200)
        empty = json.loads(body)
        self.assertEqual(empty["totals"]["requests"], 0)
        self.assertEqual(empty["requests"], [])
        self.assertEqual(empty["findings"][0]["id"], "no_quantified_savings")
        status, _, body = self._get("/api/report?session_id=" + ("x" * 250))
        self.assertEqual(status, 400)
        self.assertIn("too long", json.loads(body)["error"])
        status, _, body = self._get("/api/does-not-exist")
        self.assertEqual(status, 404)
        status, _, body = self._get("/favicon.ico")
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")
        self.assertEqual(self.db.count_requests(), 11)

    def test_dashboard_only_reads_local_db(self) -> None:
        before = self.db.path.stat().st_size
        self._get("/api/report")
        self._get("/api/report?task_id=local-summarize")
        self.assertEqual(self.db.count_requests(), 11)
        self.assertEqual(self.db.path.stat().st_size, before)

    def test_meta_and_report_reflect_paused_capture_switch(self) -> None:
        self.db.set_capture_enabled(False)
        status, _, body = self._get("/api/meta")
        self.assertEqual(status, 200)
        self.assertIs(json.loads(body)["capture_enabled"], False)
        status, _, body = self._get("/api/report")
        self.assertEqual(status, 200)
        report = json.loads(body)
        self.assertIs(report["self_monitor"]["capture_enabled"], False)
        self.assertTrue(any(f["id"] == "capture_paused" for f in report["findings"]))
        self.assertEqual(report["totals"]["requests"], 11)


if __name__ == "__main__":
    unittest.main()
