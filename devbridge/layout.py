"""Idempotent Discord server layout & live status dashboard manager."""
from __future__ import annotations

import os
from datetime import datetime
from typing import Any

from .common import STATE_DIR, atomic_json, ensure_state_dir, log, read_json
from .discord_api import DiscordClient

LAYOUT_FILE = STATE_DIR / "layout.json"

# Category names can be customized via environment variables.
CAT_DASHBOARD = os.environ.get("DEVBRIDGE_CATEGORY_DASHBOARD") or "SYSTEM"
CAT_DEV = os.environ.get("DEVBRIDGE_CATEGORY_DEV") or "DEV"
CAT_WORKSPACE = os.environ.get("DEVBRIDGE_CATEGORY_WORKSPACE") or "WORKSPACE"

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
    *,
    project_name: str = "default",
    global_root: str = "~",
    server_label: str = "devbridge",
) -> dict[str, Any]:
    """Ensure clean categories and channels exist without deleting user channels."""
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

    # Move the existing main channel into the dev category without changing its ID
    try:
        client.modify_channel(
            main_channel_id,
            {
                "parent_id": cat_dev_id,
                "position": 0,
                "topic": f"{project_name} main",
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
        f"Cross-project workspace ({global_root})",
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
            f"**{server_label} devbridge**\n\n"
            "**ブランチ式会話の使い方（スマホ最適化）**\n"
            "- **ここ（メインチャンネル）**: 全体の司令塔・方針相談\n"
            "- **話題を分岐する（2通り）**:\n"
            "  1. `!b <ブランチ名> <最初の指示>` → 直近文脈を引き継いだスレッドを自動作成して作業開始\n"
            "  2. 任意のメッセージを長押し → **スレッドを作成** → そこから独立セッションで分岐\n"
            "- **作業が終わったら合流**: ブランチ内で `!merge` → 要約を親チャンネルに投稿してスレッドを自動アーカイブ\n"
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


def update_dashboard(
    client: DiscordClient,
    layout: dict[str, Any],
    *,
    host: str,
    model: str,
    git_head: str,
    git_dirty: str,
    bot_state: str,
    active_branches: list[dict[str, Any]],
    busy_summary: str,
    usage_block: str = "",
) -> None:
    status_cid = (layout.get("channels") or {}).get("status")
    if not status_cid:
        return

    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    branch_section = ""
    if active_branches:
        lines = "\n".join(f"- <#{b['id']}>" for b in active_branches[:12])
        branch_section = f"\n\n**Threads** ({len(active_branches)})\n{lines}"
    usage_section = f"\n\n{usage_block}" if usage_block else ""
    body = (
        f"**{host}**  ·  {busy_summary}\n"
        f"`{model}`"
        f"{usage_section}"
        f"{branch_section}\n\n"
        f"-# Updated {now}"
    )

    msg_id = layout.get("dashboard_msg_id")
    if msg_id:
        try:
            client.edit_message(status_cid, msg_id, body)
            return
        except Exception:
            pass
    try:
        sent = client.send_message(status_cid, body)
        if sent:
            new_id = str(sent[0]["id"])
            client.pin_message(status_cid, new_id)
            layout["dashboard_msg_id"] = new_id
            atomic_json(LAYOUT_FILE, layout)
    except Exception as exc:
        log(f"Dashboard update failed: {exc}")


def post_deploy_log(client: DiscordClient, layout: dict[str, Any], text: str) -> None:
    deploy_cid = (layout.get("channels") or {}).get("deploy")
    if not deploy_cid:
        return
    try:
        client.send_message(deploy_cid, text)
    except Exception as exc:
        log(f"Failed to post deploy log: {exc}")
