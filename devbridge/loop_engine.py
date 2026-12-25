"""Persistent Work Loop & Concurrency Controller.

Why this exists
---------------
``bg_jobs`` alone is fire-and-forget: when the last job of a batch finished, the channel agent
reported completion and *nothing* ever asked for the next batch, so parallel work silently
dropped to zero and stayed there. This module makes "keep N things running until the goal is
met" an explicit, persisted, deterministic control loop:

    reconcile():  (a) liveness/stall  ->  (b) collect + verify verdicts  ->
                  (c) available_slots = effective_concurrency - active  ->
                  (d) dispatch ready backlog | request replenishment | trip breaker | complete

Every loop always ends a reconcile in exactly one *observable* condition — running work,
dispatching work, waiting for quota (auto-resumes), waiting for a replenish answer (with
cooldown + cap), ``completed`` or ``tripped`` (escalated to the owner). There is no state in
which a loop is ``active`` with free slots and nothing scheduled to happen.

Concurrency model
-----------------
* State lives in ``.state/loops.json`` guarded by an exclusive ``flock`` (works across threads
  *and* processes; each call opens its own file description).
* ``reconcile`` *reserves* tasks (status ``dispatched`` + ``dispatch_token``) inside the same
  locked transaction that computes free slots, so two concurrent reconciles can never hand out
  the same slot or the same task.
* ``execute`` launches a reservation only after re-checking it under the lock, and the job is
  tagged with the token, so a crash between launch and attach is recovered by token lookup
  rather than by re-launching (no duplicates), and a reservation that never launched is
  re-queued after ``dispatch_grace_sec`` (no loss).
* Lock order is always loops -> bg_jobs; bg_jobs never takes the loops lock.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol

from .common import STATE_DIR, atomic_json, display_width, read_json

LOOPS_FILE = Path(os.environ.get("DEVBRIDGE_LOOPS_FILE") or (STATE_DIR / "loops.json"))
LOOPS_LOCK_FILE = Path(os.environ.get("DEVBRIDGE_LOOPS_LOCK_FILE") or (STATE_DIR / "loops.lock"))
QUOTA_MODE_FILE = STATE_DIR / "neon-mode.json"

LOOP_STATUSES = ("active", "paused", "stopped", "completed", "tripped")
T_QUEUED, T_DISPATCHED, T_VERIFYING, T_DONE, T_FAILED, T_BLOCKED = (
    "queued", "dispatched", "verifying", "done", "failed", "blocked",
)
TASK_ACTIVE = (T_DISPATCHED, T_VERIFYING)
TASK_TERMINAL = (T_DONE, T_FAILED, T_BLOCKED)
JOB_ACTIVE = ("queued", "running", "verifying")
QUOTA_POLICIES = ("full", "halve", "single", "pause")
MAX_EVENTS = 60
MOBILE_WIDTH = 48


class LoopError(ValueError):
    pass


class CycleError(LoopError):
    pass


# ── data model ──────────────────────────────────────────────────────────────


@dataclass
class Task:
    task_id: str
    title: str = ""
    prompt: str | None = None
    command: list[str] | None = None
    depends_on: list[str] = field(default_factory=list)
    priority: int = 0
    status: str = T_QUEUED
    attempts: int = 0
    max_retries: int | None = None  # None -> loop default
    job_id: str | None = None
    job_history: list[str] = field(default_factory=list)
    dispatch_token: str | None = None
    reserved_at: float | None = None
    backend: str | None = None
    avoid_backends: list[str] = field(default_factory=list)
    fix_context: str = ""
    last_error: str = ""
    verification_status: str | None = None
    created_at: float = 0.0
    finished_at: float | None = None

    @classmethod
    def from_any(cls, obj: "Task | dict[str, Any] | str", *, now: float = 0.0) -> "Task":
        if isinstance(obj, Task):
            return obj
        if isinstance(obj, str):
            obj = {"title": obj, "prompt": obj}
        known = {f.name for f in fields(cls)}
        d = {k: v for k, v in dict(obj).items() if k in known}
        d.setdefault("task_id", f"t{uuid.uuid4().hex[:6]}")
        d.setdefault("title", (d.get("prompt") or d["task_id"])[:80])
        d["depends_on"] = [str(x) for x in d.get("depends_on") or []]
        d["task_id"] = str(d["task_id"])
        if not d.get("created_at"):
            d["created_at"] = now
        return cls(**d)


@dataclass
class LoopSpec:
    loop_id: str
    channel_id: str
    goal: str
    domain: str = ""
    target_concurrency: int = 1
    status: str = "active"
    backlog: list[Task] = field(default_factory=list)
    auto_replenish: bool = False
    verify_cmd: str | None = None
    cwd: str = ""
    backends: list[str] = field(default_factory=list)
    isolate_worktree: bool = False
    # circuit breaker / pacing
    max_consecutive_failures: int = 3
    max_total_iterations: int = 200
    min_reconcile_gap_sec: float = 0.0
    quota_pause_modes: dict[str, str] = field(default_factory=lambda: {"eco": "halve", "exhausted": "pause"})
    default_max_retries: int = 2
    task_timeout_sec: float | None = None
    stall_timeout_sec: float | None = None
    replenish_cooldown_sec: float = 600.0
    max_replenish_requests: int = 6
    dispatch_grace_sec: float = 120.0
    # counters / runtime
    consecutive_failures: int = 0
    total_iterations: int = 0
    replenish_streak: int = 0
    last_replenish_at: float = 0.0
    last_reconcile_at: float = 0.0
    quota_paused: bool = False
    status_reason: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    events: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "LoopSpec":
        known = {f.name for f in fields(cls)}
        kw = {k: v for k, v in d.items() if k in known}
        kw["backlog"] = [Task.from_any(t) for t in d.get("backlog") or []]
        return cls(**kw)

    # helpers
    def task(self, task_id: str) -> Task | None:
        return next((t for t in self.backlog if t.task_id == task_id), None)

    def active_tasks(self) -> list[Task]:
        return [t for t in self.backlog if t.status in TASK_ACTIVE]

    def counts(self) -> dict[str, int]:
        c = {s: 0 for s in (T_QUEUED, T_DISPATCHED, T_VERIFYING, T_DONE, T_FAILED, T_BLOCKED)}
        for t in self.backlog:
            c[t.status] = c.get(t.status, 0) + 1
        return c

    def max_retries_for(self, t: Task) -> int:
        return self.default_max_retries if t.max_retries is None else int(t.max_retries)

    def event(self, kind: str, now: float, **info: Any) -> dict[str, Any]:
        ev = {"at": round(now, 3), "kind": kind, **info}
        self.events.append(ev)
        del self.events[:-MAX_EVENTS]
        return ev


@dataclass
class DispatchOrder:
    loop_id: str
    task_id: str
    token: str
    title: str
    attempt: int
    avoid_backends: list[str] = field(default_factory=list)


@dataclass
class ReconcilePlan:
    loop_id: str
    channel_id: str
    status: str
    quota_mode: str = "normal"
    target_concurrency: int = 0
    effective_concurrency: int = 0
    active: int = 0
    available_slots: int = 0
    dispatch: list[DispatchOrder] = field(default_factory=list)
    collected: list[str] = field(default_factory=list)
    retries: list[str] = field(default_factory=list)
    refixes: list[str] = field(default_factory=list)
    kill: list[str] = field(default_factory=list)
    replenish: int = 0
    escalate: str | None = None
    completed: bool = False
    skipped: bool = False
    waiting_reason: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def actions(self) -> list[dict[str, Any]]:
        acts: list[dict[str, Any]] = [{"type": "dispatch", "task_id": d.task_id, "token": d.token} for d in self.dispatch]
        acts += [{"type": "kill", "job_id": j} for j in self.kill]
        if self.replenish:
            acts.append({"type": "replenish", "count": self.replenish})
        if self.escalate:
            acts.append({"type": "escalate", "reason": self.escalate})
        if self.completed:
            acts.append({"type": "completed"})
        if self.waiting_reason:
            acts.append({"type": "wait", "reason": self.waiting_reason})
        return acts


# ── pure helpers ────────────────────────────────────────────────────────────


def validate_dag(tasks: Iterable[Task]) -> list[str]:
    """Return a topological order of task ids; raise on duplicates, unknown deps or cycles."""
    tasks = list(tasks)
    ids = [t.task_id for t in tasks]
    dup = {i for i in ids if ids.count(i) > 1}
    if dup:
        raise LoopError(f"duplicate task ids: {sorted(dup)}")
    known = set(ids)
    indeg = {t.task_id: 0 for t in tasks}
    children: dict[str, list[str]] = {t.task_id: [] for t in tasks}
    for t in tasks:
        for d in t.depends_on:
            if d not in known:
                raise LoopError(f"task {t.task_id} depends on unknown task {d}")
            if d == t.task_id:
                raise CycleError(f"task {t.task_id} depends on itself")
            indeg[t.task_id] += 1
            children[d].append(t.task_id)
    order: list[str] = []
    ready = [i for i in ids if indeg[i] == 0]
    while ready:
        n = ready.pop(0)
        order.append(n)
        for c in children[n]:
            indeg[c] -= 1
            if indeg[c] == 0:
                ready.append(c)
    if len(order) != len(ids):
        cyc = sorted(i for i in ids if indeg[i] > 0)
        raise CycleError(f"dependency cycle among: {cyc}")
    return order


def effective_concurrency(target: int, mode: str, policies: dict[str, str]) -> int:
    target = max(0, int(target))
    policy = "full" if mode == "normal" else policies.get(mode, "pause" if mode == "exhausted" else "full")
    if policy == "pause":
        return 0
    if policy == "single":
        return min(1, target)
    if policy == "halve":
        return max(1, target // 2) if target else 0
    return target


def read_quota_mode() -> str:
    data = read_json(QUOTA_MODE_FILE, {})
    mode = str((data or {}).get("mode") or "normal")
    return mode if mode in ("normal", "eco", "exhausted") else "normal"


# ── job backend adapter ─────────────────────────────────────────────────────


class JobBackend(Protocol):
    def get_jobs(self, job_ids: Iterable[str]) -> dict[str, dict[str, Any]]: ...
    def find_by_token(self, token: str) -> dict[str, Any] | None: ...
    def launch(self, loop: LoopSpec, task: Task, *, token: str, backend: str | None) -> dict[str, Any]: ...
    def kill(self, job_id: str) -> None: ...
    def mark_collected(self, job_ids: Iterable[str]) -> None: ...
    def pick_backend(self, candidates: list[str], avoid: list[str]) -> str | None: ...


class BgJobsBackend:
    """Production adapter on top of ``devbridge.bg_jobs`` (+ optional git worktree isolation)."""

    def get_jobs(self, job_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        from . import bg_jobs

        return bg_jobs.get_jobs(list(job_ids), reconcile=True)

    def find_by_token(self, token: str) -> dict[str, Any] | None:
        from . import bg_jobs

        return bg_jobs.find_job_by_token(token)

    def launch(self, loop: LoopSpec, task: Task, *, token: str, backend: str | None) -> dict[str, Any]:
        from . import bg_jobs, worktree

        cwd = loop.cwd or os.getcwd()
        wt_path = None
        if loop.isolate_worktree:
            info = worktree.create(cwd, f"{loop.loop_id}-{task.task_id}")
            if info.isolated:
                cwd = wt_path = info.path
        prompt = task.prompt
        if prompt and task.fix_context:
            prompt = f"{prompt}\n\n{task.fix_context}"
        return bg_jobs.start_job(
            channel_id=loop.channel_id,
            title=f"[{loop.loop_id}] {task.title}"[:120],
            command=list(task.command) if task.command else None,
            cwd=cwd,
            prompt=prompt if not task.command else None,
            backend=backend if not task.command else None,
            attempt=task.attempts,
            max_retries=loop.max_retries_for(task),
            auto_retry=False,  # the loop owns retries
            worktree_path=wt_path,
            verify_cmd=loop.verify_cmd,
            stall_timeout_sec=loop.stall_timeout_sec,
            timeout_sec=loop.task_timeout_sec,
            loop_id=loop.loop_id,
            task_id=task.task_id,
            dispatch_token=token,
            backends=loop.backends,
        )

    def kill(self, job_id: str) -> None:
        from . import bg_jobs

        bg_jobs.kill_job(job_id, reason="loop stopped")

    def mark_collected(self, job_ids: Iterable[str]) -> None:
        from . import bg_jobs

        bg_jobs.mark_collected(job_ids)

    def pick_backend(self, candidates: list[str], avoid: list[str]) -> str | None:
        from . import bg_jobs

        return bg_jobs.pick_backend(candidates, avoid=avoid)


# ── engine ──────────────────────────────────────────────────────────────────


class LoopEngine:
    def __init__(
        self,
        *,
        state_file: str | Path | None = None,
        lock_file: str | Path | None = None,
        jobs: JobBackend | None = None,
        quota: Callable[[], str] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.state_file = Path(state_file) if state_file else LOOPS_FILE
        self.lock_file = Path(lock_file) if lock_file else self.state_file.with_suffix(".lock")
        self.jobs: JobBackend = jobs or BgJobsBackend()
        self.quota = quota or read_quota_mode
        self.clock = clock

    # persistence ----------------------------------------------------------

    @contextlib.contextmanager
    def _locked(self, *, write: bool = True):
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        with open(self.lock_file, "a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                raw = read_json(self.state_file, {})
                if not isinstance(raw, dict):
                    raw = {}
                state = {
                    "loops": {k: LoopSpec.from_dict(v) for k, v in (raw.get("loops") or {}).items()},
                    "outbox": list(raw.get("outbox") or []),
                }
                yield state
                if write:
                    atomic_json(
                        self.state_file,
                        {
                            "version": 1,
                            "loops": {k: v.to_dict() for k, v in state["loops"].items()},
                            "outbox": state["outbox"][-200:],
                        },
                    )
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _get(self, state: dict[str, Any], loop_id: str) -> LoopSpec:
        lp = state["loops"].get(loop_id)
        if not lp:
            raise LoopError(f"unknown loop: {loop_id}")
        return lp

    # CRUD -----------------------------------------------------------------

    def create_loop(
        self,
        *,
        channel_id: str,
        goal: str,
        target_concurrency: int = 1,
        domain: str = "",
        tasks: Iterable[Task | dict[str, Any] | str] = (),
        loop_id: str | None = None,
        **opts: Any,
    ) -> LoopSpec:
        now = self.clock()
        if int(target_concurrency) < 1:
            raise LoopError("target_concurrency must be >= 1")
        policies = opts.get("quota_pause_modes")
        if policies and any(p not in QUOTA_POLICIES for p in policies.values()):
            raise LoopError(f"quota policy must be one of {QUOTA_POLICIES}")
        backlog = [Task.from_any(t, now=now) for t in tasks]
        validate_dag(backlog)
        lp = LoopSpec(
            loop_id=loop_id or f"L{uuid.uuid4().hex[:5]}",
            channel_id=str(channel_id),
            goal=goal,
            domain=domain,
            target_concurrency=int(target_concurrency),
            backlog=backlog,
            created_at=now,
            updated_at=now,
            **opts,
        )
        lp.event("created", now, target=lp.target_concurrency, tasks=len(backlog))
        with self._locked() as st:
            if lp.loop_id in st["loops"]:
                raise LoopError(f"loop already exists: {lp.loop_id}")
            st["loops"][lp.loop_id] = lp
        return lp

    def add_tasks(self, loop_id: str, tasks: Iterable[Task | dict[str, Any] | str]) -> list[str]:
        now = self.clock()
        with self._locked() as st:
            lp = self._get(st, loop_id)
            new = [Task.from_any(t, now=now) for t in tasks]
            validate_dag(lp.backlog + new)  # raises before anything is persisted
            lp.backlog.extend(new)
            if new:
                lp.replenish_streak = 0
                lp.last_replenish_at = 0.0
                if lp.status == "completed":
                    lp.status, lp.status_reason = "active", "new tasks added"
                lp.event("tasks_added", now, count=len(new))
            lp.updated_at = now
            return [t.task_id for t in new]

    def set_status(self, loop_id: str, status: str, *, reason: str = "", kill_running: bool = False) -> LoopSpec:
        if status not in LOOP_STATUSES:
            raise LoopError(f"invalid status: {status}")
        now = self.clock()
        to_kill: list[str] = []
        with self._locked() as st:
            lp = self._get(st, loop_id)
            prev = lp.status
            lp.status, lp.status_reason = status, reason
            if status == "active" and prev == "tripped":
                lp.consecutive_failures = 0
                lp.replenish_streak = 0
            if status == "stopped" and kill_running:
                to_kill = [t.job_id for t in lp.active_tasks() if t.job_id]
            lp.event("status", now, frm=prev, to=status, reason=reason)
            lp.updated_at = now
            out = LoopSpec.from_dict(lp.to_dict())
        for jid in to_kill:
            self.jobs.kill(jid)
        return out

    def set_target(self, loop_id: str, n: int) -> LoopSpec:
        if int(n) < 1:
            raise LoopError("target_concurrency must be >= 1")
        with self._locked() as st:
            lp = self._get(st, loop_id)
            lp.target_concurrency = int(n)
            lp.event("target", self.clock(), n=int(n))
            return LoopSpec.from_dict(lp.to_dict())

    def mark_goal_reached(self, loop_id: str, note: str = "") -> LoopSpec:
        return self.set_status(loop_id, "completed", reason=note or "goal reached")

    def get(self, loop_id: str) -> LoopSpec:
        with self._locked(write=False) as st:
            return self._get(st, loop_id)

    def list_loops(self, channel_id: str | None = None) -> list[LoopSpec]:
        with self._locked(write=False) as st:
            return [lp for lp in st["loops"].values() if channel_id in (None, "all") or lp.channel_id == str(channel_id)]

    # reconcile ------------------------------------------------------------

    def reconcile(self, channel_id: str | None = None, *, quota_mode: str | None = None, force: bool = False) -> list[ReconcilePlan]:
        """Deterministic control step for every loop of ``channel_id`` (None / "all" = every loop)."""
        mode = quota_mode or self.quota()
        plans: list[ReconcilePlan] = []
        collected: list[str] = []
        with self._locked() as st:
            loops = [lp for lp in st["loops"].values() if channel_id in (None, "all") or lp.channel_id == str(channel_id)]
            ids = [t.job_id for lp in loops for t in lp.backlog if t.status in TASK_ACTIVE and t.job_id]
            snapshot = self.jobs.get_jobs(ids) if ids else {}
            for lp in loops:
                plan = self._reconcile_one(lp, snapshot, mode, force)
                collected += plan.collected
                for ev in plan.events:
                    if ev["kind"] in ("replenish", "escalate", "completed", "quota_paused", "quota_resumed"):
                        st["outbox"].append({"id": uuid.uuid4().hex[:10], "loop_id": lp.loop_id, "channel_id": lp.channel_id, "delivered": False, **ev})
                plans.append(plan)
        if collected:
            self.jobs.mark_collected(collected)
        return plans

    def _reconcile_one(self, lp: LoopSpec, snapshot: dict[str, dict[str, Any]], mode: str, force: bool) -> ReconcilePlan:
        now = self.clock()
        plan = ReconcilePlan(loop_id=lp.loop_id, channel_id=lp.channel_id, status=lp.status, quota_mode=mode, target_concurrency=lp.target_concurrency)
        if not force and lp.min_reconcile_gap_sec and now - lp.last_reconcile_at < lp.min_reconcile_gap_sec:
            plan.skipped = True
            plan.active = len(lp.active_tasks())
            return plan
        lp.last_reconcile_at = now

        def ev(kind: str, **info: Any) -> None:
            plan.events.append(lp.event(kind, now, **info))

        # (a)+(b) liveness / collect ------------------------------------------------
        for t in list(lp.backlog):
            if t.status not in TASK_ACTIVE:
                continue
            if not t.job_id:
                job = self.jobs.find_by_token(t.dispatch_token or "") if t.dispatch_token else None
                if job:
                    t.job_id = job["id"]
                    t.job_history.append(job["id"])
                    ev("reattached", task=t.task_id, job=job["id"])
                elif now - float(t.reserved_at or now) > lp.dispatch_grace_sec:
                    t.status, t.dispatch_token, t.reserved_at = T_QUEUED, None, None
                    t.attempts = max(0, t.attempts - 1)
                    lp.total_iterations = max(0, lp.total_iterations - 1)
                    ev("reservation_expired", task=t.task_id)
                    continue
                else:
                    continue
            job = snapshot.get(t.job_id) if t.job_id in snapshot else None
            if job is None:
                more = self.jobs.get_jobs([t.job_id])
                job = more.get(t.job_id)
            if job is None:
                self._on_task_failure(lp, t, plan, ev, reason="job record lost", job={})
                continue
            jst = job.get("status")
            if jst in JOB_ACTIVE:
                t.status = T_VERIFYING if jst == "verifying" else T_DISPATCHED
                continue
            plan.collected.append(t.job_id)
            t.verification_status = job.get("verification_status")
            if jst == "done":
                t.status, t.finished_at, t.last_error = T_DONE, now, ""
                lp.consecutive_failures = 0
                ev("task_done", task=t.task_id, job=t.job_id)
            elif jst == "killed" and lp.status != "stopped" and job.get("end_reason") != "loop stopped":
                t.status, t.finished_at = T_BLOCKED, now
                t.last_error = "killed by owner"
                ev("task_blocked", task=t.task_id, reason="killed by owner")
            elif jst == "killed":
                t.status, t.finished_at, t.last_error = T_BLOCKED, now, "loop stopped"
            else:
                self._on_task_failure(lp, t, plan, ev, reason=str(job.get("end_reason") or jst), job=job)

        self._propagate_blocked(lp, ev)

        # circuit breaker --------------------------------------------------------------
        if lp.status == "active" and lp.consecutive_failures >= lp.max_consecutive_failures:
            self._trip(lp, plan, ev, f"{lp.consecutive_failures} consecutive failures")

        active = len(lp.active_tasks())
        plan.active = active
        if lp.status != "active":
            plan.status = lp.status
            return plan

        # (c) slots ----------------------------------------------------------------------
        eff = effective_concurrency(lp.target_concurrency, mode, lp.quota_pause_modes)
        plan.effective_concurrency = eff
        if eff == 0:
            plan.waiting_reason = f"quota {mode}: paused, auto-resume on recovery"
            if not lp.quota_paused:
                lp.quota_paused = True
                ev("quota_paused", mode=mode)
            plan.status = lp.status
            return plan
        if lp.quota_paused:
            lp.quota_paused = False
            ev("quota_resumed", mode=mode)
        available = max(0, eff - active)
        plan.available_slots = available

        # (d) dispatch ready work -------------------------------------------------------
        done_ids = {t.task_id for t in lp.backlog if t.status == T_DONE}
        queued = [t for t in lp.backlog if t.status == T_QUEUED]
        ready = [t for t in queued if all(d in done_ids for d in t.depends_on)]
        order = {tid: i for i, tid in enumerate(validate_dag(lp.backlog))}
        ready.sort(key=lambda t: (-t.priority, order[t.task_id]))
        budget = max(0, lp.max_total_iterations - lp.total_iterations)
        for t in ready[: min(available, budget)]:
            t.status = T_DISPATCHED
            t.dispatch_token = uuid.uuid4().hex
            t.reserved_at = now
            t.job_id = None
            t.attempts += 1
            lp.total_iterations += 1
            plan.dispatch.append(DispatchOrder(lp.loop_id, t.task_id, t.dispatch_token, t.title, t.attempts, list(t.avoid_backends)))
        if plan.dispatch:
            ev("dispatch", tasks=[d.task_id for d in plan.dispatch])
        if ready and budget == 0 and not plan.dispatch:
            self._trip(lp, plan, ev, f"max_total_iterations={lp.max_total_iterations} reached")
            plan.status = lp.status
            return plan
        active_after = active + len(plan.dispatch)
        plan.active = active_after

        # replenish / completion (judged on what is still queued *after* this dispatch) ---
        if not any(t.status == T_QUEUED for t in lp.backlog):
            if lp.auto_replenish:
                missing = max(0, eff - active_after)
                if missing and active_after < lp.target_concurrency:
                    if lp.last_replenish_at and now - lp.last_replenish_at < lp.replenish_cooldown_sec:
                        plan.waiting_reason = "waiting for next batch (replenish cooldown)"
                    elif lp.replenish_streak >= lp.max_replenish_requests:
                        self._trip(lp, plan, ev, f"no new tasks after {lp.replenish_streak} replenish requests")
                    else:
                        lp.replenish_streak += 1
                        lp.last_replenish_at = now
                        plan.replenish = missing
                        ev("replenish", count=missing, streak=lp.replenish_streak, goal=lp.goal)
            elif active_after == 0:
                lp.status, lp.status_reason = "completed", "backlog finished"
                plan.completed = True
                c = lp.counts()
                ev("completed", done=c[T_DONE], failed=c[T_FAILED], blocked=c[T_BLOCKED])
        plan.status = lp.status
        lp.updated_at = now
        return plan

    def _on_task_failure(self, lp: LoopSpec, t: Task, plan: ReconcilePlan, ev: Callable[..., None], *, reason: str, job: dict[str, Any]) -> None:
        now = self.clock()
        lp.consecutive_failures += 1
        t.last_error = reason
        if job.get("backend_used"):
            t.avoid_backends = [job["backend_used"]]
        verify_failed = job.get("verification_status") == "fail"
        if t.attempts <= lp.max_retries_for(t):
            t.status, t.job_id, t.dispatch_token, t.reserved_at = T_QUEUED, None, None, None
            if verify_failed:
                summary = str(job.get("summary") or "")[-1500:]
                t.fix_context = (
                    "[自動再修正] 前回の試行は完了後の検証ゲートで失敗しました。"
                    f"検証コマンド `{lp.verify_cmd}` が通るよう修正してください。\n検証ログ抜粋:\n{summary}"
                )
                plan.refixes.append(t.task_id)
                ev("refix", task=t.task_id, attempt=t.attempts)
            else:
                plan.retries.append(t.task_id)
                ev("retry", task=t.task_id, attempt=t.attempts, reason=reason)
        else:
            t.status, t.finished_at = T_FAILED, now
            ev("task_failed", task=t.task_id, reason=reason, attempts=t.attempts)

    def _propagate_blocked(self, lp: LoopSpec, ev: Callable[..., None]) -> None:
        changed = True
        while changed:
            changed = False
            bad = {t.task_id for t in lp.backlog if t.status in (T_FAILED, T_BLOCKED)}
            for t in lp.backlog:
                if t.status == T_QUEUED and any(d in bad for d in t.depends_on):
                    t.status, t.last_error = T_BLOCKED, "dependency failed"
                    ev("task_blocked", task=t.task_id, reason="dependency failed")
                    changed = True

    def _trip(self, lp: LoopSpec, plan: ReconcilePlan, ev: Callable[..., None], reason: str) -> None:
        lp.status, lp.status_reason = "tripped", reason
        plan.escalate = reason
        plan.dispatch.clear()
        ev("escalate", reason=reason)

    # execution ------------------------------------------------------------

    def execute(self, plans: Iterable[ReconcilePlan]) -> list[dict[str, Any]]:
        """Launch reserved dispatches. Each launch re-validates its reservation under the lock."""
        launched: list[dict[str, Any]] = []
        for plan in plans:
            for order in plan.dispatch:
                with self._locked() as st:
                    lp = st["loops"].get(order.loop_id)
                    t = lp.task(order.task_id) if lp else None
                    if not lp or not t or t.dispatch_token != order.token or t.job_id or t.status != T_DISPATCHED:
                        continue  # reservation superseded -> never double-launch
                    backend = None
                    if not t.command:
                        backend = self.jobs.pick_backend(lp.backends or ["auto"], t.avoid_backends)
                    try:
                        job = self.jobs.launch(lp, t, token=order.token, backend=backend)
                    except Exception as exc:
                        t.status, t.dispatch_token, t.reserved_at = T_QUEUED, None, None
                        t.attempts = max(0, t.attempts - 1)
                        lp.total_iterations = max(0, lp.total_iterations - 1)
                        lp.consecutive_failures += 1
                        lp.event("launch_error", self.clock(), task=t.task_id, error=str(exc)[:200])
                        continue
                    t.job_id = job["id"]
                    t.backend = backend or job.get("backend_used")
                    t.job_history.append(job["id"])
                    if job.get("status") in ("failed",) and not job.get("pid"):
                        lp.event("launch_failed", self.clock(), task=t.task_id, job=job["id"])
                    launched.append({"loop_id": lp.loop_id, "task_id": t.task_id, "job_id": job["id"], "backend": t.backend})
        return launched

    def tick(self, channel_id: str | None = None, *, quota_mode: str | None = None, force: bool = False) -> list[ReconcilePlan]:
        plans = self.reconcile(channel_id, quota_mode=quota_mode, force=force)
        self.execute(plans)
        return plans

    # outbox (replenish requests / escalations / completion for the commander) -----

    def claim_outbox(self, channel_id: str | None = None) -> list[dict[str, Any]]:
        with self._locked() as st:
            out = []
            for m in st["outbox"]:
                if m.get("delivered"):
                    continue
                if channel_id not in (None, "all") and m.get("channel_id") != str(channel_id):
                    continue
                m["delivered"] = True
                out.append(dict(m))
            return out


# ── commander-facing formatting ─────────────────────────────────────────────


def format_outbox_prompt(msgs: list[dict[str, Any]]) -> str:
    """Internal prompt for the channel's commander agent (replenish / escalation / completion)."""
    lines = ["[システム通知: 作業ループ]"]
    for m in msgs:
        k, lid = m.get("kind"), m.get("loop_id")
        if k == "replenish":
            lines.append(
                f"- ループ `{lid}` の backlog が空で並列枠が {m.get('count')} 空いています（目標: {m.get('goal')}）。"
                f"目標未達なら次のタスクを {m.get('count')} 件以内で `!loop add {lid} <指示>` で投入し、"
                f"達成済みなら `!loop done {lid}` で完了にしてください。"
            )
        elif k == "escalate":
            lines.append(f"- ループ `{lid}` をサーキットブレーカーで停止しました（{m.get('reason')}）。オーナーへ状況と判断事項を報告してください。再開は `!loop resume {lid}`。")
        elif k == "completed":
            lines.append(f"- ループ `{lid}` の backlog が全て終了しました（done={m.get('done')}, failed={m.get('failed')}, blocked={m.get('blocked')}）。オーナーへ完了報告してください。")
        elif k == "quota_paused":
            lines.append(f"- ループ `{lid}` は利用枠（{m.get('mode')}）のため新規投入を一時停止中です。回復後に自動再開します。")
        elif k == "quota_resumed":
            lines.append(f"- ループ `{lid}` は利用枠が回復したため自動再開しました。")
    return "\n".join(lines)


