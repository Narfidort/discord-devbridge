"""Parity QA: the optional Rust guard (`rust/devbridge-guard`) vs `devbridge/agy_hook.py`.

Every scenario is executed twice against the *same* paths — once with the stdlib-only
Python hook (system `python3 -I`), once with the `devbridge-guard` binary — after
resetting the state directory to an identical starting point. stdout (decision + exact
reason text), exit code, the resulting `approvals.json`, `audit.jsonl` (minus `ts`) and
`agy-hook.log` (minus `at`) must match exactly.

Skipped when the binary has not been built (`cd rust/devbridge-guard && cargo build --release`)
or `DEVBRIDGE_GUARD_BIN` points to a missing file.
"""
from __future__ import annotations

import concurrent.futures as cf
import copy
import json
import os
import random
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

import pytest
from conftest import GLOBAL_CH, PROJ_A_CH, PROJ_A_CH2, PROJ_B_CH, PROJ_C_CH, SAMPLE_OWNERSHIP

REPO = Path(__file__).resolve().parent.parent
GUARD = Path(os.environ.get("DEVBRIDGE_GUARD_BIN") or REPO / "rust" / "devbridge-guard" / "target" / "release" / "devbridge-guard")
PYTHON = "/usr/bin/python3" if Path("/usr/bin/python3").exists() else sys.executable
HOOK = REPO / "devbridge" / "agy_hook.py"

pytestmark = pytest.mark.skipif(not GUARD.is_file(), reason=f"devbridge-guard binary not built ({GUARD})")

TS_KEYS = {"created_at", "expires_at", "last_used_at", "closed_at"}


# ------------------------------------------------------------------ harness

class Sandbox:
    """Throw-away layout shared by both implementations (identical absolute paths)."""

    def __init__(self, base: Path):
        self.base = base
        self.home = base / "home"
        self.work = base / "work"
        self.state = base / "state"
        self.own_file = base / "ownership.json"
        for d in (self.home, self.work):
            d.mkdir(parents=True, exist_ok=True)

    def fs_ownership(self) -> dict:
        """Sample ownership re-rooted under the sandbox so that real dirs / symlinks exist."""
        txt = json.dumps(SAMPLE_OWNERSHIP)
        txt = txt.replace('"/srv/', f'"{self.base}/srv/').replace('"/opt/', f'"{self.base}/opt/')
        txt = txt.replace('"/etc/systemd/', f'"{self.base}/etc/systemd/')
        for p in ("srv/proj-a/sub", "srv/proj-b", "srv/prod-app/config", "srv/prod-db", "srv/ctl-bridge", "opt/proj-c"):
            (self.base / p).mkdir(parents=True, exist_ok=True)
        own = json.loads(txt)
        own["scratch_paths"] = ["/nonexistent-scratch"]  # the sandbox itself lives under /tmp
        return own


def _grant(gid: str, domain: str, paths: list[str], actions: list[str], *, ttl: float = 600, max_uses=None,
           used: int = 0, status: str = "active", commands: list[str] | None = None, age: float = 0) -> dict:
    now = time.time() - age
    g = {"grant_id": gid, "domain": domain, "scope_paths": paths, "scope_actions": actions, "granted_by": "owner",
         "created_at": now, "expires_at": now + ttl, "req_id": None, "max_uses": max_uses, "used_count": used,
         "status": status, "reason": "test", "scope_commands": commands or [], "last_used_at": None,
         "closed_at": None, "closed_reason": ""}
    return g


def _lock(lid: str, resource: str, channel: str, *, name: str | None = "#holder", domain="proj-a", reason="deploy",
          ttl: float = 630) -> dict:
    return {"id": lid, "resource": resource, "channel_id": channel, "channel_name": name, "domain": domain,
            "reason": reason, "expires_at": time.time() + ttl}


def _norm_ts(v: Any) -> Any:
    if isinstance(v, dict):
        return {k: ("<ts>" if k in TS_KEYS and isinstance(v[k], (int, float)) else _norm_ts(x)) for k, x in v.items()}
    if isinstance(v, list):
        return [_norm_ts(x) for x in v]
    return v


def _read_jsonl(p: Path, drop: str) -> list:
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        ev = json.loads(line)
        ev.pop(drop, None)
        out.append(ev)
    return out


def _snapshot(sb: Sandbox, env: dict) -> dict:
    st = sb.state
    ap = Path(env.get("DEVBRIDGE_APPROVALS_FILE") or st / "approvals.json")
    au = Path(env.get("DEVBRIDGE_AUDIT_FILE") or st / "audit.jsonl")
    snap: dict[str, Any] = {}
    try:
        snap["approvals"] = _norm_ts(json.loads(ap.read_text()))
        snap["approvals_mode"] = stat.S_IMODE(ap.stat().st_mode)
    except (OSError, ValueError):
        snap["approvals"] = ap.read_text() if ap.is_file() else None
    snap["audit"] = _read_jsonl(au, "ts")
    snap["audit_rotated"] = _read_jsonl(Path(str(au) + ".1"), "ts")
    if au.exists():
        snap["audit_mode"] = stat.S_IMODE(au.stat().st_mode)
    snap["hook_log"] = _read_jsonl(st / "agy-hook.log", "at")
    return snap


Step = dict  # {"tool", "args", "ch", "parent", "env", "cwd", "raw"}


