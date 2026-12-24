"""Subagent calls: use native telemetry as the accounting source.

Child sessions have a preset id, but native telemetry has no session id. Keep
the existing estimate for the transcript, and attach direct observations only
when the host execution request and a unique telemetry row both match.
"""
from __future__ import annotations

import logging
import sys
import time
from collections import Counter, OrderedDict
from typing import Any, Iterable

logger = logging.getLogger(__name__)

_MODEL_LIMIT = 3
# Bounded, short-lived evidence only: no prompts, response text or client references.
_OBSERVED = OrderedDict()


# The host guard (KiraAI 3.5.2 ProviderManager._guard_model_call.prepare_call)
# shallow-copies LLMRequest and rebuilds only messages; these containers stay
# shared. Private wrapper markers (reply media, hints) are deliberately ignored.
_REQUEST_TWIN_FIELDS = ("user_prompt", "system_prompt", "tool_set", "tools",
                        "tool_funcs", "tool_choice")


def _same_call_request(candidate, original):
    """The executor's request itself, or the shallow-copy twin the host guard
    hands to a probe wrapper that was installed before the client was wrapped.

    prepare_call does ``prepared = copy.copy(request)`` and then replaces only
    ``prepared.messages``, so every prompt/tool container is still the very
    same object. An independent request built by a tool has its own
    containers and therefore cannot match; a deep copy or a plain alias of
    the message list does not either.
    """
    if candidate is original:
        return True
    if candidate is None or original is None or type(candidate) is not type(original):
        return False
    try:
        copied = vars(candidate)
        own = vars(original)
    except Exception:
        return False
    if not isinstance(copied, dict) or not isinstance(own, dict):
        return False
    if "messages" not in copied or "messages" not in own:
        return False
    # prepare_call always rebuilds messages; a plain shallow alias is not its twin.
    if copied["messages"] is own["messages"]:
        return False
    anchored = False
    for name in _REQUEST_TWIN_FIELDS:
        if name not in copied or name not in own:
            continue
        value = copied[name]
        if value is not own[name]:
            return False
        if value is not None and not isinstance(value, (str, bytes, int, float, bool)):
            anchored = True
    # Require one shared non-trivial container so two requests with only
    # default/primitive fields can never look like a twin.
    return anchored


def preset_name(ctx, preset_id):
    store = getattr(getattr(ctx, "subagent_mgr", None), "presets", None)
    if not preset_id or not callable(getattr(store, "get", None)):
        return ""
    try:
        return str(getattr(store.get(preset_id), "name", "") or "").strip()
    except Exception:
        return ""


def session_preset(data):
    state = data.get("subagent") if isinstance(data, dict) else None
    return str(state.get("preset_id") or "").strip() if isinstance(state, dict) else ""


def subagent_for_request(request):
    """Recognize the executor's own request (or the host guard's shallow-copy
    twin), not a call made by a tool."""
    if request is None:
        return None
    frame = sys._getframe(1)
    for _ in range(24):
        if frame is None:
            return None
        if (frame.f_globals.get("__name__") == "core.agent.base_agent_executor"
                and frame.f_code.co_name == "_run"):
            break
        frame = frame.f_back
    else:
        return None
    if not _same_call_request(request, frame.f_locals.get("request")):
        return None
    event = getattr(frame.f_locals.get("ctx"), "event", None)
    child = getattr(event, "agent_session", None)
    if getattr(child, "kind", None) != "subagent" or not child.internal_id:
        return None
    return child


def observe_response(request, client, response, started):
    child = subagent_for_request(request)
    if child is None or response is None:
        return False
    turn = int(child.data["subagent"]["turn"])
    model = str(client.model.model_name or "").strip()
    now = time.time()
    row = {"model": model, "input_tokens": response.input_tokens or 0,
           "output_tokens": response.output_tokens or 0, "cached_tokens": response.cached_tokens,
           "response_time_ms": int((response.time_consumed or 0) * 1000),
           "received_at": int(now), "request_start": now - (time.perf_counter() - started)}
    batch = _OBSERVED.setdefault((child.internal_id, turn), [])
    if len(batch) < 200:
        batch.append(row)
    if len(_OBSERVED) > 256:
        _OBSERVED.popitem(last=False)
    return True


