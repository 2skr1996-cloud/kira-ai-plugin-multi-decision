"""Request-scoped reply media projection, after native assembly, before provider read.

Prompts/persistent memory are never changed. Install before clients are selected;
stage also covers pre-existing event model groups. No model is instantiated here.

这些是框架私有依赖（ProviderManager.get_model_client、客户端的 chat/chat_stream），
框架升级后必须复查：探测不到时只记一条 WARNING 跳过，不能让回复媒体投影静默失效。
"""
from asyncio import CancelledError
from contextlib import aclosing
from copy import copy, deepcopy
from functools import wraps
import re
import weakref

_LABELER = None


def _label_tool_media_images(messages):
    """给工具附图补〔图 #N〕编号。

    编号实现住在 state/image_labels.py（不依赖宿主）。离线 wire 测试把本文件按路径
    单独加载（没有包上下文）时，按同目录加载同一份实现。
    """
    global _LABELER
    if _LABELER is None:
        try:
            from ..state.image_labels import label_tool_media_images as fn
        except ImportError:
            import importlib.util
            import sys
            from pathlib import Path

            name = "_mdp_image_labels_standalone"
            mod = sys.modules.get(name)
            if mod is None:
                spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name("image_labels.py"))
                mod = importlib.util.module_from_spec(spec)
                sys.modules[name] = mod
                spec.loader.exec_module(mod)
            fn = mod.label_tool_media_images
        _LABELER = fn
    return _LABELER(messages)


_BURST_MERGER = None


def _merge_burst_rows(messages):
    """把紧挨着的同人纯图消息并成一条（连发图片合并；离线按路径加载同一份实现）。"""
    global _BURST_MERGER
    if _BURST_MERGER is None:
        try:
            from ..window.burst_images import merge_image_bursts as fn
        except ImportError:
            import importlib.util
            import sys
            from pathlib import Path

            name = "_mdp_burst_images_standalone"
            mod = sys.modules.get(name)
            if mod is None:
                path = Path(__file__).resolve().parent.parent / "window" / "burst_images.py"
                spec = importlib.util.spec_from_file_location(name, path)
                mod = importlib.util.module_from_spec(spec)
                sys.modules[name] = mod
                spec.loader.exec_module(mod)
            fn = mod.merge_image_bursts
        _BURST_MERGER = fn
    return _BURST_MERGER(messages)


_MARK = "_mdp_prepared_reply_media"
_ONCE = "_mdp_final_hint_once"
_OWNER = "_mdp_reply_media_owner"
_PREVIOUS = "_mdp_reply_media_previous"
_OWN = "_mdp_reply_media_previous_own"
_NODE = "_mdp_reply_media_node"
_FAILURE = "_mdp_reply_media_failure"
_MID = re.compile(r"\[message_id:\s*([^\]\r\n]{1,200})\]")
_IMAGES = {"image_url", "kira_image_ref"}
_NOTE_NAMES = {"对当前聊天消息的决策建议", "对以上聊天记录的决策建议"}


class ReplyMediaPreparationError(ValueError):
    """A marked media request cannot safely be mapped to native assembled input."""


def _get(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _signature(message):
    # Provider-visible fields only; dict omissions and OpenAIMessage defaults agree.
    return (_get(message, "role"), _get(message, "name"), _get(message, "content"),
            _get(message, "reasoning_content", "") or "",
            _get(message, "tool_calls", []) or [], _get(message, "tool_call_id") or None)


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content
                         if isinstance(p, dict) and p.get("type") == "text")
    return ""


def _mid(content):
    found = _MID.search(_text(content))
    return found.group(1).strip() if found else ""


def _parts(content):
    return content if isinstance(content, list) else []


def _has_images(content):
    return any(isinstance(p, dict) and p.get("type") in _IMAGES for p in _parts(content))


def image_paths(content):
    """按顺序取出内容里的图片路径，用来判断「历史那份是否带着同一张图」。"""
    return [str(p.get("path") or p.get("image_url") or "")
            for p in _parts(content)
            if isinstance(p, dict) and p.get("type") in _IMAGES]


def message_image_paths(message):
    """取一条宿主消息（dict 或对象）里的图片路径，供去重判断使用。"""
    return image_paths(_get(message, "content"))


def _add_text(content, text, *, front=False):
    if not text:
        return content
    if isinstance(content, str):
        return text + content if front else content + text
    part = {"type": "text", "text": text}
    return [part, *content] if front else [*content, part]


def _row_with_content(message, content):
    """Rebind one wire row's content for dict messages and objects alike."""
    item = copy(message)
    if isinstance(item, dict):
        item["content"] = content
    else:
        item.content = content
    return item


