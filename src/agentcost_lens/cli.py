"""Command line interface (argparse, zero runtime dependencies)."""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from contextlib import ExitStack
from importlib import resources
from pathlib import Path
from typing import Any, Sequence

from . import __version__
from .collector import Collector
from .budget import parse_budget_limit
from .config import LensConfig, load_config
from .db import Database
from .importers import import_jsonl, import_lens_db, import_sqlite_log
from .models import LensValidationError
from .pricing import PriceTable
from .proxy import ProxyServer
from .reports import (
    build_report,
    render_csv,
    render_json,
    render_markdown,
    render_terminal,
)
from .tokens import get_tokenizer


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", metavar="FILE", help="TOML 配置文件（默认 ~/.agentcost-lens/config.toml）")
    parser.add_argument("--db", metavar="FILE", help="SQLite 数据库路径（覆盖配置与环境变量）")
    parser.add_argument("--prices", metavar="FILE", help="价格表 TOML（覆盖配置）")


def _add_filters(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--session", dest="session_id", help="仅统计指定 session_id")
    parser.add_argument("--task", dest="task_id", help="仅统计指定 task_id")
    parser.add_argument("--model", dest="model", help="仅统计指定模型")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentcost",
        description="AgentCost Lens：本地优先的 Agent Token 成本与上下文浪费分析工具。",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    p = sub.add_parser("init", help="初始化本地 SQLite 数据库")
    _add_common(p)
    p.set_defaults(func=_cmd_init)

    p = sub.add_parser("import-log", help="导入本地 JSONL 日志（OpenAI / Anthropic / Ollama / Lens 规范化格式）")
    _add_common(p)
    p.add_argument("path", help="JSONL 文件路径")
    p.add_argument("--session", dest="session_id", help="覆盖所有记录为指定 session_id")
    p.add_argument("--task", dest="task_id", help="未带 task_id 的记录的默认任务")
    p.add_argument("--provider", help="未带 provider 的记录的默认 provider")
    p.set_defaults(func=_cmd_import_log)

    p = sub.add_parser("import-sqlite", help="从 SQLite 日志表导入，或复制另一个 Lens 数据库")
    _add_common(p)
    p.add_argument("path", help="源 SQLite 文件路径")
    p.add_argument("--table", help="日志表名（generic SQLite 日志导入时必填）")
    p.add_argument("--column", help="存放 JSON 日志对象的列名；省略时整行必须为日志对象")
    p.add_argument("--limit", type=int, help="最多读取的行数")
    p.add_argument("--lens", action="store_true", help="把源文件当作另一个 AgentCost Lens 数据库导入")
    p.add_argument("--session", dest="session_id", help="覆盖所有记录为指定 session_id")
    p.add_argument("--task", dest="task_id", help="默认任务")
    p.add_argument("--provider", help="默认 provider")
    p.set_defaults(func=_cmd_import_sqlite)

    p = sub.add_parser("report", help="生成并打印成本与上下文浪费报告")
    _add_common(p)
    _add_filters(p)
    p.add_argument("--format", choices=["terminal", "markdown", "json"], default="terminal", help="输出格式（默认 terminal）")
    p.add_argument("--output", metavar="FILE", help="写入文件；省略则打印到标准输出")
    p.add_argument("--no-color", action="store_true", help="禁用终端的 ANSI 颜色（输出到管道时自动禁用）")
    p.add_argument("--max-detail-rows", type=int, default=12, help="终端的最近请求条数（Markdown 默认 100，JSON 全量）")
    p.set_defaults(func=_cmd_report)

    p = sub.add_parser("export", help="导出 JSON / CSV / Markdown 报告")
    _add_common(p)
    _add_filters(p)
    p.add_argument("--format", choices=["json", "csv", "markdown"], default="json", help="导出格式")
    p.add_argument("--output", metavar="FILE", required=True, help="输出文件路径")
    p.add_argument(
        "--dataset",
        choices=["requests", "sessions", "tasks", "models", "tools"],
        default="requests",
        help="CSV 数据集（默认 requests；其他格式忽略此参数）",
    )
    p.set_defaults(func=_cmd_export)

    p = sub.add_parser("proxy", help="启动 OpenAI 兼容旁路代理，异步采集 usage")
    _add_common(p)
    p.add_argument("--upstream", help="上游根 URL，例如 https://api.openai.com 或 http://127.0.0.1:11434")
    p.add_argument("--provider", help="写入 provider 标签（默认 openai）")
    p.add_argument("--host", help="监听地址（默认 127.0.0.1）")
    p.add_argument("--port", type=int, help="监听端口（默认 8787；0 表示随机空闲端口）")
    p.set_defaults(func=_cmd_proxy)

    p = sub.add_parser("dashboard", help="启动仅本地可访问的 Web Dashboard")
    _add_common(p)
    p.add_argument("--host", help="监听地址（默认 127.0.0.1）")
    p.add_argument("--port", type=int, help="监听端口（默认 8788；0 表示随机空闲端口）")
    p.set_defaults(func=_cmd_dashboard)

    p = sub.add_parser("dashboard-data", help="打印 Dashboard 使用的完整报告 JSON（不启动服务器）")
    _add_common(p)
    _add_filters(p)
    p.add_argument("--output", metavar="FILE", help="可选输出文件")
    p.set_defaults(func=_cmd_dashboard_data)

    p = sub.add_parser(
        "floating",
        aliases=["float"],
        help="启动桌面置顶悬浮窗（默认每 10 秒自动刷新）",
    )
    _add_common(p)
    _add_filters(p)
    p.add_argument(
        "--interval",
        type=float,
        default=10.0,
        metavar="SECONDS",
        help="自动刷新间隔秒数（默认 10；范围 0.5–86400）",
    )
    p.set_defaults(func=_cmd_floating)

    p = sub.add_parser("switch", help="查看或设置实时采集总开关（on / off / status）")
    _add_common(p)
    p.add_argument(
        "state",
        nargs="?",
        choices=["on", "off", "status"],
        default="status",
        help="on=恢复实时采集，off=暂停新的实时采集，status=查看当前状态（默认）",
    )
    p.set_defaults(func=_cmd_switch)

    p = sub.add_parser("budget", help="查看或设置每日 / 月度费用预算提醒（本地估算，不是强制限额）")
    _add_common(p)
    p.add_argument("--daily", type=float, metavar="AMOUNT", help="每日预算（当前币种，例如 30）")
    p.add_argument("--monthly", type=float, metavar="AMOUNT", help="月度预算（当前币种，例如 300）")
    p.add_argument("--clear", action="store_true", help="清除每日和月度预算")
    p.set_defaults(func=_cmd_budget)

    p = sub.add_parser("compare", help="对比两个会话（含各自子代理）的费用、缓存与 Schema 指标")
    _add_common(p)
    p.add_argument("--before", metavar="SESSION_ID", required=True, help="基准会话（例如优化前）")
    p.add_argument("--after", metavar="SESSION_ID", required=True, help="对比会话（例如优化后）")
    p.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON")
    p.set_defaults(func=_cmd_compare)

    p = sub.add_parser("status", help="显示数据库位置、记录数、降级状态与最新自监控")
    _add_common(p)
    p.set_defaults(func=_cmd_status)

    p = sub.add_parser("metrics", help="显示插件自身开销指标与降级状态")
    _add_common(p)
    p.add_argument("--json", action="store_true", dest="as_json", help="JSON 输出")
    p.add_argument("--history", type=int, default=0, help="同时显示最近 N 条快照")
    p.set_defaults(func=_cmd_metrics)

    p = sub.add_parser("reset-degrade", help="显式清除自动降级状态（不会删除数据）")
    _add_common(p)
    p.set_defaults(func=_cmd_reset_degrade)

    p = sub.add_parser("enrich", help="手动触发一次受护栏约束的本地小模型摘要（默认关闭、仅本地端点）")
    _add_common(p)
    p.add_argument("--session", dest="session_id", required=True, help="要分析的 session_id")
    p.add_argument("--provider", choices=["ollama", "llamacpp"], help="本地推理引擎")
    p.add_argument("--model", help="本地模型名")
    p.add_argument("--endpoint", help="本地端点 URL（默认仅允许 loopback）")
    p.add_argument("--allow-remote-endpoint", action="store_true", help="显式允许非 loopback 端点；数据将离开本机")
    p.set_defaults(func=_cmd_enrich)

    p = sub.add_parser("demo", help="导入内置合成示例会话并输出可节省项报告")
    p.add_argument("--config", metavar="FILE", help="TOML 配置文件")
    p.add_argument("--db", metavar="FILE", help="示例数据库路径（默认 ./.agentcost-out/demo.sqlite3）")
    p.add_argument("--out-dir", metavar="DIR", help="可选：同时写出 report.md / report.json / requests.csv")
    p.set_defaults(func=_cmd_demo)

    return parser


def _resolve_config(args: argparse.Namespace) -> LensConfig:
    return load_config(
        getattr(args, "config", None),
        db_path=getattr(args, "db", None),
        prices_path=getattr(args, "prices", None),
    )


def _load_prices(config: LensConfig) -> PriceTable:
    if config.prices_path is None:
        return PriceTable(source="no-prices")
    return PriceTable.from_toml(config.prices_path)


def _write_text(path: str | Path, text: str) -> Path:
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text.rstrip("\n") + "\n", encoding="utf-8")
    return target


