#!/usr/bin/env python3
"""agy PreToolUse hook for devbridge = borrow checker (registered in ~/.gemini/config/hooks.json).

STDLIB ONLY: agy runs this as a plain `python3 <path>` command, not inside the venv.
It imports only `devbridge.ownership`, `devbridge.approval` and `devbridge.audit`
(all stdlib-only). If approval/audit fail to import the hook still works (no
approvals => plain borrow check, logging falls back to agy-hook.log).
Only acts on agy runs started by devbridge (DEVBRIDGE_CHANNEL_ID in env);
interactive agy sessions are left alone.

- Always: block subagents / swarms (each one burns Neon quota as a full agent).
- Ownership: write tools (`write_file`, `edit_file`, `replace_file_content`,
  `multi_replace_file_content`) are checked against ownership.json + live ops-locks.
- Privileged shell (`sudo`, `systemctl stop/restart/...`, `crontab`, `pkill`, ...) is
  denied for every domain except the control domain -> `ops-req submit --to <control>`.
- Human approval gate: a denial that is NOT caused by a live ops-lock can be lifted
  by an active ApprovalGrant (approval.py) matching domain + realpath + action
  (`write` / `protected_write` / `exec`). The grant use is consumed and audited.
- Governance state (approvals.json / audit.jsonl and their locks) and the approval
  CLI are off-limits to *every* agent domain (no self-approval).
- Eco mode (.state/neon-mode.json): reply-only. Allow reading and delegation
  (`bg-task` / `ai-worker`), deny editing and other commands.
- Every DENY (and the control domain's owner_only warnings) is appended to
  .state/agy-hook.log; DENY / WARN / approval-allow / mutating ALLOW events also go
  to the structured audit log (.state/audit.jsonl).
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from devbridge.ownership import (  # noqa: E402  (path bootstrap above)
    OWNER_ONLY,
    check_write_access,
    control_domain,
    is_control_domain,
    lock_conflict,
    load_active_locks,
    load_ownership,
    norm_path,
    _lock_msg,
    path_within,
    protected_match,
    resolve_domain,
)

try:  # optional layers: never let them brick the hook
    from devbridge import approval as _approval  # noqa: E402
except Exception:  # pragma: no cover - defensive
    _approval = None  # type: ignore[assignment]
try:
    from devbridge import audit as _audit  # noqa: E402
except Exception:  # pragma: no cover - defensive
    _audit = None  # type: ignore[assignment]

STATE_DIR = Path(os.environ.get("DEVBRIDGE_STATE_DIR") or (ROOT / ".state"))
MODE_FILE = STATE_DIR / "neon-mode.json"
HOOK_LOG = STATE_DIR / "agy-hook.log"

SUBAGENT_RE = re.compile(r"subagent|swarm", re.IGNORECASE)
READ_TOOLS = {
    "view_file", "read_file", "list_dir", "grep_search", "find_by_name",
    "search_web", "read_url_content", "view_file_outline", "view_code_item",
}
WRITE_TOOLS = {"write_file", "edit_file", "replace_file_content", "multi_replace_file_content"}
PATH_ARG_KEYS = ("Path", "TargetFile", "path", "file_path", "AbsolutePath", "target_file")
DELEGATE_PREFIXES = ("bg-task ", "ai-worker ", "ops-loop ")
READONLY_CMD_PREFIXES = (
    "git status", "git log", "git diff", "git show", "ls", "cat ", "head ", "tail ",
    "wc ", "grep ", "rg ", "systemctl status", "systemctl is-active", "journalctl ",
    "bg-task list", "bg-task status", "ai-worker --status", "df ", "free", "uptime",
    "ops-req list", "ops-req show", "ops-lock list", "ops-loop status", "ops-audit ",
)
SHELL_META_RE = re.compile(r"[;&|><`$]")

# Privileged / host-wide commands: only the control domain may run them (others need an approval).
_SEG = r"""(?:^|[;&|(`"']\s*|\$\(\s*|\b(?:then|do|else|exec|env|nohup|xargs|timeout\s+\S+)\s+)"""
PRIVILEGED_RE = re.compile(
    _SEG + r"(?:"
    r"sudo\b|doas\b|su\s+-|"
    r"systemctl\s+(?:--\S+\s+)*(?:stop|restart|start|reload|disable|enable|mask|unmask|kill|daemon-reload|edit|link|isolate|reboot|poweroff)\b|"
    r"service\s+\S+\s+(?:stop|restart|start|reload)\b|"
    r"crontab\s+(?!-l\b)|"
    r"pkill\b|killall\b|kill\s+-(?:9|KILL|s)\b|"
    r"reboot\b|shutdown\b|poweroff\b|halt\b|"
    r"ufw\s|iptables\s|nft\s|"
    r"apt(?:-get)?\s+(?:install|remove|purge|upgrade|dist-upgrade|autoremove)\b|"
    r"docker\s+(?:stop|kill|rm|restart)\b"
    r")",
    re.IGNORECASE,
)
WRITE_OP_RE = re.compile(
    r"(?:>{1,2}|\btee\b|\brm\b|\bmv\b|\bcp\b|\binstall\b|\bsed\s+(?:-\S*\s+)*-i|\bchmod\b|\bchown\b|"
    r"\btruncate\b|\bln\b|\brsync\b|\bsqlite3\b|\bgit\s+(?:-C\s+\S+\s+)?(?:commit|reset|checkout|clean|push|pull|merge|rebase|stash)\b)"
)
PATH_TOKEN_RE = re.compile(r"(?:~|/)[\w./@+~-]*")

# Agents must never mint their own approvals or rewrite the audit trail.
APPROVAL_CLI_RE = re.compile(r"devbridge[./]approval(?:\.py)?\b|\bdevbridge-approval\b")
APPROVAL_MUTATE_RE = re.compile(r"\b(?:grant|revoke|approve|deny|consume)\b")
GOVERNANCE_NAMES = ("approvals.json", "audit.jsonl")

DELEGATE_HINT = (
    "重い作業は `bg-task run --title \"<名前>\" --worker auto --prompt \"<指示>\"` で ai-worker に委任してください。"
)
PRIV_HINT = (
    "devbridge borrow-check: 高位権限コマンド（sudo / systemctl stop・restart・enable・disable / crontab / pkill / "
    "killall 等）は `{ctl}` ドメインのみ実行できます。必要なら "
    "`ops-req submit --to {ctl} --title \"<件名>\" --body \"<実行したいコマンドと理由>\"` で通達してください。"
)


def approval_hint(ctl: str, action: str, path: str | None) -> str:
    tgt = f" --path {path}" if path else ""
    return (
        "\nオーナー承認で一時的に許可できます: "
        f"`ops-req submit --to {ctl} --title \"承認依頼: <件名>\" --body \"<理由>\"{tgt} --action {action}` "
        "→ オーナーが Discord で `!approve <REQ-ID>`（却下は `!deny <REQ-ID> <理由>`）。"
        "承認後に同じ操作を再実行してください。"
    )


@dataclass
class HookContext:
    channel_id: str = ""
    parent_channel_id: str = ""
    channel_name: str = ""
    domain_hint: str = ""
    cwd: str = ""
    ownership: dict[str, Any] = field(default_factory=dict)
    locks: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    approvals: list[dict[str, Any]] = field(default_factory=list)  # grants consumed by this call
    use_approvals: bool = True
    approvals_file: Path | None = None

    @property
    def domain(self) -> str | None:
        return resolve_domain(self.channel_id, self.parent_channel_id, self.ownership, fallback=self.domain_hint)

    @classmethod
    def from_env(cls) -> "HookContext":
        return cls(
            channel_id=os.environ.get("DEVBRIDGE_CHANNEL_ID", ""),
            parent_channel_id=os.environ.get("DEVBRIDGE_PARENT_CHANNEL_ID", ""),
            channel_name=os.environ.get("DEVBRIDGE_CHANNEL_NAME", ""),
            domain_hint=os.environ.get("DEVBRIDGE_DOMAIN", ""),
            cwd=os.getcwd(),
            ownership=load_ownership(),
            locks=load_active_locks(),
        )


def _cmd_of(args: dict) -> str:
    return " ".join(str(args.get("CommandLine") or args.get("command") or args.get("Command") or "").split())


def target_paths(args: dict) -> list[str]:
    out: list[str] = []
    for k in PATH_ARG_KEYS:
        v = args.get(k)
        if isinstance(v, str) and v.strip():
            out.append(v.strip())
    for k in ("Paths", "paths", "TargetFiles"):
        v = args.get(k)
        if isinstance(v, list):
            out.extend(str(x) for x in v if str(x).strip())
    return list(dict.fromkeys(out))


def _command_path_tokens(cmd: str) -> list[str]:
    try:
        toks = shlex.split(cmd, posix=True)
    except ValueError:
        toks = cmd.split()
    found: list[str] = []
    for t in toks:
        for m in PATH_TOKEN_RE.finditer(t):
            s = m.group(0)
            if len(s) > 1:
                found.append(s)
    return found


def _governance_files(ctx: HookContext) -> list[str]:
    files: list[str] = []
    if _approval is not None:
        files.append(str(Path(ctx.approvals_file or _approval.APPROVALS_FILE)))
    if _audit is not None:
        files.append(str(_audit.AUDIT_FILE))
    files += [str(STATE_DIR / n) for n in GOVERNANCE_NAMES]
    out: list[str] = []
    for f in dict.fromkeys(files):
        n = norm_path(f)
        out += [n, n + ".lock", n + ".1"]
    return out


def is_governance_path(path: str, ctx: HookContext) -> bool:
    return any(path == g or path_within(path, g) for g in _governance_files(ctx))


def _find_grant(ctx: HookContext, path: str | None, action: str, command: str | None = None) -> Any:
    if not ctx.use_approvals or _approval is None or not ctx.domain:
        return None
    try:
        return _approval.check_approval(ctx.domain, path, action, command=command,
                                        cwd=ctx.cwd or None, path=ctx.approvals_file)
    except Exception:  # corrupted approvals.json => no approval, never crash
        return None


def _consume(ctx: HookContext, needed: list[tuple[str | None, str, str | None]]) -> bool:
    """Consume one use per (path, action, command). False if any grant vanished meanwhile."""
    if _approval is None:
        return False
    for path, action, command in needed:
        try:
            g = _approval.use_approval(ctx.domain, path, action, command=command,
                                       cwd=ctx.cwd or None, path=ctx.approvals_file)
        except Exception:
            g = None
        if g is None:
            return False
        ctx.approvals.append({"grant_id": g.grant_id, "path": path, "action": action,
                              "used": g.used_count, "max_uses": g.max_uses})
    return True


def check_ownership(tool: str, args: dict, ctx: HookContext) -> tuple[str, str]:
    """Borrow check for write tools and privileged / protected shell commands (+ approval gate)."""
    ctl = control_domain(ctx.ownership)
    if tool in WRITE_TOOLS:
        paths = target_paths(args)
        needed: list[tuple[str | None, str, str | None]] = []
        for p in paths:
            npath = norm_path(p, ctx.cwd or None)
            if is_governance_path(npath, ctx):
                return "deny", (
                    f"devbridge governance: `{npath}` は承認/監査の状態ファイルです。"
                    "エージェントからは編集できません（承認はオーナーの `!approve` のみ）。"
                )
            d = check_write_access(
                ctx.channel_id, ctx.parent_channel_id, p, ctx.locks,
                data=ctx.ownership, domain_hint=ctx.domain_hint, cwd=ctx.cwd or None,
            )
            if not d.allowed:
                # someone is actively editing: approvals never override a live ops-lock
                lk = d.lock or lock_conflict(npath, ctx.locks, ctx.channel_id)
                if lk is not None:
                    return "deny", d.reason if d.lock else (d.reason + "\n" + _lock_msg(lk))
                action = "protected_write" if d.owner == OWNER_ONLY else "write"
                if _find_grant(ctx, npath, action) is None:
                    return "deny", d.reason + approval_hint(ctl, action, npath)
                needed.append((npath, action, None))
                continue
            if d.warning:
                ctx.warnings.append(f"{d.warning} path={npath}")
        if needed and not _consume(ctx, needed):
            return "deny", "devbridge approval: 承認トークンが直前に失効/使い切りになりました。" + approval_hint(ctl, needed[0][1], needed[0][0])
        return "allow", ""

    if tool == "run_command":
        cmd = _cmd_of(args)
        if not cmd:
            return "allow", ""
        if APPROVAL_CLI_RE.search(cmd) and APPROVAL_MUTATE_RE.search(cmd):
            return "deny", "devbridge governance: 承認トークンの発行・取消はオーナー専用です（Discord の `!approve` / `!deny`）。"
        if WRITE_OP_RE.search(cmd):
            for tok in _command_path_tokens(cmd):
                if is_governance_path(norm_path(tok, ctx.cwd or None), ctx):
                    return "deny", "devbridge governance: 承認/監査の状態ファイルはエージェントから変更できません。"
        is_ctl = is_control_domain(ctx.domain, ctx.ownership)
        needed = []
        if PRIVILEGED_RE.search(cmd):
            if not is_ctl:
                cwd = ctx.cwd or None
                if _find_grant(ctx, cwd, "exec", cmd) is None:
                    return "deny", PRIV_HINT.format(ctl=ctl) + approval_hint(ctl, "exec", cwd)
                needed.append((cwd, "exec", cmd))
            else:
                ctx.warnings.append(f"privileged command by {ctl}: {cmd[:160]}")
        if not is_ctl and WRITE_OP_RE.search(cmd):
            for tok in _command_path_tokens(cmd):
                npath = norm_path(tok, ctx.cwd or None)
                prot = protected_match(npath, ctx.ownership)
                if prot:
                    lk = lock_conflict(npath, ctx.locks, ctx.channel_id)
                    if lk is not None:
                        return "deny", "devbridge borrow-check: " + _lock_msg(lk)
                    if _find_grant(ctx, npath, "protected_write") is None:
                        return "deny", (
                            f"devbridge borrow-check: `{prot}` はオーナー専用の本番領域です。"
                            f"`{ctx.domain or '未登録'}` からの変更系コマンドは拒否されました。"
                            f"必要なら `ops-req submit --to {ctl} ...` で通達してください。"
                        ) + approval_hint(ctl, "protected_write", npath)
                    needed.append((npath, "protected_write", None))
        if needed and not _consume(ctx, needed):
            return "deny", "devbridge approval: 承認トークンが直前に失効/使い切りになりました。" + approval_hint(ctl, needed[0][1], needed[0][0])
    return "allow", ""


def eco_decision(tool: str, args: dict, mode: str) -> tuple[str, str]:
    if mode not in ("eco", "exhausted"):
        return "allow", ""
    if tool in READ_TOOLS:
        return "allow", ""
    if tool == "run_command":
        cmd = _cmd_of(args)
        if cmd.startswith(DELEGATE_PREFIXES):
            return "allow", ""
        if cmd.startswith(READONLY_CMD_PREFIXES) and not SHELL_META_RE.search(cmd):
            return "allow", ""
    return "deny", (
        "devbridge: Neon の残量が少ないため省エネ（応答のみ）モードです。"
        "読み取りと委任以外のツールは使えません。" + DELEGATE_HINT
    )


def decide(tool: str, args: dict, mode: str, ctx: HookContext | None = None) -> tuple[str, str]:
    if SUBAGENT_RE.search(tool):
        return "deny", "devbridge: サブエージェント/スウォームは Neon の枠を大量に消費するため禁止です。" + DELEGATE_HINT
    # eco first: an eco-mode denial must not burn an approval use
    eco = eco_decision(tool, args, mode)
    if eco[0] == "deny":
        return eco
    if ctx is not None:
        decision, reason = check_ownership(tool, args, ctx)
        if decision == "deny":
            return decision, reason
    return "allow", ""


def _safe_args_summary(tool: str, args: dict) -> str:
    """Never log file contents: only paths / command line."""
    if tool == "run_command":
        return _cmd_of(args)[:200]
    paths = target_paths(args)
    return ", ".join(paths)[:200] if paths else ",".join(sorted(args.keys()))[:200]


def audit_decision(tool: str, args: dict, ctx: HookContext | None, decision: str, reason: str, mode: str) -> None:
    """Structured audit (never raises). Read-only tools that are allowed are not logged."""
    if _audit is None:
        return
    if decision == "allow" and tool not in WRITE_TOOLS and tool != "run_command" and not (ctx and ctx.approvals):
        return
    try:
        base = dict(
            domain=ctx.domain if ctx else None,
            channel_id=os.environ.get("DEVBRIDGE_CHANNEL_ID") or (ctx.channel_id if ctx else None),
            actor=os.environ.get("DEVBRIDGE_CHANNEL_NAME") or "agy",
            action=tool,
            target=_safe_args_summary(tool, args),
        )
        meta = {"mode": mode, "parent_channel_id": ctx.parent_channel_id if ctx else None}
        if ctx and ctx.approvals:
            meta["approvals"] = ctx.approvals
        _audit.safe_log_event("access", decision=decision,
                              reason=reason or ("approval" if ctx and ctx.approvals else None), meta=meta, **base)
        for w in (ctx.warnings if ctx and decision == "allow" else []):
            _audit.safe_log_event("access", decision="warn", reason=w, meta={"mode": mode}, **base)
    except Exception:  # pragma: no cover - defensive
        pass


def write_log(entry: dict[str, Any]) -> None:
    try:
        HOOK_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(HOOK_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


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
    try:
        ctx: HookContext | None = HookContext.from_env()
    except Exception:  # broken ownership.json must not brick every agy run
        ctx = None
    decision, reason = decide(tool, args, mode, ctx)
    base = {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "mode": mode,
        "tool": tool,
        "channel": os.environ.get("DEVBRIDGE_CHANNEL_NAME"),
        "channel_id": os.environ.get("DEVBRIDGE_CHANNEL_ID"),
        "domain": ctx.domain if ctx else None,
        "args": _safe_args_summary(tool, args),
    }
    audit_decision(tool, args, ctx, decision, reason, mode)
    if decision == "deny":
        write_log({**base, "decision": "deny", "reason": reason[:300]})
        print(json.dumps({"decision": "deny", "reason": reason}, ensure_ascii=False))
    else:
        for w in (ctx.warnings if ctx else []):
            write_log({**base, "decision": "warn", "reason": w[:300]})
        for ap in (ctx.approvals if ctx else []):
            write_log({**base, "decision": "allow-approved", "reason": f"grant {ap.get('grant_id')} {ap.get('action')}"})
        print("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
