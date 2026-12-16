"""
Motet - Child Command Context Fails Closed Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    Pins that ``DistributedCommand._create_context`` never builds a child
    without what it inherits from the executing command. The parent's
    identity, cancel scopes and user grant are read from the executing
    command's context; with no executing command the child is a root, and an
    error reading that context raises instead of skipping the identity
    checks or dropping the cancel scopes.

Dependencies:
    - pytest: test framework and monkeypatch
    - motet.core.commands.builtin.tool: a real command to construct
    - motet.core.workers.invoker_context: the parent identity contextvar

Usage:
    pytest tests/unit/core/commands/test_child_context_fails_closed.py -q

Notes:
    - The context reads are patched to raise; a real contextvar read does not.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from motet.core.commands.builtin.tool import tool_execution
from motet.core.commands.command_data_classes import ToolExecutionData
from motet.core.workers import invoker_context as ic

pytestmark = pytest.mark.unit


def _child(**kwargs: Any) -> Any:
    fields = {"tenant_id": "acme", "principal_id": "u1", **kwargs}
    return tool_execution(task_id="t1", data=ToolExecutionData(tool_name="core.current_time", parameters={}),
                          **fields)


def test_an_identity_read_error_raises_instead_of_skipping_the_parent_checks(monkeypatch) -> None:
    def _boom() -> Any:
        raise RuntimeError("identity context unreadable")

    monkeypatch.setattr(ic, "get_current_identity_context", _boom)
    with pytest.raises(RuntimeError, match="identity context unreadable"):
        _child()


def test_a_child_still_may_not_change_its_parents_principal() -> None:
    token = ic._current_identity_context.set(ic.IdentityContext(tenant_id="acme", project_id="p1",
                                                                  principal_id="u1"))
    try:
        with pytest.raises(ValueError, match="principal_id override"):
            _child(principal_id="someone-else")
    finally:
        ic._current_identity_context.reset(token)


def test_a_cancel_scope_read_error_raises_instead_of_dropping_the_scopes(monkeypatch) -> None:
    def _boom() -> Any:
        raise ConnectionError("context store unreadable")

    monkeypatch.setattr("motet.core.commands.context.get_motet_context_optional", _boom)
    with pytest.raises(ConnectionError):
        _child()


def test_a_child_inherits_its_parents_cancel_scopes(monkeypatch) -> None:
    parent = SimpleNamespace(cancel_scopes=["root:parent-1"])
    monkeypatch.setattr("motet.core.commands.context.get_motet_context_optional", lambda: parent)
    assert "root:parent-1" in _child().distributed_context.cancel_scopes


def test_with_no_executing_command_the_child_is_a_root() -> None:
    ctx = _child().distributed_context
    assert ctx.parent_command_id is None
    assert "root:parent-1" not in ctx.cancel_scopes


def test_a_grant_read_error_raises_instead_of_dropping_the_grant(monkeypatch) -> None:
    def _boom() -> Any:
        raise RuntimeError("grant context unreadable")

    monkeypatch.setattr(ic, "get_current_user_grant", _boom)
    with pytest.raises(RuntimeError, match="grant context unreadable"):
        _child()
