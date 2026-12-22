"""Unit tests for devbridge core logic (chunking, stream parsing, attachments, commands, prompts)."""
from __future__ import annotations

import time
from pathlib import Path

from devbridge.agy_runner import Progress, format_usage_bars, parse_stream_event, render_bar, summarize_tool
from devbridge.bridge import (
    DevBridge,
    PromptConfig,
    Room,
    build_fallback_preamble,
    build_system_preamble,
    extract_attachments,
    parse_branch_command,
    sanitize_discord_markdown,
)
from devbridge.discord_api import chunk_message

BASE_ENV = {
    "DISCORD_BOT_TOKEN": "dummy",
    "DISCORD_GUILD_ID": "1",
    "DISCORD_DEV_CHANNEL_ID": "2",
    "DISCORD_OWNER_ID": "99999",
}


def test_chunk_message_short():
    assert chunk_message("hello world") == ["hello world"]


def test_chunk_message_preserves_code_fence():
    code = "```python\n" + "\n".join(f"x_{i} = {i}" for i in range(250)) + "\n```"
    chunks = chunk_message(code, limit=400)
    assert len(chunks) > 1
    for c in chunks:
        assert len(c) <= 410
        assert c.count("```") % 2 == 0


def test_parse_stream_events():
    prog = Progress(timeout_min=10)
    state = {"conversation_id": None, "chunks": [], "result": None}

    parse_stream_event({"event": "init", "conversation_id": "conv-123"}, prog, state)
    parse_stream_event(
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "conv-123",
                "step_type": "tool",
                "state": "ACTIVE",
                "tool_name": "run_command",
                "tool_info": {"parameters": {"CommandLine": "pytest -q"}},
            },
        },
        prog,
        state,
    )
    parse_stream_event(
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "conv-123",
                "step_type": "agent_response",
                "state": "DONE",
                "text_delta": "テスト成功しました",
            },
        },
        prog,
        state,
    )
    parse_stream_event(
        {
            "event": "result",
            "result": {
                "conversation_id": "conv-123",
                "status": "SUCCESS",
                "response": "テスト成功しました",
                "duration_seconds": 3.2,
                "num_turns": 2,
            },
        },
        prog,
        state,
    )

    assert state["conversation_id"] == "conv-123"
    assert prog.tools == 1
    assert "コマンド実行: pytest -q" in summarize_tool("run_command", {"CommandLine": "pytest -q"})
    assert state["result"]["response"] == "テスト成功しました"


def test_extract_attachments_blocks_env_and_traversal():
    text = "結果です\n[ATTACH: README.md]\n[ATTACH: .env]\n[ATTACH: ../../etc/passwd]"
    cleaned, files = extract_attachments(text)
    assert cleaned == "結果です"
    assert [f.name for f in files] == ["README.md"]


def test_extract_attachments_respects_base_dir(tmp_path):
    (tmp_path / "out").mkdir()
    chart = tmp_path / "out" / "chart.png"
    chart.write_bytes(b"\x89PNG")
    cleaned, files = extract_attachments(f"グラフ\n[ATTACH: out/chart.png]\n[ATTACH: {Path.home()}/x]", base_dir=tmp_path)
    assert cleaned == "グラフ"
    assert files == [chart.resolve()]


def test_owner_authorization():
    bridge = DevBridge(dict(BASE_ENV))
    try:
        assert bridge._is_owner({"author": {"id": "99999", "bot": False}}) is True
        assert bridge._is_owner({"author": {"id": "99999", "bot": True}}) is False
        assert bridge._is_owner({"author": {"id": "12345", "bot": False}}) is False
    finally:
        bridge.discord.close()


def test_missing_required_env_raises():
    import pytest

    with pytest.raises(RuntimeError):
        DevBridge({"DISCORD_BOT_TOKEN": "dummy"})


