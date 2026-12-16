"""
Motet - Stored-data migration 0032 unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    0032: owners in the install, publisher and image-owner sets or an
    install index that are not tenants have their platform keys purged,
    and a tenant Valkey the map holds for one is discarded. Tenants, the
    platform and the shared discovery identity are left alone.

Dependencies:
    - motet.core.data_migrations.m0032_orphan_tenant_data: the migration
    - tests.fixtures.memory_redis: the platform Valkey

Usage:
    pytest tests/unit/core/data_migrations/test_m0032_orphan_tenant_data.py -q

Notes:
    - purge and discard are recorded, not run: their own tests cover them.
"""

from __future__ import annotations

from typing import List

import pytest

from motet.core.data_migrations import m0032_orphan_tenant_data as m
from motet.core.data_migrations.base import PHASE_CONTRACT
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


@pytest.fixture
def redis() -> MemoryRedis:
    store = MemoryRedis()
    store.sadd("motet:bundle_installs:_tenants", "platform", "acme", "gone")
    store.sadd("motet:bundle_publishers", "platform", "ghost")
    store.sadd("motet:bundle_image_owners", "discovery-tenant")
    store.hset("motet:bundle_installs:weather", mapping={"acme": "v1", "seat2-check-b": "v2"})
    return store


def _run(redis: MemoryRedis, apply: bool, mapped: List[str]) -> tuple:
    purged: List[str] = []
    discarded: List[str] = []
    rows = m.platform_orphans(redis, {"acme"}, apply=apply, mapped=mapped,
                              purge=lambda r, owner: purged.append(owner),
                              discard=lambda tenant: discarded.append(tenant))
    return rows, purged, discarded


def test_owners_that_are_not_tenants_are_purged_and_their_valkeys_discarded(redis: MemoryRedis) -> None:
    rows, purged, discarded = _run(redis, False, ["acme", "gone", "fcdeltest1"])
    assert {(r["store"], r["key"], r["status"]) for r in rows} == {
        ("platform_keys", "gone", "would_purge"), ("platform_keys", "ghost", "would_purge"),
        ("platform_keys", "seat2-check-b", "would_purge"),
        ("tenant_valkey", "gone", "would_discard"), ("tenant_valkey", "fcdeltest1", "would_discard"),
    }
    assert purged == [] and discarded == []

    rows, purged, discarded = _run(redis, True, ["acme", "gone", "fcdeltest1"])
    assert purged == ["ghost", "gone", "seat2-check-b"] and discarded == ["fcdeltest1", "gone"]


def test_it_is_a_contract_migration_of_platform_data_only() -> None:
    assert m.MIGRATION.phase == PHASE_CONTRACT and m.MIGRATION.reaches_tenant_valkeys is False


def test_the_real_index_names_are_read(redis: MemoryRedis) -> None:
    """The sets and indexes it reads are the registry's own names."""
    from motet.core.bundles.bundle_registry import (
        IMAGE_OWNERS_INDEX, INSTALL_INDEX, INSTALL_INDEX_TENANTS, PUBLISHERS_INDEX,
    )
    from motet.core.distributed.tenant_keys import product_key

    store = MemoryRedis()
    store.sadd(product_key(INSTALL_INDEX_TENANTS), "a")
    store.sadd(product_key(PUBLISHERS_INDEX), "b")
    store.sadd(product_key(IMAGE_OWNERS_INDEX), "c")
    store.hset(product_key(f"{INSTALL_INDEX}weather"), mapping={"d": "v1"})
    assert m._set_members(store) == {"a", "b", "c", "d"}
