"""The reply layout owns the native subagent preset directory, not its tools."""

from .prompt_modules import PromptModule

PRESET_LIST_MODULE = "subagent_presets"
RETIRED_SYSTEM_MODULES = frozenset({"mdp_subagent_dispatch", "mdp_subagent_handoff"})


def excluded_preset_ids(value):
    """Keep explicit exclusions by stable preset ID; new presets default to visible."""
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(item for item in value if isinstance(item, str) and item))


class SubagentPresetsModule(PromptModule):
    name = PRESET_LIST_MODULE
    label = "子代理清单"
    kinds = ("reply", "decision")
    location = "system"

    def render(self, ctx):
        if ctx.get("kind") not in ("reply", "decision"):
            return ""
        excluded = set(excluded_preset_ids(ctx.get("excluded_presets")))
        lines = []
        for preset in ctx.get("subagent_choices") or ():
            if preset["id"] in excluded:
                continue
            name, description = preset["name"], preset["description"]
            lines.append(f"- {name}：{description}" if description else f"- {name}")
        return ("## 子代理清单\n" + "\n".join(lines)) if lines else ""
