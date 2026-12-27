"""Build mode (docs/build-mode-design.md, B1): a task's code workspace and its preflight.

A workspace is a local git repository the Build team may change on a throwaway branch. The
orchestrator runs on the developer's machine, so the path is a host path and the checks are plain
`git` calls. Nothing here writes to the repository.
"""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .child_env import child_env

# A branch name is passed to git as an argument, so keep it to a conservative character set and
# never let it start with "-" (option injection) or contain ".." / "@{" (revision syntax).
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
GIT_TIMEOUT = 15.0


def valid_branch_name(name: str) -> bool:
    return bool(_BRANCH_RE.match(name)) and ".." not in name and not name.endswith((".lock", "/", "."))


@dataclass
class WorkspaceReport:
    ok: bool = False                       # no blocking problems
    problems: list[dict] = field(default_factory=list)   # [{code, detail}], each one blocks a task from using the repo
    repo_root: str | None = None
    current_branch: str | None = None
    dirty: bool = False                    # uncommitted changes; blocks a Build session from starting, not task creation
    dirty_files: list[str] = field(default_factory=list)


# What running tests leaves behind in a repository that does not ignore it. Never part of a change.
_LEFTOVERS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules", ".coverage", ".DS_Store"})


def _leftover(path: str) -> bool:
    return not _LEFTOVERS.isdisjoint(path.strip('"').split("/"))


def _git(repo: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, encoding="utf-8", errors="replace", timeout=GIT_TIMEOUT, env=child_env())


def preflight_workspace(repo_path: str, base_branch: str) -> WorkspaceReport:
    rep = WorkspaceReport()

    def problem(code: str, detail: str) -> WorkspaceReport:
        rep.problems.append({"code": code, "detail": detail})
        return rep

    if not valid_branch_name(base_branch):
        return problem("bad_branch_name", f"'{base_branch}' is not a usable branch name.")
    p = Path(repo_path)
    if not p.is_absolute():
        return problem("path_not_absolute", "Use the full path to the repository, starting with /.")
    if not p.is_dir():
        return problem("path_not_found", f"{repo_path} does not exist or is not a folder.")
    try:
        top = _git(repo_path, "rev-parse", "--show-toplevel")
        if top.returncode != 0:
            return problem("not_a_git_repo", f"{repo_path} is not inside a git repository.")
        rep.repo_root = top.stdout.strip()
        if Path(rep.repo_root).resolve() != p.resolve():
            return problem("not_repo_root", f"Point at the repository root ({rep.repo_root}), not a sub-folder.")
        if _git(repo_path, "rev-parse", "--verify", "--quiet", f"refs/heads/{base_branch}").returncode != 0:
            return problem("base_branch_missing", f"The repository has no local branch '{base_branch}'.")
        head = _git(repo_path, "rev-parse", "--abbrev-ref", "HEAD")
        rep.current_branch = head.stdout.strip() or None
        status = _git(repo_path, "status", "--porcelain")
        if status.returncode == 0:
            # A cache left by the last test run is not work that a branch switch could lose.
            rep.dirty_files = [ln[3:] for ln in status.stdout.splitlines() if ln[:2] != "??" or not _leftover(ln[3:])][:50]
            rep.dirty = bool(rep.dirty_files)
    except FileNotFoundError:
        return problem("git_missing", "git is not installed on this machine.")
    except subprocess.TimeoutExpired:
        return problem("git_timeout", "git took too long to answer; is the repository on a slow or offline drive?")
    rep.ok = not rep.problems
    return rep


# ---------------------------------------------------------------- Build mode: what the team left on its branch

def build_branch_name(session_id) -> str:
    """The branch a Build session works on. Derived from the session id so every part of the system (the
    sandbox that creates it, the change set that reads it) agrees without storing it."""
    return f"bayto/build-{str(session_id)[:8]}"


