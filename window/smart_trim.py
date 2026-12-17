"""Internal smart-trim timing signals, not message selections."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET

REPLY_MARKER = "---TRIM---"


def _read_json(text: str):
    def unique_object(pairs):
        if len({key for key, _ in pairs}) != len(pairs):
            raise ValueError("duplicate decision field")
        return dict(pairs)

    raw = str(text or "").strip()
    if raw.startswith("\x60\x60\x60"):
        fence, _, body = raw.partition("\n")
        if fence.strip() not in ("\x60\x60\x60", "\x60\x60\x60json") or not body.endswith("\x60\x60\x60"):
            return None
        raw = body[:-3].strip()
    try:
        return json.loads(raw, object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        return None


def decision_trim_status(raw: str | dict, requested: bool) -> str:
    """Only a complete, standalone decision may authorize trimming."""
    if not requested:
        return "not_requested"
    value = raw if isinstance(raw, dict) else _read_json(raw)
    if not isinstance(value, dict) or "trim" not in value:
        # A malformed or duplicated field is not the same as an omitted field.
        return "invalid" if re.search(r"\btrim\b['\"]?\s*:", str(raw), re.I) else "missing"
    if (value.keys() != {"reply", "reason", "trim"}
            or type(value["reply"]) is not bool or not isinstance(value["reason"], str)
            or type(value["trim"]) is not bool):
        return "invalid"
    return "approved" if value["trim"] else "declined"


def _signal(status: str) -> bool | None:
    return {"approved": True, "declined": False}.get(status)


def parse_decision_trim(text: str) -> bool | None:
    return _signal(decision_trim_status(text, True))


# Recognition here is only for hiding malformed controls. Count the marker
# lines and validate the entire payload separately before trusting a vote.
_REPLY_CONTROL = re.compile(
    rf'(?m)^[ \t]*(?:{REPLY_MARKER}|(?:---[ \t]*(?:\r?\n[ \t]*)?){{0,3}}'
    r'(?:```(?:json)?[ \t]*\r?\n[ \t]*)?(?:\[[ \t]*)?'
    r'\{(?:[ \t]*\r?\n)?[^<>\r\n]*"(?i:trim)"[ \t]*:)'
)

# A misplaced result invalidates even a valid suffix. Inside ordinary text,
# a JSON example on its own line is still chat unless explicitly marked.
_MISPLACED_MARKER = rf'(?:{REPLY_MARKER}\s*|(?:---[ \t]*\r?\n[ \t]*){{1,3}})'
_MISPLACED_OBJECT = r'\{(?=[^<>\r\n]*"trim"[ \t]*:)[^<>\r\n]*\}'
_MISPLACED_TRIM = re.compile(
    rf'(?<=</msg>)\s*{_MISPLACED_MARKER}?{_MISPLACED_OBJECT}(?=\s*<msg(?:\s|>))'
    r'|(?:(?:(?P<empty><msg(?:\s[^>]*)?>(?:\s*<text>)?)|(?<=</text>))'
    rf'\s*{_MISPLACED_MARKER}?|(?:\r?\n[ \t]*|(?=---TRIM---)){_MISPLACED_MARKER})'
    rf'{_MISPLACED_OBJECT}\s*(?P<end>(?:</text>\s*)?</msg>)'
)


def _without_misplaced_trim(body: str, requested: bool) -> str | None:
    if '"trim"' not in body:
        return None

    def strip_control(match):
        if not requested and match["end"] and "---" not in match[0]:
            return match[0]
        # Drop a control-only bubble; preserve the closing tags around real text.
        return "" if match["empty"] else match["end"] or ""

    clean = _MISPLACED_TRIM.sub(strip_control, body)
    return clean.strip() if clean != body else None


def _ends_in_reply(body: str) -> bool:
    # A closing tag in a quote, code block or broken XML is not a reply.
    try:
        root = ET.fromstring("<root>" + body + "</root>")
    except (ET.ParseError, ValueError):
        return False
    return (len(root) > 0 and root[-1].tag == "msg" and not (root.text or "").strip()
            and all(not (node.tail or "").strip() and node.find(".//msg") is None for node in root))


def split_reply_trim_status(text: str, requested: bool) -> tuple[str, str]:
    """Strip private controls on every step, but trust only a requested, complete suffix."""
    raw = str(text or "")
    head, close, tail = raw.rpartition("</msg>")
    body = head + close
    clean = _without_misplaced_trim(body, requested is True)
    control = _REPLY_CONTROL.search(tail)
    invalid = "invalid" if requested is True else "not_requested"
    if clean is not None:
        return clean + ("" if control else tail), invalid
    if control is None:
        return raw, "missing" if requested is True else "not_requested"

    # Anything before the control other than the line break means the suffix
    # is not standalone. Never salvage a vote from the last of several parts.
    prefix = tail[:control.start()]
    if prefix.strip() or not close:
        return (body + prefix).rstrip(), invalid
    if requested is not True or "\n" not in prefix or not _ends_in_reply(body):
        return body, invalid

    lines = tail.strip().splitlines()
    if lines[0].rstrip() == REPLY_MARKER:
        value = _read_json(tail.strip().partition("\n")[2])  # Preserve fenced standard results.
    else:
        # The observed fallback has exactly two separator lines, not one or three.
        if len(lines) == 3 and lines[0].strip() == lines[1].strip() == "---":
            lines = lines[2:]
        if len(lines) != 1 or not lines[0].lstrip().startswith("{"):
            return body, "invalid"
        value = _read_json(lines[0])
    if not isinstance(value, dict) or value.keys() != {"trim"} or type(value["trim"]) is not bool:
        return body, "invalid"
    return body, "approved" if value["trim"] else "declined"


def split_reply_trim(text: str) -> tuple[str, bool | None]:
    body, status = split_reply_trim_status(text, True)
    return body, _signal(status)


def build_trim_prompt(*, kind: str, keep: int) -> str:
    task = f"""## 智能裁切
如果本轮结束后裁切，程序会保留最近约 {keep} 条原话。
只判断能否裁掉更早的内容，不写摘要，不挑消息。

- 还得靠更早的结论、纠正、约定或引用才能接着聊，或拿不准：填 false。
- 只看保留的原话就能接着聊，或旧话题已结束且不再依赖旧内容：填 true。

要回复也可以不裁，不回复也可以裁。
最终结果里必须有 trim，值只用 true 或 false，不加引号。"""
    if kind == "decision":
        return task + '''

把 trim 与 reply、reason 放进同一个 JSON 对象。
reason 只解释为什么回复或不回复。

以下只示范格式，reply 和 trim 各自判断，最终只输出一个对象。

可裁示例：
{"reply": true, "reason": "有人提出了新问题", "trim": true}

暂不裁示例：
{"reply": false, "reason": "对方还在补充条件", "trim": false}'''
    return task + '''

先按原格式完成回复，在最后一个 </msg> 后另起两行：
第一行只写 ---TRIM---
第二行只写裁切结果。

不要放进聊天气泡或工具调用，不加代码框，不在结果后补文字。
以下只示范格式，不照抄正文。

可裁示例：
<msg><text>好，明天见。</text></msg>
---TRIM---
{"trim":true}

暂不裁示例：
<msg><text>还是按你之前说的那套配置吗？</text></msg>
---TRIM---
{"trim":false}'''
