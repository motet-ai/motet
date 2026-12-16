"""
Motet - Workers Managers Status Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    GET /api/v1/workers/managers/status reports the local-inference managers.
    It requires authentication: any authenticated role reads its own
    organization's, a platform admin reads every organization's or the one it
    names, and unauthenticated callers are 401. A manager's served workers
    are the workers whose readiness row names it.

Usage:
    pytest tests/unit/interfaces/api/test_workers_managers_auth.py -q
"""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.distributed.manager_status import ManagerStatus, ManagerType
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal
from motet.interfaces.api.v1.workers import router


USER = Principal(id="user-1", roles=["user"], tenant_id="acme")
PLATFORM_ADMIN = Principal(id="p-1", roles=["motet-admin"], tenant_id="operator")
TENANT_ADMIN = Principal(id="a-1", roles=["tenant-admin"], tenant_id="acme")

REGISTRY = "motet.core.distributed.manager_status.ManagerStatusRegistry"
READINESS = "motet.core.distributed.worker_readiness.WorkerReadinessService"


def _client(principal: Principal | None) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    if principal is not None:
        app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


def _registry(statuses=()) -> MagicMock:
    registry = MagicMock()
    registry.get_statuses_by_tenant.return_value = list(statuses)
    registry.is_stale.return_value = False
    return registry


def _readiness(workers=None) -> MagicMock:
    readiness = MagicMock()
    readiness.get_all_workers.return_value = workers or {}
    return readiness


def _manager(**overrides) -> ManagerStatus:
    fields = dict(
        worker_id="local-inference",
        manager_type=ManagerType.LOCAL_INFERENCE,
        status="running",
        last_update=time.time(),
        manager_id="local-inference-default",
        served_workers=[],
        instances_total=2,
        instances_healthy=2,
    )
    fields.update(overrides)
    return ManagerStatus(**fields)


def test_unauthenticated_managers_status_is_401() -> None:
    assert _client(None).get("/api/v1/workers/managers/status").status_code == 401


def test_authenticated_user_may_read_managers_status() -> None:
    with patch(REGISTRY, return_value=_registry()), patch(READINESS, return_value=_readiness()):
        response = _client(USER).get("/api/v1/workers/managers/status")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "success"
    assert body["managers"] == {}


@pytest.mark.parametrize("principal, query, tenants", [
    # Anyone but a platform admin reads their own organization's, named or not.
    (USER, "", ["acme"]),
    (TENANT_ADMIN, "", ["acme"]),
    (TENANT_ADMIN, "?tenant_id=acme", ["acme"]),
    # A platform admin reads every organization's, or the one the header's selector names.
    (PLATFORM_ADMIN, "", None),
    (PLATFORM_ADMIN, "?tenant_id=acme", ["acme"]),
])
def test_managers_status_reads_the_callers_organization_or_the_one_a_platform_admin_names(principal, query, tenants) -> None:
    registry = _registry()
    with patch(REGISTRY, return_value=registry), patch(READINESS, return_value=_readiness()):
        assert _client(principal).get(f"/api/v1/workers/managers/status{query}").status_code == 200
    registry.get_statuses_by_tenant.assert_called_once_with(tenants)


@pytest.mark.parametrize("principal", [USER, TENANT_ADMIN])
def test_another_organizations_managers_are_refused(principal) -> None:
    registry = _registry()
    with patch(REGISTRY, return_value=registry):
        response = _client(principal).get("/api/v1/workers/managers/status?tenant_id=globex")
    assert response.status_code == 403
    registry.get_statuses_by_tenant.assert_not_called()


def test_served_workers_are_the_workers_whose_row_names_the_manager() -> None:
    """The manager's own worker_id is the tag it started under, never a served worker."""
    registry = _registry([("acme", _manager())])
    bound = MagicMock()
    bound.worker_id = "core_w1"
    bound.local_inference_manager_id = "local-inference-default"
    other = MagicMock()
    other.worker_id = "core_w2"
    other.local_inference_manager_id = None

    with patch(REGISTRY, return_value=registry), patch(READINESS, return_value=_readiness()):
        none_bound = _client(USER).get("/api/v1/workers/managers/status").json()["managers"]
    with patch(REGISTRY, return_value=registry), patch(READINESS, return_value=_readiness({"core_w1": bound, "core_w2": other})):
        one_bound = _client(USER).get("/api/v1/workers/managers/status").json()["managers"]

    key = "local-inference-default-local_inference"
    assert none_bound[key]["served_workers"] == []
    assert none_bound[key]["worker_id"] == "local-inference"
    assert none_bound[key]["tenant_id"] == "acme"
    assert none_bound[key]["type"] == "local_inference"
    assert none_bound[key]["instances"] == {"total": 2, "healthy": 2, "unhealthy": 0}
    assert one_bound[key]["served_workers"] == ["core_w1"]


def test_a_manager_that_stopped_reporting_reads_stale() -> None:
    registry = _registry([("acme", _manager())])
    registry.is_stale.return_value = True
    with patch(REGISTRY, return_value=registry), patch(READINESS, return_value=_readiness()):
        managers = _client(USER).get("/api/v1/workers/managers/status").json()["managers"]
    assert managers["local-inference-default-local_inference"]["status"] == "stale"


def test_no_mcp_manager_type_remains() -> None:
    assert [member.value for member in ManagerType] == ["local_inference"]
