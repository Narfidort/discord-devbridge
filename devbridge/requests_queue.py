"""`ops-req`: structured cross-domain events & approval requests between domains.

    ops-req submit --to <domain> --title "<summary>" [--body "<facts>"]
                   [--kind incident|change|approval|ops] [--code <event_code>]
                   [--severity low|normal|high|critical] [--data '{"k":"v"}']
                   [--domain-tag <tag>] [--no-notify]
                   [--path <path> ...] [--action write|protected_write|exec|deploy ...]
    ops-req list [--all] [--to <domain>]
    ops-req show <REQ-ID>
    ops-req resolve <REQ-ID> --note "<result>" [--no-notify]
    ops-req reject  <REQ-ID> --note "<reason>" [--no-notify]

Requests are stored atomically in `.state/requests.json` (REQ-001, ...).
Plain AI-to-AI / system events are NEVER posted to human chat channels (`#global`
etc.); they route only to a dedicated ops/deploy log channel (if configured) and
are injected compactly into the target domain's next turn.
Only human approval requests (`--path` / `--action`, requiring `!approve` / `!deny`)
are announced in the target domain's channel.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from .common import JST, STATE_DIR, read_json
from .ownership import control_domain, load_ownership, norm_path, representative_channel, resolve_domain

REQUESTS_FILE = Path(os.environ.get("DEVBRIDGE_REQUESTS_FILE") or (STATE_DIR / "requests.json"))
LAYOUT_FILE = STATE_DIR / "layout.json"
STATUS_LABEL = {"pending": "未処理", "resolved": "対応済", "rejected": "却下"}
VALID_KINDS = ("incident", "change", "approval", "ops")
VALID_SEVERITIES = ("low", "normal", "high", "critical")

Notifier = Callable[[str, str], None]  # (channel_id, text)


@contextlib.contextmanager
def _locked(path: Path | None = None) -> Iterator[dict[str, Any]]:
    p = Path(path or REQUESTS_FILE)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.with_name(p.name + ".lock"), "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            data = read_json(p, {})
            if not isinstance(data, dict) or not isinstance(data.get("requests"), list):
                data = {"seq": 0, "requests": []}
            data.setdefault("seq", 0)
            yield data
            tmp = p.with_name(f".{p.name}.tmp.{os.getpid()}")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, p)
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _fmt_ts(ts: float | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(float(ts), JST).strftime("%m/%d %H:%M")


# ------------------------------------------------------------------ notification

def _layout_channel(key: str) -> str | None:
    return ((read_json(LAYOUT_FILE, {}) or {}).get("channels") or {}).get(key)


def _ops_log_channel() -> str | None:
    """Dedicated ops/deploy log channel (never a human chat channel like #global)."""
    return _layout_channel("ops") or _layout_channel("deploy")


def domain_channel(domain: str, own: dict[str, Any] | None = None) -> str | None:
    own = own or load_ownership()
    if domain == control_domain(own):
        return _layout_channel("global") or representative_channel(domain, own)
    return representative_channel(domain, own)


def _audit(action: str, req: dict[str, Any], decision: str, reason: str = "") -> None:
    try:
        from .audit import safe_log_event

        safe_log_event(
            "request", domain=req.get("from_domain") or None, channel_id=req.get("from_channel_id") or None,
            actor=req.get("closed_by_channel_name") or req.get("from_channel_name") or None,
            action=action, target=req.get("id"), decision=decision, reason=reason or req.get("title"),
            meta={"to": req.get("to"), "scope_paths": req.get("scope_paths") or [],
                  "scope_actions": req.get("scope_actions") or []},
        )
    except Exception:  # audit must never break the queue
        pass


def discord_notifier() -> Notifier | None:
    """Real Discord poster (lazy import; returns None when no token is configured)."""
    from .common import load_env

    token = (load_env().get("DISCORD_BOT_TOKEN") or "").strip()
    if not token:
        return None

    def _send(channel_id: str, text: str) -> None:
        from .discord_api import DiscordClient

        client = DiscordClient(token)
        try:
            client.send_message(channel_id, text)
        finally:
            client.close()

    return _send


def _broadcast(targets: list[str | None], text: str, notifier: Notifier | None) -> list[str]:
    if notifier is None:
        return []
    sent: list[str] = []
    for cid in dict.fromkeys(t for t in targets if t):
        try:
            notifier(str(cid), text)
            sent.append(str(cid))
        except Exception as exc:  # notification must never break the queue
            print(f"ops-req: notify failed ({cid}): {exc}", file=sys.stderr)
    return sent


def _clip(text: str, n: int) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[: n - 1] + "…"


def _fmt_meta_tag(req: dict[str, Any]) -> str:
    sev = req.get("severity") or "normal"
    kind = req.get("kind") or ("approval" if req.get("scope_paths") else "change")
    code = req.get("code") or ""
    inner = f"{sev}/{kind}" + (f":{code}" if code else "")
    return f"[{inner}]"


def _fmt_payload(payload: Any, limit: int = 200) -> str:
    if not payload:
        return ""
    try:
        return _clip(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), limit)
    except (TypeError, ValueError):
        return _clip(str(payload), limit)


