"""用户黑名单：完全屏蔽不进请求，仅供参考保留消息但不触发决策。

待分配单独保存，旧版本读取时也不会误把它当成生效的拉黑项。

存 data/plugin_data/<id>/user_blacklist.json，不写框架的插件配置：设置页保存时
会把框架内存里没有的键覆盖掉，这类「运行时清单」放自己目录更稳。

结构：
    {"items": [{"uid": "123", "name": "某某", "ts": 1794..., "keep": ["mid", ...], "mode": "block"}],
     "pending_items": []}

keep 是「拉黑那一刻已经在窗口里的消息 id」。用户 m06193 的口径是只剔除拉黑之后
的新消息，历史照留，所以过滤时按 message_id 白名单放行；没有 message_id 的消息
一律放行（宁可多留一条，也别把历史整段删掉）。
"""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

from core.plugin import logger


def _ts_of(value) -> float:
    """时间戳能读就读，读不出来当 0。

    2026-11-18 审查 H08：以前这条转换在 _load 的 for 循环里裸着，一条坏 ts 就抛到
    外层 except，把整份名单清空——等于所有被拉黑的人一次全放出来。
    """
    try:
        return float(value or 0) or 0.0
    except (TypeError, ValueError):
        return 0.0


class UserBlacklist:
    """uid -> {name, ts, keep}。只影响请求上下文，不影响页面显示。"""

    def __init__(self, data_dir, filename: str = "user_blacklist.json"):
        self.path = Path(data_dir) / filename
        self._items: list[dict] = []
        self._extra = {}
        self._legacy = False
        self._load_failed = False
        self.last_save_ok = True
        self._load()

    def _load(self):
        try:
            if self.path.exists():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                items = raw.get("items") if isinstance(raw, dict) else raw
                pending = raw.get("pending_items", []) if isinstance(raw, dict) else []
                if not isinstance(items, list) or not isinstance(pending, list):
                    raise ValueError("invalid blacklist lists")
                if isinstance(raw, dict):
                    self._extra = {k: v for k, v in raw.items() if k not in ("items", "pending_items")}
                self._legacy = not isinstance(raw, dict) or "pending_items" not in raw
                out = []
                for index, it in enumerate(items + pending):
                    if not isinstance(it, dict):
                        continue
                    uid = str(it.get("uid") or "").strip()
                    if not uid:
                        continue
                    keep = it.get("keep")
                    out.append({
                        **it,
                        "mode": ("pending" if index >= len(items) else
                                 "reference" if it.get("mode") == "reference" else "block"),
                        "uid": uid,
                        "name": str(it.get("name") or "").strip(),
                        "ts": _ts_of(it.get("ts")),
                        "keep": [str(x) for x in (keep if isinstance(keep, list) else [])
                                 if str(x).strip()],
                    })
                self._items = out
        except Exception:
            logger.exception("[multi-decision] 读取用户黑名单失败（忽略，用空表）")
            self._load_failed = True
            self._items = []

    def _write(self, items) -> bool:
        """把这份清单写到盘上。写成功返回 True，失败只记日志。

        2026-11-18 审查 M02：以前 _save 吞掉异常、调用方照样改内存并回「已拉黑」，
        页面显示成功、重启就没了。现在先写盘，成功了调用方再提交内存。
        """
        try:
            if self._load_failed:
                raise ValueError("refusing to overwrite unreadable blacklist")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self._legacy:
                backup = self.path.with_name(self.path.name + ".before-modes.bak")
                if not backup.exists():
                    with self.path.open("rb") as src, backup.open("xb") as dst:
                        shutil.copyfileobj(src, dst)
                if backup.read_bytes() != self.path.read_bytes():
                    raise ValueError("blacklist migration backup differs from original")
            tmp = self.path.with_name(self.path.name + ".tmp")
            payload = {**self._extra,
                       "items": [it for it in items if it["mode"] != "pending"],
                       "pending_items": [it for it in items if it["mode"] == "pending"]}
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(self.path)
            self._legacy = False
            self.last_save_ok = True
            return True
        except Exception:
            logger.warning("[multi-decision] 保存或迁移用户黑名单失败，原件未变", exc_info=True)
            self.last_save_ok = False
            return False

    def _save(self) -> bool:
        return self._write(self._items)

    # ------------------------------------------------------------------ 读
    def items(self) -> list[dict]:
        return [dict(it) for it in self._items if it["mode"] != "pending"]

    def pending_items(self) -> list[dict]:
        return [dict(it) for it in self._items if it["mode"] == "pending"]

    def uids(self) -> set[str]:
        return {it["uid"] for it in self.items()}

    def get(self, uid: str) -> dict | None:
        uid = str(uid or "").strip()
        for it in self._items:
            if str(it.get("uid") or "") == uid:
                return dict(it)
        return None

    def keep_of(self, uid: str) -> set[str]:
        it = self.get(uid)
        return set(it.get("keep") or []) if it else set()

    # ------------------------------------------------------------------ 写
    def add(self, uid: str, name: str = "", keep=None, mode: str = "block") -> dict:
        """首次入槽时收集历史，换槽不改变最初的生效分界。"""
        uid = str(uid or "").strip()
        if not uid or mode not in ("block", "reference", "pending"):
            return {}
        keep = [str(x) for x in (keep or []) if str(x).strip()]
        cur = self.get(uid)
        if cur:
            if mode == "pending" and cur["mode"] != "pending":
                return {}
            if cur["mode"] == "pending" and mode != "pending":
                cur.update(ts=time.time(), keep=list(dict.fromkeys(keep)))
            cur["mode"] = mode
            cur["name"] = str(name or "").strip() or cur.get("name") or ""
            items = [cur if str(it.get("uid")) == uid else it for it in self._items]
        else:
            cur = {
                "uid": uid,
                "mode": mode,
                "name": str(name or "").strip(),
                "ts": time.time(),
                "keep": list(dict.fromkeys(keep)),
            }
            items = list(self._items) + [cur]
        if not self._write(items):
            return {}
        self._items = items
        return dict(cur)

    def remove(self, uid: str) -> bool:
        uid = str(uid or "").strip()
        items = [it for it in self._items if str(it.get("uid") or "") != uid]
        if len(items) == len(self._items):
            return False
        if not self._write(items):
            return False
        self._items = items
        return True
