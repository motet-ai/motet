"""
Motet - No transaction, pipeline or script spans planes (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    The operations that write a tenant's keys and the platform's together,
    each run through ``PlaneGuard``: every single command, pipeline and
    script they send keeps to one plane, so a router can send each to one
    Valkey. The tenant and bundle-registry projections (two scripts at one
    revision, each refusing an older one on its own), the projection
    reconcile, vault invalidation (the tenant's copy, then the platform's
    locator), the service-account copy (platform keys only), the artifact
    reindex queue (the tenant's queue, then the platform's hint) and the
    Valkey step of a tenant delete.

Dependencies:
    - tests.fixtures.plane_guard: the client that records mixed units of work
    - tests.fixtures.memory_redis / memory_catalog / memory_vault: in-memory Valkey and records

Usage:
    pytest tests/unit/core/valkey_gateway/test_no_operation_spans_planes.py -q
"""

from __future__ import annotations

import pytest

from motet.core.bundles.bundle_record import OwnerState
from tests.fixtures.memory_catalog import MemoryServiceAccountRecord, MemoryTenantCatalogRecord
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.plane_guard import PlaneGuard

pytestmark = pytest.mark.unit


@pytest.fixture
def guard() -> PlaneGuard:
    return PlaneGuard(MemoryRedis())


def _clean(guard: PlaneGuard, *planes: str) -> None:
    assert guard.violations == [], guard.violations
    assert guard.planes_seen() >= set(planes)


def test_a_tenant_projection_runs_one_script_per_plane_and_each_refuses_an_older_revision(guard) -> None:
    from motet.core.tenancy.tenant_projection import TENANT_INDEX_KEY, platform_revision_key, project_tenant

    record = MemoryTenantCatalogRecord()
    record.seed("acme")
    record.put_domain("acme", {"tenant_id": "acme"})
    assert project_tenant(guard, record, "acme")
    _clean(guard, "platform", "tenant:acme")
    assert "acme" in guard.smembers(TENANT_INDEX_KEY)
    assert not project_tenant(guard, record, "acme")  # the same revision again: both refuse
    guard.delete(platform_revision_key("acme"), TENANT_INDEX_KEY)  # the platform's part lost alone
    assert project_tenant(guard, record, "acme")
    assert "acme" in guard.smembers(TENANT_INDEX_KEY)


def test_the_tenant_reconcile_reads_each_planes_revisions_on_their_own(guard) -> None:
    from motet.core.tenancy.tenant_projection import reconcile_tenant_projection

    record = MemoryTenantCatalogRecord()
    for tenant in ("acme", "globex"):
        record.seed(tenant)
        record.put_domain(tenant, {"tenant_id": tenant})
    report = reconcile_tenant_projection(guard, record, force=True)
    assert set(report["rebuilt"]) >= {"acme", "globex"}
    _clean(guard, "platform", "tenant:acme", "tenant:globex")
    assert reconcile_tenant_projection(guard, record, force=True)["rebuilt"] == []


def test_a_bundle_registry_projection_keeps_the_owners_keys_and_the_platform_indexes_apart(guard) -> None:
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.bundle_projection import project_owner

    state = OwnerState(owner="acme", installs={"sales": {"name": "sales", "bundle_version": "1.0.0", "publisher": "acme"}},
                       history={"sales": [(1.0, {"action": "install", "bundle_version": "1.0.0"})]}, published=True)
    assert project_owner(guard, "acme", 3, state)
    _clean(guard, "platform", "tenant:acme")
    assert guard.hget(registry.install_index_key("sales"), "acme") == "1.0.0"
    assert not project_owner(guard, "acme", 2, state)  # older on both planes


def test_vault_invalidation_drops_the_tenants_copy_then_the_platform_locator(monkeypatch, events) -> None:
    from motet.core.security.vault_service import CredentialScope, CredentialType
    from tests.fixtures.memory_vault import memory_vault

    vault, redis = memory_vault(monkeypatch)
    guard = PlaneGuard(redis)
    vault.redis = guard
    stored = dict(credential_id="zoom_oauth", credential_type=CredentialType.CUSTOM, scope=CredentialScope.PRINCIPAL,
                  principal_id="alice", tenant_id="acme")
    assert vault.store_credential(credential_data={"token": "a"}, **stored)
    redis.set("motet:vault:locate:zoom_oauth", "acme")
    assert vault.store_credential(credential_data={"token": "b"}, **stored)
    _clean(guard, "platform", "tenant:acme")
    assert redis.get("motet:vault:locate:zoom_oauth") is None


@pytest.fixture
def events(monkeypatch) -> list:
    from motet.core.workers import events as events_module

    published: list = []
    monkeypatch.setattr(events_module.global_bus, "publish", lambda event: published.append(event))
    return published


def test_the_service_account_copy_is_platform_keys_only(guard) -> None:
    from motet.core.security.service_accounts import ServiceAccountManager

    sa = ServiceAccountManager(guard, record=MemoryServiceAccountRecord())
    token = sa.create_service_account(name="ci", tenant_id="acme", project_id="default", roles=["ci"],
                                      created_by="alice")
    meta = sa.verify_service_account(token)
    assert meta is not None and sa.revoke_service_account(meta.id)
    assert guard.violations == []
    assert guard.planes_seen() == {"platform"}


def test_the_reindex_queue_is_the_tenants_and_its_hint_the_platforms(guard) -> None:
    from motet.core.rag import reindex_queue as rq

    assert rq.queue_artifacts(guard, "acme", [("a1", "alice", "default")]) == 1
    _clean(guard, "platform", "tenant:acme")
    assert guard.hget(rq.queue_key("acme"), "a1")
    guard.srem(rq.TENANTS_KEY, "acme")  # the hint's step lost
    guard.sadd("motet:tenant:index", "acme")
    assert rq.rehint(guard) == ["acme"]
    assert rq.rehint(guard) == []  # checked again only after REHINT_SECONDS
    rq.forget_tenant(guard, "acme")
    assert guard.violations == []
    assert not guard.exists(rq.queue_key("acme")) and "acme" not in guard.smembers(rq.TENANTS_KEY)


def test_a_tenant_deletes_valkey_step_never_mixes_planes(guard) -> None:
    from motet.core.tenancy import tenant_purge

    guard.set("acme:mem:m1", "x")
    guard.sadd("motet:tenant:index", "acme", "globex")
    guard.hset("motet:bundle_installs:sales", "acme", "1.0")
    tenant_purge.purge_valkey(guard, "acme", service_account_refs=["sah_1"], schedule_ids=["s1"])
    assert guard.violations == []
    assert guard.smembers("motet:tenant:index") == {"globex"} and not guard.exists("acme:mem:m1")

