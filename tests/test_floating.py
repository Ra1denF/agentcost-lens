from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agentcost_lens.cli import build_parser, main
from agentcost_lens.config import load_config
from agentcost_lens.db import Database
from agentcost_lens.floating import (
    DEFAULT_REFRESH_INTERVAL_SECONDS,
    FloatingModel,
    FloatingSnapshot,
    FloatingWindow,
    FloatingWindowUnavailable,
    _session_menu_label,
    floating_scope_label,
    floating_view,
    format_cost,
    load_floating_snapshot,
    validate_refresh_interval,
)
from agentcost_lens.importers import import_jsonl, import_rows
from agentcost_lens.pricing import PriceTable
from agentcost_lens.reports import build_report

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
PRICES_PATH = EXAMPLES / "prices.toml"
PRICES = PriceTable.from_toml(PRICES_PATH)


class FloatingModelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "lens.sqlite3"
        self.db = Database(self.db_path)
        self.assertEqual(
            import_jsonl(EXAMPLES / "session.jsonl", self.db, price_table=PRICES).imported, 11
        )
        self.config = load_config(db_path=self.db_path, prices_path=PRICES_PATH)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_default_refresh_interval_is_ten_seconds(self) -> None:
        self.assertEqual(DEFAULT_REFRESH_INTERVAL_SECONDS, 10.0)
        self.assertEqual(validate_refresh_interval(10), 10.0)
        self.assertEqual(validate_refresh_interval("2.5"), 2.5)
        for bad in (None, "not-a-number", 0, 0.25, True, 86401, float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError, msg=repr(bad)):
                validate_refresh_interval(bad)

        parser = build_parser()
        args = parser.parse_args(["floating", "--db", str(self.db_path)])
        self.assertEqual(args.interval, 10.0)
        self.assertTrue(callable(args.func))
        alias_args = parser.parse_args(["float", "--db", str(self.db_path), "--interval", "3"])
        self.assertEqual(alias_args.interval, 3.0)
        self.assertTrue(callable(alias_args.func))

    def test_snapshot_loads_same_deterministic_totals_as_full_report(self) -> None:
        snapshot = load_floating_snapshot(self.config)
        report = build_report(
            Database(self.db_path), price_table=PRICES, tokenizer_name="heuristic-v2"
        )
        totals = report["totals"]
        monitor = report["self_monitor"]
        self.assertIsInstance(snapshot, FloatingSnapshot)
        self.assertEqual(snapshot.requests, 11)
        self.assertEqual(snapshot.priced_requests, 11)
        self.assertEqual(snapshot.unpriced_requests, 0)
        self.assertEqual(snapshot.estimated_usage_requests, 2)
        self.assertEqual(snapshot.estimated_cost, totals["estimated_cost"])
        self.assertEqual(snapshot.currency, "USD")
        self.assertEqual(snapshot.cache_read_tokens, totals["cache_read_tokens"])
        self.assertEqual(snapshot.cache_read_share, totals["cache_read_share"])
        self.assertEqual(snapshot.cache_hit_rate, totals["cache_hit_rate"])
        self.assertEqual(snapshot.tool_schema_token_share, totals["tool_schema_token_share"])
        self.assertEqual(snapshot.unused_tool_schema_tokens, totals["unused_tool_schema_tokens"])
        self.assertEqual(snapshot.context_waste_rate, totals["context_waste_rate"])
        self.assertEqual(snapshot.unused_schema_cost_estimate, totals["unused_schema_cost_estimate"])
        self.assertEqual(snapshot.retry_loop_requests, totals["retry_loop_requests"])
        self.assertEqual(snapshot.retry_loop_cost, totals["retry_loop_cost"])
        self.assertEqual(snapshot.retry_loop_cost_share, totals["retry_loop_cost_share"])
        self.assertEqual(snapshot.plugin_overhead_tokens, monitor["plugin_overhead_tokens"])
        self.assertEqual(snapshot.plugin_overhead_latency_ms, monitor["plugin_overhead_latency_ms"])
        self.assertEqual(snapshot.plugin_overhead_gpu_seconds, monitor["plugin_overhead_gpu_seconds"])
        self.assertEqual(snapshot.plugin_storage_mb, monitor["plugin_storage_mb"])
        self.assertFalse(snapshot.degraded)
        self.assertTrue(snapshot.generated_at.endswith("Z"))
        self.assertIsNone(snapshot.session_id)
        self.assertIn("estimated_cost", snapshot.to_dict())

    def test_view_strings_cover_first_screen_metrics_and_ten_second_label(self) -> None:
        snapshot = load_floating_snapshot(self.config)
        view = floating_view(snapshot, interval_seconds=10.0)
        self.assertEqual(set(view), {
            "badge", "cost_label", "cost", "cost_sub", "budget", "savings", "cache_value", "cache_sub",
            "schema_value", "schema_sub", "retry_value", "retry_sub", "plugin_value", "plugin_sub",
            "footer_ok", "footer_right",
        })
        self.assertEqual(view["badge"], "LIVE · 10s")
        self.assertEqual(view["cost_label"], "估算费用 · 全部记录")
        self.assertEqual(view["cost"], "$0.0267")
        self.assertIn("已定价 11/11", view["cost_sub"])
        self.assertIn("2 个估算", view["cost_sub"])
        self.assertIn("不是账单", view["cost_sub"])
        self.assertIn("$0.003752", view["savings"])
        self.assertIn("4,455 Token", view["savings"])
        self.assertEqual(view["cache_value"], "50.0% / 54.8%")
        self.assertEqual(view["cache_sub"], "14,829 缓存读取 Token")
        self.assertEqual(view["schema_value"], "23.7%")
        self.assertEqual(view["schema_sub"], "未用 4,455 tok · 占输入 16.5%")
        self.assertEqual(view["retry_value"], "$0.009842")
        self.assertIn("重试 1 · 循环 1", view["retry_sub"])
        self.assertIn("36.9%", view["retry_sub"])
        self.assertEqual(view["plugin_value"], "额外 API Token 0")
        self.assertIn("本地增强 0 tok", view["plugin_sub"])
        self.assertIn("阻塞 0.000 ms", view["plugin_sub"])
        self.assertIn("每 10 秒刷新", view["footer_ok"])
        self.assertRegex(view["footer_ok"], r"已更新 \d\d:\d\d:\d\d")
        self.assertIn("GPU 0.000s", view["footer_right"])
        self.assertIn("MB", view["footer_right"])
        # Changing the display interval changes the label without changing statistics.
        three = floating_view(snapshot, interval_seconds=3)
        self.assertEqual(three["badge"], "LIVE · 3s")
        self.assertIn("每 3 秒刷新", three["footer_ok"])
        self.assertEqual(three["cost"], view["cost"])

    def test_each_refresh_reads_fresh_rows_from_disk(self) -> None:
        model = FloatingModel(self.config)
        first = model.refresh()
        self.assertEqual(first.requests, 11)
        self.assertEqual(model.refresh_count, 1)
        self.assertIs(model.last_success, first)
        self.assertIsNone(model.last_error)
        extra = {
            "session_id": "sess-floating-new",
            "task_id": "new-task",
            "timestamp": "2026-04-12T05:00:00.000Z",
            "request": {
                "model": "gpt-4o",
                "messages": [{"role": "user", "content": "fresh row"}],
                "tools": [{"type": "function", "function": {"name": "unused_tool", "parameters": {"type": "object"}}}],
            },
            "response": {
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 2000, "completion_tokens": 100, "prompt_tokens_details": {"cached_tokens": 1500}},
            },
        }
        self.assertEqual(import_rows([extra], self.db, price_table=PRICES).imported, 1)
        second = model.refresh()
        self.assertEqual(second.requests, 12)
        self.assertGreater(second.estimated_cost, first.estimated_cost)
        self.assertGreater(second.unused_tool_schema_tokens, first.unused_tool_schema_tokens)
        self.assertEqual(model.refresh_count, 2)
        self.assertIs(model.last_success, second)
        # A fresh loader sees edits made by another process/import without restarting the HUD.
        self.assertEqual(load_floating_snapshot(self.config).requests, 12)

    def test_filters_and_empty_database_render_safely(self) -> None:
        filtered = FloatingModel(self.config, session_id="sess-refactor-0412")
        snap = filtered.refresh()
        self.assertEqual(snap.requests, 4)
        self.assertEqual(snap.session_id, "sess-refactor-0412")
        view = floating_view(snap)
        self.assertEqual(view["cost_label"], "估算费用 · 会话 sess-refactor-0412")
        self.assertIn("已定价 4/4", view["cost_sub"])

        empty_config = load_config(db_path=self.root / "empty.sqlite3", prices_path=PRICES_PATH)
        empty = FloatingModel(empty_config).refresh()
        self.assertEqual(empty.requests, 0)
        self.assertIsNone(empty.cache_read_share)
        zero_view = floating_view(empty)
        self.assertEqual(zero_view["cost"], "—")
        self.assertEqual(zero_view["cost_sub"], "暂无请求 · 等待采集或导入")
        self.assertIn("暂无数据", zero_view["savings"])
        self.assertEqual(zero_view["cache_value"], "—")
        self.assertEqual(zero_view["retry_value"], "0 个请求")
        self.assertEqual(zero_view["badge"], "LIVE · 10s")
        self.assertEqual(zero_view["plugin_value"], "额外 API Token 0")

        missing = FloatingModel(self.config, session_id="does-not-exist")
        missing_view = floating_view(missing.refresh())
        self.assertEqual(missing_view["cost"], "—")
        self.assertIn("暂无请求", missing_view["cost_sub"])

    def test_scope_labels_are_bounded_and_descriptive(self) -> None:
        self.assertEqual(floating_scope_label(), "全部记录")
        self.assertEqual(floating_scope_label(session_id="s1", task_id="t1", model="m1"), "会话 s1 · 任务 t1 · 模型 m1")
        long_scope = floating_scope_label(session_id="s" * 100, task_id="t" * 100, model="m" * 100)
        self.assertLessEqual(len(long_scope), 46)
        self.assertIn("…", long_scope)

    def test_unpriced_model_and_degraded_snapshot_views(self) -> None:
        unpriced_path = self.root / "unpriced.sqlite3"
        unpriced_db = Database(unpriced_path)
        import_jsonl(EXAMPLES / "session.jsonl", unpriced_db, price_table=PriceTable(source="unpriced"))
        unpriced_config = load_config(db_path=unpriced_path)
        snap = FloatingModel(unpriced_config).refresh()
        self.assertEqual(snap.requests, 11)
        self.assertEqual(snap.priced_requests, 0)
        self.assertEqual(snap.unpriced_requests, 11)
        view = floating_view(snap)
        self.assertEqual(view["cost"], "—")
        self.assertIn("未定价 11/11", view["cost_sub"])
        self.assertIn("模型未定价", view["savings"])
        self.assertEqual(view["retry_value"], "2 个请求")
        self.assertIn("费用未定价", view["retry_sub"])

        Database(self.db_path).set_degrade_state(reason="unit-test storage limit", metric="plugin_storage_mb")
        degraded_view = floating_view(FloatingModel(self.config).refresh())
        self.assertEqual(degraded_view["badge"], "已降级 · 纯规则")

    def test_refresh_errors_keep_last_good_snapshot_and_are_reported(self) -> None:
        calls = {"n": 0}

        def loader() -> FloatingSnapshot:
            calls["n"] += 1
            if calls["n"] == 1:
                return FloatingSnapshot(requests=1, priced_requests=1, estimated_cost=0.5, generated_at="2026-01-01T00:00:00Z")
            raise RuntimeError("temporary database read failure")

        model = FloatingModel(self.config, loader=loader)
        good = model.refresh()
        self.assertIs(model.last_success, good)
        self.assertIsNone(model.last_error)
        with self.assertRaises(RuntimeError):
            model.refresh()
        self.assertEqual(model.refresh_count, 2)
        self.assertIs(model.last_success, good)
        self.assertIn("temporary database read failure", model.last_error or "")

    def test_hud_reader_never_initializes_database_or_blocks_on_writer(self) -> None:
        # A missing database is displayed as empty state and is not created by the HUD.
        missing_path = self.root / "not-created-by-hud.sqlite3"
        missing_config = load_config(db_path=missing_path, prices_path=PRICES_PATH)
        snapshot = FloatingModel(missing_config).refresh()
        self.assertEqual(snapshot.requests, 0)
        self.assertFalse(missing_path.exists())

        # The HUD refresh path is read-only. It must not run schema/WAL init:
        # an active writer transaction would otherwise make PRAGMA journal_mode
        # wait on SQLite's 10s busy timeout (the bug this test guards against).
        writer = sqlite3.connect(self.db_path, timeout=1.0)
        try:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE meta SET value=value WHERE key='schema_version'")
            before = time.monotonic()
            fresh = load_floating_snapshot(self.config)
            elapsed = time.monotonic() - before
            self.assertEqual(fresh.requests, 11)
            self.assertLess(elapsed, 1.0, "read-only HUD refresh blocked on an active SQLite writer")
        finally:
            writer.rollback()
            writer.close()

    def test_cost_formatting_handles_unpriced_zero_small_and_non_usd(self) -> None:
        self.assertEqual(format_cost(None), "—")
        self.assertEqual(format_cost(0), "$0.00000000")
        self.assertEqual(format_cost(0.00622805), "$0.006228")
        self.assertEqual(format_cost(0.032539775), "$0.0325")
        self.assertEqual(format_cost(12.345), "$12.35")
        self.assertEqual(format_cost(1.5, "EUR"), "1.50 EUR")
        self.assertEqual(format_cost(float("nan")), "—")

    def test_cli_floating_command_defaults_and_interval_errors(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["floating", "--db", str(self.db_path), "--session", "sess-refactor-0412"])
        self.assertEqual(args.interval, 10.0)
        self.assertEqual(args.session_id, "sess-refactor-0412")
        self.assertTrue(callable(args.func))
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["floating", "--db", str(self.db_path), "--interval", "0.1"])
        self.assertEqual(code, 2)
        self.assertIn("刷新间隔", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code_nan = main(["floating", "--db", str(self.db_path), "--interval", "nan"])
        self.assertEqual(code_nan, 2)
        self.assertIn("刷新间隔", err.getvalue())

    def test_tk_widget_schedules_repeated_refreshes_and_closes(self) -> None:
        # This exercises the real Tk event loop when a desktop is available.
        calls = {"n": 0}

        def loader() -> FloatingSnapshot:
            calls["n"] += 1
            return FloatingSnapshot(
                requests=1,
                priced_requests=1,
                unpriced_requests=0,
                estimated_cost=0.000001 * calls["n"],
                generated_at="2026-01-01T00:00:00Z",
                plugin_storage_mb=0.1,
            )

        model = FloatingModel(self.config, loader=loader)
        try:
            window = FloatingWindow(model, interval_seconds=0.5, auto_start=False)
        except FloatingWindowUnavailable as exc:
            self.skipTest(f"desktop Tk unavailable: {exc}")
        try:
            window.root.withdraw()  # keep automated tests unobtrusive
            self.assertEqual(window.interval_ms, 500)
            self.assertEqual(int(window.root.attributes("-topmost")), 1)
            window.start()
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and window.vars["cost"].get() == "—":
                window.root.update()
                time.sleep(0.01)
            self.assertEqual(calls["n"], 1)
            self.assertEqual(window.vars["cost"].get(), "$0.000001")
            # Wait for at least one real timer-driven refresh (0.5s cadence).
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and window.vars["cost"].get() != "$0.000002":
                window.root.update()
                time.sleep(0.02)
            self.assertGreaterEqual(calls["n"], 2, "Tk timer did not trigger a second local refresh")
            window.root.update()
            self.assertEqual(window.vars["cost"].get(), "$0.000002")
            self.assertEqual(model.refresh_count, calls["n"])
            self.assertEqual(window.vars["badge"].get(), "LIVE · 0.5s")
            self.assertIn("每 0.5 秒刷新", window.vars["footer_ok"].get())
        finally:
            window.close()
            # close() is idempotent and cancels pending timers.
            window.close()

    def test_capture_switch_roundtrips_in_model_and_tk_toggle(self) -> None:
        model = FloatingModel(self.config)
        self.assertTrue(model.refresh().capture_enabled)
        model.set_capture_enabled(False)
        paused = model.refresh()
        self.assertFalse(paused.capture_enabled)
        self.assertEqual(floating_view(paused)["badge"], "已暂停采集")
        report = build_report(Database(self.db_path), price_table=PRICES)
        self.assertIs(report["self_monitor"]["capture_enabled"], False)
        self.assertTrue(any(f["id"] == "capture_paused" for f in report["findings"]))
        model.set_capture_enabled(True)
        self.assertTrue(model.refresh().capture_enabled)

        try:
            window = FloatingWindow(FloatingModel(self.config), interval_seconds=10.0, auto_start=False)
        except FloatingWindowUnavailable as exc:
            self.skipTest(f"desktop Tk unavailable: {exc}")
        try:
            self.assertTrue(Database(self.db_path).is_capture_enabled())
            window.root.withdraw()
            window.start()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and window.vars["cost"].get() == "—":
                window.root.update()
                time.sleep(0.01)
            self.assertTrue(window._capture_enabled)
            self.assertEqual(window.vars["badge"].get(), "LIVE · 10s")

            window.toggle_capture()  # click equivalent: run the real UI toggle path
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not (
                not window._toggle_busy
                and not Database(self.db_path).is_capture_enabled()
                and window.vars["badge"].get() == "已暂停采集"
            ):
                window.root.update()
                time.sleep(0.01)
            self.assertFalse(window._capture_enabled)
            self.assertFalse(window._toggle_busy)
            self.assertFalse(Database(self.db_path).is_capture_enabled())
            self.assertEqual(window.vars["badge"].get(), "已暂停采集")
            # Historical metrics remain readable while capture is paused.
            self.assertEqual(window.vars["cost"].get(), "$0.0267")

            window.toggle_capture()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not (
                not window._toggle_busy
                and Database(self.db_path).is_capture_enabled()
                and window.vars["badge"].get().startswith("LIVE")
            ):
                window.root.update()
                time.sleep(0.01)
            self.assertTrue(window._capture_enabled)
            self.assertTrue(Database(self.db_path).is_capture_enabled())
            self.assertTrue(window.vars["badge"].get().startswith("LIVE"))
            # Let the toggle-triggered background refresh finish before temp-dir
            # cleanup (Windows cannot remove a SQLite file with an open reader).
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and (window._refreshing or window._toggle_busy):
                window.root.update()
                time.sleep(0.01)
            window.close()
            time.sleep(0.1)
        finally:
            window.close()

    def test_conversation_picker_switches_scope_and_persists_selection(self) -> None:
        model = FloatingModel(self.config)
        choices = model.session_choices()
        self.assertEqual(len(choices), 4)
        by_session = {item["session_id"]: item for item in choices}
        self.assertEqual(by_session["sess-report-0412"]["requests"], 1)
        self.assertEqual(by_session["sess-research-0412"]["requests"], 4)
        self.assertGreater(by_session["sess-refactor-0412"]["requests"], 0)
        self.assertEqual(choices[0]["last_at"] >= choices[-1]["last_at"], True)

        target = "sess-research-0412"
        expected = floating_view(load_floating_snapshot(self.config, session_id=target))
        try:
            window = FloatingWindow(FloatingModel(self.config), interval_seconds=10.0, auto_start=False)
        except FloatingWindowUnavailable as exc:
            self.skipTest(f"desktop Tk unavailable: {exc}")
        try:
            window.root.withdraw()
            window.start()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and window.vars["cost"].get() == "—":
                window.root.update()
                time.sleep(0.01)
            self.assertTrue(window.vars["cost_label"].get().endswith("全部记录"))

            window.select_session(target)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not (
                window.model.session_id == target
                and window.vars["cost_label"].get() == expected["cost_label"]
                and window.vars["cost"].get() == expected["cost"]
            ):
                window.root.update()
                time.sleep(0.01)
            self.assertEqual(window.model.session_id, target)
            self.assertEqual(window.vars["cost_label"].get(), expected["cost_label"])
            self.assertIn("sess-research-0412", window.vars["cost_label"].get())
            self.assertEqual(window.vars["cost"].get(), expected["cost"])
            # A direct subprocess-style refresh uses the chosen session filter.
            self.assertEqual(window.model.refresh().requests, 4)
            saved = json.loads((self.root / "hud-launch.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["session_id"], target)
            self.assertEqual(saved["db"], str(self.db_path.resolve()))
            self.assertEqual(saved["prices"], str(PRICES_PATH.resolve()))

            window.select_session(None)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not (
                window.model.session_id is None
                and window.vars["cost_label"].get().endswith("全部记录")
                and window.vars["cost"].get() == "$0.0267"
            ):
                window.root.update()
                time.sleep(0.01)
            self.assertIsNone(window.model.session_id)
            self.assertEqual(window.vars["cost"].get(), "$0.0267")
            self.assertEqual(
                json.loads((self.root / "hud-launch.json").read_text(encoding="utf-8"))["session_id"], ""
            )
            # Let forced refreshes finish before temp-dir cleanup on Windows.
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and window._refreshing:
                window.root.update()
                time.sleep(0.01)
        finally:
            window.close()
            time.sleep(0.1)

    def test_session_titles_drive_picker_and_hud_scope_label(self) -> None:
        target = "sess-research-0412"
        title = "研究成本趋势"
        self.db.set_session_titles({target: title, "sess-refactor-0412": "重构方案"})
        self.assertEqual(self.db.get_session_titles()[target], title)
        model = FloatingModel(self.config, session_id=target)
        choices = model.session_choices()
        by_session = {item["session_id"]: item for item in choices}
        self.assertEqual(by_session[target]["title"], title)
        snapshot = model.refresh()
        self.assertEqual(snapshot.session_title, title)
        view = floating_view(snapshot)
        self.assertIn(title, view["cost_label"])
        self.assertNotIn("sess-research-0412", view["cost_label"])
        label = _session_menu_label(by_session[target], target, "USD")
        self.assertIn("● " + title, label)
        self.assertIn("4 次", label)
        self.assertNotIn("sess-research-0412", label)
        fallback = _session_menu_label(
            {"session_id": "sess-report-0412", "requests": 1, "estimated_cost": 0.01}, None, "USD"
        )
        self.assertIn("sess-report-0412", fallback)
        self.assertIn("标题", floating_scope_label("s1", session_title="标题"))

    def test_minimize_docks_to_corner_and_hover_expands_compact_bar(self) -> None:
        try:
            window = FloatingWindow(FloatingModel(self.config), interval_seconds=10.0, auto_start=False)
        except FloatingWindowUnavailable as exc:
            self.skipTest(f"desktop Tk unavailable: {exc}")
        try:
            window.root.withdraw()
            window.start()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and window.vars["cost"].get() == "—":
                window.root.update()
                time.sleep(0.01)
            # The visible full HUD has a minimize button next to refresh.
            self.assertEqual(window.minimize_button.cget("text"), "–")

            window.minimize_hud()
            self.assertTrue(window.minimized)
            self.assertEqual(window.outer.winfo_manager(), "")
            self.assertEqual(window.mini_pill.winfo_manager(), "pack")
            self.assertEqual(window.mini_bar.winfo_manager(), "")
            self.assertEqual(window.mini_vars["cost"].get(), "$0.03")
            self.assertIn("11 次", window.mini_vars["summary"].get())
            left, top, right, bottom = window._work_area()
            self.assertGreaterEqual(window._pos_x, left)
            self.assertLessEqual(window._pos_x, right)
            self.assertGreaterEqual(window._pos_y, top)
            self.assertLessEqual(window._pos_y, bottom)
            self.assertIn(window._dock_corner[0], {"w", "e"})
            self.assertIn(window._dock_corner[1], {"n", "s"})

            window._cancel_mini_poll()
            probe_x = int(window._pos_x) + 1
            probe_y = int(window._pos_y) + 1
            with mock.patch.object(window.root, "winfo_pointerxy", return_value=(probe_x, probe_y)), \
                    mock.patch.object(window.root, "winfo_rootx", return_value=int(window._pos_x)), \
                    mock.patch.object(window.root, "winfo_rooty", return_value=int(window._pos_y)), \
                    mock.patch.object(window.root, "winfo_width", return_value=100), \
                    mock.patch.object(window.root, "winfo_height", return_value=30):
                window._poll_mini_hover()
            self.assertTrue(window._hover_expanded)
            self.assertEqual(window.mini_bar.winfo_manager(), "pack")
            self.assertEqual(window.mini_pill.winfo_manager(), "")

            window._cancel_mini_poll()
            with mock.patch.object(window.root, "winfo_pointerxy", return_value=(-9999, -9999)):
                window._poll_mini_hover()
            self.assertFalse(window._hover_expanded)
            self.assertEqual(window.mini_pill.winfo_manager(), "pack")

            window.restore_hud()
            self.assertFalse(window.minimized)
            self.assertEqual(window.outer.winfo_manager(), "pack")
            self.assertEqual(window.mini_pill.winfo_manager(), "")
            self.assertEqual(window.mini_bar.winfo_manager(), "")
            self.assertEqual(window.vars["cost"].get(), "$0.0267")
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and window._refreshing:
                window.root.update()
                time.sleep(0.01)
        finally:
            window.close()
            time.sleep(0.1)

    def test_dashboard_toggle_opens_overview_window_and_browser_dashboard(self) -> None:
        import urllib.error
        import urllib.request

        try:
            window = FloatingWindow(
                FloatingModel(self.config, session_id="sess-refactor-0412"),
                interval_seconds=10.0,
                auto_start=False,
            )
        except FloatingWindowUnavailable as exc:
            self.skipTest(f"desktop Tk unavailable: {exc}")
        try:
            window.root.withdraw()
            window.toggle_dashboard()
            window.root.update()
            self.assertTrue(window._dashboard_on)
            self.assertIsNotNone(window._overview_window)
            self.assertIsNotNone(window._overview_tree)
            tree = window._overview_tree
            rows = tree.get_children()
            report = window.model.overview_report()
            self.assertIsNotNone(report)
            self.assertEqual(len(rows), len(report["sessions"]))
            self.assertGreater(len(rows), 1)
            self.assertEqual(report["totals"]["requests"], 11)
            self.assertIsNone(report["filters"]["session_id"])
            self.assertEqual(
                sum(int(str(tree.item(row, "values")[2]).replace(",", "")) for row in rows),
                11,
            )
            with mock.patch.object(window, "_open_dashboard_url", return_value=True) as open_url:
                window._open_browser_dashboard()
                self.assertIsNotNone(window._dashboard_server)
                url = window._dashboard_url
                self.assertRegex(url, r"^http://127\.0\.0\.1:\d+/$")
                open_url.assert_called_once_with(url)
                with urllib.request.urlopen(url + "api/report", timeout=10) as response:
                    report = json.load(response)
                self.assertEqual(report["totals"]["requests"], 11)
                self.assertIsNone(report["filters"]["session_id"])
            window.toggle_dashboard()
            window.root.update()
            self.assertFalse(window._dashboard_on)
            self.assertIsNone(window._overview_window)
            self.assertIsNone(window._dashboard_server)
            with self.assertRaises((urllib.error.URLError, OSError)):
                urllib.request.urlopen(url + "api/health", timeout=3)
        finally:
            window.close()
            time.sleep(0.1)


if __name__ == "__main__":
    unittest.main()
