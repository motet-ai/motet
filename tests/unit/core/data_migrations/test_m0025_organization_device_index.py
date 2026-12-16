"""
Motet - Stored-data migration 0025 tests (the organization's device index)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    The registry keeps an organization's live devices in its set at
    register and revoke. Devices registered before the set existed are
    put into it: a dry run counts and writes nothing, an apply makes the
    admin's listing find every live device and no revoked one, a second
    run is current, an index entry with no record is unreadable, and the
    migration is registered after 0024.

Dependencies:
    - motet.core.data_migrations.m0025_organization_device_index
    - motet.core.devices.registry: DeviceRegistry over MemoryRedis

Usage:
    pytest tests/unit/core/data_migrations/test_m0025_organization_device_index.py -q
"""

from __future__ import annotations

import base64
import os

from motet.core.data_migrations import REGISTRY
from motet.core.data_migrations import m0025_organization_device_index as migration
from motet.core.data_migrations.base import MigrationContext
from motet.core.devices.registry import DeviceRegistry
from tests.fixtures.memory_redis import MemoryRedis


def _key() -> str:
    return base64.b64encode(os.urandom(32)).decode()


def test_the_registry_keeps_the_organizations_set() -> None:
    registry = DeviceRegistry(client=MemoryRedis())
    laptop, _ = registry.register(principal_id="ada", tenant_id="acme", device_name="laptop", public_key=_key())
    desk, _ = registry.register(principal_id="bob", tenant_id="acme", device_name="desk", public_key=_key())
    registry.register(principal_id="eve", tenant_id="globex", device_name="other", public_key=_key())
    assert [d.device_id for d in registry.list_organization_devices("acme")] == [laptop.device_id, desk.device_id]
    registry.revoke("acme", "ada", laptop.device_id)
    assert [d.device_id for d in registry.list_organization_devices("acme")] == [desk.device_id]


def test_older_devices_join_the_set_and_a_second_run_is_current() -> None:
    redis = MemoryRedis()
    registry = DeviceRegistry(client=redis)
    laptop, _ = registry.register(principal_id="ada", tenant_id="acme", device_name="laptop", public_key=_key())
    desk, _ = registry.register(principal_id="bob", tenant_id="acme", device_name="desk", public_key=_key())
    gone, _ = registry.register(principal_id="bob", tenant_id="acme", device_name="old", public_key=_key())
    registry.revoke("acme", "bob", gone.device_id)
    redis.sadd(DeviceRegistry._key("acme", "index", "bob"), gone.device_id)  # a revoked one still in an index
    redis.delete(DeviceRegistry.organization_key("acme"))                    # the state before 0025
    ctx = MigrationContext(redis=redis, encryption_service=None)

    plan = migration.run(ctx, apply=False)
    assert plan == [{"store": "device_index", "key": "acme", "status": "would_index", "devices": 2}]
    assert registry.list_organization_devices("acme") == []

    assert migration.run(ctx, apply=True)[0]["status"] == "indexed"
    assert {d.device_id for d in registry.list_organization_devices("acme")} == {laptop.device_id, desk.device_id}
    assert migration.run(ctx, apply=True) == [{"store": "device_index", "key": "acme", "status": "current"}]


def test_an_index_entry_without_a_record_is_unreadable() -> None:
    redis = MemoryRedis()
    redis.sadd(DeviceRegistry._key("acme", "index", "ada"), "no-such-device")
    reports = migration.run(MigrationContext(redis=redis, encryption_service=None), apply=True)
    assert reports[0]["status"] == "unreadable" and reports[0]["key"] == "acme"


def test_it_is_registered_after_0024() -> None:
    ids = [m.id for m in REGISTRY]
    assert ids.index(migration.MIGRATION_ID) == ids.index("0024_artifact_listing_indexes") + 1
