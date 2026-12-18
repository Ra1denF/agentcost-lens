from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from agentcost_lens.config import load_config
from agentcost_lens.db import Database
from agentcost_lens.dsh_usage import (
    deepseek_cost_cny,
    import_dsh_metadata,
    is_deepseek_peak,
    scope_cost_cny,
)
from agentcost_lens.floating import floating_view, load_floating_snapshot
from agentcost_lens.pricing import PriceTable
from agentcost_lens.reports import build_report

ROOT = Path(__file__).resolve().parents[1]
PRICES = ROOT / "prices" / "deepseek-cn.toml"


def _ms(text: str) -> int:
    return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() * 1000)


def _usage(input_tokens: int = 1_000_000, output_tokens: int = 1_000_000) -> dict[str, int]:
    return {
        "inputTokens": input_tokens,
        "outputTokens": output_tokens,
        "cacheReadTokens": 1_000_000,
        "cacheWriteTokens": 0,
        "reasoningTokens": 0,
    }


class DshUsageTests(unittest.TestCase):
    def test_deepseek_peak_offpeak_holiday_and_pro_schedule(self) -> None:
        # 10:00 Beijing on Friday 2026-12-18 is a peak window.
        peak = _ms("2026-12-18T02:00:00Z")
        offpeak = _ms("2026-12-18T04:30:00Z")  # 12:30 Beijing lunch gap
        weekend = _ms("2026-12-19T02:00:00Z")  # Saturday 10:00 Beijing
        holiday = _ms("2026-10-01T02:00:00Z")  # National Day 10:00 Beijing
        self.assertTrue(is_deepseek_peak(peak))
        self.assertFalse(is_deepseek_peak(offpeak))
        self.assertFalse(is_deepseek_peak(weekend))
        self.assertFalse(is_deepseek_peak(holiday))
        self.assertEqual(deepseek_cost_cny(_usage(), "deepseek-flash", peak), 10.04)
        self.assertEqual(deepseek_cost_cny(_usage(), "deepseek-v4-flash", peak), 10.04)
        self.assertEqual(deepseek_cost_cny(_usage(), "deepseek-flash", offpeak), 5.02)
        self.assertEqual(deepseek_cost_cny(_usage(), "deepseek-flash", holiday), 5.02)
        # v4-pro keeps historical Pro rates until 2026-09-14 12:00 Beijing,
        # then is folded into Flash rates (mirrors the DSH usage plugin).
        before_fold = _ms("2026-09-14T03:00:00Z")
        after_fold = _ms("2026-09-14T04:30:00Z")
        self.assertEqual(deepseek_cost_cny(_usage(), "deepseek-v4-pro", before_fold), 36.3)
        self.assertEqual(deepseek_cost_cny(_usage(), "deepseek-v4-pro", after_fold), 5.02)
        # One input token off-peak costs exactly 0.000001 CNY.
        tiny = {"inputTokens": 1, "outputTokens": 0, "cacheReadTokens": 0, "cacheWriteTokens": 0}
        self.assertEqual(deepseek_cost_cny(tiny, "deepseek-flash", offpeak), 0.000001)

    def test_real_usage_import_is_cny_usage_only_idempotent_and_honest_in_hud(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "real.sqlite3")
            item = {
                "request_id": "dsh:session-demo:7",
                "session_id": "session-demo",
                "task_id": "session-demo",
                "timestamp": "2026-12-18T02:00:00.000Z",
                "time_ms": _ms("2026-12-18T02:00:00Z"),
                "provider": "deepseek-official",
                "model": "deepseek-flash",
                "usage": _usage(),
            }
            first = import_dsh_metadata(db, [item], session_id="session-demo")
            self.assertEqual(first, {"inserted": 1, "skipped": 0, "inserted_cost_cny": 10.04})
            second = import_dsh_metadata(db, [item, {**item, "request_id": "dsh:session-demo:8"}], session_id="session-demo")
            self.assertEqual(second["inserted"], 1)
            self.assertEqual(second["skipped"], 1)
            self.assertEqual(scope_cost_cny(db, session_id="session-demo"), (2, 20.08))

            records = db.get_records(session_id="session-demo")
            self.assertEqual(len(records), 2)
            record = records[0]
            self.assertEqual(record.currency, "CNY")
            self.assertFalse(record.is_estimated)
            self.assertEqual(record.usage_source, "dsh:assistant/message.usage")
            self.assertEqual(record.input_tokens, 1_000_000)
            self.assertEqual(record.cache_read_tokens, 1_000_000)
            self.assertEqual(record.output_tokens, 1_000_000)
            self.assertEqual(record.tool_schema_tokens, 0)
            self.assertEqual(record.tools, [])
            self.assertEqual(Decimal(str(record.estimated_cost)), Decimal("10.04"))
            # Arbitrary custom metadata keys are filtered by the DB allowlist.
            self.assertEqual(record.metadata, {"source": "dsh-session-usage"})

            prices = PriceTable.from_toml(PRICES)
            report = build_report(db, session_id="session-demo", price_table=prices)
            self.assertEqual(report["currency"], "CNY")
            self.assertEqual(report["totals"]["requests"], 2)
            self.assertAlmostEqual(report["totals"]["estimated_cost"], 20.08, places=6)
            self.assertEqual(report["totals"]["measured_usage_requests"], 2)
            self.assertEqual(report["totals"]["tool_schema_tokens"], 0)
            self.assertFalse(any(f["id"] == "unused_tool_schemas" for f in report["findings"]))
            self.assertIn("context_not_collected", [f["id"] for f in report["findings"]])
            self.assertFalse(any(f["id"] == "no_quantified_savings" for f in report["findings"]))

            cfg = load_config(db_path=str(db.path), prices_path=str(PRICES))
            snapshot = load_floating_snapshot(cfg, session_id="session-demo")
            view = floating_view(snapshot)
            self.assertEqual(snapshot.currency, "CNY")
            self.assertEqual(snapshot.context_total, 0)
            self.assertEqual(view["cost"], "¥20.080000")
            self.assertEqual(view["savings"], "未采集工具 Schema · 当前仅统计真实 usage")
            self.assertEqual(view["schema_value"], "—")
            self.assertEqual(view["schema_sub"], "未采集上下文 · 仅 usage 用量")
            self.assertEqual(view["cache_value"], "33.3% / 50.0%")


if __name__ == "__main__":
    unittest.main()
