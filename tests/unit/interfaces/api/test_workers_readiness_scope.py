"""
Motet - Worker Readiness Visibility Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    GET /api/v1/workers/readiness answers without authentication, for
    monitoring (states, heartbeats, health). Which tenant each worker
    serves, how its seat was started and its tool inventory are shown to a
    platform admin for every worker, and to a tenant admin for its own
    tenant's workers only (another tenant's rows are left out, and the
    system stats count only the rows it sees). A caller who is not signed
    in gets counts only, from a fleet read cached for a few seconds and
    shared by every such caller; every fleet read runs off the event loop.

Dependencies:
    - motet.interfaces.api.v1.workers: the readiness endpoint
    - fastapi TestClient

Usage:
    pytest tests/unit/interfaces/api/test_workers_readiness_scope.py -q

Notes:
    - The readiness and lifecycle services are fakes; the principal comes
      from a patched ``extract_principal``; the seat registry's tenant
      records come from a patched ``worker_tenancy._record_tenants``.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.types import Principal
from motet.interfaces.api.v1 import workers as workers_api


class _Info(SimpleNamespace):
    """A roster entry: the fields the test cares about, 0 for any other the endpoint reads."""

    def __getattr__(self, name: str):
        return 0


def _worker(worker_id: str, tenant: str) -> SimpleNamespace:
    return _Info(
        worker_id=worker_id, state=SimpleNamespace(value="ready"), serves=['core', 'mcp'], implements=['core', 'mcp', 'runtime'], tools=["core.x"],
        active_commands=0, max_concurrent_commands=4, instance_managers={}, warmup_completed=True, warmup_duration_ms=1,
        pool_type="asyncio", last_heartbeat=0, motet_version="x", assigned_tenant_id=tenant, lifecycle_backend="firecracker",
        lifecycle_shelf="tenant", lifecycle_snapshot_id="tenant-acme-1", lifecycle_slot=3, registered_at=0, uptime_seconds=1,
    )


_FLEET = {
    "core_w1": ("acme", 4),
    "core_w2": ("acme", 2),
    "core_g1": ("globex", 8),
    "platform_a": ("platform", 16),
    # A seat whose own row claims acme; the seat registry records it for globex.
    "core_claims_acme": ("acme", 1),
}
_REGISTRY = {"core_claims_acme": "globex"}


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(workers_api, "_anonymous_counts", {})
    workers = {}
    for wid, (tenant, slots) in _FLEET.items():
        workers[wid] = _worker(wid, tenant)
        workers[wid].max_concurrency = slots
    readiness = SimpleNamespace(
        get_readiness_stats=lambda: {"total_workers": len(_FLEET)},
        get_all_workers=lambda: dict(workers),
        get_worker_tools=lambda wid: ["core.x"],
    )
    monkeypatch.setattr(
        "motet.core.distributed.worker_tenancy._record_tenants",
        lambda ids, store=None: {w: _REGISTRY[w] for w in ids if w in _REGISTRY},
    )
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: readiness)
    monkeypatch.setattr(
        "motet.core.distributed.seats.lifecycle.get_lifecycle_service",
        lambda: SimpleNamespace(get_worker_health_metrics=lambda wid: None),
    )
    app = FastAPI()
    app.include_router(workers_api.router)
    return TestClient(app)


def _as(monkeypatch: pytest.MonkeyPatch, principal) -> None:
    monkeypatch.setattr("motet.core.security.auth.extract_principal", lambda cfg, request: principal)


def test_readiness_hides_the_tenant_layout_from_anyone_without_global_scope(client, monkeypatch) -> None:
    """Review item 28: the unauthenticated endpoint returned each worker's tenant and seat."""
    prefix = next(r.path for r in workers_api.router.routes if r.path.endswith("/readiness"))
    _as(monkeypatch, None)
    anonymous = client.get(prefix).json()
    assert anonymous["workers"] == {} and anonymous["system_stats"]  # monitoring sees counts, no worker
    _as(monkeypatch, Principal(id="u", roles=["user"], tenant_id="acme", project_id="default"))
    member = client.get(prefix).json()["workers"]["core_w1"]
    assert "assigned_tenant_id" not in member and "lifecycle_snapshot_id" not in member and "tools" not in member
    assert "state" in member or "last_heartbeat" in member
    _as(monkeypatch, Principal(id="admin", roles=["motet-admin"], tenant_id="operator", project_id="default"))
    operator = client.get(prefix).json()["workers"]["core_w1"]
    assert operator["assigned_tenant_id"] == "acme" and operator["lifecycle_snapshot_id"] == "tenant-acme-1"


