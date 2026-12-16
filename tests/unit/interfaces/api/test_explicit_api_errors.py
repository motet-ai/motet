"""
Motet - Explicit API errors

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    The chat, conversations, agents, artifact upload and command execute
    APIs answer a failure with its real status and the public error body
    (``detail``, ``code``, ``retryable``, ``retry_after_seconds``, plus
    ``Retry-After``), never with an empty 200 or with the error as the
    agent's reply. A streamed chat failure is an SSE ``error`` frame in the
    same contract.

Dependencies:
    - fastapi.testclient: in-process requests against motet.interfaces.http.app
    - unittest.mock: the invoker, the stack and catalog lookups are patched

Usage:
    pytest tests/unit/interfaces/api/test_explicit_api_errors.py -q

Notes:
    - The principal dependency is overridden; nothing reaches Redis or a worker.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from motet.core.agents import resolve_agent_id
from motet.core.commands.public_errors import (
    CommandDispatchError,
    PublicErrorCode,
    PublicErrorException,
    public_error,
)
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal
from motet.interfaces.http import app

client = TestClient(app)
INVOKER = "motet.core.workers.global_invoker.execute_command"


def _any_agent(raw_id: Any, tenant_id: Any) -> tuple:
    """Stands in for the organization's agent lookup: every agent is known and allowed on every surface."""
    return resolve_agent_id(raw_id), SimpleNamespace(allowed_surface_ids=None), True


@pytest.fixture(autouse=True)
def _principal() -> Iterator[None]:
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        id="u1", roles=["member"], tenant_id="acme", project_id="default"
    )
    yield
    app.dependency_overrides.pop(get_current_principal, None)


def _waking(*_a: Any, **_k: Any) -> Any:
    raise CommandDispatchError("No workers passed filtering (killer: ComponentFilter)", code="tenant_waking")


def _assert_contract(response: Any, status: int, code: str) -> Dict[str, Any]:
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code
    assert isinstance(body["detail"], str) and body["detail"]
    assert "retryable" in body and "retry_after_seconds" in body
    for internal in ("ComponentFilter", "Circuit breaker", "Command execution failed"):
        assert internal not in body["detail"]
    return body


# --- Agents ----------------------------------------------------------------------


def test_agent_listing_while_the_tenant_wakes_is_503_with_a_retry_hint() -> None:
    with patch(INVOKER, side_effect=_waking):
        response = client.get("/api/v1/agents")
    body = _assert_contract(response, 503, "tenant_waking")
    assert body["retryable"] is True
    assert response.headers["Retry-After"] == "10"


# --- Conversations ---------------------------------------------------------------


@pytest.fixture
def _known_agent() -> Iterator[None]:
    registry = SimpleNamespace(get=lambda qid: SimpleNamespace(qualified_id=qid, allowed_roles=["*"]))
    with patch("motet.core.agents.get_agent_registry", return_value=registry), \
            patch("motet.core.agents.principal_may_access_agent", return_value=True):
        yield


def test_a_failing_conversation_list_is_503_not_an_empty_list(_known_agent: None) -> None:
    breaker = CommandDispatchError("Circuit breaker is open - system is recovering from failures", code="circuit_open")
    with patch(INVOKER, side_effect=breaker):
        response = client.get("/api/v1/conversations")
    _assert_contract(response, 503, "service_recovering")
    assert "conversations" not in response.json()


def test_a_conversation_list_command_error_is_not_an_empty_list(_known_agent: None) -> None:
    envelope = {"status": "completed", "result": {"status": "error", "error": {"type": "RuntimeError", "message": "redis down"}}}
    with patch(INVOKER, return_value=envelope):
        response = client.get("/api/v1/conversations")
    body = _assert_contract(response, 503, "unavailable")
    assert "redis down" not in body["detail"]


