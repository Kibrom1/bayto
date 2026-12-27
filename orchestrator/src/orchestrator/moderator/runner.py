"""ModeratorRunner (M2.7): the turn-runner loop. One instance per active Session, same
run_once()/run() split as MessageMirror's poll_once()/run_forever() (the third module to
use this house pattern, after mirror.py and sandbox/local.py's methods) -- run_once() is
one full loop iteration, fully unit-testable; run() is the thin, uncovered wrapper looping
run_once() until the session ends or a stop_event fires.

An explicit state machine, not polling: after granting the floor and waking a participant,
the runner awaits a pubsub subscription (assumed already scoped to this session -- see
`_await_response`'s docstring) rather than re-polling the DB -- push-based downstream of
MessageMirror, which already publishes newly-mirrored rows to pubsub after commit.

Genuinely unverifiable from this dev sandbox: a full end-to-end session needs BOTH the live
`sbx` CLI (SandboxProvider.wake_role) AND live Anthropic credentials (scorer, summarizer,
synthesizer) simultaneously. Every piece here is unit-tested in isolation against fakes/a
real tmp_path FileTransport/a real throwaway Postgres; see docs/decisions.md, 2026-09-30,
for the compound-gap disclosure and the follow-up end-to-end smoke test this flags.

Several judgment calls made in this module (documented at each site, indexed here since
they're easy to miss in a large file): the participant<->Agent.role identity assumption;
`round` semantics differ by floor_policy and are computed at grant time, not from `view`;
`consecutive_quiet_rounds` is in-memory-only runner state, lost on an orchestrator restart
(M2.9 territory); `queue_jumped_this_round` is always False here because this runner
defines "one grant cycle = one round" for raise-hand, so a round never spans multiple
`policy.next()` calls (see docs/decisions.md); a self-emitted hand-raise Envelope's `body`
is the HandRaise model's own `model_dump(mode="json")` (a new, disclosed wire convention,
since the protocol doc's HandRaise sketch never specified how "an agent emits it as a
message itself" actually encodes the structured fields into a message body); `Session.budget`
is assumed to be `{"max_tokens": int, "max_cost": float}` (no canonical schema exists for
this JSONB column yet); Session.status literally reuses the protocol doc's lifecycle
diagram's node names (`active`, `needs_human`, `finished`, `failed`) for the handful of
transitions this runner makes, without building the other states/transitions in that
diagram (queued/warming/ready/blocked_access) -- M2.6's "don't build the 9-state machine"
boundary still holds; this only reuses its vocabulary for the corner the runner touches.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import uuid
from collections.abc import Awaitable, Callable
from typing import Any
from pathlib import Path
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from acp.floor import HandRaise, Reason
from acp.modes import ModeConfig
from opentelemetry import trace
from pydantic import BaseModel
from sqlalchemy import any_, delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from ..conversation import OrchestratorConversation
from .. import auto_resume
from .. import local_fallback as lf
from ..limits import LimitHit, detect_limit_in_text
from .. import audit, spend
from ..attachment_prompt import PROMPT_BUDGET_CHARS, visible_to
from ..attachment_report import attachment_report
from ..semantic import semantic_scores
from ..models import Agent, Artifact, UsageLedger
from ..models import Message as MessageRow
from ..models import Session as SessionRow
from ..models import SessionAgent, Task, TaskAttachment, Turn
from ..models_catalog import get_model
from ..recall import MAX_EARLIER_SUMMARIES, MAX_MESSAGES_SCANNED, MAX_SYNTHESES_SCANNED, RECALL_KINDS, SUMMARY_CHARS, Source, recall_block, synthesis_text
from ..providers import ProviderError, provider_for, split_model_id
from ..providers.gateway import BUILD_FALLBACK_VAR, BUILD_FLAG, build_fallback_model, gateway_build_allowed, gateway_env, gateway_model_name
from ..pubsub import PubSub
from ..sandbox.provider import SandboxCommandError, SandboxInfo, SandboxProvider
from ..sandbox.turns import Commands, TextDelta, ToolUse, TurnResult
from ..workspace import build_branch_name
from ..floor import (
    AskHuman,
    ConversationView,
    Converged,
    Done,
    FloorDecision,
    FloorPolicy,
    Grant,
    HandRaiseScorer,
    Parallel,
    PersonaBrief,
    StopRulesConfig,
    changed_nothing,
    evidence_ok,
    parse_verdict,
)
from .budget import session_usage
from .change_set import build_change_set
from .summarizer import Summarizer
from .synthesizer import Synthesizer
from .turn_summary import TurnSummary, tools_note

log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

STATUS_ACTIVE = "active"
STATUS_NEEDS_HUMAN = "needs_human"
_MAX_HUMAN_NOTES = 5  # most recent notes shown in one prompt
_MAX_HUMAN_NOTE_CHARS = 2000
_MAX_NOTES_IN_WRITE_UP = 20
STATUS_FINISHED = "finished"
# M2.8's POST /sessions/{id}/stop writes one of these two (never "needs_human", which
# means something different -- a pause, not a stop request). STATUS_STOPPING is the
# synthesize=true (default) case and falls through to the generic external-status-change
# handling below (which already runs synthesis via _finish); STATUS_CANCELLING is the
# synthesize=false case and needs its own branch to skip synthesis entirely.
STATUS_STOPPING = "stopping"
STATUS_CANCELLING = "cancelling"

# M2.10: Session.stop_reason values, set on every terminal path (product-owner: "this is a
# natural place to record it consistently"). A deliberately separate, underscore-separated
# naming convention from the internal hyphenated `reason` strings used elsewhere in this
# module (RunOnceResult.reason, _check_stop_conditions' return value, log messages) --
# "budget_exceeded" specifically is a literal product-owner acceptance-criterion string,
# and using one consistent style for every value in this NEW field (rather than mixing
# hyphens and underscores within it) was the more defensible call than reusing the
# pre-existing internal spelling verbatim.
_STOP_REASON_VALUES = {
    "max-rounds": "max_rounds",
    "no-new-arguments": "staleness",
    "converged": "converged",
    "build-complete": "build_complete",
    "external-status-change": "user_stop",
    "budget-exceeded": "budget_exceeded",
}

_STREAK_LOOKBACK = 50  # bounds the speaking-time-cap query; a real streak can't exceed this in practice


_RETRY_NOTES = {
    "report-verdict": "your last reply had no `VERDICT: <word>` line, so the pipeline could not continue. Reply again, "
                      "briefly, and end with the verdict line.",
    "report-evidence": "your last reply reported a pass, but no passing run of the task's test command was recorded. Run "
                       "exactly that command now, as one call and in the foreground, and show it in backticks with its "
                       "exit code (`exit code: 0`) and the last lines of its output. If it fails, the verdict is fail.",
}


DEFAULT_TURN_TIMEOUT_SECONDS = 3600.0


def turn_time_limit() -> float | None:
    """Longest one streamed turn may run, from BAYTO_TURN_TIMEOUT_SECONDS (default one hour; 0 turns the limit off).
    Generous on purpose: a Build turn may run a whole test suite. It exists for the turn that never ends."""
    raw = os.environ.get("BAYTO_TURN_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return DEFAULT_TURN_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        value = float("nan")
    if not math.isfinite(value) or value < 0:
        log.warning("BAYTO_TURN_TIMEOUT_SECONDS=%r is not a number of seconds; using %.0f", raw, DEFAULT_TURN_TIMEOUT_SECONDS)
        return DEFAULT_TURN_TIMEOUT_SECONDS
    return value or None


class TurnTimeLimitError(RuntimeError):
    """A streamed turn ran past the time limit and was stopped."""


class ModeratorConfig(BaseModel):
    grant_timeout_seconds: float = 300.0
    turn_timeout_seconds: float | None = None  # None: use turn_time_limit() (the environment)
    quiet_sleep_seconds: float = 20.0
    transcript_window_turns: int = 10


@dataclass
class RunOnceResult:
    stopped: bool
    reason: str | None = None
    quiet: bool = False  # True when this iteration made no grant (run() should sleep)


def looks_like_platform_limit(text: str | None) -> bool:
    """Backstop only (see limits.py): a SHORT message that is the platform saying the account is out of quota. The real
    trigger is the CLI's structured result (`TurnResult.limit`). Kept under this name for callers and tests."""
    return detect_limit_in_text(text) is not None


_TURN_SHARE_WARN = 0.25   # one turn that used this share of the dollar budget is worth saying so
MAX_BUILD_FOLLOW_UPS = 3  # newest answers to follow-up questions a Build is given besides the task's own answer
FOLLOW_UP_ANSWER_CHARS = 8_000  # of the earlier answer, given with a question about it
_TOTAL_SHARE_WARN = 0.80  # the running total reaching this share is worth saying so, once


def cost_warnings(turn_cost: float | None, total_cost: float, max_cost: float | None,
                  total_already_warned: bool) -> list[str]:
    """Plain sentences for the room when spend is high. The budget is only checked between turns, so one long turn
    can pass the cap; this makes that visible while it is happening. [] when there is no dollar budget."""
    if not max_cost or max_cost <= 0:
        return []
    out: list[str] = []
    if turn_cost and turn_cost >= _TURN_SHARE_WARN * max_cost:
        out.append(f"That turn cost ${turn_cost:.2f}, {turn_cost / max_cost:.0%} of the ${max_cost:.2f} budget.")
    if not total_already_warned and total_cost >= _TOTAL_SHARE_WARN * max_cost:
        out.append(f"The session has used ${total_cost:.2f} of its ${max_cost:.2f} budget "
                   f"({total_cost / max_cost:.0%}). It stops before a turn that would go over, and writes its answer first.")
    return out


