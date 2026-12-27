"""PipelineFloorPolicy (Build mode, docs/build-mode-design.md B3).

Who speaks next is decided by what the last speaker reported, not by a rotation or a vote. Every
Build turn ends with one line, `VERDICT: <word>`; the mode's `route` table maps
`"<role>.report.<verdict>"` to the next role (or `done`). Pure like the other policies: everything
it needs is on the ConversationView.

Safety valves, all of which stop the pipeline with `AskHuman` (a pause that keeps the work, never
a failure): a verdict the route table does not know (for example `blocked`) that no person has answered yet (once they do, the same role goes again), a role that has used
up its turns (`max_fix_cycles` extra turns for any role), a next role that is not seated, and a
speaker who keeps omitting the verdict line. A session can also ask for a pause after the plan
(`plan_waits`): only an explicit approval goes on, and a note gets a new plan.
"""
from __future__ import annotations

import re

from acp.floor import HandRaise

from .types import AskHuman, ConversationView, Done, FloorDecision, Grant

_VERDICT_RE = re.compile(r"^\s*\**VERDICT\**\s*:\s*\**\s*([A-Za-z][A-Za-z_-]*)\s*\**\s*$", re.IGNORECASE | re.MULTILINE)
_EXIT_RE = re.compile(r"\bexit(?:ed)?(?:\s+(?:code|status))?\s*(?:with\s+)?(?:code\s+)?[:=]?\s*(-?\d+)", re.IGNORECASE)
_COMMAND_RE = re.compile(r"```|`[^`\n]+`|^\s*\$ \S", re.MULTILINE)
MAX_MISSING_VERDICT_RETRIES = 2  # consecutive turns by the same role before we stop and ask


def parse_verdict(text: str | None) -> str | None:
    """The last `VERDICT: word` line in a turn, lowercased with `_` normalised to `-`; None if absent."""
    matches = _VERDICT_RE.findall(text or "")
    return matches[-1].lower().replace("_", "-") if matches else None


def recorded_exit(tool_calls: object, test_command: str | None) -> int | None:
    """How the task's test command really ended in this turn, from the calls Bayto recorded; None when it was not run
    or not recorded. Only the exact command counts: a run of one test file says nothing about the rest."""
    ended: dict[str, int] = {}
    for call in tool_calls if isinstance(tool_calls, list) else []:
        if isinstance(call, dict) and isinstance(call.get("command"), str) and isinstance(call.get("exit_code"), int):
            ended[" ".join(call["command"].removesuffix("2>&1").split())] = call["exit_code"]  # the last run counts
    whole = " ".join((test_command or "").split())
    if not whole or whole in ended:
        return ended.get(whole)
    steps = [" ".join(s.split()) for s in whole.split("&&")]  # run one by one
    if all(s in ended for s in steps):
        return next((ended[s] for s in steps if ended[s]), 0)
    return None


_EDIT_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})
_LOOKING = re.compile(r"git (?:-C \S+ )?(?:status|diff|log|show)\b")


def changed_nothing(tool_calls: object, test_command: str | None) -> bool:
    """A turn that only looked: no edit, no command that could change something, and no passing run of the tests (a test
    that failed by chance deserves another try). False when nothing was recorded, since then nobody knows."""
    if not isinstance(tool_calls, list) or recorded_exit(tool_calls, test_command) == 0:
        return False
    tests = " ".join((test_command or "").split())
    for call in tool_calls:
        if call.get("name") in _EDIT_TOOLS:
            return False
        if call.get("name") == "Bash":
            command = " ".join(str(call.get("command") or "").removesuffix("2>&1").split())
            if not (_LOOKING.match(command) or (tests and command.startswith(tests))):
                return False
    return True


def evidence_ok(text: str | None, tool_calls: object = None, test_command: str | None = None) -> bool:
    """Did the tests pass? What Bayto recorded decides. Only when it recorded nothing does the report have to show it:
    at least one command (code fence, backticks or a `$ ` line) and at least one exit code, all of them 0. The report
    alone is a poor witness: an honest tester writes that its tool prints no exit code, and a Build that had passed
    was paused for it. A deterministic check, not a judgement; a miss costs one retry."""
    code = recorded_exit(tool_calls, test_command)
    if code is not None:
        return code == 0
    text = (text or "").replace("*", "")
    codes = [int(c) for c in _EXIT_RE.findall(text)]
    return bool(codes) and all(c == 0 for c in codes) and bool(_COMMAND_RE.search(text))


