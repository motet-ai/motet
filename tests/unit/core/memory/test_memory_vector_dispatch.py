"""
Motet - Memory store write path tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-20

Description:
    ``store_memory`` writes KV first and queues ``core.memory_vector_index``
    for a long-term row (never an inline ``vector.add``). A failed KV write
    or a row that cannot be queued raises; an episode is never long-term;
    a principal fact carries no conversation tag or id (only
    ``source_conversation_id``). With
    vector memory off (no vector store, no ``vector_error``) a long-term row
    is stored in KV only; with vector memory on but broken
    (``vector_error``) a long-term row raises ``VectorMemoryBroken`` and
    nothing is written. A principal fact is written to the person ("The
    user lives in Lisbon" -> "You live in Lisbon"); a project (global)
    fact and a conversation row keep their text.

Dependencies:
    - motet.core.memory.manager: MemoryManager
    - motet.core.memory.inmemory: InMemoryStore as the KV store

Usage:
    pytest tests/unit/core/memory/test_memory_vector_dispatch.py -q

Notes:
    - The command context's ``dispatch`` is a mock.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from motet.core.memory.manager import MemoryManager


def test_store_memory_dispatches_skips_sync_vector_add() -> None:
    """Async path: vector.add is never called; dispatch only."""
    mock_stack = MagicMock()
    mock_stack.config.memory_short_term_tag = "stm"
    mock_stack.config.enable_vector_memory = True
    mock_stack.vector = MagicMock()
    mock_stack.vector_error = None

    identity = SimpleNamespace(project_id="m1", tenant_id="t1", principal_id="p1", conversation_id=None)
    mem = MagicMock()
    mem.upsert = MagicMock()

    mgr = MemoryManager(mock_stack)
    with patch.object(mgr, "_scoped_kv_store", return_value=mem), patch.object(
        mgr, "_resolve_identity_context", return_value=identity
    ), patch.object(mgr, "_dispatch_vector_index", return_value=None):
        out = mgr.store_memory(
            content="hello",
            type="note",
            metadata={},
            long_term=True,
            motet_context=identity,
        )

    assert "vector_pending" in out["stored_in"]
    mock_stack.vector.add.assert_not_called()


def _manager_with(kv, *, vector=None, context=None, vector_error=None) -> MemoryManager:
    stack = SimpleNamespace(config=None, memory=kv, vector=vector, vector_error=vector_error)
    mgr = MemoryManager(stack)
    mgr._get_motet_context_best_effort = lambda: context
    return mgr


def _identity(conversation_id="conv-1"):
    return SimpleNamespace(project_id="m1", tenant_id="t1", principal_id="p1",
                           conversation_id=conversation_id, metadata={})


def test_a_failed_kv_write_raises() -> None:
    kv = MagicMock()
    kv.upsert.side_effect = ConnectionError("gateway refused")
    with patch.object(MemoryManager, "_scoped_kv_store", return_value=kv):
        mgr = _manager_with(kv)
        try:
            mgr.store_memory(content="x", type="note", motet_context=_identity())
        except ConnectionError:
            pass
        else:  # pragma: no cover - the assertion
            raise AssertionError("a failed KV write must raise")


def test_a_long_term_row_that_cannot_be_queued_raises() -> None:
    """No command context to dispatch core.memory_vector_index: the row would never be searchable."""
    from motet.core.memory.inmemory import InMemoryStore
    import pytest

    store = InMemoryStore()
    with patch.object(MemoryManager, "_scoped_kv_store", return_value=store):
        mgr = _manager_with(store, vector=MagicMock(), context=None)
        with pytest.raises(RuntimeError, match="no command context"):
            mgr.store_memory(content="I'm vegetarian", type="note", long_term=True, motet_context=_identity())

        failing = SimpleNamespace(dispatch=MagicMock(side_effect=RuntimeError("broker down")))
        mgr = _manager_with(store, vector=MagicMock(), context=failing)
        with pytest.raises(RuntimeError, match="broker down"):
            mgr.store_memory(content="I'm vegetarian", type="note", long_term=True, motet_context=_identity())


def test_an_episode_is_never_long_term() -> None:
    import pytest
    from motet.core.memory.inmemory import InMemoryStore

    store = InMemoryStore()
    mgr = _manager_with(store, vector=MagicMock(), context=SimpleNamespace(dispatch=MagicMock()))
    with patch.object(MemoryManager, "_scoped_kv_store", return_value=store):
        for mtype in ("assistant_response", "conversation_transcript", "tool_invocation", "user_message"):
            with pytest.raises(ValueError, match="never indexed"):
                mgr.store_memory(content="x", type=mtype, long_term=True, motet_context=_identity())
        out = mgr.store_memory(content="the reply", type="assistant_response", motet_context=_identity())
    row = store.get(out["id"])
    assert out["stored_in"] == ["memory"]
    assert row.scope_type == "conversation" and "conversation:conv-1" in row.tags


def test_a_principal_fact_is_not_scoped_to_its_conversation() -> None:
    """Scope is the principal; the conversation it was stored in is provenance only."""
    from motet.core.memory.inmemory import InMemoryStore
    from motet.core.types import MemoryScopeType

    store = InMemoryStore()
    ctx = SimpleNamespace(dispatch=MagicMock())
    mgr = _manager_with(store, vector=MagicMock(), context=ctx)
    with patch.object(MemoryManager, "_scoped_kv_store", return_value=store):
        out = mgr.store_memory(content="I'm vegetarian", type="user_preference",
                               long_term=True, scope=MemoryScopeType.PRINCIPAL, motet_context=_identity())
    row = store.get(out["id"])
    assert row.scope_type == "principal" and row.scope_id == "p1"
    assert row.conversation_id is None
    assert not [t for t in row.tags if t.startswith("conversation:")]
    assert row.metadata["source_conversation_id"] == "conv-1"
    assert out["stored_in"] == ["memory", "vector_pending"]
    ctx.dispatch.assert_called_once()



def test_vector_memory_off_stores_a_long_term_row_in_kv_only() -> None:
    from motet.core.memory.inmemory import InMemoryStore
    from motet.core.types import MemoryScopeType

    store = InMemoryStore()
    ctx = SimpleNamespace(dispatch=MagicMock())
    mgr = _manager_with(store, vector=None, context=ctx, vector_error=None)
    with patch.object(MemoryManager, "_scoped_kv_store", return_value=store):
        out = mgr.store_memory(content="You keep bees", type="fact", long_term=True,
                               scope=MemoryScopeType.PRINCIPAL, motet_context=_identity())
    assert out["stored_in"] == ["memory"]
    assert store.get(out["id"]).fact is not None
    ctx.dispatch.assert_not_called()


def test_vector_memory_on_but_broken_refuses_a_long_term_row() -> None:
    import pytest
    from motet.core.memory.inmemory import InMemoryStore
    from motet.core.memory.manager import VectorMemoryBroken
    from motet.core.types import MemoryScopeType

    store = InMemoryStore()
    ctx = SimpleNamespace(dispatch=MagicMock())
    mgr = _manager_with(store, vector=None, context=ctx, vector_error="ConnectionError: valkey down")
    with patch.object(MemoryManager, "_scoped_kv_store", return_value=store):
        with pytest.raises(VectorMemoryBroken, match="valkey down"):
            mgr.store_memory(content="You keep bees", type="fact", long_term=True,
                             scope=MemoryScopeType.PRINCIPAL, motet_context=_identity())
        assert store.all() == []
        # A conversation row never needs the vector store.
        out = mgr.store_memory(content="a note", type="note", motet_context=_identity())
    assert out["stored_in"] == ["memory"]
    ctx.dispatch.assert_not_called()


def test_a_principal_fact_is_written_to_the_person_and_a_project_fact_is_not() -> None:
    from motet.core.memory.inmemory import InMemoryStore
    from motet.core.types import MemoryScopeType

    store = InMemoryStore()
    mgr = _manager_with(store, context=SimpleNamespace(dispatch=MagicMock()))
    with patch.object(MemoryManager, "_scoped_kv_store", return_value=store):
        mine = mgr.store_memory(content="The user lives in Lisbon", type="fact", long_term=True,
                                scope=MemoryScopeType.PRINCIPAL, motet_context=_identity())
        theirs = mgr.store_memory(content="The user's dog is called Rex", type="fact", long_term=True,
                                  scope=MemoryScopeType.PRINCIPAL, motet_context=_identity())
        project = mgr.store_memory(content="The user base is mostly in Europe", type="fact", long_term=True,
                                   scope=MemoryScopeType.GLOBAL, motet_context=_identity())
        note = mgr.store_memory(content="The user asked about trains", type="note", motet_context=_identity())
    assert store.get(mine["id"]).content == "You live in Lisbon"
    assert store.get(theirs["id"]).content == "Your dog is called Rex"
    assert store.get(project["id"]).content == "The user base is mostly in Europe"
    assert store.get(note["id"]).content == "The user asked about trains"
