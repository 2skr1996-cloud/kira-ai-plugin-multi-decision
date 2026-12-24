"""请求上下文记录：每轮把真正发给模型的上下文落一份。

观察窗只有消息文本，这个有 agent 真正看到的一切：
system 段有哪些、历史多长、尾部动态块写了什么、本批怎么拼的。
"""

from __future__ import annotations

import copy
import hashlib
import json
import mimetypes
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Optional

from core.logging_manager import get_logger

from .image_labels import ImageLabel
from .subagent_handoff import WAIT_NOTE_NAME, is_handoff_note_text
from .tool_call_log import append_call
from .prefix_projection import comparison_pair, legacy_record_estimate, valid_fingerprints
from .tracer import (_approx_tokens, _est_from_parts, _est_from_parts_v2, _flat_of,
                      _prompt_tokens_est, _prompt_tokens_est_legacy, _record_model,
                      _tool_definition_tokens_est, prompt_estimate_fields,
                      record_tool_definition_usage, usage_event)

try:  # 同包内的计数口径，测试桩里没有就退回「数组长度」
    from ..window.trim import count_messages as _count_messages
except Exception:  # pragma: no cover
    def _count_messages(ms):
        return len(ms or [])


def _count_summary_rows(ms) -> int:
    """数窗口里有几条【中期摘要】注入行（按消息条数，不是按字符）。

    用户 m05832 图1：快照标题的「用户 N 条」本来就扣掉了这些注入行，走势柱要跟它
    同一个口径——否则柱高会凭空高出一整段摘要，看着像「59 条却顶到 90」。
    """
    total = 0
    for m in ms or []:
        if not isinstance(m, dict):
            continue
        if str(m.get("role") or "") != "user":
            continue
        text = m.get("content")
        if text is None:
            text = m.get("text")
        if isinstance(text, list):
            text = "".join(str(part.get("text") if isinstance(part, dict) else part)
                           for part in text)
        if isinstance(text, str) and text.lstrip().startswith("【中期摘要"):
            total += 1
    return total


def _count_chat_user_rows(ms) -> int:
    """数「真正的用户消息」：user 行去掉【中期摘要】注入行。

    用户 m19791：回复快照的 window_user 本来就不含摘要，走势柱再减一次摘要
    就被压矮了（21:27 那根只剩 1）；这里统一给两条链一个不含摘要的用户条数。
    """
    total = 0
    for m in ms or []:
        if isinstance(m, dict) and str(m.get("role") or "") == "user":
            total += 1
    return max(0, total - _count_summary_rows(ms))


def _chat_user_of(data) -> int:
    """老记录兜底：有 messages 就现数，没有就按 window_user 减摘要条数。"""
    ms = data.get("messages") or []
    if ms:
        return _count_chat_user_rows(ms)
    wu = int(data.get("window_user") or 0)
    sn = int(data.get("window_summary_n") or 0) if "window_summary_n" in data else 0
    return max(0, wu - sn)

logger = get_logger("multi_decision", "orange")

#: v3.67（用户 m20117）：超上限不立刻删——刚写下的东西先留 5 分钟缓冲，
#: 下一次写入触发的清理再把超出的部分带走（免得一轮还在跑、文件就被删）。
PRUNE_GRACE_SECONDS = 300

#: v3.47（用户 2026-10-24 第 2 条）：请求账本只保留这么多天。
#: requests/<sid>/ 每会话只留 keep 份（默认 100），忙的群一天就超了；
#: 账本跟它并列放在 stats/requests.jsonl，只按时间滚动清理。
LEDGER_KEEP_DAYS = 30


def _atomic_write_text(path: Path, text: str) -> None:
    """H03：同目录唯一临时文件写完再原子替换，失败清掉临时文件、目标保持原样。

    直接覆盖写遇到半途失败会留下半份 JSON；同名的固定 .tmp 又会让两路写互相踩。
    """
    tmp: Optional[Path] = None
    try:
        fd, name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
        os.close(fd)
        tmp = Path(name)
        tmp.write_text(text, encoding="utf-8")
        try:
            with open(tmp, "rb+") as fh:
                os.fsync(fh.fileno())
        except OSError:
            pass
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass


def _outcome_of(data: dict) -> str:
    """一份快照属于哪一类：replied / no_reply / failed / decision / trim。"""
    try:
        oc = str((data or {}).get('outcome') or '')
    except Exception:
        return 'replied'
    if oc:
        return oc
    d = data or {}
    if d.get('failed'):
        return 'failed'
    return 'replied' if d.get('replied') else 'no_reply'


_SUBAGENT_FLOW_OUTCOME = "subagent"


def is_subagent_flow_record(data: dict) -> bool:
    """这份快照是不是「子代理流程」那条独立记录（用户 m53816）。

    子代理的完整过程不再塞进回传轮那份记录里，而是自己落一份文件；文件名仍是
    毫秒时间戳，所以按名字排序天然排在派发那次调用与回传轮之间。它跟回复/决策/
    裁切同目录，靠 kind / outcome 两个标记认出来。
    """
    if not isinstance(data, dict):
        return False
    return (str(data.get("kind") or "") == "subagent_flow"
            or str(data.get("outcome") or "") == _SUBAGENT_FLOW_OUTCOME)


def _flow_summary(flow) -> dict:
    """列表行要的那几项：名字、第几轮、状态、步数、结果摘要与用量估算。

    完整过程（每条最多 3000 字、最多 200 步）只在详情里给，列表行不带，否则
    一页 100 行会把几十万字塞进 /requests 的响应。
    """
    if not isinstance(flow, dict):
        return {}
    steps = flow.get("steps")
    result = str(flow.get("result") or "")
    usage = flow.get("usage") if isinstance(flow.get("usage"), dict) else {}
    rounds = 0
    tool_calls = 0
    if isinstance(steps, list):
        for st in steps:
            if not isinstance(st, dict):
                continue
            if st.get("role") == "assistant":
                rounds += 1
            tool_calls += len(st.get("tool_calls") or [])
    input_tokens = int(usage.get("input_tokens") or 0)
    output_tokens = int(usage.get("output_tokens") or 0)
    cached = usage.get("cached_tokens")
    cached_tokens = int(cached) if cached is not None else None
    cache_hit = usage.get("cache_hit")
    if cache_hit is None and input_tokens and cached_tokens is not None:
        cache_hit = round(cached_tokens * 100.0 / input_tokens, 1)
    effort = flow.get("reasoning_effort")
    if effort is None:
        effort = usage.get("reasoning_effort")
    if effort is None:
        effort = flow.get("effort")
    if effort is None:
        effort = usage.get("effort")
    return {
        "title": str(flow.get("title") or ""),
        "turn": flow.get("turn"),
        "status": str(flow.get("status") or ""),
        "steps": len(steps) if isinstance(steps, list) else 0,
        "rounds": rounds,
        "tool_calls": tool_calls,
        "result": result[:200],
        "error": str(flow.get("error") or "")[:200],
        "agent_id": str(flow.get("id") or ""),
        "captured_at": flow.get("captured_at") or 0,
        "started_at": int(flow.get("started_at") or 0),
        "finished_at": int(flow.get("finished_at") or 0),
        "elapsed_ms": int(flow.get("elapsed_ms") or 0),
        "payload_bytes": int(flow.get("payload_bytes") or 0),
        "model": str(usage.get("model") or ""),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_tokens": cached_tokens,
        "cache_hit": cache_hit,
        "reasoning_effort": effort,
        "usage_calls": int(usage.get("calls") or 0),
        "usage_estimated": bool(usage.get("estimated")),
        "usage_ambiguous": bool(usage.get("ambiguous")),
    }


_NOTICE_HEAD_RE = re.compile(
    r"^\[\s*\d{1,2}:\d{2}\s*\]\s*Notice\s*\[(?:group_id|user_id):[^\]]*\]\s*\|")


def _notice_head_only(text: str) -> bool:
    """整段只剩一句空的 Notice 头（后面没有任何正文）才算。"""
    s = str(text or "").lstrip()
    head = _NOTICE_HEAD_RE.match(s)
    if head is None:
        return False
    return not s[head.end():].strip()


def notice_only_record(data: dict) -> bool:
    """这一轮是不是「只有别的插件的通知、没有谁在说话」的回调轮（用户 m17492 图5/图6）。

    别的插件（如 nai 出图）完成时会发一条 is_notice 事件，框架照样跑一整轮 LLM；
    那一轮没说话不是「空回复」，单独算一类，不进 24 小时统计。
    新记录直接看 notice_only / outcome="notice"；老记录没有这两个键，就看当时那份
    user_prompt 是不是只剩一句空的 Notice 头。
    """
    d = data if isinstance(data, dict) else {}
    if d.get("notice_only") is True or str(d.get("outcome") or "") == "notice":
        return True
    # 老记录：先看提示词分段。"message" 段全是空的 Notice 头、别的段都是插件自己塞的
    # 完成提示（如 nai_studio_completion），这一轮就是通知回调轮；message 段里有真
    # 内容就说明确实有人在说话，不算。
    parts = d.get("user_prompt_parts")
    if isinstance(parts, list) and parts:
        heads = [p for p in parts
                 if isinstance(p, dict) and str(p.get("name") or "") == "message"]
        if heads:
            return all(_notice_head_only(str(p.get("text") or "")) for p in heads)
    # 没有分段信息就退回看 user_prompt 开头：整段只剩一句空的 Notice 头才算。
    # 只取开头一小段，user_prompt 可能上百 KB。
    return _notice_head_only(str(d.get("user_prompt") or "")[:512])


def _safe_sid(sid: str) -> str:
    """sid 里带冒号（adapter:gm:1001），Windows 文件名不允许，换成下划线。

    注意别放行 "."：一旦 sid 是 ".."，这里会原样拼出上级目录，
    而 purge() 拿到路径后是直接 rmtree 的（审查报告：可删上级目录）。
    """
    safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in str(sid))
    return safe or "unknown"


#: 命中预估用的粗略 tokenizer 口径（v3.19）：CJK 一字算一个 token，其余每 4 字符算一个。
#: 只用于给「前缀能复用多少」估个百分比，不参与任何计费或上限判断。
#: v4.87：实现搬到 tracer.py 了（价目页反推缓存命中也要用同一份口径），这里只做转发。
#: 单张图片按 IMAGE_TOKENS 折算，见 tracer.py。


# 框架 assemble_prompt 会把这几段挪到最后一条 user 消息（见 core/provider/llm_model.py）
DYNAMIC_PROMPT_NAMES = ("sessions", "chat_env", "time", WAIT_NOTE_NAME)
MEMORY_PROMPT_NAME = "memory"
#: 插件把动态段挪到本轮消息之后时，用它包住那几段（dynamic_to_tail）
TAIL_MARK_NAMES = ("dynamic_context_start", "dynamic_context_end")
#: 唤醒标记（window/split.py 的 MARK=" [@你]"）：只打在 request.messages 与
#: user_prompt 的 message 段上，窗口本体那条没有。比对前必须归一，否则每条
#: 都「不相等」，本轮消息永远切不出历史（用户 m07060 图3：回复记录里同一条
#: @ 画了两遍，38/38 份 replied 快照都没有 incoming_messages）。
_MENTION_MARK = re.compile(r"\s*\[@你\]\s*")
#: user_prompt 里的 @昵称 形态：[At 1429260473(nickname: 樱井桃华)]
_AT_MARK = re.compile(r"\[At\s+-?\d+\(nickname:\s*([^)]*)\)\]")


def _join_reloc_blocks(blocks) -> str:
    """把几段动态文字拼成页面里那一块「系统动态段」。

    用户 m07111 图2：以前是空串相接，「…群里不会出现任何东西。## 核心记忆（Core
    Memory）」糊在同一行，前端认不出那是标题，看着像记忆被粘在规则句尾；只有标题
    没有正文的那一段（那次会话确实没记忆）也跟着挤成一团。现在段与段之间空一行，
    纯空段不占位。
    """
    parts = [str(b or "").strip("\n").rstrip() for b in (blocks or [])]
    return "\n\n".join(p for p in parts if p.strip())


_TS_HEAD_RE = re.compile(
    r"^\s*(?:\[\d{1,2}:\d{2}\]"
    r"|\[[A-Za-z]{3}\s+\d{1,2}\s+\d{4}[^\]]*\]"
    r"|\[\d{4}-\d{2}-\d{2}[^\]]*\])\s*"
)


_ROUND_HEAD_ID = re.compile(r"^[ \t]*\[message_id:[ \t]*([A-Za-z0-9_-]{1,200})[ \t]*\]")
_ROUND_NOTE_NAMES = {"对当前聊天消息的决策建议", "对以上聊天记录的决策建议"}


def _round_head_id(row) -> str:
    if not isinstance(row, dict) or row.get("role") != "user":
        return ""
    content = row.get("content")
    if isinstance(content, list):
        first = content[0] if content else None
        content = first.get("text") if isinstance(first, dict) and first.get("type") == "text" else None
    if not isinstance(content, str):
        return ""
    hit = _ROUND_HEAD_ID.match(_TS_HEAD_RE.sub("", content, count=1))
    return hit.group(1) if hit else ""


def _seen_reply_ids(record):
    """Only top-level incoming IDs count, never references inside another message."""
    rows = record.get("assembled") or record.get("messages") or []
    return {mid for row in (*rows, *(record.get("incoming_messages") or []))
            if (mid := _round_head_id(row))}


def _return_bound(messages, seen):
    """A contiguous window tail, never a second copy of a user or a tool group."""
    bound = len(messages)
    for i in range(bound - 1, -1, -1):
        row = messages[i]
        if not isinstance(row, dict):
            break
        if (row.get("role") == "assistant" and not row.get("tool_calls")
                and row.get("name") in _ROUND_NOTE_NAMES):
            continue
        mid = _round_head_id(row)
        if not mid or mid in seen:
            break
        bound = i
    return bound


def _confirmed_round_input(origin, messages, window_rows, prompt_parts, *, return_seen=None):
    """Only emit an explicit boundary when actual in-batch ownership is provable."""
    native = [{"role": "user", "content": text} for name, text in prompt_parts
              if name == "message" and isinstance(text, str) and text.strip()
              and not is_handoff_note_text(text)]
    if origin == "subagent_return":
        if len(native) == 1:
            bound = len(messages) if return_seen is None else _return_bound(messages, return_seen)
            return {"version": 1, "kind": origin, "history_bound": bound, "window_checked": True}, native
        return None
    if not isinstance(origin, tuple) or not origin:
        return None
    wanted = set(origin)
    current_at = [i for i, row in enumerate(messages) if _round_head_id(row) in wanted]
    bound = current_at[0] if current_at else len(messages)
    embedded = [_round_head_id(messages[i]) for i in current_at]
    if len(embedded) != len(set(embedded)):
        return None
    if current_at:
        # A non-current row after the split may be a real tool result or old reply.
        # Accept only an exact current-window note alongside the proven user rows.
        exact = {(r.get("name"), r.get("ts"), _row_body(r.get("content"))) for r in window_rows
                 if r.get("name") in _ROUND_NOTE_NAMES and isinstance(r.get("ts"), (int, float)) and r["ts"] > 0}
        for row in messages[bound:]:
            if _round_head_id(row) in wanted:
                continue
            if (not isinstance(row, dict) or row.get("role") != "assistant"
                    or (row.get("name"), row.get("ts"), _row_body(row.get("content"))) not in exact):
                return None
    available = {}
    for row in native:
        mid = _round_head_id(row)
        if mid not in wanted or mid in available:
            return None
        available[mid] = row
    # Rows already in request.messages stay there; only real external native input
    # belongs in incoming_messages. Coverage needs proof for every event in the batch.
    # A retained native anchor can deliberately duplicate a window row. The
    # legacy view owns its media overlay until both sources are unambiguous.
    if set(embedded) & available.keys() or wanted != set(embedded) | set(available):
        return None
    return {"version": 1, "kind": "chat", "history_bound": bound}, list(available.values())


def _row_ids(value: Any) -> list[str]:
    return re.findall(r"message_id:\s*(-?\d+)", str(value or ""))


def _row_body(value: Any) -> str:
    """剥掉开头的时间戳再压空白——窗口里是「[Oct 30 2026 21:43 Fri] …」，
    快照里是「[21:43] …」，同一句话两种写法。"""
    text = str(value or "")
    for _ in range(3):
        nxt = _TS_HEAD_RE.sub("", text, count=1)
        if nxt == text:
            break
        text = nxt
    # v4.65（用户 m36008）：注记发出去时带「[对当前聊天消息的决策建议] 」声明，
    # 窗口本体没有这一截——比对前先剥掉，否则同一条会被画两遍。
    text = re.sub(r"^\s*\[(?:对当前聊天消息的决策建议|对以上聊天记录的决策建议)\]\s*",
                  "", text, count=1)
    return _row_key(text)


def _same_row(a: Any, b: Any) -> bool:
    """v4.52（用户 m25902 图1）：两条消息是不是同一条。

    以前拿 _row_key 逐字比，可窗口行带完整日期、快照行只有 [HH:MM]，永远不相等，
    于是本轮那几条既留在 ② 又画进 ③（同一条消息在历史里也出现一次）。
    先认 message_id，都没有 id 才比剥掉时间戳的正文。
    """
    ia, ib = _row_ids(a), _row_ids(b)
    if ia and ib:
        return ia[0] == ib[0]
    if ia or ib:
        return False
    return _row_body(a) == _row_body(b)


def _msg_sig_of(msg) -> str:
    """一条消息的指纹：角色 + 整段正文（A4，用户 m26791：以前只取前 400 字）。"""
    try:
        if isinstance(msg, dict):
            role = str(msg.get("role") or "")
            content = msg.get("content")
        else:
            role = str(getattr(msg, "role", "") or "")
            content = getattr(msg, "content", "")
    except Exception:
        return ""
    if not isinstance(content, str):
        try:
            content = json.dumps(content, ensure_ascii=False)
        except Exception:
            content = str(content)
    return role + "|" + content.strip()


def _row_key(value: Any) -> str:
    """比对两条消息是不是同一条：去掉唤醒标记、压掉空白。

    A4（用户 m26791）：以前只取前 400 字——两条长消息前半段一样、后半段不同，
    会被当成同一条，历史与本轮的分界、命中判断都跟着错。改成整段比。
    """
    text = str(value or "")
    if not text:
        return ""
    if "[@你]" in text:
        text = _MENTION_MARK.sub(" ", text)
    if "[At " in text:
        # 框架会把 user_prompt 里的 @昵称 改写成 [At 1429260473(nickname: 樱井桃华)]，
        # 窗口与 messages 里仍是 @樱井桃华；不还原就只差这一处。
        text = _AT_MARK.sub(lambda m: "@" + (m.group(1) or "").strip(), text)
    return " ".join(text.split())
#: 插件自己拼在本轮消息最下面的那一段（格式强化 / 系统动态段）。用户 m06046 图4：
#: 以前它没进这个名单，被算成「本轮消息」，动态段那一栏就只剩框架给的几十字。
DYNAMIC_TAIL_NAME = "dynamic_tail"


def _relocated(name: str, dynamic_position: str, memory_position: str) -> bool:
    """这一段组装后还留在 system 里吗（False = 会被挪到本轮用户消息末尾）。"""
    if name in DYNAMIC_PROMPT_NAMES and dynamic_position == "latest_user":
        return True
    if name == MEMORY_PROMPT_NAME and memory_position == "latest_user":
        return True
    return False


def _to_dict(msg: Any) -> Any:
    if isinstance(msg, dict):
        return msg
    to_dict = getattr(msg, "to_dict", None)
    if callable(to_dict):
        try:
            return to_dict()
        except Exception:
            return {"role": getattr(msg, "role", ""), "content": _plain_content(getattr(msg, "content", ""))}
    return {"role": getattr(msg, "role", ""), "content": _plain_content(getattr(msg, "content", ""))}


_DEC_NOTE_HEAD = ("建议回复", "建议不回", "判定要回", "判定不回")


def _prepared_refs_by_mid(rows: Any) -> dict:
    """按 message_id 取「这次真正挂进请求」的图片（用户 m18251）。

    快照行原来按 request._mdp_incoming_media 补图，那是收消息时存下的整包图；
    转发消息按策略只挂前几张，两边对不上就会显示「已发 58」。
    这里从已准备的发送集合里取实际挂上的引用。
    """
    out: dict = {}
    if not rows:
        return out
    try:
        from ..window.buffer import ids_of
    except Exception:  # pragma: no cover
        return out
    for row in rows:
        if not isinstance(row, dict):
            continue
        content = row.get("content")
        if not isinstance(content, (list, tuple)):
            continue
        text = "\n".join(str(p.get("text") or "") for p in content
                         if isinstance(p, dict) and p.get("type") == "text")
        refs = [p for p in content
                if isinstance(p, dict) and p.get("type") == "kira_image_ref" and p.get("path")]
        if not text or not refs:
            continue
        try:
            ids = ids_of([{"role": "user", "content": text}])
        except Exception:
            ids = []
        for mid in ids:
            out.setdefault(mid, []).extend(refs)
    return out


def _decorate_rows(rows: Any, media_by_id: Any, prepared: Any = None) -> None:
    """给快照里的消息行补上「判定注记」标记与图片引用（用户 m08158）。

    快照存的是框架 Message，只有 role/content：窗口里那些 media 与 decnote
    全丢了。于是回复记录 ③ 里既看不到这次决策的注记（前端认注记靠 decnote /
    name / 「[决策记录]」前缀，注记正文只写「建议回复／建议不回（…）」或旧「判定要回（…）」），也看不到刚发的图
    （media 为空 → 一张白卡）。这里按正文把注记认回来（跟 window/manager.py
    同一套规则），图片按 message_id 从 request._mdp_incoming_media 取。
    """
    if not rows:
        return
    try:
        from ..window.buffer import ids_of
    except Exception:  # pragma: no cover
        ids_of = None
    for row in rows:
        if not isinstance(row, dict):
            continue
        body = row.get("content")
        text = body if isinstance(body, str) else "\n".join(
            str(p.get("text") or "") for p in (body or []) if isinstance(p, dict))
        if str(row.get("role") or "") == "assistant" and not row.get("decnote"):
            # 老注记带「[决策记录] 12:00」前缀（v4.05 之后才去掉），两种都认。
            head = re.sub(r"^\[决策记录\]\s*(?:\d{1,2}:\d{2})?\s*", "", text.lstrip())
            # v4.39（用户 m20312）：注记正文现在也带「[HH:MM] 」，认之前先剥掉
            head = re.sub(r"^\[\d{1,2}:\d{2}\]\s*", "", head)
            # v4.65（用户 m36008）：出口还会加「[对当前聊天消息的决策建议]」；
            # 建议口吻的新注记和旧判定注记都可能带这个声明，认之前一并剥掉。
            head = re.sub(r"^\[(?:对当前聊天消息的决策建议|对以上聊天记录的决策建议)\]\s*", "", head)
            if head.startswith(_DEC_NOTE_HEAD):
                row["decnote"] = True
                row.setdefault("name", "对当前聊天消息的决策建议")
                row.setdefault("who", "对当前聊天消息的决策建议")
        if row.get("media") or not media_by_id or ids_of is None:
            continue
        try:
            ids = ids_of([{"role": "user", "content": body}])
        except Exception:
            ids = []
        got: list[dict] = []
        for mid in ids:
            src = media_by_id.get(mid) or []
            # 用户 m18251：转发消息只挂策略允许的那几张，快照里的「已发 N」要跟
            # 真正发出去的一致，不能拿收消息时存下的整包图。
            if prepared and "[Forward" in text:
                src = prepared.get(mid) or []
            for ref in src:
                if not isinstance(ref, dict) or not ref.get("path"):
                    continue
                item = {"path": ref.get("path"), "mime": ref.get("mime") or ""}
                if ref.get("name"):
                    item["name"] = ref.get("name")
                if item not in got:
                    got.append(item)
        if got:
            row["media"] = got


def _chars_of(msgs: list) -> int:
    """粗算一份消息列表的字符数（字符串算长度，多模态只数文字部分）。

    v3.89（用户 m05321）：裁切快照现在含待发，字符数要按整份快照算，
    不能再拿裁后窗口的 after_chars 充数。
    """
    total = 0
    for m in msgs or []:
        c = (m or {}).get("content") if isinstance(m, dict) else getattr(m, "content", "")
        if isinstance(c, str):
            total += len(c)
            continue
        if isinstance(c, (list, tuple)):
            for part in c:
                if isinstance(part, str):
                    total += len(part)
                elif isinstance(part, dict) and isinstance(part.get("text"), str):
                    total += len(part.get("text") or "")
    return total


def _plain_content(content: Any) -> Any:
    """保留数组结构，别把多模态 content 拍成 str（会变成 Python 字典表示）。"""
    if content is None:
        return ""
    if isinstance(content, (str, dict)):
        return content
    if isinstance(content, (list, tuple)):
        out = []
        for part in content:
            if isinstance(part, (str, int, float, dict)) or part is None:
                out.append(part)
            else:
                out.append(str(part))
        return out
    return str(content)


def _content_chars(content: Any) -> int:
    """content 可能是 str / 多模态数组 / dict，逐层累加字符数。"""
    if content is None:
        return 0
    if isinstance(content, str):
        return len(content)
    if isinstance(content, (list, tuple)):
        return sum(_content_chars(x) for x in content)
    if isinstance(content, dict):
        return sum(_content_chars(k) + _content_chars(v) for k, v in content.items())
    return len(str(content))


def _msg_chars(msg: Any) -> int:
    d = _to_dict(msg)
    n = _content_chars(d.get("content"))
    tc = d.get("tool_calls")
    if tc:
        try:
            n += len(json.dumps(tc, ensure_ascii=False))
        except Exception:
            n += _content_chars(tc)
    return n


_IMAGE_TYPES = {"kira_image_ref", "image_url", "image", "input_image"}


def _count_image_parts(value: Any) -> int:
    """数一段投影里有多少个图片 part（v3.52，用户 m07864 第 4 条）。

    图片只活在 native 投影里，``assembled`` 的 content 是纯字符串，所以字符前缀
    比例看不见它们；命中预估要按 token 折算时得先知道图有几张。
    """
    if isinstance(value, dict):
        n = 1 if value.get("type") in _IMAGE_TYPES else 0
        for v in value.values():
            n += _count_image_parts(v)
        return n
    if isinstance(value, (list, tuple)):
        return sum(_count_image_parts(v) for v in value)
    return 0


_PAYLOAD_FIELDS = (
    "text_payload_bytes", "image_count", "image_bytes",
    "image_base64_estimated_bytes", "total_estimated_bytes",
    "image_unknown_count", "payload_estimate_complete", "payload_measurement",
    "payload_estimate_source",
)


