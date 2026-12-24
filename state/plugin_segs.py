"""插件注入段清单（用户 m20722：别的插件往请求里塞的段，自动建卡）。

回复侧重拼 system_prompt 时只认布局里的段，别的插件在 llm_request 钩子里追加的段
会被静默丢掉。逐个插件适配不现实，所以这里做通用机制：第一次见到不认识的段名就
记下来，布局侧按这份清单补一张只读卡，位置和启停归提示词页管。

只记名字、字数与一小段正文样本——正文每轮由那个插件现给，样本只用来在预览里
顶位（用户 m09215：切到没发过请求的会话时，卡片不该空成 0 字）。
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from core.logging_manager import get_logger

logger = get_logger("multi_decision", "orange")

#: 用户 m20722：框架自己的段名，不算插件注入。
FRAMEWORK_NAMES = frozenset({
    "role", "persona", "chat_rules", "attention", "output", "format",
    "accounts", "tools", "memory", "time", "sessions", "chat_env",
    "dynamic_tail", "dynamic_context_start", "dynamic_context_end", "message",
    # R54（G1）：工具说明已并回单个 tools 段；旧稿里可能还有这个历史保留名，
    # 它永远不是别的插件注入的段，不能再被登记成 plugin_seg 假卡。
    "tools_advice",
})

#: 名字只认这种形态：字母数字加 _ . : -，最长 64。
#: 快照里出现过「### 怎么回答」「## 你的身份（Identity）」这种被误当段名的正文片段，
#: 不卡一道的话会建出一堆垃圾卡。
_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")

#: 最多建这么多张卡；超出的名字只走兜底保留，不再建卡。
#: 用户 2026-12-17：上限 12 -> 64；满 64 且新段到来时，先看有没有超过 30 天没出现的旧段可清。
MAX_SEGS = 64

#: 用户 2026-12-17：超过这么多天没在请求里出现的旧段，满额时可被自动清掉（旧卡同步清掉）。
STALE_DAYS = 30
STALE_SECONDS = STALE_DAYS * 24 * 60 * 60

#: 用户 m09215：正文样本最多存这么多字，够预览看个大概就行。
SAMPLE_MAX = 4000


class PluginSegs:
    """插件注入段的登记表，落盘在 plugin_data 下的 plugin_segs.json。"""

    def __init__(self, data_dir):
        self.path = Path(data_dir) / "plugin_segs.json"
        self._data = self._load()

    def _load(self):
        if not self.path.is_file():
            return {"version": 1, "segs": {}}
        try:
            got = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(got, dict) or not isinstance(got.get("segs"), dict):
                raise ValueError("根节点不是对象")
            return got
        except Exception:
            logger.exception("[multi-decision] 插件注入段清单读取失败，按空清单继续：%s", self.path)
            return {"version": 1, "segs": {}}

    @staticmethod
    def is_plugin_name(name):
        """这个名字像不像「别的插件注入的段」。"""
        raw = str(name or "").strip()
        if not raw or raw in FRAMEWORK_NAMES:
            return False
        # 提示词模块自己的 id（pm-xxx）不是插件段。
        if raw.startswith("pm-"):
            return False
        # 用户 m11246：输出格式拆成 format:struct 这类小块后，它们是框架自己的提示词块
        # （prompt_layout 按切点生成），不是别的插件注入的段。以前只认整段 "format"，
        # 于是这 12 个名字被登记成插件注入，提示词页多出一排「插件注入 · format:*」。
        if raw.startswith("format:"):
            return False
        return bool(_NAME_RE.match(raw))

    def note(self, name, chars=0, location="system", text="", *, save=True):
        """记一次「这一轮见到了这个段」。返回是否新增或有需要落盘的更新。

        save=False 时只改内存，由满额清理流程统一备份、落盘和失败回滚。

        用户 m23037：location 记的是它注入在哪——system_prompt 还是 user_prompt。
        两处都要建卡，但位置与「关掉以后从哪儿摘」不一样，所以得分开记。

        用户 m09215：顺手把正文样本存下来。预览是按会话取正文的，切到没发过请求的
        会话就空成 0 字；有样本就能顶位，卡片不再写「还没抓到正文」。
        """
        raw = str(name or "").strip()
        if not self.is_plugin_name(raw):
            return False
        loc = "user" if str(location or "").strip().lower() == "user" else "system"
        sample = str(text or "")[:SAMPLE_MAX]
        segs = self._data.setdefault("segs", {})
        now = time.time()
        item = segs.get(raw)
        if not isinstance(item, dict):
            # 只数现在仍然有效的插件段：历史上登记过的旧格式段（如 format:*）已经不算插件注入，
            # 不能继续占着名额把后来真正要建卡的插件注入（aiimg_media_hint 等）挡在门外。
            active = sum(1 for key, value in segs.items()
                         if key != raw and isinstance(value, dict)
                         and self.is_plugin_name(key))
            if active >= MAX_SEGS:
                logger.warning("[multi-decision] 插件注入段已满 %d 个，%s 只走兜底保留、不再建卡",
                               MAX_SEGS, raw)
                return False
            segs[raw] = {"name": raw, "first_seen": now, "last_seen": now,
                         "chars": int(chars or 0), "hits": 1, "location": loc,
                         "sample": sample, "sample_at": now}
            if save:
                self.save()
            return True
        old = int(item.get("chars") or 0)
        old_sample = str(item.get("sample") or "")
        item["last_seen"] = now
        item["hits"] = int(item.get("hits") or 0) + 1
        item["chars"] = int(chars or 0)
        # 这一轮没拿到正文（渲染失败之类）时别把上一次的样本冲掉。
        if sample:
            item["sample"] = sample
        # 注入位置换了（插件改了实现）也得落盘，不然卡片还按老位置找正文。
        moved = str(item.get("location") or "system") != loc
        item["location"] = loc
        # 字数变化超过 10% 才写盘，别每轮都刷一次文件。
        if moved or old <= 0 or abs(item["chars"] - old) > max(1, old // 10):
            item["sample_at"] = now
            if save:
                self.save()
            return True
        # 样本从无到有、或者隔了一分钟才换一次，也值得落盘（重启后预览还有东西看）。
        if sample and (not old_sample or now - float(item.get("sample_at") or 0) > 60):
            item["sample_at"] = now
            if save:
                self.save()
            return True
        return False

    def names(self):
        """按第一次见到的顺序给出所有已登记的段名。"""
        segs = self._data.get("segs")
        if not isinstance(segs, dict):
            return []
        rows = [v for v in segs.values()
                if isinstance(v, dict) and self.is_plugin_name(v.get("name"))]
        rows.sort(key=lambda v: (float(v.get("first_seen") or 0), str(v.get("name") or "")))
        return [str(v["name"]) for v in rows]

    def info(self, name):
        segs = self._data.get("segs")
        item = segs.get(str(name or "")) if isinstance(segs, dict) else None
        return dict(item) if isinstance(item, dict) else {}

    def owner(self, name):
        """返回登记段的来源插件 ID；旧数据没有这个字段时是空串。"""
        return str(self.info(name).get("owner") or "")

    def set_owner(self, name, owner, *, save=True):
        """记录（或清掉）来源插件 ID；有变化才返回 True。"""
        segs = self._data.get("segs")
        if not isinstance(segs, dict):
            return False
        key = str(name or "")
        item = segs.get(key)
        if not isinstance(item, dict):
            return False
        val = str(owner or "").strip()
        if str(item.get("owner") or "") == val:
            return False
        if val:
            item["owner"] = val
        else:
            item.pop("owner", None)
        if save:
            self.save()
        return True

    def unowned_names(self):
        """还没有来源插件 ID 的已登记段名。"""
        return [n for n in self.names() if not self.owner(n)]

    def stale_names(self, now=None, protect=()):
        """满额时可清的旧段：超过 STALE_SECONDS 没出现，最久没出现的排前面。

        用户 2026-12-17：当前这一轮仍出现的段名放在 protect 里，绝不参与清理。
        """
        segs = self._data.get("segs")
        if not isinstance(segs, dict):
            return []
        try:
            now = time.time() if now is None else float(now)
        except (TypeError, ValueError):
            now = time.time()
        keep = {str(x) for x in (protect or ())}
        cutoff = now - STALE_SECONDS
        rows = []
        for key, item in segs.items():
            if not isinstance(item, dict) or not self.is_plugin_name(key):
                continue
            name = str(key or "")
            if name in keep:
                continue
            try:
                last = float(item.get("last_seen") or 0)
                first = float(item.get("first_seen") or 0)
            except (TypeError, ValueError):
                last, first = 0.0, 0.0
            if last < cutoff:
                rows.append((last, first, name))
        rows.sort()
        return [name for _, _, name in rows]

    def drop_names(self, names):
        """内存里删掉指定登记名（不写盘，由调用方统一落盘/回滚）。"""
        segs = self._data.get("segs")
        if not isinstance(segs, dict):
            return []
        removed = []
        for raw in names or ():
            name = str(raw or "")
            if name and name in segs:
                segs.pop(name, None)
                removed.append(name)
        return removed

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
            return True
        except Exception:
            logger.exception("[multi-decision] 插件注入段清单保存失败：%s", self.path)
            return False
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
