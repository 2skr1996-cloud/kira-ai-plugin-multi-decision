"""Drop whole outgoing bubbles addressed to reference-only users."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from functools import cached_property

from ..state.sids import normalize_sid


# Literal copies of the host markers, plus unambiguous numeric @ mentions.
# A bare number, a nickname or the ID of the outgoing <msg> is not a target.
_AT = re.compile(
    r"(?<![a-zA-Z0-9_.+-])[@＠](-?[0-9]+)(?![a-zA-Z0-9_]|[.][a-zA-Z0-9])"
    r"|\[At\s+([^\s()\]]+)(?:\(nickname:[^\]]*\))?\]"
    r"|\[At\s+[^\]]+?\(([^()\s]+)\)\]"
    r"|\[CQ:at,qq=([^,\]\s]+)(?=,|\])", re.I)
_REPLY = re.compile(
    r"\[Reply\s+(?:ID:\s*)?([^\]\s]+)(?=\]|\s+content:)"
    r"|\[CQ:reply,id=([^,\]\s]+)(?=,|\])", re.I)


class _Targets:
    def __init__(self, plugin, sid):
        self.plugin = plugin
        self.sid = sid
        users = getattr(plugin, "_reference_user_ids", None)
        active = getattr(plugin, "enabled", True) and sid.startswith(("gm:", "dm:"))
        self.users = users(sid) if active and callable(users) else set()

    @cached_property
    def messages(self):
        # Only a quote needs a window lookup. Re-read on each delivery.
        lookup = getattr(getattr(self.plugin, "window", None), "reference_message_ids", None)
        return lookup(self.sid) if callable(lookup) else set()

    def mentions(self, text):
        return (any(m[m.lastindex] in self.users for m in _AT.finditer(text))
                or any(m[m.lastindex] in self.messages for m in _REPLY.finditer(text)))

    def blocked(self, kind, value):
        value = str(value if value is not None else "").strip()
        if not value:
            return False
        if kind in ("at", "mention"):
            return value.lstrip("@＠") in self.users
        if kind in ("reply", "quote"):
            return value in self.messages
        return kind == "text" and self.mentions(value)

    def bubble(self, msg):
        for key in ("reply", "reply_id", "reply_to", "reply_to_message_id", "quote_id"):
            if self.blocked("reply", msg.get(key)):
                return True
        for child in msg:
            kind = child.tag.lower()
            if self.blocked(kind, child.text):
                return True
            if kind in ("at", "mention"):
                keys = ("id", "user_id", "uid", "pid", "qq", "target_id")
            elif kind in ("reply", "quote"):
                keys = ("id", "message_id", "msg_id", "reply_id", "target_id")
            else:
                continue
            if any(self.blocked(kind, child.get(key)) for key in keys):
                return True
        return False


def filter_reference_replies(plugin, sid, text):
    """Filter after plain-text wrapping, before the host stores/IDs the XML."""
    if not isinstance(text, str) or not text:
        return text, 0
    targets = _Targets(plugin, sid)
    if not targets.users:
        return text, 0
    try:
        root = ET.fromstring("<root>" + text + "</root>")
    except ET.ParseError:
        # The host cannot send malformed XML either; never rewrap its fragments.
        return text, 0
    keep = [part for part in root if part.tag != "msg" or not targets.bubble(part)]
    dropped = len(root) - len(keep)
    if not dropped:
        return text, 0
    return "".join(ET.tostring(part, encoding="unicode") for part in keep).strip(), dropped


def remove_blocked_receipts(step):
    """Omit last-moment refusals before the host writes assistant memory."""
    results = getattr(step, "message_results", None) or []
    refused = {i for i, r in enumerate(results) if getattr(r, "_mdp_reference_blocked", False)}
    if not refused:
        return 0
    step.message_results = [r for i, r in enumerate(results) if i not in refused]
    raw = getattr(step, "raw_output", "") or ""
    # If a foreign hook reordered/added actions and the sizes differ, guessing
    # by index could mark suppressed text as sent. The successful receipt(s)
    # and note_sent still carry the real delivery count and preview.
    step.raw_output = ""
    try:
        root = ET.fromstring("<root>" + raw + "</root>")
    except ET.ParseError:
        return len(refused)
    messages = root.findall("msg")
    if len(messages) == len(results):
        for i in refused:
            root.remove(messages[i])
        step.raw_output = "".join(ET.tostring(part, encoding="unicode") for part in root).strip()
    return len(refused)


def blocks_reference_delivery(plugin, sid, raw_sid, session, chain):
    """Inspect only the outgoing elements, not quoted/forwarded historical chains."""
    target = getattr(session, "sid", session)
    if normalize_sid(target) != sid:
        return False
    if raw_sid and raw_sid != sid and target != sid and target != raw_sid:
        return False  # Same group number on another adapter.
    targets = _Targets(plugin, sid)
    if not targets.users:
        return False
    for part in getattr(chain, "message_list", chain) or ():
        tag = getattr(part, "type", None)
        kind = str(getattr(tag, "value", tag) or type(part).__name__).lower()
        if kind == "at":
            value = getattr(part, "pid", None)
        elif kind == "reply":
            value = getattr(part, "message_id", None)
        elif kind == "text":
            value = getattr(part, "text", None)
        else:
            continue
        if targets.blocked(kind, value):
            return True
    return False