def _run_impl(argv: list[str], sb: Sandbox, setup: Callable[[Sandbox], dict], steps: list[Step]) -> tuple[list, dict]:
    if sb.state.exists():
        shutil.rmtree(sb.state)
    sb.state.mkdir(parents=True)
    env_extra = setup(sb) or {}
    outs = []
    for s in steps:
        env = {"PATH": "/usr/bin:/bin", "HOME": str(sb.home), "LANG": "C.UTF-8", "TZ": "UTC",
               "DEVBRIDGE_OWNERSHIP_FILE": str(sb.own_file), "DEVBRIDGE_STATE_DIR": str(sb.state)}
        env.update(env_extra)
        if s.get("ch") is not None:
            env["DEVBRIDGE_CHANNEL_ID"] = s["ch"]
        if s.get("parent"):
            env["DEVBRIDGE_PARENT_CHANNEL_ID"] = s["parent"]
        env.update(s.get("env") or {})
        env = {k: v for k, v in env.items() if v is not None}
        if "raw" in s:
            data = s["raw"]
        else:
            data = json.dumps({"toolCall": {"name": s.get("tool", ""), "args": s.get("args", {})}})
        r = subprocess.run(argv, input=data.encode() if isinstance(data, str) else data, capture_output=True,
                           env=env, cwd=str(s.get("cwd") or sb.work), timeout=30)
        outs.append({"rc": r.returncode, "stdout": r.stdout.decode()})
        assert r.returncode == 0, (argv[0], r.stderr.decode())
    return outs, _snapshot(sb, env_extra)


def run_both(sb: Sandbox, steps: list[Step], setup: Callable[[Sandbox], dict] | None = None) -> list[dict]:
    setup = setup or default_setup
    py_out, py_snap = _run_impl([PYTHON, "-I", str(HOOK)], sb, setup, steps)
    rs_out, rs_snap = _run_impl([str(GUARD)], sb, setup, steps)
    for i, (a, b) in enumerate(zip(py_out, rs_out)):
        assert a == b, f"step {i} ({steps[i]}) differs:\nPY: {a}\nRS: {b}"
    assert py_snap == rs_snap, f"state differs:\nPY: {json.dumps(py_snap, ensure_ascii=False, indent=1)}\nRS: {json.dumps(rs_snap, ensure_ascii=False, indent=1)}"
    return [json.loads(o["stdout"]) for o in rs_out]


def default_setup(sb: Sandbox, own: dict | None = None, *, grants: list | None = None, locks: list | None = None,
                  mode: str | None = None, env: dict | None = None) -> dict:
    sb.own_file.write_text(json.dumps(own if own is not None else SAMPLE_OWNERSHIP, ensure_ascii=False, indent=2))
    if grants is not None:
        (sb.state / "approvals.json").write_text(json.dumps({"seq": len(grants), "grants": grants}))
    if locks is not None:
        (sb.state / "locks.json").write_text(json.dumps({"seq": len(locks), "locks": locks}))
    if mode is not None:
        (sb.state / "neon-mode.json").write_text(mode)
    return env or {}


def setup_with(**kw) -> Callable[[Sandbox], dict]:
    own = kw.pop("own", None)

    def _s(sb: Sandbox) -> dict:
        o = own(sb) if callable(own) else own
        g = kw.get("grants")
        lk = kw.get("locks")
        return default_setup(sb, o, grants=g(sb) if callable(g) else g, locks=lk(sb) if callable(lk) else lk,
                             mode=kw.get("mode"), env=kw.get("env"))
    return _s


def W(path: str, ch: str, tool: str = "write_file", **kw) -> Step:
    return {"tool": tool, "args": {"TargetFile": path}, "ch": ch, **kw}


def C(cmd: str, ch: str, **kw) -> Step:
    return {"tool": "run_command", "args": {"CommandLine": cmd}, "ch": ch, **kw}


def decisions(outs: list[dict]) -> list[str]:
    return [o.get("decision", "allow") for o in outs]


@pytest.fixture
def sb(tmp_path) -> Sandbox:
    return Sandbox(tmp_path)


# ------------------------------------------------------------------ borrow check

def test_write_tools_follow_ownership(sb):
    steps = []
    for tool in ("write_file", "edit_file", "replace_file_content", "multi_replace_file_content"):
        steps += [W("/srv/proj-a/a.py", PROJ_A_CH, tool), W("/srv/proj-a/a.py", PROJ_B_CH, tool)]
    steps += [
        {"tool": "edit_file", "args": {"path": "/srv/proj-b/bot/main.py"}, "ch": "thread-9", "parent": PROJ_B_CH},
        W("/tmp/notes.md", PROJ_C_CH),
        W("~/.gemini/antigravity-cli/brain/x.md", PROJ_C_CH),
        W("/srv/proj-a/x", "999999"),                                   # unregistered channel
        W("/srv/proj-a/x", "999999", env={"DEVBRIDGE_DOMAIN": "proj-a"}),  # domain hint
        W("/srv/elsewhere/x", PROJ_A_CH),                               # unowned path
        W("/srv/elsewhere/x", GLOBAL_CH),                               # unowned, &mut borrow
        W("/srv/proj-b/x", GLOBAL_CH),                                  # borrow_mut from proj-b
        {"tool": "write_file", "args": {"CodeContent": "x"}, "ch": PROJ_A_CH},  # no path at all
    ]
    out = run_both(sb, steps)
    assert decisions(out)[:2] == ["allow", "deny"]
    assert "ops-req submit --to proj-a" in out[1]["reason"]
    assert decisions(out)[8:] == ["allow", "allow", "allow", "deny", "allow", "deny", "allow", "allow", "allow"]


