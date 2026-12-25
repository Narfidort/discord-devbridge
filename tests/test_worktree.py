"""Real-git QA for devbridge.worktree: create / isolate / diff / checkpoint / rollback / cleanup."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from devbridge import worktree as wt


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True,
                          env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                               "GIT_COMMITTER_EMAIL": "t@x", "PATH": "/usr/bin:/bin", "HOME": str(cwd)}).stdout


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / "a.txt").write_text("A1\n")
    (r / "keep.txt").write_text("keep\n")
    (r / ".gitignore").write_text("*.log\n")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "init")
    return r


def test_non_git_directory_falls_back_gracefully(tmp_path):
    info = wt.create(tmp_path, "task-1")
    assert not info.isolated and info.path == str(tmp_path.resolve()) and "not a git" in info.note
    assert wt.diff(info)["isolated"] is False
    assert wt.checkpoint(info) is None and wt.list_checkpoints(info) == []
    assert wt.rollback(info, "deadbeef") is False and wt.cleanup(info) is False
    assert not wt.is_git_repo(tmp_path)


def test_repo_without_commits_falls_back(tmp_path):
    git(tmp_path, "init", "-q")
    info = wt.create(tmp_path, "t")
    assert not info.isolated and "no commits" in info.note


def test_create_is_isolated_idempotent_and_excluded(repo):
    info = wt.create(repo, "loop1/t 1")  # unsafe chars sanitized
    assert info.isolated and info.task_id == "loop1-t-1"
    p = Path(info.path)
    assert p == (repo / ".worktrees" / "loop1-t-1").resolve() and (p / "a.txt").read_text() == "A1\n"
    assert info.branch == "wt/loop1-t-1"
    (p / "a.txt").write_text("changed in worktree\n")
    assert (repo / "a.txt").read_text() == "A1\n"  # main checkout untouched
    assert git(repo, "status", "--porcelain") == ""  # .worktrees/ excluded, main stays clean
    again = wt.create(repo, "loop1/t 1")
    assert again.reused and again.path == info.path and again.base == info.base
    assert (p / "a.txt").read_text() == "changed in worktree\n"  # reuse keeps work in progress


def test_parallel_worktrees_do_not_interfere(repo):
    infos = [wt.create(repo, f"t{i}") for i in range(4)]
    for i, info in enumerate(infos):
        (Path(info.path) / "a.txt").write_text(f"worker {i}\n")
    for i, info in enumerate(infos):
        assert (Path(info.path) / "a.txt").read_text() == f"worker {i}\n"
        assert [f["path"] for f in wt.diff(info)["files"]] == ["a.txt"]


def test_diff_includes_committed_uncommitted_and_untracked(repo):
    info = wt.create(repo, "d")
    p = Path(info.path)
    (p / "new.py").write_text("print(1)\n")
    git(p, "add", "new.py")
    git(p, "commit", "-qm", "add new")
    (p / "a.txt").write_text("A2\n")
    (p / "untracked.md").write_text("u\n")
    (p / "noise.log").write_text("ignored\n")
    (p / "keep.txt").unlink()
    d = wt.diff(info)
    got = {f["path"]: f["status"] for f in d["files"]}
    assert got == {"new.py": "A", "a.txt": "M", "untracked.md": "A", "keep.txt": "D"}
    assert d["commits"] == 1 and "a.txt" in d["stat"]
    assert git(p, "diff", "--cached", "--name-only") == ""  # diff did not touch the real index


def test_checkpoint_and_rollback_restore_exact_tree(repo):
    info = wt.create(repo, "cp")
    p = Path(info.path)
    (p / "a.txt").write_text("step1\n")
    (p / "s1.txt").write_text("s1\n")
    cp1 = wt.checkpoint(info, "after step1")
    head_before = git(p, "rev-parse", "HEAD")
    # break things: modify, delete, add new files incl. nested dir, stage some
    (p / "a.txt").write_text("broken\n")
    (p / "s1.txt").unlink()
    (p / "keep.txt").unlink()
    (p / "junk").mkdir()
    (p / "junk" / "x.txt").write_text("x\n")
    git(p, "add", "junk/x.txt")
    (p / "debug.log").write_text("ignored stays\n")
    cp2 = wt.checkpoint(info, "broken state")
    assert [c.label for c in wt.list_checkpoints(info)] == ["after step1", "broken state"]
    assert (cp1.index, cp2.index) == (1, 2)

    assert wt.rollback(info, cp1)
    assert (p / "a.txt").read_text() == "step1\n"
    assert (p / "s1.txt").read_text() == "s1\n"
    assert (p / "keep.txt").read_text() == "keep\n"
    assert not (p / "junk" / "x.txt").exists()
    assert (p / "debug.log").exists()  # ignored files are never destroyed
    assert git(p, "rev-parse", "HEAD") == head_before  # HEAD / branch untouched
    assert git(p, "diff", "--cached", "--name-only") == ""  # index back at HEAD
    # roll forward to the later checkpoint as well
    wt.rollback(info, cp2.sha)
    assert (p / "a.txt").read_text() == "broken\n" and (p / "junk" / "x.txt").exists()


def test_cleanup_refuses_dirty_then_force_removes_everything(repo):
    info = wt.create(repo, "cl")
    p = Path(info.path)
    (p / "a.txt").write_text("dirty\n")
    wt.checkpoint(info, "x")
    with pytest.raises(wt.WorktreeError):
        wt.cleanup(info)
    assert p.exists()
    assert wt.cleanup(info, force=True)
    assert not p.exists()
    assert "wt/cl" not in git(repo, "branch", "--list")
    assert git(repo, "for-each-ref", "refs/devbridge-cp/") == ""
    assert str(p) not in git(repo, "worktree", "list")
    # can be recreated from scratch afterwards
    again = wt.create(repo, "cl")
    assert again.isolated and not again.reused and (Path(again.path) / "a.txt").read_text() == "A1\n"


def test_clean_worktree_cleanup_without_force(repo):
    info = wt.create(repo, "c2")
    assert wt.cleanup(info) and not Path(info.path).exists()


def test_refuses_to_clobber_foreign_directory(repo):
    foreign = repo / ".worktrees" / "foreign"
    foreign.mkdir(parents=True)
    (foreign / "precious.txt").write_text("do not touch")
    with pytest.raises(wt.WorktreeError):
        wt.create(repo, "foreign")
    assert (foreign / "precious.txt").read_text() == "do not touch"


def test_create_from_subdirectory_uses_repo_root(repo):
    sub = repo / "pkg"
    sub.mkdir()
    info = wt.create(sub, "s")
    assert info.repo == str(repo.resolve()) and Path(info.path).parent == (repo / ".worktrees").resolve()


def test_loop_engine_uses_worktree_isolation(repo, state_files):
    import sys
    import time

    from devbridge import bg_jobs, loop_engine as le

    eng = le.LoopEngine(state_file=state_files["dir"] / "loops.json", quota=lambda: "normal")
    code = "import pathlib; pathlib.Path('a.txt').write_text('edited by task\\n')"
    lp = eng.create_loop(channel_id="chW", goal="g", target_concurrency=2, cwd=str(repo), isolate_worktree=True,
                         tasks=[{"task_id": f"t{i}", "command": [sys.executable, "-c", code]} for i in range(2)])
    deadline = time.time() + 20
    while time.time() < deadline and eng.get(lp.loop_id).status != "completed":
        eng.tick("chW")
        time.sleep(0.1)
    assert eng.get(lp.loop_id).status == "completed"
    assert (repo / "a.txt").read_text() == "A1\n"  # main checkout untouched by parallel tasks
    jobs = bg_jobs.get_jobs().values()
    paths = {j["worktree_path"] for j in jobs}
    assert len(paths) == 2
    for pth in paths:
        assert (Path(pth) / "a.txt").read_text() == "edited by task\n"
