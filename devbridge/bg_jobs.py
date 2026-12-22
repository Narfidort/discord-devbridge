"""Shared background job registry & detached runner with Discord notification and context sync.

POSIX only (uses fcntl / process groups). Exposed as the `bg-task` CLI.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .common import ROOT, STATE_DIR, atomic_json, ensure_state_dir, load_env, log, pid_alive, read_json
from .discord_api import DiscordClient

BG_JOBS_FILE = Path(os.environ.get("DEVBRIDGE_BG_JOBS_FILE") or (STATE_DIR / "bg_jobs.json"))
BG_LOCK_FILE = Path(os.environ.get("DEVBRIDGE_BG_LOCK_FILE") or (STATE_DIR / "bg_jobs.lock"))
BG_LOGS_DIR = Path(os.environ.get("DEVBRIDGE_BG_LOGS_DIR") or (STATE_DIR / "bg_logs"))
MAX_STORED_JOBS = 80
DEFAULT_WORKER_CMD = "ai-worker"


def worker_command(worker: str, cwd: str, prompt: str, base_cmd: str | None = None) -> list[str]:
    """Build the delegation command for `bg-task run --worker <backend> --prompt ...`.

    The base command comes from DEVBRIDGE_BG_WORKER_CMD (default: `ai-worker` on PATH) and must
    accept `--backend <name> --cwd <dir> <prompt>` (see scripts/ai-worker.example.sh).
    """
    raw = base_cmd if base_cmd is not None else (
        os.environ.get("DEVBRIDGE_BG_WORKER_CMD") or load_env().get("DEVBRIDGE_BG_WORKER_CMD") or DEFAULT_WORKER_CMD
    )
    parts = shlex.split(raw) or [DEFAULT_WORKER_CMD]
    return [*parts, "--backend", worker, "--cwd", cwd, prompt]
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


@contextlib.contextmanager
def _locked_jobs():
    ensure_state_dir()
    BG_LOGS_DIR.mkdir(parents=True, exist_ok=True)
    with open(BG_LOCK_FILE, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            data = read_json(BG_JOBS_FILE, {"jobs": []})
            if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
                data = {"jobs": []}
            yield data
            # Trim oldest finished & injected jobs to keep state file small
            jobs = data["jobs"]
            if len(jobs) > MAX_STORED_JOBS:
                running = [j for j in jobs if j.get("status") == "running"]
                others = [j for j in jobs if j.get("status") != "running"]
                data["jobs"] = (running + others[-(MAX_STORED_JOBS - len(running)) :])
            atomic_json(BG_JOBS_FILE, data)
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def _read_log_body(log_path: Path) -> str:
    """Read job log excluding the 4-line metadata header written by _run_worker."""
    if not log_path.exists():
        return ""
    try:
        raw = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = _strip_ansi(raw).splitlines()
    idx = 0
    while idx < len(lines) and idx < 6 and (
        lines[idx].startswith("# job_id:")
        or lines[idx].startswith("# title:")
        or lines[idx].startswith("# cwd:")
        or lines[idx].startswith("# cmd:")
    ):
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


def format_plain_completion(job: dict[str, Any]) -> str:
    """Short natural-language fallback message when agent summary is unavailable."""
    title = (job.get("title") or "裏ジョブ").strip()
    started = float(job.get("started_at") or 0)
    finished = float(job.get("finished_at") or time.time())
    dur = _fmt_dur(finished - started) if started else ""
    dur_part = f"（{dur}）" if dur else ""
    if job.get("status") == "done":
        return f"「{title}」が完了しました{dur_part}。"
    rc = job.get("exit_code")
    rc_part = f"exit={rc}" + (f", {dur}" if dur else "")
    return f"「{title}」がエラーで終了しました（{rc_part}）。"


def format_bg_completion_prompt(jobs: list[dict[str, Any]], max_body_chars: int = 6000) -> str:
    """Build an internal prompt so the channel agent reports completion in natural Japanese."""
    now = time.time()
    blocks: list[str] = []
    per_job_budget = max(1200, max_body_chars // max(1, len(jobs)))

    for j in jobs:
        st = j.get("status", "done")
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
        blocks.append(
            f"- タイトル: {j.get('title')}\n"
            f"- 状態: {st} (exit={rc}, 所要時間={dur})\n"
            f"- ログ: `{log_path}`\n"
            f"- 出力:\n{body or '(出力なし)'}"
        )

    return (
        "[システム通知: 裏ジョブ完了]\n"
        "以下のバックグラウンドジョブが完了しました。内容を確認し、オーナーへ普段どおりの自然な日本語で簡潔に完了報告をしてください。\n"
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


def _reconcile_running(jobs: list[dict[str, Any]]) -> None:
    now = time.time()
    for j in jobs:
        if j.get("status") != "running":
            continue
        wpid = j.get("worker_pid") or j.get("pid")
        if wpid and not pid_alive(int(wpid)):
            j["status"] = "failed"
            j["finished_at"] = j.get("finished_at") or now
            if not j.get("summary"):
                j["summary"] = _extract_summary(Path(j.get("log_path", ""))) or "プロセスが予期せず終了しました"


def start_job(
    *,
    channel_id: str,
    title: str,
    command: list[str],
    cwd: str | Path,
    channel_name: str = "",
    notify: bool = True,
) -> dict[str, Any]:
    ensure_state_dir()
    BG_LOGS_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    stamp = datetime.fromtimestamp(now).strftime("%H%M%S")
    job_id = f"bg-{stamp}-{uuid.uuid4().hex[:4]}"
    log_path = BG_LOGS_DIR / f"{job_id}.log"
    cwd_str = str(Path(cwd).expanduser().resolve())

    job: dict[str, Any] = {
        "id": job_id,
        "channel_id": str(channel_id),
        "channel_name": channel_name or str(channel_id),
        "title": title.strip()[:120],
        "cwd": cwd_str,
        "command": command,
        "notify": bool(notify),
        "worker_pid": None,
        "pid": None,
        "status": "running",
        "started_at": now,
        "finished_at": None,
        "exit_code": None,
        "log_path": str(log_path),
        "summary": "",
        "injected": False,
        "notified": not bool(notify),
    }

    with _locked_jobs() as data:
        _reconcile_running(data["jobs"])
        data["jobs"].append(job)

    # Launch detached worker process using the same Python interpreter
    worker_cmd = [sys.executable, "-m", "devbridge.bg_jobs", "_worker", job_id]
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{ROOT}{os.pathsep}{env.get('PYTHONPATH', '')}".rstrip(os.pathsep)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["DEVBRIDGE_BG_JOBS_FILE"] = str(BG_JOBS_FILE)
    env["DEVBRIDGE_BG_LOCK_FILE"] = str(BG_LOCK_FILE)
    env["DEVBRIDGE_BG_LOGS_DIR"] = str(BG_LOGS_DIR)

    proc = subprocess.Popen(
        worker_cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(ROOT),
        env=env,
        start_new_session=True,
    )

    with _locked_jobs() as data:
        for j in data["jobs"]:
            if j["id"] == job_id:
                j["worker_pid"] = proc.pid
                job = dict(j)
                break
    return job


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


def _run_worker(job_id: str) -> int:
    job: dict[str, Any] | None = None
    with _locked_jobs() as data:
        for j in data["jobs"]:
            if j["id"] == job_id:
                j["worker_pid"] = os.getpid()
                job = dict(j)
                break
    if not job:
        return 1

    log_path = Path(job["log_path"])
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = job["command"]
    cwd = job["cwd"]

    rc = 1
    try:
        with open(log_path, "w", encoding="utf-8", errors="replace") as lf:
            lf.write(f"# job_id: {job_id}\n# title: {job['title']}\n# cwd: {cwd}\n# cmd: {cmd}\n\n")
            lf.flush()
            child = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=lf,
                stderr=subprocess.STDOUT,
                cwd=cwd,
                start_new_session=True,
            )
            with _locked_jobs() as data:
                for j in data["jobs"]:
                    if j["id"] == job_id:
                        j["pid"] = child.pid
                        break
            rc = child.wait()
    except Exception as exc:
        try:
            with open(log_path, "a", encoding="utf-8") as lf:
                lf.write(f"\n[worker error] {exc}\n")
        except OSError:
            pass
        rc = 1

    finished_at = time.time()
    summary = _extract_summary(log_path)
    status = "done" if rc == 0 else "failed"
    dur = _fmt_dur(finished_at - float(job["started_at"]))

    was_killed = False
    with _locked_jobs() as data:
        for j in data["jobs"]:
            if j["id"] == job_id:
                if j.get("status") == "killed":
                    was_killed = True
                    j["notified"] = True
                else:
                    j["status"] = status
                    j["notified"] = not bool(job.get("notify"))
                j["exit_code"] = rc
                j["finished_at"] = finished_at
                j["summary"] = summary
                j["injected"] = False
                break

    # Completion notifications are picked up by DevBridge.poll_once() so the channel agent
    # reports results in natural language instead of dumping raw truncated log blocks.
    return rc


def claim_unnotified_jobs(channel_id: str) -> list[dict[str, Any]]:
    """Atomically claim newly finished jobs that still need a completion notification."""
    claimed: list[dict[str, Any]] = []
    with _locked_jobs() as data:
        _reconcile_running(data["jobs"])
        for j in data["jobs"]:
            if str(j.get("channel_id") or "") != str(channel_id):
                continue
            if j.get("status") not in ("done", "failed"):
                continue
            if not j.get("notify", True):
                continue
            if j.get("notified") is not False:
                continue
            j["notified"] = True
            j["injected"] = True
            claimed.append(dict(j))
    return claimed


def consume_bg_context(channel_id: str) -> str:
    """Return formatted running + newly-finished background jobs for this channel and mark finished as injected."""
    now = time.time()
    running_lines: list[str] = []
    finished_lines: list[str] = []

    with _locked_jobs() as data:
        _reconcile_running(data["jobs"])
        for j in data["jobs"]:
            if str(j.get("channel_id") or "") != str(channel_id):
                continue
            st = j.get("status")
            if st == "running":
                dur = _fmt_dur(now - float(j.get("started_at") or now))
                running_lines.append(
                    f"- `{j['id']}` [{dur}経過 / pid={j.get('pid') or j.get('worker_pid')}] {j['title']} (log: `{j['log_path']}`)"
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
    with _locked_jobs() as data:
        _reconcile_running(data["jobs"])
        jobs = list(data["jobs"])
    if channel_id:
        jobs = [j for j in jobs if str(j.get("channel_id") or "") == str(channel_id)]
    return jobs[-limit:]


def format_jobs_list(channel_id: str | None = None, limit: int = 12) -> str:
    jobs = list_jobs(channel_id=channel_id, limit=limit)
    if not jobs:
        return "バックグラウンドジョブはありません。"
    now = time.time()
    lines = [f"**Background Jobs** ({len(jobs)})"]
    for j in reversed(jobs):
        st = j.get("status", "unknown")
        if st == "running":
            dur = _fmt_dur(now - float(j.get("started_at") or now))
            mark = "RUNNING"
        else:
            dur = _fmt_dur(float(j.get("finished_at") or now) - float(j.get("started_at") or now))
            mark = f"{st.upper()}(rc={j.get('exit_code')})"
        lines.append(f"- `{j['id']}` [{mark} · {dur}] {j['title']} (`{j.get('channel_name') or j.get('channel_id')}`)")
    return "\n".join(lines)


def kill_job(job_id: str) -> tuple[bool, str]:
    target: dict[str, Any] | None = None
    with _locked_jobs() as data:
        _reconcile_running(data["jobs"])
        for j in data["jobs"]:
            if j["id"] == job_id:
                target = dict(j)
                if j["status"] == "running":
                    j["status"] = "killed"
                    j["finished_at"] = time.time()
                    j["injected"] = False
                    j["notified"] = True
                break
    if not target:
        return False, f"ジョブ `{job_id}` が見つかりません。"
    if target.get("status") != "running":
        return False, f"ジョブ `{job_id}` はすでに `{target.get('status')}` です。"

    killed_any = False
    for key in ("pid", "worker_pid"):
        pid = target.get(key)
        if not pid:
            continue
        try:
            pgid = os.getpgid(int(pid))
            os.killpg(pgid, signal.SIGTERM)
            killed_any = True
        except ProcessLookupError:
            pass
        except PermissionError:
            try:
                os.kill(int(pid), signal.SIGTERM)
                killed_any = True
            except OSError:
                pass
        except OSError:
            pass

    return True, f"ジョブ `{job_id}` ({target['title']}) へ停止シグナルを送信しました。" if killed_any else f"ジョブ `{job_id}` を停止済みに更新しました。"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bg-task", description="DevBridge background job manager")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Launch a detached background job linked to current Discord channel")
    p_run.add_argument("--title", "-t", required=True, help="Short human-readable job title")
    p_run.add_argument("--channel", "-c", default=os.environ.get("DEVBRIDGE_CHANNEL_ID", ""), help="Discord channel ID")
    p_run.add_argument("--channel-name", default=os.environ.get("DEVBRIDGE_CHANNEL_NAME", ""), help="Display name")
    p_run.add_argument("--cwd", default=os.getcwd(), help="Working directory")
    p_run.add_argument("--no-notify", action="store_true", help="Do not post completion message to Discord")
    p_run.add_argument(
        "--worker",
        help="Shortcut: run $DEVBRIDGE_BG_WORKER_CMD --backend <worker> --cwd <cwd> <prompt> (default cmd: ai-worker)",
    )
    p_run.add_argument("--prompt", help="Prompt text when using --worker")
    p_run.add_argument("command", nargs=argparse.REMAINDER, help="Command after --")

    p_ls = sub.add_parser("list", help="List background jobs")
    p_ls.add_argument("--all", action="store_true", help="Show jobs across all channels")
    p_ls.add_argument("--channel", "-c", default=os.environ.get("DEVBRIDGE_CHANNEL_ID", ""))

    p_log = sub.add_parser("log", help="Tail job log")
    p_log.add_argument("job_id")
    p_log.add_argument("-n", "--lines", type=int, default=40)

    p_kill = sub.add_parser("kill", help="Stop a running job")
    p_kill.add_argument("job_id")

    p_w = sub.add_parser("_worker", help=argparse.SUPPRESS)
    p_w.add_argument("job_id")

    args = parser.parse_args(argv)

    if args.cmd == "_worker":
        return _run_worker(args.job_id)

    if args.cmd == "run":
        if args.worker:
            if not args.prompt:
                print("ERROR: --prompt is required with --worker", file=sys.stderr)
                return 2
            cmd = worker_command(args.worker, args.cwd, args.prompt)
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
        )
        print(json.dumps({"id": job["id"], "status": job["status"], "log_path": job["log_path"], "channel_id": job["channel_id"]}, ensure_ascii=False))
        return 0

    if args.cmd == "list":
        cid = None if args.all else (args.channel or None)
        print(format_jobs_list(channel_id=cid))
        return 0

    if args.cmd == "log":
        jobs = list_jobs(limit=MAX_STORED_JOBS)
        hit = next((j for j in jobs if j["id"] == args.job_id), None)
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

    return 0


if __name__ == "__main__":
    sys.exit(main())
