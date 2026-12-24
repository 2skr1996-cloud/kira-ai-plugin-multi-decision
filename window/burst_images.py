"""待发连发图片折叠（窗口设置「连发图片」）。

同一人在本轮待发里连续发的图片消息合计超过保留张数（设置项
burst_images_keep，默认 BURST_LIMIT = 3）时，只把前几张发给模型，
其余留给 view_images 工具按需取回。分组只统计本轮待发的消息，窗口里已有的
历史图片不参与；页面和记录读的是窗口原文，不受这里影响。
"""
from __future__ import annotations

import math
import re

#: 同一组连发最多发给模型几张（默认值；实际取值走设置项 burst_images_keep）
BURST_LIMIT = 3

_UID_RE = re.compile(r"user_id:\s*([^,\]\n]+)")
_NICK_RE = re.compile(r"user_nickname:\s*([^,\]\n]+)")

BURST_HINT_RE = re.compile(
    r"（这组连发图片还有 \d+ 张没发(?:，需要看就调用 view_images)?）"
)

#: 连发提示里写着的张数（「还有 N 张没发」）
_BURST_LEFT_RE = re.compile(r"这组连发图片还有 (\d+) 张没发")
#: 纯图片消息里允许出现、不是正文的文字段：图号 / 表情标签、未附图占位
_LABEL_RE = re.compile(
    r"^(?:〔(?:同)?图 #\d+〕|\[(?:同)?表情 #\d+\]"
    r"|〔图片超出上限，本轮未附图〕|〔图片本轮未附上〕)$"
)
#: 图片处理给每条消息补的随图说明，不算正文
_NOTE_RE = re.compile(
    r"^（(?:这组连发图片还有 \d+ 张没发(?:，需要看就调用 view_images)?"
    r"|这条转发还有 \d+ 张图没发(?:，需要看就调用 view_forward)?"
    r"|另有 \d+ 张动图按设置没有发给模型"
    r"|引用的那条已经不在窗口里(?:，需要看就调用 view_quote)?"
    r"|引用的那条是转发(?:，需要看就调用 view_forward)?"
    r"|这张是动图，按设置没有发给模型"
    r"|动图 · .*)）$"
)
#: 宿主贴在图片前的文字占位，不算正文
_PLACEHOLDER_RE = re.compile(
    r"\[(?:图片|Image attached|表情|Sticker(?: attached|:[^\]\r\n]*)?)\]"
)
_IMAGE_PLACEHOLDER_RE = re.compile(r"\[(?:图片|Image attached)\]")
#: 表情/贴纸占位：和图片占位一样是历史行里被洗掉图片后的空壳，但单看占位分不出
#: 是纯表情消息还是连发组里的一张，补图时只认折叠计划成员或挨着真图片的组。
_STICKER_PLACEHOLDER_RE = re.compile(r"\[(?:表情|Sticker(?: attached|:[^\]\r\n]*)?)\]")
_STICKER_LABEL_RE = re.compile(r"\[(?:同)?表情 #\d+\]")
_IMAGE_TYPES = ("image_url", "image", "kira_image_ref", "input_image")
_HEAD_MID_RE = re.compile(r"\[message_id:\s*([^\]\n]+)\]")
_HEAD_TIME_RE = re.compile(r"^(\s*)(\[[^\]\r\n]*\d{1,2}:\d{2}[^\]\r\n]*\])(?=\s*\[message_id:)")
_LINK_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def is_link_image_burst_skip(text: str, image_count: int) -> bool:
    """带链接的单图消息不参与连发折叠分组，并会打断前后连发。"""
    try:
        cnt = int(image_count or 0)
    except (TypeError, ValueError):
        cnt = 0
    if cnt != 1:
        return False
    raw = str(text or "")
    split = split_user_header(raw)
    body = split[1] if split is not None else raw
    return bool(_LINK_RE.search(body))


def sender_key_of(text: str) -> str:
    """从一行消息原文里取发送者标识（优先 user_id，没有再用昵称）。"""
    raw = str(text or "")
    m = _UID_RE.search(raw)
    if m and m.group(1).strip():
        return "uid:" + m.group(1).strip()
    m = _NICK_RE.search(raw)
    if m and m.group(1).strip():
        return "nick:" + m.group(1).strip()
    return ""


