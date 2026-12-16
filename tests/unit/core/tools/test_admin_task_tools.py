"""
Motet - Admin task tools on the audit record

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    ``motet_admin.get_task_history``, ``search_tasks``, ``get_task_detail``,
    ``get_task_flow`` and the recent commands of ``get_worker_detail`` read
    the command audit record on the platform worker, with its ingest login
    (no role switch) and the caller's tenant as the query's filter. Their
    results are metadata only: task rows, a task's commands (a resumable
    command's slices merged), its summary and, for the flow, its graph;
    never inputs, results or events. Datetimes reach the result as ISO
    text. Without the audit URL the tools answer an error.

Dependencies:
    - motet.core.tools.builtin.admin_tools: the reads under test
    - motet.core.audit.reader: patched list_tasks / task_commands / list_events

Usage:
    pytest tests/unit/core/tools/test_admin_task_tools.py -q
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from motet.core.audit import reader
from motet.core.tools.builtin import admin_tools

pytestmark = pytest.mark.unit

T0 = datetime(2026, 10, 24, 12, 0, tzinfo=timezone.utc)
CALLER = {"tenant_id": "operator", "project_id": "default", "principal_id": "motet-admin", "roles": ["motet-admin"]}


def _task(task_id: str, root_status: str = "completed") -> Dict[str, Any]:
    return {"tenant_id": "operator", "task_id": task_id, "started_at": T0, "last_at": T0, "command_count": 2,
            "failed_count": 0, "root_command_type": "core.agent_turn", "root_status": root_status,
            "principal_id": "motet-admin", "conversation_id": "c1", "project_id": "default"}


def _command(command_id: str, **extra: Any) -> Dict[str, Any]:
    row: Dict[str, Any] = {c: None for c in reader.COLUMNS}
    row.update(created_at=T0, command_id=command_id, command_type="core.agent_turn", status="completed",
               tenant_id="operator", task_id="t1", recorded_by=["execute"], duration_ms=10)
    row.update(extra)
    return row


@pytest.fixture()
def calls(monkeypatch: pytest.MonkeyPatch) -> List[tuple]:
    seen: List[tuple] = []
    monkeypatch.setattr(admin_tools, "_runtime_context", lambda: dict(CALLER))
    monkeypatch.setattr("motet.core.audit.ingest.audit_database_url", lambda: "postgresql://ingest")

    def _list_tasks(query: reader.AuditQuery, **kw: Any) -> List[Dict[str, Any]]:
        seen.append(("list_tasks", query, kw))
        return [_task("t-aaaa1111"), _task("t-bbbb2222", "failed")]

    def _task_commands(tenant_id: str, task_id: str, **kw: Any) -> tuple:
        seen.append(("task_commands", (tenant_id, task_id), kw))
        if task_id == "none":
            return [], False
        later = T0 + timedelta(seconds=1)
        return [_command("turn", status="suspended", resume_epoch=0),
                _command("tool", command_type="core.tool_execution", parent_command_id="turn",
                         tool_name="mcp.github.search", loop_iteration=1),
                _command("turn", created_at=later, resume_epoch=1, loop_iteration=2)], False

    def _list_events(query: reader.AuditQuery, **kw: Any) -> tuple:
        seen.append(("list_events", query, kw))
        return [_command("c1", worker_id="core_w1")], None

    monkeypatch.setattr(reader, "list_tasks", _list_tasks)
    monkeypatch.setattr(reader, "task_commands", _task_commands)
    monkeypatch.setattr(reader, "list_events", _list_events)
    return seen


def test_task_history_reads_the_callers_tenant_on_the_ingest_login(calls: List[tuple]) -> None:
    answer = admin_tools.run_get_task_history({"started_by": "core.agent_turn", "hours": 6, "limit": 10})
    assert answer["status"] == "success"
    ((name, query, kw),) = calls
    assert name == "list_tasks" and query.tenant_id == "operator" and query.root_command_type == "core.agent_turn"
    assert kw == {"admin": False, "url": "postgresql://ingest", "switch_role": False} and query.limit == 10
    assert 5.9 * 3600 < (datetime.now(timezone.utc) - query.since).total_seconds() < 6.1 * 3600
    task = answer["result"]["tasks"][0]
    assert task["started_at"] == T0.isoformat() and task["status"] == "completed"


def test_a_status_or_id_fragment_filters_the_window(calls: List[tuple]) -> None:
    failed = admin_tools.run_get_task_history({"status": "failed", "limit": 5})["result"]
    assert [t["task_id"] for t in failed["tasks"]] == ["t-bbbb2222"]
    assert calls[0][1].limit == reader.MAX_LIMIT  # filtered after the read, so the read takes the most it can
    found = admin_tools.run_search_tasks({"task_id_contains": "AAAA"})["result"]
    assert [t["task_id"] for t in found["tasks"]] == ["t-aaaa1111"]


def test_a_tasks_detail_and_flow_are_metadata_only(calls: List[tuple]) -> None:
    detail = admin_tools.run_get_task_detail({"task_id": "t1"})["result"]
    assert calls[0] == ("task_commands", ("operator", "t1"),
                        {"admin": False, "url": "postgresql://ingest", "switch_role": False})
    assert [c["command_id"] for c in detail["commands"]] == ["turn", "tool"]  # the turn's slices are one command
    assert detail["commands"][0]["status"] == "completed" and detail["commands"][1]["loop_iteration"] == 1
    assert detail["summary"]["total_commands"] == 2 and "execution_flow" not in detail
    flow = admin_tools.run_get_task_flow({"task_id": "t1", "command_limit": 1})["result"]
    assert flow["truncated"] is True and [c["command_id"] for c in flow["commands"]] == ["turn"]
    assert flow["summary"]["total_commands"] == 2 and [n["id"] for n in flow["execution_flow"]["nodes"]] == ["turn"]
    text = str(flow) + str(detail)
    for absent in ("inputs", "results", "events", "command_data"):
        assert f"'{absent}'" not in text
    assert admin_tools.run_get_task_detail({"task_id": "none"})["status"] == "error"


def test_a_workers_recent_commands_cover_every_tenant(calls: List[tuple]) -> None:
    rows = admin_tools._worker_commands("core_w1", limit=5)
    ((name, query, kw),) = calls
    assert name == "list_events" and query.worker_id == "core_w1" and query.tenant_id is None
    assert kw == {"admin": True, "url": "postgresql://ingest", "switch_role": False}
    assert rows == [{"command_id": "c1", "command_type": "core.agent_turn", "task_id": "t1", "tenant_id": "operator",
                     "status": "completed", "created_at": T0.isoformat(), "duration_ms": 10, "tool_name": None,
                     "workflow_id": None, "model_name": None, "error_class": None}]


def test_without_the_audit_url_the_task_tools_answer_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin_tools, "_runtime_context", lambda: dict(CALLER))
    with patch("motet.core.audit.ingest.audit_database_url", return_value=""):
        answer = admin_tools.run_get_task_history({})
    assert answer["status"] == "error" and "MOTET_AUDIT_DATABASE_URL" in answer["error"]
