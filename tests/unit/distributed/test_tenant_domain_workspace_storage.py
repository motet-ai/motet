"""
Motet - Tenant Domain Workspace Storage Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-18

Description:
    The domain record carries the operator's plan for a tenant's
    workspace storage (``workspace_storage_gib``) and the tenant admin's
    lower limit (``workspace_storage_limit_gib``): the plan survives an
    upsert that does not mention it, the limit is refused above the plan
    and kept across an upsert, and ``PUT /api/v1/tenants/{id}/workspace-storage``
    lets the tenant's own admin set it and nobody else. The tenant admin's
    most days a person's own workspace is kept unused
    (``workspace_retire_max_days``, ``PUT …/workspace-retire-max``) stays
    under the platform's, is kept across an upsert, and bounds the
    effective maximum. The seat budget's plan (``seat_budget_gib``) and the
    tenant admin's limit (``PUT …/seat-budget``) work the same way, and the
    limit is refused below what the seats that always run hold.

Dependencies:
    - motet.core.tenancy.tenant_domains: TenantDomainRegistry
    - tests.fixtures.memory_redis.MemoryRedis: the Valkey projection
    - motet.interfaces.http.app: the endpoint, with the principal overridden

Usage:
    pytest tests/unit/distributed/test_tenant_domain_workspace_storage.py -q

Notes:
    - invalidate_domain_cache is monkeypatched to a no-op.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from motet.core.tenancy.tenant_domains import TenantDomainRegistry, TenantDomainValidationError
from motet.core.types import Principal
from tests.fixtures.memory_redis import MemoryRedis


@pytest.fixture()
def registry(monkeypatch: pytest.MonkeyPatch) -> TenantDomainRegistry:
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.invalidate_domain_cache", lambda _tid: None)
    monkeypatch.delenv("MOTET_WORKSPACE_STORAGE_GIB", raising=False)
    monkeypatch.delenv("MOTET_OWN_WORKSPACE_RETIRE_MAX_DAYS", raising=False)
    return TenantDomainRegistry(redis_client=MemoryRedis())


def test_the_plan_persists_and_the_admins_limit_stays_under_it(registry: TenantDomainRegistry) -> None:
    assert registry.upsert_domain(tenant_id="acme", workspace_storage_gib=40).workspace_storage_gib == 40
    assert registry.upsert_domain(tenant_id="acme", tier="pro").workspace_storage_gib == 40  # not mentioned: kept
    assert registry.set_workspace_storage_limit("acme", 10).workspace_storage_limit_gib == 10
    assert registry.upsert_domain(tenant_id="acme").workspace_storage_limit_gib == 10  # a re-provision keeps it
    with pytest.raises(TenantDomainValidationError, match="the plan's 40 GiB"):
        registry.set_workspace_storage_limit("acme", 41)
    assert registry.set_workspace_storage_limit("acme", 0).workspace_storage_limit_gib == 0  # back to the plan
    with pytest.raises(TenantDomainValidationError, match="has no compute domain"):
        registry.set_workspace_storage_limit("globex", 5)


def test_a_domain_reads_the_same_through_the_portal_aware_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """A seat start reads its tenant's domain with the portal-aware client, so a sleeping Valkey's wake is not
    waited for on the worker's loop. The read is one pipeline of two commands and answers what the blocking
    client's does."""
    from motet.core.distributed.redis_manager import get_portal_redis_client

    monkeypatch.setattr("motet.core.tenancy.tenant_domains.invalidate_domain_cache", lambda _tid: None)
    store = MemoryRedis()
    written = TenantDomainRegistry(redis_client=store).upsert_domain(tenant_id="acme", tier="pro",
                                                                      workspace_storage_gib=40)
    through_portal = TenantDomainRegistry(get_portal_redis_client("tenant_domains", sync_client=store))
    assert through_portal.get_domain("acme") == written == TenantDomainRegistry(redis_client=store).get_domain("acme")
    assert through_portal.get_domain("globex") is None


