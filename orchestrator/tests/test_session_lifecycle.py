"""Bugs found by reading the Pause / Resume / restart / end paths (2026-12-24)."""
import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from orchestrator import auto_resume, spend
from orchestrator.api.deps import get_write_up_seams
from orchestrator.api.runtime import launch_runner
from orchestrator.app import app
from orchestrator.floor import RoundRobinFloorPolicy, StopRulesConfig
from orchestrator.models import Agent, Artifact, Message as MessageRow, Session, SessionAgent, Turn
from orchestrator.modes_registry import DEFAULT_MODES_DIR
from orchestrator.moderator import FakeSummarizer, FakeSynthesizer, SummaryResult, SynthesisResult
from orchestrator.moderator.budget import session_usage
from orchestrator.sandbox.turns import ToolUse, TurnResult

from fakes import FakeSandboxProvider
from test_api_sessions import (  # noqa: F401  (fixtures)
    _many_summaries, _seed, _wait_for_status, _wire_fakes, _wire_test_env, client)
from test_moderator_runner import _make_session, _seat, _set_removed, mk_mode_config, mk_runner


async def _runner(sm, tmp_path, *, muted=(), **kw):
    """Seats a and b on streamed turns that always answer; returns ids, the runner and its fake sandbox."""
    session_id = await _make_session(sm)
    ids = {r: await _seat(sm, session_id, r, i, muted=r in muted) for i, r in enumerate("ab")}
    runner, _, mirror, sandbox = mk_runner(tmp_path=tmp_path, live_sessionmaker=sm, session_id=session_id,
                                           mode=mk_mode_config(), policy=RoundRobinFloorPolicy(), **kw)
    sandbox.turns, sandbox.prompts, sandbox.fail, sandbox.supports_streaming = [], [], False, True

    async def run_turn(_sandbox, role, prompt, *, env=None, model=None):
        sandbox.turns.append(role)
        sandbox.prompts.append(prompt)
        yield TurnResult(text=f"{role} says", tokens_in=1, tokens_out=1, cost=0.0, session_id="s", is_error=sandbox.fail)

    sandbox.run_turn = run_turn
    send = runner._conversation.send

    async def send_and_mirror(*args, **k):
        sent = await send(*args, **k)
        await mirror.poll_once()
        return sent

    runner._conversation.send = send_and_mirror
    return session_id, ids, runner, sandbox


async def _set_status(sm, session_id, status):
    async with sm() as db:
        (await db.get(Session, session_id)).status = status
        await db.commit()


async def test_rounds_still_count_when_the_first_seat_is_muted(tmp_path, live_sessionmaker):
    """A round used to begin only when seat 0 spoke, so muting it meant max_rounds was never reached."""
    session_id, _, runner, sandbox = await _runner(
        live_sessionmaker, tmp_path, muted=("a",), stop_rules=StopRulesConfig(max_rounds=3))
    for _ in range(8):
        if (result := await runner.run_once()).stopped:
            break
    assert result.reason == "max-rounds" and sandbox.turns == ["b", "b", "b"]


async def test_resume_moves_on_when_the_seat_that_could_not_run_was_removed(tmp_path, live_sessionmaker):
    session_id, ids, runner, sandbox = await _runner(live_sessionmaker, tmp_path)
    sandbox.fail = True
    await runner.run_once()
    assert sandbox.turns == ["a", "a"]
    await _set_removed(live_sessionmaker, session_id, ids["a"])
    await _set_status(live_sessionmaker, session_id, "active")
    sandbox.fail = False
    await runner.run_once()
    assert sandbox.turns == ["a", "a", "b"]


async def test_a_resumed_turn_carries_what_the_human_said(tmp_path, live_sessionmaker):
    session_id, _, runner, sandbox = await _runner(live_sessionmaker, tmp_path)
    await runner._conversation.send(sender="human", to=["*"], kind="note", body="before the turn")
    sandbox.fail = True
    await runner.run_once()
    await runner._conversation.send(sender="human", to=["*"], kind="note", body="while it was paused")
    await _set_status(live_sessionmaker, session_id, "active")
    sandbox.fail = False
    runner._grant_seat, runner._grant_notes = None, ""  # Resume launches a new runner, which starts with neither
    await runner.run_once()
    assert "before the turn" in sandbox.prompts[-1] and "while it was paused" in sandbox.prompts[-1]
    assert runner._grant_seat == "a"


