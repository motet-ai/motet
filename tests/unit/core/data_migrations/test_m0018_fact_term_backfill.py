"""
Motet - Tests: stored-data migration 0018 (sealed term postings for facts)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    A fact row written before the fact surface existed gets its postings
    from migration 0018, through its store; a dry run writes nothing; a
    second run is current; the migration is registered after 0017.

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis, tests.fixtures.sealed_command_store.KeyService

Usage:
    pytest tests/unit/core/data_migrations/test_m0018_fact_term_backfill.py -q

Notes:
    - The fact row is planted through the store, then its postings removed,
      as a pre-surface write would have left it.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from motet.core.data_migrations import REGISTRY
from motet.core.data_migrations import m0018_fact_term_backfill as migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.memory.constants import FACT_ROW_TYPE
from motet.core.memory.facts import FactRecord
from motet.core.types import FactSource
from motet.core.memory.redis_store import RedisStore
from motet.core.types import MemoryItem
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

pytestmark = pytest.mark.unit


def _world():
    redis, keys = MemoryRedis(), KeyService()
    store = RedisStore(redis, project_id="default", tenant_id="acme", encryption_service=keys)
    store.upsert(MemoryItem(id="f-1", content="Your broadband account number is 55-310-9927.", type=FACT_ROW_TYPE,
                            tenant_id="acme", principal_id="ada", scope_type="principal",
                            created_at=datetime.now(timezone.utc), fact=FactRecord(source=FactSource.USER_STATED, subject="broadband account")))
    for key in list(redis.scan_iter(match="acme:tidx:*")):
        redis.delete(key)
    return redis, store, MigrationContext(redis=redis, redis_binary=redis, encryption_service=keys)


def test_a_dry_run_counts_and_an_apply_indexes_then_is_current() -> None:
    redis, store, ctx = _world()
    dry = {r["key"]: r for r in migration.run(ctx, apply=False)}
    assert dry["acme:default:fact"]["status"] == "would_index" and dry["acme:default:fact"]["indexed"] == 1
    assert not list(redis.scan_iter(match="acme:tidx:*"))
    applied = {r["key"]: r for r in migration.run(ctx, apply=True)}
    assert applied["acme:default:fact"]["status"] == "indexed"
    assert [d for d, _ in store.term_candidates("55-310-9927", surface="fact", limit=5)] == ["f-1"]
    again = {r["key"]: r for r in migration.run(ctx, apply=True)}
    assert again["acme:default:fact"]["status"] == "current"


def test_it_is_registered_after_0017() -> None:
    ids = [m.id for m in REGISTRY]
    assert ids.index("0018_fact_term_backfill") == ids.index("0017_text_model_reembed") + 1
