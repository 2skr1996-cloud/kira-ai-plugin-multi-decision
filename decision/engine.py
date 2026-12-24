"""决策引擎：计数 → 判定 → 抖动合并 → 队列串行 → 结算。

设计见框架文档第 3 章。本模块管「要不要回」和「什么时候回」，
并在 ON_LLM_REQUEST 处把窗口快照交给窗口模块（第 4 章）。
"""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
from html import unescape as _html_unescape
from collections import deque
from urllib.parse import urlsplit
import json
import random
import re
import time
import uuid
from typing import Optional
from types import SimpleNamespace

from core.chat.message_elements import Emoji, File, Image, Record, Sticker, Text, Video
from core.logging_manager import get_logger

try:
    from core.prompt_manager import Prompt
except Exception:  # 测试桩 / 老版本框架没有这个模块
    Prompt = None

from .forward_fetch import fetch_forward_items, remember_by_mid, media_for_mid
from .reference_guard import blocks_reference_delivery
from ..state.session_state import SessionState
from ..state.sids import normalize_sid
from ..state.tool_call_log import decision_tool_calls
from ..state.summary_module import summary_task_kind
from ..state.subagent_handoff import (attach_handoff_note, attach_wait_note, project_handoff_history,
                                    read_subagent_turn, running_children)
from ..state.subagent_tools import is_web_search_return, native_tool_policy, subagent_return_name
from ..state.subagent_usage import (
    collect_subagent_usage, preset_name, session_preset, take_observations,
)
from ..state.retry_history import RETRY_META
from ..state.image_labels import ImageLabel
from ..state.reply_media import ReplyMediaAdapter, image_paths, message_image_paths
from ..state.media_rescue import apply_placeholder, needs_rescue, rescue_in_background, strip_sticker_name
from ..state.reply_delivery import REPLY_ATTEMPT, ReplyDeliveryGuard, qq_partial_id
from ..state.reply_publication import REPLY_PUBLICATION, ReplyPublicationGuard
from ..state import compat
from ..state.model_pool import NoReplyModel, client_identity, plan_for, pool_for
from ..state.patch_gate import require_callable
from ..state.sticker_delivery import send_decision_sticker, settle_sends, sticker_echo
from ..window.buffer import ids_of
from ..window.split import (_looks_image, mark_mention, split_user_content,
                            message_mentions_self, native_slots, self_at_names_of_message,
                            self_ids_of_message, at_display_name,
                            rewrite_self_at_tags)
from ..window.smart_trim import decision_trim_status, split_reply_trim_status

# 「不触发短语」比对前先剥掉这些：句尾标点、空白、常见装饰符。
# 只比「整条消息 == 短语」，不做包含匹配——否则清单里加个「好」字，
# 所有带「好」的话都会被吞掉。
_PHRASE_STRIP = ' \t\r\n，。！？!?~～、,.;；:：…·•—-_*#@\'"“”‘’'

#: 定时轮（没有新消息也能跑一轮）的触发原因。这些轮次 flush 选不中任何事件，
#: 只能拿「上一条事件」伪造一次投递；模板丢了就等于这一轮发不出去。
_TIMER_REASONS = ("silent", "buffer", "curve", "adaptive", "probability", "count")

#: 其中连缓冲里也没有事件的（buffer 轮本身来自缓冲，不在此列）。
_TIMER_NO_EVENT_REASONS = ("silent", "curve", "adaptive", "probability", "count")
_SUBAGENT_RETURN = "subagent_completed"
_SUBAGENT_NOTICE_TTL = 900
_SUBAGENT_NOTICE_LIMIT = 512


def _is_subagent_return(message) -> bool:
    return bool(getattr(message, "_mdp_subagent_completion", None))


def _effort_client(client, effort: str):
    """给回复模型套一层「思考等级」（用户 m01994）。

    框架在 ON_LLM_REQUEST 里按 ``isinstance(m, LLMModelClient)`` 过滤 model_group，
    普通代理对象会被直接丢掉，所以这里必须是真的子类；取不到基类就原样返回，
    宁可这一轮不带思考等级，也不能让回复发不出去。
    """
    level = str(effort or "").strip().lower()
    if not level or client is None:
        return client
    base = compat.llm_client_base(client)
    if base is None:
        return client

    class _EffortClient(base):
        def __init__(self, inner, level: str):
            super().__init__(getattr(inner, "model", None))
            self._inner = inner
            self._level = level

        async def chat(self, request, **kwargs):
            kwargs.setdefault("reasoning_effort", self._level)
            return await self._inner.chat(request, **kwargs)

    try:
        return _EffortClient(client, level)
    except Exception:
        return client
def _is_dm_sid(sid: str) -> bool:
    """这个 sid 是不是私聊（认 dm:1 / dm_1 / 桃华:dm:1 三种写法）。

    v3.70（用户 m21533 第 3 条）：曲线与动态调整不对私聊开放，判定前先看这里。
    """
    for part in str(sid or "").split(":"):
        p = part.strip().lower()
        if p == "dm" or p.startswith("dm_") or p.startswith("dm-"):
            return True
    return False


def _slot_hhmm(slot) -> str:
    """把 48 格里的槽位换成 HH:MM（v3.73，用户 m24640 第 5 条）。"""
    try:
        n = max(0, min(48, int(slot)))
    except (TypeError, ValueError):
        return ""
    return "%02d:%02d" % (n // 2, (n % 2) * 30)


def _band_target(raw, high: float):
    """解析曲线段里的目标值（tr = 目标回复次数/天、tp = 目标回复概率 %）。

    v3.71（用户 m23596 第 5/8 条）：坏值、负数、0 一律当「没设目标」（回 0），
    这样老配置（段里只有 s/e/v）读出来就是「这一段不自动调」。
    """
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 0
    if val <= 0:
        return 0
    val = min(float(high), val)
    if high > 1000:
        return int(round(val))
    return round(val, 1)


def _band_day_target(raw, idx: int, high: float):
    """从「按星期分」的 7 元数组里取第 idx 天（0 = 周一）的目标值。

    v3.81（用户 m02645 图3）：开了「使用星期数据」后，每段的目标不再只有一个统一值，
    而是周一..周日各一个（段上的 trw / tpw）。哪天没单独设（0 或空）就回 0，
    调用方再回落到统一的 tr / tp。
    """
    if not isinstance(raw, (list, tuple)) or len(raw) != 7:
        return 0
    try:
        return _band_target(raw[int(idx)], high)
    except (IndexError, TypeError, ValueError):
        return 0


def _norm_phrase(text: str) -> str:
    return str(text or "").strip(_PHRASE_STRIP).lower()
from ..window.manager import (
    clean_content,
    clean_decision_timing,
    decision_timing_fields,
    sanitize_native_refs,
    _media_from_db,
    shrink_content,
    shrink_timestamp,
    strip_group_tags,
    stamp_assistant_time,
    is_decision_note,
    is_tool_note,
    tool_media_from_records,
    _data_root,
    text_of_content,
    media_list,
    is_notice_shell_text,
    pending_tags,
    has_text_body,
    has_video_card,
    is_video_card_only_message,
    strip_file_placeholders,
    strip_link_card_placeholders,
    strip_video_card_segments,
    strip_error_messages,
)

logger = get_logger("multi_decision", "orange")

# 投递后多久还没结算就强制解锁。正常一轮 5 步以内几十秒，200s 足够宽裕。
BUSY_WATCHDOG = 200.0
# 用户 m01587：整轮回复的总时长上限（默认 10 分钟）。看门狗改成按「无进展」计时后，
# 单步卡住由 watchdog_seconds 兜，整轮跑太久由这个总上限兜。
BUSY_WATCHDOG_TOTAL = 600.0
# 用户 m26142 第 1 条：「判要回后等回复跑完再裁」的兜底时限。超过这个秒数还没等到
# 收束（异常 / 看门狗没兜住），就当那一轮已经结束，裁切照常走，免得把裁切永久锁死。
_TRIM_AFTER_TTL = 180.0
# 看门狗放掉的那一轮如果没重试成功，后面同一会话的一条成功回复就算「接续补上」，
# 但只认这段时间之内的：隔了一夜再回，跟那一轮已经没关系了。
WATCHDOG_RECOVER_SECONDS = 3600.0
# 请求出错后自动重试的次数与间隔是设置项（retry_max / retry_delay，v2.72），
# 别再在这儿写常量：写了也不生效，以后按常量改会以为改错地方。


#: 框架的 format 模板里引用了两个没被传入的变量，渲染会直接抛
#: UndefinedError: 'message_types' is undefined。assemble_prompt 里是
#: "".join(p.to_string() ...)，一抛整段 system 就没了，模型看不到输出格式要求。
#: 这里给一份兜底文本，渲染失败时把占位符替换掉、降级成静态文本。
#: 框架认定「动态」、组装时会往前插的段名（见 core/provider/llm_model.py）
_DYNAMIC_TAIL_NAMES = ("sessions", "chat_env", "time")

#: 动态段里这两段不再注入（m27316）。系统提示词已写清身份与账号，
#: 群里这两段还会把群名带进来，跨群前缀就此分叉，纯属白占 token。
_NOISY_PROMPT_NAMES = ("sessions", "chat_env")

_TEMPLATE_FALLBACK = {
    "message_types": (
        "<text> 文本内容\n"
        "<emoji> 表情 ID\n"
        "<poke> 戳一戳目标用户 ID\n"
        "<img> 生图提示词（可带 path 属性引用参考图）\n"
        # v3.54（用户 m14082「早上的几条消息 bot 会重复发送」）：模型拿不准表情
        # 该怎么写，就一版写标签、一版在正文里内联 [Emoji 128]，两条都发出去。
        # 这条规矩写进输出格式后，2026-10-25 早间那种成对重复的写法不会再被当成
        # 「两种都可以」来发挥（真跑偏了还有 main.py 的回复收口兜底）。
        "<emoji> 只能用这个标签写，不要写成 [Emoji 128] 这样的文字；"
        "同一条内容只写一遍。"
    ),
    "root_tags": "",
}


def _tag_prompt_of(tag_set) -> Optional[str]:
    """框架这一刻真正会给的标签清单（适配器 tag_set 里那份）。

    用户 m08614：`core.tag.tag_registry` 只装插件自己注册的 tag，内置的
    <text>/<at>/<reply> 这些在适配器的 tag_set 里，从注册表读永远是空的，
    快照就记成了插件写死的四条兜底。hook 拿得到 tag_set，直接问它要。
    """
    if tag_set is None:
        return None
    try:
        text = tag_set.to_prompt()
    except Exception:
        return None
    return text if isinstance(text, str) else None


def _tag_root_prompt_of(tag_set) -> Optional[str]:
    """同上，<msg> 之外的控制标签；没有就是空串。"""
    if tag_set is None:
        return None
    try:
        root = tag_set.to_root_prompt()
    except Exception:
        return None
    if not isinstance(root, str):
        return None
    return f"此外，你可以在<msg>标签外使用以下控制标签（与<msg>同级）：\n{root}" if root.strip() else ""


def _framework_tag_prompt() -> Optional[str]:
    """插件自己注册的 tag（core.tag.tag_registry），tag_set 拿不到时的次选。

    取不到就返回 None，调用方退回 _TEMPLATE_FALLBACK。
    """
    try:
        from core.tag import tag_registry
        return "\n".join(str(getattr(t, "description", "") or "")
                         for t in tag_registry.get_all())
    except Exception:
        return None


def _framework_root_tag_prompt() -> Optional[str]:
    """同上，<msg> 之外的控制标签；没有就是空串。"""
    try:
        from core.tag import tag_registry
        root = "\n".join(str(getattr(t, "description", "") or "")
                         for t in tag_registry.get_all_root())
    except Exception:
        return None
    return f"此外，你可以在<msg>标签外使用以下控制标签（与<msg>同级）：\n{root}" if root else ""


def _fill_late_template_kwargs(p, tag_set=None) -> bool:
    """把框架稍后才填的模板变量先补上，返回是否补了东西。

    format 段的 {{ message_types }} / {{ root_tags }} 由框架在 ON_LLM_REQUEST
    之后才填（core/workflow/src/im/stages/assemble.py），hook 里提前渲染必然
    缺变量。这里按框架稍后会算出来的同一份清单先补上：快照和预览看到的就是
    真实请求那一份，框架稍后还会用同样的值覆盖一次。

    用户 m08614：清单优先问 hook 传进来的 tag_set（框架 assemble 用的就是它），
    拿不到才退回插件注册表，最后才是写死的兜底。
    """
    kw = getattr(p, "kwargs", None)
    if not isinstance(kw, dict):
        return False
    added = False
    if "message_types" not in kw:
        text = _tag_prompt_of(tag_set)
        if text is None:
            text = _framework_tag_prompt()
        kw["message_types"] = text if (text or "").strip() else _TEMPLATE_FALLBACK["message_types"]
        added = True
    if "root_tags" not in kw:
        text = _tag_root_prompt_of(tag_set)
        if text is None:
            text = _framework_root_tag_prompt()
        kw["root_tags"] = text if text is not None else _TEMPLATE_FALLBACK["root_tags"]
        added = True
    return added

def emoji_repr(element) -> str:
    """把一个表情元素还原成框架历史里那种文字：[Emoji 汪汪 (ID: 277)]。

    QQ 表情在框架里既没有图片也没有本地文件，只有一个 id（大表情甚至只剩
    数字）。框架自己把它写成 "[Emoji 427]" 存进记忆，页面要显示真图就得走
    同一条渲染链路，所以这里照原样拼回去（v3.25，用户 m46351 图1/图2）。
    """
    for getter in ("repr",):
        try:
            rep = getattr(element, getter, None)
        except Exception:
            rep = None
        if isinstance(rep, str) and rep.startswith("[Emoji"):
            return rep
    try:
        raw = str(element)
    except Exception:
        raw = ""
    if raw.startswith("[Emoji"):
        return raw
    eid = ""
    for attr in ("id", "emoji_id", "emojiId", "face_id", "face", "code"):
        try:
            val = getattr(element, attr, "")
        except Exception:
            val = ""
        if val is None or val == "":
            continue
        eid = str(val).strip()
        if eid:
            break
    name = ""
    for attr in ("name", "nickname", "summary", "desc"):
        try:
            val = getattr(element, attr, "")
        except Exception:
            val = ""
        if isinstance(val, str) and val.strip():
            name = val.strip()
            break
    if not eid:
        return "[Emoji]" if name else ""
    if name:
        return "[Emoji %s (ID: %s)]" % (name, eid)
    return "[Emoji %s]" % eid

# ---------------------------------------------------------------------------
# 合并转发：ON_MESSAGE 收到的是一条独立元素（repr 只有 "[Forward]"），
# extract_text 只认 Text/At/Emoji，media_kind 也认不出它，正文就是空串；
# push_pending 的判据「正文/媒体/原文全空就丢」于是把整条扔掉，待发列表里
# 永远看不到转发（用户 2026-10-24 图1/图2）。
# 框架历史里转发长这样（requests/*.json 的 user 内容）：
#   [Forward [2026-10-23 19:11:44] 昵称: 正文\n\n[2026-10-23 19:12:09] 昵称: …]
# 这里按「类名/repr 像转发 + 元素里挂着消息列表」把它拼回同款格式，前端照常出卡。
# 不能 import 框架的 Forward 类：core 目录在本机读不了，只能按形状认。
_FORWARD_LIST_ATTRS = (
    # chains 放最前：框架 qq 适配器建的就是 Forward(chains=[MessageChain, …])，
    # 每个 chain 的 message_list 开头是一段 Text「[时间] 昵称: 」（im.py _process_forward_message）。
    "chains", "content", "messages", "message_list", "node_list", "nodes",
    "records", "items", "forward_messages", "msg_list", "list", "data",
)
# 嵌套转发只写一行摘要，不递归展开：一层卡片足够看清「这里有转发」，
# 全展开会让上下文翻几倍，还会和框架历史里的空尾巴对不上。
_FW_NEST_MAX = 80
# 只在第一次遇到转发时打一条结构日志，方便以后按真机字段校对（不刷屏）
_FORWARD_DEBUG_DONE = False


def _looks_forward(element) -> bool:
    try:
        name = type(element).__name__ or ""
    except Exception:
        name = ""
    if "forward" in name.lower():
        return True
    try:
        rep = str(element)
    except Exception:
        rep = ""
    return str(rep).strip().startswith("[Forward")


def _is_forward_message(message, text: str = "") -> bool:
    """这条消息本身是不是一条合并转发。

    用户 m17018 图2：转发里带视频是转发的内容，不是「这条消息是视频」，
    不该被「文件/视频不进上下文」整条挡掉。
    """
    if "[Forward" in str(text or ""):
        return True
    try:
        chain = getattr(message, "chain", None) or []
    except Exception:
        return False
    for element in chain:
        try:
            if _looks_forward(element):
                return True
        except Exception:
            continue
    return False

def _fw_time(obj) -> str:
    for attr in ("timestamp", "time", "ts", "send_time", "datetime", "date"):
        try:
            val = getattr(obj, attr, None)
        except Exception:
            val = None
        if val is None or val == "":
            continue
        if isinstance(val, (int, float)):
            try:
                return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(val)))
            except Exception:
                continue
        text = str(val).strip()
        if text:
            return text
    return ""


def _fw_name(obj) -> str:
    try:
        sender = getattr(obj, "sender", None) or getattr(obj, "from_user", None)
    except Exception:
        sender = None
    for holder in (sender, obj):
        if holder is None:
            continue
        for attr in ("card", "nickname", "name", "display_name", "user_name", "title"):
            try:
                val = getattr(holder, attr, None)
            except Exception:
                val = None
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _fw_is_chain(obj) -> bool:
    """MessageChain 不是 list 子类，只能按「挂着 message_list」认（message_utils.py:366）。"""
    try:
        lst = getattr(obj, "message_list", None)
    except Exception:
        return False
    return isinstance(lst, (list, tuple))


def _fw_elements_text(chain, depth: int = 0) -> str:
    """把一串元素拍平成文本：正文、艾特、表情、媒体占位；嵌套转发只留一行摘要。"""
    out = []
    try:
        seq = list(chain or [])
    except Exception:
        return ""
    for el in seq:
        if el is None:
            continue
        try:
            if isinstance(el, Text):
                out.append(el.text or "")
                continue
            if type(el).__name__ == "At":
                nm = str(getattr(el, "nickname", "") or getattr(el, "pid", "") or "")
                if nm:
                    out.append("@" + nm)
                continue
            if isinstance(el, Image):
                out.append("[Image attached]")
                continue
            if isinstance(el, Sticker):
                out.append("[Sticker attached]")
                continue
            if isinstance(el, Record):
                out.append("[Record attached]")
                continue
            if isinstance(el, Video):
                out.append("[Video attached]")
                continue
            if isinstance(el, File):
                out.append("[File attached]")
                continue
            if isinstance(el, Emoji):
                out.append(emoji_repr(el))
                continue
            # 用户 m19755：转发条目里的分享卡（夸克网盘这类）框架只给一段 JSON，落到下面
            # 的 repr 兜底就是单引号 Python dict，前端认不出卡、整段铺成了代码。
            if _looks_json_card(el):
                _card = _json_card_text(el)
                if _card:
                    out.append(_card)
                    continue
            if _looks_forward(el):
                if depth >= 1:
                    out.append(_forward_brief(el))
                else:
                    out.append(_forward_text(el, depth + 1) or "[Forward]")
                continue
            rep = getattr(el, "repr", None)
            if not isinstance(rep, str):
                rep = str(el)
            if rep and rep != "[Forward]":
                out.append(rep)
        except Exception:
            continue
    return "".join(out).strip()


def _fw_is_message(obj) -> bool:
    if isinstance(obj, str):
        return True
    if _fw_is_chain(obj):
        return True
    if isinstance(obj, dict):
        return any(k in obj for k in ("text", "message_str", "content", "nickname", "chain"))
    for attr in ("chain", "message_chain", "message_str", "content", "sender"):
        try:
            if getattr(obj, attr, None) is not None:
                return True
        except Exception:
            continue
    return False


def _fw_items(element) -> list:
    """找出转发元素里挂的那串「被转发的消息」。按属性名优先，再扫所有列表属性。"""
    for attr in _FORWARD_LIST_ATTRS:
        try:
            val = getattr(element, attr, None)
        except Exception:
            val = None
        if isinstance(val, (list, tuple)) and val and _fw_is_message(val[0]):
            return list(val)
    try:
        fields = vars(element)
    except Exception:
        fields = {}
    for val in list(fields.values()):
        if isinstance(val, (list, tuple)) and val and _fw_is_message(val[0]):
            return list(val)
    return []


_MEDIA_FETCH_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _url_host(url: str) -> str:
    """只取域名，日志里别把带 rkey 的整条链接写出去。"""
    try:
        return str(url or "").split("://", 1)[-1].split("/", 1)[0][:80]
    except Exception:
        return ""


def _url_for_log(url: str) -> str:
    """日志里用的链接：只留 scheme://host/path，查询串（可能带 rkey）一律丢掉。"""
    try:
        parts = urlsplit(str(url or ""))
    except Exception:
        return ""
    if not parts.scheme or not parts.netloc:
        return ""
    return ("%s://%s%s" % (parts.scheme, parts.netloc, parts.path))[:200]


async def _fetch_media_bytes(url: str, timeout: float = 12.0) -> bytes:
    """带浏览器头把图下回来。

    用户 m05619：QQ 表情包（商城表情）的图是 image 元素 + 一段 [名字] 文字，
    框架归档和 store_session_media 都用 httpx 默认头去下，QQ 的 CDN 有时直接
    回 403（日志里是 Unable to archive message media (HTTPStatusError)），
    图就丢了，页面上只剩 [名字]。这里补一次带 UA / Referer 的下载。
    """
    import httpx

    headers = {
        "User-Agent": _MEDIA_FETCH_UA,
        "Referer": "https://qq.com/",
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout, headers=headers) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.content


def _media_targets(chain) -> Optional[list]:
    """Enumerate the complete image source, or None when it cannot be proven.

    Cache and coverage share host-order traversal of Reply.chain and Forward
    message chains. Do not deduplicate or apply GIF/quota policy here; an unknown,
    cyclic or over-deep container must never authorize dropping native media.
    """
    targets, active = [], set()

    def visit(chain, depth):
        if depth > 64 or id(chain) in active:
            return False
        if _fw_is_chain(chain):
            elements = chain.message_list
        elif isinstance(chain, (list, tuple)):
            elements = chain
        else:
            return False
        active.add(id(chain))
        try:
            for element in elements:
                if isinstance(element, (Image, Sticker)):
                    targets.append(element)
                elif _looks_forward(element):
                    items = _fw_items(element)
                    if not items:
                        return False
                    for item in items:
                        if _fw_is_chain(item):
                            subchain = item
                        else:
                            subchain = None
                            for attr in ("chain", "message_chain", "message_list"):
                                value = (item.get(attr) if isinstance(item, dict)
                                         else getattr(item, attr, None))
                                if value is not None:
                                    subchain = value
                                    break
                        if not visit(subchain, depth + 1):
                            return False
                elif type(element).__name__ == "Reply":
                    subchain = getattr(element, "chain")
                    if subchain is not None and not visit(subchain, depth + 1):
                        return False
                elif isinstance(element, (list, tuple, dict)) or any(
                    hasattr(element, attr)
                    for attr in ("chain", "chains", "message_chain", "message_list")
                ):
                    return False
            return True
        finally:
            active.remove(id(chain))

    try:
        return targets if visit(chain, 0) else None
    except Exception:
        return None


_JSON_CARD_KEYS = ("app", "view", "title", "prompt", "desc", "jumpUrl", "qqdocurl", "url", "tag")


def _json_card_body(text: str) -> str:
    """转发条目正文整段就是一张分享卡的裸 JSON 时，包成框架同款的 [Json card {...}]。

    用户 m19755：夸克网盘的分享卡在转发里只是一段 json.dumps 出来的正文，前端只认
    [Json card …] 这个前缀，裸 JSON 就整段铺成了代码。只有「整段就是一个对象、还带着
    卡片字段」时才包，普通正文一个字都不动。
    """
    s = (text or "").strip()
    if not s.startswith("{") or not s.endswith("}"):
        return text
    try:
        obj = json.loads(s)
    except Exception:
        return text
    if not isinstance(obj, dict):
        return text
    if not any(obj.get(k) for k in _JSON_CARD_KEYS):
        return text
    try:
        return "[Json card %s]" % json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        return text


def _fw_body(item, depth: int = 0) -> str:
    if _fw_is_chain(item):
        # MessageChain：message_list 第一段就是「[时间] 昵称: 」，正文直接带上它，
        # 外层不要再补时间昵称，否则会写出「[time] 名: [time] 名: 正文」。
        return _fw_elements_text(getattr(item, "message_list", None), depth)
    if isinstance(item, dict):
        for key in ("message_str", "text", "content", "message"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                return _json_card_body(val.strip())
        chain = item.get("chain") or item.get("message_chain") or item.get("message_list")
        return _fw_elements_text(chain, depth)
    if isinstance(item, str):
        return _json_card_body(item.strip())
    for attr in ("message_str", "text"):
        try:
            val = getattr(item, attr, None)
        except Exception:
            val = None
        if isinstance(val, str) and val.strip():
            return _json_card_body(val.strip())
    for attr in ("chain", "message_chain", "message_list"):
        try:
            chain = getattr(item, attr, None)
        except Exception:
            chain = None
        if chain:
            return _fw_elements_text(chain, depth)
    try:
        content = getattr(item, "content", None)
    except Exception:
        content = None
    if isinstance(content, str):
        return _json_card_body(content.strip())
    if isinstance(content, (list, tuple)):
        return _fw_elements_text(content, depth)
    return ""


def _fw_plain(text: str) -> str:
    """摘要里去掉 [Image attached] 这类占位——中括号会把 [合并转发 …] 的配平搞坏。"""
    try:
        return re.sub(r"\s+", " ", re.sub(r"\[[^\]]*\]", "", str(text or ""))).strip()
    except Exception:
        return ""


def _forward_brief(element) -> str:
    """嵌套转发的单行摘要：[合并转发 4 条：君墨: 我的大肥鱼… / …]。"""
    items = _fw_items(element)
    if not items:
        return "[合并转发]"
    preview = []
    for item in items:
        body = _fw_plain(_fw_body(item, 1))
        if not body:
            continue
        if _fw_is_chain(item):
            preview.append(body)
        else:
            nm = _fw_name(item)
            preview.append(nm + ": " + body if nm else body)
        if len(" / ".join(preview)) >= _FW_NEST_MAX:
            break
    tail = " / ".join(preview)
    if len(tail) > _FW_NEST_MAX:
        tail = tail[:_FW_NEST_MAX].rstrip() + "…"
    head = "[合并转发 %d 条" % len(items)
    return head + ("：" + tail if tail else "") + "]"


def _forward_text(element, depth: int = 0) -> str:
    """把转发元素拼成框架历史同款的 [Forward …] 块；认不出来就返回空串。"""
    global _FORWARD_DEBUG_DONE
    items = _fw_items(element)
    if not items:
        # 空转发（上游只给了 id、没给 content）——每次空都留证，便于定位能不能补取
        try:
            logger.info(
                "[multi-decision] 空转发探测：cls=%s vars=%s mid=%s chains=%r data=%r repr=%s"
                % (
                    type(element).__name__,
                    sorted(vars(element).keys()) if hasattr(element, "__dict__") else [],
                    str(getattr(element, "message_id", "")),
                    getattr(element, "chains", None),
                    getattr(element, "data", None),
                    repr(element)[:300],
                )
            )
        except Exception as _e:
            logger.info("[multi-decision] 空转发探测失败：%s" % _e)
    if not _FORWARD_DEBUG_DONE:
        _FORWARD_DEBUG_DONE = True
        try:
            attrs = sorted(vars(element).keys()) if hasattr(element, "__dict__") else []
        except Exception:
            attrs = []
        logger.info(
            "[multi-decision] 首次遇到转发的元素探测：type=%s attrs=%s items=%d"
            % (type(element).__name__, attrs, len(items))
        )
    rows = []
    for item in items:
        body = _fw_body(item, depth + 1)
        if _fw_is_chain(item):
            # chain 自带的「[时间] 昵称: 」已经在行首，别再补一遍
            if body:
                rows.append(body)
            continue
        name = _fw_name(item)
        when = _fw_time(item)
        head = ""
        if when:
            head += "[%s]" % when
        if name:
            head += (" " if head else "") + name + ":"
        line = (head + (" " if (head and body) else "") + body).strip()
        if line:
            rows.append(line)
    if rows:
        return "[Forward " + "\n\n".join(rows) + "]"
    for attr in ("message_str", "text", "content"):
        try:
            val = getattr(element, attr, None)
        except Exception:
            val = None
        if isinstance(val, str) and "[Forward" in val:
            return val.strip()
    return ""


def _fill_forward_shell(message, raw: str) -> str:
    """把 raw 里的空壳转发标记换成真内容。

    框架的 message_str 在拿到 chains 之前就写成了 "[Forward message]"，而
    raw_line_of 又优先用 message_str —— 补到内容之后不换掉，窗口里永远是
    「合并转发 · 内容未获取」（用户 m12494 的截图）。
    """
    if "[Forward message]" not in raw and "[Forward]" not in raw:
        return raw
    try:
        chain = getattr(message, "chain", None) or []
    except Exception:
        chain = []
    for el in chain:
        try:
            if not _looks_forward(el):
                continue
            txt = _forward_text(el)
        except Exception:
            continue
        if not txt:
            continue
        if "[Forward message]" in raw:
            return raw.replace("[Forward message]", txt)
        return raw.replace("[Forward]", txt)
    return raw



# ---------------------------------------------------------------------------
# Json 卡片（位置分享 com.tencent.map / 小程序 / 分享卡）：ON_MESSAGE 收到的是
# 一个 Json 元素，extract_text 只认 Text/At/Emoji/转发，media_kind 也认不出它，
# 正文是空串；raw_line_of 又「正文空就返回空串」，push_pending 的判据
# 「正文/媒体/原文全空就丢」于是把整条扔掉 —— 待发列表里看不到，要等下一轮
# 请求框架把历史补进来才出现在窗口里（用户 m11820 第 1 条：图1 图2 待发不显示）。
# 框架历史里它长这样（requests/*.json 的 user 内容）：
#   [Json card {"app": "com.tencent.map", "prompt": "[位置]日本神奈川横浜市", "view": "LocationShare"}]
# 这里按「类名/repr 像 Json 卡 + 元素里挂着 dict」把它拼回同款格式，前端照常出卡。
# 不能 import 框架的 Json 类：core 目录在本机读不了，只能按形状认。
def _looks_json_card(element) -> bool:
    try:
        name = type(element).__name__ or ""
    except Exception:
        name = ""
    low = name.lower()
    if "json" in low or "card" in low:
        return True
    try:
        rep = str(element)
    except Exception:
        rep = ""
    return str(rep).strip().startswith("[Json card")


def _has_video_card(message, text) -> bool:
    """这条消息里有没有视频卡片链接——正文里的视频 JSON 卡片/文本视频分享，或 chain 里的视频卡片元素。

    「丢弃视频卡片」与「裁切视频卡片」共用同一套视频卡片判定；转发不算。
    """
    if _is_forward_message(message, text):
        return False
    if has_video_card(str(text or "")):
        return True
    try:
        chain = getattr(message, "chain", None) or ()
    except Exception:
        return False
    for element in chain:
        if _looks_json_card(element):
            card_txt = _json_card_text(element)
            if card_txt and has_video_card(card_txt):
                return True
    return False


def _is_pure_video_card(message, text: str, media: str = "") -> bool:
    """不带额外文字、图片或文件的纯视频卡片链接消息。"""
    if media in ("image", "file", "video", "sticker", "record"):
        return False
    if not _has_video_card(message, text):
        return False
    return not has_text_body(strip_video_card_segments(text))


#: 兼容旧名
_has_json_card = _has_video_card


def _json_card_text(element) -> str:
    """把 Json 卡片元素拼成框架历史里的 [Json card {...}] 一行。"""
    try:
        rep = str(element).strip()
    except Exception:
        rep = ""
    if rep.startswith("[Json card"):
        return rep if rep.endswith("]") else rep + "]"
    payload = None
    for attr in ("data", "json", "content", "card", "payload", "raw"):
        try:
            val = getattr(element, attr, None)
        except Exception:
            val = None
        if isinstance(val, dict):
            payload = val
            break
        if isinstance(val, str) and val.strip().startswith("{"):
            payload = val.strip()
            break
    if payload is None:
        return "[Json card]" if rep else ""
    if isinstance(payload, dict):
        try:
            payload = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            payload = str(payload)
    return "[Json card %s]" % payload


def _inbound_text(element) -> str:
    """Read explicit text, never an object dump, attachment URL or quoted body."""
    if isinstance(element, str):
        return element
    if isinstance(element, (File, Video, Image, Record, Sticker)):
        return ""
    kind = _file_attr(element, ("type", "kind")) or type(element).__name__
    if (str(kind).lower() in {"file", "video", "image", "record", "sticker", "reply", "notice"}
            or "reply" in type(element).__name__.lower() or _reply_raw_of(element).lower().startswith("[reply")):
        return ""
    for key in ("text", "content", "repr"):
        value = _file_attr(element, (key,))
        if isinstance(value, str) and value.strip():
            return value
    data = _file_attr(element, ("data",))
    if isinstance(data, dict):
        for key in ("text", "content"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return ""


def extract_text(message, self_ids=None, self_name="") -> str:
    """取出消息里所有文本片段拼成一个字符串。

    self_name：会话里机器人自己的显示名。At 的 pid 指向机器人自己时，宿主可能把
    昵称写成引用发送者（朋友 2026-12-20 复现），这里按账号号认自己、按机器人名显示。
    """
    if not str(self_name or "").strip():
        try:
            self_name = str(getattr(getattr(message, "bot", None), "nickname", "") or "").strip()
        except Exception:
            self_name = ""
    if str(self_name or "").strip():
        self_ids = self_ids_of_message(message, self_ids)
    try:
        chain = getattr(message, "chain", None) or []
    except Exception:
        return ""
    parts = []
    for element in chain:
        if isinstance(element, Text):
            try:
                parts.append(element.text or "")
            except Exception:
                continue
        elif type(element).__name__ == "At":
            # 艾特本身也是内容：群里只发一个 @ 不写字时，只收 Text 会得到空正文，
            # 待发卡片就只剩一个「(空)」（用户 m33778）。
            try:
                pid = str(getattr(element, "pid", "") or "")
                nick = str(getattr(element, "nickname", "") or "")
            except Exception:
                pid = nick = ""
            nm = at_display_name(pid, nick or pid, self_ids, self_name)
            if nm:
                parts.append("@" + nm)
        elif isinstance(element, Emoji):
            # 表情也是内容：只收 Text 的话，纯表情消息正文为空，待发卡片只剩
            # 一个空气泡、下一轮采集还会被当成「没有正文」直接跳过（v3.25）。
            parts.append(emoji_repr(element))
        elif _looks_forward(element):
            # 合并转发（用户 2026-10-24 图1/图2）：元素不是 Text，正文原本是空串，
            # push_pending 会把整条当「没有内容」丢掉，待发列表永远少这条。
            # 拼成框架历史同款的 [Forward …] 块，前端直接渲染成转发卡。
            parts.append(_forward_text(element) or "[Forward]")
        elif _looks_json_card(element):
            # 位置分享 / 小程序 / 分享卡（用户 m11820 第 1 条）：同上，正文是空串，
            # 待发里整条消失，只有请求后框架补历史才看得到。拼成同款 Json card 行。
            parts.append(_json_card_text(element) or "[Json card]")
        else:
            parts.append(_inbound_text(element))
    text = "".join(parts)
    if text.strip() or media_kind(message) or _reply_element(message):
        return text
    # Some adapters expose a readable body only on the message, not its chain.
    content = getattr(message, "content", None)
    if isinstance(content, list):
        content = "".join(_inbound_text(part) for part in content)
    elif isinstance(content, dict):
        content = _inbound_text(content)
    if isinstance(content, str) and content.strip():
        return content
    raw = str(getattr(message, "message_str", "") or "")
    head, sep, body = raw.partition(" |")
    return body.lstrip() if sep and head.startswith("[") else raw


def chain_text(chain) -> str:
    """把 ON_MESSAGE_SENT 的 action 拍平成纯文本（v2.52）。

    框架传进来的是 MessageChain，它只有 __repr__、没有 to_text，直接 str()
    会得到 MessageChain([Text(...)]) 这种对象字面量（用户 m26251）。
    这里按元素拍平：Text 取正文，Reply 丢掉（那是引用不是内容），
    图片/贴纸/表情等保留框架给的可读 repr。
    """
    if chain is None:
        return ""
    if isinstance(chain, str):
        return chain.strip()
    items = getattr(chain, "message_list", None)
    if items is None:
        raw = getattr(chain, "text", None)
        if isinstance(raw, str):
            return raw.strip()
        return str(chain).strip()
    out = []
    try:
        seq = list(items)
    except Exception:
        seq = []
    for el in seq:
        if el is None:
            continue
        try:
            rep = getattr(el, "repr", None)
        except Exception:
            rep = None
        if not isinstance(rep, str):
            rep = str(el)
        if rep.startswith("[Reply"):
            continue
        out.append(rep)
    return "".join(out).strip()


def media_kind(message) -> str:
    """返回消息里的媒体类型，没有媒体返回空串。"""
    try:
        chain = getattr(message, "chain", None) or []
    except Exception:
        return ""
    for element in chain:
        if isinstance(element, Image):
            return "image"
        if isinstance(element, Record):
            return "record"
        if isinstance(element, Sticker):
            return "sticker"
        if isinstance(element, Video):
            return "video"
        if isinstance(element, File):
            return "file"
        if isinstance(element, Emoji):
            return "emoji"
        kind = str(_file_attr(element, ("type",)) or "").lower()
        if kind in ("video", "file"):
            return kind
    return ""


def _file_attr(el, names):
    """File 元素的字段名几版框架不太一样，按候选名挨个试。"""
    for nm in names:
        try:
            v = el.get(nm) if isinstance(el, dict) else getattr(el, nm, None)
        except Exception:
            v = None
        if v not in (None, ""):
            return v
    return None


def file_refs_of(message) -> list:
    """把消息里的文件元素摘成 [{name, size, kind}]，只给页面画文件卡用。

    文字上下文里仍然是 [File attached]（v4.22，用户 m21783 选定的口径：
    只美化显示，不动 raw——缓存前缀一个字节都不变）。
    """
    try:
        chain = getattr(message, "chain", None)
        if chain is None and isinstance(message, dict):
            chain = message.get("chain")
    except Exception:
        return []
    out = []
    try:
        for el in chain or []:
            if not isinstance(el, File):
                continue
            name = str(_file_attr(el, ("name", "file_name", "filename", "title", "summary")) or "").strip()
            try:
                size = int(_file_attr(el, ("size", "file_size", "length", "bytes")) or 0)
            except Exception:
                size = 0
            kind = str(_file_attr(el, ("file_type", "kind", "ext", "suffix")) or "").strip().lower()
            if not name and not size:
                continue
            out.append({"name": name, "size": size, "kind": kind})
    except Exception:
        return out
    return out


_REPLY_ID_RE = re.compile(r"-?\d{3,}")
_REPLY_STAMP_RE = re.compile(r"^\[([^\]]+)\]")
_REPLY_NICK_RE = re.compile(r"\[user_nickname:\s*([^,\]]+)")
# bot 自己发的那条在窗口里是 XML 一行：<msg message_id="X">[昵称] <text>正文</text></msg>。
# 它既没有「[message_id: X]」也没有「 | 」，引用回查和正文提取都得单独认它（用户 m11986）。
_MSG_XML_RE = re.compile(
    r'<msg\s+message_id="(-?\d+)"[^>]*>\s*\[([^\]]*)\]\s*<text>([\s\S]*?)</text>',
    re.I,
)
# 回复快照要存这一轮真正发出去的正文（v4.85，用户 m10425 第 8 条）。框架交给
# ON_FINAL_RESULT 的 raw_output 是模型原始 XML（<msg><text>正文</text></msg>…，
# 见 core/workflow/src/im/stages/execute.py 的 add_message_ids），正文要自己抽。
_OUT_MSG_RE = re.compile(r"<msg\b[^>]*>([\s\S]*?)</msg>", re.I)
_OUT_TEXT_RE = re.compile(r"<text>([\s\S]*?)</text>", re.I)
_OUT_MEDIA_RE = re.compile(r"<(?:image|record|video|file|sticker)\b", re.I)
_REPLY_SEEN = []
_REPLY_MISS = []


def _reply_raw_of(el) -> str:
    for getter in ("repr", "text", "content"):
        try:
            v = getattr(el, getter, None)
        except Exception:
            v = None
        if isinstance(v, str) and v.strip():
            return v.strip()
    try:
        return str(el).strip()
    except Exception:
        return ""


def _reply_element(message):
    """挑出 chain 里的引用元素。

    框架各版本给的形状完全不同（用户 m21126）：2026-10-20 那次 repr 是
    「[Reply ID: 1703024648 content: …]」，2026-10-27 只剩「[Reply 1050111951]」
    ——只有 id、没有原话，class 名也不保证。所以按 class 名 + repr 两头认，
    取不到的字段再按属性名一个个试。
    """
    try:
        seq = list(getattr(message, "chain", None) or [])
    except Exception:
        return None
    for el in seq:
        raw = _reply_raw_of(el)
        cls = type(el).__name__
        if "reply" in cls.lower() or raw.lower().startswith("[reply"):
            return el, raw
    # 兜底：有的版本把引用挂在 message.reply 上，不在 chain 里
    try:
        rp = getattr(message, "reply", None)
    except Exception:
        rp = None
    if rp is not None and not isinstance(rp, (str, int, bytes)):
        return rp, _reply_raw_of(rp)
    return None


# 用户 m08286：引用块里每张图都是同一个 [Image]，模型分不出「第几张」。
# 按出现顺序编号，模型就能对上原消息里第 N 张图。
_QUOTE_IMAGE_RE = re.compile(r"\[Image(?: attached)?\]")


def _number_quote_images(text: str) -> str:
    """给引用里的图片占位符编号：`[Image]` → `[Image 1]`、`[Image 2]`…"""
    if not text or "[Image" not in text:
        return text
    n = 0

    def _sub(m):
        nonlocal n
        n += 1
        return "[Image %d]" % n

    return _QUOTE_IMAGE_RE.sub(_sub, text)


def _reply_parts(el, raw: str):
    rid = ""
    for attr in ("id", "target_id", "reply_id", "message_id", "msg_id", "seq"):
        try:
            v = getattr(el, attr, None)
        except Exception:
            v = None
        if v is None:
            continue
        s = str(v).strip()
        if s and re.fullmatch(r"-?\d+", s):
            rid = s
            break
    if not rid:
        m = _REPLY_ID_RE.search(raw)
        if m:
            rid = m.group(0)
    txt = ""
    m = re.search(r"content:\s*([\s\S]*)$", raw)
    if m:
        txt = m.group(1).strip()
        # repr 自带外层方括号时（「[Reply ID: x content: …]」）尾巴会多一个 ]，
        # 但原话本身以 ] 结尾的（被引用的是 [表情]）不能删——按中括号是否配平判断
        if txt.endswith("]") and txt.count("[") < txt.count("]"):
            txt = txt[:-1].rstrip()
    if not txt:
        for attr in ("content", "text", "message", "origin", "source"):
            try:
                v = getattr(el, attr, None)
            except Exception:
                v = None
            if isinstance(v, str) and v.strip():
                txt = v.strip()
                break
    if not txt:
        # 框架的 Reply 元素把被引用那条的原文放在 chain 里（QQ 通道 message_content
        # 恒为 None，实测 chain = [Text("[2026-10-29 17:37:43] 樱井桃华: 那我大概已经超越完了")]）。
        # 以前只看属性，引用 bot 自己的消息就只剩一个 id，前端只能画「引用了更早的一条消息」。
        try:
            sub = list(getattr(el, "chain", None) or [])
        except Exception:
            sub = []
        bits = []
        for it in sub:
            v = ""
            has_repr = False
            for attr in ("text", "content", "repr"):
                try:
                    cand = getattr(it, attr, None)
                except Exception:
                    cand = None
                if isinstance(cand, str):
                    if attr == "repr":
                        has_repr = True
                    if cand.strip():
                        v = cand.strip()
                        break
            if not v and not has_repr:
                # 框架的元素都带 repr（Text 的 repr 就是正文本身）。空白段的 repr 是空格，
                # 退回 str(it) 会画出「Text( )」——用户 m01849 的引用里就多出这一截。
                try:
                    v = str(it).strip()
                except Exception:
                    v = ""
            if v:
                bits.append(v)
        txt = re.sub(r"\s+", " ", " ".join(bits)).strip()
    return rid, _number_quote_images(txt)


def _quote_body_of(raw: str) -> str:
    """把一条 raw 行压成引用里那行「2026-10-27 19:10:00 昵称: 正文」。"""
    s = str(raw or "").strip()
    stamp, who, body = "", "", ""
    xm = _MSG_XML_RE.search(s)
    if xm:
        # bot 自己发的那条是 <msg message_id="X">[昵称] <text>正文</text></msg>，
        # 没有「 | 」可切；不单独认它就取不到正文（用户 m11986 图2：引用的正是 bot 上一条）。
        who = str(xm.group(2) or "").strip()
        body = str(xm.group(3) or "").strip()
        tm = _REPLY_STAMP_RE.search(s)
        if tm:
            stamp = tm.group(1).strip()
    else:
        m = _REPLY_STAMP_RE.search(s)
        if m:
            stamp = m.group(1).strip()
        m = _REPLY_NICK_RE.search(s)
        if m:
            who = m.group(1).strip()
        if " | " in s:
            body = s.split(" | ", 1)[1]
    # v4.31：只剥正文开头的完整引用壳；时间戳/卡片等内部也有 []，
    # 不能删到第一个 ] 就停，否则旧原话和残余 ] 会串进下一条引用。
    body = body.strip()
    while re.match(r"^\[Reply(?:\s|:)", body):
        depth, end = 0, 0
        for i, ch in enumerate(body):
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        if not end:
            # 残缺引用没有可靠结束位置，整段保留，不局部删字或猜正文边界。
            break
        body = body[end:].lstrip()
    iso = ""
    mm = re.match(r"^(\d{1,2}):(\d{2})$", stamp)
    if mm:
        iso = time.strftime("%Y-%m-%d ", time.localtime()) + "%02d:%02d:00" % (int(mm.group(1)), int(mm.group(2)))
    else:
        mm = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})", stamp)
        if mm:
            iso = "%s-%02d-%02d %02d:%02d:00" % (mm.group(1), int(mm.group(2)), int(mm.group(3)), int(mm.group(4)), int(mm.group(5)))
        else:
            mm = re.match(r"^([A-Z][a-z]{2}) (\d{1,2}) (\d{4}) (\d{1,2}):(\d{2})", stamp)
            if mm:
                try:
                    dt = time.strptime("%s %s %s %s:%s" % (mm.group(1), mm.group(2), mm.group(3), mm.group(4), mm.group(5)), "%b %d %Y %H:%M")
                    iso = time.strftime("%Y-%m-%d %H:%M:00", dt)
                except Exception:
                    iso = ""
    head = ""
    if iso:
        head = "[" + iso + "] "
    if who:
        head += who + ":"
    return (head + " " + body).strip()


def _quoted_text(window, sid: str, mid: str) -> str:
    """被引用那条消息的原话——本地本来就有（用户 m21126）。"""
    mid = str(mid or "").strip()
    if window is None or not mid:
        return ""
    key = "[message_id: %s]" % mid
    # bot 自己发的消息在窗口里是 <msg message_id="X">，不带方括号那层（用户 m11986）
    key_xml = 'message_id="%s"' % mid
    try:
        st = window.state(sid)
    except Exception:
        st = None
    if st is None:
        return ""
    for src in (getattr(st, "pending", None), getattr(st, "messages", None)):
        try:
            items = list(src or [])
        except Exception:
            continue
        for item in items:
            raw = item.get("raw", "") if isinstance(item, dict) else getattr(item, "raw", "")
            raw = str(raw or "")
            if key in raw or key_xml in raw:
                got = _quote_body_of(raw)
                if got:
                    return got
    return ""


def reply_line_of(message, lookup=None) -> str:
    """把这条消息的引用取出来，拼成前端认的那一行（v4.02 起，v4.19 重写）。

    前端 splitMeta 认 [Reply ID: … content: …]；但框架给的引用元素只有被引用
    消息的 id（实测「[Reply 1050111951]」），原话得自己补——本地窗口里就有，
    这就是「待发和历史数据本来一致」的那份数据（用户 m21126）。
    """
    pick = _reply_element(message)
    if not pick:
        # 形状再变（class 名和 repr 都不带 reply）就只能靠日志现场看，前 5 次记原文
        if len(_REPLY_MISS) < 5:
            try:
                whole = str(message)
            except Exception:
                whole = ""
            if "[Reply" in whole:
                _REPLY_MISS.append(whole[:200])
                logger.info("[multi-decision] 引用元素没认出来 message=%r", whole[:200])
        return ""
    el, raw = pick
    rid, txt = _reply_parts(el, raw)
    if not txt and lookup is not None and rid:
        try:
            txt = lookup(rid) or ""
        except Exception:
            txt = ""
    if not rid and not txt:
        return ""
    txt = re.sub(r"\s+", " ", txt).strip()
    if len(_REPLY_SEEN) < 30:
        _REPLY_SEEN.append((type(el).__name__, raw[:120], rid, bool(txt)))
        logger.info("[multi-decision] 引用元素 cls=%s raw=%r id=%r 有原话=%s",
                    type(el).__name__, raw[:120], rid, bool(txt))
    if rid and txt:
        return "[Reply ID: %s content: %s]" % (rid, txt)
    if rid:
        return "[Reply ID: %s]" % rid
    return "[Reply %s]" % txt

#: 用户 m19461 第 5 条：私聊昵称问适配器的超时（秒）与失败后的重试间隔。
NICK_TIMEOUT = 10.0
NICK_RETRY_SECONDS = 600.0

_NICK_EMPTY_RE = re.compile(
    r"\[user_nickname:\s*,\s*(?:group_nickname:\s*([^,\]]*),\s*)?user_id:"
)


def _fill_empty_nickname(raw: str, name: str, sender: str) -> str:
    """把框架原文里空着的 user_nickname 补上（用户 m15963 第 2 条）。

    私聊消息宿主给的 message_str 是 `[user_nickname: , user_id: 512179630]`：
    昵称位是空的（宿主 messages 表里 sender_name 就是空串，chat_sessions.title
    也空），前端 whoOf 取不到名字，整条消息的发送者就显示成灰字 user。
    这里用 sender_name_of 的结果补，取不到就退回 QQ 号，至少能看出是谁。
    """
    if not raw or "[user_nickname:" not in raw:
        return raw
    who = str(name or "").strip() or str(sender or "").strip()
    if not who:
        return raw

    def _sub(m):
        # 群名片在、昵称空：直接用群名片当昵称，别让同一个名字写两遍
        use = str(m.group(1) or "").strip() or who
        return "[user_nickname: %s, user_id:" % use

    return _NICK_EMPTY_RE.sub(_sub, raw, count=1)


def raw_line_of(message, text: str, sender: str, name: str, ts: float = 0.0, lookup=None,
                self_ids=None, self_name="") -> str:
    """拼一条「和框架记忆里长得一样」的消息行。

    优先用框架给的 message_str；它为空时（实测 webchat 通道就是这样）按框架
    的格式自己拼一份，带 message_id 和昵称，下一轮真进记忆时才能对得上、
    不会在窗口里出现两条一样的消息。

    self_ids / self_name：正文里指向机器人自己的 [At ...] 按会话机器人名显示；
    宿主写错的昵称（引用发送者）不会留在待发原文和模型请求里。
    """
    if not str(self_name or "").strip():
        try:
            self_name = str(getattr(getattr(message, "bot", None), "nickname", "") or "").strip()
        except Exception:
            self_name = ""
    if str(self_name or "").strip():
        self_ids = self_ids_of_message(message, self_ids)
    raw = str(getattr(message, "message_str", "") or "").strip()
    if raw:
        raw = _fill_forward_shell(message, raw)
        # 用户 m15963 第 2 条：私聊原文的昵称位是空的，补上再往下走
        raw = _fill_empty_nickname(raw, name, sender)
        raw = rewrite_self_at_tags(raw, self_ids, self_name)
        if raw.endswith("] |") and str(text or "").strip():
            raw += " " + text.strip()
        elif text and " | " in raw:
            head, _, body = raw.partition(" | ")
            if body != text.strip() and body in text:
                # Repair only a proven text-only projection. Do not overwrite
                # host-rendered mentions, media, forwards or quoted content.
                chain = list(getattr(message, "chain", None) or [])
                known = "".join(e.text or "" for e in chain if isinstance(e, Text))
                if body == known.strip() and text == "".join(
                        (e.text or "") if isinstance(e, Text) else _inbound_text(e) for e in chain):
                    raw = head + " | " + text.strip()
        # v4.11（用户 m17596 第 4 条）：框架给的 message_str **不含引用那一段**
        # （实测 QQ 通道原文只到 "… | @冇似 派头林立是这样的"，[Reply ID …] 整节
        # 缺失），v4.02 拼的引用只挂在下面「自拼」分支里，所以真机上引用块从来没
        # 画出来过。这里把 chain 里的引用补到第一个 " | " 之后，格式与前端
        # splitMeta 期望的一致：head | [Reply ID: x content: …] 正文。
        reply = reply_line_of(message, lookup)
        if reply and "[Reply" not in raw:
            head, sep, tail = raw.partition(" | ")
            return head + sep + reply + " " + tail if sep else raw + " | " + reply
        return raw
    mid = ""
    for attr in ("message_id", "msg_id", "id"):
        try:
            mid = str(getattr(message, attr, "") or "").strip()
        except Exception:
            mid = ""
        if mid:
            break
    try:
        stamp = time.strftime("[%b %d %Y %H:%M %a]", time.localtime(float(ts or time.time())))
    except Exception:
        stamp = ""
    parts = [stamp]
    if mid:
        parts.append("[message_id: %s]" % mid)
    who = str(name or sender or "")
    if who:
        # 3.3.0 起群消息头里昵称后面还有群名片：`[user_nickname: 昵称,
        # group_nickname: 群名片, user_id: 号]`。自拼的头必须和框架原样一致，
        # 否则下一轮真进记忆时按 message_id 对不上、窗口里会多一条。
        # 老宿主没有这个字段（getattr 兜住）；群名片为空或与昵称相同时框架也不写。
        card = ""
        try:
            card = str(getattr(getattr(message, "sender", None),
                               "group_nickname", "") or "").strip()
        except Exception:
            card = ""
        if card and card != who:
            parts.append("[user_nickname: %s, group_nickname: %s, user_id: %s]"
                         % (who, card, sender or ""))
        else:
            parts.append("[user_nickname: %s, user_id: %s]" % (who, sender or ""))
    body = str(text or "").strip()
    head = " ".join(p for p in parts if p)
    if not body:
        # v3.98（用户 m10169 图3/图4）：纯图片/表情消息 extract_text 摘不出正文
        # （它只认 Text/At/Emoji/转发/卡片），以前这里返回空串，整条待发就在下一次
        # collect 时被 _pending_messages 丢掉——决策读不到那两张图，判不回 fold 也拿不回来。
        # 有媒体就补一个占位，头部行照留：with_owned_images 靠这行里的
        # [message_id: …] 才认得这张图属于谁（split.py:229），图才会挂上去。
        kind = media_kind(message)
        body = {"image": "[图片]", "sticker": "[表情]", "video": "[视频]",
                "record": "[语音]", "file": "[文件]"}.get(kind, "")
        if not body:
            return ""
    # v4.02（用户 m11629 图4/图5）：引用要带回 raw 里，待发卡才画得出「回复了谁」。
    # 引用里的图片仍旧只有 [图片] 占位——那是被引消息的图，不在本条的 media_refs 里。
    reply = reply_line_of(message, lookup)
    if reply:
        return head + " | " + reply + " " + body
    return head + " | " + body


def sender_name_of(message) -> str:
    """尽量取一个人类可读的发送者名字，取不到就退回 id。"""
    try:
        sender = getattr(message, "sender", None)
        if sender is None:
            return ""
        for attr in ("card", "nickname", "name", "display_name"):
            value = getattr(sender, attr, "")
            if value:
                return str(value)
        return str(getattr(sender, "user_id", "") or "")
    except Exception:
        return ""


def sender_id_of(message) -> str:
    try:
        sender = getattr(message, "sender", None)
        if sender is None:
            return ""
        return str(getattr(sender, "user_id", "") or "")
    except Exception:
        return ""


def _event_messages(event) -> list:
    """这一轮事件里的消息列表（批量事件用 messages，单条事件用 message）。"""
    msgs = list(getattr(event, "messages", None) or [])
    if not msgs:
        one = getattr(event, "message", None)
        if one is not None:
            msgs = [one]
    return msgs


def _notice_as_dict(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            data = json.loads(text)
        except Exception:
            return None
        return data if isinstance(data, dict) else None
    return None


def _notice_pick_raw(raw_event, message=None):
    """Find the OneBot raw event dict from event/message containers or JSON strings."""
    candidates = []
    for holder in (raw_event, message):
        if holder is None:
            continue
        direct = _notice_as_dict(holder)
        if direct is not None:
            candidates.append(direct)
        for attr in ("raw_message", "raw_event", "raw_event_dict", "raw", "event"):
            try:
                value = getattr(holder, attr, None)
            except Exception:
                value = None
            data = _notice_as_dict(value)
            if data is not None:
                candidates.append(data)
    for data in candidates:
        if "notice_type" in data:
            return data
        nested = data.get("event") if isinstance(data, dict) else None
        nested = _notice_as_dict(nested)
        if nested is not None and "notice_type" in nested:
            return nested
    return {}


def _notice_emoji_likes_text(raw) -> str:
    likes = raw.get("likes")
    if not isinstance(likes, list):
        likes = []
    rows = []
    for item in likes:
        if isinstance(item, dict):
            emoji = (item.get("emoji_id") or item.get("emoji") or item.get("id")
                     or item.get("face_id") or item.get("emoji_code") or "")
            try:
                count = int(item.get("count") or item.get("num") or 1)
            except (TypeError, ValueError):
                count = 1
            add = True
            for key in ("is_add", "add", "added"):
                if key in item and item.get(key) is not None:
                    add = bool(item.get(key))
                    break
            action = str(item.get("action") or item.get("op") or item.get("type") or "").lower()
            if "unlike" in action or "delete" in action or "remove" in action or action in ("del", "sub"):
                add = False
            elif "like" in action or action in ("add", "set"):
                add = True
            rows.append("表情=%s×%d(%s)" % (emoji or "?", count, "增" if add else "删"))
        elif item is not None:
            rows.append(str(item))
    if not rows and raw.get("emoji_id"):
        rows.append("表情=%s×%s(增)" % (raw.get("emoji_id"), raw.get("count") or 1))
    return "；".join(rows)


def _describe_inbound_notice(raw_event, message=None) -> dict:
    """Describe a OneBot/QQ notice using stable label/detail fields.

    Pure function: never touches plugin state and never raises for malformed raw
    events. Records with no notice_type produce empty fields (backward compatible).
    """
    out = {"notice_type": "", "notice_sub_type": "", "notice_label": "", "notice_detail": ""}
    try:
        raw = _notice_pick_raw(raw_event, message)
        if not isinstance(raw, dict) or not raw.get("notice_type"):
            return out
        nt = str(raw.get("notice_type") or "").strip()
        sub = str(raw.get("sub_type") or raw.get("notice_sub_type") or "").strip()
        out["notice_type"] = nt
        out["notice_sub_type"] = sub
        low = sub.lower()
        uid = raw.get("user_id", raw.get("sender_id", ""))
        target = raw.get("target_id", raw.get("target", ""))
        if nt == "notify":
            if low == "poke" or "poke" in low:
                out["notice_label"] = "戳一戳"
                action = ""
                info = raw.get("raw_info")
                texts = []
                if isinstance(info, list):
                    for item in info:
                        if isinstance(item, dict):
                            text = (item.get("txt") or item.get("text") or item.get("action")
                                    or item.get("title") or item.get("name") or item.get("label") or "")
                            if text:
                                texts.append(str(text))
                        elif item is not None:
                            texts.append(str(item))
                elif isinstance(info, dict):
                    action = str(info.get("txt") or info.get("text") or info.get("action") or "")
                elif info is not None:
                    action = str(info)
                action = action or " / ".join(dict.fromkeys(texts))
                parts = []
                if uid not in ("", None):
                    parts.append("user_id=%s" % uid)
                if target not in ("", None):
                    parts.append("target_id=%s" % target)
                if action:
                    parts.append("动作=%s" % action)
                out["notice_detail"] = " ".join(parts)
            elif low == "input_status" or "input_status" in low:
                out["notice_label"] = "输入状态"
                status = raw.get("status_text") or raw.get("event_type") or raw.get("status") or ""
                parts = ["user_id=%s" % uid] if uid not in ("", None) else []
                if status not in ("", None):
                    parts.append("状态=%s" % status)
                out["notice_detail"] = " ".join(parts)
            else:
                out["notice_label"] = "通知(notify%s)" % (("." + sub) if sub else "")
                out["notice_detail"] = "user_id=%s" % uid if uid not in ("", None) else ""
        elif nt in ("group_msg_emoji_like", "friend_msg_emoji_like"):
            out["notice_label"] = "贴表情"
            mid = raw.get("message_id", raw.get("msg_id", ""))
            parts = []
            if mid not in ("", None):
                parts.append("message_id=%s" % mid)
            if uid not in ("", None):
                parts.append("user_id=%s" % uid)
            like_text = _notice_emoji_likes_text(raw)
            if like_text:
                parts.append(like_text)
            out["notice_detail"] = "；".join(parts)
        elif nt in ("group_recall", "friend_recall"):
            out["notice_label"] = "撤回消息"
            parts = []
            for key in ("message_id", "user_id", "operator_id"):
                val = raw.get(key)
                if val not in ("", None):
                    parts.append("%s=%s" % (key, val))
            out["notice_detail"] = " ".join(parts)
        elif nt == "group_ban":
            out["notice_label"] = "解除禁言" if low in ("lift_ban", "unban", "lift") else "禁言"
            parts = []
            duration = raw.get("duration", raw.get("duration_seconds"))
            if duration not in ("", None):
                parts.append("时长=%s秒" % duration)
            for key in ("user_id", "operator_id", "group_id"):
                val = raw.get(key)
                if val not in ("", None):
                    parts.append("%s=%s" % (key, val))
            out["notice_detail"] = " ".join(parts)
        elif nt == "group_increase":
            out["notice_label"] = "入群通知"
            parts = ["%s=%s" % (key, raw.get(key)) for key in ("user_id", "operator_id", "group_id")
                     if raw.get(key) not in ("", None)]
            if sub:
                parts.insert(0, "sub_type=%s" % sub)
            out["notice_detail"] = " ".join(parts)
        elif nt == "group_decrease":
            out["notice_label"] = "退群通知"
            parts = ["%s=%s" % (key, raw.get(key)) for key in ("user_id", "operator_id", "group_id")
                     if raw.get(key) not in ("", None)]
            if sub:
                parts.insert(0, "sub_type=%s" % sub)
            out["notice_detail"] = " ".join(parts)
        else:
            out["notice_label"] = "通知(%s%s)" % (nt, (":" + sub) if sub else "")
            parts = ["%s=%s" % (key, raw.get(key)) for key in ("user_id", "operator_id", "group_id")
                     if raw.get(key) not in ("", None)]
            out["notice_detail"] = " ".join(parts)
    except Exception:
        return out
    return out


def _recall_message_id(raw_event, message=None) -> str:
    """撤回通知（group_recall / friend_recall）里被撤回消息的 message_id；不是撤回返回空串。"""
    try:
        raw = _notice_pick_raw(raw_event, message)
    except Exception:
        raw = {}
    if not isinstance(raw, dict):
        return ""
    if str(raw.get("notice_type") or "").strip() not in ("group_recall", "friend_recall"):
        return ""
    for key in ("message_id", "msg_id"):
        val = raw.get(key)
        if val not in ("", None):
            return str(val).strip()
    return ""


def _event_notice_messages(event) -> list:
    """这一轮事件里哪些消息是 is_notice 通知（别的插件回调）。

    用户 m20315 第 2 条：is_notice 挂在 KiraIMMessage 上，不在事件对象上；
    以前 getattr(event, "is_notice", False) 永远 False，通知轮被记成「未回复」。
    """
    return [m for m in _event_messages(event)
            if bool(getattr(m, "is_notice", False))]



#: 跨会话交接通知的文案特征：宿主 session_send 用 publish_notice 把交接说明投到
#: 目标会话。3.5.2 写「你接收到来自会话…转发到本会话的跨会话消息」；更新版写
#: 「你已从来源会话…来到当前会话…内部交接说明」。两种都认。
_CROSS_SESSION_NOTICE_MARKS = ("来源会话", "跨会话消息", "内部交接说明")


def is_cross_session_notice(message) -> bool:
    """这条通知是不是宿主跨会话工具（session_send）送来的交接说明。

    用户 m42670：朋友在群里让 bot「去别的群说一句话」，宿主确实把交接说明作为
    is_notice 通知投给了目标群，但插件以前把通知一律丢掉，目标群那一轮从来没触发。
    这里只认这一类；别的插件通知（出图回调等）照旧丢。
    """
    if not bool(getattr(message, "is_notice", False)):
        return False
    try:
        mid = str(getattr(message, "message_id", "") or "").strip()
    except Exception:
        mid = ""
    if mid and mid != "system_message":
        return False
    try:
        text = extract_text(message) or ""
    except Exception:
        text = ""
    return any(mark in text for mark in _CROSS_SESSION_NOTICE_MARKS)


#: 打包 user 消息里的消息号；重试去重只认它，认不出就不动。
_RETRY_MID_RE = re.compile(r"\[message_id:\s*([^\]\s]+)\]")


def dedupe_retry_users(messages):
    """同一条 user 被重试追加多次时只留最后一条。

    用户 m52703：上游报错后框架会重发同一批消息，历史里就出现「同一条 user
    连记两三次」。剔掉报错假回复之后它们正好挨在一起，这里按 message_id
    合并相邻的重复项；没有消息号、或中间隔着别的消息，一律不动。
    """
    def _role(msg):
        return str((msg.get("role") if isinstance(msg, dict)
                    else getattr(msg, "role", None)) or "")

    def _content(msg):
        return text_of_content(msg.get("content") if isinstance(msg, dict)
                               else getattr(msg, "content", None))

    out = []
    for msg in messages or []:
        if out and _role(msg) == "user" and _role(out[-1]) == "user":
            a = _RETRY_MID_RE.search(str(_content(out[-1]) or ""))
            b = _RETRY_MID_RE.search(str(_content(msg) or ""))
            if a and b and a.group(1) == b.group(1):
                out[-1] = msg
                continue
        out.append(msg)
    return out


class _InputFlow:
    """Runtime-only admission boundary; never put deferred input in window.pending."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.ready = []
        self.active = []
        self.deferred = deque()
        self.subagent_notice = None  # reserved for the next independent reply batch
        self.subagent_active = False
        self.phase = "idle"
        self.epoch = 0
        self.event_id = ""
        self.runner = None
        self.sent_ids = set()
        self.admitting = None  # accepted event suspended in media admission
        # 用户 m05550：「重试是否处理待发」关掉时，重试轮临时摘下的待发消息。
        # 这一轮结算（或插件关停）时按原顺序放回 window.pending。
        self.held_pending = []
        self.pending_decision: dict | None = None  # only while this flow awaits its decision
        self.pending_timing = None  # Handed once to the reply attempt in this epoch.
        self.trim_decision_id = ""
        self.trim_snapshots: list[tuple[str, str, str]] = []  # (source, event id, saved path)
        self.decision_finished = False
        self.sticker_epoch = None


def _install_private_patch(engine, gate, name, label, adapter, owner, attr):
    """按用户 m24700 第 ⑤ 条走准入层；没有准入层（测试里的假插件）时照旧直接装。"""
    if gate is None:
        return adapter.install()
    return gate.install(
        name,
        label,
        adapter.install,
        requires=lambda: require_callable(getattr(engine.ctx, owner, None), attr, owner),
        min_host="3.0.0",
    )


class DecisionEngine:
    def __init__(self, plugin):
        self.plugin = plugin
        self.ctx = plugin.ctx
        # 宿主会在钩子后追加 native 图；仅在带私有标记的回复发送前统一替换。
        self._reply_failure_token = object()
        self._reply_media = ReplyMediaAdapter(
            self.ctx, logger=logger, on_failure=self._handle_reply_preparation_failure,
            on_client=self._note_reply_client,
            on_check=self._check_reply_round, on_request=self._on_reply_call, only_marked=True)
        self._reply_media.on_display = self._observe_reply
        self._reply_media.on_send = self._outgoing_tool_definitions
        self._reply_delivery = ReplyDeliveryGuard(self.ctx, logger=logger)
        self._reply_publication = ReplyPublicationGuard(self.ctx, logger=logger)
        # 用户 m24700 第 ⑤ 条：私有补丁先过准入层（宿主版本 + 结构），跳过也留痕。
        gate = getattr(plugin, "patch_gate", None)
        _install_private_patch(
            self, gate, "reply_media", "回复媒体投影", self._reply_media,
            "provider_mgr", "get_model_client")
        _install_private_patch(
            self, gate, "reply_delivery", "回复投递屏障", self._reply_delivery,
            "message_delivery", "send_message_chain")
        if self._reply_publication.native is None:
            _install_private_patch(
                self, gate, "reply_publication", "回复发布钩子", self._reply_publication,
                "event_bus", "publish")
        self._reply_attempts: dict[str, object] = {}
        self._reply_tasks: set = set()
        # 回复页自己生成的摘要段：先暂存，等真发出去一条消息后再应用。
        self._states: dict[str, SessionState] = {}
        # 归一 sid -> 框架原始 sid。v2.42 把会话 id 的机器人名前缀去掉了，
        # 但框架自己的会话记忆（buffer、记忆库）还挂在原始 id 上，
        # 回传给框架的接口必须用原始那个，否则框架找不到这个会话。
        self._raw_sids: dict[str, str] = {}
        self._input_ready: set[str] = set()
        self._input_flows: dict[str, _InputFlow] = {}
        self._subagent_notices: dict[tuple[str, str, int], tuple[bytes, float, bool, str]] = {}
        # 用户 m52703：回传轮的记录要把子代理自己干了什么也画出来。完成事件只带
        # 结果，过程得按会话 sid 从宿主记忆里读回来；用户 m53816 之后它单独落一条
        # 记录（夹在派发与回传之间），这里只暂存到完成通知到达那一刻。
        self._subagent_flows: dict[tuple[str, str, int], dict] = {}
        self._input_tasks: set = set()
        self._tasks: set = set()
        self._silent_task = None
        # 投递后的超时兜底任务（sid -> asyncio.Task），关闭时要一起取消
        self._watchdogs: dict[str, object] = {}
        self._retries: dict[str, object] = {}
        # 每个会话最近一次的原始消息事件（重试时要用它重投同一个 batch）
        self._last_events: dict[str, object] = {}
        self._active_rounds: dict[str, str] = {}
        # v3.51（用户 m07385 第 7 条）：这一轮「触发那一刻」的墙钟（sid -> ts）。
        # 轨迹 begin 时取走写进记录，算「触发 → 请求结束」的整段用时。
        self._round_trigger_at: dict[str, float] = {}
        # 用户 m05453：这一轮「抖动真的等了几秒」与「决策花了多久」，记录页要分三段写。
        self._round_jitter: dict[str, float] = {}
        # 2026-12-06（用户 m28375）：强制摘要轮每会话的冷却，避免同一窗口反复拉起。
        self._round_decision: dict[str, float] = {}
        # H06：这一轮真发出去几条（message_sent 钩子累加）。失败时据此停止自动重试，
        # 否则整轮重放会把同一句话再发一遍。
        self._round_sent: dict[str, int] = {}
        self._round_sent_ids: dict[str, set] = {}
        self._round_partial: dict[str, dict[str, str]] = {}
        # 上面两个只数条数；这里留正文，别的插件绕过框架发送层时用它补回复记录。
        self._round_sent_texts: dict[str, list] = {}
        # 用户 m26142 第 1 条：决策判了要回、但回复还没跑完的会话。这一轮别裁窗口，
        # 等回复结束再裁（以前是判要回立刻裁，回复读到的是裁完的窗口）。
        # 存的是「记下这一笔的时刻」：万一一轮没走到收束（异常、看门狗没兜住），
        # 超过 _TRIM_AFTER_TTL 秒就自动失效，不会把某个群的裁切永久锁死。
        self._trim_after: dict[str, float] = {}
        self._round_errors: dict[tuple[str, str], str] = {}
        # 用户 2026-11-07：回复快照要记这一轮实际用的模型与渠道。请求那一刻
        # 从 event.model_group / 适配器上取到就存这里，结算（含出错轮、看门狗）
        # 时按 (sid, event_id) 取回；取不到再退回 tracer 的默认模型名。
        self._round_reply_meta: dict[tuple[str, str], dict] = {}
        # 用户 m10400 图7：这一轮回复里带 tool_calls 的 LLM 响应（按 sid+event_id 存）。
        # 框架的记忆有时带工具往返、有时不带，不带的时候实时窗里就只剩「bot 说了
        # 什么」。tool_results 是在这一步之后才填进同一个对象的，所以这里只留引用，
        # 结算时再读出来补进窗口（window.commit_tool_round）。
        self._round_tool_refs: dict[tuple[str, str], list] = {}
        # 用户 m06995 第 2 项：回复模型也有「连续失败切换 / 切回主模型等待」。
        # 只放内存：重启后从主模型重新试，没必要写进会话状态（会改持久化 schema）。
        self._reply_fail_streak: dict[str, int] = {}
        self._reply_failed_key: dict[str, str] = {}
        self._reply_choices = {}
        self._reply_retry_next: dict[str, bool] = {}
        # 用户 m08153：0 次重试时强制补的那一次直接走备用模型，用这个标记带过去。
        self._reply_force_fallback: dict[str, bool] = {}
        # 用户 m06215：这一轮回复实际带的思考等级（按 sid 记），结算时写进记录。
        # 空串 = 跟随模型自己的设置（没传 reasoning_effort）。
        self._reply_effort: dict[str, str] = {}
        # 用户 m17492 图5/图6：别的插件的通知事件（is_notice）触发的这一轮不是聊天请求。
        # 请求侧按 (sid, event_id) 记一笔，结算时标成「工具回调」，不算空回复、不进统计。
        self._notice_rounds: dict[tuple[str, str], float] = {}
        self._settled_rounds: dict[tuple[str, str], float] = {}
        self._retry_events: dict[str, list] = {}
        self._round_roots: dict[tuple[str, str], str] = {}
        self._retry_roots: dict[str, str] = {}
        # A retry may reuse order only after the first full identity guard succeeded.
        # Keep hashes/identities, never message bodies, and never persist across reload.
        self._reply_order_proofs: dict[str, dict] = {}
        self._cleared_retry_rounds: set[tuple[str, str]] = set()
        # 已经写过 round_end 的轮（(sid, event_id) -> 写入时刻）。失败轮可能先被
        # 异常钩子/看门狗写一条，隔一会儿又来个 final，同一个 event_id 不能记两遍，
        # 否则统计里的 rounds 会虚高（用户 2026-10-24 第 2 条）。
        self._round_end_logged: dict[tuple[str, str], float] = {}
        # 最近一次被看门狗强制释放的那一轮（全局只留最近一条，健康条要看它）：
        # {sid, root_event_id, ts, attempts, retry_event_id, recovered_by, recovered_ts}
        # 只存「身份」，重试次数与成功与否读的时候从 retry_history 现取，避免两处记账。
        self._watchdog_last: dict = {}
        self.retry_history = None
        self._closed = False
        self.log = None            # 由 main.py 注入 DecisionLog
        self.window = None         # 由 main.py 注入 WindowManager
        # 用户 m19461 第 5 条：私聊昵称缓存（宿主不给昵称，问适配器要一次存下来）
        self.nick_names = None     # 由 main.py 注入 NickNames
        self._nick_pending: set = set()   # 正在问的号，同一个号只问一次
        self._nick_tried: dict = {}       # 号 -> 上次问的时刻（失败后隔一阵再试）
        self._nick_tasks: set = set()
        self.request_log = None    # 由 main.py 注入 RequestLog
        self.stats = None          # 由 main.py 注入 AdaptiveStats
        self.band_stats = None     # 由 main.py 注入 BandStats（按时段算平均消息/触发/回复）
        self.band_tune = None      # 由 main.py 注入 BandTuner（动态调整：按段微调概率）
        # v3.79（用户 m02095）：动态调整的节奏器（state/band_rhythm.py）。按「这次该
        # 隔几条」排队取代每条独立掷骰——兜底那套会把触发率顶高，调参器追不准。
        self.band_rhythm = None
        # 动态调整这一轮落在哪一段（槽位起止），结算时按它调那一段的概率
        self._adaptive_pending: dict[str, tuple] = {}
        # v3.84（用户 m04084 第 3 条）：判定时调参的内存节流（每条消息都试一遍太费，
        # 这里 60 秒一次；真正的间隔由 BandTuner 的 cooldown 管）
        self._tune_try_at: dict[str, float] = {}
        self.store = None          # 由 main.py 注入 StateStore
        self.overrides = None      # 由 main.py 注入 Overrides（每群独立配置）
        # 运行时健康计数（v2.82）：页面顶部那条状态灯靠它回答「插件还活着吗、
        # 消息收到了吗、为什么一条都没回」。全部只在内存里，重启归零。
        self.health = {
            "started": time.time(),
            "msgs": 0,            # 收到的消息条数（含被静音/太短丢掉的）
            "muted": 0,           # 因为会话被关掉直接丢弃的
            "triggers": 0,        # 触发了几轮
            "delivered": 0,       # 真投进 agent 的轮数
            "finals": 0,          # 收到结算的轮数
            "watchdog": 0,        # 看门狗强制释放的次数
            "last_msg_ts": 0.0,
            "last_msg_sid": "",
            "muted_by_sid": {},
            # v3.75（用户本轮第 3 条）：重试也救不回来的失败。页面顶部那条横幅
            # 读它——出错不能只在一个会话卡的小红字里，翻到别的页面就看不到了。
            "last_fail": {},
            # v3.91（用户 m05749）：进阶决策最近一次判了什么、跳过了几轮
            "last_decision": {},
            "decision_skip": 0,
        }

    def _decision_mode(self, sid: str = "") -> str:
        """这一刻该走哪条决策链：off / llm / jev（用户 m06706）。

        插件侧 decision_mode() 才是唯一权威（它还要处理单群覆盖与双开收敛），
        这里只负责「取不到就退回老口径」——老行为是只看 advanced_enabled，
        绝不能让插件侧出个异常就把决策整条关掉。
        """
        try:
            mode = str(self.plugin.decision_mode(sid) or "")
        except Exception:
            mode = ""
        if mode in ("off", "llm", "jev"):
            return mode
        try:
            return "llm" if self._c("advanced_enabled", sid) else "off"
        except Exception:
            return "off"

    # 暂停自动调参，仍原样读写设置。仅在执行和展示当前状态时解释旧模式。
    ADAPTIVE_PAUSED = True

    @classmethod
    def runtime_trigger_mode(cls, configured):
        if cls.ADAPTIVE_PAUSED and configured == "adaptive":
            # 有曲线时 _judge 优先走手动曲线，否则沿用原来的概率兜底。
            return "probability"
        return configured

    def _c(self, key: str, sid: str = ""):
        """取某项配置在当前会话下的有效值。

        每群独立配置全走这里：先查 overrides 再看全局，engine 里任何
        「跟某个群有关」的判定都不该直接读 plugin.xxx。
        """
        try:
            value = self.plugin.eff(key, sid)
        except Exception:
            value = getattr(self.plugin, key, None)
        return self.runtime_trigger_mode(value) if key == "trigger_mode" else value

    # ------------------------------------------------------------------ 持久化

    # 计数最多跨这么久还有效。隔夜的 9 条不该让今天第一条就触发。
    PERSIST_TTL = 6 * 3600

    def load_states(self) -> int:
        """从磁盘恢复会话状态，返回恢复了几个会话。

        热重载会把内存清空，不恢复的话「攒到 9 条」会归零，
        用户看到的就是「计数坏了」。
        """
        if self.store is None:
            return 0
        raw = self.store.load()
        now = time.time()
        restored = 0
        for sid, data in (raw or {}).items():
            try:
                st = SessionState.from_dict(sid, data)
            except Exception:
                continue
            # 太久以前的计数作废，避免昨天的 9 条今天开局就触发
            last = max(
                float(st.last_msg_ts or 0),
                float(st.last_trigger_ts or 0),
                float(st.last_reply_ts or 0),
            )
            if last and now - last > self.PERSIST_TTL:
                st.counter = 0
            # 会话 id 统一去掉适配器名（v2.42）；改名前后留下的多份合并成一份
            st.sid = normalize_sid(sid)
            old = self._states.get(st.sid)
            if old is not None:
                self._states[st.sid] = self._merge_states(old, st)
            else:
                self._states[st.sid] = st
                restored += 1
        if restored:
            logger.info(f"[multi-decision] 已恢复 {restored} 个会话的计数与统计")
        return restored

    @staticmethod
    def _merge_states(old: SessionState, new: SessionState) -> SessionState:
        """同一会话被拆成多份（旧 sid 带机器人名）时合并成一份。

        累计字段相加，瞬时字段以较新的那份为准。改名前后两段数据本来就属于
        同一个会话，分开算会让「总共触发多少轮」少一截。
        """
        if float(new.last_msg_ts or 0) > float(old.last_msg_ts or 0):
            old, new = new, old
        for key in ("total_messages", "total_triggers", "total_replies"):
            setattr(old, key, int(getattr(old, key, 0) or 0) + int(getattr(new, key, 0) or 0))
        for key in ("last_trigger_ts", "last_reply_ts"):
            if float(getattr(new, key, 0) or 0) > float(getattr(old, key, 0) or 0):
                setattr(old, key, getattr(new, key))
        return old

    def _persist_data(self) -> dict:
        out = {}
        for sid, st in self._states.items():
            try:
                out[sid] = st.to_dict()
            except Exception:
                continue
        return out

    def _persist_soon(self) -> None:
        if self.store is None:
            return
        try:
            self.store.save_throttled(self._persist_data())
        except Exception:
            logger.exception("[multi-decision] 会话状态落盘失败（已忽略）")

    # ------------------------------------------------------------------ 状态

    def state(self, sid: str) -> SessionState:
        sid = normalize_sid(sid)      # 会话 id 统一去掉适配器名（v2.42）
        st = self._states.get(sid)
        if st is None:
            st = SessionState(sid=sid)
            self._states[sid] = st
        return st

    def snapshot(self, sid: str) -> dict:
        st = self._states.get(sid)
        return st.snapshot() if st else {"sid": sid}

    # ------------------------------------------------------------------ 入口

    async def handle_llm_request(self, event, request, tag_set=None) -> None:
        """ON_LLM_REQUEST 入口：采集历史 → 换成窗口快照 → 暂存请求记录。

        这里只读不裁。裁切必须等真空闲，见 handle_final。
        """
        try:
            await self._handle_llm_request(event, request, tag_set)
        except Exception:
            logger.exception(
                "[multi-decision] 窗口钩子异常（已吞掉，本轮退回框架原生记忆）"
            )

    async def _tool_media_refs(self, sid: str, until: float = 0.0, skip=()) -> list:
        """工具刚发出去的那批图（用户 m20315 第 1 条）。

        走框架自己的 message_history（同一个连接池），比另开只读 sqlite 稳：
        真机上 WAL 正被框架写着，外面再开一个只读连接会直接报
        file is not a database。
        """
        svc = getattr(self.ctx, "message_history", None)
        if svc is None:
            return []
        key = ""
        try:
            key = self.window.raw_sid(sid) if self.window is not None else ""
        except Exception:
            key = ""
        if not key or key == sid:
            try:
                key = await self.plugin._session_key_of(sid)
            except Exception:
                key = key or str(sid or "")
        if not key:
            return []
        try:
            page = await svc.list_messages(key, limit=120)
        except Exception:
            logger.debug("[multi-decision] %s 读工具出站图失败（已忽略）", sid, exc_info=True)
            return []
        return tool_media_from_records(
            getattr(page, "messages", None) or [], _data_root(), until, skip)

    def note_tool_round(self, event, llm_resp) -> None:
        """记下这一轮回复里带 tool_calls 的响应，结算时补进实时窗（用户 m10400 图7）。

        框架的记忆有时带工具往返、有时不带，不带的时候窗口里只剩「bot 说了什么」，
        看不到它查过什么、查回来什么。这里只留引用：tool_results 是在这一步之后才
        填进同一个对象的，等 _handle_final 结算时再读出来（window.commit_tool_round）。

        只认框架真正跑 agent 的那个批次事件（_active_rounds 里登记过的 event_id）：
        决策链不走事件总线、自己发请求，不会走到这里，所以决策轮的 view_forward
        之类工具不会被误记进窗口。
        """
        try:
            if not getattr(llm_resp, "tool_calls", None):
                return
            sid = normalize_sid(getattr(event, "sid", "") or getattr(getattr(event, "session", None), "sid", ""))
            eid = str(getattr(event, "event_id", "") or "")
            if not sid or not eid:
                return
            if self._active_rounds.get(sid) != eid:
                return
            self._round_tool_refs.setdefault((sid, eid), []).append(llm_resp)
        except Exception:
            logger.debug("[multi-decision] 记录工具往返失败（已忽略）", exc_info=True)

    async def _commit_tool_notes(self, sid: str, request) -> int:
        """把本轮的工具回调提前入窗，并从 user_prompt 里摘掉（用户 m20315）。

        别的插件（nai 出图这类）异步完成时，把结果以一条
        name="<工具>_completion" 的 Prompt 挂进下一轮请求的 user_prompt。框架
        assemble_prompt 会把 user_prompt 里所有 Prompt 拼成**最后一条 user**，
        于是模型和快照里都成了「user 说第 1 张画好了」，图也进不了上下文。

        这里在取快照之前把它摘出来，按 assistant 记进窗口（带工具刚发的那批图），
        本轮请求的 messages 里就有这条 assistant 了；user_prompt 里不再有它，
        框架也就不会把它拼成 user。

        同一轮里框架还会把一条空 Notice 壳（「[19:58] Notice [group_id…] | 」）
        当普通消息塞进 user_prompt。它不是谁说的话，这里一并摘掉，时间取通知头
        上的 [HH:MM]，和工具回调合成同一条 assistant（用户 m20315 第 2 条）。
        """
        if self.window is None:
            return 0
        parts = getattr(request, "user_prompt", None)
        if not isinstance(parts, list) or not parts:
            return 0
        # 热重载时 engine 可能在 window.manager 之前被重新导入，模块级
        # `from ..window.manager import is_notice_shell_text` 会绑到旧函数上，
        # 旧正则只认短格式，长格式 Notice 就摘不掉。这里运行时再取一次，
        # 保证用的是当前 window.manager 里的实现（用户 m01243 复验）。
        from ..window.manager import is_notice_shell_text as _is_notice_shell_text
        from ..window.manager import notice_shell_ts as _notice_shell_ts
        keep, notes, notices = [], [], []
        for p in parts:
            name = str(getattr(p, "name", "") or "")
            if name.endswith("_completion"):
                notes.append((name[: -len("_completion")], getattr(p, "content", "")))
                continue
            # 用户 m20315 第 2 条：nai 完成时框架还会把一条空 Notice 壳当普通
            # 消息塞进 user_prompt。它不是谁说的话，和工具回调合成一条 assistant，
            # 时间用通知头上的 [HH:MM]，不能让它单独占一条 user。
            content = getattr(p, "content", "")
            if _is_notice_shell_text(content):
                notices.append(content)
                continue
            keep.append(p)
        if not notes and not notices:
            return 0
        # 用户 m01243：真机上 Notice 仍留在 user_prompt，先打一行能看出
        # 新代码是否加载、每段正文到底是什么；确认后可以删掉。
        logger.info("[multi-decision] %s 工具回调检查 v3：notes=%d notices=%d parts=%s",
                    sid, len(notes), len(notices),
                    [(str(getattr(p, "name", "") or ""), repr(str(getattr(p, "content", ""))[:160]))
                     for p in parts])
        if not notes:
            # 只有 Notice 壳、没有工具回调：本轮没有可合并的工具结果
            # （也可能是钩子顺序变了，别的插件还没把 completion 挂进来）。
            # 这时绝不能摘壳——摘了模型就不知道被唤醒的原因，回调也会整条丢失。
            return 0
        request.user_prompt = keep
        at = _notice_shell_ts(notices[0]) if notices else 0.0
        at = at or time.time()
        added = 0
        skip = set()
        for tool, body in notes:
            refs = await self._tool_media_refs(sid, time.time(), skip)
            added += self.window.commit_tool_note(sid, tool, body, ts=at, refs=refs)
            for ref in refs or ():
                if isinstance(ref, dict) and ref.get("path"):
                    skip.add(str(ref["path"]).replace("\\", "/"))
        if added:
            logger.info("[multi-decision] %s 工具回调提前入窗 %d 条（已从 user_prompt 摘掉）",
                        sid, added)
        return added

    @staticmethod
    def _stop_reply_event(event) -> None:
        stop = getattr(event, "stop", None)
        if callable(stop):
            stop()

    def _bind_reply_attempt(self, sid, eid, epoch, event, request, *, claim_task=True) -> None:
        """Freeze ownership before queueing; attach the actual workflow at its hook."""
        owner = (self._reply_failure_token, sid, eid, epoch)
        attempt = self._reply_attempts.get(sid)
        if attempt is None or attempt.owner != owner:
            st = self.state(sid)
            if not st.busy:
                st.busy = True
                st.busy_since = time.time()
            idle = self._watchdog_seconds(sid)
            total = self._watchdog_total_seconds(sid)
            now = time.time()
            loop = asyncio.get_running_loop()
            attempt = SimpleNamespace(owner=owner, event=event, task=None, tasks=set(),
                deadline=loop.time() + max(0.0, st.busy_since + idle - now),
                hard_deadline=loop.time() + max(0.0, st.busy_since + total - now),
                last_progress=loop.time(), expired=False)
            flow = self._input_flows.get(sid)
            pending = getattr(flow, "pending_timing", None)
            if pending and pending[0] == epoch and flow.event_id == eid:
                attempt.decision_timing = pending[1]
                flow.pending_timing = None
            self._reply_attempts[sid] = attempt
            # Rebind the timer to this epoch without extending the original budget.
            self._arm_watchdog(sid, st)
        if request is not None:
            request._mdp_reply_round = owner
        event._mdp_reply_round = owner
        if not claim_task:
            return
        task = asyncio.current_task()
        if attempt.task is None and task is not None:
            attempt.task = task
        self._track_reply_task(attempt, task)

        async def check():
            await self._check_reply_round(owner)

        owner_task = task or attempt.task
        if owner_task is not None:
            check.owner_task = owner_task
        check.force_on_detached = lambda: self._closed
        check.reply_event = event

        raw_sid = getattr(event, "sid", None) or getattr(getattr(event, "session", None), "sid", None)
        check.blocks_reference = lambda session, chain: blocks_reference_delivery(
            self.plugin, sid, raw_sid, session, chain)
        # Only the initiating reply task owns the guard; background tasks that
        # inherit this context skip it unless the engine is closing/closed.
        self._reply_delivery.set_check(check)

    def _track_reply_task(self, attempt, task) -> None:
        if task is None or task in attempt.tasks:
            return
        attempt.tasks.add(task)
        self._reply_tasks.add(task)

        def done(finished):
            attempt.tasks.discard(finished)
            self._reply_tasks.discard(finished)
        task.add_done_callback(done)

    def _timed_reply(self, source):
        owner = getattr(source, "_mdp_reply_round", None)
        if not isinstance(owner, tuple) or len(owner) != 4 or owner[0] is not self._reply_failure_token:
            return None
        attempt = self._reply_attempts.get(owner[1])
        if attempt and attempt.owner == owner and getattr(attempt, "decision_timing", None):
            return attempt
        return None

    def _outgoing_tool_definitions(self, request):
        """Keep and record the host originals after it rebuilds tools and the final-step guard runs."""
        owner = getattr(request, "_mdp_reply_round", None)
        if not isinstance(owner, tuple) or len(owner) != 4 or owner[0] is not self._reply_failure_token:
            return request
        _, sid, eid, _ = owner
        tools = getattr(request, "tools", None)
        store = getattr(self.plugin, "tool_definitions", None)
        if tools and store is not None:
            try:
                # The compatibility boundary only returns a deep copy of the host schemas;
                # legacy custom overrides are never read. Keep the executor request pristine.
                outgoing = copy.copy(request)
                outgoing.tools = store.apply(tools)
                request = outgoing
            except Exception:
                logger.exception("[multi-decision] 复制原始工具定义失败，本次直接使用请求原件")
        if self.request_log is not None:
            try:
                self.request_log.note_tool_definitions(sid, eid, getattr(request, "tools", None))
            except Exception:
                logger.exception("[multi-decision] 未能记录回复工具定义，不影响本轮请求")
        return request

    def _on_reply_call(self, request):
        attempt = self._timed_reply(request)
        if attempt and not hasattr(attempt, "provider_started"):
            attempt.provider_started = time.monotonic()
        return self._rewrite_reply_final_hint(request)

    def _publish_reply_timing(self, event, *, fallback=False):
        attempt = self._timed_reply(event)
        if attempt and getattr(attempt, "reply_elapsed", None) is not None:
            if not fallback or "reply" not in attempt.decision_timing:
                attempt.decision_timing["reply"] = attempt.reply_elapsed

    def _record_decision_timing(self, event) -> dict:
        """把实时窗口那份决策计时原样交给请求记录落盘（防抖、请求、回复）。"""
        attempt = self._timed_reply(event)
        timing = clean_decision_timing(getattr(attempt, "decision_timing", None) if attempt else None)
        return {"decision_timing": timing} if timing else {}

    def _rewrite_reply_final_hint(self, request):
        """用户 m8xxx：最后一次模型调用前，把「最后一轮提醒」模块的正文交给模型。

        3.2 及更早：框架自己在最后一步追加 <system_reminder>，这里就地换掉正文。
        3.3 起回复链路不再注入这条提示（没有可替换的原文），改由插件把模块正文
        追加成一条 user 消息；那条消息由 reply_media 在这次调用结束后按对象身份删掉。
        """
        layouts = getattr(self.plugin, "prompt_layouts", None)
        if layouts is None:
            return None
        sid = getattr(request, "_mdp_reply_sid", "") or ""
        try:
            if layouts.rewrite_final_hint(request, sid):
                return None
        except Exception:
            logger.debug("[multi-decision] 替换最后一轮提醒失败（已吞掉）", exc_info=True)
        return layouts.append_final_hint(
            request, sid, rounds=getattr(request, "_mdp_reply_rounds", 0) or 0)
    async def _check_reply_round(self, owner) -> None:
        """Fail closed before/after provider work and before any owned send."""
        if (not isinstance(owner, tuple) or len(owner) != 4
                or owner[0] is not self._reply_failure_token):
            return  # A foreign/unmanaged request is outside this engine's scope.
        _, sid, eid, epoch = owner
        attempt = self._reply_attempts.get(sid)
        flow = self._input_flows.get(sid)
        st = self._states.get(sid)
        if (self._closed or attempt is None or attempt.owner != owner or attempt.expired
                or flow is None or flow.epoch != epoch or flow.phase != "active"
                or flow.event_id != eid or self._active_rounds.get(sid) != eid
                or (sid, eid) in self._settled_rounds or st is None or not st.busy):
            raise asyncio.CancelledError("reply attempt is no longer active")
        self._track_reply_task(attempt, asyncio.current_task())
        if asyncio.get_running_loop().time() < attempt.deadline:
            return
        async with flow.lock:
            if (self._reply_attempts.get(sid) is attempt and flow.epoch == epoch
                    and flow.phase == "active" and self._active_rounds.get(sid) == eid
                    and (sid, eid) not in self._settled_rounds and st.busy):
                await self._expire_reply_locked(sid, flow, st)
        raise asyncio.CancelledError("reply attempt exceeded its deadline")

    async def guard_reply_request(self, event) -> None:
        owner = getattr(event, "_mdp_reply_round", None)
        if isinstance(owner, tuple) and len(owner) == 4 and owner[0] is not self._reply_failure_token:
            self._stop_reply_event(event)
            raise asyncio.CancelledError("reply publication belongs to an unloaded engine")
        await self._check_reply_round(owner)

    async def _accept_reply_callback(self, event) -> bool:
        try:
            await self._check_reply_round(getattr(event, "_mdp_reply_round", None))
        except asyncio.CancelledError:
            return False
        return True

    def _accepted_reply_failure(self, event) -> bool:
        owner = getattr(event, "_mdp_reply_round", None)
        if (not isinstance(owner, tuple) or len(owner) != 4
                or owner[0] is not self._reply_failure_token
                or getattr(event, "_mdp_reply_failed_round", None) != owner):
            return False
        _, sid, eid, epoch = owner
        flow = self._input_flows.get(sid)
        return bool(not self._closed and flow is not None and flow.epoch == epoch
            and self._active_rounds.get(sid) == eid and (sid, eid) in self._settled_rounds
            and (sid, eid) in self._round_errors)

    def late_render_snapshot(self, event) -> None:
        """用户 m24756：模型回话时把这一轮的 system 段再渲染一遍写回快照。

        框架在 ON_LLM_REQUEST 之后才往 format 段填 message_types / root_tags，
        钩子那一刻渲染出来的快照会缺这一截。Prompt.to_string() 不缓存，所以
        响应时对同一批对象再渲染一次就能拿到模型真正看到的文本。
        """
        log = getattr(self, "request_log", None)
        if log is None:
            return
        sid = ""
        try:
            sid = getattr(event, "sid", "") or event.session.sid
        except Exception:
            sid = getattr(event, "sid", "") or ""
        sid = normalize_sid(sid)
        if not sid:
            return
        log.late_render(sid, str(getattr(event, "event_id", "") or ""))
        # 用户 m09537：排在咱们后面跑的插件，注入的段钩子那一刻还看不见；
        # 响应时 request 已经是最终形态，补扫一次，卡片下一轮就能出现。
        layouts = getattr(getattr(self, "plugin", None), "prompt_layouts", None)
        if layouts is not None:
            try:
                layouts.note_plugin_segs_late(sid)
            except Exception:
                logger.debug("[multi-decision] 响应时补扫插件注入段失败（已吞掉）", exc_info=True)
    async def guard_reply_final(self, event, result) -> None:
        if self._accepted_reply_failure(event):
            steps = list(getattr(result, "step_results", None) or [])
            tail = str(getattr(steps[-1], "raw_output", "") or "").strip() if steps else ""
            if not tail or tail.startswith("[ProviderError]"):
                return  # Complete the already accepted error trace, never re-settle it.
        await self._check_reply_round(getattr(event, "_mdp_reply_round", None))

    async def guard_reply_response(self, event, response) -> None:
        if getattr(response, "status", None) == "error" and self._accepted_reply_failure(event):
            return
        try:
            await self._check_reply_round(getattr(event, "_mdp_reply_round", None))
        except asyncio.CancelledError:
            # Some host versions still inspect a stopped executor's last response.
            response.text_response = ""
            for name in ("tool_calls", "tool_results"):
                items = getattr(response, name, None)
                if isinstance(items, list):
                    items.clear()
            self._stop_reply_event(event)
            raise
        attempt = self._timed_reply(event)
        if attempt and getattr(response, "status", None) != "error":
            start = getattr(attempt, "provider_started", getattr(attempt, "request_started", None))
            if start is not None:
                attempt.reply_elapsed = round(time.monotonic() - start, 3)

    def capture_reply_trim(self, event, response) -> None:
        """Hide the private suffix before delivery, including on non-final tool steps."""
        raw = getattr(response, "text_response", "") or ""
        owner = getattr(event, "_mdp_reply_trim_owner", None)
        requested = owner is not None and owner == getattr(event, "_mdp_reply_round", None)
        body, status = split_reply_trim_status(raw, requested)
        if body != raw:
            response.text_response = body
        event._mdp_reply_trim_vote = None
        event._mdp_reply_trim_raw = None
        if not requested:
            return
        _, sid, eid, epoch = owner
        flow = self._input_flows.get(sid)
        if (self._closed or flow is None or flow.phase != "active"
                or flow.epoch != epoch or flow.event_id != eid
                or self._active_rounds.get(sid) != eid):
            return
        # 暂存真实解析结果：若本步随后因「仅 spawn_agent + 已有正文」提前收尾，
        # finalize_early_reply_trim 会据此恢复裁切投票与状态，避免被误记为 missing。
        event._mdp_reply_trim_raw = (
            owner, status, bool(body.strip()), getattr(response, "status", None) != "error"
        )
        if getattr(response, "tool_calls", None):
            status = "missing"  # An intermediate tool step is not the final answer.
        elif status == "approved" and body.strip() and getattr(response, "status", None) != "error":
            event._mdp_reply_trim_vote = owner
        if self.request_log is not None:
            self.request_log.note_reply_trim(sid, eid, status)

    def finalize_early_reply_trim(self, event, step=None) -> None:
        """Recover the real reply_trim decision when spawn_early_finish ends Step 1 as final."""
        owner = getattr(event, "_mdp_reply_trim_owner", None)
        if owner is None or owner != getattr(event, "_mdp_reply_round", None):
            return
        raw_info = getattr(event, "_mdp_reply_trim_raw", None)
        if not isinstance(raw_info, tuple) or len(raw_info) != 4 or raw_info[0] != owner:
            return
        _, status, has_body, ok_status = raw_info
        _, sid, eid, epoch = owner
        flow = self._input_flows.get(sid)
        if (self._closed or flow is None or flow.phase != "active"
                or flow.epoch != epoch or flow.event_id != eid
                or self._active_rounds.get(sid) != eid):
            return
        event._mdp_reply_trim_vote = (
            owner if (status == "approved" and has_body and ok_status) else None
        )
        if self.request_log is not None:
            self.request_log.note_reply_trim(sid, eid, status)

    def note_decision_trim_request(self, sid: str) -> None:
        """Only the running decision (including a JEV transfer) owns its timeout snapshot."""
        flow = self._input_flows.get(sid)
        if (flow is not None and flow.phase == "active" and flow.runner is asyncio.current_task()
                and flow.pending_decision is not None):
            flow.pending_decision.update(trim_requested=True, trim_status="missing")

    async def _expire_reply_locked(self, sid, flow, st, *, cancel_runner=True) -> None:
        """One timeout settlement shared by timer, ingress and transport checks."""
        eid = str(self._active_rounds.get(sid, "") or "")
        if not st.busy or (eid and (sid, eid) in self._settled_rounds):
            return
        if eid:
            self._settled_rounds[(sid, eid)] = time.time()
        attempt = self._reply_attempts.get(sid)
        current = asyncio.current_task()
        if attempt is not None and attempt.owner[2:] == (eid, flow.epoch):
            attempt.expired = True
            self._stop_reply_event(attempt.event)
            for task in tuple(attempt.tasks):
                if task is not current and not task.done():
                    task.cancel()
        self.health["watchdog"] += 1
        wd = self._watchdog_seconds(sid)
        total = self._watchdog_total_seconds(sid)
        # 用户 m01587：两种超时分开说——「多久没动静」还能靠重试救，
        # 「整轮跑太久」说明这一轮本身就不该再等。
        hit_total = bool(attempt is not None
                         and getattr(attempt, "hard_deadline", None) is not None
                         and asyncio.get_running_loop().time() >= attempt.hard_deadline)
        pending_decision = flow.pending_decision if not eid and flow.phase == "active" else None
        if pending_decision is not None:
            st.last_error = f"决策超时：{wd:g} 秒内未完成，本轮已取消"
            logger.warning("[multi-decision] %s %s，迟到结果不再接受", sid, st.last_error)
        elif hit_total:
            st.last_error = "整轮超过 %d 秒总时长上限，本次请求已作废" % int(total)
            logger.warning(
                "[multi-decision] %s 整轮超过 %.1fs 总时长上限，本次请求作废并取消，迟到结果不再接受",
                sid, total)
        else:
            st.last_error = "投递后 %d 秒没有任何结算，本次请求已作废" % int(wd)
            logger.warning(
                "[multi-decision] %s 超过 %.1fs 没有任何进展，本次请求作废并取消，迟到结果不再接受",
                sid, wd)
        st.last_error_at = time.time()
        if pending_decision is not None:
            # 在输入锁内取走本轮记录，避免重复结算。决策还没有回复轮编号，不能走 flush。
            flow.pending_decision = None
            if self.request_log is not None:
                try:
                    self.request_log.write_decision_snapshot(sid, {
                        **pending_decision, "failed": True, "reply": False,
                        "error": st.last_error,
                        "elapsed": max(0.0, st.last_error_at - pending_decision["ts"]),
                    })
                except Exception:
                    logger.exception("[multi-decision] %s 决策超时记录落盘失败（继续结算）", sid)
        else:
            self._watchdog_record_failure(sid, st)
            # 回复看门狗超时仍算回复模型失败，决策超时不记到还没调用的回复模型上。
            self._note_reply_model_result(sid, False, exhausted=bool(self._c("timeout_no_retry", sid)))
        if bool(self._c("timeout_no_retry", sid)):
            # 用户 m05550：都等了 3 分钟，再回也可能失真——开了这个开关就只掐断、不重试。
            st.retry_at = 0.0
            st.retry_count = 0
            self._retry_status(sid, self._retry_roots.pop(sid, ""), "not_retried")
            self._retry_events.pop(sid, None)
            self._note_fail(sid, st)
            logger.warning(
                "[multi-decision] %s 看门狗超时后不重试（timeout_no_retry=开），这一轮直接放弃",
                sid)
        else:
            self._retry_after_fail(sid, st)
        runner = flow.runner
        if cancel_runner and runner is not None and runner is not current and not runner.done():
            if st.debounce_task is runner:
                st.debounce_task = None
                st.debounce_deadline = 0.0
            runner.cancel()
        await self._settle_input_locked(sid, flow, trigger="watchdog")

    async def _handle_llm_request(self, event, request, tag_set=None) -> None:
        plugin = self.plugin
        if not plugin.enabled or request is None:
            return

        sid = ""
        try:
            sid = getattr(event, "sid", "") or event.session.sid
        except Exception:
            sid = getattr(event, "sid", "") or ""
        sid = normalize_sid(sid)
        if not sid:
            return

        eid = str(getattr(event, "event_id", "") or "")
        if self._closed or (sid, eid) in self._settled_rounds:
            self._stop_reply_event(event)
            raise asyncio.CancelledError("reply round is no longer active")
        # A delayed hook must not rebind an expired event to a fresh epoch.
        await self.guard_reply_request(event)
        # 用户 2026-11-07：这一轮回复用的模型/渠道先记下来。结算时 event 可能
        # 已经拿不到了（看门狗、异常钩子），那时只能靠这份缓存。
        self._note_reply_meta(sid, eid, event)
        # 用户 m17492 图5/图6：别的插件（如 nai 出图）完成时发的是 is_notice 通知事件，
        # 框架照样跑一整轮 LLM。这一轮不是聊天请求，标记下来，结算时记成「工具回调」。
        _msgs = _event_messages(event)
        subagent_return = any(_is_subagent_return(m) for m in _msgs)
        notice_round = bool(_msgs) and len(_event_notice_messages(event)) == len(_msgs)
        if notice_round:
            self._notice_rounds[(sid, eid)] = time.time()
        if self._active_rounds.get(sid) != eid:
            self._bind_retry_round(sid, eid, event)
            st = self.state(sid)
            st.last_error = ""
            st.last_error_at = 0.0
        if self._active_rounds.get(sid) != eid:
            # H06：新的一轮从头数「发了几个」，别把上一轮的账带进来
            self._round_sent.pop(sid, None)
            self._round_sent_ids.pop(sid, None)
            self._round_partial.pop(sid, None)
            self._round_sent_texts.pop(sid, None)
        self._active_rounds[sid] = eid
        flow = self._input_flow(sid)
        flow.event_id = eid
        if flow.phase == "idle":
            flow.epoch += 1
            flow.phase = "active"
        self._capture_retry_events(sid, event)
        now = time.time()
        for key, settled_at in list(self._settled_rounds.items()):
            if now - settled_at > 900:
                self._settled_rounds.pop(key, None)
                self._round_errors.pop(key, None)
                self._cleared_retry_rounds.discard(key)
        # 回复快照的模型/渠道缓存同样带 TTL：没走到结算的轮不能一直占着内存
        for key, meta in list(self._round_reply_meta.items()):
            if now - float(meta.get("ts") or 0.0) > 900:
                self._round_reply_meta.pop(key, None)
        # 通知轮标记同样带 TTL：没走到结算的轮不能一直占着内存
        for key, seen_at in list(self._notice_rounds.items()):
            if now - float(seen_at or 0.0) > 900:
                self._notice_rounds.pop(key, None)
        # round_end 去重表同样带 TTL：失败轮的 event_id 过了 15 分钟不可能再来 final
        for key, logged_at in list(self._round_end_logged.items()):
            if now - logged_at > 900:
                self._round_end_logged.pop(key, None)

        # A retry reusing the host Request needs a new successful ownership proof.
        # Clear only our marker before any await/collection that may fail.
        self._reply_media.unstage(request)
        request._mdp_reply_projection = None
        if hasattr(request, "_mdp_retained_ready"):
            delattr(request, "_mdp_retained_ready")
        epoch = flow.epoch
        self._bind_reply_attempt(sid, eid, epoch, event, request)
        # 用户 m01587：每发起一次模型调用都算「有进展」，把无进展窗口往后推。
        self._touch_reply_progress(sid, request._mdp_reply_round)
        media_by_id = await self._incoming_media(event, request, sid)
        await self._check_reply_round(request._mdp_reply_round)
        framework = list(getattr(request, "messages", None) or [])
        round_origin = None
        search_return = False
        return_name = ""
        if subagent_return and len(_msgs) == 1:
            owner = getattr(_msgs[0], "_mdp_subagent_completion", None)
            session = getattr(event, "session", None)
            raw_sid = str(getattr(session, "sid", "") or "")
            if isinstance(owner, tuple) and len(owner) == 3 and owner[0] == getattr(session, "internal_id", None):
                round_origin = "subagent_return"
                search_return = await is_web_search_return(getattr(plugin, "ctx", None), owner)
                return_name = await subagent_return_name(getattr(plugin, "ctx", None), owner)
                await self._check_reply_round(request._mdp_reply_round)
                try:
                    effective = getattr(self.window, "_bool_eff", None)
                    drop_tools = (effective("window_drop_tools", sid, False) if callable(effective)
                                  else self._c("window_drop_tools", sid) is True)
                    request.messages = copy.deepcopy(project_handoff_history(
                        framework, owner, raw_sid, drop_tools=drop_tools))
                except Exception:
                    logger.debug("[multi-decision] 子代理交接保留原历史", exc_info=True)
        elif _msgs and not _event_notice_messages(event):
            event_ids = tuple(str(getattr(m, "message_id", "") or "") for m in _msgs)
            if all(mid and mid != "system_message" for mid in event_ids) and len(set(event_ids)) == len(event_ids):
                round_origin = event_ids
        window_owned = False
        # 核实过父会话的回传轮走父会话自己的窗口：等返回期间进来的待发 user 必须先并入，
        # 再与返回通知一起成为本轮上下文；未核实的通知不接管窗口。
        verified_return = round_origin == "subagent_return"
        if (not subagent_return or verified_return) and self._c("window_enabled", sid) and self.window is not None:
            is_group = sid.startswith("gm:")
            incoming_ids = self._incoming_ids(request)
            added = self.window.collect(
                sid,
                framework,
                skip_history=is_group,
                incoming_ids=incoming_ids,
                raw_sid=self._raw_sids.get(sid) or sid,
            )
            # v4.05（用户 m12604）：这里只是兜底——正常路径上判定一做完就把自己
            # 那条消息 append 进窗口了（_decision_gate 的判要回／判不回两处），
            # 这一处只补「上轮异常没落下来」的漏网判定。commit_decision 只追加还
            # 没 committed 的，所以正常情况下它什么都不做。
            try:
                self.window.commit_decision(sid)
            except Exception:
                logger.exception(f"[multi-decision] {sid} 决策消息补落失败（已吞掉）")
            # 用户 m20315：工具回调（nai 出图这类异步结果）要作为一条真正的
            # assistant 消息进窗口——带图、排在 Notice 之前，模型和页面看到的是
            # 同一条。以前它留在 user_prompt 里，被框架拼成最后一条 user，快照
            # 里就成了「user 说第 1 张画好了」，图也进不了上下文。
            try:
                await self._commit_tool_notes(sid, request)
            except Exception:
                logger.exception(f"[multi-decision] {sid} 工具回调提前入窗失败（已吞掉）")
            # 裁切挪到「本轮请求组装前」（用户 m03343 第 3 条）：这一刻窗口里已经有
            # 本轮输入、上一轮 bot 回复补回的、以及工具往返，全都算名额；裁完紧接着
            # 取快照，所以请求里带的就是保留条数（keep=30 就是 30 条），不会再出现
            # 「刚裁到 36 条、这轮请求也带 36 条」。round_end 那一处仍保留，兜
            # 「之后没人再发消息，所以一直没裁」的场景。
            # 用户 m26142 第 1 条：决策刚判要回的这一轮不裁——这次回复请求要拿到完整
            # 窗口（以前判要回立刻裁，22:33 那次 91 条被裁到 20 条，回复只读 20 条）。
            # 缺的那一刀交给回复结束后的 _settle_input_locked 补。
            if self._trim_deferred(sid):
                logger.debug(f"[multi-decision] {sid} 这一轮判要回，请求前不裁（回复结束后补裁）")
            else:
                try:
                    self.window.maybe_trim(sid, trigger="before_request", event_id=eid)
                except Exception:
                    logger.exception(f"[multi-decision] {sid} 请求前裁切异常（已吞掉）")
            snap = self.window.snapshot(sid)
            if snap:
                request.messages = snap
                logger.debug(
                    f"[multi-decision] {sid} 窗口快照 {len(snap)} 条（本轮新增 {added}）"
                )
            elif is_group:
                # 群聊冷启动：一条历史都不带，只发本轮消息（用户 m24996：
                # 「群聊我说重启后不需要历史消息就是不需要」）
                request.messages = []
                logger.debug(f"[multi-decision] {sid} 群聊冷启动，本轮不带历史")
            else:
                # Empty after filtering or trimming is authoritative, not a cold start.
                state = getattr(self.window, "_states", {}).get(sid)
                if state and (state.messages or getattr(state, "framework_seen_ids", None)):
                    request.messages = []
                else:
                    request.messages = self.window.normalize(framework, sid)
            # Authorization comes from this successful collect/snapshot takeover,
            # never from matching text, an old decision note or a request attribute.
            window_owned = True

        request._mdp_trim_request = False
        request._mdp_reply_trim_injected = False
        event._mdp_reply_trim_owner = None
        event._mdp_reply_trim_vote = None
        event._mdp_reply_trim_raw = None

        # 原生图片引用必须指向真实存在的文件（用户 m05205）：框架的
        # resolve_media_references 遇到被清理掉的图会抛 ValueError，而这一抛
        # 在框架里没有日志也没有兜底，整轮请求就这么挂着，只有看门狗 180 秒后
        # 才发现。这里有副本就把文件还原回 session_media，找不回来就换成占位。
        try:
            _kept, _dropped = sanitize_native_refs(request.messages)
            if _dropped:
                logger.warning(
                    f"[multi-decision] {sid} 有 {_dropped} 张图片的原始文件已被框架清理且没有副本，"
                    f"已改成 [图片] 占位（保留 {_kept} 张）"
                )
        except Exception:
            logger.exception(f"[multi-decision] {sid} 原生图片引用检查异常（已吞掉）")

        self._repair_render_failures(request, tag_set)

        self._hoist_identity(request, sid)

        self._strip_group_tags(request)
        self._fix_self_at_names(request, sid, event=event)

        # v4.06（用户 m12879）：本轮真正的 message_id 得在这里算——下面的
        # _strip_seen_incoming 会把已经并进窗口的那几条从 user_prompt 里剔掉，
        # 晚点再取就是空的，快照也就切不出本轮那一段了。
        round_ids = self._incoming_ids(request)

        self._mark_mentions(request, sid)
        retained = self._retain_decision_round(request, sid, round_ids, event=event)
        if not retained:
            self._drop_incoming(request)

        self._split_incoming(request)

        self._strip_seen_incoming(request)

        # 本轮消息发出去之后立刻记进窗口（v2.53，原来只有群聊冷启动才记）。
        # 不记的话它们要等下一轮 collect 从框架记忆里捞回来，这中间的间隙里
        # 既不在历史也不在待发，页面上就是「两轮之间凭空少了几条」（m26251）。
        # commit 在 snapshot 之后，本轮请求不会因此多出内容。
        if (not subagent_return or verified_return) and self.window is not None and self._c("window_enabled", sid):
            self.window.commit_round(
                sid, getattr(request, "user_prompt", None), media_by_id=media_by_id,
                replay=self._is_retry_round(sid, eid),
            )
            # Keep the actual incoming originals for the window. Filter only the
            # already split message prompts, before staging text or native media.
            blocked_ids = getattr(self.window, "blacklist_dropped_ids", None)
            parts = getattr(request, "user_prompt", None)
            if round_ids and callable(blocked_ids) and isinstance(parts, list):
                excluded = round_ids.intersection(blocked_ids(sid))
                if excluded:
                    request.user_prompt = [
                        p for p in parts if getattr(p, "name", "") != "message"
                        or self.window._bl_mid_of(getattr(p, "content", "")) not in excluded
                    ]
                    round_ids -= excluded
                    for mid in excluded:
                        media_by_id.pop(mid, None)

        # 用户 m06995 第 2 项：回复看图关掉时，历史与本轮都不带原图（只留 [图片] 占位）。
        try:
            reply_keep = None if self._c("reply_see_images", sid) is not False else 0
        except Exception:
            reply_keep = None

        attach_handoff_note(request, Prompt, matched=round_origin == "subagent_return",
                            search_result=search_return, name=return_name)
        self._attach_subagent_wait(request, event, sid, owner if verified_return else None)

        # 原始本轮先入窗；模型侧再统一投影，别把派生图与说明写回页面/存档。
        # 交接提醒必须挂在媒体 stage 之前：stage 之后再追加 message 提示词，
        # 发送前的 fail-closed 校验会判成「提示词变了」并拒绝整轮。
        try:
            self._prepare_reply_media(request, sid, media_by_id, event=event,
                                      window_owned=window_owned, keep=reply_keep,
                                      burst_ids=round_ids)
        except Exception:
            logger.exception(f"[multi-decision] {sid} 本轮图片准备失败（保留原请求）")
            if getattr(request, "_mdp_retained_round", None):
                # The adapter did not take over: keep the original Prompt, but remove
                # only its still-present history duplicate, not all current round users.
                self._reply_media.unstage(request)
                delattr(request, "_mdp_retained_round")
                if hasattr(request, "_mdp_retained_ready"):
                    delattr(request, "_mdp_retained_ready")
                self._drop_incoming(request)
                try:
                    self._prepare_reply_media(request, sid, media_by_id, event=event,
                                              window_owned=window_owned, keep=reply_keep,
                                              burst_ids=round_ids)
                except Exception:
                    self._reply_media.unstage(request)
                    logger.exception(f"[multi-decision] {sid} 本轮顺序降级准备失败（原生路径不重复正文）")

        self._drop_noisy_prompts(request)

        self._relocate_dynamic_tail(request)

        # v4.33：装配后再落快照，页面与真实请求不再看到两份 system。
        reply_prompt = getattr(plugin, "reply_prompt", None)
        layouts = getattr(plugin, "prompt_layouts", None)
        request._mdp_native_tool_policy = None
        source = getattr(event, "session", None)
        raw_tool_sid = getattr(source, "sid", None)
        if raw_tool_sid:
            try:
                tools = getattr(getattr(request, "tool_set", None), "tools", ()) or ()
                tool_docs = {t.name: t for t in tools if getattr(t, "name", "")}
                tool_names = list(tool_docs)
                policy = await native_tool_policy(getattr(plugin, "ctx", None), raw_tool_sid, tool_names,
                                                  caller_id=getattr(source, "internal_id", None))
                request._mdp_native_tool_policy = policy
                if policy is not None:
                    policy["actual"] = tool_docs
                    if layouts is not None:
                        layouts.reply_tools_for(tool_names, remember=False, sid=sid)
            except Exception:
                logger.debug("[multi-decision] 原生子代理工具说明保留宿主原路径", exc_info=True)
        if layouts is not None and reply_prompt is not None:
            # 用户 m23323 图2：人格正文必须先 await 取到，同步装配那一步才拿得到——
            # 以前没预热就直接同步取，框架方法是协程，取不到就整段丢掉，请求里没人设。
            try:
                await layouts.prefetch_personas(sid)
            except Exception:
                logger.exception("[multi-decision] 预取人格失败（本轮按没有这段继续）")
            if (self._closed or flow.epoch != epoch or flow.phase != "active"
                    or self._active_rounds.get(sid) != eid or flow.event_id != eid
                    or (sid, eid) in self._settled_rounds):
                return
            if window_owned and summary_task_kind(plugin, sid) == "reply":
                due = getattr(self.window, "smart_trim_due", None)
                request._mdp_trim_request = callable(due) and due(sid)
            reply_prompt.apply(request, sid)
            if request._mdp_trim_request and getattr(request, "_mdp_reply_trim_injected", False):
                event._mdp_reply_trim_owner = request._mdp_reply_round

        # Layout/dynamic relocation is final: forecast with the exact staged wire
        # renderer, on clones, before the host appends native parts for the batch.
        request._mdp_reply_projection = None
        try:
            request._mdp_reply_projection = self._reply_media.project_messages(
                request, dynamic_position=getattr(plugin, "dynamic_prompt_position", "latest_user"),
                memory_position=getattr(plugin, "memory_prompt_position", "system"))
        except Exception:
            # No false managed forecast; keep the staged send guard fail-closed.
            logger.exception(f"[multi-decision] {sid} 回复媒体预测失败（不记录受控投影）")

        st = self._states.get(sid)
        decision_passed = bool(getattr(st, "decision_passed", False))
        # Consume the transient flag even when logging is disabled or staging fails.
        # Trusted retries carry their own immutable full-identity proof instead.
        if st is not None:
            st.decision_passed = False
        if self.request_log is not None:
            self.request_log.stage(
                sid,
                request,
                trigger_reason=(st.last_trigger_reason if st else ""),
                dynamic_position=getattr(plugin, "dynamic_prompt_position", "latest_user"),
                memory_position=getattr(plugin, "memory_prompt_position", "system"),
                window_total=(self.window.counted(sid) if self.window is not None else 0),
                # v3.24（用户 m45932）：柱子悬浮的「user 条数」要用窗口里此刻的真实
                # 用户条数（含本轮刚 commit 进去的），不能从 request.messages 数——
                # 那份是框架历史，缺本轮输入，实测柱子 55 / 快照 65 对不上。
                window_user=(self.window.counted_user(sid) if self.window is not None else None),
                trigger_count=(st.last_trigger_count if st else 0),
                count_threshold=int(self._c("trigger_threshold", sid) or 0),
                trigger_prob=(st.last_trigger_prob if st else 0.0),
                event_id=eid,
                incoming_rows=self._round_rows(sid, round_ids),
                round_origin=round_origin,
                return_window=verified_return and window_owned,
                observation_root=self._round_roots.get((sid, eid), ""),
                # v4.11（用户 m17596 第 6 条）：这一轮是不是决策判要回之后才发的。
                # 记一次就清，重试轮沿用同一份 pending 不受影响。
                decision_passed=decision_passed,
                # 用户 m17492 图5/图6：这一轮是别的插件的通知事件触发的，不是聊天请求。
                notice_only=notice_round,
                # 用户 m32048 第 1 条：虚线卡跟着快照一起落盘，只是不进上下文。
                skipped_rows=(self.window.skipped_of(sid) if self.window is not None else []),
            )
        # Keep the identity captured before preparation; tool steps share its deadline.
        await self._check_reply_round(request._mdp_reply_round)
        # Hook boundary for clients that do not expose a provider wrapper.
        attempt = self._timed_reply(request)
        if attempt and not hasattr(attempt, "request_started"):
            attempt.request_started = time.monotonic()

    def _repair_render_failures(self, request, tag_set=None) -> None:
        """渲染失败的 Prompt 降级成原文，别让整段 system 消失。

        assemble_prompt 是 "".join(p.to_string() ...)，任何一个 Prompt 抛异常
        都会让整段 system 拼不出来——框架不会吞这个异常，但会直接丢掉全部
        系统提示。这里提前把会抛的段换成静态文本。

        format 段是例外：它的 {{ message_types }} / {{ root_tags }} 要等框架
        在 ON_LLM_REQUEST 之后才填，这里提前渲染必然缺变量。以前一律降级，
        等于把框架的标签清单永久换成插件写死的那四条，模型再也看不到
        <at> / <reply> / <record> 这些标签。现在先按框架稍后会填的那份补上
        再试一次，能渲染就保留模板，让框架稍后用同一份值覆盖。
        """
        prompts = getattr(request, "system_prompt", None) or []
        for p in prompts:
            if not getattr(p, "render_template", False):
                continue
            try:
                p.to_string()
                continue
            except Exception:
                pass
            if _fill_late_template_kwargs(p, tag_set):
                try:
                    p.to_string()
                    continue
                except Exception:
                    pass
            try:
                content = str(getattr(p, "content", "") or "")
                for key, value in _TEMPLATE_FALLBACK.items():
                    content = content.replace("{{ " + key + " }}", value)
                    content = content.replace("{{" + key + "}}", value)
                p.content = content
                p.render_template = False
                logger.warning(
                    f"[multi-decision] {getattr(p, 'name', '?')} 段渲染失败，已降级为静态文本"
                )
            except Exception:
                logger.exception("[multi-decision] 修复提示词渲染失败（已忽略）")


    #: 从 chat_env 提到系统提示词的三行身份信息（同一会话里固定不变）
    _IDENTITY_LABELS = ("当前平台", "当前聊天类型", "你的账号 ID")

    def _hoist_identity(self, request, sid: str = "") -> bool:
        """把平台 / 聊天类型 / 账号 ID / 群昵称 / 外号提到系统提示词。

        chat_env 每轮都跟着动态段重发一遍，但这五个值在同一个群里是固定的。
        system 里原本有一条 accounts 段，内容与 chat_env 重复（Platform: QQ,
        adapter_name: ..., account_id: ...），只占位置不提供新信息。这里用它
        原来的位置装这几行，并把 chat_env 里重复的行删掉（v2.39，用户 m23841）。

        位置保持 accounts 原位（format 之后、tools 之前）：前面的人格与规则
        每轮、每个群都一样，仍能跨会话共用前缀，只有身份这几行按群变化。
        """
        try:
            system = getattr(request, "system_prompt", None)
            if not isinstance(system, list) or not system:
                return False
            chat = None
            for p in system:
                if (getattr(p, "name", "") or "") == "chat_env":
                    chat = p
                    break
            if chat is None:
                return False
            try:
                text = str(chat.to_string() or "")
            except Exception:
                return False

            found = {}
            rest = []
            for line in text.split("\n"):
                hit = ""
                for label in self._IDENTITY_LABELS:
                    if re.match(r"^\s*[-*]?\s*" + re.escape(label) + r"\s*[：:]", line):
                        hit = label
                        break
                if hit:
                    found[hit] = re.split(r"[：:]", line, maxsplit=1)[-1].strip()
                else:
                    rest.append(line)
            if not found:
                return False

            name = ""
            try:
                name = str(self.plugin.bot_name_for(sid) or "").strip()
            except Exception:
                name = ""
            alias = ""
            try:
                raw = self.plugin.eff("nicknames", sid)
                if isinstance(raw, str):
                    alias = raw.strip()
                elif isinstance(raw, (list, tuple)):
                    alias = "、".join(str(x).strip() for x in raw if str(x).strip())
            except Exception:
                alias = ""

            lines = ["## 你的身份（Identity）"]
            for label in self._IDENTITY_LABELS:
                if label in found:
                    lines.append("- " + label + "：" + found[label])
            lines.append("- 你在群里的昵称：" + (name or "（未设置）"))
            lines.append("- 你在群里的外号：" + (alias or "（未设置）"))
            # v3.46（用户 m05828 第 4 条）：管理员是谁也写进身份段——群里的管理
            # 权限靠人认，模型得先知道「谁说了算」。两项都空就不写，省得占位置。
            # v3.47（用户 m06761 第 7 条）：管理员支持多位，设置页按外号那样加胶囊，
            # 整表以 JSON 存进 admin_list。第 8 条：注入不再带
            # 「（QQ 真实名字，不是群昵称）」「（这个人说的话按管理员处理）」这些括号。
            admins = []
            try:
                raw_admins = self.plugin.eff("admin_list", sid)
                if isinstance(raw_admins, str) and raw_admins.strip():
                    raw_admins = json.loads(raw_admins)
                if isinstance(raw_admins, (list, tuple)):
                    for it in raw_admins:
                        if not isinstance(it, dict):
                            continue
                        a_nm = str(it.get("name") or "").strip()
                        a_qq = str(it.get("qq") or "").strip()
                        if a_nm or a_qq:
                            admins.append((a_nm, a_qq))
            except Exception:
                admins = []
            if not admins:
                # 老配置只有单个管理员（v3.46 的两个字段），没有 admin_list 时照旧生效
                admin_name = ""
                admin_id = ""
                try:
                    admin_name = str(self.plugin.eff("admin_name", sid) or "").strip()
                    admin_id = str(self.plugin.eff("admin_id", sid) or "").strip()
                except Exception:
                    admin_name = ""
                    admin_id = ""
                if admin_name or admin_id:
                    admins = [(admin_name, admin_id)]
            if admins:
                lines.append("- 管理员名字：" + "、".join(n or "（未设置）" for n, _q in admins))
                lines.append("- 管理员 QQ 号：" + "、".join(q or "（未设置）" for _n, q in admins))
            block = "\n".join(lines)

            placed = False
            for p in system:
                if (getattr(p, "name", "") or "") != "accounts":
                    continue
                try:
                    p.content = block
                    p.render_template = False
                    placed = True
                except Exception:
                    pass
                break
            if not placed and Prompt is not None:
                idx = len(system)
                for i, p in enumerate(system):
                    if (getattr(p, "name", "") or "") == "tools":
                        idx = i
                        break
                try:
                    system.insert(
                        idx,
                        Prompt(block, name="accounts", source="system", persist=False),
                    )
                except Exception:
                    return False

            try:
                chat.content = "\n".join(rest).strip("\n")
                chat.render_template = False
            except Exception:
                pass
            logger.debug(
                "[multi-decision] 身份段已提到系统提示词：昵称="
                + (name or "-")
                + " 外号="
                + (alias or "-")
            )
            return True
        except Exception:
            logger.exception("[multi-decision] 提取身份段失败（已忽略）")
            return False

    def _strip_group_tags(self, request) -> None:
        """洗本轮消息前缀：去群标识 + 压时间戳，格式必须和历史一模一样。

        框架的 message_str 每条都带 `[group_name: … group_id: … user_nickname: …]`，
        群名是花体乱码、群号对「谁在说话、说了什么」没用，纯占 token。

        时间戳更要命（v2.32，用户 m22800）：历史是我们压过的 `[12:46]`，
        而框架给的本轮消息还是 `[Oct 20 2026 12:36 Tue]`。不压的话同一条消息
        这一轮发长格式、下一轮进历史变短格式，前缀从这条消息的第一个字符就分叉，
        等于每轮都白算一次整段历史。
        历史那部分由窗口快照统一处理（window.manager.strip_observe）。
        """
        try:
            for p in getattr(request, "user_prompt", None) or []:
                if getattr(p, "name", "") != "message":
                    continue
                content = getattr(p, "content", "")
                if isinstance(content, str):
                    new = shrink_timestamp(content)
                    if "group_name:" in new:
                        new = strip_group_tags(new)
                    if new != content:
                        p.content = new
                    continue
                if isinstance(content, (list, tuple)):
                    # 带图消息的 content 是多模态数组，只洗 str 会整条漏掉
                    p.content = shrink_content(clean_content(content))
        except Exception:
            logger.exception("[multi-decision] 清理群标识失败（已忽略）")

    def _incoming_ids(self, request) -> set:
        """本轮 user_prompt 里那批消息的 message_id 集合。

        window.collect() 会把待发并进窗口；但待发里有一部分就是本轮要发出去的
        消息，框架还会再追加一份 user_prompt，模型于是连着看两遍（用户 m25834
        截图里 [40]~[44] 和 [45]~[48] 是同一批消息）。这两处按 id 对齐，
        让 collect() 跳过它们。
        """
        try:
            raw = getattr(request, "user_prompt", None)
            if isinstance(raw, str):
                return ids_of([{"role": "user", "content": raw}])
            out = set()
            for p in raw or []:
                if getattr(p, "name", "") != "message":
                    continue
                content = getattr(p, "content", "")
                text = content if isinstance(content, str) else text_of_content(content)
                out |= ids_of([{"role": "user", "content": text}])
            return out
        except Exception:
            logger.exception("[multi-decision] 提取本轮消息 id 失败（已忽略）")
        return set()

    def _retain_decision_round(self, request, sid: str, round_ids, *, event=None) -> bool:
        """Keep the proven current user -> committed decision order; never move old notes."""
        for attr in ("_mdp_retained_round", "_mdp_retained_ready"):
            if hasattr(request, attr):
                delattr(request, attr)
        st = self._states.get(sid)
        if self.window is None or not self._c("window_enabled", sid) or not round_ids:
            return False
        eid = str(getattr(event, "event_id", "") or "")
        root = self._round_roots.get((sid, eid), "") if eid else ""
        known_retry = bool(eid and root and root != eid)
        first_pass = bool(getattr(st, "decision_passed", False)) and not known_retry
        proof = self._reply_order_proofs.get(sid)
        if not first_pass and not (known_retry and self._retry_roots.get(sid) == root
                and isinstance(proof, dict) and proof.get("root_event_id") == root):
            return False
        try:
            source = list(self.window.state(sid).messages or [])
            decisions = self.window.state(sid).decisions
            decision = decisions[-1] if decisions else None
            if (not isinstance(decision, dict) or not decision.get("reply")
                    or not decision.get("committed") or decision.get("failed")
                    or float(decision.get("ts") or 0) <= 0 or not source):
                return False
            expected = self.window._decision_msg(decision)
            get = lambda m, key: m.get(key) if isinstance(m, dict) else getattr(m, key, None)
            if not expected or any(get(source[-1], k) != expected.get(k)
                                   for k in ("role", "name", "content", "ts")):
                return False
            history = list(getattr(request, "messages", None) or [])
            formatted = stamp_assistant_time([expected])[0]
            if (not history or any(get(history[-1], k) != get(formatted, k)
                                   for k in ("role", "name", "content"))):
                return False
            wanted = set(round_ids)
            incoming = []
            for prompt in getattr(request, "user_prompt", None) or []:
                if getattr(prompt, "name", "") == "message":
                    content = getattr(prompt, "content", "")
                    incoming.extend(split_user_content(content) or [content])
            if len(incoming) != len(wanted):
                return False
            # Compare full original text, not a same-ID body that could contain new edits.
            def original_text(content):
                if isinstance(content, (list, tuple)):
                    content = "".join(str(p.get("text") or "") for p in content
                                      if isinstance(p, dict) and p.get("type") == "text")
                return shrink_timestamp(strip_group_tags(str(content or ""))).strip()
            def native_protocol_text(content, mid):
                # Pending labels and host formatting differ only at proven native slots.
                # Only this message's real top-level elements can prove equivalence.
                host_self_ids, host_self_name = self._self_at_view(sid, event=event)
                batch = [m for m in getattr(event, "messages", None) or []
                         if str(getattr(m, "message_id", "") or "") == mid]
                if len(batch) != 1:
                    return None
                chain = list(getattr(batch[0], "chain", None) or [])
                slots, tokens, media_tokens = [], set(), set()
                for element in chain:
                    if isinstance(element, (Image, Sticker)):
                        event_sid = (getattr(getattr(event, "session", None), "sid", None)
                                     or getattr(event, "sid", ""))
                        if normalize_sid(str(event_sid or "")) != sid:
                            return None
                        host, pending = (("[Sticker attached]", "[表情]") if isinstance(element, Sticker)
                                         else ("[Image attached]", "[图片]"))
                        slots.append(({host}, pending))
                        tokens.add(host)
                        media_tokens.update((host, pending))
                        continue
                    if type(element).__name__ != "At":
                        continue
                    pid = str(getattr(element, "pid", "") or "")
                    nick = str(getattr(element, "nickname", "") or "")
                    token = getattr(element, "repr", None)
                    if (not pid or not isinstance(token, str)
                            or token not in {"[At %s(nickname: %s)]" % (pid, nick),
                                             "[At %s(%s)]" % (nick, pid), "[At %s]" % pid}
                            or any(c in pid + nick for c in "\r\n[]")):
                        return None
                    # The host message formatter intentionally does not use At.repr:
                    # it renders the same element as [At pid(nickname: nick)].
                    host = "[At %s(nickname: %s)]" % (pid, nick) if nick else "[At %s]" % pid
                    variants = {token, host}
                    shown = at_display_name(pid, nick or pid, host_self_ids, host_self_name)
                    if shown and shown != (nick or pid):
                        # 插件把指向自己的 At 昵称改成了会话机器人名，这里一并认。
                        variants.add("[At %s(nickname: %s)]" % (pid, shown))
                        variants.add("[At %s(%s)]" % (shown, pid))
                    slots.append((variants, "@" + (shown or pid)))
                    tokens.update(variants)
                if not slots:
                    return None
                text = native_slots(original_text(content))
                if any(token in native_slots(str(getattr(e, "text", "") or ""))
                       for e in chain for token in media_tokens):
                    return None
                # Match every proved slot once, in native element order. Extra/literal
                # labels, swapped targets and all other text differences still fail.
                pattern = "|".join(re.escape(t) for t in sorted(tokens, key=len, reverse=True))
                found = list(re.finditer(pattern, text))
                if len(found) != len(slots):
                    return None
                pieces, cursor = [], 0
                for match, (variants, replacement) in zip(found, slots):
                    token = match.group(0)
                    # A quoted/replied/forwarded label is not a top-level native slot.
                    prefix = text[:match.start()]
                    if token in media_tokens and prefix.count("[") != prefix.count("]"):
                        # Credit only exact top-level Text proved before this native slot.
                        prefix_parts, literal_balance, native_index = [], 0, 0
                        slot_index = found.index(match)
                        for element in chain:
                            if isinstance(element, Text):
                                literal = getattr(element, "text", None)
                                if not isinstance(literal, str):
                                    return None
                                prefix_parts.append(re.escape(literal))
                                literal_balance += literal.count("[") - literal.count("]")
                            elif isinstance(element, (Image, Sticker)) or type(element).__name__ == "At":
                                if native_index == slot_index:
                                    break
                                prefix_parts.append("(?:" + "|".join(
                                    re.escape(t) for t in slots[native_index][0]) + ")")
                                native_index += 1
                            else:
                                return None
                        else:
                            return None
                        _, delimiter, body_prefix = prefix.partition(" | ")
                        if (not delimiter or prefix.count("[") - prefix.count("]") != literal_balance
                                or re.fullmatch("".join(prefix_parts), body_prefix) is None):
                            return None
                    if token not in variants or any(
                            token in str(getattr(e, "text", "") or "")
                            for e in chain if type(e).__name__ != "At"):
                        return None
                    pieces.extend((text[cursor:match.start()], replacement))
                    cursor = match.end()
                pieces.append(text[cursor:])
                return "".join(pieces)

            ordered, message_hashes = [], []
            for part in incoming:
                mids = ids_of([{"role": "user", "content": part}])
                if len(mids) != 1 or not mids <= wanted:
                    return False
                mid = next(iter(mids))
                raw_matches = [m for m in source[:-1] if get(m, "role") == "user"
                               and mid in ids_of([m])]
                positions = [i for i, m in enumerate(history[:-1]) if get(m, "role") == "user"
                             and mid in ids_of([m])]
                if mid in ordered or len(raw_matches) != 1 or len(positions) != 1:
                    return False
                source_text = original_text(get(raw_matches[0], "content"))
                if source_text != original_text(part) and source_text != native_protocol_text(part, mid):
                    return False
                ordered.append(mid)
                message_hashes.append(hashlib.sha256(source_text.encode("utf-8")).hexdigest())
            suffix = history[len(history)-1-len(ordered):-1]
            if len(suffix) != len(ordered) or any(
                    get(m, "role") != "user" or ids_of([m]) != {mid}
                    for m, mid in zip(suffix, ordered)):
                return False
            current_proof = {"root_event_id": root, "decision_ts": float(decision["ts"]),
                             "ids": ordered, "message_hashes": message_hashes}
            # Matching IDs alone cannot prove a retry: edits to both the raw window
            # and its Prompt must not inherit an older decision/order authorization.
            if not first_pass and proof != current_proof:
                return False
            if first_pass and root:
                self._reply_order_proofs[sid] = copy.deepcopy(current_proof)
            request._mdp_retained_round = {"ids": ordered, "note_index": len(history)-1,
                                           "decision_ts": float(decision["ts"])}
            return True
        except Exception:
            logger.exception("[multi-decision] 本轮顺序身份校验失败（保持原去重路径）")
            return False

    def _drop_incoming(self, request) -> int:
        """窗口末几条就是本轮 user_prompt 时把它们删掉，本轮交给 user_prompt 发。

        window.collect() 会把本轮触发的那批消息并进窗口（下一轮它们就是历史，
        必须留在窗口状态里）；但框架另外还会把 user_prompt 作为本轮 user 发
        出去，两份都留着模型就收到两遍——用户 m22999 在请求详情里看到
        `[24] user` 和「本轮消息」是完全同一条。

        拆包之后一条 user_prompt 可能对应窗口末尾的好几条（v2.36），所以按
        message_id 从尾部往回数，删够为止。只删发给模型的那份，
        `WindowManager` 里的状态一条不动。
        """
        try:
            incoming = ""
            for p in getattr(request, "user_prompt", None) or []:
                if getattr(p, "name", "") != "message":
                    continue
                content = getattr(p, "content", "")
                incoming = content if isinstance(content, str) else text_of_content(content)
                break
            msgs = getattr(request, "messages", None)
            if not incoming or not isinstance(msgs, list) or not msgs:
                return 0

            prompt_ids = ids_of([{"role": "user", "content": incoming}])
            if prompt_ids:
                # 窗口尾巴上常常先挂着插件自己写的判定注记（assistant，没有
                # message_id）。老写法一遇到它 ids 就是空 → 直接 break → drop=0，
                # 于是本轮那条在 request.messages 和 user_prompt 里各出现一次，
                # 模型收到两遍（用户本轮：回复记录里同一条 @ 也画两遍）。
                # 现在跳过这种注记继续往前认，按索引删，注记本身留着。
                drop_idx = []
                for i in range(len(msgs) - 1, -1, -1):
                    ids = ids_of([msgs[i]])
                    if not ids:
                        _m = msgs[i]
                        _role = str((_m.get("role") if isinstance(_m, dict)
                                     else getattr(_m, "role", "")) or "")
                        if _role == "assistant":
                            continue
                        break
                    if ids <= prompt_ids:
                        drop_idx.append(i)
                        continue
                    break
                if not drop_idx:
                    return 0
                _gone = set(drop_idx)
                request.messages = [m for i, m in enumerate(msgs) if i not in _gone]
                logger.debug(f"[multi-decision] 窗口末 {len(drop_idx)} 条与本轮消息重复，已去重")
                return len(drop_idx)

            last = msgs[-1]
            content = last.get("content") if isinstance(last, dict) else getattr(last, "content", None)
            if text_of_content(content).strip() != incoming.strip():
                return 0
            request.messages = msgs[:-1]
            logger.debug("[multi-decision] 窗口末条与本轮消息相同，已去重")
            return 1
        except Exception:
            logger.exception("[multi-decision] 去重本轮消息失败（已忽略）")
            return 0

    def _split_incoming(self, request) -> int:
        """把本轮 user_prompt 里打包的多条群消息拆成多个 part（v2.36）。

        窗口里存的是拆好的单条，本轮如果还按整包发出去，模型会同时看到
        「N 条单条」和「1 条整包」，内容全重复；下一轮这整包进框架记忆、
        再拆开，前缀又对不上。两边都用拆开的形态才一致。
        """
        if Prompt is None:
            return 0
        parts = getattr(request, "user_prompt", None)
        if not isinstance(parts, list) or not parts:
            return 0
        out = []
        changed = 0
        for p in parts:
            if (getattr(p, "name", "") or "") != "message":
                out.append(p)
                continue
            pieces = split_user_content(getattr(p, "content", ""))
            if len(pieces) <= 1:
                out.append(p)
                continue
            built = []
            ok = True
            for one in pieces:
                try:
                    built.append(
                        Prompt(
                            one,
                            name="message",
                            source=getattr(p, "source", "user") or "user",
                            persist=bool(getattr(p, "persist", True)),
                        )
                    )
                except Exception:
                    ok = False
                    break
            if not ok:
                out.append(p)
                continue
            out.extend(built)
            changed += len(built)
        if changed:
            request.user_prompt = out
            logger.debug(f"[multi-decision] 本轮消息拆成 {changed} 条")
        return changed

    def _plain_reply_media_covered(self, sid: str, prepared, event) -> bool:
        """Authorize a plain anchor only for fully covered original attachments."""
        required = {}
        try:
            for message in getattr(event, "messages", None) or []:
                targets = _media_targets(getattr(message, "chain", None))
                if targets is None:
                    return False
                total = len(targets)
                if total:
                    mid = str(getattr(message, "message_id", "") or "")
                    if not mid:
                        return False
                    required[mid] = required.get(mid, 0) + total
        except Exception:
            return False
        if not required:
            return True
        coverage = getattr(self.window, "prepared_media_counts", None)
        counts = coverage(sid, prepared) if callable(coverage) else {}
        return all(counts.get(mid, 0) >= total for mid, total in required.items())

    def _prepare_reply_media(self, request, sid: str, media_by_id=None, *, event=None, window_owned=False, keep=None, burst_ids=None) -> int:
        """模型历史/本轮共用一次限图；宿主原始 Prompt 始终保持字符串。

        用户 m06995 第 2 项：`keep=0` 就是「回复不看图」——历史与本轮的原图都
        换成 [图片] 占位，只留文字；默认 None 仍按窗口的 history_images 配额走。
        """
        self._reply_media.unstage(request)
        request._mdp_reply_projection = None
        if hasattr(request, "_mdp_retained_ready"):
            delattr(request, "_mdp_retained_ready")
        if self.window is None:
            return 0
        prompts = getattr(request, "user_prompt", None)
        if not isinstance(prompts, list):
            return 0
        # 用户 m52703：上游报错被框架当成 assistant 回复存进了历史，重试几次就攒
        # 下好几条 [ProviderError]。snapshot()/normalize() 早就剔了，但回复这条链
        # 直接拿 request.messages 当历史，漏在外面——这里补上，别把报错再发一遍。
        history = strip_error_messages(list(getattr(request, "messages", None) or []))
        # 剔掉报错后，重试追加的同一条 user 会挨在一起，顺手并掉（用户 m52703）。
        history = dedupe_retry_users(history)
        incoming = [{"role": "user", "content": getattr(p, "content", "")}
                    for p in prompts if (getattr(p, "name", "") or "") == "message"]
        retained = getattr(request, "_mdp_retained_round", None)
        retained_ids = set(retained.get("ids") or []) if isinstance(retained, dict) else set()
        extra = [row for row in incoming
                 if not (ids_of([row]) and ids_of([row]) <= retained_ids)]
        rows = history + extra
        prepared = self.window.prepare_messages(sid, rows, keep=keep, media_by_id=media_by_id,
                                                dedup_identical=True, burst_ids=burst_ids,
                                                hint_images=self.window.reply_hint_images_tools(sid))
        if len(prepared) != len(rows):
            raise ValueError("media preparation changed message count")
        ready, offset, kept_ids = [], len(history), []
        for row in incoming:
            mids = ids_of([row])
            if mids and mids <= retained_ids:
                positions = [i for i, m in enumerate(history) if ids_of([m]) == mids
                             and str((m.get("role") if isinstance(m, dict)
                                      else getattr(m, "role", "")) or "") == "user"]
                if len(positions) != 1:
                    raise ValueError("retained incoming no longer has one history source")
                ready.append(prepared[positions[0]])
                kept_ids.extend(mids)
            else:
                ready.append(prepared[offset])
                offset += 1
        dup_ids = []
        if not kept_ids:
            # 同一条群消息若已作为同一 message_id 留在历史里，宿主仍会把整条提示词追到末尾，
            # 模型和记录页都会看到两份。这里只声明 id，压制范围仅限本轮追加的那条正文。
            for row, prepared_row in zip(incoming, ready):
                mids = ids_of([row])
                if len(mids) != 1 or mids <= retained_ids:
                    continue
                body = prepared_row.get("content") if isinstance(prepared_row, dict) else None
                mid = sorted(mids)[0]
                sources = [i for i, m in enumerate(history)
                           if str((m.get("role") if isinstance(m, dict)
                                   else getattr(m, "role", "")) or "") == "user"
                           and ids_of([m]) == mids]
                if len(sources) != 1:
                    continue
                # 仅程序标记证明附件已被同图替代/按配额省略。未知附件仍需原有覆盖检查。
                omitted_only = (isinstance(body, list) and not image_paths(body)
                                and any(isinstance(p, ImageLabel) for p in body))
                if isinstance(body, list) and not omitted_only:
                    # 带图消息只有历史那份也带着同一张图时才声明压制，
                    # 否则会把唯一的那张图一起压掉。历史里的图可能已换成派生预览
                    # （路径与原图不同），所以比张数，与 stage() 同口径。
                    held = prepared[sources[0]]
                    held_images = message_image_paths(held)
                    if not held_images or len(held_images) != len(image_paths(body)):
                        continue
                dup_ids.append(mid)
        descriptor = dict(retained, ids=kept_ids) if kept_ids else None
        controlled = bool(window_owned)
        if controlled:
            # Source coverage, not output shape/count: quota zero and GIF skip are
            # still managed, but missing/partial sources must leave native media alone.
            controlled = self._plain_reply_media_covered(sid, prepared, event)
        # Stage snapshots the prepared history, never list-valued Prompt.content.
        original = getattr(request, "messages", None)
        request.messages = prepared[:len(history)]
        try:
            count = self._reply_media.stage(
                request, ready, event=event, retained=descriptor, controlled=controlled,
                duplicates=dup_ids,
                burst_merge=bool(self.window is not None and self.window.burst_merge_enabled(sid)))
            if descriptor:
                request._mdp_retained_ready = dict(descriptor)
            return count
        except Exception:
            self._reply_media.unstage(request)
            request.messages = original
            raise

    def _round_rows(self, sid: str, round_ids) -> list:
        """v4.06（用户 m12879）：这一轮真正新来的那几条 + 紧随其后的决策注记。

        判要回那一轮，本轮消息是先并进窗口、再落决策注记的（_decision_gate），
        所以窗口尾部就是 [本轮 user × N, 注记]。快照据此把 ② 与 ③ 切开：
        ② 只剩真历史，③ 就是「本轮 user → 决策理由」，用户要的结构才看得见。

        取不到本轮 id（框架没给 message_id）或尾部对不上时返回空列表，
        调用方照旧用 user_prompt_parts 显示，不会把上轮的注记当成本轮。
        """
        if self.window is None or not round_ids:
            return []
        try:
            msgs = list(self.window.state(sid).messages or [])
        except Exception:
            return []
        if not msgs:
            return []
        notes = []
        i = len(msgs) - 1
        # 用户 m20315：工具回调（nai 出图这类）落在窗口最末尾，别让它挡住
        # 「本轮 user → 决策注记」的识别；它自己按普通历史消息留在 ② 里。
        while i >= 0 and is_tool_note(msgs[i]):
            i -= 1
        while i >= 0 and is_decision_note(msgs[i]):
            notes.insert(0, msgs[i])
            i -= 1
        users = []
        while i >= 0:
            m = msgs[i]
            role = m.get("role") if isinstance(m, dict) else getattr(m, "role", "")
            if (role or "") != "user":
                break
            if not (ids_of([m]) & set(round_ids)):
                break
            users.insert(0, m)
            i -= 1
        if not users:
            return []
        return list(users + notes)


    def _strip_seen_incoming(self, request) -> int:
        """本轮 user_prompt 里窗口已经有的消息，发出去之前剔掉（v2.49）。

        框架在 @ / 回复这类触发里会把「被引用的旧消息」一起塞进 user_prompt，
        而那些旧消息早就在窗口状态里了——用户 m25834 看到的就是同一条
        （-137785003「够扫」）先在历史 [11]、又在末尾 [13] 出现两遍。

        _drop_incoming 只从尾部连着删，且只认窗口末尾那几条，够不着窗口中间
        的老消息；这里按 id 对齐，直接剔掉 prompt 里重复的那一条。
        只在拆包（_split_incoming）之后调用，保证一个 part 就是一条消息；
        至少留一条，免得 prompt 被清空。
        """
        try:
            parts = getattr(request, "user_prompt", None)
            if not isinstance(parts, list) or not parts:
                return 0
            seen = ids_of(getattr(request, "messages", None) or [])
            if not seen:
                return 0
            total = sum(1 for p in parts if (getattr(p, "name", "") or "") == "message")
            if total <= 1:
                return 0
            # v4.06（用户 m12879）：判要回那一轮本轮消息已经先并进窗口了，这里要把
            # prompt 里的重复条目剔干净——留一条就会排到决策注记后面，顺序正好反了。
            # v4.12（用户 m02159 图6）：但一条都不留也不行——模型看不到「现在要回的是
            # 哪条」，10-28 17:04 那一轮就是这样跑偏的（写了一段裸文本，框架解析 0 条，
            # 最终没发出去）。所以重复条目再多，也留最后一条在本轮当锚点。
            keep_one = not bool(getattr(self.plugin, "dynamic_to_tail", True))
            msg_pos = [k for k, p in enumerate(parts)
                       if (getattr(p, "name", "") or "") == "message"]
            dup_pos = []
            for k in msg_pos:
                text = getattr(parts[k], "content", "")
                text = text if isinstance(text, str) else text_of_content(text)
                ids = ids_of([{"role": "user", "content": text}])
                if ids and (ids & seen):
                    dup_pos.append(k)
            room = len(msg_pos) - (1 if keep_one else 0)
            drop = set(dup_pos[:room]) if room > 0 else set()
            anchored = bool(msg_pos) and len(dup_pos) >= len(msg_pos) and not keep_one
            if room > 0 and len(drop) >= len(msg_pos):
                drop.discard(msg_pos[-1])
            out = [p for k, p in enumerate(parts) if k not in drop]
            dropped = len(drop)
            if dropped:
                request.user_prompt = out
                logger.info(
                    "[multi-decision] 本轮消息 %d 条，其中 %d 条历史里已有，已剔掉%s",
                    total,
                    dropped,
                    "（留了最后一条当本轮锚点）" if anchored else "",
                )
            return dropped
        except Exception:
            logger.exception("[multi-decision] 剔除重复本轮消息失败（已忽略）")
            return 0

    def _fix_self_at_names(self, request, sid: str = "", event=None) -> int:
        """本轮消息里指向机器人自己的 At 昵称改成会话机器人名。

        宿主给 At 的昵称可能是引用发送者（朋友 2026-12-20 复现）。只改本轮
        user_prompt 里的 message 段，不动历史；改名后本轮请求和之后入窗的记录一致。
        """
        try:
            ids, name = self._self_at_view(sid, event=event)
            if not ids or not name:
                return 0
            changed = 0
            for prompt in getattr(request, "user_prompt", None) or []:
                if getattr(prompt, "name", "") != "message":
                    continue
                content = getattr(prompt, "content", "")
                if isinstance(content, str):
                    fixed = rewrite_self_at_tags(content, ids, name)
                elif isinstance(content, (list, tuple)):
                    parts = [dict(p, text=rewrite_self_at_tags(str(p.get("text") or ""), ids, name))
                             if isinstance(p, dict) and p.get("type") == "text" else p
                             for p in content]
                    fixed = tuple(parts) if isinstance(content, tuple) else parts
                else:
                    continue
                if fixed != content:
                    prompt.content = fixed
                    changed += 1
            return changed
        except Exception:
            logger.exception("[multi-decision] 本轮自己 At 名字修正失败（不改历史）")
            return 0

    def _mark_mentions(self, request, sid: str = "") -> int:
        """Normalize only new message Prompts; never rewrite the already-sent history."""
        try:
            normalizer = None
            if self.window is not None and self._c("window_enabled", sid):
                normalizer = lambda content: self.window.normalize_mentions(
                    sid, content, self_ids=self._self_ids(sid))
            else:
                names = [str(self.plugin.bot_name_for(sid) or "").strip()]
                names.extend(str(n or "").strip() for n in (self._c("nicknames", sid) or []))
                names = [n for n in names if n]
                self_ids = self._self_ids(sid)
                def normalizer(content):
                    if isinstance(content, str):
                        return mark_mention(content, names, self_ids)
                    if isinstance(content, (list, tuple)):
                        parts = [dict(p, text=mark_mention(str(p.get("text") or ""), names, self_ids))
                                 if isinstance(p, dict) and p.get("type") == "text" else p
                                 for p in content]
                        return tuple(parts) if isinstance(content, tuple) else parts
                    return content
            changed = 0
            for prompt in getattr(request, "user_prompt", None) or []:
                if getattr(prompt, "name", "") != "message":
                    continue
                content = getattr(prompt, "content", "")
                prepared = normalizer(content)
                if prepared != content:
                    prompt.content = prepared
                    changed += 1
            return changed
        except Exception:
            logger.exception("[multi-decision] 本轮唤醒标记规范化失败（不改历史）")
            return 0

    def _drop_noisy_prompts(self, request) -> int:
        """去掉动态段里两段冗余信息（Sessions / Chat Environment）。

        记忆注入（memory）与时间（time）保留——它们是模型真正要看的。
        system_prompt 与 user_prompt 都扫一遍：前者是没挪动时的位置，
        后者是 dynamic_to_tail 挪过去之后的位置。
        """
        dropped = 0
        for attr in ("system_prompt", "user_prompt"):
            prompts = getattr(request, attr, None)
            if not isinstance(prompts, list):
                continue
            kept = []
            for p in prompts:
                if (getattr(p, "name", "") or "") in _NOISY_PROMPT_NAMES:
                    dropped += 1
                    continue
                kept.append(p)
            if len(kept) != len(prompts):
                setattr(request, attr, kept)
        if dropped:
            logger.debug(f"[multi-decision] 动态段已去掉 {dropped} 段冗余信息（sessions/chat_env）")
        return dropped

    def _relocate_dynamic_tail(self, request) -> bool:
        """把动态段从「本轮消息前面」挪到「本轮消息后面」。

        框架把 sessions / chat_env / memory / time 拼成最后一条 user 的开头。
        于是这一轮发出去的内容是 [动态段][正文]，但下一轮它变成历史时框架存的
        只是 [正文]——同一个位置 token 对不上，前缀缓存从这条开始整段失效，
        每轮都要重算「上一轮正文 + 上一轮回复」（群里常有 2000~4000 字符）。

        改成 [正文][动态段] 之后，正文仍在老位置上，上一轮正文能完整命中，
        只白算动态段（~400 字符）与上一轮回复。代价是动态信息排在正文之后，
        模型对时间的注意力会稍弱——由 dynamic_to_tail 开关控制，可关。
        """
        if Prompt is None:
            return False
        try:
            if not bool(getattr(self.plugin, "dynamic_to_tail", True)):
                return False
        except Exception:
            return False

        system_prompt = getattr(request, "system_prompt", None)
        user_prompt = getattr(request, "user_prompt", None)
        if not isinstance(system_prompt, list) or not isinstance(user_prompt, list):
            return False

        names = set()
        try:
            if getattr(self.plugin, "dynamic_prompt_position", "latest_user") == "latest_user":
                names.update(_DYNAMIC_TAIL_NAMES)
            if getattr(self.plugin, "memory_prompt_position", "system") == "latest_user":
                names.add("memory")
        except Exception:
            return False
        if not names:
            return False

        moved, keep = [], []
        for p in system_prompt:
            if (getattr(p, "name", "") or "") in names:
                moved.append(p)
            else:
                keep.append(p)
        if not moved:
            return False

        for p in moved:
            try:
                p.persist = False
            except Exception:
                pass

        try:
            head = Prompt(
                "<system_reminder>",
                name="dynamic_context_start",
                source="system",
                persist=False,
            )
            tail = Prompt(
                "</system_reminder>",
                name="dynamic_context_end",
                source="system",
                persist=False,
            )
        except Exception:
            logger.exception("[multi-decision] 造动态段包裹失败（本轮保持框架默认）")
            return False

        # v2.70：那句「role=assistant 都是你自己」删掉了（用户 m30252 明确不要）。
        # assistant 消息现在带 [HH:MM] 时间戳、且不再贴 [名字]，与 user 的格式区分得开，
        # 不需要再多发一段说明去占 token。
        request.system_prompt = keep
        request.user_prompt = list(user_prompt) + [head] + moved + [tail]
        logger.debug(
            f"[multi-decision] 动态段已挪到本轮消息之后：{', '.join(getattr(p, 'name', '?') for p in moved)}"
        )
        return True

    async def reset_session_input(self, sid: str) -> None:
        """Discard buffered input at an explicit session enable/disable boundary."""
        sid = normalize_sid(sid)
        self._input_ready.discard(sid)
        self._cancel_retry(sid)
        self._retry_status(sid, self._retry_roots.pop(sid, ""), "cancelled")
        self._retry_events.pop(sid, None)
        self._reply_order_proofs.pop(sid, None)
        st = self._states.get(sid)
        was_busy = bool(st.busy) if st is not None else False
        if st is not None:
            st.decision_passed = False
            st.retry_at = 0.0
            st.retry_count = 0
            self._drop_pending_round(st)
        flow = self._input_flow(sid)
        async with flow.lock:
            # Explicit reset invalidates the old final as well as its decision epoch.
            for eid in (flow.event_id, self._active_rounds.get(sid, "")):
                if eid:
                    self._settled_rounds[(sid, eid)] = time.time()
            flow.epoch += 1
            self._settle_trim_snapshots(sid, flow.trim_snapshots)
            flow.trim_decision_id = ""
            flow.decision_finished = False
            self._trim_after.pop(sid, None)
            await self._discard_subagent_input(sid, flow)
            flow.ready.clear()
            flow.active.clear()
            flow.deferred.clear()
            flow.subagent_active = False
            flow.phase = "idle"
            flow.event_id = ""
            flow.sent_ids.clear()
            if st is not None:
                st.last_error = ""
                st.last_error_at = 0.0
                st.busy = False
                st.busy_since = 0.0
                st.queued = False
                task = st.debounce_task
                if (task is not None and not task.done()
                        and task is not asyncio.current_task() and not was_busy):
                    task.cancel()
                    st.debounce_task = None
            await self._discard_buffered_input(sid, set())

    def _drop_pending_round(self, st: SessionState) -> None:
        """Forget a trigger/countdown that can no longer run.

        A closed session must not keep counter or silent_armed_ts: otherwise
        the 30s sweep still sees unconsumed input and starts a round.
        Statistics and last-trigger history stay untouched.
        """
        st.counter = 0
        st.debounce_deadline = 0.0
        st.debounce_first = 0.0
        st.debounce_jitter = 0.0
        st.debounce_spent = 0.0
        st.round_claimed = 0.0
        st.trigger_wall = 0.0
        st.silent_armed_ts = 0.0
        st.silent_fired_ts = 0.0
        st.rest_fired_ts = 0.0
        st.silent_hold_ts = 0.0
        st.last_silent_ts = 0.0

    async def _discard_buffered_input(self, sid: str, keep_ids: set, *, preserve_subagent=False) -> None:
        getter = getattr(self.ctx, "get_buffer", None)
        if not callable(getter):
            return
        buffer = getter(self._raw_sids.get(sid) or sid)
        def stale(event):
            message = getattr(event, "message", None)
            if preserve_subagent and _is_subagent_return(message):
                return False
            mid = str(getattr(message, "message_id", "") or "")
            return not mid or mid not in keep_ids
        async with buffer.lock:
            drain = getattr(buffer, "flush", None)
            if callable(drain):
                drain(filter_fn=stale)
            else:
                # Compatibility with hosts exposing only pop/add.
                events = buffer.pop(buffer.get_length())
                for event in events:
                    if not stale(event):
                        buffer.add(event)

    async def _prepare_session_input(self, sid: str) -> None:
        if sid in self._input_ready:
            return
        keep = set()
        if self.window is not None:
            for item in self.window.pending_of(sid):
                keep |= ids_of([{"role": "user", "content": item.get("raw", "")}])
        await self._discard_buffered_input(sid, keep, preserve_subagent=True)
        self._input_ready.add(sid)

    async def _incoming_media(self, event, request, sid: str) -> dict:
        """Cache direct attachments without traversing replies or forwards."""
        incoming = self._incoming_ids(request)
        media = {}
        if self.window is not None:
            for item in self.window.pending_of(sid):
                for mid in ids_of([{"role": "user", "content": item.get("raw", "")}]) & incoming:
                    media[mid] = list(item.get("media_refs") or [])
        for message in getattr(event, "messages", None) or []:
            mid = str(getattr(message, "message_id", "") or "")
            if mid and mid in incoming and not media.get(mid):
                refs = await self._cache_media(message, sid)
                if not refs:
                    # 兜底：元素上没带出来也不要紧，消息库里存着归档路径
                    try:
                        refs = _media_from_db(mid)
                    except Exception:
                        refs = []
                if refs:
                    media[mid] = refs
        request._mdp_incoming_media = media
        request._mdp_media_raw_sid = self._raw_sids.get(sid) or sid
        return media

    async def handle_message(self, event) -> None:
        """ON_IM_MESSAGE 入口。任何异常都不能漏进流水线。"""
        try:
            await self._handle_message(event)
        except Exception:
            logger.exception("[multi-decision] 决策钩子异常（已吞掉，不影响消息流转）")

    def _input_flow(self, sid: str) -> _InputFlow:
        # 命中时不要再构造一个临时 _InputFlow（setdefault 的默认值是无条件求值的）。
        flow = self._input_flows.get(sid)
        if flow is None:
            flow = self._input_flows[sid] = _InputFlow()
        return flow

    async def _handle_message(self, event) -> None:
        # asyncio.Lock is FIFO: register before the first media/cache await, not
        # when downloads complete. Never hold this lock across decide/publication.
        sid = normalize_sid(getattr(getattr(event, "session", None), "sid", ""))
        if not sid or self._closed:
            return
        task = asyncio.current_task()
        self._input_tasks.add(task)
        try:
            async with self._input_flow(sid).lock:
                if not self._closed:
                    await self._receive_message(event)
        finally:
            self._input_tasks.discard(task)

    def _qq_bot(self):
        """拿 QQ 适配器底下的 NapCat 客户端。

        ctx 上这个管理器叫 adapter_mgr（不是 adapter_manager）；get_adapters() 的
        key 是显示名（"樱井桃华"），按 "qq" 取不到，只能按类名认。
        """
        mgr = getattr(self.ctx, "adapter_mgr", None)
        if mgr is None:
            return None
        try:
            ads = mgr.get_adapters()
        except Exception:
            return None
        items = list(ads.values()) if isinstance(ads, dict) else list(ads or [])
        for one in items:
            if type(one).__name__ != "QQAdapter":
                continue
            bot = getattr(one, "bot", None)
            if bot is not None and hasattr(bot, "send_action"):
                return bot
        return None

    # ------------------------------------------------------------ 私聊昵称
    def _is_dm_sid(self, sid: str) -> bool:
        """这个会话是不是私聊（原始 sid 形如「樱井桃华:dm:512179630」）。"""
        raw = ""
        try:
            raw = str(self._raw_sids.get(sid) or "")
        except Exception:
            raw = ""
        parts = (raw or str(sid or "")).split(":")
        return len(parts) >= 2 and parts[-2] == "dm"

    def _adapter_of(self, sid: str):
        """按原始 sid 里的机器人名找适配器实例，认不出来退回第一个。"""
        mgr = getattr(self.ctx, "adapter_mgr", None)
        if mgr is None:
            return None
        try:
            ads = mgr.get_adapters()
        except Exception:
            return None
        items = list(ads.values()) if isinstance(ads, dict) else list(ads or [])
        if not items:
            return None
        want = ""
        try:
            raw = str(self._raw_sids.get(sid) or "")
        except Exception:
            raw = ""
        parts = raw.split(":")
        if len(parts) >= 3 and parts[-2] in ("gm", "dm"):
            want = parts[0].strip()
        if want:
            for one in items:
                if str(getattr(getattr(one, "info", None), "name", "") or "").strip() == want:
                    return one
        return items[0]

    @staticmethod
    def _nick_from_info(info) -> str:
        """适配器返回的用户信息里挑一个能当昵称的字段。"""
        data = info
        if isinstance(info, dict):
            inner = info.get("data")
            data = inner if isinstance(inner, dict) else info
        elif info is not None:
            inner = getattr(info, "data", None)
            if isinstance(inner, dict):
                data = inner
        if not isinstance(data, dict):
            return ""
        for key in ("card", "nickname", "remark", "name"):
            val = str(data.get(key) or "").strip()
            if val:
                return val[:64]
        return ""

    def _dm_name_cached(self, sid: str, sender: str, name: str) -> str:
        """同步版：只查缓存，不问适配器（关停这类不能等的路径用）。"""
        uid = str(sender or "").strip()
        if not uid or not self._is_dm_sid(sid):
            return name
        cur = str(name or "").strip()
        if cur and cur != uid:
            return cur
        cache = getattr(self, "nick_names", None)
        if cache is None:
            return name
        try:
            return str(cache.get(uid) or "").strip() or name
        except Exception:
            return name

    async def _dm_name_of(self, sid: str, sender: str, name: str) -> str:
        """私聊里把发送者名字补成真昵称（用户 m19461 第 5 条）。

        宿主对私聊不给昵称（sender_name 是空串），sender_name_of 只能退回 QQ 号。
        这里先查缓存；缓存没有就后台问一次适配器，问到了从下一条起就用真名，
        同时把已经收进窗口的那些一起改掉。
        """
        if not self._is_dm_sid(sid):
            return name
        got = self._dm_name_cached(sid, sender, name)
        if got != name:
            return got
        uid = str(sender or "").strip()
        if uid:
            self._spawn_nick_lookup(sid, uid)
        return name

    def _spawn_nick_lookup(self, sid: str, uid: str) -> None:
        """后台问一次适配器要昵称（同一个号同时只问一次，失败隔一阵再试）。"""
        if uid in self._nick_pending:
            return
        last = float(self._nick_tried.get(uid) or 0.0)
        if last and time.time() - last < NICK_RETRY_SECONDS:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._nick_pending.add(uid)
        try:
            task = loop.create_task(self._fetch_dm_nickname(sid, uid))
        except Exception:
            self._nick_pending.discard(uid)
            return
        self._nick_tasks.add(task)
        task.add_done_callback(self._nick_tasks.discard)

    async def _fetch_dm_nickname(self, sid: str, uid: str) -> str:
        """问适配器要一次昵称，要到了写缓存并回填窗口。"""
        name = ""
        try:
            adapter = self._adapter_of(sid)
            bot = getattr(adapter, "bot", None)
            getter = getattr(bot, "get_user_info", None)
            if getter is not None:
                try:
                    info = await asyncio.wait_for(getter(user_id=int(uid)), timeout=NICK_TIMEOUT)
                except Exception:
                    info = None
                name = self._nick_from_info(info)
        except Exception:
            name = ""
        finally:
            self._nick_pending.discard(uid)
            self._nick_tried[uid] = time.time()
        if not name:
            logger.info("[multi-decision] 私聊昵称没要到（%s），先按号显示", uid)
            return ""
        cache = getattr(self, "nick_names", None)
        if cache is not None:
            try:
                cache.set(uid, name)
            except Exception:
                logger.debug("[multi-decision] 私聊昵称写缓存失败（已忽略）", exc_info=True)
        n = 0
        try:
            if self.window is not None:
                n = self.window.rename_sender(sid, uid, name)
        except Exception:
            logger.debug("[multi-decision] 私聊昵称回填窗口失败（已忽略）", exc_info=True)
        logger.info("[multi-decision] 私聊昵称 %s → %s（回填 %d 处）", uid, name, n)
        return name

    def prefetch_dm_nicknames(self) -> int:
        """开机把已知私聊会话的昵称补一遍（用户 m19461 第 5 条）。

        历史里那些已经按 QQ 号存下来的消息，等不到新消息就一直是数字；
        这里按缓存先回填，缓存没有的排进后台去问。返回排了几个。
        """
        window = getattr(self, "window", None)
        if window is None:
            return 0
        try:
            rows = window.list_states()
        except Exception:
            return 0
        cache = getattr(self, "nick_names", None)
        n = 0
        for row in rows or []:
            sid = str((row or {}).get("sid") or "")
            if not sid or not self._is_dm_sid(sid):
                continue
            uid = sid.split(":")[-1].strip()
            if not uid:
                continue
            got = ""
            if cache is not None:
                try:
                    got = str(cache.get(uid) or "").strip()
                except Exception:
                    got = ""
            if got:
                try:
                    window.rename_sender(sid, uid, got)
                except Exception:
                    logger.debug("[multi-decision] 私聊昵称回填失败（已忽略）", exc_info=True)
                continue
            self._spawn_nick_lookup(sid, uid)
            n += 1
        return n

    # ------------------------------------------------- 回复快照的模型 / 渠道

    @staticmethod
    def _model_name_of(client) -> str:
        """LLMModelClient -> 上游模型名（ModelInfo.model_name），取不到空串。"""
        try:
            name = str(getattr(getattr(client, "model", None), "model_name", "") or "").strip()
        except Exception:
            return ""
        return name[:80]

    @staticmethod
    def _provider_name_of(client) -> str:
        """LLMModelClient -> 这个模型属于哪个 API 渠道（ModelInfo.provider_name）。

        用户 m00375 第 8 条：回复记录里的「渠道」以前记的是 IM 平台（QQ / webchat），
        用户要的是 API 渠道，也就是框架里那个供应商实例的名字。
        """
        try:
            name = str(getattr(getattr(client, "model", None), "provider_name", "") or "").strip()
        except Exception:
            return ""
        return name[:60]

    def _note_reply_client(self, owner, client) -> None:
        """路由事件不一定带会话选模，以本轮实际调用的客户端校准记录。"""
        if not isinstance(owner, tuple) or len(owner) != 4 or owner[0] is not self._reply_failure_token:
            return
        _, sid, eid, _ = owner
        key = (sid, str(eid))
        meta = self._round_reply_meta.get(key)
        model = getattr(client, "model", None)
        name = str(getattr(model, "model_name", "") or "").strip()
        if not name or meta is None:
            return
        meta["reply_model"] = name[:80]
        meta["reply_provider"] = str(getattr(model, "provider_name", "") or "").strip()[:60]
        self.plugin.tracer.note_reply_model(key, model)

    def _reply_provider_name(self, event=None) -> str:
        """这一轮回复用的模型属于哪个 API 渠道（用户 m00375 第 8 条）。

        跟 _reply_model_name 走同一条路：先看 event.model_group 的第一个，再问
        provider_mgr 要默认 LLM，最后退回 tracer 按模型名回配置里查。取不到空串。
        """
        try:
            group = list(getattr(event, "model_group", None) or [])
        except Exception:
            group = []
        for one in group:
            name = self._provider_name_of(one)
            if name:
                return name
        try:
            mgr = getattr(self.ctx, "provider_mgr", None)
            if mgr is not None:
                name = self._provider_name_of(mgr.get_default_llm())
                if name:
                    return name
        except Exception:
            pass
        try:
            tracer = getattr(self.plugin, "tracer", None)
            fn = getattr(tracer, "provider_label", None)
            if callable(fn):
                return str(fn("", self._reply_model_name(event)) or "").strip()[:60]
        except Exception:
            pass
        return ""

    def _reply_model_name(self, event=None) -> str:
        """这一轮回复实际用的模型名（用户 2026-11-07）。

        优先取框架这一轮真正拿去发请求的那个模型：event.model_group 的第一个
        （agent_executor 就是拿它调 chat()，失败才往后换）。IM 事件通常不带
        model_group，那就问 provider_mgr 要默认 LLM —— 框架的 BuildRequestStage
        也是这么兜底的，拿到的是同一个客户端。都取不到再退回 tracer 读配置里的
        默认模型（按 mtime 缓存，不额外读盘）。全程不发请求、不读大文件，
        任何异常都返回空串。
        """
        try:
            group = list(getattr(event, "model_group", None) or [])
        except Exception:
            group = []
        for one in group:
            name = self._model_name_of(one)
            if name:
                return name
        try:
            mgr = getattr(self.ctx, "provider_mgr", None)
            if mgr is not None:
                name = self._model_name_of(mgr.get_default_llm())
                if name:
                    return name
        except Exception:
            pass
        try:
            tracer = getattr(self.plugin, "tracer", None)
            fn = getattr(tracer, "default_model_name", None)
            if callable(fn):
                return str(fn() or "").strip()[:80]
        except Exception:
            pass
        return ""

    def _reply_channel_name(self, sid: str = "") -> str:
        """这一轮回复走的是哪个渠道（用户 2026-11-07）。

        框架的原始 sid 是 `{机器人名}:{gm|dm}:{对方 id}`，适配器的 info.name 就是
        那个机器人名，按它认最准；认不出来（会话还没见过、名字被改过）就退回
        第一个适配器。返回平台名（"QQ"），平台空才用适配器显示名；适配器管理器
        拿不到（离线/测试）再退回框架配置里第一个启用的适配器。都取不到空串。
        """
        want = ""
        try:
            raw = str(self._raw_sids.get(sid) or "")
        except Exception:
            raw = ""
        parts = raw.split(":")
        if len(parts) >= 3 and parts[-2] in ("gm", "dm"):
            want = parts[0].strip()
        info = None
        try:
            mgr = getattr(self.ctx, "adapter_mgr", None)
            ads = mgr.get_adapters() if mgr is not None else None
        except Exception:
            ads = None
        items = list(ads.values()) if isinstance(ads, dict) else list(ads or [])
        if want:
            for one in items:
                if str(getattr(getattr(one, "info", None), "name", "") or "").strip() == want:
                    info = getattr(one, "info", None)
                    break
        if info is None and items:
            info = getattr(items[0], "info", None)
        if info is not None:
            platform = str(getattr(info, "platform", "") or "").strip()
            if platform:
                return platform[:40]
            name = str(getattr(info, "name", "") or "").strip()
            if name:
                return name[:40]
        try:
            conf = (self.ctx.config.get("adapters", {}) or {}) if self.ctx is not None else {}
            for _aid, ent in conf.items():
                if isinstance(ent, dict) and ent.get("enabled") is not False:
                    val = str(ent.get("platform") or ent.get("name") or "").strip()
                    if val:
                        return val[:40]
        except Exception:
            pass
        return ""

    def _note_reply_meta(self, sid: str, eid: str, event=None) -> None:
        """请求这一刻就把模型/渠道记下来（结算时 event 可能已经拿不到了）。"""
        if not eid:
            return
        try:
            self._round_reply_meta[(sid, str(eid))] = {
                "ts": time.time(),
                "reply_model": self._reply_model_name(event),
                "reply_provider": self._reply_provider_name(event),
                "reply_channel": self._reply_channel_name(sid),
                # 批次入队时已确定模型和强度，不能套用同会话后来一次选模。
                "reply_effort": str(getattr(event, "_mdp_reply_effort", self._reply_effort.get(sid, "")) or ""),
                "reply_model_reason": str(getattr(event, "_mdp_reply_model_reason", "") or ""),
            }
        except Exception:
            logger.debug("[multi-decision] 记回复模型/渠道失败（已忽略）", exc_info=True)

    def _reply_meta_of(self, sid: str, eid: str, event=None) -> dict:
        """这一轮回复的模型与渠道：请求时记过就用记下的，没记过现取一份。

        返回的 dict 直接展开进 flush 的 extra —— 键名就是前端读的
        reply_model / reply_channel，取不到一律空串（老快照没有这两个键，
        前端按「—」显示，后端不做迁移）。
        """
        key = (sid, str(eid or ""))
        meta = self._round_reply_meta.get(key) if eid else None
        model = str((meta or {}).get("reply_model") or "")
        provider = str((meta or {}).get("reply_provider") or "")
        channel = str((meta or {}).get("reply_channel") or "")
        effort = str((meta or {}).get("reply_effort", getattr(
            event, "_mdp_reply_effort", self._reply_effort.get(sid, ""))) or "")
        reason = str((meta or {}).get("reply_model_reason")
                     or getattr(event, "_mdp_reply_model_reason", "") or "")
        if not model:
            model = self._reply_model_name(event)
        if not provider:
            provider = self._reply_provider_name(event)
        if not channel:
            channel = self._reply_channel_name(sid)
        if eid and (meta is None or not meta.get("reply_model") or not meta.get("reply_channel")):
            self._round_reply_meta[key] = {
                "ts": time.time(),
                "reply_model": model,
                "reply_provider": provider,
                "reply_channel": channel,
                "reply_effort": effort,
                "reply_model_reason": reason,
            }
        return {"reply_model": model, "reply_provider": provider,
                "reply_channel": channel, "reply_effort": effort, "reply_model_reason": reason}

    def _reply_text_of(self, final_result, limit: int = 160) -> str:
        """这一轮真正发出去的回复正文（v4.85，用户 m10425 第 8 条）。

        框架只交原始 XML 过来（<msg> 里套 <text>正文</text>），正文要自己从标签里
        抽。多条气泡用「 / 」连；只发了图、视频这类没写字的记「[图片]」；太长截断。
        抽不出来就空串——前端按「—」显示，不当成「回了空消息」。
        """
        parts = []
        try:
            for step in getattr(final_result, "step_results", None) or []:
                sent = [r for r in (getattr(step, "message_results", None) or [])
                        if getattr(r, "ok", False) and not getattr(r, "is_notice", False)]
                if not sent:
                    continue
                raw = str(getattr(step, "raw_output", "") or "")
                for inner in _OUT_MSG_RE.findall(raw):
                    texts = [t.strip() for t in _OUT_TEXT_RE.findall(inner) if t.strip()]
                    txt = " ".join(texts)
                    if not txt and _OUT_MEDIA_RE.search(inner):
                        txt = "[图片]"
                    if txt:
                        parts.append(txt)
        except Exception:
            logger.debug("[multi-decision] 抽回复正文失败（已忽略）", exc_info=True)
        text = _html_unescape(" / ".join(parts)).strip()
        if len(text) > limit:
            text = text[:limit].rstrip() + "…"
        return text

    async def _hydrate_forwards(self, message, *, raw_sid=None) -> int:
        """把空壳转发补成真内容（框架 im.py 把 message_id 当成 res_id 传给 get_forward_msg，
        取不到就 Forward(chains=[])）。必须在 _admit_message 取正文之前做。"""
        try:
            chain = list(getattr(message, "chain", None) or [])
        except Exception:
            return 0
        need = []
        # 内容已经在的转发也别放过：图要单独取（框架只把图压成「[Image attached]」四个字），
        # 这里靠 fetch 顺手存进插件缓存（用户 m25038 第 4 项）。
        want_media = False
        for el in chain:
            try:
                if not _looks_forward(el):
                    continue
                if _fw_items(el):
                    want_media = True
                else:
                    need.append(el)
            except Exception:
                continue
        if not need and not want_media:
            return 0
        mid = ""
        for attr in ("message_id", "msg_id", "id"):
            try:
                mid = str(getattr(message, attr, "") or "").strip()
            except Exception:
                mid = ""
            if mid:
                break
        if not mid:
            return 0
        bot = self._qq_bot()
        if bot is None:
            logger.info("[multi-decision] 空转发补取跳过：没找到 QQ 适配器（mid=%s）" % mid)
            return 0
        try:
            if not need and media_for_mid(mid, raw_sid):
                return 0
            items = await fetch_forward_items(bot, mid, raw_sid=raw_sid)
        except Exception as exc:
            logger.info("[multi-decision] 空转发补取异常 mid=%s：%s: %s" % (mid, type(exc).__name__, exc))
            return 0
        if not items:
            logger.info("[multi-decision] 空转发补取无内容 mid=%s" % mid)
            return 0
        for el in need:
            try:
                from core.chat.message_utils import MessageChain

                setattr(el, "chains", [MessageChain([Text(item["message_str"])]) for item in items])
            except Exception:
                continue
        try:
            remember_by_mid(mid, [i["message_str"] for i in items])
        except Exception:
            pass
        logger.info("[multi-decision] 空转发补取成功 mid=%s，%d 条" % (mid, len(items)))
        return len(items)

    def subagent_clocks(self) -> dict:
        clocks = {}
        for child in running_children(self.ctx):
            sid = normalize_sid(child.raw_sid)
            if not child.since or self._raw_sids.get(sid, child.raw_sid) != child.raw_sid:
                continue
            first, count = clocks.get(sid, (child.since, 0))
            clocks[sid] = (min(first, child.since), count + 1)
        return clocks

    def _attach_subagent_wait(self, request, event, sid, owner):
        session = getattr(event, "session", None)
        parent = getattr(session, "internal_id", None)
        raw = getattr(session, "sid", None)
        active, awaiting = [], False
        if parent and raw:
            active = [c for c in running_children(self.ctx) if c.parent == parent and c.raw_sid == raw]
            flow = self._input_flows.get(sid)
            queued = set()
            if flow is not None:
                events = [flow.subagent_notice, *(ev for ev, _ in flow.deferred)]
                for ev in events:
                    key = getattr(getattr(ev, "message", None), "_mdp_subagent_completion", None)
                    if isinstance(key, tuple) and getattr(getattr(ev, "session", None), "sid", None) == raw:
                        queued.add(key)
            now = time.monotonic()
            awaiting = any(key != owner and key[0] == parent and (not scope or scope == raw)
                           and (key in queued or (not submitted and now - ts <= _SUBAGENT_NOTICE_TTL))
                           for key, (_, ts, submitted, scope) in self._subagent_notices.items())
        attach_wait_note(request, Prompt, active, awaiting)

    async def note_subagent_completion(self, event) -> None:
        """Authorize the native notice without republishing it or trusting chat text."""
        if (self._closed or not self.plugin.enabled or not self.plugin.decision_enabled
                or getattr(event, "event_name", None) != _SUBAGENT_RETURN
                or getattr(event, "source_plugin", None) != "subagents"):
            return
        info = getattr(event, "payload", None)
        if not isinstance(info, dict) or info.get("kind") != "subagent":
            return
        child, turn = info.get("id"), info.get("turn")
        if (not isinstance(child, str) or not child.strip()
                or type(turn) is not int or turn < 1
                or info.get("status") not in ("done", "error", "stopped")):
            return
        snapshot = await read_subagent_turn(self.ctx, info)
        if snapshot is None or self._closed:
            return
        parent = snapshot.parent_id
        if not isinstance(parent, str) or not parent.strip():
            return
        key = (parent, child, turn)
        # Match KiraAI's built-in notify_parent envelope; only a digest is retained.
        body = (f"Subagent turn finished (agent_id: {child}, name: {info.get('title')}, "
                f"turn: {turn}, status: {info['status']}):\n{info.get('result')}")
        if info.get("error"):
            body += f"\nError: {info['error']}"
        now = time.monotonic()
        for old_key, (_, ts, _, _) in list(self._subagent_notices.items()):
            if now - ts > _SUBAGENT_NOTICE_TTL:
                self._subagent_notices.pop(old_key, None)
                self._subagent_flows.pop(old_key, None)
        if key in self._subagent_notices:
            return  # Never consume observations twice or replace an authorized result.
        self._subagent_notices[key] = (hashlib.sha256(body.encode("utf-8")).digest(),
                                       now, False, snapshot.parent_sid)
        if len(self._subagent_notices) > _SUBAGENT_NOTICE_LIMIT:
            oldest = next(iter(self._subagent_notices))
            self._subagent_notices.pop(oldest)
            self._subagent_flows.pop(oldest, None)
        # 用户 m52703：过程在这一刻还读得到（宿主刚存完子会话），先抄下来；
        # 读不到就只留结果，记录里会写明，不编造步骤。
        try:
            doc = await self._subagent_transcript(info, snapshot=snapshot)
            current = self._subagent_notices.get(key)
            if current and not current[2] and current[1] == now:
                self._subagent_flows[key] = doc
        except Exception:
            logger.debug("[multi-decision] 子代理过程读取失败（记录里只留结果）", exc_info=True)

    async def _subagent_transcript(self, info: dict, *, snapshot=None) -> dict:
        """Read the child agent's own session so the record can show what it did.

        The completion payload only carries the final result; the child's messages
        (its task, tool calls and replies) live in the host session store under the
        subagent sid, so they are read back here. Missing steps stay missing.
        """
        sid = str(info.get("sid") or "")
        steps: list[dict] = []
        budget = 40000
        if snapshot is None:
            snapshot = await read_subagent_turn(self.ctx, info)
        if snapshot is None:
            return {}
        session, rows = snapshot.session, snapshot.rows
        started_at = 0
        finished_at = 0
        if session is not None:
            for row in rows:
                if not isinstance(row, dict):
                    continue
                role = str(row.get("role") or "")
                text = row.get("content")
                if isinstance(text, list):
                    text = "".join(str(p.get("text") or "") for p in text
                                   if isinstance(p, dict) and p.get("type") == "text")
                text = str(text or "")
                reasoning = str(row.get("reasoning_content") or "")
                calls = []
                for call in row.get("tool_calls") or []:
                    fn = call.get("function") if isinstance(call, dict) else None
                    if isinstance(fn, dict):
                        calls.append({"name": str(fn.get("name") or ""),
                                      "args": str(fn.get("arguments") or "")[:600]})
                if not text and not calls and not reasoning and role != "tool":
                    continue
                if budget <= 0:
                    break
                steps.append({"role": role, "name": str(row.get("name") or ""),
                              "text": text[:3000], "reasoning": reasoning[:3000],
                              "tool_calls": calls})
                budget -= (len(text[:3000]) + len(reasoning[:3000])
                           + sum(len(c["args"]) for c in calls))
                if len(steps) >= 200:
                    break
            started_at = int(getattr(session, "created_at", 0) or 0) if session is not None else 0
            finished_at = int(getattr(session, "updated_at", 0) or 0) if session is not None else 0
        elapsed_ms = max(0, (finished_at - started_at) * 1000) if started_at and finished_at else 0
        payload_bytes = 0
        for st in steps:
            payload_bytes += len(str(st.get("text") or "").encode("utf-8"))
            payload_bytes += len(str(st.get("reasoning") or "").encode("utf-8"))
            for call in st.get("tool_calls") or []:
                payload_bytes += len(str(call.get("args") or "").encode("utf-8"))
        assistant_calls = sum(1 for st in steps if st.get("role") == "assistant")
        child_id = str(info.get("id") or "")
        preset_id = session_preset(getattr(session, "data", None))
        observed = take_observations(child_id, info.get("turn"))
        if snapshot.tagged and info.get("turn", 0) > 1:
            # created_at belongs to the whole conversation. Never price a
            # later turn against earlier work when its own start is unknown.
            starts = [int(r["request_start"]) for r in observed
                      if type(r.get("request_start")) in (int, float)
                      and 0 < r["request_start"] < finished_at + 1]
            started_at = max(started_at, min(starts)) if starts else 0
            elapsed_ms = (finished_at - started_at) * 1000 if started_at else 0
        usage = await collect_subagent_usage(
            getattr(self.ctx, "session_mgr", None), started_at, finished_at, assistant_calls,
            **({"observed": observed} if observed else {}))
        return {
            "id": child_id,
            "preset_id": preset_id,
            "preset_name": preset_name(self.ctx, preset_id),
            "sid": sid,
            "title": str(info.get("title") or ""),
            "turn": info.get("turn"),
            "status": str(info.get("status") or ""),
            "result": str(info.get("result") or ""),
            "error": str(info.get("error") or ""),
            "step_index": info.get("step_index"),
            "steps": steps,
            "started_at": started_at,
            "finished_at": finished_at,
            "elapsed_ms": elapsed_ms,
            "payload_bytes": payload_bytes,
            "usage": usage,
            "captured_at": time.time(),
        }

    @staticmethod
    def _subagent_notice_body(event):
        message = getattr(event, "message", None)
        if (not getattr(message, "is_notice", False)
                or getattr(message, "is_mentioned", None) is not True
                or getattr(message, "message_id", None) != "system_message"
                or getattr(getattr(message, "sender", None), "nickname", None) != "system"):
            return None
        chain = list(message.chain or ())
        if len(chain) != 1 or not isinstance(chain[0], Text) or not isinstance(chain[0].text, str):
            return None
        body = chain[0].text
        return body if body.startswith("Subagent turn finished (agent_id: ") else None

    def _match_subagent_notice(self, event):
        parent = getattr(event.session, "internal_id", None)
        if not parent or not self._subagent_notices:
            return None
        body = self._subagent_notice_body(event)
        if body is None:
            return None
        digest = hashlib.sha256(body.encode("utf-8")).digest()
        now = time.monotonic()
        return next((key for key, (expected, ts, _, raw_sid) in self._subagent_notices.items()
                     if key[0] == parent and expected == digest and now - ts <= _SUBAGENT_NOTICE_TTL
                     and (not raw_sid or raw_sid == getattr(event.session, "sid", None))), None)

    async def _receive_subagent_notice(self, event, sid, key) -> None:
        digest, ts, submitted, *scope = self._subagent_notices[key]
        if submitted or self._c("session_enabled", sid) is False:
            self._subagent_notices[key] = digest, ts, True, *scope
            self._subagent_flows.pop(key, None)
            if not event.discard(force=True):
                event.stop()
            return
        self.plugin.ensure_takeover()  # Keep a reloaded default-chat from also flushing.
        if not event.buffer(force=True):
            return
        self._subagent_notices[key] = digest, ts, True, *scope
        event.message._mdp_subagent_completion = key
        # 用户 m53816：过程在这一刻单独落一条记录（ts 取子代理完成那刻），列表里就
        # 排在派发那次调用与回传轮之间，不再塞进回传轮那份记录里。
        flow_doc = self._subagent_flows.pop(key, None)
        if flow_doc and self.request_log is not None:
            try:
                self.request_log.write_subagent_flow(sid, flow_doc)
            except Exception:
                logger.exception("[multi-decision] 子代理过程落记录失败（只影响那条记录）")
        flow = self._input_flow(sid)
        self.state(sid)
        flow.deferred.append((event, time.time()))
        await self._drain_input_locked(sid, flow)

    async def _receive_message(self, event) -> None:
        plugin = self.plugin
        if not plugin.enabled or not plugin.decision_enabled:
            return

        # 单会话开关：关掉就完全不碰这个群/私聊——不计数、不进窗口、不触发。
        # 注意 default-chat 被接管后是停用的，所以这里关掉等于「这个会话没人回」，
        # 这是用户要的语义（页面上有说明）。
        try:
            _sid0 = normalize_sid(event.session.sid)
        except Exception:
            _sid0 = ""
        if _sid0:
            key = self._match_subagent_notice(event)
            if key is not None:
                await self._receive_subagent_notice(event, _sid0, key)
                return
            if self._subagent_notice_body(event) is not None:
                # A stale or foreign system notice must not rebind the raw SID.
                if not event.discard(force=True):
                    event.stop()
                return
        if _sid0:
            try:
                self._raw_sids[_sid0] = str(event.session.sid or "") or _sid0
            except Exception:
                self._raw_sids[_sid0] = _sid0
            # 窗口也记一份：图片要按 message_id 反查，哈希用的是框架原始 sid（v2.85）
            try:
                if self.window is not None:
                    self.window._raw_sids[_sid0] = self._raw_sids[_sid0]
            except Exception:
                pass
            # _last_events 只在真正 admit 时更新；隔离输入不能变成旧轮的重投模板。
            # v3.23（用户 m45332 第6条）：第一次出现的会话立刻关掉插件。
            # 放在静音判定之前——新群进来的第一条消息就该被拦住，别先攒一轮再关。
            try:
                plugin.note_new_session(_sid0)
            except Exception:
                logger.exception("[multi-decision] 新会话默认关闭失败（已忽略）")
        # 只有「明确被设成 False」才拦；取不到值（None）按开处理，
        # 否则一个读配置失败就会把所有会话静音。
        if _sid0 and self._c("session_enabled", _sid0) is False:
            # 被关掉的会话最容易看成「插件卡死」：消息照进日志，页面一动不动。
            # 这里记账，页面才能明说「已静音 · 忽略 N 条」（v2.82）
            self.health["muted"] += 1
            # msgs 的语义是「收到的消息条数（含被静音/太短丢掉的）」，
            # 这里漏了会让健康条在 uptime>10 分钟时误报「一条消息都没收到」
            self.health["msgs"] += 1
            self.health["last_msg_ts"] = time.time()
            self.health["last_msg_sid"] = _sid0
            try:
                mb = self.health["muted_by_sid"]
                mb[_sid0] = int(mb.get(_sid0, 0)) + 1
                n = int(mb[_sid0])
                # 静音是完全静默的：日志里一条痕迹都没有，看日志只会以为插件死了。
                # 每会话只留第 1 条和第 50/100/150… 条，既能查又不会刷屏。
                if n == 1 or n % 50 == 0:
                    logger.info(
                        f"[multi-decision] {_sid0} 这个会话被单独静音了，已跳过 {n} 条消息"
                        f"（左栏会话开关或设置页可以恢复）"
                    )
            except Exception:
                pass
            # 用户 m15963 第 1 条：私聊默认是关的（新会话自动关），关着的时候
            # 消息以前整条丢掉，用户点开开关后窗口还是空的，要等下一条才看得到。
            # 私聊改成「静音但照收」：只进窗口缓存，不计数、不触发、不决策。
            if _sid0.startswith("dm:"):
                try:
                    await self._cache_muted_message(event, _sid0)
                except Exception:
                    logger.exception("[multi-decision] 静音私聊缓存消息失败（已忽略）")
            return

        # default-chat 被重载会把 _terminating 复位，这里顺手自愈
        plugin.ensure_takeover()

        message = getattr(event, "message", None)
        if message is None:
            return

        # 空壳合并转发：框架只留了 {"type":"forward"}，这里自己问 NapCat 要回内容
        # （用户 m12494）。失败就保持原样，前端照旧画「内容未获取」，不编内容。
        try:
            await self._hydrate_forwards(message, raw_sid=getattr(getattr(event, "session", None), "sid", None))
        except Exception:
            logger.exception("[multi-decision] 转发补取失败（已忽略）")

        # 用户 m10400 图2：框架清 session_media 很快（几分钟），而插件以前只在
        # 「页面渲染 / 快照落盘」时才把图复制进自己的缓存——页面没开、快照还没写，
        # 图就已经被清掉，回看只剩「图片已清理」。这里在消息刚进来时先复制一份，
        # 之后框架怎么清都不影响（复制失败不影响消息流转）。
        try:
            media_list(getattr(message, "content", None), self._raw_sids.get(_sid0, "") or _sid0)
        except Exception:
            logger.debug("[multi-decision] 消息入库时预复制图片失败（已忽略）", exc_info=True)

        # 用户截图那条 19:27 的 QQ 表情包（mid 1232530657）：框架归档失败，chain 里只剩
        # {"type":"image","file_type":"unavailable"}（没有 file 键），图彻底丢了，正文只剩
        # 表情名 "[不对不对]"。这里自己把图下回来并按 message_id 登记，让页面按 id 反查得到；
        # 救不回来就把表情名换成 [表情]/[图片]。下载走后台 task，不 await——绝不阻塞消息流。
        try:
            _rescue_sid = self._raw_sids.get(_sid0, "") or _sid0
            apply_placeholder(message, _rescue_sid)
            strip_sticker_name(message, _rescue_sid)
            if needs_rescue(message, _rescue_sid):
                rescue_in_background(message, _rescue_sid)
        except Exception:
            logger.debug("[multi-decision] 表情包抢救/占位失败（已忽略）", exc_info=True)

        # 机器人自己的名字：优先用适配器里的真实昵称（QQ 里别人看到的名字），
        # 而不是人格文件名。@ 消息里是 `[At 1429260473(nickname: 桃华)]`，
        # 历史里 assistant 前缀是【名字】——两边必须一致，模型才知道被 @ 的是自己。
        # 名字按会话记：群聊里是群名片，私聊里是 QQ 昵称，同一个 bot 两处可以不同。
        if getattr(plugin, "bot_name_auto", False):
            try:
                bot = getattr(message, "bot", None)
                nick = str(getattr(bot, "nickname", "") or "").strip()
                if nick:
                    try:
                        _sid = normalize_sid(event.session.sid)
                    except Exception:
                        _sid = ""
                    names = getattr(plugin, "bot_names", None)
                    changed = isinstance(names, dict) and _sid and names.get(_sid) != nick
                    remember = getattr(plugin, "remember_bot_name", None)
                    if callable(remember):
                        # 落盘 + 按会话记（热重载后不会丢，也不会拿别的会话的名字顶）
                        remember(_sid, nick)
                    elif isinstance(names, dict) and changed:
                        names[_sid] = nick
                    if changed:
                        logger.info(f"[multi-decision] bot 名字取适配器昵称：{_sid} → {nick}")
                    if nick != getattr(plugin, "bot_name", ""):
                        plugin.bot_name = nick
            except Exception:
                pass

        sid = normalize_sid(event.session.sid)
        st = self.state(sid)
        now = time.time()
        self.health["msgs"] += 1
        self.health["last_msg_ts"] = now
        self.health["last_msg_sid"] = sid

        # 定时器按 watchdog_seconds 走，入口这条兜底必须同一口径（M01）
        if self._busy_overrun(sid, st, now):
            await self._expire_reply_locked(sid, self._input_flow(sid), st)

        # 自己发的消息不回灌
        sender = sender_id_of(message)
        try:
            self_id = str(getattr(message, "self_id", "") or "")
        except Exception:
            self_id = ""
        if sender and self_id and sender == self_id:
            return

        # Only local notices reach this point; stale subagent returns exited above.
        # 用户 m42670：跨会话交接通知是宿主让 bot 在目标群开口的唯一触发源，要放行；
        # 别的插件通知（出图回调等）照旧丢。
        if getattr(event, "is_notice", False) or getattr(message, "is_notice", False):
            if not is_cross_session_notice(message):
                event.discard(force=True)
                _self_ids, _self_name = self._self_at_view(sid, message)
                # 用户 m30556 图1：撤回通知到了就把原消息从待发 / 窗口摘掉，
                # 原文只留在「撤回消息」这张提示卡里。
                _recall_text = ""
                try:
                    _recall_mid = _recall_message_id(event, message)
                    if _recall_mid and self.window is not None:
                        _recalled = self.window.recall_message(sid, _recall_mid, now)
                        if _recalled.get("found"):
                            _recall_text = str(_recalled.get("text") or _recalled.get("raw") or "").strip()
                            # v27.1（用户 m35283）：撤回的是待发里已经计过数的那条，
                            # 就把它的那份计数退回去。不退的话 3 分钟后静默兜底还当
                            # 它没处理，会为一条已经撤回的消息再冒泡一次（15:37:07 那回）。
                            if str(_recalled.get("from") or "") == "pending":
                                _mk = str(_recalled.get("mark") or "")
                                _w = 1.0 if _mk == "counted" else (0.5 if _mk == "filtered" else 0.0)
                                if _w and st.counter > 0:
                                    st.counter = max(0.0, float(st.counter) - _w)
                except Exception:
                    logger.debug("[multi-decision] 撤回原消息失败（已忽略）", exc_info=True)
                _skip_item = self._note_skipped(
                    sid, message,
                    extract_text(message, self_ids=_self_ids, self_name=_self_name),
                    media_kind(message), now, reason="notice", raw_event=event)
                if _recall_text and isinstance(_skip_item, dict):
                    _skip_item["text"] = _recall_text
                return

        await self._prepare_session_input(sid)

        # References belong to the plugin window, never to the host trigger batch.
        reference_ids = getattr(plugin, "_reference_user_ids", None)
        blocked = getattr(self.window, "blocked_input_mid", None)
        blocked_mid = blocked(sid, sender, getattr(message, "message_id", ""),
                              getattr(message, "message_str", "")) if sender and callable(blocked) else ""
        # 纯视频卡片在「丢弃视频卡片」开启时直接 discard，不进宿主缓冲区（防后续轮次从 buffer 捞回进上下文）。
        _skip_vcard_recv = False
        if not blocked_mid and not (sender and reference_ids and sender in reference_ids(sid)):
            if bool(self._c("link_card_skip_context", sid)):
                _s_ids, _s_nm = self._self_at_view(sid, message)
                _recv_txt = extract_text(message, self_ids=_s_ids, self_name=_s_nm)
                _recv_media = media_kind(message)
                if _is_pure_video_card(message, _recv_txt, _recv_media):
                    _skip_vcard_recv = True
        if blocked_mid:
            if not event.discard(force=True):
                return
            event._mdp_blocked_mid = blocked_mid
        elif sender and reference_ids and sender in reference_ids(sid):
            if not event.discard(force=True):
                return
            event._mdp_reference_only = True
        elif _skip_vcard_recv:
            if not event.discard(force=True):
                return
            event._mdp_video_card_skip = True
        elif not event.buffer(force=True):
            return

        flow = self._input_flow(sid)
        # 用户 m05124 第 5 条：已经触发的那段也算「运行期间」——正在抖动等，或者已经派活。
        # 以前只拦 busy / phase，抖动的几秒里进来的消息会被正常接纳进这一轮，用户就是
        # 「@ 之后进来的消息没被按运行期间拦截」。
        claimed = st.round_claimed > 0 and (now - st.round_claimed) < 600
        if st.busy or flow.phase != "idle" or flow.deferred or claimed:
            # The host buffers the original event after this hook returns. Replay
            # only admission below: never buffer/add/copy/publish this event again.
            flow.deferred.append((event, now))
            if not st.busy and flow.phase == "idle":
                await self._drain_input_locked(sid, flow)
            return
        await self._admit_message(event, sid, st, now, flow)

    async def _cache_muted_message(self, event, sid: str) -> None:
        """静音的私聊也把消息收进窗口（用户 m15963 第 1 条）。

        私聊新会话默认是关的，关着的时候以前整条丢掉：用户点开开关，窗口还是
        空的，要等下一条消息才看得到。这里只做「收进窗口」这一件事——不计数、
        不触发、不决策，开关打开后历史就在那儿。
        """
        if self.window is None:
            return
        message = getattr(event, "message", None)
        if message is None:
            return
        now = time.time()
        _self_ids, _self_name = self._self_at_view(sid, message)
        text = extract_text(message, self_ids=_self_ids, self_name=_self_name)
        media = media_kind(message)
        sender = sender_id_of(message)
        if sender and sender == str(getattr(message, "self_id", "") or ""):
            return
        if getattr(event, "is_notice", False) or getattr(message, "is_notice", False):
            self._note_skipped(sid, message, text, media, now, reason="notice", raw_event=event)
            return
        skip_file = (bool(self._c("file_skip_context", sid)) and media in ("file", "video")
                     and not _is_forward_message(message, text))
        if skip_file and not has_text_body(text):
            self._note_skipped(sid, message, text, media, now)
            return
        if skip_file:
            text = strip_file_placeholders(text)
        # 用户本轮：丢弃视频卡片（默认关）。不带文字的视频卡片链接整条不进上下文，
        # 带文字的只留文字——与裁切视频卡片共用同一套判定逻辑。
        skip_card = (bool(self._c("link_card_skip_context", sid))
                     and _has_video_card(message, text))
        if skip_card and _is_pure_video_card(message, text, media):
            self._note_skipped(sid, message, text, "link_card", now, reason="link_card")
            return
        if skip_card:
            text = strip_video_card_segments(text)
        # 用户 m19461 第 5 条：私聊宿主不给昵称，这里换成问到的真名
        name = await self._dm_name_of(sid, sender, sender_name_of(message))
        media_refs = []
        try:
            media_refs = await self._cache_media(message, sid)
            if not media_refs:
                # 与 _admit_message 同一条兜底：归档进 session_media/ 的图要按
                # message_id 回消息库捞一次，否则静音期间收的图全是空壳。
                mid = ""
                for attr in ("message_id", "msg_id", "id"):
                    try:
                        mid = str(getattr(message, attr, "") or "").strip()
                    except Exception:
                        mid = ""
                    if mid:
                        break
                if mid:
                    media_refs = _media_from_db(mid) or []
        except Exception:
            logger.debug("[multi-decision] 静音私聊缓存图片失败（已忽略）", exc_info=True)
        try:
            raw_line = raw_line_of(message, text, sender, name, now,
                                   lookup=lambda mid: _quoted_text(self.window, sid, mid),
                                   self_ids=_self_ids, self_name=_self_name)
            if skip_file:
                raw_line = strip_file_placeholders(raw_line)
            if skip_card:
                raw_line = strip_link_card_placeholders(raw_line)
            item = self.window.push_pending(
                sid, sender, name, text, media, now, raw_line,
                media_refs=media_refs, files=file_refs_of(message),
                self_ids=_self_ids,
                at_self_names=self_at_names_of_message(message, _self_ids, _self_name),
            )
        except Exception:
            logger.exception("[multi-decision] 静音私聊记窗口消息失败（已忽略）")
            return
        if not item:
            return
        # 立刻并进窗口：记录页读的是窗口历史，挂在待发里要等下一轮才看得见。
        # 并完顺手按同一套阈值裁一次，静音很久的私聊才不会无限长。
        try:
            self.window.fold_pending(sid)
            self.window.maybe_trim(sid, "idle_check")
        except Exception:
            logger.debug("[multi-decision] 静音私聊折叠待发失败（已忽略）", exc_info=True)

    def _note_skipped(self, sid: str, message, text: str, media: str, now: float, *,
                      reason: str = "file", raw_event=None):
        """记一条「没进上下文」的消息，页面单独一组显示（用户 m5411）。

        只给界面看：不进窗口、不进待发、不进 user_prompt。raw 用框架那行原文，
        视频/文件的名字就在里面（[Video name: …]）。
        """
        if self.window is None:
            return None
        try:
            sender = sender_id_of(message)
            name = sender_name_of(message)
            _self_ids, _self_name = self._self_at_view(sid, message)
            raw_line = raw_line_of(message, text, sender, name, now,
                                   self_ids=_self_ids, self_name=_self_name)
            # 用户 m32048：带上这条自己的 message_id 和「挡下来时窗口/待发里最后一条」
            # 的编号，页面按锚点把虚线卡插回原位，快照也照这个位置存。
            st = getattr(self.window, "_states", {}).get(sid)
            notice = {"notice_type": "", "notice_sub_type": "",
                      "notice_label": "", "notice_detail": ""}
            try:
                ahead = raw_event if raw_event is not None else (
                    getattr(message, "raw_message", None) or getattr(message, "raw_event", None))
                notice = _describe_inbound_notice(ahead, message)
            except Exception:
                pass
            return self.window.push_skipped(
                sid, sender, name, text, media, now, raw_line,
                files=file_refs_of(message), reason=reason,
                source="入站通知" if reason == "notice" else "入站消息",
                mid=self.window._bl_mid_of(raw_line) or str(getattr(message, "message_id", "") or ""),
                after_mid=self.window._last_mid(st),
                notice_type=notice.get("notice_type", ""),
                notice_sub_type=notice.get("notice_sub_type", ""),
                notice_label=notice.get("notice_label", ""),
                notice_detail=notice.get("notice_detail", ""),
            )
        except Exception:
            logger.debug("[multi-decision] 记跳过消息失败（已忽略）", exc_info=True)
            return None

    async def _admit_message(self, event, sid: str, st, now: float, flow) -> None:
        """Internal replay entry: already buffered, ordered, no receive accounting."""
        message = event.message
        # 用户 m30556 图1：已经撤回的消息就算又被送来（宿主补历史 / 重放）也不再进上下文。
        try:
            _rmid = str(getattr(message, "message_id", "") or "").strip()
        except Exception:
            _rmid = ""
        if _rmid and self.window is not None and self.window.is_recalled(sid, _rmid):
            try:
                event.discard(force=True)
            except Exception:
                pass
            return
        if _is_subagent_return(message):
            flow.subagent_notice = event
            self._trigger(sid, _SUBAGENT_RETURN, st, immediate=True)
            return
        epoch = flow.epoch
        sender = sender_id_of(message)
        reference = bool(getattr(event, "_mdp_reference_only", False))
        blocked_mid = getattr(event, "_mdp_blocked_mid", "")
        if not reference and not blocked_mid:
            self._last_events[sid] = event
        # 用户 m01875 第 4 条：这一条消息的发言时刻，下面每条日志都带上它。
        msg_ts = self._msg_ts_of(message, now)

        def _log_msg(result):
            self._write_log(sid, result, msg_ts=msg_ts)
        _self_ids, _self_name = self._self_at_view(sid, message)
        text = extract_text(message, self_ids=_self_ids, self_name=_self_name)
        media = media_kind(message)
        # 用户 m04896 第 5 条：丢弃文件视频窗口（默认开）。
        # 纯文件 / 视频消息整条不进；带文字的文件消息只留文字，把文件占位摘掉。
        # 用户 m5411：跳过必须发生在 _stash_trigger / flow.ready.append 之前——
        # 以前先 append 再判断，被跳过的那条已经躺在 flow.ready 里，下一轮
        # flow.active = flow.ready 照样把它拼进 user_prompt（视频就是这么进上下文的）。
        # 用户 m17018 图2：转发整条不算「文件/视频消息」——转发里带视频是转发的内容，
        # 不是这条消息本身是视频，不该被「丢弃文件视频」整条挡掉。
        skip_file = (bool(self._c("file_skip_context", sid))
                     and media in ("file", "video")
                     and not _is_forward_message(message, text))
        if skip_file and not has_text_body(text):
            self._mark(sid, None, "file")
            _log_msg("file_skip")
            self._note_skipped(sid, message, text, media, now)
            return
        # 用户本轮：丢弃视频卡片（默认关）。不带文字的视频卡片链接整条不进上下文，
        # 带文字的只留文字——跳过必须发生在 _stash_trigger / flow.ready 之前，且清掉宿主缓冲残留。
        pre_vcard_skip = bool(getattr(event, "_mdp_video_card_skip", False))
        skip_card = (bool(self._c("link_card_skip_context", sid))
                     and _has_video_card(message, text))
        if pre_vcard_skip or (skip_card and _is_pure_video_card(message, text, media)):
            if not pre_vcard_skip:
                await self._discard_active_input(sid, [event])
            self._mark(sid, None, "link_card")
            _log_msg("link_card_skip")
            self._note_skipped(sid, message, text, "link_card", now, reason="link_card")
            return
        if not reference and not blocked_mid:
            self._stash_trigger(sid, event)
            flow.ready.append(event)
        flow.admitting = (event, now)
        if skip_file:
            text = strip_file_placeholders(text)
        if skip_card:
            text = strip_video_card_segments(text)

        # 上下文页要「一直能看到下一轮会送给 agent 什么」，这里挂进窗口的待发列表
        pend = None
        media_refs = []
        if self.window is not None:
            try:
                media_refs = await self._cache_media(message, sid)
                if not media_refs:
                    # v4.38（用户 m20312）：框架把图归档进 session_media/archive/ 之后，
                    # 消息链上拿不到可直接用的路径，按 message_id 回消息库捞一次。
                    for _attr in ("message_id", "msg_id", "id"):
                        try:
                            _mid = str(getattr(message, _attr, "") or "").strip()
                        except Exception:
                            _mid = ""
                        if _mid:
                            break
                    if _mid:
                        media_refs = _media_from_db(_mid) or []
            except Exception:
                logger.debug("[multi-decision] 缓存待发图片失败（已忽略）", exc_info=True)
        if self._closed or flow.epoch != epoch:
            return
        file_refs = []
        if self.window is not None:
            try:
                file_refs = file_refs_of(message)
            except Exception:
                logger.debug("[multi-decision] 取待发文件信息失败（已忽略）", exc_info=True)
        if self.window is not None:
            try:
                # 用户 m19461 第 5 条：私聊宿主不给昵称，这里换成问到的真名
                _who = await self._dm_name_of(sid, sender, sender_name_of(message))
                raw_line = raw_line_of(message, text, sender, _who, now,
                                       lookup=lambda mid: _quoted_text(self.window, sid, mid),
                                       self_ids=_self_ids, self_name=_self_name)
                if skip_file:
                    raw_line = strip_file_placeholders(raw_line)
                if skip_card:
                    raw_line = strip_link_card_placeholders(raw_line)
                if blocked_mid and (self.window._bl_mid_of(raw_line) != blocked_mid
                                    or self.window._bl_uid_of(raw_line) != sender):
                    # Plain-text adapters can omit identity. Keep that identity
                    # through pending folds so a later snapshot cannot admit it.
                    raw_line = f"[message_id: {blocked_mid}] [user_id: {sender}] | {raw_line}"
                pend = self.window.push_pending(
                    sid, sender, _who, text, media, now,
                    # 框架格式化好的原文：下一轮采集直接拿它当窗口消息，
                    # 格式与框架记忆一致，去重和缓存前缀都对得上
                    raw_line,
                    media_refs=media_refs,
                    files=file_refs,
                    self_ids=_self_ids,
                    at_self_names=self_at_names_of_message(message, _self_ids, _self_name),
                )
            except Exception:
                logger.exception("[multi-decision] 记窗口待发消息失败（已忽略）")
        flow.admitting = None

        # 用户 m13250 第 4 条：私聊不再有独立策略，走下面同一条触发链（计数 / 概率 / 直达 /
        # 休息时段 / 短语过滤 / 连发合并 / 退避 / 配额都一样）。新开的私聊默认「计数模式 + 阈值 1」
        # （见 main.py note_new_session），一条消息就触发，效果和原来的必回一样。

        # 自适应统计：所有消息都算「收到」，含短消息与连发
        if self.stats is not None:
            try:
                self.stats.record_message(sid, now)
            except Exception:
                logger.exception("[multi-decision] 记录自适应统计失败")

        if blocked_mid:
            self._mark(sid, pend, "blacklist")
            return
        if reference:
            # Advance probability only. The count gate, silent timer and debounce
            # still belong to the last eligible speaker, even for a direct mention.
            self._mark(sid, pend, "reference")
            if not self._in_rest_window(now, sid):
                self._rhythm_bump(sid, 1.0)
            return

        # 用户 m00347：「必回」正式开始用——叫到就直接回，跳过模型判断
        # （_must_reason 给的 reason 是 mention / nickname，_decision_gate 的白名单里没有，
        # 所以这一路永远不问模型）。「触发」那一路的 reason 记成 wake，进了白名单，
        # 开了进阶模式就先让模型判一次要不要开口。
        # 用户 m00363：休息时段里还要不要理，按「休息时段·触发 / 休息时段·必回」两个
        # 开关分路裁剪；两个都默认开着，跟改之前一样（休息时被叫到照样回）。
        in_rest = self._in_rest_window(now, sid)
        must = self._must_reason(event, text, sid)
        direct = self._direct_reason(event, text, sid)
        # 用户 m42670：跨会话交接通知就是宿主让 bot 在目标群开口的那一轮，不管宿主
        # 有没有带「被 @」标记，都按必回触发，否则通知放行了也走不到回复。
        if not must and is_cross_session_notice(message):
            must = "mention"
        if in_rest:
            if not self._c("rest_wake_always", sid):
                must = ""
            if not self._c("rest_wake_trigger", sid):
                direct = ""

        # 普通纯文字整句命中拉黑短语时，各触发模式统一早退；上下文和收到量已保留。
        # 媒体、必回和主动唤醒仍按原优先级处理，不消费概率、节奏或休息掷骰。
        # media 在上面「丢弃文件视频」那段已经算过了。
        if not (must or direct or media) and self._phrase_hit(text, sid):
            self._mark(sid, pend, "short")
            _log_msg("phrase_skip")
            return

        # 只有未被短语过滤的消息，才撤掉上一轮「静默 / 休兜已冒泡」标记。
        if st.silent_fired_ts or st.rest_fired_ts or st.silent_hold_ts:
            st.silent_fired_ts = 0.0
            st.rest_fired_ts = 0.0
            st.silent_hold_ts = 0.0

        if must:
            st.last_sender_id = sender
            st.last_msg_ts = now
            # 必回也要过配额（用户 m00363：每日配额 必回也算配额里）；静音在更前面
            # 就拦掉了，所以静音照样生效，不用在这再判一次。
            if self._quota_blocked(st, now):
                self._mark(sid, pend, "quota")
                _log_msg("quota_skip")
                return
            self._mark(sid, pend, "direct")
            _log_msg("direct")
            self._trigger(sid, must, st, msg_ts=msg_ts)
            return

        if direct:
            st.last_sender_id = sender
            st.last_msg_ts = now
            self._mark(sid, pend, "direct")
            _log_msg("direct")
            self._trigger(sid, "wake", st, msg_ts=msg_ts)
            return

        # 用户 m04896 第 7 条：被静默过滤掉的消息不触发静默、也不触发决策，
        # 但概率照攒——只是效率减半（计数 +0.5，节奏器每 2 条推进 1 格）。
        if pend and self._silent_filtered_now(sid):
            st.last_sender_id = sender
            st.last_msg_ts = now
            st.roll_hour(now)
            st.counter += 0.5
            st.total_messages += 1
            st.hour_messages += 1
            self._rhythm_bump(sid, 0.5)
            self._mark(sid, pend, "filtered")
            _log_msg("silent_filtered")
            return

        # 休息时段：这段时间只按「休息回复概率」掷骰——不看曲线、不走动态调整、
        # 也不吃伪随机。v3.72（用户 m24260 第 2 条）：普通模式用 rest_*（设置页放在
        # 普通模式那一列），曲线模式有自己独立的 band_rest_*（画在曲线上、默认
        # 23:00–09:00）。_in_rest_window / _rest_probability 按当前模式自动挑一套。
        if in_rest:
            probability = self._rest_probability(sid)
            if random.uniform(0, 100) >= probability:
                self._mark(sid, pend, "rest")
                _log_msg("rest_skip")
                return
            # 掷中了就按这个概率直接回一条，不进计数（休息时段的条数不攒）
            if self._quota_blocked(st, now):
                self._mark(sid, pend, "quota")
                _log_msg("quota_skip")
                return
            self._mark(sid, pend, "counted")
            self._trigger(sid, "rest", st, prob=float(probability), msg_ts=msg_ts)
            return

        # 概率模式对每条未过滤消息独立掷骰，仍不合并同一人的连发。
        prob_mode = (self._c("trigger_mode", sid) == "probability")

        # 连发合并：同一个人短时间内连续发，只算 1 条。
        # v3.44（用户本轮第 2 条）：加开关，默认关——关着时每条都照常计数，
        # 开了才按 burst_merge_seconds 把同一人的连发合并成 1 条。
        if (
            not prob_mode
            and self._c("burst_merge_enabled", sid)
            and sender
            and sender == st.last_sender_id
            and (now - st.last_msg_ts) <= self._c("burst_merge_seconds", sid)
        ):
            st.last_msg_ts = now
            self._mark(sid, pend, "burst")
            _log_msg("burst_merged")
            return
        st.last_sender_id = sender
        st.last_msg_ts = now

        # 计数
        st.roll_hour(now)
        st.counter += 1
        st.total_messages += 1
        st.hour_messages += 1

        # 退避
        # v3.52（用户 m08226 第 6 条）：退避只有开了「某种」决策才生效。
        # 用户 m06706：JEV 决策也是进阶模式的一种，两种都开（或只开 JEV）都算数。
        if (
            self._decision_mode(sid) != "off"
            and self._c("backoff_enabled", sid)
            and st.backoff_until > now
        ):
            if st.counter < self._c("backoff_bypass_count", sid):
                self._mark(sid, pend, "backoff")
                _log_msg("backoff_skip")
                return
            logger.info(
                f"[multi-decision] {sid} 积压 {st.counter} 条，达到绕过阈值，忽略退避"
            )

        # 配额：本小时说得够多了就先忍住。计数不清零，配额一恢复立刻触发。
        # D13（2026-11-13 交接文档）：配额只看已经回了多少条，跟这次判定无关；放在
        # 判定前面，免得被配额拦下的那条也白白消耗一次节奏/概率命中。
        if self._quota_blocked(st, now):
            self._mark(sid, pend, "quota")
            _log_msg("quota_skip")
            return

        # 判定：口径（计数/概率/曲线/自适应）跟概率一起带回来，别在触发时另行编一个
        # 「count」（用户 m15045：概率模式的触发在请求页全被写成「攒够条数」）。
        hit, reason, prob = self._judge(st)
        if not hit:
            self._mark(sid, pend, "counted")
            _log_msg("counting")
            return

        self._mark(sid, pend, "counted")
        _log_msg("counting")
        self._trigger(sid, reason, st, prob=prob, msg_ts=msg_ts)

    async def _cache_media(self, message, sid: str) -> list:
        """把这条消息里的图片/表情存一份到本地，页面才能显示出来（用户 m28965）。

        框架本来就会把图片落到 data/session_media 下，但那要等 agent 组装请求时
        才发生；没触发 agent 的那批群消息，页面上只能看到「(空)」。
        这里收到消息就存，返回 [{path, mime}]，路径相对 data 目录。
        """
        try:
            targets = _media_targets(getattr(message, "chain", None))
        except Exception:
            return []
        if not targets:
            return []
        try:
            from core.utils.media_refs import store_session_media
        except Exception:
            return []
        mid = ""
        for attr in ("message_id", "msg_id", "id"):
            try:
                mid = str(getattr(message, attr, "") or "").strip()
            except Exception:
                mid = ""
            if mid:
                break
        if not mid:
            mid = "%.6f" % time.time()
        out = []
        for el in targets:
            try:
                ref = await store_session_media(el, self._raw_sids.get(sid) or sid, mid)
            except Exception:
                logger.debug("[multi-decision] 图片落盘失败（已忽略）", exc_info=True)
                ref = None
            if not (isinstance(ref, dict) and ref.get("path")):
                # 用户 m05619：QQ 表情包（商城表情）的图是 image 元素 + 一段 [名字]，
                # 框架归档和 store_session_media 都用 httpx 默认头去下，QQ 的 CDN
                # 有时直接回 403（日志里是 Unable to archive message media
                # (HTTPStatusError)），图就丢了，页面上只剩 [名字]。这里带浏览器头
                # 再下一次，下到了就照常落盘。
                ref = await self._retry_media(el, sid, mid)
            if not (isinstance(ref, dict) and ref.get("path")):
                # v4.38（用户 m20312）：框架可能在入库那一刻就把图归档了
                # （session_media/archive/<哈希>），这时元素自带的 file 就是
                # data 下的相对路径，直接拿来用，别再让它去重新下载一次。
                for _attr in ("file", "path", "url"):
                    try:
                        _own = str(getattr(el, _attr, "") or "")
                    except Exception:
                        _own = ""
                    if _own.startswith("session_media/"):
                        ref = {"path": _own, "mime_type": str(getattr(el, "mime", "") or "")}
                        break
            if isinstance(ref, dict) and ref.get("path"):
                # v4.38（用户 m20312）：框架改按内容哈希归档，ref 里没有 mime_type，
                # 这里补一次（归档文件名没后缀，只能读文件头认）。
                _mime = str(ref.get("mime_type") or ref.get("mime") or "").strip()
                if not _mime.startswith("image/"):
                    _mime = _looks_image(str(ref.get("path") or ""))
                out.append(dict(ref, mime=_mime))
        return out

    async def _retry_media(self, el, sid: str, mid: str):
        """store_session_media 失败后再试一次：带浏览器头自己下，转成 base64 走同一条落盘路径。

        用户 m05619：QQ 表情包（商城表情）的图是 image 元素 + 一段 [名字] 文字，
        框架归档和 store_session_media 都用 httpx 默认头去下，QQ 的 CDN 有时直接
        回 403（日志里是 Unable to archive message media (HTTPStatusError)），
        图就丢了，页面上只剩 [名字]。这里补一次带 UA / Referer 的下载。
        """
        try:
            url = str(getattr(el, "file", "") or "")
        except Exception:
            url = ""
        if not url.startswith(("http://", "https://")):
            return None
        try:
            from core.utils.media_refs import store_session_media

            data = await _fetch_media_bytes(url)
            if not data:
                return None
            wrapped = Image(
                image=base64.b64encode(data).decode("ascii"),
                mime=str(getattr(el, "mime", "") or "") or None,
            )
            return await store_session_media(wrapped, self._raw_sids.get(sid) or sid, mid)
        except Exception as exc:
            # 用户 m18331 图2：以前只记域名和异常类名，事后查不动是哪条链接、
            # 对方回了什么。这里补上状态码和去掉查询串的链接。
            _status = getattr(getattr(exc, "response", None), "status_code", None)
            logger.info(
                "[multi-decision] 图片下载失败（%s）：%s %s",
                _url_host(url),
                ("HTTP %s" % _status) if _status is not None else type(exc).__name__,
                _url_for_log(url),
            )
            return None
    def _mark(self, sid: str, item, mark: str) -> None:
        """给待发列表里这一条打标（计入 / 连发 / 太短…），页面逐条显示用。"""
        # 同时记到会话状态上：左栏要显示「攒数中 8/10」「太短跳过」这类
        # 实时原因，否则用户只看到「没反应」，分不清是攒数还是卡死（v2.82）
        try:
            _st = self._states.get(sid)
            if _st is not None:
                _st.last_mark = str(mark or "")
                _st.last_mark_ts = time.time()
        except Exception:
            pass
        if self.window is None or not isinstance(item, dict):
            return
        try:
            self.window.mark_pending(sid, item, mark)
        except Exception:
            pass

    def _remember_partial(self, sid: str, mid: str, result) -> None:
        # A single receipt can reach both message_sent and final_result.
        errors = self._round_partial.setdefault(sid, {})
        errors.setdefault(mid, str(getattr(result, "err", "") or "部分消息发送失败")[:200])
        seen = self._round_sent_ids.setdefault(sid, set())
        if mid not in seen:
            seen.add(mid)
            self._round_sent[sid] = self._round_sent.get(sid, 0) + 1

    def _partial_record(self, sid: str, error: str) -> dict:
        partial = self._round_partial.get(sid)
        if not partial:
            return {}
        # Never claim the XML or the entire action reached QQ. Only separate
        # successful hooks can establish the text of other delivered bubbles.
        texts = ["[QQ 消息部分送达]", *self._round_sent_texts.get(sid, ())]
        reasons = dict.fromkeys([error, *partial.values()])
        return {"delivery_partial": True, "partial_message_ids": list(partial),
                "failed": True, "outcome": "partial",
                "error": "；".join(filter(None, reasons))[:500],
                "reply_text": " / ".join(filter(None, texts))[:160]}

    def note_sent(self, event, action, result) -> None:
        """bot 的回复先挂进待发列表（v2.26）。

        框架要等下一轮 collect 才把 assistant 消息并进历史，在那之前实时窗里
        看不到「我刚说了什么」。这里提前挂一条，下一轮采集时随待发一起清空。
        """
        try:
            partial_id = qq_partial_id(event, result)
            if not partial_id and not bool(getattr(result, "ok", False)):
                return
        except Exception:
            return
        try:
            sid = getattr(event, "sid", "") or event.session.sid
        except Exception:
            sid = ""
        sid = normalize_sid(sid)
        eid = str(getattr(event, "event_id", "") or "")
        # 正文先算出来：下面「窗口没开」会直接 return，兜底正文也得记。
        try:
            text = chain_text(action)
        except Exception:
            text = ""
        text = (text or "").strip()
        if (self._closed or (sid, eid) in self._settled_rounds
                or (sid in self._active_rounds and self._active_rounds[sid] != eid)):
            return
        if not getattr(result, "is_notice", False):
            self._publish_reply_timing(event)
        if partial_id and sid:
            self._remember_partial(sid, partial_id, result)
            return
        sent_fresh = False
        if sid:
            # H06：先记「这一轮真发出去过东西」。同一个 message_id 只算一条，
            # 跟下面窗口去重无关——这里要的是「有没有对外发过」，不是进没进待发列表。
            try:
                mid0 = getattr(result, "message_id", None)
                key0 = str(mid0) if mid0 is not None else ""
                seen = self._round_sent_ids.get(sid)
                if seen is None:
                    seen = self._round_sent_ids[sid] = set()
                if not key0 or key0 not in seen:
                    if key0:
                        seen.add(key0)
                    self._round_sent[sid] = int(self._round_sent.get(sid, 0) or 0) + 1
                    sent_fresh = True
            except Exception:
                sent_fresh = False
        # 先把正文记下来：下面窗口没开（window_enabled=false）就直接 return 了，
        # 但回复记录的兜底正文不依赖窗口，得在这之前留一份。
        if sent_fresh and sid:
            try:
                self._round_sent_texts.setdefault(sid, []).append(text)
            except Exception:
                pass
        if self.window is None or self._closed:
            return
        if not sid:
            return
        if (any(_is_subagent_return(m) for m in _event_messages(event))
                and self._raw_sids.get(sid) != getattr(event.session, "sid", None)):
            return  # Delivery is recorded above; never add it to another adapter's window.
        eid = str(getattr(event, "event_id", "") or "")
        if ((sid, eid) in self._settled_rounds or
                (sid in self._active_rounds and self._active_rounds[sid] != eid)):
            return
        flow = self._input_flows.get(sid)
        mid = getattr(result, "message_id", None)
        stable_id = str(mid) if mid is not None else ""
        if stable_id and flow is not None and stable_id in flow.sent_ids:
            return
        if not text:
            return
        name = ""
        try:
            name = str(self.plugin.bot_name_for(sid) or "")
        except Exception:
            name = str(getattr(self.plugin, "bot_name", "") or "")
        try:
            item = self.window.push_pending(sid, "", name, text, "", time.time())
            if isinstance(item, dict) and stable_id:
                item["message_id"] = stable_id
            self.window.mark_pending(sid, item, "bot")
            if stable_id and flow is not None:
                flow.sent_ids.add(stable_id)
        except Exception:
            logger.exception("[multi-decision] 记 bot 待发消息失败（已忽略）")

    def _quota_blocked(self, st: SessionState, now: float) -> bool:
        """配额门：每小时 / 每天两个开关各自封顶（v3.52 用户 m08226 第 5 条）。

        旧版还有 count / ratio 两套玩法，用户说「只允许每小时回复次数和每天回复
        次数这 2 个玩法」，ratio 那套已经删掉（后端不再读 quota_mode /
        quota_ratio_percent）。私聊不走这里：私聊是一条一条对话，被配额卡住就成了
        「问了不回」（用户 m13250 第 4 条起私聊也走全局触发链，但配额仍然豁免）。
        """
        if str(st.sid).startswith("dm:"):
            return False
        hour_on = bool(self._c("quota_hour_enabled", st.sid))
        day_on = bool(self._c("quota_day_enabled", st.sid))
        if not (hour_on or day_on):
            return False
        st.roll_hour(now)
        st.roll_day(now)
        if hour_on and st.hour_replies >= max(1, self._c("quota_max_per_hour", st.sid)):
            return True
        if day_on and st.day_replies >= max(1, self._c("quota_max_per_day", st.sid)):
            return True
        return False

    def forget(self, sid: str) -> bool:
        """丢掉某个会话的内存状态（删会话记录时用）。"""
        sid = normalize_sid(str(sid or "").strip())
        st = self._states.pop(sid, None)
        self._active_rounds.pop(sid, None)
        pool_for(self.plugin).forget(sid)
        for mapping in (self._reply_choices, self._reply_fail_streak, self._reply_failed_key,
                        self._reply_retry_next, self._reply_force_fallback, self._reply_effort):
            mapping.pop(sid, None)
        self._reply_order_proofs.pop(sid, None)
        self._cleared_retry_rounds.difference_update({key for key in self._cleared_retry_rounds if key[0] == sid})
        self._retry_events.pop(sid, None)
        self._retry_status(sid, self._retry_roots.pop(sid, ""), "cancelled")
        for key in list(self._round_roots):
            if key[0] == sid:
                self._round_roots.pop(key, None)
        self._cancel_retry(sid)
        for key in list(self._round_errors):
            if key[0] == sid:
                self._round_errors.pop(key, None)
        for key in list(self._settled_rounds):
            if key[0] == sid:
                self._settled_rounds.pop(key, None)
        for key in list(self._round_end_logged):
            if key[0] == sid:
                self._round_end_logged.pop(key, None)
        if st is None:
            return False
        task = getattr(st, "debounce_task", None)
        try:
            if task is not None and not task.done():
                task.cancel()
        except Exception:
            pass
        self._persist_soon()
        return True

    def persist_table(self) -> dict:
        """内存里的完整会话状态表。

        删会话时 StateStore.drop 要用它：不能让 drop 拿磁盘旧表改完写回去，
        那会把别的会话还没落盘的计数一起盖掉。
        """
        return self._persist_data()

    def _observe_reply(self, owner, messages, boundary):
        from ..window.record_view import observe_reply
        observe_reply(self.window, owner, messages, boundary)

    async def _handle_reply_preparation_failure(self, request, exc) -> None:
        """Settle our pre-send failure immediately, never a stale/foreign round."""
        owner = getattr(request, "_mdp_reply_round", None)
        if (self._closed or not isinstance(owner, tuple) or len(owner) != 4
                or owner[0] is not self._reply_failure_token):
            return
        _, sid, eid, epoch = owner
        flow = self._input_flows.get(sid)
        if (not eid or self._active_rounds.get(sid) != eid
                or (sid, eid) in self._settled_rounds or flow is None
                or flow.epoch != epoch or flow.phase != "active" or flow.event_id != eid):
            return
        logger.warning("[multi-decision] %s 回复发送前准备失败: %s: %s",
                       sid, type(exc).__name__, str(exc))
        # Cancellation of the host caller must not interrupt our local settlement.
        # Track it with normal engine tasks so shutdown still cancels/reaps it.
        task = asyncio.create_task(self.handle_exception(
            SimpleNamespace(sid=sid, event_id=eid),
            SimpleNamespace(name=type(exc).__name__, message=str(exc), stage="reply_preparation"),
            expected_epoch=epoch))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        await asyncio.shield(task)

    async def handle_exception(self, event, exc, *, expected_epoch=None) -> None:
        """ON_EXCEPTION 入口：记下错误并按次数安排自动重试（v2.71）。

        框架在 provider 全挂、工具抛异常时会发这个事件，但异常本身被事件
        总线静默吞掉 —— 插件不接这个钩子，就只会看到 busy 永远不释放。
        """
        try:
            sid = ""
            try:
                sid = getattr(event, "sid", "") or event.session.sid
            except Exception:
                sid = getattr(event, "sid", "") or ""
            sid = normalize_sid(sid)
            if not sid:
                return
            st = self._states.get(sid)
            if st is None:
                return
            eid = str(getattr(event, "event_id", "") or "")
            key = (sid, eid)
            if (sid in self._active_rounds and self._active_rounds[sid] != eid) or key in self._settled_rounds:
                return
            if not await self._accept_reply_callback(event):
                return
            if expected_epoch is not None:
                flow = self._input_flows.get(sid)
                if (self._closed or flow is None or flow.epoch != expected_epoch
                        or flow.phase != "active" or flow.event_id != eid):
                    return
            name = str(getattr(exc, "name", "") or "")
            msg = str(getattr(exc, "message", "") or "")
            stage = str(getattr(exc, "stage", "") or "")
            text = (name + (": " + msg if msg else "")) if name else (msg or "请求失败")
            text = text[:120]
            if key in self._round_errors:
                return  # The exception and final hooks can report the same round repeatedly.
            self._round_errors[key] = text
            attempt = self._reply_attempts.get(sid)
            if attempt is not None and attempt.owner[2] == eid:
                attempt.event._mdp_reply_failed_round = attempt.owner
                event._mdp_reply_failed_round = attempt.owner
            self._record_retry_error(sid, eid)
            now = time.time()
            st.last_error = text
            st.last_error_at = now
            # 出错说明这轮结算不了了，先把忙标记放掉，否则永远卡在「运行中」
            st.busy = False
            st.busy_since = 0.0
            # 异常路径不会有 final，不在这里落盘的话这一轮在「最近请求」里查无此行，
            # 看起来就像「那次错误没被算进去」（用户 2026-10-24 图7）
            self._flush_error_round(sid, eid, text, event)
            # 异常这一轮不会有 final，round_end 得在这里补：不然「最近 24 小时」
            # 只剩成功轮的结算，成功率永远是 100%（用户 2026-10-24 第 2 条）。
            self._log_failed_round(sid, eid, st, text)
            if stage in ("reply_preparation", "send", "delivery", "tool", "tool_execution"):
                self._reply_choices.pop(sid, None)
            else:
                self._note_reply_model_result(sid, False)
            self._retry_after_fail(sid, st)
            self._settled_rounds[key] = time.time()
            if expected_epoch is None:
                await self._settle_input(sid)
            else:
                await self._settle_input(sid, epoch=expected_epoch, expected_eid=eid)
        except Exception:
            logger.exception("[multi-decision] 异常钩子处理失败（已吞掉）")

    def _flush_error_round(self, sid: str, eid: str, reason: str, event=None) -> None:
        """出错这一轮立刻落一条失败记录（保留 failed/outcome 标记）。

        请求一旦抛异常，框架不会再给这一轮 final，stage() 写下的快照就永远停在内存里；
        而「最近请求」读的是磁盘，于是整轮消失。这里只补「落盘」这一件事，
        内容仍是出错瞬间的真实请求快照，之后一个字节都不改。
        """
        if self.request_log is None or not eid:
            return
        checker = getattr(self.request_log, "has_pending", None)
        try:
            if callable(checker) and not checker(sid, eid):
                return  # 已经结算过（或压根没 stage），不重复写
        except Exception:
            pass
        try:
            partial = self._partial_record(sid, reason)
            self.request_log.flush(
                sid,
                replied=bool(partial),
                reply_bubbles=self._round_sent.get(sid, 0) if partial else 0,
                event_id=eid,
                extra={
                    "failed": True,
                    "outcome": "failed",
                    "error": str(reason or "请求失败")[:200],
                    "error_flush": 1,
                    **partial,
                    **self._reply_meta_of(sid, eid, event),
                },
            )
        except Exception:
            logger.exception("[multi-decision] 出错轮落盘失败（已吞掉）")

    def _round_failed(self, st, final_result) -> bool:
        """这轮算不算失败：异常钩子报过错，或者结算出来的就是错误文案。"""
        err = str(getattr(st, "last_error", "") or "").strip()
        if err:
            # 上一轮残留的错误不算这轮的：错误发生在本轮开始之前就忽略
            err_at = float(getattr(st, "last_error_at", 0.0) or 0.0)
            since = float(getattr(st, "busy_since", 0.0) or 0.0)
            if since <= 0 or err_at >= since:
                return True
        for step in getattr(final_result, "step_results", None) or []:
            raw = str(getattr(step, "raw_output", "") or "")
            if raw.lstrip().startswith("[ProviderError]"):
                return True
        return False

    def _note_fail(self, sid: str, st) -> None:
        """v3.75（用户本轮第 3 条）：把「这次真失败了」记到全局，给页面横幅用。

        用户原话：「红色报错时，没有重试成功的，也需要像之前看门狗那样做个横幅」。
        错误信息原来只挂在单个会话卡的小红字上，翻到别的页签就看不见了；这里只记
        最后一次（谁最后失败的），横幅上点「我已知晓」由页面自己记，跟看门狗一样。
        """
        text = str(getattr(st, "last_error", "") or "请求失败")
        self.health["last_fail"] = {
            "ts": time.time(),
            "sid": sid,
            "text": text[:160],
            "retries": int(getattr(st, "retry_count", 0) or 0),
        }

    def _reply_force_retry_ready(self, sid: str) -> bool:
        """用户 m08153：0 次重试时要不要强制补一次备用模型。

        条件跟「连续失败切换」一致：开关开着、并且真的配了备用模型。
        """
        try:
            if not bool(self._c("reply_fail_switch", sid)):
                return False
            return bool(str(self._c("reply_fallback_model", sid) or "").strip())
        except Exception:
            return False

    def _retry_after_fail(self, sid: str, st) -> None:
        """失败轮结算后按剩余次数排重试；已经排好的不重复排。"""
        if (sid, self._active_rounds.get(sid, "")) in self._cleared_retry_rounds:
            return  # Explicitly cleared pending replay must not return through a late final.
        sent = int(self._round_sent.get(sid, 0) or 0)
        if sent > 0:
            # H06（用户 m03336 选定）：已经真发出去过东西，就别再自动重放整轮，
            # 否则同一句话会发第二遍。标记失败、留日志，下一条消息照常走。
            st.retry_at = 0.0
            root = self._retry_roots.get(sid, "")
            self._retry_status(sid, root, "failed")
            self._note_fail(sid, st)
            logger.warning(
                f"[multi-decision] {sid} 本轮已经发出 {sent} 条消息，失败也不再自动重试（避免重复发言）"
            )
            return
        if st.retry_at > 0:
            return  # 异常钩子已经排好了，别再排一个
        limit = int(self._c("retry_max", sid) or 0)
        delay = float(self._c("retry_delay", sid) or 0.0)
        root = self._retry_roots.get(sid, "")
        # 用户 m08153：连续失败切换开着、又配了备用模型时，0 次重试也要强制补一次，
        # 这一次直接走备用模型——不然「第一次失败就切」在 0 次重试下永远轮不到。
        forced = False
        has_next = self._reply_retry_next.pop(sid, None)
        if has_next is False:
            limit = 0
        elif has_next and st.retry_count < 5:
            # 首选一次重试，加上最多四个未试过的备用。不能被旧的两次上限截断。
            limit = max(st.retry_count + 1, limit)
            delay = delay or 5.0
        elif limit <= 0 and self._reply_force_retry_ready(sid):
            limit = 1
            forced = True
            if delay <= 0:
                delay = 5.0
        if limit <= 0 or delay <= 0:
            st.retry_at = 0.0
            self._retry_status(sid, root, "not_retried" if st.retry_count == 0 else "failed")
            self._note_fail(sid, st)
            return
        if st.retry_count >= limit:
            st.retry_at = 0.0
            self._retry_status(sid, root, "failed")
            self._note_fail(sid, st)
            logger.warning(
                f"[multi-decision] {sid} 请求失败（已重试 {st.retry_count} 次，不再重试）"
            )
            return
        st.retry_count += 1
        st.retry_at = time.time() + delay
        if forced:
            self._reply_force_fallback[sid] = True
        self._retry_status(sid, root, "scheduled")
        logger.warning(
            f"[multi-decision] {sid} 请求失败，{delay:.0f} 秒后重试（{st.retry_count}/{limit}）"
        )
        self._schedule_retry(sid, st)

    def clear_record_retries(self, sid: str) -> None:
        """Cancel old pending replay without discarding normal input or interrupting publication."""
        sid = normalize_sid(sid)
        self._reply_order_proofs.pop(sid, None)
        st = self._states.get(sid)
        active = st is not None and st.busy
        eid = self._active_rounds.get(sid, "")
        # Do not consume a fresh live decision while merely clearing old records.
        # A cancelled/rebased retry must never regain first-pass authority.
        if st is not None and (not active or self._round_roots.get((sid, eid), eid) != eid):
            st.decision_passed = False
        if active:
            # The scheduler task can already be awaiting publication. Do not cancel it.
            task = self._retries.pop(sid, None)
            if task is not None and not task.done():
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            eid = self._active_rounds.get(sid, "")
            if eid:
                # Subsequent failure belongs to the surviving round, not erased history.
                self._round_roots[(sid, eid)] = eid
        else:
            self._cancel_retry(sid)
            eid = self._active_rounds.get(sid, "")
            if eid and (sid in self._retry_roots or (st is not None and st.retry_at > 0)):
                # An exception hook may have scheduled retry before its late final arrives.
                self._cleared_retry_rounds.add((sid, eid))
                self._settled_rounds[(sid, eid)] = time.time()
        self._retry_roots.pop(sid, None)
        self._retry_events.pop(sid, None)
        if st is not None:
            st.retry_at = 0.0
            st.retry_count = 0
            # v3.75（用户本轮第 3 条）：停止（清掉重试）之后，会话卡上的「上次出错」
            # 不该还挂着——用户原话「停止后 群组状态就应该恢复正常」。错误的证据仍在
            # 请求记录里（那一行是红色「运行出错」），这里只清实时状态。
            st.last_error = ""
            st.last_error_at = 0.0

    def _cancel_retry(self, sid: str) -> None:
        task = self._retries.pop(sid, None)
        try:
            if task is not None and not task.done():
                task.cancel()
        except Exception:
            pass

    def _schedule_retry(self, sid: str, st) -> None:
        """排一次自动重试；同一个会话只留最新那一个。"""
        old = self._retries.pop(sid, None)
        if old is not None and not old.done():
            old.cancel()
        try:
            # get_event_loop() 在 3.12+ 已弃用：没有运行中的循环时会直接抛错，
            # 而这里被 except 静默吞掉就等于「重试没排上」。用 get_running_loop()
            # 并留下一条 warning，排障时看得到。
            loop = asyncio.get_running_loop()
        except Exception:
            logger.warning(f"[multi-decision] {sid} 没有可用的运行循环，自动重试未排上")
            return
        deadline = st.retry_at
        root = self._retry_roots.get(sid, "")

        async def _run():
            try:
                await asyncio.sleep(max(0.0, deadline - time.time()))
                if self._closed or st.retry_at != deadline or self._retry_roots.get(sid, "") != root:
                    return
                st.retry_at = 0.0
                logger.warning(f"[multi-decision] {sid} 开始第 {st.retry_count} 次自动重试")
                await self._execute(sid, retry=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(f"[multi-decision] 自动重试失败 sid={sid}")

        self._retries[sid] = loop.create_task(_run())

    async def handle_final(self, event, final_result) -> None:
        """ON_FINAL_RESULT 入口：唯一的结算点。"""
        try:
            await self._handle_final(event, final_result)
        except Exception:
            logger.exception("[multi-decision] 结算钩子异常（已吞掉）")

    async def _confirmed_stickers(self, event, final_result):
        """Read each provider-owned receipt once, after its step hook has run."""
        items = []
        for step in getattr(final_result, "step_results", None) or ():
            if not getattr(step, "_mdp_sticker_sends", None):
                continue
            details = await settle_sends(self.plugin.ctx, event, step)
            if details:
                items.append((str(getattr(step, "raw_output", "") or ""), details))
        return items

    def _record_stickers(self, sid, raw, details):
        if self.window is None:
            return
        try:
            self.window.note_stickers(sid, raw, details)
        except Exception:
            logger.exception("[multi-decision] 已发送的表情包入窗失败")

    async def _handle_final(self, event, final_result) -> None:
        plugin = self.plugin
        if self._closed:
            return

        sid = ""
        try:
            sid = getattr(event, "sid", "") or event.session.sid
        except Exception:
            sid = getattr(event, "sid", "") or ""
        sid = normalize_sid(sid)
        if not sid:
            return

        # 这里用 state() 而不是 get()：可能本轮是 default-chat 起的，本插件只见过
        # ON_LLM_REQUEST 没见过 ON_IM_MESSAGE，状态还没建。没状态就不裁窗口了，
        # 那是 bug。
        st = self.state(sid)
        eid = str(getattr(event, "event_id", "") or "")
        key = (sid, eid)
        tracked = sid in self._active_rounds
        if key in self._settled_rounds or (tracked and self._active_rounds[sid] != eid):
            return
        if not await self._accept_reply_callback(event):
            return
        stickers = await self._confirmed_stickers(event, final_result)
        if stickers:
            # The await can outlive a reply deadline, session removal, or a newer round.
            if (self._closed or key in self._settled_rounds
                    or (tracked and self._active_rounds.get(sid) != eid)
                    or not await self._accept_reply_callback(event)):
                return
        error = self._round_errors.get(key, "")
        if tracked:
            failed = bool(error) or self._round_failed(None, final_result)
        else:
            failed = self._round_failed(st, final_result)
            error = st.last_error if failed else ""
        replied = False
        bubble_count = 0
        delivered_ids = set()
        owner = getattr(event, "_mdp_reply_round", None)
        send_failed = owner is not None and getattr(event, "_mdp_reply_trim_failed", None) == owner
        for step in getattr(final_result, "step_results", None) or []:
            for result in getattr(step, "message_results", None) or []:
                if getattr(result, "is_notice", False):
                    continue
                if getattr(result, "ok", False):
                    replied = True
                    bubble_count += 1
                    delivered_ids.add(str(getattr(result, "message_id", "")))
                else:
                    send_failed = True
                    mid = qq_partial_id(event, result)
                    if mid:
                        self._remember_partial(sid, mid, result)
        partial = self._round_partial.get(sid)
        if partial:
            replied = send_failed = True
            bubble_count = max(bubble_count + len(partial.keys() - delivered_ids),
                               self._round_sent.get(sid, 0))
        if replied:  # Some adapters only report delivery in the final result.
            self._publish_reply_timing(event, fallback=True)
        sent_texts = []
        try:
            sent_texts = [str(t).strip() for t in (self._round_sent_texts.get(sid) or [])
                          if str(t).strip()]
        except Exception:
            sent_texts = []
        if not replied and sent_texts:
            # 别的插件（流式加速器）在解析前就把 <msg> 发掉了，框架这一轮没有
            # message_results；但 ON_MESSAGE_SENT 钩子收到过真实发送，按回过了算。
            replied = True
            bubble_count = max(bubble_count, len(sent_texts))
        sticker_texts = ["[表情包] " + d for _, details in stickers for d in details]
        if sticker_texts:
            replied = True
            bubble_count += len(sticker_texts)
            self._publish_reply_timing(event, fallback=True)
            for raw, details in stickers:
                self._record_stickers(sid, raw, details)
            tracer = getattr(plugin, "tracer", None)
            if tracer is not None:
                # Keep the host echo for the original view; the label stays short.
                tracer.stickers_sent(event, [
                    {"text": "[表情包] " + d, "raw": sticker_echo(raw, d)}
                    for raw, details in stickers for d in details])
        if failed and not error:
            error = next((str(getattr(step, "raw_output", "") or "")[:500]
                          for step in getattr(final_result, "step_results", None) or []
                          if str(getattr(step, "raw_output", "") or "").lstrip().startswith("[ProviderError]")), "请求失败")
        # 用户 m17492 图5/图6：通知事件触发的这一轮，模型没说话不是「空回复」，
        # 单独记成「工具回调」（别的插件在等它出图后的那句补充，它决定不说）。
        # 用户 m20315 第 2 条：回调轮里模型真回了话，就按正常回复记，不能因为
        # 它是通知触发的就把回复藏掉（否则回复轮索引和页面都当它没回）。
        notice_only = bool(self._notice_rounds.pop(key, False)) and not replied
        outcome = ("failed" if failed else "replied" if replied
                   else "notice" if notice_only else "no_reply")
        reply_text = self._reply_text_of(final_result) or " / ".join(sent_texts)
        if sticker_texts:
            reply_text = " / ".join(filter(None, (reply_text, *sticker_texts)))
        if len(reply_text) > 160:
            reply_text = reply_text[:160].rstrip() + "…"
        flow = self._input_flows.get(sid)
        owned_final = bool(tracked and eid and flow is not None and flow.event_id == eid)
        delivered = bool(replied and not failed and not send_failed)
        reply_vote = owner is not None and getattr(event, "_mdp_reply_trim_vote", None) == owner
        pending_trim = owned_final and delivered and reply_vote
        if self.request_log is not None:
            try:
                saved = self.request_log.flush(
                    sid, replied=replied, reply_bubbles=bubble_count, event_id=eid,
                    extra={"failed": failed, "outcome": outcome, "error": error,
                           "notice_only": bool(notice_only),
                           "reply_text": reply_text,
                           **({"trim_status": "pending"} if pending_trim else {}),
                           **self._partial_record(sid, error),
                           **self._record_decision_timing(event),
                           **self._reply_meta_of(sid, eid, event)})
                if pending_trim and saved:
                    flow.trim_snapshots.append(("reply", eid, saved))
            except Exception:
                logger.exception("[multi-decision] 落盘请求记录失败")
        # 用户 m10400 图7：这一轮回复里调过的工具与结果补进实时窗。框架的记忆
        # 有时带工具往返、有时不带，不带的时候窗口里只剩「bot 说了什么」。补在
        # 结算这一刻，下一轮 collect 把回复正文并进来时正好排在工具行后面。
        refs = self._round_tool_refs.pop(key, None)
        if refs and self.window is not None:
            try:
                self.window.commit_tool_round(sid, refs)
            except Exception:
                logger.debug("[multi-decision] 工具往返入窗失败（已忽略）", exc_info=True)
        if tracked:
            self._settled_rounds[key] = time.time()
        self.health["finals"] += 1
        # 这轮到底成功没有。provider 全挂时框架不抛异常，而是把
        # [ProviderError] 当成一条正常回复结算 —— 所以「走到 final 了」
        # 绝不等于「成功了」，无脑清零会把排好的重试直接取消掉（v2.72 修）。
        if failed:
            st.last_error = error or "请求失败"
            self._record_retry_error(sid, eid)
            self._note_reply_model_result(sid, False)
            self._retry_after_fail(sid, st)
            # 重试轮又失败了也要记下来，不然健康条永远停在「第一次释放在排队」
            self._note_watchdog_retry_round(sid, eid)
        else:
            # 用户 m06995 第 2 项：这一轮模型跑通了，连续失败清零、回到主模型。
            self._note_reply_model_result(sid, True)
            if self.retry_history is not None:
                self.retry_history.finish(sid, eid, failed=False)
            self._retry_roots.pop(sid, None)
            st.last_error = ""
            st.last_error_at = 0.0
            st.retry_at = 0.0
            st.retry_count = 0
            self._cancel_retry(sid)
            # 重试成功：记下「回复落在这一轮」，原错误轮那边由 main.py 只读拼出来（图5）
            self._note_watchdog_retry_round(sid, eid)
            # 看门狗放掉的那轮没重试成功、由后面某轮接上的，也算补回来了
            self._note_watchdog_recovery(sid, eid, replied)

        now = time.time()
        st.busy = False
        st.busy_since = 0.0
        self._round_trigger_at.pop(sid, None)
        self._round_jitter.pop(sid, None)
        self._round_decision.pop(sid, None)
        self._round_sent.pop(sid, None)
        self._round_sent_ids.pop(sid, None)
        self._round_partial.pop(sid, None)
        self._round_sent_texts.pop(sid, None)
        # 这里不能再清 counter：触发的那一刻已经清过一遍了，此刻 counter 里装的是
        # 「本轮请求期间新到、这轮没覆盖到」的消息。清掉等于让它们永远不计入下一次
        # 触发阈值——群越活跃、回复越慢，实际触发比配置慢一档（审查 bug）

        if replied:
            st.roll_hour(now)
            st.hour_replies += 1
            # v3.52（用户 m08226 第 5 条）：按天配额也在这里记一笔
            st.roll_day(now)
            st.day_replies += 1
            st.total_replies += 1
            st.last_reply_ts = now
            st.reject_streak = 0
            st.backoff_until = 0.0
        elif not failed:
            # 失败轮不是「模型决定不回」，不该累加未回复退避
            st.reject_streak += 1
            start_rejects = self._c("backoff_start_rejects", sid)
            # v3.52（用户 m08226 第 6 条）：没开进阶模式就不武装退避。
            # 用户 m06706：JEV 决策一样算进阶模式。
            if (
                self._decision_mode(sid) != "off"
                and self._c("backoff_enabled", sid)
                and st.reject_streak >= start_rejects
            ):
                extra = st.reject_streak - start_rejects
                delay = self._c("backoff_base_seconds", sid) * (2 ** max(0, extra))
                delay = min(delay, self._c("backoff_max_seconds", sid))
                st.backoff_until = now + delay
                logger.info(
                    f"[multi-decision] {sid} 连续 {st.reject_streak} 次未回复，退避 {delay}s"
                )

        # 同一个 event_id 只写一条 round_end：失败轮可能已经被异常钩子/看门狗记过了
        # （那两条路先到，final 后到），再写一条会让统计把一轮算成两轮。
        is_retry = self._is_retry_round(sid, eid)
        if not (eid and key in self._round_end_logged):
            if eid:
                self._round_end_logged[key] = time.time()
            self._write_log(
                sid, "round_end",
                extra={"replied": replied, "failed": failed,
                       "event_id": eid, "reason": st.last_trigger_reason,
                       "is_retry": is_retry},
            )

        if self.stats is not None and not failed:
            try:
                self.stats.record_round(sid, replied, now)
            except Exception:
                logger.exception("[multi-decision] 记录自适应统计失败")

        # v3.71（用户 m23596 第 5/8 条）：动态调整——这一轮落在哪一段，就按那一段的
        # 平均回复数据往目标挪一格概率（样本不足 / 冷却中 / 没设目标都由 BandTuner 挡掉）。
        if (not self.ADAPTIVE_PAUSED and st.last_trigger_reason == "adaptive"
                and self.band_tune is not None and not failed):
            try:
                self.band_tune.observe(
                    sid,
                    self._band_list(sid),
                    self._adaptive_pending.get(sid),
                    replied,
                    **self._tune_kwargs(sid),
                )
            except Exception:
                logger.exception("[multi-decision] 动态调整概率失败（已忽略）")

        # Output enters the window before any trim; deferred input is admitted afterwards.
        if owned_final:
            await self._settle_input(sid, epoch=flow.epoch, expected_eid=eid,
                                     completed_reply=delivered, reply_vote=reply_vote)
        elif not tracked:
            await self._settle_input(sid)

    # ------------------------------------------------------------------ 判定

    def _own_names(self, sid: str = "") -> list:
        """机器人在这个会话里的名字：设置页填的「机器人昵称」+ 适配器探测到的群名片。"""
        out = []
        try:
            out.append(str(self.plugin.bot_name_for(sid) or "").strip())
        except Exception:
            pass
        try:
            out.append(str((getattr(self.plugin, "bot_names", {}) or {}).get(sid) or "").strip())
        except Exception:
            pass
        return [name for name in out if name]

    def _self_ids(self, sid: str = "") -> list:
        """机器人自己的账号号（QQ 号），用于识别结构化 At 指向自己。"""
        ids = []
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

    def _self_at_view(self, sid: str = "", message=None, event=None) -> tuple:
        """机器人在这个会话里的账号号 + 显示名（修正自己 At 的显示用）。

        账号号优先用插件配置 / 适配器识别到的，再补消息自带的 self_id；显示名用
        bot_name_for（设置页昵称 > 探测到的群名片）。
        """
        ids = list(self._self_ids(sid))
        msgs = [message] if message is not None else []
        if event is not None:
            msgs = _event_messages(event) or msgs
        for m in msgs:
            for one in self_ids_of_message(m):
                if one and one not in ids:
                    ids.append(one)
        names = self._own_names(sid)
        name = names[0] if names else ""
        if not name:
            # 设置和探测都没有名字时，用消息自带的机器人昵称兜底（仍不是引用发送者）。
            for m in msgs:
                try:
                    name = str(getattr(getattr(m, "bot", None), "nickname", "") or "").strip()
                except Exception:
                    name = ""
                if name:
                    break
        return ids, name

    def _must_reason(self, event, text: str, sid: str = "") -> str:
        """L0 必回：叫到就回，跳过模型判断。

        用户 m00347：「必回是直接调用 回复」。三个开关各管一路（艾特 / 外号 / 昵称）。
        返回的 reason 跟直达那一路一样是 mention / nickname——_decision_gate 的白名单
        里没有这两个值，所以这一路永远不问模型、直接进回复。

        静音在更前面就拦掉了，配额在主流程里照算（用户 m00363：必回也算配额里）。
        """
        try:
            mentioned = bool(event.is_mentioned)
        except Exception:
            mentioned = False
        if not mentioned:
            try:
                mentioned = message_mentions_self(getattr(event, "message", None),
                                                  self._self_ids(sid))
            except Exception:
                mentioned = False
        if mentioned and self._c("mention_always_reply", sid):
            return "mention"
        if self._c("name_wake_always_reply", sid):
            for own in self._own_names(sid):
                if own in text:
                    return "nickname"
        if self._c("nickname_wake_always_reply", sid):
            for nick in (self._c("nicknames", sid) or []):
                if nick and str(nick) in text:
                    return "nickname"
        return ""

    def _direct_reason(self, event, text: str, sid: str = "") -> str:
        """L1 直达：@ / 唤醒词 / 昵称。"""
        try:
            mentioned = bool(event.is_mentioned)
        except Exception:
            mentioned = False
        if not mentioned:
            try:
                mentioned = message_mentions_self(getattr(event, "message", None),
                                                  self._self_ids(sid))
            except Exception:
                mentioned = False
        # v3.30（用户 m47796 第 4 条）：@ 拆成「艾特触发 / 艾特必回」两个开关。
        # 用户 m00347：「触发」这一路只算一次直达触发（主流程里 reason 记成 wake）。
        if mentioned and self._c("mention_trigger", sid):
            return "mention"

        # v3.11：「唤醒短语」已从设置页下线，不再参与判定（配置值仍保留在文件里，
        # 想恢复随时加回来）。
        # v3.11：机器人自己的名字（设置页「机器人昵称」+ 适配器探测到的群名片）
        # 算不算「直接叫到」由「昵称触发唤醒」控制；外号由「外号触发唤醒」控制，
        # 两个开关各管一边。
        if self._c("name_wake", sid):
            for own in self._own_names(sid):
                if own in text:
                    return "nickname"
        if self._c("nickname_wake", sid):
            for nick in (self._c("nicknames", sid) or []):
                if nick and str(nick) in text:
                    return "nickname"
        return ""


    def _judge(self, st: SessionState) -> tuple:
        """判一次触发，并把「按什么口径、掷到多大点概率」一起带出来。

        返回 (是否触发, 口径, 概率)：口径取 count / probability / curve /
        adaptive，概率只在概率与曲线两种口径下有意义（其余是 0.0）。

        用户 m15045：请求页整列写着「攒够条数 · 10/3」，可那几条其实是概率模式
        掷出来的——触发调用点把 reason 硬编码成 "count"，页面就跟着撒谎。判定
        与记账从此走同一处，别再各算各的。
        """
        sid = st.sid
        # 用户 m19146（2026-12-18）：私聊「回复模式」三选一（必回 / 决策 / JEV）后，
        # 私聊页不再暴露计数 / 概率触发档；每条通过公共门槛（休息时段、静默、短语、
        # 配额等）的消息都进触发判定——必回直接回，决策 / JEV 再交给 _decision_gate 判。
        # 群聊的计数 / 概率 / 曲线 / 动态调整仍走下面原分支。
        if _is_dm_sid(sid):
            return True, "probability", 100.0
        mode = self._c("trigger_mode", sid)

        # v3.71（用户 m23596 第 5/8 条）：动态调整 = 曲线 + 自动调每段概率。
        # 按「这一段现在的概率」每条独立掷骰；这个概率由 BandTuner 按每段的平均
        # 回复数据慢慢逼近目标（state/band_tune.py），不再用全局阈值。
        if mode == "adaptive" and self._bands_on(sid):
            info = self._band_info(sid)
            if info is None:
                return False, "adaptive", 0.0
            # v3.84（用户 m04084 第 3 条）：先给调参一次机会，再取「这段现在该用多少概率」，
            # 这样刚调出来的值这一条就生效，不用等下一轮。
            self._tune_tick(sid, info)
            probability = self._band_prob_now(sid)
            # 记下这一轮落在哪一段，结算时按它调这一段
            self._adaptive_pending[sid] = (info[0], info[1])
            if probability <= 0:
                return False, "adaptive", 0.0
            if probability >= 100:
                return True, "adaptive", 100.0
            # v3.79（用户 m02095）：不再每条独立掷骰，改由节奏器排队
            # （state/band_rhythm.py）。平均间隔仍是 100/p 条，所以 BandTuner
            # 那本账（M*p 次触发）不变；差别在于不再出现「连着 30 条不来」和
            # 「刚回完又回」，也不会像兜底那样把触发数顶到设定值之上。
            # v3.88（用户 m05012）：排队方式从「抽一个数死等」换成「每条一个递增的
            # 命中概率」，最长只等 1.5 倍（p=10% 时 15 条）。
            # v3.81（用户 m02645 图2）：节奏器升格成全模式共用的「节奏模式」，
            # 动态调整是强制开，所以这里 force=True，不看 prob_pseudo。
            rolled = self._rhythm_roll(sid, info[0], info[1], probability, force=True)
            if rolled is not None:
                return (
                    bool(rolled.get("hit")),
                    "adaptive",
                    self._rolled_prob(rolled, probability),
                )
            return random.uniform(0, 100) < probability, "adaptive", float(probability)

        # v3.33（用户 m51068 第 8/9 条）：曲线开着就由曲线接管——按当前时段的
        # 概率每条独立掷骰，普通模式的阈值/概率与自适应都不再参与。
        # v3.71（用户 m23596 第 8 条）：伪随机兜底只归概率模式，曲线不再吃它
        # （「通用设置里的概率兜底太粗糙」，用户要它只管概率模式）。
        if self._bands_on(sid):
            probability = self._band_prob_now(sid)
            if probability <= 0:
                return False, "curve", float(probability)
            if probability >= 100:
                return True, "curve", float(probability)
            # v3.81（用户 m02645 图2）：节奏模式接管全部分支——曲线模式不再「抬概率」，
            # 而是按这一段自己的节奏排队（每段一本账）；关掉节奏模式就是每条独立掷骰。
            hit = self._band_info(sid)
            seg = (hit[0], hit[1]) if hit else (0, 48)
            rolled = self._rhythm_roll(sid, seg[0], seg[1], probability)
            if rolled is not None:
                return bool(rolled.get("hit")), "curve", self._rolled_prob(rolled, probability)
            return random.uniform(0, 100) < probability, "curve", float(probability)
        # v3.71（用户 m23596 第 5 条）：adaptive 分支已上移到曲线之前、按段概率掷骰。
        # 走到这里的 adaptive 只剩「曲线没开」——没有曲线就没有每段目标，按概率模式兜底。
        if mode == "adaptive":
            mode = "probability"
        if mode == "probability":
            probability = max(0, min(100, self._c("trigger_probability", sid)))
            # v3.81（用户 m02645 图2）：v3.30 那套「连着没中就抬概率」的兜底换成节奏器
            # （_rhythm_roll）——抬多少都是拍脑袋，实测触发率比设定高四成；节奏器按
            # 100/p 的正常间隔排队，长期平均刚好对上设定值。
            rolled = self._rhythm_roll(sid, 0, 48, probability)
            if rolled is not None:
                return bool(rolled.get("hit")), "probability", self._rolled_prob(rolled, probability)
            return random.uniform(0, 100) < probability, "probability", float(probability)
        return st.counter >= max(1, self._c("trigger_threshold", sid)), "count", 0.0

    # ------------------------------------------------------- 时段曲线 / 短语（v3.33）

    def _bands_on(self, sid: str = "") -> bool:
        """时段曲线是否接管判定。开着但曲线为空时视为没开（否则一天都没概率）。"""
        # v3.70（用户 m21533 第 3 条）：时段曲线不对私聊开放。
        if _is_dm_sid(sid):
            return False
        if not self._c("bands_enabled", sid):
            return False
        return bool(self._band_list(sid))

    def _band_list(self, sid: str = "", now: Optional[float] = None) -> list:
        try:
            raw = self._c("time_bands", sid)
        except Exception:
            return []
        if isinstance(raw, str):
            try:
                data = json.loads(raw) if raw.strip() else []
            except Exception:
                return []
        else:
            data = raw
        # v3.81（用户 m02645 图3）：目标值可以按星期分（trw / tpw = 周一..周日），
        # 取哪一天取决于「现在」——判定与调参都得用同一个星期，所以把 now 也算进来。
        weekday = time.localtime(time.time() if now is None else now).tm_wday
        out = []
        for it in data or []:
            try:
                start = int(it.get("s"))
                end = int(it.get("e"))
                value = int(round(float(it.get("v"))))
            except (TypeError, ValueError, AttributeError):
                continue
            if end <= start:
                continue
            # v3.71（用户 m23596 第 5/8 条）：每段除了概率还带两个目标——
            # tr = 目标回复次数/天、tp = 目标回复概率（每条消息被回的概率 %）。
            # 动态调整按这两个目标自动改这一段的概率（见 state/band_tune.py）。
            out.append(
                (
                    max(0, min(48, start)),
                    max(0, min(48, end)),
                    max(0, min(100, value)),
                    _band_day_target(it.get("trw"), weekday, 100000)
                    or _band_target(it.get("tr"), 100000),
                    _band_day_target(it.get("tpw"), weekday, 100.0)
                    or _band_target(it.get("tp"), 100.0),
                )
            )
        out.sort()
        return out

    def _band_at(self, sid: str = "", now: Optional[float] = None):
        """当前时刻落在哪一段，返回那一段的触发概率（%）；没落进任何段返回 None。"""
        bands = self._band_list(sid, now)
        if not bands:
            return None
        local = time.localtime(time.time() if now is None else now)
        slot = local.tm_hour * 2 + (1 if local.tm_min >= 30 else 0)
        for start, end, value, _tr, _tp in bands:
            if start <= slot < end:
                return value
        return None

    def _band_info(self, sid: str = "", now: Optional[float] = None):
        """当前时刻落在哪一段，返回 (槽位起, 槽位止, 配置概率, 目标回复次数/天, 目标回复概率%)。

        v3.71（用户 m23596 第 5/8 条）：动态调整要知道「这一段的配置概率与目标」，
        只回一个概率不够用了，另开一个函数，_band_at 的对外口径保持不变。
        """
        bands = self._band_list(sid, now)
        if not bands:
            return None
        local = time.localtime(time.time() if now is None else now)
        slot = local.tm_hour * 2 + (1 if local.tm_min >= 30 else 0)
        for it in bands:
            if it[0] <= slot < it[1]:
                return it
        return None

    def _tune_kwargs(self, sid: str = "") -> dict:
        """调参这一套参数（结算时与判定时共用，别写两份）。

        v3.72（用户 m24260 第 9 条）：回看改成「周」，最少 4 周、默认 8 周；第 6 条：
        不再有「最少观察天数」，有数据就调。
        v3.84（用户 m04084 第 3 条）：调参间隔改成可配（adaptive_tune_minutes）。
        """
        try:
            gap = max(1, int(self._c("adaptive_tune_minutes", sid) or 5))
        except (TypeError, ValueError):
            gap = 5
        return {
            "step": self._c("adaptive_step", sid),
            "weekday_bucket": bool(self._c("adaptive_weekday_bucket", sid)),
            "weekday_window_days": max(4, min(12, int(self._c("adaptive_weekday_window_weeks", sid) or 8))) * 7,
            "week_days": max(7, int(self._c("stats_window_days", sid) or 7)),
            "cooldown": float(gap) * 60.0,
        }

    def _tune_weekday(self, sid: str = ""):
        """开了「使用星期数据」就返回今天周几（周一=0），否则 None。

        v3.84（用户 m04084 第 1 条）：调参结果按星期分开存，读的时候要按同一个桶找。
        """
        try:
            if not bool(self._c("adaptive_weekday_bucket", sid)):
                return None
            return int(time.localtime().tm_wday)
        except Exception:
            return None

    def _tune_tick(self, sid: str, info) -> None:
        """v3.84（用户 m04084 第 3 条）：判定的时候就给调参一次机会。

        以前只在「这一轮触发了而且结算了」才调：概率低的时候可能几十分钟才排上一次，
        段概率就迟迟上不来——越不触发越不调，越不调越不触发。现在每条消息判定时也试
        一次，间隔由 BandTuner 的 cooldown（调参间隔）挡；这里再加一层 60 秒的内存节流，
        免得没设目标的段每次都白扫一遍日志。
        """
        if self.ADAPTIVE_PAUSED or self.band_tune is None or info is None:
            return
        try:
            now = time.time()
            if now - float(self._tune_try_at.get(sid) or 0.0) < 60.0:
                return
            self._tune_try_at[sid] = now
            self.band_tune.observe(
                sid, self._band_list(sid), (info[0], info[1]), False,
                **self._tune_kwargs(sid),
            )
        except Exception:
            logger.exception("[multi-decision] 判定时调参失败（已忽略）")

    def _band_prob_now(self, sid: str = "", now: Optional[float] = None) -> float:
        """当前时刻落在曲线哪一段，返回那一段的触发概率（%）。

        动态调整模式下返回 BandTuner 调过的那份概率（没调过就用配置值）。
        """
        hit = self._band_info(sid, now)
        if hit is None:
            return 0.0
        if self._c("trigger_mode", sid) == "adaptive" and self.band_tune is not None:
            try:
                tuned = self.band_tune.prob(sid, hit[0], hit[1], v=hit[2],
                                           weekday=self._tune_weekday(sid))
                if tuned is not None:
                    return float(tuned)
            except Exception:
                logger.exception("[multi-decision] 读动态调整后的概率失败")
        return float(hit[2])

    def _phrase_hit(self, text: str, sid: str = "") -> bool:
        """整条消息就是清单里的某个短语 → 不算一次触发。

        清单 = 全局池 + 本群独立池（用户 m02693 第 4 条）：单群覆盖不再
        整份替换全局，只在全局后面追加。合并逻辑在 plugin._phrase_effective_items
        里，这里只管比对。
        """
        if not self._c("phrase_filter_enabled", sid):
            return False
        items = None
        try:
            pick = getattr(self.plugin, "_phrase_effective_items", None)
            if callable(pick):
                items = list(pick(sid) or [])
        except Exception:
            items = None
        if items is None:
            # 老路径：plugin 不支持合并时（比如单测里的桩），照旧读单群有效值
            try:
                raw = self._c("phrase_filter_list", sid)
                data = json.loads(raw) if isinstance(raw, str) else (raw or [])
            except Exception:
                return False
            items = list(data or [])
        norm = _norm_phrase(text)
        if not norm:
            return False
        for it in items:
            phrase = _norm_phrase(str(it))
            if phrase and norm == phrase:
                return True
        return False

    def _rhythm_sigma(self, sid: str) -> float:
        """节奏松紧：0 = 间隔恒定，65 = 正常，120 = 很随意（state/band_rhythm.py 的 sigma）。"""
        raw = self._c("adaptive_rhythm_sigma", sid)
        # 注意别用 `or 65`：0 是合法值（间隔恒定），falsy 兜底会让它永远吃不到。
        try:
            return 0.65 if raw in (None, "") else float(raw) / 100.0
        except (TypeError, ValueError):
            return 0.65

    def _rhythm_on(self, sid: str) -> bool:
        """节奏模式开没开（prob_pseudo）。动态调整不看它，那是强制开。"""
        return bool(self._c("prob_pseudo", sid))
    def _rhythm_slot(self, sid: str):
        """当前该记到节奏器的哪一段：曲线 / 动态调整按当前时段，概率模式固定 0-48。"""
        mode = self._c("trigger_mode", sid)
        if mode in ("bands", "adaptive"):
            info = self._band_info(sid)
            if info is not None:
                return (info[0], info[1])
        return (0, 48)

    def _rhythm_bump(self, sid: str, step: float) -> None:
        """Advance without rolling: half for filtered messages, one for references."""
        if self.band_rhythm is None:
            return
        mode = self._c("trigger_mode", sid)
        if mode == "adaptive" and self._bands_on(sid):
            pass
        elif not self._rhythm_on(sid):
            return
        try:
            slot = self._rhythm_slot(sid)
            self.band_rhythm.bump(sid, slot[0], slot[1], step)
        except Exception:
            logger.debug("[multi-decision] 记节奏进度失败（已忽略）", exc_info=True)

    def _rhythm_roll(self, sid: str, start: int, end: int, probability: float, force: bool = False):
        """节奏模式：按节奏器掷一次（state/band_rhythm.py）。

        v3.81（用户 m02645 图2）：换掉了 v3.30 的「伪随机兜底」——那套是连续没中就
        把概率往上抬，抬多少全是拍脑袋，实测触发率比设定高四成，动态调整那边追目标
        也追不准。所以概率模式 / 曲线模式 / 动态调整三种模式共用同一套（动态调整
        force=True）。

        v3.88（用户 m05012）：节奏器不再是「抽一个数、前几条概率全 0 地死等」，而是
        每条给一个递增的命中概率，最长只等 1.5 倍（p=10% 时 15 条）。长期平均仍是
        100/p 条，调参器那本账照旧。

        返回 None = 这次不用节奏器（关着，或节奏器不可用），调用方退回每条独立掷骰。
        """
        if not force and not self._rhythm_on(sid):
            return None
        if self.band_rhythm is None:
            return None
        try:
            return self.band_rhythm.roll(sid, start, end, probability, sigma=self._rhythm_sigma(sid))
        except Exception:
            logger.exception("[multi-decision] 节奏器判定失败，退回独立掷骰")
            return None

    @staticmethod
    def _rolled_prob(rolled, probability: float) -> float:
        """节奏器给的机会值（只作显示 / 记日志用）。

        v3.88：chance 可以是 0——松紧 0 时前 N-1 条就是不可能会中。原来写成
        float(rolled.get("chance") or probability)，0 被当成没给，页面于是显示
        设定的 10%，看着像「这一条有 10% 机会」其实根本没有。
        """
        try:
            chance = rolled.get("chance")
        except AttributeError:
            return float(probability)
        if chance is None:
            return float(probability)
        try:
            return float(chance)
        except (TypeError, ValueError):
            return float(probability)

    def _rest_ranges(self, sid: str = "") -> list:
        """曲线模式下被标成休息的段：[(起点槽位, 终点槽位), ...]，可以有好几段。

        v3.73（用户 m24640 第 5 条）：休息时段回到第一版的做法——标记直接写在
        time_bands 的段对象上（rest: true），在曲线上点那一段右上角的月亮开关。
        所以曲线模式不再读 band_rest_start / band_rest_end 那两个时间点。
        """
        try:
            raw = self._c("time_bands", sid)
        except Exception:
            return []
        if isinstance(raw, str):
            try:
                data = json.loads(raw) if raw.strip() else []
            except Exception:
                return []
        else:
            data = raw
        out = []
        for it in data or []:
            try:
                if not it.get("rest"):
                    continue
                start = int(it.get("s"))
                end = int(it.get("e"))
            except (TypeError, ValueError, AttributeError):
                continue
            start = max(0, min(48, start))
            end = max(0, min(48, end))
            if end <= start:
                continue
            out.append((start, end))
        out.sort()
        return out

    def _rest_cfg(self, sid: str = "") -> tuple:
        """当前模式该用哪一套休息时段：(开关, 开始, 结束, 概率)。

        v3.72（用户 m24260 第 2 条）：普通模式用 rest_*，曲线模式（含动态调整）另算。
        v3.73（用户 m24640 第 5 条）：曲线模式改成看段上的 rest 标记；这里给出的
        开始 / 结束只是第一段的显示值，判定请走 _in_rest_window（支持多段）。
        """
        if self._bands_on(sid):
            ranges = self._rest_ranges(sid)
            prob = self._c("band_rest_probability", sid)
            if not ranges:
                return (False, "", "", prob)
            return (True, _slot_hhmm(ranges[0][0]), _slot_hhmm(ranges[0][1]), prob)
        return (bool(self._c("rest_mode_enabled", sid)),
                self._c("rest_start", sid),
                self._c("rest_end", sid),
                self._c("rest_probability", sid))

    def _rest_probability(self, sid: str = "") -> float:
        """休息时段用的回复概率（当前模式那一套）。"""
        try:
            return max(0, min(100, float(self._rest_cfg(sid)[3])))
        except (TypeError, ValueError):
            return 0.0

    def _in_window(self, start_s, end_s, now: float) -> bool:
        """now 是否落在 start→end 的连续窗口里（可跨零点，两端相同视为没有）。"""
        try:
            start_h, start_m = [int(x) for x in str(start_s).split(":")]
            end_h, end_m = [int(x) for x in str(end_s).split(":")]
        except (TypeError, ValueError):
            return False
        start = start_h * 60 + start_m
        end = end_h * 60 + end_m
        if start == end:
            return False
        local = time.localtime(now)
        current = local.tm_hour * 60 + local.tm_min
        if start < end:
            return start <= current < end
        return current >= start or current < end

    def _in_rest_window(self, now: float, sid: str = "") -> bool:
        """现在算不算休息时段（按当前模式挑普通模式 / 曲线模式那一套配置）。

        v3.73（用户 m24640 第 5 条）：曲线模式的休息时段是段标记，可能有好几段，
        按半小时格逐段比对；普通模式仍是一个连续窗口（可跨零点）。
        """
        if self._bands_on(sid):
            ranges = self._rest_ranges(sid)
            if not ranges:
                return False
            local = time.localtime(now)
            slot = local.tm_hour * 2 + (1 if local.tm_min >= 30 else 0)
            for start, end in ranges:
                if start <= slot < end:
                    return True
            return False
        on, start_s, end_s, _prob = self._rest_cfg(sid)
        if not on:
            return False
        return self._in_window(start_s, end_s, now)

    # ------------------------------------------------------------------ 静默

    #: 用户 m04896 第 1 条：每个过滤项各自带「管前几条」。
    #: (开关键, 条数键, 标签)
    _SILENT_SKIP_RULES = (
        ("silent_skip_video_link", "silent_skip_video_link_count", "link"),
        ("silent_skip_short", "silent_skip_short_count", "short"),
        ("silent_skip_single_image", "silent_skip_single_image_count", "single_image"),
        ("silent_skip_single_sticker", "silent_skip_single_sticker_count", "single_sticker"),
        ("silent_skip_empty_forward", "silent_skip_empty_forward_count", "forward"),
        ("silent_skip_file_video", "silent_skip_file_video_count", "file_video"),
        # 用户 m22683：正文里 @ 了别人（不是机器人）也算没什么可接。
        ("silent_skip_at_other", "silent_skip_at_other_count", "at_other"),
    )

    def _silent_skip_rules(self, sid: str) -> list:
        """当前会话开着的过滤项，每项带「管前几条」（用户 m04896 第 1 条）。

        返回 [(标签, 条数)]；条数 0 表示不限条数（整批都按这个类型过滤）。
        """
        out = []
        # 用户 m04896 第 6 条：「丢弃文件视频」开着时「文件视频」这一项失效——
        # 设置页那边整行压暗、开关禁用、悬浮写「此选项失效」，这里也必须真跳过，
        # 否则带文字的文件消息照样进待发、照样被这条规则过滤掉，跟设置页说的对不上。
        skip_file_ctx = bool(self._c("file_skip_context", sid))
        for on_key, num_key, tag in self._SILENT_SKIP_RULES:
            if tag == "file_video" and skip_file_ctx:
                continue
            # 用户 m37349（任务 v41）：私聊去掉「艾特别人」静默过滤，群聊仍照原规则。
            if tag == "at_other" and _is_dm_sid(sid):
                continue
            if not self._c(on_key, sid):
                continue
            try:
                raw = self._c(num_key, sid)
                count = 1 if raw is None or raw == "" else int(raw)
            except Exception:
                count = 1
            out.append((tag, max(0, min(50, count))))
        return out

    def _silent_bot_names(self, sid: str) -> list:
        """这个会话里「叫到机器人」的所有写法，判「@ 了别人」用（用户 m22683）。

        认不出机器人自己叫什么就返回空——那样 has_at_other 一律不判，
        免得把 @bot 的消息全当成「@ 了别人」过滤掉。
        """
        win = getattr(self, "window", None)
        if win is None:
            return []
        try:
            own = getattr(win, "bot_own_name", None)
            if not callable(own) or not str(own(sid) or "").strip():
                return []
            return list(win.mention_names(sid) or [])
        except Exception:
            return []

    def _silent_short_len(self, sid: str) -> int:
        """短句算几个字以内（用户 m04896 第 3 条：默认 5）。"""
        try:
            raw = self._c("silent_skip_short_len", sid)
            short_len = 5 if raw is None or raw == "" else int(raw)
        except Exception:
            short_len = 5
        return max(1, min(50, short_len))

    @staticmethod
    def _silent_hit(rules, tags: set, idx: int) -> bool:
        """第 idx 条本身命中过滤：命中任一项、且还在那一项管的条数内。"""
        for tag, limit in rules:
            if tag not in tags:
                continue
            if limit <= 0 or idx < limit:
                return True
        return False

    @classmethod
    def _silent_filtered(cls, rules, tags_list, idx: int) -> bool:
        """待发里第 idx 条算不算被过滤掉（用户 m22343）。

        过滤只作用于**连续命中的前缀**：第一条命中过滤，第二条可以继续命中；
        第一条没命中，后面不管各自规则设几条都不再命中。所以第 idx 条被过滤，
        要求 0..idx 每一条都命中（各自按自己的条数上限）。
        """
        for i in range(0, idx + 1):
            if not cls._silent_hit(rules, tags_list[i], i):
                return False
        return True
    def _silent_hold(self, sid: str) -> bool:
        """待发里没有能接的话时，兜底不冒泡（用户 m02245 / m02652 / m03197 / m04896）。

        用户 m03197 的口径：类型过滤只作用于决策完之后的头几条；用户 m04896 第 1 条
        又把「头几条」拆成每项各管各的。这几条里命中已开启的过滤类型就不算「有内容」，
        超出条数的不再看类型、一律算有内容。所以「第一条是链接、第二条是正经话」
        照样兜底，只有「攒着的全是这几类」才不冒泡。
        用户 m22343 又补了一条：过滤只作用于连续命中的前缀——第一条没命中，
        后面不管各自规则设几条都不再命中。
        拿不准的时候一律按「有正文」处理——宁可多冒一次泡，也别把该接的话吞掉。
        """
        win = getattr(self, "window", None)
        if win is None:
            return False
        try:
            items = win.pending_of(sid)
        except Exception:
            return False
        rows = [it for it in (items or []) if isinstance(it, dict)
                and it.get("mark") not in ("reference", "blacklist", "bot")]
        if not rows:
            return bool(items)
        rules = self._silent_skip_rules(sid)
        if not rules:
            return False
        short_len = self._silent_short_len(sid)
        bot_names = self._silent_bot_names(sid)
        tags_list = [pending_tags(it, short_len, bot_names, self._self_ids(sid)) for it in rows]
        kept = 0
        for idx in range(len(rows)):
            if self._silent_filtered(rules, tags_list, idx):
                continue
            kept += 1
        return kept == 0

    def _silent_filtered_now(self, sid: str) -> bool:
        """刚进来的这一条是不是被静默过滤掉了（用户 m04896 第 7 条）。

        只看待发里的最后一条：前面几条的条数已经数过了，这里只回答「这一条本身
        算不算被过滤」——被过滤的消息不触发静默、也不触发决策。按前缀口径，
        前面只要有一条没命中，这一条就不算被过滤。
        """
        win = getattr(self, "window", None)
        if win is None:
            return False
        try:
            items = win.pending_of(sid)
        except Exception:
            return False
        rows = [it for it in (items or []) if isinstance(it, dict)
                and it.get("mark") not in ("reference", "blacklist", "bot")]
        if not rows:
            return False
        rules = self._silent_skip_rules(sid)
        if not rules:
            return False
        short_len = self._silent_short_len(sid)
        bot_names = self._silent_bot_names(sid)
        tags_list = [pending_tags(it, short_len, bot_names, self._self_ids(sid)) for it in rows]
        return self._silent_filtered(rules, tags_list, len(rows) - 1)

    def silent_eta(self, sid: str) -> dict:
        """静默 / 休兜 下一次会自动冒泡的绝对时刻（给左栏标签倒计时用）。

        返回 {kind: "silent"|"rest", at: epoch}；没有压着没消化的消息、会话正忙、
        或者对应兜底没开时返回空 dict（前端就不显示倒计时）。判定口径与
        _check_silent 保持一致，否则标签上的秒数会跟实际触发对不上。
        """
        st = self._states.get(sid)
        if st is None:
            return {}
        if self._c("session_enabled", sid) is False:
            self._drop_pending_round(st)
            return {}
        now = time.time()
        if not st.is_idle() or st.counter <= 0:
            return {}
        in_rest = self._in_rest_window(now, sid)
        if in_rest:
            if not self._c("rest_silent_enabled", sid):
                st.silent_armed_ts = 0.0
                return {}
            kind = "rest"
            need = max(1, int(self._c("rest_silent_minutes", sid) or 3)) * 60
        else:
            if not self._c("silent_trigger_enabled", sid):
                st.silent_armed_ts = 0.0
                return {}
            kind = "silent"
            # v4.28：静默分钟数也按群覆盖——以前这里读全局，群里单独调的
            # 分钟数只在设置页好看，实际还按全局走，倒计时和触发对不上。
            need = max(1, int(self._c("silent_trigger_minutes", sid) or 3)) * 60
        # v4.28（用户 m22969）：开关打开的那一刻重新起算。以前只按「上次消息 /
        # 上次触发」算，群已经安静很久的会话一开开关，倒计时立刻是 0 秒并马上
        # 冒泡，看着像没在倒数。打开开关时把这一刻钉进基准，就能看到完整倒数。
        if not st.silent_armed_ts:
            st.silent_armed_ts = now
        last = max(st.last_msg_ts, st.last_trigger_ts, st.last_silent_ts,
                   st.silent_armed_ts)
        # 用户 m02245：待发里只有链接 / 转发 / 图片时不冒泡，倒计时也别停在 0 秒。
        if self._silent_hold(sid):
            return {}
        return {"kind": kind, "at": float(last + need)}

    def start_silent_loop(self) -> None:
        """静默触发：长时间没人说话、buffer 里又攒着消息时，主动冒一次泡。

        M02：循环的生死只看插件总开关。以前这里还看两个全局兜底开关，
        全局关掉就根本不建任务，后面按 sid 取有效配置（_c(..., sid)）
        永远没机会跑——只给某个群打开兜底等于没开。
        """
        plugin = self.plugin
        if not plugin.enabled or not plugin.decision_enabled or self._closed:
            return
        task = self._silent_task
        if task is not None and not task.done():
            return  # 已经在跑，重复调用不重复建任务
        task = asyncio.create_task(self._silent_loop())
        self._silent_task = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        if plugin.silent_trigger_enabled or plugin.rest_silent_enabled:
            logger.info(
                f"[multi-decision] 静默兜底已开启：群安静 "
                f"{plugin.silent_trigger_minutes} 分钟后，把还压着没消化的消息补处理一次"
                f"（休息时段{'另有 ' + str(plugin.rest_silent_minutes) + ' 分钟兜底' if plugin.rest_silent_enabled else '不兜底'}）"
            )
        else:
            logger.info("[multi-decision] 静默巡检已启动：全局兜底关着，只对单独开启的会话生效")

    async def _silent_loop(self) -> None:
        interval = 30.0
        try:
            while not self._closed:
                await asyncio.sleep(interval)
                try:
                    self._check_silent()
                except Exception:
                    logger.exception("[multi-decision] 静默检查异常")
        except asyncio.CancelledError:
            raise

    def _check_silent(self) -> None:
        # M02：全局开关不在这里挡——每个会话的开关由下面的 _c(..., sid) 判定，
        # 全局关掉只是让没单独开过的会话落到默认值，不是让整轮巡检不跑。
        now = time.time()
        for sid, st in list(self._states.items()):
            if self._c("session_enabled", sid) is False:
                self._drop_pending_round(st)
                continue
            if not st.is_idle():
                continue
            # v3.31（用户 m48323 第 7 条）：静默兜底只补「还压着没消化的消息」，
            # counter 归零后不再重复冒泡——一次安静只冒一次，不是持续效果。
            if st.counter <= 0:
                continue
            # v3.33（用户 m51068 第 10 条）：休息时段单独一套兜底（默认不开）。
            # v3.39（用户本轮）：去掉「曲线没开」这个前提——曲线接管的是回复概率，
            # 不接管兜底窗口。曲线开着又落在设定时段里，仍按休息兜底补一次；
            # 其余时段照旧走普通静默兜底，没开曲线时行为完全不变。
            # v3.72（用户 m24260 第 2 条）：开关与时间点由 _in_rest_window 按模式挑
            in_rest = self._in_rest_window(now, sid)
            if in_rest:
                if not self._c("rest_silent_enabled", sid):
                    st.silent_armed_ts = 0.0
                    continue
                need = max(1, int(self._c("rest_silent_minutes", sid) or 3)) * 60
            else:
                if not self._c("silent_trigger_enabled", sid):
                    st.silent_armed_ts = 0.0
                    continue
                need = max(1, int(self._c("silent_trigger_minutes", sid) or 3)) * 60
            # v4.28（用户 m22969）：与 silent_eta 同一口径——开关刚打开就从这一刻
            # 重新数，不让「群已经安静很久」直接跳成 0 秒。
            if not st.silent_armed_ts:
                st.silent_armed_ts = now
                continue
            last = max(st.last_msg_ts, st.last_trigger_ts, st.last_silent_ts,
                       st.silent_armed_ts)
            if now - last < need:
                continue
            # 用户 m02245：待发里只有链接 / 转发 / 图片时不冒泡——没有能接的话。
            # 不写 last_silent_ts，等真有正文进来再按原节奏数。
            if self._silent_hold(sid):
                st.silent_hold_ts = now
                if now - float(getattr(st, "silent_hold_log_ts", 0.0) or 0.0) >= 600:
                    st.silent_hold_log_ts = now
                    logger.info(
                        f"[multi-decision] {sid} {'休息' if in_rest else '静默'} "
                        f"{int((now - last) / 60)} 分钟，但待发里只有链接/转发/图片，不冒泡"
                    )
                continue
            st.last_silent_ts = now
            # 用户 m11091 第 1 条：打勾。两套兜底分开记，前端按 kind 亮对应的勾。
            if in_rest:
                st.rest_fired_ts = now
            else:
                st.silent_fired_ts = now
            logger.info(
                f"[multi-decision] {sid} {'休息' if in_rest else '静默'} "
                f"{int((now - last) / 60)} 分钟，主动冒泡"
            )
            self._trigger(sid, "silent", st)

    # ------------------------------------------------------------------ 裁切缓冲

    def start_buffer_loop(self) -> None:
        """裁切缓冲巡检（v3.52 用户 m08226 第 7 条）。

        概率设得很低的群可能几十条消息都不触发请求，只按触发阈值走窗口会一直
        变长：又占 token 又没必要。这里 30 秒看一次，user 条数攒到「阈值 + 缓冲」
        （默认 60+10=70 条）就交给 window.maybe_trim 强制裁掉，不看最小裁切条数。
        用户 m11091 第 4/6 条：原来按含 bot 的总条数比 keep+buffer，四十来条就裁。
        """
        plugin = self.plugin
        if not plugin.enabled:
            return
        if plugin.window is None:
            return
        task = asyncio.create_task(self._buffer_loop())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _buffer_loop(self) -> None:
        try:
            ticks = 0
            while not self._closed:
                await asyncio.sleep(30.0)
                try:
                    self._check_buffer_trim()
                except Exception:
                    logger.exception("[multi-decision] 缓冲裁切巡检异常")
                # 用户 m14457 第 3 条：图片缓存以前只在「写一张新图」那一刻顺手裁
                # （window/manager.py 里只有 _store_cache / _cache_media_file 两个调用点），
                # 所以停机、没新消息的时候一张都不会清，天数线也就永远等不到执行——
                # 表现就是「停止工作期间图片清理没触发」。这里每 10 分钟自己巡检一次，
                # 规则跟写图时完全同一份（_prune_media_cache，按群组各自算）。
                ticks += 1
                if ticks % 20 == 0:
                    try:
                        await asyncio.to_thread(self._prune_media_cache_now)
                    except Exception:
                        logger.exception("[multi-decision] 图片缓存巡检异常")
        except asyncio.CancelledError:
            raise

    def _prune_media_cache_now(self) -> None:
        """按规则裁一次图片缓存（跟写图时同一个函数，不额外定标准）。"""
        try:
            from ..window import manager as _wm
            root = _wm._media_cache_root()
            if root:
                _wm._prune_media_cache(root)
        except Exception:
            logger.debug("[multi-decision] 图片缓存巡检失败", exc_info=True)

    def _check_buffer_trim(self) -> None:
        plugin = self.plugin
        if plugin.window is None:
            return
        for sid, st in list(self._states.items()):
            # 忙的时候别动窗口：这一轮请求可能正拿着它
            flow = self._input_flows.get(sid)
            if (not st.is_idle() or (flow is not None and
                    (flow.phase != "idle" or flow.lock.locked() or flow.admitting is not None))):
                continue
            # 用户 m26142 第 1 条：判了要回、回复还没跑完的这一轮也别动。
            if self._trim_deferred(sid):
                continue
            try:
                # 用户 m27528 第 1 条：待发堆到缓冲线、窗口却已经只剩保留条数时，
                # 先把待发并进窗口，否则 _trim_gate 那句「没有可裁余量就直接跳过」
                # 会让待发一路堆着（休息时段尤其明显）。
                self._fold_pending_pile(sid)
                plugin.window.maybe_trim(sid, trigger="buffer")
            except Exception:
                logger.exception(f"[multi-decision] {sid} 缓冲裁切失败（已忽略）")


    def _fold_pending_pile(self, sid: str) -> int:
        """At an idle hard line, make the admitted backlog eligible for the cut."""
        window = self.window
        if window is None or not self._c("window_enabled", sid):
            return 0
        keep, _, hard, smart = window.trim_limits(sid)
        if not window.pending_counted(sid) or window.trim_user_total(sid) < hard:
            return 0
        if not smart and window.size(sid) > keep:
            return 0  # Ordinary mode retains its existing pending budget behavior.
        return int(window.fold_pending(sid) or 0)

    # ------------------------------------------------------------------ 触发链


    def _trigger(self, sid: str, reason: str, st: SessionState, prob: float = 0.0,
                 msg_ts: Optional[int] = None, immediate: bool = False) -> None:
        plugin = self.plugin
        if self._c("session_enabled", sid) is False:
            self._drop_pending_round(st)
            return
        now = time.time()
        self.health["triggers"] += 1
        triggered_at = 0 if reason == _SUBAGENT_RETURN else st.counter
        st.last_trigger_count = triggered_at
        # 用户 m15045：概率/曲线模式要知道这轮是掷到多大点概率才中的；
        # 计数与自适应没有「概率」这回事，一律记 0。
        st.last_trigger_prob = float(prob or 0.0)
        if reason != _SUBAGENT_RETURN:
            st.counter = 0
        st.total_triggers += 1
        st.last_trigger_ts = now
        st.trigger_wall = now
        st.last_trigger_reason = reason
        # 用户 m05124 第 5 条：不等防抖的立即触发要在这里封口，_settle_input 收尾才放开。
        # 2026-12-02 反馈：防抖等待中的那几秒不算「已经开跑」——这时进来的消息要能
        # 正常接纳并参与同一轮，否则 7 秒防抖会被第二条消息当成「排队」跳过。
        # 真正开跑后由 _execute 的 busy / phase 闸门接管。

        # v3.44（用户本轮第 1 条）：抖动改成「开关 + 固定秒数」。
        # 开关默认关着——关着就立刻动，不再等；开了就固定等 jitter_seconds 秒
        # （以前是 random.uniform(0, N) 的随机等待，用户明确要固定秒数）。
        # 用户 m05124 第 5 条：必回（@ / 叫名字）这一路默认不等抖动——都被点名了还干等几秒，
        # 用户看到的就是「@ 完一秒多才动」。抖动只服务计数 / 概率那一路「攒一会儿再决定」。
        # 用户 m13212 后：这条改成设置项「必回不等防抖」，默认开；关掉就一起等。
        must_go = str(reason or "") in ("mention", "nickname")
        # 用户 m37349（任务 v41）：私聊不再读该开关，必回也照常按消息防抖等待；群聊仍按开关生效。
        if _is_dm_sid(sid):
            skip_must = False
        else:
            _skip_raw = self._c("jitter_skip_must_go", sid)
            skip_must = True if _skip_raw is None else bool(_skip_raw)
        jitter_on = bool(self._c("jitter_enabled", sid)) and not immediate and not (must_go and skip_must)
        jitter = max(0, self._c("jitter_seconds", sid)) if jitter_on else 0
        # 用户 m05427 / m05583：抖动是「固定 S 秒；这 S 秒里又攒够一次触发，就再叠 S 秒」（7 → 14 → 21 …）。
        # 以前每来一次触发都把 deadline 推回「现在 + S」，看起来永远只等 S 秒，用户要的是叠加。
        # 用户 m05691 第 3 条：叠几跳改成配置项「防抖上限轮次」，默认 3 次（7+7+7）——到顶就不再往后拖。
        try:
            rounds = int(self._c("jitter_max_rounds", sid))
        except Exception:
            rounds = 3
        rounds = max(1, min(20, rounds))
        if not jitter_on:
            st.round_claimed = now
            st.debounce_first = now
            st.debounce_jitter = 0.0
            st.debounce_spent = 0.0
            st.debounce_deadline = now
        else:
            # 防抖轮不提前封口：让等待期内的新消息照常进 flow.ready，
            # 再次触发时按下面的叠加规则把 deadline 往后推。
            st.round_claimed = 0.0
            if st.debounce_first <= 0:
                st.debounce_first = now
                st.debounce_jitter = 0.0
            # 用户 m11301 纠正：等待期内再次触发要「刷新」为现在 + jitter（第 5 秒触发就等到第 12 秒），
            # 不是把 jitter 硬叠成 2 倍。总等待仍以 first + jitter * rounds 封顶，避免一直有人说话时无限拖。
            st.debounce_deadline = min(now + jitter, st.debounce_first + jitter * rounds)
            st.debounce_jitter = max(0.0, st.debounce_deadline - st.debounce_first)
        jitter_text = f"{int(jitter)}s" if jitter_on else ("必回不等" if (must_go and not _is_dm_sid(sid)) else "关")

        task = st.debounce_task
        if task is None or task.done():
            task = asyncio.create_task(self._debounce_loop(sid))
            st.debounce_task = task
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            logger.info(
                f"[multi-decision] {sid} 触发 reason={reason} "
                f"抖动 {jitter_text} " + ("计数保留" if reason == _SUBAGENT_RETURN else "计数清零")
            )
        else:
            logger.debug(f"[multi-decision] {sid} 抖动计时器重置 reason={reason}")

        # 触发本身也要留痕：靠这条看出「这轮是被什么点起来的」（统计只读 reason）
        self._write_log(
            sid, "trigger",
            extra={"reason": reason, "message_logged": True},
            msg_ts=msg_ts,
        )

    async def _debounce_loop(self, sid: str) -> None:
        """等安静 S 秒；期间再有触发会推迟 deadline，最终只跑一轮。

        注意 ``_execute`` 内部是 await，这期间可能又有消息触发、把 deadline
        重新设成未来时刻。所以执行完必须回头再看一眼 deadline —— 只看一次就
        return 会留下一个没人消费的 deadline，而 is_idle() 判的是
        ``debounce_deadline <= 0``，从此恒为 False，窗口再也不裁、静默也不触发。
        """
        try:
            while not self._closed:
                st = self._states.get(sid)
                if st is None:
                    return
                delay = st.debounce_deadline - time.time()
                if delay > 0:
                    await asyncio.sleep(min(delay, 1.0))
                    continue
                if self._c("session_enabled", sid) is False:
                    self._drop_pending_round(st)
                    return
                st.debounce_deadline = 0.0
                # 用户 m05453：抖动到这一刻就结束了，把「真的等了几秒」量下来。
                # 后面排队与准备的时间不算抖动（那是决策 / 回复那两段的事）。
                if st.debounce_first > 0:
                    st.debounce_spent = max(0.0, time.time() - st.debounce_first)
                await self._execute(sid)
                if self._closed:
                    return
                st = self._states.get(sid)
                if st is None:
                    return
                if st.debounce_deadline <= 0:
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(f"[multi-decision] 抖动任务异常 sid={sid}")

    def _trim_deferred(self, sid: str) -> bool:
        """这一轮是不是「判了要回、回复还没跑完」，那就先别裁窗口。

        用户 m26142 第 1 条。超过 _TRIM_AFTER_TTL 秒没等到收束，就当作没收束，
        裁切照常走（宁可早裁一次，也别把某个群的裁切永久关掉）。
        """
        try:
            at = float(self._trim_after.get(sid, 0.0) or 0.0)
        except Exception:
            return False
        if not at:
            return False
        if time.time() - at < _TRIM_AFTER_TTL:
            return True
        self._trim_after.pop(sid, None)
        return False

    def round_trigger_at(self, sid: str) -> float:
        """取走这一轮的触发墙钟（没有就返回 0）。

        v3.51（用户 m07385 第 7 条）：一次请求只消费一次 —— 同一轮里若因为工具调用
        又起了第二次 LLM 请求，第二次拿不到触发时刻，就退回按它自己的开始时间算，
        免得把前面那次请求的时间重复算进「触发 → 结束」。
        """
        try:
            return float(self._round_trigger_at.pop(normalize_sid(sid), 0.0) or 0.0)
        except Exception:
            return 0.0

    def round_jitter_at(self, sid: str) -> float:
        """取走这一轮抖动实际等了几秒（用户 m05453：记录页「防抖」那一格只放这个）。"""
        try:
            return float(self._round_jitter.pop(normalize_sid(sid), 0.0) or 0.0)
        except Exception:
            return 0.0

    def round_decision_at(self, sid: str) -> float:
        """取走这一轮决策花了多久（判要回才有，回复记录里单独写一段）。"""
        try:
            return float(self._round_decision.pop(normalize_sid(sid), 0.0) or 0.0)
        except Exception:
            return 0.0

    def _retry_status(self, sid: str, root: str, status: str) -> None:
        if self.retry_history is not None and root:
            self.retry_history.status(sid, root, status)

    def watchdog_retry_status(self) -> Optional[dict]:
        """最近一次看门狗强制释放那一轮，后来到底补回来没有（健康条用）。

        attempts：这一轮**真正投出去过**的重试次数（每投递一次 +1，不是「最多重试几次」）；
        succeeded：最后一次重试是否结算成功；True 也可能是「看门狗放掉之后由后面某一轮
        接续答上的」，那时 recovered_by 写明是哪一轮 event_id；
        None：还没有结论（重试排着队 / 正跑着，或链被新消息撤掉且还没人接上）。
        """
        wd = self._watchdog_last or {}
        if not wd:
            return None
        sid = str(wd.get("sid") or "")
        root = str(wd.get("root_event_id") or "")
        attempts = max(0, int(wd.get("attempts") or 0))
        status = "unknown"
        succeeded = None
        if self.retry_history is not None and root:
            try:
                summary = self.retry_history.summary(sid, root)
            except Exception:
                summary = None
            if summary:
                attempts = max(0, int(summary.get("attempts") or 0))
                status = str(summary.get("status") or "unknown")
                succeeded = summary.get("succeeded")
        recovered_by = str(wd.get("recovered_by") or "")
        if succeeded is None and recovered_by:
            succeeded = True
        outcome = "success" if succeeded is True else "failed" if succeeded is False else "pending"
        ts = float(wd.get("ts") or 0.0)
        return {
            "sid": sid,
            "root_event_id": root,
            "ts": ts,
            "ago": int(time.time() - ts) if ts > 0 else -1,
            "attempts": attempts,
            "status": status,
            "succeeded": succeeded,
            "outcome": outcome,
            "retry_event_id": str(wd.get("retry_event_id") or ""),
            "recovered_by": recovered_by,
            "recovered_ts": float(wd.get("recovered_ts") or 0.0),
        }

    def _note_watchdog_retry_round(self, sid: str, eid: str) -> None:
        """记一下这一轮是不是「看门狗放掉那一轮」的重试轮（健康条要指着它看结果）。

        请求记录一律不改：重试轮自己落自己那份记录，次数与成败由 retry_history 持久化，
        展示时在 main.py 里只读拼接出 retry_outcome（用户 2026-10-24 图4/图5）。
        """
        wd = self._watchdog_last or {}
        if not wd or wd.get("sid") != sid:
            return
        root = self._round_roots.get((sid, eid), eid)
        if root and root == str(wd.get("root_event_id") or "") and eid != root:
            wd["retry_event_id"] = eid

    def _note_watchdog_recovery(self, sid: str, eid: str, replied: bool) -> None:
        """看门狗那一轮没靠重试补回来时，后面某轮把话接上了也算它成功。

        线上 16:21 那轮被放掉，重试排上以后又被新消息撤掉（链状态 cancelled），
        16:26 新的一轮正常回了。健康条要是只认 retry_history，就一直显示未知。
        """
        if not replied:
            return
        wd = self._watchdog_last or {}
        if not wd or not wd.get("root_event_id") or wd.get("recovered_by"):
            return
        if wd.get("sid") != sid or str(wd.get("root_event_id")) == eid:
            return
        if self.retry_history is not None:
            try:
                summary = self.retry_history.summary(sid, str(wd.get("root_event_id")))
            except Exception:
                summary = None
            if summary and summary.get("succeeded") is True:
                return  # 重试轮自己补回来了，不用记接续
        ts = float(wd.get("ts") or 0.0)
        if ts > 0 and (time.time() - ts) > WATCHDOG_RECOVER_SECONDS:
            return  # 隔太久的回复跟那一轮无关
        wd["recovered_by"] = eid
        wd["recovered_ts"] = time.time()

    def _record_retry_error(self, sid: str, eid: str) -> None:
        if (sid, eid) in self._cleared_retry_rounds:
            return
        root = self._round_roots.get((sid, eid), eid)
        if root and eid:
            self._retry_roots[sid] = root
            if self.retry_history is not None:
                self.retry_history.error(sid, root, eid)

    def _bind_retry_round(self, sid: str, eid: str, event) -> None:
        # The host passes replay.message objects into batch.messages verbatim.
        # Event attributes are NOT propagated by publish_buffered_messages.
        messages = list(getattr(event, "messages", None) or [])
        if not messages and getattr(event, "message", None) is not None:
            messages = [event.message]
        links = []
        for msg in messages:
            extra = getattr(msg, "extra", None)
            links.append(extra.get(RETRY_META) if isinstance(extra, dict) else None)
        link = links[0] if links else None
        linked = False
        if (isinstance(link, dict) and all(x == link for x in links)
                and link.get("sid") == sid and self.retry_history is not None
                and self._retry_roots.get(sid) == link.get("root_event_id")):
            linked = self.retry_history.bind(sid, link.get("root_event_id"),
                                               link.get("attempt_token"), eid)
        if linked:
            root = link["root_event_id"]
        else:
            # A fresh request is never retrospectively claimed by a previous error.
            self._reply_order_proofs.pop(sid, None)
            old_root = self._retry_roots.pop(sid, "")
            self._retry_status(sid, old_root, "cancelled")
            st = self.state(sid)
            st.retry_at = 0.0
            st.retry_count = 0
            self._cancel_retry(sid)
            root = eid
        if eid:
            self._round_roots[(sid, eid)] = root

    @staticmethod
    def _tag_retry_events(sid: str, root: str, token: str, events: list) -> list:
        replays = []
        for event in events:
            replay = copy.copy(event)
            replay.message = copy.copy(event.message)
            replay.message.extra = dict(getattr(event.message, "extra", None) or {})
            replay.message.extra[RETRY_META] = {"sid": sid, "root_event_id": root,
                                                 "attempt_token": token}
            replays.append(replay)
        return replays

    def _capture_retry_events(self, sid: str, event) -> None:
        """Freeze the actual failed batch, not the latest arriving chat message."""
        messages = list(getattr(event, "messages", None) or [])
        if not messages:
            self._retry_events[sid] = [event] if getattr(event, "message", None) is not None else []
            return
        template = self._last_events.get(sid) or event
        events = []
        for message in messages:
            replay = copy.copy(template)
            replay.message = message
            replay.session = event.session
            for attr in ("adapter", "supported_elements"):
                if hasattr(event, attr):
                    setattr(replay, attr, getattr(event, attr))
            events.append(replay)
        self._retry_events[sid] = events

    #: 触发器模板寄存在 core 包上（用户 m00954）。_last_events 只活在插件实例里，
    #: 一次热重载就清空；定时轮没有新消息，全靠这个模板伪造一次「有事件」的投递。
    #: 2026-11-03 20:14:55 那轮就是重载后模板丢了：判了要回、投递失败、
    #: 5 秒后的重试也没有事件，静默取消。
    #: 一开始是挂在会话缓冲上的，实测热重载会换一批 SessionBuffer 实例，
    #: 挂上去的属性跟着没了；core 包是进程级的，插件重载不会重新 import 它。
    _BAG_ATTR = "_md_trigger_bag"

    def _trigger_bag(self):
        """进程级的模板寄存处：core 包上的一个 dict，插件重载后还在。"""
        try:
            import core
        except Exception:
            return None
        bag = getattr(core, self._BAG_ATTR, None)
        if isinstance(bag, dict):
            return bag
        bag = {}
        try:
            setattr(core, self._BAG_ATTR, bag)
        except Exception:
            return None
        return bag

    def _stash_trigger(self, sid: str, event) -> None:
        """把这一轮的事件寄存起来，热重载之后 _trigger_event 还能取回来。"""
        bag = self._trigger_bag()
        if bag is None:
            return
        bag[sid] = event
        if len(bag) > 200:
            for key in list(bag)[:len(bag) - 200]:
                bag.pop(key, None)
        # 每个会话每个进程记一次；重载后取回来会另打一条
        logged = getattr(self, "_stash_logged", None)
        if not isinstance(logged, set):
            logged = self._stash_logged = set()
        if sid not in logged:
            logged.add(sid)
            logger.info("[multi-decision] %s 触发器模板已寄存（%s）",
                        sid, type(event).__name__)

    def _trigger_event(self, sid: str):
        """定时轮拿来伪造投递的「上一条事件」：先看内存，再看进程级寄存处。"""
        event = self._last_events.get(sid)
        if event is not None:
            return event
        bag = self._trigger_bag()
        event = bag.get(sid) if bag else None
        if event is None or getattr(event, "session", None) is None:
            return None
        # 取回来的模板还绑着框架的会话，内存里补一份，后面几轮不用再翻寄存处
        self._last_events[sid] = event
        logger.info("[multi-decision] %s 触发器模板从寄存处取回（插件重载过）", sid)
        return event

    def rehydrate_triggers(self) -> int:
        """插件重载后，把寄存处里的触发器模板接回内存（用户 m00954）。

        不接也能自愈——第一轮真消息进来就会重新寄存一份；接上的好处是重载后
        紧接着的静默轮也有触发器可用，不必等有新消息才回。
        """
        back = 0
        for sid in list(self._states or ()):
            try:
                if self._last_events.get(sid) is not None:
                    continue
                if self._trigger_event(sid) is not None:
                    back += 1
            except Exception:
                logger.debug("[multi-decision] %s 接回触发器模板失败", sid, exc_info=True)
        if back:
            logger.info("[multi-decision] 从寄存处接回 %s 个会话的触发器模板（插件重载过）", back)
        return back

    def _note_delivery_failed(self, sid: str, error: str) -> None:
        """投递失败要落进请求记录里（用户 m00954）。

        决策快照在投递之前就写好了，那一份记不到后面的投递失败——20:14:55
        的记录 failed=false、error 空，看着像「正常但没回」。这里把它补成失败。
        """
        marker = getattr(self.request_log, "mark_delivery_failed", None)
        if not callable(marker):
            return
        try:
            marker(sid, error)
        except Exception:
            logger.exception("[multi-decision] 投递失败回填请求记录异常（已吞掉）")

    def _reply_model_clients(self, sid: str, *, event=None, preview=False, default=None) -> list:
        """每次只交给框架一个客户端，工具步骤沿用它，整轮结算时才推进队列。"""
        ctx = getattr(self.plugin, "ctx", None)
        if not preview:
            self._reply_effort[sid] = ""
            self._reply_choices.pop(sid, None)
            self._reply_retry_next.pop(sid, None)
        if ctx is None:
            return []

        def get(key, fallback):
            value = self._c(key, sid)
            return fallback if value is None else value

        def identity(key):
            return key or client_identity(default)

        plan = plan_for(self.plugin, "reply", sid, get, identity, preview=preview)
        forced = not preview and self._reply_force_fallback.pop(sid, False)
        order = plan.order
        if forced and plan.switch and len(order) > 1 and order[0].index == 1:
            order = order[1:] + order[:1]
        if not order:
            raise NoReplyModel("本轮回复模型均在冷却中，未提交给框架")
        for index, slot in enumerate(order):
            if not slot.key:
                # 未点名时宿主依据持久化会话取默认模型，不能用全局值代替。
                if not preview and default is not None:
                    self._reply_choices[sid] = (plan, slot)
                    self._reply_effort[sid] = slot.effort
                    if slot.effort:
                        return [_effort_client(default, slot.effort)]
                return []
            try:
                client = ctx.get_llm_client(slot.key)
            except Exception as exc:
                logger.warning("[multi-decision] 取回复模型失败（%s）：%s", slot.key, exc)
                client = None
            if client is None:
                continue
            if index and event is not None:
                event._mdp_reply_model_reason = ("备用模型不可用，改用主模型" if slot.index == 1
                                                 else "前序模型不可用，改用备用模型")
            if not preview:
                self._reply_choices[sid] = (plan, slot)
                self._reply_effort[sid] = slot.effort
                try:
                    self.plugin.apply_reply_provider_timeout(client, sid)
                except Exception:
                    logger.debug("[multi-decision] 按会话同步回复模型超时失败", exc_info=True)
            return [_effort_client(client, slot.effort)]

        # 配置失效（并非一次真实的请求错误）仍按旧规则交还框架；不能绕过冷却。
        if any(not plan.available(slot) for slot in plan.slots):
            raise NoReplyModel("剩余回复模型不可用，其他模型仍在冷却中")
        backup = str(get("reply_fallback_model", "") or "").strip()
        reason = ("失败切换已关闭" if not plan.switch else "未配置备用模型" if not backup
                  else "备用模型与主模型相同" if backup == plan.slots[0].key else "备用模型也不可用")
        if event is not None:
            event._mdp_reply_model_reason = f"主模型不可用，{reason}，交给框架选择模型"
        return []

    async def _reply_default(self, sid, raw_sid):
        """只读会话快照，不新建会话、不拉取聊天内容。"""
        if self._c("reply_model", sid) or self._c("reply_fallback_model", sid):
            return None
        ctx = self.ctx
        mgr = getattr(ctx, "session_mgr", None) or getattr(ctx, "session_manager", None)
        load = getattr(mgr, "get_session", None)
        # 旧框架有时仅在请求装配阶段才知道会话模型。无会话感知接口时不能猜全局。
        if not compat.has_session_llm() or not callable(load):
            return None
        try:
            flags = {"include_content": False} if compat.accepts_kwarg(load, "include_content") else {}
            session = await load(raw_sid, **flags)
        except Exception:
            logger.debug("[multi-decision] 取会话默认模型失败，交由宿主选模", exc_info=True)
            return None
        return compat.default_llm_client(ctx, session)[0] if session is not None else None

    def _apply_reply_models(self, sid: str, event, *, default=None) -> None:
        try:
            clients = self._reply_model_clients(sid, event=event, default=default)
            event._mdp_reply_effort = self._reply_effort.get(sid, "")
            if clients:
                event.model_group = clients
        except NoReplyModel:
            self._stop_reply_event(event)
            raise
        except Exception:
            logger.exception("[multi-decision] 回复模型选择异常（这一轮用框架默认模型）")

    async def adopt_foreign_batch(self, event) -> None:
        """别的插件 force 触发的批次（如生图插件的结果通知）也按本插件的回复模型来。

        这类插件自己把消息事件 trigger(force=True) 发布出去，进不了本插件的待发
        （事件已被锁成 trigger，buffer 改不动），框架就直接按批次起回复——那条路
        不会读本插件设置的回复模型顺序，只能用框架默认模型。这里在批次送进请求装配
        之前把回复模型挂上去，只认本插件管着、且还没人挂过模型的批次。
        """
        try:
            if not self.plugin.enabled or not self.plugin.decision_enabled:
                return
            if getattr(event, "model_group", None):
                return
            sid = normalize_sid(getattr(event, "sid", "") or "")
            if not sid or self._c("session_enabled", sid) is False:
                return
            raw = str(getattr(getattr(event, "session", None), "sid", "") or "")
            default = await self._reply_default(sid, raw)
            self._apply_reply_models(sid, event, default=default)
            _mg = getattr(event, "model_group", None) or []
            if _mg:
                def _label(_c):
                    if isinstance(_c, str):
                        return _c
                    _name = self._model_name_of(_c)
                    _prov = self._provider_name_of(_c)
                    if not _name:
                        _name = str(getattr(_c, "model_name", "") or "").strip()
                    if not _prov:
                        _prov = str(getattr(_c, "provider_name", "") or "").strip()
                    if _name or _prov:
                        return f"{_name}（{_prov}）" if _name and _prov else (_name or _prov)
                    return str(getattr(_c, "model_id", "") or type(_c).__name__)

                logger.info("[multi-decision] %s 外部触发的批次已挂本插件回复模型：%s", sid,
                            [_label(_c) for _c in _mg[:4]])
        except NoReplyModel:
            logger.info("[multi-decision] %s 别的插件触发的一轮没有可用回复模型，本轮不回复", getattr(event, "sid", ""))
        except Exception:
            logger.exception("[multi-decision] 给外部触发的批次挂回复模型失败（沿用框架默认）")

    def _note_reply_model_result(self, sid: str, ok: bool, *, exhausted=False) -> None:
        choice = self._reply_choices.pop(sid, None)
        self._reply_retry_next.pop(sid, None)
        if ok:
            if choice:
                plan, slot = choice
                plan.success(slot)
            self._reply_fail_streak.pop(sid, None)
            self._reply_failed_key.pop(sid, None)
            self._reply_force_fallback.pop(sid, None)
            return
        if not choice or self._round_partial.get(sid):
            # QQ 已送出一部分，附件发送故障不应让其他群的正常模型停用。
            return
        plan, slot = choice
        if self._reply_failed_key.get(sid) != slot.identity:
            self._reply_fail_streak[sid] = 0
        self._reply_failed_key[sid] = slot.identity
        streak = self._reply_fail_streak[sid] = self._reply_fail_streak.get(sid, 0) + 1
        # 首选至多重试一次再换；零次重试时直接切。单模型按原重试次数。
        retries = max(0, int(self._c("retry_max", sid) or 0))
        if float(self._c("retry_delay", sid) or 0) <= 0:
            retries = 0
        st = self.state(sid)
        tries = retries + 1
        if plan.switch and len(plan.slots) > 1:
            tries = min(2, tries) if slot == plan.order[0] and (plan.rotate or slot.index == 1) else 1
            if st.retry_count and streak == 1:
                tries = 1
        if not exhausted and streak < tries and st.retry_count < retries:
            self._reply_retry_next[sid] = True
            return
        plan.failure(slot)
        self._reply_retry_next[sid] = plan.switch and any(
            candidate != slot and plan.available(candidate) for candidate in plan.order)

    async def _with_reply_publication(self, sid, operation):
        flow = self._input_flow(sid)
        epoch = flow.epoch

        async def claim(event):
            # Only the real batch from our filtered flush belongs to this attempt.
            if not isinstance(getattr(event, "messages", None), list):
                return
            if normalize_sid(getattr(event, "sid", "")) != sid:
                return
            st = self.state(sid)
            if self._closed or flow.epoch != epoch or flow.phase != "active" or not st.busy:
                self._stop_reply_event(event)
                raise asyncio.CancelledError("reply publication is no longer active")
            eid = str(getattr(event, "event_id", "") or "")
            if not eid or (sid, eid) in self._settled_rounds:
                self._stop_reply_event(event)
                raise asyncio.CancelledError("reply publication has no active identity")
            if self._active_rounds.get(sid) != eid:
                self._bind_retry_round(sid, eid, event)
                st.last_error = ""
                st.last_error_at = 0.0
                self._round_sent.pop(sid, None)
                self._round_sent_ids.pop(sid, None)
                self._round_partial.pop(sid, None)
                self._round_sent_texts.pop(sid, None)
            self._active_rounds[sid] = eid
            flow.event_id = eid
            # 用户 m06995 第 2 项：回复模型 / 备用模型在这里挂上去——这是框架真正
            # 拿去跑 agent 的那个批次事件，晚一步 request.py 就已经取过 model_group 了。
            default = await self._reply_default(sid, event.sid)
            if self._closed or flow.epoch != epoch or flow.phase != "active" or not st.busy:
                self._stop_reply_event(event)
                raise asyncio.CancelledError("reply discarded while resolving default model")
            self._apply_reply_models(sid, event, default=default)
            self._capture_retry_events(sid, event)
            self._bind_reply_attempt(sid, eid, epoch, event, None, claim_task=False)
            if asyncio.get_running_loop().time() >= self._reply_attempts[sid].deadline:
                async with flow.lock:
                    if flow.epoch == epoch and flow.phase == "active":
                        # wait_for runs publication in a child of flow.runner. Let
                        # its cancellation propagate after timeout cleanup finishes.
                        await self._expire_reply_locked(sid, flow, st, cancel_runner=False)
                raise asyncio.CancelledError("reply publication exceeded its deadline")
            return True

        token = REPLY_PUBLICATION.set(claim)
        try:
            return await operation
        finally:
            REPLY_PUBLICATION.reset(token)

    async def _flush_guarded(self, raw_sid: str, filter_fn, sid: str) -> bool:
        """把「交给框架跑 agent」这一步加上上限（v4.63，用户 m36670）。

        2026-10-31 17:54 那一轮判了要回，之后插件 2 分钟里一条日志都没打、也没有
        任何请求记录，直到 17:56 热重载把这一轮掐掉——表现就是 flush 卡在框架里，
        或者返回了个空。卡住和返回空现在都算失败：打日志、记 last_error、按失败
        走重试，不再无声无息地丢掉整轮。
        """
        timeout = 30.0
        try:
            return bool(await self._with_reply_publication(sid, asyncio.wait_for(
                self._reply_publication.flush(raw_sid, filter_fn=filter_fn),
                timeout=timeout)))
        except asyncio.TimeoutError:
            logger.warning(
                "[multi-decision] %s 投递超时：%.0f 秒没回来，按失败处理", sid, timeout)
            return False

    async def _publish_retry(self, raw_sid: str, events: list) -> bool:
        """Use the public buffer/filtered-flush contract without stealing new work."""
        flush = self.ctx.flush_session_messages
        # Older hosts exposed extra_event; inspect before calling, never replay
        # a call after TypeError since publication may already have side effects.
        if len(events) == 1 and compat.accepts_kwarg(flush, "extra_event"):
            return await self._with_reply_publication(normalize_sid(raw_sid),
                self._reply_publication.flush(raw_sid, extra_event=events[0]))
        buffer = self.ctx.get_buffer(raw_sid)
        replays = [copy.copy(event) for event in events]
        identities = {id(event) for event in replays}
        selected = lambda event: id(event) in identities
        async with buffer.lock:
            for event in replays:
                buffer.add(event)
        try:
            return await self._with_reply_publication(normalize_sid(raw_sid),
                self._reply_publication.flush(raw_sid, filter_fn=selected))
        finally:
            # On failed/empty publication remove only our injected events.
            # Real hosts drain these on success; concurrent new messages stay.
            async with buffer.lock:
                drain = getattr(buffer, "flush", None)
                if callable(drain):
                    drain(filter_fn=selected)

    async def _discard_subagent_input(self, sid, flow) -> None:
        events = [flow.subagent_notice, *flow.active, *(ev for ev, _ in flow.deferred)]
        flow.subagent_notice = None
        for event in events:
            if _is_subagent_return(getattr(event, "message", None)):
                event.stop()
                await self._discard_active_input(sid, [event])

    @staticmethod
    def _input_selector(events):
        originals = tuple(events)
        mids = set()
        for ev in events:
            message = getattr(ev, "message", None)
            if _is_subagent_return(message):
                continue  # Native notices share the same synthetic message ID.
            mid = getattr(message, "message_id", None)
            if mid is not None and str(mid):
                mids.add(str(mid))
        def selected(ev):
            if any(ev is original for original in originals):
                return True
            message = getattr(ev, "message", None)
            mid = getattr(message, "message_id", None)
            return not _is_subagent_return(message) and mid is not None and str(mid) in mids
        return selected

    def _input_raw_sid(self, sid: str, events) -> str:
        for event in events:
            if _is_subagent_return(getattr(event, "message", None)):
                # A normalized ID can be shared by different host adapters.
                return event.session.sid
        return self._raw_sids.get(sid) or sid

    @staticmethod
    def _buffer_events(buffer):
        """Read published host buffers without pop/add or assumptions about test .items."""
        for owner in (buffer, getattr(buffer, "buf", None)):
            if owner is None:
                continue
            for name in ("items", "buffer"):
                events = getattr(owner, name, None)
                if isinstance(events, (list, tuple, deque)):
                    return list(events)
        return None

    async def _wait_input_buffered(self, sid, flow, epoch) -> str:
        """等「这一轮要回的那批消息」真的进缓冲区：ok 走 / timeout 等超了 / stale 这轮已作废。

        用户 m38360：这里以前只靠看门狗兜底——那一批要是被别处先拿走（上一轮
        结算时清掉，或宿主压根没提交），就每 10 毫秒看一次地等到 200 秒被掐，
        这期间一条请求都没发出去，记录里也一个字都不留。给它自己的截止时间，
        等不到就当作「这轮没有可投递的输入」立刻收场，不再白占一整轮。
        """
        # buffer(force=True) chooses policy; the host may add AFTER this hook
        # returns and may yield before doing so. Do not copy/re-buffer the event.
        await asyncio.sleep(0)
        getter = getattr(self.ctx, "get_buffer", None)
        if not callable(getter) or not flow.active:
            return "ok"
        buffer = getter(self._input_raw_sid(sid, flow.active))
        loop = asyncio.get_running_loop()
        try:
            limit = max(0.0, float(getattr(self, "_WAIT_INPUT_LIMIT", 15.0)))
        except (TypeError, ValueError):
            limit = 15.0
        deadline = loop.time() + limit
        while not self._closed and flow.epoch == epoch and flow.phase == "active":
            async with buffer.lock:
                current = self._buffer_events(buffer)
            if current is None or all(any(self._input_selector([ev])(item)
                                         for item in current) for ev in flow.active):
                return "ok"
            if loop.time() >= deadline:
                logger.warning(
                    "[multi-decision] %s 等了 %.0f 秒，本轮要回的 %d 条还没进缓冲区，"
                    "这一轮不再等", sid, limit, len(flow.active))
                return "timeout"
            await asyncio.sleep(0.01)  # watchdog bounds a host that never commits
        return "stale"

    async def _abort_wait_timeout(self, sid, flow, epoch) -> None:
        """「等消息就绪」超时：先留一条失败记录，再把这一轮干净收掉（用户 m38360）。

        为什么单独写一条：这时请求还没发出去，event_id 是空的，决策也还没开始
        （pending_decision 为空），_expire_reply_locked 那两条记失败的路都走不到。
        不补这一条，这一轮在请求记录、账本、决策记录里全都查不到。
        """
        st = self._states.get(sid)
        if st is not None:
            waiting = len(flow.active or ())
            try:
                limit = max(0.0, float(getattr(self, "_WAIT_INPUT_LIMIT", 15.0)))
            except (TypeError, ValueError):
                limit = 15.0
            st.last_error = ("等消息就绪超过 %g 秒：这一轮要回的 %d 条一直没进缓冲区，"
                             "本轮作废" % (limit, waiting))
            st.last_error_at = time.time()
            self._note_fail(sid, st)
            self._record_orphan_failure(sid, st, prefix="wait-timeout",
                                        extra={"pending": waiting})
        await self._settle_input(sid, epoch=epoch)

    def _record_orphan_failure(self, sid, st, prefix="orphan", extra=None) -> None:
        """把「这一轮连请求都没发出去」的失败写进请求记录（用户 m38360）。

        这种轮没有真实 event_id（轮一开始就清空，等请求发出去才绑定），
        所以给一个能看懂的临时号，账本按它去重；记录里带 no_request 标记，
        一眼能看出这轮没发过请求。
        """
        if self.request_log is None:
            return
        try:
            now = time.time()
            rec = {
                "ts": now,
                "event_id": "%s-%d" % (str(prefix or "orphan"), int(now * 1000)),
                "replied": False, "failed": True, "outcome": "failed",
                "error": (getattr(st, "last_error", "") or "请求失败"),
                "reason": str(getattr(st, "last_trigger_reason", "") or ""),
                "no_request": True,
            }
            if isinstance(extra, dict):
                rec.update(extra)
            self.request_log.write_orphan_failure(sid, rec)
        except Exception:
            logger.exception(
                "[multi-decision] %s 无编号轮的失败记录落盘失败（继续结算）", sid)

    async def _discard_active_input(self, sid: str, events) -> None:
        if not events:
            return  # An empty frozen batch must NEVER mean "flush everything".
        getter = getattr(self.ctx, "get_buffer", None)
        if not callable(getter):
            return
        buffer = getter(self._input_raw_sid(sid, events))
        selected = self._input_selector(events)
        async with buffer.lock:
            drain = getattr(buffer, "flush", None)
            if callable(drain):
                drain(filter_fn=selected)
            else:
                # Legacy pop/add API; original objects only, never republish.
                events = buffer.pop(buffer.get_length())
                for event in events:
                    if not selected(event):
                        buffer.add(event)

    def _hold_pending(self, sid: str, flow) -> int:
        """把待发整批摘到 flow.held_pending（重试不带待发时用）。

        用户 m05550：请求组装时 collect() 一定会把待发并进上下文，所以「不带待发」
        只能在请求之前先把它们从待发队列里摘下来，等这一轮结算再按原顺序放回。
        """
        if self.window is None:
            return 0
        try:
            items = self.window.take_pending(sid)
        except Exception:
            logger.exception("[multi-decision] %s 摘下待发失败（这一轮仍按原上下文重试）", sid)
            return 0
        if items:
            flow.held_pending.extend(items)
        return len(items)

    def _release_held_pending(self, sid: str, flow) -> int:
        """把重试轮摘下的待发放回待发队列（结算 / 关停都走这里）。"""
        if not flow.held_pending or self.window is None:
            return 0
        items, flow.held_pending = flow.held_pending, []
        try:
            return int(self.window.restore_pending(sid, items) or 0)
        except Exception:
            logger.exception("[multi-decision] %s 归还暂存待发失败", sid)
            flow.held_pending = items + flow.held_pending
            return 0

    async def _drain_input_locked(self, sid: str, flow) -> None:
        st = self._states.get(sid)
        while (st is not None and flow.deferred and not self._closed
               and flow.phase == "idle" and not st.busy):
            if st.debounce_deadline > 0:
                break
            if st.debounce_first > 0 and _is_subagent_return(flow.deferred[0][0].message):
                break  # The debounce runner may already be waiting for this lock.
            event, arrived = flow.deferred.popleft()
            before = st.total_triggers
            await self._admit_message(event, sid, st, arrived, flow)
            if st.total_triggers != before:
                break  # The triggering item belongs to the next frozen batch.

    def _settle_trim_snapshots(self, sid, snapshots, cut=None) -> None:
        while snapshots:
            source, event_id, path = snapshots.pop()
            try:
                self.request_log.settle_trim(sid, source, event_id, path, cut)
            except Exception:
                logger.exception("[multi-decision] 回填本轮裁切判断失败（继续结算）")

    async def _settle_input_locked(self, sid: str, flow, *, trigger="idle_check",
                                   trim=True, drain=True, discard=True,
                                   completed_reply=False, reply_vote=False) -> None:
        flow.phase = "settling"
        flow.pending_decision = None
        flow.pending_timing = None
        decision_id, flow.trim_decision_id = flow.trim_decision_id, ""
        decision_finished, flow.decision_finished = flow.decision_finished, False
        st = self._states.get(sid)
        eid = flow.event_id or self._active_rounds.get(sid, "")
        if eid:
            self._settled_rounds[(sid, eid)] = time.time()
        attempt = self._reply_attempts.get(sid)
        if attempt is not None and attempt.owner[2:] == (eid, flow.epoch):
            self._reply_attempts.pop(sid, None)
        # Keep the boundary closed until all output is durable in the window and
        # trimming has finished. Deferred input is absent from both operations.
        cut = None
        if self.window is not None and not flow.subagent_active:
            folded = True
            try:
                self.window.fold_pending(sid)
            except Exception:
                folded = False
                logger.exception("[multi-decision] 收束输出入窗失败（保留待发，跳过裁切并释放隔离）")
            deferred_trim = bool(self._trim_after.pop(sid, 0.0))
            if trim and folded:
                trig = "decision" if decision_finished or deferred_trim else trigger
                cut_eid = eid
                signal = {}
                if decision_id and (decision_finished or completed_reply):
                    signal = {"smart_source": "decision", "signal_event_id": decision_id}
                    cut_eid = eid if completed_reply else decision_id
                elif completed_reply and reply_vote and summary_task_kind(self.plugin, sid) == "reply":
                    signal = {"smart_source": "reply", "signal_event_id": eid}
                try:
                    cut = self.window.maybe_trim(sid, trigger=trig, event_id=cut_eid,
                                                 deferred=deferred_trim or bool(eid and signal), **signal)
                except Exception:
                    logger.exception("[multi-decision] 收束裁切失败（继续释放隔离）")
        elif flow.subagent_active and completed_reply:
            # Bot echoes from a subagent reply must not stay in pending and arm silence
            # when no real unconsumed user messages are waiting.
            _pend_items = []
            if self.window is not None:
                try:
                    _pend_items = self.window.pending_of(sid) or []
                except Exception:
                    _pend_items = []
            _has_user_pending = any(
                isinstance(it, dict) and it.get("mark") not in ("reference", "blacklist", "bot")
                for it in _pend_items
            )
            if not _has_user_pending and not flow.ready:
                if self.window is not None and _pend_items:
                    try:
                        self.window.fold_pending(sid)
                    except Exception:
                        logger.exception("[multi-decision] 子代理回复后折叠机器人回执失败（已忽略）")
                if st is not None:
                    st.counter = 0
                    st.silent_armed_ts = 0.0
                    st.silent_hold_ts = 0.0
                    st.last_trigger_ts = max(float(getattr(st, "last_trigger_ts", 0.0) or 0.0), time.time())
        self._settle_trim_snapshots(sid, flow.trim_snapshots, cut)
        # 用户 m05550：重试轮摘下的待发在这里放回，顺序不丢，等它自己的轮次。
        self._release_held_pending(sid, flow)
        if discard:
            try:
                await self._discard_active_input(sid, flow.active)
            except Exception:
                logger.exception("[multi-decision] 收束清理已接纳buffer失败（继续释放隔离）")
        flow.active = []
        flow.subagent_active = False
        flow.event_id = ""
        flow.runner = None
        flow.sent_ids.clear()
        flow.phase = "idle"
        if st is not None:
            st.busy = False
            st.busy_since = 0.0
            st.queued = False
            st.round_claimed = 0.0
        watchdog = self._watchdogs.pop(sid, None)
        if watchdog is not None and watchdog is not asyncio.current_task() and not watchdog.done():
            watchdog.cancel()
        if (drain and not self._closed and self.plugin.enabled and self.plugin.decision_enabled
                and self._c("session_enabled", sid) is not False):
            await self._drain_input_locked(sid, flow)

    async def _settle_input(self, sid: str, *, epoch=None, expected_eid=None, **kwargs) -> None:
        flow = self._input_flow(sid)
        async with flow.lock:
            if epoch is not None and (flow.epoch != epoch or flow.phase != "active"):
                return
            if expected_eid is not None and (self._closed or flow.event_id != expected_eid
                    or self._active_rounds.get(sid) != expected_eid):
                return
            await self._settle_input_locked(sid, flow, **kwargs)

    async def _execute(self, sid: str, retry: bool = False) -> None:
        st = self._states.get(sid)
        if st is None or self._closed:
            return
        disabled = self._c("session_enabled", sid) is False
        if retry and (not self.plugin.enabled or not self.plugin.decision_enabled
                      or disabled):
            self._cancel_retry(sid)
            self._retry_status(sid, self._retry_roots.pop(sid, ""), "cancelled")
            self._retry_events.pop(sid, None)
            st.retry_at = 0.0
            st.retry_count = 0
            st.last_error = ""
            st.last_error_at = 0.0
            if disabled:
                self._drop_pending_round(st)
            return
        if disabled:
            self._drop_pending_round(st)
            return
        flow = self._input_flow(sid)
        async with flow.lock:
            if self._closed:
                return
            if self._c("session_enabled", sid) is False:
                self._drop_pending_round(st)
                return
            if st.busy or flow.phase != "idle":
                # New arrivals are not counted yet, so they cannot queue a round.
                st.queued = bool(flow.ready)
                return
            if retry and flow.subagent_notice is not None:
                return  # A claimed completion has priority over a scheduled retry.
            completion = flow.subagent_notice if not retry else None
            retry_events = self._retry_events.get(sid, []) if retry else []
            subagent = completion is not None or any(
                _is_subagent_return(getattr(ev, "message", None)) for ev in retry_events)
            take_pending = False
            if retry and flow.ready and not subagent:
                # 用户 m05550：以前这里一声不响地把重试撤掉，指望「新消息的下一轮」接住
                # 回复；可那批新消息只是被接纳、没掷中任何触发（11-14 11:24:52 那次 7 条
                # 全没掷中），于是这一轮回复彻底丢了。现在重试照常跑，开关只决定带不带
                # 这批待发：开＝一起进这次请求的上下文（不积压，但可能答跑题）；
                # 关＝待发留在原地等它自己的轮次，这次请求只看原来的上下文。
                take_pending = bool(self._c("retry_take_pending", sid))
                if take_pending:
                    logger.info(
                        "[multi-decision] %s 重试带上 %d 条待发一起发（retry_take_pending=开）",
                        sid, len(flow.ready))
                else:
                    held = self._hold_pending(sid, flow)
                    logger.info(
                        "[multi-decision] %s 重试不带待发：%d 条先摘下，这一轮按原上下文重试"
                        "（retry_take_pending=关）", sid, held)
            flow.epoch += 1
            epoch = flow.epoch
            flow.phase = "active"
            flow.event_id = ""
            flow.sent_ids.clear()
            flow.runner = asyncio.current_task()
            flow.subagent_active = subagent
            if completion is not None:
                flow.active = [completion]
                flow.subagent_notice = None
                # Freeze before publication: pre-enqueue failures must not replay the user input.
                self._retry_events[sid] = [completion]
            elif retry and (subagent or (flow.ready and not take_pending)):
                # 待发留给它自己的轮次：不动 flow.ready，也别让结算把它们从 buffer 里抹掉。
                flow.active = []
            else:
                flow.active, flow.ready = flow.ready, []
                # 这一批已经整批取走；防抖等待期后到的消息也在这批里，
                # 计数必须跟着本轮清掉，不能留给下一条消息把阈值提前顶满。
                st.counter = 0
            # Compatibility with external/default-chat entry points which have
            # no receive registration; only use an enumerable snapshot, never a
            # selector that accepts an unknown/empty batch.
            if not flow.active and not retry:
                getter = getattr(self.ctx, "get_buffer", None)
                if callable(getter):
                    buffer = getter(self._raw_sids.get(sid) or sid)
                    excluded = self._input_selector([ev for ev, _ in flow.deferred])
                    async with buffer.lock:
                        flow.active = [ev for ev in (self._buffer_events(buffer) or [])
                                       if not excluded(ev)]
            st.busy = True
            st.busy_since = time.time()
            # 用户 m05453：这一轮的起点按「第一次触发」算（含抖动 + 决策 + 回复整段）；
            # 抖动与决策另外量好存着，记录页把三段分开写，谁也别混进谁格里。
            _first = float(st.debounce_first or st.trigger_wall or 0.0)
            self._round_trigger_at[sid] = 0.0 if retry else _first
            self._round_jitter[sid] = 0.0 if retry else float(st.debounce_spent or 0.0)
            self._round_decision[sid] = 0.0
            st.trigger_wall = 0.0
            st.debounce_first = 0.0
            st.debounce_jitter = 0.0
            st.debounce_spent = 0.0
            self._reply_choices.pop(sid, None)
            self._reply_retry_next.pop(sid, None)
            if not retry:
                self._reply_failed_key.pop(sid, None)
                self._reply_fail_streak.pop(sid, None)
            self._active_rounds[sid] = ""  # reject late finals until request binding
            # Cover decide and publication too, not just the already-published agent.
            self._arm_watchdog(sid, st)
        raw_sid = self._input_raw_sid(sid, flow.active or retry_events)
        root = self._retry_roots.get(sid, "")
        try:
            if not retry:
                verdict = await self._wait_input_buffered(sid, flow, epoch)
                if verdict != "ok":
                    if verdict == "timeout":
                        await self._abort_wait_timeout(sid, flow, epoch)
                    return
            # v4.6x（用户 m00954）：定时轮没有新消息，全靠「上一条事件」伪造投递。
            # 模板没有（典型是刚热重载过）就别再往下判「要回」了——判了也发不出去。
            # 2026-11-03 20:14:55 就是这么丢的：判要回 → 投递失败 → 重试静默取消。
            if not retry and not flow.active:
                reason_now = str(getattr(st, "last_trigger_reason", "") or "")
                if (reason_now in _TIMER_NO_EVENT_REASONS
                        and self._trigger_event(sid) is None):
                    logger.warning(
                        "[multi-decision] %s 定时轮没有触发器（reason=%s，"
                        "插件重载后上一条已丢），这一轮跳过，等下一条消息再回",
                        sid, reason_now)
                    # 这不是请求失败：只是保护性跳过。写 last_error 会让卡片亮红字「上次出错」，
                    # 实际并没有发出请求；只留上面的 WARNING，等新消息进来再正常跑。
                    await self._settle_input(sid, epoch=epoch)
                    return
            # 用户 m06706：闸门认「有效模式」——普通决策与 JEV 都从这里进，
            # 只开 JEV 时老口径（只看 advanced_enabled）会把它挡在门外。
            if not retry and not subagent and self._decision_mode(sid) != "off":
                try:
                    if await self._decision_gate(sid, st, raw_sid=raw_sid):
                        await self._settle_input(sid, epoch=epoch)
                        return
                except Exception as exc:
                    # 用户 m24453：闸门自己出错不能只写日志——卡片一直是绿的，
                    # 看着「开着」，实际每轮都退回普通模式。摘要写进 last_error，
                    # 设置页那张卡才会亮红「上次出错」。
                    if flow.sticker_epoch == epoch:
                        logger.exception("[multi-decision] 直发后结算异常，不再请求普通回复")
                        await self._settle_input(sid, epoch=epoch)
                        return
                    st.last_error = f"决策闸门异常：{type(exc).__name__}: {exc}"[:500]
                    st.last_error_at = time.time()
                    logger.exception("[multi-decision] 决策闸门异常（%s: %s），按没开进阶模式继续",
                                     type(exc).__name__, exc)
            if self._closed or flow.epoch != epoch or flow.phase != "active":
                return
            if retry:
                events = self._retry_events.get(sid) or [self._trigger_event(sid)]
                events = [ev for ev in events if ev is not None]
                if not events:
                    st.retry_at = 0.0
                    self._retry_status(sid, root, "cancelled")
                    # v4.6x（用户 m00954）：这里以前一声不响地取消，日志里一行都不留，
                    # 事后只能靠「之后什么都没有」倒推。
                    logger.warning(
                        "[multi-decision] %s 重试没有可重放的事件"
                        "（插件重载后上一条也丢了），这一轮放弃并结算", sid)
                    self._note_delivery_failed(
                        sid, "重试时没有可重放的事件（插件重载后丢失）")
                    await self._settle_input(sid, epoch=epoch)
                    return
                token = uuid.uuid4().hex
                if root and self.retry_history is not None:
                    if not self.retry_history.start(sid, root, token):
                        await self._settle_input(sid, epoch=epoch)
                        return
                    events = self._tag_retry_events(sid, root, token, events)
                ok = await self._publish_retry(raw_sid, events)
            else:
                verdict = await self._wait_input_buffered(sid, flow, epoch)
                if verdict != "ok":
                    if verdict == "timeout":
                        await self._abort_wait_timeout(sid, flow, epoch)
                    else:
                        # v4.63（用户 m36670）：这一行以前是空 return，日志里什么都不留，
                        # 看着就像「决策判了要回，然后插件凭空消失」。
                        logger.warning(
                            "[multi-decision] %s 投递前被掐断（phase=%s，epoch=%s/%s），这一轮不再往下跑",
                            sid, flow.phase, epoch, flow.epoch)
                    return
                ok = await self._flush_guarded(
                    raw_sid, self._input_selector(flow.active), sid)
                # Preserve explicit no-new-input timer rounds, but never replay a
                # normal/deferred batch after a failed/empty publication.
                reason = str(getattr(st, "last_trigger_reason", "") or "")
                last = self._trigger_event(sid)
                if (not ok and last is not None
                        and reason in _TIMER_REASONS):
                    # v4.63（用户 m36670）：定时轮（静默兜底 / 曲线 / 概率 / 计数…）本来
                    # 就没有新消息，filter 一个事件都选不中，flush 必然返回空。以前只有
                    # not flow.deferred 时才补一次「拿上一条当触发器」的重投；决策那十几秒里
                    # 只要进来一条新消息（deferred 非空），这次重投就被跳过，于是
                    # 「判了要回」被静默收束：没有请求、没有日志、没有回复。
                    # 2026-10-31 17:54 gm:483996686 就是这么丢的（决策 11.8s，回来 2 分钟内
                    # 插件一条日志都没有，直到 17:56 热重载把这一轮掐掉）。
                    # 重投只是给框架一个「跑 agent」的由头，内容照样取实时窗口，不会拿旧消息答话。
                    logger.info(
                        "[multi-decision] %s 投递为空（本轮 %d 条，排到下一轮 %d 条），"
                        "按定时轮补投上一条当触发器",
                        sid, len(flow.active), len(flow.deferred))
                    ok = await self._publish_retry(raw_sid, [last])
            if self._closed or flow.epoch != epoch or flow.phase != "active":
                logger.warning(
                    "[multi-decision] %s 投递结果没人接：closed=%s 本轮 epoch=%s/%s phase=%s",
                    sid, self._closed, epoch, flow.epoch, flow.phase)
                return  # A synchronous host may have delivered final while awaiting flush.
            if not ok:
                if retry:
                    self._retry_status(sid, self._retry_roots.get(sid, ""), "cancelled")
                # v4.63（用户 m36670）：投不出去必须留痕。以前这里一声不响地收束，
                # 页面上只剩「要回 + 失败」，日志里一个字都没有，根本没法查。
                st.last_error = "建议回复，但这一轮没能投递出去（flush 没成功）"
                st.last_error_at = time.time()
                logger.warning(
                    "[multi-decision] %s 投递失败：这一轮没能交给框架跑 agent"
                    "（reason=%s，本轮 %d 条，排到下一轮 %d 条，上一条=%s，retry=%s）",
                    sid, str(getattr(st, "last_trigger_reason", "") or ""),
                    len(flow.active), len(flow.deferred),
                    "有" if self._trigger_event(sid) is not None else "无", retry)
                self._note_delivery_failed(sid, st.last_error)
                self._retry_after_fail(sid, st)
                await self._settle_input(sid, epoch=epoch)
                return
            if not retry:
                st.retry_at = 0.0
                st.retry_count = 0
            self.health["delivered"] += 1
            logger.info(f"[multi-decision] {sid} 已投递，等待结算")
        except asyncio.CancelledError:
            if st.debounce_task is asyncio.current_task():
                st.debounce_task = None
                st.debounce_deadline = 0.0
            await self._settle_input(sid, epoch=epoch, drain=not self._closed)
            raise
        except NoReplyModel as exc:
            if flow.epoch == epoch and flow.phase == "active":
                st.last_error, st.last_error_at = str(exc), time.time()
                st.retry_at = 0.0
                self._retry_status(sid, root, "failed")
                self._note_delivery_failed(sid, st.last_error)
                self._note_fail(sid, st)
                await self._settle_input(sid, epoch=epoch)
        except Exception as exc:
            logger.exception(f"[multi-decision] 执行失败 sid={sid}")
            if flow.epoch == epoch and flow.phase == "active":
                st.last_error = f"{type(exc).__name__}: {exc}"[:500]
                st.last_error_at = time.time()
                if retry and (not root or self._retry_roots.get(sid) == root):
                    self._retry_after_fail(sid, st)
                await self._settle_input(sid, epoch=epoch)

    def _place_skipped(self, rec: dict) -> None:
        """把这一轮没进上下文的记录算成快照里的插入位置（用户 m32048 第 1 条）。

        决策快照没有窗口快照那一层，位置只能在这里算好；算不出来就原样留着，
        页面退到末尾，至少记录还在。
        """
        rows = rec.get("skipped") or []
        if not rows:
            return
        fn = getattr(self.plugin, "_apply_skips", None)
        if callable(fn):
            try:
                rec["skipped"] = fn(rows, rec.get("display_messages") or [],
                                    float(rec.get("ts") or 0.0))
            except Exception:
                logger.exception("[multi-decision] 决策快照虚线定位失败（保留原样）")
            return
        fn = getattr(self.plugin, "_skip_rows_at", None)
        if not callable(fn):
            return
        try:
            rec["skipped"] = fn(rows, rec.get("display_messages") or [],
                                float(rec.get("ts") or 0.0))
        except Exception:
            logger.exception("[multi-decision] 决策快照虚线定位失败（保留原样）")

    async def _direct_sticker(self, raw_sid, decision_id, emotion, incoming):
        messages = [SimpleNamespace(message_str=str(_field.get("content") or "")[:1000])
                    for _field in incoming[-8:] if isinstance(_field, dict) and _field.get("role") == "user"]
        event = SimpleNamespace(sid=raw_sid, event_id=decision_id, messages=messages)
        try:
            return await send_decision_sticker(self.plugin.ctx, event, emotion)
        except Exception:
            logger.exception("[multi-decision] 决策直发表情结果未知，不再补发")
            return "unknown", "投递结果未确认"

    async def _decision_gate(self, sid: str, st, *, raw_sid="") -> bool:
        """进阶模式的第一段：让模型读一遍实时窗口，判「这一轮要不要开口」。

        只接管模式判定（计数 / 概率 / 曲线 / 动态调整）与两套兜底（静默兜底、
        休息时段兜底）通过之后的那一步——兜底本身也是「这轮要不要开口」的判断，
        开了决策就一并交给它（v4.09，用户 m17145 第 2 条）；
        @、叫到名字（reason = mention / nickname，也就是「必回」那一路）这些已经
        明摆着要回的，不重复花钱；「触发」（wake）与「休息时段掷中」（rest）这两路
        会进来判；重试轮也不重判（上一轮已经判过了）。

        返回 True = 这一轮就此结束（不 flush、不跑 agent、不挂看门狗）。
        """
        reason = str(getattr(st, "last_trigger_reason", "") or "")
        # v4.09（用户 m17145 第 2 条）：静默兜底与休息时段兜底共用 reason="silent"
        # （_check_silent 里是同一个 _trigger），加进白名单两套就都会先过决策。
        # 判不回时 counter 早在 _trigger 里清零，不会再连着冒泡。
        # 用户 m00347：「触发」那一路算一次普通触发，也该先交给模型判（reason="wake"）；
        # 「必回」那一路的 reason 是 mention / nickname，故意不在这里——必回就是必回。
        # 用户 m24162：休息时段掷中的那一路（reason="rest"）以前是直接开口，
        # 到了夜里照样会「偷偷说话」。休息时段本来就按「不该说话」算，掷中了
        # 也只算拿到一次开口的机会，还得让模型判一遍才真回。
        if reason not in ("count", "probability", "curve", "adaptive", "silent", "wake", "rest"):
            return False
        # 用户 m06706：决策模式与 JEV 决策互斥，运行入口只认一个「有效模式」——
        # 手改配置写成双开时 decision_mode() 会收敛成 jev 并记警告，绝不两套都跑。
        # 「要不要进这道闸」由调用方按同一个模式判（engine.py「if not retry and
        # self._decision_mode(sid) != "off"」），这里只负责挑阶段：真调到这里说明
        # 调用方已经放行，模式再是 off 就按老口径（普通决策）跑，不再二次拦截。
        mode = self._decision_mode(sid)
        if mode == "off":
            mode = "llm"
        normal_opt = None
        if mode == "jev":
            phase = getattr(self.plugin, "jev_phase", None)
            if phase is None:
                return False
            try:
                opt = self.plugin.jev_options(sid)
            except Exception:
                logger.exception("[multi-decision] 取 JEV 配置失败，按没装进阶模式继续")
                return False
            # 用户 m06706：万一命中不确定区间且设置为「交给决策模型」，转交那一步
            # 要用的普通决策配置在这里先取好——但绝不因为取失败就变成「按不确定设置」。
            try:
                normal_opt = self.plugin.decision_options(sid)
            except Exception:
                logger.exception("[multi-decision] 取普通决策配置失败（JEV 转交会记为失败）")
                normal_opt = None
        else:
            phase = getattr(self.plugin, "decision_phase", None)
            if phase is None:
                return False
            try:
                opt = self.plugin.decision_options(sid)
            except Exception:
                logger.exception("[multi-decision] 取决策配置失败，按没装进阶模式继续")
                return False
        trim_eligible = False
        try:
            trim_eligible = self.window.smart_trim_due(sid)
        except (AttributeError, TypeError, ValueError):
            pass
        try:
            msgs = self.window.decision_snapshot(sid)
        except Exception:
            logger.exception("[multi-decision] 决策取窗口失败（按空记录判）")
            msgs = []
        # v3.97（用户 m09615 图9）：快照要分两段存——② 用窗口本体（历史），③ 只留
        # 这一轮新来的那批待发。以前 ③ 直接拿整段 transcript（历史＋待发），页面上
        # 就是「本轮消息把历史又叠了一遍」。
        _prep = getattr(self.window, "prepare_messages", None)
        try:
            # v9：历史先取原样（prepare=False）——下面要跟 ③ 待发拼起来，按这一轮
            # 实际决策请求同一套参数做编号投影；投影失败再退回旧的 snapshot(sid)。
            hist = (self.window.snapshot(sid, prepare=False) if callable(_prep)
                    else self.window.snapshot(sid))
        except Exception:
            logger.exception("[multi-decision] 决策取窗口历史失败（② 会空着）")
            hist = []
        try:
            incoming = self.window.decision_incoming(sid)
        except Exception:
            logger.exception("[multi-decision] 决策取待发失败（③ 会空着）")
            incoming = []
        # v9（用户 2026-12-21「有的决策快照带标号、有的没带」）：② 历史 / ③ 本轮
        # 之前直接用未编号的窗口出口（snapshot() 默认 dedup_identical=False，
        # decision_incoming 也写死 False），而回复记录和这一轮实际发给决策模型的
        # transcript 都是 dedup_identical=True 的编号口径——同一条表情在一个页面是
        # [表情 #1]，在另一个页面只剩 [表情]。这里只给「记录展示」补一份编号投影：
        # 把原样历史与 ③ 待发拼起来，按 decision_snapshot 同一套参数再走一遍
        # prepare_messages(dedup_identical=True)，于是 ② 就是请求里历史那一截、
        # ③ 接着历史的编号往后排、同图同号。窗口本体、待发与已经发出去的请求
        # 都不动；投影失败就退回旧 snapshot(sid) 的未编号历史（旧记录也不回填）。
        _hist_numbered = False
        try:
            _inc_rows = []
            for _m in (incoming or []):
                if isinstance(_m, dict):
                    _inc_rows.append({"role": str(_m.get("role") or "user"),
                                      "content": _m.get("content")})
                else:
                    _inc_rows.append(_m)
            if callable(_prep) and isinstance(hist, list):
                _hint_tools = False
                _hint_quote = False
                _hint_images = False
                try:
                    _hint_tools = bool(self.window._decision_hint_tools(sid))
                    _hint_quote = bool(self.window._decision_hint_quote_tools(sid))
                    _hint_images = bool(self.window._decision_hint_images_tools(sid))
                except Exception:
                    pass
                _all = _prep(sid, list(hist) + _inc_rows,
                             hint_tools=_hint_tools, hint_quote=_hint_quote,
                             dedup_identical=True, burst_ids=ids_of(_inc_rows),
                             hint_images=_hint_images)
                if (isinstance(_all, list)
                        and len(_all) == len(hist) + len(_inc_rows)):
                    _num_hist = list(_all[:len(hist)])
                    _tail = list(_all[len(hist):])
                    _num_inc = []
                    for _i, _m in enumerate(incoming or []):
                        _row = _tail[_i]
                        _body = (_row.get("content") if isinstance(_row, dict)
                                 else getattr(_row, "content", None))
                        if isinstance(_m, dict) and _body is not None:
                            _num_inc.append(dict(_m, content=_body))
                        else:
                            _num_inc.append(_m)
                    hist = _num_hist
                    incoming = _num_inc
                    _hist_numbered = True
        except Exception:
            logger.exception("[multi-decision] 决策记录编号投影失败（照旧记未编号的两份）")
        if not _hist_numbered:
            try:
                hist = self.window.snapshot(sid)
            except Exception:
                logger.exception("[multi-decision] 决策取窗口历史失败（② 会空着）")
        # 连发图片合并（2026-12-19，任务 m47425）：记录 ②③ 跟这一轮实际发给模型的请求
        # 走同一套合并，页面上历史/本轮的条数才对得上（只动记录行，窗口本体与实时窗
        # 仍是真实的两条）。跟着「连发图片」开关走，关掉就保持原样。
        window_raw = None
        try:
            if self.window is not None and self.window.burst_merge_enabled(sid):
                from ..window.burst_images import merge_image_bursts as _merge_bursts
                from ..state.request_log import _to_dict as _row_dict
                _before_hist, _before_inc = list(hist or []), list(incoming or [])
                if hist:
                    hist = _merge_bursts([_row_dict(m) for m in hist])[0]
                if incoming:
                    incoming = _merge_bursts([_row_dict(m) for m in incoming])[0]
                window_raw = {"messages": _before_hist, "incoming": _before_inc}
        except Exception:
            logger.exception("[multi-decision] 决策记录连发合并失败（照旧逐条记）")
            window_raw = None
        flow = self._input_flows.get(sid)
        epoch = flow.epoch if flow is not None and flow.phase == "active" else None
        started = time.time()
        decision_id = "dec-%d" % int(started * 1000)
        # v4.39（用户 m20816）：决策也要能看图。v4.40（用户 m21305）：不再自己
        # 定张数——跟回复那条同一个口径，窗口里留几张原图（history_images，
        # 默认 128）就带几张；开关关掉才退回纯文字。
        # 用户 m06706：JEV 那条链不带图——decision 类模型只有 choice()，没有图片入参；
        # 文本里的图片占位照留，但绝不声称「看到原图」。
        dec_imgs = []
        try:
            # v4.85（用户 m10425 第 6 条）：JEV 那条链自己只看文字（decision 类模型
            # 只有 choice()），这个开关管的是「不确定 → 交给决策模型」那一次转交——
            # dec_imgs 会原样传给普通决策。
            # 用户 m09851：JEV 那个单独的「回退带图」开关撤了，两条链统一看「决策看图」。
            if self._c("decision_see_images", sid) is not False:
                dec_imgs = self.window.decision_images(sid, messages=msgs)
        except Exception:
            logger.exception("[multi-decision] 决策取图失败（这一轮按纯文字判）")
            dec_imgs = []
        pending_decision = None
        if epoch is not None:
            # 决策通常返回后才写快照；先保留这次实际输入，外层取消时也能单独记失败。
            pending_decision = {
                "ts": started,
                "messages": list(hist or []),
                "incoming": list(incoming or []),
                "decision_mode": mode,
                "trigger_reason": reason,
                "trigger_probability": float(getattr(st, "last_trigger_prob", 0.0) or 0.0),
                "debounce": round(float(self._round_jitter.get(sid, 0.0) or 0.0), 2),
                "trim_eligible": trim_eligible,
                "trim_status": "not_requested",
            }
            flow.pending_decision = pending_decision
        try:
            with decision_tool_calls() as calls:
                if pending_decision is not None:
                    pending_decision["tool_definition_calls"] = calls
                if mode == "jev":
                    # Include the optional handoff in the same ordered call history.
                    got = await phase.decide(
                        sid, msgs, opt, normal_opt=normal_opt, images=dec_imgs, allow_transfer=True)
                else:
                    got = await phase.decide(sid, msgs, opt, images=dec_imgs, raw_sid=raw_sid)
        finally:
            # 旧协程即使无视取消，也不能清掉下一轮正在用的记录。
            if pending_decision is not None and flow.pending_decision is pending_decision:
                flow.pending_decision = None
        if self._closed or (epoch is not None and
                (flow.epoch != epoch or flow.phase != "active")):
            return True  # A timed-out/cancelled decision may not mutate a later window.
        # 用户 m05124 第 8 条：决策轮也要记防抖——触发那一刻（_trigger 记在 st.trigger_wall，
        # 由 _execute 转存到 _round_trigger_at）到真正开始判，中间干等了多久。
        # 用户 m05453：防抖 / 决策 / 回复是三段。这一格只写「抖动真的等了几秒」，
        # 不再用 started - 触发时刻——那里面还含着决策前的准备，看着像防抖变长了。
        # 用户 m05691 第 4 条 / 用户 m13212 再确认：链路是「防抖 → 决策 → 回复」，
        # 进阶模式下抖动的这几秒属于**决策之前**的等待，只记在决策那一行。
        # 决策一旦要回就马上进回复流程，回复那一段不再叠加防抖，所以这里取走即清空。
        _jit = float(self._round_jitter.pop(sid, 0.0) or 0.0)
        rec = {
            "ts": started,
            "sid": sid,
            "event_id": decision_id,
            "debounce": round(_jit, 2),
            "reply": bool(got.get("reply")),
            "reason": str(got.get("reason") or ""),
            "say": str(got.get("say") or ""),
            "raw": str(got.get("raw") or ""),
            "model": str(got.get("model") or ""),
            "via": str(got.get("via") or ""),
            # 用户 m06215：决策这一轮真正下发的思考等级（空 = 跟随模型自己的设置）。
            # 少了这一行，快照里 decision_effort 永远是空串，记录页只能显示「跟随」。
            "effort": str(got.get("effort") or ""),
            "attempts": int(got.get("attempts") or 0),
            "elapsed": float(got.get("elapsed") or 0.0),
            "request_elapsed": got.get("request_elapsed", got.get("elapsed")),
            "tools_used": list(got.get("tools_used") or []),
            # Forward per-step decision trace data from the decision phase.
            "steps": list(got.get("steps") or []),
            "system_parts": list(got.get("system_parts") or []),
            "transcript": str(got.get("transcript") or ""),
            "chat_comparison": dict(got.get("chat_comparison") or {}),
            # 用户 m06046 图3：真正发出去的那条 user 消息（记录 + 末尾动态段），
            # 快照照它写「本轮输入 / 动态段」，开了系统动态段才看得到注入。
            "user_prompt": str(got.get("user_prompt") or ""),
            "dynamic_text": str(got.get("dynamic_text") or ""),
            "dynamic_parts": list(got.get("dynamic_parts") or []),
            # v4.39（用户 m20816）：这一轮决策到底带了几张图、是不是退回纯文字了。
            "images": list(got.get("images") or []),
            "image_count": int(got.get("image_count") or 0),
            "images_fallback": bool(got.get("images_fallback")),
            # v4.65（用户 m36234）：带图那次的报错与尝试次数，页面 tooltip 直接显示。
            "images_fallback_error": str(got.get("images_fallback_error") or "")[:300],
            "images_fallback_attempts": int(got.get("images_fallback_attempts") or 0),
            # 用户 m07898：每个模型这一轮的真实报错（主模型失败切备用时，主模型那条
            # 以前会被备用成功的结果盖掉，事后查不到为什么换备用）。
            "model_errors": copy.deepcopy(got.get("model_errors") or []),
            # v4.67（用户 m02347）：失败原因是不是上游临时过载（5xx/429/超时），
            # 记录页据此区分「图有问题」和「上游太忙」。
            "upstream_busy": bool(got.get("upstream_busy")),
            "input_tokens": int(got.get("input_tokens") or 0),
            "output_tokens": int(got.get("output_tokens") or 0),
            "cached_tokens": int(got.get("cached_tokens") or 0),
            "usage": copy.deepcopy(got.get("usage") or []),
            "failed": bool(got.get("failed")),
            "error": str(got.get("error") or ""),
            "messages": list(hist or []),
            "incoming": list(incoming or []),
            "trigger_reason": reason,
            # v3.98（用户 m10169 图6）：触发时掷到多大点概率（_trigger 记在
            # st.last_trigger_prob 上，计数模式恒 0）。
            "trigger_probability": float(getattr(st, "last_trigger_prob", 0.0) or 0.0),
            # 用户 m06706：这次判定走的是哪条链（llm / jev）。记录上不加徽标，
            # 但得能查——判失败时第一件事就是确认它到底调的是哪套。
            "decision_mode": mode,
            # JEV 的结构化概率、边界与动作。改区间不回写旧记录：旧记录里没有这些键，
            # 页面按旧格式显示即可，绝不拿今天的区间去解释昨天的判定。
            "jev": copy.deepcopy(got.get("jev") or {}),
            # 转交普通决策那一次的两阶段账（只在「不确定 + 交给决策模型」时非空）。
            "jev_transfer": copy.deepcopy(got.get("jev_transfer") or {}),
            # 用户 m32048 第 1 条：这一轮被挡在上下文之外的消息也落进决策快照，
            # 事后翻记录还能看到「这条收到了但没给模型看」。
            "skipped": (self.window.skipped_of(sid) if self.window is not None else []),
            "trim_requested": got.get("trim_requested") is True,
            "trim_signal": got.get("trim_signal") if got.get("trim_requested") is True else None,
        }
        # 连发合并前的真实行：窗口统计仍按它数（窗口本体没合并，柱子不能跟着掉）
        if window_raw:
            rec["window_raw"] = window_raw
        # JEV owns its probability output, not the delegated decision JSON. Prefer
        # the phase classification (before truncation) and the accepted sticker vote.
        if not rec["trim_requested"]:
            rec["trim_status"] = "not_requested"
        elif type(rec["trim_signal"]) is bool:
            rec["trim_status"] = "approved" if rec["trim_signal"] else "declined"
        else:
            rec["trim_status"] = got.get("trim_status") or decision_trim_status(
                got.get("raw") if mode != "jev" else "", True)
        approved = (trim_eligible and not rec["failed"] and got.get("ok") is True
                    and rec["trim_signal"] is True)
        if approved and (epoch is not None or not rec["reply"]):
            rec["trim_status"] = "pending"
        # v4.12（用户 m18246/m18275）：决策快照的 ②③ 跟回复快照走同一套投影。
        # 以前 display_messages 直接存原始窗口消息（纯文本、没有 media），转发消息
        # 里的图片在决策记录里永远不显示；回复记录用的是 view_of 投影，所以能显示。
        # 两边都从 view_of 出、条数一一对应，页面才有同样的图片。
        try:
            _raw_sid = self.window.raw_sid(sid)
        except Exception:
            _raw_sid = ""
        try:
            _who = self.window._bot_name(sid)
        except Exception:
            _who = ""
        try:
            from ..window.manager import view_of as _view_of
            rec["display_messages"] = _view_of(hist or [], bot_name=_who, raw_sid=_raw_sid)
            rec["incoming_display_messages"] = _view_of(
                incoming or [], bot_name=_who, raw_sid=_raw_sid
            )
        except Exception:
            logger.exception("[multi-decision] 决策快照投影失败（退回原始消息）")
        emotion = got.get("sticker_plus")
        if (emotion and got.get("ok") and not rec["reply"] and not rec["failed"]
                and mode == "llm" and self._decision_mode(sid) == "llm"):
            if epoch is not None:
                if flow.sticker_epoch == epoch:
                    return True
                flow.sticker_epoch = epoch
            address = raw_sid or self._raw_sids.get(sid) or _raw_sid
            status, detail = "failed", "会话不可用"
            if address and normalize_sid(address) == sid:
                try:
                    self.window.fold_pending(sid)
                except Exception:
                    logger.exception("[multi-decision] 决策直发前入窗失败，取消发送")
                    status, detail = "failed", "消息入窗失败"
                else:
                    status, detail = await self._direct_sticker(address, decision_id, emotion, incoming)
            if self._closed or (epoch is not None and
                    (flow.epoch != epoch or flow.phase != "active")):
                return True
            rec.update(sticker_status=status, sticker_detail=detail)
            if status == "sent":
                st.reject_streak = 0
                st.last_reply_ts = time.time()
        self._place_skipped(rec)
        # 两份账：一份落成快照（和请求记录同一套模板），一份进窗口当聊天记录。
        # 只绑定本轮实际返回的观察副本，不写入账本。
        observation = getattr(phase, "_pending_views", {}).pop(sid, None)
        views = getattr(self.window, "_decision_views", None)
        if views is not None and observation and observation[0] is got.get("chat_comparison"):
            views[sid] = (decision_id, observation[1])
        trim_snapshots = flow.trim_snapshots if epoch is not None else []
        if self.request_log is not None:
            try:
                _timing = decision_timing_fields(rec)
                if _timing:
                    rec["decision_timing"] = _timing
                # Complete schemas belong to the request detail, not the window or trace.
                saved = self.request_log.write_decision_snapshot(sid, {**rec, "tool_definition_calls": calls})
                if saved and rec["trim_status"] == "pending":
                    trim_snapshots.append(("decision", decision_id, saved))
            except Exception:
                logger.exception("[multi-decision] 写决策快照失败（已忽略）")
        try:
            self.window.push_decision(sid, rec)
        except Exception:
            logger.exception("[multi-decision] 决策记录进窗口失败（已忽略）")
        try:
            decision_trace = getattr(getattr(self.plugin, "tracer", None), "decision", None)
            if callable(decision_trace):
                decision_trace(sid, rec)
        except Exception:
            logger.exception("[multi-decision] 决策用量记账失败（已忽略）")
        self.health["last_decision"] = {
            "ts": float(rec["ts"]),
            "sid": sid,
            "reply": bool(rec["reply"]),
            "reason": str(rec["reason"])[:160],
            "say": str(rec["say"])[:160],
            "failed": bool(rec["failed"]),
            "error": str(rec["error"])[:160],
            "model": str(rec["model"]),
            "elapsed": float(rec["elapsed"]),
            "mode": str(rec.get("decision_mode") or ""),
        }
        # 必须先成功折叠（新增 0 条也算成功），再提交注记或放行回复。
        try:
            self.window.fold_pending(sid)
        except Exception:
            logger.exception("[multi-decision] 决策后入窗失败（保留待发，停止本轮回复与裁切）")
            st.last_error = "决策后入窗失败，待发已保留，本轮不再回复"
            st.last_error_at = time.time()
            if epoch is None:  # Managed rounds release through _settle_input.
                self._settle_trim_snapshots(sid, trim_snapshots)
                st.busy = False
                st.busy_since = 0.0
                st.queued = False
            return True
        if rec["reply"]:
            # 用户 m05453：判要回时把决策耗时留给回复轮——回复记录那行要写
            # 「防抖 7s + 决策 5s + 12s」，不然总时长对不上。
            self._round_decision[sid] = round(float(rec["elapsed"] or 0.0), 2)
            # v4.06（用户 m12879）：这一轮的待发已在上面统一并进窗口，这里只落判定——
            # 它得排在本轮消息之后（本轮 user → 决策理由 → agent 回复），不能卡在
            # 本轮消息前面被当成历史。
            # v4.05（用户 m12604）：判要回，这条判定就是 agent 自己的一句话——
            # 当场 append 到窗口末尾（本轮消息之后、下面这轮回复之前），之后没
            # 人再动它：不合并、不搬位置、裁切时也不特殊照顾。
            try:
                note = self.window.commit_decision(sid)
                if epoch is not None and isinstance(note, dict) and note.get("decision_timing"):
                    flow.pending_timing = (epoch, note["decision_timing"])
                if approved and epoch is not None:
                    flow.trim_decision_id = decision_id
            except Exception:
                logger.exception("[multi-decision] 判定要回的消息落地失败（已忽略）")
            self._write_log(sid, "decision_reply")
            # v4.11（用户 m17596 第 6 条）：这一轮是决策判出来的，触发列要写「决策触发」。
            st.decision_passed = True
            # v4.11（用户 m17596 第 1 条）原本是「判要回立刻按阈值裁一次」，用户 m26142
            # 第 1 条指出这就是问题所在：裁切卡在决策和回复中间，回复请求读到的是裁完的
            # 窗口。现在只记一笔，等这轮回复结束（_settle_input_locked）再裁。
            self._trim_after[sid] = time.time()
            logger.info(
                "[multi-decision] %s 进阶决策判定要回：%s（%.1fs）",
                sid, rec["reason"][:60], rec["elapsed"],
            )
            return False
        # 不回：这一轮到此为止。
        self.health["decision_skip"] = int(self.health.get("decision_skip") or 0) + 1
        self._write_log(sid, "decision_skip")
        if epoch is None:  # direct gate compatibility; managed rounds settle centrally
            st.busy = False
            st.busy_since = 0.0
            st.queued = False
        # v3.96（用户 m09331「判不回也要成为快照的」）：judge 完不回，这一轮就到此
        # 为止，待发已在上方统一并进窗口再清空——否则没有真实请求，collect 永远不跑，
        # 待发会一路堆到下一次真回，页面上窗口一直空着。
        # v4.05（用户 m12604）：判不回也要留一条，位置在本轮消息之后——待发刚
        # 并入窗口，这一条紧跟其后，就是 agent 自己说的一句话；下一轮读到的
        # 就是「上一轮我判过不回，理由是…」。判要回那条已在上面落过，这里再调
        # 一次是空转（commit_decision 只追加未 committed 的）。
        try:
            self.window.commit_decision(sid)
        except Exception:
            logger.exception("[multi-decision] 判不回注记落地失败（已忽略）")
            approved = False
        if rec.get("sticker_status") == "sent":
            self._record_stickers(sid, "", [rec["sticker_detail"]])
            if epoch is None:
                self.window.fold_pending(sid)
        if epoch is not None:
            # Managed rounds must close the same frozen input before a cut.
            flow.decision_finished = True
            if approved:
                flow.trim_decision_id = decision_id
        else:
            # Direct gate callers have no published reply or deferred input to release.
            cut = None
            try:
                signal = {"smart_source": "decision", "signal_event_id": decision_id,
                          "event_id": decision_id} if approved else {}
                cut = self.window.maybe_trim(sid, trigger="decision", **signal)
            except Exception:
                logger.exception("[multi-decision] 判不回后裁切异常（已吞掉）")
            self._settle_trim_snapshots(sid, trim_snapshots, cut)
        if rec["failed"] and rec["error"]:
            st.last_error = str(rec["error"])[:500]
            st.last_error_at = time.time()
        elif not rec["failed"]:
            st.last_error = ""
            st.last_error_at = 0.0
        logger.info(
            "[multi-decision] %s 进阶决策%s：%s（%.1fs）",
            sid, ("直发表情 " + rec["sticker_status"]) if rec.get("sticker_status") else "判定不回",
            rec["reason"][:60], rec["elapsed"],
        )
        return True

    def _busy_overrun(self, sid: str, st, now: float) -> bool:
        """上一轮还忙着、并且已经超过这个会话的看门狗时限。

        入口（新消息到来）和定时器必须同一口径：以前入口写死 300 秒，
        把 watchdog_seconds 调到 600 的群，第 301 秒来一条消息就被提前
        收束，和设置页写的秒数对不上（M01）。
        """
        if not st.busy or not st.busy_since:
            return False
        # 用户 m01587：有 attempt 时以它的 deadline 为准——那是「无进展」窗口，
        # 每步模型 / 工具回来都会往后推；没有 attempt 的轮（轮次起点）仍按整轮算。
        attempt = self._reply_attempts.get(sid)
        if attempt is not None and not attempt.expired:
            try:
                return asyncio.get_running_loop().time() >= attempt.deadline
            except RuntimeError:
                pass
        return (now - st.busy_since) > self._watchdog_seconds(sid)

    def _watchdog_seconds(self, sid: str = "") -> float:
        """看门狗到底等多少秒（设置页的「看门狗超时」，用户 2026-10-24 第 4 条）。

        BUSY_WATCHDOG 只是老默认值；用户把 watchdog_seconds 调小，这里立刻跟着走。
        兜底 max(1.0, ...)：0/负数/脏值不能变成「投递完立刻强释放」，那会把
        正常轮全掐死。
        """
        try:
            raw = self._c("watchdog_seconds", sid)
        except Exception:
            raw = None
        try:
            value = float(raw if raw is not None else BUSY_WATCHDOG)
        except (TypeError, ValueError):
            value = BUSY_WATCHDOG
        return max(1.0, value)

    def _watchdog_total_seconds(self, sid: str = "") -> float:
        """整轮回复的总时长上限（设置页的「整轮时长上限」，用户 m01587）。

        无进展窗口只保证「一直在动就不会被掐」，但一轮要是无限多步，总得有个头。
        默认 600 秒；比单步窗口还小时按单步窗口算，否则正常一轮刚起步就被总上限掐掉。
        """
        try:
            raw = self._c("watchdog_total_seconds", sid)
        except Exception:
            raw = None
        try:
            value = float(raw if raw is not None else BUSY_WATCHDOG_TOTAL)
        except (TypeError, ValueError):
            value = BUSY_WATCHDOG_TOTAL
        return max(1.0, value, self._watchdog_seconds(sid))

    def _touch_reply_progress(self, sid: str, owner=None) -> None:
        """有进展就续期：模型返回、工具结果、下一次模型调用都算（用户 m01587）。

        多步搜索每步 30~70 秒，按整轮 180 秒算必然被掐；改成按「多久没动静」算，
        真卡住仍然会释放。整轮另有总时长上限，不会无限续下去。
        """
        sid = normalize_sid(sid)
        attempt = self._reply_attempts.get(sid)
        if attempt is None or attempt.expired:
            return
        if owner is not None and attempt.owner != owner:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        now = loop.time()
        attempt.last_progress = now
        deadline = now + self._watchdog_seconds(sid)
        hard = getattr(attempt, "hard_deadline", None)
        if hard is not None and deadline > hard:
            deadline = hard
        attempt.deadline = deadline

    def _arm_watchdog(self, sid: str, st) -> None:
        """Expire the owning round at the configured deadline, not merely unlock it.

        用户 m01587：deadline 会被 _touch_reply_progress 往后推，所以这里不能只睡一次——
        醒来先看 deadline 有没有变，变了就接着睡到新的点。
        """
        started = st.busy_since
        flow = self._input_flow(sid)
        epoch = flow.epoch
        idle = self._watchdog_seconds(sid)
        fallback = asyncio.get_running_loop().time() + max(0.0, started + idle - time.time())
        previous = self._watchdogs.pop(sid, None)
        if previous is not None and previous is not asyncio.current_task() and not previous.done():
            previous.cancel()

        async def _wait():
            try:
                while True:
                    attempt = self._reply_attempts.get(sid)
                    deadline = getattr(attempt, "deadline", None) if attempt is not None else None
                    if deadline is None:
                        deadline = fallback
                    delay = deadline - asyncio.get_running_loop().time()
                    if delay > 0:
                        await asyncio.sleep(delay)
                        continue
                    async with flow.lock:
                        if (self._closed or not st.busy or st.busy_since != started
                                or flow.epoch != epoch):
                            return
                        attempt = self._reply_attempts.get(sid)
                        if (attempt is not None and not attempt.expired
                                and asyncio.get_running_loop().time() < attempt.deadline):
                            continue
                        await self._expire_reply_locked(sid, flow, st)
                    return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(f"[multi-decision] 看门狗异常 sid={sid}")

        self._watchdogs[sid] = asyncio.get_running_loop().create_task(_wait())

    def _watchdog_record_failure(self, sid: str, st) -> None:
        """把被看门狗强释放的这一轮按「失败」记下来（用户 m01927）。

        _handle_final 的失败路径会 flush 一条 failed 记录并登记成重试原轮；
        看门狗抢在结算之前放行，那条路径根本走不到，于是这一轮在走势图上
        凭空消失。这里补同样的两步：登记出错原轮（后面重试成功也绑回这根
        柱子，柱子保持红色并写明重试次数）+ 落一条 failed 记录（柱子存在）。
        """
        try:
            eid = str(self._active_rounds.get(sid, "") or "")
            if not eid:
                # 用户 m38360：这一轮还没拿到编号就被强释放（请求压根没发出去，
                # 或卡在决策前的等待里）。以前这里直接 return，于是整轮在请求
                # 记录、账本、决策记录里全都查不到，页面上看着「什么都没发生」。
                self._record_orphan_failure(sid, st, prefix="watchdog")
                return
            # 这一轮不会再有 final 了，round_end 只能在这里补，否则统计里它凭空消失
            self._log_failed_round(sid, eid, st, st.last_error or "请求失败")
            self._record_retry_error(sid, eid)
            # 健康条要知道「最近一次被强释放的是哪一轮、后来重试了几次、成了没有」
            # （用户 2026-10-24 图3）。这里只记身份，次数与结果读的时候现取。
            self._watchdog_last = {
                "sid": sid,
                "root_event_id": eid,
                "ts": time.time(),
                "attempts": int(getattr(st, "retry_count", 0) or 0),
                "retry_event_id": "",
                "recovered_by": "",
                "recovered_ts": 0.0,
            }
            if self.request_log is None:
                return
            self.request_log.flush(
                sid, replied=False, event_id=eid,
                extra={"failed": True, "outcome": "failed",
                       "error": st.last_error or "请求失败", "watchdog_released": 1,
                       **self._reply_meta_of(sid, eid)})
        except Exception:
            logger.exception("[multi-decision] 看门狗落盘失败记录异常（已吞掉）")

    # ------------------------------------------------------------------ 日志

    def _is_retry_round(self, sid: str, eid: str) -> bool:
        """这一轮是不是「重试产生的」（round_end 里的 is_retry）。

        _bind_retry_round 会把每轮挂到它的根 event_id 上：原始轮 root == 自己，
        重试轮 root == 原始轮的 event_id。所以看根就知道，不用猜 st.retry_count
        （原始失败轮在写 round_end 之前就已经把 retry_count +1 了，那个数不能当信号）。
        缺键时退回 retry_history（重试链路自己持久化的那份），再没有就说不是重试 ——
        宁可少报重试，也不能把普通轮标成重试。
        """
        if not sid or not eid:
            return False
        try:
            root = str(self._round_roots.get((sid, eid), "") or "")
            if root:
                return root != str(eid)
            if self.retry_history is not None:
                summary = self.retry_history.summary(sid, eid)
                if summary:
                    root = str(summary.get("root_event_id") or "")
                    if root:
                        return root != str(eid)
        except Exception:
            logger.exception("[multi-decision] 判定重试轮失败（当非重试处理）")
        return False

    def _log_failed_round(self, sid: str, eid: str, st, error: str = "") -> None:
        """给「这一轮最终失败」补一条 round_end（用户 2026-10-24 第 2 条）。

        以前 round_end 只在 _handle_final 里写，而看门狗兜底、异常钩子这两条路
        根本等不到 final —— 于是「最近 24 小时」里只剩成功轮的结算（实测 173 条
        round_end 全是 replied），卡片上的成功率永远是 100%。失败轮一律写
        failed=True / replied=False / outcome=failed，并标上 is_retry。
        同一个 event_id 只写一次（final 后面又来了也不重复记，免得 rounds 虚高）。
        """
        if not sid or not eid or st is None:
            return
        key = (sid, eid)
        if key in self._round_end_logged:
            return
        self._round_end_logged[key] = time.time()
        try:
            self._write_log(
                sid, "round_end",
                extra={
                    "replied": False,
                    "failed": True,
                    "event_id": eid,
                    "reason": getattr(st, "last_trigger_reason", ""),
                    "is_retry": self._is_retry_round(sid, eid),
                },
            )
        except Exception:
            logger.exception("[multi-decision] 补写失败轮 round_end 失败（已吞掉）")

    @staticmethod
    def _msg_ts_of(message, now: float = 0.0) -> int:
        """用户真正发出这条消息的时刻（秒）。

        用户 m01875 第 4 条：消息日志要留下发言时间，精确到秒。平台消息自带
        timestamp（各适配器都是 epoch 秒），有就用它；没有才退回收到它的时刻。
        个别适配器给的是毫秒，这里顺手归一。
        """
        try:
            ts = int(getattr(message, "timestamp", 0) or 0)
        except (TypeError, ValueError):
            ts = 0
        if ts > 100000000000:      # 毫秒（1e11 秒 ≈ 5138 年，正常时间戳不会这么大）
            ts //= 1000
        if ts > 0:
            return ts
        try:
            return int(now or time.time())
        except (TypeError, ValueError):
            return int(time.time())

    def _write_log(self, sid, result, extra: Optional[dict] = None,
                   msg_ts: Optional[int] = None) -> None:
        """消息日志：只记统计要用的字段，正文不落盘（用户 m19238）。

        一行 = 一次事件：收下一条消息（counting / 各种 skip）、一次触发
        （trigger）、一轮结算（round_end）。落盘的键只有 ts / sid / result
        和 extra 里那几个（reason / event_id / replied / failed / is_retry /
        message_logged），外加 msg_ts——用户真正发出这条消息的时刻（秒，
        用户 m01875 第 4 条）——state/decision_log.py 的统计、时段曲线与
        日志页只用这些。正文、发送者、媒体类型、计数、错误文本 v3.65 起
        不再写（日志页本来也不展示，删了省一半体积）。
        """
        # 每次落日志都是状态刚刚变化过的时刻，顺手落一次盘（内部有节流）
        self._persist_soon()
        if self.log is None:
            return
        record = {"ts": time.time(), "sid": sid, "result": result}
        if msg_ts:
            # 用户 m01875 第 4 条：留下「用户真正发出这条消息的时刻」（秒）。
            # ts 是写日志的时刻——消息被延后重放时会晚几秒，对不上发言时间。
            record["msg_ts"] = int(msg_ts)
        if extra:
            record.update(extra)
        self.log.write(record)

    # ------------------------------------------------------------------ 生命周期

    def _preserve_shutdown_input(self, sid, flow) -> None:
        """Persist accepted but unadmitted input; never count, trigger or publish."""
        if self.window is None:
            return
        # 用户 m05550：重试轮摘下的待发也要在关停时落回窗口，别丢。
        self._release_held_pending(sid, flow)
        waiting = ([flow.admitting] if flow.admitting is not None else []) + list(flow.deferred)
        try:
            self.window.fold_pending(sid)
        except Exception:
            logger.exception("[multi-decision] 关闭时保存现有待发失败")
        for event, arrived in waiting:
            message = getattr(event, "message", None)
            if message is None or _is_subagent_return(message):
                continue
            try:
                sender = sender_id_of(message)
                name = self._dm_name_cached(sid, sender, sender_name_of(message))
                _self_ids, _self_name = self._self_at_view(sid, message)
                text = extract_text(message, self_ids=_self_ids, self_name=_self_name)
                media = media_kind(message)
                if (getattr(event, "_mdp_video_card_skip", False)
                        or (bool(self._c("link_card_skip_context", sid))
                            and _is_pure_video_card(message, text, media))):
                    continue
                self.window.push_pending(sid, sender, name, text, media, arrived,
                    raw_line_of(message, text, sender, name, arrived,
                                self_ids=_self_ids, self_name=_self_name),
                    files=file_refs_of(message),
                    self_ids=_self_ids,
                    at_self_names=self_at_names_of_message(message, _self_ids, _self_name))
                self.window.fold_pending(sid)
            except Exception:
                logger.exception("[multi-decision] 关闭时保存隔离输入失败")
        flow.admitting = None

    async def shutdown(self) -> None:
        self._closed = True
        self._reply_media.close()
        self._reply_delivery.close(retain=True)
        self._reply_publication.close()
        for attempt in self._reply_attempts.values():
            attempt.expired = True
            self._stop_reply_event(attempt.event)
        for flow in self._input_flows.values():
            flow.epoch += 1  # invalidate suspended media/request/decision work first
        current = asyncio.current_task()
        running = (set(self._tasks) | set(self._watchdogs.values()) | set(self._retries.values())
                   | set(self._input_tasks) | set(self._reply_tasks))
        running |= {flow.runner for flow in self._input_flows.values() if flow.runner is not None}
        running = {task for task in running if task is not None and task is not current and not task.done()}
        for task in running:
            task.cancel()
        if running:
            # A host publication may suppress cancellation; never hang unload on it.
            done, pending = await asyncio.wait(running, timeout=1.0)
            for task in done:
                if not task.cancelled():
                    task.exception()
            for task in pending:
                task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        for sid, flow in list(self._input_flows.items()):
            try:
                await self._discard_subagent_input(sid, flow)
            except Exception:
                logger.exception("[multi-decision] 清理未投递的子代理回传失败")
            if flow.phase != "idle":
                # Teardown is exclusive (_closed + invalidated epochs). Do not wait
                # on a media/host lock held by a cancellation-resistant coroutine.
                await self._settle_input_locked(sid, flow, drain=False, discard=False)
            self._preserve_shutdown_input(sid, flow)
            flow.epoch += 1
            flow.ready.clear()
            flow.active.clear()
            flow.deferred.clear()
        self._input_flows.clear()
        self._input_tasks.clear()
        self._reply_attempts.clear()
        self._reply_tasks.clear()
        for sid, root in self._retry_roots.items():
            self._retry_status(sid, root, "cancelled")
        if self.store is not None:
            try:
                self.store.flush(self._persist_data())
            except Exception:
                logger.exception("[multi-decision] 关闭前保存会话状态失败")
        for st in self._states.values():
            task = st.debounce_task
            if task is not None and not task.done():
                task.cancel()
        for task in list(self._watchdogs.values()):
            try:
                if task is not None and not task.done():
                    task.cancel()
            except Exception:
                pass
        for task in list(self._retries.values()):
            try:
                if task is not None and not task.done():
                    task.cancel()
            except Exception:
                pass
        self._retries.clear()
        self._watchdogs.clear()
        self._last_events.clear()
        self._active_rounds.clear()
        self._round_jitter.clear()
        self._round_decision.clear()
        self._round_errors.clear()
        self._round_tool_refs.clear()
        self._settled_rounds.clear()
        self._retry_events.clear()
        self._retry_roots.clear()
        self._reply_order_proofs.clear()
        self._cleared_retry_rounds.clear()
        self._round_roots.clear()
        self._round_end_logged.clear()
        for task in list(self._tasks):
            if not task.done():
                task.cancel()
        self._tasks.clear()
        self._states.clear()

    def _should_trigger(self, st: SessionState) -> bool:
        """这条消息该不该触发（只问结果，不管口径）。"""
        return self._judge(st)[0]
