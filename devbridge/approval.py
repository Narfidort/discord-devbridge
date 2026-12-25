"""Human-in-the-Loop approval gate (`.state/approvals.json`).

STDLIB ONLY at import time: `agy_hook.py` (system python3) imports this module.
`requests_queue` is imported lazily inside `approve_request` / `deny_request`.

The ownership borrow checker denies cross-domain writes, owner-only (production)
paths and privileged shell commands. The human owner can temporarily lift such a
denial by issuing an **ApprovalGrant**:

    domain         domain allowed to act (exact match)
    scope_paths    realpath-normalized dirs/files the grant covers
    scope_actions  "write" | "protected_write" | "exec" | "deploy"
                   ("protected_write" also covers "write")
    expires_at     created_at + ttl (default 1800 s)
    max_uses       optional; status becomes "consumed" when reached

Typical flow:

    agent:  ops-req submit --to global --title "承認依頼: ..." --body "..." \
                --path /srv/app/config.yml --action protected_write
    owner:  !approve REQ-007      (-> approve_request("REQ-007"))
    hook:   use_approval(domain, path, action) -> allowed once / until expiry

Grants are only ever *created* by the owner side (Discord `!approve` or this CLI
from an owner shell). The CLI refuses to mint grants from inside an agent run
(`DEVBRIDGE_CHANNEL_ID` set) and the agy hook blocks agents from touching this
module or its state file.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import sys
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Iterator

from .audit import fit_width, safe_log_event
from .ownership import load_ownership, norm_path, path_within

ROOT = Path(__file__).resolve().parent.parent
_STATE_DIR = Path(os.environ.get("DEVBRIDGE_STATE_DIR") or (ROOT / ".state"))
APPROVALS_FILE = Path(os.environ.get("DEVBRIDGE_APPROVALS_FILE") or (_STATE_DIR / "approvals.json"))

DEFAULT_TTL = 1800
MAX_TTL = 24 * 3600
MIN_TTL = 30
VALID_ACTIONS = ("write", "protected_write", "exec", "deploy")
# An action in the grant also satisfies the actions listed here.
ACTION_IMPLIES = {"protected_write": ("write",)}
STATUSES = ("active", "revoked", "expired", "consumed")


class ApprovalError(ValueError):
    """Invalid grant request (bad scope, unknown action, ...)."""


@dataclass
class ApprovalGrant:
    grant_id: str
    domain: str
    scope_paths: list[str]
    scope_actions: list[str]
    granted_by: str
    created_at: float
    expires_at: float
    req_id: str | None = None
    max_uses: int | None = None
    used_count: int = 0
    status: str = "active"
    reason: str = ""
    scope_commands: list[str] = field(default_factory=list)
    last_used_at: float | None = None
    closed_at: float | None = None
    closed_reason: str = ""

    # -------------------------------------------------------------- (de)serialize
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ApprovalGrant":
        known = {f.name for f in fields(cls)}
        kw = {k: v for k, v in d.items() if k in known}
        kw["scope_paths"] = [str(p) for p in kw.get("scope_paths") or []]
        kw["scope_actions"] = [str(a) for a in kw.get("scope_actions") or []]
        kw["scope_commands"] = [str(c) for c in kw.get("scope_commands") or []]
        return cls(**kw)

    # -------------------------------------------------------------- semantics
    def effective_status(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        if self.status != "active":
            return self.status
        if now >= float(self.expires_at):
            return "expired"
        if self.max_uses is not None and self.used_count >= int(self.max_uses):
            return "consumed"
        return "active"

    def is_active(self, now: float | None = None) -> bool:
        return self.effective_status(now) == "active"

    def covers_action(self, action: str) -> bool:
        for a in self.scope_actions:
            if a == action or action in ACTION_IMPLIES.get(a, ()):
                return True
        return False

    def covers_path(self, path: str | None, cwd: str | None = None) -> bool:
        if path is None:
            return False
        target = norm_path(path, cwd)
        return any(path_within(target, sp) for sp in self.scope_paths)

    def covers_command(self, command: str | None) -> bool:
        if not self.scope_commands:
            return True
        cmd = " ".join(str(command or "").split())
        return any(cmd == c or cmd.startswith(c + " ") for c in self.scope_commands)

    def matches(self, domain: str | None, path: str | None, action: str, *,
                command: str | None = None, cwd: str | None = None, now: float | None = None) -> bool:
        return (
            bool(domain)
            and domain == self.domain
            and self.is_active(now)
            and self.covers_action(action)
            and self.covers_path(path, cwd)
            and self.covers_command(command)
        )


# ------------------------------------------------------------------ storage

@contextlib.contextmanager
def _locked(path: Path | None = None) -> Iterator[dict[str, Any]]:
    """Exclusive flock + atomic rewrite of approvals.json."""
    p = Path(path or APPROVALS_FILE)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.with_name(p.name + ".lock"), "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            data = _read(p)
            before = json.dumps(data, sort_keys=True)
            yield data
            if json.dumps(data, sort_keys=True) != before or not p.exists():
                tmp = p.with_name(f".{p.name}.tmp.{os.getpid()}.{id(data)}")
                fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        f.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp, p)
                except BaseException:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp)
                    raise
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _read(p: Path) -> dict[str, Any]:
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict) or not isinstance(data.get("grants"), list):
        seq = int(data.get("seq") or 0) if isinstance(data, dict) else 0
        data = {"seq": seq, "grants": []}
    data.setdefault("seq", 0)
    data["grants"] = [g for g in data["grants"] if isinstance(g, dict) and g.get("grant_id")]
    return data


def _load_grants(path: Path | None = None) -> list[ApprovalGrant]:
    out: list[ApprovalGrant] = []
    for g in _read(Path(path or APPROVALS_FILE))["grants"]:
        try:
            out.append(ApprovalGrant.from_dict(g))
        except (TypeError, ValueError):
            continue
    return out


def _expire_stale(data: dict[str, Any], now: float) -> list[ApprovalGrant]:
    """Persist expired/consumed status for grants whose effective status changed."""
    changed: list[ApprovalGrant] = []
    for g in data["grants"]:
        try:
            gr = ApprovalGrant.from_dict(g)
        except (TypeError, ValueError):
            continue
        eff = gr.effective_status(now)
        if gr.status == "active" and eff != "active":
            g["status"] = eff
            g["closed_at"] = now
            changed.append(ApprovalGrant.from_dict(g))
    return changed


# ------------------------------------------------------------------ validation

def normalize_scope_paths(paths: list[str] | tuple[str, ...] | str, cwd: str | None = None) -> list[str]:
    """realpath-normalize scope paths; reject empty, root, NUL bytes and relative-only junk."""
    if isinstance(paths, str):
        paths = [paths]
    out: list[str] = []
    for raw in paths or []:
        s = str(raw).strip()
        if not s:
            continue
        if "\x00" in s:
            raise ApprovalError("scope path contains NUL byte")
        if not os.path.isabs(os.path.expanduser(s)) and cwd is None:
            raise ApprovalError(f"scope path must be absolute: {s!r}")
        n = norm_path(s, cwd)
        if n == "/":
            raise ApprovalError("scope path `/` is too broad")
        out.append(n)
    out = list(dict.fromkeys(out))
    if not out:
        raise ApprovalError("at least one scope path is required")
    return out


def normalize_actions(actions: list[str] | tuple[str, ...] | str) -> list[str]:
    if isinstance(actions, str):
        actions = [a for a in actions.replace(",", " ").split() if a]
    out = [str(a).strip().lower() for a in actions or [] if str(a).strip()]
    bad = [a for a in out if a not in VALID_ACTIONS]
    if bad:
        raise ApprovalError(f"unknown action(s): {', '.join(bad)} (valid: {', '.join(VALID_ACTIONS)})")
    out = list(dict.fromkeys(out))
    if not out:
        raise ApprovalError("at least one scope action is required")
    return out


# ------------------------------------------------------------------ operations

def grant_approval(
    domain: str,
    scope_paths: list[str] | str,
    scope_actions: list[str] | str = ("write",),
    *,
    granted_by: str = "owner",
    ttl_sec: int = DEFAULT_TTL,
    max_uses: int | None = None,
    req_id: str | None = None,
    reason: str = "",
    scope_commands: list[str] | None = None,
    validate_domain: bool = True,
    path: Path | None = None,
    now: float | None = None,
) -> ApprovalGrant:
    """Issue a new grant (owner side only)."""
    domain = str(domain or "").strip()
    if not domain:
        raise ApprovalError("domain is required")
    if validate_domain and domain not in (load_ownership().get("domains") or {}):
        raise ApprovalError(f"unknown domain `{domain}`")
    sp = normalize_scope_paths(scope_paths)
    sa = normalize_actions(scope_actions)
    if max_uses is not None:
        max_uses = int(max_uses)
        if max_uses < 1:
            raise ApprovalError("max_uses must be >= 1")
    ttl = max(MIN_TTL, min(int(ttl_sec or DEFAULT_TTL), MAX_TTL))
    now = time.time() if now is None else now
    cmds = [" ".join(str(c).split()) for c in scope_commands or [] if str(c).strip()]
    with _locked(path) as data:
        _expire_stale(data, now)
        data["seq"] = int(data.get("seq") or 0) + 1
        grant = ApprovalGrant(
            grant_id=f"AP-{data['seq']:03d}",
            domain=domain,
            scope_paths=sp,
            scope_actions=sa,
            granted_by=str(granted_by or "owner")[:80],
            created_at=now,
            expires_at=now + ttl,
            req_id=(req_id or "").strip().upper() or None,
            max_uses=max_uses,
            reason=str(reason or "")[:500],
            scope_commands=cmds,
        )
        data["grants"].append(grant.to_dict())
    safe_log_event(
        "approval", domain=domain, actor=grant.granted_by, action="grant", target=", ".join(sp),
        decision="grant", reason=grant.reason,
        meta={"grant_id": grant.grant_id, "req_id": grant.req_id, "actions": sa, "ttl": ttl, "max_uses": max_uses},
        now=now,
    )
    return grant


def revoke_approval(grant_id: str, *, reason: str = "", revoked_by: str = "owner",
                    path: Path | None = None, now: float | None = None) -> ApprovalGrant | None:
    gid = str(grant_id or "").strip().upper()
    now = time.time() if now is None else now
    with _locked(path) as data:
        hit = next((g for g in data["grants"] if g.get("grant_id") == gid), None)
        if hit is None:
            return None
        if hit.get("status") == "active":
            hit.update({"status": "revoked", "closed_at": now, "closed_reason": str(reason or "")[:300]})
        gr = ApprovalGrant.from_dict(hit)
    safe_log_event("approval", domain=gr.domain, actor=revoked_by, action="revoke", target=gid,
                   decision="revoke", reason=reason, meta={"grant_id": gid, "req_id": gr.req_id}, now=now)
    return gr


def list_approvals(active_only: bool = True, *, domain: str | None = None,
                   path: Path | None = None, now: float | None = None) -> list[ApprovalGrant]:
    now = time.time() if now is None else now
    out = []
    for g in _load_grants(path):
        if domain and g.domain != domain:
            continue
        if active_only and not g.is_active(now):
            continue
        if not active_only and g.status == "active" and not g.is_active(now):
            g.status = g.effective_status(now)
        out.append(g)
    return out


def check_approval(domain: str | None, target_path: str | None, action: str, *,
                   command: str | None = None, cwd: str | None = None,
                   path: Path | None = None, now: float | None = None) -> ApprovalGrant | None:
    """Read-only: most specific active grant matching (domain, path, action), or None."""
    if not domain or not action:
        return None
    now = time.time() if now is None else now
    hits = [g for g in _load_grants(path)
            if g.matches(domain, target_path, action, command=command, cwd=cwd, now=now)]
    if not hits:
        return None
    # Prefer the narrowest scope, then the one expiring soonest.
    return min(hits, key=lambda g: (-max(len(p) for p in g.scope_paths), g.expires_at))


def consume_approval(grant_id: str, *, path: Path | None = None, now: float | None = None,
                     audit_meta: dict[str, Any] | None = None) -> ApprovalGrant | None:
    """Increment `used_count` of an *active* grant. Returns the updated grant or None."""
    gid = str(grant_id or "").strip().upper()
    now = time.time() if now is None else now
    with _locked(path) as data:
        _expire_stale(data, now)
        hit = next((g for g in data["grants"] if g.get("grant_id") == gid), None)
        if hit is None or not ApprovalGrant.from_dict(hit).is_active(now):
            return None
        hit["used_count"] = int(hit.get("used_count") or 0) + 1
        hit["last_used_at"] = now
        gr = ApprovalGrant.from_dict(hit)
        if gr.max_uses is not None and gr.used_count >= gr.max_uses:
            hit["status"] = "consumed"
            hit["closed_at"] = now
            gr = ApprovalGrant.from_dict(hit)
    safe_log_event("approval", domain=gr.domain, actor="agent", action="consume", target=gid,
                   decision="consume", meta={"grant_id": gid, "used": gr.used_count,
                                             "max_uses": gr.max_uses, **(audit_meta or {})}, now=now)
    return gr


def use_approval(domain: str | None, target_path: str | None, action: str, *,
                 command: str | None = None, cwd: str | None = None,
                 path: Path | None = None, now: float | None = None) -> ApprovalGrant | None:
    """Atomically find + consume a matching grant (race-free with `max_uses`)."""
    if not domain or not action:
        return None
    now = time.time() if now is None else now
    for _ in range(3):  # retry if a concurrent consumer exhausted the chosen grant
        g = check_approval(domain, target_path, action, command=command, cwd=cwd, path=path, now=now)
        if g is None:
            return None
        used = consume_approval(g.grant_id, path=path, now=now,
                                audit_meta={"target": target_path, "action": action})
        if used is not None:
            return used
    return None


# ------------------------------------------------------------------ ops-req integration

def approve_request(
    req_id: str,
    ttl_sec: int = DEFAULT_TTL,
    *,
    scope_paths: list[str] | None = None,
    scope_actions: list[str] | None = None,
    max_uses: int | None = None,
    granted_by: str = "owner",
    note: str = "",
    requests_path: Path | None = None,
    path: Path | None = None,
    notifier: Any = None,
    now: float | None = None,
) -> tuple[dict[str, Any], ApprovalGrant]:
    """Approve a pending ops-req and mint the matching grant for the *requesting* domain.

    Scope defaults to the request's `scope_paths` / `scope_actions` (set via
    `ops-req submit --path ... --action ...`).
    """
    from . import requests_queue as RQ

    req = RQ.get_request(req_id, path=requests_path)
    if req is None:
        raise KeyError(str(req_id).strip().upper())
    if req.get("status") != "pending":
        raise RuntimeError(f"{req['id']} は既に {RQ.STATUS_LABEL.get(req['status'], req['status'])} です")
    domain = str(req.get("from_domain") or "").strip()
    if not domain:
        raise ApprovalError(f"{req['id']} の依頼元ドメインが不明なため承認トークンを発行できません")
    sp = scope_paths if scope_paths is not None else list(req.get("scope_paths") or [])
    sa = scope_actions if scope_actions is not None else list(req.get("scope_actions") or ["write"])
    grant = grant_approval(
        domain, sp, sa, granted_by=granted_by, ttl_sec=ttl_sec, max_uses=max_uses,
        req_id=req["id"], reason=f"{req['id']}: {req.get('title') or ''}"[:500], path=path, now=now,
    )
    closer = {"channel_id": "", "channel_name": granted_by, "domain": req.get("to") or ""}
    mins = max(1, int(grant.expires_at - grant.created_at) // 60)
    msg = f"承認: `{grant.grant_id}`（{', '.join(grant.scope_actions)} / {mins}分有効）" + (f" {note}" if note else "")
    try:
        closed = RQ.close_request(req["id"], "resolved", msg, closer=closer, notifier=notifier,
                                  path=requests_path, now=now,
                                  extra={"approval": "approved", "grant_id": grant.grant_id})
    except Exception:
        revoke_approval(grant.grant_id, reason="request close failed", path=path, now=now)
        raise
    safe_log_event("approval", domain=domain, actor=granted_by, action="approve_request", target=req["id"],
                   decision="approve", meta={"grant_id": grant.grant_id}, now=now)
    return closed, grant


def deny_request(
    req_id: str,
    reason: str,
    *,
    denied_by: str = "owner",
    requests_path: Path | None = None,
    path: Path | None = None,
    notifier: Any = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Reject a pending ops-req and revoke any active grant already linked to it."""
    from . import requests_queue as RQ

    rid = str(req_id).strip().upper()
    closer = {"channel_id": "", "channel_name": denied_by, "domain": ""}
    closed = RQ.close_request(rid, "rejected", reason or "却下", closer=closer, notifier=notifier,
                              path=requests_path, now=now, extra={"approval": "denied"})
    for g in list_approvals(active_only=True, path=path, now=now):
        if g.req_id == rid:
            revoke_approval(g.grant_id, reason=f"{rid} denied", revoked_by=denied_by, path=path, now=now)
    safe_log_event("approval", domain=closed.get("from_domain"), actor=denied_by, action="deny_request",
                   target=rid, decision="deny", reason=reason, now=now)
    return closed


