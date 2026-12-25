"""Rust-style ownership model for the devbridge Discord control plane ("borrow checker").

STDLIB ONLY: this module is imported by `agy_hook.py`, which agy runs with the
system `python3` (outside the devbridge venv). Do not import httpx/websockets or
any devbridge module that does.

Concepts
--------
- Each *domain* owns Discord channels and filesystem paths (`owned_paths`).
  Domains come ONLY from `ownership.json` (+ projects auto-registered via `!p add`);
  nothing is hard-coded. When the file is missing / unreadable a safe minimal
  config is used: a single `global` domain with no channels, no owned paths and no
  `&mut` borrowing (i.e. only scratch paths are writable until configured).
- Threads inherit the domain of their parent channel (`DEVBRIDGE_PARENT_CHANNEL_ID`).
- `can_borrow_mut` (normally only the control domain): may write into other
  domains' paths, unless a live `ops-lock` held by somebody else covers the path.
- The *control domain* is `ownership.json["control_domain"]` (default `global`).
  It is the only domain that may touch `owner_only.protected_paths` (with a logged
  warning) or run privileged shell commands. Every other domain is denied unless the
  human owner issued an ApprovalGrant (see `approval.py`).
- Scratch paths (`scratch_paths` in ownership.json, default `/tmp/` and
  `~/.gemini/antigravity-cli/brain/`) are always writable.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parent.parent
OWNERSHIP_FILE = Path(os.environ.get("DEVBRIDGE_OWNERSHIP_FILE") or (ROOT / "ownership.json"))
_STATE_DIR = Path(os.environ.get("DEVBRIDGE_STATE_DIR") or (ROOT / ".state"))
LOCKS_FILE = Path(os.environ.get("DEVBRIDGE_LOCKS_FILE") or (_STATE_DIR / "locks.json"))

GLOBAL = "global"
OWNER_ONLY = "owner_only"
SCRATCH_PREFIXES = ("/tmp", str(Path.home() / ".gemini" / "antigravity-cli" / "brain"))
GLOBAL_CHANNEL_ENV = "DEVBRIDGE_GLOBAL_CHANNEL_ID"

REQ_HINT = (
    "変更が必要なら所有ドメインへ通達してください: "
    "`ops-req submit --to {owner} --title \"<件名>\" --body \"<詳細>\"`"
)


# ------------------------------------------------------------------ IO helpers

def _atomic_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def minimal_ownership() -> dict[str, Any]:
    """Safe fallback when ownership.json is missing/broken: `global` only, nothing writable.

    `DEVBRIDGE_GLOBAL_CHANNEL_ID` (optional) attaches the control channel so the
    owner can still talk to the bridge and fix the configuration.
    """
    chans = [c.strip() for c in os.environ.get(GLOBAL_CHANNEL_ENV, "").split(",") if c.strip()]
    return {
        "version": 1,
        "control_domain": GLOBAL,
        "domains": {
            GLOBAL: {
                "label": GLOBAL,
                "channels": chans,
                "owned_paths": [],
                "can_borrow_mut": False,
                "owned_domains": [],
            }
        },
        OWNER_ONLY: {"protected_paths": []},
    }


def _sanitize(data: dict[str, Any]) -> dict[str, Any]:
    """Coerce a parsed ownership.json into the expected shape (drops malformed entries)."""
    data.setdefault("version", 1)
    doms = data.get("domains")
    if not isinstance(doms, dict):
        doms = {}
    clean: dict[str, Any] = {}
    for name, dom in doms.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(dom, dict):
            continue
        for key in ("channels", "owned_paths", "owned_domains"):
            v = dom.get(key)
            dom[key] = [str(x) for x in v if str(x).strip()] if isinstance(v, list) else []
        dom["can_borrow_mut"] = bool(dom.get("can_borrow_mut"))
        clean[name] = dom
    data["domains"] = clean
    oo = data.get(OWNER_ONLY)
    if not isinstance(oo, dict):
        oo = {}
    pp = oo.get("protected_paths")
    oo["protected_paths"] = [str(x) for x in pp if str(x).strip()] if isinstance(pp, list) else []
    data[OWNER_ONLY] = oo
    return data


def load_ownership(path: Path | None = None) -> dict[str, Any]:
    """Load ownership.json (the single source of truth). Missing/broken -> `minimal_ownership()`."""
    p = path or OWNERSHIP_FILE
    try:
        data = json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return minimal_ownership()
    if not isinstance(data, dict):
        return minimal_ownership()
    return _sanitize(data)


def control_domain(data: dict[str, Any]) -> str:
    """Name of the control-plane domain (`control_domain` in ownership.json, default `global`)."""
    cd = data.get("control_domain")
    return cd if isinstance(cd, str) and cd.strip() else GLOBAL


def is_control_domain(domain: str | None, data: dict[str, Any]) -> bool:
    return bool(domain) and domain == control_domain(data) and domain in (data.get("domains") or {})


def list_domains(data: dict[str, Any]) -> list[str]:
    return list((data.get("domains") or {}).keys())


def is_known_domain(domain: str | None, data: dict[str, Any]) -> bool:
    return bool(domain) and domain in (data.get("domains") or {})


def save_ownership(data: dict[str, Any], path: Path | None = None) -> None:
    _atomic_json(Path(path or OWNERSHIP_FILE), data)


@contextlib.contextmanager
def _ownership_locked(path: Path | None = None) -> Iterator[Path]:
    """Exclusive flock for read-modify-write of ownership.json (`!p add` / `!p rm`)."""
    p = Path(path or OWNERSHIP_FILE)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.with_name(p.name + ".lock"), "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield p
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def load_active_locks(path: Path | None = None, now: float | None = None) -> list[dict[str, Any]]:
    """Read `.state/locks.json` without taking the flock (read-only, used by the hook)."""
    now = time.time() if now is None else now
    try:
        data = json.loads(Path(path or LOCKS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    locks = data.get("locks") if isinstance(data, dict) else None
    if not isinstance(locks, list):
        return []
    return [lk for lk in locks if isinstance(lk, dict) and float(lk.get("expires_at") or 0) > now]


# ------------------------------------------------------------------ path helpers

def norm_path(raw: str | os.PathLike[str], cwd: str | None = None) -> str:
    """Absolute, `~`-expanded, symlink-resolved path string (works for non-existent files)."""
    s = os.path.expanduser(str(raw).strip())
    if not os.path.isabs(s):
        s = os.path.join(cwd or os.getcwd(), s)
    return os.path.realpath(s)


def is_path_like(resource: str) -> bool:
    r = resource.strip()
    return r.startswith(("/", "~", "./", "../"))


def path_within(child: str, parent: str) -> bool:
    """True if `child` == `parent` or lies inside it (both normalized)."""
    if child == parent:
        return True
    parent = parent.rstrip("/") or "/"
    if parent == "/":
        return True
    return child.startswith(parent + "/")


def paths_overlap(a: str, b: str) -> bool:
    return path_within(a, b) or path_within(b, a)


def scratch_prefixes(data: dict[str, Any] | None = None) -> list[str]:
    custom = (data or {}).get("scratch_paths")
    if isinstance(custom, list):
        return [str(p) for p in custom if str(p).strip() and norm_path(p) != "/"]
    return list(SCRATCH_PREFIXES)


def is_scratch(path: str, data: dict[str, Any] | None = None) -> bool:
    return any(path_within(path, norm_path(p)) for p in scratch_prefixes(data))


# ------------------------------------------------------------------ domain lookup

def domain_for_channel(channel_id: str | None, data: dict[str, Any]) -> str | None:
    if not channel_id:
        return None
    cid = str(channel_id)
    for name, dom in (data.get("domains") or {}).items():
        if cid in {str(c) for c in dom.get("channels") or []}:
            return name
    return None


def resolve_domain(
    channel_id: str | None,
    parent_channel_id: str | None,
    data: dict[str, Any],
    fallback: str | None = None,
) -> str | None:
    """Channel -> domain; threads inherit the parent channel's domain."""
    return (
        domain_for_channel(channel_id, data)
        or domain_for_channel(parent_channel_id, data)
        or (fallback if fallback in (data.get("domains") or {}) else None)
    )


