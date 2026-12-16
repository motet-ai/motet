"""
Motet - data migration tests: the tenants a migration passes over

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    A migration works across tenants one tenant at a time
    (``tenant_projection.scan_each_tenant``), over the tenants in the
    tenant index. Migration tests seed a tenant's keys, not the index, so
    here every tenant whose keys a test seeded is a known tenant.
    ``tests/unit/core/tenancy`` covers the index path itself.

Dependencies:
    - motet.core.tenancy.tenant_projection: fleet_tenant_ids, the function replaced
    - motet.core.valkey_gateway.planes: tenant_segment, which first segments are tenants

Usage:
    Applies to every test in this directory (autouse).
"""

from __future__ import annotations

from typing import Any, List

import pytest

from motet.core.utils.redis_decode import redis_text


@pytest.fixture(autouse=True)
def tenants_from_seeded_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.tenancy import tenant_projection
    from motet.core.valkey_gateway.planes import tenant_segment

    def fleet(redis: Any) -> List[str]:
        firsts = {redis_text(key).split(":", 1)[0] for key in redis.scan_iter(match="*", count=1000)}
        return tenant_projection.fleet_tenants_from(t for t in firsts if tenant_segment(t))

    monkeypatch.setattr(tenant_projection, "fleet_tenant_ids", fleet)