# ------------------------------------------------------------------ formatting

def _short(p: str, width: int = 34) -> str:
    home = str(Path.home())
    if p.startswith(home):
        p = "~" + p[len(home):]
    return p if len(p) <= width else "…" + p[-(width - 1):]


def format_approvals_summary(grants: list[ApprovalGrant] | None = None, *, now: float | None = None,
                             path: Path | None = None) -> str:
    """`!approvals` (smartphone ≤48 cols, Markdown 101)."""
    now = time.time() if now is None else now
    grants = list_approvals(active_only=True, path=path, now=now) if grants is None else [
        g for g in grants if g.is_active(now)
    ]
    if not grants:
        return "**承認トークン** 有効なものはありません。"
    lines = [f"**承認トークン** ({len(grants)})"]
    for g in sorted(grants, key=lambda x: x.expires_at):
        left = max(0, int(g.expires_at - now))
        uses = f" · {g.used_count}/{g.max_uses}回" if g.max_uses is not None else f" · 使用{g.used_count}"
        req = f" · {g.req_id}" if g.req_id else ""
        lines.append(f"- `{g.grant_id}` **{g.domain}**{req}")
        lines.append(f"  {','.join(g.scope_actions)} · 残{left // 60}分{uses}")
        for sp in g.scope_paths[:3]:
            lines.append(f"  `{_short(sp)}`")
        if len(g.scope_paths) > 3:
            lines.append(f"  …ほか {len(g.scope_paths) - 3} パス")
    lines.append("-# 取消: `!revoke <AP-ID>`")
    return "\n".join(fit_width(ln) for ln in lines)


