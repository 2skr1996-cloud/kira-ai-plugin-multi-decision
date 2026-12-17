"""Read-only subagent attribution for the pricing table and trend buckets."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from bisect import bisect_right
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

from .subagent_usage import db_manager, preset_name, session_preset, telemetry_rows, _row_value

logger = logging.getLogger(__name__)
_UNNAMED = "未命名子代理"
_COLORS = ("#0d9488", "#d97706", "#7c3aed", "#db2777", "#0284c7", "#65a30d")


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def spawn_preset(args):
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (ValueError, RecursionError):
            return ""
    return _text(args.get("preset_name")) if isinstance(args, dict) else ""


def _spawn_pairs(calls, results):
    # Older traces omitted call IDs. Only a single pair is safe in that format.
    if len(calls) == len(results) == 1 and not _text(calls[0].get("id")):
        yield calls[0], results[0]
        return
    counts = Counter(_text(call.get("id")) for call in calls)
    replies = defaultdict(list)
    for result in results:
        replies[_text(result.get("tool_call_id"))].append(result)
    for call in calls:
        uid = _text(call.get("id"))
        if uid and counts[uid] == 1 and len(replies[uid]) == 1:
            yield call, replies[uid][0]


def spawn_receipts(payload):
    """Pair native spawns with their own receipts in the same recorded tool step."""
    trace = payload.get("trace") if isinstance(payload, dict) else None
    if not isinstance(trace, dict) or not isinstance(trace.get("steps"), list):
        return ()
    found = []
    for step in trace["steps"]:
        if not isinstance(step, dict) or not isinstance(step.get("tool_calls"), list):
            continue
        calls = [c for c in step["tool_calls"] if isinstance(c, dict) and c.get("name") == "spawn_agent"]
        if not calls or not isinstance(step.get("tool_results"), list):
            continue
        results = [r for r in step["tool_results"] if isinstance(r, dict) and r.get("name") == "spawn_agent"]
        for call, result in _spawn_pairs(calls, results):
            name = _text(call.get("preset_name")) or spawn_preset(call.get("args"))
            # format_agent supplies identity before the free-form title and result.
            lines = _text(result.get("content")).splitlines()
            if (name and len(lines) >= 3 and lines[0].startswith("id: ")
                    and lines[1].startswith("sid: ") and lines[2] == "kind: subagent"):
                child = lines[0][4:].strip()
                if child:
                    found.append((child, name))
    return tuple(found)


def _receipts(entries):
    names = defaultdict(set)
    embedded = []
    for path, mtime_ns, size, pairs, flow in entries:
        try:
            stat = os.stat(path)
        except OSError:
            continue
        if stat.st_mtime_ns == mtime_ns and stat.st_size == size:
            if flow:
                embedded.append(flow)
            for child, name in pairs:
                names[child].add(name)
    return embedded, {k: next(iter(v)) for k, v in names.items() if len(v) == 1}


@lru_cache(maxsize=32768)
def _projection(path, size, mtime_ns):
    """Only cache attribution fields, never conversation text or calculated prices."""
    with path.open("rb") as f:
        head = f.read(4096)
        # Current standalone records declare their kind before any large payload.
        if b'"subagent_flow"' not in head and b'"subagent"' not in head and b'"subagent_return"' not in head:
            return None
        doc = json.loads(head + f.read())
    return flow_projection(doc)


def flow_projection(doc):
    flow = doc.get("subagent_flow") if isinstance(doc, dict) else None
    usage = flow.get("usage") if isinstance(flow, dict) else None
    if not isinstance(usage, dict) or not isinstance(usage.get("rows"), list):
        return None
    rows = usage["rows"]
    models = frozenset(_text(row.get("model")) for row in rows
                       if isinstance(row, dict) and _text(row.get("model")))
    def flow_ts(value):
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            return 0.0
    return (_text(flow.get("id")), _text(flow.get("preset_id")), _text(flow.get("preset_name")),
            bool(usage.get("ambiguous") or (usage.get("expected_calls")
                 and usage["expected_calls"] != len(rows))), rows,
            flow_ts(flow.get("started_at")), flow_ts(flow.get("finished_at")), models)


@lru_cache(maxsize=512)
def _folder_flows(folder, changed_ns, first_day):
    # RequestLog writes atomically. Adding/replacing/removing a file invalidates
    # only that directory; unchanged files retain their lightweight projection.
    found = []
    with os.scandir(folder) as entries:
        for entry in entries:
            if not entry.name.endswith(".json") or not entry.is_file(follow_symlinks=False):
                continue
            try:
                path = Path(entry.path)
                stamp = path.stem.partition("_")[0]
                if stamp.isdigit() and int(stamp) < first_day * 86400000:
                    continue
                stat = entry.stat()
                info = _projection(path, stat.st_size, stat.st_mtime_ns)
                if info:
                    found.append(info)
            except (OSError, ValueError, RecursionError):
                continue
    return tuple(found)


def _snapshots(log, start, end, entries):
    found, names = _receipts(entries)
    root = getattr(log, "dir", None)
    if not root or not root.is_dir():
        return found, names
    # Legacy records are in the root; newer ones have one folder per session.
    try:
        folders = [root] + [p for p in root.iterdir() if p.is_dir() and not p.is_symlink()]
    except OSError:
        return found, names
    for folder in folders:
        try:
            flows = _folder_flows(folder, folder.stat().st_mtime_ns, int(start // 86400))
        except OSError:
            continue
        # A flow may finish after the selected day. Resolve preset IDs only for
        # flows with a call in this interval, not all later child sessions.
        for info in flows:
            if any(start <= key[0] < end for row in info[4] if (key := _fingerprint(row))):
                found.append(info)
    return found, names


async def _preset_ids(session_mgr, children):
    """Old flow titles are arbitrary. Resolve surviving children in batches, without content."""
    manager = db_manager(session_mgr)
    result = {}
    if manager is None or not children:
        return result
    try:
        from sqlalchemy import select
        from core.db.models import ChatSessionRecord as Child
        keys = sorted(children)
        for i in range(0, len(keys), 400):
            stmt = (select(Child.id, Child.data).where(Child.kind == "subagent")
                    .where(Child.id.in_(keys[i:i + 400])))
            for row in await manager.fetch_all(stmt):
                result[_row_value(row, "id")] = session_preset(_row_value(row, "data"))
    except Exception:
        logger.debug("[multi-decision] 旧子代理预设不可用", exc_info=True)
    return result


def _fingerprint(row):
    if not isinstance(row, dict) or row.get("source", "subagent") != "subagent":
        return None
    try:
        ts = int(row.get("timestamp") or 0)
        model = _text(row.get("model")) or "未记录模型"
        inp = max(0, int(row.get("input_tokens") or 0))
        out = max(0, int(row.get("output_tokens") or 0))
        cached = min(inp, max(0, int(row.get("cached_tokens") or 0)))
        return ts, model, inp, out, cached, int(row.get("response_time_ms") or 0)
    except (ValueError, TypeError, OverflowError):
        return None


def _historical_owner(data_dir):
    """An optional local attribution for unnamed historical calls, never a global default."""
    if not data_dir:
        return None
    try:
        raw = (Path(data_dir) / "subagent_attribution.json").read_text(encoding="utf-8-sig")
        rule = json.loads(raw)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(rule, dict):
        return None
    through, name = rule.get("through"), rule.get("name")
    if type(through) is not int or through <= 0 or not isinstance(name, str) or not name.strip():
        return None
    return through, name.strip()


def _reconcile(native, snapshots, start, end, data_dir=None):
    """UUID is authoritative. Old id-less snapshots overlap, so take the greatest
    multiplicity in any one snapshot, not the sum across snapshots or turns.
    """
    ids = {}
    groups = defaultdict(list)
    counts = Counter()
    claims = defaultdict(set)
    direct = defaultdict(dict)
    for i, row in enumerate(native):
        key = _fingerprint(row)
        if not key or not start <= key[0] < end:
            continue
        uid = _text(row.get("id")) or ("host", i)
        if uid not in ids:
            ids[uid] = key
            groups[key].append(uid)
    windows = []
    for snap in snapshots:
        if not isinstance(snap, tuple) or len(snap) < 3:
            continue
        name, ambiguous, rows = snap[0], snap[1], snap[2]
        if len(snap) >= 6:
            started, finished, models = snap[3], snap[4], snap[5]
        else:
            started, finished, models = 0.0, 0.0, ()
        if not isinstance(rows, list):
            continue
        row_ts = [key[0] for row in rows if (key := _fingerprint(row))]
        if name and row_ts:
            windows.append({"name": name, "start": float(started or 0), "end": float(finished or 0),
                            "models": set(models or ()), "first_ts": min(row_ts),
                            "ambiguous": bool(ambiguous)})
        seen = Counter()
        for row in rows:
            key = _fingerprint(row)
            if not key or not start <= key[0] < end:
                continue
            uid = _text(row.get("id"))
            if uid:
                if uid not in ids:
                    ids[uid] = key
                    groups[key].append(uid)
                elif ids[uid] != key:
                    continue
            else:
                seen[key] += 1
                counts[key] = max(counts[key], seen[key])
            if row.get("confirmed") and uid:
                if name:
                    direct[uid][name] = row.get("request_start")
            elif uid:
                # 时间窗不唯一只说明「这一份可能多算了别的调用」，不代表它的名字不可用。
                # 但只有同指纹在主账本里只对应这一个 UUID 时才给名字；同秒同用量的多行
                # 无法区分是哪条，全部保持未命名，避免把两条一起套上同一个名字。
                if name and ((not ambiguous) or (len(groups.get(key, ())) == 1 and groups[key][0] == uid)):
                    claims[uid].add(name)
            elif name and not ambiguous:
                claims[key].add(name)
    owner = _historical_owner(data_dir)
    calls = []
    for key in groups.keys() | counts.keys():
        ts, model, inp, out, cached, _ = key
        uids = groups[key]
        n = max(counts[key], len(uids))
        for i in range(n):
            uid = uids[i] if i < len(uids) else None
            candidates = direct.get(uid)
            if not candidates:
                candidates = set(claims.get(uid, ()))
                if n == 1 or counts[key] == n:
                    candidates.update(claims.get(key, ()))
            name = next(iter(candidates)) if len(candidates) == 1 else ""
            label = name or (owner[1] if owner and 0 < ts <= owner[0] else _UNNAMED)
            source = "subagent:" + hashlib.sha256(label.encode("utf-8")).hexdigest()[:24]
            request_start = direct.get(uid, {}).get(name)
            exact = isinstance(request_start, (int, float)) and 0 < request_start < ts + 1
            calls.append({"model": model, "input": inp, "output": out, "cached": cached,
                          "ts": request_start if exact else ts, "completed_at": ts,
                          "timestamp_source": "request_start" if exact else "response_end",
                          "plugin": source, "kind": source, "subagent": label})
    # 用户本轮图10：已标记歧义的流程漏收了最前面的一步时，它仍落在流程自己的
    # 起止时间里、早于快照第一条且模型对得上，才补认。明确流程不按时间猜归属。
    if windows:
        for c in calls:
            if c["subagent"] != _UNNAMED:
                continue
            ts = c["completed_at"]
            hits = set()
            for w in windows:
                if not w["ambiguous"]:
                    continue
                if not w["start"] or not w["end"] or not (w["start"] <= ts < w["end"]):
                    continue
                if w["models"] and c["model"] not in w["models"]:
                    continue
                if not (ts < w["first_ts"]):
                    continue
                hits.add(w["name"])
            if len(hits) == 1:
                only = next(iter(hits))
                only_source = "subagent:" + hashlib.sha256(only.encode("utf-8")).hexdigest()[:24]
                c["subagent"] = only
                c["plugin"] = c["kind"] = only_source
    return sorted(calls, key=lambda c: (c["completed_at"], c["model"], c["kind"]))


async def read_calls(plugin, start, end):
    if end <= start:
        return []
    ctx = getattr(plugin, "ctx", None)
    mgr = getattr(ctx, "session_mgr", None)
    try:
        get_receipts = getattr(getattr(plugin, "tracer", None), "subagent_receipts", None)
        entries = get_receipts() if callable(get_receipts) else ()
        native, (flows, old_names) = await asyncio.gather(
            telemetry_rows(mgr, start, end),
            asyncio.to_thread(_snapshots, getattr(plugin, "request_log", None), start, end, entries))
        missing = {_flow[0] for _flow in flows
                   if len(_flow) >= 3 and _flow[0] and not _flow[1] and not _flow[2]}
        by_child = await _preset_ids(mgr, missing - old_names.keys())
        names = {}
        snapshots = []
        for _flow in flows:
            child, pid, name, ambiguous, rows = _flow[:5]
            started = _flow[5] if len(_flow) > 5 else 0
            finished = _flow[6] if len(_flow) > 6 else 0
            models = _flow[7] if len(_flow) > 7 else ()
            name = name or old_names.get(child, "")
            pid = pid or by_child.get(child)
            if not name and pid:
                if pid not in names:
                    names[pid] = preset_name(ctx, pid)
                name = names[pid]
            snapshots.append((name, ambiguous, rows, started, finished, models))
        return await asyncio.to_thread(_reconcile, native, snapshots, start, end,
                                       getattr(plugin, "_data_dir", None))
    except Exception:
        logger.debug("[multi-decision] 子代理分账暂不可用", exc_info=True)
        return []


def split_calls(calls, buckets):
    edges = [b["start"] for b in buckets]
    result = [[] for _ in buckets]
    for call in calls:
        ts = call["completed_at"]
        i = bisect_right(edges, ts) - 1
        if i >= 0 and ts < buckets[i]["end"]:
            result[i].append(call)
    return result


def probe_filter(calls, transparent):
    """Remove one matching legacy relay per child call, never an unrelated plugin."""
    if not calls:
        return None
    left = Counter((c["completed_at"], c["model"], c["input"], c["output"], c["cached"]) for c in calls)

    def skip(row):
        if row.get("kind", "llm") != "llm":
            return False
        plugin = row.get("plugin")
        if (plugin not in ("subagents", "subagent") and plugin not in transparent
                and row.get("source") != "subagent"):
            return False
        try:
            key = (int(row.get("ts")), row.get("model_name") or row.get("model"),
                   int(row.get("in") or 0), int(row.get("out") or 0), int(row.get("cached") or 0))
        except (TypeError, ValueError, OverflowError):
            return False
        if left[key] <= 0:
            return False
        left[key] -= 1
        return True

    return skip


def merge(totals, calls, aliases, hidden=()):
    """Extend a copy, never the tracer cache. Each native call has its own rate event."""
    if not calls:
        return totals
    result = dict(totals)
    models = result["models"] = dict(totals.get("models") or {})
    kinds = result["kinds"] = dict(totals.get("kinds") or {})
    touched = set()
    for call in calls:
        model = aliases.get(call["model"], call["model"])
        if model in hidden:
            continue
        if model not in touched:
            bucket = models[model] = dict(models.get(model) or {})
            bucket.setdefault("model_name", call["model"])
            bucket.setdefault("identity_source", "subagent")
            events = bucket.get("usage")
            if not isinstance(events, list):
                events = [dict(bucket, timestamp_source="legacy_round")] if bucket.get("calls") else []
            bucket["usage"] = list(events)
            touched.add(model)
        bucket = models[model]
        bucket["usage"].append(call)
        kind = kinds.setdefault(call["kind"], {"subagent": call["subagent"]})
        for item in (result, bucket, kind):
            for field in ("input", "output", "cached"):
                item[field] = int(item.get(field) or 0) + call[field]
            for field in ("rounds", "calls"):
                item[field] = int(item.get(field) or 0) + 1
    result["total"] = result.get("input", 0) + result.get("output", 0)
    return result


def model_rows(stat, model, parts):
    rows = {}
    for event in stat.get("usage") or ():
        if not isinstance(event, dict) or not event.get("subagent"):
            continue
        key = event["plugin"]
        if key not in rows:
            price = parts.get((model, key)) or {}
            rows[key] = {"plugin_id": key, "plugin_name": event["subagent"], "subagent": True,
                         "input": 0, "output": 0, "cached": 0, "calls": 0,
                         "cost": float(price.get("cost") or 0), "unset": bool(price.get("unset")),
                         "approximate": bool(price.get("approximate"))}
        for field in ("input", "output", "cached"):
            rows[key][field] += event[field]
        rows[key]["calls"] += 1
    return sorted(rows.values(), key=lambda r: (-r["calls"], r["plugin_name"]))


def extra_kinds(totals):
    result = []
    for key, item in (totals.get("kinds") or {}).items():
        name = item.get("subagent")
        if name:
            result.append({"key": key, "plugin_id": key, "plugin_name": name, "subagent": True,
                           "kind_label": "子代理", "label": name, "short": name,
                           "color": _COLORS[len(result) % len(_COLORS)]})
    return result
