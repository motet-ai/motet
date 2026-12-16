"""
Motet - Orchestrator Stream Task Id Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-17

Description:
    Verifies DistributedOrchestrator._stream_agent_command yields a
    task_created event carrying the dispatched turn's task id before the turn
    runs. The chat SSE route reads that id to cancel the task when its client
    disconnects (the stop button closes the stream), so the event must come
    first and must name the same task the agent turn is dispatched under.
    The roles the API verified go on the turn's metadata, which the user
    grant minted for it signs.

Dependencies:
    - pytest, pytest-asyncio: async test runner
    - motet.core.orchestration.orchestrator: DistributedOrchestrator under test

Usage:
    pytest tests/unit/core/test_orchestrator_stream_task_created.py -q

Notes:
    - core.agent_turn, execute_command and the Redis stream consumer are
      replaced with fakes, so no worker, Redis or model is needed.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List

import pytest

import motet.core.orchestration.turn as turn_pkg
from motet.core.orchestration.orchestrator import DistributedOrchestrator
from motet.core.types import Message


def _install_fakes(
    monkeypatch: pytest.MonkeyPatch, orch: DistributedOrchestrator, order: List[str]
) -> Dict[str, Any]:
    seen: Dict[str, Any] = {}

    def _fake_agent_turn(**kwargs: Any) -> Any:
        seen["task_id"] = kwargs.get("task_id")
        command = SimpleNamespace(distributed_context=SimpleNamespace(tenant_id="acme", metadata={}))
        seen["command"] = command
        return command

    def _fake_execute(_cmd: Any) -> Dict[str, Any]:
        order.append("dispatched")
        return {"status": "success", "data": {}}

    async def _fake_consume(
        task_id: str, conversation_id: str, turn_task: Any, tenant_id: Any = None
    ) -> AsyncIterator[dict]:
        await turn_task
        yield {"event": "token", "data": "hi"}
        yield {"event": "end", "content": "hi"}

    monkeypatch.setattr(turn_pkg, "agent_turn", _fake_agent_turn)
    monkeypatch.setattr(orch, "execute_command", _fake_execute)
    monkeypatch.setattr(orch, "_consume_command_stream", _fake_consume)
    orch.local_stack = SimpleNamespace(
        _principal=SimpleNamespace(id="u1", tenant_id="acme", project_id="default")
    )
    return seen


@pytest.mark.asyncio
async def test_task_created_is_first_and_names_the_dispatched_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orch = DistributedOrchestrator()
    order: List[str] = []
    seen = _install_fakes(monkeypatch, orch, order)

    events: List[dict] = []
    async for ev in orch._stream_agent_command(
        task_id="task-123",
        conversation_id="c1",
        agent_id="core.default",
        messages=[Message(role="user", content="hi")],
        context={},
    ):
        if ev.get("event") == "task_created":
            order.append("task_created")
        events.append(ev)

    assert events[0] == {"event": "task_created", "task_id": "task-123"}
    assert seen["task_id"] == "task-123"
    assert order.index("task_created") < order.index("dispatched")
    assert [ev["event"] for ev in events] == ["task_created", "token", "end"]


@pytest.mark.asyncio
async def test_stream_events_passes_task_created_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orch = DistributedOrchestrator()
    _install_fakes(monkeypatch, orch, [])
    stack = SimpleNamespace(
        _current_trace_id="trace-9",
        _current_conversation_id="c1",
        _principal=SimpleNamespace(id="u1", tenant_id="acme", project_id="default"),
    )

    events = [
        ev
        async for ev in orch.stream_events(
            stack,
            [Message(role="user", content="hi")],
            context={"conversation_id": "c1", "agent_id": "core.default"},
        )
    ]

    assert events[0] == {"event": "task_created", "task_id": "trace-9"}


@pytest.mark.asyncio
async def test_the_turn_carries_the_verified_roles_its_grant_signs(monkeypatch: pytest.MonkeyPatch) -> None:
    orch = DistributedOrchestrator()
    seen = _install_fakes(monkeypatch, orch, [])
    async for _ in orch._stream_agent_command(
        task_id="t1", conversation_id="admin:c1", agent_id="core.motet_admin",
        messages=[Message(role="user", content="hi")], context={"principal_roles": ["motet-admin"]},
    ):
        pass
    assert seen["command"].distributed_context.metadata == {"principal_roles": ["motet-admin"]}
