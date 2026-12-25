"""Test isolation: every devbridge state file lives in a throwaway directory.

Set before any `devbridge` import so module-level paths (STATE_DIR, OWNERSHIP_FILE,
LOCKS_FILE, REQUESTS_FILE, APPROVALS_FILE, AUDIT_FILE, bg_jobs files) never point
at a real deployment's state.

The ownership map used by the tests is a *generic sample* (`SAMPLE_OWNERSHIP`),
not any real deployment's ownership.json:

    global  (control domain, &mut)  /srv/ctl-bridge
    proj-a  (2 channels)            /srv/proj-a
    proj-b                          /srv/proj-b
    proj-c                          /opt/proj-c
    owner_only                      /srv/prod-app, /srv/prod-db,
                                    /etc/systemd/system/prod-app.service
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
_SESSION_DIR = Path(tempfile.mkdtemp(prefix="devbridge-test-"))

GLOBAL_CH = "100000000000000001"
PROJ_A_CH = "200000000000000001"
PROJ_A_CH2 = "200000000000000002"
PROJ_B_CH = "300000000000000001"
PROJ_C_CH = "400000000000000001"

SAMPLE_OWNERSHIP: dict = {
    "version": 1,
    "control_domain": "global",
    "domains": {
        "global": {
            "label": "global",
            "channels": [GLOBAL_CH],
            "owned_paths": ["/srv/ctl-bridge"],
            "can_borrow_mut": True,
            "owned_domains": ["system-status", "bg-task", "ownership"],
        },
        "proj-a": {
            "label": "Project A",
            "channels": [PROJ_A_CH, PROJ_A_CH2],
            "owned_paths": ["/srv/proj-a"],
            "can_borrow_mut": False,
            "owned_domains": ["proj-a"],
        },
        "proj-b": {
            "label": "Project B",
            "channels": [PROJ_B_CH],
            "owned_paths": ["/srv/proj-b"],
            "can_borrow_mut": False,
            "owned_domains": ["proj-b"],
        },
        "proj-c": {
            "label": "Project C",
            "channels": [PROJ_C_CH],
            "owned_paths": ["/opt/proj-c"],
            "can_borrow_mut": False,
            "owned_domains": ["proj-c"],
        },
    },
    "owner_only": {
        "protected_paths": [
            "/srv/prod-app",
            "/srv/prod-db",
            "/etc/systemd/system/prod-app.service",
        ]
    },
}


def write_sample_ownership(path: Path, data: dict | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data if data is not None else SAMPLE_OWNERSHIP, ensure_ascii=False, indent=2))
    return path


os.environ["DEVBRIDGE_STATE_DIR"] = str(_SESSION_DIR / "state")
os.environ["DEVBRIDGE_OWNERSHIP_FILE"] = str(_SESSION_DIR / "ownership.json")
os.environ["DEVBRIDGE_AUDIT_FILE"] = str(_SESSION_DIR / "state" / "audit.jsonl")
os.environ["DEVBRIDGE_APPROVALS_FILE"] = str(_SESSION_DIR / "state" / "approvals.json")
write_sample_ownership(_SESSION_DIR / "ownership.json")
for k in ("DEVBRIDGE_CHANNEL_ID", "DEVBRIDGE_CHANNEL_NAME", "DEVBRIDGE_DOMAIN", "DEVBRIDGE_PARENT_CHANNEL_ID",
          "DEVBRIDGE_GLOBAL_CHANNEL_ID"):
    os.environ.pop(k, None)


@pytest.fixture
def own_file(tmp_path, monkeypatch):
    """Fresh copy of the sample ownership.json, wired into every module that reads it."""
    from devbridge import ownership

    dst = write_sample_ownership(tmp_path / "ownership.json")
    monkeypatch.setattr(ownership, "OWNERSHIP_FILE", dst)
    return dst


@pytest.fixture
def own_data():
    return copy.deepcopy(SAMPLE_OWNERSHIP)


@pytest.fixture
def audit_file(tmp_path, monkeypatch):
    from devbridge import audit

    p = tmp_path / "audit.jsonl"
    monkeypatch.setattr(audit, "AUDIT_FILE", p)
    return p


@pytest.fixture
def approvals_file(tmp_path, monkeypatch):
    from devbridge import approval

    p = tmp_path / "approvals.json"
    monkeypatch.setattr(approval, "APPROVALS_FILE", p)
    return p


@pytest.fixture
def state_files(tmp_path, monkeypatch, audit_file, approvals_file):
    """Redirect locks / requests / layout / approvals / audit / bg_jobs files to tmp_path."""
    from devbridge import locks, ownership, requests_queue

    lk = tmp_path / "locks.json"
    rq = tmp_path / "requests.json"
    lay = tmp_path / "layout.json"
    monkeypatch.setattr(ownership, "LOCKS_FILE", lk)
    monkeypatch.setattr(locks, "LOCKS_FILE", lk)
    monkeypatch.setattr(requests_queue, "REQUESTS_FILE", rq)
    monkeypatch.setattr(requests_queue, "LAYOUT_FILE", lay)
    try:
        from devbridge import bg_jobs

        monkeypatch.setattr(bg_jobs, "BG_JOBS_FILE", tmp_path / "bg_jobs.json")
        monkeypatch.setattr(bg_jobs, "BG_LOCK_FILE", tmp_path / "bg_jobs.lock")
        monkeypatch.setattr(bg_jobs, "BG_LOGS_DIR", tmp_path / "bg_logs")
    except (ImportError, AttributeError):  # bg_jobs is owned by another branch; optional here
        pass
    return {"locks": lk, "requests": rq, "layout": lay, "approvals": approvals_file,
            "audit": audit_file, "dir": tmp_path}
