"""Fault-injection QA for devbridge.bg_jobs with real detached processes."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from devbridge import bg_jobs as bj
from devbridge.common import pid_alive

PY = sys.executable


@pytest.fixture
def bg(state_files, monkeypatch):
    monkeypatch.setenv("DEVBRIDGE_BG_HEARTBEAT_SEC", "0.2")
    monkeypatch.setattr(bj, "HEARTBEAT_SEC", 0.2)
    return state_files["dir"]


def wait_for(pred, timeout=15.0, step=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = pred()
        if v:
            return v
        time.sleep(step)
    raise AssertionError("condition not met in time")


def job(job_id):
    return bj.get_jobs([job_id], reconcile=False)[job_id]


def status_is(job_id, *sts, reconcile=True):
    return lambda: bj.get_jobs([job_id], reconcile=reconcile)[job_id]["status"] in sts


def start(cwd, code, **kw):
    kw.setdefault("channel_id", "ch")
    kw.setdefault("title", "t")
    return bj.start_job(command=[PY, "-c", code], cwd=cwd, **kw)


# ── state machine ────────────────────────────────────────────────────────────


def test_transition_table_is_strict():
    j = {"id": "x", "status": "queued", "notify": True}
    assert not bj._transition(j, "done")  # queued -> done is illegal (must run first)
    assert bj._transition(j, "running") and bj._transition(j, "verifying") and bj._transition(j, "done")
    for st in ("running", "failed", "stalled", "killed", "queued"):
        assert not bj._transition(j, st)  # terminal is absorbing
    assert [h["to"] for h in j["history"]] == ["running", "verifying", "done"]
    assert j["notified"] is False


def test_lifecycle_queued_running_done_with_metadata(bg):
    j = start(bg, "print('hi')", max_retries=2, backend="b1", worktree_path="/tmp/wt")
    assert j["status"] in ("queued", "running", "done") and j["attempt"] == 1
    wait_for(status_is(j["id"], "done"))
    d = job(j["id"])
    assert [h["to"] for h in d["history"]] == ["running", "done"]
    assert d["exit_code"] == 0 and d["backend_used"] == "b1" and d["worktree_path"] == "/tmp/wt"
    assert d["max_retries"] == 2 and d["retry_of"] is None and d["pid_start"] and d["worker_start"]
    assert bj.backend_status()["b1"]["fails"] == 0


def test_verify_gate_pass_and_fail(bg):
    ok = start(bg, "print('built')", verify_cmd="exit 0")
    ng = start(bg, "print('built')", verify_cmd=[PY, "-c", "import sys; print('2 tests failed'); sys.exit(1)"])
    wait_for(status_is(ok["id"], "done"))
    wait_for(status_is(ng["id"], "failed"))
    a, b = job(ok["id"]), job(ng["id"])
    assert [h["to"] for h in a["history"]] == ["running", "verifying", "done"] and a["verification_status"] == "pass"
    assert b["verification_status"] == "fail" and b["end_reason"] == "verification failed" and b["exit_code"] == 0
    assert "2 tests failed" in b["summary"]
    assert "検証NG" in bj.format_plain_completion(b)


def test_command_not_found_fails_cleanly(bg):
    j = bj.start_job(channel_id="ch", title="t", command=["/nonexistent/binary-xyz"], cwd=bg)
    wait_for(status_is(j["id"], "failed"))
    assert job(j["id"])["exit_code"] == 127


# ── liveness: zombies, pid reuse, EPERM ─────────────────────────────────────


def test_proc_alive_detects_zombie_where_kill0_lies():
    p = subprocess.Popen([PY, "-c", "pass"])
    wait_for(lambda: (bj._proc_stat(p.pid) or ("?",))[0] == "Z")
    assert pid_alive(p.pid) is True  # legacy check: zombie looks alive forever (defect)
    assert bj.proc_alive(p.pid) is False
    p.wait()


def test_proc_alive_detects_pid_reuse_and_eperm():
    me = os.getpid()
    start_t = bj.proc_start_time(me)
    assert bj.proc_alive(me, start_t)
    assert not bj.proc_alive(me, start_t + 1)  # same pid, different process => recycled
    if os.geteuid() != 0:
        assert pid_alive(1) is False  # legacy: EPERM on a live foreign pid treated as dead (defect)
    assert bj.proc_alive(1) is True


# ── stall / timeout / orphan / crash ────────────────────────────────────────


def test_silent_hang_is_marked_stalled_and_killed(bg):
    j = start(bg, "import time; time.sleep(60)", stall_timeout_sec=0.6)
    wait_for(status_is(j["id"], "running", reconcile=False))
    pid = wait_for(lambda: job(j["id"]).get("pid"))
    time.sleep(0.8)
    events = bj.reconcile_jobs()
    assert any(e["job_id"] == j["id"] and e["to"] == "stalled" for e in events)
    wait_for(lambda: not bj.proc_alive(pid))
    d = job(j["id"])
    assert d["status"] == "stalled" and d["notified"] is False and "no progress" in d["end_reason"]
    assert "stalled" in Path(d["log_path"]).read_text()
    # the worker observes the kill but must NOT overwrite the verdict (no done/failed flip, no double notify)
    time.sleep(0.6)
    assert job(j["id"])["status"] == "stalled"
    assert len(bj.claim_unnotified_jobs("ch")) == 1 and bj.claim_unnotified_jobs("ch") == []


def test_chatty_job_is_not_stalled(bg):
    j = start(bg, "import time\nfor i in range(12):\n print(i, flush=True); time.sleep(0.1)", stall_timeout_sec=0.5)
    for _ in range(10):
        bj.reconcile_jobs()
        time.sleep(0.1)
    wait_for(status_is(j["id"], "done"))


def test_hard_timeout(bg):
    j = start(bg, "import time\nwhile True:\n print('.', flush=True); time.sleep(0.05)", timeout_sec=0.5, stall_timeout_sec=0)
    wait_for(lambda: job(j["id"]).get("pid"))
    time.sleep(0.6)
    wait_for(status_is(j["id"], "stalled"))
    assert job(j["id"])["end_reason"].startswith("timeout")


def test_worker_crash_orphan_retracked_then_vanish_detected(bg):
    j = start(bg, "import time; time.sleep(1.2); print('child done')")
    d = wait_for(lambda: (lambda x: x if x.get("pid") else None)(job(j["id"])))
    os.kill(d["worker_pid"], signal.SIGKILL)  # worker OOM-killed, command keeps running
    wait_for(lambda: not bj.proc_alive(d["worker_pid"], d["worker_start"]))
    bj.reconcile_jobs()
    d2 = job(j["id"])
    assert d2["status"] == "running" and d2["orphaned"]  # not falsely failed while the command lives
    wait_for(status_is(j["id"], "failed"))
    assert "vanished" in job(j["id"])["end_reason"]


def test_launch_lost_queued_job_fails_after_grace(bg):
    with bj._locked_jobs() as data:
        data["jobs"].append({"id": "bg-ghost", "channel_id": "ch", "title": "ghost", "status": "queued",
                             "created_at": time.time() - 3600, "worker_pid": None, "notify": True, "notified": False,
                             "log_path": str(bg / "nope.log")})
    bj.reconcile_jobs()
    d = job("bg-ghost")
    assert d["status"] == "failed" and d["end_reason"] == "launch lost"


def test_kill_is_final_even_if_worker_reports_later(bg):
    j = start(bg, "import time; time.sleep(30)")
    wait_for(lambda: job(j["id"]).get("pid"))
    ok, _ = bj.kill_job(j["id"])
    assert ok
    wait_for(lambda: job(j["id"]).get("exit_code") is not None)  # worker finished its bookkeeping
    d = job(j["id"])
    assert d["status"] == "killed" and d["notified"] is True
    ok2, msg = bj.kill_job(j["id"])
    assert not ok2 and "killed" in msg


# ── daemon restart ──────────────────────────────────────────────────────────


def test_daemon_restart_keeps_running_jobs_and_retracks(bg):
    j = start(bg, "import time; time.sleep(1.0); print('survived')")
    wait_for(lambda: job(j["id"]).get("pid"))
    # Simulate exit 42: the launcher forgets its in-memory children; all knowledge comes from disk.
    bj._CHILDREN.clear()
    for _ in range(5):
        bj.reconcile_jobs()
        assert job(j["id"])["status"] in ("running", "done")
        time.sleep(0.05)
    wait_for(status_is(j["id"], "done"))
    assert "survived" in job(j["id"])["summary"]


# ── notification batching / leases ──────────────────────────────────────────


def test_claim_batch_coalesces_near_simultaneous_completions(bg):
    fast = [start(bg, f"print('r{i}')", channel_id="chB", title=f"r{i}") for i in range(3)]
    slow = start(bg, "import time; time.sleep(1.0); print('slow')", channel_id="chB", title="slow")
    other = start(bg, "print('o')", channel_id="chC", title="other")
    for j in fast + [other]:
        wait_for(status_is(j["id"], "done"))
    now = time.time()
    held = bj.claim_unnotified_batch(settle_sec=30, max_hold_sec=60, now=now)
    assert "chB" not in held  # slow sibling still running and within quiet window -> hold
    assert [x["id"] for x in held["chC"]] == [other["id"]]  # nothing else active -> immediate
    wait_for(status_is(slow["id"], "done"))
    got = bj.claim_unnotified_batch(settle_sec=30, max_hold_sec=60)
    assert sorted(x["id"] for x in got["chB"]) == sorted(j["id"] for j in fast + [slow])  # ONE batch of 4
    prompt = bj.format_bg_completion_prompt(got["chB"])
    assert "4 件" in prompt and "slow" in prompt


def test_claim_batch_max_hold_releases_even_while_siblings_run(bg):
    a = start(bg, "print('a')", channel_id="chD")
    start(bg, "import time; time.sleep(5)", channel_id="chD")
    wait_for(status_is(a["id"], "done"))
    assert bj.claim_unnotified_batch(settle_sec=999, max_hold_sec=999) == {}
    got = bj.claim_unnotified_batch(settle_sec=999, max_hold_sec=10, now=time.time() + 11)
    assert [x["id"] for x in got["chD"]] == [a["id"]]


def test_lease_redelivers_after_crash_and_ack_is_final(bg):
    a = start(bg, "print('a')", channel_id="chE")
    wait_for(status_is(a["id"], "done"))
    t0 = time.time()
    assert len(bj.claim_unnotified_batch("chE", lease_sec=60, now=t0)["chE"]) == 1
    assert bj.claim_unnotified_batch("chE", lease_sec=60, now=t0 + 1) == {}  # leased: no double post
    assert bj.claim_unnotified_jobs("chE") == []  # legacy path respects the lease too
    # daemon died (exit 42) before ack -> lease expires -> redelivered, not lost
    again = bj.claim_unnotified_batch("chE", lease_sec=60, now=t0 + 61)
    assert [x["id"] for x in again["chE"]] == [a["id"]]
    assert bj.ack_notified([a["id"]]) == 1
    assert bj.claim_unnotified_batch("chE", now=t0 + 9999) == {}


def test_concurrent_claimers_deliver_each_job_exactly_once(bg):
    js = [start(bg, f"import time; time.sleep({0.05 * (i % 5)}); print({i})", channel_id=f"chS{i % 3}") for i in range(12)]
    delivered: list[str] = []
    lock = threading.Lock()
    stop = threading.Event()

    def claimer():
        while not stop.is_set():
            got = bj.claim_unnotified_batch(settle_sec=0)
            ids = [x["id"] for batch in got.values() for x in batch]
            bj.ack_notified(ids)
            with lock:
                delivered.extend(ids)

    ts = [threading.Thread(target=claimer) for _ in range(6)]
    for t in ts:
        t.start()
    try:
        wait_for(lambda: len(set(delivered)) == len(js), timeout=30)
        time.sleep(0.3)
    finally:
        stop.set()
        for t in ts:
            t.join()
    assert sorted(delivered) == sorted(j["id"] for j in js)  # no loss, no duplicates


# ── retries & backend rotation ──────────────────────────────────────────────


def test_auto_retry_until_success_and_only_final_notified(bg):
    flag = bg / "flag"
    code = f"import pathlib,sys; p=pathlib.Path(r'{flag}'); n=int(p.read_text()) if p.exists() else 0; p.write_text(str(n+1)); sys.exit(0 if n>=1 else 3)"
    j = start(bg, code, channel_id="chR", max_retries=2, auto_retry=True)
    wait_for(status_is(j["id"], "failed"))
    claimed = bj.claim_unnotified_jobs("chR")  # triggers reserve + relaunch
    assert claimed == []  # intermediate failure is not echoed
    retry_id = wait_for(lambda: (lambda r: r if r not in (None, "pending") else None)(job(j["id"]).get("retried_by")))
    wait_for(status_is(retry_id, "done"))
    r = job(retry_id)
    assert r["attempt"] == 2 and r["retry_of"] == j["id"]
    got = bj.claim_unnotified_jobs("chR")
    assert [x["id"] for x in got] == [retry_id]


def test_retry_respects_max_and_is_single_shot(bg):
    j = start(bg, "import sys; sys.exit(1)", max_retries=0)
    wait_for(status_is(j["id"], "failed"))
    r1 = bj.retry_job(j["id"])
    assert r1 and r1["attempt"] == 2
    assert bj.retry_job(j["id"]) is None  # already retried: no duplicate
    wait_for(status_is(r1["id"], "failed"))
    assert not bj._retry_eligible(job(r1["id"]))  # attempt 2 > max_retries 0


def test_backend_cooldown_and_round_robin(bg):
    now = 1000.0
    assert bj.pick_backend(["a", "b", "c"], now=now) == "a"
    assert bj.pick_backend(["a", "b", "c"], now=now + 1) == "b"
    assert bj.pick_backend(["a", "b", "c"], now=now + 2) == "c"
    assert bj.pick_backend(["a", "b", "c"], now=now + 3) == "a"
    with bj._locked_jobs() as data:
        bj._record_backend(data, "b", ok=False, now=now + 3)
        bj._record_backend(data, "b", ok=False, now=now + 3)
    assert bj.backend_status()["b"]["cooldown_until"] == pytest.approx(now + 3 + 120)
    picks = {bj.pick_backend(["a", "b", "c"], now=now + 4 + i) for i in range(4)}
    assert "b" not in picks
    assert bj.pick_backend(["a", "c"], avoid=["a"], now=now + 10) == "c"
    with bj._locked_jobs() as data:
        for name in ("a", "c"):
            bj._record_backend(data, name, ok=False, now=now + 10)
    assert bj.pick_backend(["a", "b", "c"], now=now + 11) == "a"  # all cooling -> soonest to recover (a: +60s, b: +120s)
    bj.record_backend_result("b", True)
    assert bj.backend_status()["b"]["fails"] == 0


def test_failed_job_puts_backend_in_cooldown(bg):
    j = start(bg, "import sys; sys.exit(2)", backend="flaky")
    wait_for(status_is(j["id"], "failed"))
    assert bj.backend_status()["flaky"]["fails"] == 1


# ── registry hygiene ────────────────────────────────────────────────────────


def test_trim_never_drops_pinned_jobs(bg, monkeypatch):
    monkeypatch.setattr(bj, "MAX_STORED_JOBS", 10)
    jobs = []
    for i in range(30):
        st = "done"
        jobs.append({"id": f"j{i}", "status": st, "notify": True, "notified": i % 3 != 0, "loop_id": "L" if i == 1 else None})
    jobs.append({"id": "jrun", "status": "running"})
    kept = {j["id"] for j in bj._trim(jobs)}
    must = {f"j{i}" for i in range(0, 30, 3)} | {"j1", "jrun"}
    assert must <= kept
    # pinned-overflow case: previously `others[-0:]` kept *everything*
    many = [{"id": f"r{i}", "status": "running"} for i in range(12)] + [{"id": f"d{i}", "status": "done", "notified": True} for i in range(5)]
    kept2 = {j["id"] for j in bj._trim(many)}
    assert kept2 == {f"r{i}" for i in range(12)}


def test_concurrent_registry_writes_do_not_corrupt(bg):
    errors = []

    def writer(k):
        try:
            for i in range(25):
                with bj._locked_jobs() as data:
                    data["jobs"].append({"id": f"w{k}-{i}", "status": "done", "notified": True, "channel_id": "x"})
                bj.list_jobs(limit=5)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    ts = [threading.Thread(target=writer, args=(k,)) for k in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors
    import json

    data = json.loads(bj.BG_JOBS_FILE.read_text())
    assert len(data["jobs"]) == bj.MAX_STORED_JOBS


def test_legacy_api_compat(bg):
    j = start(bg, "print('hello compat')", channel_id="chL", notify=True)
    wait_for(status_is(j["id"], "done"))
    assert "hello compat" in bj.consume_bg_context("chL")
    assert bj.claim_unnotified_jobs("chL") == []  # context injection already reported it
    assert "DONE" in bj.format_jobs_list("chL")
