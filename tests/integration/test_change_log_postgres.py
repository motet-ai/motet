"""
Motet - The change log against Postgres and Valkey

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    On the test stack: changes appended to a tenant's stream are ingested
    into ``records.kv`` by the audit ingest (one row per key, the newest
    change winning even when an older one arrives after it, a delete kept as
    a tombstone); after the tenant's keys are flushed, the rebuild writes
    them back from the record through a server-side cursor, with their
    index entries and transcript counter, and leaves a key written since
    alone; a tenant delete removes its rows. Bundle state written through
    ``motet.state`` reaches Postgres sealed and comes back readable, with
    its expiry and key set, and a refused claim leaves no trace. A memory
    vector reaches the ``embedding`` column as a pgvector ``vector`` and
    comes back byte for byte; the searches over shelved conversations rank
    in Postgres, leaving out vectors of another length or transform and a
    vector pgvector refuses (stored with none).

Dependencies:
    - Postgres at MOTET_POSTGRES_URL and Valkey at MOTET_REDIS_URL (the Docker test stack)
    - motet.core.records.change_log, motet.core.audit.ingest

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        python -m pytest tests/integration/test_change_log_postgres.py -q

Notes:
    - Each test uses its own tenant id.
"""

from __future__ import annotations

import json
import math
import os
import random
import struct
import time
import uuid
from typing import Iterator

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]

