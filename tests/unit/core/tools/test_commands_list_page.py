"""
Motet - Commands List Page Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    core.commands_list returns a page of the command registry that fits the
    observation and is never offloaded.

Dependencies:
    - motet.core.tools.builtin.commands_list: register

Usage:
    pytest tests/unit/core/tools/test_commands_list_page.py -q
"""

from __future__ import annotations

from motet.core.tools.builtin import commands_list
from motet.core.tools.registry import ToolRegistry


def test_commands_list_registers_as_never_offloaded() -> None:
    registry = ToolRegistry()
    commands_list.register(registry)
    tool = registry.get("core.commands_list")
    assert tool.presentation == {"activity": "Listing commands", "offload_result": False}
    assert "next_offset" in tool.description and "limit=500" not in tool.description
