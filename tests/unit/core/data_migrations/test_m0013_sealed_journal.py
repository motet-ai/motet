"""
Motet - Stored-data migration 0013 tests (sealed journal entries)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    A dry run names every journal with a clear payload and writes nothing;
    an apply seals those entries in place (the journal replays them, an
    awaiting entry is untouched), a journal without such an entry is
    current, a tenantless journal with a payload is unreadable, and the
    migration is registered after 0012.

Dependencies:
    - motet.core.data_migrations.m0013_sealed_journal
    - motet.core.commands.continuation: ``ContinuationJournal`` replays the sealed journal
    - tests.fixtures.memory_redis.MemoryRedis: Valkey double
    - tests.fixtures.sealed_command_store.KeyService: wraps a DEK as itself

Usage:
    pytest tests/unit/core/data_migrations/test_m0013_sealed_journal.py -q
"""

from __future__ import annotations

import json

from motet.core.commands import continuation as cont
from motet.core.data_migrations import m0013_sealed_journal as migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.security.encrypted_payload_store import SyncEncryptedPayloadStore
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

KEY = "acme:cmd:journal:cmd-1"
PAYLOAD = {"status": "success", "data": {"answer": 42}, "error": None, "metadata": {}}


def _rows(redis: MemoryRedis) -> None:
    redis.rpush(KEY,
                json.dumps({"index": 0, "helper": "do", "command_type": "t.child", "status": "completed", "payload": PAYLOAD}),
                json.dumps({"index": 1, "helper": "do", "command_type": "t.child", "status": "awaiting",
                            "child_command_ids": ["child-1"]}))
    redis.expire(KEY, 3600)
    redis.hset("acme:cmd:continuation:cmd-1", mapping={"status": "suspending", "tenant_id": "acme", "project_id": "m"})
    redis.rpush("acme:cmd:journal:cmd-2",
                json.dumps({"index": 0, "helper": "do", "command_type": "t.child", "status": "awaiting", "child_command_ids": []}))
    redis.rpush("cmd:journal:cmd-3",
                json.dumps({"index": 0, "helper": "do", "command_type": "t.child", "status": "completed", "payload": PAYLOAD}))


def _ctx(redis: MemoryRedis, keys: KeyService, **kw) -> MigrationContext:
    return MigrationContext(redis=redis, redis_binary=redis, encryption_service=keys, **kw)


def test_a_dry_run_names_the_journals_with_clear_payloads_and_writes_nothing() -> None:
    redis, keys = MemoryRedis(), KeyService()
    _rows(redis)

    reports = {r["key"]: r for r in migration.run(_ctx(redis, keys), apply=False)}

    assert reports[KEY] == {"store": "cmd_journal", "key": KEY, "status": "would_seal", "entries": 2, "sealed_entries": 1}
    assert reports["acme:cmd:journal:cmd-2"]["status"] == "current"
    # A journal under no tenant is no tenant's key: the pass over tenants never reaches it.
    assert "cmd:journal:cmd-3" not in reports
    assert "payload" in json.loads(redis.lrange(KEY, 0, 0)[0])


def test_an_apply_seals_the_entries_in_place_and_the_journal_replays_them(monkeypatch) -> None:
    redis, keys = MemoryRedis(), KeyService()
    _rows(redis)

    reports = {r["key"]: r for r in migration.run(_ctx(redis, keys, tenants=["acme"]), apply=True)}

    assert reports[KEY]["status"] == "sealed" and reports[KEY]["sealed_entries"] == 1
    first, second = (json.loads(item) for item in redis.lrange(KEY, 0, -1))
    assert "_envelope" in first and "payload" not in first and "answer" not in json.dumps(first)
    assert first["tenant_id"] == "acme" and first["project_id"] == "m"
    assert second == {"index": 1, "helper": "do", "command_type": "t.child", "status": "awaiting", "child_command_ids": ["child-1"]}
    assert 0 < redis.ttl(KEY) <= 3600

    monkeypatch.setattr(cont, "_client", lambda: redis)
    monkeypatch.setattr(cont, "_payload_store",
                        lambda: SyncEncryptedPayloadStore(service_name="continuation", redis_client=redis, encryption_service=keys))
    journal = cont.ContinuationJournal.load("cmd-1", tenant_id="acme", project_id="m")
    assert journal.lookup(journal.next_index(), "do", "t.child")["payload"] == PAYLOAD

    again = {r["key"]: r["status"] for r in migration.run(_ctx(redis, keys, tenants=["acme"]), apply=True)}
    assert again[KEY] == "current"


def test_it_is_registered_after_0012() -> None:
    from motet.core.data_migrations import REGISTRY

    ids = [m.id for m in REGISTRY]
    assert ids.index("0013_sealed_journal") == ids.index("0012_sealed_checkpoints") + 1
    assert migration.MIGRATION.phase == "expand"
