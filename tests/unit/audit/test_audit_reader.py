"""
Motet - Command Audit Reader and API Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-13

Description:
    The read side of the command audit record. A tenant read runs under
    motet_audit_reader with motet.tenant_id set; a platform admin's read
    runs under motet_audit_admin. Pages are newest first with a keyset
    cursor. The API holds a user to their own commands (another
    principal's is 403), lets a tenant admin see the tenant, lets a
    platform admin read any tenant or all of them and records a read
    beyond their own tenant, answers 400 for a bad cursor and 503 when it
    cannot read the record. The task reads hold the same scopes: the task
    list folds rows into tasks over a 24-hour default window and leaves out
    API actions, and a task's flow returns its commands with the graph and
    summary built from metadata only (404 when none are in scope). The task
    list can keep the tasks one root command type started. The platform
    worker reads under its own login (no role switch) with the tenant as
    the query's filter.

Dependencies:
    - motet.core.audit.reader: build_query, build_task_query, list_events, cursors
    - motet.core.audit.task_flow: the flow graph and summary
    - motet.interfaces.api.v1.audit: the router on a bare FastAPI app

Usage:
    pytest tests/unit/audit/test_audit_reader.py -q

Notes:
    - The database is a recording fake; row-level security itself is
      covered by the Docker integration test.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.audit import reader
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal

T0 = datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc)


def _row(i: int) -> tuple:
    values: Dict[str, Any] = {c: None for c in reader.COLUMNS}
    values.update(created_at=T0.replace(minute=59 - i), command_id=f"cmd-{i}", status="completed",
                  tenant_id="acme", recorded_by=["dispatch", "execute"])
    return tuple(values[c] for c in reader.COLUMNS)


class _Conn:
    def __init__(self, rows: List[tuple]) -> None:
        self.rows = rows
        self.statements: List[tuple] = []

    def __enter__(self) -> "_Conn":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    @contextmanager
    def transaction(self):
        yield

    @contextmanager
    def cursor(self):
        conn = self

        class _Cur:
            def execute(self, statement: Any, params: Any = None) -> None:
                conn.statements.append((statement, params))

            def fetchall(self) -> List[tuple]:
                return conn.rows

        yield _Cur()


def test_a_tenant_read_runs_under_the_reader_role_scoped_to_the_tenant() -> None:
    conn = _Conn([_row(i) for i in range(3)])
    rows, cursor = reader.list_events(reader.AuditQuery(tenant_id="acme", limit=5), admin=False,
                                      connect=lambda *a, **k: conn, url="postgresql://x")
    assert conn.statements[0][0] == "SET LOCAL ROLE motet_audit_reader"
    assert conn.statements[1] == ("SELECT set_config('motet.tenant_id', %s, true)", ("acme",))
    assert [r["command_id"] for r in rows] == ["cmd-0", "cmd-1", "cmd-2"] and cursor is None


def test_an_admin_read_runs_under_the_admin_role_and_pages_with_a_cursor() -> None:
    conn = _Conn([_row(i) for i in range(3)])  # limit 2 + 1 fetched: there is a next page
    rows, cursor = reader.list_events(reader.AuditQuery(limit=2), admin=True,
                                      connect=lambda *a, **k: conn, url="postgresql://x")
    assert conn.statements[0][0] == "SET LOCAL ROLE motet_audit_admin" and len(rows) == 2
    assert reader.decode_cursor(cursor) == (rows[-1]["created_at"], "acme", "cmd-1")
    query, params = reader.build_query(reader.AuditQuery(tenant_id="acme", status="failed", cursor=cursor, limit=2))
    assert params["tenant_id"] == "acme" and params["status"] == "failed" and params["limit"] == 3
    assert params["cursor_id"] == "cmd-1"


def test_the_access_views_keep_the_exceptions_or_every_file_read() -> None:
    def _text(query: object) -> str:
        return query.as_string(None)  # type: ignore[attr-defined]

    query, params = reader.build_query(reader.AuditQuery(
        tenant_id="acme", subject_id="ada", access_basis="case", grant_id="case-1", reads=reader.READS_EXCEPTIONS))
    assert params["subject_id"] == "ada" and params["access_basis"] == "case" and params["grant_id"] == "case-1"
    assert "access_basis = ANY" in _text(query) and "project_share" not in params["exceptional_bases"]
    assert set(params["exceptional_bases"]) == {"case", "reason", "support_share", "approval", "review"}
    files, _ = reader.build_query(reader.AuditQuery(tenant_id="acme", reads=reader.READS_FILES))
    assert "left(item_ref, 5) = 'file:'" in _text(files) and "access_basis IS NOT NULL" in _text(files)
    plain, _ = reader.build_query(reader.AuditQuery(tenant_id="acme"))
    assert "access_basis" not in _text(plain).split("WHERE", 1)[-1]
    with pytest.raises(ValueError):
        reader.build_query(reader.AuditQuery(tenant_id="acme", reads="everything"))


def test_the_credential_view_keeps_credential_reads_and_what_used_an_entry() -> None:
    from motet.core.audit.events import CREDENTIAL_READ_PREFIX, ENTRY_USE_PREFIX

    assert reader.CREDENTIAL_READ_TYPE_PREFIX == CREDENTIAL_READ_PREFIX
    query, params = reader.build_query(reader.AuditQuery(
        tenant_id="acme", principal_id="ada", command_type=f"{ENTRY_USE_PREFIX}github",
        reads=reader.READS_CREDENTIALS, recorded_by="mcp:github"))
    text = query.as_string(None)  # type: ignore[attr-defined]
    assert "left(COALESCE(command_type, ''), 16) = %(credential_read_prefix)s" in text
    assert "%(recorded_by)s = ANY(recorded_by)" in text
    assert params["credential_read_prefix"] == "credential_read:" and params["recorded_by"] == "mcp:github"
    assert (params["principal_id"], params["command_type"]) == ("ada", "credential_read:lockbox:github")
    plain, plain_params = reader.build_query(reader.AuditQuery(tenant_id="acme"))
    assert "recorded_by" not in plain_params and "credential_read_prefix" not in plain_params


def test_a_tenant_read_needs_a_tenant_and_a_bad_cursor_is_refused() -> None:
    with pytest.raises(ValueError):
        reader.list_events(reader.AuditQuery(), admin=False, connect=lambda *a, **k: _Conn([]), url="postgresql://x")
    with pytest.raises(ValueError):
        reader.decode_cursor("not-a-cursor")


USER = Principal(id="acme-user", roles=["user"], tenant_id="acme", project_id="default")
TENANT_ADMIN = Principal(id="acme-lead", roles=["user", "tenant-admin"], tenant_id="acme", project_id="default")
PLATFORM_ADMIN = Principal(id="motet-admin", roles=["motet-admin"], tenant_id="operator", project_id="default")


def _get(principal: Principal, params: Optional[Dict[str, str]] = None, *, rows: Optional[List[Dict[str, Any]]] = None,
         url: str = "postgresql://x", error: Optional[Exception] = None) -> tuple:
    import motet.interfaces.api.v1.audit as audit_module

    app = FastAPI()
    app.include_router(audit_module.router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    calls: List[tuple] = []
    reads: List[tuple] = []

    def _list(query: reader.AuditQuery, *, admin: bool) -> tuple:
        calls.append((query, admin))
        if error:
            raise error
        return rows or [], None

    with patch("motet.core.audit.reader.list_events", side_effect=_list), \
            patch("motet.core.audit.reader.read_database_url", return_value=url), \
            patch("motet.core.audit.reader.record_admin_read", side_effect=lambda *a: reads.append(a)):
        response = TestClient(app).get("/api/v1/audit", params=params or {})
    return response, calls, reads


def test_a_user_sees_only_their_own_commands() -> None:
    response, calls, reads = _get(USER)
    assert response.status_code == 200
    ((query, admin),) = calls
    assert (query.tenant_id, query.principal_id, admin) == ("acme", "acme-user", False) and reads == []
    assert _get(USER, {"principal_id": "someone-else"})[0].status_code == 403
    assert _get(USER, {"tenant_id": "globex"})[0].status_code == 403


def test_the_credential_view_and_what_used_an_entry_reach_the_query() -> None:
    response, calls, _ = _get(TENANT_ADMIN, {"reads": "credentials", "used_by": " mcp:github ",
                                             "command_type": "credential_read:lockbox:github"})
    assert response.status_code == 200
    query = calls[0][0]
    assert (query.reads, query.recorded_by, query.command_type) == (
        "credentials", "mcp:github", "credential_read:lockbox:github")
    assert _get(TENANT_ADMIN)[1][0][0].recorded_by is None
    assert _get(TENANT_ADMIN, {"reads": "everything"})[0].status_code == 422


def test_a_tenant_admin_sees_the_tenant() -> None:
    response, calls, _ = _get(TENANT_ADMIN, {"principal_id": "acme-user"})
    assert response.status_code == 200 and calls[0][0].principal_id == "acme-user"
    assert _get(TENANT_ADMIN)[1][0][0].principal_id is None


def test_a_platform_admin_reads_every_tenant_and_the_read_is_recorded() -> None:
    row = {c: None for c in reader.COLUMNS}
    row.update(created_at=T0, command_id="cmd-1", status="completed", tenant_id="acme", recorded_by=["execute"],
               project_id="research")
    response, calls, reads = _get(PLATFORM_ADMIN, rows=[row])
    assert response.status_code == 200 and response.json()["events"][0]["command_id"] == "cmd-1"
    assert response.json()["events"][0]["project_id"] == "research"
    assert (calls[0][0].tenant_id, calls[0][1]) == (None, True)
    assert reads == [("motet-admin", None, "api.audit_read")]
    _, calls, reads = _get(PLATFORM_ADMIN, {"tenant_id": "acme"})
    assert calls[0][0].tenant_id == "acme" and reads == [("motet-admin", "acme", "api.audit_read")]


def test_a_tenant_admin_reads_the_access_rows_filtered_by_person_basis_and_case() -> None:
    response, calls, _ = _get(TENANT_ADMIN, {"reads": "exceptions", "subject_id": "ada", "access_basis": "case",
                                             "grant_id": "case-1"})
    assert response.status_code == 200
    query = calls[0][0]
    assert (query.reads, query.subject_id, query.access_basis, query.grant_id) == ("exceptions", "ada", "case", "case-1")
    assert _get(TENANT_ADMIN, {"reads": "files", "access_basis": "project_share"})[1][0][0].reads == "files"
    assert _get(TENANT_ADMIN, {"access_basis": "owner"})[0].status_code == 422  # an owner's reads are not recorded
    assert _get(TENANT_ADMIN, {"reads": "everything"})[0].status_code == 422


def test_errors_map_to_400_and_503() -> None:
    assert _get(USER, error=ValueError("invalid cursor"))[0].status_code == 400
    assert _get(USER, url="")[0].status_code == 503
    assert _get(USER, error=RuntimeError("db down"))[0].status_code == 503



def _audit_row(command_id: str, **extra: Any) -> Dict[str, Any]:
    row = {c: None for c in reader.COLUMNS}
    row.update(created_at=T0, command_id=command_id, status="completed", tenant_id="acme", recorded_by=["execute"],
               task_id="t1", principal_id="acme-user")
    row.update(extra)
    return row


def _tasks(principal: Principal, params: Optional[Dict[str, str]] = None, *, path: str = "/api/v1/audit/tasks",
           rows: Optional[List[Dict[str, Any]]] = None) -> tuple:
    import motet.interfaces.api.v1.audit as audit_module

    app = FastAPI()
    app.include_router(audit_module.router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    calls: List[tuple] = []
    reads: List[tuple] = []

    def _list_tasks(query: reader.AuditQuery, *, admin: bool) -> list:
        calls.append((query, admin))
        return rows or []

    def _task_commands(tenant_id: Any, task_id: str, *, admin: bool, principal_id: Any = None) -> tuple:
        calls.append(((tenant_id, task_id, principal_id), admin))
        return rows or [], False

    with patch("motet.core.audit.reader.list_tasks", side_effect=_list_tasks), \
            patch("motet.core.audit.reader.task_commands", side_effect=_task_commands), \
            patch("motet.core.audit.reader.read_database_url", return_value="postgresql://x"), \
            patch("motet.core.audit.reader.record_admin_read", side_effect=lambda *a: reads.append(a)):
        response = TestClient(app).get(path, params=params or {})
    return response, calls, reads


def test_the_task_list_holds_the_audit_scopes_and_a_default_window() -> None:
    row = {"tenant_id": "acme", "task_id": "t1", "started_at": T0, "last_at": T0, "command_count": 3,
           "failed_count": 1, "root_command_type": "core.agent_turn", "root_status": None,
           "principal_id": "acme-user", "conversation_id": "c1", "project_id": "default"}
    response, calls, reads = _tasks(USER, rows=[row])
    assert response.status_code == 200
    body = response.json()
    assert body["tasks"][0]["status"] == "unknown" and body["tasks"][0]["failed_count"] == 1
    ((query, admin),) = calls
    assert (query.tenant_id, query.principal_id, admin) == ("acme", "acme-user", False) and reads == []
    assert query.since is not None and (datetime.now(timezone.utc) - query.since).total_seconds() > 23 * 3600
    assert _tasks(USER, {"principal_id": "someone-else"})[0].status_code == 403
    _, calls, reads = _tasks(PLATFORM_ADMIN, {"tenant_id": "acme"})
    assert calls[0][1] is True and reads == [("motet-admin", "acme", "api.audit_read")]


def test_a_tasks_flow_is_built_from_metadata_and_scoped() -> None:
    rows = [_audit_row("turn", command_type="core.agent_turn", duration_ms=900),
            _audit_row("tool", command_type="core.tool_execution", parent_command_id="turn", tool_name="mcp.github.search",
                 loop_iteration=1, status="failed", duration_ms=300)]
    response, calls, _ = _tasks(USER, path="/api/v1/audit/tasks/t1", rows=rows)
    assert response.status_code == 200
    body = response.json()
    assert [c["command_id"] for c in body["commands"]] == ["turn", "tool"]
    assert body["commands"][1]["tool_name"] == "mcp.github.search"
    assert body["execution_flow"]["edges"] == [{"source": "turn", "target": "tool", "type": "triggers"}]
    assert body["summary"]["status_breakdown"] == {"completed": 1, "failed": 1}
    assert body["summary"]["slowest_command"]["command_id"] == "turn"
    assert calls == [(("acme", "t1", "acme-user"), False)]  # a user reads only their own commands of the task
    assert _tasks(TENANT_ADMIN, path="/api/v1/audit/tasks/t1")[1] == [(("acme", "t1", None), False)]
    assert _tasks(USER, path="/api/v1/audit/tasks/none")[0].status_code == 404


def test_the_task_query_leaves_out_rows_only_the_api_recorded_and_filters_its_scope() -> None:
    query, params = reader.build_task_query(reader.AuditQuery(tenant_id="acme", principal_id="u1", limit=500))
    text = query.as_string(None) if hasattr(query, "as_string") else str(query)
    assert "left(COALESCE(command_type, ''), 4) <> 'api.'" in text and "GROUP BY tenant_id, task_id" in text
    # Settings changes ("approvers:acme", "tool_policy:acme") are recorded by the API alone and are not runs.
    assert "HAVING bool_or(recorded_by <> ARRAY['api']::text[])" in text
    assert params["limit"] == reader.MAX_LIMIT and params["tenant_id"] == "acme" and params["principal_id"] == "u1"


def test_a_resumable_commands_slices_are_one_command_in_its_flow() -> None:
    from datetime import timedelta

    from motet.core.audit.task_flow import flow_graph, flow_summary, merge_slices

    def at(seconds: float) -> datetime:
        return T0 + timedelta(seconds=seconds)

    rows = [
        _audit_row("turn", command_type="core.agent_turn", status="suspended", created_at=at(0), duration_ms=100,
                   resume_epoch=0, started_at=at(0), finished_at=at(0.1)),
        _audit_row("model", command_type="core.model_stream", parent_command_id="turn", created_at=at(0.2),
                   duration_ms=400, loop_iteration=1),
        _audit_row("turn", command_type="core.agent_turn", status="completed", created_at=at(1), duration_ms=50,
                   resume_epoch=1, loop_iteration=2, started_at=at(1), finished_at=at(1.05)),
    ]
    commands = merge_slices(rows)
    assert [c["command_id"] for c in commands] == ["turn", "model"]
    turn = commands[0]
    assert (turn["status"], turn["duration_ms"], turn["resume_epoch"], turn["loop_iteration"]) == (
        "completed", 150, 1, 2)
    assert turn["started_at"] == at(0) and turn["finished_at"] == at(1.05)
    graph = flow_graph(commands)
    assert [n["id"] for n in graph["nodes"]] == ["turn", "model"] and len(graph["edges"]) == 1
    assert flow_summary(commands)["status_breakdown"] == {"completed": 2}


def test_the_task_query_counts_commands_not_slices_and_takes_the_roots_latest_status() -> None:
    query, _ = reader.build_task_query(reader.AuditQuery(tenant_id="acme"))
    text = query.as_string(None) if hasattr(query, "as_string") else str(query)
    assert "count(DISTINCT command_id)" in text and "array_agg(status ORDER BY created_at DESC)" in text


def _sql(query: Any) -> str:
    return query.as_string(None) if hasattr(query, "as_string") else str(query)


def test_the_task_list_keeps_the_tasks_one_command_type_started() -> None:
    query, params = reader.build_task_query(reader.AuditQuery(tenant_id="acme", root_command_type="core.agent_turn"))
    text = _sql(query)
    assert params["root_command_type"] == "core.agent_turn"
    having = text.split(" HAVING ", 1)[1].split(" AND ", 1)[1]
    assert having.startswith("(array_agg(command_type ORDER BY created_at) FILTER (WHERE (command_id = root_command_id")
    assert "count(DISTINCT command_id)" in text  # a kept task still counts every command it ran
    unfiltered, unfiltered_params = reader.build_task_query(reader.AuditQuery(tenant_id="acme"))
    assert "root_command_type" not in _sql(unfiltered) and "root_command_type" not in unfiltered_params
    _, calls, _ = _tasks(TENANT_ADMIN, {"root_command_type": "core.workflow_execution"})
    assert calls[0][0].root_command_type == "core.workflow_execution"


def test_the_platform_worker_reads_under_its_own_login_with_the_tenant_as_filter() -> None:
    conn = _Conn([_row(0)])
    rows, more = reader.task_commands("acme", "t1", admin=False, connect=lambda *a, **k: conn,
                                      url="postgresql://ingest", switch_role=False)
    statement, params = conn.statements[0]  # no SET ROLE: the ingest login's own role reads every tenant
    assert "SET LOCAL ROLE" not in _sql(statement) and params["tenant_id"] == "acme" and params["task_id"] == "t1"
    assert [r["command_id"] for r in rows] == ["cmd-0"] and more is False
    conn = _Conn([])
    reader.list_tasks(reader.AuditQuery(tenant_id="acme"), admin=False, connect=lambda *a, **k: conn,
                      url="postgresql://ingest", switch_role=False)
    assert len(conn.statements) == 1 and conn.statements[0][1]["tenant_id"] == "acme"
    _, params = reader.build_query(reader.AuditQuery(worker_id="core_w1"))
    assert params["worker_id"] == "core_w1"


def test_a_platform_admins_read_beyond_their_own_organization_is_noted_the_same_everywhere() -> None:
    reads: List[Any] = []
    with patch("motet.core.audit.reader.record_admin_read", side_effect=lambda *a: reads.append(a)):
        reader.note_cross_tenant_read("root", "operator", "acme", platform_admin=True, command_type="api.health_read")
        reader.note_cross_tenant_read("root", "operator", None, platform_admin=True)       # every organization
        reader.note_cross_tenant_read("root", "operator", " Operator ", platform_admin=True)  # its own, spelled loosely
        reader.note_cross_tenant_read("ada", "acme", "acme", platform_admin=False)
    assert reads == [("root", "acme", "api.health_read"), ("root", None, "api.audit_read")]
