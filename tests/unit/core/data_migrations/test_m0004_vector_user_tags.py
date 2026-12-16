"""
Motet - Stored-data migration 0004 (memory vector rows hold no tags) tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    Unit tests for ``motet.core.data_migrations.m0004_vector_user_tags``.
    A dry run names each memory vector row that still holds ``user_tags``
    (key only) and writes nothing; an apply deletes the field, keeps the
    embedding and every other field, logs the row without the field in the
    tenant's change log, and a second run reports nothing. A row of another
    tenant is left alone when the run names tenants.

Dependencies:
    - pytest
    - tests.fixtures.memory_redis.MemoryRedis: Valkey double
    - motet.core.data_migrations.m0004_vector_user_tags: system under test

Usage:
    pytest tests/unit/core/data_migrations/test_m0004_vector_user_tags.py -q
"""

from __future__ import annotations

import json

from motet.core.data_migrations import m0004_vector_user_tags as tags_migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.records.change_log import stream_key
from tests.fixtures.memory_redis import MemoryRedis

TENANT = "acme"
EMBEDDING = "\x00\x01\x02\x03"


def _rows(redis: MemoryRedis) -> None:
    redis.hset(f"{TENANT}:memvec:diet", mapping={
        "memory_id": "diet", "tenant_id": TENANT, "embedding": EMBEDDING, "fact_state": "current",
        "user_tags": "stm,agent:core.default,vegetarian-diet",
    })
    redis.hset(f"{TENANT}:memvec:clean", mapping={"memory_id": "clean", "tenant_id": TENANT, "embedding": EMBEDDING})
    redis.hset("globex:memvec:other", mapping={"memory_id": "other", "tenant_id": "globex", "user_tags": "stm"})


def _ctx(redis: MemoryRedis, **kw) -> MigrationContext:
    return MigrationContext(redis=redis, redis_binary=redis, encryption_service=None, **kw)


def test_a_dry_run_names_the_rows_without_their_tags_and_writes_nothing() -> None:
    redis = MemoryRedis()
    _rows(redis)

    reports = tags_migration.run(_ctx(redis), apply=False)

    assert sorted(r["key"] for r in reports) == ["acme:memvec:diet", "globex:memvec:other"]
    assert all(r["status"] == "would_update" for r in reports)
    assert "vegetarian" not in json.dumps(reports)
    assert "user_tags" in redis.hgetall(f"{TENANT}:memvec:diet")


def test_an_apply_drops_the_field_logs_the_row_without_it_and_a_second_run_finds_nothing() -> None:
    redis = MemoryRedis()
    _rows(redis)

    reports = tags_migration.run(_ctx(redis, tenants=[TENANT]), apply=True)

    assert [r["key"] for r in reports] == ["acme:memvec:diet"]
    row = redis.hgetall(f"{TENANT}:memvec:diet")
    assert "user_tags" not in row
    assert row["embedding"] == EMBEDDING and row["fact_state"] == "current"
    assert "user_tags" in redis.hgetall("globex:memvec:other")
    logged = [f for _i, f in redis.xrange(stream_key(TENANT)) if "memvec:diet" in str(f.get("key", ""))]
    assert logged and all("vegetarian" not in json.dumps(f, default=str) for f in logged)
    assert tags_migration.run(_ctx(redis, tenants=[TENANT]), apply=True) == []


def test_it_is_registered_after_0003() -> None:
    from motet.core.data_migrations import REGISTRY

    assert [m.id for m in REGISTRY][:4] == ["0001_project_label", "0002_fact_record", "0003_fact_second_person",
                                           "0004_vector_user_tags"]
