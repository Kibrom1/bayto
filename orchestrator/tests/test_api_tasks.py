"""M2.8: POST /tasks. M3.1 adds GET /tasks. Real Postgres (task rows), no sbx or
Anthropic needed."""
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import event

from orchestrator.app import app
from orchestrator.db import get_engine
from orchestrator.models import Agent, Artifact, Mode, Session, Task, Turn, UsageLedger


async def test_create_task_persists_and_returns_it(live_sessionmaker):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/tasks", json={
            "title": "Evaluate vendor X", "brief": "Compare X vs Y on cost and latency",
            "output_type": "memo",
        })

    assert resp.status_code == 201
    body = resp.json()["task"]
    assert body["title"] == "Evaluate vendor X"
    assert body["success_criteria"] is None
    assert body["owner_id"] is None
    assert body["created_at"]  # a real timestamp was stamped server-side


async def test_create_task_accepts_optional_fields(live_sessionmaker):
    owner_id = "11111111-1111-1111-1111-111111111111"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/tasks", json={
            "title": "t", "brief": "b", "output_type": "text",
            "success_criteria": "ships a working demo", "owner_id": owner_id,
        })

    assert resp.status_code == 201
    body = resp.json()["task"]
    assert body["success_criteria"] == "ships a working demo"
    assert body["owner_id"] == owner_id


async def test_create_task_rejects_a_missing_required_field(live_sessionmaker):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/tasks", json={"title": "t", "brief": "b"})  # missing output_type

    assert resp.status_code == 422


# ---------------------------------------------------------------- GET /tasks (M3.1)

async def _make_task(sessionmaker) -> Task:
    async with sessionmaker() as db:
        row = Task(title="t", brief="b", output_type="text")
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return row


async def _make_mode(sessionmaker, name: str) -> Mode:
    async with sessionmaker() as db:
        row = Mode(name=name, phases_json={}, stop_rules_json={})
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return row


async def test_list_tasks_has_a_null_status_and_artifact_for_a_task_with_no_sessions(live_sessionmaker):
    task = await _make_task(live_sessionmaker)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/tasks")

    assert resp.status_code == 200
    [body] = [t for t in resp.json() if t["id"] == str(task.id)]
    assert body["status"] is None
    assert body["last_session_id"] is None
    assert body["output_artifact_id"] is None


async def test_list_tasks_derives_status_from_the_most_recently_started_session(live_sessionmaker):
    task = await _make_task(live_sessionmaker)
    mode = await _make_mode(live_sessionmaker, "m1")
    now = datetime.now(timezone.utc)
    async with live_sessionmaker() as db:
        older = Session(task_id=task.id, mode_id=mode.id, status="finished", started_at=now - timedelta(hours=1))
        newer = Session(task_id=task.id, mode_id=mode.id, status="active", started_at=now)
        db.add_all([older, newer])
        await db.commit()
        await db.refresh(newer)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/tasks")

    [body] = [t for t in resp.json() if t["id"] == str(task.id)]
    assert body["status"] == "active"
    assert body["last_session_id"] == str(newer.id)


async def test_list_tasks_prefers_a_started_session_over_a_never_started_one(live_sessionmaker):
    """The actual NULLS LAST regression guard: a bare `ORDER BY started_at DESC` (Postgres's
    default, NULLS FIRST) would rank the never-started session ahead of the real one here,
    since a fresh `created_at`-less row has no other ordering signal to fall back on."""
    task = await _make_task(live_sessionmaker)
    mode = await _make_mode(live_sessionmaker, "m1b")
    async with live_sessionmaker() as db:
        started = Session(task_id=task.id, mode_id=mode.id, status="active",
                           started_at=datetime.now(timezone.utc))
        never_started = Session(task_id=task.id, mode_id=mode.id, status="created", started_at=None)
        db.add_all([never_started, started])  # inserted in this order on purpose
        await db.commit()
        await db.refresh(started)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/tasks")

    [body] = [t for t in resp.json() if t["id"] == str(task.id)]
    assert body["status"] == "active"
    assert body["last_session_id"] == str(started.id)


async def test_list_tasks_shows_a_session_waiting_for_documents_before_an_older_finished_one(live_sessionmaker):
    """It waits for the person, so the board must lead to it although it has no start time yet."""
    task = await _make_task(live_sessionmaker)
    mode = await _make_mode(live_sessionmaker, "m1b")
    async with live_sessionmaker() as db:
        started = Session(task_id=task.id, mode_id=mode.id, status="finished",
                           started_at=datetime.now(timezone.utc))
        waiting = Session(task_id=task.id, mode_id=mode.id, status="needs_human", started_at=None)
        db.add_all([waiting, started])  # inserted in this order on purpose
        await db.commit()
        await db.refresh(waiting)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/tasks")

    [body] = [t for t in resp.json() if t["id"] == str(task.id)]
    assert body["status"] == "needs_human"
    assert body["last_session_id"] == str(waiting.id)


