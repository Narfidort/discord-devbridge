"""agy PreToolUse hook = borrow checker + approval gate + audit (write tools, privileged commands)."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from conftest import GLOBAL_CH, PROJ_A_CH, PROJ_A_CH2, PROJ_B_CH, PROJ_C_CH, write_sample_ownership

from devbridge import agy_hook
from devbridge import approval as AP
from devbridge import audit as AU
from devbridge.agy_hook import HookContext, decide, target_paths

REPO = Path(__file__).resolve().parent.parent


def ctx(channel, parent="", own=None, locks=None, cwd="/srv"):
    return HookContext(channel_id=channel, parent_channel_id=parent, ownership=own, locks=locks or [], cwd=cwd)


@pytest.fixture
def own(own_data, approvals_file, audit_file):
    return own_data


def test_target_path_keys():
    assert sorted(target_paths({"TargetFile": "/a", "Path": "/b", "path": "/a"})) == ["/a", "/b"]
    assert target_paths({"Paths": ["/x", "/y"]}) == ["/x", "/y"]
    assert target_paths({"CodeContent": "..."}) == []


# ------------------------------------------------------------------ borrow check (unchanged semantics)

def test_write_tools_follow_ownership(own):
    for tool in ("write_file", "edit_file", "replace_file_content", "multi_replace_file_content"):
        assert decide(tool, {"TargetFile": "/srv/proj-a/a.py"}, "normal", ctx(PROJ_A_CH, own=own))[0] == "allow"
        d, why = decide(tool, {"TargetFile": "/srv/proj-a/a.py"}, "normal", ctx(PROJ_B_CH, own=own))
        assert d == "deny" and "ops-req submit --to proj-a" in why
    assert decide("write_file", {"Path": "x.py"}, "normal", ctx(PROJ_C_CH, own=own, cwd="/opt/proj-c"))[0] == "allow"
    assert decide("write_file", {"Path": "x.py"}, "normal", ctx(PROJ_C_CH, own=own, cwd="/srv/proj-a"))[0] == "deny"
    assert decide("edit_file", {"path": "/srv/proj-b/bot/main.py"}, "normal", ctx("thread-9", PROJ_B_CH, own=own))[0] == "allow"
    assert decide("write_file", {"TargetFile": "/tmp/notes.md"}, "normal", ctx(PROJ_C_CH, own=own))[0] == "allow"


def test_traversal_in_tool_args_is_resolved(own):
    d, _ = decide("write_file", {"TargetFile": "/srv/proj-a/../prod-app/app.db"}, "normal", ctx(PROJ_A_CH, own=own))
    assert d == "deny"
    d, _ = decide("write_file", {"Path": "../prod-db/x"}, "normal", ctx(PROJ_A_CH, own=own, cwd="/srv/proj-a"))
    assert d == "deny"


def test_owner_only_and_control_warning(own):
    d, why = decide("write_file", {"TargetFile": "/srv/prod-app/app.db"}, "normal", ctx(PROJ_A_CH, own=own))
    assert d == "deny" and "オーナー専用" in why
    c = ctx(GLOBAL_CH, own=own)
    assert decide("write_file", {"TargetFile": "/srv/prod-db/app.py"}, "normal", c)[0] == "allow"
    assert c.warnings and "オーナー専用" in c.warnings[0]


def test_lock_conflict_denies_even_global(own):
    lk = [{"id": "LK-003", "resource": "/srv/proj-a/exec", "channel_id": PROJ_A_CH2, "channel_name": "#proj-a-exec",
           "domain": "proj-a", "reason": "deploy", "expires_at": time.time() + 300}]
    d, why = decide("edit_file", {"TargetFile": "/srv/proj-a/exec/run.py"}, "normal", ctx(GLOBAL_CH, own=own, locks=lk))
    assert d == "deny" and "LK-003" in why and "#proj-a-exec" in why
    assert decide("edit_file", {"TargetFile": "/srv/proj-a/exec/run.py"}, "normal", ctx(PROJ_A_CH2, own=own, locks=lk))[0] == "allow"


@pytest.mark.parametrize("cmd", [
    "sudo systemctl restart prod-app",
    "systemctl stop proj-b-bot.service",
    "systemctl restart devbridge",
    "systemctl --now disable prod-db",
    "systemctl enable foo",
    "crontab -e",
    "crontab /tmp/cron.txt",
    "pkill -f bot.main",
    "killall python3",
    "cd /srv && sudo rm -rf x",
    "ls; pkill agy",
    "bash -c \"sudo reboot\"",
    "echo $(sudo cat /etc/shadow)",
])
def test_privileged_commands_denied_for_non_control(own, cmd):
    d, why = decide("run_command", {"CommandLine": cmd}, "normal", ctx(PROJ_A_CH, own=own))
    assert d == "deny", cmd
    assert "ops-req submit --to global" in why and "!approve" in why
    c = ctx(GLOBAL_CH, own=own)
    assert decide("run_command", {"CommandLine": cmd}, "normal", c)[0] == "allow"
    assert c.warnings


@pytest.mark.parametrize("cmd", [
    "systemctl status prod-app",
    "systemctl is-active devbridge",
    "crontab -l",
    "uv run pytest -q",
    "git commit -m 'fix: no longer needs sudo'",
    "grep -r pkill_helper src/",
    "ops-req submit --to global --title x --body y",
    "python -m devbridge.approval list",
    "cat .state/audit.jsonl",
])
def test_harmless_commands_allowed(own, cmd):
    assert decide("run_command", {"CommandLine": cmd}, "normal", ctx(PROJ_A_CH, own=own))[0] == "allow", cmd


def test_shell_writes_into_protected_paths(own):
    for cmd in ("echo x > /srv/prod-app/.env", "cp a.db /srv/prod-db/data/", "rm -rf /srv/prod-db/static",
                "sed -i s/a/b/ /etc/systemd/system/prod-app.service", "sqlite3 /srv/prod-app/app.db 'delete from x'"):
        d, why = decide("run_command", {"CommandLine": cmd}, "normal", ctx(PROJ_C_CH, own=own))
        assert d == "deny", cmd
        assert "--action protected_write" in why
    assert decide("run_command", {"CommandLine": "cat /srv/prod-app/README.md"}, "normal", ctx(PROJ_C_CH, own=own))[0] == "allow"


def test_legacy_policies_still_apply(own):
    assert decide("invoke_subagent", {}, "normal", ctx(GLOBAL_CH, own=own))[0] == "deny"
    assert decide("edit_file", {"TargetFile": "/srv/proj-a/x"}, "eco", ctx(PROJ_A_CH, own=own))[0] == "deny"
    assert decide("view_file", {"Path": "/srv/prod-app/app.py"}, "eco", ctx(PROJ_A_CH, own=own))[0] == "allow"
    assert decide("run_command", {"CommandLine": "ops-lock list"}, "eco", ctx(PROJ_A_CH, own=own))[0] == "allow"


def test_custom_control_domain(own):
    own["control_domain"] = "proj-c"
    own["domains"]["proj-c"]["can_borrow_mut"] = True
    d, why = decide("run_command", {"CommandLine": "sudo reboot"}, "normal", ctx(GLOBAL_CH, own=own))
    assert d == "deny" and "--to proj-c" in why
    assert decide("run_command", {"CommandLine": "sudo reboot"}, "normal", ctx(PROJ_C_CH, own=own))[0] == "allow"


# ------------------------------------------------------------------ approval gate

def test_deny_message_contains_approval_instructions(own):
    d, why = decide("write_file", {"TargetFile": "/srv/proj-a/a.py"}, "normal", ctx(PROJ_B_CH, own=own))
    assert d == "deny"
    assert "--path /srv/proj-a/a.py --action write" in why
    assert "!approve <REQ-ID>" in why and "!deny" in why


def test_grant_allows_cross_domain_write_and_is_consumed(own):
    g = AP.grant_approval("proj-b", ["/srv/proj-a/shared"], ["write"], max_uses=2)
    c = ctx(PROJ_B_CH, own=own)
    assert decide("write_file", {"TargetFile": "/srv/proj-a/shared/x.py"}, "normal", c)[0] == "allow"
    assert c.approvals and c.approvals[0]["grant_id"] == g.grant_id
    # out of scope path, other domain, other action -> still denied
    assert decide("write_file", {"TargetFile": "/srv/proj-a/other.py"}, "normal", ctx(PROJ_B_CH, own=own))[0] == "deny"
    assert decide("write_file", {"TargetFile": "/srv/proj-a/shared/x.py"}, "normal", ctx(PROJ_C_CH, own=own))[0] == "deny"
    assert decide("write_file", {"TargetFile": "/srv/proj-a/shared/y.py"}, "normal", ctx(PROJ_B_CH, own=own))[0] == "allow"
    # max_uses reached
    assert decide("write_file", {"TargetFile": "/srv/proj-a/shared/z.py"}, "normal", ctx(PROJ_B_CH, own=own))[0] == "deny"
    assert AP.list_approvals(active_only=False)[0].status == "consumed"


def test_grant_does_not_follow_traversal_out_of_scope(own):
    AP.grant_approval("proj-b", ["/srv/proj-a/shared"], ["write"])
    d, _ = decide("write_file", {"TargetFile": "/srv/proj-a/shared/../secret.py"}, "normal", ctx(PROJ_B_CH, own=own))
    assert d == "deny"


def test_protected_write_needs_protected_action(own):
    AP.grant_approval("proj-a", ["/srv/prod-app/config"], ["write"])
    assert decide("write_file", {"TargetFile": "/srv/prod-app/config/a.yml"}, "normal", ctx(PROJ_A_CH, own=own))[0] == "deny"
    AP.grant_approval("proj-a", ["/srv/prod-app/config"], ["protected_write"])
    assert decide("write_file", {"TargetFile": "/srv/prod-app/config/a.yml"}, "normal", ctx(PROJ_A_CH, own=own))[0] == "allow"
    # shell write into the same protected path also covered
    assert decide("run_command", {"CommandLine": "cp x /srv/prod-app/config/b.yml"}, "normal",
                  ctx(PROJ_A_CH, own=own))[0] == "allow"


def test_exec_grant_for_privileged_command(own):
    AP.grant_approval("proj-a", ["/srv/proj-a"], ["exec"], scope_commands=["sudo systemctl restart proj-a-worker"])
    c = ctx(PROJ_A_CH, own=own, cwd="/srv/proj-a")
    assert decide("run_command", {"CommandLine": "sudo systemctl restart proj-a-worker"}, "normal", c)[0] == "allow"
    assert c.approvals[0]["action"] == "exec"
    assert decide("run_command", {"CommandLine": "sudo reboot"}, "normal", ctx(PROJ_A_CH, own=own, cwd="/srv/proj-a"))[0] == "deny"
    assert decide("run_command", {"CommandLine": "sudo systemctl restart proj-a-worker"}, "normal",
                  ctx(PROJ_A_CH, own=own, cwd="/srv/proj-b"))[0] == "deny"


def test_approval_never_overrides_lock(own):
    AP.grant_approval("proj-b", ["/srv/proj-a"], ["write"])
    lk = [{"id": "LK-009", "resource": "/srv/proj-a", "channel_id": PROJ_A_CH, "domain": "proj-a",
           "expires_at": time.time() + 300}]
    d, why = decide("write_file", {"TargetFile": "/srv/proj-a/x"}, "normal", ctx(PROJ_B_CH, own=own, locks=lk))
    assert d == "deny" and "LK-009" in why
    assert AP.list_approvals()[0].used_count == 0


def test_eco_mode_does_not_burn_approval(own):
    AP.grant_approval("proj-b", ["/srv/proj-a"], ["write"], max_uses=1)
    assert decide("write_file", {"TargetFile": "/srv/proj-a/x"}, "eco", ctx(PROJ_B_CH, own=own))[0] == "deny"
    assert AP.list_approvals()[0].used_count == 0


def test_expired_and_revoked_grants_ignored(own):
    g = AP.grant_approval("proj-b", ["/srv/proj-a"], ["write"], ttl_sec=60, now=time.time() - 120)
    assert decide("write_file", {"TargetFile": "/srv/proj-a/x"}, "normal", ctx(PROJ_B_CH, own=own))[0] == "deny"
    g2 = AP.grant_approval("proj-b", ["/srv/proj-a"], ["write"])
    AP.revoke_approval(g2.grant_id)
    assert decide("write_file", {"TargetFile": "/srv/proj-a/x"}, "normal", ctx(PROJ_B_CH, own=own))[0] == "deny"
    assert g.grant_id != g2.grant_id


def test_multi_path_call_is_all_or_nothing(own):
    AP.grant_approval("proj-b", ["/srv/proj-a/ok"], ["write"], max_uses=5)
    c = ctx(PROJ_B_CH, own=own)
    d, _ = decide("multi_replace_file_content", {"Paths": ["/srv/proj-a/ok/a", "/srv/proj-a/nope/b"]}, "normal", c)
    assert d == "deny"
    assert AP.list_approvals()[0].used_count == 0  # nothing consumed when one path is not covered


def test_corrupted_approvals_file_means_no_approval(own, approvals_file):
    approvals_file.write_text("{broken")
    assert decide("write_file", {"TargetFile": "/srv/proj-a/x"}, "normal", ctx(PROJ_B_CH, own=own))[0] == "deny"


# ------------------------------------------------------------------ self-approval protection

@pytest.mark.parametrize("cmd", [
    "python -m devbridge.approval grant proj-a --path /srv/prod-app",
    "env -u DEVBRIDGE_CHANNEL_ID python3 devbridge/approval.py approve REQ-001",
    "devbridge-approval revoke AP-001",
])
def test_agents_cannot_self_approve(own, cmd):
    for ch in (PROJ_A_CH, GLOBAL_CH):
        d, why = decide("run_command", {"CommandLine": cmd}, "normal", ctx(ch, own=own))
        assert d == "deny" and "オーナー専用" in why, (ch, cmd)


def test_governance_files_are_write_protected(own, approvals_file, audit_file):
    for ch in (PROJ_A_CH, GLOBAL_CH):
        for f in (approvals_file, audit_file, Path(str(approvals_file) + ".lock")):
            d, why = decide("write_file", {"TargetFile": str(f)}, "normal", ctx(ch, own=own))
            assert d == "deny" and "governance" in why
        d, _ = decide("run_command", {"CommandLine": f"echo '{{}}' > {approvals_file}"}, "normal", ctx(ch, own=own))
        assert d == "deny"


# ------------------------------------------------------------------ audit integration

def test_audit_decision_records_events(own, audit_file):
    AP.grant_approval("proj-b", ["/srv/proj-a"], ["write"])
    c = ctx(PROJ_B_CH, own=own)
    d, why = decide("write_file", {"TargetFile": "/srv/proj-a/x", "CodeContent": "API_KEY=sk-ant-abcdefghijklmnopqrstuvwx"}, "normal", c)
    agy_hook.audit_decision("write_file", {"TargetFile": "/srv/proj-a/x"}, c, d, why, "normal")
    c2 = ctx(PROJ_C_CH, own=own)
    d2, why2 = decide("write_file", {"TargetFile": "/srv/proj-a/x"}, "normal", c2)
    agy_hook.audit_decision("write_file", {"TargetFile": "/srv/proj-a/x"}, c2, d2, why2, "normal")
    # read tools that are allowed are not logged
    agy_hook.audit_decision("view_file", {"Path": "/x"}, c2, "allow", "", "normal")
    ev = AU.query_audit(event_type="access")
    assert [e["decision"] for e in ev] == ["allow", "deny"]
    assert ev[0]["meta"]["approvals"][0]["grant_id"] == "AP-001" and ev[0]["domain"] == "proj-b"
    assert ev[1]["domain"] == "proj-c" and ev[1]["target"] == "/srv/proj-a/x"
    assert "sk-ant" not in audit_file.read_text()
    # the grant consumption itself is also audited
    assert AU.query_audit(event_type="approval", decision="consume")


# ------------------------------------------------------------------ subprocess (system python3, stdlib only)

def _run_hook(tmp_path, payload, env_extra, python="/usr/bin/python3"):
    own = write_sample_ownership(tmp_path / "ownership.json")
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    env = {"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/tmp"),
           "DEVBRIDGE_OWNERSHIP_FILE": str(own), "DEVBRIDGE_STATE_DIR": str(state)}
    env.update(env_extra)
    r = subprocess.run([python, "-I", str(REPO / "devbridge" / "agy_hook.py")], input=json.dumps(payload),
                       capture_output=True, text=True, env=env, cwd="/tmp", timeout=20)
    return r, state


def _audit_lines(state):
    p = state / "audit.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


@pytest.mark.skipif(not Path("/usr/bin/python3").exists(), reason="system python3 required")
def test_hook_subprocess_stdlib_only_and_logs(tmp_path):
    payload = {"toolCall": {"name": "write_file", "args": {"TargetFile": "/srv/proj-a/x.py", "CodeContent": "SECRET=abc"}}}
    r, state = _run_hook(tmp_path, payload, {"DEVBRIDGE_CHANNEL_ID": PROJ_B_CH, "DEVBRIDGE_CHANNEL_NAME": "#main"})
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["decision"] == "deny" and "proj-a" in out["reason"] and "!approve" in out["reason"]
    log = (state / "agy-hook.log").read_text().strip().splitlines()
    entry = json.loads(log[-1])
    assert entry["decision"] == "deny" and entry["domain"] == "proj-b" and entry["tool"] == "write_file"
    assert "SECRET" not in log[-1]
    au = _audit_lines(state)
    assert au[-1]["event_type"] == "access" and au[-1]["decision"] == "deny" and au[-1]["domain"] == "proj-b"
    assert "SECRET" not in (state / "audit.jsonl").read_text()

    payload = {"toolCall": {"name": "write_file", "args": {"TargetFile": "/srv/proj-b/x.py"}}}
    r, state = _run_hook(tmp_path, payload, {"DEVBRIDGE_CHANNEL_ID": PROJ_B_CH})
    assert json.loads(r.stdout) == {}
    assert _audit_lines(state)[-1]["decision"] == "allow"

    payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": "sudo systemctl restart prod-app"}}}
    r, _ = _run_hook(tmp_path, payload, {"DEVBRIDGE_CHANNEL_ID": "thread-1", "DEVBRIDGE_PARENT_CHANNEL_ID": PROJ_A_CH})
    assert json.loads(r.stdout)["decision"] == "deny"

    payload = {"toolCall": {"name": "edit_file", "args": {"TargetFile": "/srv/prod-app/README.md"}}}
    r, state = _run_hook(tmp_path, payload, {"DEVBRIDGE_CHANNEL_ID": GLOBAL_CH})
    assert json.loads(r.stdout) == {}
    assert '"decision": "warn"' in (state / "agy-hook.log").read_text()
    assert any(e["decision"] == "warn" for e in _audit_lines(state))


@pytest.mark.skipif(not Path("/usr/bin/python3").exists(), reason="system python3 required")
def test_hook_subprocess_honours_approval(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    now = time.time()
    (state / "approvals.json").write_text(json.dumps({"seq": 1, "grants": [{
        "grant_id": "AP-001", "domain": "proj-b", "scope_paths": ["/srv/proj-a/shared"],
        "scope_actions": ["write"], "granted_by": "owner", "created_at": now, "expires_at": now + 600,
        "max_uses": 1, "used_count": 0, "status": "active", "reason": "test"}]}))
    payload = {"toolCall": {"name": "write_file", "args": {"TargetFile": "/srv/proj-a/shared/a.py"}}}
    r, _ = _run_hook(tmp_path, payload, {"DEVBRIDGE_CHANNEL_ID": PROJ_B_CH})
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == {}
    g = json.loads((state / "approvals.json").read_text())["grants"][0]
    assert g["used_count"] == 1 and g["status"] == "consumed"
    assert "allow-approved" in (state / "agy-hook.log").read_text()
    # second use: exhausted -> deny
    r, _ = _run_hook(tmp_path, payload, {"DEVBRIDGE_CHANNEL_ID": PROJ_B_CH})
    assert json.loads(r.stdout)["decision"] == "deny"
    kinds = [(e["event_type"], e["decision"]) for e in _audit_lines(state)]
    assert ("approval", "consume") in kinds and ("access", "allow") in kinds and ("access", "deny") in kinds


@pytest.mark.skipif(not Path("/usr/bin/python3").exists(), reason="system python3 required")
def test_hook_ignores_interactive_sessions_and_reads_locks(tmp_path):
    payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": "sudo reboot"}}}
    r, _ = _run_hook(tmp_path, payload, {})
    assert json.loads(r.stdout) == {}

    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (state / "locks.json").write_text(json.dumps({"seq": 1, "locks": [
        {"id": "LK-001", "resource": "/srv/proj-a", "channel_id": PROJ_A_CH, "channel_name": "#proj-a-main",
         "domain": "proj-a", "reason": "migration", "expires_at": time.time() + 600}]}))
    payload = {"toolCall": {"name": "edit_file", "args": {"TargetFile": "/srv/proj-a/a.py"}}}
    r, _ = _run_hook(tmp_path, payload, {"DEVBRIDGE_CHANNEL_ID": GLOBAL_CH})
    out = json.loads(r.stdout)
    assert out["decision"] == "deny" and "LK-001" in out["reason"]


@pytest.mark.skipif(not Path("/usr/bin/python3").exists(), reason="system python3 required")
def test_hook_survives_broken_ownership_and_state(tmp_path):
    payload = {"toolCall": {"name": "invoke_subagent", "args": {}}}
    r, _ = _run_hook(tmp_path, payload, {"DEVBRIDGE_CHANNEL_ID": GLOBAL_CH, "DEVBRIDGE_OWNERSHIP_FILE": str(tmp_path / "none.json")})
    assert r.returncode == 0 and json.loads(r.stdout)["decision"] == "deny"
    # unwritable audit path must not break the hook
    payload = {"toolCall": {"name": "write_file", "args": {"TargetFile": "/srv/proj-b/x"}}}
    r, _ = _run_hook(tmp_path, payload, {"DEVBRIDGE_CHANNEL_ID": PROJ_B_CH,
                                         "DEVBRIDGE_AUDIT_FILE": "/proc/forbidden/audit.jsonl",
                                         "DEVBRIDGE_APPROVALS_FILE": "/proc/forbidden/approvals.json"})
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == {}
