"""进阶决策（两段式）：先用实时窗口问一遍模型「要不要回」，要回再走完整 agent。

用户 m05749 / m05834 / m05856 / m05902。

原来的流程是一段式：判定（计数/概率/曲线/动态调整）一过，就直接
flush_session_messages 让框架带着完整系统提示词跑 agent。进阶模式在两段之间
插一层：把实时窗口（还没有系统提示词、没有工具、没有记忆）摊成一段聊天记录，
交给一个便宜/快的模型判断「此刻该不该开口」；只有它说回，才继续走原来的完整流程。

几件事按用户的要求定死：

* 决策用的 system 由五段拼成，顺序 = 人格 → 聊天规则 → 决策提示词 → 工具说明 →
  身份环境。人格只取「纯人设正文」，不读人格里的群聊规则/私聊规则
  （用户 m05902：那两块由「聊天规则提示词」这一栏自己写）。
* 提示词只说明调用规则；工具定义随每次模型请求原生发送。执行仍用选中的工具实例，
  将 tool_calls 的结果回填，最多 tool_rounds 轮。
* 模型链：按会话选择本轮起点，重试耗尽后依次尝试可用的备用模型；成功结论才计轮。
* 回不回都要在窗口里留一条决策记录（用户 m05834）：那是 assistant 角色的一条
  固定消息，不是动态段，所以下一轮决策还能看到它。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import re
import time
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

from . import compat
from .followup_rules import FOLLOWUP_PACE, FOLLOWUP_REPEAT, PRE_R106_PACE, upgrade_stock, when_yes
from .format_plugins import decision_sticker_ready
from .model_pool import client_identity, plan_for, pool_for
from .sids import bot_name
from .image_labels import visible_image_labels
from .prefix_projection import CHAT_FORMAT_VERSION, message_id_of_text as _mid_of_text
from ..window.smart_trim import _read_json, decision_trim_status, parse_decision_trim
from .image_labels import label_tool_media_images

# v4.65（用户 m36234）：这条链路以前用模块自己的 logger，而插件的文件日志只挂在
# get_logger("multi_decision") 上——「决策带图失败」这类告警压根没写进 log.log，
# 事后想查「带图那次到底为什么没成」无从查起。跟 engine / request_log 用同一个。
try:  # 离线测试里 core 不一定在
    from core.logging_manager import get_logger as _plugin_logger  # type: ignore
except Exception:  # pragma: no cover - 只在离线测试里
    _plugin_logger = None  # type: ignore
logger = _plugin_logger("multi_decision", "orange") if _plugin_logger else logging.getLogger(__name__)


def trim_prompt_from_parts(parts):
    """Find the smart-trim task by its persisted layout key.
    """
    for part in parts or []:
        try:
            if str(part.get("name") or "") == "summary_task":
                return str(part.get("text") or "")
        except AttributeError:
            continue
    return ""

try:  # 离线测试里 core 不一定在
    from core.provider import LLMRequest  # type: ignore
except Exception:  # pragma: no cover - 只在真机上有
    LLMRequest = None  # type: ignore

try:  # 离线测试里 core 不一定在
    from core.agent.tool import ToolResult  # type: ignore
except Exception:  # pragma: no cover - 老框架/测试桩没有工具结果类型
    ToolResult = None  # type: ignore


def _comparison_snapshot(messages, dynamic: str = "") -> dict:
    """只旁路观察基础聊天；记录失败不得影响模型发送。"""
    try:
        from .prefix_projection import CHAT_FORMAT_VERSION as version, build_fingerprints
        return build_fingerprints(messages, dynamic, version=version)
    except Exception:
        logger.debug("[multi-decision] 聊天比较签名不可用，退回记录估算", exc_info=True)
        return {}


# 2026-11-08（J）：最上面单独一块「角色设定」——先说清判断的人不是 bot 本身，它只负责判断。
# 正文里要指代 bot 的地方写{{bot}}，装配时换成这个会话里它自己的昵称（没设就退全局名）。
DECISION_ROLE = """### 角色设定
我不是{{bot}}，我只负责判断这条群消息此刻要不要开口。要不要说话、说什么，都是{{bot}}的事。
"""

# 决策提示词默认稿。用户 m05902 要「可以预填充一些简单通用的」，所以这里写的是一份
# 能直接用的判断规则，不是空壳；设置页首次打开时把这段当默认值显示。
# 用户 m01209（图2/图3）要求：决策词写成通用、偏「节奏控制」的版本——群里本来就是
# 话题选择性聊天，别人在说话不等于我不能接，判的是「这一句接进去会不会打断」。
# 同时把「怎么答」抽成独立的一块（DEFAULT_DECISION_FORMAT），提示词里不再出现 say：
# 决策那一步只决定回不回，不引导角色说什么。
# 2026-11-08（J）：判断规则只管回不回，凡带说话方向的措辞一律不要——原来的「接一句能
# 顺着往下走」改成「插一句不会把话打断」，原来在「该接」里的「先弄清是什么意思」挪进
# 「别接」，写成「拿不准在说什么就别硬接」。
# 结构固定五段：该接 / 别接 / 是不是在跟我说 / 分寸 / 底线。
PREVIOUS_DECISION_PROMPT = """你在判断：这条群消息，此刻要不要开口。
只判断回不回。说什么、怎么说、用什么语气，都不是这一步的事，留给下一步。
看的是节奏：这一句接进去会不会打断，现在该不该有{{bot}}的声音。

### 该接
- 有人 @{{bot}}、叫{{bot}}的名字或昵称、直接回复{{bot}}的消息——一条就够；
- 有人自我宣告（「睡了」「晚安」「早」「来了」）——一条就够；
- 有人情绪吐槽（「好累」「不想上班」）——同一个人说到第二条再接；
- 两三个人在实质聊天，{{bot}}插一句不会把话打断。别人在互相说话，不等于不该插话；
- 有人分享自己的经历；
- 有人问了个完整的问题，还没人接；
- 明显在玩梗、接梗、双关、谐音梗；
- 三个人以上围着同一个话题聊得很热——偶尔插一句，不逐轮跟。

### 别接
- 两个人或几个人正在点对点说一件具体的事（约时间、吵架、交接事情、私人约定）；
- 最近一条已经过去 5 分钟以上、中间没有新消息接着——不起话头；
- 5 分钟内有人（包括{{bot}}自己）说过差不多的话——不重复；
- 只是表情、「哈哈」「草」「6」这类附和，没有可接的内容；
- 出现不认识的词、黑话、简称，拿不准在说什么——别硬接；
- 消息里带链接：纯链接、链接加一句话、视频没有文字评论；
- 小程序、卡片分享；
- 被反复 @、反复点名，可翻来覆去只有「在吗」「人呢」「理我」这类，没有实质内容——可以拒回，不必每次都应付，等他说出真正想说的再接；
- 广告、刷屏、无意义重复、完全看不懂在聊什么。

### 这一句是不是在跟{{bot}}说
- @{{bot}}、叫{{bot}}的名字或昵称、直接回复{{bot}}的消息 → 是；
- 没有指向的「你」→ 不是；只有当「你」明显在接{{bot}}上一句时才算；
- 「前辈」「大佬」这类泛称 → 不是；
- 「bot」「机器人」→ 不是；
- @的是别人 → 不是；
- 几点钟不影响判断，凌晨深夜一样按上面走。

### 分寸
- 同一个人连着发的几条算一件事，别当成好几轮；
- 同一个话题连着回不超过 3 轮；话题换了重新算；
- 被追问时回一两轮就主动收；
- 一模一样的话由不同人说出来，只当一次触发；
- 上一轮答得不准，可以补一句，不算进连续轮数；
- 不主动分析 5 分钟前的消息；旧消息只用来理解背景，除非被当前消息直接引用或追问。

### 底线
宁可少回，不要硬回；但话题合适时也不用等着被点名。"""

# 「输出规则」独立一块（用户图3）。决策那一步只回一个判断，不替角色写台词。
# 2026-11-08（J）：reason 里不再补建议——决策只给结论，怎么回是下一步的事；
# 早前那条「理由里再补一条对回复的建议」按此撤掉。
PREVIOUS_DECISION_FORMAT = """### 怎么回答
只输出一个 JSON 对象，不要写别的，不要代码块，不要解释：
{"reply": true, "reason": "一句话理由，20 字以内，给用户看"}

reason 只说为什么回 / 为什么不回，半句话就够。
不写打算怎么回，不写往哪个方向接，不给建议——那是真正开口那一步的事。
不回就把 reply 写成 false，理由照样写清楚。

### 一次只回一个人
群里可能同时几个人在说话。回的时候挑最该回的那一个人，只对着他说；
不要一条里同时应付好几个人，也不要挨个都答一遍。"""

DECISION_REASON_GUIDE = (
    "reason 只写为什么回或不回，用本轮可核对的聊天内容作依据。"
    "通常 20 字以内；确实需要同时说明关键线索和取舍时，最多 30 字。"
)

DEFAULT_DECISION_FORMAT = """### 怎么回答
只输出一个 JSON 对象，不要写别的，不要代码块，不要解释：
{"reply": true, "reason": "有人问了完整问题，还没人接"}

""" + DECISION_REASON_GUIDE + """
不写打算怎么回，不写往哪个方向接，不给建议——那是真正开口那一步的事。
不回就把 reply 写成 false，理由照样写清楚。

### 一次只回一个人
群里可能同时几个人在说话。回的时候挑最该回的那一个人，只对着他说；
不要一条里同时应付好几个人，也不要挨个都答一遍。"""

# 用户 m36396：决策这一侧也补一段「强化格式遵守」，位置跟回复页那一块一模一样——贴在本轮消息最后。
# 回复那块讲的是「用 <msg> 包气泡、空壳代表不发」；决策只回一个判断，这块讲的是「只准吐一个 JSON」。
# 真踩过：模型不吐 JSON、只回一句聊天话（"[16:55] 判定不回（……）"），那一轮按失败算。
PREVIOUS_DECISION_FORMAT_HARD = """## 格式强化（Format）
只输出一个 JSON 对象，不加代码块或前后文字。
reply 填 true 或 false，拿不准要不要回就填 false；reason 用 20 字以内说明理由，不写要怎么回。
本轮另有明确要求的字段，也放进同一个对象；不要自加字段。"""

_OLD_DECISION_FORMAT_EXAMPLE = """
格式示例（只展示基础字段）：
{"reply": true, "reason": "有人在问我"}"""
PREVIOUS_DECISION_FORMAT_HARD_WITH_EXAMPLE = PREVIOUS_DECISION_FORMAT_HARD + _OLD_DECISION_FORMAT_EXAMPLE

_DECISION_FORMAT_CORE = """## 格式强化（Format）
只输出一个 JSON 对象，不加代码块或前后文字。
reply 填 true 或 false，拿不准要不要回就填 false。
""" + DECISION_REASON_GUIDE + """
不写怎么回。本轮另有明确要求的字段，也放进同一个对象；不要自加字段。"""
PRE_R106_FORMAT_HARD = _DECISION_FORMAT_CORE + _OLD_DECISION_FORMAT_EXAMPLE
_DECISION_EXAMPLE_JSON = '{"reply": true, "reason": "有人在问{{bot}}"}'
DECISION_FORMAT_HARD = _DECISION_FORMAT_CORE + "\n格式示例（只展示基础字段）：\n" + _DECISION_EXAMPLE_JSON


def render_decision_format(text: str, name: str) -> tuple[str, str]:
    """只展开新版示例中的昵称，布局里始终保留模板原文。"""
    if _DECISION_EXAMPLE_JSON not in text:
        return text, ""
    example = _DECISION_EXAMPLE_JSON.replace("{{bot}}", json.dumps(name, ensure_ascii=False)[1:-1])
    return text.replace(_DECISION_EXAMPLE_JSON, example), example


# Match previously saved built-ins without changing custom copies.
LEGACY_DECISION_FORMAT_HARD = """## 格式强化（Format）
只输出一个 JSON 对象，前后不写任何字、不加代码块，字段名照抄：
{"reply": true, "reason": "一句话理由，20 字以内"}
{"reply": false, "reason": "一句话理由，20 字以内"}
reply 只能是 true 或 false；想说的都写进 reason；拿不准写 false。"""

# Keep the original round's field requirements on format retries.
DECISION_RETRY_NOTE = """上一条格式不对。这一次只输出一个 JSON 对象，保留本轮要求的字段，不加代码块或前后文字。"""

_STICKER_EMOTION_LIMIT = 24
DECISION_STICKER_RULE = f"""### 决策直发表情包（可选）
上面的标签仅供参考，决策仍只输出一个 JSON 对象，不输出 XML。
只有适合单独发一张表情包时，才在同一个对象中写 "reply": false，并增加 "sticker_plus" 字段。
值只填一个情绪短语（最多 {_STICKER_EMOTION_LIMIT} 字，只用汉字或字母，词间可用空格），不写标签或正文。
需要普通回复时写 "reply": true；保持沉默时写 "reply": false。这两种情况都不要写 "sticker_plus"。
照常填写 reason；本轮如要求 trim，也一起填写。"""

# 老版本的默认决策提示词（带 say 字段、偏保守那版）。用户在设置页存过一次，这段文字
# 就落进了配置里；光改上面的常量不会生效，所以读配置时按「逐字相同」认出来换成新稿。
# 用户 m01209 图3：决策词不要引导角色说什么，say 这段说明必须消失。
LEGACY_DECISION_PROMPT = """你是群里的「要不要开口」判断器。读完人设、聊天规则和下面的聊天记录，
只回答一件事：此刻这一句，我该不该接。

该接：
- 有人 @ 我、叫我的名字、或者直接回复我的消息；
- 话题我确实有话说，接一句能顺着聊下去；
- 有人在提问，而没有人接。

不该接：
- 只是表情、图片、「哈哈」「草」这类附和，没有可接的内容；
- 广告、刷屏、无意义重复、纯链接；
- 刚回过不久，再回就是刷屏；
- 看不懂在说什么。

