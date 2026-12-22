"""Antigravity CLI (agy) headless runner with stream-json progress & quota check."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .common import NO_WINDOW, ROOT, STATE_DIR, atomic_json, ensure_state_dir, log, read_json
from .quota_guard import CLAUDE_BACKENDS, is_quota_error, parse_resets_in

DEFAULT_MODEL = "gemini-4-neon-high"
USAGE_CACHE_FILE = STATE_DIR / "usage-agy.json"
USAGE_LABEL = os.environ.get("DEVBRIDGE_AGENT_SHORT") or "agy"
AI_WORKER_CONFIG_DIR = Path(
    os.environ.get("DEVBRIDGE_AI_WORKER_CONFIG_DIR") or (Path.home() / ".config" / "ai-worker")
).expanduser()
CLAUDE_USAGE_PROBE = (os.environ.get("DEVBRIDGE_CLAUDE_USAGE_PROBE") or "1").strip().lower() not in ("0", "false", "no", "off")


def agy_env() -> dict[str, str]:
    """Build environment for headless `agy` execution.

    When devbridge runs as a background service without an interactive logon
    session (e.g. a Windows scheduled task), the OS credential store may be
    unavailable. If the user signed in via `agy login --no-browser`, agy keeps the
    token in file-based storage and selects it when an SSH session env var is
    present, so we emulate one in that case.
    """
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    if os.name == "nt" and not env.get("SSH_CONNECTION"):
        token_file = Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token-unified"
        if token_file.exists():
            env["SSH_CONNECTION"] = "127.0.0.1 0 127.0.0.1 22"
    return env

TOOL_JA = {
    "run_command": "コマンド実行",
    "read_file": "ファイル読込",
    "view_file": "ファイル読込",
    "write_file": "ファイル作成",
    "edit_file": "ファイル編集",
    "replace_file_content": "ファイル編集",
    "multi_replace_file_content": "ファイル編集",
    "grep_search": "コード検索",
    "find_by_name": "ファイル検索",
    "list_dir": "ディレクトリ確認",
    "search_web": "Web検索",
    "read_url_content": "Web取得",
    "invoke_subagent": "サブエージェント",
}


def find_agy(explicit: str | None = None) -> str | None:
    if explicit and Path(explicit).exists():
        return explicit
    found = shutil.which("agy")
    if found:
        return found
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe",
        Path.home() / ".local" / "bin" / "agy",
        Path.home() / ".local" / "bin" / "agy.exe",
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return None


def summarize_tool(name: str, params: dict[str, Any] | None) -> str:
    params = params if isinstance(params, dict) else {}
    arg = (
        params.get("CommandLine")
        or params.get("Path")
        or params.get("TargetFile")
        or params.get("Query")
        or params.get("query")
        or params.get("Url")
        or params.get("Description")
        or ""
    )
    if arg and ("/" in str(arg) or "\\" in str(arg)) and name in (
        "read_file",
        "view_file",
        "write_file",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
    ):
        arg = Path(str(arg)).name
    arg_clean = " ".join(str(arg).split())
    label = TOOL_JA.get(name, name)
    return f"{label}: {arg_clean[:70]}" if arg_clean else label


@dataclass
class Progress:
    timeout_min: int = 0
    started_at: float = field(default_factory=time.time)
    tools: int = 0
    now: str = "考えています..."
    last: str = ""
    recent_tools: list[str] = field(default_factory=list)
    last_event_at: float = field(default_factory=time.time)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def on_tool(self, summary: str) -> None:
        with self._lock:
            self.tools += 1
            self.now = summary
            self.last_event_at = time.time()
            self.recent_tools.append(summary)
            if len(self.recent_tools) > 6:
                self.recent_tools = self.recent_tools[-6:]

    def on_text(self, snippet: str) -> None:
        cleaned = " ".join(snippet.split())
        if not cleaned:
            return
        with self._lock:
            self.last = cleaned[:100]
            self.now = "応答をまとめています..."
            self.last_event_at = time.time()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "elapsed_sec": int(time.time() - self.started_at),
                "idle_sec": int(time.time() - self.last_event_at),
                "tools": self.tools,
                "now": self.now,
                "recent_tools": list(self.recent_tools),
            }

    def render(self) -> str:
        with self._lock:
            elapsed = int(time.time() - self.started_at)
            mins, secs = divmod(elapsed, 60)
            dur = f"{mins}m{secs:02d}s" if mins else f"{secs}s"
            step_label = f" · {self.tools} steps" if self.tools else ""
            lines = [
                f"-# Working — {dur}{step_label}",
                f"> {self.now}",
            ]
            return "\n".join(lines)


@dataclass
class AgyResult:
    text: str | None
    conversation_id: str | None
    error: str | None = None
    session_expired: bool = False
    duration_sec: float = 0.0
    num_turns: int = 0
    usage: dict[str, Any] = field(default_factory=dict)
    quota_exhausted: bool = False
    resets_in_sec: int | None = None


def _flush_pending_intermediate(
    state: dict[str, Any],
    on_intermediate: Callable[[str], None] | None,
) -> None:
    pending = (state.get("pending_intermediate") or "").strip()
    if not pending:
        return
    state["pending_intermediate"] = None
    state["pending_intermediate_at"] = 0.0
    emitted: list[str] = state.setdefault("emitted_intermediates", [])
    if emitted and emitted[-1] == pending:
        return
    emitted.append(pending)
    if on_intermediate is not None:
        try:
            on_intermediate(pending)
        except Exception as exc:
            log(f"on_intermediate callback failed: {exc}")


def parse_stream_event(
    ev: dict[str, Any],
    prog: Progress | None,
    state: dict[str, Any],
    on_intermediate: Callable[[str], None] | None = None,
) -> None:
    """Process a single parsed NDJSON event from `agy --output-format stream-json`."""
    kind = ev.get("event")
    if kind == "init":
        cid = ev.get("conversation_id")
        if cid:
            state["conversation_id"] = cid
    elif kind == "step_update":
        su = ev.get("step_update") or {}
        if su.get("conversation_id"):
            state["conversation_id"] = su["conversation_id"]
        stype = su.get("step_type")
        sstate = su.get("state")
        if stype == "tool" and sstate == "ACTIVE":
            # Any prior completed agent_response before a new tool call is guaranteed intermediate.
            _flush_pending_intermediate(state, on_intermediate)
            tname = su.get("tool_name") or (su.get("tool_info") or {}).get("name") or "tool"
            params = (su.get("tool_info") or {}).get("parameters")
            if prog:
                prog.on_tool(summarize_tool(str(tname), params))
        elif stype == "agent_response":
            delta = su.get("text_delta") or ""
            turn_chunks: list[str] = state.setdefault("turn_chunks", [])
            if delta:
                state["chunks"].append(delta)
                turn_chunks.append(delta)
            if sstate == "DONE":
                completed = "".join(turn_chunks).strip()
                turn_chunks.clear()
                if completed:
                    if prog:
                        prog.on_text(completed)
                    if state.get("pending_intermediate"):
                        _flush_pending_intermediate(state, on_intermediate)
                    state["pending_intermediate"] = completed
                    state["pending_intermediate_at"] = time.time()
    elif kind == "result":
        res = ev.get("result") or {}
        state["result"] = res
        if res.get("conversation_id"):
            state["conversation_id"] = res["conversation_id"]


def run_agy(
    prompt: str,
    conversation_id: str | None = None,
    model: str = DEFAULT_MODEL,
    timeout_min: int = 0,
    agy_exe: str | None = None,
    progress: Progress | None = None,
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
    on_intermediate: Callable[[str], None] | None = None,
    proc_holder: dict[str, Any] | None = None,
) -> AgyResult:
    exe = find_agy(agy_exe)
    if not exe:
        return AgyResult(
            text=None,
            conversation_id=conversation_id,
            error=(
                "agy CLI が見つかりません。ブリッジを動かすマシンに Antigravity CLI を公式手順でインストールし、"
                "PATH を通すか `.env` の `AGY_EXE` に実行ファイルのフルパスを指定してください。"
            ),
        )

    effective_prompt = prompt
    prompt_file: Path | None = None
    if len(prompt) > 4500:
        ensure_state_dir()
        pdir = STATE_DIR / "prompts"
        pdir.mkdir(parents=True, exist_ok=True)
        prompt_file = pdir / f"p_{int(time.time() * 1000)}.md"
        prompt_file.write_text(prompt, encoding="utf-8")
        abs_p = str(prompt_file.resolve())
        effective_prompt = (
            f"Read the full user request and context in `{abs_p}`, follow every instruction inside it, "
            "and reply concisely in Japanese."
        )

    cmd = [
        exe,
        "--output-format",
        "stream-json",
        "--model",
        model,
        "--dangerously-skip-permissions",
        "--print-timeout",
        f"{timeout_min}m" if timeout_min and timeout_min > 0 else "0s",
    ]
    if conversation_id:
        cmd += ["--conversation", conversation_id]
    cmd.append(f"--print={effective_prompt}")

    env = agy_env()
    if extra_env:
        for k, v in extra_env.items():
            if v is not None:
                env[k] = str(v)

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(cwd or ROOT),
        env=env,
        creationflags=NO_WINDOW,
    )
    if proc_holder is not None:
        proc_holder["proc"] = proc
        proc_holder["pid"] = proc.pid

    stderr_lines: list[str] = []

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            stderr_lines.append(line)

    t_err = threading.Thread(target=_drain_stderr, daemon=True)
    t_err.start()

    timed_out = threading.Event()

    def _kill() -> None:
        timed_out.set()
        try:
            proc.kill()
        except OSError:
            pass

    timer: threading.Timer | None = None
    if timeout_min and timeout_min > 0:
        timer = threading.Timer(timeout_min * 60 + 30, _kill)
        timer.daemon = True
        timer.start()

    state_lock = threading.Lock()
    state: dict[str, Any] = {
        "conversation_id": conversation_id,
        "chunks": [],
        "turn_chunks": [],
        "pending_intermediate": None,
        "pending_intermediate_at": 0.0,
        "emitted_intermediates": [],
        "result": None,
    }
    stop_flusher = threading.Event()

    def _intermediate_flusher() -> None:
        """If an agent_response finished but the process stays alive (e.g. waiting on subagents), emit it promptly."""
        while not stop_flusher.wait(3.0):
            if on_intermediate is None:
                continue
            with state_lock:
                pending_at = float(state.get("pending_intermediate_at") or 0.0)
                if state.get("pending_intermediate") and pending_at and (time.time() - pending_at >= 12.0):
                    _flush_pending_intermediate(state, on_intermediate)

    t_flush = threading.Thread(target=_intermediate_flusher, daemon=True)
    t_flush.start()

    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            with state_lock:
                parse_stream_event(ev, progress, state, on_intermediate=on_intermediate)
        proc.wait(timeout=60)
    finally:
        stop_flusher.set()
        t_flush.join(timeout=3)
        if timer is not None:
            timer.cancel()
        if proc.poll() is None:
            proc.kill()
        t_err.join(timeout=5)
        if prompt_file and prompt_file.exists():
            try:
                prompt_file.unlink()
            except OSError:
                pass

    stderr = "".join(stderr_lines).strip()
    res = state.get("result") or {}
    cid = state.get("conversation_id")
    streamed_text = "".join(state["chunks"]).strip()
    final_text = (res.get("response") or "").strip() or (state.get("pending_intermediate") or "").strip() or streamed_text or None
    emitted_list: list[str] = state.get("emitted_intermediates") or []
    already_emitted = False
    if final_text and emitted_list and final_text.strip() == emitted_list[-1].strip():
        # Already streamed to Discord as an intermediate message; suppress duplicate send.
        final_text = None
        already_emitted = True
    status = str(res.get("status") or "").upper()

    # Log telemetry
    try:
        ensure_state_dir()
        with open(STATE_DIR / "usage_log.jsonl", "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "at": datetime.now().isoformat(timespec="seconds"),
                        "model": model,
                        "conversation_id": cid,
                        "status": status or f"rc={proc.returncode}",
                        "duration_sec": res.get("duration_seconds"),
                        "num_turns": res.get("num_turns"),
                        "usage": res.get("usage"),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    except OSError:
        pass

    lower_err = stderr.lower()
    if timed_out.is_set():
        return AgyResult(
            text=final_text,
            conversation_id=cid,
            error=f"{timeout_min} 分の上限を超えたため中断しました。",
        )

    if conversation_id and (
        "conversation not found" in lower_err
        or "unknown conversation" in lower_err
        or "no conversation" in lower_err
    ):
        return AgyResult(
            text=None,
            conversation_id=None,
            error="前回の会話セッションが見つかりませんでした。セッションをリセットしましたので、もう一度送信してください。",
            session_expired=True,
        )

    if "unauthenticated" in lower_err or "login" in lower_err and proc.returncode != 0 and not final_text:
        return AgyResult(
            text=None,
            conversation_id=cid,
            error=(
                "agy のログインが切れています。ブリッジを動かしているユーザーで `agy login`"
                "（SSH 経由なら `agy login --no-browser`）を実行して再ログインしてください。"
            ),
        )

    if proc_holder is not None and proc_holder.get("aborted"):
        return AgyResult(
            text=None,
            conversation_id=cid,
            error="ユーザー指示（`!abort`）により中断しました。",
        )

    if status not in ("", "SUCCESS") or (proc.returncode != 0 and not final_text and not already_emitted):
        log(f"agy failed rc={proc.returncode} status={status} stderr={stderr[-400:]!r}")
        detail = stderr.splitlines()[-1] if stderr else (res.get("error") or f"exit={proc.returncode}")
        quota_hit = is_quota_error(stderr) or is_quota_error(str(res.get("error") or ""))
        return AgyResult(
            text=final_text,
            conversation_id=cid,
            error=f"agy 実行でエラーが発生しました: {str(detail)[:300]}",
            quota_exhausted=quota_hit,
            resets_in_sec=parse_resets_in(stderr) if quota_hit else None,
        )

    return AgyResult(
        text=None if already_emitted else (final_text or "（応答テキストが空でした）"),
        conversation_id=cid,
        duration_sec=float(res.get("duration_seconds") or 0.0),
        num_turns=int(res.get("num_turns") or 0),
        usage=res.get("usage") or {},
    )


def _parse_iso_epoch(iso: str | None) -> float | None:
    if not iso:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ"):
        try:
            return datetime.strptime(iso, fmt).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
    return None


def render_bar(pct: float, width: int = 10) -> str:
    """Render remaining percentage (0..100) as a block bar."""
    clamped = max(0.0, min(100.0, float(pct)))
    filled = round(width * clamped / 100.0)
    return "█" * filled + "░" * (width - filled)


def fetch_usage_data(agy_exe: str | None = None) -> dict[str, Any] | None:
    """Query `agy --print=/usage --output-format json` and cache to <state>/usage-agy.json."""
    exe = find_agy(agy_exe)
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "--output-format", "json", "--print=/usage"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            cwd=str(ROOT),
            env=agy_env(),
            creationflags=NO_WINDOW,
        )
    except Exception as exc:
        log(f"fetch_usage_data error: {exc}")
        return None

    try:
        data = json.loads(proc.stdout)
        groups = (data.get("command") or {}).get("data", {}).get("groups", [])
    except Exception:
        log(f"fetch_usage_data parse error rc={proc.returncode}: {(proc.stdout or proc.stderr)[:300]!r}")
        return None

    now_ts = time.time()
    rec: dict[str, Any] = {
        "updated": datetime.now().strftime("%m/%d %H:%M"),
        "captured_at": now_ts,
        "groups": {},
    }
    for g in groups:
        gname = g.get("name") or "?"
        for b in g.get("buckets", []):
            frac = b.get("remaining_fraction")
            if frac is None:
                continue
            rem_pct = round(float(frac) * 100.0, 1)
            win = b.get("window") or "?"
            reset_iso = b.get("reset_time")
            ep = _parse_iso_epoch(reset_iso)
            entry: dict[str, Any] = {
                "remaining_percentage": rem_pct,
                "used_percentage": round(100.0 - rem_pct, 1),
                "resets": reset_iso,
            }
            if ep is not None:
                entry["resets_epoch"] = ep
            rec["groups"].setdefault(gname, {})[win] = entry
            if "Gemini" in gname:
                mapped = {"5h": "five_hour", "weekly": "seven_day"}.get(win)
                if mapped:
                    rec[mapped] = entry

    ensure_state_dir()
    atomic_json(USAGE_CACHE_FILE, rec)
    return rec


def get_usage_data(agy_exe: str | None = None, max_age_sec: float = 900.0, force: bool = False) -> dict[str, Any] | None:
    cached = read_json(USAGE_CACHE_FILE, None)
    if not force and isinstance(cached, dict):
        age = time.time() - float(cached.get("captured_at") or 0.0)
        if age < max_age_sec and (cached.get("five_hour") or cached.get("seven_day")):
            return cached
    fresh = fetch_usage_data(agy_exe)
    return fresh or (cached if isinstance(cached, dict) else None)




CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
_CLAUDE_CLI_VER: str | None = None


def _claude_cli_version() -> str:
    global _CLAUDE_CLI_VER
    if _CLAUDE_CLI_VER:
        return _CLAUDE_CLI_VER
    try:
        out = subprocess.run(["claude", "--version"], capture_output=True, text=True, timeout=10).stdout
        _CLAUDE_CLI_VER = out.split()[0] if out.strip() else "2.1.353"
    except Exception:
        _CLAUDE_CLI_VER = "2.1.353"
    return _CLAUDE_CLI_VER


def _fetch_claude_oauth_usage(config_dir: Path, cache_file: Path, *, max_age_sec: float = 600.0) -> dict[str, Any] | None:
    """Read-only OAuth usage query for a Claude Code subscription login (cached)."""
    now = time.time()
    cached = read_json(cache_file, None)
    if isinstance(cached, dict) and now - float(cached.get("captured_at") or 0.0) < max_age_sec:
        return cached
    if not CLAUDE_USAGE_PROBE:
        return cached if isinstance(cached, dict) else None

    cred = config_dir / ".credentials.json"
    if not cred.exists():
        return cached if isinstance(cached, dict) else None
    try:
        oauth = json.loads(cred.read_text(encoding="utf-8")).get("claudeAiOauth") or {}
    except Exception:
        return cached if isinstance(cached, dict) else None

    tok, exp = oauth.get("accessToken"), oauth.get("expiresAt")
    if not tok or (exp and float(exp) / 1000.0 < now + 60):
        return cached if isinstance(cached, dict) else None

    req = urllib.request.Request(
        CLAUDE_USAGE_URL,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {tok}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": f"claude-cli/{_claude_cli_version()} (external, cli)",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read() or b"{}")
    except Exception:
        return cached if isinstance(cached, dict) else None

    rec: dict[str, Any] = {
        "updated": datetime.now().strftime("%m/%d %H:%M"),
        "captured_at": now,
    }
    for key in ("five_hour", "seven_day"):
        w = data.get(key) or {}
        pct = w.get("utilization", w.get("used_percentage"))
        if pct is None:
            continue
        ep = _parse_iso_epoch(w.get("resets_at"))
        rec[key] = {
            "used_percentage": float(pct),
            "resets_epoch": ep,
        }
    if "five_hour" in rec or "seven_day" in rec:
        ensure_state_dir()
        atomic_json(cache_file, rec)
        return rec
    return cached if isinstance(cached, dict) else None


def _format_quota_pair(prefix: str, u: dict[str, Any] | None, *, width: int, now: float) -> list[str]:
    if not u or not (u.get("five_hour") or u.get("seven_day")):
        return []
    out: list[str] = []
    for key, label in (("five_hour", "5h"), ("seven_day", "1w")):
        v = u.get(key)
        if not v:
            continue
        if v.get("remaining_percentage") is not None:
            left = float(v["remaining_percentage"])
        elif v.get("used_percentage") is not None:
            left = 100.0 - float(v["used_percentage"])
        else:
            continue
        ep = v.get("resets_epoch")
        if ep is not None:
            if ep <= now:
                left = 100.0
                reset_str = " ↻済"
            elif ep - now < 24 * 3600:
                reset_str = f" ↻{datetime.fromtimestamp(ep):%H:%M}"
            else:
                reset_str = f" ↻{datetime.fromtimestamp(ep):%m/%d}"
        else:
            reset_str = ""
        tag = f"{prefix} {label}"
        out.append(f"{tag:<9} {render_bar(left, width)}{left:>4.0f}%{reset_str}")
    return out

def _worker_status_rows(now: float, width: int = 10, *, force_claude: bool = False) -> list[str]:
    """Build Claude CLI quota bars + other worker backends' cooldown status (from ai-worker state)."""
    state_file = AI_WORKER_CONFIG_DIR / "state.json"
    st_backends: dict[str, Any] = {}
    if state_file.exists():
        try:
            st_backends = (json.loads(state_file.read_text(encoding="utf-8")) or {}).get("backends") or {}
        except Exception:
            st_backends = {}

    rows: list[str] = []
    max_age = 0.0 if force_claude else 600.0

    # Claude Code subscription logins: real 5h/1w quota bars via OAuth usage endpoint
    claude_names: set[str] = set()
    for name, label, cdir, cache_name in CLAUDE_BACKENDS:
        claude_names.add(name)
        if not cdir.exists():
            continue
        u = _fetch_claude_oauth_usage(cdir, STATE_DIR / cache_name, max_age_sec=max_age)
        bar_lines = _format_quota_pair(name[:5], u, width=width, now=now)
        if bar_lines:
            rows.extend(bar_lines)

    # Other worker backends (no remaining-% endpoint): compact ready/cooldown + call count
    api_rows: list[str] = []
    for name, info in sorted(st_backends.items()):
        if name in claude_names or not isinstance(info, dict):
            continue
        calls = int(info.get("calls", 0))
        cd = max(0, int(info.get("cooldown_until", 0)) - int(now))
        st_str = f"cooldown {cd // 60}m" if cd > 0 else "ready"
        api_rows.append(f"{name[:9]:<9} {st_str:<10} ({calls})")

    if rows and api_rows:
        rows.append("")
    rows.extend(api_rows)
    return rows


