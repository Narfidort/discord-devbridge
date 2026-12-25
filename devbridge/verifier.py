"""Post-run verification gate (Deterministic Verification Loop).

After an agent claims "done", devbridge runs the project's verification commands
(tests / lint / type-check / build) itself — the agent's own report is never
trusted. A failure produces structured feedback that is sent back to the agent
("差し戻し") and a short Discord summary for the owner.

    res = run_verification("/srv/proj", ["pytest -q", "ruff check ."], timeout_sec=180)
    fb = format_verification_feedback(res)
    fb.agent_prompt     # -> re-prompt the agent with the failing command + output excerpt
    fb.discord_summary  # -> ≤48 cols per line, Markdown 101

Guarantees:
- commands run sequentially in `cwd` with a *total* time budget; each command gets
  the remaining budget and the whole process group is killed on timeout;
- stdout+stderr are merged, ANSI-stripped, secret-masked and trimmed head+tail;
- `stop_on_first_failure=True` (default) stops at the first failing command,
  `False` runs everything and collects every failure in `failures`;
- a deterministic environment (`CI=1`, `NO_COLOR=1`, `PYTHONHASHSEED=0`, ...).
"""
from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, NamedTuple, Sequence

from .audit import fit_width, mask_secrets, safe_log_event

DEFAULT_TIMEOUT = 180
MAX_EXCERPT = 3000
TIMEOUT_EXIT = 124
NOT_FOUND_EXIT = 127
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
DETERMINISTIC_ENV = {
    "CI": "1",
    "NO_COLOR": "1",
    "TERM": "dumb",
    "PYTHONHASHSEED": "0",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONUNBUFFERED": "1",
    "PAGER": "cat",
    "GIT_PAGER": "cat",
}
# never leak the bridge's own credentials into project test runs
_STRIP_ENV_PREFIXES = ("DISCORD_", "ANTHROPIC_", "OPENAI_", "GEMINI_")
_STRIP_ENV_KEYS = ("DEVBRIDGE_CHANNEL_ID", "DEVBRIDGE_PARENT_CHANNEL_ID")


@dataclass
class CommandFailure:
    command: str
    exit_code: int | None
    output_excerpt: str
    timed_out: bool = False


@dataclass
class VerificationResult:
    passed: bool
    commands_run: list[str]
    failed_command: str | None
    exit_code: int | None
    output_excerpt: str
    duration_sec: float
    timestamp: float
    timed_out: bool = False
    failures: list[CommandFailure] = field(default_factory=list)
    cwd: str = ""
    skipped: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class VerificationFeedback(NamedTuple):
    agent_prompt: str
    discord_summary: str


# ------------------------------------------------------------------ helpers

def _cmd_str(cmd: str | Sequence[str]) -> str:
    return cmd if isinstance(cmd, str) else shlex.join([str(c) for c in cmd])


def trim_output(text: str, limit: int = MAX_EXCERPT) -> str:
    """Strip ANSI, mask secrets, keep head + tail (the tail usually holds the failure)."""
    t = _ANSI_RE.sub("", text or "").replace("\r\n", "\n").replace("\r", "\n")
    t = mask_secrets(t).strip()
    if len(t) <= limit:
        return t
    head = limit // 3
    tail = limit - head - 40
    omitted = len(t) - head - tail
    return f"{t[:head].rstrip()}\n…（{omitted} 文字省略）…\n{t[-tail:].lstrip()}"


def _build_env(extra: dict[str, str] | None) -> dict[str, str]:
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(_STRIP_ENV_PREFIXES) and k not in _STRIP_ENV_KEYS
    }
    env.update(DETERMINISTIC_ENV)
    env.update(extra or {})
    return env


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            return
        try:
            proc.wait(timeout=3)
            return
        except subprocess.TimeoutExpired:
            continue