async def test_list_tasks_treats_an_unstarted_session_as_last_only_when_its_the_only_one(live_sessionmaker):
    task = await _make_task(live_sessionmaker)
    mode = await _make_mode(live_sessionmaker, "m2")
    async with live_sessionmaker() as db:
        row = Session(task_id=task.id, mode_id=mode.id, status="created", started_at=None)
        db.add(row)
        await db.commit()
        await db.refresh(row)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/tasks")

    [body] = [t for t in resp.json() if t["id"] == str(task.id)]
    assert body["status"] == "created"
    assert body["last_session_id"] == str(row.id)


async def test_list_tasks_links_the_synthesis_artifact_not_a_minority_report(live_sessionmaker):
    task = await _make_task(live_sessionmaker)
    mode = await _make_mode(live_sessionmaker, "m3")
    async with live_sessionmaker() as db:
        session = Session(task_id=task.id, mode_id=mode.id, status="finished",
                           started_at=datetime.now(timezone.utc))
        db.add(session)
        await db.flush()
        synthesis = Artifact(session_id=session.id, type="synthesis", content_json={"ok": True})
        minority = Artifact(session_id=session.id, type="minority_report", content_json={"x": True})
        db.add_all([synthesis, minority])
        await db.commit()
        await db.refresh(synthesis)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/tasks")

    [body] = [t for t in resp.json() if t["id"] == str(task.id)]
    assert body["output_artifact_id"] == str(synthesis.id)
    assert body["change_status"] is None
    async with live_sessionmaker() as db:
        db.add(Artifact(session_id=synthesis.session_id, type="change_set", content_json={"status": "needs_you"}))
        await db.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        listed = {t["id"]: t["change_status"] for t in (await client.get("/tasks")).json()}
    assert listed[body["id"]] == "needs_you"


# ---------------------------------------------------------------- GET /tasks/{id}/usage-report (M6)

async def test_usage_report_404s_for_an_unknown_task_id(live_sessionmaker):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/tasks/{uuid.uuid4()}/usage-report")

    assert resp.status_code == 404
    assert resp.json()["detail"]["error"]["code"] == "not_found"


async def test_usage_report_is_zeroed_for_a_task_with_no_sessions(live_sessionmaker):
    task = await _make_task(live_sessionmaker)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/tasks/{task.id}/usage-report")

    assert resp.status_code == 200
    body = resp.json()
    assert body["total_tokens_in"] == 0
    assert body["total_tokens_out"] == 0
    assert body["total_cost"] == 0.0
    assert body["ledger"] == []


async def test_usage_report_aggregates_ledger_entries_across_sessions(live_sessionmaker):
    task = await _make_task(live_sessionmaker)
    mode = await _make_mode(live_sessionmaker, "m-usage")
    async with live_sessionmaker() as db:
        session_a = Session(task_id=task.id, mode_id=mode.id, status="finished",
                             started_at=datetime.now(timezone.utc))
        session_b = Session(task_id=task.id, mode_id=mode.id, status="finished",
                             started_at=datetime.now(timezone.utc))
        db.add_all([session_a, session_b])
        await db.flush()
        db.add_all([
            UsageLedger(session_id=session_a.id, tokens_in=100, tokens_out=50, cost=0.01),
            UsageLedger(session_id=session_a.id, tokens_in=200, tokens_out=75, cost=0.02),
            UsageLedger(session_id=session_b.id, tokens_in=300, tokens_out=125, cost=0.03),
        ])
        await db.commit()
        await db.refresh(session_a)
        await db.refresh(session_b)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/tasks/{task.id}/usage-report")

    assert resp.status_code == 200
    body = resp.json()
    assert body["total_tokens_in"] == 600
    assert body["total_tokens_out"] == 250
    assert round(body["total_cost"], 2) == 0.06
    assert len(body["ledger"]) == 3
    session_ids = {entry["session_id"] for entry in body["ledger"]}
    assert session_ids == {str(session_a.id), str(session_b.id)}
    for entry in body["ledger"]:
        assert set(entry.keys()) == {"session_id", "tokens_in", "tokens_out", "cost", "timestamp"}


# ---------------------------------------------------------------- semantic retrieval switch