def observe_stream(child, client, counts, started):
    """Record exact usage for a streamed child call (usage only arrives at EOF)."""
    if child is None or not isinstance(counts, dict):
        return False
    inp = int(counts.get("input_tokens") or 0)
    out = int(counts.get("output_tokens") or 0)
    cached = counts.get("cached_tokens")
    if not (inp or out):
        return False
    turn = int(child.data["subagent"]["turn"])
    model = str(getattr(getattr(client, "model", None), "model_name", "") or "").strip()
    now = time.time()
    row = {"model": model, "input_tokens": inp, "output_tokens": out,
           "cached_tokens": None if cached is None else int(cached),
           "response_time_ms": None,
           "received_at": int(now), "request_start": now - (time.perf_counter() - started)}
    batch = _OBSERVED.setdefault((child.internal_id, turn), [])
    if len(batch) < 200:
        batch.append(row)
    if len(_OBSERVED) > 256:
        _OBSERVED.popitem(last=False)
    return True


def take_observations(child_id, turn):
    return _OBSERVED.pop((child_id, turn), [])

def _row_value(row: Any, key: str) -> Any:
    try:
        return row[key]
    except Exception:
        return getattr(row, key, None)


def aggregate_usage_rows(rows: Iterable[Any], expected_calls: int) -> dict:
    """Aggregate host usage rows, taking the last expected_calls calls.

    rows must be ordered by time. More rows than expected means the time
    window caught another subagent (or earlier turns); fewer means missing
    calls. Either way the caller shows the estimate as approximate.
    """
    rows = list(rows or [])
    try:
        want = int(expected_calls or 0)
    except Exception:
        want = 0
    if not rows or want <= 0:
        return {}
    picked = rows[-want:] if len(rows) > want else rows
    models: list[str] = []
    picked_rows: list[dict] = []
    for row in picked:
        model = str(_row_value(row, "model") or "").strip()
        if model and model not in models:
            models.append(model)
        cached = _row_value(row, "cached_tokens")
        picked_rows.append({
            "id": str(_row_value(row, "id") or ""),
            "timestamp": int(_row_value(row, "timestamp") or 0),
            "model": model,
            "input_tokens": int(_row_value(row, "input_tokens") or 0),
            "output_tokens": int(_row_value(row, "output_tokens") or 0),
            "cached_tokens": int(cached) if cached is not None else None,
            "response_time_ms": int(_row_value(row, "response_time_ms") or 0),
        })
        if _row_value(row, "confirmed"):
            picked_rows[-1].update(confirmed=True, request_start=_row_value(row, "request_start"))
    input_tokens = sum(int(_row_value(row, "input_tokens") or 0) for row in picked)
    output_tokens = sum(int(_row_value(row, "output_tokens") or 0) for row in picked)
    cached_values = [_row_value(row, "cached_tokens") for row in picked
                     if _row_value(row, "cached_tokens") is not None]
    cached_tokens = sum(int(v or 0) for v in cached_values) if cached_values else None
    response_ms = sum(int(_row_value(row, "response_time_ms") or 0) for row in picked)
    cache_hit = (round(cached_tokens * 100.0 / input_tokens, 1)
                 if input_tokens and cached_tokens is not None else None)
    return {
        "model": " / ".join(models[:_MODEL_LIMIT]) + (" 等" if len(models) > _MODEL_LIMIT else ""),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_tokens": cached_tokens,
        "cache_hit": cache_hit,
        "response_ms": response_ms,
        "calls": len(picked),
        "expected_calls": want,
        "estimated": True,
        "ambiguous": len(rows) != want,
        "rows": picked_rows,
    }


