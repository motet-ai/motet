"""
Motet - Stored-data migrations integration test (Valkey Search + Postgres)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    Runs the stored-data migration runner against the test stack's real
    Valkey (with Valkey Search), Postgres (``catalog.data_migrations`` from
    the Alembic migrations) and encryption service (tenant KEK in the vault).
    A memory item is sealed under the AAD that names ``motet_id``, a memory
    vector document stored under that field, and its tenant's index created
    with the old schema. The current code cannot read the item
    (``RecordUnreadable``). A plan writes nothing; an apply reseals the item,
    renames the document, rebuilds the index with ``project_id`` (the
    document is found by it), and records ``0001_project_label``; a second
    apply skips it, and a rerun finds every record current. The record
    keeps each sleeping tenant's pending rows; a tenant's catch-up clears
    them as each migration succeeds and keeps them on a failure, and its
    non-blocking lock is refused while a run holds the stack's.

Dependencies:
    - pytest; redis-py (a dedicated Valkey database, flushed per test)
    - motet.core.audit.migrate: Alembic to head (the record table)
    - motet.core.data_migrations: runner, record, m0001, index check
    - motet.core.memory.redis_store, motet.core.security.encryption_service

Usage:
    docker compose -f tests/docker-compose.test.yml run --rm test-runner \\
      python -m pytest tests/integration/test_data_migrations_reseal.py -v

Notes:
    - Valkey database 7 is this test's alone; it is flushed before and after.
    - The record table is in a scratch database migrated to head and dropped
      afterwards, so the shared test database is never moved to a revision
      the base branch does not know. Only ``0001_project_label`` runs.
      Only this test's own index is dropped (index names may be visible
      across databases).
    - The index check is limited to this test's tenant (other tests' indexes
      share the server); the migrations sweep the whole (flushed) database.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]

PG = os.environ.get("MOTET_CATALOG_DATABASE_URL", "") or os.environ.get("MOTET_POSTGRES_URL", "")
VALKEY_DB = 7
DIM = 4


@pytest.fixture
def valkey() -> Iterator[Any]:
    import redis

    url = os.environ.get("MOTET_REDIS_URL", "")
    if not url or not PG:
        pytest.skip("needs the test stack (MOTET_REDIS_URL and a Postgres URL)")
    client = redis.Redis.from_url(url.rsplit("/", 1)[0] + f"/{VALKEY_DB}")
    try:
        client.ping()
        client.execute_command("FT._LIST")
    except Exception as exc:
        pytest.skip(f"Valkey Search is not available: {exc}")
    client.flushdb()
    yield client
    client.flushdb()


@pytest.fixture
def record() -> Any:
    """``catalog.data_migrations`` in a scratch database migrated to head (the shared one is never moved)."""
    from urllib.parse import urlsplit, urlunsplit

    import psycopg

    from motet.core.audit.migrate import upgrade
    from motet.core.data_migrations.record import PostgresDataMigrationRecord
    from motet.core.records.postgres import PostgresPool

    name = f"dm_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    parts = urlsplit(PG)
    dsn = urlunsplit((parts.scheme, parts.netloc, f"/{name}", parts.query, parts.fragment))
    pool = None
    try:
        upgrade(dsn, retries=3, retry_delay=2.0)
        pool = PostgresPool(dsn, name="data_migrations_test", max_idle=1)
        yield PostgresDataMigrationRecord(pool)
    finally:
        if pool is not None:
            pool.close()
        with psycopg.connect(PG, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _old_seal(key: str, payload: bytes, *, tenant: str, project: str, principal: str, service: Any) -> dict:
    from motet.core.data_migrations.m0001_project_label import old_payload_store_aad
    from motet.core.distributed.tenant_keys import stable_aad_logical_key
    from motet.core.security.encryption_contexts import EncryptionContext
    from motet.core.security.envelope_helper import envelope_encrypt_bytes
    from motet.core.security.json_helpers import json_dumps_compact

    aad = old_payload_store_aad(key=stable_aad_logical_key(key, tenant), payload_context=EncryptionContext.MEMORY.value,
                                tenant_id=tenant, project=project, principal=principal)
    sealed = envelope_encrypt_bytes(payload_bytes=payload, tenant_id=tenant, encryption_service=service,
                                    context=EncryptionContext.ENCRYPTED_PAYLOAD_STORE.value, aad=aad)
    return {"_envelope": json_dumps_compact(sealed.envelope), "tenant_id": tenant, "principal_id": principal,
            "motet_id": project}


def _old_memory_index(valkey: Any, tenant: str) -> str:
    from motet.core.memory.valkey_vector_store import ValkeyVectorStore

    store = ValkeyVectorStore(embedding_fn=lambda _text: [0.0] * DIM, embedding_dim=DIM)
    args = ["motet_id" if a == "project_id" else a for a in store.tenant_index_create_args(tenant)]
    valkey.execute_command(*args)
    return str(args[1])


def _search_project(valkey: Any, index: str, tenant: str) -> list:
    for _ in range(50):  # the index fills in the background after a create
        reply = valkey.execute_command("FT.SEARCH", index, f"@tenant_id:{{{tenant}}} @project_id:{{default}}",
                                       "RETURN", "1", "memory_id", "DIALECT", "2")
        if reply and int(reply[0]) > 0:
            return reply
        time.sleep(0.1)
    return [0]


def test_a_stack_sealed_under_the_old_label_reads_again_after_one_recorded_run(valkey: Any, record: Any) -> None:
    from motet.core.memory.redis_store import RedisStore
    from motet.core.security.encryption_service import get_encryption_service
    from motet.core.security.record_errors import RecordUnreadable
    from motet.core.types import MemoryItem

    tenant = f"dm-{uuid.uuid4().hex[:10]}"
    valkey.sadd("motet:tenant:index", tenant)  # a provisioned tenant: migrations pass over the known tenants
    service = get_encryption_service()
    store = RedisStore(valkey, project_id="default", tenant_id=tenant, encryption_service=service)
    item = MemoryItem(id="m1", type="fact", content="prefers tea", tenant_id=tenant, project_id="default",
                      principal_id="u1", created_at=datetime.now(timezone.utc))
    store.upsert(item)
    key = store._key("m1")
    old = item.model_dump(mode="json")
    old["motet_id"] = old.pop("project_id")
    valkey.delete(key)
    valkey.hset(key, mapping=_old_seal(key, json.dumps({"schema_version": "redis-memory-envelope-v1",
                                                         "memory": old}).encode(),
                                       tenant=tenant, project="default", principal="u1", service=service))
    with pytest.raises(RecordUnreadable):
        store.get("m1")

    index = _old_memory_index(valkey, tenant)
    try:
        _migrate_and_read_back(valkey, record, store, service, tenant, index)
    finally:
        valkey.execute_command("FT.DROPINDEX", index)
        valkey.srem("motet:tenant:index", tenant)


def _migrate_and_read_back(valkey: Any, record: Any, store: Any, service: Any, tenant: str, index: str) -> None:
    import numpy as np

    from motet.core.data_migrations.base import MigrationContext
    from motet.core.data_migrations.runner import run_migrations
    from motet.core.data_migrations.search_index_schema import check_search_indexes, live_schema
    from motet.core.security.record_errors import RecordUnreadable

    doc = f"{tenant}:memvec:m1"
    valkey.hset(doc, mapping={"memory_id": "m1", "tenant_id": tenant, "principal_id": "u1", "motet_id": "default",
                              "embedding": np.array([0.1, 0.2, 0.3, 0.4], dtype=np.float32).tobytes()})

    ctx = MigrationContext(redis=valkey, encryption_service=service)

    def _indexes(redis: Any, apply: bool, tenants: Any = None) -> list:
        return check_search_indexes(redis, apply=apply, tenants=[tenant])

    only = ["0001_project_label"]
    plan = run_migrations(ctx, record, apply=False, only=only, check_indexes=_indexes)
    assert plan.ok, plan.failure
    statuses = {(r["store"], r["status"]) for rows in plan.rows.values() for r in rows}
    assert {("memory", "would_reseal"), ("search_document", "would_rename"),
            ("search_index", "would_rebuild")} <= statuses
    assert "0001_project_label" not in record.applied()
    with pytest.raises(RecordUnreadable):
        store.get("m1")
    assert "motet_id" in live_schema(valkey, index)[0]

    applied = run_migrations(ctx, record, apply=True, only=only, check_indexes=_indexes)
    assert applied.ok, applied.failure
    assert applied.applied == ["0001_project_label"]
    found = store.get("m1")
    assert found is not None and found.content == "prefers tea" and found.project_id == "default"
    schema, dim = live_schema(valkey, index)
    assert "project_id" in schema and "motet_id" not in schema and dim == DIM
    assert int(_search_project(valkey, index, tenant)[0]) == 1
    row = record.applied()["0001_project_label"]
    assert row["report"]["counts"]["memory:resealed"] == 1

    again = run_migrations(ctx, record, apply=True, only=only, check_indexes=_indexes)
    assert again.ok and again.applied == [] and again.skipped == ["0001_project_label"]
    rerun = run_migrations(ctx, record, apply=False, only=only, rerun=only, check_indexes=_indexes)
    assert rerun.ok
    assert {r["status"] for rows in rerun.rows.values() for r in rows} <= {"current"}


def test_the_record_keeps_what_each_sleeping_tenant_still_needs(record: Any) -> None:
    """Pending rows per tenant: added once, read oldest first, cleared per migration."""
    record.add_pending("0032_orphan_tenant_data", ["globex", "initech"])
    record.add_pending("search_index_schema", ["globex"])
    record.add_pending("0032_orphan_tenant_data", ["globex"])  # already pending: one row
    assert record.pending() == {"globex": ["0032_orphan_tenant_data", "search_index_schema"],
                                "initech": ["0032_orphan_tenant_data"]}
    assert record.pending("initech") == {"initech": ["0032_orphan_tenant_data"]}

    record.clear_pending("globex", ["0032_orphan_tenant_data"])
    assert record.pending("globex") == {"globex": ["search_index_schema"]}
    record.clear_pending("initech", ["0032_orphan_tenant_data"])
    assert "initech" not in record.pending()


def test_a_catch_up_clears_a_tenants_rows_and_gives_way_to_a_run(record: Any,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    """The scheduled catch-up over the Postgres record: rows cleared as each succeeds, kept on a failure;
    its non-blocking lock is refused while a run holds the stack's lock."""
    import motet.core.distributed.tenant_valkey_sleep as sleep
    from motet.core.data_migrations.base import DataMigration, MigrationContext
    from motet.core.data_migrations.catch_up import catch_up_tenant

    monkeypatch.setattr(sleep, "valkey_asleep", lambda tid, registry=None: False)
    seen: List[Any] = []

    def _ok(ctx: Any, apply: bool) -> List[Dict[str, Any]]:
        seen.append(ctx.tenants)
        return [{"store": "memory", "key": f"{ctx.tenants[0]}:x", "status": "current"}]

    def _fails(ctx: Any, apply: bool) -> List[Dict[str, Any]]:
        raise RuntimeError("boom")

    registry = [DataMigration(id="0001_ok", description="ok", run=_ok),
                DataMigration(id="0002_fails", description="fails", run=_fails)]
    record.add_pending("0001_ok", ["globex", "initech"])
    record.add_pending("0002_fails", ["initech"])
    ctx = MigrationContext(redis=_StackValkey(), encryption_service=object())

    done = catch_up_tenant(ctx, record, "globex", registry=registry, check_indexes=lambda r, a, t: [])
    assert done.caught_up and seen == [["globex"]] and "globex" not in record.pending()
    failed = catch_up_tenant(ctx, record, "initech", registry=registry, check_indexes=lambda r, a, t: [])
    assert failed.failure is not None and record.pending("initech") == {"initech": ["0002_fails"]}

    with record.locked():
        with record.try_locked() as taken:
            assert not taken
    with record.try_locked() as taken:
        assert taken


class _StackValkey:
    """The platform key a catch-up reads (no stack generation yet, so nothing is stamped)."""

    def get(self, key: str) -> Any:
        return None