def _print_import_stats(stats: Any) -> None:
    print(
        f"导入完成 [{stats.format}] {stats.source}: 导入 {stats.imported} · 重复 {stats.duplicates} · "
        f"跳过 {stats.skipped} · 读取 {stats.rows_seen}"
    )
    for error in stats.errors[:5]:
        print(f"  跳过原因: {error}")
    if len(stats.errors) > 5:
        print(f"  … 另有 {len(stats.errors) - 5} 条已截断的错误提示")


def _cmd_init(args: argparse.Namespace) -> int:
    config = _resolve_config(args)
    db = Database(config.db_path)
    print("AgentCost Lens 已初始化")
    print(f"  数据库: {config.db_path}")
    print(f"  现有请求数: {db.count_requests()}")
    print(f"  指纹密钥: 已在本机生成（不离开本机，不保存 prompt）")
    print(f"  配置: {getattr(args, 'config', None) or '默认/环境变量'}")
    print(f"  价格表: {config.prices_path or '未配置（未定价费用不会当成 $0）'}")
    return 0


def _cmd_import_log(args: argparse.Namespace) -> int:
    config = _resolve_config(args)
    table = _load_prices(config)
    db = Database(config.db_path)
    stats = import_jsonl(
        args.path,
        db,
        tokenizer=get_tokenizer(),
        price_table=table,
        policy=config.guardrails,
        session_id=args.session_id,
        task_id=args.task_id,
        provider=args.provider,
    )
    _print_import_stats(stats)
    print(f"数据库: {config.db_path}（现有 {db.count_requests()} 条请求）")
    return 0