def _prefix() -> str:
    return next(r.path for r in workers_api.router.routes if r.path.endswith("/readiness"))


def test_tenant_admin_sees_only_its_own_tenants_workers_with_the_tenant_field(client, monkeypatch) -> None:
    """G96: Manage's Agent Workers page (?tenant=acme) filtered every row out for a tenant admin."""
    _as(monkeypatch, Principal(id="acme-admin", roles=["tenant-admin"], tenant_id="acme", project_id="default"))
    body = client.get(_prefix()).json()
    assert sorted(body["workers"]) == ["core_w1", "core_w2"]
    for row in body["workers"].values():
        assert row["assigned_tenant_id"] == "acme"
        assert row["lifecycle_snapshot_id"] == "tenant-acme-1" and row["tools"] == ["core.x"]
    stats = body["system_stats"]
    assert stats["total_workers"] == 2 and stats["ready_workers"] == 2 and stats["total_capacity"] == 6


def test_tenant_admin_never_sees_another_tenants_workers(client, monkeypatch) -> None:
    _as(monkeypatch, Principal(id="globex-admin", roles=["tenant-admin"], tenant_id="globex", project_id="default"))
    body = client.get(_prefix()).json()
    # A seat whose own claim disagrees with the registry routes for no tenant, so neither admin sees it
    # (acme's admin did not either, above).
    assert sorted(body["workers"]) == ["core_g1"]
    assert {row["assigned_tenant_id"] for row in body["workers"].values()} == {"globex"}
    assert body["system_stats"]["total_workers"] == 1


def test_platform_admin_sees_every_tenant(client, monkeypatch) -> None:
    _as(monkeypatch, Principal(id="admin", roles=["motet-admin"], tenant_id="operator", project_id="default"))
    body = client.get(_prefix()).json()
    assert sorted(body["workers"]) == sorted(_FLEET)
    assert body["workers"]["core_g1"]["assigned_tenant_id"] == "globex"
    assert body["workers"]["platform_a"]["assigned_tenant_id"] == "platform"
    assert body["system_stats"] == {"total_workers": len(_FLEET)}


@pytest.mark.parametrize(
    "principal",
    [
        Principal(id="u", roles=["user"], tenant_id="acme", project_id="default"),
        # tenant-admin in another tenant's token never widens to acme, and the platform tenant is not a product tenant.
        Principal(id="pa", roles=["tenant-admin"], tenant_id="platform", project_id="default"),
        Principal(id="admin-elsewhere", roles=["motet-admin"], tenant_id="acme", project_id="default"),
    ],
)
def test_anyone_else_sees_every_worker_without_the_tenant_layout(client, monkeypatch, principal) -> None:
    _as(monkeypatch, principal)
    body = client.get(_prefix()).json()
    assert sorted(body["workers"]) == sorted(_FLEET)
    assert all("assigned_tenant_id" not in row for row in body["workers"].values())


def test_terminate_unhealthy_needs_an_admin_or_the_platform_key_not_just_a_header(monkeypatch) -> None:
    """Review item 28 (predating the branch): the endpoint checked only that X-API-Key was present."""
    from motet.interfaces.api.shared.auth import get_current_principal

    terminated = []
    monkeypatch.setattr(
        "motet.core.distributed.seats.lifecycle.get_lifecycle_service",
        lambda: SimpleNamespace(auto_terminate_unhealthy_workers=lambda: terminated.append(1) or []),
    )
    app = FastAPI()
    app.include_router(workers_api.router)
    path = next(r.path for r in workers_api.router.routes if r.path.endswith("/terminate-unhealthy"))
    for principal, allowed in (
        (Principal(id="u", roles=["user"], tenant_id="acme", project_id="default"), False),
        (Principal(id="admin", roles=["motet-admin"], tenant_id="operator", project_id="default"), True),
        (Principal(id="api_key", roles=[], tenant_id="platform", project_id="default", claims={"type": "api_key"}), True),
    ):
        app.dependency_overrides[get_current_principal] = lambda p=principal: p
        response = TestClient(app).post(path, headers={"X-API-Key": "anything"})
        assert (response.status_code != 403) is allowed, (principal.id, response.status_code)
    assert len(terminated) == 2


def test_anyone_not_signed_in_gets_the_counts_and_no_worker(client, monkeypatch) -> None:
    """Without credentials readiness and health name no worker: counts only."""
    _as(monkeypatch, None)
    readiness = client.get("/api/v1/workers/readiness").json()
    assert readiness["workers"] == {} and readiness["system_stats"] == {"total_workers": len(_FLEET)}
    health = client.get("/api/v1/workers/health").json()
    assert set(health) == {"status", "timestamp", "total_workers", "healthy_workers", "unhealthy_workers"}


