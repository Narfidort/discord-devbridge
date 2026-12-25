"""#status Board 1 (<INSTANCE> STATUS, harness.toml-driven) + in-place 2-board update."""
from __future__ import annotations

import json
import re

import pytest

from devbridge import layout as LY
from devbridge.common import display_width

NOW = 1_798_170_000.0

HARNESS = """
[instance]
name = "acme-ops"
default_project = "acme-app"

[services.api]
unit = "acme-api.service"
label = "api"

[services.worker]
unit = "acme-worker"
label = "worker"

[services.web]
unit = "acme-web.service"
label = "web"

[services.db]
unit = "acme-db.service"
label = "db"

[services.cache]
unit = "acme-cache.service"
label = "cache-long-label"
"""


@pytest.fixture(autouse=True)
def harness(tmp_path, monkeypatch):
    p = tmp_path / "harness.toml"
    p.write_text(HARNESS, encoding="utf-8")
    monkeypatch.setenv("DEVBRIDGE_CONFIG_PATH", str(p))
    return p


def _services(**down):
    st = {u: "UP" for u, _ in LY.status_services()}
    st.update(down)
    return st


def _board(**over):
    kw = dict(
        host={"host": "host-1", "uptime": "12d3h", "load": "0.52", "mem": "41%", "disk": "63%"},
        model="model-x",
        mode_label="通常",
        busy="待機中 (host-1)",
        services=_services(**{"acme-db.service": "DOWN", "acme-cache.service": "WAIT"}),
        jobs=[
            {"id": "bg-1", "title": "old done", "status": "done", "started_at": NOW - 900, "finished_at": NOW - 600},
            {"id": "bg-2", "title": "failed build", "status": "failed", "started_at": NOW - 500, "finished_at": NOW - 400},
            {"id": "bg-3", "title": "proj-a backtest 長いタイトルが入ってもスマホで崩れない", "status": "running", "started_at": NOW - 185},
            {"id": "bg-4", "title": "x", "status": "killed", "started_at": NOW - 50, "finished_at": NOW - 40},
            {"id": "bg-5", "title": "y", "status": "done", "started_at": NOW - 30, "finished_at": NOW - 20},
            {"id": "bg-6", "title": "queued one", "status": "queued", "started_at": NOW - 5},
            {"id": "bg-7", "title": "verifying one", "status": "verifying", "started_at": NOW - 65},
        ],
        requests=[{"id": f"REQ-00{i}", "to": "global", "title": f"依頼 {i}"} for i in range(1, 6)],
        locks=[{"id": "LK-001", "resource": "/srv/proj-a/exec/very/deep/path/file.py", "expires_at": NOW + 720}],
        threads=[{"id": str(10**18 + i)} for i in range(11)],
        now=NOW,
    )
    kw.update(over)
    return LY.build_system_board(**kw)


