"""ops-lock: acquire / conflict / renew / release / TTL expiry / CLI."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from conftest import PROJ_A_CH

from devbridge import audit as AU
from devbridge import locks as L

A = {"channel_id": "chan-a", "channel_name": "#proj-a-main", "domain": "proj-a"}
B = {"channel_id": "chan-b", "channel_name": "#global", "domain": "global"}
NOW = 1_800_000_000.0


def test_acquire_conflict_and_release(state_files):
    f = state_files["locks"]
    ok, lk = L.acquire_lock("/srv/proj-a/exec", "refactor", holder=A, locks_file=f, now=NOW)
    assert ok and lk["id"] == "LK-001" and lk["resource"] == "/srv/proj-a/exec"
    assert lk["expires_at"] == NOW + L.DEFAULT_TTL and lk["domain"] == "proj-a"

    # child path, parent path and identical path from another channel all conflict
    for res in ("/srv/proj-a/exec/x.py", "/srv/proj-a", "/srv/proj-a/exec"):
        ok2, other = L.acquire_lock(res, "x", holder=B, locks_file=f, now=NOW + 1)
        assert not ok2 and other["id"] == "LK-001"
    # sibling path is fine
    ok3, lk3 = L.acquire_lock("/srv/proj-a/data", "y", holder=B, locks_file=f, now=NOW + 1)
    assert ok3 and lk3["id"] == "LK-002"

    # B cannot release A's lock without --force
    ok4, msg = L.release_lock("LK-001", channel_id="chan-b", locks_file=f)
    assert not ok4 and "--force" in msg
    ok5, _ = L.release_lock("/srv/proj-a/exec", channel_id="chan-a", locks_file=f)
    assert ok5
    assert [x["id"] for x in json.loads(f.read_text())["locks"]] == ["LK-002"]
    ok6, _ = L.release_lock("lk-002", channel_id="chan-x", force=True, locks_file=f)
    assert ok6
    assert L.release_lock("LK-999", locks_file=f)[0] is False


def test_renew_same_holder_and_named_resources(state_files):
    f = state_files["locks"]
    ok, lk = L.acquire_lock("deploy:prod-app", "deploy", ttl=60, holder=A, locks_file=f, now=NOW)
    assert ok and lk["resource"] == "deploy:prod-app"
    ok, lk2 = L.acquire_lock("deploy:prod-app", "deploy again", ttl=120, holder=A, locks_file=f, now=NOW + 10)
    assert ok and lk2["id"] == lk["id"] and lk2["expires_at"] == NOW + 130
    assert not L.acquire_lock("deploy:prod-app", "x", holder=B, locks_file=f, now=NOW + 20)[0]
    assert L.acquire_lock("deploy:prod-db", "x", holder=B, locks_file=f, now=NOW + 20)[0]


def test_ttl_expiry_prevents_deadlock(state_files):
    f = state_files["locks"]
    assert L.acquire_lock("/srv/x", "a", ttl=60, holder=A, locks_file=f, now=NOW)[0]
    assert not L.acquire_lock("/srv/x", "b", holder=B, locks_file=f, now=NOW + 59)[0]
    ok, lk = L.acquire_lock("/srv/x", "b", holder=B, locks_file=f, now=NOW + 61)
    assert ok and lk["channel_id"] == "chan-b"
    assert [x["channel_id"] for x in L.list_locks(locks_file=f, now=NOW + 62)] == ["chan-b"]


def test_ttl_is_clamped(state_files):
    f = state_files["locks"]
    _, lk = L.acquire_lock("/srv/clamp", "x", ttl=10**9, holder=A, locks_file=f, now=NOW)
    assert lk["ttl"] == L.MAX_TTL
    _, lk = L.acquire_lock("/srv/clamp2", "x", ttl=1, holder=A, locks_file=f, now=NOW)
    assert lk["ttl"] == 30


def test_concurrent_acquire_only_one_wins(state_files):
    f = state_files["locks"]
    results: list[bool] = []

    def worker(i: int) -> None:
        ok, _ = L.acquire_lock("/srv/race", "r", holder={"channel_id": f"c{i}", "channel_name": "", "domain": ""}, locks_file=f)
        results.append(ok)

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert results.count(True) == 1


def test_format_locks_summary():
    assert "有効なロックはありません" in L.format_locks_summary([], now=NOW)
    out = L.format_locks_summary(
        [{"id": "LK-007", "resource": "/srv/proj-a/" + "deep/" * 10 + "x.py", "channel_name": "#proj-a-main",
          "reason": "refactor", "expires_at": NOW + 600}],
        now=NOW,
    )
    assert "**ops-lock** (1)" in out and "`LK-007`" in out and "残10分" in out and "…" in out


def test_cli_roundtrip(tmp_path):
    root = Path(__file__).resolve().parent.parent
    env = dict(os.environ)
    env.update({
        "DEVBRIDGE_LOCKS_FILE": str(tmp_path / "locks.json"),
        "DEVBRIDGE_CHANNEL_ID": "chan-cli", "DEVBRIDGE_CHANNEL_NAME": "#cli", "DEVBRIDGE_DOMAIN": "proj-c",
        "PYTHONPATH": str(root),
    })

    def run(*a, **kw):
        e = dict(env, **kw)
        return subprocess.run([sys.executable, "-m", "devbridge.locks", *a], capture_output=True, text=True, env=e, cwd=root)

    r = run("acquire", "/tmp/cli-lock-target", "--reason", "cli test", "--ttl", "120")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["id"] == "LK-001"
    r = run("acquire", "/tmp/cli-lock-target/sub", "--reason", "other", DEVBRIDGE_CHANNEL_ID="other")
    assert r.returncode == 1 and "LOCKED" in r.stderr
    r = run("list")
    assert "LK-001" in r.stdout and "#cli" in r.stdout
    r = run("release", "LK-001", DEVBRIDGE_CHANNEL_ID="other")
    assert r.returncode == 1
    r = run("release", "LK-001", "--force", DEVBRIDGE_CHANNEL_ID="other")
    assert r.returncode == 0


def test_root_and_empty_resources_rejected(state_files):
    f = state_files["locks"]
    for res in ("/", "  ", "/srv/.."):
        with pytest.raises(ValueError):
            L.acquire_lock(res, "x", holder=A, locks_file=f, now=NOW)


def test_traversal_is_normalized(state_files):
    f = state_files["locks"]
    ok, lk = L.acquire_lock("/srv/proj-a/sub/../exec", "x", holder=A, locks_file=f, now=NOW)
    assert ok and lk["resource"] == "/srv/proj-a/exec"
    assert not L.acquire_lock("/srv/proj-b/../proj-a/exec/f.py", "y", holder=B, locks_file=f, now=NOW)[0]


def test_holder_domain_resolved_from_ownership(monkeypatch):
    monkeypatch.setenv("DEVBRIDGE_CHANNEL_ID", "thread-77")
    monkeypatch.setenv("DEVBRIDGE_PARENT_CHANNEL_ID", PROJ_A_CH)
    monkeypatch.delenv("DEVBRIDGE_DOMAIN", raising=False)
    assert L.holder_from_env()["domain"] == "proj-a"
    monkeypatch.setenv("DEVBRIDGE_DOMAIN", "explicit")
    assert L.holder_from_env()["domain"] == "explicit"
    monkeypatch.delenv("DEVBRIDGE_CHANNEL_ID")
    monkeypatch.delenv("DEVBRIDGE_DOMAIN")
    assert L.holder_from_env() == {"channel_id": "", "channel_name": "owner-shell", "domain": ""}


def test_lock_events_are_audited(state_files):
    f = state_files["locks"]
    L.acquire_lock("/srv/proj-a/x", "edit", holder=A, locks_file=f, now=NOW)
    L.acquire_lock("/srv/proj-a/x", "renew", holder=A, locks_file=f, now=NOW + 1)
    L.acquire_lock("/srv/proj-a", "other", holder=B, locks_file=f, now=NOW + 2)
    L.release_lock("LK-001", channel_id="chan-b", force=True, locks_file=f)
    decisions = [e["decision"] for e in AU.query_audit(event_type="lock", since_ts=0)]
    assert decisions == ["acquire", "renew", "conflict", "force_release"]
    conflict = AU.query_audit(event_type="lock", decision="conflict", since_ts=0)[0]
    assert conflict["domain"] == "global" and conflict["meta"]["lock_id"] == "LK-001"


def test_corrupted_locks_file_recovers(state_files):
    f = state_files["locks"]
    f.write_text("{garbage")
    assert L.list_locks(locks_file=f, now=NOW) == []
    assert L.acquire_lock("/srv/r", "x", holder=A, locks_file=f, now=NOW)[0]
