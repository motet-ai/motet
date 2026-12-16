"""
Motet - Migration 0009 Tests: the paused-run index moves under its tenant

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    A set stored at ``workflow_checkpoint:paused:{tenant}:{project}`` is
    moved to ``{tenant}:workflow_checkpoint:paused:{project}`` with its
    members and scores; a member the new set already has keeps its score;
    a run without a tenant (``global``) stays where it is; a plan deletes
    nothing; a second run finds nothing to move. Behind a routing client
    the old sets are read and deleted on the platform's own client (routed,
    ``workflow_checkpoint`` would read as a tenant id) and the moved set is
    written to the tenant's Valkey.

Dependencies:
    - motet.core.data_migrations.m0009_paused_runs_under_tenant
    - tests.fixtures.memory_redis: MemoryRedis

Usage:
    pytest tests/unit/core/data_migrations/test_m0009_paused_runs_under_tenant.py -q
"""

from __future__ import annotations

from motet.core.data_migrations import m0009_paused_runs_under_tenant as migration
from motet.core.data_migrations.base import MigrationContext
from tests.fixtures.memory_redis import MemoryRedis


def _seeded() -> MemoryRedis:
    redis = MemoryRedis()
    redis.zadd("workflow_checkpoint:paused:acme:default", {"wfrun-1": 100.0, "wfrun-2": 200.0})
    redis.zadd("workflow_checkpoint:paused:acme:research", {"wfrun-3": 300.0})
    redis.zadd("workflow_checkpoint:paused:global:default", {"wfrun-local": 50.0})
    redis.zadd("acme:workflow_checkpoint:paused:default", {"wfrun-2": 250.0})  # written since the deploy
    return redis


def test_a_plan_names_each_set_and_moves_nothing() -> None:
    redis = _seeded()
    rows = migration.run(MigrationContext(redis=redis, encryption_service=None), apply=False)
    assert [(r["key"], r["project_id"], r["runs"], r["status"]) for r in rows] == [
        ("workflow_checkpoint:paused:acme:default", "default", 2, "would_move"),
        ("workflow_checkpoint:paused:acme:research", "research", 1, "would_move"),
    ]
    assert redis.zcard("workflow_checkpoint:paused:acme:default") == 2


def test_apply_moves_members_keeps_newer_scores_and_leaves_tenantless_sets() -> None:
    redis = _seeded()
    rows = migration.run(MigrationContext(redis=redis, encryption_service=None), apply=True)
    assert [r["status"] for r in rows] == ["moved", "moved"]
    assert redis.zscore("acme:workflow_checkpoint:paused:default", "wfrun-1") == 100.0
    assert redis.zscore("acme:workflow_checkpoint:paused:default", "wfrun-2") == 250.0  # the live write wins
    assert redis.zscore("acme:workflow_checkpoint:paused:research", "wfrun-3") == 300.0
    assert not redis.exists("workflow_checkpoint:paused:acme:default")
    assert not redis.exists("workflow_checkpoint:paused:acme:research")
    assert redis.zcard("workflow_checkpoint:paused:global:default") == 1
    assert migration.run(MigrationContext(redis=redis, encryption_service=None), apply=True) == []


def test_only_the_named_tenants_move() -> None:
    redis = _seeded()
    redis.zadd("workflow_checkpoint:paused:globex:default", {"wfrun-g": 1.0})
    rows = migration.run(MigrationContext(redis=redis, encryption_service=None, tenants=["globex"]), apply=True)
    assert [r["tenant_id"] for r in rows] == ["globex"]
    assert redis.zcard("workflow_checkpoint:paused:acme:default") == 2


class _Routed:
    """A routing client's shape: ``router.platform`` holds the old sets; a routed SCAN of the old prefix refuses."""

    def __init__(self, platform: MemoryRedis, tenant: MemoryRedis) -> None:
        from types import SimpleNamespace

        self.router = SimpleNamespace(platform=platform)
        self._tenant = tenant

    def scan_iter(self, match: str = "", count: int = 0):
        from motet.core.distributed.plane_router import TenantValkeyUnmapped

        raise TenantValkeyUnmapped("tenant 'workflow_checkpoint' has no Valkey of its own (it is not provisioned)")

    def zadd(self, key: str, mapping: dict, nx: bool = False) -> int:
        assert key.startswith("acme:")
        return self._tenant.zadd(key, mapping, nx=nx)


def test_behind_a_routing_client_the_old_sets_are_the_platforms() -> None:
    platform, tenant = _seeded(), MemoryRedis()
    rows = migration.run(MigrationContext(redis=_Routed(platform, tenant), encryption_service=None), apply=True)
    assert [r["status"] for r in rows] == ["moved", "moved"]
    assert tenant.zscore("acme:workflow_checkpoint:paused:default", "wfrun-1") == 100.0
    assert not platform.exists("workflow_checkpoint:paused:acme:default")
    assert platform.zcard("workflow_checkpoint:paused:global:default") == 1
