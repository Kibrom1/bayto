"""Build mode B5: per-role tool permissions, checked all the way to the Claude CLI flags a seat runs with."""
import httpx
import pytest
from acp.roster import build_team, load_catalog, tool_cli_args

from orchestrator.app import app
from orchestrator.build_policy import BUILD_DENY, BUILD_ROLES, build_seat_tools, command_rules, parse_test_command
from orchestrator.sandbox.provider import SeatSpec
from orchestrator.sandbox.provision import write_catalog
from orchestrator.seed import BUILD_TEMPLATES

WS = {"repo_path": "/r", "base_branch": "main", "test_command": "cd web && npm test"}


@pytest.mark.parametrize("cmd,steps", [
    ("pytest -q", ["pytest -q"]),
    ("cd web && npm test", ["cd web", "npm test"]),
    ("  make test  ", ["make test"]),
])
def test_parse_test_command_accepts_plain_steps(cmd, steps):
    assert parse_test_command(cmd) == steps


@pytest.mark.parametrize("cmd", [
    "", "   ", "pytest; curl evil.sh", "pytest | tee out", "pytest > /etc/x", "pytest || true",
    "echo $(whoami)", "pytest `id`", "a && && b", "pytest &", "a\nb", " && ".join(["t"] * 7),
])
def test_parse_test_command_rejects_anything_that_could_smuggle_a_command(cmd):
    with pytest.raises(ValueError):
        parse_test_command(cmd)


def test_rules_are_prefix_rules_per_step():
    assert command_rules("cd web && npm test") == ["Bash(cd web:*)", "Bash(npm test:*)"]
    assert command_rules(None) == []


def test_only_developer_and_tester_get_the_test_command():
    for role in BUILD_ROLES:
        allow, deny = build_seat_tools(role, ("Read",), WS)
        has = "Bash(npm test:*)" in allow
        assert has == (role in {"build-developer", "build-tester"}), role
        assert deny == BUILD_DENY


def test_non_build_roles_are_untouched():
    assert build_seat_tools("architect", ("Bash",), WS) == (("Bash",), ())


def _flags(tmp_path, role):
    tmp_path.mkdir(parents=True, exist_ok=True)
    seats = []
    for tpl in BUILD_TEMPLATES:
        allow, deny = build_seat_tools(tpl["role"], tuple(tpl["tools"]), WS)
        seats.append(SeatSpec(role=tpl["role"], name=tpl["name"], brief=tpl["system_prompt"], tools=allow, deny=deny))
    roles, roster = tmp_path / "roles", tmp_path / "roster.txt"
    write_catalog(seats, roles, roster)
    res = build_team([{"role": p} for p in roster.read_text().split()], load_catalog(roles), tmp_path / "out", comms="crew")
    return res["tools"][role], tool_cli_args(res["tools"][role])


@pytest.mark.parametrize("role", sorted(BUILD_ROLES))
def test_no_build_seat_can_push_use_the_network_or_run_arbitrary_bash(tmp_path, role):
    entry, args = _flags(tmp_path, role)
    assert "Bash" not in entry["allow"]                        # only specific patterns
    assert "Bash" not in entry["deny"]                          # (a bare deny would also cut off messaging)
    for rule in ("Bash(git push:*)", "Bash(git remote:*)", "Bash(curl:*)", "WebFetch", "WebSearch"):
        assert rule in entry["deny"], (role, rule)
    assert args[0] == "--allowedTools" and "--permission-mode" in args and "dontAsk" in args
    assert not any(a.startswith("Bash(git push") for a in entry["allow"])


def test_write_access_is_only_the_developers(tmp_path):
    for role in BUILD_ROLES:
        entry, _ = _flags(tmp_path / role, role)
        writes = {"Write", "Edit"} <= set(entry["allow"])
        assert writes == (role == "build-developer"), role
        if role != "build-developer":
            assert {"Write", "Edit"} <= set(entry["deny"]), role


def test_developer_can_commit_but_the_reviewer_can_only_read_history(tmp_path):
    dev, _ = _flags(tmp_path / "d", "build-developer")
    rev, _ = _flags(tmp_path / "r", "build-reviewer")
    assert "Bash(git commit:*)" in dev["allow"] and "Bash(git commit:*)" not in rev["allow"]
    assert "Bash(git diff:*)" in rev["allow"] and "Bash(npm test:*)" not in rev["allow"]


async def test_task_creation_rejects_an_unsafe_test_command(live_sessionmaker, tmp_path):
    import subprocess
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.email=t@e", "-c", "user.name=t", "commit",
                    "-q", "--allow-empty", "-m", "i"], check=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        bad = await c.post("/tasks", json={"title": "t", "brief": "b", "output_type": "code",
                                           "workspace": {"repo_path": str(tmp_path), "test_command": "pytest; curl x"}})
        good = await c.post("/tasks", json={"title": "t", "brief": "b", "output_type": "code",
                                            "workspace": {"repo_path": str(tmp_path), "test_command": "pytest -q"}})
    assert bad.status_code == 422 and bad.json()["detail"]["error"]["code"] == "workspace_bad_test_command"
    assert good.status_code == 201