宁可少回，不要硬回。只输出一个 JSON 对象，不要写别的：
{"reply": true, "reason": "一句话理由，20 字以内，给用户看", "say": "如果回，打算往哪个方向说，一句话，可留空"}
不要回就把 reply 写成 false，reason 照样写清楚。"""


def migrate_prompt(text):
    """老默认稿 -> 新稿。用户自己改过的（差一个字都算改过）原样返回，绝不覆盖。"""
    got = str(text or "")
    if not got.strip():
        return DEFAULT_DECISION_PROMPT
    if got in (PREVIOUS_DECISION_PROMPT, LEGACY_DECISION_PROMPT):
        return _PRE_R106_DECISION_PROMPT
    return upgrade_stock("decision_prompt", got, _PRE_R106_DECISION_PROMPT)


# 用户 m01209 图2：决策规则可以拆成几个小模块写。这几条是「＋ 新增模块」里能直接挑的
# 骨架，挑出来就是一块能改的正文，不用把整段判断规则全塞在一块里。
# 2026-11-08（J）：骨架对齐默认稿的五个小标题，标题写法也跟默认稿一致（### ）。
_DECISION_CONVERSATION = """- 吐槽已经说清发生了什么、话也说完了，一条就可以接；只有「好累」「好烦」这类空泛情绪，或话还没说完，先等；
- 公开讨论有明确话头，{{bot}}接一句不会打断，就可以接，不用等点名；"""
_WHEN_NO_START = """### 别接
- 明确在等别人回答，或其他人正在点对点处理具体的事（约时间、吵架、交接事情、私人约定），不抢这条；同轮其他公开话题照常判断；
"""
_ANSWERED = ("- 群友已经答到关键点、没有明显错误，就算问题接着{{bot}}的上句话，也不抢答。"
             "关键问题还没解决、有人明显误解，或又点名请{{bot}}确认时，再判断要不要接；\n")
_WHEN_NO_REST = """- 最近一条已经过去 5 分钟以上、中间没有新消息接着——不起话头；
- """ + FOLLOWUP_REPEAT + """；
- 只是表情、「哈哈」「草」「6」这类附和，没有可接的内容；
- 出现不认识的词、黑话、简称，拿不准在说什么——别硬接；
- 消息里带链接：纯链接、链接加一句话、视频没有文字评论；
- 小程序、卡片分享；
- 被反复 @、反复点名，可翻来覆去只有「在吗」「人呢」「理我」这类，没有实质内容——可以拒回，不必每次都应付，等他说出真正想说的再接；
- 广告、刷屏、无意义重复、完全看不懂在聊什么。"""
PRE_R115_WHEN_NO = _WHEN_NO_START + _WHEN_NO_REST
DECISION_SKELETONS = (
    ("when-yes", "该接", when_yes("该接", _DECISION_CONVERSATION)),
    ("when-no", "别接", _WHEN_NO_START + _ANSWERED + _WHEN_NO_REST),
    ("who", "是否对我说", """### 这一句是不是在跟{{bot}}说
- @{{bot}}、叫{{bot}}的名字或昵称、直接回复{{bot}}的消息 → 是；
- 没有指向的「你」→ 不是；只有当「你」明显在接{{bot}}上一句时才算；
- 「前辈」「大佬」这类泛称 → 不是；
- 「bot」「机器人」→ 不是；
- @的是别人 → 不是；
- 几点钟不影响判断，凌晨深夜一样按上面走。"""),
    ("pace", "分寸", FOLLOWUP_PACE),
    ("bottom", "底线", """### 底线
没点名不是不回的理由。有明确话头、接了不打断就可以接；没话头或会打断，就不硬接。"""),
)

# Build the full default from the same editable blocks used by the layout.
_PREVIOUS_DECISION_SECTIONS = PREVIOUS_DECISION_PROMPT.split("\n\n### ")
DEFAULT_DECISION_PROMPT = "\n\n".join((_PREVIOUS_DECISION_SECTIONS[0], *(text for _, _, text in DECISION_SKELETONS)))
PRE_R106_DECISION_RULES = {
    "decision-skel-when-yes": when_yes("该接", _DECISION_CONVERSATION, previous=True),
    "decision-skel-pace": PRE_R106_PACE,
}
_LEGACY_RULE_TARGETS = {**PRE_R106_DECISION_RULES, "decision-skel-when-no": PRE_R115_WHEN_NO}
_PRE_R106_DECISION_PROMPT = "\n\n".join((
    _PREVIOUS_DECISION_SECTIONS[0],
    *(_LEGACY_RULE_TARGETS.get("decision-skel-" + key, text) for key, _, text in DECISION_SKELETONS),
))
_DECISION_RULE_UPGRADES = {
    "decision-skel-" + key: ("### " + old, _LEGACY_RULE_TARGETS.get("decision-skel-" + key, text))
    for (key, _, text), old in zip(DECISION_SKELETONS, _PREVIOUS_DECISION_SECTIONS[1:], strict=True)
    if "### " + old != text
}


def migrate_decision_rule_module(module_id: str, text: str) -> str:
    """Upgrade exact previous stock text in its original module only."""
    upgrade = _DECISION_RULE_UPGRADES.get(module_id)
    if upgrade is None:
        return text
    old, current = upgrade
    return current if text == old else upgrade_stock(module_id, text, current)


# 「聊天规则提示词」默认稿。用户 m05902 要求注释里写清楚写什么（语气、喜欢聊什么），
# 并预填一份简单的示例，所以这段既是说明也是模板。
DEFAULT_CHAT_RULES = """【说话语气】口语、短句，像群里一个正常人随手打字；不用书面语，不写「首先/其次/总之」。
【喜欢聊什么】二次元、游戏、动画画风、日常吐槽；感兴趣的话题就接一句，不感兴趣就略过。
【不聊什么】政治、别人的隐私、看不懂的梗不硬接。
【分寸】别人在说正事、吵架、发广告时不插嘴；被点到名才正经回答。
【长度】一般一两句，最多三行。"""


# 用户 m10866：① 工具不一定是查资料/算数这类外部信息，也可能是功能类（发图、记东西…），
# 第一句不能只写「需要外部信息」；② 轮数不能写成「最多 N 轮」——设置里的 N 是「工具执行
# 轮数」，之后还有最后一轮专门用来给结论/写回复，写成「最多 N 轮」会让模型以为第 N 轮就
# 得收尾；③ 一轮能并发调几个也跟设置走。两个数都用命名占位符传。
_TOOL_CALL_RULES = """需要用到工具才能办的事（查资料、算数、看时间，或者执行某个功能）可以调工具；一轮里可以同时调多个，最多 %(calls)d 个。
按本次请求的工具定义调用：name 原样填写工具名，参数放在 arguments 里，必填参数不能省略。不存在 tool、tools、functions 这种通用名。"""

TOOL_HEAD = _TOOL_CALL_RULES + """
工具结果会贴回给你，看到结果后再继续判断。工具最多执行 %(rounds)d 轮，之后还有最后一轮——那一轮不能再调工具，要直接给出结论：回还是不回。"""

# 回复工具轮数不含执行器额外预留的纯回复步。
# 给「看完工具结果再写回复」——%(rounds)d 传的是「回复侧最大循环轮数 − 1」，不是决策那边的数。
REPLY_TOOL_HEAD = _TOOL_CALL_RULES + """
工具结果会贴回给你，看到结果后再继续。工具最多执行 %(rounds)d 轮，之后还有最后一轮——那一轮不能再调工具，要用来写回复。
如果到最后一轮仍没有合适的结果，就直接回复告知。"""

# 用户 m5472：工具之间用一根线分开，工具多的时候一眼能数清是哪几个。
# 用制表符的横线（U+2500）而不是 --- 之类的 Markdown 语法：预览是等宽 pre，
# 模型那边也是纯文本，一行连续的横线在两边都读作「分隔」，不会被当成列表项。
TOOL_ROW_SEP = "─" * 20


# ---------- 工具 schema（用户 m29525 第 5 条） ----------
# Execution checks and argument error messages use the original tool schema.
def _tool_schema(tool) -> dict:
    """取工具 schema。宿主 BaseTool.get_schema() 与 _LegacyFuncTool.get_schema() 都返回 dict。"""
    if isinstance(tool, dict):
        fn = tool.get("function")
        return fn if isinstance(fn, dict) else tool
    getter = getattr(tool, "get_schema", None)
    if callable(getter):
        try:
            got = getter()
            if isinstance(got, dict):
                return got
        except Exception:
            logger.debug("[multi-decision] 读工具 schema 失败", exc_info=True)
    schema = {}
    for key in ("name", "description", "parameters", "input_schema"):
        value = getattr(tool, key, None)
        if value is not None:
            schema[key] = value
    return schema


def _tool_parameters(tool) -> dict:
    """工具的 JSON Schema 参数表（properties/required）；没有就返回 {}。"""
    schema = _tool_schema(tool)
    params = schema.get("parameters") if isinstance(schema, dict) else None
    if not isinstance(params, dict):
        params = schema.get("input_schema") if isinstance(schema, dict) else None
    return params if isinstance(params, dict) else {}


def _tool_required(tool) -> list:
    params = _tool_parameters(tool)
    return [str(k) for k in (params.get("required") or []) if str(k).strip()]


def _tool_name(tool) -> str:
    schema = _tool_schema(tool)
    return str(schema.get("name") or getattr(tool, "name", "") or "").strip()


def _param_rows(tool) -> list:
    """参数一行一个：query: string，必填 / topic: string。"""
    params = _tool_parameters(tool)
    props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
    required = _tool_required(tool)
    rows = []
    for key, prop in props.items():
        prop = prop if isinstance(prop, dict) else {}
        rows.append("%s: %s" % (key, str(prop.get("type") or "string"))
                    + ("，必填" if key in required else ""))
    # required 里列了、properties 里没写的也要写出来，否则模型永远不知道该给什么。
    for key in required:
        if key not in props:
            rows.append("%s，必填" % key)
    return rows


def _tool_signature(tool, name: str = "") -> str:
    """一行调用格式：search(query: string，必填、topic: string)。"""
    sname = name or _tool_name(tool)
    rows = _param_rows(tool)
    return ("%s(%s)" % (sname, "、".join(rows))) if rows else sname


def _tool_params_help(tool) -> str:
    """工具说明里那一截参数：query: string，必填；topic: string。"""
    rows = _param_rows(tool)
    if not rows:
        return ""
    if len(rows) > 10:
        rows = rows[:10] + ["…（共 %d 个）" % len(rows)]
    return "；".join(rows)


def _missing_required(tool, args) -> list:
    """这次调用缺了哪些必填参数。空串也算没给：search(query="") 什么也查不到。"""
    given = args if isinstance(args, dict) else {}
    return [k for k in _tool_required(tool)
            if k not in given or given.get(k) is None or given.get(k) == ""]


def _arg_error_text(tool, name: str, args) -> str:
    """缺必填参数时回喂给模型的东西：缺什么、正确格式、它发的是什么。"""
    missing = _missing_required(tool, args)
    got = (json.dumps(args, ensure_ascii=False, sort_keys=True)
           if isinstance(args, dict) else repr(args))
    return ("参数不对：%s 少了必填参数 %s，这次没有执行。正确调用格式是 %s；你发的是 arguments=%s。"
            "请重新调用，name 写 \"%s\"，arguments 里至少要有 %s。"
            % (name, "、".join(missing), _tool_signature(tool, name), got,
               name, "、".join(missing)))


def guard_tool_call(ctx) -> bool:
    """宿主 ON_TOOL_CALL 钩子入口：缺必填参数就回喂，跳过真正的工具执行。

    只处理已经解析到的工具；工具名不存在时宿主在进入钩子之前就直接回
    "not implemented" 了，那一段由决策链自己的 preflight 负责。
    """
    tool = getattr(ctx, "tool", None)
    args = getattr(ctx, "arguments", None)
    if tool is None or not isinstance(args, dict):
        return False
    if not _missing_required(tool, args):
        return False
    name = _tool_name(tool) or "?"
    try:
        ctx.set_result(_arg_error_text(tool, name, args))
    except Exception:
        logger.debug("[multi-decision] 工具参数兜底失败", exc_info=True)
        return False
    return True


def _unknown_tool_text(name: str, names) -> str:
    """工具名不存在：把可用的名字原样列出来，别只回一句「没有这个工具」。"""
    avail = [str(n) for n in (names or []) if str(n).strip()]
    shown = "、".join(avail[:12])
    if len(avail) > 12:
        shown += "…（共 %d 个）" % len(avail)
    return ("没有这个工具：%s，这次没有执行。可用的工具只有：%s。"
            "调工具时 name 必须原样写上面其中一个（比如 %s），不存在 tool、tools、functions 这类通用名。"
            % (name, shown or "（无）", avail[0] if avail else "search"))


def _args_parse_text(name: str, raw, tool=None) -> str:
    """arguments 不是 JSON 对象时回喂：以前静默当成 {}，模型只会看到 Python TypeError。"""
    sig = ("正确调用格式是 %s；" % _tool_signature(tool, name)) if tool is not None else ""
    props = list((_tool_parameters(tool).get("properties") or {})) if tool is not None else []
    keys = (_tool_required(tool) if tool is not None else []) or props or ["query"]
    example = json.dumps({k: ("要查的内容" if k == "query" else "…") for k in keys},
                         ensure_ascii=False)
    return ("arguments 不是合法的 JSON 对象：%s。这次没有执行。%s"
            "arguments 必须是 JSON 对象，例如 %s。"
            % (repr(raw)[:200], sig, example))


# 模型回「回」的各种写法。判断句只认这些，其余一律当「不回」——宁可漏，不要硬回。
_YES = {"true", "yes", "y", "1", "reply", "回", "回复", "要回", "该回", "是"}
_NO = {"false", "no", "n", "0", "skip", "不回", "不用回", "略过", "否"}


def _field(obj, key, default=None):
    """框架消息是 OpenAIMessage 对象、测试里是 dict，两种都要能取。"""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


_RE_BOT_MSG = re.compile(r"<msg\b[^>]*>([\s\S]*?)</msg>", re.S)
_RE_BOT_TEXT = re.compile(r"<text>([\s\S]*?)</text>", re.S)
_RE_USER_LINE = re.compile(
    r"^\s*\[(?P<time>[^\]]{1,24})\]\s*"
    r"(?:\[message_id:[^\]]*\]\s*)?"
    r"\[user_nickname:\s*(?P<nick>[^,\]\n]+)(?:,[^\]]*)?\]\s*\|?\s*"
    r"(?P<body>[\s\S]*)$"
)


def _clean_bot(text) -> list:
    """我发出去的气泡在窗口里是一串 <msg ...><text>…</text></msg>，决策时只留说的话。

    一次回了好几条就会有好几行；每条前面带上时间，跟群友那几行一个样子。
    """
    raw = str(text or "").strip()
    if not raw:
        return []
    blocks = _RE_BOT_MSG.findall(raw)
    if not blocks:
        return [raw]
    rows = []
    for block in blocks:
        m = _RE_BOT_TEXT.search(block)
        body = (m.group(1) if m else block).strip()
        if not body:
            continue
        t = re.search(r"<time>([^<]*)</time>", block)
        rows.append(("[%s] " % t.group(1).strip() if t else "") + body)
    return rows or [raw]


def _clean_user(text) -> str:
    """群友那行原本是 [时间] [message_id: …] [user_nickname: 谁, user_id: …] | 内容。

    决策模型只需要「时间 · 谁 · 说了什么」（用户 m05902），id 那堆只会白吃 token。
    """
    raw = str(text or "").strip()
    m = _RE_USER_LINE.match(raw)
    if not m:
        return raw
    nick = m.group("nick").strip()
    body = m.group("body").strip()
    # 插件会在 meta 和「|」之间插一个唤醒标记 [@你]。这里不把它当正文，改成
    # 「（叫你）」挂在名字后面——决策模型要一眼看出这条是在叫它（用户 m12833）。
    you = False
    if body.startswith("[@你]"):
        you = True
        body = body[len("[@你]"):].lstrip()
    if body.startswith("|"):
        body = body[1:].lstrip()
    if not body:
        return raw if not you else "[%s] %s（叫你）" % (m.group("time").strip(), nick)
    return "[%s] %s%s：%s" % (
        m.group("time").strip(), nick, "（叫你）" if you else "", body)


# 2026-11-08（J）：决策注记不是它自己说的话。摊聊天记录时以前一律挂它的名字，
# 看起来跟它真说过的一句一模一样；注记只留「[HH:MM] [对当前聊天消息的决策建议] …」这个长相。
_NOTE_NAMES = ("对当前聊天消息的决策建议", "对以上聊天记录的决策建议")
_NOTE_DECL = "[对当前聊天消息的决策建议] "
_NOTE_TIME_RE = re.compile(r"^\s*\[\s*(\d{1,2}:\d{2})\s*\]\s*")
_NOTE_DECL_RE = re.compile(r"^\s*\[(?:对当前聊天消息的决策建议|对以上聊天记录的决策建议)\]\s*")


def _is_note_msg(msg) -> bool:
    """这条窗口消息是不是我们自己塞进上下文的决策注记。"""
    try:
        if str(_field(msg, "role") or "").strip().lower() != "assistant":
            return False
        if bool(_field(msg, "dec")):
            return True
        if str(_field(msg, "name") or "").strip() in _NOTE_NAMES:
            return True
        text = _text_of(_field(msg, "content")).lstrip()
    except Exception:
        return False
    if text.startswith("[决策记录]"):
        return True
    rest = _NOTE_TIME_RE.sub("", text)
    if _NOTE_DECL_RE.match(rest):
        return True
    return rest.startswith(("建议回复", "建议不回", "判定要回", "判定不回"))


def _note_line(line: str) -> str:
    """注记行去掉名字，补上「[对当前聊天消息的决策建议]」这个声明。"""
    s = str(line or "").strip()
    if s.startswith("[决策记录]"):
        # 老记录自带这个抬头，换成新的声明，不再叠一层。
        s = s[len("[决策记录]"):].strip()
    m = _NOTE_TIME_RE.match(s)
    if m:
        rest = s[m.end():]
        if _NOTE_DECL_RE.match(rest):
            return s
        return "[%s] %s%s" % (m.group(1), _NOTE_DECL, rest)
    if _NOTE_DECL_RE.match(s):
        return s
    return _NOTE_DECL + s


def _text_of(value) -> str:
    """把消息 content 摊成纯文本（多模态只取 text 段）。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        out = []
        for part in value:
            if isinstance(part, dict):
                if str(part.get("type") or "") == "text":
                    out.append(str(part.get("text") or ""))
                elif "text" in part and not part.get("type"):
                    out.append(str(part.get("text") or ""))
            elif isinstance(part, str):
                out.append(part)
        # 文字分段本来就是直接相连的（如正文 +「〔同图 #N〕」编号）：中间不能补换行，
        # 否则原文里图片编号会被挤到单独一行。
        return "".join(x for x in out if x)
    return str(value)


