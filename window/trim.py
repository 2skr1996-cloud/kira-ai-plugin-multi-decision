"""窗口裁切：选切点、保护工具组、清孤儿。

切点必须落在「一条消息能被当成对话起点」的位置：
- user 消息
- 不带 tool_calls 的 assistant 消息

否则会把 assistant(tool_calls) 和它的 tool 结果拆开，模型直接 400。
"""

from __future__ import annotations

import re
from typing import Any, List, Optional

# 框架把「同一批进来的多条群消息」拼成一条 role=user 再写进记忆，
# 所以窗口里一条 user 消息内部可能装着 20 条不同的群消息（每条都带
# [message_id: ...]）。只数数组元素个数会让 192 条真实消息显示成 20 条，
# 阈值 60 永远达不到、窗口永不裁切——v2.23 起按内部真实条数计。
_INNER_RE = re.compile(r"\[message_id:\s*[^\]]{1,200}\]")


def _get(msg: Any, key: str, default=None):
    if isinstance(msg, dict):
        return msg.get(key, default)
    return getattr(msg, key, default)


def is_cut_boundary(msg: Any) -> bool:
    role = _get(msg, "role") or ""
    if role == "user":
        return True
    if role == "assistant" and not _get(msg, "tool_calls"):
        return True
    return False


def is_counted(msg: Any) -> bool:
    """这条消息算不算「一条积累」。

    用户的说法是「30/60 指的是积累，不算工具调用那些」：一次工具往返
    （assistant 带 tool_calls + 若干 tool 结果）是机器和人之间的中间步骤，
    不该占窗口条数，否则工具一多窗口就飞快涨满。
    """
    role = _get(msg, "role") or ""
    if role in ("tool", "system"):
        return False
    if role == "assistant" and _get(msg, "tool_calls"):
        return False
    return True


