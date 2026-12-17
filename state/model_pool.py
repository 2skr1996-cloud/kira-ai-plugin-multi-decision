"""五个候选共用的调度规则。一次计划对应一次判断或回复，不对应工具步骤。"""
from __future__ import annotations

import time
from dataclasses import dataclass


class NoReplyModel(RuntimeError):
    """所有可选回复模型均在冷却，不能隐式回落到宿主。"""


def client_identity(client, fallback=""):
    """使用内部编号而非展示名；同名模型可以来自不同服务商。"""
    model = getattr(client, "model", None)
    provider = getattr(model, "provider_id", None)
    name = getattr(model, "model_id", None)
    return f"{provider}:{name}" if provider and name else fallback


@dataclass(frozen=True)
class Slot:
    index: int
    key: str
    effort: str
    identity: str


@dataclass
class _Cursor:
    signature: tuple
    position: int = 0
    completed: int = 0


class ModelPool:
    def __init__(self):
        self.cooldowns: dict[str, float] = {}
        self.failures: dict[str, int] = {}
        self.cursors: dict[tuple[str, str], _Cursor] = {}

    def reset(self, identity):
        self.cooldowns.pop(identity, None)
        self.failures.pop(identity, None)

    def forget(self, sid):
        for chain in ("reply", "decision", "jev"):
            self.cursors.pop((chain, sid), None)

    def available(self, identity):
        until = self.cooldowns.get(identity)
        if until is None:
            return True
        if until > time.time():
            return False
        self.cooldowns.pop(identity, None)
        return True


def pool_for(owner):
    # 仅属于此插件实例；热重载时不继承上一个实例的临时状态。
    pool = getattr(owner, "_mdp_model_pool", None)
    if pool is None:
        pool = owner._mdp_model_pool = ModelPool()
    return pool


def _number(value, default, low, high):
    try:
        return min(high, max(low, int(value)))
    except (TypeError, ValueError, OverflowError):
        return default


class Plan:
    def __init__(self, pool, scope, slots, switch, rotate, count, cooldown, preview):
        self.pool, self.scope, self.slots = pool, scope, slots
        self.switch, self.rotate = switch, rotate
        self.count, self.cooldown = count, cooldown
        self._finished = preview
        signature = (tuple(s.identity for s in slots), rotate, count)
        cursor = pool.cursors.get(scope)
        if cursor is None or cursor.signature != signature:
            cursor = _Cursor(signature)
            if not preview:
                pool.cursors[scope] = cursor
        self._cursor = cursor
        start = cursor.position if rotate else 0
        ordered = slots[start:] + slots[:start]
        if not switch:
            ordered = ordered[:1]
        self.order = [s for s in ordered if self.available(s)]

    def available(self, slot):
        return self.pool.available(slot.identity)

    def failure(self, slot):
        """只在一个候选的重试结束后调用，不能缩短并发失败设下的冷却。"""
        if not self._finished:
            deadlines = self.pool.cooldowns
            deadlines[slot.identity] = max(deadlines.get(slot.identity, 0),
                                           time.time() + self.cooldown)

    def success(self, slot):
        """结算一次完整请求。过期配置、预检和重复回调不移动游标。"""
        if self._finished:
            return
        self._finished = True
        cursor = self._cursor
        if not self.rotate or self.pool.cursors.get(self.scope) is not cursor:
            return
        pos = self.slots.index(slot)
        if cursor.position != pos:
            cursor.position, cursor.completed = pos, 0
        cursor.completed += 1
        if cursor.completed >= self.count:
            cursor.position = (pos + 1) % len(self.slots)
            cursor.completed = 0


def plan_for(owner, chain, sid, get, identity=None, *, preview=False):
    """旧主备仍占前两位；同一真实模型只参与一次，保留第一次的等级。"""
    def read(suffix, default=""):
        value = get(f"{chain}_{suffix}", default)
        return default if value is None else value

    slots = []
    seen = set()
    for i in range(1, 6):
        model_key = ("model", "fallback_model")[i - 1] if i <= 2 else f"model_{i}"
        key = str(read(model_key) or "").strip()
        if not key and i > 1:
            continue
        # 原回复链仅配备用时直接使用它；决策/JEV 的空首选是宿主默认槽。
        if not key and chain == "reply" and read("fallback_model"):
            continue
        resolved = (identity(key) if identity else key) or key or f"@default:{chain}:{sid}"
        if resolved in seen:
            continue
        seen.add(resolved)
        effort = ""
        if chain != "jev":
            field = ("reasoning_effort", "fallback_reasoning_effort")[i - 1] if i <= 2 else f"reasoning_effort_{i}"
            effort = str(read(field) or "").strip().lower()
        slots.append(Slot(i, key, effort, resolved))
    return Plan(pool_for(owner), (chain, sid), slots, bool(read("fail_switch", True)),
                bool(read("rotation_enabled", False)),
                _number(read("rotation_count", 3), 3, 1, 999),
                _number(read("fallback_cooldown", 1800), 1800, 60, 86400), preview)