PG = os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("MOTET_POSTGRES_URL is not set (run in the Docker test stack)", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")

from motet.core.records import change_log  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    from motet.core.audit.migrate import upgrade

    upgrade(PG)


@pytest.fixture()
def tenant(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("MOTET_AUDIT_DATABASE_URL", PG)
    tid = f"cl-it-{uuid.uuid4().hex[:8]}"
    yield tid
    with psycopg.connect(PG, autocommit=True) as conn:
        change_log.purge_tenant(conn, tid)


def _redis():
    from motet.core.distributed.redis_manager import get_sync_redis_client

    return get_sync_redis_client("change_log_it")


def _row(tid: str, key: str):
    with psycopg.connect(PG) as conn:
        return conn.execute("SELECT kind, deleted, value, indexes, sequence, conversation_id FROM records.kv "
                            "WHERE tenant_id = %s AND key = %s", (tid, key)).fetchone()


def test_changes_are_ingested_newest_first_and_rebuilt_after_a_flush(tenant: str) -> None:
    from motet.core.audit.ingest import CHANGES, ingest_once

    redis = _redis()
    pipe = redis.pipeline()
    change_log.put_hash(pipe, tenant, "mem:default:m1", {"_envelope": "v1"}, family="memory",
                        indexes=[("mem:default:idx:global", "m1", 10.0)], conversation_id="c1", sequence=4)
    change_log.put_hash(pipe, tenant, "mem:default:m1", {"_envelope": "v2"}, family="memory",
                        indexes=[("mem:default:idx:global", "m1", 10.0)], conversation_id="c1", sequence=4)
    change_log.put_hash(pipe, tenant, "mem:default:gone", {"_envelope": "x"}, family="memory")
    change_log.delete(pipe, tenant, "mem:default:gone", family="memory")
    change_log.put_field(pipe, tenant, "conv:default:u1", "c1", json.dumps({"id": "c1"}), family="conversation")
    pipe.execute()
    report = ingest_once(tenants=[tenant], consumer="it", streams=(CHANGES,))
    assert report["written"] == {"changes": 5} and not report["failed"]

    kind, deleted, value, indexes, sequence, conversation_id = _row(tenant, "mem:default:m1")
    assert (kind, deleted, value["_envelope"], sequence, conversation_id) == ("hash", False, "v2", 4, "c1")
    assert indexes == [["mem:default:idx:global", "m1", 10.0]]
    assert _row(tenant, "mem:default:gone")[1] is True  # a tombstone

    # An older change arriving late does not overwrite the newer row.
    stale = change_log.row_from_change("1-0", {"tenant_id": tenant, "key": "mem:default:m1", "kind": "hash",
                                                "op": "put", "value": '{"_envelope": "old"}', "family": "memory"})
    with psycopg.connect(PG, autocommit=True) as conn:
        change_log.write_changes(conn, [stale])
    assert _row(tenant, "mem:default:m1")[2]["_envelope"] == "v2"

    for key in list(redis.scan_iter(match=f"{tenant}:*")):
        redis.delete(key)
    redis.hset(f"{tenant}:conv:default:u1", "c1", '{"id": "c1", "title": "newer"}')
    with psycopg.connect(PG, autocommit=True) as conn:
        counts = change_log.rebuild_if_lost(redis, conn, tenant)
    assert counts["restored"] == 2 and counts["counters"] == 1
    assert redis.hget(f"{tenant}:mem:default:m1", "_envelope") in ("v2", b"v2")
    assert redis.zscore(f"{tenant}:mem:default:idx:global", "m1") == 10.0
    assert not redis.exists(f"{tenant}:mem:default:gone")
    assert "newer" in str(redis.hget(f"{tenant}:conv:default:u1", "c1"))  # the live field wins
    assert int(redis.get(f"{tenant}:conversation:c1:transcript_seq")) == 4

    with psycopg.connect(PG, autocommit=True) as conn:
        assert change_log.purge_tenant(conn, tenant) == 3
    for key in list(redis.scan_iter(match=f"{tenant}:*")):
        redis.delete(key)


def test_bundle_state_is_rebuilt_sealed_with_its_key_set(tenant: str) -> None:
    from motet.core.audit.ingest import CHANGES, ingest_once
    from motet.core.commands.context import MotetContext

    redis = _redis()
    state = MotetContext(redis=redis, task_id="t1", command_id="c1", tenant_id=tenant, project_id="sales",
                         principal_id="u1", conversation_id="c1", bundle_id="plan-mode", namespace="plan-mode").state
    state.set("plan", {"steps": [1, 2]}, scope="namespace")
    state.set("short", 1, ttl_seconds=60, scope="namespace")
    state.set("gone", 1, scope="namespace")
    state.delete("gone", scope="namespace")
    assert state.set("claim", "first", scope="namespace", if_absent=True) is True
    assert state.set("claim", "second", scope="namespace", if_absent=True) is False
    report = ingest_once(tenants=[tenant], consumer="it", streams=(CHANGES,))
    assert not report["failed"]
    kind, _deleted, value, *_ = _row(tenant, "bundle_state:plan-mode:b:plan")
    assert kind == "string" and "steps" not in value  # sealed in Postgres

    for key in list(redis.scan_iter(match=f"{tenant}:*")):
        redis.delete(key)
    with psycopg.connect(PG, autocommit=True) as conn:
        change_log.rebuild_if_lost(redis, conn, tenant)
    assert state.get("plan", scope="namespace") == {"steps": [1, 2]}
    assert state.get("claim", scope="namespace") == "first"
    assert 0 < redis.ttl(f"{tenant}:bundle_state:plan-mode:b:short") <= 60
    assert state.keys(scope="namespace") == ["claim", "plan", "short"]
    for key in list(redis.scan_iter(match=f"{tenant}:*")):
        redis.delete(key)


def _vector(*values: float) -> bytes:
    return struct.pack(f"<{len(values)}f", *values)


def test_vectors_reach_pgvector_exactly_and_are_ranked_there(tenant: str) -> None:
    from motet.core.audit.ingest import CHANGES, ingest_once
    from motet.core.conversations.shelf import shelved_logical
    from motet.core.records import conversation_shelf
    from motet.core.retrieval.vector_transform import VECTOR_TRANSFORM_VERSION

    rng = random.Random(11)
    query = [rng.uniform(-1, 1) for _ in range(768)]
    near = [q + rng.uniform(-0.05, 0.05) for q in query]
    far = [rng.uniform(-1, 1) for _ in range(768)]
    now = time.time()

    def put(pipe, memory_id: str, conversation_id: str, values: bytes, *, vt: str = str(VECTOR_TRANSFORM_VERSION),
            age: float = 0.0) -> None:
        change_log.put_hash(pipe, tenant, f"mem:default:{memory_id}", {"_envelope": f"sealed-{memory_id}"},
                            family="memory", conversation_id=conversation_id)
        change_log.put_hash(pipe, tenant, f"memvec:{memory_id}", {
            "memory_id": memory_id, "memory_type": "exchange", "project_id": "default",
            "conversation_id": conversation_id, "principal_id": "u1", "at": f"{now - age:.3f}", "vt": vt,
            "embedding": values}, family="vector", conversation_id=conversation_id)

    redis = _redis()
    pipe = redis.pipeline()
    put(pipe, "near", "c1", _vector(*near), age=30)
    put(pipe, "far", "c2", _vector(*far), age=20)
    put(pipe, "short", "c1", _vector(*query[:4]), age=10)  # another model's length
    put(pipe, "vt0", "c2", _vector(*near), vt="0", age=5)  # another transform
    put(pipe, "nan", "c2", _vector(*([math.nan] + near[1:])), age=1)  # pgvector refuses it
    put(pipe, "live", "c3", _vector(*near))
    for cid in ("c1", "c2"):
        change_log.put_string(pipe, tenant, shelved_logical("default", cid), "1", family="conversation")
    pipe.execute()
    report = ingest_once(tenants=[tenant], consumer="it", streams=(CHANGES,))
    assert not report["failed"]

    with psycopg.connect(PG, autocommit=True) as conn:
        stored = dict(conn.execute(
            f"SELECT key, {change_log.EMBEDDING_SQL} FROM records.kv WHERE tenant_id = %s AND family = 'vector'",
            (tenant,)).fetchall())
        assert change_log.vector_bytes(stored["memvec:near"]) == _vector(*near)  # byte for byte
        assert stored["memvec:nan"] is None
        assert conn.execute("SELECT pg_typeof(embedding)::text FROM records.kv WHERE tenant_id = %s "
                            "AND key = 'memvec:near'", (tenant,)).fetchone()[0] == "vector"

        found = conversation_shelf.older_exchanges(conn, tenant, "default", "u1", _vector(*query), limit=5, cap=10)
        assert [row["key"] for row in found["rows"]] == ["mem:default:near", "mem:default:far"]
        assert (found["conversations"], found["scanned"], found["skipped"], found["capped"]) == (2, 2, 3, False)
        expected = sum(a * b for a, b in zip(near, query)) / (math.dist(near, [0] * 768) * math.dist(query, [0] * 768))
        assert abs(found["similarities"][0] - expected) < 1e-4
        assert found["rows"][0]["value"]["_envelope"] == "sealed-near"

        newest = conversation_shelf.older_exchanges(conn, tenant, "default", "u1", _vector(*query), limit=5, cap=2)
        # The newest two are "nan" and "vt0": nothing comparable among them, and more were left.
        assert (newest["rows"], newest["scanned"], newest["skipped"], newest["capped"]) == ([], 0, 2, True)

        nearest = conversation_shelf.shelved_exchanges(conn, tenant, "default", ["c1", "c2"], _vector(*query),
                                                       per_conversation=1)
        # The nearest of each conversation (this search compares any transform of the right length).
        assert [row["key"] for row in nearest["rows"]] == ["mem:default:near", "mem:default:vt0"]

    for key in list(redis.scan_iter(match=f"{tenant}:*")):
        redis.delete(key)
    with psycopg.connect(PG, autocommit=True) as conn:
        change_log.rebuild_if_lost(redis, conn, tenant)
    from motet.core.distributed.redis_manager import get_redis_manager

    raw = get_redis_manager().get_sync_binary_client("change_log_it")
    assert raw.hget(f"{tenant}:memvec:live", "embedding") == _vector(*near)  # byte for byte, back in Valkey
    for key in list(redis.scan_iter(match=f"{tenant}:*")):
        redis.delete(key)
