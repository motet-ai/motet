"""
Motet - Tenant Domain idle_ttl_seconds Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-03

Description:
    The domain record carries the tenant's idle TTL for the seat idle
    policy: 0 defers to the platform default, a negative value means
    never, and it survives an upsert that does not mention it.
    ``effective_idle_ttl_seconds`` is what the sweep reads.

Dependencies:
    - motet.core.tenancy.tenant_domains: TenantDomainRegistry,
      TenantDomainRecord, effective_idle_ttl_seconds
    - tests.fixtures.memory_redis.MemoryRedis: the Valkey projection
      the way Redis returns them
    - invalidate_domain_cache is monkeypatched to a no-op

Usage:
    pytest tests/unit/distributed/test_tenant_domain_idle_ttl.py -q

Notes:
    - Any negative stored value normalises to -1; effective returns None
      for it.
    - The platform default is MOTET_TENANT_IDLE_TTL_SECONDS (1800 unset); a
      default of 0 disables the sweep for every tenant on the default while
      an explicit tenant TTL still applies.
"""

from __future__ import annotations


import pytest

from motet.core.tenancy.tenant_domains import (
    TenantDomainRecord,
    TenantDomainRegistry,
    effective_idle_ttl_seconds,
)
from tests.fixtures.memory_redis import MemoryRedis


@pytest.fixture()
def registry(monkeypatch: pytest.MonkeyPatch) -> TenantDomainRegistry:
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.invalidate_domain_cache", lambda _tid: None)
    return TenantDomainRegistry(redis_client=MemoryRedis())


def test_idle_ttl_round_trips_and_persists(registry: TenantDomainRegistry) -> None:
    assert registry.upsert_domain(tenant_id="acme").idle_ttl_seconds == 0
    assert registry.upsert_domain(tenant_id="acme", idle_ttl_seconds=900).idle_ttl_seconds == 900
    assert registry.get_domain("acme").to_dict()["idle_ttl_seconds"] == 900
    # An upsert that does not mention it keeps it.
    assert registry.upsert_domain(tenant_id="acme", tier="pro").idle_ttl_seconds == 900
    # Every negative is the one "never" value.
    assert registry.upsert_domain(tenant_id="acme", idle_ttl_seconds=-30).idle_ttl_seconds == -1
    assert registry.get_domain("acme").idle_ttl_seconds == -1


def test_effective_ttl_reads_the_platform_default_and_never(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_TENANT_IDLE_TTL_SECONDS", raising=False)
    assert effective_idle_ttl_seconds(TenantDomainRecord(tenant_id="acme")) == 1800
    assert effective_idle_ttl_seconds(TenantDomainRecord(tenant_id="acme", idle_ttl_seconds=300)) == 300
    assert effective_idle_ttl_seconds(TenantDomainRecord(tenant_id="acme", idle_ttl_seconds=-1)) is None
    monkeypatch.setenv("MOTET_TENANT_IDLE_TTL_SECONDS", "60")
    assert effective_idle_ttl_seconds(TenantDomainRecord(tenant_id="acme")) == 60
    # A platform default of 0 disables the sweep for every tenant on the default.
    monkeypatch.setenv("MOTET_TENANT_IDLE_TTL_SECONDS", "0")
    assert effective_idle_ttl_seconds(TenantDomainRecord(tenant_id="acme")) is None
    assert effective_idle_ttl_seconds(TenantDomainRecord(tenant_id="acme", idle_ttl_seconds=120)) == 120
