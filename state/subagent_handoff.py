"""Request-only cleanup and coaching for a matched native completion notice."""
from __future__ import annotations

import re
from typing import NamedTuple

from core.plugin import logger

from ..window.buffer import drop_tool_rounds

try:
    from core.agent.message import OpenAIMessage as _HostMessage
except ImportError:  # Older supported hosts may supply plain dictionaries instead.
    _HostMessage = None


HANDOFF_NOTE_NAME = "pm-subagent-return-note"
HANDOFF_NOTE = "\n交接提醒：这是刚才委派的结果，请按当前人设如实回答原问题；没查到就直说。"
# 旧版把它塞进注入段，这里保留原文只为清掉重载前留下的那一段。
SEARCH_HANDOFF_NOTE = ("\n交接提醒：以上是子代理回传的联网搜索结果，仅供参考；"
                       "按当前人设和对话判断是否回复，若回复请如实说明，不把未核实的内容当成事实。")
HANDOFF_NOTE_MARK = "_mdp_handoff_note"
HANDOFF_NOTE_PREFIX = "交接提醒："
WAIT_NOTE_NAME = "pm-subagent-wait"


class RunningChild(NamedTuple):
    parent: str
    raw_sid: str
    child: str
    title: str
    since: int


def running_children(ctx):
    """Read only live parent-dispatched turns, never the archived list or results."""
    agents = getattr(getattr(ctx, "subagent_mgr", None), "_agents", None)
    if not isinstance(agents, dict):
        return
    for child, agent in tuple(agents.items()):
        if getattr(agent, "status", None) not in ("running", "queued"):
            continue
        session = getattr(agent, "session", None)
        data = getattr(session, "data", None)
        meta = data.get("subagent") if isinstance(data, dict) else None
        if not isinstance(meta, dict) or not child or child != getattr(session, "internal_id", None):
            continue
        parent = getattr(session, "parent_id", None) or meta.get("scope_id")
        raw = meta.get("scope_sid")
        if not parent or parent != meta.get("scope_id") or not isinstance(raw, str) or not raw:
            continue
        # The manager keeps the original input in pending until the turn ends.
        pending = getattr(agent, "pending", None)
        context = getattr(getattr(agent, "executor", None), "context", None)
        inputs = list(pending.values()) if isinstance(pending, dict) else []
        inputs.extend(getattr(context, "new_messages", None) or [])
        origins = [getattr(m, "extra", None) for m in inputs if getattr(m, "role", None) == "user"]
        if not any(isinstance(extra, dict) and isinstance(extra.get("subagent_input"), dict)
                   and extra["subagent_input"].get("source") == "agent" for extra in origins):
            continue
        # 3.5 writes updated_at on turn start and finish, not on individual steps.
        since = meta.get("updated_at") if agent.status == meta.get("status") == "running" else 0
        title = " ".join(str(getattr(session, "session_title", "") or "").split())[:80]
        yield RunningChild(parent, raw, child, title, since if type(since) is int and since > 0 else 0)


def attach_wait_note(request, prompt_type, children, awaiting):
    """An ephemeral instruction, separate from both the user and the handoff."""
    parts = getattr(request, "user_prompt", None)
    if not isinstance(parts, list) or prompt_type is None:
        return
    keep = [p for p in parts if getattr(p, "name", None) != WAIT_NOTE_NAME]
    if children or awaiting:
        labels = "、".join("「" + (c.title or "未命名任务") + "」" for c in children)
        states = []
        if labels:
            states.append("子代理任务" + labels + "正在运行或排队")
        if awaiting:
            states.append("有子代理已完成，结果正在等待正式回传")
        text = ("\n子代理状态：" + "；".join(states) + "。若要回复的内容依赖这些任务，请等正式回传后再答，"
                "不要用 list_agents 或其他工具提前查结果，不要重复派发，也不用反复说稍等。"
                "无关话题照常回复；没有别的内容要说就保持沉默。\n")
        at = max((i + 1 for i, p in enumerate(keep) if getattr(p, "name", "") == "message"), default=0)
        keep.insert(at, prompt_type(text, name=WAIT_NOTE_NAME, source="plugin", persist=False,
                                    render_template=False))
    if keep != parts:
        request.user_prompt = keep


def is_handoff_note_text(text) -> bool:
    """这条只是插件补的提醒，不是用户真说的话。"""
    return str(text or "").lstrip().startswith(HANDOFF_NOTE_PREFIX)


def handoff_note_text(name: str = "", *, search_result: bool = False) -> str:
    """用户 m33627：提醒改成点名回传方，不再写死「子代理回传的联网搜索结果」。"""
    label = str(name or "").strip()
    if not search_result:
        return HANDOFF_NOTE
    return ("\n交接提醒：以上是" + (label or "子代理") + "回传的内容，仅供参考；"
            "按当前人设和对话判断是否回复，若回复请如实说明，不把未核实的内容当成事实。")


class SubagentTurn(NamedTuple):
    session: object
    rows: list
    tagged: bool
    parent_id: str
    parent_sid: str


