"""Request-local tool discovery. Preview definitions never grant execution access."""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
import inspect
import re
import sys
import time
from types import SimpleNamespace

from core.logging_manager import get_logger
from .sids import normalize_sid

logger = get_logger("multi_decision", "orange")

_SESSION_TYPES = ("SessionViewTool", "SearchMessagesTool", "ReadMessagesTool")
_SESSION_TOOL_NAMES = frozenset(("session_list", "session_send", "session_view", "search_messages", "read_messages"))
_CONTROL_TYPES = ("SpawnAgentTool", "ListAgentsTool", "SendMessageTool", "FollowupTaskTool", "InterruptAgentTool")
_MANAGED_REPLY_NAMES = frozenset(("generate_image", "generate_selfie", "session_view", "search_messages", "read_messages"))


def tool_map(tool_set):
    return {t.name: t for t in (getattr(tool_set, "tools", ()) or ()) if getattr(t, "name", "")}


def merge_reply_pool(candidates, actual, allow, host_held, locked):
    """Reply tool pool: the final tools plus preset-unlocked tools from the early snapshot.

    Only names the host removed because of a preset that is no longer checked come back;
    a name that is still locked stays out even if it was selected before.
    """
    restore = set(host_held or ()) - set(locked or ())
    pool = {n: t for n, t in (candidates or {}).items()
            if n in allow and n in restore}
    pool.update(actual or {})
    return pool


def main_reply_tools(request, actual, allow):
    """Use a new ToolSet so native subagents keep their original parent tools."""
    from core.agent.tool import ToolSet

    final = {name: tool for name, tool in actual.items() if name in allow}
    request.tool_set = ToolSet(list(final.values()))
    request.tools = request.tool_set.to_list()
    return final


