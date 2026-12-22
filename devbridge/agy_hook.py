#!/usr/bin/env python3
"""agy PreToolUse hook for devbridge (register it in agy's hooks config).

Stdlib only: agy runs this as a plain command, not inside the devbridge venv.
Only acts on agy runs started by devbridge (DEVBRIDGE_CHANNEL_ID in env);
interactive agy sessions are left alone.

- Always: block subagents / swarms (each one burns the main agent's quota as a full agent).
- Eco / exhausted mode (<state>/agy-mode.json): reply-only. Allow reading and
  delegation (`bg-task` / the configured worker command), deny editing and other commands.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

STATE_DIR = Path(
    os.environ.get("DEVBRIDGE_STATE_DIR") or (Path(__file__).resolve().parent.parent / ".state")
).expanduser()
MODE_FILE = STATE_DIR / "agy-mode.json"
HOOK_LOG = STATE_DIR / "agy-hook.log"


def _worker_prefix() -> str:
    raw = (os.environ.get("DEVBRIDGE_BG_WORKER_CMD") or "ai-worker").strip().split()
    return (Path(raw[0]).name if raw else "ai-worker") + " "


SUBAGENT_RE = re.compile(r"subagent|swarm", re.IGNORECASE)
READ_TOOLS = {
    "view_file", "read_file", "list_dir", "grep_search", "find_by_name",
    "search_web", "read_url_content", "view_file_outline", "view_code_item",
}
DELEGATE_PREFIXES = tuple(dict.fromkeys(("bg-task ", "ai-worker ", _worker_prefix())))
READONLY_CMD_PREFIXES = (
    "git status", "git log", "git diff", "git show", "ls", "cat ", "head ", "tail ",
    "wc ", "grep ", "rg ", "systemctl status", "systemctl is-active", "journalctl ",
    "bg-task list", "bg-task status", "ai-worker --status", "df ", "free", "uptime",
)
SHELL_META_RE = re.compile(r"[;&|><`$]")

DELEGATE_HINT = (
    "重い作業は `bg-task run --title \"<名前>\" --worker auto --prompt \"<指示>\"` で裏ワーカーに委任してください。"
)


def decide(tool: str, args: dict, mode: str) -> tuple[str, str]:
    if SUBAGENT_RE.search(tool):
        return "deny", "devbridge: サブエージェント/スウォームはメインエージェントの利用枠を大量に消費するため禁止です。" + DELEGATE_HINT
    if mode not in ("eco", "exhausted"):
        return "allow", ""
    if tool in READ_TOOLS:
        return "allow", ""
    if tool == "run_command":
        cmd = " ".join(str(args.get("CommandLine") or args.get("command") or "").split())
        if cmd.startswith(DELEGATE_PREFIXES):
            return "allow", ""
        if cmd.startswith(READONLY_CMD_PREFIXES) and not SHELL_META_RE.search(cmd):
            return "allow", ""
    return "deny", (
        "devbridge: メインエージェントの残量が少ないため省エネ（応答のみ）モードです。"
        "読み取りと委任以外のツールは使えません。" + DELEGATE_HINT
    )


def main() -> int:
    if not os.environ.get("DEVBRIDGE_CHANNEL_ID"):
        print("{}")
        return 0
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        print("{}")
        return 0
    call = payload.get("toolCall") or {}
    tool = str(call.get("name") or "")
    args = call.get("args") if isinstance(call.get("args"), dict) else {}
    try:
        mode = json.loads(MODE_FILE.read_text(encoding="utf-8")).get("mode", "normal")
    except (OSError, ValueError):
        mode = "normal"
    decision, reason = decide(tool, args, mode)
    if decision == "deny":
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            with open(HOOK_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps({
                    "at": time.strftime("%Y-%m-%d %H:%M:%S"), "mode": mode, "tool": tool,
                    "channel": os.environ.get("DEVBRIDGE_CHANNEL_NAME"),
                    "args": str(args)[:200],
                }, ensure_ascii=False) + "\n")
        except OSError:
            pass
        print(json.dumps({"decision": "deny", "reason": reason}, ensure_ascii=False))
    else:
        print("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
