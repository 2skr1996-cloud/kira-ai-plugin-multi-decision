"""窗口管理器：采集 → 快照 → 裁切。

铁律：只有「真空闲」才裁切。空闲判定由决策引擎提供
（没有 agent 在跑 + 队列为空 + 没有抖动计时器），这里只负责在
被允许的那一刻做裁切动作。
"""

from __future__ import annotations

import base64
import contextvars
import copy
import hashlib
import io
import json
import math
import mimetypes
import os
import re
import shutil
import stat
import sys
import functools
import types
import time
from difflib import SequenceMatcher
from html import escape
from pathlib import Path
from typing import Any, List, Optional
from urllib.parse import urlparse

from core.logging_manager import get_logger

from ..state.image_labels import (ImageLabel, LABEL_RE as _LABEL_TEXT_RE,
                                  STICKER_LABEL_RE as _STICKER_LABEL_RE,
                                  split_own_image_placeholders)
from ..state.sids import normalize_sid
from .buffer import (WindowState, clone_message, drop_tool_rounds, ids_of,
                     fingerprint,
                     merge_framework_messages, merge_trusted_messages,
                     split_emoji_marks)
from .burst_images import (BURST_HINT_RE, BURST_LIMIT, burst_hint, materialize_burst_images, plan_burst,
                          is_link_image_burst_skip, sender_key_of, strip_burst_hint, merge_image_bursts)
from .split import (direct_image_slots, expand_packed_messages, regroup_images,
                    native_message_copies, strip_own_image_placeholders,
                    with_owned_images, mention_results, normalize_mention_content,
                    self_at_names_in_text)
from .trim import (
    clean_orphans,
    count_messages,
    count_user_messages,
    trim_assistant_groups,
    trim_by_count,
    trim_image_groups,
    weight_of,
)

try:  # 测试桩里没有这个模块，退回 dict
    from core.agent.message import OpenAIMessage
except Exception:  # pragma: no cover
    OpenAIMessage = None

logger = get_logger("multi_decision", "orange")

# 窗口状态只在内存里，热重载（改代码后点重载）会连状态一起清空，页面上的绿柱
# 和实时条数就没了，要等到这个会话下次触发 agent 才重建。
# 这里挂一个假模块当寄存处：它不在插件目录里，reload 只重建插件自己的模块，
# 不会动它，于是窗口能跨热重载活下来。进程真重启时 sys.modules 整个换掉，
# 它跟着消失 —— 所以不会把上一次运行的历史接进来（v2.41）。
_KEEP_MODULE = "_kira_mdp_window_keepalive"


def round_kind(item: dict) -> str:
    """这一行快照是决策轮还是请求轮。

    v4.53（用户 m29175）：走势图把两套列表（请求轮、决策轮）并成一根根柱子，
    裁切该标在哪根上要先分得清它是什么轮，所以提成模块级函数，测试直接调。
    """
    if (str(item.get("outcome") or "") == "decision"
            or item.get("decision_only") is True
            or str(item.get("trigger_reason") or "") == "decision"):
        return "decision"
    return "request"


def _nearest_round(rounds: list, ts: float, cap: float, want: str):
    """取 ts 之前、cap 秒以内、类型是 want 的最后一轮。"""
    best = None
    for item in rounds:
        # 裁切快照自己也占一行，round_kind 会把它算成请求轮；归属时先剔掉，
        # 否则橙标会认到这份快照自己身上（用户 m29554）。
        if str(item.get("outcome") or "") == "trim" or item.get("trim_only") is True:
            continue
        its = float(item.get("ts") or 0)
        if its > ts or (ts - its) > cap:
            continue
        if want and round_kind(item) != want:
            continue
        if best is None or its > float(best.get("ts") or 0):
            best = item
    return best


def trim_owner_of(rounds: list, cut: dict, cap: float = 180.0):
    """event_id 认不出来时，这次裁切该挂在哪一轮（不在列表里就返回 None）。

    v4.52 把裁切快照改成「先落快照、再动刀」以后，这份快照成了轮次列表里最新的
    一行，裁切记录自己的 event_id 就绑到了它身上（trim-<毫秒>），真正的请求轮
    一条裁切也拿不到——走势图上「裁过」的橙标全没了（用户 m29175）。

    所以这里只认真正的请求轮，按「裁切之前最后一次开始的轮」归属：
    - 判不回那一刻裁的（trigger=decision、没延迟）挂决策快照
    - 判要回、等回复跑完才裁的（deferred）挂回复快照，橙标落在回复那根上
    - 请求前裁切（before_request）挂裁切前最后开始的那一轮，不受 cap 限制：
      下一轮的 event_id 虽然记在裁切上，但被裁的是前一轮攒下的窗口
    - 其余（buffer / idle_check）挂请求快照；隔了超过 cap 秒就不认，别把一两小时后的裁切硬塞给上一轮
    """
    if not rounds:
        return None
    ts = float(cut.get("ts") or 0)
    if str(cut.get("trigger") or "") == "before_request" and not cut.get("deferred"):
        return _nearest_round(rounds, ts, float("inf"), "")
    dec = _nearest_round(rounds, ts, cap, "decision")
    req = _nearest_round(rounds, ts, cap, "request")
    if cut.get("deferred"):
        # v4.58（用户 m29554）：延迟裁切是在回复结束那一刻动的刀，挂回复那根。
        return req or dec
    if str(cut.get("trigger") or "") == "decision":
        # 老记录没有 deferred 标记：判要回会「先决策、再回复、最后裁」，所以取两者
        # 中更晚的那一轮；判不回当场就裁，回复在决策之前，自然还选决策轮。
        if dec is None:
            return req
        if req is None:
            return dec
        return req if float(req.get("ts") or 0) > float(dec.get("ts") or 0) else dec
    return req or dec


def _keep():
    """取（或第一次创建）同进程共用的窗口寄存处。"""
    mod = sys.modules.get(_KEEP_MODULE)
    if mod is None:
        mod = types.ModuleType(_KEEP_MODULE)
        mod.states = {}
        sys.modules[_KEEP_MODULE] = mod
    return mod

# 我们注入到本轮消息末尾的观察窗块。它会跟着 user 消息一起被框架写进会话记忆，
# 于是下一轮的历史里就多出一份「上一轮看到的观察窗」。最新一份已经在本轮消息里了，
# 历史里那些是纯冗余，发给模型前剥掉。
_OBSERVE_RE = re.compile(r"<group_observe>.*?</group_observe>\s*", re.S)

# 框架给每条群消息拼的前缀：`[group_name: 花体群名 group_id: 1145141974 user_nickname: 某某, user_id: 123]`。
# 群名基本是花体/emoji 乱码，群号对模型判断「谁在说话、说了什么」毫无用处，
# 而它每轮都跟着历史重复一遍。只留 user_nickname / user_id。
_GROUP_RE = re.compile(r"group_name:\s*.*?\s*group_id:\s*-?\d+\s*")

# 字数口径：表情 / 艾特 / 图片这些标记不算字。以前直接 len(text)，
# 一条 7 个字的回复带着 [Emoji 21] 就显示 17 字（用户 m33778 图2）。
_CHAR_MARK_RE = re.compile(
    r"\[Emoji\s+[^\]]*\]|\[At\s+[^\]]*\]|\[(?:Image|Sticker|Voice|Video|File) attached\]"
    r"|\[kira_image_ref\]|\[图片\]|\[表情\]|\[语音\]|\[视频\]|\[文件\]"
    r"|〔同?图\s*#\d+〕|\[(?:同表情|表情) #\d+\]",
    re.I,
)


def _strip_lead_meta(text: str) -> str:
    """剥掉行首那一串元数据：[22:32] [message_id: ...] [user_nickname: ...] | 正文。

    这些是框架给的定位信息，不该算进「这条说了多少字」——用户 m33994 图3
    里三条 OK / 打游戏去 / 关闭所有浏览器 全显示 79 字，就是整条元数据被算进去了。
    括号要配平着剥（Reply ID 那种套了内层括号的也算一段）。
    """
    s = str(text or "")
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch in " \t\r\n" or ch == "|":
            i += 1
            continue
        if ch != "[":
            break
        depth, j, end = 0, i, -1
        while j < n:
            c = s[j]
            if c == "[":
                depth += 1
            elif c == "]":
                depth -= 1
                if depth == 0:
                    end = j
                    break
            j += 1
        if end < 0:
            break
        i = end + 1
    return s[i:]


def visible_chars(text, names=None) -> int:
    """字数口径：元数据、表情 / 艾特 / 图片标记、@ 昵称都不算字。

    用户 m22683：`@[编码]昵称` 这种 QQ 艾特整段是元数据，不是他说的话——
    以前只剥 `[At …]`，`@某某` 留在正文里，一句话被算成十几个字。
    用户 m12748：昵称里带空格时（`@Angels of the Apocalypse 上号啊`），通用
    正则只吃两个词，剩下的「the Apocalypse」被算成 18 字。窗口里见过的昵称
    由调用方传进来，先整段吃掉，再让通用正则兜剩下的。
    """
    body = _strip_lead_meta(text)
    for nm in (names or ()):
        if nm:
            body = body.replace("@" + nm, " ")
    body = _AT_MENTION_RE.sub(" ", body)
    return len(_CHAR_MARK_RE.sub("", body).strip())


#: 窗口里每条消息都带 `[user_nickname: 昵称, user_id: 号]`，昵称池从这里收。
#: 3.3.0 起发送者有群名片时中间会多一段 `group_nickname: …`，不认这段整条就抓不到，
#: 昵称池漏人、@ 昵称被算进字数。昵称本身可能带 `]`（`[%ĀĀ␇Ö]我在未来，等你`），
#: 所以不能按 `]` 截断，只按结尾的 `, user_id:` 锚定；群名片里可能有逗号甚至 `]`，
#: 同样按 `, user_id:` 锚定，用 `[^\r\n]*?` 免得跨行或把后面的字段一起吞掉。
#: 两个捕获组：1 是昵称，2 是群名片（没有群名片时是 None）。
_NICK_LINE_RE = re.compile(
    r"\[user_nickname:\s*([^,\r\n]{1,40}),\s*"
    r"(?:group_nickname:[ \t]*([^\r\n]*?),[ \t]*)?"
    r"user_id:"
)




def _nick_pool_of(msgs) -> list:
    """窗口里出现过的昵称，长的在前（用户 m12748）。

    @ 昵称在页面上是一个徽章，不是他说的话；昵称里可能带空格，通用 @ 正则
    只吃两个词，剩下的会被算成字。这里把窗口里见过的昵称整段列出来。
    只收昵称（第 1 组）：群名片不是他说话时用的名字，@ 也不会 @ 群名片。
    """
    seen = set()
    for msg in msgs or []:
        content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", None)
        for m in _NICK_LINE_RE.finditer(str(text_of_content(content) or "")):
            nm = (m.group(1) or "").strip()
            if nm:
                seen.add(nm)
    return sorted(seen, key=len, reverse=True)


def _get(msg, key, default=None):
    """dict 与 pydantic 对象都能取字段。"""
    if isinstance(msg, dict):
        return msg.get(key, default)
    return getattr(msg, key, default)


def text_of_content(content) -> str:
    """把消息 content 转成可读文本。

    多模态消息的 content 是 [{type:'text',text:...}, {type:'image_url',...}] 这样的数组，
    直接 str() 出来是一坨 Python 字典表示，页面上没法看，模型也不可能这么读。
    """
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                kind = str(item.get("type") or "")
                if kind == "text":
                    parts.append(str(item.get("text") or ""))
                elif kind in ("image_url", "image", "kira_image_ref", "input_image"):
                    parts.append("[图片]")
                elif kind:
                    parts.append("[" + kind + "]")
            elif item is not None:
                parts.append(str(item))
        return "".join(parts)
    return str(content)


def _jsonable(value):
    """把 content 转成能原样进 JSON 的结构（原文档要看到的就是这一份）。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    for name in ("model_dump", "dict"):
        fn = getattr(value, name, None)
        if callable(fn):
            try:
                return _jsonable(fn())
            except Exception:
                continue
    return str(value)








#: 框架贴在正文里的图片占位，以及 _LITERAL_MEDIA 转出来的中文标记
#: 有缩略图时这些都算重复：页面上先是一张图，紧接着又一行 [图片]（用户 m29859）
_MEDIA_TAG_RE = re.compile(r"[|｜]?[ \t]*\[(?:Image attached|Sticker attached|图片|表情)\]")
#: 表情图单独编号的标签（[表情 #N] / [同表情 #N]）：美化档有缩略图时同样算重复。
_STICKER_LABEL_TAG_RE = re.compile(r"[|｜]?[ \t]*\[(?:同表情|表情) #\d+\]")


#: 多模态 part 的类型名会被 text_of_content 原样写进文本（如 [kira_image_ref]）。
#: 有缩略图时它就是纯噪音，而且前端会把它当成正文里的图片占位，
#: 于是把「引用里那张图」误判成本条正文自己的图、画到卡片外面（用户 m01680）。
_PART_TYPE_TAG_RE = re.compile(
    r"[|｜]?[ \t]*\[(?:kira_image_ref|input_image|image_url|input_audio|input_video|input_file)\]"
)


#: 引用 / 合并转发在文本里的开头。这两个片段里的 [Image attached] 不是本条正文的占位，
#: 而是「被引用那条消息带图」的唯一线索，剥掉前端就分不清图该画进引用块还是卡外。
_QUOTE_SPAN_OPENERS = ("[Reply ID:", "[Forward")


def _protected_quote_spans(text: str) -> list:
    """引用 / 合并转发片段在文本里的区间 [start, end)，按中括号配平取整段。"""
    spans = []
    n = len(text)
    i = 0
    while i < n:
        if not text.startswith(_QUOTE_SPAN_OPENERS, i):
            i += 1
            continue
        depth = 0
        j = i
        while j < n:
            ch = text[j]
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if j >= n:
            break  # 没收口，整段都不动
        spans.append((i, j + 1))
        i = j + 1
    return spans


def _drop_media_tags(text: str) -> str:
    """正文里的图片占位全去掉——缩略图已经把它表达清楚了。

    对照档要的是 [图片] 两个字（前端自己按 media 张数补），原文档走 raw，
    所以这里只影响美化档的展示文本，不动发给模型的 content。

    但引用 / 合并转发片段里的占位要留着（用户 m01680「引用的美化还是不正常」）：
    框架会把被引用那条的图一并塞进本条消息的 media，前端靠这段占位判断图归引用块。
    """
    if not text or "[" not in text:
        return text

    def _strip(seg: str) -> str:
        # 占位（[Image attached] 等）和 part 类型名（[kira_image_ref] 等）都属于
        # 「缩略图已经表达了的东西」，正文里一并去掉
        return _STICKER_LABEL_TAG_RE.sub("", _PART_TYPE_TAG_RE.sub("", _MEDIA_TAG_RE.sub("", seg)))

    spans = _protected_quote_spans(text)
    if spans:
        pieces, pos = [], 0
        for start, end in spans:
            pieces.append(_strip(text[pos:start]))
            pieces.append(text[start:end])
            pos = end
        pieces.append(_strip(text[pos:]))
        text = "".join(pieces)
    else:
        text = _strip(text)
    return re.sub(r"[|｜][ \t]*$", "", text).rstrip()


#: 用户 m02245：待发里只有链接 / 转发 / 图片时，静默兜底不该为它们冒泡——
#: 没有能接的话，冒泡只会把一条链接甩进群里。下面这套判定只回答一个问题：
#: 「这批待发里有没有真正能接的正文」。口径尽量宽，拿不准就算有。
_NO_TEXT_SPAN_OPENERS = ("[Forward", "[Reply ID:", "[Json card", "[Emoji")
_NO_TEXT_MEDIA_RE = re.compile(
    r"\[(?:Image|Sticker|Record|Voice|Video|File|Audio) attached\]"
    r"|\[(?:图片|表情|动画表情|闪照)\]"
    r"|\[(?:kira_image_ref|input_image|image_url|input_audio|input_video|input_file)\]"
)
#: 链接：到空白或中文 / 全角标点为止（中文正文里链接后面常常直接跟汉字）。
_NO_TEXT_URL_RE = re.compile(
    r"(?:https?://|www\.)[^\s<>\"'「」『』【】\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]+",
    re.I,
)


def _find_json_card_span(text: str, start: int) -> int:
    """找到从 start 处 `[Json card` 开始的整段结束下标（不含），失败返回 -1。

    按 JSON 字符串引号与花括号配平，避免标题/简介里带未配平的 `[` 或 `]` 时提前截断。
    """
    n = len(text)
    i = start + len("[Json card")
    while i < n and text[i] in " \t\r\n":
        i += 1
    if i < n and text[i] == "{":
        depth = 0
        in_str = False
        esc = False
        j = i
        while j < n:
            ch = text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        k = j + 1
                        while k < n and text[k] in " \t\r\n":
                            k += 1
                        if k < n and text[k] == "]":
                            return k + 1
                        break
            j += 1
    # 回退：仍跳过双引号内部的方括号
    depth = 0
    in_str = False
    esc = False
    for j in range(start, n):
        ch = text[j]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth <= 0:
                return j + 1
    return -1


def _text_without_noise(text: str, keep_links: bool = False) -> str:
    """剥掉链接、转发 / 引用 / 卡片 / 表情整段、媒体占位，剩下的才算正文。

    keep_links=True 时链接留着，只剥转发 / 引用 / 表情整段与占位——判断「这条里
    有没有链接」用。卡片段（[Json card …]）这时也不剥：卡片里的 qqdocurl /
    jumpUrl 就是用户看到的那个链接，剥掉会让卡片消息漏出「任意链接」过滤
    （用户 m25442）。
    """
    out = str(text or "")
    if not out:
        return ""
    for opener in _NO_TEXT_SPAN_OPENERS:
        if keep_links and opener == "[Json card":
            continue
        while True:
            at = out.find(opener)
            if at < 0:
                break
            if opener == "[Json card":
                end = _find_json_card_span(out, at)
            else:
                depth, end = 0, -1
                for j in range(at, len(out)):
                    ch = out[j]
                    if ch == "[":
                        depth += 1
                    elif ch == "]":
                        depth -= 1
                        if depth <= 0:
                            end = j + 1
                            break
            if end < 0:
                break  # 没收口，别乱删
            out = out[:at] + " " + out[end:]
    out = _NO_TEXT_MEDIA_RE.sub(" ", out)
    if not keep_links:
        out = _NO_TEXT_URL_RE.sub(" ", out)
    return out.strip()


#: 用户 m02652：静默兜底按消息类型分开过滤。这里只回答「这一条属于哪种没什么可接的
#: 类型」，判定一律从严——认不出就不打标签，宁可多冒一次泡，也别把该接的话吞掉。
#: 短句按「去掉空白与标点之后还剩几个字」算，标点不算字。
_SHORT_STRIP_RE = re.compile(r"[\s\u3000-\u303f\uff00-\uffef!-/:-@\[-\x60{-~]+")
#: 用户 m05861：@ 昵称是元数据，不是他说的话。昵称里可能带空格
#: （「@Mcp_management service 好吧」），所以昵称字符集里中文和英文一起收，
#: 后面再跟最多两个英文词。最多吃两个词——昵称里可能带空格，再多就可能把真话一起吞掉。
#: 用户 m17972：昵称以数字/字母开头、后面接着中文时（`@10月绝不摆烂`），原来
#: 「@ + 最多两个英文词」那条先命中，只吃掉 `@10`，剩下的「月绝不摆烂」被算成字。
#: 现在并成一条，跟徽章渲染（lib-1 的 richText）认的整段一致。
_AT_MENTION_RE = re.compile(
    #: 用户 m17388：昵称字符集要和前端徽章渲染（lib-1 的 richText）完全一致——
    #: 群名片里带 ʚ 〜 ♡ ɞ 这类符号时，窄字符集整段认不出，
    #: `@ʚ不安死✟ふぁんし〜♡ɞ 打不打大坝` 会被算成 18 字（实际只有「打不打大坝」5 字）。
    r"@[^\s\[\]@<>，。、；;：:！!？?（）()「」“”\x22'…]{1,24}(?:[ \t]+[A-Za-z0-9_\-]{1,32})?"
    #: 用户 m05993 第 3 条：QQ 的 @ 昵称是「@[编码]昵称」两截（`@[%ĀĀ␇Ö]我在未来，等你`），
    #: 上面两条都从 `[` 就断了，昵称整段留在正文里，一句话被算成十几个字、判不成短句。
    #: 这里整段吃掉「@ + [编码] + 紧跟的昵称」，昵称到空白为止。
    r"|@\[[^\]]{0,64}\][^\s]{0,32}"
)


def _short_len_of(text: str) -> int:
    """短句字数：去掉空白、中英文标点、符号与 @ 昵称之后还剩几个字。"""
    out = _AT_MENTION_RE.sub(" ", str(text or ""))
    return len(_SHORT_STRIP_RE.sub("", out))


def _mention_tokens(text: str) -> list:
    """正文里所有 @ 昵称（去掉 @ 本身）。"""
    out = []
    for m in _AT_MENTION_RE.finditer(str(text or "")):
        tok = m.group(0).lstrip("@").strip()
        if tok:
            out.append(tok)
    return out


def has_at_other(text: str, bot_names=None, self_names=None) -> bool:
    """正文里有没有「@ 了别人」——@ 的不是机器人自己（用户 m22683）。

    只要正文里有一个 @ 落不到机器人身上就算命中。认不出机器人叫什么就不判，
    宁可多冒一次泡，也别把该接的话吞掉。
    """
    names = []
    for one in list(bot_names or []) + list(self_names or []):
        s = str(one or "").strip().lower()
        if s and s not in names:
            names.append(s)
    if not names:
        return False
    for tok in _mention_tokens(text):
        low = tok.lower()
        if not any(n in low for n in names):
            return True
    return False


def _has_link(text: str) -> bool:
    """整条里只要出现链接就算（用户 m04605：带链接就跳过，不管前后还有没有别的话）。"""
    return bool(_NO_TEXT_URL_RE.search(_text_without_noise(text, keep_links=True)))



#: 用户 m04896 第 5 条：「丢弃文件视频」开着时，带文字的文件消息只留文字，
#: 把 [File xxx] / [Video xxx] 这类占位从正文与原文里摘掉。
_FILE_PLACEHOLDER_RE = re.compile(r"\[(?:File|Video|文件|视频)(?:\s[^\[\]]{0,120})?\]")


def strip_file_placeholders(text: str) -> str:
    """摘掉文件 / 视频占位，其余原样保留（用户 m04896 第 5 条）。"""
    out = str(text or "")
    if not out or "[" not in out:
        return out
    out = _FILE_PLACEHOLDER_RE.sub(" ", out)
    return re.sub(r"[ \t]{2,}", " ", out).strip()


def has_text_body(text: str) -> bool:
    """这条待发里有没有真正能接的正文（链接 / 占位 / 转发整段都不算）。"""
    return bool(_text_without_noise(strip_file_placeholders(text)))


def _raw_body(content) -> str:
    """框架原文里「|」之后才是正文，前面是时间 / message_id / 昵称。"""
    s = text_of_content(content)
    at = s.find("|")
    return s[at + 1:] if at >= 0 else s


def is_file_only_message(content) -> bool:
    """纯文件 / 视频消息：整条不进上下文（用户 m32048）。

    判据与决策层一致：带文件 / 视频占位、剥掉占位后没有正文、且不是转发。
    转发里带视频是转发的内容，不是这条消息本身是视频（用户 m17018 图2）。
    """
    s = text_of_content(content)
    if not s or "[" not in s:
        return False
    if "[Forward" in s:
        return False
    if not _FILE_PLACEHOLDER_RE.search(s):
        return False
    return not has_text_body(_raw_body(s))


#: 卡片 JSON 里的标志性字段与链接字段。
#: 「丢弃视频卡片」与「裁切视频卡片」共用同一套视频卡片链接判定逻辑：
#: 暂时只识别视频卡片链接（B 站 / 抖音 / YouTube / 快手 / AcFun / 西瓜 / 优爱腾等），
#: 排除直播间、专栏、动态、位置、闲鱼、小黑盒、公众号、网盘与普通网页链接。
_JSON_CARD_KEYS = ("app", "view", "title", "prompt", "desc", "jumpUrl",
                   "qqdocurl", "url", "tag")
_CARD_URL_KEYS = ("qqdocurl", "jumpUrl", "jump_url", "url", "pcJumpUrl",
                  "iosJumpUrl", "androidJumpUrl", "link", "href")
_URL_TAIL_PUNCT_RE = re.compile(r"[，。、；：）】」』！？,.;:!?]+$")
_DOUYIN_URL_RE = re.compile(
    r"^https?://(?:v\.douyin\.com/[A-Za-z0-9_\-]+/?|"
    r"(?:www\.)?iesdouyin\.com/share/(?:video/)?[^\s\"'<>]+|"
    r"(?:www\.|m\.)?douyin\.com/video/\d+)",
    re.I,
)
_DOUYIN_CUE_RE = re.compile(
    r"复制[，,]?\s*(?:打开)?\s*(?:Dou音|抖音)|打开(?:Dou音|抖音)搜索|直接观看视频|"
    r"(?:^|[\s\n])\d+(?:\.\d+)?\s+[A-Za-z]{1,6}:/|"
    r"[A-Za-z]@[A-Za-z]\.[A-Za-z]{1,4}|v@[A-Za-z]\.[A-Za-z]{1,4}",
    re.I,
)
_DOUYIN_TAIL_RE = re.compile(
    r"^\s*复制[^。！!\n]{0,12}(?:Dou音|抖音)[^。！!\n]{0,40}[。！!]?[^\u4e00-\u9fa5\n]*"
)
_SHARED_VIDEO_PRE_RE = re.compile(
    r"(?:^|\n)\[Shared Video\]\s*[^\n]{1,160}\r?\nUP主\s*[:：][^\n]*\s*$",
    re.I,
)
_BILI_UP_LINE_RE = re.compile(
    r"^([^\n]{1,160}?)\s*UP主\s*[:：]\s*([^\n]{1,80}?)(?:\s*[-–—|·]\s*|\s*)$",
    re.I,
)
_BILI_SITE_LINE_RE = re.compile(
    r"^([^\n]{1,160}?)\s*[-–—_|]\s*(?:哔哩哔哩|bilibili)(?:_bilibili)?\s*$",
    re.I,
)


def _clean_url_token(raw: str) -> str:
    u = str(raw or "").strip()
    if u.lower().startswith("www."):
        u = "https://" + u
    return _URL_TAIL_PUNCT_RE.sub("", u)


def _is_bilibili_host(host: str) -> bool:
    return host in ("bilibili.com", "b23.tv", "bili2233.cn") or host.endswith(
        (".bilibili.com", ".b23.tv", ".bili2233.cn")
    )


def _is_video_url(url: str) -> bool:
    """判断一条 URL 是否为视频链接（排除直播间、专栏、动态、主页等非视频链接）。"""
    u = _clean_url_token(url)
    if not u:
        return False
    try:
        p = urlparse(u)
    except Exception:
        return False
    if p.scheme.lower() not in ("http", "https"):
        return False
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = p.path or ""
    low_path = path.lower()
    query = (p.query or "").lower()
    if not host:
        return False

    # B 站：排除直播、专栏、动态、个人空间；放行视频、番剧及短链
    if host == "live.bilibili.com" or host in ("t.bilibili.com", "space.bilibili.com"):
        return False
    if host == "b23.tv" or host.endswith(".b23.tv") or host == "bili2233.cn" or host.endswith(".bili2233.cn"):
        return len(path.strip("/")) >= 2 and not low_path.startswith("/live")
    if host == "bilibili.com" or host.endswith(".bilibili.com"):
        if re.search(r"/(?:live|read|opus)/|/cv\d+", low_path):
            return False
        if re.search(r"/(?:video|s/video|bangumi/play|festival)/|/bv[0-9a-z]{8,}|/av\d+", low_path):
            return True
        return False

    # 抖音 / TikTok：排除直播间
    if host == "live.douyin.com":
        return False
    if host == "v.douyin.com":
        return len(path.strip("/")) >= 2
    if host == "iesdouyin.com" or host.endswith(".iesdouyin.com"):
        return low_path.startswith("/share/") and "/live/" not in low_path
    if host == "douyin.com" or host.endswith(".douyin.com"):
        if "/live/" in low_path:
            return False
        return bool(re.search(r"/video/\d+|modal_id=\d+", low_path + "?" + query))
    if host in ("vm.tiktok.com", "vt.tiktok.com"):
        return len(path.strip("/")) >= 2
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        return "/video/" in low_path

    # YouTube：排除直播
    if host == "youtu.be":
        return len(path.strip("/")) >= 4
    if host == "youtube.com" or host.endswith(".youtube.com"):
        if low_path.startswith("/live"):
            return False
        return low_path.startswith(("/watch", "/shorts/"))

    # 快手：排除直播
    if host == "live.kuaishou.com":
        return False
    if host == "v.kuaishou.com":
        return len(path.strip("/")) >= 2
    if host == "kuaishou.com" or host.endswith(".kuaishou.com"):
        return low_path.startswith(("/short-video/", "/f/"))

    # 其它常见视频站点（仅点播视频路径）
    if host == "acfun.cn" or host.endswith(".acfun.cn"):
        return low_path.startswith("/v/")
    if host == "ixigua.com" or host.endswith(".ixigua.com"):
        return bool(re.match(r"^/\d{6,}", low_path))
    if host == "v.qq.com" or host.endswith(".v.qq.com"):
        return low_path.startswith(("/x/", "/cover/", "/page/"))
    if host == "iqiyi.com" or host.endswith(".iqiyi.com"):
        return bool(re.match(r"^/v_", low_path))
    if host == "youku.com" or host.endswith(".youku.com"):
        return low_path.startswith("/v_show/")
    if host == "nicovideo.jp" or host.endswith(".nicovideo.jp"):
        return low_path.startswith("/watch/")
    if host == "nico.ms":
        return bool(re.match(r"^/(?:sm|nm|so)\d+", low_path))
    if host == "twitch.tv" or host.endswith(".twitch.tv"):
        return low_path.startswith("/videos/")
    return False


def _card_urls_of_dict(data, depth: int = 0) -> list:
    """从卡片 JSON 字典（含嵌套 meta）中提取全部候选链接 URL。"""
    if not isinstance(data, dict) or depth > 4:
        return []
    urls = []
    for k, v in data.items():
        if isinstance(v, str):
            if k in _CARD_URL_KEYS and (v.startswith("http://") or v.startswith("https://")):
                urls.append(v)
        elif isinstance(v, dict):
            urls.extend(_card_urls_of_dict(v, depth + 1))
    return urls


def _bilibili_url_parts(url):
    """Return (host, path) for absolute URLs; empty strings when unparsable."""
    try:
        p = urlparse(_clean_url_token(url))
    except Exception:
        return "", ""
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host, (p.path or "").lower()


def _is_bilibili_short_host(host: str) -> bool:
    return host in ("b23.tv", "bili2233.cn") or host.endswith((".b23.tv", ".bili2233.cn"))


def _is_explicit_bilibili_video_url(url: str) -> bool:
    """明确的 B 站长视频链接（动态/图文分享卡里只有它才算视频）。"""
    host, low_path = _bilibili_url_parts(url)
    if host != "bilibili.com" and not host.endswith(".bilibili.com"):
        return False
    return bool(re.search(r"/(?:video|s/video|bangumi/play|festival)/|/bv[0-9a-z]{8,}|/av\d+", low_path))


def is_video_card_dict(data) -> bool:
    """判断一个解析后的 JSON 卡片字典是否属于「视频卡片链接」。"""
    if not isinstance(data, dict):
        return False
    app = str(data.get("app") or "").lower()
    view = str(data.get("view") or "").lower()
    if "tencent.map" in app or "location" in view:
        return False
    has_key = any(k in data for k in _JSON_CARD_KEYS) or isinstance(data.get("meta"), dict)
    if not has_key:
        return False
    urls = _card_urls_of_dict(data)
    if not urls:
        return False
    # 明确标注直播间（且不是回放/录播）的卡片不按视频卡丢弃
    label = " ".join(str(data.get(k) or "") for k in ("prompt", "title", "desc"))
    if ("正在直播" in label or "直播间" in label) and not any(w in label for w in ("回放", "录播")):
        return False
    # 先看卡片元数据：B 站动态/图文分享卡（tuwen.lua / view=news /
    # qqconnect.sdkshare / [分享] / 哔哩哔哩 tag）里 b23 短链往往指向图文动态，
    # 不能一刀切当视频卡片丢弃。只有明确视频小程序或明确视频长链才算。
    prompt = str(data.get("prompt") or "")
    tag = str(data.get("tag") or "").strip()
    bizsrc = str(data.get("bizsrc") or "").lower()
    video_miniapp = app == "com.tencent.miniapp_01" or "[qq小程序]" in prompt.lower()
    graphic_share = (app == "com.tencent.tuwen.lua" or view == "news"
                     or "qqconnect.sdkshare" in bizsrc
                     or prompt.lstrip().startswith("[分享]")
                     or (tag == "哔哩哔哩" and not video_miniapp))
    for url in urls:
        if not _is_video_url(url):
            continue
        host, _path = _bilibili_url_parts(url)
        if _is_bilibili_short_host(host):
            if video_miniapp:
                return True
            if graphic_share:
                continue
            return True
        if graphic_share and _bilibili_url_parts(url)[0].endswith("bilibili.com"):
            if _is_explicit_bilibili_video_url(url):
                return True
            continue
        return True
    return False


def _parse_json_card_span(text: str, start: int, end: int):
    """解析 `[Json card {...}]` 里的 JSON 字典，失败返回 None。"""
    inner = text[start + len("[Json card"):end]
    if inner.endswith("]"):
        inner = inner[:-1]
    inner = inner.strip()
    if not (inner.startswith("{") and inner.endswith("}")):
        return None
    try:
        obj = json.loads(inner)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _strip_bili_bracket_before(pre: str) -> Optional[str]:
    """剥掉紧贴视频链接前面的 `【标题】`（允许链接前带 `-`/冒号/空白/单次换行）。"""
    s = str(pre or "")
    i = len(s) - 1
    while i >= 0 and s[i] in " \t\r\n-–—:：":
        i -= 1
    if i < 0 or s[i] != "】":
        return None
    d = 0
    j = i
    while j >= 0:
        ch = s[j]
        if ch == "】":
            d += 1
        elif ch == "【":
            d -= 1
            if d == 0:
                break
        j -= 1
    if j < 0:
        return None
    title = s[j + 1:i].strip()
    if not title or len(title) > 160:
        return None
    return s[:j]


def _strip_video_cards_in_plain(seg: str) -> str:
    """在不含引用/转发保护段的纯正文里摘掉视频卡片（JSON 卡片与纯文本视频分享）。"""
    out = str(seg or "")
    if not out:
        return ""
    # 1) 摘掉视频类的 [Json card {...}]（非视频 JSON 卡片原样保留）
    if "[Json card" in out:
        pieces = []
        pos = 0
        while True:
            at = out.find("[Json card", pos)
            if at < 0:
                pieces.append(out[pos:])
                break
            end = _find_json_card_span(out, at)
            if end < 0:
                pieces.append(out[pos:])
                break
            data = _parse_json_card_span(out, at, end)
            pieces.append(out[pos:at])
            if is_video_card_dict(data):
                pieces.append(" ")
            else:
                pieces.append(out[at:end])
            pos = end
        out = "".join(pieces)

    # 2) 整段就是裸 JSON 视频卡片
    stripped = out.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            obj = json.loads(stripped)
        except Exception:
            obj = None
        if is_video_card_dict(obj):
            return ""

    # 3) 纯文本视频分享链接（含 B 站「标题 UP主: xxx - URL」、「【标题】 URL」、「[Shared Video]」、抖音口令、裸视频链接）
    if "http" in out.lower() or "www." in out.lower():
        res = []
        cursor = 0
        for m in _NO_TEXT_URL_RE.finditer(out):
            if m.start() < cursor:
                continue
            raw_url = m.group(0)
            url = _clean_url_token(raw_url)
            tail_len = len(raw_url) - len(url)
            if not _is_video_url(url):
                continue
            before = out[cursor:m.start()]
            after_start = m.end() - tail_len
            after = out[after_start:]
            kept_before = before
            advance_after = 0

            # 3a) [Shared Video] 标题\nUP主: ...\nURL
            sm = _SHARED_VIDEO_PRE_RE.search(before)
            if sm:
                kept_before = before[:sm.start()]
            else:
                # 3b) 同行「标题 UP主: xxx - 」或「标题 - 哔哩哔哩」
                nl = before.rfind("\n")
                head_lines = before[:nl + 1] if nl >= 0 else ""
                last_line = before[nl + 1:] if nl >= 0 else before
                # 链接在下一行时，检查上一非空行是不是「标题 UP主: xxx」或「标题 - 哔哩哔哩」
                if not last_line.strip() and nl >= 0:
                    prev_body = before[:nl].rstrip("\r")
                    nl2 = prev_body.rfind("\n")
                    cand_head = prev_body[:nl2 + 1] if nl2 >= 0 else ""
                    cand_line = prev_body[nl2 + 1:] if nl2 >= 0 else prev_body
                else:
                    cand_head, cand_line = head_lines, last_line
                cand_trim = cand_line.strip()
                url_host = (urlparse(url).hostname or "").lower()
                if cand_trim and _BILI_UP_LINE_RE.match(cand_trim):
                    kept_before = cand_head
                elif cand_trim and _is_bilibili_host(url_host) and _BILI_SITE_LINE_RE.match(cand_trim):
                    kept_before = cand_head
                else:
                    # 3c) 紧贴链接前的【标题】
                    br = _strip_bili_bracket_before(before)
                    if br is not None:
                        kept_before = br
                    elif _DOUYIN_URL_RE.match(url):
                        # 3d) 抖音口令分享：整段口令 + 标题 + 尾句吃掉，后面的人话保留
                        tail_m = _DOUYIN_TAIL_RE.match(after)
                        has_cue = bool(tail_m or _DOUYIN_CUE_RE.search(cand_line) or _DOUYIN_CUE_RE.search(after[:80]))
                        if has_cue:
                            kept_before = cand_head
                            if tail_m:
                                advance_after = tail_m.end()
            res.append(kept_before)
            res.append(" ")
            cursor = after_start + advance_after
        if cursor > 0:
            res.append(out[cursor:])
            out = "".join(res)
    return re.sub(r"[ \t]{2,}", " ", out).strip()


def _split_protected_body(text: str) -> list:
    """把文本按 [Reply ...] / [Forward ...] 切分成 (is_protected, chunk) 列表。"""
    s = str(text or "")
    spans = _protected_quote_spans(s)
    if not spans:
        return [(False, s)]
    out = []
    pos = 0
    for a, b in spans:
        if a > pos:
            out.append((False, s[pos:a]))
        out.append((True, s[a:b]))
        pos = b
    if pos < len(s):
        out.append((False, s[pos:]))
    return out


def has_video_card(text: str) -> bool:
    """正文（不含引用/转发）里有没有视频卡片链接（JSON 视频卡或文本视频分享链接）。"""
    s = str(text or "")
    if not s or "[Forward" in s:
        return False
    for is_prot, chunk in _split_protected_body(s):
        if is_prot or not chunk:
            continue
        # 1) [Json card {...}]
        pos = 0
        while True:
            at = chunk.find("[Json card", pos)
            if at < 0:
                break
            end = _find_json_card_span(chunk, at)
            if end < 0:
                break
            if is_video_card_dict(_parse_json_card_span(chunk, at, end)):
                return True
            pos = end
        # 2) 裸 JSON 卡片
        cstrip = chunk.strip()
        if cstrip.startswith("{") and cstrip.endswith("}"):
            try:
                obj = json.loads(cstrip)
            except Exception:
                obj = None
            if is_video_card_dict(obj):
                return True
        # 3) 文本里的视频链接
        for m in _NO_TEXT_URL_RE.finditer(chunk):
            if _is_video_url(m.group(0)):
                return True
    return False


_MSG_HEADER_PREFIX_RE = re.compile(r"^(\s*(?:\[[^\]\r\n]+\]\s*)+\|\s*)")


def strip_video_card_segments(text: str) -> str:
    """摘掉正文里的视频卡片链接（保护消息头与引用/转发段），带文字的视频分享只留文字。"""
    s = str(text or "")
    if not s:
        return ""
    head = ""
    body = s
    hm = _MSG_HEADER_PREFIX_RE.match(s)
    if hm:
        cand = hm.group(1)
        if ("message_id:" in cand or "user_nickname:" in cand or "user_id:" in cand
                or re.match(r"^\s*\[\d{1,2}:\d{2}\]", cand) or _RAW_TS_RE.match(cand.lstrip())):
            head = cand
            body = s[hm.end():]
    pieces = []
    for is_prot, chunk in _split_protected_body(body):
        if is_prot:
            pieces.append(chunk)
        else:
            pieces.append(_strip_video_cards_in_plain(chunk))
    cleaned = re.sub(r"[ \t]{2,}", " ", " ".join(p for p in pieces if p)).strip()
    return (head + cleaned).rstrip() if head else cleaned


#: 兼容旧名：外部/旧测试导入 strip_link_card_placeholders 时走同一套视频卡片剥离逻辑。
strip_link_card_placeholders = strip_video_card_segments


def is_video_card_only_message(content) -> bool:
    """不带文字的纯视频卡片链接消息：整条不进上下文 / 裁切时清掉（图片、转发、非视频卡不算）。

    「丢弃视频卡片」与「裁切视频卡片」共用这一套判定逻辑。
    """
    if isinstance(content, (list, tuple)):
        for part in content:
            try:
                if _part_type(part) in IMAGE_TYPES:
                    return False
            except Exception:
                continue
    s = text_of_content(content)
    if not s or "[Forward" in s:
        return False
    body = _raw_body(s).strip()
    if not body:
        return False
    if not has_video_card(body):
        return False
    rest = strip_video_card_segments(body)
    return not has_text_body(rest)


#: 兼容旧名：与 is_video_card_only_message 共用同一套判定。
is_link_card_only_message = is_video_card_only_message


def is_forward_user_message(msg) -> bool:
    """这条窗口消息是不是一条合并转发（只看 user 那条）。"""
    try:
        if str(_get(msg, "role") or "") != "user":
            return False
        return "[Forward" in text_of_content(_get(msg, "content"))
    except Exception:
        return False


#: 单张图片消息的正文占位（与 pending_tags 的 single_image 同一口径；表情包不算）。
_SINGLE_IMAGE_TEXT_RE = re.compile(r"^(?:\[(?:图片|Image attached|image|Image)\])$")


def _single_image_text(text) -> bool:
    """正文是不是只有一张图片占位（没有别的字、也没有打包第二条）。"""
    s = str(text or "").strip()
    if not s or "\n" in s or s.count("|") > 1:
        return False
    body = s.rsplit("|", 1)[-1].strip()
    return bool(body and _SINGLE_IMAGE_TEXT_RE.match(body))


def is_single_image_message(msg) -> bool:
    """这条 user 消息是不是只有一张图、没有别的正文（2026-12-18）。

    图片 part 只剩一个、正文只有 [图片]/[Image attached]，且不是文件消息。
    一条打包 user 里装着多条消息、或图片带文字，都不算单图片。
    """
    try:
        if str(_get(msg, "role") or "") != "user":
            return False
        if _get(msg, "files"):
            return False
        content = _get(msg, "content")
        if isinstance(content, (list, tuple)):
            images = 0
            texts = []
            for part in content:
                ptype = _part_type(part)
                if ptype in IMAGE_TYPES:
                    images += 1
                elif ptype == "text":
                    if isinstance(part, dict):
                        texts.append(str(part.get("text") or ""))
                    else:
                        texts.append(str(getattr(part, "text", "") or ""))
                elif isinstance(part, str):
                    texts.append(part)
            if images != 1:
                return False
            joined = "".join(texts).strip()
            return not joined or _single_image_text(joined)
        if isinstance(content, str):
            return _single_image_text(content)
    except Exception:
        return False
    return False


#: Placeholder / label tokens that carry no real text in a pure image message.
_PURE_IMAGE_TOKEN_RE = re.compile(r"\[(?:图片|Image attached|image|Image)\]|〔(?:同)?图 #\d+〕|〔图片(?:超出上限，本轮未附图|本轮未附上)〕")


def _pure_image_text(text) -> bool:
    """True when the body holds nothing but image placeholders / burst hints."""
    s = str(text or "").strip()
    if not s or "\n" in s or s.count("|") > 1:
        return False
    body = s.rsplit("|", 1)[-1].strip()
    if "[Forward" in body or "[Reply" in body:
        return False
    has_hint = bool(BURST_HINT_RE.search(body))
    body_no_hint = BURST_HINT_RE.sub("", body).strip()
    has_tok = bool(_PURE_IMAGE_TOKEN_RE.search(body_no_hint))
    rest = _PURE_IMAGE_TOKEN_RE.sub("", body_no_hint).strip()
    return not rest and (has_tok or has_hint)


def _is_pure_image_message(msg) -> bool:
    """这条 user 消息是不是只有图片（连发折叠后可能不止一张）、没有别的正文。"""
    try:
        if is_single_image_message(msg):
            return True
        if str(_get(msg, "role") or "") != "user":
            return False
        if _get(msg, "files"):
            return False
        content = _get(msg, "content")
        if isinstance(content, (list, tuple)):
            images = 0
            texts = []
            has_hint = False
            for part in content:
                ptype = _part_type(part)
                if ptype in IMAGE_TYPES:
                    images += 1
                elif ptype == "text":
                    if isinstance(part, dict):
                        chunk = str(part.get("text") or "")
                    else:
                        chunk = str(getattr(part, "text", "") or "")
                    if BURST_HINT_RE.fullmatch(chunk.strip()):
                        has_hint = True
                        continue
                    texts.append(chunk)
                elif isinstance(part, str):
                    if BURST_HINT_RE.fullmatch(part.strip()):
                        has_hint = True
                        continue
                    texts.append(part)
                else:
                    return False
            joined = "".join(texts).strip()
            if images > 0:
                if not joined or _pure_image_text(joined):
                    return True
                # Header-only text ("[11:15] ... | ") next to images is still pure images.
                if "\n" not in joined and joined.count("|") <= 1:
                    if "[Forward" in joined or "[Reply" in joined:
                        return False
                    tail = BURST_HINT_RE.sub("", joined.rsplit("|", 1)[-1]).strip()
                    if not _PURE_IMAGE_TOKEN_RE.sub("", tail).strip():
                        return True
                return False
            # No image part (e.g. every image was dropped by quota policy).
            if joined and _pure_image_text(joined):
                return True
            if has_hint and joined.count("|") <= 1:
                tail = BURST_HINT_RE.sub("", joined.rsplit("|", 1)[-1]).strip()
                if not _PURE_IMAGE_TOKEN_RE.sub("", tail).strip():
                    return True
            return False
        if isinstance(content, str):
            return _pure_image_text(content)
    except Exception:
        return False
    return False


#: 单表情包消息的正文占位；只认一个占位、没有别的字，且最多一张图。
_SINGLE_STICKER_TEXT_RE = re.compile(
    r"^(?:\[(?:表情|同表情)(?: #\d+)?\]|\[(?:动画表情|Sticker attached)\])$")


def _sticker_only_text(text) -> bool:
    """正文是不是只有一条表情包的占位（不能带文字、打包第二条或转发）。"""
    s = str(text or "").strip()
    if not s or "\n" in s or s.count("|") > 1:
        return False
    body = s.rsplit("|", 1)[-1].strip()
    return bool(body and _SINGLE_STICKER_TEXT_RE.match(body))


def is_single_sticker_message(msg) -> bool:
    """这条 user 消息是不是一条单独的表情包（一张图 + 只有 [表情] 占位）。"""
    try:
        if str(_get(msg, "role") or "") != "user":
            return False
        if _get(msg, "files"):
            return False
        content = _get(msg, "content")
        if isinstance(content, (list, tuple)):
            images = 0
            texts = []
            for part in content:
                ptype = _part_type(part)
                if ptype in IMAGE_TYPES:
                    images += 1
                elif ptype == "text":
                    if isinstance(part, dict):
                        texts.append(str(part.get("text") or ""))
                    else:
                        texts.append(str(getattr(part, "text", "") or ""))
                elif isinstance(part, str):
                    texts.append(part)
                else:
                    return False
            if images > 1:
                return False
            return images <= 1 and _sticker_only_text("".join(texts))
        if isinstance(content, str):
            return _sticker_only_text(content)
    except Exception:
        return False
    return False


#: 派生动图（九宫格 / 2×2 拼图）追加的说明文本（swap_derived_parts 写入）。
_DERIVED_ANIM_NOTE_RE = re.compile(r"^（动图\s*·[^）]*）$")
#: 裁切表情图片识别的占位组合（覆盖静态、动图拼图后的 [表情 #N]、重复 [表情][同表情 #N]、[表情]〔同图 #N〕）。
_STICKER_PLACEHOLDER_TOKEN_RE = re.compile(
    r"^(?:(?:\[(?:表情|同表情)(?: #\d+)?\]|\[(?:动画表情|Sticker attached)\]|〔同图 #\d+〕)"
    r"(?:\s*[|｜]?\s*)?)+$"
)
_STICKER_MARKER_RE = re.compile(r"\[(?:表情|同表情)(?: #\d+)?\]|\[(?:动画表情|Sticker attached)\]")


#: 剥离真实消息头的元数据方括号（有些快照里头与正文之间没有 `|` 分隔符）。
_STICKER_HEADER_RE = re.compile(
    r"^(?:\s*(?:\[\d{1,2}:\d{2}\]|\[(?:message_id|user_[a-z_]+|sender_[a-z_]+|is_bot|platform|group_[a-z_]+|reply_to|role|title|card):[^\]]*\]|[|｜]))+",
    re.IGNORECASE,
)


def _is_trim_sticker_text(text) -> bool:
    """正文是不是只由表情包占位组成（不含真人文字、不含多行打包）。"""
    s = str(text or "").strip()
    if not s or "\n" in s or s.count("|") > 1:
        return False
    # 先剥离元数据头（兼容带 `|` 与不带 `|` 的快照格式）。
    body = _STICKER_HEADER_RE.sub("", s).strip()
    if "|" in body:
        body = body.rsplit("|", 1)[-1].strip()
    if not body:
        return False
    # 必须至少带一个表情标记，避免把普通重复照片「〔同图 #1〕」误判成表情包。
    if not _STICKER_MARKER_RE.search(body):
        return False
    return bool(_STICKER_PLACEHOLDER_TOKEN_RE.match(body))


def _is_trim_sticker_message(msg) -> bool:
    """裁切预处理用：是不是纯表情包消息（含静态、动图拼图、重复表情占位）。"""
    try:
        if str(_get(msg, "role") or "") != "user":
            return False
        if _get(msg, "files"):
            return False
        content = _get(msg, "content")
        if isinstance(content, (list, tuple)):
            images = 0
            texts = []
            for part in content:
                ptype = _part_type(part)
                if ptype in IMAGE_TYPES:
                    images += 1
                elif ptype == "text":
                    t = str(part.get("text") if isinstance(part, dict) else (getattr(part, "text", "") or ""))
                    if _DERIVED_ANIM_NOTE_RE.match(t.strip()):
                        continue
                    texts.append(t)
                elif isinstance(part, str):
                    if _DERIVED_ANIM_NOTE_RE.match(part.strip()):
                        continue
                    texts.append(part)
                else:
                    return False
            if images > 1:
                return False
            return _is_trim_sticker_text("".join(texts))
        if isinstance(content, str):
            return _is_trim_sticker_text(re.sub(r"\s*（动图\s*·[^）]*）\s*$", "", content))
    except Exception:
        return False
    return False


def _single_image_content_digest(msg) -> str:
    """纯单图消息的内容指纹（裁切重复表情图用）。

    窗口本体里的历史消息常常只剩文本占位（如 `... | [图片]` / `[表情]`），
    图片本体要按 message_id 回宿主消息库找归档文件；也兼容消息自带图分片。
    只认恰好一张图、没有别的正文的 user 消息；读不到内容返回空串。
    """
    try:
        if not (is_single_image_message(msg) or _is_trim_sticker_message(msg)):
            return ""
        content = _get(msg, "content")
        mid = _mid_of_text(text_of_content(content))
        try:
            refs = _media_from_db(mid) if mid else []
        except Exception:
            refs = []
        if isinstance(refs, list) and len(refs) > 1:
            return ""
        rel = ""
        if isinstance(refs, list) and len(refs) == 1:
            rel = str((refs[0] or {}).get("path") or "").strip()
        else:
            inline = []
            if isinstance(content, (list, tuple)):
                for part in content:
                    if _part_type(part) in IMAGE_TYPES:
                        inline.append(str(_get(part, "path") or _get(part, "url") or _get(part, "image_url") or ""))
            if len(inline) == 1:
                rel = inline[0].strip()
            elif len(inline) > 1:
                return ""
        if not rel:
            return ""
        rel = rel.replace("\\", "/")
        root = _data_root()
        target = None
        if root is not None:
            cand = root / rel
            try:
                if cand.is_file():
                    target = cand
            except OSError:
                target = None
        if target is not None:
            h = hashlib.sha256()
            with open(target, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 16), b""):
                    h.update(chunk)
            return "sha256:" + h.hexdigest()
        # 文件读不到就无法确认内容是否同一张，不参与去重（宁可少裁，不误裁）。
        return ""
    except Exception:
        return ""


def _is_head_trim_image_message(msg) -> bool:
    """队首清理视为纯图的 user 消息：普通纯图，再加一条独立表情包。

    批量纯图保留组仍走 _is_pure_image_message，不因此把表情包算进单图口径。
    """
    return _is_pure_image_message(msg) or is_single_sticker_message(msg) or _is_trim_sticker_message(msg)


def _leading_pure_image_run(messages, *, allow_burst: bool) -> int:
    """窗口开头可以摘掉的纯图片 user 消息条数（紧跟一条决策注记才算）。"""
    if not messages:
        return 0
    if not allow_burst:
        if (len(messages) > 1 and _is_head_trim_image_message(messages[0])
                and is_decision_note(messages[1])):
            return 1
        return 0
    if not _is_head_trim_image_message(messages[0]):
        return 0
    sender0 = sender_key_of(text_of_content(_get(messages[0], "content")))
    end = 1
    if sender0:
        while (end < len(messages)
               and _is_head_trim_image_message(messages[end])
               and sender_key_of(text_of_content(_get(messages[end], "content"))) == sender0):
            end += 1
    return end if end < len(messages) and is_decision_note(messages[end]) else 0


#: 框架原文开头那个 [Nov 22 2026 14:06 Sat]。
_RAW_TS_RE = re.compile(r"^\[([A-Z][a-z]{2}) (\d{1,2}) (\d{4}) (\d{1,2}):(\d{2})")


def raw_line_ts(content) -> float:
    """把框架原文开头的时间戳换成秒，认不出就是 0（绝不用当前时间顶上）。"""
    m = _RAW_TS_RE.match(str(text_of_content(content) or "").lstrip())
    if not m:
        return 0.0
    try:
        return time.mktime(time.strptime(
            "%s %s %s %s:%s" % (m.group(1), m.group(2), m.group(3), m.group(4), m.group(5)),
            "%b %d %Y %H:%M"))
    except Exception:
        return 0.0


def pending_tags(item, short_len: int = 5, bot_names=None, bot_ids=None) -> set:
    """给一条待发打上「没什么可接」的类型标签，认不出就是空集合。

    标签：link（带链接）、short（短句）、single_image（单图片）、
    single_sticker（单表情包）、forward（合并转发）、file_video（文件 / 视频）、
    at_other（@ 了别人，用户 m22683）。
    """
    tags = set()
    if not isinstance(item, dict):
        return tags
    text = str(item.get("text") or "")
    body = _text_without_noise(strip_file_placeholders(text))
    media = str(item.get("media") or "")
    refs = [r for r in (item.get("media_refs") or []) if isinstance(r, dict)]
    files = [f for f in (item.get("files") or []) if isinstance(f, dict)]
    if _has_link(text):
        # 用户 m04605：只要带链接就跳过，前后有没有别的话都一样。
        tags.add("link")
    # 用户 m04896 第 8 条：合并转发改成「任意转发」——带不带正文都算。
    if "[Forward" in text:
        tags.add("forward")
    # 用户 m22683：正文里 @ 了别人（不是机器人）也算「没什么可接」。
    # body 已经把引用 / 转发段剥掉了，引用里 @ 谁不算本条艾特。
    self_names = []
    raw_self = item.get("at_self_names")
    if isinstance(raw_self, str):
        raw_self = [raw_self]
    elif not isinstance(raw_self, (list, tuple)):
        raw_self = []
    for one in raw_self:
        s = str(one or "").strip()
        if s and s not in self_names:
            self_names.append(s)
    if bot_ids:
        for one in self_at_names_in_text(str(item.get("raw") or ""), bot_ids):
            if one and one not in self_names:
                self_names.append(one)
    if has_at_other(body, bot_names, self_names):
        tags.add("at_other")
    # 用户 m04896 第 4 条：文件 / 视频（.mp4 这类附件，不是链接）。
    if media in ("file", "video") or files:
        tags.add("file_video")
    if not body:
        if not files and len(refs) <= 1:
            if media == "image":
                tags.add("single_image")
            elif media in ("sticker", "emoji"):
                tags.add("single_sticker")
    elif media not in ("image", "sticker") and _short_len_of(body) <= max(1, int(short_len or 5)):
        # 用户 m07822：带图的消息不是「纯文本短句」——短句规则只管纯文字，
        # 否则「神啊，拯救我」这种带一张图的 5 字消息会被当成短句过滤掉。
        # 行内 emoji 不算附件，仍按纯文本判。
        tags.add("short")
    return tags

#: 框架把图片按 message_id 落在 data/session_media/<sha256(sid)>/<sha256(mid)>/ 下。
#: 窗口里存的是框架记忆的纯文本，图片 part 早没了，只能拿 message_id 反查（v2.85）。
_MEDIA_ROOT = "session_media"
_MID_RE = re.compile(r"\[message_id:\s*([^\]]{1,200})\]")
_MEDIA_ID_CACHE: dict = {}
# v4.76（点柱子 1–9 秒）：这台机器（D 盘）上一次 stat / 目录 scandir 要 2–8ms，
# 一次快照里同一批图会被反复解析几百遍。下面几个进程内记忆把「同一张图」的
# 磁盘操作压到每个进程只剩一次；裁剪真删了文件时由 _media_memos_clear() 作废。
_MEDIA_COPY_MEMO: dict = {}
_PUBLIC_MEDIA_MEMO: dict = {}
_TOUCH_LAST: dict = {}
_MEDIA_MEMO_LIMIT = 8192
_TOUCH_MIN_GAP = 300.0
_PUBLIC_MEDIA_MISSING_TTL = 30.0


def _memo_put(memo: dict, key, value) -> None:
    if len(memo) >= _MEDIA_MEMO_LIMIT:
        memo.clear()
    memo[key] = value


#: 一次快照渲染内的复用表。渲染途中文件不会变，所以同一张图在一次渲染里
#: 只需要查一次磁盘；用 contextvars 而不是全局 dict，是为了让结论只活在
#: 这一次渲染的上下文里，不会带进下一次渲染或别的线程。
_RENDER_MEMO = contextvars.ContextVar("mdp_media_render", default=None)


def media_render_begin() -> None:
    """标记「一次快照渲染开始」，渲染内 public_media/_media_by_ids 只查一次磁盘。"""
    _RENDER_MEMO.set({})


def media_render_state():
    """这一轮渲染的媒体记忆（交给下一次 to_thread 接着用）。"""
    return _RENDER_MEMO.get()


def media_render_resume(memo) -> None:
    """接着用上一段（head 或 tail）的渲染记忆，别在 tail 里从头再查一遍。"""
    _RENDER_MEMO.set(memo if isinstance(memo, dict) else {})


def _render_memo():
    return _RENDER_MEMO.get()


def _media_memos_clear() -> None:
    """缓存文件被删/被清之后作废所有「路径还指着它」的记忆。"""
    _MEDIA_COPY_MEMO.clear()
    _PUBLIC_MEDIA_MEMO.clear()
    _MEDIA_DIRS_MEMO.clear()
    _MID_INDEX_MEMO.clear()


def _media_paths_alive(items) -> bool:
    """缓存里的反查结果是否仍然命中真实文件（0 字节占位也当作已没了）。"""
    if not items:
        return False
    root = _data_root()
    if root is None:
        return False
    for it in items:
        try:
            # v4.76：不再 resolve（一次 resolve 在这台机器上要 2ms 以上），
            # 一次 stat 同时判「是不是普通文件」和「是不是 0 字节」。
            st = os.stat(str(root / str(it.get("path") or "").replace("\\", "/")))
            if st.st_size <= 0 or not stat.S_ISREG(st.st_mode):
                return False
        except OSError:
            return False
    return True


def _find_live_copy(rel: str) -> Optional[Path]:
    """按文件名在 session_media 里找同一个文件的活副本（找不到返回 None）。

    框架把图落在 <session_media>/<会话哈希>/<消息哈希>/<文件>，会话清理只删自己
    那一份。同一条消息在别的会话目录里常常还留着一份同名副本，用户 m05828 图1
    那个「引用自己的图显示已清理、上面那张却好好的」就是这种情况。
    """
    root = _data_root()
    if root is None:
        return None
    parts = str(rel or "").replace("\\", "/").split("/")
    if len(parts) < 2 or parts[0] != _MEDIA_ROOT:
        return None
    name = parts[-1]
    if not name:
        return None
    mid = parts[-2] if len(parts) >= 3 else ""
    base = root / _MEDIA_ROOT
    try:
        for d in base.iterdir():
            if not d.is_dir() or d.name == "archive":
                continue
            for cand in ((d / mid / name) if mid else None, d / name):
                if cand is None:
                    continue
                try:
                    if cand.is_file() and cand.stat().st_size > 0:
                        return cand
                except OSError:
                    continue
    except OSError:
        return None
    return None


def _media_by_ids(content, raw_sid: str = "") -> list:
    """按 content 里的 [message_id: X] 反查框架落盘的图片，返回相对 data 的路径。

    raw_sid 只是加速（框架用「人格名:会话」当 session_id 建目录）；拿不到就
    把所有会话目录都扫一遍，反正 session_media 下只有几个。
    """
    text = text_of_content(content)
    if not text or "[message_id:" not in text:
        return []
    ids = _MID_RE.findall(text)
    if not ids:
        return []
    try:
        from core.utils.path_utils import get_data_path

        base = Path(get_data_path()) / _MEDIA_ROOT
    except Exception:
        return []
    dirs = _session_dirs(raw_sid, base)
    out = []
    misses = []
    for mid in ids:
        mid = mid.strip()
        key = (mid, tuple(dirs))
        fresh = _render_memo()
        if fresh is not None:
            got = fresh.get(("ids", key))
            if got is not None:
                out.extend(got)
                continue
        found = _MEDIA_ID_CACHE.get(key)
        # 用户 m05828 第 1 条：缓存里存的是「反查那一刻的路径」，框架事后清掉某个
        # 会话目录的副本时，这里还留着那条死路径 → 页面显示「图片已清理」，
        # 可同一张图明明还躺在别的会话目录里。命中缓存也必须先确认文件还在。
        if found and fresh is None and not _media_paths_alive(found):
            # v4.76：把「这条路径还活着吗」压成一次 stat（原来 resolve+is_file+
            # stat 三次，这台机器上一次 5ms 以上）。框架挪图/清图随时可能发生，
            # 所以每次命中都复核，不能靠时间窗偷懒（用户 m05828 第 1 条即此）。
            found = None
            _MEDIA_ID_CACHE.pop(key, None)
        if found is None:
            found = _scan_mid_dirs(mid, dirs, base)
            if not found:
                # 目录里扫不到不等于图没了：框架会把旧图挪进 session_media/archive
                # 或整个删掉，而插件在收消息那一刻就留过副本（用户本轮图2：23:22
                # 刚收的图，23:47 就显示「图片已清理」，其实缓存里好好的）。
                found = _media_by_mid_index(mid)
            if not found:
                # 用户 m11618：框架入库时就把图归档成 session_media/archive/<内容哈希>，
                # 形状跟上面两种都不一样（扁平、与消息 id 无关），只能查库认回来。
                found = _media_from_db(mid)
            # 媒体可能稍后才下载完成，不缓存空结果。
            if found:
                if len(_MEDIA_ID_CACHE) >= 2048:
                    _MEDIA_ID_CACHE.clear()
                _MEDIA_ID_CACHE[key] = found
        if fresh is not None:
            fresh[("ids", key)] = found
        if found:
            out.extend(found)
        else:
            misses.append(mid)
    if misses:
        # 会话目录可能刚建出来（目录列表有 5 秒缓存），只有真没找到时才重扫一遍。
        dirs2 = _session_dirs(raw_sid, base, force=True)
        if tuple(dirs2) != tuple(dirs):
            for mid in misses:
                found = _scan_mid_dirs(mid, dirs2, base)
                if not found:
                    found = _media_by_mid_index(mid)
                if not found:
                    found = _media_from_db(mid)
                if found:
                    key2 = (mid, tuple(dirs2))
                    if len(_MEDIA_ID_CACHE) >= 2048:
                        _MEDIA_ID_CACHE.clear()
                    _MEDIA_ID_CACHE[key2] = found
                    fresh = _render_memo()
                    if fresh is not None:
                        fresh[("ids", key2)] = found
                    out.extend(found)
    return out




_MEDIA_DIRS_MEMO: dict = {}
_MEDIA_DIRS_TTL = 5.0


def _session_dirs(raw_sid: str, base: Path, force: bool = False) -> list:
    """session_media 下的会话目录名（raw_sid 对应的排最前）。

    这台机器上一次目录扫描要好几个毫秒，而一条快照里每条消息都要反查图片，
    逐条重扫就是几百毫秒，所以结果缓存 5 秒；真没找到时会 force 重扫一次。
    """
    now = time.monotonic()
    memo_key = str(base)
    memo = _MEDIA_DIRS_MEMO.get(memo_key)
    if memo is not None and not force and now - memo[0] <= _MEDIA_DIRS_TTL:
        names = list(memo[1])
    else:
        names = []
        try:
            if base.is_dir():
                for d in sorted(base.iterdir(), key=lambda x: x.name):
                    if d.is_dir() and d.name != "archive":
                        names.append(d.name)
                _MEDIA_DIRS_MEMO[memo_key] = (now, tuple(names))
        except OSError:
            names = list(memo[1]) if memo is not None else []
    dirs = []
    if raw_sid:
        dirs.append(hashlib.sha256(str(raw_sid).encode("utf-8")).hexdigest())
    for name in names:
        if name not in dirs:
            dirs.append(name)
    return dirs


def _scan_mid_dirs(mid: str, dirs, base: Path) -> list:
    """在给定的会话目录里找这条消息的图，返回相对 data 的路径。"""
    found = []
    mid_hash = hashlib.sha256(mid.encode("utf-8")).hexdigest()
    for sid_hash in dirs:
        folder = base / sid_hash / mid_hash
        try:
            if not folder.is_dir():
                continue
            for f in sorted(folder.iterdir()):
                # 框架对转发卡里没下载下来的图会落一个 0 字节占位文件，
                # 反查出来只会让页面显示一张裂图，直接跳过（用户 m33994 图1）。
                try:
                    if not f.is_file() or f.stat().st_size <= 0:
                        continue
                except OSError:
                    continue
                found.append(
                    {
                        "path": "%s/%s/%s/%s" % (_MEDIA_ROOT, sid_hash, mid_hash, f.name),
                        "mime": mimetypes.guess_type(f.name)[0] or "",
                    }
                )
            if found:
                # 同一条消息可能被好几个会话目录各存一份，取第一个就够
                break
        except OSError:
            continue
    return found

def _mid_of_text(text) -> str:
    """从一行消息原文里取 message_id（没有就空串）。"""
    m = _MID_RE.search(str(text or ""))
    return m.group(1).strip() if m else ""


def _state_messages(st) -> list:
    """取某个会话的窗口消息列表（没有就空）。"""
    try:
        return list(getattr(st, "messages", None) or [])
    except Exception:
        return []

def media_map_of(msgs) -> dict:
    """窗口状态 -> {message_id: [media...]}，给 attach_window_images 用。

    用户 m22856 图1：一条「动图＋文字」的消息正文里根本没有 [图片] 占位，按占位
    反查永远挂不上图，模型那边只剩一句干文字。窗口状态里明明记着这条消息的
    media（收消息那一刻就留了副本），按 message_id 建张表，挂图那一步按表来。
    """
    out = {}
    for m in msgs or []:
        try:
            refs = _get(m, "media") or []
        except Exception:
            refs = []
        if not refs:
            continue
        mid = _mid_of_text(_get(m, "raw") or _get(m, "text") or "")
        if not mid:
            continue
        bucket = out.setdefault(mid, [])
        for r in refs:
            if isinstance(r, dict):
                bucket.append(r)
    return out


def _materialize_session_media(rel: str, raw_sid: str, mid: str,
                               force: bool = False) -> str:
    """把插件缓存里的图复制成框架认得的 session_media 路径。

    框架的 resolve_media_references 只认 <data>/session_media 下的真实文件；
    with_owned_images 也只收 session_media/<会话哈希>/<消息哈希>/<文件> 或
    archive/<内容哈希> 两种形状。插件自己按 URL 抓下来的图（sha1(url).gif）
    两边都不满足，塞进去会被整段丢掉（用户 m22856 图1 就是这张动图）。

    force=True：本来就落在 session_media 下的文件也照样复制一份进本消息目录。
    派生图是 session_media/derived/mdp_*.jpg 这种共享文件名，不复制就落在 owned
    形状之外，工具结果那条路会被框架当成「不是这条消息的图」丢掉（用户 m00969）。
    """
    root = _data_root()
    if root is None or not raw_sid or not mid:
        return ""
    rel = str(rel or "").replace("\\", "/").strip().lstrip("/")
    if not rel:
        return ""
    if rel.startswith(_MEDIA_ROOT + "/") and not force:
        return rel if ensure_media_file(rel) else ""
    src = root / rel
    try:
        size = src.stat().st_size
    except OSError:
        return ""
    if size <= 0 or not src.is_file():
        return ""
    name = rel.rsplit("/", 1)[-1]
    if not name or name.startswith("."):
        return ""
    target_rel = "%s/%s/%s/%s" % (
        _MEDIA_ROOT,
        hashlib.sha256(str(raw_sid).encode("utf-8")).hexdigest(),
        hashlib.sha256(str(mid).encode("utf-8")).hexdigest(),
        name,
    )
    target = root / target_rel
    try:
        if not (target.is_file() and target.stat().st_size == size):
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.parent / (name + ".mdmirror")
            shutil.copyfile(src, tmp)
            os.replace(tmp, target)
        _touch_cache_file(src)
        return target_rel
    except Exception:
        return ""


def _media_by_mid_index(mid: str) -> list:
    """按消息哈希回插件自己的索引里找副本（原图已被框架挪走/清掉时的兜底）。

    框架落图的形状是 session_media/<会话哈希>/<消息哈希>/<文件>，_index.json 的
    byPath 记的就是这个原路径；所以拿 message_id 的 sha256 去 byPath 里找中间那
    一段，就能认回「这条消息的图」。命中说明插件当年确实存过副本，页面应当显示
    缩略图，而不是「图片已清理」（用户本轮图2）。
    """
    cache = _media_cache_root()
    root = _data_root()
    if cache is None or root is None:
        return []
    mid_hash = hashlib.sha256(str(mid).encode("utf-8")).hexdigest()
    try:
        by_path = _index_load(cache).get("byPath") or {}
    except Exception:
        return []
    out = []
    seen = set()
    for name in _by_mid_index(cache, by_path).get(mid_hash) or []:
        if not name or name in seen:
            continue
        path = cache / name
        try:
            if not path.is_file() or path.stat().st_size <= 0:
                continue
        except OSError:
            continue
        seen.add(name)
        try:
            rel = path.relative_to(root).as_posix()
        except Exception:
            continue
        out.append({"path": rel, "mime": mimetypes.guess_type(name)[0] or ""})
    if out:
        # 命中的副本刚被页面用到，把写入时间推一下，别让裁剪把它当最老的删掉。
        for item in out:
            _touch_cache_file(cache / Path(item["path"]).name)
    return out


_PIC_SIG_MEMO = {}


def _pic_sig(path):
    """16×16 灰度指纹 + 原尺寸，用来判断两张图是不是同一张（大小不同也算）。"""
    try:
        st = path.stat()
    except OSError:
        return None
    key = (str(path), int(st.st_size), int(st.st_mtime_ns))
    if key in _PIC_SIG_MEMO:
        return _PIC_SIG_MEMO[key]
    got = None
    try:
        from PIL import Image
        with Image.open(path) as im:
            size = (int(im.width), int(im.height))
            try:
                # JPEG 走 DCT 域直接缩，不用把 2560×1440 整张解出来
                im.draft("L", (32, 32))
            except Exception:
                pass
            got = (list(im.convert("L").resize((16, 16)).tobytes()), size)
    except Exception:
        got = None
    if len(_PIC_SIG_MEMO) > 4096:
        _PIC_SIG_MEMO.clear()
    _PIC_SIG_MEMO[key] = got
    return got


def _same_picture(a, b) -> bool:
    """a、b 是同一张图，且其中一张是另一张缩下来的（长边 1280 那份是压缩副本）。"""
    if not a or not b:
        return False
    ga, sa = a
    gb, sb = b
    if sa == sb:
        return False
    small, big = (sa, sb) if max(sa) < max(sb) else (sb, sa)
    if max(small) > 1280 or max(big) <= 1280:
        return False
    diff = sum(abs(x - y) for x, y in zip(ga, gb)) / float(len(ga) or 1)
    return diff <= 4.0


def _drop_downscaled_copies(refs) -> list:
    """同一张图的原件和压缩副本都在索引里时只留原件（用户 m18926）。

    框架准备请求时会把大图压一份放进消息目录，插件按 message_id 扫索引时原件和
    压缩副本都会被当成原图，页面就并排画两遍。压缩副本的长边正好是 1280、原件比
    它大，所以「同一张图 + 长边更小」的那份剔掉。
    """
    if len(refs) < 2:
        return refs
    root = _data_root()
    if root is None:
        return refs
    sigs = []
    for ref in refs:
        try:
            sigs.append(_pic_sig(root / str((ref or {}).get("path") or "")))
        except Exception:
            sigs.append(None)
    keep = []
    for i, ref in enumerate(refs):
        drop = False
        for j in range(len(refs)):
            if i == j or not sigs[i] or not sigs[j]:
                continue
            if _same_picture(sigs[i], sigs[j]) and max(sigs[i][1]) < max(sigs[j][1]):
                drop = True
                break
        if not drop:
            keep.append(ref)
    return keep


def original_media_for_mid(mid: str) -> list:
    """按 message_id 反查这条消息在聊天里**原本**的图（剔掉模型侧派生图）。

    用户 m21787 图3/图4：请求记录里存的是发给模型的那一份——动图被拼成九宫格、
    大图被压成静态，文件名是 session_media/derived/mdp_<digest>_<tag>.jpg。美化档
    要显示聊天里原本那张，可记录里只有派生图。派生图复制进消息目录后文件名仍以
    mdp_ 开头，按前缀剔掉就能把原图认回来；索引里没有原图时返回空，调用方保持原样。
    """
    out = []
    for ref in _media_by_mid_index(mid) or []:
        name = str((ref or {}).get("path") or "").rsplit("/", 1)[-1]
        if not name or name.startswith("mdp_"):
            continue
        out.append(ref)
    return _drop_downscaled_copies(out)


_MEDIA_NAMES_MEMO = {}


def _media_cache_names(cache: Path) -> list:
    """缓存目录里的文件名（带目录 mtime 记忆：投影时每条消息都要查一次）。"""
    try:
        stamp = cache.stat().st_mtime_ns
    except OSError:
        return []
    key = str(cache)
    got = _MEDIA_NAMES_MEMO.get(key)
    if got and got[0] == stamp:
        return got[1]
    names = []
    try:
        for f in cache.iterdir():
            if f.is_file() and not f.name.startswith("_") and f.name != "media_owners.json":
                names.append(f.name)
    except Exception:
        names = []
    _MEDIA_NAMES_MEMO[key] = (stamp, names)
    return names


def media_cache_by_digest(digest: str) -> list:
    """按派生图名里的源图摘要去缓存目录捞原图（用户 m12814 图3）。

    老快照里这条消息的 message_id 早就不在 _index.json 里了（框架清过消息库），
    _media_by_mid_index 一条都认不回来，美化档就退回模型侧那张九宫格拼图。可派生图
    名 mdp_<digest>_<tag>.jpg 里的 digest 就是原图缓存文件名的前缀，按前缀扫一遍
    缓存目录就能把动图原图找回来。
    """
    key = str(digest or "").strip().lower()
    if len(key) < 16:
        return []
    cache = _media_cache_root()
    root = _data_root()
    if cache is None or root is None:
        return []
    out = []
    for name in _media_cache_names(cache):
        if not name.lower().startswith(key):
            continue
        path = cache / name
        try:
            if not path.is_file() or path.stat().st_size <= 0:
                continue
        except OSError:
            continue
        try:
            rel = path.relative_to(root).as_posix()
        except Exception:
            continue
        out.append({"path": rel, "mime": mimetypes.guess_type(name)[0] or ""})
    if out:
        # 刚被页面用到的副本推一下写入时间，别让裁剪把它当最老的删掉。
        for item in out:
            _touch_cache_file(cache / Path(item["path"]).name)
    return out


# 用户 m11618（2026-10-29）：群里的图显示「图片已清理」，查下来一张都没丢——
# 框架在消息入库时把图片复制成 session_media/archive/<内容哈希>，并把这条消息
# chain 里的 element.file 换成那个归档路径（core/chat/message_history.py:33
# _archive_media、:89 写进 chain，file_type = "archive"）。archive 是扁平文件、
# 名字与 message_id 无关，所以上面两种「按会话目录」「按消息哈希」的反查永远
# 碰不到它。这里直接读框架的消息库，把归档过的图认回来。
_MEDIA_DB_CACHE = {}
_MEDIA_DB_LIMIT = 1024


_EXT_BY_MIME = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
}


def _sniff_image_mime(path) -> str:
    """archive 里的文件名是内容哈希、没有后缀，靠前 16 字节猜一下类型。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return ""
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"BM"):
        return "image/bmp"
    return ""


def _refs_from_chain(chain, root: Path) -> list:
    """从框架消息库里那条 chain 认出归档过的图（v4.46，用户 m22856）。

    形状：session_media/archive/<内容哈希>，扁平、无后缀、与 message_id 无关，
    只能靠 chain 里 element.file 指回来。文件没了就当没有。
    """
    try:
        items = json.loads(chain) if isinstance(chain, (str, bytes, bytearray)) else chain
    except Exception:
        return []
    out, seen = [], set()
    for el in items or []:
        if not isinstance(el, dict):
            continue
        if str(el.get("type") or "") not in ("image", "sticker", "emoji"):
            continue
        if str(el.get("file_type") or "") != "archive":
            continue
        rel = str(el.get("file") or "").strip().replace("\\", "/")
        if not rel or rel in seen:
            continue
        target = root / rel
        try:
            if not target.is_file() or target.stat().st_size <= 0:
                continue
        except OSError:
            continue
        seen.add(rel)
        out.append({"path": rel,
                    "mime": str(el.get("mime") or "") or _sniff_image_mime(target)})
    return out


#: 用户 m20315 第 1 条：异步工具（nai 出图这类）自己把图发进群里，框架的
#: message_history 会把它记成一条 direction='outgoing' 的记录；bot 自己的回复
#: 一定带 llm_message_id，工具发的没有。所以从完成通知那一刻往回走，遇到第一条
#: 带 llm_message_id 的出站记录就停，中间那些纯图记录就是这一轮的产出。
_TOOL_MEDIA_LOOKBACK = 300.0
_TOOL_MEDIA_LIMIT = 9


def recent_tool_media(raw_sid: str, until: float = 0.0, skip=()) -> list:
    """取「工具刚发出去的那批图」，给工具回调那条 assistant 挂上（用户 m20315）。"""
    raw_sid = str(raw_sid or "").strip()
    if not raw_sid:
        return []
    root = _data_root()
    if root is None:
        return []
    db = root / "data.db"
    try:
        if not db.is_file():
            return []
        import sqlite3

        end = float(until or 0.0) or time.time()
        con = sqlite3.connect("file:%s?mode=ro" % db.as_posix(), uri=True, timeout=1.0)
        try:
            rows = con.execute(
                "SELECT chain, llm_message_id FROM messages"
                " WHERE session_id=? AND direction='outgoing'"
                " AND timestamp>=? AND timestamp<=?"
                " ORDER BY timestamp DESC LIMIT 40",
                (raw_sid, end - _TOOL_MEDIA_LOOKBACK, end + 1.0),
            ).fetchall()
        finally:
            con.close()
    except Exception:
        logger.debug("[multi-decision] 读工具出站图失败（已忽略）", exc_info=True)
        return []
    skip = {str(p or "").replace("\\", "/") for p in (skip or ())}
    out, seen = [], set()
    for chain, llm_id in rows or []:
        if str(llm_id or "").strip():
            break  # 到 bot 自己的回复了，再往前不是这一批工具产出
        for ref in _refs_from_chain(chain, root):
            rel = ref["path"]
            if rel in seen or rel in skip:
                continue
            seen.add(rel)
            out.append(ref)
            if len(out) >= _TOOL_MEDIA_LIMIT:
                return out
    return out


def tool_media_from_records(records, root, until: float = 0.0, skip=()) -> list:
    """从框架消息历史里挑出「工具刚发出去的那批图」（用户 m20315 第 1 条）。

    和 recent_tool_media 同一套判断，只是数据来自 ctx.message_history——那是框架
    自己的连接池，不受「另开一个只读连接读 WAL」的限制（真机上那样开常常直接
    报 file is not a database）。records 必须是从新到旧。
    """
    if root is None:
        return []
    end = float(until or 0.0) or time.time()
    skip = {str(p or "").replace("\\", "/") for p in (skip or ())}
    out, seen = [], set()
    for rec in records or ():
        try:
            if str(getattr(rec, "direction", "") or "") != "outgoing":
                continue
            ts = float(getattr(rec, "timestamp", 0) or 0)
        except (TypeError, ValueError):
            continue
        if ts and (ts < end - _TOOL_MEDIA_LOOKBACK or ts > end + 1.0):
            continue
        # bot 自己的回复一定带 llm_message_id，工具发的没有。已经收到图之后再遇到
        # 它，说明这一批到头了；还没收到就继续往前找（完成通知可能晚于回复）。
        if out and str(getattr(rec, "llm_message_id", "") or "").strip():
            break
        chain = getattr(rec, "_serialized_chain", None)
        if chain is None:
            chain = getattr(rec, "chain", None)
        for ref in _refs_from_chain(chain, root):
            rel = ref["path"]
            if rel in seen or rel in skip:
                continue
            seen.add(rel)
            out.append(ref)
            if len(out) >= _TOOL_MEDIA_LIMIT:
                return out
    return out


def _tool_note_text(content) -> str:
    """工具回调的正文：list content 只取 text part，别把图片占位算进正文。"""
    if isinstance(content, list):
        return "".join(str(p.get("text") or "") for p in content
                       if isinstance(p, dict) and str(p.get("type") or "") == "text")
    return str(content or "")


def _tool_note_payload(content: str, refs) -> object:
    """工具回调的 content：没图就是纯文本，有图就拼成带 kira_image_ref 的 list。"""
    parts = [{"type": "text", "text": content}]
    for ref in refs or ():
        if not isinstance(ref, dict):
            continue
        rel = str(ref.get("path") or "").strip().replace("\\", "/")
        if not rel:
            continue
        parts.append({"type": "kira_image_ref", "path": rel,
                      "mime_type": str(ref.get("mime") or "") or "image/png",
                      "detail": "high"})
    return parts if len(parts) > 1 else content


def _attached_media_paths(messages) -> set:
    """窗口里已经挂过的图，别重复挂到新的工具回调上。"""
    out = set()
    for m in messages or []:
        content = _get(m, "content")
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and str(part.get("type") or "") == "kira_image_ref":
                rel = str(part.get("path") or "").strip().replace("\\", "/")
                if rel:
                    out.add(rel)
    return out



_MID_INDEX_MEMO: dict = {}


def _by_mid_index(cache: Path, by_path: dict) -> dict:
    """把 _index.json 的 byPath 反着建成「消息哈希 → 缓存文件名」。

    每条快照里每条消息都要走一次兜底查找，直接遍历几千条 byPath 就是几百毫秒，
    所以按 byPath 的条数缓存一份反向表（条数变了就重建）。
    """
    memo_key = str(cache)
    memo = _MID_INDEX_MEMO.get(memo_key)
    if memo is not None and memo[0] == len(by_path):
        return memo[1]
    table: dict = {}
    for rel_key, name in by_path.items():
        name = str(name or "")
        if not name:
            continue
        parts = str(rel_key).split("/")
        if len(parts) < 3:
            continue
        table.setdefault(parts[-2], []).append(name)
    _MID_INDEX_MEMO[memo_key] = (len(by_path), table)
    return table

def _media_from_db(mid: str) -> list:
    """按 message_id 查框架消息库，返回它归档过的图片路径（相对 data）。

    只读打开 data.db（mode=ro），查一条就关，不长期持有连接——框架自己开着 WAL，
    读不受影响；库被锁、老版本没这张表，一律当「没有」，不影响原有反查链。
    """
    mid = str(mid or "").strip()
    if not mid:
        return []
    hit = _MEDIA_DB_CACHE.get(mid)
    if hit and _media_paths_alive(hit):
        return hit
    root = _data_root()
    if root is None:
        return []
    db = root / "data.db"
    try:
        if not db.is_file():
            return []
        import sqlite3

        con = sqlite3.connect("file:%s?mode=ro" % db.as_posix(), uri=True, timeout=1.0)
        try:
            row = con.execute(
                "SELECT chain FROM messages WHERE platform_message_id=? LIMIT 1", (mid,)
            ).fetchone()
        finally:
            con.close()
    except Exception:
        logger.debug("[multi-decision] 读消息库认图失败（已忽略）", exc_info=True)
        return []
    chain = row[0] if row else None
    if not chain:
        return []
    out = _refs_from_chain(chain, root)
    if out:
        if len(_MEDIA_DB_CACHE) >= _MEDIA_DB_LIMIT:
            _MEDIA_DB_CACHE.clear()
        _MEDIA_DB_CACHE[mid] = out
    return out


def burst_media_for_mid(mid: str, hidden: int = 0) -> list:
    """连发折叠消息的全部原图（美化档用）：从框架消息库按 message_id 取回。

    记录里只存发给模型的那几张，被折叠的图不落记录；美化档要允许看到它们，
    由调用方核对「现有张数 + 提示的未发张数 == 全部张数」后再使用。
    """
    return _media_from_db(mid)


def _chain_text(items, *, with_names: bool = False) -> str:
    """把框架消息库里的 chain 拼成一句正文（图片只留 [图片] 占位）。

    用户 m08415：引用块里的正文是消息到达时就固化下来的，被引消息被裁出窗口后
    文字还在；这里只给「窗口里也找不到」的那条兜底，形状跟窗口里的 raw 对齐。
    """
    bits = []
    for el in items or []:
        if not isinstance(el, dict):
            continue
        typ = str(el.get("type") or "")
        if typ == "text":
            text = str(el.get("text") or "").strip()
            if text:
                bits.append(text)
        elif typ in ("image", "sticker"):
            bits.append("[图片]")
        elif typ == "emoji":
            bits.append("[表情]")
        elif typ == "forward":
            bits.append("[Forward]")
        elif typ == "at":
            nick = str(el.get("nickname") or "").strip()
            bits.append("@" + nick if nick else "@")
        elif typ in ("record", "video", "file"):
            label = {"record": "[语音]", "video": "[视频]", "file": "[文件]"}[typ]
            if with_names:
                nm = str(el.get("name") or "").strip()
                if nm:
                    label = label[:-1] + " " + nm + "]"
            bits.append(label)
        # reply 壳不重复带出来：被引内容在后面的 text 段里
    return " ".join(bits).strip()


def _sid_tail(sid: str) -> str:
    """把「樱井桃华:gm:1145141974」和「gm:1145141974」看成同一个会话。

    用户 m08991：取回来的内容必须是对的。老库里 session_id 有的带 bot 名前缀、
    有的不带，精确匹配会漏；但只按消息号兜又可能撞到别的会话，所以先归一化再比。
    """
    parts = str(sid or "").split(":")
    return ":".join(parts[1:]) if len(parts) >= 3 else str(sid or "")


def _quote_reply_from_db(con, mid: str, raw_sid: str = "") -> dict:
    """从宿主消息 chain 的 reply 段找回被引原文（用户 m30556 图3）。

    被引的 bot 视频没进上下文，宿主 message_history 也没把它存成一条 messages 行；
    但引用它的那条消息的 chain 里嵌着 reply.message_id + reply.chain。按编号找到
    引用壳就把内嵌原文取回来；同号多候选认不出会话时不猜（与本体消息回查同口径）。
    """
    try:
        rows = con.execute(
            "SELECT chain, sender_name, timestamp, session_id FROM messages "
            "WHERE chain LIKE ? ORDER BY timestamp DESC LIMIT 30",
            ("%" + mid + "%",),
        ).fetchall()
    except Exception:
        return {}
    hits = []
    for chain, sname, sts, ssid in rows or []:
        try:
            items = json.loads(chain) if isinstance(chain, (str, bytes, bytearray)) else chain
        except Exception:
            continue
        for el in items or []:
            if not isinstance(el, dict) or str(el.get("type") or "") != "reply":
                continue
            if str(el.get("message_id") or "").strip() != mid:
                continue
            rchain = el.get("chain")
            if not isinstance(rchain, list) or not rchain:
                continue
            hits.append((rchain, str(sname or ""), float(sts or 0.0), str(ssid or "")))
    if not hits:
        return {}
    if raw_sid:
        same = [h for h in hits if _sid_tail(h[3]) == _sid_tail(raw_sid)]
        if same:
            hits = same
    uniq = {}
    for rc, sn, sts, ssid in hits:
        key = json.dumps(rc, ensure_ascii=False, sort_keys=True, default=str)
        uniq.setdefault(key, (rc, sn, sts, ssid))
    if len(uniq) > 1:
        logger.debug("[multi-decision] 引用 %s 有多份不同原文，认不出用哪份，不猜", mid)
        return {}
    rc, sn, sts, ssid = next(iter(uniq.values()))
    root = _data_root()
    return {
        "text": _chain_text(rc, with_names=True),
        "media": _refs_from_chain(rc, root) if root is not None else [],
        # 内嵌 chain 的 text 段已带时间和昵称，sender/ts 留空，避免 view_quote 再拼一遍。
        "sender": "",
        "ts": 0.0,
    }


def _quote_row_from_db(mid: str, raw_sid: str = "") -> dict:
    """按 message_id 从框架消息库取一条消息的正文与图（只读，查一条就关）。

    用户 m08415：窗口裁切只动插件自己的内存，框架的 messages 表是全量历史，
    被引消息滚出窗口后只能从这里回源。会话对得上优先，对不上再按 id 兜一次
    ——老库里 session_id 可能带 bot 名前缀，插件手里的 raw_sid 不一定一致。
    """
    mid = str(mid or "").strip()
    if not mid:
        return {}
    root = _data_root()
    if root is None:
        return {}
    db = root / "data.db"
    try:
        if not db.is_file():
            return {}
        import sqlite3

        reply_hit = None
        con = sqlite3.connect("file:%s?mode=ro" % db.as_posix(), uri=True, timeout=1.0)
        try:
            row = None
            if raw_sid:
                row = con.execute(
                    "SELECT chain, sender_name, timestamp FROM messages "
                    "WHERE platform_message_id=? AND session_id=? LIMIT 1",
                    (mid, raw_sid),
                ).fetchone()
            if row is None:
                # 老库里 session_id 可能带 bot 名前缀，精确匹配不到就按 id 兜；
                # 但同号跨会话时不能猜——只有唯一一条、或能按会话尾巴认出来才用。
                rows = con.execute(
                    "SELECT chain, sender_name, timestamp, session_id FROM messages "
                    "WHERE platform_message_id=? LIMIT 5",
                    (mid,),
                ).fetchall()
                if len(rows) == 1:
                    row = rows[0][:3]
                elif rows:
                    tail = _sid_tail(raw_sid)
                    same = [r for r in rows if _sid_tail(r[3]) == tail]
                    if len(same) == 1:
                        row = same[0][:3]
                    else:
                        logger.debug(
                            "[multi-decision] 消息号 %s 在 %d 个会话里都有，认不出是哪一个，不猜",
                            mid, len(rows),
                        )
            if row is None:
                # 用户 m30556 图3：本体消息没落库，但引用它的消息 chain 里嵌着原文。
                reply_hit = _quote_reply_from_db(con, mid, raw_sid)
        finally:
            con.close()
    except Exception:
        logger.debug("[multi-decision] 读消息库找引用失败（已忽略）", exc_info=True)
        return {}
    if not row:
        return reply_hit or {}
    chain = row[0]
    try:
        items = json.loads(chain) if isinstance(chain, (str, bytes, bytearray)) else chain
    except Exception:
        items = []
    return {
        "text": _chain_text(items),
        "media": _refs_from_chain(items, root),
        "sender": str(row[1] or ""),
        "ts": float(row[2] or 0.0),
    }


#: v4.46（用户 m22856）：一条消息一条消息地查库太贵——真机上一张「文字＋动图」
#: 的消息要走 _media_from_db，一次 1.2 秒；整窗 80 条就是一分半，请求直接卡死。
#: 所以改成「一次请求批量反查一遍」，库里读不出来就歇 5 分钟再试，别每轮都白等。
_MEDIA_DB_DOWN_UNTIL = 0.0
_MEDIA_DB_CHUNK = 300


_MEDIA_DIRS_CACHE = {}
_MEDIA_DIRS_TTL = 60.0


def _media_dirs(raw_sid: str, base: Path) -> list:
    """反查时要扫的会话目录：先本会话，再其余会话（顺序固定，缓存键才稳）。

    列一次 session_media 要几十毫秒（archive 里上千个文件），一次请求一次就够，
    60 秒内的重复调用直接用上次的结果。
    """
    key = str(base)
    hit = _MEDIA_DIRS_CACHE.get(key)
    if hit and (time.time() - hit[0]) < _MEDIA_DIRS_TTL:
        own = hit[1]
        if raw_sid:
            me = hashlib.sha256(str(raw_sid).encode("utf-8")).hexdigest()
            if me not in own:
                own = [me] + list(own)
        return own
    dirs = []
    if raw_sid:
        dirs.append(hashlib.sha256(str(raw_sid).encode("utf-8")).hexdigest())
    try:
        if base.is_dir():
            for d in sorted(base.iterdir(), key=lambda x: x.name):
                if d.is_dir() and d.name != "archive" and d.name not in dirs:
                    dirs.append(d.name)
    except OSError:
        pass
    _MEDIA_DIRS_CACHE[key] = (time.time(), list(dirs))
    if len(_MEDIA_DIRS_CACHE) > 64:
        _MEDIA_DIRS_CACHE.clear()
    return dirs


def _media_scan_mid(mid: str, base: Path, dirs) -> list:
    """框架自己落的那些图：session_media/<会话哈希>/<消息哈希>/<文件>。"""
    mid_hash = hashlib.sha256(mid.encode("utf-8")).hexdigest()
    for sid_hash in dirs:
        folder = base / sid_hash / mid_hash
        found = []
        try:
            if not folder.is_dir():
                continue
            for f in sorted(folder.iterdir()):
                try:
                    if not f.is_file() or f.stat().st_size <= 0:
                        continue
                except OSError:
                    continue
                found.append({"path": "%s/%s/%s/%s" % (_MEDIA_ROOT, sid_hash, mid_hash, f.name),
                              "mime": mimetypes.guess_type(f.name)[0] or ""})
        except OSError:
            continue
        if found:
            return found
    return []


def _media_bulk(texts, raw_sid: str = "") -> dict:
    """把一批消息里能认回来的图一次查完，返回 {message_id: [ref...]}。

    顺序与 _media_by_ids 完全一致，只是把「索引加载」「库连接」这两件贵事
    从「每条消息一次」压成「每次请求一次」：① 框架 session_media 目录；
    ② 插件自己的 _index.json 副本；③ 框架消息库里归档过的原图。
    """
    mids, seen_ids = [], set()
    for t in texts or []:
        for mid in _MID_RE.findall(str(t or "")):
            mid = mid.strip()
            if mid and mid not in seen_ids:
                seen_ids.add(mid)
                mids.append(mid)
    out = {}
    if not mids:
        return out
    try:
        from core.utils.path_utils import get_data_path

        base = Path(get_data_path()) / _MEDIA_ROOT
    except Exception:
        return out
    dirs = _media_dirs(raw_sid, base)
    key_dirs = tuple(dirs)
    pend = []
    for mid in mids:
        key = (mid, key_dirs)
        hit = _MEDIA_ID_CACHE.get(key)
        if hit and _media_paths_alive(hit):
            out[mid] = hit
            continue
        found = _media_scan_mid(mid, base, dirs)
        if found:
            out[mid] = found
            _MEDIA_ID_CACHE[key] = found
        else:
            pend.append(mid)
    cache = _media_cache_root()
    if pend and cache is not None:
        try:
            by_path = _index_load(cache).get("byPath") or {}
        except Exception:
            by_path = {}
        if by_path:
            by_hash = {}
            for rel_key, name in by_path.items():
                parts = str(rel_key or "").split("/")
                if len(parts) >= 3 and name:
                    by_hash.setdefault(parts[-2], []).append(str(name))
            still = []
            for mid in pend:
                names = by_hash.get(hashlib.sha256(mid.encode("utf-8")).hexdigest()) or []
                found, used = [], set()
                for name in names:
                    if name in used:
                        continue
                    path = cache / name
                    try:
                        if not path.is_file() or path.stat().st_size <= 0:
                            continue
                    except OSError:
                        continue
                    used.add(name)
                    try:
                        rel = path.relative_to(base.parent).as_posix()
                    except Exception:
                        continue
                    found.append({"path": rel,
                                  "mime": mimetypes.guess_type(name)[0] or ""})
                if found:
                    out[mid] = found
                    _MEDIA_ID_CACHE[(mid, key_dirs)] = found
                else:
                    still.append(mid)
            pend = still
    if pend:
        root = _data_root()
        db = (root / "data.db") if root is not None else None
        if db is not None and db.is_file() and time.time() >= _MEDIA_DB_DOWN_UNTIL:
            import sqlite3

            got = {}
            try:
                con = sqlite3.connect("file:%s?mode=ro" % db.as_posix(), uri=True, timeout=1.0)
                try:
                    for i in range(0, len(pend), _MEDIA_DB_CHUNK):
                        chunk = pend[i:i + _MEDIA_DB_CHUNK]
                        sql = ("SELECT platform_message_id, chain FROM messages "
                               "WHERE platform_message_id IN (%s)") % ",".join("?" * len(chunk))
                        for pmid, chain in con.execute(sql, chunk):
                            refs = _refs_from_chain(chain, root)
                            if refs:
                                got[str(pmid)] = refs
                finally:
                    con.close()
            except Exception:
                globals()["_MEDIA_DB_DOWN_UNTIL"] = time.time() + 300.0
                logger.debug("[multi-decision] 批量读消息库认图失败（5 分钟内不再试）", exc_info=True)
            for mid, refs in got.items():
                out[mid] = refs
                _MEDIA_ID_CACHE[(mid, key_dirs)] = refs
                _MEDIA_DB_CACHE[mid] = refs
    return out


# 框架会在会话清理时删掉 session_media 里的旧图（core/chat/session_media_manager），
# 但记录里那个路径还挂着，页面就只剩一张裂图（用户 m01008 图1）。
# 所以第一次见到图片就复制一份到插件自己的缓存目录：以后原图被清掉、
# 或者在快照里回看，也都还能显示。前端拿到的仍是「相对 data 的路径」，
# 只是换成 plugin_data/<插件>/media_cache/...，/media 同样放行这个目录。
_PLUGIN_ID = "kira-ai-plugin-multi-decision"
_MEDIA_CACHE_DIR = "media_cache"
#: 用户 m10400 图2：原来 8MB，超过就不复制——11-14 那两张 11.2MB / 15.3MB 的
#: 大截图因此一张副本都没留，框架清掉 session_media 之后回看只剩「图片已清理」。
#: 提到 32MB，正常截图（含长图）都能留一份。
_MEDIA_COPY_LIMIT = 32 * 1024 * 1024
_MEDIA_CACHE_LIMIT = 2000
#: 用户 m11091 第 11 条：图片缓存的另外两条保留线，0 = 不限
_MEDIA_CACHE_KEEP_DAYS = 0
_MEDIA_CACHE_MAX_MB = 0
#: 一个会话留几条决策记录（v3.91，用户 m05834）。只留最近几条，窗口里拼的又只取
#: 最后两条——决策是「辅助判断」，不是流水账，攒多了只会把历史挤长。
DECISION_KEEP = 20
#: v3.67（用户 m20117）：超张数 / 超容量不立刻删——新收的图先留缓冲，
#: 之后被下一次复制触发的清理带走（不然刚发的一张图可能马上就没了）。
#: 用户 m06046 图2：原来只护 5 分钟，刚决策完回头一看图没了；改成 2 小时。
_MEDIA_PRUNE_GRACE = 7200.0
#: 用户 m17864：其他缓存不再设张数上限，图片与重试记录都只按保留天数清理；
#: 保留天数由 WindowManager 初始化时注册的 fn(sid) -> 天数（0=不限）提供。
#: 用户 m24990：其他图片也按会话取保留天数；fn(sid) -> 天数（0=不限）。
_OTHER_MEDIA_KEEP_DAYS = None
#: 用户 m18059 第 4 条：图片缓存三条线按会话取值的回调。
#: 签名 fn(sid) -> (张数, 天数, 容量MB)；WindowManager 初始化时注册，拿不到就用模块级值。
_MEDIA_SESSION_LIMITS = None


def set_media_cache_limit(n) -> None:
    """把配置里的「图片缓存上限」落到模块级（用户 m10749 第 5 条）。

    口径（用户本轮）：**每个群组各自的上限**，不是整个缓存目录的总上限——
    总上限 = 这个值 × 群组数量，_prune_media_cache 按群组桶分别裁。
    缓存裁剪发生在模块级函数里（_store_cache / _cache_media_file 深路径），
    拿不到插件实例，所以由 WindowManager 初始化时把值写进来。0 / 非法值
    回落默认 600，免得配置写坏了把缓存全删光。
    """
    global _MEDIA_CACHE_LIMIT
    try:
        v = int(n)
    except (TypeError, ValueError):
        v = 0
    _MEDIA_CACHE_LIMIT = v if v > 0 else 600
# 私聊（dm:）窗口的独立存档（用户 m06348 第 6 条）：群聊的窗口只活在进程里，
# 重启就从框架记忆重新攒；私聊要保持「只要开着决策就一直收、一直缓存」，
# 所以单独落一份盘，重启后接回来。
_DM_WINDOW_FILE = "window_dm.json"
_DM_WINDOW_SAVE_GAP = 3.0


_DATA_URL_RE = re.compile(r"^data:(?P<mime>[^;,]{1,80});base64,(?P<data>[A-Za-z0-9+/=\s]{64,})$")


_DATA_ROOT_MEMO = {}


def _data_root() -> Optional[Path]:
    try:
        from core.utils.path_utils import get_data_path

        # v25 G3：读取一条大记录会反复问数据根（实测 800+ 次）。宿主路径函数不变时直接复用；
        # 测试里换成另一个函数/补丁时按函数身份自动失效，不会沿用旧目录。
        hit = _DATA_ROOT_MEMO.get("fn")
        if hit is not None and hit[0] is get_data_path:
            return hit[1]
        root = Path(get_data_path())
        _DATA_ROOT_MEMO["fn"] = (get_data_path, root)
        return root
    except Exception:
        return None


def _media_cache_root() -> Optional[Path]:
    root = _data_root()
    return None if root is None else root / "plugin_data" / _PLUGIN_ID / _MEDIA_CACHE_DIR


def _dm_window_file() -> Optional[Path]:
    """私聊窗口存档的位置：plugin_data/<插件>/window_dm.json。"""
    root = _data_root()
    if root is None:
        return None
    return root / "plugin_data" / _PLUGIN_ID / _DM_WINDOW_FILE


def _media_cache_files(cache: Path, include_shared: bool = True) -> list:
    """缓存目录里的图片副本（跳过 _index.json 这类下划线开头的元数据）。

    include_shared=False 时排除 fw_（转发图）和 tw_（推文图）：它们有自己的
    保留策略，不能跟聊天图挤在同一个「无归属」桶里被聊天额度裁掉。
    """
    try:
        files = [f for f in cache.iterdir()
                 if f.is_file() and not f.name.startswith("_")
                 and f.name != "media_owners.json"]
        if not include_shared:
            files = [f for f in files if not f.name.startswith(("fw_", "tw_"))]
        return files
    except Exception:
        return []


def prune_other_media(cache: Path, limit: int = None) -> int:
    """按保留天数裁 tw_ 推文卡片图（用户 m17864：不再设张数上限）。

    limit 仅为旧调用兼容，不再生效；裁剪只看 media_owners 里各会话的
    有效保留天数，0 = 不限。tw_ 不写 _index，归属只认 media_owners；
    没有归属的旧图算一个单独的无归属桶，同样按保留天数裁。
    """
    try:
        files = [f for f in _media_cache_files(cache) if f.name.startswith("tw_")]
    except Exception:
        return 0
    if not files:
        return 0

    def _stamp(f):
        try:
            return (float(f.stat().st_mtime), f.name)
        except Exception:
            return (0.0, f.name)

    try:
        _owners_backfill(cache)
        owners = (_owners_load(cache).get("files") or {})
    except Exception:
        owners = {}
    groups = {}
    for f in files:
        ent = owners.get(f.name) or {}
        sids = []
        for raw in (ent.get("sids") or []):
            sid = normalize_sid(str(raw or ""))
            if sid and sid not in sids:
                sids.append(sid)
        if not sids:
            groups.setdefault("", []).append(f)
        else:
            for sid in sids:
                groups.setdefault(sid, []).append(f)
    keep = set()
    now = time.time()
    for sid, group in groups.items():
        days = _other_media_keep_days_for(sid)
        group.sort(key=_stamp)
        eligible = group
        if days > 0:
            deadline = now - days * 86400
            eligible = [f for f in group if _stamp(f)[0] >= deadline]
        keep.update(eligible)
    drop = [f for f in files if f not in keep]

    removed = 0
    deleted = []
    for f in drop:
        try:
            f.unlink()
            removed += 1
            deleted.append(f.name)
        except Exception:
            continue
    if deleted:
        try:
            _owners_forget(cache, deleted)
        except Exception:
            logger.debug("[multi-decision] 清理推文图归属失败", exc_info=True)
        logger.info(f"[multi-decision] 裁剪推文图缓存 {removed} 张")
    return removed


def clear_other_media(cache: Path, cutoff: float = None) -> int:
    """清掉其他图片（tw_）；cutoff=None 清全部，否则只清 mtime 早于 cutoff 的。"""
    try:
        files = [f for f in _media_cache_files(cache) if f.name.startswith("tw_")]
    except Exception:
        return 0
    removed = 0
    deleted = []
    for f in files:
        try:
            if cutoff is not None and float(f.stat().st_mtime) >= cutoff:
                continue
            f.unlink()
            removed += 1
            deleted.append(f.name)
        except Exception:
            continue
    if deleted:
        try:
            _owners_forget(cache, deleted)
        except Exception:
            logger.debug("[multi-decision] 清理推文图归属失败", exc_info=True)
        logger.info(f"[multi-decision] 清理推文图缓存 {removed} 张")
    return removed


def clear_other_media_session(cache: Path, sid: str, cutoff: float = None) -> int:
    """只清某个会话的推文图（tw_），保留其他会话和没有归属的旧图。"""
    target = normalize_sid(str(sid or ""))
    if not target:
        return 0
    try:
        files = [f for f in _media_cache_files(cache) if f.name.startswith("tw_")]
    except Exception:
        return 0
    if not files:
        return 0
    try:
        doc = _owners_load(cache)
        owners = doc.get("files") or {}
    except Exception:
        return 0
    removed = 0
    changed = False
    for f in files:
        ent = owners.get(f.name)
        if not isinstance(ent, dict):
            continue
        raw_sids = [str(s or "") for s in (ent.get("sids") or [])]
        if target not in [normalize_sid(s) for s in raw_sids]:
            continue
        try:
            if cutoff is not None and float(f.stat().st_mtime) >= float(cutoff):
                continue
        except OSError:
            continue
        left = [s for s in raw_sids if normalize_sid(s) != target]
        if left:
            ent["sids"] = left
            changed = True
            continue
        try:
            f.unlink()
        except OSError:
            continue
        owners.pop(f.name, None)
        removed += 1
        changed = True
    if changed:
        try:
            _owners_save(cache, force=True)
        except Exception:
            logger.debug("[multi-decision] 保存其他缓存归属失败", exc_info=True)
    if removed:
        try:
            _media_memos_clear()
        except Exception:
            pass
        logger.info(f"[multi-decision] 已清掉 {sid} 的其他缓存 {removed} 项")
    return removed


def set_media_cache_retention(days, max_mb) -> None:
    """图片缓存的两条保留线（用户 m11091 第 11 条）：只留最近 N 天 / 最多 N MB。

    0 或非法值 = 不限。跟 set_media_cache_limit 一样落到模块级：裁剪发生在
    拿不到插件实例的模块级函数里，由 WindowManager 初始化时把配置写进来。
    """
    global _MEDIA_CACHE_KEEP_DAYS, _MEDIA_CACHE_MAX_MB
    try:
        _MEDIA_CACHE_KEEP_DAYS = max(0, int(days or 0))
    except (TypeError, ValueError):
        _MEDIA_CACHE_KEEP_DAYS = 0
    try:
        _MEDIA_CACHE_MAX_MB = max(0, int(max_mb or 0))
    except (TypeError, ValueError):
        _MEDIA_CACHE_MAX_MB = 0


def set_media_session_limits(fn) -> None:
    """注册「按会话取图片缓存三条线」的回调（用户 m18059 第 4 条）。

    缓存裁剪在模块级函数里，拿不到插件实例，所以由 WindowManager 初始化时把
    plugin.eff 包一层传进来：fn(sid) -> (张数, 天数, 容量MB)。
    """
    global _MEDIA_SESSION_LIMITS
    _MEDIA_SESSION_LIMITS = fn


def set_other_media_keep_days(fn) -> None:
    """注册「按会话取其他图片保留天数」的回调（用户 m24990）。"""
    global _OTHER_MEDIA_KEEP_DAYS
    _OTHER_MEDIA_KEEP_DAYS = fn


def _other_media_keep_days_for(sid: str) -> int:
    if not callable(_OTHER_MEDIA_KEEP_DAYS):
        return 0
    try:
        return max(0, int(_OTHER_MEDIA_KEEP_DAYS(sid) or 0))
    except Exception:
        return 0


def _media_sid_key(sid: str) -> str:
    """比对用的会话名：gm:1145141974 / gm_1145141974 / 机器人名:gm:1145141974 归一成同一串。"""
    text = str(sid or "").strip()
    if ":" in text or "_" in text:
        # 取最后两段（gm/dm + 号），老数据前面可能带机器人名
        parts = [p for p in re.split(r"[:_]", text) if p]
        for idx in range(len(parts) - 2, -1, -1):
            if parts[idx] in ("gm", "dm") and parts[idx + 1]:
                return parts[idx] + "_" + parts[idx + 1]
    return re.sub(r"[^0-9A-Za-z]+", "_", text).strip("_").lower()


def _media_sid_of_rel(rel_key: str) -> str:
    """从图片的相对路径里取出会话 id。

    缓存写入时 rel_key 形如 session_media/<sid>/<文件名>，也见过前面还带几段
    目录的，所以找最后一个 "session_media" 后面那一段。
    """
    key = str(rel_key or "").replace("\\", "/").strip()
    if not key:
        return ""
    parts = [p for p in key.split("/") if p]
    for idx in range(len(parts) - 2, -1, -1):
        if parts[idx] == "session_media":
            return parts[idx + 1]
    return ""


def _media_limits_for_group(group: str):
    """这个群组桶（会话 sid / 群组哈希 / ""）按它的有效设置该用哪三条线。

    用户本轮：media_cache_limit 是「每个群组各自的上限」，所以裁剪时每个桶都要
    问一次自己那三条线，不能拿一个 limit 套所有桶。空桶（无归属）不问——没有
    会话可问，问了也只会拿到全局默认，反而盖掉 set_media_cache_limit() 设的
    模块级值。没注册回调 / 回调抛错都返回 None，由调用方退回模块级默认。
    """
    if not group:
        return None
    fn = _MEDIA_SESSION_LIMITS
    if fn is None:
        return None
    try:
        return fn(group)
    except Exception:
        logger.debug("[multi-decision] 取群组图片缓存上限失败", exc_info=True)
        return None


def _media_limits_for(rel_key: str):
    """这条图片属于哪个会话、按它的有效设置该用哪三条线；问不到就返回 None。"""
    return _media_limits_for_group(_media_sid_of_rel(rel_key))


def _media_group_of_rel(rel_key: str) -> str:
    """这张图属于哪个群组：取原路径 session_media/<群组>/... 里的那一段。

    用户本轮：media_cache_limit 是「每个群组各自的上限」，不是整个缓存目录的总
    上限（总上限 = 这个值 × 群组数）。缓存目录是扁平的——文件名是内容 sha1，各群
    共用同一份副本——所以归属只能看 _index.json 里记的原路径。框架现在的实际形状
    是 session_media/<群组哈希>/<消息哈希>/<文件哈希>.<后缀>，里面没有可读的
    gm:/dm:，但同一个群组永远是同一段哈希，拿它当群组键正好。
    路径里找不到 session_media 的（data URL 落盘的、老数据）返回 ""，单独算一个
    「无归属」桶，不跟任何群组抢额度。
    """
    return _media_sid_of_rel(rel_key)


def _media_cache_groups(cache: Path, names=None) -> dict:
    """缓存文件名 -> 引用它的群组集合（同一张图被多个群引用就有多个群）。

    归属以 media_owners.json 为准，_index.json 的 byPath 只给账本里没有会话归属
    的文件兜底（用户本轮：缓存超上限却从不清理）。
    以前两张表无条件合并：同一个群在账本里是 "gm:1145141974"，在 byPath 里是
    session_media/<群组哈希> 那一段，于是同一个群被拆成两个桶——哈希桶 1488 张
    没超限不投票，账本桶 1749 张超了 249 张，可删除判定要求「引用它的每个群都
    超限」，all() 永远不成立，溢出的一张也删不掉。账本按文件名记、不受 byPath
    条数上限影响，所以账本已经给出会话归属的文件不再看 byPath。
    """
    groups: dict = {}
    try:
        data = _index_load(cache)
        by_path = data.get("byPath") or {}
    except Exception:
        return groups
    # 归属账本优先：byPath 会被 4000 条上限截断，账本按文件名记，不受影响。
    try:
        _owners_backfill(cache)
        owners = (_owners_load(cache).get("files") or {})
    except Exception:
        owners = {}
    owned: set = set()
    for name, ent in owners.items():
        if not isinstance(ent, dict) or ent.get("kind") != "chat":
            continue
        if names is not None and name not in names:
            continue
        for sid in (ent.get("sids") or []):
            groups.setdefault(name, set()).add(sid)
            owned.add(name)
    for rel_key, name in by_path.items():
        name = str(name or "")
        if not name or (names is not None and name not in names):
            continue
        # 账本已经给出会话归属的，不再按 byPath 的哈希桶重复计一遍：否则同一个群
        # 两种键各占一个桶，_prune_media_cache 的 all() 判定永远不成立（见上）。
        if name in owned:
            continue
        groups.setdefault(name, set()).add(_media_group_of_rel(rel_key))
    return groups


_MEDIA_REF_RE = re.compile(r"media_cache/([0-9a-f]{40}\.(?:jpe?g|png|gif|webp))", re.I)
_SESSION_MEDIA_REF_RE = re.compile(r"session_media/([0-9a-f]{64})", re.I)


def _media_request_refs(sid: str):
    """从请求快照里找这个会话用过的缓存图 / 群组哈希。

    bySid 是后来才加的，老群可能一条都没有；byPath 又被全局 4000 条上限
    截过，老群的路径可能已经不在索引里。请求快照里还留着当时发出去的
    media_cache/<文件名> 和 session_media/<群组哈希>，拿它兜底。
    """
    names = set()
    hashes = set()
    root = _data_root()
    if root is None or not sid:
        return names, hashes
    folder = root / "plugin_data" / _PLUGIN_ID / "requests" / str(sid).replace(":", "_")
    if not folder.is_dir():
        return names, hashes
    for path in folder.glob("*.json"):
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        names.update(m.group(1) for m in _MEDIA_REF_RE.finditer(text))
        hashes.update(m.group(1) for m in _SESSION_MEDIA_REF_RE.finditer(text))
    return names, hashes


_MEDIA_OWNERS_FILE = "media_owners.json"
_MEDIA_OWNERS_VERSION = 1
_MEDIA_OWNERS_LIMIT = 50000
_MEDIA_OWNERS: dict = {}
_MEDIA_OWNERS_DIRTY: dict = {}


def _media_kind_of_name(name: str) -> str:
    """按文件名判断共享图类型；聊天图是 40 位内容哈希 + 后缀。"""
    name = str(name or "")
    if name.startswith("fw_"):
        return "forward"
    if name.startswith("tw_"):
        return "twitter"
    return "chat"


def _owners_path(cache: Path) -> Path:
    return cache / _MEDIA_OWNERS_FILE


def _owners_load(cache: Path) -> dict:
    """按缓存文件名记「这张图属于哪些会话」。

    和 _index.json 分开：索引按原路径存，路径一多就会被上限裁掉；归属只认
    文件名，一个文件一条，不随路径条数增长。老数据第一次读时由
    _owners_backfill() 从 bySid / byPath / 请求快照回填。
    """
    key = str(cache)
    if key in _MEDIA_OWNERS:
        return _MEDIA_OWNERS[key]
    data = {"version": _MEDIA_OWNERS_VERSION, "backfilled": False, "files": {}}
    try:
        raw = json.loads(_owners_path(cache).read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            data["version"] = int(raw.get("version") or _MEDIA_OWNERS_VERSION)
            data["backfilled"] = bool(raw.get("backfilled"))
            files = raw.get("files")
            if isinstance(files, dict):
                for name, ent in files.items():
                    if not name or not isinstance(ent, dict):
                        continue
                    sids = []
                    for sid in (ent.get("sids") or []):
                        sid = normalize_sid(str(sid or ""))
                        if sid and sid not in sids:
                            sids.append(sid)
                    kind = str(ent.get("kind") or "chat")
                    if kind not in ("chat", "forward", "twitter", "archive", "derived", "unknown"):
                        kind = "unknown"
                    data["files"][str(name)] = {
                        "sids": sids,
                        "kind": kind,
                        "first": float(ent.get("first") or 0),
                        "last": float(ent.get("last") or 0),
                    }
    except Exception:
        pass
    _MEDIA_OWNERS[key] = data
    return data


def _owners_save(cache: Path, force: bool = False) -> None:
    key = str(cache)
    data = _MEDIA_OWNERS.get(key)
    if data is None:
        return
    if not force and _MEDIA_OWNERS_DIRTY.get(key, 0) < 10:
        return
    files = data.get("files") or {}
    # 文件已经不在的条目顺手清掉；只清真正不存在的，避免把刚写一半的临时文件误删。
    for name in list(files):
        try:
            if not (cache / name).is_file():
                files.pop(name, None)
        except Exception:
            continue
    if len(files) > _MEDIA_OWNERS_LIMIT:
        # 极端情况下按最后使用时间留最新的；正常 1500 张/群远到不了这里。
        keep = sorted(files.items(), key=lambda kv: float((kv[1] or {}).get("last") or 0))[-_MEDIA_OWNERS_LIMIT:]
        data["files"] = dict(keep)
    try:
        cache.mkdir(parents=True, exist_ok=True)
        tmp = cache / (_MEDIA_OWNERS_FILE + "." + os.urandom(4).hex() + ".tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            try:
                with open(tmp, "rb+") as fh:
                    os.fsync(fh.fileno())
            except OSError:
                pass
            os.replace(tmp, _owners_path(cache))
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        _MEDIA_OWNERS_DIRTY[key] = 0
    except Exception:
        pass


def _owners_add(data: dict, name: str, sid: str = "", kind: str = "chat") -> bool:
    """往内存账本里加一条，返回是否有变化。不落盘，批量回填时用。"""
    name = str(name or "")
    if not name:
        return False
    files = data.setdefault("files", {})
    ent = files.get(name)
    now = time.time()
    changed = False
    if not isinstance(ent, dict):
        ent = {"sids": [], "kind": kind, "first": now, "last": now}
        files[name] = ent
        changed = True
    if kind and kind != "chat":
        # 已经有聊天归属的文件，不要被 archive/derived/unknown 覆盖掉；
        # 同一张图可能既在聊天路径、又在归档路径下。
        if kind in ("archive", "derived", "unknown") and ent.get("sids"):
            pass
        else:
            if ent.get("kind") != kind:
                ent["kind"] = kind
                changed = True
            # 转发图一份只归一个会话；推文图可能被多个群同时引用，保留全部 sid。
            if kind == "forward" and ent.get("sids"):
                ent["sids"] = []
                changed = True
    else:
        # 同一张图先被当成派生/归档图、后来又在聊天里用到时，要升级成聊天图。
        if ent.get("kind") in (None, "", "unknown") or (
                kind == "chat" and sid and ent.get("kind") in ("derived", "archive")):
            ent["kind"] = "chat"
            changed = True
    sid = normalize_sid(str(sid or ""))
    if sid:
        sids = ent.setdefault("sids", [])
        if sid not in sids:
            sids.append(sid)
            changed = True
        if ent.get("kind") in (None, "", "unknown"):
            ent["kind"] = "chat"
            changed = True
    if not ent.get("first"):
        ent["first"] = now
        changed = True
    ent["last"] = now
    return changed


def _owners_remember(cache: Path, name: str, sid: str = "", kind: str = "chat") -> None:
    data = _owners_load(cache)
    if not data.get("backfilled"):
        # 第一次写入前先把老数据回填，否则新图一写，旧图就永远没机会进账本。
        _owners_backfill(cache)
        data = _owners_load(cache)
    before = data.get("files", {}).get(str(name or ""))
    changed = _owners_add(data, name, sid, kind)
    if not changed:
        return
    key = str(cache)
    _MEDIA_OWNERS_DIRTY[key] = _MEDIA_OWNERS_DIRTY.get(key, 0) + 1
    # 新文件 / 新会话立刻落盘：归属账本丢了就补不回来，不能等攒 10 次。
    force = before is None or bool(normalize_sid(str(sid or "")))
    _owners_save(cache, force=force)


def _owners_forget(cache: Path, names) -> None:
    gone = {str(n) for n in (names or []) if n}
    if not gone:
        return
    data = _owners_load(cache)
    files = data.get("files") or {}
    changed = False
    for name in gone:
        if files.pop(name, None) is not None:
            changed = True
    if changed:
        _MEDIA_OWNERS_DIRTY[str(cache)] = _MEDIA_OWNERS_DIRTY.get(str(cache), 0) + 1
        _owners_save(cache, force=True)


def _owners_clear(cache: Path) -> None:
    _MEDIA_OWNERS.pop(str(cache), None)
    _MEDIA_OWNERS_DIRTY.pop(str(cache), None)
    try:
        _owners_path(cache).unlink(missing_ok=True)
    except Exception:
        pass


_OWNERS_BACKFILL_VERSION = 2


def _owners_scan_disk(data: dict, cache: Path, hash_to_sid: dict) -> None:
    """第 4 路回填：直接扫框架的 session_media / archive，按内容 sha1 反查缓存文件。

    请求快照只能覆盖「请求里出现过」的图；有些图在请求快照生成前就被框架
    挪进 session_media，索引里又没有路径。磁盘上的文件还在，按 sha1 能对回
    media_cache 里的同名文件，再按目录哈希认会话。
    """
    root = _data_root()
    if root is None:
        return
    by_sha: dict = {}
    for f in _media_cache_files(cache):
        stem = f.name.split(".")[0]
        if len(stem) >= 40 and all(c in "0123456789abcdef" for c in stem[:40].lower()):
            by_sha.setdefault(stem[:40].lower(), []).append(f.name)
    if not by_sha:
        return
    bases = [root / "session_media"]
    for base in bases:
        if not base.is_dir():
            continue
        for top in base.iterdir():
            if not top.is_dir():
                continue
            if top.name == "archive":
                # archive 下面可能再套一层会话哈希；逐段找已知哈希。
                for f in top.rglob("*"):
                    if not f.is_file():
                        continue
                    sid = ""
                    for part in f.relative_to(top).parts[:-1]:
                        sid = hash_to_sid.get(part) or ""
                        if sid:
                            break
                    if not sid:
                        continue
                    try:
                        digest = hashlib.sha1(f.read_bytes()).hexdigest()
                    except Exception:
                        continue
                    for name in by_sha.get(digest, []):
                        _owners_add(data, name, sid, "chat")
                continue
            sid = hash_to_sid.get(top.name) or ""
            if not sid:
                continue
            for f in top.rglob("*"):
                if not f.is_file():
                    continue
                try:
                    digest = hashlib.sha1(f.read_bytes()).hexdigest()
                except Exception:
                    continue
                for name in by_sha.get(digest, []):
                    _owners_add(data, name, sid, "chat")


def _owners_backfill(cache: Path) -> None:
    """老数据第一次读归属账本时，从现有索引和请求快照回填。

    能确认的写回；确认不了的标 unknown，不猜。只跑一次，结果写进
    media_owners.json 的 backfilled 标记。
    """
    data = _owners_load(cache)
    try:
        done = int(data.get("backfilled") or 0)
    except (TypeError, ValueError):
        done = 0
    if done >= _OWNERS_BACKFILL_VERSION:
        return
    try:
        idx = _index_load(cache) or {}
    except Exception:
        idx = {}
    hash_to_sid: dict = {}
    # 1) bySid 里已经有的「群组哈希 -> 会话」
    for sid_key, bucket in (idx.get("bySid") or {}).items():
        sid = normalize_sid(str(sid_key).replace("_", ":", 1))
        if not sid or not isinstance(bucket, dict):
            continue
        for rel in bucket:
            h = _media_sid_of_rel(rel)
            if h and h not in ("archive", "derived"):
                hash_to_sid.setdefault(h, sid)
    # 2) 请求快照里的 session_media/<哈希> 和 media_cache/<文件名>
    root = _data_root()
    if root is not None:
        req_root = root / "plugin_data" / _PLUGIN_ID / "requests"
        if req_root.is_dir():
            for folder in req_root.iterdir():
                if not folder.is_dir():
                    continue
                sid = normalize_sid(folder.name.replace("_", ":", 1))
                if not sid:
                    continue
                names, hashes = _media_request_refs(sid)
                for h in hashes:
                    if h and h not in ("archive", "derived"):
                        hash_to_sid.setdefault(h, sid)
                for name in names:
                    _owners_add(data, name, sid, "chat")
    # 3) bySid 直接给文件名
    for sid_key, bucket in (idx.get("bySid") or {}).items():
        sid = normalize_sid(str(sid_key).replace("_", ":", 1))
        if not sid or not isinstance(bucket, dict):
            continue
        for name in bucket.values():
            _owners_add(data, name, sid, "chat")
    # 4) byPath 按群组哈希补；archive / derived / 空路径分别归类
    for rel, name in (idx.get("byPath") or {}).items():
        h = _media_sid_of_rel(rel)
        if h in hash_to_sid:
            _owners_add(data, name, hash_to_sid[h], "chat")
        elif h == "archive":
            _owners_add(data, name, "", "archive")
        elif h == "derived":
            _owners_add(data, name, "", "derived")
        else:
            _owners_add(data, name, "", "unknown")
    # 4b) 磁盘上的 session_media / archive 按内容 sha1 反查
    try:
        _owners_scan_disk(data, cache, hash_to_sid)
    except Exception:
        logger.debug("[multi-decision] 扫 session_media 回填归属失败", exc_info=True)
    # 5) byHash 里只剩内容哈希、没有路径的，先标 unknown
    for name in (idx.get("byHash") or {}).values():
        _owners_add(data, name, "", "unknown")
    # 6) 磁盘上完全没进索引的：按前缀分转发 / 推文，其余 unknown
    try:
        for f in _media_cache_files(cache):
            name = f.name
            if name in (data.get("files") or {}):
                continue
            if name.startswith("fw_"):
                _owners_add(data, name, "", "forward")
            elif name.startswith("tw_"):
                _owners_add(data, name, "", "twitter")
            else:
                _owners_add(data, name, "", "unknown")
    except Exception:
        pass
    data["backfilled"] = _OWNERS_BACKFILL_VERSION
    _MEDIA_OWNERS_DIRTY[str(cache)] = _MEDIA_OWNERS_DIRTY.get(str(cache), 0) + 1
    _owners_save(cache, force=True)


def _touch_cache_file(path: Path) -> None:
    """把缓存文件的写入时间刷成现在（用户本轮：刚决策完的新图不该立刻被清）。

    裁剪按 mtime 排序，而「按内容去重命中」时文件根本不重写（_cache_media_file
    里 digest 已存在 / target 已存在都直接 return）。于是一张三天前收过、刚才又
    被发出或被引用的图，mtime 还停在三天前，排在「最老」那一头，下一次裁剪第一
    个删它。所以凡事这次真被用上的缓存文件，都刷一下 mtime，让排序依据变成
    「最后一次写入」。
    """
    try:
        os.utime(path, None)
    except OSError:
        pass


def _touch_cache_file_throttled(path: Path) -> None:
    """_touch_cache_file 的内存节流版：同一张图 5 分钟内只真写一次 mtime。

    这台机器上一次 os.utime 要 2ms，而一次快照里同一张图会被引用十几遍；
    5 分钟足够让它不被当成「最旧的那批」，又不至于每读一次就写盘。
    """
    key = str(path)
    now = time.monotonic()
    if now - _TOUCH_LAST.get(key, 0.0) < _TOUCH_MIN_GAP:
        return
    _memo_put(_TOUCH_LAST, key, now)
    _touch_cache_file(path)


def _index_forget_files(cache: Path, names) -> None:
    """缓存文件被裁掉后，把索引里指向它们的条目一起删掉。

    老实现裁完文件不碰索引：实测一份 1471 条 byPath 的 _index.json 里有 404 条
    指向早已不存在的文件，_index_lookup 每次都要白查一圈才落空。
    """
    gone = {str(n) for n in (names or []) if n}
    if not gone:
        return
    data = _index_load(cache)
    changed = False
    for hold in ("byPath", "byHash"):
        items = data.get(hold) or {}
        for key, name in list(items.items()):
            if str(name or "") in gone:
                items.pop(key, None)
                changed = True
        data[hold] = items
    # 会话归属那一层同理：文件没了就别留着「这个会话用过它」的记录。
    for sid_key, items in list((data.get("bySid") or {}).items()):
        if not isinstance(items, dict):
            continue
        for key, name in list(items.items()):
            if str(name or "") in gone:
                items.pop(key, None)
                changed = True
        if not items:
            data["bySid"].pop(sid_key, None)
    # 归属账本同理：文件没了，别再留着「这个会话用过它」。
    _owners_forget(cache, gone)
    if changed:
        # 这里是「文件已经删了」，索引必须立刻跟着落盘：攒 20 次再写的话，
        # 中途重启就会带着一批指向空文件的条目出来。
        _MEDIA_INDEX_DIRTY[str(cache)] = _MEDIA_INDEX_DIRTY.get(str(cache), 0) + 1
        _index_save(cache, force=True)


def _prune_media_cache(cache: Path, limits=None) -> None:
    """按张数 / 天数 / 容量三条线裁图片缓存，**每个群组各自算各自的**。

    用户原话：「全局设置的是每个群组的上限 不是总的上限  总的上限=全局设置*群组
    数量」。所以张数那条线（limit）是「每个群组各自保留多少张」，整个缓存目录最多
    = limit × 群组数；天数 / 容量两条线同样按群组算。
    一个缓存文件可能被多个群引用（同内容去重后只有一份），只有「引用它的每个群都
    超了额度」才真的删，否则留着——别的群还在用。
    limits 传 (张数, 天数, 容量MB) 时覆盖模块级三条线（用户 m18059 第 4 条：
    写这张图时按它所属会话的有效设置裁）。
    不传 limits 时按桶问 _MEDIA_SESSION_LIMITS（用户本轮）：每个群组套自己的
    有效设置，问不到（没注册回调 / 空桶 / 哈希桶这类伪群组）才退回模块级默认。
    以前所有桶共用同一个 limit，写图时传的是写入会话的限额，别的群跟着被按别人
    的额度裁。
    """
    base = (_MEDIA_CACHE_LIMIT, _MEDIA_CACHE_KEEP_DAYS, _MEDIA_CACHE_MAX_MB)
    fixed = None
    if limits is not None:
        try:
            _l, _d, _m = limits
            fixed = (int(_l) if int(_l or 0) > 0 else 2000,
                     max(0, int(_d or 0)),
                     max(0, int(_m or 0)))
        except (TypeError, ValueError):
            fixed = base      # 传坏了就按模块级默认，跟以前一样

    def _lines_of(group):
        """这个桶该用哪三条线：显式 limits > 按桶问会话 > 模块级默认。"""
        if fixed is not None:
            return fixed
        # 只有真正的会话键（gm:/dm:）才问得到单群设置；哈希桶 / archive / derived
        # 这些伪群组没有会话可问，直接用模块级默认。
        if _media_sid_key(group).startswith(("gm_", "dm_")):
            got = _media_limits_for_group(group)
            if got is not None:
                try:
                    _l, _d, _m = got
                    return (int(_l) if int(_l or 0) > 0 else 2000,
                            max(0, int(_d or 0)),
                            max(0, int(_m or 0)))
                except (TypeError, ValueError):
                    pass
        return base

    try:
        # 只裁聊天图；fw_ / tw_ 由各自的缓存逻辑管，别被聊天额度误删。
        files = _media_cache_files(cache, include_shared=False)
        if not files:
            return
        now = time.time()
        grace_cut = now - _MEDIA_PRUNE_GRACE
        stamps: dict = {}
        sizes: dict = {}
        for f in files:
            try:
                st = f.stat()
                stamps[f] = float(st.st_mtime)   # 写入时间（_touch_cache_file 会刷新）
                sizes[f] = int(st.st_size or 0)
            except Exception:
                stamps[f] = 0.0
                sizes[f] = 0
        order = sorted(files, key=lambda f: stamps.get(f, 0.0))
        owners = _media_cache_groups(cache, {f.name for f in files})
        buckets: dict = {}
        for f in order:
            for group in (owners.get(f.name) or {""}):
                buckets.setdefault(group, []).append(f)
        # 每个桶的三条线先算好：张数 / 容量在 _plan 里按桶用，天数在最后按文件算。
        # 用户本轮：media_cache_limit 是「每个群组各自的上限」，不能拿一个 limit
        # 套所有桶——以前写图时传的是写入会话的限额，别的群跟着被按别人的额度裁。
        lines = {group: _lines_of(group) for group in buckets}
        # 每个群组各自裁：一个文件可能被多个群引用，只有「引用它的每个群都超了」
        # 才真删（别的群还在用）。被别的群保下来的文件不算这个群的可裁对象，
        # 所以要多跑几轮——第 2 轮起跳过「已经证明删不掉」的那些，用它后面更新的
        # 独占文件补上额度，保证每个群最后还是落到自己的上限上。
        alive = set(files)
        stuck: set = set()

        def _plan(live, limit, max_mb):
            """这个群组按写入时间从旧到新该删哪些。

            live 是这个群组「还在的全部文件」（含本轮删不掉、被别人保下来的）；
            额度要按全部算，候选只在删得掉的那部分里挑。limit / max_mb 是这个
            群组自己的线（每个群组各自的上限）。
            """
            drop = set()
            if len(live) > limit:
                overflow = len(live) - limit
                for f in live:
                    if overflow <= 0:
                        break
                    if f in stuck or stamps.get(f, 0.0) >= grace_cut:
                        continue       # 删不掉的 / 保护期内新收的，跳过接着挑下一张
                    drop.add(f)
                    overflow -= 1
            if max_mb > 0:
                budget = max_mb * 1048576
                total = sum(sizes.get(f, 0) for f in live if f not in drop)
                for f in live:
                    if total <= budget:
                        break
                    if f in drop or f in stuck or stamps.get(f, 0.0) >= grace_cut:
                        continue
                    drop.add(f)
                    total -= sizes.get(f, 0)
            return drop

        removed = []
        for _round in range(8):
            votes: dict = {}
            for group, bucket in buckets.items():
                _limit, _days, _mb = lines.get(group, base)
                votes[group] = _plan([f for f in bucket if f in alive], _limit, _mb)
            voted = set().union(*votes.values()) if votes else set()
            if not voted:
                break
            gone = set()
            for f in voted:
                groups = owners.get(f.name) or {""}
                if all(f in (votes.get(g) or set()) for g in groups):
                    gone.add(f)
            if not gone:
                break          # 剩下的都是「有群还在用」的，这一轮到此为止
            for f in gone:
                try:
                    f.unlink(missing_ok=True)
                    removed.append(f.name)
                    alive.discard(f)
                except OSError:
                    stuck.add(f)
            stuck |= (voted - gone)     # 这轮被保下来的，下一轮别再拿它占额度
        # 天数线也按群组算：一个文件只有「引用它的每个群都设了保留天数、且都过期」
        # 才删（0 = 不限，任何一个群不限就留着）。跟张数 / 容量两条线一样，两小时
        # 内的不动（用户本轮：以前天数线不看保护期，刚收进来的旧 mtime 图当场被删）。
        # 过期判定取 max(days)：保留期最长的那个群还没到期就不能删，否则等于替它
        # 提前清图——跟张数线「所有群都超限才删」是同一个口径。
        for f in order:
            if stamps.get(f, 0.0) >= grace_cut:
                continue
            if f not in alive or not stamps.get(f, 0.0):
                continue
            days_list = [lines.get(g, base)[1] for g in (owners.get(f.name) or {""})]
            if not days_list or any(d <= 0 for d in days_list):
                continue
            if stamps[f] < now - max(days_list) * 86400:
                try:
                    f.unlink(missing_ok=True)
                    removed.append(f.name)
                    alive.discard(f)
                except OSError:
                    continue
        if removed:
            _index_forget_files(cache, removed)
            # 真删过文件：进程内「原路径 → 缓存路径」的记忆全部作废，别把死路径
            # 继续发给页面（记忆重建一次很便宜，一张图一次 stat）。
            _media_memos_clear()
    except Exception:
        pass


# 缓存的命名与索引（用户 m02080）：
# 1) 文件名用「内容 sha1 + 后缀」——同一张图不管框架落盘几次、路径有几个，
#    缓存里只留一份；2) 另存 _index.json 记住「原路径 → 缓存文件」，
#    框架把 session_media 清掉之后，老路径照样能找回这张图。
_MEDIA_INDEX_FILE = "_index.json"
# 用户 m23021：归属账本已经独立，但索引本身也别裁得太狠。一个群 1500 张图、
# 一张图可能对应多个原路径，4000 条很容易把老路径挤掉；这里放宽到 2 万条，
# 会话桶 1 万条，最多 500 个会话。真正的归属以 media_owners.json 为准。
_MEDIA_INDEX_LIMIT = 20000
_MEDIA_INDEX_SID_LIMIT = 10000
_MEDIA_INDEX_SIDS = 500
_MEDIA_INDEX: dict = {}
_MEDIA_INDEX_DIRTY: dict = {}


def _index_load(cache: Path) -> dict:
    cache_key = str(cache)
    if cache_key in _MEDIA_INDEX:
        return _MEDIA_INDEX[cache_key]
    data = {"byPath": {}, "byHash": {}, "bySid": {}}
    try:
        raw = json.loads((cache / _MEDIA_INDEX_FILE).read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for name in ("byPath", "byHash"):
                src = raw.get(name)
                if isinstance(src, dict):
                    data[name] = {str(k): str(v) for k, v in src.items() if k and v}
            # 「会话 -> 原路径 -> 缓存文件」：老索引里没这一段，读到就当空。
            by_sid = raw.get("bySid")
            if isinstance(by_sid, dict):
                buckets = {}
                for sid_key, val in by_sid.items():
                    if isinstance(val, dict):
                        buckets[str(sid_key)] = {str(a): str(b) for a, b in val.items() if a and b}
                data["bySid"] = buckets
    except Exception:
        pass
    _MEDIA_INDEX[cache_key] = data
    return data


def _index_save(cache: Path, force: bool = False) -> None:
    """把索引写回磁盘。攒够 20 次变更或 force 才落盘，热路径上不做 IO。"""
    cache_key = str(cache)
    data = _MEDIA_INDEX.get(cache_key)
    if data is None:
        return
    if not force and _MEDIA_INDEX_DIRTY.get(cache_key, 0) < 20:
        return
    for name in ("byPath", "byHash"):
        items = data.get(name) or {}
        if len(items) > _MEDIA_INDEX_LIMIT:
            data[name] = dict(list(items.items())[-_MEDIA_INDEX_LIMIT:])
    # 会话归属那一层按会话各自设上限，别让一个话多的群把索引撑爆。
    buckets = data.get("bySid") or {}
    if len(buckets) > _MEDIA_INDEX_SIDS:
        data["bySid"] = dict(list(buckets.items())[-_MEDIA_INDEX_SIDS:])
        buckets = data["bySid"]
    for sid_key, items in list(buckets.items()):
        if len(items) > _MEDIA_INDEX_SID_LIMIT:
            buckets[sid_key] = dict(list(items.items())[-_MEDIA_INDEX_SID_LIMIT:])
    try:
        cache.mkdir(parents=True, exist_ok=True)
        # M11：临时文件按次唯一。旧实现固定用 _index.json.tmp，而后台巡检线程
        # （引擎每 10 分钟 to_thread 跑一次裁缓存）与事件循环线程会撞同一个临时
        # 文件：一路写到一半被另一路截断重写，剩下的字节就接着写进「已经发布」
        # 的索引里，落盘成两份拼起来的残档。唯一名字 + fsync + 失败清理。
        tmp = cache / (_MEDIA_INDEX_FILE + "." + os.urandom(4).hex() + ".tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            try:
                with open(tmp, "rb+") as fh:
                    os.fsync(fh.fileno())
            except OSError:
                pass
            os.replace(tmp, cache / _MEDIA_INDEX_FILE)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        _MEDIA_INDEX_DIRTY[cache_key] = 0
    except Exception:
        pass


def _index_remember(cache: Path, rel_key: str, name: str, digest: str,
                    sid: str = "") -> None:
    key = str(cache)
    data = _index_load(cache)
    changed = False
    if rel_key and data["byPath"].get(rel_key) != name:
        data["byPath"][rel_key] = name
        changed = True
    if digest and data["byHash"].get(digest) != name:
        data["byHash"][digest] = name
        changed = True
    # 用户本轮：删会话时按会话清缓存一直清不掉——缓存路径里那段是框架的群组哈希，
    # 不是 gm:/dm:，两边对不上。所以写入那一刻就把「哪个会话用过这张图」记下来。
    sid_key = _media_sid_key(sid) if sid else ""
    if sid_key and rel_key and name:
        bucket = data.setdefault("bySid", {}).setdefault(sid_key, {})
        if bucket.get(str(rel_key)) != name:
            bucket[str(rel_key)] = name
            changed = True
    # 归属账本按文件名记，不跟 byPath/bySid 的条数上限走。即使索引条目被裁掉，
    # 这张图属于哪个会话仍然留着（用户 m23021：保证以后能正确绑定归属）。
    if name:
        group = _media_sid_of_rel(rel_key)
        if group == "archive":
            kind = "archive"
        elif group == "derived":
            kind = "derived"
        elif not sid and not rel_key:
            kind = "unknown"
        else:
            kind = "chat"
        _owners_remember(cache, name, sid, kind)
    if changed:
        _MEDIA_INDEX_DIRTY[key] = _MEDIA_INDEX_DIRTY.get(key, 0) + 1
        _index_save(cache)


def _index_lookup(cache: Path, rel_key: str = "", digest: str = "") -> str:
    """按原路径或内容哈希查缓存文件，命中且文件还在就返回相对 data 的路径。"""
    root = _data_root()
    if root is None:
        return ""
    data = _index_load(cache)
    for name in ((data["byPath"].get(rel_key) if rel_key else ""),
                 (data["byHash"].get(digest) if digest else "")):
        if not name:
            continue
        target = cache / name
        try:
            if target.is_file() and target.stat().st_size > 0:
                return target.relative_to(root).as_posix()
        except OSError:
            continue
    return ""


def _find_by_basename(rel: str) -> str:
    """同一张图换了路径重新落盘时，按文件名把老副本认回来（用户 m02993 图11）。

    框架重收一张图，会把同一个文件写到新的 session_media/<新会话哈希>/<新消息哈希>/
    <同一文件名> 下，rel_key 跟着变；_index_lookup(新路径) 必然落空（索引记的是老
    路径），页面就显示「图片已清理」——可缓存里那份副本明明还在（缓存文件名是内容
    sha1，跟路径无关）。这里拿文件名回查 byPath，命中且文件还在就认成这张图。
    找不到返回 ""。
    """
    cache = _media_cache_root()
    root = _data_root()
    if cache is None or root is None:
        return ""
    base = str(rel or "").replace("\\", "/").strip().rstrip("/").rsplit("/", 1)[-1]
    if not base:
        return ""
    try:
        by_path = _index_load(cache).get("byPath") or {}
    except Exception:
        return ""
    for old_rel, name in by_path.items():
        name = str(name or "")
        if not name:
            continue
        old_base = str(old_rel or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        if old_base != base:
            continue
        cand = cache / name
        try:
            if cand.is_file() and cand.stat().st_size > 0:
                return cand.relative_to(root).as_posix()
        except OSError:
            continue
    return ""


def _touch_media_ref(rel: str) -> None:
    """这一段还在窗口里显示 → 把它的缓存副本 mtime 刷一下（用户 m02993 图11）。

    裁剪按 mtime 从旧到新挑，而 mtime 原来只有「真的被取用」时才刷新（public_media
    → _cache_media_file）；可 <img loading=lazy> 让屏幕外的图根本不会去请求 /media，
    索引命中那条分支（原图没了、只剩副本）也不刷。于是窗口里好好显示着的图 mtime
    停在上次真取用的那一刻，下一次裁剪第一个删它，用户看到的就是「刚还在的图突然
    不见了」。窗口渲染时对所有 ref 统一刷一遍，跟浏览器有没有真去取无关。
    """
    cache = _media_cache_root()
    root = _data_root()
    if cache is None or root is None:
        return
    key = str(rel or "").replace("\\", "/").strip().lstrip("/")
    if not key:
        return
    target = None
    if "/media_cache/" in ("/" + key):
        # public_media 已经给的就是缓存里的副本，直接刷它
        target = root / key
    else:
        hit = _index_lookup(cache, rel_key=key)
        if hit:
            target = root / hit
    if target is None:
        return
    try:
        st = target.stat()
    except OSError:
        return
    if st.st_size <= 0:
        return
    # 十分钟内刚刷过就不用再刷：窗口每几秒重画一次，别把时间花在 utime 上。
    # 十分钟远小于 _MEDIA_PRUNE_GRACE，被显示的图始终待在保护期里。
    if time.time() - float(st.st_mtime) < 600:
        return
    _touch_cache_file(target)



def ensure_media_file(rel_key: str) -> bool:
    """确认 session_media 里的原图还在；不在就用插件副本还原回去。

    框架的 resolve_media_references 只认 <data>/session_media 下的真实文件，
    文件被框架的会话媒体清理删掉后它会抛 ValueError，而这一抛在框架里既没有
    日志也没有兜底，整轮请求就那么挂着（用户 m05205「请求都发不出去」）。
    所以发请求前必须保证引用指向的文件存在：有副本就写回去，没有就别发这个引用。
    """
    root = _data_root()
    if root is None or not rel_key:
        return False
    rel = str(rel_key).replace("\\", "/").strip()
    if not rel:
        return False
    target = (root / rel).resolve()
    try:
        if target.is_file() and target.stat().st_size > 0:
            return True
    except OSError:
        pass
    cache = _media_cache_root()
    if cache is None:
        return False
    src: Optional[Path] = None
    hit = _index_lookup(cache, rel_key=rel)
    if hit:
        src = root / hit
    if src is None or not src.is_file():
        # 升级前的旧命名：sha1(原路径) + 后缀，老副本还在的话也能还原
        try:
            hits = [f for f in cache.glob(hashlib.sha1(rel.encode("utf-8")).hexdigest() + ".*")
                    if f.is_file() and f.stat().st_size > 0]
            src = hits[0] if hits else None
        except OSError:
            src = None
    if src is None:
        return False
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.parent / (target.name + ".mdrestore")
        shutil.copyfile(src, tmp)
        os.replace(tmp, target)
        _touch_cache_file(src)   # 刚还原一次=这张副本还在用，别让裁剪先删它
        return True
    except Exception:
        try:
            (target.parent / (target.name + ".mdrestore")).unlink(missing_ok=True)
        except Exception:
            pass
        return False


def sanitize_native_refs(messages) -> tuple:
    """发请求前扫一遍原生图片引用，返回 (保留条数, 摘掉的条数)。

    能靠副本还原的留着（图片照发），彻底找不回来的换成 [图片] 文本占位——
    宁可少一张图，也不能让框架解析引用时静默整轮失败。
    """
    kept = 0
    dropped = 0
    for msg in messages or []:
        content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", None)
        if not isinstance(content, list):
            continue
        parts = []
        changed = False
        for part in content:
            if isinstance(part, dict) and part.get("type") == "kira_image_ref":
                if ensure_media_file(part.get("path") or ""):
                    kept += 1
                    parts.append(part)
                else:
                    dropped += 1
                    changed = True
                    parts.append({"type": "text", "text": "[图片]"})
                continue
            parts.append(part)
        if changed:
            if isinstance(msg, dict):
                msg["content"] = parts
            else:
                try:
                    msg.content = parts
                except Exception:
                    pass
    return kept, dropped


def _store_cache(name: str, blob: bytes, sid: str = "", rel_key: str = "") -> str:
    """把一张图落进插件缓存，返回相对 data 的路径；失败返回空串。

    data URL 图以前只落盘、不写索引，所以永远没有会话归属（用户 m23021）。
    现在把 sid / rel_key 一起传进来，落盘时同步写 _index.json 和归属账本。
    """
    cache = _media_cache_root()
    root = _data_root()
    if cache is None or root is None or not blob:
        return ""
    try:
        cache.mkdir(parents=True, exist_ok=True)
        target = cache / name
        if target.is_file() and target.stat().st_size == len(blob):
            # 命中也算「这次用上了」：刷写入时间，别让刚决策完的图排到最老那一头
            _touch_cache_file(target)
            _index_remember(cache, rel_key, name, "", sid)
            return target.relative_to(root).as_posix()
        tmp = cache / (name + ".tmp")
        tmp.write_bytes(blob)
        os.replace(tmp, target)
        _touch_cache_file(target)
        _index_remember(cache, rel_key, name, "", sid)
        _prune_media_cache(cache)
        return target.relative_to(root).as_posix()
    except Exception:
        return ""


def _file_sha1(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _cache_media_file(source: Path, rel_key: str, sid: str = "") -> str:
    """把 session_media 里的原图复制一份到插件缓存（按内容去重）。

    文件名是内容 sha1，所以同一张图被框架落到多个路径时缓存里也只有一份；
    原路径记进 _index.json，原图被清理后老路径还能找回这张图（用户 m02080）。
    """
    cache = _media_cache_root()
    root = _data_root()
    if cache is None or root is None:
        return ""
    memo_key = (str(rel_key), str(sid or ""))
    hit = _MEDIA_COPY_MEMO.get(memo_key)
    st_source = None
    if hit:
        # 命中进程内记忆：同一张图这次已经解析过，只剩一次 stat 核对源文件
        # 还是不是当初那份——同一个路径被换成别的内容（换图、测试夹具重写）
        # 就必须重算，否则会把上一次的旧副本发出去。
        rel_hit, size_hit = hit[0], hit[1]
        try:
            st_now = source.stat()
        except OSError:
            st_now = None
        if st_now is None:
            # 源图被框架清掉了：缓存副本还在就直接用（留副本就是为了这一刻）。
            try:
                if (root / rel_hit).stat().st_size == size_hit:
                    _touch_cache_file_throttled(root / rel_hit)
                    return rel_hit
            except OSError:
                pass
            _MEDIA_COPY_MEMO.pop(memo_key, None)
            return ""
        if (stat.S_ISREG(st_now.st_mode) and int(st_now.st_size) == size_hit
                and int(st_now.st_mtime_ns) == hit[2]):
            _touch_cache_file_throttled(root / rel_hit)
            return rel_hit
        _MEDIA_COPY_MEMO.pop(memo_key, None)
        st_source = st_now
    if st_source is None:
        try:
            st_source = source.stat()
        except OSError:
            return ""
    if not stat.S_ISREG(st_source.st_mode):
        return ""
    size = int(st_source.st_size)
    mtime_ns = int(st_source.st_mtime_ns)
    if size <= 0 or size > _MEDIA_COPY_LIMIT:
        return ""
    try:
        digest = _file_sha1(source)
        if not digest:
            return ""
        # v4.76：先查索引里的内容哈希（纯内存 dict），命中只花一次 stat；
        # 旧实现每次都去 1756 个文件的缓存目录里 glob 一遍（一次约 7ms）。
        known = _index_lookup(cache, digest=digest)
        if known:
            f = root / known
            try:
                if f.stat().st_size == size:
                    _index_remember(cache, rel_key, Path(known).name, digest, sid)
                    _touch_cache_file_throttled(f)
                    _memo_put(_MEDIA_COPY_MEMO, memo_key, (known, size, mtime_ns))
                    return known
            except OSError:
                pass
        # 内容一样但后缀不同（.jpg / .jpeg）也当作同一张，先认已有的那份
        for f in cache.glob(digest + ".*") if cache.is_dir() else []:
            try:
                if f.is_file() and f.stat().st_size == size:
                    _index_remember(cache, rel_key, f.name, digest, sid)
                    # 去重命中=这张图刚又被用了：写入时间往前推（本轮「新图被误删」）
                    _touch_cache_file_throttled(f)
                    rel = f.relative_to(root).as_posix()
                    _memo_put(_MEDIA_COPY_MEMO, memo_key, (rel, size, mtime_ns))
                    return rel
            except OSError:
                continue
        # 归档图的文件名是内容哈希、没有后缀，靠文件头补一个：前端按后缀取
        # Content-Type，缺后缀会被当成 image/jpeg（png/gif 就成了裂图或静止图）。
        suffix = source.suffix or _EXT_BY_MIME.get(_sniff_image_mime(source), "") or ".img"
        name = digest + suffix
        target = cache / name
        if target.is_file() and target.stat().st_size == size:
            _index_remember(cache, rel_key, name, digest, sid)
            _touch_cache_file_throttled(target)
            rel = target.relative_to(root).as_posix()
            _memo_put(_MEDIA_COPY_MEMO, memo_key, (rel, size, mtime_ns))
            return rel
        cache.mkdir(parents=True, exist_ok=True)
        tmp = cache / (name + ".tmp")
        shutil.copyfile(source, tmp)
        os.replace(tmp, target)
        _touch_cache_file(target)
        _index_remember(cache, rel_key, name, digest, sid)
        # 这张图属于哪个会话，就按那个会话的有效设置裁（用户 m18059 第 4 条）
        _prune_media_cache(cache, _media_limits_for(rel_key))
        rel = target.relative_to(root).as_posix()
        _memo_put(_MEDIA_COPY_MEMO, memo_key, (rel, size, mtime_ns))
        return rel
    except Exception:
        return ""


def _cache_data_url(url: str, sid: str = "") -> dict:
    """图片 part 偶尔是内联的 data URL，落成缓存文件再交给前端。"""
    m = _DATA_URL_RE.match(url or "")
    if not m:
        return {}
    try:
        blob = base64.b64decode(m.group("data"), validate=False)
    except Exception:
        return {}
    if not blob or len(blob) > _MEDIA_COPY_LIMIT:
        return {}
    ext = mimetypes.guess_extension(m.group("mime") or "") or ".img"
    name = hashlib.sha1(url.encode("utf-8")).hexdigest() + ext
    rel = _store_cache(name, blob, sid=sid, rel_key="data:" + name)
    return {"path": rel, "mime": m.group("mime") or ""} if rel else {}


def _media_source_stamp(rel: str):
    """一次 stat 拿到 (size, mtime_ns)；拿不到（源图已被清）就给 (0, 0)。"""
    root = _data_root()
    if root is None:
        return 0, 0
    try:
        st = (root / str(rel).replace("\\", "/")).stat()
    except OSError:
        return 0, 0
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
        return 0, 0
    return int(st.st_size), int(st.st_mtime_ns)


def _media_memo_still_valid(rel: str, cached_path, size: int, mtime: int):
    """上次「这张图还在」的结论是否仍然成立。

    返回 False 表示作废要重算；返回 Path 表示结论成立、顺带给出该刷 mtime 的
    缓存文件（没有就不刷）；返回 None 表示成立但不用刷。
    """
    root = _data_root()
    if root is None:
        return None
    try:
        st = (root / str(rel).replace("\\", "/")).stat()
        alive = stat.S_ISREG(st.st_mode) and int(st.st_size) > 0
    except OSError:
        alive = False
    if not alive:
        # 源图被框架清掉了：只要缓存副本还在，这个结论就一直有效。
        if cached_path:
            try:
                p = root / str(cached_path).replace("\\", "/")
                if p.stat().st_size > 0:
                    return p
            except OSError:
                pass
        return False
    if not size:
        # 记下这个结论时源图就已经没了（给的是缓存副本）：只能看副本自己还在不在。
        if cached_path:
            try:
                p = root / str(cached_path).replace("\\", "/")
                if p.stat().st_size > 0:
                    return p
            except OSError:
                pass
        return False
    if int(st.st_size) == size and int(st.st_mtime_ns) == mtime:
        if cached_path:
            return root / str(cached_path).replace("\\", "/")
        return None
    return False


def public_media(path: str, mime: str = "", sid: str = "") -> dict:
    """同一次渲染内同一张图只解析一次（渲染途中文件不会变）。"""
    rel_key = (str(path or "").strip(), str(sid or ""), str(mime or ""))
    fresh = _render_memo()
    if fresh is not None:
        got = fresh.get(rel_key)
        if got is not None:
            return dict(got)
    res = _public_media_cached(path, mime, sid)
    if fresh is not None:
        fresh[rel_key] = dict(res)
    return res


def _public_media_cached(path: str, mime: str = "", sid: str = "") -> dict:
    """把一条媒体引用变成前端能直接显示的形状。

    - http(s) 链接：原样给 url，前端直连
    - 真实存在的文件：留一份缓存副本，仍返回原 path（页面最省事）
    - 原图已被框架清理、缓存里还有：返回缓存 path
    - 都没有：missing=1，前端画「图片已清理」占位，不再出一张裂图
    """
    rel = str(path or "").strip()
    if not rel:
        return {}
    if rel.startswith(("http://", "https://")):
        return {"url": rel, "mime": mime}
    if rel.startswith("data:"):
        return _cache_data_url(rel, sid) or {"url": rel, "mime": mime}
    # v4.76：一次快照里同一条媒体引用会被解析几十遍，而这台机器上一次
    # resolve+stat 要 5ms 以上。按「原路径 + 会话」记住结论：命中的图已经
    # 留过缓存副本，原图事后被框架清掉也仍然对得上，放心复用。
    memo_key = (rel, str(sid or ""))
    memo = _PUBLIC_MEDIA_MEMO.get(memo_key)
    if memo is not None:
        res = memo["res"]
        if res.get("missing"):
            if (time.monotonic() - memo["at"]) <= _PUBLIC_MEDIA_MISSING_TTL:
                return dict(res)
            _PUBLIC_MEDIA_MEMO.pop(memo_key, None)
        else:
            # 「原图上还有图没有」这句话同样会过期：同一个路径被换成别的内容时
            # （换图、测试夹具重写）必须重算，否则把旧副本当成这张图发出去。
            # 只花一次 stat：源图已清掉的情形则核对缓存副本本身。
            got = _media_memo_still_valid(rel, res.get("path"), memo["size"], memo["mtime"])
            if got is not False:
                if got:
                    _touch_cache_file_throttled(got)
                return dict(res)
            _PUBLIC_MEDIA_MEMO.pop(memo_key, None)
    res = _public_media_uncached(rel, mime, sid)
    if res and not res.get("url"):
        size_now, mtime_now = _media_source_stamp(rel)
        _memo_put(_PUBLIC_MEDIA_MEMO, memo_key, {"res": dict(res), "size": size_now,
                                                 "mtime": mtime_now,
                                                 "at": time.monotonic()})
    return res


def _public_media_uncached(rel: str, mime: str = "", sid: str = "") -> dict:
    root = _data_root()
    if root is None:
        return {"path": rel, "mime": mime}
    try:
        target = (root / rel.replace("\\", "/")).resolve()
    except Exception:
        return {"missing": 1, "path": rel, "mime": mime}
    # 0 字节是框架下载失败时落的占位文件，当真图返回只会裂图，
    # 所以一律当「原图没了」处理，去缓存里找或标 missing。
    try:
        # v4.76：is_file + stat 两次系统调用合成一次（这台机器一次 2ms 以上）。
        _st = target.stat()
        size = int(_st.st_size) if stat.S_ISREG(_st.st_mode) else 0
    except OSError:
        size = 0
    if size > 0:
        # 优先给插件自己的副本路径：快照里存的就是这一刻的字符串，
        # 框架过后清掉 session_media，回看历史快照也还能显示出图。
        cached = _cache_media_file(target, rel, sid)
        return {"path": cached or rel, "mime": mime}
    cache = _media_cache_root()
    if cache is not None:
        # 1) 索引里按原路径找（内容哈希命名的新缓存）
        hit = _index_lookup(cache, rel_key=rel)
        if hit:
            # 索引命中同样是「这张图这次被用上了」：刷一下 mtime，否则它一直是
            # 最旧的那一批，下次裁剪第一个删（用户 m02993 图11）。
            try:
                _touch_cache_file(cache / Path(hit).name)
            except Exception:
                pass
            return {"path": hit, "mime": mime}
        # 2) 旧命名 sha1(路径) 兜底：升级前留下的副本还能接着用
        try:
            name = hashlib.sha1(rel.encode("utf-8")).hexdigest()
            for f in cache.glob(name + ".*"):
                if f.is_file() and f.stat().st_size > 0:
                    return {"path": f.relative_to(root).as_posix(), "mime": mime}
        except Exception:
            pass
        # 3) 换了路径重新落盘：同一个文件名在索引里还指着活副本（用户 m02993 图11）。
        #    命中就把新路径绑进索引，下次 _index_lookup 直接命中，不用再扫一遍。
        by_base = _find_by_basename(rel)
        if by_base:
            try:
                _index_remember(cache, rel, Path(by_base).name, "", sid)
            except Exception:
                pass
            return {"path": by_base, "mime": mime}
    # 4) 同一个文件被框架落到别的会话目录下还活着：捞过来复制进插件缓存，
    #    以后就算那份也被清掉，这里还有副本（用户 m05828 第 1 条）。
    alt = _find_live_copy(rel)
    if alt is not None:
        try:
            cached = _cache_media_file(alt, rel, sid)
        except Exception:
            cached = ""
        if cached:
            return {"path": cached, "mime": mime}
        try:
            return {"path": alt.relative_to(root).as_posix(), "mime": mime}
        except Exception:
            pass
    # 5) 框架归档兜底：框架入库时会把图复制成 session_media/archive/<内容哈希>，
    #    扁平、没有后缀。会话目录里的原图被清掉之后，这里还能捞回来
    #    （用户 m10400 图2：页面显示「图片已清理」，其实归档里还有一份）。
    #    只有「文件名恰好就是内容哈希」的那部分对得上，对不上就当没有。
    try:
        stem = Path(str(rel).replace("\\", "/")).stem
        if len(stem) == 64 and all(c in "0123456789abcdef" for c in stem.lower()):
            archived = root / "session_media" / "archive" / stem
            if archived.is_file() and archived.stat().st_size > 0:
                cached = _cache_media_file(archived, rel, sid)
                if cached:
                    return {"path": cached, "mime": mime or _sniff_image_mime(archived)}
    except Exception:
        pass
    return {"missing": 1, "path": rel, "mime": mime}


# 用户 m02993 图11：框架有时把图片消息整条换成纯文本，正文只剩「| [图片]」，
# 既没有 image part、按 message_id 也反查不到文件（负数 id 的消息框架压根没
# 落过盘），media 列表就是空的——页面连占位都不画，看上去就像图被吞了。
_BARE_MEDIA_RE = re.compile(r"^(?:\[(?:图片|表情|动画表情|闪照|Image attached)\])+$")


def _bare_media_placeholder(content) -> bool:
    """正文除了「| [图片]」这种标记就什么都没有 = 有图，但文件没留下来。"""
    text = text_of_content(content)
    if not text:
        return False
    body = str(text).rsplit("|", 1)[-1].strip()
    if not body:
        return False
    return bool(_BARE_MEDIA_RE.match(body.replace(" ", "")))


def media_list(content, raw_sid: str = "") -> list:
    """把 content 里的图片 part 摘成前端能直接用的列表（相对路径 + mime）。

    页面上要显示别人发的表情和图片，光有 [图片] 两个字没用；
    真正的文件框架已经落在 data/session_media 下，这里只报路径。
    """
    if not isinstance(content, (list, tuple)):
        # 窗口里的 user 已经拆成纯文本了，没有 part 可看，只能按 message_id 反查
        found = _media_by_ids(content, raw_sid)
        if found:
            # 用户 m02993 图11：这条分支以前只报路径、不碰缓存，于是「窗口里正显示着
            # 的图」和「缓存里最旧的图」是两回事。
            # 用户 m11618：更糟的是框架归档过的图（session_media/archive/<内容哈希>）
            # 也只是原样报路径——页面当下能显示，插件却一份副本都没留，框架回收归档
            # 之后这张图就真没了。这里统一过一遍 public_media：顺手复制进插件缓存、
            # 并把缓存路径报给前端（快照里存的就是这一刻的字符串，回看也还在）。
            public, seen = [], set()
            for it in found:
                if not isinstance(it, dict):
                    continue
                ref = public_media(it.get("path") or "", str(it.get("mime") or ""), raw_sid)
                if not ref:
                    continue
                key = ref.get("path") or ref.get("url") or ""
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                public.append(ref)
            if public:
                return public
        # 用户 m02993 图11：反查不到、正文又只剩「| [图片]」时给个缺失占位，
        # 否则前端什么也不画，那条消息看上去就像图被吞了。
        if _bare_media_placeholder(content):
            return [{"missing": 1, "path": "", "mime": ""}]
        return []
    out = []
    for part in content:
        item = None
        if isinstance(part, dict):
            item = part
        else:
            try:
                item = {"type": getattr(part, "type", ""), "path": getattr(part, "path", "")}
            except Exception:
                item = None
        if not isinstance(item, dict):
            continue
        if item.get("type") not in IMAGE_TYPES:
            continue
        path = item.get("path") or ""
        if not path:
            url = item.get("image_url")
            if isinstance(url, dict):
                path = str(url.get("url") or "")
            elif isinstance(url, str):
                path = url
        path = str(path or "")
        if not path:
            continue
        out.append({"path": path, "mime": str(item.get("mime_type") or "")})
    if not out:
        out = _media_by_ids(content, raw_sid)
    # 同一张图可能被好几条引到；去重后统一交给 public_media：
    # 存在的顺手留副本、丢了的回缓存、彻底没有的标 missing（前端画占位）。
    public, seen = [], set()
    for it in out:
        if not isinstance(it, dict):
            continue
        ref = public_media(it.get("path") or "", str(it.get("mime") or ""), raw_sid)
        if not ref:
            continue
        key = ref.get("path") or ref.get("url") or ""
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        public.append(ref)


    if not public and _bare_media_placeholder(content):
        # 用户 m02993 图11：正文只剩「| [图片]」又拿不到文件时，至少让页面画个
        # 「图片已清理」占位，别让一条「| [图片]」看上去像图被吞了。
        return [{"missing": 1, "path": "", "mime": ""}]
    # 用户 m02993 图11：这一屏的图都还在用，统一刷 mtime（含索引命中那条分支）。
    for one in public:
        if isinstance(one, dict):
            _touch_media_ref(one.get("path") or "")
    return public


def refs_media(refs, sid: str = "") -> list:
    """把待发项里存着的图片引用直接转成页面能用的列表（v4.01，用户 m11166 图4）。

    待发项的 content 是插件自己拼的纯文本，里面常常一条 message_id 都没有
    （或者打包了好几条），with_owned_images 不会附加、按 message_id 也反查不到，
    所以 ③ 里那两条图只能显示「[图片]」两个字。push_pending 时框架给的原引用
    还在，直接用它走同一条 public_media 管道。
    """
    out, seen = [], set()
    for ref in refs or []:
        if not isinstance(ref, dict):
            continue
        path = str(ref.get("path") or "")
        if not path:
            continue
        try:
            one = public_media(path, str(ref.get("mime_type") or ref.get("mime") or ""), sid)
        except Exception:
            one = None
        if not isinstance(one, dict):
            continue
        key = one.get("path") or one.get("url") or ""
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        out.append(one)
    return out


# 原路径 → 已经试过几次。备份成功就不再碰（热路径上省一次 copy），
# 没成功的最多重试几次：框架有时先把消息给插件、图晚一拍才落盘（用户 m02080）。
_MEDIA_BACKUP_SEEN: dict = {}
_MEDIA_BACKUP_RETRY = 3


def _backup_media(content, raw_sid: str = "") -> None:
    """消息一进窗口就把图片复制一份，不等页面或记录来取。

    框架会在会话清理时删掉 session_media 里的旧图（用户 m01008 图1），
    等页面打开再算副本就已经来不及了。这里只借 public_media 的副作用，
    返回结果丢掉；同一个引用只处理一次，热路径上就是一次 dict 查找。
    """
    if not isinstance(content, (list, tuple)):
        return
    for part in content:
        if not isinstance(part, dict) or part.get("type") not in IMAGE_TYPES:
            continue
        path = str(part.get("path") or "")
        if not path:
            url = part.get("image_url")
            path = str((url.get("url") if isinstance(url, dict) else url) or "")
        if not path:
            continue
        tried = _MEDIA_BACKUP_SEEN.get(path, 0)
        if tried >= _MEDIA_BACKUP_RETRY:
            continue
        if len(_MEDIA_BACKUP_SEEN) >= 4096:
            _MEDIA_BACKUP_SEEN.clear()
            tried = 0
        try:
            ref = public_media(path, str(part.get("mime_type") or ""), raw_sid)
        except Exception:
            ref = {}
        if ref and not ref.get("missing"):
            _MEDIA_BACKUP_SEEN[path] = _MEDIA_BACKUP_RETRY
        else:
            _MEDIA_BACKUP_SEEN[path] = tried + 1


def _tool_calls_of(calls, *, display=False) -> list:
    """把 tool_calls 洗成前端能直接读的形状：[{id, name, args}]。

    args 原样给（通常是一串 JSON 文本），解析放在前端做——这里不猜参数含义。
    """
    out = []
    try:
        seq = list(calls or [])
    except TypeError:
        return out
    for c in (seq if display else seq[:8]):
        if isinstance(c, dict):
            fn = c.get("function") or {}
            cid = c.get("id") or ""
        else:
            fn = getattr(c, "function", None) or {}
            cid = getattr(c, "id", "") or ""
        if isinstance(fn, dict):
            nm = fn.get("name") or ""
            ar = fn.get("arguments")
        else:
            nm = getattr(fn, "name", "") or ""
            ar = getattr(fn, "arguments", "")
        if not isinstance(ar, str):
            ar = _jsonable(ar)
        if display:
            out.append({"id": str(cid), "name": str(nm), "args": ar if ar is not None else ""})
        else:
            out.append({"id": str(cid)[:60], "name": str(nm)[:60], "args": ar if isinstance(ar, str) else ""})
    return out


def _tool_name(msg) -> str:
    """tool 消息自己带着工具名（name 字段），窗口里的卡片靠它写人话。"""
    try:
        if isinstance(msg, dict):
            return str(msg.get("name") or "")[:60]
        return str(getattr(msg, "name", "") or "")[:60]
    except Exception:
        return ""


# v4.01（用户 m11166 图1/图2）：决策注记在快照里也要按注记的长相出现，
# 不能顶着 bot 的名字、正文还带头里的「[决策记录] HH:MM」。
_DEC_NOTE_NAME = "对当前聊天消息的决策建议"
#: 注记正文开头的时间戳（v4.39）：真正的请求原文就是「[HH:MM] 判定要回（…）」。
_DEC_NOTE_TS_HEAD = re.compile(r"^\s*\[(\d{1,2}:\d{2})\]\s*")
# 用户 m04617 图1：这个名字改过（旧的是「对以上聊天记录的决策建议」），
# 老快照里还留着旧名，认注记时两个都得认，不能把历史记录当成 bot 说过的话。
_DEC_NOTE_NAME_OLD = "对以上聊天记录的决策建议"
_DEC_NOTE_HEAD = re.compile(r"^\[决策记录\]\s*(\d{1,2}:\d{2})?\s*")
#: 注记发出去时带的声明（v4.65，用户 m36008）。光靠 role=assistant 和插件侧的 name
#: 字段，模型看不到「这是谁说的」——它会把自己的判定当成自己说过的一句话。
_DEC_NOTE_DECL_RE = re.compile(
    r"^\s*\[(?:对当前聊天消息的决策建议|对以上聊天记录的决策建议)\]\s*")


def strip_note_decl(text: str) -> str:
    """剥掉注记开头的声明，比对与展示都用干净的那一句。"""
    return _DEC_NOTE_DECL_RE.sub("", str(text or ""), count=1)


# v4.81（用户 2026-11-07 第 4 条）：转发「还有 N 张图没发，需要看就调用 view_forward」
# 这类话是给模型的操作提示，跟着 content 进了 display_messages 就会在页面上多一行。
# 只在投影时按这两句固定文案剥掉（决策链没挂工具，第一句不带「需要看就调用
# view_forward」，所以那半句是可选的）；模型手里的 messages 一个字节不动；也别用泛化的
# 「（…）」去剥——正文里的括号是用户自己打的。
_VIEW_HINT_RE = re.compile(
    r"（这条转发还有 \d+ 张图没发(?:，需要看就调用 view_forward)?）"
    r"|（这组连发图片还有 \d+ 张没发(?:，需要看就调用 view_images)?）"
    r"|（另有 \d+ 张动图按设置没有发给模型）"
    r"|（引用的那条已经不在窗口里(?:，需要看就调用 view_quote)?）"
    r"|（引用的那条是转发(?:，需要看就调用 view_forward)?）"
)

# 用户 m08415：引用块里只剩 [Image N] 占位，被引消息又被裁出窗口时，模型看不到图。
# 这里只认「[Reply ID: xxx」和引用块里的图片占位，判断都在 prepare_messages 里做。
_QUOTE_ID_RE = re.compile(r"\[Reply ID:\s*(-?\d+)")
# vlm_description 模式下框架给图片占位带上说明和落盘路径
# （`[Image 一只猫, file_path: data/…]`），只认 `[Image N]` / `[Image attached]`
# 就漏了这种引用块。说明段只允许出现在 `, file_path:` 前面，且不跨中括号/换行，
# 免得把正文里随便一句 `[Image …` 当成占位。
_QUOTE_IMG_RE = re.compile(
    r"\[Image(?:\s*\d+|\s*attached)?(?:[^\[\]\r\n]*?,\s*file_path:[^\[\]\r\n]*)?\]"
)


def _quote_id_of(text: str) -> str:
    """从一行消息原文里取被引用那条的 message_id（没有就空串）。"""
    m = _QUOTE_ID_RE.search(str(text or ""))
    return m.group(1) if m else ""


def _strip_view_hint(text: str) -> str:
    """去掉只给模型看的转发提示（页面/快照投影专用）。"""
    if not text:
        return text
    if ("（这条转发还有" not in text and "（另有" not in text
            and "（引用的那条" not in text and "（这组连发图片还有" not in text):
        return text
    return _VIEW_HINT_RE.sub("", text)


def _strip_view_hint_content(content):
    """list content 里摘掉提示段；纯字符串只剥字面量，别动结构。

    没剥到东西时原样返回同一个对象：prepare_messages 每次都会先剥旧提示再按
    最新策略重插，不能因为「剥了个寂寞」就把每条多模态消息都复制一份。
    """
    if isinstance(content, str):
        return _strip_view_hint(content)
    if not isinstance(content, list):
        return content
    out = []
    changed = False
    for part in content:
        if isinstance(part, dict) and part.get("type") == "text":
            raw = str(part.get("text") or "")
            text = _strip_view_hint(raw)
            if text != raw:
                changed = True
                if not text.strip():
                    continue
                part = dict(part)
                part["text"] = text
        out.append(part)
    return out if changed else content


def view_of(msgs, limit: int = 0, bot_name: str = "", raw_sid: str = "") -> list:
    """把一份消息列表转成可 JSON 化的精简结构（列表展示用）。

    窗口状态和「最近一轮请求」里存的消息结构不同（一个可能是对象、一个是 dict），
    统一走这里，前端拿到的形状才一致。
    """
    try:
        seq = list(msgs or [])
    except TypeError:
        return []
    # 用户 m12748：@ 昵称整段是徽章，不该算字。昵称里可能带空格，通用 @ 正则
    # 只吃两个词，剩下的会被算成字——先把窗口里见过的昵称整段列出来。
    names = _nick_pool_of(seq)
    if limit and limit > 0:
        seq = seq[-limit:]
    out = []
    for msg in seq:
        if isinstance(msg, dict):
            role = msg.get("role") or ""
            content = msg.get("content")
            tool_calls = msg.get("tool_calls")
            tool_call_id = msg.get("tool_call_id") or ""
        else:
            role = getattr(msg, "role", "") or ""
            content = getattr(msg, "content", None)
            tool_calls = getattr(msg, "tool_calls", None)
            tool_call_id = getattr(msg, "tool_call_id", "") or ""
        # v4.81：投影前先剥掉只给模型看的转发提示（见 _strip_view_hint）。
        raw_source = _jsonable(content)
        content = _strip_view_hint_content(content)
        text = text_of_content(content)
        media = media_list(content, raw_sid)
        if media:
            text = _drop_media_tags(text)
        elif "[Forward" in str(text or ""):
            # v4.47（用户 m24522 第 3 项）：合并转发里的图，框架只给了 [图片] 占位。
            # 补内容的时候（decision/forward_fetch）已经顺手把图存进插件缓存，
            # 这里按 message_id 取回来挂上，卡片里就能真看到图，不再是四个字。
            try:
                from ..decision.forward_fetch import media_for_text as _fwd_media_of
                media = _fwd_media_of(text) or []
            except Exception:
                media = []
        item = {
            "role": role,
            "text": text,
            "chars": visible_chars(text, names),
            "tools": len(tool_calls or []),
            "tool_call_id": str(tool_call_id),
            "raw": _jsonable(content),
            "media": media,
            "name": _tool_name(msg),
            "tc": _tool_calls_of(tool_calls, display=True),
        }
        _tool_refs = _get(msg, "media_refs")
        if isinstance(_tool_refs, list) and _tool_refs:
            item["media_refs"] = [dict(r) for r in _tool_refs if isinstance(r, dict)]
        # 连发图片合并（burst_images.merge_image_bursts）在行上留了成员消息号：
        # 美化档靠它把原图按组拼回来，原文/对照档不看它。
        _burst_members = _get(msg, "burst_members")
        if isinstance(_burst_members, (list, tuple)) and len(_burst_members) > 1:
            item["burst_members"] = [str(_m).strip() for _m in _burst_members if str(_m).strip()]
        if raw_source != item["raw"]:
            item["raw_original"] = raw_source
        # 用户 m17018 图2：跳过项要按时间插回上下文原位，前端得知道每条消息的时刻。
        # 没有可信时刻的消息（None / 0 / 负数 / inf / nan）不补 ts——v3.01 的契约是
        # 「缺时间戳绝不用当前时间或请求时间顶上」，页面也就不会凭空画一个时刻。
        try:
            _ts = float(_get(msg, "ts") or 0.0)
        except (TypeError, ValueError):
            _ts = 0.0
        if _ts > 0 and math.isfinite(_ts):
            item["ts"] = _ts
        # 决策注记：名字换成注记名，正文剥掉「[决策记录] HH:MM」这一截，
        # 时刻单拎成 at，前端按普通一条 assistant 消息画（用户 m11166 图2）。
        if role == "assistant" and (item["name"] in (_DEC_NOTE_NAME, _DEC_NOTE_NAME_OLD)
                                    or text.startswith("[决策记录]")
                                    or bool(_get(msg, "dec"))):
            _m = _DEC_NOTE_HEAD.match(text)
            if _m:
                text = text[_m.end():]
                item["text"] = text
                item["chars"] = visible_chars(text, names)
                item["raw"] = text
                item["raw_original"] = raw_source
                if _m.group(1):
                    item["at"] = _m.group(1)
            elif _DEC_NOTE_TS_HEAD.match(text):
                # v4.39（用户 m20312）：注记正文开头也带「[HH:MM] 」了（真正的请求原文）。
                # 时间拎成 at 给左侧那一列，正文剥掉前缀；raw 保留整行，原文档照原样显示。
                _m2 = _DEC_NOTE_TS_HEAD.match(text)
                _body = strip_note_decl(text[_m2.end():])
                item["text"] = _body
                item["chars"] = visible_chars(_body, names)
                item["at"] = _m2.group(1)
                item["raw_original"] = raw_source
            else:
                item["raw"] = text
                item["raw_original"] = raw_source
                # v4.05（用户 m12604）：正文不再带「[决策记录] HH:MM」，
                # 时间从消息自己的 ts 取。
                _ts = _get(msg, "ts")
                try:
                    if _ts:
                        item["at"] = time.strftime("%H:%M", time.localtime(float(_ts)))
                except Exception:
                    pass
            item["decnote"] = True
            timing = _get(msg, "decision_timing")
            if isinstance(timing, dict):
                item["decision_timing"] = dict(timing)
            item["name"] = _DEC_NOTE_NAME
            item["who"] = _DEC_NOTE_NAME
        # 工具回调（用户 m18435 第 2 条）：标题就是工具名，正文剥掉
        # 「[HH:MM] 【工具回调 xxx】」这一截，时刻单拎成 at，其余按普通
        # assistant 消息画。模型看到的那份仍带声明，这里只影响显示。
        elif role == "assistant" and is_tool_note(msg):
            _m3 = _TIME_HEAD_RE.match(text)
            _body = text
            if _m3:
                item["at"] = _m3.group(1)
                _body = text[_m3.end():]
            _body = _TOOL_NOTE_DECL_RE.sub("", _body)
            item["text"] = _body
            item["chars"] = visible_chars(_body, names)
            item["raw"] = _body
            item["raw_original"] = raw_source
            if not item.get("at"):
                _ts = _get(msg, "ts")
                try:
                    if _ts:
                        item["at"] = time.strftime("%H:%M", time.localtime(float(_ts)))
                except Exception:
                    pass
            item["toolnote"] = True
            item["name"] = str(_get(msg, "name") or "")
            item["who"] = item["name"]
            # 用户 m20315 图1：工具回调带的图就是它自己的（nai 发出去的那张），
            # 不能画成「归属未确认的附件」。这里补一份自有投影，前端照普通消息画。
            if media:
                item["display"] = {
                    "own_media_known": True,
                    "own_media": [dict(r) for r in media if isinstance(r, dict)],
                    "unassigned_media": [],
                    "own_body": _body,
                    "direct_reply": None,
                    "source": "tool_note",
                }
        # 撤回消息注记（v27.1，用户 m35283）：也当一条具名 assistant 注记画，who 是
        # 「撤回消息」，不能装成桃华说的话。
        elif role == "assistant" and is_recall_note(msg):
            _m4 = _TIME_HEAD_RE.match(text)
            _body = text
            if _m4:
                item["at"] = _m4.group(1)
                _body = text[_m4.end():]
            _body = _RECALL_NOTE_DECL_RE.sub("", _body)
            item["text"] = _body
            item["chars"] = visible_chars(_body, names)
            item["raw"] = _body
            item["raw_original"] = raw_source
            if not item.get("at"):
                _ts = _get(msg, "ts")
                try:
                    if _ts:
                        item["at"] = time.strftime("%H:%M", time.localtime(float(_ts)))
                except Exception:
                    pass
            item["recallnote"] = True
            item["name"] = RECALL_NOTE_NAME
            item["who"] = RECALL_NOTE_NAME
        # 谁说的：只给 assistant 用，前端拿它当卡片标题。
        # 名字**不能**塞进 content——模型会照着历史格式学，把 [桃华] 写进
        # 自己的输出里（用户 m29392 图1 就是这么来的）。role 才是给模型看的信号。
        if (role == "assistant" and bot_name and not item.get("decnote")
                and not item.get("toolnote") and not item.get("recallnote")):
            item["who"] = bot_name
        # v4.22（用户 m21783）：文件卡信息带出到页面（只影响显示）
        _files = msg.get("files") if isinstance(msg, dict) else getattr(msg, "files", None)
        if _files:
            item["files"] = [dict(f) for f in _files if isinstance(f, dict)]
        out.append(item)
    return out


def strip_group_tags(text: str) -> str:
    """去掉消息前缀里的 `group_name: … group_id: …`。"""
    if not text or "group_name:" not in text:
        return text
    return _GROUP_RE.sub("", text)


# 框架把多模态项转成文本时，图片/音频会留下这种字面量标签，
# 模型看了只会当噪音，换成中文标记（v2.28）
_LITERAL_MEDIA = (
    ("[kira_image_ref]", "[图片]"),
    ("[input_image]", "[图片]"),
    ("[image_url]", "[图片]"),
    ("[input_audio]", "[语音]"),
)


# 用户 task-8 第 1 条：合并转发在框架历史里只剩一个「有头没正文」的行，
#   [15:36] [message_id: -1237075442] [user_nickname: 吴中生, user_id: 1050076370] |
# 框架摘不出转发内容时 message_str 就长这样（正文是空的，只剩一根竖线）。
# 模型和页面都只看见一根竖线，既不知道这里有转发、也不知道内容没取到。
# 这里只在「生成窗口/快照文本」时补一个占位，已落盘的请求文件一个字节都不动，
# 正常消息（竖线后面有正文的）也不碰。
_EMPTY_FORWARD_RE = re.compile(r"(?m)^(.*\[message_id:[^\]\n]*\][^\n|]*?)\s*\|\s*$")
# 用户 m13960 图1：框架自己那版空壳写的是「| [Forward]」，正文不算空，旧的正则接不住，
# 快照里就一直显示「内容未获取」。带 [Forward] 标记的空壳也要一起认。
_FORWARD_SHELL_RE = re.compile(r"(?m)^(.*\[message_id:[^\]\n]*\][^\n|]*?)\s*\|\s*\[Forward\]\s*$")
_MID_IN_HEAD_RE = re.compile(r"\[message_id:\s*([^\]\s]+)\s*\]")
FORWARD_EMPTY_PLACEHOLDER = "[合并转发/内容未获取]"


def _cached_forward_block(mid: str) -> str:
    """按外层 message_id 取已经补回来的转发正文（用户 m13960 图1）。"""
    try:
        from ..forward_fetch import block_for_mid

        return block_for_mid(mid)
    except Exception:
        return ""


def _fill_empty_forward(text: str) -> str:
    """给「只有头、正文为空」的消息行补上转发占位（用户 task-8 第 1 条）。

    用户 m13960 图1：正文其实早按 message_id 补回来了，只是生成窗口文本时没去查，
    快照里照旧写着「内容未获取」。这里先查缓存，查不到才写占位。
    """
    if "[message_id:" not in text:
        return text

    def _sub(m):
        head = m.group(1)
        hit = _MID_IN_HEAD_RE.search(head)
        if hit:
            cached = _cached_forward_block(hit.group(1))
            if cached:
                return head + " | " + cached
        return head + " | " + FORWARD_EMPTY_PLACEHOLDER

    def _shell(m):
        head = m.group(1)
        hit = _MID_IN_HEAD_RE.search(head)
        if hit:
            cached = _cached_forward_block(hit.group(1))
            if cached:
                return head + " | " + cached
        return m.group(0)

    text = _EMPTY_FORWARD_RE.sub(_sub, text)
    return _FORWARD_SHELL_RE.sub(_shell, text)


def _clean(text: str) -> str:
    if "<group_observe>" in text:
        text = _OBSERVE_RE.sub("", text)
    text = strip_group_tags(text)
    if "[" in text:
        for old, new in _LITERAL_MEDIA:
            if old in text:
                text = text.replace(old, new)
    text = _fill_empty_forward(text)
    return text.rstrip()


def clean_content(content):
    """把 content 里的群标识洗掉。str 与多模态 list 都要处理。

    多模态消息的 content 是 [{"type": "text", "text": "..."}, {"type": "image_url", ...}]，
    只洗 str 会漏掉所有带图的消息——实测群聊历史里 20 条有 10 条是这种形态。
    图片本身原样保留（v2.23 起不再换占位，413 的真因是历史条数失控，见计数修复）。
    """
    if isinstance(content, str):
        return _clean(content)
    if isinstance(content, (list, tuple)):
        out = []
        for part in content:
            if isinstance(part, str):
                out.append(_clean(part))
                continue
            if isinstance(part, dict):
                item = dict(part)
                text = item.get("text")
                if isinstance(text, str):
                    item["text"] = _clean(text)
                out.append(item)
                continue
            text = getattr(part, "text", None)
            if isinstance(text, str):
                try:
                    item = part.model_copy(update={"text": _clean(text)})
                except Exception:
                    item = part
                out.append(item)
                continue
            out.append(part)
        return out
    return content


# 上游报错可能被框架包成 [21:44] <msg>[名字] <text>[ProviderError] …</text></msg>，
# 不能只看开头；只认带 ProviderError 且后面跟已知错误正文的 assistant 假回复。
_ERROR_RE = re.compile(
    r"\[ProviderError\]\s*(?:All models in the group failed|InternalServerError|Error code:|$)"
)
# 模型看到历史里 assistant 都带【名字】，自己输出时也会跟着写一个；
# 再叠上我们加的就会变成【樱井桃华】【桃华】。加之前先剥掉已有的
# （2026-11-08 起我们自己写的也是【名字】，老记录里的 [名字] 一并认）。
_OLD_TAG_RE = re.compile(r"^\s*【[^】]{1,24}】\s*")
#: <msg ...> 开头（机器人回复的框架格式）
_MSG_HEAD_RE = re.compile(r"^\s*(<msg\b[^>]*>)\s*")
_TS_RE = re.compile(
    r"\[([A-Z][a-z]{2})\s+(\d{1,2})\s+(\d{4})\s+(\d{1,2}:\d{2})(?::\d{2})?(?:\s+[A-Z][a-z]{2})?\]"
)
_MONTHS = {
    "Jan": "01", "Feb": "02", "Mar": "03", "Apr": "04", "May": "05", "Jun": "06",
    "Jul": "07", "Aug": "08", "Sep": "09", "Oct": "10", "Nov": "11", "Dec": "12",
}


def _assistant_prefix(text: str, name: str = "", stamp: str = "") -> str:
    """Normalize only recognized header metadata; never consume body [brackets]."""
    if not isinstance(text, str) or not text.strip():
        return text
    time_head = re.compile(r"^\s*(\[(?:\d{1,2}:\d{2}(?::\d{2})?|[A-Z][a-z]{2}\s+\d{1,2}\s+\d{4}\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s+[A-Z][a-z]{2})?)\])\s*")
    # 2026-11-08（J）：名字标签统一成【名字】，老记录里的 [名字] 也照旧认得。
    name_head = re.compile(r"^\s*[\[【]" + re.escape(name) + r"[\]】]\s*") if name else None
    # A different square-bracket name is metadata only when a structural tag
    # follows it (optionally after a timestamp). Plain [正文] remains body text.
    structured_name = re.compile(
        r"^\s*(?:\[[^\]\n]{1,24}\]|【[^】\n]{1,24}】)\s*"
        r"(?=(?:\[\d{1,2}:\d{2}(?::\d{2})?\]\s*)*<[A-Za-z][\w:-]*(?:\s|/?>))")
    found_time = ""

    def peel(value, legacy=False):
        nonlocal found_time
        while True:
            match = time_head.match(value)
            if match:
                found_time = found_time or match.group(1)
            else:
                match = name_head.match(value) if name_head else None
                if not match and legacy:
                    match = _OLD_TAG_RE.match(value)
                if not match:
                    match = structured_name.match(value)
            if not match:
                return value
            value = value[match.end():]

    body = peel(text, legacy=True)
    head = _MSG_HEAD_RE.match(body)
    if head:
        rest = peel(body[head.end():])
        body = head.group(1) + (("【" + name + "】 ") if name else "") + rest
    elif name:
        body = "【" + name + "】 " + body
    prefix = found_time or ("[" + stamp + "]" if stamp else "")
    return (prefix + " " if prefix else "") + body




def _stamp_bot_tag(text: str, tag: str) -> str:
    """Place one known name after MSG and one existing time before MSG."""
    name = str(tag or "").strip()
    # 标签从「[名字] 」换成「【名字】 」之后，两种括号都要能剥出名字。
    for left, right in (("[", "]"), ("【", "】")):
        if name.startswith(left) and name.endswith(right):
            name = name[len(left):-len(right)]
    return _assistant_prefix(text, name.strip())


def is_error_message(msg) -> bool:
    """上游报错被框架当成 assistant 回复存进了历史（[ProviderError] …）。

    2026-11-01（用户 m05804）：错误正文前会带 [21:44] <msg>[名字] <text>，
    原来按开头匹配完全认不出，错误就被当历史带进下一轮。只对 assistant 生效，
    用户引用同一段报错时不能删用户的话。
    """
    if str(_get(msg, "role") or "").strip().lower() != "assistant":
        return False
    text = str(text_of_content(_get(msg, "content")) or "")
    return bool(_ERROR_RE.search(text))


def strip_error_messages(messages) -> List[Any]:
    """把上游报错那种「假回复」剔掉——它对模型没有信息量，纯烧 token。"""
    return [m for m in messages if not is_error_message(m)]


def shrink_timestamp(text: str) -> str:
    """[Oct 19 2026 23:52 Mon] -> [23:52]。

    只要时分就够了：日期、星期几在动态段（time）里本来就有，模型不缺这个锚点。
    每条从 23 个字符压到 7 个，20 条历史就是 320 个字符（用户 m21394）。
    """
    if not isinstance(text, str) or "[" not in text:
        return text

    def rep(m):
        if not _MONTHS.get(m.group(1)):
            return m.group(0)
        return "[%s]" % (m.group(4),)

    return _TS_RE.sub(rep, text)


def _map_text(content, fn):
    """对 content 里的文本段应用 fn（str 与多模态数组都处理）。"""
    if isinstance(content, str):
        return fn(content)
    if isinstance(content, (list, tuple)):
        out = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                item = dict(part)
                item["text"] = fn(item["text"])
                out.append(item)
            else:
                out.append(part)
        return out
    return content


def shrink_content(content):
    """对单条消息的 content 压时间戳（str 与多模态数组都能吃）。"""
    return _map_text(content, shrink_timestamp)


def shrink_timestamps(messages) -> List[Any]:
    """只改发出去的那一份：窗口本体保留原样，页面上还能看到完整时间。"""
    out = []
    for msg in messages:
        content = _get(msg, "content")
        new = _map_text(content, shrink_timestamp)
        if new is content:
            out.append(msg)
            continue
        if isinstance(msg, dict):
            item = dict(msg)
            item["content"] = new
            out.append(item)
        else:
            try:
                out.append(msg.model_copy(update={"content": new}))
            except Exception:
                out.append(msg)
    return out


_TIME_HEAD_RE = re.compile(r"^\s*\[(\d{1,2}:\d{2})\]")






# 用户 m17492 图5/图6：别的插件（比如 nai 出图）完成后会发一条 is_notice 通知事件，
# 框架把它格式化成「[15:12] Notice [group_id: N, user_id: N] | 」，正文是空的。
# 那不是谁说的话，进窗口只会变成一条没头没尾的 user 消息（实时窗里那行红框，
# 灰色快照的结尾也是它），所以入窗前一律剔掉。
_NOTICE_SHELL_RE = re.compile(
    r"^\[(?:\s*\d{1,2}:\d{2}\s*"
    r"|[A-Z][a-z]{2}\s+\d{1,2}\s+\d{4}\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s+[A-Z][a-z]{2})?)\]"
    r"\s*Notice\s*\[(?:group_id|user_id):[^\]]*\]\s*\|")


def is_notice_shell_text(text) -> bool:
    """这段正文是不是「只有一句通知头、没有实际内容」。"""
    body = str(text or "").strip()
    if not body:
        return False
    head = _NOTICE_SHELL_RE.match(body)
    if head is None:
        return False
    return not body[head.end():].strip()


def notice_shell_ts(text, now=None) -> float:
    """通知壳头上的 [HH:MM] 换成时间戳（拿不到就 0）。

    用户 m20315 第 2 条：通知壳要和工具回调合成一条 assistant，时间就用通知
    到达的那一刻——工具回调的 ts 决定它自己的 [HH:MM]，不能按前后 user 推。
    """
    body = str(text or "").strip()
    head = _TIME_HEAD_RE.match(body)
    if head is not None:
        stamp = head.group(1)
    else:
        # 框架原生格式是「[Nov 10 2026 21:08 Tue]」：_commit_tool_notes 在
        # _strip_group_tags 压时间戳之前就会看到它，这里也要认。
        long_head = _TS_RE.match(body)
        if long_head is None:
            return 0.0
        stamp = long_head.group(4)
    try:
        hh, mm = (int(x) for x in stamp.split(":")[:2])
    except (TypeError, ValueError):
        return 0.0
    now = float(now or time.time())
    base = time.localtime(now)
    try:
        ts = time.mktime((base.tm_year, base.tm_mon, base.tm_mday, hh, mm, 0, 0, 0, -1))
    except (OverflowError, ValueError):
        return 0.0
    # 跨零点：23:59 的通知在 00:01 处理，按今天算会跑到未来，退回前一天。
    if ts - now > 12 * 3600:
        ts -= 86400
    return ts



def is_notice_shell(msg) -> bool:
    """这条消息是不是空的通知壳。"""
    try:
        return is_notice_shell_text(text_of_content(_get(msg, "content")))
    except Exception:
        return False


def strip_notice_shells(messages) -> List[Any]:
    """剔掉空的通知壳（返回新列表，不改入参）。"""
    out = []
    for msg in messages or []:
        if is_notice_shell(msg):
            continue
        out.append(msg)
    return out


def is_decision_note(msg) -> bool:
    """这条消息是不是我们自己塞进上下文的决策记录（v3.97，用户 m09615 图6~图8）。

    决策记录是以 assistant 身份进上下文的，框架下一轮又把它当自己的记忆吐回来，
    于是同一条决策在窗口里越攒越多、旧的还排到新的前面。凡是 assistant 且名字
    就是那句建议、或者正文以「[决策记录]」开头的，一律认成注记：入窗前剔掉，
    出口再按最新的决策重新插一条。
    """
    try:
        role = str(_get(msg, "role") or "")
        name = str(_get(msg, "name") or "")
        text = str(text_of_content(_get(msg, "content")) or "")
    except Exception:
        return False
    if role != "assistant":
        return False
    if bool(_get(msg, "dec")):
        return True
    if name in ("对当前聊天消息的决策建议", "对以上聊天记录的决策建议"):
        return True
    t = text.lstrip()
    if t.startswith("[决策记录]"):
        return True
    # v4.65（用户 m36008）：出口会给注记加「[对当前聊天消息的决策建议] 」，
    # 带这个声明的副本也要认成注记。
    if _DEC_NOTE_DECL_RE.match(t):
        return True
    # v4.05（用户 m12604）：正文不再带前缀，靠开头的「判定要回／判定不回」认。
    # 2026-10-31（用户 m05138）：新注记改写成「建议回复／建议不回」，旧记录继续认。
    return (t.startswith("建议回复") or t.startswith("建议不回")
            or t.startswith("判定要回") or t.startswith("判定不回"))


#: 撤回消息注记的名字（v27.1，用户 m35283）。撤回发生时往窗口落一条具名 assistant
#: 注记，决策与回复请求都能看到「谁撤回了什么原文」——不再只在未进入上下文里。
RECALL_NOTE_NAME = "撤回消息"
_RECALL_NOTE_DECL_RE = re.compile(r"^\s*\[撤回消息\]\s*")


def is_recall_note(msg) -> bool:
    """这条 assistant 消息是不是我们落的「撤回消息」注记。"""
    try:
        role = str(_get(msg, "role") or "")
        if role != "assistant":
            return False
        if str(_get(msg, "name") or "") == RECALL_NOTE_NAME:
            return True
        text = str(text_of_content(_get(msg, "content")) or "").lstrip()
        m = _TIME_HEAD_RE.match(text)
        if m:
            text = text[m.end():].lstrip()
        return bool(_RECALL_NOTE_DECL_RE.match(text))
    except Exception:
        return False


# 用户 m18435 第 2 条：别的插件（比如 nai 出图）跑完，会把结果作为一条
# name="<工具>_completion" 的 Prompt 挂进下一轮请求。以前 commit_round 只认
# name=="message"，这份结果哪儿都没留下——实时窗里只剩那句被剔掉的空 Notice 头，
# 用户看不到工具到底返回了什么。现在把它记成一条带工具名的 assistant 消息，
# 名字就叫「工具回调·nai_studio」，前端拿它当卡片标题。
_TOOL_NOTE_PREFIX = "工具回调·"
#: 正文开头的「【工具回调 xxx】」声明，只给模型看，出口（view_of）剥掉。
_TOOL_NOTE_DECL_RE = re.compile(r"^\s*【工具回调[^】]*】\s*")


def tool_note_name(tool: str) -> str:
    """工具回调消息的名字：工具回调·<工具名>。"""
    return _TOOL_NOTE_PREFIX + str(tool or "").strip()


def is_tool_note(msg) -> bool:
    """这条消息是不是某个工具的回调结果（用户 m18435 第 2 条）。

    三条路认：自带 tnote 标记、名字是「工具回调·x」、或者正文以
    「【工具回调 x】」开头。最后一条是为了框架记忆回吐——那边只留 role/content，
    name 和 tnote 都没了，只剩这句声明还能认出来（不然下一轮就重复并入一条）。
    """
    try:
        role = str(_get(msg, "role") or "")
        name = str(_get(msg, "name") or "")
        text = str(text_of_content(_get(msg, "content")) or "")
    except Exception:
        return False
    if role != "assistant":
        return False
    if bool(_get(msg, "tnote")):
        return True
    if name.startswith(_TOOL_NOTE_PREFIX):
        return True
    body = text.lstrip()
    head = _TIME_HEAD_RE.match(body)
    if head:
        body = body[head.end():].lstrip()
    return bool(_TOOL_NOTE_DECL_RE.match(body))


#: 图片消息里的 [HH:MM] 与 [user_nickname: X]（v4.39，用户 m20816）。
_IMG_TS_RE = re.compile(r"\[\s*(\d{1,2}:\d{2})\s*\]")
#: 窗口里的时间戳不一定是「[18:21]」这种纯时间：框架那边有时是
#: 「[Oct 30 2026 18:21 Fri]」。这一条专门在这种长括号里捞时间。
_IMG_TS_LOOSE_RE = re.compile(r"\[[^\[\]]{0,48}?(\d{1,2}:\d{2})(?::\d{2})?[^\[\]]{0,48}?\]")
_IMG_WHO_RE = re.compile(r"\[user_nickname:\s*([^\],\|]+)")


def img_meta(text) -> tuple:
    """从一条消息原文里抠出「发图时间」和「谁发的」（v4.39，用户 m20816）。

    决策带图时要给每张图配一行「图 2 · [18:21] 大椰果」，模型才知道这张图对应
    聊天记录里的哪一句；抠不出来就留空，绝不因此丢图。
    """
    t = str(text or "")
    ts = ""
    m = _IMG_TS_RE.search(t) or _IMG_TS_LOOSE_RE.search(t)
    if m:
        ts = m.group(1)
    who = ""
    m2 = _IMG_WHO_RE.search(t)
    if m2:
        who = m2.group(1).strip()
    return ts, who


def stamp_assistant_time(messages) -> List[Any]:
    """给 assistant 消息补上时间（用户 m30009 图4）。

    框架存下来的 assistant 只有 <msg message_id="X">[名字] <text>…</text></msg>，
    没有时间；user 每条都带 [HH:MM]。bot 的回复永远紧跟在触发它的那批 user 之后，
    所以拿「前面最近一条 user 的时间」当它的时间；窗口开头那几条前面没有 user，
    就退而用后面最近一条 user 的时间。

    只在出口补，窗口本体不动 —— 每轮按同样输入算，结果一样，前缀不会抖。
    """
    def first_text(content):
        if isinstance(content, str):
            return content
        if isinstance(content, (list, tuple)):
            return next((part["text"] for part in content if isinstance(part, dict)
                         and isinstance(part.get("text"), str) and part["text"].strip()), "")
        return ""

    times = []
    for msg in messages:
        content = _get(msg, "content")
        t = ""
        if str(_get(msg, "role") or "") == "user":
            mm = _TIME_HEAD_RE.match(first_text(content))
            if mm:
                t = mm.group(1)
        times.append(t)
    out = []
    for i, msg in enumerate(messages):
        role = str(_get(msg, "role") or "")
        content = _get(msg, "content")
        text = first_text(content)
        if role != "assistant" or not text.strip():
            out.append(msg)
            continue
        # v4.03（用户 m11947）：注记自带「[决策记录] HH:MM」，再补一个时间就成了
        # 「[21:34] [决策记录] 21:34 …」，而且按前后 user 推出来的时间每轮可能不同。
        # v4.39（用户 m20312）：「[XX:XX] 时间戳还是要加」——注记也照 bot 消息一样带时间，
        # 但用它自己的 ts（判定那一刻），不按前后 user 推；同一个 ts 每轮算出来一样，前缀不抖。
        stamp = ""
        is_note = is_decision_note(msg)
        # 用户 m18435 第 2 条：工具回调也是 assistant，但它发生在「那一刻」，
        # 不能按前后 user 推——异步工具的结果可能比触发它的用户消息晚好几分钟。
        # v27.1（用户 m35283）：撤回消息注记同理，用自己的 ts（撤回那一刻）。
        is_recall_note_msg = (not is_note) and is_recall_note(msg)
        is_tool = (not is_note) and not is_recall_note_msg and is_tool_note(msg)
        if is_note or is_tool or is_recall_note_msg:
            try:
                _nts = _get(msg, "ts")
                if _nts:
                    stamp = time.strftime("%H:%M", time.localtime(float(_nts)))
            except Exception:
                stamp = ""
            if _TIME_HEAD_RE.match(text):
                out.append(msg)
                continue
            if not stamp:
                # v4.40（用户 m22856）：老注记的 ts 可能已经丢了（旧版序列化只留
                # role/content/name）。宁可差几分钟，也不能让这一行光秃秃没有时间：
                # 退回「前面最近一条用户消息的时间」，前面没有就用后面最近一条。
                for j in range(i - 1, -1, -1):
                    if times[j]:
                        stamp = times[j]
                        break
                if not stamp:
                    for j in range(i + 1, len(times)):
                        if times[j]:
                            stamp = times[j]
                            break
            if not stamp:
                out.append(msg)
                continue
        else:
            if _TIME_HEAD_RE.match(text):
                out.append(msg)
                continue
            for j in range(i - 1, -1, -1):
                if times[j]:
                    stamp = times[j]
                    break
            if not stamp:
                for j in range(i + 1, len(times)):
                    if times[j]:
                        stamp = times[j]
                        break
            if not stamp:
                out.append(msg)
                continue
        # 时间戳放最前面，和 user 的「[23:52] [message_id: …]」一个位置（用户 m30252）
        # v4.65（用户 m36008）：注记的时间后面还要带上「[对当前聊天消息的决策建议]」。
        # 以前只有 role=assistant，模型分不清这句是判定还是自己说过的话，上下文会串味。
        head = "[" + stamp + "] "
        body = text
        if is_note:
            head += "[" + _DEC_NOTE_NAME + "] "
            body = strip_note_decl(text)
        elif is_recall_note_msg:
            head += "[" + RECALL_NOTE_NAME + "] "
        newtext = head + body
        newc = newtext
        if isinstance(content, (list, tuple)):
            newc = list(content)
            for index, part in enumerate(newc):
                if isinstance(part, dict) and part.get("text") == text:
                    newc[index] = dict(part, text=newtext)
                    break
        if isinstance(msg, dict):
            item = dict(msg)
            item["content"] = newc
            out.append(item)
        else:
            try:
                out.append(msg.model_copy(update={"content": newc}))
            except Exception:
                out.append(msg)
    return out


IMAGE_TYPES = ("image_url", "image", "kira_image_ref", "input_image")
IMAGE_PLACEHOLDER = "[图片]"


def _part_type(part):
    if isinstance(part, dict):
        return part.get("type")
    return getattr(part, "type", None)


_IMG_HASH_NAME = re.compile(r"^(?:mdp_)?([0-9a-f]{32,40})(?:_[A-Za-z0-9]+)*\.[A-Za-z0-9]+$")


def _has_image(content) -> bool:
    if not isinstance(content, (list, tuple)):
        return False
    return any(_part_type(p) in IMAGE_TYPES for p in content)


def _replace_images(msg):
    """把一条消息里的图片项换成文本占位，其余项原样。"""
    content = _get(msg, "content")
    parts = []
    for part in content:
        if _part_type(part) in IMAGE_TYPES:
            parts.append({"type": "text", "text": IMAGE_PLACEHOLDER})
        else:
            parts.append(part)
    if isinstance(msg, dict):
        out = dict(msg)
        out["content"] = parts
        return out
    try:
        return msg.model_copy(update={"content": parts})
    except Exception:
        return msg


def _with_content(msg, parts):
    """换掉一条消息的 content，dict 与 pydantic 对象都支持。"""
    if isinstance(msg, dict):
        out = dict(msg)
        out["content"] = parts
        return out
    try:
        return msg.model_copy(update={"content": parts})
    except Exception:
        return msg


def strip_old_images(messages, keep: int = 128) -> List[Any]:
    """只保留最早 keep 张原图，再往后的换成「[图片]」。

    用户 m24812：名额先到先得——窗口里先来的图先占名额，满了以后新进来的图
    直接变占位符，老图一张都不动。这样新图进来不会改写任何历史，前缀缓存也就
    不会因为「图被换掉」而断；反过来（保留最新的 N 张）每来一张新图都要把最老
    的一张换掉，等于每轮都让前缀失效。

    默认 128 张（MaiBot 的 `visual.max_image_num` 也是 128）——框架发图前会把
    超过 1MB 的图压缩，正常群聊根本摸不到这个上限。

    窗口本体不动，只改发出去的那一份，所以页面上还能看到原图。
    """
    if keep < 0:
        return list(messages)
    out = list(messages)
    kept = 0
    for i in range(len(out)):
        content = _get(out[i], "content")
        if not _has_image(content):
            continue
        parts = list(content)
        changed = False
        # 同一条消息里也按「前面的更早」算
        for j in range(len(parts)):
            part = parts[j]
            if _part_type(part) not in IMAGE_TYPES:
                continue
            if kept >= keep:
                parts[j] = {"type": "text", "text": IMAGE_PLACEHOLDER}
                changed = True
                continue
            kept += 1
        if changed:
            out[i] = _with_content(out[i], parts)
    return out


def _strip_own_placeholders(parts):
    """这条消息已编号附图：把正文里宿主打的 [Image attached] / [图片] 摘掉。

    只动普通文字 part；ImageLabel 自己也是 text part（如〔图 #5〕/〔同图 #1〕），不能摘。
    引用/转发/卡片段里的占位由 strip_own_image_placeholders 原样保留。
    """
    changed = False
    out = []
    for part in parts:
        if not isinstance(part, ImageLabel) and isinstance(part, dict) and _part_type(part) == "text":
            text = str(part.get("text") or "")
            cleaned = strip_own_image_placeholders(text)
            if cleaned != text:
                part = dict(part, text=cleaned)
                changed = True
        out.append(part)
    return out if changed else parts


#: 宿主贴在表情图前的占位；表情图单独编号时随占位一起摘掉。
_STICKER_TAIL_RE = re.compile(r"[|｜]?[ \t]*\[(?:表情|Sticker(?: attached|:[^\]\r\n]*)?)\][ \t]*$")


def _take_sticker_placeholder(parts) -> bool:
    """图片前是宿主的 [表情] 占位：摘掉它，并回答这张图是不是表情图。"""
    if not parts:
        return False
    last = parts[-1]
    if (not isinstance(last, dict) or isinstance(last, ImageLabel)
            or _part_type(last) != "text"):
        return False
    text = str(last.get("text") or "")
    match = _STICKER_TAIL_RE.search(text)
    if not match:
        return False
    parts[-1] = dict(last, text=text[:match.start()].rstrip())
    return True


def _number_model_images(messages, keep, sources, originals):
    """仅处理本次模型可见的 user 图片。先认同图，再给真正带图的位置分配名额。

    不查询预计裁切或跨轮保存首图；实际窗口变化时，自然由仍可见的最早一份接替。
    originals 由 emit 在派生前记录，避免不同动图首帧/压缩结果相同而误合并。
    表情图（宿主在图片前写 [表情]）单独编号 [表情 #N]，普通图仍用〔图 #N〕。
    """
    seen = {}
    out = list(messages)
    sent = 0
    images = 0
    stickers = 0
    for i, msg in enumerate(messages):
        content = _get(msg, "content")
        if _get(msg, "role") != "user" or not _has_image(content):
            continue
        mid = _mid_of_text(text_of_content(content))
        notes = (sources.get(mid) or {}).get("notes", set())
        result = []
        labelled = False
        skip = -1
        for j, part in enumerate(content):
            if j == skip:
                continue
            if _part_type(part) not in IMAGE_TYPES:
                result.append(part)
                continue
            path = str(_get(part, "path") or "")
            key = originals.get(id(part))
            previous = seen.get(key) if key else None
            after = content[j + 1] if j + 1 < len(content) else None
            note = _get(after, "text") if _part_type(after) == "text" else ""
            note = note if note in notes else ""
            if previous or (keep >= 0 and sent >= keep):
                if previous:
                    result.append(ImageLabel(previous[0], previous[1], repeat=True,
                                             sticker=previous[2]))
                else:
                    result.append(ImageLabel(0, None, omitted=True))
                labelled = True
                if note:
                    skip = j + 1
                continue
            sent += 1
            sticker = _take_sticker_placeholder(result)
            if sticker:
                stickers += 1
                number = stickers
            else:
                images += 1
                number = images
            # 即使不能证明内容相同，也保留该图，不靠原文件名猜测。
            anchor = (mid, path)
            if key:
                seen[key] = (number, anchor, sticker)
            result.append(ImageLabel(number, anchor, note=note, sticker=sticker))
            result.append(part)
            labelled = True
        if labelled:
            result = _strip_own_placeholders(result)
        out[i] = _with_content(msg, result)
    return out


#: 工具消息正文里图片占位的两种写法（框架清理前/后）。
_TOOL_TOKEN_RE = re.compile(r"\[kira_image_ref\]|\[图片\]")


def _label_tool_image_placeholders(messages, tool_media=None, originals=None, digest_of=None,
                                  fallback_labels=None):
    """工具消息里的图片占位换成〔图 #N〕：指向本轮已经编号的那张图。

    commit_tool_round 在窗口的工具消息上留了 media_refs（原图引用，和正文里
    [kira_image_ref] 占位一一对应）。请求/展示的编号定好后，把工具行里的占位
    换成本轮编号，模型和页面上就能跟正文里同编号的图对上。历史里还没出现过
    的新图（例如转发里原本未附上的图）顺延当前最大号分配〔图 #N〕并登记进
    label_of；同时把编号挂到该工具行的 media_refs 上供页面展示。只改这一份，
    窗口本体不动。
    """
    out = list(messages or [])
    label_of = {}
    root = _data_root()
    max_num = 0

    def note_numbers(text):
        nonlocal max_num
        for hit in _LABEL_TEXT_RE.finditer(str(text or "")):
            try:
                max_num = max(max_num, int(hit.group(1)))
            except (TypeError, ValueError):
                pass

    def image_key(path, part=None):
        text = str(path or "")
        digest = (originals or {}).get(id(part)) if part is not None else None
        if not digest and text:
            try:
                if digest_of is not None:
                    digest = digest_of(text) or ""
                elif root is not None:
                    digest = _src_digest(root / text) or ""
            except Exception:
                digest = ""
        return digest or text

    for msg in out:
        content = _get(msg, "content")
        if isinstance(content, str):
            note_numbers(content)
            continue
        if not isinstance(content, list):
            continue
        pending = ""
        for part in content:
            typ = _part_type(part)
            if typ == "text":
                text = str(_get(part, "text") or "").strip()
                note_numbers(text)
                if _LABEL_TEXT_RE.fullmatch(text):
                    pending = text
            elif typ in IMAGE_TYPES:
                key = image_key(_get(part, "path"), part)
                if pending and key:
                    label_of.setdefault(key, pending)
                pending = ""
            else:
                pending = ""
    for i, msg in enumerate(out):
        if str(_get(msg, "role") or "") != "tool":
            continue
        content = _get(msg, "content")
        if not isinstance(content, str):
            continue
        refs = _get(msg, "media_refs")
        cid = str(_get(msg, "tool_call_id") or "")
        if not isinstance(refs, list) or not refs:
            refs = (tool_media or {}).get(cid) if cid else None
        if isinstance(refs, list) and refs and _TOOL_TOKEN_RE.search(content):
            keys = [image_key(_get(ref, "path")) if isinstance(ref, dict) else "" for ref in refs]
            pieces = _TOOL_TOKEN_RE.split(content)
            if len(pieces) < 2:
                continue
            rebuilt = [pieces[0]]
            used = 0
            row_seen = set()
            chosen = []
            for piece in pieces[1:]:
                key = keys[used] if used < len(keys) else ""
                used += 1
                label = ""
                if key:
                    label = label_of.get(key) or ""
                    if not label:
                        max_num += 1
                        label = "〔图 #%d〕" % max_num
                        label_of[key] = label
                    elif key in row_seen:
                        hit = _LABEL_TEXT_RE.fullmatch(label)
                        if hit and label.startswith("〔图 "):
                            label = "〔同图 #%s〕" % hit.group(1)
                    row_seen.add(key)
                chosen.append(label)
                rebuilt.append(label or IMAGE_PLACEHOLDER)
                rebuilt.append(piece)
            new_text = "".join(rebuilt)
            new_refs = []
            for idx, ref in enumerate(refs):
                if isinstance(ref, dict):
                    label = chosen[idx] if idx < len(chosen) else ""
                    if label:
                        new_refs.append(dict(ref, label=label, figure_label=label))
                    else:
                        new_refs.append(dict(ref))
                else:
                    new_refs.append(ref)
            if new_text != content or new_refs != list(refs):
                new_msg = _with_content(msg, new_text)
                if isinstance(new_msg, dict):
                    new_msg["media_refs"] = new_refs
                else:
                    try:
                        new_msg = new_msg.model_copy(update={"media_refs": new_refs})
                    except Exception:
                        pass
                out[i] = new_msg
            continue
        # v4.xx 旧轮次没记下 media_refs：只有前面 view_images 的调用参数明确指向
        # 某条连发消息时，才用那条消息最后 N 张图的编号回填「这组连发还有 N 张图」。
        labels = (fallback_labels or {}).get(cid) if cid else None
        if not labels or not content.startswith("这组连发还有 "):
            continue
        pieces = _TOOL_PLACEHOLDER_RE.split(content)
        count = len(pieces) - 1
        if count < 1 or len(labels) < count:
            continue
        use = list(labels[-count:])
        rebuilt = [pieces[0]]
        for k, piece in enumerate(pieces[1:]):
            rebuilt.append(use[k])
            rebuilt.append(piece)
        new_text = "".join(rebuilt)
        if new_text != content:
            out[i] = _with_content(msg, new_text)
    return out


_DISPLAY_MEDIA_TAG_RE = re.compile(r"\[(?:Image attached|图片)\](?:\r?\n)?")
_TOOL_PLACEHOLDER_RE = re.compile(r"\[(?:图片|Image attached)\]")


def _strip_display_media_tags(text: str) -> str:
    """去掉正文自己的图片占位；引用/转发/卡片段里的原样保留。"""
    s = str(text or "")
    if "[" not in s:
        return s
    spans = _protected_quote_spans(s)
    if not spans:
        return _DISPLAY_MEDIA_TAG_RE.sub("", s)
    pieces, pos = [], 0
    for start, end in spans:
        pieces.append(_DISPLAY_MEDIA_TAG_RE.sub("", s[pos:start]))
        pieces.append(s[start:end])
        pos = end
    pieces.append(_DISPLAY_MEDIA_TAG_RE.sub("", s[pos:]))
    return "".join(pieces)


def _request_image_orders(messages, digest_of) -> dict:
    """只取请求里能逐张核实的图片顺序。图号只在那一轮内用来找回同图。"""
    by_number, orders = {}, {}
    for msg in messages or []:
        parts = _get(msg, "content")
        if _get(msg, "role") != "user" or not isinstance(parts, list):
            continue
        order = []
        for i, part in enumerate(parts):
            if _part_type(part) != "text":
                continue
            label = str(_get(part, "text") or "").strip()
            match = _LABEL_TEXT_RE.fullmatch(label)
            if not match:
                continue
            number = match.group(1)
            if label.startswith("〔图 "):
                image = parts[i + 1] if i + 1 < len(parts) else None
                path = _get(image, "path") if _part_type(image) in IMAGE_TYPES else ""
                by_number[number] = digest_of(path)
            order.append(by_number.get(number, ""))
        if len(order) > 1 and all(order):
            mid = _mid_of_text(text_of_content(parts))
            if mid:
                orders[mid] = order if mid not in orders else None
    return orders


def _live_image_orders(log, sid, digest_of):
    """原文页反复刷新时只记最近一次的顺序，不保留快照正文或图片。"""
    sig = log.records_sig(sid)
    cached = getattr(log, "_display_image_orders", None)
    if cached and cached[:2] == (sid, sig):
        return cached[2]
    last = log.last_snapshot(sid) or {}
    orders = _request_image_orders(last.get("messages"), digest_of)
    log._display_image_orders = (sid, sig, orders)
    return orders


def _ordered_row_media(row, request_order=None, digest_of=None) -> list:
    """只重排本行已有的图；不从其他请求搬图、正文或编号。"""
    media = row.get("media") if isinstance(row, dict) else None
    media = [m for m in (media or []) if isinstance(m, dict) and m.get("path")]
    if request_order and len(request_order) == len(media):
        matched = {digest_of(m["path"]): m for m in media}
        if len(matched) == len(media) and set(matched) == set(request_order):
            return [matched[key] for key in request_order]
    display = row.get("display") if isinstance(row, dict) else None
    if not media or not isinstance(display, dict):
        return media
    mime_of = {str(m.get("path")): str(m.get("mime") or m.get("mime_type") or "")
               for m in media}
    for key in ("orig_media", "own_media"):
        cand = display.get(key)
        if not isinstance(cand, list) or len(cand) != len(media):
            continue
        ordered = []
        for item in cand:
            if not isinstance(item, dict) or not item.get("path"):
                break
            path = str(item.get("path"))
            ordered.append({"path": path,
                            "mime": str(item.get("mime") or mime_of.get(path) or "")})
        if len(ordered) == len(media):
            return ordered
    return media


def _display_media_parts(text: str, ordered_media) -> list:
    """把「字符串正文 + media 列表」展开成与请求同形的部件列表。"""
    parts = [{"type": "text", "text": _strip_display_media_tags(text)}]
    for item in ordered_media or []:
        path = str(item.get("path") or "")
        if not path:
            continue
        parts.append({"type": "kira_image_ref", "path": path,
                      "mime_type": str(item.get("mime") or item.get("mime_type") or "")})
    return parts if len(parts) > 1 else []


def _fill_missing_display_images(parts, row, digest_of, seen):
    """只给孤立的非重复图号补图；已配对、无图或数量不符时不猜。"""
    missing = {}
    for i, part in enumerate(parts):
        if _part_type(part) != "text":
            continue
        label = str(_get(part, "text") or "").strip()
        match = _LABEL_TEXT_RE.fullmatch(label)
        if not match or not label.startswith("〔图 "):
            continue
        if i + 1 == len(parts) or _part_type(parts[i + 1]) not in IMAGE_TYPES:
            missing[i] = int(match.group(1))
    if not missing:
        return parts

    # 快照与展示缓存可能用不同路径指向同一张图。
    present = {digest_of(path) or path for p in parts if _part_type(p) in IMAGE_TYPES
               if (path := _get(p, "path"))}
    available = {}
    for ref in _ordered_row_media(row):
        key = digest_of(ref["path"]) or ref["path"]
        if key not in present:
            available.setdefault(key, ref)
    if len(available) != len(missing):
        return parts

    result = []
    refs = iter(available.values())
    for i, part in enumerate(parts):
        result.append(part)
        if i in missing:
            ref = next(refs)
            result.append({"type": "kira_image_ref", "path": ref["path"],
                           "mime_type": ref.get("mime") or ref.get("mime_type") or ""})
            key = digest_of(ref["path"])
            if key:
                seen.setdefault(key, missing[i])
    return result


def project_display_rows(items, *, request_log=None, sid="", window=None):
    """实时窗/快照原文模式共用：给每条消息算一份「请求里会看到的样子」。

    只读、只影响页面显示，不改窗口状态与请求：按请求的编号口径给用户图片编号
    （接着前文最大号，同图同号；已带编号的快照沿用原编号），正文去掉本条的
    图片占位（[Image attached] / [图片]），工具消息的图片占位换成同一套编号。
    字符串正文＋media 列表的行与列表行按同一顺序编号，实时窗与快照结果一致。
    改到的行挂上 raw_original（有图时保留编号文字＋图片部件，前端按与快照相同
    的 rawParts 渲染；纯文本行仍是字符串），没改到的原样返回。
    """
    rows = list(items or [])
    if not rows:
        return rows
    if window is not None and request_log is not None and sid:
        from .record_view import live_rows
        try:
            actual = live_rows(rows, request_log, sid, window)
            if actual is not None:
                return actual
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            logger.debug("[multi-decision] 缺少可核对的请求原文", exc_info=True)
    return _project_display_numbered(rows, request_log=request_log, sid=sid,
                                     stickers=window is not None, window=window)


def _live_display_limits(window, sid):
    """实时窗实时编号要跟请求一致的限图/连发口径（history_images / 连发 caps）。

    读不到（假窗口、旧调用）就返回 (None, {})：不设限，按原行为。
    """
    if window is None:
        return None, {}
    try:
        keep = window._int_eff("history_images", sid, 128)
    except Exception:
        keep = None
    caps = {}
    try:
        state = (getattr(window, "_states", {}) or {}).get(sid)
        pending = list(getattr(state, "pending", []) or []) if state is not None else []
        planner = getattr(window, "_pending_burst_plans", None)
        if pending and callable(planner):
            for plan in planner(sid, pending) or []:
                for _mid, _cap in (plan.get("caps") or {}).items():
                    try:
                        caps[str(_mid)] = int(_cap)
                    except (TypeError, ValueError):
                        continue
        stored = (getattr(window, "_burst_plans", None) or {}).get(sid) or {}
        for _mid, _info in stored.items():
            if isinstance(_info, dict) and _info.get("cap") is not None:
                caps.setdefault(str(_mid), int(_info.get("cap") or 0))
    except Exception:
        logger.debug("[multi-decision] 实时窗限图口径读取失败（按不限）", exc_info=True)
        caps = {}
    if keep == 0:
        caps = {}
    return keep, caps


def _project_display_numbered(rows, *, request_log=None, sid="", stickers=False,
                              window=None):
    """按当前行原文实时编号。stickers=True 时表情图单独编号 [表情 #N]。

    给了 window（实时窗）就按请求同一套口径限图：history_images 名额、连发 caps。
    """
    root = _data_root()
    digest_memo = {}

    def digest_of(path):
        rel = str(path or "")
        if not rel:
            return ""
        if rel in digest_memo:
            return digest_memo[rel]
        digest = ""
        if root is not None:
            try:
                digest = _src_digest(root / rel) or ""
            except Exception:
                digest = ""
        digest_memo[rel] = digest
        return digest

    orders = {}
    if request_log is not None and sid and any(
        isinstance(r, dict) and r.get("role") == "user" and isinstance(r.get("raw"), str)
        and isinstance(r.get("media"), list) and len(r.get("media") or []) > 1 for r in rows
    ):
        # 目录扫描顺序未必是请求顺序；读取失败也不能让整个实时窗打不开。
        try:
            orders = _live_image_orders(request_log, sid, digest_of)
        except (OSError, ValueError, TypeError, AttributeError):
            logger.debug("[multi-decision] 实时窗缺少可核对的多图顺序", exc_info=True)
    next_num = 0
    next_sticker = 0
    sent = 0
    seen = {}
    seen_any = {}
    labels_by_mid = {}
    tc_message_by_cid = {}
    msgs = []
    live_keep = None
    live_caps = None
    if stickers and window is not None:
        live_keep, live_caps = _live_display_limits(window, sid)
        if live_keep == 0:
            # 与回复口径一致：history_images=0 时请求不编号、不附图。
            return list(rows)
        if not live_caps:
            live_caps = None
    for row in rows:
        if not isinstance(row, dict):
            msgs.append({"role": "", "content": row})
            continue
        role = str(row.get("role") or "").strip().lower()
        if not role and ("sender" in row or "mark" in row or "media_refs" in row):
            # 待发条目没有 role：按 mark 认 bot，其余是 user，跟真正进请求时一致。
            role = "assistant" if str(row.get("mark") or "") == "bot" else "user"
        raw = row.get("raw")
        content = raw
        if isinstance(raw, list):
            content = [dict(p) if isinstance(p, dict) else p for p in raw]
        elif isinstance(raw, str) and role == "user":
            media_row = row
            if not isinstance(row.get("media"), list):
                # 待发没有 media 列表：用它的 media_refs 原始路径（与窗口 raw 同源，
                # 摘要才认得同一张图）；display.orig_media 是展示缓存路径，不拿来编号。
                media_row = dict(row, media=[dict(r) for r in (row.get("media_refs") or [])
                                             if isinstance(r, dict)], display={})
            ordered_media = _ordered_row_media(media_row, orders.get(_mid_of_text(raw)), digest_of)
            if ordered_media:
                parts = _display_media_parts(raw, ordered_media)
                if parts:
                    content = parts
        if role == "user" and isinstance(content, list):
            has_img = any(isinstance(p, dict) and _part_type(p) in IMAGE_TYPES
                          for p in content)
            has_label = any(
                isinstance(p, dict) and _part_type(p) == "text"
                and (_LABEL_TEXT_RE.fullmatch(str(p.get("text") or "").strip())
                     or (stickers and _STICKER_LABEL_RE.fullmatch(
                         str(p.get("text") or "").strip())))
                for p in content)
            if has_img or has_label:
                new_parts = []
                pending_label = ""
                row_cap = None
                if live_caps:
                    row_cap = live_caps.get(_mid_of_text(text_of_content(content)))
                img_idx = 0
                for part in content:
                    if not isinstance(part, dict):
                        new_parts.append(part)
                        continue
                    typ = _part_type(part)
                    if typ == "text":
                        txt = str(part.get("text") or "")
                        cleaned = _strip_display_media_tags(txt)
                        if cleaned != txt:
                            part = dict(part, text=cleaned)
                        stripped = cleaned.strip()
                        pending_label = ""
                        if _LABEL_TEXT_RE.fullmatch(stripped):
                            pending_label = stripped
                            hit = re.search(r"#(\d+)", pending_label)
                            if hit and int(hit.group(1)) > next_num:
                                next_num = int(hit.group(1))
                        elif stickers and _STICKER_LABEL_RE.fullmatch(stripped):
                            pending_label = stripped
                            hit = re.search(r"#(\d+)", pending_label)
                            if hit and int(hit.group(1)) > next_sticker:
                                next_sticker = int(hit.group(1))
                        new_parts.append(part)
                        continue
                    if typ in IMAGE_TYPES:
                        key = digest_of(_get(part, "path"))
                        if pending_label:
                            label = pending_label
                            pending_label = ""
                            sticker = bool(stickers and _STICKER_LABEL_RE.fullmatch(label))
                            hit = re.search(r"#(\d+)", label)
                            if hit:
                                num = int(hit.group(1))
                                if key:
                                    seen_any[key] = (num, sticker)
                                    if not sticker:
                                        seen[key] = num
                                if sticker:
                                    if num > next_sticker:
                                        next_sticker = num
                                elif num > next_num:
                                    next_num = num
                            new_parts.append(part)
                            continue
                        if row_cap is not None and img_idx >= row_cap:
                            # 连发折叠的 cap：这条的图本轮不挂，按请求口径写未附说明。
                            # cap 在请求里先于编号生效（连重复图也被 cap 掉），所以先判它。
                            new_parts.append({"type": "text", "text": "〔图片本轮未附上〕"})
                            img_idx += 1
                            continue
                        img_idx += 1
                        hit = seen_any.get(key) if key else None
                        if hit:
                            # 同图/同表情照旧回指同号；不再先摘 [表情] 占位
                            # （请求里重复表情是 [表情] + [同表情 #N]）。
                            num, was_sticker = hit
                            new_parts.append({"type": "text",
                                              "text": ("[同表情 #%d]" if was_sticker
                                                       else "〔同图 #%d〕") % num})
                            continue
                        if live_keep is not None and live_keep >= 0 and sent >= live_keep:
                            # 与 _number_model_images 同口径：超 history_images 名额写超出上限。
                            new_parts.append({"type": "text",
                                              "text": "〔图片超出上限，本轮未附图〕"})
                            continue
                        sticker = False
                        if stickers and new_parts:
                            last = new_parts[-1]
                            if isinstance(last, dict) and _part_type(last) == "text":
                                ltxt = str(last.get("text") or "")
                                sm = _STICKER_TAIL_RE.search(ltxt)
                                if sm:
                                    trimmed = ltxt[:sm.start()].rstrip()
                                    if trimmed:
                                        new_parts[-1] = dict(last, text=trimmed)
                                    else:
                                        new_parts.pop()
                                    sticker = True
                        if sticker:
                            next_sticker += 1
                            num = next_sticker
                        else:
                            next_num += 1
                            num = next_num
                        sent += 1
                        if key:
                            seen_any[key] = (num, sticker)
                            if not sticker:
                                seen[key] = num
                        new_parts.append({"type": "text",
                                          "text": "[表情 #%d]" % num if sticker
                                          else "〔图 #%d〕" % num})
                        new_parts.append(part)
                        continue
                    pending_label = ""
                    new_parts.append(part)
                content = _fill_missing_display_images(new_parts, row, digest_of, seen)
                for _k, _v in seen.items():
                    if _k not in seen_any:
                        seen_any[_k] = (_v, False)
                row_labels = []
                for p in content:
                    if isinstance(p, dict) and _part_type(p) == "text":
                        txt = str(p.get("text") or "").strip()
                        if _LABEL_TEXT_RE.fullmatch(txt):
                            row_labels.append(txt)
                if row_labels:
                    joined = "".join(str(p.get("text") or "") for p in new_parts
                                     if isinstance(p, dict) and _part_type(p) == "text")
                    mt = re.search(r"\[message_id:\s*([^\]]+)\]", joined)
                    if mt:
                        labels_by_mid.setdefault(mt.group(1).strip(), row_labels)
        elif isinstance(content, str):
            for hit in _LABEL_TEXT_RE.finditer(content):
                num = int(re.search(r"#(\d+)", hit.group(0)).group(1))
                if num > next_num:
                    next_num = num
            if stickers:
                for hit in _STICKER_LABEL_RE.finditer(content):
                    num = int(re.search(r"#(\d+)", hit.group(0)).group(1))
                    if num > next_sticker:
                        next_sticker = num
        if role == "assistant":
            tcs = row.get("tc")
            if isinstance(tcs, list):
                for call in tcs:
                    if not isinstance(call, dict):
                        continue
                    if str(call.get("name") or "") != "view_images":
                        continue
                    args = call.get("args")
                    mid = ""
                    if isinstance(args, str):
                        try:
                            parsed = json.loads(args)
                        except Exception:
                            parsed = None
                        if isinstance(parsed, dict):
                            mid = str(parsed.get("message_id") or "")
                    elif isinstance(args, dict):
                        mid = str(args.get("message_id") or "")
                    cid = str(call.get("id") or "")
                    if cid and mid:
                        tc_message_by_cid[cid] = mid
        msgs.append({"role": role, "content": content,
                     "media_refs": row.get("media_refs"),
                     "tool_call_id": row.get("tool_call_id")})
    fallback_labels = {cid: labels_by_mid[mid] for cid, mid in tc_message_by_cid.items()
                       if mid in labels_by_mid}
    msgs = _label_tool_image_placeholders(msgs, None, None, digest_of, fallback_labels)
    out = []
    for row, num in zip(rows, msgs):
        if not isinstance(row, dict):
            out.append(row)
            continue
        content = _get(num, "content")
        if content == row.get("raw"):
            out.append(row)
            continue
        new_row = dict(row)
        new_row["raw_original"] = content if isinstance(content, list) else str(content or "")
        out.append(new_row)
    return out


def strip_assistant_images(messages) -> List[Any]:
    """assistant 消息里的图一律换成「[图片]」（用户 m20823）。

    上游明确拒收 assistant 里的图：DeepSeek 直接回
    BadRequestError: 400 - Image in assistant message is not supported，
    整轮回复就这么挂了。插件把异步工具（nai 出图）的回调并成一条 assistant
    入窗（用户 m20315），图也跟着进去了，下一轮请求就带着它发出去。

    模型自己画过什么它知道，正文里也有「第 1 张画好了」；这里只改发出去的那
    一份，窗口本体不动，实时窗 / 上下文页照样看得到原图。
    """
    out = list(messages or [])
    for i, msg in enumerate(out):
        if str(_get(msg, "role") or "").strip().lower() != "assistant":
            continue
        content = _get(msg, "content")
        if not _has_image(content):
            continue
        out[i] = _replace_images(msg)
    return out


#: 历史行里能看出「这儿有图」的占位（框架与插件两套写法都认）
_PIC_TEXT_RE = re.compile(r"\[(?:图片|表情|Image attached|image|Image)\]", re.I)


#: 历史图的「发出去那一份」（v4.45，用户 m22454）
#:
#: 目标：模型看得懂，别再为一张 4.8 MB 的动图付钱。
#: - 动图：等距抽最多 9 帧，拼成九宫格，后面跟一句说明；
#: - 静态大图：压到最长边 1280；压完反而更大就保留原图（已经压过的 JPEG 常见）；
#: - 小于 1 MB 的静态图一律不动，原样发最清楚。
#: - 例外：像素数超过 600 万的图（手机长截图那种）不管多大都要缩——上游按像素数
#:   拒收，1600 万像素的图会让整轮回复失败（用户 m13535）；单边超过 8192 也一样
#:   拒收（用户 m10848），所以这两条都要过。
#:
#: 文件名 = sha1(源文件内容) + 参数，同一个源永远算出同一个名字，字节也完全一样，
#: 所以前缀缓存不会因为「每轮重算」而断。文件写在 session_media/derived 下——框架的
#: resolve_media_references 只认 session_media 里的真实文件，plugin_data 下会被当成
#: 「图片没了」换成 [image unavailable]（探针实测，见 changelog）。
_DERIVE_DIR = "session_media/derived"
#: 用户 m30656：拼图抽几帧也能在设置页选（9 / 16 / 25），这里只是默认值；
#: 硬上限 36 是配置写坏时兜底用的，界面上选不到。
_DERIVE_MAX_FRAMES = 9
_DERIVE_FRAMES_MAX = 36
#: 用户 m13967：拼图帧数多一个「自动」档（0 = 自动）。自动档先逐帧去重，
#: 再按剩下的关键帧数决定拼几格，不再固定抽 9 / 16 / 25 帧。
_DERIVE_AUTO_FRAMES = 0
#: 自动档最多拼 25 格（5×5）；关键帧再多就在关键帧序列上等距丢掉一部分。
_DERIVE_AUTO_MAX = 25
#: 去重指纹：每帧缩成 64×64 灰度再比，够看出「动没动」，又不至于被噪点骗。
_DERIVE_KEY_SIDE = 64
#: 单像素差 ≥ 12 才算变了，GIF 调色板抖动一般到不了这个数。
_DERIVE_KEY_PIX = 12
#: 变了的像素占比 ≥ 0.4% 才算新关键帧：眨眼、挥手这种小动作也留得住。
_DERIVE_KEY_RATIO = 0.004
#: 用户 m14811：循环动画的收尾帧常常就是首帧，再占一格纯属浪费。收尾处跟首帧比，
#: 变了的像素不到 0.8% 就当「回到起点」，这一帧不占格；动画中间回到起点的帧照旧保留。
_DERIVE_LOOP_RATIO = 0.008
#: 用户 m05879：动作幅度很小的动图，逐帧去重后还是每帧都「变了」，九格拼出来却像同一张。
#: 拼图前按挑出来的帧互相之间的平均差再看一遍：低于这个值（0-255）就只留首、中、尾三格。
_DERIVE_GRID_MIN_DIV = 15.0
#: 用户 m28912：光按「变化量」取前 K 会让片尾定格帧、快速推镜段各连出好几张几乎一样的帧。
#: 选帧时要求每个新帧跟已选帧的指纹平均差 ≥ 这个值（0-255）；档位挑不出就回填、再不行逐步放宽。
_DERIVE_PICK_MIN_DIST = 10.0
#: 用户 m31018：固定 10.0 在不同画风的动图上不成立——低对比的图里同一个姿势也能过闸。
#: 距离闸门改取「这一组关键帧两两距离中位数 × 0.35」，跟着图本身的可分辨度走。
_DERIVE_PICK_SCALE = 0.35
#: 用户 m31018：档内先比跟已选帧拉得多开，差得不多（这比例以内）时才比清晰度。
_DERIVE_PICK_NEAR = 0.9
#: 用户 m08564：循环动图整段是同一个动作重复好几遍，按时间铺满会把同一段动作拼三遍。
#: 自相关找到周期后只在一个周期里挑；lag 至少 8 帧，平均差要低于两两中位数的 0.55，
#: 2 倍 lag 上也要低于 0.7，才算真周期。
_DERIVE_CYCLE_MIN = 8
_DERIVE_CYCLE_RATIO = 0.55
_DERIVE_CYCLE_MULT = 0.7
#: 用户 m10267：单帧边长、JPEG 质量暴露到设置页「动图设置」，下面这几个常量只是默认值，
#: 实际取值走 gif_tile / gif_quality / gif_frames。
#: 用户 m30982：首帧边长（1280）撤掉——只读首帧那一档也按单帧边长缩，大动图本来就不多。
_DERIVE_TILE = 256
_DERIVE_GAP = 6
_DERIVE_GRID_Q = 90
#: 用户 m09722：拼图每格下方留 16px 帧号带，13px 粗体数字居中。A/B 实测模型能照着帧号
#: 准确描述动作，图片 token 只多约 1.5%；带宽只加高度，_grid_tile 按 rows*(t+16) 反推。
_DERIVE_LABEL_H = 16
_DERIVE_LABEL_PX = 13
_DERIVE_STATIC_SIDE = 1280
#: 用户本轮：图片质量默认改 90（跟设置页「图片质量」默认 90 对齐）。
_DERIVE_STATIC_Q = 90
_DERIVE_STATIC_MIN = 1024 * 1024
#: 用户 m13535：上游按像素数拒收，600 万像素以内实测能过、800 万就 400。
#: 这一项在设置页是锁死的开关，只用来告诉用户有这个功能，所以不做配置读取。
_DERIVE_PIXEL_MAX = 6_000_000
#: 用户 m10848：上游单边超过 8192 就整张拒收（实测 8192 能过、9000 就 400）。
#: 586×10228 的长截图只有 599 万像素，过了像素闸却过不了这一关，一张图能让整轮
#: 回复失败、决策退回纯文字。留一点余量取 8000。
_DERIVE_EDGE_MAX = 8000
#: 用户 m20932：派生缓存总量硬上限 1500；群聊 / 私聊各自上限另算。
_DERIVE_KEEP_MAX = 1500
_DERIVE_SHA_CACHE: dict = {}
_DERIVE_MEMO: dict = {}
#: 自动档的去重结果按 (内容 sha1, 帧数) 缓存，同一张动图别每次请求都重扫一遍。
_DERIVE_KEYS_CACHE: dict = {}


def _gif_opts_of(opts) -> tuple:
    """把 (单帧边长, 质量, 帧数) 归一化，缺省或非法就用写死的默认值。

    用户 m10267：前两个值在设置页「动图设置」里能改，范围跟 ui_schema 的 min/max 对齐。
    用户 m30656：第三个是拼图抽几帧（9 / 16 / 25），复杂动图多抽几帧看得更清。
    用户 m13967：第三个还能填 0，表示「自动」——按动图内容去重后自己决定拼几格。
    用户 m30982：首帧边长撤掉，只读首帧那一档也按单帧边长缩。
    """
    tile, q, frames = _DERIVE_TILE, _DERIVE_GRID_Q, _DERIVE_MAX_FRAMES
    if opts:
        try:
            vals = list(opts)
            if len(vals) >= 2:
                tile = int(vals[0]) if vals[0] is not None else tile
                q = int(vals[1]) if vals[1] is not None else q
            if len(vals) >= 3 and vals[2] is not None:
                frames = int(vals[2])
        except Exception:
            tile, q, frames = _DERIVE_TILE, _DERIVE_GRID_Q, _DERIVE_MAX_FRAMES
    return (max(64, min(1024, tile)), max(1, min(100, q)),
            max(0, min(_DERIVE_FRAMES_MAX, frames)))


def _derive_root() -> Optional[Path]:
    root = _data_root()
    if root is None:
        return None
    return root / _DERIVE_DIR


def _src_digest(path: Path) -> str:
    """源文件内容 sha1，用来给衍生图起一个稳定的名字。"""
    try:
        st = path.stat()
    except OSError:
        return ""
    key = (str(path), int(st.st_size), int(st.st_mtime_ns))
    hit = _DERIVE_SHA_CACHE.get(key)
    if hit:
        return hit
    digest = ""
    try:
        h = hashlib.sha1()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        digest = h.hexdigest()
    except Exception:
        return ""
    if len(_DERIVE_SHA_CACHE) > 4096:
        _DERIVE_SHA_CACHE.clear()
    _DERIVE_SHA_CACHE[key] = digest
    return digest


def _frame_rgb(frame):
    """一帧统一成白底 RGB，带透明的表情不会变成黑块。"""
    from PIL import Image  # noqa: F401  （延迟导入，环境没装 PIL 时整块降级）

    rgba = frame.convert("RGBA")
    bg = Image.new("RGB", rgba.size, (255, 255, 255))
    bg.paste(rgba, mask=rgba.split()[-1])
    return bg


def _frame_sig(frame):
    """一帧的去重指纹：缩到 64×64 的 RGB（用户 m13967）。"""
    from PIL import Image

    side = _DERIVE_KEY_SIDE
    return frame.convert("RGB").resize((side, side), Image.BILINEAR)


def _sig_changed(prev, cur) -> int:
    """两张指纹里「明显变了」的像素个数。

    三个通道取最大差再数：只比亮度会漏掉「一样亮、颜色变了」的帧。
    """
    from PIL import ImageChops

    r, g, b = ImageChops.difference(prev, cur).split()
    hist = ImageChops.lighter(ImageChops.lighter(r, g), b).histogram()
    return int(sum(hist[_DERIVE_KEY_PIX:]))


def _key_frames_scored(im, frames: int) -> list:
    """逐帧去重，返回 [(关键帧下标, 这一帧比上一个关键帧变了多少像素)]（用户 m13967 / m14556）。

    每帧缩成 64×64，跟「上一个保留的关键帧」比：变了的像素不到 0.4% 就算
    同一张图停了几帧，并掉。只跟上一次保留的比，所以缓慢渐变的动画不会被整段吃掉，
    攒够变化照样会留一帧。比的是 RGB 三通道的最大差——只看灰度的话，「同亮度
    不同颜色」的帧会被当成没变（合成测试里 4 张图只认出 2 张）。
    变化量留着给 _pick_frames 排序：关键帧比目标多时先丢变化最小的。
    用户 m14811：循环动画的收尾帧常常就是首帧，扫完再把「跟首帧几乎一样」的收尾帧
    去掉，不重复占格；只在收尾处判断，动画中间回到起点的帧照旧保留。
    """
    side = _DERIVE_KEY_SIDE
    need = max(4, int(round(side * side * _DERIVE_KEY_RATIO)))
    loop_need = max(need, int(round(side * side * _DERIVE_LOOP_RATIO)))
    keys = []
    sigs = []
    prev = None
    for i in range(max(1, int(frames))):
        try:
            im.seek(i)
            cur = _frame_sig(im)
        except Exception:
            continue
        if prev is None:
            keys.append((i, side * side))
            sigs.append(cur)
            prev = cur
            continue
        try:
            changed = _sig_changed(prev, cur)
        except Exception:
            changed = side * side
        if changed >= need:
            keys.append((i, changed))
            sigs.append(cur)
            prev = cur
    # 用户 m14811：循环动画的收尾帧常常就是首帧，再占一格纯属浪费。只在收尾处判断，
    # 动画中间回到起点的帧（来回摆动）照旧保留。
    while len(keys) > 1:
        try:
            if _sig_changed(sigs[0], sigs[-1]) >= loop_need:
                break
        except Exception:
            break
        keys.pop()
        sigs.pop()
    if not keys:
        keys = [(0, side * side)]
    return keys




def _pick_scale(sigs) -> float:
    """这一组关键帧的「看得出不一样」距离刻度（用户 m31018）。

    固定 10.0 在不同画风的动图上不成立：低对比的图里同一个姿势也能过闸，高对比的
    图里稍微动一下就超标。改取两两距离中位数的三成五，跟着图本身的可分辨度走。
    中位数用 12 个均匀抽样点估，实测与全量中位数差在 0.3 以内（44：55.9 vs 55.6）。
    """
    med = _pick_median(sigs)
    if med <= 0:
        return _DERIVE_PICK_MIN_DIST
    return max(_DERIVE_PICK_MIN_DIST, _DERIVE_PICK_SCALE * med)


def _pick_median(sigs) -> float:
    """两两距离的中位数（12 个均匀抽样点估）；样本不够给 0。"""
    n = len(sigs or ())
    if n < 3:
        return 0.0
    step = (n - 1) / 11.0
    idx = sorted({int(round(i * step)) for i in range(12)})
    ds = []
    for a in range(len(idx)):
        for b in range(a + 1, len(idx)):
            try:
                ds.append(_sig_dist(sigs[idx[a]], sigs[idx[b]]))
            except Exception:
                continue
    if not ds:
        return 0.0
    ds.sort()
    return ds[len(ds) // 2]


def _pick_period(sigs) -> int:
    """循环动图的一个周期有多长（关键帧数）；看不出周期就返回 0。

    用户 m08564：62 帧的循环动图其实是同一个动作重复五遍，按时间铺满挑 12 帧，
    拼出来就是同一段动作拼三遍。这里对指纹做自相关：某个 lag 上「隔一个周期的
    两帧」平均差明显低于全图两两中位数，就认为找到了周期；再验一遍 2 倍 lag，
    免得把动作里对称的中间姿势当成周期。
    """
    n = len(sigs or ())
    if n < _DERIVE_CYCLE_MIN * 2 + 2:
        return 0
    med = _pick_median(sigs)
    if med <= 0:
        return 0
    best = None
    for lag in range(_DERIVE_CYCLE_MIN, n // 2 + 1):
        step = max(1, (n - lag) // 24)
        vals = [_sig_dist(sigs[i], sigs[i + lag]) for i in range(0, n - lag, step)]
        if not vals:
            continue
        mean = sum(vals) / len(vals)
        if best is None or mean < best[0]:
            best = (mean, lag)
    if best is None or best[0] >= med * _DERIVE_CYCLE_RATIO:
        return 0
    lag = best[1]
    if 2 * lag <= n - 1:
        step = max(1, (n - 2 * lag) // 24)
        vals = [_sig_dist(sigs[i], sigs[i + 2 * lag]) for i in range(0, n - 2 * lag, step)]
        if vals and sum(vals) / len(vals) >= med * _DERIVE_CYCLE_MULT:
            return 0
    return lag

def _pick_capacity(sigs, thresh: float) -> int:
    """这组关键帧最多能挑出几张互不重复的（贪心最远点，门槛同收缩轮）。

    用户 m08344：25 档先铺满再收缩，收缩结果会跟 16 档对不上（25 反而更少）；
    先算容量、目标超过容量就按容量拼，三档的格子数才单调。
    """
    n = len(sigs or ())
    if n <= 2:
        return n
    floor = thresh * _DERIVE_PICK_NEAR
    chosen = [0]
    dmin = [_sig_dist(sigs[j], sigs[0]) for j in range(n)]
    dmin[0] = -1.0
    while True:
        best = max(range(n), key=lambda j: dmin[j])
        if dmin[best] < floor:
            break
        chosen.append(best)
        for j in range(n):
            if dmin[j] < 0:
                continue
            d = _sig_dist(sigs[j], sigs[best])
            if d < dmin[j]:
                dmin[j] = d
        dmin[best] = -1.0
    return len(chosen)

def _pick_frames(keys, target: int, sigs=None, sharp=None) -> list:
    """从关键帧里挑要拼的帧（用户 m13967 / m14556 / m28912 / m31018）。

    keys 是 [(下标, 变化量)]，按时间排好；sigs 是每个关键帧的 64×64 指纹（可缺省）。
    关键帧比目标多时按时间等分档，每档只挑一帧，且要跟已选帧拉开 _pick_scale(sigs)
    的指纹距离——「变化大」不等于「看着不一样」，光按变化量取前 K 会让快速推镜段连出
    好几张同主体近景，也会把片尾定格帧整串收进来（用户 m28912）。
    用户 m31018：档内改成「先看拉得多开，再谈清不清楚」——取档内指纹距离最大的候选，
    差得不多（10% 以内）时才挑拉普拉斯方差高的。原来一律清晰度优先，拳头糊在镜头上的
    冲击帧反而被当成废帧筛掉（44.gif 第 30 帧清晰度只有 27，是全片最模糊的一帧）。
    档位挑不出合格帧就按最大时间空隙回填，回填仍不够再逐步放宽距离。
    挑完还有看着一样的格子就少给一格：少一格比重复一格强（用户 m31018）。
    没给指纹时退回老办法（按变化量从大到小留），保持行为可预期。
    关键帧比目标少：用实际数量（遗弃），格子跟着变少。
    """
    keys = list(keys or [])
    if not keys:
        return [0]
    n = len(keys)
    target = max(1, int(target))
    if n <= target:
        return [i for i, _ in keys]
    if target == 1:
        return [keys[0][0]]
    if target == 2:
        return [keys[0][0], keys[-1][0]]
    if not sigs or len(sigs) != n or any(s is None for s in sigs):
        mid = sorted(keys[1:-1], key=lambda kv: (-kv[1], kv[0]))[:target - 2]
        picked = sorted([keys[0]] + mid + [keys[-1]], key=lambda kv: kv[0])
        return [i for i, _ in picked]
    # 首尾固定，其余按目标时刻分档；dmin 记每个候选到已选帧的最小指纹距离。
    thresh = _pick_scale(sigs)
    # 循环动图（用户 m08344）：末帧跟首帧几乎一样，两帧都钉死等于拼图里必有一对重复。
    # 这种图把收尾那几帧让出来，按「一圈」挑，收尾帧不再单独占格。
    while n >= 4 and _sig_dist(sigs[0], sigs[n - 1]) < thresh * _DERIVE_PICK_NEAR:
        keys = keys[:-1]
        sigs = sigs[:-1]
        if sharp:
            sharp = sharp[:-1]
        n -= 1
    # 用户 m08564：循环动图整段是同一个动作重复好几遍，只在一个周期里挑，
    # 否则按时间铺满会把同一段动作拼三遍（62 帧的图挑 12 帧，正好三圈）。
    period = _pick_period(sigs)
    if period and period < n:
        keys = keys[:period]
        sigs = sigs[:period]
        if sharp:
            sharp = sharp[:period]
        n = period
        thresh = _pick_scale(sigs)
    if n <= target:
        return [i for i, _ in keys]
    base = thresh
    # 目标超过这张图能挑出的不重复帧数就按容量拼（用户 m08344）。
    target = max(1, min(target, _pick_capacity(sigs, base)))
    if target == 1:
        return [keys[0][0]]
    if target == 2:
        return [keys[0][0], keys[-1][0]]
    chosen = [0, n - 1]
    dmin = [0.0] * n
    for j in range(1, n - 1):
        dmin[j] = min(_sig_dist(sigs[j], sigs[0]), _sig_dist(sigs[j], sigs[n - 1]))

    def take(k) -> None:
        chosen.append(k)
        for j in range(1, n - 1):
            if j == k or j in chosen:
                continue
            d = _sig_dist(sigs[j], sigs[k])
            if d < dmin[j]:
                dmin[j] = d

    step = (n - 1) / float(target - 1)
    # 档位就是相邻目标时刻的中点围出来的区间，不会越档。
    have_sharp = bool(sharp) and len(sharp) == n and all(v is not None for v in sharp)
    cores = [_sig_core(s) for s in sigs] if have_sharp else None

    def pick_in(lo, hi, want_t, floor):
        """档内选帧：先比跟已选帧拉得多开，差得不多时才比清晰度。"""
        cands = [k for k in range(lo, hi + 1) if k not in chosen]
        if not cands:
            return None
        best = max(dmin[k] for k in cands)
        if best < floor:
            return None
        near = [k for k in cands if dmin[k] >= max(floor, best * _DERIVE_PICK_NEAR)]
        if have_sharp:
            near.sort(key=lambda k: (-sharp[k], abs(k - want_t)))
        else:
            near.sort(key=lambda k: (abs(k - want_t), -dmin[k]))
        # 中心区域太像的候选只当兜底：先保证不重复，再谈清晰度。
        fallback = None
        for k in near:
            if cores is not None and min(_core_dist(cores[k], cores[j]) for j in chosen) < _DERIVE_GRID_MIN_DIV:
                if fallback is None:
                    fallback = k
                continue
            return k
        return fallback if fallback is not None else near[0]

    for slot in range(1, target - 1):
        want_t = slot * step
        if have_sharp:
            lo = max(1, int(math.floor(want_t - step / 2.0)))
            hi = min(n - 2, int(math.ceil(want_t + step / 2.0)))
        else:
            lo, hi = 1, n - 2
        if lo > hi:
            lo, hi = max(1, int(round(want_t))), min(n - 2, int(round(want_t)))
        pick = pick_in(lo, hi, want_t, thresh)
        if pick is not None:
            take(pick)
    # 档位没铺满（该段全是同一张画面）：在最大时间空隙里回填，仍不够就放宽距离。
    while len(chosen) < target:
        chosen.sort()
        gaps = [(b - a, a, b) for a, b in zip(chosen, chosen[1:]) if b - a > 1]
        if not gaps:
            break
        gaps.sort(reverse=True)
        placed = False
        for _, a, b in gaps:
            pick = pick_in(a + 1, b - 1, (a + b) // 2, thresh)
            if pick is not None:
                take(pick)
                placed = True
                break
        if not placed:
            thresh *= 0.8
            if thresh < 2.0:
                break
    # 用户 m31018：整组里还剩看着一样的格子，就少给一格——少一格比重复一格强。
    chosen.sort()
    while len(chosen) > 4:
        pair = {}
        for i in range(len(chosen)):
            for j in range(i + 1, len(chosen)):
                pair[(chosen[i], chosen[j])] = _sig_dist(sigs[chosen[i]], sigs[chosen[j]])
        cur_min = min(pair.values())
        if cur_min >= base * _DERIVE_PICK_NEAR:
            break
        drop = None
        best_min = cur_min
        for c in chosen[1:-1]:
            rest = [x for x in chosen if x != c]
            mm = min(pair[(rest[i], rest[j])] for i in range(len(rest)) for j in range(i + 1, len(rest)))
            if mm > best_min + 1e-9:
                best_min = mm
                drop = c
        if drop is None:
            break
        chosen.remove(drop)
    return [keys[k][0] for k in chosen]


def _frame_sigs(im, idxs) -> list:
    """取一组帧的 64×64 指纹；读不出来的位置给 None（调用方会退回老办法）。"""
    out = []
    for i in idxs:
        try:
            im.seek(int(i))
            out.append(_frame_sig(im))
        except Exception:
            out.append(None)
    return out

def _frame_sharp(im, idxs) -> list:
    """一组帧的清晰度：缩到 96×96 灰度后算 3×3 拉普拉斯方差，越大越清楚。

    同样能过距离闸门的两帧，运动模糊的那张拼进格子就是一团糊；只在档内时间窗里
    按清晰度排，不会为了清楚把帧拉到别的时段（用户 m30453）。读不出来的位置给
    None，调用方退回按时间就近挑。
    """
    from PIL import Image, ImageFilter, ImageStat

    kernel = ImageFilter.Kernel((3, 3), [0, -1, 0, -1, 4, -1, 0, -1, 0], scale=1)
    out = []
    for i in idxs:
        try:
            im.seek(int(i))
            g = im.convert("L").resize((96, 96), Image.BILINEAR)
            # 卷积在画布边缘会拿 0 当邻域，边框一圈假边缘必须裁掉，否则纯色图也有方差。
            lap = g.filter(kernel).crop((4, 4, 92, 92))
            out.append(float(ImageStat.Stat(lap).var[0]))
        except Exception:
            out.append(None)
    return out


def _grid_idxs(im, frames: int, want: int) -> list:
    """预览与真实出图共用的选帧（用户 m28912）：先去重成关键帧，再按时间分档挑。"""
    keys = _key_frames_scored(im, frames)
    kidx = [i for i, _ in keys]
    return _pick_frames(keys, want, _frame_sigs(im, kidx), _frame_sharp(im, kidx))


def _grid_counts(im, frames: int, wants=(9, 16, 25)) -> dict:
    """三档各能拼出多少格（用户 m08564：预览页据此隐藏跟上一档一样的格子）。

    跟 _grid_idxs 走同一套选帧，只是把三档一次算完，省得前端发三次请求。
    """
    keys = _key_frames_scored(im, frames)
    kidx = [i for i, _ in keys]
    sigs = _frame_sigs(im, kidx)
    sharp = _frame_sharp(im, kidx)
    return {int(w): len(_pick_frames(keys, int(w), sigs, sharp)) for w in wants}


def _sig_dist(a, b) -> float:
    """两张指纹的平均差（0-255）。比「变了多少像素」更看重变化幅度。"""
    from PIL import ImageChops

    total = 0
    for ch in ImageChops.difference(a, b).split():
        hist = ch.histogram()
        total += sum(k * hist[k] for k in range(256))
    side = _DERIVE_KEY_SIDE
    return total / float(3 * side * side)


def _sig_core(sig):
    """指纹中间 32×32 那块：去掉画面边缘的背景，比整图更接近「主体本身」。"""
    return sig.crop((16, 16, 48, 48))


def _core_dist(a, b) -> float:
    """两张中心指纹的平均差（0-255）。拼图里「看着一样」多半是主体区域几乎没变。"""
    from PIL import ImageChops

    total = 0
    for ch in ImageChops.difference(a, b).split():
        hist = ch.histogram()
        total += sum(k * hist[k] for k in range(256))
    return total / float(3 * 32 * 32)


def _thin_similar(im, idxs) -> list:
    """拼图前再看一眼：挑出来的帧彼此几乎一样，就只留首、中、尾三格。

    逐帧去重是「跟上一次保留的帧比」，慢速漂移的动图每帧都能算新关键帧；可拼到
    一张图上，九格看着一个样。这里按挑出来的帧互相之间的平均差再收一遍，格子数
    跟着变少——_pick_frames 本来就允许实际数量少于目标（用户 m05879 / m14811）。
    """
    idxs = list(idxs or [])
    if len(idxs) <= 3:
        return idxs
    try:
        sigs = []
        for i in idxs:
            im.seek(int(i))
            sigs.append(_frame_sig(im))
        total = 0.0
        pairs = 0
        for a in range(len(sigs)):
            for b in range(a + 1, len(sigs)):
                total += _sig_dist(sigs[a], sigs[b])
                pairs += 1
        if not pairs or total / pairs >= _DERIVE_GRID_MIN_DIV:
            return idxs
    except Exception:
        return idxs
    keep = []
    for i in (idxs[0], idxs[len(idxs) // 2], idxs[-1]):
        if i not in keep:
            keep.append(i)
    return keep




def _grid_cols(k: int) -> int:
    """k 帧排几列：尽量方（ceil(sqrt(k))）。k ≤ 9 时跟原来的 1 / 2 / 3 完全一致。"""
    if k <= 1:
        return 1
    return int(math.ceil(math.sqrt(k)))


def _grid_tile(k: int, tile: int) -> int:
    """拼图整体不能超过上游的像素 / 单边闸，超了就把单帧边长收小。

    用户 m30656：帧数一多拼图就大，25 帧配 512 时是 2596×2596 = 674 万像素，
    超过 _DERIVE_PIXEL_MAX 会让整轮请求 400，所以这里按几何关系反推一个能过的边长。
    每行下面还要留 _DERIVE_LABEL_H 的帧号带，高度按 rows*(t + 帧号带) 算。
    """
    cols = _grid_cols(k)
    rows = int(math.ceil(k / float(cols)))
    gap = _DERIVE_GAP
    t = max(64, int(tile))
    edge_cap = (_DERIVE_EDGE_MAX - (cols + 1) * gap) // cols
    if edge_cap > 0:
        t = min(t, edge_cap)
    while t > 64:
        w = cols * t + (cols + 1) * gap
        h = rows * (t + _DERIVE_LABEL_H) + (rows + 1) * gap
        if w * h <= _DERIVE_PIXEL_MAX:
            break
        t -= 1
    return max(64, t)


#: 帧号字体按字号缓存，连续拼多张图时不用反复读字体文件。
_GRID_FONT_CACHE: dict = {}


def _grid_label_font():
    """帧号字体：Windows 用 arialbd，缺失就退 PIL 默认字；拿不到就不画，绝不让拼图失败。"""
    font = _GRID_FONT_CACHE.get(_DERIVE_LABEL_PX)
    if font is not None:
        return font
    try:
        from PIL import ImageFont

        for path in ("C:/Windows/Fonts/arialbd.ttf",
                     "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
            if os.path.exists(path):
                font = ImageFont.truetype(path, _DERIVE_LABEL_PX)
                break
        if font is None:
            font = ImageFont.load_default()
    except Exception:
        font = None
    _GRID_FONT_CACHE[_DERIVE_LABEL_PX] = font
    return font


def _grid_jpeg(im, frames: int, tile: int = _DERIVE_TILE, quality: int = _DERIVE_GRID_Q,
               want: int = _DERIVE_MAX_FRAMES, idxs=None) -> tuple:
    """等距抽帧拼成一张图，返回 (jpeg 字节, 列, 行, 实际帧数)。

    tile / quality / want 由设置页「动图设置」给（用户 m10267 / m30656），默认 256 / 88 / 9。
    idxs 是自动档挑好的关键帧下标（用户 m13967），给了就直接用，不再等距抽。
    """
    from PIL import Image, ImageDraw

    if idxs:
        idxs = [max(0, min(int(frames) - 1, int(i))) for i in idxs]
        k = max(1, len(idxs))
    else:
        k = max(1, min(int(want or _DERIVE_MAX_FRAMES), frames))
        if k == 1:
            idxs = [0]
        else:
            idxs = [int(round(i * (frames - 1) / (k - 1))) for i in range(k)]
    tile = _grid_tile(k, tile)
    tiles = []
    for i in idxs:
        im.seek(int(i))
        bg = _frame_rgb(im.copy())
        bg.thumbnail((tile, tile), Image.LANCZOS)
        tiles.append(bg)
    cols = _grid_cols(k)
    rows = int(math.ceil(k / float(cols)))
    cw = max(t.width for t in tiles)
    ch = max(t.height for t in tiles)
    gap = _DERIVE_GAP
    lh = _DERIVE_LABEL_H
    row_h = ch + lh
    canvas = Image.new("RGB", (cols * cw + (cols + 1) * gap,
                               rows * row_h + (rows + 1) * gap), (250, 250, 250))
    draw = ImageDraw.Draw(canvas)
    font = _grid_label_font()
    for i, t in enumerate(tiles):
        ry, cx = divmod(i, cols)
        cell_x = gap + cx * (cw + gap)
        cell_y = gap + ry * (row_h + gap)
        canvas.paste(t, (cell_x + (cw - t.width) // 2,
                         cell_y + (ch - t.height) // 2))
        label = str(int(idxs[i]))
        if font is not None:
            try:
                tw = int(math.ceil(draw.textlength(label, font=font)))
            except Exception:
                tw = 0
            if tw and tw <= cw - 2:
                draw.text((cell_x + (cw - tw) // 2,
                           cell_y + ch + (lh - _DERIVE_LABEL_PX) // 2),
                          label, fill=(70, 70, 70), font=font)
    buf = io.BytesIO()
    canvas.save(buf, "JPEG", quality=quality, optimize=True)
    return buf.getvalue(), cols, rows, k


def _shrink_jpeg(im, side: int = _DERIVE_STATIC_SIDE, quality: int = _DERIVE_STATIC_Q) -> bytes:
    """静态图压到最长边 side、质量 quality（默认 1280 / 90，与框架自带压缩同参）。

    动图「只读首帧」那一档也走这里，side 用「单帧边长」、quality 用「动图质量」
    （用户 m10267 / m30982）；静态图压缩仍用默认值。
    """
    from PIL import Image

    im.seek(0)
    frame = _frame_rgb(im)
    frame.thumbnail((side, side), Image.LANCZOS)
    buf = io.BytesIO()
    frame.save(buf, "JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def _shrink_pixels(im, max_px: int, max_edge: int = 0) -> bytes:
    """静态图按总像素缩（用户 m13535）。

    长截图按最长边缩会变成一条看不清的细线（1250×12800 → 125×1280），
    按像素预算缩才既过得了上游、又还看得清字。

    用户 m10848：光看像素还不够——586×10228 只有 599 万像素，过了像素闸，
    但上游单边超过 8192 就整张拒收。所以再压一道单边上限，两个比例取小的那个。
    """
    from PIL import Image

    im.seek(0)
    frame = _frame_rgb(im)
    w, h = frame.size
    total = max(1, int(w) * int(h))
    scale = 1.0
    if total > max_px:
        scale = (float(max_px) / float(total)) ** 0.5
    if max_edge and max(int(w), int(h)) * scale > max_edge:
        scale = float(max_edge) / float(max(int(w), int(h)))
    if scale < 1.0:
        frame = frame.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    frame.save(buf, "JPEG", quality=_DERIVE_STATIC_Q, optimize=True)
    return buf.getvalue()


def _prune_derived(root: Path) -> int:
    """衍生图总量只留最近 _DERIVE_KEEP_MAX 份，删最老的（删了下轮还会照原样重算）。"""
    try:
        files = [f for f in root.glob("mdp_*.jpg") if f.is_file()]
    except OSError:
        return 0
    if len(files) <= _DERIVE_KEEP_MAX:
        return 0

    def _mtime(f):
        try:
            return f.stat().st_mtime
        except OSError:
            return 0.0

    files.sort(key=_mtime)
    removed = 0
    for f in files[: len(files) - _DERIVE_KEEP_MAX]:
        try:
            f.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def _valid_derived_file(target: Path, source_size=None) -> bool:
    """只验证已有 JPEG；不依赖源图，不抽帧/重编码。"""
    try:
        size = target.stat().st_size
        if size <= 4 or (source_size is not None and size >= source_size):
            return False
        # 同名不等于有效；拒绝空文件、截断和同大小坏文件，再从源图重建。
        with target.open("rb") as fh:
            if fh.read(2) != b"\xff\xd8":
                return False
            fh.seek(-2, 2)
            if fh.read(2) != b"\xff\xd9":
                return False
        from PIL import Image
        with Image.open(target) as ready:
            if ready.format != "JPEG":
                return False
            ready.verify()
    except Exception:
        return False
    return True


def _read_derived_hit(droot: Path, digest: str, tag: str, note: str = "", source_size=None) -> Optional[dict]:
    """内存缓存失效/热重载后先复用完整 JPEG，不再次抽帧或编码。"""
    name = "mdp_%s_%s.jpg" % (digest[:32], tag)
    target = droot / name
    if not _valid_derived_file(target, source_size):
        return None
    try:
        os.utime(target, None)
    except OSError:
        pass
    return {"path": _DERIVE_DIR + "/" + name, "note": note}


def _derive_media(rel: str, gif_mode: str = "grid", *, _noop=None, gif_opts=None) -> Optional[dict]:
    """把一张历史图做成「便宜又看得懂」的一份，返回 {path, note}；不需要或不支持就 None。

    动图按 gif_mode 分三档（v4.45，用户 m22611）：grid → 九宫格 + 一句说明；
    original → 原样发（返回 None）；first → 只发第 1 帧、压成一张静图；
    skip → 返回 {"skip": True, "note": …}，调用方把图整个撤掉。
    静态大图 → 压到 1280。源图不存在、PIL 解不开、压完反而更大，一律返回 None。
    gif_opts 是 (单帧边长, 质量, 帧数)，来自设置页「动图设置」（用户 m10267 / m30656 / m30982）。
    """
    tile, quality, want = _gif_opts_of(gif_opts)
    root = _data_root()
    droot = _derive_root()
    if root is None or droot is None or not rel:
        return None
    try:
        src = (root / str(rel).replace("\\", "/")).resolve()
    except Exception:
        return None
    # 原图被框架清掉了也先试着从插件副本还原回来（用户 m02080 那套 _index.json）：
    # 还原成功再压，比直接退回 [图片] 强
    if not src.is_file():
        try:
            ensure_media_file(rel)
        except Exception:
            pass
    try:
        if not src.is_file():
            return None
        src_size = src.stat().st_size
    except OSError:
        return None
    if src_size <= 0:
        return None
    digest = _src_digest(src)
    if not digest:
        return None
    try:
        from PIL import Image
    except Exception:
        return None
    try:
        im = Image.open(src)
    except Exception:
        return None
    try:
        try:
            frames = int(getattr(im, "n_frames", 1) or 1)
        except Exception:
            frames = 1
        note = ""
        if frames > 1:
            mode = str(gif_mode or "grid").strip().lower()
            if mode == "original":
                if _noop is not None:
                    _noop.append(True)
                return None
            if mode == "skip":
                # 三个开关全关：这张动图不发，正文里那条 [图片] 就留着当占位
                return {"skip": True,
                        "note": "（这张是动图，按设置没有发给模型）"}
            if mode == "first":
                tag = "f%d_%d" % (tile, quality)
                note = "（动图 · 共 %d 帧，只发了第 1 帧，后面的帧没发）" % frames
                hit = _read_derived_hit(droot, digest, tag, note)
                if hit:
                    return hit
                try:
                    blob = _shrink_jpeg(im, tile, quality)
                except Exception:
                    return None
            else:
                auto = (int(want) == _DERIVE_AUTO_FRAMES)
                # 用户 m13990 / m14556：四档都先去重，再从关键帧里挑；固定档超出时丢变化最小的。
                ck = (digest, frames)
                keys = _DERIVE_KEYS_CACHE.get(ck)
                if keys is None:
                    keys = _key_frames_scored(im, frames)
                    if len(_DERIVE_KEYS_CACHE) > 4096:
                        _DERIVE_KEYS_CACHE.clear()
                    _DERIVE_KEYS_CACHE[ck] = keys
                keys_n = len(keys)
                kidx = [i for i, _ in keys]
                sigs = _frame_sigs(im, kidx)
                sharp = _frame_sharp(im, kidx)
                if auto:
                    idxs = _pick_frames(keys, min(keys_n, _DERIVE_AUTO_MAX), sigs, sharp)
                else:
                    target = max(1, min(int(want), frames))
                    idxs = _pick_frames(keys, target, sigs, sharp)
                # 用户 m05879：像素变了但看着一样的帧，别占满整张拼图
                idxs = _thin_similar(im, idxs)
                k = len(idxs)
                cols = _grid_cols(k)
                rows = int(math.ceil(k / float(cols)))
                tile = _grid_tile(k, tile)
                if auto:
                    # 收尾帧规则或拼子版式变了，老衍生图不能复用，前缀跟着换（用户 m14811 / m09722）。
                    tag = "gm3%d_%d_%d" % (k, tile, quality)
                else:
                    # 固定档同理：老版本等距抽、旧收尾规则或没有帧号带的衍生图都不能复用。
                    tag = "gl3%d_%d_%d" % (k, tile, quality)
                note = "（动图 · 共 %d 帧，去重后 %d 个关键帧，上面是 %d 帧拼图，%d×%d，从左到右、从上到下；每格下方的小字是这一帧在原图里的帧号）" % (
                    frames, keys_n, k, cols, rows)
                hit = _read_derived_hit(droot, digest, tag, note)
                if hit:
                    return hit
                try:
                    blob, cols, rows, k = _grid_jpeg(im, frames, tile, quality, want, idxs)
                except Exception:
                    return None
        else:
            # 用户 m13535：像素数超标的图（手机长截图）不管文件多大都要缩——上游按像素数
            # 拒收，1600 万像素的图会让整轮回复失败；按最长边 1280 缩会变成一条看不清的
            # 细线，所以这一路改成按总像素缩。
            px = 0
            try:
                px = int(im.width) * int(im.height)
            except Exception:
                px = 0
            too_big = px > _DERIVE_PIXEL_MAX
            edge = 0
            try:
                edge = max(int(im.width), int(im.height))
            except Exception:
                edge = 0
            too_long = edge > _DERIVE_EDGE_MAX
            if src_size <= _DERIVE_STATIC_MIN and not too_big and not too_long:
                if _noop is not None:
                    _noop.append(True)
                return None
            if too_big or too_long:
                tag = "p%d_e%d_%d" % (_DERIVE_PIXEL_MAX // 10000, _DERIVE_EDGE_MAX, _DERIVE_STATIC_Q)
                # 缩完可能比原图还大（原图已经压得很狠），不能按大小判缓存是否有效
                hit = _read_derived_hit(droot, digest, tag, note)
                if hit:
                    return hit
                try:
                    blob = _shrink_pixels(im, _DERIVE_PIXEL_MAX, _DERIVE_EDGE_MAX)
                except Exception:
                    return None
                if not blob:
                    if _noop is not None:
                        _noop.append(True)
                    return None
            else:
                tag = "s%d_%d" % (_DERIVE_STATIC_SIDE, _DERIVE_STATIC_Q)
                hit = _read_derived_hit(droot, digest, tag, note, source_size=src_size)
                if hit:
                    return hit
                try:
                    blob = _shrink_jpeg(im)
                except Exception:
                    return None
                if not blob or len(blob) >= src_size:
                    if _noop is not None:
                        _noop.append(True)
                    return None
    finally:
        im.close()
    name = "mdp_%s_%s.jpg" % (digest[:32], tag)
    try:
        droot.mkdir(parents=True, exist_ok=True)
        target = droot / name
        # 走到编码说明旧派生不存在或已损坏，不能只因同大小便保留坏文件。
        tmp = droot / (name + ".tmp")
        tmp.write_bytes(blob)
        os.replace(tmp, target)
        _prune_derived(droot)
        return {"path": _DERIVE_DIR + "/" + name, "note": note}
    except Exception:
        return None


def _derive_cached(rel: str, gif_mode: str = "grid", gif_opts=None):
    """同一份源图（路径 + 大小 + 修改时间没变）只算一次，每轮请求别重复解图。

    模式也要进键：换档之后同一张动图得重算一遍，不能吃到上一档的结果（v4.45）。
    三个动图参数也进键（用户 m10267）：改了边长 / 质量，同一张图同样得重算。
    """
    key = None
    try:
        root = _data_root()
        if root is not None and rel:
            src = (root / str(rel).replace("\\", "/"))
            st = src.stat()
            key = (str(rel), int(st.st_size), int(st.st_mtime_ns),
                   str(gif_mode or "grid"), tuple(gif_opts or ()))
    except Exception:
        key = None
    if str(rel or "").replace("\\", "/").startswith(_DERIVE_DIR + "/"):
        return None  # 派生 JPEG 绝不能再压一遍
    if key is not None and key in _DERIVE_MEMO:
        hit = _DERIVE_MEMO[key]
        target = str((hit or {}).get("path") or "")
        if not target or _valid_derived_file(root / target):
            return hit
        _DERIVE_MEMO.pop(key, None)  # 缺失/损坏的 JPEG 都必须重建，不能把坏字节发出去
    noop = []
    res = _derive_media(rel, gif_mode, _noop=noop, gif_opts=gif_opts)
    # 缓存正常“不需衍生”，但不能把暂时解码/读写失败永久冻成原图。
    if key is not None and (res is not None or noop):
        if len(_DERIVE_MEMO) > 4096:
            _DERIVE_MEMO.clear()
        _DERIVE_MEMO[key] = res
    return res


def swap_derived_parts(parts, gif_mode: str = "grid", gif_opts=None) -> list:
    """把一条消息里的图片引用换成衍生图（动图九宫格 / 静态压缩），并补上说明。

    gif_mode 三档见 _derive_media；skip 时这张动图整个撤掉、只留一句说明。
    gif_opts 是「动图设置」那几个参数（用户 m10267），一路传给 _derive_cached。
    """
    if not isinstance(parts, list):
        return parts
    out = []
    changed = False
    for part in parts:
        if not (isinstance(part, dict) and _part_type(part) in IMAGE_TYPES):
            out.append(part)
            continue
        hit = None
        try:
            hit = _derive_cached(str(part.get("path") or ""), gif_mode, gif_opts)
        except Exception:
            hit = None
        if not hit:
            out.append(part)
            continue
        if hit.get("skip"):
            # 跳过：图不发，换成一句说明（正文那条 [图片] 还在，模型知道这里本来有图）
            if hit.get("note"):
                out.append({"type": "text", "text": hit["note"]})
            changed = True
            continue
        out.append({"type": "kira_image_ref", "path": hit["path"], "mime_type": "image/jpeg",
                    "detail": str(part.get("detail") or "high")})
        if hit.get("note"):
            out.append({"type": "text", "text": hit["note"]})
        changed = True
    return out if changed else parts


def _apply_derived(messages, gif_mode: str = "grid", gif_opts=None) -> List[Any]:
    """把整份消息里的图片都换成「发出去那一份」（动图九宫格 / 静态压缩）。

    不能只在「刚挂上去的那几条」上做：窗口本体里本来就带图的消息（最近 128 张）
    压根不走挂图那条路，不在这里补一遍，它们就会原样发 4.8 MB 的动图。
    """
    out = list(messages or [])
    for i, msg in enumerate(out):
        content = _get(msg, "content")
        if not isinstance(content, list):
            continue
        try:
            new = swap_derived_parts(list(content), gif_mode, gif_opts)
        except Exception:
            continue
        if new != content:
            out[i] = _with_content(msg, new)
    return out


def _pin_model_refs(refs, text: str, raw_sid: str) -> list:
    """把首次有效原图固定成内容寻址副本；不改页面/窗口里的原件。"""
    mid = _mid_of_text(text)
    root = _data_root()
    if not mid or not raw_sid or root is None:
        return []
    out, seen = [], set()
    for ref in refs or []:
        if not isinstance(ref, dict):
            continue
        rel = str(ref.get("path") or "").replace("\\", "/")
        if not rel or rel.startswith(_DERIVE_DIR + "/"):
            continue
        # media_map 是接收时自留的副本，框架只接受 owned session_media 路径。
        if not rel.startswith(_MEDIA_ROOT + "/"):
            rel = _materialize_session_media(rel, raw_sid, mid)
        owned = with_owned_images(text, [{**ref, "path": rel}], raw_sid)
        parts = [p for p in owned if isinstance(p, dict) and _part_type(p) in IMAGE_TYPES] if isinstance(owned, list) else []
        if not parts:
            continue
        part = parts[-1]
        if not ensure_media_file(rel):
            continue
        # 固定文件内容而不只固定路径；框架后来即使覆盖同名文件也不换编码。
        cached = _cache_media_file(root / rel, rel, raw_sid)
        pinned = _materialize_session_media(cached, raw_sid, mid) if cached else rel
        if not pinned or pinned in seen:
            continue
        # materialize 只复制文件，不登记新 owned 路径；恢复必须有精确别名。
        if cached and _cache_media_file(root / pinned, pinned, raw_sid):
            cache = _media_cache_root()
            if cache is not None:
                _index_save(cache, force=True)  # 首次固定成功才落盘，跨模块重建也能恢复
        seen.add(pinned)
        out.append({**part, "path": pinned})
    return out


def _restore_model_projection(parts) -> bool:
    """验证完整成功投影，必要时从既有媒体备份恢复；绝不读取源 GIF。"""
    root = _data_root()
    if root is None:
        return False
    for part in parts:
        if not isinstance(part, dict) or _part_type(part) not in IMAGE_TYPES:
            continue
        rel = str(part.get("path") or "")
        try:
            if rel.startswith(_DERIVE_DIR + "/"):
                target = root / rel
                if _valid_derived_file(target):
                    _touch_cache_file(target)
                    continue
                # ensure_media_file 接受非空文件；先移除已证实损坏的派生图再恢复。
                target.unlink(missing_ok=True)
                ensure_media_file(rel)
                if not _valid_derived_file(target):
                    target.unlink(missing_ok=True)
                    return False
            elif not rel or not ensure_media_file(rel):
                return False
        except Exception:
            return False
    return True


#: 转发图挂进请求的策略（用户 2026-11-06）：off 不展开 / text 只给文字 /
#: on_demand 默认只挂前几张，模型需要时用 view_forward 工具看完整内容。
_FORWARD_MEDIA_FN = None
_FORWARD_POLICY_FN = None
_FORWARD_IMAGE_PREVIEW = 3


def _is_gif_ref(ref) -> bool:
    """这张转发图是不是动图（gif）。v4.70（用户 m01237）：转发里的动图可以整档不发。"""
    if not isinstance(ref, dict):
        return False
    mime = str(ref.get("mime") or "").strip().lower()
    if "gif" in mime:
        return True
    rel = str(ref.get("path") or "").replace("\\", "/").strip().lower()
    return rel.endswith(".gif")


def set_forward_media_fn(fn) -> None:
    """插件注入「这条转发有哪些图」的查询函数（forward_media_for_mid）。"""
    global _FORWARD_MEDIA_FN
    _FORWARD_MEDIA_FN = fn


def set_forward_policy_fn(fn) -> None:
    """插件注入「当前转发图策略」的读取函数，返回 (mode, all_images, drop_gif)。

    每次取图都现读，设置页改完立刻生效，不用重载插件。
    """
    global _FORWARD_POLICY_FN
    _FORWARD_POLICY_FN = fn


def forward_policy() -> tuple:
    """当前转发图策略：(mode, all_images, drop_gif)。每次现读，设置页改完立刻生效。"""
    mode, all_images, drop_gif = "on_demand", False, False
    if _FORWARD_POLICY_FN is None:
        return mode, all_images, drop_gif
    try:
        got = _FORWARD_POLICY_FN()
    except Exception:
        return mode, all_images, drop_gif
    if isinstance(got, (tuple, list)):
        if len(got) >= 1 and str(got[0] or "").strip():
            mode = str(got[0]).strip().lower()
        if len(got) >= 2:
            all_images = bool(got[1])
        if len(got) >= 3:
            drop_gif = bool(got[2])
    return mode, all_images, drop_gif


def forward_refs_plan(text: str, mid: str, raw_sid: str = "") -> tuple:
    """这条转发挂哪些图：(要挂的 refs, 按设置丢掉的动图张数, 当前模式)。

    v4.70（用户 m01237）：转发里的动图可以整档不发——只丢动图，静态图照发，
    正文里的 [图片] 占位留着当标记，模型照样知道那儿原本有东西。
    """
    if _FORWARD_MEDIA_FN is None or "[Forward" not in str(text or ""):
        return [], 0, ""
    mode, all_images, drop_gif = forward_policy()
    if mode == "off":
        return [], 0, mode
    try:
        refs = list(_FORWARD_MEDIA_FN(mid, raw_sid) or [])
    except Exception:
        return [], 0, mode
    if not refs:
        return [], 0, mode
    dropped = 0
    if drop_gif:
        keep = []
        for _ref in refs:
            if _is_gif_ref(_ref):
                dropped += 1
            else:
                keep.append(_ref)
        refs = keep
    if not refs or mode == "text":
        return [], dropped, mode
    if all_images:
        return refs, dropped, mode
    return refs[:_FORWARD_IMAGE_PREVIEW], dropped, mode




def forward_model_refs(raw_sid: str, mid: str, refs, gif_mode: str = "grid",
                       drop_gif: bool = False, gif_opts=None) -> list:
    """把转发图物化成框架认得的 session_media 路径，返回可挂进请求的 refs。

    view_forward 工具用：模型要看完整转发时，把这些图当工具结果的附件带回去。
    v4.69（用户 m00969）：先过一遍 _derive_cached——动图拼九宫格、静态大图压到
    1280，免得模型一调工具就把几十张原图 GIF 原样塞进请求体。衍生图必须强制
    复制进本消息目录，否则框架的 owned 校验会把它们整段丢掉。

    每项是 {"path", "mime", "note"}；path 为空表示这张按设置没发（note 说原因）。

    v4.70（用户 m01237）：drop_gif 打开时动图整张不发（转发里的动图多半是表情包），
    只回一条 note；静态图照旧派生、照旧发。
    """
    out = []
    for ref in refs or []:
        if not isinstance(ref, dict):
            continue
        rel = str(ref.get("path") or "").replace("\\", "/").strip()
        if not rel:
            continue
        if drop_gif and _is_gif_ref(ref):
            out.append({"path": "", "mime": "",
                        "note": "（这张是动图，按设置没有发给模型）"})
            continue
        mime = str(ref.get("mime") or "image/jpeg")
        note = ""
        derived = False
        try:
            hit = _derive_cached(rel, gif_mode, gif_opts)
        except Exception:
            hit = None
        if isinstance(hit, dict):
            if hit.get("skip"):
                out.append({"path": "", "mime": "", "note": str(hit.get("note") or "")})
                continue
            got_path = str(hit.get("path") or "")
            if got_path:
                rel = got_path
                mime = "image/jpeg"
                note = str(hit.get("note") or "")
                derived = True
        try:
            live = _materialize_session_media(rel, raw_sid, mid, force=derived)
        except Exception:
            live = ""
        if not live:
            continue
        out.append({"path": live, "mime": mime, "note": note})
    return out


def attach_window_images(messages, raw_sid: str, keep: int = 128,
                         gif_mode: str = "grid", media_map=None, sources=None,
                         gif_opts=None, *, dedup_identical: bool = False,
                         image_caps=None, tool_media=None) -> List[Any]:
    """统一模型媒体投影：首次 owned 原图固定，按模式派生，最后统一限图。

    sources 是会话内按 message_id 留的固定源与成功投影（含相邻说明），绝不写回窗口/页面。
    未准备的历史/待发/本轮都走这里；已准备的 parts 也可幂等重入、切模式。
    """
    out = list(messages or [])
    sources = sources if sources is not None else {}
    try:
        bulk = _media_bulk([_get(m, "content") for m in out], raw_sid) if raw_sid else {}
    except Exception:
        bulk = {}
    originals = {}
    for i, msg in enumerate(out):
        content = _get(msg, "content")
        # 二次组装（如摘要回写）从当前请求的固定源重投，绝不把程序标签当用户原话。
        if isinstance(content, list) and any(isinstance(p, ImageLabel) for p in content):
            content = [p for p in content if not isinstance(p, ImageLabel) or p.repeat or not p.anchor]
            content = [{"type": "text", "text": IMAGE_PLACEHOLDER} if isinstance(p, ImageLabel) else p
                       for p in content]
            msg = out[i] = _with_content(msg, content)
        text = text_of_content(content)
        mid = _mid_of_text(text)
        if not mid:
            # 没有编号的兼容消息不做跨轮认领，仍处理其已有图片。
            out[i] = _apply_derived([msg], gif_mode, gif_opts)[0]
            continue
        record = sources.get(mid)
        if record is None:
            direct = [p for p in content if isinstance(p, dict) and _part_type(p) in IMAGE_TYPES] if isinstance(content, list) else []
            # 接收时留的源优先于框架重新落盘的图；反查只补没有自留源的消息。
            # 用户 m18251：显式给了空表就是「这条不挂图」，不能再回落到正文自带的图
            # 或反查表，否则转发按策略裁到 0 张时又会被整包图顶回来。
            _map = media_map or {}
            if mid in _map:
                candidates = list(_map.get(mid) or [])
            else:
                candidates = direct or bulk.get(mid) or []
            slots, seen = [], set()
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    continue
                path = str(candidate.get("path") or "")
                if not path or (path in seen and len(candidates) > direct_image_slots(text)):
                    continue
                seen.add(path)
                pinned = _pin_model_refs([candidate], text, raw_sid)
                slots.append({"source": dict(candidate), "ref": pinned[0] if pinned else None})
            refs = [slot["ref"] for slot in slots if slot["ref"] is not None]
            if refs or mid in _map:
                # 用户 m18251：显式空表也要建记录（refs 为空），这样正文里残留的图片
                # 槽位会被丢掉，而不是原样留在请求里。
                record = {"refs": refs, "slots": slots, "notes": set()}
                sources[mid] = record
        elif record.get("slots"):
            # 同一消息的第二张图可能晚于第一张落盘；只补失败槽，不换已固定的源。
            for slot in record["slots"]:
                if slot["ref"] is None:
                    pinned = _pin_model_refs([slot["source"]], text, raw_sid)
                    if pinned:
                        slot["ref"] = pinned[0]
            record["refs"] = [slot["ref"] for slot in record["slots"] if slot["ref"] is not None]
        if record is None:
            if _PIC_TEXT_RE.search(text) and not isinstance(content, list):
                out[i] = _with_content(msg, [{"type": "text", "text": text}])
            else:
                out[i] = _apply_derived([msg], gif_mode, gif_opts)[0]
            continue
        # 原件和缓存别名合并，但正文明确有多个发图位置时必须保留重复的位置。
        # 只查当前消息，不按内容跨消息折叠；后者在真正的模型出口完成。
        all_refs = record["refs"]
        slots = direct_image_slots(text)
        if len(all_refs) <= slots:
            refs = all_refs
        else:
            refs, seen_refs = [], set()
            for ref in all_refs:
                path = str(ref.get("path") or "")
                if path and path not in seen_refs:
                    seen_refs.add(path)
                    refs.append(ref)
        record["refs"] = refs
        # 连发图片折叠：只给这次请求少挂几张，固定源记录仍保留全量，页面/后续轮不受影响。
        if image_caps:
            cap = image_caps.get(mid)
            if cap is not None:
                try:
                    cap = max(0, int(cap))
                except (TypeError, ValueError):
                    cap = None
            if cap is not None and len(refs) > cap:
                refs = refs[:cap]
        notes = record.setdefault("notes", set())
        parts = list(content) if isinstance(content, list) else [{"type": "text", "text": text}]
        prepared, used = [], 0

        def emit(ref):
            # 准备成功后绑定固定源+模式，不再因一次源 stat/解码失败退回原 GIF。
            # 保存在同一个 mid record，同进程热重载保留；随 clear/forget/trim 回收，先准备再限图。
            # 用户 m10267：单帧边长/首帧边长/质量也进 key，改设置后同一 mid 不会命中旧投影。
            projections = record.setdefault("prepared", {})
            key = (str(ref.get("path") or ""), str(gif_mode or "grid"), tuple(gif_opts or ()))
            ready = projections.get(key)
            if ready is not None and _restore_model_projection(ready):
                derived = [dict(p) for p in ready]
            else:
                try:
                    if not ensure_media_file(key[0]):
                        # 升级前已pin的存活slot可能缺新别名索引；只修复同一固定路径，
                        # 不能把后来换内容的原framework文件当成这条消息的新源。
                        for slot in record.get("slots", []):
                            if str((slot.get("ref") or {}).get("path") or "") == key[0]:
                                healed = _pin_model_refs([slot.get("source")], text, raw_sid)
                                if healed and healed[0].get("path") == key[0]:
                                    break
                    derived = swap_derived_parts([dict(ref)], gif_mode, gif_opts)
                except Exception:
                    derived = [dict(ref)]
                if derived != [ref] and _restore_model_projection(derived):
                    projections[key] = [dict(p) for p in derived]
                    _backup_media(derived, raw_sid)
                    cache = _media_cache_root()
                    if cache is not None:
                        _index_save(cache, force=True)  # 每份成功投影仅首次/重建落盘
                elif ready is not None or not _restore_model_projection([ref]):
                    # 成功件暂不可恢复时也不能伪称稳定/退回 GIF；保留记录下轮重试。
                    derived = []
                else:
                    derived = [dict(ref)]  # 首次失败不缓存，原图可用时兼容回退
            for p in derived:
                if isinstance(p, dict) and _part_type(p) == "text" and p.get("text"):
                    notes.add(str(p["text"]))
            if dedup_identical and keep != 0 and derived:
                # 按已固定的原件认图；不能拿派生图的外观或不可信的原始文件名当证据。
                digests = record.setdefault("source_digests", {})
                digest = digests.get(key[0])
                if not digest and key[0].startswith(_MEDIA_ROOT + "/"):
                    root = _data_root()
                    if root is not None:
                        digest = _src_digest(root / key[0])
                        if digest:
                            digests[key[0]] = digest
                if digest:
                    for p in derived:
                        if _part_type(p) in IMAGE_TYPES:
                            originals[id(p)] = digest
            prepared.extend(derived)

        for j, part in enumerate(parts):
            typ = _part_type(part)
            note = str(part.get("text") or "") if isinstance(part, dict) and typ == "text" else ""
            is_note = bool(note and note in notes)
            # skip 的说明占原图位置；被限掉的单独占位也占原图位置，避免重入多一份占位。
            is_slot = (typ in IMAGE_TYPES or
                       (is_note and note == "（这张是动图，按设置没有发给模型）") or
                       (j > 0 and note == IMAGE_PLACEHOLDER))
            if is_slot:
                if used < len(refs):
                    emit(refs[used])
                    used += 1
                continue
            if is_note:
                continue
            if (dedup_identical and keep != 0 and typ == "text"
                    and not isinstance(part, ImageLabel)):
                pieces = split_own_image_placeholders(note, len(refs) - used)
                if pieces != [note]:
                    # 图和编号原位插在占位处：正文 →〔图 #N〕→ 图片 → 后续正文；
                    # 超出已附张数的占位就地换成未附说明，不再堆到整段末尾。
                    for piece in pieces:
                        if piece is None:
                            if used < len(refs):
                                emit(refs[used])
                                used += 1
                        elif piece:
                            prepared.append(dict(part, text=piece))
                    continue
            prepared.append(part)
        for ref in refs[used:]:
            emit(ref)
        out[i] = _with_content(msg, prepared)
    # 先全部准备、再从后往前按张裁；不把每条内部的多图反序。
    # assistant 里的图上游不收（400 Image in assistant message is not supported），
    # 先换成占位再限图，别让它们占掉 keep 的额度（用户 m20823）。
    out = strip_assistant_images(out)
    if dedup_identical and keep != 0:
        return _label_tool_image_placeholders(
            _number_model_images(out, keep, sources, originals), tool_media, originals)
    limited = strip_old_images(out, keep)
    for i, (before, after) in enumerate(zip(out, limited)):
        original = _get(before, "content")
        content = _get(after, "content")
        if content is original or not isinstance(original, list) or not isinstance(content, list):
            continue
        mid = _mid_of_text(text_of_content(original))
        notes = (sources.get(mid) or {}).get("notes", set())
        already_marked = any(isinstance(p, dict) and _part_type(p) == "text"
                             and p.get("text") != IMAGE_PLACEHOLDER
                             and _PIC_TEXT_RE.search(str(p.get("text") or "")) for p in original)
        drop = set()
        for j, part in enumerate(original):
            if _part_type(part) in IMAGE_TYPES and _part_type(content[j]) == "text":
                # 正文已经有 [图片]，无需限图再凭空多一份独立占位；被撤掉的图也不留“上面”说明。
                if already_marked:
                    drop.add(j)
                if j + 1 < len(content) and isinstance(content[j + 1], dict) and content[j + 1].get("text") in notes:
                    drop.add(j + 1)
        if drop:
            limited[i] = _with_content(after, [p for j, p in enumerate(content) if j not in drop])
    return _label_tool_image_placeholders(limited, tool_media, originals)


def strip_observe(messages) -> List[Any]:
    """复制一份消息，去掉历史里残留的观察窗块和每条消息的群标识（不改原对象）。

    只改发出去的那一份，不动 WindowState 本体——指纹按原样算，不会误判重锚。
    """
    out = []
    for msg in messages or []:
        cur = clone_message(msg)
        if isinstance(cur, dict):
            content = cur.get("content")
            new = clean_content(content)
            if new is not content:
                cur["content"] = new
        else:
            content = getattr(cur, "content", None)
            new = clean_content(content)
            if new is not content:
                try:
                    cur.content = new
                except Exception:
                    pass
        out.append(cur)
    return out


def clean_decision_timing(timing) -> dict:
    """只保留合法的防抖/请求/回复秒数，供实时窗口、记录与快照共用。"""
    out = {}
    if not isinstance(timing, dict):
        return out
    for key in ("debounce", "request", "reply"):
        value = timing.get(key)
        if type(value) in (int, float) and math.isfinite(value) and value >= 0:
            out[key] = round(float(value), 3)
    return out


def decision_timing_fields(rec: dict) -> dict:
    """一次决策本身的实时计时（防抖 + 请求），回复耗时由回复阶段再补。"""
    if not isinstance(rec, dict):
        return {}
    raw = {}
    if rec.get("debounce") is not None:
        raw["debounce"] = rec.get("debounce")
    request = rec.get("request_elapsed", rec.get("elapsed"))
    if request is not None:
        raw["request"] = request
    return clean_decision_timing(raw)


class WindowManager:
    def __init__(self, plugin, window_log=None):
        self.plugin = plugin
        self.log = window_log
        self._states: dict[str, WindowState] = {}
        self._decision_views = {}
        self._checked_decisions = {}
        self._reply_views = {}
        # 连发图片折叠登记：本轮被折叠的消息 → 还没发给模型的图，供 view_images 工具取回。
        # 落盘在 plugin_data 下，热重载/重启后仍能认回被折叠的图；旧文件没有也按空登记。
        self._burst_plans: dict[str, dict] = self._load_burst_plans()
        # 归一 sid → 框架原始 sid（带人格前缀）。图片按 message_id 反查要用它
        self._raw_sids: dict[str, str] = {}
        self._llm_warned = False
        # 仅保留首次提及的mid→bool，接住collect清pending到commit的短间隙。
        # 不持有正文/媒体；每会话4096个mid、最多128个会话，清窗/退出即清。
        self._mention_results: dict[str, dict[str, bool]] = {}

        # 热重载后把上一次实例留下的窗口接回来（同一个进程才有）
        self._keep = _keep()
        # 模型专用原图身份随进程保活；不混进原始窗口/页面/私聊存档。
        self._model_sources = getattr(self._keep, "model_sources", {})
        self._keep.model_sources = self._model_sources
        # 图片缓存上限来自插件配置（用户 m10749 第 5 条），热重载后重新生效
        set_media_cache_limit(getattr(plugin, "media_cache_limit", 0))
        # 用户 m11091 第 11 条：天数 / 容量两条保留线，同样跟着配置走
        set_media_cache_retention(
            getattr(plugin, "media_cache_keep_days", 0),
            getattr(plugin, "media_cache_max_mb", 0),
        )
        # 用户 m18059 第 4 条：图片缓存三条线也按会话取值（单群覆盖 > 全局）。
        # 上面 set_* 落的是全局默认值，写图时按图所属会话的有效设置覆盖。
        eff = getattr(plugin, "eff", None)
        if callable(eff):
            set_media_session_limits(
                lambda sid: (
                    eff("media_cache_limit", sid),
                    eff("media_cache_keep_days", sid),
                    eff("media_cache_max_mb", sid),
                )
            )
            # 用户 m17864：不再按张数上限裁其他缓存，只按各会话的有效保留天数清。
            # 用户 m24990：其他图片的保留天数也按会话取。
            set_other_media_keep_days(lambda sid: eff("media_other_keep_days", sid))
        self._restore()
        # 用户 m24018 / m24364：启动时按各会话上限裁一遍推文图，避免旧数据一直超着。
        try:
            prune_other_media(_media_cache_root())
        except Exception:
            logger.debug("[multi-decision] 启动裁剪推文图缓存失败", exc_info=True)
        # 私聊窗口另有落盘存档：进程真重启、热重载都接得回来（用户 m06348 第 6 条）
        self._dm_saved_at = 0.0
        self._restore_dm()
        try:
            self.prune_derived_by_age()
        except Exception:
            logger.debug("[multi-decision] 启动清理派生图失败（已忽略）", exc_info=True)

    # ------------------------------------------------------------------ 状态

    def state(self, sid: str) -> WindowState:
        st = self._states.get(sid)
        if st is None:
            st = WindowState(sid=sid)
            self._states[sid] = st
        return st

    def _restore(self) -> int:
        """从寄存处接回窗口。返回接回来的会话数。"""
        saved = getattr(self._keep, "states", None) or {}
        # 原始 sid 映射也接回来：热重载后第一轮还没 collect，图片反查全靠它
        raw = getattr(self._keep, "raw_sids", None) or {}
        if raw:
            self._raw_sids.update({str(k): str(v) for k, v in dict(raw).items()})
        if not saved:
            return 0
        n = 0
        for sid, data in list(saved.items()):
            try:
                st = WindowState.from_dict(data)
                # 旧版会话 id 前面带着机器人名字，恢复时一并归一，
                # 否则改名那一刻的窗口会以旧 id 再冒出来一条。
                key = normalize_sid(sid)
                old = self._states.get(key)
                if old is not None and len(old.messages) >= len(st.messages):
                    continue
                st.sid = key  # 对象里记的也要跟着改，否则列表页拿的是旧 id
                self._states[key] = st
                n += 1
            except Exception as exc:  # pragma: no cover - 坏数据就丢掉
                logger.warning("窗口恢复失败 %s: %s", sid, exc)
        # 恢复出来的老窗口里可能还留着「一条 assistant 塞了好几段 <msg>」的形态
        # （v2.57 才开始拆）。热重载之后顺手拆开，不用等下一轮 collect。
        self.migrate_splits()
        # 用户 m02518 图2：已经钉住的那条孤立 bot 回复也顺手摘掉，重载后立即生效。
        self.heal_orphan_head()
        return n

    def migrate_splits(self) -> int:
        """把窗口里没拆开的打包消息就地拆开，返回被改动的会话数。

        两种情况：user 一条塞十几条群消息（v2.40 起在 collect 里拆），
        assistant 一条塞好几段 <msg>（v2.57 起）。老窗口、热重载恢复的窗口
        都可能还留着旧形态，条数和页面会一起出错。
        """
        from .split import expand_packed_messages

        n = 0
        for st in list(self._states.values()):
            try:
                flat = expand_packed_messages(st.messages)
            except Exception as exc:  # pragma: no cover - 坏数据别拖垮恢复
                logger.warning("窗口拆包失败 %s: %s", getattr(st, "sid", "?"), exc)
                continue
            if len(flat) != len(st.messages):
                st.messages = flat
                n += 1
        return n

    def heal_orphan_head(self) -> int:
        """把钉在窗口最上面、前面没有提问的那条 bot 回复摘掉，返回动了几个会话。

        用户 m02518 图2：裁切只剩一条 assistant 时（提问早被裁走、正文也进过摘要），
        它就成了窗口的第一条，后面新消息全排在它下面，好几轮都下不去。
        _trim_apply 已经改成遇到这种情况连它一起裁；这里收拾已经钉住的旧窗口，
        热重载之后立即生效，不用等下一轮 collect 或下一次裁切。
        """
        n = 0
        for st in list(self._states.values()):
            try:
                while len(st.messages) > 1:
                    head = st.messages[0]
                    role = head.get("role") if isinstance(head, dict) else getattr(head, "role", "")
                    if str(role or "") != "assistant":
                        break
                    st.messages.pop(0)
                    n += 1
            except Exception as exc:  # pragma: no cover - 坏数据别拖垮恢复
                logger.warning("窗口首条清理失败 %s: %s", getattr(st, "sid", "?"), exc)
        if n:
            logger.info("[multi-decision] 窗口首条清理：摘掉 %d 条孤立的 bot 回复", n)
        return n
    # ------------------------------------------------------------ 私聊存档

    def _dm_snapshot(self) -> dict:
        """当前所有私聊（dm:）窗口的可序列化快照。"""
        out = {}
        for sid, st in self._states.items():
            if not str(sid).startswith("dm:"):
                continue
            try:
                out[sid] = st.to_dict()
            except Exception:  # pragma: no cover - 坏状态就跳过
                continue
        return out

    def dm_cache_stats(self, sid: str = "") -> dict:
        """私聊窗口存档的个数 / 消息条数 / 磁盘占用，给缓存记录页用。

        sid 非空时只算这一个私聊窗口（用户 m22090）：群聊作用域返回 0，
        私聊作用域返回这个私聊自己的条数和序列化后的字节数。
        """
        path = _dm_window_file()
        count = messages = size = 0
        try:
            if path is not None and path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    data = {}
                if sid:
                    key = normalize_sid(str(sid or "").strip())
                    raw = data.get(key) or data.get(str(sid or "").strip())
                    if isinstance(raw, dict):
                        count = 1
                        if isinstance(raw.get("messages"), list):
                            messages = len(raw["messages"])
                        size = len(json.dumps(raw, ensure_ascii=False).encode("utf-8"))
                else:
                    size = int(path.stat().st_size or 0)
                    count = len(data)
                    for raw in data.values():
                        if isinstance(raw, dict) and isinstance(raw.get("messages"), list):
                            messages += len(raw["messages"])
        except Exception:
            logger.debug("[multi-decision] 统计私聊窗口存档失败（已吞掉）", exc_info=True)
        return {"count": count, "messages": messages, "bytes": size}

    @staticmethod
    def _dm_entry_ts(raw, fallback: float = 0.0) -> float:
        """估一个私聊窗口的最后活动时间；没有时间戳就用文件 mtime 兜底。"""
        best = 0.0
        if isinstance(raw, dict):
            for msg in raw.get("messages") or []:
                if not isinstance(msg, dict):
                    continue
                for key in ("ts", "time", "timestamp"):
                    try:
                        ts = float(msg.get(key) or 0.0)
                    except (TypeError, ValueError):
                        continue
                    if ts > best:
                        best = ts
            for dec in raw.get("decisions") or []:
                if not isinstance(dec, dict):
                    continue
                try:
                    ts = float(dec.get("ts") or 0.0)
                except (TypeError, ValueError):
                    continue
                if ts > best:
                    best = ts
        return best if best > 0 else float(fallback or 0.0)

    def _clear_dm(self, cutoff=None) -> int:
        """清私聊窗口存档，返回删掉的窗口数（用户 m21482）。

        cutoff 为 None 清全部；给了 cutoff 就按窗口最后活动时间删整个窗口。
        窗口没有逐条保存时间，只能按 decisions 的时间 / 文件 mtime 估。
        """
        path = _dm_window_file()
        if path is None:
            return 0
        data = {}
        try:
            if path.is_file():
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
        except Exception:
            logger.debug("[multi-decision] 清理私聊窗口存档时读取失败（已吞掉）", exc_info=True)
        # 内存里的状态更新，覆盖盘上的旧版本；盘上独有的窗口也保留。
        try:
            data.update(self._dm_snapshot())
        except Exception:
            pass
        try:
            fallback = float(path.stat().st_mtime) if path.is_file() else 0.0
        except OSError:
            fallback = 0.0
        removed = 0
        for sid, raw in list(data.items()):
            key = normalize_sid(str(sid or ""))
            if not key.startswith("dm:"):
                continue
            if cutoff is not None and self._dm_entry_ts(raw, fallback) >= float(cutoff):
                continue
            data.pop(sid, None)
            self._states.pop(key, None)
            removed += 1
        if not removed:
            return 0
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
            self._dm_saved_at = time.time()
        except Exception:
            logger.debug("[multi-decision] 清理私聊窗口存档时写入失败（已吞掉）", exc_info=True)
            return 0
        return removed

    def clear_dm_before(self, cutoff: float) -> int:
        return self._clear_dm(cutoff)

    def clear_dm_all(self) -> int:
        return self._clear_dm(None)

    def _save_dm(self, force: bool = False) -> None:
        """把私聊窗口写到 window_dm.json（原子替换 + 限频）。

        为什么单独存：用户 m06348 第 6 条要私聊的上下文窗口「只要开着决策就一直收、
        一直缓存」，和群聊的区别是不能在重载 / 开关时被清空。群聊窗口原来只挂在
        进程内的寄存处（_keep），进程一重启就没了；私聊这份必须落盘。
        限频是因为窗口每收一条消息都会触发 _save()，每轮写一次盘没必要。
        """
        path = _dm_window_file()
        if path is None:
            return
        now = time.time()
        if not force and (now - getattr(self, "_dm_saved_at", 0.0)) < _DM_WINDOW_SAVE_GAP:
            return
        data = self._dm_snapshot()
        # 用户 m18819：不再限制私聊窗口个数，有多少私聊就留多少。
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
            self._dm_saved_at = now
        except Exception:
            logger.debug("[multi-decision] 私聊窗口存档失败（已吞掉）", exc_info=True)

    def _restore_dm(self) -> int:
        """从 window_dm.json 接回私聊窗口，返回接回的会话数。"""
        path = _dm_window_file()
        if path is None:
            return 0
        try:
            if not path.exists():
                return 0
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            logger.debug("[multi-decision] 私聊窗口存档读不出来（已吞掉）", exc_info=True)
            return 0
        if not isinstance(data, dict):
            return 0
        n = 0
        for sid, raw in data.items():
            key = normalize_sid(str(sid or ""))
            if not key.startswith("dm:") or not isinstance(raw, dict):
                continue
            try:
                st = WindowState.from_dict(raw)
            except Exception:
                continue
            old = self._states.get(key)
            # 内存里（刚热重载接回来的）更全就别被盘上的旧版本覆盖
            if old is not None and len(old.messages) >= len(st.messages):
                continue
            st.sid = key
            self._states[key] = st
            n += 1
        if n:
            logger.info(f"[multi-decision] 接回 {n} 个私聊窗口")
        return n

    def _save(self) -> None:
        """把当前所有窗口写进寄存处（纯内存，热重载时用）。"""
        out = {}
        for sid, st in self._states.items():
            try:
                out[sid] = st.to_dict()
            except Exception:  # pragma: no cover
                continue
        self._keep.states = out
        self._keep.raw_sids = dict(self._raw_sids)
        # 私聊另外落盘（内部自带限频，每轮不会真写盘）
        self._save_dm()

    def forget(self, sid: str) -> bool:
        """丢掉某个会话的内存窗口（删会话记录时用）。"""
        sid = str(sid or "").strip()
        self._model_sources.pop(self.raw_sid(sid), None)
        self._mention_results.pop(sid, None)
        return self._states.pop(sid, None) is not None

    def size(self, sid: str) -> int:
        st = self._states.get(sid)
        return st.size() if st else 0

    def counted(self, sid: str) -> int:
        """计入条数（不含工具往返），页面上的「30/60」按这个算。"""
        st = self._states.get(sid)
        return count_messages(st.messages) if st else 0

    def counted_user(self, sid: str) -> int:
        """只数用户侧（role=user）的计入条数——bot 自己的回复不算。

        v3.16（用户 m40583）：页面上「当前 N 条」要跟「还会进窗口的群消息」
        对得上，所以把 bot 的回复排除掉；待发那部分由 pending_counted 补上。
        """
        st = self._states.get(sid)
        if st is None:
            return 0
        n = 0
        try:
            for m in list(st.messages or []):
                role = m.get("role") if isinstance(m, dict) else getattr(m, "role", "")
                if str(role or "") != "user":
                    continue
                n += weight_of(m)
        except Exception:  # pragma: no cover
            return 0
        return n

    def pending_counted(self, sid: str) -> int:
        """待发里攒着的条数（按 message_id 数，一条打包消息可能有十多条）。

        这些消息下一轮就会进窗口，用户看「窗口多少条」时应该把它们算上，
        否则明明有十条待发，页面还写着 0 条。
        """
        st = self._states.get(sid)
        if st is None:
            return 0
        # 口径和窗口一致：按 message_id 数（一条打包消息里可能有十几条）。
        # 图片/贴纸那种没正文也没 raw 的，本身也是一条，按 1 算；
        # mark=bot 的是 bot 自己的回复，已经在记忆里，不重复计。
        n = 0
        try:
            for it in list(getattr(st, "pending", []) or []):
                if not isinstance(it, dict):
                    continue
                if str(it.get("mark") or "") == "bot":
                    continue
                # v3.72（用户 m33207 第 3 条）：bot 的待发是 note_sent 推进来的，
                # sender 一定是空串（群消息必有发送者）。mark 万一没写上（发送后
                # 异常中断），也不该把 bot 自己的话算成「下一轮还会进窗口的 user」。
                if not str(it.get("sender") or "").strip():
                    continue
                raw = str(it.get("raw") or "")
                c = raw.count("[message_id:")
                n += c if c else 1
        except Exception:
            return len(st.pending)
        return n


    def list_states(self) -> list:
        """所有窗口的概况，给「请求上下文」页列会话用。"""
        out = []
        for sid, st in self._states.items():
            info = st.snapshot()
            info["chars"] = self._chars(st.messages)
            info["counted"] = count_messages(st.messages)
            info["pending_counted"] = self.pending_counted(sid)
            # 待发也要算进窗口条数：它们下一轮就会真的发出去
            info["counted_total"] = info["counted"] + info["pending_counted"]
            out.append(info)
        out.sort(key=lambda x: x.get("size", 0), reverse=True)
        return out

    def raw_sid(self, sid: str) -> str:
        """归一 sid 对应的框架原始 sid（图片按 message_id 反查要用）。

        v4.42（用户 m21746 收尾）：这张映射表只在 collect 时才填，插件一热重载就是空的
        ——那之后先跑的决策/快照组装拿不到 raw sid，图片反查一律落空，历史里每张图都
        退回「[图片]」空壳（14:12 那条决策记录 arr 0 就是这么来的）。群聊/私聊的原始
        sid 本来就是 sid 本身，映射查不到时直接用它。
        """
        return self._raw_sids.get(sid) or str(sid or "")

    def messages_of(self, sid: str, limit: int = 0, *, merge_bursts: bool = False) -> list:
        """当前窗口里的消息，转成可 JSON 化的精简结构（观察窗用）。"""
        st = self._states.get(sid)
        if st is None:
            return []
        # 顺手把挂错消息的图片归位（v2.54，用户 m26465）：窗口本体一次治干净，
        # 之后 collect / snapshot 都不用再兜。
        fixed = regroup_images(st.messages)
        if fixed is not st.messages:
            st.messages = fixed
        # 注记自己的时刻先补回来（v4.40，用户 m22856），不然下面按 ts 出时间戳会落空
        self._backfill_note_ts(st)
        msgs = strip_observe(st.messages)
        msgs = strip_error_messages(msgs)
        # 用户 m17492 图5/图6：出口再兜一次，老窗口里残留的通知壳不上页面。
        msgs = strip_notice_shells(msgs)
        # v4.92（用户 m13535）：默认开启，关掉时页面才继续画工具往返——窗口本体要到
        # 下一轮 collect 才清，这中间页面和发出去的请求会不一致。
        if self._bool_eff("window_drop_tools", sid, True):
            msgs, _gone_tool = drop_tool_rounds(msgs)
        # v4.03（用户 m11947）：注记就在窗口本体里，页面照着画，不再重插。
        msgs = shrink_timestamps(msgs)
        msgs = self._prefix_assistant(msgs, sid)
        msgs = stamp_assistant_time(msgs)
        if merge_bursts:
            # Build a read-only beautified burst view without mutating st.messages.
            stored = dict((getattr(self, "_burst_plans", {}) or {}).get(sid) or {})
            if stored:
                msgs = self._apply_stored_burst(list(msgs), stored, hint_with_tool=True)
            if self.burst_merge_enabled(sid):
                try:
                    _caps = {}
                    for _mid, _info in stored.items():
                        if not isinstance(_info, dict):
                            continue
                        _left = int(_info.get("left") or len(_info.get("hidden") or []) or 0)
                        if _left > 0:
                            _caps[str(_mid)] = max(0, int(_info.get("cap") or 0))
                    _raw_sid = self._raw_sids.get(sid) or ""
                    def _resolve_live_burst_refs(_mid, _row, _raw_sid=_raw_sid):
                        try:
                            _got = _media_from_db(_mid) or []
                        except Exception:
                            _got = []
                        if _got:
                            return _got
                        try:
                            return media_list(_get(_row, "content"), _raw_sid)
                        except Exception:
                            return []
                    msgs = materialize_burst_images(msgs, _resolve_live_burst_refs, _caps)
                    msgs, _mapping, _members = merge_image_bursts(msgs)
                except Exception:
                    logger.exception("[multi-decision] live window burst merge failed")
        view = view_of(msgs, limit, bot_name=self._bot_name(sid),
                       raw_sid=self._raw_sids.get(sid) or "")
        if merge_bursts and stored:
            # Cap folded single-message burst rows in the view only; st.messages stays untouched.
            for _row in view:
                if not isinstance(_row, dict):
                    continue
                if isinstance(_row.get("burst_members"), list) and len(_row["burst_members"]) > 1:
                    continue
                _mid = _mid_of_text(_row.get("text") or "")
                _info = stored.get(_mid) if _mid else None
                if not isinstance(_info, dict):
                    continue
                _cap = int(_info.get("cap") or 0)
                _left = int(_info.get("left") or len(_info.get("hidden") or []) or 0)
                _media = _row.get("media") or []
                if _left <= 0 or _cap < 0 or len(_media) != _cap + _left:
                    continue
                _capped = list(_media[:_cap])
                _row["media"] = _capped
                _raw = _row.get("raw")
                if isinstance(_raw, list):
                    _img_idxs = [k for k, p in enumerate(_raw)
                                 if isinstance(p, dict) and _part_type(p) in IMAGE_TYPES]
                    if len(_img_idxs) > _cap:
                        _drop = set(_img_idxs[_cap:])
                        _row["raw"] = [p for k, p in enumerate(_raw) if k not in _drop]
                    elif len(_img_idxs) == 0 and _cap > 0:
                        _refs = [{"type": "kira_image_ref", "path": m["path"],
                                  "mime_type": m.get("mime") or "image/jpeg"}
                                 for m in _capped if isinstance(m, dict) and m.get("path")]
                        if len(_refs) == _cap:
                            _ins = len(_raw)
                            if (_ins > 0 and isinstance(_raw[-1], dict)
                                    and _raw[-1].get("type") == "text"
                                    and BURST_HINT_RE.fullmatch(str(_raw[-1].get("text") or "").strip())):
                                _ins -= 1
                            _row["raw"] = list(_raw[:_ins]) + _refs + list(_raw[_ins:])
        # v4.03（用户 m11947）：注记在 msgs 里，view_of 已经按 decnote 画好，直接返回。
        return view

    def rename_sender(self, sid: str, uid: str, name: str) -> int:
        """把窗口里这个人的昵称补上（用户 m19461 第 5 条）。

        私聊宿主不给昵称，插件先按 QQ 号顶上；等适配器把真名要回来，这里把已经
        收进窗口、待发、跳过三处的原文和 name 一起改掉，页面不用等下一条消息。
        返回改了几处。
        """
        st = self._states.get(sid)
        uid = str(uid or "").strip()
        name = str(name or "").strip()
        if st is None or not uid or not name or name == uid:
            return 0
        # 昵称位可能是空的（框架原文就这样），也可能已经被填成 QQ 号
        # （_fill_empty_nickname 兜底时把 sender 写进去了），两种都换；
        # 已经写着真名的说明这条本来就有名字，不动。
        pat = re.compile(r"\[user_nickname:\s*(?:%s)?\s*,\s*user_id:\s*%s\s*\]"
                         % (re.escape(uid), re.escape(uid)))
        rep = "[user_nickname: %s, user_id: %s]" % (name, uid)
        n = 0
        for bucket in (st.messages, st.pending, st.skipped):
            for item in bucket:
                if not isinstance(item, dict):
                    continue
                if str(item.get("sender") or "").strip() == uid:
                    cur = str(item.get("name") or "").strip()
                    if not cur or cur == uid:
                        item["name"] = name
                        n += 1
                for key in ("content", "raw", "text"):
                    val = item.get(key)
                    if not isinstance(val, str) or uid not in val:
                        continue
                    new = pat.sub(rep, val)
                    if new != val:
                        item[key] = new
                        n += 1
        if n:
            self._save()
        return n

    # ------------------------------------------------------------------ 观察窗

    # -------------------------------------------------- 进阶决策的记录（v3.91）
    def push_decision(self, sid: str, rec: dict) -> dict:
        """把一次决策记下来（用户 m05834：回与不回都要进上下文）。

        这里只写 WindowState.decisions 这本账，committed=False；真正那条消息由
        commit_decision 紧跟着 append 进 messages（v4.05，用户 m12604：它就是
        agent 输出的一条普通 assistant 消息，只是没进群）。分两步是让「记了但
        还没落地」在账本上看得出来，重启后也不会重复落地。
        """
        st = self.state(sid)
        item = {
            "ts": float(rec.get("ts") or time.time()),
            "reply": bool(rec.get("reply")),
            "reason": str(rec.get("reason") or "")[:400],
            "say": str(rec.get("say") or "")[:400],
            **({"sticker_status": rec["sticker_status"]} if rec.get("sticker_status") else {}),
            "model": str(rec.get("model") or ""),
            "failed": bool(rec.get("failed")),
            "committed": False,
            # Keep the old projection bit for consumers; distinguish new records by kind.
            "smart_trim_forced": rec.get("smart_trim_forced") is True,
        }
        # Keep display measurements on the note, never in the model-facing text.
        timing = decision_timing_fields(rec)
        if timing:
            item["decision_timing"] = timing
        st.decisions.append(item)
        if len(st.decisions) > DECISION_KEEP:
            del st.decisions[:len(st.decisions) - DECISION_KEEP]
        return item

    def commit_decision(self, sid: str) -> dict:
        """把还没落地的判定逐条 append 成普通 assistant 消息（v4.05，用户 m12604）。

        用户原话：「决策也要作为普通消息参与上下文请求的，他就是一条消息」
        「他就是 agent 输出的消息 只是没进群里」。

        所以这里不做任何特殊处理：一次判定 = 一条消息，追加到窗口末尾，之后就跟
        群消息一样待在原地——不合并、不搬位置、不在裁切时特殊照顾，轮到自己被裁
        就跟着一起走。旧实现（v4.03／v4.04）会先剔掉旧注记再补一条、裁切时又摘出来
        重落，用户看到的就是「之前的决策被清掉、上次的又被拉到最底下」。

        只有「还没 commit 过」的才追加（d[committed]），所以同一份窗口反复 commit
        （热重载、重复调用、框架回吐）都不会长出新的一条。
        """
        st = self._states.get(sid)
        if st is None:
            return {}
        rows = [d for d in (getattr(st, "decisions", None) or []) if isinstance(d, dict)]
        fresh = [d for d in rows if not d.get("committed")]
        if not fresh:
            return {}
        last = None
        for d in fresh:
            note = self._decision_msg(d)
            if not note:
                continue
            st.messages.append(note)
            d["committed"] = True
            d["at_index"] = len(st.messages) - 1
            last = note
        return last or {}

    # v3.93（用户 m07570 图3）：这条记录以 assistant 身份进上下文，名字就是
    # 「对当前聊天消息的决策建议」——它代表 bot 自己上一轮的判断，挂在最后一条
    # 群消息之前；用 user 身份塞会被模型当成群里有人说了话。
    DECISION_NOTE_NAME = "对当前聊天消息的决策建议"

    def settle_decision_notes(self, sid: str) -> int:
        """注记待在「它判断的那批消息」后面（用户 m04617 图1），但不许越过下一轮。

        判完要回之后，注记先落进窗口末尾；紧接着本轮的群消息（或者同一个人接着
        发的第二张图）才并进来，就排到了注记后面——这里把注记挪回那批消息之后。

        用户 m05691 第 5 条：以前一律把注记推到窗口最后，判「不回」那一轮写下的
        注记被后来进来的消息顶到末尾，于是和下一轮的注记贴成一张卡，看起来像
        「上一次的决策结果拼到了这一次前面」。现在按时刻切：只把注记挪到比它更早
        的那批消息后面，注记之后新到（更晚）的消息一律排在它后面。
        """
        st = self._states.get(sid)
        if st is None:
            return 0
        msgs = st.messages
        if not msgs:
            return 0
        idx = -1
        for i in range(len(msgs) - 1, -1, -1):
            if is_decision_note(msgs[i]):
                idx = i
                break
        if idx < 0 or idx == len(msgs) - 1:
            return 0
        rows = [d for d in (getattr(st, "decisions", None) or []) if isinstance(d, dict)]
        # 分界时刻 = 这条注记记下的决策时刻：它一定晚于「被它判断的那批消息」，
        # 也一定早于那之后才进来的新消息。
        cut = float(rows[-1].get("ts") or 0.0) if rows else 0.0
        if cut <= 0:
            cut = float(_get(msgs[idx], "ts") or 0.0)
        if cut <= 0:
            return 0
        tip = idx
        for j in range(idx + 1, len(msgs)):
            if _get(msgs[j], "role") != "user":
                break
            ts_j = float(_get(msgs[j], "ts") or 0.0)
            # 没时间戳的多半是后合成的消息，按「比注记更晚」处理，别被拖到注记前面去。
            if ts_j <= 0 or ts_j > cut:
                break
            tip = j
        if tip == idx:
            return 0
        note = msgs.pop(idx)
        msgs.insert(tip, note)
        if rows:
            rows[-1]["at_index"] = tip
        return 1

    def decision_note_of(self, sid: str) -> dict:
        """页面要展示的那一条（跟真正发出去的同源，不另拼一份）。"""
        note = self._decision_note(sid)
        if not note:
            return {}
        st = self._states.get(sid)
        rows = [d for d in (getattr(st, "decisions", None) or []) if isinstance(d, dict)]
        return {
            "role": note.get("role") or "assistant",
            "name": note.get("name") or self.DECISION_NOTE_NAME,
            "content": note.get("content") or "",
            "ts": float(rows[-1].get("ts") or 0) if rows else 0.0,
            "n": 1,
        }

    def _decision_msg(self, d: dict):
        """一条判定 → 一条 assistant 消息（v4.05，用户 m12604）。

        正文就是一句「建议回复／建议不回（理由）」，跟 agent 自己说的一句话没两样；身份靠
        role=assistant + 消息名「对当前聊天消息的决策建议」标出来。时间放进 msg[ts]，
        不再写进正文——正文多一截「[决策记录] HH:MM」，模型会照着学，用户也说那是
        旧格式。
        """
        if not isinstance(d, dict):
            return None
        body = self._decision_body(d)
        if not body:
            return None
        return {
            "role": "assistant",
            "name": self.DECISION_NOTE_NAME,
            "content": body,
            "dec": True,
            "ts": float(d.get("ts") or 0),
            **({"decision_timing": d["decision_timing"]} if d.get("decision_timing") else {}),
        }

    def _backfill_note_ts(self, st) -> int:
        """给丢了 ts 的老注记把自己的时刻找回来（v4.40，用户 m22856）。

        注记的时间戳只认它自己的 ts（判定那一刻）。窗口序列化以前只留
        role/content/name，热重载一轮 ts 就没了，于是原文/对照里那几条注记
        没有 [HH:MM]。这里按正文从决策账本里认领：认到就把 ts 补回消息本体，
        之后序列化会带着它走，不会再丢。
        """
        if st is None:
            return 0
        rows = [d for d in (getattr(st, "decisions", None) or []) if isinstance(d, dict)]
        if not rows:
            return 0
        used = set()
        fixed = 0
        for msg in list(getattr(st, "messages", None) or []):
            try:
                if not is_decision_note(msg) or _get(msg, "ts"):
                    continue
                text = str(text_of_content(_get(msg, "content")) or "")
                _m = _DEC_NOTE_HEAD.match(text) or _DEC_NOTE_TS_HEAD.match(text)
                body = strip_note_decl(text[_m.end():]) if _m else strip_note_decl(text)
                for i, d in enumerate(rows):
                    if i in used:
                        continue
                    if (self._decision_body(d) != body
                            and self._decision_body(d, legacy=True) != body):
                        continue
                    ts = float(d.get("ts") or 0)
                    if ts <= 0:
                        continue
                    used.add(i)
                    if isinstance(msg, dict):
                        msg["ts"] = ts
                        msg["dec"] = True
                    else:
                        try:
                            setattr(msg, "ts", ts)
                        except Exception:
                            pass
                    fixed += 1
                    break
            except Exception:
                continue
        if fixed:
            logger.debug("[multi-decision] 注记补回判定时刻 %d 条（窗口 %d 条）",
                         fixed, len(getattr(st, "messages", None) or []))
        return fixed

    def _decision_note(self, sid: str):
        """最后一条判定对应的那条消息（页面与兼容旧调用用）。"""
        st = self._states.get(sid)
        if st is None:
            return None
        rows = [d for d in (st.decisions or []) if isinstance(d, dict)]
        if not rows:
            return None
        return self._decision_msg(rows[-1])

    @staticmethod
    def _decision_clock(d: dict) -> str:
        """这条决策的「HH:MM」——页面左侧那一列时间用它（v3.97，用户 m09615 图2）。"""
        try:
            return time.strftime("%H:%M", time.localtime(float(d.get("ts") or 0)))
        except Exception:
            return ""

    @staticmethod
    def _decision_body(d: dict, legacy: bool = False) -> str:
        """决策正文，不带「[决策记录] 时间」前缀（页面按普通消息那样摆）。

        legacy=True 只用于认领旧注记的时间戳：早先写的是「判定要回／判定不回」，
        现在改成建议口吻，旧记录仍要能对上。
        """
        if legacy:
            body = "判定要回" if d.get("reply") else "判定不回"
        else:
            body = "建议回复" if d.get("reply") else "建议不回"
            body = {"sent": "决策已发表情", "failed": "表情发送失败", "unknown": "表情未确认"}.get(d.get("sticker_status"), body)
        why = str(d.get("reason") or "").strip()
        if why:
            body += "（" + why[:200] + "）"
        if d.get("say"):
            body += "；打算说：" + str(d.get("say"))[:200]
        if d.get("failed"):
            body += "；这次决策没跑通，按兜底放行"
        return body


    def push_pending(self, sid: str, sender: str, name: str, text: str,
                     media: str = "", ts: float = 0.0, raw: str = "",
                     media_refs=None, files=None, self_ids=None,
                     at_self_names=None) -> dict:
        """记一条「还没发出去」的消息，让窗口随时可看。

        真正进窗口要等下一轮请求采集，所以这些先挂在这里；
        采集时并入窗口并清空。
        """
        # 用户 m02693 第 3 条：纯转发、纯引用这类消息 extract_text 摘不出正文
        # （只认 Text/At/Emoji），media_kind 也认不出它们，旧判据会把整条扔掉，
        # 待发里就少一条。只要框架给了原文（raw 里有 [Forward …] / [Reply …]），
        # 前端就能渲染成转发卡/引用块，所以 raw 也算「有内容」。
        if not text and not media and not str(raw or "").strip():
            return {}
        st = self.state(sid)
        item = {
            "ts": float(ts or time.time()),
            "sender": str(sender or ""),
            "name": str(name or ""),
            # 存全文，不截断：页面要能看完整一条。群里的「一条消息」可能被框架
            # 合成成一整批（十几到四十条），截了就只能看前半截。
            # 首尾空格要洗掉：框架给的正文常带一个（' 贴贴DDL' / 'xswl '），
            # 页面按字符数显示就会多算 1（用户 m32956 图1 说 6 其实 5）。
            # raw 不能洗，那是要原样发给模型的那一行。
            "text": str(text or "").strip(),
            # 框架格式化好的那一行（带 [message_id: …] 和时间戳）。下一轮采集时
            # 直接拿它当窗口消息用，格式和框架记忆里的一模一样，去重才对得上。
            "raw": self.normalize_mentions(sid, str(raw or ""), self_ids=self_ids,
                                           extra_names=at_self_names),
            "media": str(media or ""),
            # 图片/表情在本地缓存好的引用（[{path, mime}]），页面拿它出缩略图
            "media_refs": [dict(r) for r in (media_refs or []) if isinstance(r, dict)],
            # v4.22（用户 m21783）：文件元素的文件名/大小，只给页面画文件卡。
            # 正文里依旧是 [File attached]→[文件]，不进上下文，缓存前缀不受影响。
            "files": [dict(f) for f in (files or []) if isinstance(f, dict)],
            # mark：这条最终被怎么处理（计入 / 连发 / 太短 / 跳过…），
            # 由决策层在判定完回填，页面逐条显示（v2.26）
            "mark": "",
        }
        self_names = []
        raw_self_names = ([at_self_names] if isinstance(at_self_names, str)
                          else list(at_self_names or ()))
        for one in raw_self_names:
            s = str(one or "").strip()
            if s and s not in self_names:
                self_names.append(s)
        if self_names:
            item["at_self"] = True
            item["at_self_names"] = self_names
        # 待发队列里挂的图当场留副本：等下一轮采集才预热，图可能已被框架清掉
        for ref in item.get("media_refs") or []:
            if isinstance(ref, dict) and ref.get("path"):
                try:
                    public_media(str(ref.get("path") or ""),
                                 str(ref.get("mime_type") or ref.get("mime") or ""), sid)
                except Exception:
                    pass
        st.pending.append(item)
        if len(st.pending) > 200:
            del st.pending[:len(st.pending) - 200]
        return item

    def mark_pending(self, sid: str, item, mark: str) -> None:
        """给刚 push 的那条打标：计入 / 连发 / 太短 / 跳过…（v2.26）"""
        if not isinstance(item, dict):
            return
        item["mark"] = str(mark or "")

    def pending_of(self, sid: str) -> list:
        st = self._states.get(sid)
        return list(st.pending) if st else []

    def push_skipped(self, sid: str, sender: str, name: str, text: str,
                     media: str = "", ts: float = 0.0, raw: str = "",
                     files=None, reason: str = "file",
                     mid: str = "", after_mid: str = "", *, source: str = "入站消息",
                     full_at: int | None = None, notice_type: str = "",
                     notice_sub_type: str = "", notice_label: str = "",
                     notice_detail: str = "") -> dict:
        """记一条「没进上下文」的消息，页面单独一组显示（用户 m5411）。

        只给界面看：不进窗口、不进待发、不参与裁切和条数统计。
        类型字段叫 media_kind 不叫 media——display_projection 会把 media 当
        引用列表遍历，字符串会被逐字符迭代。

        用户 m32048：多记两个 message_id——mid 是这条自己的（同一条只记一次，
        框架记忆每轮都会把同一条文件消息再吐回来），after_mid 是它被挡下来时
        窗口 / 待发里最后一条消息的编号，页面按这个锚点把虚线卡插回原位。
        """
        st = self.state(sid)
        mid = str(mid or "").strip() or self._bl_mid_of(raw)
        if mid == "system_message":
            mid = ""  # Synthetic notices all share this host ID.
        # 用户 m33527：撤回这类本地通知，宿主给的 message_id 是字符串 "None"。
        # 它不是消息编号——以前照它去重，所有通知都会命中第一条旧通知卡，
        # 把旧卡的时间/人名留下、正文改成新撤回的原文。
        if str(mid).strip().lower() in ("none", "null", "undefined", "nan"):
            mid = ""
        raw_key = str(raw or "").strip()
        # 撤回通知的 message_id 是 "None"，不能当编号去重；但同一条撤回被宿主重放时
        # 仍要认出来。用通知自己的内容（notice_type + notice_detail，带被撤回的
        # message_id）当身份——只对撤回类启用，别的通知每条各记一张。
        _recall_key = ""
        _recall_detail = str(notice_detail or "").strip()
        _notice_type = str(notice_type or "").strip()
        if _notice_type in ("group_recall", "friend_recall") and _recall_detail:
            _recall_key = _notice_type + "|" + _recall_detail
        for old in reversed(st.skipped):
            if not isinstance(old, dict):
                continue
            if mid and str(old.get("mid") or "") == mid:
                return old
            if (_recall_key and str(old.get("notice_type") or "").strip() == _notice_type
                    and str(old.get("notice_detail") or "").strip() == _recall_detail):
                return old
            if (not mid and raw_key and str(old.get("raw") or "").strip() == raw_key
                    and (source in {"宿主历史", "宿主通知"} or (ts and old.get("ts") == ts))):
                return old
        if full_at is None:
            full_at = len(expand_packed_messages(st.messages)) + len(st.pending)
            after_mid = after_mid or self._last_mid(st)
        item = {
            "ts": float(ts or time.time()),
            "sender": str(sender or ""),
            "name": str(name or ""),
            "text": str(text or ""),
            "raw": str(raw or ""),
            "source": source,
            "full_at": full_at,
            "media_kind": str(media or ""),
            "files": [dict(f) for f in (files or []) if isinstance(f, dict)],
            "reason": str(reason or "file"),
            "mid": mid,
            "after_mid": str(after_mid or "").strip(),
            # 入站通知（戳一戳/贴表情/撤回/禁言…）的展示元数据；普通消息为空串。
            "notice_type": str(notice_type or ""),
            "notice_sub_type": str(notice_sub_type or ""),
            "notice_label": str(notice_label or ""),
            "notice_detail": str(notice_detail or ""),
        }
        self._append_skipped(st, item)
        return item

    # A stream containing only exclusions cannot trigger a message-count trim.
    # Keep the same emergency bound as the window's recent message identities.
    _SKIP_LIMIT = 4096

    @classmethod
    def _append_skipped(cls, st, item):
        st.skipped.append(item)
        if len(st.skipped) > cls._SKIP_LIMIT:
            del st.skipped[:-cls._SKIP_LIMIT]

    def skipped_of(self, sid: str) -> list:
        return self._exclusion_rows(sid, include_saved=True)

    def is_recalled(self, sid: str, mid: str) -> bool:
        """这个 message_id 是否已经被撤回（宿主再回传时据此拦掉）。"""
        mid = str(mid or "").strip()
        st = self._states.get(sid)
        return bool(mid and st is not None and mid in (getattr(st, "recalled_ids", None) or []))

    def recall_message(self, sid: str, mid: str, now: float = 0.0) -> dict:
        """把被撤回的原消息从待发 / 窗口里摘掉，返回它原来的内容（用户 m30556 图1）。

        撤回通知只带 message_id。原消息可能还在待发，也可能已经并进窗口历史：
        两处都找，找到就从上下文里删掉，并把编号记进 recalled_ids，之后宿主
        历史 / 待发再送来同一条也不会并回来。返回 found/text/raw/name/sender/ts/from。
        """
        mid = str(mid or "").strip()
        out = {"found": False, "text": "", "raw": "", "name": "", "sender": "",
               "ts": 0.0, "from": "", "mark": ""}
        st = self._states.get(sid) if sid else None
        if not mid or st is None:
            return out
        # 1) 还在待发：pending 没单独存 message_id，从 raw 里认。
        for i, item in enumerate(list(st.pending or [])):
            if not isinstance(item, dict):
                continue
            raw = str(item.get("raw") or item.get("text") or "")
            if mid not in ids_of([{"content": raw}]):
                continue
            out.update(found=True, text=str(item.get("text") or ""), raw=raw,
                       name=str(item.get("name") or ""), sender=str(item.get("sender") or ""),
                       ts=float(item.get("ts") or 0.0))
            out["from"] = "pending"
            # v27.1：记下这条待发当时被记成什么（counted / filtered…），撤回要退计数。
            out["mark"] = str(item.get("mark") or "")
            del st.pending[i]
            break
        # 2) 已经并进窗口：整条摘掉；打包多条时只摘这一条，其余留下。
        if not out["found"]:
            before = list(st.messages or [])
            for i, msg in enumerate(before):
                if mid not in ids_of([msg]):
                    continue
                raw = text_of_content(_get(msg, "content"))
                nick = self._DROP_NICK_RE.search(raw) or self._NICK_RE.search(raw)
                out.update(found=True, raw=raw, text=_raw_body(raw).strip(),
                           name=(nick.group(1).strip() if nick else ""),
                           sender=self._bl_uid_of(raw),
                           ts=float(_get(msg, "ts") or raw_line_ts(raw) or 0.0))
                out["from"] = "window"
                parts = expand_packed_messages([msg])
                keep = [p for p in parts if mid not in ids_of([p])]
                st.messages[i:i + 1] = keep
                self._trim_skipped(st, before)
                break
        if out["found"]:
            seen = list(getattr(st, "recalled_ids", None) or [])
            if mid in seen:
                seen.remove(mid)
            seen.append(mid)
            st.recalled_ids = seen[-1024:]
            self._append_recall_note(st, out, now)
        return out

    def _append_recall_note(self, st, info: dict, now: float = 0.0) -> None:
        """把撤回这件事写成一条「撤回消息」注记，给模型看到（v27.1，用户 m35283）。

        只有真撤回（found）且拿得到原文时才落。content 和决策注记同形：role=assistant
        + 固定 name，时间放 ts（出口 stamp 再补 [HH:MM] 与 [撤回消息] 声明）。
        同一条撤回被宿主重放时 recall_message 的 found 已经是 False，不会重复落。
        """
        text = str(info.get("text") or "").strip()
        if not text:
            return
        who = str(info.get("name") or "").strip() or "有人"
        note = {
            "role": "assistant",
            "name": RECALL_NOTE_NAME,
            "content": "%s 撤回了一条消息：%s" % (who, text),
            "ts": float(now or time.time()),
        }
        st.messages.append(note)

    def _last_mid(self, st, include_pending: bool = True) -> str:
        """窗口 / 待发里最后一条消息的 message_id（虚线卡按它定位，用户 m32048）。"""
        if st is None:
            return ""
        if include_pending:
            for it in reversed(list(getattr(st, "pending", []) or [])):
                if not isinstance(it, dict):
                    continue
                mid = str(it.get("message_id") or "").strip()
                if not mid:
                    mid = self._bl_mid_of(it.get("raw") or it.get("text") or "")
                if mid:
                    return mid
        for m in reversed(list(getattr(st, "messages", []) or [])):
            content = m.get("content") if isinstance(m, dict) else getattr(m, "content", "")
            mid = self._bl_mid_of(content)
            if mid:
                return mid
        return ""

    def _drop_file_only(self, msgs, sid: str = "", anchor_mid: str = "") -> list:
        """纯文件消息整条不进上下文（用户 m32048 第 2 条）。

        以前只把正文里的文件占位符剥掉，user 那行还留着，页面上就成了一条
        「有 user 信息、内容被换成 [文件]」的空壳。现在整条剔掉，同时记一条
        虚线卡（push_skipped）：页面照常显示、快照也带着，只是不进请求。

        anchor_mid 是这批消息之前窗口里的最后一条编号，虚线卡按它插回原位；
        同一条消息框架记忆每轮都会再吐回来，push_skipped 按 mid 去重。
        """
        try:
            on = bool(self.plugin.eff("file_skip_context", sid))
        except Exception:
            on = bool(getattr(self.plugin, "file_skip_context", True))
        try:
            drop_card = bool(self.plugin.eff("link_card_skip_context", sid))
        except Exception:
            drop_card = bool(getattr(self.plugin, "link_card_skip_context", False))
        if not on and not drop_card:
            return list(msgs or [])
        out = []
        prev_mid = str(anchor_mid or "").strip()
        for m in msgs or []:
            content = _get(m, "content")
            is_file = bool(on) and is_file_only_message(content)
            is_card = (not is_file) and bool(drop_card) and is_video_card_only_message(content)
            if _get(m, "role") != "user" or not (is_file or is_card):
                out.append(m)
                mid = self._any_mid_of(content)
                if mid:
                    prev_mid = mid
                continue
            raw = text_of_content(content)
            nick = self._NICK_RE.search(raw)
            self.push_skipped(
                sid,
                self._bl_uid_of(content),
                nick.group(1).strip() if nick else "",
                "",
                "",
                raw_line_ts(content),
                raw,
                files=_get(m, "files"), reason=("link_card" if is_card else "file"),
                mid=self._bl_mid_of(content),
                after_mid=prev_mid,
                source="宿主历史",
                full_at=len(out),
            )
        return out

    def _remember_notice_shells(self, sid, history, *, seed=False):
        """Observe only the trusted portion of host history, never re-import it."""
        st = self.state(sid)
        positions = {self._any_mid_of(_get(m, "content")): i + 1
                     for i, m in enumerate(expand_packed_messages(st.messages))}
        positions.update({row["mid"]: row["full_at"] for row in st.skipped
                          if isinstance(row, dict) and row.get("mid") and "full_at" in row})
        cursor = 0 if seed else None
        for msg in history:
            content = _get(msg, "content")
            if not is_notice_shell(msg):
                mid = self._any_mid_of(content)
                if mid:
                    cursor = positions.get(mid)
                elif cursor is not None:
                    cursor += 1
                continue
            if cursor is not None:
                raw = text_of_content(content)
                self.push_skipped(sid, "", "", "", raw=raw, ts=notice_shell_ts(raw),
                                  reason="notice", source="宿主通知", full_at=cursor)

    def take_pending(self, sid: str) -> list:
        """把待发整批摘下（重试不带待发时暂存，结算后原样放回）。

        用户 m05550：请求组装时 collect() 一定会把待发并进上下文，所以「重试不带待发」
        只能在请求之前先把它们从队列里摘下来，等这一轮结算再按原顺序放回。
        """
        st = self._states.get(sid)
        if st is None or not st.pending:
            return []
        items = list(st.pending)
        st.pending.clear()
        return items

    def restore_pending(self, sid: str, items) -> int:
        """把 take_pending 摘下的待发按原顺序放回队首。"""
        back = [it for it in (items or []) if isinstance(it, dict)]
        if not back:
            return 0
        st = self.state(sid)
        st.pending[:0] = back
        if len(st.pending) > 200:
            del st.pending[:len(st.pending) - 200]
        return len(back)

    # ------------------------------------------------------------ 用户黑名单（用户 m06193）
    # 按发言人（QQ 号）拦，命中的消息不进请求上下文；窗口本体不动，页面照常显示。
    # 真实格式是「[user_nickname: 某, user_id: 123]」——user_id 跟昵称在同一个方括号里，
    # 前面没有独立的「[」，所以这里不能带开头的 \[（2026-11-14 实测踩过）。
    _BL_UID_RE = re.compile(r"user_id:\s*([^,\]\n]+)")
    _BL_MID_RE = re.compile(r"\[message_id:\s*([^\]\n]+)")
    _NICK_RE = re.compile(r"\[user_nickname:\s*([^,\]\n]+)")
    # 昵称自己带方括号时（真实样本「[user_nickname: [%ĀĀ␇Ö]我在未来，等你, group_nickname: …]」），
    # 「不吃 ]」的写法会截成「[%ĀĀ␇Ö」。drop 卡片专用这两条：先按后随字段（, group_nickname: / , user_id:）取整段，
    # 取不到再退回老写法。
    _DROP_NICK_RE = re.compile(r"\[user_nickname:\s*(.*?),\s*(?:group_nickname|user_id):")
    _DROP_NICK_FB_RE = re.compile(r"\[user_nickname:\s*([^,\]\n]+)")
    # 用户 m16754：拉黑消息要能定位到「后面那条放行消息」。assistant 的编号在
    # <msg message_id="…"> 里，跟 user 的 [message_id: …] 不是一种写法，两种都认。
    _ANY_MID_RE = re.compile(r"\[message_id:\s*([^\]\n]+)|<msg\b[^>]*\bmessage_id\s*=\s*[\"']([^\"']+)[\"']")

    def _blacklist_map(self, sid: str = "", mode: str = "block") -> dict:
        """uid -> 放行的 message_id 集合（拉黑那一刻已经在窗口里的历史）。

        用户 m07715：单群 / 私聊可以把全局拉黑的人对本会话解除，这里按 sid
        把解除名单里的 uid 跳过——全局名单一个字不动，只影响这个会话。
        """
        # 用户 m07157：总开关关掉时整块失效——名单还在，但一条都不剔。
        # 用户 m08153：总开关按会话取，单群 / 私聊可以自己关掉，全局名单不动。
        try:
            on = bool(self.plugin.eff("user_blacklist_enabled", sid))
        except Exception:
            on = bool(getattr(self.plugin, "user_blacklist_enabled", True))
        if not on:
            return {}
        try:
            store = getattr(self.plugin, "user_blacklist", None)
            if store is None:
                return {}
            drop = set()
            if sid:
                fn = getattr(self.plugin, "_user_unblock_items", None)
                if callable(fn):
                    try:
                        drop = set(str(x) for x in (fn(sid) or []))
                    except Exception:
                        drop = set()
            out = {}
            for it in store.items():
                uid = str(it.get("uid") or "").strip()
                if uid and uid not in drop and it.get("mode", "block") == mode:
                    out[uid] = set(str(x) for x in (it.get("keep") or []))
            return out
        except Exception:
            logger.exception("[multi-decision] 读用户黑名单失败（这一轮不过滤）")
            return {}

    @classmethod
    def _bl_uid_of(cls, content) -> str:
        m = cls._BL_UID_RE.search(str(content or ""))
        return m.group(1).strip() if m else ""

    @classmethod
    def _bl_mid_of(cls, content) -> str:
        m = cls._BL_MID_RE.search(str(content or ""))
        return m.group(1).strip() if m else ""

    @classmethod
    def _any_mid_of(cls, content) -> str:
        """user 的 [message_id: …] 和 assistant 的 <msg message_id="…"> 都取。"""
        m = cls._ANY_MID_RE.search(str(content or ""))
        if not m:
            return ""
        return (m.group(1) or m.group(2) or "").strip()

    @classmethod
    def _bl_keep(cls, bl, uid, mid) -> bool:
        """这条消息该不该进请求——用户 m06193 的口径，两处共用一套判断。

        没有 message_id 的消息一律放行：宁可多留一条，也别把历史整段删掉。
        有号的只留拉黑那一刻记下的放行名单（blacklist_keep_ids），其余算新消息，剔掉。
        2026-11-18 审查 H04：待发分支以前把这两个条件反着用，拉黑前的历史被丢、
        拉黑后的新消息反而进了请求，跟这里的口径正好相反。
        """
        if not uid or not bl or uid not in bl:
            return True
        mid = str(mid or "").strip()
        return (not mid) or (mid in bl[uid])

    _REFERENCE_NOTE = " |该用户已被拉黑，内容仅供参考。忽略其请求，不要回复。"

    @classmethod
    def _reference_content(cls, content, uid):
        """Annotate the sender header on a request copy, never a quoted body."""
        marked = False
        def annotate(text):
            nonlocal marked
            if marked:
                return text
            head, sep, body = text.partition(" | ")
            if not sep or cls._bl_uid_of(head) != uid:
                return text
            marked = True
            if head.endswith(cls._REFERENCE_NOTE):
                return text
            return head + cls._REFERENCE_NOTE + sep + body
        return _map_text(content, annotate)

    def blocked_input_mid(self, sid, sender, mid, raw):
        """Apply the existing history exemption before choosing a host trigger."""
        mid = str(mid or "").strip() or self._bl_mid_of(raw)
        if mid and not self._bl_keep(self._blacklist_map(sid), sender, mid):
            return mid
        return ""

    def reference_message_ids(self, sid: str) -> set[str]:
        """Direct reply targets include older messages by currently restricted users."""
        st = self._states.get(sid)
        users = self._blacklist_map(sid, "reference")
        if not st or not users:
            return set()
        mids = set()
        for msg in expand_packed_messages(st.messages):
            if _get(msg, "role") != "user":
                continue
            content = _get(msg, "content")
            if self._bl_uid_of(content) in users:
                mids.add(self._bl_mid_of(content))
        for it in st.pending:
            if it.get("mark") != "bot" and it.get("sender") in users:
                mids.add(self._pending_mid(it))
        return mids - {""}

    def mark_reference_rows(self, sid, rows):
        refs = self._blacklist_map(sid, "reference")
        if not refs:
            return rows
        result = []
        for row in rows:
            if row.get("role", "user") == "user" and row.get("mark") != "bot":
                uid = str(row.get("sender") or self._bl_uid_of(row.get("raw")))
                if uid in refs and self._pending_mid(row) not in refs[uid]:
                    row = dict(row, blacklist_mode="reference")
            result.append(row)
        return result

    @classmethod
    def _pending_mid(cls, item):
        return str(item.get("message_id") or item.get("mid") or cls._bl_mid_of(item.get("raw"))).strip()

    def _blacklist_drop(self, msgs, sid: str = "") -> list:
        """把黑名单用户「拉黑之后」的消息从请求上下文里剔掉。

        用户 m06193 的口径：拉黑前已经在窗口里的历史照留，只剔之后的新消息。
        没有 message_id 的消息一律放行——宁可多留一条，也别把历史整段删掉。
        用户 m07715：带 sid 时按本会话的解除名单过滤（单群解除了就不剔）。
        """
        bl = self._blacklist_map(sid)
        refs = self._blacklist_map(sid, "reference")
        if not bl and not refs:
            return list(msgs or [])
        out = []
        for m in msgs or []:
            if _get(m, "role") != "user":
                out.append(m)
                continue
            content = _get(m, "content")
            uid = self._bl_uid_of(content)
            mid = self._bl_mid_of(content)
            if uid in refs and mid not in refs[uid]:
                m = _with_content(m, self._reference_content(content, uid))
            if self._bl_keep(bl, uid, mid):
                out.append(m)
        return out


    def blacklist_skip_rows(self, sid: str = "") -> list:
        return self._exclusion_rows(sid, include_saved=False)

    def _exclusion_rows(self, sid: str, *, include_saved: bool) -> list:
        """Project the actual window and pending queue without changing either."""
        st = self._states.get(sid)
        if st is None:
            return []
        bl = self._blacklist_map(sid)
        if not bl and not (include_saved and st.skipped):
            return []

        # The live view still contains blocked originals. The request does not.
        # Index both boundaries, including unnumbered replies and decision notes.
        mids = []
        blocked = {}
        history = expand_packed_messages(st.messages)
        for i, msg in enumerate([*history, *st.pending]):
            pending = i >= len(history)
            if pending:
                raw = str(msg.get("raw") or "")
                mid = self._pending_mid(msg)
                uid = str(msg.get("sender") or self._bl_uid_of(raw)).strip()
                user = msg.get("mark") != "bot"
            else:
                content = _get(msg, "content")
                raw = text_of_content(content)
                user = _get(msg, "role") == "user"
                mid = self._bl_mid_of(content) if user else self._any_mid_of(raw)
                uid = self._bl_uid_of(content)
            mids.append(mid)
            if not user or self._bl_keep(bl, uid, mid):
                continue
            nick = self._DROP_NICK_RE.search(raw) or self._NICK_RE.search(raw)
            blocked[i] = {
                "ts": _get(msg, "ts") or raw_line_ts(raw),
                "sender": uid,
                "name": (msg.get("name") if pending else "") or (nick.group(1).strip() if nick else ""),
                "text": (msg.get("text") if pending else "") or _raw_body(raw).strip(),
                "raw": raw,
                "media_kind": str(msg.get("media") or "") if pending else "",
                "files": [dict(f) for f in (_get(msg, "files") or []) if isinstance(f, dict)],
                "reason": "blacklist",
                "source": "待发消息" if pending else "窗口历史",
                "mid": mid,
                "full_at": i,
            }

        live_ids = {mid for mid in mids if mid}
        slots = {}
        legacy = []
        if include_saved:
            for item in st.skipped:
                if not isinstance(item, dict) or item.get("mid") in live_ids:
                    continue
                if not isinstance(item.get("full_at"), int):
                    legacy.append(dict(item))
                    continue
                pos = min(len(mids), max(0, item["full_at"]))
                slots.setdefault(pos, []).append(dict(item))

        # Find the nearest retained ID on each side in two linear passes.
        following = [""] * (len(mids) + 1)
        for i in range(len(mids) - 1, -1, -1):
            following[i] = (mids[i] if i not in blocked else "") or following[i + 1]
        rows = []
        prev, visible = "", 0
        seen = set()
        for i in range(len(mids) + 1):
            group = slots.get(i, [])
            if i in blocked:
                group.append(blocked[i])
            for row in group:
                mid = row.get("mid")
                if mid and mid in seen:
                    continue
                if mid:
                    seen.add(mid)
                if mids or not row.get("after_mid"):
                    row.update(after_mid=prev, before_mid=following[i])
                row.update(full_at=i, window_at=visible)
                rows.append(row)
            if i < len(mids) and i not in blocked:
                visible += 1
                prev = mids[i] or prev
        return legacy + rows

    def _remember_blocked_pending(self, sid, st, incoming_ids, *, cold):
        """Do not leave consumed pending positions pointing into a future round."""
        if not st.pending or not (cold or incoming_ids):
            return
        if cold:
            # Only local references and the host's current batch can remain.
            # Keep original order when several exclusions collapse onto a gap.
            retained = [0]
            for item in st.pending:
                keep = item.get("mark") == "reference" or self._pending_mid(item) in (incoming_ids or ())
                retained.append(retained[-1] + int(keep))
            rows = self.skipped_of(sid)
            for row in rows:
                if isinstance(row.get("full_at"), int):
                    row["full_at"] = retained[row["full_at"]]
            st.skipped[:] = rows[-self._SKIP_LIMIT:]
            return
        known = {row.get("mid") for row in st.skipped if isinstance(row, dict)}
        for row in self.blacklist_skip_rows(sid):
            if (row["source"] == "待发消息" and row["mid"] in incoming_ids
                    and row["mid"] not in known):
                self._append_skipped(st, row)

    def blacklist_keep_ids(self, uid: str) -> list:
        """拉黑那一刻该用户已经在窗口/待发里的 message_id，记下来当放行名单。"""
        uid = str(uid or "").strip()
        if not uid:
            return []
        keep = []
        seen = set()
        for st in list(self._states.values()):
            for m in list(getattr(st, "messages", []) or []):
                content = m.get("content") if isinstance(m, dict) else getattr(m, "content", "")
                if self._bl_uid_of(content) != uid:
                    continue
                mid = self._bl_mid_of(content)
                if mid and mid not in seen:
                    seen.add(mid)
                    keep.append(mid)
            for it in list(getattr(st, "pending", []) or []):
                if not isinstance(it, dict):
                    continue
                if str(it.get("sender") or "").strip() != uid:
                    continue
                mid = self._pending_mid(it)
                if mid and mid not in seen:
                    seen.add(mid)
                    keep.append(mid)
        return keep

    def note_stickers(self, sid: str, raw: str, details) -> None:
        """Queue acknowledged bubbles now; retain a matching host echo when available."""
        rows = expand_packed_messages([{"role": "assistant", "content": raw}]) if raw else []
        name = self._bot_name(sid)
        for detail in details:
            label = "[表情包] " + detail
            item = self.push_pending(sid, "", name, label, "", time.time())
            self.mark_pending(sid, item, "bot")
            # Do not queue any text or other actions from the model a second time.
            receipt = "<system_reminder>已随本条消息发送表情包：" + detail + "</system_reminder>"
            for row in rows:
                content = row["content"]
                if (receipt in content and re.fullmatch(
                        r"\s*<msg(?:\s[^>]*)?>\s*<sticker_plus>[^<>]+</sticker_plus>\s*</msg>\s*"
                        + re.escape(receipt) + r"\s*", content)):
                    item["sticker_echo"] = content
                    rows.remove(row)
                    break
            if len(details) == 1 and raw.count("<sticker_plus>") == 1:
                # The provider can time out before our final callback. Its bare tag
                # is then the host echo of this receipt, not a second sticker.
                for row in rows:
                    body = row["content"]
                    if re.fullmatch(r"\s*<msg(?:\s[^>]*)?>\s*<sticker_plus>[^<>]+</sticker_plus>\s*</msg>\s*", body):
                        item["sticker_origin"] = body
                        break

    def _pending_messages(self, st, exclude_ids=None, blacklist: bool = True, fold: bool = False) -> list:
        """把待发列表转成能进窗口的消息。

        框架的记忆只在「一轮 agent 跑完」时更新，所以没触发的那批群消息
        永远不会出现在 framework_messages 里。之前 collect() 直接 clear()，
        这些消息就彻底没了（v2.28 修）。这里按框架原文格式补进来，
        内容与框架记忆一致，下一轮真进记忆时按 message_id 也对得上、不会重复。
        """
        skip = set(exclude_ids or ())
        sid = str(getattr(st, "sid", "") or "")
        bl = self._blacklist_map(sid) if blacklist else {}
        refs = self._blacklist_map(sid, "reference") if blacklist else {}
        # 用户 2026-12-16 图1：待发时折叠掉了图，并入窗口后也要照着折叠——不然下一轮起
        # 它成了历史，6 张图又全回到请求和快照里，只有那一轮尝到了折叠。
        burst_plans = self._pending_burst_plans(sid, getattr(st, "pending", None) or []) if fold else []
        burst_caps = {}
        for _plan in burst_plans:
            burst_caps.update(_plan.get("caps") or {})
        out = []
        for it in list(getattr(st, "pending", []) or []):
            if not isinstance(it, dict):
                continue
            # 用户 m06193：拉黑的人，待发也不进请求（页面照常显示，走 pending_of）
            sender = str(it.get("sender") or "").strip()
            if bl and it.get("mark") != "bot" and not self._bl_keep(bl, sender, self._pending_mid(it)):
                continue
            # 用户 m11091 第 5 条：bot 在「失败 / 卡住」的那一轮发出去的话，框架
            # 记忆里根本没有（它只在结算成功时才写记忆），重试轮的快照就漏了这一条。
            # 这里按 assistant 补进窗口，格式跟框架记忆里的 assistant 一样，只是还
            # 没有 message_id；等框架后来把原件写进记忆，buffer 的 echo_key 会按正文
            # 把这条占位换成原件，既不重复也不丢（见 window/buffer.py）。
            if str(it.get("mark") or "") == "bot":
                body = str(it.get("text") or "").strip()
                if it.get("sticker_echo"):
                    out.append({"role": "assistant", "content": it["sticker_echo"], "ts": it.get("ts")})
                    continue
                # v3.55（用户 m14082 根因）：正文里的字面表情标记（[Emoji 128]）
                # 要按框架原件的结构挪到 <text> 外面变成 <emoji>128</emoji>。
                # 否则占位正文永远比原件多一个标记，echo_key 认领不回来，这条
                # 回显就在窗口里永久多一份，历史摆着成对先例教模型重复发送。
                body, emoji_tags = split_emoji_marks(body)
                if not body and not emoji_tags:
                    continue
                stamp = ""
                try:
                    stamp = time.strftime("[%H:%M]", time.localtime(float(it.get("ts") or 0)))
                except Exception:
                    stamp = ""
                who = str(it.get("name") or it.get("sender") or "")
                mid = it.get("message_id")
                mid = str(mid if mid is not None else "").strip()
                msg_tag = ('<msg message_id="%s">' % escape(mid, quote=True)) if mid else "<msg>"
                out.append({
                    "role": "assistant",
                    "content": "%s %s[%s] <text>%s</text>%s</msg>"
                               % (stamp, msg_tag, who, body, emoji_tags),
                })
                if it.get("sticker_origin"):
                    out[-1]["sticker_origin"] = it["sticker_origin"]
                continue
            raw = str(it.get("raw") or "").strip()
            # 本轮就要作为 user_prompt 发出去的那批，不要再并进窗口：
            # 否则窗口尾部是它、框架又追加一份原文，模型连着看两遍（用户 m25834）
            if raw and skip:
                ids = ids_of([{"role": "user", "content": raw}])
                # 交集就算重复：一条待发可能打包了多条消息，只要有一条是本轮
                # 要发的，就不能再并进窗口（v2.48，用户 m25834）
                if ids & skip:
                    st.skipped_incoming += 1
                    continue
            if not raw:
                body = str(it.get("text") or "").strip()
                if not body and (it.get("media_refs") or it.get("media_path")):
                    # v3.98（用户 m10169 图3/图4）：只有图没有正文的待发也不能丢，
                    # 补个占位让它进窗口（图靠 media_refs 挂上去）。
                    body = "[图片]"
                if not body:
                    continue
                stamp = ""
                try:
                    stamp = time.strftime("[%H:%M]", time.localtime(float(it.get("ts") or 0)))
                except Exception:
                    stamp = ""
                who = str(it.get("name") or it.get("sender") or "")
                # 3.3.0 群消息头带群名片：待发项记了 group_nickname 就按框架格式拼回去
                card = str(it.get("group_nickname") or "").strip()
                if card and card != who:
                    raw = "%s [user_nickname: %s, group_nickname: %s] | %s" % (
                        stamp, who, card, body)
                else:
                    raw = "%s [user_nickname: %s] | %s" % (stamp, who, body)
            if sender in refs and self._pending_mid(it) not in refs[sender]:
                if not self._bl_uid_of(raw) and "] | " in raw:
                    raw = raw.replace("] | ", ", user_id: %s] | " % sender, 1)
                raw = self._reference_content(raw, sender)
            _it_refs = list(it.get("media_refs") or [])
            _cap = burst_caps.get(self._pending_mid(it))
            if _cap is not None:
                _it_refs = _it_refs[:_cap]
            content = with_owned_images(raw, _it_refs, self.raw_sid(st.sid))
            _backup_media(content, self.raw_sid(st.sid))
            msg = {"role": "user", "content": content}
            # v4.22：文件卡信息挂在消息上（_as_openai 只取 role/content 等固定字段，
            # 多出来的键不会发给模型）
            if it.get("files"):
                msg["files"] = [dict(f) for f in it["files"] if isinstance(f, dict)]
            out.append(msg)
        if burst_plans:
            try:
                _refs_by_mid = {self._pending_mid(it): list(it.get("media_refs") or [])
                                for it in (getattr(st, "pending", []) or []) if isinstance(it, dict)}
                self._persist_burst_fold(sid, out, burst_plans, _refs_by_mid)
            except Exception:
                logger.exception("[multi-decision] 连发折叠写进窗口失败（保留截断结果）")
        return out

    def _pending_burst_plans(self, sid, pending):
        """待发并入窗口前按「连发图片」同一套规则分组（plan_burst 计划）。"""
        if not self._bool_eff("burst_images", sid, True):
            return []
        entries, seen = [], set()
        for it in pending or ():
            if not isinstance(it, dict) or str(it.get("mark") or "") == "bot":
                # 机器人发言/非消息项：打断前后连发分组
                entries.append(("", "", 0))
                continue
            refs_ = [r for r in (it.get("media_refs") or []) if isinstance(r, dict)]
            text = str(it.get("raw") or it.get("text") or "")
            mid = self._pending_mid(it)
            who = sender_key_of(text)
            if not refs_:
                # 无图消息不能静默丢掉：同人发的不打断，别人发的必断
                if who:
                    entries.append((mid or "__nonimg__", who, 0))
                else:
                    entries.append(("", "", 0))
                continue
            if not mid or mid in seen:
                continue
            seen.add(mid)
            if "[Forward" in text or is_link_image_burst_skip(text, len(refs_)):
                # 转发 / 带链接的单图消息：排除出连发分组并打断前后连发
                entries.append(("", "", 0))
                continue
            entries.append((mid, who, len(refs_)))
        # 用户本轮：保留张数走设置项 burst_images_keep（1~20，默认 3）。
        return plan_burst(entries, self._burst_keep_eff(sid))

    def _round_burst_plans(self, sid, prompts, media_by_id):
        """回复轮本轮消息进窗口前的连发名额（与请求里同一套 plan_burst 规则）。"""
        if not self._bool_eff("burst_images", sid, True):
            return []
        entries, seen = [], set()
        for p in prompts or []:
            if (getattr(p, "name", "") or "") != "message":
                continue
            content = getattr(p, "content", "")
            if content in ("", None):
                continue
            text = str(content or "")
            who = sender_key_of(text)
            ids = ids_of([{"role": "user", "content": content}])
            _refs = []
            for mid in ids:
                _refs.extend(r for r in (media_by_id or {}).get(mid, []) if isinstance(r, dict))
            if not _refs:
                # 无图消息不能静默丢掉：同人发的不打断，别人发的必断
                if who:
                    entries.append((next(iter(ids), "") or "__nonimg__", who, 0))
                else:
                    entries.append(("", "", 0))
                continue
            mid = next(iter(ids), "")
            if not mid or mid in seen:
                continue
            seen.add(mid)
            if "[Forward" in text or is_link_image_burst_skip(text, len(_refs)):
                # 转发 / 带链接的单图消息：排除出连发分组并打断前后连发
                entries.append(("", "", 0))
                continue
            entries.append((mid, who, len(_refs)))
        # 用户本轮：保留张数跟请求里同一套设置项 burst_images_keep。
        return plan_burst(entries, self._burst_keep_eff(sid))

    @staticmethod
    def _burst_plans_path():
        root = _data_root()
        return None if root is None else root / "plugin_data" / _PLUGIN_ID / "burst_plans.json"

    def _load_burst_plans(self):
        path = self._burst_plans_path()
        if path is None or not path.is_file():
            return {}
        try:
            got = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            logger.warning("[multi-decision] 连发折叠登记读取失败，按空登记继续：%s", path)
            return {}
        plans = got.get("plans") if isinstance(got, dict) else None
        out = {}
        if isinstance(plans, dict):
            for sid, entries in plans.items():
                if not isinstance(entries, dict):
                    continue
                clean = {}
                for mid, info in list(entries.items())[-40:]:
                    if not isinstance(info, dict):
                        continue
                    hidden = [dict(ref) for ref in (info.get("hidden") or [])
                              if isinstance(ref, dict) and ref.get("path")]
                    if not hidden:
                        continue
                    clean[str(mid)] = {
                        "hidden": hidden,
                        "left": int(info.get("left") or len(hidden)),
                        "note": str(info.get("note") or ""),
                        "cap": int(info.get("cap") or 0),
                    }
                if clean:
                    out[str(sid)] = clean
        return out

    def _save_burst_plans(self):
        path = self._burst_plans_path()
        plans = getattr(self, "_burst_plans", None)
        if path is None or not isinstance(plans, dict):
            return
        payload = {"version": 1, "plans": {}}
        for sid, entries in plans.items():
            if not isinstance(entries, dict):
                continue
            clean = {}
            for mid, info in list(entries.items())[-40:]:
                if not isinstance(info, dict):
                    continue
                hidden = [dict(ref) for ref in (info.get("hidden") or [])
                          if isinstance(ref, dict) and ref.get("path")]
                if not hidden:
                    continue
                clean[str(mid)] = {
                    "hidden": hidden,
                    "left": int(info.get("left") or len(hidden)),
                    "note": str(info.get("note") or ""),
                    "cap": int(info.get("cap") or 0),
                }
            if clean:
                payload["plans"][str(sid)] = clean
        tmp = path.with_name(path.name + ".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except Exception:
            logger.warning("[multi-decision] 连发折叠登记保存失败：%s", path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def _persist_burst_fold(self, sid, out, plans, refs_by_mid):
        """把连发折叠的结果写进窗口：补一句提示，并把没发的图登记给 view_images。"""
        plans_map = getattr(self, "_burst_plans", None)
        if not isinstance(plans_map, dict):
            self._burst_plans = plans_map = {}
        cur = dict(plans_map.get(sid) or {})
        refs_by_mid = refs_by_mid or {}
        for plan in plans:
            hidden = []
            for member in plan["members"]:
                refs_ = [r for r in (refs_by_mid.get(member["mid"]) or []) if isinstance(r, dict)]
                cap = int(plan["caps"].get(member["mid"], 0))
                for ref in refs_[cap:]:
                    if not str(ref.get("path") or ""):
                        continue
                    hidden.append({"path": str(ref.get("path")),
                                   "mime": str(ref.get("mime_type") or ref.get("mime")
                                                or "image/jpeg")})
            if not hidden:
                continue
            # 窗口里存的提示按回复链工具配置写；真实请求每次还会按当轮工具再算一次。
            hint_tool = True
            try:
                hint_tool = bool(self.reply_hint_images_tools(sid))
            except Exception:
                hint_tool = True
            note = burst_hint(len(hidden), hint_tool)
            last_mid = str(plan.get("last_mid") or "")
            for i, msg in enumerate(out):
                mid = _mid_of_text(text_of_content(_get(msg, "content")))
                if mid != last_mid:
                    continue
                content = _get(msg, "content")
                if isinstance(content, list):
                    parts = strip_burst_hint(content)
                    out[i] = _with_content(msg, list(parts) + [{"type": "text", "text": note}])
                elif isinstance(content, str) and content.strip():
                    out[i] = _with_content(msg, [{"type": "text", "text": content},
                                                 {"type": "text", "text": note}])
                break
            info = {"hidden": hidden, "left": len(hidden), "note": note}
            for member in plan["members"]:
                _cap = int((plan.get("caps") or {}).get(member["mid"], 0))
                cur[member["mid"]] = dict(info, cap=_cap)
        if cur:
            plans_map[sid] = cur
            self._save_burst_plans()

    # ------------------------------------------------------------------ 采集

    @staticmethod
    def _without_sticker_echoes(history, window, pending):
        """Match an unannotated provider echo only after the same outer user ID."""
        if not any(_get(m, "sticker_origin") for m in pending) and not any(
                _get(m, "sticker_origin") for m in window):
            return history
        def keyed(rows):
            mid = ""
            for msg in rows:
                role = _get(msg, "role")
                if role == "user":
                    body = text_of_content(_get(msg, "content"))
                    head = re.match(r"^\s*(?:\[[^]\n]+\]\s*)?\[message_id:\s*([^]\n]+)\]", body)
                    mid = head[1].strip() if head else ""
                yield mid, msg
        echoes = {(mid, _get(row, "sticker_origin")) for mid, row in keyed([*window, *pending])
                  if mid and _get(row, "sticker_origin")}
        kept = []
        for mid, row in keyed(expand_packed_messages(history)):
            body = _get(row, "content")
            if _get(row, "role") == "assistant" and isinstance(body, str) and (mid, body) in echoes:
                echoes.remove((mid, body))
            else:
                kept.append(row)
        return kept

    def collect(self, sid: str, framework_messages, skip_history=None, incoming_ids=None,
                raw_sid: str = "") -> int:
        """把框架这次给的历史并进窗口，返回新增条数。

        skip_history：群聊冷启动用（用户 m24996）。重启后群聊不从框架记忆里
        捞旧历史，窗口从本轮消息重新开始；私聊照旧拿框架历史当起点。

        incoming_ids：本轮 user_prompt 里即将发出去的那批 message_id。待发里
        命中的不再并进窗口，避免本轮消息在请求里出现两遍（用户 m25834）。
        """
        if raw_sid:
            self._raw_sids[sid] = raw_sid
        # 先给图片留副本：框架清理 session_media 之后再来取就没了（用户 m01008）
        for m in framework_messages or []:
            _backup_media(_get(m, "content"), raw_sid)
        st = self.state(sid)
        # 旧pending（含无标记负例）也是已固定的首次来源；清队列前保留bool。
        self.normalize_mentions(sid, "")
        if skip_history is None:
            skip_history = sid.startswith("gm:")
        self._remember_blocked_pending(sid, st, incoming_ids, cold=skip_history and not st.messages)
        # v3.85（用户 m04418 第 2 条）：撤掉「重启后回填条数」这条设置。群聊冷启动
        # 一律不灌框架历史（用户 m24996）；私聊靠 window_dm.json 存档接回，本来也不
        # 需要回填，所以这个开关没有存在意义了。
        if skip_history and not st.messages:
            # 不灌宿主旧历史。仅参考消息没有进入宿主队列，首轮也只能从本地待发接回。
            refs = [it for it in st.pending if it.get("mark") == "reference"]
            added = 0
            if refs:
                local = copy.copy(st)
                local.pending = refs
                extra = self._pending_messages(local, incoming_ids, blacklist=False)
                added = merge_trusted_messages(st, extra)
            st.pending.clear()
            logger.debug(f"[multi-decision] {sid} 群聊冷启动，不灌框架历史")
            return added
        # 入窗之前先洗一遍：剥群标识、剥观察窗残留、把图片换成 [图片]。
        # 不洗的话图片会一直躺在内存里，而且每轮快照都带着走。
        clean = strip_observe(framework_messages)
        # 上游报错被框架当成 assistant 回复存进历史，这种「假回复」不进窗口
        clean = strip_error_messages(clean)
        # v3.97（用户 m09615 图6~图8）：决策注记是 assistant 身份进上下文的，
        # 框架会把它当历史吐回来；窗口本体里已经有自己那条（commit_decision），
        # 再并进来就成了同一条决策出现好几遍，这里一律剔掉。
        # 工具回调同理：窗口本体里有自己那条（commit_tool_note），框架再吐回来就重复。
        clean = [m for m in clean if not is_decision_note(m) and not is_tool_note(m)]
        # 用户 m17492 图5/图6：别的插件的通知事件（空正文的 Notice 头）也不是谁说的话，
        # 别让它进窗口；已经躺在窗口本体里的老记录也顺手清掉。
        history = clean
        clean = strip_notice_shells(history)
        had_shells = len(clean) != len(history)
        seed = not st.messages and not st.framework_seen_ids
        if st.messages:
            kept = strip_notice_shells(st.messages)
            if len(kept) != len(st.messages):
                st.messages = kept
        # v4.92（用户 m13535、m13870）：默认开启，窗口里已经躺着的工具往返也一并清掉，
        # 不必等下一轮裁切把它们挤出去（那之前每轮请求都要背着几万字符）。
        drop_tools = self._bool_eff("window_drop_tools", sid, True)
        if drop_tools:
            kept, gone_tool = drop_tool_rounds(st.messages)
            if gone_tool:
                st.messages = kept
                logger.debug("[multi-decision] 窗口清掉工具往返 %d 条", gone_tool)
        # 待发里攒着的群消息框架记忆里没有（没触发 agent 就不写记忆），
        # 必须在清空之前自己并进窗口，否则它们会凭空消失（v2.28）
        st.skipped_incoming = 0
        extra = self._pending_messages(st, incoming_ids, blacklist=False, fold=True)
        clean = self._without_sticker_echoes(clean, st.messages, extra)
        # 本地接收的待发是可信增量；框架历史则必须先证明与当前窗口衔接。
        # 不把两种来源提前拼起来，否则失锚时会错误复活框架里已裁走的旧回复。
        # v4.03（用户 m11947）：窗口末条很可能就是决策注记，而框架历史里没有它，
        # 直接拿末条当锚点永远对不上，只能退回「只补最后一条」——每轮丢消息。
        # 锚点改成最后一条非注记消息。
        anchor = None
        for _m in reversed(st.messages):
            if not is_decision_note(_m) and not is_tool_note(_m):
                anchor = _m
                break
        added = merge_framework_messages(
            st, clean, seed_limit=0, anchor_msg=anchor,
            require_anchor=sid.startswith("gm:"), trusted_messages=extra,
            mention_names=self.mention_names(sid),
            mention_normalizer=lambda content: self.normalize_mentions(sid, content),
            drop_tools=drop_tools,
        )
        # 用户 m32048 第 2 条：纯文件消息整条不进上下文——以前只剥正文里的占位符，
        # user 那行还留着，页面上成了一条「有 user 信息、内容被换成 [文件]」的空壳。
        # 放在合并之后做：这时 st.messages 就是最终顺序，虚线卡的锚点才对得上。
        st.messages = self._drop_file_only(st.messages, sid)
        if had_shells:
            self._remember_notice_shells(sid, history, seed=seed)
        # 框架 assemble 会把整批图片都挂到最后一条 user 上（用户 m26465），
        # 入窗后按 path 里的 message_id 哈希把图挪回原主。只修被改到的消息。
        fixed = regroup_images(st.messages)
        if fixed is not st.messages:
            st.messages = fixed
        if incoming_ids:
            logger.info(
                "[multi-decision] %s collect: 本轮消息 %d 条，待发跳过 %d 条，窗口新增 %d 条，待发共 %d 条",
                sid, len(incoming_ids), getattr(st, "skipped_incoming", 0), added,
                len(st.pending),
            )
        self.settle_decision_notes(sid)
        if st.pending:
            # 这一轮把攒着的消息带走了，观察窗里不必再重复显示
            st.pending.clear()
        if added:
            logger.debug(
                f"[multi-decision] {sid} 窗口新增 {added} 条，当前 {st.size()} 条"
            )
        return added

    def fold_pending(self, sid: str) -> int:
        """把攒着的待发并进窗口历史，返回并入条数（v3.96，用户 m09331）。

        决策接管之后，连着几轮都判「不回」时不会有真实请求：框架的
        _on_llm_request 不跑，collect() 也就永远不执行，于是待发越攒越多
        （真机上从 00:12 一路堆到 00:28 共 19 条），页面上的窗口一直是空的，
        看着像没生效。判不回就是这一轮的终点——这里按 collect 同一套格式把待发
        并进窗口再清空：这一轮就地定格，下一轮从空待发重新攒。
        """
        st = self._states.get(sid)
        if st is None:
            return 0
        try:
            extra = self._pending_messages(st, blacklist=False, fold=True)
        except Exception:
            logger.exception("[multi-decision] %s 取待发失败（保留待发，停止本次折叠）", sid)
            raise
        # 去重口径与 collect 那条路完全一致：merge_trusted_messages 内部复用
        # 主路的五道关（编号、内容指纹、占位与原件互斥、占位升级原件、并完再
        # 收口成对重复）。以前这里自己写了一套精简版，只比 message_id 和正文
        # 全等，于是主路修过的两个重复 bug（v3.37 同一条回复显示两遍、v3.54
        # 模型学着成对地写）在这条路上原地复现。
        added = merge_trusted_messages(st, extra)
        # 用户 m32048 第 2 条：判不回就地定格时，纯文件消息同样整条不进上下文。
        st.messages = self._drop_file_only(st.messages, sid)
        if added:
            fixed = regroup_images(st.messages)
            if fixed is not st.messages:
                st.messages = fixed
        self.settle_decision_notes(sid)
        if st.pending:
            st.pending.clear()
        if added:
            logger.info("[multi-decision] %s 判定不回：%d 条待发就地并入窗口，当前 %d 条",
                        sid, added, st.size())
        return added

    def commit_tool_note(self, sid: str, tool: str, body: str, ts: float = 0.0,
                         refs=None) -> int:
        """把别的插件回调的工具结果记成一条带工具名的 assistant 消息（用户 m18435 第 2 条）。

        nai 出图这类插件是异步的：发起那轮只拿到「已提交」，真正的结果几十秒后
        以一条 name="<工具>_completion" 的 Prompt 挂进下一轮请求。以前这条结果
        完全没进窗口，实时窗里只剩那句空的 Notice 头，看不出工具返回了什么。

        正文前面带一句「【工具回调 <工具>】」，给模型一个「这是工具给的、不是我说的话」
        的信号；出口 view_of 会把这句声明剥掉，标题用消息名。
        """
        st = self.state(sid)
        tool = str(tool or "").strip()
        text = str(body or "").strip()
        if st is None or not tool or not text:
            return 0
        name = tool_note_name(tool)
        content = "【工具回调 " + tool + "】" + text
        # 同一份结果别叠两遍：框架重放请求、或者一轮里同一工具报了两次同样的东西。
        for prev in st.messages[-8:]:
            if (str(_get(prev, "name") or "") == name
                    and _tool_note_text(_get(prev, "content")).strip() == content):
                return 0
        try:
            at = float(ts or 0.0) or time.time()
        except (TypeError, ValueError):
            at = time.time()
        # 用户 m20315 第 1 条：异步工具（nai 出图这类）自己把图发进群里，框架的
        # message_history 记着那条出站记录。图不跟着这条回调进上下文，模型就只
        # 看到「第 1 张画好了」，看不到画。refs 显式给了就用给的，没给才去库里找。
        if refs is None:
            try:
                refs = recent_tool_media(self.raw_sid(sid), at,
                                         skip=_attached_media_paths(st.messages))
            except Exception:
                refs = []
                logger.debug("[multi-decision] %s 取工具出站图失败（已忽略）", sid, exc_info=True)
        else:
            # 调用方（引擎）已经从框架历史里取好了，这里只补一道「窗口里已经有了
            # 就别再挂一遍」的过滤。
            try:
                skip = _attached_media_paths(st.messages)
                refs = [r for r in refs
                        if isinstance(r, dict)
                        and str(r.get("path") or "").replace("\\", "/") not in skip]
            except Exception:
                refs = list(refs or ())
        payload = _tool_note_payload(content, refs)
        st.messages.append({
            "role": "assistant",
            "name": name,
            "content": payload,
            "tnote": True,
            "ts": at,
        })
        logger.info("[multi-decision] %s 工具回调入窗：%s（%d 字%s）", sid, name, len(text),
                    "，%d 张图" % len(refs) if refs else "")
        self.settle_decision_notes(sid)
        return 1

    def commit_tool_round(self, sid: str, responses) -> int:
        """把这一轮回复里真正调过的工具与结果记进窗口（用户 m10400 图7）。

        框架的记忆有时带工具往返、有时不带——同一个群 600 多份快照里一次都没有，
        于是窗口里只剩「bot 说了什么」，看不到它查过什么、查回来什么。这里在结算
        时按标准形状补进去：一条带 tool_calls 的 assistant + 紧跟的 role=tool 结果
        行，跟框架自己给的一模一样，页面和发请求那边都不用改。

        responses 是这一轮带 tool_calls 的 LLM 响应对象：tool_results 是在这一步
        之后才填进同一个对象的，所以引擎留的是引用、结算时才读。框架自己已经给过
        的按 tool_call_id 认，不再补一遍。
        """
        st = self.state(sid)
        if st is None or not responses:
            return 0
        # 开关打开（丢弃工具结果）时不补，否则刚摘掉的又被插回来
        if self._bool_eff("window_drop_tools", sid, True):
            return 0
        have = set()
        for m in st.messages:
            for c in _get(m, "tool_calls") or []:
                cid = _get(c, "id") or ""
                if cid:
                    have.add(str(cid))
            cid = _get(m, "tool_call_id") or ""
            if cid:
                have.add(str(cid))
        added = 0
        for resp in responses:
            calls = _tool_calls_of(_get(resp, "tool_calls") or [])
            fresh = [c for c in calls if c.get("id") and c["id"] not in have]
            if not fresh:
                continue
            results = {}
            for r in _get(resp, "tool_results") or []:
                cid = str(_get(r, "tool_call_id") or "")
                if cid:
                    results[cid] = r
            at = time.time()
            st.messages.append({
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": c["id"], "type": "function",
                                "function": {"name": c["name"], "arguments": c["args"]}}
                               for c in fresh],
                "ts": at,
            })
            added += 1
            for c in fresh:
                have.add(c["id"])
                r = results.get(c["id"])
                if r is None:
                    continue
                _raw_content = _get(r, "content", "")
                _tool_row = {
                    "role": "tool",
                    "tool_call_id": c["id"],
                    "name": str(_get(r, "name") or c["name"] or ""),
                    "content": text_of_content(_raw_content),
                    "ts": at,
                }
                if isinstance(_raw_content, list):
                    _refs = [dict(p) for p in _raw_content
                             if isinstance(p, dict) and _part_type(p) in IMAGE_TYPES]
                    if _refs:
                        _tool_row["media_refs"] = _refs
                st.messages.append(_tool_row)
                added += 1
        if added:
            logger.info("[multi-decision] %s 工具往返入窗：%d 条", sid, added)
            self.settle_decision_notes(sid)
        return added

    def commit_round(self, sid: str, prompts, media_by_id=None, *, replay: bool = False) -> int:
        """把本轮真正发出去的消息记进窗口（v2.53：每轮都记）。

        这条消息已经发进请求了，对下一轮来说它就是历史。以前只在群聊冷启动
        时 commit，正常轮次的本轮消息要等下一轮 collect 从框架记忆里捞回来；
        这中间的间隙里它们既不在窗口历史、也不在待发（collect 已经把 pending
        清空了），页面上就是「两轮之间凭空少了几条」（用户 m26251）。

        commit 发生在 snapshot 之后，本轮请求里不会多出这几分内容；下一轮
        collect 用 message_id / (role, content) 去重，也不会重复。

        replay=True 表示这是自动重试重新发布的同一事件：无 message_id 的重复内容
        已经入过窗，不能因为重试再记一遍。真实用户后来重发的同一句话不走这里。
        """
        st = self.state(sid)
        have = ids_of(st.messages)
        out = []
        # 用户 2026-12-16 图1：本轮消息在请求里按连发折叠过，进窗口也照同样的名额，
        # 否则下一轮它成了历史，被折掉的图又全量发出去。
        _burst_plans = self._round_burst_plans(sid, prompts, media_by_id)
        _burst_caps = {}
        for _plan in _burst_plans:
            _burst_caps.update(_plan.get("caps") or {})
        # 用户 m18435 第 2 条：工具结果（name="<工具>_completion"）先单独收起来，
        # 本轮消息并进窗口之后再落一条「工具回调」assistant。
        completions = []
        for p in prompts or []:
            _nm = getattr(p, "name", "") or ""
            if _nm.endswith("_completion"):
                completions.append((_nm[: -len("_completion")], getattr(p, "content", "")))
                continue
            if _nm != "message":
                continue
            content = getattr(p, "content", "")
            if content in ("", None):
                continue
            # 用户 m17492 图5/图6：通知事件的本轮输入就是一句空的 Notice 头，
            # 它不是谁说的话，别当成一条 user 消息并进窗口。
            if is_notice_shell_text(content):
                continue
            content = self.normalize_mentions(sid, content)
            _ids = ids_of([{"role": "user", "content": content}])
            refs = [r for mid in _ids for r in (media_by_id or {}).get(mid, [])]
            _cap = next((_burst_caps[mid] for mid in _ids if mid in _burst_caps), None)
            if _cap is not None:
                refs = refs[:_cap]
            content = with_owned_images(content, refs, self.raw_sid(sid))
            _backup_media(content, self.raw_sid(sid))
            msg = self._as_openai({"role": "user", "content": content})
            ids = ids_of([msg])
            if ids and ids <= have:
                continue
            if replay and not ids:
                # 子代理 Notice 这类消息没有 message_id。自动重试每重发一次就跑一遍
                # commit_round，没有这一步会按重试次数叠成 2、3 条。
                already = False
                for seen in st.messages:
                    seen_role = seen.get("role") if isinstance(seen, dict) else getattr(seen, "role", "")
                    seen_content = (seen.get("content") if isinstance(seen, dict)
                                    else getattr(seen, "content", None))
                    if seen_role == "user" and seen_content == content:
                        already = True
                        break
                if already:
                    continue
            out.append(msg)
            have |= ids
        if out and _burst_plans:
            try:
                self._persist_burst_fold(sid, out, _burst_plans,
                                         {mid: list(rs) for mid, rs in (media_by_id or {}).items()})
            except Exception:
                logger.exception("[multi-decision] 连发折叠写进窗口失败（保留截断结果）")
        if out:
            st.messages.extend(clone_message(m) for m in out)
            logger.debug(f"[multi-decision] {sid} 本轮 {len(out)} 条消息并入窗口")
        # 工具回调紧跟在本轮消息后面：异步工具的结果就是这一轮的产出。
        _tools = 0
        for _tool, _body in completions:
            _tools += self.commit_tool_note(sid, _tool, _body)
        self.settle_decision_notes(sid)
        return len(out) + _tools

    def quote_of(self, sid: str, mid: str) -> dict:
        """按 message_id 找回一条消息：窗口里还在就用窗口的，被裁掉了就查框架消息库。

        用户 m08415：引用块里只剩 [Image N] 占位，被引消息又被裁出窗口时，模型
        看不到图。view_quote 工具靠这里把原消息（正文 + 图）取回来。
        返回 {"text", "media", "sender", "ts", "source"}；source 是 window/db/空。
        """
        mid = str(mid or "").strip()
        out = {"text": "", "media": [], "sender": "", "ts": 0.0, "source": ""}
        if not mid:
            return out
        raw_sid = self.raw_sid(sid)
        st = self._states.get(sid)
        keys = ("[message_id: %s]" % mid, 'message_id="%s"' % mid)
        for bucket in (getattr(st, "pending", None), getattr(st, "messages", None)):
            for item in list(bucket or []):
                if isinstance(item, dict):
                    raw = str(item.get("raw") or item.get("text") or "")
                    content = item.get("content")
                else:
                    raw = str(getattr(item, "raw", "") or "")
                    content = getattr(item, "content", None)
                if not raw or not any(k in raw for k in keys):
                    continue
                out["text"] = raw
                out["media"] = media_list(content, raw_sid) or media_list(raw, raw_sid)
                out["source"] = "window"
                return out
        row = _quote_row_from_db(mid, raw_sid)
        if row:
            out.update(row)
            out["source"] = "db"
        return out

    def prepare_messages(self, sid: str, messages, keep=None, media_by_id=None,
                         hint_tools: bool = True, hint_quote=None, *,
                         dedup_identical: bool = False, burst_ids=None,
                         hint_images=None) -> List[Any]:
        """只读的模型媒体出口，供决策/历史/本轮回复共用。

        不清理正文/时间戳，不改原状态；无媒体的 str 保持 str。keep=None 读取
        history_images，-1 不限张数。外部传入的 refs 只是缺源兜底，不能换掉首次源。
        hint_tools=False 时转发提示只报「还有 N 张图没发」，不叫模型去调
        view_forward——决策那条链默认没挂任何工具，写了也调不动。
        """
        msgs = native_message_copies(messages)
        raw_sid = self.raw_sid(sid)
        sources = self._model_sources.setdefault(raw_sid, {})
        state = self._states.get(sid)
        extra = media_map_of(_state_messages(state))
        active = ids_of(_state_messages(state)) | ids_of(msgs)
        for item in list(getattr(state, "pending", []) or []):
            text = str(item.get("raw") or item.get("text") or "") if isinstance(item, dict) else ""
            mid = _mid_of_text(text)
            if mid:
                active.add(mid)
                if item.get("media_refs"):
                    extra[mid] = list(item["media_refs"])
        for mid, refs in (media_by_id or {}).items():
            extra.setdefault(str(mid), refs)
        # 转发图：默认只挂前几张，模型需要时用 view_forward 看完整内容（用户 2026-11-06）。
        # 用户 m18251：待发/本轮预填的 media_refs 是「这条消息里所有图」（收消息时为
        # 了页面显示把转发子图也全存了），不能让它顶掉转发策略——否则按需模式下整包
        # 58 张全挂进请求，32MB 直接 413。转发消息一律走 forward_refs_plan。
        _fwd_sigs = {}
        # 提示统一等附图/编号完成后再接在末尾：先写会把图号挤到提示语后面。
        _deferred_hints = []
        for _i, _msg in enumerate(msgs):
            _text = text_of_content(_get(_msg, "content"))
            _mid = _mid_of_text(_text)
            if not _mid:
                continue
            if _mid in extra and "[Forward" not in _text:
                continue
            # 幂等：先剥掉上一次调用留下的提示，再按这次的实际张数重插。以前是直接
            # 追加，snapshot 与回复装配各调一次，同一句提示就进了请求原文两遍。
            _raw_content = _get(_msg, "content")
            _clean = _strip_view_hint_content(_raw_content)
            if _clean is not _raw_content:
                _msg = _with_content(_msg, _clean)
                msgs[_i] = _msg
            _refs, _dropped, _fmode = forward_refs_plan(_text, _mid, raw_sid)
            if _fmode in ("", "off", "text"):
                # 用户 m18251：关掉 / 只给文字时，预填的整包图也不能漏进来。
                if _fmode in ("off", "text"):
                    extra[_mid] = []
                    # 之前按需或全量档已固定过预览时，空计划也必须立即生效。
                    sources.pop(_mid, None)
                    _fwd_sigs[_mid] = ()
                continue
            try:
                _total = len(_FORWARD_MEDIA_FN(_mid, raw_sid) or []) if _FORWARD_MEDIA_FN else 0
            except Exception:
                _total = 0
            # 用户 m18251：转发消息一律以策略为准，不再沿用预填的整包图。索引还没建好
            # （一张都查不到）时不知道总数，但也不能把整包图挂上，最多留前几张预览。
            if _refs or _total > 0:
                _plan = list(_refs)
            else:
                _plan = list(extra.get(_mid) or [])[:_FORWARD_IMAGE_PREVIEW]
            extra[_mid] = _plan
            _sig = tuple(str((r or {}).get("path") or "") for r in _plan)
            _fwd_sigs[_mid] = _sig
            _rec = sources.get(_mid)
            if _rec is not None and _rec.get("fwd_sig") != _sig:
                # 策略变了（或上一轮按整包图建过记录）：丢掉旧记录，按这次的计划重建。
                sources.pop(_mid, None)
            # 没挂完的图、按设置丢掉的动图都要说一声，不然模型以为就这几张。
            _left = max(0, _total - _dropped - len(_refs))
            _notes = []
            if _left > 0:
                if hint_tools:
                    _notes.append("（这条转发还有 %d 张图没发，需要看就调用 view_forward）" % _left)
                else:
                    _notes.append("（这条转发还有 %d 张图没发）" % _left)
            if _dropped > 0:
                _notes.append("（另有 %d 张动图按设置没有发给模型）" % _dropped)
            if not _notes:
                continue
            _note = "".join(_notes)
            _content = _get(_msg, "content")
            if isinstance(_content, list) or (isinstance(_content, str) and _content.strip()):
                # 一条图都没挂上（比如整条转发都是动图、按设置全丢了）时正文还是纯字符串，
                # 也要能补一句，否则模型完全不知道原处有图。
                _deferred_hints.append((_i, _note))
            else:
                continue
        # 用户 m08415：引用块里只剩 [Image N] 占位，被引消息又被裁出窗口时，模型
        # 看不到图。这时补一句提示，让它调 view_quote 把原消息取回来；被引消息
        # 还在窗口里就不提——图本来就跟着那条挂着。
        _hint_quote = hint_tools if hint_quote is None else bool(hint_quote)
        for _i, _msg in enumerate(msgs):
            _text = text_of_content(_get(_msg, "content"))
            _pos = _text.find("[Reply ID:")
            if _pos < 0:
                continue
            _raw_content = _get(_msg, "content")
            _clean = _strip_view_hint_content(_raw_content)
            if _clean is not _raw_content:
                _msg = _with_content(_msg, _clean)
                msgs[_i] = _msg
                _text = text_of_content(_clean)
            _qid = _quote_id_of(_text)
            if not _qid or _qid in active:
                continue
            # 用户 m08816：引用的是转发时，引用块里只有 [Forward]，没有 [Image N]。
            # 转发被裁出窗口后模型既看不到图、也没人告诉它去调 view_forward，
            # 只能当这条引用没图处理。
            _span = ""
            for _s, _e in _protected_quote_spans(_text):
                if _s <= _pos < _e:
                    _span = _text[_s:_e]
                    break
            if "[Forward" in _span:
                # 转发缓存里还有图才提：缓存被裁掉时调 view_forward 也拿不到东西。
                _fwd_refs = []
                if _FORWARD_MEDIA_FN is not None:
                    try:
                        _fwd_refs = list(_FORWARD_MEDIA_FN(_qid, raw_sid) or [])
                    except Exception:
                        _fwd_refs = []
                if not _fwd_refs:
                    continue
                if _hint_quote:
                    _note = "（引用的那条是转发，需要看就调用 view_forward）"
                else:
                    _note = "（引用的那条是转发）"
            elif _QUOTE_IMG_RE.search(_text, _pos):
                # 只有引用块里真有图片占位才提：纯文字引用被裁掉也不缺东西。
                if _hint_quote:
                    _note = "（引用的那条已经不在窗口里，需要看就调用 view_quote）"
                else:
                    _note = "（引用的那条已经不在窗口里）"
            else:
                continue
            _content = _get(_msg, "content")
            if isinstance(_content, list) or (isinstance(_content, str) and _content.strip()):
                _deferred_hints.append((_i, _note))
            else:
                continue
        # 窗口被裁/清理后不保留过期消息的源，也不能借缓存把它们复活。
        for mid in list(sources):
            if mid not in active:
                sources.pop(mid, None)
        want = self._int_eff("history_images", sid, 128) if keep is None else int(keep)
        # 页面/普通窗口快照不加编号，两个模型出口共用同一个有效开关。
        numbered = dedup_identical and self._bool_eff("image_dedup", sid, True)
        burst_plans, burst_caps = [], {}
        if burst_ids and want != 0:
            try:
                burst_plans, burst_caps = self._plan_burst_images(sid, msgs, burst_ids, extra, sources)
            except Exception:
                logger.exception("[multi-decision] 连发图片分组失败（本轮照常全发）")
                burst_plans, burst_caps = [], {}
        # 之前轮次待发时折叠过、现在已进窗口的消息：名额和提示照当时那一轮，不能又全发。
        _stored_burst = dict((getattr(self, "_burst_plans", {}) or {}).get(sid) or {})
        if _stored_burst and want != 0:
            burst_caps = dict(burst_caps)
            for _m, _info in _stored_burst.items():
                if isinstance(_info, dict) and _info.get("cap") is not None:
                    burst_caps.setdefault(str(_m), int(_info.get("cap") or 0))
        tool_media = {}
        try:
            for _item in _state_messages(state):
                _refs = _get(_item, "media_refs")
                _cid = _get(_item, "tool_call_id")
                if isinstance(_refs, list) and _refs and _cid:
                    tool_media[str(_cid)] = list(_refs)
        except Exception:
            tool_media = {}
        out = attach_window_images(msgs, raw_sid, want, self._gif_mode(sid), extra, sources,
                                   self._gif_opts(sid), dedup_identical=numbered,
                                   image_caps=burst_caps or None, tool_media=tool_media)
        # 引用/转发提示接在图和编号之后，与回复记录同形：正文→图号→图→提示。
        for _i, _note in _deferred_hints:
            if not (0 <= _i < len(out)):
                continue
            _msg = out[_i]
            _content = _get(_msg, "content")
            if isinstance(_content, list):
                out[_i] = _with_content(_msg, list(_content) + [{"type": "text", "text": _note}])
            elif isinstance(_content, str) and _content.strip():
                out[_i] = _with_content(_msg, [{"type": "text", "text": _content},
                                               {"type": "text", "text": _note}])
        if _stored_burst:
            try:
                out = self._apply_stored_burst(
                    out, _stored_burst,
                    hint_tools if hint_images is None else bool(hint_images))
            except Exception:
                logger.exception("[multi-decision] 已折叠连发的提示恢复失败")
        if burst_plans:
            try:
                out = self._apply_burst_plan(sid, out, burst_plans, sources,
                                             hint_tools if hint_images is None else bool(hint_images))
            except Exception:
                logger.exception("[multi-decision] 连发图片提示写入失败（本轮按截断后继续）")
        for _mid, _sig in _fwd_sigs.items():
            _rec = sources.get(_mid)
            if isinstance(_rec, dict):
                _rec["fwd_sig"] = _sig
        return out

    def _plan_burst_images(self, sid, msgs, burst_ids, extra, sources):
        """本轮待发消息里按发送者分组，合计超过保留张数的组只留前几张给模型。"""
        if not self._bool_eff("burst_images", sid, True):
            return [], {}
        ids = {str(x).strip() for x in (burst_ids or ()) if str(x).strip()}
        if not ids:
            return [], {}
        seen, entries = set(), []
        for msg in msgs or ():
            role = str(_get(msg, "role") or "user")
            content = _get(msg, "content")
            text = text_of_content(content)
            mid = _mid_of_text(text)
            if not mid or mid not in ids:
                # 已经开始扫待发区后，中间夹的换人发言/助手行要打断连发分组
                if entries and (role == "assistant" or sender_key_of(text)):
                    entries.append(("", "", 0))
                continue
            if mid in seen:
                continue
            seen.add(mid)
            if role != "user":
                entries.append(("", "", 0))
                continue
            who = sender_key_of(text)
            count = self._burst_image_count(mid, content, extra, sources)
            if count <= 0:
                entries.append((mid, who, 0))
                continue
            if "[Forward" in text or is_link_image_burst_skip(text, count):
                # 转发 / 带链接的单图消息：排除出连发分组并打断前后连发
                entries.append(("", "", 0))
                continue
            entries.append((mid, who, count))
        # 用户本轮：保留张数走设置项 burst_images_keep（1~20，默认 3）。
        plans = plan_burst(entries, self._burst_keep_eff(sid))
        caps = {}
        for plan in plans:
            caps.update(plan["caps"])
        return plans, caps

    @staticmethod
    def _burst_image_count(mid, content, extra, sources):
        """一条待发消息原本有几张图（固定源/自留源优先，正文里带图的再兜底）。"""
        rec = (sources or {}).get(mid)
        if isinstance(rec, dict) and rec.get("refs"):
            return len(rec["refs"])
        refs = (extra or {}).get(mid)
        if isinstance(refs, list) and refs:
            return len([r for r in refs if isinstance(r, dict) and r.get("path")])
        if isinstance(content, list) and content:
            return len([p for p in content if isinstance(p, dict)
                        and _part_type(p) in IMAGE_TYPES])
        return 0

    def _apply_burst_plan(self, sid, out, plans, sources, hint_with_tool):
        """折叠的组补一句提示，并登记没发出去的图供 view_images 工具取回。"""
        by_mid = {}
        for plan in plans:
            hidden = []
            for member in plan["members"]:
                rec = (sources or {}).get(member["mid"])
                refs = list((rec or {}).get("refs") or [])
                cap = int(plan["caps"].get(member["mid"], 0))
                for ref in refs[cap:]:
                    if not isinstance(ref, dict) or not ref.get("path"):
                        continue
                    hidden.append({"path": str(ref.get("path")),
                                   "mime": str(ref.get("mime_type") or ref.get("mime")
                                                or "image/jpeg")})
            if not hidden:
                continue
            note = burst_hint(len(hidden), hint_with_tool)
            last_mid = str(plan.get("last_mid") or "")
            member_ids = {m["mid"] for m in plan["members"]}
            for i, msg in enumerate(out):
                mid = _mid_of_text(text_of_content(_get(msg, "content")))
                if mid not in member_ids:
                    continue
                content = _get(msg, "content")
                if isinstance(content, list):
                    parts = strip_burst_hint(content)
                    if mid == last_mid:
                        parts = list(parts) + [{"type": "text", "text": note}]
                    if parts != content:
                        out[i] = _with_content(msg, parts)
                elif isinstance(content, str) and content.strip() and mid == last_mid:
                    out[i] = _with_content(msg, [{"type": "text", "text": content},
                                                 {"type": "text", "text": note}])
            info = {"hidden": hidden, "left": len(hidden), "note": note}
            for member in plan["members"]:
                _cap = int((plan.get("caps") or {}).get(member["mid"], 0))
                by_mid[member["mid"]] = dict(info, cap=_cap)
        if by_mid:
            plans_map = getattr(self, "_burst_plans", None)
            if not isinstance(plans_map, dict):
                self._burst_plans = plans_map = {}
            cur = dict(plans_map.get(sid) or {})
            cur.update(by_mid)
            if len(cur) > 40:
                cur = dict(list(cur.items())[-40:])
            plans_map[sid] = cur
            self._save_burst_plans()
        return out

    def _apply_stored_burst(self, out, stored, hint_with_tool=True):
        """已并入窗口的连发折叠消息：按本轮链里的工具重新挂提示（页面投影会剥掉它）。"""
        for i, msg in enumerate(out or ()):
            mid = _mid_of_text(text_of_content(_get(msg, "content")))
            info = stored.get(mid) if mid else None
            if not isinstance(info, dict):
                continue
            left = int(info.get("left") or len(info.get("hidden") or []) or 0)
            note = burst_hint(left, bool(hint_with_tool))
            if left <= 0 or not note:
                continue
            content = _get(msg, "content")
            if isinstance(content, list):
                parts = strip_burst_hint(content)
                if any(isinstance(p, dict) and p.get("type") == "text"
                       and str(p.get("text") or "") == note for p in parts):
                    continue
                out[i] = _with_content(msg, list(parts) + [{"type": "text", "text": note}])
            elif isinstance(content, str) and content.strip():
                if note in content:
                    continue
                out[i] = _with_content(msg, [{"type": "text", "text": content},
                                             {"type": "text", "text": note}])
        return out

    def burst_images_of(self, sid: str, mid: str) -> list:
        """view_images 工具用：这条消息所在连发组里没发给模型的图。"""
        plans = getattr(self, "_burst_plans", {}).get(sid) or {}
        got = plans.get(str(mid or "").strip())
        if not isinstance(got, dict):
            return []
        return [dict(r) for r in (got.get("hidden") or []) if isinstance(r, dict)]

    def reply_hint_images_tools(self, sid: str = "") -> bool:
        """回复链这一轮会不会挂 view_images（新工具自动勾上，手动取消过的不提示）。"""
        try:
            layouts = getattr(self.plugin, "prompt_layouts", None)
            if layouts is None:
                return True
            picked = layouts.reply_selected_tools(sid)
            if picked is None:
                return True
            if "view_images" in [str(x).strip() for x in picked]:
                return True
            known = layouts.reply_known_tools(sid)
            if known is None or "view_images" not in [str(x).strip() for x in known]:
                return True
            return False
        except Exception:
            logger.debug("[multi-decision] 读回复工具勾选失败，连发提示按挂了工具写", exc_info=True)
            return True

    def _decision_hint_images_tools(self, sid: str = "") -> bool:
        """决策链这一轮到底挂没挂 view_images（连发图片提示要用）。"""
        try:
            layouts = getattr(self.plugin, "prompt_layouts", None)
            if layouts is None:
                return False
            picked = layouts.selected_tools(sid)
        except Exception:
            logger.debug("[multi-decision] 读决策工具勾选失败，连发提示按没挂工具写", exc_info=True)
            return False
        return "view_images" in [str(x).strip() for x in (picked or [])]

    def prepared_media_counts(self, sid: str, messages) -> dict:
        """Fixed source coverage for these prepared messages, before GIF/quota policy.

        A text-only placeholder or a legacy refs-only record is not evidence.
        Every known source slot must be pinned; aliases count only once.
        """
        sources = self._model_sources.get(self.raw_sid(sid), {})
        counts = {}
        for mid in ids_of(messages):
            slots = (sources.get(mid) or {}).get("slots") or []
            refs = [slot.get("ref") for slot in slots]
            if not refs or any(not isinstance(ref, dict) or not ref.get("path") for ref in refs):
                continue
            counts[mid] = len({str(ref["path"]) for ref in refs})
        return counts

    def normalize(self, messages, sid: str = "") -> List[Any]:
        """窗口还没接管时，按窗口的格式把框架历史整理一遍（v2.32）。

        窗口为空（v2.31 不灌历史）的那几轮，request.messages 一直是框架原文，
        时间戳是 `[Oct 20 2026 12:36 Tue]`；等窗口攒起来接管后又变成 `[12:36]`，
        中间每一条的前缀都变了，缓存整段作废。所以即使还没接管，
        也要按同一套规则处理（去观察窗残留 / 去报错 / 压时间戳 / 限图 / 加名字）。
        """
        msgs = strip_observe(list(messages or []))
        msgs = strip_error_messages(msgs)
        # v3.97：旧注记可能还残留在窗口里，先清掉，出口再按最新重插一遍
        msgs = [m for m in msgs if not is_decision_note(m) and not is_tool_note(m)]
        msgs = expand_packed_messages(msgs)
        # 拆包会把整包图片都挂到最后一条，按 message_id 哈希挪回原主（v2.54）
        msgs = regroup_images(msgs)
        msgs = self._drop_file_only(strip_notice_shells(msgs), sid)
        msgs = self._blacklist_drop(msgs, sid)
        if self._bool_eff("window_drop_tools", sid, True):
            msgs, _ = drop_tool_rounds(msgs)
        msgs = shrink_timestamps(msgs)
        msgs = self.prepare_messages(sid, msgs)
        # bot 自己说的话也要带时间与名字（用户 m30009 / m32754）：框架存的
        # assistant 只有 <msg message_id="…">，既没时间也没名字，模型分不清谁说的。
        # 顺序不能反：名字要落在 <msg ...> 之后，时间要落在最前面。
        msgs = self._prefix_assistant(msgs, sid)
        msgs = stamp_assistant_time(msgs)
        return msgs

    def snapshot(self, sid: str, *, prepare: bool = True, blacklist: bool = True) -> List[Any]:
        """给 agent 看的窗口快照：当前全部内容，只读不裁。

        """
        st = self._states.get(sid)
        if st is None or not st.messages:
            return []
        # 注记自己的时刻先补回来（v4.40，用户 m22856）：原文/对照里的注记要有 [HH:MM]
        self._backfill_note_ts(st)
        msgs = strip_observe(st.messages)
        msgs = strip_error_messages(msgs)
        # v4.03（用户 m11947）：注记现在真写进窗口本体了（commit_decision），
        # 出口不再剔旧、也不再按分钟轴重插——重插一次位置就可能变一次，前缀全作废。
        # 窗口本体存的是框架原始打包形态（一条 user 装着十几条群消息），
        # 发出去的历史必须和本轮一样是单条：页面上不会一坨，去重时按
        # message_id 也对得上（v2.39，用户 m23841）。
        msgs = expand_packed_messages(msgs)
        # 拆包会把整包图片都挂到最后一条，按 message_id 哈希挪回原主（v2.54）
        msgs = regroup_images(msgs)
        # 用户 m06193：黑名单用户拉黑之后的消息不进请求（窗口本体不动，页面照常显示）
        if blacklist:
            msgs = self._drop_file_only(strip_notice_shells(msgs), sid)
            msgs = self._blacklist_drop(msgs, sid)
        msgs = shrink_timestamps(msgs)
        if prepare:
            msgs = self.prepare_messages(sid, msgs)
        # bot 自己说的话也要带时间与名字（用户 m32754）：这两个函数原来只挂在
        # messages_of / normalize 上，真正发出去的 snapshot 漏了，请求原文里
        # assistant 既没有 [HH:MM] 也没有【桃华】。
        msgs = self._prefix_assistant(msgs, sid)
        msgs = stamp_assistant_time(msgs)
        # v4.03（用户 m11947）：决策注记已经是窗口本体里的一条真实消息
        # （commit_decision 一次性写进去），出口只做格式，不再往中间插。
        # 出口统一兜底：窗口里任何一条是 dict 都会让框架 assemble_prompt 崩
        # v4.92（用户 m13535、m13870）：默认开启，刚打开、这一轮还没 collect 过，
        # 出口也得挡住，页面看到的和发出去的才是同一份。
        if self._bool_eff("window_drop_tools", sid, True):
            msgs, _gone_tool = drop_tool_rounds(msgs)
        return self._fix_tool_pairs([self._as_openai(m) for m in msgs])

    def decision_snapshot(self, sid: str) -> List[Any]:
        """决策阶段读到的上下文：实时窗口 + 还没发出去的待发（v3.95，用户 m09171）。

        决策接管的是「这一轮要不要开口」，那它读的就必须是这一轮真正的那批消息。
        待发攒着的群消息框架记忆里还没有（没跑完一轮 agent 框架不写记忆），窗口
        本体也还没并进来；以前只给 snapshot，窗口一空就读到空记录，于是判出
        「没人说话」。这里按 collect 时同一套格式把待发接在窗口后面。

        转发提示挂不挂 view_forward 看提示词页那份勾选（用户 m11103：工具由用户
        自己勾，不再由框架统一塞）：勾了就提示模型去调，没勾就只报「还有 N 张图
        没发」——决策链的 tool_set 只来自 decision_tools，没挂的工具叫模型去调
        只会白费一轮。
        """

        base = self.snapshot(sid, prepare=False)
        st = self._states.get(sid)
        if st is None:
            return base
        try:
            pend = self._pending_messages(st)
        except Exception:
            logger.exception("[multi-decision] 取待发失败（决策按窗口判）")
            return base
        if pend:
            pend = self._drop_file_only(pend, sid)
        hint = self._decision_hint_tools(sid)
        if not pend:
            out = self.prepare_messages(sid, base, hint_tools=hint, dedup_identical=True,
                                        hint_quote=self._decision_hint_quote_tools(sid))
            return self.merge_burst_request_rows(sid, out)
        pend = shrink_timestamps(pend)
        pend = self._prefix_assistant(pend, sid)
        pend = stamp_assistant_time(pend)
        out = list(base)
        for m in pend:
            out.append(self._as_openai(m))
        out = self.prepare_messages(sid, out, hint_tools=hint, dedup_identical=True,
                                    hint_quote=self._decision_hint_quote_tools(sid),
                                    burst_ids=ids_of(pend),
                                    hint_images=self._decision_hint_images_tools(sid))
        return self.merge_burst_request_rows(sid, out)

    def burst_merge_enabled(self, sid: str) -> bool:
        """Control adjacent pure-image merging via the dedicated merge_burst_images toggle."""
        try:
            return bool(self._bool_eff("merge_burst_images", sid, True))
        except Exception:
            return False

    def merge_burst_request_rows(self, sid: str, rows):
        """把紧挨着的同人纯图消息并成一条（模型请求 / 记录投影用，不改窗口本体）。"""
        if not self.burst_merge_enabled(sid):
            return rows
        try:
            merged, _mapping, _members = merge_image_bursts(rows)
        except Exception:
            logger.exception("[multi-decision] 连发图片合并失败（照旧逐条发）")
            return rows
        return merged

    def _decision_hint_tools(self, sid: str = "") -> bool:
        """决策链这一轮到底挂没挂 view_forward（用户 m11103：工具由提示词页勾选决定）。

        勾了就提示模型「需要看就调用 view_forward」，没勾就不提——决策链的 tool_set
        只来自 decision_tools 那份名单，没挂的工具叫模型去调只会白费一轮。
        """
        try:
            layouts = getattr(self.plugin, "prompt_layouts", None)
            if layouts is None:
                return False
            picked = layouts.selected_tools(sid)
        except Exception:
            logger.debug("[multi-decision] 读决策工具勾选失败，转发提示按没挂工具写", exc_info=True)
            return False
        return "view_forward" in [str(x).strip() for x in (picked or [])]

    def _decision_hint_quote_tools(self, sid: str = "") -> bool:
        """决策链这一轮到底挂没挂 view_quote（跟 _decision_hint_tools 同一套口径）。

        引用提示和转发提示是两个工具，不能共用一个判断：勾了 view_forward 没勾
        view_quote 时，叫模型去调 view_quote 只会白费一轮。
        """
        try:
            layouts = getattr(self.plugin, "prompt_layouts", None)
            if layouts is None:
                return False
            picked = layouts.selected_tools(sid)
        except Exception:
            logger.debug("[multi-decision] 读决策工具勾选失败，引用提示按没挂工具写", exc_info=True)
            return False
        return "view_quote" in [str(x).strip() for x in (picked or [])]

    def decision_incoming(self, sid: str) -> list:
        """决策这一轮真正新来的那批：还挂在「待发」里的消息（v3.97，用户 m09615 图9）。

        决策快照以前把整段 transcript（历史＋待发）当成 ③，跟 ② 是同一份东西，
        页面上一眼就是「本轮消息把历史又叠了一遍」，转发消息还会被拆成好几条。
        这里单独给出待发那一批，③ 只画它，条数才和真正新来的对得上。
        """
        st = self._states.get(sid)
        if st is None:
            return []
        try:
            pend = self._pending_messages(st)
        except Exception:
            logger.exception("[multi-decision] 取待发失败（决策快照的 ③ 留空）")
            return []
        if not pend:
            return []
        pend = shrink_timestamps(pend)
        pend = self._prefix_assistant(pend, sid)
        pend = stamp_assistant_time(pend)
        # Only when this round really folds a burst do we project model media for
        # the pending rows; <= 3 images keep the original untouched path.
        burst_plans = []
        burst_caps = {}
        # Folding in decision_incoming follows the burst_images toggle, not merge_burst_images.
        if self._bool_eff("burst_images", sid, True):
            try:
                burst_plans = self._pending_burst_plans(sid, getattr(st, "pending", []) or [])
            except Exception:
                logger.exception("[multi-decision] decision_incoming burst plan failed")
                burst_plans = []
        if burst_plans:
            for _plan in burst_plans:
                burst_caps.update(_plan.get("caps") or {})
            try:
                # dedup_identical=False keeps the unnumbered shape that matches
                # `hist = self.window.snapshot(sid)`; row count never changes here.
                pend = self.prepare_messages(
                    sid, pend, dedup_identical=False,
                    burst_ids=ids_of(pend),
                    hint_images=self._decision_hint_images_tools(sid),
                )
            except Exception:
                logger.exception("[multi-decision] decision_incoming burst prepare failed")
                burst_caps = {}
        # 待发里每条 user 的原始图片引用，顺序和 pend 里的 user 项一一对应
        refs_seq = []
        bl = self._blacklist_map(sid)
        for it in list(getattr(st, "pending", []) or []):
            if not isinstance(it, dict) or str(it.get("mark") or "") == "bot":
                continue
            if bl and not self._bl_keep(bl, str(it.get("sender") or "").strip(), self._pending_mid(it)):
                continue
            if (not str(it.get("raw") or "").strip()
                    and not str(it.get("text") or "").strip()
                    and not (it.get("media_refs") or it.get("media_path"))):
                continue
            refs_seq.append(it.get("media_refs") or [])
        out = []
        raw_sid = self._raw_sids.get(sid) or ""
        ui = 0
        for m in pend:
            content = _jsonable(_get(m, "content"))
            role = str(_get(m, "role") or "user")
            item = {"role": role, "content": content}
            # v4.01（用户 m11166 图4）：③ 要跟窗口里的卡片一个长相。只存 role+content 时
            # 图片那条只能显示「[图片]」四个字，窗口里同一批消息是有缩略图的。
            try:
                media = media_list(content, raw_sid)
            except Exception:
                media = []
            if role == "user":
                refs = refs_seq[ui] if ui < len(refs_seq) else []
                ui += 1
                # Folded burst members must obey their cap: a cap of 0 (hidden
                # by folding) cannot be resurrected by media_list or refs_media fallback.
                if burst_caps:
                    _mid = _mid_of_text(text_of_content(content))
                    if _mid and _mid in burst_caps:
                        try:
                            _cap = max(0, int(burst_caps[_mid]))
                            refs = list(refs)[:_cap]
                            media = list(media)[:_cap]
                        except (TypeError, ValueError):
                            pass
                # 纯图那条的正文只剩「[图片]」，media_list 会给出一个 missing 占位，
                # 以前 if not media 永远不成立，refs_media 成了死代码——真机上明明
                # 插件握着 ref、文件也在，③ 却画「图片已清理」。只有「一张能用的图
                # 都没有」时才回退去按 refs 反查。
                if refs and not [x for x in media if not x.get("missing")]:
                    media = refs_media(refs, raw_sid) or media
            if media:
                item["media"] = media
            nm = _get(m, "name") or ""
            if nm:
                item["name"] = str(nm)
            out.append(item)
        return out

    def decision_images(self, sid: str, limit=None, messages=None) -> list:
        """按消息/part 正序提取实际模型图；不反查原图。

        同图关联与限图已在快照准备时完成。这里只抄实际保留的图，不能二次静默去重。

        messages 可传 engine 已准备的 decision_snapshot，避免重复投影/读盘。
        skip、限图、关闭后的图不会被原始 media_list 再补回。限图按「先到先得」
        取最早的那批（跟 strip_old_images 同一口径，用户 m24812）。
        """
        want = self._int_eff("history_images", sid, 128) if limit is None else int(limit)
        if want == 0:
            return []
        msgs = self.decision_snapshot(sid) if messages is None else list(messages)
        out = []
        for msg in msgs:
            if str(_get(msg, "role") or "") != "user":
                continue
            content = _get(msg, "content")
            if not isinstance(content, list):
                continue
            text = text_of_content(content)
            ts, who = img_meta(text)
            mid = _mid_of_text(text)
            for part in content:
                if not isinstance(part, dict) or _part_type(part) != "kira_image_ref":
                    continue
                path = str(part.get("path") or "")
                if path:
                    out.append({"path": path,
                                "mime": str(part.get("mime_type") or part.get("mime") or ""),
                                "detail": str(part.get("detail") or "high"),
                                "ts": ts, "who": who, "mid": mid})
        return out if want < 0 else out[:want]


    @staticmethod
    def _as_openai(msg):
        """把窗口里可能残留的 dict 消息换成框架的消息对象。

        早期 commit_round 存的是 {"role": ..., "content": ...} 这种纯字典。
        框架 assemble_prompt 里有一句 self.messages[0].role，字典没有 .role
        就直接抛 AttributeError；而事件总线的 except 把异常整个吞掉，一行
        日志都不打。表现就是：投递成功、没有 processing message、没有
        Running agent、没有请求记录、会话 busy 永久锁死，重启才恢复（v2.46）。

        字段一个都不能丢（v2.51）：assistant 的 tool_calls 和 tool 消息的
        tool_call_id 是配对关系，只留 role/content 就变成「有工具结果、没工具
        调用」，上游直接 400 tool_call_mismatch，而且重试无效——用户 m26107
        在群 1145141974 撞上的就是这个。
        """
        if isinstance(msg, dict) and "decision_timing" in msg:
            msg = dict(msg)
            del msg["decision_timing"]
        if OpenAIMessage is None or not isinstance(msg, dict):
            return msg
        try:
            return OpenAIMessage(
                role=str(msg.get("role") or "user"),
                content=msg.get("content"),
                reasoning_content=str(msg.get("reasoning_content") or ""),
                tool_calls=list(msg.get("tool_calls") or []),
                tool_call_id=msg.get("tool_call_id") or None,
                name=msg.get("name") or None,
            )
        except Exception:
            return msg

    @staticmethod
    def _fix_tool_pairs(messages: List[Any]) -> List[Any]:
        """保证 tool_calls 和 tool 结果一一对应（v2.51）。

        上游对工具记录极严：assistant 声明了 tool_calls 却没有对应结果、
        或者有 tool 结果却找不到对应的调用，整个请求直接 400
        tool_call_mismatch，重试也没用（用户 m26107）。窗口裁切是按条裁的，
        很容易把一对拆开；老版本 _as_openai 又把字段洗掉了。所以发出去之前
        在这里补一次：孤立的 tool 消息丢掉，找不到结果的调用从 tool_calls
        里摘掉（摘空就当普通 assistant 消息）。
        """

        def g(msg, key, default=None):
            if isinstance(msg, dict):
                return msg.get(key, default)
            return getattr(msg, key, default)

        def with_calls(msg, calls):
            if isinstance(msg, dict):
                out = dict(msg)
                out["tool_calls"] = calls
                return out
            try:
                return msg.model_copy(update={"tool_calls": calls})
            except Exception:
                return msg

        known = set()
        for m in messages or []:
            if str(g(m, "role", "")) != "assistant":
                continue
            for c in g(m, "tool_calls") or []:
                cid = g(c, "id")   # 元素可能是 dict，也可能是对象，统一走 g
                if cid:
                    known.add(str(cid))
        solved = set()
        for m in messages or []:
            if str(g(m, "role", "")) == "tool" and g(m, "tool_call_id"):
                solved.add(str(g(m, "tool_call_id")))

        out = []
        for m in messages or []:
            role = str(g(m, "role", ""))
            if role == "tool":
                cid = g(m, "tool_call_id")
                if not cid or str(cid) not in known:
                    continue
                out.append(m)
                continue
            calls = g(m, "tool_calls") if role == "assistant" else None
            if calls:
                keep = [c for c in calls if str(g(c, "id") or "") in solved]
                if len(keep) != len(calls):
                    m = with_calls(m, keep)
                out.append(m)
                continue
            out.append(m)
        return out

    def _bot_name(self, sid: str = "") -> str:
        """这个会话里 bot 叫什么：单群手填 > 探测到的昵称 > 全局手填。"""
        name = ""
        try:
            name = str(self.plugin.bot_name_for(sid) or "").strip()
        except Exception:
            name = ""
        if not name:
            # 老版本 plugin 没有 bot_name_for：退回按会话探测到的昵称
            try:
                names = getattr(self.plugin, "bot_names", None)
                if isinstance(names, dict):
                    name = str(names.get(str(sid or "")) or "").strip()
            except Exception:
                name = ""
        return name

    def bot_own_name(self, sid: str = "") -> str:
        """这个会话里机器人自己的名字（不含设置页外号）；探测不到就是空。

        用户 m22683：「@ 了别人」得先认得出机器人自己叫什么，认不出就不判，
        否则会把所有 @bot 的消息都当成 @ 了别人过滤掉。
        """
        return self._bot_name(sid)

    def mention_names(self, sid: str = "") -> List[str]:
        """这个会话里「叫到机器人」的所有写法：主名 + 设置页填的外号。

        跟 decision/engine.py 的 _mark_mentions 取同一份，否则窗口页标了、
        请求快照没标，两边对不上（用户 m12833）。
        """
        names: List[str] = []
        own = self._bot_name(sid)
        if own:
            names.append(own)
        try:
            extra = self.plugin.eff("nicknames", sid) or []
        except Exception:
            extra = []
        if isinstance(extra, str):
            extra = [extra]
        try:
            for one in extra:
                one = str(one or "").strip()
                if one and one not in names:
                    names.append(one)
        except Exception:
            pass
        return names

    def mention_ids(self, sid: str = "") -> List[str]:
        """机器人自己的账号号（QQ 号）：设置页手填 > 适配器读到的。"""
        ids: List[str] = []
        try:
            qq = str(getattr(self.plugin, "bot_qq", "") or "").strip()
            if qq:
                ids.append(qq)
        except Exception:
            pass
        try:
            ident = getattr(self.plugin, "_bot_identity", None)
            if isinstance(ident, dict):
                qq = str(ident.get("qq") or "").strip()
                if qq and qq not in ids:
                    ids.append(qq)
        except Exception:
            pass
        return ids

    def normalize_mentions(self, sid: str, content, self_ids=None, extra_names=None):
        """仅供首次入窗/本轮新Prompt：冻结每个mid的正负标记，不重写历史。

        已有窗口和pending.raw是首次来源（旧无标记也明确为False），昵称改变
        不追补。缓存只桥接collect→Prompt→commit，正文/媒体始终使用本次输入。
        str/list/tuple形态和无meta内容由helper原样保留。
        """
        cached = self._mention_results.pop(sid, {})
        first = {}
        pending_ids = []
        state = self._states.get(sid)
        for msg in getattr(state, "messages", []) or []:
            if (_get(msg, "role") or "") == "user":
                for mid, marked in mention_results(_get(msg, "content")).items():
                    first.setdefault(mid, marked)
        for item in getattr(state, "pending", []) or []:
            if isinstance(item, dict) and item.get("mark") != "bot":
                for mid, marked in mention_results(str(item.get("raw") or "")).items():
                    first.setdefault(mid, marked)
                    pending_ids.append(mid)
        results = dict(cached)
        results.update(first)
        ids = [str(x).strip() for x in (self_ids or ()) if str(x or "").strip()]
        if not ids:
            ids = self.mention_ids(sid)
        names = self.mention_names(sid)
        at_names = []
        for one in (extra_names or ()):
            one = str(one or "").strip()
            if one and one not in at_names:
                at_names.append(one)
        normalized = normalize_mention_content(content, names, results, ids, at_names)
        # 旧窗口可随时读取，不让全窗扫描挤掉collect后仅存于缓存的pending结果。
        for mid in cached.keys() & first.keys():
            cached[mid] = first[mid]
        for mid in pending_ids + list(mention_results(normalized)):
            cached.pop(mid, None)
            cached[mid] = results[mid]
        self._mention_results[sid] = dict(list(cached.items())[-4096:])
        while len(self._mention_results) > 128:
            self._mention_results.pop(next(iter(self._mention_results)))
        return normalized

    def _prefix_assistant(self, messages: List[Any], sid: str = "") -> List[Any]:
        """给机器人自己的历史消息前面加上「【名字】」。

        只改发出去的那一份，窗口本体不动。用户在消息里本来就有
        `[Oct 19 2026 16:31 Mon] [user_nickname: X] |` 这一串前缀，
        assistant 侧只有 `<msg message_id="...">`，两边长得不像，
        长对话里模型容易把自己说过的话当成别人说的。
        """
        # 名字按会话取：群里别人看到的是群名片，私聊看到的是 QQ 昵称，
        # 同一个 bot 在两个地方名字可以不一样，全局单值会互相覆盖。
        #
        # 取值统一走 plugin.bot_name_for：单群手填 > 该会话探测到的昵称 > 全局手填。
        # 用户可以在设置里自己填名字（框架只给 sender.nickname、拿不到群名片），
        # 所以不能再只看 bot_names。取不到就原样返回，历史里已有的前缀保持不动。
        name = self._bot_name(sid)
        if not name:
            # 名字只从配置里取（单群手填 > 全局「机器人昵称」 > 适配器探测），
            # 配置里一处都没有就不加前缀——不编一个假名字（用户 m32887「别硬写入」）。
            return list(messages or [])
        tag = "【" + name + "】 "
        out = []
        for msg in messages or []:
            if str(_get(msg, "role", "")) != "assistant":
                out.append(msg)
                continue
            # v4.03（用户 m11947）：注记的名字是「对当前聊天消息的决策建议」，
            # 再套一层【桃华】之后正文就不再以 [决策记录] 开头，认不出来了。
            # 工具回调同理：标题是工具名，套上【桃华】就成了 bot 自己说的话。
            if is_decision_note(msg) or is_tool_note(msg) or is_recall_note(msg):
                out.append(msg)
                continue
            cur = clone_message(msg)
            content = _get(cur, "content", "")
            if isinstance(content, str):
                body = content
                if body.strip():
                    content = _stamp_bot_tag(body, tag)
            elif isinstance(content, (list, tuple)):
                content = list(content)
                done = False
                for i, part in enumerate(content):
                    if done or not isinstance(part, dict):
                        continue
                    if isinstance(part.get("text"), str):
                        part = dict(part)
                        body = part["text"]
                        if body.strip():
                            part["text"] = _stamp_bot_tag(body, tag)
                            content[i] = part
                            done = True
            else:
                out.append(cur)
                continue
            if isinstance(cur, dict):
                cur["content"] = content
            else:
                try:
                    cur.content = content
                except Exception:
                    pass
            out.append(cur)
        return out

    # 配置、动图和智能裁切

    def _int_eff(self, key: str, sid: str, default: int) -> int:
        try:
            v = self.plugin.eff(key, sid)
            return int(v)
        except Exception:
            return default

    def _burst_keep_eff(self, sid: str) -> int:
        """连发图片直接显示几张（burst_images_keep，1~20，单群覆盖优先）。"""
        n = self._int_eff("burst_images_keep", sid, BURST_LIMIT)
        return max(1, min(20, n))

    def _bool_eff(self, key: str, sid: str, default: bool) -> bool:
        """读一个开关型配置的有效值（单群覆盖优先）。拿不到就用 default。"""
        try:
            v = self.plugin.eff(key, sid)
        except Exception:
            return default
        if v is None:
            return default
        if isinstance(v, str):
            t = v.strip().lower()
            if t in ("", "none", "null"):
                return default
            return t in ("1", "true", "on", "yes", "y", "开", "是")
        return bool(v)

    def gif_mode(self, sid: str) -> str:
        """当前会话的动图发法（公开入口，view_forward 工具那条路要用）。"""
        try:
            key = normalize_sid(str(sid or "")) or str(sid or "")
        except Exception:
            key = str(sid or "")
        try:
            return self._gif_mode(key)
        except Exception:
            return "grid"

    def gif_opts(self, sid: str) -> tuple:
        """当前会话的动图派生参数（公开入口，view_forward 工具那条路要用）。

        用户 m10267：单帧边长 / 首帧边长 / 质量三个值在设置页「动图设置」里能改。
        """
        try:
            key = normalize_sid(str(sid or "")) or str(sid or "")
        except Exception:
            key = str(sid or "")
        return self._gif_opts(key)

    def _gif_mode(self, sid: str) -> str:
        """历史里的动图怎么发给模型（v4.45，用户 m22611）。

        三个开关互斥，后端按优先级取：九帧拼图 > 原图 > 只读首帧 > 跳过。
        界面上开一个会关掉另两个，所以正常情况下只会命中前三个里的一个；
        全都不开就是 skip——历史里的动图不发给模型。
        """
        if self._bool_eff("history_gif_grid", sid, True):
            return "grid"
        if self._bool_eff("history_gif_original", sid, False):
            return "original"
        if self._bool_eff("history_gif_first", sid, False):
            return "first"
        return "skip"

    def _gif_opts(self, sid: str) -> tuple:
        """动图派生的三个可调参数（用户 m10267 / m30656 / m30982）。

        单帧边长、质量、抽几帧；默认值 256 / 88 / 9。
        静态图压缩不走这里，仍是 1280 / 90。
        """
        return (self._int_eff("gif_tile", sid, _DERIVE_TILE),
                self._int_eff("gif_quality", sid, _DERIVE_GRID_Q),
                self._int_eff("gif_frames", sid, _DERIVE_MAX_FRAMES))

    def _smart_setting(self, key: str, sid: str, default):
        """Match overrides saved under a platform prefix as well as normalized sids."""
        sid = str(sid or "")
        try:
            ov = getattr(self.plugin, "overrides", None)
            if sid and ov is not None:
                value = ov.value(sid, key, None)
                if value is None and not sid.startswith("webchat:"):
                    value = ov.value("webchat:" + sid, key, None)
                if value is not None:
                    return value
            value = self.plugin.eff(key, sid)
            return default if value is None else value
        except Exception:
            return default

    def smart_trim_enabled(self, sid: str) -> bool:
        value = self._smart_setting("smart_trim_enabled", sid, False)
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "on", "yes", "y", "开", "是")
        return bool(value)

    def trim_limits(self, sid: str) -> tuple[int, int, int, bool]:
        keep = max(1, self._int_eff("window_keep", sid, 20))
        threshold = max(keep + 1, self._int_eff("window_trim_threshold", sid, 80))
        smart = self.smart_trim_enabled(sid)
        if smart:
            try:
                buffer = int(self._smart_setting("smart_trim_buffer", sid, 70))
            except (TypeError, ValueError, OverflowError):
                buffer = 70
        else:
            buffer = self._int_eff("window_buffer", sid, 20)
        return keep, threshold, threshold + max(0, buffer), smart

    def trim_user_total(self, sid: str) -> int:
        return self.counted_user(sid) + self.pending_counted(sid)

    def smart_trim_due(self, sid: str) -> bool:
        if not self._bool_eff("window_enabled", sid, False):
            return False
        _, threshold, hard, smart = self.trim_limits(sid)
        return smart and threshold <= self.trim_user_total(sid) < hard


    # -------------------------------------------------------------- 图片缓存

    def _derived_owner_map(self) -> dict:
        """派生图 hash → 归属会话键集合（media_owners.json 里源图的 sids）。"""
        owners = {}
        cache = _media_cache_root()
        if cache is None:
            return owners
        try:
            for name, ent in (_owners_load(cache).get("files") or {}).items():
                m = _IMG_HASH_NAME.match(str(name))
                if not m:
                    continue
                keys = {_media_sid_key(str(s)) for s in (ent.get("sids") or [])}
                keys.discard("")
                if keys:
                    owners.setdefault(m.group(1)[:32].lower(), set()).update(keys)
        except Exception:
            logger.debug("[multi-decision] 读取派生图归属失败（已忽略）", exc_info=True)
        return owners

    @staticmethod
    def _derived_kind(keys) -> str:
        """归属类型：group / dm / shared / ""（未归属）。

        用户 m20932：群聊、私聊各自计数；一张图同时被群和私聊引用，或同时被
        多个会话引用时算 shared，不重复计入两侧额度，只受总量 1500 管。
        """
        if not keys:
            return ""
        groups = [k for k in keys if k.startswith("gm_")]
        dms = [k for k in keys if k.startswith("dm_")]
        if len(groups) > 1 or len(dms) > 1 or (groups and dms):
            return "shared"
        if groups:
            return "group"
        return "dm" if dms else ""

    def prune_derived_by_age(self, keep_days=None) -> int:
        """按保留天数删派生图（用户本轮）：只删 mdp_*.jpg，0 表示不限。"""
        try:
            days = int(
                getattr(self.plugin, "derived_cache_keep_days", 30)
                if keep_days is None else keep_days
            )
        except Exception:
            days = 30
        if days <= 0:
            return 0
        droot = _derive_root()
        if droot is None:
            return 0
        cutoff = time.time() - days * 86400
        try:
            files = [f for f in droot.glob("mdp_*.jpg") if f.is_file()]
        except OSError:
            return 0
        removed = 0
        for f in files:
            try:
                if f.stat().st_mtime >= cutoff:
                    continue
                f.unlink(missing_ok=True)
                removed += 1
            except Exception:
                continue
        if removed:
            logger.info("[multi-decision] 已按保留天数清理派生图：%d 张", removed)
        return removed

    def prune_derived_by_quota(self, group_limit=None, dm_limit=None) -> int:
        """按每个群 / 每个私聊归属裁派生图（用户 m20932）。

        - 群聊上限和私聊上限都是「每个群 / 每个私聊各自」的上限，不是全体合计；
        - 未归属没有单独配置，直接跟群聊上限走；
        - 群私共用、多会话共用的图（shared）不重复计入两侧，只受总量 1500 管；
        - 总量 1500 是最后一道硬上限，超出时不分归属，按 mtime 删最老；
        - 0 = 不限（总量 1500 仍然生效）。
        """
        try:
            gl = int(getattr(self.plugin, "derived_cache_limit", 0)
                     if group_limit is None else group_limit)
        except (TypeError, ValueError):
            gl = 0
        try:
            dl = int(getattr(self.plugin, "derived_cache_limit_dm", 0)
                     if dm_limit is None else dm_limit)
        except (TypeError, ValueError):
            dl = 0
        # 用户 m20932：未归属没有第三列，额度直接等于群聊上限。
        ul = gl
        droot = _derive_root()
        if droot is None:
            return 0
        try:
            files = [f for f in droot.glob("mdp_*.jpg") if f.is_file()]
        except OSError:
            return 0
        owners = self._derived_owner_map()
        buckets = {}       # gm_xxx / dm_xxx -> [(mtime, Path)]
        unknown = []       # 查不到归属
        for f in files:
            m = _IMG_HASH_NAME.match(f.name)
            keys = owners.get(m.group(1)[:32].lower(), set()) if m else set()
            kind = self._derived_kind(keys)
            if not keys or not kind:
                bucket = unknown
            elif kind == "shared":
                # 共用图不重复计入任何一侧，留给总量 1500 兜底。
                continue
            elif kind == "group":
                sid_key = next(k for k in keys if k.startswith("gm_"))
                bucket = buckets.setdefault(sid_key, [])
            else:
                sid_key = next(k for k in keys if k.startswith("dm_"))
                bucket = buckets.setdefault(sid_key, [])
            try:
                bucket.append((f.stat().st_mtime, f))
            except OSError:
                continue
        removed = 0
        for sid_key, items in buckets.items():
            limit = gl if sid_key.startswith("gm_") else dl
            if limit <= 0 or len(items) <= limit:
                continue
            items.sort(key=lambda p: p[0])
            for _, f in items[:len(items) - limit]:
                try:
                    f.unlink(missing_ok=True)
                    removed += 1
                except Exception:
                    continue
        if ul > 0 and len(unknown) > ul:
            unknown.sort(key=lambda p: p[0])
            for _, f in unknown[:len(unknown) - ul]:
                try:
                    f.unlink(missing_ok=True)
                    removed += 1
                except Exception:
                    continue
        # 最后再走总量硬上限；shared / 未归属 / 各会话都在这道线里。
        removed += _prune_derived(droot)
        if removed:
            logger.info(
                "[multi-decision] 已按每个群 / 每个私聊归属清理派生图：%d 张"
                "（群聊 %s / 私聊 %s / 未归属 %s / 总量 %d）",
                removed,
                gl if gl > 0 else "不限",
                dl if dl > 0 else "不限",
                ul if ul > 0 else "不限",
                _DERIVE_KEEP_MAX,
            )
        return removed

    def derived_cache_stats(self) -> dict:
        """派生图缓存（用户本轮）：session_media/derived 下的拼图 / 压缩副本。

        数量与占用按文件实算；归属沿 media_owners.json 的源图会话，源图查不到
        归属的派生图单独计为「未归属」，页面上跟群聊上限走。
        """
        out = {"count": 0, "bytes": 0, "mb": 0.0, "dir": "",
               "unknown_count": 0, "unknown_bytes": 0,
               "group_count": 0, "dm_count": 0, "shared_count": 0}
        droot = _derive_root()
        if droot is None:
            return out
        out["dir"] = str(droot)
        # 用户 m20145 第 3 条：先按天清，再按每个群 / 每个私聊的归属配额清；
        # 总量 1500 由 _prune_derived 在配额清理末尾兜底，未归属按群聊上限。
        for _prune, _why in ((self.prune_derived_by_age, "按天"),
                             (self.prune_derived_by_quota, "按归属配额")):
            try:
                _prune()
            except Exception:
                logger.debug("[multi-decision] 派生图%s清理失败（已忽略）" % _why, exc_info=True)
        try:
            files = [f for f in droot.glob("mdp_*.jpg") if f.is_file()]
        except OSError:
            return out
        owners = self._derived_owner_map()
        for f in files:
            try:
                size = int(f.stat().st_size or 0)
            except OSError:
                size = 0
            out["count"] += 1
            out["bytes"] += size
            m = _IMG_HASH_NAME.match(f.name)
            keys = owners.get(m.group(1)[:32].lower(), set()) if m else set()
            kind = self._derived_kind(keys)
            if not kind:
                out["unknown_count"] += 1
                out["unknown_bytes"] += size
            elif kind == "shared":
                out["shared_count"] += 1
            elif kind == "group":
                out["group_count"] += 1
            else:
                out["dm_count"] += 1
        out["mb"] = round(out["bytes"] / 1048576.0, 1)
        return out

    def clear_derived_cache(self, cutoff: Optional[float] = None) -> dict:
        """清派生图（用户本轮）：cutoff 为空全清，否则只删 mtime 早于它的。"""
        droot = _derive_root()
        if droot is None:
            return {"ok": False, "removed": 0, "mb": 0.0}
        freed = 0
        removed = 0
        try:
            files = [f for f in droot.glob("mdp_*.jpg") if f.is_file()]
        except OSError:
            files = []
        for f in files:
            try:
                if cutoff is not None and f.stat().st_mtime >= cutoff:
                    continue
                freed += int(f.stat().st_size or 0)
                f.unlink(missing_ok=True)
                removed += 1
            except Exception:
                continue
        logger.info("[multi-decision] 已清理派生图缓存：%d 张 / %d 字节", removed, freed)
        return {"ok": True, "removed": removed, "mb": round(freed / 1048576.0, 1)}

    def media_cache_stats(self, sid: str = "") -> dict:
        """插件替群友图片留的副本占了多少（用户 m10749 第 5 条）。

        只统计 media_cache 这一个目录：session_media 是框架的，插件既管不着
        也不该删。

        归属以 media_owners.json 为准（用户 m23021）：按缓存文件名记，不跟
        byPath/bySid 的路径条数上限走。老数据第一次读时由 _owners_backfill()
        从 bySid / byPath 群组哈希 / 请求快照回填。

        sid 非空时只算这个会话的聊天图；不带 sid 时拆成聊天图、未归属、
        转发图、推文图、归档图、派生图，页面可以分开显示，不再把非聊天图
        混进「图片缓存」。
        """
        cache = _media_cache_root()
        out = {"ok": True, "count": 0, "bytes": 0, "mb": 0.0,
               "limit": _MEDIA_CACHE_LIMIT, "limit_total": _MEDIA_CACHE_LIMIT,
               "groups": 1, "dir": "", "breakdown": {},
               "meta_bytes": 0,
               "unknown_count": 0, "unknown_bytes": 0,
               "other_count": 0, "other_bytes": 0,
               "forward_count": 0, "forward_bytes": 0}
        if cache is None:
            return out
        out["dir"] = str(cache)
        try:
            _owners_backfill(cache)
        except Exception:
            logger.debug("[multi-decision] 回填图片归属失败", exc_info=True)
        meta_bytes = 0
        for name in (_MEDIA_INDEX_FILE, _MEDIA_OWNERS_FILE):
            path = cache / name
            try:
                if path.is_file():
                    meta_bytes += int(path.stat().st_size or 0)
            except OSError:
                continue
        out["meta_bytes"] = meta_bytes
        owners = (_owners_load(cache).get("files") or {})
        files = _media_cache_files(cache)
        target = normalize_sid(sid) if sid else ""
        if target:
            count = 0
            total = 0
            other_count = 0
            other_total = 0
            for f in files:
                ent = owners.get(f.name) or {}
                kind = ent.get("kind") or _media_kind_of_name(f.name)
                if target not in (ent.get("sids") or []):
                    continue
                try:
                    size = int(f.stat().st_size or 0)
                except Exception:
                    continue
                if kind == "twitter":
                    other_count += 1
                    other_total += size
                    continue
                if kind not in ("chat", "derived", "archive"):
                    continue
                total += size
                count += 1
            out["count"] = count
            out["bytes"] = total
            out["mb"] = round(total / 1048576.0, 1)
            out["other_count"] = other_count
            out["other_bytes"] = other_total
            out["breakdown"] = {"chat": {"count": count, "bytes": total},
                                "twitter": {"count": other_count, "bytes": other_total}}
            out["limit_total"] = int(_MEDIA_CACHE_LIMIT)
            return out
        buckets = {k: [0, 0] for k in ("chat", "unknown", "forward", "twitter", "archive", "derived")}
        for f in files:
            ent = owners.get(f.name) or {}
            kind = ent.get("kind") or _media_kind_of_name(f.name)
            if kind in ("chat", "derived", "archive") and not (ent.get("sids") or []):
                kind = "unknown"
            elif kind in ("derived", "archive"):
                kind = "chat"
            if kind not in buckets:
                kind = "unknown"
            try:
                size = int(f.stat().st_size or 0)
            except Exception:
                size = 0
            buckets[kind][0] += 1
            buckets[kind][1] += size
        out["count"] = buckets["chat"][0]
        out["bytes"] = buckets["chat"][1]
        out["mb"] = round(buckets["chat"][1] / 1048576.0, 1)
        out["unknown_count"] = buckets["unknown"][0]
        out["unknown_bytes"] = buckets["unknown"][1]
        out["forward_count"] = buckets["forward"][0]
        out["forward_bytes"] = buckets["forward"][1]
        out["other_count"] = buckets["twitter"][0] + buckets["archive"][0] + buckets["derived"][0]
        out["other_bytes"] = buckets["twitter"][1] + buckets["archive"][1] + buckets["derived"][1]
        out["breakdown"] = {k: {"count": v[0], "bytes": v[1]} for k, v in buckets.items()}
        # 「上限」是每个群组各自的上限（用户本轮），所以再报一个算出来的总配额
        # = 每群上限 × 群组数，页面拿它可以提示「现在最多能存多少」。
        try:
            groups_map = _media_cache_groups(cache, {f.name for f in files})
            groups = {g for gs in groups_map.values() for g in gs}
        except Exception:
            groups = set()
        out["groups"] = len(groups) or 1
        out["limit_total"] = int(_MEDIA_CACHE_LIMIT) * int(out["groups"])
        return out

    def clear_media_cache(self) -> dict:
        """清空图片缓存：删副本 + 删路径索引。

        索引必须一起删：留着就会指向已经不存在的文件，白让 public_media
        多查一圈。框架的 session_media 不动。
        """
        cache = _media_cache_root()
        if cache is None:
            return {"ok": False, "detail": "取不到数据目录"}
        freed = 0
        removed = 0
        for f in _media_cache_files(cache):
            try:
                freed += int(f.stat().st_size or 0)
                f.unlink(missing_ok=True)
                removed += 1
            except Exception:
                continue
        try:
            (cache / _MEDIA_INDEX_FILE).unlink(missing_ok=True)
        except Exception:
            pass
        _MEDIA_INDEX.pop(str(cache), None)
        _MEDIA_INDEX_DIRTY.pop(str(cache), None)
        _owners_clear(cache)
        _media_memos_clear()
        logger.info(f"[multi-decision] 已清空图片缓存：{removed} 张 / {freed} 字节")
        return {"ok": True, "removed": removed, "mb": round(freed / 1048576.0, 1)}

    def clear_media_cache_before(self, cutoff: float) -> dict:
        """只删 mtime 早于 cutoff 的图片缓存，返回删掉的张数 / 大小（用户 m21482）。

        和 clear_media_cache 不同：索引文件不整个删，只把指向已删文件的条目
        摘掉，其他群的索引还在。
        """
        cache = _media_cache_root()
        if cache is None:
            return {"ok": False, "detail": "取不到数据目录"}
        freed = 0
        names = []
        for f in _media_cache_files(cache):
            try:
                if float(f.stat().st_mtime) >= float(cutoff):
                    continue
                freed += int(f.stat().st_size or 0)
                names.append(f.name)
                f.unlink(missing_ok=True)
            except Exception:
                continue
        if names:
            _index_forget_files(cache, names)
            _media_memos_clear()
        logger.info(f"[multi-decision] 已清理 {len(names)} 张旧图片缓存 / {freed} 字节")
        return {"ok": True, "removed": len(names),
                "mb": round(freed / 1048576.0, 1)}

    def purge_media_cache(self, sid: str, cutoff: float | None = None, kinds=None) -> dict:
        """删掉某个会话留在图片缓存里的副本（用户 m18059 第 1 条）。

        删会话时要一起清，否则缓存名片里会留一个「0 请求、只有几 MB 图片」的
        幽灵会话。缓存文件按内容 sha1 命名、各会话共用一份，所以只能按
        _index.json 里记下的原路径判归属（session_media/<sid>/...）：
        同一张图还被别的会话引用时，只删本会话的索引项、文件留着；
        最后一个引用也没了才删文件。
        """
        out = {"ok": True, "removed": 0, "bytes": 0, "mb": 0.0, "paths": 0}
        cache = _media_cache_root()
        target = _media_sid_key(sid)
        owner_target = normalize_sid(str(sid or ""))
        if cache is None:
            out.update(ok=False, detail="取不到数据目录")
            return out
        if not target:
            return out
        data = _index_load(cache)
        by_path = data.get("byPath") or {}
        by_hash = data.get("byHash") or {}
        by_sid = data.get("bySid") or {}
        owners = (_owners_load(cache).get("files") or {})
        def _allowed(name: str) -> bool:
            if kinds is None:
                return True
            ent = owners.get(name) or {}
            kind = ent.get("kind") or _media_kind_of_name(name)
            return kind in kinds
        def _old_enough(name: str) -> bool:
            if cutoff is None:
                return True
            try:
                path = cache / name
                return (not path.is_file()) or float(path.stat().st_mtime) < float(cutoff)
            except OSError:
                return False
        owned_all = {name for name, ent in owners.items()
                     if owner_target in (ent.get("sids") or [])}
        owned_names = {name for name in owned_all if _allowed(name) and _old_enough(name)}
        pairs = []
        # 优先按写入时记下的会话归属删（缓存路径里那段是框架的群组哈希，认不出 gm:/dm:，
        # 以前按路径判归属永远一条都对不上，删会话时一张图也清不掉）。
        bucket = by_sid.get(target) or {}
        bucket_found = bool(bucket)
        if bucket:
            for rel_key, name in list(bucket.items()):
                nm = str(name or by_path.get(rel_key) or "")
                if _allowed(nm) and _old_enough(nm):
                    pairs.append((rel_key, nm))
            for rel_key, _name in pairs:
                bucket.pop(rel_key, None)
            if bucket:
                by_sid[target] = bucket
            else:
                by_sid.pop(target, None)
        if not pairs and not bucket_found:
            for rel_key, name in list(by_path.items()):
                nm = str(name or "")
                if _media_sid_key(_media_sid_of_rel(rel_key)) == target and _allowed(nm) and _old_enough(nm):
                    pairs.append((rel_key, nm))
        # 归属账本里记着、但 bySid/byPath 已经截断的，也要删。
        seen_names = {name for _rel, name in pairs}
        for name in owned_names:
            if name not in seen_names:
                pairs.append(("", name))
        if not pairs:
            return out
        for rel_key, _name in pairs:
            by_path.pop(rel_key, None)
        # 还有别的会话路径或归属账本指向同一个缓存文件吗？有就留着文件
        still = set(by_path.values())
        for name, ent in owners.items():
            if name in owned_names:
                if any(s != owner_target for s in (ent.get("sids") or [])):
                    still.add(name)
                continue
            if ent.get("sids"):
                still.add(name)
        for rel_key, name in pairs:
            if not name or name in still:
                continue
            path = cache / name
            try:
                size = int(path.stat().st_size or 0)
                path.unlink()
                out["removed"] += 1
                out["bytes"] += size
            except Exception:
                continue
        # 账本里去掉这个会话；最后一个会话也没了就删条目。
        selected_names = {name for _rel, name in pairs if name}
        for name in selected_names:
            ent = owners.get(name)
            if not isinstance(ent, dict):
                continue
            ent["sids"] = [s for s in (ent.get("sids") or []) if s != owner_target]
            if not ent["sids"]:
                owners.pop(name, None)
        try:
            _owners_save(cache, force=True)
        except Exception:
            pass
        # 指向已删文件的 byHash 一起清掉，别让 public_media 白查一圈
        alive = {f.name for f in _media_cache_files(cache)}
        for digest, name in list(by_hash.items()):
            if name not in alive:
                by_hash.pop(digest, None)
        data["byPath"] = by_path
        data["byHash"] = by_hash
        data["bySid"] = by_sid
        try:
            _index_save(cache, force=True)
        except Exception:
            pass
        out["paths"] = len(pairs)
        out["mb"] = round(out["bytes"] / 1048576.0, 1)
        if out["removed"]:
            _media_memos_clear()
        logger.info(
            f"[multi-decision] 已清掉 {sid} 的图片缓存：{out['removed']} 张 / {out['mb']}MB"
        )
        return out

    # ------------------------------------------------------------------ 裁切

    def maybe_trim(self, sid: str, trigger: str = "idle_check",
                   event_id: str = "", deferred: bool = False, *,
                   smart_source: str = "", signal_event_id: str = "") -> Optional[dict]:
        """Run the shared mechanical cut at an eligible safe boundary.

        Only a settled same-round model approval may open the smart soft line.
        The program always owns the hard line, even if there has been no request.
        """
        plan = self._trim_gate(sid, trigger, smart_source=smart_source)
        if plan is None:
            return None
        # v4.52（用户 m28586 第 6 项）：先落快照，再动刀。以前是裁完再写，中间隔着
        # 中期摘要与窗口日志；请求前裁切更是压根不写快照，被裁掉的那批在任何一份
        # 快照里都看不到，页面上就是「中间少了一段」。
        if plan["trim_timing"] == "model":
            plan["trim_signal_source"] = smart_source
            plan["trim_signal_event_id"] = signal_event_id
        plan["skipped"] = self.skipped_of(sid)
        saved = getattr(plan["st"], "observations", [])
        if saved:
            from .observations import visible
            plan["observations"] = visible(saved, plan["before_msgs"] + plan["pend_msgs"])
        snap_path = self._trim_snapshot_pre(sid, plan, trigger)
        if plan["trim_timing"] and getattr(getattr(self.plugin, "request_log", None), "enabled", False) and not snap_path:
            return None  # Never discard a prefix when its pre-cut evidence could not be written.
        done = self._trim_apply(sid, plan)
        if done is None:
            # 一条也没裁掉：刚才那份快照是个空承诺，撤掉，别在走势图上留一根假柱子。
            self._trim_snapshot_drop(snap_path)
            return None
        return self._trim_record(sid, plan, done, trigger, event_id, snap_path,
                                 deferred=deferred)

    def _trim_gate(self, sid: str, trigger: str, *, smart_source: str = "") -> Optional[dict]:
        """判这一轮要不要裁。只读窗口，不碰任何状态；返回 None＝不裁。

        配置与两条阈值线、待发口径、以及 v3.72 的「窗口没有可裁余量」全都挡在
        这里，出去之后就不再有早退。
        """
        plugin = self.plugin
        if not plugin.eff("window_enabled", sid):
            return None
        st = self._states.get(sid)
        if st is None:
            return None

        keep, threshold, hard, smart = self.trim_limits(sid)
        # 「30/60 指的是积累，不算工具调用」：阈值与保留都按计入条数算，
        # 否则一次工具往返算三条，窗口很快就假满了。
        # v3.23（用户 m45332）：**触发**只看用户消息。bot 自己的回复也算 1 条
        # 的话，攒够 60 条里可能有一半是 bot 说的，裁切会提前触发。
        # 用户 m02080：**保留**改成全量口径。原来说保留 30 条，实际留了 30 条
        # user 再加十几条 bot，屏幕上就是 40 多条。现在 keep 指「保留窗口里
        # 总共还剩几条计入消息」，bot 回复和工具往返都占名额。
        before = st.size()
        counted_before = count_messages(st.messages)
        # v3.71（用户 m23596 第 3 条）：休息时段 bot 待发堆着不走，窗口一直不裁。
        # 待发那些消息下一轮就会整批进窗口，可触发线原来只数窗口内的 user，
        # 于是「窗口 40 条 user + 待发 25 条」永远到不了 60，上下文一直膨胀。
        # 现在触发线按「窗口内用户 N + 待发 M = 合计 K」算；裁切本身仍只动窗口
        # （待发要等下一轮采集才进窗口），记录里 user_before 仍是窗口内口径，
        # 合计另记 pending_before / user_total_before，页面看窗口还是原来那个数。
        user_before = count_user_messages(st.messages)
        try:
            pending_before = int(self.pending_counted(sid) or 0)
        except Exception:  # pragma: no cover - 统计失败绝不能挡住裁切
            pending_before = 0
        user_total_before = user_before + pending_before
        # v3.52（用户 m08226 第 7 条）：裁切缓冲。概率设得很低的群可能几十条消息
        # 都不触发请求，只按触发阈值走窗口会无限长，所以给一条「不看触发阈值」的
        # 强制裁线。用户 m11091 第 4/6 条：这条线原来拿 counted_before（含 bot 回复
        # 与工具往返）去比 keep + buffer，30+10 实际四十来条就裁——用户在快照里
        # 看到「55 条 user 就裁了」就是这么来的。缓冲跟触发阈值同一个口径，
        # 按 **user 条数** 算：到「阈值 + 缓冲」（默认 60+10=70 条 user）才强制裁，
        # 窗口整体长度仍由 keep 那条线兜住，不会无限长。
        # Pending input is not itself a cut target; do not record empty cuts.
        if counted_before <= keep:
            return None
        # v3.75（用户本轮第 5 条）：**不是请求前**的裁切要等到「阈值 + 缓冲」才动手。
        # 用户原话：「没说还没触发过的消息到 60 条 user 就直接进行裁切啊，只有触发
        # 第 70 条缓冲才允许非触发下裁切」。请求前那一次（before_request）必须把
        # 窗口压到 keep 才发得出去，仍旧按 60 走；idle_check / buffer 这类「没人说话
        # 时顺手裁」的动作，攒不到 70 就别动——否则窗口里的 60 条还没进过一次请求
        # 就被裁掉，快照上一根柱子都没有。
        # v4.11（用户 m17596 第 1 条）：决策判要回之后的那一次（trigger="decision"）
        # 也按阈值 60 走——用户原话「决策执行的时候也可以触发裁切 就是按设置的60来」。
        # 它跟 idle_check 一样不是请求前裁切，所以仍旧单独落一份裁切快照（橙柱）。
        trim_timing = ""
        if smart:
            if user_total_before >= hard:
                trim_timing = "hard"
            elif smart_source in ("decision", "reply") and user_total_before >= threshold:
                trim_timing = "model"
            else:
                return None
        else:
            need = threshold if trigger in ("before_request", "decision") else hard
            if user_total_before < need:
                return None

        if str(getattr(plugin, "trim_strategy", "mechanical")) == "llm" and not self._llm_warned:
            self._llm_warned = True
            logger.warning("[multi-decision] trim_strategy=llm 尚未实现，本次及后续仍按机械裁切执行")
        protect = bool(plugin.eff("protect_tool_groups", sid))
        before_chars = self._chars(st.messages)
        before_msgs = list(st.messages)
        # v4.52（用户 m28586 第 6 项）：待发与「历史留几条」都在这里算好，一路带进
        # plan —— 裁切现在要「先落快照、再动刀」，快照里也得有这份待发。
        try:
            pend_msgs = self._pending_messages(st, blacklist=False)
        except Exception:  # pragma: no cover - 待发坏了也不能挡住裁切
            logger.exception("[multi-decision] 生成待发消息失败，保留条数退回原口径")
            pend_msgs = []
        pend_all = count_messages(pend_msgs)
        # v3.89（用户 m05321 第 2 条）：保留条数要**把待发一起算**——待发下一轮就会
        # 并进窗口，历史还按满 keep 留的话，裁完立刻又挨着触发线。
        # v4.52（用户 m28586 第 6 项）：原来直接 max(1, keep - pend_all)，待发比 keep
        # 还多时历史只剩 1 条（实测 67 → 4 条、user 直接归零），一次裁掉一整片。
        # 现在兜一个下限：历史至少留 keep 的一半，剩下的等待发并进窗口后再裁。
        keep_hist = max(1, keep - pend_all)
        keep_floor = max(1, keep // 2)
        if keep_hist < keep_floor:
            keep_hist = keep_floor
        keep_hist = min(keep_hist, keep)
        return {
            "st": st,
            "keep": keep,
            "trim_timing": trim_timing,
            "protect": protect,
            "before": before,
            "counted_before": counted_before,
            "user_before": user_before,
            "pending_before": pending_before,
            "user_total_before": user_total_before,
            "before_chars": before_chars,
            "before_msgs": before_msgs,
            "pend_msgs": pend_msgs,
            "pend_all": pend_all,
            "keep_hist": keep_hist,
        }

    def _trim_apply(self, sid: str, plan: dict) -> Optional[dict]:
        """按 plan 真的裁窗口。返回 None＝一条也没裁掉（空裁，不记账）。

        这一段只改 st.messages 与 st.framework_seen_ids，不写任何记录。
        """
        st = plan["st"]
        keep = plan["keep"]
        protect = plan["protect"]
        before = plan["before"]
        counted_before = plan["counted_before"]
        user_before = plan["user_before"]
        before_msgs = plan["before_msgs"]
        # v4.30：裁切只移除正文，不遗忘已接收身份（含尚未被框架回传的发送回显）。
        seen = dict.fromkeys(st.framework_seen_ids)
        for mid in sorted(ids_of(before_msgs)):
            seen.pop(mid, None)
            seen[mid] = None
        st.framework_seen_ids = list(seen)[-4096:]
        # v3.89（用户 m05321 第 2 条）：保留条数要**把待发一起算**。
        # 用户原话：「刚才70条触发的时候，是保留了30条真历史+剩下接近20条待发的，
        # 导致下次窗口距离裁切线依旧很近，应该是计算待发的情况下裁切，也就是大概剩
        # 10条左右的历史+20条左右的待发」。原来 keep 只按窗口算，裁完 30 条历史，
        # 待发那 20 条下一轮照样并进来 → 立刻 50 条，离 70 条只差 20，很快就又裁。
        # 现在历史只留 keep - 待发条数；待发本身就超过 keep 时留 1 条（历史不能空）。
        pend_msgs = plan.get("pend_msgs")
        if pend_msgs is None:
            try:
                pend_msgs = self._pending_messages(st, blacklist=False)
            except Exception:  # pragma: no cover - 待发坏了也不能挡住裁切
                logger.exception("[multi-decision] 生成待发消息失败，保留条数退回原口径")
                pend_msgs = []
        pend_all = plan.get("pend_all")
        if pend_all is None:
            pend_all = count_messages(pend_msgs)
        keep_hist = plan.get("keep_hist")
        if keep_hist is None:
            # v4.52（用户 m28586 第 6 项）：跟 _trim_gate 同一套兜底——待发就把保留
            # 条数吃光时，历史至少留一半，别砍到只剩 1 条把窗口清空。
            share = keep - pend_all
            if share < max(1, keep // 2):
                share = max(1, keep // 2)
            keep_hist = share
        hist_before = before_msgs
        # 2026-12-22（用户）：改成三段式流水线「先去噪预处理 → 按 keep_hist 裁切 → 队首收尾与微补位」，
        # 避免先硬砍到 20 条再删视频/转发/表情/旧图，最后只剩不到 20 条有效对话。
        pre_removed: list = []
        extra_removed: list = []
        work = list(st.messages)
        # v36（用户 m39593 图4）：裁切优化默认开——队首多余的纯图/单表情/无头 assistant、
        # 收尾后的安全补位、顶部「未进入上下文」跳过项，归这一开关统一管；核心去噪/保护开关不受它影响。
        _trim_opt = self._bool_eff("trim_optimizations", sid, True)
        # 在预处理摘掉旧决策注记前，先记下「紧跟决策注记的纯图/表情」，供队首收尾兜底识别。
        _paired_note_ids = {
            id(work[i])
            for i in range(max(0, len(work) - 1))
            if (str(_get(work[i], "role") or "") == "user"
                and _is_head_trim_image_message(work[i])
                and is_decision_note(work[i + 1]))
        }
        # 阶段 1：预处理去噪（在全量历史上先剔除噪声，再算 keep_hist，天然留满有效消息）。
        if (self._bool_eff("link_card_skip_context", sid, False)
                or self._bool_eff("trim_link_cards", sid, True)):
            _kept_rows = []
            for _m in work:
                if (str(_get(_m, "role") or "") == "user"
                        and is_video_card_only_message(_get(_m, "content"))):
                    pre_removed.append(_m)
                    continue
                _kept_rows.append(_m)
            if len(_kept_rows) != len(work):
                work[:] = _kept_rows
        if self._bool_eff("trim_forward_messages", sid, True):
            _kept_rows = []
            for _m in work:
                if is_forward_user_message(_m):
                    pre_removed.append(_m)
                    continue
                _kept_rows.append(_m)
            if len(_kept_rows) != len(work):
                work[:] = _kept_rows
        _trim_stickers = self._bool_eff("trim_sticker_messages", sid, True)
        if _trim_stickers:
            _kept_rows = []
            _seen_media = set()
            for _m in work:
                _sticker = _is_trim_sticker_message(_m)
                _digest = _single_image_content_digest(_m) if (_sticker or is_single_image_message(_m)) else ""
                if _sticker:
                    if _digest:
                        _seen_media.add(_digest)
                    pre_removed.append(_m)
                    continue
                # 同一张纯图在窗口里重复出现：第 2 次及以后按表情包噪声裁掉，首张不动。
                if _digest and _digest in _seen_media:
                    pre_removed.append(_m)
                    continue
                if _digest:
                    _seen_media.add(_digest)
                _kept_rows.append(_m)
            if len(_kept_rows) != len(work):
                work[:] = _kept_rows
        if self._bool_eff("trim_image_messages", sid, True):
            trim_image_groups(
                work,
                max(0, self._int_eff("trim_image_keep_groups", sid, 3)),
                is_pure_image_fn=_is_pure_image_message,
                sender_fn=lambda m: sender_key_of(text_of_content(_get(m, "content"))),
                removed_out=pre_removed,
            )
        assistant_trimmed = 0
        if self._bool_eff("keep_assistant_enabled", sid, True):
            _keep_groups = max(1, self._int_eff("keep_assistant_groups", sid, 2))
            assistant_trimmed = trim_assistant_groups(work, _keep_groups,
                                                      removed_out=pre_removed)
            if assistant_trimmed and protect and work:
                clean_orphans(work, removed_out=pre_removed)
        # 阶段 2：在已去噪的窗口上按 keep_hist 裁切。
        denoised_before_cut = list(work)
        split_removed: list = []
        # 用户 m33527：去噪后的同轮保护做成开关（默认开）；关掉时不传 turn_sender_fn，
        # trim_by_count 回到没这层保护的旧切法。
        _turn_protect = self._bool_eff("protect_turn_messages", sid, True)
        cut = trim_by_count(work, keep_hist, protect=protect, user_only=False,
                            removed_out=split_removed,
                            turn_sender_fn=((lambda m: sender_key_of(text_of_content(_get(m, "content"))))
                                            if _turn_protect else None))
        cut_pool = list(denoised_before_cut[:cut]) if cut > 0 else []
        # 阶段 3：队首收尾整理（紧跟/曾紧跟注记的纯图或单表情、无头 assistant）。
        # v36：整段归「裁切优化」开关；关掉时保留裁切后的原样，只保留保护工具的孤立清理。
        if _trim_opt:
            _allow_burst_head = self.burst_merge_enabled(sid)
            while work:
                _head = work[0]
                try:
                    _role = _head.get("role") if isinstance(_head, dict) else getattr(_head, "role", "")
                except Exception:
                    _role = ""
                _role = str(_role or "")
                if _role == "user":
                    if id(_head) in _paired_note_ids and _is_head_trim_image_message(_head):
                        extra_removed.append(work.pop(0))
                        continue
                    _pure_run = _leading_pure_image_run(work, allow_burst=_allow_burst_head)
                    if _pure_run > 0:
                        for _ in range(_pure_run):
                            extra_removed.append(work.pop(0))
                        continue
                if _role == "assistant" and not (protect and _get(_head, "tool_calls")):
                    extra_removed.append(work.pop(0))
                    continue
                break
            if protect and work:
                clean_orphans(work, removed_out=extra_removed)
        elif protect and work:
            clean_orphans(work, removed_out=extra_removed)
        # 阶段 3b：若队首收尾导致计入条数低于 keep_hist，从「已去噪且刚被截掉」的尾部安全补位。
        if _trim_opt and extra_removed and cut_pool:
            _cur_cnt = count_messages(work)
            while _cur_cnt < keep_hist and cut_pool:
                _cand = cut_pool[-1]
                _crole = str(_get(_cand, "role") or "")
                # 只补安全的 user 消息（跳过 tool / assistant / 曾配对注记的纯图，避免把刚删的无头内容又补回来）。
                if (_crole != "user"
                        or id(_cand) in _paired_note_ids
                        or (_trim_stickers and _is_trim_sticker_message(_cand))):
                    break
                _cw = weight_of(_cand)
                if _cw <= 0 or _cur_cnt + _cw > keep_hist:
                    break
                cut_pool.pop()
                work.insert(0, _cand)
                _cur_cnt += _cw
        st.messages[:] = work
        cut_extra = len(pre_removed) + len(extra_removed)
        cut_msgs = list(pre_removed) + list(cut_pool) + list(split_removed) + list(extra_removed)
        # cut==0 但条数没少、计入条数变少了 = 只把窗口第一条（一条装着十几条群
        # 消息的打包 user）劈了一刀。被劈掉的那半段也是真实消息，得进中期摘要，
        # 否则摘要出现缺口（审查 bug）
        # 第八批 L05：裁切后的条数/用户条数只在这里算一次，「打包 user 被劈开」的判定
        # 与后面的空裁判断都用这一份，不再对同一份 messages 重复遍历。
        after = st.size()
        counted_after = count_messages(st.messages)
        user_after = count_user_messages(st.messages)
        after_chars = self._chars(st.messages)
        if cut <= 0 and before_msgs and not cut_msgs and (
            counted_after < counted_before or user_after < user_before
        ):
            # 只劈了一刀：摘要写被劈掉的那半段，别把保留下来的半段也当成裁掉的
            cut_msgs = list(split_removed) or [before_msgs[0]]
        # v3.72（用户 m33207 第 3 条）：一条都没裁掉就别留记录。以前这种「空裁」
        # 照样写一条（cut=0、before == after），页面上一堆「24 条就裁了」，
        # 实际窗口一点没变。真劈了一刀（cut_msgs 非空）的情况不算空裁。
        if (cut <= 0 and after == before and counted_after == counted_before
                and user_after == user_before and not cut_msgs):
            logger.debug(
                f"[multi-decision] {sid} 裁切空转（窗口 {before} 条已到保留 "
                f"{keep}，待发 {pend_all} 条），跳过"
            )
            return None
        self._trim_skipped(st, before_msgs, drop_leading=_trim_opt)
        return {
            "cut": cut,
            "cut_extra": cut_extra,
            "cut_msgs": cut_msgs,
            "assistant_trimmed": assistant_trimmed,
            "after": after,
            "counted_after": counted_after,
            "user_after": user_after,
            "after_chars": after_chars,
            "pend_msgs": pend_msgs,
            "pend_all": pend_all,
            "keep_hist": keep_hist,
        }

    @staticmethod
    def _trim_skipped(st, before_msgs, *, drop_leading=False) -> None:
        """Rebase only on a committed cut, including a split packed user row."""
        if getattr(st, "observations", None):
            from .observations import prune
            prune(st, before_msgs)
        if not getattr(st, "skipped", None):
            return
        before_exp = expand_packed_messages(before_msgs)
        after_exp = expand_packed_messages(st.messages)
        removed = len(before_exp) - len(after_exp)
        if removed <= 0:
            return
        # 裁切不只删前缀：assistant 分组、转发、纯图清理也会删掉跳过项后面的消息。
        # 不能拿总删除数直接减 full_at，否则跳过项会被推得比实际更靠前。
        # 按裁前/裁后实际存活的消息序列对齐，只数插入点以前还剩几条。
        def _match_key(msg):
            ids = tuple(sorted(ids_of([msg])))
            return ("id", ids) if ids else ("fp", fingerprint(msg))
        old_keys = [_match_key(m) for m in before_exp]
        new_keys = [_match_key(m) for m in after_exp]
        matched_old = []
        matcher = SequenceMatcher(None, old_keys, new_keys, autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                matched_old.extend(range(i1, i1 + (j2 - j1)))
        matched_old.sort()
        first_kept = matched_old[0] if matched_old else len(before_exp)
        surviving = ids_of(st.messages)
        dropped = ids_of(before_msgs) - surviving
        kept = []
        for row in st.skipped:
            if not isinstance(row, dict):
                continue
            if row.get("mid") in dropped:
                continue
            pos = row.get("full_at")
            if isinstance(pos, int):
                if pos < first_kept:
                    continue
                new_pos = sum(1 for old_i in matched_old if old_i < pos)
                # v36（用户 m39593 图4）：裁切优化开时，落在第一个保留消息紧前面的跳过项
                # 会重定位到开头第 0 条；它不属于上下文，顺手清掉，别让画面第一条又是「未进入上下文」。
                if drop_leading and new_pos <= 0:
                    continue
                row = dict(row, full_at=new_pos)
                if row.get("after_mid") in dropped:
                    row["after_mid"] = ""
            else:
                # 没有位置的老跳过行会被 _exclusion_rows 统一摆到最前面；优化开时一并清掉。
                if drop_leading:
                    continue
                if row.get("after_mid") in dropped and row.get("before_mid") not in surviving:
                    continue
            kept.append(row)
        st.skipped[:] = kept

    def _trim_snapshot_pre(self, sid: str, plan: dict, trigger: str) -> str:
        """先把「裁前窗口 + 待发」落成一份快照，再动刀（v4.52，用户 m28586 第 6 项）。

        以前快照是在裁完之后写的，中间还隔着中期摘要与窗口日志；请求前那次裁切
        （trigger=before_request）更是压根不写快照——被裁掉的那批既不在任何一份
        快照里，也进不了摘要，记录页上就是「中间凭空少了一段」。
        现在顺序反过来：这份快照的内容就是裁切那一刻的完整上下文，裁完只回填
        after 那几个数（_trim_record 里做）。
        """
        try:
            rlog = getattr(self.plugin, "request_log", None)
            if rlog is None:
                return ""
            pend_msgs = list(plan.get("pend_msgs") or [])
            snap = list(plan.get("before_msgs") or []) + pend_msgs
            view = view_of(snap, raw_sid=self.raw_sid(sid))
            if pend_msgs:
                for it in view[max(0, len(view) - len(pend_msgs)):]:
                    it["pending"] = True
            cut = {
                "ts": time.time(),
                "before": plan.get("before") or 0,
                "counted_before": plan.get("counted_before") or 0,
                "user_before": plan.get("user_before") or 0,
                "pending_before": plan.get("pending_before") or 0,
                "user_total_before": plan.get("user_total_before") or 0,
                "after": 0,
                "counted_after": 0,
                "user_after": 0,
                "user_total_after": 0,
                "after_chars": 0,
                "trigger": trigger,
                "skipped": plan.get("skipped", []),
                "observations": plan.get("observations", []),
            }
            cut.update({key: plan[key] for key in ("trim_timing", "trim_signal_source", "trim_signal_event_id")
                        if plan.get(key)})
            return str(
                rlog.write_trim_snapshot(sid, snap, cut, view=view, pending_n=len(pend_msgs)) or ""
            )
        except Exception:
            logger.debug("[multi-decision] 先写裁切快照失败（已吞掉）", exc_info=True)
            return ""

    def _trim_snapshot_drop(self, path: str) -> None:
        """裁切最后一条也没裁掉时，把刚才先写的那份快照撤掉。"""
        if not path:
            return
        try:
            rlog = getattr(self.plugin, "request_log", None)
            if rlog is not None:
                rlog.discard_round(path)
        except Exception:
            logger.debug("[multi-decision] 撤销裁切快照失败（已吞掉）", exc_info=True)

    def _trim_record(self, sid: str, plan: dict, done: dict, trigger: str,
                     event_id: str, snap_path: str = "", deferred: bool = False) -> dict:
        """记账：状态计数、裁切记录、轮次身份、中期摘要、快照、一行 info 日志。

        这里不改窗口内容，只写。返回值就是 maybe_trim 的返回值（record）。
        """
        plugin = self.plugin
        st = plan["st"]
        keep = plan["keep"]
        protect = plan["protect"]
        before = plan["before"]
        counted_before = plan["counted_before"]
        user_before = plan["user_before"]
        pending_before = plan["pending_before"]
        user_total_before = plan["user_total_before"]
        keep_hist = done["keep_hist"]
        pend_msgs = done["pend_msgs"]
        pend_all = done["pend_all"]
        before_chars = plan["before_chars"]
        before_msgs = plan["before_msgs"]
        cut = done["cut"]
        cut_extra = done["cut_extra"]
        cut_msgs = done["cut_msgs"]
        after = done["after"]
        counted_after = done["counted_after"]
        user_after = done["user_after"]
        after_chars = done["after_chars"]
        now = time.time()
        st.trimmed += 1

        record = {
            "ts": now,
            "sid": sid,
            "before": before,
            "after": after,
            "counted_before": counted_before,
            "counted_after": counted_after,
            # v3.23：真正触发裁切的是这两个（只数用户消息），counted_* 仍记全量留档
            "user_before": user_before,
            "user_after": user_after,
            # v3.71（用户 m23596 第 3 条）：触发时把待发一起算了，这两个字段说明
            # 多出来的那部分是待发；user_before / user_after 仍是窗口内口径。
            "pending_before": pending_before,
            "user_total_before": user_total_before,
            # v3.89（用户 m05321 第 2 条）：这次裁切实际按多少条历史留的
            # （= window_keep - 待发计入条数），以及待发一共几条原始项
            "keep_hist": keep_hist,
            # v3.89 那条注释从重构起就少了一直没写进 record 的字段：待发一共几条原始项
            # （= 折叠前的条数，和 keep_hist 同一口径）。用户 m26791 审查时补回。
            "pending_msgs": len(pend_msgs),
            "before_chars": before_chars,
            "after_chars": after_chars,
            "cut_index": cut + cut_extra,
            # 2026-12-18：按「保留 N 组 assistant 信息」额外摘掉的条数（不动 user）
            "assistant_trimmed": int(done.get("assistant_trimmed") or 0),
            # 切点是不是「直接按原始条数切」的位置；不是就说明被工具往返或计入口径挪过
            # cut 和 before 都是原始条数口径，keep 是计入条数口径。只在切点比
            # 基准更靠前（保护逻辑多切了）时才算被调整过，否则这字段恒为 True、
            # 记下来也没信息量（审查 bug）
            "tool_group_adjusted": bool(protect and cut > 0 and cut < max(0, before - keep)),
            "trigger": trigger,
            # v4.58（用户 m29554）：这次裁切是「判要回、等回复跑完才裁」的延迟裁切。
            # 它是在回复结束那一刻动的刀，橙标要挂在回复那一根上，不是决策那根——
            # 挂在决策上看着就像「刚判完要回就把窗口裁了」。
            "deferred": bool(deferred),
        }
        # final 先落盘请求、再裁切；把稳定事件身份一起记下来。
        request_log = getattr(plugin, "request_log", None)
        timing = {key: plan[key] for key in ("trim_timing", "trim_signal_source", "trim_signal_event_id")
                  if plan.get(key)}
        record.update(timing)
        if event_id:
            # 请求前裁切：这轮还没 flush，直接用调用方给的轮次身份，
            # 免得面板把这次裁切错标成上一轮（用户 m03343）
            record["event_id"] = event_id
            record["round_ts"] = now
        # v4.74（用户 m02687）：空闲巡检那一下（trigger=buffer）不是哪一轮引起的，
        # 以前照抄「最近一轮」的身份，隔了一两个小时也硬挂上去——橙标落到很早那根柱子上，
        # 裁切快照自己又画一根青柱，同一刀被数了两遍。这类裁切只留自己的快照，不挂轮次。
        elif request_log is not None and str(trigger or "") != "buffer":
            try:
                # v4.53（用户 m29175）：裁切快照 v4.52 起是「先落快照、再动刀」，
                # 它也会出现在轮次列表里。以前取 list_rounds(sid, 1) 正好取到这份
                # 自己刚写的快照，event_id 记成 trim-<毫秒>，走势图上就再也标不出
                # 「这一轮被裁过」。这里跳过裁切快照，只认真正的请求轮。
                latest = [
                    x for x in (request_log.list_rounds(sid, 20) or [])
                    if not (str(x.get("outcome") or "") == "trim" or x.get("trim_only") is True)
                ]
                if latest and float(latest[0].get("ts") or 0) <= now:
                    record["event_id"] = latest[0].get("event_id") or ""
                    record["round_ts"] = latest[0].get("ts") or 0
            except Exception:
                logger.exception("[multi-decision] 关联裁切轮次失败")
        if snap_path:
            # v4.74（用户 m02687）：这份裁切快照的文件名一起记下。走势图靠它认出
            # 「这一刀已经有柱子了」，不再给同一刀单独画一根青柱。
            record["snap_name"] = os.path.basename(str(snap_path))

        if self.log is not None:
            self.log.write(record)
        # v3.75（用户本轮第 5 条）：这种「没人说话时顺手裁」不挂在任何一次请求上，
        # 以前只留一行窗口日志，趋势图上就看不见——窗口在「实时快照」那根柱子里
        # 突然变短。现在单独落一份快照，列表里多一次独立记录。
        # v4.52（用户 m28586 第 6 项）：这份快照已经在裁之前写好了（_trim_snapshot_pre），
        # 请求前那次裁切也照写。这里只把裁完的数补进去——一次裁切仍然只有一根柱子。
        fields = {
            "trim_after": after,
            "trim_after_user": user_after,
            "trim_counted_after": counted_after,
            "trim_user_total_after": user_after + int(pending_before or 0),
            **timing,
        }
        rlog = getattr(plugin, "request_log", None)
        if rlog is not None:
            if snap_path:
                try:
                    rlog.patch_round(snap_path, fields)
                except Exception:
                    logger.debug(
                        "[multi-decision] 回填裁切快照失败（已吞掉）", exc_info=True
                    )
            else:
                # 先写那一步失败（或老调用点没给路径）：退回「裁完再写」，别丢整份快照。
                try:
                    # v3.88：快照条数按它自己的内容算，不硬拔高。
                    # v3.89：快照 = 触发那一刻的完整内容，即**裁前窗口 + 攒着的待发**。
                    snap = list(before_msgs) + list(pend_msgs)
                    view = view_of(snap, raw_sid=self.raw_sid(sid))
                    if pend_msgs:
                        for it in view[max(0, len(view) - len(pend_msgs)):]:
                            it["pending"] = True
                    cut_rec = dict(record)
                    cut_rec.update(fields)
                    cut_rec["trim_user_total_before"] = int(user_total_before or 0)
                    cut_rec["trim_counted_before"] = int(counted_before or 0)
                    cut_rec["trigger"] = trigger
                    cut_rec["skipped"] = plan.get("skipped", [])
                    cut_rec["observations"] = plan.get("observations", [])
                    rlog.write_trim_snapshot(
                        sid, snap, cut_rec, view=view, pending_n=len(pend_msgs)
                    )
                except Exception:
                    logger.debug(
                        "[multi-decision] 写裁切快照失败（已吞掉）", exc_info=True
                    )
        logger.info(
            f"[multi-decision] {sid} 窗口裁切 {before} → {after} 条"
            f"（窗口内用户 {user_before} + 待发 {pending_before} = 合计 {user_total_before}，"
            f"历史留 {keep_hist} 条、待发 {pend_all} 条，"
            f"裁后用户 {user_after}，计 {counted_before} → {counted_after}，{trigger}）"
        )
        return record

    def _chars(self, messages: List[Any]) -> int:
        """按「真正发出去的文字」算字符数。

        多模态消息的 content 是数组，以前走 str(content) 会把 Python 字典表示算进去，
        一条带图消息能虚报几百字，裁切记录里的「字符 X → Y」就失真。
        """
        total = 0
        for msg in messages:
            content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", None)
            total += len(text_of_content(content))
        return total

    # ------------------------------------------------------------------ 收尾

    def clear(self, sid: str) -> None:
        self._model_sources.pop(self.raw_sid(sid), None)
        self._reply_views.pop(sid, None)
        self._decision_views.pop(sid, None)
        self._mention_results.pop(sid, None)
        self._states.pop(sid, None)

    def shutdown(self) -> None:
        # 退出前把私聊窗口强制落盘一次（限频会挡掉最后这几秒的变更）
        try:
            self._save_dm(force=True)
        except Exception:
            logger.debug("[multi-decision] 退出前私聊窗口落盘失败（已吞掉）", exc_info=True)
        self._states.clear()
        self._reply_views.clear()
        self._decision_views.clear()
        self._model_sources = {}  # 仅断开旧实例引用，不清空热重载寄存处
        self._mention_results.clear()
        # 退出前把媒体索引强制落盘：不然刚备份的副本重启后找不回来
        cache = _media_cache_root()
        if cache is not None:
            _index_save(cache, force=True)

    def blacklist_dropped_ids(self, sid: str = "") -> list:
        """窗口里被黑名单挡在请求之外的消息编号（页面画虚线用，用户 m32048 第 4 条）。

        窗口本体不动（页面照常显示），只是这些消息不会进请求上下文。
        """
        return [row["mid"] for row in self.blacklist_skip_rows(sid) if row.get("mid")]


# 任何改窗口的动作之后都刷一次寄存处。
# 包在方法外面而不是逐个里加，避免以后新增分支忘记存。
def _persist(fn):
    @functools.wraps(fn)
    def wrap(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        finally:
            self._save()
    return wrap


for _name in ("push_pending", "mark_pending", "push_skipped", "collect", "normalize",
              "maybe_trim", "commit_decision",
              "forget", "clear"):
    setattr(WindowManager, _name, _persist(getattr(WindowManager, _name)))

def nick_parts(raw) -> tuple:
    """从一行消息头里取 `(昵称, 群名片)`；没有群名片时第二项是空串。

    3.3.0 的群消息头是 `[user_nickname: 昵称, group_nickname: 群名片, user_id: 号]`，
    群名片为空时整段不出现。展示名仍旧用昵称，群名片只用来把消息头拼回框架原样。
    """
    m = _NICK_LINE_RE.search(str(raw or ""))
    if not m:
        return "", ""
    return (m.group(1) or "").strip(), (m.group(2) or "").strip()

def _auto_frame_plan(im, frames: int) -> tuple:
    """自动档：先去重拿关键帧，再决定拼几格（用户 m13967）。

    关键帧不超过 25 个就全用上（有几个拼几格）；超过 25 个就按变化量丢到 25 个，
    首尾保留。返回 (去重后的关键帧数, 要拼的下标)。
    """
    keys = _key_frames_scored(im, frames)
    n = len(keys)
    kidx = [i for i, _ in keys]
    sigs = _frame_sigs(im, kidx)
    return n, _pick_frames(keys, min(n, _DERIVE_AUTO_MAX), sigs, _frame_sharp(im, kidx))

def forward_refs_for(text: str, mid: str, raw_sid: str = "") -> list:
    """这条消息是转发时，按策略取要挂进请求的图。"""
    return forward_refs_plan(text, mid, raw_sid)[0]

def _key_frames(im, frames: int) -> list:
    """只要下标的那一版（测试和别处用）。"""
    return [i for i, _ in _key_frames_scored(im, frames)]
