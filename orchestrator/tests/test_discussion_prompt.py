"""What a seat is told about the task's repository depends on whether it may change it."""
from test_local_fallback_runner import _setup
from test_moderator_runner import _set_task

WS = {"repo_path": "/r", "base_branch": "main", "test_command": "pytest"}


async def test_only_build_seats_are_told_about_commands(tmp_path, live_sessionmaker):
    session_id, runner, _, _ = await _setup(tmp_path, live_sessionmaker, [[]], fallback=False)
    await _set_task(live_sessionmaker, session_id, workspace=WS)
    text = await runner._task_text()
    assert "your working directory" in text and "Test command" not in text and "blocked" not in text
    runner._pipeline = True
    text = await runner._task_text()
    assert "Test command: pytest" in text and "This is a discussion" not in text