class Flaky:
    """Fails the first call, then hands over to the working fake."""
    def __init__(self, then):
        self.then, self.calls = then, 0

    async def _call(self, name, *a, **k):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("claude -p exited 1")
        return await getattr(self.then, name)(*a, **k)

    async def summarize(self, *a, **k):
        return await self._call("summarize", *a, **k)

    async def synthesize(self, *a, **k):
        return await self._call("synthesize", *a, **k)


async def test_a_failed_summary_does_not_end_the_session_and_is_caught_up(tmp_path, live_sessionmaker):
    seen = []

    class Recording(FakeSummarizer):
        async def summarize(self, session_id, previous, new_turns):
            seen.append([t.speaker for t in new_turns])
            return await super().summarize(session_id, previous, new_turns)

    summarizer = Flaky(Recording([SummaryResult(summary="caught up", has_new_argument=True)]))
    session_id, _, runner, _ = await _runner(live_sessionmaker, tmp_path, summarizer=summarizer)
    await runner.run_once()
    await runner.run_once()
    assert seen == [["a", "b"]]
    async with live_sessionmaker() as db:
        assert (await db.get(Session, session_id)).rolling_summary == "caught up"


async def test_a_failed_write_up_pauses_and_resume_writes_it(tmp_path, live_sessionmaker):
    session_id, _, runner, sandbox = await _runner(live_sessionmaker, tmp_path, stop_rules=StopRulesConfig(max_rounds=1))
    runner._synthesizer = Flaky(FakeSynthesizer(SynthesisResult(content_json={"ok": True}, source_turn_ids=[])))
    await runner.run_once()
    result = await runner.run_once()
    if not result.stopped:
        result = await runner.run_once()
    async with live_sessionmaker() as db:
        assert (await db.get(Session, session_id)).status == "needs_human"
        bodies = (await db.execute(select(MessageRow.body).where(MessageRow.session_id == session_id))).scalars().all()
    assert any("could not write the final summary" in b for b in bodies)
    turns = len(sandbox.turns)
    await _set_status(live_sessionmaker, session_id, "active")
    await runner.run_once()
    async with live_sessionmaker() as db:
        assert (await db.get(Session, session_id)).status == "finished"
        assert await db.scalar(select(Artifact.id).where(Artifact.session_id == session_id))
    assert len(sandbox.turns) == turns  # no extra turn was spent


# ---- launch and restart

async def _launch(sm, session_id, provider=None):
    running, runtimes = {}, {}
    await launch_runner(session_id, sessionmaker=sm, sandbox_provider=provider or FakeSandboxProvider(),
                        summarizer=FakeSummarizer(_many_summaries()),
                        synthesizer=FakeSynthesizer(SynthesisResult(content_json={"ok": True}, source_turn_ids=[])),
                        scorer_factory=lambda: None, running_sessions=running, session_runtimes=runtimes)
    return running, runtimes


async def _end(running, runtimes):
    for rt in runtimes.values():
        rt.runner_task.cancel()
        rt.mirror_task.cancel()
        await asyncio.gather(rt.runner_task, rt.mirror_task, return_exceptions=True)


async def _new(client, sm, status, *, mode_name="round-robin-test", **fields):
    task_id, mode_id, agent_ids = await _seed(sm, mode_name=mode_name)
    created = await client.post("/sessions", json={
        "task_id": str(task_id), "mode_id": str(mode_id),
        "roster": [{"agent_id": str(a), "seat_order": i} for i, a in enumerate(agent_ids)]})
    sid = uuid.UUID(created.json()["session"]["id"])
    async with sm() as db:
        row = await db.get(Session, sid)
        row.status = status
        for k, v in fields.items():
            setattr(row, k, v)
        await db.commit()
    return sid


