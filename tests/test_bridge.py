"""Unit tests for devbridge core logic (chunking, stream parsing, attachments, commands)."""
from __future__ import annotations

from devbridge.agy_runner import Progress, format_usage_bars, parse_stream_event, render_bar, summarize_tool
from devbridge.bridge import (
    DevBridge,
    extract_attachments,
    parse_branch_command,
    sanitize_discord_markdown,
)
from devbridge.discord_api import chunk_message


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

    parse_stream_event(
        {"event": "init", "conversation_id": "conv-123"},
        prog,
        state,
    )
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


def test_owner_authorization():
    bridge = DevBridge(
        {
            "DISCORD_BOT_TOKEN": "dummy",
            "DISCORD_GUILD_ID": "1",
            "DISCORD_DEV_CHANNEL_ID": "2",
            "DISCORD_OWNER_ID": "99999",
        }
    )
    try:
        assert bridge._is_owner({"author": {"id": "99999", "bot": False}}) is True
        assert bridge._is_owner({"author": {"id": "99999", "bot": True}}) is False
        assert bridge._is_owner({"author": {"id": "12345", "bot": False}}) is False
    finally:
        bridge.discord.close()


def test_parse_branch_command():
    assert parse_branch_command("!b api疎通 gRPCのテスト作って") == (
        "api疎通",
        "gRPCのテスト作って",
    )
    assert parse_branch_command("!branch グラフ設計") == ("グラフ設計", "")
    assert parse_branch_command("!b 🌿既存名 続きをやる") == ("🌿既存名", "続きをやる")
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
    assert "Neon 5h ████████░░  80%" in rendered
    assert "Neon 1w ██████████  95%" in rendered
    assert "Quota · 12/16 10:55" in rendered


def test_sanitize_discord_markdown_strips_file_and_ftp_links():
    raw = (
        "- [bot/auth.py](file:///C:/Users/dev/my-app/bot/auth.py) を更新\n"
        "- [`bot/main.py`](file:///C:/Users/dev/my-app/bot/main.py#L10-L20)\n"
        "- [archive](ftp://example.com/a.zip)\n"
        "- [GitHub](https://github.com/example/my-app)\n"
        "```md\n[keep](file:///inside/codeblock)\n```"
    )
    out = sanitize_discord_markdown(raw)
    assert "- `bot/auth.py` を更新" in out
    assert "- `bot/main.py`" in out
    assert "- `archive`" in out
    assert "[GitHub](https://github.com/example/my-app)" in out
    assert "[keep](file:///inside/codeblock)" in out


def test_intermediate_stream_emission():
    prog = Progress(timeout_min=10)
    state = {"conversation_id": None, "chunks": [], "result": None}
    emitted: list[str] = []

    parse_stream_event(
        {
            "event": "step_update",
            "step_update": {
                "step_type": "agent_response",
                "state": "DONE",
                "text_delta": "1/3 が完了しました",
            },
        },
        prog,
        state,
        on_intermediate=emitted.append,
    )
    # Not yet emitted before next tool starts
    assert emitted == []

    # Next tool starts -> guarantees prior response was intermediate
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


def test_bg_jobs_lifecycle_and_context_injection(tmp_path, monkeypatch):
    import time
    from devbridge import bg_jobs

    monkeypatch.setattr(bg_jobs, "BG_JOBS_FILE", tmp_path / "bg_jobs.json")
    monkeypatch.setattr(bg_jobs, "BG_LOCK_FILE", tmp_path / "bg_jobs.lock")
    monkeypatch.setattr(bg_jobs, "BG_LOGS_DIR", tmp_path / "bg_logs")

    job = bg_jobs.start_job(
        channel_id="chan-test-1",
        title="smoke echo",
        command=["python3", "-c", "print('hello from bg job')"],
        cwd=tmp_path,
        channel_name="#test",
        notify=False,
    )
    assert job["id"].startswith("bg-")

    # Wait briefly for detached worker to finish
    deadline = time.time() + 10.0
    while time.time() < deadline:
        jobs = bg_jobs.list_jobs(channel_id="chan-test-1")
        if jobs and jobs[0]["status"] == "done":
            break
        time.sleep(0.15)

    ctx1 = bg_jobs.consume_bg_context("chan-test-1")
    assert "smoke echo" in ctx1
    assert "hello from bg job" in ctx1
    # Second call should not re-inject already consumed finished job
    ctx2 = bg_jobs.consume_bg_context("chan-test-1")
    assert ctx2 == ""


def test_bg_jobs_claim_batch_ack_and_formatting(tmp_path, monkeypatch):
    import time
    from devbridge import bg_jobs

    monkeypatch.setattr(bg_jobs, "BG_JOBS_FILE", tmp_path / "bg_jobs.json")
    monkeypatch.setattr(bg_jobs, "BG_LOCK_FILE", tmp_path / "bg_jobs.lock")
    monkeypatch.setattr(bg_jobs, "BG_LOGS_DIR", tmp_path / "bg_logs")

    job = bg_jobs.start_job(
        channel_id="chan-notify-1",
        title="ビルド確認",
        command=["python3", "-c", "print('build ok\\nwarnings: 0')"],
        cwd=tmp_path,
        channel_name="#global",
        notify=True,
    )

    deadline = time.time() + 10.0
    while time.time() < deadline:
        jobs = bg_jobs.list_jobs(channel_id="chan-notify-1")
        if jobs and jobs[0]["status"] == "done":
            break
        time.sleep(0.15)

    batch = bg_jobs.claim_unnotified_batch("chan-notify-1")
    claimed = batch.get("chan-notify-1") or []
    assert [j["id"] for j in claimed] == [job["id"]]

    # leased: a second claim within the lease returns nothing; ack makes it final
    assert bg_jobs.claim_unnotified_batch("chan-notify-1") == {}
    assert bg_jobs.ack_notified([job["id"]]) == 1
    assert bg_jobs.claim_unnotified_batch("chan-notify-1", now=time.time() + 10_000) == {}
    assert bg_jobs.consume_bg_context("chan-notify-1") == ""

    prompt = bg_jobs.format_bg_completion_prompt(claimed)
    assert "ビルド確認" in prompt
    assert "build ok" in prompt
    assert "# job_id:" not in prompt

    plain = bg_jobs.format_plain_completion(claimed[0])
    assert plain.startswith("「ビルド確認」が完了しました")

    failed_plain = bg_jobs.format_plain_completion(
        {"title": "テスト", "status": "failed", "exit_code": 2, "started_at": 100.0, "finished_at": 105.0}
    )
    assert failed_plain == "「テスト」がエラーで終了しました（exit=2, 5s）。"
