"""
Motet - Stored-data migration 0002 (fact record) tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    Unit tests for ``motet.core.data_migrations.m0002_fact_record``. Rows
    are stored as the code before facts stored them (no fact record): a
    fact the agent remembered, a person's preference, a bundle's report, a
    project (global) note, a transcript row and a turn's reply, with a
    vector row for the remembered fact. A dry run classifies each row and
    writes nothing; an apply gives the fact rows their records (the
    remembered fact and preference ``user_stated``, the report and the
    project note ``inferred``), indexes them as facts and gives the vector
    row its fact fields with the embedding kept; a second run finds every
    row current. A row that does not decrypt is reported unreadable.

Dependencies:
    - pytest
    - tests.fixtures.memory_redis.MemoryRedis: Valkey double
    - tests.unit.core.artifacts.test_s3_artifact_store: DummyEncryptionService
    - motet.core.data_migrations.m0002_fact_record: system under test

Usage:
    pytest tests/unit/core/data_migrations/test_m0002_fact_record.py -q
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

import pytest

from motet.core.data_migrations import m0002_fact_record as facts_migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.memory.redis_store import RedisStore
from motet.core.records.change_log import stream_key
from motet.core.types import FactKind, FactSource, MemoryItem
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.plaintext_scan import plaintext_hits
from tests.unit.core.artifacts.test_s3_artifact_store import DummyEncryptionService

SERVICE = DummyEncryptionService()
TENANT = "acme"
EMBEDDING = "\x00\x01\x02\x03"


def _store(redis: MemoryRedis, project: str = "default") -> RedisStore:
    store = RedisStore(redis, project_id=project, tenant_id=TENANT, encryption_service=SERVICE)
    store._r = redis
    return store


def _old_rows(redis: MemoryRedis) -> Dict[str, MemoryItem]:
    """Rows as the code before facts stored them."""
    now = datetime.now(timezone.utc)
    base = dict(tenant_id=TENANT, project_id="default", principal_id="ada")
    rows = {
        "remembered": MemoryItem(id="remembered", type="note", content="The user is vegetarian",
                                 tags=["agent:core.default", "stm"], scope_type="principal", scope_id="ada",
                                 metadata={"agent_id": "core.default", "source_conversation_id": "conv-a"},
                                 created_at=now - timedelta(days=3), **base),
        "preference": MemoryItem(id="preference", type="user_preference", content="Short answers please",
                                 scope_type="principal", created_at=now - timedelta(days=2), **base),
        "report": MemoryItem(id="report", type="research_report", content="A long report on boats",
                             scope_type="principal", metadata={"bundle": "deep-research"}, **base),
        "project_note": MemoryItem(id="project_note", type="note", content="Office closes at 6",
                                   scope_type="global", **base),
        "transcript": MemoryItem(id="transcript", type="conversation_transcript", content="hi",
                                 scope_type="conversation", conversation_id="conv-a", **base),
        "reply": MemoryItem(id="reply", type="assistant_response", content="Got it", tags=["wm"],
                            scope_type="working", conversation_id="conv-a", **base),
    }
    store = _store(redis)
    for item in rows.values():
        store.upsert(item)
    redis.hset(f"{TENANT}:memvec:remembered", mapping={
        "memory_id": "remembered", "tenant_id": TENANT, "principal_id": "ada", "project_id": "default",
        "scope_type": "principal", "memory_type": "note", "user_tags": "ltm", "embedding": EMBEDDING,
    })
    # A vector row that kept a fact's text in clear, and one whose memory row is gone.
    redis.hset(f"{TENANT}:memvec:preference", mapping={
        "memory_id": "preference", "tenant_id": TENANT, "principal_id": "ada", "project_id": "default",
        "scope_type": "principal", "embedding": EMBEDDING, "text": "Short answers please",
    })
    redis.hset(f"{TENANT}:memvec:orphan", mapping={
        "memory_id": "orphan", "tenant_id": TENANT, "embedding": EMBEDDING, "content": "an orphan's words",
    })
    return rows


def _ctx(redis: MemoryRedis) -> MigrationContext:
    return MigrationContext(redis=redis, redis_binary=redis, encryption_service=SERVICE)


def _by_key(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {str(r["key"]).rsplit(":", 1)[-1] + (":vector" if r["store"] == "memory_vector" else ""): r for r in rows}


def test_a_dry_run_classifies_every_fact_row_and_writes_nothing() -> None:
    redis = MemoryRedis()
    _old_rows(redis)
    changes_before = redis.xlen(stream_key(TENANT))

    report = _by_key(facts_migration.run(_ctx(redis), apply=False))

    assert (report["remembered"]["status"], report["remembered"]["source"]) == ("would_convert", "user_stated")
    assert (report["preference"]["source"], report["preference"]["kind"]) == ("user_stated", "preference")
    assert report["report"]["source"] == "inferred"
    assert (report["project_note"]["source"], report["project_note"]["scope"]) == ("inferred", "global")
    assert report["transcript"]["status"] == "current" and report["reply"]["status"] == "current"
    assert report["remembered:vector"]["status"] == "would_update"
    assert _store(redis).get("remembered").fact is None
    assert "fact_state" not in redis.hgetall(f"{TENANT}:memvec:remembered")
    assert redis.xlen(stream_key(TENANT)) == changes_before


def test_an_apply_gives_fact_rows_their_record_and_a_second_run_changes_nothing() -> None:
    redis = MemoryRedis()
    rows = _old_rows(redis)

    report = _by_key(facts_migration.run(_ctx(redis), apply=True))

    assert report["remembered"]["status"] == "converted" and report["remembered:vector"]["status"] == "updated"
    store = _store(redis)
    remembered = store.get("remembered").fact
    assert remembered.source == FactSource.USER_STATED and remembered.kind == FactKind.KNOWLEDGE
    assert remembered.evidence.conversation_id == "conv-a" and remembered.current
    assert remembered.valid_from == rows["remembered"].created_at
    assert remembered.created_by == "data_migration:0002_fact_record"
    assert store.get("preference").fact.kind == FactKind.PREFERENCE
    assert store.get("report").fact.source == FactSource.INFERRED
    assert store.get("project_note").fact.source == FactSource.INFERRED
    assert store.get("transcript").fact is None and store.get("reply").fact is None
    assert set(store.fact_ids()) == {"remembered", "preference", "report", "project_note"}
    assert [f.id for f in store.project_facts()] == ["project_note"]
    assert {f.id for f in store.principal_facts("ada")} == {"remembered", "preference", "report", "project_note"}

    vector = redis.hgetall(f"{TENANT}:memvec:remembered")
    assert vector["fact_state"] in ("current", b"current")
    assert "text" not in vector and vector["embedding"] == EMBEDDING
    assert report["preference:vector"]["removed_text"] and report["orphan:vector"]["removed_text"]
    for row in ("preference", "orphan"):
        assert not {"text", "content"} & set(redis.hgetall(f"{TENANT}:memvec:{row}"))
    # Valkey's vector rows and their newest change-log entries hold no text (base64 payloads decoded).
    for text in ("Short answers please", "an orphan's words", "The user is vegetarian"):
        assert plaintext_hits(redis, TENANT, text, only="memvec:") == [], text
    # The migration's own vector changes were logged, so the scan above read real entries.
    assert any("memvec:" in str(f.get("key", "")) for _i, f in redis.xrange(stream_key(TENANT)))

    again = facts_migration.run(_ctx(redis), apply=True)
    assert {r["status"] for r in again} == {"current"}


def test_a_row_that_does_not_open_is_reported_unreadable() -> None:
    redis = MemoryRedis()
    _old_rows(redis)
    redis.hset(f"{TENANT}:mem:default:broken", mapping={
        "_envelope": '{"v":1,"ciphertext":"bm9wZQ=="}', "tenant_id": TENANT, "project_id": "default",
    })

    report = _by_key(facts_migration.run(_ctx(redis), apply=False))

    assert report["broken"]["status"] == "unreadable"


def test_it_is_registered_after_0001() -> None:
    from motet.core.data_migrations import REGISTRY

    assert [m.id for m in REGISTRY][:2] == ["0001_project_label", "0002_fact_record"]


@pytest.mark.parametrize("item,expected", [
    (MemoryItem(id="x", type="note", content="c", scope_type="principal"), "user_stated"),
    (MemoryItem(id="x", type="summary", content="c", scope_type="principal"), "inferred"),
    (MemoryItem(id="x", type="note", content="c", scope_type="principal", tags=["consolidated"]), "inferred"),
    (MemoryItem(id="x", type="note", content="c", scope_type="global"), "inferred"),
])
def test_the_source_rule(item: MemoryItem, expected: str) -> None:
    assert facts_migration.source_for(item) == expected
