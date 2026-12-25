"""bridge.py UX: Markdown sanitizer, harness.toml-driven preamble, env propagation, commands, ops-req injection.

Everything here runs against the generic sample ownership map from `conftest.py`
and a throwaway `harness.toml` — no real deployment's names, paths or services.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from conftest import GLOBAL_CH, PROJ_A_CH, PROJ_B_CH, PROJ_C_CH, SAMPLE_OWNERSHIP, write_sample_ownership

from devbridge import bridge as BR
from devbridge import requests_queue as RQ
from devbridge.bridge import DevBridge, Room, build_system_preamble, normalize_kind, room_env, sanitize_discord_markdown
from devbridge.common import display_width

OWNER_ID = "42"
SANDBOX_CH = "500000000000000001"

HARNESS_TMPL = """
[instance]
name = "acme-ops"
default_project = "proj-b"
default_workspace = "{ws}"
global_workspace = "{gws}"
safety_rules = "SAFETY-SENTINEL: 本番サービスを止めないこと。"

[services.api]
unit = "acme-api.service"
label = "api"

[runtime]
primary_adapter = "agy"

[loop]
default_concurrency = 1
max_concurrency = 3
max_retries = 2
circuit_breaker_failures = 4
reconcile_interval_sec = 30

[verification]
default_timeout_sec = 60

