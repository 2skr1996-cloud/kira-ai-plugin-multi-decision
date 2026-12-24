"""模型价目表：手填每个模型每百万 token 的价格，用来算「最近 24 小时花了多少钱」。

为什么插件自己存价目：框架和供应商都不提供「本次调用花了多少钱」，token 数
有了、单价只有用户知道（各家中转/官方渠道价格还常不一样）。所以这里只做两件
事——把用过的模型记下来，让用户填单价；再拿 token 乘单价出金额（用户 m02080 第 4 条）。

v3.38 起每个模型多一个「缓存命中价」cache：命中缓存的输入 token 比普通输入便宜，
只填 in/out 时命中部分照样按输入价算（不偷偷少算钱）。用户 m03616 第 2 条。

Deletion clears the rates and hides old usage until a later billable call.
Keep its timestamp after reappearance to prevent implicit cross-channel pricing.
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from core.plugin import logger
except ImportError:  # Standalone pricing tools run without the host.
    import logging
    logger = logging.getLogger(__name__)

# 账本行走的是哪条决策链（JEV 还是普通决策）判定在 tracer 里，这里只借用，不自己造一份。
# 老账本行没写 mode，得按 custom:<模型> 认回 JEV，所以价目表也要用同一套口径。
# 单独加载本模块的场景（只跑价目表逻辑的脚本）没有包上下文，退回只认行里写好的 mode。
try:
    from .tracer import Tracer as _LedgerTracer
except Exception:  # pragma: no cover - 只有脱离插件包单独加载时才会走到
    _LedgerTracer = None


def _event_mode(event: dict) -> str:
    if _LedgerTracer is not None:
        return _LedgerTracer._row_mode(event)
    return str(event.get("mode") or "").strip().lower()


# 用户 m05232：账本里「没有模型身份」的那一桶。B3.1.0 之前回复轮写账时还没记模型名，
# 整片挂在它上面；平时跟着 hidden 一起跳过，只有调用方给了补价才参与计价。
_UNKNOWN_NAMES = {"", "unknown", "未记录", "未记录模型"}

DEFAULT_FILE = "pricing.json"
PRICE_UNIT = "元 / 百万 token"
_CURRENCY = "元"
_AUTO_PRICE = object()


def _as_price(value: Any) -> float:
    """单价只接受非负数字；填歪了当 0（等于没填价，不参与计算）。"""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    if num != num or num in (float("inf"), float("-inf")):
        return 0.0
    return round(max(0.0, num), 6)


def _as_int(value: Any) -> int:
    """token 计数只接受整数；填歪了当 0（脏数据不能让整张花费卡片算不出来）。"""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _timestamp(value: Any) -> float:
    try:
        stamp = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return stamp if not isinstance(value, bool) and math.isfinite(stamp) and stamp > 0 else 0.0


def _clean_hidden(value: Any) -> List[str]:
    """hidden 只收模型名：去空白、去空串、去重保序；脏数据当没有。"""
    out: List[str] = []
    if isinstance(value, (list, tuple, set)):
        for item in value:
            name = str(item or "").strip()[:120]
            if name and name not in out:
                out.append(name)
    return out


def _checked_periods(rows: Any) -> List[dict]:
    """Reject corrupt boundaries rather than silently repricing their usage."""
    if not isinstance(rows, list):
        raise ValueError("invalid pricing periods")
    periods = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid pricing period")
        model, aliases = row.get("model"), row.get("aliases")
        until = _timestamp(row.get("until"))
        if (not until or not isinstance(model, str) or not model.strip()
                or not isinstance(aliases, list) or model not in aliases
                or any(not isinstance(a, str) or not a.strip() for a in aliases)
                or "price" not in row or not isinstance(row["price"], (dict, type(None)))
                or not isinstance(row.get("estimated_boundary", False), bool)):
            raise ValueError("invalid pricing period")
        periods.append({**row, "until": until})
    return sorted(periods, key=lambda row: row["until"])


def _clean_peak(value: Any) -> dict:
    """峰价显式扩展；多段列表权威，空价继承，0 是免费。"""
    if not isinstance(value, dict):
        raise ValueError("高峰设置必须是一组完整设置")
    # 用户 m23442：周末默认按高峰算（不是谷价），所以 weekends 的缺省值是 True。
    out = {"enabled": False, "in": None, "out": None, "cache": None,
           "start": "", "end": "", "weekends": True}
    for key in ("enabled", "weekends"):
        item = value.get(key, True if key == "weekends" else False)
        if not isinstance(item, bool):
            raise ValueError("高峰与周末开关必须是开启或关闭")
        out[key] = item
    def clock(item):
        if not isinstance(item, str):
            raise ValueError("高峰时间请填写 00:00–23:59")
        item = item.strip()
        if item and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", item):
            raise ValueError("高峰时间请填写 00:00–23:59")
        return item
    if "periods" in value:
        periods = value["periods"]
        if not isinstance(periods, list):
            raise ValueError("高峰时段必须是起止时间列表")
        out["periods"] = []
        for period in periods:
            if not isinstance(period, dict):
                raise ValueError("每个高峰时段都要填写开始和结束时间")
            start, end = clock(period.get("start", "")), clock(period.get("end", ""))
            # 用户 m00153：起止都没填的那一段等于不存在（前端固定画两行，空行直接丢掉）。
            if not start and not end:
                continue
            if not start or not end or start == end:
                raise ValueError("每个高峰时段请填写不同的开始和结束时间")
            out["periods"].append({"start": start, "end": end})
        # 用户 m00153：一行最多两段，多出来的截掉（老客户端也不会越界）。
        out["periods"] = out["periods"][:2]
        if out["enabled"] and not out["periods"]:
            raise ValueError("开启高峰后请至少填写一个完整时段")
        if out["periods"]:
            out.update(out["periods"][0])  # 仅供旧客户端显示首段，不另计一次
    else:
        for key in ("start", "end"):
            out[key] = clock(value.get(key, ""))
        if out["enabled"] and (not out["start"] or not out["end"] or out["start"] == out["end"]):
            raise ValueError("开启高峰后请填写不同的开始和结束时间")
    for key in ("in", "out", "cache"):
        item = value.get(key)
        if item is None or (isinstance(item, str) and not item.strip()):
            continue
        try:
            number = float(item)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("高峰单价必须是非负数字，留空表示沿用普通价格") from None
        if isinstance(item, bool) or not math.isfinite(number) or number < 0:
            raise ValueError("高峰单价必须是非负数字，留空表示沿用普通价格")
        out[key] = round(number, 6)
    return out


def _event_period(peak: dict, timestamp: Any) -> tuple:
    """只看这次调用的记录时刻；多个时段取并集，不重复计峰。"""
    try:
        stamp = float(timestamp)
        if isinstance(timestamp, bool) or not math.isfinite(stamp) or stamp <= 0:
            return False, True
        local = time.localtime(stamp)
    except (TypeError, ValueError, OverflowError, OSError):
        return False, True
    if not peak.get("enabled") or (local.tm_wday >= 5 and not peak.get("weekends")):
        return False, False
    periods = peak["periods"] if "periods" in peak else [peak]
    minute = local.tm_hour * 60 + local.tm_min
    for period in periods:
        start, end = period["start"], period["end"]
        a = int(start[:2]) * 60 + int(start[3:])
        b = int(end[:2]) * 60 + int(end[3:])
        if a <= minute < b if a < b else minute >= a or minute < b:
            return True, False
    return False, False


class Pricing:
    """价目表落盘在插件数据目录的 pricing.json。

    结构：{"models": {"模型名": {"in": 输入单价, "out": 输出单价, "cache": 缓存命中单价,
                               "per_call": 按次单价（元 / 次，0 = 关）}},
          "hidden": ["删掉的模型名", ...], "deleted_at": {"model": timestamp}, "updated": 时间戳}
    单价单位统一「元 / 百万 token」：各家官网刊例都是这个口径，用户抄数最省事。
    cache 为 0（旧文件没有这个字段时也当 0）表示「没填缓存价」，命中部分按输入价算。
    Only hidden keys are suppressed. A cleared key needs an explicit new price.
    Periods are independent snapshots; entering a new price never removes them.
    """

    def __init__(self, data_dir: Any, filename: str = DEFAULT_FILE):
        self.path = Path(str(data_dir)) / filename
        self._lock = threading.Lock()
        self._cache: Optional[Dict[str, dict]] = None
        # hidden 与 models 一起缓存在内存里，落盘时两份一起写
        self._hidden_cache: Optional[List[str]] = None
        self._deleted_at: Dict[str, float] = {}
        self._periods: List[dict] = []
        self._legacy_bytes = None
        self._original = {}
        self._read_failed = False

    # ------------------------------------------------------------ 读写

    def _read(self) -> Dict[str, dict]:
        """读盘上的价目表（models + hidden 一起读，只读一次）。"""
        cache = self._cache
        if cache is not None:
            return cache
        models: Dict[str, dict] = {}
        hidden: List[str] = []
        try:
            if self.path.is_file():
                original = self.path.read_bytes()
                raw = json.loads(original.decode("utf-8-sig"))
                if not isinstance(raw, dict) or not isinstance(raw.get("models", {}), dict):
                    raise ValueError("invalid pricing table")
                if not isinstance(raw.get("hidden", []), list) or not isinstance(raw.get("deleted_at", {}), dict):
                    raise ValueError("invalid deletion history")
                self._original = raw
                if "deleted_at" not in raw or "periods" not in raw:
                    self._legacy_bytes = original
                hidden = _clean_hidden(raw.get("hidden"))
                # Older versions knew only the last whole-table write, rounded to seconds.
                # Use mtime for subsecond precision only if it matches that second.
                updated = _timestamp(raw.get("updated"))
                mtime = self.path.stat().st_mtime
                if not updated or int(mtime) == updated:
                    updated = mtime
                self._deleted_at = {k: _timestamp(v) for k, v in raw.get("deleted_at", {}).items()}
                estimated = set()
                for key in hidden:
                    if not self._deleted_at.get(key):
                        estimated.add(key)
                        self._deleted_at[key] = _timestamp(updated)
                history = raw.get("periods")
                if "periods" not in raw:
                    # Only the last surviving cutoff is recoverable. Never attach
                    # an old client's stale or newly entered rate to legacy usage.
                    history = []
                    for key, until in self._deleted_at.items():
                        if not key.strip() or not until:
                            continue
                        row = {"model": key, "until": until, "price": None, "aliases": [key]}
                        if key in estimated:
                            row["estimated_boundary"] = True
                        history.append(row)
                self._periods = _checked_periods(history)
                src = raw.get("models")
                if isinstance(src, dict):
                    for name, item in src.items():
                        key = str(name or "").strip()
                        if not key or not isinstance(item, dict):
                            continue
                        models[key] = {
                            "in": _as_price(item.get("in")),
                            "out": _as_price(item.get("out")),
                            # 旧价目文件没有 cache 字段：当 0，等于「没填缓存价」
                            "cache": _as_price(item.get("cache")),
                        }
                        # 用户 m13945：按次计价（元 / 次）。0 = 关，不落这个键——
                        # 旧价目行的形状（in/out/cache 三价）保持原样，老客户端存回来也不变。
                        _call = _as_price(item.get("per_call"))
                        if _call > 0:
                            models[key]["per_call"] = _call
                        # 用户 m20332：框架不回报 provider 的模型（gemini-3.8-flash-high
                        # 之类）渠道一直是空的，价目表里手填一个覆盖值，优先于账本和配置。
                        _prov = str(item.get("provider") or "").strip()[:60]
                        if _prov:
                            models[key]["provider"] = _prov
                        if item.get("peak") is not None:
                            try:
                                models[key]["peak"] = _clean_peak(item["peak"])
                            except ValueError:
                                pass  # 旧文件中损坏的扩展不抹掉其他模型和普通三价
        except Exception:
            logger.warning("[multi-decision] 价目读取失败，已保护原文件", exc_info=True)
            self._read_failed = True
            self._deleted_at = {}
            self._periods = []
            models = {}
            hidden = []
        self._cache = models
        self._hidden_cache = hidden
        return models

    def _load(self) -> Dict[str, dict]:
        """老名字，等同于 _read（保留给旧调用方）。"""
        return self._read()

    def _write(self, models: Dict[str, dict], hidden: List[str], deleted_at: Dict[str, float],
               *, archive: Optional[dict] = None) -> None:
        """原子替换成功后才发布缓存；失败必须通知调用方，不能假报已保存。"""
        tmp = self.path.with_suffix(".tmp")
        try:
            if self._read_failed:
                raise ValueError("价目文件读取失败，未覆盖原文件")
            periods = self._periods if archive is None else _checked_periods([*self._periods, archive])
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self._legacy_bytes is not None:
                if self.path.read_bytes() != self._legacy_bytes:
                    raise ValueError("价目文件在迁移前已变更，未覆盖原文件")
                suffix = ".before-periods.bak" if "deleted_at" in self._original else ".before-deleted-at.bak"
                backup = self.path.with_name(self.path.name + suffix)
                if not backup.exists():
                    with backup.open("xb") as dst:
                        dst.write(self._legacy_bytes)
                        dst.flush()
                        os.fsync(dst.fileno())
                if backup.read_bytes() != self._legacy_bytes or self.path.read_bytes() != self._legacy_bytes:
                    raise ValueError("价目迁移备份与原文件不匹配，未覆盖原文件")
            # Visibility-only writes must not normalize away unrelated price extensions.
            previous = self._original.get("models", {})
            stored = {k: previous[k] if k in previous and self._cache.get(k) == v else v
                      for k, v in models.items()}
            payload = {**self._original, "models": stored, "hidden": list(hidden),
                       "deleted_at": deleted_at, "periods": periods, "updated": int(time.time())}
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception:
            logger.warning("[multi-decision] 价目保存或迁移失败，未覆盖原文件", exc_info=True)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        self._original = payload
        self._cache = copy.deepcopy(models)
        self._hidden_cache = list(hidden)
        self._deleted_at = dict(deleted_at)
        self._periods = periods
        self._legacy_bytes = None

    def periods(self) -> List[dict]:
        """Closed periods in ascending order; until is inclusive, None means unpriced."""
        with self._lock:
            self._read()
            return copy.deepcopy(self._periods)

    def hidden(self) -> List[str]:
        """价目页删掉的模型名（按删除先后），返回副本。"""
        with self._lock:
            self._read()
            return list(self._hidden_cache or [])

    def all(self) -> Dict[str, dict]:
        """当前价目（模型名 → {"in","out","cache"}），返回副本，调用方随便改。

        hidden 里的模型不返回：前端拿这份清单直接渲染，删掉的就不会再冒出来。
        """
        with self._lock:
            models = self._read()
            gone = set(self._hidden_cache or [])
            return {k: copy.deepcopy(v) for k, v in models.items() if k not in gone}

    def cleared(self) -> set:
        """Deleted rates must not be re-seeded from a different provider."""
        with self._lock:
            self._read()
            return set(self._deleted_at)

    def reveal_used(self, stats: dict, aliases: dict, children=()) -> None:
        """Unhide once, on dated usage. Never infer calls from bucket bounds or totals."""
        with self._lock:
            models = self._read()
            hidden = self._hidden_cache or []
            if not hidden:
                return
            now = time.time()
            # Multiple legacy keys may represent one deleted row. Use its newest cutoff.
            waiting = set(hidden)
            cutoffs = {}
            for key in hidden:
                rep = aliases.get(key, key)
                if rep in waiting:
                    cutoffs[rep] = max(self._deleted_at[key], cutoffs.get(rep, 0.0))
            revived = set()

            def is_new(key, event):
                if key not in cutoffs or not isinstance(event, dict):
                    return False
                stamp = _timestamp(event.get("started_at", event.get("ts")))
                return (cutoffs[key] < stamp <= now and
                        (_as_int(event.get("input")) > 0 or _as_int(event.get("output")) > 0))

            for name, bucket in stats.items():
                rep = aliases.get(name, name)
                if rep not in cutoffs or not isinstance(bucket, dict):
                    continue
                if any(is_new(rep, event) for event in bucket.get("usage") or ()):
                    revived.add(rep)
            for event in children:
                rep = aliases.get(event["model"], event["model"])
                if is_new(rep, event):
                    revived.add(rep)
            if not revived:
                return
            # A stale whole-table save from an older client may have carried deleted prices.
            revived = {k for k in hidden if aliases.get(k, k) in revived}
            keep = {k: v for k, v in models.items() if k not in revived}
            try:
                self._write(keep, [k for k in hidden if k not in revived], self._deleted_at)
            except (OSError, ValueError):
                # _write warned and kept the original caches; retry on the next view.
                return

    def hide(self, name: Any, aliases=(), *, price=_AUTO_PRICE) -> List[str]:
        """删掉一个模型的价目：单价清空、模型名记进 hidden。返回最新的 hidden 列表。

        只删价目页那一条，不动历史轨迹——已经花掉的钱还是已经花掉了。
        Pass the effective merged price if known, or explicit None for an unpriced row.
        """
        key = str(name or "").strip()[:120]
        with self._lock:
            models = dict(self._read())
            hidden = list(self._hidden_cache or [])
            if not key:
                return hidden
            if isinstance(aliases, str):
                aliases = (aliases,)
            group = _clean_hidden([key, *aliases])
            if price is _AUTO_PRICE:
                price = next((models[k] for k in group if k in models and k not in hidden), None)
            if key not in hidden:
                hidden.append(key)
            for item in group:
                models.pop(item, None)
            deleted_at = dict(self._deleted_at)
            deleted_at[key] = time.time()
            archive = {"model": key, "until": deleted_at[key], "aliases": group, "price": copy.deepcopy(price)}
            self._write(models, hidden, deleted_at, archive=archive)
            return list(hidden)

    def save(self, models: Any) -> Dict[str, dict]:
        """整表保存；旧客户端省略 peak 时保留扩展，显式 null 才清除。"""
        clean: Dict[str, dict] = {}
        provided = set()
        provided_prov = set()
        # 用户 m13945：按次价跟渠道一样，旧客户端不传这个键时按旧值补回，不能被保存抹掉。
        provided_call = set()
        if isinstance(models, dict):
            for name, item in models.items():
                key = str(name or "").strip()[:120]
                if not key:
                    continue
                row = item if isinstance(item, dict) else {}
                clean[key] = {"in": _as_price(row.get("in")),
                              "out": _as_price(row.get("out")),
                              "cache": _as_price(row.get("cache"))}
                # 用户 m13945：按次价只在填了（> 0）时落盘，0 = 关；
                # 这样没填按次价的模型行还是 in/out/cache 三价原样。
                _call = _as_price(row.get("per_call"))
                if _call > 0:
                    clean[key]["per_call"] = _call
                # 用户 m20332：手填的渠道跟着价目一起存；旧客户端不传这个键时
                # 下面按 previous 补回旧值，不能因为一次保存就把渠道抹掉。
                if "provider" in row:
                    provided_prov.add(key)
                    _prov = str(row.get("provider") or "").strip()[:60]
                    if _prov:
                        clean[key]["provider"] = _prov
                if "per_call" in row:
                    provided_call.add(key)
                if "peak" in row:
                    provided.add(key)
                    if row["peak"] is not None:
                        clean[key]["peak"] = _clean_peak(row["peak"])
        with self._lock:
            previous = self._read()
            for key in clean:
                if key not in provided_prov:
                    old_prov = previous.get(key, {}).get("provider")
                    if old_prov:
                        clean[key]["provider"] = old_prov
                if key not in provided_call:
                    old_call = previous.get(key, {}).get("per_call")
                    if old_call:
                        clean[key]["per_call"] = old_call
                old_peak = previous.get(key, {}).get("peak")
                if key not in provided and old_peak is not None:
                    clean[key]["peak"] = copy.deepcopy(old_peak)
                elif ("peak" in clean[key] and "periods" not in clean[key]["peak"]
                      and isinstance(old_peak, dict) and "periods" in old_peak):
                    # 旧单段客户端只编辑首段；只有显式 periods 才能删除后续段。
                    peak = clean[key]["peak"]
                    first = [{"start": peak["start"], "end": peak["end"]}] if (peak["start"] or peak["end"]) else []
                    # 禁用且空端点的旧表单没有表达删段；重复保存也必须保全列表。
                    remaining = old_peak["periods"][1:] if first else old_peak["periods"]
                    peak["periods"] = first + copy.deepcopy(remaining)
                    clean[key]["peak"] = _clean_peak(peak)
            hidden = list(self._hidden_cache or [])
            for key in hidden:
                clean.pop(key, None)
            deleted_at = {k: v for k, v in self._deleted_at.items() if k not in clean}
            self._write(clean, hidden, deleted_at)
            return copy.deepcopy(clean)

    # ------------------------------------------------------------ 算钱

    def summarize(self, totals: Any, prices: Any = None, hidden: Any = None,
                  fallback: Any = None) -> Dict[str, Any]:
        """逐调用计价；业务轮汇总不再次叠加，旧记录只作近似估算。

        prices / hidden 可选：调用方已经按「同一个模型只留一个 key」重排过的价目表
        与删除名单（用户 m04493）。账本里 provider_id:model_id 与模型名是同一个
        模型，不重排的话有量的那行查不到价、显示「未定价」。不传就照旧读盘。
        用户 m05232：fallback 可选，形如 {"reply": {"in":..,"out":..,"cache":..}}。
        账本里没有模型身份的行（B3.1.0 之前的回复轮）平时算不出钱，调用方把「当时
        真正在用的回复模型」单价传进来，这里只给这一类行用，并标成 estimated；
        账本本身不动，价目表也不会因此多出一行。
        """
        if isinstance(prices, dict):
            prices = {str(k): v for k, v in prices.items() if isinstance(v, dict)}
        else:
            prices = self.all()
        if isinstance(hidden, (list, tuple, set)):
            gone = {str(k) for k in hidden}
        else:
            gone = set(self.hidden())
        # 用户 m05232：补价表只收「至少填了一个价」的项，空价等于没给。
        fb: Dict[str, dict] = {}
        if isinstance(fallback, dict):
            for kind, one in fallback.items():
                if isinstance(one, dict) and (one.get("in") or one.get("out") or one.get("cache")):
                    fb[str(kind)] = one
        stats = (totals or {}).get("models") if isinstance(totals, dict) else {}
        stats = stats if isinstance(stats, dict) else {}
        parts, unset = [], []
        total = normal_total = peak_total = 0.0
        any_approximate = any_unknown = False
        # 用户 m19461 图7：命中率与花费要按插件分开记——(模型, 插件) 一份，前端在
        # 「缓存命中率」「费用」两列各写一行；我们自己的那部分用总数减掉插件部分。
        by_plugin: Dict[tuple, Dict[str, Any]] = {}
        child_total, child_calls, child_priced = 0.0, 0, False
        # v4.68（用户 m02472）：花费卡片要把「回复 / 决策」分开显示，逐事件按 kind 再记一份。
        by_kind: Dict[str, Dict[str, Any]] = {}

        def _kind_bucket(kind: str) -> Dict[str, Any]:
            return by_kind.setdefault(str(kind or "reply"), {
                "cost": 0.0, "input": 0, "output": 0, "cached": 0, "calls": 0})
        # 用户 m21592：柱顶要写「决策 / JEV 决策 / 回复」各花了多少，光有 kind 分不开
        # JEV（JEV 也是一种 decision），所以再按事件上的 mode 记一份。
        by_mode: Dict[str, Dict[str, Any]] = {}

        def _mode_bucket(mode: str) -> Dict[str, Any]:
            return by_mode.setdefault(str(mode), {
                "cost": 0.0, "input": 0, "output": 0, "cached": 0, "calls": 0, "priced": False})
        for name, bucket in stats.items():
            if not isinstance(bucket, dict):
                continue
            # 用户 m05232：「未记录模型」这一桶平时跟着 hidden 一起跳过；只有调用方
            # 明确给了补价（fallback）时才放进来，用当时的回复模型单价估一遍。
            is_unknown = str(name) in _UNKNOWN_NAMES
            if str(name) in gone and not (is_unknown and fb):
                continue
            price = prices.get(str(name)) or {}
            pin = float(price.get("in") or 0)
            pout = float(price.get("out") or 0)
            pcache = float(price.get("cache") or 0)
            # 用户 m13945：按次单价（元 / 次）。填了就不再看 token，整条按次数算。
            pcall = float(price.get("per_call") or 0)
            peak = price.get("peak") or {}
            usage = bucket.get("usage")
            events = usage if isinstance(usage, list) else [dict(bucket, timestamp_source="legacy_round")]
            # 这个模型填没填价，事件循环里就要用（分 kind 的花费要标出「未定价」）
            # 用户本轮：新加入的模型单价默认就是 0，价目表里没这一行也按 0 元算，
            # 不再标「未定价」；只有「未记录模型」（没有模型身份）才算真的没法定价。
            no_price_row = str(name) not in prices
            is_unset = no_price_row and is_unknown
            inp = outp = cached = 0
            normal_cost = peak_cost = 0.0
            approximate = unknown_time = False
            fb_used = False
            part_kinds: Dict[str, float] = {}
            for event in events:
                if not isinstance(event, dict):
                    continue
                a = max(0, _as_int(event.get("input")))
                b = max(0, _as_int(event.get("output")))
                c = min(a, max(0, _as_int(event.get("cached"))))
                inp += a
                outp += b
                cached += c
                is_peak, missing_time = _event_period(peak, event.get("ts"))
                unknown_time = unknown_time or missing_time
                # 用户 m03716：峰价没启用时，事件时间只影响能不能判断时段，
                # 不影响单价；历史事件时间不精确不能把整行标成近似。
                event_approximate = bool(peak.get("enabled")) and (
                    missing_time or event.get("timestamp_source") != "request_start")
                approximate = approximate or event_approximate
                rate_in, rate_out = pin, pout
                rate_cache = pcache if pcache > 0 else pin
                if is_peak:
                    if peak.get("in") is not None:
                        rate_in = peak["in"]
                    if peak.get("out") is not None:
                        rate_out = peak["out"]
                    # 普通 cache=0 保留旧「未填」语义，继承时跟随实际输入价。
                    rate_cache = pcache if pcache > 0 else rate_in
                    if peak.get("cache") is not None:
                        rate_cache = peak["cache"]
                # 用户 m05232：这一行没有模型身份（写账时还没记），按调用方给的
                # 「当时的回复模型」单价估算；账本不动，只影响这一次统计。
                fb_price = fb.get(str(event.get("kind") or "reply")) if (no_price_row and is_unknown) else None
                if fb_price:
                    rate_in = float(fb_price.get("in") or 0)
                    rate_out = float(fb_price.get("out") or 0)
                    rate_cache = float(fb_price.get("cache") or 0) or rate_in
                    fb_used = True
                cost = (pcall if pcall > 0 else
                        ((a - c) * rate_in + c * rate_cache + b * rate_out) / 1000000.0)
                _pl = str(event.get("plugin") or "").strip()
                if _pl:
                    _pk = (str(name), _pl)
                    _pb = by_plugin.get(_pk)
                    if _pb is None:
                        _pb = by_plugin[_pk] = {
                            "model": str(name), "plugin_id": _pl, "cost": 0.0,
                            "input": 0, "output": 0, "cached": 0, "calls": 0,
                            "unset": bool(is_unset), "approximate": False}
                    if event.get("subagent"):
                        _pb["subagent"] = True
                        child_total += cost
                        child_calls += 1
                        child_priced = child_priced or not is_unset
                    _pb["cost"] += cost
                    _pb["input"] += a
                    _pb["output"] += b
                    _pb["cached"] += c
                    _pb["calls"] += 1
                    _pb["approximate"] = bool(_pb["approximate"]) or event_approximate
                kb = _kind_bucket(str(event.get("kind") or "reply"))
                kb["priced"] = bool(kb.get("priced")) or not is_unset or bool(fb_price)
                if fb_price or (event.get("subagent") and event_approximate):
                    kb["estimated"] = True
                kb["cost"] += cost
                kb["input"] += a
                kb["output"] += b
                kb["cached"] += c
                kb["calls"] += 1
                part_kinds[str(event.get("kind") or "reply")] = part_kinds.get(str(event.get("kind") or "reply"), 0.0) + cost
                # 用户 m02330：老账本行没写 mode，JEV 的花费会留在「决策」里；
                # 判行的口径跟走势图那份一致，都走 tracer 的 _row_mode。
                _mode = _event_mode(event)
                if _mode:
                    mbm = _mode_bucket(_mode)
                    mbm["priced"] = bool(mbm.get("priced")) or not is_unset
                    mbm["cost"] += cost
                    mbm["input"] += a
                    mbm["output"] += b
                    mbm["cached"] += c
                    mbm["calls"] += 1
                if is_peak:
                    peak_cost += cost
                else:
                    normal_cost += cost
            # 按次计价的模型可能一次 token 都没记（纯次数计费），不能因为没 token 就跳过。
            if not (inp or outp or pcall):
                continue
            cost = normal_cost + peak_cost
            total += cost
            normal_total += normal_cost
            peak_total += peak_cost
            any_approximate = any_approximate or approximate
            any_unknown = any_unknown or unknown_time
            if is_unset and not fb_used:
                unset.append(str(name))
            parts.append({"model": str(name), "input": inp, "output": outp,
                          "cached": cached, "cost": round(cost, 4), "priced": True,
                          "unset": is_unset and not fb_used, "estimated": bool(fb_used),
                          "normal_cost": round(normal_cost, 4),
                          "peak_cost": round(peak_cost, 4), "approximate": bool(approximate),
                          "unknown_time": bool(unknown_time),
                          "reply_cost": round(part_kinds.get("reply", 0.0), 4),
                          "decision_cost": round(part_kinds.get("decision", 0.0), 4)})
        parts.sort(key=lambda x: (-x["cost"], x["model"]))
        plugin_parts = [{"model": v["model"], "plugin_id": v["plugin_id"],
                         "cost": round(v["cost"], 4), "input": v["input"],
                         "output": v["output"], "cached": v["cached"],
                         "calls": v["calls"], "unset": bool(v["unset"]),
                         "approximate": bool(v["approximate"]),
                         **({"subagent": True} if v.get("subagent") else {})}
                        for v in by_plugin.values()]
        plugin_parts.sort(key=lambda x: (-x["cost"], x["model"], x["plugin_id"]))
        kinds_out = {k: {"total": round(v["cost"], 4), "input": v["input"], "output": v["output"],
                        "cached": v["cached"], "calls": v["calls"],
                        "priced": bool(v.get("priced")),
                        "estimated": bool(v.get("estimated"))} for k, v in by_kind.items()}
        modes_out = {k: {"total": round(v["cost"], 4), "input": v["input"], "output": v["output"],
                        "cached": v["cached"], "calls": v["calls"],
                        "priced": bool(v.get("priced")),
                        "estimated": bool(v.get("estimated"))} for k, v in by_mode.items()}
        return {"total": round(total, 4), "currency": _CURRENCY, "unit": PRICE_UNIT,
                "priced": any(p["priced"] for p in parts), "parts": parts,
                "plugin_parts": plugin_parts,
                "subagent": {"total": round(child_total, 4), "calls": child_calls, "priced": child_priced},
                "by_kind": kinds_out, "by_mode": modes_out,
                "unpriced": [], "unset": unset, "normal_cost": round(normal_total, 4),
                "peak_cost": round(peak_total, 4), "approximate": bool(any_approximate),
                "unknown_time": bool(any_unknown)}
