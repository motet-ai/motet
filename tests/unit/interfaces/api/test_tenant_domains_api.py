"""
Motet - Tenant Compute Domain API Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Unit tests for the tenant compute-domain endpoints on /api/v1/tenants
    (GET /domains, GET/POST/DELETE /{tenant_id}/domain) and the blank-worker
    claim endpoint on /api/v1/workers ({worker_id}/claim): authorization,
    404/409 refusals, provisioning dispatch, and record round-trips. The
    admin is ``motet-admin`` in ``operator``; provisioning runs as the
    platform (tenant ``platform``, project ``default``) naming the admin as
    principal.

Dependencies:
    - fastapi.testclient: exercises the routers without a live Redis
    - motet.interfaces.api.v1.tenants / workers: routers under test
    - motet.core.tenancy.tenant_domains: patched to use an in-memory Redis fake

Usage:
    pytest tests/unit/interfaces/api/test_tenant_domains_api.py -q

Notes:
    - TenantDomainRegistry logic runs for real against the fake Redis; the
      provision endpoint's command dispatch is intercepted at global_invoker.
"""

from __future__ import annotations

from typing import Any, Dict, Iterator, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.tenancy import tenant_domains as td
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal, get_current_principal
from motet.interfaces.api.v1.tenants import router as tenants_router
from motet.interfaces.api.v1.workers import router as workers_router
from tests.fixtures.memory_redis import MemoryRedis


ADMIN = Principal(id="admin-user", roles=["motet-admin"], tenant_id="operator")
ACME_USER = Principal(id="acme-user", roles=["user"], tenant_id="acme")


@pytest.fixture(autouse=True)
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    """Back every TenantDomainRegistry with one in-memory store; clear cache."""
    fake = MemoryRedis()
    monkeypatch.setattr(td, "get_sync_redis_client", lambda _client_id: fake)
    td.invalidate_domain_cache()
    yield fake
    td.invalidate_domain_cache()


