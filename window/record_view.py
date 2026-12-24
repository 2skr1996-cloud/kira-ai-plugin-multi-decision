"""只读记录投影。请求决定原文；聊天原件只为已核实的媒体和发送回执作证。"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path

from ..state.image_labels import LABEL_RE, TOOL_MEDIA_PREFIX, is_tool_media_message, label_tool_media_images
from ..state.sids import normalize_sid
from ..state.subagent_handoff import is_handoff_note_text
from . import observations
from . import manager as wm


_HEAD = re.compile(r"^(?:\[\d{1,2}:\d{2}(?::\d{2})?\]\s*)?\[message_id:\s*([^\]]+)\]")
_BOT = re.compile(r'<msg\b[^>]*\bmessage_id=["\']([^"\']+)["\']')
_BURST = re.compile(r"这组连发还有 (\d+) 张图，已全部附上。")
_CLIPPED = re.compile(r"…（共 \d+ 字，已截断）$")


def _parts(content):
    return content if isinstance(content, list) else []


def _refs(content):
    return [p for p in _parts(content) if isinstance(p, dict) and p.get("type") in wm.IMAGE_TYPES]


def _text(content):
    if isinstance(content, str):
        return content
    return "".join(str(p.get("text") or "") for p in _parts(content) if isinstance(p, dict))


def _body(row):
    return row.get("raw_original", row.get("raw", row.get("content")))


def _mid(content):
    match = _HEAD.match(wm.shrink_timestamp(_text(content).lstrip()))
    return match.group(1).strip() if match else ""


def _key(row):
    role = row.get("role")
    if role == "tool":
        key = row.get("tool_call_id")
    elif role == "assistant":
        calls = row.get("tc") or row.get("tool_calls")
        bot = _BOT.search(_text(_body(row)))
        key = calls[0].get("id") if calls and isinstance(calls[0], dict) else (bot and bot[1])
    else:
        key = _mid(_body(row))
    return (role, key) if key else None


def _unique(rows):
    by_key = {}
    for row in rows:
        key = _key(row)
        if key:
            by_key[key] = row if key not in by_key else None
    return by_key


def _chat_part(content, incoming):
    """只在真实本轮消息里截取聊天部分，不用注入模板反拼正文。"""
    if isinstance(content, str):
        matches = []
        for source in incoming:
            original = source.get("content")
            text = original if isinstance(original, str) else _text(original)
            if text and text not in content:
                text = text.rstrip("\r\n")
            if text and content.count(text) == 1:
                at = content.index(text)
                matches.append((at, content[at:at + len(text)]))
        return [s for _, s in sorted(matches)]
    ids = {_mid(m.get("content")) for m in incoming} - {""}
    groups = []
    active = None
    for part in _parts(content):
        if not isinstance(part, dict):
            continue
        text = str(part.get("text") or "")
        if _mid(text) in ids:
            active = [part]
            groups.append(active)
        elif active is not None:
            if (part.get("type") in wm.IMAGE_TYPES or LABEL_RE.fullmatch(text.strip())
                    or wm._strip_view_hint(text) != text or text.startswith(("（动图", "（图片", "（表情"))):
                active.append(part)
            else:
                active = None
    return groups


def _context(data):
    """决策的整段 transcript 不作为一条聊天。回复历史优先取实际组装。"""
    if data.get("decision_only") or data.get("trim_only"):
        return []
    assembled = [m for m in data.get("assembled") or []
                 if isinstance(m, dict) and m.get("role") != "system"
                 and m.get("tag") not in ("system", "relocated", "dynamic")]
    history = data.get("messages") or []
    size = len(history)
    if not assembled or len(assembled) < size:
        return []
    for row, old in zip(assembled, history):
        if (not isinstance(old, dict) or row.get("role") != old.get("role")
                or row.get("tag") == "incoming" or (_key(old) and _key(row) != _key(old))):
            return []
    rows = assembled[:size]
    # 无 message_id 的 Notice 会把 _key 算成 None；None 不能当成「历史里已有」而把本轮通知滤掉。
    included = {key for key in (_key(m) for m in rows) if key}
    incoming = [m for m in data.get("incoming_messages") or []
                if isinstance(m, dict) and m.get("role") == "user" and _key(m) not in included]
    for row in assembled[size:]:
        if row.get("role") != "user":
            continue
        for body in _chat_part(row.get("content"), incoming):
            rows.append(dict(row, content=body))
    # 缺少可验证的本轮边界时使用有明确说明的旧窗口，不截丢本轮或混进注入。
    found = {_key(m) for m in rows}
    if any(_key(m) and _key(m) not in found for m in incoming):
        return []
    return rows


def _media(ref, sid):
    path = str(ref.get("path") or "")
    mime = ref.get("mime_type") or ref.get("mime") or ""
    visible = wm.public_media(path, mime, sid) if path else {}
    # 老组装引用有时只剩内容摘要文件名。只认字节一致的缓存副本。
    digest = Path(path).stem.lower()
    if visible.get("missing") and re.fullmatch("[0-9a-f]{40}", digest):
        root = wm._data_root()
        for hit in wm.media_cache_by_digest(digest) if root is not None else ():
            if hit.get("path") and wm._src_digest(root / hit["path"]) == digest:
                return hit
    return visible


def _original(row, message, sid):
    body = message.get("content")
    result = dict(row, raw_original=body)
    for field in ("source_mid", "raw_note"):
        if message.get(field):
            result[field] = message[field]
    if "tool_calls" in message:
        result["tc"] = wm._tool_calls_of(message["tool_calls"], display=True)
        result["tools"] = len(result["tc"])
    if message.get("tool_call_id"):
        result["tool_call_id"] = message["tool_call_id"]
    refs = _refs(body)
    if refs:
        media = [_media(ref, sid) for ref in refs]
        result["media_aliases"] = {r["path"]: item["path"] for r, item in zip(refs, media)
                                   if r.get("path") and item.get("path") and not item.get("missing")}
        if all(item.get("path") for item in media):
            result["media"] = media
            display = row.get("display") or {}
            text = _text(body)
            # 任务 m47425：连发合并行（burst_members）的原图由 display_projection 按成员
            # 拼好（带 group / notctx），这里不能按「多图消息」把它覆写成请求里那几张。
            _merged_burst = (isinstance(row.get("burst_members"), list)
                             and len(row["burst_members"]) > 1)
            if not display.get("direct_reply") and "[Forward" not in text and not _merged_burst:
                # 请求附件按实际顺序；美化完整图组另按原消息核验。
                own = display.get("own_media") or []
                if len(own) > len(refs) or len(refs) > 1:
                    # Keep a verified full-burst orig_media (with hidden notctx items) intact.
                    existing_orig = display.get("orig_media") or []
                    left = _burst_left(body)
                    keep_orig = (left > 0 and len(existing_orig) == len(refs) + left
                                 and any(isinstance(x, dict) and x.get("notctx") for x in existing_orig))
                    orig_media = existing_orig if keep_orig else media
                    result["display"] = dict(display, own_media=media, orig_media=orig_media,
                                             own_media_known=True, unassigned_media=[])
    return result


def _align(rows, context, sid, *, snapshot=False, identities=None):
    identities = context if identities is None else identities
    lookup = _unique(identities)
    current = _unique(rows)
    # 旧表情和注记没有 ID。只有两端锚点与中间角色序列都一致，才按相对位置配对。
    bounded = {}
    positions = {_key(m): i for i, m in enumerate(identities) if lookup.get(_key(m)) is m}
    left = None
    for right, row in enumerate(rows):
        key = _key(row)
        if key not in positions or current.get(key) is not row:
            continue
        if left is not None:
            i, start = left
            if (right - i == positions[key] - start and all(
                    _key(rows[j]) == _key(identities[start + j - i])
                    and rows[j].get("role") == context[start + j - i].get("role")
                    for j in range(i + 1, right))):
                for j in range(i + 1, right):
                    if not _key(rows[j]):
                        bounded[j] = context[start + j - i]
        left = right, positions[key]
    out = []
    for i, row in enumerate(rows):
        key = _key(row)
        pos = positions[key] if (key in positions and current.get(key) is row) else None
        message = context[pos] if pos is not None else bounded.get(i)
        id_msg = identities[pos] if pos is not None else None
        if key is None and i < len(context) and row.get("role") == context[i].get("role"):
            if _text(_body(row)).rstrip("\r\n") == _text(context[i].get("content")).rstrip("\r\n"):
                message = context[i]
                id_msg = identities[i] if i < len(identities) else None
        # Merged burst wire rows carry burst_members on identities (or context); never
        # overwrite a single unmerged live-window row with a merged burst row.
        src_merged = (
            (isinstance(message, dict) and isinstance(message.get("burst_members"), list)
             and len(message["burst_members"]) > 1)
            or (isinstance(id_msg, dict) and isinstance(id_msg.get("burst_members"), list)
                and len(id_msg["burst_members"]) > 1)
        )
        if (src_merged and not (isinstance(row.get("burst_members"), list)
                                and len(row["burst_members"]) > 1)):
            message = None
        if message:
            out.append(_original(row, message, sid))
        elif snapshot:
            out.append(dict(row, raw_original=_body(row), raw_note="未记录可核对的组装原文，显示本地快照"))
        else:
            out.append(row)
    return out


def capture_decision(phase, sid, payload, images, result):
    """暂存基础决策请求；只保存图片的受管引用，绝不缓存内联图片。"""
    rows = _display_parts(payload, images)
    if rows is not None:
        phase._pending_views[sid] = (result["chat_comparison"], rows)


def _display_parts(payload, images):
    rows = []
    refs = iter(images)
    for msg in payload:
        body = msg.get("content")
        if isinstance(body, list):
            parts = []
            for part in body:
                if part.get("type") == "image_url":
                    ref = next(refs)
                    parts.append({"type": "kira_image_ref", "path": ref["path"],
                                  "mime_type": ref.get("mime") or ""})
                elif part.get("type") == "text":
                    parts.append(dict(part))
                else:
                    return
            body = parts
        row = {k: copy.deepcopy(msg[k]) for k in ("role", "name", "tool_call_id", "tool_calls") if k in msg}
        row["content"] = body
        rows.append(row)
    if next(refs, None) is None:
        return rows


def _wire_attachments(window, sid, event_id):
    owner = getattr(window, "_reply_views", {}).get(sid)
    if owner and owner[0] == event_id:
        return owner[1]
    return {}


_TOOL_MEDIA_NAME_SPLIT_RE = re.compile(r"[,，、;；\s]+")


def _tool_media_names(content) -> list:
    """Extract the tool name(s) listed after the host media-message prefix."""
    if not isinstance(content, list):
        return []
    text = ""
    for part in content:
        if isinstance(part, dict) and part.get("type") == "text":
            text = str(part.get("text") or "")
            break
    text = text.strip()
    if not text.startswith(TOOL_MEDIA_PREFIX):
        return []
    rest = text[len(TOOL_MEDIA_PREFIX):].lstrip(" :：")
    if not rest:
        return []
    return [name for name in _TOOL_MEDIA_NAME_SPLIT_RE.split(rest) if name]


def _media_tool_name(name) -> bool:
    low = str(name or "").lower()
    return any(key in low for key in ("view", "image", "photo", "pic", "media", "vision", "screenshot"))


def _bind_tool_media(results, tool_order, content, last_id=None):
    """Bind one host-appended media message to the tool call that produced it."""
    names = _tool_media_names(content)
    want = {name.lower() for name in names}
    target = ""
    if want:
        matched = [(cid, name) for cid, name in tool_order
                   if cid in results and str(name or "").lower() in want]
        if matched:
            # 按宿主返回顺序绑定：同一工具名多次调用时，优先还没拿到附图的那一次。
            pending = [(cid, name) for cid, name in matched if "media" not in results[cid]]
            pool = pending or matched
            # 多个工具名共用一条媒体消息时，优先支持返图的工具。
            preferred = [(cid, name) for cid, name in pool if _media_tool_name(name)]
            target = (preferred or pool)[0][0]
    if not target and last_id in results:
        if "media" not in results[last_id]:
            target = last_id
        else:
            pending = [cid for cid, _ in tool_order if cid in results and "media" not in results[cid]]
            target = pending[-1] if pending else ""
    if not target:
        return ""
    if not all(isinstance(m, dict) and m.get("type") in ("kira_image_ref", "text") for m in content):
        return target
    media = copy.deepcopy(content)
    existing = results[target].get("media")
    if isinstance(existing, list):
        # 同一工具调用若分多条媒体消息返回，保留各自图片，不互相覆盖。
        extras = [m for m in media if isinstance(m, dict) and m.get("type") != "text"]
        existing.extend(extras or media)
    else:
        results[target]["media"] = media
    return target


def observe_reply(window, owner, messages, boundary):
    """只观察组装边界以后的真实工具续步；同轮重试替换，不追加。"""
    if not window or not isinstance(owner, tuple) or len(owner) != 4:
        return
    _, sid, eid, _ = owner
    if not sid or not eid:
        return
    results, calls, last_id = {}, {}, None
    tool_order = []
    for msg in messages[boundary:]:
        role = wm._get(msg, "role")
        content = wm._get(msg, "content")
        if role == "assistant":
            for call in wm._tool_calls_of(wm._get(msg, "tool_calls"), display=True):
                if call["id"]:
                    calls[call["id"]] = call
        elif role == "tool":
            last_id = wm._get(msg, "tool_call_id")
            if last_id and isinstance(content, str):
                name = str(wm._get(msg, "name") or (calls.get(last_id) or {}).get("name") or "")
                results[last_id] = {"content": content, "call": calls.get(last_id)}
                tool_order.append((last_id, name))
        elif role == "user" and is_tool_media_message(content):
            target = _bind_tool_media(results, tool_order, content, last_id)
            if target:
                last_id = None
    if not hasattr(window, "_reply_views"):
        window._reply_views = {}
    window._reply_views[sid] = (eid, results)


def _labelled_content(prefix, transcript, images):
    """Yield candidates only from the current record, in transcript order."""
    marker = prefix + "\n〔"
    start = transcript.find(marker)
    while start >= 0:
        pos = start + len(prefix) + 1
        parts = [{"type": "text", "text": prefix}]
        index = 0
        while pos < len(transcript):
            line, _, _ = transcript[pos:].partition("\n")
            if not re.fullmatch(r"〔(?:同)?图 #\d+〕", line):
                break
            parts.append({"type": "text", "text": line})
            pos += len(line) + 1
            if line.startswith("〔图"):
                if index >= len(images):
                    break
                parts.append(images[index])
                index += 1
                note = transcript[pos:].partition("\n")[0]
                if "动图" in note and "帧" in note:
                    parts.append({"type": "text", "text": note})
                    pos += len(note) + 1
            if index == len(images):
                yield parts if images else "\n".join(p["text"] for p in parts)
        start = transcript.find(marker, start + len(marker))


def _replay_label_plans(rows, safe):
    """按决策请求的编号规则，给实际 wire 行里的每张图算出标签。

    决策记录存的是未编号的窗口原文；回放时 chat_payload 不会加号，只能照
    _number_model_images 的顺序（图从 1、表情另从 1、同图重复）还原。
    编号只看真正发进请求的图（rows 里的 image_url）；没进白名单被丢掉的
    图、只挂在 msg["media"] 里的图不能凭原文多算一个号。
    """
    root = wm._data_root()
    digest_by_url = {}
    for ref in safe or []:
        url = ref.get("url")
        if not url:
            continue
        path = str(ref.get("path") or "")
        digest = ""
        if (path and root is not None
                and path.startswith(("session_media/", "plugin_data/")) and ".." not in path):
            try:
                digest = wm._src_digest(root / path) or ""
            except Exception:
                digest = ""
        digest_by_url[url] = digest or path or url
    seen = {}
    images = stickers = 0
    plans = []
    for row in rows or []:
        labels = []
        prev_text = ""
        content = row.get("content") if isinstance(row, dict) else None
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    prev_text = ""
                    continue
                kind = part.get("type")
                if kind == "image_url":
                    sticker = bool(prev_text.rstrip().endswith("[表情]"))
                    value = part.get("image_url")
                    url = value.get("url") if isinstance(value, dict) else str(value or "")
                    url = str(url or "")
                    key = digest_by_url.get(url) or url
                    previous = seen.get(key) if key else None
                    if previous:
                        label = ("[同表情 #%d]" if previous[1] else "〔同图 #%d〕") % previous[0]
                    else:
                        if sticker:
                            stickers += 1
                            number = stickers
                        else:
                            images += 1
                            number = images
                        if key:
                            seen[key] = (number, sticker)
                        label = ("[表情 #%d]" if sticker else "〔图 #%d〕") % number
                    labels.append((label, sticker))
                    prev_text = ""
                elif kind == "text":
                    prev_text = str(part.get("text") or "")
                else:
                    prev_text = ""
        plans.append(labels)
    return plans


def _inline_labelled(row, labels, version):
    """把 chat_payload 生成的未编号行还原成真实 wire：去占位、插图号、再接图。"""
    content = row.get("content")
    if version < 2 or not isinstance(content, list) or not labels:
        return None
    parts = []
    index = 0
    for part in content:
        if not isinstance(part, dict):
            parts.append(part)
            continue
        kind = part.get("type")
        if kind == "text":
            text = str(part.get("text") or "")
            stripped = wm.strip_own_image_placeholders(text)
            # Skip intermediate placeholder-only text parts preserved by burst merge on unnumbered rows.
            if not stripped and stripped != text and parts:
                continue
            parts.append(dict(part, text=stripped))
        elif kind == "image_url":
            if index >= len(labels):
                return None
            label, sticker = labels[index]
            index += 1
            if sticker:
                for back in range(len(parts) - 1, -1, -1):
                    prev = parts[back]
                    if isinstance(prev, dict) and prev.get("type") == "text":
                        text = str(prev.get("text") or "")
                        # 与 _take_sticker_placeholder 同口径：连前面的 | 和空白一起摘掉。
                        match = wm._STICKER_TAIL_RE.search(text)
                        if match:
                            trimmed = text[:match.start()].rstrip()
                            if back > 0 and not trimmed:
                                parts.pop(back)
                            else:
                                parts[back] = dict(prev, text=trimmed)
                        break
                    if isinstance(prev, dict) and prev.get("type") == "image_url":
                        break
            parts.append({"type": "text", "text": label})
            parts.append(part)
        else:
            parts.append(part)
    if index != len(labels):
        return None
    return parts


_LABEL_TOKEN_RE = re.compile(r"〔(?:同)?图 #\d+〕|\[(?:同)?表情 #\d+\]")


def _transcript_candidates(original, row, transcript, dp):
    """从 user_prompt_parts 的聊天记录行还原新版 wire 的文本与图片排布。

    新版 wire 把占位符原地换成〔图 #N〕/〔同图 #N〕/表情号，工具提示与连发
    折叠提示会作为新的文本段接在原文段落之后；记录里存的是未编号窗口快照。
    聊天记录行是 _text_of 拼接后的结果，去掉姓名头后正好是 wire 各文本段的完整
    拼接；先按原文段落拆出首段正文与追加提示，再按图号切段、把 chat_payload 里
    实际带字节的 image_url 放到非重复号的位置，最后用指纹核对。
    """
    content = original.get("content") if isinstance(original, dict) else None
    first = content
    if isinstance(first, list):
        first = next((p.get("text") for p in first
                      if isinstance(p, dict) and p.get("type") == "text"
                      and str(p.get("text") or "").strip()), None)
    if not isinstance(first, str) or not first.strip():
        return
    raw = first.strip()
    m = dp._RE_USER_LINE.match(raw)
    if not m:
        return
    nick = m.group("nick").strip()
    body_raw = m.group("body").strip()
    body0 = body_raw
    you = body0.startswith("[@你]")
    if you:
        body0 = body0[len("[@你]"):].lstrip()
    if body0.startswith("|"):
        body0 = body0[1:].lstrip()
    # 原始 wire 保留了 [时间] [message_id…] [昵称…] | 前缀；聊天记录行是
    # _clean_user 之后的精简头，正文之前的部分得从窗口原文取回。
    stripped_raw = raw.rstrip()
    raw_prefix = (stripped_raw[:len(stripped_raw) - len(body_raw)]
                  if body_raw and stripped_raw.endswith(body_raw) else "")
    header = "[%s] %s%s：" % (m.group("time").strip(), nick, "（叫你）" if you else "")
    images = [p for p in _parts(row.get("content")) if p.get("type") == "image_url"]
    lines = str(transcript or "").splitlines()
    head_re = re.compile(r"^\[\d{1,2}:\d{2}\] [^：\n]{1,80}(?:（叫你）)?：")

    def drop_suffixes(text):
        for suffix in ("，需要看就调用 view_quote", "，需要看就调用 view_forward",
                       "，需要看就调用 view_images"):
            text = text.replace(suffix, "")
        return text

    # 首段正文可能由窗口原文直接沿用，也可能在原文后追加了提示段；同时兼容
    # [@你]/竖线在聊天记录里被 _clean_user 剥掉的形态。
    bases = []
    if raw_prefix:
        for variant, base_text in (
            (body_raw, raw_prefix + body_raw),
            (drop_suffixes(body_raw), raw_prefix + drop_suffixes(body_raw)),
        ):
            if variant and base_text and (variant, base_text) not in bases:
                bases.append((variant, base_text))
        if you:
            for variant, base_text in (
                (body0, raw_prefix + "[@你] " + body0),
                (drop_suffixes(body0), raw_prefix + "[@你] " + drop_suffixes(body0)),
            ):
                if variant and base_text and (variant, base_text) not in bases:
                    bases.append((variant, base_text))

    def hint_split_variants(parts):
        """真实 wire 把提示作为独立 text part 接在图和正文之后；聊天记录只有拼接文本。

        末尾是一串固定提示文案时，把它们从最后一段文本里切出来另起一段，交给指纹定夺。
        """
        if not parts or not isinstance(parts[-1], dict) or parts[-1].get("type") != "text":
            return
        text = str(parts[-1].get("text") or "")
        if not text:
            return
        start = len(text)
        for match in reversed(list(wm._VIEW_HINT_RE.finditer(text))):
            if match.end() != start:
                break
            start = match.start()
        if start <= 0 or start >= len(text):
            return
        yield [*parts[:-1], {"type": "text", "text": text[:start]},
               {"type": "text", "text": text[start:]}]

    def detail_variants(parts):
        yield parts
        split = list(hint_split_variants(parts))
        yield from split
        if images and any("detail" not in p["image_url"] for p in images):
            for cand in [parts, *split]:
                yield [dict(p, image_url=dict(p["image_url"], detail="high"))
                       if p.get("type") == "image_url" else p for p in cand]

    def emit_body(body):
        prefixes = [raw_prefix]
        if you:
            prefixes.append(raw_prefix + "[@你] ")
        # 没有图片字节（重复图/占位）的 wire 行是整段字符串，先试整行文本。
        for prefix in prefixes:
            yield prefix + body
        first_tok = _LABEL_TOKEN_RE.search(body)
        if first_tok is None:
            for prefix in prefixes:
                text_value = prefix + body
                if images:
                    arr = [{"type": "text", "text": text_value}]
                    arr.extend(dict(im) for im in images)
                    yield from detail_variants(arr)
            return
        pre = body[:first_tok.start()]
        sticker_first = first_tok.group(0).startswith(("[表情", "[同表情"))

        def place_tokens(parts):
            img2 = 0
            pos2 = 0
            for tok in _LABEL_TOKEN_RE.finditer(body):
                seg = body[pos2:tok.start()]
                if pos2 > 0 and seg:
                    parts.append({"type": "text", "text": seg})
                label = tok.group(0)
                parts.append({"type": "text", "text": label})
                if not label.startswith(("〔同", "[同")) and img2 < len(images):
                    parts.append(dict(images[img2]))
                    img2 += 1
                pos2 = tok.end()
            tail2 = body[pos2:]
            if tail2:
                parts.append({"type": "text", "text": tail2})
            return img2

        # 形态一：整段前置文本 + 图号/图片段（图号前的正文只在开头出现一次）。
        for prefix in prefixes:
            lead = prefix + pre
            if sticker_first:
                # 贴纸号会连同占位前面的竖线和空白一起摘掉（_STICKER_TAIL_RE）。
                lead = re.sub(r"[ \t]*[|｜][ \t]*$", "", lead).rstrip()
            body_parts = []
            if lead:
                body_parts.append({"type": "text", "text": lead})
            img2 = place_tokens(body_parts)
            if img2 == len(images):
                yield from detail_variants(body_parts)

        # 形态二：窗口原文段落 + 准备阶段追加的独立提示段。原记录可能没有
        # 提示段、带工具后缀，或被聊天记录精简过，逐种原文基准比对。
        for variant, base_text in bases:
            if not pre.startswith(variant):
                continue
            extra = pre[len(variant):]
            if not extra and base_text == raw_prefix + pre:
                continue
            if sticker_first:
                base_text = re.sub(r"[ \t]*[|｜][ \t]*$", "", base_text).rstrip()
            body_parts = [{"type": "text", "text": base_text}]
            if extra:
                body_parts.append({"type": "text", "text": extra})
            img2 = place_tokens(body_parts)
            if img2 == len(images):
                yield from detail_variants(body_parts)

    # 聊天记录按行存；同一分钟同一昵称可能有多条消息，不能抓到第一条就用。
    # 转发/引用正文里的换行会摊成多行，逐行拼到下一个消息头之前，用正文前缀
    # 过滤掉同头的其它消息，每一步仍给候选，由指纹决定完整正文在哪里结束。
    variants = []
    for variant in [v for v, _ in bases] + [body_raw, body0,
                                             drop_suffixes(body_raw), drop_suffixes(body0)]:
        if variant and variant not in variants:
            variants.append(variant)

    def plausible(body):
        tok = _LABEL_TOKEN_RE.search(body)
        pre = body[:tok.start()] if tok else body
        if not pre:
            return True
        return any(pre.startswith(v) or v.startswith(pre) for v in variants)

    chains = []
    for index, line in enumerate(lines):
        if not line.startswith(header):
            continue
        bodies = [line[len(header):]]
        follow = index + 1
        while follow < len(lines) and not head_re.match(lines[follow]):
            bodies.append(bodies[-1] + "\n" + lines[follow])
            follow += 1
        chains.append(bodies)
    if not chains:
        return
    picked = [[body for body in bodies if plausible(body)] for bodies in chains]
    picked = [bodies for bodies in picked if bodies]
    seen = set()
    for bodies in (picked or chains):
        for body in bodies:
            if body in seen:
                continue
            seen.add(body)
            yield from emit_body(body)

def _verified_decision(data):
    """Recover a base chat only if every role, part and image byte hashes exactly."""
    from ..state import decision_phase as dp
    from ..state.prefix_projection import (build_fingerprints, fingerprint_version,
                                          valid_fingerprints)

    source = list(data.get("messages") or []) + list(data.get("incoming_messages") or [])
    evidence = valid_fingerprints(data, len(source))
    version = fingerprint_version(data)
    refs = data.get("decision_images") or []
    if (not evidence or not version or len(refs) != data.get("decision_image_count")
            or data.get("decision_images_fallback")):
        return None
    transcript = next((p.get("text") for p in data.get("user_prompt_parts") or []
                       if p.get("name") == "message"), "") or ""
    root = wm._data_root()
    safe = []
    for ref in refs:
        path = str(ref.get("path") or "")
        if not root or not path.startswith(("session_media/", "plugin_data/")) or ".." in path:
            return None
        rel = path
        if not (root / path).is_file():
            rel = _media(ref, data["sid"]).get("path")
        if not rel or not (root / rel).resolve().is_relative_to(root.resolve()):
            return None
        url = dp._image_data_url(rel)
        if not url.startswith("data:image/"):
            return None
        safe.append(dict(ref, url=url))

    class RecordedMedia:
        def _image_rows(self, images):
            return safe

    rows, used = dp.DecisionPhase.chat_payload(RecordedMedia(), source, version=version)
    if not _decision_sources(data, rows) or len(used) != len(refs):
        return None
    # 决策请求的窗口原文没有图号；chat_payload 只去掉不可用的旧标签，不会补号。
    # 新版 wire 把 [图片] 原地换成〔图 #N〕并紧接 image_url，老的反拼逻辑找不到
    # 「正文\n〔图 #N〕」这种行，只能照真实编号顺序直接重建候选再用指纹核对。
    label_plans = _replay_label_plans(rows, safe)
    for row_index, (row, original, digest) in enumerate(zip(rows, source, evidence)):
        def matches(content):
            trial = dict(row, content=content)
            return build_fingerprints([trial])["message_hashes"][0] == digest

        if matches(row["content"]):
            continue
        if row["role"] != "user":
            return None
        images = [p for p in _parts(row["content"]) if p.get("type") == "image_url"]
        inline = _inline_labelled(row, label_plans[row_index] if row_index < len(label_plans) else [], version)
        picked = None
        if inline is not None:
            inline_variants = [inline]
            # 请求时若没挂对应工具，引用/连发提示会去掉「需要看就调用 view_*」后缀；
            # 记录里存的是窗口原文（可能还留着后缀），两种都试，指纹决定哪一种是真的。
            shortened = []
            for part in inline:
                if isinstance(part, dict) and part.get("type") == "text":
                    text = str(part.get("text") or "")
                    for suffix in ("，需要看就调用 view_quote", "，需要看就调用 view_forward",
                                   "，需要看就调用 view_images"):
                        text = text.replace(suffix, "")
                    shortened.append(dict(part, text=text))
                else:
                    shortened.append(part)
            if shortened != inline:
                inline_variants.append(shortened)
            if images and any("detail" not in p["image_url"] for p in images):
                inline_variants.extend(
                    [dict(p, image_url=dict(p["image_url"], detail="high"))
                     if p.get("type") == "image_url" else p for p in variant]
                    for variant in list(inline_variants))
            for parts in inline_variants:
                if matches(parts):
                    picked = parts
                    break
        if picked is not None:
            row["content"] = picked
            continue
        for parts in _transcript_candidates(original, row, transcript, dp):
            if matches(parts):
                picked = parts
                break
        if picked is not None:
            row["content"] = picked
            continue
        first = original.get("content")
        if isinstance(first, list) and first:
            first = first[0].get("text")
        prefix = dp._clean_user(first)
        if not prefix:
            return None
        # 窗口存档里没有准备请求时才挂的〔图 #N〕标签，带图的行要从摘要反拼候选；
        # 版本 2 的首段是窗口原文消息头，版本 1 保留当时的精简前缀。
        heads = [str(first or "")]
        if version >= 2:
            bare = wm.strip_own_image_placeholders(heads[0])
            if bare != heads[0]:
                heads.append(bare)
        for candidate in _labelled_content(prefix, transcript, images):
            if version >= 2:
                if not isinstance(candidate, list):
                    continue
                variants = [[dict(candidate[0], text=head), *candidate[1:]] for head in heads]
            else:
                variants = [candidate]
            picked = None
            for parts in variants:
                if matches(parts):
                    picked = parts
                    break
                # Older incoming rows retained media separately, without the wire detail.
                if images and any("detail" not in p["image_url"] for p in images):
                    high = [dict(p, image_url=dict(p["image_url"], detail="high"))
                            if "image_url" in p else p for p in parts]
                    if matches(high):
                        picked = high
                        break
            if picked is not None:
                row["content"] = picked
                break
        else:
            return None
    dynamic = data.get("system_relocated")
    if dynamic:
        user = next((r for r in reversed(rows) if r["role"] == "user"), None)
        if user is None:
            return None
        if isinstance(user["content"], list):
            user["content"].append({"type": "text", "text": dynamic})
        else:
            user["content"] += "\n\n" + dynamic
    system = [m for m in data.get("assembled") or [] if m.get("role") == "system"]
    if not system:
        return None
    return _display_parts([*system, *rows], used)


def decision_input(window, sid, data):
    if not data.get("decision_only") or not data.get("event_id"):
        return None
    pair = getattr(window, "_decision_views", {}).get(sid)
    if pair and pair[0] == data["event_id"]:
        return copy.deepcopy(pair[1])
    if not data.get("chat_comparison") or normalize_sid(data.get("sid") or "") != normalize_sid(sid):
        return None
    # Only the most recent read per session; never persist payloads or data URLs.
    cache = getattr(window, "_checked_decisions", None)
    key = (data["event_id"], data["chat_comparison"], data.get("system_relocated"))
    previous = cache.get(sid) if cache is not None else None
    if previous and previous[0] == key:
        return copy.deepcopy(previous[1])
    try:
        rows = _verified_decision(data)
    except (AttributeError, KeyError, IndexError, OSError, TypeError, ValueError):
        return None
    if rows:
        rows[0]["verified_chat"] = True
        if cache is not None:
            cache[sid] = (key, copy.deepcopy(rows))
    return rows


def _decision_labels(messages, sources):
    for row, src in zip(messages, sources):
        mid = _mid(src.get("content"))
        if mid and not _mid(_body(row)):
            row["source_mid"] = mid


def _window_tail(window, sid, context):
    """只读窗口原件；不用会改昵称、补时间、清工具的观察窗出口。"""
    state = getattr(window, "_states", {}).get(sid)
    rows = list(getattr(state, "messages", ()) or ())
    anchor = next((_mid(m.get("content")) for m in reversed(context)
                   if m.get("role") == "user" and _mid(m.get("content"))), "")
    if not anchor or not rows:
        return []
    indices = [i for i, row in enumerate(rows) if wm._get(row, "role") == "user"
               and _mid(wm._get(row, "content")) == anchor]
    if len(indices) != 1:
        return []
    tail = []
    for row in rows[indices[0] + 1:]:
        if wm._get(row, "role") not in ("assistant", "tool"):
            break
        tail.append({key: wm._jsonable(wm._get(row, key)) for key in
                     ("role", "content", "tool_calls", "tool_call_id", "name", "ts", "media_refs")})
    return tail


def _sent_originals(sent, tail):
    """仅接受紧邻同轮、逐条正文相同且有宿主标识的回执。"""
    candidates = [m for m in tail if m.get("role") == "assistant" and not m.get("tool_calls")
                  and _BOT.search(_text(m.get("content")))]
    verified = len(sent) == len(candidates)
    for item, row in zip(sent, candidates):
        text = _text(_body(item))
        raw = _text(row.get("content"))
        if text != raw and re.findall(r"<text>(.*?)</text>", raw, re.S) != [text]:
            verified = False
            break
    if verified:
        return [dict(item, raw_original=row["content"]) for item, row in zip(sent, candidates)]
    out = []
    for item in sent:
        if _BOT.search(_text(_body(item))) or "<sticker" in _text(_body(item)):
            out.append(item)
        else:
            out.append(dict(item, raw_original=item.get("raw_original", item.get("text", ""))))
    return out


def _digest(path):
    path = str(path or "")
    stem = Path(path).stem.lower()
    if re.fullmatch("[0-9a-f]{40}", stem):
        return stem
    root = wm._data_root()
    if root is not None and path.startswith(("session_media/", "plugin_data/")) and ".." not in path:
        return wm._src_digest(root / path)
    return ""


_DERIVED_DIGEST_RE = re.compile(r"^mdp_([0-9a-f]{32})_", re.I)


def _same_image(ref_path, orig_path) -> bool:
    """Match a derived mdp_<32hex>_ model ref or regular file digest to an original image."""
    stem = Path(str(ref_path or "")).stem
    match = _DERIVED_DIGEST_RE.match(stem)
    if match:
        prefix = match.group(1).lower()
        if Path(str(orig_path or "")).stem.lower().startswith(prefix):
            return True
        orig_digest = _digest(orig_path)
        return bool(orig_digest and orig_digest.startswith(prefix))
    digest = _digest(ref_path)
    return bool(digest and digest == _digest(orig_path))


def _burst_mid(call):
    if call.get("name") != "view_images":
        return ""
    args = call.get("args")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return ""
    return str(args.get("message_id") or "") if isinstance(args, dict) else ""


def _burst_images(original, incoming, sid):
    """只接受同条消息的有序原件；核对首批内容和未附张数，不按目录猜序。"""
    if not original or not incoming:
        return []
    content = original.get("content")
    prefix = _refs(content)
    media = incoming.get("media") or []
    count = len(media) - len(prefix)
    if (count <= 0 or not prefix
            or ("这组连发图片还有 %d 张没发" % count) not in _text(content)):
        return []
    ready = [_media(m, sid) for m in media if isinstance(m, dict)]
    if len(ready) != len(media) or any(m.get("missing") or not m.get("path") for m in ready):
        return []
    for ref, restored in zip(prefix, ready):
        if not _same_image(ref.get("path"), restored["path"]):
            return []
    return ready


def _incoming_by_key(data):
    return _unique(m for m in data.get("incoming_messages") or [] if isinstance(m, dict))


def _burst_tail(data, context, call, result, sid):
    """旧版不存续步附件；须另有明确的调用、返回和数量，不能只据用户发图推断。"""
    match = _BURST.fullmatch(str(result.get("content") or ""))
    mid = _burst_mid(call)
    if not match or not mid or not result.get("tool_call_id"):
        return []
    key = ("user", mid)
    original = _unique(context).get(key)
    ready = _burst_images(original, _incoming_by_key(data).get(key), sid)
    count = int(match[1])
    if not ready or not count or len(ready) != len(_refs(original["content"])) + count:
        return []
    return [{"type": "kira_image_ref", "path": m["path"], "mime_type": m.get("mime") or ""}
            for m in ready[-count:]]


_BURST_LEFT_RE = re.compile(r"这组连发图片还有\s*(\d+)\s*张没发")


def _burst_left(body) -> int:
    """这条消息还提示着几张连发图没发给模型。"""
    match = _BURST_LEFT_RE.search(_text(body))
    return int(match.group(1)) if match else 0


def _burst_all_refs(mid, sid):
    """按 message_id 取回这条连发消息的全部原图（含被折叠没发给模型的）。

    记录里只有发给模型的那几张，窗口里的旧消息也不在本轮 incoming 里，所以回插件
    自己的两份记录：宿主消息库的归档链（真实顺序）优先，插件媒体索引兜底。
    """
    for getter in (getattr(wm, "burst_media_for_mid", None),
                   getattr(wm, "original_media_for_mid", None)):
        if not callable(getter):
            continue
        try:
            raw = getter(mid) or []
        except Exception:
            raw = []
        ready = [_media(ref, sid) for ref in raw if isinstance(ref, dict)]
        ready = [ref for ref in ready if ref.get("path") and not ref.get("missing")]
        if ready:
            return ready
    return []


def _burst_note_body(data, row, by_mid=None):
    """连发折叠的原文：行里被展示层剥掉提示时，按 message_id 回记录原消息找。"""
    body = _body(row)
    if _burst_left(body) > 0:
        return body
    mid = _mid(body)
    if not mid:
        return body
    if by_mid is not None:
        return by_mid.get(mid, body)
    for source in (data or {}).get("messages") or []:
        if isinstance(source, dict) and _mid(source.get("content")) == mid:
            return source.get("content")
    return body


def _burst_hidden(data, row, sid, by_mid=None):
    """这条消息被折叠没发给模型的图；张数或内容对不上就不补（宁可不画错）。"""
    body = _burst_note_body(data, row, by_mid)
    left = _burst_left(body)
    if left <= 0:
        return []
    refs = _refs(body)
    mid = _mid(body)
    if not refs or not mid:
        return []
    ready = _burst_all_refs(mid, sid)
    if not ready or len(ready) != len(refs) + left:
        return []
    # 发给模型的那几张按请求顺序核掉，剩下的才是没进上下文的（顺序照取回那份）。
    pool = list(ready)
    for ref in refs:
        hit = next((item for item in pool if _same_image(ref.get("path"), item.get("path"))), None)
        if hit is None:
            return []
        pool.remove(hit)
    return pool if len(pool) == left else []


def _pretty_bursts(data, context, sid, rows, *detail_rows):
    """只有美化读 orig_media。工具即使未调用，用户发出的图仍属于原消息。"""
    source = _incoming_by_key(data)
    sent = _unique(context)
    groups = [_unique(group) for group in (rows, *detail_rows)]
    tails, done = {}, set()
    for key, incoming in source.items():
        original = sent.get(key)
        if not original or "[Forward" in _text(original.get("content")):
            continue
        images = _burst_images(original, incoming, sid)
        if not images:
            continue
        count = len(_refs(original["content"]))
        for group in groups:
            row = group.get(key)
            if not row or row.get("raw_original") != original["content"]:
                continue
            # 连发合并行已按成员拼好带 group 的原图，不按单条消息的折叠口径改写。
            if isinstance(row.get("burst_members"), list) and len(row["burst_members"]) > 1:
                continue
            display = row.get("display") or {}
            if display.get("direct_reply"):
                continue
            # 没进上下文的那几张标出来，前端美化档画虚线并挂「未进入上下文」。
            row["display"] = dict(display,
                                  orig_media=[dict(item) for item in images[:count]]
                                             + [dict(item, notctx=1) for item in images[count:]])
            done.add(id(row))
            if group is groups[0]:
                tails[key[1]] = images[count:]
    # 窗口里的旧消息不在本轮 incoming 里（判定不回的快照也不带组装原文）：按 message_id
    # 回插件记录取回被折叠的图，接在发给模型的那几张后面。
    # v25 G3：先建一次 message_id → 原文索引，避免每行都全量重扫 data["messages"]（大记录 O(n²)）。
    _by_mid = {}
    for source in (data or {}).get("messages") or []:
        if isinstance(source, dict):
            _m = _mid(source.get("content"))
            if _m and _m not in _by_mid:
                _by_mid[_m] = source.get("content")
    for group in groups:
        for key, row in group.items():
            if not row or id(row) in done:
                continue
            if isinstance(row.get("burst_members"), list) and len(row["burst_members"]) > 1:
                continue
            display = row.get("display") or {}
            existing_orig = display.get("orig_media") or []
            if (display.get("direct_reply")
                    or display.get("source") in ("burst_merged", "burst_folded_all")
                    or any(isinstance(x, dict) and x.get("notctx") for x in existing_orig)):
                continue
            hidden = _burst_hidden(data, row, sid, _by_mid)
            if not hidden:
                continue
            shown = [_media(ref, sid) for ref in _refs(_burst_note_body(data, row, _by_mid))]
            if not shown or any(not item.get("path") or item.get("missing") for item in shown):
                continue
            row["display"] = dict(display,
                                  orig_media=[dict(item) for item in shown]
                                             + [dict(item, notctx=1) for item in hidden])
            if group is groups[0]:
                tails[key[1]] = hidden
    return tails


def _shown_in_burst(calls, results, media, tails):
    if not tails or len(calls) != 1 or len(results) != 1:
        return False
    call, result = calls[0], results[0]
    if (not call.get("id") or call["id"] != result.get("tool_call_id")
            or result.get("name") != "view_images"):
        return False
    tail = tails.get(_burst_mid(call))
    if not tail or len(media) != len(tail):
        return False
    digests = [_digest(m.get("path")) for m in tail]
    return all(digests) and digests == [_digest(m.get("path")) for m in media]


def _calls(step, tail_calls):
    calls = step.get("tool_calls") or []
    results = step.get("tool_results") or []
    for call in calls:
        name = call.get("name")
        if not call.get("id"):
            same = [r for r in results if r.get("name") == name and r.get("tool_call_id")]
            if len(same) == 1 and sum(c.get("name") == name for c in calls) == 1:
                call["id"] = same[0]["tool_call_id"]
            else:
                call["raw_note"] = "未记录可唯一核对的调用标识"
        if _CLIPPED.search(str(call.get("args"))):
            full = tail_calls.get(call.get("id"))
            if full and full["name"] == name and str(full["args"]).startswith(call["args"].split("\n…（共 ")[0]):
                call["args"] = full["args"]
            else:
                call["raw_note"] = "记录中的工具参数已截断"
    return calls


def _steps(data, trace, context, tail, sid, observed=None, pretty_tails=None):
    """只在核实事件后调用；只装饰详情副本，不改落盘轨迹。"""
    observed = observed or {}
    results = _unique(tail)
    tail_calls = {}
    for row in tail:
        for call in wm._tool_calls_of(row.get("tool_calls"), display=True):
            cid = call.get("id")
            if cid:
                tail_calls[cid] = call if cid not in tail_calls else None
    out = []
    numbered = list(data.get("assembled") or [])
    for step in trace.get("steps") or []:
        calls = _calls(step, tail_calls)
        for call in calls:
            actual = observed.get(call.get("id"), {}).get("call")
            if actual and actual["name"] == call.get("name"):
                call.update(actual)
                call.pop("raw_note", None)
        if not calls and not step.get("tool_results"):
            continue
        assistant_row = None
        if calls:
            text = step.get("text") or ""
            row = {"role": "assistant", "text": text, "raw": text, "raw_original": text,
                   "tools": len(calls), "tc": calls, "ts": step.get("ts")}
            notes = [c["raw_note"] for c in calls if c.get("raw_note")]
            if notes:
                row["raw_note"] = "；".join(dict.fromkeys(notes))
            assistant_row = row
            out.append(row)
        names, refs = [], []
        actual_media = None
        recovered = False
        per_call = {}
        for result in step.get("tool_results") or []:
            cid = result.get("tool_call_id")
            name = result.get("name") or ""
            source = results.get(("tool", cid)) if cid else None
            if source and source.get("name") != name:
                source = None
            actual = observed.get(cid) or {}
            text = actual.get("content", result.get("content", ""))
            call_actual = actual.get("media") if "media" in actual else None
            if call_actual is not None:
                actual_media = call_actual
            media = (source or {}).get("media_refs") or _refs(text)
            matched = [c for c in calls if c.get("id") == cid and c.get("name") == name]
            if not actual and not media and cid and len(matched) == 1:
                media = _burst_tail(data, context, matched[0], result, sid)
                recovered |= bool(media)
            call_info = None
            if cid:
                call_info = per_call.setdefault(cid, {"name": name, "refs": [], "actual": None})
            if media:
                refs.extend(media)
                if name not in names:
                    names.append(name)
                if call_info is not None:
                    call_info["refs"].extend(media)
            elif call_actual is None and (_BURST.match(str(text)) or "[kira_image_ref]" in _text((source or {}).get("content"))):
                result["raw_note"] = "未保存可核对的工具附件"
            if call_info is not None and call_actual is not None:
                call_info["actual"] = call_actual
            if _CLIPPED.search(str(text)):
                full = _text((source or {}).get("content"))
                if full.startswith(text.split("\n…（共 ")[0]) and len(full) == result.get("chars"):
                    text = full
                else:
                    result["raw_note"] = "记录中的工具返回已截断"
            result["raw_original"] = text
            row = {"role": "tool", "name": name, "tool_call_id": cid, "text": _text(text),
                   "raw": text, "raw_original": text, "ts": (source or {}).get("ts")}
            if result.get("raw_note"):
                row["raw_note"] = result["raw_note"]
            out.append(row)
        def _display_media(media_row, note_text, call_list, result_list):
            row = wm.view_of([media_row], raw_sid=sid)[0]
            row["tool_media"] = True
            if note_text:
                row["raw_note"] = note_text
            shown = _original(row, media_row, sid)
            if call_list and _shown_in_burst(call_list, result_list, _refs(media_row["content"]), pretty_tails):
                shown["pretty_in_message"] = True
            return shown
        tool_media_by_call = {}
        for cid, info in per_call.items():
            call_list = [c for c in calls if c.get("id") == cid]
            result_list = [r for r in (step.get("tool_results") or []) if r.get("tool_call_id") == cid]
            if info["actual"] is not None:
                media_row = {"role": "user", "content": info["actual"]}
                tool_media_by_call[cid] = _display_media(media_row, "", call_list, result_list)
            elif info["refs"]:
                head = {"type": "text", "text": TOOL_MEDIA_PREFIX + ": " + (info["name"] or ", ".join(names))}
                media_row = {"role": "user", "content": [head, *info["refs"]]}
                if data.get("reply_projection") or data.get("metric_stage") == "prepared_reply_projection":
                    media_row = label_tool_media_images([*numbered, media_row], _digest)[-1]
                note = ("旧记录未存续步原文，按同条连发附件核对还原" if recovered else
                        "续步未单独留存，按同一调用的附件还原")
                tool_media_by_call[cid] = _display_media(media_row, note, call_list, result_list)
        if tool_media_by_call:
            step["tool_media_by_call"] = tool_media_by_call
            if assistant_row is not None:
                assistant_row["tool_media_by_call"] = tool_media_by_call
        # Backward-compatible single attachment row for callers that still read
        # step["tool_media"]; new UI reads tool_media_by_call[tool_call_id].
        if refs and actual_media is None:
            head = {"type": "text", "text": TOOL_MEDIA_PREFIX + ": " + ", ".join(names)}
            media_row = {"role": "user", "content": [head, *refs]}
            if data.get("reply_projection") or data.get("metric_stage") == "prepared_reply_projection":
                media_row = label_tool_media_images([*numbered, media_row], _digest)[-1]
        if refs or actual_media is not None:
            if actual_media is not None:
                media_row = {"role": "user", "content": actual_media}
            numbered.append(media_row)
            note = ""
            if actual_media is None:
                note = ("旧记录未存续步原文，按同条连发附件核对还原" if recovered else
                        "续步未单独留存，按同一调用的附件还原")
            step["tool_media"] = _display_media(media_row, note, calls, step.get("tool_results") or [])
            out.append(step["tool_media"])
        elif tool_media_by_call:
            first = next(iter(tool_media_by_call.values()))
            step["tool_media"] = first
            out.append(first)
    return out


def _decision_sources(data, context):
    # 组装时决策会去掉 ID；只有同一事件、长度和角色均吻合，才借原消息定位。
    sources = list(data.get("messages") or []) + list(data.get("incoming_messages") or [])
    if len(sources) == len(context) and all(
            row.get("role") == msg.get("role") for row, msg in zip(sources, context)):
        return sources
    return None


def decision_note(window, sid, record):
    """完整模型输出只属于详情。窗口显示当轮入窗的注记，不改上一条历史。"""
    ts = record.get("ts")
    state = getattr(window, "_states", {}).get(sid)
    notes = [m for m in getattr(state, "messages", ()) if ts and wm._get(m, "ts") == ts
             and wm.is_decision_note(m)]
    if len(notes) == 1:
        saved = notes[0]
        note = {"role": "assistant", "name": wm.WindowManager.DECISION_NOTE_NAME,
                "content": wm._get(saved, "content"), "ts": ts}
        timing = wm._get(saved, "decision_timing")
        if isinstance(timing, dict) and timing:
            note["decision_timing"] = dict(timing)
        return wm.stamp_assistant_time([note])[0], ""
    fields = {"reply": record.get("decision_reply"), "reason": record.get("decision_reason"),
              "say": record.get("decision_say"), "sticker_status": record.get("sticker_status"),
              "failed": record.get("failed")}
    note = {"role": "assistant", "name": wm.WindowManager.DECISION_NOTE_NAME,
            "content": wm.WindowManager._decision_body(fields), "ts": ts}
    return wm.stamp_assistant_time([note])[0], ""


def decision_note_timing(window, sid, text, before_ts=0.0):
    """按决策正文从窗口状态找同一条注记的实时计时，供旧快照补齐防抖/请求/回复。

    只看决策注记自带的 decision_timing；找不到就返回空，不拿别的耗时冒充。
    """
    state = getattr(window, "_states", {}).get(sid) if window is not None else None
    target = str(text or "").strip()
    if state is None or not target:
        return {}
    best = None
    for msg in getattr(state, "messages", ()) or []:
        if not wm.is_decision_note(msg):
            continue
        timing = wm._get(msg, "decision_timing")
        if not isinstance(timing, dict) or not timing:
            continue
        body = str(wm._get(msg, "content") or "")
        if target not in body:
            continue
        try:
            ts = float(wm._get(msg, "ts") or 0.0)
        except (TypeError, ValueError):
            ts = 0.0
        if before_ts and ts > float(before_ts) + 0.5:
            continue
        if best is None or ts >= best[0]:
            best = (ts, timing)
    if best is None:
        return {}
    return wm.clean_decision_timing(best[1])


def decision_rows(items, data, decision, raw_sid, *, snapshot=False):
    context = []
    if decision:
        context = [dict(m) for m in decision if m.get("role") != "system"]
        dynamic = data.get("system_relocated")
        if dynamic:
            for m in reversed(context):
                if m.get("role") != "user":
                    continue
                body = m.get("content")
                if isinstance(body, str):
                    m["content"] = body.removesuffix("\n\n" + dynamic)
                elif isinstance(body, list) and body and body[-1].get("text") == dynamic:
                    m["content"] = body[:-1]
                break
    sources = _decision_sources(data, context) if context else None
    if sources:
        _decision_labels(context, sources)
    if snapshot and sources and len(items) == len(context) and all(
            row.get("role") == msg.get("role") for row, msg in zip(items, context)):
        return [_original(row, msg, raw_sid) for row, msg in zip(items, context)]
    rows = _align(items, context, raw_sid, identities=sources)
    # Live window rows are inherently window messages; keep mismatch notes only in snapshots.
    if decision and snapshot:
        for i, row in enumerate(rows):
            if "raw_original" not in row and not row.get("decnote"):
                rows[i] = dict(row, raw_note="未匹配此轮决策请求，显示窗口消息")
    return rows


def _snapshot_extra_rows(rec, raw_sid):
    """快照展示补充：注入段各自成卡，交接提醒按本轮消息排在通知后；都不进 counted。"""
    injects = []
    head = ""
    message_texts = []
    for part in rec.get("user_prompt_parts") or []:
        if not isinstance(part, dict):
            continue
        name = str(part.get("name") or "")
        text = str(part.get("text") or "")
        if not name or not text.strip():
            continue
        if name == "message":
            message_texts.append(text)
            continue
        if name == "pm-seg-head":
            head = head + "\n" + text if head else text
            continue
        content = (head.rstrip() + "\n" + text) if head else text
        msg = {"role": "user", "content": content}
        row = _original(wm.view_of([msg], raw_sid=raw_sid)[0], msg, raw_sid)
        row.update(seg=name, head=head)
        if part.get("mdp_reminders") is not None:
            row["mdp_reminders"] = part.get("mdp_reminders")
        injects.append(row)
        head = ""
    if head:
        msg = {"role": "user", "content": head.rstrip()}
        row = _original(wm.view_of([msg], raw_sid=raw_sid)[0], msg, raw_sid)
        row.update(seg="pm-seg-head", head="")
        injects.append(row)
    handoffs = []
    for text in message_texts:
        if not is_handoff_note_text(text):
            continue
        msg = {"role": "user", "content": text}
        handoffs.append(_original(wm.view_of([msg], raw_sid=raw_sid)[0], msg, raw_sid))
    return injects, handoffs


def project_record(rec, data, trace, verified, window, sid, raw_sid):
    """请求快照截止首轮输入；完成窗口再追加工具往返、单独附图和已发送回执。"""
    context = _context(data)
    request = rec["request_snapshot"]
    snap = rec["window_snapshot"]
    pretty_tails = {}
    decision = decision_input(window, sid, data)
    if decision:
        rec["assembled"] = decision
        rec["request_input"] = dict(rec["request_input"], assembled=decision)
        rec["decision_wire"] = True
        rec["decision_verified"] = bool(decision[0].get("verified_chat"))
        history = data.get("messages") or []
        chat = [row for row in decision if row.get("role") != "system"]
        sources = _decision_sources(data, chat)
        if sources:
            _decision_labels(chat, sources)
            for i, row in enumerate(chat):
                row["tag"] = "history" if i < len(history) else "incoming"
    for field in ("history_display_messages", "incoming_display_messages", "display_messages"):
        rec[field] = _align(rec[field], context, raw_sid)
    if context:
        # 每条保留自己的展示凭据。原来按 user_prompt_parts 拆出的行可能只有注入。
        by_key = _unique(rec["display_messages"])
        incoming = _unique(rec["incoming_display_messages"])
        rows = []
        for i, message in enumerate(context):
            key = _key(message)
            base = by_key.get(key) or incoming.get(key)
            if not base and i < len(rec["display_messages"]) and key is None:
                base = rec["display_messages"][i]
            if not base:
                base = wm.view_of([message], raw_sid=raw_sid)[0]
            rows.append(_original(base, message, raw_sid))
        pretty_tails = _pretty_bursts(data, context, raw_sid, rows, rec["incoming_display_messages"],
                                      rec["history_display_messages"], rec["display_messages"])
        request.update(messages=rows, size=len(rows), counted=wm.count_messages(context),
                       user_counted=wm.count_user_messages(context))
        snap["messages"] = list(rows)
    else:
        # 决策未留存逐条副本时只保留窗口，不能用聊天汇总替换原文。
        for view in (request, snap):
            items = view["messages"]
            if view is snap and rec["sent_display_messages"]:
                items = items[:-len(rec["sent_display_messages"])]
            if data.get("decision_only"):
                view["messages"] = decision_rows(items, data, decision, raw_sid, snapshot=True)
            elif data.get("trim_only"):
                view["messages"] = list(items)
            else:
                view["messages"] = _align(items, [], raw_sid, snapshot=True)
            # 用户 m45240：这几条路都不带组装原文，连发折叠的图得按 message_id 回源补进美化档。
            _pretty_bursts(data, [], raw_sid, view["messages"])
    # Snapshot-only metadata; the request and completed chat counts stay untouched.
    evidence = observations.groups(data)
    req_obs = observations.align(evidence, request["messages"])
    snap_obs = observations.align(evidence, snap["messages"])
    rec["observations"] = req_obs
    request["observations"] = req_obs
    snap["observations"] = snap_obs
    tail = _window_tail(window, sid, context) if verified else []
    sent = _sent_originals(rec["sent_display_messages"], tail)
    rec["sent_display_messages"] = sent
    observed = _wire_attachments(window, sid, data.get("event_id"))
    extra = _steps(data, trace, context, tail, raw_sid, observed, pretty_tails) if verified else []
    if verified:
        # 展示页读取 record.trace；API 客户端也会单独读 trace。
        rec["trace"] = trace
    snap["messages"].extend([*extra, *sent])
    snap["size"] = len(snap["messages"])
    if context:
        snap["counted"] = request["counted"] + snap["sent_counted"]
        snap["user_counted"] = request["user_counted"]
    rec["media_aliases"] = {path: target for row in snap["messages"]
                            for path, target in row.get("media_aliases", {}).items()}
    for ref in data.get("decision_images") or []:
        if isinstance(ref, dict) and ref.get("path"):
            item = _media(ref, raw_sid)
            if item.get("path") and not item.get("missing"):
                rec["media_aliases"][ref["path"]] = item["path"]


def _latest(log, sid):
    sig = log.records_sig(sid)
    cached = getattr(log, "_display_round", None)
    if isinstance(cached, tuple) and cached[:2] == (sid, sig):
        return cached[2]
    # 裁切快照（trim_only）不是一次请求：跳过它，仍拿最近一次真实请求对照回复组装。
    last = log.last_snapshot(sid, skip_trim=True) or {}
    data = log.read_round(sid, last["name"]) if last.get("name") else None
    if not isinstance(data, dict) or normalize_sid(data.get("sid") or "") != normalize_sid(sid):
        return {}
    log._display_round = (sid, sig, data)
    return data


def _context_identities(data, context):
    """按 context 位置还原带 burst_members 的源消息（history/incoming）。"""
    history = [m for m in (data.get("messages") or []) if isinstance(m, dict)]
    incoming = [m for m in (data.get("incoming_messages") or []) if isinstance(m, dict)]
    h_by_key = _unique(history)
    i_by_key = _unique(incoming)
    out = []
    for i, msg in enumerate(context):
        key = _key(msg)
        if not key:
            hit = history[i] if i < len(history) else None
        elif i < len(history) and _key(history[i]) == key:
            hit = history[i]
        else:
            hit = h_by_key.get(key) or i_by_key.get(key)
        out.append(hit if isinstance(hit, dict) else msg)
    return out


def _carry_display(numbered, legacy):
    """把最近记录对出来的媒体装饰带到实时编号后的行上，不动实时算出的原文。"""
    if not isinstance(legacy, list) or not legacy:
        return numbered
    out = []
    for i, base in enumerate(numbered):
        old = legacy[i] if i < len(legacy) else None
        if isinstance(old, dict) and isinstance(base, dict):
            patch = {}
            for field in ("display", "media", "media_aliases", "tc", "tools", "tool_call_id",
                          "source_mid", "raw_note"):
                if field in old and old.get(field) != base.get(field):
                    patch[field] = old.get(field)
            # 历史调用用 content 形（没有 raw）的窗口行：没有可实时编号的 raw，
            # 仍按最近一次回复组装对照，保持旧行为。
            if "raw" not in base and old.get("raw_original") is not None:
                patch["raw_original"] = old.get("raw_original")
            if patch:
                base = dict(base, **patch)
        out.append(base)
    return out


def live_rows(rows, log, sid, window):
    """实时窗原文按当前窗口状态实时编号；最近记录只用来补连发/工具显示。"""
    numbered = list(wm._project_display_numbered(rows, request_log=log, sid=sid, stickers=True,
                                                 window=window))
    data = _latest(log, sid)
    if not data:
        return numbered
    raw_sid = window.raw_sid(sid) or ""
    if data.get("decision_only"):
        legacy = decision_rows(rows, data, decision_input(window, sid, data), raw_sid)
        return _carry_display(numbered, legacy)
    context = _context(data)
    if not context:
        return numbered
    out = _align(rows, context, raw_sid, identities=_context_identities(data, context))
    pretty_tails = _pretty_bursts(data, context, raw_sid, out)
    merged = _carry_display(numbered, out)
    trace = data.get("trace") or {}
    if (not data.get("event_id") or data["event_id"] != trace.get("event_id")
            or normalize_sid(trace.get("sid") or "") != normalize_sid(sid)):
        return merged
    tail = _window_tail(window, sid, context)
    observed = _wire_attachments(window, sid, data.get("event_id"))
    steps = _steps(data, copy.deepcopy(trace), context, tail, raw_sid, observed, pretty_tails)
    matched = _unique(steps + [m for m in tail if m.get("role") == "assistant" and not m.get("tool_calls")])
    here = _unique(rows)
    attachments = {}
    for row in steps:
        by_call = row.get("tool_media_by_call")
        if not isinstance(by_call, dict):
            continue
        for cid, media_row in by_call.items():
            if cid and isinstance(media_row, dict):
                attachments.setdefault(("tool", str(cid)), []).append(media_row)
    result = []
    for i, row in enumerate(out):
        base = merged[i] if i < len(merged) else row
        key = _key(row)
        original = matched.get(key) if here.get(key) and key else None
        if original and original.get("role") == "assistant" and "content" in original:
            base = dict(base, raw_original=original["content"])
        elif original:
            base = dict(base, **original)
        result.append(base)
        if original and key in attachments:
            # 紧跟所属工具结果行插入它自己的附图行：标上来源，main 据此切分。
            for media_row in attachments[key]:
                result.append(dict(media_row, _live_extra=True))
    return result
