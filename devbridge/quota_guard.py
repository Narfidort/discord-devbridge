"""Quota guard for the main agy agent: usage modes, conversation rotation, Claude CLI fallback.

Modes (decided per agy quota group, from cached `agy /usage`):
  normal    : remaining above thresholds -> full agent work allowed
  eco       : 5h < DEVBRIDGE_ECO_5H_PCT or 1w < DEVBRIDGE_ECO_1W_PCT -> reply-only
              (agy hook blocks tools except reading + delegation to bg workers)
  exhausted : remaining <= DEVBRIDGE_EXHAUSTED_PCT, or agy returned RESOURCE_EXHAUSTED
              -> agy is not called; owner replies go to Claude Code CLI backends
                 (DEVBRIDGE_CLAUDE_BACKENDS, tried in order)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .common import STATE_DIR, atomic_json, ensure_state_dir, log, read_json

MODE_FILE = STATE_DIR / "agy-mode.json"

GEMINI_GROUP = "Gemini Models"
THIRD_PARTY_GROUP = "Claude and GPT models"

MODE_LABEL = {
    "normal": "通常",
    "eco": "省エネ（応答のみ）",
    "exhausted": "フォールバック（Claude CLI）",
}


@dataclass
class Thresholds:
    eco_5h: float = 10.0
    eco_1w: float = 3.0
    exhausted: float = 1.0
    rotate_tokens: int = 400_000
    rotate_turns: int = 20

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Thresholds":
        e = env or {}

        def g(k: str, d: float) -> float:
            try:
                return float(e.get(k) or os.environ.get(k) or d)
            except ValueError:
                return d

        return cls(
            eco_5h=g("DEVBRIDGE_ECO_5H_PCT", 10.0),
            eco_1w=g("DEVBRIDGE_ECO_1W_PCT", 3.0),
            exhausted=g("DEVBRIDGE_EXHAUSTED_PCT", 1.0),
            rotate_tokens=int(g("DEVBRIDGE_ROTATE_TOKENS", 400_000)),
            rotate_turns=int(g("DEVBRIDGE_ROTATE_TURNS", 20)),
        )


def quota_group_for_model(model: str) -> str:
    m = (model or "").lower()
    if m.startswith("gemini"):
        return GEMINI_GROUP
    return THIRD_PARTY_GROUP


def model_family(model: str) -> str:
    m = (model or "").lower()
    for fam in ("gemini", "claude", "gpt"):
        if m.startswith(fam):
            return fam
    return m


def _remaining(entry: dict[str, Any] | None, now: float) -> float | None:
    if not entry:
        return None
    ep = entry.get("resets_epoch")
    if ep is not None and float(ep) <= now:
        return 100.0
    if entry.get("remaining_percentage") is not None:
        return float(entry["remaining_percentage"])
    if entry.get("used_percentage") is not None:
        return 100.0 - float(entry["used_percentage"])
    return None


def group_remaining(usage: dict[str, Any] | None, group: str, now: float | None = None) -> tuple[float | None, float | None]:
    """Return (5h remaining %, 1w remaining %) for an agy quota group."""
    now = time.time() if now is None else now
    g = ((usage or {}).get("groups") or {}).get(group) or {}
    return _remaining(g.get("5h"), now), _remaining(g.get("weekly"), now)


def decide_mode(
    usage: dict[str, Any] | None,
    group: str,
    th: Thresholds,
    *,
    exhausted_until: float = 0.0,
    now: float | None = None,
) -> str:
    now = time.time() if now is None else now
    if exhausted_until and exhausted_until > now:
        return "exhausted"
    r5, r1w = group_remaining(usage, group, now)
    vals = [v for v in (r5, r1w) if v is not None]
    if vals and min(vals) <= th.exhausted:
        return "exhausted"
    if (r5 is not None and r5 < th.eco_5h) or (r1w is not None and r1w < th.eco_1w):
        return "eco"
    return "normal"


_RESETS_RE = re.compile(r"Resets in\s+(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s)?", re.IGNORECASE)


def parse_resets_in(text: str) -> int | None:
    """Parse 'Resets in 4h13m26s' -> seconds."""
    m = _RESETS_RE.search(text or "")
    if not m or not any(m.groups()):
        return None
    h, mi, s = (int(x) if x else 0 for x in m.groups())
    return h * 3600 + mi * 60 + s


def is_quota_error(text: str | None) -> bool:
    t = (text or "").lower()
    return "resource_exhausted" in t or "quota reached" in t or "usage limit reached" in t


def downgrade_model(model: str) -> str:
    """Eco mode: cap reasoning effort at medium for agy models with an effort suffix."""
    for suf in ("-xhigh", "-high"):
        if model.endswith(suf):
            return model[: -len(suf)] + "-medium"
    return model


def write_mode_file(mode: str, group: str, model: str) -> None:
    """Shared with devbridge/agy_hook.py (agy PreToolUse hook)."""
    ensure_state_dir()
    cur = read_json(MODE_FILE, {})
    if cur.get("mode") == mode and cur.get("group") == group and cur.get("model") == model:
        return
    atomic_json(MODE_FILE, {"mode": mode, "group": group, "model": model, "updated": int(time.time())})


# ---------------------------------------------------------------- rotation

def usage_delta(cur: dict[str, Any] | None, prev: dict[str, Any] | None) -> dict[str, int]:
    """agy reports cumulative usage per conversation; return this call's share."""
    cur = cur or {}
    prev = prev or {}
    out: dict[str, int] = {}
    for k in ("input_tokens", "cache_read_tokens", "output_tokens", "thinking_tokens"):
        c = int(cur.get(k) or 0)
        p = int(prev.get(k) or 0)
        out[k] = c - p if c >= p else c
    return out