def test_the_tenants_admin_sets_its_limit_and_a_member_cannot(registry: TenantDomainRegistry,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.interfaces.api.shared.auth import get_authenticated_principal
    from motet.interfaces.api.v1 import tenants
    from motet.interfaces.http import app

    registry.upsert_domain(tenant_id="acme")
    monkeypatch.setattr(tenants, "_domain_registry", lambda: registry)
    client = TestClient(app)
    try:
        app.dependency_overrides[get_authenticated_principal] = lambda: Principal(
            id="ada", roles=["tenant-admin"], tenant_id="acme")
        set_ = client.put("/api/v1/tenants/acme/workspace-storage", json={"limit_gib": 5})
        assert set_.status_code == 200, set_.text
        assert set_.json()["workspace_storage_limit_gib"] == 5 and set_.json()["workspace_storage_gib"] == 0
        assert client.put("/api/v1/tenants/acme/workspace-storage", json={"limit_gib": 21}).status_code == 400
        assert client.put("/api/v1/tenants/globex/workspace-storage", json={"limit_gib": 1}).status_code == 403
        app.dependency_overrides[get_authenticated_principal] = lambda: Principal(
            id="bo", roles=["user"], tenant_id="acme")
        assert client.put("/api/v1/tenants/acme/workspace-storage", json={"limit_gib": 1}).status_code == 403
    finally:
        app.dependency_overrides.pop(get_authenticated_principal, None)


def test_the_admins_most_days_unused_stays_under_the_platforms(registry: TenantDomainRegistry,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.tenancy.tenant_domains import effective_own_workspace_retire_max_days
    from motet.interfaces.api.shared.auth import get_authenticated_principal
    from motet.interfaces.api.v1 import tenants
    from motet.interfaces.http import app

    registry.upsert_domain(tenant_id="acme")
    assert effective_own_workspace_retire_max_days(registry.get_domain("acme")) == 365
    assert registry.set_workspace_retire_max("acme", 180).workspace_retire_max_days == 180
    assert registry.upsert_domain(tenant_id="acme").workspace_retire_max_days == 180  # a re-provision keeps it
    assert effective_own_workspace_retire_max_days(registry.get_domain("acme")) == 180
    with pytest.raises(TenantDomainValidationError, match="the platform's 365"):
        registry.set_workspace_retire_max("acme", 366)
    monkeypatch.setattr(tenants, "_domain_registry", lambda: registry)
    client = TestClient(app)
    try:
        app.dependency_overrides[get_authenticated_principal] = lambda: Principal(
            id="ada", roles=["tenant-admin"], tenant_id="acme")
        set_ = client.put("/api/v1/tenants/acme/workspace-retire-max", json={"max_days": 30})
        assert set_.status_code == 200, set_.text
        assert set_.json()["workspace_retire_max_days"] == 30
        app.dependency_overrides[get_authenticated_principal] = lambda: Principal(
            id="bo", roles=["user"], tenant_id="acme")
        assert client.put("/api/v1/tenants/acme/workspace-retire-max", json={"max_days": 1}).status_code == 403
    finally:
        app.dependency_overrides.pop(get_authenticated_principal, None)


def test_the_seat_budget_plan_persists_and_the_admins_limit_stays_between_the_fixed_seats_and_the_plan(
    registry: TenantDomainRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.distributed.seats import seat_budget
    from motet.interfaces.api.shared.auth import get_authenticated_principal
    from motet.interfaces.api.v1 import tenants
    from motet.interfaces.http import app

    monkeypatch.delenv(seat_budget.ENV_BUDGET_BY_TIER, raising=False)
    monkeypatch.setattr(seat_budget, "fixed_seats_mib", lambda tid, domain=None, **kw: {"worker": 6 << 10})
    assert registry.upsert_domain(tenant_id="acme", seat_budget_gib=32).seat_budget_gib == 32
    assert registry.upsert_domain(tenant_id="acme", tier="pro").seat_budget_gib == 32  # not mentioned: kept
    assert registry.set_seat_budget_limit("acme", 12).seat_budget_limit_gib == 12
    assert registry.upsert_domain(tenant_id="acme").seat_budget_limit_gib == 12  # a re-provision keeps it
    assert seat_budget.effective_seat_budget_mib(registry.get_domain("acme")) == 12 << 10
    with pytest.raises(TenantDomainValidationError, match="the plan's 32 GiB"):
        registry.set_seat_budget_limit("acme", 33)
    with pytest.raises(TenantDomainValidationError, match="always run hold 6 GiB"):
        registry.set_seat_budget_limit("acme", 5)
    monkeypatch.setattr(tenants, "_domain_registry", lambda: registry)
    client = TestClient(app)
    try:
        app.dependency_overrides[get_authenticated_principal] = lambda: Principal(
            id="ada", roles=["tenant-admin"], tenant_id="acme")
        set_ = client.put("/api/v1/tenants/acme/seat-budget", json={"limit_gib": 0})
        assert set_.status_code == 200, set_.text
        assert set_.json()["seat_budget_limit_gib"] == 0 and set_.json()["seat_budget_gib"] == 32
        assert client.put("/api/v1/tenants/acme/seat-budget", json={"limit_gib": 4}).status_code == 400
        assert client.put("/api/v1/tenants/globex/seat-budget", json={"limit_gib": 8}).status_code == 403
    finally:
        app.dependency_overrides.pop(get_authenticated_principal, None)
