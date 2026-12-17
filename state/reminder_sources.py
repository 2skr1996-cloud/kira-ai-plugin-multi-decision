"""Read-only reminder provenance. Never modify model messages or dispatch plugin hooks."""

import dis
import hashlib
import re
from collections import Counter, OrderedDict
from functools import lru_cache

from .sids import normalize_sid


_OPEN = "<system_reminder>"
_END = "</system_reminder>"
_BLOCK = re.compile(r"<system_reminder>(?:(?!</?system_reminder>)[\s\S])+</system_reminder>")
_MSG_ID = re.compile(r'<msg\b[^>]*?\bmessage_id=["\']?([-\w:.]+)')
_VIEWS = ("messages", "history_messages", "incoming_messages", "history_display_messages",
          "incoming_display_messages", "display_messages", "sent_display_messages", "user_prompt_parts")


def _text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, (tuple, list)):
        return "".join(p["text"] for p in value if isinstance(p, dict) and isinstance(p.get("text"), str))
    return ""


def _digest(value):
    return hashlib.sha256(value.encode("utf-8", "replace")).digest()


def _suffix(text):
    """Accept complete, standalone post-delivery blocks only, not examples inside a message."""
    if _OPEN not in text:
        return "", ()
    pos = text.rfind("</msg>")
    if pos < 0:
        return "", ()
    pos += len("</msg>")
    rest = text[pos:]
    if not rest.lstrip(" \t").startswith(("\n", "\r")):
        return "", ()
    rest = rest.strip()
    blocks = []
    previous = 0
    for match in _BLOCK.finditer(rest):
        if rest[previous:match.start()].strip():
            return "", ()
        blocks.append(match.group(0))
        previous = match.end()
    if not blocks or previous != len(rest):
        return "", ()
    return text[:pos], blocks


def _identity(prefix, block):
    # A display projection can add the bot name/time, but never changes sent ids.
    ids = tuple(_MSG_ID.findall(prefix))
    return (ids or _digest(prefix), _digest(block))


@lru_cache(maxsize=128)
def _templates(code):
    """Collect only complete literals or uniquely anchored f-string fragments of writers."""
    if "raw_output" not in code.co_names or not any(
            op.opname == "STORE_ATTR" and op.argval == "raw_output" for op in dis.get_instructions(code)):
        return ()
    result = []
    for value in code.co_consts:
        if not isinstance(value, str) or _OPEN not in value:
            continue
        result.extend((m.group(0), True) for m in _BLOCK.finditer(value))
        prefix = value[value.rfind(_OPEN):]
        if _END not in prefix and len(prefix[len(_OPEN):].strip()) >= 4 and _END in code.co_consts:
            result.append((prefix, False))
    return tuple(result)


def _writers(manager):
    """Read the registered callbacks without invoking them. Ambiguity stays unknown."""
    components = getattr(manager, "get_plugin_components", None)
    enabled = getattr(manager, "is_plugin_enabled", None)
    if not callable(components) or not callable(enabled):
        return
    for pid, comp in components().items():
        if not pid or not enabled(pid):
            continue
        for hook in getattr(comp, "hooks", ()):
            event = getattr(hook, "event_type", None)
            if getattr(event, "name", event) != "ON_STEP_RESULT":
                continue
            code = getattr(getattr(hook, "handler", None), "__code__", None)
            if code is not None:
                for template, exact in _templates(code):
                    yield pid, template, exact


