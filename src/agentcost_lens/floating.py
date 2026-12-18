"""Always-on-top desktop HUD for AgentCost Lens.

The widget is intentionally implemented with the standard-library Tkinter
toolkit (no Electron, no CDN, no network). It reads the same local SQLite
database as the CLI/Dashboard and polls it every 10 seconds by default. Data
loading runs on a small background thread so a slow disk never freezes the UI.
"""

from __future__ import annotations

import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from .budget import budget_alert_message, parse_budget_limit
from .config import LensConfig
from .db import Database
from .models import now_iso
from .pricing import PriceTable
from .reports import build_report
from .tokens import get_tokenizer

DEFAULT_REFRESH_INTERVAL_SECONDS = 10.0
MIN_REFRESH_INTERVAL_SECONDS = 0.5
MAX_REFRESH_INTERVAL_SECONDS = 86_400.0

VIEW_KEYS = (
    "badge",
    "cost_label",
    "cost",
    "cost_sub",
    "budget",
    "savings",
    "cache_value",
    "cache_sub",
    "schema_value",
    "schema_sub",
    "retry_value",
    "retry_sub",
    "plugin_value",
    "plugin_sub",
    "footer_ok",
    "footer_right",
)


class FloatingWindowUnavailable(ValueError):
    """Raised when no usable desktop/Tk environment is available."""


def validate_refresh_interval(seconds: Any) -> float:
    if isinstance(seconds, bool):
        raise ValueError("悬浮窗刷新间隔必须是数字（秒）")
    try:
        value = float(seconds)
    except (TypeError, ValueError) as exc:
        raise ValueError("悬浮窗刷新间隔必须是数字（秒）") from exc
    if not math.isfinite(value) or value < MIN_REFRESH_INTERVAL_SECONDS or value > MAX_REFRESH_INTERVAL_SECONDS:
        raise ValueError(
            f"悬浮窗刷新间隔必须在 {MIN_REFRESH_INTERVAL_SECONDS:g} 到 "
            f"{MAX_REFRESH_INTERVAL_SECONDS:g} 秒之间"
        )
    return value


def _format_interval(seconds: float) -> str:
    value = float(seconds)
    if value == int(value):
        return str(int(value))
    return f"{value:g}"


def _format_int(value: Any) -> str:
    return f"{int(value or 0):,}"


def _format_pct(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value) * 100:.1f}%"


def format_cost(value: Any, currency: str = "USD") -> str:
    if value is None:
        return "—"
    number = float(value)
    if not math.isfinite(number):
        return "—"
    if str(currency).upper() == "USD":
        if abs(number) >= 1:
            return f"${number:,.2f}"
        if abs(number) >= 0.01:
            return f"${number:,.4f}"
        if abs(number) >= 0.000001:
            return f"${number:.6f}"
        return f"${number:.8f}"
    if str(currency).upper() in {"CNY", "RMB"}:
        return f"¥{number:,.2f}"
    return f"{number:,.2f} {currency}"


def _compact_cost(value: Any, currency: str = "USD") -> str:
    """Short cost for the docked minimized pill."""

    if value is None:
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(number):
        return "—"
    code = str(currency).upper()
    if code == "USD":
        return f"${number:,.2f}" if abs(number) >= 0.01 else f"${number:.4f}"
    if code in {"CNY", "RMB"}:
        return f"¥{number:,.2f}"
    return f"{number:,.2f} {currency}"