def _cmd_import_sqlite(args: argparse.Namespace) -> int:
    config = _resolve_config(args)
    table_prices = _load_prices(config)
    db = Database(config.db_path)
    if args.lens:
        stats = import_lens_db(args.path, db, policy=config.guardrails)
    else:
        if not args.table:
            raise ValueError("generic SQLite 日志导入需要 --table；复制 Lens 数据库请用 --lens")
        stats = import_sqlite_log(
            args.path,
            db,
            table=args.table,
            column=args.column,
            limit=args.limit,
            tokenizer=get_tokenizer(),
            price_table=table_prices,
            policy=config.guardrails,
            session_id=args.session_id,
            task_id=args.task_id,
            provider=args.provider,
        )
    _print_import_stats(stats)
    print(f"数据库: {config.db_path}（现有 {db.count_requests()} 条请求）")
    return 0


def _build_cli_report(args: argparse.Namespace) -> tuple[dict[str, Any], LensConfig]:
    config = _resolve_config(args)
    prices = _load_prices(config)
    db = Database(config.db_path)
    report = build_report(
        db,
        session_id=getattr(args, "session_id", None),
        task_id=getattr(args, "task_id", None),
        model=getattr(args, "model", None),
        price_table=prices,
        tokenizer_name=get_tokenizer().name,
    )
    return report, config


def _cmd_report(args: argparse.Namespace) -> int:
    report, _ = _build_cli_report(args)
    if args.format == "terminal":
        color = (
            args.output is None
            and not args.no_color
            and not os.environ.get("NO_COLOR")
            and bool(getattr(sys.stdout, "isatty", lambda: False)())
        )
        text = render_terminal(report, color=color, max_detail_rows=max(args.max_detail_rows, 0))
    elif args.format == "markdown":
        detail_rows = 100 if args.max_detail_rows == 12 else max(args.max_detail_rows, 0)
        text = render_markdown(report, max_detail_rows=detail_rows)
    else:
        text = render_json(report)
    if args.output:
        target = _write_text(args.output, text)
        print(f"报告已写入: {target}")
    else:
        print(text)
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    report, _ = _build_cli_report(args)
    if args.format == "json":
        text = render_json(report)
    elif args.format == "markdown":
        text = render_markdown(report, max_detail_rows=100)
    else:
        text = render_csv(report, dataset=args.dataset)
    target = _write_text(args.output, text)
    print(f"已导出 {args.format.upper()} 报告: {target}")
    if args.format == "csv":
        print(f"  数据集: {args.dataset}；多表完整报告请导出 JSON/Markdown 或再次指定不同 --dataset")
    return 0


