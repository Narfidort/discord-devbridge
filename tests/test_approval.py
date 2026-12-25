"""Human-in-the-loop approval gate: grants, scope matching, TTL, max_uses, ops-req integration."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from conftest import PROJ_B_CH

from devbridge import approval as AP
from devbridge import audit as AU
from devbridge import requests_queue as RQ

NOW = 1_800_000_000.0
ORIGIN_B = {"channel_id": PROJ_B_CH, "channel_name": "#proj-b", "domain": "proj-b"}


@pytest.fixture
def ap(state_files):
    return state_files


# ------------------------------------------------------------------ grant basics

def test_grant_fields_and_defaults(ap):
    g = AP.grant_approval("proj-a", ["/srv/proj-a/../proj-a/cfg"], "write, exec", granted_by="owner",
                          reason="hotfix", now=NOW)
    assert g.grant_id == "AP-001" and g.domain == "proj-a"
    assert g.scope_paths == ["/srv/proj-a/cfg"]  # normalized
    assert g.scope_actions == ["write", "exec"]
    assert g.expires_at == NOW + AP.DEFAULT_TTL == NOW + 1800
    assert g.status == "active" and g.used_count == 0 and g.max_uses is None and g.req_id is None
    stored = json.loads(ap["approvals"].read_text())
    assert stored["seq"] == 1 and stored["grants"][0]["grant_id"] == "AP-001"
    assert AP.grant_approval("proj-b", "/srv/proj-b", now=NOW).grant_id == "AP-002"


@pytest.mark.parametrize("kw,err", [
    ({"domain": "", "scope_paths": ["/srv/x"]}, "domain"),
    ({"domain": "unknown-dom", "scope_paths": ["/srv/x"]}, "unknown domain"),
    ({"domain": "proj-a", "scope_paths": []}, "scope path"),
    ({"domain": "proj-a", "scope_paths": ["/"]}, "too broad"),
    ({"domain": "proj-a", "scope_paths": ["/srv/.."]}, "too broad"),
    ({"domain": "proj-a", "scope_paths": ["relative/dir"]}, "absolute"),
    ({"domain": "proj-a", "scope_paths": ["/srv/x\x00y"]}, "NUL"),
    ({"domain": "proj-a", "scope_paths": ["/srv/x"], "scope_actions": ["rm-rf"]}, "unknown action"),
    ({"domain": "proj-a", "scope_paths": ["/srv/x"], "scope_actions": []}, "action"),
    ({"domain": "proj-a", "scope_paths": ["/srv/x"], "max_uses": 0}, "max_uses"),
])
def test_grant_validation(ap, kw, err):
    with pytest.raises(AP.ApprovalError, match=err):
        AP.grant_approval(**kw)
    assert not ap["approvals"].exists() or json.loads(ap["approvals"].read_text())["grants"] == []


def test_ttl_is_clamped(ap):
    assert AP.grant_approval("proj-a", "/srv/a", ttl_sec=1, now=NOW).expires_at == NOW + AP.MIN_TTL
    assert AP.grant_approval("proj-a", "/srv/a", ttl_sec=10**9, now=NOW).expires_at == NOW + AP.MAX_TTL


# ------------------------------------------------------------------ matching

def test_check_approval_scope(ap):
    g = AP.grant_approval("proj-b", ["/srv/proj-a/shared"], ["write"], now=NOW)
    assert AP.check_approval("proj-b", "/srv/proj-a/shared/x.py", "write", now=NOW).grant_id == g.grant_id
    assert AP.check_approval("proj-b", "/srv/proj-a/shared", "write", now=NOW)
    assert AP.check_approval("proj-b", "shared/x.py", "write", cwd="/srv/proj-a", now=NOW)
    # sibling prefix, traversal, other domain, other action, missing inputs
    assert AP.check_approval("proj-b", "/srv/proj-a/shared2/x", "write", now=NOW) is None
    assert AP.check_approval("proj-b", "/srv/proj-a/shared/../x.py", "write", now=NOW) is None
    assert AP.check_approval("proj-b", "/srv/proj-a/shared/a/../../b", "write", now=NOW) is None
    assert AP.check_approval("proj-c", "/srv/proj-a/shared/x.py", "write", now=NOW) is None
    assert AP.check_approval("proj-b", "/srv/proj-a/shared/x.py", "exec", now=NOW) is None
    assert AP.check_approval(None, "/srv/proj-a/shared/x.py", "write", now=NOW) is None
    assert AP.check_approval("proj-b", None, "write", now=NOW) is None


def test_protected_write_implies_write_not_vice_versa(ap):
    AP.grant_approval("proj-a", "/srv/prod-app/cfg", ["protected_write"], now=NOW)
    assert AP.check_approval("proj-a", "/srv/prod-app/cfg/a", "write", now=NOW)
    assert AP.check_approval("proj-a", "/srv/prod-app/cfg/a", "protected_write", now=NOW)
    AP.grant_approval("proj-b", "/srv/prod-db", ["write"], now=NOW)
    assert AP.check_approval("proj-b", "/srv/prod-db/x", "protected_write", now=NOW) is None


def test_symlink_escape_is_not_covered(ap, tmp_path):
    scope = tmp_path / "scope"
    outside = tmp_path / "outside"
    scope.mkdir()
    outside.mkdir()
    (scope / "link").symlink_to(outside)
    AP.grant_approval("proj-a", [str(scope)], ["write"], now=NOW)
    assert AP.check_approval("proj-a", str(scope / "file.txt"), "write", now=NOW)
    assert AP.check_approval("proj-a", str(scope / "link" / "file.txt"), "write", now=NOW) is None


def test_symlinked_scope_is_resolved_at_grant_time(ap, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real)
    g = AP.grant_approval("proj-a", [str(alias)], ["write"], now=NOW)
    assert g.scope_paths == [str(real)]
    assert AP.check_approval("proj-a", str(real / "x"), "write", now=NOW)
    assert AP.check_approval("proj-a", str(alias / "x"), "write", now=NOW)


def test_most_specific_grant_wins(ap):
    AP.grant_approval("proj-a", "/srv/proj-b", ["write"], now=NOW)
    narrow = AP.grant_approval("proj-a", "/srv/proj-b/sub", ["write"], now=NOW)
    assert AP.check_approval("proj-a", "/srv/proj-b/sub/x", "write", now=NOW).grant_id == narrow.grant_id


def test_scope_commands(ap):
    AP.grant_approval("proj-a", "/srv/proj-a", ["exec"], scope_commands=["sudo systemctl restart worker"], now=NOW)
    assert AP.check_approval("proj-a", "/srv/proj-a", "exec", command="sudo  systemctl restart worker", now=NOW)
    assert AP.check_approval("proj-a", "/srv/proj-a", "exec", command="sudo systemctl restart worker --now", now=NOW)
    assert AP.check_approval("proj-a", "/srv/proj-a", "exec", command="sudo systemctl restart workerX", now=NOW) is None
    assert AP.check_approval("proj-a", "/srv/proj-a", "exec", command="sudo reboot", now=NOW) is None


# ------------------------------------------------------------------ lifecycle

def test_expiry(ap):
    g = AP.grant_approval("proj-a", "/srv/proj-a", ["write"], ttl_sec=60, now=NOW)
    assert AP.check_approval("proj-a", "/srv/proj-a/x", "write", now=NOW + 59)
    assert AP.check_approval("proj-a", "/srv/proj-a/x", "write", now=NOW + 60) is None
    assert AP.list_approvals(now=NOW + 61) == []
    assert AP.list_approvals(active_only=False, now=NOW + 61)[0].status == "expired"
    assert AP.consume_approval(g.grant_id, now=NOW + 61) is None
    # the expired status is persisted on the next mutation
    assert json.loads(ap["approvals"].read_text())["grants"][0]["status"] == "expired"


def test_consume_and_max_uses(ap):
    g = AP.grant_approval("proj-a", "/srv/proj-a", ["write"], max_uses=2, now=NOW)
    g1 = AP.consume_approval(g.grant_id, now=NOW + 1)
    assert g1.used_count == 1 and g1.status == "active" and g1.last_used_at == NOW + 1
    g2 = AP.consume_approval(g.grant_id.lower(), now=NOW + 2)
    assert g2.used_count == 2 and g2.status == "consumed"
    assert AP.consume_approval(g.grant_id, now=NOW + 3) is None
    assert AP.consume_approval("AP-999", now=NOW) is None
    assert AP.check_approval("proj-a", "/srv/proj-a/x", "write", now=NOW + 3) is None


def test_unlimited_uses(ap):
    g = AP.grant_approval("proj-a", "/srv/proj-a", ["write"], now=NOW)
    for i in range(5):
        assert AP.use_approval("proj-a", "/srv/proj-a/x", "write", now=NOW + i).used_count == i + 1
    assert AP.list_approvals(now=NOW + 10)[0].grant_id == g.grant_id


def test_revoke(ap):
    g = AP.grant_approval("proj-a", "/srv/proj-a", ["write"], now=NOW)
    r = AP.revoke_approval(g.grant_id, reason="mistake", now=NOW + 5)
    assert r.status == "revoked" and r.closed_reason == "mistake" and r.closed_at == NOW + 5
    assert AP.check_approval("proj-a", "/srv/proj-a/x", "write", now=NOW + 6) is None
    assert AP.revoke_approval("AP-404") is None
    # revoking twice keeps the first close info
    assert AP.revoke_approval(g.grant_id, reason="again").closed_reason == "mistake"


def test_use_approval_is_race_free(ap):
    AP.grant_approval("proj-a", "/srv/proj-a", ["write"], max_uses=3)
    wins: list[bool] = []

    def worker():
        wins.append(AP.use_approval("proj-a", "/srv/proj-a/x", "write") is not None)

    ts = [threading.Thread(target=worker) for _ in range(12)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert wins.count(True) == 3
    assert AP.list_approvals(active_only=False)[0].used_count == 3


def test_corrupted_state_file_is_tolerated(ap):
    ap["approvals"].write_text("{nope")
    assert AP.list_approvals() == []
    assert AP.check_approval("proj-a", "/srv/proj-a/x", "write") is None
    assert AP.grant_approval("proj-a", "/srv/proj-a").grant_id == "AP-001"


# ------------------------------------------------------------------ ops-req integration

def test_approve_request_mints_grant_for_requester(ap):
    req = RQ.submit_request("global", "承認依頼: prod-app の設定変更", "max_conn を上げたい", origin=ORIGIN_B,
                            scope_paths=["/srv/prod-app/config"], scope_actions=["protected_write"], now=NOW)
    assert req["scope_paths"] == ["/srv/prod-app/config"]
    closed, g = AP.approve_request(req["id"], ttl_sec=600, max_uses=1, granted_by="#global", now=NOW + 10)
    assert g.domain == "proj-b" and g.req_id == req["id"] and g.scope_actions == ["protected_write"]
    assert g.expires_at == NOW + 610 and g.max_uses == 1
    assert closed["status"] == "resolved" and closed["grant_id"] == g.grant_id and closed["approval"] == "approved"
    assert g.grant_id in closed["note"]
    assert AP.check_approval("proj-b", "/srv/prod-app/config/db.yml", "protected_write", now=NOW + 20)
    with pytest.raises(RuntimeError):
        AP.approve_request(req["id"], now=NOW + 30)
    with pytest.raises(KeyError):
        AP.approve_request("REQ-404")


def test_approve_request_scope_override_and_validation(ap):
    r1 = RQ.submit_request("global", "t", "b", origin=ORIGIN_B, now=NOW)
    with pytest.raises(AP.ApprovalError):  # no scope in the request and none given
        AP.approve_request(r1["id"], now=NOW)
    assert RQ.get_request(r1["id"])["status"] == "pending"  # untouched on failure
    _, g = AP.approve_request(r1["id"], scope_paths=["/srv/proj-a/api"], scope_actions=["write"], now=NOW)
    assert g.scope_paths == ["/srv/proj-a/api"] and g.domain == "proj-b"

    r2 = RQ.submit_request("global", "t", "b", origin={"channel_id": "", "channel_name": "owner-shell", "domain": ""},
                           scope_paths=["/srv/proj-a"], now=NOW)
    with pytest.raises(AP.ApprovalError, match="依頼元ドメイン"):
        AP.approve_request(r2["id"], now=NOW)


def test_deny_request_revokes_linked_grants(ap):
    r = RQ.submit_request("global", "t", "b", origin=ORIGIN_B, scope_paths=["/srv/proj-a"], now=NOW)
    g = AP.grant_approval("proj-b", "/srv/proj-a", req_id=r["id"], now=NOW)
    closed = AP.deny_request(r["id"], "スコープが広すぎる", denied_by="#global", now=NOW + 1)
    assert closed["status"] == "rejected" and closed["approval"] == "denied" and "広すぎる" in closed["note"]
    assert AP.list_approvals(active_only=False, now=NOW + 2)[0].status == "revoked"
    assert AP.check_approval("proj-b", "/srv/proj-a/x", "write", now=NOW + 2) is None
    assert g.grant_id == "AP-001"


def test_approval_events_are_audited(ap):
    r = RQ.submit_request("global", "t", "b", origin=ORIGIN_B, scope_paths=["/srv/proj-a"], now=NOW)
    _, g = AP.approve_request(r["id"], now=NOW)
    AP.use_approval("proj-b", "/srv/proj-a/x", "write", now=NOW + 1)
    AP.revoke_approval(g.grant_id, now=NOW + 2)
    kinds = [e["decision"] for e in AU.query_audit(event_type="approval", since_ts=0)]
    assert kinds == ["grant", "approve", "consume", "revoke"]


# ------------------------------------------------------------------ formatting

def test_format_approvals_summary(ap):
    from devbridge.audit import display_width

    assert "有効なものはありません" in AP.format_approvals_summary(now=NOW)
    AP.grant_approval("proj-a", ["/srv/proj-a/" + "deep/" * 12 + "x", "/srv/proj-a/b", "/srv/proj-a/c", "/srv/proj-a/d"],
                      ["write", "exec"], max_uses=3, req_id="req-007", now=NOW)
    out = AP.format_approvals_summary(now=NOW + 120)
    assert "**承認トークン** (1)" in out and "`AP-001`" in out and "REQ-007" in out
    assert "残28分" in out and "0/3回" in out and "ほか 1 パス" in out
    assert "####" not in out and "\n---" not in out and "| " not in out and "$" not in out
    assert all(display_width(ln) <= 48 for ln in out.splitlines())


# ------------------------------------------------------------------ CLI

def _cli(tmp_path, *a, **env_extra):
    root = Path(__file__).resolve().parent.parent
    env = {k: v for k, v in os.environ.items() if not k.startswith("DEVBRIDGE_CHANNEL")}
    env.update({
        "DEVBRIDGE_APPROVALS_FILE": str(tmp_path / "approvals.json"),
        "DEVBRIDGE_AUDIT_FILE": str(tmp_path / "audit.jsonl"),
        "DEVBRIDGE_REQUESTS_FILE": str(tmp_path / "requests.json"),
        "DEVBRIDGE_STATE_DIR": str(tmp_path / "state"),
        "PYTHONPATH": str(root),
    })
    env.update(env_extra)
    return subprocess.run([sys.executable, "-m", "devbridge.approval", *a], capture_output=True, text=True,
                          env=env, cwd=root)


def test_cli_owner_shell_only(tmp_path):
    r = _cli(tmp_path, "grant", "proj-a", "--path", "/srv/proj-a", "--action", "write", "--ttl", "120")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["grant_id"] == "AP-001"
    r = _cli(tmp_path, "list")
    assert "AP-001" in r.stdout
    # refused inside an agent run (DEVBRIDGE_CHANNEL_ID set)
    r = _cli(tmp_path, "grant", "proj-a", "--path", "/srv/proj-a", DEVBRIDGE_CHANNEL_ID="123")
    assert r.returncode == 3 and "オーナー側" in r.stderr
    r = _cli(tmp_path, "revoke", "AP-001", DEVBRIDGE_CHANNEL_ID="123")
    assert r.returncode == 3
    r = _cli(tmp_path, "revoke", "AP-001")
    assert r.returncode == 0 and json.loads(r.stdout)["status"] == "revoked"
    r = _cli(tmp_path, "grant", "proj-a", "--path", "/")
    assert r.returncode == 2 and "too broad" in r.stderr
