#!/usr/bin/env pythonw
"""Manual launcher for the AgentCost Lens floating window.

Used by the desktop shortcut and safe to double-click:

* existing HUD window -> restore it and bring it to the foreground;
* otherwise -> start the real DSH-mode HUD using ``hud-launch.json``.

When started from a DSH terminal, ``DSH_SESSION_ID`` overrides the saved
session filter. A regular desktop click uses the session saved by the latest
``scripts/import_dsh_usage.py --watch`` process.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

WINDOW_TITLE = "AgentCost Lens"
LAUNCH_CONFIG = ROOT / ".agentcost-out" / "real" / "hud-launch.json"
DEFAULT_DB = ROOT / ".agentcost-out" / "real" / "dsh.sqlite3"
DEFAULT_PRICES = ROOT / "prices" / "deepseek-cn.toml"


def _resolve_path(value: str | Path | None, default: Path) -> Path:
    if not value:
        return default
    path = Path(value).expanduser()
    return path if path.is_absolute() else ROOT / path


def resolve_options(config_path: Path, session_override: str | None, interval: float) -> tuple[list[str], dict[str, object]]:
    saved: dict[str, object] = {}
    if config_path.is_file():
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                saved = loaded
        except Exception:
            saved = {}
    db_path = _resolve_path(str(saved.get("db") or ""), DEFAULT_DB)
    prices_path = _resolve_path(str(saved.get("prices") or ""), DEFAULT_PRICES)
    environment_session = os.environ.get("DSH_SESSION_ID") or ""
    session = session_override or environment_session or str(saved.get("session_id") or "")
    sync_session = environment_session or str(saved.get("sync_session_id") or "") or session
    args = ["floating", "--db", str(db_path), "--prices", str(prices_path), "--interval", str(interval)]
    if session:
        args += ["--session", session]
    info = {
        "db": str(db_path),
        "prices": str(prices_path),
        "session_id": session,
        "sync_session_id": sync_session,
        "interval": interval,
        "config": str(config_path),
    }
    return args, info


def activate_existing_window() -> bool:
    """Restore/focus an existing HUD; never create a second window."""

    if os.name != "nt":
        return False
    try:
        import ctypes

        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, WINDOW_TITLE)
        if not hwnd:
            return False
        SW_RESTORE = 9
        HWND_TOPMOST = -1
        SWP_NOMOVE = 0x0002
        SWP_NOSIZE = 0x0001
        SWP_SHOWWINDOW = 0x0040
        user32.ShowWindow(hwnd, SW_RESTORE)
        user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def show_error(message: str) -> None:
    try:
        import ctypes

        if os.name == "nt":
            ctypes.windll.user32.MessageBoxW(None, message, WINDOW_TITLE, 0x20)
            return
    except Exception:
        pass
    print(message, file=sys.stderr)


def _python(console: bool) -> Path:
    candidate = ROOT / ".venv" / "Scripts" / ("python.exe" if console else "pythonw.exe")
    if candidate.is_file():
        return candidate
    return Path(sys.executable)


def _detached_flags() -> int:
    if os.name != "nt":
        return 0
    return (
        int(getattr(subprocess, "DETACHED_PROCESS", 0))
        | int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        | int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    )


def ensure_database(info: dict[str, object]) -> bool:
    """Rebuild a missing real ledger from DSH session logs before opening."""

    db = Path(str(info["db"]))
    if db.is_file() and db.stat().st_size > 0:
        return True
    try:
        db.parent.mkdir(parents=True, exist_ok=True)
        command = [
            str(_python(True)),
            str(ROOT / "scripts" / "import_dsh_usage.py"),
            "--db",
            str(db),
        ]
        if info.get("sync_session_id"):
            command += ["--session", str(info["sync_session_id"])]
        completed = subprocess.run(
            command,
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=180,
            creationflags=0x08000000 if os.name == "nt" else 0,  # CREATE_NO_WINDOW
            check=False,
        )
        return completed.returncode == 0 and db.is_file() and db.stat().st_size > 0
    except Exception:
        return False


def ensure_sync(info: dict[str, object]) -> bool:
    """Start a detached usage watcher; a Windows mutex suppresses duplicates."""

    sync_session = info.get("sync_session_id") or info.get("session_id")
    if not sync_session:
        return False
    command = [
        str(_python(False)),
        str(ROOT / "scripts" / "import_dsh_usage.py"),
        "--db",
        str(info["db"]),
        "--session",
        str(sync_session),
        "--watch",
        "5",
    ]
    try:
        log_path = Path(str(info["db"])).expanduser().parent / "sync.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        environment = dict(os.environ)
        environment["PYTHONIOENCODING"] = "utf-8"
        with open(log_path, "ab", buffering=0) as log:
            subprocess.Popen(
                command,
                cwd=ROOT,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                close_fds=True,
                creationflags=_detached_flags(),
                env=environment,
            )
        return True
    except Exception:
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="打开或唤起 AgentCost Lens 悬浮窗")
    parser.add_argument("--config", default=str(LAUNCH_CONFIG))
    parser.add_argument("--session", help="override the session filter")
    parser.add_argument("--interval", type=float, default=10.0)
    parser.add_argument("--dry-run", action="store_true", help="print resolved options and exit")
    parser.add_argument("--no-sync", action="store_true", help="只打开窗口，不自动启动 usage 同步")
    args = parser.parse_args(argv)
    command, info = resolve_options(Path(args.config).expanduser(), args.session, args.interval)
    if args.dry_run:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0
    if not args.no_sync:
        ensure_database(info)
        ensure_sync(info)
    if activate_existing_window():
        return 0
    from agentcost_lens.cli import main as cli_main

    code = cli_main(command)
    if code not in (0, None):
        show_error(
            f"AgentCost Lens 悬浮窗没有成功打开（退出码 {code}）。\n"
            "可以在项目目录的终端运行以下命令查看详细错误：\n"
            ".venv\\Scripts\\python.exe scripts\\open_hud.pyw --dry-run"
        )
    return int(code or 0)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:  # pragma: no cover - depends on desktop environment
        show_error(f"无法打开 AgentCost Lens 悬浮窗：{type(exc).__name__}: {exc}")
        raise SystemExit(1)