async def test_semantic_retrieval_is_off_by_default_and_can_be_set_on_create(live_sessionmaker, monkeypatch):
    for var in ("OPENAI_API_KEY", "OLLAMA_HOST"):
        monkeypatch.delenv(var, raising=False)
    from orchestrator.app import app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        base = {"title": "T", "brief": "B", "output_type": "decision"}
        off = (await c.post("/tasks", json=base)).json()["task"]
        on = (await c.post("/tasks", json={**base, "semantic_retrieval": True})).json()["task"]
        assert off["semantic_retrieval"] is False and on["semantic_retrieval"] is True
        listed = {t["id"]: t for t in (await c.get("/tasks")).json()}
        assert listed[on["id"]]["semantic_retrieval"] is True and listed[off["id"]]["semantic_retrieval"] is False
        # switch it later; the answer says whether a provider is set up
        got = (await c.get(f"/tasks/{off['id']}/retrieval")).json()
        assert got == {"semantic_retrieval": False, "ready": False, "provider": None, "model": None,
                       "needs": "OPENAI_API_KEY or OLLAMA_HOST"}
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        put = (await c.put(f"/tasks/{off['id']}/retrieval", json={"semantic_retrieval": True})).json()
        assert put == {"semantic_retrieval": True, "ready": True, "provider": "openai",
                       "model": "text-embedding-3-small", "needs": None}
        assert "sk-test" not in json.dumps(put)
        assert (await c.put(f"/tasks/{off['id']}/retrieval", json={"semantic_retrieval": False})).json()["semantic_retrieval"] is False
        missing = uuid.uuid4()
        assert (await c.get(f"/tasks/{missing}/retrieval")).status_code == 404
        assert (await c.put(f"/tasks/{missing}/retrieval", json={"semantic_retrieval": True})).status_code == 404
        assert (await c.put(f"/tasks/{off['id']}/retrieval", json={"semantic_retrieval": "yes please"})).status_code == 422


async def test_tasks_are_listed_newest_first_and_do_not_move_when_one_changes(live_sessionmaker):
    ids = [(await _make_task(live_sessionmaker)).id for _ in range(3)]
    async with live_sessionmaker() as db:
        for n, i in enumerate(ids):
            (await db.get(Task, i)).created_at = datetime.now(timezone.utc) + timedelta(seconds=n)
            await db.commit()
        (await db.get(Task, ids[1])).title = "renamed"  # an UPDATE moves the row in an unordered table scan
        await db.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        listed = [t["id"] for t in (await client.get("/tasks")).json()]
    assert [i for i in listed if uuid.UUID(i) in ids] == [str(i) for i in reversed(ids)]


async def test_a_session_that_is_starting_is_shown_instead_of_the_finished_one(live_sessionmaker):
    task = await _make_task(live_sessionmaker)
    mode = await _make_mode(live_sessionmaker, "m-starting")
    async with live_sessionmaker() as db:
        db.add_all([Session(task_id=task.id, mode_id=mode.id, status="finished", started_at=datetime.now(timezone.utc)),
                    Session(task_id=task.id, mode_id=mode.id, status="starting", started_at=None)])
        await db.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        [body] = [t for t in (await client.get("/tasks")).json() if t["id"] == str(task.id)]
    assert body["status"] == "starting" and body["output_artifact_id"] is None


async def test_a_tasks_archived_and_earlier_sessions_can_still_be_found(live_sessionmaker):
    """Archiving the only session left the board saying "not started", with no link to the discussion."""
    task = await _make_task(live_sessionmaker)
    mode = await _make_mode(live_sessionmaker, "m-history")
    now = datetime.now(timezone.utc)
    async with live_sessionmaker() as db:
        old, new = (Session(task_id=task.id, mode_id=mode.id, status="finished", archived_at=now,
                            started_at=now - timedelta(hours=h)) for h in (2, 1))
        db.add_all([old, new])
        await db.flush()
        new.follow_up = {"question": "And Easter?", "session_id": str(old.id)}
        db.add(Artifact(session_id=old.id, type="synthesis", content_json={}, source_turn_ids=[]))
        await db.commit()
        ids = [str(new.id), str(old.id)]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        [listed] = [t for t in (await client.get("/tasks")).json() if t["id"] == str(task.id)]
        sessions = (await client.get(f"/tasks/{task.id}/sessions")).json()
        missing = await client.get(f"/tasks/{uuid.uuid4()}/sessions")
    assert (listed["last_session_id"], listed["session_count"]) == (None, 2)
    assert [s["id"] for s in sessions] == ids
    assert [s["has_result"] for s in sessions] == [False, True]
    assert [s["question"] for s in sessions] == ["And Easter?", None]
    assert all(s["archived_at"] and s["mode"] == "m-history" for s in sessions)
    assert missing.status_code == 404


