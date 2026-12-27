"""Session runtime wiring (M2.8): launches a ModeratorRunner -- and the MessageMirror it
depends on to ever see a participant's response -- for one session, tracked in in-process
registries.

Factored into one small reusable function per the architect's M2.9-boundary note:
POST /sessions/{id}/start calls `launch_runner(...)`; a later M2.9 app-startup
reconciliation routine (not built here) can call the SAME function for every
`status == "active"` session found at boot, re-attaching without inlining this logic at
either call site. Two M2.7 decisions already help that resume story: ModeratorRunner
recomputes its ConversationView from Turn/SessionAgent rows rather than hidden state, and
the rolling summary is persisted on Session -- a freshly launched runner after a restart
isn't starting from nothing.

Wiring this needed two pieces the M2.4-M2.7 design left unspecified, both disclosed in
docs/decisions.md: (1) nothing before this task ever actually ran a MessageMirror loop, so
`launch_runner` starts one per session alongside the runner -- without it,
ModeratorRunner._await_response's pubsub wait would never see anything in production, only
in tests that call `mirror.poll_once()` by hand; (2) each session gets its OWN `PubSub`
instance (not one shared across sessions), matching M2.7's `_await_response` docstring
assumption ("one MessageMirror+PubSub pair per session") -- `SessionRuntime` is the
registry the SSE endpoint and the interject endpoint use to find a running session's
`PubSub`/`OrchestratorConversation`.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from acp.transport import FileTransport
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from .. import audit
from ..conversation import OrchestratorConversation
from ..floor import PipelineFloorPolicy, RaiseHandFloorPolicy, RoundRobinFloorPolicy, StopRulesConfig
from ..floor.scorer import HandRaiseScorer
from ..mirror import MessageMirror
from ..build_policy import MESSAGING_DENY, build_seat_tools, discussion_tools
from ..git_guard import adopt_baseline, restore_before_resume, save_baseline
from ..workspace import build_branch_name, discussion_repo, prepare_branch
from ..models import Agent, Mode, Session, SessionAgent, Task, TaskAttachment
from ..moderator import ModeratorRunner, Summarizer, Synthesizer
from ..modes_registry import resolve_mode
from ..pubsub import PubSub
from ..sandbox.provider import SandboxProvider, SeatSpec
from ..sandbox.provision import seat_permissions

log = logging.getLogger(__name__)

# Why a session failed to start, kept in memory so the API/UI can show it (cleared on restart).
session_failures: dict[uuid.UUID, str] = {}
# What a starting session is doing right now, so a slow start is visible instead of silent.
session_stages: dict[uuid.UUID, str] = {}
_stage_started: dict[uuid.UUID, float] = {}  # time.monotonic() at which the current stage began


def set_stage(session_id: uuid.UUID, stage: str) -> None:
    session_stages[session_id] = stage
    _stage_started[session_id] = time.monotonic()
    log.info("session %s: %s", session_id, stage)


def clear_stage(session_id: uuid.UUID) -> str | None:
    """Forget the start-up stage; returns what it was."""
    _stage_started.pop(session_id, None)
    return session_stages.pop(session_id, None)


def stage_seconds(session_id: uuid.UUID) -> int | None:
    """How long the current start-up stage has been running (a duration, so the browser's clock does not matter)."""
    started = _stage_started.get(session_id)
    return None if started is None else int(time.monotonic() - started)


_REPO_ROOT = Path(__file__).resolve().parents[4]


def scrub_failure(text: str) -> str:
    """The failure reason is shown to whoever can reach the API (there is no auth yet), and it can
    contain a script's raw output. Replace absolute host paths -- the repo, the home directory, any
    /Users/<name> or /home/<name> -- so it explains what failed without disclosing the machine's
    layout. The full, unscrubbed error is still in the server log."""
    for real, placeholder in ((str(_REPO_ROOT), "<repo>"), (str(Path.home()), "~")):
        if real and real != "/":
            text = text.replace(real, placeholder)
    return re.sub(r"/(?:Users|home)/[^/\s:]+", "/<user>", text)


RETIRE_GRACE_SECONDS = 180.0


async def _retire_runtime(runtime: "SessionRuntime", grace: float = RETIRE_GRACE_SECONDS) -> None:
    """Stop a session's previous runner (if still running) and its mirror, and wait until both are gone.

    A paused runner winds down after the turn it is in the middle of. Cancelling it mid-turn threw that
    turn away and left a half-delivered assignment for the new runner to trip over, so give it `grace`
    seconds to finish by itself (its mirror must keep running meanwhile, to record the reply) and only
    then cancel what is left."""
    if not runtime.runner_task.done():
        try:
            await asyncio.wait_for(asyncio.shield(runtime.runner_task), timeout=grace)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001 - a crashed old runner is already handled elsewhere
            pass
    tasks = [runtime.mirror_task]
    if not runtime.runner_task.done():
        tasks.append(runtime.runner_task)
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


# Statuses a crashed runner may be moved out of; anything else (finished, cancelled, failed...) is
# already a final answer and must not be overwritten.
_CRASHABLE = ("starting", "active", "stopping", "cancelling")
_failure_tasks: set[asyncio.Task] = set()  # strong refs: the loop only keeps weak ones


_cleanup_tasks: set[asyncio.Task] = set()  # strong refs to mirror-release tasks


async def _stop_mirror_after_run(mirror, mirror_task: asyncio.Task) -> None:
    """Once a runner has ended (finished, stopped, paused, crashed) its mirror has nothing left to
    watch. Stop the poll loop, then do one last poll so replies written just before the end are still
    recorded and published. Without this every finished session leaked a polling task until restart."""
    mirror_task.cancel()
    await asyncio.gather(mirror_task, return_exceptions=True)
    try:
        await mirror.poll_once()
    except Exception:
        log.exception("final mirror poll failed")


def is_reachable(session_runtimes: dict, row: Session) -> bool:
    """Can the person still say something to this session? While it runs, and while it is paused, also after a restart
    of Bayto, when a paused session has no runtime until it is resumed."""
    return row.status == "needs_human" or (row.status in _CRASHABLE and row.id in session_runtimes)


async def tell_session(session_runtimes: dict, sessionmaker: async_sessionmaker, session_id: uuid.UUID, *,
                       to: list[str], body: str):
    """Put a note from the person in the session's log. A paused session's message files are written directly when it has
    no runtime; and since nothing copies them to the database while no runner is alive, that is done here, so the note
    is in the transcript now and not only after Resume."""
    runtime = session_runtimes.get(session_id)
    if runtime is not None:
        conversation, pubsub = runtime.conversation, getattr(runtime, "pubsub", None)
    else:
        async with sessionmaker() as db:
            row = await db.get(Session, session_id)
            mode = resolve_mode((await db.get(Mode, row.mode_id)).name)
        session_dir = factory_root() / str(session_id)
        session_dir.mkdir(parents=True, exist_ok=True)
        conversation, pubsub = OrchestratorConversation.create(
            conversation_id=str(session_id), factory_dir=session_dir, mode=mode), None
    env = await conversation.send(sender="human", to=to, kind="note", body=body)
    runner = getattr(runtime, "runner_task", None)
    if runtime is None or (runner is not None and runner.done()):
        try:
            await MessageMirror(FileTransport(factory_root() / str(session_id)), sessionmaker, pubsub,
                                session_id=session_id).poll_once()
        except Exception:  # the note is saved in the log; the next Resume copies it
            log.exception("session %s: could not mirror a note", session_id)
    return env


async def restore_git_settings(session_id: uuid.UUID, sessionmaker: async_sessionmaker) -> None:
    """A Build ended without its result being written, which is where changes to git's own settings are normally undone.
    Undo them now: the person may use git next, or start another Build, whose new baseline would accept them.
    Best effort: a problem here must not get in the way of marking the session."""
    try:
        guard_file = factory_root() / str(session_id) / "git-guard.json"
        if not guard_file.exists():
            return
        async with sessionmaker() as db:
            row = await db.get(Session, session_id)
            task = await db.get(Task, row.task_id) if row else None
        repo = ((task.workspace if task else None) or {}).get("repo_path")
        changes = await asyncio.to_thread(restore_before_resume, repo, guard_file) if repo else []
        if changes:
            log.warning("session %s: undid changes to git's settings: %s", session_id, "; ".join(changes))
    except Exception:
        log.exception("session %s: could not check git's settings", session_id)


def _on_runner_done(task: asyncio.Task, session_id: uuid.UUID, sessionmaker: async_sessionmaker) -> None:
    """A ModeratorRunner that dies with an exception used to vanish: the exception was only logged when
    the task was garbage-collected, and the session stayed `active` forever with no turns. Record it
    on the session instead, so the room and the API show a failed session and why."""
    if task.cancelled() or task.exception() is None:
        return
    exc = task.exception()
    log.error("session %s: moderator runner crashed", session_id, exc_info=exc)
    session_failures[session_id] = scrub_failure(f"while running: {type(exc).__name__}: {exc}")[:600]

    async def mark_failed() -> None:
        async with sessionmaker() as db:
            row = await db.get(Session, session_id)
            if row is not None and row.status in _CRASHABLE:
                row.status = "failed"
                row.failure_reason = session_failures.get(session_id)
                audit.emit(action="session.failed", summary="The session stopped on an error",
                                   task_id=row.task_id, session_id=session_id, actor="system",
                                   subject_type="session", subject_id=session_id,
                                   detail={"reason": session_failures.get(session_id)})
                await db.commit()
        await restore_git_settings(session_id, sessionmaker)

    t = asyncio.get_running_loop().create_task(mark_failed())
    _failure_tasks.add(t)
    t.add_done_callback(_failure_tasks.discard)


async def _attachment_names(db, task_id) -> list[dict]:
    rows = (await db.execute(select(TaskAttachment.kind, TaskAttachment.name).where(TaskAttachment.task_id == task_id)
                             .order_by(TaskAttachment.created_at))).all()
    return [{"kind": k, "name": n} for k, n in rows]


DEFAULT_FACTORY_ROOT = Path(__file__).resolve().parents[2] / ".sessions"


def factory_root() -> Path:
    return Path(os.environ.get("BAYTO_FACTORY_ROOT", DEFAULT_FACTORY_ROOT))


@dataclass
class SessionRuntime:
    """What the REST API needs to reach back into a running session: the interject
    endpoint sends through `conversation`, the SSE endpoint tails `pubsub`."""

    conversation: OrchestratorConversation
    pubsub: PubSub
    mirror_task: asyncio.Task
    runner_task: asyncio.Task


def should_start_team(sandbox_provider) -> bool:
    """Whether the sandbox's long-lived seats need to run. A streamed turn is a fresh `claude -p` that reads only files
    the launcher already put in the sandbox (roles, tool flags, team.tsv), and its seat may not use `crew` or `handoff`,
    so nothing ever wakes a seat. Starting them costs a process boot and one model call per seat, plus up to two minutes
    of acknowledgement waiting each."""
    return not getattr(sandbox_provider, "supports_streaming", False)


async def _seat_specs(sessionmaker: async_sessionmaker, session_id: uuid.UUID, workspace: dict | None) -> list[SeatSpec]:
    """One spec per agent currently in the session."""
    async with sessionmaker() as db:
        rows = (await db.execute(
            select(SessionAgent, Agent).join(Agent, Agent.id == SessionAgent.agent_id)
            .where(SessionAgent.session_id == session_id, SessionAgent.removed_at.is_(None))
            .order_by(SessionAgent.seat_order)
        )).all()
    seats = []
    for sa, a in rows:
        tools, deny = build_seat_tools(a.role or a.name, tuple(a.tools or ()), workspace)
        seats.append(SeatSpec(
            role=a.role or a.name, name=a.name,
            brief="\n\n".join(x for x in (a.system_prompt, f"Stance: {a.stance}" if a.stance else "") if x),
            model=sa.model or a.model, tools=tools, deny=deny))
    return seats


async def launch_runner(
    session_id: uuid.UUID,
    *,
    sessionmaker: async_sessionmaker,
    sandbox_provider: SandboxProvider,
    summarizer: Summarizer,
    synthesizer: Synthesizer,
    scorer_factory: Callable[[], HandRaiseScorer],
    running_sessions: dict[uuid.UUID, asyncio.Task],
    session_runtimes: dict[uuid.UUID, SessionRuntime],
    root: Path | None = None,
) -> None:
    """Does the real work of /start: create the sandbox, start the team, build the
    conversation + runner, register both, flip Session.status to "active", then launch the
    mirror and runner loops. Any failure here (including mode re-validation) marks the
    session "failed" rather than leaving it stuck at "starting" forever -- this runs inside
    a background asyncio.Task, so an uncaught exception would otherwise just vanish into
    asyncio's default exception logging with no visible effect on Session.status."""
    try:
        async with sessionmaker() as db:
            session_row = await db.get(Session, session_id)
            mode_row = await db.get(Mode, session_row.mode_id)
            task_id = session_row.task_id
            follow_up = session_row.follow_up or {}
            # Only the wrap-up is left (the person ended it): no agent speaks again, so no sandbox or branch is needed.
            winding_down = session_row.status in ("stopping", "cancelling")
            workspace = (await db.get(Task, task_id)).workspace

        mode_config = resolve_mode(mode_row.name)  # re-validated here; the eager POST /sessions
                                                    # check doesn't guarantee the file is unchanged

        set_stage(session_id, "creating the sandbox")
        session_dir = (root or factory_root()) / str(session_id)
        session_dir.mkdir(parents=True, exist_ok=True)
        repo_path = None
        guard_file = None
        if winding_down:
            guard_file = session_dir / "git-guard.json"
            guard_file = guard_file if guard_file.exists() else None
        elif mode_config.floor_policy == "pipeline" and workspace and workspace.get("repo_path"):
            # Build mode: put the repository on the session's branch before the sandbox mounts it.
            repo_path = workspace["repo_path"]
            set_stage(session_id, "creating the build branch")
            # Baseline of git's own config and hooks, kept outside the repo; a resume keeps the first one, and puts it
            # back before the host runs any git command there.
            guard_file = session_dir / "git-guard.json"
            if follow_up.get("resumes"):
                adopt_baseline(session_dir.parent / follow_up["resumes"] / "git-guard.json", guard_file)
            await asyncio.to_thread(restore_before_resume, repo_path, guard_file)
            await asyncio.to_thread(prepare_branch, repo_path, workspace.get("base_branch") or "main",
                                    build_branch_name(session_id),
                                    **{key: build_branch_name(follow_up[field])
                                       for key, field in (("earlier", "session_id"), ("interrupted", "resumes"))
                                       if follow_up.get(field)})
            await asyncio.to_thread(save_baseline, repo_path, guard_file)
            set_stage(session_id, "creating the sandbox")
        elif mode_config.floor_policy != "pipeline":
            repo_path = await asyncio.to_thread(discussion_repo, workspace)

        async def session_seats() -> list[SeatSpec]:
            seats = await _seat_specs(sessionmaker, session_id, workspace)
            if mode_config.floor_policy == "pipeline":
                return seats
            # Without streamed turns a seat can only answer through `crew`, so it keeps it there.
            quiet = MESSAGING_DENY if getattr(sandbox_provider, "supports_streaming", False) else ()
            return [replace(s, tools=discussion_tools(s.tools), deny=tuple(dict.fromkeys((*s.deny, *quiet))))
                    for s in seats]

        async def team_sandbox(seats: list[SeatSpec], stage: Callable[[str], None]):
            """The task's sandbox with these seats in it, rebuilt if it was made for others."""
            sandbox = await sandbox_provider.create(
                task_id, name=f"sbx-{task_id}", seats=seats, **({"workspace": repo_path} if repo_path else {}))
            stage("checking the claude login inside the sandbox")
            await sandbox_provider.check_login(sandbox)
            stage("giving the session a clean team inbox")
            await sandbox_provider.begin_session(sandbox, session_id)
            if should_start_team(sandbox_provider):
                stage("starting the agent team in the sandbox")
                await sandbox_provider.start_team(sandbox)
            else:
                log.info("session %s: turns are fresh streamed runs, so the long-lived seats are not started", session_id)
            return sandbox

        seats = await session_seats()
        sandbox = None if winding_down else await team_sandbox(seats, lambda text: set_stage(session_id, text))
        seated = {s.role for s in seats}

        async def seat_sandbox(role: str):
            """Called before a seat's turn. An agent added while the session runs has no seat in the sandbox yet, so it is
            rebuilt with the current roster. Between turns nothing runs in it, and the repository is on the host."""
            nonlocal sandbox, seated
            if role not in seated:
                current = await session_seats()
                log.info("session %s: rebuilding the sandbox to seat %s", session_id, role)
                sandbox = await team_sandbox(current, lambda _text: None)
                seated = {s.role for s in current}
            return sandbox

        clear_stage(session_id)

        transport = FileTransport(session_dir)
        pubsub = PubSub()
        conversation = OrchestratorConversation.create(conversation_id=str(session_id),
                                                        factory_dir=session_dir, mode=mode_config)
        mirror = MessageMirror(transport, sessionmaker, pubsub, session_id=session_id)

        if mode_config.floor_policy == "raise-hand":
            policy = RaiseHandFloorPolicy(StopRulesConfig.from_mode(mode_config))
            scorer = scorer_factory()
        elif mode_config.floor_policy == "pipeline":
            policy = PipelineFloorPolicy(mode_config.route,
                                         max_fix_cycles=StopRulesConfig.from_mode(mode_config).max_fix_cycles,
                                         require_evidence=set(StopRulesConfig.from_mode(mode_config).require_evidence))
            scorer = None
        else:
            policy = RoundRobinFloorPolicy()
            scorer = None

        runner = ModeratorRunner(
            session_id=session_id, sessionmaker=sessionmaker, conversation=conversation,
            sandbox_provider=sandbox_provider, sandbox=sandbox, mode=mode_config, policy=policy,
            stop_rules=StopRulesConfig.from_mode(mode_config), pubsub=pubsub,
            summarizer=summarizer, synthesizer=synthesizer, scorer=scorer,
            git_guard_file=guard_file,
            mirror_sync=mirror.poll_once,
            seat_sandbox=seat_sandbox,
        )

        async with sessionmaker() as db:
            row = await db.get(Session, session_id, with_for_update=True)
            if row.status not in _CRASHABLE:
                # Ended or paused by the person while this was starting up: that decision stands.
                log.info("session %s is %s, so its runner is not started", session_id, row.status)
                return
            if row.status not in ("stopping", "cancelling"):  # those keep their status: the runner only winds them down
                row.status = "active"
            row.started_at = row.started_at or datetime.now(timezone.utc)  # a relaunch is not a new start
            seat_log = []
            for seat in seats:
                allow, deny = seat_permissions(seat)
                seat_log.append({"role": seat.role, "name": seat.name, "model": seat.model, "allowed": allow, "denied": deny})
            if not winding_down:
                audit.emit(action="session.started", summary=f"Session started with {len(seat_log)} seats",
                                   task_id=task_id, session_id=session_id, actor="system", subject_type="session",
                                   subject_id=session_id,
                                   detail={"mode": mode_row.name, "seats": seat_log,
                                           "workspace": (workspace or {}).get("repo_path"),
                                           "attachments": await _attachment_names(db, task_id)})
            await db.commit()

        # A relaunch (Resume, or restart reconciliation) must retire the previous runtime first. Its
        # mirror polls the same message files and kept running after its runner ended; two mirrors race
        # to record each reply, and only the one that wins publishes it -- so the NEW runner could wait
        # out its whole grant timeout for an answer the old mirror had already swallowed.
        previous = session_runtimes.get(session_id)
        if previous is not None:
            await _retire_runtime(previous)

        mirror_task = asyncio.create_task(mirror.run_forever())
        runner_task = asyncio.create_task(runner.run())
        runner_task.add_done_callback(lambda t: _on_runner_done(t, session_id, sessionmaker))

        def _release_mirror(_t: asyncio.Task) -> None:
            t = asyncio.get_running_loop().create_task(_stop_mirror_after_run(mirror, mirror_task))
            _cleanup_tasks.add(t)
            t.add_done_callback(_cleanup_tasks.discard)

        runner_task.add_done_callback(_release_mirror)
        running_sessions[session_id] = runner_task
        session_runtimes[session_id] = SessionRuntime(conversation=conversation, pubsub=pubsub,
                                                        mirror_task=mirror_task, runner_task=runner_task)
    except Exception as exc:
        log.exception("session %s failed to start", session_id)
        stage = clear_stage(session_id) or "setup"
        session_failures[session_id] = scrub_failure(f"while {stage}: {type(exc).__name__}: {exc}")[:600]
        async with sessionmaker() as db:
            row = await db.get(Session, session_id)
            if row is not None:
                row.status = "failed"
                row.failure_reason = session_failures.get(session_id)
                audit.emit(action="session.failed", summary="The session failed to start",
                                   task_id=row.task_id, session_id=session_id, actor="system",
                                   subject_type="session", subject_id=session_id,
                                   detail={"reason": session_failures.get(session_id)})
                await db.commit()