def _clip(text: str, width: int) -> str:
    text = " ".join(str(text).split())
    if display_width(text) <= width:
        return text
    out = ""
    for ch in text:
        if display_width(out + ch + "…") > width:
            break
        out += ch
    return out + "…"


_ST_TAG = {T_QUEUED: "WAIT", T_DISPATCHED: "RUN", T_VERIFYING: "VRFY", T_DONE: "OK", T_FAILED: "NG", T_BLOCKED: "BLK"}


def format_loop_status(loops: LoopSpec | Iterable[LoopSpec], *, max_tasks: int = 8, quota_mode: str | None = None) -> str:
    """Smartphone-friendly status (Markdown 101: ### headings, no tables/rules, code lines <= 48 cols)."""
    items = [loops] if isinstance(loops, LoopSpec) else list(loops)
    if not items:
        return "作業ループはありません。"
    out: list[str] = []
    for lp in items:
        c = lp.counts()
        mode = quota_mode or "normal"
        eff = effective_concurrency(lp.target_concurrency, mode, lp.quota_pause_modes)
        out.append(f"### Loop `{lp.loop_id}` {lp.status.upper()}")
        out.append(_clip(lp.goal, 60))
        body = [
            f"並列 {len(lp.active_tasks())}/{lp.target_concurrency} (実効 {eff}, {mode})",
            f"待 {c[T_QUEUED]} 走 {c[T_DISPATCHED] + c[T_VERIFYING]} 済 {c[T_DONE]} 失 {c[T_FAILED]} 塞 {c[T_BLOCKED]}",
            f"反復 {lp.total_iterations}/{lp.max_total_iterations} 連続失敗 {lp.consecutive_failures}/{lp.max_consecutive_failures}",
        ]
        shown = sorted(lp.backlog, key=lambda t: (t.status not in TASK_ACTIVE, t.status != T_QUEUED, t.created_at))[:max_tasks]
        for t in shown:
            body.append(_clip(f"{_ST_TAG.get(t.status, t.status[:4]):<4} {t.task_id} {t.title}", MOBILE_WIDTH))
        if len(lp.backlog) > max_tasks:
            body.append(f"…ほか {len(lp.backlog) - max_tasks} 件")
        out.append("```")
        out.extend(_clip(b, MOBILE_WIDTH) for b in body)
        out.append("```")
        if lp.status_reason and lp.status != "active":
            out.append(f"-# 理由: {_clip(lp.status_reason, 44)}")
        out.append("")
    return "\n".join(out).rstrip()


