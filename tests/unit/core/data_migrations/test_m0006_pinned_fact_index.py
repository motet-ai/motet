"""
Motet - Stored-data migration 0006 (pinned fact index) tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-13

Description:
    Unit tests for ``motet.core.data_migrations.m0006_pinned_fact_index``.
    Pinned facts stored before the pinned indexes existed (a person's and a
    project's) are reported by a dry run without their text and with
    nothing written; an apply files them in their owner's pinned index
    through the store, so the change log's index list has the entry; an
    unpinned, superseded or inferred fact and a conversation row stay out;
    a second run finds every row current; a row that does not open is
    unreadable.

Dependencies:
    - pytest
    - tests.fixtures.memory_redis.MemoryRedis: Valkey double
    - tests.unit.core.artifacts.test_s3_artifact_store: DummyEncryptionService
    - motet.core.data_migrations.m0006_pinned_fact_index: system under test

Usage:
    pytest tests/unit/core/data_migrations/test_m0006_pinned_fact_index.py -q
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

from motet.core.data_migrations import m0006_pinned_fact_index as pinned_migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.memory.facts import new_fact_record
from motet.core.memory.redis_store import RedisStore
from motet.core.records.change_log import stream_key
from motet.core.types import MemoryItem
from tests.fixtures.memory_redis import MemoryRedis
from tests.unit.core.artifacts.test_s3_artifact_store import DummyEncryptionService

SERVICE = DummyEncryptionService()
TENANT = "acme"
ADA_PINNED = f"{TENANT}:mem:default:principal:ada:pinned:idx"
PROJECT_PINNED = f"{TENANT}:mem:default:idx:project_pinned_facts"


def _store(redis: MemoryRedis) -> RedisStore:
    store = RedisStore(redis, project_id="default", tenant_id=TENANT, encryption_service=SERVICE)
    store._r = redis
    return store


def _rows(redis: MemoryRedis) -> None:
    """Facts as a stack stored them before the pinned indexes: the index entries are not there."""
    base = dict(tenant_id=TENANT, project_id="default", principal_id="ada")
    store = _store(redis)
    replaced = new_fact_record(source="user_stated", kind="profile", created_by="test")
    replaced.superseded_by = "city"
    for item in (
        MemoryItem(id="city", type="fact", content="You live in Lisbon", scope_type="principal",
                   fact=new_fact_record(source="user_stated", kind="profile", created_by="test"), **base),
        MemoryItem(id="old_city", type="fact", content="You live in Boston", scope_type="principal",
                   fact=replaced, **base),
        MemoryItem(id="unpinned", type="fact", content="You like jazz", scope_type="principal",
                   fact=new_fact_record(source="user_stated", kind="preference", created_by="test"), **base),
        MemoryItem(id="guess", type="fact", content="You probably run", scope_type="principal",
                   fact=new_fact_record(source="inferred", kind="profile", pinned=True, created_by="test"), **base),
        MemoryItem(id="hours", type="fact", content="Support is open 9 to 5", scope_type="global",
                   fact=new_fact_record(source="admin", kind="knowledge", pinned=True, created_by="test"), **base),
        MemoryItem(id="transcript", type="conversation_transcript", content="hi", scope_type="conversation",
                   conversation_id="conv-a", **base),
    ):
        store.upsert(item)
    redis.delete(ADA_PINNED, PROJECT_PINNED)


def _ctx(redis: MemoryRedis) -> MigrationContext:
    return MigrationContext(redis=redis, redis_binary=redis, encryption_service=SERVICE)


def _by_id(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {str(r["key"]).rsplit(":", 1)[-1]: r for r in rows}


def test_a_dry_run_names_the_pinned_facts_without_their_text_and_writes_nothing() -> None:
    redis = MemoryRedis()
    _rows(redis)
    changes = redis.xlen(stream_key(TENANT))

    report = _by_id(pinned_migration.run(_ctx(redis), apply=False))

    assert {k: r["status"] for k, r in report.items()} == {
        "city": "would_index", "old_city": "current", "unpinned": "current", "guess": "current",
        "hours": "would_index", "transcript": "current"}
    assert report["city"]["kind"] == "profile" and report["city"]["source"] == "user_stated"
    assert "Lisbon" not in json.dumps(list(report.values()))  # no fact text in the report
    assert _store(redis).pinned_facts("ada") == []
    assert redis.xlen(stream_key(TENANT)) == changes


def test_an_apply_files_them_in_their_owners_index_and_a_second_run_changes_nothing() -> None:
    redis = MemoryRedis()
    _rows(redis)
    changes = redis.xlen(stream_key(TENANT))

    report = _by_id(pinned_migration.run(_ctx(redis), apply=True))

    assert report["city"]["status"] == "indexed" and report["hours"]["status"] == "indexed"
    assert [f.id for f in _store(redis).pinned_facts("ada")] == ["city", "hours"]
    assert redis.xlen(stream_key(TENANT)) == changes + 2  # each filed fact is logged with its indexes
    logged = [fields for _id, fields in redis.xrange(stream_key(TENANT))
              if str(fields.get("key", "")).endswith(":city")][-1]
    assert "principal:ada:pinned:idx" in logged["indexes"]
    assert {r["status"] for r in pinned_migration.run(_ctx(redis), apply=True)} == {"current"}


def test_a_row_that_does_not_open_is_reported_unreadable() -> None:
    redis = MemoryRedis()
    _rows(redis)
    redis.hset(f"{TENANT}:mem:default:broken", mapping={
        "_envelope": '{"v":1,"ciphertext":"bm9wZQ=="}', "tenant_id": TENANT, "project_id": "default",
    })

    assert _by_id(pinned_migration.run(_ctx(redis), apply=False))["broken"]["status"] == "unreadable"


def test_it_is_registered_after_0005() -> None:
    from motet.core.data_migrations import REGISTRY

    assert [m.id for m in REGISTRY][4:6] == ["0005_exchange_index", "0006_pinned_fact_index"]
