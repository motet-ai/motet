"""
Motet - Conversation Registry Unit Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-10

Description:
    Unit tests for ADR-0083 conversation registry scoping behavior. Verifies
    agent/surface strict filtering semantics, immutability of conversation
    scope metadata on touch operations, and the durable parent-pointer
    descendant walk used by conversation delete cascade.

Dependencies:
    - pytest: test framework
    - motet.core.conversations.registry: registry read/write + filter logic

Usage:
    pytest tests/unit/core/test_conversation_registry.py -q

Notes:
    - Backed by MemoryRedis (the registry is one hash field per conversation; each write is logged).
    - Focuses on sync registry APIs used by distributed commands.
"""

from __future__ import annotations

import json
from typing import Any, Dict

import pytest

from motet.core.conversations import registry
from tests.fixtures.memory_redis import MemoryRedis


@pytest.fixture
def fake_registry_store(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    """An in-memory Valkey behind the registry."""
    fake = MemoryRedis()
    monkeypatch.setattr(registry, "get_portal_redis_client", lambda *_a, **_k: fake)
    return fake


def _rows(fake: MemoryRedis, key: str) -> Dict[str, Dict[str, Any]]:
    return {field: json.loads(value) for field, value in fake.hgetall(key).items()}


def test_list_conversations_sync_filters_by_agent_and_surface(
    fake_registry_store: MemoryRedis,
) -> None:
    """ADR-0083: list can scope by agent and optional surface."""
    registry.register_or_touch_conversation_sync(
        project_id="f1",
        tenant_id="t1",
        principal_id="p1",
        conversation_id="c-default-demo",
        title="default demo",
        agent_id="core.default",
        surface_id="demo_chat",
    )
    registry.register_or_touch_conversation_sync(
        project_id="f1",
        tenant_id="t1",
        principal_id="p1",
        conversation_id="c-default-ops",
        title="default ops",
        agent_id="core.default",
        surface_id="ops_dashboard",
    )
    registry.register_or_touch_conversation_sync(
        project_id="f1",
        tenant_id="t1",
        principal_id="p1",
        conversation_id="c-admin-ops",
        title="admin ops",
        agent_id="core.motet_admin",
        surface_id="ops_dashboard",
    )

    default_demo = registry.list_conversations_sync(
        project_id="f1",
        tenant_id="t1",
        principal_id="p1",
        agent_id="core.default",
        surface_id="demo_chat",
    )
    assert [c["id"] for c in default_demo] == ["c-default-demo"]

    default_all_surfaces = registry.list_conversations_sync(
        project_id="f1",
        tenant_id="t1",
        principal_id="p1",
        agent_id="core.default",
    )
    assert {c["id"] for c in default_all_surfaces} == {"c-default-demo", "c-default-ops"}


def test_list_conversations_sync_excludes_unscoped_legacy_records(fake_registry_store: MemoryRedis) -> None:
    """ADR-0083 strict mode: records missing scope fields are never returned in scoped lists."""
    key = registry._registry_key("f1", "t1", "p1")
    fake_registry_store.hset(key, mapping={
        "legacy-no-scope": json.dumps({"id": "legacy-no-scope", "title": "legacy", "created_at": 1.0,
                                       "updated_at": 1.0}),
        "default-demo": json.dumps({"id": "default-demo", "title": "scoped", "created_at": 2.0, "updated_at": 2.0,
                                    "agent_id": "core.default", "surface_id": "demo_chat"}),
    })
    scoped = registry.list_conversations_sync(
        project_id="f1",
        tenant_id="t1",
        principal_id="p1",
        agent_id="core.default",
        surface_id="demo_chat",
    )
    assert [c["id"] for c in scoped] == ["default-demo"]


def test_register_touch_does_not_mutate_scope_metadata(
    fake_registry_store: MemoryRedis,
) -> None:
    """ADR-0083: agent_id/surface_id are immutable on touch (only set on create)."""
    registry.register_or_touch_conversation_sync(
        project_id="f1",
        tenant_id="t1",
        principal_id="p1",
        conversation_id="c1",
        title="first",
        agent_id="core.default",
        surface_id="demo_chat",
    )
    registry.register_or_touch_conversation_sync(
        project_id="f1",
        tenant_id="t1",
        principal_id="p1",
        conversation_id="c1",
        title="renamed",
        agent_id="core.motet_admin",
        surface_id="ops_dashboard",
    )

    listed = registry.list_conversations_sync(
        project_id="f1",
        tenant_id="t1",
        principal_id="p1",
        agent_id="core.default",
        surface_id="demo_chat",
    )
    assert len(listed) == 1
    assert listed[0]["id"] == "c1"
    assert listed[0]["title"] == "renamed"
    assert listed[0]["agent_id"] == "core.default"
    assert listed[0]["surface_id"] == "demo_chat"


def test_register_touch_backfills_missing_scope_on_touch(
    fake_registry_store: MemoryRedis,
) -> None:
    """ADR-0083: scope fields are backfilled on touch when the entry was created without them
    (handles race between conversation_rename and fire-and-forget conversation_register)."""
    # Simulate conversation_rename winning the race: creates entry without scope.
    registry.register_or_touch_conversation_sync(
        project_id="f1",
        tenant_id="t1",
        principal_id="p1",
        conversation_id="c-race",
        title="auto-title",
    )

    # Verify entry exists but has no scope fields.
    key = registry._registry_key("f1", "t1", "p1")
    rows = _rows(fake_registry_store, key)
    assert list(rows) == ["c-race"]
    assert "agent_id" not in rows["c-race"]
    assert "surface_id" not in rows["c-race"]

    # Simulate conversation_register arriving later with scope.
    registry.register_or_touch_conversation_sync(
        project_id="f1",
        tenant_id="t1",
        principal_id="p1",
        conversation_id="c-race",
        agent_id="core.default",
        surface_id="demo_chat",
    )

    # Scope should now be backfilled.
    rows = _rows(fake_registry_store, key)
    assert rows["c-race"]["agent_id"] == "core.default"
    assert rows["c-race"]["surface_id"] == "demo_chat"

    # Conversation should now appear in scoped list.
    listed = registry.list_conversations_sync(
        project_id="f1",
        tenant_id="t1",
        principal_id="p1",
        agent_id="core.default",
        surface_id="demo_chat",
    )
    assert len(listed) == 1
    assert listed[0]["id"] == "c-race"
    assert listed[0]["title"] == "auto-title"


def test_list_conversations_sync_reads_the_tenant_keyed_hash(fake_registry_store: MemoryRedis) -> None:
    """Issue #218: the registry is ``{tenant}:conv:{motet}:{principal}``, one field per conversation."""
    row = {"id": "prefixed-conv", "title": "kept", "created_at": 1.0, "updated_at": 1.0,
           "agent_id": "core.default", "surface_id": "demo_chat"}
    fake_registry_store.hset("t1:conv:f1:p1", "prefixed-conv", json.dumps(row))
    fake_registry_store.hset("t1:imf:conv:f1:t1:p1", "other", json.dumps({**row, "id": "other"}))
    listed = registry.list_conversations_sync(
        project_id="f1",
        tenant_id="t1",
        principal_id="p1",
        agent_id="core.default",
        surface_id="demo_chat",
    )
    assert [c["id"] for c in listed] == ["prefixed-conv"]


def test_each_write_and_removal_is_logged(fake_registry_store: MemoryRedis) -> None:
    """A row's write and its removal go to the tenant's change log as one field of the hash."""
    from motet.core.records.change_log import stream_key

    registry.register_or_touch_conversation_sync("f1", "t1", "p1", "c1", title="hi", agent_id="core.default")
    registry.remove_conversation_sync("f1", "t1", "p1", "c1")
    changes = [fields for _id, fields in fake_registry_store.xrange(stream_key("t1"))]
    assert [(c["key"], c["member"], c["kind"], c["op"]) for c in changes] == [
        ("conv:f1:p1", "c1", "field", "put"), ("conv:f1:p1", "c1", "field", "delete")]
    assert fake_registry_store.hgetall("t1:conv:f1:p1") == {}


def test_registry_key_rejects_empty_identity_fields() -> None:
    """ADR-0090: _registry_key must reject empty identity fields."""
    import pytest

    with pytest.raises(ValueError, match="non-empty"):
        registry._registry_key("f1", "", "p1")
    with pytest.raises(ValueError, match="non-empty"):
        registry._registry_key("f1", "t1", "")
    with pytest.raises(ValueError, match="non-empty"):
        registry._registry_key("", "t1", "p1")
    key = registry._registry_key("f1", "t1", "p1")
    assert key == "t1:conv:f1:p1"


def test_register_stores_turn_agent_and_get_returns_row(
    fake_registry_store: MemoryRedis,
) -> None:
    registry.register_or_touch_conversation_sync(
        project_id="f1",
        tenant_id="t1",
        principal_id="p1",
        conversation_id="iso-1",
        title="research",
        agent_id="core.default",
        surface_id="demo_chat",
        turn_agent_id="core.subagent",
        spawn_contract={"discover": False, "tools": ["core.web_search"]},
    )
    row = registry.get_conversation_sync("f1", "t1", "p1", "iso-1")
    assert row is not None
    assert row["agent_id"] == "core.default"
    assert row["turn_agent_id"] == "core.subagent"
    assert row["spawn_contract"]["tools"] == ["core.web_search"]

    registry.register_or_touch_conversation_sync(
        project_id="f1",
        tenant_id="t1",
        principal_id="p1",
        conversation_id="iso-1",
        title="research updated",
        agent_id="core.default",
        turn_agent_id="core.default",
        spawn_contract={"discover": True},
    )
    again = registry.get_conversation_sync("f1", "t1", "p1", "iso-1")
    assert again is not None
    assert again["title"] == "research updated"
    assert again["turn_agent_id"] == "core.subagent"
    assert again["spawn_contract"]["discover"] is False


def _register_child(
    conversation_id: str,
    parent_conversation_id: str | None,
) -> None:
    registry.register_or_touch_conversation_sync(
        project_id="f1",
        tenant_id="t1",
        principal_id="p1",
        conversation_id=conversation_id,
        title=conversation_id,
        agent_id="core.default",
        surface_id="demo_chat",
        parent_conversation_id=parent_conversation_id,
    )


def test_registry_descendants_walk_parent_pointers(
    fake_registry_store: MemoryRedis,
) -> None:
    """Durable parent_conversation_id rows yield direct and nested children."""
    _register_child("parent", None)
    _register_child("iso-a", "parent")
    _register_child("iso-b", "parent")
    _register_child("iso-nested", "iso-a")
    _register_child("unrelated", None)

    found = registry.list_descendant_conversations_from_registry_sync(
        "f1", "t1", "p1", "parent"
    )
    assert found == ["iso-a", "iso-b", "iso-nested"]

    # A child only lists its own subtree; a leaf lists nothing.
    assert registry.list_descendant_conversations_from_registry_sync(
        "f1", "t1", "p1", "iso-a"
    ) == ["iso-nested"]
    assert (
        registry.list_descendant_conversations_from_registry_sync(
            "f1", "t1", "p1", "iso-b"
        )
        == []
    )


def test_registry_descendants_tolerate_parent_pointer_cycles(
    fake_registry_store: MemoryRedis,
) -> None:
    """A corrupt cycle terminates and returns each id once."""
    _register_child("a", "b")
    _register_child("b", "a")

    assert registry.list_descendant_conversations_from_registry_sync(
        "f1", "t1", "p1", "a"
    ) == ["b"]