def media_file_size(path: str, data_root) -> Optional[int]:
    """记录里的相对路径 × 数据目录 → 源图字节数；取不到（远端/已清理）返回 None。

    v4.41（用户 m21541）：决策图片的路径形如
    plugin_data/<插件>/media_cache/<sha>.jpg，落在数据目录里而不是 session_media，
    所以这里只要求它解析后仍在数据目录内（不接受绝对路径跑到外面去）。
    """
    if not path or data_root is None:
        return None
    try:
        root = Path(data_root).resolve()
        target = (root / str(path)).resolve()
        target.relative_to(root)
        return target.stat().st_size if target.is_file() else None
    except (OSError, ValueError, TypeError):
        return None


def payload_metrics(record: dict, data_root=None) -> dict:
    """Estimate JSON/base64 size from explicit request parts, never display lookups.

    File sizes are source sizes, not compressed images or measured network traffic.
    Missing/remote references remain unknown; partial totals are explicitly marked.
    """
    if all(key in record for key in _PAYLOAD_FIELDS):
        return {key: record[key] for key in _PAYLOAD_FIELDS}
    if data_root is None:
        try:
            from core.utils.path_utils import get_data_path
            data_root = get_data_path()
        except Exception:
            data_root = None
    image_count = image_bytes = encoded_bytes = unknown = 0

    def image_part(part):
        nonlocal image_count, image_bytes, encoded_bytes, unknown
        image_count += 1
        url = part.get("image_url") or part.get("url") or ""
        if isinstance(url, dict):
            url = url.get("url") or ""
        path = part.get("path") or ""
        mime = str(part.get("mime_type") or "")
        size = None
        encoded_size = None
        if isinstance(url, str) and url.startswith("data:") and ";base64," in url:
            prefix, encoded = url.split(",", 1)
            encoded = re.sub(r"\s", "", encoded)
            if (encoded and len(encoded) % 4 == 0
                    and re.fullmatch(r"[A-Za-z0-9+/]*={0,2}", encoded)):
                encoded_size = len(encoded)
                size = encoded_size // 4 * 3 - len(encoded) + len(encoded.rstrip("="))
                mime = prefix[5:].split(";", 1)[0]
        elif path and data_root is not None:
            try:
                root = Path(data_root).resolve()
                media_root = (root / "session_media").resolve()
                target = (root / str(path)).resolve()
                target.relative_to(media_root)
                if target.is_file():
                    size = target.stat().st_size
                    mime = mime or mimetypes.guess_type(target.name)[0] or "image/jpeg"
            except (OSError, ValueError, TypeError):
                pass
        if size is None:
            unknown += 1
            # Keep unknown references/URLs in the JSON baseline, without fetching them.
            return dict(part)
        image_bytes += size
        encoded_bytes += encoded_size if encoded_size is not None else 4 * ((size + 2) // 3)
        image_url = {"url": "data:%s;base64," % (mime or "image/jpeg")}
        detail = part.get("detail")
        if isinstance(part.get("image_url"), dict):
            detail = part["image_url"].get("detail", detail)
        if detail:
            image_url["detail"] = detail
        return {"type": "image_url", "image_url": image_url}

    def content(value):
        if isinstance(value, dict):
            if value.get("type") in _IMAGE_TYPES:
                return image_part(value)
            return {key: content(v) for key, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [content(v) for v in value]
        return value

    projected = isinstance(record.get("assembled_with_native"), list)
    assembled = record.get("assembled_with_native") if projected else (record.get("assembled") or record.get("messages") or [])
    baseline = [
        {"role": m.get("role"), "content": content(m.get("content"))}
        for m in assembled if isinstance(m, dict)
    ]
    text_bytes = len(json.dumps(baseline, ensure_ascii=False).encode("utf-8"))
    # v4.41（用户 m21541）：v4.41 之前的决策记录只存了图片路径、没写体积。
    # 这里按路径补算一次（源图大小 + base64 估算），老记录的「体积估算」
    # 也能写成「文 X · 图 Y」，不用等下一轮决策才有数。
    if not image_count and record.get("decision_only"):
        for it in (record.get("decision_images") or []):
            if not isinstance(it, dict):
                continue
            size = media_file_size(str(it.get("path") or ""), data_root)
            if size is None:
                unknown += 1
                continue
            image_count += 1
            image_bytes += size
            encoded_bytes += 4 * ((size + 2) // 3)
    return {
        "text_payload_bytes": text_bytes,
        "image_count": image_count,
        "image_bytes": image_bytes,
        "image_base64_estimated_bytes": encoded_bytes,
        "total_estimated_bytes": text_bytes + encoded_bytes,
        "image_unknown_count": unknown,
        "payload_estimate_complete": unknown == 0,
        "payload_measurement": ("estimated_native_projection_not_wire_bytes" if projected
                                else "estimated_json_and_explicit_images_not_wire_bytes"),
        "payload_estimate_source": ("read_time_native_projection_reference_files" if projected
                                    else "read_time_reference_files"),
    }


def _unwrapped_reply(trace: Any) -> bool:
    """模型写了文字，却没有包在 <msg> 里——这一轮会算成「未回复」。

    用户 m02159 图6：记录里明明有模型输出，群里却没有这条消息。原因就是框架
    只解析 <msg> 里的东西，裸文本解析出 0 条消息。这里给前端一个标记，让那一行
    说清是哪种没回，而不是笼统的「未回复」。<msg/> 是模型主动不说话，不算。
    """
    if not isinstance(trace, dict):
        return False
    text = ""
    for step in trace.get("steps") or []:
        if isinstance(step, dict) and step.get("text"):
            text += str(step["text"])
    text = text.strip()
    return bool(text) and "<msg" not in text.lower()


def _subagent_spawn_names(trace: Any) -> list[str]:
    """这一轮调用子代理工具时，返回派出/继续过的名称；用于列表「派子代理」徽标。

    spawn_agent 是新建子代理，followup_task 是子代理回传后继续派活；两者都算
    「派子代理」。以前只认 spawn_agent，后者就被误画成「工具回调」。
    """
    if not isinstance(trace, dict):
        return []
    names: list[str] = []
    for step in trace.get("steps") or []:
        if not isinstance(step, dict):
            continue
        for call in step.get("tool_calls") or []:
            if not isinstance(call, dict) or str(call.get("name") or "") not in ("spawn_agent", "followup_task"):
                continue
            args = call.get("args")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except Exception:
                    args = {}
            if not isinstance(args, dict):
                args = {}
            label = str(args.get("preset_name") or args.get("name") or "子代理").strip()
            if label and label not in names:
                names.append(label)
    return names


def _reply_choice_state(trace: Any) -> str:
    """模型主动不说话（只有空 <msg> 壳）→ no_reply；完全没有文本 → empty。

    用户 m42463 图1：回复模型本来就可以选择这一轮不说话；这跟「跑了但什么都没
    产出」不是一回事。记录层先分清，前端才能只写「建议回复」而不误报「空回复」。
    """
    if not isinstance(trace, dict):
        return ""
    text = ""
    for step in trace.get("steps") or []:
        if isinstance(step, dict) and step.get("text"):
            text += str(step["text"])
    text = text.strip()
    if not text:
        return "empty"
    if "<msg" not in text.lower():
        return ""
    outside = re.sub(r"<msg\b[^>]*>.*?</msg>|<msg\b[^>]*/>", "", text, flags=re.I | re.S).strip()
    bodies = re.findall(r"<msg\b[^>]*>(.*?)</msg>", text, flags=re.I | re.S)
    self_closing = bool(re.search(r"<msg\b[^>]*/>", text, flags=re.I))
    if not outside and not any(str(body).strip() for body in bodies) and (bodies or self_closing):
        return "no_reply"
    return ""


# ---------------------------------------------------------------- 命中预估（token 份额）
#
# v5.x（2026-11-12 用户 m12441「每条都尽量精准」）：命中预估不再拿 JSON 字符公共
# 前缀当命中量。字符口径有三处结构性偏差：图片是 token 但只有 0 字符；system prompt
# 占字符大头、token 小头；一条消息只改后半段，JSON 前缀照样算命中。
# 改成按「token 份额」算：分子是消息指纹公共前缀（cache_prefix_len）里那些消息的
# token，分母是整轮 token，图片按张折算。311 轮 DS 决策轮实测：
#   字符前缀口径 MAE 11.93pp ｜ 消息条数混合口径 7.44pp ｜ 本口径 4.5pp（中位 2.6pp）。
_EST_MID_RE = re.compile(r'\[message_id:\s*(-?\d+)\]|<msg\b[^>]*\bmessage_id="?(-?\d+)"?', re.I)
#: 图片 part 的类型名：这些不进正文 token，单独按张折算。
_EST_IMAGE_TYPES = ("kira_image_ref", "image_url", "image", "input_image")
#: 每条消息的角色/分隔开销（真实 wire 每条都要几个 token）。
_EST_MSG_OVERHEAD = 4
#: 缓存按块对齐，前缀尾部一般差几个点；311 轮拟合下来整体乘 0.97 偏差最小。
_EST_BLOCK_ROUND = 0.97


def _est_msg_parts(msg) -> tuple:
    """(会进 prompt 的正文, 消息自带的图片张数)。图片 part 不算正文。"""
    try:
        content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", "")
    except Exception:
        content = ""
    if isinstance(content, str):
        return content, 0
    if not isinstance(content, list):
        try:
            return json.dumps(content, ensure_ascii=False), 0
        except Exception:
            return str(content or ""), 0
    chunks = []
    images = 0
    for part in content:
        if isinstance(part, str):
            chunks.append(part)
        elif isinstance(part, dict):
            if str(part.get("type") or "") in _EST_IMAGE_TYPES:
                images += 1
                continue
            text = part.get("text")
            if isinstance(text, str):
                chunks.append(text)
    return "".join(chunks), images


def _est_mid_of(text: str) -> str:
    """消息里的 message_id（引用/转发也认），用来把 decision_images 归到它那条。"""
    match = _EST_MID_RE.search(text or "")
    if not match:
        return ""
    return match.group(1) or match.group(2) or ""


def _common_prefix_len(a: str, b: str) -> int:
    """公共前缀长度。二分 + 切片比较，比逐字符循环快一个量级。"""
    lo, hi = 0, min(len(a), len(b))
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if a[:mid] == b[:mid]:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _token_share_estimate(series: list, data: dict, previous: Optional[dict] = None) -> tuple:
    """这一轮大概能命中多少 token（百分比）；返回 (值, 依据)，算不出来时值给 None。

    v17：明确的工具定义按同一 v2 系数计入分母；只有与上一轮同类记录的工具定义
    完全一致且已有可复用消息前缀时，才把它计入可复用分子，否则只压低命中预估。
    旧记录缺工具快照仍按原口径，不擅自补零或扣减。
    """
    try:
        pref = int(data.get("cache_prefix_len") or 0)
    except (TypeError, ValueError):
        pref = 0
    if not series:
        return None, "no_series"
    pref = max(0, min(pref, len(series)))
    if pref <= 0 and not str(data.get("system_prompt") or "").strip():
        # 裁切快照这类没有真实请求体的记录：连系统提示词都没有，算出来只会是 0%。
        return None, "no_system"
    model = _record_model(data)
    texts = []
    images = []
    for msg in series:
        text, count = _est_msg_parts(msg)
        texts.append(text)
        images.append(count)
    # 图片是 token 却不在正文里：按 mid 归到它所在的那条消息。消息自带的 image part
    # 与 decision_images 取大者，同一张图不会算两遍。
    mapped = [0] * len(series)
    extra = data.get("decision_images") or []
    if extra:
        index = {}
        for pos, text in enumerate(texts):
            mid = _est_mid_of(text)
            if mid and mid not in index:
                index[mid] = pos
        for item in extra:
            if not isinstance(item, dict):
                continue
            pos = index.get(str(item.get("mid") or ""))
            if pos is not None:
                mapped[pos] += 1
    usage = record_tool_definition_usage(data)
    tools_known = bool(usage.get("tool_definition_recorded"))
    tools_est = _tool_definition_tokens_est(data) if tools_known else 0
    # 新口径用独立 v2 系数；工具定义先只保证进入分母。
    weight_of = ((lambda raw, count: _est_from_parts_v2(raw, count, model))
                 if tools_known else (lambda raw, count: _est_from_parts(raw, count, model)))
    total = weight_of(_approx_tokens(str(data.get("system_prompt") or "")), 0)
    head = total
    for pos, text in enumerate(texts):
        weight = (weight_of(_approx_tokens(text), max(images[pos], mapped[pos]))
                  + _EST_MSG_OVERHEAD)
        total += weight
        if pos < pref:
            head += weight
    if tools_known and tools_est > 0:
        total += tools_est
        same_tools = bool(previous and previous.get("tool_sig") == usage.get("tool_definition_signature"))
        # pref>0 表示已有可复用的消息公共前缀；只有工具表也没变才算进可复用分子。
        if pref > 0 and same_tools:
            head += tools_est
    if total <= 0:
        return None, "no_tokens"
    share = head * 100.0 / total * _EST_BLOCK_ROUND
    # 没有任何可复用的历史前缀时，上游仍会把系统提示词那段缓存起来（实测这一档
    # cached_tokens 恒等于系统提示词的 768 token），所以照旧给一个只算系统段的数，
    # 而不是退回字符口径——字符口径在这些轮里会高报成 30~50%。
    basis = "token_share" if pref > 0 else "system_only"
    return round(max(0.0, min(100.0, share)), 1), basis

def _cache_reported_of(data: dict):
    """这条记录写的时候，上游到底有没有回报 cached_tokens（v5.x 用户 m12891）。

    决策轮的用量记在记录顶层（decision_phase 写 cached_tokens），回复轮记在
    trace.totals 里，两处都会带 cache_reported。老记录没有这个键，返回 None，
    由调用方按「这个模型历史上从没报过缓存」这条稳定判据兜底——绝不在读的时候
    按当前模型或时间窗口重新判，否则切模型会把旧记录的口径一起翻掉。
    """
    flag = data.get("cache_reported")
    if isinstance(flag, bool):
        return flag
    trace = data.get("trace")
    if isinstance(trace, dict):
        totals = trace.get("totals")
        if isinstance(totals, dict):
            flag = totals.get("cache_reported")
            if isinstance(flag, bool):
                return flag
    return None


def _apply_tool_definition_fields(record: dict) -> dict:
    """把工具定义统计冻结进新记录，并把同一份字符数接入 sections / total_chars。

    只读兼容：旧记录缺 tool_definition_calls 时返回空字典，不补 0、不改文件。
    重入安全：已冻结的字段原样取回，tool_definition 段只保留一份。
    """
    usage = record_tool_definition_usage(record)
    if not usage.get("tool_definition_recorded"):
        return {}
    record.update(usage)
    sections = record.get("sections")
    if isinstance(sections, list):
        clean = [s for s in sections if not (isinstance(s, dict) and s.get("key") == "tool_definition")]
        chars = int(usage.get("tool_definition_chars") or 0)
        if chars > 0:
            clean.append({"key": "tool_definition", "label": "工具定义", "chars": chars})
        record["sections"] = clean
        record["total_chars"] = sum(int(s.get("chars") or 0) for s in clean if isinstance(s, dict))
    return usage


class RequestLog:
    """data/requests/<sid>/<毫秒时间戳>.json，每会话保留最近 N 轮。"""

    def __init__(self, data_dir, keep_rounds: int = 100, enabled: bool = True,
                 keep_days: int = 0, keep_of=None, days_of=None,
                 dec_keep: int = 0, dec_keep_of=None,
                 trim_keep: int = 0, trim_keep_of=None):
        self.enabled = bool(enabled)
        self.dir = Path(data_dir) / "requests"
        self.on_snapshot_saved = None
        # 用户 m18435 第 1 条：在飞记录目录。stage() 把整份 record 另存一份到这里，
        # flush() 时内存里没有就从这里捞回来。插件热重载（部署、改设置、手动重载）
        # 会清空 _pending，没有这份兜底那一轮永远没有快照——走势图上就是一根红柱
        # 「失败」，可实际那句回复已经发出去了。
        # 注意别放 requests/ 下：那里每个子目录都会被当成一个会话目录枚举。
        self.inflight_dir = Path(data_dir) / "inflight"
        try:
            self.keep = max(1, int(keep_rounds or 100))
        except (TypeError, ValueError):
            self.keep = 100
        # 用户 m13708 第 3 条：份数之外再加一条天数线（设置里的 requests_keep_days）。
        # 0 = 不限，只按每个会话的份数滚动；>0 时早于这么多天的快照也一起删。
        try:
            self.keep_days = max(0, int(keep_days or 0))
        except (TypeError, ValueError):
            self.keep_days = 0
        # 用户 m18059 第 4 条：缓存保留线按会话独立。keep_of(sid)/days_of(sid) 是
        # main.py 传进来的回调（读「这个群」的有效设置），没传回调就退回实例值。
        self._keep_of = keep_of
        self._days_of = days_of
        # v4.00（用户 m10782）：决策快照单独一类缓存。它和回复快照同目录、同命名，
        # 只能靠记录里的 decision_only 区分，所以份数上限也各算各的；没给就用回复那份。
        try:
            self.dec_keep = max(0, int(dec_keep or 0))
        except (TypeError, ValueError):
            self.dec_keep = 0
        self._dec_keep_of = dec_keep_of
        # v4.78（用户 2026-11-07 第 3 条）：裁切快照是窗口快照的一种，跟窗口日志共用
        # windows_keep 这份上限（回复/决策各有各的份数线）。没给回调就退回回复那份。
        try:
            self.trim_keep = max(0, int(trim_keep or 0))
        except (TypeError, ValueError):
            self.trim_keep = 0
        self._trim_keep_of = trim_keep_of
        if self.enabled:
            try:
                self.dir.mkdir(parents=True, exist_ok=True)
            except Exception:
                logger.exception("[multi-decision] 无法创建请求记录目录")
            try:
                self.inflight_dir.mkdir(parents=True, exist_ok=True)
            except Exception:
                logger.exception("[multi-decision] 无法创建在飞记录目录")
        self._pending: dict[tuple[str, str], dict] = {}
        # 用户 m24756：快照在钩子那一刻就 to_string() 定格了，框架之后还会往
        # format 段补 message_types / root_tags。这里留着这一轮的 system Prompt
        # 对象，等模型回话时再渲染一遍写回去（见 late_render）。
        self._late: dict[tuple[str, str], dict] = {}
        # (sid, event_id) -> 落盘文件名。重试成功要把结果补写回「原错误那一轮」的
        # 记录，得先能按事件号找回那份文件；重启后索引是空的，_find_name 兜底扫盘。
        self._names: dict[tuple[str, str], str] = {}
        # 用户 m26664：事件号 → 文件名 的整目录索引（每个 sid 一份，只补新文件）。
        # 以前 name_of 找不到就按 event_id 从最新往回扫 300 份 JSON（每份 120 KB，一次 1.1 秒），
        # 而重试链的根轮常常早被轮转掉了，扫完还是找不到、也不缓存，于是每次请求都白扫一遍
        # ——列表里三行重试就是 3.7 秒。现在整目录扫一次建索引，之后只解析比上次更新的文件。
        self._name_idx: dict[str, dict] = {}
        # v4.88：快照分类（reply / trim / decision）的记忆表。
        # 以前每次 _prune 都把目录里每份快照整份读一遍找标记，线上 474 份 / 42 MB，
        # 实测冷读 3.6 秒、热读 0.8 秒，而每落一份快照都要跑一次 _prune。
        self._kind_cache: dict[tuple, str] = {}
        # v3.47（用户 2026-10-24 第 2 条）：24 小时统计的账本。
        # requests/<sid>/ 每会话只留 keep 份，一天超过 keep 轮的会话
        # rounds / replied / failed / silent 就全被截在那个上限上
        # （线上 gm:1145141974：一天 179 轮结算、目录只剩 100 份、回复只数到 90，
        # 于是卡片上「群聊 186 次 回复 90 次」对不上）。
        # 账本只存计数需要的几个字段，不受 keep 影响，跟 traces 的 tokens.jsonl 同一套做法。
        self.ledger = Path(data_dir) / "stats" / "requests.jsonl"
        self._ledger_cache: Optional[tuple] = None
        # 账本是「读一整行 → 追加一行」的写法，多个会话（或线程池里的统计任务）
        # 同时结算会互相插进半行（审查报告）。写入串行化，读侧本来就容忍坏行。
        self._ledger_lock = threading.Lock()
        self._ledger_trim_at = 0.0
        # v3.66（用户 m19536 第 6 条）：同一份目录会被页面每 5 秒轮询一次。
        # 线上 gm:1145141974 100 份 / 14 MB，每次重算要 2.5 秒，直接把事件循环
        # 堵住——用户点「设置」「首页」时任何请求都排在后面，就是「卡很久」。
        # 这里按目录指纹（文件数 + 最新修改时间）缓存摘要行，新落一轮或裁掉旧文件
        # 才会重建；重建本身由调用方丢进线程，不占事件循环。
        self._rounds_cache: dict[str, tuple] = {}
        # v4.80（2026-11-07 性能）：轻量行缓存，按 (文件名, mtime_ns, size) 命中。
        # 决策快照保留加深到 300 份后目录有六百来份文件，轮询只该解析新落的那一份。
        self._light_cache: dict[str, dict[tuple, dict]] = {}
        # v5.x（用户 m26664 性能）：重摘要行也按 (文件名, mtime_ns, size) 增量缓存。
        # 回复记录页每 5 秒轮询一次全量列表，以前每落一份新快照就要把整批
        # （最多 1000 份 / 几十 MB）重新解析、重算前缀与 token 估算，页面就卡在
        # 「点开要加载好一会、新回复要等好一会才出来」。现在只算新落的那一份。
        self._rounds_row_cache: dict[str, dict[tuple, dict]] = {}
        self._rounds_meta_cache: dict[str, dict[tuple, dict]] = {}
        # prefix-v2 按同类请求的记录投影比较连续前缀，不跨模型推断缓存共享。
        # (sid, "decision") 只跟上一次决策比，(sid, "reply") 只跟上一次回复请求比。
        self._prev_cache: dict[tuple[str, str], tuple] = {}
        self._reply_seen: dict[str, set[str]] = {}

    # ------------------------------------------------------------------ 采集

    DEC_NOTE_NAME = "对当前聊天消息的决策建议"

    @staticmethod
    def _role_of(msg) -> str:
        try:
            if isinstance(msg, dict):
                return str(msg.get("role") or "")
            return str(getattr(msg, "role", "") or "")
        except Exception:
            return ""

    @classmethod
    def _is_note(cls, msg) -> bool:
        """这条 assistant 消息是不是决策注记（v4.14）。

        注记是「上一轮判定」的产物，属于本轮输入；bot 真正的回复才是冷条。
        v4.05 起正文不再带 [决策记录] 前缀，只剩 name，所以两个都认。
        """
        try:
            if isinstance(msg, dict):
                name = str(msg.get("name") or msg.get("who") or "")
                content = msg.get("content")
            else:
                name = str(getattr(msg, "name", "") or getattr(msg, "who", "") or "")
                content = getattr(msg, "content", "")
        except Exception:
            return False
        if name == cls.DEC_NOTE_NAME:
            return True
        if isinstance(content, str):
            return content.strip().startswith("[决策记录")
        return False

    def _tail_split(self, prev_series: list, messages: list, prefix_len: int) -> tuple:
        """prefix-v2：② 是连续一致前缀，③ 是其后的全部非复用后缀。

        保留旧返回结构及与 messages 一一对应的标记串：h=前缀，f=后缀，
        cold 固定为 0。f 不表示「首次出现」，也包括上轮产出、裁切重送与变投影。
        这里只描述记录投影的分区，不是上游 KV 缓存命中证明。
        """
        msgs = list(messages or [])
        n = max(0, min(int(prefix_len or 0), len(msgs)))
        return 0, len(msgs) - n, "h" * n + "f" * (len(msgs) - n)

    @staticmethod
    def _msg_sig(msg) -> str:
        """一条记录投影的指纹：角色 + 整段正文，不是 wire/KV 身份证明。

        不截断长正文，否则中段改变仍会被当成一致前缀。
        """
        return _msg_sig_of(msg)

    @staticmethod
    def _tail_equal(arr: list, inc: list) -> bool:
        """messages 的尾部是不是就是这批待发（v4.13）。

        决策快照有两种形态：待发已经并进窗口（尾部就是它们），或者待发还在
        pending 里（messages 里根本没有）。判断口径跟 dec_split 一致。
        """
        if not inc or not isinstance(arr, list) or len(arr) < len(inc):
            return False
        k = len(inc)
        for i in range(k):
            a = arr[len(arr) - k + i] or {}
            b = inc[i] or {}
            try:
                # A4（用户 m26791）：跟 _msg_sig 同一口径（整段比，不再只比前 400 字）。
                if _msg_sig_of(a) != _msg_sig_of(b):
                    return False
            except Exception:
                return False
        return True

    def _series_of(self, data: dict, kind: str = "") -> list:
        """一份快照用于分区比较的完整记录投影，不等同于真实 wire payload。

        决策补齐未并进窗口的待发；尾部已经包含待发时不再追加。
        按记录自身 outcome 决定是否补齐，kind 只兼容缺少 outcome 的调用。
        """
        arr = list(data.get("messages") or [])
        oc = str(data.get("outcome") or "") or str(kind or "")
        if oc == "decision":
            inc = data.get("incoming_messages") or []
            if isinstance(inc, list) and inc and not self._tail_equal(arr, inc):
                arr = arr + list(inc)
        return arr

    def _prev_series(self, sid: str, kind: str) -> tuple:
        """上一份同类请求的记录投影指纹；没有可比基准返回 ("", [])。

        decision 只认决策，reply 排除 decision/trim，不以另一类请求兜底。
        已删失的内存基准不可继续复用。
        """
        key = (sid, "decision" if str(kind or "") == "decision" else "reply")
        if key in self._prev_cache:
            cached = self._prev_cache[key]
            if cached[0] and not (self.dir / _safe_sid(sid) / cached[0]).is_file():
                self._prev_cache[key] = ("", [])
            return self._prev_cache[key]
        out: tuple = ("", [])
        folder = self.dir / _safe_sid(sid)
        try:
            files = sorted(folder.glob("*.json"), reverse=True)
        except Exception:
            files = []
        for f in files:
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            oc = str(data.get("outcome") or "")
            if key[1] == "decision":
                if oc != "decision":
                    continue
            elif oc in ("decision", "trim") or is_subagent_flow_record(data):
                continue
            arr = self._series_of(data)
            if not isinstance(arr, list):
                continue
            out = (f.name, copy.deepcopy(data) if key[1] == "decision"
                   else [self._msg_sig(m) for m in arr])
            break
        self._prev_cache[key] = out
        return out

    def _trim_between(self, sid: str, prev_name: str, upper_name: str = "") -> bool:
        """基准快照之后、这一份之前有没有发生过裁切（v4.26 用户 m22281）。

        裁切可能搬动或重建记录投影；prefix-v2 保留裁切使前缀失效的契约。
        此字段只说明分区原因，不代表 provider 实测缓存用量。

        M04：查看历史详情时传 upper_name（这一份自己的文件名），只看
        (prev_name, upper_name) 之间——后来才发生的裁切不能算到旧快照头上，
        否则一裁切，所有老记录的命中数都跟着变。
        """
        if not prev_name:
            return False
        folder = self.dir / _safe_sid(sid)
        try:
            files = sorted(folder.glob("*.json"), reverse=True)
        except Exception:
            return False
        started = not upper_name
        for f in files:
            if f.name == prev_name:
                return False
            if not started:
                # 还没走到「这一份」：它后面的快照都晚于它，跳过（M04）。
                if f.name == upper_name:
                    started = True
                continue
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            if str(data.get("outcome") or "") == "trim":
                return True
        return False

    def recalc_cache(self, sid: str, name: str, data: dict) -> dict:
        """只读重算 prefix-v2 分区；与写入共用严格同类基准及裁切上界。

        无更早同类基准也返回显式零前缀，覆盖旧记录可能残留的跨模型估计。
        messages / incoming / assembled 等原文均不修改。
        """
        oc = _outcome_of(data)
        if oc == "trim":
            return {}
        prev_name, prev_data = self._basis_before(sid, oc, name)
        if oc == "decision":
            return self._decision_prefix(sid, data, prev_name, prev_data, name)
        prev_msgs = self._series_of(prev_data) if prev_data is not None else []
        cur_msgs = list(data.get("messages") or [])
        prev_ser = [self._msg_sig(m) for m in prev_msgs]
        # 决策记录投影由窗口 + 待发组成；尾部已含待发时不重复追加。
        tail = None
        if oc == "decision":
            inc = data.get("incoming_messages") or []
            if isinstance(inc, list) and inc:
                tail = list(inc)
        return self._prefix_info(sid, cur_msgs, tail, prev_name, prev_ser, name, oc)

    def _last_reply_ids(self, sid: str) -> set[str]:
        if sid not in self._reply_seen:
            # The first verified return after a reload may follow a silent reply.
            # Use IDs only: no archived rows are put back in the live window.
            _, prev = self._basis_before(sid, "reply", "", main_only=True)
            self._reply_seen[sid] = _seen_reply_ids(prev) if prev else set()
        return self._reply_seen[sid]

    def restore_return_split(self, sid: str, name: str, rec: dict) -> None:
        """Repair only the old detail projection. Never rewrite the stored request."""
        meta = rec.get("round_input") or {}
        messages = rec.get("messages") or []
        if (not isinstance(meta, dict) or meta.get("version") != 1 or meta.get("window_checked")
                or meta.get("kind") != "subagent_return" or meta.get("history_bound") != len(messages)
                or len(rec.get("incoming_messages") or []) != 1):
            return
        _, previous = self._basis_before(sid, "reply", name, main_only=True)
        if not previous or previous.get("sid") != sid:
            return
        bound = _return_bound(messages, _seen_reply_ids(previous))
        if bound == len(messages):
            return
        rec["round_input"] = dict(meta, history_bound=bound, window_checked=True)
        rec["history_messages"] = messages[:bound]
        for section in rec.get("sections") or []:
            if section.get("key") == "history":
                section["chars"] = sum(_msg_chars(m) for m in messages[:bound])
            elif section.get("key") == "incoming":
                section["chars"] = sum(_msg_chars(m) for m in messages[bound:] + rec["incoming_messages"])

    def _basis_before(self, sid: str, kind: str, name: str, *, main_only=False) -> tuple:
        """只看 name 之前的上一份同类记录；无可比基准返回 ("", None)。"""
        folder = self.dir / _safe_sid(sid)
        try:
            files = sorted(folder.glob("*.json"), reverse=True)
        except Exception:
            return ("", None)
        use_kind = "decision" if str(kind or "") == "decision" else "reply"
        seen_self = main_only and not name
        for f in files:
            if f.name == name:
                seen_self = True
                continue
            if not seen_self:
                continue  # 只看比这一份更早的，不借未来请求补基准。
            try:
                pd = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            o = _outcome_of(pd)
            if o == "trim" or (o == "decision") != (use_kind == "decision"):
                continue
            if main_only and (pd.get("sid") != sid or is_subagent_flow_record(pd)
                              or pd.get("trim_only") or pd.get("decision_only")
                              or (pd.get("failed") and not pd.get("late_bound"))):
                continue
            return (f.name, pd)
        return ("", None)

    @staticmethod
    def _common_prefix(prev: list, cur: list) -> int:
        """两条消息序列从头开始逐条相同到第几条（v4.10）。"""
        n = 0
        for a, b in zip(prev or [], cur or []):
            if a != b:
                break
            n += 1
        return n

    def _prefix_of(self, sid: str, kind: str, messages: list, tail: list = None,
                   record: dict = None, upper_name: str = "") -> dict:
        """写入 prefix-v2：只比上一份同类记录投影，无基准时显式返回零前缀。

        tail 是决策待发，未并进 messages 时按 _series_of 的口径补到尾部。
        """
        prev_name, prev_series = self._basis_of(sid, kind)
        if str(kind or "") == "decision":
            data = dict(record or {})
            data.update(outcome="decision", messages=list(messages or []),
                        incoming_messages=list(data.get("incoming_messages") or [])
                        if tail is None else list(tail))
            if upper_name:
                # A write may be out of order. Never use a future cached record.
                prev_name, prev_series = self._decision_basis_before(sid, upper_name)
            return self._decision_prefix(sid, data, prev_name, prev_series, upper_name)
        return self._prefix_info(sid, messages, tail, prev_name, prev_series, kind=kind)

    def _decision_basis_before(self, sid: str, name: str) -> tuple:
        """Decision writes also honor the strictly-earlier upper bound."""
        folder = self.dir / _safe_sid(sid)
        for path in sorted(folder.glob("*.json"), reverse=True):
            if path.name >= name:
                continue
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if _outcome_of(record) == "decision":
                return path.name, record
        return "", None

    def _decision_trim_between(self, sid: str, previous: str, upper: str = "") -> bool:
        if not previous:
            return False
        for path in (self.dir / _safe_sid(sid)).glob("*.json"):
            if path.name <= previous or (upper and path.name >= upper):
                continue
            try:
                if _outcome_of(json.loads(path.read_text(encoding="utf-8"))) == "trim":
                    return True
            except Exception:
                continue
        return False

    def _decision_prefix(self, sid: str, record: dict, previous_name: str,
                         previous: dict, upper_name: str = "") -> dict:
        """One decision-only comparison policy for writes, cache and read-only recalc."""
        series = self._series_of(record, "decision")
        previous_series = self._series_of(previous, "decision") if isinstance(previous, dict) else []
        if previous_name and isinstance(previous, dict):
            a, b, source, reasons = comparison_pair(previous, record, previous_series, series)
            comparable = source != "unknown"
        else:
            a = []
            b = valid_fingerprints(record, len(series))
            if b is not None:
                source, reasons = "base_chat_pre_dynamic", []
            else:
                estimated = legacy_record_estimate(record, series)
                b, reasons = estimated["hashes"], estimated["reasons"]
                source = "legacy_record_estimate" if estimated["comparable"] else "unknown"
            comparable = False
            reasons = list(reasons) + ["no_previous_same_kind"]
        info = self._prefix_info(sid, record.get("messages") or [],
                                 record.get("incoming_messages") or [], previous_name, a,
                                 upper_name, "decision", current_hashes=b,
                                 compare_source=source, evidence_reason=reasons,
                                 comparable_override=comparable)
        info["cache_prefix_base"] = len(previous_series)
        return info

    def _basis_of(self, sid: str, kind: str) -> tuple:
        """严格同类：decision → decision，reply → reply，不跨模型兜底。"""
        use_kind = "decision" if str(kind or "") == "decision" else "reply"
        return self._prev_series(sid, use_kind)

    def _prefix_info(self, sid: str, messages: list, tail: list,
                     prev_name: str, prev_series: list,
                     upper_name: str = "", kind: str = "reply",
                     current_hashes: list = None, compare_source: str = "",
                     evidence_reason: list = None, comparable_override=None) -> dict:
        """共用的记录投影分区估计，不表示上游真实 KV 缓存命中。

        prefix/series_* 针对补齐待发的完整序列；旧 input_len/tail_flags 仍只对应
        原 messages，兼容现有消费者，避免把外置 pending 再叠加一次。
        """
        cur_msgs = list(messages or [])
        if tail and not self._tail_equal(cur_msgs, tail):
            cur_msgs = cur_msgs + list(tail)
        cur = ([self._msg_sig(m) for m in cur_msgs]
               if current_hashes is None else current_hashes)
        comparable = bool(prev_name) if comparable_override is None else bool(comparable_override)
        if not comparable:
            prev_series = []
        prefix_len = self._common_prefix(prev_series, cur)
        # v4.26（用户 m22281）：不命中是不是裁切造成的，写进快照供页面说明。
        try:
            trim_btw = (self._decision_trim_between(sid, prev_name, upper_name)
                        if str(kind or "") == "decision"
                        else self._trim_between(sid, prev_name, upper_name))
        except Exception:
            trim_btw = False
        # 保留既有裁切失效契约：发生过裁切就不把重建投影视为可复用前缀。
        # trim_between 仅覆盖基准与本份之间，未来裁切不改变历史详情。
        if trim_btw and prefix_len:
            prefix_len = 0
        info = {
            "cache_partition": "prefix-v2",
            "cache_basis_kind": "decision" if str(kind or "") == "decision" else "reply",
            "cache_comparable": comparable,
            "cache_prefix_len": prefix_len,
            "cache_prefix_of": prev_name,
            "cache_prefix_base": len(prev_series),
            "cache_trim_between": trim_btw,
            "cache_series_len": len(cur_msgs),
            "cache_series_input_len": len(cur_msgs) - prefix_len,
        }
        if compare_source:
            info["cache_compare_source"] = compare_source
            info["cache_compare_evidence_reason"] = list(evidence_reason or [])
        # 分区只依赖连续前缀，不再以最后一条 bot 回复或注记位置猜测后缀起点。
        try:
            cold, fresh, flags = self._tail_split(prev_series, list(messages or []), prefix_len)
            info["cache_cold_len"] = cold
            info["cache_input_len"] = fresh
            info["cache_tail_flags"] = flags
        except Exception:
            # 记账出错不能拖累真实请求；仍保留上面的显式前缀分界与版本信息。
            pass
        return info

    @staticmethod
    def _assemble(
        static_text: str,
        messages: list,
        relocated_text: str,
        up_parts: list,
        tail: bool = False,
        up_seq: Optional[list] = None,
    ) -> list:
        """按真实发送顺序拼出「模型最终看到的那一条请求」。

        core/provider/llm_model.py 的 assemble_prompt 是这么组的：
          ① system = 静态段拼接（放在第 0 条）
          ② 历史 messages 原样接在后面
          ③ 最后一条 user = <system_reminder> 包住的动态段 + 本批消息（拼成同一条）
        这里如实还原，排错时看到的就是真正发出去的东西。

        tail=True 是插件自己挪过之后的形态：动态段被放到本批消息后面，
        这样上一轮正文在历史里的位置不变，前缀缓存能完整命中。
        """
        out: list[dict] = []
        if static_text:
            out.append({"role": "system", "content": static_text, "tag": "system"})
        for m in messages:
            if isinstance(m, dict):
                d = dict(m)
            else:
                d = {
                    "role": getattr(m, "role", ""),
                    "content": _plain_content(getattr(m, "content", "")),
                }
            d["tag"] = "history"
            out.append(d)
        incoming = "".join(text for _, text in up_parts)
        # up_seq 是 request.user_prompt 的真实顺序：正文、框架挪过来的动态段、
        # 插件拼在最下面的动态段都在里面。有它就照它拼——真实请求里「格式强化」
        # 本来就在 <system_reminder> 之后，不要再按「先正文再动态段」自己重排
        # （用户 m06046 图4：记录页把顺序搞反，看着像没注入到最下面）。
        seq_chunks = []
        for _nm, _t in (up_seq or []):
            if _nm == "dynamic_context_start":
                # 标记段的正文有时是空串（标记只挂在 name 上），这里补回标签，
                # 保证记录页看到的就是真正发出去的那段文本。
                seq_chunks.append(_t if str(_t).strip() else "<system_reminder>\n")
            elif _nm == "dynamic_context_end":
                seq_chunks.append(_t if str(_t).strip() else "</system_reminder>\n")
            else:
                seq_chunks.append(_t)
        seq_text = "".join(seq_chunks)
        body = ""
        if seq_text.strip():
            body = seq_text
        elif tail:
            # 动态段挪到了本轮消息之后
            body = incoming
            if relocated_text:
                body += "<system_reminder>\n" + relocated_text + "\n</system_reminder>\n"
        else:
            if relocated_text:
                body += "<system_reminder>\n" + relocated_text + "\n</system_reminder>\n"
            body += incoming
        if body.strip():
            out.append({"role": "user", "content": body, "tag": "incoming"})
        return out

    @staticmethod
    def _late_merge_text(content, text):
        """只回填 Prompt 提供的文字，不改动原生图片、编号和随图说明。"""
        if not isinstance(content, (list, tuple)):
            return text
        chunks = []
        for i, part in enumerate(content):
            if isinstance(part, ImageLabel):
                continue
            if isinstance(part, str):
                value = part
            elif isinstance(part, dict) and part.get("type") == "text":
                value = str(part.get("text") or "")
                # 窗口生成的 [图号, 图片, 说明] 不属于原始 Prompt。
                if i >= 2 and isinstance(content[i - 2], ImageLabel) and content[i - 2].note == value and value:
                    continue
            else:
                continue
            chunks.append((i, value))

        # 只更新 system 时仍会走到这里；原文一致就连分段也不改。
        if "".join(value for _, value in chunks) == text:
            return content
        out = list(content)
        # 按完整片段保留未变化的前缀、尾段。新增的后置提示放在图片之后。
        left, right = 0, len(chunks)
        start, end = 0, len(text)
        while left < right and text.startswith(chunks[left][1], start):
            start += len(chunks[left][1])
            left += 1
        if left == right:
            out.insert(len(out) if chunks else 0, {"type": "text", "text": text[start:]})
            return out
        while right > left + 1 and text.endswith(chunks[right - 1][1], start, end):
            right -= 1
            end -= len(chunks[right][1])
        first = chunks[left][0]
        for index, _ in reversed(chunks[left + 1:right]):
            del out[index]
        part = out[first]
        out[first] = text[start:end] if isinstance(part, str) else {**part, "text": text[start:end]}
        return out

    @staticmethod
    def _prepared_rows(record, mark):
        """Keep the exact sent batch, never re-append a suppressed anchor after its note."""
        if record.get("reply_projection") != "prepared_reply_forecast" or not isinstance(mark, dict):
            return None
        count, sent = mark.get("projection_count"), mark.get("sent_parts")
        original = record.get("assembled")
        if (not isinstance(original, list) or not isinstance(sent, list)
                or type(count) is not int or not 0 <= count <= len(original)):
            return None
        # The number of final rows can differ from the forecast (e.g. late memory).
        prefix = original[:len(original) - count]
        return prefix + [copy.deepcopy(_to_dict(m)) for m in sent]

    @staticmethod
    def _late_patch_rows(rows, system_text, incoming_text=None, native=False):
        """只替换 assembled 里的 system / incoming 正文，保留行标记与图片引用。

        incoming_text=None 表示这一轮 user 侧没有最终 request 可重建，只补 system；
        空串表示最终请求里已经没有 incoming 行，要把它删掉。
        """
        if not isinstance(rows, list):
            return rows
        out = list(rows)
        last_user = -1
        for i, row in enumerate(out):
            if isinstance(row, dict) and str(row.get("role") or "") == "user":
                last_user = i
        sys_done = False
        inc_done = False
        for i, row in enumerate(out):
            if not isinstance(row, dict):
                continue
            tag = str(row.get("tag") or "")
            role = str(row.get("role") or "")
            if not sys_done and (tag == "system" or role == "system"):
                row["content"] = (RequestLog._late_merge_text(row.get("content"), system_text)
                                  if native else system_text)
                sys_done = True
                continue
            if incoming_text is not None and not inc_done and (
                    tag == "incoming" or (i == last_user and role == "user")):
                row["content"] = (RequestLog._late_merge_text(row.get("content"), incoming_text)
                                  if native else incoming_text)
                inc_done = True
        if not sys_done and system_text:
            out.insert(0, {"role": "system", "content": system_text, "tag": "system"})
        if incoming_text is not None:
            if not inc_done and incoming_text:
                out.append({"role": "user", "content": incoming_text, "tag": "incoming"})
            elif not inc_done and not incoming_text:
                out = [r for r in out if not (
                    isinstance(r, dict) and (str(r.get("tag") or "") == "incoming"
                                             or str(r.get("role") or "") == "user"))]
        return out

    def stage(
        self,
        sid: str,
        request,
        trigger_reason: str = "",
        dynamic_position: str = "latest_user",
        memory_position: str = "system",
        window_total: int = 0,
        trigger_count: int = 0,
        count_threshold: int = 0,
        trigger_prob: float = 0.0,
        event_id: str = "",
        window_user: int | None = None,
        incoming_rows: Optional[list] = None,
        decision_passed: bool = False,
        notice_only: bool = False,
        skipped_rows: Optional[list] = None,
        round_origin=None,
        observation_root: str = "",
        return_window: bool = False,
    ) -> None:
        """ON_LLM_REQUEST 时暂存，等结算时补上 replied 再落盘。

        window_user 传 None 时才从 request.messages 里数（v3.24，用户 m45932）：
        那一份是框架历史，**不含本轮新进来的 user 消息**，柱子就会比快照少一截
        （实测柱子 55、快照 65）。调用方把窗口里当前用户条数传进来就对得上了。


        window_total 是「这一轮时窗口里到底有多少条」，跟实际发出去的
        messages 条数不是一回事：群聊冷启动那轮 messages 是空的，窗口却
        已经记下了本轮消息，只记 len(messages) 页面上就永远显示 0 条
        （用户 m25454 的截图）。

        `dynamic_position` / `memory_position` 取自框架 bot 配置：`latest_user` 时
        sessions / chat_env / time（以及 memory）会在组装阶段被挪到最后一条 user
        消息，**不进 system**。这里据此把「真正留在 system 的部分」与「会被挪走
        的部分」分开记，免得看记录的人误以为时间之类的动态段占着缓存前缀。
        """
        if not self.enabled or request is None:
            return
        try:
            messages = [copy.deepcopy(_to_dict(m)) for m in (getattr(request, "messages", None) or [])]
        except Exception:
            messages = []

        # v4.06（用户 m12879）：本轮消息在这一轮也进了窗口（判要回时先并进、再落
        # 决策注记），快照 ② 历史里就会把它们一起画出来，跟 ③ 重复、也看不出
        # 「本轮 user → 决策理由」这个结构。窗口尾部正好是本轮的 [user × N, 注记]，
        # 比对得上就从历史里切出去，单独记成 incoming_messages。
        round_rows = []
        for _r in (incoming_rows or []):
            try:
                _d = _to_dict(_r)
            except Exception:
                continue
            if isinstance(_d, dict) and str(_d.get("content") or "").strip():
                round_rows.append(copy.deepcopy(_d))
        # 展示兜底可能用去重后的纯文字 anchor 重建 round_rows；保留调用方给出的
        # 轮次身份，prepared 投影的本轮筛选不能反过来借展示候选认人。
        request_round_rows = round_rows
        hist_messages = messages
        raw_messages = messages
        cut = None
        if round_rows and len(messages) >= len(round_rows):
            k = len(round_rows)
            # v4.52：不再逐字比（窗口带完整日期、快照只有 [HH:MM]），改按 message_id 认人。
            # 逐条对齐尾部是不可靠的：窗口里顺序是「先并本轮 → 再落判定注记 →
            # 最后才是 bot 回复」，快照里却常常只有 [本轮, 注记]，两边差一条，
            # zip 一配就全错，切分永远失败（用户本轮：回复记录 ③ 里同一条 @
            # 出现两次）。改成从尾部往回找「连续 k 条与本轮完全相同」的那一段。
            for start in range(len(messages) - k, -1, -1):
                ok = True
                for i in range(k):
                    a = messages[start + i]
                    ca = a.get("content") if isinstance(a, dict) else getattr(a, "content", "")
                    cb = (round_rows[i] or {}).get("content") if isinstance(round_rows[i], dict) else getattr(round_rows[i], "content", "")
                    if not _same_row(ca, cb):
                        ok = False
                        break
                if ok:
                    cut = start
                    break
            if cut is not None:
                hist_messages = messages[:cut]
        # 连发图片合并（2026-12-19，任务 m47425）：回复这边的记录也按本轮真正发出去的
        # 请求合并（合并在 state/reply_media.py 的 _wire_request 里做），不然 ②③ 还是
        # 两条、跟「实际组装」对不上。只动记录行，窗口本体与实时窗仍是真实的两条；
        # 跟着「连发图片」开关走（开关关掉时 mark 里的 burst_merge 就是 False）。
        burst_merge = False
        try:
            _media_mark = getattr(request, "_mdp_prepared_reply_media", None)
            burst_merge = bool(isinstance(_media_mark, dict) and _media_mark.get("burst_merge"))
        except Exception:
            burst_merge = False
        if burst_merge:
            try:
                from ..window.burst_images import merge_image_bursts as _merge_bursts
                _merged, _mapping, _members = _merge_bursts(messages)
                if _members:
                    messages = _merged
                    if cut is None:
                        # 分不出历史/本轮时，本轮行单独按同一套合并，形状保持一致
                        if round_rows:
                            round_rows, _, _ = _merge_bursts(round_rows)
                            request_round_rows = round_rows
                    else:
                        cut = _mapping[cut] if cut < len(_mapping) else len(_merged)
                        hist_messages = messages[:cut]
                        round_rows = messages[cut:]
                        request_round_rows = round_rows
            except Exception:
                logger.exception("[multi-decision] 回复记录连发合并失败（照旧逐条记）")
        # 用户 m14877：窗口尾部常常是「[本轮 user…] + [决策注记]」或者「[决策注记] + [本轮 user…]」，
        # 注记是给这一轮看的，不该画在 ②（历史）的最后一条 —— 那是上一轮的位置。
        # 从历史尾部把连续的注记摘出来，等组装时插到 ③（本轮）开头，跟原文一致。
        tail_notes = []
        while hist_messages:
            _last = hist_messages[-1]
            _ln = str((_last.get("name") if isinstance(_last, dict) else "") or "")
            if _ln in ("对当前聊天消息的决策建议", "对以上聊天记录的决策建议"):
                tail_notes.insert(0, hist_messages[-1])
                hist_messages = hist_messages[:-1]
                continue
            break
        tail_split = hist_messages is not messages
        names = []
        static_names: list[str] = []
        relocated_names: list[str] = []
        static_parts: list[str] = []
        relocated_parts: list[str] = []
        system_text = ""
        system_errors = []
        try:
            raw_list = list(getattr(request, "system_prompt", None) or [])
        except Exception:
            raw_list = []
        parts = []
        sys_parts: list[dict] = []
        for idx, p in enumerate(raw_list):
            try:
                nm = getattr(p, "name", "") or ""
            except Exception as exc:
                nm = "?"
                system_errors.append(f"{idx}:name {type(exc).__name__}: {exc}")
            names.append(nm)
            try:
                to_string = getattr(p, "to_string", None)
                text = to_string() if callable(to_string) else str(p)
                parts.append(text)
                moved = _relocated(nm, dynamic_position, memory_position)
                sys_parts.append({"name": nm, "chars": len(text), "relocated": moved})
                if moved:
                    relocated_names.append(nm)
                    relocated_parts.append(text)
                else:
                    static_names.append(nm)
                    static_parts.append(text)
            except Exception as exc:
                tpl = ""
                try:
                    tpl = str(getattr(p, "content", "") or "")[:3000]
                except Exception:
                    tpl = ""
                system_errors.append(
                    f"{idx}:{nm} {type(exc).__name__}: {exc} | tpl={tpl!r}"
                )
                parts.append("")
                moved = _relocated(nm, dynamic_position, memory_position)
                sys_parts.append({"name": nm, "chars": 0, "relocated": moved})
                if moved:
                    relocated_names.append(nm)
                else:
                    static_names.append(nm)
        system_text = "".join(parts)
        user_prompt = ""
        up_parts: list[tuple[str, str]] = []
        up_dynamic: list[tuple[str, str]] = []
        # 用户 m06046 图4：request.user_prompt 里各段的顺序就是框架拼最后一条 user 的真实
        # 顺序（正文 → <system_reminder> 包住的动态段 → 插件拼在最下面的动态段）。
        # 整条序列记下来，展示时按它拼，不再自己猜谁该在前。
        up_seq: list[tuple[str, str]] = []
        try:
            for p in getattr(request, "user_prompt", None) or []:
                to_string = getattr(p, "to_string", None)
                text = to_string() if callable(to_string) else str(p)
                nm = getattr(p, "name", "") or ""
                up_seq.append((nm, text))
                if (nm in TAIL_MARK_NAMES or nm in DYNAMIC_PROMPT_NAMES
                        or nm == MEMORY_PROMPT_NAME or nm == DYNAMIC_TAIL_NAME):
                    # 插件把动态段挪到了本轮消息之后（dynamic_to_tail），
                    # 这几段得算「动态段」，不能混进「本轮消息」里。
                    up_dynamic.append((nm, text))
                else:
                    up_parts.append((nm, text))
                    # user_prompt 只记「本轮消息」本身；动态段单独记在 system_relocated，
                    # 否则前端两块会把同一段文字画两遍。
                    user_prompt += text
        except Exception:
            user_prompt = ""
        static_text = "".join(static_parts)
        # 用户 m06428 图5：回复轮这边 _round_rows 有时取不到（窗口尾部那条已被打散 / 合并），
        # incoming_rows 就成了空，记录里没有 incoming_messages；前端只能先用 user_prompt_parts
        # 画一遍本轮，又按 cache_tail_flags 从历史尾部搬一遍 → 同一条 @ 出现两次。
        # 这里用 request.user_prompt 里「本轮消息」那几段兜底重建，并在尾部比对成功时
        # 把本轮从历史里切出去（跟上面 incoming_rows 那条路一个结果）。
        if not tail_split:
            cand = [{"role": "user", "content": t} for nm, t in up_parts
                    if nm == "message" and str(t or "").strip()
                    and not (round_origin == "subagent_return" and is_handoff_note_text(t))]
            if cand:
                round_rows = cand
                hist_messages = messages
                # 文本会被框架改写过（@昵称 → [At 123(nickname: …)]、图片 → [图片]），
                # 逐字比对认不出同一条，所以先认 message_id：本轮那几条的 id 在历史尾部
                # 都找得到，就从最靠前的那个位置切下去（连后面插件写的判定注记一起切）。
                want: list[str] = []
                for _c in cand:
                    for _wid in re.findall(r"message_id:\s*(-?\d+)", str(_c.get("content") or "")):
                        if _wid not in want:
                            want.append(_wid)
                cut = None
                if want:
                    found: dict[str, int] = {}
                    _idx = len(messages) - 1
                    while _idx >= 0 and len(found) < len(want):
                        _cur = messages[_idx]
                        _body = str((_cur.get("content") if isinstance(_cur, dict)
                                     else getattr(_cur, "content", "")) or "")
                        for _wid in want:
                            if _wid not in found and ("message_id: %s" % _wid) in _body:
                                found[_wid] = _idx
                        _idx -= 1
                    if len(found) == len(want):
                        cut = min(found.values())
                if cut is None:
                    k = len(cand)
                    if len(messages) >= k:
                        same = True
                        for i in range(k):
                            got = messages[len(messages) - k + i]
                            body = got.get("content") if isinstance(got, dict) else getattr(got, "content", "")
                            if not _same_row(body, cand[i]["content"]):
                                same = False
                                break
                        if same:
                            cut = len(messages) - k
                if cut is not None:
                    hist_messages = messages[:cut]
                # Native input can be external to the history, including unnumbered private messages.
                tail_split = True
        confirmed = _confirmed_round_input(
            round_origin, messages, request_round_rows, up_parts,
            return_seen=self._last_reply_ids(sid) if return_window else None)
        if confirmed is not None:
            round_input, round_rows = confirmed
            hist_messages = messages[:round_input["history_bound"]]
            tail_split = True
        tail_dynamic = bool(up_dynamic)
        # 挪过来的动态段：标签（<system_reminder>）不算内容，正文补进动态段统计
        tail_body = [(nm, t) for nm, t in up_dynamic if nm not in TAIL_MARK_NAMES]
        for nm, text in tail_body:
            if nm not in relocated_names:
                relocated_names.append(nm)
            sys_parts.append({"name": nm, "chars": len(text), "relocated": True})
        # 用户 m06428 图1：顺序照真实请求来——插件拼的动态段（强化格式）在前，
        # 框架搬到末尾的记忆 / 时间在后，最后一条才是系统动态段。
        # 用户 m07111 图2：各段以前是空串相接，「…群里不会出现任何东西。## 核心记忆（Core Memory）」
        # 糊在同一行，前端认不出那是标题，看着像记忆被粘在规则句尾；只有标题没有正文的段
        # （那次会话确实没记忆）也挤成一团。改成段与段之间空一行，空段直接不占位。
        relocated_text = _join_reloc_blocks(
            [t for _, t in tail_body] + list(relocated_parts))
        incoming_chars = (sum(_msg_chars(r) for r in round_rows) if tail_split
                          else sum(len(t) for _, t in up_parts))
        if confirmed is not None:
            incoming_chars += sum(_msg_chars(r) for r in messages[round_input["history_bound"]:])
        history_chars = 0
        for m in hist_messages:
            try:
                history_chars += _msg_chars(m)
            except Exception:
                pass
        # prefix-v2 只比上一份回复记录投影，从首条连续一致到哪里就在哪里分区。
        # 这是展示分界估计，不替代 provider 返回的 cached_tokens。
        prefix_info = self._prefix_of(sid, "reply", messages)
        sections = [
            {"key": "system", "label": "系统提示词", "chars": len(static_text)},
            {"key": "history", "label": "历史消息", "chars": history_chars},
            {"key": "incoming", "label": "本轮消息", "chars": incoming_chars},
            {"key": "relocated", "label": "动态段（时间/会话/记忆）", "chars": len(relocated_text)},
        ]
        # ②/③ 的展示切分不改变发送集合：本轮可能已经以带图消息留在
        # request.messages，user_prompt 去重后只剩文字 anchor。用 hist_messages
        # 装配会把本轮真实图片删掉；完整 prepared messages 才是请求基底。
        assembled = self._assemble(
            static_text, messages, relocated_text, up_parts, tail_dynamic, up_seq
        )
        # The retained-round adapter keeps canonical user -> note in history and
        # suppresses only duplicate Prompt bodies at the provider boundary. Forecast
        # that narrow, already-staged branch without rewriting old records or anchors.
        retained_ready = getattr(request, "_mdp_retained_ready", None)
        if isinstance(retained_ready, dict) and retained_ready.get("ids"):
            from ..window.buffer import ids_of
            retained_ids = set(retained_ready["ids"])
            forecast_seq = []
            for prompt in getattr(request, "user_prompt", None) or []:
                nm = getattr(prompt, "name", "") or ""
                text = prompt.to_string()
                original = getattr(prompt, "content", "")
                mids = ids_of([{"role": "user", "content": original}]) if nm == "message" else set()
                if mids and mids <= retained_ids:
                    if not isinstance(original, str) or not text.startswith(original):
                        raise ValueError("retained forecast prompt changed after staging")
                    text = text[len(original):]
                forecast_seq.append((nm, text))
            assembled = self._assemble(static_text, messages, relocated_text, [],
                                       tail_dynamic, forecast_seq)
        # Adapter 与 provider 共用的完整预测，含 system/历史/本轮/动态段；
        # [] 也表示明确接管（零图片/零消息），只有 None/缺失才回退原生预测。
        reply_projection = getattr(request, "_mdp_reply_projection", None)
        has_prepared_projection = isinstance(reply_projection, list)
        if has_prepared_projection:
            assembled = [copy.deepcopy(_to_dict(m)) for m in reply_projection]
        # 这一轮真正发出去的东西有多大（文本 JSON 的 UTF-8 字节数）。
        # 页面原来只有 token 和字符数，用户想直接看到体积（用户 m32956 图7）。
        # 注意：图片在发送前才被框架换成 base64，这里算的是文本部分。
        try:
            payload_bytes = len(
                json.dumps(
                    [{"role": a.get("role"), "content": a.get("content")} for a in assembled],
                    ensure_ascii=False,
                ).encode("utf-8")
            )
        except Exception:
            payload_bytes = 0
        # This is a forecast of the host's later native injection, not a wire capture.
        from ..window.split import with_owned_images
        from ..window.buffer import ids_of
        media_by_id = getattr(request, "_mdp_incoming_media", None) or {}
        media_sid = str(getattr(request, "_mdp_media_raw_sid", "") or "")
        # 用户 m08158：快照里的行只有 role/content，窗口里的 media / decnote 全丢，
        # 页面就看不出这次决策注记、也画不出刚发的图。落盘前补一次。
        prepared_refs = _prepared_refs_by_mid(assembled)
        try:
            _decorate_rows(messages, media_by_id, prepared_refs)
            _decorate_rows(round_rows, media_by_id, prepared_refs)
        except Exception:
            logger.debug("[multi-decision] 快照行补标记失败", exc_info=True)
        native_projection = []
        incoming_with_native = []
        assembled_with_native = copy.deepcopy(assembled)
        if has_prepared_projection:
            # 只引用已准备的发送集合，不按缓存映射回填原图：限额为零时也不能补图。
            def direct_ids(rows):
                out = set()
                for row in rows:
                    if row.get("role") != "user":
                        continue
                    content = row.get("content")
                    text = content if isinstance(content, str) else "\n".join(
                        str(p.get("text") or "") for p in (content or []) if isinstance(p, dict))
                    # 引用正文里的 message_id 不能把历史行归成本轮；只认行首消息头。
                    out.update(re.findall(
                        r"(?m)^[ \t]*(?:\[[^\]\r\n]{1,100}\][ \t]*)?"
                        r"\[message_id:[ \t]*([^\]\r\n]{1,200})\]", text))
                return {mid.strip() for mid in out}

            current_ids = direct_ids(request_round_rows) or direct_ids([
                {"role": "user", "content": text} for nm, text in up_parts if nm == "message"])
            incoming_with_native = [copy.deepcopy(item) for item in assembled
                                    if item.get("role") == "user" and direct_ids([item]) & current_ids]
        else:
            refs = []
            for nm, text in up_parts:
                if nm != "message":
                    continue
                owned = [r for mid in ids_of([{"role": "user", "content": text}])
                         for r in media_by_id.get(mid, [])]
                content = with_owned_images(text, owned, media_sid)
                incoming_with_native.append({"role": "user", "content": content, "name": nm})
                if isinstance(content, list):
                    typed = [p for p in content if isinstance(p, dict) and p.get("type") == "kira_image_ref"]
                    if typed:
                        native_projection.append({"text": text, "refs": typed})
                        refs.extend(typed)
            # 原生路径最后一条 user 可能混有动态段/多个正文；整条保留后按所有权
            # 放回引用，而不是仅在正文恰好等于一个 Prompt 时才把图片计入。
            if refs:
                for item in assembled_with_native:
                    if item.get("tag") == "incoming" and item.get("role") == "user":
                        content = item.get("content")
                        parts = list(content) if isinstance(content, (list, tuple)) else [
                            {"type": "text", "text": str(content or "")}]
                        have = {p.get("path") for p in parts if isinstance(p, dict)}
                        # refs 已逐 Prompt 验证所有权；合并后的动态正文可能没有换行，
                        # 不能再当作单条消息重验而丢掉后续 Prompt 的图片。
                        for ref in refs:
                            if ref.get("path") not in have:
                                parts.append(copy.deepcopy(ref))
                                have.add(ref.get("path"))
                        item["content"] = parts
        has_native_context = has_prepared_projection or hasattr(request, "_mdp_incoming_media")
        metrics = payload_metrics({"assembled_with_native": assembled_with_native} if has_native_context
                                  else {"assembled": assembled})
        metrics["payload_estimate_source"] = (
            "request_time_prepared_reply_projection_reference_files" if has_prepared_projection else
            "request_time_native_projection_reference_files" if has_native_context else
            "request_time_reference_files")
        # Identity is captured at request time, never borrowed from a later final.
        now = time.time()
        for key, pending in list(self._pending.items()):
            if now - pending.get("ts", now) > 900:
                self._pending.pop(key, None)
        # 用户 m24756：待补渲染的 Prompt 对象也按同样的时限清掉，别一直攥着。
        for key, late in list(self._late.items()):
            if now - late.get("ts", now) > 900:
                self._late.pop(key, None)
        # Re-staging the same event during a retry must not erase prior client calls.
        previous = self._pending.get((sid, str(event_id))) if event_id else None
        record = {
            "ts": now,
            "sid": sid,
            "event_id": str(event_id or ""),
            "trim_source": "reply",
            "tool_definition_calls": (previous or {}).get("tool_definition_calls", []),
            "trim_status": ("missing" if getattr(request, "_mdp_trim_request", False)
                            and getattr(request, "_mdp_reply_trim_injected", False) else "not_requested"),
            **({"observation_root": observation_root} if observation_root and observation_root != event_id else {}),
            "trigger_reason": trigger_reason,
            # v4.11（用户 m17596 第 6 条）：这一轮是先过进阶决策、判定要回才发的。
            # 触发列就写「决策触发」，原来的触发原因降成副标。
            "decision_passed": bool(decision_passed),
            # 用户 m17492 图5/图6：这一轮是别的插件的通知事件触发的，不是聊天请求。
            "notice_only": bool(notice_only),
            "trigger_count": int(trigger_count or 0),
            "count_threshold": int(count_threshold or 0),
            # 用户 m15045：概率/曲线模式触发时，把当时掷到的那一档概率一起存，
            # 列表里就不用拿「条数/阈值」硬套概率模式了。
            "trigger_prob": float(trigger_prob or 0.0),
            "messages": messages,
            # 用户 m32048 第 1 条：这一轮被挡在上下文之外的消息（虚线卡）也要落进快照，
            # 事后翻记录还能看到「这条收到了但没给模型看」。at 在读取时按锚点算。
            "skipped": [dict(r) for r in (skipped_rows or []) if isinstance(r, dict)],
            "system_prompt_names": names,
            "system_prompt_count": len(names),
            "system_prompt_errors": system_errors,
            "system_prompt": system_text,
            "system_static": "".join(static_parts),
            "system_static_names": static_names,
            # 动态段可能仍在 system 里（head），也可能已被挪到本轮消息之后（tail），两者都要算
            "system_relocated": relocated_text,
            "system_relocated_names": relocated_names,
            "prompt_positions": {
                "dynamic": dynamic_position,
                "memory": memory_position,
                # head = 框架默认（动态段在本轮消息前面）；tail = 插件挪到了后面
                "actual": "tail" if tail_dynamic else "head",
            },
            "user_prompt": user_prompt,
            # 拆好的本轮消息（一条一个 Prompt）。user_prompt 是为了兼容老页面
            # 拼起来的整串，其实每条早就分开发给模型了；页面按这个逐条画，
            # 才不会把三十条群消息显示成一大坨（用户 m24807）。
            "user_prompt_parts": [{"name": nm, "text": text} for nm, text in up_parts],
            # 窗口这几项统计仍按合并前的行数算：窗口本体没合并，柱子和「窗口」列
            # 不该因为请求里合并了两条就连条数都变。
            "window_size": len(raw_messages),
            # 窗口真实条数（含本轮刚记进去的那条），页面上「窗口」列用这个
            "window_total": int(window_total or 0),
            # 真实消息条数：一条 user 里可能装着十几条群消息（框架把一批拼成一条）
            "window_counted": _count_messages(raw_messages),
            # 只数用户侧（role=user）：走势图柱子悬浮报的是「群里说了多少条」，
            # bot 自己的回复不占窗口位数（用户 m42220）。快照标题仍用含 bot 的 counted。
            # v3.24：标一下这个数是「窗口里当场数的」，老记录没有这个键，
            # 读的时候要补上本轮输入（见 list_rounds 里的兜底）。
            "window_user_src": "window" if window_user is not None else "history",
            "window_user": (
                int(window_user)
                if window_user is not None
                else _count_messages(
                    [
                        m
                        for m in raw_messages
                        if str(
                            (m.get("role") if isinstance(m, dict) else getattr(m, "role", "")) or ""
                        )
                        == "user"
                    ]
                )
            ),
            # 用户 m19791：不含摘要的真实用户条数，走势柱与快照标题都按它站高。
            "window_user_chat": _count_chat_user_rows(raw_messages),
            "assembled": assembled,
            **({"reply_projection": "prepared_reply_forecast"} if has_prepared_projection else
               {"reply_projection": "retained_round_forecast"} if retained_ready else {}),
            **({"assembled_with_native": assembled_with_native,
                "native_projection": native_projection,
                "incoming_with_native": incoming_with_native,
                "metric_stage": ("prepared_reply_projection" if has_prepared_projection
                                 else "native_projection")} if has_native_context else {}),
            **({"incoming_messages": round_rows,
                "history_messages": hist_messages} if tail_split else {}),
            **({"round_input": round_input} if confirmed is not None else {}),
            **prefix_info,
            "sections": sections,
            "total_chars": sum(s["chars"] for s in sections),
            "payload_bytes": payload_bytes,  # Legacy JSON/reference byte count.
            **metrics,
            "system_parts": sys_parts,
        }
        try:
            from ..window.observations import capture
            capture(record, request, up_seq, set(TAIL_MARK_NAMES) | set(DYNAMIC_PROMPT_NAMES)
                    | {MEMORY_PROMPT_NAME, DYNAMIC_TAIL_NAME})
        except Exception:
            logger.warning("[multi-decision] 未能保存本轮注入位置", exc_info=True)
        self._pending[(sid, str(event_id or ""))] = record
        # 用户 m18435 第 1 条：同时落一份在飞记录，热重载后 flush 能捞回来。
        self._save_inflight(sid, event_id, record)
        # 用户 m24756：把这一轮的 system Prompt 对象留到响应时再渲染一遍。
        # 框架在钩子之后才往 format 段填 message_types / root_tags，而
        # Prompt.to_string() 不缓存，所以晚一点再渲染就能拿到最终文本。
        try:
            self._late[(sid, str(event_id or ""))] = {
                "ts": now,
                # 用户 m04433：响应时要按最终 request 重建 user 段，不能只留 system 的 Prompt 列表。
                "request": request,
                "media": getattr(request, "_mdp_prepared_reply_media", None),
                "prompts": list(raw_list),
                "dynamic_position": dynamic_position,
                "memory_position": memory_position,
                "tail_body": [[nm, t] for nm, t in tail_body],
            }
        except Exception:
            logger.exception("[multi-decision] 记录待补渲染的提示词失败（不影响本轮请求）")

    # ------------------------------------------------------------------ 落盘

    def note_tool_definitions(self, sid: str, event_id: str, tools) -> None:
        """Attach to this exact request, never to a newer reply in the same chat."""
        record = self._pending.get((sid, str(event_id or "")))
        if record is not None:
            append_call(record.setdefault("tool_definition_calls", []), tools)
            self._save_inflight(sid, event_id, record)

    def note_reply_trim(self, sid: str, event_id: str, status: str) -> None:
        """Only update the staged request that actually carried the task."""
        record = self._pending.get((sid, event_id))
        if (record and record.get("trim_source") == "reply"
                and record.get("trim_status") != "not_requested"):
            record["trim_status"] = status

    def flush(
        self,
        sid: str,
        replied: bool = False,
        reply_bubbles: int = 0,
        event_id: str = "",
        extra: Optional[dict] = None,
    ) -> Optional[str]:
        key = (sid, str(event_id or ""))
        # Compatibility for callers that staged without an event id. Never
        # consume another explicitly identified request when a final is late.
        if key not in self._pending and (sid, "") in self._pending:
            key = (sid, "")
        if not self.enabled:
            self._pending.pop(key, None)
            return None
        # H03：先写成功再出队。写失败时记录留在内存里，下次还能重试，不会静默丢。
        record = self._pending.get(key)
        if record is None:
            # 用户 2026-10-27 的约定：带事件号的那一轮只能用它自己的号结算。
            # 内存里还有这个会话的轮次时，无号 final 分不清是哪一轮，直接拒绝；
            # 只有热重载把 _pending 清空后，才按「只剩一份」兜底捞回。
            if not event_id and any(k[0] == sid for k in self._pending):
                return None
            # 用户 m18435 第 1 条：插件热重载会清空 _pending，但这一轮的 final
            # 还会送到新实例。从在飞记录兜底捞回来，照样落一份完整快照。
            record = self._load_inflight(sid, event_id)
            if record is None:
                return None
            record["recovered"] = True
            if not event_id:
                event_id = str(record.get("event_id") or "")
        record["replied"] = bool(replied)
        record["reply_bubbles"] = int(reply_bubbles)
        record["event_id"] = event_id
        record["failed"] = False
        record["outcome"] = "replied" if replied else "no_reply"
        record["error"] = ""
        if extra:
            record.update(extra)
        # 用户 2026-11-07：回复快照要带这一轮实际用的模型与渠道，前端按这两个
        # 名字读。调用方（引擎）用 extra 传进来；没传或传空就补空串，保证新快照
        # 一定有这两个键。老快照没有它们，前端显示「—」，后端不做迁移。
        record.setdefault("reply_model", "")
        # 用户 m00375 第 8 条：回复记录要的是 API 渠道（供应商实例名），不是 IM 平台。
        # reply_channel 仍留着（QQ / webchat），前端挪到 title 里当补充说明。
        record.setdefault("reply_provider", "")
        record.setdefault("reply_channel", "")
        # 用户 m06215：这一轮回复实际带的思考等级（空串 = 跟随模型自己的设置）。
        record.setdefault("reply_effort", "")
        # v4.85（用户 m10425 第 8 条）：回复记录表要显示这一轮真正发出去的正文。
        # 引擎从 final_result 的 raw_output 里抽好传进来；没传（出错轮、看门狗
        # 结算）就补空串，前端按「—」显示。
        record.setdefault("reply_text", "")
        saved = self._save_round(sid, record, ledger=True)
        if saved:
            self._pending.pop(key, None)
            self._drop_inflight(sid, event_id or record.get("event_id"))
        return saved

    def mark_delivery_failed(
        self,
        sid: str,
        error: str,
        extra: Optional[dict] = None,
        window: float = 900.0,
    ) -> Optional[str]:
        """把这一轮已经落盘的决策快照补成「失败」（用户 m00954）。

        决策快照是在投递之前写的，那一份记不到后面的投递失败：2026-11-03
        20:14:55 那轮记录里 failed=false、error 空、outcome=decision，看着像
        「正常但没回」。这里只补 failed / error / delivery_failed 三个字段，
        outcome 保持 decision（这份快照本身确实是决策轮的），统计口径那边
        failed 是显式标记，会照常算进失败。
        """
        sid = str(sid or "")
        folder = self.dir / _safe_sid(sid)
        if not folder.is_dir():
            return None
        try:
            # v4.88：文件名就是毫秒时间戳，按名字倒序即按时间倒序；
            # 以前按 p.stat().st_mtime 排，474 份快照光 stat 就要 1 秒。
            files = sorted(folder.glob("*.json"), reverse=True)
        except Exception:
            return None
        now = time.time()
        for path in files[:8]:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            if _outcome_of(data) != "decision" or data.get("delivery_failed"):
                continue
            try:
                ts = float(data.get("ts") or 0.0)
            except Exception:
                ts = 0.0
            if window and now - ts > window:
                continue
            data["failed"] = True
            data["error"] = str(error or "投递失败")
            data["delivery_failed"] = 1
            data["delivery_failed_at"] = now
            if extra:
                data.update(extra)
            try:
                _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))
            except Exception:
                logger.exception("[multi-decision] 回填投递失败字段写盘失败")
                return None
            return path.name
        return None

    def late_render(self, sid: str, event_id: str = "") -> bool:
        """模型回话时按最终 request 重建快照的提示词部分。

        用户 m24756：快照是在 ON_LLM_REQUEST 那一刻 to_string() 定格的，而框架在
        钩子之后才往 format 段塞 message_types / root_tags。Prompt 的 to_string()
        不缓存，所以只要还握着同一批对象，晚一点再渲染就能拿到模型真正看到的那份
        文本。

        用户 m04433：排在咱们后面跑的插件（Alife 2.22.25 重装后）会把记忆追加到
        request.user_prompt，钩子那一刻 stage() 已经拍完，原来的 late_render 只补
        system，user 侧就永远缺这一段。这里改成响应时用同一个 request 重新取
        system_prompt / user_prompt，system 与 user 一起重算；record 里的 messages、
        usage、trace、窗口等字段原样保留，不重跑 stage 的缓存前缀记账。
        """
        key = (str(sid or ""), str(event_id or ""))
        late = self._late.pop(key, None)
        if late is None or not self.enabled:
            return False
        record = self._pending.get(key)
        if not isinstance(record, dict):
            return False
        req = late.get("request")
        dynamic_position = str(late.get("dynamic_position") or "latest_user")
        memory_position = str(late.get("memory_position") or "system")
        static_names: list[str] = []
        relocated_names: list[str] = []
        static_parts: list[str] = []
        relocated_parts: list[str] = []
        sys_parts: list[dict] = []
        errors: list[str] = []
        parts: list[str] = []
        names: list[str] = []
        raw_prompts = list(getattr(req, "system_prompt", None) or late.get("prompts") or [])
        for idx, p in enumerate(raw_prompts):
            try:
                nm = getattr(p, "name", "") or ""
            except Exception:
                nm = "?"
            names.append(nm)
            try:
                to_string = getattr(p, "to_string", None)
                text = to_string() if callable(to_string) else str(p)
            except Exception as exc:
                errors.append(f"{idx}:{nm} {type(exc).__name__}: {exc}")
                text = ""
            parts.append(text)
            moved = _relocated(nm, dynamic_position, memory_position)
            sys_parts.append({"name": nm, "chars": len(text), "relocated": moved})
            if moved:
                relocated_names.append(nm)
                relocated_parts.append(text)
            else:
                static_names.append(nm)
                static_parts.append(text)

        user_ready = req is not None
        up_parts: list[tuple[str, str]] = []
        up_dynamic: list[tuple[str, str]] = []
        up_seq: list[tuple[str, str]] = []
        user_prompt = ""
        if user_ready:
            try:
                for p in getattr(req, "user_prompt", None) or []:
                    to_string = getattr(p, "to_string", None)
                    text = to_string() if callable(to_string) else str(p)
                    nm = getattr(p, "name", "") or ""
                    up_seq.append((nm, text))
                    if (nm in TAIL_MARK_NAMES or nm in DYNAMIC_PROMPT_NAMES
                            or nm == MEMORY_PROMPT_NAME or nm == DYNAMIC_TAIL_NAME):
                        up_dynamic.append((nm, text))
                    else:
                        up_parts.append((nm, text))
                        user_prompt += text
            except Exception:
                user_ready = False
                up_parts, up_dynamic, up_seq, user_prompt = [], [], [], ""
        if user_ready:
            tail_body = [(nm, t) for nm, t in up_dynamic if nm not in TAIL_MARK_NAMES]
        else:
            tail_body = [(str(nm), str(t)) for nm, t in (late.get("tail_body") or [])]

        for nm, text in tail_body:
            if nm not in relocated_names:
                relocated_names.append(nm)
            sys_parts.append({"name": nm, "chars": len(text), "relocated": True})
        system_text = "".join(parts)
        static_text = "".join(static_parts)
        relocated_text = _join_reloc_blocks([t for _, t in tail_body] + relocated_parts)
        old_system = str(record.get("system_prompt") or "")
        old_user = str(record.get("user_prompt") or "")
        new_user = user_prompt if user_ready else old_user
        # A response is proof of delivery even when prompt text did not change.
        self._reply_seen[sid] = _seen_reply_ids(record)
        if (system_text == old_system and new_user == old_user
                and relocated_text == record.get("system_relocated", "")
                and not (user_ready and isinstance(late.get("media"), dict)
                         and late["media"].get("sent_parts") is not None)):
            return False

        record["system_prompt"] = system_text
        record["system_prompt_names"] = names
        record["system_prompt_count"] = len(names)
        record["system_prompt_errors"] = errors
        record["system_static"] = static_text
        record["system_static_names"] = static_names
        record["system_relocated"] = relocated_text
        record["system_relocated_names"] = relocated_names
        record["system_parts"] = sys_parts
        if user_ready:
            record["user_prompt"] = user_prompt
            record["user_prompt_parts"] = [{"name": nm, "text": text} for nm, text in up_parts]
            pos = record.get("prompt_positions")
            if isinstance(pos, dict):
                pos["actual"] = "tail" if up_dynamic else "head"

        incoming_text = None
        sent = self._prepared_rows(record, late.get("media"))
        if sent is not None:
            # Keep the raw prompt parts above separate from the projected model input.
            record["assembled"] = self._late_patch_rows(sent, system_text)
            if isinstance(record.get("assembled_with_native"), list):
                record["assembled_with_native"] = copy.deepcopy(record["assembled"])
        elif user_ready:
            new_assembled = self._assemble(
                static_text, record.get("messages") or [], relocated_text,
                up_parts, bool(up_dynamic), up_seq)
            incoming_text = ""
            for row in new_assembled:
                if isinstance(row, dict) and str(row.get("tag") or "") == "incoming":
                    incoming_text = str(row.get("content") or "")
                    break
            if isinstance(record.get("assembled"), list):
                record["assembled"] = self._late_patch_rows(
                    record["assembled"], system_text, incoming_text, False)
            else:
                record["assembled"] = new_assembled
            if isinstance(record.get("assembled_with_native"), list):
                record["assembled_with_native"] = self._late_patch_rows(
                    record["assembled_with_native"], system_text, incoming_text, True)
        else:
            if isinstance(record.get("assembled"), list):
                record["assembled"] = self._late_patch_rows(
                    record["assembled"], system_text, None, False)
            if isinstance(record.get("assembled_with_native"), list):
                record["assembled_with_native"] = self._late_patch_rows(
                    record["assembled_with_native"], system_text, None, True)

        sections = record.get("sections")
        if isinstance(sections, list):
            incoming_chars = None
            if user_ready:
                incoming_msgs = record.get("incoming_messages")
                if isinstance(incoming_msgs, list) and record.get("history_messages") is not None:
                    incoming_chars = sum(_msg_chars(r) for r in incoming_msgs)
                    provenance = record.get("round_input")
                    if isinstance(provenance, dict) and provenance.get("version") == 1:
                        incoming_chars += sum(_msg_chars(r) for r in record["messages"][provenance["history_bound"]:])
                else:
                    incoming_chars = sum(len(t) for _, t in up_parts)
            for sec in sections:
                if not isinstance(sec, dict):
                    continue
                if sec.get("key") == "system":
                    sec["chars"] = len(static_text)
                elif sec.get("key") == "relocated":
                    sec["chars"] = len(relocated_text)
                elif sec.get("key") == "incoming" and incoming_chars is not None:
                    sec["chars"] = incoming_chars
            record["total_chars"] = sum(
                int(s.get("chars") or 0) for s in sections if isinstance(s, dict))

        if user_ready:
            try:
                from ..window.observations import capture
                capture(record, req, up_seq, set(TAIL_MARK_NAMES) | set(DYNAMIC_PROMPT_NAMES)
                        | {MEMORY_PROMPT_NAME, DYNAMIC_TAIL_NAME})
            except Exception:
                logger.warning("[multi-decision] 未能保存本轮注入位置", exc_info=True)
        record["late_bound"] = True
        record["late_bound_at"] = time.time()
        if sent is not None:
            self._reply_seen[sid] = _seen_reply_ids(record)
        try:
            record["payload_bytes"] = len(json.dumps(
                [{"role": a.get("role"), "content": a.get("content")}
                 for a in (record.get("assembled") or [])],
                ensure_ascii=False).encode("utf-8"))
        except Exception:
            pass
        try:
            source = ("assembled_with_native" if isinstance(
                record.get("assembled_with_native"), list) else "assembled")
            metrics = payload_metrics({source: record.get(source)})
            for mk, mv in metrics.items():
                record[mk] = mv
        except Exception:
            logger.debug("[multi-decision] 快照重建后重估体积失败（已吞掉）", exc_info=True)
        self._save_inflight(sid, event_id, record)
        logger.info(
            "[multi-decision] %s 快照按最终请求重建：system %d → %d，user %d → %d",
            sid or "?", len(old_system), len(system_text), len(old_user), len(new_user))
        return True

    # ------------------------------------------------------- 在飞记录（热重载兜底）

    def _inflight_path(self, sid: str, event_id: str) -> Path:
        token = hashlib.sha256(f"{sid}|{event_id}".encode()).hexdigest()[:16]
        return self.inflight_dir / f"{_safe_sid(sid)}__{token}.json"

    def _save_inflight(self, sid: str, event_id: str, record: dict) -> None:
        """把还没结算的那一轮另存一份，热重载后 flush 能捞回来。"""
        if not self.enabled or not isinstance(record, dict):
            return
        try:
            self.inflight_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(
                self._inflight_path(sid, event_id),
                json.dumps(record, ensure_ascii=False),
            )
        except Exception:
            logger.exception("[multi-decision] 写在飞记录失败（不影响本轮请求）")
            return
        try:
            self._prune_inflight()
        except Exception:
            logger.exception("[multi-decision] 清理在飞记录失败")

    def _load_inflight(self, sid: str, event_id: str) -> Optional[dict]:
        """按事件号捞回在飞记录；没事件号时只在该会话只剩一份时兜底。"""
        if not self.enabled:
            return None
        try:
            path = self._inflight_path(sid, event_id)
            if not path.exists():
                if str(event_id or ""):
                    return None
                # 老调用方不带事件号：只有这一份才敢认，多份就分不清是哪一轮。
                candidates = sorted(
                    (p for p in self.inflight_dir.glob(_safe_sid(sid) + "__*.json")),
                    key=lambda p: p.stat().st_mtime,
                )
                if len(candidates) != 1:
                    return None
                path = candidates[0]
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            logger.exception("[multi-decision] 读在飞记录失败")
            return None

    def _drop_inflight(self, sid: str, event_id: str) -> None:
        try:
            self._inflight_path(sid, str(event_id or "")).unlink(missing_ok=True)
        except Exception:
            logger.exception("[multi-decision] 删在飞记录失败")

    def _prune_inflight(self, max_age: float = 21600.0, keep_max: int = 100) -> None:
        """在飞记录只在结算前有用：超过 6 小时或份数超限就清掉。"""
        now = time.time()
        files = []
        for path in self.inflight_dir.glob("*.json"):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if now - mtime > max_age:
                try:
                    path.unlink()
                except OSError:
                    pass
                continue
            files.append((mtime, path))
        if len(files) > keep_max:
            files.sort()
            for _, path in files[: len(files) - keep_max]:
                try:
                    path.unlink()
                except OSError:
                    pass

    def write_subagent_flow(self, sid: str, flow: dict) -> str:
        """把子代理这一轮的过程单独落成一条记录（用户 m53816）。

        以前它被塞进回传轮那份记录里，页面画在「② 历史消息」和「③ 本轮消息」
        中间；用户要的是记录列表里独立的一条，夹在派发那次调用与回传之间。
        所以这里自己落一份文件：ts 取过程抄下来的那一刻（子代理完成时），文件名
        仍是毫秒时间戳，按名字排序天然落在两条记录中间。

        它没有请求投影，所以不进账本（ledger=False），也不当下一轮的前缀基准；
        份数仍跟窗口快照共用一条线，轮转时一起走。返回文件名，写失败返回空串。
        """
        if not self.enabled or not isinstance(flow, dict):
            return ""
        try:
            ts = float(flow.get("captured_at") or 0.0)
        except (TypeError, ValueError):
            ts = 0.0
        if ts <= 0:
            ts = time.time()
        record = {
            "ts": ts,
            "sid": str(sid or ""),
            # 没有事件号：它不是一次请求，重试链/事件号索引都不该认它。
            "event_id": "",
            "kind": "subagent_flow",
            "outcome": _SUBAGENT_FLOW_OUTCOME,
            "trigger_reason": "subagent_flow",
            "notice_only": False,
            "decision_only": False,
            "trim_only": False,
            "failed": False,
            "replied": False,
            "error": "",
            "reply_text": "",
            "reply_bubbles": 0,
            "messages": [],
            "window_size": 0,
            "window_counted": 0,
            "window_total": 0,
            "window_user": 0,
            "window_user_chat": 0,
            "total_chars": 0,
            "payload_bytes": 0,
            "subagent_flow": flow,
        }
        try:
            # 返回文件名（跟 name_of 同一口径），调用方拿去当这条记录的名字。
            path = self._save_round(sid, record, ledger=False) or ""
            return Path(path).name if path else ""
        except Exception:
            logger.exception("[multi-decision] 写子代理流程记录失败")
            return ""

    def _save_round(self, sid: str, record: dict, ledger: bool = True) -> Optional[str]:
        """把一份快照记录落盘。flush 与「裁切快照」（write_trim_snapshot）共用。

        v3.75（用户本轮第 5 条）：抽出来是为了让裁切快照走同一套命名、防撞名与
        数量裁剪；ledger=False 时不进账本——账本是给「请求次数/成功率」统计用的，
        一次纯裁切不能算成一轮请求。
        """
        sid = str(sid or "")
        try:
            # v17：此时回复的逐次模型调用定义已补进 record，决策也已带全；统一在此冻结。
            _apply_tool_definition_fields(record)
            folder = self.dir / _safe_sid(sid)
            folder.mkdir(parents=True, exist_ok=True)
            name = f"{int(record['ts'] * 1000)}.json"
            path = folder / name
            if path.exists():
                suffix = hashlib.sha256(str(record.get("event_id") or "").encode()).hexdigest()[:12]
                path = folder / f"{int(record['ts'] * 1000)}_{suffix}.json"
            if _outcome_of(record) == "decision":
                previous_name, previous = self._decision_basis_before(sid, path.name)
                record.update(self._decision_prefix(sid, record, previous_name, previous, path.name))
            # H03：写进临时文件再替换；这一步失败才算「没写成」。
            _atomic_write_text(path, json.dumps(record, ensure_ascii=False, indent=2))
        except Exception:
            logger.exception("[multi-decision] 写请求上下文记录失败")
            return None
        if getattr(self, "on_snapshot_saved", None) is not None:
            try:
                self.on_snapshot_saved(sid, record)
            except Exception:
                logger.debug("[multi-decision] 无法确认快照提醒来源", exc_info=True)
        # 到这里文件已经落盘。下面的索引/清理/账本失败只记日志，不能反过来
        # 让调用方以为这一轮没写成——那会让同一轮被重写、账本记两次。
        try:
            self._names[(sid, str(record.get("event_id") or ""))] = path.name
            # v4.10（用户 m17328）：这份落盘了，它就是下一轮的「上一次」。
            # 不在这里刷新的话，下一轮算前缀时读到的还是上上次那份。
            oc = str(record.get("outcome") or "")
            # 子代理流程那条记录没有请求投影，不能当下一轮的前缀基准（用户 m53816）。
            if oc != "trim" and not is_subagent_flow_record(record):
                kind = "decision" if oc == "decision" else "reply"
                arr = self._series_of(record)
                if isinstance(arr, list):
                    sigs = [self._msg_sig(m) for m in arr]
                    if kind == "decision":
                        # An out-of-order import must not replace the newest cached baseline.
                        self._prev_cache[(sid, kind)] = self._decision_basis_before(sid, "~")
                    else:
                        self._prev_cache[(sid, kind)] = (path.name, sigs)
        except Exception:
            logger.exception("[multi-decision] 刷新请求前缀基准失败（快照已落盘）")
        try:
            self._prune(folder, sid)
        except Exception:
            logger.exception("[multi-decision] 清理旧请求快照失败（本轮快照已落盘）")
        # 账本先于返回写：文件会被 _prune 裁掉，账本不会。
        if ledger:
            try:
                self._append_ledger(sid, record)
            except Exception:
                logger.exception("[multi-decision] 写请求账本失败（本轮快照已落盘）")
        return str(path)

    def write_trim_snapshot(self, sid: str, messages: list, cut: dict,
                            view: list = None, pending_n: int = 0) -> str:
        """v3.75（用户本轮第 5 条）：非请求触发的裁切单独落一份快照。

        以前这种裁切只写 window 日志，趋势图上没有它：窗口在「实时快照」那根
        柱子里突然变短，看不出是哪一次裁的。这里补一份最小快照，前端就多一根
        独立柱子代表这次裁切。

        v3.88（用户 m05012 第 2 条）：messages 收**裁切之后**的窗口，窗口条数 / 用户
        条数 / 字符数都按这份快照自己记。v3.87 曾改成按裁切前记（想让柱子跟裁前一样
        高），但用户看图说得很清楚：这份快照本来就只有 26 条，没必要硬拔高。裁切前后
        的对比放在 trim_before / trim_after / trim_user_before 里给悬停用。

        v3.89（用户 m05321 第 1 条）：messages 里**带上待发**——「触发时候，当前这些
        消息应该变成快照，待发也要算进快照里，你可以在快照里标注这些是待发」。待发
        那几项由调用方在 view 里标 pending，页面据此加「待发」标记与虚线框；条数 /
        字符数也按整份快照（窗口 + 待发）算，柱子高度就是它真实的长度。

        v4.52（用户 m28586 第 6 项）：调用点反过来了——这份快照在**裁切之前**写，
        内容是「裁前窗口 + 待发」，所以 after 那几个数进来时还是 0，等裁完由
        patch_round() 回填进同一份文件。这样窗口里被删掉的那批内容一定留得下，
        不会出现「既不在请求快照里、也不在裁切快照里」。
        """
        if not self.enabled:
            return ""
        now = float(cut.get("ts") or time.time())
        msgs = [_to_dict(m) for m in (messages or [])]
        pend_n = max(0, int(pending_n or 0))
        disp = list(view or [])
        record = {
            "ts": now,
            "sid": sid,
            "event_id": "trim-%d" % int(now * 1000),
            "trigger_reason": "trim",
            "trigger_count": int(cut.get("user_total_before") or 0),
            "count_threshold": 0,
            "trigger_prob": 0.0,
            "messages": msgs,
            "observations": list(cut.get("observations") or []),
            "skipped": list(cut.get("skipped") or []),
            # v3.89（用户 m05321）：前端渲染用这份（带 pending 标记）；老快照没有这个
            # 键，前端会退回按 messages 逐个拼
            "display_messages": disp,
            "system_prompt_names": [],
            "system_prompt_count": 0,
            "system_prompt_errors": [],
            "system_prompt": "",
            "system_static": "",
            "system_static_names": [],
            "system_relocated": "",
            "system_relocated_names": [],
            "user_prompt": "",
            "user_prompt_parts": [],
            # v3.88：这几项都按这份快照自己记（= 裁切之后），柱子高度就按 window_user 画
            "window_size": len(msgs),
            "window_total": _count_messages(msgs),
            "window_counted": _count_messages(msgs),
            "window_user_src": "window",
            "window_user": _count_messages(
                [m for m in msgs if str((m or {}).get("role") or "") == "user"]
            ),
            "window_user_chat": _count_chat_user_rows(msgs),
            "assembled": [],
            "sections": [],
            "total_chars": _chars_of(msgs) or int(cut.get("after_chars") or 0),
            "payload_bytes": 0,
            "replied": False,
            "reply_bubbles": 0,
            "failed": False,
            "outcome": "trim",
            "error": "",
            # 裁切前后的条数，页面悬停能直接读到
            "trim_before": int(cut.get("before") or 0),
            "trim_after": int(cut.get("after") or 0),
            "trim_user_before": int(cut.get("user_before") or 0),
            "trim_pending_before": int(cut.get("pending_before") or 0),
            # 裁完剩多少（上面那些数已经是裁后的；这里留着给悬停写「裁前 70 → 26」）
            "trim_after_user": int(cut.get("user_after") or 0),
            # v3.89（用户 m05321 第 1 条）：快照里有多少条是待发、从第几条开始
            "trim_pending_count": pend_n,
            "trim_pending_from": max(0, len(msgs) - pend_n) if pend_n else 0,
            # 这份快照自己的用户条数（含待发）。list_rounds 优先用它——老快照没这个键，
            # 才退回 trim_after_user（那是裁后窗口、不含待发）
            "trim_snapshot_user": _count_messages(
                [m for m in msgs if str((m or {}).get("role") or "") == "user"]
            ),
            # v4.52（用户 m28586 第 6 项）：裁前裁后的「计入条数」与「用户合计」各记一份。
            # 页面上柱子、悬停、快照正文现在说同一套数字——以前柱高是用户数、
            # 悬停是原始条数，同一个裁切能报出 70 和 67 两个值。
            "trim_counted_before": int(cut.get("counted_before") or 0),
            "trim_counted_after": int(cut.get("counted_after") or 0),
            "trim_user_total_before": int(cut.get("user_total_before") or 0),
            "trim_user_total_after": int(cut.get("user_total_after") or 0),
            # 这一次是谁触发的裁切（before_request / decision / buffer / idle_check），
            # 悬停里直接说人话，省得猜「为什么这时候裁」。
            "trim_trigger": str(cut.get("trigger") or ""),
            "trim_only": True,
        }
        return self._save_round(sid, record, ledger=False) or ""

    @staticmethod
    def trim_applied(sid: str, record: dict, cut: dict | None) -> bool:
        """A deferred cut can run on a reply while its signal belongs to the decision."""
        source = "decision" if record.get("decision_only") else "reply"
        if (not isinstance(cut, dict) or cut.get("sid") != sid or cut.get("trim_timing") != "model"
                or record.get("trim_source") != source or cut.get("trim_signal_source") != source
                or not record.get("event_id") or record["event_id"] != cut.get("trim_signal_event_id")):
            return False
        try:
            return float(cut.get("ts") or 0) >= float(record.get("ts") or 0)
        except (TypeError, ValueError, OverflowError):
            return False

    def settle_trim(self, sid: str, source: str, event_id: str, path: str, cut: dict | None) -> None:
        """Settle the exact pending snapshot returned by this round, never a nearby file."""
        saved = Path(path)
        if saved.parent != self.dir / _safe_sid(sid):
            return
        record = self.read_round(sid, saved.name)
        if (not isinstance(record, dict) or record.get("sid") != sid
                or record.get("event_id") != event_id or record.get("trim_source") != source
                or record.get("trim_status") != "pending"):
            return
        record["trim_status"] = "applied" if self.trim_applied(sid, record, cut) else "approved"
        _atomic_write_text(saved, json.dumps(record, ensure_ascii=False, indent=2))

    def patch_round(self, path: str, fields: dict) -> bool:
        """回填一份已落盘快照的几个键（v4.52，用户 m28586 第 6 项）。

        裁切改成「先落快照、再动刀」：快照内容在裁剪之前就写好了，「裁完剩几条」
        这些数只能事后补。只覆盖传进来的键，其余原样不动；文件不在就当没发生。
        """
        p = Path(str(path or ""))
        if not p.is_file():
            return False
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            logger.exception("[multi-decision] 回填快照失败：读不出来")
            return False
        if not isinstance(data, dict):
            return False
        data.update(dict(fields or {}))
        try:
            _atomic_write_text(p, json.dumps(data, ensure_ascii=False, indent=2))
            return True
        except Exception:
            logger.exception("[multi-decision] 回填快照失败：写不进去")
            return False

    def discard_round(self, path: str) -> bool:
        """撤掉一份刚落盘的快照（裁切最后一刀没裁掉时用，别留假柱子）。"""
        p = Path(str(path or ""))
        if not p.is_file():
            return False
        try:
            p.unlink()
        except Exception:
            logger.debug("[multi-decision] 撤销快照失败（已吞掉）", exc_info=True)
            return False
        try:
            for k, name in list(self._names.items()):
                if name == p.name:
                    self._names.pop(k, None)
        except Exception:
            pass
        return True

    def write_decision_snapshot(self, sid: str, rec: dict) -> str:
        """v3.91（用户 m05749）：进阶决策这一层单独落一份快照。

        两段式里第一段（决策模型读实时窗口判要不要回）在框架的 llm_request 之前
        就结束了，正常快照根本没有它。用户要「在当前窗口和最近请求总结新增一个
        决策记录，和请求快照用一样的模板，只是系统提示词换成决策用的提示词」，
        所以这里照请求快照的键位写一份，只把 ① 换成决策提示词、③ 换成决策的
        聊天记录，另加 decision_* 字段给页面画结论。

        ledger=False：决策不是一次请求，不进「请求次数 / 成功率」的账本。
        """
        if not self.enabled:
            return ""
        data = dict(rec or {})
        now = float(data.get("ts") or time.time())
        msgs = [_to_dict(m) for m in (data.get("messages") or [])]
        # v3.97（用户 m09615 图9）：③ 只放这一轮新来的那批（决策时还挂在待发里的），
        # 以前塞的是整段 transcript，等于把 ② 又铺了一遍，转发消息还会被拆成好几条。
        inc = [_to_dict(m) for m in (data.get("incoming") or [])]
        # 连发图片合并前的真实行（engine 传 window_raw）：窗口统计与触发条数仍按它数，
        # 窗口本体没合并，柱子不该因为请求里并了两条就掉一格。
        _wraw = data.get("window_raw") if isinstance(data.get("window_raw"), dict) else {}
        w_msgs = [_to_dict(m) for m in (_wraw.get("messages") or [])] or msgs
        w_inc = [_to_dict(m) for m in (_wraw.get("incoming") or [])] or inc
        # v4.12（用户 m18246/m18275 第 2 条）：②③ 的展示投影。engine 那边用
        # view_of 算好了（跟回复快照同一套，带 media），这里只负责接住并按同样的
        # 切法同步切一份——否则 dec_split 之后 ② 会拿全量投影去对切过的历史，
        # 图片和文字一起错位。条数对不上就整份退回原始消息，宁可没图也不错位。
        disp = [_to_dict(m) for m in (data.get("display_messages") or [])]
        if len(disp) != len(msgs):
            disp = list(msgs)
        inc_disp = [_to_dict(m) for m in (data.get("incoming_display_messages") or [])]
        if len(inc_disp) != len(inc):
            inc_disp = list(inc)
        # v4.10（用户 m17328 第 1 条）：决策这一份的 ② 只放真历史，本轮那几条
        # 只出现在 ③，不然同一批消息画两遍。切法与回复快照一致：从尾部逐条比
        # _msg_sig（角色 + 整段正文；A4 用户 m26791 起不再只比前 400 字），全等才切。
        hist_msgs = msgs
        hist_disp = disp
        dec_split = False
        if inc and len(msgs) >= len(inc):
            k = len(inc)
            same = True
            for i in range(k):
                a = msgs[len(msgs) - k + i]
                b = inc[i]
                if self._msg_sig(a) != self._msg_sig(b):
                    same = False
                    break
            if same:
                hist_msgs = msgs[:len(msgs) - k]
                hist_disp = disp[:len(disp) - k]
                dec_split = True
        # 分区只跟上一份决策记录投影比；不以回复请求代替可比基准。
        dec_prefix = {}  # Compute from the completed record below, not display rows alone.
        parts = [str(x) for x in (data.get("system_parts") or []) if str(x).strip()]
        names = []
        for part in parts:
            head = part.strip().splitlines()[0] if part.strip() else ""
            head = head.strip("【】 ").strip()
            names.append(head or "提示词")
        # 用户 m26166：决策侧真发出去的 system 是 _render 里逐段 rstrip 后拼的（compiled["system"]），
        # 这里以前直接 "\n\n".join 原始段，段尾自带的换行就多出一个空行，记录页看着像模块间空了两行。
        system_text = "\n\n".join(p.rstrip() for p in parts)
        transcript = str(data.get("transcript") or "")
        # 用户 m06046 图3：决策请求真正的 user 内容是「聊天记录 + 末尾动态段」。
        # 以前这里只写 transcript，页面上永远看不到动态段，看着像「开了也没注入」。
        dyn_text = str(data.get("dynamic_text") or "")
        dyn_parts = [p for p in (data.get("dynamic_parts") or [])
                     if isinstance(p, dict) and str(p.get("text") or "").strip()]
        dyn_names = [str(p.get("name") or "") for p in dyn_parts]
        user_text = str(data.get("user_prompt") or "")
        if not user_text:
            user_text = transcript + (("\n\n" + dyn_text) if dyn_text.strip() else "")
        body = [m for m in w_msgs if str((m or {}).get("role") or "") in ("user", "assistant")]
        # v3.93（用户 m07570 图7）：决策记录换成回复记录同款模板——① 决策提示词
        # ② 聊天历史 ③ 本轮输入 ④ agent 轨迹。以前 sections 给空数组，页面只能拿
        # 兜底字数，③④ 也被 isDecSnap 整段跳过，看起来就只有两块。
        stats_usage = ([usage_event(item) for item in data["usage"] if isinstance(item, dict)]
                       if isinstance(data.get("usage"), list) else [usage_event(data, ts=now)])
        in_tok = sum(item["input"] for item in stats_usage)
        out_tok = sum(item["output"] for item in stats_usage)
        cached = sum(item["cached"] for item in stats_usage)
        # v5.x（用户 m12891）：这一轮上游有没有真的回报缓存命中。没回报时 cached
        # 只能是 0，落盘时一起存下来，页面才不会把「没回报」当成「实测 0%」。
        reported = (all(bool(item.get("cached_reported")) for item in stats_usage)
                    if stats_usage else None)
        elapsed = float(data.get("elapsed") or 0.0)
        # 上游已回报 cached_tokens 时，0 也是实测值；不能因为 cached 为 0 就丢掉百分比。
        cache_hit = round(cached * 100.0 / in_tok, 1) if (in_tok and (cached or reported)) else None
        dec_trace = {
            "steps": [{
                "index": 1,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "cached_tokens": (cached or None),
                "cached_reported": reported,
                "cache_hit": cache_hit,
                "time_consumed": (round(elapsed, 3) if elapsed else None),
                "reasoning": "",
                "tool_calls": [],
                "tool_results": [],
                # 决策模型那一步的原始输出（JSON 里的 reply/reason/say 就是它的三个键）
                "text": str(data.get("raw") or ""),
            }],
            "totals": {"input_tokens": in_tok, "output_tokens": out_tok,
                       "cached_tokens": cached, "cache_hit": cache_hit,
                       "cache_reported": reported},
            "tools": list(data.get("tools_used") or []),
            "elapsed": (round(elapsed, 3) if elapsed else 0),
        }
        dec_trace.update(sid=sid, event_id="dec-%d" % int(now * 1000), kind="decision",
                         started=now, ended=now, model=str(data.get("model") or ""),
                         usage=copy.deepcopy(stats_usage))
        step_template = dec_trace["steps"][0]
        raw_steps = [s for s in (data.get("steps") or []) if isinstance(s, dict)]
        if raw_steps:
            # Prefer real per-call steps captured by DecisionPhase (latency, text, retry note).
            built_steps = []
            for index, raw_s in enumerate(raw_steps, 1):
                s_in = int(raw_s.get("input_tokens") or 0)
                s_out = int(raw_s.get("output_tokens") or 0)
                s_rep = raw_s.get("cached_reported")
                s_cached = raw_s.get("cached_tokens")
                if s_cached is None and s_rep:
                    s_cached = 0
                s_hit = (round(int(s_cached) * 100.0 / s_in, 1)
                         if (s_in and s_cached is not None and (int(s_cached) or s_rep))
                         else None)
                s_ts = float(raw_s.get("ts") or now)
                s_time = float(raw_s.get("time_consumed") or 0.0)
                s_text = str(raw_s.get("text") or "")
                if index == len(raw_steps) and not s_text and step_template["text"]:
                    s_text = step_template["text"]
                step = {
                    **step_template,
                    **copy.deepcopy(raw_s),
                    "index": index,
                    "ts": s_ts,
                    "usage_ts": s_ts,
                    "input_tokens": s_in,
                    "output_tokens": s_out,
                    "cached_tokens": s_cached,
                    "cached_reported": s_rep,
                    "cache_hit": s_hit,
                    "time_consumed": (round(s_time, 3) if s_time > 0 else None),
                    "reasoning": str(raw_s.get("reasoning") or ""),
                    "tool_calls": copy.deepcopy(raw_s.get("tool_calls") or []),
                    "tool_results": copy.deepcopy(raw_s.get("tool_results") or []),
                    "text": s_text,
                }
                built_steps.append(step)
            dec_trace["steps"] = built_steps
        else:
            # Legacy usage-only fallback: derive per-step duration instead of duplicating total elapsed.
            built_steps = []
            used_sec = 0.0
            for index, item in enumerate(stats_usage, 1):
                raw_t = item.get("time_consumed")
                if raw_t is not None and float(raw_t or 0.0) > 0:
                    step_time = round(float(raw_t), 3)
                elif len(stats_usage) == 1:
                    step_time = round(elapsed, 3) if elapsed else None
                elif index < len(stats_usage):
                    nxt_ts = float(stats_usage[index].get("ts") or item["ts"])
                    dt = max(0.0, nxt_ts - float(item["ts"]))
                    if elapsed > 0 and used_sec + dt > elapsed:
                        dt = max(0.0, elapsed - used_sec)
                    step_time = round(dt, 3) if dt > 0 else None
                    used_sec += dt
                else:
                    rem = max(0.0, elapsed - used_sec) if elapsed > 0 else 0.0
                    step_time = round(rem, 3) if rem > 0 else None
                step = {
                    **step_template,
                    **copy.deepcopy(item),
                    "index": index,
                    "ts": item["ts"],
                    "usage_ts": item["ts"],
                    "input_tokens": item["input"],
                    "output_tokens": item["output"],
                    "cached_tokens": item["cached"],
                    "cache_hit": (round(item["cached"] * 100.0 / item["input"], 1)
                                  if (item["input"] and (item["cached"] or item.get("cached_reported")))
                                  else None),
                    "time_consumed": step_time,
                    "text": step_template["text"] if index == len(stats_usage) else "",
                }
                if index < len(stats_usage) and not step["text"] and not step.get("raw_note"):
                    step["raw_note"] = "本次调用未输出有效 JSON，已自动重试"
                built_steps.append(step)
            dec_trace["steps"] = built_steps
        # v4.41（用户 m21541）：决策的体积估算以前只算 system + 本轮文字，图上花的
        # 体积完全没进账。这里跟回复记录用同一套键（payload_metrics 认这 8 个），
        # 页面的「体积估算」立刻能写成「文 X · 图 Y」，本页合计也把图算上。
        _dimg = [it for it in (data.get("images") or []) if isinstance(it, dict)]
        _dtext = len((system_text + "\n\n" + user_text).encode("utf-8"))
        _db64 = sum(int(it.get("b64") or 0) for it in _dimg)
        _dsrc = sum(int(it.get("bytes") or 0) for it in _dimg)
        _dunk = sum(1 for it in _dimg if not int(it.get("b64") or 0))
        record = {
            "ts": now,
            "sid": sid,
            "event_id": str(data.get("event_id") or ("dec-%d" % int(now * 1000))),
            "trigger_reason": "decision",
            "trigger_count": _count_messages(body),
            "count_threshold": 0,
            # v3.98（用户 m10169 图6）：决策表的「触发」列要写当时的触发概率，
            # 以前这里写死 0，页面只能写「决策模式」。
            "trigger_prob": float(data.get("trigger_probability") or 0.0),
            "messages": msgs,
            "display_messages": disp,
            "incoming_messages": inc,
            "incoming_display_messages": inc_disp,
            # 用户 m32048 第 1 条：决策快照也带上这一轮没进上下文的消息（虚线卡）。
            "skipped": [dict(r) for r in (data.get("skipped") or []) if isinstance(r, dict)],
            **({"history_messages": hist_msgs} if dec_split else {}),
            **({"history_display_messages": hist_disp} if dec_split else {}),
            **dec_prefix,
            "system_prompt": system_text,
            "system_static": system_text,
            "system_prompt_names": names,
            "system_static_names": names,
            "system_prompt_count": len(parts),
            "system_prompt_errors": [],
            "system_relocated": dyn_text,
            "system_relocated_names": dyn_names,
            # 用户 m06428 图4：决策的动态段（记忆 / 时间）是插件自己拼在本轮消息**后面**的，
            # 可记录里没有 prompt_positions，前端就当成「开头」，卡片画到了第一条上面。
            "prompt_positions": {"dynamic": "latest_user", "memory": "latest_user", "actual": "tail"},
            "user_prompt": user_text,
            # 决策没有框架意义上的「本轮新消息」，它读的是整段聊天记录（transcript），
            # 动态段（记忆/时间/会话）由插件拼在记录末尾（用户 m06046）。
            # v3.93（用户 m07570 图7）：这份就是 ③「本轮输入」，给成一条 part，
            # 页面才画得出卡片（v3.91 修过一次：塞字符串进来，接口按 dict 取 name 会炸）。
            "user_prompt_parts": (([{"name": "message", "text": transcript}]
                                   if transcript.strip() else [])
                                  + ([{"name": "dynamic_tail", "text": dyn_text}]
                                     if dyn_text.strip() else [])),
            "window_size": len(w_msgs),
            "window_total": _count_messages(w_msgs),
            "window_counted": _count_messages(w_msgs),
            "window_user": _count_messages(
                [m for m in w_msgs if str((m or {}).get("role") or "") == "user"]
            ),
            # v4.57（用户 m29312）：决策读的是「窗口 + 待发」，柱子只数窗口就少一截——
            # 12:26:40 那根写 14 条用户，这一轮其实看到 20 条，下一轮并窗后又变 20，
            # 看着像「先吞掉、下一轮再补回来」。这里把待发那批单独记下来，页面按
            # 「窗口 + 待发」显示，并把拆分写进悬停。
            "window_pending_count": len(w_inc),
            "window_pending_user": _count_messages(
                [m for m in w_inc if str((m or {}).get("role") or "") == "user"]
            ),
            "window_user_chat": _count_chat_user_rows(w_msgs),
            "window_user_src": "window",
            "assembled": [
                {"role": "system", "content": system_text, "tag": "system"},
                {"role": "user", "content": user_text, "tag": "incoming"},
            ],
            "sections": [
                {"key": "system", "label": "系统提示词", "chars": len(system_text)},
                {"key": "history", "label": "历史消息", "chars": _chars_of(hist_msgs)},
                {"key": "incoming", "label": "本轮消息", "chars": _chars_of(inc)},
                {"key": "relocated", "label": "动态段（时间/会话/记忆）", "chars": len(dyn_text)},
            ],
            # v3.94（用户 m08398 图6）：概览条按 total_chars 算各段占比，
            # 这里必须等于 sections 四段之和（以前只给了聊天历史的字符数，条会溢出）。
            "total_chars": len(system_text) + _chars_of(hist_msgs) + _chars_of(inc) + len(dyn_text),
            "payload_bytes": _dtext,
            "text_payload_bytes": _dtext,
            "image_count": len(_dimg),
            "image_bytes": _dsrc,
            "image_base64_estimated_bytes": _db64,
            "total_estimated_bytes": _dtext + _db64,
            "image_unknown_count": _dunk,
            "payload_estimate_complete": (_dunk == 0),
            "payload_measurement": "estimated_json_and_explicit_images_not_wire_bytes",
            "payload_estimate_source": "decision_images_data_url",
            "replied": False,
            "reply_bubbles": 0,
            "failed": bool(data.get("failed")),
            "outcome": "decision",
            "error": str(data.get("error") or ""),
            # ---- 决策自己的结论与用量
            "decision_only": True,
            "decision_reply": bool(data.get("reply")),
            **({"sticker_status": data["sticker_status"],
                "sticker_detail": str(data.get("sticker_detail") or "")[:500]}
               if data.get("sticker_status") in ("sent", "failed", "unknown") else {}),
            "smart_trim_forced": data.get("smart_trim_forced") is True,
            "decision_reason": str(data.get("reason") or "")[:200],
            "decision_say": str(data.get("say") or "")[:200],
            # v4.01（用户 m11166 图3）：决策表末列从「触发概率」改叫「触发类型」。
            # 决策这一轮是被谁叫起来的（count / probability / curve / mention / nickname…），
            # 概率类再配 trigger_prob 一起显示，@、叫昵称这种没有概率就写来源。
            "decision_source": str(data.get("trigger_reason") or ""),
            "decision_raw": str(data.get("raw") or "")[:4000],
            "trim_requested": data.get("trim_requested") is True,
            "trim_signal": data.get("trim_signal") if data.get("trim_requested") is True else None,
            **({"trim_status": data["trim_status"], "trim_source": "decision"}
               if data.get("trim_status") else {}),
            "decision_model": str(data.get("model") or ""),
            # 用户 m06215：这一轮决策实际带的思考等级（空串 = 跟随模型自己的设置）。
            "decision_effort": str(data.get("effort") or ""),
            "decision_via": str(data.get("via") or ""),
            "decision_attempts": int(data.get("attempts") or 0),
            # 用户 m07898：主模型失败切备用时，每个模型这一轮的真实报错要留下来。
            # 以前只留在内存里的 rec，快照与列表行都没写，页面只剩一个「备用」徽标，
            # 看不出为什么换（2026-12-18 用户反馈：记录里什么都没有）。
            "model_errors": [
                {"model": str(e.get("model") or ""),
                 "via": str(e.get("via") or ""),
                 "error": str(e.get("error") or "")[:600]}
                for e in (data.get("model_errors") or []) if isinstance(e, dict)
            ],
            # v4.39（用户 m20816）：这一轮决策带了几张图。0 张 = 那会儿没图、或者
            # 开关关着、或者带图那次失败退回了纯文字（fallback 为真）。
            "decision_images": [it for it in (data.get("images") or []) if isinstance(it, dict)],
            "decision_image_count": int(data.get("image_count") or 0),
            "decision_images_fallback": bool(data.get("images_fallback")),
            "decision_images_fallback_error": str(data.get("images_fallback_error") or "")[:300],
            "decision_upstream_busy": bool(data.get("upstream_busy")),
            "decision_images_fallback_attempts": int(data.get("images_fallback_attempts") or 0),
            "decision_elapsed": float(data.get("elapsed") or 0.0),
            # 用户 m05124 第 8 条：决策轮也把「触发 → 真正开始判」的防抖等待存下来，
            # 记录页的「用时」列才能写成「防抖 7s + 2s」。
            "decision_debounce": float(data.get("debounce") or 0.0),
            "decision_tools": list(data.get("tools_used") or []),
            **({"tool_definition_calls": data["tool_definition_calls"]}
               if "tool_definition_calls" in data else {}),
            "decision_system_names": names,
            "decision_transcript": transcript,
            # 用户 m06706：这次判定走的是哪条链。记录页不加徽标，但要能查——
            # 判失败时第一件事就是确认它调的是普通决策还是 JEV。
            "decision_mode": str(data.get("decision_mode") or ""),
            # JEV 的结构化概率与边界：改区间不回写旧记录，旧记录里没有这些键，
            # 页面按旧格式显示即可（绝不拿今天的区间去解释昨天的判定）。
            "decision_jev": copy.deepcopy(data.get("jev") or {}),
            # 转交普通决策那一次的两阶段账（只在「不确定 + 交给决策模型」时非空）。
            "decision_jev_transfer": copy.deepcopy(data.get("jev_transfer") or {}),
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cached_tokens": cached,
            "cache_reported": reported,
            "usage": copy.deepcopy(stats_usage),
            # ④ agent 轨迹（决策模型那一次调用）。模板跟回复记录一样，
            # 页面 traceChips / traceHtml / traceRawText 都认这套键。
            "trace": dec_trace,
        }
        from ..window.observations import groups
        record["observations"] = groups(record)
        if "chat_comparison" in data:
            record["chat_comparison"] = copy.deepcopy(data["chat_comparison"])
        record.update(self._prefix_of(sid, "decision", msgs, inc, record=record,
                                      upper_name=f"{int(now * 1000)}.json"))
        return self._save_round(sid, record, ledger=False) or ""

    # ---------------------------------------------- 调用轨迹合并（v3.64，用户 m18870）
    def attach_trace(self, sid: str, event_id: str, trace: dict) -> str:
        """把一轮的调用轨迹并进它的请求快照（用户 m18870：两份合成一份）。

        正常路径：这一轮还没 flush，pending 里那份记录直接带上 "trace"，落盘
        一次写完。异常路径（先 flush 后 finish）：读回文件补一个 "trace" 再原子
        替换。返回 "pending" / "merged" / ""（这一轮没有请求快照，轨迹只能丢）。
        """
        sid = str(sid or "")
        eid = str(event_id or "")
        record = self._pending.get((sid, eid))
        if record is not None:
            record["trace"] = trace
            return "pending"
        if not self.enabled or not eid:
            return ""
        name = self.name_of(sid, eid)
        if not name:
            return ""
        path = self.dir / _safe_sid(sid) / name
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return ""
        if not isinstance(data, dict):
            return ""
        data["trace"] = trace
        try:
            _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))
            return "merged"
        except Exception:
            logger.exception("[multi-decision] 合并调用轨迹失败")
            return ""

    def keep_for(self, sid: str = "") -> int:
        """这个会话该留几份旧请求（用户 m18059 第 4 条：缓存设置按会话独立）。

        优先问 main.py 传进来的回调（读这个群的有效设置 = 单群覆盖 > 全局），
        回调没给或抛异常就退回实例值（全局设置）。
        """
        if self._keep_of is not None:
            try:
                value = int(self._keep_of(sid) or 0)
                if value > 0:
                    return value
            except Exception:
                logger.debug("[multi-decision] 取会话请求保留份数失败", exc_info=True)
        return self.keep

    def dec_keep_for(self, sid: str = "") -> int:
        """这个会话该留几份决策快照（用户 m10782：决策快照是单独一类缓存）。

        口径同 keep_for：先问 main.py 传进来的回调（单群覆盖 > 全局），没给回调
        或取不到就退回实例值；实例值也没给（0）就跟回复快照用同一个数。
        """
        if self._dec_keep_of is not None:
            try:
                value = int(self._dec_keep_of(sid) or 0)
                if value > 0:
                    return value
            except Exception:
                logger.debug("[multi-decision] 取会话决策快照保留份数失败", exc_info=True)
        return self.dec_keep or self.keep


    def snap_keep_for(self, sid: str = "") -> int:
        """这个会话最多留几份窗口快照（v4.90，用户 m01133 第 2 条）。

        回复快照、决策快照、裁切快照合成一类之后，份数线只剩 windows_keep 这一条。
        跟 trim_keep_for 的区别只有一个：**回调明确给 0 就是 0（不限）**，不再退回
        回复快照的份数——设置页里 windows_keep 写着「0 = 不限」，退回 100 就把它
        变成谎话了。没有回调（直接构造 RequestLog，比如测试和离线脚本）时还是按
        实例值走，实例值也没给就退回 keep，跟改动前一样。
        """
        if self._trim_keep_of is not None:
            try:
                return max(0, int(self._trim_keep_of(sid) or 0))
            except Exception:
                logger.debug("[multi-decision] 取会话窗口快照保留份数失败", exc_info=True)
        return max(0, int(self.trim_keep or self.keep or 0))

    @staticmethod
    def _is_decision_file(path) -> bool:
        """这份快照是不是决策快照（决策那一轮单独落的那份）。

        两者同目录、同命名（<毫秒时间戳>.json），唯一的分辨办法就是记录里的
        decision_only 标记。文件也就几 KB，直接找文本比 json.loads 快一个数量级。
        """
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        return '"decision_only": true' in text

    @staticmethod
    def _is_trim_file(path) -> bool:
        """这份快照是不是裁切快照（裁切那一刀单独落的，trim_only 标记）。

        跟决策快照同样靠文本标记分辨，理由同 _is_decision_file：文件小，找文本比
        json.loads 快一个数量级。裁切快照单独计数（v4.77），否则它会挤占回复快照名额。
        """
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        return '"trim_only": true' in text

    def _kind_of(self, path, size: int = -1, mtime: float = -1.0) -> str:
        """这份快照属于哪一堆：reply / trim / decision（v4.88 记忆化）。

        快照写完就不再改（文件名就是毫秒时间戳），所以按 (路径, 大小, mtime) 记一次就够。
        调用方从 scandir 拿到大小和时间就传进来，省掉一次按路径 stat——Windows 上
        按路径 stat 每次约 2ms，474 份就是 1 秒，而 scandir 的 entry.stat() 是枚举时
        顺带拿到的，几乎不要钱。
        """
        key = (str(path), int(size), float(mtime))
        hit = self._kind_cache.get(key)
        if hit is not None:
            return hit
        kind = "decision" if self._is_decision_file(path) else (
            "trim" if self._is_trim_file(path) else "reply")
        if len(self._kind_cache) >= 4096:
            self._kind_cache.clear()
        self._kind_cache[key] = kind
        return kind

    def days_for(self, sid: str = "") -> int:
        """这个会话该留多少天的旧请求；0 = 不限。口径同 keep_for。"""
        if self._days_of is not None:
            try:
                return max(0, int(self._days_of(sid) or 0))
            except Exception:
                logger.debug("[multi-decision] 取会话请求保留天数失败", exc_info=True)
        return self.keep_days

    def _prune(self, folder: Path, sid: str = "") -> None:
        """裁掉这个会话的旧快照（用户 m13708 第 3 条：份数 + 天数两条线）。

        ① 天数线：keep_days > 0 时，早于 keep_days 天的文件删掉；0 = 不限。
        ② 份数线：**三种快照合成一个「窗口快照」概念，只留一条份数线**（v4.90，
           用户 m01133 第 2 条）。回复轮、决策轮、裁切那一刻存下来的本来就是同一种
           东西——当时的窗口存档，同一个目录、同一个命名，只是存下来的时机不同。
           以前拆成三堆各按各的上限裁（回复 trace_keep、决策 decision_keep、裁切
           windows_keep），缓存表三行加起来跟走势图上的柱子数永远对不上，用户看不出
           哪个数才是真的。现在统一按 windows_keep 裁，0 = 不限。
        文件名就是毫秒时间戳，按名字排序即按时间排序；刚写下 5 分钟内的先留着
        （那一轮可能还在跑 / 刚回完，删了页面点进去是一片空）。
        """
        keep_all = self.snap_keep_for(sid)
        keep_days = self.days_for(sid)
        grace_cut = time.time() - PRUNE_GRACE_SECONDS
        try:
            # v4.88：一次 scandir 把名字 / 时间 / 大小全拿到手。
            # 以前是 folder.glob() + path.stat()：线上 474 份快照光 stat 就要 1 秒
            # （Windows 上按路径 stat 每次约 2ms），再逐份读全文找标记，每落一份
            # 快照都要卡一下；现在只有第一次见到的文件才读，之后全是内存查表。
            entries = []
            with os.scandir(folder) as it:
                for ent in it:
                    if not ent.name.endswith(".json"):
                        continue
                    try:
                        st = ent.stat()
                    except OSError:
                        continue
                    entries.append((ent.name, st.st_mtime, st.st_size, Path(ent.path)))
            entries.sort(key=lambda x: x[0])
            if keep_days > 0:
                cutoff = time.time() - keep_days * 86400
                gone = set()
                for name, mtime, _size, path in entries:
                    if mtime >= cutoff:
                        continue
                    # 刚写的也别当天数线带走（同一份 5 分钟宽限）
                    if mtime >= grace_cut:
                        continue
                    try:
                        path.unlink()
                        gone.add(name)
                    except OSError:
                        continue
                if gone:
                    entries = [e for e in entries if e[0] not in gone]
            if keep_all > 0 and len(entries) > keep_all:
                # entries 已按文件名（毫秒时间戳）正序 = 从旧到新，从头删到够为止。
                # v4.90：不再分堆，三种快照共用这一条份数线。
                overflow = len(entries) - keep_all
                for _name, mtime, _size, path in entries:
                    if overflow <= 0:
                        break
                    if mtime >= grace_cut:
                        continue
                    try:
                        path.unlink()
                        overflow -= 1
                    except OSError:
                        continue
        except Exception:
            logger.exception("[multi-decision] 清理请求记录失败")


    # ---------------------------------------------------- 事件号 -> 记录文件名

    def has_pending(self, sid: str, event_id: str) -> bool:
        """这一轮还停在内存里、没落过盘吗（异常/看门狗路径据此判断要不要补一条记录）。"""
        return (str(sid or ""), str(event_id or "")) in self._pending

    def name_of(self, sid: str, event_id: str) -> str:
        """按事件号反查这一轮的记录文件名（找不到返回空串）。"""
        event_id = str(event_id or "")
        if not self.enabled or not event_id:
            return ""
        sid = str(sid or "")
        cached = self._names.get((sid, event_id))
        if cached and (self.dir / _safe_sid(sid) / cached).is_file():
            return cached
        found = self._name_index(sid).get(event_id, "")
        # 2026-11-18 审查 M09：索引里留着已删文件的条目（目录被清空/轮转时不清 map），
        # 这里真的 stat 一次，文件没了就当没找到，顺手把索引里的旧条目摘掉。
        if found and (self.dir / _safe_sid(sid) / found).is_file():
            self._names[(sid, event_id)] = found
            return found
        if found:
            slot = self._name_idx.get(sid)
            if isinstance(slot, dict):
                slot.get("map", {}).pop(event_id, None)
        return ""

    def _name_index(self, sid: str) -> dict:
        """事件号 → 文件名 的整目录索引（用户 m26664：记录页慢）。

        只解析「比上次见过的最新文件还新」的那些，所以第一次建索引要读整个目录，
        之后每来一份新记录只多读一份。目录被清空或轮转时旧条目留着也无害——
        name_of 命中后还会 stat 一次，文件没了就当没找到。
        """
        folder = self.dir / _safe_sid(sid)
        slot = self._name_idx.get(sid)
        if slot is None:
            slot = self._name_idx[sid] = {"map": {}, "newest": ""}
        try:
            names = sorted((p.name for p in folder.glob("*.json")), reverse=True)
        except Exception:
            return slot["map"]
        newest = slot["newest"]
        todo = [n for n in names if n > newest] if newest else names
        for name in todo:
            try:
                data = json.loads((folder / name).read_bytes())
            except Exception:
                continue
            event_id = str(data.get("event_id") or "")
            if event_id:
                slot["map"][event_id] = name
        if names:
            slot["newest"] = names[0]
        return slot["map"]


    # 注意：请求记录一律只读。原错误轮那份文件停在 failed 那一刻是**证据**，
    # 不能被后来的重试改写（v3.04 契约 test_original_message_and_request_files_remain_unchanged）。
    # 「这轮后来重试了几次、成没成、回复落在哪一轮」由 retry_history.json 持久化，
    # 展示时用 name_of() 把事件号映射回文件名再拼出来（见 main.py 的 retry_outcome）。

    # ------------------------------------------------------------------ 读取

    def purge(self, sid: str) -> int:
        """删掉某个会话的请求记录目录，返回删掉的文件数。"""
        sid = str(sid or "").strip()
        if not sid:
            return 0
        # 账本先清：目录不存在时下面提前 return，账本行会留下来接着被统计。
        self._drop_ledger_sid(sid)
        folder = self.dir / _safe_sid(sid)
        if not folder.is_dir():
            return 0
        for key in [k for k in self._names if k[0] == sid]:
            self._names.pop(key, None)
        self._name_idx.pop(sid, None)
        try:
            n = len(list(folder.iterdir()))
            shutil.rmtree(folder)
            return n
        except Exception:
            logger.exception(f"[multi-decision] 删除请求记录失败：{folder}")
            return 0

    def _snapshot_files(self) -> list:
        """所有快照文件：requests/ 根下的旧快照 + 各会话子目录里的（v4.88）。"""
        out = []
        try:
            out.extend(self.dir.glob("*.json"))
        except Exception:
            pass
        try:
            folders = [d for d in self.dir.iterdir() if d.is_dir()]
        except Exception:
            folders = []
        for folder in folders:
            try:
                out.extend(folder.glob("*.json"))
            except Exception:
                continue
        return out

    def _clear_match(self, path, only_reply: bool = False,
                     decisions_only: bool = False, trims_only: bool = False) -> bool:
        """这份快照该不该被这次清理删掉（v4.88：三类快照共用一套判定）。

        三类同目录、同命名，只能靠记录里的标记分；分类走 _kind_of 的记忆表，
        第二次起不再读文件。三个开关互斥使用（调用方只传一个），都不传 = 全删。
        """
        if not (only_reply or decisions_only or trims_only):
            return True
        try:
            st = path.stat()
        except OSError:
            return False
        kind = self._kind_of(path, st.st_size, st.st_mtime)
        if only_reply:
            return kind == "reply"
        if decisions_only:
            return kind == "decision"
        return kind == "trim"

    def _ts_of(self, path) -> float:
        """快照的 ts（记录的第一个键），读不出来退回文件 mtime。

        v4.88：只读开头 4 KB 找 "ts"，不再为了一份上百 KB 的快照整份 json.loads——
        「只清 N 天前」要扫几百份，整份解析纯属白读。
        """
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                head = fh.read(4096)
            m = re.search(r'"ts"\s*:\s*([0-9]+(?:\.[0-9]+)?)', head)
            if m:
                return float(m.group(1))
        except (OSError, ValueError):
            pass
        try:
            return float(path.stat().st_mtime)
        except OSError:
            return 0.0

    def _forget_missing_names(self) -> None:
        """把已经删掉的文件从「事件号 → 文件名」索引里摘掉。"""
        for key in [k for k in self._names
                    if not (self.dir / _safe_sid(k[0]) / self._names[k]).is_file()]:
            self._names.pop(key, None)

    def clear_session_snapshots(self, sid: str, cutoff: float | None = None) -> tuple[int, int]:
        """只清本会话的快照。目录名可能碰撞，逐份验证正文归属，绝不整目录删除。"""
        if not sid or not _safe_sid(sid):
            raise ValueError("缺少会话编号")
        folder = self.dir / _safe_sid(sid)
        if folder.is_symlink() or folder.resolve().parent != self.dir.resolve():
            raise ValueError("无效的会话目录")
        removed = skipped = 0
        if not folder.is_dir():
            return removed, skipped
        try:
            for path in folder.iterdir():
                if path.suffix != ".json" or path.is_symlink() or not path.is_file():
                    continue
                try:
                    item = json.loads(path.read_bytes())
                    if not isinstance(item, dict) or item.get("sid") != sid:
                        skipped += 1
                        continue
                    if cutoff is not None:
                        ts = float(item.get("ts") or 0)
                        if not 0 < ts < cutoff:
                            continue
                except (ValueError, TypeError, OverflowError, RecursionError):
                    skipped += 1
                    continue
                path.unlink()
                removed += 1
        finally:
            if removed:
                self._forget_missing_names()
                self._name_idx.pop(sid, None)
        return removed, skipped

    def clear_all(self, only_reply: bool = False, decisions_only: bool = False,
                  trims_only: bool = False) -> int:
        """清空所有会话的请求快照，返回删掉的文件数（用户 m13708 第 4 条）。

        v4.00（用户 m10782）：决策快照从「请求快照」里分出去了，缓存页的「回复
        快照」只该清回复那一半——only_reply=True 时留着决策快照，只删其余的。
        v4.88：裁切快照也单列一类了，only_reply 现在连裁切一起留着；
        trims_only=True 反过来只删裁切快照。

        和 purge() 的区别：**不碰** stats/requests.jsonl 这本用量账。账本是
        「最近 24 小时请求数 / 回复数」的来源，缓存设置页清缓存不该让概览
        数字凭空归零；只有删会话（purge）才连账本一起清。
        """
        removed = 0
        if not (only_reply or decisions_only or trims_only):
            # 全清：整目录删掉最快（早期版本写在 requests/ 根下的旧快照也一并算）
            try:
                loose = list(self.dir.glob("*.json"))
            except Exception:
                loose = []
            for path in loose:
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    continue
            try:
                folders = [d for d in self.dir.iterdir() if d.is_dir()]
            except Exception:
                return removed
            for folder in folders:
                try:
                    n = len(list(folder.glob("*.json")))
                except Exception:
                    n = 0
                try:
                    shutil.rmtree(folder)
                    removed += n
                except Exception:
                    logger.exception(f"[multi-decision] 清理请求记录目录失败：{folder}")
                    continue
                for key in [k for k in self._names if _safe_sid(k[0]) == folder.name]:
                    self._names.pop(key, None)
            return removed
        for path in self._snapshot_files():
            if not self._clear_match(path, only_reply=only_reply,
                                     decisions_only=decisions_only,
                                     trims_only=trims_only):
                continue
            try:
                path.unlink()
                removed += 1
            except OSError:
                continue
        if removed:
            self._forget_missing_names()
        return removed

    def clear_decisions(self) -> int:
        """只清决策快照，回复快照留着（用户 m10782：决策快照单独一类缓存）。"""
        return self.clear_all(decisions_only=True)

    def clear_trims(self) -> int:
        """只清裁切快照（v4.88：裁切快照是第 13 类缓存，能单独清）。"""
        return self.clear_all(trims_only=True)

    def clear_before(self, cutoff: float, only_reply: bool = False,
                     decisions_only: bool = False, trims_only: bool = False) -> int:
        """删掉 cutoff 之前的快照，返回删掉的文件数（用户 m21482）。

        only_reply / decisions_only / trims_only 和 clear_all 同一套口径：
        三类快照同目录，只能按记录里的标记分开。记录里的 ts 读不出来时
        用文件 mtime 兜底；都拿不到就留着，不猜。
        """
        removed = 0
        for path in self._snapshot_files():
            if not self._clear_match(path, only_reply=only_reply,
                                     decisions_only=decisions_only,
                                     trims_only=trims_only):
                continue
            ts = self._ts_of(path)
            if ts <= 0 or ts >= cutoff:
                continue
            try:
                path.unlink()
                removed += 1
            except OSError:
                continue
        if removed:
            self._forget_missing_names()
        return removed

    def snap_count(self, sid: str = "") -> int:
        """这个会话盘上还剩多少份窗口快照（v4.90，用户 m01875 第 1 条）。

        走势图标题要跟缓存表那一行「窗口快照」对得上，就得数同一批文件。前端把
        回复轮、决策轮、裁切标记拼起来数，总会因为「判定要回的决策轮不单独成柱」
        少掉几十份，所以这里直接数目录，跟缓存表同一个口径。
        """
        if not sid:
            return 0
        folder = self.dir / _safe_sid(str(sid or "").strip())
        try:
            with os.scandir(folder) as it:
                return sum(1 for ent in it if ent.name.endswith(".json"))
        except OSError:
            return 0

    def usage(self, sid: str = "") -> dict:
        """按类别数磁盘占用：回复快照 / 裁切快照 / 决策快照各多少份、几个字节。

        用户 m10782：缓存账本里这几类是几行，同目录、靠 decision_only / trim_only 区分。
        最坏情况（每会话几百份）也就读几 MB，调用方 /cache-stats 自己有 10 秒缓存。

        sid 非空时只数这个会话的子目录（用户 m22090）；根目录下的旧快照没有
        会话信息，单会话统计时不硬塞给它。
        """
        # v4.88：裁切快照单独一类——v4.78 起它有自己的份数线（跟窗口快照共用
        # windows_keep），再算进「回复快照」会让那一行显示成超上限。
        # v4.90（用户 m01133 第 2 条）：三种快照合成一个「窗口快照」概念，多给一格
        # all = 三类之和，缓存表那一行直接用它。
        out = {"reply": [0, 0], "trim": [0, 0], "decision": [0, 0], "all": [0, 0]}

        def _add(folder):
            # v4.88：scandir 一次拿全，别再逐份 path.stat()（Windows 上每次约 2ms）
            try:
                with os.scandir(folder) as it:
                    for ent in it:
                        if not ent.name.endswith(".json"):
                            continue
                        try:
                            st = ent.stat()
                        except OSError:
                            continue
                        slot = out[self._kind_of(Path(ent.path), st.st_size, st.st_mtime)]
                        slot[0] += 1
                        slot[1] += int(st.st_size or 0)
                        out["all"][0] += 1
                        out["all"][1] += int(st.st_size or 0)
            except OSError:
                return

        if sid:
            folder = self.dir / _safe_sid(str(sid or "").strip())
            try:
                _add(folder)
            except Exception:
                pass
            return {k: {"count": v[0], "bytes": v[1]} for k, v in out.items()}
        # 早期版本把快照直接写在 requests/ 根下（没有会话子目录），那些一律算回复快照
        try:
            _add(self.dir)
        except Exception:
            pass
        try:
            folders = [d for d in self.dir.iterdir() if d.is_dir()]
        except Exception:
            folders = []
        for folder in folders:
            try:
                _add(folder)
            except Exception:
                continue
        return {k: {"count": v[0], "bytes": v[1]} for k, v in out.items()}

    def list_sessions(self) -> list:
        """列出有记录的会话及各自轮数。"""
        out = []
        try:
            folders = sorted(self.dir.iterdir())
        except Exception:
            return out
        for folder in folders:
            if not folder.is_dir():
                continue
            try:
                files = sorted(folder.glob("*.json"))
            except Exception:
                continue
            if not files:
                continue
            latest = files[-1]
            try:
                ts = latest.stat().st_mtime
            except OSError:
                ts = 0
            # 目录名是转义过的（冒号换成下划线），真实 sid 要从记录里读回来，
            # 否则前端按 ":" 判断群聊/私聊会全部认错，也会和窗口状态里的 sid 对不上
            real_sid = ""
            try:
                real_sid = str(json.loads(latest.read_text(encoding="utf-8")).get("sid") or "")
            except Exception:
                real_sid = ""
            out.append({
                "sid": real_sid or folder.name,
                "dir": folder.name,
                "rounds": len(files),
                "last_ts": ts,
            })
        out.sort(key=lambda x: x["last_ts"], reverse=True)
        return out

    @staticmethod
    def _user_count_with_incoming(data: dict) -> int:
        """v3.24（用户 m45932）：老记录的 window_user 只数了框架历史，漏掉本轮输入。

        那些记录里没有 window_user_src，补上 user_prompt 里本轮 user 消息的条数
        （一条 user 里可能装着好几条群消息，按 [message_id: 数才是真实条数）。
        """
        try:
            total = int(data.get("window_user") or 0)
        except (TypeError, ValueError):
            total = 0
        if data.get("window_user_src") == "window":
            return total
        try:
            prompt = str(data.get("user_prompt") or "")
            if not prompt:
                parts = data.get("user_prompt_parts") or []
                prompt = "\n".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
            return total + max(0, prompt.count("[message_id:"))
        except Exception:
            return total

    def _row_of(self, path, data: dict, *, pbytes: int = 0, est=None,
                prefix_chars: int = 0, total_chars: int = 0,
                prefix_tokens: int = 0, total_tokens: int = 0,
                previous_name: str = "", gap_seconds=None,
                prompt_tokens_est: int = 0, prompt_estimate=None, token_est=None,
                token_basis: str = "") -> dict:
        """把一份快照文件投影成列表行（文件解析与行构造分开）。

        v4.80（2026-11-07 性能）：从 list_rounds 里拆出来，给 list_rounds_light
        的增量缓存复用。目录里留到几百份以后，轮询每 5 秒重算一次要读六百来份
        JSON；其实每次只多一份新文件。行构造抽出来后，缓存可以只按
        (文件名, mtime_ns, size) 命中，未变过的文件不再解析。
        默认值对应「轻量行」：不做前缀/命中预估，payload_bytes 取记录里写好的。
        """
        usage = record_tool_definition_usage(data)
        tools_known = bool(usage.get("tool_definition_recorded"))
        est_fields = prompt_estimate or prompt_estimate_fields(data)
        prompt_tokens_est = int(prompt_tokens_est or est_fields.get("prompt_tokens_est") or 0)
        tools_bytes = int(usage.get("tool_definition_bytes") or 0) if tools_known else 0
        pbytes_total = None
        if tools_known:
            try:
                pbase = data.get("total_estimated_bytes")
                pbase = int(pbase) if isinstance(pbase, (int, float)) else int(pbytes or data.get("payload_bytes") or 0)
                pbytes_total = pbase + tools_bytes
            except (TypeError, ValueError):
                pbytes_total = None
        return {

            "name": path.name,
            "ts": data.get("ts") or 0,
            # 用户 m53816：子代理流程是记录列表里独立的一条，行上带标记，页面据此
            # 画成另一种行；摘要只带名字/轮次/状态/步数/结果，完整过程留在它自己的详情里。
            "kind": ("subagent_flow" if is_subagent_flow_record(data) else ""),
            "subagent_flow_summary": (_flow_summary(data.get("subagent_flow"))
                                      if is_subagent_flow_record(data) else None),
            "replied": bool(data.get("replied")),
            "failed": bool(data.get("failed")),
            "outcome": data.get("outcome") or ("failed" if data.get("failed") else "replied" if data.get("replied") else "no_reply"),
            # 用户 m17492 图5/图6：别的插件通知事件触发的回调轮，前端单独显示「工具回调」。
            "notice_only": notice_only_record(data),
            "error": data.get("error") or "",
            "reply_bubbles": data.get("reply_bubbles") or 0,
            # 用户 2026-11-07：回复记录表要显示这一轮实际用的模型与渠道。
            # 这两个键是 flush 时由引擎用 extra 写进快照的；老快照没有，给空串，
            # 前端按「—」显示（后端不做迁移）。
            "reply_model": str(data.get("reply_model") or ""),
            # 用户 m00375 第 8 条：API 渠道（供应商实例名）。老快照没有这个键，给空串。
            "reply_provider": str(data.get("reply_provider") or ""),
            "reply_channel": str(data.get("reply_channel") or ""),
            # 用户 m06215：这一轮回复实际带的思考等级。老快照没有这个键就给 null，
            # 前端显示「—」；空串表示「跟随模型自己的设置」，两者要分得开。
            "reply_effort": (str(data.get("reply_effort") or "")
                             if "reply_effort" in data else None),
            # v4.85（用户 m10425 第 8 条）：回复表的「回复内容」列。老快照没有这个
            # 键，给空串，前端显示「—」。
            "reply_text": str(data.get("reply_text") or ""),
            "reply_state": _reply_choice_state(data.get("trace")),
            "subagent_spawn": _subagent_spawn_names(data.get("trace")),
            "window_size": data.get("window_size") or 0,
            "window_counted": data.get("window_counted") or 0,
            "window_total": data.get("window_total") or 0,
            # v3.22（用户 m42531）：窗口条数也分出「只数用户消息」的口径，
            # 跟走势柱一致；含 bot 的总数仍留在 window_total 里给 title 用。
            # v3.88（用户 m05012 第 2 条）：裁切快照按它自己的条数画（= 裁后）；
            # v3.87 那两批快照存的是裁前
            # 的 56 条，用 trim_after_user 兜回真实条数，柱高才一致。
            # v3.89（用户 m05321 第 1 条）：快照现在含待发，条数按它自己算
            # （trim_snapshot_user）；v3.89 以前的快照没这个键，退到
            # trim_after_user（裁后窗口、不含待发）。
            "window_user": (int(data.get("trim_snapshot_user") or 0)
                            if (data.get("trim_only") and data.get("trim_snapshot_user"))
                            else (int(data.get("trim_after_user") or 0)
                                  if (data.get("trim_only") and data.get("trim_after_user"))
                                  else self._user_count_with_incoming(data))),
            # 用户 m05832 图1：柱子跟快照标题同一个口径，扣掉【中期摘要】注入行。
            # 新记录写好了这个键；老记录没有，就从它自己的 messages 现数一遍。
            # 用户 m19791：回复快照的 window_user 已不含摘要，别再减一次。
            "window_user_chat": _chat_user_of(data),
            # v4.57（用户 m29312）：决策读的是「窗口 + 待发」。列表要能把待发那批
            # 一起报给走势柱，否则这一轮写 14、下一轮并窗后写 20，看着像中间被吞了。
            # 只有决策轮才有「窗口之外」的待发；回复轮的 incoming 已经在窗口里了，
            # 再加一遍就是重复计数。
            "window_pending_count": (
                len(data.get("incoming_messages") or [])
                if (data.get("decision_only") is True
                    or str(data.get("trigger_reason") or "") == "decision")
                else 0
            ),
            "window_pending_user": (
                _count_messages([
                    m for m in (data.get("incoming_messages") or [])
                    if str((m or {}).get("role") or "") == "user"
                ])
                if (data.get("decision_only") is True
                    or str(data.get("trigger_reason") or "") == "decision")
                else 0
            ),
            # v3.87（用户 m04715 第 1 条）：裁切快照的前后条数要带给前端，
            # 走势柱的悬停说明要用；trim_only 用来认「这不是一轮请求」。
            "trim_only": bool(data.get("trim_only")),
            **{key: data[key] for key in ("trim_status", "trim_source") if key in data},
            "trim_before": int(data.get("trim_before") or 0),
            "trim_after": int(data.get("trim_after") or 0),
            # v3.89（用户 m05321 第 1 条）：快照里有多少条是待发（悬停要写出来）
            "trim_pending_count": int(data.get("trim_pending_count") or 0),
            # v4.52：裁前裁后的计入条数 / 用户合计 / 谁触发的，悬停要用
            "trim_counted_before": int(data.get("trim_counted_before") or 0),
            "trim_counted_after": int(data.get("trim_counted_after") or 0),
            "trim_user_total_before": int(data.get("trim_user_total_before") or 0),
            "trim_user_total_after": int(data.get("trim_user_total_after") or 0),
            "trim_trigger": data.get("trim_trigger") or "",
            "trigger_reason": data.get("trigger_reason") or "",
            "trigger_count": data.get("trigger_count") or 0,
            "count_threshold": data.get("count_threshold") or 0,
            "trigger_prob": float(data.get("trigger_prob") or 0.0),
            "message_count": len(data.get("messages") or []),
            "event_id": data.get("event_id") or "",
            # v3.x（用户 2026-10-24 图4）：出错那一轮后来重试的结果补写在它自己
            # 那份记录里，列表也带出来，前端不用点开就知道这轮最后补回来没有。
            "watchdog_released": int(data.get("watchdog_released") or 0),
            "total_chars": data.get("total_chars") or 0,
            "payload_bytes": pbytes,
            "payload_bytes_including_tools": pbytes_total,
            "tool_definition_recorded": tools_known,
            "tool_definition_count": usage.get("tool_definition_count") if tools_known else None,
            "tool_definition_chars": usage.get("tool_definition_chars") if tools_known else None,
            "tool_definition_bytes": tools_bytes if tools_known else None,
            "tool_definition_tokens_raw": usage.get("tool_definition_tokens_raw") if tools_known else None,
            "tool_definition_tokens_est": est_fields.get("tool_definition_tokens_est") if tools_known else None,
            **payload_metrics(data),
            # est_hit 为旧客户端保留；数值含义仍是 JSON 字符比例。
            "est_hit": est,
            "prefix_reuse_percent": est,
            "prefix_reuse_chars": prefix_chars,
            "prefix_reuse_total_chars": total_chars,
            "prefix_reuse_tokens": prefix_tokens,
            "prefix_reuse_total_tokens": total_tokens,
            # v5.x（用户 m12441）：按 token 份额算的命中预估（百分比）。上面那几列字符
            # 比例仍保留作诊断，但页面上的「预估」改用这一列，图片按张折算。
            "token_prefix_percent": token_est,
            "token_prefix_basis": token_basis,
            # v5.x（用户 m11874）：消息条数口径的前缀比例。字符比例在带图轮偏高
            # （图片是 token 但 0 字符），命中预估要拿它做第二把尺子。
            "cache_prefix_len": int(data.get("cache_prefix_len") or 0),
            "cache_series_len": int(data.get("cache_series_len") or 0),
            # v4.87（用户 m13442 第 2 条）：完整 prompt 的 token 估计（文本 + 图片）。
            # 中转不回报 cached 时，前端拿它当分母反推命中。
            "prompt_tokens_est": prompt_tokens_est,
            "prompt_tokens_est_total": est_fields.get("prompt_tokens_est_total"),
            "prompt_tokens_est_legacy": est_fields.get("prompt_tokens_est_legacy"),
            "prompt_tokens_est_basis": est_fields.get("prompt_tokens_est_basis") or "legacy_text_v1",
            # v3.52（用户 m07864 第 4 条）：本轮新消息里带了几张图。
            # 命中预估要按「这张图是不是这轮刚加的」折算成不参与缓存的 token。
            "incoming_image_count": _count_image_parts(data.get("incoming_with_native") or []),
            "prefix_reuse_previous": previous_name,
            "gap_from_previous": gap_seconds,
            "prefix_reuse_basis": "request_record_json_characters",
            "prefix_reuse_is_token_prediction": False,
            # v3.66（用户 m19536 第 6 条）：这一轮的轨迹就写在同一份文件里，
            # 顺手带出来给 /requests 用——原来每行还要按 event_id 把整目录
            # 重扫一遍（read_by_event 最坏 100 份），等于读两遍 14 MB。
            # 读接口返回前 pop 掉，不进响应体。
            # v3.91（用户 m05749）：进阶决策的快照。它不是一轮请求，页面上
            # 要单独开一个「决策记录」页签，所以把结论与用量一并带出去。
            "decision_only": bool(data.get("decision_only")),
            "decision_reply": bool(data.get("decision_reply")),
            **({"sticker_status": data["sticker_status"],
                "sticker_detail": str(data.get("sticker_detail") or "")[:500]}
               if data.get("sticker_status") in ("sent", "failed", "unknown") else {}),
            "smart_trim_forced": data.get("smart_trim_forced") is True,
            "decision_reason": data.get("decision_reason") or "",
            # v4.11（用户 m17596 第 6 条）：这一轮是不是决策判出来的。前端
            # 触发列靠它把标签换成「决策触发」，原来只写进快照、没带到
            # /requests 的行里，页面上一直没生效。
            "decision_passed": bool(data.get("decision_passed")),
            "decision_say": data.get("decision_say") or "",
            "decision_source": data.get("decision_source") or "",
            "decision_model": data.get("decision_model") or "",
            # 用户 m06215：决策这一轮实际带的思考等级（老快照没有这个键就给 null）。
            "decision_effort": ((data.get("decision_effort") or "")
                                if "decision_effort" in data else None),
            # 用户 m00375 第 8 条：走第三方接口时决策模型只有模型名，渠道要另标。
            # 只带 backend 这一个短字段，不把整块 jev 塞进列表。
            "decision_backend": str((data.get("decision_jev") or {}).get("backend") or "")
            if isinstance(data.get("decision_jev"), dict) else "",
            "decision_via": data.get("decision_via") or "",
            "decision_attempts": int(data.get("decision_attempts") or 0),
            # 用户 m07898：决策行也带本轮各模型的真实报错（主模型失败切备用时要能看出
            # 为什么换；老快照没有这个键就按空列表，页面照旧显示）。
            "model_errors": [
                {"model": str(e.get("model") or ""),
                 "via": str(e.get("via") or ""),
                 "error": str(e.get("error") or "")[:300]}
                for e in (data.get("model_errors") or []) if isinstance(e, dict)
            ],
            "decision_elapsed": float(data.get("decision_elapsed") or 0.0),
            # 用户 m05124 第 8 条：决策轮的防抖等待（触发 → 真正开始判）。
            "decision_debounce": float(data.get("decision_debounce") or 0.0),
            "decision_tools": list(data.get("decision_tools") or []),
            # v4.39（用户 m20816）：决策行带上「看图几张」，页面明细里能直接看到
            # 这一轮模型到底有没有把图收到。
            "decision_images": list(data.get("decision_images") or []),
            "decision_image_count": int(data.get("decision_image_count") or 0),
            "decision_images_fallback": bool(data.get("decision_images_fallback")),
            "decision_images_fallback_error": str(data.get("decision_images_fallback_error") or "")[:300],
            "decision_upstream_busy": bool(data.get("decision_upstream_busy")),
            "decision_images_fallback_attempts": int(data.get("decision_images_fallback_attempts") or 0),
            # v3.94（用户 m08398 图7/图8）：决策行也要跟回复记录一样给出
            # token（入/出）与缓存命中，决策表才能照抄回复表的列。
            "input_tokens": int(data.get("input_tokens") or 0),
            "output_tokens": int(data.get("output_tokens") or 0),
            "cached_tokens": int(data.get("cached_tokens") or 0),
            # v5.x（用户 m12891）：这一轮上游有没有真的回报缓存命中。None = 老记录，
            # 页面按模型全历史兜底判（见 main.py 的 _cache_silent_models）。
            "cache_reported": _cache_reported_of(data),
            "decision_system_names": list(data.get("decision_system_names") or []),
            "_trace": data.get("trace") if isinstance(data.get("trace"), dict) else None,
            # 用户 m02159 图6：模型写了话但没按 <msg> 包起来 → 这一轮算「未回复」。
            "reply_unwrapped": _unwrapped_reply(data.get("trace")),
        }
    def list_rounds(self, sid: str, limit: int = 20) -> list:
        """列出某会话最近几轮的摘要（不含完整消息，避免一次传太大）。

        v5.x（用户 m26664 性能）：按 (文件名, mtime_ns, size) 增量缓存每一行的
        计算结果。以前每落一份新快照，整批（最多 1000 份）都要重新解析、重算
        前缀与 token 估算——回复记录页每 5 秒轮询一次，等于每 5 秒重读几十 MB，
        页面就「点开要加载好一会、新回复要等好一会才出来」。现在只有新落的那
        一份要算，其余直接复用上次算好的行。
        """
        try:
            limit = max(1, min(int(limit or 20), 1000))
        except (TypeError, ValueError):
            limit = 20
        folder = self.dir / _safe_sid(sid)
        try:
            entries = []
            for ent in os.scandir(folder):
                if not ent.name.endswith(".json"):
                    continue
                try:
                    st = ent.stat()
                except OSError:
                    continue
                entries.append((ent.name, st.st_mtime_ns, st.st_size))
        except Exception:
            return []
        entries.sort(key=lambda x: x[0], reverse=True)
        # 多读一轮，为本页最老记录也提供同会话上一轮的字符前缀比较。
        entries = entries[: limit + 1]
        cache = self._rounds_row_cache.setdefault(sid, {})
        metas = self._rounds_meta_cache.setdefault(sid, {})
        rows: list = [None] * len(entries)
        # 从最老往新算：每行都要拿「上一轮」的投影做前缀比较，倒着走时上一轮
        # （更老的那份）已经算完，不必为了比较再解析一遍。
        for idx in range(len(entries) - 1, -1, -1):
            name, mtime_ns, size = entries[idx]
            key = (name, mtime_ns, size)
            row = cache.get(key)
            if row is not None:
                # 窗口变深了：这一行当初在窗口末尾、没得比，现在后面有上一轮了，
                # 得重算一次（否则命中预估永远停在「—」）。
                meta = metas.get(key)
                if meta is not None and not meta.get("same") and idx + 1 < len(entries):
                    row = None
            if row is None:
                try:
                    # 用户 m26664：直接喂字节给 json，省掉一次整份解码（实测快一倍）。
                    data = json.loads((folder / name).read_bytes())
                except Exception:
                    continue
                row = self._round_row(folder, folder / name, data, entries, idx, metas)
                cache[key] = row
            rows[idx] = row
        out = [r for r in rows if r is not None][:limit]
        # 被裁掉的旧文件不再占内存（留一点余量，别每轮都重建字典）。
        if len(cache) > len(entries) * 2 + 50:
            alive = {(n, m, z) for n, m, z in entries}
            self._rounds_row_cache[sid] = {k: v for k, v in cache.items() if k in alive}
            self._rounds_meta_cache[sid] = {k: v for k, v in metas.items() if k in alive}
        return [dict(x) for x in out]

    def _round_row(self, folder, path, data: dict, entries: list, idx: int,
                   metas: dict) -> dict:
        """算一行「重摘要」（带前缀复用与命中预估）。

        entries 是从新到旧的 (文件名, mtime_ns, size)，idx 是本行位置，上一轮在
        更老的那一侧。算完顺手把本行的投影与 outcome 记进 metas，给更新的一行用。
        """
        name, mtime_ns, size = entries[idx]
        cur_outcome = _outcome_of(data)
        pbytes = data.get("payload_bytes") or 0
        if not pbytes:
            try:
                pbytes = len(
                    json.dumps(
                        data.get("assembled") or data.get("messages") or [],
                        ensure_ascii=False,
                    ).encode("utf-8")
                )
            except Exception:
                pbytes = 0
        est = None
        prefix_chars = total_chars = 0
        prefix_tokens = total_tokens = 0
        previous_name = ""
        gap_seconds = None
        cur_flat = _flat_of(data)
        usage_cur = record_tool_definition_usage(data)
        prev = self._prev_meta(folder, entries, idx, metas, cur_outcome)
        metas[(name, mtime_ns, size)] = {
            "flat": cur_flat,
            "ts": data.get("ts") or 0,
            "outcome": cur_outcome,
            "flow": is_subagent_flow_record(data),
            "tool_sig": (usage_cur.get("tool_definition_signature")
                         if usage_cur.get("tool_definition_recorded") else None),
            # 有没有找到「同类」的上一轮。只找到兜底那一份时，窗口一变深就可能
            # 冒出真正的同类，所以这种行下次要重算。
            "same": prev is not None and prev[1].get("outcome") == cur_outcome,
        }
        prompt_estimate = prompt_estimate_fields(data, cur_flat)
        prompt_tokens_est = prompt_estimate["prompt_tokens_est"]
        token_est, token_basis = _token_share_estimate(
            self._series_of(data), data, prev[1] if prev is not None else None)
        if prev is not None:
            prev_name, prev_meta = prev
            if cur_flat:
                total_chars = len(cur_flat)
                prefix_chars = _common_prefix_len(cur_flat, prev_meta.get("flat") or "")
                previous_name = prev_name
                try:
                    gap_seconds = int((data.get("ts") or 0) - (prev_meta.get("ts") or 0))
                except (TypeError, ValueError):
                    gap_seconds = None
                est = round(prefix_chars * 100.0 / total_chars, 1)
                total_tokens = _approx_tokens(cur_flat)
                prefix_tokens = _approx_tokens(cur_flat[:prefix_chars])
        return self._row_of(
            path, data, pbytes=pbytes, est=est, prefix_chars=prefix_chars,
            total_chars=total_chars, prefix_tokens=prefix_tokens,
            total_tokens=total_tokens, previous_name=previous_name,
            gap_seconds=gap_seconds, prompt_tokens_est=prompt_tokens_est,
            prompt_estimate=prompt_estimate, token_est=token_est, token_basis=token_basis,
        )

    def _prev_meta(self, folder, entries: list, idx: int, metas: dict,
                   cur_outcome: str):
        """上一轮（更老那一侧第一份同 outcome 的记录）的 (文件名, meta)。

        找不到同类就退回紧挨着的那一份，跟以前 records[idx + 1] 的口径一致。
        """
        fallback = None
        for k in range(idx + 1, len(entries)):
            name, mtime_ns, size = entries[k]
            key = (name, mtime_ns, size)
            meta = metas.get(key)
            if meta is None:
                try:
                    data = json.loads((folder / name).read_bytes())
                except Exception:
                    continue
                usage_prev = record_tool_definition_usage(data)
                meta = {"flat": _flat_of(data), "ts": data.get("ts") or 0,
                        "outcome": _outcome_of(data),
                        "flow": is_subagent_flow_record(data),
                        "tool_sig": (usage_prev.get("tool_definition_signature")
                                     if usage_prev.get("tool_definition_recorded") else None)}
                metas[key] = meta
            # 子代理流程那条记录不是一轮请求：既不当同类，也不当兜底基准，
            # 否则下一轮的命中预估会拿它的空投影去比，算出 0%（用户 m53816）。
            if meta.get("flow"):
                continue
            if fallback is None:
                fallback = (name, meta)
            if meta.get("outcome") == cur_outcome:
                return (name, meta)
        return fallback

    def _rounds_sig(self, sid: str) -> tuple:
        """目录指纹：文件数 + 最新修改时间（纳秒）。用来判断摘要缓存要不要重算。"""
        folder = self.dir / _safe_sid(sid)
        try:
            entries = list(os.scandir(folder))
        except Exception:
            return (0, 0)
        newest = 0
        for ent in entries:
            try:
                mtime = ent.stat().st_mtime_ns
            except Exception:
                continue
            if mtime > newest:
                newest = mtime
        return (len(entries), newest)

    def records_sig(self, sid: str) -> tuple:
        """对外暴露的目录指纹（文件数 + 最新 mtime_ns），给记录页每秒探测用。

        用户 m3394 图2：记录页原来每 5 秒整轮拉一次正文，新记录最坏要等 5 秒多才
        出现。前端改成每秒问一次这个指纹，变了才拉正文；这里只 scandir 一次目录，
        不读文件内容。
        """
        return self._rounds_sig(sid)

    def list_rounds_cached(self, sid: str, limit: int = 20, light: bool = False) -> list:
        """list_rounds 的缓存版：目录指纹没变就直接复用上次算好的摘要行。

        只给读接口用。写盘（flush / purge / clear_all）会改目录指纹（文件数或
        最新修改时间变），下一次读自然重建，不需要手动失效。
        返回浅拷贝：调用方会 pop 掉 _trace、往里补 token 字段，不能弄脏缓存。

        v4.80（2026-11-07 性能）：light=True 走 list_rounds_light —— 按文件指纹
        增量解析，只给走势图/列表用；它不做前缀预估那几列，别拿去渲染命中率。
        """
        if light:
            return self.list_rounds_light(sid, limit)
        try:
            limit = max(1, min(int(limit or 20), 1000))
        except (TypeError, ValueError):
            limit = 20
        # v4.80：决策快照加深后一页可能要 300 份，缓存一次算到调用方要的深度，
        # 下次要得更浅就直接切片（原来固定算 200，决策页永远看不到第 201 份）。
        need = max(200, limit)
        sig = self._rounds_sig(sid)
        hit = self._rounds_cache.get(sid)
        if hit is not None and hit[0] == sig and hit[1] >= limit:
            rows = hit[2]
        else:
            rows = self.list_rounds(sid, need)
            self._rounds_cache[sid] = (sig, need, rows)
        return [dict(x) for x in rows[:limit]]

    def list_rounds_light(self, sid: str, limit: int = 20) -> list:
        """light 版摘要行：按 (文件名, mtime_ns, size) 增量解析，只算轻量几列。

        v4.80（2026-11-07 性能）：/requests 与 /decision-rounds 的走势图分支每 5 秒
        各拉一次，目录里已有六百来份快照时，重算一次要读几十 MB JSON；而每次轮询
        实际只多一份新文件。这里把每份文件的投影行缓存起来，只解析新增/改写过的那份。
        行里不带 _trace、前缀复用与「命中预估」——这些要么调用方会 pop，要么需要拿
        同类上一份的完整投影做比较，属于非轻量路。
        """
        try:
            limit = max(1, min(int(limit or 20), 1000))
        except (TypeError, ValueError):
            limit = 20
        folder = self.dir / _safe_sid(sid)
        try:
            entries = []
            for ent in os.scandir(folder):
                if not ent.name.endswith(".json"):
                    continue
                try:
                    st = ent.stat()
                except OSError:
                    continue
                entries.append((ent.name, st.st_mtime_ns, st.st_size))
        except Exception:
            return []
        entries.sort(key=lambda x: x[0], reverse=True)
        entries = entries[:limit]
        cache = self._light_cache.setdefault(sid, {})
        rows = []
        for name, mtime_ns, size in entries:
            key = (name, mtime_ns, size)
            row = cache.get(key)
            if row is None:
                try:
                    data = json.loads((folder / name).read_text(encoding="utf-8"))
                except Exception:
                    continue
                est_fields = prompt_estimate_fields(data)
                row = self._row_of(
                    folder / name, data,
                    prompt_tokens_est=est_fields["prompt_tokens_est"],
                    prompt_estimate=est_fields,
                )
                cache[key] = row
            rows.append(dict(row))
        # 被裁掉的旧文件不再占内存（留一点余量，别每轮都重建字典）。
        if len(cache) > len(entries) * 2 + 50:
            alive = {(n, m, z) for n, m, z in entries}
            self._light_cache[sid] = {k: v for k, v in cache.items() if k in alive}
        return rows

    def read_round(self, sid: str, name: str) -> Optional[dict]:
        """读取一轮的完整记录。name 必须是纯文件名，防止路径穿越。"""
        safe_name = Path(str(name)).name
        if not safe_name.endswith(".json"):
            return None
        path = self.dir / _safe_sid(sid) / safe_name
        try:
            if not path.is_file():
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                # 旧文件零回写：只在返回的副本上补算已有 tool_definition_calls 的统计。
                usage = record_tool_definition_usage(data)
                if usage.get("tool_definition_recorded") and not data.get("tool_definition_recorded"):
                    data.update(usage)
            return data
        except Exception:
            logger.exception("[multi-decision] 读取请求记录失败")
            return None

    def last_snapshot(self, sid: str, *, skip_trim: bool = False) -> Optional[dict]:
        """最近一轮请求时发给模型的历史快照。

        仅供既有行校对和记录查询，不用于恢复空窗口。
        skip_trim=True 时跳过裁切快照（trim_only）：裁切记录不是一次请求，
        实时窗要用最近一次真实请求核对回复组装，不能被它顶替。
        """
        folder = self.dir / _safe_sid(sid)
        try:
            files = sorted(folder.glob("*.json"), reverse=True)
        except Exception:
            return None
        if not files:
            return None
        for path in files:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            # 用户 m53816：子代理流程那条记录不是一次请求，不能顶替「最近一轮」——
            # 它没有 messages，顶上去上下文页一打开就是空的。
            if is_subagent_flow_record(data):
                continue
            if skip_trim and data.get("trim_only") is True:
                continue
            return {
                "name": path.name,
                "ts": data.get("ts") or 0,
                "messages": data.get("messages") or [],
                "window_size": data.get("window_size") or 0,
                "window_total": data.get("window_total") or 0,
            }
        return None

    def discard(self, sid: str) -> None:
        for key in list(self._pending):
            if key[0] == sid:
                self._pending.pop(key, None)
        for key in [k for k in self._names if k[0] == sid]:
            self._names.pop(key, None)
        self._name_idx.pop(sid, None)

    def shutdown(self) -> None:
        self._pending.clear()

    # --------------------------------------------------------- 24 小时计数账本

    @staticmethod
    def _round_key(sid: str, event_id: str, ts) -> tuple:
        """账本行与请求文件对同一轮的共同身份：有事件号用事件号，否则用时刻。"""
        eid = str(event_id or "")
        if eid:
            return (str(sid or ""), eid)
        try:
            return (str(sid or ""), "ts:%.3f" % float(ts or 0.0))
        except (TypeError, ValueError):
            return (str(sid or ""), "ts:0.000")

    def write_orphan_failure(self, sid: str, record: dict) -> str:
        """写一条「这一轮连请求都没发出去」的失败记录（用户 m38360）。

        看门狗超时和「等消息就绪超时」这两条路上，event_id 还是空的：轮一开始
        就把它清空了（防上一轮的号串进来），要等请求真正发出去才绑定。以前
        _watchdog_record_failure 见 eid 为空直接 return、flush 又要求先 stage 过，
        于是这种轮在请求记录、账本、决策记录里全都不存在，页面上看着「什么都没
        发生」，实际白占了一整轮。这里绕过 stage 直接落一份最小记录：
        outcome=failed 加 no_request 标记，账本照常算一轮（成功率要算上它）。
        """
        sid = str(sid or "")
        rec = dict(record or {})
        if not isinstance(rec.get("ts"), (int, float)):
            rec["ts"] = time.time()
        rec["sid"] = sid
        rec["failed"] = True
        rec["outcome"] = "failed"
        rec.setdefault("event_id", "")
        return str(self._save_round(sid, rec, ledger=True) or "")

    def _append_ledger(self, sid: str, record: dict) -> None:
        """把这一轮的计数追加进账本。写不进去只记日志：卡片不能因为账本坏掉就报错。"""
        if not self.enabled:
            return
        try:
            raw_ts = record.get("ts")
            ts = round(float(raw_ts) if isinstance(raw_ts, (int, float)) else 0.0, 3)
            outcome = str(record.get("outcome") or "")
            row = {
                "ts": ts,
                # 归一后的会话 id（带冒号，跟消息日志口径一致），不是目录名
                "sid": str(record.get("sid") or sid or ""),
                "event_id": str(record.get("event_id") or ""),
                "root": str(record.get("root_event_id") or record.get("retry_root") or ""),
                "replied": bool(record.get("replied") or outcome == "replied"),
                "failed": bool(record.get("failed") or outcome in ("failed", "error")
                               or record.get("error")),
                # 用户 m17492 图5/图6：通知回调轮不进 24 小时统计，账本里标一笔。
                "notice": bool(record.get("notice_only") or outcome == "notice"),
            }
            self.ledger.parent.mkdir(parents=True, exist_ok=True)
            with self._ledger_lock:
                with self.ledger.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            self._ledger_cache = None
            self._trim_ledger()
        except Exception:
            logger.debug("[multi-decision] 写请求账本失败", exc_info=True)

    def _rewrite_ledger(self, lines: list) -> None:
        """整份重写账本（临时文件 + 原子替换），顺手让读缓存失效。"""
        self._ledger_cache = None
        if not lines:
            try:
                self.ledger.unlink()
            except OSError:
                pass
            return
        tmp = self.ledger.with_suffix(self.ledger.suffix + ".tmp")
        try:
            self.ledger.parent.mkdir(parents=True, exist_ok=True)
            with tmp.open("w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
            tmp.replace(self.ledger)
        except Exception:
            logger.debug("[multi-decision] 重写请求账本失败", exc_info=True)
            try:
                tmp.unlink()
            except OSError:
                pass

    def _trim_ledger(self) -> None:
        """按天滚动清理（每小时最多跑一次）：账本不该无限长。"""
        now = time.time()
        if now - self._ledger_trim_at < 3600:
            return
        self._ledger_trim_at = now
        cutoff = now - LEDGER_KEEP_DAYS * 86400
        try:
            lines = self.ledger.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        keep, dropped = [], 0
        for line in lines:
            text = line.strip()
            if not text:
                continue
            try:
                ts = float(json.loads(text).get("ts") or 0.0)
            except Exception:
                dropped += 1  # 坏行一并丢掉
                continue
            if ts < cutoff:
                dropped += 1
                continue
            keep.append(text)
        if dropped:
            self._rewrite_ledger(keep)

    def _drop_ledger_sid(self, sid: str) -> None:
        """删会话时把它的账本行一起清掉，否则统计会把删掉的会话接着算进去。"""
        sid = str(sid or "")
        if not sid:
            return
        try:
            lines = self.ledger.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        keep, dropped = [], 0
        for line in lines:
            text = line.strip()
            if not text:
                continue
            try:
                row_sid = str(json.loads(text).get("sid") or "")
            except Exception:
                dropped += 1
                continue
            if row_sid == sid:
                dropped += 1
                continue
            keep.append(text)
        if dropped:
            self._rewrite_ledger(keep)

    def _ledger_rows(self) -> list:
        """账本行（按文件 mtime+size 缓存：5 秒一次轮询不必反复解析）。"""
        try:
            st = self.ledger.stat()
        except OSError:
            return []
        stamp = (st.st_mtime_ns, st.st_size)
        cached = self._ledger_cache
        if cached and cached[0] == stamp:
            return cached[1]
        rows = []
        try:
            text = self.ledger.read_text(encoding="utf-8")
        except OSError:
            return []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue  # 坏行跳过就好
            if not isinstance(row, dict):
                continue
            try:
                ts = float(row.get("ts") or 0.0)
            except (TypeError, ValueError):
                continue
            sid = str(row.get("sid") or "")
            event_id = str(row.get("event_id") or "")
            rows.append({
                "ts": ts,
                "sid": sid,
                "event_id": event_id,
                "root": str(row.get("root") or ""),
                "replied": bool(row.get("replied")),
                "failed": bool(row.get("failed")),
                "notice": bool(row.get("notice")),
                "key": self._round_key(sid, event_id, ts),
            })
        self._ledger_cache = (stamp, rows)
        return rows

    # ------------------------------------------------------- 概览卡统计（v3.46）

    def _window_rows(self, hours: int = 24, retry_events=None) -> list:
        """最近 hours 小时里每一轮一行（只读）：账本优先、请求文件补历史，同一轮只算一次。

        v3.48（用户 2026-10-24 第 1 条）：stats_recent 和 24 小时合并口径
        （state/round_stats.py）要的是同一份「窗口内逐轮」清单，抽出来共用，
        别让两边各扫一遍盘、各写一套去重。

        返回 [{sid, ts, event_id, root, replied, failed, retried}]。
        容错是硬要求：坏 json 跳过、目录不存在返回空、绝不抛——这是给 5 秒轮询的
        /overview 用的，一条坏记录不该让整张卡片打红。
        """
        rows = []
        try:
            hours = max(1, int(hours or 24))
        except (TypeError, ValueError):
            hours = 24
        retry_set = set()
        try:
            retry_set = {str(e) for e in (retry_events or ()) if e}
        except TypeError:
            retry_set = set()
        start = time.time() - hours * 3600

        def _row(sid, ts, replied, failed, event_id, root, notice=False) -> dict:
            eid = str(event_id or "")
            root_id = str(root or "")
            return {
                "sid": str(sid or ""),
                "ts": ts,
                "event_id": eid,
                "root": root_id,
                "replied": bool(replied),
                "failed": bool(failed),
                "notice": bool(notice),
                # 重试轮两条路认：retry_history 链路里的事件号，或记录自带 root_event_id
                "retried": bool((eid and eid in retry_set)
                                or (root_id and eid and root_id != eid)),
            }

        seen = set()
        # ① 先读账本：它不受 keep 截断，一天跑多少轮就记多少轮。
        for row in self._ledger_rows():
            if row["ts"] < start:
                continue
            seen.add(row["key"])
            rows.append(_row(row["sid"], row["ts"], row["replied"], row["failed"],
                             row["event_id"], row["root"], row.get("notice")))
        # ② 再用请求文件补账本上线前的历史；同一轮（同一个 key）只算一次。
        try:
            folders = list(self.dir.glob("*"))
        except Exception:
            return rows
        for folder in folders:
            try:
                if not folder.is_dir():
                    continue
            except OSError:
                continue
            try:
                files = list(folder.glob("*.json"))
            except Exception:
                continue
            for path in files:
                # 记录里的 ts 是 stage（真发请求）时刻，flush 落盘只会更晚，
                # 所以文件 mtime 一定不早于 ts：mtime 已早于窗口起点的文件直接跳过，
                # 不必把几十上百 KB 的 assembled 消息读进内存（24 小时能上千份）。
                try:
                    if path.stat().st_mtime < start:
                        continue
                except OSError:
                    continue
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    continue  # 坏 json、正被写的文件：跳过这一条就够
                if not isinstance(data, dict):
                    continue
                ts = data.get("ts")
                if isinstance(ts, bool) or not isinstance(ts, (int, float)):
                    try:
                        ts = path.stat().st_mtime  # 老记录没有 ts，就按落盘时间算
                    except OSError:
                        ts = 0
                if ts < start:
                    continue
                outcome = str(data.get("outcome") or "")
                # 失败三选一：显式 failed 标记 / outcome 落在失败态 / 带 error 文本
                failed = bool(data.get("failed") or outcome in ("failed", "error")
                              or data.get("error"))
                event_id = str(data.get("event_id") or "")
                root = str(data.get("root_event_id") or data.get("retry_root") or "")
                key = self._round_key(str(data.get("sid") or folder.name), event_id,
                                      data.get("ts"))
                if key in seen:
                    continue  # 账本里已经有这一轮
                seen.add(key)
                rows.append(_row(str(data.get("sid") or folder.name), ts,
                                 bool(data.get("replied") or outcome == "replied"),
                                 failed, event_id, root, notice_only_record(data)))
        return rows

    def recent_round_rows(self, hours: int = 24, retry_events=None) -> list:
        """最近 hours 小时每一轮的极简形状（只读），给 state/round_stats.merge_rounds 用。

        v3.48（用户 2026-10-24 第 1 条）：概览卡顶上一排数字要一份 24 小时全量口径，
        消息日志的 round_end 与这里的逐轮记录按 event_id 合并。字段只留计数需要的
        那几个（v4.9x 加了 notice：别的插件的通知回调轮不进统计），别把整份
        assembled 消息带出去。
        """
        return [
            {
                "event_id": row["event_id"],
                "sid": row["sid"],
                "ts": row["ts"],
                "replied": row["replied"],
                "failed": row["failed"],
                "retried": row["retried"],
                "notice": bool(row.get("notice")),
            }
            for row in self._window_rows(hours, retry_events)
        ]

    def stats_recent(self, hours: int = 24, retry_events=None) -> dict:
        """最近 hours 小时的请求记录里：总轮数 / 失败条数 / 有回复条数 / 重试轮条数 / 真不回复条数。

        为什么另起一个口径：概览卡「最近24小时请求」原先吃的是
        decision_log.stats_recent(24)，那边只数 result=="round_end"（结算）事件，
        而看门狗强制释放、请求异常终止的那些轮根本没机会写 round_end，
        failed / retried 就永远 0，卡片于是假成「成功率 100%」（用户 2026-10-24 图6）。
        真实失败只留在请求记录里——engine 落盘时写的是
        failed=True / outcome="failed" / error="投递后 180 秒没有任何结算"。
        重试轮要对着 retry_history.json 的链路认（events[1:] 才是重试出来的轮），
        调用方把 RetryHistory.retry_events() 传进来即可。

        容错是硬要求：坏 json 跳过、目录不存在返回全 0、绝不抛——
        这是给 5 秒轮询的 /overview 用的，一条坏记录不该让整张卡片打红。

        v3.48：逐轮清单抽到 _window_rows（24 小时合并口径共用），这里只负责计数，
        返回字段一个没动。
        """
        out = {"rounds": 0, "failed": 0, "replied": 0, "retried": 0, "silent": 0}
        for row in self._window_rows(hours, retry_events):
            # 用户 m17492 图5/图6：别的插件的工具完成通知不是一轮聊天请求，
            # 不计进「最近 24 小时」的轮数与成功率。
            if row.get("notice"):
                continue
            out["rounds"] += 1
            if row["failed"]:
                out["failed"] += 1
            if row["replied"]:
                out["replied"] += 1
            elif not row["failed"]:
                # v3.47（用户 2026-10-24 第 2 条）：既没回复也没失败的轮才是
                # 「真不回复」；失败轮不是不回复，失败但有回复的轮只算 replied。
                out["silent"] += 1
            if row["retried"]:
                out["retried"] += 1
        return out

    # ------------------------------------------------- 决策次数（概览卡）

    def decision_stats(self, hours: int = 24) -> dict:
        """最近 hours 小时里决策快照跑了几次、其中判「要回」几次（只读）。

        概览条要在「平均回复间隔」右边摆一格「最近24小时决策」，这个数别处拿不到：
        决策轮不是一次请求，write_decision_snapshot 走的是 ledger=False，
        压根不进 requests 账本，只能自己数盘上的决策快照。

        口径：
        - 决策快照与回复快照同目录（requests/<sid>/<毫秒时间戳>.json），靠记录里的
          decision_only 认，回复快照一条都不数；
        - 时间用记录里的 ts（决策那一刻的秒级 float），老记录没有 ts 就按文件名
          （毫秒）换算，再不行用落盘 mtime；
        - 文件 mtime 一定不早于 ts（判定完才落盘），mtime 已早于窗口起点的直接
          stat 掉、不读盘——几百份快照里大半能这样省掉。
        返回 {"rounds", "reply", "silent", "failed", "sids"}：rounds=决策次数、
        reply=其中判要回、silent=判定不回、failed=判定调用本身失败、
        sids=涉及几个会话。

        容错是硬要求：坏 json、目录不存在、单个文件读失败都只跳过、绝不抛——
        这是给 5 秒轮询的 /overview 用的，一条坏记录不该让整张卡片打红。
        """
        out = {"rounds": 0, "reply": 0, "silent": 0, "failed": 0, "sids": 0}
        try:
            hours = max(1, int(hours or 24))
        except (TypeError, ValueError):
            hours = 24
        start = time.time() - hours * 3600
        ts_re = re.compile(r'"ts"\s*:\s*([0-9]+(?:\.[0-9]+)?)')

        def _flag(text: str, key: str) -> bool:
            # json.dumps(indent=2) 的写法是 '"key": true'；紧凑写法也认一份，
            # 免得哪天 dump 参数一换这里就全数成 0。
            return ('"%s": true' % key) in text or ('"%s":true' % key) in text

        try:
            folders = list(self.dir.glob("*"))
        except Exception:
            return out
        sids = set()
        for folder in folders:
            try:
                if not folder.is_dir():
                    continue
            except OSError:
                continue
            try:
                files = list(folder.glob("*.json"))
            except Exception:
                continue
            for path in files:
                try:
                    st = path.stat()
                except OSError:
                    continue
                if st.st_mtime < start:
                    continue
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if not _flag(text, "decision_only"):
                    continue
                ts = 0.0
                m = ts_re.search(text[:2000])
                if m:
                    try:
                        ts = float(m.group(1))
                    except (TypeError, ValueError):
                        ts = 0.0
                if not ts:
                    try:
                        ts = int(path.stem) / 1000.0
                    except (TypeError, ValueError):
                        ts = st.st_mtime
                if ts < start:
                    continue
                out["rounds"] += 1
                if _flag(text, "failed"):
                    out["failed"] += 1
                elif _flag(text, "decision_reply"):
                    out["reply"] += 1
                else:
                    # 既没判要回、也没失败 = 判定不回
                    out["silent"] += 1
                sids.add(str(folder.name or ""))
        out["sids"] = len(sids)
        return out