def _owner(method):
    # functools.wraps on a third-party wrapper may copy our metadata.
    return getattr(method, _OWNER, None) if getattr(method, _NODE, None) is method else None


def _contains(method, owner):
    while (current := _owner(method)) is not None:
        if current is owner:
            return True
        method = getattr(method, _PREVIOUS)
    return False


def _live_previous(method, owned):
    # Remove only our closed wrappers; never unwrap or overwrite another plugin.
    while (owner := _owner(method)) is not None and owner._closed:
        owned = getattr(method, _OWN)
        method = getattr(method, _PREVIOUS)
    return method, owned


def _remember(wrapper, owner, previous, owned):
    setattr(wrapper, _OWNER, owner)
    setattr(wrapper, _NODE, wrapper)
    setattr(wrapper, _PREVIOUS, previous)
    setattr(wrapper, _OWN, owned)
    return wrapper


_FAMILY_ATTR = "_mdp_reply_media_family"
_FAMILY_ID = "multi-decision.reply_media"
# 同一份模块里的实例共用一个令牌；重载前的旧实例没有这个令牌（或属于上
# 一代令牌），只有它们才该被新实例关掉。
_FAMILY_TOKEN = object()


def _is_family(owner):
    """是不是本插件（含重载前的旧版本）的回复媒体适配器。"""
    if getattr(owner, _FAMILY_ATTR, None) == _FAMILY_ID:
        return True
    cls = type(owner)
    # 旧版本实例没有稳定标记：按类名 + 本模块路径认，只认自己这一份模块。
    return cls.__name__ == "ReplyMediaAdapter" and cls.__module__.endswith("state.reply_media")


def _neutralize_family(method, keep=None):
    """插件重载后旧实例的包装还留在链上：把它们标成关闭，让它们退化成直通。

    类对象每次重载都是新的，没法按类判断；用稳定的字符串标记认亲。只动自己的
    旧实例，别的插件与框架的包装一律不碰、也不拆。
    """
    node, hops = method, 0
    while True:
        owner = _owner(node)
        if owner is None:
            return method
        same_generation = getattr(owner, "_family_token", None) is _FAMILY_TOKEN
        if owner is not keep and _is_family(owner) and not same_generation:
            try:
                owner._closed = True
            except Exception:
                pass
        node = getattr(node, _PREVIOUS, None)
        hops += 1
        if node is None or hops > 64:
            return method


def _restore(obj, name, wrapper):
    if getattr(obj, name, None) is not wrapper:
        return
    previous, owned = _live_previous(getattr(wrapper, _PREVIOUS), getattr(wrapper, _OWN))
    if owned:
        setattr(obj, name, previous)
    else:
        delattr(obj, name)


def _own_dict(obj):
    # object.__getattribute__ 不会走代理的 __getattr__：只读代理没法靠转发的
    # "__dict__" 假装自己可写，能写才会返回非 None。
    try:
        return object.__getattribute__(obj, "__dict__")
    except AttributeError:
        return None


def _slot_names(obj):
    names = []
    for cls in type(obj).__mro__:
        slots = cls.__dict__.get("__slots__")
        if isinstance(slots, str):
            slots = (slots,)
        names.extend(slots or ())
    return names


def _forwarded_client(obj):
    # 有些插件（如流式加速器）把 client 包进 __slots__ 里只有槽位的代理。
    # CPython 不允许遮蔽这种类上的方法：'LLMClientProxy' object attribute
    # 'chat' is read-only。代理把调用转给它持有的真实 client，所以改包那一层。
    for name in _slot_names(obj):
        if name in ("__dict__", "__weakref__"):
            continue
        try:
            value = object.__getattribute__(obj, name)
        except AttributeError:
            continue
        if value is not obj and hasattr(value, "chat") and hasattr(value, "chat_stream"):
            return value
    return None


def _drop_message(request, message):
    """把这次调用前追加的「最后一轮提醒」按对象身份删掉：它只属于这一次请求，
    不能留在 messages 里被下一步或下一轮当历史带上。"""
    if message is None or request is None:
        return
    messages = getattr(request, "messages", None)
    if not isinstance(messages, list):
        return
    for index, current in enumerate(messages):
        if current is message:
            del messages[index]
            return


