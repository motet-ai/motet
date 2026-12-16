"""
Motet - Tests: a conversation is read in pages

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    ``conversation_get`` and ``GET /api/v1/conversations/{id}`` return one
    page of a conversation's turns, newest page first, read from its turns
    index (``RedisStore.turns_page``): the newest ``page_size`` turns (50
    unless set), or with ``cursor`` the turns before the page that returned
    it, and ``next_cursor`` for the page before (None at the conversation's
    start). Walking the pages returns every turn once, in order, however
    many tool rows the conversation holds. A page never starts on a
    sub-agent's row: it reads back to its turn's own row. A cursor no page
    returned is refused (422 on the API). An admin's open and export read
    every page.

Dependencies:
    - tests.fixtures.memory_redis: the Valkey stand-in
    - motet.core.memory.redis_store: the turns index under test
    - motet.core.commands.builtin.conversation: conversation_get
    - motet.interfaces.api.v1.conversations: the HTTP route and the admin read

Usage:
    pytest tests/unit/core/test_conversation_pages.py -q
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.commands.builtin import conversation as conversation_module
from motet.core.commands.builtin.conversation import conversation_get
from motet.core.commands.command_data_classes import GetConversationData
from motet.core.conversations.transcript_codec import build_transcript_items_for_turn, serialize_transcript_items
from motet.core.memory.redis_store import TRANSCRIPT_TYPE, RedisStore
from motet.core.types import MemoryItem, MemoryScopeType, Message, Principal
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

TENANT, PROJECT, CID = "acme", "default", "c1"


class _Seal:
    def seal_json(self, *, key: str, payload: Any, isolation: Any, context: str) -> Dict[str, str]:
        return {"_envelope": json.dumps(payload, sort_keys=True), "tenant_id": isolation.tenant_id,
                "project_id": isolation.project_id or ""}

    def decrypt_json(self, *, key: str, data: Dict[Any, Any], isolation: Any, context: str) -> Any:
        return json.loads(data["_envelope"] if "_envelope" in data else data[b"_envelope"])


def _store() -> RedisStore:
    redis = MemoryRedis()
    store = RedisStore(redis, project_id=PROJECT, tenant_id=TENANT, encryption_service=KeyService())
    store._r = redis
    store._encrypted_store = _Seal()
    return store


def _upsert(store: RedisStore, item_id: str, kind: str, at: int, metadata: Dict[str, Any]) -> None:
    store.upsert(MemoryItem(id=item_id, content="x", type=kind, tenant_id=TENANT, project_id=PROJECT,
                            principal_id="ada", conversation_id=CID,
                            scope_type=MemoryScopeType.CONVERSATION.value,
                            created_at=datetime.fromtimestamp(1_800_000_000 + at, tz=timezone.utc),
                            metadata=metadata))


def _turn(store: RedisStore, sequence: int, *, user: Optional[str] = None, reply: str = "",
          agent_id: str = "core.default", root_turn: Optional[bool] = None) -> None:
    messages = [Message(role="user", content=user)] if user is not None else []
    metadata: Dict[str, Any] = {
        "sequence": sequence, "agent_id": agent_id, "conversation_id": CID,
        "items": serialize_transcript_items(build_transcript_items_for_turn(
            messages, [], assistant_response=reply, agent_id=agent_id)),
    }
    if root_turn is not None:
        metadata["root_turn"] = root_turn
    _upsert(store, f"turn-{sequence:04d}", TRANSCRIPT_TYPE, sequence * 10, metadata)


class _Memory:
    """``motet.memory`` over the store: the page read and the conversation's summary."""

    def __init__(self, store: RedisStore) -> None:
        self.store = store
        self.reads: List[Optional[int]] = []

    def conversation_turns_page(self, *, conversation_id: str, before: Optional[int], count: int,
                                motet_context: Any = None) -> Any:
        self.reads.append(before)
        return self.store.turns_page(conversation_id, before, count)

    def conversation_summary(self, conversation_id: str, **_k: Any) -> None:
        return None


