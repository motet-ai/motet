"""
Motet - Stored-data migration 0011 tests (sealed chunk text)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-20

Description:
    A dry run names every chunk row still holding its text in clear and
    writes nothing; an apply seals the row (an envelope the repository
    opens, the clear fields gone, the embedding and expiry kept), a sealed
    row is current, the tenant filter holds, and the migration is
    registered after 0010.

Dependencies:
    - motet.core.data_migrations.m0011_sealed_chunk_text
    - tests.fixtures.memory_redis.MemoryRedis: Valkey double
    - tests.fixtures.sealed_command_store.KeyService: wraps a DEK as itself

Usage:
    pytest tests/unit/core/data_migrations/test_m0011_sealed_chunk_text.py -q
"""

from __future__ import annotations

import json

from motet.core.data_migrations import m0011_sealed_chunk_text as migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.rag.repository import ArtifactChunkRepository
from motet.core.security.encrypted_payload_store import IsolationContext
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

TENANT = "acme"
KEY = f"{TENANT}:artifact_chunk:{TENANT}:art_01:text_default:0"
EMBEDDING = b"\x00\x00\x80?\x00\x00\x00@\x00\x00@@"


def _rows(redis: MemoryRedis, keys: KeyService) -> None:
    redis.hset(KEY, mapping={
        "source_artifact_id": "art_01", "chunk_index": "0", "prep_strategy_id": "text_default",
        "tenant_id": TENANT, "project_id": "default", "principal_id": "user:ada", "role": "user",
        "content_text": "Project Apollo budget is 42.", "structured_payload": json.dumps({"kind": "table"}),
        "embedding": EMBEDDING,
    })
    redis.expireat(KEY, 4102444800)
    sealed = ArtifactChunkRepository(redis_client=redis, encryption_service=keys).seal_content(
        key=f"{TENANT}:artifact_chunk:{TENANT}:art_02:text_default:0", content_text="already sealed",
        structured_payload=None, tenant_id=TENANT, project_id="default", principal_id="user:ada",
    )
    redis.hset(f"{TENANT}:artifact_chunk:{TENANT}:art_02:text_default:0", mapping={
        "source_artifact_id": "art_02", "chunk_index": "0", "role": "user", "embedding": EMBEDDING, **sealed,
    })
    redis.hset("globex:artifact_chunk:globex:art_09:text_default:0", mapping={
        "source_artifact_id": "art_09", "chunk_index": "0", "tenant_id": "globex", "project_id": "default",
        "principal_id": "user:bo", "role": "user", "content_text": "globex text", "embedding": EMBEDDING,
    })


def _ctx(redis: MemoryRedis, keys: KeyService, **kw) -> MigrationContext:
    return MigrationContext(redis=redis, redis_binary=redis, encryption_service=keys, **kw)


def test_a_dry_run_names_the_clear_rows_and_writes_nothing() -> None:
    redis, keys = MemoryRedis(), KeyService()
    _rows(redis, keys)

    reports = migration.run(_ctx(redis, keys), apply=False)

    by_key = {r["key"]: r for r in reports}
    assert by_key[KEY]["status"] == "would_seal" and by_key[KEY]["had_text"] and by_key[KEY]["had_structured"]
    assert by_key["globex:artifact_chunk:globex:art_09:text_default:0"]["status"] == "would_seal"
    assert by_key[f"{TENANT}:artifact_chunk:{TENANT}:art_02:text_default:0"]["status"] == "current"
    assert "Apollo" not in json.dumps(reports)
    assert b"content_text" in redis.hgetall(KEY) or "content_text" in redis.hgetall(KEY)


def test_an_apply_seals_the_row_keeps_the_rest_and_a_second_run_finds_it_current() -> None:
    redis, keys = MemoryRedis(), KeyService()
    _rows(redis, keys)

    reports = migration.run(_ctx(redis, keys, tenants=[TENANT]), apply=True)

    assert {r["key"]: r["status"] for r in reports} == {
        KEY: "sealed", f"{TENANT}:artifact_chunk:{TENANT}:art_02:text_default:0": "current",
    }
    stored = {k.decode() if isinstance(k, bytes) else k: v for k, v in redis.hgetall(KEY).items()}
    assert "content_text" not in stored and "structured_payload" not in stored and "_envelope" in stored
    assert stored["embedding"] == EMBEDDING and redis.ttl(KEY) > 0
    opened = ArtifactChunkRepository(redis_client=redis, encryption_service=keys).open_content(
        key=KEY, row={k: (v.decode() if isinstance(v, bytes) else v) for k, v in stored.items() if k != "embedding"},
        isolation=IsolationContext(tenant_id=TENANT, project_id="default"),
    )
    assert opened == {"content_text": "Project Apollo budget is 42.", "structured_payload": {"kind": "table"}}
    # The other tenant was out of the filter and still holds its text.
    other = redis.hgetall("globex:artifact_chunk:globex:art_09:text_default:0")
    assert b"content_text" in other or "content_text" in other

    again = migration.run(_ctx(redis, keys, tenants=[TENANT]), apply=True)
    assert all(r["status"] == "current" for r in again) and len(again) == 2


def test_it_is_registered_after_0010() -> None:
    from motet.core.data_migrations import REGISTRY

    ids = [m.id for m in REGISTRY]
    assert ids.index("0011_sealed_chunk_text") == ids.index("0010_seat_ids_by_role") + 1
    assert migration.MIGRATION.phase == "expand"
