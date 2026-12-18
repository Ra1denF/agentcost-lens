from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from agentcost_lens.db import Database
from agentcost_lens.importers import import_jsonl, import_rows
from agentcost_lens.pricing import PriceTable
from agentcost_lens.reports import (
    build_report,
    render_csv,
    render_json,
    render_markdown,
    render_terminal,
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"


class ReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "lens.sqlite3")
        self.prices = PriceTable.from_toml(EXAMPLES / "prices.toml")
        self.stats = import_jsonl(
            EXAMPLES / "example_session.jsonl",
            self.db,
            price_table=self.prices,
        )
        self.assertEqual(self.stats.imported, 11)
        self.assertEqual(self.stats.skipped, 0)
        self.report = build_report(
            self.db, price_table=self.prices, tokenizer_name="heuristic-v2"
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_demo_report_headline_metrics_and_primary_saving(self) -> None:
        totals = self.report["totals"]
        self.assertEqual(self.report["schema_version"], "agentcost-lens.report.v1")
        self.assertEqual(totals["requests"], 11)
        self.assertEqual(totals["measured_usage_requests"], 9)
        self.assertEqual(totals["estimated_usage_requests"], 2)
        self.assertEqual(totals["unpriced_requests"], 0)
        self.assertEqual(totals["error_requests"], 1)
        self.assertEqual(totals["priced_requests"], 11)
        self.assertGreater(totals["estimated_cost"], 0)
        self.assertGreater(totals["cache_read_tokens"], 0)
        self.assertGreater(totals["cache_read_share"], 0)
        self.assertGreater(totals["cache_hit_rate"], 0)
        self.assertGreater(totals["tool_schema_tokens"], 0)
        self.assertGreater(totals["tool_schema_token_share"], 0.15)
        self.assertLess(totals["tool_schema_token_share"], 0.5)
        self.assertGreater(totals["unused_tool_schema_tokens"], 0)
        self.assertGreater(totals["context_waste_rate"], 0.1)
        self.assertLessEqual(totals["context_coverage"], 1.0)
        self.assertGreater(totals["context_coverage"], 0.8)
        self.assertAlmostEqual(
            totals["cache_read_share"], totals["cache_read_tokens"] / totals["total_tokens"], places=12
        )
        self.assertAlmostEqual(
            totals["cache_hit_rate"], totals["cache_read_tokens"] / totals["total_input_tokens"], places=12
        )
        self.assertAlmostEqual(
            totals["context_waste_rate"],
            totals["unused_tool_schema_tokens"] / totals["total_input_tokens"],
            places=12,
        )
        self.assertAlmostEqual(
            totals["unused_schema_token_share"],
            totals["unused_tool_schema_tokens"] / totals["tool_schema_tokens"],
            places=12,
        )
        self.assertEqual(totals["retry_loop_requests"], 2)
        self.assertEqual(totals["retry_requests"], 1)
        self.assertEqual(totals["loop_requests"], 1)
        self.assertGreater(totals["retry_loop_cost"], 0)
        self.assertGreater(totals["loop_calls"], 0)
        self.assertEqual(totals["failed_tool_calls"], 0)
        self.assertEqual(totals["local_compute_seconds"], 10.2)
        self.assertGreater(totals["latency_count"], 0)
        self.assertGreater(totals["unused_schema_cost_estimate"], 0)
        self.assertEqual(
            totals["unused_tool_schema_tokens"],
            sum(tool["unused_schema_tokens"] for tool in self.report["tools"]),
        )
        self.assertEqual(
            totals["tool_schema_tokens"],
            sum(tool["schema_tokens_injected"] for tool in self.report["tools"]),
        )

        findings = self.report["findings"]
        self.assertEqual(findings[0]["id"], "unused_tool_schemas")
        self.assertEqual(findings[0]["severity"], "actionable")
        self.assertEqual(findings[0]["savings_tokens"], totals["unused_tool_schema_tokens"])
        self.assertIn("未使用工具 Schema", findings[0]["title"])
        self.assertIn("%", findings[0]["title"])
        self.assertEqual(findings[0]["savings_cost_estimate"], totals["unused_schema_cost_estimate"])
        self.assertTrue(any(f["id"] == "retry_and_loops" for f in findings))
        self.assertTrue(any(f["id"] == "estimated_usage" for f in findings))
        self.assertIsNone(next(f for f in findings if f["id"] == "estimated_usage")["savings_tokens"])
        self.assertTrue(all("recommendation" in f for f in findings))

        # Tool allocation is additive with the unallocated/no-tool remainder and
        # never includes the separately-reported unused-schema savings estimate.
        allocated = sum(tool["allocated_cost"] for tool in self.report["tools"])
        self.assertAlmostEqual(allocated, totals["tool_attributed_cost"], places=10)
        self.assertAlmostEqual(
            allocated + totals["no_tool_cost"], totals["estimated_cost"], places=9
        )
        self.assertAlmostEqual(
            sum(tool["allocated_cost"] for tool in self.report["tools"]) + totals["no_tool_cost"],
            sum(row["estimated_cost"] for row in self.report["requests"]),
            places=9,
        )

    def test_groupings_sum_to_totals_and_show_cost_and_tokens(self) -> None:
        totals = self.report["totals"]
        self.assertEqual(len(self.report["sessions"]), 4)
        self.assertEqual(len(self.report["tasks"]), 4)
        self.assertEqual(len(self.report["models"]), 3)
        self.assertGreaterEqual(len(self.report["tools"]), 5)
        self.assertEqual(
            {row["session_id"] for row in self.report["sessions"]},
            {"sess-refactor-0412", "sess-research-0412", "sess-local-0412", "sess-report-0412"},
        )
        self.assertEqual(
            {row["model"] for row in self.report["models"]},
            {"gpt-4o", "gpt-4o-mini", "qwen2.5:7b"},
        )
        for section in ("sessions", "tasks", "models"):
            rows = self.report[section]
            for key in ("input_tokens", "output_tokens", "cache_read_tokens", "total_tokens", "estimated_cost"):
                self.assertAlmostEqual(
                    sum(row[key] for row in rows),
                    totals[key] if key != "estimated_cost" else totals["estimated_cost"],
                    places=8,
                    msg=f"{section}.{key}",
                )
            for row in rows:
                self.assertIn("cache_hit_rate", row)
                self.assertIn("unused_tool_schema_tokens", row)
                self.assertIn("retry_loop_requests", row)
        by_session = {row["session_id"]: row for row in self.report["sessions"]}
        self.assertEqual(by_session["sess-refactor-0412"]["retry_loop_requests"], 1)
        self.assertEqual(by_session["sess-research-0412"]["retry_loop_requests"], 1)
        self.assertEqual(by_session["sess-refactor-0412"]["requests"], 4)
        qwen = next(row for row in self.report["models"] if row["model"] == "qwen2.5:7b")
        self.assertEqual(qwen["estimated_cost"], 0.0)
        self.assertEqual(qwen["priced_requests"], 2)
        self.assertEqual(qwen["cache_read_tokens"], 0)

    def test_context_aggregation_does_not_count_zero_token_error_context(self) -> None:
        records = self.db.get_records()
        error = next(row for row in records if row.status == "error")
        self.assertEqual(error.total_input_tokens, 0)
        self.assertGreater(error.context_breakdown.total(), 0)
        totals = self.report["totals"]
        eligible = [row for row in records if row.total_input_tokens > 0]
        self.assertEqual(totals["context_total"], sum(row.context_breakdown.total() for row in eligible))
        self.assertEqual(totals["tool_schema_tokens"], sum(row.tool_schema_tokens for row in eligible))
        self.assertEqual(totals["unused_tool_schema_tokens"], sum(row.unused_tool_schema_tokens for row in eligible))
        # Zero-token error requests still count as requests and in retry detection.
        self.assertEqual(totals["error_requests"], 1)
        self.assertEqual(totals["retry_requests"], 1)
        self.assertEqual(self.report["requests"][2]["status"], "error")

    def test_request_details_are_metadata_only_and_marked(self) -> None:
        serialized = render_json(self.report)
        for forbidden in (
            "WORKSPACE HANDBOOK",
            "The login endpoint sometimes refreshes",
            "PRIVATE_",
            "synthetic interview notes",
            "https://example.com/pricing/agents",
            "call_loop_search_1",
            "Bearer ",
        ):
            self.assertNotIn(forbidden, serialized)
        parsed = json.loads(serialized)
        self.assertEqual(len(parsed["requests"]), 11)
        estimated = [row for row in parsed["requests"] if row["is_estimated"]]
        self.assertEqual(len(estimated), 2)
        measured = [row for row in parsed["requests"] if not row["is_estimated"]]
        self.assertTrue(all(row["usage_source"].startswith(("openai:", "ollama:", "anthropic:")) for row in measured))
        self.assertEqual(
            {row["usage_source"].split(":", 1)[0] for row in estimated},
            {"tokenizer", "unavailable"},
        )
        for row in parsed["requests"]:
            self.assertNotIn("request_fingerprint", row)
            self.assertIn("tool_calls", row)
            self.assertTrue(all("args_hash" in call for call in row["tool_calls"]))
            self.assertTrue(all("arguments" not in call for call in row["tool_calls"]))
            self.assertIn("context_breakdown", row)
        retry = next(row for row in parsed["requests"] if row["is_retry"])
        self.assertEqual(retry["retry_reason"], "retry_after_error")
        self.assertEqual(retry["attempt"], 2)
        self.assertGreater(retry["unused_tool_schema_tokens"], 0)
        loop = next(row for row in parsed["requests"] if row["is_loop"])
        self.assertTrue(loop["is_retry_or_loop"])
        self.assertGreater(loop["context_breakdown"]["memory"], 0)
        self.assertGreater(loop["context_breakdown"]["retrieved"], 0)

    def test_filters_session_task_model_and_empty(self) -> None:
        only_session = build_report(self.db, session_id="sess-refactor-0412", price_table=self.prices)
        self.assertEqual(only_session["totals"]["requests"], 4)
        self.assertEqual([row["session_id"] for row in only_session["sessions"]], ["sess-refactor-0412"])
        self.assertEqual(only_session["filters"]["session_id"], "sess-refactor-0412")
        self.assertEqual(only_session["tasks"][0]["task_id"], "refactor-auth")
        only_model = build_report(self.db, model="qwen2.5:7b", price_table=self.prices)
        self.assertEqual(only_model["totals"]["requests"], 2)
        self.assertEqual([row["model"] for row in only_model["models"]], ["qwen2.5:7b"])
        only_task = build_report(self.db, task_id="quarterly-report", price_table=self.prices)
        self.assertEqual(only_task["totals"]["requests"], 1)
        self.assertTrue(only_task["totals"]["estimated_usage_requests"] == 1)
        empty = build_report(self.db, session_id="does-not-exist", price_table=self.prices)
        self.assertEqual(empty["totals"]["requests"], 0)
        self.assertEqual(empty["requests"], [])
        self.assertEqual(empty["sessions"], [])
        self.assertEqual(empty["findings"][0]["id"], "no_quantified_savings")
        self.assertIsNone(empty["totals"]["cache_hit_rate"])
        self.assertIn("没有匹配的请求记录", render_terminal(empty))
        self.assertIn("没有匹配", render_markdown(empty))
        self.assertEqual(len(render_csv(empty, dataset="requests").strip().splitlines()), 1)

    def test_unpriced_models_are_not_treated_as_zero_cost(self) -> None:
        db = Database(self.root / "unpriced.sqlite3")
        stats = import_jsonl(EXAMPLES / "example_session.jsonl", db)
        self.assertEqual(stats.imported, 11)
        report = build_report(db, price_table=PriceTable(), tokenizer_name="heuristic-v2")
        totals = report["totals"]
        self.assertEqual(totals["priced_requests"], 0)
        self.assertEqual(totals["unpriced_requests"], 11)
        self.assertEqual(totals["estimated_cost"], 0.0)
        self.assertIsNone(totals["unused_schema_cost_estimate"])
        self.assertTrue(any(f["id"] == "unpriced_requests" for f in report["findings"]))
        saving = next(f for f in report["findings"] if f["id"] == "unused_tool_schemas")
        self.assertIsNone(saving["savings_cost_estimate"])
        self.assertEqual(saving["evidence"]["priced_unused_schema_tokens"], 0)
        self.assertEqual(saving["evidence"]["unpriced_unused_schema_tokens"], totals["unused_tool_schema_tokens"])
        models = {row["model"]: row for row in report["models"]}
        self.assertTrue(all(row["priced_requests"] == 0 for row in models.values()))
        text = render_terminal(report)
        self.assertIn("未定价", text)
        self.assertIn("未定价 11", text)

    def test_equal_split_tool_allocation_with_multi_tool_and_no_tool_requests(self) -> None:
        db = Database(self.root / "allocation.sqlite3")
        prices = PriceTable.from_mapping(
            {"models": {"demo": {"input": 1, "output": 10}}}
        )
        tools = [
            {"type": "function", "function": {"name": name, "parameters": {"type": "object"}}}
            for name in ("alpha", "beta", "gamma")
        ]
        rows = [
            {
                "session_id": "alloc",
                "timestamp": "2026-01-01T00:00:00.000Z",
                "request": {"model": "demo", "messages": [{"role": "user", "content": "a"}], "tools": tools},
                "response": {
                    "choices": [{"message": {"content": "", "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "alpha", "arguments": "{}"}},
                        {"id": "c2", "type": "function", "function": {"name": "beta", "arguments": "{}"}},
                    ]}}],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
                },
            },
            {
                "session_id": "alloc",
                "timestamp": "2026-01-01T00:01:00.000Z",
                "request": {"model": "demo", "messages": [{"role": "user", "content": "b"}], "tools": []},
                "response": {"choices": [{"message": {"content": "no tool"}}], "usage": {"prompt_tokens": 1000, "completion_tokens": 100}},
            },
            {
                "session_id": "alloc",
                "timestamp": "2026-01-01T00:02:00.000Z",
                "request": {"model": "demo", "messages": [{"role": "user", "content": "c"}], "tools": tools},
                "response": {
                    "choices": [{"message": {"content": "", "tool_calls": [
                        {"id": "c3", "type": "function", "function": {"name": "alpha", "arguments": "{\"x\":1}"}}
                    ]}}],
                    "usage": {"prompt_tokens": 500, "completion_tokens": 50},
                },
            },
        ]
        stats = import_rows(rows, db, price_table=prices)
        self.assertEqual(stats.imported, 3)
        report = build_report(db, price_table=prices)
        totals = report["totals"]
        tools_by_name = {row["tool_name"]: row for row in report["tools"]}
        alpha, beta, gamma = (tools_by_name[name] for name in ("alpha", "beta", "gamma"))
        # Request A cost: 1000*1e-6 + 100*10e-6 = 0.002; split between alpha/beta => 0.001 each.
        # Request C cost: 0.0005 + 0.0005 = 0.001; all to alpha. Request B = 0.002 unallocated.
        self.assertAlmostEqual(totals["estimated_cost"], 0.005, places=12)
        self.assertAlmostEqual(alpha["allocated_cost"], 0.002, places=12)
        self.assertAlmostEqual(beta["allocated_cost"], 0.001, places=12)
        self.assertAlmostEqual(gamma["allocated_cost"], 0.0, places=12)
        self.assertAlmostEqual(totals["no_tool_cost"], 0.002, places=12)
        self.assertAlmostEqual(totals["tool_attributed_cost"], 0.003, places=12)
        self.assertAlmostEqual(sum(t["allocated_cost"] for t in report["tools"]) + totals["no_tool_cost"], totals["estimated_cost"], places=12)
        self.assertEqual(alpha["called_requests"], 2)
        self.assertEqual(beta["called_requests"], 1)
        self.assertEqual(gamma["called_requests"], 0)
        self.assertEqual(gamma["calls"], 0)
        self.assertEqual(gamma["unused_injections"], 2)
        self.assertEqual(totals["unused_tool_schema_tokens"], gamma["schema_tokens_injected"] + beta["unused_schema_tokens"])
        self.assertAlmostEqual(alpha["allocated_input_tokens"], 500.0 + 500.0, places=8)
        self.assertAlmostEqual(beta["allocated_input_tokens"], 500.0, places=8)
        self.assertAlmostEqual(beta["allocated_output_tokens"], 50.0, places=8)
        self.assertAlmostEqual(alpha["allocated_total_tokens"], 550.0 + 550.0, places=8)
        self.assertEqual(alpha["unused_schema_tokens"], 0)
        self.assertGreater(gamma["unused_schema_cost_estimate"], 0)
        self.assertAlmostEqual(
            gamma["unused_schema_cost_estimate"], gamma["unused_schema_tokens"] / 1_000_000, places=12
        )

    def test_output_formats_cover_required_sections_and_csv_datasets(self) -> None:
        terminal = render_terminal(self.report, max_detail_rows=3)
        self.assertIn("AgentCost Lens", terminal)
        for label in ("核心指标", "缓存读取 Token 占比", "工具 Schema Token 占比", "上下文浪费率", "重试/循环成本", "插件自身开销", "按会话", "按任务", "按模型", "按工具", "未使用工具 Schema"):
            self.assertIn(label, terminal)
        self.assertIn("显示 3 / 11 条", terminal)
        self.assertNotIn("\x1b[", terminal)
        colored = render_terminal(self.report, color=True, max_detail_rows=0)
        self.assertIn("\x1b[", colored)

        markdown = render_markdown(self.report, max_detail_rows=4)
        self.assertTrue(markdown.startswith("# AgentCost Lens"))
        for label in ("## 核心指标（首屏）", "## 规则发现与可节省项", "## 成本归因", "### 按会话", "### 按任务", "### 按模型", "### 按工具", "## 请求明细", "## 自监控", "## 口径与隐私"):
            self.assertIn(label, markdown)
        self.assertIn("仅显示最近 4 / 11 条", markdown)
        self.assertIn("sess-refactor-0412", markdown)
        self.assertIn("qwen2.5:7b", markdown)
        self.assertIn("未使用工具 Schema", markdown)

        parsed = json.loads(render_json(self.report))
        self.assertEqual(len(parsed["requests"]), 11)
        self.assertIn("self_monitor", parsed)
        self.assertEqual(parsed["self_monitor"]["api_token_overhead"], 0)
        self.assertEqual(parsed["self_monitor"]["plugin_overhead_tokens"], 0)
        self.assertGreaterEqual(parsed["self_monitor"]["plugin_storage_mb"], 0)
        self.assertEqual(len(parsed["notes"]), 10)

        reader = csv.DictReader(io.StringIO(render_csv(self.report, dataset="requests")))
        rows = list(reader)
        self.assertEqual(len(rows), 11)
        self.assertIn("request_id", reader.fieldnames or [])
        self.assertIn("tool_schema_tokens", reader.fieldnames or [])
        self.assertIn("called_tools", reader.fieldnames or [])
        self.assertIn("context_waste_rate", reader.fieldnames or [])
        self.assertEqual(len([r for r in rows if r["is_estimated"] == "True"]), 2)
        self.assertTrue(any("|" in r["called_tools"] for r in rows))
        for dataset, key, count in (("sessions", "session_id", 4), ("tasks", "task_id", 4), ("models", "model", 3), ("tools", "tool_name", len(self.report["tools"]))):
            csv_rows = list(csv.DictReader(io.StringIO(render_csv(self.report, dataset=dataset))))
            self.assertEqual(len(csv_rows), count)
            self.assertIn(key, csv_rows[0])
            self.assertIn("estimated_cost" if dataset != "tools" else "allocated_cost", csv_rows[0])
        with self.assertRaises(ValueError):
            render_csv(self.report, dataset="unknown")
        all_text = terminal + markdown + render_json(self.report) + render_csv(self.report, dataset="requests")
        for forbidden in ("WORKSPACE HANDBOOK", "The login endpoint sometimes refreshes", "PRIVATE_"):
            self.assertNotIn(forbidden, all_text)


if __name__ == "__main__":
    unittest.main()
