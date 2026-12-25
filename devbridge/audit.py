"""Structured audit log (`.state/audit.jsonl`).

STDLIB ONLY: imported by `agy_hook.py` (system python3, outside the venv).

Every governance-relevant event is appended as one JSON line:

    {"ts": 1767000000.0, "event_type": "access", "domain": "proj-a",
     "channel_id": "...", "actor": "agy", "action": "write", "target": "/srv/x.py",
     "decision": "deny", "reason": "...", "meta": {...}}

Event types used across devbridge (free-form strings are accepted too):

- `access`        borrow-check result of the agy hook (decision allow / deny / warn)
- `approval`      human approval gate (decision grant / revoke / consume / approve / deny / expire)
- `verification`  post-run verification gate (decision pass / fail)
- `loop`          loop-engine state transition (meta.from / meta.to)
- `request`       ops-req submit / resolve / reject
- `lock`          ops-lock acquire / release / conflict

Writes take an exclusive flock and never raise from `safe_log_event` (the hook
must never break an agent run because logging failed). Secrets are masked before
anything touches disk.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import time
import unicodedata
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parent.parent
_STATE_DIR = Path(os.environ.get("DEVBRIDGE_STATE_DIR") or (ROOT / ".state"))
AUDIT_FILE = Path(os.environ.get("DEVBRIDGE_AUDIT_FILE") or (_STATE_DIR / "audit.jsonl"))
MAX_BYTES = int(os.environ.get("DEVBRIDGE_AUDIT_MAX_BYTES") or 5 * 1024 * 1024)
MAX_FIELD = 500
PHONE_WIDTH = 48
_TZ = timezone(timedelta(hours=int(os.environ.get("DEVBRIDGE_TZ_OFFSET_HOURS") or 9)))

FIELDS = ("ts", "event_type", "domain", "channel_id", "actor", "action", "target", "decision", "reason", "meta")

# ------------------------------------------------------------------ secret masking

MASK = "***"
_SECRET_KEY = r"(?:[A-Za-z0-9_\-]*(?:token|secret|passw(?:or)?d|passwd|pwd|api[_\-]?key|apikey|auth|credential|private[_\-]?key|access[_\-]?key|session[_\-]?id|cookie)[A-Za-z0-9_\-]*)"
_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # -----BEGIN ... PRIVATE KEY----- blocks
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S), "-----PRIVATE KEY " + MASK + "-----"),
    # Authorization: Bot xxx / Basic xxx  and bare "Bearer xxx"
    (re.compile(r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?(?:bot|basic|bearer)\s+)[^\s\"',;]+"), r"\1" + MASK),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=\-]{8,}"), r"\1 " + MASK),
    # KEY=value / "key": "value" / key: value
    (re.compile(r"(?i)(\b" + _SECRET_KEY + r"\b[\"']?\s*[:=]\s*[\"']?)([^\s\"',;&]+)"), r"\1" + MASK),
    # CLI flags: --token xxx / --password=xxx
    (re.compile(r"(?i)(--" + _SECRET_KEY + r"(?:=|\s+))([^\s\"']+)"), r"\1" + MASK),
    # URL credentials scheme://user:pass@host
    (re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://[^/\s:@]+:)([^@\s/]+)(@)"), r"\1" + MASK + r"\3"),
    # Well-known token shapes
    (re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_\-]{16,}"), "sk-" + MASK),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "gh_" + MASK),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "github_pat_" + MASK),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}"), "xox-" + MASK),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AKIA" + MASK),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"), "AIza" + MASK),
    # Discord bot token: base64(id).ts.hmac
    (re.compile(r"\b[MNO][A-Za-z0-9_\-]{23,27}\.[A-Za-z0-9_\-]{6}\.[A-Za-z0-9_\-]{27,40}\b"), "discord-token-" + MASK),
    # JWT
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"), "jwt-" + MASK),
]
_SECRET_KEY_RE = re.compile(r"(?i)^" + _SECRET_KEY + r"$")


def mask_secrets(value: Any) -> Any:
    """Mask secrets in strings / nested dicts & lists (dict keys that look secret are blanked)."""
    if isinstance(value, str):
        out = value
        for pat, repl in _SECRET_PATTERNS:
            out = pat.sub(repl, out)
        return out
    if isinstance(value, dict):
        res: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if _SECRET_KEY_RE.match(ks) and v not in (None, "", [], {}) and not isinstance(v, (bool, int, float)):
                res[ks] = MASK
            else:
                res[ks] = mask_secrets(v)
        return res
    if isinstance(value, (list, tuple)):
        return [mask_secrets(v) for v in value]
    return value


def _clip(text: Any, n: int = MAX_FIELD) -> str:
    t = "" if text is None else str(text)
    return t if len(t) <= n else t[: n - 1] + "…"


# ------------------------------------------------------------------ write

@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _rotate_if_needed(path: Path) -> None:
    try:
        if MAX_BYTES > 0 and path.stat().st_size >= MAX_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        pass


def build_event(
    event_type: str,
    *,
    domain: str | None = None,
    channel_id: str | None = None,
    actor: str | None = None,
    action: str | None = None,
    target: str | None = None,
    decision: str | None = None,
    reason: str | None = None,
    meta: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    ev = {
        "ts": round(time.time() if now is None else float(now), 3),
        "event_type": _clip(event_type, 40),
        "domain": domain or None,
        "channel_id": str(channel_id) if channel_id else None,
        "actor": _clip(actor, 80) if actor else None,
        "action": _clip(action, 80) if action else None,
        "target": _clip(target) if target else None,
        "decision": _clip(decision, 40) if decision else None,
        "reason": _clip(reason) if reason else None,
        "meta": meta if isinstance(meta, dict) else {},
    }
    return mask_secrets(ev)


def log_event(event_type: str, *, path: Path | None = None, **kw: Any) -> dict[str, Any]:
    """Append one masked event under an exclusive lock. Returns the stored event."""
    ev = build_event(event_type, **kw)
    p = Path(path or AUDIT_FILE)
    line = json.dumps(ev, ensure_ascii=False, default=str) + "\n"
    with _locked(p):
        _rotate_if_needed(p)
        fd = os.open(str(p), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    return ev


def safe_log_event(event_type: str, **kw: Any) -> dict[str, Any] | None:
    """`log_event` that never raises (for hooks / hot paths)."""
    try:
        return log_event(event_type, **kw)
    except Exception:  # noqa: BLE001 - audit must never break the caller
        return None


# ------------------------------------------------------------------ read / query

def _iter_events(path: Path) -> Iterator[dict[str, Any]]:
    for p in (path.with_name(path.name + ".1"), path):
        try:
            with open(p, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(ev, dict):
                        yield ev
        except OSError:
            continue


def query_audit(
    *,
    since_hours: float | None = None,
    since_ts: float | None = None,
    until_ts: float | None = None,
    event_type: str | None = None,
    domain: str | None = None,
    decision: str | None = None,
    channel_id: str | None = None,
    limit: int | None = None,
    path: Path | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Filter events (oldest first). `limit` keeps the most recent N."""
    now = time.time() if now is None else now
    lo = since_ts if since_ts is not None else (now - since_hours * 3600 if since_hours is not None else None)
    out: list[dict[str, Any]] = []
    for ev in _iter_events(Path(path or AUDIT_FILE)):
        try:
            ts = float(ev.get("ts") or 0)
        except (TypeError, ValueError):
            continue
        if lo is not None and ts < lo:
            continue
        if until_ts is not None and ts > until_ts:
            continue
        if event_type and ev.get("event_type") != event_type:
            continue
        if domain and ev.get("domain") != domain:
            continue
        if decision and ev.get("decision") != decision:
            continue
        if channel_id and str(ev.get("channel_id") or "") != str(channel_id):
            continue
        out.append(ev)
    out.sort(key=lambda e: float(e.get("ts") or 0))
    if limit is not None and limit >= 0:
        out = out[-limit:] if limit else []
    return out


