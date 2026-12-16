"""
Motet - Memories API search routes and the "don't remember" clear (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    ``GET /api/v1/memories/facts/search`` and ``GET
    /api/v1/memories/conversations/search`` over HTTP against the in-memory
    stack of the recall experience test, with ``global_invoker`` replaced:
    ``execute_command`` runs the command body in process as the caller (the
    worker's envelope around it) or returns a canned envelope. A person
    gets their own facts and passages (with ``memory_id``, passages
    labelled you/agent, the date window their words named) and never
    another person's; a command that fails is a 503 with the memory product
    message and a dispatch that raises a 503 from the app's dispatch-error
    handler; an empty query and a request without a principal are refused.
    ``PUT /conversations/{id}/extraction`` with ``enabled=false`` deletes
    the conversation's exchange rows.

Dependencies:
    - tests.unit.interfaces.test_memory_facts_api: _Api (app, auth headers, stack wiring)
    - tests.unit.core.memory.test_memory_recall_experience: _World
    - motet.core.memory.conversation_search: write_exchange

Usage:
    pytest tests/unit/interfaces/test_memory_search_api.py -q

Notes:
    - The in-process run wraps the command body's return the way the
      decorator and the invoker do: ``{"status": "completed", "result":
      {"status": "success", "data": ...}}``.
"""

from __future__ import annotations

from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from motet.core.commands.builtin import memory as memory_commands
from motet.core.memory import conversation_search as cs
from tests.unit.core.memory.test_memory_recall_experience import _World
from tests.unit.interfaces.test_memory_facts_api import _Api


class _Invoker:
    """``global_invoker`` stand-in: the command body in process, a canned envelope, or a raise."""

    def __init__(self, world: _World) -> None:
        self.world = world
        self.commands: List[Any] = []
        self.canned: Any = None
        self.raises: Any = None

    def initialize(self) -> None:
        return None

    def execute_command(self, command: Any) -> Any:
        self.commands.append(command)
        if self.raises is not None:
            raise self.raises
        if self.canned is not None:
            return self.canned
        dc = command.distributed_context
        ctx = self.world.context(command.distributed_context.conversation_id or "api", project_id=dc.project_id,
                                 principal_id=dc.principal_id)
        name = command.get_command_type().split(".", 1)[1]
        body = getattr(memory_commands, name).__wrapped__
        with patch.object(memory_commands, "get_motet_context", return_value=ctx):
            try:
                data = body(command.data)
            except Exception as exc:  # noqa: BLE001 - the decorator's error envelope
                return {"status": "completed", "result": {"status": "error",
                                                          "error": {"message": str(exc), "type": type(exc).__name__}}}
        return {"status": "completed", "result": {"status": "success", "data": data}}


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any]) -> _Api:
    return _Api(_World(), monkeypatch, memory_records)


@pytest.fixture
def invoker(api: _Api, monkeypatch: pytest.MonkeyPatch) -> _Invoker:
    fake = _Invoker(api.world)
    # Patch the methods on the invoker object the route imports (another test may have cached it on the package).
    monkeypatch.setattr("motet.core.workers.global_invoker.initialize", fake.initialize)
    monkeypatch.setattr("motet.core.workers.global_invoker.execute_command", fake.execute_command)
    return fake


def _exchange(api: _Api, conversation_id: str, turn_id: str, user: str, agent: str, person: str = "ada") -> str:
    ctx = api.world.context(conversation_id, principal_id=person)
    return cs.write_exchange(api.world.manager, ctx, conversation_id=conversation_id, turn_id=turn_id,
                             user_text=user, agent_text=agent)


# --- facts ---


def test_fact_search_returns_the_persons_facts_with_scores(api: _Api, invoker: _Invoker) -> None:
    api.call("POST", "/facts", json={"text": "I am vegetarian"})
    api.call("POST", "/facts", person="grace", json={"text": "I am vegetarian too"})
    _exchange(api, "conv-a", "t1", "I am vegetarian, ideas?", "Try the vegetarian place.")

    response = api.call("GET", "/facts/search", params={"q": "vegetarian", "limit": 5})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["query"] == "vegetarian" and body["count"] == 1
    [hit] = body["hits"]
    assert hit["fact"]["text"] == "You are vegetarian" and 0 < hit["score"] <= 1
    [command] = invoker.commands
    assert command.get_command_type() == "core.memory_recall"
    assert (command.data.query, command.data.limit, command.data.include_superseded) == ("vegetarian", 5, False)
    assert command.distributed_context.principal_id == "ada"


