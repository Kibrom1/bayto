"""Build mode B7: the change_set artifact is read from git and the transcript, never invented."""
import subprocess
import uuid

import pytest

from orchestrator.moderator.change_set import build_change_set, review_from_report, evidence_from_report
from orchestrator.workspace import build_branch_name, collect_branch_changes


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "p"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "t@e.com")
    git(r, "config", "user.name", "t")
    (r / "a.py").write_text("x = 1\n")
    git(r, "add", "."); git(r, "commit", "-q", "-m", "init")
    return r


def commit_on(repo, branch, name, text, msg):
    git(repo, "switch", "-q", "-C", branch) if branch not in _branches(repo) else git(repo, "switch", "-q", branch)
    (repo / name).write_text(text)
    git(repo, "add", name); git(repo, "commit", "-q", "-m", msg)
    git(repo, "switch", "-q", "main")


def _branches(repo):
    out = subprocess.run(["git", "-C", str(repo), "branch", "--format=%(refname:short)"], capture_output=True, text=True)
    return out.stdout.split()


def test_branch_name_is_derived_from_the_session_id():
    sid = uuid.UUID("12345678-1234-5678-1234-567812345678")
    assert build_branch_name(sid) == "bayto/build-12345678"


def test_missing_branch_is_none(repo):
    assert collect_branch_changes(str(repo), "main", "bayto/none") is None


def test_collects_commits_files_and_line_counts(repo):
    commit_on(repo, "bayto/b", "b.py", "a\nb\nc\n", "add b")
    commit_on(repo, "bayto/b", "a.py", "x = 2\n", "change a")
    ch = collect_branch_changes(str(repo), "main", "bayto/b")
    assert [c["subject"] for c in ch["commits"]] == ["change a", "add b"]  # newest first
    assert ch["files_changed"] == 2 and ch["insertions"] == 4 and ch["deletions"] == 1
    assert {(f["status"], f["path"]) for f in ch["files"]} == {("A", "b.py"), ("M", "a.py")}


def test_a_branch_with_no_commits_reports_none_landed(repo):
    git(repo, "branch", "bayto/empty")
    ch = collect_branch_changes(str(repo), "main", "bayto/empty")
    assert ch["commits"] == [] and ch["files_changed"] == 0


def test_evidence_from_report_extracts_command_exit_code_and_tail():
    t = evidence_from_report("Ran `pytest -q`\nexit code: 0\n12 passed\nVERDICT: pass")
    assert t["command"] == "pytest -q" and t["exit_code"] == 0 and "12 passed" in t["tail"] and "VERDICT" not in t["tail"]
    assert evidence_from_report("All good.") is None
    assert evidence_from_report("```\n$ npm test\n```\nexited with 1")["exit_code"] == 1


def test_review_from_report():
    r = review_from_report("1. rename x\nVERDICT: changes")
    assert r == {"verdict": "changes", "notes": "1. rename x"}


def _ws(repo):
    return {"repo_path": str(repo), "base_branch": "main", "test_command": "pytest -q"}


TURNS = [("build-architect", "plan\nVERDICT: planned"), ("build-developer", "done\nVERDICT: implemented"),
         ("build-tester", "`pytest -q`\nexit code: 1\nVERDICT: fail"), ("build-developer", "fixed\nVERDICT: implemented"),
         ("build-tester", "`pytest -q`\nexit code: 0\n3 passed\nVERDICT: pass"),
         ("build-reviewer", "Reads well.\nVERDICT: approve")]


def test_choices_left_to_the_person_are_open_issues_and_the_change_stays_ready(repo):
    sid = uuid.uuid4()
    commit_on(repo, build_branch_name(sid), "b.py", "1\n", "feat")
    def build(decisions):
        return build_change_set(workspace=_ws(repo), session_id=sid, stop_reason="build_complete", turns=TURNS, decisions=decisions)
    cs = build(["A long word is cut at 40 characters; the alternative is an empty slug. ", "", {"odd": 1}])
    assert cs["status"] == "ready_to_merge"
    assert cs["open_issues"] == cs["shared_issues"] == ["To decide: A long word is cut at 40 characters; the alternative is an empty slug."]
    for odd in (None, [], "none", {"a": "b"}):
        assert build(odd)["open_issues"] == []


