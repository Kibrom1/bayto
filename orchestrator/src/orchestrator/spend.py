"""What the moderator's own model calls (rolling summary, hand-raise scoring, final write-up) used.

They go through three seams that return only their result, so the usage travels beside them: `collect()` opens a list
for the current task, whoever talks to the model adds to it, and the runner writes the total to the session's ledger.
Outside `collect()` (the login check, for example) nothing is kept.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterator


@dataclass
class Spend:
    tokens_in: int = 0
    tokens_out: int = 0
    cost: float = 0.0


_current: ContextVar[Spend | None] = ContextVar("bayto_moderator_spend", default=None)


@contextmanager
def collect() -> Iterator[Spend]:
    spent = Spend()
    token = _current.set(spent)
    try:
        yield spent
    finally:
        _current.reset(token)


def add(tokens_in: int, tokens_out: int, cost: float = 0.0) -> None:
    spent = _current.get()
    if spent is not None:
        spent.tokens_in += tokens_in
        spent.tokens_out += tokens_out
        spent.cost += cost


def add_response(response: Any) -> None:
    """Usage of a direct API reply: tokens only, since the API states no price. The `claude` CLI client counts each of
    its calls itself (retries too) and marks its replies, so they are not counted twice."""
    usage = getattr(response, "usage", None)
    if usage is None or getattr(usage, "counted", False):
        return
    add(sum(int(getattr(usage, k, 0) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")),
        int(getattr(usage, "output_tokens", 0) or 0))
