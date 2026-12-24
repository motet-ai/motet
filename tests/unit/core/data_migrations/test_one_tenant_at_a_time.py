"""
Motet - Stored-data migration tests: a tenant's catch-up reaches no other tenant's Valkey

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    One tenant's pending migrations run while other tenants' Valkeys go to
    sleep, so nothing a migration reads may be another tenant's: a sleeping
    one answers ``ASLEEP`` and would fail the tenant being caught up. Every
    migration of the registry that a tenant can have pending runs here over
    a routing client with one Valkey a tenant, where the other tenant's is
    asleep and was reached before, as in a long-lived platform worker.

Dependencies:
    - motet.core.data_migrations: the registry, ``catch_up.run_tenant_pending``
    - motet.core.distributed.plane_router: the routing client
    - tests.fixtures.memory_redis: each Valkey

Usage:
    pytest tests/unit/core/data_migrations/test_one_tenant_at_a_time.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
import redis as redis_lib

from motet.core.data_migrations import REGISTRY
from motet.core.data_migrations.base import DataMigration, MigrationContext
from motet.core.data_migrations.catch_up import CatchUpResult, run_tenant_pending
from motet.core.data_migrations.record import MemoryDataMigrationRecord
from motet.core.deploy_phases import PHASE_EXPAND
from motet.core.distributed.plane_router import RoutingClient
from motet.core.distributed.tenant_valkey_sleep import waking
from motet.core.tenancy import tenant_projection
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

PLATFORM_URL = "redis://platform/0"
TENANTS = ("acme", "globex")
ONE_TENANTS = [m for m in REGISTRY if m.reaches_tenant_valkeys and m.phase == PHASE_EXPAND]


class _Valkey(MemoryRedis):
    """One instance, with its search indexes."""

    def __init__(self, *indexes: str) -> None:
        super().__init__()
        self.indexes = list(indexes)
        self.listed = 0

    def execute_command(self, *args: Any) -> Any:
        if args and args[0] == "FT._LIST":
            self.listed += 1
            return list(self.indexes)
        return super().execute_command(*args)


class _Asleep:
    """A sleeping tenant's Valkey: its gateway answers every command ``ASLEEP``."""

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        self.asked: List[str] = []

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)

        def _call(*args: Any, **_kwargs: Any) -> Any:
            self.asked.append(f"{name} {args[:1]}")
            raise redis_lib.ResponseError(f"ASLEEP tenant {self.tenant_id!r}'s Valkey is asleep")

        return _call


class _Stack:
    """The platform's Valkey, acme's (awake) and globex's (asleep), behind one routing client."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.platform = _Valkey()
        self.valkeys: Dict[str, Any] = {"acme": _Valkey("some_idx:acme"), "globex": _Asleep("globex")}
        monkeypatch.delenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", raising=False)
        # The asleep set is a hint: it has not caught up with globex going to sleep.
        monkeypatch.setattr(tenant_projection, "fleet_tenant_ids", lambda _redis: ["platform", *TENANTS])
        self.redis = RoutingClient(self.platform, lambda url: self.valkeys[url.split("//")[1].split(":")[0]],
                                   is_async=False, platform_url=PLATFORM_URL,
                                   url_for_tenant=lambda tenant: f"redis://{tenant}:6379/0")
        for tenant in TENANTS:  # a worker that has been up a while has reached both
            self.redis.router.client_for_url(f"redis://{tenant}:6379/0")
        self.context = MigrationContext(redis=self.redis, redis_binary=self.redis, encryption_service=object(),
                                        artifact_store=object())

    def catch_up(self, migration: DataMigration, tenant_id: str = "acme") -> CatchUpResult:
        record, result = MemoryDataMigrationRecord(), CatchUpResult(tenant_id=tenant_id)
        record.add_pending(migration.id, [tenant_id])
        with waking(tenant_id):
            run_tenant_pending(self.context, record, tenant_id, [migration.id], [migration],
                               lambda *_a, **_k: [], frozenset(), result)
        return result


@pytest.fixture
def stack(monkeypatch: pytest.MonkeyPatch) -> _Stack:
    return _Stack(monkeypatch)


@pytest.mark.parametrize("migration", ONE_TENANTS, ids=lambda m: m.id)
def test_no_migration_of_one_tenant_reaches_a_sleeping_one(migration: DataMigration, stack: _Stack) -> None:
    assert stack.catch_up(migration).ran == [migration.id]
    assert stack.valkeys["globex"].asked == []


def test_a_tenants_index_listing_is_its_own_valkeys_even_before_anything_reached_it(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A listing over the Valkeys reached so far would leave out the tenant's own, and its indexes unmigrated."""
    stack = _Stack(monkeypatch)
    stack.redis = RoutingClient(stack.platform, lambda url: stack.valkeys[url.split("//")[1].split(":")[0]],
                                is_async=False, platform_url=PLATFORM_URL,
                                url_for_tenant=lambda tenant: f"redis://{tenant}:6379/0")
    stack.context = MigrationContext(redis=stack.redis, encryption_service=object())
    listed: List[Any] = []

    def _run(ctx: MigrationContext, apply: bool) -> List[Dict[str, Any]]:
        listed.extend(ctx.redis.execute_command("FT._LIST"))
        return []

    stack.catch_up(DataMigration(id="9999_lists", description="lists", run=_run))
    assert listed == ["some_idx:acme"] and stack.valkeys["globex"].asked == []