def format_usage_bars(u: dict[str, Any] | None, *, width: int = 10, now_ts: float | None = None) -> str:
    """Format the main agent's 5h & 1w remaining quota as aligned progress bars."""
    if not u or not (u.get("five_hour") or u.get("seven_day")):
        return "-# Quota unavailable (`!usage`)"

    now = time.time() if now_ts is None else now_ts
    stale = now - float(u.get("captured_at") or 0.0) > 3 * 3600
    updated = u.get("updated") or "?"
    rows: list[str] = []

    for key, label in (("five_hour", "5h"), ("seven_day", "1w")):
        v = u.get(key)
        if not v:
            rows.append(f"{USAGE_LABEL} {label} ―")
            continue
        if v.get("remaining_percentage") is not None:
            left = float(v["remaining_percentage"])
        elif v.get("used_percentage") is not None:
            left = 100.0 - float(v["used_percentage"])
        else:
            rows.append(f"{USAGE_LABEL} {label} ―")
            continue

        ep = v.get("resets_epoch")
        if ep is not None:
            if ep <= now:
                left = 100.0
                reset_str = " ↻済"
            elif ep - now < 24 * 3600:
                reset_str = f" ↻{datetime.fromtimestamp(ep):%H:%M}"
            else:
                reset_str = f" ↻{datetime.fromtimestamp(ep):%m/%d}"
        else:
            reset_str = ""

        rows.append(f"{USAGE_LABEL} {label} {render_bar(left, width)}{left:>4.0f}%{reset_str}")

    worker_rows = _worker_status_rows(now, width=width)
    if worker_rows:
        rows.append("")
        rows.extend(worker_rows)
    header = f"-# Quota · {updated}{' (stale)' if stale else ''}"
    return header + "\n```\n" + "\n".join(rows) + "\n```"


def check_usage(agy_exe: str | None = None) -> str:
    u = fetch_usage_data(agy_exe)
    if not u:
        return "Quota fetch failed. Check `agy login --status`."
    return format_usage_bars(u)
