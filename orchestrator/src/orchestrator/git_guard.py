"""Build mode: stop a session's agents from planting code in the repository's own `.git`.

The sandbox mounts the user's repository read-write, `.git` included. Git runs hooks, the
`core.fsmonitor` / `core.sshCommand` / `diff.external` settings and similar from `.git/config` and
`.git/hooks` on the HOST, the next time anyone runs a git command there. A seat that can write files can
therefore make its output run on the developer's machine. Path denies on the file tools are not enough
(a shell redirect writes the same file; a `Write(.git/**)` deny was refused in live runs on 2026-10-18, but a shell
redirect has not been tried live), so this
module works from the other end:

1. before the sandbox starts, `save_baseline` records the guarded files (once per session; a resume keeps
   the first baseline, so tampering cannot be "blessed" by a restart);
2. before the orchestrator runs any git command on the host to describe the result, `check_and_restore`
   compares them with the baseline, puts the baseline back and returns what it had to undo.

A resume runs host git commands too (it puts the repository back on the branch), so `restore_before_resume` does the
same first and keeps a note of what it undid for the change set.

Outside a run (`allow_own=True`: before a resume, before a pull request) the person may have changed the repository
themselves, for example added the missing `origin` they were told about. Additions that cannot run anything or redirect
an existing remote are left alone then; everything else is still undone and reported.

Guarded: `.git/config`, `.git/config.worktree`, `.git/info/attributes` and every non-`.sample` file in
`.git/hooks`. Anything else under `.git` is left alone.
"""
from __future__ import annotations

import base64
import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

from .child_env import child_env

GUARDED_FILES = ("config", "config.worktree", "info/attributes")
HOOKS_DIR = "hooks"
_MAX_BYTES = 1_000_000  # a hook or config bigger than this is not read; it is treated as changed


def _git_dir(repo_path: str) -> Path | None:
    d = Path(repo_path) / ".git"
    return d if d.is_dir() and not d.is_symlink() else None  # a `.git` file (worktree, submodule) is not guarded


