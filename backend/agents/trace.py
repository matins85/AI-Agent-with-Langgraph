"""A per-question trace of every decision and fallback.

Answers that are right one time and wrong the next almost always come
from a silent fallback (a model call rate-limited or timed out, a search
that fell back to word matching, a prompt that was shrunk, a different
model picked). Each of those calls note(); the notes for a question are
printed as one [trace] line and saved on the answer (message.scores["trace"])
so a good run and a bad run can be compared side by side.
"""
from __future__ import annotations

import contextvars
from typing import Any, Callable, List

_TRACE: contextvars.ContextVar = contextvars.ContextVar("agent_trace", default=None)


def start() -> List[str]:
    notes: List[str] = []
    _TRACE.set(notes)
    return notes


def note(msg: str) -> None:
    notes = _TRACE.get()
    if notes is not None:
        notes.append(str(msg)[:300])


def collect() -> List[str]:
    return list(_TRACE.get() or [])


def submit(pool, fn: Callable, *args: Any, **kwargs: Any):
    """pool.submit that carries the trace into the worker thread."""
    ctx = contextvars.copy_context()
    return pool.submit(ctx.run, fn, *args, **kwargs)
