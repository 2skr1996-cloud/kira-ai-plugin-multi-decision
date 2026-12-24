"""Per-round display evidence. Never a source of model messages or trim counts."""
from __future__ import annotations

import hashlib
import re

from ..state.subagent_handoff import HANDOFF_NOTE_MARK, HANDOFF_NOTE_NAME, is_handoff_note_text

_MID = re.compile(r"^\s*\[message_id:\s*([^\]\s]+)\]")
_CLOCK = re.compile(r"^\s*\[\d{1,2}:\d{2}(?::\d{2})?\]\s*")


def _text(body):
    if isinstance(body, list):
        return "".join(str(p.get("text") or "") for p in body if isinstance(p, dict))
    return body if isinstance(body, str) else ""


def _body(row):
    if not isinstance(row, dict):
        return _text(getattr(row, "content", row))
    for field in ("raw_original", "content", "raw", "text"):
        value = _text(row.get(field))
        if value.strip():
            return value
    return ""


def _key(row):
    value = _body(row).strip()
    role = row.get("role") if isinstance(row, dict) else getattr(row, "role", "")
    if role and role != "user":
        return ""
    from .manager import shrink_timestamp
    value = _CLOCK.sub("", shrink_timestamp(value)).strip()
    found = _MID.match(value)
    mid = (row.get("mid") or row.get("message_id")) if isinstance(row, dict) else None
    if found or mid:
        return "m:" + str(found.group(1) if found else mid)
    # A Notice may have no message ID. Do not put its full text into the anchor.
    if value:
        return "t:" + hashlib.sha256(value.encode("utf-8")).hexdigest()
    return ""


def _phase(record: dict):
    return "decision" if record.get("decision_only") else "reply"


def _round_key(record):
    value = record.get("event_id") or record.get("ts")
    return str(value or "")


def _groups(record, items, start, incoming):
    """One run per boundary. Keep chat and observation storage completely separate."""
    phase, rid = _phase(record), _round_key(record)
    history = record.get("history_messages")
    if not incoming or not isinstance(history, list):
        history = record.get("messages") or []
    items = list(items)
    chats = sum(kind == "chat" for kind, *_ in items)
    pos, out = 0, []
    for kind, name, source, text in items:
        if kind == "chat":
            pos += 1
            continue
        if not text or not text.strip():
            continue
        # A packed prompt may cover multiple rows. The trailing group belongs to the last.
        boundary = len(incoming) if pos == chats else min(pos, len(incoming))
        at = start + boundary
        # Adjacent plug-in and dynamic sections share a position, not a disclosure.
        section_changed = out and (out[-1]["parts"][-1]["kind"] == "injection") != (kind == "injection")
        if not out or out[-1]["at"] != at or kind == "handoff" or section_changed:
            if incoming:
                index = max(0, boundary - 1)
                owner = _key(incoming[index])
                earlier = history + incoming[:index]
            else:
                index = next((i for i in range(len(history) - 1, -1, -1) if _key(history[i])), -1)
                owner = _key(history[index]) if index >= 0 else ""
                earlier = history[:index]
            occurrence = sum(_key(row) == owner for row in earlier) if owner.startswith("t:") else 0
            out.append({"id": f"{phase}:{rid}:{len(out)}", "round": rid, "phase": phase,
                        "at": at, "parts": [], "owner": owner, "occurrence": occurrence,
                        "after": bool(boundary or not incoming)})
        out[-1]["parts"].append({"kind": kind, "name": name, "source": source, "text": text})
    # A late record may already embed this round's incoming rows, so the arithmetic
    # position can be stale. Re-anchor only in that shape, never onto older duplicates.
    if (out and not record.get("decision_only") and isinstance(record.get("messages"), list)
            and record["messages"]):
        prior = record.get("history_messages")
        if not isinstance(prior, list) or len(record["messages"]) > len(prior):
            out = align(out, record["messages"])
    return out


def _input(record):
    incoming = [r for r in record.get("incoming_messages") or []
                if isinstance(r, dict) and r.get("role", "user") == "user"]
    history = record.get("history_messages")
    if not incoming or not isinstance(history, list):
        history = record.get("messages") or []
    elif not record.get("decision_only") and (record.get("round_input") or {}).get("version") == 1:
        # Current rows may already be embedded in messages, before external prompts.
        history = record.get("messages") or []
    return len(history), incoming