def _read(path: Path) -> dict | None:
    """{kind, data, mode} for a regular file; {kind: other} for a symlink or directory; None if absent."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return {"kind": "other"}
    if st.st_size > _MAX_BYTES:
        return {"kind": "big", "size": st.st_size}
    return {"kind": "file", "data": base64.b64encode(path.read_bytes()).decode(), "mode": stat.S_IMODE(st.st_mode)}


def snapshot(repo_path: str) -> dict | None:
    gd = _git_dir(repo_path)
    if gd is None:
        return None
    files = {rel: _read(gd / rel) for rel in GUARDED_FILES}
    hooks = {}
    hdir = gd / HOOKS_DIR
    if hdir.is_dir() and not hdir.is_symlink():
        for entry in sorted(os.listdir(hdir)):
            if not entry.endswith(".sample"):
                hooks[entry] = _read(hdir / entry)
    return {"files": files, "hooks": hooks}


def save_baseline(repo_path: str, baseline_file: Path) -> bool:
    """Write the baseline unless one already exists. True when a new baseline was written."""
    if baseline_file.exists():
        return False
    snap = snapshot(repo_path)
    if snap is None:
        return False
    baseline_file.parent.mkdir(parents=True, exist_ok=True)
    baseline_file.write_text(json.dumps(snap))
    return True


def _restore(path: Path, entry: dict | None) -> None:
    """Put `path` back to `entry` (None = it did not exist)."""
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            return  # never recurse into something we did not write
    except FileNotFoundError:
        pass
    if entry and entry.get("kind") == "file":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(entry["data"]))
        os.chmod(path, entry["mode"])


_OWN_KEYS = re.compile(r"(user\.(name|email)|branch\..+\.(remote|merge))$")
_NEW_REMOTE_KEY = re.compile(r"(remote\..+)\.(url|fetch)$")


def _config_entries(entry: dict | None) -> list[tuple[str, str]] | None:
    """The settings in a saved config file, parsed by git from a copy (`--file` follows no includes). None = unreadable."""
    if entry is None:
        return []
    if entry.get("kind") != "file":
        return None
    with tempfile.NamedTemporaryFile(suffix=".gitconfig") as fh:
        fh.write(base64.b64decode(entry["data"]))
        fh.flush()
        try:
            out = subprocess.run(["git", "config", "--file", fh.name, "--list", "-z"], capture_output=True, text=True,
                                 errors="replace", timeout=15, cwd=tempfile.gettempdir(), env=child_env())
        except (OSError, subprocess.TimeoutExpired):
            return None
    if out.returncode != 0:
        return None
    return [(k, v) for k, _, v in (item.partition("\n") for item in out.stdout.split("\0") if item)]


def _only_own_changes(before: dict | None, after: dict | None) -> bool:
    """True when the config differs only by an identity, branch tracking, or a remote that did not exist before."""
    old, new = _config_entries(before), _config_entries(after)
    if old is None or new is None:
        return False
    old_remotes = {k.rsplit(".", 1)[0] for k, _ in old if k.startswith("remote.")}

    def own(key: str, value: str) -> bool:
        if _OWN_KEYS.match(key):
            return True
        m = _NEW_REMOTE_KEY.match(key)
        return bool(m) and m.group(1) not in old_remotes and "::" not in value and not value.startswith("-")

    left = list(old)
    for item in new:
        if item in left:
            left.remove(item)
        elif not own(*item):
            return False
    return all(_OWN_KEYS.match(k) for k, _ in left)


def _notes_file(baseline_file: Path) -> Path:
    return baseline_file.with_suffix(".undone.json")


def restore_before_resume(repo_path: str, baseline_file: Path) -> list[str]:
    """`check_and_restore` before a resumed session touches the repository; what it undid is kept for the change set."""
    changes = check_and_restore(repo_path, baseline_file, allow_own=True)
    if changes:
        known = remembered_changes(baseline_file)
        _notes_file(baseline_file).write_text(json.dumps(known + [c for c in changes if c not in known]))
    return changes


def adopt_baseline(from_file: Path, baseline_file: Path) -> None:
    """A session that goes on with an interrupted one's branch is checked against that one's baseline. A new baseline
    would accept whatever the interrupted team did to git's settings."""
    if baseline_file.exists() or not from_file.exists():
        return
    baseline_file.parent.mkdir(parents=True, exist_ok=True)
    if _notes_file(from_file).exists():
        _notes_file(baseline_file).write_bytes(_notes_file(from_file).read_bytes())
    baseline_file.write_bytes(from_file.read_bytes())


def remembered_changes(baseline_file: Path) -> list[str]:
    try:
        return list(json.loads(_notes_file(baseline_file).read_text()))
    except (OSError, ValueError):
        return []


def check_and_restore(repo_path: str, baseline_file: Path, *, allow_own: bool = False) -> list[str]:
    """Undo any change to the guarded files and return one plain sentence per change ([] = untouched).
    No baseline, or a repository without a `.git` directory, means nothing to compare: returns []."""
    gd = _git_dir(repo_path)
    if gd is None or not baseline_file.exists():
        return []
    try:
        base = json.loads(baseline_file.read_text())
    except (OSError, ValueError):
        return []
    now = snapshot(repo_path) or {"files": {}, "hooks": {}}
    changes: list[str] = []
    for rel in GUARDED_FILES:
        if now["files"].get(rel) != base["files"].get(rel):
            if allow_own and rel == "config" and _only_own_changes(base["files"].get(rel), now["files"].get(rel)):
                continue
            changes.append(f".git/{rel} was changed")
            _restore(gd / rel, base["files"].get(rel))
    for name in sorted(set(base["hooks"]) | set(now["hooks"])):
        before, after = base["hooks"].get(name), now["hooks"].get(name)
        if before == after:
            continue
        changes.append(f"git hook '{name}' was " + ("added" if before is None else "removed" if after is None else "changed"))
        _restore(gd / HOOKS_DIR / name, before)
    return changes