class ModeratorRunner:
    def __init__(
        self,
        *,
        session_id: uuid.UUID,
        sessionmaker: async_sessionmaker,
        conversation: OrchestratorConversation,
        sandbox_provider: SandboxProvider,
        sandbox: SandboxInfo,
        mode: ModeConfig,
        policy: FloorPolicy,
        stop_rules: StopRulesConfig,
        pubsub: PubSub,
        summarizer: Summarizer,
        synthesizer: Synthesizer,
        scorer: HandRaiseScorer | None = None,  # required only when mode.floor_policy == "raise-hand"
        config: ModeratorConfig = ModeratorConfig(),
        git_guard_file: Path | None = None,  # Build mode: baseline of the repo's .git config and hooks (git_guard.py)
        mirror_sync: Callable[[], Awaitable[Any]] | None = None,  # brings the database up to date with the message log
        seat_sandbox: Callable[[str], Awaitable[SandboxInfo]] | None = None,  # the sandbox, with this seat in it
    ) -> None:
        if mode.floor_policy == "raise-hand" and scorer is None:
            raise ValueError("raise-hand mode needs a HandRaiseScorer")
        self._session_id = session_id
        self._git_guard_file = git_guard_file
        self._mirror_sync = mirror_sync
        self._seat_sandbox = seat_sandbox
        self._total_cost_warned = False
        self._sessionmaker = sessionmaker
        self._conversation = conversation
        self._sandbox_provider = sandbox_provider
        self._sandbox = sandbox
        self._mode = mode
        self._policy = policy
        self._stop_rules = stop_rules
        self._pubsub = pubsub
        self._summarizer = summarizer
        self._synthesizer = synthesizer
        self._scorer = scorer
        self._config = config
        # Build mode (pipeline): the architect starts, not a lap through every seat, so there is no opening pass.
        self._pipeline = mode.floor_policy == "pipeline"
        self._opening_done = self._pipeline
        self._retry_note: str | None = None  # why this pipeline turn is a repeat (set per grant)
        self._consecutive_quiet_rounds = 0
        # seat -> (consecutive streaming-turn failures, why the last one failed). Two in a row end the wait: the seat's
        # `claude` cannot run (bad model, not signed in inside the sandbox), and waiting out two grant timeouts only hides it.
        self._stream_failures: dict[str, tuple[int, str]] = {}
        self._last_hand_raise_seq = 0
        self._last_interject_seq = 0
        self._grant_seat: str | None = None  # whose turn it is; picks which parts of long attachments to show
        self._reference = ""  # attachments the last prompt left out, for the provider to put in front of it
        self._attachment_report: list[dict] = []  # what the last prompt showed of each attachment (names and passage numbers)
        self._turn_limit: LimitHit | None = None  # set by _stream_turn when the CLI reported Claude is out of usage
        self._grant_notes = ""  # human notes this grant's prompt carries; set once per grant (see _human_notes_for)
        self._phase_index: int | None = None  # set from the stored rounds before every turn (_locate_phase)

    # ---------------------------------------------------------------- the loop

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        """Not exercised by tests directly (no live sbx/Anthropic setup needed);
        run_once() is the tested unit, same as MessageMirror.run_forever()."""
        stop_event = stop_event or asyncio.Event()
        while not stop_event.is_set():
            result = await self.run_once()
            if result.stopped:
                return
            if result.quiet:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=self._config.quiet_sleep_seconds)
                except asyncio.TimeoutError:
                    pass

    async def run_once(self) -> RunOnceResult:
        with tracer.start_as_current_span("moderator.run_once",
                                           attributes={"bayto.session_id": str(self._session_id)}) as span:
            view = await self._build_view()
            span.set_attribute("bayto.round", view.round)

            async with self._sessionmaker() as session:
                status = (await session.get(SessionRow, self._session_id)).status
            if status == STATUS_NEEDS_HUMAN:
                # Already paused (by an earlier AskHuman escalation, or a human directly via
                # M3.3's POST /sessions/{id}/pause) -- a pause is not a wrap-up: don't run
                # synthesis, just stop looping until something external moves it back to
                # active. M2.7 did not build a resume path for this; M3.3 adds one
                # (POST /sessions/{id}/resume, api/sessions.py) by relaunching through
                # launch_runner() -- the same relaunch M2.9's restart-reconcile already
                # uses -- rather than changing anything in this loop: a freshly launched
                # runner's first run_once() call already re-detects any sent-but-unanswered
                # assignment via _pending_grant() below before granting anything new, so
                # "resume" needs no special-casing here at all.
                return RunOnceResult(stopped=True, reason=STATUS_NEEDS_HUMAN)
            if status == STATUS_CANCELLING:
                # M2.8's POST /stop with synthesize=false: wind down WITHOUT running the
                # Synthesizer at all -- the one stop trigger that doesn't wrap up via _finish.
                await self._end_without_synthesis("user_stop")
                return RunOnceResult(stopped=True, reason=STATUS_CANCELLING)
            if status in (STATUS_FINISHED, "failed", "orphaned"):
                # Another runner of this session already ended it: a second write-up would duplicate its artifacts.
                return RunOnceResult(stopped=True, reason=status)
            if status != STATUS_ACTIVE:
                # Genuinely external ("user-ends-it"): something already moved this session to
                # a stopping/terminal value this runner didn't itself just set (M2.8's
                # POST /stop with synthesize=true, the default, is the intended source; so is
                # any other future externally-set non-active value). Unlike needs_human, this
                # DOES wrap up.
                await self._finish(view, "external-status-change")
                return RunOnceResult(stopped=True, reason="external-status-change")

            await self._locate_phase(view)
            pending_grant = await self._pending_grant()
            # A seat muted or removed since then does not get its turn back: a seat that could not run would otherwise
            # be asked again on every Resume, however often the person removed it.
            if pending_grant is not None and pending_grant not in view.muted:
                # M2.9: an assignment was durably sent (a Message row) but never got a
                # response -- the process may have died between send() succeeding and either
                # wake_role() being called or the response landing. Checked UNCONDITIONALLY
                # here (not only after a restart) so the same code path covers a real restart
                # and an ordinary transient hiccup mid-loop; the runner never needs to know
                # which case it's in.
                await self._resume_pending_grant(view, pending_grant)
                return RunOnceResult(stopped=False)

            stop_reason = await self._check_stop_conditions(view)
            if stop_reason is not None:
                if stop_reason == "budget-exceeded" and not await self._write_up_fits():
                    # Product-owner-confirmed (M2.10): a budget stop never spends past the cap, also not for the
                    # write-up. _budget_exceeded keeps money back for it, so this is the exception: a turn that cost
                    # far more than the ones before it.
                    await self._end_without_synthesis("budget_exceeded")
                else:
                    await self._finish(view, stop_reason)
                return RunOnceResult(stopped=True, reason=stop_reason)

            if not self._opening_done:
                pending = await self._pending_opening_participant(view)
                if pending is not None:
                    await self._handle_grant(view, Grant(participant=pending, reason="opening"))
                    return RunOnceResult(stopped=False)
                self._opening_done = True
            elif self._mode.floor_policy == "raise-hand":
                # M3.2: a participant added mid-session (after the initial opening pass
                # already completed) still gets one opening-style grant before competing
                # normally -- the opening phase's own purpose (one uninterrupted turn to
                # establish a position) applies identically to someone joining mid-
                # conversation. Round-robin doesn't need this: being inserted into
                # seat_order already guarantees them a turn when the rotation reaches them,
                # so this is raise-hand-only -- see docs/decisions.md.
                late_joiner = await self._pending_opening_participant(view)
                if late_joiner is not None:
                    await self._handle_grant(view, Grant(participant=late_joiner, reason="opening"))
                    return RunOnceResult(stopped=False)

            if self._mode.floor_policy == "round-robin" and view.seat_order and set(view.seat_order) <= view.muted:
                await self._escalate_to_human(view, "every agent is muted or removed. Unmute or add one, then Resume")
                return RunOnceResult(stopped=True, reason=STATUS_NEEDS_HUMAN)

            raised = await self._collect_hand_raises(view) if self._mode.floor_policy == "raise-hand" else []
            decision = self._policy.next(view, raised)
            return await self._dispatch(view, decision)

    async def _dispatch(self, view: ConversationView, decision: FloorDecision | None) -> RunOnceResult:
        if decision is None:
            self._consecutive_quiet_rounds += 1
            return RunOnceResult(stopped=False, quiet=True)
        if isinstance(decision, Grant):
            self._consecutive_quiet_rounds = 0
            await self._handle_grant(view, decision)
            return RunOnceResult(stopped=False)
        if isinstance(decision, Converged):
            await self._finish(view, "converged")
            return RunOnceResult(stopped=True, reason="converged")
        if isinstance(decision, AskHuman):
            await self._escalate_to_human(view, decision.reason)
            return RunOnceResult(stopped=True, reason=STATUS_NEEDS_HUMAN)
        if isinstance(decision, Done):
            await self._finish(view, decision.reason)
            return RunOnceResult(stopped=True, reason=decision.reason)
        if isinstance(decision, Parallel):
            # No M2.6/M2.7 policy produces this. Kept as an explicit "not supported by any
            # built policy" stub for the FloorDecision union to type-check, per the
            # architect's instruction not to write speculative operational logic for it.
            raise NotImplementedError("Parallel floor decisions aren't produced by any built policy yet")
        raise AssertionError(f"unhandled FloorDecision: {decision!r}")

    # ---------------------------------------------------------------- opening pass

    async def _pending_opening_participant(self, view: ConversationView) -> str | None:
        """Opening is floor-policy-agnostic: a single fixed pass through seat_order, in
        order, one uninterrupted turn each, regardless of turn_policy -- raise-hand mode
        does not get a real scored opening; the scorer only starts once every seat has
        spoken. Computed from Turn history (not an in-memory flag) so it survives an
        orchestrator restart mid-opening -- and, since M3.2, so it also correctly finds a
        participant added mid-session (see run_once()'s late-joiner check, which calls this
        again after self._opening_done for raise-hand mode). Muted/removed participants
        (view.muted) never get an opening grant either -- mute is an absolute eligibility
        gate (M3.2, see docs/decisions.md)."""
        if not view.seat_order:
            return None
        async with self._sessionmaker() as session:
            spoken = set((await session.execute(
                select(Agent.role).join(Turn, Turn.speaker_id == Agent.id)
                .where(Turn.session_id == self._session_id)
            )).scalars())
        for participant in view.seat_order:
            if participant not in spoken and participant not in view.muted:
                return participant
        return None

    # ---------------------------------------------------------------- view building

    async def _build_view(self) -> ConversationView:
        if self._pipeline and self._mirror_sync is not None:
            # A relaunched runner (Resume) builds its first view at once; the person's answer may still be only in the log.
            try:
                await self._mirror_sync()
            except Exception:
                log.exception("session %s: mirror sync before building the view failed; continuing", self._session_id)
        async with self._sessionmaker() as session:
            rows = (await session.execute(
                select(SessionAgent, Agent.role)
                .join(Agent, Agent.id == SessionAgent.agent_id)
                .where(SessionAgent.session_id == self._session_id)
                .order_by(SessionAgent.seat_order)
            )).all()
            # Data-integrity expectation on whoever populates SessionAgent (same class of
            # assumption as M2.6's seat_order note): seat_order is non-null and Agent.role
            # is the participant identifier used throughout this runner (matching HandRaise
            # .participant, Grant.participant, FloorPolicy's seat_order entries).
            seat_order = [role for _, role in rows]
            # M3.2: a removed participant folds into the same eligibility filter as a muted
            # one -- FloorPolicy code never needs to distinguish WHY someone's ineligible,
            # only display/data layers do (M3.9's problem, not this one's). Still counted
            # in seat_order (round-robin's next_seat()/RaiseHandFloorPolicy.next() both
            # already filter muted out of the eligible set).
            muted = {role for sa, role in rows if sa.muted or sa.removed_at is not None}

            last_turn = (await session.execute(
                select(Turn).where(Turn.session_id == self._session_id).order_by(Turn.seq.desc()).limit(1)
            )).scalar_one_or_none()
            current_round = last_turn.round if last_turn else 0
            last_speaker = None
            if last_turn is not None:
                agent = await session.get(Agent, last_turn.speaker_id)
                last_speaker = agent.role if agent else None
            last_verdict = parse_verdict(last_turn.content) if (self._pipeline and last_turn is not None) else None
            last_evidence_ok = failure_accepted = False
            sent_back_by = None
            plan_waits = False
            if self._pipeline and last_turn is not None:
                plan_waits = last_verdict == "planned" and await session.scalar(
                    select(SessionRow.plan_approval).where(SessionRow.id == self._session_id)) == "wanted"
                workspace = await session.scalar(select(Task.workspace).join(SessionRow, SessionRow.task_id == Task.id)
                                                 .where(SessionRow.id == self._session_id))
                last_evidence_ok = evidence_ok(last_turn.content, last_turn.tool_calls_json,
                                               (workspace or {}).get("test_command"))
                if last_verdict == "implemented" and changed_nothing(last_turn.tool_calls_json,
                                                                     (workspace or {}).get("test_command")):
                    sent_back_by = await self._sent_back_by(session, last_turn, last_speaker)
                if last_verdict == "pass" and not last_evidence_ok:
                    failure_accepted = await self._failure_accepted(session, last_speaker)
            turns_by_role: dict[str, int] = {}
            consecutive_same_speaker = 0
            if self._pipeline:
                turns_by_role = {role: n for role, n in (await session.execute(
                    select(Agent.role, func.count(Turn.id)).join(Turn, Turn.speaker_id == Agent.id)
                    .where(Turn.session_id == self._session_id).group_by(Agent.role)
                )).all()}
                recent_roles = (await session.execute(
                    select(Agent.role).join(Turn, Turn.speaker_id == Agent.id)
                    .where(Turn.session_id == self._session_id).order_by(Turn.seq.desc()).limit(10)
                )).scalars().all()
                for role in recent_roles:
                    if role != last_speaker:
                        break
                    consecutive_same_speaker += 1

            human_replied = False
            if self._pipeline and last_speaker is not None:
                last_reply_seq = await session.scalar(
                    select(func.max(MessageRow.seq)).where(MessageRow.session_id == self._session_id,
                                                           MessageRow.from_ == last_speaker,
                                                           MessageRow.kind != "assignment"))
                human_replied = bool(await session.scalar(
                    select(func.count()).select_from(MessageRow).where(
                        MessageRow.session_id == self._session_id, MessageRow.from_ == "human",
                        MessageRow.kind == "note", MessageRow.seq > (last_reply_seq or 0))))

            grants_this_window = await self._grants_this_window(session)
            recent_transcript = await self._recent_transcript_lines(session)

        return ConversationView(
            session_id=self._session_id,
            round=current_round,
            seat_order=seat_order,
            muted=muted,
            last_speaker=last_speaker,
            consecutive_quiet_rounds=self._consecutive_quiet_rounds,
            grants_this_window=grants_this_window,
            # Always False: for raise-hand, this runner defines one grant cycle as one
            # round (see the module docstring), so a round never spans more than one
            # policy.next() call -- the one-jump-per-round cap can never be exhausted
            # within a single call. The mechanism stays correct in floor/raise_hand.py for
            # a future round definition spanning multiple grants.
            queue_jumped_this_round=False,
            recent_transcript=recent_transcript,
            last_verdict=last_verdict,
            turns_by_role=turns_by_role,
            consecutive_same_speaker=consecutive_same_speaker,
            last_evidence_ok=last_evidence_ok,
            failure_accepted=failure_accepted,
            plan_waits=plan_waits,
            sent_back_by=sent_back_by,
            human_replied_since_last_turn=human_replied,
        )

    async def _sent_back_by(self, session, last_turn, speaker: str | None) -> str | None:
        """The seat that sent the last speaker back in the turn before, unless a person wrote a note in between: then
        the speaker had something else to go by."""
        before = (await session.execute(
            select(Turn.content, Agent.role).join(Agent, Agent.id == Turn.speaker_id)
            .where(Turn.session_id == self._session_id, Turn.seq < last_turn.seq).order_by(Turn.seq.desc()).limit(1))).first()
        if before is None or before.role == speaker or parse_verdict(before.content) not in ("fail", "changes"):
            return None
        newest = {who: seq for who, seq in (await session.execute(
            select(MessageRow.from_, func.max(MessageRow.seq)).where(
                MessageRow.session_id == self._session_id, MessageRow.kind != "assignment",
                MessageRow.from_.in_(["human", before.role])).group_by(MessageRow.from_))).all()}
        return None if newest.get("human", -1) > newest.get(before.role, -1) else before.role

    async def _accepted_before(self, session, follow_up: dict | None) -> str | None:
        """The test failure that the person let stand in the finished Build this one changes, in the words of its result."""
        if not (follow_up or {}).get("session_id"):
            return None
        change = await session.scalar(
            select(Artifact.content_json).join(SessionRow, SessionRow.id == Artifact.session_id)
            .where(Artifact.session_id == uuid.UUID(follow_up["session_id"]), Artifact.type == "change_set",
                   SessionRow.stop_reason == "build_complete"))
        tests = (change or {}).get("tests") or {}
        return (tests.get("tail") or "")[:2000] if tests.get("exit_code") else None

    async def _failure_accepted(self, session, speaker: str | None) -> bool:
        """Did a person write a note between an earlier test report of this seat and its latest one, or let a failure
        stand in the Build that this one changes? The tester decides whether it is the same failure."""
        row = await session.get(SessionRow, self._session_id)
        if await self._accepted_before(session, row.follow_up) is not None:
            return True
        return await self._note_after_report(session, speaker)

    async def _note_after_report(self, session, speaker: str | None, *, upcoming: bool = False) -> bool:
        """`upcoming`: the seat is about to report again, so any note since its first report counts."""
        replies = (await session.execute(
            select(MessageRow.seq, MessageRow.body).where(MessageRow.session_id == self._session_id,
                                                          MessageRow.from_ == speaker, MessageRow.kind != "assignment")
            .order_by(MessageRow.seq))).all()
        reported = next((seq for seq, body in replies if parse_verdict(body) in ("fail", "pass")), None)
        return reported is not None and bool(await session.scalar(
            select(func.count()).select_from(MessageRow).where(
                MessageRow.session_id == self._session_id, MessageRow.from_ == "human",
                MessageRow.kind == "note", MessageRow.seq > reported,
                *([] if upcoming else [MessageRow.seq < replies[-1][0]]))))

    async def _grants_this_window(self, session) -> dict[str, int]:
        """The speaking-time cap only ever needs the trailing streak of consecutive grants
        to the same participant -- not a lifetime or windowed total."""
        speaker_ids = (await session.execute(
            select(Turn.speaker_id).where(Turn.session_id == self._session_id)
            .order_by(Turn.seq.desc()).limit(_STREAK_LOOKBACK)
        )).scalars().all()
        if not speaker_ids:
            return {}
        streak_id = speaker_ids[0]
        streak = 0
        for speaker_id in speaker_ids:
            if speaker_id != streak_id:
                break
            streak += 1
        agent = await session.get(Agent, streak_id)
        return {agent.role: streak} if agent else {}

    async def _recent_transcript_lines(self, session) -> list[str]:
        turns = (await session.execute(
            select(Turn).where(Turn.session_id == self._session_id)
            .order_by(Turn.seq.desc()).limit(self._config.transcript_window_turns)
        )).scalars().all()
        lines = []
        for t in reversed(turns):
            agent = await session.get(Agent, t.speaker_id)
            speaker = agent.role if agent else str(t.speaker_id)
            lines.append(f"{speaker}: {t.content}")
        return lines

    # ---------------------------------------------------------------- stop conditions

    async def _check_stop_conditions(self, view: ConversationView) -> str | None:
        """Convergence is NOT checked here -- FloorPolicy's Converged decision is the
        trigger for that, handled in _dispatch. The external-status-change ("user-ends-it")
        check happens earlier, in run_once(), since it needs to distinguish a genuine
        external stop from an already-paused needs_human session (see run_once()'s
        docstring comment). This only covers max_rounds, the no-new-arguments staleness
        counter, and the token/cost budget -- callable only once run_once() has confirmed
        the session is still STATUS_ACTIVE."""
        async with self._sessionmaker() as session:
            row = await session.get(SessionRow, self._session_id)

            # M2.12: check if all phases are complete
            if self._mode.phases and (self._phase_index or 0) >= len(self._mode.phases):
                return "phases-complete"

            if self._stop_rules.max_rounds is not None and view.round >= self._stop_rules.max_rounds:
                return "max-rounds"
            # Staleness is a discussion measure (no new argument); a build turn that edits files and runs
            # tests can legitimately add no "argument", so a pipeline never stops on it.
            if not self._pipeline and row.stale_argument_count >= self._stale_limit(view):
                return "no-new-arguments"
            if await self._budget_exceeded(row):
                return "budget-exceeded"
        return None

    def _stale_limit(self, view: ConversationView) -> int:
        """Turns without a new argument that end the discussion. When seats take turns in order, one lap is enough:
        everybody had the chance to add something and nobody did. A third turn between two agents only repeated the
        first. Never below 2, so one short reply cannot end it. Phases have their own limits."""
        limit = self._stop_rules.stale_argument_turns
        if self._mode.floor_policy != "round-robin" or self._mode.phases:
            return limit
        return min(limit, max(2, len([s for s in view.seat_order if s not in view.muted])))

    async def _budget_exceeded(self, row: SessionRow) -> bool:
        """Session.budget is nullable (null = uncapped, skip the check); shape assumed to
        be {"max_tokens": int, "max_cost": float} -- no canonical schema exists for this
        JSONB column yet.

        Only `max_cost` is a HARD stop. `max_tokens` is a suggestion (product-owner decision
        2026-10-09): it is shown against usage in the UI but never ends a session, because a
        token count is a poor proxy for "enough discussion" while dollars are real spend.

        Accuracy is bounded by the self-reported-meta convention (see
        docs/agent-communication-protocol.md's tokens_in/tokens_out/cost section). Usage
        aggregation itself lives in `budget.session_usage` (M3.1, shared with
        `GET /sessions/{id}` so the two never compute this differently)."""
        if not row.budget:
            return False
        max_cost = row.budget.get("max_cost")
        if max_cost is None:
            return False
        usage = await session_usage(self._sessionmaker, self._session_id)
        if usage.cost >= max_cost:
            return True
        # Stop before the turn that would cross the cap, using the average cost of the turns so far, so the
        # cap is a limit and not "the point after which one more turn runs". The first turn is never skipped.
        # The final write-up is part of the budget: without money kept back for it, people paid for a whole
        # discussion and got no answer.
        average = await self._average_turn_cost(usage.cost)
        return average is not None and usage.cost + average + self._write_up_reserve(row, average) > max_cost

    async def _average_turn_cost(self, spent: float) -> float | None:
        """What a turn has cost so far, the moderator's calls around it included. None before the first turn."""
        async with self._sessionmaker() as db:
            turns = await db.scalar(select(func.count()).select_from(Turn)
                                    .where(Turn.session_id == self._session_id, Turn.cost.is_not(None)))
        return spent / turns if turns else None

    @staticmethod
    def _write_up_reserve(row: SessionRow, average: float) -> float:
        """Live, a write-up cost about a third of a turn. A writer picked for the session may be a dearer model."""
        return average * (2 if row.synthesis_model else 1)

    async def _write_up_fits(self) -> bool:
        async with self._sessionmaker() as db:
            row = await db.get(SessionRow, self._session_id)
        usage = await session_usage(self._sessionmaker, self._session_id)
        average = await self._average_turn_cost(usage.cost)
        return average is not None and usage.cost + self._write_up_reserve(row, average) <= row.budget["max_cost"]

    # ---------------------------------------------------------------- hand-raise collection

    @asynccontextmanager
    async def _counting(self):
        """Adds what the moderator's own model call used to the session's ledger, also when the call failed: it was
        paid for. Without this the dollar cap covered only the seats' turns."""
        with spend.collect() as spent:
            try:
                yield
            finally:
                if spent.tokens_in or spent.tokens_out or spent.cost:
                    try:
                        async with self._sessionmaker() as session:
                            session.add(UsageLedger(session_id=self._session_id, turn_id=None, tokens_in=spent.tokens_in,
                                                    tokens_out=spent.tokens_out, cost=spent.cost))
                            await session.commit()
                    except Exception:  # noqa: BLE001 - bookkeeping must not fail the session
                        log.exception("session %s: could not record a moderator call", self._session_id)

    async def _collect_hand_raises(self, view: ConversationView) -> list[HandRaise]:
        personas = await self._current_personas(view.muted)
        async with self._counting():
            scored = await self._scorer.score(view, personas)
        self_reported = await self._self_reported_hand_raises()
        interjected = await self._interjected_addressed_hand_raises()
        merged: dict[str, HandRaise] = {h.participant: h for h in scored}
        merged.update({h.participant: h for h in self_reported})  # explicit signal beats a cheap guess
        merged.update({h.participant: h for h in interjected})  # a human addressing someone wins outright
        return list(merged.values())

    async def _current_personas(self, muted: set[str]) -> list[PersonaBrief]:
        """M3.2: fetched fresh from the current SessionAgent roster every call (not a
        constructor-time snapshot) so a mid-session add is immediately visible to the
        scorer, and a muted/removed participant is never even offered to it -- no reason to
        spend a Haiku call scoring someone who can't be granted the floor regardless of the
        answer."""
        async with self._sessionmaker() as session:
            rows = (await session.execute(
                select(Agent).join(SessionAgent, SessionAgent.agent_id == Agent.id)
                .where(SessionAgent.session_id == self._session_id).order_by(SessionAgent.seat_order)
            )).scalars().all()
        return [PersonaBrief(participant=a.role, role=a.role, stance=a.stance, brief=a.system_prompt or "")
                for a in rows if a.role not in muted]

    async def _interjected_addressed_hand_raises(self) -> list[HandRaise]:
        """M2.8's POST /sessions/{id}/interject: a directed interject (a single, specific
        `to` participant, not a broadcast) synthesizes a HandRaise(reason=ADDRESSED,
        urgency=1.0) into the merge, reusing RaiseHandFloorPolicy's existing
        "addressed wins" rule rather than adding new floor-policy code. A broadcast
        interject (to=["*"] or multiple recipients) addresses no one in particular and
        synthesizes nothing here."""
        async with self._sessionmaker() as session:
            rows = (await session.execute(
                select(MessageRow).where(
                    MessageRow.session_id == self._session_id,
                    MessageRow.from_ == "human",
                    MessageRow.seq > self._last_interject_seq,
                ).order_by(MessageRow.seq)
            )).scalars().all()
        if rows:
            self._last_interject_seq = rows[-1].seq
        hand_raises = []
        for row in rows:
            if len(row.to) == 1 and row.to[0] != "*":
                hand_raises.append(HandRaise(participant=row.to[0], reason=Reason.ADDRESSED, urgency=1.0))
        return hand_raises

    async def _self_reported_hand_raises(self) -> list[HandRaise]:
        """A self-emitted hand-raise Envelope's `body` is HandRaise.model_dump(mode="json")
        -- a wire convention this task had to invent, since the protocol doc's "an agent
        may emit its own hand-raise message" never specified how the structured fields
        (reason, urgency) get encoded into a message body. See docs/decisions.md."""
        async with self._sessionmaker() as session:
            rows = (await session.execute(
                select(MessageRow).where(
                    MessageRow.session_id == self._session_id,
                    MessageRow.kind == "hand-raise",
                    MessageRow.seq > self._last_hand_raise_seq,
                ).order_by(MessageRow.seq)
            )).scalars().all()
        if rows:
            self._last_hand_raise_seq = rows[-1].seq
        hand_raises = []
        for row in rows:
            try:
                hand_raises.append(HandRaise.model_validate(json.loads(row.body)))
            except Exception:
                log.warning("malformed self-reported hand-raise from %s (message_id=%s), ignoring",
                            row.from_, row.message_id)
        return hand_raises

    # ---------------------------------------------------------------- granting the floor

    async def _pending_grant(self) -> str | None:
        """M2.9: detects a Grant whose assignment was durably sent (a "assignment" Message
        row) but has no response yet -- the participant it was addressed to. Looks only at
        the MOST RECENT assignment: once a participant responds (any message with a higher
        seq), that assignment is resolved and the check naturally returns None again until
        the *next* assignment is sent. No new schema: a plain query over the already-mirrored
        Message rows."""
        async with self._sessionmaker() as session:
            last_assignment = (await session.execute(
                select(MessageRow).where(MessageRow.session_id == self._session_id,
                                          MessageRow.kind == "assignment")
                .order_by(MessageRow.seq.desc()).limit(1)
            )).scalar_one_or_none()
            if last_assignment is None:
                return None
            participant = last_assignment.to[0]
            answered = await session.scalar(
                select(MessageRow.message_id).where(
                    MessageRow.session_id == self._session_id,
                    MessageRow.from_ == participant,
                    MessageRow.seq > last_assignment.seq,
                ).limit(1)
            )
        return None if answered else participant

    async def _sync_mirror(self, before: str) -> None:
        """A note the human sent a moment ago may still be only in the message log; the mirror polls on a timer."""
        if self._mirror_sync is None:
            return
        try:
            await self._mirror_sync()
        except Exception:
            log.exception("session %s: mirror sync before %s failed; continuing", self._session_id, before)

    async def _handle_grant(self, view: ConversationView, decision: Grant) -> None:
        participant = decision.participant
        self._retry_note = _RETRY_NOTES.get(decision.reason or "")
        await self._sync_mirror("a grant")
        self._grant_seat = participant
        self._grant_notes = await self._human_notes_for(participant)
        context = await self._build_context(view)
        await self._conversation.send(sender=self._mode.moderator or "moderator", to=[participant],
                                       kind="assignment", body=context)
        await self._wake_await_and_record(view, participant)

    async def _resume_pending_grant(self, view: ConversationView, participant: str) -> None:
        """The assignment was already sent and durably recorded -- do NOT resend it, only
        re-wake. wake_role() is a notification poke, not a stateful "exactly one wake
        credit" mechanism: notifying an already-attentive participant a second time is
        harmless, so always re-waking here (at-least-once delivery against an idempotent
        receiver) is correct whether this is a real restart or an ordinary retry.

        A streamed turn builds its prompt again, so this grant needs its seat and its human notes like a new one:
        what the person wrote while the session was paused is usually the reason they resumed it."""
        await self._sync_mirror("a resumed grant")
        self._grant_seat = participant
        self._grant_notes = await self._human_notes_for(participant, resumed=True)
        await self._wake_await_and_record(view, participant)

    async def _wake_await_and_record(self, view: ConversationView, participant: str) -> None:
        # Span scoped to wake+await+record only -- closes BEFORE _update_rolling_summary(),
        # so moderator.summarize ends up a sibling of this span (both under
        # moderator.run_once), not nested inside it.
        with tracer.start_as_current_span("moderator.grant_wait", attributes={
            "bayto.session_id": str(self._session_id), "bayto.participant": participant,
            "timeout_s": self._config.grant_timeout_seconds,
        }) as span:
            # Subscribe BEFORE waking: a fake/fast/same-process participant can publish its
            # response synchronously inside wake_role() itself (as the tests' FakeSandboxProvider
            # does), and asyncio.Queue holds items for a not-yet-.get()-ing subscriber, but only
            # for subscribers that already exist -- subscribing after wake_role() would race and
            # could miss it.
            queue = self._pubsub.subscribe(bounded=False)  # never drop the reply being awaited
            try:
                streamed = False
                external = None if self._pipeline else await self._external_seat(participant)
                gateway = await self._gateway_model(participant)  # Build too: it runs streamed turns, see _gateway_turn
                if self._pipeline and gateway is None:
                    # Build seats run on Claude or, by opt-in, a gateway model. Another provider has no tools, and
                    # the old path would hand its id to `claude --model`: refuse instead of running something else.
                    other = await self._build_seat_provider_problem(participant)
                    if other:
                        span.set_attribute("outcome", "provider_error")
                        await self._escalate_to_human(view, other)
                        return
                if external is None and self._seat_sandbox is not None:
                    try:
                        self._sandbox = await self._seat_sandbox(participant)
                    except Exception as exc:  # noqa: BLE001
                        log.exception("session %s: no sandbox seat for %s", self._session_id, participant)
                        span.set_attribute("outcome", "no_seat")
                        await self._escalate_to_human(view, f"the sandbox could not be set up for {participant}: {str(exc)[:400]}")
                        return
                if gateway is not None:
                    # A seat on a gateway model (Route A): still `claude -p` in the sandbox, pointed at the gateway for
                    # this seat only. It never goes through wake_role, the local fallback or a retry on another path.
                    try:
                        streamed = await self._gateway_turn(view, participant, gateway)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("session %s: gateway turn for %s failed: %s", self._session_id, participant, type(exc).__name__)
                        span.set_attribute("outcome", "gateway_error")
                        self._pubsub.publish({"type": "turn_error", "data": {"session_id": str(self._session_id), "from": participant}})
                        await self._escalate_to_human(view, f"{participant} could not get an answer from its gateway model {gateway}: {str(exc)[:400]}")
                        return
                if external is not None:
                    # A seat on another provider (OpenAI, Gemini, Ollama): the orchestrator asks it directly, text only.
                    try:
                        streamed = await self._provider_turn(view, participant, external)
                    except ProviderError as exc:
                        span.set_attribute("outcome", "provider_error")
                        self._pubsub.publish({"type": "turn_error", "data": {"session_id": str(self._session_id), "from": participant}})
                        await self._escalate_to_human(view, f"{participant} could not get an answer from its model provider: {exc}")
                        return

                # Only a seat that runs on Claude can run out of Claude's usage. Build (pipeline) seats need tools and
                # history, which the text-only local model cannot give, so for them a limit always pauses for a human.
                claude_seat = external is None and gateway is None
                # With streamed turns no long-lived seat is running to wake, in any mode (see should_start_team).
                can_stream = getattr(self._sandbox_provider, "supports_streaming", False)
                if claude_seat and self._pipeline:
                    # Build: only a gateway model keeps the seat's tools, so the fallback is the opt-in Build one (off by default).
                    build_model = build_fallback_model()
                    cfg = lf.FallbackConfig(bool(build_model), build_model)
                elif claude_seat:
                    cfg = await self._fallback_config()
                else:
                    cfg = lf.FallbackConfig(False, None)
                on_local = await self._fallback_entry(participant) if cfg.usable else None
                hit: LimitHit | None = None
                used_local = False
                response = None

                if on_local is not None and not self._probe_due(on_local):
                    # Claude's reset time has not come yet: do not spend a failing call on it, answer locally.
                    if not await self._local_turn_or_pause(view, participant, cfg, span, hit=None):
                        return
                    used_local = True
                elif claude_seat:
                    self._turn_limit = None
                    if can_stream:
                        # A failed turn is retried as a fresh turn: its fallback must not be a long-lived seat,
                        # whose conversation grows with every wake (about 3.5x the tokens of a fresh turn, measured)
                        # and which could only answer through `crew`.
                        for _attempt in range(2):
                            try:
                                streamed = await self._stream_turn(view, participant)
                            except TurnTimeLimitError as exc:
                                # Never retried: a second attempt could cost another full limit. A person decides.
                                span.set_attribute("outcome", "turn_time_limit")
                                await self._escalate_to_human(view, f"{participant} {exc}")
                                return
                            except Exception as exc:
                                cause = getattr(exc, "cause", None) or f"{type(exc).__name__}: {exc}"
                                n = self._stream_failures.get(participant, (0, ""))[0] + 1
                                if isinstance(exc, SandboxCommandError) and detect_limit_in_text(cause) is None:
                                    self._stream_failures[participant] = (n, cause)
                                log.error("session %s: streaming turn for %s failed (%s in a row): %s",
                                          self._session_id, participant, n, cause[:300], exc_info=n == 1)
                            else:
                                if streamed:
                                    self._stream_failures.pop(participant, None)
                            if streamed or self._turn_limit is not None:
                                break
                        hit = self._turn_limit
                        failures = self._stream_failures.get(participant)
                        if not streamed and hit is None and failures and failures[0] >= 2:
                            span.set_attribute("outcome", "seat_cannot_run")
                            self._pubsub.publish({"type": "turn_error", "data": {"session_id": str(self._session_id), "from": participant}})
                            await self._escalate_to_human(
                                view, f"{participant} could not run its turn {failures[0]} times in a row: {failures[1][:400]}")
                            return
                    if (self._pipeline or can_stream) and not streamed and hit is None:
                        span.set_attribute("outcome", "seat_cannot_run")
                        self._pubsub.publish({"type": "turn_error", "data": {"session_id": str(self._session_id), "from": participant}})
                        reason = ("Build needs streamed turns: set BAYTO_STREAMING_TURNS=1 and restart Bayto"
                                  if not can_stream else "its run ended with an error")
                        await self._escalate_to_human(view, f"{participant} could not run its turn: {reason}")
                        return
                    if not streamed and hit is None:
                        try:
                            await self._sandbox_provider.wake_role(self._sandbox, participant)
                        except SandboxCommandError as e:
                            hit = detect_limit_in_text(e.stderr)
                            if hit is None:
                                raise
                    if hit is None:
                        response = await self._await_response(queue, participant, self._config.grant_timeout_seconds)
                        if response and "body" in response:
                            # Backstop: a seat on the file path has no structured result, only its message.
                            hit = detect_limit_in_text(response["body"])
                else:
                    response = await self._await_response(queue, participant, self._config.grant_timeout_seconds)

                if hit is not None:
                    log.warning("session %s: Claude usage limit hit by %s (%s)", self._session_id, participant, hit.source)
                    if not await self._handle_limit(view, participant, hit, cfg, span):
                        return
                    used_local = True
                if used_local:
                    response = await self._await_response(queue, participant, self._config.grant_timeout_seconds)
                elif response is None and claude_seat and not self._pipeline and not can_stream:
                    # One retry: re-wake (not re-send -- the assignment is already sitting
                    # unread) and wait again, per the architect's "retry the same grant once
                    # more."
                    await self._sandbox_provider.wake_role(self._sandbox, participant)
                    response = await self._await_response(queue, participant, self._config.grant_timeout_seconds)
                if claude_seat and not used_local and response is not None and on_local is not None:
                    await self._back_on_claude(participant, on_local)
            finally:
                self._pubsub.unsubscribe(queue)

            if response is None:
                span.set_attribute("outcome", "timeout")
                last = self._stream_failures.get(participant)
                await self._escalate_to_human(
                    view, f"{participant} did not respond after 2 grants" + (f" (its last run failed: {last[1][:300]})" if last else ""))
                return

            span.set_attribute("outcome", "responded")
            await self._record_turn(view, participant, response)

        await self._update_rolling_summary()

    async def _seat_row(self, participant: str):
        """(seat model, agent model, system prompt, stance) of the seat, or None."""
        async with self._sessionmaker() as session:
            return (await session.execute(
                select(SessionAgent.model, Agent.model, Agent.system_prompt, Agent.stance)
                .join(Agent, Agent.id == SessionAgent.agent_id)
                .where(SessionAgent.session_id == self._session_id, Agent.role == participant,
                       SessionAgent.removed_at.is_(None)))).first()

    async def _external_seat(self, participant: str) -> tuple[str, str, str] | None:
        """(provider id, bare model id, system brief) when this seat runs on a non-Claude HTTP provider, else None.
        A gateway model is not one of these: it still runs `claude` (see `_gateway_model`)."""
        row = await self._seat_row(participant)
        if row is None:
            return None
        model = row[0] or row[1]
        provider, bare = split_model_id(model or "")
        if provider in ("anthropic", "gateway"):
            return None
        return provider, model, self._system_of(row)

    @staticmethod
    def _system_of(row) -> str:
        system = "\n\n".join(x for x in (row[2], f"Stance: {row[3]}" if row[3] else "") if x)
        return system or "You are one participant in a multi-agent discussion."

    async def _gateway_model(self, participant: str) -> str | None:
        """The seat's model id when it is `gateway/<name>`, else None."""
        row = await self._seat_row(participant)
        model = (row[0] or row[1]) if row is not None else None
        return model if model and split_model_id(model)[0] == "gateway" else None

    async def _build_seat_provider_problem(self, participant: str) -> str | None:
        """Why a Build seat's model cannot run, when it is on a provider without tools (OpenAI, Gemini, Ollama)."""
        row = await self._seat_row(participant)
        model = (row[0] or row[1]) if row is not None else None
        provider = split_model_id(model or "")[0]
        if provider in ("anthropic", "gateway"):
            return None
        return f"{participant} is set to {model}, and Build seats can only use Claude models (or, if enabled, gateway models)"

    # ---------------------------------------------------------------- local fallback (per seat)

    async def _fallback_config(self) -> lf.FallbackConfig:
        async with self._sessionmaker() as session:
            task = await session.scalar(
                select(Task).join(SessionRow, SessionRow.task_id == Task.id).where(SessionRow.id == self._session_id))
        return lf.resolve(task.local_fallback if task is not None else None)

    async def _fallback_entry(self, participant: str) -> dict | None:
        async with self._sessionmaker() as session:
            row = await session.get(SessionRow, self._session_id)
            return dict(((row.fallback_state or {}).get(participant)) or {}) or None

    async def _fallback_write(self, participant: str, entry: dict | None) -> None:
        async with self._sessionmaker() as session:
            row = await session.get(SessionRow, self._session_id)
            state = dict(row.fallback_state or {})
            if entry is None:
                state.pop(participant, None)
            else:
                state[participant] = entry
            row.fallback_state = state or None  # a new object, so the JSONB change is saved
            await session.commit()

    @staticmethod
    def _probe_due(entry: dict) -> bool:
        try:
            return datetime.now(timezone.utc) >= datetime.fromisoformat(entry["retry_at"])
        except (KeyError, ValueError, TypeError):
            return True  # an unreadable entry is a reason to ask Claude again, not to stay on the local model

    async def _notice(self, text: str) -> None:
        """One line for the room from the moderator. Best effort: it must never fail a turn."""
        try:
            await self._conversation.send(sender=self._mode.moderator or "moderator", to=["*"], kind="note", body=text)
        except Exception:  # noqa: BLE001
            log.exception("session %s: could not post a notice", self._session_id)

    @staticmethod
    def _when(dt: datetime) -> str:
        far = dt - datetime.now(timezone.utc) > timedelta(hours=20)  # a weekly limit: the time alone would mislead
        return dt.astimezone(timezone.utc).strftime("%b %d, %H:%M UTC" if far else "%H:%M UTC")

    async def _handle_limit(self, view: ConversationView, participant: str, hit: LimitHit,
                            cfg: lf.FallbackConfig, span) -> bool:
        """Claude is out of usage for this seat's turn. With the fallback on (discussion seats only) the turn is retried
        once on the local model and True is returned. Otherwise the session is paused for a human with the reason and
        False is returned: a limit is never retried in a loop."""
        retry_at = hit.retry_at()
        if not cfg.usable:
            span.set_attribute("outcome", "limit_paused")
            if self._pipeline:
                why = (f"Build seats need tools, so they fall back only to a gateway model with tool use: set {BUILD_FALLBACK_VAR}, "
                       "BAYTO_GATEWAY_URL and BAYTO_ALLOW_GATEWAY_BUILD=1 and restart Bayto to turn that on")
            elif cfg.enabled:
                why = f"the local fallback is on but has no model: set one for the task or {lf.ENV_MODEL}"
            else:
                why = "the local model fallback is off for this task"
            reset = f"; it should reset around {self._when(hit.reset_at)}" if hit.reset_at else ""
            await self._escalate_to_human(
                view, f"{participant} could not take its turn because Claude's usage limit was reached{reset} ({why}). "
                      "Resume after the limit resets" + ("" if self._pipeline else ", or turn on the local fallback in the task settings"))
            auto_resume.schedule(self._session_id, retry_at)  # a no-op unless BAYTO_AUTO_RESUME_ON_LIMIT=1
            self._pubsub.publish({"type": "turn_error", "data": {"session_id": str(self._session_id), "from": participant}})
            return False
        previous = await self._fallback_entry(participant)
        await self._fallback_write(participant, {
            "model": cfg.model, "since": (previous or {}).get("since") or datetime.now(timezone.utc).isoformat(),
            "retry_at": retry_at.isoformat()})
        if previous is None:
            await self._notice(
                f"Claude's usage limit was reached. {participant} will answer on the local model {cfg.model} until "
                f"about {self._when(retry_at)}, then try Claude again. Answers from a local model differ in quality "
                "and are marked.")
        audit.emit(action="turn.claude_limit", summary=f"Claude usage limit reached for {participant}",
                   task_id=await self._task_id(), session_id=self._session_id, actor="system",
                   detail={"seat": participant, "message": hit.message, "reset_at": hit.reset_at, "retry_at": retry_at,
                           "source": hit.source, "fallback_model": cfg.model})
        return await self._local_turn_or_pause(view, participant, cfg, span, hit=hit)

    async def _local_turn_or_pause(self, view: ConversationView, participant: str, cfg: lf.FallbackConfig, span,
                                   *, hit: LimitHit | None) -> bool:
        try:
            await self._local_turn(view, participant, cfg.model, hit)
        except ProviderError as exc:
            span.set_attribute("outcome", "local_fallback_error")
            self._pubsub.publish({"type": "turn_error", "data": {"session_id": str(self._session_id), "from": participant}})
            await self._escalate_to_human(
                view, f"{participant} could not take its turn: Claude's usage limit was reached and the local model "
                      f"{cfg.model} did not answer ({exc})")
            return False
        span.set_attribute("outcome", "local_fallback")
        return True

    async def _local_turn(self, view: ConversationView, participant: str, model: str, hit: LimitHit | None) -> None:
        """One turn on the local model through the direct Ollama adapter. The prompt is the same one the Claude path
        gets (task, brief, retrieved passages, recall, summary, human notes): `_build_context`, never the bare
        assignment. Marked in the message meta, the audit trail and a live `message_meta` event."""
        if self._pipeline:
            # A Build seat keeps its tools: the same streamed `claude -p` turn, behind the gateway, for this turn only.
            try:
                await self._gateway_turn(view, participant, f"gateway/{model}")
            except ProviderError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise ProviderError(f"{type(exc).__name__}: {str(exc)[:300]}") from exc
            return
        provider_id, bare = split_model_id(model)
        row = await self._seat_row(participant)
        system = self._system_of(row) if row is not None else "You are one participant in a multi-agent discussion."
        info = get_model(model)
        prompt = await self._build_context(view)
        completion = await provider_for(provider_id).complete(
            model=bare, system=system, prompt=prompt,
            price_in=info.price_in if info else None, price_out=info.price_out if info else None)
        sid = str(self._session_id)
        marker = {"model": model, **({"reason": hit.message[:200]} if hit else {})}
        self._pubsub.publish({"type": "turn_done", "data": {"session_id": sid, "from": participant}})
        env = await self._conversation.send(
            sender=participant, to=[self._mode.moderator or "moderator"], kind="answer", body=completion.text,
            meta={"tokens_in": completion.tokens_in, "tokens_out": completion.tokens_out, "cost": completion.cost,
                  "provider": provider_id, "local_fallback": marker, **self._attachment_meta()})
        self._pubsub.publish({"type": "message_meta", "data": {
            "session_id": sid, "message_id": env.message_id, "from": participant, "meta": {"local_fallback": marker}}})
        audit.emit(action="turn.local_fallback", summary=f"{participant} answered on the local model {model}",
                   task_id=await self._task_id(), session_id=self._session_id, actor="system",
                   subject_type="message", subject_id=env.message_id,
                   detail={"seat": participant, "model": model, "tokens_in": completion.tokens_in,
                           "tokens_out": completion.tokens_out})

    async def _back_on_claude(self, participant: str, entry: dict) -> None:
        """Claude answered a seat that was on the local model: switch it back and say so."""
        await self._fallback_write(participant, None)
        await self._notice(f"Claude is available again. {participant} is back on Claude.")
        audit.emit(action="turn.claude_restored", summary=f"{participant} is back on Claude",
                   task_id=await self._task_id(), session_id=self._session_id, actor="system",
                   detail={"seat": participant, "was_on": entry.get("model"), "since": entry.get("since")})

    async def _task_id(self) -> uuid.UUID | None:
        async with self._sessionmaker() as session:
            return await session.scalar(select(SessionRow.task_id).where(SessionRow.id == self._session_id))

    async def _gateway_turn(self, view: ConversationView, participant: str, model: str) -> bool:
        """One streamed turn of a seat on a gateway model. The gateway environment and the bare model name go to
        this seat's `claude` process only (run_turn's per-seat override). Any problem raises: there is no fallback to
        another model, since a seat quietly answered by a different model than the one chosen is worse than a
        visible failure. A Build seat additionally needs the explicit opt-in (BAYTO_ALLOW_GATEWAY_BUILD=1): it runs the
        same streamed turn as any seat, with the same tool-permission flags from the role's flag file."""
        if self._pipeline and not gateway_build_allowed():
            raise ProviderError(f"Build seats may use a gateway model only when {BUILD_FLAG}=1 is set and Bayto is restarted")
        if not getattr(self._sandbox_provider, "supports_streaming", False):
            raise ProviderError("gateway models need streamed turns: set BAYTO_STREAMING_TURNS=1 and restart Bayto")
        env = gateway_env(model)  # ProviderError when BAYTO_GATEWAY_URL is not set
        if not await self._stream_turn(view, participant, env=env, model=gateway_model_name(model), provider="gateway"):
            raise ProviderError("the turn ended with an error (see the orchestrator log and the gateway's log)")
        return True

    async def _provider_turn(self, view: ConversationView, participant: str, seat: tuple[str, str, str]) -> bool:
        """Ask the seat's own provider for its turn and send the answer like a streamed one. A failure raises
        ProviderError: there is no fallback to another provider, because a seat quietly answered by a different
        model than the one chosen would be worse than a visible failure."""
        provider_id, model, system = seat
        _, bare = split_model_id(model)
        info = get_model(model)
        prompt = await self._build_context(view)
        completion = await provider_for(provider_id).complete(
            model=bare, system=system, prompt=prompt,
            price_in=info.price_in if info else None, price_out=info.price_out if info else None)
        sid = str(self._session_id)
        self._pubsub.publish({"type": "turn_done", "data": {"session_id": sid, "from": participant}})
        await self._conversation.send(
            sender=participant, to=[self._mode.moderator or "moderator"], kind="answer", body=completion.text,
            meta={"tokens_in": completion.tokens_in, "tokens_out": completion.tokens_out, "cost": completion.cost,
                  "provider": provider_id, **self._attachment_meta()})
        return True

    async def _stream_turn(self, view: ConversationView, participant: str, *, env: dict[str, str] | None = None,
                           model: str | None = None, provider: str | None = None) -> bool:
        """Headless live turn: runs the seat's model with the assignment as the prompt and
        publishes `turn_delta` / `turn_tool` / `turn_done` events while it generates. The final
        text is sent as the seat's answer Envelope (tokens and cost in meta) so the normal
        mirror -> `_await_response` -> `_record_turn` path records it. Returns True when the
        answer was sent."""
        sid = str(self._session_id)
        prompt = await self._build_context(view, split=getattr(self._sandbox_provider, "supports_reference", False))
        result: TurnResult | None = None
        tools: list[dict[str, Any]] = []  # kept with the turn, so the final write-up knows who looked at the files
        calls: dict[str, dict[str, Any]] = {}  # the shell commands among them, by call id
        # The override is passed only for a gateway seat, so every other seat calls run_turn exactly as before.
        override = {"env": env, "model": model} if env or model else {}
        if self._reference:
            override["reference"] = self._reference
        limit = self._config.turn_timeout_seconds or turn_time_limit()
        try:
            async with asyncio.timeout(limit) as deadline:
                async for event in self._sandbox_provider.run_turn(self._sandbox, participant, prompt, **override):
                    if isinstance(event, TextDelta):
                        self._pubsub.publish({"type": "turn_delta", "data": {"session_id": sid, "from": participant, "text": event.text}})
                    elif isinstance(event, ToolUse):
                        tools.append({"name": event.name})
                        self._pubsub.publish({"type": "turn_tool", "data": {"session_id": sid, "from": participant, "name": event.name}})
                        if event.id:
                            calls[event.id] = tools[-1]
                    elif isinstance(event, Commands):
                        for call, command in event.started.items():
                            if call in calls:
                                calls[call]["command"] = command[:500]
                        for call, code in event.exit_codes.items():
                            if "command" in calls.get(call, {}):
                                calls[call]["exit_code"] = code
                    elif isinstance(event, TurnResult):
                        result = event
        except TimeoutError as exc:
            if not deadline.expired():
                raise  # a timeout from somewhere inside the turn, not this limit
            self._pubsub.publish({"type": "turn_error", "data": {"session_id": sid, "from": participant}})
            raise TurnTimeLimitError(
                f"did not finish its turn within {limit / 60:g} minutes, so the turn was stopped "
                "(BAYTO_TURN_TIMEOUT_SECONDS sets the limit)") from exc
        if result is None or result.is_error:
            self._turn_limit = result.limit if result is not None else None
            self._pubsub.publish({"type": "turn_error", "data": {"session_id": sid, "from": participant}})
            return False
        self._pubsub.publish({"type": "turn_done", "data": {"session_id": sid, "from": participant}})
        await self._conversation.send(
            sender=participant, to=[self._mode.moderator or "moderator"], kind="answer", body=result.text,
            meta={"tokens_in": result.tokens_in, "tokens_out": result.tokens_out, "cost": result.cost, "tool_calls": tools,
                  **({"provider": provider} if provider else {}), **self._attachment_meta()})
        return True

    async def _task_text(self, *, split: bool = False) -> str:
        """`split`: attachments that are the same on every turn go to `self._reference` instead of into the text.

        The task the group is working on. Seats are fresh `claude -p` runs with no other way to learn
        it: before this was included they were woken with only the rolling summary, answered "nothing in
        my inbox", and every turn was judged to add no new argument (the first live run ended on
        `staleness` after three empty turns)."""
        async with self._sessionmaker() as session:
            row = await session.get(SessionRow, self._session_id)
            task = await session.get(Task, row.task_id)
        if task is None:
            return ""
        lines = [f"Task: {task.title}"]
        if task.brief:
            lines.append(f"Brief: {task.brief}")
        lines.append(f"Expected output: {task.output_type}")
        if task.success_criteria:
            lines.append(f"Success criteria: {task.success_criteria}")
        follow_up = row.follow_up or {}
        if follow_up.get("question"):
            # Next to the task on purpose: the seats and the final write-up both work from this text.
            async with self._sessionmaker() as session:
                answer = await session.scalar(
                    select(Artifact).where(Artifact.session_id == uuid.UUID(row.follow_up["session_id"]),
                                                        Artifact.type == "synthesis").limit(1))
            if answer and answer.content:
                lines.append("The team already worked on this task and " + ("wrote this about its build" if self._pipeline
                                                                           else "gave this answer") + ":\n<earlier_answer>\n"
                             f"{synthesis_text(answer.content)[:FOLLOW_UP_ANSWER_CHARS]}\n</earlier_answer>")
            if self._pipeline:
                lines.append(f"The person now asks for this further change: {row.follow_up['question']}\nThis session is "
                             "only about that change. The branch already has the earlier build's work, so read the files "
                             "as they are now, keep what is there and do not build it again. Plan, test and review the "
                             "new change; the diff against the base branch shows the earlier work as well.")
                async with self._sessionmaker() as session:
                    accepted = await self._accepted_before(session, row.follow_up)
                if accepted is not None:
                    lines.append("In the earlier build the person accepted that some tests fail here. Exactly those failures "
                                 "may stay in this session too, so the tester can report a pass when nothing else fails; "
                                 f"any other failure is a fail. The earlier tester's report ended:\n<earlier_test_report>\n"
                                 f"{accepted}\n</earlier_test_report>")
            else:
                lines.append(f"The person now asks a follow-up question: {row.follow_up['question']}\nThis session is only "
                             "about that question. Answer it directly. Do not go through the whole task again, and say so "
                             "if the question shows that the earlier answer was wrong.")
        if follow_up.get("resumes"):
            lines.append("An earlier session of this build was interrupted before it finished. The branch already has what "
                         "that team had done: maybe some commits, maybe edits that are not committed yet, and nobody has "
                         "checked them. Read the files as they are now, keep what is right, correct what is not and do the "
                         "rest. Edits that are not committed still have to be. Test and review all of it, not only what "
                         "this session adds.")
        ws = task.workspace or {}
        if ws and not self._pipeline:
            lines.append("The project is a git repository. If you have file tools, it is your working directory: read "
                         "the files that matter before you make claims about them. This is a discussion, so nobody "
                         "changes files or runs commands here.")
        elif ws:
            lines.append(f"Workspace: git repository, base branch {ws.get('base_branch', 'main')}; the work of "
                         f"this session is on the branch {build_branch_name(self._session_id)}")
            if ws.get("test_command"):
                lines.append(f"Test command: {ws['test_command']} (the developer and tester may run exactly this, nothing else)")
            if ws.get("allowed_commands"):
                lines.append("Other commands only the developer may run: " + "; ".join(ws["allowed_commands"]))
            lines.append("Permissions are fixed when the session starts. If a command you need is refused, report "
                         "'blocked' naming the command; a chat reply cannot grant it.")
        async with self._sessionmaker() as session:
            attachments = (await session.execute(
                select(TaskAttachment).where(TaskAttachment.task_id == task.id)
                .order_by(TaskAttachment.created_at))).scalars().all()
        shown, self._attachment_report, self._reference = "", [], ""
        if attachments:
            query = await self._attachment_query(task, row.rolling_summary)
            semantic = None
            if task.semantic_retrieval and query:
                # Only what this seat may read, and only when the budget forces a choice of passages: nothing else
                # is ever sent to the embedding provider. Any failure leaves `semantic` None (keyword ranking).
                readable = visible_to(attachments, self._grant_seat)
                if sum(len(a.content) for a in readable) > PROMPT_BUDGET_CHARS:
                    semantic = await semantic_scores(self._sessionmaker, readable, query)
            shown, self._attachment_report = attachment_report(
                attachments, query=query, seat=self._grant_seat, semantic=semantic)
            # Excerpts are chosen anew for every turn, so there is nothing to reuse: they stay in the prompt.
            if shown and split and not any(r["mode"] == "excerpt" for r in self._attachment_report):
                self._reference = shown
                lines.append("The reference material attached to this task is above.")
            elif shown:  # empty when every attachment is hidden from this seat
                lines.append(shown)
        return "\n".join(lines)

    async def _attachment_query(self, task, summary: str | None) -> str | None:
        """What the seat about to speak is working on: its own brief, the task, and the discussion so far. Used only
        to choose which parts of long attachments to show, so a seat reading a contract sees the clauses its role
        cares about. None (show the start of each, as before) when no seat is known."""
        if not self._grant_seat:
            return None
        async with self._sessionmaker() as session:
            agent = (await session.execute(
                select(Agent.stance, Agent.system_prompt)
                .join(SessionAgent, Agent.id == SessionAgent.agent_id)
                .where(SessionAgent.session_id == self._session_id, Agent.role == self._grant_seat))).first()
        parts = [task.title, task.brief or "", task.success_criteria or "", summary or "", *(agent or ())]
        return " ".join(p for p in parts if p)

    async def _human_notes_for(self, participant: str, *, resumed: bool = False) -> str:
        """What the human said since `participant` was last given the floor, as a prompt block ('' if nothing).

        Stateless on purpose: the anchor is the participant's own latest assignment, so a retried turn
        sees the same notes again, a note sent while the participant is mid-turn shows up on its next
        turn, and a resumed session needs no saved state. Computed once per grant (a streamed turn builds
        its prompt a second time, after the assignment exists). A resumed grant's own assignment was already
        sent, so its anchor is the one before it. The mirror is synced
        first (`mirror_sync`), so a note sent only a moment before the grant is not missed."""
        async with self._sessionmaker() as session:
            anchor = await session.scalar(
                select(MessageRow.seq).where(
                    MessageRow.session_id == self._session_id,
                    MessageRow.kind == "assignment",
                    participant == any_(MessageRow.to))
                .order_by(MessageRow.seq.desc()).offset(1 if resumed else 0).limit(1))
            rows = (await session.execute(
                select(MessageRow).where(
                    MessageRow.session_id == self._session_id,
                    MessageRow.from_ == "human",
                    MessageRow.kind == "note",
                    MessageRow.seq > (anchor or 0),
                ).order_by(MessageRow.seq))).scalars().all()
        notes = [r for r in rows if "*" in r.to or participant in r.to][-_MAX_HUMAN_NOTES:]
        if not notes:
            return ""
        lines = ["MESSAGE FROM THE HUMAN running this session. They can see the discussion and are steering it. "
                 "Follow what they say; where it conflicts with the plan so far, it wins, and say so in your reply."]
        for r in notes:
            target = "" if "*" in r.to else " (addressed to you)"
            lines.append(f"> {r.body.strip()[:_MAX_HUMAN_NOTE_CHARS]}{target}")
        lines.append("")
        return "\n".join(lines)

    async def _said_by_the_person(self, session) -> str:
        """The person's messages to everyone, for the write-up ('' if none): the transcript it reads has only the seats'
        turns, so it presented as open what the person had already settled. A message to one seat stays private."""
        bodies = [body for to, body in (await session.execute(
            select(MessageRow.to, MessageRow.body).where(
                MessageRow.session_id == self._session_id, MessageRow.from_ == "human", MessageRow.kind == "note")
            .order_by(MessageRow.seq))).all() if "*" in to][-_MAX_NOTES_IN_WRITE_UP:]
        if not bodies:
            return ""
        return "\n".join(["During the session the person wrote this to everyone, in this order. What they settled here is "
                          "settled: do not present it as open.", *(f"> {b.strip()[:_MAX_HUMAN_NOTE_CHARS]}" for b in bodies)])

    async def _recall_query(self, task_text: str, summary: str | None) -> str | None:
        """What the seat about to speak is working on (same query as for attachments); None when no seat is known."""
        if not self._grant_seat:
            return None
        async with self._sessionmaker() as session:
            task = await session.scalar(
                select(Task).join(SessionRow, SessionRow.task_id == Task.id).where(SessionRow.id == self._session_id))
        return await self._attachment_query(task, summary) if task is not None else None

    async def _recall_sources(self, session, task_id) -> list[Source]:
        """Earlier sessions' shared messages (answers and assignments) and syntheses, newest first, capped. Only
        non-archived sessions of this task; only messages everyone could read (visibility "all"), so a private note
        is never quoted to another seat. Message bodies hold no attachment text, so a role-restricted attachment
        cannot come back through here beyond what a seat said in the shared transcript."""
        earlier = (SessionRow.task_id == task_id, SessionRow.id != self._session_id, SessionRow.archived_at.is_(None))
        msgs = (await session.execute(
            select(MessageRow.from_, MessageRow.kind, MessageRow.body, SessionRow.started_at)
            .join(SessionRow, SessionRow.id == MessageRow.session_id)
            .where(*earlier, MessageRow.kind.in_(RECALL_KINDS), MessageRow.visibility == "all")
            .order_by(MessageRow.created_at.desc()).limit(MAX_MESSAGES_SCANNED))).all()
        syntheses = (await session.execute(
            select(Artifact.content_json, SessionRow.started_at)
            .join(SessionRow, SessionRow.id == Artifact.session_id)
            .where(*earlier, Artifact.type == "synthesis")
            .order_by(SessionRow.started_at.desc().nulls_last()).limit(MAX_SYNTHESES_SCANNED))).all()
        return ([Source(w, f, k, b) for f, k, b, w in msgs if b and b.strip()]
                + [Source(w, "synthesis", "synthesis", synthesis_text(c)) for c, w in syntheses])

    async def _build_context(self, view: ConversationView, *, split: bool = False) -> str:
        task_text = await self._task_text(split=split)
        async with self._sessionmaker() as session:
            row = await session.get(SessionRow, self._session_id)
            summary = row.rolling_summary

            # M5: include summaries of previous sessions for the same task. An archived session is out of the
            # picture on purpose: the person archived it to keep it from steering later sessions.
            prev_sessions = (await session.execute(
                select(SessionRow.id, SessionRow.rolling_summary)
                .where(SessionRow.task_id == row.task_id, SessionRow.id != self._session_id,
                       SessionRow.archived_at.is_(None), SessionRow.rolling_summary.is_not(None))
                .order_by(SessionRow.started_at.desc().nulls_last()).limit(MAX_EARLIER_SUMMARIES)
            )).all()
            prev_summaries = [f"Session {s.id}: {s.rolling_summary[:SUMMARY_CHARS]}" for s in prev_sessions if s.rolling_summary]
            # Passages of those same sessions (never another task's, never an archived one's) that match this seat.
            recall_sources = await self._recall_sources(session, row.task_id)
            if self._pipeline:
                # "Continue as Build": an earlier discussion's final synthesis is the brief to build from
                # (the rolling summary alone drops the decision and the dissent).
                rows = (await session.execute(
                    select(Artifact.content_json, SessionRow.follow_up).join(SessionRow, SessionRow.id == Artifact.session_id)
                    .where(SessionRow.task_id == row.task_id, SessionRow.archived_at.is_(None), Artifact.type == "synthesis",
                           # the write-up of the build this one changes is already in the task text
                           SessionRow.id.not_in([self._session_id, *([uuid.UUID(row.follow_up["session_id"])] if (row.follow_up or {}).get("session_id") else [])]))
                    .order_by(SessionRow.started_at.desc().nulls_last())
                )).all()
                # The answer to a follow-up question is only about that question: go back to the one about the task.
                earlier = []
                for content, follow_up in rows:
                    question = (follow_up or {}).get("question")
                    if question and len(earlier) >= MAX_BUILD_FOLLOW_UPS:
                        continue
                    earlier.append(content)
                    about = f" (newer, only about the follow-up question: {question})" if question else ""
                    prev_summaries.append(f"Earlier synthesis{about}: {json.dumps(content)[:6000]}")
                    if not question:
                        break
                # The newest is given above; older ones stay reachable through recall, within its budget.
                given = {synthesis_text(c) for c in earlier}
                recall_sources = [s for s in recall_sources if s.kind != "synthesis" or s.text not in given]
        recalled = recall_block(recall_sources, await self._recall_query(task_text, summary))
        if recalled:
            prev_summaries.append(recalled)

        if self._pipeline:
            if view.plan_waits and self._grant_seat == view.last_speaker:
                task_text += ("\n\nThe person read your plan and wants it changed; their message is below. Write the whole plan "
                              "again with the changes, not only what is different: the developer works from your last message. "
                              "Say in one line what you changed.")
            async with self._sessionmaker() as session:
                if self._grant_seat and await self._note_after_report(session, self._grant_seat, upcoming=True):
                    # In the turn, not only in the role brief: a team that is already running has the brief it started with.
                    task_text += ("\n\nThe person wrote a note after you had reported on the tests. If it says that a failing "
                                  "test may stay, that decides it: when nothing else fails, report `VERDICT: pass`, name the "
                                  "failing test and quote the note. Bayto shows the result as \"tests did not pass\", so a pass "
                                  "hides nothing. If the note is about something else, judge as usual.")
            return self._pipeline_context(task_text, summary, prev_summaries, view)

        lines = []
        if task_text:
            lines.append("You are taking part in a discussion with other agents. This is the task you are all "
                         "working on; contribute your own view on it, building on what others have said.")
            lines.append(task_text)
            lines.append("")
        if self._mode.seat_prompt_hint:
            # Seats were never told which mode they are in, so a debate was one more friendly discussion.
            lines.append(self._mode.seat_prompt_hint.strip())
            lines.append("")
        if getattr(self._sandbox_provider, "supports_streaming", False):
            lines.append("Your reply itself is your turn: everyone in the discussion reads it, and nothing else you write "
                         "reaches them. Put your whole argument in it, not a note that you sent it. Do not use `crew` or "
                         "`handoff`, even if your brief describes them.")
            lines.append("")
        if self._grant_notes:
            lines.append(self._grant_notes)
        if prev_summaries:
            lines.append("Previous Session Context:")
            lines.extend(prev_summaries)
            lines.append("")

        # M2.12: include current phase in context
        if self._mode.phases and (self._phase_index or 0) < len(self._mode.phases):
            phase = self._mode.phases[self._phase_index or 0]
            lines.append(f"Current Phase: {phase['name']} - {phase.get('description', '')}")
            lines.append("")

        lines.append(f"Rolling summary: {summary or '(none yet)'}")
        lines.append("")
        lines.append("Recent turns:")
        lines.extend(view.recent_transcript)
        return "\n".join(lines)

    def _pipeline_context(self, task_text: str, summary: str | None, prev_summaries: list[str],
                          view: ConversationView) -> str:
        """Build mode turn prompt: the task, the work so far, and the one-line reporting contract the
        pipeline floor policy routes on. The role brief (system prompt) says what the role does."""
        lines = ["You are one step in a build pipeline with other agents. Do your role's job on this task, "
                 "in the shared workspace, and report what you did.", task_text, ""]
        if self._grant_notes:
            lines.append(self._grant_notes)
        if prev_summaries:
            lines += ["Previous Session Context:", *prev_summaries, ""]
        lines += [f"Rolling summary: {summary or '(none yet)'}", "", "Previous steps (full text):", *view.recent_transcript, ""]
        if self._retry_note:
            lines += [f"NOTE: {self._retry_note}", ""]
        lines.append("End your reply with exactly one line of the form `VERDICT: <word>` using the words your role "
                     "brief gives you. The pipeline routes on that line; without it your turn is repeated.")
        return "\n".join(lines)

    async def _await_response(self, queue: asyncio.Queue, participant: str, timeout: float) -> dict | None:
        """Waits up to `timeout` seconds on an already-subscribed queue for a mirrored
        message from `participant`. Push-based via pubsub, not DB polling. Assumes
        `self._pubsub` is already scoped to this session -- MessageMirror is "one instance
        per session's factory directory" (its own docstring), so one MessageMirror+PubSub
        pair per session is the expected wiring; fanning multiple sessions' events onto
        session-scoped queues is orchestrator session-supervisor wiring that M2.8 owns, not
        built here."""
        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return None
            try:
                event = await asyncio.wait_for(queue.get(), timeout=remaining)
            except asyncio.TimeoutError:
                return None
            if event.get("type") == "message" and event.get("data", {}).get("from") == participant:
                return event["data"]

    # ---------------------------------------------------------------- turn recording

    async def _record_turn(self, view: ConversationView, participant: str, envelope_data: dict) -> None:
        meta = envelope_data.get("meta") or {}
        kind = envelope_data.get("kind", "note")
        tokens_in, tokens_out, cost = meta.get("tokens_in"), meta.get("tokens_out"), meta.get("cost")
        if tokens_in is None and tokens_out is None and cost is None:
            log.warning("budget-accuracy degraded: %s's turn in session %s has no "
                        "tokens_in/tokens_out/cost in meta", participant, self._session_id)

        with tracer.start_as_current_span("turn.process", attributes={
            "bayto.session_id": str(self._session_id), "bayto.participant": participant,
            "bayto.round": view.round,
        }) as span:
            async with self._sessionmaker() as session:
                agent_id = await session.scalar(
                    select(Agent.id).join(SessionAgent, SessionAgent.agent_id == Agent.id)
                    .where(SessionAgent.session_id == self._session_id, Agent.role == participant)
                )
                if agent_id is None:
                    raise ValueError(f"no seated Agent with role={participant!r} for session {self._session_id}")
                next_seq = (await session.scalar(
                    select(func.coalesce(func.max(Turn.seq), 0)).where(Turn.session_id == self._session_id)
                )) + 1
                spoke_this_round = bool(await session.scalar(
                    select(func.count(Turn.id)).where(Turn.session_id == self._session_id, Turn.round == view.round,
                                                      Turn.speaker_id == agent_id)))
                round_ = self._round_for_grant(view.round, spoke_this_round)
                turn = Turn(
                    session_id=self._session_id, seq=next_seq, speaker_id=agent_id, round=round_,
                    content=envelope_data.get("body", ""), tool_calls_json=meta.get("tool_calls"),
                    tokens_in=tokens_in, tokens_out=tokens_out, cost=cost,
                )
                session.add(turn)
                await session.flush()

                session.add(UsageLedger(
                    session_id=self._session_id, turn_id=turn.id,
                    tokens_in=tokens_in or 0, tokens_out=tokens_out or 0, cost=cost or 0,
                ))

                if kind == "decision-request":
                    row = await session.get(SessionRow, self._session_id)
                    row.status = STATUS_NEEDS_HUMAN
                    log.info("session %s: decision request received from %s; pausing for human",
                             self._session_id, participant)

                await session.commit()

            span.set_attribute("bayto.turn_id", str(turn.id))
            # Self-reported only: omit entirely rather than estimate when the agent didn't
            # report it (see the "budget-accuracy degraded" warning above).
            if tokens_in is not None:
                span.set_attribute("gen_ai.usage.input_tokens", tokens_in)
            if tokens_out is not None:
                span.set_attribute("gen_ai.usage.output_tokens", tokens_out)
            if cost is not None:
                span.set_attribute("bayto.cost_usd", cost)

        await self._note_attachments(participant, turn.id, envelope_data)
        await self._warn_about_cost(cost)

    def _attachment_meta(self) -> dict:
        """What the seat read of the attachments, for the message meta the room shows. Empty with no attachments."""
        return {"attachments": self._attachment_report} if self._attachment_report else {}

    async def _note_attachments(self, participant: str, turn_id: uuid.UUID, envelope_data: dict) -> None:
        """Audit entry for what this turn's prompt showed of each attachment (names and passage numbers, never text),
        and the same report on the seat's message when the seat wrote it itself (streamed and provider turns carry it
        already), stored and published as a `message_meta` event so the room shows it live. Best effort: it must never fail a recorded turn."""
        report = self._attachment_report
        if not report:
            return
        try:
            async with self._sessionmaker() as session:
                task_id = await session.scalar(select(SessionRow.task_id).where(SessionRow.id == self._session_id))
                message_id = envelope_data.get("message_id")
                message = await session.get(MessageRow, message_id) if message_id else None
                if message is not None and "attachments" not in (message.meta or {}):
                    message.meta = {**(message.meta or {}), "attachments": report}
                    await session.commit()
                    # The message itself reached the room (from the mirror) before it was recorded here, without the
                    # report: tell the room, so the "Read:" note shows live and a reload shows the same thing.
                    self._pubsub.publish({"type": "message_meta", "data": {
                        "session_id": str(self._session_id), "message_id": message_id, "from": participant,
                        "meta": {"attachments": report}}})
            audit.emit(action="turn.attachments", summary=f"{participant} read {len(report)} attachment(s)",
                       task_id=task_id, session_id=self._session_id, actor="system", subject_type="turn", subject_id=turn_id,
                       detail={"seat": participant, "attachments": report})
        except Exception:  # noqa: BLE001
            log.exception("session %s: could not record what %s read of the attachments", self._session_id, participant)


    async def _warn_about_cost(self, turn_cost: float | None) -> None:
        """Posts a short moderator note when a turn, or the running total, is a large share of the dollar budget."""
        try:
            async with self._sessionmaker() as session:
                row = await session.get(SessionRow, self._session_id)
                max_cost = (row.budget or {}).get("max_cost") if row else None
            if not max_cost:
                return
            usage = await session_usage(self._sessionmaker, self._session_id)
            lines = cost_warnings(turn_cost, usage.cost, max_cost, self._total_cost_warned)
            if usage.cost >= _TOTAL_SHARE_WARN * max_cost:
                self._total_cost_warned = True
            if lines:
                await self._conversation.send(sender=self._mode.moderator or "moderator", to=["*"], kind="note",
                                              body="Cost check: " + " ".join(lines))
        except Exception:
            log.exception("session %s: cost warning failed; continuing", self._session_id)

    async def _locate_phase(self, view: ConversationView) -> None:
        """Which phase the next turn belongs to, from the rounds on record, so a restart or a Resume carries on where it
        was. A phase lasts whole rounds: it used to count turns, and with three agents the first phase ended before the
        third had spoken. Past the last phase the index equals their number, which ends the session."""
        if not self._mode.phases:
            return
        done = view.round
        if done and self._mode.floor_policy == "round-robin":
            async with self._sessionmaker() as session:
                spoke = set((await session.execute(
                    select(Agent.role).join(Turn, Turn.speaker_id == Agent.id)
                    .where(Turn.session_id == self._session_id, Turn.round == view.round))).scalars().all())
            if any(seat not in spoke for seat in view.seat_order if seat not in view.muted):
                done -= 1
        index = 0
        for phase in self._mode.phases:
            done -= phase.get("max_rounds", 1)
            if done < 0:
                break
            index += 1
        before, self._phase_index = self._phase_index, index
        if before is not None and before < index < len(self._mode.phases):
            phase = self._mode.phases[index]
            await self._conversation.send(sender=self._mode.moderator or "moderator", to=["*"], kind="note",
                                          body=f"Next step: {phase['name']}. {phase.get('description', '')}".strip())

    def _round_for_grant(self, last_round: int, spoke_this_round: bool) -> int:
        """Round semantics differ by policy (the architect's instruction: let each
        FloorPolicy's projection define its own round counter rather than force one
        universal definition). round-robin: a new round is one full seat-rotation lap,
        i.e. whenever the granted participant already spoke in the current one. (Tying it
        to seat_order[0] meant that muting that seat stopped the count, and max_rounds
        never ended the session.) raise-hand: one grant cycle = one round."""
        if self._mode.floor_policy == "round-robin":
            return last_round + 1 if spoke_this_round else max(last_round, 1)
        return last_round + 1

    # ---------------------------------------------------------------- rolling summary

    async def _update_rolling_summary(self) -> None:
        async with self._sessionmaker() as session:
            row = await session.get(SessionRow, self._session_id)
            new_turns = (await session.execute(
                select(Turn).where(Turn.session_id == self._session_id,
                                    Turn.seq > (row.rolling_summary_through_seq or 0))
                .order_by(Turn.seq)
            )).scalars().all()
            if not new_turns:
                return
            summaries = [await self._to_turn_summary(session, t) for t in new_turns]
            try:
                async with self._counting():
                    result = await self._summarizer.summarize(self._session_id, row.rolling_summary, summaries)
            except Exception:
                # The turns stay unsummarized, so the next call covers them; agents also see the recent turns in full.
                log.exception("session %s: the rolling summary failed; continuing without it", self._session_id)
                return
            row.rolling_summary = result.summary
            row.rolling_summary_through_seq = new_turns[-1].seq
            new = result.has_new_argument and not (
                result.settled and await self._only_refining(session, new_turns[-1].seq))
            row.stale_argument_count = 0 if new else row.stale_argument_count + 1
            await session.commit()
            
            self._pubsub.publish({
                "type": "rolling_summary",
                "data": {"summary": result.summary}
            })

    async def _only_refining(self, session, seq: int) -> bool:
        """When all seats recommend the same course, is what turn `seq` adds only detail? A good agent always finds one
        more condition or date, so "a new argument" alone kept such discussions going to the round limit. Before that
        everybody has had two turns, one to take a position and one to test the others'. An answer to a note from the
        person is never only detail, and phases have their own limits."""
        if self._mode.phases or self._grant_notes:
            return False
        spoken = (await session.execute(
            select(func.count(Turn.id)).select_from(SessionAgent)
            .outerjoin(Turn, (Turn.session_id == SessionAgent.session_id) & (Turn.speaker_id == SessionAgent.agent_id)
                       & (Turn.seq < seq))
            .where(SessionAgent.session_id == self._session_id, SessionAgent.muted.is_(False),
                   SessionAgent.removed_at.is_(None))
            .group_by(SessionAgent.agent_id))).scalars().all()
        return bool(spoken) and min(spoken) >= 2

    async def _to_turn_summary(self, session, turn: Turn) -> TurnSummary:
        agent = await session.get(Agent, turn.speaker_id)
        return TurnSummary(speaker=agent.role if agent else str(turn.speaker_id),
                            content=turn.content, round=turn.round or 0, tools=tools_note(turn.tool_calls_json))

    # ---------------------------------------------------------------- terminal actions

    async def _escalate_to_human(self, view: ConversationView, reason: str) -> None:
        """Pauses the loop and marks the session needs_human. Persisting a structured
        AskHuman event and building the actual human-notification/response channel are out
        of scope (architect: "exact shape is a minor implementation detail" / "do NOT
        build the human-notification/response channel") -- Session.status is the durable
        signal for now."""
        async with self._sessionmaker() as session:
            row = await session.get(SessionRow, self._session_id)
            row.status = STATUS_NEEDS_HUMAN
            await session.commit()
        log.warning("session %s needs human: %s", self._session_id, reason)
        # Say why in the transcript too, so the person sees it in the room, not only in the server log.
        try:
            await self._conversation.send(sender=self._mode.moderator or "moderator", to=["*"], kind="note",
                                          body=f"Paused: {reason}. The work done so far is kept.")
        except Exception:
            log.exception("session %s: could not post the pause reason to the transcript", self._session_id)

    async def _finish(self, view: ConversationView, reason: str) -> None:
        log.info("session %s finishing: %s", self._session_id, reason)
        async with self._sessionmaker() as session:
            row = await session.get(SessionRow, self._session_id)
            all_turns_rows = (await session.execute(
                select(Turn).where(Turn.session_id == self._session_id).order_by(Turn.seq)
            )).scalars().all()
            all_turns = [await self._to_turn_summary(session, t) for t in all_turns_rows]
            hint = self._mode.synthesis_prompt_hint
            self._grant_seat = None  # the write-up is no seat's turn: only open attachments go in
            task_text = await self._task_text()
            if task_text:  # so the artifact answers the task, in the output type that was asked for
                hint = f"{hint}\n\n{task_text}" if hint else task_text
            said = await self._said_by_the_person(session)
            if said:
                hint = f"{hint}\n\n{said}" if hint else said
            extra = {"model": row.synthesis_model} if row.synthesis_model else {}  # the session's own writer, if set
            try:
                async with self._counting():
                    result = await self._synthesizer.synthesize(
                        view, row.rolling_summary or "", all_turns,
                        synthesis_prompt_hint=hint, **extra,
                    )
            except Exception as exc:  # noqa: BLE001
                # Failing the session here threw away finished work: a Build could not even show its change set.
                log.exception("session %s: the final synthesis failed", self._session_id)
                again = ("End it again" if reason == "external-status-change" else "Resume") + " to try once more"
                await self._escalate_to_human(view, f"the session is over, but its agent could not write the final summary "
                                                    f"({type(exc).__name__}: {str(exc)[:300]}). {again}")
                return

            # A session that was continued with a higher budget has results from its first ending: these replace them.
            await session.execute(delete(Artifact).where(Artifact.session_id == self._session_id))
            session.add(Artifact(session_id=self._session_id, type="synthesis",
                                  content_json=result.content_json, content_text=json.dumps(result.content_json),
                                  source_turn_ids=result.source_turn_ids))
            if self._pipeline:
                await self._add_change_set(session, reason, all_turns_rows, result.content_json)
            if result.minority_report is not None:
                session.add(Artifact(session_id=self._session_id, type="minority_report",
                                      content_json=result.minority_report,
                                      content_text=json.dumps(result.minority_report),
                                      source_turn_ids=result.source_turn_ids))

            row.status = STATUS_FINISHED
            row.stop_reason = _STOP_REASON_VALUES.get(reason, reason)
            row.ended_at = datetime.now(timezone.utc)
            await self._record_end(session, row, synthesized=True)
            await session.commit()

    async def _record_end(self, session, row, *, synthesized: bool) -> None:
        """The audit-trail entry for a finished session, written in the same commit as the status change."""
        spent = await session.scalar(select(func.coalesce(func.sum(UsageLedger.cost), 0)).where(UsageLedger.session_id == self._session_id))
        audit.emit(action="session.ended", summary=f"Session ended ({row.stop_reason})",
                           task_id=row.task_id, session_id=self._session_id, actor="system", subject_type="session",
                           subject_id=self._session_id,
                           detail={"stop_reason": row.stop_reason, "synthesized": synthesized, "cost": float(spent or 0)})

    async def _add_change_set(self, session, reason: str, turn_rows, synthesis: dict) -> None:
        """Build mode: attach the `change_set` artifact read from the repo's branch. Best effort: a git
        problem must never stop the session from finishing, so it is logged and skipped."""
        try:
            row = await session.get(SessionRow, self._session_id)
            task = await session.get(Task, row.task_id)
            if not (task and task.workspace):
                return
            turns, tester_calls = [], None
            for t in turn_rows:
                agent = await session.get(Agent, t.speaker_id)
                turns.append((agent.role if agent else "", t.content or ""))
                if turns[-1][0].endswith("tester"):
                    tester_calls = t.tool_calls_json
            content = await asyncio.to_thread(
                build_change_set, workspace=task.workspace, session_id=self._session_id,
                stop_reason=_STOP_REASON_VALUES.get(reason, reason), turns=turns,
                summary=(synthesis or {}).get("summary") if isinstance(synthesis, dict) else None,
                decisions=synthesis.get("decisions") if isinstance(synthesis, dict) else None,
                guard_file=self._git_guard_file, tester_calls=tester_calls)
            if content is not None:
                await session.execute(delete(Artifact).where(Artifact.session_id == self._session_id,
                                                              Artifact.type == "change_set"))
                session.add(Artifact(session_id=self._session_id, type="change_set", content_json=content,
                                      source_turn_ids=[t.id for t in turn_rows]))
        except Exception:
            log.exception("session %s: could not build the change set", self._session_id)

    async def _end_without_synthesis(self, stop_reason: str) -> None:
        """The stop triggers that must NOT run the Synthesizer: M2.8's /stop with
        synthesize=false, and M2.10's budget-exceeded (see run_once())."""
        log.info("session %s ending without synthesis: %s", self._session_id, stop_reason)
        async with self._sessionmaker() as session:
            row = await session.get(SessionRow, self._session_id)
            if self._pipeline and stop_reason == "budget_exceeded":
                # The branch and its commits exist, and reading them costs nothing.
                turns = (await session.execute(
                    select(Turn).where(Turn.session_id == self._session_id).order_by(Turn.seq))).scalars().all()
                await self._add_change_set(session, stop_reason, turns, {})
            row.status = STATUS_FINISHED
            row.stop_reason = stop_reason
            row.ended_at = datetime.now(timezone.utc)
            await self._record_end(session, row, synthesized=False)
            await session.commit()
