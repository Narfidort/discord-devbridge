"""Borrow checker: config-driven ownership.json, thread inheritance, locks, project sync."""
from __future__ import annotations

import json
import os
import time

import pytest
from conftest import GLOBAL_CH, PROJ_A_CH, PROJ_A_CH2, PROJ_B_CH, PROJ_C_CH, write_sample_ownership

from devbridge import ownership as ow

NOW = 1_800_000_000.0


def _lock(resource, channel_id, *, ttl=900, now=NOW, lid="LK-001", domain="proj-a"):
    return {"id": lid, "resource": resource, "channel_id": channel_id, "channel_name": "#x",
            "domain": domain, "reason": "test", "expires_at": now + ttl}


# ------------------------------------------------------------------ config-driven loading

def test_no_hardcoded_domain_list():
    assert not hasattr(ow, "BUILTIN_DOMAINS")


def test_missing_file_gives_safe_minimal_config(tmp_path, monkeypatch):
    monkeypatch.delenv("DEVBRIDGE_GLOBAL_CHANNEL_ID", raising=False)
    data = ow.load_ownership(tmp_path / "missing.json")
    assert ow.list_domains(data) == ["global"]
    g = data["domains"]["global"]
    assert g["channels"] == [] and g["owned_paths"] == [] and g["can_borrow_mut"] is False
    assert data["owner_only"]["protected_paths"] == []
    # nothing but scratch is writable, even for the control domain
    d = ow.check_write_access("any", None, "/srv/anything/x.py", [], data=data, domain_hint="global")
    assert not d.allowed
    assert ow.check_write_access("any", None, "/tmp/x", [], data=data).allowed


def test_minimal_config_picks_up_control_channel_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVBRIDGE_GLOBAL_CHANNEL_ID", "555, 556")
    data = ow.load_ownership(tmp_path / "missing.json")
    assert data["domains"]["global"]["channels"] == ["555", "556"]
    assert ow.resolve_domain("556", None, data) == "global"


@pytest.mark.parametrize("raw", ["{not json", "[]", "null", '"str"'])
def test_broken_file_falls_back_to_minimal(tmp_path, raw):
    p = tmp_path / "own.json"
    p.write_text(raw)
    assert ow.list_domains(ow.load_ownership(p)) == ["global"]


def test_malformed_entries_are_sanitized(tmp_path):
    p = write_sample_ownership(tmp_path / "own.json", {
        "domains": {
            "ok": {"channels": [1, "", "2"], "owned_paths": "/not/a/list", "can_borrow_mut": "yes"},
            "bad": "string-instead-of-dict",
            "": {"channels": ["x"]},
        },
        "owner_only": {"protected_paths": ["/srv/p", ""]},
    })
    data = ow.load_ownership(p)
    assert ow.list_domains(data) == ["ok"]
    assert data["domains"]["ok"]["channels"] == ["1", "2"]
    assert data["domains"]["ok"]["owned_paths"] == []
    assert data["domains"]["ok"]["can_borrow_mut"] is True
    assert data["owner_only"]["protected_paths"] == ["/srv/p"]


def test_arbitrary_domain_names_are_first_class(tmp_path):
    """Any names work: nothing about `proj-a` etc. is special-cased in code."""
    p = write_sample_ownership(tmp_path / "own.json", {
        "control_domain": "ops",
        "domains": {
            "ops": {"channels": ["c-ops"], "owned_paths": ["/srv/ops"], "can_borrow_mut": True},
            "research": {"channels": ["c-r"], "owned_paths": ["/data/research"]},
        },
        "owner_only": {"protected_paths": ["/srv/billing"]},
    })
    data = ow.load_ownership(p)
    assert ow.control_domain(data) == "ops"
    assert ow.is_control_domain("ops", data) and not ow.is_control_domain("global", data)
    assert ow.check_write_access("c-r", None, "/data/research/a.ipynb", [], data=data).allowed
    d = ow.check_write_access("c-r", None, "/srv/billing/db.sqlite", [], data=data)
    assert not d.allowed and "ops-req submit --to ops" in d.reason
    # the control domain (not a hard-coded "global") gets the owner_only override
    g = ow.check_write_access("c-ops", None, "/srv/billing/db.sqlite", [], data=data)
    assert g.allowed and g.warning
    assert ow.check_write_access("c-ops", None, "/data/research/a.ipynb", [], data=data).allowed


def test_control_domain_must_exist(own_data):
    own_data["control_domain"] = "ghost"
    assert not ow.is_control_domain("ghost", own_data)
    assert not ow.check_write_access(GLOBAL_CH, None, "/srv/prod-app/x", [], data=own_data).allowed