def owner_of_path(path: str, data: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return (domain, owned_path) with the most specific (longest) match."""
    best: tuple[str | None, str | None] = (None, None)
    best_len = -1
    for name, dom in (data.get("domains") or {}).items():
        for op in dom.get("owned_paths") or []:
            npth = norm_path(op)
            if path_within(path, npth) and len(npth) > best_len:
                best, best_len = (name, npth), len(npth)
    return best


def protected_match(path: str, data: dict[str, Any]) -> str | None:
    for pp in (data.get(OWNER_ONLY) or {}).get("protected_paths") or []:
        npth = norm_path(pp)
        if path_within(path, npth):
            return npth
    return None


def representative_channel(domain: str, data: dict[str, Any]) -> str | None:
    chans = ((data.get("domains") or {}).get(domain) or {}).get("channels") or []
    return str(chans[0]) if chans else None


def writable_paths(domain: str | None, data: dict[str, Any]) -> list[str]:
    if not domain:
        return []
    return list(((data.get("domains") or {}).get(domain) or {}).get("owned_paths") or [])


# ------------------------------------------------------------------ borrow check

@dataclass
class AccessDecision:
    allowed: bool
    reason: str
    domain: str | None = None
    owner: str | None = None
    warning: str = ""
    lock: dict[str, Any] | None = field(default=None)

    @property
    def decision(self) -> str:
        return "allow" if self.allowed else "deny"


def lock_conflict(
    path: str,
    locks: list[dict[str, Any]] | None,
    channel_id: str | None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Return a live lock held by *another* channel that covers / overlaps `path`."""
    now = time.time() if now is None else now
    me = str(channel_id or "")
    for lk in locks or []:
        if float(lk.get("expires_at") or 0) <= now:
            continue
        if str(lk.get("channel_id") or "") == me and me:
            continue
        res = str(lk.get("resource") or "")
        if not is_path_like(res):
            continue
        if paths_overlap(path, norm_path(res)):
            return lk
    return None


def _lock_msg(lk: dict[str, Any]) -> str:
    who = lk.get("channel_name") or lk.get("channel_id") or "owner shell"
    left = max(0, int(float(lk.get("expires_at") or 0) - time.time()))
    return (
        f"`{lk.get('resource')}` は {who}（domain `{lk.get('domain') or '?'}`）が "
        f"ops-lock `{lk.get('id')}` で排他中です（残り {left // 60}分 / 理由: {lk.get('reason') or '-'}）。"
        "解放を待つか、所有者に `ops-req` で依頼してください。"
    )


def check_write_access(
    channel_id: str | None,
    parent_channel_id: str | None,
    target_path: str,
    locks: list[dict[str, Any]] | None = None,
    *,
    data: dict[str, Any] | None = None,
    domain_hint: str | None = None,
    cwd: str | None = None,
    now: float | None = None,
) -> AccessDecision:
    """Borrow checker: may this channel (domain) write `target_path`?"""
    data = data if data is not None else load_ownership()
    path = norm_path(target_path, cwd)
    domain = resolve_domain(channel_id, parent_channel_id, data, fallback=domain_hint)
    dom = (data.get("domains") or {}).get(domain or "") or {}
    can_borrow = bool(dom.get("can_borrow_mut"))
    label = domain or "未登録チャンネル"
    ctl = control_domain(data)

    if is_scratch(path, data):
        return AccessDecision(True, "scratch", domain)

    conflict = lock_conflict(path, locks, channel_id, now)
    protected = protected_match(path, data)
    if protected:
        if not is_control_domain(domain, data):
            return AccessDecision(
                False,
                f"devbridge borrow-check: `{path}` はオーナー専用の本番領域（`{protected}`）です。"
                f"`{label}` からは書き込めません。" + REQ_HINT.format(owner=ctl),
                domain,
                OWNER_ONLY,
            )
        if conflict:
            return AccessDecision(False, "devbridge borrow-check: " + _lock_msg(conflict), domain, OWNER_ONLY, lock=conflict)
        return AccessDecision(
            True,
            "owner_only (global)",
            domain,
            OWNER_ONLY,
            warning=f"WARNING: `{protected}` はオーナー専用の本番領域です（global 権限で許可・記録済み）。",
        )

    owner, _ = owner_of_path(path, data)
    if owner and owner == domain:
        if conflict:
            return AccessDecision(False, "devbridge borrow-check: " + _lock_msg(conflict), domain, owner, lock=conflict)
        return AccessDecision(True, "owned", domain, owner)

    if owner:
        if can_borrow:
            if conflict:
                return AccessDecision(False, "devbridge borrow-check: " + _lock_msg(conflict), domain, owner, lock=conflict)
            return AccessDecision(True, f"borrow_mut from {owner}", domain, owner)
        return AccessDecision(
            False,
            f"devbridge borrow-check: `{path}` はドメイン `{owner}` の所有物です（`{label}` は借用不可）。"
            + REQ_HINT.format(owner=owner),
            domain,
            owner,
        )

    # Unregistered path
    if can_borrow:
        if conflict:
            return AccessDecision(False, "devbridge borrow-check: " + _lock_msg(conflict), domain, None, lock=conflict)
        return AccessDecision(True, "unowned (borrow_mut)", domain, None)
    own = ", ".join(f"`{p}`" for p in writable_paths(domain, data)) or "なし"
    return AccessDecision(
        False,
        f"devbridge borrow-check: `{path}` はどのドメインにも属さない領域で、`{label}` からは書き込めません"
        f"（書き込み可: {own} と `/tmp/`）。" + REQ_HINT.format(owner=ctl),
        domain,
        None,
    )


# ------------------------------------------------------------------ projects.json sync

def register_project(
    name: str,
    channel_id: str,
    cwd: str | os.PathLike[str],
    *,
    path: Path | None = None,
) -> tuple[str, str]:
    """Sync `!p add`: attach the channel to the domain owning `cwd`, or create a new domain.

    Returns (domain, note).
    """
    if not str(name or "").strip():
        raise ValueError("project name is empty")
    with _ownership_locked(path):
        data = load_ownership(path)
        domains = data["domains"]
        cid = str(channel_id)
        ncwd = norm_path(cwd)

        # Already registered somewhere -> nothing to do
        existing = domain_for_channel(cid, data)
        if existing:
            return existing, f"既に `{existing}` ドメインに登録済み"

        owner, _ = owner_of_path(ncwd, data)
        if owner:
            domains[owner].setdefault("channels", []).append(cid)
            save_ownership(data, path)
            return owner, f"`{owner}` ドメインのチャンネルとして登録"

        note = "新規ドメインを作成"
        owned: list[str] = [ncwd]
        if protected_match(ncwd, data):
            owned = []
            note = "新規ドメインを作成（オーナー専用領域のため書き込み権なし）"
        else:
            others = [norm_path(p) for d in domains.values() for p in d.get("owned_paths") or []]
            others += [norm_path(p) for p in (data.get(OWNER_ONLY) or {}).get("protected_paths") or []]
            if any(path_within(o, ncwd) and o != ncwd for o in others):
                owned = []
                note = "新規ドメインを作成（他ドメインを包含するパスのため書き込み権なし）"

        dname = name
        if dname in domains:
            dname = f"{name}-{cid[-4:]}"
            n = 2
            while dname in domains:
                dname = f"{name}-{cid[-4:]}-{n}"
                n += 1
        domains[dname] = {
            "label": name,
            "channels": [cid],
            "owned_paths": owned,
            "can_borrow_mut": False,
            "owned_domains": [name],
            "auto": True,
        }
        save_ownership(data, path)
        return dname, note


def unregister_project(channel_id: str, *, path: Path | None = None) -> str | None:
    """Sync `!p rm`: detach channel; drop *auto-created* domains that become empty.

    Domains written by hand in ownership.json (no `auto: true`) and the control domain
    are never removed — the file is the source of truth, not a hard-coded list.
    """
    with _ownership_locked(path):
        data = load_ownership(path)
        cid = str(channel_id)
        hit = domain_for_channel(cid, data)
        if not hit:
            return None
        dom = data["domains"][hit]
        dom["channels"] = [c for c in dom.get("channels") or [] if str(c) != cid]
        if not dom["channels"] and dom.get("auto") and not is_control_domain(hit, data):
            data["domains"].pop(hit, None)
        save_ownership(data, path)
        return hit


# ------------------------------------------------------------------ formatting

def _short_path(p: str) -> str:
    home = str(Path.home())
    return "~" + p[len(home):] if p.startswith(home) else p


def _wrap_items(prefix: str, items: list[str], width: int = 46) -> list[str]:
    """Join items into lines no wider than `width` (ASCII items) for phone screens."""
    lines: list[str] = []
    cur = prefix
    for it in items:
        add = it if cur == prefix else ", " + it
        if len(cur) + len(add) > width and cur != prefix:
            lines.append(cur.rstrip(","))
            cur = prefix + it
        else:
            cur += add
    if cur != prefix:
        lines.append(cur)
    return lines


def format_ownership_summary(data: dict[str, Any] | None = None) -> str:
    """Smartphone-friendly ownership map (`!owner`)."""
    data = data if data is not None else load_ownership()
    lines = ["**OWNERSHIP MAP**", "-# `&mut` は所有者のみ。他は `ops-req` で依頼"]
    for name, dom in (data.get("domains") or {}).items():
        mut = " · `&mut` 借用可" if dom.get("can_borrow_mut") else ""
        lines.append("")
        lines.append(f"**{name}**{mut}")
        chans = " ".join(f"<#{c}>" for c in (dom.get("channels") or [])[:6])
        if chans:
            lines.append(f"- ch: {chans}")
        for p in dom.get("owned_paths") or []:
            lines.append(f"- `{_short_path(p)}`")
        lines.extend(_wrap_items("-# ", list(dom.get("owned_domains") or [])))
    prot = (data.get(OWNER_ONLY) or {}).get("protected_paths") or []
    if prot:
        lines.append("")
        lines.append(f"**owner_only**（{control_domain(data)} 以外は承認制）")
        dirs = [p for p in prot if not p.startswith("/etc/systemd/")]
        units = [Path(p).name for p in prot if p.startswith("/etc/systemd/")]
        for p in dirs:
            lines.append(f"- `{p}`")
        lines.extend(_wrap_items("- ", [f"`{u}`" for u in units]))
    lines.append("")
    for i, sp in enumerate(scratch_prefixes(data)):
        lines.append(("-# scratch: " if i == 0 else "-# ") + f"`{_short_path(norm_path(sp))}/`")
    return "\n".join(lines)
