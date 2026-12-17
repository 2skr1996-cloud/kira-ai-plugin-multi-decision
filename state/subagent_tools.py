"""Read the native subagent tool policy without registering tools or changing grants."""
from __future__ import annotations

from types import SimpleNamespace

from core.logging_manager import get_logger

logger = get_logger("multi_decision", "orange")


SEARCH_PRESET_NAME = "联网搜索"
_LEGACY_SEARCH_PRESET_NAME = "资料搜索"

def _native_classes(ctx):
    get_plugin = getattr(ctx, "get_plugin_inst", None)
    pm = getattr(ctx, "plugin_mgr", None)
    enabled = getattr(pm, "is_plugin_enabled", None)
    if not callable(get_plugin) or (callable(enabled) and not enabled("subagents")):
        return ()
    if not callable(getattr(get_plugin("subagents"), "inject_tools", None)):
        return ()
    try:
        from core.plugin.builtin_plugins.subagents.tools import (
            FollowupTaskTool, InterruptAgentTool, ListAgentsTool, SendMessageTool, SpawnAgentTool,
        )
    except ImportError:
        return ()
    return SpawnAgentTool, ListAgentsTool, SendMessageTool, FollowupTaskTool, InterruptAgentTool


def _presets(ctx):
    manager = getattr(ctx, "subagent_mgr", None)
    presets = getattr(manager, "presets", None)
    if not (callable(getattr(presets, "has_available_presets", None))
            and callable(getattr(presets, "main_tool_exclusions", None))):
        return None, None
    return manager, presets


def _preset_rows(presets, raw_sid):
    """Project only host-allowed names and public descriptions in store order."""
    list_items = getattr(presets, "list", None)
    allowed = getattr(presets, "is_preset_allowed", None)
    if not callable(list_items) or not callable(allowed):
        return ()
    rows = []
    seen = set()
    try:
        for item in list_items(enabled_only=True):
            if not isinstance(item, dict) or item.get("enabled") is not True:
                continue
            key, name = item.get("id"), item.get("name")
            if (not isinstance(key, str) or not key or not isinstance(name, str) or not name.strip()
                    or key in seen or not allowed(key, raw_sid)):
                continue
            description = item.get("description")
            rows.append({"id": key, "name": name,
                         "description": " ".join(description.split()) if isinstance(description, str) else ""})
            seen.add(key)
    except Exception:
        logger.debug("[multi-decision] 读取子代理清单失败（不借用其它会话的名单）", exc_info=True)
        return ()
    return tuple(rows)


def preset_display_rows(ctx, raw_sid=""):
    """List every enabled preset for the settings page; available says whether this scope allows it."""
    _manager, presets = _presets(ctx)
    list_items = getattr(presets, "list", None) if presets is not None else None
    allowed = getattr(presets, "is_preset_allowed", None)
    if not callable(list_items):
        return ()
    rows, seen = [], set()
    try:
        for item in list_items(enabled_only=True):
            if not isinstance(item, dict) or item.get("enabled") is not True:
                continue
            key, name = item.get("id"), item.get("name")
            if (not isinstance(key, str) or not key or not isinstance(name, str)
                    or not name.strip() or key in seen):
                continue
            ok = True
            if raw_sid and callable(allowed):
                try:
                    ok = bool(allowed(key, raw_sid))
                except Exception:
                    ok = True
            description = item.get("description")
            rows.append({"id": key, "name": name, "available": ok,
                         "description": " ".join(description.split())
                         if isinstance(description, str) else ""})
            seen.add(key)
    except Exception:
        logger.debug("[multi-decision] 读取子代理预设列表失败", exc_info=True)
        return ()
    return tuple(rows)


async def native_tool_policy(ctx, raw_sid, names, *, caller_id=None, classes=None):
    """Describe the host's later request-local tools for one proven scope."""
    manager, presets = _presets(ctx)
    classes = _native_classes(ctx) if classes is None else classes
    if presets is None or not classes:
        return None
    # The host treats None as unscoped: preset-specific allow/deny cannot be inferred.
    can_spawn = bool(presets.has_available_presets(raw_sid))
    if not can_spawn:
        manageable = getattr(manager, "has_manageable_agents", None)
        if not (caller_id and callable(manageable) and await manageable(caller_id)):
            return None
    disabled_tools = getattr(ctx, "get_plugin_inst", lambda _: None)("agent")
    get_disabled = getattr(disabled_tools, "get_disabled_tool_names", None)
    disabled = set(get_disabled()) if callable(get_disabled) else set()
    mcp = getattr(ctx, "mcp_mgr", None)
    get_servers = getattr(mcp, "get_tool_server_map", None)
    allowed = getattr(mcp, "is_server_allowed", None)
    servers = get_servers() if raw_sid and callable(get_servers) and callable(allowed) else {}
    names = tuple(dict.fromkeys(name for name in names if isinstance(name, str) and name
                                and name not in disabled and (not servers.get(name)
                                or allowed(servers[name], raw_sid))))
    excluded = frozenset(presets.main_tool_exclusions(raw_sid, set(names)))
    docs = tuple(SimpleNamespace(name=t.name, description=t.description, parameters=t.parameters)
                 for t in (classes if can_spawn else classes[1:]))
    return {"names": names, "excluded": excluded, "native": docs,
            "presets": _preset_rows(presets, raw_sid) if can_spawn else ()}


