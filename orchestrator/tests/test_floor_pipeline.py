"""Build mode B3: PipelineFloorPolicy and parse_verdict -- pure, no I/O."""
import uuid

import pytest

from orchestrator.floor import AskHuman, ConversationView, Done, Grant, PipelineFloorPolicy, parse_verdict

ROUTE = {
    "start": "architect",
    "architect.report.planned": "developer",
    "developer.report.implemented": "qa-tester",
    "qa-tester.report.pass": "reviewer",
    "qa-tester.report.fail": "developer",
    "reviewer.report.approve": "done",
    "reviewer.report.changes": "developer",
}
SEATS = ["architect", "developer", "qa-tester", "reviewer"]


def view(last_speaker=None, verdict=None, turns=None, consecutive=1, muted=(), human=False):
    return ConversationView(session_id=uuid.uuid4(), round=0, seat_order=SEATS, last_speaker=last_speaker,
                            last_verdict=verdict, turns_by_role=turns or {}, consecutive_same_speaker=consecutive,
                            muted=set(muted), human_replied_since_last_turn=human)


def nxt(v, **kw):
    return PipelineFloorPolicy(ROUTE, **kw).next(v, [])


@pytest.mark.parametrize("text,expected", [
    ("done.\nVERDICT: pass", "pass"),
    ("VERDICT: Implemented  ", "implemented"),
    ("**VERDICT: changes**", "changes"),
    ("VERDICT: needs_work", "needs-work"),
    ("early VERDICT: fail\nmore text\nVERDICT: pass", "pass"),  # the last line wins
    ("the verdict is pass", None),
    ("VERDICT:", None),
    ("", None),
    (None, None),
])
def test_parse_verdict(text, expected):
    assert parse_verdict(text) == expected


def test_starts_with_the_start_role():
    assert nxt(view()) == Grant(participant="architect", reason="start")


def test_happy_path_walks_the_pipeline():
    assert nxt(view("architect", "planned")).participant == "developer"
    assert nxt(view("developer", "implemented")).participant == "qa-tester"
    assert nxt(view("qa-tester", "pass")).participant == "reviewer"
    assert nxt(view("reviewer", "approve")) == Done(reason="build-complete")


def test_failures_loop_back_to_the_developer():
    assert nxt(view("qa-tester", "fail", turns={"developer": 1})).participant == "developer"
    assert nxt(view("reviewer", "changes", turns={"developer": 2})).participant == "developer"


def test_fix_cycles_exhausted_asks_a_human():
    # max_fix_cycles=3 allows the first turn plus 3 fixes = 4 developer turns
    assert nxt(view("qa-tester", "fail", turns={"developer": 3})).participant == "developer"
    d = nxt(view("qa-tester", "fail", turns={"developer": 4}))
    assert isinstance(d, AskHuman) and "exhausted" in d.reason


def test_custom_max_fix_cycles():
    d = nxt(view("qa-tester", "fail", turns={"developer": 2}), max_fix_cycles=1)
    assert isinstance(d, AskHuman)


def test_unrouted_verdict_asks_a_human():
    d = nxt(view("developer", "blocked"))
    assert isinstance(d, AskHuman) and "blocked" in d.reason


def test_missing_verdict_repeats_the_speaker_then_asks():
    assert nxt(view("developer", None, consecutive=1)) == Grant(participant="developer", reason="report-verdict")
    d = nxt(view("developer", None, consecutive=2))
    assert isinstance(d, AskHuman) and "VERDICT" in d.reason


def test_a_person_note_after_the_pause_gives_the_speaker_another_attempt():
    assert nxt(view("developer", None, consecutive=2)).__class__ is AskHuman
    assert nxt(view("developer", None, consecutive=5, human=True)) == Grant(participant="developer",
                                                                            reason="report-verdict")


def test_missing_or_muted_next_seat_asks_a_human():
    assert isinstance(nxt(view("architect", "planned", muted={"developer"})), AskHuman)
    v = ConversationView(session_id=uuid.uuid4(), round=0, seat_order=["architect"], last_speaker="architect",
                         last_verdict="planned")
    assert isinstance(nxt(v), AskHuman)


def test_route_needs_a_start_entry():
    with pytest.raises(ValueError):
        PipelineFloorPolicy({"architect.report.planned": "developer"})


# ---------------------------------------------------------------- B6: evidence for a pass

from orchestrator.floor import evidence_ok  # noqa: E402

GOOD = "Ran `pytest -q`\nexit code: 0\n12 passed in 1.2s\nVERDICT: pass"


@pytest.mark.parametrize("text,ok", [
    (GOOD, True),
    ("```\n$ npm test\n```\nexited with 0", True),
    ("$ make test\nExit status 0", True),
    ("All tests pass.\nVERDICT: pass", False),                      # no command, no exit code
    ("Ran `pytest`; looks good", False),                            # command but no exit code
    ("exit code: 0 (trust me)", False),                              # exit code but no command
    ("`pytest` exit code: 1\n`pytest -k x` exit code: 0", False),   # any non-zero exit contradicts a pass
    ("- **Command:** `pytest -q`\n- **Exit code:** 0.", True),       # bold marks are not part of the wording
    ("", False), (None, False),
])
def test_evidence_ok(text, ok):
    assert evidence_ok(text) is ok


