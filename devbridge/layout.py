"""Idempotent Discord server layout & live status dashboard manager.

Everything instance-specific (instance name, default project, monitored
services) comes from `devbridge.config.load_config()` (harness.toml, or the
legacy `.env` fallback) — nothing about a particular deployment is hardcoded.
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .common import JST, STATE_DIR, atomic_json, ensure_state_dir, log, read_json
from .config import HarnessConfig, load_config
from .discord_api import DiscordClient

LAYOUT_FILE = STATE_DIR / "layout.json"

CAT_DASHBOARD = "SYSTEM"
CAT_DEV = "PROJECT"
CAT_WORKSPACE = "WORKSPACE"

CH_STATUS = "status"
CH_DEPLOY = "logs"
CH_SANDBOX = "sandbox"
CH_GLOBAL = "global"


def load_layout() -> dict[str, Any]:
    return read_json(LAYOUT_FILE, {})


def _find_channel(
    channels: list[dict[str, Any]],
    *,
    name: str,
    ch_type: int,
    parent_id: str | None = None,
) -> dict[str, Any] | None:
    for ch in channels:
        if ch.get("type") != ch_type:
            continue
        if ch.get("name") == name:
            if parent_id is None or str(ch.get("parent_id") or "") == str(parent_id):
                return ch
    return None


def setup_guild_layout(
    client: DiscordClient,
    guild_id: str,
    main_channel_id: str,
    cfg: HarnessConfig | None = None,
) -> dict[str, Any]:
    """Ensure clean categories and channels exist without deleting user channels."""
    cfg = cfg or load_config()
    inst = cfg.instance
    ensure_state_dir()
    saved = load_layout()
    saved_cats = saved.get("categories") or {}
    saved_chs = saved.get("channels") or {}
    channels = client.list_guild_channels(guild_id)
    by_id = {str(ch.get("id")): ch for ch in channels}

    def ensure_category(key: str, name: str, position: int) -> str:
        existing = by_id.get(str(saved_cats.get(key) or "")) or _find_channel(channels, name=name, ch_type=4)
        if existing:
            cid = str(existing["id"])
            if existing.get("name") != name:
                client.modify_channel(cid, {"name": name, "position": position})
            return cid
        created = client.create_guild_channel(
            guild_id,
            {"name": name, "type": 4, "position": position},
        )
        channels.append(created)
        return str(created["id"])

    def ensure_text(key: str, name: str, parent_id: str, topic: str, position: int) -> str:
        existing = (
            by_id.get(str(saved_chs.get(key) or ""))
            or _find_channel(channels, name=name, ch_type=0, parent_id=parent_id)
            or _find_channel(channels, name=name, ch_type=0)
        )
        if existing:
            cid = str(existing["id"])
            if existing.get("name") != name or str(existing.get("parent_id") or "") != parent_id or existing.get("topic") != topic:
                client.modify_channel(cid, {"name": name, "parent_id": parent_id, "topic": topic, "position": position})
            return cid
        created = client.create_guild_channel(
            guild_id,
            {
                "name": name,
                "type": 0,
                "parent_id": parent_id,
                "topic": topic,
                "position": position,
            },
        )
        channels.append(created)
        return str(created["id"])

    cat_dash_id = ensure_category("dashboard", CAT_DASHBOARD, 0)
    cat_dev_id = ensure_category("dev", CAT_DEV, 1)
    cat_ws_id = ensure_category("workspace", CAT_WORKSPACE, 2)

    status_cid = ensure_text(
        "status",
        CH_STATUS,
        cat_dash_id,
        "System status",
        0,
    )
    deploy_cid = ensure_text(
        "deploy",
        CH_DEPLOY,
        cat_dash_id,
        "Deploy & service logs",
        1,
    )

    # Move the existing main channel into the project category without changing its ID
    try:
        client.modify_channel(
            main_channel_id,
            {
                "parent_id": cat_dev_id,
                "position": 0,
                "topic": f"{inst.default_project} main",
            },
        )
    except Exception as exc:
        log(f"Could not move main channel into dev category: {exc}")

    sandbox_cid = ensure_text(
        "sandbox",
        CH_SANDBOX,
        cat_dev_id,
        "Sandbox",
        1,
    )
    global_cid = ensure_text(
        "global",
        CH_GLOBAL,
        cat_ws_id,
        "Cross-project workspace",
        0,
    )

    layout = load_layout()
    layout.update(
        {
            "guild_id": guild_id,
            "categories": {"dashboard": cat_dash_id, "dev": cat_dev_id, "workspace": cat_ws_id},
            "channels": {
                "status": status_cid,
                "deploy": deploy_cid,
                "main": main_channel_id,
                "sandbox": sandbox_cid,
                "global": global_cid,
            },
        }
    )

    # Post initial welcome/usage guide in #main once
    if not layout.get("welcome_posted"):
        guide = (
            f"**{inst.name}**\n\n"
            "**ブランチ式会話の使い方（スマホ最適化）**\n"
            "- **ここ（`#main`）**: 全体の司令塔・方針相談\n"
            "- **話題を分岐する（2通り）**:\n"
            "  1. `!b <ブランチ名> <最初の指示>` → 直近文脈を引き継いだ `🌿` スレッドを自動作成して作業開始\n"
            "  2. 任意のメッセージを長押し → **スレッドを作成** → そこから独立セッションで分岐\n"
            "- **作業が終わったら合流**: ブランチ内で `!merge` → 要約を `#main` に投稿してスレッドを自動アーカイブ\n"
            "- **その他コマンド**: `!branches`（開いているブランチ一覧）・`!status`・`!usage`・`!deploy`・`!reset`・`!help`\n\n"
            f"- 稼働ダッシュボード: <#{status_cid}>\n"
            f"- デプロイ／通知ログ: <#{deploy_cid}>\n"
            f"- 気軽な実験場: <#{sandbox_cid}>"
        )
        sent = client.send_message(main_channel_id, guide)
        if sent:
            client.pin_message(main_channel_id, str(sent[0]["id"]))
            layout["welcome_posted"] = True

    atomic_json(LAYOUT_FILE, layout)
    return layout


# ------------------------------------------------------------------ #status boards

_STATE_SHORT = {"active": "UP", "activating": "WAIT", "reloading": "WAIT", "deactivating": "STOP"}
_JOB_TAG = {"done": "OK", "failed": "NG", "killed": "KILL", "stalled": "STAL"}


def status_services(cfg: HarnessConfig | None = None) -> tuple[tuple[str, str], ...]:
    """`(unit, label)` pairs monitored on the dashboard, from harness.toml `[services.*]`."""
    cfg = cfg or load_config()
    return tuple((t.unit, t.label or key) for key, t in cfg.services.items() if t.unit)


def _unit_arg(name: str) -> str:
    return name if "." in name else f"{name}.service"


def service_states(units: tuple[tuple[str, str], ...] | None = None) -> dict[str, str]:
    """`systemctl is-active` (read-only, no sudo) for the dashboard service grid.

    Keys are the unit names exactly as configured; values are UP / WAIT / STOP / DOWN.
    """
    units = status_services() if units is None else units
    names = [u for u, _ in units]
    if not names:
        return {}
    try:
        out = subprocess.run(
            ["systemctl", "is-active", *[_unit_arg(n) for n in names]],
            capture_output=True, text=True, timeout=10,
        ).stdout.splitlines()
    except Exception:
        out = []
    states: dict[str, str] = {}
    for i, n in enumerate(names):
        raw = out[i].strip() if i < len(out) else "unknown"
        states[n] = _STATE_SHORT.get(raw, "DOWN")
    return states


def host_info() -> dict[str, Any]:
    info: dict[str, Any] = {"host": socket.gethostname()}
    try:
        up = float(Path("/proc/uptime").read_text().split()[0])
        d, rem = divmod(int(up), 86400)
        h = rem // 3600
        info["uptime"] = f"{d}d{h}h" if d else f"{h}h{(rem % 3600) // 60}m"
    except (OSError, ValueError, IndexError):
        info["uptime"] = "?"
    try:
        info["load"] = f"{os.getloadavg()[0]:.2f}"
    except OSError:
        info["load"] = "?"
    try:
        mem = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            mem[k] = int(v.split()[0])
        info["mem"] = f"{100 - 100 * mem['MemAvailable'] / mem['MemTotal']:.0f}%"
    except (OSError, KeyError, ValueError, ZeroDivisionError):
        info["mem"] = "?"
    try:
        du = shutil.disk_usage("/")
        info["disk"] = f"{100 * du.used / du.total:.0f}%"
    except OSError:
        info["disk"] = "?"
    return info


def _dur(sec: float) -> str:
    sec = max(0, int(sec))
    if sec >= 3600:
        return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"
    if sec >= 60:
        return f"{sec // 60}m"
    return f"{sec}s"


def _board_title(name: str) -> str:
    return f"## {(name or 'devbridge').upper()} STATUS"


def _loop_lines(loops: list[Any]) -> list[str]:
    """Compact loop summary. Accepts `LoopSpec` objects or plain dicts."""

    def g(lp: Any, key: str, default: Any = None) -> Any:
        return lp.get(key, default) if isinstance(lp, dict) else getattr(lp, key, default)

    def running(lp: Any) -> int:
        backlog = g(lp, "backlog", []) or []
        n = 0
        for t in backlog:
            st = t.get("status") if isinstance(t, dict) else getattr(t, "status", "")
            n += st in ("dispatched", "verifying")
        return n

    active = [lp for lp in loops if g(lp, "status") == "active"]
    attn = [lp for lp in loops if g(lp, "status") in ("tripped", "paused")]
    lines = [f"**Loops** 稼働 {len(active)}" + (f" · 要対応 {len(attn)}" if attn else "")]
    for lp in (attn + active)[:3]:
        tag = {"active": "ACT", "tripped": "TRIP", "paused": "PAUS"}.get(str(g(lp, "status")), "?")
        lines.append(
            f"- `{tag}` `{g(lp, 'loop_id')}` {running(lp)}/{g(lp, 'target_concurrency', 1)} "
            f"{str(g(lp, 'goal') or '')}"
        )
    return lines


def _approval_lines(requests: list[dict[str, Any]], approvals: list[Any]) -> list[str]:
    waiting = [r for r in requests if r.get("scope_paths") or r.get("scope_actions")]
    lines = [f"**承認** 待ち {len(waiting)} · 有効 {len(approvals)}"]
    for r in waiting[:2]:
        acts = ",".join(r.get("scope_actions") or ["write"])
        lines.append(f"- `{r['id']}` {r.get('from_domain') or '?'} {acts}")
    if waiting:
        lines.append(f"-# `!approve {waiting[0]['id']}` / `!deny {waiting[0]['id']}`")
    return lines


def _audit_line(audit: dict[str, Any] | None) -> list[str]:
    if not audit:
        return []
    h = audit.get("since_hours", 24)
    h_s = f"{int(h)}" if float(h).is_integer() else f"{h}"
    ap = audit.get("approval") or {}
    vp, vf = audit.get("verification_pass", 0), audit.get("verification_fail", 0)
    return [
        f"**Audit {h_s}h** {audit.get('total', 0)} 件",
        "```text",
        f"allow {audit.get('allow', 0):<4} deny {audit.get('deny', 0):<4} warn {audit.get('warn', 0)}",
        f"grant {ap.get('grant', 0):<4} use  {ap.get('consume', 0):<4} verify {vp}/{vp + vf}",
        "```",
    ]


def build_system_board(
    *,
    host: dict[str, Any],
    model: str,
    mode_label: str,
    busy: str,
    services: dict[str, str],
    jobs: list[dict[str, Any]],
    requests: list[dict[str, Any]],
    locks: list[dict[str, Any]],
    threads: list[dict[str, Any]],
    loops: list[Any] | None = None,
    approvals: list[Any] | None = None,
    audit: dict[str, Any] | None = None,
    service_spec: tuple[tuple[str, str], ...] | None = None,
    title: str | None = None,
    now: float | None = None,
) -> str:
    """Board 1: `<INSTANCE> STATUS` (<=1,950 chars, <=48 cols, Discord Markdown 101 only).

    `service_spec` / `title` default to harness.toml (`[services.*]`, `instance.name`).
    """
    from .bg_jobs import ACTIVE_STATES
    from .quota_board import clip_board, fit_cols

    if service_spec is None or title is None:
        cfg = load_config()
        service_spec = status_services(cfg) if service_spec is None else service_spec
        title = cfg.instance.name if title is None else title
    now = time.time() if now is None else now
    stamp = datetime.fromtimestamp(now, JST).strftime("%m/%d %H:%M JST")
    lines = [
        _board_title(title),
        f"-# {stamp} · up {host.get('uptime')} · load {host.get('load')}",
        f"`{host.get('host')}` mem {host.get('mem')} · disk {host.get('disk')}",
        f"`{model}`",
        f"Agent **{mode_label}** · {busy}",
        "",
        "**Services**",
    ]
    if service_spec:
        lines.append("```text")
        label = dict(service_spec)
        cells = [f"{label.get(u, u)[:10]:<11}{services.get(u, '?'):<5}" for u, _ in service_spec]
        for i in range(0, len(cells), 2):
            lines.append("  ".join(cells[i:i + 2]).rstrip())
        lines.append("```")
        down = [label.get(u, u) for u, _ in service_spec if services.get(u) != "UP"]
        if down:
            lines.append(f"-# DOWN/停止中: {', '.join(down)}")
    else:
        lines.append("-# 監視対象なし（harness.toml `[services]`）")

    running = sorted(
        (j for j in jobs if j.get("status") in ACTIVE_STATES),
        key=lambda j: float(j.get("started_at") or 0),
        reverse=True,
    )
    recent = sorted(
        (j for j in jobs if j.get("status") not in ACTIVE_STATES),
        key=lambda j: float(j.get("finished_at") or j.get("started_at") or 0),
        reverse=True,
    )
    shown = (running + recent)[:4]
    lines += ["", f"**bg-task** 稼働 {len(running)}"]
    if not shown:
        lines.append("- なし")
    for j in shown:
        st = str(j.get("status"))
        if st in ACTIVE_STATES:
            tag = {"queued": "WAIT", "verifying": "VRFY"}.get(st, "RUN")
            dur = _dur(now - float(j.get("started_at") or now))
        else:
            tag = _JOB_TAG.get(st, st.upper()[:4])
            dur = _dur(float(j.get("finished_at") or now) - float(j.get("started_at") or now))
        lines.append(f"- `{tag}` {dur} {str(j.get('title') or '')}")

    lines += [""] + _loop_lines(list(loops or []))
    lines += [""] + _approval_lines(requests, list(approvals or []))

    lines += ["", f"**ops-req** 未処理 {len(requests)}"]
    for r in requests[:3]:
        lines.append(f"- `{r['id']}` →{r.get('to')} {str(r.get('title') or '')[:22]}")
    if len(requests) > 3:
        lines.append(f"-# …ほか {len(requests) - 3} 件（`!req`）")

    lines += ["", f"**ops-lock** {len(locks)}"]
    for lk in locks[:3]:
        res = str(lk.get("resource") or "")
        res = res if len(res) <= 26 else "…" + res[-25:]
        left = _dur(float(lk.get("expires_at") or now) - now)
        lines.append(f"- `{lk.get('id')}` `{res}` 残{left}")

    audit_lines = _audit_line(audit)
    if audit_lines:
        lines += [""] + audit_lines

    lines += ["", f"**Threads** {len(threads)}"]
    for t in threads[:6]:
        lines.append(f"- <#{t['id']}>")
    if len(threads) > 6:
        lines.append(f"-# …ほか {len(threads) - 6}")
    lines.append("-# `!help` · `!loop` · `!approvals` · `!audit`")
    return clip_board("\n".join(fit_cols(ln) if not ln.startswith("- <#") else ln for ln in lines))


def _upsert_pinned(client: DiscordClient, channel_id: str, msg_id: str | None, body: str) -> tuple[str | None, bool]:
    """Edit in place; post + pin only if the message is gone. Returns (msg_id, created)."""
    if msg_id:
        try:
            if client.edit_message(channel_id, msg_id, body) is not None:
                return msg_id, False
        except Exception:
            pass
    try:
        sent = client.send_message(channel_id, body)
    except Exception as exc:
        log(f"status board post failed: {exc}")
        return msg_id, False
    if not sent:
        return msg_id, False
    new_id = str(sent[0]["id"])
    client.pin_message(channel_id, new_id)
    return new_id, True


def update_status_boards(client: DiscordClient, layout: dict[str, Any], board1: str, board2: str) -> dict[str, Any]:
    """Keep the two pinned #status boards updated in place (dashboard_msg_id / quota_msg_id)."""
    status_cid = (layout.get("channels") or {}).get("status")
    if not status_cid:
        return layout
    d_id, d_new = _upsert_pinned(client, status_cid, layout.get("dashboard_msg_id"), board1)
    q_id, q_new = _upsert_pinned(client, status_cid, layout.get("quota_msg_id"), board2)
    if d_new or q_new or layout.get("dashboard_msg_id") != d_id or layout.get("quota_msg_id") != q_id:
        cur = load_layout()
        cur.update({k: v for k, v in layout.items() if k not in cur})
        cur["dashboard_msg_id"] = d_id
        cur["quota_msg_id"] = q_id
        atomic_json(LAYOUT_FILE, cur)
        layout["dashboard_msg_id"] = d_id
        layout["quota_msg_id"] = q_id
    return layout


def post_deploy_log(client: DiscordClient, layout: dict[str, Any], text: str) -> None:
    deploy_cid = (layout.get("channels") or {}).get("deploy")
    if not deploy_cid:
        return
    try:
        client.send_message(deploy_cid, text)
    except Exception as exc:
        log(f"Failed to post deploy log: {exc}")