# ── Discord / CLI command parsing ───────────────────────────────────────────


@dataclass
class LoopCommand:
    action: str
    loop_id: str | None = None
    args: dict[str, Any] = field(default_factory=dict)
    error: str = ""


LOOP_HELP = (
    "### !loop コマンド\n"
    "- `!loop new <並列数> <目標>` 新規ループ\n"
    "- `!loop add <id> <指示>` タスク追加（`after:<tid>` で依存）\n"
    "- `!loop status [id]` 状態表示\n"
    "- `!loop pause|resume|stop <id>`\n"
    "- `!loop target <id> <並列数>`\n"
    "- `!loop auto <id> on|off` 自動補充\n"
    "- `!loop done <id>` 目標達成で完了"
)

_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")


def parse_loop_command(text: str) -> LoopCommand | None:
    """Parse ``!loop ...`` (or ``loop ...``). Returns None if the text is not a loop command."""
    s = (text or "").strip()
    m = re.match(r"^!?loop\b(.*)$", s, re.IGNORECASE | re.DOTALL)
    if not m:
        return None
    rest = m.group(1).strip()
    if not rest:
        return LoopCommand("help")
    parts = rest.split(None, 1)
    verb = parts[0].lower()
    tail = parts[1].strip() if len(parts) > 1 else ""

    def need_id() -> tuple[str | None, str]:
        p = tail.split(None, 1)
        if not p or not _ID_RE.match(p[0]):
            return None, ""
        return p[0], (p[1].strip() if len(p) > 1 else "")

    if verb in ("help", "?"):
        return LoopCommand("help")
    if verb in ("new", "start", "create"):
        p = tail.split(None, 1)
        if len(p) < 2 or not p[0].isdigit() or int(p[0]) < 1:
            return LoopCommand("new", error="使い方: `!loop new <並列数> <目標>`")
        return LoopCommand("new", args={"target": int(p[0]), "goal": p[1].strip()})
    if verb in ("status", "ls", "list"):
        lid, _ = need_id()
        return LoopCommand("status", lid)
    if verb in ("pause", "resume", "stop", "done", "tick"):
        lid, _ = need_id()
        if not lid:
            return LoopCommand(verb, error=f"使い方: `!loop {verb} <id>`")
        return LoopCommand(verb, lid)
    if verb == "target":
        lid, r = need_id()
        if not lid or not r.isdigit() or int(r) < 1:
            return LoopCommand("target", lid, error="使い方: `!loop target <id> <並列数>`")
        return LoopCommand("target", lid, {"n": int(r)})
    if verb == "auto":
        lid, r = need_id()
        if not lid or r.lower() not in ("on", "off"):
            return LoopCommand("auto", lid, error="使い方: `!loop auto <id> on|off`")
        return LoopCommand("auto", lid, {"on": r.lower() == "on"})
    if verb == "add":
        lid, r = need_id()
        if not lid or not r:
            return LoopCommand("add", lid, error="使い方: `!loop add <id> <指示>`")
        deps: list[str] = []
        task_id = None
        words = []
        for w in r.split(" "):
            if w.startswith("after:"):
                deps += [d for d in w[6:].split(",") if d]
            elif w.startswith("id:") and len(w) > 3:
                task_id = w[3:]
            else:
                words.append(w)
        prompt = " ".join(words).strip()
        if not prompt:
            return LoopCommand("add", lid, error="指示が空です")
        args: dict[str, Any] = {"prompt": prompt, "depends_on": deps}
        if task_id:
            args["task_id"] = task_id
        return LoopCommand("add", lid, args)
    return LoopCommand(verb, error=f"不明なサブコマンド `{verb}`。`!loop help` を参照")


