"""
Motet - Workflow run stream route tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-18

Description:
    ``GET /api/v1/workflows/runs/{workflow_run_id}/events`` streams a run's
    frames to its principal: an unknown or expired run is 404, another
    principal's is 403, and the reader is handed the run, the caller's
    tenant and project, ``follow`` and ``Last-Event-ID``.

Dependencies:
    - motet.interfaces.api.v1.workflows: the router, on a bare FastAPI app
    - load_workflow_checkpoint and workflow_run_frames, patched

Usage:
    pytest tests/unit/interfaces/api/test_workflow_run_stream.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal

ALICE = Principal(id="alice", roles=["user"], tenant_id="acme", project_id="default")
BOB = Principal(id="bob", roles=["user"], tenant_id="acme", project_id="default")


def _client(principal: Principal) -> TestClient:
    from motet.interfaces.api.v1.workflows import router

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


@pytest.fixture()
def run(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    asked: List[Dict[str, Any]] = []
    runs = {"wr-1": SimpleNamespace(task_id="task-a", status=SimpleNamespace(value="paused"), principal_id="alice")}
    monkeypatch.setattr("motet.core.workflow.checkpoint.load_workflow_checkpoint",
                        lambda **kw: runs.get(kw["workflow_run_id"]))

    async def _frames(workflow_run_id: str, tenant_id: str, project_id: str, **kw: Any) -> Any:
        asked.append({"run": workflow_run_id, "tenant": tenant_id, "project": project_id, "follow": kw.get("follow"),
                      "start_id": kw.get("start_id")})
        yield b"id: task-a:1-0\nevent: task_end\ndata: {\"status\": \"paused\"}\n\n"

    monkeypatch.setattr("motet.interfaces.api.shared.task_stream_sse.workflow_run_frames", _frames)
    return {"asked": asked}


def test_the_runs_principal_streams_it_with_follow_and_the_last_event_id(run: Dict[str, Any]) -> None:
    response = _client(ALICE).get("/api/v1/workflows/runs/wr-1/events", params={"follow": "true"},
                                  headers={"Last-Event-ID": "task-a:0-5"})
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    assert b"event: task_end" in response.content
    assert run["asked"] == [{"run": "wr-1", "tenant": "acme", "project": "default", "follow": True, "start_id": "task-a:0-5"}]


def test_an_unknown_run_is_404_and_another_principals_is_403(run: Dict[str, Any]) -> None:
    assert _client(ALICE).get("/api/v1/workflows/runs/wr-9/events").status_code == 404
    assert _client(BOB).get("/api/v1/workflows/runs/wr-1/events").status_code == 403
    assert run["asked"] == []