def test_env_driven_workspace_and_rooms(tmp_path):
    env = dict(
        BASE_ENV,
        DEVBRIDGE_DEFAULT_PROJECT="my-app",
        DEVBRIDGE_WORKSPACE_ROOT=str(tmp_path / "ws"),
        DEVBRIDGE_GLOBAL_ROOT=str(tmp_path / "global"),
        DEVBRIDGE_PROJECTS_DIR=str(tmp_path / "projects"),
        DEVBRIDGE_SERVER_LABEL="build-box",
    )
    bridge = DevBridge(env)
    try:
        bridge.layout = {"channels": {"sandbox": "3", "global": "4"}}
        bridge.load_projects = lambda: {"5": {"name": "api", "cwd": str(tmp_path / "api")}}  # type: ignore[method-assign]
        rooms = {r.cid: r for r in bridge._base_channels()}
        assert rooms["2"].kind == "default" and rooms["2"].project_name == "my-app"
        assert rooms["2"].cwd == tmp_path / "ws"
        assert rooms["3"].kind == "default" and rooms["3"].cwd == tmp_path / "ws"
        assert rooms["4"].kind == "global" and rooms["4"].cwd == tmp_path / "global"
        assert rooms["5"].kind == "project" and rooms["5"].project_name == "api"
        assert bridge.projects_dir == tmp_path / "projects"
        assert bridge.prompt_cfg.server_label == "build-box"
    finally:
        bridge.discord.close()


def test_system_preamble_templates():
    cfg = PromptConfig(server_label="build-box", safety_rules="本番 DB に触れないこと。")
    default_room = Room(cid="1", name="#main", is_thread=False, cwd=Path("/srv/app"), kind="default", project_name="my-app")
    text = build_system_preamble(default_room, cfg)
    assert "`my-app`" in text and "`build-box`" in text and "本番 DB に触れないこと。" in text
    assert "bg-task run" in text and "[ATTACH:" in text

    global_room = Room(cid="2", name="#global", is_thread=False, cwd=Path("/tmp"), kind="global", project_name="global")
    assert "`build-box` 上の汎用開発" in build_system_preamble(global_room, cfg)

    proj_room = Room(cid="3", name="#api", is_thread=False, cwd=Path("/tmp/api"), kind="project", project_name="api")
    proj = build_system_preamble(proj_room, cfg)
    assert "プロジェクト `api`" in proj and "本番 DB に触れないこと。" in proj

    fb = build_fallback_preamble(default_room, cfg)
    assert "Claude Code / agy の代行" in fb and "利用枠が尽きている" in fb


def test_prompt_config_from_env_defaults():
    cfg = PromptConfig.from_env({})
    assert cfg.server_label  # falls back to hostname
    assert "`.env`" in cfg.safety_rules
    assert cfg.deploy_hint == ""
    assert PromptConfig.from_env({"DEVBRIDGE_DEPLOY_CMD": "make deploy"}).deploy_hint


def test_deploy_disabled_without_command():
    bridge = DevBridge(dict(BASE_ENV))
    try:
        room = Room(cid="2", name="#main", is_thread=False)
        assert "DEVBRIDGE_DEPLOY_CMD" in (bridge._handle_builtin(room, "!deploy") or "")
        assert "!b <name>" in (bridge._handle_builtin(room, "!help") or "")
        assert bridge._handle_builtin(room, "ふつうの会話") is None
    finally:
        bridge.discord.close()


def test_parse_branch_command():
    assert parse_branch_command("!b api疎通 gRPCのテスト作って") == ("api疎通", "gRPCのテスト作って")
    assert parse_branch_command("!branch グラフ設計") == ("グラフ設計", "")
    assert parse_branch_command("!b 既存名 続きをやる") == ("既存名", "続きをやる")
    assert parse_branch_command("通常の会話") is None
    assert parse_branch_command("!b") is None


def test_usage_bars_format():
    assert render_bar(100, 10) == "██████████"
    assert render_bar(50, 10) == "█████░░░░░"
    assert render_bar(0, 10) == "░░░░░░░░░░"

    now = 1_700_000_000.0
    sample = {
        "updated": "12/16 10:55",
        "captured_at": now,
        "five_hour": {"remaining_percentage": 80.0, "resets_epoch": now + 3600},
        "seven_day": {"remaining_percentage": 95.0, "resets_epoch": now + 5 * 86400},
    }
    rendered = format_usage_bars(sample, width=10, now_ts=now)
    assert "agy 5h ████████░░  80%" in rendered
    assert "agy 1w ██████████  95%" in rendered
    assert "Quota · 12/16 10:55" in rendered


def test_sanitize_discord_markdown_strips_file_and_ftp_links():
    raw = (
        "- [src/auth.py](file:///home/user/app/src/auth.py) を更新\n"
        "- [`src/main.py`](file:///home/user/app/src/main.py#L10-L20)\n"
        "- [archive](ftp://example.com/a.zip)\n"
        "- [Docs](https://example.com/docs)\n"
        "```md\n[keep](file:///inside/codeblock)\n```"
    )
    out = sanitize_discord_markdown(raw)
    assert "- `src/auth.py` を更新" in out
    assert "- `src/main.py`" in out
    assert "- `archive`" in out
    assert "[Docs](https://example.com/docs)" in out
    assert "[keep](file:///inside/codeblock)" in out


