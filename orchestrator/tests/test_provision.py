"""Team-sandbox provisioning: the role catalog written from session agents must round-trip through
the repo's roster builder, and create() must use the provisioner when it is given seats."""
import asyncio
import subprocess
import uuid
from pathlib import Path

import pytest
from acp.roster import build_team, load_catalog

from orchestrator.sandbox.local import LocalSbxSandboxProvider
from orchestrator.sandbox.provider import SandboxProviderError, SeatSpec
from orchestrator.sandbox.provision import provision_team_sandbox, seat_id, write_catalog

SEATS = [
    SeatSpec(role="pm", name="PM", brief="You own scope.\n\nStance: scope-discipline", model="claude-sonnet-5"),
    SeatSpec(role="qa-tester", name="QA Tester", brief="Break it.", tools=("Bash",)),
    SeatSpec(role="pm", name="PM again", brief="duplicate role is collapsed"),
]


@pytest.fixture(autouse=True)
def _own_data_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("BAYTO_FACTORY_ROOT", str(tmp_path / "data"))


def test_seat_id_is_a_safe_slug():
    assert seat_id("E2E Tester") == "e2e-tester"
    assert seat_id("  ") == "seat"


def test_catalog_round_trips_through_the_roster_builder(tmp_path):
    roles, roster = tmp_path / "roles", tmp_path / "roster.txt"
    ids = write_catalog(SEATS, roles, roster)
    assert ids == ["pm", "qa-tester"]
    entries = [{"role": p[0], **({"model": p[1]} if len(p) > 1 else {})}
               for p in (line.split() for line in roster.read_text().splitlines())]
    res = build_team(entries, load_catalog(roles), tmp_path / "out", comms="crew")
    assert res["seats"] == ["pm", "qa-tester"]
    team = (tmp_path / "out" / "team.tsv").read_text().splitlines()
    assert team[0].split("\t")[3] == "claude-sonnet-5"
    assert "You own scope." in (tmp_path / "out" / "roles" / "pm.md").read_text()
    # read-only by default; Bash is only opened for the agent that asked for it
    assert "Write" in res["tools"]["pm"]["deny"] and "Bash(handoff:*)" in res["tools"]["pm"]["allow"]
    assert "Bash" in res["tools"]["qa-tester"]["allow"]


def test_missing_script_or_empty_roster_fail_with_a_clear_message(tmp_path):
    with pytest.raises(SandboxProviderError, match="not found"):
        asyncio.run(provision_team_sandbox("x", SEATS, repo_root=tmp_path))
    (tmp_path / "dev-team").mkdir()
    (tmp_path / "dev-team" / "run.sh").write_text("exit 0\n")
    with pytest.raises(SandboxProviderError, match="empty roster"):
        asyncio.run(provision_team_sandbox("x", [], repo_root=tmp_path))


def test_script_failure_surfaces_its_output(tmp_path):
    (tmp_path / "dev-team").mkdir()
    (tmp_path / "dev-team" / "run.sh").write_text('echo "boom: $1" >&2; exit 3\n')
    with pytest.raises(SandboxProviderError, match="exited 3.*boom: sbx-1"):
        asyncio.run(provision_team_sandbox("sbx-1", SEATS, repo_root=tmp_path))


def test_script_receives_roster_and_roles_dir(tmp_path):
    (tmp_path / "dev-team").mkdir()
    (tmp_path / "dev-team" / "run.sh").write_text(
        'cat "$ROSTER" > "$0.roster"; ls "$BAYTO_ROLES_DIR" > "$0.roles"; echo "$SESSION $NO_SWITCH" > "$0.env"\n')
    asyncio.run(provision_team_sandbox("sbx-2", SEATS, repo_root=tmp_path))
    run = tmp_path / "dev-team" / "run.sh"
    assert Path(f"{run}.roster").read_text().split() == ["pm", "claude-sonnet-5", "qa-tester"]
    assert "pm.yaml" in Path(f"{run}.roles").read_text()
    assert Path(f"{run}.env").read_text().strip() == "none 1"


async def test_create_uses_the_provisioner_instead_of_env_create(live_sessionmaker):
    from orchestrator.models import Task
    from test_local_sandbox import FakeSbxRunner

    calls = []

    async def provisioner(name, seats):
        calls.append((name, [s.role for s in seats]))

    runner = FakeSbxRunner()
    async with live_sessionmaker() as db:
        task = Task(title="t", brief="b", output_type="analysis")
        db.add(task)
        await db.commit()
        task_id = task.id
    provider = LocalSbxSandboxProvider(live_sessionmaker, runner=runner, provisioner=provisioner)
    info = await provider.create(task_id, name="sbx-p", seats=SEATS)
    assert calls == [("sbx-p", ["pm", "qa-tester", "pm"])]
    assert runner.calls == []  # no bare `sbx env create`
    assert info.name == "sbx-p" and info.status == "running"


def test_the_real_launcher_mounts_the_workspace_when_given_one():
    script = (Path(__file__).resolve().parents[2] / "dev-team" / "run.sh").read_text()
    assert 'mount="${BAYTO_WORKSPACE_REPO:-$repo}"' in script
    assert 'launch-factory.sh" "$name" "$mount"' in script


