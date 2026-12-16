"""
Motet - Stored-data migration 0007 tests: the global surface keys are dropped

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-18

Description:
    A plan names every ``motet:surface:*`` key and what it held (a
    built-in, a surface and who created it, an agent's override, the
    index) and deletes nothing; an apply deletes them; a second run finds
    none. Tenant surface keys are left alone.

Dependencies:
    - motet.core.data_migrations.m0007_global_surfaces_dropped
    - tests.fixtures.memory_redis.MemoryRedis

Usage:
    pytest tests/unit/core/data_migrations/test_m0007_global_surfaces_dropped.py -q
"""

from __future__ import annotations

import pytest

from motet.core.data_migrations import REGISTRY
from motet.core.data_migrations import m0007_global_surfaces_dropped as migration
from motet.core.data_migrations.base import MigrationContext
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


def _seeded() -> MemoryRedis:
    redis = MemoryRedis()
    redis.hset("motet:surface:meta:demo_chat", mapping={"id": "demo_chat", "builtin": "true"})
    redis.hset("motet:surface:meta:cursor_ide", mapping={"id": "cursor_ide", "created_by": "bundle:cursor",
                                                         "description": "IDE traffic"})
    redis.sadd("motet:surface:index", "demo_chat", "cursor_ide")
    redis.set("motet:surface:agent_allow:core.default", '["cli"]')
    redis.hset("acme:surfaces:catalog", mapping={"partner_portal": "{}"})
    return redis


def test_a_plan_names_each_key_and_deletes_nothing() -> None:
    redis = _seeded()
    rows = migration.run(MigrationContext(redis=redis, encryption_service=None), apply=False)
    assert [(r["key"], r["kind"], r["status"]) for r in rows] == [
        ("motet:surface:agent_allow:core.default", "agent_override", "would_delete"),
        ("motet:surface:index", "index", "would_delete"),
        ("motet:surface:meta:cursor_ide", "surface", "would_delete"),
        ("motet:surface:meta:demo_chat", "builtin_surface", "would_delete"),
    ]
    assert rows[0]["agent_id"] == "core.default"
    assert (rows[2]["surface_id"], rows[2]["created_by"]) == ("cursor_ide", "bundle:cursor")
    assert "description" not in rows[2]
    assert redis.exists("motet:surface:index")


def test_an_apply_deletes_them_and_a_second_run_finds_none() -> None:
    redis = _seeded()
    ctx = MigrationContext(redis=redis, encryption_service=None)
    assert {r["status"] for r in migration.run(ctx, apply=True)} == {"deleted"}
    assert list(redis.scan_iter(match="motet:surface:*")) == []
    assert redis.hgetall("acme:surfaces:catalog")  # a tenant's surfaces are not touched
    assert migration.run(ctx, apply=True) == []


def test_it_is_registered_after_0006() -> None:
    ids = [m.id for m in REGISTRY]
    assert ids.index("0007_global_surfaces_dropped") == ids.index("0006_pinned_fact_index") + 1