def test_a_conversation_that_was_never_created_is_404() -> None:
    envelope = {"status": "completed", "result": {"status": "success", "data": {
        "conversation_id": "never-made", "found": False, "history": [], "counts": {"memory": 0, "vector": 0}}}}
    with patch(INVOKER, return_value=envelope):
        response = client.get("/api/v1/conversations/never-made")
    _assert_contract(response, 404, "conversation_not_found")


def test_deleting_a_conversation_that_was_never_created_is_404() -> None:
    envelope = {"status": "completed", "result": {"status": "error", "error": {
        "type": "ConversationNotFound", "message": "Conversation not found"}}}
    with patch(INVOKER, return_value=envelope):
        response = client.delete("/api/v1/conversations/never-made")
    _assert_contract(response, 404, "conversation_not_found")


def test_another_principals_conversation_is_still_403() -> None:
    envelope = {"status": "completed", "result": {"status": "error", "error": {
        "type": "ConversationAccessDenied", "message": "Conversation access denied"}}}
    with patch(INVOKER, return_value=envelope):
        response = client.get("/api/v1/conversations/someone-elses")
    assert response.status_code == 403
    assert response.json()["detail"] == "Conversation access denied"


def test_conversation_history_read_while_waking_is_503() -> None:
    with patch(INVOKER, side_effect=_waking):
        response = client.get("/api/v1/conversations/c1")
    _assert_contract(response, 503, "tenant_waking")


# --- Chat ------------------------------------------------------------------------


class _Orchestrator:
    def __init__(self, events: List[Dict[str, Any]]) -> None:
        self.events = events

    async def stream_events(self, stack: Any, msgs: Any, context: Any = None) -> AsyncIterator[dict]:
        for ev in self.events:
            yield ev


class _Stack:
    events: List[Dict[str, Any]] = []
    chat_error: Any = None

    def __init__(self, cfg: Any) -> None:
        self.config = cfg
        self.orchestrator = _Orchestrator(type(self).events)

    async def chat(self, msgs: Any, context: Any = None) -> Any:
        raise PublicErrorException(type(self).chat_error)


@pytest.fixture
def _stack() -> Iterator[type]:
    with patch("motet.core.stack.MotetStack", _Stack), \
            patch("motet.interfaces.api.v1.chat._chat_agent", _any_agent), \
            patch("motet.interfaces.api.v1.chat.attach_principal_to_stack"):
        yield _Stack


def _sse_frames(text: str) -> List[tuple]:
    frames = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        frames.append((lines.get("event"), json.loads(lines["data"]) if "data" in lines else None))
    return frames


def test_a_non_streaming_failure_is_an_http_error_not_the_agents_reply(_stack: type) -> None:
    _stack.chat_error = public_error(PublicErrorCode.TENANT_WAKING)
    response = client.post("/api/v1/chat", json={"messages": [{"role": "user", "content": "hi"}]})
    body = _assert_contract(response, 503, "tenant_waking")
    assert "content" not in body
    assert response.headers["Retry-After"] == "10"


def test_a_streamed_failure_is_a_coded_error_frame(_stack: type) -> None:
    from motet.core.orchestration.orchestrator import turn_error_event

    _stack.events = [
        {"event": "task_created", "task_id": "t-1"},
        turn_error_event(CommandDispatchError("Circuit breaker is open", code="circuit_open"), task_id="t-1"),
    ]
    with patch("motet.core.distributed.task_control.request_task_cancel"):
        response = client.post("/api/v1/chat", json={"messages": [{"role": "user", "content": "hi"}], "stream": True})
    assert response.status_code == 200
    created, frame = _sse_frames(response.text)
    assert created == ("task_created", {"task_id": "t-1"})
    assert frame[0] == "error"
    data = frame[1]
    assert data["code"] == "service_recovering"
    assert data["retryable"] is True and data["retry_after_seconds"] == 15
    assert data["task_id"] == "t-1"
    assert "Circuit breaker" not in data["error"]