def test_traversal_relative_and_symlinks(sb):
    def own(s: Sandbox) -> dict:
        o = s.fs_ownership()
        b = s.base
        for name, target in (("srv/proj-a/escape", b / "srv/prod-app"), ("srv/proj-a/to-b", b / "srv/proj-b"),
                             ("srv/proj-a/dangling", b / "nowhere/x"), ("srv/proj-a/loop1", "loop2"),
                             ("srv/proj-a/loop2", "loop1"), ("srv/proj-a/rel", "../proj-b")):
            p = b / name
            if not p.is_symlink():
                p.symlink_to(target)
        return o

    b = str(sb.base)
    steps = [
        W("/srv/proj-a/../prod-app/app.db", PROJ_A_CH),
        W(f"{b}/srv/proj-a/escape/app.db", PROJ_A_CH),
        W(f"{b}/srv/proj-a/escape/config/new.yml", GLOBAL_CH),
        W(f"{b}/srv/proj-a/to-b/x.py", PROJ_A_CH),
        W(f"{b}/srv/proj-a/to-b/x.py", PROJ_B_CH),
        W(f"{b}/srv/proj-a/rel/y.py", PROJ_B_CH),
        W(f"{b}/srv/proj-a/dangling", PROJ_A_CH),
        W(f"{b}/srv/proj-a/loop1/z", PROJ_A_CH),
        W(f"{b}/srv/proj-a/sub/./../sub//k.py", PROJ_A_CH),
        {"tool": "write_file", "args": {"Path": "x.py"}, "ch": PROJ_C_CH, "cwd": f"{b}/opt/proj-c"},
        {"tool": "write_file", "args": {"Path": "x.py"}, "ch": PROJ_C_CH, "cwd": f"{b}/srv/proj-a"},
        {"tool": "write_file", "args": {"Path": "../prod-db/x"}, "ch": PROJ_A_CH, "cwd": f"{b}/srv/proj-a"},
        {"tool": "write_file", "args": {"Path": "  sub/../k.py  "}, "ch": PROJ_A_CH, "cwd": f"{b}/srv/proj-a"},
        C(f"cp x {b}/srv/proj-a/escape/y", PROJ_C_CH),
    ]
    out = run_both(sb, steps, setup_with(own=own))
    assert decisions(out) == ["deny", "deny", "allow", "deny", "allow", "allow", "deny", "allow", "allow",
                              "allow", "deny", "deny", "allow", "deny"]


def test_owner_only_and_control_warning(sb):
    out = run_both(sb, [W("/srv/prod-app/app.db", PROJ_A_CH), W("/srv/prod-db/app.py", GLOBAL_CH),
                        W("/etc/systemd/system/prod-app.service", GLOBAL_CH, "edit_file")])
    assert decisions(out) == ["deny", "allow", "allow"]
    assert "オーナー専用" in out[0]["reason"]


def test_locks(sb):
    locks = [
        _lock("LK-003", "/srv/proj-a/exec", PROJ_A_CH2, name="#proj-a-exec"),
        _lock("LK-004", "/srv/prod-app", PROJ_A_CH, name=None, reason=""),
        _lock("LK-005", "~/locked", PROJ_B_CH),
        _lock("LK-006", "/srv/elsewhere", PROJ_B_CH),
        _lock("LK-007", "queue-name", PROJ_B_CH),            # not path-like -> ignored
        _lock("LK-008", "/srv/proj-c-old", PROJ_B_CH, ttl=-5),  # expired
    ]
    steps = [
        W("/srv/proj-a/exec/run.py", GLOBAL_CH, "edit_file"),
        W("/srv/proj-a/exec/run.py", PROJ_A_CH2, "edit_file"),
        W("/srv/proj-a/exec/run.py", PROJ_A_CH, "edit_file"),
        W("/srv/proj-a", GLOBAL_CH),                       # parent overlaps the lock
        W("/srv/prod-app/x", GLOBAL_CH),                   # owner_only + lock
        C("cp a /srv/prod-app/b", PROJ_C_CH),              # shell protected write + lock
        W("~/locked/f", GLOBAL_CH),                        # sandbox HOME is under /tmp (scratch)
        W("/srv/elsewhere/f", GLOBAL_CH),
        W("/srv/proj-c-old/f", GLOBAL_CH),
    ]
    out = run_both(sb, steps, setup_with(locks=locks))
    assert decisions(out) == ["deny", "allow", "deny", "deny", "deny", "deny", "allow", "deny", "allow"]
    assert "LK-003" in out[0]["reason"] and "#proj-a-exec" in out[0]["reason"]


def test_locks_with_broken_expiry_disable_borrow_check(sb):
    locks = [{"id": "LK-1", "resource": "/srv/proj-a", "channel_id": PROJ_A_CH, "expires_at": "soon"}]
    out = run_both(sb, [W("/srv/proj-a/x", PROJ_B_CH), {"tool": "invoke_subagent", "ch": PROJ_B_CH}],
                   setup_with(locks=locks))
    assert decisions(out) == ["allow", "deny"]  # python: ctx=None -> only subagent / eco rules


PRIVILEGED = [
    "sudo systemctl restart prod-app", "systemctl stop proj-b-bot.service", "systemctl restart devbridge",
    "systemctl --now disable prod-db", "systemctl enable foo", "crontab -e", "crontab /tmp/cron.txt",
    "pkill -f bot.main", "killall python3", "cd /srv && sudo rm -rf x", "ls; pkill agy", "bash -c \"sudo reboot\"",
    "echo $(sudo cat /etc/shadow)", "SUDO ls", "kill -9 1", "kill -KILL 2", "service nginx reload",
    "apt-get install -y x", "docker rm -f c", "ufw allow 22", "timeout 5 reboot", "x | xargs kill -s TERM",
    "crontab -ls", "crontab -lx", "CRONTAB -E", "env crontab -r", "true && crontab x", "doas sh", "su - root",
    # python re.IGNORECASE folds \u0131 / \u0130 -> i, \u017f -> s, \u212a -> k
    "k\u0131llall python3", "\u017fudo ls", "pk\u0130ll x", "\u212aill -9 1",
]
HARMLESS = [
    "systemctl status prod-app", "systemctl is-active devbridge", "crontab -l", "crontab -L", "crontab -l;",
    "crontab -l | grep x", "crontab", "echo crontab -e", "uv run pytest -q", "git commit -m 'fix: no longer needs sudo'",
    "grep -r pkill_helper src/", "ops-req submit --to global --title x --body y", "python -m devbridge.approval list",
    "cat .state/audit.jsonl", "mysudo x", "kill 123", "   ", "",
]


