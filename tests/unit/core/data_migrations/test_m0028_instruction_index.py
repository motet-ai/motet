"""
Motet - Stored-data migration 0028 (instruction index) tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    Unit tests for ``motet.core.data_migrations.m0028_instruction_index``.
    Instructions stored before the instruction indexes existed (a person's
    and a project's) are reported by a dry run without their text and with
    nothing written; an apply files them in their owner's instruction
    index through the store, so the change log's index list has the
    entry; a superseded or inferred instruction, another kind of fact and a
    conversation row stay out; a second run finds every row current.

Dependencies:
    - pytest
    - tests.fixtures.memory_redis.MemoryRedis: Valkey double
    - tests.unit.core.artifacts.test_s3_artifact_store: DummyEncryptionService
    - motet.core.data_migrations.m0028_instruction_index: system under test

Usage:
    pytest tests/unit/core/data_migrations/test_m0028_instruction_index.py -q
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

from motet.core.data_migrations import m0028_instruction_index as instruction_migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.memory.facts import new_fact_record
from motet.core.memory.redis_store import RedisStore
from motet.core.records.change_log import stream_key
from motet.core.types import MemoryItem
from tests.fixtures.memory_redis import MemoryRedis
from tests.unit.core.artifacts.test_s3_artifact_store import DummyEncryptionService

SERVICE = DummyEncryptionService()
TENANT = "acme"
ADA_INSTRUCTIONS = f"{TENANT}:mem:default:principal:ada:instructions:idx"
PROJECT_INSTRUCTIONS = f"{TENANT}:mem:default:idx:project_instructions"


def _store(redis: MemoryRedis) -> RedisStore:
    store = RedisStore(redis, project_id="default", tenant_id=TENANT, encryption_service=SERVICE)
    store._r = redis
    return store


def _rows(redis: MemoryRedis) -> None:
    """Facts as a stack stored them before the instruction indexes: the index entries are not there."""
    base = dict(tenant_id=TENANT, project_id="default", principal_id="ada")
    replaced = new_fact_record(source="user_stated", kind="instruction", created_by="test")
    replaced.superseded_by = "short"
    store = _store(redis)
    for item in (
        MemoryItem(id="short", type="fact", content="You want short answers", scope_type="principal",
                   fact=new_fact_record(source="user_stated", kind="instruction", created_by="test"), **base),
        MemoryItem(id="long", type="fact", content="You want long answers", scope_type="principal",
                   fact=replaced, **base),
        MemoryItem(id="guess", type="fact", content="You probably want formal replies", scope_type="principal",
                   fact=new_fact_record(source="inferred", kind="instruction", created_by="test"), **base),
        MemoryItem(id="jazz", type="fact", content="You like jazz", scope_type="principal",
                   fact=new_fact_record(source="user_stated", kind="preference", created_by="test"), **base),
        MemoryItem(id="spelling", type="fact", content="Reply in British English", scope_type="global",
                   fact=new_fact_record(source="admin", kind="instruction", created_by="test"), **base),
        MemoryItem(id="transcript", type="conversation_transcript", content="hi", scope_type="conversation",
                   conversation_id="conv-a", **base),
    ):
        store.upsert(item)
    redis.delete(ADA_INSTRUCTIONS, PROJECT_INSTRUCTIONS)


def _ctx(redis: MemoryRedis) -> MigrationContext:
    return MigrationContext(redis=redis, redis_binary=redis, encryption_service=SERVICE)


def _by_id(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {str(r["key"]).rsplit(":", 1)[-1]: r for r in rows}


def test_a_dry_run_names_the_instructions_without_their_text_and_writes_nothing() -> None:
    redis = MemoryRedis()
    _rows(redis)
    changes = redis.xlen(stream_key(TENANT))

    report = _by_id(instruction_migration.run(_ctx(redis), apply=False))

    assert {k: r["status"] for k, r in report.items()} == {
        "short": "would_index", "long": "current", "guess": "current", "jazz": "current",
        "spelling": "would_index", "transcript": "current"}
    assert report["short"]["kind"] == "instruction" and report["short"]["source"] == "user_stated"
    assert "short answers" not in json.dumps(list(report.values()))  # no fact text in the report
    assert _store(redis).instruction_facts("ada") == []
    assert redis.xlen(stream_key(TENANT)) == changes


def test_an_apply_files_them_in_their_owners_index_and_a_second_run_changes_nothing() -> None:
    redis = MemoryRedis()
    _rows(redis)
    changes = redis.xlen(stream_key(TENANT))

    report = _by_id(instruction_migration.run(_ctx(redis), apply=True))

    assert report["short"]["status"] == "indexed" and report["spelling"]["status"] == "indexed"
    assert [f.id for f in _store(redis).instruction_facts("ada")] == ["short", "spelling"]
    assert redis.xlen(stream_key(TENANT)) == changes + 2  # each filed instruction is logged with its indexes
    logged = [fields for _id, fields in redis.xrange(stream_key(TENANT))
              if str(fields.get("key", "")).endswith(":short")][-1]
    assert "principal:ada:instructions:idx" in logged["indexes"]
    assert {r["status"] for r in instruction_migration.run(_ctx(redis), apply=True)} == {"current"}


def test_it_is_registered_after_0027() -> None:
    from motet.core.data_migrations import REGISTRY

    ids = [mig.id for mig in REGISTRY]
    assert ids.index("0028_instruction_index") == ids.index("0027_mcp_manager_sources") + 1
