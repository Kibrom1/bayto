"""Sessions of one task share a sandbox. Each must start with a clean inbox and with the team it asked for, and an
abandoned turn must not go on working inside the sandbox. The scripts run in a real bash against a temporary HOME."""
import asyncio
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select

from orchestrator.models import Sandbox
from orchestrator.sandbox.local import (SESSION_CURRENT_PROBE, SESSION_RESET, TURN_KILL, LocalSbxSandboxProvider,
                                        team_fingerprint, team_fits)
from orchestrator.sandbox.provider import SandboxCommandError, SandboxProviderError, SeatSpec

from test_local_sandbox import FakeSbxRunner, _BlockingStream, _collect, _fake_info, _make_task

DEV = SeatSpec(role="developer", name="Developer", brief="Build it.", model="m1", tools=("Bash",))
QA = SeatSpec(role="qa", name="QA", brief="Test it.", model="m1")


# ---- the scripts themselves

def _bash(home: Path, script: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", script, "_", *args], env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
                          capture_output=True, text=True, timeout=20)


@pytest.fixture
def home(tmp_path):
    factory = tmp_path / "work" / "factory"
    for d in ("messages", "claims/.seq.lock", "ready", "evidence", "tool-flags"):
        (factory / d).mkdir(parents=True)
    (factory / "messages" / "old.json").write_text("{}")
    (factory / "state.json").write_text('{"stage": "done"}')
    (factory / "tool-flags" / "developer").write_text("--x")
    return tmp_path


def test_a_new_session_gets_a_clean_inbox_and_the_old_one_is_kept_out_of_the_seats_reach(home):
    factory = home / "work" / "factory"
    assert _bash(home, SESSION_CURRENT_PROBE, "s1").returncode != 0
    done = _bash(home, SESSION_RESET, "s1")
    assert done.returncode == 0, done.stderr

    assert sorted(p.name for p in factory.iterdir()) == ["evidence", "session-id", "tool-flags"]
    assert (factory / "tool-flags" / "developer").exists()  # delivered by the launcher, not by a session
    kept = list((home / ".bayto-sessions").glob("unknown-*/messages/old.json"))
    assert len(kept) == 1  # moved, not deleted, and not under ~/work, which seats may read
    assert _bash(home, SESSION_CURRENT_PROBE, "s1").returncode == 0
    assert _bash(home, SESSION_CURRENT_PROBE, "s2").returncode != 0

    (factory / "messages").mkdir()
    (factory / "messages" / "from-s1.json").write_text("{}")
    assert _bash(home, SESSION_RESET, "s2").returncode == 0
    assert list((home / ".bayto-sessions").glob("s1-*/messages/from-s1.json"))
    assert not (factory / "messages").exists()


def test_reset_works_on_a_sandbox_no_session_has_used(tmp_path):
    (tmp_path / "work" / "factory" / "evidence").mkdir(parents=True)
    assert _bash(tmp_path, SESSION_RESET, "s1").returncode == 0


def test_kill_turn_without_a_running_turn_is_harmless(tmp_path):
    (tmp_path / "work" / "factory").mkdir(parents=True)
    assert _bash(tmp_path, TURN_KILL, "developer").returncode == 0


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc, as the Linux sandbox has")
@pytest.mark.parametrize("name,killed", [("claude", True), ("unrelated", False)])
def test_kill_turn_ends_claude_only(tmp_path, name, killed):
    factory = tmp_path / "work" / "factory"
    factory.mkdir(parents=True)
    proc = subprocess.Popen(["bash", "-c", f"exec -a {name} python3 -c 'import time; time.sleep(30)' -p x"])
    try:
        (factory / "turn-developer.pid").write_text(str(proc.pid))
        import time
        time.sleep(0.5)
        _bash(tmp_path, TURN_KILL, "developer")
        time.sleep(0.2)
        assert (proc.poll() is not None) is killed
        assert not (factory / "turn-developer.pid").exists()
    finally:
        proc.kill()
        proc.wait()


# ---- begin_session

class SessionRunner(FakeSbxRunner):
    """Keeps the sandbox's session marker, as the real scripts do."""
    marker: str | None = None
    reset_code = 0

    def run(self, argv, *, timeout=None):
        assert timeout is not None, f"no time limit on {argv[:3]}"
        if SESSION_CURRENT_PROBE in argv:
            self.calls.append(argv)
            return subprocess.CompletedProcess(argv, 0 if self.marker == argv[-1] else 1, "", "")
        if SESSION_RESET in argv:
            self.calls.append(argv)
            if self.reset_code == 0:
                self.marker = argv[-1]
            return subprocess.CompletedProcess(argv, self.reset_code, "", "disk full")
        return super().run(argv, timeout=timeout)