@pytest.mark.parametrize("status,artifacts", [("stopping", 1), ("cancelling", 0)])
async def test_a_restart_finishes_a_stop_instead_of_running_the_session_again(client, live_sessionmaker, status, artifacts):
    sid = await _new(client, live_sessionmaker, status)
    running, runtimes = await _launch(live_sessionmaker, sid)
    try:
        await _wait_for_status(live_sessionmaker, sid, "finished")
    finally:
        await _end(running, runtimes)
    async with live_sessionmaker() as db:
        assert (await db.scalar(select(Turn.id).where(Turn.session_id == sid))) is None
        assert len((await db.execute(select(Artifact).where(Artifact.session_id == sid))).all()) == artifacts


@pytest.mark.parametrize("status", ["finished", "needs_human"])
async def test_a_session_ended_while_it_was_relaunching_stays_ended(client, live_sessionmaker, status):
    sid = await _new(client, live_sessionmaker, status)
    running, runtimes = await _launch(live_sessionmaker, sid)
    await _end(running, runtimes)
    async with live_sessionmaker() as db:
        assert (await db.get(Session, sid)).status == status
    assert running == {}


async def test_a_relaunch_keeps_the_original_start_time(client, live_sessionmaker):
    started = datetime.now(timezone.utc) - timedelta(hours=2)
    sid = await _new(client, live_sessionmaker, "starting", started_at=started)
    running, runtimes = await _launch(live_sessionmaker, sid)
    await _end(running, runtimes)
    async with live_sessionmaker() as db:
        assert (await db.get(Session, sid)).started_at == started


async def test_two_starts_at_once_launch_one_runner(client, live_sessionmaker):
    provider = FakeSandboxProvider()
    _wire_fakes(provider)
    sid = await _new(client, live_sessionmaker, "created")
    codes = sorted(r.status_code for r in await asyncio.gather(*(client.post(f"/sessions/{sid}/start") for _ in range(4))))
    assert codes == [202, 409, 409, 409]


async def test_two_sessions_of_one_task_cannot_start_at_once(client, live_sessionmaker):
    _wire_fakes(FakeSandboxProvider())
    first = await _new(client, live_sessionmaker, "created")
    async with live_sessionmaker() as db:
        row = await db.get(Session, first)
        second = Session(task_id=row.task_id, mode_id=row.mode_id, status="created")
        db.add(second)
        await db.commit()
        ids = [first, second.id]
    codes = sorted(r.status_code for r in await asyncio.gather(*(client.post(f"/sessions/{i}/start") for i in ids)))
    assert codes == [202, 409]


async def test_muting_every_agent_pauses_instead_of_crashing(tmp_path, live_sessionmaker):
    session_id, _, runner, sandbox = await _runner(live_sessionmaker, tmp_path, muted=("a", "b"))
    result = await runner.run_once()
    assert result.reason == "needs_human" and sandbox.turns == []
    async with live_sessionmaker() as db:
        assert (await db.get(Session, session_id)).status == "needs_human"


async def test_ending_a_paused_session_still_writes_the_summary(client, live_sessionmaker):
    """The room promises a synthesis on End. With no runner alive the session used to just close."""
    provider = FakeSandboxProvider()
    synthesizer = FakeSynthesizer(SynthesisResult(content_json={"ok": True}, source_turn_ids=[]))
    app.dependency_overrides[get_write_up_seams] = lambda: lambda: {
        "sandbox_provider": provider, "summarizer": FakeSummarizer([]), "synthesizer": synthesizer,
        "scorer_factory": lambda: None}
    sid = await _new(client, live_sessionmaker, "needs_human")
    async with live_sessionmaker() as db:
        agent_id = await db.scalar(select(SessionAgent.agent_id).where(SessionAgent.session_id == sid).limit(1))
        db.add(Turn(session_id=sid, seq=1, speaker_id=agent_id, round=1, content="my view"))
        await db.commit()
    resp = await client.post(f"/sessions/{sid}/stop", json={"synthesize": True})
    assert resp.json()["session"]["status"] == "stopping"
    row = await _wait_for_status(live_sessionmaker, sid, "finished")
    assert row.stop_reason == "user_stop" and provider.workspaces == []  # no sandbox was needed for it
    async with live_sessionmaker() as db:
        assert len((await db.execute(select(Artifact).where(Artifact.session_id == sid))).all()) == 1