def test_an_unknown_agent_is_404_before_any_stream_starts() -> None:
    with patch("motet.interfaces.api.v1.chat._chat_agent", return_value=("audit-b.nope", None, True)):
        response = client.post(
            "/api/v1/chat",
            json={"messages": [{"role": "user", "content": "hi"}], "stream": True, "agent_id": "audit-b.nope"},
        )
    body = _assert_contract(response, 404, "agent_not_found")
    assert "audit-b.nope" in body["detail"]


# --- Artifact upload -------------------------------------------------------------


def test_an_upload_while_no_worker_can_take_it_is_503_with_a_code() -> None:
    no_route = CommandDispatchError("No workers passed filtering (killer: ComponentFilter)", code="no_worker_route")
    with patch(INVOKER, side_effect=no_route):
        response = client.post("/api/v1/artifacts", files={"file": ("a.txt", b"hello", "text/plain")})
    _assert_contract(response, 503, "no_worker_available")


# --- Command execute -------------------------------------------------------------


@pytest.fixture
def _bundle_command() -> Iterator[None]:
    commands = "motet.interfaces.api.v1.commands"
    with patch(f"{commands}._find_in_catalogs", return_value="audit-a-notes.add"), \
            patch(f"{commands}._get_targeting_for_command", return_value={}), \
            patch(f"{commands}._targeting_allows_context", return_value=True), \
            patch("motet.core.distributed.redis_manager.get_sync_redis_client"):
        yield


def test_an_unreadable_targeting_catalog_refuses_the_bundle_command_with_503() -> None:
    """A catalog read error on the targeting check is 503, never "untargeted" (the command is not sent)."""
    commands = "motet.interfaces.api.v1.commands"
    with patch(f"{commands}._find_in_catalogs", return_value="audit-a-notes.add"), \
            patch("motet.core.bundles.bundle_catalog._list_all_catalogs", side_effect=ConnectionError("valkey down")), \
            patch("motet.core.distributed.redis_manager.get_sync_redis_client"), \
            patch(INVOKER) as invoke:
        response = client.post("/api/v1/commands/audit-a-notes.add/execute", json={"data": {}})
    _assert_contract(response, 503, "unavailable")
    invoke.assert_not_called()


def test_an_unreadable_catalog_on_execute_is_503_not_404() -> None:
    """A catalog read error while resolving a bundle command type is 503 `unavailable`, never "not found"."""
    with patch("motet.core.bundles.bundle_catalog._list_all_catalogs", side_effect=ConnectionError("valkey down")), \
            patch("motet.core.distributed.redis_manager.get_sync_redis_client"), \
            patch(INVOKER) as invoke:
        response = client.post("/api/v1/commands/audit-a-notes.add/execute", json={"data": {}})
    _assert_contract(response, 503, "unavailable")
    invoke.assert_not_called()


def test_a_bundle_command_that_raised_answers_with_its_type_and_message(_bundle_command: None) -> None:
    envelope = {"status": "completed", "result": {"status": "error", "error": {
        "type": "ValueError", "message": "Note body cannot be empty"}}}
    with patch(INVOKER, return_value=envelope):
        response = client.post("/api/v1/commands/audit-a-notes.add/execute", json={"data": {}})
    body = _assert_contract(response, 422, "command_failed")
    assert body["detail"] == "ValueError: Note body cannot be empty"
    assert body["error_type"] == "ValueError"
    assert body["command_type"] == "audit-a-notes.add"


def test_a_bundle_command_error_without_an_outcome_is_not_a_cancellation(_bundle_command: None) -> None:
    raised = CommandDispatchError("ValueError: Note body cannot be empty", code="command_failed", error_type="ValueError")
    with patch(INVOKER, side_effect=raised):
        response = client.post("/api/v1/commands/audit-a-notes.add/execute", json={"data": {}})
    body = _assert_contract(response, 422, "command_failed")
    assert body["detail"] == "ValueError: Note body cannot be empty"
    assert "cancel" not in body["detail"].lower()