def burst_hint(left: int, with_tool: bool = True) -> str:
    """只给模型看的连发提示，固定文案方便页面投影剥掉。"""
    if left <= 0:
        return ""
    if with_tool:
        return "（这组连发图片还有 %d 张没发，需要看就调用 view_images）" % left
    return "（这组连发图片还有 %d 张没发）" % left


def plan_burst(entries, limit: int = BURST_LIMIT):
    """按顺序给待发消息分组，返回需要折叠的组。

    entries 是按消息顺序排好的 [(message_id, sender_key, image_count)]，只放本轮待发。
    同一发送者的图片消息连成一组（同一发送者自己插的纯文字不打断，换人就另起一组）；
    中间夹了其他发送者的发言、或遇到显式断点（`mid` 为空）都会打断连发；
    合计超过 limit 张才算一组，并给出每条消息最多留几张、以及所在组的最后一
    条消息给提示用。消息没有发送者标识时单独成组，不跟别人并。
    """
    groups, run, sender = [], [], ""
    for item in entries or ():
        mid = str(item[0] or "").strip()
        who = str(item[1] or "").strip()
        try:
            count = int(item[2] or 0)
        except (TypeError, ValueError):
            count = 0
        if not mid:
            if run:
                groups.append(run)
                run, sender = [], ""
            continue
        if not who:
            who = "\x00" + mid
        if count <= 0:
            # 其他人（或无发送者）的非图片消息必须打断连发；同发送者纯文字不打断。
            if run and who != sender:
                groups.append(run)
                run, sender = [], ""
            continue
        if not run or who == sender:
            run.append({"mid": mid, "sender": who, "count": count})
            sender = who
        else:
            groups.append(run)
            run = [{"mid": mid, "sender": who, "count": count}]
            sender = who
    if run:
        groups.append(run)
    plans = []
    for run in groups:
        total = sum(m["count"] for m in run)
        if total <= limit:
            continue
        left = limit
        caps, last_mid = {}, ""
        for m in run:
            allowed = min(m["count"], max(0, left))
            caps[m["mid"]] = allowed
            left -= allowed
            if allowed < m["count"]:
                last_mid = m["mid"]
        plans.append({
            "members": run,
            "caps": caps,
            "total": total,
            "hidden": total - limit,
            "last_mid": last_mid or run[-1]["mid"],
        })
    return plans


def strip_burst_hint(parts):
    """去掉 list content 里旧的连发提示段（幂等重排用）。"""
    if not isinstance(parts, list):
        return parts
    out = [p for p in parts
           if not (isinstance(p, dict) and p.get("type") == "text"
                   and BURST_HINT_RE.fullmatch(str(p.get("text") or "").strip()))]
    return out


def burst_hint_count(text: str) -> int:
    """连发提示里写的「还有 N 张没发」；没有提示返回 0。"""
    m = _BURST_LEFT_RE.search(str(text or ""))
    if not m:
        return 0
    try:
        return max(0, int(m.group(1)))
    except (TypeError, ValueError):
        return 0


def burst_hint_has_tool(text: str) -> bool:
    """这条连发提示里有没有叫模型去调 view_images。"""
    return "view_images" in str(text or "")


def _row_val(row, key, default=None):
    if isinstance(row, dict):
        return row.get(key, default)
    return getattr(row, key, default)


def _with_row_content(row, parts):
    """换掉一条消息的 content；dict 与 pydantic 对象都支持。"""
    if isinstance(row, dict):
        out = dict(row)
        out["content"] = parts
        return out
    try:
        return row.model_copy(update={"content": parts})
    except Exception:
        return row


def _part_kind(part) -> str:
    if isinstance(part, dict):
        return str(part.get("type") or "")
    return str(getattr(part, "type", "") or "")


def _part_text(part) -> str:
    if isinstance(part, str):
        return part
    if _part_kind(part) != "text":
        return ""
    if isinstance(part, dict):
        return str(part.get("text") or "")
    return str(getattr(part, "text", "") or "")


