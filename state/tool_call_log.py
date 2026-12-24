"""Per-invocation tool snapshots, independent of tool execution/results."""
from __future__ import annotations

import copy
from contextlib import contextmanager
from contextvars import ContextVar


_decision_calls: ContextVar[list | None] = ContextVar("mdp_decision_tool_calls", default=None)


def append_call(calls, tools):
    # Clients may normalize schemas in place; never keep their mutable references.
    calls.append({"index": len(calls) + 1, "tools": copy.deepcopy(list(tools or ()))})


@contextmanager
def decision_tool_calls():
    """One collection for this decision, including JEV handoff and retries."""
    calls = []
    token = _decision_calls.set(calls)
    try:
        yield calls
    finally:
        _decision_calls.reset(token)


def note_decision_tools(tools):
    calls = _decision_calls.get()
    if calls is not None:
        append_call(calls, tools)
