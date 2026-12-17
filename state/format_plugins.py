"""Split only proven TagSet registrations, never XML found in arbitrary prompt text."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
from types import FunctionType, MethodType


ROOT_TAG_HEAD = "此外，你可以在<msg>标签外使用以下控制标签（与<msg>同级）：\n"
PLUS_ID = "kira-ai-plugin-sticker-plus"
PLUGIN_SUFFIX = re.compile(r"plugin:(?:msg|root):[0-9a-f]{24}")


@dataclass(frozen=True)
class PluginFormat:
    tag: str
    parent: str
    plugin_id: str
    source: str
    body: str
    dynamic: bool
    instance_id: int
    projected_plus: bool = False

    @property
    def key(self):
        if self.plugin_id == PLUS_ID and self.tag == "sticker_plus" and self.parent == "msg":
            return "format:sticker_plus"
        # A replacement provider must not inherit the old provider's switch.
        owner = self.plugin_id or "?" + self.body
        token = hashlib.sha256((owner + "\0" + self.tag).encode()).hexdigest()[:24]
        return f"format:plugin:{self.parent}:{token}"

    @property
    def label(self):
        return "表情包增强" if self.key == "format:sticker_plus" else self.tag

    @property
    def card_label(self):
        return ("输出格式 · " + self.label)[:120]

    def public(self):
        return {"key": self.key, "tag": self.tag, "parent": self.parent,
                "label": self.label,
                "source": self.source, "plugin_id": self.plugin_id}


class TagValues(dict):
    """Keep the full host placeholders for custom templates, separate from native cards."""
    def __init__(self, full, native, formats):
        super().__init__(full)
        self.native = native
        self.formats = tuple(formats)


def _call(obj, name, *args):
    method = getattr(obj, name, None)
    if callable(method):
        try:
            return method(*args)
        except (AttributeError, KeyError, TypeError, ValueError, RuntimeError):
            # Older managers may not expose metadata throughout reload.
            return None
    return None


def _instance(ctx, owner):
    mgr = getattr(ctx, "plugin_mgr", None)
    instances = getattr(mgr, "plugin_instances", None)
    if isinstance(instances, dict):
        return instances.get(owner)
    return _call(ctx, "get_plugin_inst", owner) or _call(mgr, "get_plugin_inst", owner)


def disabled_format_providers(ctx):
    """Only an explicit host veto overrides the saved card; older hosts may lack this API."""
    mgr = getattr(ctx, "plugin_mgr", None)
    if (_call(mgr, "is_plugin_enabled", "default-sticker") is False or
            getattr(_call(mgr, "get_plugin_info", "default-sticker"), "status", None) in ("disabled", "error")):
        return {"format:sticker": "默认表情包插件已停用"}
    return {}


def _active(ctx, owner, instance_id=0):
    mgr = getattr(ctx, "plugin_mgr", None)
    if _call(mgr, "is_plugin_enabled", owner) is False:
        return False
    info = _call(mgr, "get_plugin_info", owner)
    if getattr(info, "status", None) in ("disabled", "error"):
        return False
    if instance_id or isinstance(getattr(mgr, "plugin_instances", None), dict):
        instance = _instance(ctx, owner)
        return instance is not None and (not instance_id or id(instance) == instance_id)
    return True


def _callback_owner(manager, tag):
    # The 3.2 wrapper closes over a bound callback. Inspect identity only; never
    # call a plugin hook, handler, or the stack-based get_obj_plugin_id fallback.
    handler = getattr(tag, "handle", None)
    targets = [type(tag), handler]
    captured_ids = set()
    fn = getattr(handler, "__func__", handler)
    if isinstance(fn, FunctionType):
        for cell in fn.__closure__ or ():
            try:
                captured = cell.cell_contents
            except ValueError:
                continue
            captured_ids.add(id(captured))
            if isinstance(captured, (FunctionType, MethodType)):
                targets.append(captured)
    instances = getattr(manager, "plugin_instances", {})
    if isinstance(instances, dict):
        bound = {id(t.__self__) for t in targets if isinstance(t, MethodType)}
        ids = {pid for pid, obj in instances.items() if obj is not None and id(obj) in bound | captured_ids}
        if ids:
            return next(iter(ids)) if len(ids) == 1 else ""
    modules = {getattr(t, "__module__", "") for t in targets if t is not None}
    owners = {_call(manager, "get_plugin_id_for_module", mod) for mod in modules if mod}
    owners.discard(None)
    owners.discard("")
    return next(iter(owners)) if len(owners) == 1 else ""


def _registered_owner(manager, tag, parent):
    components = _call(manager, "get_plugin_components") or {}
    # 3.5 tracks the installed object; ignore stale same-name declarations.
    bound = [pid for pid, comp in components.items()
             if getattr(comp, "_tag_bindings", {}).get(tag.name) is tag]
    if bound:
        return bound[0] if len(bound) == 1 else ""
    owner = _callback_owner(manager, tag)
    if owner:
        return owner
    # Older registries may expose only component metadata. Never match by name alone.
    candidates = set()
    for pid, comp in components.items():
        if hasattr(comp, "_tag_bindings"):
            continue
        for meta in getattr(comp, "tags", ()):
            if (meta.get("name") == tag.name and meta.get("description") == tag.description
                    and ("root" if meta.get("parent", "msg") is None else "msg") == parent):
                candidates.add(pid)
    return next(iter(candidates)) if len(candidates) == 1 else ""


def _describe(ctx, tag, parent, static, plus):
    mgr = getattr(ctx, "plugin_mgr", None)
    owner = _registered_owner(mgr, tag, parent) if static else _callback_owner(mgr, tag)
    if not owner and not static and tag.name == "sticker_plus" and parent == "msg":
        # Legacy adapters without either ownership API used a dedicated builder.
        legacy = not any(callable(getattr(mgr, method, None)) for method in
                         ("get_plugin_id_for_module", "get_plugin_components"))
        if tag is plus or (legacy and _instance(ctx, PLUS_ID) is not None):
            owner = PLUS_ID
    if not owner and not static:
        return None  # An unknown adapter type is not proof of a plugin.
    info = _call(mgr, "get_plugin_info", owner) if owner else None
    if (owner in ("kira-ai", "default-sticker") or getattr(info, "builtin", False)
            or (owner and _call(mgr, "is_builtin_plugin", owner))):
        return None
    source = getattr(info, "display_name", None)
    if not source and owner:
        manifest = _call(mgr, "get_plugin_manifest", owner) or {}
        source = manifest.get("display_name") if isinstance(manifest, dict) else ""
    if not isinstance(source, str) or not source.strip():
        source = "Sticker Plus" if owner == PLUS_ID else owner
    instance = _instance(ctx, owner) if owner else None
    return PluginFormat(tag.name, parent, owner, source, tag.description, not static,
                        id(instance) if instance is not None else 0, projected_plus=tag is plus)


def decision_sticker_ready(ctx, instance_id):
    """A descriptor alone cannot authorize a send after a disable or reload."""
    from .request_tool_catalog import sticker_plus_plugin

    try:
        provider = sticker_plus_plugin(ctx)
        return (provider is not None and id(provider) == instance_id
                and _active(ctx, PLUS_ID, instance_id)
                and callable(getattr(provider, "_build_sticker_plus_tag", None))
                and not getattr(provider, "_closing", False)
                and getattr(provider, "_manager", None) is not None)
    except Exception:
        return False


def _values(groups):
    root = "\n".join(groups["root"])
    return {"message_types": "\n".join(groups["msg"]),
            "root_tags": ROOT_TAG_HEAD + root if root.strip() else ""}


def tag_values(ctx, tags, registered=(), observed=(), *, plus=None):
    """Use effective, post-merge objects. Older/nonstandard renderers stay intact."""
    mt, rt = tags.to_prompt(), tags.to_root_prompt()
    if not isinstance(mt, str) or not isinstance(rt, str):
        return None
    plain = {"message_types": mt, "root_tags": ROOT_TAG_HEAD + rt if rt.strip() else ""}
    if not hasattr(tags, "get_all") or not hasattr(tags, "get_all_root"):
        return plain
    groups = {"msg": tags.get_all(), "root": tags.get_all_root()}
    if any("\n".join(t.description for t in group) != text
           for group, text in zip(groups.values(), (mt, rt))):
        return plain
    installed = {id(t) for t in registered}
    full, native, formats = {"msg": [], "root": []}, {"msg": [], "root": []}, []
    for parent, group in groups.items():
        names = {t.name for t in group}
        # A request-local descriptor is replayed only as inert text. A newly
        # registered global tag takes precedence exactly as in AssembleStage.
        extra = [f for f in observed if f.parent == parent and f.tag not in names
                 and f.instance_id and _active(ctx, f.plugin_id, f.instance_id)]
        for tag in group:
            static = id(tag) in installed
            if static and extra:
                full[parent].extend(f.body for f in extra)
                formats.extend(extra)
                extra = []
            item = _describe(ctx, tag, parent, static, plus) if tag.description.strip() else None
            if item is None:
                native[parent].append(tag.description)
            elif item.plugin_id and not _active(ctx, item.plugin_id):
                continue
            else:
                formats.append(item)
            full[parent].append(tag.description)
        full[parent].extend(f.body for f in extra)
        formats.extend(extra)
    return TagValues(_values(full), _values(native), formats)
