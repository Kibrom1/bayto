"""Headless turn runner events (M1.13 verdict: message-level output is not enough for the room).

A streamed turn is one `claude -p --output-format stream-json --verbose --include-partial-messages`
process run through `sbx exec` in the team sandbox. This module turns its stdout lines into a small set
of events the moderator can publish to the room as they arrive. Grounded in the real stream captured by
`spikes/m1-checks/m1-13-streaming.sh` (event types seen: system/init, stream_event with
content_block_delta/text_delta and thinking_delta, assistant, rate_limit_event, result/success).
Tool-activity events, long turns and several seats streaming at once were NOT covered by that capture.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from ..limits import LimitHit, detect_limit


@dataclass(frozen=True, slots=True)
class TextDelta:
    text: str


@dataclass(frozen=True, slots=True)
class ToolUse:
    """A tool call started (name only; arguments are not streamed to the room)."""
    name: str
    id: str | None = None


@dataclass(frozen=True, slots=True)
class Commands:
    """What is known about shell commands from one line: the command of a call, or how a call ended (`exit_codes`).
    A call that was refused, cut off or left running in the background has no exit code and is not listed."""
    started: dict[str, str] = field(default_factory=dict)
    exit_codes: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class TurnResult:
    text: str
    tokens_in: int  # input + cache creation + cache read: everything the model was fed
    tokens_out: int
    cost: float | None
    session_id: str | None
    is_error: bool = False
    limit: LimitHit | None = None  # set when the CLI reported that the account is out of usage or credit


TurnEvent = TextDelta | ToolUse | Commands | TurnResult
_EXIT_CODE = re.compile(r"(?:Error: )?Exit code (\d+)\b")


def _commands(obj: dict) -> Commands | None:
    """Shell calls in an `assistant` message, and their results in a `user` message (the CLI's shape, captured live
    2026-12-24: a failed command has `is_error` and starts with "Exit code N"; a passed one only `is_error: false`)."""
    message = obj.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return None
    found = Commands()
    detail = obj.get("tool_use_result")
    unfinished = isinstance(detail, dict) and (detail.get("interrupted") or detail.get("backgroundTaskId"))
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use" and block.get("name") == "Bash":
            args = block.get("input")
            command = args.get("command") if isinstance(args, dict) else None
            if isinstance(command, str) and block.get("id") and not args.get("run_in_background"):
                found.started[block["id"]] = command
        elif block.get("type") == "tool_result" and block.get("tool_use_id") and not unfinished:
            text = block.get("content")
            if isinstance(text, list):
                text = "".join(str(b.get("text") or "") for b in text if isinstance(b, dict))
            failed = _EXIT_CODE.match(str(text or ""))
            if not block.get("is_error"):
                found.exit_codes[block["tool_use_id"]] = 0
            elif failed:
                found.exit_codes[block["tool_use_id"]] = int(failed[1])
    return found if found.started or found.exit_codes else None


def parse_stream_line(line: str) -> TurnEvent | None:
    """One stdout line -> event, or None for anything the room does not show (init, thinking, rate
    limit, malformed or non-JSON lines such as shell noise)."""
    line = line.strip()
    if not line or not line.startswith("{"):
        return None
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    kind = obj.get("type")
    if kind == "stream_event":
        ev = obj.get("event") or {}
        if ev.get("type") == "content_block_delta":
            delta = ev.get("delta") or {}
            if delta.get("type") == "text_delta" and delta.get("text"):
                return TextDelta(text=delta["text"])
        elif ev.get("type") == "content_block_start":
            block = ev.get("content_block") or {}
            if block.get("type") == "tool_use":
                return ToolUse(name=block.get("name", "?"), id=block.get("id"))
        return None
    if kind in ("assistant", "user"):
        return _commands(obj)
    if kind == "result":
        usage = obj.get("usage") or {}
        tokens_in = sum(int(usage.get(k) or 0) for k in
                        ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        cost = obj.get("total_cost_usd")
        return TurnResult(
            text=obj.get("result") or "",
            tokens_in=tokens_in,
            tokens_out=int(usage.get("output_tokens") or 0),
            cost=float(cost) if cost is not None else None,
            session_id=obj.get("session_id"),
            is_error=bool(obj.get("is_error")) or obj.get("subtype") not in (None, "success"),
            limit=detect_limit(obj),
        )
    return None
