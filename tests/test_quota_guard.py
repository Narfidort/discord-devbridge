"""Tests for the quota guard (modes, rotation, 429 parsing, backends) and the agy PreToolUse hook."""
from __future__ import annotations

from pathlib import Path

from devbridge.agy_hook import decide
from devbridge.quota_guard import (
    GEMINI_GROUP,
    THIRD_PARTY_GROUP,
    Thresholds,
    decide_mode,
    downgrade_model,
    is_quota_error,
    parse_claude_backends,
    parse_resets_in,
    quota_group_for_model,
    rotation_reason,
    usage_delta,
)

NOW = 1_800_000_000.0


def _usage(r5: float, r1w: float, group: str = GEMINI_GROUP, reset5: float | None = None) -> dict:
    five = {"remaining_percentage": r5}
    if reset5 is not None:
        five["resets_epoch"] = reset5
    return {"groups": {group: {"5h": five, "weekly": {"remaining_percentage": r1w}}}}


def test_decide_mode_thresholds():
    th = Thresholds()
    assert decide_mode(_usage(50, 50), GEMINI_GROUP, th, now=NOW) == "normal"
    assert decide_mode(_usage(9.5, 50), GEMINI_GROUP, th, now=NOW) == "eco"
    assert decide_mode(_usage(80, 2.5), GEMINI_GROUP, th, now=NOW) == "eco"
    assert decide_mode(_usage(0.7, 50), GEMINI_GROUP, th, now=NOW) == "exhausted"
    assert decide_mode(_usage(50, 50), GEMINI_GROUP, th, exhausted_until=NOW + 60, now=NOW) == "exhausted"
    assert decide_mode(_usage(50, 50), GEMINI_GROUP, th, exhausted_until=NOW - 60, now=NOW) == "normal"
    # Window already reset -> treated as full
    assert decide_mode(_usage(0.0, 50, reset5=NOW - 1), GEMINI_GROUP, th, now=NOW) == "normal"
    # Unknown usage never blocks
    assert decide_mode(None, GEMINI_GROUP, th, now=NOW) == "normal"


def test_thresholds_from_env():
    th = Thresholds.from_env({"DEVBRIDGE_ECO_5H_PCT": "25", "DEVBRIDGE_ROTATE_TURNS": "7"})
    assert th.eco_5h == 25.0 and th.rotate_turns == 7
    assert th.eco_1w == 3.0  # default kept


def test_quota_group_and_downgrade():
    assert quota_group_for_model("gemini-4-neon-high") == GEMINI_GROUP
    assert quota_group_for_model("claude-sonnet-5-5-high") == THIRD_PARTY_GROUP
    assert downgrade_model("gemini-4-neon-high") == "gemini-4-neon-medium"
    assert downgrade_model("gemini-4-neon-xhigh") == "gemini-4-neon-medium"
    assert downgrade_model("gemini-4-neon-low") == "gemini-4-neon-low"


def test_parse_quota_errors():
    err = (
        'AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429): 5-hour third-party usage limit reached. '
        'Resets in 4h13m26s."}'
    )
    assert is_quota_error(err)
    assert parse_resets_in(err) == 4 * 3600 + 13 * 60 + 26
    assert parse_resets_in("Individual quota reached. Resets in 54m56s.") == 54 * 60 + 56
    assert parse_resets_in("no hint here") is None
    assert not is_quota_error("agy 実行でエラー: unknown model")


def test_usage_delta_and_rotation():
    prev = {"input_tokens": 944818, "cache_read_tokens": 100}
    cur = {"input_tokens": 1160175, "cache_read_tokens": 9771}
    d = usage_delta(cur, prev)
    assert d["input_tokens"] == 215357 and d["cache_read_tokens"] == 9671

    th = Thresholds(rotate_tokens=400_000, rotate_turns=20)
    small = {"family": "gemini", "turns": 3, "last_call": {"input_tokens": 10_000, "cache_read_tokens": 200_000}}
    assert rotation_reason(small, "gemini-4-neon-high", th) is None
    big = dict(small, last_call={"input_tokens": 50_000, "cache_read_tokens": 900_000})
    assert "tokens" in (rotation_reason(big, "gemini-4-neon-high", th) or "")
    assert rotation_reason(dict(small, turns=20), "gemini-4-neon-high", th)
    assert rotation_reason(small, "claude-sonnet-5-5-high", th) == "モデル系統の切り替え"
    assert rotation_reason(None, "gemini-4-neon-high", th) is None


def test_parse_claude_backends():
    default = parse_claude_backends("")
    assert default == [("claude", "Claude", Path.home() / ".claude", "usage-claude.json")]

    parsed = parse_claude_backends("primary=~/.claude-a:Claude A, secondary=/opt/claude-b")
    assert [b[0] for b in parsed] == ["primary", "secondary"]
    assert parsed[0][1] == "Claude A" and parsed[0][2] == Path.home() / ".claude-a"
    assert parsed[1][1] == "secondary" and parsed[1][2] == Path("/opt/claude-b")
    assert parsed[1][3] == "usage-secondary.json"

    win = parse_claude_backends("w=C:/claude-w:Win")
    assert str(win[0][2]).startswith("C:") and win[0][1] == "Win"


def test_hook_blocks_subagents_always():
    assert decide("invoke_subagent", {}, "normal")[0] == "deny"
    assert decide("run_command", {"CommandLine": "npm test"}, "normal")[0] == "allow"
    assert decide("edit_file", {}, "normal")[0] == "allow"


def test_hook_eco_reply_only():
    assert decide("view_file", {}, "eco")[0] == "allow"
    assert decide("edit_file", {}, "eco")[0] == "deny"
    assert decide("run_command", {"CommandLine": "touch /tmp/x"}, "eco")[0] == "deny"
    assert decide("run_command", {"CommandLine": "git status --short"}, "eco")[0] == "allow"
    assert decide("run_command", {"CommandLine": "git status; rm -rf /"}, "eco")[0] == "deny"
    ok = decide("run_command", {"CommandLine": 'bg-task run --title "x" --worker auto --prompt "fix tests"'}, "eco")
    assert ok[0] == "allow"
    assert decide("edit_file", {}, "exhausted")[0] == "deny"


def test_hook_main_ignores_non_devbridge_runs(monkeypatch, capsys):
    import io

    from devbridge import agy_hook

    monkeypatch.delenv("DEVBRIDGE_CHANNEL_ID", raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO('{"toolCall": {"name": "invoke_subagent"}}'))
    assert agy_hook.main() == 0
    assert capsys.readouterr().out.strip() == "{}"


def test_hook_main_denies_subagent_for_devbridge(monkeypatch, capsys, tmp_path):
    import io
    import json

    from devbridge import agy_hook

    monkeypatch.setenv("DEVBRIDGE_CHANNEL_ID", "123")
    monkeypatch.setattr(agy_hook, "HOOK_LOG", tmp_path / "hook.log")
    monkeypatch.setattr(agy_hook, "STATE_DIR", tmp_path)
    monkeypatch.setattr(agy_hook, "MODE_FILE", tmp_path / "agy-mode.json")
    monkeypatch.setattr("sys.stdin", io.StringIO('{"toolCall": {"name": "invoke_subagent", "args": {}}}'))
    assert agy_hook.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "deny"
    assert (tmp_path / "hook.log").exists()