# ------------------------------------------------------------------ CLI (owner shell only)

def _refuse_in_agent() -> bool:
    if os.environ.get("DEVBRIDGE_CHANNEL_ID"):
        print("ERROR: 承認操作はオーナー側（Discord の !approve またはオーナーシェル）専用です。", file=sys.stderr)
        return True
    return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="devbridge-approval", description="Human approval gate")
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("grant")
    g.add_argument("domain")
    g.add_argument("--path", action="append", required=True)
    g.add_argument("--action", action="append", default=None)
    g.add_argument("--ttl", type=int, default=DEFAULT_TTL)
    g.add_argument("--max-uses", type=int, default=None)
    g.add_argument("--reason", default="")
    r = sub.add_parser("revoke")
    r.add_argument("grant_id")
    r.add_argument("--reason", default="")
    ls = sub.add_parser("list")
    ls.add_argument("--all", action="store_true")
    a = sub.add_parser("approve")
    a.add_argument("req_id")
    a.add_argument("--ttl", type=int, default=DEFAULT_TTL)
    a.add_argument("--max-uses", type=int, default=None)
    d = sub.add_parser("deny")
    d.add_argument("req_id")
    d.add_argument("--reason", required=True)
    args = ap.parse_args(argv)

    if args.cmd == "list":
        if args.all:
            for gr in list_approvals(active_only=False):
                print(json.dumps(gr.to_dict(), ensure_ascii=False))
        else:
            print(format_approvals_summary())
        return 0
    if _refuse_in_agent():
        return 3
    try:
        if args.cmd == "grant":
            gr = grant_approval(args.domain, args.path, args.action or ["write"], ttl_sec=args.ttl,
                                max_uses=args.max_uses, reason=args.reason, granted_by="owner-shell")
            print(json.dumps({"ok": True, **gr.to_dict()}, ensure_ascii=False))
            return 0
        if args.cmd == "revoke":
            gr = revoke_approval(args.grant_id, reason=args.reason, revoked_by="owner-shell")
            if gr is None:
                print(f"not found: {args.grant_id}", file=sys.stderr)
                return 1
            print(json.dumps({"ok": True, "grant_id": gr.grant_id, "status": gr.status}, ensure_ascii=False))
            return 0
        if args.cmd == "approve":
            req, gr = approve_request(args.req_id, args.ttl, max_uses=args.max_uses, granted_by="owner-shell")
            print(json.dumps({"ok": True, "id": req["id"], "grant_id": gr.grant_id}, ensure_ascii=False))
            return 0
        if args.cmd == "deny":
            req = deny_request(args.req_id, args.reason, denied_by="owner-shell")
            print(json.dumps({"ok": True, "id": req["id"], "status": req["status"]}, ensure_ascii=False))
            return 0
    except KeyError as exc:
        print(f"not found: {exc}", file=sys.stderr)
        return 1
    except (ApprovalError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
