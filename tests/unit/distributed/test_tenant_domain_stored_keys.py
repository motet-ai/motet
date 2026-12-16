"""
Motet - Tenant Domain Stored Keys Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    A tenant domain record is read by field name. A stored record that
    carries a key the record does not name (``manager_id``,
    ``manager_mem_mib``) loads without error, its other fields intact, and
    the next ``upsert_domain`` writes the record without that key.

Dependencies:
    - motet.core.tenancy.tenant_domains.TenantDomainRegistry: upsert_domain
      and get_domain
    - tests.fixtures.memory_redis.MemoryRedis: the Valkey projection

Usage:
    pytest tests/unit/distributed/test_tenant_domain_stored_keys.py -q

Notes:
    - invalidate_domain_cache is monkeypatched to a no-op.
"""

from __future__ import annotations

import pytest

from motet.core.tenancy.tenant_domains import TenantDomainRegistry
from tests.fixtures.memory_redis import MemoryRedis

UNNAMED = {"manager_id": "mcp-tenant-acme", "manager_mem_mib": "4096"}


@pytest.fixture()
def registry(monkeypatch: pytest.MonkeyPatch) -> TenantDomainRegistry:
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.invalidate_domain_cache", lambda _tid: None)
    return TenantDomainRegistry(redis_client=MemoryRedis())


def test_a_stored_record_with_keys_the_record_does_not_name_loads_and_the_next_upsert_drops_them(
    registry: TenantDomainRegistry,
) -> None:
    registry.upsert_domain(tenant_id="acme", tier="pro", desired_workers=2, media_seats=2)
    assert registry.record.update_domain("acme", dict(UNNAMED))
    registry._project("acme")
    assert set(UNNAMED) <= set(registry.record.get_domain("acme"))

    loaded = registry.get_domain("acme")
    assert loaded is not None and (loaded.tier, loaded.desired_workers, loaded.media_seats) == ("pro", 2, 2)
    assert not set(UNNAMED) & set(loaded.to_dict())

    registry.set_status("acme", "ready")  # a partial update keeps the stored keys and still reads
    assert registry.get_domain("acme").status == "ready"

    again = registry.upsert_domain(tenant_id="acme", status="ready", tier="pro", desired_workers=2)
    assert again.media_seats == 2
    assert not set(UNNAMED) & set(registry.record.get_domain("acme"))
