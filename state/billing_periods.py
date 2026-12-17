"""Separate deleted price periods before computing any model or chart totals."""

from bisect import bisect_left
from collections import defaultdict
from datetime import datetime
from math import isfinite


def _time(value):
    try:
        ts = float(value)
    except (ValueError, TypeError, OverflowError):
        return 0.0
    return ts if isfinite(ts) and ts > 0 else 0.0


def probe_event(row, ts):
    """The probe records completion; the boundary is the request start."""
    def count(key):
        try:
            return max(0, int(row.get(key) or 0))
        except (TypeError, ValueError, OverflowError):
            return 0

    inp = count("in")
    return {"input": inp, "output": count("out"), "cached": min(inp, count("cached")),
            "ts": ts, "started_at": ts - count("ms") / 1000.0,
            "kind": "reply", "timestamp_source": "request_start"}


def _add(target, event):
    for field in ("input", "output", "cached"):
        target[field] = target.get(field, 0) + int(event.get(field) or 0)
    target["calls"] = target.get("calls", 0) + 1


def _aggregate(models):
    """Rebuild only the selected slice; do not count tool calls as rounds."""
    out = {"models": models, "kinds": {}, "modes": {}, "calls": 0,
           "rounds": 0, "input": 0, "output": 0, "cached": 0}
    rounds = set()
    for name, bucket in models.items():
        own = set()
        for index, event in enumerate(bucket["usage"]):
            kind = event.get("kind") or "reply"
            rid = event.get("_billing_round", (name, index))
            _add(bucket, event)
            if rid not in own:
                own.add(rid)
                if kind in ("decision", "reply"):
                    field = kind + "_rounds"
                    bucket[field] = bucket.get(field, 0) + 1
            if kind == "probe":
                plugin = event.get("plugin")
                if plugin:
                    counts = bucket.setdefault("plugins", {})
                    counts[plugin] = counts.get(plugin, 0) + 1
                    _add(bucket.setdefault("plugin_usage", {}).setdefault(plugin, {}), event)
                # Probe totals have their own chart series, not a second core round.
                continue
            part = out["kinds"].setdefault(kind, {})
            if event.get("subagent"):
                part["subagent"] = event["subagent"]
            targets = [out, part]
            if event.get("mode"):
                targets.append(out["modes"].setdefault(event["mode"], {}))
            for target in targets:
                _add(target, event)
                if rid not in rounds:
                    target["rounds"] = target.get("rounds", 0) + 1
            rounds.add(rid)
        bucket["rounds"] = len(own)
    out["total"] = out["input"] + out["output"]
    for kind in ("decision", "reply"):
        out[kind + "_rounds"] = out["kinds"].get(kind, {}).get("rounds", 0)
    for bucket in (out, *out["kinds"].values(), *out["modes"].values()):
        bucket["cache_hit"] = round(bucket["cached"] * 100 / bucket["input"], 1) if bucket["input"] else None
    return out


class BillingPeriods:
    """A request-local view of immutable cutoffs and their saved prices."""

    def __init__(self, pricing, aliases):
        self.aliases = aliases
        self.periods = {}
        self.prices = {}
        self._ends = defaultdict(list)
        self._keys = defaultdict(list)
        records = pricing.periods() if hasattr(pricing, "periods") else []
        for index, record in enumerate(records):
            name, until = record["model"], record["until"]
            key = f"history:{until!r}:{name}"
            if key in self.periods:
                key += f":{index}"
            names = {name, *record.get("aliases", [])}
            names.update(aliases.get(n, n) for n in tuple(names))
            since = max((self._ends[n][-1] for n in names if self._ends[n]), default=0)
            self.periods[key] = dict(record, period_id=key, since=since, archived_at=until)
            if record["price"] is not None:
                self.prices[key] = record["price"]
            for n in names:
                self._ends[n].append(until)
                self._keys[n].append(key)

    def period(self, name, ts):
        name = self.aliases.get(name, name)
        ends = self._ends.get(name)
        if not ends:
            return None
        index = bisect_left(ends, _time(ts))
        return self._keys[name][index] if index < len(ends) else None

    def has_history(self, name):
        return bool(self._ends.get(self.aliases.get(name, name)))

    def chart_cost(self, pricing, totals, rates, fallback=None):
        """Charge each period separately, then fold it back into its channel/model."""
        current, history = self.split(totals)
        if not history["models"]:
            return pricing.summarize(totals, prices=rates, fallback=fallback)
        models = {**current["models"], **history["models"]}
        money = pricing.summarize({"models": models}, prices=rates, fallback=fallback)
        combined = {}
        for part in money["parts"]:
            key = part["model"]
            name = history["models"].get(key, {}).get("source_model", key)
            row = combined.setdefault(name, {"model": name, "unset": True, "estimated": False})
            for field in ("input", "output", "cached", "cost"):
                row[field] = row.get(field, 0) + part[field]
            row["unset"] &= part["unset"]
            row["estimated"] |= part["estimated"]
            row["has_unpriced"] = row.get("has_unpriced", False) or part["unset"]
        money["parts"] = list(combined.values())
        return money

    def probe_days(self, records, skip=None):
        """Partition individual calls, keeping the observed time for peak rates."""
        days = {}
        for row in records:
            if skip is not None and skip(row):
                continue
            name = str(row.get("model_name") or "").strip() or str(row.get("model") or "")
            ts = _time(row.get("ts"))
            if not ts or not name:
                continue
            plugin = str(row.get("plugin") or "unknown").strip()
            kind = str(row.get("kind") or "llm")
            event = probe_event(row, ts)
            period = self.period(name, event["started_at"])
            day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
            by_plugin = days.setdefault(day, {})
            slot = by_plugin.setdefault(plugin, {}).setdefault(kind, {"models": {}})
            model = period or self.aliases.get(name, name)
            part = slot["models"].setdefault(model, {"usage": []})
            part["usage"].append(event)
            for target in (slot, part):
                for src, dest in (("input", "in"), ("output", "out"), ("cached", "cached")):
                    target[dest] = target.get(dest, 0) + event[src]
                target["calls"] = target.get("calls", 0) + 1
        return days

    def split(self, totals):
        """Unchanged rows are not re-priced or copied unless a split is needed."""
        models = totals.get("models") or {}
        if not any(self.aliases.get(name, name) in self._ends for name in models):
            return totals, _aggregate({})
        current, history = {}, {}
        for name, source in models.items():
            events = source.get("usage")
            if not isinstance(events, list):
                events = [dict(source, timestamp_source="legacy_round")]
            for event in events:
                key = self.period(name, _time(event.get("started_at")) or event.get("ts"))
                destination = history if key else current
                ident = key or name
                if ident not in destination:
                    meta = {k: source[k] for k in ("model_name", "provider_id", "provider_name",
                            "model_id", "identity_source", "provider_auto") if k in source}
                    destination[ident] = dict(meta, model=ident, source_model=name, usage=[])
                destination[ident]["usage"].append(event)
        if not history:
            return totals, _aggregate({})
        result = _aggregate(current)
        for name in current:
            if not self._ends.get(self.aliases.get(name, name)):
                current[name] = models[name]
        return result, _aggregate(history)
