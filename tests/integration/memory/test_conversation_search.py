"""
Motet - Conversation search on Valkey Search (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-19

Description:
    ``core.conversation_search`` against the Docker test stack's Valkey with
    Valkey Search, each test in a fresh tenant:

    - exchange rows (written by ``core.memory_index_exchange``'s body) are
      found by meaning and by a detail, with passages labelled ``you`` and
      ``agent``, and never returned by long-term fact recall (with or
      without superseded facts) or the turn's facts block;
    - the KNN's ``@at`` NUMERIC filter keeps a date window ("last week",
      or a caller's ``since`` / ``until``) on the server, and
      ``@memory_type`` keeps facts out;
    - another person's and another project's exchanges never come back;
    - turning "don't remember this chat" off deletes the conversation's
      exchange rows and their vectors;
    - the vector rows hold no text: a scan of the tenant's keys and change
      log finds none of the exchange's words.

Dependencies:
    - tests.integration.memory.test_memory_recall_experience: the world (RedisStore and
      ValkeyVectorStore on the stack's Valkey, a hashed-bag embedding)
    - motet.core.commands.builtin.memory_extraction: ``index_exchange``
    - motet.core.memory.conversation_search: the search

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm --no-deps test-runner \\
        pytest tests/integration/memory/test_conversation_search.py -q
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
from unittest.mock import patch

import pytest

from motet.core.commands.command_data_classes import MemoryIndexExchangeData
from tests.integration.memory.test_memory_recall_experience import _World

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]

ON = type("Policy", (), {"memory": True})()
NOW = datetime.now(timezone.utc)


def _index(world: _World, ctx: Any, user: str, agent: str, *, turn: str, at: Optional[float] = None) -> str:
    from motet.core.commands.builtin import memory_extraction as cmd

    ctx.task_id = turn
    with patch.object(cmd, "_policy", return_value=ON), patch.object(cmd, "_conversation_allows", return_value=True), \
            patch.object(cmd, "_manager", return_value=world.manager):
        out = cmd.index_exchange(ctx, MemoryIndexExchangeData(user_texts=[user], agent_text=agent, turn_id=turn, at=at))
    assert out["outcome"] == "stored", out
    return out["memory_id"]


def _search(world: _World, ctx: Any, question: str, **kw: Any) -> Dict[str, Any]:
    with patch("motet.core.memory.conversation_search._title", return_value=None):
        return world.manager.search_conversations(question, motet_context=ctx, **kw)


@pytest.mark.integration
def test_exchanges_are_searched_by_meaning_and_detail_and_never_recalled_as_facts() -> None:
    world = _World(f"cs-{uuid.uuid4().hex[:8]}")
    boat = world.context("conv-boat")
    _index(world, boat, "Should we buy the blue sailboat or the red motorboat?",
           "Let's go with the blue sailboat: it is cheaper to run and fits the marina berth.", turn="t-boat")
    trip = world.context("conv-trip")
    _index(world, trip, "Book the train to Porto for Friday", "Booked: Alfa Pendular, coach 4 seat 21.", turn="t-trip")

    other_person = world.context("conv-g", principal_id="grace")
    _index(world, other_person, "Should we buy the blue sailboat?", "Grace, the blue sailboat it is.", turn="t-g")
    staging = world.context("conv-s", project_id="staging")
    _index(world, staging, "Which sailboat did we choose?", "The blue sailboat.", turn="t-s")

    ask = world.context("conv-now")
    found = _search(world, ask, "What did we decide about the sailboat?")
    assert [r["conversation_id"] for r in found["results"]][:1] == ["conv-boat"]
    speakers = {p["speaker"]: p["text"] for p in found["results"][0]["passages"]}
    assert "blue sailboat" in speakers["agent"] and "sailboat" in speakers["you"]
    assert all(r["conversation_id"] in ("conv-boat", "conv-trip") for r in found["results"])

    seat = _search(world, ask, "which seat did you book on the train?")
    assert seat["results"] and seat["results"][0]["conversation_id"] == "conv-trip"
    assert "seat 21" in " ".join(p["text"] for p in seat["results"][0]["passages"])

    assert world.manager.hybrid_retrieve("blue sailboat", motet_context=ask) == []
    assert world.manager.hybrid_retrieve("blue sailboat", motet_context=ask, current_only=False) == []
    assert world.injected(ask, "Which sailboat did we pick?") is None

    from tests.fixtures.plaintext_scan import plaintext_hits

    assert plaintext_hits(world.vector._redis, world.tenant, "marina") == []


@pytest.mark.integration
def test_a_date_window_is_filtered_on_the_server() -> None:
    world = _World(f"csd-{uuid.uuid4().hex[:8]}")
    ctx = world.context("conv-old")
    long_ago = (NOW - timedelta(days=60)).timestamp()
    _index(world, ctx, "What budget did we set for the kitchen?", "We set the kitchen budget at 12,000 euros.",
           turn="t-old", at=long_ago)
    recent = world.context("conv-new")
    _index(world, recent, "What budget did we set for the kitchen now?", "The kitchen budget is 15,000 euros.",
           turn="t-new", at=(NOW - timedelta(days=1)).timestamp())

    ask = world.context("conv-ask")
    window = _search(world, ask, "what did we decide about the kitchen budget in the last 7 days?")
    assert window["date_range"] is not None
    assert [r["conversation_id"] for r in window["results"]] == ["conv-new"]
    everything = _search(world, ask, "what did we decide about the kitchen budget?")
    assert {r["conversation_id"] for r in everything["results"]} == {"conv-old", "conv-new"}
    bounded = _search(world, ask, "the kitchen budget", since=NOW - timedelta(days=90),
                      until=NOW - timedelta(days=30))
    assert [r["conversation_id"] for r in bounded["results"]] == ["conv-old"]

    hits = world.vector.query("kitchen budget", top_k=10, tenant_id=world.tenant, principal_id="ada",
                              project_id="default", memory_types=["exchange"],
                              at_from=(NOW - timedelta(days=7)).timestamp())
    assert [h.conversation_id for h in hits] == ["conv-new"] and hits[0].metadata["at"] > long_ago


@pytest.mark.integration
def test_dont_remember_this_chat_removes_its_exchange_rows() -> None:
    world = _World(f"csr-{uuid.uuid4().hex[:8]}")
    ctx = world.context("conv-secret")
    row_id = _index(world, ctx, "My surprise party plans for Maya", "Keep it at the boathouse on the 14th.", turn="t-1")
    ask = world.context("conv-ask")
    assert _search(world, ask, "surprise party plans")["results"]

    assert world.manager.clear_conversation_search_rows(conversation_id="conv-secret", motet_context=ask) == 1
    assert world.manager._scoped_kv_store(ask).get(row_id) is None
    raw = world.vector._portal_call(lambda c: c.hgetall(world.vector._hash_key(row_id, world.tenant)))
    assert not raw
    assert _search(world, ask, "surprise party plans")["results"] == []
