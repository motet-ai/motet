"""
Motet - Workflow builder routes run off the API's event loop

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-12

Description:
    Validate, register, export, unregister and share run the workflow builder
    in a worker thread, never on the API's event loop. Register and
    unregister wait on every live core seat (``core.sync_user_workflow``),
    and a seat answering may first ask the API for the tenant's key; on the
    loop, the API answered nothing until each seat timed out.

Dependencies:
    - fastapi TestClient over the workflows router, the builder replaced by a recorder

Usage:
    pytest tests/unit/interfaces/api/test_workflows_builder_off_loop.py -q
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import motet.core.workflow.builder as builder
import motet.interfaces.api.v1.workflows as workflows_module
from motet.core.tenancy.project_sharing import ProjectSharing
from motet.core.types import Principal
from motet.core.workflow.builder import BuilderResult
from motet.interfaces.api.shared.auth import get_current_principal

pytestmark = pytest.mark.unit

ADA = Principal(id="ada", roles=["user"], tenant_id="acme", project_id="research")
WID = "user.k3x9q2a1.weekly_report"


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """Each builder call: its mode, and whether an event loop was running in its thread."""
    calls: List[Dict[str, Any]] = []

    def record(**kwargs: Any) -> BuilderResult:
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        calls.append({"mode": kwargs["mode"], "on_loop": on_loop})
        return BuilderResult(ok=True, mode=kwargs["mode"], data={
            "workflow_id": kwargs.get("workflow_id") or WID, "shared": False, "project_id": "research",
            "changed": True, "unregistered": True, "yaml": "workflow_id: x\n"})

    monkeypatch.setattr(builder, "run_workflow_builder", record)
    monkeypatch.setattr("motet.core.tenancy.tenant_registry.TenantRegistry", lambda: SimpleNamespace(
        get_project=lambda tenant, project: SimpleNamespace(workflow_sharing=ProjectSharing.ADMINS)))
    return calls


@pytest.mark.parametrize("method,path,body", [
    ("post", "/api/v1/workflows/validate", {"yaml": "workflow_id: x\n"}),
    ("post", "/api/v1/workflows/register", {"yaml": "workflow_id: x\n"}),
    ("get", f"/api/v1/workflows/{WID}/export", None),
    ("delete", f"/api/v1/workflows/{WID}", None),
    ("post", f"/api/v1/workflows/{WID}/share", {"shared": False}),
])
def test_a_builder_route_runs_the_builder_off_the_event_loop(seen, method, path, body) -> None:
    app = FastAPI()
    app.include_router(workflows_module.router)
    app.dependency_overrides[get_current_principal] = lambda: ADA
    client = TestClient(app)
    response = getattr(client, method)(path, **({"json": body} if body is not None else {}))
    assert response.status_code < 500, response.text
    assert seen and all(not call["on_loop"] for call in seen), seen
