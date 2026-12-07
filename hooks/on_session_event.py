#!/usr/bin/env python3
"""接收宿主的生命周期事件并快速入队。"""

import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from archive_queue import Queue, authorized_project, config, state_root
from transcripts import SESSION, roots_for, within


def receive(root, agent, payload):
    event, cause = payload.get("hook_event_name"), payload.get("reason")
    if agent not in ("codex-cli", "claude-cli") or event not in ("SessionEnd", "PreCompact"):
        return None
    session_id, locator, cwd = (payload.get(key) for key in ("session_id", "transcript_path", "cwd"))
    if not all(isinstance(item, str) and item for item in (session_id, locator, cwd)):
        return None
    if not SESSION.fullmatch(session_id):
        return None
    settings = config(root)
    project = authorized_project(settings, cwd, agent)
    if project is None:
        return None
    path = Path(locator)
    roots = roots_for(settings, agent)
    if not within(path, roots) or not within(path.resolve(), roots) or path.suffix != ".jsonl":
        return None
    if event == "PreCompact":
        if not settings["projects"][str(project)].get("archive_on_compaction"):
            return None
        reason = "context_compaction"
    elif agent == "claude-cli" and cause in ("clear", "logout", "resume", "prompt_input_exit"):
        reason = "session_end"
    else:
        reason = "unknown"
    return Queue(root).enqueue(agent, session_id, project, path, event, reason)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--state-dir")
    args = parser.parse_args()
    if os.environ.get("ICONTEXT_INTERNAL_RUNNER") == "1":
        return 0
    try:
        raw = sys.stdin.buffer.read(65537)
        if len(raw) <= 65536:
            value = json.loads(raw)
            if isinstance(value, dict):
                receive(state_root(args.state_dir), args.agent, value)
    except (OSError, ValueError, KeyError, sqlite3.Error):
        # 宿主退出不应因后台状态错误变慢或中断，stderr 不回显载荷。
        print("iContext: 未能接收归档事件", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
