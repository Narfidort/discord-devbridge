"""v2 end-to-end integration: bridge <-> loop_engine <-> bg_jobs <-> approval / audit / verifier <-> layout.

Real components, fake edges:
- real `LoopEngine`, real `bg_jobs` (detached worker subprocesses), real approval / audit / verifier,
- a fake Discord client, a fake channel agent (`run_agy`) and a fake `ai-worker` shell script,
- synchronous executors so every poll / tick is deterministic.

Scenarios (see the integration brief):
  a) `!loop start` -> tick -> parallel bg_jobs -> batched completion notice + ack -> outbox replenish
     prompt to the agent; no silent stall over a simulated 6 h window.
  b) daemon restart (exit 42 / crash) between claim and delivery -> un-acked notices are re-delivered.
  c) `!approve` / `!deny` / `!revoke` / `!approvals` / `!audit`: happy path, non-owner rejection,
     invalid arguments.
  d) `#status` board: harness.toml-driven, ACTIVE_STATES aware, <=48 cols in code blocks, Markdown 101.
"""
from __future__ import annotations

import re
import stat
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import GLOBAL_CH, PROJ_A_CH, PROJ_B_CH
from test_bridge_ux import OWNER_ID, harness, make_bridge, owner_msg  # noqa: F401  (harness = fixture)
from test_status_boards import assert_markdown_101

from devbridge import approval as AP
from devbridge import audit as AU
from devbridge import bg_jobs as BG
from devbridge import bridge as BR
from devbridge import loop_engine as LE
from devbridge import requests_queue as RQ
from devbridge.agy_runner import AgyResult
from devbridge.bridge import Room
from devbridge.common import display_width


# ------------------------------------------------------------------ harness

class SyncPool:
    """Stand-in for ThreadPoolExecutor: runs submitted work inline (deterministic tests)."""

    def __init__(self) -> None:
        self.calls = 0

    def submit(self, fn, *a, **k):
        self.calls += 1
        fn(*a, **k)

    def shutdown(self, wait: bool = True) -> None:
        pass


class FakeAgent:
    """Replaces `run_agy`: records prompts; `script` decides the reply per call."""

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.fail_next = 0
        self.on_prompt = None  # optional callback(prompt) -> None

    def __call__(self, *, prompt: str, **kw: Any) -> AgyResult:
        self.prompts.append(prompt)
        if self.on_prompt:
            self.on_prompt(prompt)
        if self.fail_next:
            self.fail_next -= 1
            return AgyResult(text=None, conversation_id=None, error="agent crashed")
        return AgyResult(text="了解しました。", conversation_id="conv-1")


def _wait_jobs(ids: list[str], timeout: float = 20.0) -> dict[str, dict]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        jobs = BG.get_jobs(ids, reconcile=True)
        if all(jobs.get(i, {}).get("status") in BG.TERMINAL_STATES for i in ids):
            return jobs
        time.sleep(0.1)
    raise AssertionError(f"jobs did not finish: {BG.get_jobs(ids, reconcile=False)}")


