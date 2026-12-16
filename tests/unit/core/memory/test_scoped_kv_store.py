"""
Motet - Scoped Memory Store Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-10

Description:
    Unit tests for MemoryManager._scoped_kv_store and InMemoryStore conversation
    lookup. Workers boot without a process tenant; the stack must still expose
    a Redis-backed store so conversation_get can replay Chat Explorer history.

Dependencies:
    - motet.core.memory.manager.MemoryManager
    - motet.core.memory.inmemory.InMemoryStore
    - motet.core.memory.redis_store.RedisStore

Usage:
    pytest tests/unit/core/memory/test_scoped_kv_store.py -q

Notes:
    - Rebuild path is used when stack.memory is InMemoryStore but Config asks
      for the redis backend.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from motet.core.memory.inmemory import InMemoryStore
from motet.core.memory.manager import MemoryManager
from motet.core.memory.redis_store import RedisStore
from motet.core.types import MemoryItem


def _identity(*, project_id: str = "default", tenant_id: str = "acme") -> SimpleNamespace:
    return SimpleNamespace(
        project_id=project_id,
        tenant_id=tenant_id,
        principal_id="user-1",
        conversation_id="conv-1",
        agent_id="core.default",
    )


def test_scoped_kv_store_rebuilds_redis_when_stack_is_inmemory() -> None:
    cfg = SimpleNamespace(memory_backend="redis", redis_url="redis://localhost:6379/1")
    stack = SimpleNamespace(memory=InMemoryStore(), config=cfg)
    manager = MemoryManager(stack)
    fake_client = MagicMock()

    with patch(
        "motet.core.distributed.redis_manager.get_redis_manager"
    ) as get_manager:
        get_manager.return_value.get_sync_binary_client.return_value = fake_client
        store = manager._scoped_kv_store(_identity())

    assert isinstance(store, RedisStore)
    assert store._tenant_id == "acme"
    assert store._project_id == "default"


def test_scoped_kv_store_rescopes_existing_redis_store() -> None:
    template = RedisStore(
        redis_client=MagicMock(),
        project_id="default",
        tenant_id="_stack",
    )
    stack = SimpleNamespace(memory=template, config=SimpleNamespace())
    manager = MemoryManager(stack)

    store = manager._scoped_kv_store(_identity(tenant_id="acme", project_id="prod"))

    assert isinstance(store, RedisStore)
    assert store is not template
    assert store._tenant_id == "acme"
    assert store._project_id == "prod"


def test_inmemory_by_conversation_filters_and_counts() -> None:
    store = InMemoryStore()
    now = datetime.now(timezone.utc)
    store.upsert(
        MemoryItem(
            id="a",
            type="conversation_transcript",
            content="hello",
            conversation_id="conv-1",
            created_at=now,
        )
    )
    store.upsert(
        MemoryItem(
            id="b",
            type="note",
            content="other",
            conversation_id="conv-2",
            created_at=now,
        )
    )

    rows = store.by_conversation("conv-1", types=["conversation_transcript"])
    assert [item.id for item in rows] == ["a"]
    assert store.conversation_index_count("conv-1") == 1
    assert store.by_conversation("") == []
