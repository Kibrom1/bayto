"""SandboxProvider: the seam between the orchestrator and a team sandbox runtime (M2.4).

An ABC on purpose, not a Protocol: docs/product-design.md calls this out as a real seam
for a later cloud provider, and an ABC fails fast with TypeError if an implementation
misses a method, which documents the contract better than structural typing for
something meant to be extended.

SandboxInfo is a plain frozen dataclass (not the SQLAlchemy `Sandbox` row) so callers and
tests never hold a session-attached object; it mirrors `models.Sandbox`'s columns 1:1.
Didn't reach for pydantic v2 here since these values come from our own DB, not external
input needing validation.
"""
from __future__ import annotations

import re
import abc
import uuid
from collections.abc import Mapping
from typing import AsyncIterator
from dataclasses import dataclass
from datetime import datetime

from .turns import TurnEvent


@dataclass(frozen=True, slots=True)
class SandboxInfo:
    id: uuid.UUID
    task_id: uuid.UUID
    provider: str
    name: str
    status: str  # "creating" | "running" | "stopped" | "removed" | "error"
    image: str | None
    created_at: datetime
    closed_at: datetime | None


class SandboxProviderError(RuntimeError):
    """Base error for SandboxProvider implementations."""


# gRPC/glog lines such as `I1027 22:47:03.867650 1541066 ev_poll_posix.cc:587] FD from fork parent ...`: harmless, and they
# used to hide the real reason because they made stderr look non-empty.
_GRPC_NOISE = re.compile(r"^[IWEF]\d{4} \d\d:\d\d:\d\d\.\d+\s+\d+\s+\S+:\d+\]")


def failure_cause(stderr: str, stdout_tail: str = "") -> str:
    """One readable reason a sandbox command failed: stderr when there is any, else the `result` text of the last
    stream-json event that carried one, else the last stdout lines."""
    import json
    quiet = "\n".join(ln for ln in (stderr or "").splitlines() if ln.strip() and not _GRPC_NOISE.match(ln)).strip()
    if quiet:
        return quiet
    lines = [ln for ln in (stdout_tail or "").splitlines() if ln.strip()]
    for line in reversed(lines):
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") == "assistant":
            msg = obj.get("message") or {}
            if msg.get("model") == "<synthetic>":  # claude -p reports API/auth/model errors as a synthetic assistant message
                text = " ".join(b.get("text", "") for b in (msg.get("content") or []) if isinstance(b, dict)).strip()
                if text:
                    return text[:600]
        for key in ("result", "error"):
            text = obj.get(key)
            if isinstance(text, str) and text.strip():
                return text.strip()[:600]
    plain = [ln for ln in lines if not ln.lstrip().startswith("{")]
    return "; ".join(plain[-3:])[:600] if plain else "no error output (the command printed nothing)"


class SandboxCommandError(SandboxProviderError):
    """A provider's underlying CLI/subprocess call exited non-zero."""

    def __init__(self, argv: list[str], returncode: int, stderr: str, stdout_tail: str = "") -> None:
        self.argv = argv
        self.returncode = returncode
        self.stderr = stderr
        # `claude -p --output-format stream-json` reports its own failures (bad model, not logged in) as JSON on
        # stdout and exits 1 with an empty stderr. Keep the last stdout lines so the error says why.
        self.stdout_tail = stdout_tail
        self.cause = failure_cause(stderr, stdout_tail)
        super().__init__(f"command {argv!r} exited {returncode}: {self.cause}")


@dataclass(frozen=True, slots=True)
class SeatSpec:
    """One participant the team sandbox must have a seat for: built from the session's Agent rows."""

    role: str  # seat id; also Agent.role, which the moderator uses to address the seat
    name: str
    brief: str  # the persona's system prompt and stance, written into the seat's role brief
    model: str | None = None
    tools: tuple[str, ...] = ()  # extra Claude tools the seat may use, on top of read-only
    deny: tuple[str, ...] = ()  # tools the seat is refused even if allowed elsewhere (Build mode's denylist)


@dataclass(frozen=True, slots=True)
class SandboxDrift:
    task_id: uuid.UUID | None  # None if this is an orphan sbx ls has no DB row for
    name: str
    db_status: str | None  # None if there was no DB row at all
    live_status: str | None  # None if the DB row exists but nothing is live
    resolution: str  # "synced" | "marked_removed" | "orphan_reported"


