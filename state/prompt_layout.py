"""有序提示词装配：预览与实际请求同源，原生 Prompt 不重建、不接管发送流程。"""
from __future__ import annotations

import copy
from collections import Counter
from functools import lru_cache
from datetime import datetime
import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path

from . import compat
from .format_plugins import (PLUGIN_SUFFIX, ROOT_TAG_HEAD, decision_sticker_ready,
                             disabled_format_providers, tag_values)
from .plugin_seg_cards import PluginSegCards
from .plugin_segs import PluginSegs
from .sids import bot_name, normalize_sid
from .tracer import tool_definition_usage_from_tools, _tool_definition_tokens_est
from .summary_module import summary_task_kind
from .subagent_reply_modules import PRESET_LIST_MODULE, RETIRED_SYSTEM_MODULES, excluded_preset_ids

# 用户实测（23:45）：这里原来是模块自己的 logger，插件的文件日志只挂在
# get_logger("multi_decision", "orange") 上——「最后一轮提醒已追加/已替换」这类 INFO 压根没写进
# log.log，导致误判「没日志=没注入」。跟 engine / decision_phase 用同一个。
try:  # 离线测试里 core 不一定在
    from core.logging_manager import get_logger as _plugin_logger  # type: ignore
except Exception:  # pragma: no cover - 只在离线测试里
    _plugin_logger = None  # type: ignore
logger = _plugin_logger("multi_decision", "orange") if _plugin_logger else logging.getLogger(__name__)
# 框架 Prompt 不带 kwargs 时只提醒一次：每轮回复请求都会走到 _patch_agent_limits。
_WARNED_PROMPT_KWARGS = False
# 用户 m06706：JEV 是第三类提示词（jev），跟决策 / 回复各存各的，谁也覆盖不了谁。
KINDS = {"decision", "reply", "jev"}


# custom = 引用「自定义模板库」里的一条；realtime_marker / dynamic_marker 只标位置、不注入 system。
# JEV 页的判断规则跟决策页一样是「自写文本」块，正文就在布局里，不另设引用型。
TYPES = {"text", "custom", "identity", "framework", "decision_prompt",
         "decision_format", "persona", "tools", "tools_advice", "realtime_marker", "dynamic_marker",
         "dynamic", "system_dynamic", "system_memory", "system_time",
         # 用户 m21698：默认记忆插件追加的两段也进布局，跟别的段一样能看见、能挪。
         # 用户 m02800：提示词模块注册口——黑话 / 样式学习 / 模拟日程这类功能注册一个模块，
         # 往动态段里塞自己算好的文字，装配侧只认这一种块。
         # 用户 m20722：别的插件注入的段——自动建卡，只读、可关、位置可挪。
         "plugin_memory", "plugin_memory_ctx", "module", "plugin_seg",
         # 用户 m8xxx：框架最后一步追加的收尾提醒，做成可编辑块（只进消息层，不进 system）。
         "final_hint"}
DYNAMIC = {"sessions", "chat_env", "memory", "time"}
#: 用户 m11025：这两段框架的环境信息在真实请求里已被 _drop_noisy_prompts 删掉
#: （decision/engine.py 的 _NOISY_PROMPT_NAMES），系统动态段再显示出来就是
#: 「早就删掉的东西又回来了」。预览和真实请求必须是同一份。
NOISY_NAMES = ("sessions", "chat_env")
# 宿主原生子代理工具：随子代理清单出现，默认勾上、可取消；
# 与插件注入的普通工具分开统计和排版（用户 m17221）。
NATIVE_TOOL_NAMES = ("spawn_agent", "list_agents", "send_message",
                     "followup_task", "interrupt_agent")
# 用户 m3284：占位符只列「框架 / 插件在请求时自动填进去」的那几段。
# 静态默认提示词不在这里——它们是给玩家改的正文，不是占位符。
# sessions / chat_env 也不列：它们在真实请求里被 _drop_noisy_prompts 删掉了（见 NOISY_NAMES）。
# 2026-11-21（J）：角色扮演、实时窗口这两段不再当占位符列——人格由「角色扮演」模块自己挑
# 文件、实时窗口只是位置说明，都不是能往正文里抄的变量。
PLACEHOLDER_SPECS = (
    ("identity", "你的身份", ("accounts",), "平台、账号、群 / 私聊信息"),
    ("tools", "工具说明", ("tools_note",), "工具调用规则和本轮所需的特殊说明"),
    ("memory", "记忆段", (), "记忆插件这一轮注入的内容"),
    ("time", "时间段", (), "当前时间与时段"),
    ("bot", "bot 昵称", ("name", "self"), "这个会话里 bot 自己的昵称"),
)

# 用户 m00364：工具说明以前把框架那行「## Tools 说明」整段顶掉了，注入后这一段没有标题，
# 跟身份 / 记忆 / 时间几段对不上。抬头前面补回同一行，跟框架模板、没勾工具时的占位行一致。
TOOLS_TITLE = "## Tools 说明"
# 用户 m02159 图3：身份段两边本来就是同一个文件，命名规则跟决策那边统一——去掉英文括注。
LABELS = {"role": "角色设定", "persona": "角色扮演", "chat_rules": "注意事项提示词",
          "attention": "注意事项", "output": "输出要求", "format": "输出格式",
          "accounts": "你的身份", "tools": "工具说明", "memory": "记忆",
          "time": "时间", "sessions": "会话信息", "chat_env": "聊天环境"}
# 用户 m01209（图1/图3）：模块标题一律等于所选模板名，注入时格式才整齐。
TYPE_LABELS = {"text": "自写文本", "custom": "自定义模板",
               "decision_prompt": "决策提示词", "decision_format": "输出规则",
               "identity": "你的身份", "persona": "角色扮演",
               "tools": "工具调用", "tools_advice": "工具说明", "realtime_marker": "实时窗口",
               "dynamic_marker": "动态尾段", "dynamic": "动态段",
               "system_dynamic": "系统动态段", "system_memory": "记忆段",
               "system_time": "时间段",
               "plugin_memory": "记忆插件注入",
               "plugin_memory_ctx": "记忆插件 · 本轮上下文",
               "module": "模块", "plugin_seg": "插件注入",
               "final_hint": "最后一轮提醒"}
# 用户 m15846：骨架名精简过（「什么时候接」→「该接」等），老布局里存的是旧名，
# 归一化时顺手换掉，否则下拉里对不上目录、显示成「自写」。
LEGACY_LABELS = {
    "什么时候接": "该接",
    "什么时候别接": "别接",
    "什么时候给高概率": "该给高概率",
    "什么时候给低概率": "别给高概率",
    "是不是在跟我说": "是否对我说",
}
# 身份段由框架自动填好，只让看、不让改（用户图6）。
READONLY_TYPES = {"identity", "system_dynamic", "system_memory", "system_time",
                  "plugin_memory", "plugin_memory_ctx"}
# 只有这几种存正文；其余都是「引用」，保存时不落正文，所以永远覆盖不了默认模板。
BODY_TYPES = {"text", "custom", "realtime_marker", "dynamic", "final_hint"}

# 用户 m10789：format 模板里有 {{ message_types }} / {{ root_tags }}，真实请求要等框架在 assemble
# 阶段把标签清单填进去才渲染得出来。预览里先填一份：能用上最近一次真实请求的值就用真的，
# 没有就先写一句说明，别让整段消失（原来 StrictUndefined 一抛，整段 format 就没了）。
_TAG_FILL = {"message_types": "", "root_tags": "", "sticker_list": ""}
_TAG_FILL_NOTE = "（这一段由框架按当前语言与适配器支持的标签自动填写）"
# 用户 m2013：输出格式段里这两处是框架每轮现填的（可用标签清单 / 控制标签），
# 卡片正文要显示成占位符，不能只留一句说明。花括号分开拼，源码里不出现连写的两对。
_PH_OPEN, _PH_CLOSE = "{" * 2, "}" * 2
_TAG_TOKENS = ("message_types", "root_tags")


def _tag_token(name):
    return _PH_OPEN + str(name) + _PH_CLOSE


# 用户 m16663：表情包块要有一个专用占位符。默认块从 message_types 里切出清单；
# 自定义块保存后仍靠这个占位符在请求时现填，不会把保存那一刻的清单冻住。
_STICKER_ITEM_RE = re.compile(r"\[[^\]\n]+\]\s*\S[^\n]*")


def _sticker_list_from_prompt(text):
    """从标签清单里摘出表情包的 [id] 描述行。

    2026-11-29（用户 m16663）：宿主的 StickerTag.description 把第一条表情直接
    拼在「如下：」后面，和 <sticker> 同在一行；只从第二行开始扫会漏掉这一条。
    """
    raw = str(text or "")
    start = raw.find("<sticker>")
    if start < 0:
        return ""
    items, first = [], True
    for line in raw[start:].splitlines():
        if first:
            first = False
            pos = line.find("[")
            if pos < 0:
                continue
            line = line[pos:]
        elif line.lstrip().startswith("<") and not line.lstrip().startswith("<sticker>"):
            break
        hit = _STICKER_ITEM_RE.search(line)
        if hit:
            items.append(line[hit.start():].strip())
        elif items and line.strip():
            # 清单后面已经是下一段标签/说明了，别把别家的字一起吃进来。
            break
    return "\n".join(items)


def _sticker_list_from_tag_set(tag_set):
    """优先直接读 sticker 标签的 description；拿不到再从整份标签清单里刮。"""
    try:
        tag = tag_set.get("sticker")
    except Exception:
        tag = None
    if tag is not None:
        got = _sticker_list_from_prompt(str(getattr(tag, "description", "") or ""))
        if got:
            return got
    try:
        return _sticker_list_from_prompt(str(tag_set.to_prompt() or ""))
    except Exception:
        return ""


def _sticker_display_text(text, tags):
    """把表情包块里的当前清单换回占位符，编辑框显示的就是可保存的动态版本。"""
    body = str(text or "")
    sticker = str(tags.get("sticker_list") or "").strip("\n")
    token = _tag_token("sticker_list")
    if sticker and sticker in body:
        return body.replace(sticker, token)
    if token in body:
        return body
    return body.rstrip() + "\n" + token

def _format_body(rendered, template):
    """输出格式段的卡片正文：模板里的动态变量换成占位符，其余原样。"""
    body = str(template or "")
    if not body.strip():
        body = str(rendered or "").replace(_TAG_FILL_NOTE, _tag_token("message_types"))
    for name in _TAG_TOKENS:
        body = re.sub(r"\{\{\s*" + name + r"\s*\}\}", _tag_token(name), body)
    return body
# 用户 m02993：动态段默认就是这段「强化格式遵守」——拼在本轮聊天记录最后，紧贴模型开口的位置，
# 专门提醒模型把回复包进 <msg>（记录里出现过只回裸文本、发不出去的情况）。
LEGACY_REPLY_FORMAT_HARD = (
    "## 格式强化（Format）\n"
    "1. 你的全部输出必须包在 <msg> 里，一个气泡一个标签：\n"
    "   <msg message_id=\"\"><text>要说的话</text></msg>\n"
    "2. 标签外面多写的字发不出去——写在外面等于这一轮白说。\n"
    "3. 想说几句就写几个 <msg>，别把几句话塞进同一个 <text>。\n"
    "4. 直接开口说话：不要解释为什么这么回，也不要复述这段规则。\n"
    # 用户 m04617 图8：光说「要包 <msg>」不够——这一轮要是真不该开口，
    # 也得给模型一个说得清、插件认得出来的写法，不然它就会硬答一句。
    "5. 确实不该开口时（判断错了、群里已经说完、话题插不进），只输出一个空壳\n"
    "   <msg></msg>，一个字都别多写——空壳代表「这条不发」，群里不会出现任何东西。\n"
)

DYNAMIC_TEMPLATE_DEFAULT = (
    "## 格式强化（Format）\n"
    "1. 要发给用户的聊天内容都放在 <msg> 里，一个气泡一个标签：\n"
    "   <msg><text>要说的话</text></msg>\n"
    "2. 不要在标签外写聊天正文。只有本轮附带任务明确要求内部控制段时，"
    "才按该任务的格式写在最后一个 </msg> 之后，不放进气泡。\n"
    "3. 想说几句就写几个 <msg>，别把几句话塞进同一个 <text>。\n"
    "4. 直接开口说话：不要解释为什么这么回，也不要复述这段规则。\n"
    "5. 确实不该开口时，用空壳 <msg></msg> 表示不发，空壳里不要写字。\n"
)
DYNAMIC_TEMPLATE_NAME = "强化格式遵守"
REFERENCE_DEFAULT = (
    "### 强化引用\n"
    "你要回的那条消息之后，如果有其他人插话，第一条回复就引用目标原消息，让人看得出你在回哪句。"
    "紧接着回，或中间只是同一个人连续发言，不必特意引用。同一组回复只在第一条引用一次。\n"
    "写法：<msg><reply>消息ID</reply><text>正文</text></msg>。<reply> 必须放在 <msg> 内的第一位，"
    "不能单独发送。照抄目标原消息的 message_id，负号也要保留；找不到真实 ID 就不要编造。"
)

# 用户 m8xxx：框架在工具循环最后一步往 messages 末尾追加一条 <system_reminder> 收尾提示。
# 以前它是写死在框架里的英文；现在做成可编辑模块，运行时用这段正文替换掉（外壳标签保留）。
FINAL_HINT_DEFAULT = (
    "这是本回合最后一次模型调用。请现在收束本轮，不要再发起依赖工具结果的新工作——"
    "这一轮的工具结果不会再回到你这里。要回复用户的内容就在这次回复里给出，"
    "基于已经拿到的信息来写。如果还需要用户补充什么，就直接说明缺什么、给出下一步；"
    "这一轮不需要回复用户时，可以只输出 <msg/>。"
)

# 用户 m23028：记忆插件那两段的正文是插件在请求时现算的（只读类型不落正文），抓不到真实文本时
# 卡片会空成 0 字。这两份默认模板只在预览里顶位——真发请求时没有真实正文就不注入。
PLUGIN_MEMORY_DEFAULT = (
    "使用 memory_add 保存稳定事实（semantic）、重要经历（episodic）或明确的互动约定（procedural）。\n"
    "保留原语言，不编造事实、经历、偏好或人格设定。owner_type 为 user、group 或 self。\n"
    "群聊里关于某人的信息仍属于 user，群体共同信息属于 group；self 属于当前人格。\n"
    "新记忆仅在当前会话可见。批次有多个发言者时，用户记忆必须指定 user_id，所有写入、修改和删除\n"
    "必须指定 source_message_id。标识须从收到的消息或下方上下文复制，不能根据昵称猜测用户。\n"
    "添加可能重复的内容前，以及需要回忆但上下文不足时，使用 memory_search。\n"
    "使用简短的原语言关键词检索，偶尔跨语言时自行翻译关键词。空查询列出可见记忆，offset 用于分页；\n"
    "include_inactive 可找回已完成、已取消、已被替代或已过期的记忆，memory_id 可获取单条可见记忆。\n"
    "更新和删除使用稳定 memory_id 及查询返回的 revision；发生冲突后重新读取。\n"
    "core=true 仅用于少量稳定且必要的信息，它是加载偏好，不是内容分类。\n"
    "计划和临时状态可用 status 和 expires_at（Unix 秒）管理；记下计划不等于设置提醒。\n"
    "优先更新已有事实，同时保留有意义且标明日期的经历。"
)
# 本轮上下文没抓到时的骨架：形状跟插件每轮追加的那份 JSON 一致。
PLUGIN_MEMORY_CTX_DEFAULT = (
    '{\n'
    '  "persona_id": "default",\n'
    '  "session_id": "group:1145141974",\n'
    '  "sources": [\n'
    '    {"source_message_id": "63164553", "user_id": "3212133758"}\n'
    '  ]\n'
    '}'
)

# 用户 m13442 第 4 条：框架 output 段里把「总轮次不得超过5轮」「最多调用5个工具」烤成了
# 字面数字（模板在 BuildRequest 阶段就渲染完了）。插件接管这两项之后，预览里也要显示
# 插件当前的值，否则设置页看到的和模型收到的是两套数。
_RE_LOOP_LIMIT = re.compile(r"(总轮次不得超过)\s*\d+\s*(轮)")
_RE_CALL_LIMIT = re.compile(r"(最多调用)\s*\d+\s*(个工具)")
_RE_LOOP_TOKEN = re.compile(r"\s*\{\{\s*max_tool_loop\s*\}\}\s*")
_RE_CALL_TOKEN = re.compile(r"\s*\{\{\s*max_tool_calls_per_turn\s*\}\}\s*")
# 用户 m5472：工具说明抬头里的两个数以前也是字面量（「最多 5 个」「工具最多执行 4 轮」）。
# 只认插件自己写死的那两句，不去扫工具描述正文，免得把别人工具里恰好的「最多 N 个」也换掉。
_RE_TOOL_CALLS_LIMIT = re.compile(r"(同时调多个，最多)\s*\d+\s*(个)")
_RE_TOOL_LOOP_LIMIT = re.compile(r"(工具最多执行)\s*\d+\s*(轮)")
# Only the old generated header and its rows, never arbitrary bullets or user modules.
_LEGACY_TOOL_LIST = re.compile(
    r"^(?:下面是你可以使用的工具。)?需要用到工具才能办的事[^\n]*\n"
    r"调工具时 name 原样写下面的工具名，[^\n]*\n工具结果会贴回给你，[^\n]*\n"
    r"如果到最后一轮仍没有合适的结果，就直接回复告知。\n- [^\n]*(?:\n─{20}\n- [^\n]*)*")


def _space_agent_limit_placeholders(text):
    """用户 m11934：轮数与单轮工具数的占位符两侧各留一个空格。"""
    body = _RE_LOOP_TOKEN.sub(" {{ max_tool_loop }} ", str(text or ""))
    return _RE_CALL_TOKEN.sub(" {{ max_tool_calls_per_turn }} ", body)


def _stamp_agent_limits(text, loop, calls):
    """把 output 段里的轮数/工具数换成插件值，数字与占位符两侧都留一个空格。"""
    loop, calls = int(loop), int(calls)
    body = _RE_LOOP_LIMIT.sub(lambda m: "%s %d %s" % (m.group(1), loop, m.group(2)), str(text or ""))
    body = _RE_CALL_LIMIT.sub(lambda m: "%s %d %s" % (m.group(1), calls, m.group(2)), body)
    return _space_agent_limit_placeholders(body)


def _agent_limit_display(text):
    """用户 m11934：设置页显示占位符，模型实际收到的是插件当前数字。"""
    body = _RE_LOOP_LIMIT.sub(lambda m: "%s {{ max_tool_loop }} %s" % (m.group(1), m.group(2)), str(text or ""))
    body = _RE_CALL_LIMIT.sub(lambda m: "%s {{ max_tool_calls_per_turn }} %s" % (m.group(1), m.group(2)), body)
    return _space_agent_limit_placeholders(body)


def _tool_limit_display(text):
    """用户 m5472：工具说明块在设置页显示占位符，真实请求仍填插件当前数字。

    Only format the rules, not appended advice or older tool rows.
    """
    body = str(text or "")
    cut = re.search(r"\n(?:\n|- )", body)
    head, rest = (body[:cut.start()], body[cut.start():]) if cut else (body, "")
    head = _RE_TOOL_LOOP_LIMIT.sub(
        lambda m: "%s {{ max_tool_loop }} %s" % (m.group(1), m.group(2)), head)
    head = _RE_TOOL_CALLS_LIMIT.sub(
        lambda m: "%s {{ max_tool_calls_per_turn }} %s" % (m.group(1), m.group(2)), head)
    return head + rest


def _message_field(message, name, default=None):
    """窗口快照给的是 OpenAIMessage，框架原文里可能还是 dict，两种都要能取。"""
    if isinstance(message, dict):
        return message.get(name, default)
    return getattr(message, name, default)


def _tidy_blanks(text) -> str:
    """用户 m23323：动态段几行拼起来会出现三四连换行（空记忆 / 空时间），压成最多一个空行。"""
    return re.sub(r"\n{3,}", "\n\n", str(text or ""))


def _pad_seg(text) -> str:
    """用户 m23323 图3：段与段之间统一留一个空行。

    真实请求这一路不是拼一个长字符串，而是一段一个 Prompt（各自带 end）；插件自己造的
    这几段 end 是空的，上一段末尾又没有换行，两段就会黏成一行。这里统一补成「正文 + 空行」。
    """
    return str(text or "").rstrip() + "\n\n"
# 用户 m02159 图1：实时窗口这一段要看得见「聊天记录会被拼在这里」，所以给一段假示例。
REALTIME_NOTE = (
    "这一段是模型看到的现场聊天记录：真实请求里由框架自动拼在这里，不是我们发出去的。\n"
    "它接在系统提示词的后面，条数由「窗口」里的上限决定；下面是示例，只用来看清位置。\n"
    "\n"
    "[19:02:11] 群友甲：这枪后坐力也太大了\n"
    "[19:02:19] 群友乙：压枪懂不懂\n"
    "[19:02:25] 群友甲：我这手机新买的，别教我身法\n"
)


# 用户 m10789：记忆正文由记忆插件在请求钩子里追加，决策请求不经过那个钩子，
# 所以插件自己现读一份补上；这段隐私约束跟记忆插件里的那份逐字一致。
MEMORY_RULE = (
    "### 隐私与安全约束"
    "- 绝对不要在回复中直接暴露原始记忆内容。"
    "- 不要主动提及用户的敏感个人信息（如QQ号，群号，电话号码、地址、身份证号等），即使记忆中包含这些内容。"
    "- 引用记忆内容时，使用自然的转述方式，而非逐字复述。"
    "- 如果用户明确要求查看自己的数据，可以简要概述，但仍应避免暴露系统内部结构。"
)


def module(mid, typ, label, key="", content="", enabled=True, location="", backup=None):
    out = {"id": mid, "type": typ, "label": label, "key": key, "content": content, "enabled": enabled}
    # 用户 m23037：插件注入段要记住它注入在 system 还是 user——两处都建卡，但位置与
    # 「关掉以后从哪儿摘」不一样。别的类型不带这个字段。
    if location:
        out["location"] = location
    # 用户 m13440：自写文本切成默认模板后，正文与名字不能在保存时被清掉，否则来源下拉
    # 里没有东西可以切回去。备份只服务提示词页编辑态，装配与请求都不读它。
    if backup:
        out["text_backup"] = backup
    return out


# 只有新安装或用户主动恢复才套用当时的出厂清单。后续增量按侧和代次声明，
# 不进入 _prepared 的自动补块链，也不从「当前缺少哪块」推测用户意愿。
PROMPT_GENERATION = 1
PROMPT_ADDITIONS = {
    "reply": (
        {"generation": 1, "after": "dynamic-tail", "region": "dynamic",
         "description": "有其他人插话时，提醒模型在第一条回复里引用原消息。",
         "module": module("reply-reference", "dynamic", "强化引用", content=REFERENCE_DEFAULT)},
    ),
}


def _managed_additions(doc, kind):
    raw = doc.get("managed_additions")
    managed = {mid for mid in raw if isinstance(mid, str) and 0 < len(mid) <= 100} if isinstance(raw, list) else set()
    ids = {row["id"] for row in doc.get("modules", [])}
    managed.update(item["module"]["id"] for item in PROMPT_ADDITIONS.get(kind, ()) if item["module"]["id"] in ids)
    return managed


def _insert_additions(modules, kind, generation):
    # 同一锚点下保持声明顺序。找不到锚点时放在对应区域末尾。
    tails = {}
    for item in PROMPT_ADDITIONS.get(kind, ()):
        row = item["module"]
        if item["generation"] > generation or any(m["id"] == row["id"] for m in modules):
            continue
        anchor = tails.get(item["after"], item["after"])
        at = next((i + 1 for i, m in enumerate(modules) if m["id"] == anchor), None)
        if at is None:
            at = len(modules)
            if item["region"] == "system":
                at = next((i for i, m in enumerate(modules) if m["type"] == "realtime_marker"), at)
        modules.insert(at, copy.deepcopy(row))
        tails[item["after"]] = row["id"]


_CN2KEY = {v: k for k, v in LABELS.items()}


def seg_key(name):
    """用户 m02993 图3：身份段两边本来就是同一份文件，名字也要统一。

    框架给的分段名有时带英文括注（「你的身份（Identity）」），有时直接是英文 key
    （「accounts」）。这里一律折成英文 key，界面上就只剩一个「你的身份」。
    """
    raw = str(name or "").strip()
    if raw in _CN2KEY:
        return _CN2KEY[raw]
    base = raw.split("（")[0].split("(")[0].strip()
    return _CN2KEY.get(base, raw)

# 用户 m00954（图2）/ m01358：输出格式一整段太长，按框架原模板的行结构拆成 12 块。
# 切点只认模板里的这几句固定话术，认不出来就整块不拆——宁可少拆，不能把提示词切坏。
FORMAT_PART_LABELS = {
    "struct": "结构",
    "text": "文本与引用",
    "img": "图片",
    "voice": "语音",
    "emoji": "emoji",
    "poke": "戳一戳",
    "file": "文件",
    "forward": "转发",
    "sticker": "表情包",
    "sticker_plus": "表情包增强",
    "rules": "使用规则",
    "examples": "示例",
    "input": "输入消息解析",
}
# Keep the original twelve native slots; the extension exists only with its request-local tag.
FORMAT_PART_ORDER = tuple(name for name in FORMAT_PART_LABELS if name != "sticker_plus")
FORMAT_PART_PREFIX = "format:"
_FORMAT_TAG_GROUPS = (
    ("text", ("text", "at", "reply")),
    ("img", ("img", "selfie")),
    ("voice", ("record",)),
    ("emoji", ("emoji",)),
    ("poke", ("poke",)),
    ("file", ("file",)),
    ("forward", ("forward",)),
    ("sticker", ("sticker",)),
    ("sticker_plus", ("sticker_plus",)),
)
# 旧 8 块的 media / misc 在 12 块版本里各拆成哪几块；只给布局迁移用。
_FORMAT_LEGACY_SPLIT = {
    "media": ("img", "voice"),
    "misc": ("poke", "file", "forward", "sticker"),
}
_FORMAT_LEGACY_SUFFIXES = ("struct", "text", "media", "emoji", "misc", "rules", "examples", "input")
_FORMAT_INTRO_MARK = "其中可以有多个<msg>"
_FORMAT_MSGID_MARK = "message_id参数"
_FORMAT_EXAMPLE_MARK = "发送单条消息示例"
_FORMAT_INPUT_MARK = "你收到的用户消息部分解释如下"
_FORMAT_EN_MARKS = ("You may output multiple `<msg>` tags", "Do not add `message_id`",
                    "Examples:", "User message annotations:")
_FORMAT_TAG_RE = re.compile(r"^<([a-z][a-z0-9_-]*)(?:[\s>/])", re.IGNORECASE)
_FORMAT_TAG_TO_PART = {tag: part for part, tags in _FORMAT_TAG_GROUPS for tag in tags}
_FORMAT_OPTIONAL_TAGS = frozenset(tag for tag, part in _FORMAT_TAG_TO_PART.items() if part != "text")


def format_part_suffix(key):
    """format:emoji → emoji；不是拆出来的那几块就回空串。"""
    raw = str(key or "").split("#")[0]
    if not raw.startswith(FORMAT_PART_PREFIX):
        return ""
    suffix = raw[len(FORMAT_PART_PREFIX):]
    return suffix if suffix in FORMAT_PART_LABELS or PLUGIN_SUFFIX.fullmatch(suffix) else ""


def _plugin_format_key(key):
    suffix = format_part_suffix(key)
    return FORMAT_PART_PREFIX + suffix if suffix == "sticker_plus" or PLUGIN_SUFFIX.fullmatch(suffix) else ""


def _disabled_format_tags(layout, providers=()):
    """None means the user has not chosen a split native format."""
    refs = [m for m in layout.get("modules", ())
            if m.get("type") == "framework" and str(m.get("key", "")).startswith(FORMAT_PART_PREFIX)]
    if not refs:
        return None
    enabled = {format_part_suffix(m["key"]) for m in refs
               if m.get("enabled") and m["key"].split("#")[0] not in providers}
    return frozenset(tag for tag in _FORMAT_OPTIONAL_TAGS if _FORMAT_TAG_TO_PART[tag] not in enabled)


_FORMAT_XML_TAG_RE = re.compile(r"</?([a-z][a-z0-9_-]*)(?=[\s>/])", re.IGNORECASE)
_FORMAT_EXAMPLE_MSG_RE = re.compile(r"^[ \t]*<msg(?:[ \t]+[^>\n]*)?>.*?</msg>[ \t]*(?=\n|$)",
                                    re.IGNORECASE | re.MULTILINE | re.DOTALL)


def _filter_format_examples(text, unavailable):
    """Filter the host's examples, not the user's custom prompt or input guide."""
    def has_unavailable(value):
        return any(tag.lower() in unavailable for tag in _FORMAT_XML_TAG_RE.findall(value))

    if not has_unavailable(text):
        return text
    kept = []
    for paragraph in re.split(r"\n[ \t]*\n", text):
        if not has_unavailable(paragraph):
            kept.append(paragraph)
            continue
        if _FORMAT_EXAMPLE_MSG_RE.search(paragraph):
            paragraph = _FORMAT_EXAMPLE_MSG_RE.sub(
                lambda match: "" if has_unavailable(match[0]) else match[0], paragraph)
            if not _FORMAT_EXAMPLE_MSG_RE.search(paragraph):
                # The caption and its only message belong to the same example.
                continue
        lines = []
        for line in paragraph.splitlines():
            if not has_unavailable(line):
                lines.append(line)
            elif line.startswith("Never use bare text, nested tags such as "):
                # The English template has all three warnings on this one line.
                lines.append("Never use bare text, nested tags, or unwrapped text.")
        if lines:
            kept.append("\n".join(lines).strip("\n"))
    return "\n\n".join(kept)


def _filter_format_rules(text, disabled):
    """A managed tag can also be advertised as a root tag in the rules."""
    if not disabled:
        return text
    out, skip = [], False
    for line in text.splitlines():
        tag = _FORMAT_TAG_RE.match(line.lstrip())
        if tag:
            skip = tag[1].lower() in disabled
        elif not line.strip():
            skip = False
        if not skip:
            out.append(line)
    # The host adds a heading before the optional root list only.
    head = ROOT_TAG_HEAD.rstrip("\n")
    return "\n".join(line for i, line in enumerate(out)
                     if line != head or (i + 1 < len(out) and out[i + 1].strip()))


def _select_format_parts(parts, disabled, *, live=False):
    parts = dict(parts)
    if not parts or disabled is None:
        return parts
    rules = _filter_format_rules(parts.get("rules", ""), disabled)
    if "rules" in parts:
        parts["rules"] = rules
    unavailable = disabled
    if live:
        # Enabled cards still cannot promise tags the current adapter omitted.
        supported = {tag[1].lower() for key, text in parts.items()
                     if key not in ("struct", "examples", "input")
                     for line in text.splitlines() if (tag := _FORMAT_TAG_RE.match(line.lstrip()))}
        unavailable = disabled | (_FORMAT_OPTIONAL_TAGS - supported)
    if "examples" in parts:
        parts["examples"] = _filter_format_examples(parts["examples"], unavailable)
    return parts


@lru_cache(maxsize=8)
def _format_split_parts(text, allow_missing=False, *, detach_from=frozenset(), registered=False):
    """把输出格式整段切成 12 块，返回 (parts, missing)。

    parts 是 ((后缀, 正文), ...)；切不准就回空元组，missing 说明是哪一块出了问题。
    Each nonblank source line appears once with its original multiplicity.
    Layout order need not match the order of adapter tag registration.
    """
    body = str(text or "").rstrip()
    if not body.strip():
        return (), ("正文为空",)
    lines = body.splitlines()
    marks = (_FORMAT_INTRO_MARK, _FORMAT_MSGID_MARK, _FORMAT_EXAMPLE_MARK, _FORMAT_INPUT_MARK)
    if any(_FORMAT_EN_MARKS[0] in s for s in lines):
        marks = _FORMAT_EN_MARKS
    boundaries = [next((i for i, line in enumerate(lines) if mark in line), -1) for mark in marks]
    if min(boundaries) < 0:
        labels = ("结构说明", "message_id 说明", "发送示例", "输入消息解析")
        return (), tuple(label for i, label in zip(boundaries, labels) if i < 0)
    if not all(a < b for a, b in zip(boundaries, boundaries[1:])):
        return (), ("模板分段顺序无法识别",)
    i_intro, i_msgid, i_example, i_input = boundaries
    groups = {name: [] for name in FORMAT_PART_LABELS}
    groups["struct"] = lines[:i_intro]
    groups["text"].append(lines[i_intro])
    last = "text"
    for line in lines[i_intro + 1:i_msgid]:
        if not line.strip():
            groups[last].append(line)
            continue
        tag = _FORMAT_TAG_RE.match(line.lstrip())
        name = _FORMAT_TAG_TO_PART.get(tag[1].lower()) if tag else None
        # Verified plugin descriptions were already detached from the TagSet.
        # A leftover same-name tag is not owned by the legacy Sticker Plus card.
        if registered and name == "sticker_plus":
            name = "text"
        # Preserve the original grouping unless a known-disabled card would
        # otherwise hide a separate, unrecognised adapter tag with it.
        name = name or ("text" if tag and (last in detach_from or last == "sticker_plus") else last)
        groups[name].append(line)
        last = name
    groups["rules"] = lines[i_msgid:i_example]
    groups["examples"] = lines[i_example:i_input]
    groups["input"] = lines[i_input:]
    parts = []
    missing = []
    for name, lines_in_part in groups.items():
        part = "\n".join(lines_in_part).strip("\n")
        if not part.strip():
            if name in FORMAT_PART_ORDER:
                missing.append(FORMAT_PART_LABELS[name])
            continue
        parts.append((name, part))
    def _nonblank(value):
        return Counter(s for s in value.split("\n") if s.strip())
    if _nonblank("\n\n".join(part for _name, part in parts)) != _nonblank("\n".join(lines)):
        return (), ("切分结果与原文对不上",)
    # Only optional adapter tags may be absent; the structural blocks must be present.
    required = {FORMAT_PART_LABELS[name] for name in ("struct", "text", "rules", "examples", "input")}
    if missing and (not allow_missing or required.intersection(missing)):
        return (), tuple(missing if not allow_missing else (m for m in missing if m in required))
    # 运行时（真实请求 / 预览）允许缺块：平台只支持部分标签时，缺的块本来就不该出现。
    return tuple(parts), ()


def split_format_text(text, allow_missing=False):
    return _format_split_parts(text, allow_missing)[0]


def format_split_report(text):
    """自检入口：返回 (parts, missing)，missing 是给用户看的中文块名。"""
    return _format_split_parts(text)


FORMAT_CHECK_VERSION = 5

# 用户 m13081：新建 / 旧布局拆分时，语音、emoji、转发默认关闭；用户手动开过的不覆盖。
FORMAT_PART_DEFAULT_OFF = frozenset(("voice", "emoji", "forward"))


def format_check_report(text, fingerprint_text=None, *, capabilities_known=True):
    """Check template structure independently of optional adapter tags."""
    body = str(text or "")
    finger = str(fingerprint_text if fingerprint_text is not None else body)
    parts, missing = _format_split_parts(body, allow_missing=True)
    total = len(FORMAT_PART_ORDER) + int("sticker_plus" in dict(parts))
    status = ("invalid" if not parts or missing else "pending" if not capabilities_known
              else "ready" if len(parts) == total else "partial")
    return {
        "version": FORMAT_CHECK_VERSION,
        "fingerprint": hashlib.sha1(finger.encode("utf-8")).hexdigest(),
        "rendered_fingerprint": hashlib.sha1(body.encode("utf-8")).hexdigest(),
        "capabilities_known": bool(capabilities_known),
        "checked_at": time.time(),
        "status": status,
        "ok": None if status == "pending" else status != "invalid",
        "missing": list(missing),
        "parts": len(parts),
        "total": total,
        "chars": len(body),
    }