def _tool_calls_of(msg) -> list:
    """把一条消息上的 tool_calls 规整成能直接发给上游的纯 dict 列表（v4.92，用户 m13535）。

    框架记忆里是对象、测试里是 dict，字段还可能只给了一半；上游只认
    {"id", "type": "function", "function": {"name", "arguments"}}，这里补齐，
    取不到 id 或函数名的调用直接跳过（发出去只会让整轮 422）。
    """
    out = []
    for c in (_field(msg, "tool_calls") or []):
        cid = str(_field(c, "id") or "").strip()
        fn = _field(c, "function") or {}
        name = str(_field(fn, "name") or "").strip()
        args = _field(fn, "arguments")
        if not cid or not name:
            continue
        if not isinstance(args, str):
            try:
                args = json.dumps(args if args is not None else {}, ensure_ascii=False)
            except Exception:
                args = "{}"
        out.append({"id": cid, "type": "function",
                    "function": {"name": name, "arguments": args or "{}"}})
    return out


def _strip_fence(text: str) -> str:
    """去掉 markdown 代码围栏与前后废话，只留下 JSON 那一坨。"""
    s = str(text or "").strip()
    if not s:
        return ""
    fence = re.search(r"```(?:json|JSON)?\s*([\s\S]*?)```", s)
    if fence:
        s = fence.group(1).strip()
    i = s.find("{")
    j = s.rfind("}")
    if i >= 0 and j > i:
        s = s[i:j + 1]
    return s.strip()


def parse_decision(text: str):
    """把模型输出解析成 {"reply": bool, "reason": str, "say": str}。

    解析不出来返回 None——调用方据此当成「失败」，交给重试 / fallback 决定，
    而不是瞎猜一个结论。
    """
    body = _strip_fence(text)
    if not body:
        return None
    data = None
    try:
        data = json.loads(body)
    except Exception:
        # 2026-11-18 审查 M06：以前这里用正则从任意文字里抓 "reply": true 当结论。
        # 模型只回了半句解释、或者说明里带了 reply 字样，都会被当成「解析成功」，
        # 于是不重试、不走备用，直接把这一轮定死。现在只认 JSON 对象；抓到字段
        # 只记一条日志，方便回头看模型到底回了什么。
        m = re.search(r'"?reply"?\s*[:=]\s*"?([a-zA-Z\u4e00-\u9fff]+)"?', body)
        if m:
            logger.info("[multi-decision] 决策输出不是 JSON（文字里带了 reply=%s），按解析失败处理",
                        m.group(1))
        return None
    if not isinstance(data, dict):
        return None
    raw = data.get("reply", data.get("answer", data.get("结果")))
    if isinstance(raw, bool):
        reply = raw
    else:
        token = str(raw if raw is not None else "").strip().lower()
        if token in _YES:
            reply = True
        elif token in _NO:
            reply = False
        else:
            return None
    reason = str(data.get("reason") or data.get("理由") or "").strip()
    say = str(data.get("say") or data.get("说") or "").strip()
    return {"reply": bool(reply), "reason": reason[:120], "say": say[:200]}


def _sticker_choice(text):
    """A direct action requires the entire response, not the tolerant reply parser's excerpt."""
    if not isinstance(text, str) or not text.lstrip().startswith("{"):
        return None
    data = _read_json(text)  # Reject duplicates, including escaped spellings of a key.
    if (not isinstance(data, dict) or data.get("reply") is not False
            or not isinstance(data.get("reason"), str)
            or data.keys() - {"reply", "reason", "sticker_plus", "trim"}
            or ("trim" in data and not isinstance(data["trim"], bool))):
        return None
    value = data.get("sticker_plus")
    if not isinstance(value, str) or len(value) > _STICKER_EMOTION_LIMIT:
        return None
    emotion = value.strip(" ")
    if not all(word.isalpha() for word in emotion.split(" ")):
        return None
    return emotion, data.get("trim")


#: 单张图上限 4MB（v4.39，用户 m20816）：再大 base64 之后会把请求撑爆，干脆不带。
_IMG_MAX_BYTES = 4 * 1024 * 1024

#: 上游临时性故障（v4.67，用户 m02347）：5xx / 429 / 超时 / 连接断开这一类，跟「这一轮带了图」
#: 没有关系——同一个请求换成纯文字也一样会挂。这类失败只按重试设置再试，不再丢图重判。
_TRANSIENT_RE = re.compile(
    r"(?:\b(?:429|500|502|503|504)\b)|too busy|overloaded|service_unavailable|"
    r"service unavailable|timed? ?out|timeout|connection (?:reset|aborted|error)|"
    r"reset by peer|temporarily|temporarily unavailable|bad gateway|gateway time-?out",
    re.I)


def _is_transient_error(text) -> bool:
    """上游临时性故障（5xx / 429 / 超时 / 断连）——重试能救，跟图没关系。"""
    s = str(text or "")
    if not s:
        return False
    return _TRANSIENT_RE.search(s) is not None


def _sniff_image_mime(raw: bytes, rel: str = "") -> str:
    """按文件头认图片类型，认不出再退回后缀（v4.39，用户 m20816）。"""
    head = raw[:16]
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:2] == b"BM":
        return "image/bmp"
    low = str(rel or "").lower()
    for ext, mime in ((".jpg", "image/jpeg"), (".jpeg", "image/jpeg"), (".png", "image/png"),
                      (".gif", "image/gif"), (".webp", "image/webp"), (".bmp", "image/bmp")):
        if low.endswith(ext):
            return mime
    return ""


def _image_data_url(path: str) -> str:
    """把一张图编成 data URL，直接塞进决策的 user 消息（v4.39，用户 m20816）。

    没走框架的 kira_image_ref：决策这条链是插件自己拼 LLMRequest，框架内部怎么解析
    那个引用这边看不到也验不了；data URL 是最通用的形态，上游不认的话 decide() 会
    退回纯文字再判一次。
    """
    rel = str(path or "").strip().replace("\\", "/")
    if not rel:
        return ""
    if rel.startswith("data:"):
        return rel
    if rel.startswith(("http://", "https://")):
        return rel
    try:
        from core.utils.path_utils import get_data_path  # type: ignore

        target = Path(get_data_path()) / rel
        if not target.is_file():
            return ""
        raw = target.read_bytes()
    except Exception:
        return ""
    if not raw or len(raw) > _IMG_MAX_BYTES:
        return ""
    mime = _sniff_image_mime(raw, rel)
    if not mime:
        return ""
    return "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode("ascii"))


@dataclass
class DecisionOptions:
    """一次决策要用的全部配置（从插件配置里读出来再传进来，便于单测）。"""

    chat_rules: str = DEFAULT_CHAT_RULES
    prompt: str = DEFAULT_DECISION_PROMPT
    tools: list = field(default_factory=list)
    model: str = ""
    fallback: str = ""
    # 用户 m01994：思考等级（reasoning_effort）。留空 = 跟随模型自己的设置，不传这个参数。
    reasoning_effort: str = ""
    # 用户 m7217：备用模型单独一套思考等级，不跟主模型共用。
    fallback_reasoning_effort: str = ""
    retry: int = 2
    retry_delay: float = 3.0
    # Cooldown starts when a candidate exhausts the allowed retries.
    fail_switch: bool = True
    cooldown: float = 1800.0
    timeout: float = 60.0
    fail_action: str = "allow"
    tool_rounds: int = 2
    # 用户 m13442 第 4 条：框架「代理设置」那四项改由插件接管，决策链与回复链各一套。
    # 决策链这三个只作用于插件自己的 _tool_loop（框架那套 agent 不跑决策）。
    tool_calls_per_turn: int = 5
    tool_timeout: float = 180.0
    tool_output_tokens: int = 10000
    model_3: str = ""
    model_4: str = ""
    model_5: str = ""
    reasoning_effort_3: str = ""
    reasoning_effort_4: str = ""
    reasoning_effort_5: str = ""
    rotation_enabled: bool = False
    rotation_count: int = 3


def options_from_config(get) -> DecisionOptions:
    """从 get(key, default) 读配置。get 由调用方给（能带 sid 覆盖）。"""
    def _int(key, default, lo=0, hi=None):
        try:
            raw = get(key, default)
            # 数字零是有效值；False 仍沿用原来的默认回退。
            v = int(float(default if raw is None or raw is False or raw == "" else raw))
        except Exception:
            v = default
        v = max(lo, v)
        if hi is not None:
            v = min(hi, v)
        return v

    # v4.90（发版前审计）：schema 里 retry_delay 是 float、设置页也是
    # step='any'，但一直走 _int 被截成整数（填 3.5 存进去变 3）。小数项单独走这个。
    def _num(key, default, lo=0, hi=None):
        try:
            raw = get(key, default)
            v = float(default if raw is None or raw is False or raw == "" else raw)
        except Exception:
            v = float(default)
        # NaN / Inf 跟 _int 一样回退默认值，不能靠 max/min 夹成 0 或上限。
        if not math.isfinite(v):
            v = float(default)
        v = max(lo, v)
        if hi is not None:
            v = min(hi, v)
        return v

    # 用户 m08153：连续失败切换改成开关，读配置时按布尔解析（老配置里的 2 也算开）。
    def _bool(key, default):
        try:
            raw = get(key, default)
        except Exception:
            return bool(default)
        if raw is None or raw == "":
            return bool(default)
        if isinstance(raw, str):
            return raw.strip().lower() not in ("0", "false", "off", "no", "")
        return bool(raw)

    tools = get("decision_tools", [])
    if isinstance(tools, str):
        try:
            parsed = json.loads(tools) if tools.strip() else []
        except Exception:
            parsed = [x.strip() for x in tools.replace("，", ",").split(",") if x.strip()]
        tools = parsed if isinstance(parsed, list) else []
    if not isinstance(tools, (list, tuple)):
        tools = []

    return DecisionOptions(
        chat_rules=str(get("decision_chat_rules", DEFAULT_CHAT_RULES) or ""),
        prompt=migrate_prompt(get("decision_prompt", DEFAULT_DECISION_PROMPT) or ""),
        tools=[str(x).strip() for x in tools if str(x).strip()],
        model=str(get("decision_model", "") or "").strip(),
        fallback=str(get("decision_fallback_model", "") or "").strip(),
        reasoning_effort=str(get("decision_reasoning_effort", "") or "").strip().lower(),
        fallback_reasoning_effort=str(get("decision_fallback_reasoning_effort", "") or "").strip().lower(),
        # 用户 m07859：重试 / 重试间隔 / 单次超时不再各留一份，统一读基础设置页那三项。
        retry=_int("retry_max", 2, 0, 10),
        retry_delay=_num("retry_delay", 5, 0, 600),
        fail_switch=_bool("decision_fail_switch", True),
        # 用户 m10202：冷却默认 30 分钟（1800 秒），范围 1 分钟 ~ 24 小时。
        cooldown=float(_int("decision_fallback_cooldown", 1800, 60, 86400)),
        timeout=float(_int("watchdog_seconds", 200, 30, 600)),
        fail_action=str(get("decision_fail_action", "allow") or "allow").strip().lower(),
        # 用户 m08678：决策页保留自己的一套次数 / 时间设置，默认值与回复一致。
        tool_rounds=_int("decision_tool_loop", 5, 1, 10),
        tool_calls_per_turn=_int("decision_tool_calls_per_turn", 5, 1, 20),
        # 0 = 不限制，跟框架「工具调用超时时间」同一口径。
        tool_timeout=_num("decision_tool_timeout", 180, 0, 600),
        # 0 = 不限制，跟框架「工具输出上限」同一口径（估算 token，4 字节 ≈ 1 token）。
        tool_output_tokens=_int("decision_tool_output_tokens", 10000, 0, 200000),
        model_3=str(get("decision_model_3", "") or "").strip(),
        model_4=str(get("decision_model_4", "") or "").strip(),
        model_5=str(get("decision_model_5", "") or "").strip(),
        reasoning_effort_3=str(get("decision_reasoning_effort_3", "") or "").strip().lower(),
        reasoning_effort_4=str(get("decision_reasoning_effort_4", "") or "").strip().lower(),
        reasoning_effort_5=str(get("decision_reasoning_effort_5", "") or "").strip().lower(),
        rotation_enabled=_bool("decision_rotation_enabled", False),
        rotation_count=_int("decision_rotation_count", 3, 1, 999),
    )


