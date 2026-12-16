"""
Motet - Stored-data migration 0003 (facts written to the person) tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    Unit tests for ``motet.core.data_migrations.m0003_fact_second_person``.
    A person's facts stored in the third person ("The user lives in
    Lisbon", "The user's sister is Maya") are reported by a dry run without
    their text and with nothing written; an apply rewrites them sealed
    ("You live in Lisbon", "Your sister is Maya") through the store (change
    logged), leaves a fact already written to the person, a project fact,
    a conversation row and the vector's embedding as they were; a second
    run finds every row current; a row that does not open is unreadable.

Dependencies:
    - pytest
    - tests.fixtures.memory_redis.MemoryRedis: Valkey double
    - tests.unit.core.artifacts.test_s3_artifact_store: DummyEncryptionService
    - motet.core.data_migrations.m0003_fact_second_person: system under test

Usage:
    pytest tests/unit/core/data_migrations/test_m0003_fact_second_person.py -q
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

from motet.core.data_migrations import m0003_fact_second_person as person_migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.memory.facts import new_fact_record
from motet.core.memory.redis_store import RedisStore
from motet.core.records.change_log import stream_key
from motet.core.types import MemoryItem
from tests.fixtures.memory_redis import MemoryRedis
from tests.unit.core.artifacts.test_s3_artifact_store import DummyEncryptionService

SERVICE = DummyEncryptionService()
TENANT = "acme"
EMBEDDING = "\x00\x01\x02\x03"


def _store(redis: MemoryRedis) -> RedisStore:
    store = RedisStore(redis, project_id="default", tenant_id=TENANT, encryption_service=SERVICE)
    store._r = redis
    return store


def _rows(redis: MemoryRedis) -> None:
    base = dict(tenant_id=TENANT, project_id="default", principal_id="ada")
    fact = lambda: new_fact_record(source="user_stated", kind="profile", created_by="test")  # noqa: E731
    store = _store(redis)
    for item in (
        MemoryItem(id="city", type="fact", content="The user lives in Lisbon", scope_type="principal",
                   fact=fact(), **base),
        MemoryItem(id="sister", type="fact", content="The user's sister is Maya", scope_type="principal",
                   fact=fact(), **base),
        MemoryItem(id="done", type="fact", content="You prefer oat milk", scope_type="principal", fact=fact(), **base),
        MemoryItem(id="project", type="fact", content="The user can ask finance for refunds", scope_type="global",
                   fact=new_fact_record(source="admin", created_by="test"), **base),
        MemoryItem(id="transcript", type="conversation_transcript", content="The user said hi",
                   scope_type="conversation", conversation_id="conv-a", **base),
    ):
        store.upsert(item)
    redis.hset(f"{TENANT}:memvec:city", mapping={"memory_id": "city", "tenant_id": TENANT, "embedding": EMBEDDING})


def _ctx(redis: MemoryRedis) -> MigrationContext:
    return MigrationContext(redis=redis, redis_binary=redis, encryption_service=SERVICE)


def _by_id(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {str(r["key"]).rsplit(":", 1)[-1]: r for r in rows}


def test_a_dry_run_names_the_facts_without_their_text_and_writes_nothing() -> None:
    redis = MemoryRedis()
    _rows(redis)
    changes = redis.xlen(stream_key(TENANT))

    report = _by_id(person_migration.run(_ctx(redis), apply=False))

    assert {k: r["status"] for k, r in report.items()} == {
        "city": "would_rewrite", "sister": "would_rewrite", "done": "current", "project": "current",
        "transcript": "current"}
    assert report["city"]["kind"] == "profile" and report["city"]["source"] == "user_stated"
    assert "Lisbon" not in json.dumps(list(report.values()))  # no fact text in the report
    assert _store(redis).get("city").content == "The user lives in Lisbon"
    assert redis.xlen(stream_key(TENANT)) == changes


def test_an_apply_rewrites_the_persons_facts_and_a_second_run_changes_nothing() -> None:
    redis = MemoryRedis()
    _rows(redis)
    changes = redis.xlen(stream_key(TENANT))

    report = _by_id(person_migration.run(_ctx(redis), apply=True))

    store = _store(redis)
    assert report["city"]["status"] == "rewritten"
    assert store.get("city").content == "You live in Lisbon"
    assert store.get("sister").content == "Your sister is Maya"
    assert store.get("done").content == "You prefer oat milk"
    assert store.get("project").content == "The user can ask finance for refunds"
    assert store.get("transcript").content == "The user said hi"
    assert store.get("city").fact.current and store.get("city").fact.source.value == "user_stated"
    assert redis.hgetall(f"{TENANT}:memvec:city")["embedding"] == EMBEDDING
    assert redis.xlen(stream_key(TENANT)) == changes + 2  # each rewrite is logged
    assert {r["status"] for r in person_migration.run(_ctx(redis), apply=True)} == {"current"}


def test_a_row_that_does_not_open_is_reported_unreadable() -> None:
    redis = MemoryRedis()
    _rows(redis)
    redis.hset(f"{TENANT}:mem:default:broken", mapping={
        "_envelope": '{"v":1,"ciphertext":"bm9wZQ=="}', "tenant_id": TENANT, "project_id": "default",
    })

    assert _by_id(person_migration.run(_ctx(redis), apply=False))["broken"]["status"] == "unreadable"


def test_it_is_registered_after_0002() -> None:
    from motet.core.data_migrations import REGISTRY

    assert [m.id for m in REGISTRY][:3] == ["0001_project_label", "0002_fact_record", "0003_fact_second_person"]