def format_part_text(text, suffix, allow_missing=False):
    for name, part in split_format_text(text, allow_missing):
        if name == suffix:
            return part
    return ""
def type_label(typ, key=""):
    """模块名 = 模板名。引用型模块的名字由类型（框架段由 key）决定，用户改不动。"""
    if typ == "framework":
        k = seg_key(key)
        suffix = format_part_suffix(k)
        if suffix:
            # 用户 m15486（G50）：输入说明不再挂「输出格式 · 」前缀，直接叫「输入消息解析」。
            if suffix == "input":
                return FORMAT_PART_LABELS[suffix]
            return "输出格式 · " + FORMAT_PART_LABELS.get(suffix, "插件标签")
        if k.startswith(FORMAT_PART_PREFIX):
            return LABELS.get("format", "输出格式")
        return LABELS.get(k, k or "框架原段")
    if typ == "plugin_seg":
        # 用户 m20722：段名照原样写出来，不翻译——用户要能对上那个插件。
        return "插件注入 · " + (str(key or "").strip() or "插件段")
    return TYPE_LABELS.get(str(typ or ""), str(typ or ""))


def tail_order(modules):
    """用户 m02993 图1：实时窗口永远排在系统模板下面、动态段上面，动态段永远在最后。

    这两块标的是「位置」，拖到中间会让页面顺序和真实请求的顺序对不上，
    所以保存和读取时都强制归位，不靠玩家自己摆。
    """
    keep, realtime, sysmem, systime, dyn = [], [], [], [], []
    for m in modules:
        typ = m.get("type")
        if typ == "realtime_marker":
            realtime.append(m)
        elif typ == "system_memory":
            sysmem.append(m)
        elif typ == "system_time":
            systime.append(m)
        elif typ == "system_dynamic":
            # 旧文档里的合并段：normalize 会拆成记忆 / 时间两块；这里兜底归到记忆侧。
            sysmem.append(m)
        elif typ == "dynamic":
            dyn.append(m)
        elif typ == "plugin_memory":
            # 用户 m23028：记忆插件追加的固定说明改由提示词页摆位置（默认跟在工具说明后面），
            # 只要还在系统段里就不强行归位。
            keep.append(m)
        elif typ == "plugin_memory_ctx":
            # 用户 m21698：本轮上下文是动态段，跟动态段同一组，可以互相上下挪。
            dyn.append(m)
        elif typ == "final_hint":
            # 用户 m8xxx：最后一轮提醒只进消息层（框架在最后一步追加），跟随动态段一组。
            dyn.append(m)
        elif typ == "module":
            # 用户 m02800：模块段跟动态段同一组——它拼的也是本轮消息末尾那一段。
            dyn.append(m)
        elif typ == "plugin_seg":
            # 用户 m20722：插件注入段是系统段，默认跟在工具说明后面，位置由提示词页摆。
            keep.append(m)
        else:
            keep.append(m)
    # 用户 m04343 第 3 条：动态段（强化格式遵守）排在系统段上面——它才是最贴近聊天记录的
    # 那一段；记忆段 / 时间段是框架自己往 system 末尾拼的内容，位置在它上面一格。
    return keep + realtime + dyn + sysmem + systime


def normalize_layout(raw, kind):
    if kind not in KINDS or not isinstance(raw, dict):
        raise ValueError("提示词文档或类型不合法")
    if raw.get("version", 1) != 1 or raw.get("mode", "modules") not in ("modules", "text"):
        raise ValueError("不支持的提示词文档版本或模式")
    text, modules = raw.get("text", ""), raw.get("modules", [])
    if not isinstance(text, str) or len(text) > 200000 or not isinstance(modules, list) or len(modules) > 80:
        raise ValueError("提示词最多 80 块，单段文本最多 20 万字符")
    clean, ids = [], set()
    format_keys = set()
    for i, m in enumerate(modules):
        if not isinstance(m, dict) or m.get("type") not in TYPES:
            raise ValueError("模块类型不合法")
        typ = m["type"]
        if ((kind == "decision" and typ == "framework" and not _plugin_format_key(m.get("key")))
                or (kind == "reply" and typ in ("decision_prompt", "decision_format"))):
            raise ValueError("模块不适用于这一类提示词")
        # 用户 m06706：JEV 页没有框架原段、不发原生工具、也不吐文本，这几类块一律不收。
        if kind == "jev" and typ in ("framework", "tools", "decision_prompt", "decision_format"):
            raise ValueError("模块不适用于这一类提示词")
        # v17：决策页与回复页都可带只读工具说明；JEV 没有工具，仍拒绝。
        if typ == "tools_advice" and kind not in ("reply", "decision"):
            raise ValueError("模块不适用于这一类提示词")
        if typ == "decision_format" and kind == "decision":
            # 用户 m04343 第 4 条：输出规则不再是「只读引用」，而是决策插件自带的一份默认模板
            # 正文——旧文档读进来直接换成文本块，正文没存过就补上默认那份。
            from .decision_phase import DEFAULT_DECISION_FORMAT
            typ = "text"
            if not str(m.get("content") or "").strip():
                m = dict(m, content=DEFAULT_DECISION_FORMAT)
        if typ == "dynamic_marker":
            # 旧文档里的动态尾段占位：动态段现在是真模板，读到就丢（用户 m02993）。
            continue
        mid = m.get("id", "module-%d" % i)
        if not isinstance(mid, str) or not mid or len(mid) > 100 or mid in ids:
            raise ValueError("模块 id 为空、过长或重复")
        ids.add(mid)
        raw_key, body = m.get("key", ""), m.get("content", "")
        if not isinstance(raw_key, str) or not isinstance(body, str) or len(body) > 200000:
            raise ValueError("引用键与正文必须是文本")
        if not isinstance(m.get("enabled", True), bool):
            raise ValueError("模块启停值必须是布尔值")
        if typ == "system_dynamic":
            # 旧文档里的合并段：拆成记忆段 + 时间段，id 各加后缀，启停沿用旧值。
            enabled = m.get("enabled", True)
            for suffix, new_typ in (("-mem", "system_memory"), ("-time", "system_time")):
                new_id = mid + suffix
                n = 2
                while new_id in ids:
                    new_id = mid + suffix + "-" + str(n)
                    n += 1
                ids.add(new_id)
                clean.append(module(new_id, new_typ, TYPE_LABELS[new_typ], "", "", enabled))
            continue
        # 只有自写文本存正文；引用型只记「引用到哪」，所以保存不可能覆盖默认模板（用户图2）。
        key = raw_key[:120] if typ in ("framework", "persona", "custom", "module", "plugin_seg") else ""
        reference = _plugin_format_key(key) if typ == "framework" else ""
        if reference:
            if reference in format_keys:
                continue
            key = reference
            format_keys.add(key)
        body = body if typ in BODY_TYPES else ""
        if typ in ("module", "plugin_seg", "framework") and key in RETIRED_SYSTEM_MODULES:
            continue
        if kind == "decision" and typ == "text" and (mid == "decision-format" or m["type"] == "decision_format"):
            # Upgrade only the exact stock output slot; preserve copied or edited custom text.
            from .decision_phase import DEFAULT_DECISION_FORMAT, PREVIOUS_DECISION_FORMAT
            if body == PREVIOUS_DECISION_FORMAT:
                body = DEFAULT_DECISION_FORMAT
        if kind == "decision" and typ == "text" and mid.startswith("decision-skel-"):
            from .decision_phase import migrate_decision_rule_module
            body = migrate_decision_rule_module(mid, body)
        elif kind == "jev" and typ == "text" and mid.startswith("jev-skel-"):
            from .jev_phase import migrate_jev_rule_module
            body = migrate_jev_rule_module(mid, body)
        if typ == "dynamic":
            if kind == "decision":
                from .decision_phase import (PRE_R106_FORMAT_HARD, LEGACY_DECISION_FORMAT_HARD,
                                             PREVIOUS_DECISION_FORMAT_HARD,
                                             PREVIOUS_DECISION_FORMAT_HARD_WITH_EXAMPLE)
                if body in (LEGACY_DECISION_FORMAT_HARD, PREVIOUS_DECISION_FORMAT_HARD,
                            PREVIOUS_DECISION_FORMAT_HARD_WITH_EXAMPLE):
                    body = PRE_R106_FORMAT_HARD
            # The settings editor can save this exact stock text without its final newline.
            elif kind == "reply" and body in (LEGACY_REPLY_FORMAT_HARD,
                                              LEGACY_REPLY_FORMAT_HARD.removesuffix("\n")):
                body = DYNAMIC_TEMPLATE_DEFAULT
        if typ in READONLY_TYPES:
            key, body = "", ""
        # 名字跟着模板走（用户图1/图3）；只有自写文本的名字是玩家自己起的，保留下来
        # （用户 m02159 图2 拆出来的「什么时候接 / 什么时候别接 / 节奏与分寸」就靠这个）。
        raw_label = str(m.get("label") or "").strip()
        label = raw_label[:120] if (typ in ("text", "dynamic", "module") and raw_label) else type_label(typ, key)
        enabled = m.get("enabled", not (kind == "decision" and reference))
        # v4.84（用户 m09179 第 2 条）：以前决策 / JEV 页的人格段没选文件就强制停用，
        # 界面上表现成「一打勾就被取消」。现在允许单纯打勾——没选文件时这一段是空的，
        # 等于什么都没注入（v4.89 用户 m14715 第 1 条：旧 decision_persona 已删除）。
        # 用户 m23037：插件注入段记着注入位置（system / user），存盘再读回来不能丢。
        loc = ""
        if typ == "plugin_seg":
            loc = "user" if str(m.get("location") or "").strip().lower() == "user" else "system"
        # 用户 m13440：自写文本被切成默认模板时，正文与标题留一份备份；只接受合法的
        # 字符串正文，空值、超长或结构不对就丢掉，旧文档没有这个字段也不补。
        backup = None
        raw_backup = m.get("text_backup")
        if isinstance(raw_backup, dict):
            bcontent = raw_backup.get("content")
            if isinstance(bcontent, str) and 0 < len(bcontent) <= 200000:
                backup = {"label": str(raw_backup.get("label") or "")[:120], "content": bcontent}
        row = module(mid, typ, label, key, body, enabled, loc, backup)
        if kind in ("reply", "decision") and typ == "module" and key == PRESET_LIST_MODULE:
            excluded = excluded_preset_ids(m.get("excluded_presets"))
            if excluded:
                row["excluded_presets"] = excluded
        clean.append(row)
    # R54（G2）：把旧稿拆开的 tools / tools_advice 合并回单个 tools 卡。
    # 新稿不再生成 tools_advice；这里只读旧稿并迁移，保证历史 JSON 永远能读：
    #   * 同时有 tools 与 tools_advice：保留 tools，移除 tools_advice，enabled 取或；
    #   * 只有 tools_advice：就地转成 tools（保留位置与 enabled）。
    # 读 / 存走同一条归一化，因此新保存稿永远不会再出现 tools_advice。
    if kind in ("reply", "decision"):
        advice_rows = [row for row in clean if row["type"] == "tools_advice"]
        if advice_rows:
            tool_rows = [row for row in clean
                         if row["type"] == "tools"
                         or (row["type"] == "framework" and seg_key(row.get("key")) == "tools")]
            if tool_rows:
                tool_rows[0]["enabled"] = bool(tool_rows[0].get("enabled", True)
                                                or any(row.get("enabled", True) for row in advice_rows))
                dropped = {id(row) for row in advice_rows}
                clean = [row for row in clean if id(row) not in dropped]
            else:
                first = advice_rows[0]
                first["type"] = "tools"
                first["label"] = TYPE_LABELS["tools"]
                first["key"] = ""
                first["content"] = ""
                first["enabled"] = bool(any(row.get("enabled", True) for row in advice_rows))
                dropped = {id(row) for row in advice_rows[1:]}
                clean = [row for row in clean if id(row) not in dropped]
    # 用户 m25796：保存 / 读取时不再按类型强制归位——记忆段、时间段、插件段的位置由提示词页
    # 自己决定，一保存就复原等于白挪。默认顺序仍由 default_layout 给。
    out = {"version": 1, "mode": raw.get("mode", "modules"), "text": text, "modules": clean}
    managed_ids = _managed_additions({"modules": clean, "managed_additions": raw.get("managed_additions")}, kind)
    if managed_ids:
        out["managed_additions"] = sorted(managed_ids)
    # An upgraded layout may intentionally omit the card after deletion or conversion.
    if kind == "reply" and (raw.get("sticker_plus_managed") is True or any(
            m["type"] == "framework" and format_part_suffix(m["key"]) == "sticker_plus" for m in clean)):
        out["sticker_plus_managed"] = True
    if kind in ("reply", "decision"):
        managed = raw.get("plugin_formats_managed")
        keys = {_plugin_format_key(k) for k in managed if isinstance(k, str)} if isinstance(managed, list) else set()
        keys.update(_plugin_format_key(m["key"]) for m in clean if m["type"] == "framework")
        keys.discard("")
        if kind == "reply":
            keys.discard("format:sticker_plus")  # Reply keeps its existing migration flag and backups.
        if keys:
            out["plugin_formats_managed"] = sorted(keys)
    if len(json.dumps(out, ensure_ascii=False)) > 500000:
        raise ValueError("提示词文档总长超过 50 万字符")
    return out