def handle_loop_command(text: str, *, channel_id: str, engine: LoopEngine | None = None, cwd: str = "", **loop_opts: Any) -> str | None:
    """Execute a parsed ``!loop`` command; returns the reply text (None if not a loop command)."""
    cmd = parse_loop_command(text)
    if cmd is None:
        return None
    if cmd.error:
        return cmd.error
    eng = engine or LoopEngine()
    try:
        if cmd.action == "help":
            return LOOP_HELP
        if cmd.action == "new":
            lp = eng.create_loop(channel_id=channel_id, goal=cmd.args["goal"], target_concurrency=cmd.args["target"], cwd=cwd, auto_replenish=True, **loop_opts)
            return f"ループ `{lp.loop_id}` を作成しました（並列 {lp.target_concurrency}）。`!loop add {lp.loop_id} <指示>` でタスク投入。"
        if cmd.action == "status":
            if cmd.loop_id:
                return format_loop_status(eng.get(cmd.loop_id), quota_mode=eng.quota())
            return format_loop_status(eng.list_loops(channel_id), quota_mode=eng.quota())
        if cmd.action == "add":
            ids = eng.add_tasks(cmd.loop_id, [dict(cmd.args, title=cmd.args["prompt"][:60])])
            eng.tick(channel_id)
            return f"タスク `{ids[0]}` を `{cmd.loop_id}` に追加しました。"
        if cmd.action == "pause":
            eng.set_status(cmd.loop_id, "paused", reason="owner")
            return f"`{cmd.loop_id}` を一時停止しました（実行中は継続）。"
        if cmd.action == "resume":
            eng.set_status(cmd.loop_id, "active", reason="owner")
            eng.tick(channel_id, force=True)
            return f"`{cmd.loop_id}` を再開しました。"
        if cmd.action == "stop":
            eng.set_status(cmd.loop_id, "stopped", reason="owner", kill_running=True)
            return f"`{cmd.loop_id}` を停止しました。"
        if cmd.action == "done":
            eng.mark_goal_reached(cmd.loop_id, "owner")
            return f"`{cmd.loop_id}` を完了にしました。"
        if cmd.action == "target":
            eng.set_target(cmd.loop_id, cmd.args["n"])
            eng.tick(channel_id, force=True)
            return f"`{cmd.loop_id}` の並列数を {cmd.args['n']} にしました。"
        if cmd.action == "auto":
            with eng._locked() as st:
                eng._get(st, cmd.loop_id).auto_replenish = cmd.args["on"]
            return f"`{cmd.loop_id}` の自動補充を {'ON' if cmd.args['on'] else 'OFF'} にしました。"
        if cmd.action == "tick":
            plans = eng.tick(channel_id, force=True)
            return f"reconcile 完了: dispatch {sum(len(p.dispatch) for p in plans)} 件"
    except LoopError as exc:
        return f"エラー: {exc}"
    return None