@pytest.mark.parametrize("cmd", PRIVILEGED)
def test_privileged_commands(sb, cmd):
    out = run_both(sb, [C(cmd, PROJ_A_CH), C(cmd, GLOBAL_CH), C(cmd, "thread-1", parent=PROJ_A_CH)])
    assert decisions(out) == ["deny", "allow", "deny"], cmd
    assert "ops-req submit --to global" in out[0]["reason"] and "!approve" in out[0]["reason"]


def test_harmless_commands(sb):
    steps = [C(c, PROJ_A_CH) for c in HARMLESS]
    steps.append({"tool": "run_command", "args": {"command": "sudo   reboot"}, "ch": PROJ_A_CH})
    steps.append({"tool": "run_command", "args": {"Command": "pkill x", "CommandLine": ""}, "ch": PROJ_A_CH})
    out = run_both(sb, steps)
    assert decisions(out) == ["allow"] * len(HARMLESS) + ["deny", "deny"]


def test_shell_writes_into_protected_paths(sb):
    cmds = ["echo x > /srv/prod-app/.env", "cp a.db /srv/prod-db/data/", "rm -rf /srv/prod-db/static",
            "sed -i s/a/b/ /etc/systemd/system/prod-app.service", "sqlite3 /srv/prod-app/app.db 'delete from x'",
            "cat /srv/prod-app/README.md", "tee '/srv/prod-app/x y' < z", "git -C /srv/prod-app reset --hard",
            "echo 'unterminated > /srv/prod-app/a", "mv \"/srv/proj-a/a\" /srv/proj-a/b", "ln -s /srv/prod-db/x ~/y"]
    steps = [C(c, PROJ_C_CH) for c in cmds] + [C(cmds[0], GLOBAL_CH)]
    out = run_both(sb, steps)
    assert decisions(out) == ["deny"] * 5 + ["allow", "deny", "deny", "deny", "allow", "deny", "allow"]
    assert "--action protected_write" in out[0]["reason"]


def test_eco_and_legacy_policies(sb):
    steps = [
        {"tool": "invoke_subagent", "args": {}, "ch": GLOBAL_CH},
        {"tool": "Start_Swarm", "args": {}, "ch": GLOBAL_CH},
        W("/srv/proj-a/x", PROJ_A_CH, "edit_file"),
        {"tool": "view_file", "args": {"Path": "/srv/prod-app/app.py"}, "ch": PROJ_A_CH},
        C("ops-lock list", PROJ_A_CH),
        C("ls; rm -rf /", PROJ_A_CH),
        C("bg-task run --title x -- make", PROJ_A_CH),
        C("git status", PROJ_A_CH),
        C("sudo reboot", GLOBAL_CH),
        {"tool": "", "args": {}, "ch": PROJ_A_CH},
    ]
    out = run_both(sb, steps, setup_with(mode='{"mode": "eco"}'))
    assert decisions(out) == ["deny", "deny", "deny", "allow", "allow", "deny", "allow", "allow", "deny", "deny"]
    out = run_both(sb, steps[2:4], setup_with(mode='{"mode": "exhausted"}'))
    assert decisions(out) == ["deny", "allow"]
    for bad in ("not json", '{"mode": null}', '{"mode": ["eco"]}', '{"other": 1}'):
        run_both(sb, steps[2:4], setup_with(mode=bad))


def test_custom_control_domain(sb):
    own = copy.deepcopy(SAMPLE_OWNERSHIP)
    own["control_domain"] = "proj-c"
    own["domains"]["proj-c"]["can_borrow_mut"] = True
    out = run_both(sb, [C("sudo reboot", GLOBAL_CH), C("sudo reboot", PROJ_C_CH), W("/srv/prod-app/x", GLOBAL_CH),
                        W("/srv/prod-app/x", PROJ_C_CH)], setup_with(own=own))
    assert decisions(out) == ["deny", "allow", "deny", "allow"]
    assert "--to proj-c" in out[0]["reason"]
    # control_domain naming an unknown domain -> nobody is the control domain
    own2 = copy.deepcopy(SAMPLE_OWNERSHIP)
    own2["control_domain"] = "ghost"
    out = run_both(sb, [C("sudo reboot", GLOBAL_CH)], setup_with(own=own2))
    assert decisions(out) == ["deny"]


def test_ownership_edge_cases(sb):
    own = copy.deepcopy(SAMPLE_OWNERSHIP)
    own["domains"]["proj-a"]["owned_paths"].append("/srv/proj-a/nested-b")
    own["domains"]["proj-b"]["owned_paths"].append("/srv/proj-a/nested-b/deeper")
    own["domains"]["bad"] = "not a dict"
    own["domains"][" "] = {"channels": ["777"]}
    own["domains"]["num"] = {"channels": [555, None, ""], "owned_paths": ["/srv/num"], "can_borrow_mut": "yes"}
    own["scratch_paths"] = ["/", "~/scratch", "", "/srv/shared-scratch"]
    steps = [W("/srv/proj-a/nested-b/deeper/x", PROJ_B_CH), W("/srv/proj-a/nested-b/x", PROJ_B_CH),
             W("/srv/proj-c/x", "555"), W("/srv/proj-b/x", "555"), W("/srv/x", "777"),
             W("~/scratch/a", PROJ_C_CH), W("/srv/shared-scratch/a", PROJ_C_CH), W("/tmp/a", PROJ_C_CH)]
    out = run_both(sb, steps, setup_with(own=own))
    assert decisions(out) == ["allow", "deny", "allow", "allow", "deny", "allow", "allow", "deny"]