def test_intermediate_stream_emission():
    prog = Progress(timeout_min=10)
    state = {"conversation_id": None, "chunks": [], "result": None}
    emitted: list[str] = []

    parse_stream_event(
        {
            "event": "step_update",
            "step_update": {"step_type": "agent_response", "state": "DONE", "text_delta": "1/3 が完了しました"},
        },
        prog,
        state,
        on_intermediate=emitted.append,
    )
    assert emitted == []  # not emitted until the next tool starts

    parse_stream_event(
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "state": "ACTIVE",
                "tool_name": "run_command",
                "tool_info": {"parameters": {"CommandLine": "echo next"}},
            },
        },
        prog,
        state,
        on_intermediate=emitted.append,
    )
    assert emitted == ["1/3 が完了しました"]
    assert prog.snapshot()["recent_tools"] == ["コマンド実行: echo next"]


def _isolate_bg_jobs(monkeypatch, tmp_path):
    from devbridge import bg_jobs

    monkeypatch.setattr(bg_jobs, "BG_JOBS_FILE", tmp_path / "bg_jobs.json")
    monkeypatch.setattr(bg_jobs, "BG_LOCK_FILE", tmp_path / "bg_jobs.lock")
    monkeypatch.setattr(bg_jobs, "BG_LOGS_DIR", tmp_path / "bg_logs")
    return bg_jobs


def _wait_done(bg_jobs, channel_id: str) -> None:
    deadline = time.time() + 15.0
    while time.time() < deadline:
        jobs = bg_jobs.list_jobs(channel_id=channel_id)
        if jobs and jobs[0]["status"] in ("done", "failed"):
            return
        time.sleep(0.15)


def test_bg_jobs_lifecycle_and_context_injection(tmp_path, monkeypatch):
    bg_jobs = _isolate_bg_jobs(monkeypatch, tmp_path)
    job = bg_jobs.start_job(
        channel_id="chan-test-1",
        title="smoke echo",
        command=["python3", "-c", "print('hello from bg job')"],
        cwd=tmp_path,
        channel_name="#test",
        notify=False,
    )
    assert job["id"].startswith("bg-")
    _wait_done(bg_jobs, "chan-test-1")

    ctx1 = bg_jobs.consume_bg_context("chan-test-1")
    assert "smoke echo" in ctx1
    assert "hello from bg job" in ctx1
    assert bg_jobs.consume_bg_context("chan-test-1") == ""  # not re-injected


def test_bg_jobs_claim_unnotified_and_formatting(tmp_path, monkeypatch):
    bg_jobs = _isolate_bg_jobs(monkeypatch, tmp_path)
    job = bg_jobs.start_job(
        channel_id="chan-notify-1",
        title="ビルド確認",
        command=["python3", "-c", "print('build ok\\nwarnings: 0')"],
        cwd=tmp_path,
        channel_name="#global",
        notify=True,
    )
    _wait_done(bg_jobs, "chan-notify-1")

    claimed = bg_jobs.claim_unnotified_jobs("chan-notify-1")
    assert len(claimed) == 1
    assert claimed[0]["id"] == job["id"]
    assert bg_jobs.claim_unnotified_jobs("chan-notify-1") == []
    assert bg_jobs.consume_bg_context("chan-notify-1") == ""

    prompt = bg_jobs.format_bg_completion_prompt(claimed)
    assert "ビルド確認" in prompt
    assert "build ok" in prompt
    assert "# job_id:" not in prompt

    assert bg_jobs.format_plain_completion(claimed[0]).startswith("「ビルド確認」が完了しました")
    failed_plain = bg_jobs.format_plain_completion(
        {"title": "テスト", "status": "failed", "exit_code": 2, "started_at": 100.0, "finished_at": 105.0}
    )
    assert failed_plain == "「テスト」がエラーで終了しました（exit=2, 5s）。"


def test_bg_worker_command_is_configurable(monkeypatch):
    from devbridge import bg_jobs

    assert bg_jobs.worker_command("auto", "/w", "fix tests", base_cmd="my-worker --quiet") == [
        "my-worker", "--quiet", "--backend", "auto", "--cwd", "/w", "fix tests",
    ]
    monkeypatch.setenv("DEVBRIDGE_BG_WORKER_CMD", "/opt/bin/ai-worker")
    assert bg_jobs.worker_command("auto", "/w", "p")[0] == "/opt/bin/ai-worker"
