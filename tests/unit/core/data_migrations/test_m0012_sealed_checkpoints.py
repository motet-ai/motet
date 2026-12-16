"""
Motet - Stored-data migration 0012 tests (sealed checkpoints)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-20

Description:
    A dry run names every turn and workflow checkpoint still stored as a
    string and writes nothing; an apply rewrites each as a sealed hash the
    stores open (the key's TTL kept, the change-log entry appended with a
    paused run's paused-set entry), leaves index entries and the paused set
    alone, reports a hash current and a string that is not a checkpoint
    unreadable, honours the tenant filter, and is registered after 0011.

Dependencies:
    - motet.core.data_migrations.m0012_sealed_checkpoints
    - tests.fixtures.memory_redis.MemoryRedis: Valkey double
    - tests.fixtures.sealed_command_store.KeyService: wraps a DEK as itself

Usage:
    pytest tests/unit/core/data_migrations/test_m0012_sealed_checkpoints.py -q
"""

from __future__ import annotations

import json

from motet.core.data_migrations import m0012_sealed_checkpoints as migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.records.change_log import stream_key
from motet.core.security.encrypted_payload_store import IsolationContext, SyncEncryptedPayloadStore
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

TURN_KEY = "acme:turn_checkpoint:acme:default:suspend-1"
WF_KEY = "acme:workflow_checkpoint:acme:default:wfrun-1"
TURN_BLOB = {
    "schema_version": 1, "checkpoint_id": "suspend-1", "created_at": 1.0, "checkpoint_kind": "handback",
    "identity": {"tenant_id": "acme", "project_id": "default", "principal_id": "user:ada"},
    "loop_state": {"input": "weather and news?"}, "handback": {"handed_back_tool_calls": []},
}
WF_BLOB = {
    "schema_version": 1,
    "identity": {"tenant_id": "acme", "project_id": "default", "principal_id": "user:ada", "workflow_run_id": "wfrun-1"},
    "run_state": {"step_results": {"read": "the file's text"}}, "pending": {},
    "lifecycle": {"status": "paused", "updated_at": 5.0},
}


def _rows(redis: MemoryRedis) -> None:
    redis.set(TURN_KEY, json.dumps(TURN_BLOB), ex=3600)
    redis.set(WF_KEY, json.dumps(WF_BLOB), ex=7200)
    redis.set("acme:turn_checkpoint:index:acme:default:call_1", json.dumps({"checkpoint_id": "suspend-1"}), ex=3600)
    redis.zadd("acme:workflow_checkpoint:paused:default", {"wfrun-1": 5.0})
    redis.set("acme:workflow_checkpoint:acme:default:wfrun-bad", "not json", ex=10)
    redis.set("globex:turn_checkpoint:globex:default:suspend-9", json.dumps({**TURN_BLOB, "identity": {"tenant_id": "globex"}}))
    redis.hset("acme:turn_checkpoint:acme:default:suspend-2", mapping={"_envelope": "{}", "tenant_id": "acme"})


def _ctx(redis: MemoryRedis, keys: KeyService, **kw) -> MigrationContext:
    return MigrationContext(redis=redis, redis_binary=redis, encryption_service=keys, **kw)


def test_a_dry_run_names_the_string_checkpoints_and_writes_nothing() -> None:
    redis, keys = MemoryRedis(), KeyService()
    _rows(redis)

    reports = {r["key"]: r for r in migration.run(_ctx(redis, keys), apply=False)}

    assert reports[TURN_KEY]["status"] == "would_seal" and reports[TURN_KEY]["ttl_seconds"] == 3600
    assert reports[WF_KEY]["status"] == "would_seal"
    assert reports["acme:workflow_checkpoint:acme:default:wfrun-bad"]["status"] == "unreadable"
    assert reports["acme:turn_checkpoint:acme:default:suspend-2"]["status"] == "current"
    assert "acme:turn_checkpoint:index:acme:default:call_1" not in reports
    assert "weather" not in json.dumps(list(reports.values()))
    assert redis.type(TURN_KEY) == "string"


def test_an_apply_seals_each_checkpoint_keeps_its_ttl_and_logs_the_change() -> None:
    redis, keys = MemoryRedis(), KeyService()
    _rows(redis)

    reports = {r["key"]: r for r in migration.run(_ctx(redis, keys, tenants=["acme"]), apply=True)}

    assert reports[TURN_KEY]["status"] == "sealed" and reports[WF_KEY]["status"] == "sealed"
    assert "globex:turn_checkpoint:globex:default:suspend-9" not in reports  # outside the filter
    for key, blob, context in ((TURN_KEY, TURN_BLOB, "turn_checkpoint"), (WF_KEY, WF_BLOB, "workflow_checkpoint")):
        assert redis.type(key) == "hash"
        row = redis.hgetall(key)
        assert "_envelope" in row and row["tenant_id"] == "acme" and row["principal_id"] == "user:ada"
        assert "weather" not in json.dumps(row) and "file's text" not in json.dumps(row)
        opened = SyncEncryptedPayloadStore(service_name=context, redis_client=redis, encryption_service=keys).decrypt_json(
            key=key, data=row, isolation=IsolationContext(tenant_id="acme", project_id="default"), context=context,
        )
        assert opened == blob
    assert 0 < redis.ttl(TURN_KEY) <= 3600 and 0 < redis.ttl(WF_KEY) <= 7200
    # The index entry and the paused set are untouched; the record carries the sealed mappings.
    assert json.loads(redis.get("acme:turn_checkpoint:index:acme:default:call_1")) == {"checkpoint_id": "suspend-1"}
    assert redis.zscore("acme:workflow_checkpoint:paused:default", "wfrun-1") == 5.0
    changes = {(f["key"], f["family"]): f for _id, f in redis.xrange(stream_key("acme"))}
    turn = changes[("turn_checkpoint:acme:default:suspend-1", "turn")]
    assert turn["kind"] == "hash" and "_envelope" in json.loads(turn["value"]) and "weather" not in turn["value"]
    wf = changes[("workflow_checkpoint:acme:default:wfrun-1", "workflow")]
    assert json.loads(wf["indexes"]) == [["workflow_checkpoint:paused:default", "wfrun-1", 5.0]]

    again = {r["key"]: r["status"] for r in migration.run(_ctx(redis, keys, tenants=["acme"]), apply=True)}
    assert again[TURN_KEY] == "current" and again[WF_KEY] == "current"


def test_it_is_registered_after_0011() -> None:
    from motet.core.data_migrations import REGISTRY

    ids = [m.id for m in REGISTRY]
    assert ids.index("0012_sealed_checkpoints") == ids.index("0011_sealed_chunk_text") + 1
    assert migration.MIGRATION.phase == "expand"
