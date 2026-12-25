"""Shared background job registry & detached runner with Discord notification and context sync.

State machine (every transition happens under the registry flock, see ``_transition``)::

    queued ──> running ──> verifying ──> done
       │          │            │
       │          ├────────────┴──────> failed | killed | stalled
       └──────────────────────────────> failed | killed

Terminal states (done / failed / killed / stalled) are absorbing: once a job is
terminal nothing can move it again, which is what makes double notification and
"worker overwrote the stall/kill verdict" races impossible.

Liveness is tracked with a PID *fingerprint* (pid + /proc start time) so that
zombies and PID reuse after a long uptime or a daemon restart are detected
instead of being reported as "still running" forever.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from .common import ROOT, STATE_DIR, atomic_json, ensure_state_dir, load_env, log, read_json
from .discord_api import DiscordClient

BG_JOBS_FILE = Path(os.environ.get("DEVBRIDGE_BG_JOBS_FILE") or (STATE_DIR / "bg_jobs.json"))
BG_LOCK_FILE = Path(os.environ.get("DEVBRIDGE_BG_LOCK_FILE") or (STATE_DIR / "bg_jobs.lock"))
BG_LOGS_DIR = Path(os.environ.get("DEVBRIDGE_BG_LOGS_DIR") or (STATE_DIR / "bg_logs"))
AI_WORKER_BIN = os.environ.get("DEVBRIDGE_AI_WORKER") or "/usr/local/bin/ai-worker"
MAX_STORED_JOBS = 80
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


# Silence (no log growth and no CPU progress) longer than this marks a job stalled.
# AI CLIs can think quietly for a long time, so the default is generous; 0 disables.
DEFAULT_STALL_SEC = _env_float("DEVBRIDGE_BG_STALL_SEC", 5400.0)
DEFAULT_TIMEOUT_SEC = _env_float("DEVBRIDGE_BG_TIMEOUT_SEC", 0.0)  # hard wall-clock limit, 0 = none
HEARTBEAT_SEC = _env_float("DEVBRIDGE_BG_HEARTBEAT_SEC", 15.0)
LAUNCH_GRACE_SEC = 30.0  # queued job without a live worker after this long => launch lost
KILL_GRACE_SEC = 10.0  # SIGTERM -> SIGKILL escalation
VERIFY_TIMEOUT_SEC = _env_float("DEVBRIDGE_BG_VERIFY_TIMEOUT_SEC", 1800.0)
BACKEND_COOLDOWN_BASE = 60.0
BACKEND_COOLDOWN_MAX = 3600.0
NOTIFY_MAX_CLAIMS = 3

QUEUED, RUNNING, VERIFYING = "queued", "running", "verifying"
DONE, FAILED, KILLED, STALLED = "done", "failed", "killed", "stalled"
ACTIVE_STATES = frozenset({QUEUED, RUNNING, VERIFYING})
TERMINAL_STATES = frozenset({DONE, FAILED, KILLED, STALLED})
NOTIFY_STATES = frozenset({DONE, FAILED, STALLED})  # killed = owner action, no echo
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    QUEUED: frozenset({RUNNING, FAILED, KILLED}),
    RUNNING: frozenset({VERIFYING, DONE, FAILED, KILLED, STALLED}),
    VERIFYING: frozenset({DONE, FAILED, KILLED, STALLED}),
    DONE: frozenset(),
    FAILED: frozenset(),
    KILLED: frozenset(),
    STALLED: frozenset(),
}


class InvalidTransition(RuntimeError):
    pass


# ── registry I/O ────────────────────────────────────────────────────────────


def _is_pinned(j: dict[str, Any]) -> bool:
    """Jobs that must never be trimmed: still active, notification pending, or not yet collected by a loop."""
    if j.get("status") in ACTIVE_STATES:
        return True
    if j.get("notify", True) and j.get("notified") is False:
        return True
    if j.get("loop_id") and not j.get("loop_collected"):
        return True
    return False


def _trim(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(jobs) <= MAX_STORED_JOBS:
        return jobs
    pinned_ids = {id(j) for j in jobs if _is_pinned(j)}
    budget = max(0, MAX_STORED_JOBS - len(pinned_ids))
    others = [j for j in jobs if id(j) not in pinned_ids]
    keep_others = {id(j) for j in others[len(others) - budget :]} if budget else set()
    # preserve original order
    return [j for j in jobs if id(j) in pinned_ids or id(j) in keep_others]


@contextlib.contextmanager
def _locked_jobs(*, reconcile: bool = False):
    ensure_state_dir()
    BG_LOGS_DIR.mkdir(parents=True, exist_ok=True)
    BG_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(BG_LOCK_FILE, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            data = read_json(BG_JOBS_FILE, {"jobs": []})
            if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
                data = {"jobs": []}
            data.setdefault("backends", {})
            if reconcile:
                _reconcile_running(data["jobs"], data=data)
            yield data
            data["jobs"] = _trim(data["jobs"])
            atomic_json(BG_JOBS_FILE, data)
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _find(data: dict[str, Any], job_id: str) -> dict[str, Any] | None:
    for j in data["jobs"]:
        if j.get("id") == job_id:
            return j
    return None


def _transition(j: dict[str, Any], new: str, *, reason: str = "", now: float | None = None) -> bool:
    """Apply a state transition in place. Returns False (and changes nothing) when illegal."""
    cur = j.get("status") or QUEUED
    if new == cur:
        return False
    if new not in ALLOWED_TRANSITIONS.get(cur, frozenset()):
        return False
    now = time.time() if now is None else now
    j["status"] = new
    hist = j.setdefault("history", [])
    hist.append({"from": cur, "to": new, "at": round(now, 3), **({"reason": reason} if reason else {})})
    del hist[:-20]
    if new in TERMINAL_STATES:
        j["finished_at"] = j.get("finished_at") or now
        j["injected"] = False
        j["notified"] = not (j.get("notify", True) and new in NOTIFY_STATES)
        if reason:
            j["end_reason"] = reason
    return True


def transition_job(job_id: str, new: str, *, reason: str = "") -> bool:
    """Public, lock-protected state transition (used by the loop engine and tests)."""
    with _locked_jobs() as data:
        j = _find(data, job_id)
        if not j:
            return False
        return _transition(j, new, reason=reason)


# ── process inspection (/proc aware) ────────────────────────────────────────


def _proc_stat(pid: int) -> tuple[str, int, int] | None:
    """Return (state, starttime_ticks, cpu_ticks) from /proc/<pid>/stat, or None if absent."""
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_text()
    except (OSError, ValueError):
        return None
    try:
        rest = raw[raw.rindex(")") + 2 :].split()
        return rest[0], int(rest[19]), int(rest[11]) + int(rest[12])
    except (ValueError, IndexError):
        return None


def proc_start_time(pid: int | None) -> int | None:
    if not pid:
        return None
    st = _proc_stat(pid)
    return st[1] if st else None


def proc_alive(pid: int | None, start: int | None = None) -> bool:
    """True only for a live, non-zombie process whose start time matches (when known)."""
    if not pid or int(pid) <= 0:
        return False
    if Path("/proc/self/stat").exists():
        st = _proc_stat(int(pid))
        if st is None:
            return False
        state, pstart, _ = st
        if state in ("Z", "X", "x"):
            return False
        if start is not None and int(start) != pstart:
            return False  # PID was recycled by an unrelated process
        return True
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True  # exists but owned by someone else
    except OSError:
        return False


def _proc_cpu(pid: int | None) -> int | None:
    if not pid:
        return None
    st = _proc_stat(pid)
    return st[2] if st else None


def _signal_group(pid: int | None, start: int | None, sig: int) -> bool:
    if not pid or not proc_alive(pid, start):
        return False
    try:
        os.killpg(os.getpgid(int(pid)), sig)
        return True
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(int(pid), sig)
            return True
        except OSError:
            return False
    except OSError:
        return False


def _terminate_job_procs(j: dict[str, Any], *, now: float, hard: bool = False) -> bool:
    sig = signal.SIGKILL if hard else signal.SIGTERM
    sent = _signal_group(j.get("pid"), j.get("pid_start"), sig)
    if not sent:
        sent = _signal_group(j.get("worker_pid"), j.get("worker_start"), sig)
    if sent:
        j["kill_sent_at"] = j.get("kill_sent_at") or now
    return sent


# ── formatting helpers ──────────────────────────────────────────────────────


def _strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def _read_log_body(log_path: Path) -> str:
    """Read job log excluding the metadata header written by _run_worker."""
    if not log_path.exists() or not log_path.is_file():
        return ""
    try:
        raw = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = _strip_ansi(raw).splitlines()
    idx = 0
    while idx < len(lines) and idx < 8 and lines[idx].startswith(("# job_id:", "# title:", "# cwd:", "# cmd:", "# attempt:")):
        idx += 1
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    return "\n".join(ln.rstrip() for ln in lines[idx:]).strip()


def _extract_summary(log_path: Path, max_chars: int = 900) -> str:
    cleaned = _read_log_body(log_path)
    if not cleaned:
        return ""
    lines = [ln for ln in cleaned.splitlines() if ln.strip()]
    tail = "\n".join(lines[-20:])
    if len(tail) > max_chars:
        tail = "…\n" + tail[-max_chars:]
    return tail


def _append_log(j: dict[str, Any], line: str) -> None:
    lp = j.get("log_path")
    if not lp:
        return
    try:
        with open(lp, "a", encoding="utf-8") as fh:
            fh.write(f"\n[devbridge {datetime.now():%H:%M:%S}] {line}\n")
    except OSError:
        pass


def format_plain_completion(job: dict[str, Any]) -> str:
    """Short natural-language fallback message when agent summary is unavailable."""
    title = (job.get("title") or "裏ジョブ").strip()
    started = float(job.get("started_at") or 0)
    finished = float(job.get("finished_at") or time.time())
    dur = _fmt_dur(finished - started) if started else ""
    dur_part = f"（{dur}）" if dur else ""
    st = job.get("status")
    if st == DONE:
        return f"「{title}」が完了しました{dur_part}。"
    if st == STALLED:
        return f"「{title}」が応答停止と判定され停止しました（{job.get('end_reason') or 'stall'}）。"
    if st == KILLED:
        return f"「{title}」を停止しました{dur_part}。"
    rc = job.get("exit_code")
    rc_part = f"exit={rc}" + (f", {dur}" if dur else "")
    if job.get("verification_status") == "fail":
        rc_part += ", 検証NG"
    return f"「{title}」がエラーで終了しました（{rc_part}）。"


def format_bg_completion_prompt(jobs: list[dict[str, Any]], max_body_chars: int = 6000) -> str:
    """Build an internal prompt so the channel agent reports completion in natural Japanese."""
    now = time.time()
    blocks: list[str] = []
    per_job_budget = max(1200, max_body_chars // max(1, len(jobs)))

    for j in jobs:
        st = j.get("status", DONE)
        rc = j.get("exit_code")
        dur = _fmt_dur(float(j.get("finished_at") or now) - float(j.get("started_at") or now))
        log_path = Path(str(j.get("log_path") or ""))
        body = _read_log_body(log_path)
        if len(body) > per_job_budget:
            head_len = int(per_job_budget * 0.65)
            tail_len = per_job_budget - head_len
            body = (
                body[:head_len].rstrip()
                + f"\n\n…（中略・全文は `{log_path}` を参照）…\n\n"
                + body[-tail_len:].lstrip()
            )
        extra = ""
        if int(j.get("attempt") or 1) > 1:
            extra += f", 試行={j.get('attempt')}"
        if j.get("verification_status"):
            extra += f", 検証={j.get('verification_status')}"
        if j.get("end_reason") and st != DONE:
            extra += f", 理由={j.get('end_reason')}"
        blocks.append(
            f"- タイトル: {j.get('title')}\n"
            f"- 状態: {st} (exit={rc}, 所要時間={dur}{extra})\n"
            f"- ログ: `{log_path}`\n"
            f"- 出力:\n{body or '(出力なし)'}"
        )

    return (
        "[システム通知: 裏ジョブ完了]\n"
        f"以下の {len(jobs)} 件のバックグラウンドジョブが完了しました。内容を確認し、オーナーへ普段どおりの自然な日本語で簡潔に完了報告をしてください。\n"
        "ジョブID（bg-...）や生ログ・コードブロックの丸貼り、ローカルのログパス記載は不要です。\n"
        "「〇〇が完了しました」と伝えたうえで、結果の要点と、残課題やオーナーの確認・判断が必要な点があれば端的にまとめてください。\n\n"
        + "\n\n".join(blocks)
    )


def _fmt_dur(seconds: float) -> str:
    sec = max(0, int(seconds))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h{m:02d}m"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


# ── reconcile: liveness, stall, orphan re-tracking ──────────────────────────


def _log_mtime(j: dict[str, Any]) -> float | None:
    try:
        return Path(str(j.get("log_path") or "")).stat().st_mtime
    except OSError:
        return None


def _reconcile_running(jobs: list[dict[str, Any]], *, data: dict[str, Any] | None = None, now: float | None = None) -> list[dict[str, Any]]:
    """Detect dead / zombie / recycled / stalled jobs. Returns transition events. Caller holds the lock."""
    now = time.time() if now is None else now
    events: list[dict[str, Any]] = []
    for j in jobs:
        st = j.get("status")
        if st in TERMINAL_STATES:
            # escalate SIGTERM -> SIGKILL for killed/stalled jobs that refuse to die
            if st in (KILLED, STALLED) and j.get("kill_sent_at") and not j.get("kill_hard_sent"):
                if now - float(j["kill_sent_at"]) >= KILL_GRACE_SEC:
                    if proc_alive(j.get("pid"), j.get("pid_start")) or proc_alive(j.get("worker_pid"), j.get("worker_start")):
                        _terminate_job_procs(j, now=now, hard=True)
                    j["kill_hard_sent"] = True
            continue

        worker_ok = proc_alive(j.get("worker_pid"), j.get("worker_start"))
        child_ok = proc_alive(j.get("pid"), j.get("pid_start"))

        if st == QUEUED:
            created = float(j.get("created_at") or j.get("started_at") or now)
            if j.get("worker_pid") and not worker_ok:
                reason = "worker exited before start"
            elif not j.get("worker_pid") and now - created > LAUNCH_GRACE_SEC:
                reason = "launch lost"
            else:
                continue
            if _transition(j, FAILED, reason=reason, now=now):
                j["summary"] = j.get("summary") or reason
                events.append({"job_id": j["id"], "to": FAILED, "reason": reason})
            continue

        # running / verifying
        if not worker_ok and not child_ok:
            reason = "process vanished (worker and command both gone)"
            if _transition(j, FAILED, reason=reason, now=now):
                j["summary"] = j.get("summary") or _extract_summary(Path(j.get("log_path", ""))) or "プロセスが予期せず終了しました"
                if data is not None:
                    _record_backend(data, j.get("backend_used"), ok=False, now=now)
                events.append({"job_id": j["id"], "to": FAILED, "reason": reason})
            continue
        if not worker_ok and child_ok and not j.get("orphaned"):
            # worker died (e.g. OOM / daemon host restart) but the command survives: keep tracking it.
            j["orphaned"] = True
            _append_log(j, "worker lost; command still alive, re-tracked as orphan")
            events.append({"job_id": j["id"], "to": st, "reason": "orphan re-tracked"})

        # progress heartbeat = log mtime (exact, survives sparse reconciles) or CPU ticks moving
        progress = max(float(j.get("progress_at") or 0), float(j.get("started_at") or now))
        mtime = _log_mtime(j)
        if mtime:
            progress = max(progress, mtime)
        cpu = _proc_cpu(j.get("pid"))
        if cpu is not None and j.get("last_cpu") is not None and cpu != j.get("last_cpu"):
            progress = now
        j["last_cpu"] = cpu
        j["progress_at"] = progress

        timeout = float(j.get("timeout_sec") or 0)
        stall = float(j.get("stall_timeout_sec") or 0)
        reason = ""
        if timeout and now - float(j.get("started_at") or now) > timeout:
            reason = f"timeout {_fmt_dur(timeout)}"
        elif stall and now - float(j["progress_at"]) > stall:
            reason = f"no progress for {_fmt_dur(now - float(j['progress_at']))}"
        if reason and _transition(j, STALLED, reason=reason, now=now):
            _append_log(j, f"stalled: {reason}; terminating")
            _terminate_job_procs(j, now=now)
            j["summary"] = j.get("summary") or _extract_summary(Path(j.get("log_path", ""))) or reason
            if data is not None:
                _record_backend(data, j.get("backend_used"), ok=False, now=now)
            events.append({"job_id": j["id"], "to": STALLED, "reason": reason})
    return events


def reconcile_jobs() -> list[dict[str, Any]]:
    """Run one liveness/stall pass. Returns transition events (also launches pending auto-retries)."""
    with _locked_jobs() as data:
        events = _reconcile_running(data["jobs"], data=data)
        retries = _reserve_auto_retries(data)
    _launch_reserved_retries(retries)
    return events


# ── backend health: cooldown + round-robin hint ─────────────────────────────


def _record_backend(data: dict[str, Any], backend: str | None, *, ok: bool, now: float | None = None) -> None:
    if not backend:
        return
    now = time.time() if now is None else now
    b = data.setdefault("backends", {}).setdefault(backend, {"fails": 0, "cooldown_until": 0.0, "last_used": 0.0})
    if ok:
        b["fails"] = 0
        b["cooldown_until"] = 0.0
    else:
        b["fails"] = int(b.get("fails") or 0) + 1
        cd = min(BACKEND_COOLDOWN_MAX, BACKEND_COOLDOWN_BASE * (2 ** (b["fails"] - 1)))
        b["cooldown_until"] = now + cd


def record_backend_result(backend: str, ok: bool) -> None:
    with _locked_jobs() as data:
        _record_backend(data, backend, ok=ok)


def pick_backend(candidates: Iterable[str], *, avoid: Iterable[str] = (), now: float | None = None) -> str | None:
    """Round-robin among backends not in cooldown (least recently used first).

    ``avoid`` (e.g. the backend that just failed) is skipped when any alternative exists.
    If every backend is cooling down, the one whose cooldown ends first is returned.
    """
    cands = [c for c in dict.fromkeys(candidates) if c]
    if not cands:
        return None
    now = time.time() if now is None else now
    avoid_set = set(avoid)
    with _locked_jobs() as data:
        be = data.setdefault("backends", {})
        info = {c: be.setdefault(c, {"fails": 0, "cooldown_until": 0.0, "last_used": 0.0}) for c in cands}
        ready = [c for c in cands if float(info[c].get("cooldown_until") or 0) <= now]
        pool = [c for c in ready if c not in avoid_set] or ready
        if pool:
            choice = min(pool, key=lambda c: (float(info[c].get("last_used") or 0), cands.index(c)))
        else:
            choice = min(cands, key=lambda c: float(info[c].get("cooldown_until") or 0))
        info[choice]["last_used"] = now
        return choice


def backend_status() -> dict[str, dict[str, Any]]:
    with _locked_jobs() as data:
        return {k: dict(v) for k, v in (data.get("backends") or {}).items()}


# ── launch ──────────────────────────────────────────────────────────────────


def build_worker_command(backend: str, cwd: str | Path, prompt: str) -> list[str]:
    return [AI_WORKER_BIN, "--backend", backend, "--cwd", str(cwd), prompt]


def start_job(
    *,
    channel_id: str,
    title: str,
    command: list[str] | None = None,
    cwd: str | Path,
    channel_name: str = "",
    notify: bool = True,
    prompt: str | None = None,
    backend: str | None = None,
    attempt: int = 1,
    max_retries: int = 0,
    auto_retry: bool = False,
    retry_of: str | None = None,
    worktree_path: str | None = None,
    verify_cmd: str | list[str] | None = None,
    stall_timeout_sec: float | None = None,
    timeout_sec: float | None = None,
    loop_id: str | None = None,
    task_id: str | None = None,
    dispatch_token: str | None = None,
    backends: list[str] | None = None,
) -> dict[str, Any]:
    """Register a job (``queued``) and launch its detached worker.

    Either ``command`` or ``prompt`` + ``backend`` (ai-worker invocation) must be provided.
    If the worker cannot be spawned the job is moved to ``failed`` immediately (never left dangling).
    """
    ensure_state_dir()
    BG_LOGS_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    stamp = datetime.fromtimestamp(now).strftime("%H%M%S")
    job_id = f"bg-{stamp}-{uuid.uuid4().hex[:6]}"
    log_path = BG_LOGS_DIR / f"{job_id}.log"
    cwd_str = str(Path(cwd).expanduser().resolve())
    if command is None:
        if not (prompt and backend):
            raise ValueError("start_job needs command or prompt+backend")
        command = build_worker_command(backend, cwd_str, prompt)

    job: dict[str, Any] = {
        "id": job_id,
        "channel_id": str(channel_id),
        "channel_name": channel_name or str(channel_id),
        "title": title.strip()[:120],
        "cwd": cwd_str,
        "command": list(command),
        "prompt": prompt,
        "notify": bool(notify),
        "worker_pid": None,
        "worker_start": None,
        "pid": None,
        "pid_start": None,
        "status": QUEUED,
        "created_at": now,
        "started_at": now,
        "finished_at": None,
        "heartbeat_at": None,
        "progress_at": None,
        "exit_code": None,
        "log_path": str(log_path),
        "summary": "",
        "injected": False,
        "notified": not bool(notify),
        "attempt": int(attempt),
        "max_retries": int(max_retries),
        "auto_retry": bool(auto_retry),
        "retry_of": retry_of,
        "retried_by": None,
        "backend_used": backend,
        "backends": list(backends or []),
        "worktree_path": worktree_path,
        "verify_cmd": verify_cmd,
        "verification_status": "pending" if verify_cmd else None,
        "stall_timeout_sec": DEFAULT_STALL_SEC if stall_timeout_sec is None else float(stall_timeout_sec),
        "timeout_sec": DEFAULT_TIMEOUT_SEC if timeout_sec is None else float(timeout_sec),
        "loop_id": loop_id,
        "task_id": task_id,
        "dispatch_token": dispatch_token,
        "history": [],
    }

    with _locked_jobs() as data:
        _reconcile_running(data["jobs"], data=data)
        data["jobs"].append(job)

    worker_cmd = [sys.executable, "-m", "devbridge.bg_jobs", "_worker", job_id]
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{ROOT}{os.pathsep}{env.get('PYTHONPATH', '')}".rstrip(os.pathsep)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["DEVBRIDGE_BG_JOBS_FILE"] = str(BG_JOBS_FILE)
    env["DEVBRIDGE_BG_LOCK_FILE"] = str(BG_LOCK_FILE)
    env["DEVBRIDGE_BG_LOGS_DIR"] = str(BG_LOGS_DIR)

    try:
        proc = subprocess.Popen(
            worker_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=str(ROOT),
            env=env,
            start_new_session=True,
        )
    except OSError as exc:
        with _locked_jobs() as data:
            j = _find(data, job_id)
            if j:
                _transition(j, FAILED, reason=f"worker spawn failed: {exc}")
                j["summary"] = f"worker spawn failed: {exc}"
                job = dict(j)
        return job

    _reap_later(proc)
    wstart = proc_start_time(proc.pid)
    with _locked_jobs() as data:
        j = _find(data, job_id)
        if j:
            # the worker may already have registered itself; never clobber its own record
            if not j.get("worker_pid"):
                j["worker_pid"] = proc.pid
                j["worker_start"] = wstart
            job = dict(j)
    return job


_CHILDREN: list[subprocess.Popen] = []
_CHILDREN_LOCK = threading.Lock()


def _reap_later(proc: subprocess.Popen) -> None:
    """Keep the Popen and reap finished workers so a long-lived launcher never accumulates zombies."""
    with _CHILDREN_LOCK:
        _CHILDREN.append(proc)
        _CHILDREN[:] = [p for p in _CHILDREN if p.poll() is None]


# ── notification transport ─────────────────────────────────────────────────


def _notify_discord(channel_id: str, text: str) -> None:
    if not channel_id:
        return
    try:
        env = load_env()
        token = env.get("DISCORD_BOT_TOKEN", "").strip()
        if not token:
            return
        client = DiscordClient(token)
        try:
            client.send_message(channel_id, text)
        finally:
            client.close()
    except Exception as exc:
        log(f"bg_jobs notify failed ({channel_id}): {exc}")


# ── worker process ─────────────────────────────────────────────────────────


def _run_verify(verify_cmd: str | list[str], cwd: str, log_path: Path) -> bool:
    try:
        with open(log_path, "a", encoding="utf-8", errors="replace") as lf:
            lf.write(f"\n[verify] {verify_cmd}\n")
            lf.flush()
            shell = isinstance(verify_cmd, str)
            proc = subprocess.run(
                verify_cmd,
                shell=shell,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=lf,
                stderr=subprocess.STDOUT,
                timeout=VERIFY_TIMEOUT_SEC,
                start_new_session=True,
            )
            lf.write(f"[verify] exit={proc.returncode}\n")
            return proc.returncode == 0
    except (OSError, subprocess.SubprocessError) as exc:
        try:
            with open(log_path, "a", encoding="utf-8") as lf:
                lf.write(f"[verify error] {exc}\n")
        except OSError:
            pass
        return False


def _run_worker(job_id: str) -> int:
    # Detach cleanly from parent HUP so bridge restarts never interrupt workers.
    if hasattr(signal, "SIGHUP"):
        try:
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
        except OSError:
            pass
    me, me_start = os.getpid(), proc_start_time(os.getpid())
    with _locked_jobs() as data:
        j = _find(data, job_id)
        if not j:
            return 1
        if j.get("status") != QUEUED:
            return 0  # already handled (duplicate worker / killed before start) -> idempotent no-op
        j["worker_pid"], j["worker_start"] = me, me_start
        now = time.time()
        _transition(j, RUNNING, now=now)
        j["started_at"] = now
        j["heartbeat_at"] = now
        job = dict(j)

    log_path = Path(job["log_path"])
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = job["command"]
    cwd = job["cwd"]

    rc = 1
    try:
        with open(log_path, "w", encoding="utf-8", errors="replace") as lf:
            lf.write(
                f"# job_id: {job_id}\n# title: {job['title']}\n# cwd: {cwd}\n# cmd: {cmd}\n"
                f"# attempt: {job.get('attempt', 1)}\n\n"
            )
            lf.flush()
            child = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=lf,
                stderr=subprocess.STDOUT,
                cwd=cwd,
                start_new_session=True,
            )
            cstart = proc_start_time(child.pid)
            with _locked_jobs() as data:
                j = _find(data, job_id)
                cancelled = bool(j and j.get("status") in TERMINAL_STATES)
                if j:
                    j["pid"], j["pid_start"] = child.pid, cstart
            if cancelled:
                _signal_group(child.pid, cstart, signal.SIGTERM)
            while True:
                try:
                    rc = child.wait(timeout=HEARTBEAT_SEC)
                    break
                except subprocess.TimeoutExpired:
                    with _locked_jobs() as data:
                        j = _find(data, job_id)
                        if j:
                            j["heartbeat_at"] = time.time()
                            stop = j.get("status") in TERMINAL_STATES
                        else:
                            stop = True
                    if stop:
                        _signal_group(child.pid, cstart, signal.SIGTERM)
    except Exception as exc:
        try:
            with open(log_path, "a", encoding="utf-8") as lf:
                lf.write(f"\n[worker error] {exc}\n")
        except OSError:
            pass
        rc = 127 if isinstance(exc, FileNotFoundError) else 1

    verify_cmd = job.get("verify_cmd")
    verified: bool | None = None
    if rc == 0 and verify_cmd:
        with _locked_jobs() as data:
            j = _find(data, job_id)
            go = bool(j and _transition(j, VERIFYING))
        if go:
            verified = _run_verify(verify_cmd, cwd, log_path)

    finished_at = time.time()
    summary = _extract_summary(log_path)
    with _locked_jobs() as data:
        j = _find(data, job_id)
        if j:
            j["exit_code"] = rc
            j["summary"] = summary
            if verify_cmd:
                j["verification_status"] = "skipped" if verified is None else ("pass" if verified else "fail")
            if j.get("status") not in TERMINAL_STATES:  # killed/stalled verdicts are final
                ok = rc == 0 and verified is not False
                reason = "" if ok else ("verification failed" if verified is False else f"exit {rc}")
                _transition(j, DONE if ok else FAILED, reason=reason, now=finished_at)
                j["finished_at"] = finished_at
                _record_backend(data, j.get("backend_used"), ok=ok, now=finished_at)
    return rc


# ── automatic retry (plain bg-task jobs with --max-retries) ────────────────


def _retry_eligible(j: dict[str, Any]) -> bool:
    return (
        j.get("status") in (FAILED, STALLED)
        and not j.get("retried_by")
        and int(j.get("attempt") or 1) <= int(j.get("max_retries") or 0)
    )


def _reserve_auto_retries(data: dict[str, Any]) -> list[dict[str, Any]]:
    reserved: list[dict[str, Any]] = []
    for j in data["jobs"]:
        if j.get("auto_retry") and _retry_eligible(j):
            j["retried_by"] = "pending"
            j["notified"] = True  # suppress intermediate failure notification; final attempt reports
            reserved.append(dict(j))
    return reserved


def _launch_retry(orig: dict[str, Any], backend: str | None = None) -> dict[str, Any]:
    cands = orig.get("backends") or []
    if orig.get("prompt") and (backend or cands):
        backend = backend or pick_backend(cands, avoid=[orig.get("backend_used") or ""])
        command = None
    else:
        backend = backend or orig.get("backend_used")
        command = orig["command"]
    new = start_job(
        channel_id=orig["channel_id"],
        title=orig["title"],
        command=command,
        cwd=orig["cwd"],
        channel_name=orig.get("channel_name") or "",
        notify=bool(orig.get("notify", True)),
        prompt=orig.get("prompt"),
        backend=backend,
        attempt=int(orig.get("attempt") or 1) + 1,
        max_retries=int(orig.get("max_retries") or 0),
        auto_retry=bool(orig.get("auto_retry")),
        retry_of=orig["id"],
        worktree_path=orig.get("worktree_path"),
        verify_cmd=orig.get("verify_cmd"),
        stall_timeout_sec=orig.get("stall_timeout_sec"),
        timeout_sec=orig.get("timeout_sec"),
        loop_id=orig.get("loop_id"),
        task_id=orig.get("task_id"),
        backends=cands,
    )
    with _locked_jobs() as data:
        j = _find(data, orig["id"])
        if j:
            j["retried_by"] = new["id"]
    return new


def _launch_reserved_retries(reserved: list[dict[str, Any]]) -> None:
    for orig in reserved:
        try:
            _launch_retry(orig)
        except Exception as exc:  # pragma: no cover - defensive
            log(f"bg_jobs auto-retry failed for {orig.get('id')}: {exc}")
            with _locked_jobs() as data:
                j = _find(data, orig["id"])
                if j:
                    j["retried_by"] = None
                    j["notified"] = not j.get("notify", True)


def retry_job(job_id: str, *, backend: str | None = None) -> dict[str, Any] | None:
    """Manually (or from the loop engine) retry a failed/stalled job once. Returns the new job or None."""
    with _locked_jobs(reconcile=True) as data:
        j = _find(data, job_id)
        if not j or j.get("status") not in (FAILED, STALLED) or j.get("retried_by"):
            return None
        j["retried_by"] = "pending"
        orig = dict(j)
    return _launch_retry(orig, backend)


# ── notification claims ─────────────────────────────────────────────────────


def _notify_candidate(j: dict[str, Any], now: float) -> bool:
    return (
        j.get("status") in NOTIFY_STATES
        and j.get("notify", True)
        and j.get("notified") is False
        and float(j.get("notify_lease_until") or 0) <= now
    )


def claim_unnotified_jobs(channel_id: str) -> list[dict[str, Any]]:
    """Atomically claim newly finished jobs (at-most-once: marked notified immediately)."""
    claimed: list[dict[str, Any]] = []
    with _locked_jobs() as data:
        _reconcile_running(data["jobs"], data=data)
        retries = _reserve_auto_retries(data)
        now = time.time()
        for j in data["jobs"]:
            if str(j.get("channel_id") or "") != str(channel_id):
                continue
            if not _notify_candidate(j, now):
                continue
            j["notified"] = True
            j["injected"] = True
            claimed.append(dict(j))
    _launch_reserved_retries(retries)
    return claimed


def claim_unnotified_batch(
    channel_id: str | None = None,
    *,
    settle_sec: float = 20.0,
    max_hold_sec: float = 120.0,
    lease_sec: float = 600.0,
    now: float | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Claim finished jobs grouped per channel, coalescing completions that land close together.

    * A channel's batch is held while other jobs in that channel are still active and the
      newest completion is younger than ``settle_sec`` (quiet window), but never longer than
      ``max_hold_sec`` after the oldest pending completion. With nothing else active the batch
      is released immediately.
    * Claims are leases (at-least-once): call ``ack_notified(ids)`` after delivery. If the
      daemon dies before acking (e.g. exit 42 restart), the lease expires and the batch is
      re-delivered instead of being silently lost. After ``NOTIFY_MAX_CLAIMS`` unacked claims
      the job is given up on (logged) to avoid infinite redelivery.
    """
    out: dict[str, list[dict[str, Any]]] = {}
    with _locked_jobs() as data:
        now = time.time() if now is None else now
        _reconcile_running(data["jobs"], data=data, now=now)
        retries = _reserve_auto_retries(data)
        by_ch: dict[str, list[dict[str, Any]]] = {}
        active_ch: set[str] = set()
        for j in data["jobs"]:
            cid = str(j.get("channel_id") or "")
            if channel_id is not None and cid != str(channel_id):
                continue
            if j.get("status") in ACTIVE_STATES:
                active_ch.add(cid)
            elif _notify_candidate(j, now):
                if int(j.get("notify_claims") or 0) >= NOTIFY_MAX_CLAIMS:
                    j["notified"] = True
                    j["notify_gave_up"] = True
                    log(f"bg_jobs: giving up notification for {j.get('id')} after {NOTIFY_MAX_CLAIMS} unacked claims")
                    continue
                by_ch.setdefault(cid, []).append(j)
        for cid, js in by_ch.items():
            fins = [float(j.get("finished_at") or now) for j in js]
            if cid in active_ch and now - max(fins) < settle_sec and now - min(fins) < max_hold_sec:
                continue
            js.sort(key=lambda j: float(j.get("finished_at") or 0))
            for j in js:
                j["notify_lease_until"] = now + lease_sec
                j["notify_claims"] = int(j.get("notify_claims") or 0) + 1
            out[cid] = [dict(j) for j in js]
    _launch_reserved_retries(retries)
    return out


