"""
Motet - Tenant Plan Editor Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    The operator changes an organization's plan (tier, seat budget,
    largest size class, most seats per package) without re-provisioning:
    ``TenantDomainRegistry.set_plan`` moves only the fields it is given and
    leaves the rest of the domain as it was, refuses a seat budget lowered
    below what the seats that always run hold, and clears an admin's seat
    budget limit the new plan falls under. ``GET`` / ``PATCH
    /api/v1/tenants/{id}/plan`` are the platform role's alone and answer
    the plan as it applies, every tier's values and what a change did.
    ``GET /api/v1/tenants/plans`` lists every organization's plan from the
    stored record, a tenant whose Valkey projection is gone included.

Dependencies:
    - motet.core.tenancy.tenant_domains: TenantDomainRegistry.set_plan
    - motet.core.bundles.seat_settings: plan_tiers, tier_plan, plan_values
    - tests.fixtures.memory_redis.MemoryRedis: the Valkey projection
    - motet.interfaces.http.app: the endpoints, with the principal overridden

Usage:
    pytest tests/unit/distributed/test_tenant_plan.py -q

Notes:
    - invalidate_domain_cache is monkeypatched to a no-op, and
      ``seat_budget.fixed_seats_mib`` to a fixed 6 GiB of worker seats.
"""

from __future__ import annotations

from typing import Iterator

import pytest
from fastapi.testclient import TestClient

from motet.core.tenancy.tenant_domains import TenantDomainRegistry, TenantDomainValidationError
from motet.core.types import Principal
from tests.fixtures.memory_redis import MemoryRedis

PLATFORM_ADMIN = Principal(id="root", roles=["motet-admin"], tenant_id="operator")
ACME_ADMIN = Principal(id="ada", roles=["tenant-admin"], tenant_id="acme")


@pytest.fixture()
def registry(monkeypatch: pytest.MonkeyPatch) -> TenantDomainRegistry:
    from motet.core.bundles import seat_settings
    from motet.core.distributed.seats import seat_budget

    monkeypatch.setattr("motet.core.tenancy.tenant_domains.invalidate_domain_cache", lambda _tid: None)
    monkeypatch.setattr(seat_budget, "fixed_seats_mib", lambda tid, domain=None, **kw: {"worker": 6 << 10})
    monkeypatch.setenv(seat_budget.ENV_BUDGET_BY_TIER, "standard=16,pro=64")
    monkeypatch.setenv(seat_settings.ENV_PLAN_MAX_SIZE, "pro=xlarge")
    monkeypatch.setenv(seat_settings.ENV_PLAN_MAX_SEATS, "pro=8")
    reg = TenantDomainRegistry(redis_client=MemoryRedis())
    reg.upsert_domain(tenant_id="acme", status="ready", desired_workers=2, workspace_storage_gib=40,
                      max_package_seats=3, user_grant_mode="log")
    return reg


def test_a_plan_change_moves_only_the_fields_it_names(registry: TenantDomainRegistry) -> None:
    change = registry.set_plan("acme", seat_budget_gib=24)
    after = change.record
    assert after.seat_budget_gib == 24 and change.limit_cleared_gib == 0
    # Everything a re-provision would have reset stays as it was.
    assert (after.status, after.desired_workers, after.workspace_storage_gib, after.user_grant_mode) == (
        "ready", 2, 40, "log")
    assert (after.tier, after.max_package_seats, after.max_size_class) == ("standard", 3, "")
    after = registry.set_plan("acme", tier="pro", max_size_class="XLarge", max_package_seats=0).record
    assert (after.tier, after.max_size_class, after.max_package_seats, after.seat_budget_gib) == (
        "pro", "xlarge", 0, 24)
    assert registry.get_domain("acme").desired_workers == 2  # the stored record, not just the answer


def test_the_plan_as_it_applies_falls_back_to_the_tier(registry: TenantDomainRegistry) -> None:
    from motet.core.bundles.seat_settings import plan_tiers, plan_values, tier_plan

    assert plan_tiers() == ["pro", "standard"]
    assert tier_plan("pro") == {"tier": "pro", "seat_budget_gib": 64, "max_size_class": "xlarge",
                                "max_package_seats": 8}
    assert tier_plan("gold") == {"tier": "gold", "seat_budget_gib": 16, "max_size_class": "large",
                                 "max_package_seats": 4}
    record = registry.set_plan("acme", tier="pro").record
    assert plan_values(record) == {"tier": "pro", "seat_budget_gib": 64, "max_size_class": "xlarge",
                                   "max_package_seats": 3}  # its own 3 seats per package over the tier's 8


def test_a_bad_plan_is_refused_and_nothing_changes(registry: TenantDomainRegistry) -> None:
    with pytest.raises(TenantDomainValidationError, match="Invalid max_size_class"):
        registry.set_plan("acme", max_size_class="huge")
    with pytest.raises(TenantDomainValidationError, match="Invalid tier"):
        registry.set_plan("acme", tier="pro=64")
    with pytest.raises(TenantDomainValidationError, match="Invalid tier"):
        registry.set_plan("acme", tier="  ")
    with pytest.raises(TenantDomainValidationError, match="name at least one"):
        registry.set_plan("acme")
    with pytest.raises(TenantDomainValidationError, match="has no compute domain"):
        registry.set_plan("globex", seat_budget_gib=8)
    assert registry.get_domain("acme").tier == "standard"