def _is_hint_part(part) -> bool:
    if _part_kind(part) != "text":
        return False
    return bool(BURST_HINT_RE.fullmatch(_part_text(part).strip()))


def _with_part_text(part, text):
    """换掉一个 content part 的 text，不改进来的 part 本身。"""
    if isinstance(part, dict):
        return dict(part, text=text)
    try:
        return part.model_copy(update={"text": text})
    except Exception:
        return part


def _replace_head_timestamp(raw: str, new_ts: str) -> str:
    """把消息头最前面的 [时间] 换成 new_ts，其余原文一个字不动。"""
    if not new_ts:
        return raw
    match = _HEAD_TIME_RE.match(raw)
    if not match:
        return raw
    return match.group(1) + new_ts + raw[match.end():]


def _strip_inline_burst_hints(text: str):
    """摘掉正文里夹着的连发提示，返回 (清理后的文本, 最大张数, 是否带工具名)。

    只按命中区间切片拼接，其他文字原样保留；被摘掉的提示前面紧挨着的
    换行也一并算作这条提示的一部分拿走，免得留下空行。
    """
    raw = str(text or "")
    max_hint, with_tool = 0, False
    out, pos = [], 0
    for m in BURST_HINT_RE.finditer(raw):
        start = m.start()
        while start > pos and raw[start - 1] in "\r\n":
            start -= 1
        out.append(raw[pos:start])
        pos = m.end()
        cnt = burst_hint_count(m.group(0))
        if cnt > 0:
            max_hint = max(max_hint, cnt)
        with_tool = with_tool or burst_hint_has_tool(m.group(0))
    if not out:
        return raw, 0, False
    out.append(raw[pos:])
    return "".join(out), max_hint, with_tool


def _content_parts(content):
    """把一条消息的 content 统一看成 part 列表；纯字符串也能当一段正文用。"""
    if isinstance(content, list):
        return content
    if isinstance(content, str) and content:
        return [{"type": "text", "text": content}]
    return []


def split_user_header(text: str):
    """把一条 user 消息拆成 (消息头, 头后面的正文)；不是聊天消息头返回 None。

    括号配平着剥：昵称里带 `]`（`[%ĀĀ␇Ö]我在未来，等你`）也不会截断。
    消息头到 `|` 为止：竖线后面的方括号算正文（[Forward …]、[Reply ID: …]、[图片] 占位），
    不能当消息头吞掉，否则合并连发时会把转发/引用正文弄丢。
    """
    s = str(text or "")
    if "[message_id:" not in s:
        return None
    i, n = 0, len(s)
    head_end = n
    while i < n:
        ch = s[i]
        if ch in " \t\r\n":
            i += 1
            continue
        if ch == "|":
            head_end = i
            break
        if ch != "[":
            head_end = i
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
            head_end = i
            break
        i = end + 1
    head = s[:head_end]
    if "[message_id:" not in head:
        return None
    body = s[head_end:]
    if body.startswith("|"):
        body = body[1:]
    return head, body.lstrip(" \t\r\n")


def image_burst_info(row):
    """一条纯图片 user 消息的合并信息；带正文、不是 user 的都返回 None。

    连发折叠后整条都没发出去的消息（0 张图、只剩消息头和连发提示）也算：
    它仍是同一组里的一条纯图片消息，要跟着相邻成员并成一条。
    """
    return _burst_row_info(row, allow_placeholder_only=False)