def _cmd_proxy(args: argparse.Namespace) -> int:
    config = _resolve_config(args)
    if args.upstream:
        config.proxy.upstream = args.upstream
    if args.provider:
        config.proxy.provider = args.provider
    if args.host:
        config.proxy.host = args.host
    if args.port is not None:
        config.proxy.port = args.port
    prices = _load_prices(config)
    db = Database(config.db_path)
    enrichment_service = None
    if config.enrichment.enabled and config.enrichment.auto_on_session_end:
        from .enrich import EnrichmentService

        enrichment_service = EnrichmentService(config, db, prices)
    collector = Collector(
        config,
        db=db,
        price_table=prices,
        tokenizer=get_tokenizer(),
        enricher=enrichment_service,
    )
    server = ProxyServer(config, collector=collector)
    print(f"AgentCost Lens 旁路代理已启动: http://{server.host}:{server.port}")
    print(f"  上游: {config.proxy.upstream}  ·  provider={config.proxy.provider}")
    print(f"  数据库: {config.db_path}")
    print("  请将客户端的 base_url 指向本代理，并设置 X-AgentCost-Session-Id / X-AgentCost-Task-Id 请求头。")
    print("  代理仅透传；不会修改请求 body，也不会向模型附加统计要求。Ctrl+C 停止并 flush。")
    if enrichment_service is not None:
        print("  可选本地小模型增强: 已启用（仅在会话结束后由独立后台线程按采样/日限额运行；默认关闭）。")
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止代理…")
    finally:
        collector.close(5)
        if enrichment_service is not None:
            enrichment_service.close(5)
    return 0


def _cmd_dashboard(args: argparse.Namespace) -> int:
    from .dashboard import serve_dashboard

    config = _resolve_config(args)
    if args.host:
        config.dashboard.host = args.host
    if args.port is not None:
        config.dashboard.port = args.port
    prices = _load_prices(config)
    return serve_dashboard(config, prices)


def _cmd_dashboard_data(args: argparse.Namespace) -> int:
    report, _ = _build_cli_report(args)
    text = render_json(report)
    if args.output:
        target = _write_text(args.output, text)
        print(f"Dashboard 数据已写入: {target}")
    else:
        print(text)
    return 0


def _cmd_floating(args: argparse.Namespace) -> int:
    from .floating import (
        DEFAULT_REFRESH_INTERVAL_SECONDS,
        FloatingModel,
        run_floating_window,
        validate_refresh_interval,
    )

    interval = validate_refresh_interval(args.interval)
    config = _resolve_config(args)
    model = FloatingModel(
        config,
        session_id=args.session_id,
        task_id=args.task_id,
        model=args.model,
    )
    if args.interval == DEFAULT_REFRESH_INTERVAL_SECONDS:
        print("正在打开 AgentCost Lens 悬浮窗（默认每 10 秒刷新）…", flush=True)
    return run_floating_window(model, interval_seconds=interval)


def _cmd_status(args: argparse.Namespace) -> int:
    config = _resolve_config(args)
    db = Database(config.db_path)
    latest = db.latest_metrics()
    degrade = db.get_degrade_state()
    print(f"数据库: {config.db_path}")
    print(f"  请求数: {db.count_requests()}  ·  会话数: {len(db.get_sessions())}  ·  存储: {db.storage_mb():.3f} MB")
    print(f"  价格表: {config.prices_path or '未配置'}  ·  tokenizer: {get_tokenizer().name}")
    print(f"  采集开关: {'开启（实时采集）' if db.is_capture_enabled() else '已暂停（保留历史数据）'}")
    print(f"  降级状态: {'已降级为纯规则模式' if degrade.get('degraded') else '正常'}")
    if degrade.get("degraded"):
        print(f"    原因: {degrade.get('reason')}")
    if latest is None:
        print("  自监控: 尚无快照（尚未采集到请求；默认 zero overhead）")
    else:
        print(
            f"  自监控: 本地增强 Token {latest['plugin_overhead_tokens']:.0f} · 阻塞延迟 {latest['plugin_overhead_latency_ms']:.3f} ms · "
            f"GPU {latest['plugin_overhead_gpu_seconds']:.3f} s · SQLite 状态 {latest['plugin_storage_mb']:.3f} MB"
        )
        print(f"    队列丢弃事件: {latest['dropped_events']} · 已记录请求: {latest['recorded_requests']} · 最近快照: {latest['timestamp']}")
    return 0


