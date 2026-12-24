"""A streamed turn that never ends used to keep a session `active` for hours. It is now stopped at a limit and the session
pauses with the reason."""
import asyncio

import pytest
from sqlalchemy import select

from orchestrator.models import Message as MessageRow
from orchestrator.models import Session
from orchestrator.moderator.runner import DEFAULT_TURN_TIMEOUT_SECONDS, ModeratorConfig, turn_time_limit
from orchestrator.sandbox.turns import TextDelta

from fakes import FakeStreamingProvider
from test_local_fallback_runner import GOOD, _setup, _turn


class HangingStreaming(FakeStreamingProvider):
    cleaned_up = False

    async def run_turn(self, sandbox, role, prompt, *, env=None, model=None):
        self.prompts.append((role, prompt))
        try:
            yield TextDelta(text="thinking")
            await asyncio.sleep(3600)
        finally:
            self.cleaned_up = True


async def _state(sm, session_id, mirror):
    await mirror.poll_once()
    async with sm() as db:
        row = await db.get(Session, session_id)
        return row.status, (await db.execute(select(MessageRow.body).where(MessageRow.session_id == session_id))).scalars().all()


@pytest.mark.parametrize("pipeline", [False, True])
async def test_a_turn_that_never_ends_pauses_the_session_without_a_retry(tmp_path, live_sessionmaker, pipeline):
    session_id, runner, mirror, _ = await _setup(tmp_path, live_sessionmaker, [[]], fallback=False)
    runner._sandbox_provider = provider = HangingStreaming([])
    runner._pipeline = pipeline
    runner._config = ModeratorConfig(turn_timeout_seconds=0.2)

    await asyncio.wait_for(_turn(runner, mirror), timeout=10)

    status, bodies = await _state(live_sessionmaker, session_id, mirror)
    assert status == "needs_human"
    assert any("did not finish its turn within" in b and "BAYTO_TURN_TIMEOUT_SECONDS" in b for b in bodies)
    assert len(provider.prompts) == 1 and provider.woken == []
    assert provider.cleaned_up


async def test_a_turn_inside_the_limit_is_recorded(tmp_path, live_sessionmaker):
    session_id, runner, mirror, _ = await _setup(tmp_path, live_sessionmaker, [[GOOD]], fallback=False)
    runner._config = ModeratorConfig(turn_timeout_seconds=30)
    await _turn(runner, mirror)
    status, bodies = await _state(live_sessionmaker, session_id, mirror)
    assert status == "active" and GOOD.text in bodies


async def test_a_timeout_inside_the_turn_is_not_reported_as_the_limit(tmp_path, live_sessionmaker):
    class Inner(FakeStreamingProvider):
        async def run_turn(self, sandbox, role, prompt, *, env=None, model=None):
            raise TimeoutError("socket")
            yield  # pragma: no cover

    session_id, runner, mirror, _ = await _setup(tmp_path, live_sessionmaker, [[]], fallback=False)
    runner._sandbox_provider = Inner([])
    runner._pipeline = True
    await _turn(runner, mirror)
    _, bodies = await _state(live_sessionmaker, session_id, mirror)
    assert not any("did not finish its turn within" in b for b in bodies)


@pytest.mark.parametrize("raw,want", [("", DEFAULT_TURN_TIMEOUT_SECONDS), ("90", 90.0), ("0", None),
                                      ("-1", DEFAULT_TURN_TIMEOUT_SECONDS), ("nan", DEFAULT_TURN_TIMEOUT_SECONDS),
                                      ("soon", DEFAULT_TURN_TIMEOUT_SECONDS)])
def test_the_limit_comes_from_the_environment(monkeypatch, raw, want):
    monkeypatch.setenv("BAYTO_TURN_TIMEOUT_SECONDS", raw)
    assert turn_time_limit() == want