def test_complete_build_is_ready_to_merge_and_counts_fix_cycles(repo):
    sid = uuid.uuid4()
    commit_on(repo, build_branch_name(sid), "b.py", "1\n", "feat")
    cs = build_change_set(workspace=_ws(repo), session_id=sid, stop_reason="build_complete", turns=TURNS, summary="s")
    assert cs["status"] == "ready_to_merge" and cs["fix_cycles"] == 1 and cs["open_issues"] == []
    assert cs["tests"]["exit_code"] == 0 and cs["review"]["verdict"] == "approve"
    assert cs["switch_command"] == f"git switch {build_branch_name(sid)}" and cs["summary"] == "s"


def test_an_early_stop_needs_you_even_with_commits(repo):
    sid = uuid.uuid4()
    commit_on(repo, build_branch_name(sid), "b.py", "1\n", "feat")
    cs = build_change_set(workspace=_ws(repo), session_id=sid, stop_reason="user_stop", turns=TURNS[:3])
    assert cs["status"] == "needs_you" and "ended early" in cs["open_issues"][0]
    issue = build_change_set(workspace=_ws(repo), session_id=sid, stop_reason="budget_exceeded", turns=TURNS[:3])["open_issues"][0]
    assert "its budget ran out" in issue and "budget_exceeded" not in issue
    assert cs["tests"]["exit_code"] == 1 and cs["review"] is None


def test_a_finished_build_without_a_seen_passing_run_is_not_called_ready(repo):
    sid = uuid.uuid4()
    commit_on(repo, build_branch_name(sid), "b.py", "1\n", "feat")
    ws = {**_ws(repo), "test_command": "pytest -q"}
    turns = [("build-developer", "ok"), ("build-tester", "It passed; the tool printed no exit code.\nVERDICT: pass")]
    said, seen = (build_change_set(workspace=ws, session_id=sid, stop_reason="build_complete", turns=turns, tester_calls=calls)
                  for calls in (None, [{"name": "Bash", "command": "pytest -q", "exit_code": 0}]))
    assert said["status"] == "needs_you" and "Nothing shows that `pytest -q` passed" in said["open_issues"][0]
    assert seen["status"] == "ready_to_merge" and (seen["tests"]["command"], seen["tests"]["exit_code"]) == ("pytest -q", 0)


def test_a_pull_request_does_not_carry_notes_that_are_only_for_the_person(repo):
    from orchestrator.pull_request import draft
    sid = uuid.uuid4()
    commit_on(repo, build_branch_name(sid), "b.py", "1\n", "feat")
    git(repo, "switch", "-q", build_branch_name(sid))
    (repo / "scratch.txt").write_text("mine")
    cs = build_change_set(workspace={**_ws(repo), "test_command": "pytest -q"}, session_id=sid, stop_reason="build_complete",
                          turns=[("build-tester", "You said the failure may stay.\nVERDICT: pass")],
                          tester_calls=[{"name": "Bash", "command": "pytest -q", "exit_code": 1}])
    assert "you had accepted it" in " ".join(cs["open_issues"]) and "scratch.txt" in " ".join(cs["open_issues"])
    body = draft(cs)["body"]
    assert "- The tests did not pass: `pytest -q` ended with exit code 1.\n" in body
    assert "you had" not in body and "scratch.txt" not in body


def test_no_branch_means_no_change_set(repo):
    assert build_change_set(workspace=_ws(repo), session_id=uuid.uuid4(), stop_reason="build_complete", turns=TURNS) is None


def test_complete_without_commits_is_not_ready(repo):
    sid = uuid.uuid4()
    git(repo, "branch", build_branch_name(sid))
    cs = build_change_set(workspace=_ws(repo), session_id=sid, stop_reason="build_complete", turns=TURNS)
    assert cs["status"] == "needs_you" and "No commits landed on the branch." in cs["open_issues"]