@pytest.fixture(autouse=True)
def _caller_owns_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conversation_module, "authorize_conversation_access_sync",
                        lambda **kwargs: kwargs.get("principal_id"))


def _get(memory: _Memory, cursor: Optional[str] = None, page_size: int = 50) -> Dict[str, Any]:
    fake_motet = SimpleNamespace(project_id=PROJECT, tenant_id=TENANT, principal_id="ada", conversation_id=CID,
                                 memory=memory, stack=None)
    with patch("motet.core.commands.builtin.conversation.get_motet_context", return_value=fake_motet):
        return conversation_get.__wrapped__(GetConversationData(conversation_id=CID, cursor=cursor,
                                                                page_size=page_size))


def test_a_page_is_the_newest_turns_below_the_cursor_whatever_else_the_conversation_holds() -> None:
    store = _store()
    for n in range(1, 31):
        for t in range(5):
            _upsert(store, f"tool-{n}-{t}", "tool_invocation", n * 10 - 5 + t, {})
        _turn(store, n, user=f"question {n}", reply=f"answer {n}")
    rows, more = store.turns_page(CID, None, 12)
    assert [r.metadata["sequence"] for r in rows] == list(range(19, 31)) and more  # oldest first
    rows, more = store.turns_page(CID, 19, 12)
    assert [r.metadata["sequence"] for r in rows] == list(range(7, 19)) and more
    rows, more = store.turns_page(CID, 7, 12)
    assert [r.metadata["sequence"] for r in rows] == list(range(1, 7)) and not more
    assert store.turns_page(CID, 1, 12) == ([], False)


def test_walking_the_pages_returns_every_turn_once_in_order() -> None:
    store = _store()
    for n in range(1, 121):
        _turn(store, n, user=f"question {n}", reply=f"answer {n}")
    memory = _Memory(store)

    first = _get(memory)
    assert first["next_cursor"] == "71"
    assert [h["content"] for h in first["history"]][:2] == ["question 71", "answer 71"]
    assert first["history"][-1]["content"] == "answer 120"

    seen: List[str] = []
    cursor: Optional[str] = None
    pages = 0
    while True:
        page = _get(memory, cursor)
        seen = [h["content"] for h in page["history"]] + seen
        pages += 1
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert pages == 3
    assert seen == [text for n in range(1, 121) for text in (f"question {n}", f"answer {n}")]
    assert memory.reads == [None, None, 71, 21]


def test_the_page_size_is_the_callers_and_the_last_page_has_no_cursor() -> None:
    store = _store()
    for n in range(1, 8):
        _turn(store, n, user=f"q{n}", reply=f"a{n}")
    memory = _Memory(store)
    page = _get(memory, page_size=3)
    assert [h["content"] for h in page["history"] if h["role"] == "user"] == ["q5", "q6", "q7"]
    assert page["next_cursor"] == "5"
    whole = _get(memory, page_size=200)
    assert len(whole["history"]) == 14 and whole["next_cursor"] is None


def test_a_page_never_starts_on_a_sub_agents_row() -> None:
    store = _store()
    for n in range(1, 11):
        _turn(store, n, user=f"q{n}", reply=f"a{n}")
    # Turn 11 asked a panel: its own row, then two panel agents' rows after it.
    _turn(store, 11, user="Should we launch?", reply="Synthesis", root_turn=True)
    _turn(store, 12, reply="Optimist", agent_id="expert-panel.optimist", root_turn=False)
    _turn(store, 13, reply="Skeptic", agent_id="expert-panel.skeptic", root_turn=False)
    _turn(store, 14, user="q14", reply="a14")
    memory = _Memory(store)

    page = _get(memory, page_size=3)  # turns 12-14 would start on the optimist's row
    contents = [h["content"] for h in page["history"]]
    assert contents == ["Should we launch?", "Optimist", "Skeptic", "Synthesis", "q14", "a14"]
    assert page["next_cursor"] == "11"
    older = _get(memory, cursor=page["next_cursor"], page_size=3)
    assert [h["content"] for h in older["history"] if h["role"] == "user"] == ["q8", "q9", "q10"]