def _shorten(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    return text[: max(limit - 1, 0)] + "…"


def _session_menu_label(item: Mapping[str, Any], current: str | None, currency: str) -> str:
    """Menu label: workspace title first, opaque session id only as fallback."""

    sid = str(item.get("session_id") or "")
    title = str(item.get("title") or "").strip()
    name = _shorten(title, 30) if title else _shorten(sid, 30)
    label = ("● " if sid == current else "　 ") + name
    label += f"  ·  {int(item.get('requests') or 0)} 次"
    cost = item.get("estimated_cost")
    if cost is not None:
        label += " · " + format_cost(cost, currency)
    if int(item.get("unpriced_requests") or 0) > 0:
        label += " · 部分未定价"
    return label


def floating_scope_label(
    session_id: str | None = None,
    task_id: str | None = None,
    model: str | None = None,
    session_title: str | None = None,
) -> str:
    parts: list[str] = []
    if session_id:
        title = (session_title or "").strip()
        parts.append("会话 " + (_shorten(title, 24) if title else _shorten(session_id, 18)))
    if task_id:
        parts.append("任务 " + _shorten(task_id, 14))
    if model:
        parts.append("模型 " + _shorten(model, 18))
    return _shorten(" · ".join(parts), 46) if parts else "全部记录"


@dataclass(frozen=True, slots=True)
class FloatingSnapshot:
    """Small immutable projection of a full local report for the HUD."""

    requests: int = 0
    priced_requests: int = 0
    unpriced_requests: int = 0
    estimated_usage_requests: int = 0
    estimated_cost: float = 0.0
    currency: str = "USD"
    cache_read_tokens: int = 0
    cache_read_share: float | None = None
    cache_hit_rate: float | None = None
    tool_schema_tokens: int = 0
    tool_schema_token_share: float | None = None
    unused_tool_schema_tokens: int = 0
    unused_schema_token_share: float | None = None
    context_total: int = 0
    context_waste_rate: float | None = None
    unused_schema_cost_estimate: float | None = None
    unused_schema_cost_cache_adjusted: float | None = None
    retry_loop_requests: int = 0
    retry_requests: int = 0
    loop_requests: int = 0
    retry_loop_cost: float = 0.0
    retry_loop_cost_share: float | None = None
    priced_retry_loop_requests: int = 0
    plugin_overhead_tokens: float = 0.0
    plugin_overhead_latency_ms: float = 0.0
    plugin_overhead_gpu_seconds: float = 0.0
    plugin_storage_mb: float = 0.0
    dropped_events: int = 0
    degraded: bool = False
    degrade_reason: str | None = None
    capture_enabled: bool = True
    generated_at: str = ""
    session_id: str | None = None
    session_title: str | None = None
    task_id: str | None = None
    model: str | None = None
    subagent_session_count: int = 0
    subagent_estimated_cost: float = 0.0
    lead_estimated_cost: float | None = None
    budget: dict[str, Any] = field(default_factory=dict)
    tools: tuple[dict[str, Any], ...] = ()

    @classmethod
    def from_report(cls, report: Mapping[str, Any]) -> "FloatingSnapshot":
        totals = report.get("totals", {}) or {}
        monitor = report.get("self_monitor", {}) or {}
        filters = report.get("filters", {}) or {}
        scope = report.get("session_scope", {}) or {}
        budget = report.get("budget", {}) or {}
        tools = report.get("tools", []) or []

        def opt_float(value: Any) -> float | None:
            return None if value is None else float(value)

        return cls(
            requests=int(totals.get("requests", 0) or 0),
            priced_requests=int(totals.get("priced_requests", 0) or 0),
            unpriced_requests=int(totals.get("unpriced_requests", 0) or 0),
            estimated_usage_requests=int(totals.get("estimated_usage_requests", 0) or 0),
            estimated_cost=float(totals.get("estimated_cost", 0.0) or 0.0),
            currency=str(report.get("currency", "USD") or "USD"),
            cache_read_tokens=int(totals.get("cache_read_tokens", 0) or 0),
            cache_read_share=opt_float(totals.get("cache_read_share")),
            cache_hit_rate=opt_float(totals.get("cache_hit_rate")),
            tool_schema_tokens=int(totals.get("tool_schema_tokens", 0) or 0),
            tool_schema_token_share=opt_float(totals.get("tool_schema_token_share")),
            unused_tool_schema_tokens=int(totals.get("unused_tool_schema_tokens", 0) or 0),
            unused_schema_token_share=opt_float(totals.get("unused_schema_token_share")),
            context_total=int(totals.get("context_total", 0) or 0),
            context_waste_rate=opt_float(totals.get("context_waste_rate")),
            unused_schema_cost_estimate=opt_float(totals.get("unused_schema_cost_estimate")),
            unused_schema_cost_cache_adjusted=opt_float(totals.get("unused_schema_cost_cache_adjusted")),
            retry_loop_requests=int(totals.get("retry_loop_requests", 0) or 0),
            retry_requests=int(totals.get("retry_requests", 0) or 0),
            loop_requests=int(totals.get("loop_requests", 0) or 0),
            retry_loop_cost=float(totals.get("retry_loop_cost", 0.0) or 0.0),
            retry_loop_cost_share=opt_float(totals.get("retry_loop_cost_share")),
            priced_retry_loop_requests=int(totals.get("priced_retry_loop_requests", 0) or 0),
            plugin_overhead_tokens=float(monitor.get("plugin_overhead_tokens", 0.0) or 0.0),
            plugin_overhead_latency_ms=float(monitor.get("plugin_overhead_latency_ms", 0.0) or 0.0),
            plugin_overhead_gpu_seconds=float(monitor.get("plugin_overhead_gpu_seconds", 0.0) or 0.0),
            plugin_storage_mb=float(monitor.get("plugin_storage_mb", 0.0) or 0.0),
            dropped_events=int(monitor.get("dropped_events", 0) or 0),
            degraded=bool(monitor.get("degraded", False)),
            degrade_reason=monitor.get("degrade_reason"),
            capture_enabled=bool(monitor.get("capture_enabled", True)),
            generated_at=str(report.get("generated_at", "") or ""),
            session_id=filters.get("session_id"),
            task_id=filters.get("task_id"),
            model=filters.get("model"),
            subagent_session_count=int(scope.get("subagent_session_count", 0) or 0),
            subagent_estimated_cost=float(scope.get("subagent_estimated_cost", 0.0) or 0.0),
            lead_estimated_cost=opt_float(scope.get("lead_estimated_cost")) if scope else None,
            budget=dict(budget) if isinstance(budget, Mapping) else {},
            tools=tuple(dict(tool) for tool in tools[:20] if isinstance(tool, Mapping)),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def load_floating_snapshot(
    config: LensConfig,
    *,
    session_id: str | None = None,
    task_id: str | None = None,
    model: str | None = None,
    session_title: str | None = None,
) -> FloatingSnapshot:
    """Read fresh metadata from disk. Safe to call on every refresh tick."""

    prices = (
        PriceTable.from_toml(config.prices_path)
        if config.prices_path is not None
        else PriceTable(source="no-prices")
    )
    # The HUD is a pure reader. Never run schema/WAL initialization here: an
    # existing writer (proxy/import) could briefly hold a lock, and re-running
    # PRAGMA journal_mode/DDL every 10s would stall the refresh unnecessarily.
    db_path = Path(config.db_path)
    if not db_path.exists():
        return FloatingSnapshot(
            generated_at=now_iso(),
            currency=prices.currency,
            session_id=session_id,
            session_title=session_title,
            task_id=task_id,
            model=model,
        )
    db = Database(db_path, initialize=False)
    report = build_report(
        db,
        session_id=session_id,
        task_id=task_id,
        model=model,
        price_table=prices,
        tokenizer_name=get_tokenizer().name,
    )
    snapshot = FloatingSnapshot.from_report(report)
    return replace(snapshot, session_title=session_title) if session_title else snapshot


class FloatingModel:
    """Refreshable HUD data source. Every refresh re-opens DB and price table."""

    def __init__(
        self,
        config: LensConfig,
        *,
        session_id: str | None = None,
        task_id: str | None = None,
        model: str | None = None,
        loader: Callable[[], FloatingSnapshot] | None = None,
    ) -> None:
        self.config = config
        self.session_id = session_id
        self.task_id = task_id
        self.model = model
        self._loader = loader
        self.refresh_count = 0
        self.last_success: FloatingSnapshot | None = None
        self.last_error: str | None = None

    def refresh(self) -> FloatingSnapshot:
        self.refresh_count += 1
        try:
            if self._loader is not None:
                snapshot = self._loader()
            else:
                snapshot = load_floating_snapshot(
                    self.config,
                    session_id=self.session_id,
                    task_id=self.task_id,
                    model=self.model,
                    session_title=self.session_title(self.session_id) if self.session_id else None,
                )
        except Exception as exc:
            self.last_error = str(exc).strip() or type(exc).__name__
            raise
        self.last_success = snapshot
        self.last_error = None
        if self.session_id and not snapshot.session_title:
            title = self.session_title(self.session_id)
            if title:
                snapshot = replace(snapshot, session_title=title)
                self.last_success = snapshot
        return snapshot

    def session_title_map(self) -> dict[str, str]:
        db_path = Path(self.config.db_path)
        if not db_path.exists():
            return {}
        try:
            return Database(db_path, initialize=False).get_session_titles()
        except Exception:
            return {}

    def session_title(self, session_id: str | None) -> str | None:
        if not session_id:
            return None
        return self.session_title_map().get(session_id)

    def overview_report(self) -> dict[str, Any] | None:
        """Read an unfiltered report for the HUD's all-sessions overview window."""

        prices = (
            PriceTable.from_toml(self.config.prices_path)
            if self.config.prices_path is not None
            else PriceTable(source="no-prices")
        )
        db_path = Path(self.config.db_path)
        if not db_path.exists():
            return None
        db = Database(db_path, initialize=False)
        return build_report(
            db,
            price_table=prices,
            tokenizer_name=get_tokenizer().name,
        )

    def set_capture_enabled(self, enabled: bool) -> None:
        """Persist the live-capture master switch (runs on a UI worker thread)."""

        Database(self.config.db_path).set_capture_enabled(bool(enabled))

    def session_choices(self) -> list[dict[str, Any]]:
        """Read-only list of sessions for the HUD conversation picker."""

        db_path = Path(self.config.db_path)
        if not db_path.exists():
            return []
        try:
            return Database(db_path, initialize=False).get_session_choices()
        except Exception:
            return []

    def save_session_selection(self) -> None:
        """Remember the selected conversation for the desktop shortcut.

        ``session_id`` is the view filter; ``sync_session_id`` (written by the
        usage watcher) stays the live capture target so viewing history does not
        redirect ingestion.
        """

        try:
            db_path = Path(self.config.db_path).resolve()
            config_path = db_path.parent / "hud-launch.json"
            saved: dict[str, Any] = {}
            if config_path.is_file():
                try:
                    loaded = json.loads(config_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        saved = loaded
                except Exception:
                    saved = {}
            saved["db"] = str(db_path)
            saved["session_id"] = self.session_id or ""
            if self.config.prices_path:
                saved["prices"] = str(Path(self.config.prices_path).resolve())
            config_path.write_text(json.dumps(saved, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except Exception:
            pass

    def set_budget_limits(self, daily_limit: float | None, monthly_limit: float | None) -> None:
        Database(self.config.db_path).set_budget_limits(
            parse_budget_limit(daily_limit), parse_budget_limit(monthly_limit)
        )


def _local_time_text(iso_timestamp: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_timestamp.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%H:%M:%S")
    except (ValueError, TypeError):
        return "--:--:--"


def floating_view(
    snapshot: FloatingSnapshot,
    *,
    interval_seconds: float = DEFAULT_REFRESH_INTERVAL_SECONDS,
) -> dict[str, str]:
    """Pure formatting for all dynamic HUD strings (easy to unit test)."""

    interval = validate_refresh_interval(interval_seconds)
    interval_text = _format_interval(interval)
    currency = snapshot.currency
    scope = floating_scope_label(
        snapshot.session_id, snapshot.task_id, snapshot.model, session_title=snapshot.session_title
    )
    if snapshot.subagent_session_count > 0:
        scope += f" · 含 {snapshot.subagent_session_count} 子代理"
    view: dict[str, str] = {
        "badge": (
            "已暂停采集"
            if not snapshot.capture_enabled
            else ("已降级 · 纯规则" if snapshot.degraded else f"LIVE · {interval_text}s")
        ),
        "cost_label": f"估算费用 · {scope}",
        "cost_sub": "",
        "cost": "—",
        "budget": _budget_text(snapshot),
        "savings": "",
        "cache_value": "—",
        "cache_sub": "—",
        "schema_value": "—",
        "schema_sub": "—",
        "retry_value": "0 个请求",
        "retry_sub": "—",
        "plugin_value": "额外 API Token 0",
        "plugin_sub": (
            f"本地增强 {float(snapshot.plugin_overhead_tokens):,.0f} tok"
            f" · 阻塞 {float(snapshot.plugin_overhead_latency_ms):.3f} ms"
        ),
        "footer_ok": f"已更新 {_local_time_text(snapshot.generated_at)} · 每 {interval_text} 秒刷新",
        "footer_right": (
            f"GPU {float(snapshot.plugin_overhead_gpu_seconds):.3f}s"
            f" · {float(snapshot.plugin_storage_mb):.3f} MB"
        ),
    }
    if snapshot.requests == 0:
        view["cost_sub"] = "暂无请求 · 等待采集或导入"
        view["savings"] = "暂无数据 · 运行 demo 或开始采集后显示可节省项"
        view["retry_sub"] = "暂无数据"
        return view

    if snapshot.priced_requests > 0:
        view["cost"] = format_cost(snapshot.estimated_cost, currency)
        view["cost_sub"] = (
            f"已定价 {snapshot.priced_requests}/{snapshot.requests} 个请求 · 估算费用，不是账单"
            + (f" · {snapshot.estimated_usage_requests} 个估算" if snapshot.estimated_usage_requests else "")
        )
        if snapshot.subagent_session_count > 0:
            view["cost_sub"] += (
                f" · 含 {snapshot.subagent_session_count} 子代理 {format_cost(snapshot.subagent_estimated_cost, currency)}"
            )
    else:
        view["cost"] = "—"
        view["cost_sub"] = (
            f"未定价 {snapshot.unpriced_requests}/{snapshot.requests} 个请求 · 请在价格表配置单价"
        )

    has_context = snapshot.context_total > 0 or snapshot.tool_schema_tokens > 0
    if not has_context:
        view["savings"] = "未采集工具 Schema · 当前仅统计真实 usage"
    elif snapshot.unused_tool_schema_tokens <= 0:
        view["savings"] = "未发现未调用工具 Schema 浪费"
    elif snapshot.unused_schema_cost_estimate is not None:
        cache_adjusted = snapshot.unused_schema_cost_cache_adjusted
        if cache_adjusted is not None:
            ceiling_label = (
                "未计缓存上限"
                if snapshot.unused_schema_cost_estimate > snapshot.estimated_cost > 0
                else "可节省上限"
            )
            view["savings"] = (
                f"未用 Schema 参考可省 {format_cost(cache_adjusted, currency)}"
                f" · {ceiling_label} {format_cost(snapshot.unused_schema_cost_estimate, currency)}"
            )
        elif snapshot.unused_schema_cost_estimate > snapshot.estimated_cost > 0:
            view["savings"] = (
                f"未用 Schema 未计缓存理论上限 {format_cost(snapshot.unused_schema_cost_estimate, currency)}"
                f" · {_format_int(snapshot.unused_tool_schema_tokens)} Token"
            )
        else:
            view["savings"] = (
                f"未用 Schema 可节省上限 {format_cost(snapshot.unused_schema_cost_estimate, currency)}"
                f" · {_format_int(snapshot.unused_tool_schema_tokens)} Token"
            )
    else:
        view["savings"] = (
            f"未用 Schema {_format_int(snapshot.unused_tool_schema_tokens)} Token · 模型未定价"
        )

    view["cache_value"] = (
        f"{_format_pct(snapshot.cache_read_share)} / {_format_pct(snapshot.cache_hit_rate)}"
    )
    view["cache_sub"] = f"{_format_int(snapshot.cache_read_tokens)} 缓存读取 Token"
    view["schema_value"] = _format_pct(snapshot.tool_schema_token_share) if has_context else "—"
    if not has_context:
        view["schema_sub"] = "未采集上下文 · 仅 usage 用量"
    elif snapshot.unused_tool_schema_tokens > 0:
        view["schema_sub"] = (
            f"未用 {_format_int(snapshot.unused_tool_schema_tokens)} tok"
            f" · 占输入 {_format_pct(snapshot.context_waste_rate)}"
        )
    else:
        view["schema_sub"] = f"{_format_int(snapshot.tool_schema_tokens)} 注入 Token"

    if snapshot.retry_loop_requests == 0:
        view["retry_value"] = "0 个请求"
        view["retry_sub"] = "未命中重试/循环规则"
    else:
        if snapshot.priced_retry_loop_requests > 0:
            view["retry_value"] = format_cost(snapshot.retry_loop_cost, currency)
        else:
            view["retry_value"] = f"{snapshot.retry_loop_requests} 个请求"
        if snapshot.priced_retry_loop_requests > 0 and snapshot.retry_loop_cost_share is not None:
            view["retry_sub"] = (
                f"重试 {snapshot.retry_requests} · 循环 {snapshot.loop_requests}"
                f" · 占已定价费用 {_format_pct(snapshot.retry_loop_cost_share)}"
            )
        else:
            view["retry_sub"] = (
                f"重试 {snapshot.retry_requests} · 循环 {snapshot.loop_requests} · 费用未定价"
            )

    return view


def _budget_text(snapshot: FloatingSnapshot) -> str:
    budget = snapshot.budget or {}
    if not budget:
        return ""
    currency = snapshot.currency
    has_any_limit = any(budget.get(f"{period}_limit") is not None for period in ("daily", "monthly"))
    pieces: list[str] = []
    for period, label in (("daily", "今日"), ("monthly", "本月")):
        limit = budget.get(f"{period}_limit")
        spent = float(budget.get(f"{period}_spent", 0.0) or 0.0)
        ratio = budget.get(f"{period}_ratio")
        state = str(budget.get(f"{period}_state", "unset"))
        if limit is not None:
            if state == "over":
                pieces.append(f"{label}预算超支 {_compact_cost(max(0.0, spent - float(limit)), currency)}")
            elif state == "warning":
                pieces.append(f"{label}预算已用 {_format_pct(ratio)}")
            else:
                pieces.append(
                    f"{label} {_compact_cost(spent, currency)}/{_compact_cost(limit, currency)}（{_format_pct(ratio)}）"
                )
        elif not has_any_limit:
            pieces.append(f"{label} {_compact_cost(spent, currency)}")
    text = " · ".join(pieces)
    if str(budget.get("state")) in {"warning", "over"}:
        return "⚠ " + text + " · 点此调整"
    if not has_any_limit:
        return "预算未设置 · " + text + " · 点此设置"
    return "预算 " + text + " · 点此设置"


def _enable_windows_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


class FloatingWindow:
    """Borderless, always-on-top Tkinter HUD."""

    BG = "#0f241c"
    CELL_BG = "#17382b"
    CELL_BORDER = "#294b3b"
    BORDER = "#365b49"
    SAVE_BG = "#1d4534"
    INK = "#f3f7ec"
    MUTED = "#a7bdb0"
    LIME = "#bde65d"
    AMBER = "#f0b661"
    GREEN = "#8ada9c"
    RED = "#ef9583"
    WIDTH_PX = 432

    def __init__(
        self,
        model: FloatingModel,
        *,
        interval_seconds: float = DEFAULT_REFRESH_INTERVAL_SECONDS,
        auto_start: bool = True,
    ) -> None:
        import tkinter as tk
        from tkinter import font as tkfont

        self.tk = tk
        self.tkfont = tkfont
        self.model = model
        self.interval_seconds = validate_refresh_interval(interval_seconds)
        self.interval_ms = max(1, int(round(self.interval_seconds * 1000)))
        self._queue: "queue.Queue[tuple[Any, ...]]" = queue.Queue()
        self._closed = False
        self._refreshing = False
        self._generation = 0
        self._capture_enabled = True
        self._capture_revision = 0
        self._toggle_busy = False
        self._dashboard_on = False
        self._dashboard_server: Any | None = None
        self._dashboard_url: str | None = None
        self._overview_window: Any | None = None
        self._overview_tree: Any | None = None
        self._overview_kpi_vars: dict[str, Any] = {}
        self._overview_updated_var: Any | None = None
        self._overview_browser_var: Any | None = None
        self._timer_id: str | None = None
        self._poll_id: str | None = None
        self._drag_offset: tuple[int, int] | None = None
        self._pos_x = 0
        self._pos_y = 0
        self._positioned = False
        self._has_snapshot = False
        self._last_snapshot: FloatingSnapshot | None = None
        self._session_menu: Any | None = None
        self.minimized = False
        self._hover_expanded = False
        self._dock_corner = ("e", "n")
        self._mini_poll_id: str | None = None
        self._view = floating_view(FloatingSnapshot(), interval_seconds=self.interval_seconds)
        self._fatal_error: str | None = None
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            raise FloatingWindowUnavailable(f"无法创建桌面悬浮窗（需要可用的图形桌面）: {exc}") from exc
        self.root.withdraw()
        self.vars = {key: tk.StringVar(master=self.root, value=self._view.get(key, "")) for key in VIEW_KEYS}
        self.mini_vars = {
            "cost": tk.StringVar(master=self.root, value="—"),
            "summary": tk.StringVar(master=self.root, value="暂无数据"),
        }
        self.root.title("AgentCost Lens")
        self.root.overrideredirect(True)
        try:
            self.root.attributes("-topmost", True)
        except tk.TclError:
            pass
        try:
            self.root.attributes("-alpha", 0.975)
        except tk.TclError:
            pass
        self.root.configure(bg=self.BG)
        self.scale = max(1.0, float(self.root.tk.call("tk", "scaling")) / (96.0 / 72.0))
        self._build_fonts()
        self._build_ui()
        self._fit_height()
        self.root.deiconify()
        self.root.bind("<Escape>", self._on_escape)
        if auto_start:
            self.start()

    # -- construction helpers ---------------------------------------------
    def _px(self, value: float) -> int:
        return max(1, int(round(value * self.scale)))

    def _pick_family(self, candidates: tuple[str, ...], fallback: str) -> str:
        try:
            available = set(self.tkfont.families(self.root))
        except Exception:
            available = set()
        for family in candidates:
            if family in available:
                return family
        try:
            return str(self.tkfont.nametofont("TkDefaultFont").actual("family"))
        except Exception:
            pass
        return fallback

    def _build_fonts(self) -> None:
        sans = self._pick_family(
            ("Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", "WenQuanYi Micro Hei", "Segoe UI"),
            "TkDefaultFont",
        )
        self.fonts = {
            "title": self.tkfont.Font(self.root, family=sans, size=10, weight="bold"),
            "badge": self.tkfont.Font(self.root, family=sans, size=8, weight="bold"),
            "button": self.tkfont.Font(self.root, family=sans, size=8, weight="bold"),
            "label": self.tkfont.Font(self.root, family=sans, size=8),
            "small": self.tkfont.Font(self.root, family=sans, size=8),
            "cost": self.tkfont.Font(self.root, family=sans, size=26, weight="bold"),
            "savings": self.tkfont.Font(self.root, family=sans, size=9, weight="bold"),
            "value": self.tkfont.Font(self.root, family=sans, size=12, weight="bold"),
            "tiny": self.tkfont.Font(self.root, family=sans, size=7),
        }

    def _build_ui(self) -> None:
        tk = self.tk
        px = self._px
        outer = tk.Frame(
            self.root,
            bg=self.BG,
            highlightthickness=px(1),
            highlightbackground=self.BORDER,
            bd=0,
        )
        self.outer = outer
        outer.pack(fill="both", expand=True)

        header = tk.Frame(outer, bg=self.BG)
        header.pack(fill="x", padx=px(13), pady=(px(9), px(4)))
        logo = tk.Canvas(
            header, width=px(25), height=px(25), bg=self.BG, highlightthickness=0, bd=0
        )
        logo.create_oval(px(1), px(1), px(24), px(24), fill=self.LIME, outline="")
        logo.create_oval(px(6), px(6), px(17), px(17), outline=self.BG, width=px(1.7))
        logo.create_line(px(15), px(15), px(21), px(21), fill=self.BG, width=px(2), capstyle="round")
        logo.pack(side="left", padx=(0, px(6)))
        title = tk.Label(
            header, text="AgentCost Lens", bg=self.BG, fg=self.INK, font=self.fonts["title"], bd=0
        )
        title.pack(side="left")
        self.badge_label = tk.Label(
            header,
            textvariable=self.vars["badge"],
            bg="#1d4433",
            fg=self.LIME,
            font=self.fonts["badge"],
            padx=px(6),
            pady=px(2),
            bd=0,
        )
        self.badge_label.pack(side="left", padx=(px(8), 0))
        self.toggle_label = tk.Label(
            header,
            text="采集",
            bg=self.BG,
            fg=self.MUTED,
            font=self.fonts["label"],
            cursor="hand2",
        )
        self.toggle_label.pack(side="left", padx=(px(8), px(3)))
        self.toggle_canvas = tk.Canvas(
            header,
            width=px(36),
            height=px(20),
            bg=self.BG,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._toggle_track = self.toggle_canvas.create_line(
            px(10), px(10), px(26), px(10), width=px(18), fill="#3a5147", capstyle="round"
        )
        self._toggle_knob = self.toggle_canvas.create_oval(
            px(3), px(3), px(17), px(17), fill=self.INK, outline=""
        )
        self.toggle_canvas.pack(side="left")
        for widget in (self.toggle_canvas, self.toggle_label):
            widget.bind("<Button-1>", self._on_toggle_clicked)
            widget.bind("<Enter>", self._on_toggle_hover_in)
            widget.bind("<Leave>", self._on_toggle_hover_out)
        self.close_button = self._make_button(header, "×", self.close, close=True)
        self.close_button.pack(side="right", padx=(px(3), 0))
        self.refresh_button = self._make_button(header, "刷新", self.request_refresh)
        self.refresh_button.pack(side="right")
        self.minimize_button = self._make_button(header, "–", self.minimize_hud)
        self.minimize_button.pack(side="right", padx=(0, px(2)))
        for widget in (header, logo, title, self.badge_label):
            self._bind_drag(widget)
        self._draw_toggle()

        body = tk.Frame(outer, bg=self.BG)
        body.pack(fill="both", expand=True, padx=px(13), pady=(0, px(9)))

        cost_block = tk.Frame(body, bg=self.BG)
        cost_block.pack(fill="x")
        cost_row = tk.Frame(cost_block, bg=self.BG)
        cost_row.pack(fill="x")
        tk.Label(
            cost_row,
            textvariable=self.vars["cost_label"],
            bg=self.BG,
            fg=self.MUTED,
            font=self.fonts["label"],
            anchor="w",
        ).pack(side="left")
        self.session_button = self._make_button(cost_row, "切换会话", self._open_session_menu)
        self.session_button.pack(side="right", padx=(px(6), 0))
        self.tool_button = self._make_button(cost_row, "工具榜", self._open_tool_leaderboard)
        self.tool_button.pack(side="right", padx=(px(6), 0))
        self.dashboard_canvas = tk.Canvas(
            cost_row,
            width=px(36),
            height=px(20),
            bg=self.BG,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._dashboard_track = self.dashboard_canvas.create_line(
            px(10), px(10), px(26), px(10), width=px(18), fill="#3a5147", capstyle="round"
        )
        self._dashboard_knob = self.dashboard_canvas.create_oval(
            px(3), px(3), px(17), px(17), fill=self.INK, outline=""
        )
        self.dashboard_canvas.pack(side="right")
        self.dashboard_label = tk.Label(
            cost_row,
            text="总览",
            bg=self.BG,
            fg=self.MUTED,
            font=self.fonts["label"],
            cursor="hand2",
            bd=0,
        )
        self.dashboard_label.pack(side="right", padx=(px(6), px(3)))
        for widget in (self.dashboard_canvas, self.dashboard_label):
            widget.bind("<Button-1>", self._on_dashboard_clicked)
            widget.bind("<Enter>", self._on_dashboard_hover_in)
            widget.bind("<Leave>", self._on_dashboard_hover_out)
        self._draw_dashboard_toggle()
        self.cost_label = tk.Label(
            cost_block,
            textvariable=self.vars["cost"],
            bg=self.BG,
            fg=self.LIME,
            font=self.fonts["cost"],
            anchor="w",
            bd=0,
        )
        self.cost_label.pack(fill="x", pady=(px(1), 0))
        tk.Label(
            cost_block,
            textvariable=self.vars["cost_sub"],
            bg=self.BG,
            fg=self.MUTED,
            font=self.fonts["small"],
            anchor="w",
        ).pack(fill="x")
        self.budget_label = tk.Label(
            cost_block,
            textvariable=self.vars["budget"],
            bg=self.BG,
            fg=self.MUTED,
            font=self.fonts["small"],
            anchor="w",
            cursor="hand2",
        )
        self.budget_label.pack(fill="x", pady=(px(2), 0))
        self.budget_label.bind("<Button-1>", lambda _event: self._open_budget_dialog())

        savings = tk.Frame(
            body,
            bg=self.SAVE_BG,
            highlightthickness=px(1),
            highlightbackground="#365b47",
            bd=0,
        )
        savings.pack(fill="x", pady=(px(7), px(8)))
        tk.Label(
            savings,
            textvariable=self.vars["savings"],
            bg=self.SAVE_BG,
            fg=self.LIME,
            font=self.fonts["savings"],
            anchor="w",
            padx=px(8),
            pady=px(5),
        ).pack(fill="x")

        grid = tk.Frame(body, bg=self.BG)
        grid.pack(fill="x")
        grid.columnconfigure(0, weight=1, uniform="metric")
        grid.columnconfigure(1, weight=1, uniform="metric")
        self._build_metric_cell(
            grid, 0, 0, "缓存读取占比 / 命中率", "cache_value", "cache_sub", self.INK
        )
        self._build_metric_cell(
            grid, 0, 1, "工具 Schema 占比 / 未用", "schema_value", "schema_sub", self.INK
        )
        self._build_metric_cell(
            grid, 1, 0, "重试 / 循环成本", "retry_value", "retry_sub", self.AMBER
        )
        self._build_metric_cell(
            grid, 1, 1, "插件自身开销", "plugin_value", "plugin_sub", self.INK
        )

        footer = tk.Frame(body, bg=self.BG)
        footer.pack(fill="x", pady=(px(8), 0))
        self.status_dot = tk.Canvas(
            footer, width=px(9), height=px(9), bg=self.BG, highlightthickness=0, bd=0
        )
        self._dot = self.status_dot.create_oval(
            px(1), px(1), px(8), px(8), fill=self.GREEN, outline=""
        )
        self.status_dot.pack(side="left", padx=(px(1), px(4)))
        tk.Label(
            footer,
            textvariable=self.vars["footer_ok"],
            bg=self.BG,
            fg=self.MUTED,
            font=self.fonts["tiny"],
            anchor="w",
        ).pack(side="left")
        tk.Label(
            footer,
            textvariable=self.vars["footer_right"],
            bg=self.BG,
            fg=self.MUTED,
            font=self.fonts["tiny"],
            anchor="e",
        ).pack(side="right")
        self._build_mini_ui()

    def _build_mini_ui(self) -> None:
        """Two compact layouts: a tiny corner pill and its hover-expanded bar."""

        tk = self.tk
        px = self._px
        self.mini_pill = tk.Frame(
            self.root,
            bg=self.BG,
            highlightthickness=px(1),
            highlightbackground=self.BORDER,
            bd=0,
            cursor="hand2",
        )
        self._mini_pill_dot = tk.Canvas(
            self.mini_pill,
            width=px(9),
            height=px(9),
            bg=self.BG,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._mini_pill_dot_item = self._mini_pill_dot.create_oval(
            px(1), px(1), px(8), px(8), fill=self.LIME, outline=""
        )
        self._mini_pill_dot.pack(side="left", padx=(px(8), px(5)), pady=px(6))
        pill_cost = tk.Label(
            self.mini_pill,
            textvariable=self.mini_vars["cost"],
            bg=self.BG,
            fg=self.LIME,
            font=self.fonts["value"],
            bd=0,
            cursor="hand2",
        )
        pill_cost.pack(side="left")
        pill_hint = tk.Label(
            self.mini_pill,
            text="▸",
            bg=self.BG,
            fg=self.MUTED,
            font=self.fonts["small"],
            bd=0,
            cursor="hand2",
        )
        pill_hint.pack(side="left", padx=(px(3), px(7)))
        for widget in (self.mini_pill, self._mini_pill_dot, pill_cost, pill_hint):
            widget.bind("<Button-1>", lambda _event: self.restore_hud())

        self.mini_bar = tk.Frame(
            self.root,
            bg=self.BG,
            highlightthickness=px(1),
            highlightbackground=self.BORDER,
            bd=0,
            cursor="hand2",
        )
        self._mini_bar_dot = tk.Canvas(
            self.mini_bar,
            width=px(9),
            height=px(9),
            bg=self.BG,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._mini_bar_dot_item = self._mini_bar_dot.create_oval(
            px(1), px(1), px(8), px(8), fill=self.LIME, outline=""
        )
        self._mini_bar_dot.pack(side="left", padx=(px(8), px(5)), pady=px(6))
        mini_brand = tk.Label(
            self.mini_bar,
            text="AgentCost Lens",
            bg=self.BG,
            fg=self.INK,
            font=self.fonts["badge"],
            bd=0,
            cursor="hand2",
        )
        mini_brand.pack(side="left", padx=(0, px(8)))
        bar_cost = tk.Label(
            self.mini_bar,
            textvariable=self.mini_vars["cost"],
            bg=self.BG,
            fg=self.LIME,
            font=self.fonts["value"],
            bd=0,
            cursor="hand2",
        )
        bar_cost.pack(side="left", padx=(0, px(10)))
        bar_summary = tk.Label(
            self.mini_bar,
            textvariable=self.mini_vars["summary"],
            bg=self.BG,
            fg=self.MUTED,
            font=self.fonts["small"],
            bd=0,
            cursor="hand2",
        )
        bar_summary.pack(side="left")
        bar_expand = tk.Label(
            self.mini_bar,
            text="展开 ▸",
            bg=self.BG,
            fg=self.MUTED,
            font=self.fonts["small"],
            bd=0,
            cursor="hand2",
        )
        bar_expand.pack(side="left", padx=(px(8), px(8)))
        for widget in (
            self.mini_bar,
            self._mini_bar_dot,
            mini_brand,
            bar_cost,
            bar_summary,
            bar_expand,
        ):
            widget.bind("<Button-1>", lambda _event: self.restore_hud())

    def _set_mini_dot(self, color: str) -> None:
        for canvas, item in (
            (getattr(self, "_mini_pill_dot", None), getattr(self, "_mini_pill_dot_item", None)),
            (getattr(self, "_mini_bar_dot", None), getattr(self, "_mini_bar_dot_item", None)),
        ):
            if canvas is None or item is None:
                continue
            try:
                canvas.itemconfigure(item, fill=color)
            except Exception:
                pass

    def _update_mini_view(self, snapshot: FloatingSnapshot) -> None:
        cost = _compact_cost(snapshot.estimated_cost, snapshot.currency) if snapshot.requests else "—"
        self.mini_vars["cost"].set(cost)
        if not snapshot.requests:
            self.mini_vars["summary"].set("暂无数据")
            return
        parts: list[str] = []
        if snapshot.cache_hit_rate is not None:
            parts.append(f"缓存 {_format_pct(snapshot.cache_hit_rate)}")
        if snapshot.context_total > 0 or snapshot.tool_schema_tokens > 0:
            parts.append(f"未用 {_format_pct(snapshot.context_waste_rate)}")
        parts.append(f"{snapshot.requests} 次")
        summary = " · ".join(parts)
        budget_state = (snapshot.budget or {}).get("state")
        if budget_state == "over":
            summary = "预算超支 · " + summary
        elif budget_state == "warning":
            summary = "预算提醒 · " + summary
        self.mini_vars["summary"].set(summary)

    def _make_button(self, parent: Any, text: str, command: Callable[[], None], *, close: bool = False) -> Any:
        tk = self.tk
        button = tk.Button(
            parent,
            text=text,
            command=command,
            bg=self.BG,
            fg=self.MUTED,
            activebackground="#5a3028" if close else "#1d4332",
            activeforeground="#ffe5dd" if close else self.INK,
            disabledforeground="#637a6d",
            relief="flat",
            bd=0,
            highlightthickness=0,
            padx=self._px(7),
            pady=self._px(2),
            font=self.fonts["button"],
            cursor="hand2",
            takefocus=0,
        )
        if close:
            button.bind("<Enter>", lambda _e: button.configure(bg="#5a3028", fg="#ffe5dd"))
            button.bind("<Leave>", lambda _e: button.configure(bg=self.BG, fg=self.MUTED))
        else:
            button.bind("<Enter>", lambda _e: button.configure(bg="#1d4332", fg=self.INK))
            button.bind("<Leave>", lambda _e: button.configure(bg=self.BG, fg=self.MUTED))
        return button

    def _build_metric_cell(
        self,
        grid: Any,
        row: int,
        column: int,
        caption: str,
        value_key: str,
        sub_key: str,
        value_color: str,
    ) -> None:
        tk = self.tk
        px = self._px
        cell = tk.Frame(
            grid,
            bg=self.CELL_BG,
            highlightthickness=px(1),
            highlightbackground=self.CELL_BORDER,
            bd=0,
        )
        left_gap = 0 if column == 0 else 5
        right_gap = 5 if column == 0 else 0
        top_gap = 0 if row == 0 else 5
        bottom_gap = 5 if row == 0 else 0
        cell.grid(
            row=row,
            column=column,
            sticky="nsew",
            padx=(px(left_gap), px(right_gap)),
            pady=(px(top_gap), px(bottom_gap)),
        )
        tk.Label(
            cell,
            text=caption,
            bg=self.CELL_BG,
            fg=self.MUTED,
            font=self.fonts["label"],
            anchor="w",
        ).pack(fill="x", padx=px(9), pady=(px(7), 0))
        tk.Label(
            cell,
            textvariable=self.vars[value_key],
            bg=self.CELL_BG,
            fg=value_color,
            font=self.fonts["value"],
            anchor="w",
        ).pack(fill="x", padx=px(9), pady=(px(1), 0))
        tk.Label(
            cell,
            textvariable=self.vars[sub_key],
            bg=self.CELL_BG,
            fg=self.MUTED,
            font=self.fonts["small"],
            anchor="w",
        ).pack(fill="x", padx=px(9), pady=(0, px(7)))

    # -- window placement / dragging --------------------------------------
    def _fit_height(self) -> None:
        if self._closed:
            return
        self.root.update_idletasks()
        if self.minimized:
            frame = self.mini_bar if self._hover_expanded else self.mini_pill
            width = max(1, frame.winfo_reqwidth())
            height = max(1, frame.winfo_reqheight())
            x, y = self._corner_xy(width, height, self._px(10))
            self._pos_x, self._pos_y = x, y
            self.root.geometry(f"{width}x{height}+{x}+{y}")
            return
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        width = max(self._px(self.WIDTH_PX), self.root.winfo_reqwidth())
        height = self.root.winfo_reqheight()
        if not self._positioned:
            self._pos_x = max(0, screen_w - width - self._px(22))
            self._pos_y = self._px(22)
            self._positioned = True
        self._pos_x = min(max(self._pos_x, 0), max(screen_w - width, 0))
        self._pos_y = min(max(self._pos_y, 0), max(screen_h - height, 0))
        self.root.geometry(f"{width}x{height}+{self._pos_x}+{self._pos_y}")

    def _work_area(self) -> tuple[int, int, int, int]:
        """Usable screen rectangle (excludes taskbar on Windows)."""

        try:
            if sys.platform == "win32":
                import ctypes
                from ctypes import wintypes

                rect = wintypes.RECT()
                # SPI_GETWORKAREA = 0x0030
                if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                    if rect.right > rect.left and rect.bottom > rect.top:
                        return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        except Exception:
            pass
        return 0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()

    def _nearest_corner(self) -> tuple[str, str]:
        left, top, right, bottom = self._work_area()
        center_x = self.root.winfo_rootx() + self.root.winfo_width() / 2.0
        center_y = self.root.winfo_rooty() + self.root.winfo_height() / 2.0
        horizontal = "w" if center_x < (left + right) / 2.0 else "e"
        vertical = "n" if center_y < (top + bottom) / 2.0 else "s"
        return horizontal, vertical

    def _corner_xy(self, width: int, height: int, margin: int) -> tuple[int, int]:
        left, top, right, bottom = self._work_area()
        horizontal, vertical = self._dock_corner
        x = left + margin if horizontal == "w" else right - width - margin
        y = top + margin if vertical == "n" else bottom - height - margin
        x = max(left, min(x, max(left, right - width)))
        y = max(top, min(y, max(top, bottom - height)))
        return int(x), int(y)

    # -- minimize / dock and hover-expand ---------------------------------
    def minimize_hud(self) -> None:
        if self._closed or self.minimized:
            return
        self._dock_corner = self._nearest_corner()
        self.minimized = True
        self._hover_expanded = False
        self.outer.pack_forget()
        self.mini_pill.pack(fill="both", expand=True)
        if self._last_snapshot is not None:
            self._update_mini_view(self._last_snapshot)
        self._fit_height()
        self._start_mini_poll()

    def restore_hud(self) -> None:
        if self._closed or not self.minimized:
            return
        self._cancel_mini_poll()
        self.minimized = False
        self._hover_expanded = False
        self.mini_pill.pack_forget()
        self.mini_bar.pack_forget()
        self.outer.pack(fill="both", expand=True)
        self.root.update_idletasks()
        width = max(self._px(self.WIDTH_PX), self.root.winfo_reqwidth())
        height = self.root.winfo_reqheight()
        self._pos_x, self._pos_y = self._corner_xy(width, height, self._px(16))
        self._positioned = True
        self._fit_height()

    def _set_mini_hover(self, expanded: bool) -> None:
        if self._closed or not self.minimized or expanded == self._hover_expanded:
            return
        self._hover_expanded = expanded
        if expanded:
            self.mini_pill.pack_forget()
            self.mini_bar.pack(fill="both", expand=True)
        else:
            self.mini_bar.pack_forget()
            self.mini_pill.pack(fill="both", expand=True)
        self._fit_height()

    def _start_mini_poll(self) -> None:
        self._cancel_mini_poll()
        try:
            self._mini_poll_id = self.root.after(150, self._poll_mini_hover)
        except Exception:
            self._mini_poll_id = None

    def _cancel_mini_poll(self) -> None:
        if self._mini_poll_id is not None:
            try:
                self.root.after_cancel(self._mini_poll_id)
            except Exception:
                pass
            self._mini_poll_id = None

    def _poll_mini_hover(self) -> None:
        self._mini_poll_id = None
        if self._closed or not self.minimized:
            return
        try:
            pointer_x, pointer_y = self.root.winfo_pointerxy()
            x, y = self.root.winfo_rootx(), self.root.winfo_rooty()
            inside = x <= pointer_x < x + self.root.winfo_width() and y <= pointer_y < y + self.root.winfo_height()
            if inside and not self._hover_expanded:
                self._set_mini_hover(True)
            elif not inside and self._hover_expanded:
                self._set_mini_hover(False)
        except Exception:
            pass
        if not self._closed and self.minimized:
            try:
                self._mini_poll_id = self.root.after(120, self._poll_mini_hover)
            except Exception:
                self._mini_poll_id = None

    def _bind_drag(self, widget: Any) -> None:
        widget.bind("<ButtonPress-1>", self._on_drag_start)
        widget.bind("<B1-Motion>", self._on_drag_motion)
        widget.bind("<ButtonRelease-1>", self._on_drag_end)

    def _on_drag_start(self, event: Any) -> None:
        self._drag_offset = (int(event.x_root) - self.root.winfo_x(), int(event.y_root) - self.root.winfo_y())

    def _on_drag_motion(self, event: Any) -> None:
        if self._drag_offset is None:
            return
        x = int(event.x_root) - self._drag_offset[0]
        y = int(event.y_root) - self._drag_offset[1]
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        width = self.root.winfo_width()
        height = self.root.winfo_height()
        self._pos_x = min(max(x, 0), max(screen_w - width, 0))
        self._pos_y = min(max(y, 0), max(screen_h - height, 0))
        self.root.geometry(f"+{self._pos_x}+{self._pos_y}")

    def _on_drag_end(self, _event: Any) -> None:
        self._drag_offset = None

    # -- capture master switch ---------------------------------------------
    def _draw_toggle(self) -> None:
        """Draw the small pill switch from the current capture state."""

        if not hasattr(self, "toggle_canvas"):
            return
        px = self._px
        if self._capture_enabled:
            track = "#7fb33d"
            x0, x1 = px(19), px(33)
        else:
            track = "#3a5147"
            x0, x1 = px(3), px(17)
        try:
            self.toggle_canvas.itemconfigure(self._toggle_track, fill=track)
            self.toggle_canvas.coords(self._toggle_knob, x0, px(3), x1, px(17))
        except Exception:
            pass

    def _on_toggle_hover_in(self, _event: Any) -> None:
        try:
            self.toggle_label.configure(fg=self.INK)
        except Exception:
            pass

    def _on_toggle_hover_out(self, _event: Any) -> None:
        try:
            self.toggle_label.configure(fg=self.MUTED)
        except Exception:
            pass

    def _on_toggle_clicked(self, _event: Any) -> None:
        self.toggle_capture()

    def toggle_capture(self) -> None:
        """Request the opposite live-capture state; persistence runs off the UI thread."""

        if self._closed or self._toggle_busy:
            return
        target = not self._capture_enabled
        self._toggle_busy = True
        worker = threading.Thread(
            target=self._toggle_worker,
            args=(target,),
            name="agentcost-lens-floating-switch",
            daemon=True,
        )
        worker.start()

    def _toggle_worker(self, target: bool) -> None:
        try:
            self.model.set_capture_enabled(bool(target))
        except Exception as exc:
            message = str(exc).strip() or type(exc).__name__
            self._queue.put(("toggle", target, message))
        else:
            self._queue.put(("toggle", target, None))

    def _handle_toggle_result(self, target: bool | None, error: str | None) -> None:
        if self._closed:
            return
        self._toggle_busy = False
        if error is not None or target is None:
            self._show_error("开关切换失败：" + (error or "未知错误"), prefix="")
            return
        self._capture_enabled = bool(target)
        self._capture_revision += 1
        self._draw_toggle()
        if self._has_snapshot and self._last_snapshot is not None:
            self._last_snapshot = replace(self._last_snapshot, capture_enabled=self._capture_enabled)
            self._view = floating_view(self._last_snapshot, interval_seconds=self.interval_seconds)
            self._set_view(self._view)
            degraded = bool(self._last_snapshot.degraded)
            self._set_dot(self.AMBER if (self._capture_enabled is False or degraded) else self.GREEN)
            self._update_mini_view(self._last_snapshot)
            self._set_mini_dot(self.AMBER if (self._capture_enabled is False or degraded) else self.GREEN)
            self._style_budget(self._last_snapshot)
            self._set_badge_mode(degraded=degraded)
            self._fit_height()
        else:
            self._set_badge_mode(degraded=False)
        # Pull fresh history immediately when idle; if a refresh was already in
        # flight, its result is reconciled with the new capture revision.
        if not self._refreshing:
            self.request_refresh()

    # -- overview dashboard switch -------------------------------------------
    def _draw_dashboard_toggle(self) -> None:
        if not hasattr(self, "dashboard_canvas"):
            return
        px = self._px
        if self._dashboard_on:
            track = "#7fb33d"
            x0, x1 = px(19), px(33)
        else:
            track = "#3a5147"
            x0, x1 = px(3), px(17)
        try:
            self.dashboard_canvas.itemconfigure(self._dashboard_track, fill=track)
            self.dashboard_canvas.coords(self._dashboard_knob, x0, px(3), x1, px(17))
        except Exception:
            pass

    def _on_dashboard_hover_in(self, _event: Any) -> None:
        try:
            self.dashboard_label.configure(fg=self.INK)
        except Exception:
            pass

    def _on_dashboard_hover_out(self, _event: Any) -> None:
        try:
            self.dashboard_label.configure(fg=self.MUTED)
        except Exception:
            pass

    def _on_dashboard_clicked(self, _event: Any) -> None:
        self.toggle_dashboard()

    def toggle_dashboard(self) -> None:
        """Show/hide the built-in all-sessions overview window."""

        if self._closed:
            return
        if self._dashboard_on:
            self._close_overview_window()
            self.vars["footer_ok"].set("总览已关闭")
            self._fit_height()
        else:
            self._open_overview_window()

    def _open_overview_window(self) -> None:
        existing = self._overview_window
        if existing is not None:
            try:
                existing.deiconify()
                existing.lift()
                existing.focus_force()
                return
            except Exception:
                self._overview_window = None
        if self._closed:
            return
        tk = self.tk
        px = self._px
        top = tk.Toplevel(self.root)
        self._overview_window = top
        top.title("AgentCost Lens · 总数据总览")
        top.configure(bg=self.BG)
        try:
            top.attributes("-topmost", True)
        except Exception:
            pass
        top.protocol("WM_DELETE_WINDOW", self._close_overview_window)
        top.bind("<Escape>", lambda _event: self._close_overview_window())
        frame = tk.Frame(top, bg=self.BG, padx=px(14), pady=px(12))
        frame.pack(fill="both", expand=True)
        tk.Label(
            frame,
            text="总数据总览 · 所有会话",
            bg=self.BG,
            fg=self.INK,
            font=self.fonts["title"],
            anchor="w",
        ).pack(fill="x")
        tk.Label(
            frame,
            text="汇总该数据库全部记录，不受 HUD 当前会话 / 任务 / 模型筛选影响 · 本地估算，不是账单。",
            bg=self.BG,
            fg=self.MUTED,
            font=self.fonts["small"],
            anchor="w",
            justify="left",
            wraplength=px(850),
        ).pack(fill="x", pady=(px(3), px(8)))
        kpi_row = tk.Frame(frame, bg=self.BG)
        kpi_row.pack(fill="x", pady=(0, px(8)))
        self._overview_kpi_vars = {}
        for index, (key, title) in enumerate(
            (("cost", "估算费用"), ("cache", "缓存命中率"), ("schema", "工具 Schema 占比"), ("waste", "上下文浪费率"))
        ):
            card = tk.Frame(
                kpi_row,
                bg=self.CELL_BG,
                highlightbackground=self.CELL_BORDER,
                highlightthickness=px(1),
                bd=0,
            )
            card.pack(side="left", fill="both", expand=True, padx=(0 if index == 0 else px(8), 0))
            tk.Label(
                card,
                text=title,
                bg=self.CELL_BG,
                fg=self.MUTED,
                font=self.fonts["small"],
                anchor="w",
            ).pack(fill="x", padx=px(10), pady=(px(7), 0))
            value_var = tk.StringVar(master=top, value="—")
            sub_var = tk.StringVar(master=top, value="")
            self._overview_kpi_vars[f"{key}_value"] = value_var
            self._overview_kpi_vars[f"{key}_sub"] = sub_var
            tk.Label(
                card,
                textvariable=value_var,
                bg=self.CELL_BG,
                fg=self.LIME if key == "cost" else self.INK,
                font=self.fonts["value"],
                anchor="w",
            ).pack(fill="x", padx=px(10))
            tk.Label(
                card,
                textvariable=sub_var,
                bg=self.CELL_BG,
                fg=self.MUTED,
                font=self.fonts["small"],
                anchor="w",
                justify="left",
                wraplength=px(170),
            ).pack(fill="x", padx=px(10), pady=(0, px(7)))
        table_frame = tk.Frame(frame, bg=self.BG)
        table_frame.pack(fill="both", expand=True)
        from tkinter import ttk

        style = ttk.Style(top)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(
            "Overview.Treeview",
            background=self.BG,
            fieldbackground=self.BG,
            foreground=self.INK,
            borderwidth=0,
            rowheight=px(24),
            font=self.fonts["label"],
        )
        style.configure(
            "Overview.Treeview.Heading",
            background="#0b1e17",
            foreground=self.MUTED,
            borderwidth=0,
            relief="flat",
            font=self.fonts["badge"],
        )
        style.map("Overview.Treeview", background=[("selected", "#1d4534")], foreground=[("selected", self.INK)])
        style.map("Overview.Treeview.Heading", background=[("active", "#17382b")])
        columns = (
            ("rank", "排名", 42, "center"),
            ("session", "会话", 185, "w"),
            ("requests", "请求数", 58, "e"),
            ("input", "总输入 Token", 96, "e"),
            ("output", "输出 Token", 84, "e"),
            ("cost", "估算费用", 82, "e"),
            ("cache", "缓存命中率", 80, "e"),
            ("schema", "Schema 占比", 82, "e"),
            ("unused", "未用 / 注入", 78, "e"),
            ("unused_tokens", "未用 Token", 86, "e"),
        )
        tree = ttk.Treeview(
            table_frame,
            columns=[column[0] for column in columns],
            show="headings",
            style="Overview.Treeview",
            selectmode="browse",
        )
        for key, title, width, anchor in columns:
            tree.heading(key, text=title, anchor=anchor)
            tree.column(key, width=px(width), minwidth=px(width), anchor=anchor, stretch=False)
        tree.tag_configure("odd", background="#132e24")
        tree.tag_configure("even", background="#10271e")
        yscroll = tk.Scrollbar(
            table_frame,
            orient="vertical",
            command=tree.yview,
            bg=self.CELL_BG,
            troughcolor=self.BG,
            activebackground=self.BORDER,
            highlightthickness=0,
            bd=0,
            width=px(10),
        )
        tree.configure(yscrollcommand=yscroll.set)
        tree.pack(side="left", fill="both", expand=True)
        yscroll.pack(side="right", fill="y")
        self._overview_tree = tree
        bottom = tk.Frame(frame, bg=self.BG)
        bottom.pack(fill="x", pady=(px(8), 0))
        updated = tk.StringVar(master=top, value="正在读取…")
        self._overview_updated_var = updated
        tk.Label(
            bottom,
            textvariable=updated,
            bg=self.BG,
            fg=self.MUTED,
            font=self.fonts["small"],
            anchor="w",
            justify="left",
            wraplength=px(520),
        ).pack(side="left", fill="x", expand=True)
        tk.Button(
            bottom,
            text="关闭",
            command=self._close_overview_window,
            bg=self.BG,
            fg=self.MUTED,
            relief="flat",
            bd=0,
            activebackground="#1d4332",
            activeforeground=self.INK,
            font=self.fonts["button"],
            padx=px(8),
            pady=px(3),
            cursor="hand2",
        ).pack(side="right", padx=(px(4), 0))
        tk.Button(
            bottom,
            text="刷新",
            command=self._refresh_overview_window,
            bg=self.BG,
            fg=self.MUTED,
            relief="flat",
            bd=0,
            activebackground="#1d4332",
            activeforeground=self.INK,
            font=self.fonts["button"],
            padx=px(8),
            pady=px(3),
            cursor="hand2",
        ).pack(side="right", padx=(px(4), 0))
        tk.Button(
            bottom,
            text="浏览器打开完整 Dashboard",
            command=self._open_browser_dashboard,
            bg=self.BG,
            fg=self.MUTED,
            relief="flat",
            bd=0,
            activebackground="#1d4332",
            activeforeground=self.INK,
            font=self.fonts["button"],
            padx=px(8),
            pady=px(3),
            cursor="hand2",
        ).pack(side="right")
        tk.Label(
            frame,
            text="按原始 session 分列；子代理会话单独成行。未定价请求计入请求数但不计入费用合计；点“刷新”更新数据。",
            bg=self.BG,
            fg=self.MUTED,
            font=self.fonts["small"],
            anchor="w",
            justify="left",
            wraplength=px(850),
        ).pack(fill="x", pady=(px(6), 0))
        self._dashboard_on = True
        self._draw_dashboard_toggle()
        top.update_idletasks()
        left, top_edge, right, bottom_edge = self._work_area()
        width = min(px(900), max(px(660), right - left - px(20)))
        height = min(px(640), max(px(420), bottom_edge - top_edge - px(20)))
        x = min(max(self.root.winfo_rootx() - px(24), left), max(left, right - width))
        y = min(max(self.root.winfo_rooty() + px(30), top_edge), max(top_edge, bottom_edge - height))
        top.geometry(f"{width}x{height}+{int(x)}+{int(y)}")
        self._refresh_overview_window()
        top.focus_force()

    def _refresh_overview_window(self) -> None:
        if self._overview_window is None or self._overview_tree is None:
            return
        tree = self._overview_tree
        try:
            report = self.model.overview_report()
        except Exception as exc:
            self._set_overview_status("刷新失败：" + _shorten(str(exc).strip() or "未知错误", 70))
            return
        if report is None:
            self._set_overview_status("数据库尚未创建 · 暂无数据")
            children = tree.get_children()
            if children:
                tree.delete(*children)
            return
        totals = report.get("totals") or {}
        sessions = report.get("sessions") or []
        currency = str(report.get("currency") or "USD")
        cost_text = format_cost(totals.get("estimated_cost"), currency) if totals.get("priced_requests") else "—"
        cache_text = _format_pct(totals.get("cache_hit_rate"))
        schema_text = _format_pct(totals.get("tool_schema_token_share"))
        waste_text = _format_pct(totals.get("context_waste_rate"))
        reference = totals.get("unused_schema_cost_cache_adjusted")
        self._overview_kpi_vars["cost_value"].set(cost_text)
        self._overview_kpi_vars["cost_sub"].set(
            f"已定价 {int(totals.get('priced_requests', 0))}/{int(totals.get('requests', 0))} 个请求 · 不是账单"
        )
        self._overview_kpi_vars["cache_value"].set(cache_text)
        self._overview_kpi_vars["cache_sub"].set(
            f"缓存读取 {int(totals.get('cache_read_tokens', 0)):,} Token"
        )
        self._overview_kpi_vars["schema_value"].set(schema_text)
        self._overview_kpi_vars["schema_sub"].set(
            f"未用 / 注入 {_format_pct(totals.get('unused_schema_token_share'))}"
        )
        self._overview_kpi_vars["waste_value"].set(waste_text)
        self._overview_kpi_vars["waste_sub"].set(
            "未用 Schema / 总输入 · 参考可省 "
            + (format_cost(reference, currency) if reference is not None else "—")
        )
        children = tree.get_children()
        if children:
            tree.delete(*children)
        titles = self.model.session_title_map()
        for index, row in enumerate(sessions, start=1):
            session_id = str(row.get("session_id") or "—")
            session_label = _shorten(titles.get(session_id, ""), 28) if titles.get(session_id) else _shorten(session_id, 28)
            tree.insert(
                "",
                "end",
                values=(
                    index,
                    session_label,
                    f"{int(row.get('requests', 0)):,}",
                    f"{int(row.get('total_input_tokens', 0)):,}",
                    f"{int(row.get('output_tokens', 0)):,}",
                    format_cost(row.get("estimated_cost"), currency) if row.get("priced_requests") else "—",
                    _format_pct(row.get("cache_hit_rate")),
                    _format_pct(row.get("tool_schema_token_share")),
                    _format_pct(row.get("unused_schema_token_share")),
                    f"{int(row.get('unused_tool_schema_tokens', 0)):,}",
                ),
                tags=("odd" if index % 2 else "even",),
            )
        self._set_overview_status(
            f"已更新 {_local_time_text(report.get('generated_at'))} · "
            f"全部会话 {len(sessions)} 个 · {int(totals.get('requests', 0)):,} 个请求"
        )

    def _set_overview_status(self, text: str) -> None:
        if self._overview_updated_var is not None:
            try:
                self._overview_updated_var.set(text)
            except Exception:
                pass

    def _close_overview_window(self) -> None:
        self._dashboard_on = False
        self._stop_dashboard_server()
        window = self._overview_window
        self._overview_window = None
        self._overview_tree = None
        self._overview_updated_var = None
        self._overview_kpi_vars = {}
        if window is not None:
            try:
                window.destroy()
            except Exception:
                pass
        try:
            self._draw_dashboard_toggle()
        except Exception:
            pass

    def _open_browser_dashboard(self) -> None:
        try:
            if self._dashboard_server is None or self._dashboard_url is None:
                from .dashboard import DashboardServer

                config = self.model.config
                prices = (
                    PriceTable.from_toml(config.prices_path)
                    if config.prices_path is not None
                    else PriceTable(source="no-prices")
                )
                server = DashboardServer(config, prices, host="127.0.0.1", port=0).start_background()
                self._dashboard_server = server
                self._dashboard_url = f"http://127.0.0.1:{server.port}/"
        except Exception as exc:
            self._set_overview_status("浏览器 Dashboard 启动失败：" + _shorten(str(exc).strip() or "未知错误", 60))
            return
        url = self._dashboard_url or ""
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(url)
        except Exception:
            pass
        if self._open_dashboard_url(url):
            self._set_overview_status("已请求浏览器打开；若未出现，地址已复制：" + url)
        else:
            self._set_overview_status("未找到可用浏览器；Dashboard 地址已复制：" + url)

    def _stop_dashboard_server(self) -> None:
        server = self._dashboard_server
        self._dashboard_server = None
        self._dashboard_url = None
        if server is not None:
            try:
                server.stop()
            except Exception:
                pass

    def _open_dashboard_url(self, url: str) -> bool:
        """Open the local Dashboard URL in a browser.

        On Windows, prefer an explicit Chrome/Edge executable. Python's
        ``webbrowser.open`` can report success even when the shell handler
        fails to show a browser tab (observed with a non-default/background
        browser installation), so it is only a fallback here.
        """

        if sys.platform == "win32":
            program_files = os.environ.get("PROGRAMFILES", "")
            program_files_x86 = os.environ.get("PROGRAMFILES(X86)", "")
            local_app_data = os.environ.get("LOCALAPPDATA", "")
            candidates: list[str] = []
            for base in (program_files, program_files_x86, local_app_data):
                if base:
                    candidates.append(str(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"))
                    candidates.append(str(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"))
            for candidate in candidates:
                if Path(candidate).is_file():
                    try:
                        subprocess.Popen(
                            [candidate, "--new-tab", url],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        )
                        return True
                    except Exception:
                        continue
        try:
            import webbrowser

            if webbrowser.open(url, new=2):
                return True
        except Exception:
            pass
        return False

    # -- conversation picker -------------------------------------------------
    def select_session(self, session_id: str | None) -> None:
        """Filter the HUD to one workspace conversation (or all) and refresh."""

        if self._closed:
            return
        self.model.session_id = session_id or None
        self.model.save_session_selection()
        self.request_refresh(force=True)

    def _open_session_menu(self) -> None:
        tk = self.tk
        current = self.model.session_id
        currency = self._last_snapshot.currency if self._last_snapshot is not None else "USD"
        menu = tk.Menu(
            self.root,
            tearoff=0,
            bg=self.BG,
            fg=self.INK,
            activebackground="#1d4332",
            activeforeground=self.INK,
            disabledforeground=self.MUTED,
            font=self.fonts["label"],
        )
        menu.add_command(
            label=("● " if current is None else "　 ") + "全部会话",
            command=lambda: self.select_session(None),
        )
        choices = self.model.session_choices()
        if choices:
            menu.add_separator()
        for item in choices[:40]:
            sid = str(item.get("session_id") or "")
            if not sid:
                continue
            menu.add_command(
                label=_session_menu_label(item, current, currency),
                command=lambda value=sid: self.select_session(value),
            )
        if not choices:
            menu.add_command(label="（暂无会话）", state="disabled")
        elif len(choices) > 40:
            menu.add_command(label=f"（仅显示最近 40 / 共 {len(choices)} 个会话）", state="disabled")
        self._session_menu = menu
        try:
            menu.tk_popup(
                self.session_button.winfo_rootx(),
                self.session_button.winfo_rooty() + self.session_button.winfo_height(),
            )
        except Exception:
            pass

    def _open_tool_leaderboard(self) -> None:
        """Show the current filter's most-unused tool schemas in a table."""

        existing = getattr(self, "_tool_window", None)
        if existing is not None:
            try:
                existing.deiconify()
                existing.lift()
                existing.focus_force()
                return
            except Exception:
                self._tool_window = None
        tk = self.tk
        px = self._px
        snapshot = self._last_snapshot
        currency = snapshot.currency if snapshot is not None else "USD"
        tools = list(snapshot.tools) if snapshot is not None else []
        tools.sort(key=lambda item: -int(item.get("unused_schema_tokens", 0) or 0))
        top = tk.Toplevel(self.root)
        self._tool_window = top
        top.title("工具优化排行榜 · AgentCost Lens")
        top.configure(bg=self.BG)
        try:
            top.attributes("-topmost", True)
        except Exception:
            pass
        frame = tk.Frame(top, bg=self.BG, padx=px(12), pady=px(10))
        frame.pack(fill="both", expand=True)
        scope = floating_scope_label(
            snapshot.session_id if snapshot is not None else None,
            snapshot.task_id if snapshot is not None else None,
            snapshot.model if snapshot is not None else None,
            session_title=snapshot.session_title if snapshot is not None else None,
        )
        tk.Label(
            frame,
            text="工具优化排行榜 · 按未用 Schema Token 降序",
            bg=self.BG,
            fg=self.INK,
            font=self.fonts["title"],
            anchor="w",
        ).pack(fill="x")
        tk.Label(
            frame,
            text=(
                f"当前筛选: {scope} · 仅显示前 15 个工具 · Schema Token 为 heuristic-v2 估算；"
                "“参考可省”按当前缓存结构折算，“未计缓存上限”未考虑缓存折扣。"
            ),
            bg=self.BG,
            fg=self.MUTED,
            font=self.fonts["small"],
            anchor="w",
            justify="left",
            wraplength=px(690),
        ).pack(fill="x", pady=(px(3), px(6)))
        columns = (
            ("排名", 34, "center"),
            ("工具", 170, "w"),
            ("注入次数", 58, "e"),
            ("调用次数", 58, "e"),
            ("未用 Token", 86, "e"),
            ("未用 / 注入", 72, "e"),
            ("参考可省", 82, "e"),
            ("未计缓存上限", 92, "e"),
        )
        table = tk.Frame(
            frame,
            bg=self.BG,
            highlightthickness=px(1),
            highlightbackground=self.CELL_BORDER,
            bd=0,
        )
        table.pack(fill="x", pady=(px(1), px(8)))
        for column, (title, width, _align) in enumerate(columns):
            table.columnconfigure(column, minsize=px(width), weight=1 if column == 1 else 0)
            tk.Label(
                table,
                text=title,
                bg="#0b1e17",
                fg=self.MUTED,
                font=self.fonts["badge"],
                anchor=_align,
                padx=px(6),
                pady=px(5),
            ).grid(row=0, column=column, sticky="ew")
        rows_added = 0
        for index, tool in enumerate(tools, start=1):
            unused = int(tool.get("unused_schema_tokens", 0) or 0)
            if unused <= 0:
                continue
            name = _shorten(str(tool.get("tool_name") or ""), 26)
            injections = int(tool.get("injections", 0) or 0)
            calls = int(tool.get("calls", 0) or 0)
            injected_tokens = int(tool.get("schema_tokens_injected", 0) or 0)
            unused_share = (unused / injected_tokens * 100) if injected_tokens else 0.0
            reference = tool.get("unused_schema_cost_cache_adjusted")
            ceiling = tool.get("unused_schema_cost_estimate")
            reference_text = _compact_cost(reference, currency) if reference is not None else "—"
            ceiling_text = _compact_cost(ceiling, currency) if ceiling is not None else "—"
            cells = (
                (str(index), "center", self.MUTED),
                (name, "w", self.INK),
                (f"{injections:,}", "e", self.INK),
                (f"{calls:,}", "e", self.INK),
                (f"{unused:,}", "e", self.INK),
                (f"{unused_share:.1f}%", "e", self.INK),
                (reference_text, "e", self.LIME),
                (ceiling_text, "e", self.MUTED),
            )
            row = rows_added + 1
            row_bg = "#132e24" if row % 2 else "#10271e"
            for column, (text, align, color) in enumerate(cells):
                tk.Label(
                    table,
                    text=text,
                    bg=row_bg,
                    fg=color,
                    font=self.fonts["label"],
                    anchor=align,
                    padx=px(6),
                    pady=px(5),
                ).grid(row=row, column=column, sticky="ew")
            rows_added += 1
            if rows_added >= 15:
                break
        if rows_added == 0:
            tk.Label(
                frame,
                text="当前筛选下没有可排序的未用工具 Schema 数据（可能尚未采集工具 Schema，或全部工具都被调用）。",
                bg=self.BG,
                fg=self.MUTED,
                font=self.fonts["small"],
                anchor="w",
            ).pack(fill="x", pady=(px(4), px(10)))
        formula = tk.Frame(
            frame,
            bg="#122d23",
            highlightthickness=1,
            highlightbackground=self.CELL_BORDER,
            bd=0,
        )
        formula.pack(fill="x", pady=(0, px(8)))
        tk.Label(
            formula,
            text="计算口径（均为估算，不是账单金额，也不是节省承诺）",
            bg="#122d23",
            fg=self.INK,
            font=self.fonts["label"],
            anchor="w",
        ).pack(fill="x", padx=px(10), pady=(px(7), px(2)))
        tk.Label(
            formula,
            text=(
                "• 参考可省 = Σ（未用 Schema Token × 该次调用的输入侧混合单价 ÷ 1,000,000）。"
                "混合单价 = 该次实际输入侧费用 ÷ 该次总输入 Token，即假设未用 Schema 的缓存 / 未缓存构成与整次输入相同。\n"
                "• 未计缓存上限 = Σ（未用 Schema Token × 该次请求当时的未缓存基础输入单价 ÷ 1,000,000；"
                "北京时间工作日高峰 09–12、14–18 时按峰价）。假设这些 Token 全部按未缓存输入计费，不扣缓存折扣；"
                "它是理论上限，可能高于实际总费用。\n"
                "• Schema Token 由 heuristic-v2 估算（当前 88 个 DSH 工具对照本地 BPE 加权偏差 +0.84%）。"
                "缓存结构 / 实际提示词变化后，参考值和上限都可能不同。"
            ),
            bg="#122d23",
            fg=self.MUTED,
            font=self.fonts["small"],
            anchor="w",
            justify="left",
            wraplength=px(690),
        ).pack(fill="x", padx=px(10), pady=(0, px(8)))
        close = tk.Button(
            frame,
            text="关闭",
            command=lambda: _close_tools(),
            bg=self.BG,
            fg=self.MUTED,
            relief="flat",
            bd=0,
            activebackground="#1d4332",
            activeforeground=self.INK,
            font=self.fonts["button"],
            padx=px(10),
            pady=px(2),
            cursor="hand2",
        )
        close.pack(anchor="e", pady=(px(6), 0))

        def _close_tools() -> None:
            self._tool_window = None
            try:
                top.destroy()
            except Exception:
                pass

        top.protocol("WM_DELETE_WINDOW", _close_tools)
        top.bind("<Escape>", lambda _event: _close_tools())
        top.update_idletasks()
        width, height = top.winfo_reqwidth(), top.winfo_reqheight()
        left, top_edge, right, bottom = self._work_area()
        x = min(max(self.root.winfo_rootx() - px(20), left), max(left, right - width))
        y = min(max(self.root.winfo_rooty() + px(40), top_edge), max(top_edge, bottom - height))
        top.geometry(f"+{int(x)}+{int(y)}")
        top.focus_force()

    # -- budget reminder -----------------------------------------------------
    def _style_budget(self, snapshot: FloatingSnapshot | None = None) -> None:
        source = snapshot if snapshot is not None else self._last_snapshot
        state = (source.budget or {}).get("state") if source is not None else None
        color = self.RED if state == "over" else (self.AMBER if state == "warning" else self.MUTED)
        try:
            self.budget_label.configure(fg=color)
        except Exception:
            pass

    def _open_budget_dialog(self) -> None:
        if self._closed:
            return
        tk = self.tk
        px = self._px
        existing = getattr(self, "_budget_dialog", None)
        if existing is not None:
            try:
                existing.destroy()
            except Exception:
                pass
        snapshot = self._last_snapshot
        budget = (snapshot.budget if snapshot is not None else {}) or {}
        currency = snapshot.currency if snapshot is not None else "USD"
        top = tk.Toplevel(self.root)
        self._budget_dialog = top
        top.title("设置预算 · AgentCost Lens")
        top.configure(bg=self.BG)
        try:
            top.attributes("-topmost", True)
        except Exception:
            pass
        top.resizable(False, False)
        frame = tk.Frame(top, bg=self.BG, padx=px(16), pady=px(14))
        frame.pack(fill="both", expand=True)
        tk.Label(
            frame,
            text=f"每日 / 月度预算（{currency}）",
            bg=self.BG,
            fg=self.INK,
            font=self.fonts["title"],
            anchor="w",
        ).pack(fill="x")
        tk.Label(
            frame,
            text="留空 = 不设预算；达到 80% 提醒，超过 100% 标记超支。仅本地估算提醒，不会限制供应商消费。",
            bg=self.BG,
            fg=self.MUTED,
            font=self.fonts["small"],
            anchor="w",
            justify="left",
            wraplength=px(330),
        ).pack(fill="x", pady=(px(4), px(8)))

        form = tk.Frame(frame, bg=self.BG)
        form.pack(fill="x")

        def _limit_text(value: Any) -> str:
            return "" if value is None else f"{float(value):g}"

        daily_var = tk.StringVar(master=top, value=_limit_text(budget.get("daily_limit")))
        monthly_var = tk.StringVar(master=top, value=_limit_text(budget.get("monthly_limit")))
        entries: list[Any] = []
        for row, (label, variable) in enumerate((("每日预算", daily_var), ("月度预算", monthly_var))):
            tk.Label(
                form, text=label, bg=self.BG, fg=self.MUTED, font=self.fonts["label"], anchor="w"
            ).grid(row=row, column=0, sticky="w", padx=(0, px(8)), pady=px(3))
            entry = tk.Entry(
                form,
                textvariable=variable,
                width=14,
                bg="#17382b",
                fg=self.INK,
                insertbackground=self.INK,
                relief="flat",
                highlightthickness=1,
                highlightbackground=self.CELL_BORDER,
                highlightcolor=self.LIME,
                font=self.fonts["label"],
            )
            entry.grid(row=row, column=1, sticky="w", pady=px(3))
            entries.append(entry)
        error_var = tk.StringVar(master=top, value="")
        tk.Label(
            form, textvariable=error_var, bg=self.BG, fg=self.RED, font=self.fonts["small"], anchor="w"
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(px(4), 0))
        buttons = tk.Frame(form, bg=self.BG)
        buttons.grid(row=3, column=0, columnspan=2, sticky="e", pady=(px(8), 0))

        def _close() -> None:
            self._budget_dialog = None
            try:
                top.destroy()
            except Exception:
                pass

        def save() -> None:
            try:
                daily = parse_budget_limit(daily_var.get())
                monthly = parse_budget_limit(monthly_var.get())
                self.model.set_budget_limits(daily, monthly)
            except Exception as exc:
                error_var.set(str(exc)[:140])
                return
            _close()
            self.request_refresh(force=True)

        tk.Button(buttons, text="取消", command=_close, bg=self.BG, fg=self.MUTED, relief="flat", bd=0,
                  activebackground="#1d4332", activeforeground=self.INK, font=self.fonts["button"],
                  padx=px(8), pady=px(3), cursor="hand2").pack(side="left")
        tk.Button(buttons, text="清除预算", command=lambda: (daily_var.set(""), monthly_var.set(""), save()),
                  bg=self.BG, fg=self.AMBER, relief="flat", bd=0, activebackground="#1d4332",
                  activeforeground=self.INK, font=self.fonts["button"], padx=px(8), pady=px(3),
                  cursor="hand2").pack(side="left", padx=(px(4), 0))
        tk.Button(buttons, text="保存", command=save, bg="#7fb33d", fg="#10251c", relief="flat", bd=0,
                  activebackground=self.LIME, activeforeground="#10251c", font=self.fonts["button"],
                  padx=px(12), pady=px(3), cursor="hand2").pack(side="left", padx=(px(4), 0))
        top.bind("<Return>", lambda _event: save())
        top.bind("<Escape>", lambda _event: _close())
        top.update_idletasks()
        width, height = top.winfo_reqwidth(), top.winfo_reqheight()
        left, top_edge, right, bottom = self._work_area()
        x = min(max(self.root.winfo_rootx() + px(24), left), max(left, right - width))
        y = min(max(self.root.winfo_rooty() + px(60), top_edge), max(top_edge, bottom - height))
        top.geometry(f"+{int(x)}+{int(y)}")
        entries[0].focus_set()

    # -- refresh scheduling -----------------------------------------------
    def start(self) -> None:
        if self._closed:
            return
        self._poll_id = self.root.after(60, self._poll_results)
        self.request_refresh()

    def _cancel_timer(self) -> None:
        if self._timer_id is not None:
            try:
                self.root.after_cancel(self._timer_id)
            except Exception:
                pass
            self._timer_id = None

    def _schedule_next(self) -> None:
        if self._closed:
            return
        self._cancel_timer()
        try:
            self._timer_id = self.root.after(self.interval_ms, self._on_timer)
        except Exception:
            self._timer_id = None

    def _on_timer(self) -> None:
        self._timer_id = None
        if self._closed:
            return
        if self._refreshing:
            # A very slow read is still running; retry soon without piling up.
            try:
                self._timer_id = self.root.after(min(500, self.interval_ms), self._on_timer)
            except Exception:
                self._timer_id = None
            return
        self.request_refresh()

    def request_refresh(self, *, force: bool = False) -> None:
        if self._closed or (self._refreshing and not force):
            return
        self._cancel_timer()
        self._refreshing = True
        self._generation += 1
        generation = self._generation
        revision = self._capture_revision
        try:
            self.refresh_button.configure(state="disabled", text="…")
        except Exception:
            pass
        worker = threading.Thread(
            target=self._refresh_worker,
            args=(generation, revision),
            name="agentcost-lens-floating-refresh",
            daemon=True,
        )
        worker.start()

    def _refresh_worker(self, generation: int, revision: int) -> None:
        try:
            snapshot = self.model.refresh()
        except Exception as exc:
            message = str(exc).strip() or type(exc).__name__
            self._queue.put(("refresh", generation, revision, None, message))
        else:
            self._queue.put(("refresh", generation, revision, snapshot, None))

    def _poll_results(self) -> None:
        if self._closed:
            return
        try:
            while True:
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    break
                kind = item[0]
                if kind == "toggle":
                    _, target, error = item
                    self._handle_toggle_result(target, error)
                    continue
                if kind != "refresh":
                    continue
                _, generation, revision, snapshot, error = item
                if generation == self._generation:
                    if snapshot is not None and revision < self._capture_revision:
                        # A switch write finished while this refresh was reading;
                        # keep current history/metrics and the newer switch state.
                        snapshot = replace(snapshot, capture_enabled=self._capture_enabled)
                    self._apply_result(snapshot, error)
        finally:
            if not self._closed:
                try:
                    self._poll_id = self.root.after(60, self._poll_results)
                except Exception:
                    self._poll_id = None

    def _apply_result(self, snapshot: FloatingSnapshot | None, error: str | None) -> None:
        if self._closed:
            return
        self._refreshing = False
        try:
            self.refresh_button.configure(state="normal", text="刷新")
        except Exception:
            pass
        if error is not None or snapshot is None:
            self._show_error(error or "未知错误")
        else:
            self._capture_enabled = bool(snapshot.capture_enabled)
            self._last_snapshot = snapshot
            self._has_snapshot = True
            self._view = floating_view(snapshot, interval_seconds=self.interval_seconds)
            self._set_view(self._view)
            self._draw_toggle()
            dot_color = self.AMBER if (snapshot.degraded or not snapshot.capture_enabled) else self.GREEN
            self._set_dot(dot_color)
            budget_state = (snapshot.budget or {}).get("state")
            mini_dot = self.RED if budget_state == "over" else (self.AMBER if budget_state == "warning" else dot_color)
            self._set_mini_dot(mini_dot)
            self._update_mini_view(snapshot)
            self._style_budget(snapshot)
            self._set_badge_mode(degraded=snapshot.degraded)
            self._fit_height()
        self._schedule_next()

    def _set_view(self, view: Mapping[str, str]) -> None:
        for key in VIEW_KEYS:
            if key == "badge":
                continue
            self.vars[key].set(view.get(key, ""))

    def _set_badge_mode(self, *, degraded: bool, error: bool = False) -> None:
        if error:
            self.vars["badge"].set("同步异常")
            self.badge_label.configure(bg="#4d3423", fg=self.AMBER)
        elif not self._capture_enabled:
            self.badge_label.configure(bg="#4d3423", fg=self.AMBER)
            self.vars["badge"].set("已暂停采集")
        elif degraded:
            self.badge_label.configure(bg="#4d3423", fg=self.AMBER)
            self.vars["badge"].set("已降级 · 纯规则")
        else:
            self.badge_label.configure(bg="#1d4433", fg=self.LIME)
            self.vars["badge"].set(self._view.get("badge", "LIVE"))

    def _set_dot(self, color: str) -> None:
        try:
            self.status_dot.itemconfigure(self._dot, fill=color)
        except Exception:
            pass

    def _show_error(self, error: str, *, prefix: str = "刷新失败：") -> None:
        short = _shorten(error, 34)
        self.vars["footer_ok"].set(prefix + short)
        # Keep the last good numbers visible; only the status turns warning-colored.
        self._set_dot(self.RED)
        self._set_mini_dot(self.RED)
        self._set_badge_mode(degraded=bool(self._last_snapshot and self._last_snapshot.degraded), error=True)
        self._fit_height()

    def _on_escape(self, _event: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._cancel_timer()
        self._cancel_mini_poll()
        try:
            self._close_overview_window()
        except Exception:
            pass
        if self._poll_id is not None:
            try:
                self.root.after_cancel(self._poll_id)
            except Exception:
                pass
            self._poll_id = None
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self) -> None:
        try:
            self.root.mainloop()
        finally:
            self.close()


def run_floating_window(
    model: FloatingModel,
    *,
    interval_seconds: float = DEFAULT_REFRESH_INTERVAL_SECONDS,
) -> int:
    """Create the desktop widget and block in the Tk event loop until closed."""

    interval = validate_refresh_interval(interval_seconds)
    try:
        import tkinter as tk
    except Exception as exc:  # pragma: no cover - platform dependent
        raise FloatingWindowUnavailable(
            "桌面悬浮窗需要 Python 的 Tkinter 支持（Windows 官方 Python 通常自带；"
            "Debian/Ubuntu 可安装 python3-tk）"
        ) from exc
    _enable_windows_dpi_awareness()
    try:
        window = FloatingWindow(model, interval_seconds=interval)
    except FloatingWindowUnavailable:
        raise
    except tk.TclError as exc:
        raise FloatingWindowUnavailable(f"无法打开桌面悬浮窗（需要可用的图形桌面）: {exc}") from exc
    print(
        f"AgentCost Lens 悬浮窗已启动：置顶显示，每 {_format_interval(interval)} 秒自动刷新；"
        "拖动标题栏移动，点 × 或按 Esc 退出。",
        flush=True,
    )
    window.run()
    return 0