def _cmd_switch(args: argparse.Namespace) -> int:
    config = _resolve_config(args)
    db = Database(config.db_path)
    if args.state == "off":
        db.set_capture_enabled(False)
        print("实时采集已暂停：代理与 hooks 仍正常转发 / 执行，但不再记录新的 LLM 请求，也不会调用本地小模型增强。")
        print("历史数据与报告保持可读；运行中的代理 / hooks 会在约 0.3 秒内同步，新启动进程立即生效。")
        print("恢复：agentcost switch on，或在悬浮窗点击“采集”开关。")
    elif args.state == "on":
        db.set_capture_enabled(True)
        print("实时采集已开启：新的 LLM 请求将重新记录，历史数据保持不变（不会补记暂停期间的请求）。")
        print("运行中的代理 / hooks 会在约 0.3 秒内同步；新启动进程立即生效。")
    else:
        print(f"实时采集开关：{'开启' if db.is_capture_enabled() else '已暂停'}")
        print(f"数据库：{config.db_path}")
        print(f"本地小模型增强：{'已启用' if config.enrichment.enabled else '默认关闭'}（暂停采集期间也不会调用）")
    return 0


def _cmd_budget(args: argparse.Namespace) -> int:
    from .floating import format_cost

    config = _resolve_config(args)
    db = Database(config.db_path)
    if args.clear and (args.daily is not None or args.monthly is not None):
        print("不能同时使用 --clear 与 --daily / --monthly。", file=sys.stderr)
        return 2
    daily, monthly = db.get_budget_limits()
    if args.clear:
        db.set_budget_limits(None, None)
        daily, monthly = None, None
    else:
        try:
            if args.daily is not None:
                daily = parse_budget_limit(args.daily)
            if args.monthly is not None:
                monthly = parse_budget_limit(args.monthly)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if args.daily is not None or args.monthly is not None:
            db.set_budget_limits(daily, monthly)
    report = build_report(db, price_table=_load_prices(config))
    budget = report["budget"]
    currency = report["currency"]
    print(f"费用预算（{currency}，本地估算提醒，不是强制限额；按数据库全部记录统计）")
    for label, prefix in (("每日预算", "daily"), ("月度预算", "monthly")):
        limit = budget.get(f"{prefix}_limit")
        current = budget.get(f"{prefix}_spent") or 0.0
        ratio = budget.get(f"{prefix}_ratio")
        state = budget.get(f"{prefix}_state", "unset")
        if limit is None:
            print(f"  {label}: 未设置 · 已用 {format_cost(current, currency)}")
        else:
            state_label = {"over": "已超支", "warning": "已达 80% 提醒线", "ok": "正常"}.get(state, state)
            percentage = "—" if ratio is None else f"{float(ratio) * 100:.1f}%"
            print(
                f"  {label}: {format_cost(limit, currency)} · 已用 {format_cost(current, currency)}"
                f"（{percentage}）· {state_label}"
            )
    print(f"  今日: {format_cost(budget.get('daily_spent'), currency)} · 本月: {format_cost(budget.get('monthly_spent'), currency)}")
    if budget.get("state") == "unset":
        print("  设置示例: agentcost budget --daily 30 --monthly 300")
    return 0