def _wire_tail(record):
    # Only final incoming rows can prove a dynamic part. Identical text in history is irrelevant.
    rows = [r for r in record.get("assembled") or []
            if isinstance(r, dict) and r.get("role") != "system"]
    count = len(record.get("messages") or [])
    return "".join(_text(r.get("content")) for i, r in enumerate(rows)
                   if i >= count or r.get("tag") in ("incoming", "dynamic", "relocated"))


def _match(text, wire, offset):
    if not text.strip():
        return None
    index = wire.find(text, offset)
    if index >= 0:
        return index, index + len(text)
    trimmed = text.strip()
    index = wire.find(trimmed, offset)
    return (index, index + len(trimmed)) if index >= 0 else None


def _segments(record, sequence, wire):
    """Use the ordered source list, not a name allow-list. Slice only actual wire text."""
    cursor = 0
    for kind, name, source, text in sequence:
        if kind == "chat":
            match = _match(text, wire, cursor)
            if match:
                cursor = match[1]
            yield kind, name, source, text
            continue
        if not text.strip() and name in ("dynamic_context_start", "dynamic_context_end"):
            text = "<system_reminder>" if name.endswith("_start") else "</system_reminder>"
        match = _match(text, wire, cursor)
        if not match:
            continue
        left, right = match
        if not wire[cursor:left].strip():
            left = cursor
        if not wire[right:].strip():
            right = len(wire)
        yield kind, name, source, wire[left:right]
        cursor = right
    # Relocated host prompts can be appended after user prompts. Older records
    # have no source sequence: recover the original wrapper, not the template.
    tail = wire[cursor:]
    relocated = str(record.get("system_relocated") or "").strip()
    if not relocated or not tail.strip():
        return
    clean = re.sub(r"</?system_reminder>", "", tail)
    squash = lambda s: " ".join(s.split())
    if squash(clean) and squash(relocated).endswith(squash(clean)):
        yield "dynamic", "dynamic_tail", "framework", tail


def capture(record, request, sequence, tail_names):
    """Freeze the provenance at stage and refresh it at late render, without rendering twice."""
    prompts = getattr(request, "user_prompt", None) or []
    parts = []
    for prompt, (name, text) in zip(prompts, sequence):
        source = str(getattr(prompt, "source", "") or "")
        if name == HANDOFF_NOTE_NAME or getattr(prompt, HANDOFF_NOTE_MARK, False):
            kind = "handoff"
        elif name == "message":
            is_return = (record.get("round_input") or {}).get("kind") == "subagent_return"
            kind = "handoff" if is_return and source == "plugin" and is_handoff_note_text(text) else "chat"
        else:
            kind = "dynamic" if name in tail_names else "injection"
        parts.append((kind, name, source, text))
    start, incoming = _input(record)
    wire = _wire_tail(record)
    if not incoming:
        incoming = [{"content": text} for kind, _, _, text in parts if kind == "chat"]
    record["observations"] = _groups(record, _segments(record, parts, wire), start, incoming)


def _legacy(record):
    start, incoming = _input(record)
    if record.get("decision_only"):
        text = str(record.get("system_relocated") or "")
        wire = _wire_tail(record)
        if not text.strip() or not wire.rstrip().endswith(text.rstrip()):
            return []
        end = len(wire.rstrip()) - len(text.rstrip())
        transcript = str(record.get("decision_transcript") or "")
        if transcript and wire[:end].rstrip() == transcript.rstrip():
            end = len(transcript.rstrip())
        rows = [("chat", "", "", "")] * len(incoming)
        rows.append(("dynamic", "dynamic_tail", "framework", wire[end:]))
        return _groups(record, rows, start, incoming)
    wire = _wire_tail(record)
    parts = []
    origin = record.get("round_input") or {}
    notice = origin.get("kind") == "subagent_return" or any(
        _CLOCK.sub("", _body(row)).startswith("Notice") for row in incoming)
    for part in record.get("user_prompt_parts") or []:
        if not isinstance(part, dict):
            continue
        name, text = str(part.get("name") or ""), str(part.get("text") or "")
        kind = "dynamic" if name in (record.get("system_relocated_names") or []) or name == "dynamic_tail" else "injection"
        if name == HANDOFF_NOTE_NAME:
            kind = "handoff"
        elif name == "message":
            kind = "handoff" if notice and is_handoff_note_text(text) else "chat"
        parts.append((kind, name, "plugin" if kind == "handoff" else "", text))
    if not incoming:
        incoming = [{"content": text} for kind, _, _, text in parts if kind == "chat"]
    return _groups(record, _segments(record, parts, wire), start, incoming)