# ------------------------------------------------------------------ domain resolution

def test_resolve_domain_and_thread_inheritance(own_data):
    assert ow.resolve_domain(GLOBAL_CH, None, own_data) == "global"
    assert ow.resolve_domain(PROJ_A_CH2, None, own_data) == "proj-a"
    assert ow.resolve_domain("999000111", PROJ_A_CH, own_data) == "proj-a"
    assert ow.resolve_domain("999000111", None, own_data) is None
    assert ow.resolve_domain("999000111", None, own_data, fallback="proj-c") == "proj-c"
    assert ow.resolve_domain("999000111", None, own_data, fallback="nope") is None
    assert ow.is_known_domain("proj-b", own_data) and not ow.is_known_domain("nope", own_data)
    assert ow.representative_channel("proj-a", own_data) == PROJ_A_CH
    assert ow.representative_channel("nope", own_data) is None


# ------------------------------------------------------------------ path helpers

def test_path_helpers():
    assert ow.path_within("/srv/proj-a/x.py", "/srv/proj-a")
    assert ow.path_within("/srv/proj-a", "/srv/proj-a")
    assert not ow.path_within("/srv/proj-a2/x", "/srv/proj-a")
    assert ow.paths_overlap("/srv/a", "/srv/a/b") and ow.paths_overlap("/srv/a/b", "/srv/a")
    assert ow.norm_path("x.py", "/srv/proj-a") == "/srv/proj-a/x.py"
    assert ow.norm_path("/srv/proj-a/../proj-a/y") == "/srv/proj-a/y"
    assert ow.is_scratch("/tmp/foo/bar.txt")
    assert ow.is_scratch(ow.norm_path("~/.gemini/antigravity-cli/brain/abc/task.md"))
    assert not ow.is_scratch("/tmpx/foo")


def test_custom_scratch_paths(own_data):
    own_data["scratch_paths"] = ["/var/scratch", "/"]  # "/" is ignored
    assert ow.scratch_prefixes(own_data) == ["/var/scratch"]
    assert ow.check_write_access(PROJ_B_CH, None, "/var/scratch/x", [], data=own_data).allowed
    assert not ow.check_write_access(PROJ_B_CH, None, "/tmp/x", [], data=own_data).allowed


def test_traversal_cannot_escape_owned_path(own_data):
    for p in ("/srv/proj-a/../prod-app/x", "/srv/proj-a/sub/../../prod-db/y", "../prod-app/z"):
        d = ow.check_write_access(PROJ_A_CH, None, p, [], data=own_data, cwd="/srv/proj-a")
        assert not d.allowed, p
        assert d.owner == "owner_only"
    d = ow.check_write_access(PROJ_A_CH, None, "/srv/proj-a/../proj-b/x", [], data=own_data)
    assert not d.allowed and d.owner == "proj-b"


def test_symlink_into_protected_path_is_resolved(tmp_path):
    """A symlink inside an owned dir that points at a protected dir must be denied."""
    owned = tmp_path / "owned"
    prod = tmp_path / "prod"
    owned.mkdir()
    prod.mkdir()
    (owned / "link").symlink_to(prod)
    data = {
        "domains": {"p": {"channels": ["c"], "owned_paths": [str(owned)], "can_borrow_mut": False}},
        "owner_only": {"protected_paths": [str(prod)]},
        "scratch_paths": [],  # tmp_path lives under /tmp: disable scratch for this test
    }
    assert ow.check_write_access("c", None, str(owned / "a.txt"), [], data=data).allowed
    d = ow.check_write_access("c", None, str(owned / "link" / "secret.db"), [], data=data)
    assert not d.allowed and d.owner == "owner_only"


# ------------------------------------------------------------------ borrow check

def test_scratch_always_allowed(own_data):
    for ch in (PROJ_B_CH, PROJ_A_CH, "unknown-ch"):
        assert ow.check_write_access(ch, None, "/tmp/work/a.txt", [], data=own_data).allowed
        assert ow.check_write_access(ch, None, "~/.gemini/antigravity-cli/brain/x/plan.md", [], data=own_data).allowed


def test_owner_only_paths(own_data):
    d = ow.check_write_access(PROJ_A_CH, None, "/srv/prod-app/app.db", [], data=own_data)
    assert not d.allowed and d.owner == "owner_only" and "ops-req submit --to global" in d.reason
    d = ow.check_write_access("thread-1", PROJ_B_CH, "/etc/systemd/system/prod-app.service", [], data=own_data)
    assert not d.allowed
    g = ow.check_write_access(GLOBAL_CH, None, "/srv/prod-db/main.py", [], data=own_data)
    assert g.allowed and g.warning and "オーナー専用" in g.warning
    lk = [_lock("/srv/prod-db", PROJ_A_CH)]
    assert not ow.check_write_access(GLOBAL_CH, None, "/srv/prod-db/main.py", lk, data=own_data, now=NOW).allowed