def ack_notified(job_ids: Iterable[str]) -> int:
    ids = set(job_ids)
    n = 0
    with _locked_jobs() as data:
        for j in data["jobs"]:
            if j.get("id") in ids and j.get("notified") is False:
                j["notified"] = True
                j["injected"] = True
                j.pop("notify_lease_until", None)
                n += 1
    return n


def mark_collected(job_ids: Iterable[str]) -> None:
    """Loop engine acknowledges it has consumed these terminal jobs (they may now be trimmed)."""
    ids = set(job_ids)
    with _locked_jobs() as data:
        for j in data["jobs"]:
            if j.get("id") in ids and j.get("status") in TERMINAL_STATES:
                j["loop_collected"] = True


def get_jobs(job_ids: Iterable[str] | None = None, *, reconcile: bool = True) -> dict[str, dict[str, Any]]:
    ids = None if job_ids is None else set(job_ids)
    with _locked_jobs(reconcile=reconcile) as data:
        return {j["id"]: dict(j) for j in data["jobs"] if ids is None or j.get("id") in ids}


def find_job_by_token(token: str) -> dict[str, Any] | None:
    with _locked_jobs() as data:
        for j in data["jobs"]:
            if token and j.get("dispatch_token") == token:
                return dict(j)
    return None


def consume_bg_context(channel_id: str) -> str:
    """Return formatted running + newly-finished background jobs for this channel and mark finished as injected."""
    now = time.time()
    running_lines: list[str] = []
    finished_lines: list[str] = []

    with _locked_jobs(reconcile=True) as data:
        for j in data["jobs"]:
            if str(j.get("channel_id") or "") != str(channel_id):
                continue
            st = j.get("status")
            if st in ACTIVE_STATES:
                dur = _fmt_dur(now - float(j.get("started_at") or now))
                running_lines.append(
                    f"- `{j['id']}` [{st} {dur}経過 / pid={j.get('pid') or j.get('worker_pid')}] {j['title']} (log: `{j['log_path']}`)"
                )
            elif not j.get("injected"):
                dur = _fmt_dur(float(j.get("finished_at") or now) - float(j.get("started_at") or now))
                snippet = (j.get("summary") or "").strip().replace("\n", " | ")
                if len(snippet) > 360:
                    snippet = snippet[:360] + "…"
                finished_lines.append(
                    f"- `{j['id']}` [{st}, exit={j.get('exit_code')}, {dur}] {j['title']}\n"
                    f"  結果抜粋: {snippet or '(出力なし)'}\n"
                    f"  log: `{j['log_path']}`"
                )
                j["injected"] = True
                if j.get("notified") is False:
                    j["notified"] = True

    sections: list[str] = []
    if running_lines:
        sections.append("[現在このチャンネルの裏で稼働中のバックグラウンドジョブ]\n" + "\n".join(running_lines))
    if finished_lines:
        sections.append("[前回会話以降に裏で完了したバックグラウンドジョブ結果]\n" + "\n".join(finished_lines))
    return "\n\n".join(sections)