def submission_card(req: dict[str, Any]) -> str:
    src = req.get("from_channel_id")
    src_dom = req.get("from_domain") or "?"
    tag = f" · `{req['domain_tag']}`" if req.get("domain_tag") else ""
    meta = _fmt_meta_tag(req)
    if req.get("scope_paths"):
        src_s = f"<#{src}>" if src else (req.get("from_channel_name") or "owner-shell")
        acts = ",".join(req.get("scope_actions") or ["write"])
        paths = " ".join(f"`{p}`" for p in (req.get("scope_paths") or [])[:3])
        body_part = f"{_clip(req.get('body') or '', 220)}\n" if req.get("body") else ""
        return (
            f"**承認依頼 {req['id']}** `{src_dom}` → `{req['to']}`{tag}\n"
            f"**{_clip(req['title'], 60)}**\n"
            f"{body_part}"
            f"承認依頼: {acts} → {paths}\n"
            f"-# 承認 `!approve {req['id']}` · 却下 `!deny {req['id']} <理由>` · from {src_s}"
        )
    detail_parts = [p for p in (_clip(req.get("body") or "", 200), _fmt_payload(req.get("payload"), 180)) if p]
    detail = ("\n" + " | ".join(detail_parts)) if detail_parts else ""
    return (
        f"`{req['id']}` {meta} `{src_dom}` → `{req['to']}`{tag}\n"
        f"{_clip(req['title'], 80)}{detail}"
    )


def closing_card(req: dict[str, Any]) -> str:
    by = req.get("closed_by_domain") or req.get("closed_by_channel_name") or "owner"
    note = _clip(req.get("note") or "", 260)
    return (
        f"`{req['id']}` [{req['status']}] — {_clip(req['title'], 60)}\n"
        f"{note}\n"
        f"-# by `{by}` → `{req['to']}`"
    )


# ------------------------------------------------------------------ operations

def _origin_from_env() -> dict[str, str]:
    cid = os.environ.get("DEVBRIDGE_CHANNEL_ID", "")
    parent = os.environ.get("DEVBRIDGE_PARENT_CHANNEL_ID", "")
    dom = os.environ.get("DEVBRIDGE_DOMAIN", "")
    if not dom and cid:
        dom = resolve_domain(cid, parent, load_ownership()) or ""
    return {
        "channel_id": cid,
        "channel_name": os.environ.get("DEVBRIDGE_CHANNEL_NAME", "") or ("owner-shell" if not cid else ""),
        "domain": dom,
    }


