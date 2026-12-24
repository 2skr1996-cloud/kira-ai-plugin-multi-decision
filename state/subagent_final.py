"""Per-preset final answers for KiraAI subagents. Never change the parent tool registry."""
from __future__ import annotations

import json
from contextlib import aclosing, contextmanager
from functools import wraps
from pathlib import Path

from . import compat

#: 用户本轮（图2）：子代理末轮禁用工具时，同步在本次请求的 messages 末尾临时追加一条
#: 收尾提醒（不写回历史），避免模型在无工具 schema 下仍尝试输出 DSML 等工具调用文本。
_SUBAGENT_FINAL_HINT = (
    "<system_reminder>"
    "这是本轮最后一次模型调用，工具已禁用，不能再调用任何工具（也不要输出工具调用标记）。"
    "请直接基于前面已收集到的信息给出最终结论与来源；未查到的部分请如实说明。"
    "</system_reminder>"
)


def _make_hint_message():
    try:
        from core.agent.message import OpenAIMessage
        return OpenAIMessage(role="user", content=_SUBAGENT_FINAL_HINT)
    except Exception:
        return {"role": "user", "content": _SUBAGENT_FINAL_HINT}


class FinalPresets:
    """Independent of prompt layout, page exclusions and the native preset store."""

    def __init__(self, data_dir):
        self.path = Path(data_dir) / "subagent_final.json"
        try:
            values = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            values = []
        if not isinstance(values, list) or not all(isinstance(k, str) and k for k in values):
            raise ValueError("末轮禁用工具的预设清单格式无效")
        self.ids = frozenset(values)

    def set_enabled(self, key, enabled):
        from .request_log import _atomic_write_text

        if not isinstance(key, str) or not key or type(enabled) is not bool:
            raise ValueError("请选择有效预设和开关状态")
        updated = self.ids | {key} if enabled else self.ids - {key}
        if updated != self.ids:
            _atomic_write_text(self.path, json.dumps(sorted(updated), ensure_ascii=False) + "\n")
            self.ids = updated


def _replace(owner, name, value):
    """Restore only our own wrapper, including inherited vs. instance attributes."""
    was_local = name in vars(owner)
    old = getattr(owner, name)
    setattr(owner, name, value)

    def undo():
        if getattr(owner, name, None) is value:
            if was_local:
                setattr(owner, name, old)
            else:
                delattr(owner, name)

    return undo


@contextmanager
def _guard_turn(executor, state, limit):
    # The executor is single-flight. Queued turns get their own state and request.
    hooks = executor.hooks
    request_hook = hooks.on_llm_request
    execute = executor._execute_tools
    injected = []  # [(messages_list, hint_msg), ...] 退出时按对象身份摘掉

    @wraps(request_hook)
    async def request(ctx, request):
        result = await request_hook(ctx, request)
        if state.step_index == limit:
            if request is not state.request or request is executor.request:
                raise RuntimeError("无法确认子代理独立的末轮请求")
            request.tool_set = None
            request.tools = None
            request.tool_choice = "none"
            if hasattr(request, "tool_funcs"):
                request.tool_funcs = None
            messages = getattr(request, "messages", None)
            if isinstance(messages, list) and not any(m is h for _, h in injected for m in messages):
                hint_msg = _make_hint_message()
                messages.append(hint_msg)
                injected.append((messages, hint_msg))
        return result

    @wraps(execute)
    async def guarded_execute(ctx, response, run_state):
        if run_state is state and state.step_index == limit:
            # Providers can emit calls even without schemas. Do not dispatch or
            # append unanswered tool calls to history. Preserve any answer text.
            response.tool_calls = []
            response.tool_results = []
            return
        return await execute(ctx, response, run_state)

    restore_execute = _replace(executor, "_execute_tools", guarded_execute)
    try:
        restore_request = _replace(hooks, "on_llm_request", request)
        try:
            yield
        finally:
            restore_request()
            for messages, hint_msg in injected:
                for idx in range(len(messages) - 1, -1, -1):
                    if messages[idx] is hint_msg:
                        messages.pop(idx)
    finally:
        restore_execute()


def _check_answer(agent, step):
    # The host caches has_tool_calls before invoking _execute_tools. Its result
    # callback also keeps earlier nonempty text unless we explicitly clear it.
    if step.state != "success":
        return
    step.has_tool_calls = False
    message = step.assistant_message
    if message is not None and (message.content or "").strip():
        return
    if message is not None:
        message.content = ""
    agent.result = ""
    step.state = "error"
    step.err = "子代理末轮未交付正文（本轮已禁用工具）"


def _guard_executor(agent, enabled):
    executor = agent.executor
    run = executor._run

    @wraps(run)
    async def run_turn(ctx, run_state):
        preset = agent.session.data.get("subagent")
        key = preset.get("preset_id") if isinstance(preset, dict) else None
        limit = run_state.config.max_steps
        reserve = isinstance(key, str) and key and isinstance(limit, int) and limit > 1 and enabled(key)
        async with aclosing(run(ctx, run_state)) as steps:
            if not reserve:
                async for item in steps:
                    yield item
                return
            with _guard_turn(executor, run_state, limit):
                async for item in steps:
                    # Streaming deltas are not results. Mark a missing answer before
                    # the manager persists status and notifies the calling agent.
                    if getattr(item, "is_final", False) and item.step_index == limit:
                        _check_answer(agent, item)
                    yield item

    return _replace(executor, "_run", run_turn)


def install_final_guard(ctx, enabled):
    """Wrap only this manager and its child instances; undo on plugin unload."""
    manager = ctx.subagent_mgr
    build = manager._build_executor
    if getattr(build, "_mdp_final_guard", False):
        raise RuntimeError("子代理末轮保护已安装")
    if not isinstance(manager._agents, dict):
        raise RuntimeError("子代理管理器接口不兼容")
    executor = compat.subagent_executor_class(build)
    if executor is None:
        raise RuntimeError("当前宿主缺少子代理的请求或执行拦截入口")

    # Store the undo on the child, not on a global list retaining evicted agents.
    marker = "_mdp_final_guard_undo"
    owner = object()

    def attach(agent):
        child = agent.executor
        if child is None:
            return
        if not isinstance(child, executor) or hasattr(child, marker):
            raise RuntimeError("子代理执行器与宿主接口不一致")
        setattr(child, marker, (owner, _guard_executor(agent, enabled)))

    @wraps(build)
    def build_executor(agent, *args, **kwargs):
        result = build(agent, *args, **kwargs)
        attach(agent)
        return result

    build_executor._mdp_final_guard = True
    restore_build = _replace(manager, "_build_executor", build_executor)

    def uninstall():
        restore_build()
        for agent in tuple(manager._agents.values()):
            child = agent.executor
            installed = getattr(child, marker, None)
            if isinstance(installed, tuple) and installed[0] is owner:
                _, restore = installed
                restore()
                delattr(child, marker)

    try:
        for agent in tuple(manager._agents.values()):
            attach(agent)
    except Exception:
        uninstall()
        raise
    return uninstall
