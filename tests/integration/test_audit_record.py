"""
Motet - Command Audit Record Integration Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-01

Description:
    The command audit record end to end on real Postgres and Valkey: the
    Alembic migration applies and re-applies cleanly; events written by
    the real emitters to a tenant's audit stream are folded by the ingest
    consumer into one row per command, whatever order they arrive in; a
    child's root is filled from its parent's row; a suspended and resumed
    command ends completed with its highest resume epoch; a row in a month
    with no partition gets one, and tenants drained side by side that all
    need a new month are all written; the stream is empty after ingest; and the
    reader role sees only the tenant named in ``motet.tenant_id``; the
    least-privilege logins ingest and read within their scope (the API
    login reads nothing without a role, the ingest login deletes nothing);
    an event from one tenant's stream cannot rewrite another tenant's
    row; and a platform admin's write in a tenant over the API lands as an
    ``api.platform_action`` row in that tenant. The task reads list a task
    once (its root's type, counts; API actions are not tasks), keep the
    tasks one root command type started, and read its commands in order
    with the tool, model and loop round each acted on; a model call's row
    names the model it resolved. The ingest login reads a tenant's rows
    with no role switch (the platform admin tools' read).

Dependencies:
    - Postgres at MOTET_POSTGRES_URL and Valkey at MOTET_REDIS_URL (the
      Docker test stack, tests/docker-compose.test.yml)
    - motet.core.audit: migrate, events, ingest

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        python -m pytest tests/integration/test_audit_record.py -q

Notes:
    - Each test uses its own tenant id, so rows and streams never collide
      with another run; the audit schema itself is left in place, and rows
      from earlier runs stay. A cross-tenant admin read is scoped to the
      run by a task id unique to it.
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any, Dict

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
    upgrade(PG)  # idempotent


@pytest.fixture()
def tenant(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("MOTET_AUDIT_ENABLED", "true")
    monkeypatch.setenv("MOTET_AUDIT_DATABASE_URL", PG)
    return f"audit-it-{uuid.uuid4().hex[:10]}"


def _transport(tenant: str, command_id: str, *, parent: str = "", created_at: str = "2026-09-25T12:00:00", **extra: Any) -> str:
    envelope = {"command_id": command_id, "command_type": "core.tool_execution", "tenant_id": tenant,
                "principal_id": "user-1", "task_id": "task-1", "parent_command_id": parent or None,
                "created_at": created_at}
    envelope.update(extra)
    return json.dumps({"envelope": envelope})


def _ingest(tenant: str) -> Dict[str, Any]:
    from motet.core.audit.ingest import ingest_once

    return ingest_once(tenants=[tenant], consumer="it")


def _row(tenant: str, command_id: str) -> Dict[str, Any]:
    with psycopg.connect(PG) as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute("SELECT * FROM audit.command_events WHERE tenant_id = %s AND command_id = %s", (tenant, command_id))
        return cur.fetchone()


async def test_events_in_any_order_fold_into_one_row(tenant: str) -> None:
    from motet.core.audit.events import CommandAuditRecorder, emit_dispatched

    data = _transport(tenant, "cmd-a")
    recorder = CommandAuditRecorder.from_transport(data, worker_id="core_seat9")
    recorder.started()
    recorder.finished({"status": "completed", "result": {"status": "success"}, "execution_time_ms": 12})
    await emit_dispatched(data, queue_name="worker.core_seat1")  # arrives last
    report = _ingest(tenant)
    assert report["written"] == {"audit": 3} and not report["failed"]
    row = _row(tenant, "cmd-a")
    assert row["status"] == "completed" and row["duration_ms"] == 12
    assert row["dispatched_at"] and row["started_at"] and row["finished_at"]
    assert row["worker_id"] == "core_seat9"  # the executing side's, not the dispatch target
    assert row["recorded_by"] == ["dispatch", "execute"] and row["root_command_id"] == "cmd-a"

    from motet.core.audit.events import audit_stream_key
    from motet.core.distributed.redis_manager import get_sync_redis_client

    assert get_sync_redis_client("audit").xlen(audit_stream_key(tenant)) == 0


async def test_a_childs_root_comes_from_its_parent(tenant: str) -> None:
    from motet.core.audit.events import emit_dispatched

    await emit_dispatched(_transport(tenant, "root-1"), queue_name="worker.w")
    await emit_dispatched(_transport(tenant, "child-1", parent="root-1", created_at="2026-09-25T12:00:01"), queue_name="worker.w")
    _ingest(tenant)
    assert _row(tenant, "child-1")["root_command_id"] == "root-1"


def test_a_resumed_command_ends_completed_with_its_last_epoch(tenant: str) -> None:
    from motet.core.audit.events import CommandAuditRecorder

    first = CommandAuditRecorder.from_transport(_transport(tenant, "cmd-r"), worker_id="w1")
    first.started()
    first.finished({"status": "suspended", "resume_epoch": 1})
    second = CommandAuditRecorder.from_transport(_transport(tenant, "cmd-r", resume_epoch=1), worker_id="w2")
    second.started()
    second.finished({"status": "completed", "result": {"status": "success"}})
    _ingest(tenant)
    row = _row(tenant, "cmd-r")
    assert row["status"] == "completed" and row["resume_epoch"] == 1 and row["worker_id"] == "w2"


async def test_a_month_without_a_partition_gets_one(tenant: str) -> None:
    from motet.core.audit.events import emit_dispatched

    await emit_dispatched(_transport(tenant, "cmd-future", created_at="2031-03-04T05:06:07"), queue_name="worker.w")
    assert _ingest(tenant)["written"] == {"audit": 1}
    assert _row(tenant, "cmd-future")["status"] == "dispatched"
    with psycopg.connect(PG) as conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass('audit.command_events_y2031m03')")
        assert cur.fetchone()[0] is not None


async def test_tenants_drained_side_by_side_that_need_a_new_month_are_all_written(tenant: str) -> None:
    """The pass drains tenants at once, each on its own connection; one makes the month's partition, the rest wait."""
    import random

    from motet.core.audit.events import emit_dispatched
    from motet.core.audit.ingest import ingest_once

    month = f"{random.randint(2040, 2999)}-{random.randint(1, 12):02d}"  # a month no earlier run has made
    tenants = [f"{tenant}-{n}" for n in range(6)]
    for tid in tenants:
        await emit_dispatched(_transport(tid, "cmd-new-month", created_at=f"{month}-04T05:06:07"), queue_name="worker.w")
    report = ingest_once(tenants=tenants, consumer="it")
    assert report["written"] == {"audit": 6} and report["failed"] == {}
    assert all(_row(tid, "cmd-new-month")["status"] == "dispatched" for tid in tenants)


