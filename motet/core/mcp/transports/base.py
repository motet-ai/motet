"""
Motet - MCP Listed Tool Helpers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Helpers for a tool as an MCP server lists it (one entry of a
    ``tools/list`` answer). ``mcp_tool_title`` is the display title the
    catalog and the worker's tool registration show for it.

Dependencies:
    - typing: the listed tool is a plain dict

Usage:
    from motet.core.mcp.transports.base import mcp_tool_title

    mcp_tool_title({"name": "echo", "annotations": {"title": "Echo"}})   # "Echo"

Notes:
    - A tool's own ``title`` wins over ``annotations.title``; a tool with
      neither has no title.
"""

from typing import Any, Optional


def mcp_tool_title(tool: Any) -> Optional[str]:
    """A listed tool's display title: its ``title``, else ``annotations.title``; ``None`` when it has neither."""
    if not isinstance(tool, dict):
        return None
    annotations = tool.get("annotations")
    for raw in (tool.get("title"), annotations.get("title") if isinstance(annotations, dict) else None):
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


__all__ = ["mcp_tool_title"]