def collect_branch_changes(repo_path: str, base_branch: str, branch: str, *, max_commits: int = 50) -> dict | None:
    """Facts about `branch` relative to `base_branch`, read from git only (never from agent prose).
    None when the branch does not exist or git cannot answer; an empty commit list means "no work landed"."""
    try:
        if _git(repo_path, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
            return None
        log = _git(repo_path, "log", f"{base_branch}..{branch}", f"--max-count={max_commits}", "--format=%H%x1f%s")
        stat = _git(repo_path, "diff", "--shortstat", f"{base_branch}...{branch}")
        names = _git(repo_path, "diff", "--name-status", "-z", f"{base_branch}...{branch}")
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if log.returncode != 0:
        return None
    commits = [{"sha": sha[:12], "subject": subject}
               for sha, _, subject in (ln.partition("\x1f") for ln in log.stdout.splitlines())]
    nums = {k: int(m.group(1)) if (m := re.search(rf"(\d+) {k}", stat.stdout)) else 0
            for k in ("file", "insertion", "deletion")}
    files, fields = [], iter(names.stdout.split("\0"))
    for status in fields:  # -z: "M", path; a rename or copy is "R100", old path, new path
        if not status:
            break
        path = next(fields, "")
        files.append({"status": status[0], "path": next(fields, path) if status[0] in "RC" else path})
    files = files[:200]
    return {"commits": commits, "files": files, "files_changed": nums["file"],
            "insertions": nums["insertion"], "deletions": nums["deletion"],
            "diff_stat": stat.stdout.strip()}


def uncommitted_on(repo_path: str, branch: str) -> tuple[list[str], list[str]]:
    """(changed tracked files, new files) not committed in the working tree, while `branch` is the one checked out.
    On any other branch the edits are not the team's, so nothing is reported."""
    try:
        if _git(repo_path, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip() != branch:
            return [], []
        out = _git(repo_path, "status", "--porcelain", "-z", "--no-renames", "--ignore-submodules=all")
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return [], []
    items = [i for i in out.stdout.split("\0") if i] if out.returncode == 0 else []
    new = [i[3:] for i in items if i[:2] == "??"]
    return [i[3:] for i in items if i[:2] != "??"], [p for p in new if not _leftover(p)]


class WorkspaceError(RuntimeError):
    """The repository cannot host a Build session right now. The message is shown to the person."""


def discussion_repo(workspace: dict | None) -> str | None:
    """The task's repository for a discussion to read, as it is now: no branch is made and uncommitted changes are fine,
    since nothing is written. None when the task has none. A folder that is gone is an error, not a reason to show the
    seats some other repository."""
    path = (workspace or {}).get("repo_path")
    if path and not (Path(path) / ".git").exists():
        raise WorkspaceError(f"The task's repository {path} is not there any more. Put it back, or change the "
                             "repository in the task's workspace settings.")
    return path or None


def _start_point(repo_path: str, base_branch: str, earlier: str | None) -> str:
    """Where a new Build branch starts: the earlier Build's branch when this one asks for a change to it, unless that
    branch is gone or already merged. Then the base branch has its work, and newer work besides."""
    ref = f"refs/heads/{earlier}"
    if not earlier or _git(repo_path, "rev-parse", "--verify", "--quiet", ref).returncode != 0:
        return base_branch
    merged = _git(repo_path, "merge-base", "--is-ancestor", ref, f"refs/heads/{base_branch}").returncode == 0
    return base_branch if merged else earlier


def prepare_branch(repo_path: str, base_branch: str, branch: str, *, earlier: str | None = None,
                   interrupted: str | None = None) -> bool:
    """Put the repository on `branch`, ready for the sandbox to mount (B2). Returns True when the branch
    was created from `base_branch` (or from the `earlier` Build it changes), False when it already existed (a resumed
    session). `interrupted` is the branch of a Build that stopped half-way and that this one goes on with: it comes
    before `earlier`, and edits its team had not committed come along.

    The sandbox mounts the real repository folder, so the branch has to be checked out there; a
    separate git worktree would not work, because its .git file points outside the mount. That is
    why a dirty tree is refused: switching branches over uncommitted work could lose or mix it."""
    if not valid_branch_name(branch):
        raise WorkspaceError(f"'{branch}' is not a usable branch name.")
    rep = preflight_workspace(repo_path, base_branch)
    if not rep.ok:
        raise WorkspaceError(rep.problems[0]["detail"])
    if rep.current_branch == branch:
        return False  # already there: a resumed session, and any unfinished edits are the team's own
    start = _start_point(repo_path, base_branch, earlier)
    # A new branch at the commit that is checked out leaves every file as it is, so nothing can be lost or mixed.
    in_place = rep.dirty and interrupted is not None and rep.current_branch == interrupted
    if in_place or (interrupted and _start_point(repo_path, base_branch, interrupted) == interrupted):
        start = interrupted
    if rep.dirty and not in_place:
        shown = ", ".join(rep.dirty_files[:5])
        raise WorkspaceError(
            f"The repository has uncommitted changes ({shown}). Commit or stash them, then start the session again.")
    exists = _git(repo_path, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0
    cmd = ("switch", branch) if exists else ("switch", "-c", branch, start)
    out = _git(repo_path, *cmd)
    if out.returncode != 0:
        raise WorkspaceError(f"git could not switch to {branch}: {out.stderr.strip()[:300]}")
    return not exists