[verification.commands]
proj-b = ["python3", "-c", "print('ok')"]
"""


def write_harness(path: Path, *, ws: Path, gws: Path, extra: str = "") -> Path:
    path.write_text(HARNESS_TMPL.format(ws=ws, gws=gws) + extra, encoding="utf-8")
    return path


@pytest.fixture
def harness(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    gws = tmp_path / "home"
    ws.mkdir()
    gws.mkdir()
    p = write_harness(tmp_path / "harness.toml", ws=ws, gws=gws)
    monkeypatch.setenv("DEVBRIDGE_CONFIG_PATH", str(p))
    return {"path": p, "ws": ws, "gws": gws}


# ------------------------------------------------------------------ sanitizer

def test_sanitize_deep_headings_and_rules():
    raw = (
        "## 概要\n"
        "#### 詳細メモ\n"
        "##### **強調済み** ###\n"
        "text\n"
        "---\n"
        "* * *\n"
        "___\n"
        "- list item --- with dashes\n"
        "```md\n#### keep heading in code\n---\n```\n"
        "see file:///srv/ctl-bridge/devbridge/bridge.py now"
    )
    out = sanitize_discord_markdown(raw)
    assert "## 概要" in out  # H2 is supported by Discord -> untouched
    assert "**詳細メモ**" in out and "**強調済み**" in out
    assert "#### 詳細" not in out.split("```")[0]
    assert "\n---\n" not in out.split("```")[0] and "* * *" not in out and "___" not in out
    assert "- list item --- with dashes" in out
    assert "```md\n#### keep heading in code\n---\n```" in out
    assert "`/srv/ctl-bridge/devbridge/bridge.py`" in out and "file://" not in out


def test_sanitize_keeps_frontmatter_like_table_rows():
    out = sanitize_discord_markdown("a\n\n----\n\nb\n\n|---|---|")
    assert "----" not in out.replace("|---|---|", "") and "|---|---|" in out


# ------------------------------------------------------------------ Room / kind

def test_room_defaults_come_from_harness(harness):
    r = Room(cid="c", name="#main", is_thread=False)
    assert r.kind == "project" and r.cwd == harness["ws"] and r.project_name == "proj-b"
    g = Room(cid="g", name="#global", is_thread=False, kind="global")
    assert g.cwd == harness["gws"] and g.project_name == "global"


def test_legacy_room_kind_is_normalized(harness):
    # older releases persisted deployment-specific kinds; they must still load as "project"
    assert normalize_kind("legacy-main") == "project"
    assert normalize_kind(None) == "project" and normalize_kind("GLOBAL") == "global"
    r = Room(cid="c", name="#main", is_thread=False, kind="legacy-main")
    assert r.kind == "project"
    assert "プロジェクト `proj-b`" in build_system_preamble(r)


# ------------------------------------------------------------------ preamble / env

def test_preamble_per_domain(own_file, harness):
    g = build_system_preamble(Room(cid=GLOBAL_CH, name="#global", is_thread=False, cwd=Path.home(), kind="global"))
    assert "所有ドメイン: `global`" in g and "`&mut` 借用可" in g and "ops-lock acquire" in g
    assert "`acme-ops` インスタンス" in g and "SAFETY-SENTINEL" in g
    # owner-only paths come from ownership.json, not from a hardcoded service list
    for p in SAMPLE_OWNERSHIP["owner_only"]["protected_paths"]:
        assert f"`{p}`" in g
    a = build_system_preamble(Room(cid="t-1", name="thr", is_thread=True, parent_id=PROJ_A_CH, cwd=Path("/srv/proj-a"), kind="project", project_name="proj-a"))
    assert "所有ドメイン: `proj-a`" in a and "`/srv/proj-a`" in a and "`&T`" in a
    assert "ops-req submit --to <ドメイン>" in a and "重複実装しない" in a and "Markdown 101" in a
    assert "SAFETY-SENTINEL" in a and "Antigravity CLI" in a
    m = build_system_preamble(Room(cid=PROJ_B_CH, name="#main", is_thread=False))
    assert "プロジェクト `proj-b`" in m and f"`{harness['ws']}`" in m


def test_preamble_safety_rules_file_and_default(tmp_path, monkeypatch, own_file):
    rules = tmp_path / "RULES.md"
    rules.write_text("FILE-RULE: 決済サービスを止めない", encoding="utf-8")
    p = tmp_path / "h.toml"
    p.write_text(f'[instance]\nsafety_rules_file = "{rules}"\n[runtime]\nprimary_adapter = "claude"\n', encoding="utf-8")
    monkeypatch.setenv("DEVBRIDGE_CONFIG_PATH", str(p))
    out = build_system_preamble(Room(cid=PROJ_A_CH, name="#a", is_thread=False, cwd=tmp_path))
    assert "FILE-RULE" in out and "Claude Code CLI" in out
    p.write_text("[instance]\nname = \"x\"\n", encoding="utf-8")
    out = build_system_preamble(Room(cid=PROJ_A_CH, name="#a", is_thread=False, cwd=tmp_path))
    assert BR.DEFAULT_SAFETY_RULE in out
    fb = BR.build_fallback_preamble(Room(cid=PROJ_A_CH, name="#a", is_thread=False, cwd=tmp_path))
    assert "フォールバック CLI による代行" in fb and "主エージェントの利用枠" in fb


def test_room_env_includes_parent_and_domain(own_file, harness):
    env = room_env(Room(cid="thread-77", name="branch", is_thread=True, parent_id=PROJ_C_CH, kind="project"))
    assert env == {
        "DEVBRIDGE_CHANNEL_ID": "thread-77",
        "DEVBRIDGE_CHANNEL_NAME": "branch",
        "DEVBRIDGE_PARENT_CHANNEL_ID": PROJ_C_CH,
        "DEVBRIDGE_DOMAIN": "proj-c",
    }
    assert room_env(Room(cid="x", name="x", is_thread=False))["DEVBRIDGE_PARENT_CHANNEL_ID"] == ""


# ------------------------------------------------------------------ bridge with fake Discord

class FakeDiscord:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []
        self.edited: list[tuple[str, str, str]] = []
        self.created: list[dict] = []
        self.channels: list[dict] = []
        self.inbox: dict[str, list[dict]] = {}
        self.fail_send = 0
        self._n = 1000

    def send_message(self, cid, text, files=None):
        if self.fail_send:
            self.fail_send -= 1
            raise RuntimeError("Discord 503")
        self._n += 1
        self.sent.append((cid, text))
        return [{"id": str(self._n)}]

    def edit_message(self, cid, mid, body):
        self.edited.append((cid, mid, body))
        return {"id": mid}

    def delete_message(self, cid, mid):
        return None

    def pin_message(self, cid, mid):
        return None

    def trigger_typing(self, cid):
        return None

    def get_messages(self, cid, after=None, limit=25):
        msgs = self.inbox.get(cid, [])
        if after is not None:
            msgs = [m for m in msgs if int(m["id"]) > int(after)]
        return msgs[-limit:]

    def list_guild_channels(self, gid):
        return self.channels

    def create_guild_channel(self, gid, payload):
        ch = {"id": f"9{len(self.created):017d}", **payload}
        self.created.append(ch)
        return ch

    def get_active_threads(self, gid, parents):
        return []

    def close(self):
        pass

    def texts(self, cid=None):
        return [t for c, t in self.sent if cid is None or c == cid]


def make_bridge(tmp_path, monkeypatch, *, dev_channel=PROJ_B_CH):
    monkeypatch.setattr(BR, "PROJECTS_FILE", tmp_path / "projects.json")
    monkeypatch.setattr(BR, "STATE_FILE", tmp_path / "bridge.json")
    b = DevBridge({"DISCORD_BOT_TOKEN": "dummy", "DISCORD_GUILD_ID": "1", "DISCORD_DEV_CHANNEL_ID": dev_channel, "DISCORD_OWNER_ID": OWNER_ID})
    b.discord.close()
    b.discord = FakeDiscord()
    b.layout = {"channels": {"global": GLOBAL_CH, "sandbox": SANDBOX_CH}, "categories": {}}
    return b


def owner_msg(text: str, mid: str = "1", author: str = OWNER_ID, bot: bool = False) -> dict:
    return {"id": mid, "content": text, "attachments": [], "author": {"id": author, "bot": bot}}


@pytest.fixture
def bridge(tmp_path, monkeypatch, own_file, state_files, harness):
    b = make_bridge(tmp_path, monkeypatch)
    yield b
    b.loop_pool.shutdown(wait=True)
    b.pool.shutdown(wait=True)


def test_help_lists_v2_commands(bridge):
    room = Room(cid=GLOBAL_CH, name="#global", is_thread=False)
    h = bridge._handle_builtin(room, "!help")
    for c in ("`!req [all]`", "`!owner`", "`!locks`", "`!loop start", "`!loop add", "`!approve <REQ>",
              "`!deny <REQ>", "`!revoke <AP-ID>`", "`!approvals`", "`!audit [24h]`", "`!jobs [all]`"):
        assert c in h, c
    # Markdown 101: only #..### headings, no rules / tables, short lines for phones
    assert not re.search(r"^#{4,}", h, re.M) and "\n---" not in h
    assert not re.search(r"^\s*\|.*\|\s*$", h, re.M)
    assert all(display_width(ln) <= 48 for ln in h.splitlines())


def test_req_owner_locks_commands(bridge):
    room = Room(cid=GLOBAL_CH, name="#global", is_thread=False)
    assert "未処理の通達はありません" in bridge._handle_builtin(room, "!req")
    RQ.submit_request("global", "テスト依頼", "body", origin={"channel_id": PROJ_A_CH, "channel_name": "#proj-a", "domain": "proj-a"})
    out = bridge._handle_builtin(room, "!req")
    assert "REQ-001" in out and "テスト依頼" in out
    assert "**OWNERSHIP MAP**" in bridge._handle_builtin(room, "!owner")
    assert "有効なロックはありません" in bridge._handle_builtin(room, "!locks")
    from devbridge.locks import acquire_lock

    acquire_lock("/srv/proj-a/x", "test", holder={"channel_id": PROJ_A_CH, "channel_name": "#proj-a", "domain": "proj-a"})
    assert "`LK-001`" in bridge._handle_builtin(room, "!locks")


def test_base_channels_are_config_driven(bridge, harness):
    rooms = {r.cid: r for r in bridge._base_channels()}
    main = rooms[PROJ_B_CH]
    assert main.domain == "proj-b" and main.kind == "project"
    assert main.cwd == harness["ws"] and main.project_name == "proj-b"
    assert rooms[SANDBOX_CH].cwd == harness["ws"] and rooms[SANDBOX_CH].kind == "project"
    assert rooms[GLOBAL_CH].domain == "global" and rooms[GLOBAL_CH].kind == "global"
    assert rooms[GLOBAL_CH].cwd == harness["gws"]


def test_projects_json_with_legacy_kind_still_loads(bridge, tmp_path):
    (tmp_path / "projects.json").write_text(json.dumps({PROJ_C_CH: {"name": "proj-c", "cwd": "/opt/proj-c", "kind": "legacy-x"}}))
    rooms = {r.cid: r for r in bridge._base_channels()}
    assert rooms[PROJ_C_CH].kind == "project" and rooms[PROJ_C_CH].domain == "proj-c"


def test_project_add_rm_syncs_ownership(bridge, tmp_path):
    from devbridge.ownership import load_ownership

    target = tmp_path / "newproj"
    reply = bridge._cmd_project(["add", "NewProj", str(target)])
    assert "Added `newproj`" in reply and "ownership: `newproj`" in reply
    cid = bridge.discord.created[0]["id"]
    dom = load_ownership()["domains"]["newproj"]
    assert dom["channels"] == [cid] and dom["owned_paths"] == [str(target)]
    assert json.loads((tmp_path / "projects.json").read_text())[cid]["name"] == "newproj"
    rooms = {r.cid: r for r in bridge._base_channels()}
    assert rooms[cid].domain == "newproj"

    reply = bridge._cmd_project(["rm", "newproj"])
    assert "ownership: `newproj` から解除" in reply
    assert "newproj" not in load_ownership()["domains"]


def test_project_add_into_existing_domain(bridge, tmp_path, own_file):
    from devbridge.ownership import load_ownership

    data = json.loads(own_file.read_text())
    shared = tmp_path / "proj-a-root"
    data["domains"]["proj-a"]["owned_paths"] = [str(shared)]
    write_sample_ownership(own_file, data)
    reply = bridge._cmd_project(["add", "proj-a-extra", str(shared)])
    cid = bridge.discord.created[0]["id"]
    assert "ownership: `proj-a`" in reply
    assert cid in load_ownership()["domains"]["proj-a"]["channels"]


def test_project_usage_example_is_generic(bridge):
    assert "!p add my-app" in bridge._cmd_project(["add"])


def test_pending_req_context_injection(bridge):
    room = Room(cid=GLOBAL_CH, name="#global", is_thread=False, kind="global", domain="global")
    assert bridge._pending_req_context(room, fresh_session=False) == ""
    RQ.submit_request("global", "依頼A", "body A", origin={"channel_id": PROJ_A_CH, "channel_name": "#proj-a", "domain": "proj-a"})
    first = bridge._pending_req_context(room, fresh_session=False)
    assert first.startswith("[ops-req: ドメイン `global`") and "依頼A" in first
    again = bridge._pending_req_context(room, fresh_session=False)
    assert again.startswith("[ops-req] `global` 宛の未処理通達 1 件") and len(again) < 120
    assert bridge._pending_req_context(room, fresh_session=True).startswith("[ops-req: ドメイン")
    RQ.submit_request("global", "依頼B", "body B", origin={"channel_id": PROJ_A_CH, "channel_name": "#proj-a", "domain": "proj-a"})
    assert "依頼B" in bridge._pending_req_context(room, fresh_session=False)
    # other domains get nothing
    a_room = Room(cid=PROJ_A_CH, name="#proj-a", is_thread=False, domain="proj-a")
    assert bridge._pending_req_context(a_room, fresh_session=True) == ""
    # resolving everything clears the reminder
    for r in RQ.list_requests():
        RQ.close_request(r["id"], "resolved", "ok", closer={"channel_id": GLOBAL_CH, "channel_name": "#global", "domain": "global"})
    assert bridge._pending_req_context(room, fresh_session=False) == ""


def test_status_boards_build_offline(bridge, monkeypatch):
    monkeypatch.setattr(BR, "service_states", lambda spec=None: {"acme-api.service": "UP"})
    b1, b2 = bridge.build_status_boards(allow_network=False, threads=[])
    assert b1.startswith("## ACME-OPS STATUS") and b2.startswith("## AI QUOTA & LINEAR PACE")
    assert "**Loops**" in b1 and "**承認**" in b1 and "**Audit 24h**" in b1
    for b in (b1, b2):
        assert len(b) <= 1950 and max(display_width(x) for x in b.splitlines()) <= 48


def test_status_command_shows_git_and_default_service(bridge, tmp_path, monkeypatch, harness):
    p = harness["path"]
    p.write_text(p.read_text().replace('safety_rules = ', 'default_service = "acme-api.service"\nsafety_rules = '),
                 encoding="utf-8")
    bridge.cfg = BR.load_config()
    monkeypatch.setattr(BR, "service_states", lambda spec=None: {u: "UP" for u, _ in (spec or ())})
    monkeypatch.setattr(BR, "get_usage_data", lambda *a, **k: {})
    monkeypatch.setattr(bridge, "refresh_dashboard", lambda force=False: None)
    room = Room(cid=PROJ_B_CH, name="#main", is_thread=False)
    out = bridge._handle_builtin(room, "!status")
    assert "acme-api.service `UP`" in out and "domain `proj-b`" in out


def test_deploy_requires_script_and_owner(bridge, tmp_path, monkeypatch):
    room = Room(cid=PROJ_B_CH, name="#main", is_thread=False, cwd=tmp_path)
    assert "オーナー専用" in bridge._handle_builtin(room, "!deploy", owner_msg("!deploy", author="7"))
    monkeypatch.delenv("DEVBRIDGE_DEPLOY_SCRIPT", raising=False)
    assert "デプロイスクリプトが見つかりません" in bridge._handle_builtin(room, "!deploy", owner_msg("!deploy"))
    script = tmp_path / "scripts" / "deploy.sh"
    script.parent.mkdir()
    script.write_text("echo deployed-ok\n")
    monkeypatch.setattr(bridge, "refresh_dashboard", lambda force=False: None)
    out = bridge._handle_builtin(room, "!deploy", owner_msg("!deploy"))
    assert "**Deploy OK**" in out and "deployed-ok" in out


def test_status_preview_cli_runs_offline(tmp_path):
    import os
    import subprocess
    import sys

    root = Path(__file__).resolve().parent.parent
    env = dict(os.environ, DEVBRIDGE_STATE_DIR=str(tmp_path / "st"), PYTHONPATH=str(root),
               DEVBRIDGE_CONFIG_PATH=str(tmp_path / "missing-harness.toml"))
    env.pop("DISCORD_BOT_TOKEN", None)
    r = subprocess.run([sys.executable, "-m", "devbridge.bridge", "status-preview", "--offline"],
                       capture_output=True, text=True, env=env, cwd=root, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Board 1: SYSTEM STATUS" in r.stdout and "Board 2: AI QUOTA & LINEAR PACE" in r.stdout
    assert "limit 1950" in r.stdout and "NG" not in r.stdout


def test_reload_message_is_edited_to_reloaded_after_restart(bridge, monkeypatch):
    # Auto-reload announcement records message id in state and edits it on next startup.
    bridge._announce_reload(GLOBAL_CH)
    assert bridge.discord.sent[-1] == (GLOBAL_CH, "-# Reloading devbridge...")
    pending = bridge.load_state()["pending_reloads"]
    assert len(pending) == 1
    mid = pending[0]["message_id"]

    # Manual !restart also records its notice and avoids duplicating once restart_requested is set.
    monkeypatch.setattr(BR, "_verify_devbridge_syntax", lambda: None)
    room = Room(cid=PROJ_B_CH, name="#main", is_thread=False)
    out = bridge._handle_builtin(room, "!restart", owner_msg("!restart"))
    assert out == ""
    assert bridge.restart_requested.is_set()
    assert bridge.discord.sent[-1] == (PROJ_B_CH, "-# Restarting devbridge...")
    # Second !restart while already scheduled does not post another message.
    before_count = len(bridge.discord.sent)
    assert bridge._handle_builtin(room, "!restart", owner_msg("!restart")) == ""
    assert len(bridge.discord.sent) == before_count

    # On new process boot, all pending reload notices are edited to Reloaded and cleared.
    edited = bridge._complete_pending_reloads()
    assert edited == 2
    assert bridge.discord.edited[0] == (GLOBAL_CH, mid, "-# Reloaded devbridge.")
    assert bridge.discord.edited[1][0] == PROJ_B_CH
    assert bridge.discord.edited[1][2] == "-# Reloaded devbridge."
    assert bridge.load_state()["pending_reloads"] == []
    assert bridge._complete_pending_reloads() == 0
