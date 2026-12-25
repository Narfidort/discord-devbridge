"""Deterministic verification gate: sequential commands, failures, timeout, masking, feedback."""
from __future__ import annotations

import sys
import time

import pytest

from devbridge import audit as AU
from devbridge import verifier as V

PY = sys.executable


def test_all_pass(tmp_path):
    r = V.run_verification(tmp_path, ["true", [PY, "-c", "print('ok')"]], timeout_sec=30)
    assert r.passed and r.exit_code == 0 and r.failed_command is None
    assert r.commands_run == ["true", f"{PY} -c 'print('\"'\"'ok'\"'\"')'"]
    assert "ok" in r.output_excerpt
    assert r.duration_sec >= 0 and r.timestamp > 0 and r.cwd == str(tmp_path)
    assert r.failures == [] and r.skipped == []


def test_stops_on_first_failure(tmp_path):
    r = V.run_verification(tmp_path, ["echo first", "echo boom >&2; exit 3", "echo never"], timeout_sec=30)
    assert not r.passed
    assert r.failed_command == "echo boom >&2; exit 3" and r.exit_code == 3
    assert r.commands_run == ["echo first", "echo boom >&2; exit 3"]
    assert r.skipped == ["echo never"]
    assert "boom" in r.output_excerpt  # stderr captured


def test_collect_all_failures(tmp_path):
    r = V.run_verification(tmp_path, ["echo e1; exit 1", "true", "echo e2; exit 2"], timeout_sec=30,
                           stop_on_first_failure=False)
    assert not r.passed and len(r.commands_run) == 3
    assert [f.exit_code for f in r.failures] == [1, 2]
    assert r.failed_command == "echo e1; exit 1" and r.exit_code == 1
    assert "e1" in r.output_excerpt and "e2" in r.output_excerpt


def test_total_timeout_kills_process_group(tmp_path):
    marker = tmp_path / "child-survived"
    t0 = time.monotonic()
    # the background grandchild must be killed together with the shell
    r = V.run_verification(tmp_path, [f"(sleep 3; touch {marker}) & sleep 30", "echo never"], timeout_sec=1)
    assert time.monotonic() - t0 < 10
    assert not r.passed and r.timed_out and r.exit_code == V.TIMEOUT_EXIT
    assert "timeout" in r.output_excerpt and r.skipped == ["echo never"]
    time.sleep(3.5)
    assert not marker.exists()


def test_budget_shared_across_commands(tmp_path):
    r = V.run_verification(tmp_path, ["sleep 0.6", "sleep 0.6", "sleep 5"], timeout_sec=1.5)
    assert not r.passed and r.timed_out
    assert r.failed_command in ("sleep 0.6", "sleep 5")


def test_output_is_trimmed_and_masked(tmp_path):
    script = "import sys; print('API_KEY=supersecretvalue'); print('x'*20000); print('\\x1b[31mFAILED tail line\\x1b[0m'); sys.exit(1)"
    r = V.run_verification(tmp_path, [[PY, "-c", script]], timeout_sec=30, max_excerpt=1500)
    assert not r.passed
    assert "supersecretvalue" not in r.output_excerpt and "API_KEY=***" in r.output_excerpt
    assert len(r.output_excerpt) <= 1600 and "省略" in r.output_excerpt
    assert "FAILED tail line" in r.output_excerpt and "\x1b[" not in r.output_excerpt


def test_deterministic_env_and_secret_stripping(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "leak-me")
    monkeypatch.setenv("DEVBRIDGE_CHANNEL_ID", "123")
    r = V.run_verification(tmp_path, ['echo "ci=$CI hs=$PYTHONHASHSEED tok=${DISCORD_BOT_TOKEN:-none} ch=${DEVBRIDGE_CHANNEL_ID:-none} x=$EXTRA"'],
                           env={"EXTRA": "1"}, timeout_sec=30)
    assert r.passed
    assert "ci=1 hs=0 tok=none ch=none x=1" in r.output_excerpt


def test_missing_cwd_and_missing_binary(tmp_path):
    r = V.run_verification(tmp_path / "nope", ["true"], timeout_sec=5)
    assert not r.passed and "cwd not found" in r.output_excerpt and r.failed_command == "true"
    r = V.run_verification(tmp_path, [["definitely-not-a-binary-xyz"]], timeout_sec=5)
    assert not r.passed and r.exit_code == V.NOT_FOUND_EXIT
    r = V.run_verification(tmp_path, ["definitely-not-a-binary-xyz"], timeout_sec=5)
    assert not r.passed and r.exit_code == 127


def test_no_commands_is_a_pass(tmp_path):
    r = V.run_verification(tmp_path, [], timeout_sec=5)
    assert r.passed and r.commands_run == [] and "未設定" in r.output_excerpt
    assert V.run_verification(tmp_path, ["  ", []], timeout_sec=5).commands_run == []


def test_feedback_on_failure(tmp_path):
    r = V.run_verification(tmp_path, ["echo 'AssertionError: 1 != 2'; exit 1", "echo next"], timeout_sec=30)
    fb = V.format_verification_feedback(r, attempt=2, max_attempts=3)
    assert "[verification FAIL (2/3)]" in fb.agent_prompt
    assert "AssertionError: 1 != 2" in fb.agent_prompt and "exit 1" in fb.agent_prompt
    assert "未実行: `echo next`" in fb.agent_prompt and "skip" in fb.agent_prompt
    assert fb.discord_summary.startswith("**検証 FAIL** (2/3) · exit 1")
    assert "AssertionError" in fb.discord_summary and "差し戻し" in fb.discord_summary
    for bad in ("####", "\n---", "| "):
        assert bad not in fb.discord_summary
    assert all(AU.display_width(ln) <= 48 for ln in fb.discord_summary.splitlines())


def test_feedback_on_pass_and_timeout(tmp_path):
    fb = V.format_verification_feedback(V.run_verification(tmp_path, ["true"], timeout_sec=5))
    assert "PASS" in fb.agent_prompt and fb.discord_summary.startswith("**検証 PASS**")
    r = V.run_verification(tmp_path, ["sleep 10"], timeout_sec=0.5)
    fb = V.format_verification_feedback(r)
    assert "タイムアウト" in fb.agent_prompt and "タイムアウト" in fb.discord_summary


def test_code_fence_in_output_cannot_break_feedback(tmp_path):
    r = V.run_verification(tmp_path, ["echo '```'; echo injected; exit 1"], timeout_sec=5)
    fb = V.format_verification_feedback(r)
    assert fb.agent_prompt.count("```") == 2


def test_audit_verification(tmp_path, audit_file):
    V.audit_verification(V.run_verification(tmp_path, ["true"], timeout_sec=5), domain="proj-a", channel_id="1")
    V.audit_verification(V.run_verification(tmp_path, ["exit 4"], timeout_sec=5), domain="proj-a")
    evs = AU.query_audit(event_type="verification", since_ts=0)
    assert [e["decision"] for e in evs] == ["pass", "fail"]
    assert "exit 4" in evs[1]["reason"]
    s = AU.summarize_audit(24)
    assert s["verification_pass_rate"] == pytest.approx(0.5)


@pytest.mark.parametrize("text,limit", [("short", 100), ("a" * 10000, 500)])
def test_trim_output(text, limit):
    out = V.trim_output(text, limit)
    assert len(out) <= limit + 40