def groups(record):
    saved = record.get("observations")
    if isinstance(saved, list):
        return [g for g in saved if isinstance(g, dict) and g.get("parts")]
    return _legacy(record)


def _positions(rows):
    slots = {}
    for index, row in enumerate(rows):
        key = _key(row)
        if key:
            slots.setdefault(key, []).append(index)
        # A merged image burst row hides its members; anchor them on the row that holds them.
        if isinstance(row, dict) and isinstance(row.get("burst_members"), list):
            for mid in row["burst_members"]:
                mkey = "m:" + str(mid or "").strip()
                if mkey != "m:" and mkey != key:
                    slots.setdefault(mkey, []).append(index)
    return slots


def visible(entries, rows, *, before=None):
    """Match the same occurrence, even for repeated ID-less notices and tool insertions."""
    if not entries or not rows:
        return []
    slots = _positions(rows)
    old = _positions(before) if before is not None else {}
    out = []
    for item in entries:
        key = item.get("owner")
        indices = slots.get(key, ())
        if not indices:
            continue
        removed = max(0, len(old.get(key, ())) - len(indices))
        ordinal = item.get("occurrence", 0)
        if not isinstance(ordinal, int) or not 0 <= ordinal - removed < len(indices):
            continue
        ordinal -= removed
        at = indices[ordinal] + int(bool(item.get("after")))
        out.append(dict(item, at=at, occurrence=ordinal))
    return sorted(out, key=lambda row: row["at"])


def align(entries, rows):
    """Re-anchor snapshot observations against the rendered row list without dropping unmatched entries."""
    if not entries or not rows:
        return list(entries or [])
    slots = _positions(rows)
    out = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        key = item.get("owner")
        indices = slots.get(key, ()) if key else ()
        ordinal = item.get("occurrence", 0)
        if indices and isinstance(ordinal, int) and 0 <= ordinal < len(indices):
            at = indices[ordinal] + int(bool(item.get("after")))
            out.append(dict(item, at=at))
        else:
            out.append(dict(item))
    return sorted(out, key=lambda row: (row.get("at", 0) if isinstance(row.get("at"), int) else 0))


def live(window, sid, rows, log=None):
    """Only align current rows. Never load archives or reconstruct an empty window."""
    state = getattr(window, "_states", {}).get(sid)
    if not rows or not state:
        return []
    # Reuse the exact same verified old record already loaded for live_rows. No I/O.
    cached = getattr(log, "_display_round", None)
    if isinstance(cached, tuple) and len(cached) == 3 and cached[0] == sid:
        old = cached[2]
        if (isinstance(old, dict) and "observations" not in old and not old.get("trim_only")
                and getattr(state, "_observed_legacy", None) != cached[1]):
            from .manager import normalize_sid
            if normalize_sid(str(old.get("sid") or "")) == normalize_sid(sid):
                known = {entry["id"] for entry in state.observations}
                extra = [entry for entry in visible(groups(old), state.messages)
                         if entry["id"] not in known]
                if extra:
                    state.observations[:0] = extra
                state._observed_legacy = cached[1]
    return visible(state.observations, rows)


def prune(state, before_msgs=None):
    if getattr(state, "observations", None):
        before = list(before_msgs) + state.pending if before_msgs is not None else None
        state.observations = visible(state.observations, state.messages + state.pending, before=before)


def remember(window, sid, record):
    if not window or record.get("trim_only") or record.get("kind") == "subagent_flow":
        return
    state = getattr(window, "_states", {}).get(sid)
    if not state or not _round_key(record):
        return
    phase = _phase(record)
    root = str(record.get("observation_root") or record.get("root_event_id")
               or record.get("retry_root") or _round_key(record))
    items = [dict(g, root=root) for g in groups(record)]
    # A retry can have another event ID; replace only the observation of this attempt chain.
    kept = [g for g in state.observations
            if (g.get("phase"), g.get("root", g.get("round"))) != (phase, root)]
    updated = visible(kept + items, state.messages + state.pending)
    if state.observations != updated:
        state.observations = updated
        window._save()
