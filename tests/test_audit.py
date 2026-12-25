"""Structured audit log: append, masking, query, summary, formatting."""
from __future__ import annotations

import json
import threading

import pytest

from devbridge import audit as AU

NOW = 1_800_000_000.0


@pytest.mark.parametrize("raw,leak", [
    ("DISCORD_BOT_TOKEN=abc123def456", "abc123def456"),
    ("export API_KEY='zzzsecretzzz'", "zzzsecretzzz"),
    ('{"password": "hunter2"}', "hunter2"),
    ("curl -H 'Authorization: Bearer abcdefghijklmnop'", "abcdefghijklmnop"),
    ("Authorization: Bot QWERTYUIOPASDFGHJKLZXCVB.Xyz123.abcdefghijklmnopqrstuvwxyz1", "QWERTYUIOP"),
    ("ai --api-key sk-ant-api03-abcdefghijklmnopqrstuvwxyz", "abcdefghijklmnopqrstuvwxyz"),
    ("git push https://user:ghp_abcdefghijklmnopqrstuvwxyz0123@github.com/x", "ghp_abcdefghij"),
    ("token ghp_abcdefghijklmnopqrstuvwxyz0123456789", "abcdefghijklmnopqrstuvwxyz0123456789"),
    ("aws AKIAABCDEFGHIJKLMNOP", "ABCDEFGHIJKLMNOP"),
    ("slack xoxb-1234567890-abcdefghij", "1234567890-abcdefghij"),
    ("-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----", "MIIEow"),
    ("jwt eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2QT4", "SflKxwRJSMeKKF2QT4"),
    ("--password=p4ss", "p4ss"),
])
def test_mask_secrets_strings(raw, leak):
    out = AU.mask_secrets(raw)
    assert leak not in out and AU.MASK in out


def test_mask_secrets_keeps_normal_text():
    for s in ("pytest -q tests/", "edit /srv/proj-a/x.py", "Discord bot devbridge-client started", "tokens used: 42"):
        assert AU.mask_secrets(s) == s


def test_mask_secrets_nested():
    out = AU.mask_secrets({"api_key": "x", "n": {"password": "y", "token_count": 3, "ok": "fine"},
                           "list": ["SECRET_TOKEN=q", "plain"]})
    assert out == {"api_key": "***", "n": {"password": "***", "token_count": 3, "ok": "fine"},
                   "list": ["SECRET_TOKEN=***", "plain"]}


def test_log_event_schema_and_masking(audit_file):
    ev = AU.log_event("access", domain="proj-a", channel_id=123, actor="#a", action="write_file",
                      target="/srv/proj-a/x", decision="deny", reason="PASSWORD=abc",
                      meta={"auth_token": "t0k3n", "n": 1}, now=NOW)
    assert set(ev) == set(AU.FIELDS)
    line = json.loads(audit_file.read_text().strip())
    assert line == ev
    assert line["channel_id"] == "123" and line["reason"] == "PASSWORD=***" and line["meta"]["auth_token"] == "***"
    assert "abc" not in audit_file.read_text() and "t0k3n" not in audit_file.read_text()


def test_long_fields_are_clipped(audit_file):
    ev = AU.log_event("access", target="x" * 5000, reason="y" * 5000, now=NOW)
    assert len(ev["target"]) == AU.MAX_FIELD and ev["target"].endswith("…")


def test_safe_log_event_never_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(AU, "AUDIT_FILE", tmp_path / "file-not-dir")
    (tmp_path / "file-not-dir").mkdir()  # a directory where the file should be -> OSError
    assert AU.safe_log_event("access", decision="allow") is None


def test_concurrent_appends_are_line_atomic(audit_file):
    def worker(i):
        for j in range(25):
            AU.log_event("access", domain=f"d{i}", decision="allow", reason="r" * 200, meta={"j": j})

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    lines = audit_file.read_text().splitlines()
    assert len(lines) == 200
    assert all(json.loads(ln)["event_type"] == "access" for ln in lines)


def test_rotation(audit_file, monkeypatch):
    monkeypatch.setattr(AU, "MAX_BYTES", 400)
    for i in range(10):
        AU.log_event("access", decision="allow", reason=f"event {i}", now=NOW + i)
    assert audit_file.with_name(audit_file.name + ".1").exists()
    # query spans the rotated file too (one generation is kept)
    current = len(audit_file.read_text().splitlines())
    evs = AU.query_audit(since_ts=0)
    assert len(evs) > current and evs[-1]["reason"] == "event 9"


