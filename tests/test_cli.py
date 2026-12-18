from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentcost_lens.cli import main
from agentcost_lens.db import Database

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        env = {
            "AGENTCOST_LENS_HOME": str(self.root / "home"),
            "AGENTCOST_LENS_CONFIG": str(self.root / "home" / "missing-config.toml"),
        }
        # An explicit non-existent config path would be an error; use a clean
        # isolated home instead so tests never read a developer's real config.
        env.pop("AGENTCOST_LENS_CONFIG")
        self.env_patch = mock.patch.dict(os.environ, env, clear=False)
        self.env_patch.start()
        for key in ("AGENTCOST_LENS_CONFIG", "AGENTCOST_LENS_DB", "AGENTCOST_LENS_PRICES"):
            os.environ.pop(key, None)
        self.db_path = self.root / "lens.sqlite3"
        self.db_arg = str(self.db_path)
        self.prices_arg = str(EXAMPLES / "prices.toml")
        self.log_arg = str(EXAMPLES / "session.jsonl")

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def _run(self, *args: str) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_demo_writes_database_and_all_main_exports(self) -> None:
        demo_db = self.root / "demo.sqlite3"
        out_dir = self.root / "reports"
        code, stdout, stderr = self._run("demo", "--db", str(demo_db), "--out-dir", str(out_dir))
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stderr, "")
        self.assertIn("导入 11 · 重复 0 · 跳过 0", stdout)
        self.assertIn("核心指标", stdout)
        self.assertIn("未使用工具 Schema", stdout)
        self.assertIn("额外 API Token 0", stdout)
        self.assertNotIn("\x1b[", stdout)
        for name in ("report.md", "report.json", "requests.csv", "tools.csv"):
            self.assertTrue((out_dir / name).is_file(), name)
        report = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["totals"]["requests"], 11)
        self.assertEqual(report["findings"][0]["id"], "unused_tool_schemas")
        self.assertGreater(report["findings"][0]["savings_tokens"], 0)
        markdown = (out_dir / "report.md").read_text(encoding="utf-8")
        self.assertTrue(markdown.startswith("# AgentCost Lens"))
        with (out_dir / "requests.csv").open(encoding="utf-8", newline="") as handle:
            self.assertEqual(len(list(csv.DictReader(handle))), 11)
        with (out_dir / "tools.csv").open(encoding="utf-8", newline="") as handle:
            table = list(csv.DictReader(handle))
            self.assertEqual(len(table), len(report["tools"]))
            self.assertIn("allocated_cost", table[0])
        self.assertEqual(Database(demo_db).count_requests(), 11)

        # Running the demo again is additive-safe: existing rows are deduplicated.
        code2, stdout2, _ = self._run("demo", "--db", str(demo_db))
        self.assertEqual(code2, 0)
        self.assertIn("导入 0 · 重复 11 · 跳过 0", stdout2)
        self.assertEqual(Database(demo_db).count_requests(), 11)

    def test_import_log_then_filtered_reports_and_exports(self) -> None:
        code, stdout, stderr = self._run(
            "import-log", self.log_arg, "--db", self.db_arg, "--prices", self.prices_arg
        )
        self.assertEqual(code, 0, stderr)
        self.assertIn("导入 11 · 重复 0 · 跳过 0", stdout)
        self.assertIn("现有 11 条请求", stdout)

        filtered_path = self.root / "exports" / "refactor.json"
        code, stdout, stderr = self._run(
            "report",
            "--db",
            self.db_arg,
            "--prices",
            self.prices_arg,
            "--session",
            "sess-refactor-0412",
            "--format",
            "json",
            "--output",
            str(filtered_path),
        )
        self.assertEqual(code, 0, stderr)
        self.assertTrue(filtered_path.exists())
        self.assertIn("报告已写入", stdout)
        filtered = json.loads(filtered_path.read_text(encoding="utf-8"))
        self.assertEqual(filtered["totals"]["requests"], 4)
        self.assertEqual(filtered["filters"]["session_id"], "sess-refactor-0412")
        self.assertEqual(len(filtered["sessions"]), 1)
        self.assertEqual(filtered["totals"]["retry_requests"], 1)
        self.assertEqual(filtered["totals"]["estimated_usage_requests"], 1)
        self.assertGreater(filtered["totals"]["unused_tool_schema_tokens"], 0)
        self.assertNotIn("WORKSPACE HANDBOOK", filtered_path.read_text(encoding="utf-8"))

        json_stdout_code, stdout, stderr = self._run(
            "report", "--db", self.db_arg, "--prices", self.prices_arg, "--format", "json", "--model", "qwen2.5:7b"
        )
        self.assertEqual(json_stdout_code, 0, stderr)
        parsed = json.loads(stdout)
        self.assertEqual(parsed["totals"]["requests"], 2)
        self.assertEqual(parsed["totals"]["cache_read_tokens"], 0)
        self.assertEqual(parsed["totals"]["local_compute_seconds"], 10.2)

        code, stdout, stderr = self._run(
            "report", "--db", self.db_arg, "--prices", self.prices_arg, "--no-color", "--max-detail-rows", "2"
        )
        self.assertEqual(code, 0, stderr)
        self.assertNotIn("\x1b[", stdout)
        self.assertIn("显示 2 / 11 条", stdout)
        self.assertIn("按工具", stdout)

        csv_path = self.root / "exports" / "tools-gpt4o.csv"
        code, stdout, stderr = self._run(
            "export",
            "--db",
            self.db_arg,
            "--prices",
            self.prices_arg,
            "--format",
            "csv",
            "--dataset",
            "tools",
            "--model",
            "gpt-4o",
            "--output",
            str(csv_path),
        )
        self.assertEqual(code, 0, stderr)
        with csv_path.open(encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            rows = list(reader)
        self.assertIn("allocated_cost", reader.fieldnames or [])
        self.assertEqual({row["tool_name"] for row in rows}, {"read_file", "edit_file", "run_tests", "search_docs"})
        self.assertGreater(sum(float(row["allocated_cost"]) for row in rows), 0)

        md_path = self.root / "exports" / "all.md"
        code, _, stderr = self._run(
            "export", "--db", self.db_arg, "--prices", self.prices_arg, "--format", "markdown", "--output", str(md_path)
        )
        self.assertEqual(code, 0, stderr)
        self.assertIn("## 核心指标（首屏）", md_path.read_text(encoding="utf-8"))
        requests_csv = self.root / "exports" / "requests.csv"
        code, _, stderr = self._run(
            "export", "--db", self.db_arg, "--prices", self.prices_arg, "--format", "csv", "--output", str(requests_csv)
        )
        self.assertEqual(code, 0, stderr)
        with requests_csv.open(encoding="utf-8", newline="") as handle:
            self.assertEqual(len(list(csv.DictReader(handle))), 11)

    def test_empty_report_does_not_fail(self) -> None:
        code, stdout, stderr = self._run("report", "--db", self.db_arg, "--no-color")
        self.assertEqual(code, 0, stderr)
        self.assertIn("没有匹配的请求记录", stdout)
        self.assertTrue(self.db_path.exists())
        code, stdout, stderr = self._run("report", "--db", self.db_arg, "--format", "markdown")
        self.assertEqual(code, 0, stderr)
        self.assertIn("没有匹配的请求记录", stdout)

    def test_init_status_metrics_and_reset_degrade(self) -> None:
        code, stdout, stderr = self._run("init", "--db", self.db_arg)
        self.assertEqual(code, 0, stderr)
        self.assertIn("已初始化", stdout)
        self.assertTrue(self.db_path.exists())
        code, stdout, stderr = self._run("status", "--db", self.db_arg)
        self.assertEqual(code, 0, stderr)
        self.assertIn("请求数: 0", stdout)
        self.assertIn("降级状态: 正常", stdout)
        self.assertIn("尚无快照", stdout)

        db = Database(self.db_path)
        code, stdout, stderr = self._run("metrics", "--db", self.db_arg, "--json")
        self.assertEqual(code, 0, stderr)
        payload = json.loads(stdout)
        for key in (
            "plugin_overhead_tokens",
            "plugin_overhead_latency_ms",
            "plugin_overhead_gpu_seconds",
            "plugin_storage_mb",
            "dropped_events",
            "degraded",
        ):
            self.assertIn(key, payload)
        self.assertEqual(payload["plugin_overhead_tokens"], 0.0)
        self.assertFalse(payload["degraded"])

        db.set_degrade_state(reason="unit-test threshold exceeded", metric="plugin_storage_mb")
        db.record_metrics(
            overhead_tokens=0,
            overhead_latency_ms=1.25,
            overhead_gpu_seconds=0,
            details={"degraded": True, "hook_calls": 3},
        )
        code, stdout, stderr = self._run("status", "--db", self.db_arg)
        self.assertEqual(code, 0, stderr)
        self.assertIn("已降级为纯规则模式", stdout)
        code, stdout, stderr = self._run("metrics", "--db", self.db_arg, "--json", "--history", "3")
        self.assertEqual(code, 0, stderr)
        # --history appends a human-readable section after the JSON document.
        first_document = stdout.split("\n\n最近 ", 1)[0]
        metrics = json.loads(first_document)
        self.assertTrue(metrics["degraded"])
        self.assertEqual(metrics["plugin_overhead_latency_ms"], 1.25)
        self.assertIn("最近 1 条自监控快照", stdout)
        code, stdout, stderr = self._run("metrics", "--db", self.db_arg)
        self.assertEqual(code, 0, stderr)
        for label in ("plugin_overhead_tokens", "plugin_overhead_latency_ms", "plugin_overhead_gpu_seconds", "plugin_storage_mb"):
            self.assertIn(label, stdout)
        self.assertIn("已降级为纯规则模式", stdout)

        code, stdout, stderr = self._run("reset-degrade", "--db", self.db_arg)
        self.assertEqual(code, 0, stderr)
        self.assertFalse(db.get_degrade_state()["degraded"])

    def test_user_errors_return_nonzero_without_traceback(self) -> None:
        code, stdout, stderr = self._run(
            "report", "--db", self.db_arg, "--prices", str(self.root / "missing-prices.toml")
        )
        self.assertEqual(code, 2)
        self.assertIn("错误", stderr)
        self.assertNotIn("Traceback", stderr)
        code, stdout, stderr = self._run("import-log", str(self.root / "missing.jsonl"), "--db", self.db_arg)
        self.assertEqual(code, 2)
        self.assertIn("错误", stderr)
        code, stdout, stderr = self._run("import-sqlite", str(self.root / "missing.sqlite3"), "--db", self.db_arg)
        self.assertEqual(code, 2)
        self.assertIn("--table", stderr)
        code, stdout, stderr = self._run("import-sqlite", str(self.root / "missing.sqlite3"), "--db", self.db_arg, "--lens")
        self.assertEqual(code, 2)
        code, stdout, stderr = self._run("init", "--config", str(self.root / "missing.toml"), "--db", self.db_arg)
        self.assertEqual(code, 2)
        code, stdout, stderr = self._run()
        self.assertEqual(code, 0)
        self.assertIn("usage:", stdout.lower())

    def test_import_sqlite_lens_copy_cli(self) -> None:
        self._run("demo", "--db", self.db_arg)
        copy_path = self.root / "copy.sqlite3"
        code, stdout, stderr = self._run("import-sqlite", self.db_arg, "--lens", "--db", str(copy_path))
        self.assertEqual(code, 0, stderr)
        self.assertIn("导入 11 · 重复 0", stdout)
        self.assertEqual(Database(copy_path).count_requests(), 11)
        code, stdout, stderr = self._run("import-sqlite", self.db_arg, "--lens", "--db", str(copy_path))
        self.assertEqual(code, 0, stderr)
        self.assertIn("导入 0 · 重复 11", stdout)

    def test_dashboard_data_command_and_example_sqlite_log(self) -> None:
        self._run("demo", "--db", self.db_arg)
        code, stdout, stderr = self._run(
            "dashboard-data", "--db", self.db_arg, "--prices", self.prices_arg, "--model", "qwen2.5:7b"
        )
        self.assertEqual(code, 0, stderr)
        payload = json.loads(stdout)
        self.assertEqual(payload["totals"]["requests"], 2)
        self.assertEqual(payload["filters"]["model"], "qwen2.5:7b")
        self.assertEqual(payload["self_monitor"]["api_token_overhead"], 0)

        sqlite_db = str(self.root / "sqlite-import.sqlite3")
        code, stdout, stderr = self._run(
            "import-sqlite",
            str(EXAMPLES / "app_logs.sqlite3"),
            "--table",
            "logs",
            "--column",
            "payload",
            "--db",
            sqlite_db,
            "--prices",
            self.prices_arg,
        )
        self.assertEqual(code, 0, stderr)
        self.assertIn("导入 11 · 重复 0 · 跳过 0", stdout)
        code, stdout, stderr = self._run("report", "--db", sqlite_db, "--prices", self.prices_arg, "--format", "json")
        self.assertEqual(code, 0, stderr)
        report = json.loads(stdout)
        self.assertEqual(report["totals"]["requests"], 11)
        self.assertEqual(report["totals"]["retry_requests"], 1)
        self.assertEqual(report["totals"]["loop_requests"], 1)
        self.assertEqual(report["totals"]["estimated_usage_requests"], 2)
        self.assertGreater(report["totals"]["local_compute_seconds"], 0)
        self.assertGreater(report["totals"]["unused_tool_schema_tokens"], 0)


if __name__ == "__main__":
    unittest.main()
