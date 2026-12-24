"""Read-only Web ownership projection; never rewrite model media or message chains."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path

_MAX_IDS = 900  # Sid/limit plus ids stay below SQLite's legacy 999-variable limit.
_MAX_ROWS = 4096
_MAX_CHAIN_BYTES = 2 * 1024 * 1024
# 摘要轮只在序列化消息最前面加 [N]；保留行首约束，不去正文或引用里找消息 ID。
_OWNER_HEAD = re.compile(
    r'^\s*(?:\[[0-9]+\] )?(?:\[(?:(?:\d{4}-\d{2}-\d{2} )?\d{1,2}:\d{2}(?::\d{2})?'
    r'|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{1,2} \d{4} '
    r'\d{1,2}:\d{2}(?::\d{2})? (?:Mon|Tue|Wed|Thu|Fri|Sat|Sun))\]\s*)?'
    r'(?:\[message_id:\s*([^\]\s]+)\]|<msg\b[^>]*\bmessage_id=["\']([^"\']+)["\'])',
    re.I,
)
_REPLY_HEAD = re.compile(r"^\s*\[Reply ID:\s*([^\]\s]+)", re.I)
_LEAF_TYPES = {"text", "at", "emoji", "notice", "poke", "record", "file", "video", "json"}
_MAX_FILE_CARDS = 8
# 派生图名是 mdp_<源图内容 sha1 前 32 位>_<tag>.jpg（window/manager.py 的 _derive_media），
# 插件缓存里的原图文件名就是源图内容 sha1，所以这个摘要能精确对回原图（用户 m18926）。
_DERIVED_DIGEST = re.compile(r"(?:^|/)derived/mdp_([0-9a-f]{16,40})_", re.I)


def content_text(content) -> str:
    """Extract only text parts, never a Python repr of structured content."""
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        return "\n".join(
            part["text"] for part in content
            if isinstance(part, dict) and part.get("type") == "text"
            and isinstance(part.get("text"), str)
        )
    return ""




def message_id(item, *, text_of_content=None) -> str:
    """Return the explicit id or the first outer owner header, never a quoted id."""
    if not isinstance(item, dict):
        return ""
    for key in ("message_id", "platform_message_id"):
        value = item.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value).strip()
    extract = text_of_content or content_text
    for key in ("text", "content", "raw"):
        try:
            text = extract(item.get(key))
        except Exception:
            continue
        match = _OWNER_HEAD.match(text) if isinstance(text, str) else None
        if match:
            return str(match.group(1) or match.group(2) or "").strip()
    return ""


def read_native_rows(raw_sid: str, message_ids, *, db_path=None, timeout: float = 0.25) -> dict[str, dict]:
    """Read one bounded exact-(raw sid, mid) batch, without caches or writes.

    Missing/locked/malformed records remain unknown and may be retried next GET.
    db_path injection keeps standalone tests away from the real application DB.
    """
    if not isinstance(raw_sid, str) or not raw_sid:
        return {}
    want = []
    seen = set()
    for index, value in enumerate(message_ids or ()):
        if index >= _MAX_ROWS:
            break
        if not isinstance(value, (str, int)):
            continue
        mid = str(value).strip()
        if mid and mid not in seen:
            want.append(mid)
            seen.add(mid)
        if len(want) >= _MAX_IDS:
            break
    if not want:
        return {}
    conn = None
    out = {}
    try:
        budget = min(1.0, max(0.01, float(timeout)))
        deadline = time.monotonic() + budget
        if db_path is None:
            from core.utils.path_utils import get_data_path

            db_path = Path(get_data_path()) / "data.db"
        uri = Path(db_path).resolve().as_uri()
        # SQLite on Windows rejects URI authorities other than localhost; a UNC
        # path belongs in the filename with an empty authority, not in the host.
        if uri.startswith("file://") and not uri.startswith("file:///"):
            uri = "file:////" + uri[len("file://"):]
        uri += "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=budget)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        placeholders = ",".join("?" for _ in want)
        cursor = conn.execute(
            "SELECT session_id, platform_message_id, chain, sender_name, timestamp "
            "FROM messages WHERE session_id = ? AND platform_message_id IN ("
            + placeholders + ") ORDER BY timestamp DESC, rowid DESC LIMIT ?",
            [raw_sid, *want, _MAX_ROWS],
        )
        for row in cursor:
            if time.monotonic() >= deadline:
                break
            mid = str(row["platform_message_id"] or "")
            if row["session_id"] != raw_sid or mid not in seen or mid in out:
                continue
            encoded = row["chain"]
            if not isinstance(encoded, (str, bytes)) or len(encoded) > _MAX_CHAIN_BYTES:
                continue
            try:
                chain = json.loads(encoded)
            except (ValueError, TypeError, RecursionError):
                continue
            if not isinstance(chain, list):
                continue
            out[mid] = dict(row)
            out[mid]["chain"] = chain
            if len(out) == len(want):
                break
    except Exception:
        # This observation-only projection must never make /window fail.
        pass
    finally:
        if conn is not None:
            conn.close()
    return out




def quote_only_media_target(chain) -> str:
    """Prove images in this native chain belong only to its single outer Reply."""
    if not isinstance(chain, list) or not chain or len(chain) > _MAX_ROWS:
        return ""
    target, children = "", None
    for part in chain:
        if not isinstance(part, dict):
            return ""
        kind = part.get("type")
        if kind == "reply":
            mid = part.get("message_id")
            if target or not isinstance(mid, (str, int)) or isinstance(mid, bool):
                return ""
            target = str(mid).strip()
            children = part.get("chain")
            if not target or not isinstance(children, list):
                return ""
        elif (not isinstance(kind, str) or kind not in _LEAF_TYPES
                or any(key in part for key in ("chain", "chains", "children", "message_list"))
                or (kind == "emoji" and any(part.get(key) for key in ("file", "path", "url")))):
            return ""  # Direct attachments / Forward / unknown containers stay untouched.
    if not target:
        return ""
    stack = [(children, 0)]
    images, remaining = False, _MAX_ROWS
    while stack:
        parts, depth = stack.pop()
        if depth > 8 or len(parts) > remaining:
            return ""
        remaining -= len(parts)
        for part in parts:
            if not isinstance(part, dict):
                return ""
            kind = part.get("type")
            if kind == "reply" and isinstance(part.get("chain"), list):
                stack.append((part["chain"], depth + 1))
            elif kind in ("image", "sticker"):
                path = part.get("file") or part.get("path") or part.get("url")
                if not isinstance(path, str) or not path.strip():
                    return ""
                images = True
            elif (not isinstance(kind, str) or kind not in _LEAF_TYPES
                  or any(key in part for key in ("chain", "chains", "children", "message_list"))):
                return ""
    return target if images else ""


def _merge_slots(*sources):
    """Union alternate attachment views without dropping repeated occurrences."""
    out, counts = [], {}
    for refs in sources:
        local = {}
        for ref in refs if isinstance(refs, (list, tuple)) else ():
            if not isinstance(ref, dict):
                continue
            key = str(ref.get("url") or ref.get("path") or "")
            if not key and not ref.get("missing"):
                continue
            key = key or ("missing", str(ref.get("mime") or ""))
            local[key] = local.get(key, 0) + 1
            if local[key] > counts.get(key, 0):
                out.append(dict(ref))
        for key, count in local.items():
            counts[key] = max(counts.get(key, 0), count)
    return out



def _content_refs(item):
    """Only explicit original content parts; aggregate media fields are not proof."""
    for key in ("content", "raw"):
        content = item.get(key)
        if not isinstance(content, (list, tuple)):
            continue
        refs = []
        for part in content:
            if not isinstance(part, dict):
                return None
            kind = part.get("type")
            if kind == "text":
                continue
            if kind == "kira_image_ref":
                refs.append({"path": part.get("path"), "mime": part.get("mime_type") or part.get("mime") or ""})
            elif kind in ("image_url", "input_image"):
                value = part.get("image_url")
                refs.append({"url": value.get("url") if isinstance(value, dict) else value, "mime": ""})
            else:
                return None
        return refs
    return None


def _derived_digests(refs) -> list:
    """逐张给出模型侧那张图对应的源图内容摘要，不是派生图的位置留空串。

    派生图名里那 32 位就是源图内容 sha1 的前 32 位，插件缓存里的原图文件名正是
    源图内容 sha1，所以拿摘要去比文件名前缀就能把原图挑出来——用户 m18926 那张
    「并排两张一样的图」就是靠这个把压缩副本剔掉的。
    """
    out = []
    for ref in refs or []:
        if not isinstance(ref, dict):
            out.append("")
            continue
        path = str(ref.get("path") or ref.get("url") or "")
        hit = _DERIVED_DIGEST.search(path)
        out.append(hit.group(1).lower() if hit else "")
    return out


def raw_forward_proof_items(messages):
    """Retain unprepared snapshot content, never convert aggregate refs into parts."""
    return [dict(msg) if isinstance(msg, dict) else {"content": getattr(msg, "content", None)}
            for msg in messages or []]


def _public_ref(ref, raw_sid, public_media):
    """Resolve one media ref to the same public shape the rest of the page uses.

    Aggregate media often still points at a session_media path that the host has
    already cleaned; public_media swaps it for the plugin cache copy. Keeping the
    raw path here made the thumb fail and also hid the fact that a native-chain
    candidate was the same image under a different path.
    """
    path = str(ref.get("path") or ref.get("url") or "")
    mime = str(ref.get("mime") or ref.get("mime_type") or "")
    try:
        got = public_media(path, mime, raw_sid) if path else dict(ref)
    except Exception:
        got = {}
    if not isinstance(got, dict) or not (got.get("path") or got.get("url") or got.get("missing")):
        got = {"missing": 1, "path": path, "mime": mime} if path else {}
    return got


def _unassigned_media(item, raw_sid, public_media):
    refs = [_public_ref(ref, raw_sid, public_media)
            for ref in item.get("media") or [] if isinstance(ref, dict)]
    explicit = _content_refs(item) if "[Forward" in content_text(item.get("content") or item.get("raw")) else None
    pending = _merge_slots(item.get("media_refs"), explicit)
    converted = [_public_ref(ref, raw_sid, public_media)
                 for ref in pending if isinstance(ref, dict)]
    # 转发正文里的显式图引用是聊天里的真实顺序；聚合 media 是发给模型的那一份，
    # 图片会被排到贴纸前面（[image, sticker, sticker]），用户 m00593 的正文卡与
    # 引用卡因此错位一张。有显式引用时以它为准，聚合 media 只补缺。
    if explicit is not None:
        return _merge_slots(converted, refs)
    return _merge_slots(refs, converted)


def _direct_reply_from_text(text: str):
    # Only the beginning of the outer body can introduce a direct reply.
    split = re.split(r"\]\s*\|\s*", text, maxsplit=1)
    body = split[1] if len(split) == 2 else text
    match = _REPLY_HEAD.match(body)
    return {"id": match.group(1)} if match else None


def _forward_own_body(text: str):
    """Keep the existing Forward card syntax, removing only the outer Reply span."""
    split = re.split(r"\]\s*\|\s*", text, maxsplit=1)
    body = split[1] if len(split) == 2 else text
    xml = re.search(r"<text>([\s\S]*?)</text>", body, re.I)
    if xml:
        body = xml.group(1)
    match = _REPLY_HEAD.match(body)
    if match:
        depth = 0
        end = None
        for index, char in enumerate(body):
            if char == "[":
                depth += 1
            elif char == "]":
                depth -= 1
                if depth == 0:
                    end = index + 1
                    break
        if end is None:
            return None
        body = body[end:].lstrip()
    return body.strip() if "[Forward" in body else None


def _native_files(chain):
    """Native file parts as display-only cards (name/size/kind).

    The host's own text stays "\u6587\u4ef6" in the model context; only the Web view
    gets a file card, so no prompt byte changes.
    """
    out = []
    for part in chain if isinstance(chain, list) else ():
        if not isinstance(part, dict) or part.get("type") != "file":
            continue
        name = part.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        card = {"name": name.strip()[:260]}
        size = part.get("size")
        if isinstance(size, (int, float)) and not isinstance(size, bool) and size > 0:
            card["size"] = int(size)
        kind = part.get("file_type")
        if isinstance(kind, str) and kind.strip():
            card["kind"] = kind.strip()[:40]
        out.append(card)
        if len(out) >= _MAX_FILE_CARDS:
            break
    return out


def _native_display(chain, raw_sid: str, public_media):
    refs = []
    body = []
    nodes = 0
    needs_original_body = False
    direct = None
    for part in chain:
        if isinstance(part, dict) and part.get("type") == "reply":
            value = part.get("message_id")
            if isinstance(value, (str, int)) and str(value).strip():
                direct = {"id": str(value).strip()}
            break

    def walk(parts, depth=0):
        nonlocal nodes, needs_original_body
        if not isinstance(parts, list) or depth > 8:
            return False
        for part in parts:
            nodes += 1
            if nodes > 4096 or not isinstance(part, dict):
                return False
            kind = part.get("type")
            if not isinstance(kind, str):
                return False
            if kind == "reply":
                continue  # Including every image/text/Forward below this Reply.
            if kind == "forward":
                needs_original_body = True
                children = part.get("chains")
                if not isinstance(children, list) or not children:
                    return False  # Native serializers may retain only {type: forward}.
                for nested in children:
                    if not walk(nested, depth + 1):
                        return False
                continue
            if kind not in _LEAF_TYPES and kind not in {"image", "sticker"}:
                return False  # Unsupported containers are not evidence of zero images.
            if any(key in part for key in ("chain", "chains", "children", "message_list")):
                return False
            if kind in {"image", "sticker"} or (kind == "emoji" and part.get("file")):
                path = part.get("file") or part.get("path") or part.get("url")
                if not isinstance(path, str) or not path.strip():
                    return False
                mime = str(part.get("mime") or part.get("mime_type") or "")
                try:
                    ref = public_media(path, mime, raw_sid)
                except Exception:
                    ref = {}
                if not isinstance(ref, dict) or not (ref.get("path") or ref.get("url")):
                    # A known source path remains a missing-image hint, never known empty.
                    ref = {"missing": 1, "path": path, "mime": mime}
                refs.append(ref)
            elif kind == "text":
                value = part.get("text")
                if not isinstance(value, str):
                    return False
                body.append(value)
            elif kind == "at":
                body.append("@" + str(part.get("nickname") or part.get("pid") or "") + " ")
            elif kind == "emoji":
                # 用户 m16262 图3/图4：emoji 元素以前一律写成「[表情]」，emoji_id 被丢掉，
                # 页面（web/index.html 的 emojiFaces）没有编号就取不到 QQ 小黄脸，只剩一段
                # 灰字——344 这类新表情就是这么「显示不出来」的。有编号时照框架记忆里那种
                # 写法拼回去（[Emoji 344] / [Emoji 汪汪 (ID: 277)]），页面走同一条出图链路；
                # 没有编号才退回 [表情]。
                eid = ""
                for _k in ("emoji_id", "id", "emojiId", "face_id", "face", "code"):
                    _v = part.get(_k)
                    if _v is None:
                        continue
                    _t = str(_v).strip()
                    if _t.isdigit():
                        eid = _t
                        break
                name = ""
                for _k in ("emoji_desc", "name", "nickname", "summary", "desc"):
                    _v = part.get(_k)
                    if isinstance(_v, str) and _v.strip():
                        name = _v.strip()
                        break
                if eid:
                    body.append("[Emoji %s (ID: %s)]" % (name, eid) if name else "[Emoji %s]" % eid)
                else:
                    body.append("[表情]")
            else:
                # Video/file/record/JSON/notice/poke cards have richer existing text.
                # Known zero images is not proof that their own body is empty.
                needs_original_body = True
        return True

    known = walk(chain)
    return known, refs, direct, None if needs_original_body else "".join(body).strip()

# 昵称里可能带「]」（用户 m00456 的 [%ĀĀ␇Ö]我在未来，等你）：以前 [^\]\r\n]* 会在
# 第一个 ] 处截断，整条正文解析失败，转发证明明明在也用不上，引用卡只剩「内容未获取」。
_OWNER_NICK = r"(?:\[user_nickname:[^\r\n]*?\]\s*)?"
# 转发「还有 N 张图没发」是只给模型看的提示，跟着 content 进了正文；投影时按固定文案
# 剥掉（和 window/manager.py 的 _VIEW_HINT_RE 同一口径，那边不能反向依赖本模块）。
_VIEW_HINT_RE = re.compile(
    r"（这条转发还有 \d+ 张图没发(?:，需要看就调用 view_forward)?）"
    r"|（这组连发图片还有 \d+ 张没发(?:，需要看就调用 view_images)?）"
    r"|（另有 \d+ 张动图按设置没有发给模型）"
    r"|（引用的那条已经不在窗口里(?:，需要看就调用 view_quote)?）"
    r"|（引用的那条是转发(?:，需要看就调用 view_forward)?）"
)


def _owner_forward_body(original, mid, raw_sid):
    if (not isinstance(original, dict) or message_id(original) != mid
            or any(original.get(key) and original[key] != raw_sid for key in ("raw_sid", "session_id"))):
        return None
    bodies = []
    # content/raw are the original snapshot. text may have lost all image slots
    # in view_of, and may only stand alone when no original field was retained.
    keys = ("content", "raw") if any(original.get(k) is not None for k in ("content", "raw")) else ("text",)
    for key in keys:
        text = content_text(original.get(key))
        if not text:
            continue
        if len(text) > _MAX_CHAIN_BYTES:
            return None
        head = _OWNER_HEAD.match(text)
        if not head or str(head.group(1) or head.group(2) or "").strip() != mid:
            return None
        outer = re.fullmatch(r"\s*" + _OWNER_NICK + r"\|\s*([\s\S]*)", text[head.end():])
        if not outer:
            return None
        bodies.append(_VIEW_HINT_RE.sub("", outer.group(1)).strip())
    return bodies[0] if bodies and all(body == bodies[0] for body in bodies) else None


def _complete_forward(body):
    if (not isinstance(body, str) or len(body) > _MAX_CHAIN_BYTES
            or not re.match(r"^\[Forward\s+\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?\] [^\n]*:", body)
            or len(re.findall(r"\[Forward\b", body, re.I)) != 1
            or re.search(r"\[Reply\b", body, re.I)):
        return False
    depth = 0
    for index, char in enumerate(body):
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth < 0 or (depth == 0 and index != len(body) - 1):
                return False
    return depth == 0 and body.endswith("]")


_HOST_SLOT_RE = re.compile(r"\[image(?: attached)?\]", re.I)


def _forward_image_slots(body):
    """Count the image slots a rendered forward body really carries.

    The host renders one [Image attached] per image element and builds the
    content parts from those same elements, so the host spelling is the slot
    list. A literal [图片] inside a sender's own text (a magnet link ending in
    [图片], user m16262 图2) is text, not a slot: counting it moved the only
    image of that forward onto the entry above. Bodies that never use the host
    spelling come from the raw-node renderer, where [图片] is the slot marker.
    """
    host = len(_HOST_SLOT_RE.findall(body))
    return host if host else body.count("[图片]")


def _forward_node_slots(body):
    """Per-node image counts for one rendered forward body (0 = entry has none).

    Mirrors the card renderer's entry split ("\n\n" between entries) so the Web
    view can hand each image to the entry that really carried it instead of the
    first entry that happens to print a [图片].
    """
    if not isinstance(body, str) or not _complete_forward(body):
        return None
    nodes = re.split(r"\n{2,}", body[8:-1].lstrip(" \t:："))
    if any(_HOST_SLOT_RE.search(node) for node in nodes):
        return [len(_HOST_SLOT_RE.findall(node)) for node in nodes]
    return [node.count("[图片]") for node in nodes]


def _public_slots(refs, raw_sid, public_media):
    if not isinstance(refs, (list, tuple)) or len(refs) > _MAX_ROWS:
        return None
    out = []
    for ref in refs:
        if not isinstance(ref, dict) or ref.get("missing"):
            return None
        path = ref.get("path") or ref.get("url")
        if not isinstance(path, str) or not path:
            return None
        try:
            got = public_media(path, str(ref.get("mime") or ref.get("mime_type") or ""), raw_sid)
        except Exception:
            return None
        if (not isinstance(got, dict) or got.get("missing")
                or not (got.get("path") or got.get("url"))):
            return None
        out.append(dict(got))
    return out


def _forward_cache_display(original, mid, raw_sid, chain, public_media, display_proof_for_mid):
    """Authorize only independent original parts or a real fetch's sid-bound nodes.

    Aggregate media/media_refs and the old global mid cache are never evidence.
    v1 node order (including repeated files) is authoritative, not view_of's media.
    """
    if not raw_sid or chain != [{"type": "forward"}]:
        return None
    body = _owner_forward_body(original, mid, raw_sid)
    if body is None:
        return None
    refs = _content_refs(original)
    if refs:
        # Explicit original image parts are a separate, complete source. They may
        # not be paired with a placeholder or a truncated/Reply-containing body.
        # Host snapshots spell the same slot as [Image attached]; count those
        # (a literal [图片] in the sender's text is not a slot, see
        # _forward_image_slots) instead of normalizing the whole body.
        if not _complete_forward(body) or not 0 < _forward_image_slots(body) == len(refs):
            return None
        ready = _public_slots(refs, raw_sid, public_media)
        return (body, ready) if ready is not None else None
    if not callable(display_proof_for_mid):
        return None
    try:
        proof = display_proof_for_mid(raw_sid, mid)
    except Exception:
        return None
    if (not isinstance(proof, dict) or type(proof.get("version")) is not int or proof["version"] != 1
            or proof.get("raw_sid") != raw_sid or proof.get("outer_mid") != mid
            or not isinstance(proof.get("res_id"), str) or not proof["res_id"]
            or len(proof["res_id"]) > 2048):
        return None
    nodes = proof.get("nodes")
    if not isinstance(nodes, list) or not 0 < len(nodes) <= 128:
        return None
    lines, refs = [], []
    for node in nodes:
        if not isinstance(node, dict):
            return None
        text, media = node.get("text"), node.get("media")
        if (not isinstance(text, str) or not text or len(text) > 65536
                or not isinstance(media, list) or text.count("[图片]") != len(media)
                or len(re.findall(r"\[图片\]|\[image(?: attached)?\]|\[CQ:image[^\]]*\]", text, re.I)) != len(media)):
            return None
        lines.append(text)
        refs.extend(media)
    canonical = "[Forward " + "\n\n".join(lines) + "]"
    if (proof.get("body") != canonical or not _complete_forward(canonical)
            or not 0 < len(refs) <= 256):
        return None
    # After a restart only the native empty shell can stand in for the canonical
    # fetched body. Only the host image marker spelling may differ; other text is exact.
    if body not in ("[Forward]", "[Forward message]") and body.replace("[Image attached]", "[图片]") != canonical:
        return None
    ready = _public_slots(refs, raw_sid, public_media)
    return (canonical, ready) if ready is not None else None


_BURST_HIDDEN_RE = re.compile(r"这组连发图片还有\s*(\d+)\s*张没发")


def _burst_hidden_count(text) -> int:
    match = _BURST_HIDDEN_RE.search(str(text or ""))
    return int(match.group(1)) if match else 0


def _mark_burst_orig(all_ready, model_refs, raw_sid, public_media):
    """把发给模型的几张按请求顺序排前面，其余标成没进上下文（用户 m45240）。

    张数已经核过，这里只认路径对得上的那几张；有一张对不上就整份照原样给，
    免得把没进上下文的图标错位置。
    """
    pool, sent = list(all_ready), []
    digests = _derived_digests(model_refs)
    if len(digests) != len(model_refs):
        digests = [""] * len(model_refs)
    for ref, digest in zip(model_refs, digests):
        if digest:
            # Derived model-side image: its cached original is named by the source digest.
            hit = next((item for item in pool
                        if str(item.get("path") or "").rsplit("/", 1)[-1].lower().startswith(
                            digest.lower())), None)
        else:
            want = str(_public_ref(ref, raw_sid, public_media).get("path") or "")
            hit = next((item for item in pool if want and str(item.get("path") or "") == want), None)
            if hit is None:
                _base = want.rsplit("/", 1)[-1].lower()
                hit = next((item for item in pool if _base and
                            str(item.get("path") or "").rsplit("/", 1)[-1].lower() == _base), None)
        if hit is None:
            return list(all_ready)
        pool.remove(hit)
        sent.append(hit)
    return [dict(item) for item in sent] + [dict(item, notctx=1) for item in pool]


def _merged_burst_orig(item, members, raw_sid, public_media,
                       burst_media_for_mid=None, original_media_for_mid=None):
    """连发合并行的美化档原图：按成员顺序拼，每条带 group，没进上下文的标 notctx。

    模型侧可能是压缩/派生后的那份（mdp_<源图摘要>），成员原图按摘要前缀认回；
    成员原图取不回、或跟模型侧那几张对不上时返回 []（调用方不采用）。"""
    sent_refs = [ref for ref in item.get("media") or [] if isinstance(ref, dict)]
    sent_content = [ref for ref in _content_refs(item) or [] if isinstance(ref, dict)]
    if not sent_refs:
        sent_refs = sent_content
    digests = []
    if sent_content and len(sent_content) == len(sent_refs):
        digests = _derived_digests(sent_content)
    if not any(digests) and sent_refs is not sent_content:
        digests = _derived_digests(sent_refs)
    if len(digests) != len(sent_refs):
        digests = [""] * len(sent_refs)
    sent_left = []
    for ref, digest in zip(sent_refs, digests):
        _pub = _public_ref(ref, raw_sid, public_media)
        _path = str(_pub.get("path") or _pub.get("url") or "")
        if _path:
            sent_left.append({"path": _path, "digest": str(digest or "").lower()})
    out, matched = [], 0
    for group, mid in enumerate(members):
        ready = []
        for fn in (burst_media_for_mid, original_media_for_mid):
            if not callable(fn):
                continue
            try:
                got = fn(mid) or []
            except Exception:
                got = []
            ready = [_public_ref(ref, raw_sid, public_media)
                     for ref in got if isinstance(ref, dict)]
            ready = [ref for ref in ready
                     if (ref.get("path") or ref.get("url")) and not ref.get("missing")]
            if ready:
                break
        if not ready:
            return []
        sent, hidden = [], []
        for ref in ready:
            _path = str(ref.get("path") or ref.get("url") or "")
            _base = _path.rsplit("/", 1)[-1].lower()
            _hit = None
            for _k, _cand in enumerate(sent_left):
                _dg = _cand.get("digest") or ""
                if _dg:
                    if _base.startswith(_dg):
                        _hit = _k
                        break
                elif _path == _cand.get("path") or (
                        _base and _base == str(_cand.get("path") or "").rsplit("/", 1)[-1].lower()):
                    _hit = _k
                    break
            if _hit is not None:
                sent_left.pop(_hit)
                matched += 1
                sent.append(dict(ref, group=group))
            else:
                hidden.append(dict(ref, group=group, notctx=1))
        out.extend(sent)
        out.extend(hidden)
    if sent_left or not matched or not out:
        return []
    return out


def _native_unavailable_count(chain) -> int:
    """宿主消息库 chain 里源站就没下载下来的图（file_type=unavailable）。"""
    items = chain
    if isinstance(items, (str, bytes, bytearray)):
        try:
            items = json.loads(items)
        except Exception:
            return 0
    if not isinstance(items, list):
        return 0
    count = 0
    for el in items:
        if not isinstance(el, dict):
            continue
        if str(el.get("type") or "") not in ("image", "sticker", "emoji"):
            continue
        if (str(el.get("file_type") or "") == "unavailable"
                or (not str(el.get("file") or "").strip()
                    and not str(el.get("url") or "").strip())):
            count += 1
    return count


def project_items(items, raw_sid: str, native_rows: dict, *, public_media, text_of_content=None,
                  forward_media_for_mid=None, forward_proof_items=None, forward_display_proof_for_mid=None,
                  original_media_for_mid=None, media_by_digest=None, burst_media_for_mid=None) -> list:
    """Copy API items and add display only; aggregate media/raw/text stay untouched.

    public_media is the injected (path, mime, raw_sid) callback. Unknown aggregate
    attachments are neutral unassigned refs and never become own/quoted media.
    forward_proof_items, when supplied, is the independent original same-session
    snapshot before any compatibility attachment fill; never pass filled copies.
    """
    # Explicit proof_items must be the caller's original same-session items, before
    # compatibility attachment recovery. Duplicate mids are ambiguous, not proof.
    proofs = {}
    for proof in (items if forward_proof_items is None else forward_proof_items) or []:
        proof_mid = message_id(proof, text_of_content=text_of_content)
        if proof_mid:
            proofs[proof_mid] = None if proof_mid in proofs else proof
    out = []
    for item in items or []:
        if not isinstance(item, dict):
            out.append(item)
            continue
        mid = message_id(item, text_of_content=text_of_content)
        row = native_rows.get(mid) if isinstance(native_rows, dict) else None
        # Merged burst rows carry several members; a single first member's native row
        # must never collapse the merged own_media down to one image.
        _members = item.get("burst_members")
        _is_merged_burst = isinstance(_members, list) and len(_members) > 1
        _unavail = _native_unavailable_count(row.get("chain")) if isinstance(row, dict) else 0
        extract = text_of_content or content_text
        texts = []
        for key in ("text", "content", "raw"):
            try:
                text = extract(item.get(key))
            except Exception:
                continue
            if isinstance(text, str) and text:
                texts.append(text)
        direct = next((reply for text in texts
                       if (reply := _direct_reply_from_text(text)) is not None), None)
        display = {
            "own_media_known": False, "own_media": [],
            "unassigned_media": [],
            "direct_reply": direct, "source": "unknown",
        }
        native_candidates = []
        if (not _is_merged_burst and isinstance(row, dict) and row.get("session_id") == raw_sid
                and str(row.get("platform_message_id") or "") == mid
                and isinstance(row.get("chain"), list)):
            known, refs, direct, body = _native_display(row["chain"], raw_sid, public_media)
            native_candidates = refs
            files = _native_files(row["chain"])
            if files:
                display["files"] = files
            if direct is not None:
                display["direct_reply"] = direct
            if known:
                display["direct_reply"] = direct
                if not any(ref.get("missing") for ref in refs):
                    display.update(own_media_known=True, own_media=refs, unassigned_media=[],
                                   source="native_chain")
                # Media readiness may be unknown while native own text is certain.
                if body is None:
                    body = next((kept for text in texts
                                 if (kept := _forward_own_body(text)) is not None), None)
                if body is not None:
                    display["own_body"] = body
            else:
                aligned = _forward_cache_display(
                    proofs.get(mid), mid, raw_sid, row["chain"], public_media,
                    forward_display_proof_for_mid,
                )
                if aligned is not None:
                    body, refs = aligned
                    slots = _forward_node_slots(body)
                    display.update(own_media_known=True, own_media=refs, own_body=body,
                                   unassigned_media=[], source="forward_cache_aligned")
                    # 每条转发各带几张图：前端据此把图放到真正的那一条，正文里字面
                    # 的 [图片] 不占位（用户 m16262 图2）。总数对不上就不给，前端退回旧逻辑。
                    if slots and sum(slots) == len(refs):
                        display["own_slots"] = slots
        if not display["own_media_known"]:
            # 普通消息自己带的图：没有引用、没有转发时，item.media 就是这条消息的图。
            # 先转成插件缓存副本，能全部转成功就按 own_media 收下，不再挂「归属未确认」。
            _txt = " ".join(texts)
            if direct is None and item.get("media") and "[Forward" not in _txt and "[Reply ID:" not in _txt:
                _own = [_public_ref(ref, raw_sid, public_media)
                        for ref in item.get("media") or [] if isinstance(ref, dict)]
                if _own and not any(ref.get("missing") for ref in _own):
                    display.update(own_media_known=True, own_media=_own, unassigned_media=[],
                                   source="own_media")
                elif _own:
                    # 用户 m18331 图2：这条消息自己的图确实存在过，只是框架归档失败、插件也
                    # 救不回来。归属是确定的，先记下来，等下面几轮补救都跑完再定案。
                    display["own_media_lost"] = _own
        if not display["own_media_known"]:
            original = proofs.get(mid)
            # The raw proof item knows how many images the message really had; the
            # native chain can carry one extra copy under a different cache path.
            count_src = original if isinstance(original, dict) else item
            own_count = len([ref for ref in count_src.get("media") or [] if isinstance(ref, dict)])
            native = native_candidates[:own_count] if own_count else native_candidates
            merged = _merge_slots(
                _unassigned_media(original, raw_sid, public_media) if isinstance(original, dict) else [],
                _unassigned_media(item, raw_sid, public_media), native,
            )
            # If the native chain has a usable copy, drop the cleaned session_media
            # refs instead of drawing a broken thumb next to the real image.
            if any(not ref.get("missing") for ref in merged):
                merged = [ref for ref in merged if not ref.get("missing")]
            if own_count and len(merged) > own_count:
                merged = merged[:own_count]
            display["unassigned_media"] = merged
        # 转发卡只画「这条消息自己带的图」时，模型侧按配额只挂了前几张
        # （on_demand 模式默认 3 张），卡片最后几条就只剩 🖼 占位。这里把插件
        # 缓存里这条转发的全部图另存一份，只给卡片渲染用；own_media_known 保持
        # False，归属结论不变（部分 refs 不能当成完整归属）。
        if not display["own_media_known"] and mid and callable(forward_media_for_mid):
            try:
                _all = forward_media_for_mid(mid, raw_sid) or []
            except Exception:
                _all = []
            _have = len(display.get("unassigned_media") or [])
            if isinstance(_all, list) and len(_all) > _have:
                _ready = [_public_ref(ref, raw_sid, public_media)
                          for ref in _all if isinstance(ref, dict)]
                _ready = [ref for ref in _ready if ref.get("path") or ref.get("url")]
                if len(_ready) > _have:
                    display["forward_media_all"] = _ready
        # 用户 m21787 图3/图4：记录里的 media 是发给模型的那一份——动图被拼成九宫格、
        # 大图被压成静态，美化档要显示聊天里原本那张。按 message_id 回插件索引取原图，
        # 另存 orig_media，前端只在美化档用它；对照 / 原文档仍看模型侧，两边不互相覆盖。
        # 连发合并：同一人紧挨着的纯图消息并成一条后，美化档按成员顺序拼出每条的原图，
        # 成员之间标 group 让前端画竖线；被折叠没进上下文的标 notctx（橙色虚线）。
        if _is_merged_burst and "orig_media" not in display:
            _merged_orig = _merged_burst_orig(
                item, [str(x).strip() for x in _members if str(x or "").strip()],
                raw_sid, public_media, burst_media_for_mid, original_media_for_mid)
            if _merged_orig:
                display["orig_media"] = _merged_orig
                # Sync own_media with the sent subset so callers never compare against a single member.
                _sent_orig = [dict(ref) for ref in _merged_orig if not ref.get("notctx")]
                display.update(
                    own_media_known=True,
                    own_media=_sent_orig,
                    unassigned_media=[],
                    source="burst_merged",
                )
        # Detect burst hint and explicit content refs before single-item original_media_for_mid fallback.
        _whole = " ".join(texts)
        try:
            _raw_orig = extract(item.get("raw_original"))
        except Exception:
            _raw_orig = ""
        if isinstance(_raw_orig, str) and _raw_orig:
            _whole = _whole + "\n" + _raw_orig
        _hidden_n = _burst_hidden_count(_whole)
        _explicit_refs = _content_refs(item)
        _folded_all = (_hidden_n > 0 and _explicit_refs is not None and len(_explicit_refs) == 0)
        # 连发折叠：记录只存发给模型的几张，美化档要能看到被折叠的图。按 message_id
        # 从消息库取回全部原图，张数必须正好等于「现有张数 + 提示的未发张数」才采用。
        if _hidden_n > 0 and mid and callable(burst_media_for_mid) and not _is_merged_burst:
            # Prefer explicit content/raw refs so fallback item.media never hides a 0-image fold.
            if _explicit_refs is not None:
                _model_refs = [ref for ref in _explicit_refs if isinstance(ref, dict)]
            else:
                _model_refs = [ref for ref in item.get("media") or [] if isinstance(ref, dict)]
            _own_n = len(_model_refs)
            try:
                _all = burst_media_for_mid(mid) or []
            except Exception:
                _all = []
            _all_ready = [_public_ref(ref, raw_sid, public_media)
                          for ref in _all if isinstance(ref, dict)]
            _all_ready = [ref for ref in _all_ready
                          if (ref.get("path") or ref.get("url")) and not ref.get("missing")]
            if ((_own_n > 0 or _explicit_refs is not None) and len(_all_ready) == _own_n + _hidden_n
                    and "orig_media" not in display):
                display["orig_media"] = _mark_burst_orig(_all_ready, _model_refs, raw_sid,
                                                       public_media)
                if _own_n == 0:
                    display.update(
                        own_media_known=True,
                        own_media=[],
                        unassigned_media=[],
                        source="burst_folded_all",
                    )
        if mid and callable(original_media_for_mid) and not _is_merged_burst and not _folded_all and "orig_media" not in display:
            try:
                _orig = original_media_for_mid(mid) or []
            except Exception:
                _orig = []
            _ready_orig = [_public_ref(ref, raw_sid, public_media)
                           for ref in _orig if isinstance(ref, dict)]
            _ready_orig = [ref for ref in _ready_orig
                           if (ref.get("path") or ref.get("url")) and not ref.get("missing")]
            # 模型侧拿到的那几张：优先 item.media，没有就退回 content 里的图引用。
            _now_refs = [ref for ref in item.get("media") or [] if isinstance(ref, dict)]
            _now = [str(ref.get("path") or ref.get("url") or "") for ref in _now_refs]
            _content_now = [ref for ref in _content_refs(item) or [] if isinstance(ref, dict)]
            if not _now:
                _now_refs = _content_now
                _now = [str(ref.get("path") or ref.get("url") or "") for ref in _now_refs]
            # 模型侧那几张在插件缓存里的样子：缓存文件名是内容 sha1，索引里挑出来的
            # 原图也是同一份文件，所以「模型侧本来就是原图」时直接比路径就够。
            _now_pub = [str(_public_ref(ref, raw_sid, public_media).get("path") or "")
                        for ref in _now_refs]
            # 用户 m13767 图1 / m18926：框架把「发给模型的那份压缩图」也复制进消息目录，
            # 按 message_id 扫索引时同一张图的原件和压缩副本都会被当成原图（996×1920 与
            # 664×1280 是同一张），美化档就并排画两遍。逐张对回原图：模型侧是派生图就按
            # 派生图名里的源图摘要挑，模型侧本来就是原图就按文件名挑；有一张对不上就整条
            # 不替换，宁可显示模型侧那份也不并排画两遍。
            _digests = []
            for _cand in (_content_now, _now_refs):
                _got = _derived_digests(_cand)
                if any(_got) and len(_got) == len(_now):
                    _digests = _got
                    break
            if len(_digests) != len(_now):
                _digests = [""] * len(_now)
            # 用户 m12814 图3：老快照里这条消息的 message_id 早就不在索引里了（框架清过
            # 消息库），_media_by_mid_index 一条都认不回来，美化档就退回模型侧那张九宫格
            # 拼图。派生图名里的摘要就是原图缓存文件名的前缀，按摘要直接去缓存目录捞。
            if not _ready_orig and callable(media_by_digest):
                _by_digest = []
                for _digest in _digests:
                    if not _digest:
                        continue
                    try:
                        _got_refs = media_by_digest(_digest) or []
                    except Exception:
                        _got_refs = []
                    for _ref in _got_refs:
                        if isinstance(_ref, dict):
                            _by_digest.append(_public_ref(_ref, raw_sid, public_media))
                _ready_orig = [ref for ref in _by_digest
                               if (ref.get("path") or ref.get("url")) and not ref.get("missing")]
            _picked = []
            if _now:
                for _i, _path in enumerate(_now):
                    _digest = _digests[_i]
                    if _digest:
                        # 派生图名里的摘要就是原图缓存文件名的前 32 位。
                        _hit = next((ref for ref in _ready_orig
                                     if str(ref.get("path") or "").rsplit("/", 1)[-1]
                                     .lower().startswith(_digest)), None)
                    else:
                        _want = _now_pub[_i] if _i < len(_now_pub) else _path
                        _hit = next((ref for ref in _ready_orig
                                     if str(ref.get("path") or "") == _want), None)
                        if _hit is None:
                            _base = _want.rsplit("/", 1)[-1].lower()
                            _hit = next((ref for ref in _ready_orig
                                         if str(ref.get("path") or "").rsplit("/", 1)[-1]
                                         .lower() == _base), None)
                    if _hit is None:
                        _picked = []
                        break
                    _picked.append(_hit)
            else:
                # 老快照里模型侧一张图都没记：只能把索引里的都当原图（原来就这样）。
                _picked = list(_ready_orig)
            _ready_orig, _seen = [], set()
            for _ref in _picked:
                _key = str(_ref.get("path") or "")
                if _key and _key not in _seen:
                    _seen.add(_key)
                    _ready_orig.append(_ref)
            # 转发卡自己有一套对齐好的图（own_media 可能比模型侧配额多），
            # 张数对不上就别替换，否则美化档会把转发里的图换少。
            # 模型侧一张图都没记、本条却有确定的 own_media 时，索引里的原图
            # 对不上号，不能只看张数相同就当成替换源（转发镜像会这样串进来）。
            _own_n = len(display.get("own_media") or [])
            if (_ready_orig and "orig_media" not in display
                    and (not _own_n or (_now and len(_ready_orig) == _own_n))):
                display["orig_media"] = _ready_orig
        # 用户 m21787 图1/图2：框架把被引用那条消息的图也挂到引用它的消息上，页面分不清
        # 归属——引用块只剩「图片」占位，外层多出一排「归属未确认的附件」。按被引用消息的
        # message_id 回索引取它自己的图，挂到 direct_reply.media 上，并从外层未确认里剔掉。
        _quote = display.get("direct_reply")
        if isinstance(_quote, dict) and callable(original_media_for_mid):
            _qid = str(_quote.get("id") or "")
            if _qid:
                try:
                    _qraw = original_media_for_mid(_qid) or []
                except Exception:
                    _qraw = []
                _qmedia = [_public_ref(ref, raw_sid, public_media)
                           for ref in _qraw if isinstance(ref, dict)]
                _qmedia = [ref for ref in _qmedia
                           if (ref.get("path") or ref.get("url")) and not ref.get("missing")]
                if _qmedia:
                    display["direct_reply"] = dict(_quote, media=_qmedia)
                    _qpaths = {str(ref.get("path") or "") for ref in _qmedia}
                    display["unassigned_media"] = [
                        ref for ref in display.get("unassigned_media") or []
                        if str((ref or {}).get("path") or "") not in _qpaths]
        # 用户 m18331 图2：上面几轮补救都没能把这条消息自己的图救回来，归属其实是
        # 确定的，只是图没了。以前这种会掉进 unassigned，前端就多挂一个「归属未确认
        # 的附件」；现在按本条自有图收下，前端在原位置画「图片已清理」。
        # 只在 unassigned 里剩下的都是「本条自己的图（含缺失占位）」时才收——混进
        # 别的消息的图就说明归属还没定，保持原样。
        if not display["own_media_known"] and display.get("own_media_lost"):
            _lost = display["own_media_lost"]
            # 带路径又 missing 的是「这次没解析出来」，图可能还在，不能替它认领归属；
            # 只有路径为空才是框架清理掉、插件也没副本的真丢失。
            _unresolved = any(ref.get("missing") and (ref.get("path") or ref.get("url"))
                              for ref in _lost if isinstance(ref, dict))
            _lost_paths = {str(ref.get("path") or ref.get("url") or "")
                           for ref in _lost if isinstance(ref, dict)}
            _lost_paths.discard("")
            if not _unresolved and all(
                    ref.get("missing")
                    or str(ref.get("path") or ref.get("url") or "") in _lost_paths
                    for ref in display.get("unassigned_media") or []):
                display.update(own_media_known=True, own_media=_lost,
                               unassigned_media=[], source="own_media_lost")
        if _unavail > 0:
            # 源站就没下载下来的图不是「已清理」：按宿主 chain 的 unavailable 标记出来。
            def _mark_unavailable(refs):
                left = _unavail
                marked = []
                for ref in refs or []:
                    if (isinstance(ref, dict) and ref.get("missing")
                            and not (ref.get("path") or ref.get("url")) and left > 0):
                        ref = dict(ref, missing_kind="unavailable")
                        left -= 1
                    marked.append(ref)
                return marked
            if display.get("source") == "own_media_lost" and display.get("own_media"):
                display["own_media"] = _mark_unavailable(display.get("own_media"))
            elif display.get("own_media_lost"):
                display["own_media_lost"] = _mark_unavailable(display.get("own_media_lost"))
        display.pop("own_media_lost", None)
        projected = dict(item)
        projected["display"] = display
        if display.get("files"):
            projected["files"] = display["files"]
        out.append(projected)
    # 用户 m10400 图3：框架会把被引用那条消息的图也挂到引用它的消息上。上面按
    # message_id 回索引取的是「聊天原图」，跟外层挂上来的那份（模型侧派生图）路径
    # 对不上，剔不掉，于是引用块画一遍、正文再画一遍。这里按被引用那条在本轮里的
    # 实际 media 路径再剔一遍；剔下来的那份在 direct_reply.media 为空时补进去，
    # 引用块才画得出来。
    by_mid = {}
    for row in out:
        if not isinstance(row, dict):
            continue
        _mid = message_id(row, text_of_content=text_of_content)
        if _mid:
            by_mid[_mid] = row
    for row in out:
        if not isinstance(row, dict):
            continue
        disp = row.get("display")
        if not isinstance(disp, dict):
            continue
        quote = disp.get("direct_reply")
        if not isinstance(quote, dict):
            continue
        _qid = str(quote.get("id") or "")
        qrow = by_mid.get(_qid) if _qid else None
        if not isinstance(qrow, dict):
            continue
        qdisp = qrow.get("display") if isinstance(qrow.get("display"), dict) else {}
        qquote = qdisp.get("direct_reply")
        qpaths = set()
        # 只比已经投影好的公开路径：引用子树不再调 media resolver（契约测试
        # test_quote_display_projection 的「Reply subtrees never call media resolver」）。
        for _refs in (qdisp.get("own_media"), qdisp.get("unassigned_media"),
                      (qquote.get("media") if isinstance(qquote, dict) else None)):
            for _ref in _refs or []:
                if isinstance(_ref, dict):
                    _p = str(_ref.get("path") or _ref.get("url") or "")
                    if _p:
                        qpaths.add(_p)
        if not qpaths:
            continue
        kept, moved = [], []
        for _ref in disp.get("unassigned_media") or []:
            _p = str(_ref.get("path") or _ref.get("url") or "") if isinstance(_ref, dict) else ""
            if _p and _p in qpaths:
                moved.append(_ref)
            else:
                kept.append(_ref)
        if not moved:
            continue
        disp["unassigned_media"] = kept
        if not (quote.get("media") or []):
            _fallback = qdisp.get("orig_media") or moved
            disp["direct_reply"] = dict(quote, media=list(_fallback))
    # 用户 m12814 图1：被引用的那条不在本轮窗口里（更早的消息 / 别的会话），上面按
    # message_id 回索引取不到它的图，第二轮 by_mid 也找不到它，引用块就只剩「图片」
    # 占位；而框架挂到外层消息目录的那张图被 original_media_for_mid 当成「这条自己的
    # 原图」写进了 orig_media，美化档就画到引用块外面去了。
    # 这条消息自己没有图（own_media_known 且 own_media 为空——_native_display 的 walk()
    # 遇到 Reply 就 continue，所以这是权威结论），orig_media 只可能是被引用那张：
    # 引用块还没有图就挪进 direct_reply.media，已经有了就把重复的那份剔掉。
    # 后一种才是常态：第一轮按 message_id 回索引、第二轮按 by_mid 都已经把图挂进
    # direct_reply.media 了，orig_media 里那份就成了引用块外面多出来的一张。
    for row in out:
        if not isinstance(row, dict):
            continue
        disp = row.get("display")
        if not isinstance(disp, dict):
            continue
        quote = disp.get("direct_reply")
        if not isinstance(quote, dict):
            continue
        _orig = disp.get("orig_media")
        if not isinstance(_orig, list) or not _orig:
            continue
        _ownless = (disp.get("own_media_known")
                    and not disp.get("own_media") and not disp.get("unassigned_media"))
        if _ownless and not quote.get("media"):
            disp["direct_reply"] = dict(quote, media=list(_orig))
            disp.pop("orig_media", None)
            continue
        _qpaths = {str(ref.get("path") or ref.get("url") or "")
                   for ref in (quote.get("media") or []) if isinstance(ref, dict)}
        _qpaths.discard("")
        if not _qpaths:
            continue
        _kept = [ref for ref in _orig
                 if str((ref or {}).get("path") or (ref or {}).get("url") or "") not in _qpaths]
        if len(_kept) == len(_orig):
            continue
        if _kept:
            disp["orig_media"] = _kept
        else:
            disp.pop("orig_media", None)
    # 用户 m09198：被引用那条如果就在本轮窗口里、归属也已经确定，引用块只画它自己的图。
    # 框架会把被引用转发里的图复制进这条消息目录，original_media_for_mid 又会把它们当成
    # “这条自己的原图”写进 direct_reply.media；前几轮因此把转发图串到了外层引用卡上。
    # 目标自己的 own_media 才是权威结论（空就是没有图），这一轮放在最后，避免再被兜底填回。
    for row in out:
        if not isinstance(row, dict):
            continue
        disp = row.get("display")
        if not isinstance(disp, dict):
            continue
        quote = disp.get("direct_reply")
        if not isinstance(quote, dict):
            continue
        _qid = str(quote.get("id") or "")
        qrow = by_mid.get(_qid) if _qid else None
        qdisp = qrow.get("display") if isinstance(qrow, dict) else None
        if not isinstance(qdisp, dict) or qdisp.get("own_media_known") is not True:
            continue
        # m09198：引用卡上只允许留目标自己的图。original_media_for_mid 可能把目标目录里
        # 镜像的转发图写进 direct_reply.media，这里按目标 own_media 过滤；目标清楚没有图
        # 就整段去掉 media。不要反向把 own_media 填进来：前端有目标索引时会自己画。
        _qown = qdisp.get("own_media") or []
        _qown_paths = {str(ref.get("path") or ref.get("url") or "")
                       for ref in _qown if isinstance(ref, dict)}
        # 用户 m21787 / m09198：own_media 是模型侧（可能是压缩后的派生图），引用卡画的是
        # original_media_for_mid 取回的原图；同一张图两条路径不同，合并过滤会把它误删。
        # orig_media 只在张数与 own_media 一致时才写入（见上方替换逻辑），此时两者一一对应，
        # 把原图路径并进来；张数不一致说明索引混进了转发镜像，仍只认 own_media。
        _qorig = qdisp.get("orig_media") or []
        if _qorig and len(_qorig) == len(_qown):
            _qown_paths |= {str(ref.get("path") or ref.get("url") or "")
                            for ref in _qorig if isinstance(ref, dict)}
        _qmedia = quote.get("media")
        if isinstance(_qmedia, list) and _qmedia:
            _kept_media = [ref for ref in _qmedia
                           if isinstance(ref, dict)
                           and str(ref.get("path") or ref.get("url") or "") in _qown_paths]
            _fixed = dict(quote)
            if _kept_media:
                _fixed["media"] = _kept_media
            else:
                _fixed.pop("media", None)
            disp["direct_reply"] = _fixed
        # 被引用那条自己引用的图（例如它引用了一条转发）同样不属于外层消息。框架镜像进
        # 外层 orig_media 的同一批路径要剔掉，否则美化档会在引用卡外再画一遍。
        _qsub = set()
        _qquote = qdisp.get("direct_reply")
        for _refs in (qdisp.get("own_media"), qdisp.get("unassigned_media"),
                      qdisp.get("orig_media"),
                      _qquote.get("media") if isinstance(_qquote, dict) else None):
            for _ref in _refs or []:
                if isinstance(_ref, dict):
                    _p = str(_ref.get("path") or _ref.get("url") or "")
                    if _p:
                        _qsub.add(_p)
        if not _qsub:
            continue
        _orig = disp.get("orig_media")
        if not isinstance(_orig, list) or not _orig:
            continue
        _kept = [ref for ref in _orig
                 if str((ref or {}).get("path") or (ref or {}).get("url") or "") not in _qsub]
        if len(_kept) == len(_orig):
            continue
        if _kept:
            disp["orig_media"] = _kept
        else:
            disp.pop("orig_media", None)
    return out
