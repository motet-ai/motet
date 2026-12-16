"""
Motet - Stored-data migration 0023 tests (conversation titles sealed)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    A dry run names every registry hash with a clear title and writes
    nothing; an apply seals those titles (the registry reads them back, the
    clear text is gone from the row and the change log), a registry already
    sealed is current, a field that is not a row is unreadable, other keys
    with "conv" in them (lineage, ownership, memory) are not touched, and the migration is registered
    after 0022.

Dependencies:
    - motet.core.data_migrations.m0023_sealed_conversation_titles
    - motet.core.conversations.registry: reads the sealed rows back
    - tests.fixtures.memory_redis.MemoryRedis: Valkey double
    - tests.fixtures.sealed_command_store.KeyService: wraps a DEK as itself
    - tests.fixtures.plaintext_scan: finds text stored in clear

Usage:
    pytest tests/unit/core/data_migrations/test_m0023_sealed_conversation_titles.py -q
"""

from __future__ import annotations

import json

import pytest

from motet.core.conversations import registry
from motet.core.data_migrations import REGISTRY
from motet.core.data_migrations import m0023_sealed_conversation_titles as migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.security.encrypted_payload_store import SyncEncryptedPayloadStore
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.plaintext_scan import plaintext_hits
from tests.fixtures.sealed_command_store import KeyService

KEY = "acme:conv:default:alice"
TITLE = "Quarterly zebra-quokka-7731 review"


def _rows(redis: MemoryRedis) -> None:
    redis.hset(KEY, mapping={
        "c1": json.dumps({"id": "c1", "title": TITLE, "created_at": 1.0, "updated_at": 2.0,
                          "agent_id": "core.default", "surface_id": "demo_chat"}),
        "c2": json.dumps({"id": "c2", "title": "New Chat", "created_at": 3.0, "updated_at": 3.0}),
    })
    redis.hset("acme:conv:default:bob", mapping={"broken": "not json"})
    redis.set("acme:memory:conv:x", "not a registry")
    redis.hset("acme:conv:parentage:iso-1", mapping={"parent": "c1", "root": "c1"})  # lineage, not a registry
    redis.set("acme:conv:owner:default:c1", "alice")


def _ctx(redis: MemoryRedis, keys: KeyService, **kw) -> MigrationContext:
    return MigrationContext(redis=redis, redis_binary=redis, encryption_service=keys, **kw)


@pytest.fixture
def sealed_store(monkeypatch: pytest.MonkeyPatch):
    def _install(redis: MemoryRedis, keys: KeyService) -> None:
        store = SyncEncryptedPayloadStore(service_name="conversation_registry", redis_client=redis,
                                          encryption_service=keys)
        monkeypatch.setattr(registry, "_title_store", lambda: store)
        monkeypatch.setattr(registry, "get_portal_redis_client", lambda *_a, **_k: redis)
    return _install


def test_a_dry_run_names_the_registries_with_clear_titles_and_writes_nothing() -> None:
    redis, keys = MemoryRedis(), KeyService()
    _rows(redis)

    reports = {r["key"]: r for r in migration.run(_ctx(redis, keys), apply=False)}

    assert reports[KEY] == {"store": "conversation_registry", "key": KEY, "status": "would_seal", "rows": 2}
    assert reports["acme:conv:default:bob"]["status"] == "unreadable"
    assert "acme:memory:conv:x" not in reports and "acme:conv:parentage:iso-1" not in reports
    assert not any(k.startswith("acme:conv:owner") for k in reports)
    assert json.loads(redis.hget(KEY, "c1"))["title"] == TITLE


def test_an_apply_seals_the_titles_and_the_registry_reads_them_back(sealed_store) -> None:
    redis, keys = MemoryRedis(), KeyService()
    _rows(redis)
    sealed_store(redis, keys)

    reports = {r["key"]: r for r in migration.run(_ctx(redis, keys, tenants=["acme"]), apply=True)}

    assert reports[KEY]["status"] == "sealed" and reports[KEY]["rows"] == 2
    stored = json.loads(redis.hget(KEY, "c1"))
    assert "title" not in stored and stored["title_sealed"] and stored["agent_id"] == "core.default"
    assert plaintext_hits(redis, "acme", "zebra-quokka-7731") == []
    rows = {c["id"]: c for c in registry.list_conversations_sync("default", "acme", "alice", agent_id=None)}
    assert registry.get_conversation_sync("default", "acme", "alice", "c1")["title"] == TITLE
    assert rows["c1"]["title"] == TITLE
    again = {r["key"]: r for r in migration.run(_ctx(redis, keys), apply=True)}
    assert again[KEY]["status"] == "current"


def test_a_title_moved_to_another_row_does_not_open(sealed_store) -> None:
    redis, keys = MemoryRedis(), KeyService()
    sealed_store(redis, keys)
    registry.register_or_touch_conversation_sync("default", "acme", "alice", "c1", title=TITLE,
                                                 agent_id="core.default")
    moved = json.loads(redis.hget(KEY, "c1"))
    moved["id"] = "c9"
    redis.hset(KEY, "c9", json.dumps(moved))

    row = registry.get_conversation_sync("default", "acme", "alice", "c9")
    assert row["title"] is None and row["read_errors"] == {"title": "record_unreadable"}


def test_the_migration_is_registered_after_0022() -> None:
    ids = [m.id for m in REGISTRY]
    assert ids.index(migration.MIGRATION_ID) == ids.index("0022_rechunk_page_numbers") + 1