def assert_markdown_101(text: str) -> None:
    """Discord Markdown 101 (outside code fences): only #..### headings, no horizontal rules,
    no pipe tables, no LaTeX; fences balanced; every line inside a fence <= 48 columns."""
    assert text.count("```") % 2 == 0, "unbalanced code fence"
    prose: list[str] = []
    in_code = False
    for ln in text.splitlines():
        if ln.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            assert display_width(ln) <= 48, ln
        else:
            prose.append(ln)
    body = "\n".join(prose)
    assert not re.search(r"^\s{0,3}#{4,}", body, re.M), "H4+ heading"
    assert not re.search(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$", body, re.M), "horizontal rule"
    assert not re.search(r"^\s*\|.*\|\s*$", body, re.M), "pipe table"
    assert "$$" not in body and not re.search(r"\$[^$\s][^$]*\$", body), "LaTeX"


def test_status_services_from_harness():
    assert LY.status_services() == (
        ("acme-api.service", "api"), ("acme-worker", "worker"), ("acme-web.service", "web"),
        ("acme-db.service", "db"), ("acme-cache.service", "cache-long-label"),
    )


def test_board1_content_and_limits():
    b = _board()
    assert b.startswith("## ACME-OPS STATUS")
    for label in ("api", "worker", "web", "db", "cache-long"):
        assert label in b
    assert "DOWN/停止中: db, cache-long-label" in b
    # ACTIVE_STATES: queued + running + verifying all count as active
    assert "**bg-task** 稼働 3" in b and "`RUN` 3m" in b and "`WAIT`" in b and "`VRFY`" in b
    assert "**ops-req** 未処理 5" in b and "ほか 2 件" in b
    assert "**ops-lock** 1" in b and "`LK-001`" in b and "残12m" in b
    assert "**Threads** 11" in b and "ほか 5" in b
    assert len(b) <= 1950
    assert max(display_width(ln) for ln in b.splitlines()) <= 48
    assert_markdown_101(b)


def test_board1_empty_sections():
    b = _board(jobs=[], requests=[], locks=[], threads=[], services=_services())
    assert "- なし" in b and "DOWN/停止中" not in b and "**Threads** 0" in b
    assert "**Loops** 稼働 0" in b and "**承認** 待ち 0 · 有効 0" in b
    assert_markdown_101(b)


def test_board1_without_services_configured(tmp_path, monkeypatch):
    p = tmp_path / "bare.toml"
    p.write_text('[instance]\nname = "solo"\n', encoding="utf-8")
    monkeypatch.setenv("DEVBRIDGE_CONFIG_PATH", str(p))
    b = _board(services={})
    assert b.startswith("## SOLO STATUS") and "監視対象なし" in b
    assert LY.service_states() == {}


def test_board1_loops_approvals_audit():
    loops = [
        {"loop_id": "L1", "status": "active", "target_concurrency": 3, "goal": "テスト網羅率を上げる",
         "backlog": [{"status": "dispatched"}, {"status": "verifying"}, {"status": "done"}]},
        {"loop_id": "L2", "status": "tripped", "target_concurrency": 1, "goal": "壊れたループ", "backlog": []},
        {"loop_id": "L3", "status": "completed", "target_concurrency": 1, "goal": "done", "backlog": []},
    ]
    reqs = [
        {"id": "REQ-007", "to": "global", "title": "承認依頼", "from_domain": "proj-a",
         "scope_paths": ["/srv/prod-app"], "scope_actions": ["protected_write"]},
        {"id": "REQ-008", "to": "global", "title": "普通の依頼", "from_domain": "proj-b"},
    ]
    audit = {"since_hours": 24, "total": 42, "allow": 30, "deny": 5, "warn": 2,
             "approval": {"grant": 1, "consume": 3}, "verification_pass": 4, "verification_fail": 1}
    b = _board(loops=loops, requests=reqs, approvals=[object()], audit=audit)
    assert "**Loops** 稼働 1 · 要対応 1" in b
    assert "`TRIP` `L2`" in b and "`ACT` `L1` 2/3" in b and "L3" not in b
    assert "**承認** 待ち 1 · 有効 1" in b and "`REQ-007` proj-a protected_write" in b
    assert "`!approve REQ-007`" in b
    assert "**Audit 24h** 42 件" in b and "deny 5" in b and "verify 4/5" in b
    assert len(b) <= 1950 and max(display_width(ln) for ln in b.splitlines()) <= 48
    assert_markdown_101(b)


def test_board1_hard_guard_on_huge_input():
    b = _board(threads=[{"id": "1" * 19} for _ in range(8)], jobs=[{"id": "j", "title": "t" * 500, "status": "running", "started_at": NOW}] * 50,
               loops=[{"loop_id": f"L{i}", "status": "active", "goal": "g" * 300, "backlog": []} for i in range(30)],
               audit={"since_hours": 24, "total": 10**9, "allow": 10**9, "deny": 10**9, "warn": 10**9,
                      "approval": {"grant": 10**6, "consume": 10**6}, "verification_pass": 10**6, "verification_fail": 10**6})
    assert len(b) <= 1950
    assert max(display_width(ln) for ln in b.splitlines()) <= 48
    assert_markdown_101(b)


def test_service_states_maps_systemctl(monkeypatch):
    calls = []

    class R:
        stdout = "active\ninactive\nactivating\nfailed\n"

    def fake_run(argv, **k):
        calls.append(argv)
        return R()

    monkeypatch.setattr(LY.subprocess, "run", fake_run)
    st = LY.service_states((("a", "a"), ("b.service", "b"), ("c.timer", "c"), ("d", "d"), ("e", "e")))
    assert st == {"a": "UP", "b.service": "DOWN", "c.timer": "WAIT", "d": "DOWN", "e": "DOWN"}
    assert calls[0] == ["systemctl", "is-active", "a.service", "b.service", "c.timer", "d.service", "e.service"]
    # default: harness.toml [services.*]
    st2 = LY.service_states()
    assert set(st2) == {u for u, _ in LY.status_services()}


def test_host_info_shape():
    h = LY.host_info()
    assert set(h) == {"host", "uptime", "load", "mem", "disk"}


class FakeClient:
    def __init__(self, fail_edit=()):
        self.fail_edit = set(fail_edit)
        self.edits, self.sent, self.pins = [], [], []
        self._n = 500

    def edit_message(self, cid, mid, body):
        if mid in self.fail_edit:
            raise RuntimeError("404 Unknown Message")
        self.edits.append((cid, mid, body))
        return {"id": mid}

    def send_message(self, cid, body):
        self._n += 1
        self.sent.append((cid, body))
        return [{"id": str(self._n)}]

    def pin_message(self, cid, mid):
        self.pins.append(mid)


def test_update_status_boards_in_place_and_repost(tmp_path, monkeypatch):
    lf = tmp_path / "layout.json"
    monkeypatch.setattr(LY, "LAYOUT_FILE", lf)
    layout = {"channels": {"status": "S"}, "dashboard_msg_id": "D1"}
    lf.write_text(json.dumps(layout))
    c = FakeClient()
    LY.update_status_boards(c, layout, "board1", "board2")
    assert c.edits == [("S", "D1", "board1")]
    assert c.sent == [("S", "board2")] and c.pins == ["501"]
    saved = json.loads(lf.read_text())
    assert saved["dashboard_msg_id"] == "D1" and saved["quota_msg_id"] == "501"

    # second run: both edited in place, nothing posted
    c2 = FakeClient()
    LY.update_status_boards(c2, layout, "b1", "b2")
    assert [e[1] for e in c2.edits] == ["D1", "501"] and c2.sent == []

    # deleted Board 1 -> reposted + pinned, id saved
    c3 = FakeClient(fail_edit={"D1"})
    LY.update_status_boards(c3, layout, "b1", "b2")
    assert c3.sent == [("S", "b1")] and json.loads(lf.read_text())["dashboard_msg_id"] == "501"


def test_update_status_boards_without_status_channel():
    c = FakeClient()
    assert LY.update_status_boards(c, {"channels": {}}, "a", "b") == {"channels": {}}
    assert c.sent == [] and c.edits == []