def summarize_audit(since_hours: float = 24, *, path: Path | None = None, now: float | None = None) -> dict[str, Any]:
    """Aggregate the last `since_hours`: access allow/deny/warn, approvals, verification, loop."""
    events = query_audit(since_hours=since_hours, path=path, now=now)
    access = Counter(e.get("decision") for e in events if e.get("event_type") == "access")
    approvals = Counter(e.get("decision") for e in events if e.get("event_type") == "approval")
    verif = Counter(e.get("decision") for e in events if e.get("event_type") == "verification")
    deny_by_domain = Counter(
        e.get("domain") or "?" for e in events if e.get("event_type") == "access" and e.get("decision") == "deny"
    )
    loops = [e for e in events if e.get("event_type") == "loop"]
    transitions = Counter(
        f"{(e.get('meta') or {}).get('from') or '?'}→{(e.get('meta') or {}).get('to') or e.get('action') or '?'}"
        for e in loops
    )
    v_total = verif.get("pass", 0) + verif.get("fail", 0)
    return {
        "since_hours": since_hours,
        "total": len(events),
        "allow": access.get("allow", 0),
        "deny": access.get("deny", 0),
        "warn": access.get("warn", 0),
        "approval": dict(approvals),
        "verification_pass": verif.get("pass", 0),
        "verification_fail": verif.get("fail", 0),
        "verification_pass_rate": (verif.get("pass", 0) / v_total) if v_total else None,
        "loop_transitions": len(loops),
        "top_transitions": transitions.most_common(3),
        "deny_by_domain": deny_by_domain.most_common(3),
        "last_ts": float(events[-1].get("ts") or 0) if events else None,
    }