def rotation_reason(meta: dict[str, Any] | None, model: str, th: Thresholds) -> str | None:
    """Decide whether the channel's agy conversation should be restarted with a handoff."""
    if not meta:
        return None
    if meta.get("family") and meta["family"] != model_family(model):
        return "モデル系統の切り替え"
    last = meta.get("last_call") or {}
    ctx = int(last.get("input_tokens") or 0) + int(last.get("cache_read_tokens") or 0)
    if ctx >= th.rotate_tokens:
        return f"前回の読込 {ctx // 1000}k tokens"
    if int(meta.get("turns") or 0) >= th.rotate_turns:
        return f"{meta['turns']} 往復"
    return None


# ---------------------------------------------------------------- Claude CLI fallback

def parse_claude_backends(spec: str | None) -> list[tuple[str, str, Path, str]]:
    """Parse DEVBRIDGE_CLAUDE_BACKENDS.

    Format: comma-separated `name=CLAUDE_CONFIG_DIR[:Label]`, tried in order, e.g.
      `primary=~/.claude-primary:Claude Primary,secondary=~/.claude-secondary`
    Empty -> a single backend using the default Claude Code config dir (~/.claude).
    Returns [(name, label, config_dir, usage_cache_filename), ...].
    """
    out: list[tuple[str, str, Path, str]] = []
    for item in (spec or "").split(","):
        item = item.strip()
        if not item or "=" not in item:
            continue
        name, rest = item.split("=", 1)
        name = re.sub(r"[^A-Za-z0-9_-]+", "-", name.strip()) or "claude"
        path_str, _, label = rest.partition(":")
        # Allow Windows drive letters such as C:/... (single letter before ':')
        if len(path_str) == 1 and label:
            path_part, _, label = label.partition(":")
            path_str = f"{path_str}:{path_part}"
        out.append((name, label.strip() or name, Path(path_str.strip()).expanduser(), f"usage-{name}.json"))
    if not out:
        out.append(("claude", "Claude", Path.home() / ".claude", "usage-claude.json"))
    return out


CLAUDE_BACKENDS = parse_claude_backends(os.environ.get("DEVBRIDGE_CLAUDE_BACKENDS"))
CLAUDE_RATE_PATTERNS = ("rate limit", "rate_limit", "usage limit", "hit your limit", "429", "overloaded", "quota")


@dataclass
class FallbackResult:
    text: str | None
    session_id: str | None
    backend: str | None
    label: str = ""
    error: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)


def _claude_backend_cooling(name: str, st: dict[str, Any], now: float) -> bool:
    return float((st.get(name) or {}).get("cooldown_until") or 0) > now


def _claude_usage_full(cache_file: Path, now: float) -> bool:
    u = read_json(cache_file, None)
    if not isinstance(u, dict):
        return False
    for key in ("five_hour", "seven_day"):
        v = u.get(key) or {}
        ep = v.get("resets_epoch")
        if ep is not None and float(ep) <= now:
            continue
        if float(v.get("used_percentage") or 0) >= 99.0:
            return True
    return False


def summarize_claude_tool(block: dict[str, Any]) -> str:
    name = str(block.get("name") or "tool")
    inp = block.get("input") or {}
    arg = inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("description") or ""
    arg = " ".join(str(arg).split())
    if arg and name in ("Read", "Edit", "Write") and "/" in arg:
        arg = Path(arg).name
    return f"{name}: {arg[:70]}" if arg else name