async def _paused(sessionmaker, mode, agent, *turns, approval="wanted") -> tuple[str, uuid.UUID]:
    """A task whose only session is paused after these turns."""
    task = await _make_task(sessionmaker)
    async with sessionmaker() as db:
        row = Session(task_id=task.id, mode_id=mode.id, status="needs_human", plan_approval=approval,
                      started_at=datetime.now(timezone.utc))
        db.add(row)
        await db.flush()
        db.add_all([Turn(session_id=row.id, seq=i, speaker_id=agent.id, content=c) for i, c in enumerate(turns, 1)])
        await db.commit()
        return str(task.id), row.id


async def _make_agent(sessionmaker) -> Agent:
    async with sessionmaker() as db:
        row = Agent(kind="native", name="architect", role="architect")
        db.add(row)
        await db.commit()
        return row


async def test_a_waiting_plan_is_marked_in_the_task_list_and_the_past_sessions(live_sessionmaker):
    mode, agent = await _make_mode(live_sessionmaker, "build"), await _make_agent(live_sessionmaker)
    plan = "Plan.\nVERDICT: planned"
    waiting, waiting_session = await _paused(live_sessionmaker, mode, agent, "Which file?", plan)
    others = [await _paused(live_sessionmaker, mode, agent, plan, approval="approved"),  # paused later in the Build
              await _paused(live_sessionmaker, mode, agent),  # before there was a plan
              await _paused(live_sessionmaker, mode, agent, plan, "Which file?"),  # the latest turn is no plan
              await _paused(live_sessionmaker, mode, agent, plan, approval=None)]  # nobody asked to approve it
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        async def past(task_id):
            return [s["plan_waits"] for s in (await client.get(f"/tasks/{task_id}/sessions")).json()]
        listed = {t["id"]: t["plan_waits"] for t in (await client.get("/tasks")).json()}
        assert listed[waiting] is True and await past(waiting) == [True]
        for task_id, _ in others:
            assert listed[task_id] is False and await past(task_id) == [False]
        async with live_sessionmaker() as db:
            (await db.get(Session, waiting_session)).archived_at = datetime.now(timezone.utc)
            await db.commit()
        assert await past(waiting) == [True]


async def test_the_task_list_runs_as_many_statements_for_three_waiting_plans_as_for_one(live_sessionmaker):
    """The board reads the list every few seconds."""
    mode, agent = await _make_mode(live_sessionmaker, "build"), await _make_agent(live_sessionmaker)
    statements: list[str] = []

    def count(conn, cursor, statement, *_):
        statements.append(statement)

    async def read(client) -> tuple[int, int]:
        statements.clear()
        listed = (await client.get("/tasks")).json()
        return sum(t["plan_waits"] for t in listed), len(statements)

    engine = get_engine().sync_engine  # the app's own engine, not the fixture's
    event.listen(engine, "before_cursor_execute", count)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            await _paused(live_sessionmaker, mode, agent, "VERDICT: planned")
            waiting, one = await read(client)
            assert waiting == 1 and any("FROM turn" in s for s in statements)  # the count sees the query for the plans
            for _ in range(2):
                await _paused(live_sessionmaker, mode, agent, "VERDICT: planned")
            assert await read(client) == (3, one)
    finally:
        event.remove(engine, "before_cursor_execute", count)


# ---------------------------------------------------------------- PUT /tasks/{id}

async def test_a_task_can_be_edited_unless_a_session_is_running(live_sessionmaker):
    task, mode = await _make_task(live_sessionmaker), await _make_mode(live_sessionmaker, "edit-mode")
    async with live_sessionmaker() as db:
        row = Session(task_id=task.id, mode_id=mode.id, status="active")
        db.add(row)
        await db.commit()
        session_id = row.id
    new = {"title": "Better title", "brief": "Sharper brief", "output_type": "decision", "success_criteria": "One page"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        busy = await client.put(f"/tasks/{task.id}", json=new)
        assert busy.status_code == 409 and busy.json()["detail"]["error"]["code"] == "task_busy"
        async with live_sessionmaker() as db:
            (await db.get(Session, session_id)).status = "needs_human"
            await db.commit()
        ok = await client.put(f"/tasks/{task.id}", json=new)
        assert ok.status_code == 200 and {k: ok.json()["task"][k] for k in new} == new
        listed = (await client.get("/tasks")).json()  # the form is filled from the list, so every field must be in it
        assert {k: listed[0][k] for k in new} == new
        assert (await client.put(f"/tasks/{task.id}", json={**new, "title": "  "})).status_code == 422
        assert (await client.put(f"/tasks/{uuid.uuid4()}", json=new)).status_code == 404