# ------------------------------------------------------------------ formatting

def display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def fit_width(text: str, width: int = PHONE_WIDTH) -> str:
    """Trim `text` to `width` display columns (CJK = 2)."""
    if display_width(text) <= width:
        return text
    out, w = "", 0
    for ch in text:
        cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if w + cw > width - 1:
            break
        out += ch
        w += cw
    return out + "…"


def format_audit_summary(summary: dict[str, Any] | None = None, *, since_hours: float = 24,
                         path: Path | None = None, now: float | None = None) -> str:
    """Smartphone-friendly (≤48 cols, Markdown 101: no tables / rules / H4+) audit digest."""
    s = summary if summary is not None else summarize_audit(since_hours, path=path, now=now)
    h = s.get("since_hours", since_hours)
    h_s = f"{int(h)}" if float(h).is_integer() else f"{h}"
    lines = [f"**AUDIT** 直近{h_s}h · {s.get('total', 0)} 件"]
    if not s.get("total"):
        lines.append("-# 記録されたイベントはありません")
        return "\n".join(lines)
    lines.append(f"- 許可 {s.get('allow', 0)} · ブロック {s.get('deny', 0)} · 警告 {s.get('warn', 0)}")
    ap = s.get("approval") or {}
    if ap:
        lines.append(
            f"- 承認 発行{ap.get('grant', 0) + ap.get('approve', 0)} · 使用{ap.get('consume', 0)}"
            f" · 却下{ap.get('deny', 0)} · 取消{ap.get('revoke', 0)}"
        )
    vp, vf = s.get("verification_pass", 0), s.get("verification_fail", 0)
    if vp or vf:
        rate = s.get("verification_pass_rate")
        pct = f"{rate * 100:.0f}%" if rate is not None else "-"
        lines.append(f"- 検証 PASS {vp} / FAIL {vf}（{pct}）")
    if s.get("loop_transitions"):
        lines.append(f"- ループ遷移 {s['loop_transitions']} 回")
        for name, n in s.get("top_transitions") or []:
            lines.append(f"  `{fit_width(str(name), 30)}` ×{n}")
    if s.get("deny_by_domain"):
        lines.append("**ブロック上位**")
        for dom, n in s["deny_by_domain"]:
            lines.append(f"- `{fit_width(str(dom), 30)}` {n} 件")
    if s.get("last_ts"):
        last = datetime.fromtimestamp(float(s["last_ts"]), _TZ).strftime("%m/%d %H:%M")
        lines.append(f"-# 最終イベント {last}")
    return "\n".join(fit_width(ln) for ln in lines)


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="devbridge-audit", description="Structured audit log")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("summary")
    s.add_argument("--hours", type=float, default=24)
    q = sub.add_parser("query")
    q.add_argument("--hours", type=float, default=24)
    q.add_argument("--type", default=None)
    q.add_argument("--domain", default=None)
    q.add_argument("--decision", default=None)
    q.add_argument("--limit", type=int, default=50)
    args = ap.parse_args(argv)
    if args.cmd == "summary":
        print(format_audit_summary(since_hours=args.hours))
        return 0
    for ev in query_audit(since_hours=args.hours, event_type=args.type, domain=args.domain,
                          decision=args.decision, limit=args.limit):
        print(json.dumps(ev, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