def _burst_row_info(row, *, allow_placeholder_only: bool = False):
    """同 image_burst_info，但可额外认出只剩图片占位、0 图 0 提示的折叠成员。

    allow_placeholder_only 只给 merge_image_bursts 用：这样的行先标成
    placeholder_only 交给上层决定能不能被并进去，单独存在时仍不算纯图消息。
    """
    if str(_row_val(row, "role") or "") != "user":
        return None
    parts = _content_parts(_row_val(row, "content"))
    if not parts:
        return None
    head_index, header = -1, ""
    head_body = ""
    images, hint, with_tool = 0, 0, False
    has_placeholder = False
    has_image_placeholder = False
    has_sticker_placeholder = False
    for i, part in enumerate(parts):
        kind = _part_kind(part)
        if kind in _IMAGE_TYPES:
            images += 1
            continue
        if kind != "text":
            return None
        raw = _part_text(part)
        if head_index < 0 and "[message_id:" in raw:
            split = split_user_header(raw)
            if split is None:
                return None
            header, body = split
            body_clean, h_cnt, h_tool = _strip_inline_burst_hints(body)
            if h_cnt > 0:
                hint = max(hint, h_cnt)
                with_tool = with_tool or h_tool
            head_index = i
            rest = _PLACEHOLDER_RE.sub("", body_clean).strip()
            if rest and not (_LABEL_RE.fullmatch(rest) or _NOTE_RE.fullmatch(rest)):
                return None
            has_placeholder = bool(_PLACEHOLDER_RE.search(body_clean) or _LABEL_RE.fullmatch(rest))
            has_image_placeholder = bool(_IMAGE_PLACEHOLDER_RE.search(body_clean))
            has_sticker_placeholder = bool(_STICKER_PLACEHOLDER_RE.search(body_clean)
                                           or _STICKER_LABEL_RE.fullmatch(rest))
            head_body = body_clean
            continue
        stripped = raw.strip()
        if _is_hint_part(part):
            hint = max(hint, burst_hint_count(stripped))
            with_tool = with_tool or burst_hint_has_tool(stripped)
            continue
        if not stripped or _LABEL_RE.fullmatch(stripped) or _NOTE_RE.fullmatch(stripped):
            continue
        return None
    if head_index < 0:
        return None
    placeholder_only = bool(images <= 0 and hint <= 0)
    if placeholder_only and not (allow_placeholder_only and has_placeholder):
        return None
    m = _HEAD_MID_RE.search(header)
    tm = _HEAD_TIME_RE.match(header)
    time_bracket = tm.group(2) if tm else ""
    return {
        "sender": sender_key_of(header),
        "mid": m.group(1).strip() if m else "",
        "header": header,
        "body": head_body,
        "head_index": head_index,
        "time_bracket": time_bracket,
        "images": images,
        "hint": hint,
        "with_tool": with_tool,
        "placeholder_only": placeholder_only,
        "has_image_placeholder": has_image_placeholder,
        "has_sticker_placeholder": has_sticker_placeholder,
    }


def _with_row_meta(row, key, value):
    """给合并后的行挂元数据（只挂 dict 行；pydantic 对象原样返回，不改请求行）。"""
    if not isinstance(row, dict):
        return row
    out = dict(row)
    out[key] = value
    return out


def _merge_run(run, infos):
    """把一个连发组的几条消息并成一条（保留第一条的消息头）。"""
    parts, hint, with_tool = [], 0, False
    latest_ts_bracket = next((inf.get("time_bracket") or "" for inf in reversed(infos)
                              if inf.get("time_bracket")), "")
    for idx, (row, info) in enumerate(zip(run, infos)):
        for pi, part in enumerate(_content_parts(_row_val(row, "content"))):
            if idx == 0 and pi == info["head_index"]:
                raw = _part_text(part)
                raw, h_cnt, h_tool = _strip_inline_burst_hints(raw)
                if h_cnt > 0:
                    hint = max(hint, h_cnt)
                    with_tool = with_tool or h_tool
                if latest_ts_bracket:
                    raw = _replace_head_timestamp(raw, latest_ts_bracket)
                parts.append(_with_part_text(part, raw))
                continue
            if idx > 0 and pi == info["head_index"]:
                _, h_cnt, h_tool = _strip_inline_burst_hints(_part_text(part))
                if h_cnt > 0:
                    hint = max(hint, h_cnt)
                    with_tool = with_tool or h_tool
                # Preserve per-image placeholder on unnumbered rows; numbered
                # rows and 0-image folded rows emit nothing.
                if info["images"] > 0:
                    ph = "".join(_PLACEHOLDER_RE.findall(info.get("body") or ""))
                    if ph:
                        parts.append({"type": "text", "text": ph})
                continue
            if _is_hint_part(part):
                text = _part_text(part).strip()
                hint = max(hint, burst_hint_count(text))
                with_tool = with_tool or burst_hint_has_tool(text)
                continue
            parts.append(part)
    if hint > 0:
        parts.append({"type": "text", "text": burst_hint(hint, with_tool)})
    merged = _with_row_content(run[0], parts)
    if isinstance(merged, dict):
        latest_ts = None
        for row in reversed(run):
            ts = _row_val(row, "ts")
            if isinstance(ts, bool) or not isinstance(ts, (int, float)):
                continue
            if not math.isfinite(ts) or ts <= 0:
                continue
            latest_ts = ts
            break
        if latest_ts is not None:
            merged["ts"] = latest_ts
    return merged


