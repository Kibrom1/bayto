"""Roster + role catalog -> team.tsv, per-role briefs, tool policy and network allowlist (M1.8/M1.9)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

DEFAULT_MODEL = "claude-haiku"
COMMS = ("acp", "crew", "reply")
FACTORY_DIR = "/home/agent/work/factory"
# Seats whose catalog profile denies Bash still need a shell to talk to the team; these are the only commands they get.
MESSAGING_BASH = {
    "crew": ["Bash(handoff:*)", "Bash(crew:*)", f"Bash(touch {FACTORY_DIR}/ready/*)"],
    "acp": ["Bash(acp:*)"],
    "reply": [],
}


class RosterError(ValueError):
    pass


def load_catalog(root: str | Path) -> dict[str, dict[str, Any]]:
    root = Path(root)
    cat = {}
    for f in sorted(root.glob("*.yaml")):
        d = yaml.safe_load(f.read_text())
        brief = root / f"{d['id']}.md"
        d["_brief_text"] = brief.read_text() if brief.exists() else f"# {d['name']}\n"
        cat[d["id"]] = d
    return cat


def _seat_ids(entries: list[dict]) -> list[str]:
    seen: dict[str, int] = {}
    out = []
    for e in entries:
        n = seen.get(e["role"], 0) + 1
        seen[e["role"]] = n
        out.append(e["role"] if n == 1 else f"{e['role']}-{n}")
    return out


def build_team(entries: list[dict], catalog: dict[str, dict], out_dir: str | Path, topic: str = "",
               default_model: str = DEFAULT_MODEL, conversation: str = "task", comms: str = "acp",
               extra: str = "") -> dict[str, Any]:
    """entries: [{"role": id, "model": optional, "harness": optional, "provider": optional}, ...]

    comms: "acp" briefs use the `acp` CLI; "crew" briefs use the workshop-style `handoff read` / `crew send`
    commands that a team sandbox provides; "reply" is for seats whose reply is the message, so they get no commands.
    extra: project rules appended to every brief.
    """
    if comms not in COMMS:
        raise RosterError(f"unknown comms {comms!r}; known: {list(COMMS)}")
    if not entries:
        raise RosterError("roster is empty")
    for e in entries:
        if e["role"] not in catalog:
            raise RosterError(f"unknown role {e['role']!r}; known: {sorted(catalog)}")
    out = Path(out_dir)
    (out / "roles").mkdir(parents=True, exist_ok=True)
    seats = _seat_ids(entries)

    team_rows, tools, network = [], {}, set()
    for seat, e in zip(seats, entries):
        role = catalog[e["role"]]
        model = e.get("model", default_model)
        team_rows.append(f"{seat}\t{e.get('harness', 'claude')}\t{e.get('provider', 'anthropic')}\t{model}")
        allow, deny = list(role["tools"]["allow"]), list(role["tools"]["deny"])
        if "Bash" in deny:
            deny.remove("Bash")
            allow += MESSAGING_BASH[comms]
            if not any(rule.startswith("Bash(") for rule in allow):
                deny.append("Bash")  # nothing to run at all; a bare "Bash" here would also block an allowed command
        tools[seat] = {"allow": allow, "deny": deny}
        network.update(role.get("team_needs", {}).get("network", []))
    (out / "team.tsv").write_text("\n".join(team_rows) + "\n")

    table = "\n".join(f"- `{s}` — {catalog[e['role']]['name']}: {catalog[e['role']]['responsibility']}"
                      for s, e in zip(seats, entries))
    for seat, e in zip(seats, entries):
        role = catalog[e["role"]]
        if comms == "reply":
            talk = ("Each message gives you the task and what the others have said so far. Your reply is your turn: the "
                    "whole team and the human read it, and nothing else you do reaches them.\n")
        elif comms == "crew":
            talk = (f"Read with `handoff read {seat} --json`, reply with `crew send ROLE \"text\"` (ROLE is a seat above or "
                    f"`human`; it stores the message and wakes the recipient). After sending, end your turn; never poll. "
                    f"{'' if 'Bash' in role['tools']['allow'] else 'Bash is off limits except for `handoff` and `crew` commands.'}\n")
        else:
            talk = (f"Read with `acp read`, reply with `acp send --to ROLE --kind KIND \"text\"` "
                    f"(you may send: {', '.join(role['may_send'])}). After sending, end your turn; never poll.\n")
        text = (f"{role['_brief_text'].rstrip()}\n\n## Your seat\nYou are `{seat}`. Task: {topic or '(sent by the human)'}\n\n"
                f"## The team\n{table}\n- `human` — the person who owns the task; the only one who sends `decision`.\n\n"
                f"## How to talk\n{talk}"
                f"Tools you may use: {', '.join(tools[seat]['allow'])}. Denied: {', '.join(tools[seat]['deny']) or 'none'}.\n")
        if extra.strip():
            text += f"\n## Project rules\n{extra.strip()}\n"
        (out / "roles" / f"{seat}.md").write_text(text)

    (out / "tools.json").write_text(json.dumps(tools, indent=2))
    flags_dir = out / "tool-flags"
    flags_dir.mkdir(exist_ok=True)
    for seat, entry in tools.items():
        (flags_dir / seat).write_text("".join(f"{flag}\n" for flag in tool_cli_args(entry)))
    (out / "network.json").write_text(json.dumps(sorted(network), indent=2))
    roster = {"conversation": conversation, "roles": seats}
    (out / "roster.json").write_text(json.dumps(roster, indent=2))
    return {"seats": seats, "network": sorted(network), "tools": tools, "roster": roster}


def tool_cli_args(entry: dict[str, list[str]]) -> list[str]:
    """A `tools.json` seat entry ({"allow": [...], "deny": [...]}) -> Claude Code CLI flags
    (M1.9). Empty allow/deny lists are omitted rather than passed as empty flags. An allow list
    only restricts a seat under dontAsk (anything not allowed is refused, no prompt), so it
    comes with --permission-mode dontAsk."""
    args: list[str] = []
    allow = entry.get("allow") or []
    deny = entry.get("deny") or []
    if allow:
        args += ["--allowedTools", *allow]
    if deny:
        args += ["--disallowedTools", *deny]
    if allow:
        args += ["--permission-mode", "dontAsk"]
    return args