# ------------------------------------------------------------------ approval gate

def test_grant_consumed_up_to_max_uses(sb):
    grants = [_grant("AP-001", "proj-b", ["/srv/proj-a/shared"], ["write"], max_uses=2)]
    steps = [W("/srv/proj-a/shared/x.py", PROJ_B_CH), W("/srv/proj-a/other.py", PROJ_B_CH),
             W("/srv/proj-a/shared/x.py", PROJ_C_CH), W("/srv/proj-a/shared/y.py", PROJ_B_CH),
             W("/srv/proj-a/shared/z.py", PROJ_B_CH), W("/srv/proj-a/shared/../secret.py", PROJ_B_CH)]
    out = run_both(sb, steps, setup_with(grants=grants))
    assert decisions(out) == ["allow", "deny", "deny", "allow", "deny", "deny"]


def test_protected_and_exec_grants(sb):
    def grants(s: Sandbox) -> list:
        return [_grant("AP-001", "proj-a", ["/srv/prod-app/config"], ["write"]),
                _grant("AP-002", "proj-a", ["/srv/prod-app/config"], ["protected_write"], max_uses=3),
                _grant("AP-003", "proj-a", [str(s.work)], ["exec"], commands=["sudo systemctl restart proj-a-worker"]),
                _grant("AP-004", "proj-a", ["/srv/prod-app"], ["protected_write"])]
    steps = [W("/srv/prod-app/config/a.yml", PROJ_A_CH),
             C("cp x /srv/prod-app/config/b.yml", PROJ_A_CH),
             C("cp /srv/prod-app/config/b.yml /srv/prod-app/config/b.yml", PROJ_A_CH),  # same token twice
             C("sudo systemctl restart proj-a-worker", PROJ_A_CH),
             C("sudo systemctl restart proj-a-worker --now", PROJ_A_CH),
             C("sudo reboot", PROJ_A_CH),
             C("sudo systemctl restart proj-a-worker", PROJ_A_CH, cwd="/"),
             W("/srv/prod-app/x", PROJ_A_CH)]
    out = run_both(sb, steps, setup_with(grants=grants))
    assert decisions(out) == ["allow", "allow", "allow", "allow", "allow", "deny", "deny", "allow"]


def test_approval_never_overrides_lock_or_eco(sb):
    grants = [_grant("AP-001", "proj-b", ["/srv/proj-a"], ["write"], max_uses=1)]
    locks = [_lock("LK-009", "/srv/proj-a", PROJ_A_CH)]
    out = run_both(sb, [W("/srv/proj-a/x", PROJ_B_CH)], setup_with(grants=grants, locks=locks))
    assert decisions(out) == ["deny"] and "LK-009" in out[0]["reason"]
    out = run_both(sb, [W("/srv/proj-a/x", PROJ_B_CH)], setup_with(grants=grants, mode='{"mode": "eco"}'))
    assert decisions(out) == ["deny"]


def test_expired_revoked_and_selection(sb):
    grants = [
        _grant("AP-001", "proj-b", ["/srv/proj-a"], ["write"], ttl=60, age=120),          # expired
        _grant("AP-002", "proj-b", ["/srv/proj-a"], ["write"], status="revoked"),
        _grant("AP-003", "proj-b", ["/srv/proj-a"], ["write"], max_uses=2, used=2),        # used up
        _grant("AP-004", "proj-c", ["/srv/proj-a"], ["write"]),
    ]
    out = run_both(sb, [W("/srv/proj-a/x", PROJ_B_CH), W("/srv/proj-a/x", PROJ_C_CH)], setup_with(grants=grants))
    assert decisions(out) == ["deny", "allow"]
    # narrowest scope wins, then soonest expiry
    grants = [_grant("AP-010", "proj-b", ["/srv/proj-a"], ["write"], ttl=100),
              _grant("AP-011", "proj-b", ["/srv/proj-a/deep"], ["write"], ttl=900),
              _grant("AP-012", "proj-b", ["/srv/proj-a/deep"], ["write"], ttl=300, max_uses=1)]
    run_both(sb, [W("/srv/proj-a/deep/x", PROJ_B_CH)] * 3, setup_with(grants=grants))


def test_multi_path_calls(sb):
    grants = [_grant("AP-001", "proj-b", ["/srv/proj-a/ok"], ["write"], max_uses=5)]
    step = {"tool": "multi_replace_file_content", "args": {"Paths": ["/srv/proj-a/ok/a", "/srv/proj-a/nope/b"]},
            "ch": PROJ_B_CH}
    out = run_both(sb, [step], setup_with(grants=grants))
    assert decisions(out) == ["deny"]
    # both covered but only one use left -> python consumes the first then denies (kept identical)
    grants = [_grant("AP-001", "proj-b", ["/srv/proj-a/ok"], ["write"], max_uses=1)]
    step2 = {"tool": "multi_replace_file_content", "args": {"Paths": ["/srv/proj-a/ok/a", "/srv/proj-a/ok/b"]},
             "ch": PROJ_B_CH}
    out = run_both(sb, [step2], setup_with(grants=grants))
    assert decisions(out) == ["deny"] and "失効" in out[0]["reason"]
    step3 = {"tool": "write_file", "args": {"TargetFile": "/srv/proj-a/ok/a", "Paths": ["/srv/proj-a/ok/a", 7, None],
                                            "path": "  /srv/proj-b/q  "}, "ch": PROJ_B_CH}
    run_both(sb, [step3], setup_with(grants=[_grant("AP-001", "proj-b", ["/srv/proj-a/ok", "/srv/7"], ["write"])]))


