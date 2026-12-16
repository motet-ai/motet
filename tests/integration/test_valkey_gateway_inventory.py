"""
Motet - Valkey gateway harness (integration): every key family through the running gateway

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Talks to the test stack's ``valkey-gateway`` service (``enforce`` mode)
    as real seats: worker and bundle seats authenticated by their
    leases, for two tenants. For every
    family in the inventory and every role, the owning tenant's seat is let
    through exactly what the inventory says and another tenant's seat is
    refused a tenant or seat family; another worker of the same
    tenant is refused a seat family. The same inventory runs against the
    rule engine in the unit suite; here the answer comes from the deployed
    process, Valkey's own key specifications and the real credential checks.

Dependencies:
    - The Docker test stack: ``valkey-gateway`` and its Valkey
    - motet.core.valkey_gateway.inventory, seat registry

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \
        python -m pytest tests/integration/test_valkey_gateway_inventory.py -q

Notes:
    - ``MOTET_VALKEY_GATEWAY_URL`` names the gateway (the test stack sets
      it); without it the module is skipped.
    - Keys belong to two random tenants or carry the probe id ``p1``; the
      test deletes, through the platform's routing client, only the keys that were
      not there before it ran.
"""

from __future__ import annotations

import os
import uuid
from typing import Any, Dict, List, Tuple

import pytest
import redis

from motet.core.valkey_gateway.inventory import (
    FAMILIES, PROBE_BUNDLE, PROBE_NAMESPACE, ROLES, instantiate, probes, sibling_probes,
)

pytestmark = pytest.mark.integration

GATEWAY_URL = os.getenv("MOTET_VALKEY_GATEWAY_URL", "")
if not GATEWAY_URL:
    pytest.skip("MOTET_VALKEY_GATEWAY_URL is not set (the Docker test stack sets it)", allow_module_level=True)


class _Seat:
    def __init__(self, tenant: str, seat_id: str, role: str, password: str) -> None:
        self.tenant, self.seat_id, self.role = tenant, seat_id, role
        url = redis.connection.parse_url(GATEWAY_URL)
        self.client = redis.Redis(host=url["host"], port=url.get("port", 6390), db=url.get("db", 0),
                                  username=seat_id, password=password, socket_timeout=10)

    def allowed(self, command: Tuple[str, ...]) -> bool:
        try:
            self.client.execute_command(*command)
        except redis.exceptions.NoPermissionError:
            return False
        except redis.exceptions.ResponseError:
            return True  # e.g. WRONGTYPE: the gateway let it through
        return True


def _leased(tenant: str, role: str) -> _Seat:
    from motet.core.distributed.seats.registry import get_seat_registry

    registry = get_seat_registry()
    seat_id = f"core_{uuid.uuid4().hex[:8]}"
    # A bundle seat's lease names its bundle and namespace: the probes' ``{B}`` and ``{N}``.
    fields = {"bundle_id": PROBE_BUNDLE, "namespace": PROBE_NAMESPACE} if role == "bundle" else None
    lease = registry.reserve(seat_id, role=role, tenant_id=tenant, host_id="harness", fields=fields)
    registry.record_start(seat_id, role=role, tenant_id=tenant, host_id="harness", fields=fields)
    assert lease, f"no lease for a {role} seat"
    return _Seat(tenant, seat_id, role, lease)


def _direct() -> Any:
    """The platform's own client: each key goes to its plane's Valkey (a tenant's keys to the tenant Valkey)."""
    from motet.core.distributed.redis_manager import get_sync_redis_client

    return get_sync_redis_client("gateway_inventory_test")


@pytest.fixture(scope="module")
def seats() -> Dict[str, Dict[str, _Seat]]:
    tenants = [f"gwi{uuid.uuid4().hex[:8]}", f"gwi{uuid.uuid4().hex[:8]}"]
    out: Dict[str, Dict[str, _Seat]] = {}
    for tenant in tenants:
        out[tenant] = {"worker": _leased(tenant, "worker"),
                       "bundle": _leased(tenant, "bundle"),
                       "sibling": _leased(tenant, "worker")}
    # Every key a probe can touch; the ones already there are left alone afterwards.
    direct = _direct()
    touched = {instantiate(f.key, tenant=t, seat=seat.seat_id)
               for f in FAMILIES for t, per in out.items() for seat in per.values()}
    existed = {k for k in touched if direct.exists(k)}
    yield out
    for key in touched - existed:
        direct.delete(key)
    for tenant in tenants:
        for key in direct.scan_iter(match=f"{tenant}:*", count=500):
            direct.delete(key)
    from motet.core.distributed.seats.registry import get_seat_registry

    for per_tenant in out.values():
        for seat in per_tenant.values():
            get_seat_registry().record_discard(seat.seat_id)


def test_every_seat_authenticated(seats) -> None:
    for per_tenant in seats.values():
        for seat in per_tenant.values():
            assert seat.client.ping(), f"{seat.role} {seat.seat_id} could not authenticate"


@pytest.mark.parametrize("role", ROLES)
def test_the_gateway_gives_each_family_what_the_inventory_says(seats, role) -> None:
    (tenant_a, per_a), (_, per_b) = list(seats.items())
    owner, stranger, sibling = per_a[role], per_b[role], per_a["sibling"]
    ids = {"tenant": tenant_a, "seat": owner.seat_id}
    wrong: List[str] = []
    for family in FAMILIES:
        for probe in probes(family, role, **ids, foreign=False):
            if owner.allowed(probe.command) is not probe.allowed:
                wrong.append(f"own {role} {' '.join(probe.command)}: expected {'allow' if probe.allowed else 'refuse'}")
        for probe in probes(family, role, **ids, foreign=True):
            if stranger.allowed(probe.command) is not probe.allowed:
                wrong.append(f"other tenant's {role} {' '.join(probe.command)}: expected {'allow' if probe.allowed else 'refuse'}")
        if family.owner == "seat" and role == "worker":
            for probe in sibling_probes(family, role, **ids):
                if sibling.allowed(probe.command):
                    wrong.append(f"sibling worker {' '.join(probe.command)}: expected refuse")
    assert not wrong, "\n".join(wrong)


def test_the_live_keys_of_the_harness_are_all_classified(seats) -> None:
    """The keys this test just created through the gateway all belong to a family."""
    from motet.core.valkey_gateway.inventory import unclassified_shapes

    from motet.core.utils.redis_decode import redis_text

    keys = [redis_text(k) for t in seats for k in _direct().scan_iter(match=f"{t}:*", count=500)]
    assert not unclassified_shapes(keys), unclassified_shapes(keys)
    assert keys, "the harness created no tenant keys"
    assert instantiate("{T}:audit:events", tenant=list(seats)[0], seat="") in keys
