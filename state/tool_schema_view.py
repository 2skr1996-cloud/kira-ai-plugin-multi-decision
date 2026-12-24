"""Read-only view of a host tool schema for the settings page.

This module only derives display data. It never edits a tool or schema, never
reads or writes tool_definitions.json, and never invokes a tool.
"""
from __future__ import annotations

import json

_MAX_DEPTH = 16


def _text(value):
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(value)


def _json_kind(value):
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, str):
        return "string"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    return ""


def _type_name(node, depth=0):
    if not isinstance(node, dict) or depth > _MAX_DEPTH:
        return "未标注" if not isinstance(node, dict) else "…"
    raw = node.get("type")
    if isinstance(raw, str) and raw:
        base = raw
    elif isinstance(raw, list):
        base = " | ".join(str(x) for x in raw if isinstance(x, str) and x) or "未标注"
    else:
        base = ""
        for key in ("oneOf", "anyOf"):
            branches = node.get(key)
            if isinstance(branches, list):
                names = []
                for branch in branches:
                    label = _type_name(branch, depth + 1)
                    if label and label not in names:
                        names.append(label)
                if names:
                    base = " | ".join(names)
                    break
        if not base:
            if isinstance(node.get("properties"), dict) or isinstance(node.get("additionalProperties"), dict):
                base = "object"
            elif isinstance(node.get("items"), (dict, list)) or isinstance(node.get("prefixItems"), list):
                base = "array"
            elif isinstance(node.get("enum"), list) and node["enum"]:
                base = _json_kind(node["enum"][0]) or "枚举"
            elif "const" in node:
                base = _json_kind(node.get("const")) or "常量"
            elif isinstance(node.get("$ref"), str):
                base = "引用定义"
            else:
                base = "未标注"
    if base == "array" and depth <= _MAX_DEPTH:
        items = node.get("items")
        inner = _type_name(items, depth + 1) if isinstance(items, dict) else ""
        if not inner and isinstance(items, list):
            inner = " | ".join(dict.fromkeys(_type_name(x, depth + 1) for x in items if isinstance(x, dict)))
        if inner and inner not in ("未标注", "…"):
            base += "<" + inner + ">"
    return base


def _constraints(node):
    out = []
    if isinstance(node.get("title"), str) and node["title"].strip():
        out.append("名称：" + node["title"].strip())
    if isinstance(node.get("enum"), list) and node["enum"]:
        out.append("可选值：" + "、".join(_text(x) for x in node["enum"]))
    if "const" in node:
        out.append("固定值：" + _text(node["const"]))
    if "default" in node:
        out.append("默认：" + _text(node["default"]))
    for key, label, joiner in (("format", "格式", ""), ("pattern", "格式要求", ""),
                               ("minimum", "最小值", ""), ("maximum", "最大值", ""),
                               ("exclusiveMinimum", "大于", ""), ("exclusiveMaximum", "小于", ""),
                               ("minLength", "最短长度", ""), ("maxLength", "最长长度", ""),
                               ("minItems", "最少项数", ""), ("maxItems", "最多项数", ""),
                               ("multipleOf", "步进倍数", "")):
        value = node.get(key)
        if value is not None and isinstance(value, (str, int, float)) and not isinstance(value, bool):
            out.append(label + "：" + joiner + _text(value))
    if node.get("additionalProperties") is False:
        out.append("不允许多余字段")
    if node.get("deprecated") is True:
        out.append("已弃用")
    return out


def _parameter_fields(parameters):
    fields, seen = [], set()

    def walk_properties(node, prefix, depth, required):
        props = node.get("properties") if isinstance(node, dict) else None
        if not isinstance(props, dict) or depth > _MAX_DEPTH:
            return
        for raw_name, child in props.items():
            if not isinstance(raw_name, str) or not isinstance(child, dict):
                continue
            path = prefix + raw_name
            if path in seen:
                continue
            seen.add(path)
            desc = child.get("description")
            fields.append({"name": raw_name, "path": path, "depth": depth,
                           "type": _type_name(child),
                           "required": raw_name in required,
                           "description": desc if isinstance(desc, str) else _text(desc),
                           "constraints": _constraints(child)})
            walk_node(child, path, depth + 1)

    def walk_node(node, path, depth):
        if not isinstance(node, dict) or depth > _MAX_DEPTH:
            return
        own_required = {x for x in (node.get("required") or ()) if isinstance(x, str)} if isinstance(node.get("required"), list) else set()
        if isinstance(node.get("properties"), dict):
            walk_properties(node, path + ".", depth, own_required)
        items = node.get("items")
        if isinstance(items, dict):
            walk_node(items, path + "[]", depth)
        elif isinstance(items, list):
            for index, item in enumerate(items):
                walk_node(item, path + "[]", depth)
        for key in ("oneOf", "anyOf", "allOf"):
            branches = node.get(key)
            if isinstance(branches, list):
                for branch in branches:
                    walk_node(branch, path, depth)
        extra = node.get("additionalProperties")
        if isinstance(extra, dict) and isinstance(extra.get("properties"), dict):
            walk_properties(extra, path + ".", depth + 1, set())

    if not isinstance(parameters, dict):
        return fields
    root_required = {x for x in (parameters.get("required") or ()) if isinstance(x, str)} if isinstance(parameters.get("required"), list) else set()
    if isinstance(parameters.get("properties"), dict):
        walk_properties(parameters, "", 0, root_required)
    else:
        walk_node(parameters, "参数", 0)
    return fields


def readonly_view(schema, name=""):
    """Return plain display data derived from one original tool schema."""
    if not isinstance(schema, dict):
        return {"name": str(name or ""), "description": "", "fields": []}
    original = schema
    if isinstance(original.get("function"), dict):
        original = original["function"]
    raw_desc = original.get("description")
    parameters = original.get("parameters")
    if not isinstance(parameters, dict):
        parameters = original.get("input_schema") if isinstance(original.get("input_schema"), dict) else {}
    return {"name": str(name or original.get("name") or ""),
            "description": raw_desc if isinstance(raw_desc, str) else _text(raw_desc),
            "fields": _parameter_fields(parameters)}