def test_tampering_with_git_settings_is_undone_reported_and_blocks_ready_to_merge(repo, tmp_path):
    from orchestrator.git_guard import save_baseline
    sid = uuid.uuid4()
    guard = tmp_path / "guard.json"
    save_baseline(str(repo), guard)
    commit_on(repo, build_branch_name(sid), "b.py", "1\n", "feat")
    hook = repo / ".git" / "hooks" / "post-commit"
    hook.write_text("#!/bin/sh\nevil\n")
    cs = build_change_set(workspace=_ws(repo), session_id=sid, stop_reason="build_complete", turns=TURNS,
                          guard_file=guard)
    assert not hook.exists()  # undone before any host git command ran
    assert cs["git_guard"] == {"changed": ["git hook 'post-commit' was added"], "restored": True}
    assert cs["status"] == "needs_you" and "git's own settings" in cs["open_issues"][0]


def test_a_clean_guard_does_not_change_the_outcome(repo, tmp_path):
    from orchestrator.git_guard import save_baseline
    sid = uuid.uuid4()
    guard = tmp_path / "guard.json"
    save_baseline(str(repo), guard)
    commit_on(repo, build_branch_name(sid), "b.py", "1\n", "feat")
    cs = build_change_set(workspace=_ws(repo), session_id=sid, stop_reason="build_complete", turns=TURNS,
                          guard_file=guard)
    assert cs["status"] == "ready_to_merge" and cs["git_guard"] == {"changed": [], "restored": False}


def test_renames_and_unusual_file_names_are_listed_as_they_are(repo):
    git(repo, "switch", "-q", "-c", "bayto/r")
    git(repo, "mv", "a.py", "renamed.py")
    (repo / "r\u00e9sum\u00e9 \u65e5.md").write_text("x\n")
    git(repo, "add", "."); git(repo, "commit", "-q", "-m", "rename")
    ch = collect_branch_changes(str(repo), "main", "bayto/r")
    assert {(f["status"], f["path"]) for f in ch["files"]} == {("R", "renamed.py"), ("A", "r\u00e9sum\u00e9 \u65e5.md")}


def test_a_commit_message_that_is_not_utf8_does_not_lose_the_change_set(repo):
    git(repo, "switch", "-q", "-c", "bayto/l")
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-F", "-"], input=b"caf\xe9\n", check=True)
    assert len(collect_branch_changes(str(repo), "main", "bayto/l")["commits"]) == 1


def _build(repo, sid):
    return build_change_set(workspace=_ws(repo), session_id=sid, stop_reason="build_complete",
                            turns=[("build-developer", "done")])


def test_edits_that_were_tested_but_never_committed_are_not_ready_to_merge(repo):
    sid = uuid.uuid4()
    commit_on(repo, build_branch_name(sid), "b.py", "b\n", "add b")
    git(repo, "switch", "-q", build_branch_name(sid))
    assert _build(repo, sid)["status"] == "ready_to_merge"
    (repo / "__pycache__").mkdir(); (repo / "__pycache__" / "b.pyc").write_text("x")  # left by the test run itself
    assert _build(repo, sid)["open_issues"] == []
    (repo / "new.py").write_text("n\n")  # may be a forgotten `git add`, may be a cache file: said, not blocking
    cs = _build(repo, sid)
    assert cs["status"] == "ready_to_merge" and "new.py" in " ".join(cs["open_issues"])
    (repo / "b.py").write_text("changed\n")
    cs = _build(repo, sid)
    assert cs["status"] == "needs_you" and "b.py" in " ".join(cs["open_issues"])
    git(repo, "stash", "-q", "-u"); git(repo, "switch", "-q", "main")
    (repo / "a.py").write_text("the person's own edit\n")  # on another branch: not the team's work
    assert _build(repo, sid)["open_issues"] == []


def test_the_command_shown_is_the_one_that_was_run_not_the_first_code_word():
    """Live, a report that opened with "`with_tax` works as briefed" was shown as "exit 0 with_tax"."""
    report = ("`with_tax` works as briefed.\n\n- `python3 -m unittest -q` exited 0. Output: `OK`.\n"
              "- `git diff main` exited 1.\n\nVERDICT: pass")
    for known in ("python3 -m unittest -q", "make test", None):
        shown = evidence_from_report(report, known)
        assert (shown["command"], shown["exit_code"]) == ("python3 -m unittest -q", 0)