def _client(principal: Principal) -> TestClient:
    app = FastAPI()
    app.include_router(tenants_router)
    app.include_router(workers_router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    app.dependency_overrides[get_current_principal] = lambda: principal
    return TestClient(app)


@pytest.fixture()
def admin_client() -> Iterator[TestClient]:
    yield _client(ADMIN)


def _seed_domain(**overrides: Any) -> td.TenantDomainRecord:
    payload: Dict[str, Any] = {
        "tenant_id": "acme",
        "status": "ready",
        "tier": "standard",
        "desired_workers": 2,
        "slots_per_worker": 100,
        "requests_per_minute": 600,
    }
    payload.update(overrides)
    return td.TenantDomainRegistry().upsert_domain(**payload)


class TestDomainList:
    def test_admin_required(self) -> None:
        response = _client(ACME_USER).get("/api/v1/tenants/domains")
        assert response.status_code == 403

    def test_empty_catalog(self, admin_client: TestClient) -> None:
        response = admin_client.get("/api/v1/tenants/domains")
        assert response.status_code == 200
        body = response.json()
        assert body["domains"] == []
        assert body["count"] == 0

    def test_lists_provisioned_domains(self, admin_client: TestClient) -> None:
        _seed_domain()
        _seed_domain(tenant_id="globex", requests_per_minute=0)
        response = admin_client.get("/api/v1/tenants/domains")
        assert response.status_code == 200
        body = response.json()
        assert body["count"] == 2
        by_id = {d["tenant_id"]: d for d in body["domains"]}
        assert "manager_id" not in by_id["acme"]
        assert by_id["acme"]["requests_per_minute"] == 600
        assert by_id["globex"]["status"] == "ready"


class TestDomainGet:
    def test_missing_domain_is_404(self, admin_client: TestClient) -> None:
        response = admin_client.get("/api/v1/tenants/acme/domain")
        assert response.status_code == 404

    def test_own_tenant_readable(self) -> None:
        _seed_domain()
        response = _client(ACME_USER).get("/api/v1/tenants/acme/domain")
        assert response.status_code == 200
        assert response.json()["tenant_id"] == "acme"

    def test_other_tenant_forbidden(self) -> None:
        _seed_domain(tenant_id="globex")
        response = _client(ACME_USER).get("/api/v1/tenants/globex/domain")
        assert response.status_code == 403

    def test_invalid_tenant_id_is_400(self, admin_client: TestClient) -> None:
        response = admin_client.get("/api/v1/tenants/platform/domain")
        assert response.status_code == 400


class TestDomainDelete:
    def test_admin_required(self) -> None:
        _seed_domain()
        response = _client(ACME_USER).delete("/api/v1/tenants/acme/domain")
        assert response.status_code == 403

    def test_missing_domain_is_404(self, admin_client: TestClient) -> None:
        response = admin_client.delete("/api/v1/tenants/acme/domain")
        assert response.status_code == 404

    def test_delete_returns_tenant_to_legacy_routing(
        self, admin_client: TestClient
    ) -> None:
        _seed_domain()
        response = admin_client.delete("/api/v1/tenants/acme/domain")
        assert response.status_code == 204
        td.invalidate_domain_cache()
        assert td.TenantDomainRegistry().get_domain("acme") is None
        assert admin_client.get("/api/v1/tenants/acme/domain").status_code == 404


class TestDomainProvision:
    def test_admin_required(self) -> None:
        response = _client(ACME_USER).post(
            "/api/v1/tenants/acme/domain", json={}
        )
        assert response.status_code == 403

    def test_provision_dispatches_and_returns_record(
        self, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import motet.core.workers as workers_pkg

        captured: Dict[str, Any] = {}

        def _fake_execute(command: Any, target: Any = None) -> Dict[str, Any]:
            data = command.data
            captured["tenant_id"] = data.tenant_id
            captured["slots_per_worker"] = data.slots_per_worker
            captured["fields"] = sorted(set(type(data).model_fields) & {"manager_id", "manager_mem_mib"})
            ctx = command.distributed_context
            captured["envelope"] = (ctx.tenant_id, ctx.project_id, ctx.principal_id)
            # Simulate the lifecycle worker writing the record.
            _seed_domain(
                tenant_id=data.tenant_id,
                slots_per_worker=data.slots_per_worker,
                requests_per_minute=data.requests_per_minute,
            )
            return {"status": "completed", "data": {"domain": {}, "catalog": {}}}

        monkeypatch.setattr(
            workers_pkg.global_invoker, "execute_command", _fake_execute
        )

        response = admin_client.post(
            "/api/v1/tenants/acme/domain",
            # A client that still sends the manager fields is answered: they are ignored.
            json={"slots_per_worker": 50, "requests_per_minute": 120, "manager_id": "mcp-x", "manager_mem_mib": 4096},
        )
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["tenant_id"] == "acme"
        assert body["slots_per_worker"] == 50
        assert captured == {"tenant_id": "acme", "slots_per_worker": 50, "fields": [],
                            "envelope": ("platform", "default", "admin-user")}

    def test_error_envelope_maps_to_500(
        self, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import motet.core.workers as workers_pkg

        monkeypatch.setattr(
            workers_pkg.global_invoker,
            "execute_command",
            lambda command, target=None: {"status": "error", "message": "materialize failed"},
        )
        response = admin_client.post("/api/v1/tenants/acme/domain", json={})
        assert response.status_code == 500
        assert "materialize failed" in response.json()["detail"]


class _StubWorkerInfo:
    def __init__(self, assigned_tenant_id: Optional[str]) -> None:
        self.assigned_tenant_id = assigned_tenant_id


class TestWorkerClaim:
    def _patch_readiness(
        self, monkeypatch: pytest.MonkeyPatch, workers: Dict[str, Any]
    ) -> None:
        from motet.core.distributed import worker_readiness as wr

        class _StubService:
            def get_all_workers(self) -> Dict[str, Any]:
                return workers

        monkeypatch.setattr(wr, "get_readiness_service", lambda: _StubService())

    def test_admin_required(self) -> None:
        response = _client(ACME_USER).post(
            "/api/v1/workers/worker-1/claim", json={"tenant_id": "acme"}
        )
        assert response.status_code == 403

    def test_unknown_worker_is_404(
        self, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_readiness(monkeypatch, {})
        response = admin_client.post(
            "/api/v1/workers/worker-1/claim", json={"tenant_id": "acme"}
        )
        assert response.status_code == 404

    def test_non_blank_worker_is_409(
        self, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_readiness(
            monkeypatch, {"worker-1": _StubWorkerInfo("globex")}
        )
        response = admin_client.post(
            "/api/v1/workers/worker-1/claim", json={"tenant_id": "acme"}
        )
        assert response.status_code == 409
        assert "one-way" in response.json()["detail"]

    def test_blank_worker_claim_dispatches_to_target(
        self, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import motet.core.workers as workers_pkg

        self._patch_readiness(
            monkeypatch, {"worker-1": _StubWorkerInfo("unassigned")}
        )
        captured: Dict[str, Any] = {}

        def _fake_execute(command: Any) -> Dict[str, Any]:
            captured["tenant_id"] = command.data.tenant_id
            captured["target_worker_id"] = command.distributed_context.target_worker_id
            return {"status": "completed", "data": {"worker_id": "worker-1"}}

        monkeypatch.setattr(
            workers_pkg.global_invoker, "execute_command", _fake_execute
        )
        response = admin_client.post(
            "/api/v1/workers/worker-1/claim", json={"tenant_id": "acme"}
        )
        assert response.status_code == 200, response.text
        assert captured == {"tenant_id": "acme", "target_worker_id": "worker-1"}
        body = response.json()
        assert body["status"] == "success"
        assert body["worker_id"] == "worker-1"