def test_own_paths_and_lock_conflicts(own_data):
    assert ow.check_write_access(PROJ_A_CH, None, "/srv/proj-a/exec/x.py", [], data=own_data).allowed
    assert ow.check_write_access("t-1", PROJ_A_CH, "/srv/proj-a/exec/x.py", [], data=own_data).allowed
    locks = [_lock("/srv/proj-a/exec", PROJ_A_CH2)]
    d = ow.check_write_access(PROJ_A_CH, None, "/srv/proj-a/exec/x.py", locks, data=own_data, now=NOW)
    assert not d.allowed and "LK-001" in d.reason and d.lock
    assert ow.check_write_access(PROJ_A_CH2, None, "/srv/proj-a/exec/x.py", locks, data=own_data, now=NOW).allowed
    expired = [_lock("/srv/proj-a/exec", PROJ_A_CH2, ttl=-5)]
    assert ow.check_write_access(PROJ_A_CH, None, "/srv/proj-a/exec/x.py", expired, data=own_data, now=NOW).allowed
    named = [_lock("proj-a-deploy", PROJ_A_CH2)]
    assert ow.check_write_access(PROJ_A_CH, None, "/srv/proj-a/exec/x.py", named, data=own_data, now=NOW).allowed


def test_foreign_paths_borrowing(own_data):
    d = ow.check_write_access(PROJ_B_CH, None, "/srv/proj-a/x.py", [], data=own_data)
    assert not d.allowed and d.owner == "proj-a" and "ops-req submit --to proj-a" in d.reason
    d = ow.check_write_access(PROJ_A_CH, None, "/srv/ctl-bridge/devbridge/bridge.py", [], data=own_data)
    assert not d.allowed and d.owner == "global"
    g = ow.check_write_access(GLOBAL_CH, None, "/srv/proj-a/x.py", [], data=own_data)
    assert g.allowed and g.owner == "proj-a"
    locks = [_lock("/srv/proj-a/x.py", PROJ_A_CH)]
    assert not ow.check_write_access(GLOBAL_CH, None, "/srv/proj-a/x.py", locks, data=own_data, now=NOW).allowed
    locks = [_lock("/srv/proj-a", PROJ_A_CH)]
    assert not ow.check_write_access(GLOBAL_CH, None, "/srv/proj-a/deep/x.py", locks, data=own_data, now=NOW).allowed


def test_unregistered_paths(own_data):
    assert ow.check_write_access(GLOBAL_CH, None, "/opt/something/x", [], data=own_data).allowed
    d = ow.check_write_access(PROJ_C_CH, None, "/opt/something/x", [], data=own_data)
    assert not d.allowed and "/opt/proj-c" in d.reason
    assert not ow.check_write_access("nope", None, "/srv/proj-a/x", [], data=own_data).allowed
    assert ow.check_write_access("nope", None, "/srv/proj-a/x", [], data=own_data, domain_hint="proj-a").allowed


def test_longest_owner_match(own_data):
    own_data["domains"]["proj-a-sub"] = {"channels": ["c-sub"], "owned_paths": ["/srv/proj-a/sub"], "can_borrow_mut": False}
    assert ow.owner_of_path("/srv/proj-a/sub/a.py", own_data)[0] == "proj-a-sub"
    assert ow.owner_of_path("/srv/proj-a/a.py", own_data)[0] == "proj-a"
    assert not ow.check_write_access(PROJ_A_CH, None, "/srv/proj-a/sub/a.py", [], data=own_data).allowed


def test_load_active_locks_filters_expired(tmp_path):
    p = tmp_path / "locks.json"
    now = time.time()
    p.write_text(json.dumps({"seq": 2, "locks": [
        {"id": "LK-001", "resource": "/a", "expires_at": now + 100},
        {"id": "LK-002", "resource": "/b", "expires_at": now - 1},
    ]}))
    assert [lk["id"] for lk in ow.load_active_locks(p)] == ["LK-001"]
    assert ow.load_active_locks(tmp_path / "missing.json") == []
    (tmp_path / "bad.json").write_text("{not json")
    assert ow.load_active_locks(tmp_path / "bad.json") == []


# ------------------------------------------------------------------ project sync