def submit_request(
    to: str,
    title: str,
    body: str = "",
    *,
    domain_tag: str = "",
    kind: str = "",
    code: str = "",
    severity: str = "normal",
    payload: dict[str, Any] | None = None,
    origin: dict[str, str] | None = None,
    notifier: Notifier | None = None,
    path: Path | None = None,
    now: float | None = None,
    scope_paths: list[str] | None = None,
    scope_actions: list[str] | None = None,
) -> dict[str, Any]:
    own = load_ownership()
    domains = own.get("domains") or {}
    if to not in domains:
        raise ValueError(f"unknown domain `{to}` (known: {', '.join(domains)})")
    if not str(title or "").strip():
        raise ValueError("title is empty")
    origin = origin or _origin_from_env()
    sp = [norm_path(p) for p in (scope_paths or []) if str(p).strip()]
    sa = [str(a).strip().lower() for a in (scope_actions or []) if str(a).strip()]
    if sa and not sp:
        raise ValueError("--action requires at least one --path")
    if sa:
        from .approval import VALID_ACTIONS

        bad = [a for a in sa if a not in VALID_ACTIONS]
        if bad:
            raise ValueError(f"unknown action(s): {', '.join(bad)} (valid: {', '.join(VALID_ACTIONS)})")
    eff_kind = str(kind or "").strip().lower() or ("approval" if sp else "change")
    if eff_kind not in VALID_KINDS:
        raise ValueError(f"unknown kind `{eff_kind}` (valid: {', '.join(VALID_KINDS)})")
    eff_sev = str(severity or "normal").strip().lower()
    if eff_sev not in VALID_SEVERITIES:
        raise ValueError(f"unknown severity `{eff_sev}` (valid: {', '.join(VALID_SEVERITIES)})")
    eff_code = str(code or "").strip()[:64]
    if payload is not None and not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    now = time.time() if now is None else now
    with _locked(path) as data:
        data["seq"] = int(data["seq"]) + 1
        req: dict[str, Any] = {
            "id": f"REQ-{data['seq']:03d}",
            "to": to,
            "kind": eff_kind,
            "severity": eff_sev,
            "title": title.strip()[:200],
            "body": str(body or "").strip()[:4000],
            "domain_tag": domain_tag.strip(),
            "status": "pending",
            "from_channel_id": origin.get("channel_id", ""),
            "from_channel_name": origin.get("channel_name", ""),
            "from_domain": origin.get("domain", ""),
            "created_at": now,
            "updated_at": now,
            "note": "",
        }
        if eff_code:
            req["code"] = eff_code
        if payload:
            req["payload"] = payload
        if sp:
            req["scope_paths"] = list(dict.fromkeys(sp))
            req["scope_actions"] = list(dict.fromkeys(sa or ["write"]))
        data["requests"].append(req)
    _audit("submit", req, "pending")
    # Route: only human-approval requests notify a chat channel; plain AI/system
    # events go strictly to the dedicated ops/deploy log channel (if any).
    targets = [domain_channel(to, own), _ops_log_channel()] if sp else [_ops_log_channel()]
    _broadcast(targets, submission_card(req), notifier)
    return req