class PipelineFloorPolicy:
    def __init__(self, route: dict[str, str], *, max_fix_cycles: int = 3,
                 require_evidence: set[str] | frozenset[str] = frozenset()) -> None:
        if "start" not in route:
            raise ValueError("a pipeline route table needs a 'start' entry")
        self._route = route
        self._max_turns = max_fix_cycles + 1
        self._require_evidence = set(require_evidence)  # route keys whose report must show command + exit code 0

    def next(self, view: ConversationView, raised: list[HandRaise]) -> FloorDecision | None:
        if view.last_speaker is None:
            return self._go(view, self._route["start"], "start")

        if view.last_verdict is None:
            if view.consecutive_same_speaker < MAX_MISSING_VERDICT_RETRIES or view.human_replied_since_last_turn:
                # A person's note after the pause buys one more attempt. Without this, every Resume re-paused at once
                # (the streak is counted from the stored turns), so the stuck seat never got another turn.
                return Grant(participant=view.last_speaker, reason="report-verdict")
            return AskHuman(reason=f"{view.last_speaker} finished {view.consecutive_same_speaker} turns in a row "
                                   "without a VERDICT line")

        key = f"{view.last_speaker}.report.{view.last_verdict}"
        if key in self._require_evidence and not view.last_evidence_ok and not view.failure_accepted:
            if view.consecutive_same_speaker < MAX_MISSING_VERDICT_RETRIES or view.human_replied_since_last_turn:
                return Grant(participant=view.last_speaker, reason="report-evidence")
            return AskHuman(reason=f"{view.last_speaker} reported '{view.last_verdict}' twice, but the test "
                                   "command was not seen to end with an exit code of 0. Its last message says what it "
                                   "ran. If a failing test may stay, say so here and press Resume")
        if view.sent_back_by and not view.human_replied_since_last_turn:
            # The same code would go to the same seat, which would say the same again until the turns ran out.
            return AskHuman(reason=f"{view.sent_back_by} sent the work back, and {view.last_speaker} changed nothing. Their "
                                   "last messages say why. Say here what should happen (for example, that a failing "
                                   "test may stay) and press Resume")
        if view.plan_waits:
            if view.human_replied_since_last_turn and view.last_speaker in view.seat_order and view.last_speaker not in view.muted:
                # They asked for changes. No turn cap: every round here is one that a person asked for.
                return Grant(participant=view.last_speaker, reason="plan-changes")
            return AskHuman(reason="the plan is ready for you. Nothing is built until you approve it. Press Approve plan, or "
                                   "write what should change and press Ask for changes")
        target = self._route.get(key)
        if target is None and view.human_replied_since_last_turn:
            # The speaker is stuck (for example 'blocked') and a person has answered: give the same role another
            # turn, which carries the person's note. Still bounded by the per-role turn cap.
            return self._go(view, view.last_speaker, f"{key}+human")
        if target is None and view.last_verdict == "blocked":
            return AskHuman(reason=f"{view.last_speaker} reported 'blocked'. Its last message says what it needs. "
                                   "If you can answer that or do it yourself, reply here and press Resume. A reply "
                                   "cannot allow a new command: add it under 'Other allowed commands' when you set "
                                   "up the next session")
        if target is None:
            return AskHuman(reason=f"{view.last_speaker} reported '{view.last_verdict}', which this pipeline "
                                   "does not route; a person needs to decide the next step")
        if target == "done":
            return Done(reason="build-complete")
        return self._go(view, target, key)

    def _go(self, view: ConversationView, target: str, via: str) -> FloorDecision:
        if target not in view.seat_order or target in view.muted:
            return AskHuman(reason=f"the pipeline needs '{target}' (after {via}) but that seat is missing or muted")
        used = view.turns_by_role.get(target, 0)
        if used >= self._max_turns:
            return AskHuman(reason=f"{target} has already used {used} turns; fix cycles are exhausted")
        return Grant(participant=target, reason=via)