async def test_a_second_runner_does_not_write_the_summary_again(tmp_path, live_sessionmaker):
    session_id, _, runner, _ = await _runner(live_sessionmaker, tmp_path)
    await _set_status(live_sessionmaker, session_id, "finished")
    assert (await runner.run_once()).stopped
    async with live_sessionmaker() as db:
        assert await db.scalar(select(Artifact.id).where(Artifact.session_id == session_id)) is None


async def _add_agent_mid_session(client, sm, monkeypatch, *, broken=False):
    """Starts a session whose sandbox, like the real one, can only run seats it was built with; adds `c` to it."""
    class Provider(FakeSandboxProvider):
        supports_streaming = True

        def __init__(self):
            super().__init__()
            self.seated, self.builds, self.turns, self.gate = set(), [], [], asyncio.Event()

        async def create(self, task_id, *, name, seats=None, workspace=None):
            if broken and self.builds:
                raise RuntimeError("sbx is out of disk")
            self.seated = {s.role for s in seats}
            self.builds.append(sorted(self.seated))
            return await super().create(task_id, name=name, seats=seats, workspace=workspace)

        async def run_turn(self, sandbox, role, prompt, *, env=None, model=None):
            self.turns.append(role)
            await self.gate.wait()
            yield TurnResult(text=f"{role} says", tokens_in=1, tokens_out=1, cost=0.0, session_id="s",
                             is_error=role not in self.seated)

    # The shipped mode: its roster is open, while the test mode allows only a and b.
    monkeypatch.setenv("BAYTO_MODES_DIR", str(DEFAULT_MODES_DIR))
    provider = Provider()
    sid = await _new(client, sm, "starting", mode_name="debate")
    running, runtimes = await _launch(sm, sid, provider)
    async with sm() as db:
        agent = Agent(kind="native", name="c", role="c")
        db.add(agent)
        await db.commit()
        agent_id = agent.id
    assert (await client.post(f"/sessions/{sid}/participants", json={"agent_id": str(agent_id)})).status_code == 201
    provider.gate.set()
    return sid, provider, running, runtimes


async def test_an_agent_added_while_running_gets_a_seat_and_speaks(client, live_sessionmaker, monkeypatch):
    sid, provider, running, runtimes = await _add_agent_mid_session(client, live_sessionmaker, monkeypatch)
    try:
        for _ in range(200):
            async with live_sessionmaker() as db:
                said = (await db.execute(select(Turn.content).where(Turn.session_id == sid))).scalars().all()
            if "c says" in said:
                break
            await asyncio.sleep(0.05)
    finally:
        await _end(running, runtimes)
    assert "c says" in said and provider.builds == [["a", "b"], ["a", "b", "c"]]


async def test_a_seat_that_cannot_be_added_pauses_with_the_reason(client, live_sessionmaker, monkeypatch):
    sid, provider, running, runtimes = await _add_agent_mid_session(client, live_sessionmaker, monkeypatch, broken=True)
    try:
        await _wait_for_status(live_sessionmaker, sid, "needs_human", timeout=15)
    finally:
        await _end(running, runtimes)
    assert "c" not in provider.turns


@pytest.mark.parametrize("status,action,body", [("active", "pause", None), ("needs_human", "resume", None),
                                                 ("needs_human", "stop", {"synthesize": False})])
async def test_what_the_person_does_cancels_the_automatic_resume(client, live_sessionmaker, monkeypatch, status, action, body):
    """A session that hit the usage limit, was resumed by hand and later paused by hand, must stay paused."""
    monkeypatch.setenv(auto_resume.ENV, "1")
    _wire_fakes(FakeSandboxProvider())
    sid = await _new(client, live_sessionmaker, status)
    auto_resume.schedule(sid, datetime.now(timezone.utc) + timedelta(hours=1))
    try:
        r = await client.post(f"/sessions/{sid}/{action}", json=body)
        assert r.status_code == 202, r.text
        assert sid not in auto_resume.pending()
    finally:
        auto_resume.forget(sid)