def db_manager(session_mgr):
    service = getattr(session_mgr, "db", None)
    manager = getattr(service, "db", None)
    if manager is None and hasattr(service, "fetch_all"):
        manager = service
    return manager


async def telemetry_rows(session_mgr, start, end):
    """One native read per half-open interval. Never include main/workflow calls."""
    manager = db_manager(session_mgr)
    if manager is None:
        return []
    try:
        from sqlalchemy import select
        from core.db.models import TelemetryLLMUsage as Usage
        fields = ("id", "timestamp", "model", "input_tokens", "output_tokens",
                  "cached_tokens", "response_time_ms")
        stmt = (select(*(getattr(Usage, field) for field in fields))
                .where(Usage.source == "subagent")
                .where(Usage.timestamp >= start).where(Usage.timestamp < end)
                .order_by(Usage.timestamp, Usage.id))
        return [{k: _row_value(row, k) for k in fields} for row in await manager.fetch_all(stmt)]
    except Exception:
        logger.debug("[multi-decision] 子代理用量查询失败（已吞掉）", exc_info=True)
        return []


def _model_key(row):
    """Without the host-measured time: enough to recognise one streamed call."""
    return tuple(row.get(k) for k in ("model", "input_tokens", "output_tokens", "cached_tokens"))


def _signature(row):
    return tuple(row.get(k) for k in ("model", "input_tokens", "output_tokens",
                                      "cached_tokens", "response_time_ms"))


async def collect_subagent_usage(session_mgr, started_at, finished_at, expected_calls, observed=()):
    """Prefer the observed turn, falling back to a labelled lifetime estimate."""
    try:
        start = int(started_at or 0)
        end = int(finished_at or 0)
        want = int(expected_calls or 0)
    except (ValueError, TypeError, OverflowError):
        return {}
    if start <= 0 or end < start or (want <= 0 and not observed):
        return {}
    rows = await telemetry_rows(session_mgr, start, end + 1)
    if observed:
        # The host writes telemetry after chat returns, sometimes after tool execution.
        # Older turns cannot match this response; never break ties by proximity.
        observed_counts = Counter(map(_signature, observed))
        evidence = {}
        for item in observed:
            key = _signature(item)
            received = item.get("received_at")
            if observed_counts[key] == 1 and type(received) is int and start <= received <= end:
                evidence[key] = item
        # 用户 m35627 图4：流式调用只在 EOF 才拿到用量，宿主响应时间拿不到；
        # 这时按「模型＋输入＋输出＋缓存」在窗口内唯一对齐，照样能确认到精确那一行。
        loose_obs = Counter(_model_key(o) for o in observed if o.get("response_time_ms") is None)
        loose_rows = Counter(_model_key(r) for r in rows)
        for item in observed:
            if item.get("response_time_ms") is not None:
                continue
            received = item.get("received_at")
            key = _model_key(item)
            if loose_obs[key] != 1 or loose_rows[key] != 1 or type(received) is not int:
                continue
            if not (start <= received <= end):
                continue
            for row in rows:
                if _model_key(row) == key:
                    evidence[_signature(row)] = item
                    break
        eligible = []
        for row in rows:
            item = evidence.get(_signature(row))
            if item and row["timestamp"] >= item["received_at"]:
                eligible.append((row, item))
        counts = Counter(_signature(row) for row, _ in eligible)
        hits = [dict(row, confirmed=True, request_start=item["request_start"])
                for row, item in eligible if counts[_signature(row)] == 1]
        if hits:
            result = aggregate_usage_rows(hits, len(observed))
            result["estimated"] = result["ambiguous"]
            return result
    result = aggregate_usage_rows(rows, want)
    if observed and result:
        # An observed but unmatched call contradicts a time-window assignment.
        result["ambiguous"] = True
    return result