async def preview_native_tools(ctx, sid: str, names, normalize):
    """Never guess platform-specific exclusions for ambiguous normalized aliases."""
    classes = _native_classes(ctx)
    if not classes or _presets(ctx)[1] is None:
        return None
    raw_sid = None
    caller_id = None
    sessions = getattr(ctx, "session_mgr", None)
    if sid:
        parts = sid.split(":", 2)
        if len(parts) == 3 and all(parts) and parts[1] in {"gm", "dm"}:
            raw_sid = sid
            get = getattr(sessions, "get_session", None)
            if callable(get):
                caller_id = getattr(await get(raw_sid, include_content=False), "internal_id", None)
        else:
            get_all = getattr(sessions, "get_sessions", None)
            if callable(get_all):
                hits = [s for s in await get_all(include_content=False)
                        if normalize(getattr(s, "sid", "")) == normalize(sid)]
                if len(hits) == 1:
                    raw_sid = hits[0].sid
                    caller_id = getattr(hits[0], "internal_id", None)
    return await native_tool_policy(ctx, raw_sid, names, caller_id=caller_id, classes=classes)


def tool_choice_rows(choices, policy):
    """Show lock state separately from the user's stored ordinary tool selection."""
    if not policy:
        return choices
    native = {t.name: t for t in policy["native"]}
    rows = []
    for row in choices:
        if row.get("name") in native:
            continue
        if row.get("name") in policy["excluded"]:
            row = dict(row, subagent_excluded=True)
        rows.append(row)
    rows.extend({"name": t.name, "description": t.description, "subagent_native": True}
                for t in native.values())
    return rows


def use_search_preset_title(call_ctx):
    """Let the actual scoped native search preset choose its own run title."""
    args = getattr(call_ctx, "arguments", None)
    tool = getattr(call_ctx, "tool", None)
    if not isinstance(args, dict) or "name" not in args or getattr(tool, "name", "") != "spawn_agent":
        return False
    requested = args.get("preset_name")
    if not isinstance(requested, str) or requested.strip() not in (SEARCH_PRESET_NAME, _LEGACY_SEARCH_PRESET_NAME):
        return False
    name = requested.strip()
    ctx = getattr(tool, "ctx", None)
    source = getattr(tool, "source", None)
    raw_sid = getattr(source, "sid", None)
    classes = _native_classes(ctx)
    _, presets = _presets(ctx)
    if not (raw_sid and classes and isinstance(tool, classes[0]) and presets is not None):
        return False
    choose = getattr(presets, "get_enabled_by_name", None)
    if not callable(choose):
        return False
    try:
        _, preset = choose(name, session_id=raw_sid)
    except (KeyError, ValueError, PermissionError):
        return False
    if getattr(preset, "name", None) != name:
        return False
    args.pop("name")  # The native tool defaults to its preset name when omitted.
    return True


async def subagent_return_name(ctx, owner) -> str:
    """Preset display name of the completed child, never its freely chosen run title."""
    if (not isinstance(owner, tuple) or len(owner) != 3
            or not all(isinstance(x, str) and x for x in owner[:2])
            or type(owner[2]) is not int or owner[2] < 1):
        return ""
    resolve = getattr(getattr(ctx, "session_mgr", None), "resolve_session", None)
    store = getattr(getattr(ctx, "subagent_mgr", None), "presets", None)
    get = getattr(store, "get", None)
    if not callable(resolve) or not callable(get):
        return ""
    parent_id, child_id, _ = owner
    try:
        child = await resolve(child_id, include_content=False)
        if (getattr(child, "kind", None) != "subagent" or getattr(child, "internal_id", None) != child_id
                or getattr(child, "parent_id", None) != parent_id):
            return ""
        data = getattr(child, "data", None)
        state = data.get("subagent") if isinstance(data, dict) else None
        preset_id = state.get("preset_id") if isinstance(state, dict) else None
        if not (isinstance(preset_id, str) and preset_id):
            return ""
        name = getattr(get(preset_id), "name", None)
        return name.strip() if isinstance(name, str) and name.strip() else ""
    except Exception:
        logger.debug("[multi-decision] Could not read the completed child preset", exc_info=True)
        return ""


async def is_web_search_return(ctx, owner) -> bool:
    """Read the trusted child's preset, never its freely chosen run title."""
    return (await subagent_return_name(ctx, owner)) == SEARCH_PRESET_NAME