class ReplyMediaAdapter:
    def __init__(self, ctx=None, logger=None, on_failure=None, on_check=None, on_request=None,
                 on_client=None, *, only_marked=False):
        self._only_marked = only_marked
        self._on_client = on_client
        self.ctx, self.logger = ctx, logger
        self._on_failure = on_failure
        self._on_check = on_check
        # 用户 m8xxx：调用模型前先给插件一次改 request 的机会（最后一轮提醒就是在这里替换）。
        self._on_request = on_request
        self.on_display = None
        self.on_send = None
        self._token = object()
        self._family_token = _FAMILY_TOKEN
        self._manager = None
        self._factory = None
        self._clients = []  # Weak refs only; bound originals live on each client.
        self._closed = False
        # 稳定标记：插件重载后新实例靠它认出旧实例的包装，让旧的退化成直通。
        setattr(self, _FAMILY_ATTR, _FAMILY_ID)
        # 探测失败只提醒一次：stage() 每轮都会再调 install()，不能每轮刷同一条。
        self._warned_unavailable = False
        # 客户端被别的插件套了只读代理时同样只提醒一次。
        self._warned_unwritable = False
        # 安装时类上的 get_model_client：别的插件（如流式加速器）在那之后才替换类
        # 方法时，我们的实例补丁会把它挡在外面，得改用类上的新实现。
        self._inner = None
        self._class_previous = None

    def install(self) -> bool:
        if self._closed:
            return False
        manager = getattr(self.ctx, "provider_mgr", None)
        previous = getattr(manager, "get_model_client", None)
        if not callable(previous):
            # 框架升级可能换掉 provider_mgr / get_model_client：这里失效是静默的，
            # 只提醒一次，免得每轮请求都刷同一条。
            if not self._warned_unavailable:
                self._warned_unavailable = True
                if self.logger is not None:
                    self.logger.warning("[multi-decision] 框架 provider_mgr 不可用，回复媒体投影失效")
            return False
        self._warned_unavailable = False
        if previous is self._factory or _contains(previous, self):
            return True
        # 重载后旧实例的工厂还挂在链上：先让它直通，再把自己的工厂包在最外层。
        _neutralize_family(previous, self)
        owned = "get_model_client" in vars(manager)
        self._inner = previous
        self._class_previous = getattr(type(manager), "get_model_client", None)

        @wraps(previous)
        def factory(*args, **kwargs):
            client = self._call_inner(*args, **kwargs)
            if not self._closed:
                self._wrap_client(client)
            return client

        self._factory = _remember(factory, self, previous, owned)
        self._manager = manager
        manager.get_model_client = factory
        return True

    def _call_inner(self, *args, **kwargs):
        # 实例补丁会一直遮住类方法：装好之后别的插件再替换类上的 get_model_client
        # （加速器就是类级 patch），调用还是走我们手里这份旧实现，对方的补丁等于
        # 没装上。每次调用比一下类方法，被换过就改用新的，把对方接进链里。
        manager, inner = self._manager, self._inner
        current = getattr(type(manager), "get_model_client", None) if manager is not None else None
        if current is not None and current is not self._class_previous:
            self._class_previous = current
            try:
                self._inner = current.__get__(manager, type(manager))
            except AttributeError:
                self._inner = current
            inner = self._inner
        return inner(*args, **kwargs)

    def _write_target(self, client):
        # 自己可写就包自己；被别的插件套了只读代理，就顺着代理找到真实 client。
        target, seen = client, set()
        while target is not None and id(target) not in seen:
            seen.add(id(target))
            if _own_dict(target) is not None:
                return target
            target = _forwarded_client(target)
        return None

    def _wrap_client(self, client):
        # Actual 3.0 clients advertise ModelType.LLM; no guesses from model names.
        kind = getattr(client, "type", None)
        if getattr(kind, "value", kind) != "llm":
            return False
        target = self._write_target(client)
        if target is None:
            # 包装不了只跳过媒体投影，不能让整轮回复失败（加速器的代理就属于这种）。
            self._warn_unwritable(client)
            return False
        changed = False
        wrapped = False
        for name in ("chat", "chat_stream"):
            # 框架升级可能删掉其中一个方法：缺哪个跳哪个，不能因为少一个就整条包装失败。
            if not hasattr(target, name):
                continue
            previous = getattr(target, name, None)
            if not callable(previous):
                continue
            _neutralize_family(previous, self)
            if _contains(previous, self):
                wrapped = True
                continue
            owned = name in (_own_dict(target) or {})
            wrapper = self._call_wrapper(previous, stream=name == "chat_stream", client=client)
            try:
                setattr(target, name, _remember(wrapper, self, previous, owned))
            except (AttributeError, TypeError):
                self._warn_unwritable(target)
                return wrapped
            changed = True
            wrapped = True
        if changed:
            self._clients = [ref for ref in self._clients if ref() is not None]
            if not any(ref() is target for ref in self._clients):
                try:
                    self._clients.append(weakref.ref(target))
                except TypeError:
                    pass
        return wrapped

    def _warn_unwritable(self, client):
        # 每轮请求都会再走一遍包装：只提醒一次，但媒体投影退化必须能从日志看见。
        if self._warned_unwritable:
            return
        self._warned_unwritable = True
        if self.logger is not None:
            self.logger.warning(
                "[multi-decision] 客户端 %s 不接受 chat 补丁，回复媒体投影跳过",
                type(client).__name__)

    def _call_wrapper(self, previous, *, stream, client=None):
        def bypass(request):
            # Other plugins can use this factory too, including their own final-step hints.
            return getattr(request, _ONCE, False) or self._only_marked and not (
                getattr(request, "_mdp_reply_round", None) is not None
                or getattr(request, "_mdp_reply_budget", None) is not None
                or getattr(request, _MARK, None) is not None
            )

        async def arguments(args, kwargs):
            if self._closed:
                return args, kwargs, None
            request = args[0] if args else kwargs.get("request")
            appended = None
            # 一次模型调用可能穿过两层客户端包装（代理会把请求浅拷贝一层）：只让最外层
            # 改写/追加，内层直接直通，否则步数会被多算一次（实测第 1 步就报 2/2）。
            budget = getattr(request, "_mdp_reply_budget", None)
            if budget and budget["done"] + 1 >= budget["steps"]:
                # 只断开本轮请求的引用，不能清空共享工具池。提醒开关不控制权限。
                request.tools = request.tool_set = request.tool_funcs = None
                request.tool_choice = "none"
            owner = getattr(request, "_mdp_reply_round", None)
            if self._on_client is not None and owner is not None:
                try:
                    self._on_client(owner, client)
                except Exception:
                    # 模型归属只用于记录，不影响发送。
                    if self.logger is not None:
                        self.logger.debug("[multi-decision] 记录实际回复模型失败", exc_info=True)
            if self._on_request is not None or self.on_send is not None:
                try:
                    setattr(request, _ONCE, True)
                except Exception:
                    pass
            if self._on_request is not None:
                try:
                    appended = self._on_request(request)
                except Exception:
                    # 改提示词失败不能拖垮这一轮回复，只留一条调试日志。
                    if self.logger is not None:
                        self.logger.debug(
                            "[multi-decision] 最后一轮提醒改写失败（已吞掉）", exc_info=True)
                    appended = None
            try:
                wire = self._wire_request(request)
            except ReplyMediaPreparationError as exc:
                # 准备失败发生在 wrapped 的 try/finally 之外：这里不清掉一次性标记，
                # 下一次调用会被当成内层直通，最后只报「回复尝试已失效」。
                try:
                    setattr(request, _ONCE, False)
                except Exception:
                    pass
                _drop_message(request, appended)
                await self._notify_failure(request, exc)
                raise
            if wire is request:
                return args, kwargs, appended
            if args:
                return (wire, *args[1:]), kwargs, appended
            return args, {**kwargs, "request": wire}, appended

        def outgoing(args, kwargs):
            if self.on_send is None:
                return args, kwargs
            if args:
                return (self.on_send(args[0]), *args[1:]), kwargs
            return args, {**kwargs, "request": self.on_send(kwargs.get("request"))}

        def checker(args, kwargs):
            request = args[0] if args else kwargs.get("request")
            owner = getattr(request, "_mdp_reply_round", None)
            callback = None if self._closed else self._on_check

            async def check():
                if callback is not None:
                    await callback(owner)
            return check

        if stream:
            @wraps(previous)
            async def wrapped(*args, **kwargs):
                request = args[0] if args else kwargs.get("request")
                if bypass(request):
                    async with aclosing(previous(*args, **kwargs)) as chunks:
                        async for chunk in chunks:
                            yield chunk
                    return
                check = checker(args, kwargs)
                args, kwargs, appended = await arguments(args, kwargs)
                try:
                    await check()
                    args, kwargs = outgoing(args, kwargs)
                    async with aclosing(previous(*args, **kwargs)) as chunks:
                        try:
                            async for chunk in chunks:
                                await check()
                                yield chunk
                        except BaseException:
                            await check()
                            raise
                        await check()
                finally:
                    _drop_message(request, appended)
                    try:
                        setattr(request, _ONCE, False)
                    except Exception:
                        pass
        else:
            @wraps(previous)
            async def wrapped(*args, **kwargs):
                request = args[0] if args else kwargs.get("request")
                if bypass(request):
                    return await previous(*args, **kwargs)
                check = checker(args, kwargs)
                args, kwargs, appended = await arguments(args, kwargs)
                try:
                    await check()
                    args, kwargs = outgoing(args, kwargs)
                    try:
                        response = await previous(*args, **kwargs)
                    except BaseException:
                        await check()
                        raise
                    await check()
                    budget = getattr(request, "_mdp_reply_budget", None)
                    if (budget and budget["done"] + 1 >= budget["steps"]
                            and getattr(response, "tool_calls", None)):
                        response.tool_calls = []
                    return response
                finally:
                    _drop_message(request, appended)
                    try:
                        setattr(request, _ONCE, False)
                    except Exception:
                        pass
        return wrapped

    async def _notify_failure(self, request, exc):
        # Only our marked preparation errors, before invoking any provider/guard.
        mark = getattr(request, _MARK, None)
        callback = self._on_failure
        if (not isinstance(mark, dict) or mark.get("token") is not self._token
                or not callable(callback)):
            return
        state = getattr(request, _FAILURE, None)
        if isinstance(state, dict) and state.get("token") is self._token:
            if state.get("done") or state.get("running"):
                return
        else:
            state = {"token": self._token, "done": False, "running": False}
            setattr(request, _FAILURE, state)
        state["running"] = True
        try:
            await callback(request, exc)
            state["done"] = True
        except (Exception, CancelledError):
            # Failure reporting must never hide/replace the original preparation error.
            try:
                if self.logger is not None:
                    self.logger.exception("[multi-decision] reply preparation failure callback failed")
            except Exception:
                pass
        finally:
            state["running"] = False

    def stage(self, request, prepared_incoming, *, event=None, retained=None,
              controlled=False, duplicates=None, burst_merge=False) -> int:
        if self._closed:
            raise ReplyMediaPreparationError("reply media adapter is closed")
        rows = list(prepared_incoming or [])
        prompts = [p for p in (getattr(request, "user_prompt", None) or [])
                   if getattr(p, "name", "") == "message"]
        if len(rows) != len(prompts):
            raise ReplyMediaPreparationError("prepared incoming count differs from message prompts")
        kept = None
        history = list(getattr(request, "messages", None) or [])
        if retained is not None:
            if not isinstance(retained, dict):
                raise ReplyMediaPreparationError("retained reply requires an explicit round descriptor")
            ids, note_index = retained.get("ids"), retained.get("note_index")
            if (not isinstance(ids, list) or not ids
                    or any(not isinstance(mid, str) or not mid or mid != mid.strip() for mid in ids)
                    or len(set(ids)) != len(ids) or type(note_index) is not int
                    or not 0 <= note_index < len(history)):
                raise ReplyMediaPreparationError("invalid retained reply ids or note_index")
            note = history[note_index]
            if _get(note, "role") != "assistant" or _get(note, "name") not in _NOTE_NAMES:
                raise ReplyMediaPreparationError("retained reply requires an explicitly named assistant note")
            snapshots = []
            for mid in ids:
                sources = [p for p in prompts if _mid(getattr(p, "content", None)) == mid]
                positions = [i for i, m in enumerate(history)
                             if _get(m, "role") == "user" and _mid(_get(m, "content")) == mid]
                if len(sources) != 1 or len(positions) != 1 or positions[0] >= note_index:
                    raise ReplyMediaPreparationError("retained reply id is not unique before its note")
                position = positions[0]
                message = history[position]
                snapshots.append(deepcopy(_signature(message)))
            snapshots.append(deepcopy(_signature(note)))
            kept = {"ids": tuple(ids), "protected": snapshots}
        dup_ids = []
        if retained is None and duplicates:
            # 只有调用方明确声明「这条提示词其实已经以同一 message_id 留在历史上」才压制，
            # 不从相似文本或旧备注反推归属。压制只影响本轮追加的那条正文。
            for mid in duplicates:
                if not isinstance(mid, str) or not mid or mid != mid.strip():
                    raise ReplyMediaPreparationError("invalid duplicate reply id")
                hits = [i for i, m in enumerate(history)
                        if _get(m, "role") == "user" and _mid(_get(m, "content")) == mid]
                sources = [i for i, p in enumerate(prompts)
                           if _mid(getattr(p, "content", None)) == mid]
                if len(hits) != 1 or len(sources) != 1:
                    raise ReplyMediaPreparationError("duplicate reply id is not unique")
                row = rows[sources[0]]
                content = row if isinstance(row, list) else _get(row, "content")
                if _has_images(content):
                    # 带图消息：历史那份也带着这张图（同一 message_id）才压制追加副本；
                    # 两边张数不一致时说明历史只留了拼图/静帧，宁可整条保留。
                    held = message_image_paths(history[hits[0]])
                    if not held or len(held) != len(image_paths(content)):
                        raise ReplyMediaPreparationError("duplicate reply id carries prepared images")
                dup_ids.append(mid)
        if dup_ids:
            kept = {"ids": tuple(dup_ids), "protected": [], "verify": False}
        if kept is not None or controlled:
            # Only the engine's successful window takeover can authorize a plain anchor.
            # Reuse the retained branch's exact ordered history, never infer ownership
            # from an old note, similar text or media that happens to be in history.
            if kept is None:
                kept = {"ids": (), "protected": []}
            leading = bool(history and _get(history[0], "role") == "system")
            kept.update(history=deepcopy(tuple(_signature(m) for m in history[int(leading):])),
                        leading_system=deepcopy(_signature(history[0])) if leading else None)
        # Ordinary plain str requests stay exactly on the native path, even with old notes.
        if kept is None and not any(isinstance(_get(row, "content"), list) for row in rows):
            return 0
        raw = []
        for prompt, row in zip(prompts, rows):
            original, ready = getattr(prompt, "content", None), _get(row, "content")
            if not isinstance(original, str) or not isinstance(ready, (str, list)):
                raise ReplyMediaPreparationError("reply media requires original string prompts")
            source_id, prepared_id = _mid(original), _mid(ready)
            if _has_images(ready) and (not source_id or source_id != prepared_id):
                raise ReplyMediaPreparationError("prepared image has missing or mismatched message_id")
            if prepared_id and source_id != prepared_id:
                raise ReplyMediaPreparationError("prepared message_id differs from original prompt")
            raw.append(original)
        installed = self.install()
        explicit = False
        for client in getattr(event, "model_group", None) or []:
            explicit = self._wrap_client(client) or explicit
        if not installed and not explicit:
            raise ReplyMediaPreparationError("no provider client factory or event model group for reply media")
        setattr(request, _MARK, {"token": self._token, "raw": tuple(raw),
                                "ready": deepcopy([_get(row, "content") for row in rows]),
                                "retained": kept, "burst_merge": bool(burst_merge)})
        return len(rows)

    def _wire_request(self, request, *, preview=False):
        mark = getattr(request, _MARK, None)
        if not isinstance(mark, dict) or mark.get("token") is not self._token:
            return request
        messages = list(getattr(request, "messages", None) or [])
        kept = mark.get("retained")
        history_end = 0
        if kept is not None:
            # assemble_prompt may insert/replace/remove exactly one leading system.
            # Everything else is the complete, ordered staged base history, not a
            # substring search for whichever retained user/note happens to match.
            verify = kept.get("verify", True)
            leading = bool(messages and _get(messages[0], "role") == "system")
            if verify and not getattr(request, "system_prompt", None):
                current_system = _signature(messages[0]) if leading else None
                if current_system != kept["leading_system"]:
                    raise ReplyMediaPreparationError("retained reply history changed after staging")
            history_start = int(leading)
            history_end = history_start + len(kept["history"])
            if verify and tuple(_signature(m) for m in messages[history_start:history_end]) != kept["history"]:
                raise ReplyMediaPreparationError("retained reply history changed after staging")
            # Tool continuation may append new messages, never a duplicate round.
            if verify and any(_signature(m) in kept["protected"] for m in messages[history_end + 1:]):
                raise ReplyMediaPreparationError("retained reply history changed after staging")
        prompts = list(getattr(request, "user_prompt", None) or [])
        message_prompts = [p for p in prompts if getattr(p, "name", "") == "message"]
        if tuple(getattr(p, "content", None) for p in message_prompts) != mark["raw"]:
            raise ReplyMediaPreparationError("message prompts changed after media staging")
        rendered, projected, prefix, index = [], [], "", 0
        # Non-message injections that hang on the head/tail of this round's reply
        # rows would make a pure-image burst row look textual; burst merge detaches
        # only those two ends and re-attaches them after merging. Injections sitting
        # between two message rows are never detached so adjacency still breaks.
        lead_prefix = ""
        tail_suffixes = []
        for prompt in prompts:
            to_string = getattr(prompt, "to_string", None)
            if not callable(to_string):
                raise ReplyMediaPreparationError("unsupported prompt in staged reply")
            text = to_string()
            if not isinstance(text, str):
                raise ReplyMediaPreparationError("Prompt.to_string must remain a string")
            rendered.append(text)
            if getattr(prompt, "name", "") != "message":
                if projected:
                    projected[-1] = _add_text(projected[-1], text)
                    if text:
                        tail_suffixes.append(text)
                else:
                    prefix += text
                continue
            original = mark["raw"][index]
            if not text.startswith(original):
                raise ReplyMediaPreparationError("rendered message no longer matches staged prompt")
            if kept is not None and _mid(original) in kept["ids"]:
                # Suppress only this round's repeated body, never Prompt.end or other prompts.
                tail = text[len(original):]
                if projected:
                    projected[-1] = _add_text(projected[-1], tail)
                    if tail:
                        tail_suffixes.append(tail)
                else:
                    prefix += tail
                index += 1
                continue
            content = deepcopy(mark["ready"][index])
            if prefix:
                # The accumulated lead only ever lands on the first real message row.
                lead_prefix = prefix
            content = _add_text(content, prefix, front=True)
            prefix = ""
            # text[len(original):] here is this row's own tail, never an injection.
            projected.append(_add_text(content, text[len(original):]))
            tail_suffixes = []
            index += 1
        if prefix:
            projected.append(prefix)
            tail_suffixes = []
        clean_projected, detached_lead, detached_tails = None, "", []
        if mark.get("burst_merge") and projected:
            clean_projected = deepcopy(projected)

            def _drop_lead(row, text):
                """Remove one injected leading text; None when the row is not ours."""
                if isinstance(row, str):
                    return row[len(text):] if row.startswith(text) else None
                if (isinstance(row, list) and row and isinstance(row[0], dict)
                        and row[0].get("type") == "text"):
                    head = str(row[0].get("text") or "")
                    if head == text:
                        return list(row[1:])
                    if head.startswith(text):
                        return [dict(row[0], text=head[len(text):]), *row[1:]]
                return None

            def _drop_tail(row, text):
                """Remove one injected trailing text; None when the row is not ours."""
                if isinstance(row, str):
                    return row[:-len(text)] if row.endswith(text) else None
                if (isinstance(row, list) and row and isinstance(row[-1], dict)
                        and row[-1].get("type") == "text"):
                    last = str(row[-1].get("text") or "")
                    if last == text:
                        return list(row[:-1])
                    if last.endswith(text):
                        return [*row[:-1], dict(row[-1], text=last[:-len(text)])]
                return None

            if lead_prefix:
                dropped = _drop_lead(clean_projected[0], lead_prefix)
                if dropped is not None:
                    clean_projected[0] = dropped
                    detached_lead = lead_prefix
            if tail_suffixes:
                for suffix in reversed(tail_suffixes):
                    dropped = _drop_tail(clean_projected[-1], suffix)
                    if dropped is None:
                        break
                    clean_projected[-1] = dropped
                    detached_tails.insert(0, suffix)
        expected = "".join(rendered)
        candidates = []
        for i, message in enumerate(messages):
            # The host appends packeduser only after stage. Never guess a historical user.
            if kept is not None and i < history_end:
                continue
            content = _get(message, "content")
            if _get(message, "role") != "user":
                continue
            if content == expected:
                candidates.append(i)
            elif (isinstance(content, list) and content and isinstance(content[0], dict)
                  and content[0].get("type") == "text" and content[0].get("text") == expected):
                if any(not isinstance(p, dict) or p.get("type") not in _IMAGES for p in content[1:]):
                    raise ReplyMediaPreparationError("unexpected native parts in staged reply")
                candidates.append(i)
        if (len(candidates) != 1 or (not projected and kept is None)
                or kept is not None and kept.get("verify", True) and candidates != [history_end]):
            raise ReplyMediaPreparationError("cannot uniquely locate assembled incoming reply media")
        position = candidates[0]
        replacement = []
        for content in projected:
            item = copy(messages[position])
            if isinstance(item, dict):
                item["content"] = content
            else:
                item.content = content
            replacement.append(item)
        wire = copy(request)
        wire.messages = deepcopy(messages[:position] + replacement + messages[position + 1:])
        boundary = position + len(replacement)
        sent_parts = replacement
        if mark.get("burst_merge"):
            try:
                if detached_lead or detached_tails:
                    head_rows = deepcopy(messages[:position])
                    tail_rows = deepcopy(messages[position + 1:])
                    clean_replacement = [_row_with_content(messages[position], content)
                                         for content in deepcopy(clean_projected)]
                    if detached_lead:
                        # Keep detached leading text inside this round instead of crossing history.
                        head_merged, _, _ = _merge_burst_rows(head_rows)
                        mid_merged, _, _ = _merge_burst_rows(clean_replacement)
                        tail_merged, _, _ = _merge_burst_rows(tail_rows)
                        if mid_merged:
                            mid_merged = list(mid_merged)
                            mid_merged[0] = _row_with_content(
                                mid_merged[0],
                                _add_text(_get(mid_merged[0], "content"), detached_lead, front=True),
                            )
                            last_content = _get(mid_merged[-1], "content")
                            for suffix in detached_tails:
                                last_content = _add_text(last_content, suffix)
                            mid_merged[-1] = _row_with_content(mid_merged[-1], last_content)
                            start = len(head_merged)
                            boundary = start + len(mid_merged)
                            wire.messages = list(head_merged) + mid_merged + list(tail_merged)
                            sent_parts = list(mid_merged)
                    else:
                        merged, mapping, _members = _merge_burst_rows(head_rows + clean_replacement)
                        merged = list(merged)
                        if clean_replacement:
                            last_idx = mapping[position + len(clean_replacement) - 1]
                            last_content = _get(merged[last_idx], "content")
                            for suffix in detached_tails:
                                last_content = _add_text(last_content, suffix)
                            merged[last_idx] = _row_with_content(merged[last_idx], last_content)
                        start = mapping[position]
                        boundary = mapping[position + len(clean_replacement)]
                        wire.messages = merged + list(tail_rows)
                        sent_parts = list(merged[start:boundary])
                else:
                    merged, mapping, _members = _merge_burst_rows(wire.messages)
                    start = mapping[position]
                    boundary = mapping[boundary]
                    wire.messages = merged
                    sent_parts = list(merged[start:boundary])
            except Exception:
                if self.logger:
                    self.logger.debug("[multi-decision] 回复请求连发图片合并失败（照旧逐条发）",
                                      exc_info=True)
        # 用户 m29577：工具续步里宿主补的「Media returned by tool call(s)」附图消息
        # 带真图却没有编号；沿着前文已有的〔图 #N〕接着编，模型能按图号对上。
        wire.messages = _label_tool_media_images(wire.messages)
        # The initial projection ends at this batch. When the real call arrives,
        # remember only its replacement rows, not later tools or original media.
        if preview:
            mark["projection_count"] = len(sent_parts)
        elif "projection_count" in mark and "sent_parts" not in mark:
            mark["sent_parts"] = sent_parts
        if not preview and self.on_display is not None:
            try:
                self.on_display(getattr(request, "_mdp_reply_round", None), wire.messages,
                                boundary)
            except Exception:
                if self.logger:
                    self.logger.debug("[multi-decision] 未取得续步展示副本", exc_info=True)
        # Prevent reprocessing if base chat_stream delegates to wrapped chat.
        setattr(wire, _MARK, None)
        return wire

    def project_messages(self, request, *, dynamic_position="latest_user", memory_position="system"):
        """Forecast a staged request before host assembly, using the same wire projection.

        None means native/unmanaged; an empty or zero-image list is still managed.
        Clone only request data: never instantiate a provider or modify host Prompts.
        """
        mark = getattr(request, _MARK, None)
        if not isinstance(mark, dict) or mark.get("token") is not self._token:
            return None
        assembled = copy(request)
        assembled.messages = deepcopy(list(getattr(request, "messages", None) or []))
        assembled.user_prompt = deepcopy(list(getattr(request, "user_prompt", None) or []))
        if hasattr(request, "system_prompt"):
            assembled.system_prompt = deepcopy(request.system_prompt)
        assemble = getattr(assembled, "assemble_prompt", None)
        if callable(assemble):
            assemble(dynamic_position=dynamic_position, memory_position=memory_position)
        else:
            # Minimal offline/legacy request objects have no assembler. All rendering
            # and source validation still goes through _wire_request below.
            assembled.messages.append({"role": "user", "content": "".join(
                prompt.to_string() for prompt in assembled.user_prompt)})
        return self._wire_request(assembled, preview=True).messages

    def unstage(self, request):
        """Remove only this adapter's own request marker after a failed preparation."""
        mark = getattr(request, _MARK, None)
        if isinstance(mark, dict) and mark.get("token") is self._token:
            delattr(request, _MARK)

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._on_failure = None
        self._on_check = None
        self._on_client = None
        self.on_display = None
        self.on_send = None
        if self._manager is not None and self._factory is not None:
            _restore(self._manager, "get_model_client", self._factory)
        for ref in self._clients:
            client = ref()
            if client is None:
                continue
            for name in ("chat", "chat_stream"):
                wrapper = getattr(client, name, None)
                if _owner(wrapper) is self:
                    _restore(client, name, wrapper)
        self._clients.clear()
        self._factory = None
        self._manager = None
