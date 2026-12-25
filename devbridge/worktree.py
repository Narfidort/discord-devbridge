"""Per-task isolation for parallel work: git worktrees + checkpoints + rollback.

* ``create(repo, task_id)``   -> ``<repo>/.worktrees/<task_id>`` on branch ``wt/<task_id>``
                                 (idempotent; ``.worktrees/`` is added to ``.git/info/exclude``)
* ``diff(info)``               -> changed / untracked files and a diffstat vs the base commit
* ``checkpoint(info, label)``  -> snapshot of the *working tree* (incl. untracked files) stored as a
                                 commit under ``refs/devbridge-cp/<task_id>/<n>`` without touching HEAD,
                                 the index or the branch
* ``rollback(info, cp)``       -> restore the working tree exactly to a checkpoint (files created after
                                 it are removed, modified/deleted ones restored)
* ``cleanup(info)``            -> remove worktree, branch and checkpoint refs (refuses dirty trees
                                 unless ``force=True``)

Non-git directories degrade gracefully: ``create`` returns ``isolated=False`` with the original
path, and every other operation becomes a safe no-op.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

WORKTREES_DIRNAME = ".worktrees"
BRANCH_PREFIX = "wt/"
CP_REF_PREFIX = "refs/devbridge-cp/"
_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_GIT_ID_ENV = {
    "GIT_AUTHOR_NAME": "devbridge",
    "GIT_AUTHOR_EMAIL": "devbridge@localhost",
    "GIT_COMMITTER_NAME": "devbridge",
    "GIT_COMMITTER_EMAIL": "devbridge@localhost",
}


class WorktreeError(RuntimeError):
    pass


@dataclass
class WorktreeInfo:
    task_id: str
    path: str
    repo: str
    isolated: bool
    branch: str | None = None
    base: str | None = None
    reused: bool = False
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Checkpoint:
    sha: str
    label: str
    ref: str
    index: int
    meta: dict[str, Any] = field(default_factory=dict)


def _git(cwd: str | Path, *args: str, check: bool = True, env: dict[str, str] | None = None, input_text: str | None = None) -> subprocess.CompletedProcess:
    full_env = dict(os.environ)
    full_env.update(_GIT_ID_ENV)
    full_env["GIT_TERMINAL_PROMPT"] = "0"
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        full_env.pop(k, None)
    if env:
        full_env.update(env)
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=full_env,
        input=input_text,
        capture_output=True,
        text=True,
    )
    if check and proc.returncode != 0:
        raise WorktreeError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()[:500]}")
    return proc


def safe_task_id(task_id: str) -> str:
    s = _SAFE_RE.sub("-", str(task_id)).strip(".-")
    if not s:
        raise WorktreeError(f"invalid task id: {task_id!r}")
    return s[:80]


def repo_root(path: str | Path) -> Path | None:
    p = Path(path)
    if not p.is_dir() or shutil.which("git") is None:
        return None
    proc = _git(p, "rev-parse", "--show-toplevel", check=False)
    if proc.returncode != 0:
        return None
    return Path(proc.stdout.strip())


def is_git_repo(path: str | Path) -> bool:
    return repo_root(path) is not None


def _has_commit(repo: Path) -> bool:
    return _git(repo, "rev-parse", "--verify", "-q", "HEAD", check=False).returncode == 0


def _ensure_excluded(repo: Path) -> None:
    common = _git(repo, "rev-parse", "--git-common-dir").stdout.strip()
    exclude = (repo / common / "info" / "exclude") if not os.path.isabs(common) else Path(common) / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    line = f"/{WORKTREES_DIRNAME}/"
    if line not in existing.splitlines():
        with open(exclude, "a", encoding="utf-8") as fh:
            if existing and not existing.endswith("\n"):
                fh.write("\n")
            fh.write(line + "\n")


def _registered_worktrees(repo: Path) -> dict[str, str]:
    """path -> branch ref (or '' for detached)."""
    out = _git(repo, "worktree", "list", "--porcelain").stdout
    res: dict[str, str] = {}
    cur = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            cur = str(Path(line[9:]).resolve())
            res[cur] = ""
        elif line.startswith("branch ") and cur:
            res[cur] = line[7:]
    return res


def create(repo: str | Path, task_id: str, *, base: str = "HEAD", root: str | Path | None = None) -> WorktreeInfo:
    """Create (or reuse) an isolated worktree for ``task_id``. Never raises for non-git dirs."""
    tid = safe_task_id(task_id)
    top = repo_root(repo)
    if top is None:
        return WorktreeInfo(tid, str(Path(repo).resolve()), str(Path(repo).resolve()), False, note="not a git repository: shared directory")
    if not _has_commit(top):
        return WorktreeInfo(tid, str(top), str(top), False, note="repository has no commits: shared directory")
    wt_root = Path(root) if root else top / WORKTREES_DIRNAME
    path = (wt_root / tid).resolve()
    branch = BRANCH_PREFIX + tid
    if wt_root.resolve() == (top / WORKTREES_DIRNAME).resolve():
        _ensure_excluded(top)
    registered = _registered_worktrees(top)
    base_sha = _git(top, "rev-parse", base).stdout.strip()
    if str(path) in registered:
        return WorktreeInfo(tid, str(path), str(top), True, branch=branch, base=_read_base(path) or base_sha, reused=True)
    if path.exists() and any(path.iterdir()):
        raise WorktreeError(f"refusing to reuse non-worktree directory: {path}")
    _git(top, "worktree", "prune")
    branch_exists = _git(top, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False).returncode == 0
    if branch_exists:
        _git(top, "worktree", "add", str(path), branch)
    else:
        _git(top, "worktree", "add", "-b", branch, str(path), base_sha)
    _write_base(path, base_sha)
    return WorktreeInfo(tid, str(path), str(top), True, branch=branch, base=base_sha)


def _base_file(path: Path) -> Path | None:
    proc = _git(path, "rev-parse", "--git-dir", check=False)
    if proc.returncode != 0:
        return None
    gd = Path(proc.stdout.strip())
    if not gd.is_absolute():
        gd = path / gd
    return gd / "devbridge-base"


def _write_base(path: Path, sha: str) -> None:
    bf = _base_file(path)
    if bf:
        bf.write_text(sha + "\n", encoding="utf-8")


def _read_base(path: Path) -> str | None:
    bf = _base_file(path)
    try:
        return bf.read_text(encoding="utf-8").strip() if bf else None
    except OSError:
        return None


def status(info: WorktreeInfo) -> list[str]:
    if not info.isolated:
        return []
    out = _git(info.path, "status", "--porcelain", "--untracked-files=all").stdout
    return [ln for ln in out.splitlines() if ln.strip()]


def is_dirty(info: WorktreeInfo) -> bool:
    return bool(status(info))


def _snapshot_tree(path: str) -> str:
    """Tree object of the full working tree (tracked + untracked, respecting ignores), index untouched."""
    with tempfile.TemporaryDirectory(prefix="devbridge-idx-") as td:
        idx = str(Path(td) / "index")
        env = {"GIT_INDEX_FILE": idx}
        _git(path, "read-tree", "HEAD", env=env)
        _git(path, "add", "-A", env=env)
        return _git(path, "write-tree", env=env).stdout.strip()


def diff(info: WorktreeInfo) -> dict[str, Any]:
    """Changes in the worktree relative to its base commit (committed + uncommitted + untracked)."""
    if not info.isolated:
        return {"isolated": False, "files": [], "stat": "", "commits": 0}
    tree = _snapshot_tree(info.path)
    base = info.base or _read_base(Path(info.path)) or "HEAD"
    names = _git(info.path, "diff", "--name-status", base, tree).stdout
    stat = _git(info.path, "diff", "--stat", base, tree).stdout.strip()
    commits = int(_git(info.path, "rev-list", "--count", f"{base}..HEAD").stdout.strip() or 0)
    files = []
    for ln in names.splitlines():
        parts = ln.split("\t")
        if len(parts) >= 2:
            files.append({"status": parts[0], "path": parts[-1]})
    return {"isolated": True, "files": files, "stat": stat, "commits": commits}


def checkpoint(info: WorktreeInfo, label: str = "") -> Checkpoint | None:
    if not info.isolated:
        return None
    tree = _snapshot_tree(info.path)
    head = _git(info.path, "rev-parse", "HEAD").stdout.strip()
    msg = f"devbridge checkpoint: {label or 'unnamed'}\n\nhead: {head}\n"
    sha = _git(info.path, "commit-tree", tree, "-p", head, "-m", msg).stdout.strip()
    existing = list_checkpoints(info)
    idx = (max(c.index for c in existing) + 1) if existing else 1
    ref = f"{CP_REF_PREFIX}{info.task_id}/{idx:04d}"
    _git(info.path, "update-ref", ref, sha)
    return Checkpoint(sha=sha, label=label, ref=ref, index=idx, meta={"head": head})


def list_checkpoints(info: WorktreeInfo) -> list[Checkpoint]:
    if not info.isolated:
        return []
    out = _git(info.path, "for-each-ref", "--format=%(refname) %(objectname) %(contents:subject)", f"{CP_REF_PREFIX}{info.task_id}/").stdout
    cps = []
    for ln in out.splitlines():
        ref, sha, *subj = ln.split(" ", 2)
        label = (subj[0] if subj else "").replace("devbridge checkpoint: ", "", 1)
        try:
            idx = int(ref.rsplit("/", 1)[-1])
        except ValueError:
            continue
        cps.append(Checkpoint(sha=sha, label=label, ref=ref, index=idx))
    return sorted(cps, key=lambda c: c.index)


def rollback(info: WorktreeInfo, cp: Checkpoint | str) -> bool:
    """Restore the working tree to the checkpoint snapshot. HEAD/branch are left untouched."""
    if not info.isolated:
        return False
    sha = cp.sha if isinstance(cp, Checkpoint) else str(cp)
    tree = _git(info.path, "rev-parse", f"{sha}^{{tree}}").stdout.strip()
    # Stage everything so files created after the checkpoint are known to the index and get removed.
    _git(info.path, "add", "-A")
    _git(info.path, "read-tree", "-u", "--reset", tree)
    _git(info.path, "reset", "-q")  # index back to HEAD; working tree keeps checkpoint content
    return True


def cleanup(info: WorktreeInfo, *, force: bool = False, delete_branch: bool = True) -> bool:
    if not info.isolated:
        return False
    path = Path(info.path)
    top = Path(info.repo)
    if path.exists():
        if not force and is_dirty(info):
            raise WorktreeError(f"worktree {path} has uncommitted changes (use force=True)")
        _git(top, "worktree", "remove", *(["--force"] if force else []), str(path))
    _git(top, "worktree", "prune")
    if delete_branch and info.branch:
        _git(top, "branch", "-D", info.branch, check=False)
    for c in _git(top, "for-each-ref", "--format=%(refname)", f"{CP_REF_PREFIX}{info.task_id}/").stdout.split():
        _git(top, "update-ref", "-d", c, check=False)
    return True