def _clip_tool_text(text, max_tokens: int) -> str:
    """按「估算 token」截工具输出，口径与框架 core.agent.tool.truncate_tool_output 一致。

    用户 m13442 第 4 条：框架「工具输出上限」改由插件接管，决策链的工具结果也照这个
    口径截——0 表示不限制；超限保留首尾各一半，中间插一行说明（跟框架同一句英文，
    模型两边看到的是同一种标记）。
    """
    body = str(text or "")
    try:
        budget = int(max_tokens)
    except (TypeError, ValueError):
        budget = 10000
    if budget <= 0:
        return body
    max_bytes = budget * 4
    if len(body) <= budget:
        return body
    encoded = body.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return body
    marker = ("\n[Tool output truncated; original size: %d UTF-8 bytes. "
              "Narrow the query or request a smaller range.]\n" % len(encoded))
    if len(marker.encode("utf-8")) > max_bytes:
        marker = "[truncated]" if max_bytes >= 11 else "[..]"
    remaining = max_bytes - len(marker.encode("utf-8"))
    head_bytes = (remaining + 1) // 2
    tail_bytes = remaining // 2
    head = encoded[:head_bytes].decode("utf-8", errors="ignore")
    tail = encoded[-tail_bytes:].decode("utf-8", errors="ignore") if tail_bytes else ""
    return head + marker + tail


_KIRA_NATIVE_NAMES = ("kira-ai", "__builtin__")


def _ctx_plugin_mgr(ctx):
    return getattr(ctx, "plugin_mgr", None) if ctx is not None else None


def _plugin_is_disabled(mgr, pid):
    """宿主明确返回 False 才算停用；方法缺失或报错按未知处理，不乱清。"""
    if mgr is None or not pid:
        return False
    fn = getattr(mgr, "is_plugin_enabled", None)
    if not callable(fn):
        return False
    try:
        return fn(str(pid)) is False
    except Exception:
        return False


def _manifest_display_name(data):
    if not isinstance(data, dict):
        return ""
    locales = data.get("locales")
    if isinstance(locales, dict):
        zh = locales.get("zh")
        if isinstance(zh, dict):
            nm = str(zh.get("display_name") or "").strip()
            if nm:
                return nm
    return str(data.get("display_name") or data.get("name") or "").strip()


def plugin_display_name(pid, ctx=None, *, plugin=None, paths=()):
    """plugin_id → 界面显示名（kira-ai 固定 Kira 内置；其余走宿主中文名/manifest）。"""
    pid = str(pid or "").strip()
    if not pid:
        return ""
    if pid in _KIRA_NATIVE_NAMES:
        return "Kira 内置"
    if plugin is not None:
        fn = getattr(plugin, "_plugin_display_name", None)
        if callable(fn):
            try:
                got = str(fn(pid) or "").strip()
                if got and got != pid:
                    return got
            except Exception:
                pass
    mgr = _ctx_plugin_mgr(ctx)
    if mgr is not None:
        getter = getattr(mgr, "get_plugin_info", None)
        if callable(getter):
            try:
                info = getter(pid)
            except Exception:
                info = None
            if info is not None:
                if isinstance(info, dict):
                    nm = _manifest_display_name(info) or _manifest_display_name(info.get("manifest"))
                else:
                    nm = _manifest_display_name({
                        "locales": getattr(info, "locales", None),
                        "display_name": getattr(info, "display_name", ""),
                    })
                    if not nm:
                        nm = _manifest_display_name(getattr(info, "manifest", None))
                if nm and nm != pid:
                    return nm
    raw_paths = [str(p) for p in (paths or ()) if p]
    if mgr is not None:
        for mname in ("get_plugin_module_path", "get_plugin_module_dir"):
            fn = getattr(mgr, mname, None)
            if not callable(fn):
                continue
            try:
                got = fn(pid)
            except Exception:
                got = None
            if got:
                raw_paths.append(str(got))
    checked = set()
    for raw in raw_paths:
        p_str = str(raw or "").strip()
        if not p_str or "builtin_plugins" in p_str.replace("\\", "/").lower():
            continue
        try:
            p = Path(p_str)
            cur = p if p.is_dir() or not p.suffix else p.parent
            for _ in range(4):
                if cur in checked:
                    break
                checked.add(cur)
                mf = cur / "manifest.json"
                if mf.is_file():
                    data = json.loads(mf.read_text(encoding="utf-8"))
                    nm = _manifest_display_name(data)
                    if nm and nm != pid:
                        return nm
                parent = cur.parent
                if parent == cur:
                    break
                cur = parent
        except (OSError, PermissionError, ValueError):
            continue
    if pid == "kira_session_plugin":
        return "会话工具"
    return pid


def _installed_ids(mgr):
    ids = set()
    if mgr is None:
        return ids
    fn = getattr(mgr, "list_plugins", None)
    if callable(fn):
        try:
            for info in fn() or ():
                pid = (info.get("plugin_id") or info.get("id") or "") if isinstance(info, dict) else (
                    getattr(info, "plugin_id", "") or getattr(info, "id", ""))
                pid = str(pid or "").strip()
                if pid:
                    ids.add(pid)
        except Exception:
            pass
    for name in ("get_plugin_components", "get_plugin_tools"):
        getter = getattr(mgr, name, None)
        if not callable(getter):
            continue
        try:
            got = getter()
        except Exception:
            got = None
        if isinstance(got, dict):
            ids.update(str(k) for k in got if str(k or "").strip())
    return ids


def _plugin_roots(mgr):
    out = {}
    if mgr is None:
        return out
    for pid in _installed_ids(mgr):
        root = None
        for mname in ("get_plugin_module_path", "get_plugin_module_dir"):
            fn = getattr(mgr, mname, None)
            if not callable(fn):
                continue
            try:
                root = fn(pid)
            except Exception:
                root = None
            if root:
                break
        if root:
            try:
                out[pid] = Path(root)
            except Exception:
                pass
    return out


def _pid_from_file_path(raw_path, mgr):
    if not raw_path:
        return ""
    try:
        path = Path(str(raw_path)).resolve()
    except Exception:
        path = Path(str(raw_path))
    roots = _plugin_roots(mgr)
    for pid, root in sorted(roots.items(), key=lambda kv: -len(str(kv[1]))):
        try:
            rr = root.resolve()
            if path == rr or rr in path.parents:
                return pid
        except Exception:
            if str(path).replace("\\", "/").startswith(str(root).replace("\\", "/").rstrip("/") + "/"):
                return pid
    norm = str(raw_path).replace("\\", "/")
    low = norm.lower()
    if "/builtin_plugins/" in low:
        m = re.search(r"/builtin_plugins/([^/]+)/", norm)
        if m and m.group(1) in _installed_ids(mgr):
            return m.group(1)
        return ""
    m = re.search(r"/data/plugins/([^/]+)/", norm) or re.search(r"/plugins/([^/]+)/", norm)
    if m and m.group(1) not in ("builtin_plugins", "kira-ai-plugin-multi-decision"):
        return m.group(1)
    return ""


def _declared_tool_owners(mgr):
    """{工具名: [已启用声明插件]}；停用插件整份跳过，重名不猜 first-wins。"""
    out = {}
    if mgr is None:
        return out
    getter = getattr(mgr, "get_plugin_tools", None)
    if not callable(getter):
        return out
    try:
        raw = getter()
    except Exception:
        return out
    if not isinstance(raw, dict):
        return out
    for pid, tools in raw.items():
        pid_s = str(pid or "").strip()
        if not pid_s or _plugin_is_disabled(mgr, pid_s):
            continue
        if isinstance(tools, dict):
            names = list(tools)
        elif isinstance(tools, (list, tuple, set, frozenset)):
            names = [t.get("name") if isinstance(t, dict) else getattr(t, "name", "") for t in tools]
        else:
            continue
        for tname in names:
            t_s = str(tname or "").strip()
            if not t_s:
                continue
            bucket = out.setdefault(t_s, [])
            if pid_s not in bucket:
                bucket.append(pid_s)
    return out


def _component_bound_pid(mgr, name, item):
    """最高优先级：已启用插件组件里 _tool_bindings / tool_instances 与工具对象是同一个。"""
    if mgr is None or not name or item is None:
        return ""
    getter = getattr(mgr, "get_plugin_components", None)
    if not callable(getter):
        return ""
    try:
        comps = getter()
    except Exception:
        return ""
    if not isinstance(comps, dict):
        return ""
    probes, seen, cur = [], set(), item
    while cur is not None and id(cur) not in seen and len(probes) < 6:
        seen.add(id(cur))
        probes.append(cur)
        cur = getattr(cur, "_tool", None)
    hits = []
    for pid, comp in comps.items():
        pid_s = str(pid or "").strip()
        if not pid_s or _plugin_is_disabled(mgr, pid_s):
            continue
        try:
            bindings = getattr(comp, "_tool_bindings", None)
            instances = getattr(comp, "tool_instances", None)
            bound = bindings.get(name) if isinstance(bindings, dict) else None
            inst = instances.get(name) if isinstance(instances, dict) else None
        except Exception:
            continue
        if any(p is bound or p is inst for p in probes):
            if pid_s not in hits:
                hits.append(pid_s)
    return hits[0] if len(hits) == 1 else ""


def _module_owner_pid(item, mgr):
    if mgr is None:
        return ""
    fn = getattr(mgr, "get_plugin_id_for_module", None)
    try:
        cands = list(DecisionPhase._tool_target_candidates(item))
    except Exception:
        cands = []
    try:
        tm = str(type(item).__module__ or "")
    except Exception:
        tm = ""
    if tm and all(tm != mod for mod, _path in cands):
        cands.insert(0, (tm, ""))
    for mod, raw_path in cands:
        if mod == "core.agent.func_tool_manager" or mod.endswith(".func_tool_manager"):
            continue
        pid = ""
        if mod and callable(fn):
            try:
                pid = str(fn(mod) or "").strip()
            except Exception:
                pid = ""
        if pid and not _plugin_is_disabled(mgr, pid):
            return pid
        if raw_path:
            got = _pid_from_file_path(raw_path, mgr)
            if got and not _plugin_is_disabled(mgr, got):
                return got
        if mod:
            m = re.search(r"\.builtin_plugins\.([a-zA-Z0-9_-]+)", mod)
            if m and m.group(1) in _installed_ids(mgr) and not _plugin_is_disabled(mgr, m.group(1)):
                return m.group(1)
    return ""


def resolve_tool_plugin_meta(item, ctx=None, *, plugin=None, name="", tool_index=None):
    """统一权威工具归属：运行时绑定 → 模块/路径 → 对象标注 → 已启用声明表 → 宿主核心兜底。"""
    try:
        if isinstance(item, dict):
            name = str(name or item.get("name") or "").strip()
            tagged_pid = str(item.get("plugin_id") or "").strip()
            tagged_name = str(item.get("plugin_name") or "").strip()
        else:
            name = str(name or getattr(item, "name", "") or "").strip()
            tagged_pid = str(getattr(item, "plugin_id", "") or "").strip()
            tagged_name = str(getattr(item, "plugin_name", "") or "").strip()
    except Exception:
        name, tagged_pid, tagged_name = str(name or ""), "", ""
    mgr = _ctx_plugin_mgr(ctx)
    if mgr is not None:
        pid = _component_bound_pid(mgr, name, item)
        if pid:
            return pid, plugin_display_name(pid, ctx, plugin=plugin)
        pid = _module_owner_pid(item, mgr)
        if pid and not _plugin_is_disabled(mgr, pid):
            return pid, plugin_display_name(pid, ctx, plugin=plugin)
    # 第 3 优先级：对象自己带着的来源标注（例如 ReplyToolInventory 降级出的 _doc）。
    if tagged_pid:
        return tagged_pid, tagged_name or plugin_display_name(tagged_pid, ctx, plugin=plugin)
    if tagged_name:
        return "", tagged_name
    # 第 4 优先级：宿主声明表；停用插件已过滤，多个启用插件重名时不猜。
    owner = ""
    if isinstance(tool_index, dict):
        owner = str(tool_index.get(name) or "").strip()
        if owner and _plugin_is_disabled(mgr, owner):
            owner = ""
    if not owner and mgr is not None:
        pids = _declared_tool_owners(mgr).get(name, [])
        if len(pids) == 1:
            owner = pids[0]
    if owner:
        return owner, plugin_display_name(owner, ctx, plugin=plugin)
    # 最后的历史兼容：真正由宿主 core / 非插件内置模块提供的工具。
    try:
        cands = DecisionPhase._tool_target_candidates(item)
    except Exception:
        cands = []
    for mod, raw_path in cands:
        if mod == "core.agent.func_tool_manager" or mod.endswith(".func_tool_manager"):
            continue
        norm = str(raw_path or "").replace("\\", "/").lower()
        if "builtin_plugins" in norm:
            continue
        if mod and (mod.startswith("core.") or mod.startswith("astrbot.") or ".builtin." in mod):
            return "__builtin__", "Kira 内置"
    return "", ""