@pytest.fixture
def world(tmp_path, monkeypatch, own_file, state_files, harness):  # noqa: F811
    # isolated loop state
    monkeypatch.setattr(LE, "LOOPS_FILE", tmp_path / "loops.json")
    monkeypatch.setattr(LE, "LOOPS_LOCK_FILE", tmp_path / "loops.lock")
    # fake ai-worker (never reach a real AI backend from tests)
    worker = tmp_path / "fake-ai-worker"
    worker.write_text("#!/bin/sh\nsleep \"${FAKE_WORKER_SLEEP:-0}\"\necho \"fake worker: $*\" | cut -c1-200\nexit 0\n")
    worker.chmod(worker.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(BG, "AI_WORKER_BIN", str(worker))
    agent = FakeAgent()
    monkeypatch.setattr(BR, "run_agy", agent)
    b = make_bridge(tmp_path, monkeypatch)
    b.pool = SyncPool()
    b.loop_pool = SyncPool()
    b.loops.quota = lambda: "normal"
    monkeypatch.setattr(b, "_neon_mode", lambda model: ("normal", "g", "ok"))
    monkeypatch.setattr(b, "refresh_dashboard", lambda force=False: None)
    monkeypatch.setattr(BR, "write_mode_file", lambda *a, **k: None)
    # every base channel already has a read cursor -> polls look at notifications immediately
    b.update_state(lambda s: s["seen"].update({r.cid: "0" for r in b._base_channels()}))
    main = next(r for r in b._base_channels() if r.cid == PROJ_B_CH)
    return {"bridge": b, "agent": agent, "room": main, "tmp": tmp_path, "worker": worker}


def run_cmd(b: BR.DevBridge, room: Room, text: str, author: str = OWNER_ID) -> str:
    """Send a command through the real `_process_room` path and return the bot reply."""
    before = len(b.discord.sent)
    b._process_room(room, [owner_msg(text, author=author)])
    new = [t for c, t in b.discord.sent[before:] if c == room.cid]
    return "\n".join(new)


def notification_prompts(agent: FakeAgent) -> list[str]:
    return [p for p in agent.prompts if "[システム通知: 作業ループ]" in p or "バックグラウンドジョブ" in p]


# ------------------------------------------------------------------ a) loop E2E

def test_a_loop_start_tick_parallel_batch_ack_and_replenish(world, monkeypatch):
    b, agent, room = world["bridge"], world["agent"], world["room"]
    monkeypatch.setenv("FAKE_WORKER_SLEEP", "1")

    reply = run_cmd(b, room, "!loop start 2 カバレッジを 90% にする")
    lid = re.search(r"ループ `([^`]+)` を作成", reply).group(1)
    lp = b.loops.get(lid)
    # harness.toml [loop] / [verification] were applied to the new loop
    assert lp.target_concurrency == 2 and lp.auto_replenish and lp.domain == "proj-b"
    assert lp.default_max_retries == 2 and lp.max_consecutive_failures == 4
    assert lp.verify_cmd == "python3 -c 'print('\"'\"'ok'\"'\"')'"
    assert lp.cwd == str(room.cwd)

    b.loops.add_tasks(lid, [{"task_id": "t1", "title": "単体テスト追加", "prompt": "add unit tests"},
                            {"task_id": "t2", "title": "統合テスト追加", "prompt": "add integration tests"}])
    plans = b.run_loop_tick()
    assert [len(p.dispatch) for p in plans] == [2]
    lp = b.loops.get(lid)
    ids = [lp.task("t1").job_id, lp.task("t2").job_id]
    assert all(ids) and len(set(ids)) == 2
    running = BG.get_jobs(ids, reconcile=False)
    assert all(running[i]["status"] in BG.ACTIVE_STATES for i in ids)  # both in flight at once
    assert {running[i]["loop_id"] for i in ids} == {lid}

    # while jobs run, polls deliver nothing
    assert b.poll_once() == 0 and notification_prompts(agent) == []

    jobs = _wait_jobs(ids)
    assert all(j["status"] == "done" and j["verification_status"] == "pass" for j in jobs.values())

    # one poll -> ONE batched notification containing both completions, then acked
    agent.prompts.clear()
    assert b.poll_once() == 1
    assert len(agent.prompts) == 1
    assert "単体テスト追加" in agent.prompts[0] and "統合テスト追加" in agent.prompts[0]
    after = BG.get_jobs(ids, reconcile=False)
    assert all(after[i]["notified"] is True for i in ids)
    assert not b.load_state()["pending_delivery"]
    # verification verdicts of delivered jobs were recorded in the audit log
    vev = AU.query_audit(event_type="verification")
    assert {e["meta"]["job_id"] for e in vev} >= set(ids) and all(e["decision"] == "pass" for e in vev)
    # nothing is delivered twice
    assert b.poll_once() == 0

    # tick collects the finished tasks -> backlog empty -> replenish request in the outbox
    plans = b.run_loop_tick()
    assert plans[0].replenish == 2
    agent.prompts.clear()

    def agent_adds_next_task(prompt: str) -> None:  # the commander answers via `ops-loop add`
        if "backlog が空" in prompt:
            LE.handle_loop_command(f"loop add {lid} 次のタスク id:t3", channel_id=room.cid, engine=b.loops)

    agent.on_prompt = agent_adds_next_task
    assert b.poll_once() == 1
    assert len(agent.prompts) == 1
    p = agent.prompts[0]
    assert "[システム通知: 作業ループ]" in p and f"`!loop add {lid} <指示>`" in p and "ops-loop" in p
    assert not b.load_state()["pending_delivery"]
    lp = b.loops.get(lid)
    assert lp.task("t3") is not None and lp.task("t3").status in LE.TASK_ACTIVE  # dispatched -> work continues
    _wait_jobs([lp.task("t3").job_id])


def test_a_no_silent_stall_over_six_hours(world):
    """Agent ignores every replenish request: the loop keeps re-asking on cooldown and finally
    escalates to the owner. At no point is it `active` with free slots and nothing scheduled."""
    b, agent, room = world["bridge"], world["agent"], world["room"]
    clock = [1_900_000_000.0]
    b.loops.clock = lambda: clock[0]
    lp = b.loops.create_loop(channel_id=room.cid, goal="ずっと続く仕事", target_concurrency=2,
                             cwd=str(room.cwd), auto_replenish=True, loop_id="Lstall")
    start = clock[0]
    deliveries: list[float] = []
    agent.on_prompt = lambda p: deliveries.append(clock[0]) if "[システム通知: 作業ループ]" in p else None
    for _ in range(0, 6 * 3600, 60):
        clock[0] += 60
        b.run_loop_tick()
        b.poll_once()
    lp = b.loops.get("Lstall")
    assert lp.status == "tripped" and "replenish" in lp.status_reason
    assert deliveries, "agent was never asked for more work"
    gaps = [b2 - a for a, b2 in zip([start] + deliveries, deliveries)]
    assert max(gaps) <= lp.replenish_cooldown_sec + 120  # never silent longer than one cooldown
    assert any("サーキットブレーカー" in p for p in agent.prompts)  # escalation reached the agent
    assert len(deliveries) == lp.max_replenish_requests + 1  # 6 replenish asks + 1 escalation
    assert not b.load_state()["pending_delivery"]


def test_a_loop_tick_is_non_blocking_and_never_overlaps(world, monkeypatch):
    b = world["bridge"]
    b.loop_pool = __import__("concurrent.futures").futures.ThreadPoolExecutor(max_workers=1)
    gate = __import__("threading").Event()
    calls = []

    def slow_tick(*a, **k):
        calls.append(1)
        gate.wait(5)
        return []

    monkeypatch.setattr(b.loops, "tick", slow_tick)
    b.last_loop_tick = 0.0
    t0 = time.time()
    b.poll_once()  # schedules the tick on loop_pool and returns immediately
    assert time.time() - t0 < 2.0
    deadline = time.time() + 3
    while not calls and time.time() < deadline:
        time.sleep(0.01)
    assert calls == [1] and b.loop_tick_lock.locked()
    assert b.schedule_loop_tick(force=True) is False  # a tick is still running -> no overlap
    gate.set()
    b.loop_pool.shutdown(wait=True)
    assert not b.loop_tick_lock.locked()
    assert b.schedule_loop_tick() is False  # throttled by reconcile_interval_sec


def test_a_outbox_kept_on_agent_failure_and_busy_room(world):
    b, agent, room = world["bridge"], world["agent"], world["room"]
    b.loops.create_loop(channel_id=room.cid, goal="g", target_concurrency=1, cwd=str(room.cwd),
                        auto_replenish=True, loop_id="Lkeep")
    b.run_loop_tick()  # -> replenish in outbox

    # room busy (an owner turn is running): nothing is claimed
    with b.active_lock:
        b.active_rooms[room.cid] = {"where": room.name, "since": time.time()}
    assert b.poll_once() == 0
    assert any(not m["delivered"] for m in LE.read_json(LE.LOOPS_FILE, {})["outbox"])
    with b.active_lock:
        b.active_rooms.clear()

    # agent fails twice -> kept pending (attempts counted), third failure -> plain Discord fallback
    agent.fail_next = 3
    b.poll_once()
    pend = b.load_state()["pending_delivery"][room.cid]
    assert pend["attempts"] == 1 and len(pend["outbox"]) == 1
    b.poll_once()
    assert b.load_state()["pending_delivery"][room.cid]["attempts"] == 2
    b.poll_once()
    assert not b.load_state()["pending_delivery"]
    assert any("作業ループ通知を直接お知らせします" in t for t in b.discord.texts(room.cid))
    assert len(agent.prompts) == 3 and all("Lkeep" in p for p in agent.prompts)


def test_a_loop_completion_verification_gate(world, monkeypatch):
    """[verification]: a finished backlog is only 'complete' after the final check passes."""
    b, agent, room = world["bridge"], world["agent"], world["room"]
    ws = Path(room.cwd)
    marker = ws / "ok.marker"
    marker.write_text("1")
    vcmd = "test -f ok.marker"
    b.loops.create_loop(channel_id=room.cid, goal="仕上げ", target_concurrency=1, cwd=str(ws), domain="proj-b",
                        auto_replenish=False, verify_cmd=vcmd, loop_id="Lgate",
                        tasks=[{"task_id": "t1", "title": "実装", "command": ["true"]}])
    b.run_loop_tick()
    _wait_jobs([b.loops.get("Lgate").task("t1").job_id])
    b.poll_once()  # bg completion notice
    marker.unlink()  # something broke after the task's own check
    b.run_loop_tick()  # -> completed event
    agent.prompts.clear()
    b.poll_once()
    p = agent.prompts[-1]
    assert "[最終検証 FAIL]" in p and "vfix1" in p and "test -f ok.marker" in p
    assert any("**検証 FAIL**" in t for t in b.discord.texts(room.cid))
    lp = b.loops.get("Lgate")
    assert lp.status == "active" and lp.task("vfix1") is not None
    fails = AU.query_audit(event_type="verification", decision="fail")
    assert fails and fails[-1]["meta"]["loop_id"] == "Lgate"

    # the fix task runs (fake ai-worker), the marker is back -> final gate passes
    marker.write_text("1")
    b.run_loop_tick()
    _wait_jobs([b.loops.get("Lgate").task("vfix1").job_id])
    b.poll_once()
    b.run_loop_tick()
    agent.prompts.clear()
    b.poll_once()
    assert "[最終検証 PASS]" in agent.prompts[-1]
    assert b.loops.get("Lgate").status == "completed"
    assert AU.query_audit(event_type="verification", decision="pass")


def test_a_loop_command_limits_and_owner_check(world):
    b, room = world["bridge"], world["room"]
    assert "最大 3" in run_cmd(b, room, "!loop start 9 too wide")
    assert "最大 3" in run_cmd(b, room, "!loop target L1 7")
    assert "オーナー専用" in b._handle_builtin(room, "!loop start 1 x", owner_msg("!loop start 1 x", author="666"))
    assert "オーナー専用" in b._handle_builtin(room, "!loop start 1 x", owner_msg("!loop start 1 x", bot=True))
    assert "オーナー専用" in b._handle_builtin(room, "!loop start 1 x")  # synthetic message, no author
    assert b.loops.list_loops() == []
    assert "作業ループはありません" in run_cmd(b, room, "!loops")
    assert "使い方" in run_cmd(b, room, "!loop start")
    assert "!loop コマンド" in run_cmd(b, room, "!loop")


# ------------------------------------------------------------------ b) restart / redelivery

def _finished_job(room: Room, title: str) -> dict:
    j = BG.start_job(channel_id=room.cid, title=title, command=["python3", "-c", f"print('{title} ok')"],
                     cwd=room.cwd, channel_name=room.name, notify=True)
    return _wait_jobs([j["id"]])[j["id"]]


def test_b_restart_after_claim_redelivers_from_pending(world, tmp_path, monkeypatch):
    b1, agent, room = world["bridge"], world["agent"], world["room"]
    job = _finished_job(room, "再起動前に完了")
    # daemon 1 claims + persists, then "dies" (exit 42) before the agent run happens
    monkeypatch.setattr(b1, "_process_room", lambda *a, **k: None)
    assert b1.poll_once() == 1
    assert b1.load_state()["pending_delivery"][room.cid]["jobs"] == [job["id"]]
    assert BG.get_jobs([job["id"]], reconcile=False)[job["id"]]["notified"] is False  # leased, not acked

    # daemon 2 (fresh process, same state) re-delivers right away, without waiting for the lease
    b2 = make_bridge(tmp_path, monkeypatch)
    b2.pool, b2.loop_pool = SyncPool(), SyncPool()
    monkeypatch.setattr(b2, "_neon_mode", lambda model: ("normal", "g", "ok"))
    monkeypatch.setattr(b2, "refresh_dashboard", lambda force=False: None)
    agent.prompts.clear()
    assert b2.poll_once() == 1
    assert len(agent.prompts) == 1 and "再起動前に完了" in agent.prompts[0]
    assert BG.get_jobs([job["id"]], reconcile=False)[job["id"]]["notified"] is True
    assert not b2.load_state()["pending_delivery"]
    assert b2.poll_once() == 0  # exactly once


def test_b_crash_between_claim_and_persist_recovers_after_lease(world, tmp_path, monkeypatch):
    b, agent, room = world["bridge"], world["agent"], world["room"]
    job = _finished_job(room, "リース切れで再配信")
    BG.claim_unnotified_batch(room.cid)  # a previous process claimed it and died immediately
    assert b.poll_once() == 0  # still leased -> nothing yet (no duplicate while the lease holds)
    real = BG.claim_unnotified_batch
    monkeypatch.setattr(BR, "claim_unnotified_batch", lambda cid: real(cid, now=time.time() + 601))
    assert b.poll_once() == 1
    assert "リース切れで再配信" in agent.prompts[-1]
    assert BG.get_jobs([job["id"]], reconcile=False)[job["id"]]["notified"] is True


def test_b_discord_failure_keeps_notification_pending(world):
    b, agent, room = world["bridge"], world["agent"], world["room"]
    job = _finished_job(room, "送信失敗")
    b.discord.fail_send = 2  # agent reply AND the plain fallback both fail
    b.poll_once()
    assert BG.get_jobs([job["id"]], reconcile=False)[job["id"]]["notified"] is False
    assert b.load_state()["pending_delivery"][room.cid]["jobs"] == [job["id"]]
    b.poll_once()  # Discord is back
    assert BG.get_jobs([job["id"]], reconcile=False)[job["id"]]["notified"] is True
    assert not b.load_state()["pending_delivery"]
    assert sum("送信失敗" in p for p in agent.prompts) == 2


def test_b_agent_failure_falls_back_to_plain_notice(world):
    b, agent, room = world["bridge"], world["agent"], world["room"]
    job = _finished_job(room, "プレーン通知")
    agent.fail_next = 1
    b.poll_once()
    assert any(t.startswith("「プレーン通知」が完了しました") for t in b.discord.texts(room.cid))
    assert BG.get_jobs([job["id"]], reconcile=False)[job["id"]]["notified"] is True


def test_b_outbox_survives_restart(world, tmp_path, monkeypatch):
    b1, agent, room = world["bridge"], world["agent"], world["room"]
    b1.loops.create_loop(channel_id=room.cid, goal="g", target_concurrency=1, cwd=str(room.cwd),
                         auto_replenish=True, loop_id="Lrst")
    b1.run_loop_tick()
    monkeypatch.setattr(b1, "_process_room", lambda *a, **k: None)
    b1.poll_once()  # outbox claimed (marked delivered in loops.json) + persisted, then crash
    assert b1.loops.claim_outbox(room.cid) == []
    b2 = make_bridge(tmp_path, monkeypatch)
    b2.pool, b2.loop_pool = SyncPool(), SyncPool()
    b2.loops.quota = lambda: "normal"
    monkeypatch.setattr(b2, "_neon_mode", lambda model: ("normal", "g", "ok"))
    monkeypatch.setattr(b2, "refresh_dashboard", lambda force=False: None)
    agent.prompts.clear()
    assert b2.poll_once() == 1
    assert "Lrst" in agent.prompts[0] and not b2.load_state()["pending_delivery"]


def test_b_owner_turn_absorbs_pending_jobs_without_duplicates(world):
    b, agent, room = world["bridge"], world["agent"], world["room"]
    job = _finished_job(room, "会話に吸収")
    b._add_pending(room.cid, [job], [])
    b._process_room(room, [owner_msg("進捗どう？")])  # owner turn injects the finished job as context
    assert "会話に吸収" in agent.prompts[-1]
    agent.prompts.clear()
    assert b.poll_once() == 0 and agent.prompts == []
    assert not b.load_state()["pending_delivery"]


# ------------------------------------------------------------------ c) approval / audit commands

@pytest.fixture
def approval_req(world):
    req = RQ.submit_request(
        "global", "承認依頼: 本番設定の変更", "設定を 1 行変えたい",
        origin={"channel_id": PROJ_A_CH, "channel_name": "#proj-a", "domain": "proj-a"},
        scope_paths=["/srv/prod-app"], scope_actions=["protected_write"],
    )
    return req


def g_room() -> Room:
    return Room(cid=GLOBAL_CH, name="#global", is_thread=False, kind="global", domain="global")


def test_c_approve_approvals_revoke_happy_path(world, approval_req):
    b = world["bridge"]
    room = g_room()
    out = run_cmd(b, room, f"!approve {approval_req['id'].lower()} ttl=45m uses=2")
    assert "**承認** `REQ-001` → `AP-001`" in out and "protected_write" in out and "45分" in out and "2回" in out
    grant = AP.list_approvals()[0]
    assert grant.domain == "proj-a" and grant.max_uses == 2 and grant.granted_by == f"discord:{OWNER_ID}"
    assert 45 * 60 - 5 <= grant.expires_at - grant.created_at <= 45 * 60 + 5
    assert RQ.get_request("REQ-001")["status"] == "resolved"
    # the requesting channel was notified through the bridge's Discord client
    assert any(c == PROJ_A_CH for c, _ in b.discord.sent)
    # the grant actually lifts the borrow-check denial for that domain / path / action
    assert AP.use_approval("proj-a", "/srv/prod-app/config.yml", "protected_write") is not None
    assert AP.use_approval("proj-b", "/srv/prod-app/config.yml", "protected_write") is None

    lst = run_cmd(b, room, "!approvals")
    assert "`AP-001`" in lst and "**proj-a**" in lst and all(display_width(ln) <= 48 for ln in lst.splitlines())

    assert "**取消** `AP-001`" in run_cmd(b, room, "!revoke ap-001 もう不要")
    assert AP.list_approvals() == [] and "有効なものはありません" in run_cmd(b, room, "!approvals")
    assert "既に `revoked`" in run_cmd(b, room, "!revoke AP-001")
    assert AP.use_approval("proj-a", "/srv/prod-app/config.yml", "protected_write") is None


def test_c_deny_and_audit(world, approval_req):
    b = world["bridge"]
    room = g_room()
    out = run_cmd(b, room, f"!deny {approval_req['id']} 本番凍結期間のため")
    assert "**却下** `REQ-001`" in out and "本番凍結期間" in out
    assert RQ.get_request("REQ-001")["status"] == "rejected"
    assert "既に" in run_cmd(b, room, "!deny REQ-001")
    assert "既に" in run_cmd(b, room, "!approve REQ-001")
    aud = run_cmd(b, room, "!audit 24h")
    assert aud.startswith("**AUDIT** 直近24h") and "却下1" in aud
    assert all(display_width(ln) <= 48 for ln in aud.splitlines())
    assert "直近168h" in run_cmd(b, room, "!audit 7d")
    assert "直近48h" in run_cmd(b, room, "!audit 48")
    assert "直近24h" in run_cmd(b, room, "!audit")


def test_c_non_owner_is_rejected(world, approval_req):
    b = world["bridge"]
    room = g_room()
    for text in (f"!approve {approval_req['id']}", f"!deny {approval_req['id']}", "!revoke AP-001"):
        for msg in (owner_msg(text, author="666"), owner_msg(text, bot=True), None):
            out = b._handle_builtin(room, text, msg)
            assert "オーナー専用" in out, (text, msg)
    assert AP.list_approvals(active_only=False) == []
    assert RQ.get_request("REQ-001")["status"] == "pending"
    denies = AU.query_audit(event_type="command", decision="deny")
    assert len(denies) == 9 and {e["actor"] for e in denies} >= {"666"}

    # a non-owner message never even reaches the command handler through polling
    b.discord.inbox[GLOBAL_CH] = [owner_msg(f"!approve {approval_req['id']}", mid="5", author="666")]
    b.poll_once()
    assert AP.list_approvals(active_only=False) == [] and b.discord.texts(GLOBAL_CH) == []
    # read-only views stay available
    assert "承認トークン" in b._handle_builtin(room, "!approvals", owner_msg("!approvals", author="666"))


@pytest.mark.parametrize("text, expect", [
    ("!approve", "使い方: `!approve"),
    ("!approve FOO-1", "形式が不正"),
    ("!approve REQ-001 ttl=abc", "ttl が不正"),
    ("!approve REQ-001 ttl=0s", "ttl が不正"),
    ("!approve REQ-001 ttl=48h", "ttl が不正"),
    ("!approve REQ-001 ttl=5s", "ttl が不正"),
    ("!approve REQ-001 uses=0", "uses が不正"),
    ("!approve REQ-001 uses=x", "uses が不正"),
    ("!approve REQ-001 bogus=1", "不明な引数"),
    ("!approve REQ-001 7", "不明な引数"),
    ("!approve REQ-999", "存在しません"),
    ("!deny", "使い方: `!deny"),
    ("!deny 123", "形式が不正"),
    ("!deny REQ-999 x", "存在しません"),
    ("!revoke", "使い方: `!revoke"),
    ("!revoke XYZ", "形式が不正"),
    ("!revoke AP-999", "存在しません"),
    ("!audit abc", "使い方: `!audit"),
    ("!audit 0", "使い方: `!audit"),
    ("!audit 9999h", "使い方: `!audit"),
])
def test_c_invalid_arguments(world, approval_req, text, expect):
    b = world["bridge"]
    out = run_cmd(b, g_room(), text)
    assert expect in out, out
    assert AP.list_approvals(active_only=False) == []
    assert RQ.get_request("REQ-001")["status"] == "pending"


def test_c_approve_short_ttl_form(world, approval_req):
    b = world["bridge"]
    out = run_cmd(b, g_room(), "!approve REQ-001 2h")
    assert "120分" in out


def test_c_parsers():
    assert BR.parse_duration("30m") == 1800 and BR.parse_duration("2h") == 7200
    assert BR.parse_duration("90") == 90 and BR.parse_duration("1d") == 86400
    assert BR.parse_duration("0") is None and BR.parse_duration("-5m") is None and BR.parse_duration("") is None
    assert BR.parse_hours("24h") == 24 and BR.parse_hours("7d") == 168 and BR.parse_hours("48") == 48
    assert BR.parse_hours("30m") is None and BR.parse_hours("721") is None


# ------------------------------------------------------------------ d) #status board

def test_d_status_board_is_harness_driven_and_markdown_101(world, monkeypatch, approval_req):
    b, room = world["bridge"], world["room"]
    seen_specs = []

    def fake_states(spec=None):
        seen_specs.append(spec)
        return {u: "UP" for u, _ in (spec or ())}

    monkeypatch.setattr(BR, "service_states", fake_states)
    # live data in every section
    b.loops.create_loop(channel_id=room.cid, goal="ダッシュボードに出るループ", target_concurrency=2,
                        cwd=str(room.cwd), loop_id="Ldash")
    AP.grant_approval("proj-b", ["/srv/proj-b"], ["write"], ttl_sec=600)
    AU.log_event("access", domain="proj-a", decision="deny", target="/srv/prod-app/x")
    AU.log_event("access", domain="proj-b", decision="allow", target="/srv/proj-b/x")
    queued = BG.start_job(channel_id=room.cid, title="待機中ジョブ", command=["sleep", "2"], cwd=room.cwd, notify=False)

    b1, b2 = b.build_status_boards(allow_network=False, threads=[{"id": "1" * 19}])
    assert b1.startswith("## ACME-OPS STATUS")
    assert seen_specs[-1] == (("acme-api.service", "api"),)
    assert "api        UP" in b1
    assert re.search(r"\*\*bg-task\*\* 稼働 1", b1)  # queued/running both count (ACTIVE_STATES)
    assert "**Loops** 稼働 1" in b1 and "`Ldash`" in b1
    assert "**承認** 待ち 1 · 有効 1" in b1 and "`REQ-001`" in b1
    assert "**Audit 24h**" in b1 and "deny 1" in b1 and "allow 1" in b1
    for board in (b1, b2):
        assert len(board) <= 1950
        assert max(display_width(ln) for ln in board.splitlines()) <= 48
        assert_markdown_101(board)
    BG.kill_job(queued["id"])


def test_d_status_board_without_harness_uses_safe_defaults(world, tmp_path, monkeypatch):
    b = world["bridge"]
    monkeypatch.setenv("DEVBRIDGE_CONFIG_PATH", str(tmp_path / "nope.toml"))
    monkeypatch.setattr(BR, "service_states", lambda spec=None: {})
    b1, _ = b.build_status_boards(allow_network=False, threads=[])
    assert b1.startswith("## DEVBRIDGE STATUS") and "監視対象なし" in b1
    assert_markdown_101(b1)


def test_d_help_is_markdown_101(world):
    h = world["bridge"]._handle_builtin(g_room(), "!help")
    assert_markdown_101(h)
    assert all(display_width(ln) <= 48 for ln in h.splitlines())
