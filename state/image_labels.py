"""请求内编号。只产生标准 text part；来源信息不作为字段传给宿主或模型。"""

import re
from pathlib import Path


class ImageLabel(dict):
    """用类型区分程序标记和群友原话；JSON 中只有 type/text。"""

    def __init__(self, number, anchor, *, repeat=False, omitted=False, note="", sticker=False):
        self.number = number
        self.omitted = omitted
        self.anchor = anchor
        self.repeat = repeat
        self.note = note
        self.sticker = sticker
        if omitted:
            text = "〔图片超出上限，本轮未附图〕"
        elif sticker:
            text = "[同表情 #%d]" % number if repeat else "[表情 #%d]" % number
        else:
            text = "〔同图 #%d〕" % number if repeat else "〔图 #%d〕" % number
        super().__init__(type="text", text=text)

    def reanchor(self, anchor):
        """Return a copy bound to a new (mid, path) anchor after row merging."""
        return ImageLabel(
            self.number,
            anchor,
            repeat=self.repeat,
            omitted=self.omitted,
            note=self.note,
            sticker=self.sticker,
        )


#: 本人图片占位超出已附张数（或图被限掉）时，原位置换成这句未附说明。
IMAGE_UNAVAILABLE_TEXT = "〔图片本轮未附上〕"


def visible_image_labels(content, available):
    """决策白名单、读图失败或纯文字重判：不能指向实际未挂载的图。"""
    if not isinstance(content, (list, tuple)):
        return content
    out = []
    skip_note = ""
    for part in content:
        if isinstance(part, ImageLabel) and part.anchor and part.anchor not in available:
            out.append({"type": "text", "text": IMAGE_UNAVAILABLE_TEXT})
            skip_note = part.note
        elif skip_note and isinstance(part, dict) and part.get("type") == "text" and part.get("text") == skip_note:
            skip_note = ""
        else:
            out.append(part)
            if not isinstance(part, dict) or part.get("type") == "text":
                skip_note = ""
    return out


_QUOTE_SPAN_OPENERS = ("[Reply ID:", "[Forward", "[Json card")
_IMAGE_PLACEHOLDER = "[Image attached]"
_IMAGE_PLACEHOLDERS = (_IMAGE_PLACEHOLDER, "[图片]")


def strip_own_image_placeholders(text: str) -> str:
    """去掉本条自己正文里的 [Image attached] / [图片]，引用 / 转发 / 卡片段原样保留。

    宿主把带图消息转成文字时按原图逐张打完占位；插件给这条消息的图编号并附图
    （或换成〔同图 #N〕／超限标签）后，这些占位就成了重复提示，数量还按原图算。
    只在组装模型请求时摘本条正文里的，不动引用/转发原话和窗口本体。
    """
    s = str(text or "")
    if not s or not any(marker in s for marker in _IMAGE_PLACEHOLDERS):
        return s
    out, own, i, n = [], [], 0, len(s)

    def flush():
        if own:
            chunk = "".join(own)
            for marker in _IMAGE_PLACEHOLDERS:
                chunk = chunk.replace(marker, "")
            out.append(chunk)
            own.clear()

    while i < n:
        if not s.startswith(_QUOTE_SPAN_OPENERS, i):
            own.append(s[i])
            i += 1
            continue
        flush()
        depth, j, end = 0, i, -1
        while j < n:
            ch = s[j]
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    end = j
                    break
            j += 1
        if end < 0:
            out.append(s[i:])
            break
        out.append(s[i:end + 1])
        i = end + 1
    flush()
    return "".join(out)


_OWN_PROTECTED_OPENERS = ("[Reply ID:", "[Json card")


