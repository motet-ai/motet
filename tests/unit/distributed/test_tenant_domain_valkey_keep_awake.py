"""
Motet - Tenant Domain Valkey Keep-Awake Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    The domain record carries the operator's plan that a tenant's own
    Valkey never sleeps (``valkey_keep_awake``): off on a new domain, kept
    across an upsert that does not mention it, turned off again by one
    that says so, and carried by the provision command, the domain API's
    request and response and ``motet tenants domain provision``. The
    platform's boot leaves a seeded tenant whose Valkey sleeps as it is.

Dependencies:
    - motet.core.tenancy.tenant_domains: TenantDomainRegistry, seed_product_domains_logged
    - motet.core.commands.command_data_classes: ProvisionTenantData
    - motet.interfaces.api.v1.tenants: the domain request and response models
    - tests.fixtures.memory_redis.MemoryRedis: the Valkey projection

Usage:
    pytest tests/unit/distributed/test_tenant_domain_valkey_keep_awake.py -q

Notes:
    - invalidate_domain_cache is monkeypatched to a no-op.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from motet.core.tenancy.tenant_domains import TenantDomainRegistry
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


@pytest.fixture()
def registry(monkeypatch: pytest.MonkeyPatch) -> TenantDomainRegistry:
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.invalidate_domain_cache", lambda _tid: None)
    return TenantDomainRegistry(redis_client=MemoryRedis())


def test_keep_awake_is_off_by_default_kept_when_not_mentioned_and_turned_off_when_asked(
    registry: TenantDomainRegistry,
) -> None:
    assert registry.upsert_domain(tenant_id="acme").valkey_keep_awake is False
    assert registry.upsert_domain(tenant_id="acme", valkey_keep_awake=True).valkey_keep_awake is True
    assert registry.upsert_domain(tenant_id="acme", tier="pro").valkey_keep_awake is True  # not mentioned: kept
    assert registry.get_domain("acme").to_dict()["valkey_keep_awake"] is True
    assert registry.upsert_domain(tenant_id="acme", valkey_keep_awake=False).valkey_keep_awake is False


def test_the_provision_command_the_api_and_the_cli_carry_it() -> None:
    from motet.core.commands.command_data_classes import ProvisionTenantData
    from motet.interfaces.api.v1.tenants import TenantDomainProvisionRequest, TenantDomainResponse

    assert ProvisionTenantData(tenant_id="acme").valkey_keep_awake is None  # omitted: unchanged
    assert ProvisionTenantData(tenant_id="acme", valkey_keep_awake=True).valkey_keep_awake is True
    assert TenantDomainProvisionRequest(valkey_keep_awake=False).valkey_keep_awake is False
    assert TenantDomainProvisionRequest().valkey_keep_awake is None
    assert "valkey_keep_awake" in TenantDomainResponse.model_fields


def test_the_cli_sends_it_only_when_given(monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from motet_sdk.cli import tenants as cli

    sent: List[Dict[str, Any]] = []

    class _Response:
        def json(self) -> Dict[str, Any]:
            return {}

    monkeypatch.setattr(cli, "api_request", lambda method, url, **kw: sent.append(kw["json"]) or _Response())
    monkeypatch.setattr(cli, "get_api_headers", lambda: {})
    runner = CliRunner()
    for args in (["--valkey-keep-awake"], ["--valkey-may-sleep"], []):
        result = runner.invoke(cli.provision_domain, ["acme", *args, "--api-url", "http://localhost:8000"])
        assert result.exit_code == 0, result.output
    assert [p.get("valkey_keep_awake", "unchanged") for p in sent] == [True, False, "unchanged"]


def test_the_boot_leaves_a_seeded_tenant_whose_valkey_sleeps(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed import tenant_valkey_sleep
    from motet.core.tenancy import tenant_domains

    seeded: List[str] = []
    monkeypatch.setattr(tenant_domains, "seed_product_domain", lambda tid: seeded.append(tid))
    monkeypatch.setattr(tenant_valkey_sleep, "sleep_enabled", lambda: True)
    monkeypatch.setattr(tenant_valkey_sleep, "valkey_asleep", lambda tid, registry=None: tid == "acme")
    monkeypatch.setenv("MOTET_SEED_TENANT_DOMAINS", "acme,globex")
    tenant_domains.seed_product_domains_logged()
    assert seeded == ["globex"]