def test_broken_approval_stores(sb):
    for raw in ("{broken", "[]", '{"seq": 3}', '{"seq": "x", "grants": 1}', '{"grants": [1, {"grant_id": ""}]}'):
        def setup(s: Sandbox, raw=raw) -> dict:
            default_setup(s)
            (s.state / "approvals.json").write_text(raw)
            return {}
        out = run_both(sb, [W("/srv/proj-a/x", PROJ_B_CH)], setup)
        assert decisions(out) == ["deny"]
    weird = [
        {"grant_id": "AP-001", "domain": "proj-b", "scope_paths": "/srv/proj-a", "scope_actions": ["write"]},  # missing fields
        {**_grant("AP-002", "proj-b", ["/srv/proj-a"], ["write"]), "expires_at": "never"},  # float() fails
        {**_grant("ap-003", "proj-b", ["/srv/proj-a"], ["write"])},                         # lowercase id
        {**_grant("AP-004", "proj-c", ["/srv/proj-a"], ["write"], max_uses="2")},           # str max_uses
        {**_grant("AP-005", "proj-a", ["/srv/proj-b"], ["write"]), "scope_paths": "/x"},    # str scope -> chars
        {**_grant("AP-006", "proj-c", ["/srv/proj-b"], ["write"]), "extra": {"nested": [1.5, True]}},
    ]
    out = run_both(sb, [W("/srv/proj-a/x", PROJ_B_CH), W("/srv/proj-a/x", PROJ_C_CH), W("/srv/proj-b/x", PROJ_A_CH),
                        W("/srv/proj-b/y", PROJ_C_CH)], setup_with(grants=weird))
    assert decisions(out)[0] == "deny"


# ------------------------------------------------------------------ governance

@pytest.mark.parametrize("cmd", [
    "python -m devbridge.approval grant proj-a --path /srv/prod-app",
    "env -u DEVBRIDGE_CHANNEL_ID python3 devbridge/approval.py approve REQ-001",
    "devbridge-approval revoke AP-001",
])
def test_agents_cannot_self_approve(sb, cmd):
    out = run_both(sb, [C(cmd, PROJ_A_CH), C(cmd, GLOBAL_CH)])
    assert decisions(out) == ["deny", "deny"] and all("オーナー専用" in o["reason"] for o in out)


def test_governance_files_are_write_protected(sb):
    st = sb.state
    steps = []
    for ch in (PROJ_A_CH, GLOBAL_CH):
        for f in ("approvals.json", "audit.jsonl", "approvals.json.lock", "audit.jsonl.1", "approvals.json.lock/x"):
            steps.append(W(str(st / f), ch))
        steps.append(C(f"echo '{{}}' > {st}/approvals.json", ch))
        steps.append(C(f"rm {st}/audit.jsonl", ch))
    steps.append({**W(str(sb.base / "custom-approvals.json"), GLOBAL_CH),
                  "env": {"DEVBRIDGE_APPROVALS_FILE": str(sb.base / "custom-approvals.json")}})
    steps.append({**W(str(sb.base / "custom-audit.jsonl"), GLOBAL_CH),
                  "env": {"DEVBRIDGE_AUDIT_FILE": str(sb.base / "custom-audit.jsonl")}})
    out = run_both(sb, steps)
    assert set(decisions(out)) == {"deny"}
    assert "governance" in out[0]["reason"]


# ------------------------------------------------------------------ audit / logging / robustness

def test_audit_masking_and_logs(sb):
    grants = [_grant("AP-001", "proj-b", ["/srv/proj-a"], ["write"])]
    steps = [
        {"tool": "write_file", "args": {"TargetFile": "/srv/proj-a/x", "CodeContent": "API_KEY=sk-ant-abcdefghijklmnopqrstuvwx"},
         "ch": PROJ_B_CH, "env": {"DEVBRIDGE_CHANNEL_NAME": "#main"}},
        W("/srv/proj-a/x", PROJ_C_CH),
        {"tool": "view_file", "args": {"Path": "/x"}, "ch": PROJ_C_CH},
        C("curl -H 'Authorization: Bearer abcdefghijklmnop' https://u:pw@example.com/ > /srv/proj-a/o", GLOBAL_CH),
        C("TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123 ./deploy --password=hunter2 && sudo true", PROJ_A_CH),
        C("echo " + "x" * 700, PROJ_A_CH),
        C("ap\u0131_key=sekret1 \u017fecret: sekret2 日本語 \u0131 > /srv/proj-a/f", PROJ_A_CH),
        {"tool": "edit_file", "args": {"TargetFile": "/srv/prod-app/README.md"}, "ch": GLOBAL_CH,
         "env": {"DEVBRIDGE_CHANNEL_NAME": ""}},
        {"tool": "weird_tool", "args": {"zeta": 1, "alpha": 2, "Ωmega": 3}, "ch": PROJ_C_CH},
    ]
    run_both(sb, steps, setup_with(grants=grants))
    text = (sb.state / "audit.jsonl").read_text()
    assert "sk-ant" not in text and "hunter2" not in text and "ghp_abc" not in text and "sekret" not in text
    kinds = [(e["event_type"], e["decision"]) for e in _read_jsonl(sb.state / "audit.jsonl", "ts")]
    assert ("approval", "consume") in kinds and ("access", "warn") in kinds