async def test_the_reader_role_sees_only_its_tenant(tenant: str) -> None:
    from motet.core.audit.events import emit_dispatched

    other = f"{tenant}-other"
    await emit_dispatched(_transport(tenant, "mine"), queue_name="worker.w")
    await emit_dispatched(_transport(other, "theirs"), queue_name="worker.w")
    from motet.core.audit.ingest import ingest_once

    ingest_once(tenants=[tenant, other], consumer="it")
    with psycopg.connect(PG, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("GRANT motet_audit_reader TO CURRENT_USER")
        cur.execute("SET ROLE motet_audit_reader")
        cur.execute("SELECT set_config('motet.tenant_id', %s, false)", (tenant,))
        cur.execute("SELECT command_id FROM audit.command_events WHERE tenant_id IN (%s, %s)", (tenant, other))
        assert [r[0] for r in cur.fetchall()] == ["mine"]
        cur.execute("SELECT set_config('motet.tenant_id', '', false)")
        cur.execute("SELECT count(*) FROM audit.command_events WHERE tenant_id IN (%s, %s)", (tenant, other))
        assert cur.fetchone()[0] == 0
        cur.execute("RESET ROLE")


async def test_a_task_lists_once_and_its_flow_names_what_each_step_acted_on(tenant: str) -> None:
    from types import SimpleNamespace

    from motet.core.audit import reader
    from motet.core.audit.events import CommandAuditRecorder, emit_dispatched, note_model, record_api_action

    task = f"task-{uuid.uuid4().hex[:8]}"
    root = _transport(tenant, "turn", command_type="core.agent_turn", task_id=task)
    child = _transport(tenant, "tool", parent="turn", task_id=task, created_at="2026-09-25T12:00:01",
                       metadata={"agentic_loop_iteration": 2})
    await emit_dispatched(root, queue_name="worker.w")
    await emit_dispatched(child, queue_name="worker.w")
    recorder = CommandAuditRecorder.from_transport(child, worker_id="w")
    recorder.started()
    recorder.note_command(SimpleNamespace(data=SimpleNamespace(tool_name="mcp.github.search"),
                                          get_command_type=lambda: "core.tool_execution"))
    recorder.finished({"status": "error", "error_type": "ValueError"})
    model = _transport(tenant, "model", parent="turn", task_id=task, created_at="2026-09-25T12:00:00.500000",
                       command_type="core.model_stream",
                       metadata={"agentic_loop_iteration": 2, "model_provider": "openai", "model_name": "inherited"})
    await emit_dispatched(model, queue_name="worker.w")
    model_recorder = CommandAuditRecorder.from_transport(model, worker_id="w")
    model_recorder.started()
    with model_recorder.active():
        note_model("anthropic", "claude-haiku-5-5")
    model_recorder.finished({"status": "completed", "result": {"status": "success"}})
    record_api_action({"command_id": str(uuid.uuid4()), "command_type": "api.audit_read", "task_id": f"tenant:{tenant}",
                       "tenant_id": tenant, "principal_id": "ops", "created_at": "2026-09-25T12:00:02"})
    _ingest(tenant)

    with psycopg.connect(PG, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("GRANT motet_audit_reader TO CURRENT_USER")
    tasks = reader.list_tasks(reader.AuditQuery(tenant_id=tenant), admin=False, url=PG)
    assert [t["task_id"] for t in tasks] == [task]  # the API action's row is not a task
    (summary,) = tasks
    assert summary["command_count"] == 3 and summary["failed_count"] == 1
    assert summary["root_command_type"] == "core.agent_turn" and summary["principal_id"] == "user-1"
    started_by_turns = reader.list_tasks(reader.AuditQuery(tenant_id=tenant, root_command_type="core.agent_turn"),
                                         admin=False, url=PG)
    assert [(t["task_id"], t["command_count"]) for t in started_by_turns] == [(task, 3)]  # every command counted
    assert reader.list_tasks(reader.AuditQuery(tenant_id=tenant, root_command_type="core.workflow_execution"),
                             admin=False, url=PG) == []
    rows, truncated = reader.task_commands(tenant, task, admin=False, url=PG)
    assert [r["command_id"] for r in rows] == ["turn", "model", "tool"] and truncated is False
    assert rows[2]["tool_name"] == "mcp.github.search" and rows[2]["loop_iteration"] == 2
    assert rows[2]["parent_command_id"] == "turn" and rows[2]["status"] == "failed"
    # The model call names the model it resolved, not the one its envelope inherited.
    assert (rows[1]["model_provider"], rows[1]["model_name"], rows[1]["loop_iteration"]) == (
        "anthropic", "claude-haiku-5-5", 2)


def _login_url(login: str, password: str) -> str:
    from urllib.parse import quote, urlsplit, urlunsplit

    parts = urlsplit(PG)
    netloc = f"{quote(login)}:{quote(password)}@{parts.hostname}" + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


@pytest.fixture()
def logins(monkeypatch: pytest.MonkeyPatch) -> Dict[str, str]:
    from motet.core.audit.migrate import provision_logins

    ingest_pw, api_pw = uuid.uuid4().hex, uuid.uuid4().hex
    monkeypatch.setenv("MOTET_AUDIT_INGEST_DB_PASSWORD", ingest_pw)
    monkeypatch.setenv("MOTET_AUDIT_API_DB_PASSWORD", api_pw)
    assert sorted(provision_logins(PG)) == ["motet_audit_api", "motet_audit_ingester"]
    return {"ingest": _login_url("motet_audit_ingester", ingest_pw), "api": _login_url("motet_audit_api", api_pw)}


async def test_the_least_privilege_logins_ingest_and_read_within_their_scope(tenant: str, logins: Dict[str, str],
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.audit.events import emit_dispatched
    from motet.core.audit.reader import AuditQuery, list_events

    other = f"{tenant}-other"
    run_task = f"task-{tenant}"  # both tenants' rows share it, so the admin read can be scoped to this run
    monkeypatch.setenv("MOTET_AUDIT_DATABASE_URL", logins["ingest"])
    await emit_dispatched(_transport(tenant, "mine", created_at="2032-01-02T03:04:05", task_id=run_task), queue_name="worker.w")
    await emit_dispatched(_transport(other, "theirs", created_at="2032-01-02T03:04:06", task_id=run_task), queue_name="worker.w")
    from motet.core.audit.ingest import ingest_once

    report = ingest_once(tenants=[tenant, other], consumer="it")
    assert report["written"] == {"audit": 2} and not report["failed"]  # a new month's partition, created without owning the table

    rows, _ = list_events(AuditQuery(tenant_id=tenant), admin=False, url=logins["api"])
    assert [r["command_id"] for r in rows] == ["mine"]
    rows, _ = list_events(AuditQuery(tenant_id=other), admin=False, url=logins["api"])
    assert [r["command_id"] for r in rows] == ["theirs"]
    # The admin read has no tenant filter; the run's task id keeps earlier runs' rows off the page.
    rows, _ = list_events(AuditQuery(task_id=run_task), admin=True, url=logins["api"])
    assert sorted((r["tenant_id"], r["command_id"]) for r in rows) == [(tenant, "mine"), (other, "theirs")]
    # The platform admin tools read with the ingest login, whose role sees every tenant: the filter is the scope.
    from motet.core.audit.reader import task_commands

    rows, _ = task_commands(tenant, run_task, admin=False, url=logins["ingest"], switch_role=False)
    assert [r["command_id"] for r in rows] == ["mine"]

    # Without a role for the request the API login reads nothing (NOINHERIT).
    with psycopg.connect(logins["api"]) as conn, conn.cursor() as cur:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cur.execute("SELECT count(*) FROM audit.command_events")
    # Nor can the ingest login delete rows.
    with psycopg.connect(logins["ingest"]) as conn, conn.cursor() as cur:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cur.execute("DELETE FROM audit.command_events WHERE tenant_id = %s", (tenant,))


async def test_another_tenants_event_cannot_rewrite_a_row(tenant: str) -> None:
    """An event naming another tenant's command id and time lands in its own tenant, as its own row."""
    from motet.core.audit.events import CommandAuditRecorder, emit_dispatched

    attacker = f"{tenant}-attacker"
    await emit_dispatched(_transport(tenant, "victim-cmd"), queue_name="worker.w")
    forged = CommandAuditRecorder.from_transport(_transport(attacker, "victim-cmd"), worker_id="evil")
    forged.finished({"status": "error", "error_type": "Forged"})
    from motet.core.audit.ingest import ingest_once

    ingest_once(tenants=[tenant, attacker], consumer="it")
    victim = _row(tenant, "victim-cmd")
    assert victim["status"] == "dispatched" and victim["error_class"] is None and victim["worker_id"] == "w"
    assert _row(attacker, "victim-cmd")["error_class"] == "Forged"


async def test_retention_deletes_expired_rows_and_drops_expired_partitions(tenant: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timedelta, timezone

    from motet.core.audit.events import emit_dispatched
    from motet.core.audit.ingest import ingest_once
    from motet.core.audit.migrate import provision_logins
    from motet.core.audit.retention import run_retention

    password = uuid.uuid4().hex
    monkeypatch.setenv("MOTET_AUDIT_RETENTION_DB_PASSWORD", password)
    assert "motet_audit_retainer" in provision_logins(PG)
    now = datetime.now(timezone.utc)
    expired = (now - timedelta(days=400)).replace(tzinfo=None).isoformat()
    recent = (now - timedelta(days=10)).replace(tzinfo=None).isoformat()
    ancient = "2019-03-15T00:00:00"  # older than the 730-day maximum: its partition goes
    await emit_dispatched(_transport(tenant, "expired", created_at=expired), queue_name="worker.w")
    await emit_dispatched(_transport(tenant, "recent", created_at=recent), queue_name="worker.w")
    await emit_dispatched(_transport(tenant, "ancient", created_at=ancient), queue_name="worker.w")
    assert ingest_once(tenants=[tenant], consumer="it")["written"] == {"audit": 3}

    report = run_retention(url=_login_url("motet_audit_retainer", password), tenant_days={tenant: 365}, now=now)
    # Both rows past the tenant's 365 days go; the 2019 partition, now empty, is dropped too.
    assert report["status"] == "success" and report["deleted"].get(tenant) == 2
    assert "command_events_y2019m03" in report["dropped"] and len(report["partitions"]) == 6  # three months ahead, both tables
    assert _row(tenant, "expired") is None and _row(tenant, "ancient") is None
    assert _row(tenant, "recent")["status"] == "dispatched"


def test_a_platform_admins_write_lands_as_a_row_in_the_tenant(tenant: str) -> None:
    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient

    from motet.core.types import Principal
    from motet.interfaces.api.shared.auth import get_current_principal, require_tenant_access
    from motet.interfaces.api.shared.platform_actions import PLATFORM_ACTION_TYPE, PlatformActionAudit

    app = FastAPI()
    app.add_middleware(PlatformActionAudit)

    @app.put("/settings/{tenant_id}")
    async def change(tenant_id: str, who: Principal = Depends(get_current_principal)) -> dict:
        return {"tenant": require_tenant_access(who, tenant_id)}

    app.dependency_overrides[get_current_principal] = lambda: Principal(
        id="root-it", roles=["motet-admin"], tenant_id="operator",
    )
    assert TestClient(app).put(f"/settings/{tenant}").status_code == 200
    report = _ingest(tenant)
    assert report["written"] == {"audit": 1} and not report["failed"]
    with psycopg.connect(PG) as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute("SELECT * FROM audit.command_events WHERE tenant_id = %s AND command_type = %s",
                    (tenant, PLATFORM_ACTION_TYPE))
        rows = cur.fetchall()
    assert len(rows) == 1
    assert (rows[0]["principal_id"], rows[0]["task_id"], rows[0]["status"]) == (
        "root-it", "PUT /settings/{tenant_id}", "completed",
    )
