from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agentcost_lens.budget import compute_budget, parse_budget_limit
from agentcost_lens.cli import main
from agentcost_lens.comparison import build_comparison
from agentcost_lens.config import load_config
from agentcost_lens.db import Database
from agentcost_lens.dsh_usage import import_dsh_metadata
from agentcost_lens.floating import FloatingSnapshot, floating_view, load_floating_snapshot
from agentcost_lens.importers import import_jsonl
from agentcost_lens.models import RequestRecord, now_iso
from agentcost_lens.pricing import PriceTable
from agentcost_lens.reports import build_report

ROOT = Path(__file__).resolve().parents[1]
PRICES_PATH = ROOT / "examples" / "prices.toml"
DSH_PRICES_PATH = ROOT / "prices" / "deepseek-cn.toml"
PRICES = PriceTable.from_toml(PRICES_PATH)
DSH_PRICES = PriceTable.from_toml(DSH_PRICES_PATH)


def _record(timestamp: str, cost: float, *, request_id: str = "r") -> RequestRecord:
    return RequestRecord(request_id=request_id, timestamp=timestamp, estimated_cost=cost)


class BudgetTests(unittest.TestCase):
    def test_budget_windows_use_local_day_month_and_alert_states(self) -> None:
        now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone(timedelta(hours=8)))
        records = [
            _record("2026-12-18T02:00:00.000Z", 8.0, request_id="today-1"),
            _record("2026-12-18T15:30:00.000Z", 2.0, request_id="today-2"),
            _record("2026-12-17T10:00:00.000Z", 5.0, request_id="yesterday"),
            _record("2026-12-01T00:00:00.000Z", 3.0, request_id="month-start"),
            _record("2026-11-30T15:59:00.000Z", 100.0, request_id="last-month"),
        ]
        budget = compute_budget(records, daily_limit=12.0, monthly_limit=20.0, now=now)
        self.assertEqual(budget["today"], "2026-12-18")
        self.assertEqual(budget["month"], "2026-12")
        self.assertAlmostEqual(budget["daily_spent"], 10.0)
        self.assertAlmostEqual(budget["monthly_spent"], 18.0)
        self.assertEqual(budget["daily_state"], "warning")
        self.assertEqual(budget["monthly_state"], "warning")
        self.assertEqual(budget["state"], "warning")
        self.assertEqual(len(budget["alerts"]), 2)
        self.assertAlmostEqual(budget["daily_remaining"], 2.0)
        self.assertAlmostEqual(budget["monthly_remaining"], 2.0)

        over = compute_budget(records, daily_limit=9.0, monthly_limit=None, now=now)
        self.assertEqual(over["daily_state"], "over")
        self.assertEqual(over["state"], "over")
        self.assertLess(over["daily_remaining"], 0)
        self.assertEqual(over["monthly_state"], "unset")

        unset = compute_budget(records, daily_limit=None, monthly_limit=None, now=now)
        self.assertEqual(unset["state"], "unset")
        self.assertEqual(unset["alerts"], [])
        self.assertAlmostEqual(unset["daily_spent"], 10.0)
        self.assertAlmostEqual(unset["monthly_spent"], 18.0)

    def test_budget_validation_rejects_zero_negative_boolean_and_nan(self) -> None:
        self.assertIsNone(parse_budget_limit(None))
        self.assertIsNone(parse_budget_limit("  "))
        self.assertEqual(parse_budget_limit("30.5"), 30.5)
        for bad in (0, -1, True, "abc", float("nan"), float("inf")):
            with self.assertRaises(ValueError, msg=repr(bad)):
                parse_budget_limit(bad)

    def test_budget_persists_in_db_cli_and_report_and_hud_reminds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "lens.sqlite3"
            db = Database(db_path)
            self.assertEqual(db.get_budget_limits(), (None, None))
            db.set_budget_limits(12.0, 20.0)
            self.assertEqual(db.get_budget_limits(), (12.0, 20.0))
            with self.assertRaises(ValueError):
                db.set_budget_limits(0, 20)
            db.apply_record(_record(now_iso(), 10.0, request_id="today-budget"))
            report = build_report(db, price_table=PriceTable(source="no-prices"))
            self.assertEqual(report["budget"]["daily_state"], "warning")
            self.assertEqual(report["budget"]["monthly_state"], "ok")
            self.assertIn("budget_alert", [finding["id"] for finding in report["findings"]])
            snapshot = FloatingSnapshot.from_report(report)
            view = floating_view(snapshot)
            self.assertIn("今日预算已用", view["budget"])
            self.assertIn("⚠", view["budget"])

            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = main(["budget", "--db", str(db_path), "--prices", str(PRICES_PATH)])
            self.assertEqual(code, 0)
            self.assertIn("每日预算", out.getvalue())
            self.assertIn("已达 80% 提醒线", out.getvalue())
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = main(["budget", "--clear", "--db", str(db_path)])
            self.assertEqual(code, 0)
            self.assertEqual(db.get_budget_limits(), (None, None))