def test_fact_search_can_include_replaced_facts(api: _Api, invoker: _Invoker) -> None:
    api.call("POST", "/facts", json={"text": "I live in Boston", "kind": "profile", "subject": "home city"})
    api.call("POST", "/facts", json={"text": "I live in Lisbon", "kind": "profile", "subject": "home city"})

    current = api.call("GET", "/facts/search", params={"q": "live in Boston Lisbon"}).json()
    every = api.call("GET", "/facts/search", params={"q": "live in Boston Lisbon",
                                                     "include_superseded": "true"}).json()

    assert [h["fact"]["text"] for h in current["hits"]] == ["You live in Lisbon"]
    assert sorted(h["fact"]["status"] for h in every["hits"]) == ["current", "superseded"]


# --- conversations ---


def test_conversation_search_returns_passages_with_their_ids(api: _Api, invoker: _Invoker) -> None:
    boat = _exchange(api, "conv-boat", "t1", "Should we buy the blue boat?", "The blue boat fits your budget.")
    _exchange(api, "conv-grace", "g1", "Should we buy the blue boat?", "Yes, the blue boat.", person="grace")

    response = api.call("GET", "/conversations/search", params={"q": "the blue boat today"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["query"] == "the blue boat today" and body["count"] == 1
    assert body["date_range"]["phrase"] == "today" and body["date_range"]["end"] is None
    [result] = body["results"]
    assert result["memory_id"] == boat and result["conversation_id"] == "conv-boat"
    assert [p["speaker"] for p in result["passages"]] == ["you", "agent"]
    assert "exchange" in result["via"] and result["date"] == result["at"][:10]
    [command] = invoker.commands
    assert command.get_command_type() == "core.conversation_search"
    assert command.data.include_current is True and command.data.limit == 5


def test_conversation_search_with_nothing_found_is_empty(api: _Api, invoker: _Invoker) -> None:
    body = api.call("GET", "/conversations/search", params={"q": "the blue boat"}).json()
    assert body == {"query": "the blue boat", "results": [], "count": 0, "date_range": None,
                    "older": {"available": False, "searched": False, "refused": None, "scanned": None,
                              "capped": None}}


@pytest.mark.parametrize("path", ["/facts/search", "/conversations/search"])
def test_a_failed_command_is_memory_unavailable(api: _Api, invoker: _Invoker, path: str) -> None:
    from motet.interfaces.api.v1.memories import MEMORY_UNAVAILABLE

    invoker.canned = {"status": "completed", "result": {"status": "error", "error": {
        "message": "index missing", "type": "SearchIndexNotProvisioned"}}}
    response = api.call("GET", path, params={"q": "boat"})
    assert response.status_code == 503 and response.json()["detail"] == MEMORY_UNAVAILABLE


@pytest.mark.parametrize("path", ["/facts/search", "/conversations/search"])
def test_a_dispatch_that_raises_is_a_503(api: _Api, invoker: _Invoker, path: str) -> None:
    from motet.core.commands.public_errors import CommandDispatchError

    invoker.raises = CommandDispatchError("no worker for tenant acme", code="no_worker_route")
    response = api.call("GET", path, params={"q": "boat"})
    # The app's dispatch-error handler answers: a product message, never the internal reason.
    assert response.status_code == 503 and "acme" not in response.text


@pytest.mark.parametrize("path", ["/facts/search", "/conversations/search"])
def test_the_query_is_required(api: _Api, invoker: _Invoker, path: str) -> None:
    assert api.call("GET", path).status_code == 422
    assert api.call("GET", path, params={"q": ""}).status_code == 422
    assert invoker.commands == []


@pytest.mark.parametrize("path", ["/facts/search", "/conversations/search"])
def test_search_needs_a_signed_in_person(api: _Api, invoker: _Invoker, monkeypatch: pytest.MonkeyPatch,
                                         path: str) -> None:
    import asyncio

    import httpx

    from motet.interfaces.http import create_app

    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "false")

    async def _go() -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://test") as c:
            return await c.get(f"/api/v1/memories{path}", params={"q": "boat"})

    assert asyncio.run(_go()).status_code in (401, 403)
    assert invoker.commands == []


# --- "don't remember this chat" ---


def test_switching_a_conversation_off_deletes_its_exchanges(api: _Api) -> None:
    from motet.core.conversations.registry import register_or_touch_conversation_sync

    with patch("motet.core.workers.core_events.publish_core_event"):
        register_or_touch_conversation_sync("default", "acme", "ada", "conv-1", title="Chat")
    gone = _exchange(api, "conv-1", "t1", "Blue boat?", "The blue boat.")
    kept = _exchange(api, "conv-2", "t1", "Red boat?", "The red boat.")

    response = api.call("PUT", "/conversations/conv-1/extraction", json={"enabled": False})

    assert response.status_code == 200, response.text
    kv = api.world.manager._scoped_kv_store(api.world.context("conv-x"))
    assert kv.get(gone) is None and gone not in api.world.vector.rows
    assert kv.get(kept) is not None and kept in api.world.vector.rows
    # Turning it back on deletes nothing.
    assert api.call("PUT", "/conversations/conv-2/extraction", json={"enabled": True}).status_code == 200
    assert kv.get(kept) is not None