class SandboxProvider(abc.ABC):
    """Lifecycle of one team sandbox per task. Five small methods matching the five verbs
    the work-plan item lists, so the orchestrator's task/session service composes them and
    each stays independently unit-testable (same philosophy as mirror.py's
    poll_once/run_forever split -- no combined "provision" method, and reconcile() is a
    startup-time action, not a poll loop)."""

    @abc.abstractmethod
    async def create(self, task_id: uuid.UUID, *, name: str, seats: list[SeatSpec] | None = None,
                     workspace: str | None = None) -> SandboxInfo:
        """`seats`, when given, are the participants to build seats for. `workspace`, when given, is the
        host path of a git repository to mount read-write instead of this project's own (Build mode). Idempotent: if a Sandbox row already exists for task_id, return it (re-issuing
        the create command only if its last known status is not running/creating).
        Sandbox.task_id is unique, so this is the only entry point that inserts a row."""

    async def check_login(self, sandbox: SandboxInfo) -> None:
        """Fail fast, with the reason, when the `claude` login INSIDE the sandbox does not work. The host's login is a
        different one: with the sandbox's expired, every seat sat out two 60 s acknowledgement waits (about 6 minutes
        for three seats) before the first turn failed. Not abstract: the default checks nothing."""

    async def begin_session(self, sandbox: SandboxInfo, session_id: uuid.UUID) -> None:
        """Give `session_id` a clean team: set aside the inbox, state and long-lived seats an EARLIER session of the
        task left in the shared sandbox, so seats do not report old work as current. Called on every launch; a relaunch
        of the same session (Resume, orchestrator restart) must change nothing. Not abstract: the default does nothing."""

    @abc.abstractmethod
    async def start_team(self, sandbox: SandboxInfo) -> None:
        """Start one session per roles/team.tsv participant inside the sandbox, and return once the team is up.

        An implementation that starts the team with a one-shot exec must keep that exec open: processes
        started by `sbx exec` die when it returns (M1.12). Can take minutes (about 55 s per agent)."""

    async def restart_team(self, sandbox: SandboxInfo) -> None:
        """Bring the team back after stop() + a restart of the sandbox (M1.14).

        A stop keeps files, the factory dir and Claude transcripts but kills every herdr and
        claude process, and leaves the factory's `team-started` marker behind, so a plain
        start_team() would print 'Team already started' and do nothing. Not abstract: the
        default is start_team(), correct for a sandbox that has never run a team."""
        await self.start_team(sandbox)

    # Headless streamed turns (M1.13 verdict). Off by default: a provider that supports them sets
    # `supports_streaming` and implements run_turn(); the moderator falls back to wake_role() otherwise.
    supports_streaming: bool = False
    # run_turn() also takes `reference`: text the seat gets before the prompt and that stays the same from turn to turn.
    supports_reference: bool = False

    def run_turn(self, sandbox: SandboxInfo, role: str, prompt: str, *, env: Mapping[str, str] | None = None,
                 model: str | None = None) -> AsyncIterator[TurnEvent]:
        """Run ONE turn of `role` headlessly and yield its events as they arrive (TextDelta..., then
        exactly one TurnResult). The prompt is the whole input: a headless turn has no inbox.

        `env` and `model` are a per-turn override for ONE seat (a seat on a gateway model, Route A in
        docs/per-agent-models.md): `env` is set for that turn's `claude` process only, and `model` replaces the
        model named in team.tsv. Both are None for every other seat. `env` may hold a token: never log it."""
        raise NotImplementedError(f"{type(self).__name__} does not support streamed turns")

    @abc.abstractmethod
    async def wake_role(self, sandbox: SandboxInfo, role: str) -> None:
        """Notify a single role it has a new assignment."""

    @abc.abstractmethod
    async def stop(self, sandbox: SandboxInfo) -> SandboxInfo:
        """Stop the sandbox's processes; no-op-safe if already stopped."""

    @abc.abstractmethod
    async def remove(self, sandbox: SandboxInfo) -> SandboxInfo:
        """Tear down permanently: status=removed, closed_at=now. Transcripts are not
        touched -- they already live in the factory dir + Postgres per
        product-design.md's lifecycle step 4."""

    @abc.abstractmethod
    async def reconcile(self) -> list[SandboxDrift]:
        """Call once at orchestrator startup. Cross-check DB Sandbox rows against what the
        provider reports live and fix drift. Not a polling loop."""