@pytest.mark.parametrize("command,calls,ok", [
    ("pytest -q", [("pytest -q", 0)], True),
    ("pytest -q", [("pytest  -q 2>&1", 0)], True),
    ("pytest -q", [("pytest -q", 1), ("pytest -q", 0)], True),      # the last run counts
    ("pytest -q", [("pytest -q", 0), ("pytest -q", 1)], False),
    ("pytest -q", [("pytest -q tests/test_a.py", 0)], False),        # one file is not the suite
    ("ruff . && pytest", [("ruff .", 0), ("pytest", 0)], True),
    ("ruff . && pytest", [("ruff .", 1), ("pytest", 0)], False),
    ("ruff . && pytest", [("pytest", 0)], False),
])
def test_what_bayto_recorded_decides_whether_the_tests_passed(command, calls, ok):
    """An honest tester wrote that its tool prints no exit code, and a Build that had passed was paused."""
    recorded = [{"name": "Read"}, *({"name": "Bash", "command": c, "exit_code": e} for c, e in calls)]
    assert evidence_ok("It passed; the tool printed no exit code.", recorded, command) is ok
    if not ok and command == "pytest -q" and calls[-1][0] == command:
        assert evidence_ok(GOOD, recorded, command) is False  # whatever the report says


@pytest.mark.parametrize("calls,idle", [
    ([{"name": "Read"}, {"name": "Bash", "command": "git status --short", "exit_code": 0}], True),
    ([{"name": "Bash", "command": "pytest -q", "exit_code": 1}], True),
    ([{"name": "Bash", "command": "pytest -q", "exit_code": 0}], False),       # it passes now: worth another look
    ([{"name": "Edit"}], False),
    ([{"name": "Bash", "command": "ruff format .", "exit_code": 0}], False),   # may have changed files
    ([{"name": "Bash"}], False),                                               # unknown command
    ([], True), (None, False),
])
def test_a_turn_that_changed_nothing(calls, idle):
    from orchestrator.floor import changed_nothing
    assert changed_nothing(calls, "pytest -q") is idle


def test_work_sent_back_and_returned_unchanged_asks_the_person_and_their_reply_moves_it_on():
    v = view("developer", "implemented", turns={"developer": 2})
    v.sent_back_by = "qa-tester"
    d = nxt(v)
    assert isinstance(d, AskHuman) and "qa-tester sent the work back, and developer changed nothing" in d.reason
    v.human_replied_since_last_turn = True
    assert nxt(v).participant == "qa-tester"


def pol():
    return PipelineFloorPolicy(ROUTE, require_evidence={"qa-tester.report.pass"})


def test_a_bare_pass_is_sent_back_to_the_tester_then_escalated():
    assert pol().next(view("qa-tester", "pass", consecutive=1), []) == Grant(participant="qa-tester", reason="report-evidence")
    d = pol().next(view("qa-tester", "pass", consecutive=2), [])
    assert isinstance(d, AskHuman) and "exit code of 0" in d.reason


def test_a_reply_after_that_pause_gives_the_tester_another_turn():
    v = view("qa-tester", "pass", consecutive=2)
    v.human_replied_since_last_turn = True
    assert pol().next(v, []) == Grant(participant="qa-tester", reason="report-evidence")


def test_a_pass_with_evidence_moves_on():
    v = view("qa-tester", "pass")
    v.last_evidence_ok = True
    assert pol().next(v, []).participant == "reviewer"


def test_a_failure_the_person_accepted_goes_on_to_review():
    v = view("qa-tester", "pass", consecutive=1)
    v.failure_accepted = True
    assert pol().next(v, []).participant == "reviewer"


def test_a_fail_needs_no_evidence_check():
    assert pol().next(view("qa-tester", "fail", turns={"developer": 1}), []).participant == "developer"


def test_a_blocked_speaker_goes_again_once_a_person_has_answered():
    v = view("architect", "blocked", turns={"architect": 1})
    assert isinstance(nxt(v), AskHuman)
    answered = v.model_copy(update={"human_replied_since_last_turn": True})
    d = nxt(answered)
    assert isinstance(d, Grant) and d.participant == "architect" and d.reason.endswith("+human")


def test_a_human_answer_does_not_get_past_the_turn_cap():
    v = view("architect", "blocked", turns={"architect": 4}).model_copy(update={"human_replied_since_last_turn": True})
    assert isinstance(nxt(v, max_fix_cycles=3), AskHuman)


def test_a_human_answer_does_not_change_a_routable_verdict():
    v = view("architect", "planned", turns={"architect": 1}).model_copy(update={"human_replied_since_last_turn": True})
    d = nxt(v)
    assert isinstance(d, Grant) and d.participant == "developer"


def test_a_blocked_seat_gets_a_message_about_how_permissions_work():
    d = nxt(view("qa-tester", "blocked"))
    assert isinstance(d, AskHuman) and "press Resume" in d.reason and "Other allowed commands" in d.reason
    assert not d.reason.endswith(".")  # the transcript note adds its own full stop


def test_a_plan_that_waits_goes_on_only_when_approved_and_a_note_gets_a_new_plan():
    waiting = view("architect", "planned", turns={"architect": 9})
    waiting.plan_waits = True
    asked = nxt(waiting)
    assert isinstance(asked, AskHuman) and "Approve plan" in asked.reason
    waiting.human_replied_since_last_turn = True
    assert nxt(waiting) == Grant(participant="architect", reason="plan-changes")  # a person asked, so no turn cap
    waiting.muted = {"architect"}
    assert isinstance(nxt(waiting), AskHuman)
