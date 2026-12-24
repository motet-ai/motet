"""
Motet - Operator Domain Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    ``ensure_operator_domain`` gives ``operator``, the staff's organization,
    a catalog record, its tenant key and a ready domain with enforced user
    grants and a Valkey kept awake, leaves an existing domain as it is and
    sets its grant mode back to ``enforce`` and its Valkey back to kept
    awake when something changed them, and wakes a sleeping Valkey first.
    Run as a module it prints one ``OPERATOR_DOMAIN_REPORT`` line, the
    report ``finish-deploy`` reads, and exits 1 when the domain cannot be made.

Dependencies:
    - motet.core.tenancy.operator: ensure_operator_domain
    - motet.core.tenancy.tenant_domains: TenantDomainRegistry
    - tests.fixtures.memory_redis.MemoryRedis: the Valkey projection

Usage:
    pytest tests/unit/distributed/test_operator_domain.py -q

Notes:
    - The catalog record's creation is replaced by a recorder; the domain
      registry's record is the in-memory one the registry builds over
      MemoryRedis.
"""

from __future__ import annotations

from typing import List

import pytest

from motet.core.tenancy import operator
from motet.core.tenancy.tenant_domains import TenantDomainRegistry
from tests.fixtures.memory_redis import MemoryRedis


@pytest.fixture()
def registry(monkeypatch: pytest.MonkeyPatch) -> TenantDomainRegistry:
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.invalidate_domain_cache", lambda _tid: None)
    registry = TenantDomainRegistry(redis_client=MemoryRedis())
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.TenantDomainRegistry", lambda: registry)
    return registry


@pytest.fixture()
def catalogs(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """What was created: catalog records (``tenant:name``) and tenant keys (``kek:tenant``)."""
    from types import SimpleNamespace

    created: List[str] = []
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.ensure_tenant_catalog",
                        lambda tenant_id, name=None: created.append(f"{tenant_id}:{name}") or True)
    keys = SimpleNamespace(get_tenant_key=lambda tenant_id: created.append(f"kek:{tenant_id}"))
    monkeypatch.setattr("motet.core.security.encryption_service.get_encryption_service", lambda: keys)
    return created


def test_a_fresh_stack_gets_operator_with_enforced_grants(registry: TenantDomainRegistry, catalogs: List[str]) -> None:
    assert operator.ensure_operator_domain() == "created"
    domain = registry.get_domain("operator")
    assert (domain.status, domain.desired_workers, domain.user_grant_mode) == ("ready", 1, "enforce")
    assert domain.valkey_keep_awake is True
    assert catalogs == ["operator:Motet Operator", "kek:operator"]
    # A second boot changes nothing.
    assert operator.ensure_operator_domain() is None


def test_an_existing_domain_keeps_its_sizing_and_gets_enforce_back(registry: TenantDomainRegistry,
                                                                    catalogs: List[str]) -> None:
    registry.upsert_domain(tenant_id="operator", status="ready", desired_workers=3, user_grant_mode="off",
                           valkey_keep_awake=True)
    assert operator.ensure_operator_domain() == "grant mode restored"
    domain = registry.get_domain("operator")
    assert (domain.desired_workers, domain.user_grant_mode, domain.valkey_keep_awake) == (3, "enforce", True)


def test_a_domain_from_before_its_plan_kept_it_awake_gets_keep_awake(registry: TenantDomainRegistry,
                                                                      catalogs: List[str]) -> None:
    registry.upsert_domain(tenant_id="operator", status="ready", desired_workers=2, user_grant_mode="enforce")
    assert registry.get_domain("operator").valkey_keep_awake is False
    assert operator.ensure_operator_domain() == "Valkey kept awake restored"
    domain = registry.get_domain("operator")
    assert (domain.desired_workers, domain.user_grant_mode, domain.valkey_keep_awake) == (2, "enforce", True)
    assert operator.ensure_operator_domain() is None