async def test_create_passes_the_workspace_only_when_there_is_one(live_sessionmaker):
    from orchestrator.models import Task
    from test_local_sandbox import FakeSbxRunner

    calls = []

    async def provisioner(name, seats, **kw):
        calls.append(kw)

    async with live_sessionmaker() as db:
        t1, t2 = Task(title="a", brief="b", output_type="x"), Task(title="c", brief="d", output_type="x")
        db.add_all([t1, t2])
        await db.commit()
        ids = (t1.id, t2.id)
    provider = LocalSbxSandboxProvider(live_sessionmaker, runner=FakeSbxRunner(), provisioner=provisioner)
    await provider.create(ids[0], name="sbx-w1", seats=SEATS, workspace="/work/proj")
    await provider.create(ids[1], name="sbx-w2", seats=SEATS)
    assert calls == [{"workspace": "/work/proj"}, {}]


async def test_create_removes_a_stale_sandbox_of_the_same_name_and_tries_again(live_sessionmaker):
    """A row that is not running while sbx still has the sandbox made every second session on a task fail with
    'sandbox ... already exists'. The stale one is removed and the create retried once."""
    from orchestrator.models import Task
    from orchestrator.sandbox.provider import SandboxProviderError
    from test_local_sandbox import FakeSbxRunner

    attempts = []

    async def provisioner(name, seats, **kw):
        attempts.append(name)
        if len(attempts) == 1:
            raise SandboxProviderError(f'error: sandbox "{name}" already exists; remove it with `sbx env rm`')

    runner = FakeSbxRunner()
    async with live_sessionmaker() as db:
        task = Task(title="t", brief="b", output_type="analysis")
        db.add(task)
        await db.commit()
        task_id = task.id
    provider = LocalSbxSandboxProvider(live_sessionmaker, runner=runner, provisioner=provisioner)
    info = await provider.create(task_id, name="sbx-stale", seats=SEATS)
    assert attempts == ["sbx-stale", "sbx-stale"]
    [rm] = [c for c in runner.calls if c[:2] == ["env", "rm"]]
    assert rm[2].endswith("sbxenv.yaml") and rm[3:] == ["--env-arg", "name=sbx-stale", "--force"]  # a path, never a bare name
    assert info.status == "running"


async def test_create_does_not_retry_for_other_errors(live_sessionmaker):
    import pytest
    from orchestrator.models import Task
    from orchestrator.sandbox.provider import SandboxProviderError
    from test_local_sandbox import FakeSbxRunner

    async def provisioner(name, seats, **kw):
        raise SandboxProviderError("docker is not running")

    runner = FakeSbxRunner()
    async with live_sessionmaker() as db:
        task = Task(title="t", brief="b", output_type="analysis")
        db.add(task)
        await db.commit()
        task_id = task.id
    provider = LocalSbxSandboxProvider(live_sessionmaker, runner=runner, provisioner=provisioner)
    with pytest.raises(SandboxProviderError, match="docker"):
        await provider.create(task_id, name="sbx-other", seats=SEATS)
    assert runner.calls == []


def _fake_run_sh(tmp_path):
    (tmp_path / "dev-team").mkdir()
    (tmp_path / "dev-team" / "run.sh").write_text('printf "%s\\n%s\\n" "${BAYTO_COMMS:-}" "${BAYTO_WORKSPACE_REPO:-}" > "$0.env"\n')
    return tmp_path / "dev-team" / "run.sh.env"


def test_a_team_without_a_repository_gets_an_empty_one_and_not_this_projects(tmp_path):
    seen = _fake_run_sh(tmp_path)
    for _ in range(2):  # made once, reused after
        asyncio.run(provision_team_sandbox("sbx-4", SEATS, repo_root=tmp_path))
        folder = Path(seen.read_text().splitlines()[1])
        assert folder.is_relative_to(tmp_path / "data") and [p.name for p in folder.iterdir()] == [".git"]
    asyncio.run(provision_team_sandbox("sbx-4", SEATS, repo_root=tmp_path, workspace="/their/repo"))
    assert seen.read_text().splitlines()[1] == "/their/repo"


def test_streamed_seats_are_briefed_to_reply_and_not_to_message(tmp_path, monkeypatch):
    seen = _fake_run_sh(tmp_path)
    monkeypatch.setenv("BAYTO_STREAMING_TURNS", "1")
    asyncio.run(provision_team_sandbox("sbx-5", SEATS, repo_root=tmp_path))
    assert seen.read_text().splitlines()[0] == "reply"
    monkeypatch.delenv("BAYTO_STREAMING_TURNS")
    asyncio.run(provision_team_sandbox("sbx-5", SEATS, repo_root=tmp_path))
    assert seen.read_text().splitlines()[0] == ""


def test_the_roster_script_leaves_this_projects_rules_out_of_a_reply_brief(tmp_path):
    import os
    import sys
    repo = Path(__file__).resolve().parents[2]
    roles, roster = tmp_path / "roles", tmp_path / "roster.txt"
    write_catalog(SEATS, roles, roster)
    for comms, rules in (("reply", False), ("crew", True)):
        out = tmp_path / comms
        done = subprocess.run([sys.executable, str(repo / "dev-team" / "build-roster.py"), str(out), str(roster)], text=True,
                              capture_output=True, env={**os.environ, "BAYTO_ROLES_DIR": str(roles), "BAYTO_COMMS": comms})
        assert done.returncode == 0, done.stderr
        assert ("## Project rules" in (out / "roles" / "pm.md").read_text()) is rules
