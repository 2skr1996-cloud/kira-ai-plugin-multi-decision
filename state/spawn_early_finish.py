"""Plugin-side early finish for managed reply turns that already replied and spawned subagents.

Only activates when ALL of the following hold on a non-final successful step:
1. Managed reply turn (`event._mdp_reply_round` is set).
2. Every tool call in the step is `spawn_agent` (no mixed batches).
3. Every `spawn_agent` call returned a valid JSON payload with `id`/`sid` and no `error`.
4. The assistant output already contains visible non-empty reply text (not just `<msg/>`).

Uses `aclosing()` on the host generator, calls `on_early_finish(event, step)` (to recover
the parsed `reply_trim` status before `ON_FINAL_RESULT`), yields the step with
`is_final=True`, and returns without issuing a wasted follow-up `<msg/>` LLM call.
"""
from __future__ import annotations

import json
import re
from contextlib import aclosing
from functools import wraps

from . import compat

_EMPTY_MSG_RE = re.compile(r"<\s*msg\s*/>|<\s*msg\s*>\s*</\s*msg\s*>", re.I)
_TAG_RE = re.compile(r"<[^>]+>")


def _replace(owner, name, value):
    """Restore only our own wrapper, preserving inherited vs. class attributes."""
    was_local = name in vars(owner)
    old = getattr(owner, name)
    setattr(owner, name, value)

    def undo():
        if getattr(owner, name, None) is value:
            if was_local:
                setattr(owner, name, old)
            else:
                delattr(owner, name)

    return undo


def _has_visible_reply(text: str) -> bool:
    s = str(text or "").strip()
    if not s:
        return False
    without_empty = _EMPTY_MSG_RE.sub("", s).strip()
    if not without_empty:
        return False
    return bool(_TAG_RE.sub("", without_empty).strip())


_SPAWN_FAILED_STATUSES = {"error", "failed", "cancelled", "canceled"}


def _has_spawn_identity(data: dict) -> bool:
    return bool(str(data.get("id") or data.get("sid") or "").strip())


def _parse_spawn_plain_text(content: str):
    """Parse the host v3.5.2 format_agent() plain-text key-value payload.

    Lines look like "id: sess_..." / "sid: subagent:..." / "status: queued".
    Values may contain colons, so only split on the first one. Returns a dict of
    lower-cased keys, or None when the text does not look like a key-value payload.
    """
    parsed = {}
    for line in content.splitlines():
        text = line.strip()
        if not text or ":" not in text:
            continue
        key, value = text.split(":", 1)
        key = key.strip().lower()
        value = value.strip()
        if not key or not value:
            continue
        parsed[key] = value
    return parsed or None


def _is_spawn_success(result: dict) -> bool:
    if not isinstance(result, dict):
        return False
    content = str(result.get("content") or "").strip()
    if not content:
        return False
    if content.startswith(("Failed to call", "Tool '", "Tool call", "Error:")):
        return False
    try:
        data = json.loads(content)
    except Exception:
        data = None
        plain = True
    else:
        plain = False
    if not plain:
        if not isinstance(data, dict) or data.get("error"):
            return False
        return _has_spawn_identity(data)
    # Host SpawnAgentTool.execute() returns format_agent() plain-text key: value
    # lines instead of JSON. Accept that shape with the same safety checks.
    parsed = _parse_spawn_plain_text(content)
    if not parsed:
        return False
    if parsed.get("error"):
        return False
    status = str(parsed.get("status") or "").strip().lower()
    if status in _SPAWN_FAILED_STATUSES:
        return False
    return _has_spawn_identity(parsed)


def should_finish_after_spawn(step) -> bool:
    """Return True iff this step already sent/emitted visible text and only succeeded spawn_agent."""
    if step is None or getattr(step, "is_final", False) or getattr(step, "state", None) != "success":
        return False
    llm_resp = getattr(step, "llm_response", None)
    if llm_resp is None or getattr(llm_resp, "status", None) == "error":
        return False
    calls = getattr(llm_resp, "tool_calls", None) or []
    if not calls:
        return False
    call_ids = []
    for tc in calls:
        if not isinstance(tc, dict):
            return False
        fn = tc.get("function") or {}
        if str(fn.get("name") or "") != "spawn_agent":
            return False
        cid = str(tc.get("id") or "").strip()
        if not cid:
            return False
        call_ids.append(cid)
    results = getattr(llm_resp, "tool_results", None) or []
    if len(results) != len(calls):
        return False
    by_id = {}
    for res in results:
        if not isinstance(res, dict):
            return False
        cid = str(res.get("tool_call_id") or "").strip()
        if cid in by_id or not _is_spawn_success(res):
            return False
        by_id[cid] = res
    if any(cid not in by_id for cid in call_ids):
        return False
    text = getattr(llm_resp, "text_response", "") or ""
    if not text:
        msg = getattr(step, "assistant_message", None)
        text = getattr(msg, "content", "") or ""
    return _has_visible_reply(text)


def install_spawn_early_guard(enabled, on_early_finish=None):
    """Wrap AgentExecutor._run safely; return undo callable for plugin unload."""
    executor_cls = compat.main_agent_executor_class()
    if executor_cls is None:
        raise RuntimeError("当前宿主缺少主回复执行器拦截入口")
    orig_run = executor_cls._run
    if getattr(orig_run, "_mdp_spawn_early", False):
        raise RuntimeError("spawn_agent 提前收尾守卫已安装")

    @wraps(orig_run)
    async def run_turn(self, ctx, run_state):
        event = getattr(ctx, "event", None)
        active = (
            event is not None
            and getattr(event, "_mdp_reply_round", None) is not None
            and bool(enabled())
        )
        async with aclosing(orig_run(self, ctx, run_state)) as steps:
            if not active:
                async for item in steps:
                    yield item
                return
            async for item in steps:
                if should_finish_after_spawn(item):
                    item.is_final = True
                    if callable(on_early_finish):
                        try:
                            on_early_finish(event, item)
                        except Exception:
                            pass
                    yield item
                    return
                yield item

    run_turn._mdp_spawn_early = True
    return _replace(executor_cls, "_run", run_turn)
