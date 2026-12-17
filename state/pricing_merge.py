"""把改价前的旧账并回当前行（用户 m34537：同一渠道同一模型能合就合）。"""
from __future__ import annotations

_COUNT_FIELDS = ("input", "output", "cached", "rounds", "decision_rounds", "reply_rounds", "calls")


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _peak_periods(peak):
    data = peak if isinstance(peak, dict) else {}
    rows = data.get("periods")
    if not isinstance(rows, list):
        rows = [{"start": data.get("start", ""), "end": data.get("end", "")}] if (data.get("start") or data.get("end")) else []
    return tuple((str(t.get("start") or ""), str(t.get("end") or "")) for t in rows if isinstance(t, dict))


def rate_signature(price):
    """只比影响算钱的字段，忽略保存时间之类。"""
    if not isinstance(price, dict):
        return None
    peak = price.get("peak") if isinstance(price.get("peak"), dict) else {}
    return (
        _num(price.get("in")), _num(price.get("out")), _num(price.get("cache")),
        _num(price.get("per_call")),
        bool(peak.get("enabled")), _num(peak.get("in")), _num(peak.get("out")), _num(peak.get("cache")),
        _peak_periods(peak), bool(peak.get("weekends", True)),
    )


def _channel(price, row):
    """渠道：价目里手填的优先，其次自动识别到的。"""
    if isinstance(price, dict):
        name = str(price.get("provider") or "").strip()
        if name:
            return name
    for field in ("provider", "provider_name", "provider_auto", "provider_id"):
        name = str((row or {}).get(field) or "").strip()
        if name:
            return name
    return ""


def _merge_plugins(target, extra):
    seen = {}
    for item in list(target.get("plugins") or []):
        key = str(item.get("plugin_id") or item.get("id") or item.get("name") or "")
        seen[key] = dict(item)
    for item in list(extra.get("plugins") or []):
        key = str(item.get("plugin_id") or item.get("id") or item.get("name") or "")
        if key in seen:
            seen[key]["count"] = int(seen[key].get("count") or seen[key].get("calls") or 0) + \
                int(item.get("count") or item.get("calls") or 0)
            seen[key]["calls"] = seen[key]["count"]
        else:
            seen[key] = dict(item)
    target["plugins"] = list(seen.values())


def _sum_into(target, extra, fields):
    for field in fields:
        if field in extra or field in target:
            target[field] = float(target.get(field) or 0) + float(extra.get(field) or 0)


def _find_part(parts, model):
    for part in parts or []:
        if str(part.get("model") or "") == model:
            return part
    return None


def merge_archives(rows, history_rows, cost, history_cost, current_prices, alias=None):
    """同渠道、同模型、单价没变过的旧账并进当前行；变过价的仍单独留一行。"""
    alias = alias or {}
    cost = cost or {}
    history_cost = history_cost or {}
    index = {str(row.get("model") or ""): row for row in rows}
    parts = list(cost.get("parts") or [])
    parts_h = list(history_cost.get("parts") or [])
    plugin_parts = list(cost.get("plugin_parts") or [])
    plugin_parts_h = list(history_cost.get("plugin_parts") or [])
    merged, merged_money = [], 0.0
    for row in history_rows:
        source = str(row.get("source_model") or row.get("model") or "")
        key = alias.get(source, source)
        target = index.get(key)
        if target is None or target.get("active") is False:
            continue
        old_price, new_price = row.get("price"), (current_prices or {}).get(key)
        if rate_signature(old_price) is None or rate_signature(old_price) != rate_signature(new_price):
            continue
        if _channel(old_price, row) != _channel(new_price, target):
            continue
        _sum_into(target, row, _COUNT_FIELDS)
        _merge_plugins(target, row)
        target["input"] = int(target.get("input") or 0)
        target["output"] = int(target.get("output") or 0)
        target["cached"] = int(target.get("cached") or 0)
        target["archived"] = list(target.get("archived") or []) + [{
            "since": row.get("since"), "archived_at": row.get("archived_at"),
            "input": int(row.get("input") or 0), "output": int(row.get("output") or 0),
            "cached": int(row.get("cached") or 0), "calls": int(row.get("calls") or 0),
            "cost": float(row.get("cost") or 0), "price": row.get("price"),
        }]
        target["cost"] = float(target.get("cost") or 0) + float(row.get("cost") or 0)
        piece = _find_part(parts_h, str(row.get("model") or ""))
        if piece is not None:
            parts_h.remove(piece)
            merged_money += float(piece.get("cost") or 0)
            sink = _find_part(parts, key)
            if sink is None:
                sink = {"model": key, "input": 0, "output": 0, "cached": 0, "cost": 0.0,
                        "priced": True, "estimated": False, "normal_cost": 0.0,
                        "peak_cost": 0.0, "approximate": False, "unknown_time": False,
                        "reply_cost": 0.0, "decision_cost": 0.0}
                parts.append(sink)
            for field in ("input", "output", "cached", "cost", "normal_cost", "peak_cost",
                          "reply_cost", "decision_cost"):
                sink[field] = round(float(sink.get(field) or 0) + float(piece.get(field) or 0), 4)
            target["cost"] = round(float(sink.get("cost") or 0), 4)
            sink["approximate"] = bool(sink.get("approximate")) or bool(piece.get("approximate"))
            sink["unknown_time"] = bool(sink.get("unknown_time")) or bool(piece.get("unknown_time"))
        moved = [p for p in plugin_parts_h if str(p.get("model") or "") == str(row.get("model") or "")]
        for item in moved:
            plugin_parts_h.remove(item)
            item = dict(item, model=key)
            hit = next((p for p in plugin_parts
                        if p.get("model") == key and p.get("plugin_id") == item.get("plugin_id")), None)
            if hit is None:
                plugin_parts.append(item)
            else:
                for field in ("cost", "input", "output", "cached", "calls"):
                    hit[field] = round(float(hit.get(field) or 0) + float(item.get(field) or 0), 4)
        merged.append(row)
    kept = [row for row in history_rows if row not in merged]
    cost["parts"] = parts
    cost["plugin_parts"] = plugin_parts
    history_cost["parts"] = parts_h
    history_cost["plugin_parts"] = plugin_parts_h
    cost["total"] = round(float(cost.get("total") or 0) + merged_money, 4)
    history_cost["total"] = round(float(history_cost.get("total") or 0) - merged_money, 4)
    cost["approximate"] = bool(cost.get("approximate")) or any(bool(r.get("approximate")) for r in merged)
    return rows, kept, cost, history_cost