"""
Motet - Activity record tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-25

Description:
    The activity record (``motet.core.activity``): a command that finishes
    while a case's diagnostics part covers its scope appends one entry,
    its metadata in clear and its data and outcome sealed under the
    tenant's key (nothing of them readable in the stream); outside a scope
    nothing is appended. The scope is read from the tenant's projection
    (organization or project, the latest end) and a missing or ended value
    is off. The ingest's rows insert entries once and apply a tombstone to
    what was written before it, in order; the entry's content opens again
    from its row under the tenant's key.

Dependencies:
    - pytest; tests.fixtures.memory_redis.MemoryRedis; tests.fixtures.sealed_command_store.KeyService
    - motet.core.activity (record, store), motet.core.privacy.sealed_record

Usage:
    pytest tests/unit/core/activity/test_activity_record.py -q
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any, List

import pytest

from motet.core.activity import record, store
from motet.core.security.encrypted_payload_store import SyncEncryptedPayloadStore
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

ENVELOPE = {"command_id": "cmd-1", "command_type": "core.tool_execution", "tenant_id": "acme", "project_id": "default",
            "principal_id": "ada", "conversation_id": "c-1", "task_id": "t-1", "parent_command_id": "turn-1"}
SECRET = "ada's order 4411 shipped to 12 Elm Street"


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    sealer = SyncEncryptedPayloadStore(service_name="sealed_record", redis_client=client, encryption_service=KeyService())
    monkeypatch.setattr(record, "_client", lambda: client)
    monkeypatch.setattr("motet.core.privacy.sealed_record._store", lambda: sealer)
    record._scope_cache.clear()
    return client


def _project(redis: MemoryRedis, **fields: str) -> None:
    redis.hset(record.projection_key("acme"), mapping=fields)


def test_the_scope_is_the_latest_open_part_of_the_organization_or_the_project(redis: MemoryRedis) -> None:
    assert record.diagnostics_for("acme", "default") is None
    later = time.time() + 7200
    record._scope_cache.clear()
    _project(redis, tenant=f"g-org|{time.time() + 3600}", **{"project:default": f"g-proj|{later}"})
    assert record.diagnostics_for("acme", "default") == ("g-proj", later)
    record._scope_cache.clear()
    assert record.diagnostics_for("acme", "research")[0] == "g-org"
    record._scope_cache.clear()
    _project(redis, tenant=f"g-old|{time.time() - 5}", **{"project:default": f"g-old|{time.time() - 5}"})
    assert record.diagnostics_for("acme", "default") is None


def test_an_entry_keeps_its_metadata_in_clear_and_its_content_sealed(redis: MemoryRedis) -> None:
    command = SimpleNamespace(data=SimpleNamespace(model_dump=lambda mode: {"query": SECRET}))
    entry_id = record.record_command(ENVELOPE, command, {"status": "completed", "result": {"answer": SECRET}},
                                     scope=("g-1", time.time() + 3600), status="completed", duration_ms=42,
                                     tool_name="mcp.shop.lookup")
    [(_id, fields)] = redis.xrange(record.stream_key("acme"))
    fields = {k: v for k, v in fields.items()}
    assert fields["entry_id"] == entry_id and fields["tool_name"] == "mcp.shop.lookup" and fields["grant_id"] == "g-1"
    assert SECRET not in json.dumps(fields)  # the stream holds no content in clear

    row = store.row_from_activity_event(_id, fields)
    assert row is not None and row["duration_ms"] == 42 and row["level"] == "diagnostics"
    row["sealed"] = json.loads(row["sealed"])
    content = store.open_entry(row)
    assert content["data"] == {"query": SECRET} and content["outcome"]["result"] == {"answer": SECRET}


def test_the_recorder_writes_an_entry_only_inside_a_diagnostics_scope(redis: MemoryRedis,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.audit.events import CommandAuditRecorder

    monkeypatch.setattr("motet.core.audit.events._emit_sync", lambda fields, strict=False: None)
    recorder = CommandAuditRecorder(envelope=dict(ENVELOPE), enabled=True, command=SimpleNamespace(data={"q": 1}))
    recorder.finished({"status": "completed"})
    assert redis.xlen(record.stream_key("acme")) == 0
    _project(redis, tenant=f"g-1|{time.time() + 3600}")
    record._scope_cache.clear()
    recorder.finished({"status": "completed"})
    assert redis.xlen(record.stream_key("acme")) == 1


class _Cursor:
    def __init__(self, log: List[tuple]) -> None:
        self.log, self.rowcount = log, 0

    def __enter__(self) -> "_Cursor":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def execute(self, sql: str, params: tuple = ()) -> None:
        self.log.append((sql.split()[0], params))


class _Conn:
    def __init__(self) -> None:
        self.log: List[tuple] = []

    def transaction(self) -> Any:
        return _Cursor(self.log)

    def cursor(self) -> _Cursor:
        return _Cursor(self.log)


def test_a_batch_inserts_entries_and_applies_tombstones_in_order() -> None:
    entry = {"kind": "entry", "entry_id": "e1", "tenant_id": "acme", "command_id": "cmd-1", "level": "diagnostics",
             "created_at": "2026-10-25T00:00:00+00:00", "expires_at": "2026-11-01T00:00:00+00:00", "sealed": "{}"}
    tomb = {"kind": "forget", "tenant_id": "acme", "conversation_id": "c-1"}
    person = {"kind": "forget", "tenant_id": "acme", "principal_id": "ada", "project_id": "default"}
    rows = [store.row_from_activity_event(str(i), f) for i, f in enumerate([entry, tomb, person])]
    assert store.row_from_activity_event("x", {"kind": "forget", "tenant_id": "acme"}) is None
    conn = _Conn()
    assert store.write_activity(conn, rows) == 1  # type: ignore[arg-type]
    assert [op for op, _ in conn.log] == ["INSERT", "DELETE", "DELETE"]
    assert conn.log[1][1] == ("acme", "c-1") and conn.log[2][1] == ("acme", "ada", "default")
