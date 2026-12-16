"""
Motet - Activity record integration tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-25

Description:
    The activity record end to end on real Postgres and Valkey: audit
    migration 0030 applies; while the tenant's diagnostics projection
    covers a command, the audit recorder's entry reaches the tenant's
    activity stream and the ingest writes it to ``audit.activity_entries``
    with its content still sealed (it opens again from the row); a
    conversation's tombstone deletes its entries; entries past their expiry
    are deleted; the reader role sees only the tenant named in
    ``motet.tenant_id``.

Dependencies:
    - Postgres at MOTET_POSTGRES_URL and Valkey at MOTET_REDIS_URL (the Docker test stack)
    - motet.core.audit (migrate, events, ingest), motet.core.activity
    - tests.fixtures.sealed_command_store.KeyService: the tenant key (the stack's vault holds none for a test tenant)

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        python -m pytest tests/integration/test_activity_record_postgres.py -q

Notes:
    - Each test uses its own tenant id; the table is left in place.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from types import SimpleNamespace

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.requires_redis]

PG = os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("MOTET_POSTGRES_URL is not set (run in the Docker test stack)", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    from motet.core.audit.migrate import upgrade

    upgrade(PG)


@pytest.fixture()
def tenant(monkeypatch: pytest.MonkeyPatch) -> str:
    from motet.core.activity import record
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.security.encrypted_payload_store import SyncEncryptedPayloadStore
    from tests.fixtures.sealed_command_store import KeyService

    monkeypatch.setenv("MOTET_AUDIT_ENABLED", "true")
    monkeypatch.setenv("MOTET_AUDIT_DATABASE_URL", PG)
    sealer = SyncEncryptedPayloadStore(service_name="sealed_record", redis_client=get_sync_redis_client("audit"),
                                       encryption_service=KeyService())
    monkeypatch.setattr("motet.core.privacy.sealed_record._store", lambda: sealer)
    record._scope_cache.clear()
    tid = f"activity-it-{uuid.uuid4().hex[:10]}"
    get_sync_redis_client("audit").hset(record.projection_key(tid), mapping={"tenant": f"g-1|{time.time() + 3600}"})
    return tid


def _finish(tenant: str, command_id: str, conversation_id: str = "c-1") -> None:
    from motet.core.audit.events import CommandAuditRecorder

    envelope = {"envelope": {"command_id": command_id, "command_type": "core.tool_execution", "tenant_id": tenant,
                             "principal_id": "ada", "project_id": "default", "conversation_id": conversation_id,
                             "task_id": "t-1", "created_at": "2026-10-25T12:00:00"}}
    recorder = CommandAuditRecorder.from_transport(json.dumps(envelope), worker_id="w")
    recorder.note_command(SimpleNamespace(data={"query": "ada's order 4411"}, get_command_type=lambda: "core.tool_execution"))
    recorder.started()
    recorder.finished({"status": "completed", "result": {"answer": "shipped"}})


def _ingest(tenant: str) -> dict:
    from motet.core.audit.ingest import ingest_once

    return ingest_once(tenants=[tenant], consumer="it")


def _rows(tenant: str) -> list:
    with psycopg.connect(PG) as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute("SELECT * FROM audit.activity_entries WHERE tenant_id = %s ORDER BY created_at", (tenant,))
        return cur.fetchall()


def test_an_entry_reaches_postgres_sealed_and_opens_again(tenant: str) -> None:
    from motet.core.activity.store import open_entry

    _finish(tenant, "cmd-1")
    report = _ingest(tenant)
    assert report["written"].get("activity") == 1 and not report["failed"]
    (row,) = _rows(tenant)
    assert row["command_id"] == "cmd-1" and row["level"] == "diagnostics" and row["grant_id"] == "g-1"
    assert "4411" not in json.dumps(row["sealed"])
    content = open_entry({**row, "sealed": row["sealed"]})
    assert content["data"] == {"query": "ada's order 4411"} and content["outcome"]["result"] == {"answer": "shipped"}


def test_a_conversations_tombstone_deletes_its_entries(tenant: str) -> None:
    from motet.core.activity.record import forget

    _finish(tenant, "cmd-1", "c-1")
    _finish(tenant, "cmd-2", "c-2")
    forget(tenant, conversation_id="c-1")
    _ingest(tenant)
    assert [r["command_id"] for r in _rows(tenant)] == ["cmd-2"]


def test_expired_entries_are_deleted_and_the_reader_sees_only_its_tenant(tenant: str) -> None:
    from motet.core.activity.store import delete_expired

    _finish(tenant, "cmd-1")
    _ingest(tenant)
    with psycopg.connect(PG, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE audit.activity_entries SET expires_at = now() - interval '1 minute' "
                        "WHERE tenant_id = %s", (tenant,))
        assert delete_expired(conn) >= 1
    assert _rows(tenant) == []

    _finish(tenant, "cmd-3")
    _ingest(tenant)
    with psycopg.connect(PG, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("GRANT motet_audit_reader TO CURRENT_USER")
        cur.execute("SET ROLE motet_audit_reader")
        cur.execute("SELECT set_config('motet.tenant_id', %s, false)", ("someone-else",))
        cur.execute("SELECT count(*) FROM audit.activity_entries WHERE tenant_id = %s", (tenant,))
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT set_config('motet.tenant_id', %s, false)", (tenant,))
        cur.execute("SELECT count(*) FROM audit.activity_entries WHERE tenant_id = %s", (tenant,))
        assert cur.fetchone()[0] == 1
        cur.execute("RESET ROLE")
