"""Shared test fakes (M2.7/M2.8/M2.9): no live sbx CLI or Anthropic credentials needed or
assumed available in this dev-team sandbox. Not a test module itself (no test_ prefix).
"""
from __future__ import annotations

import uuid

from orchestrator.sandbox.provider import SandboxDrift, SandboxInfo, SandboxProvider, SandboxProviderError


class FakeSandboxProvider(SandboxProvider):
    """`create`/`start_team` are real (in-memory) so M2.8's launch_runner can exercise the
    full /start flow; `stop` is an unused ABC stub. `on_wake` simulates a
    participant's eventual response the same way a real Herdr session would: send an
    Envelope through the same FileTransport, then mirror+publish it -- the real
    MessageMirror/PubSub path, not a shortcut. `reconcile_result`/`reconcile_raises` (M2.9)
    configure `reconcile()`'s canned return value or a simulated failure, for
    reconcile_on_startup()'s tests."""

    def __init__(self, on_wake=None, reconcile_result: list[SandboxDrift] | None = None,
                 reconcile_raises: Exception | None = None):
        self.woken: list[str] = []
        self.created_for: list[uuid.UUID] = []
        self.workspaces: list[str | None] = []
        self.started_teams: list[str] = []
        self.login_checks: list[str] = []
        self.begun_sessions: list[uuid.UUID] = []
        self.removed: list[str] = []
        self.remove_error: Exception | None = None
        self.login_error: str | None = None  # set to make check_login fail, as an expired sandbox login does
        self._on_wake = on_wake
        self._sandboxes: dict[uuid.UUID, SandboxInfo] = {}
        self._reconcile_result = reconcile_result or []
        self._reconcile_raises = reconcile_raises

    async def create(self, task_id: uuid.UUID, *, name: str, seats=None, workspace=None) -> SandboxInfo:
        self.workspaces.append(workspace)
        if task_id in self._sandboxes:
            return self._sandboxes[task_id]
        self.created_for.append(task_id)
        info = SandboxInfo(id=uuid.uuid4(), task_id=task_id, provider="fake", name=name,
                            status="running", image=None, created_at=None, closed_at=None)
        self._sandboxes[task_id] = info
        return info

    async def check_login(self, sandbox: SandboxInfo) -> None:
        self.login_checks.append(sandbox.name)
        if self.login_error:
            raise SandboxProviderError(self.login_error)

    async def begin_session(self, sandbox: SandboxInfo, session_id: uuid.UUID) -> None:
        self.begun_sessions.append(session_id)

    async def start_team(self, sandbox: SandboxInfo) -> None:
        self.started_teams.append(sandbox.name)

    async def wake_role(self, sandbox: SandboxInfo, role: str, fallback: bool = False) -> None:
        self.woken.append(role)
        if self._on_wake:
            await self._on_wake(role)

    async def stop(self, sandbox):
        raise NotImplementedError

    async def remove(self, sandbox):
        if self.remove_error is not None:
            raise self.remove_error
        self.removed.append(sandbox.name)

    async def reconcile(self) -> list[SandboxDrift]:
        if self._reconcile_raises is not None:
            raise self._reconcile_raises
        return self._reconcile_result


class FakeStreamingProvider(FakeSandboxProvider):
    """Streams scripted TurnEvents instead of waking a seat."""
    supports_streaming = True

    def __init__(self, events, **kw):
        super().__init__(**kw)
        self.events = events
        self.prompts: list[tuple[str, str]] = []
        self.overrides: list[tuple[str, dict | None, str | None]] = []  # (role, env, model) of every turn

    async def run_turn(self, sandbox, role, prompt, *, env=None, model=None):
        self.prompts.append((role, prompt))
        self.overrides.append((role, env, model))
        for e in self.events:
            yield e


def fake_sandbox() -> SandboxInfo:
    return SandboxInfo(id=uuid.uuid4(), task_id=uuid.uuid4(), provider="fake", name="sbx-test",
                        status="running", image=None, created_at=None, closed_at=None)