def test_a_budget_below_the_seats_that_always_run_is_refused_only_when_lowered(
    registry: TenantDomainRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.distributed.seats import seat_budget

    with pytest.raises(TenantDomainValidationError, match="always run hold 6 GiB; a seat budget of 5 GiB"):
        registry.set_plan("acme", seat_budget_gib=5)
    assert registry.get_domain("acme").seat_budget_gib == 0
    assert registry.set_plan("acme", seat_budget_gib=6).record.seat_budget_gib == 6
    # Seats that always run grew past it since: raising the budget is never refused.
    monkeypatch.setattr(seat_budget, "fixed_seats_mib", lambda tid, domain=None, **kw: {"worker": 12 << 10})
    assert registry.set_plan("acme", seat_budget_gib=8).record.seat_budget_gib == 8
    # A tier change that lowers the budget is held to the same floor.
    registry.set_plan("acme", seat_budget_gib=0, tier="pro")
    with pytest.raises(TenantDomainValidationError, match="a seat budget of 8 GiB"):
        registry.set_plan("acme", seat_budget_gib=8)


def test_an_admins_limit_above_the_new_plan_is_cleared(registry: TenantDomainRegistry) -> None:
    registry.set_seat_budget_limit("acme", 12)
    assert registry.set_plan("acme", seat_budget_gib=12).record.seat_budget_limit_gib == 12  # at the plan: kept
    assert registry.set_plan("acme", seat_budget_gib=32).record.seat_budget_limit_gib == 12  # raised: kept
    change = registry.set_plan("acme", seat_budget_gib=10)
    assert change.limit_cleared_gib == 12 and change.record.seat_budget_limit_gib == 0


@pytest.fixture()
def client(registry: TenantDomainRegistry, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    from motet.interfaces.api.shared.auth import get_authenticated_principal
    from motet.interfaces.api.v1 import tenants
    from motet.interfaces.http import app

    monkeypatch.setattr(tenants, "_domain_registry", lambda: registry)
    app.dependency_overrides[get_authenticated_principal] = lambda: PLATFORM_ADMIN
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_authenticated_principal, None)


def test_the_operator_reads_and_changes_the_plan(client: TestClient, registry: TenantDomainRegistry) -> None:
    read = client.get("/api/v1/tenants/acme/plan")
    assert read.status_code == 200, read.text
    plan = read.json()
    assert plan["applies"] == {"tier": "standard", "seat_budget_gib": 16, "max_size_class": "large",
                               "max_package_seats": 3}
    assert plan["fixed_mib"] == 6 << 10 and plan["size_classes"] == ["small", "medium", "large", "xlarge"]
    assert [t["tier"] for t in plan["tiers"]] == ["pro", "standard"]
    registry.set_seat_budget_limit("acme", 12)
    changed = client.patch("/api/v1/tenants/acme/plan", json={"seat_budget_gib": 8, "max_package_seats": None})
    assert changed.status_code == 200, changed.text
    body = changed.json()
    assert body["seat_budget_gib"] == 8 and body["max_package_seats"] == 3 and body["seat_budget_limit_gib"] == 0
    assert body["notes"] and "limit of 12 GiB" in body["notes"][0]
    gold = client.patch("/api/v1/tenants/acme/plan", json={"tier": "gold"}).json()
    assert gold["tier"] == "gold" and "No plan setting names the tier 'gold'" in gold["notes"][0]
    assert "gold" in [t["tier"] for t in gold["tiers"]]
    assert registry.get_domain("acme").desired_workers == 2


def test_the_plan_is_the_operators_alone(client: TestClient) -> None:
    from motet.interfaces.api.shared.auth import get_authenticated_principal
    from motet.interfaces.http import app

    assert client.patch("/api/v1/tenants/acme/plan", json={}).status_code == 400
    assert client.patch("/api/v1/tenants/acme/plan", json={"seat_budget_gib": 4}).status_code == 400
    assert client.patch("/api/v1/tenants/acme/plan", json={"seat_budget_gib": -1}).status_code == 422
    assert client.get("/api/v1/tenants/globex/plan").status_code == 404
    app.dependency_overrides[get_authenticated_principal] = lambda: ACME_ADMIN
    assert client.get("/api/v1/tenants/acme/plan").status_code == 403
    assert client.patch("/api/v1/tenants/acme/plan", json={"seat_budget_gib": 64}).status_code == 403


def test_every_plan_is_listed_from_the_record(client: TestClient, registry: TenantDomainRegistry,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from motet.interfaces.api.shared.auth import get_authenticated_principal
    from motet.interfaces.api.v1 import tenants
    from motet.interfaces.http import app

    registry.upsert_domain(tenant_id="globex", tier="pro", seat_budget_gib=48)
    registry.set_seat_budget_limit("acme", 12)
    registry._r.delete(registry._domain_key("globex"))  # its Valkey projection is gone (asleep): the record still answers
    catalog = [SimpleNamespace(id=t) for t in ("acme", "globex", "initech", "platform")]
    monkeypatch.setattr(tenants, "_registry", lambda: SimpleNamespace(list_tenants=lambda: catalog))
    listed = client.get("/api/v1/tenants/plans")
    assert listed.status_code == 200, listed.text
    plans = {p["tenant_id"]: p for p in listed.json()["plans"]}
    assert sorted(plans) == ["acme", "globex"]  # initech has no domain; platform is no domain id
    assert plans["acme"]["applies"]["seat_budget_gib"] == 16 and plans["acme"]["seat_budget_limit_gib"] == 12
    assert plans["globex"]["seat_budget_gib"] == 48 and plans["globex"]["applies"]["max_size_class"] == "xlarge"
    assert [t["tier"] for t in listed.json()["tiers"]] == ["pro", "standard"]
    app.dependency_overrides[get_authenticated_principal] = lambda: ACME_ADMIN
    assert client.get("/api/v1/tenants/plans").status_code == 403
