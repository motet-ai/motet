"""
Motet - Provisioning Creates the Tenant Catalog Record Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    ``core.provision_tenant`` creates the tenant's catalog record and ``prod``
    motet when absent (minting the tenant's encryption key) before it writes
    the domain record, so a provisioned tenant is listed and keyed; an
    existing catalog record, its name included, is left as it is. A
    seeded tenant created this way (local compose's ``acme``) takes its
    seed's display name, not its id.

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis: catalog and domain store
    - motet.core.tenancy.tenant_domains: ensure_tenant_catalog
    - motet.core.commands.builtin.tenancy: provision_tenant

Usage:
    pytest tests/unit/core/test_provision_tenant_catalog.py -q

Notes:
    - The KEK mint, catalog COPY and search index are replaced with recorders.
"""

from __future__ import annotations

from typing import List
from unittest.mock import MagicMock

import pytest

from motet.core.tenancy import tenant_domains as td
from motet.core.tenancy import tenant_registry as tr
from motet.core.tenancy.tenant_registry import TenantRegistry
from tests.fixtures.memory_redis import MemoryRedis


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    redis = MemoryRedis()
    monkeypatch.setattr(tr, "get_sync_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr(td, "get_sync_redis_client", lambda *_a, **_k: redis)
    minted: List[str] = []
    monkeypatch.setattr(tr, "_mint_tenant_kek", lambda tid: minted.append(tid) or True)
    return minted


def test_a_missing_catalog_record_is_created_with_its_default_project_and_key(stores: List[str]) -> None:
    assert td.ensure_tenant_catalog("Globex") is True
    record = TenantRegistry().get_tenant("globex", include_projects=True)
    assert record.name == "globex" and [p.id for p in record.projects or []] == ["default"]
    assert stores == ["globex"]
    assert [t.id for t in TenantRegistry().list_tenants()] == ["globex"]


def test_a_seeded_tenant_created_here_takes_its_seed_name(stores: List[str]) -> None:
    assert td.ensure_tenant_catalog("acme") is True
    assert TenantRegistry().get_tenant("acme").name == "Acme"
    assert td.ensure_tenant_catalog("globex", name="Globex Inc") is True
    assert TenantRegistry().get_tenant("globex").name == "Globex Inc"


def test_an_existing_record_and_its_name_are_kept(stores: List[str]) -> None:
    TenantRegistry().create_tenant(tenant_id="acme", name="Acme Corp")
    stores.clear()
    assert td.ensure_tenant_catalog("acme") is False
    assert TenantRegistry().get_tenant("acme").name == "Acme Corp"
    assert stores == []  # no second mint
    assert td.ensure_tenant_catalog("acme") is False  # the default project exists now too


def test_provision_tenant_creates_the_catalog_record_before_the_domain(stores: List[str], monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin import tenancy
    from motet.core.commands.command_data_classes import ProvisionTenantData

    monkeypatch.setattr(tenancy, "require_platform_caller", lambda *a, **k: None)
    monkeypatch.setattr("motet.core.tools.tenant_catalog.materialize_tenant_catalog", lambda tid: {"copied": 0})
    monkeypatch.setattr("motet.core.tenancy.search_indexes.create_tenant_indexes",
                        lambda tids, **k: {t: {"artifact_index": "ready", "memory_index": "ready"} for t in tids})
    impl = getattr(tenancy.provision_tenant, "__wrapped__", tenancy.provision_tenant)
    out = impl(data=ProvisionTenantData(tenant_id="globex", desired_workers=1), motet=MagicMock())
    assert out["domain"]["tenant_id"] == "globex" and out["domain"]["status"] == "ready"
    assert TenantRegistry().get_tenant("globex").id == "globex"
    assert stores == ["globex"]
    impl(data=ProvisionTenantData(tenant_id="globex", desired_workers=2), motet=MagicMock())
    assert stores == ["globex"]  # re-provisioning mints nothing again


def test_a_tenants_own_valkey_comes_first(stores: List[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """Everything provisioning writes after lands in the tenant's own Valkey, so that is started and mapped first
    (on a test stack every tenant is on the test instance, and none is started)."""
    from motet.core.commands.builtin import tenancy
    from motet.core.commands.command_data_classes import ProvisionTenantData

    import os

    from motet.core.distributed import plane_router

    order: List[str] = []
    # The provisioning below is a stand-in that starts no Valkey, so the tenant's keys go where the
    # test instance was: a routing client (the Docker test stack) refuses a tenant it cannot place.
    own = os.environ.get("MOTET_TENANT_VALKEY_TEST_INSTANCE") or os.environ["MOTET_REDIS_URL"]
    monkeypatch.setitem(plane_router._RESOLVER, "tenant", lambda _tenant_id: own)
    monkeypatch.delenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", raising=False)
    monkeypatch.setattr(tenancy, "require_platform_caller", lambda *a, **k: None)
    monkeypatch.setattr("motet.core.distributed.tenant_valkeys.provision_tenant_valkey",
                        lambda tid: order.append(f"valkey:{tid}") or MagicMock(tenant_id=tid, seat_id="valkey_x", host_id="h1"))
    monkeypatch.setattr("motet.core.tools.tenant_catalog.materialize_tenant_catalog",
                        lambda tid: order.append("catalog") or {"copied": 0})
    monkeypatch.setattr("motet.core.tenancy.search_indexes.create_tenant_indexes",
                        lambda tids, **k: {t: {"artifact_index": "ready", "memory_index": "ready"} for t in tids})
    impl = getattr(tenancy.provision_tenant, "__wrapped__", tenancy.provision_tenant)
    impl(data=ProvisionTenantData(tenant_id="globex", desired_workers=1), motet=MagicMock())
    assert order == ["valkey:globex", "catalog"]