def own_image_slot_spans(text: str):
    """本条正文里能对应自己图片的占位区间，按出现顺序返回 (start, end)。

    普通正文与顶层 [Forward …] 里的占位属于这条消息自己的图，原位参与编号；
    [Reply ID:…] / [Json card…] 里的是被引用原文或卡片内容，整段保护原样保留。
    """
    s = str(text or "")
    if not s or not any(marker in s for marker in _IMAGE_PLACEHOLDERS):
        return ()
    spans, i, n = [], 0, len(s)
    while i < n:
        if s[i] == "[":
            hit = next((marker for marker in _IMAGE_PLACEHOLDERS if s.startswith(marker, i)), None)
            if hit is not None:
                spans.append((i, i + len(hit)))
                i += len(hit)
                continue
            if s.startswith(_OWN_PROTECTED_OPENERS, i):
                depth, j, end = 0, i, -1
                while j < n:
                    ch = s[j]
                    if ch == "[":
                        depth += 1
                    elif ch == "]":
                        depth -= 1
                        if depth == 0:
                            end = j
                            break
                    j += 1
                if end < 0:
                    break
                i = end + 1
                continue
        i += 1
    return tuple(spans)


def split_own_image_placeholders(text: str, slots: int = 0):
    """按原位把正文里的本人图片占位切成段：前 slots 个返回 None（图片槽位），其余换未附说明。

    没有任何可替换占位时返回 [原文]，调用方据此保留原 text part 不拆。
    """
    s = str(text or "")
    spans = own_image_slot_spans(s)
    if not spans:
        return [s]
    pieces, last, left = [], 0, max(0, int(slots or 0))

    def add_text(chunk: str):
        if not chunk:
            return
        # 相邻文字并进同一段：提示语/未附说明不另起碎段，wire 与回放都好对齐。
        if pieces and isinstance(pieces[-1], str):
            pieces[-1] += chunk
        else:
            pieces.append(chunk)

    for start, end in spans:
        if start > last:
            add_text(s[last:start])
        if left > 0:
            pieces.append(None)
            left -= 1
        else:
            add_text(IMAGE_UNAVAILABLE_TEXT)
        last = end
    if last < len(s):
        add_text(s[last:])
    return pieces


#: 请求内图片编号标签：首次〔图 #N〕，同图重复〔同图 #N〕。
LABEL_RE = re.compile(r"〔(?:同图|图) #(\d+)〕")
#: 表情图单独编号：首次 [表情 #N]，同一张再出现 [同表情 #N]。
STICKER_LABEL_RE = re.compile(r"\[(?:同表情|表情) #(\d+)\]")
#: 工具结果附图的 user 消息开头（宿主 agent_executor 的拼法）。
TOOL_MEDIA_PREFIX = "Media returned by tool call(s)"
#: 图片 part 的类型（与 window/manager.py 的 IMAGE_TYPES 同口径）。
_MEDIA_IMAGE_TYPES = ("image_url", "image", "kira_image_ref", "input_image")


def _msg_content(msg):
    if isinstance(msg, dict):
        return msg.get("content")
    return getattr(msg, "content", None)


def _msg_with_content(msg, content):
    if isinstance(msg, dict):
        out = dict(msg)
        out["content"] = content
        return out
    try:
        return msg.model_copy(update={"content": content})
    except Exception:
        return msg


def image_path_of(part):
    """图片 part 里可用来认图的路径（kira_image_ref 的 path / 其他写法的 url）。"""
    if not isinstance(part, dict):
        return ""
    path = part.get("path")
    if path:
        return str(path)
    url = part.get("image_url")
    if isinstance(url, dict):
        url = url.get("url")
    if isinstance(url, str) and url:
        return url
    return ""


def digest_of_path():
    """按插件数据根算文件内容摘要；拿不到根就返回 None（退回按路径认图）。

    工具附图与历史里已编号的图可能一个是原图、一个是派生/缓存别名，路径对不上，
    用内容摘要才能认成同一张。memo 只在本次调用内复用。
    """
    try:
        from ..window.manager import _data_root, _src_digest
    except Exception:
        return None
    try:
        root = _data_root()
    except Exception:
        return None
    if root is None:
        return None
    memo = {}

    def digest_of(path):
        rel = str(path or "")
        # 只读取数据目录内的相对媒体路径，外部 URL 仍按原字符串识别。
        local = Path(rel)
        if not rel or ":" in rel or local.anchor or ".." in local.parts:
            return ""
        if rel not in memo:
            try:
                memo[rel] = _src_digest(Path(root) / rel) or ""
            except Exception:
                memo[rel] = ""
        return memo[rel]

    return digest_of


