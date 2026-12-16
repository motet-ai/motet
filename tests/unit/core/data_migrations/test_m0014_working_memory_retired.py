"""
Motet - Stored-data migration 0014 tests (working memory retired)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-20

Description:
    A dry run names each project's working index with its row count and
    writes nothing; an apply deletes the rows (with their change-log
    tombstones) and the index, leaves other rows alone, honours the tenant
    filter, reports a stack with no working index current, and is
    registered after 0013.

Dependencies:
    - motet.core.data_migrations.m0014_working_memory_retired
    - tests.fixtures.memory_redis.MemoryRedis: Valkey double

Usage:
    pytest tests/unit/core/data_migrations/test_m0014_working_memory_retired.py -q
"""

from __future__ import annotations

from motet.core.data_migrations import m0014_working_memory_retired as migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.records.change_log import stream_key
from tests.fixtures.memory_redis import MemoryRedis

INDEX = "acme:mem:default:idx:working"


def _rows(redis: MemoryRedis) -> None:
    redis.hset("acme:mem:default:wm-1", mapping={"_envelope": "x", "tenant_id": "acme"})
    redis.hset("acme:mem:default:fact-1", mapping={"_envelope": "y", "tenant_id": "acme"})
    redis.zadd(INDEX, {"wm-1": 1.0})
    redis.zadd("acme:mem:default:idx:global", {"wm-1": 1.0, "fact-1": 2.0})
    redis.hset("globex:mem:default:wm-9", mapping={"_envelope": "z", "tenant_id": "globex"})
    redis.zadd("globex:mem:default:idx:working", {"wm-9": 1.0})


def _ctx(redis: MemoryRedis, **kw) -> MigrationContext:
    return MigrationContext(redis=redis, redis_binary=redis, encryption_service=object(), **kw)


def test_a_dry_run_counts_the_rows_and_writes_nothing() -> None:
    redis = MemoryRedis()
    _rows(redis)
    reports = {r["key"]: r for r in migration.run(_ctx(redis), apply=False)}
    assert reports[INDEX] == {"store": "memory", "key": INDEX, "status": "would_retire", "rows": 1}
    assert reports["globex:mem:default:idx:working"]["status"] == "would_retire"
    assert redis.exists("acme:mem:default:wm-1") and redis.zcard(INDEX) == 1


def test_an_apply_deletes_the_rows_and_the_index_and_leaves_the_rest() -> None:
    redis = MemoryRedis()
    _rows(redis)
    reports = {r["key"]: r for r in migration.run(_ctx(redis, tenants=["acme"]), apply=True)}
    assert reports[INDEX]["status"] == "retired" and reports[INDEX]["deleted"] == 1
    assert "globex:mem:default:idx:working" not in reports
    assert not redis.exists("acme:mem:default:wm-1") and not redis.exists(INDEX)
    assert redis.exists("acme:mem:default:fact-1") and redis.zscore("acme:mem:default:idx:global", "fact-1") == 2.0
    assert redis.zscore("acme:mem:default:idx:global", "wm-1") is None
    assert any(f.get("key") == "mem:default:wm-1" and f.get("op") == "delete" for _id, f in redis.xrange(stream_key("acme")))
    assert redis.exists("globex:mem:default:wm-9")  # outside the filter
    again = migration.run(_ctx(redis, tenants=["acme"]), apply=True)
    assert again == [{"store": "memory", "key": "*:mem:*:idx:working", "status": "current", "rows": 0}]


def test_it_is_registered_after_0013() -> None:
    from motet.core.data_migrations import REGISTRY

    ids = [m.id for m in REGISTRY]
    assert ids.index("0014_working_memory_retired") == ids.index("0013_sealed_journal") + 1
    assert migration.MIGRATION.phase == "expand"