async def read_subagent_turn(ctx, info: dict) -> SubagentTurn | None:
    """Use one child snapshot for both routing and the recorded conversation."""
    sid, turn = info.get("sid"), info.get("turn")
    session = None
    if isinstance(sid, str) and sid:
        try:
            session = await ctx.session_mgr.get_session(sid, include_content=True)
        except Exception:
            logger.debug("[multi-decision] 读子代理会话失败（记录里只留结果）", exc_info=True)
    data = getattr(session, "data", None)
    state = data.get("subagent") if isinstance(data, dict) else None
    state = state if isinstance(state, dict) else {}
    child_id = getattr(session, "internal_id", None)
    if (getattr(session, "kind", "subagent") != "subagent"
            or getattr(session, "sid", sid) != sid
            or (child_id and child_id != info.get("id"))
            or ("turn" in state and state["turn"] != turn)):
        return None

    # The native notifier targets child.parent_id, falling back to scope_id.
    # A permission SID or a normalized group number is never an authorization.
    parent = info.get("parent_id")
    target = getattr(session, "parent_id", None) or state.get("scope_id")
    if parent and target and parent != target:
        return None
    if not parent and child_id and child_id == info.get("id"):
        parent = target
    raw_sid = state.get("scope_sid") if parent and parent == state.get("scope_id") else ""

    rows = []
    if session is not None:
        try:
            rows = [r for r in session.flatten_content() if isinstance(r, dict)]
        except Exception:
            logger.debug("[multi-decision] 读子代理消息失败（记录里只留结果）", exc_info=True)
    tagged = any(isinstance(r.get("_extra"), dict) and "subagent_turn" in r["_extra"]
                 for r in rows)
    if tagged:
        rows = [r for r in rows if isinstance(r.get("_extra"), dict)
                and type(r["_extra"].get("subagent_turn")) is int
                and r["_extra"]["subagent_turn"] == turn]
        if not rows:
            return None
    # Manual-only follow-ups stay in the child conversation. Legacy hosts have
    # neither input provenance nor turn tags, and retain their original path.
    origins = [r["_extra"]["subagent_input"] for r in rows if r.get("role") == "user"
               and isinstance(r.get("_extra"), dict) and "subagent_input" in r["_extra"]]
    if origins and not any(isinstance(o, dict) and o.get("source") == "agent" for o in origins):
        return None
    return SubagentTurn(session, rows, tagged, parent or "", raw_sid or "")


def _note_message(text: str):
    message = _HostMessage(role="user", content=text) if _HostMessage is not None else {"role": "user", "content": text}
    try:
        setattr(message, HANDOFF_NOTE_MARK, True)
    except Exception:
        pass
    return message


def _strip_note(messages: list) -> list:
    kept = [m for m in messages if not getattr(m, HANDOFF_NOTE_MARK, False)
            and not (isinstance(m, dict) and m.get(HANDOFF_NOTE_MARK))]
    return kept


def _is_note_part(part) -> bool:
    text = str(getattr(part, "content", "") or "")
    return bool(getattr(part, HANDOFF_NOTE_MARK, False)) or (getattr(part, "source", "") == "plugin"
            and (getattr(part, "name", "") in (HANDOFF_NOTE_NAME, "message"))
            and text.lstrip().startswith("交接提醒："))


def attach_handoff_note(request, prompt_type=None, *, matched: bool, search_result: bool = False,
                        name: str = "") -> bool:
    """Keep an independent wire row; observation metadata classifies it as dynamic."""
    original = getattr(request, "user_prompt", None)
    if prompt_type is None or not isinstance(original, list):
        return False
    parts = [p for p in original if not _is_note_part(p)]
    notices = [i for i, p in enumerate(parts) if getattr(p, "name", "") == "message"]
    attached = matched and len(notices) == 1
    if attached:
        note = prompt_type(handoff_note_text(name, search_result=search_result).strip(),
                           name="message", source="plugin", persist=False, render_template=False)
        try:
            setattr(note, HANDOFF_NOTE_MARK, True)
        except (AttributeError, TypeError, ValueError):
            pass  # Slotted hosts: use the verified return origin and plugin source.
        parts.insert(notices[0] + 1, note)
    if parts != original:
        request.user_prompt = parts
    return attached


def _is_notice(message) -> bool:
    if isinstance(message, dict):
        return bool(message.get("_mdp_subagent_completion"))
    return bool(getattr(message, "_mdp_subagent_completion", None))

_EMPTY_WRAPPER = re.compile(r"(?:<msg\s*/>|<msg>\s*</msg>)\Z")
_ASSISTANT_KEYS = {"role", "content", "reasoning_content", "tool_calls"}


def _nonanswer(row) -> bool:
    if not isinstance(row, dict) or row.get("role") != "assistant" or row.keys() - _ASSISTANT_KEYS:
        return False
    if not isinstance(row.get("reasoning_content"), (str, type(None))):
        return False
    content = row.get("content")
    return content is None or (isinstance(content, str) and
                               (not content.strip() or bool(_EMPTY_WRAPPER.fullmatch(content.strip()))))


def _visible_row(row):
    """Inspect host messages through the same view used by the provider."""
    if isinstance(row, dict):
        return row
    if _HostMessage is not None and isinstance(row, _HostMessage):
        try:
            data = row.to_dict()
        except Exception:
            return None
        if isinstance(data, dict):
            return data
    return None


def project_handoff_history(messages, owner, raw_sid: str, *, drop_tools=False) -> list:
    """Project only a matched return, with the regular history tool policy."""
    rows = list(messages)
    if (not isinstance(owner, tuple) or len(owner) != 3 or not raw_sid
            or not all(isinstance(x, str) and x for x in owner[:2]) or type(owner[2]) is not int):
        return rows
    visible = [_visible_row(row) for row in rows]
    if any(row is None for row in visible):
        return rows
    retained = [original for original, row in zip(rows, visible)
                if not (_nonanswer(row) and row.get("tool_calls") in (None, []))]
    if not drop_tools:
        return retained
    projected, _ = drop_tool_rounds(retained)
    # A compatibility failure must not leave a tool call without a result.
    for row in projected:
        view = _visible_row(row)
        if view is None or view.get("role") == "tool" or view.get("tool_calls"):
            return retained
    return [row for row in projected if not _nonanswer(_visible_row(row))]
