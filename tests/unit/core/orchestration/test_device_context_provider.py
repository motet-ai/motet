"""
Motet - Device Context Provider Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Unit tests for the connected-device stage of the context pipeline: no
    message for a person with no connected device, one authored system
    message before the person's latest message that names the device tools
    a connected device offers, a failed presence read that leaves the turn
    as it was, and the stage's place in the default pipeline and in the
    sources the history budget keeps.

Dependencies:
    - pytest monkeypatch for device presence
    - motet.core.orchestration.context.device_context

Usage:
    pytest tests/unit/core/orchestration/test_device_context_provider.py -q

Notes:
    - Presence is a stub: no Valkey is read.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List, Set

import pytest

from motet.core.agents.prompt_policy import is_prompt_policy_protected
from motet.core.orchestration.context import DEFAULT_CONTEXT_PROVIDERS, device_context
from motet.core.orchestration.context.types import ContextPipelineState
from motet.core.types import AUTHORED_PROMPT_KEY, Message

pytestmark = pytest.mark.unit


class _Logger:
    def __init__(self) -> None:
        self.warnings: List[str] = []

    def warning(self, event: str, **_fields: Any) -> None:
        self.warnings.append(event)

    def __getattr__(self, _name: str) -> Any:
        return lambda *a, **k: None


def _run(monkeypatch: pytest.MonkeyPatch, tools: Any, *, principal_id: str = "ada",
         logger: Any = None) -> ContextPipelineState:
    asked: List[tuple] = []

    def visible(tenant_id: str, principal_id: str) -> Set[str]:
        asked.append((tenant_id, principal_id))
        if isinstance(tools, Exception):
            raise tools
        return set(tools)

    monkeypatch.setattr("motet.core.devices.presence.visible_device_tools", visible)
    motet = SimpleNamespace(tenant_id="acme", principal_id=principal_id, conversation_id="c1")
    state = ContextPipelineState(messages=[Message(role="system", content="You are Motet."),
                                           Message(role="user", content="What is on my clipboard?")])
    state = device_context.DeviceContextProvider().apply(state, data=None, motet=motet, logger=logger or _Logger())
    state.context_info["asked"] = asked
    return state


def test_a_person_with_no_connected_device_gets_no_message(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _run(monkeypatch, set())
    assert [m.role for m in state.messages] == ["system", "user"]
    assert state.context_info["device_tools"] == 0
    assert state.context_info["asked"] == [("acme", "ada")]  # the person the turn runs for, in their organization


def test_a_connected_device_is_named_with_its_tools_before_the_latest_message(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _run(monkeypatch, {"core.device_clipboard_write", "core.device_clipboard_read"})
    assert [m.role for m in state.messages] == ["system", "system", "user"]
    line = state.messages[1]
    assert line.metadata == {"source": "device", "cache_volatile": True, AUTHORED_PROMPT_KEY: True}
    # Only what the device offers, quoted as tool_name values, in a stable order.
    assert 'these tools: "core.device_clipboard_read", "core.device_clipboard_write".' in line.content
    assert "core.device_shell" not in line.content
    assert "core.tools_search" in line.content and "core.tool_call" in line.content
    assert state.context_info["device_tools"] == 2
    assert state.messages[-1].content == "What is on my clipboard?"


def test_a_failed_presence_read_is_logged_and_leaves_the_turn_as_it_was(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = _Logger()
    state = _run(monkeypatch, ConnectionError("valkey is away"), logger=logger)
    assert [m.role for m in state.messages] == ["system", "user"]
    assert state.context_info["device_error"] == "valkey is away" and "device_tools" not in state.context_info
    assert logger.warnings == ["device_context_presence_failed"]


def test_a_turn_with_no_person_reads_no_presence(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _run(monkeypatch, {"core.device_shell"}, principal_id="")
    assert len(state.messages) == 2 and state.context_info["asked"] == []


def test_the_stage_runs_in_the_default_pipeline_and_the_budget_keeps_its_message() -> None:
    names = [p.name for p in DEFAULT_CONTEXT_PROVIDERS]
    assert "device" in names and names.index("device") < names.index("token_budget")
    assert is_prompt_policy_protected(Message(role="system", content="Device: ...", metadata={"source": "device"}))