def test_audit_rotation_and_disabled_layers(sb):
    def setup(s: Sandbox) -> dict:
        default_setup(s, grants=[_grant("AP-001", "proj-b", ["/srv/proj-a"], ["write"])])
        (s.state / "audit.jsonl").write_text('{"old": 1}\n' * 5)
        return {"DEVBRIDGE_AUDIT_MAX_BYTES": "20"}
    run_both(sb, [W("/srv/proj-a/x", PROJ_B_CH), W("/srv/proj-b/x", PROJ_B_CH)], setup)
    assert (sb.state / "audit.jsonl.1").exists()
    # malformed MAX_BYTES / TZ offset -> python cannot import approval/audit: no grants, no audit
    for env in ({"DEVBRIDGE_AUDIT_MAX_BYTES": "lots"}, {"DEVBRIDGE_TZ_OFFSET_HOURS": "99"}):
        out = run_both(sb, [W("/srv/proj-a/x", PROJ_B_CH)],
                       setup_with(grants=[_grant("AP-001", "proj-b", ["/srv/proj-a"], ["write"])], env=env))
        assert decisions(out) == ["deny"]


def test_interactive_bypass_and_bad_input(sb):
    steps = [
        {**C("sudo reboot", None)},
        {**C("sudo reboot", "")},
        {"raw": "not json", "ch": PROJ_A_CH},
        {"raw": "", "ch": PROJ_A_CH},
        {"raw": b"\xff\xfe", "ch": PROJ_A_CH},
        {"raw": '{"toolCall": null}', "ch": PROJ_A_CH},
        {"raw": '{"toolCall": {"name": 123, "args": [1]}}', "ch": PROJ_A_CH},
        {"raw": '{"toolCall": {"name": "run_command", "args": {"CommandLine": ["sudo", "reboot"]}}}', "ch": PROJ_A_CH},
        {"raw": '{"toolCall": {"name": "write_file", "args": {"TargetFile": 5}}}', "ch": PROJ_A_CH},
    ]
    out = run_both(sb, steps)
    assert decisions(out)[:6] == ["allow"] * 6
    assert decisions(out)[7] == "deny"


def test_survives_broken_ownership_and_unwritable_state(sb):
    steps = [
        {"tool": "invoke_subagent", "args": {}, "ch": GLOBAL_CH, "env": {"DEVBRIDGE_OWNERSHIP_FILE": str(sb.base / "none.json")}},
        {**W("/srv/x", GLOBAL_CH), "env": {"DEVBRIDGE_OWNERSHIP_FILE": str(sb.base / "none.json")}},
        {**W("/tmp/x", GLOBAL_CH), "env": {"DEVBRIDGE_OWNERSHIP_FILE": str(sb.base / "none.json"),
                                            "DEVBRIDGE_GLOBAL_CHANNEL_ID": f" {GLOBAL_CH} ,x"}},
        {**C("sudo reboot", GLOBAL_CH), "env": {"DEVBRIDGE_OWNERSHIP_FILE": str(sb.base / "none.json"),
                                                 "DEVBRIDGE_GLOBAL_CHANNEL_ID": GLOBAL_CH}},
        {**W("/srv/proj-b/x", PROJ_B_CH), "env": {"DEVBRIDGE_AUDIT_FILE": "/proc/forbidden/audit.jsonl",
                                                    "DEVBRIDGE_APPROVALS_FILE": "/proc/forbidden/approvals.json"}},
        {**W("/srv/proj-a/x", PROJ_B_CH), "env": {"DEVBRIDGE_AUDIT_FILE": "/proc/forbidden/audit.jsonl",
                                                    "DEVBRIDGE_APPROVALS_FILE": "/proc/forbidden/approvals.json"}},
    ]
    out = run_both(sb, steps)
    assert decisions(out) == ["deny", "deny", "allow", "allow", "allow", "deny"]

    def broken(s: Sandbox) -> dict:
        s.own_file.write_text("{oops")
        return {}
    run_both(sb, [W("/srv/x", GLOBAL_CH)], broken)

    def readonly_state(s: Sandbox) -> dict:
        default_setup(s)
        return {"DEVBRIDGE_STATE_DIR": "/proc/forbidden/state"}
    out = run_both(sb, [W("/srv/proj-a/x", PROJ_B_CH), W("/srv/proj-b/x", PROJ_B_CH)], readonly_state)
    assert decisions(out) == ["deny", "allow"]


def test_rust_guard_fails_closed_on_nul_paths(sb):
    """Python crashes (ValueError: embedded null byte); the guard denies instead (documented deviation)."""
    default_setup(sb)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(sb.home), "DEVBRIDGE_OWNERSHIP_FILE": str(sb.own_file),
           "DEVBRIDGE_STATE_DIR": str(sb.state), "DEVBRIDGE_CHANNEL_ID": PROJ_A_CH}
    payload = json.dumps({"toolCall": {"name": "write_file", "args": {"TargetFile": "/srv/proj-a/x\u0000y"}}})
    r = subprocess.run([str(GUARD)], input=payload, capture_output=True, text=True, env=env, timeout=10)
    assert r.returncode == 0 and json.loads(r.stdout)["decision"] == "deny"
    for raw in ("[1, 2]", '{"toolCall": "x"}'):  # python raises AttributeError here
        r = subprocess.run([str(GUARD)], input=raw, capture_output=True, text=True, env=env, timeout=10)
        assert r.returncode == 0 and json.loads(r.stdout) == {}
    # neon-mode.json holding a non-object: python raises AttributeError, the guard falls back to "normal"
    sb.state.mkdir(parents=True, exist_ok=True)
    (sb.state / "neon-mode.json").write_text('["eco"]')
    payload = json.dumps({"toolCall": {"name": "write_file", "args": {"TargetFile": "/srv/proj-a/x"}}})
    r = subprocess.run([str(GUARD)], input=payload, capture_output=True, text=True, env=env, timeout=10)
    assert r.returncode == 0 and json.loads(r.stdout) == {}