class PromptLayouts:
    @classmethod
    def install_generation(cls, data_dir):
        """旧版即使没存布局也有会话登记。只给首次安装写一次标记，旧目录不回填。"""
        folder = Path(data_dir)
        path = folder / "prompt_origin.json"
        try:
            if path.exists():
                value = cls._load(path, {}).get("generation")
                if type(value) is int and value >= 0:
                    return value
                raise ValueError("安装代次无效")
            if (folder / "sessions_seen.json").exists() or (folder / "prompt_layouts.json").exists():
                return 0
            if any(folder.glob("prompt_*.json")):
                return 0
            cls._write(path, {"generation": PROMPT_GENERATION})
            return PROMPT_GENERATION
        except (OSError, ValueError):
            logger.warning("[multi-decision] 无法确认提示词首装状态，保留旧版默认行为：%s", path, exc_info=True)
            return 0

    def __init__(self, plugin, data_dir, *, generation=None):
        self._generation = self.install_generation(data_dir) if generation is None else generation
        self.plugin = plugin
        self.path = Path(data_dir) / "prompt_layouts.json"
        self.source_path = Path(data_dir) / "prompt_sources.json"
        self._data = self._load(self.path, {"version": 1, "layouts": {}})
        self._sources = self._load(self.source_path, {})
        self._snapshot_checked = set()
        self._applied = {}
        # 用户 m09699：插件注入段的判据 / 发现 / 建卡 / 取正文 / 收集原始对象都搬进
        # state/plugin_seg_cards.py，这里只留一个引用；布局装配的分支仍在下面。
        self.plugin_seg_cards = PluginSegCards(self)
        # 同一个 request 反复套动态段（重试链路）时要先还原上一次，别叠成两遍。
        self._applied_user = {}
        # 用户 m10789：装配用的原段一律「此刻现造」，这一格放本次现取的结果（按 sid）。
        self._live = {}
        self._format_tags_by_sid = {}
        self._format_observed = {}
        self._visible_format_slots = {}
        self._format_checks_by_sid = {}
        # 用户 m23323：人格正文在这一轮装配前 await 预取的那一份（同步装配时兜底用）。
        self._personas_pre = {}
        self._official = self._load(Path(__file__).with_name("kira_default_templates.json"), {})
        # 用户 m23323：默认提示词本地存一份，装配只读这一份，不再「请求时才现取」。
        # 框架以后换了默认词，用设置页工具栏的「同步框架默认」重新抓一次写回这里；
        # 玩家自己改过的正文存在 prompt_layouts.json，跟这份默认互不影响。
        self.defaults_path = Path(data_dir) / "prompt_defaults.json"
        self._defaults = self._load(self.defaults_path,
                                   {"version": 1, "captured_at": 0, "order": [], "segments": {}, "meta": {}})
        self.tpl_path = Path(data_dir) / "prompt_templates.json"
        self._tpl = self._load(self.tpl_path, {"version": 1, "items": []})
        # 用户 m02159 图3：「工具说明」段里的勾选单独存一份，勾了才注入、才允许模型调用。
        self.tools_path = Path(data_dir) / "prompt_tools.json"
        self._tools = self._load(self.tools_path, {"version": 1, "names": []})
        # 用户 m11792：子代理清单的勾选单独存一份（按预设 ID 记排除），不动用户的布局文件。
        self.subagents_path = Path(data_dir) / "prompt_subagents.json"
        self._subagents = self._load(self.subagents_path, {"version": 1, "excluded": []})
        # 用户 m2618 第 3 条：标签清单落一份盘——插件一重载 _TAG_FILL 就是空的，
        # 预览会退回那句「由框架自动填写」，看着像没做。
        self.tag_fill_path = Path(data_dir) / "prompt_tag_fill.json"
        self._tag_fill = self._load(self.tag_fill_path, {"version": 1, "message_types": "", "root_tags": ""})
        # 用户 m08971：框架输出格式模板换版后要能自己发现切不动，状态单独落一份盘。
        self.format_check_path = Path(data_dir) / "prompt_format_check.json"
        self._format_check = self._load(self.format_check_path, {"version": 1})
        for _name in _TAG_TOKENS:
            _value = self._tag_fill.get(_name)
            if isinstance(_value, str) and _value.strip():
                _TAG_FILL[_name] = _value
        _sticker = self._tag_fill.get("sticker_list")
        if isinstance(_sticker, str) and _sticker.strip():
            _TAG_FILL["sticker_list"] = _sticker
        else:
            # 旧版落盘文件没有 sticker_list，就从 message_types 里补一份。
            _TAG_FILL["sticker_list"] = _sticker_list_from_prompt(
                _TAG_FILL.get("message_types") or "")

    @staticmethod
    def _load(path, default):
        if not path.is_file():
            return copy.deepcopy(default)
        try:
            got = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(got, dict):
                raise ValueError("根节点不是对象")
            return got
        except Exception:
            logger.exception("[multi-decision] 提示词数据读取失败，不以空数据覆盖：%s", path)
            raise

    @staticmethod
    def _write(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                tmp.unlink()

    # ---------- 自定义模板库（用户图5：任意模板以卡片展示，两边都能引用） ----------

    def templates(self):
        out = []
        for it in list((self._tpl or {}).get("items") or []):
            if not isinstance(it, dict):
                continue
            tid, name = str(it.get("id") or ""), str(it.get("name") or "")
            if not tid or not name:
                continue
            out.append({"id": tid, "name": name, "content": str(it.get("content") or ""),
                        "kind": str(it.get("kind") or "any"),
                        "at": float(it.get("at") or 0), "ut": float(it.get("ut") or 0)})
        out.sort(key=lambda x: (-x["ut"], x["name"]))
        return out

    def template_text(self, tid):
        want = str(tid or "")
        if not want:
            return ""
        return next((t["content"] for t in self.templates() if t["id"] == want), "")

    def save_template(self, name, content, tid=""):
        name, content = str(name or "").strip(), str(content or "")
        if not name:
            raise ValueError("模板名称必填")
        if len(name) > 60:
            raise ValueError("模板名称最多 60 字")
        if len(content) > 200000:
            raise ValueError("模板正文最多 20 万字符")
        now = time.time()
        items = [dict(t) for t in ((self._tpl or {}).get("items") or []) if isinstance(t, dict)]
        want = str(tid or "").strip()
        hit = next((t for t in items if str(t.get("id") or "") == want), None) if want else None
        if hit is None:
            want = "ct-%d-%s" % (int(now * 1000), os.urandom(3).hex())
            items.insert(0, {"id": want, "name": name, "content": content, "kind": "any", "at": now, "ut": now})
        else:
            hit.update({"name": name, "content": content, "ut": now})
        new = {"version": 1, "items": items}
        self._write(self.tpl_path, new)
        self._tpl = new
        return {"id": want, "name": name, "content": content}

    def delete_template(self, tid):
        want = str(tid or "")
        items = [dict(t) for t in ((self._tpl or {}).get("items") or [])
                 if isinstance(t, dict) and str(t.get("id") or "") != want]
        new = {"version": 1, "items": items}
        self._write(self.tpl_path, new)
        self._tpl = new
        return True

    # ---------- 提示词页工具勾选：决策链一份、回复链一份（用户 m11103） ----------

    def _tool_doc_own(self, scope):
        """该作用域自己保存的工具文档；没有保存过返回 None。

        旧文件只有顶层字段，它们就是群聊全局（"*"）；新作用域单独放在 scopes 下，
        缺字段时沿布局同一继承链回退（单私聊→pm:*→*，群聊→*）。
        """
        if scope == "*":
            return self._tools if isinstance(self._tools, dict) else None
        scopes = (self._tools or {}).get("scopes")
        if isinstance(scopes, dict):
            got = scopes.get(scope)
            if isinstance(got, dict):
                return got
        return None

    def _tool_field(self, scope, key):
        """沿作用域继承链取一个工具字段（list）；都没有返回 None。"""
        for at in (scope,) + self._scope_chain(scope):
            doc = self._tool_doc_own(at)
            if doc is not None and isinstance(doc.get(key), list):
                return [str(x) for x in doc.get(key) if str(x).strip()]
        return None

    def _tool_owner(self, scope, key):
        """实际持有这个字段的作用域（写回自动补勾/锁定状态时用它，别给每个会话复制覆盖）。"""
        for at in (scope,) + self._scope_chain(scope):
            doc = self._tool_doc_own(at)
            if doc is not None and isinstance(doc.get(key), list):
                return at
        return None

    @staticmethod
    def _reply_root_scope(scope):
        """新回复勾选第一次落盘写哪：私聊写私聊全局，群聊写群聊全局。"""
        return "pm:*" if str(scope).startswith("dm:") or scope == "pm:*" else "*"

    def selected_tools(self, sid=""):
        """决策链勾选的工具；该作用域没存过就沿继承链上找，全没有才是 None。"""
        return self._tool_field(self._scope(sid), "names")

    def reply_selected_tools(self, sid=""):
        """回复链勾选的工具；该作用域与继承链都没存过就是 None（仍挂框架全量）。"""
        return self._tool_field(self._scope(sid), "reply_names")

    def reply_known_tools(self, sid=""):
        """回复链见过的工具名（自动补新工具、判断用户主动取消都靠它），按作用域继承。"""
        return self._tool_field(self._scope(sid), "reply_known")

    def reply_locked_tools(self, sid=""):
        """上次页面渲染时仍被子代理锁住的工具名；缺字段返回 None（老文件按未记录处理）。"""
        return self._tool_field(self._scope(sid), "reply_locked")

    @staticmethod
    def _clean_tool_names(names, cap):
        clean = []
        for x in (names or []):
            name = str(x).strip()[:80]
            if name and name not in clean:
                clean.append(name)
        return clean[:cap]

    def _write_selection(self, path, new, *, migrating=False):
        """Do not migrate on reads. Keep the exact old bytes before the first structure write."""
        try:
            if migrating and path.is_file():
                # 保留既有备份命名，旧测试/旧工具按 .before-split-*.bak 查找。
                backup = path.with_name(path.name + ".before-split-" + str(time.time_ns()) + ".bak")
                with backup.open("xb") as out:
                    out.write(path.read_bytes())
            self._write(path, new)
        except OSError:
            logger.warning("[multi-decision] 勾选保存失败，保留原文件：%s", path, exc_info=True)
            raise

    def _save_tool_fields(self, scope, updates, *, migrating=False):
        """只改给定作用域的字段；旧顶层字段继续当群聊全局，别的 scopes 原样保留。"""
        old = self._tools if isinstance(self._tools, dict) else {}
        new = copy.deepcopy(old)
        try:
            migrating = migrating or int(old.get("version") or 1) < 5
        except (TypeError, ValueError):
            migrating = True
        if scope == "*":
            new.update(updates)
        else:
            scopes = new.get("scopes")
            if not isinstance(scopes, dict):
                scopes = {}
                migrating = True
            target = scopes.get(scope)
            target = dict(target) if isinstance(target, dict) else {}
            target.update(updates)
            scopes[scope] = target
            new["scopes"] = scopes
        new["version"] = max(5, int(new.get("version") or 1))
        self._write_selection(self.tools_path, new, migrating=migrating)
        self._tools = new

    def _save_reply_locked(self, locked, sid=""):
        """只更新锁定记录，保留名单和见过表；写回该作用域名单实际所在的那一层。"""
        scope = self._scope(sid)
        target = self._tool_owner(scope, "reply_names") or self._reply_root_scope(scope)
        self._save_tool_fields(target, {"reply_locked": sorted(set(locked))})

    def subagent_excluded(self, kind):
        """An explicit empty list is a choice, not a reason to fall back to the legacy list."""
        if kind not in ("reply", "decision"):
            raise ValueError("请选择决策或回复页")
        raw = self._subagents.get(kind, self._subagents.get("excluded", []))
        return list(dict.fromkeys(x for x in (raw or ()) if isinstance(x, str) and x))

    def set_subagent_excluded(self, kind, ids):
        if kind not in ("reply", "decision"):
            raise ValueError("子代理清单已分开，请刷新页面后再保存")
        if not isinstance(ids, list) or not all(isinstance(x, str) for x in ids):
            raise ValueError("无效的子代理名单")
        clean = list(dict.fromkeys(x for x in ids if x))
        new = dict(self._subagents)
        for side in ("decision", "reply"):
            new[side] = self.subagent_excluded(side)
        new.pop("excluded", None)
        new.update(version=2)
        new[kind] = clean
        self._write_selection(self.subagents_path, new, migrating="excluded" in self._subagents)
        self._subagents = new
        return clean

    def _native_off_updates(self, scope, sid, kind, native_off):
        """旧文件只有 decision_native_off，回复页沿用它的值。

        改任一侧原生开关前，若继承链里还没有独立 reply_native_off，就先把当前生效的
        回复开关快照进同一层；否则覆盖 decision_native_off 会把回复页的旧值一起带走。
        """
        updates = {}
        if native_off is None:
            return updates, False
        had_reply = self._tool_field(scope, "reply_native_off") is not None
        if not had_reply:
            updates["reply_native_off"] = list(self.native_off("reply", sid))
        updates[kind + "_native_off"] = self._clean_tool_names(
            [n for n in native_off if n in NATIVE_TOOL_NAMES], 8)
        return updates, not had_reply

    def set_tools(self, names, native_off=None, *, sid=""):
        """保存决策链勾选（只写当前提示词作用域："" 群聊全局 / pm:* 私聊全局 / 单会话）。"""
        scope = self._scope(sid)
        clean = self._clean_tool_names(names, 50)
        updates = {"names": clean}
        off_updates, snapshot_reply = self._native_off_updates(scope, sid, "decision", native_off)
        updates.update(off_updates)
        self._save_tool_fields(scope, updates, migrating=snapshot_reply)
        return clean

    def set_reply_tools(self, names, *, available=(), native_off=None, sid=""):
        """保存回复链勾选；known 记全见过的名字，取消过的不再被当成新工具自动加回。"""
        scope = self._scope(sid)
        clean = self._clean_tool_names(names, 80)
        known = self._clean_tool_names(
            list(self.reply_known_tools(scope) or []) + list(self.reply_selected_tools(scope) or []) + clean
            + self._clean_tool_names(available, 80), 80)
        updates = {"reply_names": clean, "reply_known": known}
        off_updates, snapshot_reply = self._native_off_updates(scope, sid, "reply", native_off)
        updates.update(off_updates)
        self._save_tool_fields(scope, updates, migrating=snapshot_reply)
        return clean

    def reply_tools_for(self, available=None, *, remember=True, sid=""):
        """回复链真正要挂的工具名；None＝还没初始化（保持框架全量，不过滤）。

        用户 m11533 定的口径：回复链新工具自动勾上，决策链要手动勾。
        新冒出来的名字补进「当前名单实际所在的那层」（群聊全局 / 私聊全局 / 单会话覆盖），
        不给每个会话复制一份覆盖。
        """
        scope = self._scope(sid)
        got = self.reply_selected_tools(scope)
        avail = self._clean_tool_names(available, 80)
        if got is None:
            if not avail:
                return None
            return self.set_reply_tools(avail, sid=self._reply_root_scope(scope)) if remember else avail
        if not avail:
            return got
        known = self.reply_known_tools(scope)
        if not known:
            # 没有 known（v2 老文件）或 known 是空表：当时勾着的都算见过；
            # 空表＝用户主动全取消，也按「都见过」处理，别把刚取消的全加回来。
            known = list(got) if got else list(avail)
        fresh = [n for n in avail if n not in known]
        if not fresh:
            return got
        merged = self._clean_tool_names(list(got) + fresh, 80)
        known = self._clean_tool_names(list(known) + fresh, 80)
        if not remember:
            return merged
        target = self._tool_owner(scope, "reply_names") or self._reply_root_scope(scope)
        self._save_tool_fields(target, {"reply_names": merged, "reply_known": known})
        logger.info("[multi-decision] 回复工具清单自动补上 %d 个新工具：%s",
                    len(fresh), ",".join(fresh))
        return merged

    def reply_tools_after_unlock(self, available=None, now_locked=(), host_locked=(), *,
                                 remember=False, persist_new=False, sid=""):
        """回复链勾选，外加一次性的“解锁即自动勾上”。

        名字上一次还被锁住、这一次不再锁，就补进勾选（用户之后手动取消不会被反复加回）；
        重新勾上子代理时把锁定状态记下来，下一轮请求会把工具从主模型移除。
        persist_new 只为真实请求路径打开：把自动补勾的新工具写回名单，页面预览保持只读。
        名单/锁定状态按提示词作用域（群聊全局、私聊全局、单会话覆盖）各自读写。
        """
        scope = self._scope(sid)
        avail = self._clean_tool_names(available, 80)
        before_picked = self.reply_selected_tools(scope)
        before_known = self.reply_known_tools(scope)
        picked = self.reply_tools_for(avail, remember=False, sid=scope)
        now = set(now_locked or ())
        prev = self.reply_locked_tools(scope)
        if prev is None:
            # 老文件没有这份记录：按宿主当前排除表还原上一次的锁定状态，
            # 只在内存里用，首次打开页面不落盘（保持“没勾过就是空”的旧行为）。
            prev = [n for n in avail if n in set(host_locked or ())]
        prev_set = set(prev)
        unlocked = [n for n in avail if n in prev_set and n not in now]
        merged = picked
        if unlocked and picked is not None:
            merged = self._clean_tool_names(list(picked) + unlocked, 80)
        if remember:
            target = self._tool_owner(scope, "reply_names") or self._reply_root_scope(scope)
            changed_selection = (persist_new and merged is not None
                                 and before_picked is not None
                                 and list(merged) != list(before_picked))
            if changed_selection or prev_set != now:
                if merged is not None:
                    known = self._clean_tool_names(
                        list(before_known or ()) + list(picked or ()) + avail + unlocked, 80)
                    self._save_tool_fields(target, {"reply_names": merged, "reply_known": known,
                                                    "reply_locked": sorted(now)})
                    fresh = [n for n in avail
                             if before_picked is not None
                             and (before_known is None or n not in before_known)]
                    if fresh:
                        logger.info("[multi-decision] 回复工具清单自动补上 %d 个新工具：%s",
                                    len(fresh), ",".join(fresh))
                    if unlocked:
                        logger.info("[multi-decision] 子代理解锁后回复工具自动补上：%s",
                                    ",".join(unlocked))
                else:
                    self._save_tool_fields(target, {"reply_locked": sorted(now)})
        return merged

    @staticmethod
    def _ensure_persona(kind, doc):
        """用户 m28586 第 1 条：回复页的「角色扮演」整块被弄丢过（保存后人格段凭空消失）。

        这里在读的时候兜底：只要有模块编排、却一块 persona 都没有，就按默认位置补一块空白人格段
        ——决策页排第一（人设先定调子），回复页紧跟在「角色设定」后面。补出来的这一块跟默认的
        一样只读：正文永远取人设文件，界面上改不动。
        """
        if not isinstance(doc, dict) or doc.get("mode") != "modules":
            return doc
        mods = doc.get("modules")
        if not isinstance(mods, list):
            return doc
        def has_persona(m):
            if not isinstance(m, dict):
                return False
            if str(m.get("type") or "") == "persona":
                return True
            # 旧布局的 persona 可能是文本覆盖，或框架原段里的 persona。
            if str(m.get("id") or "") == "reply-persona-text":
                return True
            return (str(m.get("type") or "") == "framework"
                    and seg_key(m.get("key")) == "persona")

        if any(has_persona(m) for m in mods):
            return doc
        insert_at = 0
        if kind == "reply":
            for i, m in enumerate(mods):
                if isinstance(m, dict) and str(m.get("type") or "") == "framework":
                    insert_at = i + 1
                    break
        used = {str(m.get("id") or "") for m in mods if isinstance(m, dict)}
        # 用户 m06706：JEV 页跟决策页一样，人设排第一块。
        prefix = ("reply-persona" if kind == "reply"
                  else ("jev-persona" if kind == "jev" else "decision-persona"))
        mid = prefix
        if mid in used:
            mid = mid + "-restored"
            n = 2
            while mid in used:
                mid = "%s-restored%d" % (prefix, n)
                n += 1
        out = dict(doc)
        new_mods = list(mods)
        # 用户 m16925：补出来的空人格段同样默认停用（回复页例外：空人格会回落到框架原文）。
        new_mods.insert(insert_at, module(mid, "persona", TYPE_LABELS["persona"], "", "", kind == "reply"))
        # 用户 m25796：补人格段只插这一块，不再整份重排（重排会抹掉用户自己挪过的位置）。
        out["modules"] = new_mods
        return out

    @staticmethod
    def _ensure_decision_format(kind, doc):
        """用户 m36396：老布局里没有「强化格式遵守」这一块，读的时候补上，默认开着。

        只补决策页（回复页本来就有），也只补一块；补出来的位置由 tail_order 决定
        ——紧挨聊天记录，在系统动态段前面，跟回复页一个位置。
        """
        if kind != "decision" or not isinstance(doc, dict) or doc.get("mode") != "modules":
            return doc
        mods = doc.get("modules")
        if not isinstance(mods, list):
            return doc
        if any(str(m.get("type") or "") == "dynamic" for m in mods if isinstance(m, dict)):
            return doc
        used = {str(m.get("id") or "") for m in mods if isinstance(m, dict)}
        mid = "decision-format-hard"
        n = 2
        while mid in used:
            mid = "decision-format-hard-%d" % n
            n += 1
        from .decision_phase import DECISION_FORMAT_HARD
        out = dict(doc)
        # 用户 m25796：补出来的「强化格式遵守」插在系统段（记忆 / 时间）前面，不再整份重排——
        # 重排会把用户自己挪过的记忆段 / 时间段 / 插件段位置一起抹掉。
        new_mods = list(mods)
        at = len(new_mods)
        for i, m in enumerate(new_mods):
            if isinstance(m, dict) and str(m.get("type") or "") in ("system_memory", "system_time", "system_dynamic"):
                at = i
                break
        new_mods.insert(at, module(mid, "dynamic", DYNAMIC_TEMPLATE_NAME, "", DECISION_FORMAT_HARD))
        out["modules"] = new_mods
        return out

    @staticmethod
    def _ensure_decision_role(kind, doc):
        """2026-11-08（J）：最上面那块「角色设定」老布局里没有，读的时候补上。

        跟 persona 一样是兜底：存过布局的会话（包括按群单独存过的那一份）也能看到
        「我不是 bot，我只负责判断」这一句。正文可以改，改完 id 不变就不再补。
        决策页与 JEV 页各有一块，正文不一样（JEV 只给概率、不写回复内容）。
        """
        if kind not in ("decision", "jev") or not isinstance(doc, dict) or doc.get("mode") != "modules":
            return doc
        mods = doc.get("modules")
        if not isinstance(mods, list):
            return doc
        for m in mods:
            if not isinstance(m, dict):
                continue
            if str(m.get("label") or "").strip() == "角色设定":
                return doc
        if kind == "jev":
            from .jev_phase import JEV_ROLE as role_text
            base = "jev-role"
        else:
            from .decision_phase import DECISION_ROLE as role_text
            base = "decision-role"
        used = {str(m.get("id") or "") for m in mods if isinstance(m, dict)}
        mid, n = base, 2
        while mid in used:
            mid = "%s-%d" % (base, n)
            n += 1
        out = dict(doc)
        out["modules"] = [module(mid, "text", "角色设定", "", role_text)] + list(mods)
        return out

    def _ensure_memory_segment(self, kind, doc):
        """用户 m09215：记忆段只给默认记忆插件用，插件关着就别留这一格。

        框架每轮都会造一个 name="memory" 的段，正文只有一行「## 核心记忆」标题；
        往里写东西的只有内置的默认记忆插件（kira_plugin_simple_memory）。插件关着时
        这一段既没内容又占着位置，页面上还留一张空卡，所以跟着开关一起进出。
        """
        if not isinstance(doc, dict) or doc.get("mode") != "modules":
            return doc
        mods = doc.get("modules")
        if not isinstance(mods, list):
            return doc
        on = self._memory_plugin_on()
        has = any(str(m.get("type") or "") == "system_memory" for m in mods if isinstance(m, dict))
        if not on:
            if not has:
                return doc
            out = dict(doc)
            out["modules"] = [m for m in mods
                              if str((m or {}).get("type") or "") != "system_memory"]
            return out
        if has:
            return doc
        # 插件又开回来了：补回这一格，位置照默认稿——排在时间段前面。
        out = dict(doc)
        used = {str(m.get("id") or "") for m in mods if isinstance(m, dict)}
        mid, n = "sysmem-tail", 2
        while mid in used:
            mid = "%s-%d" % ("sysmem-tail", n)
            n += 1
        block = module(mid, "system_memory", TYPE_LABELS["system_memory"], "", "",
                       kind not in ("decision", "jev"))
        new_mods = list(mods)
        at = len(new_mods)
        for i, m in enumerate(new_mods):
            if str((m or {}).get("type") or "") == "system_time":
                at = i
                break
        new_mods.insert(at, block)
        out["modules"] = new_mods
        return out

    @staticmethod
    def _memory_seg_empty(p):
        """这一段是不是只剩框架那行标题（默认记忆插件没往里写东西）。"""
        try:
            body = str(getattr(p, "content", "") or "")
        except Exception:
            return False
        if len([ln for ln in body.splitlines() if ln.strip()]) <= 1:
            return True
        # 用户 m11094 第 3 条：content 是模板（带 {{ }} 占位符）时行数会骗人，
        # 真正发出去的是 to_string() 渲染后的正文，按它再判一次。
        try:
            to_string = getattr(p, "to_string", None)
            text = to_string() if callable(to_string) else ""
        except Exception:
            return False
        return len([ln for ln in str(text or "").splitlines() if ln.strip()]) <= 1

    def _drop_empty_memory_user(self, request, memory_on):
        """默认记忆插件关着时，把挪进本轮消息里的空记忆段摘掉。

        用户 m12096 图1：memory_prompt_position=latest_user 时，本插件自己的
        decision/engine.py 的 _relocate_dynamic_tail 会把记忆段从 system_prompt
        搬到 request.user_prompt，system_prompt 里根本没有它，上面那个丢弃循环
        管不到，于是空标题跟着请求发了出去。
        幂等：摘过一次以后这里就找不到同名段了，重试链路不会越摘越少。
        """
        if memory_on:
            return 0
        ups = getattr(request, "user_prompt", None)
        if not isinstance(ups, list) or not ups:
            return 0
        kept = [p for p in ups
                if not (str(getattr(p, "name", "") or "") == "memory"
                        and self._memory_seg_empty(p))]
        if len(kept) == len(ups):
            return 0
        request.user_prompt = kept
        return len(ups) - len(kept)

    @staticmethod
    def _drop_jev_dynamic(kind, doc):
        """用户 m06935 图4：JEV 页默认不再留动态段，读旧布局时把这一块摘掉。

        只认默认稿那一个 id（jev-dynamic）；用户自己另建或改名的动态段原样保留。
        和 _ensure_format_parts 一样是读时迁移，不改盘上的 JSON。
        """
        if kind != "jev" or not isinstance(doc, dict) or doc.get("mode") != "modules":
            return doc
        mods = doc.get("modules")
        if not isinstance(mods, list):
            return doc
        kept = [m for m in mods
                if not (isinstance(m, dict) and str(m.get("id") or "") == "jev-dynamic")]
        if len(kept) == len(mods):
            return doc
        out = dict(doc)
        out["modules"] = kept
        return out

    def _prepared(self, kind, doc, sid="", *, sample=False, format_template=None):
        """读布局时统一兜底：缺人格补人格、缺格式强化补格式强化、缺角色设定补角色设定。"""
        return self._relabel(self._ensure_final_hint(kind, self._ensure_modules(kind, self._ensure_plugin_seg_cards(
            kind, self._ensure_memory_segment(
                kind, self._ensure_plugin_segments(
                    kind, self._ensure_decision_role(
                        kind, self._ensure_decision_format(kind, self._ensure_persona(
                            kind, self._ensure_format_parts(kind, self._drop_jev_dynamic(kind, doc), sid,
                                                            sample=sample, format_template=format_template))))))))))

    def _ensure_final_hint(self, kind, doc):
        """用户 m8xxx：老布局没有「最后一轮提醒」就自动补一块，位置在动态段后面、记忆段前面。"""
        if kind not in ("reply", "decision") or not isinstance(doc, dict) or doc.get("mode") != "modules":
            return doc
        mods = doc.get("modules")
        if not isinstance(mods, list):
            return doc
        if any(str((m or {}).get("type") or "") == "final_hint" for m in mods if isinstance(m, dict)):
            return doc
        rest = list(mods)
        at = len(rest)
        for i, m in enumerate(rest):
            if str((m or {}).get("type") or "") in ("dynamic", "module", "realtime_marker"):
                at = i + 1
        out = dict(doc)
        mid = "reply-final-hint" if kind == "reply" else "decision-final-hint"
        out["modules"] = (rest[:at]
                          + [module(mid, "final_hint", TYPE_LABELS["final_hint"], "",
                                    FINAL_HINT_DEFAULT, enabled=(kind == "reply"))]
                          + rest[at:])
        return out

    def _ensure_plugin_segments(self, kind, doc):
        """用户 m21698：默认记忆插件开着时，把它追加的两段并进布局。

        固定说明（「使用 memory_add …」那一大段）跟在工具说明后面，只读、位置可以挪；
        本轮上下文（每轮都变的 {"persona_id"…}）放进动态段，只读、可以上下挪。
        插件关掉时这两段从布局里摘掉，页面上不留空卡。
        """
        if kind != "reply" or not isinstance(doc, dict) or doc.get("mode") != "modules":
            return doc
        mods = doc.get("modules")
        if not isinstance(mods, list):
            return doc
        on = self._memory_plugin_on()
        has_static = any(str(m.get("type") or "") == "plugin_memory" for m in mods if isinstance(m, dict))
        has_ctx = any(str(m.get("type") or "") == "plugin_memory_ctx" for m in mods if isinstance(m, dict))
        if not on:
            if not (has_static or has_ctx):
                return doc
            out = dict(doc)
            out["modules"] = [m for m in mods
                              if str((m or {}).get("type") or "") not in ("plugin_memory", "plugin_memory_ctx")]
            return out
        if has_static and has_ctx:
            return doc
        out = dict(doc)
        used = {str(m.get("id") or "") for m in mods if isinstance(m, dict)}
        new_mods = list(mods)
        for typ, base_id, done in (("plugin_memory", "plugin-memory", has_static),
                                   ("plugin_memory_ctx", "plugin-memory-ctx", has_ctx)):
            if done:
                continue
            mid, n = base_id, 2
            while mid in used:
                mid = "%s-%d" % (base_id, n)
                n += 1
            used.add(mid)
            new_mods.append(module(mid, typ, TYPE_LABELS[typ], "", ""))
        # 用户 m23028：新补的这两块默认落在「工具说明」后面（固定说明）与动态段末尾（本轮上下文），
        # 之后由提示词页自己摆。
        if not has_static:
            added = [m for m in new_mods if str(m.get("type") or "") == "plugin_memory"]
            if added:
                rest = [m for m in new_mods if str(m.get("type") or "") != "plugin_memory"]
                at = len(rest)
                for i, m in enumerate(rest):
                    if str(m.get("type") or "") == "tools":
                        at = i + 1
                new_mods = rest[:at] + added + rest[at:]
        # 用户 m25796：本轮上下文补在动态段末尾（系统段前面），不再靠整份重排归位。
        if not has_ctx:
            added = [m for m in new_mods if str(m.get("type") or "") == "plugin_memory_ctx"]
            if added:
                rest = [m for m in new_mods if str(m.get("type") or "") != "plugin_memory_ctx"]
                at = len(rest)
                for i, m in enumerate(rest):
                    if str(m.get("type") or "") in ("system_memory", "system_time", "system_dynamic"):
                        at = i
                        break
                new_mods = rest[:at] + added + rest[at:]
        # 用户 m25796：补插件段只插这两块，不再整份重排。
        out["modules"] = new_mods
        return out

    def _ensure_plugin_seg_cards(self, kind, doc):
        """用户 m20722：别的插件注入过的段，各补一张只读卡（实现在 state/plugin_seg_cards.py）。"""
        return self.plugin_seg_cards.ensure_cards(kind, doc)

    def _ensure_modules(self, kind, doc):
        """用户 m02800：注册了模块就自动在布局里补一块，老布局不用手动加。

        位置跟动态段一样贴在本轮消息末尾（动态段后面、记忆段前面）。
        模块没注册就不补；已经有的块保留，渲染成空（关掉「启用」即可不注入）。
        """
        if not isinstance(doc, dict) or doc.get("mode") != "modules":
            return doc
        mods = doc.get("modules")
        if not isinstance(mods, list):
            return doc
        reg = getattr(self.plugin, "prompt_modules", None)
        if reg is None:
            return doc
        try:
            wanted = [n for n in reg.blocks() if n and reg.supports(n, kind)]
            # 用户 m24483：JEV 输出只允许一个 JSON，摘要任务不能进 JEV 布局。
            wanted = [n for n in wanted if not (n == "summary_task" and kind not in ("decision", "reply"))]
            systems = {n for n in reg.names() if reg.location(n) == "system"}
        except Exception:
            logger.exception("[multi-decision] 取提示词模块清单失败，布局按原样")
            return doc
        if systems:
            mods = self._prepare_system_modules(kind, mods, reg, wanted, systems)
            if mods != doc["modules"]:
                doc = dict(doc, modules=mods)
        wanted = [n for n in wanted if n not in systems]
        if not wanted:
            return doc
        have = {str(m.get("key") or "") for m in mods
                if isinstance(m, dict) and str(m.get("type") or "") == "module"}
        missing = [n for n in wanted if n not in have]
        if not missing:
            return doc
        out = dict(doc)
        used = {str(m.get("id") or "") for m in mods if isinstance(m, dict)}
        added = []
        for name in missing:
            mid, n = "module-" + name, 2
            while mid in used:
                mid = "module-%s-%d" % (name, n)
                n += 1
            used.add(mid)
            added.append(module(mid, "module", reg.label(name) or TYPE_LABELS["module"], name))
        rest = list(mods)
        at = len(rest)
        for i, m in enumerate(rest):
            typ = (m or {}).get("type")
            if typ == "dynamic" or (typ == "module" and (m or {}).get("location") != "system"):
                at = i + 1
        out["modules"] = rest[:at] + added + rest[at:]
        return out

    @staticmethod
    def _prepare_system_modules(kind, modules, reg, wanted, systems):
        """Expose registered system blocks in the editor, without saving a migrated layout."""
        explicit = {m["key"] for m in modules if m.get("type") == "module" and m.get("key") in systems}
        seen, clean, moved = set(), [], []
        boundary = next((i for i, m in enumerate(modules) if m.get("type") == "realtime_marker"), len(modules))
        used = {m["id"] for m in modules}
        for i, m in enumerate(modules):
            key, typ = m.get("key"), m.get("type")
            if typ in ("module", "plugin_seg", "framework") and key in RETIRED_SYSTEM_MODULES:
                continue
            native_ref = typ == "framework" and key == PRESET_LIST_MODULE
            if key not in systems or (typ not in ("module", "plugin_seg") and not native_ref):
                clean.append(m)
                continue
            # 用户 m9770：决策页没有这份清单的内容，但这一块是用户布局里的条目，保留并在下面归位，不擅自删。
            unsupported = (not reg.supports(key, kind)) and key != PRESET_LIST_MODULE
            if ((typ != "module" and (key in explicit or m.get("location") == "user"))
                    or key in seen or unsupported):
                continue
            seen.add(key)
            block = module(m["id"], "module", reg.label(key), key,
                           enabled=m["enabled"], location="system")
            if key == PRESET_LIST_MODULE and m.get("excluded_presets"):
                block["excluded_presets"] = m["excluded_presets"]
            (clean if i < boundary else moved).append(block)
        for key in wanted:
            if key not in systems or key in seen:
                continue
            mid, n = "module-" + key, 2
            while mid in used:
                mid = "module-%s-%d" % (key, n)
                n += 1
            used.add(mid)
            moved.append(module(mid, "module", reg.label(key), key, location="system"))
        at = next((i for i, m in enumerate(clean) if m.get("type") == "realtime_marker"), len(clean))
        if at == len(clean):
            at = next((i for i, m in enumerate(clean) if m.get("type") in ("dynamic", "plugin_memory_ctx", "final_hint")
                       or (m.get("type") == "module" and m.get("location") != "system")), at)
        # 用户 m9770：子代理清单固定在工具清单下面——新补的和旧布局里已有的都归位。
        new_catalog = next((m for m in moved if m["key"] == PRESET_LIST_MODULE), None)
        if new_catalog is not None:
            tools = next((i for i, m in enumerate(clean[:at]) if m["type"] == "tools"), None)
            if tools is not None:
                clean.insert(tools + 1, new_catalog)
                moved.remove(new_catalog)
                at += 1
        return clean[:at] + moved + clean[at:]

    def _relabel(self, doc):
        """用户 m01209 图1：模块名一直跟着所选模板名走，不让名字和内容对不上。"""
        names = {t["id"]: t["name"] for t in self.templates()}
        for m in doc.get("modules", []):
            typ, key = m.get("type"), str(m.get("key") or "")
            if typ == "custom":
                # 自定义模板：名字就是模板名；模板被删了才退回原名字。
                m["label"] = str(names.get(key) or m.get("label") or TYPE_LABELS["custom"])[:120]
            elif typ in ("text", "dynamic") and str(m.get("label") or "").strip():
                label = str(m.get("label")).strip()
                m["label"] = LEGACY_LABELS.get(label, label)[:120]
            elif typ == "module":
                # 用户 m02800：模块名跟着注册表走，模块注销了才退回「模块」。
                reg = getattr(self.plugin, "prompt_modules", None)
                label = ""
                if reg is not None:
                    try:
                        label = reg.label(key)
                    except Exception:
                        label = ""
                m["label"] = (label or TYPE_LABELS["module"])[:120]
            else:
                m["label"] = type_label(typ, key)[:120]
        return doc

    def revision(self):
        raw = json.dumps(self._data, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    @staticmethod
    def _scope(sid):
        """提示词作用域键。

        群聊全局固定 "*"（"" / "*" / "gm:*" 都归到这里）；私聊全局是独立的
        "pm:*"（旧写法 "dm:*" 也归一到这里）；私聊单会话沿用现网的 "dm:<id>"，
        前端若传 "pm:<id>" 也在这里归一到 dm:<id>。
        注意：只改提示词作用域键，不动运行时 sid——/overrides、窗口、prompt_sources
        仍然用 dm:<id>，两边不会分裂。
        """
        text = normalize_sid(str(sid or "").strip())
        if not text or text in ("*", "gm:*"):
            return "*"
        if text in ("pm:*", "dm:*"):
            return "pm:*"
        if text.startswith("pm:"):
            return "dm:" + text[3:]
        return text

    @staticmethod
    def _runtime_sid(sid):
        """把提示词层的 pm:<id> 翻回运行时/缓存用的 dm:<id>；其它写法原样返回。"""
        text = str(sid or "").strip()
        norm = normalize_sid(text)
        if norm.startswith("pm:") and norm != "pm:*":
            return "dm:" + norm[3:]
        return text

    @staticmethod
    def _scope_kind(scope):
        if scope == "*":
            return "group_global"
        if scope == "pm:*":
            return "private_global"
        if str(scope).startswith("dm:"):
            return "private"
        if str(scope).startswith("gm:"):
            return "group"
        return "other"

    @staticmethod
    def _scope_chain(scope):
        """读布局的继承链（不含自己）：单私聊 dm:<id> → pm:* → *；群聊/群全局 → *。"""
        if scope == "*":
            return ()
        if scope == "pm:*":
            return ("*",)
        if str(scope).startswith("dm:"):
            return ("pm:*", "*")
        return ("*",)

    def _resolve_layout(self, kind, scope):
        """返回 (存盘稿或 None, 来源, 持有它的作用域)。

        来源：saved = 本作用域自己存过；inherited = 从继承链上拿到；default = 内置默认稿。
        单私聊的继承链是 dm:<id> → pm:* → *；群聊单会话仍是 gm:<id> → *；
        私聊全局 pm:* → *（没单独保存过就继续沿用群聊全局，提示词先不改）。
        """
        scopes = self._data.get("layouts", {})
        if isinstance(scopes, dict):
            own = scopes.get(scope)
            if isinstance(own, dict) and own.get(kind) is not None:
                return own.get(kind), "saved", scope
            for key in self._scope_chain(scope):
                group = scopes.get(key)
                if isinstance(group, dict) and group.get(kind) is not None:
                    return group.get(kind), "inherited", key
        return None, "default", ""

    def _private_context_sid(self):
        """私聊全局（pm:*）预览时挑一个私聊会话当样本上下文；没有就用 dm: 样例。"""
        try:
            states = getattr(getattr(self.plugin, "window", None), "_states", None) or {}
            private = []
            for key, st in list(states.items()):
                if normalize_sid(str(key)).startswith("dm:"):
                    private.append((len(getattr(st, "messages", None) or []), str(key)))
            if private:
                return normalize_sid(max(private)[1])
        except Exception:
            logger.debug("[multi-decision] 选私聊预览会话失败", exc_info=True)
        try:
            sources = self._sources or {}
            cands = [k for k in sources if normalize_sid(str(k)).startswith("dm:")]
            if cands:
                return normalize_sid(max(cands, key=lambda k: (sources.get(k) or {}).get("at") or 0))
        except Exception:
            logger.debug("[multi-decision] 选私聊预览来源失败", exc_info=True)
        return "dm:sample"

    def preview_context_sid(self, sid=""):
        """接口层拿到的 sid → 只用于预览/会话线索的运行时 sid（不改变作用域键）。"""
        text = str(sid or "").strip()
        if not text:
            try:
                return str(self.plugin._decision_pick_sid() or "")
            except Exception:
                return ""
        scope = self._scope(text)
        if scope == "*":
            try:
                return str(self.plugin._decision_pick_sid() or "")
            except Exception:
                return ""
        if scope == "pm:*":
            return self._private_context_sid()
        return self._runtime_sid(text)

    def _scope_report(self, kind, sid=""):
        """给页面显示「当前这份到底存哪、继承谁」的元数据；不改既有 inherited 布尔语义。"""
        scope = self._scope(sid)
        stored, layer, owner = self._resolve_layout(kind, scope)
        return {
            "scope": scope,
            "scope_kind": self._scope_kind(scope),
            "saved": layer == "saved",
            "layout_source": layer,
            "inherited_from": owner if layer == "inherited" else "",
            "effective_owner": owner,
        }

    def _config(self, key, default=""):
        return self.plugin._decision_get(key, default)

    @staticmethod
    def _text(p):
        if isinstance(p, dict):
            return str(p.get("text", p.get("content", "")) or "")
        fn = getattr(p, "to_string", None)
        try:
            return str(fn() if callable(fn) else getattr(p, "content", "") or "")
        except Exception:
            if str(getattr(p, "name", "") or "") != "format":
                raise
            kw = getattr(p, "kwargs", None)
            if not isinstance(kw, dict):
                return str(getattr(p, "content", "") or "")
            filled = {"message_types": _TAG_FILL.get("message_types") or _TAG_FILL_NOTE,
                      "root_tags": _TAG_FILL.get("root_tags") or ""}
            added = {k: v for k, v in filled.items() if k not in kw}
            kw.update(added)
            try:
                return str(fn())
            finally:
                for k in added:
                    kw.pop(k, None)

    @staticmethod
    def _format_needs_tags(raw):
        return bool(re.search(r"\{\{\s*(?:message_types|root_tags)\s*\}\}", str(raw or "")))

    @staticmethod
    def _prompt_tag_values(prompt):
        kwargs = getattr(prompt, "kwargs", None)
        if not isinstance(kwargs, dict) or not isinstance(kwargs.get("message_types"), str):
            return None
        mt = kwargs["message_types"]
        return {"message_types": mt, "root_tags": str(kwargs.get("root_tags") or ""),
                "sticker_list": _sticker_list_from_prompt(mt)}

    def _remember_scoped_tags(self, sid, tags):
        sid = str(sid or "").strip()
        if not sid:
            return
        scoped = self._format_tags_by_sid
        scoped.pop(sid, None)
        scoped[sid] = getattr(tags, "native", tags)
        if len(scoped) > 64:
            scoped.pop(next(iter(scoped)))

    def remember_tag_set(self, tag_set, sid=""):
        """Remember only the actual tags reported by the request hook for this scope."""
        registered = ()
        # 宿主在所有请求钩子结束后合并注册表。用同类型的新集合预演，绝不改原件。
        if hasattr(tag_set, "get_all") and hasattr(tag_set, "get_all_root"):
            try:
                from core.tag import tag_registry
                merged = type(tag_set)()
                merged.register(*tag_set.get_all(), *tag_set.get_all_root())
                registered = (*tag_registry.get_all(), *tag_registry.get_all_root())
                merged.register(*registered)
                tag_set = merged
            except (ImportError, AttributeError, TypeError):
                logger.debug("[multi-decision] 无法预合并注册表，使用当轮标签", exc_info=True)
        try:
            tags = tag_values(getattr(self.plugin, "ctx", None), tag_set, registered)
        except Exception:
            logger.debug("Unable to read registered output tags", exc_info=True)
            return None
        if tags is None:
            return None
        tags["sticker_list"] = _sticker_list_from_tag_set(tag_set)
        native = getattr(tags, "native", tags)
        native["sticker_list"] = tags["sticker_list"]
        self._remember_scoped_tags(sid, native)
        # Never replay request-local plugin text across adapters, even for the same group.
        from .request_tool_catalog import raw_scope
        scope = raw_scope(sid)
        if scope:
            self._format_observed.pop(scope, None)
            observed = tuple(f for f in getattr(tags, "formats", ()) if f.dynamic and f.instance_id
                             and f.key != "format:sticker_plus")
            if observed:
                self._format_observed[scope] = observed
                if len(self._format_observed) > 64:
                    self._format_observed.pop(next(iter(self._format_observed)))
        # Keep only native values in the legacy fallback cache.
        if any(_TAG_FILL.get(k) != v for k, v in native.items()):
            _TAG_FILL.update(native)
            try:
                self._write(self.tag_fill_path, {"version": 1, **native})
            except Exception:
                logger.debug("[multi-decision] 标签清单落盘失败（已吞掉）", exc_info=True)
        return tags

    @staticmethod
    def _fill_tag_values(body, preview=True, *, tags=None):
        """Fill only the supplied tags; unresolved instructions are display-only."""
        text = str(body or "")
        values = _TAG_FILL if tags is None else tags
        # 键在、值是空串，等于「还不知道」——照样显示那句说明，别把整段弄成空白。
        known = tags is None or bool(str(values.get("message_types") or "").strip())
        for name in ("message_types", "root_tags", "sticker_list"):
            value = str(values.get(name) or "")
            if not value.strip() and preview:
                if name == "message_types" and not (known and tags is not None):
                    value = _TAG_FILL_NOTE
                elif name == "root_tags":
                    value = _tag_token(name)
            text = re.sub(r"\{\{\s*" + name + r"\s*\}\}", lambda _m, v=value: v, text)
        return text.replace(_TAG_FILL_NOTE, str(values["message_types"])) if values.get("message_types") else text

    def _editor_format_row(self, sid):
        return next((row for row in self._base_rows(sid, sample=True)
                     if seg_key(row["name"]) == "format"), {})

    def _editor_format_check(self, sid):
        row = self._editor_format_row(sid)
        if row.get("template") and not row.get("default_origin"):
            return self._format_check_state(sid)
        return {"status": "unavailable", "reference": row.get("default_origin", "")}

    @staticmethod
    def _native_templates(sid, source):
        # Captures may contain a fully expanded emoji/sticker dictionary. The saved
        # layout is per group, but an expanded format belongs to one adapter only.
        group = normalize_sid(sid)
        return [r for r in source.get("native", ()) if seg_key(r.get("name")) != "format"
                or r.get("format_scope", group) == sid]

    def _editor_template(self, sid, row):
        """新取的模板优先于旧请求；仅无宿主来源时才使用同会话原模板作对照。"""
        if row.get("template") and not row.get("default_origin"):
            return row["template"]
        native = self._native_templates(sid, self._sources.get(normalize_sid(sid), {}))
        template = next((r.get("template") for r in native if r.get("name") == "format"), "")
        return template or row.get("template") or row.get("text") or ""

    def _cached_preview_tags(self, sid):
        """Do not revive a removed plugin when a fresh adapter projection is unavailable."""
        tags = getattr(self, "_format_tags_by_sid", {}).get(str(sid or "").strip())
        if not tags or "<sticker_plus>" not in tags.get("message_types", ""):
            return tags
        from .request_tool_catalog import sticker_plus_plugin
        try:
            if sticker_plus_plugin(getattr(self.plugin, "ctx", None)) is not None:
                return tags
        except Exception:
            logger.debug("Unable to verify cached Sticker Plus availability", exc_info=True)
        return dict(tags, message_types=_filter_format_rules(tags["message_types"], {"sticker_plus"}))

    def _format_preview_text(self, sid, fallback, *, tag_values=None):
        row = self._editor_format_row(sid)
        if row.get("format_scope", sid) != sid:
            # A synchronous preview may be looking at another adapter's last live row.
            fallback, row = "", {}
        if "format_known" in row:
            return row.get("native_format", row["text"])
        raw = self._editor_template(sid, row) or fallback
        values = tag_values if tag_values is not None else self._cached_preview_tags(sid)
        return self._fill_tag_values(raw, preview=values is None, tags=getattr(values, "native", values) or {})

    def _format_preview_part(self, sid, key, fallback, *, disabled=None, live=False, tag_values=None):
        """A valid partial template never borrows an unavailable tag from a fallback."""
        suffix = format_part_suffix(key)
        if not suffix:
            return fallback
        whole = self._format_preview_text(sid, self._defaults_text("format"), tag_values=tag_values)
        return (self._selected_format(whole, disabled, live=live) or {}).get(suffix, "")

    def _render_format_prompt(self, prompt, tags):
        """在副本上按宿主语义渲染，不把补值写进原 Prompt 或别的请求。"""
        raw = str(getattr(prompt, "content", "") or "")
        if tags is None:
            return self._fill_tag_values(raw, tags={})
        if getattr(prompt, "render_template", False) and callable(getattr(prompt, "to_string", None)):
            local = copy.copy(prompt)
            local.kwargs = dict(getattr(prompt, "kwargs", {}) or {}, **tags)
            local.end = ""
            try:
                return local.to_string()
            except Exception:
                # 额外未绑定变量不能让本轮清单退回引擎的静态示例。只处理宿主原模板，
                # 不扫描注入后的字典、用户文本或其他插件段。
                def bound(match):
                    return str(local.kwargs.get(match[1], ""))
                return re.sub(r"\{\{\s*(\w+)\s*\}\}", bound, raw)
        return self._fill_tag_values(raw, preview=False, tags=tags)

    @staticmethod
    def _selected_format(body, disabled, *, live, formats=None, layout=None):
        detach = frozenset(_FORMAT_TAG_TO_PART[tag] for tag in (disabled or ()))
        parts, _ = _format_split_parts(body, allow_missing=True, detach_from=detach, registered=formats is not None)
        if not parts:
            return None
        selected = _select_format_parts(parts, disabled, live=live)
        selected.update((format_part_suffix(f.key), f.body) for f in (formats or ()))
        if formats and layout:
            enabled = [format_part_suffix(m["key"]) for m in layout["modules"]
                       if m["enabled"] and m["type"] == "framework"]
            roots = {format_part_suffix(f.key) for f in formats if f.parent == "root"}
            first = next((suffix for suffix in enabled if suffix in roots), None)
            if first and ("rules" not in enabled or ROOT_TAG_HEAD not in selected.get("rules", "")):
                selected[first] = ROOT_TAG_HEAD + selected[first]
        return selected

    def _format_request_parts(self, original, tags=None, *, disabled=None, layout=None):
        """Return only current, recognisable native parts; never borrow whole format."""
        for p in original.get("format", ()):
            raw = str(getattr(p, "content", "") or "")
            if not raw.strip():
                continue
            values = tags if tags is not None else self._prompt_tag_values(p)
            if values is None and self._format_needs_tags(raw):
                return None
            native = getattr(values, "native", values)
            return self._selected_format(self._render_format_prompt(p, native or {}), disabled, live=True,
                                         formats=getattr(values, "formats", None), layout=layout)
        return {}

    def _format_request_part(self, original, key, tags=None):
        return (self._format_request_parts(original, tags) or {}).get(format_part_suffix(key), "")

    def _ensure_format_parts(self, kind, doc, sid="", *, sample=False, format_template=None):
        """只迁移布局，不以某个适配器此刻是否有图、语音等决定用户有哪些开关。"""
        if not isinstance(doc, dict) or doc.get("mode") != "modules":
            return doc
        mods = doc.get("modules")
        if not isinstance(mods, list):
            return doc
        if kind != "reply":
            return doc
        used = {str(m.get("id") or "") for m in mods if isinstance(m, dict)}

        def _suffix(m):
            """格式段后缀（新旧名单都认），不是格式段的块返回空串。"""
            if not isinstance(m, dict) or str(m.get("type") or "") != "framework":
                return ""
            raw = str(m.get("key") or "").split("#")[0]
            if not raw.startswith(FORMAT_PART_PREFIX):
                return ""
            suffix = raw[len(FORMAT_PART_PREFIX):]
            if suffix in FORMAT_PART_LABELS or suffix in _FORMAT_LEGACY_SUFFIXES:
                return suffix
            return ""

        def _block_id(old_id, old_suffix, new_suffix):
            """旧 id 换后缀；撞上了照既有写法加 -2、-3……"""
            raw = str(old_id or "format")
            tail = "-" + old_suffix
            base = raw[:-len(tail)] if old_suffix and raw.endswith(tail) else raw
            mid = base + "-" + new_suffix
            if mid in used:
                n = 2
                while "%s-%d" % (mid, n) in used:
                    n += 1
                mid = "%s-%d" % (mid, n)
            used.add(mid)
            return mid

        def _relabeled(old, suffix, keep_key=False):
            item = dict(old)
            if not keep_key:
                item["key"] = FORMAT_PART_PREFIX + suffix
            item["label"] = type_label("framework", item["key"])
            return item

        # c) 12 个规范后缀齐了（顺序随用户拖）就不再动，保证幂等；缺块也不补。
        canonical = set()
        for m in mods:
            suffix = _suffix(m)
            if suffix in FORMAT_PART_LABELS:
                canonical.add(suffix)
        if all(suffix in canonical for suffix in FORMAT_PART_ORDER):
            return doc

        # b) 旧 8 块连成的一段：media / misc 原位展开，其余 1:1 保留。
        runs, run = [], []
        for i, m in enumerate(mods):
            if _suffix(m):
                run.append(i)
            elif run:
                runs.append(run)
                run = []
        if run:
            runs.append(run)
        expansions = {}
        for idxs in runs:
            legacy = [_suffix(mods[i]) for i in idxs]
            if not any(suffix in _FORMAT_LEGACY_SPLIT for suffix in legacy):
                continue
            for i, suffix in zip(idxs, legacy):
                old = mods[i]
                if suffix in _FORMAT_LEGACY_SPLIT:
                    blocks = []
                    for new_suffix in _FORMAT_LEGACY_SPLIT[suffix]:
                        item = _relabeled(old, new_suffix)
                        item["id"] = _block_id(old.get("id"), suffix, new_suffix)
                        if new_suffix in FORMAT_PART_DEFAULT_OFF:
                            item["enabled"] = False
                        blocks.append(item)
                    expansions[i] = blocks
                else:
                    # 1:1 保留的块 key / id 不动，只重算名字（_relabel 也会再算一次）。
                    kept = _relabeled(old, suffix, keep_key=True)
                    if suffix in FORMAT_PART_DEFAULT_OFF:
                        kept["enabled"] = False
                    expansions[i] = [kept]
        if expansions:
            out = []
            for i, m in enumerate(mods):
                out.extend(expansions.get(i, [m]))
            out_doc = dict(doc)
            out_doc["modules"] = out
            return out_doc

        # a) 唯一那块 key="format" 的框架块原位换 12 块；已经有拆出来的块时不再
        # 展开，避免同一段输出格式出现两份（用户删掉的块也不补回）。
        at = next((i for i, m in enumerate(mods)
                   if isinstance(m, dict) and str(m.get("type") or "") == "framework"
                   and str(m.get("key") or "") == "format"), -1)
        if at < 0 or canonical:
            return doc
        # 从本次请求传入的模板优先；独立读布局时才参考同会话和本地模板。
        # 真正不含宿主结构的老整段仍保留，不把自写内容当作标签清单。
        if format_template is None:
            group = normalize_sid(sid)
            row = self._editor_format_row(group) if sample else next((
                r for r in self._live.get(group, {}).get("rows", ()) if seg_key(r["name"]) == "format"), {})
            format_template = self._editor_template(sid, row) or self._defaults_text("format")
        whole = str(format_template or "")
        parts = split_format_text(whole, allow_missing=True)
        if not parts and not any(mark in whole for mark in (_FORMAT_INTRO_MARK, _FORMAT_EN_MARKS[0],
                                                             _FORMAT_EXAMPLE_MARK, _FORMAT_EN_MARKS[2])):
            return doc
        base = mods[at]
        blocks = []
        for suffix in FORMAT_PART_ORDER:
            item = _relabeled(base, suffix)
            item["content"] = ""
            item["id"] = _block_id(base.get("id"), "", suffix)
            if suffix in FORMAT_PART_DEFAULT_OFF:
                item["enabled"] = False
            blocks.append(item)
        out = []
        for i, m in enumerate(mods):
            if i == at:
                out.extend(blocks)
            else:
                out.append(m)
        out_doc = dict(doc)
        out_doc["modules"] = out
        return out_doc

    def _with_sticker_plus(self, doc):
        """Upgrade only native split layouts, without restoring deleted or converted cards."""
        if doc.get("mode") != "modules" or doc.get("sticker_plus_managed"):
            return doc
        mods = doc.get("modules", ())
        slots = {format_part_suffix(m["key"]): i for i, m in enumerate(mods)
                 if m["type"] == "framework" and format_part_suffix(m["key"])}
        if "sticker_plus" in slots:
            return dict(doc, sticker_plus_managed=True)
        if not slots or len(mods) >= 80:
            return doc
        # An old custom template may already own the descriptor or the whole tag list.
        for m in mods:
            if m["type"] not in ("text", "custom"):
                continue
            body = self.template_text(m["key"]) if m["type"] == "custom" else m["content"]
            if re.search(r"^[ \t]*<sticker_plus[\s>/]", body, re.I | re.M) or (
                    m["type"] == "custom" and re.search(r"\{\{\s*message_types\s*\}\}", body)):
                return doc
        after = slots.get("sticker")
        if after is None:
            after = max((i for name, i in slots.items() if name in _FORMAT_TAG_TO_PART.values()), default=-1)
        if after < 0:
            return doc
        key = "format:sticker_plus"
        used = {m["id"] for m in mods}
        mid = "reply-format-sticker_plus"
        n = 2
        while mid in used:
            mid = "reply-format-sticker_plus-%d" % n
            n += 1
        card = module(mid, "framework", type_label("framework", key), key)
        return dict(doc, modules=[*mods[:after + 1], card, *mods[after + 1:]], sticker_plus_managed=True)

    def _with_plugin_formats(self, doc, formats, *, kind="reply"):
        """Merge newly seen references without undoing order, deletion or custom edits."""
        if doc.get("mode") != "modules" or not formats:
            return doc
        by_key = {f.key: f for f in formats if kind == "decision" or f.key != "format:sticker_plus"}
        if not by_key:
            return doc
        mods = list(doc["modules"])
        managed = set(doc.get("plugin_formats_managed", ()))
        used = {m["id"] for m in mods}
        written = []
        for i, m in enumerate(mods):
            if m["type"] == "framework":
                key = _plugin_format_key(m["key"])
                if key in by_key:
                    managed.add(key)
                    mods[i] = dict(m, label=by_key[key].card_label)
            elif m["type"] in ("text", "custom"):
                text = self.template_text(m["key"]) if m["type"] == "custom" else m["content"]
                written.append((m["type"], text))
        for key, item in by_key.items():
            if key in managed or len(mods) >= 80:
                continue
            token = "message_types" if item.parent == "msg" else "root_tags"
            if any(item.body in text or (typ == "custom" and re.search(r"\{\{\s*" + token + r"\s*\}\}", text))
                   for typ, text in written):
                continue
            slots = [(i, format_part_suffix(m["key"])) for i, m in enumerate(mods)
                     if m["type"] == "framework" and format_part_suffix(m["key"])]
            if kind == "decision":
                # Keep the decision JSON protocol intact, after the optional plugin descriptions.
                at = next((i for i, m in enumerate(mods) if m["id"] == "decision-format"
                           or m["type"] == "realtime_marker"), len(mods))
            elif slots:
                anchors = {"rules"} if item.parent == "root" else set(_FORMAT_TAG_TO_PART.values())
                at = 1 + max((i for i, name in slots if name in anchors or name.startswith("plugin:" + item.parent + ":")),
                             default=slots[-1][0])
            else:
                return doc
            mid = base = kind + "-" + key.replace(":", "-")
            n = 2
            while mid in used:
                mid = f"{base}-{n}"
                n += 1
            used.add(mid)
            managed.add(key)
            mods.insert(at, module(mid, "framework", item.card_label, key, enabled=kind == "reply"))
        return dict(doc, modules=mods, plugin_formats_managed=sorted(managed))

    def _format_check_state(self, sid=""):
        """Expose a result for this preview scope, never a cached warning from another one."""
        sid = normalize_sid(sid)
        raw = getattr(self, "_format_checks_by_sid", {}).get(sid)
        if raw is None:
            last = self._format_check if isinstance(self._format_check, dict) else {}
            raw = last if last.get("sid", "") == sid else {}
        if raw.get("version") != FORMAT_CHECK_VERSION:
            raw = {}
        status = str(raw.get("status") or "")
        return {
            "status": status,
            "checked": status in ("ready", "partial", "invalid"),
            "ok": raw.get("ok"),
            "warn": status == "invalid",
            "missing": list(raw.get("missing") or []),
            "parts": int(raw.get("parts") or 0),
            "total": raw.get("total", len(FORMAT_PART_ORDER)),
            "checked_at": float(raw.get("checked_at") or 0),
            "trigger": str(raw.get("trigger") or ""),
            "chars": int(raw.get("chars") or 0),
        }

    def _check_format_template(self, text, trigger="request", fingerprint_text=None, *,
                               sid="", capabilities_known=True):
        """Recheck when either the template or the resolved adapter tag list changes."""
        sid = normalize_sid(sid)
        body = str(text or "")
        finger = str(fingerprint_text if fingerprint_text is not None else body)
        if not finger.strip():
            return self._format_check_state(sid)
        try:
            scoped = getattr(self, "_format_checks_by_sid", None)
            if scoped is None:
                self._format_checks_by_sid = scoped = {}
            old = scoped.get(sid) or self._format_check or {}
            fingerprint = hashlib.sha1(finger.encode("utf-8")).hexdigest()
            rendered = hashlib.sha1(body.encode("utf-8")).hexdigest()
            if (old.get("sid", "") == sid and old.get("version") == FORMAT_CHECK_VERSION
                    and old.get("fingerprint") == fingerprint and old.get("rendered_fingerprint") == rendered
                    and old.get("capabilities_known") == capabilities_known):
                return self._format_check_state(sid)
            state = format_check_report(body, finger, capabilities_known=capabilities_known)
            state.update(sid=sid, trigger=str(trigger or ""))
            scoped.pop(sid, None)
            scoped[sid] = state
            if len(scoped) > 64:
                scoped.pop(next(iter(scoped)))
            self._format_check = state
            try:
                self._write(self.format_check_path, state)
            except Exception:
                logger.exception("[multi-decision] 输出格式自检结果落盘失败，本进程先记着")
            changed = any(old.get(k) != state[k] for k in ("version", "fingerprint", "status", "missing"))
            if changed and state["status"] == "invalid":
                logger.warning("[multi-decision] 框架输出格式模板无法安全切分：%s",
                               "、".join(state["missing"]) or "未知原因")
            elif changed and state["ok"] is True:
                logger.info("[multi-decision] 框架输出格式模板自检通过：%s 块（%s）", state["parts"], trigger)
        except Exception:
            logger.exception("[multi-decision] 输出格式模板自检失败")
        return self._format_check_state(sid)

    def capture_native(self, request, sid, tag_set=None):
        """Keep the original template and bind the actual hook tags to this request."""
        scope = getattr(request, "_mdp_format_scope", "") or sid
        request._mdp_format_scope = scope
        sid = normalize_sid(sid)
        prompts = getattr(request, "system_prompt", None)
        if not sid or not isinstance(prompts, (list, tuple)):
            return
        rows = []
        for p in prompts:
            content = getattr(p, "content", "")
            if isinstance(content, str):
                rows.append({"name": str(getattr(p, "name", "") or ""), "template": content,
                             "end": getattr(p, "end", ""),
                             "render_template": bool(getattr(p, "render_template", False))})
                if seg_key(rows[-1]["name"]) == "format":
                    rows[-1]["format_scope"] = scope
        request._mdp_native_rows = rows
        tags = self.remember_tag_set(tag_set, sid=scope) if tag_set is not None else None
        for p in prompts:
            if seg_key(getattr(p, "name", "")) != "format":
                continue
            raw = str(getattr(p, "content", "") or "")
            if tags is None:
                tags = self._prompt_tag_values(p)
            if tags is not None:
                self._remember_scoped_tags(scope, tags)
            # 引擎会把渲染失败的段改成静态备用说明，分块时仍要用降级前的原件。
            if getattr(p, "render_template", False):
                request._mdp_native_format = (p, copy.copy(p))
            known = tags is not None or not self._format_needs_tags(raw)
            body = self._render_format_prompt(p, (tags or {}) if known else None)
            self._check_format_template(body, "真实请求", raw, sid=sid, capabilities_known=known)
            break
        request._mdp_format_tags = tags

    def _framed_dynamic(self, row, kind="reply"):
        """这一段是不是框架自己会搬进本轮消息末尾。

        用户 m06046：框架在 assemble_prompt 阶段会按 bot 配置把 sessions / chat_env /
        time（以及 memory）挪到最后一条 user 消息后面。回复侧这些段已经在请求里了，
        插件再抄进「动态段」就是同一份内容发两遍。
        """
        name = str((row or {}).get("name") or "")
        if name in ("sessions", "chat_env", "time"):
            return getattr(self.plugin, "dynamic_prompt_position", "latest_user") == "latest_user"
        if name == "memory":
            return getattr(self.plugin, "memory_prompt_position", "system") == "latest_user"
        return False

    def _dynamic(self, name):
        if name in ("sessions", "chat_env", "time"):
            return getattr(self.plugin, "dynamic_prompt_position", "latest_user") == "latest_user"
        if name == "memory":
            return getattr(self.plugin, "memory_prompt_position", "system") == "latest_user"
        return False

    def _is_plugin_seg(self, name):
        """用户 m20722：这个名字是不是已经建过卡的插件注入段。"""
        return self.plugin_seg_cards.is_known(name)

    @staticmethod
    def _framework_name(name):
        """用户 m20722：框架自己的段名——按布局走，不在布局里就照旧丢。"""
        return PluginSegCards.is_framework(name)

    def _note_plugin_segs(self, request):
        """用户 m20722：把这一轮不认识的段名记进清单，布局侧据此补卡。"""
        self.plugin_seg_cards.note(request)

    def note_plugin_segs_late(self, sid):
        """用户 m09537：响应时再扫一遍段名（排在咱们后面跑的插件，钩子那一刻还看不见）。"""
        self.plugin_seg_cards.note_late(sid)

    def _rows(self, request):
        rows = []
        for attr in ("system_prompt", "user_prompt"):
            for p in getattr(request, attr, []) or []:
                nm = str(getattr(p, "name", "") or "")
                # 用户 m23037：user_prompt 里别的插件注入的段也要抓正文（卡片要显示），
                # 以前只收框架的动态段，所以 alife_memory 一直没进过素材。
                if attr == "user_prompt" and nm not in DYNAMIC and not PluginSegs.is_plugin_name(nm):
                    continue
                try:
                    if seg_key(nm) == "format":
                        tags = self._prompt_tag_values(p) or getattr(request, "_mdp_format_tags", None)
                        text = self._fill_tag_values(getattr(p, "content", ""), preview=False, tags=tags or {})
                    else:
                        text = self._text(p)
                except Exception:
                    logger.warning("[multi-decision] 提示词段 %s 尚未可渲染", nm)
                    continue
                dynamic = attr == "user_prompt" or self._dynamic(nm)
                rows.append({"name": nm, "text": text, "location": "dynamic" if dynamic else "system"})
        return rows

    def capture_reply(self, request, sid):
        sid = normalize_sid(sid)
        if not sid:
            return
        rows, old = self._rows(request), self._sources.get(sid, {})
        src = {"rows": rows, "native": getattr(request, "_mdp_native_rows", old.get("native", [])),
               "source": "同会话框架请求（插件整理后、分段覆盖前）", "at": time.time()}
        self._sources[sid] = src
        if rows != old.get("rows") or src["native"] != old.get("native"):
            try:
                self._write(self.source_path, self._sources)
            except Exception:
                logger.exception("[multi-decision] 保存提示词素材失败，当前轮仅保留内存素材")

    def _ensure_source(self, sid):
        sid = normalize_sid(sid)
        if sid in self._sources or sid in self._snapshot_checked or not sid:
            return self._sources.get(sid, {})
        self._snapshot_checked.add(sid)
        log = getattr(self.plugin, "request_log", None)
        if log is None:
            return {}
        try:
            for item in log.list_rounds(sid, 200):
                if item.get("decision_only") or item.get("trim_only") or item.get("outcome") in ("decision", "trim"):
                    continue
                data = log.read_round(sid, item.get("name", "")) or {}
                if data.get("sid") and normalize_sid(data["sid"]) != sid:
                    continue
                if data.get("decision_only") or data.get("trim_only") or data.get("outcome") in ("decision", "trim"):
                    continue
                text = data.get("system_static", data.get("system_prompt", ""))
                if not isinstance(text, str) or not text:
                    continue
                metadata = [p for p in data.get("system_parts", []) if not p.get("relocated")]
                rows, pos = [], 0
                if metadata and sum(int(p.get("chars") or 0) for p in metadata) == len(text):
                    for p in metadata:
                        n = int(p.get("chars") or 0)
                        rows.append({"name": str(p.get("name") or ""), "text": text[pos:pos+n], "location": "system"})
                        pos += n
                else:
                    # 无可证明的分段边界不猜拆、不冒充官方模板。
                    rows = [{"name": "snapshot_system", "text": text, "location": "system"}]
                self._sources[sid] = {"rows": rows, "native": [], "source": "同会话真实回复快照（非官方原始模板）", "at": data.get("ts", 0)}
                return self._sources[sid]
        except Exception:
            logger.exception("[multi-decision] 同会话回复素材读取失败：%s", sid)
        return {}

    @staticmethod
    def _keyed(rows):
        totals, seen = {}, {}
        out = copy.deepcopy(rows)
        for row in out:
            name = row["name"]
            totals[name] = totals.get(name, 0) + 1
        for row in out:
            name = row["name"]
            seen[name] = seen.get(name, 0) + 1
            row["key"] = name if totals[name] == 1 else "%s#%d" % (name, seen[name])
        return out

    # 用户 m10624：提示词页不该去「挑一个跑过的会话」才有内容。
    # 没跑过真实请求的会话，界面用这份出厂样例量尺寸；真实请求永远只取本轮原文，
    # 绝不把样例当原文拼进 system（kira_default_templates.json 的 notes 明令禁止冒充）。
    # 用户 m10789：原来这里放「出厂样例」的来源角标，现在预览一律取请求这一刻的框架模板，
    # 只有现取失败才退回插件自带文案，所以不再需要这个常量。

    IDENTITY_TITLE = "## 你的身份（Identity）"
    ENV_TITLE = "## 环境信息（Environment）"
    # 图 6：决策 / JEV 只给「环境信息」，这三行（账号 ID / 昵称 / 外号）不注入。
    ENV_DROP_PREFIXES = ("- 你的账号 ID：", "- 你在")

    def _as_env_text(self, text):
        """图 6：把「你的身份」正文改写成「环境信息」正文（换标题 + 去掉那 3 行）。"""
        out = []
        for line in str(text or "").splitlines():
            s = line.strip()
            if s.startswith("## 你的身份") or s.startswith("## 你的身份（Identity）"):
                out.append(self.ENV_TITLE)
                continue
            if s.startswith(self.ENV_DROP_PREFIXES[0]):
                continue
            if s.startswith("- 你在") and ("的昵称：" in s or "的外号：" in s):
                continue
            out.append(line)
        return chr(10).join(out) + chr(10) if out else ""

    def _sample_identity(self, sid, *, env_only=False):
        sid = normalize_sid(sid)
        group = sid.startswith("gm:")
        plugin = self.plugin
        def pick(attr):
            try:
                return str(getattr(plugin, attr, "") or "").strip()
            except Exception:
                return ""
        def eff(key):
            try:
                val = plugin.eff(key, sid)
            except Exception:
                return ""
            if isinstance(val, (list, tuple)):
                return "、".join(str(x).strip() for x in val if str(x).strip())
            return str(val or "").strip()
        qq = pick("bot_qq") or "（未设置）"
        try:
            name = str(plugin.bot_name_for(sid) or "").strip()
        except Exception:
            name = ""
        nick = eff("nicknames") or "（未设置）"
        admin_name = pick("admin_name") or "（未设置）"
        # admin_list 是 JSON 字符串（[{"name": .., "qq": ..}]），别把这段 JSON 直接写进身份段。
        admin_id = pick("admin_id")
        if not admin_id:
            raw_list = eff("admin_list")
            items = None
            if raw_list[:1] == "[":
                try:
                    items = json.loads(raw_list)
                except Exception:
                    items = None
            if isinstance(items, list):
                admin_id = "、".join(str(x.get("qq") or "").strip() for x in items
                                       if isinstance(x, dict) and str(x.get("qq") or "").strip())
            else:
                admin_id = raw_list
        admin_id = admin_id or "（未设置）"
        where = "群里" if group else "好友里"
        lines = [self.ENV_TITLE if env_only else self.IDENTITY_TITLE,
                 "- 当前平台：`QQ`",
                 "- 当前聊天类型：`%s`" % ("GroupMessage" if group else "FriendMessage")]
        if not env_only:
            lines.extend(["- 你的账号 ID：`%s`" % qq,
                          "- 你在%s的昵称：%s" % (where, name or "（未设置）"),
                          "- 你在%s的外号：%s" % (where, nick)])
        lines.extend(["- 管理员名字：%s" % admin_name,
                      "- 管理员 QQ 号：%s" % admin_id])
        return chr(10).join(lines) + chr(10)

    def _now_text(self):
        """框架同款时间串（Oct 29 2026 01:53 Thu），时区跟框架配置走。"""
        cfg = getattr(getattr(self.plugin, "ctx", None), "config", None)
        tz = compat.config_timezone(cfg)
        try:
            now = datetime.now(tz) if tz else datetime.now()
        except Exception:
            now = datetime.now()
        return now.strftime("%b %d %Y %H:%M %a")

    def _live_time_text(self):
        return "## 时间信息（Time）" + chr(10) + "当前时间是：" + self._now_text() + chr(10)

    def _core_memory_text(self):
        """现读核心记忆（跟记忆插件同一个文件），读不到就当这个会话没有记忆。"""
        try:
            from core.utils.path_utils import get_data_path
            path = Path(get_data_path()) / "memory" / "core.txt"
            if not path.is_file():
                return ""
            lines = [str(ln).rstrip(chr(10)) for ln in path.read_text(encoding="utf-8").splitlines()]
        except Exception:
            return ""
        if not lines:
            return ""
        body = "".join("[%d] %s" % (i, ln) + chr(10) for i, ln in enumerate(lines))
        return body + MEMORY_RULE

    def _captured_memory_text(self, sid):
        """真实回复请求里记忆插件追加过的那段（prompt_sources.json 抄下来的）。

        用户 m20353：新版记忆插件不再写 core.txt，预览 / 决策链只读 core.txt 就只剩标题。
        这里退回上一轮真实回复请求里抄下来的记忆段（规则 + 记录），比只剩标题准。
        """
        src = self._sources.get(normalize_sid(sid)) or {}
        for row in src.get("rows") or []:
            if seg_key(row.get("name")) == "memory":
                text = str(row.get("text") or "").strip()
                if text and text != "## 核心记忆（Core Memory）":
                    return text
        return ""

    def _fill_memory(self, rows, sid=""):
        """框架那份 memory 段只有标题，正文是记忆插件在请求钩子里追加的，这里补上。"""
        core = self._core_memory_text()
        captured = "" if core else self._captured_memory_text(sid)
        if not core and not captured:
            return rows
        out = []
        for row in rows:
            if seg_key(row.get("name")) == "memory" and "### 隐私与安全约束" not in str(row.get("text") or ""):
                if core:
                    row = dict(row, text=str(row.get("text") or "") + chr(10) + core)
                else:
                    row = dict(row, text=captured)
            out.append(row)
        return out

    def _captured_tools_extra(self, sid):
        """上一轮真实回复请求里，记忆插件追加在 tools 段末尾的那段（含每轮上下文）。"""
        def pick(src):
            for row in (src or {}).get("rows") or []:
                if seg_key(row.get("name")) == "tools":
                    got = self._tools_extra_text(row.get("text"))
                    if got:
                        return got
            return ""
        got = pick(self._sources.get(normalize_sid(sid)))
        if got:
            return got
        for src in self._sources.values():
            got = pick(src)
            if got:
                return got
        return ""

    def _memory_plugin_on(self):
        """默认记忆插件（kira_plugin_simple_memory）现在开着没有。

        用户 m20823 第 5 条：开着它才会往「工具说明」段追加说明，提示词页要跟着多一段。
        读框架的插件开关文件，读不到就当没开。
        """
        try:
            from core.utils.path_utils import get_config_path
            path = Path(get_config_path()) / "plugins.json"
            if not path.is_file():
                return False
            raw = json.loads(path.read_text(encoding="utf-8") or "{}")
            return bool(raw.get("kira_plugin_simple_memory"))
        except Exception:
            return False


    @staticmethod
    def _with_plugin_parts(preview, segs):
        """把插件注入的段并进预览：固定的接在「工具说明」后面，动态的只列不拼进 system。"""
        parts = list(preview.get("parts") or [])
        at = len(parts)
        for i, p in enumerate(parts):
            if str(p.get("type") or "") == "tools" or str(p.get("name") or "") == "tools":
                at = i + 1
                break
        for s in segs:
            part = {"id": "plugin-" + s["name"], "label": s["label"], "name": s["name"],
                    "type": "plugin", "text": s["text"], "chars": s["chars"],
                    "plugin": True, "tag": s.get("tag", "")}
            if s.get("dynamic"):
                part["dynamic"] = True
                parts.append(part)
            else:
                parts.insert(at, part)
                at += 1
        # 用户 m15486（G45）：每段首尾的空行先去掉，段间只由下面统一补一个空行。
        chunks = [str(p.get("text") or "").strip("\n").rstrip() for p in parts
                  if not p.get("dynamic") and str(p.get("text") or "").strip()]
        system = "\n\n".join(chunks)
        out = dict(preview)
        out["parts"] = parts
        out["system"] = system
        out["chars"] = len(system)
        return out

    def _live_rows_local(self, sid):
        """插件自带的现成一份：静态段抄出厂模板，动态段现算（身份 / 时间 / 记忆）。"""
        rows = []
        # 用户 m23323：静态段先读自己家那份本地默认副本，缺哪个再用出厂参考副本补。
        segs = self._defaults_segments()
        if segs:
            order = [str(x) for x in ((self._defaults or {}).get("order") or [])] or list(segs.keys())
            for k in order:
                txt = str(segs.get(k) or "")
                if k in self.STATIC_SEGS and txt.strip():
                    rows.append({"name": k, "text": txt, "location": "system"})
        had = {seg_key(r["name"]) for r in rows}
        for tpl in (self._official.get("templates") or []):
            name = str((tpl or {}).get("name") or "")
            text = (tpl or {}).get("content")
            if name in self.STATIC_SEGS and name not in had and isinstance(text, str) and text.strip():
                rows.append({"name": name, "text": text, "location": "system"})
        rows.append({"name": "persona", "text": "", "location": "system"})
        rows.append({"name": "accounts", "text": self._sample_identity(sid), "location": "system"})
        rows.append({"name": "tools", "text": "", "location": "system"})
        rows.append({"name": "memory", "text": "## 核心记忆（Core Memory）" + chr(10) + self._core_memory_text(),
                     "location": "dynamic"})
        rows.append({"name": "time", "text": self._live_time_text(), "location": "dynamic"})
        return rows

    # ------------------------------------------------------------------
    # 本地默认提示词（用户 m23323）
    # 默认词在自己家存一份，装配只读这一份，不再依赖请求时现取框架当前模板。
    # 框架以后换了默认词，用设置页工具栏的「同步框架默认」重新抓一次覆盖。
    # ------------------------------------------------------------------
    STATIC_SEGS = ("role", "attention", "output", "format")

    def _defaults_segments(self):
        d = self._defaults if isinstance(self._defaults, dict) else {}
        segs = d.get("segments")
        return segs if isinstance(segs, dict) else {}

    def defaults_info(self):
        d = self._defaults if isinstance(self._defaults, dict) else {}
        segs = self._defaults_segments()
        return {"ok": True, "path": str(self.defaults_path),
                "captured_at": int(d.get("captured_at") or 0),
                "source": str(d.get("source") or ""),
                "count": len([k for k, v in segs.items() if str(v or "").strip()]),
                "order": [str(x) for x in (d.get("order") or [])],
                "missing": [k for k in self.STATIC_SEGS if not str(segs.get(k) or "").strip()]}

    def _defaults_text(self, key):
        """本地默认副本里这一段的正文字；没有就回空串（由调用方再退其它来源）。

        format:<后缀> 不单独落盘：每次从整段 format 现切，所以同步框架默认以后
        切片自动跟着新标签名单走（用户 m00954）。
        """
        key = str(key or "")
        suffix = format_part_suffix(key)
        if suffix:
            return format_part_text(self._defaults_segments().get("format", ""), suffix,
                                    allow_missing=True)
        return str(self._defaults_segments().get(key) or "")

    def _defaults_stale(self, rows):
        """框架这几段跟本地副本不一样就算过期（只看静态段：人格 / 身份 / 工具随会话变，不算）。"""
        segs = self._defaults_segments()
        if not segs:
            return True
        by = {}
        for row in rows or []:
            k = seg_key((row or {}).get("name"))
            txt = str((row or {}).get("template") or (row or {}).get("text") or "")
            if k and txt.strip() and (k != "format" or self._portable_format(txt)):
                by[k] = txt
        return any(k in by and str(segs.get(k) or "") != by[k] for k in self.STATIC_SEGS)

    def save_defaults(self, segments, order=None, source=""):
        clean = {}
        for k, v in (segments or {}).items():
            txt = str(v or "")
            if str(k or "").strip() and txt.strip():
                clean[str(k)] = txt
        if not clean:
            return {"ok": False, "error": "没有可保存的默认段"}
        data = {"version": 1, "captured_at": int(time.time()), "source": str(source or ""),
                "order": [str(x) for x in (order or list(clean.keys()))], "segments": clean}
        try:
            self.defaults_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.defaults_path.with_name(self.defaults_path.name + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.defaults_path)
        except Exception:
            logger.exception("[multi-decision] 写本地默认提示词失败")
            return {"ok": False, "error": "写文件失败，详见日志"}
        self._defaults = data
        return {"ok": True, "count": len(clean), "captured_at": data["captured_at"]}

    def capture_defaults(self, rows, source="", force=True):
        """把框架这一刻给的 system 段抄进本地副本；动态段（记忆 / 时间）不存，请求时现算。"""
        segments, order = {}, []
        for row in rows or []:
            name = str((row or {}).get("name") or "")
            if not name or self._dynamic(name) or str((row or {}).get("location") or "") == "dynamic":
                continue
            k = seg_key(name)
            txt = str((row or {}).get("template") or (row or {}).get("text") or "")
            if not txt.strip():
                continue
            if k == "accounts":
                continue  # 身份每群不一样，现拼，不存成默认
            if k == "format" and not self._portable_format(txt):
                continue  # Keep the last usable raw format; an expanded or broken one is not a reference.
            segments[k] = txt
            order.append(k)
        if not segments:
            return {"ok": False, "error": "框架这一次没给到可保存的段"}
        previous = self._defaults_segments()
        if str(self._defaults.get("source") or "").startswith("插件自带"):
            previous = {}
        kept_order = [key for key in (self._defaults.get("order") or ()) if key in previous]
        merged = dict(previous, **segments)
        return self.save_defaults(merged, list(dict.fromkeys(order + kept_order + list(merged))), source)

    TOKEN_NAMES = ("persona", "identity", "tools", "realtime", "memory", "time",
                   "sessions", "chat_env", "accounts", "tools_note")

    def _token_value(self, key, kind, sid, context, by_name):
        k = str(key or "").strip().lower()
        ctx = context or {}
        if k in ("max_tool_loop", "max_tool_calls_per_turn"):
            # 用户 m11934：自定义模板里保留占位符时，请求阶段也要按插件当前值填回去。
            try:
                limits = self.plugin.reply_tool_limits(sid) or {}
            except Exception:
                logger.debug("[multi-decision] 取回复轮数失败，占位符按默认值", exc_info=True)
                limits = {}
            field = "rounds" if k == "max_tool_loop" else "calls_per_turn"
            try:
                return str(int(limits.get(field) or 5))
            except Exception:
                return "5"
        if k in ("persona",):
            key_pick = str(ctx.get("persona_key") or "")
            if key_pick:
                return str((ctx.get("personas") or {}).get(key_pick) or "")
            return str(ctx.get("persona") or next(
                (r["text"] for r in by_name.values() if seg_key(r["name"]) == "persona"), ""))
        if k in ("identity", "accounts"):
            return str(ctx.get("identity") or self.identity_text(sid, kind=kind))
        if k in ("tools", "tools_note"):
            # 图 7：工具为空时不把孤零零的「## Tools 说明」标题填进占位符。
            if kind == "reply" and ctx.get("reply_tool_policy") is not None:
                return self._tools_text_or_empty(ctx.get("tools"))
            return self._tools_text_or_empty(ctx.get("tools") or next(
                (r["text"] for r in by_name.values() if seg_key(r["name"]) == "tools"), ""))
        if k == "realtime":
            return REALTIME_NOTE
        if k in ("memory", "time", "sessions", "chat_env", "session"):
            return str(next((r["text"] for r in by_name.values() if seg_key(r["name"]) == k), ""))
        if k in ("bot", "name", "self"):
            # 2026-11-08（J）：{{bot}} 换成这个会话里 bot 自己的昵称，没设就退全局名。
            return bot_name(self.plugin, sid)
        if k == "sticker_list":
            tags = ctx.get("format_tags", self._format_tags_by_sid.get(normalize_sid(sid), {}))
            return str(tags.get("sticker_list") or "")
        return ""

    def fill_tokens(self, text, kind, sid, context, by_name):
        """把 {{persona}} {{identity}} {{tools}} {{memory}} {{time}} 这类框换成这一轮的真实内容。"""
        body = str(text or "")
        if "{{" not in body:
            return body
        def _one(mo):
            name = mo.group(1)
            value = self._token_value(name, kind, sid, context, by_name)
            # sticker_list 没有表情时要真的变空；其它已知占位符维持原来的「空就留原样」。
            if str(name or "").strip().lower() == "sticker_list":
                return str(value or "")
            return str(value) if value else mo.group(0)
        return re.sub(r"\{\{\s*([a-zA-Z_][a-zA-Z_0-9]*)\s*\}\}", _one, body)

    async def _live_chat_env(self, sid):
        """预览里没有事件可用：会话标题问会话管理器，平台 / 适配器从配置里挑第一个。"""
        env = {"platform": "QQ", "adapter": "",
               "chat_type": "GroupMessage" if sid.startswith("gm:") else "DirectMessage",
               "self_id": "", "session_title": sid, "session_description": ""}
        ctx = getattr(self.plugin, "ctx", None)
        try:
            env["self_id"] = str(getattr(self.plugin, "bot_qq", "") or "")
        except Exception:
            pass
        try:
            sm = getattr(ctx, "session_mgr", None)
            if sm is not None:
                raw_sid = ""
                try:
                    # 宿主按 adapter:type:peer 精确查会话；预览只有归一化 sid，先回查原始 sid。
                    from .request_tool_catalog import resolve_scope
                    raw_sid = await resolve_scope(ctx, sid)
                except Exception:
                    raw_sid = ""
                sess = None
                for target in dict.fromkeys(t for t in (raw_sid, sid) if t):
                    try:
                        sess = await sm.get_session(target, ensure_session=False)
                    except Exception:
                        sess = None
                    if sess is not None:
                        break
                env["session_title"] = (str(getattr(sess, "session_title", "") or "") or sid)
                env["session_description"] = str(getattr(sess, "session_description", "") or "")
        except Exception:
            logger.debug("[multi-decision] 取会话标题失败，聊天环境按 sid 显示", exc_info=True)
        try:
            adapters = (ctx.config.get("adapters", {}) or {}) if ctx is not None else {}
            for aid, ent in adapters.items():
                if isinstance(ent, dict):
                    env["platform"] = str(ent.get("platform") or env["platform"])
                    env["adapter"] = str(ent.get("name") or aid or "")
                    break
        except Exception:
            pass
        return env

    async def refresh_live(self, sid, *, sync=True, format_tags=None, format_scope=""):
        """Read the installed host template, not a template frozen for another adapter."""
        sid = normalize_sid(sid)
        ctx = getattr(self.plugin, "ctx", None)
        pm = getattr(ctx, "prompt_mgr", None) if ctx is not None else None
        rows, source = None, ""
        if pm is not None:
            try:
                env = await self._live_chat_env(sid)
                prompts = await pm.get_agent_prompt(env)
                got = []
                for p in prompts or []:
                    name = str(getattr(p, "name", "") or "")
                    if not name:
                        continue
                    row = {"name": name, "location": "dynamic" if self._dynamic(name) else "system"}
                    if seg_key(name) == "format":
                        raw = str(getattr(p, "content", "") or "")
                        if not raw.strip():
                            continue
                        tags = format_tags if format_tags is not None else self._prompt_tag_values(p)
                        if tags is None:
                            tags = self._cached_preview_tags(format_scope or sid)
                        known = tags is not None or not self._format_needs_tags(raw)
                        text = self._render_format_prompt(p, (tags or {}) if known else None)
                        self._check_format_template(text, "预览", raw, sid=sid, capabilities_known=known)
                        row.update(template=raw, format_known=known, format_tags=tags,
                                   format_scope=format_scope or sid)
                        if getattr(tags, "formats", ()):
                            row["native_format"] = self._render_format_prompt(p, tags.native)
                    else:
                        try:
                            text = self._text(p)
                        except Exception:
                            continue
                    row["text"] = text
                    got.append(row)
                if got:
                    rows, source = got, "框架当前模板 · 请求时现取"
            except Exception:
                logger.exception("[multi-decision] 现取框架提示词失败，改用插件自带的一份")
        live_source = bool(rows)
        if not live_source:
            rows, source = self._live_rows_local(sid), "插件自带文案 + 实时变量"
        rows = self._fill_memory(rows, sid)
        if sync and live_source and self._defaults_stale(rows):
            try:
                info = self.capture_defaults(rows, source="框架当前模板 · 自动同步")
                if info.get("ok"):
                    logger.info("[multi-decision] 默认提示词已同步到本地：%d 段（%s）", info.get("count"), source)
            except Exception:
                logger.exception("[multi-decision] 抄本地默认提示词失败，继续用现取的那份")
        self._live[sid] = {"rows": rows, "at": time.time(), "source": source, "host": live_source}
        return rows

    async def sync_defaults(self, sid):
        rows = await self.refresh_live(sid, sync=False)
        if not self._live[normalize_sid(sid)]["host"]:
            return {"ok": False, "error": "宿主这次没给到可同步的默认模板"}
        return self.capture_defaults(rows, source="框架当前模板 · 手动同步")

    def _portable_format(self, raw):
        if not all(re.search(r"\{\{\s*" + field + r"\s*\}\}", raw) for field in _TAG_TOKENS):
            return False
        body = self._fill_tag_values(raw, preview=False, tags={})
        return bool(_format_split_parts(body, allow_missing=True)[0])

    def _editor_rows(self, sid, live):
        """Complete editor-only static rows, retaining the order of actual host rows."""
        if live and live.get("host", True):
            rows = [row for row in live["rows"] if seg_key(row["name"]) not in self.STATIC_SEGS
                    or str(row.get("template") or row.get("text") or "").strip()]
        else:
            local = live["rows"] if live and live.get("rows") else self._live_rows_local(sid)
            rows = [row for row in local if seg_key(row["name"]) not in self.STATIC_SEGS]
        had = {seg_key(row["name"]) for row in rows}
        shipped = {row["name"]: row.get("content") for row in self._official.get("templates", ())}
        order = {key: i for i, key in enumerate(self._official.get("default_order", self.STATIC_SEGS))}
        cache = self._defaults_segments()
        if str(self._defaults.get("source") or "").startswith("插件自带"):
            cache = {}
        for key in self.STATIC_SEGS:
            if key in had:
                continue
            cached = str(cache.get(key) or "")
            if key == "format" and not self._portable_format(cached):
                # A legacy expanded tag list is not a portable default format.
                cached = ""
            raw = cached if cached.strip() else str(shipped.get(key) or "")
            if not raw.strip():
                continue
            pos = next((i for i, row in enumerate(rows)
                        if order.get(seg_key(row["name"]), -1) > order.get(key, -1)), len(rows))
            text = self._fill_tag_values(raw, tags={}) if key == "format" else raw
            rows.insert(pos, {"name": key, "text": text, "template": raw, "location": "system",
                              "default_origin": "synced" if cached.strip() else "bundled"})
        return rows

    def _base_rows(self, sid, sample=False):
        sid = normalize_sid(sid)
        live = self._live.get(sid)
        if sample:
            return self._keyed(self._editor_rows(sid, live))
        if live and live.get("rows"):
            return self._keyed(live["rows"])
        return self._keyed(self._live_rows_local(sid))

    def _reply_overrides(self):
        raw = self._config("reply_seg_overrides", "")
        try:
            got = raw if isinstance(raw, dict) else json.loads(raw or "{}")
            return got if isinstance(got, dict) else {}
        except (TypeError, ValueError):
            return {}

    @staticmethod
    def _legacy_text(text, name):
        from .reply_prompt import ReplyPrompt
        return ReplyPrompt._replacement_text(text, name)

    def _default_generation(self, kind):
        # 全局重置只升级当前页的默认布局，不把其他页的候选一同启用。
        resets = self._data.get("default_generations")
        value = resets.get(kind) if isinstance(resets, dict) else None
        return value if type(value) is int and value >= 0 else self._generation

    def default_layout(self, kind, sid="", migrate=True, *, sample=False):
        generation = self._default_generation(kind) if migrate else PROMPT_GENERATION
        modules = []
        if kind == "decision":
            # 用户 m02159 图2：默认不再放「决策提示词」那一大块，而是把判断规则拆成三块
            # 细化好的小规则，直接按顺序拼在左侧。
            from .decision_phase import (DECISION_FORMAT_HARD, DECISION_ROLE, DECISION_SKELETONS,
                                         DEFAULT_DECISION_FORMAT)
            # 用户 m04343 第 6 条：决策这边「角色扮演」也是第一块（跟回复页一样，人设先定调子）。
            # 用户 m02159 图3：角色扮演段锁住、可留空、可移动；决策这边默认空人格。
            # 用户 m16925：空人格本来就不会注入，默认别再勾「启用」；选了人格文件才自动打开。
            # 2026-11-08（J）：最上面先来一块「角色设定」——判断的人不是 bot 本身。
            modules.append(module("decision-role", "text", "角色设定", "", DECISION_ROLE))
            modules.append(module("decision-persona", "persona", TYPE_LABELS["persona"], "", "", False))
            for skey, sname, stext in DECISION_SKELETONS:
                if generation < 1 and skey == "when-no":
                    from .decision_phase import PRE_R115_WHEN_NO
                    stext = PRE_R115_WHEN_NO
                modules.append(module("decision-skel-" + skey, "text", sname, "", stext))
            # 用户 m04343 第 4 条：输出规则不是框架原段、也不是只读引用——它是决策插件自己写的
            # 一份默认模板正文，跟上面三块小模块一个待遇：直接改，改完就算自定义。
            modules.append(module("decision-format", "text", TYPE_LABELS["decision_format"], "",
                                  DEFAULT_DECISION_FORMAT))
            # 用户 m02993 图7：工具段默认跟在身份段下面，两边初始模板只差这几块。
            # 用户 m09986 第 6 条：决策只判断回不回，用不上「你是谁」这一大段，默认不勾；
            # 想让它参与判断就去提示词页自己打开。
            modules.append(module("decision-identity", "identity", TYPE_LABELS["identity"], "", "", False))
            # 用户 m02159 图3：工具不单独占一条模板，勾在「工具说明」这一段下面；没勾整段不注入。
            modules.append(module("decision-tools", "tools", TYPE_LABELS["tools"], ""))
            # R54（G2）：工具调用规则与工具说明合并在同一个 tools 段，不再拆第二块。
        elif kind == "jev":
            # 用户 m06706：JEV 页默认四块——人设先定调子，判断规则紧接着（正文就在布局里，
            # 提示词页直接改），再是「你是谁」和聊天记录的落点。JEV 不发工具、不吐文本，
            # 所以没有工具段、也没有格式强化段。
            # 用户 m16925：JEV 页同样，空人格默认不启用。
            # 2026-11-08（J）：JEV 也分段——角色设定打头，再五段通用规则（跟决策页同一个长相）。
            # 判断规则·模板1 / 模板2 仍留在「来源」下拉里，想用整块的老稿随时能换回来。
            from .jev_phase import JEV_ROLE, JEV_SKELETONS
            modules.append(module("jev-role", "text", "角色设定", "", JEV_ROLE))
            modules.append(module("jev-persona", "persona", TYPE_LABELS["persona"], "", "", False))
            for skey, sname, stext in JEV_SKELETONS:
                modules.append(module("jev-skel-" + skey, "text", sname, "", stext))
            # 用户 m09986 第 6 条：JEV 同理，默认不勾「你的身份」。
            modules.append(module("jev-identity", "identity", TYPE_LABELS["identity"], "", "", False))
        else:
            ov = self._reply_overrides() if migrate else {}
            rows = self._base_rows(sid, sample=sample)
            for i, row in enumerate(rows):
                if row.get("location") != "system":
                    continue
                name, key = row["name"], row["key"]
                if self.plugin_seg_cards.owns_system(name):
                    continue
                # 用户 m02159 图1/图3：记忆 / 时间这类动态段不单独成块；身份、人格、工具
                # 各自并进规定的几块里（你的身份 / 角色扮演 / 工具说明）。
                if seg_key(name) in DYNAMIC:
                    continue
                if seg_key(name) == "accounts":
                    modules.append(module("reply-identity", "identity", TYPE_LABELS["identity"]))
                    continue
                if seg_key(name) == "persona":
                    if isinstance(ov.get(name), str):
                        modules.append(module("reply-persona-text", "text", type_label("text"), "",
                                              self._legacy_text(ov[name], name)))
                    else:
                        modules.append(module("reply-persona", "persona", TYPE_LABELS["persona"]))
                    continue
                if seg_key(name) == "tools":
                    modules.append(module("reply-tools", "tools", TYPE_LABELS["tools"]))
                    continue
                typ = "text" if isinstance(ov.get(name), str) else "framework"
                body = self._legacy_text(ov[name], name) if typ == "text" else ""
                modules.append(module("reply-%s-%d" % (key, i), typ, type_label(typ, key), key, body))
            if not rows:
                # 未取得本会话素材时只给原段引用，不把官方未绑定模板直接发送。
                for key in self._official.get("default_order", []):
                    if key not in DYNAMIC and key not in ("accounts", "persona", "tools"):
                        modules.append(module("reply-default-" + key, "framework", type_label("framework", key), key))
                modules.append(module("reply-persona", "persona", TYPE_LABELS["persona"]))
                modules.append(module("reply-identity", "identity", TYPE_LABELS["identity"]))
                modules.append(module("reply-tools", "tools", TYPE_LABELS["tools"]))
        # 用户 m02159 图1：工具说明和动态尾段之间插一块「实时窗口」，写明聊天记录拼在这里。
        modules.append(module("realtime-tail", "realtime_marker", TYPE_LABELS["realtime_marker"], "", REALTIME_NOTE))
        # 用户 m02993：动态段是真正的模板（默认「强化格式遵守」），不再是空占位。
        # 用户 m36396：决策侧也补同一块，正文换成决策自己的「只准吐一个 JSON」——回复那块讲的是 <msg> 包气泡。
        # 两边位置一致，都贴在本轮消息最后一条。
        if kind == "decision":
            modules.append(module("decision-format-hard", "dynamic", DYNAMIC_TEMPLATE_NAME, "",
                                  DECISION_FORMAT_HARD))
            # 用户 m8xxx：决策也可能用工具，最后一步的提醒同样做成可编辑块，但默认关。
            modules.append(module("decision-final-hint", "final_hint", TYPE_LABELS["final_hint"], "",
                                  FINAL_HINT_DEFAULT, enabled=False))
        elif kind == "reply":
            # 用户 m06935 图4：JEV 不再留动态段；决策 / 回复各补一块，都贴在本轮消息最后一条。
            modules.append(module("dynamic-tail", "dynamic", DYNAMIC_TEMPLATE_NAME, "", DYNAMIC_TEMPLATE_DEFAULT))
            # 用户 m8xxx：框架在最后一步追加的收尾提醒做成独立可编辑块，跟在动态段后面。
            modules.append(module("reply-final-hint", "final_hint", TYPE_LABELS["final_hint"], "",
                                  FINAL_HINT_DEFAULT))
        # 用户 m04343 第 3 条：动态段紧挨聊天记录（实时窗口下面第一格），系统动态段排在它后面
        # ——系统动态段是框架自己拼在 system 末尾的那些内容（会话信息 / 聊天环境 / 记忆 / 时间）。
        # 用户 m08902 第 2 条：发布版的默认提示词要跟他现在实际在用的一致。
        # 他线上是「回复页开、决策页关」：回复的那一刻才需要把框架的会话/记忆/时间搬进本条消息，
        # 决策只判断回不回，搬一遍纯属重复计费。所以默认值按 kind 分开给。
        modules.append(module("sysmem-tail", "system_memory", TYPE_LABELS["system_memory"], "", "",
                              kind not in ("decision", "jev")))
        modules.append(module("systime-tail", "system_time", TYPE_LABELS["system_time"], "", "",
                              kind not in ("decision", "jev")))
        # 用户 m25796：默认稿仍按「系统段 → 实时窗 → 动态段 → 记忆段 → 时间段」给，
        # 但只在新建默认稿时归位；用户存过的顺序原样保留。
        modules = tail_order(modules)
        _insert_additions(modules, kind, generation)
        doc = {"version": 1, "mode": "modules", "text": "", "modules": modules}
        managed = _managed_additions(doc, kind)
        if migrate:
            managed.update(self._ignored_defaults(kind))
        if managed:
            doc["managed_additions"] = sorted(managed)
        return self._relabel(doc)

    def layout(self, kind, sid="", *, sample=False, format_template=None):
        if kind not in KINDS:
            raise ValueError("kind 必须是 decision、reply 或 jev")
        scope = self._scope(sid)
        stored, layer, _owner = self._resolve_layout(kind, scope)
        # 语义与旧版一致：不是「自己单独存过」的会话作用域都是 inherited（哪怕最后落到默认稿）。
        inherited = layer != "saved" and scope != "*"
        runtime_sid = self._runtime_sid(sid)
        doc = (normalize_layout(stored, kind) if stored is not None else
               self.default_layout(kind, runtime_sid, sample=sample))
        return self._prepared(kind, doc, runtime_sid, sample=sample, format_template=format_template), inherited

    def _saved(self, kind, sid=""):
        """这一作用域到底有没有存过布局——自己的，或从全局继承下来的。

        2026-11-08（J）：layout() 第三分支把「回落全局默认」也报成 inherited，
        拿它当「存过旧稿」会让没存过布局的会话也弹「默认稿更新了」。
        """
        scope = self._scope(sid)
        _stored, layer, _owner = self._resolve_layout(kind, scope)
        # 自己存过，或能从继承链上（pm:* → *）拿到都算「有旧稿」。
        return layer != "default"

    def _validate_format_changes(self, kind, sid, doc):
        """Protect references at the editor boundary; never reinterpret legacy custom text on load."""
        if kind not in ("decision", "reply") or doc["mode"] != "modules":
            return
        saved = self._resolve_layout(kind, self._scope(sid))[0] or {}
        visible = self._visible_format_slots.get((kind, sid), {})
        locked = {mid: key for mid, (key, _) in visible.items()}
        for m in saved.get("modules", ()):
            if m.get("type") == "framework" and (key := _plugin_format_key(m.get("key"))):
                locked[m["id"]] = key
        for m in doc["modules"]:
            expected = locked.get(m["id"])
            if expected and (m["type"] != "framework" or m["key"] != expected):
                raise ValueError("插件格式卡不允许更换来源或转为自写")
        # Only protect a deletion in an editor-managed document. An old client, a
        # default reset or a removed provider must not prevent saving unrelated settings.
        managed = set(doc.get("plugin_formats_managed", ()))
        if doc.get("sticker_plus_managed"):
            managed.add("format:sticker_plus")
        managed.difference_update(m["key"] for m in doc["modules"] if m["type"] == "framework")
        if managed:
            from .format_plugins import _active
            ctx = getattr(self.plugin, "ctx", None)
            if any(key in managed and (not pid or _active(ctx, pid)) for key, pid in visible.values()):
                raise ValueError("插件格式卡不能删除，可以取消勾选")

    def _remember_format_slots(self, kind, sid, doc, formats):
        # Store just the visible bindings for first-save validation, never the tag body or handler.
        by_key = {f.key: f.plugin_id for f in formats}
        slots = {m["id"]: (m["key"], by_key[m["key"]]) for m in doc["modules"]
                 if m["type"] == "framework" and m["key"] in by_key}
        cache = self._visible_format_slots
        cache.pop((kind, sid), None)
        if slots:
            cache[kind, sid] = slots
            if len(cache) > 64:
                cache.pop(next(iter(cache)))

    async def _format_projection(self, ctx, raw):
        from .request_tool_catalog import builtin_preview
        observed = self._format_observed.get(raw)
        return await builtin_preview(ctx, raw, **({"observed": observed} if observed else {}))

    def _ignored_defaults(self, kind):
        page = self._data.get("ignored_defaults", {}).get(kind, [])
        return {mid for mid in page if isinstance(mid, str)} if isinstance(page, list) else set()

    def save_addition(self, kind, sid, layout, expected_revision, action):
        """单项按钮不保存整份预览：旧稿可能包含尚未写回的兼容转换。"""
        if expected_revision != self.revision():
            return {"ok": False, "code": "REVISION_CONFLICT", "error": "布局已变更，请重新读取"}
        if kind not in KINDS or not isinstance(action, dict) or type(action.get("ignore")) is not bool:
            raise ValueError("新增模块操作不合法")
        mid = action.get("id")
        item = next((r for r in PROMPT_ADDITIONS.get(kind, ()) if r["module"]["id"] == mid), None)
        scope = self._scope(sid)
        if not item or self._notice_owner(kind, scope) != scope:
            raise ValueError("当前布局没有这项推荐")
        new = copy.deepcopy(self._data)
        original = new.get("layouts", {}).get(scope, {}).get(kind)
        doc = original if original is not None else self.default_layout(kind, sid or self.plugin._decision_pick_sid(), sample=True)
        if doc.get("mode", "modules") != "modules" or mid in _managed_additions(doc, kind):
            raise ValueError("当前布局已处理这项推荐")
        if original is None and action["ignore"]:
            new.setdefault("ignored_defaults", {})[kind] = sorted(self._ignored_defaults(kind) | {mid})
        else:
            if not action["ignore"]:
                # 编辑器可在锚点间展示只读兼容块。按最近的后继定位，不落盘其它预览内容。
                order = [m["id"] for m in normalize_layout(layout, kind)["modules"]]
                if mid not in order:
                    raise ValueError("缺少新增模块的位置")
                following = set(order[order.index(mid) + 1:])
                modules = doc["modules"]
                at = next((i for i, m in enumerate(modules) if m["id"] in following), len(modules))
                modules.insert(at, dict(item["module"], enabled=True))
            doc["managed_additions"] = sorted(_managed_additions(doc, kind) | {mid})
            normalize_layout(doc, kind)  # 校验容量，保留原稿，不写回归一化后的无关段落。
            new.setdefault("layouts", {}).setdefault(scope, {})[kind] = doc
        return self._commit_layouts(new, self._addition_migration())

    def _addition_migration(self):
        if "default_generations" in self._data or "ignored_defaults" in self._data:
            return ""
        if any(isinstance(doc, dict) and "managed_additions" in doc
               for group in self._data.get("layouts", {}).values() for doc in group.values()):
            return ""
        return "prompt-additions"

    def save(self, kind, sid, layout, expected_revision):
        if not isinstance(expected_revision, str) or expected_revision != self.revision():
            return {"ok": False, "code": "REVISION_CONFLICT", "error": "提示词已变更，请重新读取后再保存；当前草稿未覆盖"}
        if kind not in KINDS:
            raise ValueError("kind 必须是 decision、reply 或 jev")
        clean = self._relabel(normalize_layout(layout, kind)) if layout is not None else None
        if clean is not None:
            self._validate_format_changes(kind, sid, clean)
        new = copy.deepcopy(self._data)
        scope = self._scope(sid)
        values = new.setdefault("layouts", {}).setdefault(scope, {})
        if clean is None:
            values.pop(kind, None)
        else:
            values[kind] = clean
        if not values:
            new["layouts"].pop(scope, None)
        # 2026-11-08（J）：记下这份布局是按哪一版默认稿存的。默认稿以后一改，设置页就能
        # 提示「默认提示词更新了，推荐点恢复默认」；「已关闭提示」记的也是版本号，
        # 关掉以后同一版默认稿不再提示（换一版默认稿才会再提醒一次）。
        # 2026-11-18（J，用户 m11554）：提示改成按模块记——mods 是存盘那一刻每块默认稿的
        # 指纹，以后哪一块的默认稿改了，就只提那一块：还在用旧版默认的挂在模块旁边，
        # 自己改过正文的挂到顶上。seen_mods 记「这一版已经点掉 ✕」的模块。
        # 单会话首次保存沿用它看到的全局基线；恢复继承也不能改全局的提示。
        owner = self._notice_owner(kind, scope)
        # 保存前也读原布局：旧客户端没带新字段，或用户刚删掉最后一张卡时，
        # 不能把「已经选过」又当成「从未见过」。独立会话首次保存继承全局选择。
        previous = self._data.get("layouts", {}).get(owner, {}).get(kind)
        if clean is not None:
            managed = _managed_additions(clean, kind)
            if isinstance(previous, dict):
                managed.update(_managed_additions(previous, kind))
            else:
                managed.update(self._ignored_defaults(kind))
                managed.update(item["module"]["id"] for item in PROMPT_ADDITIONS.get(kind, ())
                               if item["generation"] <= self._default_generation(kind))
            if managed:
                clean["managed_additions"] = sorted(managed)
        elif scope == "*":
            new.setdefault("default_generations", {})[kind] = PROMPT_GENERATION
            new.get("ignored_defaults", {}).pop(kind, None)
        stamps = new.setdefault("notices", {}).setdefault(scope, {})
        old = self._data.get("notices", {}).get(owner, {}).get(kind)
        old = old if isinstance(old, dict) else {}
        # 2026-11-18（J）：基线只跟着「正文已经和当前默认稿一致」的模块走。用户自己改过正文的
        # 模块保留旧基线，这样默认稿以后再改它还能再提一次；否则点一次「换成新版」保存之后，
        # 其它还没处理的模块提示会跟着一起消失。
        cur_mods = self._mod_fps(kind)
        cur = self.default_fp(kind)
        prev_mods = (self._notice_baseline(kind, old, cur) if self._saved(kind, sid)
                     else self._unsaved_baseline(kind))
        mods = {**cur_mods, **prev_mods}
        for m in ((clean or {}).get("modules") or []):
            mid = str(m.get("id") or "")
            if mid and mid in cur_mods and self._mod_fp(m) == cur_mods[mid]:
                mods[mid] = cur_mods[mid]
        if clean is None:
            mods = dict(cur_mods)
        prev_seen = old.get("seen_mods") if isinstance(old.get("seen_mods"), dict) else {}
        stamps[kind] = {"built_for": cur,
                        "seen": str((old or {}).get("seen") or ""),
                        "mods": mods,
                        "seen_mods": dict(prev_seen)}
        # A previous Sticker Plus migration does not cover the new generic layout metadata.
        migration = ""
        if kind in ("reply", "decision") and clean:
            for flag, tag in (("plugin_formats_managed", "plugin-formats"),
                              ("sticker_plus_managed", "sticker-plus")):
                if clean.get(flag) and not any(
                        isinstance(v, dict) and isinstance(v.get(kind), dict) and v[kind].get(flag)
                        for v in self._data.get("layouts", {}).values()):
                    migration = tag
                    break
        if not migration and ((clean is None and scope == "*") or (clean or {}).get("managed_additions")):
            migration = self._addition_migration()
        return self._commit_layouts(new, migration)

    def rename_module(self, kind, sid, module_id, label, expected_revision):
        """只改一个已保存模块的名称：不跑 _relabel、不动其它字段、不动提示记录。"""
        if not isinstance(expected_revision, str) or expected_revision != self.revision():
            return {"ok": False, "code": "REVISION_CONFLICT",
                    "error": "提示词已变更，请重新读取后再保存"}
        if kind not in KINDS:
            raise ValueError("kind 必须是 decision、reply 或 jev")
        mid = str(module_id or "").strip()
        if not mid:
            raise ValueError("缺少模块 id")
        clean_label = str(label or "").strip()[:120]
        if not clean_label:
            return {"ok": False, "code": "INVALID_LABEL", "error": "模块名称不能为空"}
        scope = self._scope(sid)
        # 只认这一作用域自己存过的布局，绝不回退到 "*" / "pm:*" 或别的作用域去改。
        own = self._data.get("layouts", {}).get(scope)
        if not isinstance(own, dict) or own.get(kind) is None:
            return {"ok": False, "code": "NOT_SAVED", "error": "当前布局尚未单独保存"}
        saved = own.get(kind)
        if not isinstance(saved, dict) or saved.get("mode", "modules") != "modules":
            return {"ok": False, "code": "NOT_SAVED", "error": "当前布局尚未单独保存"}
        new = copy.deepcopy(self._data)
        doc = new.get("layouts", {}).get(scope, {}).get(kind)
        if not isinstance(doc, dict):
            return {"ok": False, "code": "NOT_SAVED", "error": "当前布局尚未单独保存"}
        target = None
        for m in (doc.get("modules") or []):
            if isinstance(m, dict) and str(m.get("id") or "") == mid:
                target = m
                break
        if target is None:
            return {"ok": False, "code": "MODULE_NOT_FOUND", "error": "未找到该模块，可能尚未保存"}
        typ = str(target.get("type") or "")
        if typ == "custom":
            return {"ok": False, "code": "LABEL_LOCKED",
                    "error": "自定义模板名称请在「自定义」页修改"}
        if typ not in ("text", "dynamic", "module"):
            return {"ok": False, "code": "LABEL_LOCKED", "error": "该模块名称不可修改"}
        new_label = LEGACY_LABELS.get(clean_label, clean_label)[:120]
        if str(target.get("label") or "") == new_label:
            return {"ok": True, "revision": self.revision(), "label": new_label, "unchanged": True}
        target["label"] = new_label
        res = self._commit_layouts(new, "")
        res["label"] = new_label
        return res

    def _commit_layouts(self, new, migration):
        try:
            if migration and self.path.is_file():
                original = self.path.read_bytes()
                if json.loads(original) != self._data:
                    raise OSError("提示词原件已更改，请重新载入后再保存")
                backup = self.path.with_name(f"{self.path.name}.before-{migration}-{time.time_ns()}.bak")
                with backup.open("xb") as fp:
                    fp.write(original)
                if backup.read_bytes() != original or self.path.read_bytes() != original:
                    raise OSError("提示词备份校验失败")
            self._write(self.path, new)
        except (OSError, ValueError):
            logger.warning("[multi-decision] 提示词保存失败，保留原文件：%s", self.path, exc_info=True)
            raise
        self._data = new  # 失败不修改内存，也不报告假成功。
        return {"ok": True, "revision": self.revision()}

    def default_fp(self, kind):
        """默认稿的指纹：默认布局里每块的名字与正文。默认稿一改，指纹就跟着变。"""
        try:
            mods = self.default_layout(kind, "", migrate=False).get("modules", [])
        except Exception:
            logger.debug("[multi-decision] 算默认稿指纹失败", exc_info=True)
            return ""
        raw = json.dumps([[str(m.get("id") or ""), str(m.get("label") or ""),
                           str(m.get("content") or "")] for m in mods], ensure_ascii=False)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]

    @staticmethod
    def _mod_fp(m):
        """单块默认稿的指纹：只认正文。改名、挪位置、停用都不算「默认稿改了」。"""
        return hashlib.sha1(str((m or {}).get("content") or "").encode("utf-8")).hexdigest()[:12]

    def _mod_fps(self, kind):
        """默认稿里每块模块的指纹：{模块 id: 指纹}。"""
        try:
            mods = self.default_layout(kind, "", migrate=False).get("modules", [])
        except Exception:
            logger.debug("[multi-decision] 算默认稿分块指纹失败", exc_info=True)
            return {}
        out = {}
        for m in mods:
            mid = str(m.get("id") or "")
            if mid:
                out[mid] = self._mod_fp(m)
        return out

    def _notice_owner(self, kind, scope):
        """提示记在「真正持有这份布局」的作用域上。

        2026-11-18（J）：会话卡片没有自己的布局、继承全局时，提示跟着全局那条走——
        全局点一次 ✕，所有继承全局的卡片一起安静；自己存过布局的会话仍各记各的。
        """
        stored, layer, owner = self._resolve_layout(kind, scope)
        if layer == "saved":
            return scope
        if layer == "inherited":
            return owner
        return "*"

    @staticmethod
    def _previous_defaults(kind):
        """上版有效的默认正文。更早留存的指纹未必反映读取时已做的兼容迁移。"""
        if kind == "decision":
            from .decision_phase import PRE_R106_DECISION_RULES, PRE_R106_FORMAT_HARD, PRE_R115_WHEN_NO
            return {**PRE_R106_DECISION_RULES, "decision-format-hard": PRE_R106_FORMAT_HARD,
                    "decision-skel-when-no": PRE_R115_WHEN_NO}
        if kind == "jev":
            from .jev_phase import PRE_R106_JEV_RULES
            return PRE_R106_JEV_RULES
        return {}

    def _unsaved_baseline(self, kind):
        if kind == "decision" and self._default_generation(kind) < 1:
            from .decision_phase import PRE_R115_WHEN_NO
            return {"decision-skel-when-no": self._mod_fp({"content": PRE_R115_WHEN_NO})}
        return {}

    def _notice_baseline(self, kind, stamp, cur):
        saved = stamp.get("mods") if isinstance(stamp.get("mods"), dict) else {}
        if stamp.get("seen") == cur or stamp.get("built_for") == cur:
            return saved
        # 早期存档可能只有整页指纹；仅补本次确实更新的块，不把其它自定义块算进去。
        prior = {mid: self._mod_fp({"content": text}) for mid, text in self._previous_defaults(kind).items()}
        return {**prior, **saved}


    def _notice(self, kind, sid, stored, doc=None):
        """默认稿改过时给提示：还在用旧版默认的那块挂在模块旁边，自己改过的挂到顶上。

        2026-11-18（J，用户 m11554）：提示按模块算，不再整份一起提。
        - 模块旁边（mode=inline）：这一块的默认稿改了，而用户用的还是旧版默认——点一下就能换成新版。
        - 顶上（mode=top）：这一块的默认稿改了，但用户自己改过正文，不能替他换，只报个名字。
        - 用户删掉的模块不提；已经换成新版的不提；这一版点过 ✕ 的不提。
        """
        if kind not in KINDS:
            return {"show": False, "fp": "", "modules": []}
        cur = self.default_fp(kind)
        cur_mods = self._mod_fps(kind)
        fallback = self._unsaved_baseline(kind) if not stored else {}
        if (not stored and not fallback) or not cur:
            return {"show": False, "fp": cur, "modules": []}
        scope = self._scope(sid)
        stamp = self._data.get("notices", {}).get(self._notice_owner(kind, scope), {}).get(kind)
        stamp = stamp if isinstance(stamp, dict) else {}
        saved = fallback or self._notice_baseline(kind, stamp, cur)
        if not saved:
            # 老记录只有整份指纹：按老规则给顶部提示，没有模块级提示。
            if str(stamp.get("seen") or "") == cur:
                return {"show": False, "fp": cur, "modules": []}
            return {"show": str(stamp.get("built_for") or "") != cur, "fp": cur, "modules": []}
        seen = stamp.get("seen_mods") if isinstance(stamp.get("seen_mods"), dict) else {}
        if doc is None:
            doc, _ = self.layout(kind, sid)
        mine = {}
        for m in (doc.get("modules") or []):
            mid = str(m.get("id") or "")
            if mid:
                mine[mid] = m
        previous = self._previous_defaults(kind)
        defaults = {}
        try:
            for m in (self.default_layout(kind, "", migrate=False).get("modules") or []):
                defaults[str(m.get("id") or "")] = m
        except Exception:
            logger.debug("[multi-decision] 取默认稿模块名失败", exc_info=True)
        items = []
        for mid, cfp in cur_mods.items():
            old = saved.get(mid)
            if old is None or old == cfp:
                continue
            if str(seen.get(mid) or "") == cfp:
                continue
            m = mine.get(mid)
            if m is None:
                continue
            ufp = self._mod_fp(m)
            if ufp == cfp:
                continue
            default = defaults.get(mid, {})
            stock = ufp == old or (mid in previous and m.get("content") == previous[mid])
            inline = stock and m.get("type") == default.get("type")
            items.append({"id": mid,
                          "label": str(default.get("label") or m.get("label") or ""),
                          "mode": "inline" if inline else "top"})
        return {"show": any(it["mode"] == "top" for it in items), "fp": cur, "modules": items}

    def dismiss_notice(self, kind, sid="", module_id=""):
        """2026-11-08（J）：关掉「默认稿更新」提示——只关这一版默认稿，换一版还会再提一次。

        2026-11-18（J）：带 module_id 只关那一块（模块旁边的 ✕）；不带就整页一起关（顶上的 ✕）。
        """
        if kind not in KINDS:
            raise ValueError("kind 必须是 decision、reply 或 jev")
        scope, cur = self._scope(sid), self.default_fp(kind)
        cur_mods = self._mod_fps(kind)
        new = copy.deepcopy(self._data)
        stamps = new.setdefault("notices", {}).setdefault(self._notice_owner(kind, scope), {})
        old = stamps.get(kind) if isinstance(stamps.get(kind), dict) else {}
        seen_mods = dict(old.get("seen_mods") or {}) if isinstance(old.get("seen_mods"), dict) else {}
        mid = str(module_id or "")
        if mid:
            if mid in cur_mods:
                seen_mods[mid] = cur_mods[mid]
        else:
            seen_mods.update(cur_mods)
        stamps[kind] = {"built_for": str((old or {}).get("built_for") or ""),
                        "seen": (str((old or {}).get("seen") or "") if mid else cur),
                        "mods": old.get("mods") if isinstance(old.get("mods"), dict) else {},
                        "seen_mods": seen_mods}
        self._write(self.path, new)
        self._data = new
        return {"ok": True, "revision": self.revision()}

    def identity_text(self, sid, sample=False, kind="reply"):
        """只取本会话的回复身份；不拼时间/会话数、不向其它会话兜底。

        用户图 6：决策 / JEV 改成「环境信息（Environment）」——只留平台、聊天类型、
        管理员名字和 QQ 号，账号 ID / 昵称 / 外号三行不注入；回复侧保持原样。
        """
        env_only = str(kind or "") in ("decision", "jev")
        if env_only:
            rows = self._base_rows(sid, sample)
            raw = next((r["text"] for r in rows
                        if seg_key(r["name"]) == "accounts" and "你的身份" in r["text"]), "")
            if not raw:
                raw = self._sample_identity(sid, env_only=True)
            layout, _ = self.layout("reply", sid)
            if layout["mode"] == "text":
                match = re.search(r"(?m)^## 你的身份（Identity）[^\n]*\n[\s\S]*?(?=^## |\Z)", layout["text"])
                return self._as_env_text(match.group(0)) if match else self._sample_identity(sid, env_only=True)
            for m in layout["modules"]:
                if m["enabled"] and m["type"] == "text" and not m["key"]:
                    match = re.search(r"(?m)^## 你的身份（Identity）[^\n]*\n[\s\S]*?(?=^## |\Z)", m["content"])
                    if match:
                        return self._as_env_text(match.group(0))
                if m["enabled"] and m["key"] == "accounts":
                    if m["type"] == "text":
                        return self._as_env_text(m["content"])
                    if m["type"] == "framework":
                        return self._as_env_text(raw)
                if m["enabled"] and m["type"] == "identity":
                    return self._as_env_text(raw)
            return self._sample_identity(sid, env_only=True)
        rows = self._base_rows(sid, sample)
        raw = next((r["text"] for r in rows if seg_key(r["name"]) == "accounts" and "你的身份" in r["text"]), "")
        if not raw:
            # 用户 m10789：框架给的那行「社交账号信息（Accounts）」只有平台和账号 ID，没有昵称 /
            # 外号 / 管理员，群里模型会认不出人。所以这一份仍按当前配置现拼（左侧卡片显示的就是它），
            # 请求时也用它——预览和真实请求必须是同一份。
            raw = self._sample_identity(sid)
        layout, _ = self.layout("reply", sid)
        if layout["mode"] == "text":
            match = re.search(r"(?m)^## 你的身份（Identity）[^\n]*\n[\s\S]*?(?=^## |\Z)", layout["text"])
            return match.group(0) if match else ""
        for m in layout["modules"]:
            if m["enabled"] and m["type"] == "text" and not m["key"]:
                match = re.search(r"(?m)^## 你的身份（Identity）[^\n]*\n[\s\S]*?(?=^## |\Z)", m["content"])
                if match:
                    return match.group(0)
            if m["enabled"] and m["key"] == "accounts":
                if m["type"] == "text":
                    return m["content"]
                if m["type"] == "framework":
                    return raw
            if m["enabled"] and m["type"] == "identity":
                return raw
        return ""

    async def _context(self, sid, opt=None, layout=None, persona=None):
        dp = self.plugin.decision_phase
        opt = opt or self.plugin.decision_options(sid)
        # 用户 m06706：JEV 那边已经取过一次人格，别再取第二遍（两边必须是同一份正文）。
        # v4.89（用户 m14715 第 1 条）：决策页不再有「设置里那份人格」，人设只由人格模块
        # 各自指向的文件决定；没传 persona 就是空的。
        if persona is None:
            persona = ""
        # 用户图3：决策侧不再只认「设置里选的人格」，而是每个 persona 模块各自指向一个人格文件。
        personas = {}
        for m in (layout or {}).get("modules", []) if isinstance(layout, dict) else []:
            name = str(m.get("key") or "") if m.get("type") == "persona" else ""
            if not name or name in personas:
                continue
            try:
                personas[name] = await dp.persona_text(name)
            except Exception:
                logger.exception("[multi-decision] 读人格文件失败：%s", name)
                personas[name] = ""
        # 用户 m06706：JEV 的 opt 里没有 tools 字段，别为了拼一段用不上的工具说明去炸一次异常。
        tools = self._tools_text(opt) if hasattr(opt, "tools") else ""
        return {"persona": persona, "personas": personas, "tools": tools, "opt": opt}

    @staticmethod
    def _tools_text_or_empty(text):
        """图 7：剥掉「## Tools 说明」标题和空白后没正文，就当这段不存在。"""
        body = str(text or "").strip()
        while body.startswith(TOOLS_TITLE):
            body = body[len(TOOLS_TITLE):].strip()
        return "" if not body else str(text or "")

    def _tools_text(self, opt=None, sid="", names=None, head=None, rounds=None, calls=None, native=(), actual=None):
        """Emit invocation rules only; the client receives the complete schema in tools."""
        dp = self.plugin.decision_phase
        try:
            if names is None:
                opt = opt or self.plugin.decision_options(sid)
                names = getattr(opt, "tools", None)
            ordinary = dp.pick_tools(names) if actual is None else [actual[n] for n in names if n in actual]
            picked = list(ordinary) + list(native)
        except Exception:
            logger.exception("[multi-decision] 取工具清单失败，这一段留空")
            return ""
        if not picked:
            return ""
        try:
            from .decision_phase import TOOL_HEAD
            if rounds is None:
                rounds = getattr(opt, "tool_rounds", None)
                if rounds is None:
                    try:
                        rounds = self.plugin.decision_options(sid).tool_rounds
                    except Exception:
                        rounds = 2
            if calls is None:
                calls = getattr(opt, "tool_calls_per_turn", None)
                if calls is None:
                    try:
                        calls = self.plugin.decision_options(sid).tool_calls_per_turn
                    except Exception:
                        calls = 5
            return TOOLS_TITLE + "\n" + (head or TOOL_HEAD) % {
                "rounds": max(1, int(rounds or 2)), "calls": max(1, int(calls or 5))}
        except Exception:
            logger.exception("[multi-decision] 拼工具说明失败")
            return ""

    def _reply_tools_text(self, sid="", *, policy=None, withheld=None):
        """Match invocation limits and per-tool advice to the current reply policy."""
        # Older tests and embedders call this unbound on a lightweight stand-in that
        # only supplies the attributes the text builder needs. Use the real helper
        # without requiring that stand-in to inherit the new parts method.
        parts = getattr(self, "_reply_tools_parts", None)
        if parts is None:
            parts = lambda *a, **kw: PromptLayouts._reply_tools_parts(self, *a, **kw)
        return parts(sid, policy=policy, withheld=withheld)["text"]

    def _reply_tools_parts(self, sid="", *, policy=None, withheld=None):
        """Build the two reply tool blocks from one policy: generic rules and host advice."""
        names = self.reply_selected_tools(sid)
        native = ()
        if policy is None and names:
            try:
                # 旧回复预览 / 回复测试没有最终工具表：按当前真的能取到的工具收名单，
                # 免得已经禁用或卸载的工具还留着那段工具说明。
                picked = {str(getattr(t, "name", "") or "")
                          for t in self.plugin.decision_phase.pick_tools(names)}
                names = [n for n in names if n in picked]
            except Exception:
                logger.debug("[multi-decision] 过滤未启用工具说明失败，按勾选名单继续", exc_info=True)
        if policy is not None:
            names = policy.get("selected", names)
            native = policy["native"]
            # 用户 m17221：原生工具的说明也只写勾上的那几个，取消的原生工具不能留在提示词里。
            # selected 和 names 存的是工具名字符串，只有 native 存的是工具对象。
            chosen = set(policy["names"] if names is None else names)
            native = [t for t in native if str(getattr(t, "name", "")) in chosen]
            available = set(policy["names"]) - policy["excluded"] - {t.name for t in native}
            names = [n for n in (policy["names"] if names is None else names) if n in available]
        if names is None:
            return {"rules": "", "advice": "", "text": ""}
        from .decision_phase import REPLY_TOOL_HEAD
        rounds = 5
        calls = 5
        try:
            limits = self.plugin.reply_tool_limits(sid) or {}
            rounds = int(limits.get("rounds") or 5)
            calls = int(limits.get("calls_per_turn") or 5)
        except Exception:
            logger.exception("[multi-decision] 读回复工具参数失败，工具说明按框架默认 5 轮写")
        rules = self._tools_text(sid=sid, names=names, head=REPLY_TOOL_HEAD,
                                 rounds=max(1, rounds), calls=max(1, calls), native=native,
                                 actual=policy.get("actual") if policy is not None else None)
        if withheld:
            from .request_tool_catalog import without_tool_references
            rules = without_tool_references(rules, withheld)
        # 用户 m48037：追加说明按工具名跟本轮清单绑定——工具没启用就不写它的说明；
        # 清单里有、原段却没带说明的，再用宿主原版常量补齐。
        advice_names = list(dict.fromkeys(
            list(names) + [str(getattr(t, "name", "") or "") for t in native]))
        captured = self._tools_appends(sid)
        fallback = ""
        try:
            from .request_tool_catalog import session_tool_advice
            fallback = session_tool_advice(getattr(self.plugin, "ctx", None), advice_names)
        except Exception:
            logger.debug("[multi-decision] 拼会话工具说明失败，这一段按没有说明处理", exc_info=True)
        advice = PromptLayouts._merge_tool_appends(captured or "", fallback, advice_names)
        return {"rules": rules, "advice": advice,
                "text": "\n\n".join(p for p in (rules, advice) if p)}

    def _sysseg_part(self, kind, m, source_rows, seg_name, typ):
        """系统段里按记忆 / 时间分开的一格；正文、注入、framed 的算法与旧合并段一致。"""
        dyn_rows = [r for r in source_rows
                    if r.get("location") == "dynamic" and str(r.get("text") or "").strip()
                    and str(r.get("name") or "") not in NOISY_NAMES
                    and seg_key(r.get("name")) == seg_name]
        framed_rows, inject_rows = [], list(dyn_rows)
        if kind == "reply":
            framed_rows = [r for r in dyn_rows if self._framed_dynamic(r)]
            inject_rows = [r for r in dyn_rows if not self._framed_dynamic(r)]
        text = _tidy_blanks("\n\n".join(r["text"] for r in framed_rows + inject_rows))
        inject_text = _tidy_blanks("\n\n".join(r["text"] for r in inject_rows))
        return {"id": m["id"], "label": m["label"], "name": typ, "type": typ,
                "text": text, "chars": len(text), "dynamic": True,
                "inject": bool(m["enabled"]) and bool(inject_text),
                "inject_text": inject_text,
                "framed": [r["name"] for r in framed_rows],
                "sources": [r["name"] for r in dyn_rows]}

    def _sysmem_part(self, kind, m, source_rows):
        return self._sysseg_part(kind, m, source_rows, "memory", "system_memory")

    def _systime_part(self, kind, m, source_rows):
        return self._sysseg_part(kind, m, source_rows, "time", "system_time")

    def _sysdyn_part(self, kind, m, source_rows):
        """用户 m10297 图1：系统动态段这一格的正文——开着进 parts，关着进 inactive，算法只有这一份。"""
        # 用户 m03879：框架自己拼在 system 末尾的动态段（会话信息 / 聊天环境 / 记忆 / 时间）
        # 单独留一格给他看：正文照抄本轮的动态段，但不再往 system 塞（它会跟框架的重复）。
        dyn_rows = [r for r in source_rows
                    if r.get("location") == "dynamic" and str(r.get("text") or "").strip()
                    and str(r.get("name") or "") not in NOISY_NAMES]
        # 用户 m06046 图2/图4：回复侧这些内容框架自己会搬到本轮消息末尾
        # （dynamic_prompt_position / memory_prompt_position 都是 latest_user），插件再抄一遍
        # 就等于同一段发两遍——真机请求里「## 核心记忆 / ## 时间信息」确实出现了两次。
        # 所以回复侧只标注「框架已注入」，不重复拼；决策侧是插件自己造的请求，
        # 没有框架兜底，照旧真注入（那才是决策能看到的现场信息）。
        framed_rows, inject_rows = [], list(dyn_rows)
        if kind == "reply":
            framed_rows = [r for r in dyn_rows if self._framed_dynamic(r)]
            inject_rows = [r for r in dyn_rows if not self._framed_dynamic(r)]
        # 用户 m06428 图2：这一格原来显示 0 字、点开空白，可请求里明明有记忆 / 时间——
        # 正文要照实写出来（框架自己搬走的那几段也是本段的来源），只是 inject_text
        # 才排除它们，免得同一段真发两遍。
        text = _tidy_blanks("\n\n".join(r["text"] for r in framed_rows + inject_rows))
        inject_text = _tidy_blanks("\n\n".join(r["text"] for r in inject_rows))
        # 用户 m05691：这一段默认不开启；勾上就把这些内容拼到本轮消息最下面（跟回复页
        # 的动态段一个位置），排在格式强化之后——它是这一轮真正该看的现场信息。
        return {"id": m["id"], "label": m["label"], "name": "system_dynamic", "type": "system_dynamic",
                "text": text, "chars": len(text), "dynamic": True,
                "inject": bool(m["enabled"]) and bool(inject_text),
                "inject_text": inject_text,
                "framed": [r["name"] for r in framed_rows],
                "sources": [r["name"] for r in dyn_rows]}

    def _dynamic_part(self, m, kind, sid, sample):
        """用户 m02993：动态段是能改的模板，正文拼在本轮 user 消息的最后，不进 system。"""
        template = text = m["content"]
        example = ""
        if kind == "decision":
            from .decision_phase import DECISION_FORMAT_HARD, render_decision_format
            template = text or DECISION_FORMAT_HARD
            text, example = render_decision_format(template, bot_name(self.plugin, sid))
        elif kind == "reply" and not text and not any(
                item["module"]["id"] == m["id"] for item in PROMPT_ADDITIONS.get(kind, ())):
            text = DYNAMIC_TEMPLATE_DEFAULT
        # 用户 m10297 图1：关掉启用时 inject 也要跟着假，否则关掉的模板照样拼进 user 末尾。
        part = {"id": m["id"], "label": m["label"], "name": "dynamic", "type": "dynamic",
                "text": text, "chars": len(text), "dynamic": True, "inject": bool(m["enabled"])}
        if sample and example:
            # 编辑区始终拿模板（包括空正文回退），只读示例与实际请求共用同一份 JSON。
            part["display_text"] = template
            if part["inject"]:
                part["decision_example"] = example
        return part

    def _module_part(self, m, sid, context, kind, sample):
        """Render the registered body in its declared request layer."""
        key = str(m.get("key") or "")
        if key == "summary_task":
            sid = (context or {}).get("summary_task_sid", sid)
        reg = getattr(self.plugin, "prompt_modules", None)
        system = False
        text = ""
        if reg is not None and key:
            try:
                system = reg.location(key) == "system"
                if reg.supports(key, kind):
                    ctx = {"sid": sid, "kind": kind, "sample": bool(sample),
                           "enabled": bool(m.get("enabled", True)), "request": (context or {}).get("request")}
                    if key == PRESET_LIST_MODULE:
                        policy = ((context or {}).get("subagent_policy")
                                  or (context or {}).get("reply_tool_policy") or {})
                        # 用户 m11792：页面勾选存在 prompt_subagents.json，跟布局里的排除项合并。
                        merged = list(dict.fromkeys(
                            list(excluded_preset_ids(m.get("excluded_presets")))
                            + self.subagent_excluded(kind)))
                        ctx.update(subagent_choices=policy.get("presets", ()),
                                   excluded_presets=merged)
                    text = reg.render(key, ctx)
            except Exception:
                logger.exception("[multi-decision] 提示词模块 %s 渲染失败，这一段跳过", key)
                text = ""
        text = str(text or "")
        part = {"id": m["id"], "label": m["label"], "name": key or "module",
                "type": "module", "text": text, "chars": len(text),
                "dynamic": not system,
                "inject": not system and bool(m.get("enabled", True)) and bool(text),
                "inject_text": "" if system else text,
                # 用户 m26574：预览时补出来给页面看的正文，真发请求不注入这一段。
                "sample_only": bool(sample) and bool(text)}
        if system:
            part["location"] = "system"
        return part

    def _plugin_texts(self, sid, context=None):
        """用户 m21698：记忆插件追加的两段正文——固定说明 + 每轮都变的上下文。

        真实请求里由 apply_reply 从这一轮的 tools 段现摘传进来；预览时读上一轮抓到的素材。
        """
        ctx = context or {}
        static, dynamic = ctx.get("plugin_memory"), ctx.get("plugin_memory_ctx")
        if static is None and dynamic is None:
            static, dynamic = self._split_tools_extra(self._captured_tools_extra(sid))
        return str(static or ""), str(dynamic or "")

    def _plugin_part(self, m, sid, context=None):
        """记忆插件那两段的 part：固定说明进 system，本轮上下文进动态段。

        用户 m23028：抓不到真实正文时用默认模板顶位，卡片不再空成 0 字；这时 part 带
        sample_only=True，apply_reply 会跳过它，真发请求不会注入默认模板。
        """
        static, dynamic = self._plugin_texts(sid, context)
        typ = str(m.get("type") or "")
        live = dynamic if typ == "plugin_memory_ctx" else static
        default = PLUGIN_MEMORY_CTX_DEFAULT if typ == "plugin_memory_ctx" else PLUGIN_MEMORY_DEFAULT
        text = str(live or default)
        part = {"id": m["id"], "label": m["label"], "name": typ, "type": typ,
                "text": text, "chars": len(text), "sample_only": not bool(live)}
        if typ == "plugin_memory_ctx":
            part["dynamic"] = True
            part["inject"] = bool(m.get("enabled", True)) and bool(live)
            part["inject_text"] = str(live or "")
        return part

    def _plugin_seg_part(self, m, sid, context=None, kind=""):
        """用户 m20722：别的插件注入的段——正文原样放回，这里只决定它放在哪（实现在 state/plugin_seg_cards.py）。"""
        return self.plugin_seg_cards.part(m, sid, context, kind)

    def _placeholder_rows(self, sid, context, by_name):
        """用户 m3284：占位符要看的「这一刻某个占位符会变成什么」。

        取的是真实请求里 fill_tokens 用的同一个 _token_value，所以页面上看到的就是
        模型收到的那份；by_name 为空（单段文本装配）时只留不依赖框架段的几项。
        2026-11-21（J）：不再按决策 / JEV / 回复分侧取值，统一按回复链算——三条链里
        只有工具说明不同，其余几段本来就跟链无关。
        """
        ctx = dict(context or {})
        try:
            if not ctx.get("reply_tool_policy"):
                ctx["tools"] = self._reply_tools_text(sid)
        except Exception:
            logger.debug("[multi-decision] 取回复链工具说明失败，占位符按原上下文", exc_info=True)
        out = []
        for tok, label, aliases, hint in PLACEHOLDER_SPECS:
            try:
                text = self._token_value(tok, "reply", sid, ctx, by_name or {})
            except Exception:
                logger.debug("[multi-decision] 取占位符 %s 失败", tok, exc_info=True)
                text = ""
            text = str(text or "")
            out.append({"token": tok, "label": label, "aliases": list(aliases),
                        "hint": hint, "text": text, "chars": len(text)})
        return out

    def _render(self, kind, sid, layout, context, rows=None, sample=False,
                with_placeholders=False, with_inactive=False):
        layout = normalize_layout(layout, kind)
        # 自检告警只影响无法识别的原生格式，不改用户布局，也不恢复整段。
        task_sid = (context or {}).get("summary_task_sid", sid)
        hidden = self.hidden_modules(kind, task_sid)
        timing_module = (kind in ("reply", "decision") and kind == summary_task_kind(self.plugin, task_sid)
                         and "summary_task" not in hidden)
        if layout["mode"] == "text":
            txt = layout["text"]
            parts = [{"id": "full-text", "label": "单段文本", "type": "text", "name": "custom_system", "text": txt, "chars": len(txt)}] if txt else []
            if timing_module:
                task = module("module-summary_task", "module", "智能裁切任务", "summary_task")
                part = self._module_part(task, sid, context, kind, sample)
                if part["text"]:
                    parts.append(part)
            return {"ok": True, "system": txt, "parts": parts, "chars": len(txt), "warnings": [],
                    "inactive": [],
                    "disabled_parts": [],
                    "all_parts": (list(parts) if with_inactive else []),
                    "placeholders": (self._placeholder_rows(sid, context, {})
                                     if with_placeholders else []),
                    "source": "同源单段装配"}
        source_rows = self._keyed(rows) if rows is not None else self._base_rows(sid, sample)
        by_name = {row["key"]: row for row in source_rows}
        for row in source_rows:
            if row["name"] not in by_name:
                by_name[row["name"]] = dict(row, text="".join(r["text"] for r in source_rows if r["name"] == row["name"]))
        # 用户 m3284：占位符要看的「这一刻某个占位符会变成什么」，跟真实请求用同一个取值函数。
        # 2026-11-21（J）：只有设置页要这份清单，真实请求不算——省掉每轮一次回复链工具说明。
        placeholders = self._placeholder_rows(sid, context, by_name) if with_placeholders else []
        parts, warnings, inactive = [], [], []
        disabled_parts, display_parts = [], []
        providers = context.get("disabled_providers", {})
        format_disabled = _disabled_format_tags(layout, providers) if kind == "reply" else None
        references = None
        elements = context.get("preview_supported_elements") if sample and kind == "reply" else None
        unsupported = {part for part, tags in _FORMAT_TAG_GROUPS if elements is not None
                       and part != "text" and set(tags).isdisjoint(elements)
                       and not (part == "sticker_plus" and "sticker" in elements)}
        if format_disabled is not None and unsupported:
            format_disabled |= frozenset(tag for tag, part in _FORMAT_TAG_TO_PART.items() if part in unsupported)
        format_values = context.get("format_tags")
        if format_values is None:
            format_values = self._cached_preview_tags(context.get("format_scope") or sid) or {}
        if kind == "reply" and sample:
            row = by_name.get("format", {})
            preview_whole = context.get("preview_format")
            if preview_whole is None:
                preview_whole = self._format_preview_text(context.get("format_scope") or sid,
                                                          row.get("text", ""), tag_values=format_values or None)
            known = row.get("format_known", bool(format_values) or elements is not None)
            formats = context.get("plugin_formats") or getattr(format_values, "formats", None)
            preview_parts = self._selected_format(preview_whole, format_disabled, live=known,
                                                  formats=formats, layout=layout) or {}

        def emit(part):
            # 用户 m25676：预览可以额外带上未启用的块；真实请求仍只走 parts。
            if target is disabled_parts:
                part = dict(part, inactive=True)
            if with_inactive:
                target.append(dict(part, _mi=mi))
            else:
                target.append(part)

        plugin_formats = {f.key: f for f in context.get("plugin_formats", ())}
        emitted_formats = set()
        for mi, m in enumerate(layout["modules"]):
            # Hide before inactive previews are built; keep the saved module and its text intact.
            if kind == "decision" and m["type"] == "final_hint" and not context.get("decision_hint_available"):
                continue
            if m["type"] == "module":
                if m["key"] in hidden:
                    continue
                if timing_module and m["key"] == "summary_task":
                    if any(p.get("name") == "summary_task" for p in parts):
                        continue
                    m = dict(m, enabled=True)
            target = parts
            # 用户 m06721 图1：关掉「启用」的段一律不进预览，系统动态段也不例外——
            # 以前为了让卡片能看见内容，这一格关着也照常渲染，结果开关关了右边还留着整段字。
            # 用户 m10297 图1：可关掉之后左边卡片又变成「0 字 / 空白」——这两格（系统动态段 /
            # 动态段）本来就是「给你看这一轮会收到什么」的展示位，所以另记一份 inactive：
            # 不注入、不进右侧预览拼接，但卡片照实显示它的字数与正文。
            provider_off = m["type"] == "framework" and m["key"].split("#")[0] in providers
            if provider_off:
                m = dict(m, enabled=False)  # Effective state only; the user's checkbox survives reload.
            if not m["enabled"]:
                part = None
                if m["type"] == "system_memory":
                    part = self._sysmem_part(kind, m, source_rows)
                elif m["type"] == "system_time":
                    part = self._systime_part(kind, m, source_rows)
                elif m["type"] == "system_dynamic":
                    part = self._sysdyn_part(kind, m, source_rows)
                elif m["type"] == "dynamic":
                    part = self._dynamic_part(m, kind, sid, sample)
                elif m["type"] in ("plugin_memory", "plugin_memory_ctx"):
                    part = self._plugin_part(m, sid, context)
                elif m["type"] == "module":
                    part = self._module_part(m, sid, context, kind, sample)
                elif m["type"] == "plugin_seg":
                    if kind == "jev":
                        continue
                    part = self._plugin_seg_part(m, sid, context, kind)
                if part is not None:
                    inactive.append(part)
                    if with_inactive:
                        target = disabled_parts
                        emit(dict(part, inactive=True))
                    continue
                # 用户 m25676：文本/自定义/框架等块关掉后以前不生成预览，
                # 现在开启「预览未启用」时也按原位置生成，正文只进 disabled_parts。
                if not with_inactive:
                    continue
                target = disabled_parts
            typ, key, text = m["type"], m["key"], ""
            # Old layouts could reference the host slot directly. Do not rewrite the saved layout.
            if typ == "framework" and seg_key(key) == "tools" and context.get("tools"):
                typ, key = "tools", ""
            sticker_provider_id = 0
            pre_text = ""
            if typ == "text":
                text = m["content"]
            elif typ == "custom":
                text = self.template_text(key)
                pre_text = text  # 占位符原文：下面编辑框要按它换回 {{sticker_list}}
                if re.search(r"\{\{\s*(?:message_types|root_tags|sticker_list)\s*\}\}", text or ""):
                    # 用户 m16663：自定义模板里的占位符请求时现填，预览也按这一刻的清单填；
                    # 左边卡片正文由下面的 _sticker_display_text 换回占位符。
                    text = self._fill_tag_values(
                        text, preview=sample,
                        tags=format_values)
                if not text:
                    warnings.append(m["label"] + "指向的自定义模板已被删除，这一段不注入")
                    continue
            elif typ == "decision_prompt":
                from .decision_phase import DEFAULT_DECISION_PROMPT
                text = "【判断规则】\n" + (context["opt"].prompt or DEFAULT_DECISION_PROMPT).strip()
            elif typ == "decision_format":
                # 用户图3：输出规则独立成块，不再混在决策词里。
                from .decision_phase import DEFAULT_DECISION_FORMAT
                text = DEFAULT_DECISION_FORMAT
            elif typ == "identity":
                # 用户 m02993 图3：两边的身份段本来就是同一份文件，取同一处正文。
                # 用户 m10789：优先插件现拼的那份（昵称 / 外号 / 管理员都在），没有才退框架原文。
                text = self.identity_text(sid, sample, kind=kind)
                if not text:
                    text = next((r["text"] for _k, r in by_name.items()
                                 if seg_key(r["name"]) == "accounts"), "")
                    if kind in ("decision", "jev"):
                        text = self._as_env_text(text)
                if kind in ("decision", "jev") and (not m.get("label") or m.get("label") == "你的身份"):
                    m = dict(m, label="环境信息")
            elif typ == "persona":
                # 用户 m02159 图3：角色扮演段只认「人格文件」。决策不选就留空；回复不选就沿用
                # 框架给的那一段原身（保持和以前一样，不凭空造人设）。
                if key:
                    text = (context.get("personas") or {}).get(key, "")
                    if not text:
                        warnings.append(m["label"] + "指向的人格文件读不到，这一段不注入")
                        continue
                    # v4.84（用户 m09179 第 4 条）：人格正文不再加「【人设】」抬头，
                    # 人设文件自己就有标题，多这一行只是噪音。
                elif kind in ("decision", "jev"):
                    # 用户 m06706：JEV 页跟决策页一样，不选人格就留空，不凭空造人设。
                    text = context.get("persona", "")
                else:
                    text = next((r["text"] for _k, r in by_name.items() if seg_key(r["name"]) == "persona"), "")
            elif typ == "tools":
                # R54（G2）：单个 tools 段直接输出完整合并正文（调用规则 + 工具说明），
                # 与 {{tools}} 用同一份 context["tools"]，决策 / 回复口径一致。
                if "tools" in context:
                    text = str(context.get("tools") or "")
                else:
                    rules_source = context.get("tool_calls")
                    text = self._tools_text_or_empty(rules_source or "")
                    if not text and "tool_calls" not in context:
                        text = self._tools_text_or_empty(
                            next((r["text"] for _k, r in by_name.items() if seg_key(r["name"]) == "tools"), ""))
                if not text.strip() and kind == "reply" and not sample and (context or {}).get("request") is not None:
                    text = "\n"  # Leave the enabled slot for the final host ToolSet.
            elif typ == "tools_advice":
                # 只可能来自未经 normalize_layout 的旧内存稿；已迁移的布局不会走到这里。
                # 新代码不再生成独立工具说明段，合并后的正文在 tools 段与 {{tools}}。
                continue
            elif typ == "framework" and kind == "decision":
                item = plugin_formats.get(key)
                if item is None:
                    continue
                m = dict(m, label=item.card_label)
                text = item.body
                # A pasted tag, a legacy name match or a different provider is descriptive only.
                if (m["enabled"] and key == "format:sticker_plus" and item.projected_plus
                        and decision_sticker_ready(getattr(self.plugin, "ctx", None), item.instance_id)):
                    from .decision_phase import DECISION_STICKER_RULE
                    text += "\n\n" + DECISION_STICKER_RULE
                    sticker_provider_id = item.instance_id
            elif typ == "framework":
                suffix = format_part_suffix(key)
                if suffix == "sticker_plus" or PLUGIN_SUFFIX.fullmatch(suffix):
                    if sample and (suffix in unsupported or not preview_parts.get(suffix)):
                        continue
                    if m["enabled"]:
                        if suffix in emitted_formats:
                            continue
                        emitted_formats.add(suffix)
                if format_disabled is not None and seg_key(key.split("#")[0]) == "format":
                    continue  # A leftover whole card cannot bypass a split layout.
                if kind == "reply" and (suffix or key == "format") and "format_parts" in context:
                    text = ((context["format_parts"] or {}).get(suffix, "") if suffix
                            else context["format_whole"])
                    if suffix and not text.strip():
                        # 其它钩子还可能新增标签。只为已开启的块留空位，末钩子会移除空位。
                        if context.get("late_format"):
                            emit({"id": m["id"], "name": key, "text": "", "chars": 0, "type": typ,
                                  "label": m["label"]})
                        continue
                elif sample and kind == "reply":
                    text = by_name.get(key, {}).get("text", "")
                    if key == "format":
                        text = preview_whole
                    elif suffix:
                        text = preview_parts.get(suffix, "")
                else:
                    text = self._defaults_text(key)
                    if not text:
                        text = (format_part_text(by_name.get("format", {}).get("text", ""), suffix,
                                                 allow_missing=True)
                                if suffix else by_name.get(key, {}).get("text", ""))
                if kind == "reply" and sample and suffix and (provider_off or suffix in unsupported or not text.strip()):
                    if with_inactive:
                        # Never feed reference descriptions back into active parts or the tag cache.
                        if references is None:
                            from .request_tool_catalog import native_format_references
                            references = native_format_references(getattr(self.plugin, "ctx", None),
                                                                  context.get("format_scope", ""))
                        status = "provider_disabled" if provider_off else (
                            "unsupported" if suffix in unsupported else "unavailable")
                        description = "\n".join(text for name, text in references.items()
                                                if _FORMAT_TAG_TO_PART.get(name) == suffix)
                        shown = description or text
                        inactive_target = disabled_parts if target is disabled_parts else display_parts
                        inactive_target.append({"id": m["id"], "label": m["label"], "name": key,
                                              "type": typ, "text": shown, "chars": len(shown),
                                              "display_only": status, "inactive": True, "_mi": mi})
                    continue
                if kind == "reply" and key == "output":
                    # 用户 m13442 第 4 条：预览里也显示插件接管后的轮数 / 单轮工具数。
                    text = self._rewrite_agent_limits(text, sid)
                if by_name.get(key, {}).get("location") == "dynamic":
                    warnings.append(m["label"] + "保持在动态尾段，不进入固定 system")
                    continue
            elif typ == "realtime_marker":
                # 用户 m02159 图1：实时窗口只是位置说明 + 一段假聊天记录，不进 system。
                emit({"id": m["id"], "label": m["label"], "name": "realtime", "type": typ,
                      "text": m["content"] or REALTIME_NOTE, "chars": 0, "dynamic": True})
                continue
            elif typ == "system_memory":
                emit(self._sysmem_part(kind, m, source_rows))
                continue
            elif typ == "system_time":
                emit(self._systime_part(kind, m, source_rows))
                continue
            elif typ == "system_dynamic":
                # 用户 m10297 图1：算法搬进 _sysdyn_part，跟「关掉启用」时给卡片看的那份共用。
                emit(self._sysdyn_part(kind, m, source_rows))
                continue

            elif typ == "final_hint":
                # 用户 m8xxx：只给预览看的一块——正文由客户端包装在最后一步替换进 messages。
                text = str(m["content"] or FINAL_HINT_DEFAULT)
                if kind == "decision" and not text.strip():
                    text = FINAL_HINT_DEFAULT
                emit({"id": m["id"], "label": m["label"], "name": "final_hint",
                      "type": "final_hint", "text": text, "chars": len(text),
                      "dynamic": True, "inject": False})
                continue
            elif typ == "module":
                part = self._module_part(m, sid, context, kind, sample)
                if part.get("dynamic") or part["text"]:
                    emit(part)
                continue
            elif typ == "dynamic":
                # 用户 m02993：动态段是能改的模板，正文拼在本轮 user 消息的最后，不进 system。
                emit(self._dynamic_part(m, kind, sid, sample))
                continue
            elif typ in ("plugin_memory", "plugin_memory_ctx"):
                # 用户 m21698：记忆插件追加的两段——固定说明进 system（跟在工具说明后面），
                # 本轮上下文是动态段（拼在本轮消息末尾）。正文都从这一轮的 tools 段现摘。
                part = self._plugin_part(m, sid, context)
                if not part["text"]:
                    continue
                emit(part)
                continue
            elif typ == "plugin_seg":
                # 用户 m20722：别的插件注入的段——原样放回，不重造 Prompt。
                # 用户本轮图4：JEV 提示词不注入插件（旧布局有卡也不渲染）。
                if kind == "jev":
                    continue
                part = self._plugin_seg_part(m, sid, context, kind)
                if not part["text"]:
                    continue
                emit(part)
                continue
            if typ in ("text", "custom", "decision_prompt", "decision_format") and text:
                # 用户 m23323：自写文本里可以写 {{persona}} / {{identity}} / {{tools}} /
                # {{memory}} / {{time}} 这类框，请求时按这一轮的真实内容替换。
                pre_text = pre_text or text
                text = self.fill_tokens(text, kind, sid, context, by_name)
            if text == "":
                # 用户 m02159：人格留空、工具没勾都是正常状态（模块上就写着会跳过），不该刷警告。
                if (typ not in BODY_TYPES and typ not in ("persona", "tools", "tools_advice")
                        and not (typ == "framework" and format_part_suffix(key))):
                    warnings.append(m["label"] + "暂缺同会话来源，未借用其它会话或生成替身")
                continue
            name = by_name.get(key, {}).get("name", key) or ({"identity": "accounts", "persona": "persona", "tools": "tools", "tools_advice": "tools_advice"}.get(typ)) or m["id"]
            part = {"id": m["id"], "label": m["label"], "name": name, "type": typ, "text": text, "chars": len(text)}
            if sticker_provider_id and not sample:
                part["_sticker_provider_id"] = sticker_provider_id
            if kind == "reply" and key == "output" and typ == "framework":
                # 用户 m11934：块里显示占位符，预览和真实请求仍是插件当前数字。
                part["display_text"] = _agent_limit_display(text)
            if typ == "tools":
                # 用户 m5472：工具说明抬头里的「最多 N 个」「最多执行 N 轮」在预览里显示成
                # 占位符，真实请求仍然是插件当前数字，跟 output 段同一套口径。
                shown = _tool_limit_display(text)
                if shown != text:
                    part["display_text"] = shown
            if (sample and typ in ("text", "custom")
                    and re.search(r"\{\{\s*sticker_list\s*\}\}", pre_text)):
                # 用户 m16663：自定义模板里存的仍是 {{sticker_list}}；填入当前清单后编辑框要换回
                # 占位符，否则再保存一次就把这一刻的清单烤进模板，以后加表情也不更新了。
                part["display_text"] = _sticker_display_text(
                    text, format_values)
            if typ == "framework" and sample and format_part_suffix(key) == "sticker":
                # 用户 m16663：编辑框显示专用占位符；预览正文仍是这一刻填好的表情清单。
                part["display_text"] = _sticker_display_text(
                    text, format_values)
            if (sample and kind == "reply" and typ == "framework" and format_part_suffix(key) == "rules"
                    and not (format_values.get("root_tags") or "").strip()):
                # 仅在宿主确实留了根标签槽的位置显示占位符。不能猜空行，也不能把
                # 模板中的其它变量、过滤掉的规则或用户修改过的内容带回正文。
                raw = by_name.get("format", {}).get("template", "")
                if re.search(r"\{\{\s*root_tags\s*\}\}", raw):
                    token = _tag_token("root_tags")
                    shown = self._fill_tag_values(raw, preview=False, tags=dict(format_values, root_tags=token))
                    rules = (self._selected_format(shown, format_disabled, live=known) or {}).get("rules", "")
                    if token in rules and rules.replace(token, "").strip("\n") == text:
                        part["display_text"] = rules
            emit(part)
        if timing_module and not any(p.get("name") == "summary_task" for p in parts):
            task = module("module-summary_task", "module", "智能裁切任务", "summary_task")
            part = self._module_part(task, sid, context, kind, sample)
            if part["text"]:
                parts.append(part)
        all_parts = []
        if with_inactive:
            # 用户 m25676：按 layout 原顺序合并启用与未启用块，供右栏「预览未启用」插入原位。
            ordered = sorted(parts + disabled_parts + display_parts, key=lambda p: p.get("_mi", 10 ** 9))
            clean = lambda p: {k: v for k, v in p.items() if k != "_mi"}
            all_parts = [clean(p) for p in ordered]
            parts = [clean(p) for p in parts]
            disabled_parts = [clean(p) for p in disabled_parts]
        # 回复引用已含 Prompt.end；用户自写文本也是精确字串，不在第二处另造分隔符。
        # dynamic_marker 只是位置提示，不参与 system 拼接。
        # 用户 m23323 图3：段与段之间统一留一个空行——以前回复侧是直接首尾相接，
        # 自写文本末尾没带换行时，下一段会黏在上一段最后一行后面。
        # 用户 m15486（G45）：每段首尾的空行先去掉，段间只由下面统一补一个空行。
        chunks = [str(p.get("text") or "").strip("\n").rstrip() for p in parts
                  if not p.get("dynamic") and str(p.get("text") or "").strip()]
        system = "\n\n".join(chunks)
        return {"ok": True, "system": system, "parts": parts, "chars": len(system), "warnings": warnings,
                # 用户 m10297 图1：被「启用」关掉的展示段（系统动态段 / 动态段）放在这里，
                # 只给左边卡片显示字数与正文，不参与 system 拼接、也不进右侧预览。
                "inactive": inactive,
                "disabled_parts": disabled_parts,
                "all_parts": all_parts,
                "placeholders": placeholders,
                "source": self._source_label(sid, sample)}

    def final_hint_text(self, sid="", kind="reply"):
        """用户 m8xxx：这一作用域里「最后一轮提醒」的正文；停用或删掉就返回空、保留框架原文。"""
        try:
            doc, _inherited = self.layout(kind, sid)
        except Exception:
            logger.debug("[multi-decision] 读最后一轮提醒失败（已吞掉）", exc_info=True)
            return ""
        for m in doc.get("modules") or []:
            if m.get("type") != "final_hint":
                continue
            if not m.get("enabled", True):
                return ""
            text = str(m.get("content") or "").strip()
            return text or FINAL_HINT_DEFAULT
        return ""

    def rewrite_final_hint(self, request, sid=""):
        """用户 m8xxx：框架最后一步往 messages 末尾追加 <system_reminder> 收尾提示，换成模块正文。

        位置和 role 都不动，只换正文；模块停用/删除或这不是最后一步时原样放行。
        """
        messages = getattr(request, "messages", None)
        if not messages:
            return False
        last = messages[-1]
        raw = last.get("content") if isinstance(last, dict) else getattr(last, "content", "")
        if not isinstance(raw, str):
            return False
        whole = raw.strip()
        # 只认「整条就是框架收尾提示」的消息：拼装后的用户消息里也会出现
        # <system_reminder>（动态上下文），正文（记忆、聊天记录）里还可能提到
        # 「最后一次模型调用」。以前按子串命中，会把整条用户输入换成提醒——
        # 这一轮的用户消息就丢了（实测触发回复链路 3 次重试全失败）。
        open_tag, close_tag = "<system_reminder>", "</system_reminder>"
        if not whole.startswith(open_tag) or not whole.endswith(close_tag):
            return False
        inner = whole[len(open_tag):-len(close_tag)].strip()
        if open_tag in inner or close_tag in inner:
            return False
        if "final model call" not in inner and "最后一次模型调用" not in inner:
            return False
        if len(inner) > 1200:
            return False
        text = self.final_hint_text(sid)
        if not text:
            return False
        body = text.strip()
        new = body if body.startswith("<system_reminder>") else ("<system_reminder>" + body + "</system_reminder>")
        try:
            if isinstance(last, dict):
                last["content"] = new
            else:
                last.content = new
        except Exception:
            logger.debug("[multi-decision] 替换最后一轮提醒失败（已吞掉）", exc_info=True)
            return False
        logger.info("[multi-decision] 最后一轮提醒已替换：%s 字（sid=%s）", len(body), sid or "-")
        return True

    def append_final_hint(self, request, sid="", rounds=0):
        """用户 m8xxx：最后一次模型调用前，把「最后一轮提醒」的正文交给模型。

        3.3 起的回复链路不再往 messages 里追加框架收尾提示（没有可替换的原文），
        所以由插件自己补一条。这里拿不到步号，用「消息列表指纹」数这是第几步：
        每一步宿主都会往后追加消息，指纹变了才算新的一步；主备模型 failover 重试
        同一份消息时指纹不变，不会多算一步。到了轮数就把正文追加成一条 user 消息，
        返回这条消息——调用方在这次调用结束后必须按对象身份删掉，免得它混进历史。
        """
        try:
            rounds = int(rounds)
        except Exception:
            rounds = 0
        if rounds <= 0:
            return None
        text = self.final_hint_text(sid)
        if not text:
            return None
        messages = getattr(request, "messages", None)
        if not messages:
            return None
        last = messages[-1]
        role = _message_field(last, "role")
        tail = _message_field(last, "content")
        if not isinstance(tail, str):
            tail = str(tail or "")
        key = (len(messages), role, len(tail))
        state = getattr(request, "_mdp_final_hint_state", None)
        if not isinstance(state, dict):
            state = {"key": None, "step": 0}
            try:
                setattr(request, "_mdp_final_hint_state", state)
            except Exception:
                return None
        if state.get("key") != key:
            state["key"] = key
            state["step"] = int(state.get("step") or 0) + 1
        budget = getattr(request, "_mdp_reply_budget", None)
        step = budget["done"] + 1 if budget else int(state.get("step") or 0)
        if step < rounds:
            return None
        body = text.strip()
        content = body if body.startswith("<system_reminder>") else (
            "<system_reminder>" + body + "</system_reminder>")
        # 包装层可能不止一层（别的插件也会包客户端）：这一次调用里已经追加过就不再追加。
        if _message_field(last, "content") == content:
            return None
        try:
            # 跟末条同类型：窗口快照给的是 OpenAIMessage，框架原文里可能还是 dict。
            message = {"role": "user", "content": content} if isinstance(last, dict) else type(last)(
                role="user", content=content)
        except Exception:
            message = {"role": "user", "content": content}
        messages.append(message)
        logger.info("[multi-decision] 最后一轮提醒已追加：%s 字（sid=%s，第 %s/%s 步）",
                    len(content), sid or "-", step, rounds)
        # 用户 m17729：这次注入只在本次调用里存在，不写回宿主历史；轨迹里要能看见，
        # 插在「已经跑完的最后一步」之后，也就是下一轮模型调用之前。
        try:
            tracer = getattr(self.plugin, "tracer", None)
            if tracer is not None:
                tracer.note_injection(sid, body, after=None, rounds=rounds)
        except Exception:
            logger.debug("[multi-decision] 记录最后一轮提醒注入失败（已吞掉）", exc_info=True)
        return message

    def _rewrite_agent_limits(self, text, sid=""):
        """把框架 output 段里烤死的「N 轮」「N 个工具」换成插件接管后的值。

        用户 m13442 第 4 条：这两项以前只能在框架「代理设置」里改，现在归插件管，
        预览必须跟着变，否则设置页看到的和模型收到的是两套数。
        """
        body = str(text or "")
        if not body:
            return body
        try:
            limits = self.plugin.reply_tool_limits(sid) or {}
        except Exception:
            logger.exception("[multi-decision] 读回复工具参数失败，框架原文照旧")
            return body
        loop = int(limits.get("rounds") or 5)
        calls = int(limits.get("calls_per_turn") or 5)
        return _stamp_agent_limits(body, loop, calls)

    def _patch_agent_limits(self, prompts, sid=""):
        """把框架 output 段 Prompt 的轮数 kwargs 换成插件接管后的值。

        用户 m13442 第 4 条：框架这一段是 render_template=True 的 Prompt，轮数在
        BuildRequest 阶段就烤进 kwargs 了；这里改 kwargs，框架在 assemble 阶段渲染时
        用的就是插件的值——不用重造 Prompt，也不会丢掉它自己的 end / persist。
        """
        global _WARNED_PROMPT_KWARGS
        if not compat.has_prompt_kwargs():
            # 框架升级可能把 Prompt.kwargs 拿掉：改不了渲染参数就只能沿用框架值。
            # 每轮回复请求都会走到这里，只提醒一次，免得刷满日志。
            if not _WARNED_PROMPT_KWARGS:
                _WARNED_PROMPT_KWARGS = True
                logger.warning("[multi-decision] 框架 Prompt 不带 kwargs，"
                               "回复轮数/单轮工具数接管失效，将沿用框架值")
            return
        try:
            limits = self.plugin.reply_tool_limits(sid) or {}
        except Exception:
            logger.exception("[multi-decision] 读回复工具参数失败，框架原文照旧")
            return
        loop = int(limits.get("rounds") or 5)
        calls = int(limits.get("calls_per_turn") or 5)
        applied = {}
        for p in prompts or []:
            kw = getattr(p, "kwargs", None)
            if not isinstance(kw, dict):
                continue
            if "max_tool_loop" in kw:
                kw["max_tool_loop"] = loop
                applied["max_tool_loop"] = loop
            if "max_tool_calls_per_turn" in kw:
                kw["max_tool_calls_per_turn"] = calls
                applied["max_tool_calls_per_turn"] = calls
            content = getattr(p, "content", None)
            if isinstance(content, str) and content:
                # 用户 m11934：框架 Prompt 的正文模板也统一加空格，渲染出来的数字两侧才一致。
                p.content = _stamp_agent_limits(content, loop, calls)
        if applied:
            logger.debug("[multi-decision] 回复轮数/单轮工具数已接管：%s",
                         "，".join("%s=%s" % item for item in applied.items()))

    def _source_label(self, sid, sample=False):
        live = self._live.get(normalize_sid(sid))
        if live and live.get("rows"):
            return live.get("source") or "请求时现取"
        return "插件自带文案 + 实时变量（这个会话还没跑过请求）"

    async def assemble_jev(self, sid, opt=None, layout=None, persona=""):
        """用户 m06706：JEV 请求的 instructions 走这一份，跟预览、记录快照同源。"""
        doc = self.layout("jev", sid)[0] if layout is None else layout
        await self.refresh_live(sid)
        return self._render("jev", sid, doc,
                            await self._context(sid, opt, doc, persona=(persona or None)))

    def _decision_tool_context(self, context, sid, doc, picked_tools):
        # Tool descriptions (including preview-only native controls) are not executable.
        actual = {t.name: t for t in picked_tools}
        opt = context["opt"]
        rules = self._tools_text(opt, sid=sid, names=list(actual), actual=actual)
        # v17：工具说明与回复同源，但必须按决策链真正外发的工具名过滤，绝不能借回复名单。
        names = list(dict.fromkeys(
            str(getattr(t, "name", "") or "") for t in (picked_tools or ())
            if str(getattr(t, "name", "") or "")))
        captured = self._tools_appends(sid)
        fallback = ""
        try:
            from .request_tool_catalog import session_tool_advice
            fallback = session_tool_advice(getattr(self.plugin, "ctx", None), names)
        except Exception:
            logger.debug("[multi-decision] 拼决策工具说明失败，这一段按没有说明处理", exc_info=True)
        advice = PromptLayouts._merge_tool_appends(captured or "", fallback, names)
        # 决策侧不显示兜不住的“无归属前言”：只有某个实际启用工具确实命中说明块时才保留。
        active = set(names)
        hit = False
        if active:
            for text in (captured or "", fallback or ""):
                try:
                    _, blocks = PromptLayouts._split_tool_appends(text)
                    hit = hit or any(name in active and block for name, block in blocks)
                except Exception:
                    pass
        context["tool_advice"] = advice if active and hit else ""
        # R54（G2）：决策的 {{tools}} / tools 段与回复同口径：规则 + 说明合成一份正文。
        context["tools"] = "\n\n".join(p for p in (rules, context["tool_advice"]) if p)
        switches = [m.get("enabled", True) for m in doc.get("modules", ()) if m.get("type") == "tools"]
        context["decision_hint_available"] = (
            getattr(opt, "tool_rounds", 0) > 0 and (not switches or any(switches))
            and any(callable(getattr(t, "execute", None)) for t in actual.values()))

    async def assemble_decision(self, sid, opt=None, layout=None, *, picked_tools=None, raw_sid=""):
        doc = self.layout("decision", sid)[0] if layout is None else layout
        # 用户 m10789：决策请求没有框架现成的 system 可用，也在这一刻现造，不读上一轮快照。
        await self.refresh_live(sid)
        context = await self._context(sid, opt, doc)
        raw = raw_sid or ""
        if not raw:
            try:
                from .request_tool_catalog import resolve_scope
                raw = await resolve_scope(getattr(self.plugin, "ctx", None), sid)
            except Exception:
                raw = ""
        context["subagent_policy"] = await self.subagent_policy_for(raw)
        if picked_tools is None:
            from .request_tool_catalog import decision_tools
            picked_tools = await decision_tools(self.plugin.decision_phase, getattr(context["opt"], "tools", ()), sid, raw)
        self._decision_tool_context(context, sid, doc, picked_tools)
        if doc.get("mode") == "modules" and any(
                m.get("type") == "framework" and m.get("enabled") and _plugin_format_key(m.get("key"))
                for m in doc.get("modules", ())):
            _, tags, _ = await self._format_projection(getattr(self.plugin, "ctx", None), raw)
            context["plugin_formats"] = getattr(tags, "formats", ())
        return self._render("decision", sid, doc, context)

    def preview_reply(self, sid="", layout=None):
        doc = self.layout("reply", sid)[0] if layout is None else layout
        doc = self._with_sticker_plus(normalize_layout(doc, "reply"))
        tool_parts = self._reply_tools_parts(sid)
        context = {"tools": tool_parts["text"], "tool_calls": tool_parts["rules"],
                   "tool_advice": tool_parts["advice"], "format_scope": sid,
                   "disabled_providers": disabled_format_providers(getattr(self.plugin, "ctx", None))}
        try:
            from core.tag import tag_registry
            from .request_tool_catalog import supported_elements
            ctx = getattr(self.plugin, "ctx", None)
            observed = self._format_observed.get(sid, ()) if supported_elements(ctx, sid) is not None else ()
            registered = (*tag_registry.get_all(), *tag_registry.get_all_root())
            values = tag_values(ctx, tag_registry, registered, observed)
            formats = getattr(values, "formats", ())
            context["plugin_formats"] = formats
            doc = self._with_plugin_formats(doc, formats)
        except (ImportError, AttributeError, TypeError):
            logger.debug("No synchronous plugin format projection available", exc_info=True)
        return dict(self._render("reply", sid, doc, context, sample=True), sid=sid)

    async def prefetch_personas(self, sid="", layout=None):
        """用户 m23323 图2：真实回复这一路是同步装配，人格正文没预热就整段丢弃。
        所以装配之前先 await 一遍，把正文塞进缓存，装配时 persona_text_now 才读得到。"""
        doc = self.layout("reply", sid)[0] if layout is None else layout
        phase = getattr(self.plugin, "decision_phase", None)
        if phase is None:
            return {}
        keys = [str(m.get("key") or "") for m in (doc.get("modules") or [])
                if m.get("type") == "persona" and str(m.get("key") or "")]
        got = {}
        cached = getattr(phase, "_persona_cache", None) or {}
        for k in keys:
            if cached.get(k):
                got[k] = cached[k]
                continue
            body = ""
            try:
                body = await phase.persona_text(k)
            except Exception:
                logger.exception("[multi-decision] 预取人格失败：%s", k)
            if body:
                got[k] = body
        self._personas_pre.setdefault(normalize_sid(sid), {}).update(got)
        if len(self._personas_pre) > 64:
            self._personas_pre.pop(next(iter(self._personas_pre)))
        return got
    def _tools_appends(self, sid):
        """取本轮重建前宿主 tools 段里追加的整段原文。

        用户 m46881：不按工具名做白名单，也不改写内容；只摘掉标题和记忆插件
        的 memory_add 段（后者由 plugin_memory 模块单独接回）。没有重建前
        原段时返回 None，由调用方退回已知会话工具说明。
        """
        src = self._sources.get(normalize_sid(sid)) or {}
        if "框架请求" not in str(src.get("source") or ""):
            return None
        rows = [r for r in (src.get("rows") or []) if str(r.get("name") or "") == "tools"]
        if not rows:
            return None
        body = "\n".join(str(r.get("text") or "") for r in rows)
        return self._tools_appends_text(body)

    @staticmethod
    def _tools_appends_text(text):
        """去掉 tools 标题与 memory_add 段，保留其余原样追加。"""
        body = str(text or "")
        lines = body.splitlines()
        while lines and not lines[0].strip():
            lines.pop(0)
        if lines and lines[0].lstrip().startswith("## Tools 说明"):
            lines.pop(0)
        body = _LEGACY_TOOL_LIST.sub("", "\n".join(lines).strip(), count=1).strip()
        if not body:
            return ""
        starts = [i for m in ("使用 memory_add", "Use memory_add") if (i := body.find(m)) >= 0]
        if starts:
            start = min(starts)
            rest = body[start:]
            nxt = re.search(r"\n(?=###\s+\S+\s+工具说明)", rest)
            body = (body[:start] + (rest[nxt.start():] if nxt else "")).strip()
        return body

    _TOOL_APPEND_HEAD = re.compile(r"(?m)^###\s+(\S+)\s+工具说明\s*$")

    @classmethod
    def _split_tool_appends(cls, text):
        """把追加段拆成「无归属的前言」和逐个「工具名 → 整块」的说明。"""
        body = str(text or "").strip()
        if not body:
            return "", []
        heads = list(cls._TOOL_APPEND_HEAD.finditer(body))
        if not heads:
            return body, []
        prefix = body[:heads[0].start()].strip()
        blocks = []
        for index, head in enumerate(heads):
            end = heads[index + 1].start() if index + 1 < len(heads) else len(body)
            blocks.append((head.group(1), body[head.start():end].strip()))
        return prefix, blocks

    @classmethod
    def _merge_tool_appends(cls, captured, fallback, active_names):
        """只留启用工具的追加说明；原段没有的，用宿主原版补齐。"""
        active = {str(name).strip() for name in (active_names or ()) if str(name).strip()}
        prefix_c, blocks_c = cls._split_tool_appends(captured)
        prefix_f, blocks_f = cls._split_tool_appends(fallback)
        merged, seen = [], set()
        for name, block in blocks_c + blocks_f:
            if name in active and name not in seen and block:
                merged.append(block)
                seen.add(name)
        parts = [part for part in [prefix_c or prefix_f] + merged if part]
        return "\n\n".join(parts).strip()

    @staticmethod
    def _tools_extra_text(text):
        """从一段 tools 正文里摘出记忆插件追加的部分（「使用 memory_add …」之后）。"""
        body = str(text or "")
        for marker in ("使用 memory_add", "Use memory_add"):
            idx = body.find(marker)
            if idx >= 0:
                return body[idx:].strip()
        return ""

    @classmethod
    def _tools_extra(cls, prompts):
        """框架 tools 段里被记忆插件追加的使用说明 + sources 上下文。

        用户 m20353：多决策重建 tools 段时整段替换，把记忆插件追加的说明和上下文丢了。
        这里只摘「使用 memory_add …」之后的部分，拼回插件自己渲染的清单后面。
        """
        for p in prompts or []:
            got = cls._tools_extra_text(getattr(p, "content", ""))
            if got:
                return got
        return ""

    @staticmethod
    def _split_tools_extra(text):
        """把记忆插件追加的那段拆成「固定说明」和「每轮都变的上下文」。

        用户 m20823 第 6 条：说明是固定的，留在 system 的工具段里还能吃缓存；
        后面那串 {"persona_id": …, "sources": […]} 每轮都变，留在 system 里等于每轮都掉命中，
        所以拆出来跟动态段一起拼到本轮消息末尾。
        """
        body = str(text or "").strip()
        if not body:
            return "", ""
        idx = body.rfind('{"persona_id"')
        if idx < 0:
            return body, ""
        return body[:idx].rstrip(), body[idx:].strip()

    def _tight_prompts(self, prompts):
        """用户 m26166：框架原段的正文自带换行，Prompt.end 默认又补一个换行，
        拼起来模块之间就多出空行。这里把每段收成「正文 + 恰好一个空行」，
        真实请求里模块之间就只有一个空行，跟预览一致。

        就地改，不复制：框架的 Prompt 是每轮现造的（get_agent_prompt），改它不影响
        别的请求；复制会换掉对象身份，提示词页「框架原段原样保留」的契约（对象本身、
        kwargs、render_template）就断了。归一化幂等，重试链路反复套也不会叠空行。"""
        for p in prompts:
            text = str(getattr(p, "content", "") or "")
            if not text.strip():
                continue
            try:
                p.content = text.rstrip() + "\n\n"
                p.end = ""
            except Exception:
                continue
        return prompts

    @staticmethod
    def _own_prompt_ids(request):
        """本插件自己在本次请求上创建的 Prompt 对象身份（用于插件注入段认主跳过）。"""
        ids = getattr(request, "_mdp_own_prompt_ids", None)
        if isinstance(ids, set):
            return ids
        ids = set()
        try:
            request._mdp_own_prompt_ids = ids
        except Exception:
            return None
        return ids

    @classmethod
    def _remember_own_prompt(cls, request, prompt):
        ids = cls._own_prompt_ids(request)
        if ids is not None and prompt is not None:
            ids.add(id(prompt))
        return prompt

    def finalize_reply_tool_text(self, request, sid, final, withheld):
        """Update only managed tool text; preserve user-authored modules and position."""
        from .request_tool_catalog import without_tool_references

        prompts = getattr(request, "system_prompt", None)
        if not isinstance(prompts, list):
            return
        policy = {"names": tuple(final), "selected": tuple(final), "excluded": frozenset(),
                  "native": (), "actual": final}
        parts = self._reply_tools_parts(sid, policy=policy, withheld=withheld)
        rules, advice, text = parts["rules"], parts["advice"], parts["text"]
        old = str(getattr(request, "_mdp_generated_tool_text", "") or "").strip()
        old_rules = str(getattr(request, "_mdp_generated_tool_rules", "") or "").strip()
        old_advice = str(getattr(request, "_mdp_generated_tool_advice", "") or "").strip()
        out = []
        wrote = False
        for prompt in prompts:
            name = str(getattr(prompt, "name", "") or "")
            body = str(getattr(prompt, "content", "") or "")
            if name == "tools_advice":
                # 旧版本留下的独立工具说明段：合并正文现在只放在 tools 段里，
                # 这里一并移除，避免同一段说明出现两次。
                continue
            elif seg_key(name) == "tools":
                extra = self._split_tools_extra(self._tools_extra_text(body))[0]
                extra = without_tool_references(extra, withheld)
                new = "\n\n".join(p for p in (text, extra) if p)
                if new:
                    prompt.content, prompt.end = _pad_seg(new), ""
                    out.append(prompt)
                    wrote = True
                    self._remember_own_prompt(request, prompt)
                continue
            elif old and old in body:
                prompt.content = body.replace(old, text)
            elif old_rules and old_rules in body:
                prompt.content = body.replace(old_rules, text)
            elif old_advice and old_advice in body:
                prompt.content = body.replace(old_advice, advice)
            out.append(prompt)
        if not wrote and str(text or "").strip():
            from .reply_prompt import Prompt
            late = Prompt(_pad_seg(text), name="tools", source="system",
                          persist=False, render_template=False, end="")
            out.append(self._remember_own_prompt(request, late))
        request.system_prompt = out
        request._mdp_generated_tool_text = text
        request._mdp_generated_tool_rules = rules
        request._mdp_generated_tool_advice = advice

    def finalize_reply_format(self, request, sid, tag_set):
        """末钩子：只替换自己建的原生卡片，保留其它插件追加的对象和用户顺序。"""
        plan = getattr(request, "_mdp_format_plan", None)
        if not plan:
            return
        source, disabled, slots, doc = plan
        tags = self.remember_tag_set(tag_set, sid=getattr(request, "_mdp_format_scope", "") or sid)
        initial = request._mdp_format_tags
        providers = disabled_format_providers(getattr(self.plugin, "ctx", None))
        # A provider can stop between the initial and final hooks, even if TagSet is unchanged.
        vetoed = {format_part_suffix(key) for key in providers}
        stopped = vetoed.difference(disabled)
        if stopped:
            disabled = disabled | stopped
            if tags is None:
                tags = initial
        formats = getattr(tags, "formats", ())
        if stopped or (tags is not None and (tags != initial or formats != getattr(initial, "formats", ()))):
            body = self._render_format_prompt(source, tags)
            self._check_format_template(body, "发送前复核", source.content, sid=sid)
            updated = self._with_plugin_formats(doc, formats)
            parts = self._format_request_parts({"format": [source]}, tags, disabled=disabled, layout=updated) or {}
            for prompt, suffix in slots:
                text = "" if FORMAT_PART_PREFIX + suffix in providers else parts.get(suffix, "")
                prompt.content = _pad_seg(text) if text else ""
            # First sighting in a later hook: insert only new cards. Reassembling
            # the entire request would discard other hooks' edits and additions.
            if len(updated["modules"]) > len(doc["modules"]):
                from .reply_prompt import Prompt
                output = request.system_prompt
                positions = {id(p): i for i, p in enumerate(output)}
                placed = {suffix: positions[id(p)] for p, suffix in slots if id(p) in positions}
                at = min(placed.values(), default=len(output))
                added = 0
                previous = {m["id"] for m in doc["modules"]}
                for m in updated["modules"]:
                    if not m["enabled"] or m["type"] != "framework":
                        continue
                    suffix = format_part_suffix(m["key"])
                    if suffix in placed:
                        at = placed[suffix] + 1 + added
                    elif m["id"] not in previous and parts.get(suffix):
                        output.insert(at, self._remember_own_prompt(request, Prompt(
                            _pad_seg(parts[suffix]), name=m["key"], source="system",
                            persist=False, render_template=False, end="")))
                        at += 1
                        added += 1
            request._mdp_format_tags = tags
        empty = {id(p) for p, _ in slots if not p.content}
        if empty:
            request.system_prompt[:] = [p for p in request.system_prompt if id(p) not in empty]
        request._mdp_format_plan = None

    def apply_reply(self, request, sid=""):
        request._mdp_reply_trim_injected = False
        if not isinstance(getattr(request, "system_prompt", None), list):
            return False
        sid = normalize_sid(sid)
        previous = self._applied.get(sid)
        if previous and previous[0] is request and request.system_prompt is previous[2]:
            request.system_prompt = previous[1]
        # 用户 m12096 图1：空记忆段先摘掉再抓素材，提示词素材视图里也不该留这一行。
        try:
            self._drop_empty_memory_user(request, self._memory_plugin_on())
        except Exception:
            logger.exception("[multi-decision] 摘空记忆段失败（本轮按原样继续）")
        self.capture_reply(request, sid)
        self._note_plugin_segs(request)
        from .reply_prompt import Prompt
        if Prompt is None:
            raise RuntimeError("框架没有 Prompt，不能安全应用模块")
        base = [p for p in request.system_prompt
                if not self.plugin_seg_cards.owns_system(getattr(p, "name", ""))]
        original = {}
        refs = self._keyed([{"name": str(getattr(p, "name", "") or "")} for p in base])
        for p, ref in zip(base, refs):
            original.setdefault(ref["name"], []).append(p)
            if ref["key"] != ref["name"]:
                original[ref["key"]] = [p]
        # Only the current request may supply output tags; never reuse a preview or saved list.
        format_prompts = original.get("format") or []
        native = getattr(request, "_mdp_native_format", None)
        if (native and format_prompts and format_prompts[0] is native[0]
                and not getattr(native[0], "render_template", False)):
            format_prompts = [native[1]]
        format_whole = str(getattr(format_prompts[0], "content", "") or "") if format_prompts else ""
        format_tags = getattr(request, "_mdp_format_tags", None)
        if format_tags is None and format_prompts:
            format_tags = self._prompt_tag_values(format_prompts[0])
        if format_prompts:
            doc, _ = self.layout("reply", sid, format_template=format_whole)
            # A late registration needs a slot too. Empty slots never reach the final request.
            doc = self._with_plugin_formats(self._with_sticker_plus(doc), getattr(format_tags, "formats", ()))
        else:
            doc, _ = self.layout("reply", sid)
        providers = disabled_format_providers(getattr(self.plugin, "ctx", None))
        format_disabled = _disabled_format_tags(doc, providers)
        format_parts = (self._format_request_parts({"format": format_prompts}, format_tags, disabled=format_disabled, layout=doc)
                        if format_disabled is not None else {})
        if format_parts is None:
            logger.warning("[multi-decision] 本轮原生输出格式无法分块；为遵守分块开关，未回退整段")
        slots = []
        late_format = bool(format_prompts and format_disabled is not None and
                           getattr(request, "_mdp_check_late_format", False))
        if late_format:
            request._mdp_format_plan = (format_prompts[0], format_disabled, slots, doc)
        # 真实请求只从本轮对象取原段；绝不用持久化历史素材填补缺失原段。
        # Resolve both sides against live objects before applying layout slots.
        plugin_segs, plugin_segs_user = self.plugin_seg_cards.collect(request)
        personas = {}
        for m in doc["modules"]:
            pname = str(m.get("key") or "") if m.get("type") == "persona" else ""
            if pname:
                personas[pname] = (self.plugin.decision_phase.persona_text_now(pname)
                                   or (self._personas_pre.get(sid) or {}).get(pname, ""))
                if not personas[pname]:
                    # 用户 m23323 图2：真实请求里人设整段丢了，得能在日志里一眼看见是哪一段。
                    logger.warning("[multi-decision] 回复提示词：人格「%s」正文读不到，这一段没有注入", pname)
        policy = getattr(request, "_mdp_native_tool_policy", None)
        tool_parts = self._reply_tools_parts(sid, policy=policy)
        tools_text = tool_parts["text"]
        request._mdp_generated_tool_text = tools_text
        request._mdp_generated_tool_rules = tool_parts["rules"]
        request._mdp_generated_tool_advice = tool_parts["advice"]
        # 用户 m20823 第 6 条：记忆插件追加的那段拆两半——固定说明留在 system 吃缓存，
        # 末尾那串每轮都变的 {"persona_id"…} 跟动态段一起拼到本轮消息末尾。
        extra_static, extra_dyn = self._split_tools_extra(self._tools_extra(original.get("tools", [])))
        # 用户 m21698：这两半现在是布局里的两块（记忆插件注入 / 记忆插件 · 本轮上下文），
        # 位置和启停都归提示词页管；只有布局里没有这两块（单段文本模式）时才按老办法接回去。
        mod_types = {str(m.get("type") or "") for m in doc["modules"]}
        owns_static = "plugin_memory" in mod_types
        owns_dyn = "plugin_memory_ctx" in mod_types
        rendered, output = self._render("reply", sid, doc,
                                        {"personas": personas, "tools": tools_text,
                                         "tool_calls": tool_parts["rules"], "tool_advice": tool_parts["advice"],
                                         "reply_tool_policy": policy, "plugin_memory": extra_static,
                                         "plugin_memory_ctx": extra_dyn,
                                         "plugin_segs": plugin_segs,
                                         "plugin_segs_user": plugin_segs_user,
                                         "disabled_providers": providers,
                                         "late_format": late_format, "format_parts": format_parts,
                                         "format_whole": format_whole,
                                         "format_tags": format_tags or {}, "request": request},
                                        rows=self._rows(request)), []
        for _w in rendered.get("warnings") or []:
            logger.warning("[multi-decision] 回复提示词：%s", _w)
        mods = {m["id"]: m for m in doc["modules"]}
        for p in rendered["parts"]:
            if p.get("sample_only"):
                # 用户 m23028：默认模板只给预览顶位，真发请求时没有真实正文就不注入。
                continue
            if p.get("dynamic"):
                # 用户 m02993：动态段不进 system，下面单独拼到本轮 user 末尾。
                continue
            m = mods.get(p["id"], {})
            key = m.get("key", "") or {"persona": "persona", "tools": "tools", "identity": "accounts"}.get(m.get("type"), "")
            if p.get("type") == "tools":
                # Keep memory advice separate when a layout has its own memory module.
                text = str(p["text"] or "")
                if extra_static and not owns_static:
                    text = (text + "\n\n" + extra_static).strip()
                if not text.strip():
                    # 没勾工具（或只留了空位）：这一段不写空 Prompt，宿主自己的工具表补进来。
                    continue
                output.append(self._remember_own_prompt(request, Prompt(
                    _pad_seg(text), name="tools", source="system", persist=False,
                    render_template=False, end="")))
            elif m.get("type") == "persona" and m.get("key"):
                # 用户 m02159 图3：人格段自选的文件不在框架原段里，必须按新正文重造一段 Prompt。
                output.append(self._remember_own_prompt(request, Prompt(
                    _pad_seg(p["text"]), name="persona", source="system", persist=False,
                    render_template=False, end="")))
            elif m.get("type") == "identity" and str(p.get("text") or "").strip():
                # 用户 m10789：身份段用插件现拼的那份，和预览同一处来源。框架那行更短的
                # 「社交账号信息（Accounts）」顶替掉它的话，预览和真实请求就对不上了。
                output.append(self._remember_own_prompt(request, Prompt(
                    _pad_seg(p["text"]), name="accounts", source="system", persist=False,
                    render_template=False, end="")))
            elif m.get("type") in ("framework", "persona", "tools"):
                if m.get("type") == "framework" and str(key).startswith(FORMAT_PART_PREFIX):
                    # _render used only same-round parts; absent adapter tags are not an error.
                    part = self._remember_own_prompt(request, Prompt(
                        _pad_seg(p["text"]) if p["text"] else "", name=key, source="system",
                        persist=False, render_template=False, end=""))
                    output.append(part)
                    if late_format:
                        slots.append((part, format_part_suffix(key)))
                    continue
                kept = original.get(key, [])
                if m.get("type") == "framework" and key == "output":
                    # 用户 m13442 第 4 条：轮数 / 单轮工具数改由插件接管。
                    self._patch_agent_limits(kept, sid)
                output.extend(self._tight_prompts(kept))  # 用户 m26166：模块之间只留一个空行。
            elif m.get("type") == "module" and p.get("location") == "system":
                output.append(self._remember_own_prompt(request, Prompt(
                    _pad_seg(p["text"]), name=p["name"], source="plugin",
                    persist=False, render_template=False, end="")))
            elif m.get("type") == "plugin_seg":
                # 用户 m20722：别的插件注入的段原样放回——不重造 Prompt，
                # 保留它自己的 render_template / persist / end。
                # 用户 m23037：注入在 user_prompt 里的那批不进 system——它们本来就在 user 里。
                if str(m.get("location") or "") != "user":
                    # 用户 m09986 第 2 条：注入段前面补一行「## 段名」小标题，
                    # 跟框架自己写的「## Tools 说明」一个长相。标题单独一段，
                    # 原段对象照旧原样放回，不动它的 render_template / persist / end。
                    head = str(p.get("heading") or "")
                    # 幂等：同一轮重跑装配时别插第二行（上一段已经是同名同内容的标题就跳过）。
                    prev = output[-1] if output else None
                    if head and not (prev is not None
                                     and str(getattr(prev, "name", "") or "") == "pm-seg-head"
                                     and str(getattr(prev, "content", "") or "") == head):
                        output.append(self._remember_own_prompt(request, Prompt(
                            head, name="pm-seg-head", source="system",
                            persist=False, render_template=False)))
                    output.extend(p.get("passthrough") or [])
            else:
                output.append(self._remember_own_prompt(request, Prompt(
                    _pad_seg(p["text"]), name=p["name"], source="system",
                    persist=False, render_template=False, end="")))
        selected = {p["name"] for p in rendered["parts"]}
        overrides = self._reply_overrides()
        # 用户 m09215：默认记忆插件关着的时候，框架那个「## 核心记忆」空标题别每轮都发出去。
        memory_on = self._memory_plugin_on()
        # Keep the original host prompt if the layout did not generate the rules.
        tools_generated = any(str(p.get("name") or "") == "tools" and str(p.get("text") or "").strip()
                              for p in rendered["parts"])
        for p in base:
            name = str(getattr(p, "name", "") or "")
            if name == "memory" and not memory_on and self._memory_seg_empty(p):
                continue
            if self._dynamic(name) and name not in selected:
                # 旧自定义动态段仍交给框架迁到 user，不把历史动态快照冻结进 system。
                if isinstance(overrides.get(name), str):
                    p = self._remember_own_prompt(request, Prompt(
                        overrides[name], name=name, source="system", persist=False))
                output.append(p)
                continue
            if name == "tools" and not tools_generated:
                output.extend(self._tight_prompts([p]))
                continue
            if name in selected:
                continue
            if self._is_plugin_seg(name):
                # 用户 m20722：建过卡的插件注入段由那张卡管——卡关掉就不注入。
                continue
            if self._framework_name(name):
                # 框架自己的段名按布局走。
                continue
            # 用户 m20722：第一次见到的段名（别的插件注入的）原样保留，不再静默丢掉。
            output.append(p)
        request.system_prompt = output
        self._applied[sid] = (request, base, output)
        # Walk the rendered layout once. User plug-ins carry live Prompt objects,
        # not the saved text samples used by the preview.
        try:
            injected = self._inject_user_dynamic(
                request, extra_dyn if not owns_dyn else "", parts=rendered["parts"],
                off_user=self.plugin_seg_cards.off_user_keys(doc))
            request._mdp_reply_trim_injected = injected and any(
                p.get("inject") and p["name"] == "summary_task" for p in rendered["parts"])
        except Exception:
            logger.exception("[multi-decision] 本轮插件段和动态段装配失败（保留原请求）")
        if len(self._applied) > 64:
            self._applied.pop(next(iter(self._applied)))
        note = getattr(getattr(self.plugin, "reply_prompt", None), "note", None)
        if callable(note):
            note(output, sid)
        return True

    def _inject_user_dynamic(self, request, text, *, parts=(), off_user=()):
        """Place enabled user-side slots after the entire live batch, in layout order."""
        from .reply_prompt import Prompt
        prompts = getattr(request, "user_prompt", None)
        if not isinstance(prompts, list) or not prompts or Prompt is None:
            return False

        # Re-running the layout must not resurrect an earlier copy of a user message
        # or a plug-in value that was replaced in the meantime.
        previous = self._applied_user.get(id(request))
        generated = {id(p) for p in previous[1]} if previous and previous[0] is request else set()
        slots = {p["name"]: [] for p in parts if p.get("type") == "plugin_seg"
                 and p.get("location") == "user" and not p.get("sample_only")}
        base = []
        for prompt in prompts:
            if id(prompt) in generated:
                continue
            name = getattr(prompt, "name", "")
            if name in off_user:
                continue
            if name in slots:
                slots[name].append(prompt)
            else:
                base.append(prompt)

        # Keep adjacent dynamic modules in a single Prompt, but do not flatten
        # two dynamic runs across an intervening plug-in slot.
        tail, created, pending = [], [], []
        def emit(value, name, end):
            piece = self._remember_own_prompt(request, Prompt(
                value, name=name, source="system", persist=False,
                render_template=False, end=end))
            created.append(piece)
            tail.append(piece)

        def flush():
            body = "\n\n".join(pending).strip()
            pending.clear()
            if body:
                emit("\n" + body + "\n\n", "dynamic_tail", "")

        for part in parts:
            if part.get("type") == "plugin_seg" and part.get("location") == "user":
                for original in slots.pop(part["name"], ()):
                    flush()
                    if part.get("heading"):
                        emit(part["heading"], "pm-seg-head", "\n")
                    tail.append(original)
            elif part.get("inject"):
                value = part.get("inject_text", part.get("text"))
                if value:
                    pending.append(value)
        if text:
            pending.append(text)
        flush()

        # The host reminder envelope is already assembled. Never split it or
        # move a staged message (including the handoff) across another message.
        at = next((i for i, p in enumerate(base) if getattr(p, "name", "") == "dynamic_context_start"), len(base))
        if tail or len(base) != len(prompts):
            request.user_prompt = base[:at] + tail + base[at:]
        if created:
            self._applied_user[id(request)] = (request, created)
            if len(self._applied_user) > 64:
                self._applied_user.pop(next(iter(self._applied_user)))
        else:
            self._applied_user.pop(id(request), None)
        return any(p.name == "dynamic_tail" for p in created)

    def hidden_modules(self, kind, sid):
        """Hide the reply task without changing saved module positions or flags."""
        if kind == "reply":
            win = getattr(self.plugin, "window", None)
            if summary_task_kind(self.plugin, sid) != "reply" or win is None or not win.smart_trim_enabled(sid):
                return ["summary_task"]
        return []

    @staticmethod
    def _recommendations(kind, doc):
        """候选只给编辑器；已处理的仍可在「新增段」选回，绝不参与预览或请求。"""
        managed = _managed_additions(doc, kind)
        return [dict(copy.deepcopy(item), ignored=item["module"]["id"] in managed)
                for item in PROMPT_ADDITIONS.get(kind, ())]

    def _tool_definition_views(self, choices, actual, native):
        """Project original host schemas for every candidate; never mutate or execute tools."""
        from .decision_phase import _tool_schema
        from .tool_schema_view import readonly_view

        pool = {str(name): tool for name, tool in (actual or {}).items() if tool is not None}
        manager = getattr(getattr(self.plugin, "ctx", None), "tool_mgr", None)

        def include_registered(registry):
            for tool in getattr(registry, "tools", ()) or ():
                name = tool.get("name") if isinstance(tool, dict) else getattr(tool, "name", None)
                # get_schema() is richer than a reduced session snapshot of the same tool.
                if name and (name not in pool or callable(getattr(tool, "get_schema", None))):
                    pool[str(name)] = tool

        registry = getattr(manager, "tool_set", None)
        include_registered(registry)
        ordinary = {str(row.get("name") or "") for row in (choices or ())
                    if not row.get("subagent_native")}
        build = getattr(manager, "build_tool_set", None)
        if callable(build) and (registry is None or not ordinary.issubset(pool)):
            try:
                include_registered(build())
            except Exception:
                logger.debug("[multi-decision] 读取已注册工具定义失败，使用会话里的原件", exc_info=True)
        for tool in native or ():
            name = str(getattr(tool, "name", "") or "")
            if name:
                pool[name] = tool

        views = {}
        for row in choices or ():
            name = str(row.get("name") or "")
            if not name or name in views or name not in pool:
                continue
            try:
                schema = _tool_schema(pool[name])
                if isinstance(schema, dict) and isinstance(schema.get("function"), dict):
                    schema = schema["function"]
                if not isinstance(schema, dict):
                    continue
                schema_name = str(schema.get("name") or "")
                if schema_name and schema_name != name:
                    continue
                view = readonly_view(schema, name)
                # G4：按 v17 tool_definition_usage_from_tools() 同一口径（同一条紧凑 wire JSON）
                # 给右侧工具定义卡片补单工具字符数；纯读取，不改 schema / 工具 / 历史记录。
                try:
                    view["chars"] = len(json.dumps({"type": "function", "function": schema},
                                                   ensure_ascii=False, separators=(",", ":")))
                except (TypeError, ValueError):
                    pass
                views[name] = view
            except Exception:
                logger.debug("[multi-decision] 无法读取工具 %s 的原定义", name, exc_info=True)
        return views

    @staticmethod
    def _preview_tool_definition_metrics(pairs, missing, recorded=True):
        """把预览中真正选中的工具对象转成 OpenAI tools 数组并统计；缺 schema 的只报告不计入。"""
        wire = []
        for name, tool in (pairs or ()):
            try:
                from .decision_phase import _tool_schema
                schema = _tool_schema(tool)
                if isinstance(schema, dict) and isinstance(schema.get("function"), dict):
                    schema = schema["function"]
                if isinstance(schema, dict) and str(schema.get("name") or "") == str(name):
                    wire.append({"type": "function", "function": copy.deepcopy(schema)})
                else:
                    missing.append(str(name))
            except Exception:
                logger.debug("[multi-decision] 预览工具定义转换失败：%s", name, exc_info=True)
                missing.append(str(name))
        base = tool_definition_usage_from_tools(wire) if recorded else {}
        if not base:
            return {"tool_definition_recorded": False, "tool_definition_complete": False,
                    "tool_definition_missing": list(dict.fromkeys(missing or ()))}
        probe = {"tool_definition_recorded": True}
        probe.update(base)
        return {**base,
                "tool_definition_tokens_est": _tool_definition_tokens_est(probe),
                "tool_definition_missing": list(dict.fromkeys(missing or ())),
                "tool_definition_complete": not missing,
                "tool_definition_source": "preview_selected_schema_estimate"}

    async def payload(self, kind, sid="", draft=None, *, remember_unlock=True, light=False):
        if kind not in KINDS:
            raise ValueError("kind 必须是 decision、reply 或 jev")
        sid = str(sid or "").strip()
        scope_key = self._scope(sid)
        if not sid:
            context_sid = self.plugin._decision_pick_sid()
        elif scope_key == "pm:*":
            # 私聊全局没有现成会话可借：挑一个真实私聊会话当预览样本，没有就用 dm: 样例。
            context_sid = self._private_context_sid()
        else:
            context_sid = normalize_sid(self._runtime_sid(sid))
        from .request_tool_catalog import (decision_tools,
                                           preview_controls, reply_choices as read_reply_choices,
                                           resolve_scope)
        ctx = getattr(self.plugin, "ctx", None)
        if not sid or scope_key == "pm:*":
            # 全局页（群聊群全局 / 私聊全局）预览借一个真实会话当样本上下文。
            scope = context_sid
        else:
            scope = self._runtime_sid(sid)
        raw_scope = await resolve_scope(ctx, scope)
        if kind == "reply":
            elements, tags, builtins = await self._format_projection(ctx, raw_scope)
            # Capture this projection before awaiting other services. Shared native rows
            # are keyed by normalized group ID, not by the adapter-specific scope.
            reply_live = await self.refresh_live(context_sid, format_tags=tags, format_scope=raw_scope)
            format_row = next((r for r in reply_live or () if seg_key(r["name"]) == "format"), {})
            if "format_known" in format_row:
                tags = format_row.get("format_tags")
        else:
            await self.refresh_live(context_sid)
        doc, inherited = self.layout(kind, sid or context_sid, sample=True)
        # 2026-11-08（J）：这一页显示的到底是不是存过的旧稿——「默认稿更新」提示只认旧稿。
        # 回落全局默认（自己没存过）不算旧稿，否则没存过布局的会话也会被提示。
        stored = self._saved(kind, sid or context_sid)
        if not sid:
            own = self._data.get("layouts", {}).get("*", {}).get(kind)
            stored = self._saved(kind, "")
            # 用户 m28586 第 1 条：没有会话（看全局）这条分支也得补人格段，
            # 否则页面上「角色扮演」只在指定会话时才出现，保存时又被悄悄写回去。
            # 用户 m36396：决策页「强化格式遵守」是新加的一块，全局作用域也该有——
            # 这两处以前只补人格段，老布局在「看全局」时就会少一块，设置页上根本看不到它。
            global_doc = (normalize_layout(own, kind) if own is not None
                          else self.default_layout(kind, context_sid, sample=True))
            doc = self._prepared(kind, global_doc, context_sid, sample=True)
            inherited = False
        elif scope_key == "pm:*":
            # 私聊全局：自己存过 pm:* 就用它；没存过继续沿用群聊全局 *（提示词先不改）。
            stored_doc, layer, _owner = self._resolve_layout(kind, "pm:*")
            stored = layer != "default"
            base_doc = (normalize_layout(stored_doc, kind) if stored_doc is not None
                        else self.default_layout(kind, context_sid, sample=True))
            doc = self._prepared(kind, base_doc, context_sid, sample=True)
            inherited = layer != "saved"
        if draft is not None:
            doc = self._prepared(kind, normalize_layout(draft, kind), context_sid, sample=True)
            self._validate_format_changes(kind, sid, doc)
            stored = False
        # 用户 m06706：JEV 页的左侧预览要用它自己的人设（留空才跟决策），
        # 顺手把 JevOptions 传下去——里面没有 tools，_context 已经按缺字段处理。
        jev_opt, jev_persona = None, ""
        if kind == "jev":
            try:
                jev_opt = self.plugin.jev_options(context_sid)
            except Exception:
                logger.exception("[multi-decision] 取 JEV 选项失败，预览按默认人设")
                jev_opt = None
            if jev_opt is not None and getattr(jev_opt, "persona", ""):
                try:
                    jev_persona = await self.plugin.decision_phase.persona_text(jev_opt.persona) or ""
                except Exception:
                    logger.exception("[multi-decision] 取 JEV 人设失败，预览不加人设")
        reply_choices, reply_selected, reply_policy = [], None, None
        decision_choices, actual, native_docs = [], {}, ()
        preview_tool_pairs, preview_tool_missing = [], []
        preview_tools_recorded = kind in ("reply", "decision", "jev")
        dp = self.plugin.decision_phase
        if kind == "reply":
            reply_choices, actual, raw_scope, blocked, host_blocked = await read_reply_choices(
                self, raw_scope, dp.tool_catalog(refresh=True), builtins, kind="reply")
            names = [r["name"] for r in reply_choices]
            from .subagent_tools import preview_native_tools
            native_policy = await preview_native_tools(ctx, raw_scope, names, normalize_sid)
            # 用户 m17221：子代理全不勾时原生工具收起；勾上后才出现并默认勾上。
            if self.subagent_checked("reply", context_sid):
                control_tools = await preview_controls(ctx, raw_scope)
                docs = {str(getattr(t, "name", "")): t
                        for t in ((native_policy or {}).get("native") or ())}
                for t in control_tools:
                    docs.setdefault(str(getattr(t, "name", "")), t)
                native_docs = tuple(docs[n] for n in NATIVE_TOOL_NAMES if n in docs)
            native_names = [str(t.name) for t in native_docs]
            reply_selected = self.reply_tools_after_unlock(
                names + native_names, blocked, host_blocked, remember=remember_unlock, sid=sid)
            if native_docs:
                # 用户 m17221：勾上子代理后 5 个原生工具默认勾上；只有显式关掉的才不挂。
                # 旧版本把 spawn_agent/list_agents 误记进 reply_known，不能靠“新工具”判断。
                off = set(self.native_off("reply", sid))
                selected = [n for n in (reply_selected or ()) if n not in off]
                for n in native_names:
                    if n not in off and n not in selected:
                        selected.append(n)
                reply_selected = self._clean_tool_names(selected, 80)
            else:
                reply_selected = [n for n in (reply_selected or ())
                                  if n not in NATIVE_TOOL_NAMES]
            reply_policy = dict(native_policy or {"native": native_docs},
                                native=native_docs, names=names, excluded=blocked,
                                selected=reply_selected, actual=actual)
            # v17：按最终选中的名字序取真实对象；预览不把展示视图冒充 schema。
            # tools_selected 保留历史旧名，页面只把 choices 里真实可用且未“子代理专用”的勾选项算作已选。
            # 估算必须与这个有效名单一致：失效旧名直接忽略，只有有效选中却拿不到对象才算 missing。
            lookup = {str(name): obj for name, obj in (actual or {}).items() if obj is not None}
            for obj in native_docs:
                lookup.setdefault(str(getattr(obj, "name", "") or ""), obj)
            valid_selected = {str(r.get("name") or "") for r in reply_choices
                              if r.get("name") and not r.get("subagent_excluded")}
            valid_selected.update(native_names)
            for name in (reply_selected or ()):
                if str(name) not in valid_selected:
                    continue
                obj = lookup.get(str(name))
                if obj is None:
                    preview_tool_missing.append(str(name))
                else:
                    preview_tool_pairs.append((str(name), obj))
        # 全局页借真实会话当样本拼预览，但工具勾选必须读页面自己的作用域（群聊全局 / 私聊全局），
        # 否则样本会话自己保存过的勾选会串到全局页。单会话页的 context_sid 就是它自己，不用改。
        ctx_opt = jev_opt
        if kind in ("decision", "reply") and scope_key in ("*", "pm:*"):
            tools_sid = "" if scope_key == "*" else scope_key
            try:
                ctx_opt = self.plugin.decision_options(context_sid, tools_sid=tools_sid)
            except TypeError as exc:
                if "tools_sid" not in str(exc):
                    logger.exception("[multi-decision] 取页面作用域的工具勾选失败，预览改用样本会话")
                    ctx_opt = None
                else:
                    # 老测试桩只接受一个参数：退回按样本会话取勾选，别让预览整块失败。
                    try:
                        ctx_opt = self.plugin.decision_options(context_sid)
                    except Exception:
                        logger.exception("[multi-decision] 取页面作用域的工具勾选失败，预览改用样本会话")
                        ctx_opt = None
            except Exception:
                logger.exception("[multi-decision] 取页面作用域的工具勾选失败，预览改用样本会话")
                ctx_opt = None
        context = await self._context(context_sid, ctx_opt, doc, persona=(jev_persona or None))
        if kind == "reply":
            tool_parts = self._reply_tools_parts(context_sid, policy=reply_policy)
            context["tools"] = tool_parts["text"]
            context["tool_calls"] = tool_parts["rules"]
            context["tool_advice"] = tool_parts["advice"]
            context["reply_tool_policy"] = reply_policy
            context["preview_supported_elements"] = elements
            context["format_scope"] = raw_scope or context_sid
            context["disabled_providers"] = disabled_format_providers(ctx)
            if "format_known" in format_row:
                context["preview_format"] = format_row.get("native_format", format_row["text"])
            context["plugin_formats"] = getattr(tags, "formats", ())
            if tags is not None:
                values = copy.copy(tags)
                values["sticker_list"] = tags.get("sticker_list") or _sticker_list_from_prompt(
                    getattr(tags, "native", tags).get("message_types", ""))
                context["format_tags"] = values
        elif kind == "decision":
            # 用户 m7962：决策页和回复页用同一套按会话发现的工具，只是默认不勾选。
            _, tags, builtins = await self._format_projection(ctx, raw_scope)
            context["plugin_formats"] = getattr(tags, "formats", ())
            decision_choices, actual, raw_scope, blocked, _host_blocked = await read_reply_choices(
                self, raw_scope, dp.tool_catalog(refresh=True), builtins, kind="decision")
            names = [r["name"] for r in decision_choices]
            control_tools = await preview_controls(ctx, raw_scope)
            self._decision_controls = control_tools
            checked = bool(self.subagent_checked("decision", context_sid))
            native_off = set(self.native_off("decision", sid))
            picked_tools = await decision_tools(dp, getattr(context["opt"], "tools", ()), scope, raw_scope)
            context["subagent_policy"] = await self.subagent_policy_for(raw_scope)
            if checked:
                native_docs = tuple(control_tools)
                decision_choices = list(decision_choices) + [
                    {"name": str(t.name), "description": str(t.description),
                     "subagent_native": True}
                    for t in native_docs]
                from .request_tool_catalog import decision_native_tools
                preview_event = None
                try:
                    engine = getattr(self.plugin, "engine", None)
                    if engine is not None:
                        preview_event = engine._trigger_event(context_sid)
                except Exception:
                    preview_event = None
                seen = {t.name for t in picked_tools}
                controls = await decision_native_tools(
                    dp, picked_tools, sid=scope, raw_sid=raw_scope,
                    event=preview_event, allow_docs=True)
                native_docs = (*native_docs, *controls)
                picked_tools = list(picked_tools) + [
                    t for t in controls if t.name not in seen and t.name not in native_off]
            self._decision_tool_context(context, context_sid, doc, picked_tools)
            # v17：决策用实际过滤/补齐后的 picked_tools，包含预览控制工具，顺序同发送清单。
            for obj in (picked_tools or ()):
                name = str(getattr(obj, "name", "") or "")
                if not name:
                    continue
                preview_tool_pairs.append((name, obj))
        default_layout = self._ensure_format_parts(
            kind, self.default_layout(kind, context_sid, migrate=False, sample=True), context_sid, sample=True)
        if kind == "reply":
            whole = context.get("preview_format")
            if whole is None:
                whole = self._format_preview_text(context["format_scope"], "", tag_values=context.get("format_tags"))
                context["preview_format"] = whole
            formats = context["plugin_formats"]
            has_plus = (elements is None or not {"sticker", "sticker_plus"}.isdisjoint(elements)) and (
                any(f.key == "format:sticker_plus" for f in formats) or
                (not hasattr(tags, "formats") and "sticker_plus" in dict(split_format_text(whole, allow_missing=True))))
            if has_plus:
                doc = self._with_sticker_plus(doc)
                default_layout = self._with_sticker_plus(default_layout)
        if kind in ("reply", "decision"):
            formats = context["plugin_formats"]
            doc = self._with_plugin_formats(doc, formats, kind=kind)
            default_layout = self._with_plugin_formats(default_layout, formats, kind=kind)
            if draft is None:
                self._remember_format_slots(kind, sid, doc, formats)
        # 页面用 default_layout 算「恢复默认」还缺哪些默认块；记忆插件关着时，
        # 默认稿也要按开关去掉记忆段，不能把本来不该存在的段当成缺失候选。
        default_layout = self._ensure_memory_segment(kind, default_layout)
        context["summary_task_sid"] = str(sid or "")
        preview = None
        if not light:
            preview = self._render(kind, context_sid, doc, context, sample=True,
                                   with_placeholders=True, with_inactive=True)
            if kind == "decision":
                preview["decision_hint_available"] = context["decision_hint_available"]
        reply_rows = {}
        for row in self._base_rows(context_sid, sample=True):
            reply_rows[row["name"]] = reply_rows.get(row["name"], "") + row["text"]
        # 用户 m10789：两边的身份段都取插件现拼的那一份，和右侧拼进 system 的必须是同一份。
        identity = self.identity_text(context_sid, sample=True, kind=kind)
        persona_text = (context["persona"] if kind in ("decision", "jev")
                       else reply_rows.get("persona", ""))
        # 回复侧目录要跟预览一样带框架抬头：没勾工具时 context["tools"] 是空的，
        # 图 7：工具为空时不注入孤零零的「## Tools 说明」标题。
        tools_text = self._tools_text_or_empty(
            context.get("tools", "") if kind in ("decision", "jev")
            else (context.get("tools") or reply_rows.get("tools", "")))
        # 用户 m02159 图3：自己的模板在前、默认模板在中、框架原段一律排在最后。
        catalog = [{"type": "text", "key": "", "label": TYPE_LABELS["text"], "text": "",
                    "source": "自己写", "available": True, "group": "custom", "suffix": "自定义"}]
        for tpl in self.templates():
            catalog.append({"type": "custom", "key": tpl["id"], "label": tpl["name"], "text": tpl["content"],
                            "source": "自定义模板", "available": True, "group": "custom", "tag": "自定义",
                            "suffix": "自定义"})
        dp = self.plugin.decision_phase
        # 原段（框架现成的那几段）留到最后再拼，保证下拉里它们永远排在默认模板后面。
        tail = []
        if kind == "decision":
            from .decision_phase import DECISION_ROLE, DEFAULT_DECISION_FORMAT, DECISION_SKELETONS
            # 用户 m02159 图2：「决策提示词」整块不再出现在下拉里，改用下面三块细化规则。
            # 2026-11-08（J）：最上面那块「角色设定」也是默认模板——下拉里标「默认模板」，
            # 改正文就转自定义，跟五段骨架一个待遇。
            catalog.append({"type": "text", "key": "skel-role", "label": "角色设定", "text": DECISION_ROLE,
                            "source": "判断的人不是 bot 本身，只负责判断", "available": True,
                            "group": "custom", "tag": "默认模板", "suffix": "默认模板",
                            "skeleton": True})
            # 用户 m04343 第 4 条：输出规则跟三块小模块一样是「默认模板」——改正文就变自定义。
            catalog.append({"type": "decision_format", "key": "", "label": TYPE_LABELS["decision_format"],
                            "text": DEFAULT_DECISION_FORMAT, "source": "决策插件自带的默认输出规则",
                            "available": True, "group": "default", "tag": "判断格式",
                            "suffix": "默认模板", "skeleton": True})
            for skey, sname, stext in DECISION_SKELETONS:
                catalog.append({"type": "text", "key": "skel-" + skey, "label": sname, "text": stext,
                                "source": "可拆的小模块骨架", "available": True, "group": "custom",
                                "tag": "默认模板", "suffix": "默认模板", "skeleton": True})
        elif kind == "jev":
            # 2026-11-08（J）：JEV 也分段——角色设定打头，再五段通用规则，跟决策页一个长相。
            from .jev_phase import JEV_ROLE, JEV_SKELETONS
            catalog.append({"type": "text", "key": "skel-jev-role", "label": "角色设定", "text": JEV_ROLE,
                            "source": "判断的人不是 bot 本身，只给概率", "available": True,
                            "group": "custom", "tag": "默认模板", "suffix": "默认模板",
                            "skeleton": True})
            for skey, sname, stext in JEV_SKELETONS:
                catalog.append({"type": "text", "key": "skel-jev-" + skey, "label": sname, "text": stext,
                                "source": "可拆的小模块骨架", "available": True, "group": "custom",
                                "tag": "默认模板", "suffix": "默认模板", "skeleton": True})
        else:
            src = self._ensure_source(context_sid)
            native = {x["name"]: x for x in src.get("native", [])}
            for row in self._base_rows(context_sid, sample=True):
                name, key = row["name"], row["key"]
                if self.plugin_seg_cards.owns_system(name):
                    continue
                # 用户 m02159 图1：记忆 / 时间这类动态段不进下拉；身份 / 人格 / 工具已各有专块。
                if seg_key(name) in DYNAMIC or seg_key(name) in ("accounts", "persona", "tools"):
                    continue
                # 框架这一刻给的原模板优先，其次才是本机副本——真实请求用的是框架那份。
                tpl = (self._editor_template(context["format_scope"], row) if key == "format" else
                       native.get(key, {}).get("template", "") or row.get("template") or "")
                origin = {"synced": "本机同步副本", "bundled": "插件内置对照"}.get(row.get("default_origin"), "")
                tail.append({"type": "framework", "key": key, "label": type_label("framework", key),
                             "text": (_format_body(row["text"], tpl) if key == "format" else row["text"]),
                             "template": tpl,
                             "source": origin or src.get("source", ""), "available": True, "group": "default",
                             "tag": origin or "框架原段", "suffix": "对照" if origin else "原段"})
        # 用户 m02159 图3：人格段的下拉不是「选模板」而是「选人格」——两边都只列人格文件。
        try:
            for item in await dp.persona_options():
                catalog.append({"type": "persona", "key": str(item.get("name") or ""),
                                "label": TYPE_LABELS["persona"], "text": str(item.get("preview") or ""),
                                "source": "人设页面", "available": True, "group": "default",
                                "tag": str(item.get("name") or ""), "suffix": "人格"})
        except Exception:
            logger.exception("[multi-decision] 列人格文件失败")
        if kind != "jev":
            # 用户 m06706：JEV 不发原生工具，工具段在它那儿没有意义，下拉里也不列。
            catalog.append({"type": "tools", "key": "", "label": TYPE_LABELS["tools"], "text": tools_text,
                            "source": "调用规则与特殊说明；工具定义随请求单独发送",
                            "available": True, "group": "default", "tag": "工具", "suffix": "工具"})
        catalog.append({"type": "identity", "key": "", "label": TYPE_LABELS["identity"], "text": identity,
                        "source": ("框架自动填写，只读" if kind in ("decision", "jev")
                                   else "同会话框架身份原段"),
                        "available": True, "group": "default", "tag": "只读", "suffix": "只读"})
        # 用户 m02159 图3：原段一律排在默认模板后面（下拉里永远垫底）。
        catalog.extend(tail)
        catalog.append({"type": "realtime_marker", "key": "", "label": TYPE_LABELS["realtime_marker"],
                        "text": REALTIME_NOTE, "source": "位置说明，不注入", "available": True,
                        "group": "default", "tag": "不注入", "suffix": "位置"})
        # 用户 m09215：记忆段只给默认记忆插件用，插件关着时下拉里也不列。
        if self._memory_plugin_on():
            catalog.append({"type": "system_memory", "key": "", "label": TYPE_LABELS["system_memory"],
                            "text": "", "source": "默认关着；启用后拼在本轮消息最下面", "available": True,
                            "group": "default", "tag": "位置", "suffix": "位置"})
        catalog.append({"type": "system_time", "key": "", "label": TYPE_LABELS["system_time"],
                        "text": "", "source": "默认关着；启用后拼在本轮消息最下面", "available": True,
                        "group": "default", "tag": "位置", "suffix": "位置"})
        # 用户 m36396：两边都有这一块，只是正文不一样——决策讲 JSON 格式，回复讲 <msg> 气泡。
        from .decision_phase import DECISION_FORMAT_HARD
        catalog.append({"type": "dynamic", "key": "",
                        "label": (TYPE_LABELS["dynamic"] if kind == "jev" else DYNAMIC_TEMPLATE_NAME),
                        "text": (DECISION_FORMAT_HARD if kind == "decision"
                                 else ("" if kind == "jev" else DYNAMIC_TEMPLATE_DEFAULT)),
                        "source": ("动态段：可选，拼在本轮聊天记录最后" if kind == "jev"
                                   else "动态段：拼在本轮聊天记录最后"),
                        "available": True, "group": "default", "tag": "动态段", "suffix": "动态段"})
        choices, picked = [], []
        try:
            # 用户 m11103：决策链与回复链各勾各的（prompt_tools.json 的 names / reply_names）。
            # 回复链第一次打开这一页时，把框架现有的工具全勾上——默认全选，升级后行为不变。
            if kind == "reply":
                from .subagent_tools import tool_choice_rows
                choices = tool_choice_rows(reply_choices, reply_policy)
                picked = reply_selected or []
            else:
                choices = decision_choices if kind == "decision" else dp.tool_catalog(refresh=True)
                picked = list(getattr(context["opt"], "tools", None) or [])
                if kind == "decision":
                    off = set(self.native_off("decision", sid))
                    # The saved ordinary list may still contain stale control names.
                    picked = [n for n in picked if n not in NATIVE_TOOL_NAMES]
                    for row in choices:
                        n = str(row.get("name") or "")
                        if (row.get("subagent_native") and n and n not in off
                                and n not in picked):
                            picked.append(n)
        except Exception:
            logger.exception("[multi-decision] 列工具失败")
        try:
            definition_views = (self._tool_definition_views(choices, actual, native_docs)
                                if kind in ("decision", "reply") and not light else {})
        except Exception:
            logger.exception("[multi-decision] 生成只读工具定义视图失败")
            definition_views = {}
        hidden_modules = self.hidden_modules(kind, str(sid or ""))
        active = {f.key for f in context.get("plugin_formats", ())}
        if kind == "reply" and has_plus:
            active.add("format:sticker_plus")
        hidden_modules.extend(m["key"] for m in doc["modules"] if m["type"] == "framework"
                              and _plugin_format_key(m["key"]) and _plugin_format_key(m["key"]) not in active)
        # 用户 m21698：记忆插件那两段现在是布局里的真模块（plugin_memory / plugin_memory_ctx），
        # 由 _ensure_plugin_segments 补进 doc、由 _render 直接出 part，不再单独回一份 plugin_segments。
        # （旧的两张静态卡 ppPluginSegHtml 已删，避免同一段在页面上出现两次。）
        # 用户 m27871：摘要功能没开时，摘要任务行要显示成未启用（它这时不会注入正文）。
        # 开关按页面选中的作用域原样查：webchat:dm:admin 与 dm:admin 是两份覆盖，不能用归一化 id 代替。
        try:
            summary_on = bool(self.plugin.window.smart_trim_enabled(str(sid or "")))
        except Exception:
            summary_on = True
        scope_meta = self._scope_report(kind, sid)
        if light:
            # 首屏轻量读数只要布局骨架，工具定义统计随后由 /prompt-preview 带回。
            tool_definition_metrics = self._preview_tool_definition_metrics(
                [], [], recorded=False)
        else:
            tool_definition_metrics = self._preview_tool_definition_metrics(
                preview_tool_pairs, preview_tool_missing, recorded=preview_tools_recorded)
        # 前端 state 只保存 response.preview；指标同时随预览对象下发，GET /prompt-layout
        # 与 POST /prompt-preview 的公共 payload 都走这里，外层同名字段仍保留给其它调用方。
        if isinstance(preview, dict):
            preview.update(tool_definition_metrics)
        return {"ok": True, "kind": kind, "sid": sid, "context_sid": context_sid, "layout": doc,
                **tool_definition_metrics,
                "scope": scope_meta["scope"], "scope_kind": scope_meta["scope_kind"],
                "saved": scope_meta["saved"], "layout_source": scope_meta["layout_source"],
                "inherited_from": scope_meta["inherited_from"],
                "effective_owner": scope_meta["effective_owner"],
                "hidden_modules": hidden_modules,
                "disabled_providers": context.get("disabled_providers", {}),
                "plugin_formats": [f.public() for f in context.get("plugin_formats", ())],
                "summary_on": summary_on,
                "default_layout": default_layout,
                "recommendations": self._recommendations(kind, doc),
                "catalog": catalog,
                "revision": self.revision(), "inherited": inherited, "preview": preview,
                "native_templates": (None if light else self._native_templates(raw_scope or context_sid, self._ensure_source(context_sid))),
                "official_reference": (None if light else copy.deepcopy(self._official)),
                "tool_choices": choices, "tools_selected": picked,
                "tool_definition_views": definition_views,
                "subagent_choices": self._subagent_rows(kind, context_sid),
                "subagent_excluded": self._subagent_excluded_now(kind, doc),
                "subagent_page_excluded": self.subagent_excluded(kind) if kind in ("decision", "reply") else [],
                "templates": self.templates(),
                "format_check": self._editor_format_check(context_sid),
                "default_notice": (self._notice(kind, sid, stored, doc) if draft is None else
                                   {"show": False, "fp": self.default_fp(kind), "modules": []})}

    async def subagent_policy_for(self, raw_scope):
        """决策页/决策请求与回复链共用同一份会话级子代理策略。"""
        from .subagent_tools import preview_native_tools
        try:
            return await preview_native_tools(getattr(self.plugin, "ctx", None),
                                              str(raw_scope or ""), (), normalize_sid)
        except Exception:
            logger.debug("[multi-decision] 读取子代理策略失败", exc_info=True)
            return None

    def subagent_excluded_ids(self, kind, sid=""):
        """勾选状态：全局排除加这份布局里的排除项，跟页面和请求用同一口径。"""
        try:
            doc = self.layout(kind, sid)[0] if kind in ("reply", "decision") else {}
        except Exception:
            doc = {}
        return self._subagent_excluded_now(kind, doc)

    def subagent_spawn_allow(self, kind, doc, policy):
        """Use the same page and layout exclusions as the injected preset list."""
        rows = tuple((policy or {}).get("presets") or ())
        excluded = set(self._subagent_excluded_now(kind, doc))
        return {str(r.get("name") or "") for r in rows
                if isinstance(r, dict) and str(r.get("id") or "") not in excluded
                and str(r.get("name") or "").strip()}

    def subagent_checked(self, kind, sid=""):
        """当前真正勾着的子代理预设；全不勾时原生工具不出现在清单里。"""
        rows = self._subagent_rows(kind, sid)
        excluded = set(self.subagent_excluded_ids(kind, sid))
        return [r for r in rows
                if isinstance(r, dict) and r.get("available") is not False
                and str(r.get("id") or "") not in excluded]

    def native_off(self, kind, sid=""):
        if kind not in ("decision", "reply"):
            raise ValueError("请选择决策或回复页")
        scope = self._scope(sid)
        raw = self._tool_field(scope, kind + "_native_off")
        if raw is None and kind == "reply":
            # 旧文件把两页的原生开关都存在 decision_native_off；新作用域没写自己的键时按老规则回退。
            raw = self._tool_field(scope, "decision_native_off")
        if not isinstance(raw, list):
            return []
        return [x for x in raw if x in NATIVE_TOOL_NAMES]

    def _subagent_rows(self, kind, sid=""):
        """用户 m11792：设置页的子代理勾选清单——按当前作用域列启用的预设。"""
        if kind not in ("reply", "decision"):
            return []
        try:
            from .subagent_tools import preset_display_rows
            return list(preset_display_rows(getattr(self.plugin, "ctx", None), str(sid or "")))
        except Exception:
            logger.debug("[multi-decision] 列子代理预设失败", exc_info=True)
            return []

    def _subagent_excluded_now(self, kind, doc):
        """页面展示用：全局存储加这份布局里的排除项，跟渲染时同一口径。"""
        if kind not in ("reply", "decision"):
            return []
        found = []
        for m in (doc or {}).get("modules") or ():
            if str(m.get("key") or "") == PRESET_LIST_MODULE:
                found = excluded_preset_ids(m.get("excluded_presets"))
                break
        return list(dict.fromkeys(self.subagent_excluded(kind) + list(found)))


    def _plugin_seg_sample(self, sid, key):
        """预览用：这一轮没抓到真实正文时，拿上一次抓到的正文顶位（实现在 state/plugin_seg_cards.py）。"""
        return self.plugin_seg_cards.sample(sid, key)

    def stats(self):
        """缓存记录页用：提示词来源快照的会话数与文件占用（用户 m17864）。"""
        try:
            count = len(self._sources or {})
        except Exception:
            count = 0
        try:
            size = int(self.source_path.stat().st_size)
        except OSError:
            size = 0
        return {"count": count, "bytes": size}

    def clear(self, cutoff=None):
        """缓存记录页用：删掉截止时间前的提示词来源快照；cutoff 为空表示全清。返回删掉的会话数。"""
        sources = self._sources
        if not isinstance(sources, dict) or not sources:
            return 0
        if cutoff is None:
            removed = len(sources)
            sources.clear()
        else:
            try:
                cutoff = float(cutoff)
            except (TypeError, ValueError):
                return 0
            stale = []
            for sid, item in sources.items():
                try:
                    at = float((item or {}).get("at") or 0)
                except (TypeError, ValueError, AttributeError):
                    at = 0.0
                if at < cutoff:
                    stale.append(sid)
            for sid in stale:
                sources.pop(sid, None)
            removed = len(stale)
        if not removed:
            return 0
        if sources:
            self._write(self.source_path, sources)
        else:
            try:
                self.source_path.unlink()
            except OSError:
                pass
        return removed