def close_request(
    req_id: str,
    status: str,
    note: str,
    *,
    closer: dict[str, str] | None = None,
    notifier: Notifier | None = None,
    path: Path | None = None,
    now: float | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if status not in ("resolved", "rejected"):
        raise ValueError(status)
    closer = closer or _origin_from_env()
    now = time.time() if now is None else now
    rid = req_id.strip().upper()
    with _locked(path) as data:
        hit = next((r for r in data["requests"] if r.get("id") == rid), None)
        if hit is None:
            raise KeyError(rid)
        if hit.get("status") != "pending":
            raise RuntimeError(f"{rid} は既に {STATUS_LABEL.get(hit['status'], hit['status'])} です")
        hit.update(
            {
                "status": status,
                "note": note.strip()[:2000],
                "updated_at": now,
                "closed_at": now,
                "closed_by_channel_id": closer.get("channel_id", ""),
                "closed_by_channel_name": closer.get("channel_name", ""),
                "closed_by_domain": closer.get("domain", ""),
            }
        )
        for k, v in (extra or {}).items():
            if k not in ("id", "status", "to", "from_domain", "from_channel_id"):
                hit[k] = v
        req = dict(hit)
    _audit(status, req, status, note)
    targets = [req.get("from_channel_id"), _ops_log_channel()] if req.get("scope_paths") else [_ops_log_channel()]
    _broadcast(targets, closing_card(req), notifier)
    return req


def list_requests(
    *,
    include_closed: bool = False,
    to: str | None = None,
    path: Path | None = None,
) -> list[dict[str, Any]]:
    data = read_json(Path(path or REQUESTS_FILE), {})
    reqs = data.get("requests") if isinstance(data, dict) else None
    out = [r for r in (reqs or []) if isinstance(r, dict)]
    if not include_closed:
        out = [r for r in out if r.get("status") == "pending"]
    if to:
        out = [r for r in out if r.get("to") == to]
    return out


def get_request(req_id: str, *, path: Path | None = None) -> dict[str, Any] | None:
    rid = req_id.strip().upper()
    return next((r for r in list_requests(include_closed=True, path=path) if r.get("id") == rid), None)


# ------------------------------------------------------------------ formatting

def format_pending_for_prompt(domain: str | None, *, path: Path | None = None, limit: int = 5) -> str:
    """Lightweight structured context injected at the start of the owning domain's next agy turn."""
    if not domain:
        return ""
    pending = list_requests(to=domain, path=path)
    if not pending:
        return ""
    lines = [f"[ops-req: ドメイン `{domain}` 宛の未処理通達 {len(pending)} 件]"]
    for r in pending[:limit]:
        src = r.get("from_domain") or r.get("from_channel_name") or "?"
        meta = _fmt_meta_tag(r)
        extra = " | ".join(
            p for p in (_clip(r.get("body") or "", 120), _fmt_payload(r.get("payload"), 120)) if p
        )
        suffix = f": {extra}" if extra else ""
        lines.append(f"- {r['id']} {meta} {src}->{r['to']} 「{_clip(r['title'], 60)}」{suffix}")
    if len(pending) > limit:
        lines.append(f"- …ほか {len(pending) - limit} 件（`ops-req list --to {domain}`）")
    lines.append(
        "対応時は `ops-req resolve <ID> --note \"...\"`、対象外は `ops-req reject <ID> --note \"...\"`。"
        "無関係なら触れなくてよい。"
    )
    return "\n".join(lines)


def format_requests_summary(*, include_closed: bool = False, limit: int = 8, path: Path | None = None) -> str:
    """`!req` and #status display."""
    reqs = list_requests(include_closed=include_closed, path=path)
    pending = [r for r in reqs if r.get("status") == "pending"]
    if not reqs:
        return "**ops-req** 未処理の通達はありません。"
    title = "通達" if include_closed else "未処理通達"
    lines = [f"**ops-req {title}** ({len(pending)} 件未処理)"]
    for r in list(reversed(reqs))[:limit]:
        st = "" if r.get("status") == "pending" else f" [{STATUS_LABEL.get(r['status'], r['status'])}]"
        src = r.get("from_domain") or r.get("from_channel_name") or "?"
        lines.append(f"- `{r['id']}` {src}→**{r['to']}**{st}")
        lines.append(f"  {_clip(r['title'], 40)} · {_fmt_ts(r.get('created_at'))}")
    if len(reqs) > limit:
        lines.append(f"-# …ほか {len(reqs) - limit} 件")
    return "\n".join(lines)


def format_request_detail(r: dict[str, Any]) -> str:
    lines = [
        f"**{r['id']}** [{STATUS_LABEL.get(r.get('status', ''), r.get('status'))}] → `{r['to']}`"
        + f" · {_fmt_meta_tag(r)}"
        + (f" · `{r['domain_tag']}`" if r.get("domain_tag") else ""),
        f"**{r['title']}**",
    ]
    if r.get("body"):
        lines.append(r["body"])
    if r.get("payload"):
        lines.append(f"payload: `{_fmt_payload(r['payload'], 400)}`")
    lines.append(
        f"-# from {r.get('from_channel_name') or '?'}（`{r.get('from_domain') or '?'}`）· {_fmt_ts(r.get('created_at'))}"
    )
    if r.get("scope_paths"):
        lines.append(f"承認スコープ: {','.join(r.get('scope_actions') or ['write'])}")
        lines.extend(f"- `{p}`" for p in r["scope_paths"][:5])
    if r.get("status") != "pending":
        lines.append(f"結果: {r.get('note') or '-'}（{_fmt_ts(r.get('closed_at'))}）")
    if r.get("grant_id"):
        lines.append(f"承認トークン: `{r['grant_id']}`")
    return "\n".join(lines)


# ------------------------------------------------------------------ CLI

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ops-req", description="Cross-domain change requests (通達)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("submit")
    s.add_argument("--to", required=True, help="target domain (see `!owner` / ownership.json)")
    s.add_argument("--title", required=True)
    s.add_argument("--body", default="", help="terse factual details (optional when --code/--data is set)")
    s.add_argument("--kind", default="", help=f"event kind: {' / '.join(VALID_KINDS)}")
    s.add_argument("--code", default="", help="machine-readable event/error code (e.g. bg_cgroup_kill)")
    s.add_argument("--severity", default="normal", help=f"severity: {' / '.join(VALID_SEVERITIES)}")
    s.add_argument("--data", default="", help="JSON object payload (e.g. '{\"rc\":42}')")
    s.add_argument("--domain-tag", default="")
    s.add_argument("--no-notify", action="store_true")
    s.add_argument("--path", action="append", default=None, help="approval scope path (repeatable)")
    s.add_argument("--action", action="append", default=None,
                   help="approval scope action: write / protected_write / exec / deploy (repeatable)")
    ls = sub.add_parser("list")
    ls.add_argument("--all", action="store_true", help="include resolved/rejected")
    ls.add_argument("--to", default=None)
    sh = sub.add_parser("show")
    sh.add_argument("req_id")
    for name in ("resolve", "reject"):
        c = sub.add_parser(name)
        c.add_argument("req_id")
        c.add_argument("--note", required=True)
        c.add_argument("--no-notify", action="store_true")
    args = ap.parse_args(argv)

    if args.cmd == "submit":
        payload_obj: dict[str, Any] | None = None
        if args.data:
            try:
                parsed = json.loads(args.data)
            except json.JSONDecodeError as exc:
                print(f"ERROR: invalid --data JSON: {exc}", file=sys.stderr)
                return 2
            if not isinstance(parsed, dict):
                print("ERROR: --data must be a JSON object", file=sys.stderr)
                return 2
            payload_obj = parsed
        notifier = None if args.no_notify else discord_notifier()
        try:
            req = submit_request(
                args.to, args.title, args.body,
                domain_tag=args.domain_tag, kind=args.kind, code=args.code,
                severity=args.severity, payload=payload_obj,
                notifier=notifier, scope_paths=args.path, scope_actions=args.action,
            )
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        print(json.dumps({"ok": True, "id": req["id"], "to": req["to"], "notified": notifier is not None}, ensure_ascii=False))
        return 0
    if args.cmd == "list":
        reqs = list_requests(include_closed=args.all, to=args.to)
        if not reqs:
            print("(no requests)")
        for r in reqs:
            print(f"{r['id']}\t{r.get('status')}\t{r.get('from_domain') or '?'}->{r['to']}\t{r['title']}")
        return 0
    if args.cmd == "show":
        r = get_request(args.req_id)
        if not r:
            print(f"not found: {args.req_id}", file=sys.stderr)
            return 1
        print(format_request_detail(r))
        return 0
    if args.cmd in ("resolve", "reject"):
        notifier = None if args.no_notify else discord_notifier()
        try:
            req = close_request(args.req_id, "resolved" if args.cmd == "resolve" else "rejected", args.note, notifier=notifier)
        except KeyError:
            print(f"not found: {args.req_id}", file=sys.stderr)
            return 1
        except RuntimeError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(json.dumps({"ok": True, "id": req["id"], "status": req["status"]}, ensure_ascii=False))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
