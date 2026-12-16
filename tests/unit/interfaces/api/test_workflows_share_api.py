"""
Motet - Workflow share API tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    ``POST /api/v1/workflows/{workflow_id}/share`` runs the builder's share
    for the caller (its project, whether it is a tenant admin, its name for
    the "Shared by" note) with the project's ``workflow_sharing`` read from
    the catalog, and answers each refusal with its status. ``DELETE`` passes
    whether the caller is a tenant admin. The builder itself is
    ``test_workflow_sharing.py``'s.

Dependencies:
    - fastapi TestClient over the workflows router, the builder replaced by a recorder

Usage:
    pytest tests/unit/interfaces/api/test_workflows_share_api.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import motet.core.workflow.builder as builder
import motet.interfaces.api.v1.workflows as workflows_module
from motet.core.tenancy.project_sharing import ProjectSharing
from motet.core.types import Principal
from motet.core.workflow.builder import BuilderError, BuilderResult
from motet.interfaces.api.shared.auth import get_current_principal

ADA = Principal(id="ada", roles=["user"], tenant_id="acme", project_id="research",
                claims={"name": "Ada Lovelace"})
ADMIN = Principal(id="root", roles=["tenant-admin"], tenant_id="acme", project_id="research")
WID = "user.k3x9q2a1.weekly_report"


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []

    def record(**kwargs: Any) -> BuilderResult:
        seen.append(kwargs)
        code = getattr(record, "refuse", None)
        if code:
            return BuilderResult(ok=False, mode=kwargs["mode"], errors=[BuilderError("x", code, "refused")])
        return BuilderResult(ok=True, mode=kwargs["mode"], data={
            "workflow_id": kwargs["workflow_id"], "shared": kwargs.get("shared", False), "project_id": "research",
            "changed": True, "unregistered": True})

    monkeypatch.setattr(builder, "run_workflow_builder", record)
    monkeypatch.setattr("motet.core.tenancy.tenant_registry.TenantRegistry", lambda: SimpleNamespace(
        get_project=lambda tenant, project: SimpleNamespace(workflow_sharing=ProjectSharing.ADMINS)))
    seen.append({"recorder": record})
    return seen


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(workflows_module.router)
    app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


def test_a_share_runs_for_the_caller_with_the_projects_setting(calls: List[Dict[str, Any]]) -> None:
    response = _client(ADA).post(f"/api/v1/workflows/{WID}/share", json={"shared": True})
    assert response.status_code == 200, response.text
    assert response.json() == {"workflow_id": WID, "shared": True, "project_id": "research", "changed": True}
    sent = calls[-1]
    assert (sent["mode"], sent["workflow_id"], sent["shared"], sent["side"]) == ("share", WID, True, "api")
    assert (sent["principal_id"], sent["tenant_id"], sent["project_id"]) == ("ada", "acme", "research")
    assert sent["sharer_name"] == "Ada Lovelace" and sent["is_admin"] is False
    assert sent["sharing_for"]("acme", "research") is ProjectSharing.ADMINS  # read from the catalog


@pytest.mark.parametrize("code,status", [("share_denied", 403), ("ownership_denied", 403), ("not_found", 404),
                                         ("no_project", 409), ("setting_unknown", 503)])
def test_each_refusal_has_its_status(calls: List[Dict[str, Any]], code: str, status: int) -> None:
    calls[0]["recorder"].refuse = code
    try:
        response = _client(ADA).post(f"/api/v1/workflows/{WID}/share", json={"shared": False})
    finally:
        calls[0]["recorder"].refuse = None
    assert response.status_code == status, response.text


def test_a_delete_says_whether_the_caller_is_a_tenant_admin(calls: List[Dict[str, Any]]) -> None:
    assert _client(ADA).delete(f"/api/v1/workflows/{WID}").status_code == 200
    assert calls[-1]["mode"] == "unregister" and calls[-1]["is_admin"] is False
    _client(ADMIN).delete(f"/api/v1/workflows/{WID}")
    assert calls[-1]["is_admin"] is True and calls[-1]["principal_id"] == "root"