async def test_begin_session_replaces_the_team_once_per_session():
    runner = SessionRunner()
    runner.team_alive = True
    provider = LocalSbxSandboxProvider(None, runner=runner, team_poll_interval=0)
    first, second = uuid.uuid4(), uuid.uuid4()

    await provider.begin_session(_fake_info(name="sbx-x"), first)
    assert runner.kills == 1 and runner.marker == str(first)
    await provider.start_team(_fake_info(name="sbx-x"))
    await provider.begin_session(_fake_info(name="sbx-x"), first)  # Resume or an orchestrator restart: nothing changes
    assert runner.kills == 1 and runner.team_alive
    await provider.begin_session(_fake_info(name="sbx-x"), second)
    assert runner.kills == 2 and runner.marker == str(second)


async def test_a_failed_reset_fails_the_start_instead_of_mixing_sessions():
    runner = SessionRunner()
    runner.reset_code = 1
    with pytest.raises(SandboxCommandError, match="disk full"):
        await LocalSbxSandboxProvider(None, runner=runner).begin_session(_fake_info(name="sbx-x"), uuid.uuid4())


async def test_a_stuck_sandbox_is_reported():
    class Stuck(FakeSbxRunner):
        def run(self, argv, *, timeout=None):
            raise subprocess.TimeoutExpired(argv, timeout)
    with pytest.raises(SandboxProviderError, match="did not answer"):
        await LocalSbxSandboxProvider(None, runner=Stuck()).begin_session(_fake_info(name="sbx-x"), uuid.uuid4())


# ---- the sandbox fits the session's team

def test_team_fits():
    built = team_fingerprint([DEV, QA], "/repo")
    assert team_fits(built, team_fingerprint([DEV, QA], "/repo"))
    assert team_fits(built, team_fingerprint([DEV], "/repo"))          # an agent was removed
    assert not team_fits(team_fingerprint([DEV], "/repo"), built)      # one was added
    assert not team_fits(built, team_fingerprint([DEV, QA], None))     # another repository
    changed = SeatSpec(role="qa", name="QA", brief="Test it.", model="m2")
    assert not team_fits(built, team_fingerprint([DEV, changed], "/repo"))
    assert team_fits(None, built)                                      # built before this was recorded


async def _provider(sm, runner):
    built = []

    async def provision(name, seats, workspace=None):
        built.append(([s.role for s in seats], workspace))
        if getattr(runner, "build_fails", False):
            raise SandboxProviderError("no space")
    return LocalSbxSandboxProvider(sm, runner=runner, provisioner=provision), built


async def test_a_session_with_another_team_gets_the_sandbox_rebuilt(live_sessionmaker):
    runner = FakeSbxRunner()
    provider, built = await _provider(live_sessionmaker, runner)
    task_id = await _make_task(live_sessionmaker)

    await provider.create(task_id, name="sbx-x", seats=[QA])
    await provider.create(task_id, name="sbx-x", seats=[QA])
    assert len(built) == 1 and runner.calls == []  # same team: reused
    provider._login_ok["sbx-x"] = float("inf")

    info = await provider.create(task_id, name="sbx-x", seats=[DEV, QA], workspace="/repo")  # Continue as Build
    assert built[-1] == (["developer", "qa"], "/repo") and info.status == "running"
    assert [c[:2] for c in runner.calls] == [["env", "rm"]]
    assert "sbx-x" not in provider._login_ok  # the new sandbox's login has not been checked


async def test_a_failed_rebuild_is_not_taken_for_a_live_team(live_sessionmaker):
    runner = FakeSbxRunner()
    provider, built = await _provider(live_sessionmaker, runner)
    task_id = await _make_task(live_sessionmaker)
    await provider.create(task_id, name="sbx-x", seats=[QA])
    runner.build_fails = True
    with pytest.raises(SandboxProviderError, match="no space"):
        await provider.create(task_id, name="sbx-x", seats=[DEV])
    async with live_sessionmaker() as db:
        assert (await db.scalar(select(Sandbox).where(Sandbox.task_id == task_id))).status == "removed"
    runner.build_fails = False
    await provider.create(task_id, name="sbx-x", seats=[QA])  # the first team again: must build, its sandbox is gone
    assert len(built) == 3


# ---- an abandoned turn

async def test_a_cancelled_turn_is_ended_inside_the_sandbox_too():
    stream = _BlockingStream()

    class R(FakeSbxRunner):
        def stream(self, argv, *, stdin):
            return stream

    runner = R()
    task = asyncio.create_task(_collect(LocalSbxSandboxProvider(None, runner=runner)))
    for _ in range(100):
        if stream.inside_next.is_set():
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)
    assert [TURN_KILL in c for c in runner.calls] == [True]


async def test_a_turn_that_ended_by_itself_is_not_killed():
    runner = FakeSbxRunner()
    runner.stream_lines = ['{"type":"result","subtype":"success","is_error":false,"result":"done"}']
    await _collect(LocalSbxSandboxProvider(None, runner=runner))
    assert runner.calls == []