def merge_image_bursts(rows):
    """把紧挨着的同一 sender 纯图片 user 消息合成一条（只用于请求与记录投影）。

    返回 (merged_rows, mapping, members)：
      merged_rows 没有合并的行原对象原样留下；
      mapping 原下标 → 合并后下标，末尾多一个 len(rows) 的哨兵；
      members {合并后下标: [成员 message_id, ...]}，只记真正合并过的组。
    """
    items = list(rows or [])
    infos = [_burst_row_info(row, allow_placeholder_only=True) for row in items]
    # Bridge 0-image/0-hint folded members only when they sit inside a same-sender
    # block that actually carries a burst hint (never merge standalone [图片] text rows).
    idx_scan = 0
    while idx_scan < len(infos):
        inf = infos[idx_scan]
        if inf is None or not inf["sender"]:
            if inf is not None and inf.get("placeholder_only"):
                infos[idx_scan] = None
            idx_scan += 1
            continue
        end_scan = idx_scan + 1
        while (end_scan < len(infos) and infos[end_scan] is not None
               and infos[end_scan]["sender"] == inf["sender"]):
            end_scan += 1
        last_hint = max((k for k in range(idx_scan, end_scan) if infos[k]["hint"] > 0), default=-1)
        has_real = any(not infos[k].get("placeholder_only") for k in range(idx_scan, end_scan))
        if last_hint >= 0 and has_real:
            for k in range(idx_scan, end_scan):
                if infos[k].get("placeholder_only") and k > last_hint:
                    infos[k] = None
        else:
            for k in range(idx_scan, end_scan):
                if infos[k].get("placeholder_only"):
                    infos[k] = None
        idx_scan = end_scan
    out, mapping, members = [], [0] * (len(items) + 1), {}
    merged_to_head = {}
    i = 0
    while i < len(items):
        info = infos[i]
        j = i + 1
        if info is not None and info["sender"]:
            while j < len(items):
                nxt = infos[j]
                if nxt is None or nxt["sender"] != info["sender"]:
                    break
                j += 1
        at = len(out)
        if j - i > 1:
            mids = [infos[k]["mid"] for k in range(i, j)]
            head_mid = str(infos[i]["mid"] or "").strip()
            if head_mid:
                for k in range(i + 1, j):
                    member_mid = str(infos[k]["mid"] or "").strip()
                    if member_mid and member_mid != head_mid:
                        merged_to_head[member_mid] = head_mid
            out.append(_with_row_meta(_merge_run(items[i:j], infos[i:j]),
                                      "burst_members", mids))
            members[at] = mids
            for k in range(i, j):
                mapping[k] = at
        else:
            out.append(items[i])
            mapping[i] = at
        i = j
    mapping[len(items)] = len(out)
    if merged_to_head:
        for idx, row in enumerate(out):
            content = _row_val(row, "content")
            if not isinstance(content, list):
                continue
            new_parts, changed = [], False
            for part in content:
                reanchor = getattr(part, "reanchor", None)
                anchor = getattr(part, "anchor", None)
                if (callable(reanchor) and isinstance(anchor, tuple) and len(anchor) == 2
                        and str(anchor[0]) in merged_to_head):
                    new_parts.append(reanchor((merged_to_head[str(anchor[0])], anchor[1])))
                    changed = True
                else:
                    new_parts.append(part)
            if changed:
                out[idx] = _with_row_content(row, new_parts)
    return out, mapping, members


#: 待发合并不收的东西：转发 / 引用 / 卡片都不是纯图片消息
_PENDING_SKIP_TOKENS = ("[Forward", "[Reply", "[Json card")
#: 并过的待发原文里补的图片占位
_PENDING_IMAGE_TAG = "[图片]"


