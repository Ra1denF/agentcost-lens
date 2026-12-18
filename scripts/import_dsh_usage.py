#!/usr/bin/env python3
"""Import real DSH usage into an AgentCost Lens database (metadata only).

Usage:
    python scripts/import_dsh_usage.py --db PATH [--session ID] [--watch 5]

The Node bridge extracts measured token counts from local DSH session logs.
This script prices each call with the DSH usage plugin's DeepSeek CNY schedule
(peak/off-peak) and inserts usage-only RequestRecords. It never copies prompt,
response, tool content or tool schema data.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from agentcost_lens.db import Database  # noqa: E402
from agentcost_lens.dsh_usage import import_dsh_metadata, scope_cost_cny  # noqa: E402

# pythonw (the shortcut's background watcher) starts with stdout/stderr = None.
# Avoid a print() crash that would silently stop the sync after its first pass.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = sys.stdout
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    except Exception:
        pass

_watch_mutex: int | None = None


def _acquire_watch_mutex(db_path: Path, session: str | None) -> bool:
    """Allow one background watcher per (database, session) on Windows."""

    global _watch_mutex
    if os.name != "nt":
        return True
    try:
        import ctypes

        digest = hashlib.sha1(
            f"{db_path.resolve()}|{session or '*'}|usage-watch".encode("utf-8")
        ).hexdigest()[:20]
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, f"Local\\AgentCostLensDshWatcher-{digest}")
        if not handle:
            return True
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return False
        _watch_mutex = handle
        return True
    except Exception:
        return True


def run_bridge(
    node: str, session: str | None, dsh_home: str | None
) -> tuple[list[dict], dict, dict[str, str]]:
    command = [node, str(ROOT / "scripts" / "dsh_usage_bridge.mjs")]
    if session:
        command += ["--session", session]
    if dsh_home:
        command += ["--dsh-home", dsh_home]
    env = dict(os.environ)
    if Path(node).name.lower().startswith("deepseek harness"):
        env.setdefault("ELECTRON_RUN_AS_NODE", "1")
    proc = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or f"node exited {proc.returncode}").strip()[:500])
    data = json.loads(proc.stdout)
    if isinstance(data, list):  # bridge v1 compatibility: usage only, no tool sets
        return data, {}, {}
    if not isinstance(data, dict) or not isinstance(data.get("records"), list):
        raise RuntimeError("DSH bridge did not return {records, tool_sets, session_titles}")
    tool_sets = data.get("tool_sets")
    titles = data.get("session_titles")
    return (
        data["records"],
        tool_sets if isinstance(tool_sets, dict) else {},
        titles if isinstance(titles, dict) else {},
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Import real DSH usage into AgentCost Lens (CNY, usage-only)")
    parser.add_argument("--db", default=str(ROOT / ".agentcost-out" / "real" / "dsh.sqlite3"))
    parser.add_argument("--session", help="only this DSH session id; omit to import all local DSH sessions")
    parser.add_argument("--dsh-home", help="DSH home (defaults to DSH_HOME or ~/.dsh)")
    parser.add_argument("--node", default=shutil.which("node") or "node", help="Node 22.15+/24 executable")
    parser.add_argument("--watch", type=float, default=0, help="keep syncing every N seconds (0 = one-shot)")
    args = parser.parse_args(argv)
    if args.watch < 0:
        parser.error("--watch must be non-negative")
    if args.watch and not _acquire_watch_mutex(Path(args.db).expanduser(), args.session):
        print("已有相同数据库 / 会话的 DSH usage 同步进程在运行，本次跳过重复启动。", flush=True)
        return 0
    db = Database(Path(args.db).expanduser())
    if args.watch and args.session:
        # Remember the live sync target so the desktop shortcut's manual HUD
        # launcher opens the current session without needing DSH env vars.
        try:
            launch_config = Path(args.db).expanduser().resolve().parent / "hud-launch.json"
            saved: dict[str, object] = {}
            if launch_config.is_file():
                try:
                    loaded = json.loads(launch_config.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        saved = loaded
                except Exception:
                    saved = {}
            saved.update(
                {
                    "db": str(Path(args.db).expanduser().resolve()),
                    "prices": str((ROOT / "prices" / "deepseek-cn.toml").resolve()),
                    "sync_session_id": args.session,
                }
            )
            # Keep an explicit HUD view selection (picked from the window) if
            # present; otherwise default the view to the sync target.
            if "session_id" not in saved:
                saved["session_id"] = args.session
            launch_config.write_text(
                json.dumps(saved, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass
    first = True
    last_state: str | None = None
    last_pause_message = 0.0
    try:
        while True:
            if not db.is_capture_enabled():
                if last_state != "paused" or time.monotonic() - last_pause_message >= 60:
                    print("采集开关已关闭（本数据库）：跳过真实 usage 同步；DSH 侧消费仍会继续。", flush=True)
                    last_pause_message = time.monotonic()
                last_state = "paused"
                if not args.watch:
                    break
                time.sleep(args.watch)
                continue
            try:
                items, tool_sets, session_titles = run_bridge(args.node, args.session, args.dsh_home)
                stats = import_dsh_metadata(db, items, session_id=args.session, tool_sets=tool_sets)
                db.set_session_titles(session_titles)
                count, total_cost = scope_cost_cny(db, session_id=args.session)
            except Exception as exc:
                print(f"DSH usage 同步失败：{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                if not args.watch:
                    return 1
                last_state = "error"
                time.sleep(args.watch)
                continue
            now = datetime.now(timezone.utc).astimezone().strftime("%H:%M:%S")
            if first or stats["inserted"] > 0 or last_state != "ok":
                print(
                    f"[{now}] DSH 真实 usage 已同步 · 新增 {stats['inserted']} 条"
                    f"（已有 {stats['skipped']} 条）· 范围 {count} 条请求 / ¥{total_cost:.6f} CNY"
                    + (f" · 会话 {args.session}" if args.session else " · 全部 DSH 会话"),
                    flush=True,
                )
            first = False
            last_state = "ok"
            if not args.watch:
                break
            time.sleep(args.watch)
    except KeyboardInterrupt:
        print("已停止 DSH usage 同步。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
