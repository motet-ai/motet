"""
Motet - Chat WebSocket Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    ``WS /api/v1/chat/ws`` runs the same turns as ``POST /api/v1/chat``: a
    request message is the REST body (agent, conversation, context,
    overrides), the handshake authenticates like a request, ``X-Role``
    selects only a role the caller holds, a refused request is one ``error``
    frame on a socket that stays open, and a turn the client leaves runs
    on (Stop is the explicit cancel).

Dependencies:
    - fastapi.testclient: WebSocket client
    - motet.interfaces.api.v1.chat: router, _turn_frames

Usage:
    pytest tests/unit/interfaces/test_chat_websocket.py -q

Notes:
    - The stack, orchestrator, agent catalog, ownership guard and task
      cancel are fakes; the route, request preparation and frames are real.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import motet.core.stack as stack_module
from motet.core.agents import resolve_agent_id
from motet.interfaces.api.v1 import chat as chat_api

TURN = [
    {"event": "task_created", "task_id": "task-9"},
    {"event": "turn", "state": "THINKING", "agent_id": "core.default"},
    {"event": "token", "data": "Hi", "agent_id": "core.default"},
    {"event": "end", "content": "Hi", "stop_reason": "stop", "agent_id": "core.default"},
]


class _Orchestrator:
    def __init__(self, events: List[Dict[str, Any]], contexts: List[Dict[str, Any]]) -> None:
        self.events = events
        self.contexts = contexts

    async def stream_events(self, stack: Any, msgs: Any, context: Any = None) -> AsyncIterator[dict]:
        self.contexts.append(dict(context or {}))
        for ev in self.events:
            yield ev


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(contexts=[], cancels=[], events=list(TURN), principal=None)
    state.principal = SimpleNamespace(
        id="user-1", tenant_id="acme", project_id="default", roles=["member", "reviewer"], claims={}
    )

    class _Stack:
        def __init__(self, cfg: Any) -> None:
            self.config = cfg
            self.orchestrator = _Orchestrator(state.events, state.contexts)

    async def _principal(conn: Any) -> Any:
        if conn.headers.get("Authorization") != "Bearer good":
            raise HTTPException(status_code=401, detail="Authentication required")
        return state.principal

    monkeypatch.setattr(stack_module, "MotetStack", _Stack)
    monkeypatch.setattr(chat_api, "principal_for_connection", _principal)
    monkeypatch.setattr(chat_api, "attach_principal_to_stack", lambda stack, principal: None)
    monkeypatch.setattr(chat_api, "apply_principal_to_config", lambda cfg, principal: None)
    monkeypatch.setattr(chat_api, "_chat_agent", lambda raw_id, tenant_id: (
        resolve_agent_id(raw_id), None if raw_id == "core.nope" else SimpleNamespace(allowed_surface_ids=None), True))
    monkeypatch.setattr(chat_api, "require_not_owned_by_other_sync", lambda **kw: None)
    monkeypatch.setattr(
        "motet.core.distributed.task_control.request_task_cancel",
        lambda task_id, **kw: state.cancels.append((task_id, kw.get("source"))),
    )
    app = FastAPI()
    app.include_router(chat_api.router)
    state.client = TestClient(app)
    return state


def _turn(ws: Any) -> List[Dict[str, Any]]:
    messages = []
    while True:
        msg = ws.receive_json()
        messages.append(msg)
        if msg["event"] in ("end", "suspended", "error"):
            return messages


def test_a_request_message_is_the_rest_body(harness: SimpleNamespace) -> None:
    headers = {"Authorization": "Bearer good", "X-Role": "reviewer"}
    with harness.client.websocket_connect("/api/v1/chat/ws", headers=headers) as ws:
        ws.send_json({
            "messages": [{"role": "user", "content": "hello"}],
            "agent_id": "core.default",
            "conversation_id": "conv-7",
            "context": {"mode": "no_tools", "locale": "en"},
            "overrides": {"model_name": "gpt-x"},
        })
        messages = _turn(ws)

    assert [m["event"] for m in messages] == ["task_created", "turn", "token", "end"]
    assert messages[0]["data"] == {"task_id": "task-9"}
    assert messages[-1]["data"] == {
        "content": "Hi", "stop_reason": "stop", "task_id": "task-9", "agent_id": "core.default"
    }
    context = harness.contexts[0]
    assert context["agent_id"] == "core.default"
    assert context["conversation_id"] == "conv-7"
    assert context["mode"] == "no_tools" and "locale" not in context
    assert context["model_name"] == "gpt-x"
    assert context["role"] == "reviewer"
    assert context["principal_roles"] == ["member", "reviewer"]
    assert harness.cancels == []


def test_a_role_the_caller_does_not_hold_is_ignored(harness: SimpleNamespace) -> None:
    headers = {"Authorization": "Bearer good", "X-Role": "admin"}
    with harness.client.websocket_connect("/api/v1/chat/ws", headers=headers) as ws:
        ws.send_json({"messages": [{"role": "user", "content": "hello"}]})
        _turn(ws)
    assert harness.contexts[0]["role"] is None
    assert harness.contexts[0]["principal_roles"] == ["member", "reviewer"]


def test_a_refused_request_is_an_error_frame_and_the_socket_stays_open(harness: SimpleNamespace) -> None:
    with harness.client.websocket_connect("/api/v1/chat/ws", headers={"Authorization": "Bearer good"}) as ws:
        ws.send_json({"messages": [{"role": "user", "content": "hello"}], "agent_id": "core.nope"})
        unknown = ws.receive_json()
        ws.send_json({"agent_id": "core.default"})
        invalid = ws.receive_json()
        ws.send_json({"messages": [{"role": "user", "content": "hello"}]})
        after = _turn(ws)

    assert unknown == {"event": "error", "data": {
        "error": "Agent 'core.nope' was not found.", "code": "agent_not_found",
        "retryable": False, "retry_after_seconds": None,
    }}
    assert invalid["data"]["code"] == "invalid_request"
    assert "messages" in invalid["data"]["error"]
    assert after[-1]["event"] == "end"


def test_continue_without_a_conversation_is_invalid(harness: SimpleNamespace) -> None:
    with harness.client.websocket_connect("/api/v1/chat/ws", headers={"Authorization": "Bearer good"}) as ws:
        ws.send_json({"messages": [{"role": "user", "content": "go on"}], "continue_after_budget": True})
        refused = ws.receive_json()
    assert refused["data"]["code"] == "invalid_request"
    assert harness.contexts == []


def test_an_unauthenticated_handshake_gets_an_error_and_4401(harness: SimpleNamespace) -> None:
    with harness.client.websocket_connect("/api/v1/chat/ws") as ws:
        refused = ws.receive_json()
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert refused["data"]["code"] == "access_denied"
    assert closed.value.code == 4401


@pytest.mark.asyncio
async def test_a_turn_the_client_leaves_runs_on(harness: SimpleNamespace) -> None:
    """A dropped connection is not a stop: the turn finishes, its reply lands in the conversation, and
    the client reattaches through the task route or reads the history. Stop is the explicit cancel."""
    stack = stack_module.MotetStack(SimpleNamespace())
    frames = chat_api._turn_frames(stack, [], {}, None, harness.principal, source="ws")
    first = await frames.__anext__()
    await frames.aclose()
    assert first[0] == "task_created"
    assert first[1] == {"task_id": "task-9"}
    assert harness.cancels == []


@pytest.mark.asyncio
async def test_a_turn_that_reaches_end_is_not_cancelled(harness: SimpleNamespace) -> None:
    stack = stack_module.MotetStack(SimpleNamespace())
    names = [name async for name, _body, _entry_id in chat_api._turn_frames(stack, [], {}, None, harness.principal, source="x")]
    assert names == ["task_created", "turn", "token", "end"]
    assert harness.cancels == []