def test_a_sleeping_operator_valkey_is_woken_before_its_key_is_read(
    registry: TenantDomainRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    from motet.core.distributed import tenant_valkey_sleep

    order: List[str] = []

    class _Keys:
        def get_tenant_key(self, tenant_id: str) -> bytes:
            order.append(f"key:{tenant_id}")
            return b"k" * 32

    monkeypatch.setattr("motet.core.tenancy.tenant_domains.ensure_tenant_catalog",
                        lambda tid, name=None: order.append(f"catalog:{tid}") or True)
    monkeypatch.setattr("motet.core.security.encryption_service.get_encryption_service", lambda: _Keys())
    monkeypatch.setattr(tenant_valkey_sleep, "wake_if_asleep", lambda tid: order.append(f"wake:{tid}") or True)
    assert operator.ensure_operator_domain() == "created"
    assert order == ["wake:operator", "catalog:operator", "key:operator"]


def test_a_failure_at_boot_is_logged_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> None:
        raise RuntimeError("catalog down")

    monkeypatch.setattr(operator, "ensure_operator_domain", broken)
    operator.ensure_operator_domain_logged()


def test_operators_valkey_is_mapped_before_its_key_and_domain_are_written(
    registry: TenantDomainRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a new stack operator's Valkey does not exist yet; its key and domain live there."""
    from motet.core.distributed import tenant_valkeys

    order: List[str] = []

    class _Keys:
        def get_tenant_key(self, tenant_id: str) -> bytes:
            order.append(f"key:{tenant_id}")
            return b"k" * 32

    monkeypatch.setattr("motet.core.tenancy.tenant_domains.ensure_tenant_catalog",
                        lambda tid, name=None: order.append(f"catalog:{tid}") or True)
    monkeypatch.setattr("motet.core.security.encryption_service.get_encryption_service", lambda: _Keys())
    monkeypatch.setattr(tenant_valkeys, "provision_missing",
                        lambda tids: order.append("valkey:" + ",".join(tids)) or {"provisioned": list(tids), "errors": {}})
    assert operator.ensure_operator_domain() == "created"
    assert order == ["valkey:operator", "catalog:operator", "key:operator"]

    monkeypatch.setattr(tenant_valkeys, "provision_missing", lambda tids: {"provisioned": [], "errors": {"operator": "no host"}})
    with pytest.raises(RuntimeError, match="operator's Valkey did not start"):
        operator.ensure_operator_domain()


def test_the_platforms_boot_seeds_each_named_tenant_and_logs_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """MOTET_SEED_TENANT_DOMAINS (local Compose: acme) is seeded where a tenant's Valkey can be started."""
    from motet.core.tenancy import tenant_domains

    seeded: List[str] = []

    def _seed(tid: str) -> None:
        if tid == "broken":
            raise RuntimeError("no host")
        seeded.append(tid)

    monkeypatch.setattr(tenant_domains, "seed_product_domain", _seed)
    monkeypatch.setenv("MOTET_SEED_TENANT_DOMAINS", "acme, broken;Globex")
    tenant_domains.seed_product_domains_logged()
    assert seeded == ["acme", "globex"]
    monkeypatch.delenv("MOTET_SEED_TENANT_DOMAINS")
    tenant_domains.seed_product_domains_logged()
    assert seeded == ["acme", "globex"]


def test_the_platforms_boot_mints_the_discovery_identitys_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """A seat listing an MCP server reads discovery-tenant's KEK and cannot mint it: a new stack's platform does."""
    from types import SimpleNamespace

    from motet.core.tenancy import tenant_domains

    asked: List[str] = []
    monkeypatch.setattr("motet.core.security.encryption_service.get_encryption_service",
                        lambda: SimpleNamespace(get_tenant_key=lambda tid: asked.append(tid)))
    tenant_domains.ensure_shared_kek_tenants_logged()
    assert asked == ["discovery-tenant"]


def test_the_module_prints_one_report_line_finish_deploy_reads(monkeypatch: pytest.MonkeyPatch,
                                                               capsys: pytest.CaptureFixture[str]) -> None:
    import json

    monkeypatch.setattr(operator, "ensure_operator_domain", lambda: "created")
    assert operator.main([]) == 0
    line = capsys.readouterr().out.strip().splitlines()[-1]
    assert line.startswith(f"{operator.REPORT_MARKER} ")
    assert json.loads(line.split(" ", 1)[1]) == {"ok": True, "done": "created"}

    monkeypatch.setattr(operator, "ensure_operator_domain", lambda: None)
    assert operator.main([]) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1].split(" ", 1)[1]) == {"ok": True, "done": ""}

    def _fails() -> None:
        raise RuntimeError("snapshot 'valkey.small' is not on this host's shelf")

    monkeypatch.setattr(operator, "ensure_operator_domain", _fails)
    assert operator.main([]) == 1
    report = json.loads(capsys.readouterr().out.strip().splitlines()[-1].split(" ", 1)[1])
    assert report == {"ok": False, "error": "RuntimeError: snapshot 'valkey.small' is not on this host's shelf"}
