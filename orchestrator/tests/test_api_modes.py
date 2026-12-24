"""M3.1: GET /modes. Reads modes/<name>.yaml live via resolve_mode(), not Mode.stop_rules_json
(see api/modes.py's module docstring). Real Postgres for the Mode row itself, BAYTO_MODES_DIR
pointed at fixture files, no sbx or Anthropic needed."""
from pathlib import Path

import httpx

from orchestrator.app import app

from test_api_tasks import _make_mode

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "modes"


async def test_list_modes_returns_the_parsed_yaml_content(live_sessionmaker, monkeypatch):
    monkeypatch.setenv("BAYTO_MODES_DIR", str(FIXTURES_DIR))
    mode = await _make_mode(live_sessionmaker, "round-robin-test")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/modes")

    assert resp.status_code == 200
    [body] = [m for m in resp.json() if m["id"] == str(mode.id)]
    assert body["name"] == "round-robin-test"
    assert body["floor_policy"] == "round-robin"
    # round-robin-test.yaml only sets max_rounds -- everything else falls back to
    # StopRulesConfig's own product-owner-confirmed defaults (M2.7).
    assert body["stop_rules"] == {
        "max_rounds": 2, "converge_after_quiet_rounds": 2, "stale_argument_turns": 3,
        "urgency_boost_multiplier": 1.3, "max_consecutive_grants": 2,
        "urgency_boost_reasons": ["new_point", "disagree"],
    }


async def test_list_modes_skips_a_mode_whose_yaml_file_is_missing(live_sessionmaker, monkeypatch):
    """Same failure-isolation principle as M2.9's reconcile routine: one broken/missing
    mode file must not 500 the whole list for every other mode."""
    monkeypatch.setenv("BAYTO_MODES_DIR", str(FIXTURES_DIR))
    good = await _make_mode(live_sessionmaker, "round-robin-test")
    await _make_mode(live_sessionmaker, "no-such-mode-file")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/modes")

    assert resp.status_code == 200
    ids = {m["id"] for m in resp.json()}
    assert str(good.id) in ids
    assert len(resp.json()) == 1


async def test_list_modes_skips_a_mode_with_broken_yaml(live_sessionmaker, monkeypatch, tmp_path):
    (tmp_path / "broken.yaml").write_text(": not: valid: yaml: [")
    (tmp_path / "ok.yaml").write_text("mode: ok\nfloor_policy: round-robin\nroles: {}\n")
    monkeypatch.setenv("BAYTO_MODES_DIR", str(tmp_path))
    await _make_mode(live_sessionmaker, "broken")
    ok = await _make_mode(live_sessionmaker, "ok")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/modes")

    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 1
    assert body[0]["id"] == str(ok.id)


async def test_a_mode_says_what_its_past_sessions_cost(live_sessionmaker, monkeypatch):
    """The setup page guessed $12 for Builds that cost about $0.60."""
    from datetime import datetime, timedelta, timezone
    from orchestrator.models import Agent, Session, SessionAgent, Task, UsageLedger
    monkeypatch.setenv("BAYTO_MODES_DIR", str(FIXTURES_DIR))
    mode = await _make_mode(live_sessionmaker, "round-robin-test")
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)

    async def add(cost, reason, n):
        async with live_sessionmaker() as db:
            task = Task(title="t", output_type="text")
            seats = [Agent(kind="native", name=f"{role}{n}", role=role) for role in ("a", "b")]
            db.add_all([task, *seats])
            await db.flush()
            row = Session(task_id=task.id, mode_id=mode.id, status="finished", stop_reason=reason, ended_at=start + timedelta(hours=n))
            db.add(row)
            await db.flush()
            db.add_all([SessionAgent(session_id=row.id, agent_id=s.id, seat_order=i) for i, s in enumerate(seats)])
            db.add_all([UsageLedger(session_id=row.id, tokens_in=1, tokens_out=1, cost=cost / 2) for _ in range(2)])
            await db.commit()

    async def past():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            [body] = [m for m in (await client.get("/modes")).json() if m["id"] == str(mode.id)]
        return body["past_cost"]

    await add(1.0, "staleness", 1)
    await add(1.2, "max_rounds", 2)
    await add(0.1, "budget_exceeded", 3)  # cut short: not what a session costs
    await add(0.1, "user_stop", 4)
    assert await past() is None  # two whole sessions are not enough to go by
    await add(4.0, "converged", 5)
    assert await past() == {"sessions": 3, "per_seat": 0.6, "low": 1.0, "high": 4.0}
