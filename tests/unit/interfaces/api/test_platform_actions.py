"""
Motet - Platform Actions on a Tenant's Audit Record Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-12

Description:
    Unit tests for ``PlatformActionAudit``: a platform admin's successful
    write that names another tenant puts one ``api.platform_action`` row on
    that tenant's audit record; reads, refused or failed writes, a tenant
    admin in its own tenant, and the platform tenant itself put none.

Dependencies:
    - fastapi.testclient: a small app with the middleware and routes that name a tenant
    - unittest.mock: captures ``record_api_action`` instead of writing to Valkey

Usage:
    pytest tests/unit/interfaces/api/test_platform_actions.py -q

Notes:
    - One sync route checks that a handler running in the thread pool still
      reaches the middleware's per-request record.
"""

from __future__ import annotations

from typing import Any, Dict, Iterator, List
from unittest.mock import patch

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_current_principal, require_tenant_access
from motet.interfaces.api.shared.platform_actions import PLATFORM_ACTION_TYPE, PlatformActionAudit

PLATFORM_ADMIN = Principal(id="root", roles=["motet-admin"], tenant_id="operator")
ACME_ADMIN = Principal(id="acme-admin", roles=["tenant-admin"], tenant_id="acme")


def _app(principal: Principal) -> TestClient:
    app = FastAPI()
    app.add_middleware(PlatformActionAudit)

    @app.post("/things/{tenant_id}")
    async def change(tenant_id: str, who: Principal = Depends(get_current_principal)) -> Dict[str, str]:
        return {"tenant": require_tenant_access(who, tenant_id)}

    @app.put("/sync/{tenant_id}")
    def change_sync(tenant_id: str, who: Principal = Depends(get_current_principal)) -> Dict[str, str]:
        require_tenant_access(who, tenant_id)
        return {"tenant": require_tenant_access(who, tenant_id)}

    @app.post("/broken/{tenant_id}")
    async def broken(tenant_id: str, who: Principal = Depends(get_current_principal)) -> None:
        require_tenant_access(who, tenant_id)
        raise HTTPException(status_code=409, detail="conflict")

    @app.get("/things/{tenant_id}")
    async def read(tenant_id: str, who: Principal = Depends(get_current_principal)) -> Dict[str, str]:
        return {"tenant": require_tenant_access(who, tenant_id)}

    app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


@pytest.fixture
def recorded() -> Iterator[List[Dict[str, Any]]]:
    rows: List[Dict[str, Any]] = []
    with patch("motet.core.audit.events.record_api_action", side_effect=rows.append):
        yield rows


def test_a_platform_admins_write_in_another_tenant_is_on_that_tenants_record(recorded: List[Dict[str, Any]]) -> None:
    response = _app(PLATFORM_ADMIN).post("/things/acme")
    assert response.status_code == 200
    assert len(recorded) == 1
    row = recorded[0]
    assert (row["command_type"], row["tenant_id"], row["principal_id"]) == (PLATFORM_ACTION_TYPE, "acme", "root")
    assert row["task_id"] == "POST /things/{tenant_id}"


def test_the_row_is_written_as_the_work_of_the_tenant_it_belongs_to() -> None:
    """A sleeping tenant's record still gets the row: a failed append here is logged and dropped."""
    from motet.core.distributed.tenant_valkey_sleep import waking_scope

    scopes: List[Any] = []
    with patch("motet.core.audit.events.record_api_action", side_effect=lambda row: scopes.append(
            (row["tenant_id"], waking_scope()))):
        assert _app(PLATFORM_ADMIN).post("/things/acme").status_code == 200
    assert scopes == [("acme", frozenset({"acme"}))]


def test_a_sync_route_reaches_the_record_once_per_tenant(recorded: List[Dict[str, Any]]) -> None:
    assert _app(PLATFORM_ADMIN).put("/sync/globex").status_code == 200
    assert [(r["tenant_id"], r["task_id"]) for r in recorded] == [("globex", "PUT /sync/{tenant_id}")]


@pytest.mark.parametrize(("principal", "method", "path"), [
    (PLATFORM_ADMIN, "get", "/things/acme"),
    (PLATFORM_ADMIN, "post", "/broken/acme"),
    (PLATFORM_ADMIN, "post", "/things/platform"),
    (ACME_ADMIN, "post", "/things/acme"),
    (ACME_ADMIN, "post", "/things/globex"),
])
def test_nothing_is_recorded_for_reads_failures_own_tenant_or_refusals(
    recorded: List[Dict[str, Any]], principal: Principal, method: str, path: str
) -> None:
    getattr(_app(principal), method)(path)
    assert recorded == []


def test_a_tenant_catalog_change_is_on_that_tenants_record(recorded: List[Dict[str, Any]]) -> None:
    from motet.interfaces.api.v1.tenants import _require_admin

    app = FastAPI()
    app.add_middleware(PlatformActionAudit)

    @app.patch("/tenants/{tenant_id}")
    async def update(tenant_id: str) -> Dict[str, str]:
        _require_admin(PLATFORM_ADMIN, tenant_id)
        return {"ok": tenant_id}

    assert TestClient(app).patch("/tenants/acme").status_code == 200
    assert [(r["tenant_id"], r["task_id"]) for r in recorded] == [("acme", "PATCH /tenants/{tenant_id}")]