def test_a_signed_in_member_sees_every_worker_without_the_tenant_layout(client, monkeypatch) -> None:
    from motet.core.types import Principal

    _as(monkeypatch, Principal(id="member", roles=["user"], tenant_id="acme"))
    readiness = client.get("/api/v1/workers/readiness").json()
    assert set(readiness["workers"]) == set(_FLEET)
    for details in readiness["workers"].values():
        assert "tools" not in details and "assigned_tenant_id" not in details
    health = client.get("/api/v1/workers/health").json()
    assert "worker_health" in health and "unhealthy_worker_ids" in health


def _counting_fleet(monkeypatch: pytest.MonkeyPatch, delay: float = 0.0) -> dict:
    """Patch the readiness and lifecycle services with fakes that count their reads and fail on the event loop."""
    reads = {"stats": 0, "all": 0}

    def _off_loop() -> None:
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()  # a fleet read on the event loop would block it

    def _stats() -> dict:
        _off_loop()
        time.sleep(delay)
        reads["stats"] += 1
        return {"total_workers": len(_FLEET), "read": reads["stats"]}

    def _all() -> dict:
        _off_loop()
        reads["all"] += 1
        return {wid: _worker(wid, tenant) for wid, (tenant, _slots) in _FLEET.items()}

    readiness = SimpleNamespace(get_readiness_stats=_stats, get_all_workers=_all, get_worker_tools=lambda wid: [])
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: readiness)
    monkeypatch.setattr(
        "motet.core.distributed.seats.lifecycle.get_lifecycle_service",
        lambda: SimpleNamespace(get_worker_health_metrics=lambda wid: None),
    )
    return reads


def test_callers_not_signed_in_share_one_cached_fleet_read(client, monkeypatch) -> None:
    reads = _counting_fleet(monkeypatch)
    _as(monkeypatch, None)
    first = [client.get(_prefix()).json() for _ in range(5)]
    assert reads == {"stats": 1, "all": 0}  # counts only: no per-worker read, and one stats read for all five
    assert all(body["workers"] == {} and body["system_stats"]["read"] == 1 for body in first)
    for _ in range(3):
        client.get("/api/v1/workers/health")
    assert reads["all"] == 1
    monkeypatch.setattr(workers_api, "_ANONYMOUS_COUNTS_TTL_SECONDS", 0.0)
    assert client.get(_prefix()).json()["system_stats"]["read"] == 2  # past its age the count is read again


def test_concurrent_callers_not_signed_in_wait_on_the_same_read(monkeypatch) -> None:
    monkeypatch.setattr(workers_api, "_anonymous_counts", {})
    # No cache to fall back on: the callers can only share the read still in flight.
    monkeypatch.setattr(workers_api, "_ANONYMOUS_COUNTS_TTL_SECONDS", 0.0)
    reads = _counting_fleet(monkeypatch, delay=0.2)
    _as(monkeypatch, None)
    app = FastAPI()
    app.include_router(workers_api.router)

    async def _burst() -> list:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            return await asyncio.gather(*(http.get(_prefix()) for _ in range(20)))

    responses = asyncio.run(_burst())
    assert all(r.json()["system_stats"]["read"] == 1 for r in responses)
    assert reads["stats"] == 1


def test_signed_in_callers_never_get_the_cached_counts(client, monkeypatch) -> None:
    reads = _counting_fleet(monkeypatch)
    _as(monkeypatch, None)
    client.get(_prefix())
    _as(monkeypatch, Principal(id="admin", roles=["motet-admin"], tenant_id="operator", project_id="default"))
    for _ in range(2):
        body = client.get(_prefix()).json()
        assert sorted(body["workers"]) == sorted(_FLEET)
    assert body["system_stats"]["read"] == 3 and reads["all"] == 2
    _as(monkeypatch, Principal(id="member", roles=["user"], tenant_id="acme", project_id="default"))
    client.get("/api/v1/workers/health")
    client.get("/api/v1/workers/health")
    assert reads["all"] == 4


def test_a_failed_anonymous_read_is_not_kept(client, monkeypatch) -> None:
    calls = []

    def _flaky() -> dict:
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("valkey down")
        return {"total_workers": 1}

    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service",
        lambda: SimpleNamespace(get_readiness_stats=_flaky),
    )
    _as(monkeypatch, None)
    assert client.get(_prefix()).json()["status"] == "error"
    assert client.get(_prefix()).json()["system_stats"] == {"total_workers": 1}