def list_jobs(channel_id: str | None = None, limit: int = 12) -> list[dict[str, Any]]:
    with _locked_jobs(reconcile=True) as data:
        jobs = list(data["jobs"])
    if channel_id:
        jobs = [j for j in jobs if str(j.get("channel_id") or "") == str(channel_id)]
    jobs.sort(
        key=lambda j: (
            1 if j.get("status") in ACTIVE_STATES else 0,
            float(j.get("finished_at") or j.get("started_at") or 0),
        )
    )
    return jobs[-limit:] if limit else jobs


def format_jobs_list(channel_id: str | None = None, limit: int = 12) -> str:
    jobs = list_jobs(channel_id=channel_id, limit=limit)
    if not jobs:
        return "バックグラウンドジョブはありません。"
    now = time.time()
    lines = [f"**Background Jobs** ({len(jobs)})"]
    for j in reversed(jobs):
        st = j.get("status", "unknown")
        if st in ACTIVE_STATES:
            dur = _fmt_dur(now - float(j.get("started_at") or now))
            mark = st.upper()
        else:
            dur = _fmt_dur(float(j.get("finished_at") or now) - float(j.get("started_at") or now))
            mark = f"{st.upper()}(rc={j.get('exit_code')})"
        if int(j.get("attempt") or 1) > 1:
            mark += f" #{j.get('attempt')}"
        lines.append(f"- `{j['id']}` [{mark} · {dur}] {j['title']} (`{j.get('channel_name') or j.get('channel_id')}`)")
    return "\n".join(lines)


