"""待发连发图片折叠（窗口设置「连发图片」）。

同一人在本轮待发里连续发的图片消息合计超过 3 张时，只把前 3 张发给模型，
其余留给 view_images 工具按需取回。分组只统计本轮待发的消息，窗口里已有的
历史图片不参与；页面和记录读的是窗口原文，不受这里影响。
"""
from __future__ import annotations

import re

#: 同一组连发最多发给模型几张
BURST_LIMIT = 3

_UID_RE = re.compile(r"user_id:\s*([^,\]\n]+)")
_NICK_RE = re.compile(r"user_nickname:\s*([^,\]\n]+)")

BURST_HINT_RE = re.compile(
    r"（这组连发图片还有 \\d+ 张没发(?:，需要看就调用 view_images)?）"
)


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
    同一发送者的图片消息连成一组（中间夹的文字消息不打断，换人就另起一组）；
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
        if not mid or count <= 0:
            continue
        if not who:
            who = "\x00" + mid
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
