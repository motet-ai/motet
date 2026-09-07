"""
Motet - Tool Execution Context Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-02

Description:
    Unit tests for task-local tool identity. Concurrent tool_execution
    commands must not share conversation/task/schedule fields via the
    process MotetStack.

Usage:
    pytest tests/unit/core/tools/test_tool_execution_context.py -q
"""

from __future__ import annotations

import asyncio
import importlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from motet.core.commands.builtin.tool import _execute_regular_tool
from motet.core.commands.command_data_classes import ToolExecutionData
from motet.core.commands.motet_context import (
    MotetContext,
    _clear_motet_context,
    _set_motet_context,
)
registry_mod = importlib.import_module("motet.core.tools.registry")
from motet.core.tools.registry import (
    get_runtime_stack,
    get_tool_execution_context,
    set_runtime_stack,
)


def _restore_runtime_stack(previous: object) -> None:
    registry_mod._runtime_stack = previous
    registry_mod._runtime_stack_task.clear()


def test_tool_execution_context_reads_motet_not_stack() -> None:
    previous = registry_mod._runtime_stack
    stack = SimpleNamespace(_conversation_id="from-stack", _agent_id="stack-agent")
    set_runtime_stack(stack)
    _set_motet_context(
        MotetContext(
            conversation_id="from-motet",
            task_id="task-a",
            metadata={"agent_id": "motet-agent", "enable_thinking": True},
        )
    )
    try:
        ctx = get_tool_execution_context()
        assert ctx["conversation_id"] == "from-motet"
        assert ctx["task_id"] == "task-a"
        assert ctx["agent_id"] == "motet-agent"
        assert ctx["enable_thinking"] is True
    finally:
        _clear_motet_context()
        _restore_runtime_stack(previous)


def test_execute_regular_tool_does_not_mutate_stack_identity() -> None:
    registry = SimpleNamespace(
        list_items=lambda: {"core.web_search": {}},
        get=lambda name: {"name": name},
        _execute_tool_only=MagicMock(return_value={"ok": True}),
    )
    stack = SimpleNamespace(
        tool_registry=registry,
        _conversation_id="BOOT",
        _task_id="BOOT-TASK",
        _agent_id="BOOT-AGENT",
    )
    motet = MotetContext(
        conversation_id="child-conv",
        task_id="child-task",
        metadata={"agent_id": "child-agent"},
    )
    data = ToolExecutionData(tool_name="core.web_search", parameters={"query": "x"})
    with patch("motet.core.tools.registry.set_runtime_stack"):
        result = _execute_regular_tool(data, motet, stack)
    assert result["executed"] is True
    assert stack._conversation_id == "BOOT"
    assert stack._task_id == "BOOT-TASK"
    assert stack._agent_id == "BOOT-AGENT"


def test_get_runtime_stack_none_is_cosmetic() -> None:
    previous = registry_mod._runtime_stack
    process = SimpleNamespace(label="process")
    try:
        set_runtime_stack(process)
        set_runtime_stack(None)
        assert get_runtime_stack() is process
    finally:
        _restore_runtime_stack(previous)


def test_tool_execution_context_isolates_asyncio_tasks() -> None:
    results: dict[str, str] = {}

    async def _one(name: str, cid: str) -> None:
        _set_motet_context(
            MotetContext(conversation_id=cid, task_id=name, metadata={"role": name})
        )
        await asyncio.sleep(0)
        ctx = get_tool_execution_context()
        results[name] = f"{ctx['conversation_id']}:{ctx['role']}"

    async def _both() -> None:
        await asyncio.gather(_one("a", "conv-a"), _one("b", "conv-b"))

    asyncio.run(_both())
    assert results["a"] == "conv-a:a"
    assert results["b"] == "conv-b:b"