def _pending_image_refs(item) -> list:
    """待发条目上的图片引用：先看 display（原图/自带图），再退回 media_refs。"""
    if not isinstance(item, dict):
        return []
    display = item.get("display") if isinstance(item.get("display"), dict) else {}
    for key in ("orig_media", "own_media"):
        refs = display.get(key)
        if isinstance(refs, list) and refs:
            return [r for r in refs if isinstance(r, dict)]
    refs = item.get("media_refs")
    if isinstance(refs, list):
        return [r for r in refs if isinstance(r, dict)]
    return []


def _pending_pure_image_key(item) -> str:
    """纯图片待发条目的分组键（发送者）；不是纯图片、或者一张图都没有就返回空串。"""
    if not isinstance(item, dict):
        return ""
    if str(item.get("mark") or "") == "bot":
        return ""
    if item.get("files"):
        return ""
    raw = str(item.get("raw") or "")
    text = str(item.get("text") or "").strip()
    for token in _PENDING_SKIP_TOKENS:
        if token in text or token in raw:
            return ""
    body = BURST_HINT_RE.sub("", _PLACEHOLDER_RE.sub("", text)).strip()
    if body:
        return ""
    if not _pending_image_refs(item):
        return ""
    return str(item.get("sender") or "").strip() or sender_key_of(raw)


def _pending_merged_raw(run, total_images: int) -> str:
    """并过的待发原文：留第一条的消息头，时间换成最新的那条，正文补够图片占位。"""
    raw = str((run[0] or {}).get("raw") or "")
    last_raw = str((run[-1] or {}).get("raw") or "")
    match = _HEAD_TIME_RE.match(last_raw)
    if match:
        raw = _replace_head_timestamp(raw, match.group(2))
    body = _PENDING_IMAGE_TAG * max(1, int(total_images or 0))
    head, sep, _tail = raw.partition(" | ")
    if sep:
        return head + sep + body
    return (raw.rstrip() + " | " + body) if raw.strip() else body


def _merge_pending_run(run):
    """把一组连发的待发条目并成一条。入参里的 dict 一个都不改。"""
    merged = dict(run[0])
    merged["ts"] = run[-1].get("ts", merged.get("ts"))
    mids = []
    for r in run:
        match = _HEAD_MID_RE.search(str((r or {}).get("raw") or ""))
        mid = match.group(1).strip() if match else ""
        if mid:
            mids.append(mid)
    if len(mids) > 1:
        merged["burst_members"] = mids
    # 每条成员的图各带自己的 group（lib-3.js 靠它在两组图之间画竖向分割线）
    refs = []
    for gi, r in enumerate(run):
        for ref in ((r or {}).get("media_refs") or []):
            if isinstance(ref, dict):
                one = dict(ref)
                one["group"] = gi
                refs.append(one)
    merged["media_refs"] = refs
    shown = refs
    if any(isinstance((r or {}).get("display"), dict) for r in run):
        first = (run[0] or {}).get("display")
        display = dict(first) if isinstance(first, dict) else {}
        combined = []
        for gi, r in enumerate(run):
            d = (r or {}).get("display")
            d = d if isinstance(d, dict) else {}
            one_refs = d.get("orig_media") or d.get("own_media") or ((r or {}).get("media_refs") or [])
            for ref in one_refs:
                if isinstance(ref, dict):
                    copy = dict(ref)
                    copy["group"] = gi
                    combined.append(copy)
        if combined:
            shown = combined
            display["own_media"] = [dict(x) for x in combined]
            display["orig_media"] = [dict(x) for x in combined]
            display["unassigned_media"] = []
            display["own_media_known"] = True
            display["source"] = "burst_merged"
            merged["display"] = display
    total = len(shown) or sum(max(1, len(_pending_image_refs(r))) for r in run)
    merged["raw"] = _pending_merged_raw(run, total)
    return merged