class SubagentAndComparisonTests(unittest.TestCase):
    def test_subagent_descendants_roll_up_into_session_report_and_hud(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "subagents.sqlite3")
            usage = {
                "inputTokens": 1_000_000,
                "outputTokens": 1_000_000,
                "cacheReadTokens": 1_000_000,
                "cacheWriteTokens": 0,
                "reasoningTokens": 0,
            }
            base = {
                "timestamp": "2026-12-18T02:00:00.000Z",
                "time_ms": int(datetime(2026, 12, 18, 2, tzinfo=timezone.utc).timestamp() * 1000),
                "provider": "deepseek-official",
                "model": "deepseek-flash",
                "usage": usage,
            }
            items = [
                {**base, "request_id": "dsh:lead:1", "session_id": "lead", "task_id": "lead"},
                {
                    **base, "request_id": "dsh:child-a:1", "session_id": "child-a", "task_id": "child-a",
                    "parent_session_id": "lead", "session_origin": "subagent", "delegation_depth": 1,
                },
                {
                    **base, "request_id": "dsh:child-b:1", "session_id": "child-b", "task_id": "child-b",
                    "parent_session_id": "child-a", "session_origin": "subagent", "delegation_depth": 2,
                },
                {**base, "request_id": "dsh:other:1", "session_id": "other", "task_id": "other"},
            ]
            stats = import_dsh_metadata(db, items)
            self.assertEqual(stats["inserted"], 4)
            child = next(record for record in db.get_records() if record.session_id == "child-a")
            self.assertEqual(child.metadata["parent_session_id"], "lead")
            self.assertEqual(child.metadata["session_origin"], "subagent")
            self.assertEqual(child.metadata["delegation_depth"], 1)

            report = build_report(db, session_id="lead", price_table=DSH_PRICES)
            scope = report["session_scope"]
            self.assertTrue(scope["includes_subagents"])
            self.assertEqual(scope["subagent_session_count"], 2)
            self.assertEqual(scope["subagent_requests"], 2)
            self.assertAlmostEqual(scope["lead_estimated_cost"], 10.04)
            self.assertAlmostEqual(scope["subagent_estimated_cost"], 20.08)
            self.assertEqual(report["totals"]["requests"], 3)
            self.assertAlmostEqual(report["totals"]["estimated_cost"], 30.12)
            self.assertEqual(sorted(scope["included_session_ids"]), ["child-a", "child-b", "lead"])

            other = build_report(db, session_id="other", price_table=DSH_PRICES)
            self.assertEqual(other["session_scope"]["subagent_session_count"], 0)
            self.assertEqual(other["totals"]["requests"], 1)
            everything = build_report(db, price_table=DSH_PRICES)
            self.assertEqual(everything["totals"]["requests"], 4)
            self.assertIsNone(everything["session_scope"])

            snapshot = load_floating_snapshot(
                load_config(db_path=str(db.path), prices_path=str(DSH_PRICES_PATH)),
                session_id="lead",
            )
            view = floating_view(snapshot)
            self.assertEqual(snapshot.subagent_session_count, 2)
            self.assertIn("含 2 子代理", view["cost_label"])
            self.assertIn("含 2 子代理", view["cost_sub"])
            self.assertIn("30.12", view["cost"])

    def test_compare_two_sessions_including_subagent_tree_and_cli_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "demo.sqlite3"
            db = Database(db_path)
            self.assertEqual(import_jsonl(ROOT / "examples" / "session.jsonl", db, price_table=PRICES).imported, 11)
            before = "sess-refactor-0412"
            after = "sess-research-0412"
            comparison = build_comparison(
                db, before_session=before, after_session=after, price_table=PRICES, tokenizer_name="heuristic-v2"
            )
            rows = {row["key"]: row for row in comparison["rows"]}
            self.assertEqual(rows["requests"]["before"], 4)
            self.assertEqual(rows["requests"]["after"], 4)
            self.assertAlmostEqual(rows["cost_per_request"]["before"], rows["estimated_cost"]["before"] / 4)
            self.assertEqual(rows["cache_hit_rate"]["kind"], "percent")
            self.assertIsNotNone(rows["context_waste_rate"]["after"])
            json.dumps(comparison)

            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = main([
                    "compare", "--db", str(db_path), "--prices", str(PRICES_PATH),
                    "--before", before, "--after", after, "--json",
                ])
            self.assertEqual(code, 0)
            parsed = json.loads(out.getvalue())
            self.assertEqual(parsed["schema_version"], "agentcost-lens.comparison.v1")
            self.assertEqual(len(parsed["rows"]), 12)
            self.assertEqual(parsed["before"]["requests"], 4)
            self.assertIn("子代理", parsed["note"])

if __name__ == "__main__":
    unittest.main()