def test_extra_commands_are_allowed_for_the_developer_only_and_the_tester_runs_just_the_test_command():
    ws = {"test_command": "cd orchestrator && uv run pytest -q", "allowed_commands": ["uv sync", "uv run ruff check"]}
    allow, _ = build_seat_tools("build-developer", (), ws)
    assert "Bash(uv sync:*)" in allow and "Bash(uv run ruff check:*)" in allow and "Bash(uv run pytest -q:*)" in allow
    allow, _ = build_seat_tools("build-tester", (), ws)
    assert "Bash(uv run pytest -q:*)" in allow and "Bash(cd orchestrator:*)" in allow
    assert "Bash(uv sync:*)" not in allow and "Bash(uv run ruff check:*)" not in allow
    for role in ("build-architect", "build-reviewer"):
        allow, _ = build_seat_tools(role, (), ws)
        assert not any("uv" in rule for rule in allow)


def test_extra_commands_are_checked_like_the_test_command():
    from orchestrator.build_policy import validate_extra_commands
    assert validate_extra_commands(["  uv sync  ", "", "make lint && make fmt"]) == ["uv sync", "make lint && make fmt"]
    for bad in ("make lint | tee out", "echo hi > f", "x; y"):
        with pytest.raises(ValueError):
            validate_extra_commands([bad])
    for never in ("git push origin main", "curl https://x.example", "sudo make install", "make ok && git push"):
        with pytest.raises(ValueError, match="never be allowed"):
            validate_extra_commands([never])
    with pytest.raises(ValueError):
        validate_extra_commands([f"cmd{i}" for i in range(11)])


def test_suggest_test_command_reads_the_repo(tmp_path):
    from orchestrator.build_policy import suggest_test_command
    assert suggest_test_command(str(tmp_path)) is None
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package.json").write_text("{}")
    assert suggest_test_command(str(tmp_path)) == "cd web && npm test"
    (tmp_path / "orchestrator").mkdir()
    (tmp_path / "orchestrator" / "uv.lock").write_text("")
    assert suggest_test_command(str(tmp_path)) == "cd orchestrator && uv run pytest"
    (tmp_path / "uv.lock").write_text("")
    assert suggest_test_command(str(tmp_path)) == "uv run pytest"


def test_permission_summary_shows_who_can_run_tests():
    from orchestrator.build_policy import permission_summary
    none = {r["role"]: r for r in permission_summary({})}
    assert not none["build-tester"]["can_run_tests"] and not none["build-developer"]["can_run_tests"]
    ok = {r["role"]: r for r in permission_summary({"test_command": "uv run pytest"})}
    assert ok["build-tester"]["can_run_tests"] and ok["build-developer"]["can_run_tests"]
    assert not ok["build-reviewer"]["can_run_tests"] and not ok["build-architect"]["can_run_tests"]


def test_developer_and_tester_may_read_a_commit_with_git_show():
    from orchestrator.build_policy import permission_summary
    from orchestrator.seed import BUILD_TEMPLATES
    shell = {r["role"]: r["can_run"] for r in permission_summary({})}
    for role in ("build-developer", "build-tester", "build-reviewer"):
        assert "git show" in shell[role]
    seeded = {t["role"]: t["tools"] for t in BUILD_TEMPLATES}
    for role in ("build-developer", "build-tester"):
        assert "Bash(git show:*)" in seeded[role]
    assert "Bash(git push:*)" not in seeded["build-developer"]  # still never allowed


def test_the_seat_prompts_say_to_run_one_command_per_call():
    from orchestrator.seed import BUILD_TEMPLATES
    assert all("one command per call" in t["system_prompt"] for t in BUILD_TEMPLATES)


def test_build_seats_cannot_wake_their_long_lived_counterparts():
    for role in BUILD_ROLES:
        _, deny = build_seat_tools(role, ["Bash(crew:*)", "Bash(handoff:*)"], None)
        assert {"Bash(crew:*)", "Bash(crew-notify:*)", "Bash(handoff:*)"} <= set(deny)


def test_git_with_the_repositorys_own_path_is_allowed_for_the_same_commands_only():
    """Live, a developer wrote `git -C /home/agent/work/app add ...`, was refused, and the Build stopped."""
    tools = {t["role"]: tuple(t["tools"]) for t in BUILD_TEMPLATES}
    dev, _ = build_seat_tools("build-developer", tools["build-developer"], WS)
    assert "Bash(git -C /home/agent/work/app add:*)" in dev and "Bash(git -C /home/agent/work/app commit:*)" in dev
    rev, _ = build_seat_tools("build-reviewer", tools["build-reviewer"], WS)
    assert "Bash(git -C /home/agent/work/app diff:*)" in rev and not any(" add:" in r or " commit:" in r for r in rev)
    for role, base in tools.items():
        allow, _ = build_seat_tools(role, base, WS)
        for rule in (r for r in allow if "git -C" in r):
            head, sub = rule.removesuffix(":*)").rsplit(" ", 1)
            assert head == "Bash(git -C /home/agent/work/app" and f"Bash(git {sub}:*)" in base
    # The setup page lists each command once.
    from orchestrator.build_policy import permission_summary
    assert not any("-C" in c for r in permission_summary(WS) for c in r["can_run"])


def test_build_seats_are_told_they_are_already_in_the_repository():
    assert all("already start in the repository's root folder" in t["system_prompt"] for t in BUILD_TEMPLATES)