def materialize_burst_images(rows, resolve_refs, caps=None):
    """给同发送者连成组的纯图占位历史消息补上已解析的图片引用（只复制行，不改入参）。

    一些历史消息在窗口里只剩 `| [图片]` 文本（图片靠消息号回查），合并函数看不到
    图片 part，就会把整组放过；这里只给至少两条相邻、同发送者的纯图成员组里
    没有内联图片的占位行补图，按 resolve_refs(mid, row) 返回的原始顺序排列，
    caps 为折叠计划里这条消息实际留给模型的张数。单条、带正文都不碰。

    表情/贴纸占位（`| [表情]`）也是图片壳：只有折叠计划（caps）里的成员、或这个
    同发送者纯图组里另有真正的图片成员时才补。否则两条单独的表情消息会被错并成
    一组连发图；而连发组首条是表情时，漏补会让实时窗合并行少掉第一张、投影把
    真正已发给模型的那张标成「未进入上下文」，跟快照对不上。"""
    items = list(rows or [])
    infos = [_burst_row_info(row, allow_placeholder_only=True) for row in items]
    caps = caps if isinstance(caps, dict) else {}
    out = list(items)

    def _image_member(_info):
        return (isinstance(_info, dict) and bool(_info.get("sender"))
                and (int(_info.get("images") or 0) > 0
                     or bool(_info.get("has_image_placeholder"))))

    def _sticker_member(_info):
        return (isinstance(_info, dict) and bool(_info.get("sender"))
                and int(_info.get("images") or 0) <= 0
                and bool(_info.get("has_sticker_placeholder")))

    def _planned(_info):
        return str(_info.get("mid") or "").strip() in caps

    i = 0
    while i < len(items):
        info = infos[i]
        if not (isinstance(info, dict) and bool(info.get("sender"))
                and (_image_member(info) or _sticker_member(info))):
            i += 1
            continue
        sender = info.get("sender")
        j = i + 1
        while j < len(items):
            nxt = infos[j]
            if not (isinstance(nxt, dict) and nxt.get("sender") == sender
                    and (_image_member(nxt) or _sticker_member(nxt))):
                break
            j += 1
        has_picture = any(_image_member(infos[k]) for k in range(i, j))
        refill = [k for k in range(i, j)
                  if int(infos[k].get("images") or 0) <= 0
                  and (infos[k].get("has_image_placeholder")
                       or (_sticker_member(infos[k])
                           and (_planned(infos[k]) or has_picture)))]
        if j - i < 2 or not refill:
            i = j
            continue
        for k in refill:
            row, kinfo = items[k], infos[k]
            mid = str(kinfo.get("mid") or "").strip()
            if not mid:
                continue
            try:
                refs = resolve_refs(mid, row) or []
            except Exception:
                refs = []
            clean = []
            for ref in refs:
                if not isinstance(ref, dict):
                    continue
                path = str(ref.get("path") or "").strip()
                if not path or ref.get("missing"):
                    continue
                clean.append({"type": "kira_image_ref", "path": path,
                              "mime_type": str(ref.get("mime_type") or ref.get("mime") or "")})
            if mid in caps:
                try:
                    clean = clean[:max(0, int(caps.get(mid) or 0))]
                except (TypeError, ValueError):
                    clean = []
            if not clean:
                continue
            content = _row_val(row, "content")
            parts = _content_parts(content)
            if isinstance(content, list):
                new_parts = list(parts) + clean
            elif isinstance(content, str) and content:
                new_parts = [{"type": "text", "text": content}] + clean
            else:
                continue
            out[k] = _with_row_content(row, new_parts)
        i = j
    return out


def merge_pending_image_bursts(pending_rows):
    """把待发队列里紧挨着的同发送者纯图片条目并成一条（只影响页面显示）。

    返回 ``(rows, changed)``：没并过的条目原样留在结果里，并过的是新 dict，
    入参列表和里面的 dict 都不动。
    """
    rows = list(pending_rows or [])
    out, i = [], 0
    while i < len(rows):
        key = _pending_pure_image_key(rows[i])
        j = i + 1
        if key:
            while j < len(rows) and _pending_pure_image_key(rows[j]) == key:
                j += 1
        if j - i > 1:
            out.append(_merge_pending_run(rows[i:j]))
        else:
            out.append(rows[i])
        i = j
    return out, len(out) != len(rows)
