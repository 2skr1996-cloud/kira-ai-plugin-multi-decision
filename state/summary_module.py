"""Render the window timing task in its one effective model chain."""

from .prompt_modules import PromptModule
from ..window.smart_trim import build_trim_prompt


def summary_task_kind(plugin, sid: str = "") -> str:
    """Use the effective independent decision mode, never a per-round bypass."""
    if not getattr(plugin, "decision_enabled", True):
        return "reply"
    mode = getattr(plugin, "decision_mode", None)
    return "reply" if callable(mode) and mode(sid) == "off" else "decision"


class SummaryTaskModule(PromptModule):
    """Keep the saved layout key; the task itself decides only timing."""

    name = "summary_task"
    label = "智能裁切任务"
    max_chars = 0
    auto_block = True

    def __init__(self, plugin):
        self.plugin = plugin

    def render(self, ctx):
        context = ctx or {}
        kind = str(context.get("kind") or "")
        sid = str(context.get("sid") or "")
        win = getattr(self.plugin, "window", None)
        if win is None or kind != summary_task_kind(self.plugin, sid):
            return ""
        if not context.get("sample"):
            if not sid or not context.get("enabled", True) or not win.smart_trim_due(sid):
                return ""
            if kind == "reply" and getattr(context.get("request"), "_mdp_trim_request", False) is not True:
                return ""
        keep, _, _, _ = win.trim_limits(sid)
        return build_trim_prompt(kind=kind, keep=keep)