def _seed(now=NOW):
    rows = [
        ("access", "proj-a", "allow", {}, -3600),
        ("access", "proj-a", "allow", {}, -3000),
        ("access", "proj-b", "deny", {}, -2000),
        ("access", "proj-b", "deny", {}, -1900),
        ("access", "proj-c", "deny", {}, -1800),
        ("access", "global", "warn", {}, -1700),
        ("approval", "proj-b", "grant", {}, -1600),
        ("approval", "proj-b", "consume", {}, -1500),
        ("approval", "proj-c", "deny", {}, -1400),
        ("verification", "proj-a", "pass", {}, -1300),
        ("verification", "proj-a", "pass", {}, -1200),
        ("verification", "proj-a", "fail", {}, -1100),
        ("loop", "proj-a", "transition", {"from": "plan", "to": "implement"}, -1000),
        ("loop", "proj-a", "transition", {"from": "implement", "to": "verify"}, -900),
        ("loop", "proj-a", "transition", {"from": "implement", "to": "verify"}, -800),
        ("access", "proj-a", "deny", {}, -48 * 3600),  # outside the 24h window
    ]
    for et, dom, dec, meta, dt in rows:
        AU.log_event(et, domain=dom, decision=dec, meta=meta, now=now + dt)


def test_query_filters(audit_file):
    _seed()
    assert len(AU.query_audit(since_ts=0)) == 16
    assert len(AU.query_audit(since_hours=24, now=NOW)) == 15
    assert [e["domain"] for e in AU.query_audit(event_type="access", decision="deny", since_hours=24, now=NOW)] == \
        ["proj-b", "proj-b", "proj-c"]
    assert len(AU.query_audit(domain="proj-a", since_ts=0)) == 9
    assert len(AU.query_audit(since_ts=0, limit=2)) == 2
    assert AU.query_audit(since_ts=0, limit=0) == []
    assert AU.query_audit(since_ts=0, until_ts=NOW - 24 * 3600)[0]["decision"] == "deny"


def test_query_skips_garbage_lines(audit_file):
    AU.log_event("access", decision="allow", now=NOW)
    with open(audit_file, "a") as f:
        f.write("not json\n[1,2]\n\n{\"ts\": \"bad\"}\n")
    AU.log_event("access", decision="deny", now=NOW + 1)
    assert [e["decision"] for e in AU.query_audit(since_ts=0)] == ["allow", "deny"]


def test_summarize_audit(audit_file):
    _seed()
    s = AU.summarize_audit(24, now=NOW)
    assert s["total"] == 15
    assert (s["allow"], s["deny"], s["warn"]) == (2, 3, 1)
    assert s["approval"] == {"grant": 1, "consume": 1, "deny": 1}
    assert (s["verification_pass"], s["verification_fail"]) == (2, 1)
    assert s["verification_pass_rate"] == pytest.approx(2 / 3)
    assert s["loop_transitions"] == 3
    assert s["top_transitions"][0] == ("implement→verify", 2)
    assert s["deny_by_domain"][0] == ("proj-b", 2)


def test_format_audit_summary(audit_file):
    _seed()
    out = AU.format_audit_summary(since_hours=24, now=NOW)
    assert out.startswith("**AUDIT** 直近24h · 15 件")
    assert "許可 2 · ブロック 3 · 警告 1" in out
    assert "承認 発行1 · 使用1 · 却下1 · 取消0" in out
    assert "検証 PASS 2 / FAIL 1（67%）" in out
    assert "ループ遷移 3 回" in out and "implement→verify" in out
    assert "`proj-b` 2 件" in out
    for bad in ("####", "\n---", "| ", "$"):
        assert bad not in out
    assert all(AU.display_width(ln) <= 48 for ln in out.splitlines())


def test_format_audit_summary_empty(audit_file):
    out = AU.format_audit_summary(since_hours=24, now=NOW)
    assert "0 件" in out and "ありません" in out


def test_fit_width():
    assert AU.fit_width("abc", 48) == "abc"
    s = AU.fit_width("あ" * 40, 48)
    assert AU.display_width(s) <= 48 and s.endswith("…")
