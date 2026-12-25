"""`ops-lock`: TTL-based exclusive locks on paths / named resources across channels.

    ops-lock acquire <path-or-resource> --reason "<理由>" [--ttl 900]
    ops-lock release <lock-id-or-path> [--force]
    ops-lock list [--all]

Holder identity is taken from DEVBRIDGE_CHANNEL_ID / DEVBRIDGE_CHANNEL_NAME / DEVBRIDGE_DOMAIN
(set by devbridge for every agy run). When DEVBRIDGE_DOMAIN is missing the domain is
resolved from ownership.json (threads inherit DEVBRIDGE_PARENT_CHANNEL_ID's domain).
Acquire / conflict / release events are written to the audit log (`audit.py`). Locks expire automatically (default 900 s) so a
crashed agent can never deadlock other channels. Stdlib only.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Iterator

from .audit import safe_log_event
from .ownership import LOCKS_FILE, is_path_like, load_ownership, norm_path, paths_overlap, resolve_domain

DEFAULT_TTL = 900
MAX_TTL = 6 * 3600


def _lock_path(locks_file: Path) -> Path:
    return locks_file.with_name(locks_file.name + ".lock")


@contextlib.contextmanager
def _locked(locks_file: Path | None = None) -> Iterator[dict[str, Any]]:
    path = Path(locks_file or LOCKS_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(_lock_path(path), "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            if not isinstance(data, dict) or not isinstance(data.get("locks"), list):
                data = {"seq": int((data or {}).get("seq") or 0) if isinstance(data, dict) else 0, "locks": []}
            data.setdefault("seq", 0)
            before = json.dumps(data, sort_keys=True)
            yield data
            now = time.time()
            data["locks"] = [lk for lk in data["locks"] if float(lk.get("expires_at") or 0) > now]
            if json.dumps(data, sort_keys=True) != before or not path.exists():
                tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{id(data)}")
                try:
                    with open(tmp, "w", encoding="utf-8") as f:
                        f.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp, path)
                except BaseException:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp)
                    raise
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def normalize_resource(resource: str) -> str:
    r = resource.strip()
    return norm_path(r) if is_path_like(r) else r


def resources_conflict(a: str, b: str) -> bool:
    if is_path_like(a) and is_path_like(b):
        return paths_overlap(a, b)
    return a == b


def holder_from_env() -> dict[str, str]:
    cid = os.environ.get("DEVBRIDGE_CHANNEL_ID", "")
    dom = os.environ.get("DEVBRIDGE_DOMAIN", "")
    if not dom and cid:
        try:
            dom = resolve_domain(cid, os.environ.get("DEVBRIDGE_PARENT_CHANNEL_ID", ""), load_ownership()) or ""
        except Exception:  # broken ownership.json must not break locking
            dom = ""
    return {
        "channel_id": cid,
        "channel_name": os.environ.get("DEVBRIDGE_CHANNEL_NAME", "") or ("owner-shell" if not cid else ""),
        "domain": dom,
    }


def _audit(action: str, lk: dict[str, Any], decision: str, holder: dict[str, str] | None = None) -> None:
    h = holder or {}
    safe_log_event(
        "lock", domain=h.get("domain") or lk.get("domain") or None,
        channel_id=h.get("channel_id") or lk.get("channel_id") or None,
        actor=h.get("channel_name") or lk.get("channel_name") or None, action=action,
        target=str(lk.get("resource") or ""), decision=decision, reason=str(lk.get("reason") or ""),
        meta={"lock_id": lk.get("id"), "holder_channel_id": lk.get("channel_id")},
    )


def acquire_lock(
    resource: str,
    reason: str,
    ttl: int = DEFAULT_TTL,
    *,
    holder: dict[str, str] | None = None,
    locks_file: Path | None = None,
    now: float | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Acquire. Returns (True, lock) or (False, conflicting_lock).

    Re-acquiring the same resource from the same channel renews the TTL.
    """
    holder = holder or holder_from_env()
    res = normalize_resource(resource)
    if not res or res == "/":
        raise ValueError("lock resource must be a non-root path or a non-empty name")
    ttl = max(30, min(int(ttl or DEFAULT_TTL), MAX_TTL))
    now = time.time() if now is None else now
    with _locked(locks_file) as data:
        live = [lk for lk in data["locks"] if float(lk.get("expires_at") or 0) > now]
        data["locks"] = live
        me = str(holder.get("channel_id") or "")
        hit = next((lk for lk in live if resources_conflict(res, str(lk.get("resource") or ""))), None)
        if hit is not None:
            if hit.get("resource") == res and str(hit.get("channel_id") or "") == me:
                hit["expires_at"] = now + ttl
                hit["reason"] = reason or hit.get("reason")
                hit["renewed_at"] = now
                _audit("renew", hit, "renew", holder)
                return True, dict(hit)
            _audit("acquire", hit, "conflict", holder)
            return False, dict(hit)
        data["seq"] = int(data.get("seq") or 0) + 1
        lock = {
            "id": f"LK-{data['seq']:03d}",
            "resource": res,
            "reason": reason,
            "channel_id": me,
            "channel_name": holder.get("channel_name") or "",
            "domain": holder.get("domain") or "",
            "acquired_at": now,
            "expires_at": now + ttl,
            "ttl": ttl,
        }
        data["locks"].append(lock)
    _audit("acquire", lock, "acquire", holder)
    return True, dict(lock)


