"""Build mode (B7): the `change_set` artifact -- what a Build session left on its branch.

Facts come from git (commits, files, line counts) and from the transcript's own reports (the tester's
command and exit code, the reviewer's notes). Nothing here asks a model to say whether tests passed: the
`status` is `ready_to_merge` only when the pipeline ended in `build-complete`, which the policy only
allows after a tester report with a command and an exit code of 0 and a reviewer approval.
"""
from __future__ import annotations

import re
from pathlib import Path

from ..floor.pipeline import _EXIT_RE, evidence_ok, parse_verdict, recorded_exit
from ..git_guard import check_and_restore, remembered_changes
from ..workspace import build_branch_name, collect_branch_changes, uncommitted_on

TAIL_LINES = 15
_VERDICT_LINE = re.compile(r"^\s*\**VERDICT\**\s*:.*$", re.IGNORECASE | re.MULTILINE)
_BACKTICK = re.compile(r"`([^`\n]+)`")


def _body(text: str) -> str:
    return _VERDICT_LINE.sub("", text or "").strip()


def evidence_from_report(text: str, test_command: str | None = None) -> dict | None:
    """The tester's own words, reduced to {command, exit_code, tail}; None if it showed nothing runnable. The command is
    the task's own test command when the report names it, or else the one with an exit code on its line: the first thing
    in backticks is often a function name."""
    body = _body(text)
    codes = _EXIT_RE.findall(body)
    lines = [line for line in body.splitlines() if _BACKTICK.search(line)]
    named = [line for line in lines if test_command and test_command in _BACKTICK.findall(line)]
    line = next(iter([x for x in named if _EXIT_RE.search(x)] or named or [x for x in lines if _EXIT_RE.search(x)] or lines), None)
    if not codes and line is None:
        return None
    if named:
        command = test_command
    elif line is not None:
        command = _BACKTICK.search(line).group(1).strip()
    else:
        m = re.search(r"^\s*\$ (.+)$", body, re.MULTILINE)
        command = m.group(1).strip() if m else None
    on_line = _EXIT_RE.findall(line) if line else []
    code = on_line[0] if on_line else codes[-1] if codes else None
    return {"command": command, "exit_code": int(code) if code is not None else None,
            "tail": "\n".join(body.splitlines()[-TAIL_LINES:])}


def review_from_report(text: str) -> dict:
    return {"verdict": parse_verdict(text), "notes": _body(text)}


def _some(paths: list[str], limit: int = 5) -> str:
    return ", ".join(f"`{p}`" for p in paths[:limit]) + (f" and {len(paths) - limit} more" if len(paths) > limit else "")


def build_change_set(*, workspace: dict, session_id, stop_reason: str, turns: list[tuple[str, str]],
                     summary: str | None = None, decisions: object = None, guard_file: Path | None = None, tester_calls: list | None = None) -> dict | None:
    """`turns` is [(role, content)] in order. Returns the artifact's content_json, or None when there is
    no branch to describe (the pipeline never got as far as creating one)."""
    branch = build_branch_name(session_id)
    # First, before the host runs any git command in the repo: undo changes to git's own config and hooks.
    guard_changes = check_and_restore(workspace["repo_path"], guard_file) if guard_file else []
    if guard_file:  # and what was undone before a resume
        guard_changes = [*(c for c in remembered_changes(guard_file) if c not in guard_changes), *guard_changes]
    changes = collect_branch_changes(workspace["repo_path"], workspace.get("base_branch", "main"), branch)
    if changes is None:
        return None
    def last_by(suffix: str) -> str | None:  # "build-tester", "tester" ... whatever the seat is called
        found = [content for role, content in turns if role.endswith(suffix)]
        return found[-1] if found else None

    tester, reviewer = last_by("tester"), last_by("reviewer")
    developer_turns = sum(1 for role, _ in turns if role.endswith("developer"))
    complete = stop_reason == "build_complete"
    open_issues = []
    shared = []  # the same issues as a pull request may show them: nothing that is only for the person at this computer
    if not complete:
        why = {"budget_exceeded": "its budget ran out", "user_stop": "it was stopped by hand"}.get(
            stop_reason, stop_reason.replace("_", " ").replace("-", " "))
        open_issues.append(f"The session ended early ({why}); review the branch before trusting it.")
        shared.append("The work was stopped before it was finished.")
    tests = evidence_from_report(tester, workspace.get("test_command")) if tester is not None else None
    recorded = recorded_exit(tester_calls, workspace.get("test_command"))
    if recorded is not None:  # what really happened, over what the report says about it
        tests = {"tail": "\n".join(_body(tester).splitlines()[-TAIL_LINES:]), **(tests or {}),
                 "command": workspace["test_command"], "exit_code": recorded}
    failing = bool(tests and tests["exit_code"])
    if failing:
        shared.append(f"The tests did not pass: `{tests['command']}` ended with exit code {tests['exit_code']}.")
        open_issues.append(shared[-1]
                           + (" The tester let that pass because you had accepted it; read its report before you merge." if complete else ""))
    unproven = (not failing and complete and bool(workspace.get("test_command")) and tester is not None
                and not evidence_ok(tester, tester_calls, workspace["test_command"]))
    if unproven:
        shared.append(f"Nothing shows that `{workspace['test_command']}` passed.")
        open_issues.append(shared[-1] + " Run it yourself before you merge.")
    # From the write-up, so any shape can arrive. A choice left to the person does not undo a passing, approved change.
    for choice in decisions if isinstance(decisions, list) else []:
        if isinstance(choice, str) and choice.strip():
            shared.append(f"To decide: {choice.strip()}")
            open_issues.append(shared[-1])
    if not changes["commits"]:
        open_issues.append("No commits landed on the branch.")
    edited, new = uncommitted_on(workspace["repo_path"], branch)
    if edited:
        open_issues.append(f"Edits were never committed, so they are not on the branch: {_some(edited)}. "
                           "What was tested may differ from what would be merged.")
        shared.append("Some edits were not committed, so what was tested may differ from this branch.")
    if new:
        open_issues.append(f"New files that are not committed: {_some(new)}. Add them if the change needs them.")
    if guard_changes:
        open_issues.append(
            "The agents changed git's own settings inside the repository (" + "; ".join(guard_changes) + "). "
            "Bayto put them back, but look at the commits and the diff with extra care before you merge.")
    return {
        "branch": branch,
        "base_branch": workspace.get("base_branch", "main"),
        "switch_command": f"git switch {branch}",
        **changes,
        "tests": tests,
        "test_command": workspace.get("test_command"),
        "allowed_commands": workspace.get("allowed_commands") or [],
        "review": review_from_report(reviewer) if reviewer is not None else None,
        "fix_cycles": max(developer_turns - 1, 0),
        "git_guard": {"changed": guard_changes, "restored": bool(guard_changes)},
        "status": "ready_to_merge" if complete and changes["commits"] and not guard_changes and not edited and not failing
        and not unproven else "needs_you",
        "open_issues": open_issues,
        "shared_issues": shared,
        "summary": summary,
    }