class ReminderSources:
    """Short-lived evidence indexed by conversation and sent message, never by prose alone."""

    def __init__(self, plugin):
        self.plugin = plugin
        self._observed = OrderedDict()
        self._framework = OrderedDict()

    def _scope(self, sid):
        clean = normalize_sid(sid)
        if not clean or sid != clean:
            return sid
        window = getattr(self.plugin, "window", None)
        raw = getattr(window, "raw_sid", None)
        if callable(raw):
            return raw(clean) or clean
        return clean

    def clear(self, sid):
        for table in (self._observed, self._framework):
            for key in list(table):
                if normalize_sid(key) == normalize_sid(sid):
                    table.pop(key, None)

    @staticmethod
    def begin(step):
        original = getattr(step, "raw_output", "")
        if isinstance(original, str) and original.strip():
            step._mdp_reminder_before = (len(original), _digest(original))

    def finish(self, raw_sid, final):
        sid = self._scope(raw_sid)
        if not sid:
            return
        templates = None
        for step in getattr(final, "step_results", ()) or ():
            before = getattr(step, "_mdp_reminder_before", None)
            text = getattr(step, "raw_output", None)
            if not before or not isinstance(text, str) or _OPEN not in text:
                continue
            n, digest = before
            if len(text) <= n or _digest(text[:n]) != digest:
                continue
            prefix, blocks = _suffix(text)
            if not blocks or prefix.rstrip() != text[:n].rstrip():
                continue
            if templates is None:
                templates = tuple(_writers(getattr(self.plugin.ctx, "plugin_mgr", None)))
            seen = self._observed.setdefault(sid, OrderedDict())
            self._observed.move_to_end(sid)
            for block in blocks:
                owners = {pid for pid, literal, exact in templates
                          if (block == literal if exact else block.startswith(literal))}
                pid = owners.pop() if len(owners) == 1 else ""
                key = _identity(prefix, block)
                if key in seen and seen[key][0] != pid:
                    pid = ""
                seen[key] = (pid, self.plugin._plugin_display_name(pid) if pid else "")
                if len(seen) > 128:
                    seen.popitem(last=False)
            if len(self._observed) > 128:
                self._observed.popitem(last=False)

    def _marks(self, sid, row):
        if row.get("role") != "assistant" or row.get("tool_call_id"):
            return []
        text = _text(row.get("content")) or _text(row.get("raw")) or _text(row.get("text"))
        prefix, blocks = _suffix(text)
        if not blocks:
            return []
        seen = self._observed.get(sid, {})
        marks = []
        for block in blocks:
            key = _identity(prefix, block)
            if key not in seen and not _MSG_ID.search(prefix):
                continue
            pid, source = seen.get(key, ("", ""))
            marks.append({"text": block, "source": source, "kind": "plugin" if pid else "unknown"})
        return marks

    def rows(self, sid, rows):
        sid = self._scope(sid)
        if not sid or not isinstance(rows, list):
            return rows
        result = []
        for row in rows:
            marks = self._marks(sid, row) if isinstance(row, dict) else ()
            result.append(dict(row, mdp_reminders=marks) if marks else row)
        return result

    def snapshot(self, sid, record):
        """Copy only UI-facing rows. Assembled request payloads stay byte-for-byte intact."""
        sid = self._scope(sid)
        ui = dict(record)
        for field in _VIEWS:
            if isinstance(record.get(field), list):
                ui[field] = self.rows(sid, record[field])
        for field in ("request_snapshot", "window_snapshot"):
            view = record.get(field)
            if isinstance(view, dict) and isinstance(view.get("messages"), list):
                ui[field] = dict(view, messages=self.rows(sid, view["messages"]))
        if self._relocated(record):
            ui["relocated_reminder"] = {"kind": "framework", "source": "框架"}
        return ui

    def note_snapshot(self, sid, record):
        sid = self._scope(sid)
        if sid and self._relocated(record):
            self._framework[sid] = True
            if len(self._framework) > 128:
                self._framework.popitem(last=False)

    @staticmethod
    def _relocated(record):
        relocated = _text(record.get("system_relocated")).strip()
        if not relocated:
            return False
        for row in reversed(record.get("assembled") or []):
            if not isinstance(row, dict) or row.get("role") != "user":
                continue
            for block in _BLOCK.finditer(_text(row.get("content"))):
                if block.group(0)[len(_OPEN):-len(_END)].strip() == relocated:
                    return True
        return False

    def candidates(self):
        """Describe enabled writers, not historical events. Never call a plugin hook."""
        rows = [{"kind": "framework", "source": "框架",
                 "description": "动态内容放在本轮消息末尾时，框架可将它包装为系统提醒。"}]
        by_plugin = {}
        try:
            for pid, literal, exact in _writers(getattr(self.plugin.ctx, "plugin_mgr", None)):
                text = literal[len(_OPEN):-len(_END)] if exact else literal[len(_OPEN):]
                text = " ".join(text.split())
                if not text:
                    continue
                example = text[:80] + ("…" if not exact or len(text) > 80 else "")
                by_plugin.setdefault(pid, {})[example] = None
        except Exception:
            # A third-party provider may be unloading. Preview must remain usable.
            return rows
        for pid, labels in by_plugin.items():
            rows.append({"kind": "plugin", "source": self.plugin._plugin_display_name(pid),
                         "description": "发送后可能追加：" + "；".join(labels)})
        return rows

    def sources(self, sid):
        sid = self._scope(sid)
        if not sid:
            return []
        states = getattr(getattr(self.plugin, "window", None), "_states", {})
        messages = getattr(states.get(normalize_sid(sid)), "messages", ()) if isinstance(states, dict) else ()
        counts = Counter()
        for m in messages or ():
            if not isinstance(m, dict):
                m = {"role": getattr(m, "role", ""), "content": getattr(m, "content", None)}
            for mark in self._marks(sid, m):
                counts[mark["kind"], mark["source"]] += 1
        if sid in self._framework:
            counts["framework", "框架"] = 1
        return [{"kind": k, "source": s, "count": n} for (k, s), n in counts.items()]
