"""TurnSummary: a minimal, moderator-owned projection of a Turn row (M2.7) -- not the full
ORM object, so the summarizer/synthesizer never hold a session-attached row (same
reasoning as M2.4's SandboxInfo being a plain dataclass rather than the SQLAlchemy Sandbox
row)."""
from __future__ import annotations

from collections import Counter
from typing import Any

from pydantic import BaseModel


class TurnSummary(BaseModel):
    speaker: str
    content: str
    round: int
    tools: str | None = None  # what the seat used in this turn; None when it was not recorded


def tools_note(tool_calls: Any) -> str | None:
    """`Turn.tool_calls_json` in words: "Read x3, Grep". None when nothing was recorded, which is not the same as an
    empty list: that is a turn known to have used no tools."""
    if not isinstance(tool_calls, list):
        return None
    names = Counter(c["name"][:60] for c in tool_calls if isinstance(c, dict) and isinstance(c.get("name"), str))
    if not names:
        return "none" if not tool_calls else None
    return ", ".join(f"{name} x{n}" if n > 1 else name for name, n in names.items())