class DecisionPhase:
    """装配提示词、调模型、跑工具、解析结论。不碰窗口，也不碰框架的 agent。"""

    def __init__(self, plugin=None):
        self.plugin = plugin
        self._pending_views = {}
        # 工具目录：从最近一次 llm_request 的 tool_set 里抄下来的 name / description。
        # 框架没有「列出全部工具」的公开方法（03-agent-guide.md 只写了 register/unregister），
        # 所以走这条旁路；真机跑过一轮之后设置页就有清单可勾。
        self._catalog: dict = {}
        # 身份环境（accounts / sessions / chat_env / time 四段原文）最近一次的样子。
        self._identity = ""
        self._identity_at = 0.0
        self._fail_model_key = ""

    # ---------- 工具目录 ----------

    def _plugin_tool_index(self) -> dict:
        """最后兜底用：只收已启用且唯一的声明归属，多个启用插件重名不猜 first-wins。"""
        mgr = _ctx_plugin_mgr(getattr(self.plugin, "ctx", None))
        out = {}
        for tname, pids in _declared_tool_owners(mgr).items():
            if len(pids) == 1:
                out[tname] = pids[0]
        return out

    @staticmethod
    def _tool_target_candidates(item) -> list:
        """递归解包 _LegacyFuncTool 等包装器，收集真实的 (module, file_path) 候选。"""
        queue = [(item, 0)]
        seen = set()
        out = []
        seen_pairs = set()
        attrs = ("_func", "func", "handler", "execute", "__wrapped__")
        while queue:
            obj, depth = queue.pop(0)
            if obj is None or depth > 6:
                continue
            oid = id(obj)
            if oid in seen:
                continue
            seen.add(oid)
            if isinstance(obj, dict):
                for key in attrs:
                    val = obj.get(key)
                    if val is not None:
                        queue.append((val, depth + 1))
                continue
            if isinstance(obj, (str, bytes, int, float, bool, list, tuple, set)):
                continue
            real = getattr(obj, "__func__", obj)
            mod = str(getattr(real, "__module__", "") or getattr(obj, "__module__", "") or "").strip()
            if not mod and not callable(obj):
                mod = str(getattr(type(obj), "__module__", "") or "").strip()
            code = getattr(real, "__code__", None)
            path = str(getattr(code, "co_filename", "") or "").strip()
            if not path and not callable(obj):
                exec_fn = getattr(type(obj), "execute", None)
                exec_code = getattr(getattr(exec_fn, "__func__", exec_fn), "__code__", None)
                path = str(getattr(exec_code, "co_filename", "") or "").strip()
            pair = (mod, path)
            if (mod or path) and pair not in seen_pairs:
                seen_pairs.add(pair)
                out.append(pair)
            for key in attrs:
                try:
                    val = getattr(obj, key, None)
                except Exception:
                    val = None
                if val is not None and val is not obj:
                    queue.append((val, depth + 1))
            if real is not obj:
                queue.append((real, depth + 1))
        return out

    @staticmethod
    def _manifest_display_name(data: dict) -> str:
        """从 manifest / PluginInfo 字典里优先取中文显示名。"""
        if not isinstance(data, dict):
            return ""
        locales = data.get("locales")
        if isinstance(locales, dict):
            zh = locales.get("zh")
            if isinstance(zh, dict):
                nm = str(zh.get("display_name") or "").strip()
                if nm:
                    return nm
        return str(data.get("display_name") or data.get("name") or "").strip()

    def _resolve_plugin_name(self, pid: str, paths=()) -> str:
        """把 plugin_id 解析成可读名（kira-ai 固定 Kira 内置；其余走宿主/manifest 回退）。"""
        return plugin_display_name(pid, getattr(self.plugin, "ctx", None),
                                   plugin=self.plugin, paths=paths)

    def _tool_plugin_meta(self, item, *, tool_index=None) -> tuple:
        """统一权威归属解析：运行时绑定 → 模块/路径 → 对象标注 → 已启用声明表。"""
        return resolve_tool_plugin_meta(
            item, getattr(self.plugin, "ctx", None),
            plugin=self.plugin, tool_index=tool_index)

    def note_tool_set(self, tool_set) -> None:
        """记下这一轮框架实际带着的工具（name + description）。"""
        try:
            tools = list(getattr(tool_set, "tools", []) or [])
        except Exception:
            return
        tool_index = self._plugin_tool_index()
        for item in tools:
            name = str(getattr(item, "name", "") or "").strip()
            if not name:
                continue
            desc = str(getattr(item, "description", "") or "").strip()
            pid, pname = self._tool_plugin_meta(item, tool_index=tool_index)
            self._catalog[name] = {"name": name, "description": desc[:200], "tool": item,
                                   "plugin_id": pid, "plugin_name": pname}

    def _probe_ctx_tools(self) -> int:
        """还没跑过任何一轮请求时，直接问框架的工具管理器要清单。

        用户 m05856 要的是「工具表可以选择暴露什么 tool 给决策流程」——热重载完
        还没收到消息的话，note_tool_set 里一份都没有，页面就是张空表。
        真机探到的 FuncToolManager 只有这几个口子：tool_set / build_tool_set /
        register_tool / unregister_tool / execute_tool。

        用户 m01997：宿主关掉插件（比如内置记忆）后工具会消失，目录必须跟着删。
        以前只加不删，关掉的工具会一直留在设置页里，直到插件重载。
        """
        ctx = getattr(self.plugin, "ctx", None)
        mgr = getattr(ctx, "tool_mgr", None)
        boxes = []
        if mgr is not None:
            ts = getattr(mgr, "tool_set", None)
            if ts is not None:
                boxes.append(list(getattr(ts, "tools", []) or []))
            build = getattr(mgr, "build_tool_set", None)
            if callable(build):
                try:
                    made = build()
                    boxes.append(list(getattr(made, "tools", []) or []))
                except Exception:
                    logger.debug("[multi-decision] build_tool_set() 调用失败", exc_info=True)
        if not boxes:
            # 一个盒子都没读到（没有 tool_mgr，或两个口子都取不到）：保留旧目录，
            # 别因为一次瞬时失败把设置页的工具清单清空。
            self._probe_at = time.time()
            return 0
        tool_index = self._plugin_tool_index()
        fresh = {}
        for items in boxes:
            for item in items:
                if isinstance(item, dict):
                    name = str(item.get("name") or "").strip()
                    desc = str(item.get("description") or "").strip()
                else:
                    name = str(getattr(item, "name", "") or "").strip()
                    desc = str(getattr(item, "description", "") or "").strip()
                if not name or name in fresh:
                    continue
                pid, pname = self._tool_plugin_meta(item, tool_index=tool_index)
                fresh[name] = {
                    "name": name,
                    "description": desc[:200],
                    "tool": item if hasattr(item, "execute") else None,
                    "plugin_id": pid,
                    "plugin_name": pname,
                }
        if not fresh:
            # 盒子读到了但一个工具都没有：可能是框架刚启动还没装好，保留旧目录。
            self._probe_at = time.time()
            return 0
        # 读到盒子就以这次探测为准整份替换：关掉的工具要消失，新装的要出现。
        self._catalog = fresh
        self._probe_at = time.time()
        return len(fresh)

    def tool_catalog(self, *, refresh: bool = False) -> list:
        # 目录空 = 还没见过真实请求，试着从框架那边捞一次（60 秒最多捞一次）。
        # 用户 m01997：设置页每次打开都要跟宿主当前工具表对齐，refresh=True 跳过节流。
        stale = (time.time() - float(getattr(self, "_probe_at", 0.0) or 0.0)) > 60.0
        if refresh or not self._catalog or stale:
            try:
                self._probe_ctx_tools()
            except Exception:
                logger.debug("[multi-decision] 内省框架工具表失败", exc_info=True)

        rows = []
        for v in sorted(self._catalog.values(), key=lambda x: x["name"]):
            pid = str(v.get("plugin_id", "") or "")
            pname = str(v.get("plugin_name", "") or "")
            item = v.get("tool")
            if item is None:
                item = {"name": v.get("name", "")}
            try:
                new_pid, new_pname = self._tool_plugin_meta(item)
            except Exception:
                new_pid, new_pname = "", ""
            if new_pid:
                pid, pname = new_pid, new_pname
            rows.append({"name": v["name"], "description": v["description"],
                         "plugin_id": pid, "plugin_name": pname})
        return rows

    def pick_tools(self, names) -> list:
        """按名字挑出 BaseTool 实例，目录里没有的跳过。"""
        want = [str(x).strip() for x in (names or []) if str(x).strip()]
        if not want:
            return []
        if not self._catalog:
            try:
                self._probe_ctx_tools()
            except Exception:
                logger.debug("[multi-decision] 内省框架工具表失败", exc_info=True)
        out = []
        for name in want:
            item = self._catalog.get(name)
            if item and item.get("tool") is not None:
                out.append(item["tool"])
        return out

    # ---------- 身份环境 ----------

    def note_system_prompt(self, prompts) -> None:
        """从框架这一轮的 system_prompt 里抄 accounts / sessions / chat_env / time。

        用户 m05856：「最下面还需要注入身份环境 和系统提示词那边一样的」。直接复用
        框架自己拼好的原文，比我们自己另写一份更准（称呼、群名、时间格式都对得上）。
        """
        try:
            items = list(prompts or [])
        except Exception:
            return
        keep = []
        for p in items:
            name = str(getattr(p, "name", "") or "").strip().lower()
            if name in ("accounts", "sessions", "chat_env", "time"):
                content = str(getattr(p, "content", "") or "").strip()
                if content:
                    keep.append(content)
        if keep:
            self._identity = "\n".join(keep)
            self._identity_at = time.time()

    def identity_text(self) -> str:
        return self._identity

    # ---------- 人格 ----------

    async def _persona_items(self) -> list:
        """把框架里的人设文件全列一遍（框架三套列法都可能存在，谁有内容用谁）。"""
        mgr = getattr(getattr(self.plugin, "ctx", None), "persona_mgr", None)
        if mgr is None:
            return []
        for fn in ("list_persona", "list_personas", "get_all_persona"):
            f = getattr(mgr, fn, None)
            if not callable(f):
                continue
            try:
                got = f()
                if asyncio.iscoroutine(got):
                    got = await got
                items = list(got or [])
            except Exception:
                logger.debug("[multi-decision] 列人格失败", exc_info=True)
                items = []
            if items:
                return items
        return []

    @staticmethod
    def _persona_pick(obj, keys):
        """dict / 对象两种形态都能取字段。"""
        for key in keys:
            if obj is None:
                return None
            if isinstance(obj, dict):
                val = obj.get(key)
            else:
                val = getattr(obj, key, None)
            if val:
                return val
        return None

    def _persona_body(self, obj) -> str:
        """从一条人设记录里取正文（纯人设，不含群聊 / 私聊规则）。"""
        val = self._persona_pick(obj, ("persona", "content", "prompt", "text", "description"))
        return val.strip() if isinstance(val, str) else ""

    def _remember_persona(self, name: str, body: str) -> None:
        if not isinstance(getattr(self, "_persona_cache", None), dict):
            self._persona_cache = {}
        if name and body:
            self._persona_cache[str(name)] = body

    async def persona_options(self) -> list:
        """人格列表（给设置页下拉用）。只取名字与正文开头，不碰群聊/私聊规则。"""
        out = []
        for it in await self._persona_items():
            name = str(self._persona_pick(it, ("name", "persona_name", "title", "id")) or "").strip()
            if not name:
                continue
            pid = str(self._persona_pick(it, ("id",)) or "").strip()
            body = self._persona_body(it)
            out.append({"name": name, "id": pid, "preview": body[:60]})
        return out

    def persona_text_now(self, name: str) -> str:
        """同步取人格正文。真实回复在事件循环里，不能 await，只能走这条。

        优先用异步路径缓存下来的正文；没有再直接问框架（框架这几个取人格的方法
        本身是同步的，只有外面包了一层协程时才拿不到）。
        """
        want = str(name or "").strip()
        if not want:
            return ""
        hit = (getattr(self, "_persona_cache", None) or {}).get(want)
        if hit:
            return hit
        mgr = getattr(getattr(self.plugin, "ctx", None), "persona_mgr", None)
        if mgr is None:
            return ""
        for fn in ("get_persona", "get_persona_by_name", "find_persona"):
            f = getattr(mgr, fn, None)
            if not callable(f):
                continue
            try:
                got = f(want)
            except Exception:
                continue
            if asyncio.iscoroutine(got):
                got.close()
                continue
            body = self._persona_body(got)
            if body:
                self._remember_persona(want, body)
                return body
        # 用户 m04617 图6：框架按 id 查人设，下拉里给的是名字，名字查不到就整段丢了。
        # 这里退回「自己列一遍人设文件，名字 / id 对上就取正文」。
        for fn in ("list_persona", "list_personas", "get_all_persona"):
            f = getattr(mgr, fn, None)
            if not callable(f):
                continue
            try:
                got = f()
            except Exception:
                continue
            if asyncio.iscoroutine(got):
                got.close()
                continue
            for it in list(got or []):
                keys = [str(self._persona_pick(it, ("name", "persona_name", "title")) or "").strip(),
                        str(self._persona_pick(it, ("id",)) or "").strip()]
                if want in [k for k in keys if k]:
                    body = self._persona_body(it)
                    if body:
                        self._remember_persona(want, body)
                        return body
        return ""

    async def persona_text(self, name: str) -> str:
        """取某个人格的纯人设正文。名字空 = 不用人格。"""
        want = str(name or "").strip()
        if not want:
            return ""
        mgr = getattr(getattr(self.plugin, "ctx", None), "persona_mgr", None)
        if mgr is None:
            return ""
        info = None
        for fn in ("get_persona", "get_persona_by_name", "find_persona"):
            f = getattr(mgr, fn, None)
            if not callable(f):
                continue
            try:
                got = f(want)
                if asyncio.iscoroutine(got):
                    got = await got
            except Exception:
                continue
            if got is not None:
                info = got
                break
        body = self._persona_body(info)
        if body:
            self._remember_persona(want, body)
            return body
        # 用户 m04617 图6：同上——按 id 查不到名字时，自己列一遍人设文件再对名字。
        for it in await self._persona_items():
            keys = [str(self._persona_pick(it, ("name", "persona_name", "title")) or "").strip(),
                    str(self._persona_pick(it, ("id",)) or "").strip()]
            if want in [k for k in keys if k]:
                body = self._persona_body(it)
                if body:
                    self._remember_persona(want, body)
                    return body
        return ""

    # ---------- 装配 ----------

    def _bot_name(self, sid: str = "") -> str:
        """2026-11-08（J）：提示词里的{{bot}}换成这个会话里它自己的昵称，没设就退全局名。"""
        return bot_name(self.plugin, sid)

    def build_system(self, opt: DecisionOptions, persona: str, tools_help: str = "",
                     identity: str = "", sid: str = "") -> list:
        """按固定顺序拼 system 段，返回非空段列表（顺序即发送顺序）。"""
        parts = []
        p = (persona or "").strip()
        if p:
            # v4.84（用户 m09179 第 4 条）：不再加「【人设】」抬头，人设文件自带标题。
            parts.append(p)
        # v3.92（用户 m06951 第 6 条）：「聊天规则」不再进决策这一份——它只在真正开口那一轮
        # 起作用，改由 state/reply_prompt.py 插到回复系统提示词的人格段后面。
        # 决策这一份只剩「人设 → 判断规则 → 工具 → 身份环境」。
        prompt = ((opt.prompt or "").strip() or DEFAULT_DECISION_PROMPT)
        prompt = prompt.replace("{{bot}}", self._bot_name(sid))
        parts.append("【判断规则】\n" + prompt)
        if tools_help:
            parts.append("【可用工具】\n" + tools_help)
        env = (identity or "").strip()
        if env:
            parts.append("【身份与环境】\n" + env)
        return parts

    def tools_help(self, tools) -> str:
        rows = []
        for t in tools:
            schema = _tool_schema(t)
            name = str(schema.get("name") or getattr(t, "name", "") or "").strip()
            if not name:
                continue
            desc = str(schema.get("description") or getattr(t, "description", "") or "").strip().splitlines()
            # 用户 m29525 第 5 条：以前只写「名字：描述」，模型看不到参数，于是发空参，
            # 或者把参数塞给一个自造的 tool 调用。参数与必填写在名字后面的括号里。
            params = _tool_params_help(t)
            head = name + ("(" + params + ")" if params else "")
            rows.append("- " + head + ("：" + desc[0].strip() if desc else ""))
        return ("\n" + TOOL_ROW_SEP + "\n").join(rows)

    def transcript(self, messages, sid: str = "", *, images=()) -> str:
        """把窗口消息摊成聊天记录（内容原样，只去掉空行）。

        2026-11-08（J）：bot 自己那几行以前统一写【我】，看不出是谁说的；改成它在这个会话里
        的名字，跟群友那几行一样能认出说话的人。决策注记不是它说的话，不挂名字（同日）。
        """
        tag = "【%s】" % self._bot_name(sid)
        available = {(row["mid"], row["path"]) for row in images}
        rows = []
        for m in messages or []:
            role = str(_field(m, "role") or "").strip().lower()
            body = _text_of(visible_image_labels(_field(m, "content"), available)).strip()
            if not body:
                continue
            if role == "system":
                continue
            if role == "assistant":
                note = _is_note_msg(m)
                for line in _clean_bot(body):
                    rows.append(_note_line(line) if note else (tag + line))
            else:
                rows.append(_clean_user(body))
        return "\n".join(rows)

    # ---------- 模型链 ----------

    def _client_for(self, model: str):
        """取客户端。空 = 框架默认快速模型（用户 m05856：默认选快速模型）。

        用户 m23855 第 ④ 条（降级必须可用）：3.3.0 宿主有「默认快速模型」这个方法，
        这个方法，但没配快速模型时它会返回 None。快速模型取不到（返回 None 或抛错）
        就继续问默认 LLM；两处都拿不到才返回 None。用户 m24378 第 ① 条：这条
        顺序统一在 compat.default_chat_client，这里只管点名模型与解只读代理。
        """
        ctx = getattr(self.plugin, "ctx", None)
        if ctx is None:
            return None
        key = str(model or "").strip()
        try:
            if key:
                # 点名了模型就只认这一个：取不到让 _chain 记失败并走备用模型，
                # 不静默换成框架默认 LLM——那会让人以为设的模型生效了。
                client = ctx.get_llm_client(key)
            else:
                client, note = compat.default_chat_client(ctx)
                if note:
                    logger.warning("[multi-decision] %s", note)
        except Exception as exc:
            logger.warning("[multi-decision] 取决策模型失败（%s）：%s", key or "fast", exc)
            return None
        # 流式加速器这类插件会把客户端包成只读代理、强制走流式，而上游的流式分片
        # 常常不带 usage——决策只发一次完整请求，走内层真实客户端才能拿回 token
        # （否则记录页的入/出与 ④ 轨迹全是 0）。解不开就原样用代理，行为不变。
        direct = compat.direct_client(client)
        if direct is not client:
            logger.debug("[multi-decision] 决策模型客户端解包到内层：%s", type(direct).__name__)
        return direct

    async def _one_call(self, client, messages, tools, timeout: float,
                       effort: str = "") -> dict:
        """发一次请求，保留这个真实响应的 token、模型身份与请求开始时刻。"""
        if LLMRequest is None:
            return {"ok": False, "error": "框架没有 core.provider.LLMRequest"}
        # 用户 m29525 第 5 条：宿主只在 LLMRequest.__post_init__ 里按 tool_set 派生
        # request.tools（core/provider/llm_model.py:22），三个 provider 又都只读
        # request.tools。以前先构造、再补 tool_set，tools 永远是 None——请求体里没有
        # 任何函数 schema，模型只能照提示词里的「名字：描述」猜参数，于是有了
        # search args:{} 这种空参调用。现在构造时就把 tool_set 交给它，并显式补一次。
        ts = None
        if tools:
            try:
                # 3.2.0 核对：ToolSet 从 v3.0.0 起就在 core.agent.tool，core.utils.tool_utils 里
                # 只有 BaseTool。以前这里 ImportError 被 except 吞成 debug，配了决策工具也挂不上。
                from core.agent.tool import ToolSet  # type: ignore
                ts = ToolSet()
                for t in tools:
                    ts.add(t)
            except Exception:
                ts = None
                logger.debug("[multi-decision] 决策工具挂载失败", exc_info=True)
        req = None
        if ts is not None:
            try:
                req = LLMRequest(messages=messages, tool_set=ts)
            except TypeError:
                # 老版本宿主的 LLMRequest 不收 tool_set：退回先构造、再补。
                req = None
        if req is None:
            req = LLMRequest(messages=messages)
        if ts is not None:
            try:
                req.tool_set = ts
                # 真实宿主的 provider 只读 request.tools，assemble 阶段不重算，所以显式写一份。
                sent = ts.to_list()
                req.tools = sent
                req.tool_choice = "auto" if sent else "none"
            except Exception:
                logger.debug("[multi-decision] 决策工具 schema 下发失败", exc_info=True)
        identity = {}
        try:
            actual_model = getattr(client, "model", None)
            for key in ("provider_id", "model_id", "model_name", "provider_name"):
                value = str(_field(actual_model, key, "") or "").strip()
                if value:
                    identity[key] = value
        except Exception:
            logger.debug("[multi-decision] 读取决策模型身份失败（保留请求引用）", exc_info=True)
        model_ref = ("%s:%s" % (identity["provider_id"], identity["model_id"])
                     if identity.get("provider_id") and identity.get("model_id") else "")
        try:
            from .tool_call_log import note_decision_tools

            # Providers read req.tools; the boundary only copies the host originals,
            # never the retired custom descriptions. Keep the executable set untouched.
            definitions = getattr(getattr(self, "plugin", None), "tool_definitions", None)
            if definitions is not None and getattr(req, "tools", None):
                req.tools = definitions.apply(req.tools)
            note_decision_tools(getattr(req, "tools", None))
            request_started = time.time()
            # 用户 m01994：思考等级按请求覆盖。框架的 client.chat 都收 **kwargs，
            # DeepSeek 与 OpenAI 兼容两端都会把它并进请求体；留空就照旧不传。
            # Measure this single call only; the outer elapsed covers the whole chain.
            call_t0 = time.perf_counter()
            if effort:
                try:
                    resp = client.chat(req, reasoning_effort=effort)
                except TypeError:
                    # 第三方客户端不一定收 kwargs，退回不带参数的那次调用。
                    resp = client.chat(req)
            else:
                resp = client.chat(req)
            if asyncio.iscoroutine(resp):
                resp = await asyncio.wait_for(resp, timeout=timeout)
        except asyncio.TimeoutError:
            return {"ok": False, "error": "决策模型超时（%d 秒）" % int(timeout)}
        except Exception as exc:
            return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
        call_elapsed = round(max(0.0, time.perf_counter() - call_t0), 3)
        text = str(getattr(resp, "text_response", "") or "")
        calls = list(getattr(resp, "tool_calls", []) or [])
        token_in = max(0, int(getattr(resp, "input_tokens", 0) or 0))
        token_out = max(0, int(getattr(resp, "output_tokens", 0) or 0))
        token_cached = min(token_in, max(0, int(getattr(resp, "cached_tokens", 0) or 0)))
        # 仅有响应中的 token 字段才是用量证据；超时/网络异常不能虚构一次用量。
        evidenced = any(getattr(resp, key, None) is not None
                        for key in ("input_tokens", "output_tokens", "cached_tokens"))
        usage = [{"ts": request_started, "timestamp_source": "request_start",
                  "model": model_ref, **identity,
                  "input": token_in, "output": token_out, "cached": token_cached,
                  # v5.x（用户 m12891）：上游这一响应有没有真的回报缓存命中。
                  # 没回报时 cached 只能是 0，不能当成「实测 0%」拿去跟预估比。
                  "cached_reported": getattr(resp, "cached_tokens", None) is not None,
                  # Per-call latency so trace steps never share one total duration.
                  "time_consumed": call_elapsed,
                  }] if evidenced else []
        return {
            "ok": True,
            "text": text,
            "tool_calls": calls,
            "tools_sent": bool(getattr(req, "tools", None)),
            "model": model_ref,
            "in": token_in,
            "out": token_out,
            "cached": token_cached,
            "cache_reported": getattr(resp, "cached_tokens", None) is not None,
            # 用户 m01977：测试窗要能看模型的思考过程（上游给了 reasoning_content 才有）。
            "reasoning": str(getattr(resp, "reasoning_content", "") or ""),
            "usage": usage,
            # Per-call latency of this single model call (seconds, 3 decimals).
            "elapsed": call_elapsed,
        }

    @staticmethod
    def _tool_result_cacheable(result) -> bool:
        """工具结果能不能给后面的轮次复用。

        2026-11-18 审查 M07：以前只挡「工具执行失败：」，超时那一条被当成功缓存，
        下一轮（尤其 H07 那种降级重跑）直接把「工具执行超时（30 秒）」当工具结果
        交给模型。超时和失败都不是结论，一律不进缓存。
        """
        text = str(result or "")
        # 参数校验的回喂（缺必填 / 名字不存在 / arguments 不是 JSON）也不是结论，不进缓存。
        return not (text.startswith("工具执行失败：") or text.startswith("工具执行超时")
                    or text.startswith("参数不对：") or text.startswith("没有这个工具：")
                    or text.startswith("arguments 不是合法"))

    async def _run_tool(self, tool, args: dict, timeout: float = 0, event=None):
        """跑一个工具，返回 (正文, 附件 refs)。

        v4.69（用户 m00969）：工具可以返回 ToolResult。以前一律 str(got)，带图的
        工具结果会变成一段 repr 文字——模型既看不到图，正文也读不懂。现在正文从
        assemble_result() 取，media_refs 交给 _tool_loop 拼成一条 user 消息。

        用户 m13442 第 4 条：timeout > 0 时按「工具调用超时时间」掐断，超时算一次
        失败（跟框架 execute_tool 一样回一条 error 正文，不抛出去）。
        """
        try:
            got = tool.execute(event, **args) if event is not None else tool.execute(**args)
            if asyncio.iscoroutine(got):
                got = await (asyncio.wait_for(got, timeout) if timeout else got)
        except asyncio.TimeoutError:
            return "工具执行超时（%d 秒）：%s" % (int(timeout), getattr(tool, "name", "")), []
        except Exception as exc:
            return "工具执行失败：%s: %s" % (type(exc).__name__, exc), []
        if ToolResult is not None and isinstance(got, ToolResult):
            media = [dict(r) for r in (getattr(got, "media_refs", None) or [])
                     if isinstance(r, dict) and r.get("path")]
            try:
                text = await got.assemble_result()
            except Exception:
                text = str(getattr(got, "text", "") or "")
            return str(text or ""), media
        if isinstance(got, str):
            return got, []
        try:
            return json.dumps(got, ensure_ascii=False), []
        except Exception:
            return str(got), []

    async def _tool_loop(self, client, messages, tools, opt: DecisionOptions, budget: dict,
                         tool_cache: dict = None, reuse: bool = False,
                         reuse_media: bool = True, effort: str = "",
                         sid: str = "", final_hint: str = "",
                         spawn_allow=None, spawn_event=None) -> dict:
        """多轮工具循环。返回最后一次模型结果（带上累计 token）。

        H07：reuse=True 表示这是同一次决策的重试/降级尝试，同一件工具的同一个参数
        直接吃上一次的成功结果，不再执行——副作用工具不该因为重试被跑第二遍。
        """
        names = {str(getattr(t, "name", "") or ""): t for t in tools}
        # 用户 m13442 第 4 条：单轮次数上限 / 超时 / 输出上限都从配置现读，改完立即生效。
        cap = max(1, int(getattr(opt, "tool_calls_per_turn", 5) or 5))
        timeout = float(getattr(opt, "tool_timeout", 60) or 0)
        out_tokens = int(getattr(opt, "tool_output_tokens", 10000) or 0)

        def _record_step(res):
            """Record one trace step per real model call (tokens, latency, tools)."""
            _usage = res.get("usage")
            _u = (_usage[0] if isinstance(_usage, list) and _usage else {}) or {}
            _cached = res.get("cached")
            _rep = res.get("cache_reported")
            step = {
                "input_tokens": int(res.get("in") or 0),
                "output_tokens": int(res.get("out") or 0),
                "cached_tokens": int(_cached or 0) if (_cached or _rep) else None,
                "cached_reported": _rep,
                "time_consumed": float(res.get("elapsed") or 0.0) or None,
                "reasoning": str(res.get("reasoning") or ""),
                "tool_calls": [],
                "tool_results": [],
                "text": str(res.get("text") or ""),
                "model": str(res.get("model") or _u.get("model") or ""),
                "ts": float(_u.get("ts") or time.time()),
            }
            for _k in ("provider_id", "provider_name", "model_id", "model_name",
                       "identity_source", "timestamp_source"):
                if _u.get(_k):
                    step[_k] = _u[_k]
            budget.setdefault("steps", []).append(step)
            return step

        last = await self._one_call(client, messages, tools, opt.timeout, effort)
        budget.setdefault("usage", []).extend(last.get("usage") or [])
        # Only real answers become steps; timeouts/errors must not add blank ones.
        _step = _record_step(last) if last.get("ok") else None
        rounds = 0
        while last.get("ok") and last.get("tool_calls") and rounds < max(0, opt.tool_rounds):
            rounds += 1
            calls = []
            media_all = []
            media_names = []
            used_ids = set()
            for idx, raw in enumerate(last["tool_calls"]):
                # D04（2026-11-13 交接文档）：非 dict 的块、没有名字的调用都没法回执
                # （tool_call_id 会是空串，上游 422 missing field tool_call_id），
                # 直接跳过——assistant 的 tool_calls 与 tool 回执仍然一一对应。
                if not isinstance(raw, dict):
                    continue
                fn = raw.get("function") if isinstance(raw.get("function"), dict) else {}
                name = str(raw.get("name") or fn.get("name") or "").strip()
                if not name:
                    continue
                args = raw.get("arguments", fn.get("arguments", {}))
                cid = str(raw.get("id") or raw.get("tool_call_id") or "").strip()
                if not cid:
                    cid = "call_%d_%d" % (rounds, idx)
                while cid in used_ids:
                    # 同一轮撞了 id：加后缀，别让两条 tool 回执共用一个 tool_call_id
                    cid = "%s_%d" % (cid, idx)
                used_ids.add(cid)
                bad_args = None
                if isinstance(args, str):
                    try:
                        args = json.loads(args) if args.strip() else {}
                    except Exception:
                        # 用户 m29525 第 5 条：解析失败以前静默当成 {}，模型只会收到一句
                        # Python TypeError。留着原文回喂，让它知道是格式问题。
                        bad_args = args
                        args = {}
                if not isinstance(args, dict):
                    bad_args = args
                    args = {}
                calls.append({"id": cid, "type": "function",
                              "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}})
                if _step is not None:
                    _step["tool_calls"].append({"name": name,
                                                "args": args if bad_args is None else bad_args,
                                                "id": cid})
                if idx >= cap:
                    # 超出的照框架的做法回一条说明：assistant 的 tool_calls 与 tool 回执
                    # 必须一一对上，直接丢掉会让下一轮请求被 provider 判成残缺。
                    capped_text = _clip_tool_text(
                        "本轮工具调用次数已达上限（%d 个），这个工具没有执行。" % cap,
                        out_tokens)
                    messages.append({"role": "tool", "tool_call_id": cid,
                                     "content": capped_text})
                    if _step is not None:
                        _step["tool_results"].append({"name": name, "tool_call_id": cid,
                                                      "content": capped_text})
                    continue
                tool = names.get(name)
                key = (name, json.dumps(args, ensure_ascii=False, sort_keys=True))
                result = None
                media = []
                if reuse and tool_cache is not None and tool is not None and key in tool_cache:
                    cached = tool_cache[key]
                    if isinstance(cached, tuple) and len(cached) == 2:
                        result = cached[0]
                        # 2026-11-18 审查 H07：纯文字降级那一链只复用文字结果，
                        # 别把上一次的工具配图又塞回一个「看不见图」的请求里。
                        media = list(cached[1] or []) if reuse_media else []
                    else:
                        result = cached
                if result is None:
                    if tool is None:
                        result, media = _unknown_tool_text(name, list(names)), []
                    elif bad_args is not None:
                        result, media = _args_parse_text(name, bad_args, tool), []
                    elif name == "spawn_agent":
                        preset_name = str(args.get("preset_name") or "").strip()
                        if spawn_allow is None or not preset_name or preset_name not in spawn_allow:
                            result, media = ("子代理「%s」没有勾选注入或当前会话不可用，这次没有派发。"
                                             % (preset_name or "未命名")), []
                        elif spawn_event is None:
                            result, media = "这一轮没有可用的会话事件，子代理没有派发。", []
                        else:
                            result, media = await self._run_tool(tool, args, timeout, event=spawn_event)
                    elif name == "list_agents":
                        result, media = await self._run_tool(tool, args, timeout, event=spawn_event)
                    elif _missing_required(tool, args):
                        # 用户 m29525 第 5 条：缺必填参数以前直接 execute(**{}) 抛 TypeError，
                        # 回给模型的既没说缺哪个参数，也没有正确格式。这里先拦下并回喂。
                        result, media = _arg_error_text(tool, name, args), []
                    else:
                        result, media = await self._run_tool(tool, args, timeout)
                    # 只复用「真跑成功了」的；工具报错允许重试时再试一次。
                    if (tool is not None and tool_cache is not None
                            and self._tool_result_cacheable(result)):
                        tool_cache[key] = (result, list(media))
                if media:
                    media_all.extend(media)
                    if name not in media_names:
                        media_names.append(name)
                _clip = _clip_tool_text(result, out_tokens)
                messages.append({"role": "tool", "tool_call_id": cid,
                                 "content": _clip})
                if _step is not None:
                    _step["tool_results"].append({"name": name, "tool_call_id": cid,
                                                  "content": _clip})
            messages.insert(len(messages) - len(calls),
                            {"role": "assistant", "content": last.get("text") or "",
                             "tool_calls": calls})
            # 带图的工具结果按框架 agent_executor 的形状补一条 user 消息：
            # 部分 provider 拒绝 tool 角色带图，图片一律走 user（用户 m00969）。
            if media_all:
                parts = [{"type": "kira_image_ref", "path": str(m.get("path") or ""),
                          "mime_type": str(m.get("mime_type") or m.get("mime")
                                          or "image/jpeg")}
                         for m in media_all if isinstance(m, dict) and m.get("path")]
                if parts:
                    messages.append({"role": "user", "content": [
                        {"type": "text",
                         "text": "Media returned by tool call(s): "
                                 + ", ".join(media_names)},
                        *parts]})
                    # 用户 m29577：附图也要带〔图 #N〕编号，接着前文最大号编，
                    # 同图重复标〔同图 #N〕（口径同请求里的 _number_model_images）。
                    messages[:] = label_tool_media_images(messages)
            budget["in"] += last.get("in", 0)
            budget["out"] += last.get("out", 0)
            budget["cached"] += last.get("cached", 0)
            # 用户 m8xxx：最后一轮把「最后一轮提醒」贴在本轮消息末尾，跟回复侧框架注入的位置一致。
            if final_hint and tools and last.get("tools_sent", True) and rounds >= max(0, opt.tool_rounds):
                messages.append({"role": "user", "content": final_hint})
                logger.info("[multi-decision] 决策最后一轮提醒已注入：%d 字（sid=%s）",
                            len(final_hint), sid)
            last = await self._one_call(client, messages, tools, opt.timeout, effort)
            budget["usage"].extend(last.get("usage") or [])
            _step = _record_step(last) if last.get("ok") else None
        return last

    # ---------- Model health and per-session selection ----------

    @property
    def _pool(self):
        return pool_for(self.plugin if self.plugin is not None else self)

    @cached_property
    def _tracked_models(self):
        return set()

    def _streak_of(self, key: str) -> int:
        return self._pool.failures.get(key, 0)

    def _cool_of(self, key: str) -> float:
        return self._pool.cooldowns.get(key, 0.0)

    def _note_fail(self, key: str, streak: int) -> None:
        self._tracked_models.add(key)
        self._pool.failures[key] = int(streak)

    def _note_cool(self, key: str, until: float) -> None:
        self._tracked_models.add(key)
        self._pool.cooldowns[key] = float(until)

    async def _chain(self, messages, tools, opt: DecisionOptions, tool_cache: dict = None,
                     reuse_first: bool = False, reuse_media: bool = True,
                     sid: str = "", final_hint: str = "", trim_requested: bool = False,
                     spawn_allow=None, spawn_event=None, image_retry: bool = False) -> dict:
        """按本轮顺序重试及切换模型，只有解析出有效结论才算成功。

        tool_cache 由 decide() 持有，跨「带图→纯文字降级」也共用，这样工具不会被
        第二个链重新执行一遍。reuse_first=True 是给降级那一链用的：它一进来就该吃
        上一次的工具结果（2026-11-18 审查 H07——以前 attempts 每次从 0 起，降级链
        首试 reuse=False，工具被实打实重跑了一遍，跟这段说明相反）。
        """
        if tool_cache is None:
            tool_cache = {}
        budget = {"in": 0, "out": 0, "cached": 0, "usage": [], "steps": []}

        def get(name, default):
            attr = name.removeprefix("decision_")
            attr = {"fallback_model": "fallback", "fallback_cooldown": "cooldown"}.get(attr, attr)
            return getattr(opt, attr, default)

        default_client = self._client_for("") if not str(opt.model or "").strip() else None
        owner = self.plugin if self.plugin is not None else self
        plan = plan_for(owner, "decision", sid, get,
                        identity=lambda key: key or client_identity(default_client))
        self._fail_model_key = plan.slots[0].identity
        deferred = []

        def failed(slot):
            self._note_fail(slot.identity, self._streak_of(slot.identity) + 1)
            plan.failure(slot)

        attempts = 0
        last = {"ok": False, "error": "没有可用的决策模型"}
        # 用户 m07898：每个模型这一轮的真实报错都留一份。以前 last 只存最后一次
        # 尝试的 error，切到备用并成功之后，主模型到底为什么失败就查不到了。
        errors = []
        for idx, slot in enumerate(plan.order):
            if not plan.available(slot):
                continue
            model = slot.key
            kind = "main" if slot.index == 1 else "fallback"
            client = self._client_for(model) if model else default_client
            if client is None:
                last = {"ok": False, "error": "模型不可用：" + (model or "快速模型"),
                        "model": model, "via": kind, "attempts": attempts}
                errors.append({"model": model, "via": kind, "error": last["error"]})
                failed(slot)
                continue
            # 用户 m19406：决策也是真实 API 请求，provider 超时必须跟回复一样按
            # 当前会话的看门狗现算（看门狗 - 30 秒），外层等待仍用 opt.timeout。
            try:
                self.plugin.apply_provider_timeout(client, sid)
            except Exception:
                logger.debug("[multi-decision] 设置决策模型超时失败（已忽略）", exc_info=True)
            # Only the selected lead gets retries; each subsequent candidate gets one call.
            primary = idx == 0 and (plan.rotate or slot.index == 1)
            tries = max(0, opt.retry) + 1 if primary else 1
            if plan.switch and len(plan.slots) > 1:
                tries = min(tries, 2)
            note = ""
            for t in range(tries):
                attempts += 1
                msg_copy = [dict(x) for x in messages]
                # 用户 m36396：上一次是「没按 JSON 回」才失败的，重试时补一句提醒；网络/上游报错则原样重试。
                if note:
                    msg_copy.append({"role": "user", "content": note})
                usage_start = len(budget["usage"])
                effort = slot.effort
                last = await self._tool_loop(client, msg_copy, tools, opt, budget,
                                             tool_cache, reuse=reuse_first or attempts > 1,
                                             reuse_media=reuse_media, effort=effort,
                                             sid=sid, final_hint=final_hint,
                                             spawn_allow=spawn_allow, spawn_event=spawn_event)
                for item in budget["usage"][usage_start:]:
                    if not item.get("model"):
                        item["model"] = model or "fast"
                last["attempts"] = attempts
                last["model"] = last.get("model") or model or "fast"
                last["via"] = kind
                # 用户 m06215：记录页要显示这一轮实际带的思考等级（主/备各一档）。
                last["effort"] = effort
                last["tool_messages"] = msg_copy
                budget["in"] += last.get("in", 0)
                budget["out"] += last.get("out", 0)
                budget["cached"] += last.get("cached", 0)
                if last.get("ok"):
                    raw = last.get("text") or ""
                    parsed = parse_decision(raw)
                    if parsed is not None:
                        for previous in deferred:
                            failed(previous)
                        self._pool.failures.pop(slot.identity, None)
                        plan.success(slot)
                        last["parsed"] = parsed
                        if trim_requested:
                            last["trim_signal"] = parse_decision_trim(raw)
                        last.update(budget)
                        last["errors"] = list(errors)
                        return last
                    last["ok"] = False
                    last["error"] = "模型没按 JSON 回（%s）" % (str(last.get("text") or "")[:80])
                    if budget["steps"]:
                        budget["steps"][-1]["raw_note"] = (
                            "本次调用返回空内容（无有效 JSON），已自动重试"
                            if not str(last.get("text") or "").strip()
                            else "本次调用未按 JSON 格式返回，已自动重试"
                        )
                    note = DECISION_RETRY_NOTE
                    logger.warning("[multi-decision] 决策第 %d 次没按 JSON 回（%s），重试：%s",
                                   t + 1, model or "快速模型", str(last.get("text") or "")[:160])
                else:
                    note = ""
                    # v4.67（用户 m02347）：上游 5xx / 429 / 超时跟这一轮带没带图无关，照样
                    # 按同一套重试参数（retry_max / retry_delay）再试，只是日志
                    # 里单独标一句，事后能跟「没按 JSON 回」区分开。
                    if t < tries - 1 and _is_transient_error(last.get("error")):
                        logger.warning("[multi-decision] 决策请求上游临时故障（%s），第 %d/%d 次失败，"
                                       "%s 秒后再试",
                                       str(last.get("error") or "")[:140], t + 1, tries,
                                       int(opt.retry_delay))
                if t < tries - 1 and opt.retry_delay > 0:
                    await asyncio.sleep(opt.retry_delay)
            # 用户 m07898：这一轮（含重试）到底报了什么，必须留下来。
            err_text = str(last.get("error") or "")
            errors.append({"model": model or "", "via": kind, "error": err_text})
            # A non-transient image failure is not final until the text-only pass.
            if image_retry and not _is_transient_error(err_text):
                deferred.append(slot)
            else:
                failed(slot)
            if idx + 1 < len(plan.order):
                logger.warning("[multi-decision] 决策模型 %s 失败（%s），改用候选 %s",
                               model or "快速模型", err_text[:160] or "无报错",
                               plan.order[idx + 1].key or "快速模型")
        if _is_transient_error(last.get("error")):
            for previous in deferred:
                failed(previous)
        last.update(budget)
        last["errors"] = list(errors)
        return last

    # ---------- 对外入口 ----------
    async def one_shot(self, messages, client=None, model: str = "",
                       timeout: float = 120.0, effort: str = "") -> dict:
        """发一次纯对话请求（回复页的「测试」按钮用，用户 m01977）。

        跟决策链共用 _one_call，所以 token / 模型身份 / reasoning 的口径一致。
        """
        if client is None:
            client = self._client_for(model)
        if client is None:
            return {"ok": False, "error": "取不到模型客户端"}
        return await self._one_call(client, messages, [], timeout, effort)

    async def decide(self, sid: str, messages, opt: DecisionOptions,
                     identity: str = "", images=None, *, raw_sid="") -> dict:
        """跑一次决策。返回结构给 engine / 快照 / 页面共用。"""
        started = time.time()
        # v4.89（用户 m14715 第 1 条）：决策页不再有「设置里那份人格」——人设只能由
        # 提示词布局里的人格模块显式选文件，没选就是空的。
        persona = ""
        from .request_tool_catalog import decision_native_tools, decision_tools

        tools = await decision_tools(self, opt.tools, sid, raw_sid)
        layouts = getattr(self.plugin, "prompt_layouts", None)
        spawn_allow = None
        spawn_event = None
        if layouts is not None:
            try:
                raw_policy = await layouts.subagent_policy_for(raw_sid or sid)
                spawn_allow = layouts.subagent_spawn_allow("decision", layouts.layout("decision", sid)[0], raw_policy)
            except Exception:
                logger.debug("[multi-decision] 决策链子代理清单读取失败", exc_info=True)
                spawn_allow = None
            if spawn_allow:
                try:
                    spawn_event = self.plugin.engine._trigger_event(sid)
                except Exception:
                    spawn_event = None
                native_tools = await decision_native_tools(self, tools, sid=sid, raw_sid=raw_sid,
                                                           event=spawn_event)
                native_off = set(layouts.native_off("decision", sid))
                seen = {str(getattr(t, "name", "") or "") for t in tools}
                tools = list(tools) + [t for t in native_tools
                                       if getattr(t, "name", "") not in seen
                                       and getattr(t, "name", "") not in native_off]
        dyn = ""
        dyn_parts = []
        final_hint = ""
        sticker_provider_id = 0
        if layouts is not None:
            compiled = await layouts.assemble_decision(sid, opt, picked_tools=tools, raw_sid=raw_sid)
            # Use the same enabled, tool-gated module as the assembled request.
            final_hint = next((str(part["text"]).strip() for part in compiled["parts"]
                               if part.get("type") == "final_hint"), "")
            # 用户 m05691：系统动态段勾上「启用」以后，这些内容要拼在本轮消息的最下面一条
            # （跟回复页的动态段同一个位置）——决策看到的是同一份现场信息，不再只看 system。
            dyn_parts = [{"name": str(p.get("name") or ""), "label": str(p.get("label") or ""),
                          "text": str(p.get("text") or "")}
                         for p in compiled["parts"]
                         if p.get("inject") and str(p.get("text") or "").strip()]
            dyn = "\n\n".join(p["text"] for p in dyn_parts)
            # 用户 m03879：记录侧只算真正进了 system 的那几段。实时窗口 / 动态段是拼在聊天记录
            # 后面（user 末尾）的，以前也被算进 system_parts，记录页就显示成「系统提示词 1020 字」。
            # R54（G1）：预览兜底的 sample_only part 不能混进真实决策 system。
            system_parts = [p["text"] for p in compiled["parts"]
                            if not p.get("dynamic") and not p.get("sample_only")]
            system_text = compiled["system"]
            sticker_provider_id = next((
                p["_sticker_provider_id"] for p in compiled["parts"]
                if p.get("_sticker_provider_id") and p.get("type") == "framework"
                and not p.get("dynamic") and not p.get("inactive")
                and p["text"].strip() and p["text"].strip() in system_text
            ), 0)
        else:
            help_text = ""
            if tools:
                help_text = TOOL_HEAD % {
                    "rounds": max(1, opt.tool_rounds),
                    "calls": max(1, int(getattr(opt, "tool_calls_per_turn", 5) or 5)),
                }
            system_parts = self.build_system(opt, persona, help_text,
                                             identity or self.identity_text(), sid)
            system_text = "\n\n".join(system_parts)
            dyn, _ = render_decision_format(DECISION_FORMAT_HARD, self._bot_name(sid))
            dyn_parts = [{"name": "dynamic", "label": "强化格式遵守", "text": dyn}]

        # An extra timing signal is opt-in to the actual request, not to the model.
        trim_prompt = trim_prompt_from_parts(dyn_parts)

        def request_parts(selected_images):
            chat, used = self.chat_payload(messages, selected_images, dyn)
            # 记录与本次实际挂载的图片同源；纯文字重判不能沿用首次的图号。
            body = self.transcript(messages, sid, images=used)
            prompt = body or "（这段时间没人说话）"
            if dyn:
                prompt += "\n\n" + dyn
            if not chat:
                chat.append({"role": "user", "content": prompt})
            return [{"role": "system", "content": system_text}] + chat, used, body, prompt

        # v4.64（用户 m35742）：决策请求改成跟回复请求一个样子——[system] + 一条聊天一条消息，
        # 图挂在自己那条消息里，动态段拼在最后一条 user 后面。
        # 以前的写法是「整段摊成一条 user、图夹在正文前后」：正文每轮都要长几条，一长就把
        # 后面那串图整串顶成未命中（真实记录长期只有 13%）；把图提到最前面也救不了——
        # 窗口一裁，最旧那张图没了，整串前缀立刻全废（实测 16:30/16:34 两轮都只剩 system
        # 的 384 命中）。拆成一条条消息以后，老消息和它自己的图都停在原位，新消息只接在
        # 后面，前缀就是追加式的——跟回复侧同一个道理。
        payload, img_rows, body, user_text = request_parts(images or [])
        # 只存逐条摘要，不保存 data URL；动态段与工具续轮不属于基础聊天前缀。
        chat_comparison = _comparison_snapshot(payload[1:], dyn)
        tool_cache: dict = {}
        request_start = time.monotonic()
        if trim_prompt:
            notify = getattr(getattr(self.plugin, "engine", None), "note_decision_trim_request", None)
            if callable(notify):
                notify(sid)
        got = await self._chain(payload, tools, opt, tool_cache, sid=sid,
                                image_retry=bool(img_rows),
                                final_hint=final_hint, trim_requested=bool(trim_prompt),
                                spawn_allow=spawn_allow, spawn_event=spawn_event)
        # 用户 m07898：主模型这一轮的真实报错要跟着结果走，切到备用并成功之后
        # 也不能丢——记录页 / 快照里要能看出「为什么换备用了」。
        model_errors = list(got.get("errors") or [])
        usage = list(got.get("usage") or [])
        parsed = got.get("parsed")
        # 带图那次没成（上游不认 image_url / 图太大 / 模型没有视觉），退回纯文字再判
        # 一次：宁可这一次看不见图，也不能因为有图把整轮判断判死。
        img_fallback = False
        img_busy = False
        img_err = ""
        img_tries = 0
        if img_rows and not (bool(got.get("ok")) and parsed):
            # v4.65（用户 m36234）：带图那次的真实报错要留下来。以前只留「最后一次
            # 尝试」的 error（纯文字那次），带图为什么没成、试了几次，事后全查不到。
            img_err = str(got.get("error") or "")[:300]
            img_tries = int(got.get("attempts") or 0)
            # v4.67（用户 m02347）：上游 5xx / 429 / 超时是临时过载，跟这一轮带没带图无关——
            # 同一个请求换成纯文字一样会挂，白花一次调用还把「带图失败」记到这一轮头上。
            # 这类失败只按重试设置再试（参数跟「决策失败重试」共用），试完仍失败就按决策
            # 失败处理（fail_action 决定放行还是拦下），图不丢、原图留在记录里。
            img_busy = _is_transient_error(img_err)
            if img_busy:
                logger.warning("[multi-decision] 决策带图请求上游临时故障（%d 张图，试了 %d 次）：%s，"
                               "本轮按决策失败处理，不丢图重判",
                               len(img_rows), img_tries, img_err[:200])
            else:
                logger.warning("[multi-decision] 决策带图失败（%d 张图，试了 %d 次）：%s，退回纯文字重判一次",
                               len(img_rows), img_tries, img_err[:200])
                img_fallback = True
                payload, img_rows, body, user_text = request_parts(None)
                chat_comparison = _comparison_snapshot(payload[1:], dyn)
                got = await self._chain(payload, tools, opt, tool_cache,
                                        reuse_first=True, reuse_media=False, sid=sid,
                                        final_hint=final_hint, trim_requested=bool(trim_prompt),
                                        spawn_allow=spawn_allow, spawn_event=spawn_event)
                model_errors.extend(got.get("errors") or [])
                usage.extend(got.get("usage") or [])
                parsed = got.get("parsed")
        out = {
            "ok": bool(parsed) and bool(got.get("ok")),
            "reply": bool(parsed.get("reply")) if parsed else False,
            "reason": (parsed or {}).get("reason", ""),
            "say": (parsed or {}).get("say", ""),
            "raw": str(got.get("text") or "")[:4000],
            # 用户 m01977：思考过程跟着结果一起回给页面（测试窗里显示）。
            "reasoning": str(got.get("reasoning") or ""),
            "error": str(got.get("error") or ""),
            "model": str(got.get("model") or ""),
            "via": str(got.get("via") or ""),
            # 用户 m06215：这一轮真正下发的思考等级（空 = 跟随模型自己的设置）。
            "effort": str(got.get("effort") or ""),
            "attempts": int(got.get("attempts") or 0),
            "steps": list(got.get("steps") or []),
            "elapsed": round(time.time() - started, 3),
            "request_elapsed": round(time.monotonic() - request_start, 3),
            "input_tokens": sum(int(item.get("input") or 0) for item in usage),
            "output_tokens": sum(int(item.get("output") or 0) for item in usage),
            "cached_tokens": sum(int(item.get("cached") or 0) for item in usage),
            "usage": usage,
            "tools_used": [str(getattr(t, "name", "")) for t in tools],
            "system_parts": system_parts,
            "transcript": body,
            "chat_comparison": chat_comparison,
            # 用户 m06046 图3：记录页以前只拿 transcript 拼快照，动态段注没注入看不出来。
            # 这里把「真正发给模型的那条 user 消息」和它末尾追加的动态段一并交出去。
            "user_prompt": user_text,
            "dynamic_text": dyn,
            "dynamic_parts": dyn_parts,
            # v4.39（用户 m20816）：这一轮真带了几张图、都是谁在什么时候发的。
            "images": img_rows,
            "image_count": len(img_rows),
            "images_fallback": img_fallback,
            "images_fallback_error": img_err,
            "images_fallback_attempts": img_tries,
            "model_errors": model_errors,
            # v4.67（用户 m02347）：这一轮是「上游临时故障」而不是「图有问题」时标出来，
            # 记录页 / 快照里能一眼分清。
            "upstream_busy": img_busy,
            "trim_requested": bool(trim_prompt),
            "trim_signal": got.get("trim_signal") if trim_prompt else None,
            "trim_status": decision_trim_status(got.get("text"), bool(trim_prompt)),
            "sid": sid,
        }
        if sid and getattr(self.plugin, "window", None) is not None:
            try:
                from ..window.record_view import capture_decision
                capture_decision(self, sid, payload, img_rows, out)
            except Exception:
                logger.debug("[multi-decision] 未取得决策展示副本", exc_info=True)
        if not out["ok"]:
            # 失败时按配置决定放行还是拦下。放行 = 当成没装进阶模式，走原来的完整流程。
            out["reply"] = (opt.fail_action != "block")
            out["failed"] = True
        elif sticker_provider_id and not out["reply"] and not out["error"]:
            choice = _sticker_choice(got.get("text"))
            current = getattr(self.plugin, "prompt_layouts", None)
            enabled = (choice and current is not None and any(
                part.get("type") == "framework" and part.get("key") == "format:sticker_plus"
                and part.get("enabled") for part in current.layout("decision", sid)[0]["modules"]))
            if enabled and decision_sticker_ready(getattr(self.plugin, "ctx", None), sticker_provider_id):
                out["sticker_plus"], trim = choice
                if trim_prompt:
                    out["trim_signal"] = trim
        return out

    def _image_rows(self, images) -> list:
        """把要发的图编成 data URL，顺手记下体积（v4.39，用户 m20816）。"""
        rows = []
        for it in list(images or []):
            if not isinstance(it, dict):
                continue
            url = _image_data_url(str(it.get("path") or ""))
            if not url:
                continue
            # v4.41（用户 m21541）：体积估算要算上这次真发出去的图。base64 的长度就是
            # wire 上多出来的体积，源图大小按同一套公式反推（跟 payload_metrics 一致）。
            _enc = url.split(",", 1)[1] if (url.startswith("data:") and "," in url) else ""
            _b64 = len(_enc)
            _src = (_b64 // 4 * 3 - _b64 + len(_enc.rstrip("="))) if _b64 else 0
            rows.append({"path": str(it.get("path") or ""), "mime": str(it.get("mime") or ""),
                         "ts": str(it.get("ts") or "").strip(), "who": str(it.get("who") or "").strip(),
                         "mid": str(it.get("mid") or "").strip(),
                         "b64": _b64, "bytes": _src, "url": url})
        return rows


    def chat_payload(self, messages, images=None, dyn: str = "", *,
                     version: int = CHAT_FORMAT_VERSION) -> tuple:
        """把窗口消息编成一条条聊天消息（v4.64，用户 m35742）。

        跟回复请求同一个形状：一条聊天一条消息，user / assistant 分开，
        图挂在自己那条消息里；动态段拼在最后一条 user 的正文后面。
        正文与回复请求同一份窗口原文（时间、message_id、昵称/user_id、原始标签都在）；
        version=1 只用于旧决策记录按当时的精简格式回放核对。
        返回 (payload_msgs, image_rows)，image_rows 是不带 base64 的那份，给记录页用。
        """
        rows = self._image_rows(images or [])
        available = {(row["mid"], row["path"]) for row in rows}
        by_mid = {}
        loose = []
        for r in rows:
            if r.get("mid"):
                by_mid.setdefault(str(r["mid"]), []).append(r)
            else:
                loose.append(r)
        msgs = []
        used = []
        image_types = ("kira_image_ref", "image_url", "image", "input_image")
        # v4.92（用户 m13535）：窗口里留着工具往返时，调用和结果必须成对发出去，
        # 少一边上游就 422 整轮作废（2026-11-12 早上 22 轮）。先把两边都齐的调用
        # 挑出来，孤立的调用、孤立的结果都不发。
        calls_all = {}
        for _m in messages or []:
            for _c in _tool_calls_of(_m):
                calls_all[_c["id"]] = _c
        has_result = set()
        for _m in messages or []:
            if str(_field(_m, "role") or "").strip().lower() != "tool":
                continue
            _cid = str(_field(_m, "tool_call_id") or "").strip()
            if _cid:
                has_result.add(_cid)
        paired = set(calls_all) & has_result

        def _push(_role, _content, _calls=None):
            row = {"role": _role or "user", "content": _content}
            if _calls:
                row["tool_calls"] = _calls
            msgs.append(row)

        for m in messages or []:
            role = str(_field(m, "role") or "").strip().lower()
            if role == "system":
                continue
            if role == "tool":
                # v4.92（用户 m13535）：工具结果不再一律丢——窗口里有成对的调用时
                # 原样带上，决策也看得到 bot 上一轮查到了什么；孤立的结果（对应的
                # 调用已被裁掉）上游判非法（422 missing field tool_call_id），不发。
                cid = str(_field(m, "tool_call_id") or "").strip()
                if not cid or cid not in paired:
                    continue
                msgs.append({"role": "tool", "tool_call_id": cid,
                             "content": _text_of(_field(m, "content"))})
                continue
            content = visible_image_labels(_field(m, "content"), available)
            raw = _text_of(content)
            if version >= 2:
                body = raw
            else:
                body = ("\n".join(_clean_bot(raw)) if role == "assistant"
                        else _clean_user(raw))
            # 只发配对齐全的调用：有调用没结果的，上游同样会拒（tool_calls 后面
            # 必须跟 tool 消息）。
            mine_calls = ([c for c in _tool_calls_of(m) if c["id"] in paired]
                          if role == "assistant" else [])
            got = by_mid.pop(_mid_of_text(raw), []) if rows else []
            inline = isinstance(content, (list, tuple)) and any(
                isinstance(p, dict) and p.get("type") in image_types for p in content)
            if inline and got:
                # 窗口已准备好 [正文, 图, 图后说明]，严格按原 part 逐项发。
                # images 只是本轮允许带图的白名单，不能用其中的旧原图覆盖派生图。
                parts = []
                selected = []
                head_cleaned = False
                for p in content:
                    if not isinstance(p, dict):
                        if isinstance(p, str) and p:
                            parts.append({"type": "text", "text": p})
                        continue
                    typ = p.get("type")
                    if typ == "text" or (not typ and "text" in p):
                        text = str(p.get("text") or "")
                        if not head_cleaned and text.strip():
                            if version < 2:
                                text = ("\n".join(_clean_bot(text)) if role == "assistant"
                                        else _clean_user(text))
                            head_cleaned = True
                        if text:
                            parts.append({"type": "text", "text": text})
                    elif typ in image_types:
                        value = p.get("image_url")
                        path = str(p.get("path") or p.get("url") or
                                   (value.get("url") if isinstance(value, dict) else value) or "")
                        row = next((r for r in got if r["path"] == path and id(r) not in selected), None)
                        if row is not None:
                            image = {"url": row["url"]}
                            detail = p.get("detail") or (value.get("detail") if isinstance(value, dict) else None)
                            if detail:
                                image["detail"] = detail
                            parts.append({"type": "image_url", "image_url": image})
                            selected.append(id(row))
                            used.append(row)
                if selected:
                    _push(role, parts, mine_calls)
                elif body.strip():
                    _push(role, body, mine_calls)
            elif got and not inline:
                # 旧记录只有正文时仍按编号兜底；有 prepared refs 的消息不得补回旧图。
                parts = [{"type": "text", "text": body.strip() and body or "[图片]"}]
                for r in got:
                    parts.append({"type": "image_url", "image_url": {"url": r["url"]}})
                    used.append(r)
                _push(role, parts, mine_calls)
            elif body.strip():
                # images=None/[]（包括视觉失败后的纯文字降级）不发送 content 内图片。
                _push(role, body, mine_calls)
            elif mine_calls:
                # 正文空、纯调工具的 assistant 行：配对齐全时也要发，否则下一轮
                # 的 tool 结果没有归属（上游只认紧跟着的那条 assistant）。
                _push(role, "", mine_calls)
        # 对不上号的图（老记录里没带 message_id）不丢：单独一条 user 摆在最后。
        if by_mid:
            _seen = set()
            for r in rows:
                k = str(r.get("mid") or "")
                if k and k in by_mid and k not in _seen:
                    _seen.add(k)
                    loose.extend(by_mid[k])
        if loose:
            parts = [{"type": "text", "text": ("【本轮图片】这几张图是这段聊天里刚发过来的，"
                                               "看清楚再决定要不要接话：")}]
            for r in loose:
                parts.append({"type": "image_url", "image_url": {"url": r["url"]}})
                used.append(r)
            msgs.append({"role": "user", "content": parts})
        if dyn:
            for i in range(len(msgs) - 1, -1, -1):
                if msgs[i].get("role") != "user":
                    continue
                c = msgs[i].get("content")
                if isinstance(c, str):
                    msgs[i]["content"] = (c + "\n\n" + dyn) if c else dyn
                else:
                    # 动态内容在整条消息最末尾，不插到图和固定说明之前。
                    c.append({"type": "text", "text": dyn})
                break
            else:
                msgs.append({"role": "user", "content": dyn})
        return msgs, [dict((k, v) for k, v in r.items() if k != "url") for r in used]

    def status(self) -> dict:
        key = self._fail_model_key
        until = self._cool_of(key)
        return {
            "fail_streak": self._streak_of(key),
            "fallback_until": until,
            "fallback_left": max(0, int(until - time.time())),
            "tools": len(self._catalog),
            "identity_at": self._identity_at,
        }

    def reset_fail(self) -> None:
        for key in self._tracked_models:
            self._pool.reset(key)
        self._tracked_models.clear()
        self._fail_model_key = ""