def test_register_and_unregister_project(own_file, tmp_path):
    dom, note = ow.register_project("proj-a-new", "c-a-new", "/srv/proj-a")
    assert dom == "proj-a"
    assert "c-a-new" in ow.load_ownership()["domains"]["proj-a"]["channels"]
    assert ow.register_project("proj-a-new", "c-a-new", "/srv/proj-a")[0] == "proj-a"  # idempotent
    assert ow.load_ownership()["domains"]["proj-a"]["channels"].count("c-a-new") == 1

    proj = tmp_path / "proj-x"
    dom, _ = ow.register_project("proj-x", "c-x", proj)
    data = ow.load_ownership()
    assert dom == "proj-x" and data["domains"]["proj-x"]["owned_paths"] == [str(proj)]
    assert data["domains"]["proj-x"]["can_borrow_mut"] is False and data["domains"]["proj-x"]["auto"] is True
    assert ow.check_write_access("c-x", None, str(proj / "a.py"), [], data=data).allowed

    dom, note = ow.register_project("prod-app", "c-w", "/srv/prod-app")
    assert ow.load_ownership()["domains"][dom]["owned_paths"] == [] and "オーナー専用" in note
    dom, note = ow.register_project("srv", "c-srv", "/srv")
    assert ow.load_ownership()["domains"][dom]["owned_paths"] == []

    assert ow.unregister_project("c-x") == "proj-x"
    assert "proj-x" not in ow.load_ownership()["domains"]
    assert ow.unregister_project("c-a-new") == "proj-a"
    assert ow.unregister_project(PROJ_A_CH) == "proj-a"
    assert ow.unregister_project(PROJ_A_CH2) == "proj-a"
    # hand-written (non-auto) domains survive even with zero channels
    assert ow.load_ownership()["domains"]["proj-a"]["channels"] == []
    assert ow.unregister_project("never-registered") is None


def test_register_into_missing_file_creates_it(tmp_path, monkeypatch):
    p = tmp_path / "fresh" / "ownership.json"
    monkeypatch.setattr(ow, "OWNERSHIP_FILE", p)
    proj = tmp_path / "proj-new"
    dom, _ = ow.register_project("proj-new", "c-new", proj)
    data = json.loads(p.read_text())
    assert dom == "proj-new" and set(data["domains"]) == {"global", "proj-new"}
    assert ow.unregister_project("c-new") == "proj-new"
    assert set(ow.load_ownership()["domains"]) == {"global"}


def test_auto_control_domain_is_never_dropped(tmp_path, monkeypatch):
    p = write_sample_ownership(tmp_path / "own.json", {
        "domains": {"global": {"channels": ["c-g"], "owned_paths": [], "auto": True}},
    })
    monkeypatch.setattr(ow, "OWNERSHIP_FILE", p)
    assert ow.unregister_project("c-g") == "global"
    assert "global" in ow.load_ownership()["domains"]


def test_register_project_name_collision(own_file, tmp_path):
    dom, _ = ow.register_project("proj-c", "c-other", tmp_path / "elsewhere")
    assert dom == "proj-c-ther"
    dom2, _ = ow.register_project("proj-c", "x-other", tmp_path / "elsewhere2")
    assert dom2 == "proj-c-ther-2"
    assert ow.load_ownership()["domains"]["proj-c"]["channels"] == [PROJ_C_CH]
    with pytest.raises(ValueError):
        ow.register_project("  ", "c-empty", tmp_path / "e")


def test_concurrent_registration_keeps_all_channels(own_file, tmp_path):
    import threading

    def worker(i):
        ow.register_project(f"p{i}", f"c{i}", tmp_path / f"p{i}")

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    doms = ow.load_ownership()["domains"]
    assert all(f"p{i}" in doms for i in range(8))


# ------------------------------------------------------------------ formatting

def test_format_ownership_summary(own_data):
    from devbridge.audit import display_width

    out = ow.format_ownership_summary(own_data)
    assert "**OWNERSHIP MAP**" in out and "**global** · `&mut` 借用可" in out
    assert f"<#{PROJ_A_CH}>" in out and "`/srv/proj-a`" in out
    assert "**owner_only**" in out and "`/srv/prod-app`" in out and "`prod-app.service`" in out
    assert "####" not in out and "\n---" not in out and "| " not in out
    long = [ln for ln in out.splitlines() if display_width(ln) > 48 and "<#" not in ln]
    assert long == []


def test_format_ownership_summary_minimal(tmp_path):
    out = ow.format_ownership_summary(ow.load_ownership(tmp_path / "none.json"))
    assert "**global**" in out and "owner_only" not in out
    assert os.sep in out  # scratch paths listed
