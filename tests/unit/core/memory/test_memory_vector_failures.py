"""
Motet - Memory Vector Failure Tests (manager, turn context)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-20

Description:
    A failed vector search is an error at every layer above the store:
    ``MemoryManager.hybrid_retrieve`` raises when its vector half fails; the
    turn's memory recall stage logs the failure and records it in
    ``context_info``. Vector memory on but broken (the stack's
    ``vector_error``) raises ``VectorMemoryBroken`` from a vector recall and
    a forget; vector memory off (no ``vector_error``) recalls from KV. An
    empty query lists the newest facts and never queries the vector store.

Dependencies:
    - pytest, unittest.mock
    - motet.core.memory.manager: MemoryManager
    - motet.core.orchestration.context.memory_context: MemoryRecallProvider

Usage:
    pytest tests/unit/core/memory/test_memory_vector_failures.py -q

Notes:
    - The stack is a SimpleNamespace with an in-memory KV store (empty
      unless a test seeds facts), so only the vector half can return
      anything in the failure tests.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import MagicMock, patch

import pytest

from motet.core.distributed.search_errors import SearchIndexNotProvisioned
from motet.core.memory.inmemory import InMemoryStore
from motet.core.memory.manager import MemoryManager, VectorMemoryBroken
from motet.core.orchestration.context.memory_context import MemoryRecallProvider
from motet.core.orchestration.context.types import ContextPipelineState
from motet.core.types import FactRecord, FactSource, MemoryItem, Message

pytestmark = pytest.mark.unit


class _FailingVector:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def query(self, *args: Any, **kwargs: Any) -> List[Any]:
        raise self.error

    def delete_ids(self, *args: Any, **kwargs: Any) -> int:
        raise self.error


def _stack(vector: Any, vector_error: Any = None) -> SimpleNamespace:
    return SimpleNamespace(
        config=SimpleNamespace(
            memory_agent_scope_mode="prefer",
            memory_agent_tag_prefix="agent:",
        ),
        memory=InMemoryStore(),
        vector=vector,
        vector_error=vector_error,
    )


def _manager(error: Exception) -> MemoryManager:
    return MemoryManager(_stack(_FailingVector(error)))


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(
        project_id="default",
        tenant_id="acme",
        principal_id="principal-1",
        conversation_id="conv-1",
        metadata={},
    )


@pytest.mark.parametrize("error", [
    SearchIndexNotProvisioned("Memory vector index imf_memory_vectors_idx:acme does not exist"),
    ConnectionError("Connection reset by peer"),
])
def test_hybrid_retrieve_raises_when_the_vector_search_fails(error: Exception) -> None:
    manager = _manager(error)
    with patch("motet.core.memory.manager.logger") as log:
        with pytest.raises(type(error)):
            manager.hybrid_retrieve("what did we decide", include_recent=False, motet_context=_ctx())
    args, kwargs = log.error.call_args
    assert args[0] == "memory_hybrid_retrieve_vector_failed"
    assert kwargs["tenant_id"] == "acme"


def test_turn_memory_stage_logs_and_records_a_recall_failure() -> None:
    error = SearchIndexNotProvisioned("Memory vector index imf_memory_vectors_idx:acme does not exist")
    memory = MagicMock()
    memory.recall_for_turn.side_effect = error
    motet = SimpleNamespace(memory=memory, conversation_id="conv-1", tenant_id="acme")
    logger = MagicMock()

    out = MemoryRecallProvider().apply(
        ContextPipelineState(messages=[Message(role="user", content="what did we decide")]),
        data=SimpleNamespace(include_memory_recall=True),
        motet=motet,
        logger=logger,
    )

    assert out.context_info["memory_error"] == str(error)
    assert out.context_info["memory_error_type"] == "SearchIndexNotProvisioned"
    args, kwargs = logger.error.call_args
    assert args[0] == "memory_recall_context_failed"
    assert kwargs["tenant_id"] == "acme"
    assert kwargs["conversation_id"] == "conv-1"


def _seed_facts(manager: MemoryManager, *texts: str) -> List[str]:
    """Principal facts, oldest first, written straight to KV."""
    base = datetime(2026, 9, 1, tzinfo=timezone.utc)
    ids = []
    for i, text in enumerate(texts):
        item = MemoryItem(id=f"f{i}", type="fact", content=text, tenant_id="acme", project_id="default",
                          principal_id="principal-1", scope_type="principal", scope_id="principal-1",
                          created_at=base + timedelta(days=i),
                          fact=FactRecord(source=FactSource.USER_STATED, valid_from=base + timedelta(days=i)))
        manager._stack.memory.upsert(item)
        ids.append(item.id)
    return ids


def test_an_empty_query_lists_the_newest_facts_without_a_vector_search() -> None:
    manager = _manager(ConnectionError("Connection reset by peer"))
    ids = _seed_facts(manager, "You live in Lisbon", "You keep bees", "You play chess")

    items = manager.hybrid_retrieve("", limit=2, motet_context=_ctx())
    assert [i.id for i in items] == [ids[2], ids[1]]
    assert [i.id for i in manager.hybrid_retrieve("   ", limit=10, motet_context=_ctx())] == list(reversed(ids))


def test_vector_memory_on_but_broken_raises_from_recall_and_forget() -> None:
    manager = MemoryManager(_stack(None, vector_error="ConnectionError: valkey down"))
    ids = _seed_facts(manager, "You live in Lisbon")

    with patch("motet.core.memory.manager.logger") as log:
        with pytest.raises(VectorMemoryBroken, match="valkey down"):
            manager.hybrid_retrieve("where do I live", motet_context=_ctx())
    assert log.error.call_args[0][0] == "memory_vector_store_broken"
    with pytest.raises(VectorMemoryBroken):
        manager.forget(memory_ids=ids, motet_context=_ctx())
    assert manager._stack.memory.get(ids[0]) is not None
    # The newest facts need no vector search.
    assert [i.id for i in manager.hybrid_retrieve("", motet_context=_ctx())] == ids


def test_vector_memory_off_recalls_and_forgets_from_kv() -> None:
    manager = MemoryManager(_stack(None, vector_error=None))
    ids = _seed_facts(manager, "You live in Lisbon")

    assert [i.id for i in manager.hybrid_retrieve("where do I live in Lisbon", motet_context=_ctx())] == ids
    assert manager.forget(memory_ids=ids, motet_context=_ctx())["deleted"] == 1
