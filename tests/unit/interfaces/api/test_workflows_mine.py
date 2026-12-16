"""
Motet - Own Workflows Listing Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    ``GET /api/v1/workflows?mine=true`` lists only the ``user.*`` workflows
    the caller authored in its own tenant, sorted by name: another member's
    workflow, and one with no authorship metadata, are left out.

Dependencies:
    - fastapi TestClient over the workflows router with a fake user catalog

Usage:
    pytest tests/unit/interfaces/api/test_workflows_mine.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import motet.core.workflow.user_catalog as user_catalog
import motet.interfaces.api.v1.workflows as workflows_module
from motet.core.types import Principal
from motet.core.workflow import Workflow
from motet.interfaces.api.shared.auth import get_current_principal

ALICE = Principal(id="alice", roles=["user"], tenant_id="acme", project_id="default")


def _workflow(workflow_id: str, name: str, metadata: Dict[str, Any]) -> Workflow:
    return Workflow.from_dict({
        "workflow_id": workflow_id,
        "name": name,
        "description": f"{name} description",
        "steps": {"s1": {"step_id": "s1", "command_type": "core.tool_execution",
                         "command_data": {"tool_name": "core.current_time", "parameters": {}}}},
        "metadata": metadata,
    })


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    asked: List[str] = []

    def list_for_tenant(tenant_id: str) -> List[Workflow]:
        asked.append(tenant_id)
        return [
            _workflow("user.acme.zeta", "Zeta report", {"authored_by_principal_id": "alice", "tenant_id": "acme"}),
            _workflow("user.acme.bob", "Bob's", {"authored_by_principal_id": "bob", "tenant_id": "acme"}),
            _workflow("user.acme.alpha", "alpha digest", {"authored_by_principal_id": "alice", "tenant_id": "acme"}),
            _workflow("user.acme.orphan", "Orphan", {}),
        ]

    monkeypatch.setattr(user_catalog, "list_user_workflows_for_tenant", list_for_tenant)
    return asked


def test_mine_lists_the_callers_own_workflows_by_name(catalog: List[str]) -> None:
    app = FastAPI()
    app.include_router(workflows_module.router)
    app.dependency_overrides[get_current_principal] = lambda: ALICE
    response = TestClient(app).get("/api/v1/workflows?mine=true")
    assert response.status_code == 200, response.text
    rows = response.json()["registered_workflows"]
    assert [row["workflow_id"] for row in rows] == ["user.acme.alpha", "user.acme.zeta"]
    assert rows[0]["description"] == "alpha digest description"
    assert rows[0]["step_count"] == 1
    assert catalog == ["acme"]
