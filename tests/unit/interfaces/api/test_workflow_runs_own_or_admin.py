"""
Motet - Workflow run routes: a person's own runs, and the organization's admin

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    The run routes under ``/api/v1/workflows/runs`` act on the caller's own
    runs. The organization's admin lists, reads, watches, pauses and cancels
    any person's run in the project, and resumes none but their own: a
    resume answers for the run's person. These tests hold each route to
    that, by the command it sends and by what it answers.

Dependencies:
    - motet.interfaces.api.v1.workflows: the router, on a bare FastAPI app
    - global_invoker.execute_command, load_workflow_checkpoint and
      workflow_run_frames, patched

Usage:
    pytest tests/unit/interfaces/api/test_workflow_runs_own_or_admin.py -q

Notes:
    - Nothing is dispatched: the invoker records the command it was handed.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.security.platform_roles import TENANT_ADMIN_ROLE
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal

ALICE = Principal(id="alice", roles=["user"], tenant_id="acme", project_id="default")
BOB = Principal(id="bob", roles=["user"], tenant_id="acme", project_id="default")
ADMIN = Principal(id="carol", roles=["user", TENANT_ADMIN_ROLE], tenant_id="acme", project_id="default")
# Another organization's admin: every request of theirs is scoped to their own organization.
OTHER_ADMIN = Principal(id="dave", roles=[TENANT_ADMIN_ROLE], tenant_id="globex", project_id="default")

RUNS = "/api/v1/workflows/runs"


def _client(principal: Principal) -> TestClient:
    from motet.interfaces.api.v1.workflows import router

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


@pytest.fixture()
def sent(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """Alice's paused run ``wr-1``, and the commands the routes hand the invoker."""
    from motet.core.workers import global_invoker

    commands: List[Dict[str, Any]] = []
    summary = {"workflow_run_id": "wr-1", "principal_id": "alice", "status": "paused"}
    runs = {"wr-1": SimpleNamespace(task_id="task-a", status=SimpleNamespace(value="paused"), principal_id="alice",
                                    summary=lambda: summary)}
    monkeypatch.setattr("motet.core.workflow.checkpoint.load_workflow_checkpoint",
                        lambda **kw: runs.get(kw["workflow_run_id"]) if kw["tenant_id"] == "acme" else None)

    def _execute(command: Any) -> Dict[str, Any]:
        context = command.distributed_context
        commands.append({"type": command.get_command_type(), "as": context.principal_id, "tenant": context.tenant_id})
        if command.get_command_type() == "core.resume_workflow" and context.principal_id != "alice":
            return {"status": "error", "error": {"message": "resume_workflow: 'wr-1' belongs to a different principal"}}
        return {"status": "success", "result": {"data": {"runs": [summary], "count": 1, "status": "paused"}}}

    monkeypatch.setattr(global_invoker, "execute_command", _execute)

    async def _frames(workflow_run_id: str, tenant_id: str, project_id: str, **kw: Any) -> Any:
        yield b"id: task-a:1-0\nevent: task_end\ndata: {\"status\": \"paused\"}\n\n"

    monkeypatch.setattr("motet.interfaces.api.shared.task_stream_sse.workflow_run_frames", _frames)
    return commands


@pytest.mark.parametrize("principal, command", [
    (ALICE, "core.workflow_runs_list"),
    (BOB, "core.workflow_runs_list"),
    (ADMIN, "core.workflow_runs_list_all"),
    (OTHER_ADMIN, "core.workflow_runs_list_all"),  # of globex, as the tenant below shows
])
def test_the_list_is_the_callers_own_runs_and_everyones_for_the_organizations_admin(
        sent: List[Dict[str, Any]], principal: Principal, command: str) -> None:
    assert _client(principal).get(RUNS).status_code == 200
    assert sent == [{"type": command, "as": principal.id, "tenant": principal.tenant_id}]


def test_a_run_is_read_and_watched_by_its_person_and_the_admin_and_refused_another_member(
        sent: List[Dict[str, Any]]) -> None:
    for principal in (ALICE, ADMIN):
        assert _client(principal).get(f"{RUNS}/wr-1").json()["principal_id"] == "alice"
        assert b"event: task_end" in _client(principal).get(f"{RUNS}/wr-1/events").content
    for path in (f"{RUNS}/wr-1", f"{RUNS}/wr-1/events"):
        assert _client(BOB).get(path).status_code == 403
        assert _client(OTHER_ADMIN).get(path).status_code == 404  # another organization has no such run
        assert _client(ADMIN).get(path.replace("wr-1", "wr-9")).status_code == 404
    assert sent == []


@pytest.mark.parametrize("action", ["pause", "cancel"])
@pytest.mark.parametrize("principal, command", [
    (ALICE, "core.workflow_run_control"),
    (BOB, "core.workflow_run_control"),  # which refuses a run that is not the caller's
    (ADMIN, "core.workflow_run_control_any"),
    (OTHER_ADMIN, "core.workflow_run_control_any"),  # in globex, which has no such run
])
def test_pause_and_cancel_go_out_as_the_callers_own_control_and_as_any_run_for_the_admin(
        sent: List[Dict[str, Any]], principal: Principal, command: str, action: str) -> None:
    assert _client(principal).post(f"{RUNS}/wr-1/{action}", json={"reason": "runaway"}).status_code == 200
    assert sent == [{"type": command, "as": principal.id, "tenant": principal.tenant_id}]


def test_the_admin_resumes_no_run_but_their_own(sent: List[Dict[str, Any]]) -> None:
    body = {"kind": "confirmation", "decision": "approve"}
    assert _client(ADMIN).post(f"{RUNS}/wr-1/resume", json=body).status_code == 403
    assert _client(ALICE).post(f"{RUNS}/wr-1/resume", json=body).status_code == 200
    # Both went out as the one resume command, as the caller: there is no resume for any person's run.
    assert sent == [{"type": "core.resume_workflow", "as": "carol", "tenant": "acme"},
                    {"type": "core.resume_workflow", "as": "alice", "tenant": "acme"}]
