"""Bridge Sticker Plus sends and receipts without owning its reply queue."""
from __future__ import annotations

import asyncio
import inspect
import re
import time
import xml.etree.ElementTree as ET
from types import SimpleNamespace

from core.logging_manager import get_logger
from .request_tool_catalog import raw_scope, sticker_plus_plugin, supported_elements

logger = get_logger("multi_decision", "orange")


# The host writes this reminder into the window next to the sticker tag.
_STICKER_TAG = re.compile(
    r"<msg(?:\s[^>]*)?>\s*<sticker_plus>[^<>]+</sticker_plus>\s*</msg>", re.DOTALL)


def sticker_receipt(detail: str) -> str:
    return "<system_reminder>已随本条消息发送表情包：" + str(detail or "").strip() + "</system_reminder>"


def sticker_echo(raw: str, detail: str) -> str:
    """Return the raw form the host echoes for an acknowledged sticker send.

    Records keep this as their raw column so the original view shows the tag and
    the reminder exactly as the next request will carry them; the readable
    label stays separate for the pretty view.
    """
    receipt = sticker_receipt(detail)
    match = _STICKER_TAG.search(str(raw or ""))
    return (match.group(0) + "\n" + receipt) if match else receipt


# Include the provider’s own ten-second step hook, not twenty seconds per sticker.
_WAIT_SECONDS = 20.0
_DETAIL = re.compile(r"编号[0-9]+（.+）", re.DOTALL)


def _identity(event):
    sid = getattr(event, "sid", None)
    event_id = getattr(event, "event_id", None)
    if (isinstance(sid, str) and sid and raw_scope(sid) == sid
            and isinstance(event_id, str) and event_id.strip()):
        return sid, event_id


def _sent_detail(pending) -> str:
    detail = getattr(pending, "detail", None)
    if (pending.done.is_set() and getattr(pending, "ok", None) is True
            and isinstance(detail, str) and _DETAIL.fullmatch(detail)):
        return detail
    return ""


def _observe_send(task):
    # A send can outlive both our deadline and the calling decision.
    if not task.cancelled():
        try:
            task.result()
        except Exception:
            logger.exception("[multi-decision] Sticker Plus send raised unexpectedly")


async def send_decision_sticker(ctx, event, emotion) -> tuple[str, str]:
    """Run the enabled provider’s one-shot operation, never its reply scheduler."""
    key = _identity(event)
    if not key or not isinstance(emotion, str) or not emotion.strip():
        return "failed", "缺少有效会话、事件或表情包情绪"
    if getattr(event, "_mdp_sticker_started", False):
        return "unknown", "本次表情包已交给插件，不重复发送"
    sid, event_id = key
    emotion = emotion.strip()
    try:
        elements = getattr(event, "supported_elements", None)
        if elements is None:
            elements = supported_elements(ctx, sid)
        if not isinstance(elements, (list, tuple, set, frozenset)) or "sticker" not in elements:
            return "failed", "本会话不支持发送表情包"
        plugin = sticker_plus_plugin(ctx)
        build = getattr(plugin, "_build_sticker_plus_tag", None)
        send = getattr(plugin, "_send_picked_sticker", None)
        manager = getattr(plugin, "_manager", None)
        active = getattr(plugin, "_bg_sends", None)
        if (manager is None or getattr(plugin, "_closing", True) or not isinstance(active, set)
                or not inspect.iscoroutinefunction(send) or not callable(build)
                or getattr(build(event), "name", None) != "sticker_plus"):
            return "failed", "表情包增强插件未启用或发送能力不可用"
        recent = "\n".join(m.message_str for m in event.messages if m.message_str)[-500:]
        pending = SimpleNamespace(event_id=event_id, tag_value=emotion, done=asyncio.Event(),
                                  ok=False, detail="")
        # Only join the provider’s shutdown tracking. Its sid bucket and replay
        # keys belong exclusively to reply steps, never to this decision.
        event._mdp_sticker_started = True
        task = asyncio.create_task(send(manager, emotion, recent, sid, pending))
    except Exception:
        logger.exception("[multi-decision] Cannot start Sticker Plus send")
        return "failed", "无法启动表情包增强发送"
    active.add(task)
    task.add_done_callback(active.discard)
    task.add_done_callback(_observe_send)
    done, _ = await asyncio.wait({task}, timeout=_WAIT_SECONDS)
    if not done:
        return "unknown", "等待表情包回执超时，可能仍在发送"
    if not task.cancelled() and task.exception() is None:
        if detail := _sent_detail(pending):
            return "sent", detail
        if pending.done.is_set() and pending.ok is False and pending.detail:
            return "failed", pending.detail
    return "unknown", "未取得明确的表情包发送回执"


def _tag_values(raw):
    if not isinstance(raw, str) or "<sticker_plus" not in raw:
        return set()
    try:
        root = ET.fromstring("<root>" + raw + "</root>")
    except ET.ParseError:
        return set()
    # The host only dispatches this tag under msg and passes child.text.strip().
    return {value for tag in root.findall("msg/sticker_plus") if (value := (tag.text or "").strip())}


def capture_sends(ctx, event, step) -> None:
    """Snapshot only this step’s pending objects before Sticker Plus pops the sid bucket."""
    if hasattr(step, "_mdp_sticker_sends"):
        return
    key = _identity(event)
    values = _tag_values(getattr(step, "raw_output", None))
    if not key or not values:
        return
    sid, event_id = key
    try:
        queues = getattr(sticker_plus_plugin(ctx), "_pending_sends", None)
        if not isinstance(queues, dict):
            return
        matched = []
        for pending in queues.get(sid, ()):
            value = getattr(pending, "tag_value", None)
            if (getattr(pending, "event_id", None) == event_id
                    and isinstance(value, str) and value in values
                    and isinstance(getattr(pending, "done", None), asyncio.Event)):
                matched.append(pending)
                values.remove(value)  # The provider collapses replayed tag bodies within a step.
        if matched:
            step._mdp_sticker_sends = ctx, key, time.monotonic() + _WAIT_SECONDS, matched
    except Exception:
        logger.exception("[multi-decision] Cannot capture Sticker Plus receipts")


async def settle_sends(ctx, event, step) -> list[str]:
    """Consume an exact snapshot once. Neither model text nor a reminder proves delivery."""
    snapshot = getattr(step, "_mdp_sticker_sends", None)
    if not snapshot:
        return []
    owner, key, deadline, matched = snapshot
    if ctx is not owner or key != _identity(event):
        return []
    step._mdp_sticker_sends = None
    details = []
    for pending in matched:
        if not pending.done.is_set():
            remaining = deadline - time.monotonic()
            if remaining > 0:
                try:
                    await asyncio.wait_for(pending.done.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    pass  # Never cancel a send, and still read later completed receipts.
        if detail := _sent_detail(pending):
            details.append(detail)
    return details