def run_claude_fallback(
    prompt: str,
    cwd: Path,
    *,
    session: dict[str, Any] | None,
    cooldowns: dict[str, Any],
    model: str | None = None,
    timeout_min: int = 30,
    on_tool: Callable[[str], None] | None = None,
    on_backend: Callable[[str], None] | None = None,
    proc_holder: dict[str, Any] | None = None,
    build_fresh_prompt: Callable[[], str] | None = None,
) -> tuple[FallbackResult, dict[str, Any]]:
    """Run the owner's message on Claude Code CLI (CLAUDE_BACKENDS, in order).

    Returns (result, updated cooldowns). `session` = {"backend", "session_id"} for --resume.
    `build_fresh_prompt` is used when a new session has to be started (adds handoff context).
    """
    now = time.time()
    cooldowns = dict(cooldowns or {})
    last_err = "利用可能な Claude CLI がありません"
    for name, label, cfg_dir, cache in CLAUDE_BACKENDS:
        if not cfg_dir.exists():
            continue
        if _claude_backend_cooling(name, cooldowns, now) or _claude_usage_full(STATE_DIR / cache, now):
            last_err = f"{label} は上限に達しています"
            continue
        resume_id = session.get("session_id") if session and session.get("backend") == name else None
        body = prompt if resume_id or build_fresh_prompt is None else build_fresh_prompt()
        if on_backend:
            on_backend(label)
        res = _run_claude_once(name, label, cfg_dir, body, cwd, resume_id, model, timeout_min, on_tool, proc_holder)
        if res.error and resume_id and "no conversation found" in res.error.lower():
            body = build_fresh_prompt() if build_fresh_prompt else prompt
            res = _run_claude_once(name, label, cfg_dir, body, cwd, None, model, timeout_min, on_tool, proc_holder)
        if res.error and any(p in res.error.lower() for p in CLAUDE_RATE_PATTERNS):
            secs = parse_resets_in(res.error) or 1800
            cooldowns[name] = {"cooldown_until": now + secs, "error": res.error[:200]}
            log(f"fallback {name} rate-limited: {res.error[:200]!r}")
            last_err = f"{label}: {res.error[:200]}"
            continue
        return res, cooldowns
    return FallbackResult(text=None, session_id=None, backend=None, error=last_err), cooldowns


def _run_claude_once(
    name: str,
    label: str,
    cfg_dir: Path,
    prompt: str,
    cwd: Path,
    resume_id: str | None,
    model: str | None,
    timeout_min: int,
    on_tool: Callable[[str], None] | None,
    proc_holder: dict[str, Any] | None,
) -> FallbackResult:
    env = dict(os.environ)
    if cfg_dir != Path.home() / ".claude":
        env["CLAUDE_CONFIG_DIR"] = str(cfg_dir)
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("ANTHROPIC_BASE_URL", None)
    cmd = [
        "claude", "-p",
        "--output-format", "stream-json", "--verbose",
        "--permission-mode", "bypassPermissions",
    ]
    if model:
        cmd += ["--model", model]
    if resume_id:
        cmd += ["--resume", resume_id]
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(cwd), env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        )
    except OSError as exc:
        return FallbackResult(None, None, name, label, error=f"claude CLI 起動失敗: {exc}")
    if proc_holder is not None:
        proc_holder["proc"] = proc
        proc_holder["pid"] = proc.pid

    timer = threading.Timer(max(1, timeout_min) * 60, proc.kill)
    timer.daemon = True
    timer.start()
    err_lines: list[str] = []
    t_err = threading.Thread(target=lambda: err_lines.extend(proc.stderr), daemon=True)  # type: ignore[arg-type]
    t_err.start()
    result: dict[str, Any] = {}
    session_id = resume_id
    texts: list[str] = []
    try:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(prompt)
        proc.stdin.close()
        for raw in proc.stdout:
            line = raw.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("session_id"):
                session_id = ev["session_id"]
            if ev.get("type") == "assistant":
                for blk in (ev.get("message") or {}).get("content") or []:
                    if blk.get("type") == "tool_use" and on_tool:
                        on_tool(summarize_claude_tool(blk))
                    elif blk.get("type") == "text" and blk.get("text"):
                        texts.append(blk["text"])
            elif ev.get("type") == "result":
                result = ev
        proc.wait(timeout=60)
    finally:
        timer.cancel()
        if proc.poll() is None:
            proc.kill()
        t_err.join(timeout=5)

    stderr = "".join(err_lines).strip()
    if proc_holder is not None and proc_holder.get("aborted"):
        return FallbackResult(None, session_id, name, label, error="ユーザー指示（`!abort`）により中断しました。")
    text = (result.get("result") or "").strip() or (texts[-1].strip() if texts else "")
    if result.get("is_error") or (proc.returncode not in (0, None) and not text):
        detail = text or (stderr.splitlines()[-1] if stderr else f"exit={proc.returncode}")
        return FallbackResult(None, session_id, name, label, error=str(detail)[:400])
    return FallbackResult(text or "（応答テキストが空でした）", session_id, name, label, usage=result.get("usage") or {})