def kill_job(job_id: str, *, reason: str = "killed by owner") -> tuple[bool, str]:
    target: dict[str, Any] | None = None
    prev = None
    with _locked_jobs(reconcile=True) as data:
        j = _find(data, job_id)
        if j:
            prev = j.get("status")
            if _transition(j, KILLED, reason=reason):
                _terminate_job_procs(j, now=time.time())
                j["notified"] = True  # owner-initiated: no completion echo
            target = dict(j)
    if not target:
        return False, f"ジョブ `{job_id}` が見つかりません。"
    if prev not in ACTIVE_STATES:
        return False, f"ジョブ `{job_id}` はすでに `{prev}` です。"
    if target.get("kill_sent_at"):
        return True, f"ジョブ `{job_id}` ({target['title']}) へ停止シグナルを送信しました。"
    return True, f"ジョブ `{job_id}` を停止済みに更新しました。"


# ── CLI ─────────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bg-task", description="DevBridge background job manager")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Launch a detached background job linked to current Discord channel")
    p_run.add_argument("--title", "-t", required=True, help="Short human-readable job title")
    p_run.add_argument("--channel", "-c", default=os.environ.get("DEVBRIDGE_CHANNEL_ID", ""), help="Discord channel ID")
    p_run.add_argument("--channel-name", default=os.environ.get("DEVBRIDGE_CHANNEL_NAME", ""), help="Display name")
    p_run.add_argument("--cwd", default=os.getcwd(), help="Working directory")
    p_run.add_argument("--no-notify", action="store_true", help="Do not post completion message to Discord")
    p_run.add_argument("--worker", help="Shortcut: run ai-worker --backend <worker> --cwd <cwd> <prompt>")
    p_run.add_argument("--prompt", help="Prompt text when using --worker")
    p_run.add_argument("--max-retries", type=int, default=0, help="Auto-retry failed/stalled runs up to N times")
    p_run.add_argument("--backends", default="", help="Comma separated ai-worker backends to rotate on retry")
    p_run.add_argument("--verify", default=None, help="Shell command run after success; non-zero => failed")
    p_run.add_argument("--stall-sec", type=float, default=None, help="Mark stalled after N s without progress (0=off)")
    p_run.add_argument("--timeout-sec", type=float, default=None, help="Hard wall-clock limit (0=off)")
    p_run.add_argument("command", nargs=argparse.REMAINDER, help="Command after --")

    p_ls = sub.add_parser("list", help="List background jobs")
    p_ls.add_argument("--all", action="store_true", help="Show jobs across all channels")
    p_ls.add_argument("--channel", "-c", default=os.environ.get("DEVBRIDGE_CHANNEL_ID", ""))

    p_log = sub.add_parser("log", help="Tail job log")
    p_log.add_argument("job_id")
    p_log.add_argument("-n", "--lines", type=int, default=40)

    p_kill = sub.add_parser("kill", help="Stop a running job")
    p_kill.add_argument("job_id")

    p_retry = sub.add_parser("retry", help="Retry a failed/stalled job")
    p_retry.add_argument("job_id")
    p_retry.add_argument("--backend", default=None)

    sub.add_parser("reconcile", help="Run one liveness / stall detection pass")
    sub.add_parser("backends", help="Show backend cooldown state")

    p_w = sub.add_parser("_worker", help=argparse.SUPPRESS)
    p_w.add_argument("job_id")

    args = parser.parse_args(argv)

    if args.cmd == "_worker":
        return _run_worker(args.job_id)

    if args.cmd == "run":
        backends = [b.strip() for b in args.backends.split(",") if b.strip()]
        prompt = None
        backend = None
        if args.worker:
            if not args.prompt:
                print("ERROR: --prompt is required with --worker", file=sys.stderr)
                return 2
            backend, prompt = args.worker, args.prompt
            cmd = None
        else:
            cmd = list(args.command)
            if cmd and cmd[0] == "--":
                cmd = cmd[1:]
            if not cmd:
                print("ERROR: specify command after -- or use --worker/--prompt", file=sys.stderr)
                return 2
        job = start_job(
            channel_id=args.channel,
            title=args.title,
            command=cmd,
            cwd=args.cwd,
            channel_name=args.channel_name,
            notify=not args.no_notify,
            prompt=prompt,
            backend=backend,
            max_retries=max(0, args.max_retries),
            auto_retry=args.max_retries > 0,
            backends=backends,
            verify_cmd=args.verify,
            stall_timeout_sec=args.stall_sec,
            timeout_sec=args.timeout_sec,
        )
        print(json.dumps({"id": job["id"], "status": job["status"], "log_path": job["log_path"], "channel_id": job["channel_id"]}, ensure_ascii=False))
        return 0

    if args.cmd == "list":
        cid = None if args.all else (args.channel or None)
        print(format_jobs_list(channel_id=cid))
        return 0

    if args.cmd == "log":
        hit = get_jobs([args.job_id], reconcile=False).get(args.job_id)
        if not hit:
            print(f"Job not found: {args.job_id}", file=sys.stderr)
            return 1
        lp = Path(hit["log_path"])
        if not lp.exists():
            print("(no log yet)")
            return 0
        lines = lp.read_text(encoding="utf-8", errors="replace").splitlines()[-args.lines :]
        print("\n".join(lines))
        return 0

    if args.cmd == "kill":
        ok, msg = kill_job(args.job_id)
        print(msg)
        return 0 if ok else 1

    if args.cmd == "retry":
        new = retry_job(args.job_id, backend=args.backend)
        if not new:
            print(f"retry not possible for {args.job_id}", file=sys.stderr)
            return 1
        print(json.dumps({"id": new["id"], "retry_of": args.job_id, "attempt": new.get("attempt")}, ensure_ascii=False))
        return 0

    if args.cmd == "reconcile":
        print(json.dumps(reconcile_jobs(), ensure_ascii=False))
        return 0

    if args.cmd == "backends":
        print(json.dumps(backend_status(), ensure_ascii=False, indent=2))
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