def _cmd_compare(args: argparse.Namespace) -> int:
    import json

    from .comparison import build_comparison
    from .floating import format_cost

    config = _resolve_config(args)
    db = Database(config.db_path)
    table = _load_prices(config)
    report = build_comparison(
        db,
        before_session=args.before,
        after_session=args.after,
        price_table=table,
        tokenizer_name=get_tokenizer().name,
    )
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    currency = str(report["after"].get("currency") or report["before"].get("currency") or "USD")

    def _fmt(value: Any, kind: str) -> str:
        if value is None:
            return "—"
        if kind == "int":
            return f"{int(round(float(value))):,}"
        if kind == "tokens":
            return f"{float(value):,.0f}"
        if kind == "percent":
            return f"{float(value) * 100:.1f}%"
        if kind == "money":
            return format_cost(value, currency)
        return str(value)

    print(f"AgentCost Lens 会话对比 · {currency}")
    print(f"基准（before）: {args.before}  ·  {report['before']['requests']} 个请求")
    print(f"对比（after） : {args.after}  ·  {report['after']['requests']} 个请求")
    if report["before"].get("session_scope", {}).get("includes_subagents"):
        print("  before 含子代理:", report["before"]["session_scope"]["subagent_session_count"], "个")
    if report["after"].get("session_scope", {}).get("includes_subagents"):
        print("  after 含子代理:", report["after"]["session_scope"]["subagent_session_count"], "个")
    print("-" * 82)
    print(f"{'指标':<30} {'before':>16} {'after':>16} {'变化':>12}")
    for row in report["rows"]:
        before_text = _fmt(row["before"], row["kind"])
        after_text = _fmt(row["after"], row["kind"])
        if row["delta_pct"] is None:
            change = "—" if row["delta"] is None else ("新增" if row["before"] == 0 else "—")
        else:
            change = f"{row['delta_pct'] * 100:+.1f}%"
        print(f"{row['label']:<30} {before_text:>16} {after_text:>16} {change:>12}")
    print("-" * 82)
    print(report["note"])
    return 0


def _cmd_metrics(args: argparse.Namespace) -> int:
    config = _resolve_config(args)
    db = Database(config.db_path)
    latest = db.latest_metrics()
    degrade = db.get_degrade_state()
    token_total, gpu_total = db.enrichment_overhead_totals()
    payload = {
        "db_path": str(config.db_path),
        "plugin_overhead_tokens": latest["plugin_overhead_tokens"] if latest else float(token_total),
        "plugin_overhead_latency_ms": latest["plugin_overhead_latency_ms"] if latest else 0.0,
        "plugin_overhead_gpu_seconds": latest["plugin_overhead_gpu_seconds"] if latest else float(gpu_total),
        "plugin_storage_mb": latest["plugin_storage_mb"] if latest else db.storage_mb(),
        "queue_depth": latest["queue_depth"] if latest else 0,
        "dropped_events": latest["dropped_events"] if latest else 0,
        "recorded_requests": latest["recorded_requests"] if latest else 0,
        "latest_snapshot_at": latest["timestamp"] if latest else None,
        "details": latest["details"] if latest else {},
        "capture_enabled": bool(db.is_capture_enabled()),
        "degraded": bool(degrade.get("degraded")),
        "degrade_reason": degrade.get("reason"),
        "degrade_metric": degrade.get("metric"),
    }
    if not args.as_json:
        print("AgentCost Lens 插件自监控（累计值）")
        print(f"  plugin_overhead_tokens:        {payload['plugin_overhead_tokens']:,.0f}  （仅本地增强；额外 API Token 恒为 0）")
        print(f"  plugin_overhead_latency_ms:    {payload['plugin_overhead_latency_ms']:.3f}  （主流程 hook 阻塞时间，不含后台写库）")
        print(f"  plugin_overhead_gpu_seconds:   {payload['plugin_overhead_gpu_seconds']:.3f}  （本地增强推理秒数）")
        print(f"  plugin_storage_mb:             {payload['plugin_storage_mb']:.3f}  （SQLite + WAL + SHM）")
        print(f"  队列深度 / 丢弃事件:            {payload['queue_depth']} / {payload['dropped_events']}")
        print(f"  采集开关:                      {'开启' if payload['capture_enabled'] else '已暂停（保留历史数据）'}")
        print(f"  降级状态:                      {'已降级为纯规则模式' if payload['degraded'] else '正常'}")
        if payload["degraded"]:
            print(f"    原因: {payload['degrade_reason']}")
    else:
        print(render_json(payload))
    if args.history > 0:
        history = db.metrics_history(limit=args.history)
        print(f"\n最近 {len(history)} 条自监控快照（旧 → 新）")
        for item in history:
            print(
                f"  {item['timestamp']}  tokens={item['plugin_overhead_tokens']:.0f}  "
                f"latency_ms={item['plugin_overhead_latency_ms']:.3f}  gpu_s={item['plugin_overhead_gpu_seconds']:.3f}  "
                f"storage_mb={item['plugin_storage_mb']:.3f}  dropped={item['dropped_events']}  "
                f"degraded={bool(item.get('details', {}).get('degraded'))}"
            )
    return 0


