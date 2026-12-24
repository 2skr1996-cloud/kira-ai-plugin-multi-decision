"""Tool definitions are always the host originals; custom overrides are retired.

Legacy tool_definitions.json files are intentionally left untouched. The plugin
never reads or writes them. apply() only passes through a deep copy of the wire
schemas supplied by the caller.
"""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path


class ToolDefinitions:
    def __init__(self, data_dir):
        self.path = Path(data_dir) / "tool_definitions.json"

    def apply(self, tools):
        """Return the exact original ordered tool list, including metadata."""
        return deepcopy(list(tools or ()))
