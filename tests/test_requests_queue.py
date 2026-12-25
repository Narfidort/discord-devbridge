"""ops-req: submit / list / resolve / reject, notifications, prompt injection, CLI."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import GLOBAL_CH, PROJ_A_CH, PROJ_B_CH

from devbridge import audit as AU
from devbridge import requests_queue as RQ

ORIGIN = {"channel_id": PROJ_A_CH, "channel_name": "#proj-a-main", "domain": "proj-a"}


class Recorder:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def __call__(self, cid: str, text: str) -> None:
        self.sent.append((cid, text))


def _layout(state_files, deploy="logs-ch", glob=None):
    chans = {"deploy": deploy}
    if glob:
        chans["global"] = glob
    state_files["layout"].write_text(json.dumps({"channels": chans}))


def test_submit_notifies_target_and_logs(state_files):
    _layout(state_files, glob=GLOBAL_CH)
    rec = Recorder()
    req = RQ.submit_request("global", "bg-task に --tag を追加", "proj-a の集計で使いたい", domain_tag="bg-task",
                            origin=ORIGIN, notifier=rec, now=1000.0)
    assert req["id"] == "REQ-001" and req["status"] == "pending" and req["from_domain"] == "proj-a"
    assert [c for c, _ in rec.sent] == [GLOBAL_CH, "logs-ch"]
    card = rec.sent[0][1]
    assert "通達 REQ-001" in card and "`bg-task`" in card and f"<#{PROJ_A_CH}>" in card
    assert len(card) < 600
    req2 = RQ.submit_request("proj-b", "t", "b", origin=ORIGIN, notifier=rec)
    assert req2["id"] == "REQ-002"
    assert rec.sent[2][0] == PROJ_B_CH  # representative channel = first channel of the domain


def test_submit_unknown_domain_and_no_notify(state_files):
    with pytest.raises(ValueError):
        RQ.submit_request("nope", "t", "b", origin=ORIGIN)
    req = RQ.submit_request("global", "t", "b", origin=ORIGIN, notifier=None)
    assert req["id"] == "REQ-001"


def test_notifier_failure_is_swallowed(state_files):
    _layout(state_files)

    def boom(cid, text):
        raise RuntimeError("discord down")

    req = RQ.submit_request("proj-a", "t", "b", origin=ORIGIN, notifier=boom)
    assert RQ.get_request(req["id"])["status"] == "pending"


def test_resolve_and_reject_flow(state_files):
    _layout(state_files)
    rec = Recorder()
    r1 = RQ.submit_request("global", "A", "a", origin=ORIGIN, notifier=None)
    r2 = RQ.submit_request("global", "B", "b", origin=ORIGIN, notifier=None)
    closer = {"channel_id": GLOBAL_CH, "channel_name": "#global", "domain": "global"}
    done = RQ.close_request(r1["id"], "resolved", "対応しました", closer=closer, notifier=rec)
    assert done["status"] == "resolved" and done["closed_by_domain"] == "global"
    assert [c for c, _ in rec.sent] == [PROJ_A_CH, "logs-ch"]
    assert "REQ-001 対応完了" in rec.sent[0][1]
    RQ.close_request("req-002", "rejected", "スコープ外", closer=closer, notifier=rec)
    assert "REQ-002 却下" in rec.sent[2][1]
    with pytest.raises(RuntimeError):
        RQ.close_request(r1["id"], "rejected", "again", closer=closer)
    with pytest.raises(KeyError):
        RQ.close_request("REQ-404", "resolved", "x", closer=closer)
    assert RQ.list_requests() == []
    assert len(RQ.list_requests(include_closed=True)) == 2


def test_list_filters_and_summaries(state_files):
    RQ.submit_request("global", "G1", "g", origin=ORIGIN)
    RQ.submit_request("proj-a", "A1", "a", origin={"channel_id": PROJ_B_CH, "channel_name": "#main", "domain": "proj-b"})
    assert [r["title"] for r in RQ.list_requests(to="proj-a")] == ["A1"]
    summary = RQ.format_requests_summary()
    assert "(2 件未処理)" in summary and "proj-a→**global**" in summary and "proj-b→**proj-a**" in summary
    detail = RQ.format_request_detail(RQ.get_request("REQ-001"))
    assert "**REQ-001** [未処理] → `global`" in detail


def test_format_pending_for_prompt(state_files):
    assert RQ.format_pending_for_prompt("global") == ""
    assert RQ.format_pending_for_prompt(None) == ""
    for i in range(7):
        RQ.submit_request("global", f"件名{i}", "詳細" * 200, origin=ORIGIN)
    out = RQ.format_pending_for_prompt("global")
    assert out.startswith("[ops-req: ドメイン `global` 宛の未処理通達 7 件]")
    assert "REQ-001" in out and "REQ-006" not in out and "ほか 2 件" in out
    assert "ops-req resolve" in out
    assert len(out) < 1600  # lightweight
    assert RQ.format_pending_for_prompt("proj-a") == ""


def test_empty_summary(state_files):
    assert "未処理の通達はありません" in RQ.format_requests_summary()


def test_cli_submit_list_resolve(tmp_path):
    root = Path(__file__).resolve().parent.parent
    env = dict(os.environ)
    env.update({
        "DEVBRIDGE_REQUESTS_FILE": str(tmp_path / "requests.json"),
        "DEVBRIDGE_STATE_DIR": str(tmp_path / "state"),
        "DEVBRIDGE_CHANNEL_ID": PROJ_A_CH, "DEVBRIDGE_CHANNEL_NAME": "#proj-a-main",
        "PYTHONPATH": str(root),
    })

    def run(*a):
        return subprocess.run([sys.executable, "-m", "devbridge.requests_queue", *a],
                              capture_output=True, text=True, env=env, cwd=root)

    r = run("submit", "--to", "global", "--title", "quota パス更新", "--body", "詳細", "--no-notify")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["id"] == "REQ-001" and out["notified"] is False
    r = run("list", "--to", "global")
    assert "REQ-001\tpending\tproj-a->global" in r.stdout  # domain resolved from channel id
    r = run("show", "REQ-001")
    assert "quota パス更新" in r.stdout
    r = run("resolve", "REQ-001", "--note", "done", "--no-notify")
    assert r.returncode == 0 and json.loads(r.stdout)["status"] == "resolved"
    r = run("reject", "REQ-001", "--note", "x", "--no-notify")
    assert r.returncode == 1
    r = run("submit", "--to", "bogus", "--title", "t", "--body", "b", "--no-notify")
    assert r.returncode == 2
    r = run("submit", "--to", "global", "--title", "承認依頼", "--body", "b", "--no-notify",
            "--path", "/srv/prod-app/cfg", "--action", "protected_write")
    assert r.returncode == 0, r.stderr
    r = run("show", "REQ-002")
    assert "承認スコープ: protected_write" in r.stdout
    r = run("submit", "--to", "global", "--title", "t", "--body", "b", "--no-notify", "--action", "nuke", "--path", "/x")
    assert r.returncode == 2


def test_submit_with_approval_scope(state_files):
    _layout(state_files, glob=GLOBAL_CH)
    rec = Recorder()
    req = RQ.submit_request("global", "承認依頼: 設定変更", "理由", origin=ORIGIN, notifier=rec,
                            scope_paths=["/srv/prod-app/x/../config", "/srv/prod-app/config"],
                            scope_actions=["Protected_Write"])
    assert req["scope_paths"] == ["/srv/prod-app/config"]  # normalized + deduped
    assert req["scope_actions"] == ["protected_write"]
    card = rec.sent[0][1]
    assert "承認依頼: protected_write" in card and f"!approve {req['id']}" in card and "!deny" in card
    detail = RQ.format_request_detail(RQ.get_request(req["id"]))
    assert "承認スコープ: protected_write" in detail and "`/srv/prod-app/config`" in detail
    # default action is write
    assert RQ.submit_request("global", "t", "b", origin=ORIGIN, scope_paths=["/srv/x"])["scope_actions"] == ["write"]
    # plain requests carry no scope keys
    assert "scope_paths" not in RQ.submit_request("global", "t", "b", origin=ORIGIN)


def test_submit_scope_validation(state_files):
    with pytest.raises(ValueError, match="unknown action"):
        RQ.submit_request("global", "t", "b", origin=ORIGIN, scope_paths=["/srv/x"], scope_actions=["nuke"])
    with pytest.raises(ValueError, match="--path"):
        RQ.submit_request("global", "t", "b", origin=ORIGIN, scope_actions=["write"])
    with pytest.raises(ValueError, match="title"):
        RQ.submit_request("global", "  ", "b", origin=ORIGIN)


def test_close_request_extra_fields_cannot_override_identity(state_files):
    r = RQ.submit_request("global", "t", "b", origin=ORIGIN)
    closed = RQ.close_request(r["id"], "resolved", "ok", closer={"channel_id": "", "channel_name": "x", "domain": ""},
                              extra={"grant_id": "AP-001", "status": "pending", "id": "REQ-999", "from_domain": "evil"})
    assert closed["grant_id"] == "AP-001" and closed["status"] == "resolved"
    assert closed["id"] == r["id"] and closed["from_domain"] == "proj-a"
    assert "`AP-001`" in RQ.format_request_detail(closed)


def test_requests_are_audited(state_files):
    r = RQ.submit_request("global", "t", "b", origin=ORIGIN)
    RQ.close_request(r["id"], "rejected", "no", closer={"channel_id": GLOBAL_CH, "channel_name": "#global", "domain": "global"})
    evs = AU.query_audit(event_type="request", since_ts=0)
    assert [(e["action"], e["decision"]) for e in evs] == [("submit", "pending"), ("rejected", "rejected")]
    assert evs[0]["domain"] == "proj-a" and evs[0]["target"] == r["id"]


def test_custom_control_domain_routes_to_layout_global(state_files, own_file):
    import json as _json

    data = _json.loads(own_file.read_text())
    data["control_domain"] = "proj-c"
    own_file.write_text(_json.dumps(data))
    _layout(state_files, glob="layout-global-ch")
    assert RQ.domain_channel("proj-c") == "layout-global-ch"
    assert RQ.domain_channel("global") == GLOBAL_CH