def _cmd_reset_degrade(args: argparse.Namespace) -> int:
    config = _resolve_config(args)
    db = Database(config.db_path)
    db.clear_degrade_state()
    print("已清除自动降级状态；规则采集保持可用。后续若再次超过护栏阈值，会重新自动降级。")
    return 0


def _cmd_enrich(args: argparse.Namespace) -> int:
    from .enrich import run_manual_enrichment

    config = _resolve_config(args)
    if args.provider:
        config.enrichment.provider = args.provider
    if args.model:
        config.enrichment.model = args.model
    if args.endpoint:
        config.enrichment.endpoint = args.endpoint
    if args.allow_remote_endpoint:
        config.enrichment.allow_remote_endpoint = True
    prices = _load_prices(config)
    db = Database(config.db_path)
    result = run_manual_enrichment(config, db, args.session_id, prices)
    status = result.get("status")
    if status in {"ok", "ok_estimated"}:
        print(f"本地小模型摘要完成（{result.get('model')} · {result.get('latency_ms', 0):.0f} ms · "
              f"输入 {result.get('input_tokens', 0)} / 输出 {result.get('output_tokens', 0)} Token"
              + ("，估算值" if result.get("is_estimated") else "，来自本地引擎 usage") + "）")
        print("")
        print(result.get("summary") or "")
        for suggestion in result.get("suggestions") or []:
            print(f"  - {suggestion}")
        print("")
        print("提示：以上是本地小模型的语义摘要/建议，不参与任何 Token 或费用统计；所有统计均来自确定性代码。")
    else:
        print(f"未运行本地小模型：{result.get('reason') or status}")
    if result.get("degraded"):
        print(f"护栏提示：已自动降级为纯规则模式（{result.get('degrade_reason') or result.get('degraded')}）。")
    return 0 if status in {"ok", "ok_estimated", "skipped"} else 1


def _cmd_demo(args: argparse.Namespace) -> int:
    default_db = Path.cwd() / ".agentcost-out" / "demo.sqlite3"
    config = load_config(args.config, db_path=args.db or default_db)
    db = Database(config.db_path)
    with ExitStack() as stack:
        data = resources.files("agentcost_lens").joinpath("data")
        json_path = stack.enter_context(resources.as_file(data.joinpath("example_session.jsonl")))
        prices_path = stack.enter_context(resources.as_file(data.joinpath("example_prices.toml")))
        prices = PriceTable.from_toml(prices_path)
        stats = import_jsonl(
            json_path,
            db,
            tokenizer=get_tokenizer(),
            price_table=prices,
            policy=config.guardrails,
        )
    print(
        f"示例会话导入 [{stats.format}] {stats.source}: 导入 {stats.imported} · 重复 {stats.duplicates} · 跳过 {stats.skipped}"
    )
    print(f"示例数据库: {config.db_path}")
    report = build_report(db, price_table=prices, tokenizer_name=get_tokenizer().name)
    print("")
    print(render_terminal(report, color=False))
    if args.out_dir:
        out = Path(args.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        _write_text(out / "report.md", render_markdown(report, max_detail_rows=100))
        _write_text(out / "report.json", render_json(report))
        _write_text(out / "requests.csv", render_csv(report, dataset="requests"))
        _write_text(out / "tools.csv", render_csv(report, dataset="tools"))
        print("")
        print(f"示例导出已写入: {out / 'report.md'} · {out / 'report.json'} · {out / 'requests.csv'} · {out / 'tools.csv'}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    # Windows pipes default to the legacy ANSI code page (GBK here), which
    # cannot encode characters such as "•" or "—" used in reports. Prefer UTF-8
    # on real streams while staying compatible with StringIO in tests.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass
    parser = build_parser()
    args_list = list(sys.argv[1:] if argv is None else argv)
    if not args_list:
        parser.print_help()
        return 0
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    if not hasattr(args, "func"):
        parser.print_help()
        return 0
    try:
        result = args.func(args)
        return int(result or 0)
    except (LensValidationError, ValueError, OSError, sqlite3.Error) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