async def _human_notes(sm, sid):
    async with sm() as db:
        return [m.body for m in (await db.execute(select(MessageRow).where(
            MessageRow.session_id == sid, MessageRow.from_ == "human").order_by(MessageRow.seq))).scalars()]


async def test_a_paused_session_takes_a_message_after_bayto_restarted(client, live_sessionmaker, monkeypatch, tmp_path):
    """The room says the message is saved for Resume; with no runtime in memory it was refused."""
    monkeypatch.setenv("BAYTO_FACTORY_ROOT", str(tmp_path))
    sid = await _new(client, live_sessionmaker, "needs_human")
    assert sid not in app.state.session_runtimes
    r = await client.post(f"/sessions/{sid}/interject", json={"body": "use the smaller one"})
    assert r.status_code == 200, r.text
    assert await _human_notes(live_sessionmaker, sid) == ["use the smaller one"]
    async with live_sessionmaker() as db:
        task_id = (await db.get(Session, sid)).task_id
    r = await client.put(f"/tasks/{task_id}/attachments/file", params={"name": "a.md", "session_id": str(sid)}, content=b"facts")
    assert r.status_code == 201, r.text
    assert len(await _human_notes(live_sessionmaker, sid)) == 2


@pytest.mark.parametrize("status", ["finished", "failed", "orphaned"])
async def test_a_message_to_an_ended_session_is_refused_not_lost(client, live_sessionmaker, status):
    sid = await _new(client, live_sessionmaker, status)
    app.state.session_runtimes[sid] = object()  # the old runtime stays in memory after the end
    try:
        assert (await client.post(f"/sessions/{sid}/interject", json={"body": "hello?"})).status_code == 409
    finally:
        app.state.session_runtimes.pop(sid)


class _PaidSummarizer:
    async def summarize(self, session_id, previous, new_turns):
        spend.add(100, 10, 0.30)
        return SummaryResult(summary="so far", has_new_argument=True)


async def test_the_moderators_own_calls_count_towards_the_dollar_cap(tmp_path, live_sessionmaker):
    """Seats here cost nothing, so only the summaries can reach the cap."""
    session_id, _, runner, sandbox = await _runner(live_sessionmaker, tmp_path, summarizer=_PaidSummarizer())
    async with live_sessionmaker() as db:
        (await db.get(Session, session_id)).budget = {"max_cost": 1.0}
        await db.commit()
    for _ in range(8):
        if (await runner.run_once()).stopped:
            break
    async with live_sessionmaker() as db:
        row = await db.get(Session, session_id)
    assert (row.status, row.stop_reason) == ("finished", "budget_exceeded")
    usage = await session_usage(live_sessionmaker, session_id)
    # $0.30 a summary: after two, a third turn and the write-up no longer fit in $1.
    assert usage.cost == pytest.approx(0.60) and usage.tokens_in >= 200 and len(sandbox.turns) < 8


async def test_the_write_up_is_told_which_tools_each_turn_used(tmp_path, live_sessionmaker):
    """It used to see only the replies, and wrote that nobody had looked at the files when an agent had."""
    session_id, _, runner, sandbox = await _runner(live_sessionmaker, tmp_path)
    answer = sandbox.run_turn

    async def run_turn(sandbox_, role, prompt, **kw):
        if role == "a":
            for name in ("Read", "Read", "Grep"):
                yield ToolUse(name)
        async for event in answer(sandbox_, role, prompt, **kw):
            yield event

    sandbox.run_turn = run_turn
    await runner.run_once()
    await runner.run_once()
    async with live_sessionmaker() as db:
        turns = (await db.scalars(select(Turn).where(Turn.session_id == session_id).order_by(Turn.seq))).all()
        assert [(await runner._to_turn_summary(db, t)).tools for t in turns] == ["Read x2, Grep", "none"]