def is_tool_media_message(content) -> bool:
    """宿主给「工具结果附上的图片」追加的那条 user 消息。"""
    if not isinstance(content, (list, tuple)) or not content:
        return False
    first = content[0]
    if not isinstance(first, dict) or first.get("type") != "text":
        return False
    return str(first.get("text") or "").lstrip().startswith(TOOL_MEDIA_PREFIX)


def label_tool_media_images(messages, digest_of=None):
    """给「工具附上的图片」那条 user 消息补〔图 #N〕，续接前文编号、避开同图。

    宿主在工具带回图片后会在工具消息后补一条 user：
    「Media returned by tool call(s): <工具名>」+ 图片件（见 KiraAI
    core/agent/base_agent_executor.py 的 _build_tool_messages）。它发生在插件组装之后，
    图没有编号。这里沿用请求里的编号口径：接着前文最大号往后编，同一张图再次出现
    标〔同图 #N〕并去掉重复的那份图（跟历史去重一致）。只改这一份，窗口本体不动。
    """
    msgs = list(messages or [])
    if not msgs:
        return msgs
    if digest_of is None:
        digest_of = digest_of_path()

    def image_key(part):
        path = image_path_of(part)
        if not path:
            return ""
        if digest_of is not None:
            try:
                digest = digest_of(path) or ""
            except Exception:
                digest = ""
            if digest:
                return digest
        return "path:" + path

    max_num = 0
    seen_paths = {}
    numbered = set()
    for row, msg in enumerate(msgs):
        content = _msg_content(msg)
        if isinstance(content, str):
            for hit in LABEL_RE.finditer(content):
                n = int(hit.group(1))
                if n > max_num:
                    max_num = n
            continue
        if not isinstance(content, (list, tuple)):
            continue
        pending = None
        for index, part in enumerate(content):
            if not isinstance(part, dict):
                continue
            typ = str(part.get("type") or "")
            if typ == "text":
                hit = None
                for m in LABEL_RE.finditer(str(part.get("text") or "")):
                    number = int(m.group(1))
                    max_num = max(max_num, number)
                    hit = number if m.group(0).startswith("〔图 #") else None
                if hit is not None or is_tool_media_message(content):
                    pending = hit
            elif typ in _MEDIA_IMAGE_TYPES and pending is not None:
                # 多轮取图时历史会再次传入。已配号的原图不是自己的重复副本。
                numbered.add((row, index))
                key = image_key(part)
                if key:
                    seen_paths.setdefault(key, pending)
                pending = None
    out = []
    changed = False
    for row, msg in enumerate(msgs):
        content = _msg_content(msg)
        if not is_tool_media_message(content):
            out.append(msg)
            continue
        parts = []
        touched = False
        for index, part in enumerate(content):
            if not isinstance(part, dict) or (row, index) in numbered:
                parts.append(part)
                continue
            typ = str(part.get("type") or "")
            if typ == "text":
                text = str(part.get("text") or "")
                stripped = strip_own_image_placeholders(text)
                if stripped != text:
                    part = dict(part)
                    part["text"] = stripped
                    touched = True
                parts.append(part)
                continue
            if typ not in _MEDIA_IMAGE_TYPES:
                parts.append(part)
                continue
            key = image_key(part)
            known = seen_paths.get(key) if key else None
            if known:
                parts.append({"type": "text", "text": "〔同图 #%d〕" % known})
                touched = True
                continue
            max_num += 1
            if key:
                seen_paths[key] = max_num
            parts.append({"type": "text", "text": "〔图 #%d〕" % max_num})
            parts.append(part)
            touched = True
        if touched:
            out.append(_msg_with_content(msg, parts))
            changed = True
        else:
            out.append(msg)
    return out if changed else msgs