def _text_of(content) -> str:
    """content → 可读文本（只处理窗口里真实出现的两种形态）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                if str(item.get("type") or "") == "text":
                    parts.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts)
    return "" if content is None else str(content)


def inner_count(msg: Any) -> int:
    """这条消息里装了几条真实消息。

    框架把一批群消息拼成一条 user，所以一条 user 可能装着十几条。
    assistant / 其它 role 都是 1。
    """
    content = _get(msg, "content")
    text = _text_of(content)
    if not text:
        return 1
    n = len(_INNER_RE.findall(text))
    return n if n > 1 else 1


def weight_of(msg: Any) -> int:
    """这条消息占几个「计入条数」。不计入的返回 0。"""
    if not is_counted(msg):
        return 0
    return inner_count(msg)


def count_messages(messages: List[Any]) -> int:
    """数一遍「计入条数」——按内部真实消息条数加权。"""
    return sum(weight_of(msg) for msg in messages)


def user_weight_of(msg: Any) -> int:
    """只数用户消息的权重（v3.23）。

    用户 m45332：「裁切是看 user 消息数触发的，不是总消息数触发的，看总
    消息数就包含 bot 了，就会太快触发裁切」。bot 的回复算 1 条会把 60 条
    的阈值提前撞满，所以阈值/保留都只数用户侧，bot 的消息跟着一起留着。
    """
    if str(_get(msg, "role") or "") != "user":
        return 0
    return inner_count(msg)


def count_user_messages(messages: List[Any]) -> int:
    """数一遍「用户消息条数」——bot 自己的回复不计入。"""
    return sum(user_weight_of(msg) for msg in messages)


def trim_message_to(msg: Any, keep_n: int) -> Any:
    """把一条装着多条群消息的 user 裁成「只留最后 keep_n 条」。

    用户 m20752：「裁切为什么都裁切到 3 条了，不应该是裁切到保留 30 条么」——
    因为一条 user 里装着十几条群消息，整条留下就会多出好几条；整条丢掉又
    会少好几条。所以边界那条按 message_id 切开，只留最新的 keep_n 条。
    改不了（多模态 content、找不到切点）就返回 None，调用方退回「整条保留」。
    """
    if keep_n <= 0:
        # D05（2026-11-13 交接文档）：keep_n=0 时下面 positions[len-positions-0]
        # 会越界抛 IndexError。当前唯一调用点有 room>=1 保护，这里只是兜住复用的人。
        return None
    content = _get(msg, "content")
    if not isinstance(content, str):
        return None
    text = content
    if not text:
        return None
    positions = [m.start() for m in _INNER_RE.finditer(text)]
    if len(positions) <= keep_n:
        return None
    cut = positions[len(positions) - keep_n]
    nl = text.rfind("\n", 0, cut)
    if nl >= 0:
        cut = nl + 1
    new_text = text[cut:].lstrip()
    if not new_text:
        return None
    if isinstance(msg, dict):
        out = dict(msg)
        out["content"] = new_text
        return out
    try:
        out = msg.model_copy(deep=True)
    except Exception:
        try:
            import copy as _copy
            out = _copy.copy(msg)
        except Exception:
            return None
    try:
        out.content = new_text
    except Exception:
        return None
    return out


def _split_head(orig: Any, kept: Any) -> Any:
    """把「被劈掉的前半段」单独复制成一条消息（M12）。

    trim_message_to 只返回保留下来的那半段，前半段原来只活在原消息里，调用方
    拿不到，中期摘要就少写一段（审查 bug）。这里按「保留内容是原内容的尾部」
    反推前半段；认不出来返回 None，调用方退回旧行为。
    """
    full = _get(orig, "content")
    rest = _get(kept, "content")
    if not isinstance(full, str) or not isinstance(rest, str):
        return None
    if not rest or not full.endswith(rest):
        return None
    head = full[: len(full) - len(rest)].rstrip()
    if not head:
        return None
    if isinstance(orig, dict):
        out = dict(orig)
        out["content"] = head
        return out
    try:
        out = orig.model_copy(deep=True)
    except Exception:
        return None
    try:
        out.content = head
    except Exception:
        return None
    return out




def clean_orphans(messages: List[Any], removed_out: Optional[List[Any]] = None) -> int:
    """从头部删掉悬空的 tool 消息和没人应答的 tool_calls，返回删掉的条数。

    removed_out 给了列表时，把摘掉的原始消息按顺序追加进去（裁切摘要 / 记录要）。
    """
    removed = 0
    while messages:
        head = messages[0]
        role = _get(head, "role") or ""
        if role == "tool":
            _gone = messages.pop(0)
            if removed_out is not None:
                removed_out.append(_gone)
            removed += 1
            continue
        if role == "assistant":
            calls = _get(head, "tool_calls") or []
            if calls:
                ids = set()
                for call in calls:
                    cid = _get(call, "id")
                    if cid:
                        ids.add(cid)
                answered = False
                for msg in messages[1:]:
                    if (_get(msg, "role") or "") == "tool" and _get(msg, "tool_call_id") in ids:
                        answered = True
                        break
                if not answered:
                    _gone = messages.pop(0)
                    if removed_out is not None:
                        removed_out.append(_gone)
                    removed += 1
                    continue
        break
    return removed


#: 「去噪后同轮保护」：同一人连续说话、相邻两条不超过这么多秒，算同一轮。
TURN_GAP_SECONDS = 120
_TURN_TS_LONG_RE = re.compile(r"^\[[A-Z][a-z]{2}\s+\d{1,2}\s+\d{4}\s+(\d{1,2}):(\d{2})")
_TURN_TS_ISO_RE = re.compile(r"^\[\d{4}-\d{1,2}-\d{1,2}[ T](\d{1,2}):(\d{2})")
_TURN_TS_MD_RE = re.compile(r"^\[\d{1,2}-\d{1,2}\s+(\d{1,2}):(\d{2})")
_TURN_TS_HM_RE = re.compile(r"^\[(\d{1,2}):(\d{2})")


def _turn_clock_of(msg: Any):
    """消息头 [时间] 的「当天第几分钟」；读不到返回 None。"""
    text = _text_of(_get(msg, "content")).lstrip()
    for rx in (_TURN_TS_LONG_RE, _TURN_TS_ISO_RE, _TURN_TS_MD_RE, _TURN_TS_HM_RE):
        m = rx.match(text)
        if not m:
            continue
        try:
            hh, mm = int(m.group(1)), int(m.group(2))
        except (TypeError, ValueError):
            return None
        if 0 <= hh < 24 and 0 <= mm < 60:
            return hh * 60 + mm
        return None
    return None


def turn_groups(messages: List[Any], sender_fn, gap_seconds: float = TURN_GAP_SECONDS):
    """去噪后的窗口里，「同一人、时间很近」的连续 user 消息算一轮（用户 m30556 图4/5）。

    只把相邻的 user 消息续上：中间夹了 assistant / tool、换了人、或时间读不出来，
    就断开另起一组。返回按时间排好的 [起, 止) 下标组。
    """
    groups: List[List[int]] = []
    start, cur_who, cur_clock = -1, "", None
    for i, msg in enumerate(messages or []):
        who, clock = "", None
        if str(_get(msg, "role") or "") == "user":
            try:
                who = str(sender_fn(msg) or "")
            except Exception:
                who = ""
            clock = _turn_clock_of(msg)
        join = (start >= 0 and bool(who) and who == cur_who and clock is not None
                and cur_clock is not None
                and ((clock - cur_clock) % (24 * 60)) <= gap_seconds / 60.0)
        if join:
            cur_clock = clock
            continue
        if start >= 0:
            groups.append([start, i])
        if who and clock is not None:
            start, cur_who, cur_clock = i, who, clock
        else:
            start, cur_who, cur_clock = -1, "", None
    if start >= 0:
        groups.append([start, len(messages or [])])
    return groups


def _protect_turn_cut(messages, cut: int, sender_fn, gap_seconds: float,
                      keep: int, tolerance: float) -> int:
    """切点落在一轮中间时：整轮留下；要补回太多（超过容差）就整轮丢掉。

    整轮丢掉会让剩下的量比 keep 少超过容差（比如 55 条同分钟刷屏、keep 30，
    丢了就空了）时退回原切点——不能因为保护反而把上下文裁光。
    """
    for start, end in turn_groups(messages, sender_fn, gap_seconds):
        if start < cut < end:
            if cut - start <= max(1, int(keep * tolerance)):
                return start
            rest = sum(weight_of(m) for m in messages[end:])
            if keep - rest > max(1, int(keep * tolerance)):
                return cut
            return end
    return cut


def trim_by_count(
    messages: List[Any],
    keep: int,
    tolerance: float = 0.2,
    protect: bool = True,
    user_only: bool = False,
    removed_out: Optional[List[Any]] = None,
    turn_sender_fn=None,
    turn_gap_seconds: float = TURN_GAP_SECONDS,
) -> int:
    """按「计入条数」裁切：留下最新 keep 条计入的消息，工具往返跟着对话一起留。

    user_only=True 时只数用户消息（v3.23）：bot 的回复权重为 0，会跟着
    它前后最近的用户消息一起留下，不会占 keep 的名额。

    返回切点（原始下标，0 表示没动）。kept 里若还有悬空的 tool 结果，
    `clean_orphans` 会再从头摘掉几条，它们不进返回的下标、也不进摘要。

    removed_out 给了列表时，把「边界那条打包消息被劈掉的前半段」按原角色
    复制一份追加进去（M12）——那半段同样是被裁掉的真实消息，调用方要拿它
    写中期摘要；整条裁掉的那些不经过这里。
    """
    n = len(messages)
    # 只有一条消息也可能要裁：那一条 user 里可能装着十几条群消息（v2.23）
    if keep < 1 or n < 1:
        return 0
    weigh = user_weight_of if user_only else weight_of
    counted = 0
    cut = n
    part = None
    removed = None
    for i in range(n - 1, -1, -1):
        w = weigh(messages[i])
        if w and counted + w > keep:
            # 这一条 user 里装着好几条真实消息：装得下就劈开，只留最新 room 条
            room = keep - counted
            if w > 1 and room >= 1:
                part = trim_message_to(messages[i], room)
                if part is not None:
                    cut = i
                    removed = _split_head(messages[i], part)
            break
        counted += w
        cut = i
    # 只数用户消息时，切点容易落在一条孤零零的 assistant 上——它回复的那条
    # 用户消息已经裁掉了，留下半截对话没意义。往前挪到最近的一条用户消息。
    if user_only and part is None and 0 < cut < n:
        while cut < n and (_get(messages[cut], "role") or "") != "user":
            cut += 1
        if cut >= n:
            return 0
    # cut == 0 但劈开了边界那条，内容确实变了，不能当「没动」
    if cut <= 0 and part is None:
        return 0
    if protect and part is None:
        limit = min(n - 1, cut + max(1, int(keep * tolerance)))
        for i in range(cut, limit + 1):
            if is_cut_boundary(messages[i]):
                cut = i
                break
    # 用户 m30556 图4/5：去噪后同一人时间很近的几条算「一轮」，切点不能落在一轮中间。
    if cut > 0 and part is None and turn_sender_fn is not None:
        cut = _protect_turn_cut(messages, cut, turn_sender_fn, turn_gap_seconds, keep, tolerance)
    kept = messages[cut:]
    if part is not None:
        kept[0] = part
    if protect:
        clean_orphans(kept)
    if not kept or (len(kept) >= n and part is None):
        return 0
    messages[:] = kept
    if removed_out is not None and removed is not None:
        removed_out.append(removed)
    return cut


# ---------------------------------------------------------------------------
# assistant 信息分组（2026-12-18，用户要求）
#
# 口径：
# - 「建议回复」的决策注记 + 紧跟的 bot 回复算一组；
# - 「建议不回」的决策注记单独一组；
# - 工具回调并入相邻的回复组，不单独占组；
# - 没有决策注记的普通 bot 回复也各自成组，连续的普通 assistant 算一组；
# - 带 tool_calls 的 assistant 与 tool 结果不单独成组，跟着所属回复组一起留/裁。
# ---------------------------------------------------------------------------

_DECISION_NAMES = ("对当前聊天消息的决策建议", "对以上聊天记录的决策建议")
_NOTE_HEAD_RE = re.compile(
    r"^(?:(?:\[\d{1,2}:\d{2}\]|\[决策记录\]|\[对当前聊天消息的决策建议\]|"
    r"\[对以上聊天记录的决策建议\])\s*)+")
_TIME_HEAD_RE = re.compile(r"^\d{1,2}:\d{2}\s*")
_TOOL_NOTE_RE = re.compile(r"^(?:\[[^\]]{0,40}\]\s*)*【工具回调")


def decision_note_kind(msg: Any) -> str:
    """决策注记是「建议回复」还是「建议不回」；不是注记返回空串。

    与 manager.is_decision_note 认的形态保持一致（dec / 固定名 / [决策记录] / 正文开头）。
    """
    try:
        role = str(_get(msg, "role") or "")
        name = str(_get(msg, "name") or "")
        text = str(_text_of(_get(msg, "content")) or "")
    except Exception:
        return ""
    if role != "assistant":
        return ""
    stripped = text.lstrip()
    # 只剥注记自己的前缀（时间/决策记录/声明），别把普通回复开头的「[笑]」也剥掉。
    body = _NOTE_HEAD_RE.sub("", stripped)
    # 旧注记可能是「[决策记录] 00:53 判定要回」，剥掉括号头后再剥掉时间。
    body = _TIME_HEAD_RE.sub("", body)
    is_note = (
        bool(_get(msg, "dec"))
        or name in _DECISION_NAMES
        or stripped.startswith("[决策记录]")
        or body.startswith("建议回复")
        or body.startswith("建议不回")
        or body.startswith("判定要回")
        or body.startswith("判定不回")
    )
    if not is_note:
        return ""
    if body.startswith("建议回复") or body.startswith("判定要回"):
        return "reply"
    return "noreply"


def is_tool_note(msg: Any) -> bool:
    """assistant 里的工具回调消息（别的插件跑完工具后记进来的）。"""
    try:
        role = str(_get(msg, "role") or "")
        name = str(_get(msg, "name") or "")
        text = str(_text_of(_get(msg, "content")) or "")
    except Exception:
        return False
    if role != "assistant":
        return False
    return (
        bool(_get(msg, "tnote"))
        or name.startswith("工具回调·")
        or bool(_TOOL_NOTE_RE.match(text.lstrip()))
    )


_RECALL_NOTE_RE = re.compile(r"^(?:\[[^\]]{0,40}\]\s*)*\[撤回消息\]")


def is_recall_note(msg: Any) -> bool:
    """撤回消息注记（v27.1，用户 m35283）：与 manager.is_recall_note 同口径。"""
    try:
        role = str(_get(msg, "role") or "")
        name = str(_get(msg, "name") or "")
        text = str(_text_of(_get(msg, "content")) or "")
    except Exception:
        return False
    if role != "assistant":
        return False
    if name == "撤回消息":
        return True
    return bool(_RECALL_NOTE_RE.match(text.lstrip()))


def assistant_groups(messages: List[Any]) -> List[dict]:
    """把窗口里的决策注记分组，返回按时间排好的组（v36，用户 m39593 更正）。

    - 每个决策注记（建议回复 / 建议不回）各自独立一组，不跟回复内容绑定；
    - bot 的实际回复、工具回调、带 tool_calls 的调用及 tool 结果一律不算组；
    - 撤回消息注记也不是决策注记，不占名额；user 消息只当背景，不算组。

    返回 [{"kind": "reply" | "noreply", "indexes": [该注记下标], "tool_call_ids": set()}]，
    保留 tool_call_ids 字段只是兼容旧读取方的形状，它总是空集合。
    """
    groups: List[dict] = []
    for i, msg in enumerate(messages or []):
        kind = decision_note_kind(msg)
        if kind:
            groups.append({"kind": kind, "indexes": [i], "tool_call_ids": set()})
    return groups


def trim_assistant_groups(messages: List[Any], keep_groups: int,
                          removed_out: Optional[List[Any]] = None) -> int:
    """只保留最近 keep_groups 个决策注记，返回摘掉的条数。

    v36（用户 m39593 更正）：只摘更早的决策注记（建议回复 / 建议不回各算一组）；
    bot 的实际回复、带 tool_calls 的调用、工具回调、tool 结果和 user 消息一条都不动。
    """
    if keep_groups < 1 or not messages:
        return 0
    groups = assistant_groups(messages)
    if len(groups) <= keep_groups:
        return 0
    drop_ids = set()
    for grp in groups[:-keep_groups]:
        drop_ids.update(grp["indexes"])
    if not drop_ids:
        return 0
    removed = []
    kept = []
    for i, msg in enumerate(messages):
        if i in drop_ids:
            removed.append(msg)
        else:
            kept.append(msg)
    messages[:] = kept
    if removed_out is not None:
        removed_out.extend(removed)
    return len(removed)


def trim_image_groups(messages: List[Any], keep_groups: int, *, is_pure_image_fn,
                      sender_fn, removed_out: Optional[List[Any]] = None) -> int:
    """只保留最近 keep_groups 组纯图片消息，返回摘掉的条数。

    连续、同一 sender 的纯图片 user 消息算一组（连发合并过的多张图算一组）；
    别的消息、或 sender 变了 / 取不到 sender，都另起一组。
    keep_groups <= 0 时一组不留；组数没超过 keep_groups 就一条也不摘。
    """
    if not messages:
        return 0
    groups: List[List[int]] = []
    cur: List[int] = []
    cur_sender = ""
    for i, msg in enumerate(messages):
        pure = False
        try:
            pure = (str(_get(msg, "role") or "") == "user"
                    and bool(is_pure_image_fn(msg)))
        except Exception:
            pure = False
        if not pure:
            if cur:
                groups.append(cur)
                cur = []
                cur_sender = ""
            continue
        try:
            sender = str(sender_fn(msg) or "")
        except Exception:
            sender = ""
        if cur and sender and sender == cur_sender:
            cur.append(i)
            continue
        if cur:
            groups.append(cur)
        cur = [i]
        cur_sender = sender
    if cur:
        groups.append(cur)
    if not groups:
        return 0
    if keep_groups <= 0:
        drop_groups = groups
    elif len(groups) <= keep_groups:
        return 0
    else:
        drop_groups = groups[:-keep_groups]
    drop_ids = set()
    for grp in drop_groups:
        drop_ids.update(grp)
    if not drop_ids:
        return 0
    removed = []
    kept = []
    for i, msg in enumerate(messages):
        if i in drop_ids:
            removed.append(msg)
        else:
            kept.append(msg)
    messages[:] = kept
    if removed_out is not None:
        removed_out.extend(removed)
    return len(removed)