# ------------------------------------------------------------------ randomized command parity

_FRAGS = ["sudo", "systemctl", "restart", "stop", "status", "crontab", "-l", "-e", "-L", "pkill", "kill", "-9",
          "echo", "x", ">", ">>", "|", ";", "&&", "$(", ")", "`", "'", '"', "cp", "rm", "-rf", "mv", "tee", "sed", "-i",
          "git", "commit", "push", "-C", "/srv/prod-app/a", "/srv/prod-db", "/srv/proj-a/b", "~/x", "/tmp/y",
          "/etc/systemd/system/prod-app.service", "then", "do", "env", "nohup", "timeout", "5", "xargs", "docker",
          "rm", "apt", "install", "ufw", "reboot", "devbridge-approval", "grant", "ls", "cat", "\\", "sqlite3",
          "chmod", "ln", "rsync", "install", "doas", "su", "-", "service", "nginx", "reload", "bash", "-c",
          "日本語", "/srv/prod-app/日本", "ſudo", "KILLALL", "crontab\u3000-l", "(", "'/srv/prod-db/a b'", "#",
          "a=b", "/srv/proj-a/../prod-app", "~root/x", "~nobody-such-user/x", "./rel", "../up"]


def test_randomized_command_parity(sb):
    rnd = random.Random(20261226)
    cmds = []
    for _ in range(60):
        n = rnd.randint(1, 7)
        parts = [rnd.choice(_FRAGS) for _ in range(n)]
        cmds.append(rnd.choice([" ", "", " "]).join(parts) if rnd.random() < 0.2 else " ".join(parts))
    default_setup(sb)

    def one(cmd_ch):
        cmd, ch = cmd_ch
        res = []
        for argv in ([PYTHON, "-I", str(HOOK)], [str(GUARD)]):
            env = {"PATH": "/usr/bin:/bin", "HOME": str(sb.home), "DEVBRIDGE_OWNERSHIP_FILE": str(sb.own_file),
                   "DEVBRIDGE_STATE_DIR": str(sb.base / "fuzz-state"), "DEVBRIDGE_CHANNEL_ID": ch,
                   "DEVBRIDGE_AUDIT_FILE": "/proc/forbidden/a", "DEVBRIDGE_APPROVALS_FILE": "/proc/forbidden/b"}
            payload = json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
            r = subprocess.run(argv, input=payload, capture_output=True, text=True, env=env, cwd=str(sb.work), timeout=30)
            res.append((r.returncode, r.stdout))
        return cmd, ch, res

    jobs = [(c, ch) for c in cmds for ch in (PROJ_A_CH, GLOBAL_CH)]
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        for cmd, ch, (py, rs) in ex.map(one, jobs):
            assert py == rs, (cmd, ch, py, rs)


def test_randomized_path_parity(sb):
    """Random write targets (traversal, `~`, symlinks, relative) for every domain."""
    o = sb.fs_ownership()
    b = sb.base
    (b / "srv/proj-a/esc").symlink_to(b / "srv/prod-app")
    (b / "srv/proj-b/back").symlink_to("../proj-a")
    (b / "srv/proj-a/abs").symlink_to("/srv")
    sb.own_file.write_text(json.dumps(o))
    rnd = random.Random(42)
    segs = ["srv", "proj-a", "proj-b", "prod-app", "prod-db", "opt", "proj-c", "esc", "back", "abs", "config",
            "..", ".", "", "x.py", "日本", "ctl-bridge", "etc", "systemd"]
    roots = [str(b), str(b / "srv"), "~", "", "/srv", "/tmp", str(b / "srv/proj-a")]
    jobs = []
    for _ in range(70):
        path = rnd.choice(roots) + "/" + "/".join(rnd.choice(segs) for _ in range(rnd.randint(1, 5)))
        if rnd.random() < 0.2:
            path = path.lstrip("/")  # relative to cwd
        jobs += [(path, ch) for ch in (PROJ_A_CH, PROJ_B_CH, GLOBAL_CH, PROJ_C_CH)]

    def one(job):
        path, ch = job
        res = []
        for argv in ([PYTHON, "-I", str(HOOK)], [str(GUARD)]):
            env = {"PATH": "/usr/bin:/bin", "HOME": str(sb.home), "DEVBRIDGE_OWNERSHIP_FILE": str(sb.own_file),
                   "DEVBRIDGE_STATE_DIR": str(b / "fuzz-state"), "DEVBRIDGE_CHANNEL_ID": ch,
                   "DEVBRIDGE_AUDIT_FILE": "/proc/forbidden/a", "DEVBRIDGE_APPROVALS_FILE": "/proc/forbidden/b"}
            payload = json.dumps({"toolCall": {"name": "edit_file", "args": {"TargetFile": path}}})
            r = subprocess.run(argv, input=payload, capture_output=True, text=True, env=env,
                               cwd=str(b / "srv/proj-a"), timeout=30)
            res.append((r.returncode, r.stdout))
        return path, ch, res

    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        for path, ch, (py, rs) in ex.map(one, jobs):
            assert py == rs, (path, ch, py, rs)
