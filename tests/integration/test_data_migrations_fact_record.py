"""
Motet - Stored-data migration 0002 (fact record) integration test

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    Runs ``0002_fact_record``, ``0004_vector_user_tags`` and the search index check against the test
    stack's real Valkey with Valkey Search and the real encryption service.
    A tenant holds memory rows as the code before facts stored them (a fact
    the agent remembered, a bundle report, a transcript row) and a memory
    vector index with the schema before facts (no ``fact_state``), whose
    vector row holds the fact's text in clear.
    A dry run writes nothing; an apply gives the fact rows their records,
    the remembered fact's vector row its fact fields, ``0004`` drops the
    row's ``user_tags``, and the index check
    rebuilds the index so the turn's filter (``@fact_state:{current}``)
    finds the migrated fact; the text is gone from the vector row, and a
    scan of the tenant's keys and change-log payloads finds it nowhere. A
    second run finds every row current.

Dependencies:
    - pytest; redis-py (a dedicated Valkey database, flushed per test)
    - motet.core.data_migrations: m0002, m0004, the index check
    - motet.core.memory.redis_store, motet.core.security.encryption_service

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm --no-deps -e MOTET_VAULT_DATABASE_URL= \\
        test-runner pytest tests/integration/test_data_migrations_fact_record.py -q

Notes:
    - Valkey database 8 is this test's alone; it is flushed before and
      after, and only this test's index is dropped.
    - No Postgres: the migration is run directly, without the runner's record.
"""

from __future__ import annotations

import os
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Iterator, List

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]

VALKEY_DB = 8
DIM = 4
_FACT_FIELDS = ("fact_state", "fact_kind", "fact_source")


@pytest.fixture
def valkey() -> Iterator[Any]:
    import redis

    url = os.environ.get("MOTET_REDIS_URL", "")
    if not url:
        pytest.skip("needs the test stack (MOTET_REDIS_URL)")
    client = redis.Redis.from_url(url.rsplit("/", 1)[0] + f"/{VALKEY_DB}")
    try:
        client.ping()
        client.execute_command("FT._LIST")
    except Exception as exc:
        pytest.skip(f"Valkey Search is not available: {exc}")
    client.flushdb()
    yield client
    client.flushdb()


def _old_index(valkey: Any, tenant: str) -> str:
    """The tenant's memory index as it was before facts: no fact TAGs, no text."""
    from motet.core.memory.valkey_vector_store import ValkeyVectorStore

    args = ValkeyVectorStore(embedding_fn=lambda _t: [0.0] * DIM, embedding_dim=DIM).tenant_index_create_args(tenant)
    schema = args.index("SCHEMA")
    head, fields = args[: schema + 1], args[schema + 1:]
    kept: List[Any] = []
    i = 0
    while i < len(fields):
        if fields[i] in _FACT_FIELDS:
            i += 2
            continue
        kept.append(fields[i])
        i += 1
    valkey.execute_command(*head, *kept)
    return str(args[1])


def _search(valkey: Any, index: str, query: str) -> List[str]:
    for _ in range(50):  # the index fills in the background after a create
        reply = valkey.execute_command("FT.SEARCH", index, query, "RETURN", "1", "memory_id", "DIALECT", "2")
        if reply and int(reply[0]) > 0:
            return [r[1].decode() if isinstance(r[1], bytes) else str(r[1]) for r in reply[2::2]]
        time.sleep(0.1)
    return []


def test_old_memory_rows_become_facts_and_the_index_finds_them(valkey: Any) -> None:
    import numpy as np

    from motet.core.data_migrations import m0002_fact_record as migration
    from motet.core.data_migrations.base import MigrationContext
    from motet.core.data_migrations.search_index_schema import check_search_indexes, live_schema
    from motet.core.memory.redis_store import RedisStore
    from motet.core.security.encryption_service import get_encryption_service
    from motet.core.types import FactSource, MemoryItem

    tenant = f"dm2-{uuid.uuid4().hex[:10]}"
    valkey.sadd("motet:tenant:index", tenant)  # a provisioned tenant: migrations pass over the known tenants
    service = get_encryption_service()
    store = RedisStore(valkey, project_id="default", tenant_id=tenant, encryption_service=service)
    now = datetime.now(timezone.utc)
    base = dict(tenant_id=tenant, project_id="default", principal_id="u1", created_at=now)
    store.upsert(MemoryItem(id="m1", type="note", content="The user is vegetarian", scope_type="principal",
                            metadata={"agent_id": "core.default", "source_conversation_id": "conv-a"}, **base))
    store.upsert(MemoryItem(id="m2", type="research_report", content="A report on boats", scope_type="principal",
                            metadata={"bundle": "deep-research"}, **base))
    store.upsert(MemoryItem(id="t1", type="conversation_transcript", content="hi", scope_type="conversation",
                            conversation_id="conv-a", **base))
    index = _old_index(valkey, tenant)
    try:
        valkey.hset(f"{tenant}:memvec:m1", mapping={
            "memory_id": "m1", "tenant_id": tenant, "principal_id": "u1", "project_id": "default",
            "scope_type": "principal", "memory_type": "note", "user_tags": "ltm",
            "embedding": np.array([0.1, 0.2, 0.3, 0.4], dtype=np.float32).tobytes(),
            "text": "The user is vegetarian",  # text a vector row must not keep
        })
        ctx = MigrationContext(redis=valkey, redis_binary=valkey, encryption_service=service, tenants=[tenant])

        plan = {(r["store"], r["key"].rsplit(":", 1)[-1]): r for r in migration.run(ctx, apply=False)}
        assert plan[("memory", "m1")]["status"] == "would_convert" and plan[("memory", "m1")]["source"] == "user_stated"
        assert plan[("memory", "m2")]["source"] == "inferred" and plan[("memory", "t1")]["status"] == "current"
        assert plan[("memory_vector", "m1")]["status"] == "would_update"
        assert plan[("memory_vector", "m1")]["removed_text"] is True
        assert store.get("m1").fact is None
        assert [r["status"] for r in check_search_indexes(valkey, apply=False, tenants=[tenant])] == ["would_rebuild"]

        migration.run(ctx, apply=True)
        from motet.core.data_migrations import m0004_vector_user_tags

        assert [r["key"] for r in m0004_vector_user_tags.run(ctx, apply=True)] == [f"{tenant}:memvec:m1"]
        assert "user_tags" not in {k.decode() for k in valkey.hgetall(f"{tenant}:memvec:m1")}
        rebuilt = check_search_indexes(valkey, apply=True, tenants=[tenant])
        assert [r["status"] for r in rebuilt] == ["rebuilt"]

        assert store.get("m1").fact.source == FactSource.USER_STATED
        assert store.get("m2").fact.source == FactSource.INFERRED and store.get("t1").fact is None
        live = set(live_schema(valkey, index)[0])
        assert "fact_state" in live and "text" not in live and "user_tags" not in live
        assert _search(valkey, index, f"@tenant_id:{{{tenant}}} @fact_state:{{current}}") == ["m1"]
        assert "text" not in {k.decode() for k in valkey.hgetall(f"{tenant}:memvec:m1")}
        from tests.fixtures.plaintext_scan import plaintext_hits

        assert plaintext_hits(valkey, tenant, "vegetarian") == []

        again = migration.run(ctx, apply=True)
        assert {r["status"] for r in again} == {"current"}
        assert [r["status"] for r in check_search_indexes(valkey, apply=False, tenants=[tenant])] == ["current"]
    finally:
        valkey.execute_command("FT.DROPINDEX", index)
        valkey.srem("motet:tenant:index", tenant)