def test_a_cursor_no_page_returned_is_refused() -> None:
    with pytest.raises(ValueError):
        _get(_Memory(_store()), cursor="turn-12")


def _client(monkeypatch: pytest.MonkeyPatch, calls: List[Dict[str, Any]]) -> TestClient:
    import motet.interfaces.api.v1.conversations as conversations
    from motet.interfaces.api.shared.auth import get_current_principal

    pages = {None: (["a2", "a3"], "2"), "2": (["a1"], None)}

    async def _run(command: Any, *, operation: str, conversation_id: str = "") -> Dict[str, Any]:
        data = command.data
        calls.append({"cursor": data.cursor, "page_size": data.page_size, "operation": operation})
        texts, next_cursor = pages[data.cursor]
        return {"conversation_id": conversation_id, "next_cursor": next_cursor, "counts": {"memory": 0},
                "history": [{"role": "assistant", "content": t, "created_at": "2026-12-05T00:00:00+00:00"}
                            for t in texts]}

    monkeypatch.setattr(conversations, "_run_conversation_command", _run)
    monkeypatch.setattr(conversations, "_conversation_priced_cost", lambda *_a: None)
    app = FastAPI()
    app.include_router(conversations.router)
    app.dependency_overrides[get_current_principal] = lambda: Principal(id="ada", roles=["user"], tenant_id=TENANT)
    return TestClient(app)


def test_the_api_passes_the_cursor_and_returns_the_next_one(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[Dict[str, Any]] = []
    client = _client(monkeypatch, calls)
    newest = client.get(f"/api/v1/conversations/{CID}")
    assert newest.status_code == 200, newest.text
    assert newest.json()["next_cursor"] == "2" and [h["content"] for h in newest.json()["history"]] == ["a2", "a3"]
    older = client.get(f"/api/v1/conversations/{CID}", params={"cursor": "2", "page_size": 20})
    assert older.json()["next_cursor"] is None
    assert calls == [{"cursor": None, "page_size": 50, "operation": "get_conversation"},
                     {"cursor": "2", "page_size": 20, "operation": "get_conversation"}]
    assert client.get(f"/api/v1/conversations/{CID}", params={"cursor": "abc"}).status_code == 422
    assert client.get(f"/api/v1/conversations/{CID}", params={"page_size": 500}).status_code == 422
    assert len(calls) == 2  # a refused cursor or size dispatches nothing


@pytest.mark.asyncio
async def test_an_admin_read_holds_every_page(monkeypatch: pytest.MonkeyPatch) -> None:
    import motet.interfaces.api.v1.conversations as conversations

    calls: List[Dict[str, Any]] = []
    _client(monkeypatch, calls)
    detail = await conversations._conversation_detail(CID, project_id=PROJECT, tenant_id=TENANT,
                                                       principal_id="ada", operation="x",
                                                       page_size=conversations.MAX_PAGE_TURNS)
    assert detail.next_cursor == "2"

    async def _admin_read(*_a: Any) -> Any:
        return TENANT, PROJECT, "ada", "case"

    monkeypatch.setattr(conversations, "_admin_read", _admin_read)
    monkeypatch.setattr("motet.core.conversations.registry.get_conversation_sync", lambda *_a: {"title": "t"})
    calls.clear()
    opened = await conversations._admin_conversation(CID, Principal(id="root", roles=[], tenant_id=TENANT),
                                                     None, "reason", "api.conversation_view")
    assert [h.content for h in opened.conversation.history] == ["a1", "a2", "a3"]
    assert opened.conversation.next_cursor is None
    assert [c["cursor"] for c in calls] == [None, "2"]