class _GuardedSpawn:
    """Request-local spawn_agent wrapper: only presets checked in this scope may dispatch."""

    def __init__(self, tool, allow):
        self._tool = tool
        self._allow = frozenset(str(x) for x in (allow or ()) if str(x).strip())

    def __getattr__(self, name):
        return getattr(self._tool, name)

    async def execute(self, *args, **kwargs):
        preset = ""
        if isinstance(kwargs, dict):
            preset = str(kwargs.get("preset_name") or "").strip()
        if not preset and args and isinstance(args[0], dict):
            preset = str(args[0].get("preset_name") or "").strip()
        if preset not in self._allow:
            logger.info("[multi-decision] 拦下未勾选的子代理派发：%s", preset or "（未写预设名）")
            return ("未派出：子代理「%s」不在本会话勾选的名单里。"
                    "请只用勾选过的预设，或让用户先在提示词页勾选。" % (preset or "未写预设名"))
        result = self._tool.execute(*args, **kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result


def guard_spawn_tool(request, name="spawn_agent", allow=()):
    """Replace the native spawn tool in this request with a checked-name guard."""
    from core.agent.tool import ToolSet

    tool_set = getattr(request, "tool_set", None)
    tools = list(getattr(tool_set, "tools", None) or ())
    if not tools:
        return False
    out, changed = [], False
    for tool in tools:
        if getattr(tool, "name", "") == name and not isinstance(tool, _GuardedSpawn):
            out.append(_GuardedSpawn(tool, allow))
            changed = True
        else:
            out.append(tool)
    if not changed:
        return False
    request.tool_set = ToolSet(out)
    request.tools = request.tool_set.to_list()
    return True


def raw_scope(sid):
    sid = str(sid or "").strip()
    a = sid.split(":", 2)
    return sid if len(a) == 3 and a[0] and a[1] in ("dm", "gm") and a[2] else ""


async def resolve_scope(ctx, sid):
    raw = raw_scope(sid)
    if raw or not sid:
        return raw
    get = getattr(getattr(ctx, "session_mgr", None), "get_sessions", None)
    if not callable(get):
        return ""
    candidates = {raw_scope(getattr(v, "sid", "")) for v in await get(include_content=False)
                  if normalize_sid(getattr(v, "sid", "")) == normalize_sid(sid)}
    candidates.discard("")
    return next(iter(candidates)) if len(candidates) == 1 else ""


def _instance(ctx, plugin_id):
    get = getattr(ctx, "get_plugin_inst", None)
    return get(plugin_id) if callable(get) else None


def session_plugin_disabled(ctx):
    """Only an explicit enabled=False disables the plugin; unknown state is not a veto."""
    mgr = getattr(ctx, "plugin_mgr", None)
    enabled = getattr(mgr, "is_plugin_enabled", None)
    if not callable(enabled):
        return False
    try:
        return enabled("kira_session_plugin") is False
    except Exception:
        return False


def session_plugin(ctx):
    """Resolve the session-tools plugin only while it is not explicitly disabled."""
    if session_plugin_disabled(ctx):
        return None
    return _instance(ctx, "kira_session_plugin")


def _classes(plugin, names):
    module = sys.modules.get(type(plugin).__module__) if plugin is not None else None
    return tuple(t for name in names if (t := getattr(module, name, None)) is not None)


def control_names(ctx):
    return frozenset(t.name for t in _classes(_instance(ctx, "subagents"), _CONTROL_TYPES)
                     if getattr(t, "name", ""))


def excludes(ctx, raw_sid, names, excluded_ids=None):
    presets = getattr(getattr(ctx, "subagent_mgr", None), "presets", None)
    method = getattr(presets, "main_tool_exclusions", None)
    if excluded_ids is not None:
        return effective_excludes(presets, raw_sid, names, excluded_ids)
    return frozenset(method(raw_sid or None, set(names))) if callable(method) and names else frozenset()


def effective_excludes(presets, raw_sid, names, excluded_ids):
    """Lock only from presets this session still checks; unchecked presets lock nothing.

    The host's main_tool_exclusions() counts every enabled preset. The prompt page's
    subagent checklist decides which presets still count, so a preset the user
    unchecked keeps its tools with the main model instead of locking them forever.
    """
    pool = set(names or ())
    if not pool or presets is None:
        return frozenset()
    listing = getattr(presets, "list", None)
    allowed = getattr(presets, "is_preset_allowed", None)
    fallback = getattr(presets, "main_tool_exclusions", None)
    if not callable(listing):
        return frozenset(fallback(raw_sid or None, pool)) if callable(fallback) else frozenset()
    skip = {str(x) for x in (excluded_ids or ()) if isinstance(x, str) and x}
    try:
        items = listing(enabled_only=True)
    except Exception:
        return frozenset(fallback(raw_sid or None, pool)) if callable(fallback) else frozenset()
    held = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        key = item.get("id")
        if not isinstance(key, str) or not key or key in skip:
            continue
        if raw_sid and callable(allowed):
            try:
                if not allowed(key, raw_sid):
                    continue
            except Exception:
                pass
        if not item.get("exclude_tools_from_main"):
            continue
        mode = str(item.get("tool_mode") or "inherit")
        tools = {str(x) for x in (item.get("tools") or ())}
        if mode == "inherit":
            return frozenset(pool)
        if mode == "custom":
            held |= pool & tools
        else:
            held |= pool - tools
    return frozenset(held)


def disabled_names(ctx, raw_sid, names):
    agent = _instance(ctx, "agent")
    method = getattr(agent, "get_disabled_tool_names", None)
    disabled = set(method()) if callable(method) else set()
    mcp = getattr(ctx, "mcp_mgr", None)
    server_map = getattr(mcp, "get_tool_server_map", None)
    server_allowed = getattr(mcp, "is_server_allowed", None)
    if raw_sid and callable(server_map) and callable(server_allowed):
        mapping = server_map()
        disabled.update(name for name in names if mapping.get(name) and not server_allowed(mapping[name], raw_sid))
    return frozenset(disabled)


def supported_elements(ctx, raw_sid):
    """Use the adapter behind this exact session, never the first configured adapter."""
    if not raw_sid:
        return None
    get_adapter = getattr(getattr(ctx, "adapter_mgr", None), "get_adapter", None)
    if not callable(get_adapter):
        return None
    adapter = get_adapter(raw_sid.split(":", 2)[0])
    if adapter is None:
        return None
    try:
        from core.adapter.capabilities import IMCapability
        capability = adapter.get_capability(IMCapability)
    except (ImportError, AttributeError, ValueError):
        return None
    elements = getattr(capability, "_supported_elements", None)
    return frozenset(elements) if isinstance(elements, (tuple, list, set, frozenset)) else None


def native_format_references(ctx, raw):
    """Read host descriptions for display only, never as adapter capabilities or request tags."""
    plugin = _instance(ctx, "kira-ai")
    host = sys.modules.get(type(plugin).__module__) if plugin is not None else None
    # Kira imports its static tag classes and the two pure descriptor factories into main.
    tags = [getattr(host, name, None) for name in (
        "ImgTag", "SelfieTag", "RecordTag", "PokeTag", "ForwardTag")]
    for name, kwargs in (("build_emoji_tag", {"emoji_json": {}}), ("build_file_tag", {"sid": raw})):
        build = getattr(host, name, None)
        if callable(build):
            try:
                tags.append(build(**kwargs))
            except Exception:
                logger.debug("Cannot read %s description for display", name, exc_info=True)
    try:
        from core.plugin.builtin_plugins.sticker.main import build_sticker_tag
        tags.append(build_sticker_tag(sticker_dict={}))
    except Exception:
        logger.debug("Cannot read the native sticker description for display", exc_info=True)
    return {tag.name: tag.description for tag in tags if getattr(tag, "name", "")
            and isinstance(getattr(tag, "description", None), str) and tag.description.strip()}


def _register_preview_sticker_tag(ctx, elements, tags):
    """Mirror the default-sticker plugin's per-request tag for the preview.

    The sticker tag is dynamic (it carries the current sticker list), so the
    default-sticker plugin registers it from its own llm_request hook instead
    of the global registry. The preview deliberately does not run the event
    bus, so add that same tag here when the hook would have run for a real
    request.
    """
    if "sticker" not in elements:
        return
    plugin_mgr = getattr(ctx, "plugin_mgr", None)
    enabled = getattr(plugin_mgr, "is_plugin_enabled", None)
    if not callable(enabled) or not enabled("default-sticker"):
        return
    sticker_mgr = getattr(ctx, "sticker_mgr", None)
    sticker_dict = getattr(sticker_mgr, "sticker_dict", None)
    if not isinstance(sticker_dict, dict):
        return
    from core.plugin.builtin_plugins.sticker.main import build_sticker_tag

    tags.register(build_sticker_tag(sticker_dict=sticker_dict))


def sticker_plus_plugin(ctx):
    """Resolve the enabled plugin, not a descriptor cached before it was disabled."""
    plugin_id = "kira-ai-plugin-sticker-plus"
    enabled = getattr(getattr(ctx, "plugin_mgr", None), "is_plugin_enabled", None)
    return _instance(ctx, plugin_id) if callable(enabled) and enabled(plugin_id) else None


def _register_preview_sticker_plus_tag(ctx, event, tags):
    """Mirror the request-local descriptor only. Never dispatch hooks or handle a tag."""
    if "sticker" not in event.supported_elements or any(t.name == "sticker_plus" for t in tags.get_all()):
        return
    build = getattr(sticker_plus_plugin(ctx), "_build_sticker_plus_tag", None)
    if callable(build):
        # The plugin binds a batch to its handler; the description needs no conversation data.
        tag = build(SimpleNamespace(sid=event.sid, supported_elements=event.supported_elements,
                                    messages=(), event_id=""))
        if getattr(tag, "name", None) == "sticker_plus" and getattr(tag, "description", ""):
            tags.register(tag)
            return tag


async def builtin_preview(ctx, raw, *, observed=()):
    """Project the same built-in rules onto fresh objects without running the event bus."""
    elements = supported_elements(ctx, raw)
    build = getattr(_instance(ctx, "kira-ai"), "inject_builtin_tags", None)
    if elements is None or not callable(build):
        return elements, None, {}
    try:
        from core.agent.tool import ToolSet
        from core.tag import tag_registry
        from core.tag.tag_registry import TagSet

        event = SimpleNamespace(sid=raw, supported_elements=elements,
                                adapter=SimpleNamespace(name=raw.split(":", 2)[0]))
        request = SimpleNamespace(tool_set=ToolSet())
        tags = TagSet()
        await build(event, request, tags)
        registered = (*tag_registry.get_all(), *tag_registry.get_all_root())
        try:
            _register_preview_sticker_tag(ctx, elements, tags)
        except Exception:
            logger.debug("Unable to project the sticker tag into the prompt preview", exc_info=True)
        tags.register(*registered)
        plus = None
        try:
            plus = _register_preview_sticker_plus_tag(ctx, event, tags)
        except Exception:
            logger.debug("Unable to project the Sticker Plus tag into the prompt preview", exc_info=True)

        from .format_plugins import tag_values
        values = tag_values(ctx, tags, registered, observed, plus=plus)
        available = elements | {t.name for t in tags.get_all() + tags.get_all_root()}
        docs = {}
        for n, t in tool_map(request.tool_set).items():
            pid, pname = _owner_meta(t, ctx, name=n)
            # R54（G6）：内置生成工具来自 kira-ai 插件；解析不到真实对象时按已知来源兜底。
            if not pid and n in ("generate_image", "generate_selfie"):
                pid, pname = "kira-ai", "Kira 内置"
            if pid == "kira-ai":
                pname = "Kira 内置"
            docs[n] = _doc(t, pid, pname)
        return frozenset(available), values, docs
    except Exception:
        logger.debug("Unable to project the selected adapter's native format", exc_info=True)
        return elements, None, {}


def _owner_meta(item, ctx=None, *, name="", plugin=None):
    """Shared authoritative ownership resolver (lives in decision_phase, no new module)."""
    try:
        from .decision_phase import resolve_tool_plugin_meta
        return resolve_tool_plugin_meta(item, ctx, plugin=plugin, name=name)
    except Exception:
        logger.debug("[multi-decision] 解析工具归属失败", exc_info=True)
        if isinstance(item, dict):
            return (str(item.get("plugin_id") or "").strip(),
                    str(item.get("plugin_name") or "").strip())
        return (str(getattr(item, "plugin_id", "") or "").strip(),
                str(getattr(item, "plugin_name", "") or "").strip())


def _doc(t, plugin_id="", plugin_name=""):
    pid = str(plugin_id or getattr(t, "plugin_id", "") or "").strip()
    pname = str(plugin_name or getattr(t, "plugin_name", "") or "").strip()
    return SimpleNamespace(name=t.name, description=str(getattr(t, "description", "") or ""),
                           parameters=deepcopy(getattr(t, "parameters", {}) or {}),
                           plugin_id=pid, plugin_name=pname)




async def reply_choices(layouts, sid, choices, builtin_tools=None, kind="reply"):
    plugin = layouts.plugin
    ctx = getattr(plugin, "ctx", None)
    raw = await resolve_scope(ctx, sid)
    phase = plugin.decision_phase
    actual = {t.name: t for t in phase.pick_tools([r["name"] for r in choices])}
    seen = await layout_inventory(layouts).definitions(ctx, raw)
    seen.update(builtin_tools or {})
    actual.update(seen)
    rows = {r["name"]: dict(r) for r in choices}
    for name, t in seen.items():
        # R54（G7）：合并而不是整行覆盖——保留原行的 plugin_id / plugin_name 与其它标记。
        row = dict(rows.get(name) or {})
        row["name"] = name
        desc = getattr(t, "description", row.get("description", ""))
        row["description"] = str(desc or "")[:200]
        pid = str(getattr(t, "plugin_id", "") or row.get("plugin_id", "") or "").strip()
        pname = str(getattr(t, "plugin_name", "") or row.get("plugin_name", "") or "").strip()
        if not pid or not pname:
            rpid, rpname = _owner_meta(t, ctx, name=name, plugin=plugin)
            pid = pid or rpid
            pname = pname or rpname
        if pid == "kira-ai":
            pname = pname or "Kira 内置"
        if pid:
            row["plugin_id"] = pid
        if pname:
            row["plugin_name"] = pname
        rows[name] = row
    host_blocked = excludes(ctx, raw, rows)
    try:
        excluded_ids = layouts.subagent_excluded_ids(kind, sid)
    except Exception:
        excluded_ids = ()
    blocked = excludes(ctx, raw, rows, excluded_ids=excluded_ids)
    disabled = disabled_names(ctx, raw, rows)
    for name in sorted(blocked):
        rows[name]["subagent_excluded"] = True
    return [rows[n] for n in sorted(rows) if n not in disabled], actual, raw, blocked, host_blocked


async def decision_tools(phase, names, sid, raw_sid=""):
    """Decision picks from the same per-session pool the reply page lists."""
    # Legacy ordinary selections can include these names; controls are mounted separately.
    from .prompt_layout import NATIVE_TOOL_NAMES
    want = [name for x in (names or ()) if (name := str(x).strip()) and name not in NATIVE_TOOL_NAMES]
    if not want:
        return []
    ctx = getattr(phase.plugin, "ctx", None)
    try:
        pool = {t.name: t for t in phase.pick_tools(want)}
    except Exception:
        pool = {}
    build = getattr(getattr(ctx, "tool_mgr", None), "build_tool_set", None)
    if callable(build):
        try:
            pool.update(tool_map(build()))
        except Exception:
            logger.debug("[multi-decision] 读框架工具表失败，改用观察到的工具", exc_info=True)
    raw = raw_scope(raw_sid) or await resolve_scope(ctx, sid)
    try:
        # Observed descriptions must not replace a live tool with the same name.
        observed = await layout_inventory(getattr(phase.plugin, "prompt_layouts", None)).definitions(ctx, raw)
        for name, description in observed.items():
            pool.setdefault(name, description)
    except Exception:
        logger.debug("[multi-decision] 读会话观察工具失败", exc_info=True)
    tools = [pool[n] for n in dict.fromkeys(want) if n in pool]
    if not tools:
        return tools
    candidates = {t.name for t in tools}
    layouts = getattr(getattr(phase, "plugin", None), "prompt_layouts", None)
    try:
        excluded_ids = layouts.subagent_excluded_ids("decision", sid) if layouts is not None else ()
    except Exception:
        excluded_ids = ()
    withheld = excludes(ctx, raw, candidates, excluded_ids=excluded_ids) | disabled_names(ctx, raw, candidates)
    return [t for t in tools if t.name not in withheld]


async def decision_native_tools(phase, tools=(), *, sid="", raw_sid="", event=None, allow_docs=False):
    """Ask the host's subagent plugin to inject its native controls, then keep spawn/list.

    The host only injects these tools into a request that carries the round's event, so
    the decision request must build them from the same event that triggered the round.
    """
    import asyncio
    ctx = getattr(phase.plugin, "ctx", None)
    raw = raw_scope(raw_sid)
    if not raw:
        raw = await resolve_scope(ctx, sid)
    want = ("spawn_agent", "list_agents", "send_message", "followup_task", "interrupt_agent")
    pool = {}
    if event is not None:
        try:
            from core.agent.tool import ToolSet
            from core.provider import LLMRequest
            ts = ToolSet()
            for t in tools or ():
                ts.add(t)
            req = LLMRequest(messages=[], tool_set=ts)
            inject = getattr(_instance(ctx, "subagents"), "inject_tools", None)
            if callable(inject):
                got = inject(event, req)
                if asyncio.iscoroutine(got):
                    await got
                pool.update({n: t for n, t in tool_map(getattr(req, "tool_set", None)).items()
                             if n in want})
        except Exception:
            logger.debug("[multi-decision] 决策链注入原生派发工具失败", exc_info=True)
            pool = {}
    if not pool and not allow_docs:
        return []
    if allow_docs:
        for cls in _classes(_instance(ctx, "subagents"), _CONTROL_TYPES):
            n = str(getattr(cls, "name", "") or "")
            if n in want and n not in pool:
                pool[n] = _doc(cls)
    out = []
    for n in want:
        t = pool.get(n)
        if t is None or n in disabled_names(ctx, raw, {n}):
            continue
        out.append(t)
    return out


async def preview_controls(ctx, raw):
    presets = getattr(getattr(ctx, "subagent_mgr", None), "presets", None)
    available = getattr(presets, "has_available_presets", None)
    if not raw or not callable(available) or not available(raw):
        return ()
    return tuple(_doc(t) for t in _classes(_instance(ctx, "subagents"), _CONTROL_TYPES))


def managed_control(ctx, tool):
    return any(isinstance(tool, cls) for cls in _classes(_instance(ctx, "subagents"), _CONTROL_TYPES))

def session_tool_advice(ctx, final):
    """兜底：没有重建前原段时，按宿主原版接回五段会话工具说明。"""
    plugin = session_plugin(ctx)
    mod = sys.modules.get(type(plugin).__module__) if plugin is not None else None
    # 用户 m46881：按宿主原版保留追加，search/read 不再去重删掉。
    final = final or ()
    entries = (("session_list", "SESSION_LIST_PROMPT"),
               ("session_send", "SESSION_SEND_PROMPT"),
               ("session_view", "SESSION_VIEW_PROMPT"),
               ("search_messages", "MESSAGE_SEARCH_PROMPT"),
               ("read_messages", "MESSAGE_READ_PROMPT"))
    return "\n\n".join(text for name, attr in entries if name in final
                        and (text := str(getattr(mod, attr, "") or "").strip()))


def without_tool_references(text, names):
    """Keep valid tool entries while dropping automatic advice naming an absent tool."""
    blocked = sorted({str(n) for n in names if n})
    if not blocked:
        return text
    pattern = re.compile(r"(?<![\w.-])(?:" + "|".join(map(re.escape, blocked)) + r")(?![\w.-])")
    out = []
    for line in str(text or "").splitlines():
        if not pattern.search(line):
            out.append(line)
            continue
        prefix, sep, desc = line.partition("：")
        if line.startswith("- ") and sep and not pattern.search(prefix):
            clauses = re.split(r"(?<=[。！？.!?])\s*", desc)
            kept = " ".join(c for c in clauses if c and not pattern.search(c))
            out.append(prefix + (sep + kept if kept else ""))
    return "\n".join(out).strip()

class ReplyToolInventory:
    """Recent unregistered definitions, scoped by full session ID and not executable."""

    def __init__(self, layouts=None):
        self._layouts = layouts
        self._seen = OrderedDict()

    def _context(self):
        plugin = getattr(getattr(self, "_layouts", None), "plugin", None)
        return getattr(plugin, "ctx", None), plugin

    def note(self, raw_sid, actual, ctx=None):
        if not raw_scope(raw_sid):
            return
        ctx_owned, plugin = self._context()
        ctx = ctx if ctx is not None else ctx_owned
        docs = {}
        for n, t in actual.items():
            # R54（G6）：降级成 _doc 之前先固化权威归属，后面合并目录时不再丢来源。
            pid, pname = _owner_meta(t, ctx, name=n, plugin=plugin)
            if not pid and n in ("generate_image", "generate_selfie"):
                pid, pname = "kira-ai", "Kira 内置"
            docs[n] = _doc(t, pid, pname)
        self._seen[raw_sid] = (time.monotonic(), docs)
        self._seen.move_to_end(raw_sid)
        while len(self._seen) > 64:
            self._seen.popitem(last=False)

    async def definitions(self, ctx, raw_sid):
        ts, observed = self._seen.get(raw_sid, (0, {}))
        native = control_names(ctx)
        session_disabled = session_plugin_disabled(ctx)
        session = None if session_disabled else _instance(ctx, "kira_session_plugin")
        recent = time.monotonic() - ts <= 600
        out = {n: t for n, t in observed.items() if n not in native and n not in _MANAGED_REPLY_NAMES
               and recent
               and (not session_disabled or n not in _SESSION_TOOL_NAMES)}
        plugin = getattr(getattr(self, "_layouts", None), "plugin", None)
        for name, t in list(out.items()):
            if (not str(getattr(t, "plugin_id", "") or "").strip()
                    or not str(getattr(t, "plugin_name", "") or "").strip()):
                pid, pname = _owner_meta(t, ctx, name=name, plugin=plugin)
                if pid:
                    out[name] = _doc(t, pid, pname)
        session_name = ""
        if session is not None:
            try:
                from .decision_phase import plugin_display_name
                session_name = plugin_display_name("kira_session_plugin", ctx, plugin=plugin)
            except Exception:
                session_name = ""
            if not session_name or session_name == "kira_session_plugin":
                session_name = "会话工具"
        enabled = getattr(session, "_tool_enabled", None)
        for t in _classes(session, _SESSION_TYPES):
            if callable(enabled) and enabled(t.name):
                # R54（G6）：这三个托管会话工具也要带真实来源，不能退化回未归属。
                out[t.name] = _doc(t, "kira_session_plugin", session_name or "会话工具")
        return out


def layout_inventory(layouts):
    found = getattr(layouts, "_reply_tool_inventory", None)
    if found is None:
        found = layouts._reply_tool_inventory = ReplyToolInventory(layouts)
    else:
        found._layouts = layouts
    return found
