"""
Motet - Orchestrator turn errors

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    A failed turn reaches the client as an ``error`` event with a code, a
    user-safe message and a retry hint, never as the agent's reply; a
    stopped turn ends with ``end`` and ``stop_reason: "cancelled"``; an
    unknown agent's error envelope is surfaced instead of an empty stream;
    ``run`` raises the public error instead of returning apology text.

Dependencies:
    - motet.core.orchestration.orchestrator: DistributedOrchestrator
    - motet.core.commands.public_errors: CommandDispatchError, PublicErrorException

Usage:
    pytest tests/unit/core/test_orchestrator_turn_errors.py -q

Notes:
    - ``agent_turn``, the dispatch and the task stream are fakes.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, Dict, List

import pytest

import motet.core.orchestration.turn as turn_pkg
from motet.core.commands.public_errors import CommandDispatchError, PublicErrorCode, PublicErrorException
from motet.core.orchestration.orchestrator import DistributedOrchestrator
from motet.core.types import Message


def _orchestrator(
    monkeypatch: pytest.MonkeyPatch,
    execute: Callable[[Any], Any],
    stream: List[Dict[str, Any]],
) -> DistributedOrchestrator:
    orch = DistributedOrchestrator()

    def _fake_agent_turn(**kwargs: Any) -> Any:
        return SimpleNamespace(distributed_context=SimpleNamespace(tenant_id="acme", metadata={}))

    async def _fake_consume(task_id: str, conversation_id: str, turn_task: Any, tenant_id: Any = None) -> AsyncIterator[dict]:
        for ev in stream:
            yield ev
        await turn_task

    monkeypatch.setattr(turn_pkg, "agent_turn", _fake_agent_turn)
    monkeypatch.setattr(orch, "execute_command", execute)
    monkeypatch.setattr(orch, "_consume_command_stream", _fake_consume)
    return orch


def _stack() -> Any:
    return SimpleNamespace(
        _current_trace_id="task-1",
        _current_conversation_id="c1",
        _principal=SimpleNamespace(id="u1", tenant_id="acme", project_id="default"),
    )


async def _events(orch: DistributedOrchestrator) -> List[dict]:
    return [
        ev
        async for ev in orch.stream_events(_stack(), [Message(role="user", content="hi")],
                                           context={"conversation_id": "c1", "agent_id": "core.default"})
        if ev.get("event") != "task_created"
    ]


def _raise(exc: BaseException) -> Callable[[Any], Any]:
    def _execute(_cmd: Any) -> Any:
        raise exc
    return _execute


@pytest.mark.asyncio
async def test_a_breaker_refusal_is_a_coded_retryable_error_without_internal_text(monkeypatch: pytest.MonkeyPatch) -> None:
    orch = _orchestrator(monkeypatch, _raise(CommandDispatchError(
        "Circuit breaker is open - system is recovering from failures", code="circuit_open")), [])

    events = await _events(orch)

    assert len(events) == 1
    ev = events[0]
    assert ev["event"] == "error"
    assert ev["code"] == "service_recovering"
    assert ev["retryable"] is True and ev["retry_after_seconds"] == 15
    assert "Circuit breaker" not in ev["error"]
    assert ev["task_id"] == "task-1"


@pytest.mark.asyncio
async def test_a_tenant_wake_in_progress_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    orch = _orchestrator(monkeypatch, _raise(CommandDispatchError(
        "No workers passed filtering (killer: ComponentFilter)", code="tenant_waking")), [])

    (ev,) = await _events(orch)

    assert ev["code"] == "tenant_waking"
    assert "starting up" in ev["error"]
    assert "ComponentFilter" not in ev["error"]


@pytest.mark.asyncio
async def test_a_stopped_turn_ends_with_cancelled_not_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    orch = _orchestrator(monkeypatch, _raise(CommandDispatchError("Task cancelled (wait)", code="task_cancelled")),
                         [{"event": "token", "data": "Once upon"}])

    events = await _events(orch)

    assert [ev["event"] for ev in events] == ["token", "end"]
    assert events[-1]["stop_reason"] == "cancelled"


@pytest.mark.asyncio
async def test_a_stop_after_the_turns_own_end_adds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    orch = _orchestrator(monkeypatch, _raise(CommandDispatchError("Task cancelled (wait)", code="task_cancelled")),
                         [{"event": "end", "content": "Once upon", "stop_reason": "cancelled"}])

    events = await _events(orch)

    assert [ev["event"] for ev in events] == ["end"]


@pytest.mark.asyncio
async def test_a_stop_told_by_the_command_and_by_the_stream_is_one_end(monkeypatch: pytest.MonkeyPatch) -> None:
    orch = _orchestrator(monkeypatch, _raise(CommandDispatchError("Task cancelled (wait)", code="task_cancelled")),
                         [{"event": "error", "code": "cancelled", "error": "Stopped"},
                          {"event": "end", "content": "", "stop_reason": "cancelled"}])

    events = await _events(orch)

    assert [(ev["event"], ev["stop_reason"]) for ev in events] == [("end", "cancelled")]


@pytest.mark.asyncio
async def test_an_unknown_agent_envelope_is_an_error_not_an_empty_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    envelope = {"status": "error", "error": {"type": "RuntimeError", "message": "Unknown agent: audit-b.nope"}}
    orch = _orchestrator(monkeypatch, lambda _c: {"status": "completed", "result": envelope}, [])

    (ev,) = await _events(orch)

    assert ev["event"] == "error"
    assert ev["code"] == "agent_not_found"
    assert ev["error"] == "Agent 'audit-b.nope' was not found."


@pytest.mark.asyncio
async def test_a_stream_error_event_is_rewritten_to_the_contract() -> None:
    from motet.core.orchestration.orchestrator import public_error_from_event, turn_error_event

    ev = turn_error_event("Command execution failed: No workers passed filtering (killer: TenantDomainFilter)",
                          task_id="t")
    assert ev["code"] == "no_worker_available"
    rebuilt = public_error_from_event(ev)
    assert rebuilt.code is PublicErrorCode.NO_WORKER_AVAILABLE
    assert rebuilt.http_status == 503 and rebuilt.message == ev["error"]


@pytest.mark.asyncio
async def test_run_raises_the_public_error_instead_of_replying_with_it(monkeypatch: pytest.MonkeyPatch) -> None:
    orch = _orchestrator(monkeypatch, _raise(CommandDispatchError(
        "No workers passed filtering", code="no_worker_route")), [])

    with pytest.raises(PublicErrorException) as info:
        await orch.run(_stack(), [Message(role="user", content="hi")], context={"agent_id": "core.default"})

    assert info.value.error.code is PublicErrorCode.NO_WORKER_AVAILABLE
    assert info.value.error.http_status == 503


@pytest.mark.asyncio
async def test_run_returns_a_stopped_turn_with_stop_reason_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    orch = _orchestrator(monkeypatch, _raise(CommandDispatchError("Task cancelled (wait)", code="task_cancelled")),
                         [{"event": "token", "data": "partial"}])

    resp = await orch.run(_stack(), [Message(role="user", content="hi")], context={"agent_id": "core.default"})

    assert resp.content == "partial"
    assert resp.raw["stop_reason"] == "cancelled"