# ── CLI ─────────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="loop-ctl", description="DevBridge persistent work loop controller")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_tick = sub.add_parser("tick", help="reconcile + dispatch (run from cron / timer / daemon poll)")
    p_tick.add_argument("--channel", default=None)
    p_tick.add_argument("--force", action="store_true")
    p_run = sub.add_parser("run", help="reconcile forever every --interval seconds")
    p_run.add_argument("--interval", type=float, default=30.0)
    p_st = sub.add_parser("status")
    p_st.add_argument("--channel", default=None)
    p_cmd = sub.add_parser("cmd", help="execute a `!loop ...` command text")
    p_cmd.add_argument("--channel", default=os.environ.get("DEVBRIDGE_CHANNEL_ID", ""))
    p_cmd.add_argument("--cwd", default=os.getcwd())
    p_cmd.add_argument("text", nargs=argparse.REMAINDER)
    p_out = sub.add_parser("outbox", help="claim pending commander notifications")
    p_out.add_argument("--channel", default=None)
    args = ap.parse_args(argv)
    eng = LoopEngine()
    if args.cmd == "tick":
        plans = eng.tick(args.channel, force=args.force)
        print(json.dumps([{"loop": p.loop_id, "status": p.status, "actions": p.actions} for p in plans], ensure_ascii=False))
        return 0
    if args.cmd == "run":
        stop = threading.Event()
        while not stop.is_set():
            try:
                eng.tick()
            except Exception as exc:  # pragma: no cover - keep the loop alive
                print(f"tick error: {exc}", file=sys.stderr)
            stop.wait(args.interval)
        return 0
    if args.cmd == "status":
        print(format_loop_status(eng.list_loops(args.channel), quota_mode=eng.quota()))
        return 0
    if args.cmd == "cmd":
        reply = handle_loop_command(" ".join(args.text), channel_id=args.channel, engine=eng, cwd=args.cwd)
        print(reply or "(not a loop command)")
        return 0
    if args.cmd == "outbox":
        msgs = eng.claim_outbox(args.channel)
        print(format_outbox_prompt(msgs) if msgs else "")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
