"""QA for devbridge.loop_engine: slot refill, breaker, quota pause/resume, restart, races, DAG."""
from __future__ import annotations

import json
import random
import re
import sys
import threading
import time
from collections import Counter

import pytest

from devbridge import loop_engine as le
from devbridge.common import display_width


class FakeJobs:
    """Thread-safe in-memory JobBackend with full launch accounting."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.jobs: dict[str, dict] = {}
        self.launches: list[dict] = []
        self.killed: list[str] = []
        self.collected: set[str] = set()
        self.fail_launch = False
        self.max_active_by_loop: Counter = Counter()
        self.seq = 0

    # JobBackend protocol
    def get_jobs(self, ids):
        with self.lock:
            return {i: dict(self.jobs[i]) for i in ids if i in self.jobs}

    def find_by_token(self, token):
        with self.lock:
            return next((dict(j) for j in self.jobs.values() if j["dispatch_token"] == token), None)

    def launch(self, loop, task, *, token, backend):
        if self.fail_launch:
            raise RuntimeError("spawn failed")
        with self.lock:
            self.seq += 1
            jid = f"job{self.seq}"
            self.jobs[jid] = {
                "id": jid, "status": "running", "dispatch_token": token, "loop_id": loop.loop_id,
                "task_id": task.task_id, "backend_used": backend, "attempt": task.attempts,
                "fix_context": task.fix_context, "verification_status": None, "summary": "",
            }
            self.launches.append({"job": jid, "task": task.task_id, "loop": loop.loop_id, "token": token, "backend": backend})
            active = sum(1 for j in self.jobs.values() if j["loop_id"] == loop.loop_id and j["status"] in le.JOB_ACTIVE)
            self.max_active_by_loop[loop.loop_id] = max(self.max_active_by_loop[loop.loop_id], active)
            return dict(self.jobs[jid])

    def kill(self, job_id):
        with self.lock:
            self.killed.append(job_id)
            if self.jobs[job_id]["status"] in le.JOB_ACTIVE:
                self.jobs[job_id].update(status="killed", end_reason="loop stopped")

    def mark_collected(self, ids):
        with self.lock:
            self.collected.update(ids)

    def pick_backend(self, candidates, avoid):
        pool = [c for c in candidates if c not in avoid] or list(candidates)
        return pool[0]

    # test helpers
    def finish(self, job_id, status="done", **extra):
        with self.lock:
            self.jobs[job_id].update(status=status, **extra)

    def active(self, loop_id=None):
        with self.lock:
            return [j for j in self.jobs.values() if j["status"] in le.JOB_ACTIVE and (loop_id is None or j["loop_id"] == loop_id)]


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


@pytest.fixture
def env(tmp_path):
    jobs = FakeJobs()
    clock = Clock()
    mode = {"m": "normal"}

    def make():
        return le.LoopEngine(state_file=tmp_path / "loops.json", jobs=jobs, quota=lambda: mode["m"], clock=clock)

    return {"jobs": jobs, "clock": clock, "mode": mode, "make": make, "eng": make(), "dir": tmp_path}


def tasks(n, prefix="t"):
    return [{"task_id": f"{prefix}{i}", "prompt": f"do {i}"} for i in range(n)]


# ── 1. parallel slot refill ─────────────────────────────────────────────────


def test_four_parallel_two_finish_immediately_refilled(env):
    eng, jobs = env["eng"], env["jobs"]
    lp = eng.create_loop(channel_id="c1", goal="research", target_concurrency=4, tasks=tasks(8))
    plans = eng.tick("c1")
    assert [p.available_slots for p in plans] == [4]
    assert len(jobs.active(lp.loop_id)) == 4

    first_two = [l["job"] for l in jobs.launches[:2]]
    for j in first_two:
        jobs.finish(j)
    plan = eng.tick("c1")[0]
    assert plan.available_slots == 2 and len(plan.dispatch) == 2
    assert len(jobs.active(lp.loop_id)) == 4  # parallelism held at target
    assert set(first_two) <= jobs.collected

    # drain everything; concurrency is never exceeded and every task runs exactly once
    for _ in range(10):
        for j in jobs.active(lp.loop_id):
            jobs.finish(j["id"])
        eng.tick("c1")
    final = eng.get(lp.loop_id)
    assert final.status == "completed"
    assert final.counts()[le.T_DONE] == 8
    assert jobs.max_active_by_loop[lp.loop_id] == 4
    assert Counter(l["task"] for l in jobs.launches) == Counter({f"t{i}": 1 for i in range(8)})


def test_empty_backlog_auto_replenish_requests_commander_never_silent(env):
    eng, jobs, clock = env["eng"], env["jobs"], env["clock"]
    lp = eng.create_loop(channel_id="c1", goal="find 10 papers", target_concurrency=4, tasks=tasks(4),
                         auto_replenish=True, replenish_cooldown_sec=300, max_replenish_requests=3)
    eng.tick("c1")
    for j in jobs.active():
        jobs.finish(j["id"])
    # The original incident: all 4 done -> previously nothing happened for hours.
    plan = eng.tick("c1")[0]
    assert plan.replenish == 4 and plan.status == "active"
    out = eng.claim_outbox("c1")
    assert [m["kind"] for m in out] == ["replenish"] and out[0]["count"] == 4
    assert "!loop add" in le.format_outbox_prompt(out)
    # cooldown: no spam
    plan = eng.tick("c1")[0]
    assert plan.replenish == 0 and "cooldown" in plan.waiting_reason
    # commander answers -> slots refilled, streak reset
    eng.add_tasks(lp.loop_id, tasks(2, "n"))
    plan = eng.tick("c1")[0]
    assert len(plan.dispatch) == 2 and plan.replenish == 2  # 2 more requested for remaining slots
    assert eng.get(lp.loop_id).replenish_streak == 1


def test_replenish_cap_trips_and_escalates(env):
    eng, clock = env["eng"], env["clock"]
    lp = eng.create_loop(channel_id="c1", goal="g", target_concurrency=2, auto_replenish=True,
                         replenish_cooldown_sec=60, max_replenish_requests=2)
    kinds = []
    for _ in range(4):
        eng.tick("c1")
        kinds += [m["kind"] for m in eng.claim_outbox("c1")]
        clock.advance(61)
    assert kinds == ["replenish", "replenish", "escalate"]
    assert eng.get(lp.loop_id).status == "tripped"


def test_completed_without_auto_replenish(env):
    eng, jobs = env["eng"], env["jobs"]
    lp = eng.create_loop(channel_id="c1", goal="g", target_concurrency=2, tasks=tasks(2))
    eng.tick("c1")
    for j in jobs.active():
        jobs.finish(j["id"])
    plan = eng.tick("c1")[0]
    assert plan.completed and eng.get(lp.loop_id).status == "completed"
    assert [m["kind"] for m in eng.claim_outbox()] == ["completed"]
    # adding tasks re-activates
    eng.add_tasks(lp.loop_id, tasks(1, "x"))
    assert eng.get(lp.loop_id).status == "active"
    assert len(eng.tick("c1")[0].dispatch) == 1


# ── 2. hang / zombie -> retry -> circuit breaker ────────────────────────────


def test_stalled_job_is_retried_on_other_backend_then_breaker_trips(env):
    eng, jobs = env["eng"], env["jobs"]
    lp = eng.create_loop(channel_id="c1", goal="g", target_concurrency=1, tasks=tasks(1),
                         backends=["a", "b"], default_max_retries=5, max_consecutive_failures=3)
    eng.tick("c1")
    j1 = jobs.launches[-1]
    assert j1["backend"] == "a"
    jobs.finish(j1["job"], "stalled", end_reason="no progress for 1h30m00s", backend_used="a")
    plan = eng.tick("c1")[0]
    assert plan.retries == ["t0"] and len(plan.dispatch) == 1
    assert jobs.launches[-1]["backend"] == "b"  # failed backend avoided

    jobs.finish(jobs.launches[-1]["job"], "failed", end_reason="process vanished", backend_used="b")
    eng.tick("c1")
    jobs.finish(jobs.launches[-1]["job"], "stalled", backend_used="a")
    plan = eng.tick("c1")[0]
    assert plan.escalate and "3 consecutive failures" in plan.escalate
    assert plan.dispatch == []
    st = eng.get(lp.loop_id)
    assert st.status == "tripped" and st.task("t0").status == le.T_QUEUED
    n = len(jobs.launches)
    for _ in range(3):
        eng.tick("c1")
    assert len(jobs.launches) == n  # breaker holds: no runaway
    assert "escalate" in [m["kind"] for m in eng.claim_outbox()]
    # owner resumes -> counter reset, work continues
    eng.set_status(lp.loop_id, "active", reason="owner")
    assert len(eng.tick("c1")[0].dispatch) == 1


def test_retry_budget_exhausted_marks_failed_and_blocks_dependents(env):
    eng, jobs = env["eng"], env["jobs"]
    lp = eng.create_loop(channel_id="c1", goal="g", target_concurrency=2, default_max_retries=1, max_consecutive_failures=10,
                         tasks=[{"task_id": "a"}, {"task_id": "b", "depends_on": ["a"]}, {"task_id": "c", "depends_on": ["b"]}])
    for _ in range(2):
        eng.tick("c1")
        jobs.finish(jobs.launches[-1]["job"], "failed", end_reason="exit 1")
    plan = eng.tick("c1")[0]
    st = eng.get(lp.loop_id)
    assert st.task("a").status == le.T_FAILED and st.task("a").attempts == 2
    assert st.task("b").status == le.T_BLOCKED and st.task("c").status == le.T_BLOCKED
    assert plan.completed and st.status == "completed"


def test_lost_job_record_counts_as_failure_and_retries(env):
    eng, jobs = env["eng"], env["jobs"]
    eng.create_loop(channel_id="c1", goal="g", target_concurrency=1, tasks=tasks(1))
    eng.tick("c1")
    with jobs.lock:
        jobs.jobs.clear()  # registry wiped / trimmed
    plan = eng.tick("c1")[0]
    assert plan.retries == ["t0"] and len(plan.dispatch) == 1


def test_owner_kill_blocks_task_instead_of_retrying(env):
    eng, jobs = env["eng"], env["jobs"]
    lp = eng.create_loop(channel_id="c1", goal="g", target_concurrency=1, tasks=tasks(1))
    eng.tick("c1")
    jobs.finish(jobs.launches[-1]["job"], "killed", end_reason="killed by owner")
    eng.tick("c1")
    assert eng.get(lp.loop_id).task("t0").status == le.T_BLOCKED
    assert len(jobs.launches) == 1


def test_verification_fail_generates_refix_with_context_then_pass(env):
    eng, jobs = env["eng"], env["jobs"]
    lp = eng.create_loop(channel_id="c1", goal="g", target_concurrency=1, tasks=tasks(1), verify_cmd="pytest -q")
    eng.tick("c1")
    jobs.finish(jobs.launches[-1]["job"], "failed", verification_status="fail", summary="1 failed: test_x")
    plan = eng.tick("c1")[0]
    assert plan.refixes == ["t0"]
    j2 = jobs.jobs[jobs.launches[-1]["job"]]
    assert "自動再修正" in j2["fix_context"] and "test_x" in j2["fix_context"]
    jobs.finish(j2["id"], "done", verification_status="pass")
    eng.tick("c1")
    t = eng.get(lp.loop_id).task("t0")
    assert t.status == le.T_DONE and t.verification_status == "pass" and t.attempts == 2


def test_max_total_iterations_is_a_hard_cap(env):
    eng, jobs = env["eng"], env["jobs"]
    lp = eng.create_loop(channel_id="c1", goal="g", target_concurrency=3, tasks=tasks(10), max_total_iterations=5)
    for _ in range(5):
        eng.tick("c1")
        for j in jobs.active():
            jobs.finish(j["id"])
    assert len(jobs.launches) == 5
    assert eng.get(lp.loop_id).status == "tripped"


def test_launch_exception_requeues_without_losing_task(env):
    eng, jobs = env["eng"], env["jobs"]
    lp = eng.create_loop(channel_id="c1", goal="g", target_concurrency=1, tasks=tasks(1))
    jobs.fail_launch = True
    eng.tick("c1")
    t = eng.get(lp.loop_id).task("t0")
    assert t.status == le.T_QUEUED and t.attempts == 0
    jobs.fail_launch = False
    eng.tick("c1")
    assert eng.get(lp.loop_id).task("t0").status == le.T_DISPATCHED


# ── 3. quota exhaustion -> safe pause -> auto resume ────────────────────────


def test_quota_exhausted_pauses_then_auto_resumes(env):
    eng, jobs, mode = env["eng"], env["jobs"], env["mode"]
    lp = eng.create_loop(channel_id="c1", goal="g", target_concurrency=4, tasks=tasks(8))
    mode["m"] = "exhausted"
    plan = eng.tick("c1")[0]
    assert plan.effective_concurrency == 0 and plan.dispatch == [] and "auto-resume" in plan.waiting_reason
    assert eng.get(lp.loop_id).status == "active"  # NOT stopped: just waiting
    for _ in range(3):
        eng.tick("c1")
    assert jobs.launches == []

    mode["m"] = "eco"
    plan = eng.tick("c1")[0]
    assert plan.effective_concurrency == 2 and len(plan.dispatch) == 2

    mode["m"] = "normal"
    plan = eng.tick("c1")[0]
    assert plan.effective_concurrency == 4 and len(plan.dispatch) == 2
    assert len(jobs.active()) == 4
    kinds = [m["kind"] for m in eng.claim_outbox()]
    assert kinds == ["quota_paused", "quota_resumed"]


def test_quota_exhausted_does_not_kill_running_and_collects_meanwhile(env):
    eng, jobs, mode = env["eng"], env["jobs"], env["mode"]
    lp = eng.create_loop(channel_id="c1", goal="g", target_concurrency=2, tasks=tasks(4))
    eng.tick("c1")
    mode["m"] = "exhausted"
    jobs.finish(jobs.launches[0]["job"])
    eng.tick("c1")
    assert jobs.killed == [] and eng.get(lp.loop_id).counts()[le.T_DONE] == 1
    assert len(jobs.launches) == 2


@pytest.mark.parametrize(
    "target,mode,policy,expected",
    [(4, "normal", {}, 4), (4, "eco", {"eco": "halve"}, 2), (1, "eco", {"eco": "halve"}, 1), (5, "eco", {"eco": "single"}, 1),
     (4, "exhausted", {}, 0), (4, "eco", {"eco": "pause"}, 0), (3, "eco", {"eco": "full"}, 3)],
)
def test_effective_concurrency(target, mode, policy, expected):
    assert le.effective_concurrency(target, mode, policy) == expected


# ── 4. daemon restart ───────────────────────────────────────────────────────


def test_restart_restores_state_without_duplicate_or_lost_dispatch(env):
    eng, jobs = env["eng"], env["jobs"]
    lp = eng.create_loop(channel_id="c1", goal="g", target_concurrency=3, tasks=tasks(5))
    eng.tick("c1")
    assert len(jobs.launches) == 3
    del eng  # exit 42

    eng2 = env["make"]()
    for _ in range(3):
        eng2.tick("c1")
    assert len(jobs.launches) == 3  # running jobs are re-tracked, not relaunched
    jobs.finish(jobs.launches[0]["job"])
    eng2.tick("c1")
    assert len(jobs.launches) == 4
    assert Counter(l["task"] for l in jobs.launches).most_common(1)[0][1] == 1


def test_crash_between_launch_and_attach_reattaches_by_token(env):
    eng, jobs = env["eng"], env["jobs"]
    lp = eng.create_loop(channel_id="c1", goal="g", target_concurrency=1, tasks=tasks(1))
    plan = eng.reconcile("c1")[0]
    order = plan.dispatch[0]
    # launch happened but the daemon died before attaching the job id
    jobs.launch(eng.get(lp.loop_id), eng.get(lp.loop_id).task("t0"), token=order.token, backend="auto")
    eng2 = env["make"]()
    plan2 = eng2.tick("c1")[0]
    assert any(e["kind"] == "reattached" for e in plan2.events)
    assert len(jobs.launches) == 1 and eng2.get(lp.loop_id).task("t0").job_id == "job1"


def test_reservation_never_launched_is_requeued_after_grace(env):
    eng, jobs, clock = env["eng"], env["jobs"], env["clock"]
    lp = eng.create_loop(channel_id="c1", goal="g", target_concurrency=1, tasks=tasks(1), dispatch_grace_sec=60)
    eng.reconcile("c1")  # crash before execute
    eng2 = env["make"]()
    assert eng2.tick("c1")[0].dispatch == []  # still within grace: slot stays reserved
    clock.advance(61)
    plan = eng2.tick("c1")[0]
    assert len(plan.dispatch) == 1 and len(jobs.launches) == 1
    assert eng2.get(lp.loop_id).task("t0").attempts == 1


def test_stale_plan_execute_is_noop(env):
    eng, jobs = env["eng"], env["jobs"]
    eng.create_loop(channel_id="c1", goal="g", target_concurrency=1, tasks=tasks(1))
    plans = eng.reconcile("c1")
    eng.execute(plans)
    eng.execute(plans)  # replayed plan must not double launch
    assert len(jobs.launches) == 1


def test_state_file_is_valid_json_and_versioned(env):
    eng = env["eng"]
    eng.create_loop(channel_id="c1", goal="g", target_concurrency=2, tasks=tasks(2))
    eng.tick("c1")
    data = json.loads((env["dir"] / "loops.json").read_text())
    assert data["version"] == 1 and len(data["loops"]) == 1


# ── 5. concurrent access stress ─────────────────────────────────────────────


def test_concurrent_ticks_never_double_dispatch_or_exceed_target(env):
    jobs = env["jobs"]
    eng = env["make"]()
    loops = [eng.create_loop(channel_id=f"c{i % 2}", goal="g", target_concurrency=3, tasks=tasks(25, f"L{i}-")) for i in range(3)]
    stop = threading.Event()
    errors: list[BaseException] = []

    def ticker(seed: int):
        e = env["make"]()  # separate engine instance per thread, same files
        trnd = random.Random(seed)
        try:
            while not stop.is_set():
                e.tick(trnd.choice(["c0", "c1", None]))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def finisher():
        frnd = random.Random(101)
        count = 0
        while not stop.is_set():
            act = jobs.active()
            if act:
                j = frnd.choice(act)
                count += 1
                # Inject deterministic 10% transient failures without ever tripping max_consecutive_failures=3
                status = "failed" if (count % 10 == 5) else "done"
                jobs.finish(j["id"], status, end_reason="exit 1")
            time.sleep(0.001)

    threads = [threading.Thread(target=ticker, args=(7 + i,)) for i in range(8)] + [threading.Thread(target=finisher)]
    for t in threads:
        t.start()
    deadline = time.time() + 30
    while time.time() < deadline:
        if all(eng.get(lp.loop_id).status in ("completed", "tripped") for lp in loops):
            break
        time.sleep(0.05)
    stop.set()
    for t in threads:
        t.join()
    assert not errors
    for lp in loops:
        st = eng.get(lp.loop_id)
        assert st.status == "completed", (st.status, st.status_reason)
        assert jobs.max_active_by_loop[lp.loop_id] <= 3
        per_task = Counter(l["task"] for l in jobs.launches if l["loop"] == lp.loop_id)
        for t in st.backlog:
            assert per_task[t.task_id] == t.attempts  # every attempt launched exactly once
            assert len(set(t.job_history)) == len(t.job_history) == t.attempts
    tokens = [l["token"] for l in jobs.launches]
    assert len(tokens) == len(set(tokens))


def test_min_reconcile_gap_throttles(env):
    eng, clock = env["eng"], env["clock"]
    eng.create_loop(channel_id="c1", goal="g", target_concurrency=1, tasks=tasks(3), min_reconcile_gap_sec=10)
    assert not eng.tick("c1")[0].skipped
    assert eng.tick("c1")[0].skipped
    assert not eng.tick("c1", force=True)[0].skipped
    clock.advance(11)
    assert not eng.tick("c1")[0].skipped


# ── 6. dependency DAG ───────────────────────────────────────────────────────


def test_dag_parallel_order_respects_dependencies(env):
    eng, jobs = env["eng"], env["jobs"]
    #   a   b      (roots, parallel)
    #    \ / \
    #     c   d    c needs a,b ; d needs b
    #      \ /
    #       e
    lp = eng.create_loop(channel_id="c1", goal="g", target_concurrency=4, tasks=[
        {"task_id": "e", "depends_on": ["c", "d"]},
        {"task_id": "c", "depends_on": ["a", "b"]},
        {"task_id": "d", "depends_on": ["b"]},
        {"task_id": "a"}, {"task_id": "b"},
    ])
    waves = []
    for _ in range(6):
        eng.tick("c1")
        act = jobs.active()
        if not act:
            break
        waves.append(sorted(j["task_id"] for j in act))
        for j in act:
            jobs.finish(j["id"])
    assert waves == [["a", "b"], ["c", "d"], ["e"]]
    assert eng.get(lp.loop_id).status == "completed"


def test_dag_partial_progress_dispatches_as_soon_as_deps_done(env):
    eng, jobs = env["eng"], env["jobs"]
    eng.create_loop(channel_id="c1", goal="g", target_concurrency=4, tasks=[
        {"task_id": "a"}, {"task_id": "b"}, {"task_id": "d", "depends_on": ["b"]}])
    eng.tick("c1")
    b = next(l["job"] for l in jobs.launches if l["task"] == "b")
    jobs.finish(b)
    eng.tick("c1")
    assert sorted(j["task_id"] for j in jobs.active()) == ["a", "d"]


def test_cycle_detection(env):
    eng = env["eng"]
    with pytest.raises(le.CycleError):
        eng.create_loop(channel_id="c1", goal="g", tasks=[
            {"task_id": "a", "depends_on": ["c"]}, {"task_id": "b", "depends_on": ["a"]}, {"task_id": "c", "depends_on": ["b"]}])
    with pytest.raises(le.CycleError):
        le.validate_dag([le.Task("x", depends_on=["x"])])
    lp = eng.create_loop(channel_id="c1", goal="g", tasks=[{"task_id": "a"}, {"task_id": "b", "depends_on": ["a"]}])
    with pytest.raises(le.LoopError):
        eng.add_tasks(lp.loop_id, [{"task_id": "z", "depends_on": ["nope"]}])
    with pytest.raises(le.LoopError):
        eng.add_tasks(lp.loop_id, [{"task_id": "a"}])
    assert len(eng.get(lp.loop_id).backlog) == 2  # rejected batch not persisted


def test_priority_breaks_ties(env):
    eng, jobs = env["eng"], env["jobs"]
    eng.create_loop(channel_id="c1", goal="g", target_concurrency=1, tasks=[
        {"task_id": "low"}, {"task_id": "high", "priority": 5}])
    eng.tick("c1")
    assert jobs.launches[0]["task"] == "high"


# ── 7. paused / stopped ─────────────────────────────────────────────────────


def test_pause_stops_dispatch_but_keeps_collecting_and_stop_kills(env):
    eng, jobs = env["eng"], env["jobs"]
    lp = eng.create_loop(channel_id="c1", goal="g", target_concurrency=2, tasks=tasks(4))
    eng.tick("c1")
    eng.set_status(lp.loop_id, "paused")
    jobs.finish(jobs.launches[0]["job"])
    eng.tick("c1")
    assert len(jobs.launches) == 2 and eng.get(lp.loop_id).counts()[le.T_DONE] == 1
    eng.set_status(lp.loop_id, "stopped", kill_running=True)
    assert jobs.killed == [jobs.launches[1]["job"]]
    eng.tick("c1")
    assert eng.get(lp.loop_id).task(jobs.launches[1]["task"]).status == le.T_BLOCKED


# ── 8. command parsing & mobile formatting ──────────────────────────────────


def test_parse_loop_command():
    assert le.parse_loop_command("hello") is None
    assert le.parse_loop_command("!loop").action == "help"
    c = le.parse_loop_command("!loop new 4 論文を10本調査して要約")
    assert (c.action, c.args) == ("new", {"target": 4, "goal": "論文を10本調査して要約"})
    c = le.parse_loop_command("!loop add L1 id:t9 after:a,b テストを書く")
    assert c.loop_id == "L1" and c.args == {"prompt": "テストを書く", "depends_on": ["a", "b"], "task_id": "t9"}
    assert le.parse_loop_command("!loop target L1 3").args == {"n": 3}
    assert le.parse_loop_command("!loop target L1 0").error
    assert le.parse_loop_command("!loop new x goal").error
    assert le.parse_loop_command("!loop pause").error
    assert le.parse_loop_command("!loop frob L1").error
    assert le.parse_loop_command("!loop auto L1 on").args == {"on": True}


def _assert_markdown101(text):
    assert not re.search(r"^#{4,} ", text, re.M)
    assert not re.search(r"^(-{3,}|\*{3,}|_{3,})\s*$", text, re.M)
    assert not re.search(r"^\s*\|.*\|\s*$", text, re.M)
    assert "$" not in text
    in_code = False
    for line in text.splitlines():
        if line.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            assert display_width(line) <= 48, line


def test_format_loop_status_mobile(env):
    eng, jobs = env["eng"], env["jobs"]
    lp = eng.create_loop(channel_id="c1", goal="とても長い目標の説明文" * 10, target_concurrency=4,
                         tasks=[{"task_id": f"task-{i}", "prompt": "日本語の非常に長いタスク名を持つ調査タスク" * 3} for i in range(12)])
    eng.tick("c1")
    text = le.format_loop_status(eng.list_loops("c1"), quota_mode="eco")
    _assert_markdown101(text)
    assert "### Loop" in text and "実効 2" in text and "…ほか 4 件" in text
    _assert_markdown101(le.LOOP_HELP)


def test_handle_loop_command_end_to_end(env):
    eng, jobs = env["eng"], env["jobs"]
    reply = le.handle_loop_command("!loop new 2 調査", channel_id="c9", engine=eng)
    lid = re.search(r"`(L[0-9a-f]+)`", reply).group(1)
    assert "追加" in le.handle_loop_command(f"!loop add {lid} id:a 一つ目", channel_id="c9", engine=eng)
    le.handle_loop_command(f"!loop add {lid} 二つ目", channel_id="c9", engine=eng)
    assert len(jobs.active(lid)) == 2
    status = le.handle_loop_command(f"!loop status {lid}", channel_id="c9", engine=eng)
    _assert_markdown101(status)
    assert "エラー" in le.handle_loop_command("!loop pause nope", channel_id="c9", engine=eng)
    le.handle_loop_command(f"!loop stop {lid}", channel_id="c9", engine=eng)
    assert eng.get(lid).status == "stopped"


# ── 9. real bg_jobs integration (processes) ─────────────────────────────────


def test_integration_with_real_bg_jobs_and_restart(state_files, monkeypatch):
    from devbridge import bg_jobs

    monkeypatch.setenv("DEVBRIDGE_BG_HEARTBEAT_SEC", "0.2")
    d = state_files["dir"]
    mk = lambda: le.LoopEngine(state_file=d / "loops.json", quota=lambda: "normal")  # noqa: E731
    eng = mk()
    marker = d / "out"
    marker.mkdir()
    cmd = lambda i: [sys.executable, "-c", f"import time,pathlib;time.sleep(0.4);pathlib.Path(r'{marker}/{i}').write_text('x');print('ok {i}')"]  # noqa: E731
    lp = eng.create_loop(channel_id="chan-loop", goal="g", target_concurrency=2, cwd=str(d),
                         tasks=[{"task_id": f"t{i}", "command": cmd(i)} for i in range(5)])
    max_seen = 0
    deadline = time.time() + 40
    n = 0
    while time.time() < deadline:
        eng = mk() if n % 3 == 0 else eng  # frequent "daemon restarts"
        n += 1
        eng.tick("chan-loop")
        running = [j for j in bg_jobs.get_jobs().values() if j["status"] in bg_jobs.ACTIVE_STATES]
        max_seen = max(max_seen, len(running))
        if eng.get(lp.loop_id).status == "completed":
            break
        time.sleep(0.1)
    st = eng.get(lp.loop_id)
    assert st.status == "completed"
    assert st.counts()[le.T_DONE] == 5
    assert max_seen <= 2
    all_jobs = bg_jobs.get_jobs()
    assert len(all_jobs) == 5  # exactly one job per task: no duplicates across restarts
    assert sorted(p.name for p in marker.iterdir()) == [str(i) for i in range(5)]
    assert all(j["loop_collected"] for j in all_jobs.values())
    batch = bg_jobs.claim_unnotified_batch("chan-loop")
    assert len(batch["chan-loop"]) == 5  # one coalesced notification batch