def release_lock(
    key: str,
    *,
    force: bool = False,
    channel_id: str | None = None,
    locks_file: Path | None = None,
) -> tuple[bool, str]:
    me = str(channel_id if channel_id is not None else os.environ.get("DEVBRIDGE_CHANNEL_ID", ""))
    key = key.strip()
    norm_key = normalize_resource(key) if not key.upper().startswith("LK-") else key.upper()
    with _locked(locks_file) as data:
        hits = [
            lk for lk in data["locks"]
            if lk.get("id") == norm_key or lk.get("resource") == norm_key
        ]
        if not hits:
            return False, f"ロック `{key}` は見つかりません（失効済みの可能性）。"
        lk = hits[0]
        if str(lk.get("channel_id") or "") != me and not force:
            who = lk.get("channel_name") or lk.get("channel_id") or "owner-shell"
            return False, f"`{lk['id']}` は {who} が保持中です。強制解除は `--force`。"
        data["locks"] = [x for x in data["locks"] if x.get("id") != lk.get("id")]
    _audit("release", lk, "force_release" if force and str(lk.get("channel_id") or "") != me else "release",
           {"channel_id": me})
    return True, f"`{lk['id']}` (`{lk['resource']}`) を解放しました。"


def list_locks(*, locks_file: Path | None = None, now: float | None = None) -> list[dict[str, Any]]:
    now = time.time() if now is None else now
    with _locked(locks_file) as data:
        return [dict(lk) for lk in data["locks"] if float(lk.get("expires_at") or 0) > now]


def _short_res(res: str, width: int = 30) -> str:
    home = str(Path.home())
    if res.startswith(home):
        res = "~" + res[len(home):]
    return res if len(res) <= width else "…" + res[-(width - 1):]


def format_locks_summary(locks: list[dict[str, Any]] | None = None, now: float | None = None) -> str:
    now = time.time() if now is None else now
    locks = list_locks(now=now) if locks is None else [lk for lk in locks if float(lk.get("expires_at") or 0) > now]
    if not locks:
        return "**ops-lock** 有効なロックはありません。"
    lines = [f"**ops-lock** ({len(locks)})"]
    for lk in locks:
        left = max(0, int(float(lk["expires_at"]) - now))
        who = lk.get("channel_name") or lk.get("channel_id") or "owner-shell"
        lines.append(f"- `{lk['id']}` `{_short_res(str(lk['resource']))}`")
        lines.append(f"  {who} · 残{left // 60}分 · {str(lk.get('reason') or '-')[:40]}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ops-lock", description="Cross-channel exclusive locks (TTL)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("acquire", help="Acquire a lock on a path or named resource")
    a.add_argument("resource")
    a.add_argument("--reason", "-r", required=True)
    a.add_argument("--ttl", type=int, default=DEFAULT_TTL, help=f"seconds (default {DEFAULT_TTL})")
    r = sub.add_parser("release", help="Release by lock id or path")
    r.add_argument("key")
    r.add_argument("--force", action="store_true")
    sub.add_parser("list", help="List live locks")
    args = ap.parse_args(argv)

    if args.cmd == "acquire":
        ok, lk = acquire_lock(args.resource, args.reason, args.ttl)
        if ok:
            print(json.dumps({"ok": True, "id": lk["id"], "resource": lk["resource"],
                              "expires_in": int(lk["expires_at"] - time.time())}, ensure_ascii=False))
            return 0
        who = lk.get("channel_name") or lk.get("channel_id") or "owner-shell"
        print(
            f"LOCKED: `{lk['resource']}` は {who} (domain {lk.get('domain') or '?'}) が `{lk['id']}` で保持中 "
            f"(残り {max(0, int(lk['expires_at'] - time.time())) // 60}分 / 理由: {lk.get('reason')})",
            file=sys.stderr,
        )
        return 1
    if args.cmd == "release":
        ok, msg = release_lock(args.key, force=args.force)
        print(msg, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1
    if args.cmd == "list":
        print(format_locks_summary())
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
