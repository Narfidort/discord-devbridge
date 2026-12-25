"""Quota board (#status Board 2): ISO parsing, OAuth cache, linear pace, layout limits."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from devbridge import agy_runner, quota_board as QB
from devbridge.common import display_width
from devbridge.quota_guard import Thresholds

NOW = datetime(2026, 12, 25, 4, 0, tzinfo=timezone.utc).timestamp()  # 13:00 JST


def test_parse_iso_epoch_variants():
    ref = datetime(2026, 12, 25, 8, 0, tzinfo=timezone.utc).timestamp()
    assert QB.parse_iso_epoch("2026-12-25T08:00:00Z") == ref
    assert QB.parse_iso_epoch("2026-12-25T08:00:00+00:00") == ref
    assert QB.parse_iso_epoch("2026-12-25T17:00:00+09:00") == ref
    assert abs(QB.parse_iso_epoch("2026-12-25T08:00:00.123456+00:00") - ref - 0.123456) < 1e-6
    assert QB.parse_iso_epoch("2026-12-25T08:00:00.123456789Z") is not None  # nanoseconds
    assert QB.parse_iso_epoch("2026-12-25T08:00:00") == ref  # naive = UTC
    for bad in (None, "", "garbage", 123):
        assert QB.parse_iso_epoch(bad) is None


def test_agy_runner_iso_bug_fixed():
    # The old strptime parser returned None for "+00:00" (=> resets_epoch=null)
    assert agy_runner._parse_iso_epoch("2026-12-25T08:00:00.5+00:00") is not None


def test_extract_claude_windows():
    raw = {"five_hour": {"utilization": 28.0, "resets_at": "2026-12-25T08:00:00.000000+00:00"},
           "seven_day": {"utilization": 13.0, "resets_at": None}, "other": {}}
    w = QB.extract_claude_windows(raw)
    assert w["five_hour"]["resets_epoch"] is not None and w["five_hour"]["remaining_percentage"] == 72.0
    assert w["seven_day"]["resets_epoch"] is None


def test_fetch_claude_usage_live_cache_and_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(QB, "_read_oauth", lambda d: ("tok-xyz", NOW + 3600))
    calls = []

    def fake_get(token):
        calls.append(token)
        return {"five_hour": {"utilization": 40, "resets_at": "2026-12-25T06:00:00+00:00"},
                "seven_day": {"utilization": 20, "resets_at": "2026-12-28T00:00:00+00:00"}}

    rec = QB.fetch_claude_usage("max", now=NOW, state_dir=tmp_path, http_get=fake_get)
    assert rec["source"] == "oauth_live" and rec["five_hour"]["resets_epoch"] is not None
    cache = json.loads((tmp_path / "usage-claude-max.json").read_text())
    assert cache["schema"] == QB.CACHE_SCHEMA and "tok-xyz" not in json.dumps(cache)
    # within max_age -> served from cache, no network
    QB.fetch_claude_usage("max", now=NOW + 60, state_dir=tmp_path, http_get=fake_get)
    assert len(calls) == 1

    # network failure -> cached value, flagged by token_expired when token is gone
    monkeypatch.setattr(QB, "_read_oauth", lambda d: (None, 0.0))
    rec = QB.fetch_claude_usage("max", now=NOW + 7200, state_dir=tmp_path, http_get=fake_get)
    assert rec["token_expired"] is True and rec["five_hour"]["used_percentage"] == 40.0
    assert len(calls) == 1
    # no cache + no token -> unavailable
    rec = QB.fetch_claude_usage("pro", now=NOW, state_dir=tmp_path, allow_network=False)
    assert rec["source"] == "unavailable"


def test_legacy_null_epoch_cache_is_refetched(tmp_path, monkeypatch):
    (tmp_path / "usage-claude-pro.json").write_text(json.dumps({
        "updated": "12/25 12:44", "captured_at": NOW - 10,
        "five_hour": {"used_percentage": 28.0, "resets_epoch": None},
    }))
    monkeypatch.setattr(QB, "_read_oauth", lambda d: ("t", NOW + 3600))
    rec = QB.fetch_claude_usage("pro", now=NOW, state_dir=tmp_path,
                                http_get=lambda t: {"five_hour": {"utilization": 30, "resets_at": "2026-12-25T06:00:00Z"}})
    assert rec["source"] == "oauth_live" and rec["five_hour"]["resets_epoch"]


def test_compute_window_metrics():
    w = {"used_percentage": 50.0, "resets_epoch": NOW + 2.5 * 3600}
    m = QB.compute_window_metrics(w, "five_hour", now=NOW)
    assert round(m["target_used_pct"], 1) == 42.5 and m["pace_tag"] == "線形OK"
    assert m["reset_label"] == "↻15:30"
    m = QB.compute_window_metrics({"used_percentage": 90, "resets_epoch": NOW + 3600}, "five_hour", now=NOW)
    assert m["pace_tag"] == "GUARD"
    m = QB.compute_window_metrics({"used_percentage": 5, "resets_epoch": NOW + 3 * 86400}, "seven_day", now=NOW)
    assert m["pace_tag"] == "余剰" and m["reset_label"].startswith("↻12/28")
    assert QB.compute_window_metrics({"used_percentage": 80, "resets_epoch": NOW - 1}, "five_hour", now=NOW)["left_pct"] == 100.0
    assert QB.compute_window_metrics({"used_percentage": 10}, "five_hour", now=NOW, stale=True)["reset_label"] == "stale"
    assert QB.compute_window_metrics(None, "five_hour", now=NOW)["left_pct"] is None


def test_worker_status_never_reads_secret_values(tmp_path):
    (tmp_path / "secrets.env").write_text("OPENCODE_API_KEY=sk-secret\nANTHROPIC_API_KEY=\n")
    (tmp_path / "state.json").write_text(json.dumps({"backends": {
        "opencode-go": {"calls": 98, "cooldown_until": NOW + 600},
        "claude-max": {"calls": 984, "last_used": NOW - 60}}}))
    rows = {r["name"]: r for r in QB.worker_status(NOW, tmp_path)}
    assert rows["opencode-go"]["state"] == "cool 10m"
    assert rows["claude-api"]["state"] == "未設定"
    assert rows["claude-max"]["calls"] == 984
    assert "sk-secret" not in json.dumps(rows)


def _seed_state(sd):
    sd.mkdir(parents=True, exist_ok=True)
    (sd / "usage-neon.json").write_text(json.dumps({
        "updated": "12/25 12:49", "captured_at": NOW - 600,
        "five_hour": {"remaining_percentage": 84.1, "used_percentage": 15.9, "resets": "2026-12-25T08:07:43Z"},
        "seven_day": {"remaining_percentage": 95.3, "used_percentage": 4.7, "resets": "2026-12-28T11:13:49Z"},
    }))
    (sd / "usage-claude-max.json").write_text(json.dumps({
        "schema": 2, "updated": "12/25 12:46", "captured_at": NOW - 300,
        "five_hour": {"used_percentage": 28.0, "resets_at": "2026-12-25T06:00:00+00:00"},
        "seven_day": {"used_percentage": 70.0, "resets_at": "2026-12-28T00:00:00+00:00"},
    }))


def test_build_quota_board_layout_limits(tmp_path):
    sd = tmp_path / "state"
    _seed_state(sd)
    board = QB.build_quota_board(now=NOW, allow_network=False, thresholds=Thresholds(), neon_mode="通常",
                                 state_dir=sd, worker_cfg_dir=tmp_path / "nope")
    assert board.startswith("## AI QUOTA & LINEAR PACE")
    assert "Neon5h" in board and "Max 1w" in board and "Pro 5h" in board
    assert "↻17:07" in board  # Neon 5h reset in JST
    assert "USED/TGT" in board and "opencode-go" in board and "claude-api" in board
    assert "省エネ 5h<10%" in board and "Neon: **通常**" in board
    assert "Max 1w: **先行** 70%消化" in board  # 70% used vs ~49% target
    assert "Pro: 取得不可" in board
    assert len(board) <= 1950
    assert max(display_width(ln) for ln in board.splitlines()) <= 48
    assert board.count("```") % 2 == 0
    assert "####" not in board


def test_clip_board_closes_fences():
    text = "## T\n```text\n" + "\n".join("x" * 40 for _ in range(100)) + "\n```\nfooter"
    out = QB.clip_board(text, limit=500)
    assert len(out) <= 500 and out.count("```") % 2 == 0 and out.endswith("…(省略)")
    assert QB.clip_board("short") == "short"


def test_fit_cols():
    assert QB.fit_cols("a" * 10) == "a" * 10
    out = QB.fit_cols("あ" * 40)
    assert display_width(out) <= 48 and out.endswith("…")