def _run_one(cmd: str | Sequence[str], cwd: str, timeout: float, env: dict[str, str]) -> tuple[int | None, str, bool]:
    """Returns (exit_code, raw_output, timed_out)."""
    shell = isinstance(cmd, str)
    try:
        proc = subprocess.Popen(
            cmd if shell else [str(c) for c in cmd],
            cwd=cwd, env=env, shell=shell, executable="/bin/bash" if shell else None,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        return NOT_FOUND_EXIT, f"command not found: {exc}", False
    except OSError as exc:
        return NOT_FOUND_EXIT, f"failed to start: {exc}", False
    try:
        out, _ = proc.communicate(timeout=max(0.1, timeout))
        return proc.returncode, out.decode("utf-8", errors="replace"), False
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        try:
            out, _ = proc.communicate(timeout=3)
        except (subprocess.TimeoutExpired, ValueError):
            out = b""
        return TIMEOUT_EXIT, (out or b"").decode("utf-8", errors="replace"), True


# ------------------------------------------------------------------ main API

def run_verification(
    cwd: str | os.PathLike[str],
    commands: Sequence[str | Sequence[str]],
    timeout_sec: float = DEFAULT_TIMEOUT,
    *,
    stop_on_first_failure: bool = True,
    env: dict[str, str] | None = None,
    max_excerpt: int = MAX_EXCERPT,
    now: float | None = None,
) -> VerificationResult:
    """Run `commands` sequentially in `cwd` within a total `timeout_sec` budget."""
    started = time.monotonic()
    ts = time.time() if now is None else now
    cwd_s = str(cwd)
    cmds = [c for c in (commands or []) if (c.strip() if isinstance(c, str) else len(c))]
    labels = [_cmd_str(c) for c in cmds]

    def _result(**kw: Any) -> VerificationResult:
        base: dict[str, Any] = dict(
            passed=False, commands_run=[], failed_command=None, exit_code=None, output_excerpt="",
            duration_sec=round(time.monotonic() - started, 3), timestamp=ts, cwd=cwd_s,
        )
        base.update(kw)
        return VerificationResult(**base)

    if not cmds:
        return _result(passed=True, output_excerpt="(検証コマンド未設定)")
    if not Path(cwd_s).is_dir():
        return _result(failed_command=labels[0], exit_code=None,
                       output_excerpt=f"cwd not found: {cwd_s}", skipped=labels)

    run_env = _build_env(env)
    run: list[str] = []
    failures: list[CommandFailure] = []
    skipped: list[str] = []
    timed_out_any = False
    last_ok_output = ""
    for i, (cmd, label) in enumerate(zip(cmds, labels)):
        remaining = timeout_sec - (time.monotonic() - started)
        if remaining <= 0:
            timed_out_any = True
            failures.append(CommandFailure(label, TIMEOUT_EXIT, "(時間切れのため未実行)", True))
            skipped.extend(labels[i + 1:])
            break
        code, out, timed_out = _run_one(cmd, cwd_s, remaining, run_env)
        run.append(label)
        excerpt = trim_output(out, max_excerpt)
        if timed_out:
            timed_out_any = True
            excerpt = (excerpt + "\n" if excerpt else "") + f"(timeout: 合計 {timeout_sec:g}s を超過)"
        if code != 0:
            failures.append(CommandFailure(label, code, excerpt, timed_out))
            if stop_on_first_failure or timed_out:
                skipped.extend(labels[i + 1:])
                break
        else:
            last_ok_output = excerpt

    if not failures:
        return _result(passed=True, commands_run=run, exit_code=0,
                       output_excerpt=trim_output(last_ok_output, 600))
    first = failures[0]
    if len(failures) > 1:
        per = max(400, max_excerpt // len(failures))
        excerpt = "\n\n".join(f"$ {f.command} (exit {f.exit_code})\n{trim_output(f.output_excerpt, per)}"
                              for f in failures)
    else:
        excerpt = first.output_excerpt
    return _result(passed=False, commands_run=run, failed_command=first.command, exit_code=first.exit_code,
                   output_excerpt=trim_output(excerpt, max_excerpt), timed_out=timed_out_any,
                   failures=failures, skipped=skipped)


# ------------------------------------------------------------------ feedback / audit

def format_verification_feedback(result: VerificationResult, *, attempt: int | None = None,
                                 max_attempts: int | None = None) -> VerificationFeedback:
    """Build (agent re-prompt text, Discord ≤48-col summary)."""
    dur = f"{result.duration_sec:.1f}s"
    tries = f" ({attempt}/{max_attempts})" if attempt and max_attempts else (f" (#{attempt})" if attempt else "")
    if result.passed:
        agent = (
            f"[verification PASS{tries}] {len(result.commands_run)} 件の検証コマンドがすべて成功しました"
            f"（{dur}）。完了報告に進んでください。"
        )
        lines = [f"**検証 PASS**{tries} · {len(result.commands_run)} 件 · {dur}"]
        lines += [f"- `{fit_width(c, 40)}`" for c in result.commands_run[:5]]
        if not result.commands_run:
            lines.append("-# 検証コマンド未設定")
        return VerificationFeedback(agent, "\n".join(fit_width(ln) for ln in lines))

    reason = "タイムアウト" if result.timed_out else f"exit {result.exit_code}"

    def _q(text: str | None) -> str:  # keep backticks from breaking inline code / fences
        return str(text or "?").replace("`", "'")

    parts = [
        f"[verification FAIL{tries}] 決定論的検証が失敗しました。完了扱いにはなりません。",
        f"失敗コマンド: `{_q(result.failed_command)}`（{reason}）",
        f"作業ディレクトリ: `{_q(result.cwd)}`",
    ]
    if len(result.failures) > 1:
        parts.append("失敗一覧: " + ", ".join(f"`{_q(f.command)}`" for f in result.failures))
    if result.skipped:
        parts.append("未実行: " + ", ".join(f"`{_q(c)}`" for c in result.skipped))
    parts += [
        "出力抜粋:",
        "```",
        (result.output_excerpt or "(出力なし)").replace("```", "'''"),
        "```",
        "原因を特定して修正し、同じコマンドがローカルで成功することを確認してから再度完了報告してください。"
        "テストの削除・skip 化・期待値の改ざんで通すことは禁止です。",
    ]
    agent = "\n".join(parts)

    last = ""
    for ln in reversed((result.output_excerpt or "").splitlines()):
        if ln.strip() and not ln.startswith("…（"):
            last = ln.strip()
            break
    lines = [
        f"**検証 FAIL**{tries} · {reason} · {dur}",
        f"- `{fit_width(_q(result.failed_command), 40)}`",
    ]
    if last:
        lines.append(f"-# {fit_width(_q(last), 44)}")
    if result.skipped:
        lines.append(f"-# 未実行 {len(result.skipped)} 件")
    lines.append("-# エージェントへ差し戻し済み")
    return VerificationFeedback(agent, "\n".join(fit_width(ln) for ln in lines))


def audit_verification(result: VerificationResult, *, domain: str | None = None, channel_id: str | None = None,
                       actor: str = "verifier", meta: dict[str, Any] | None = None) -> None:
    """Record the result in the audit log (never raises)."""
    safe_log_event(
        "verification", domain=domain, channel_id=channel_id, actor=actor, action="verify",
        target=result.cwd, decision="pass" if result.passed else "fail",
        reason=None if result.passed else f"{result.failed_command} (exit {result.exit_code})",
        meta={"commands": result.commands_run, "duration_sec": result.duration_sec,
              "timed_out": result.timed_out, **(meta or {})},
        now=result.timestamp,
    )
