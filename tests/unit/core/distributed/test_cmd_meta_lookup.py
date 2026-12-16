"""
Motet - Command metadata lookup tests: no keyspace search across tenants

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    ``_resolve_cmd_meta_key`` finds the ``cmd:meta`` hash an update should
    touch. Pins: with a tenant it reads only ``{tenant}:cmd:meta:{id}`` and
    never another tenant's row; without one, only a fleet process (the
    platform worker, the API) SCANs, and a seat does not.

Dependencies:
    - tests.fixtures.memory_redis: in-memory Redis
    - motet.core.distributed.redis_command_data_manager

Usage:
    pytest tests/unit/core/distributed/test_cmd_meta_lookup.py -q
"""

from __future__ import annotations

import pytest

from motet.core.distributed.redis_command_data_manager import RedisCommandDataManager
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


@pytest.fixture
def manager():
    redis = MemoryRedis()
    redis.sadd("motet:tenant:index", "acme", "globex")  # a fleet worker reads each known tenant's key in turn
    redis.hset("globex:cmd:meta:c1", mapping={"status": "executing"})
    return RedisCommandDataManager(redis_client=redis, enable_encryption=False)


def test_with_a_tenant_only_that_tenants_row_is_read(manager, monkeypatch) -> None:
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "platform")
    key, data = manager._resolve_cmd_meta_key("c1", "acme")
    assert key == "acme:cmd:meta:c1" and data == {}
    key, data = manager._resolve_cmd_meta_key("c1", "globex")
    assert key == "globex:cmd:meta:c1" and data


@pytest.mark.parametrize("assignment,found", [(None, True), ("platform", True), ("acme", False), ("unassigned", False)])
def test_without_a_tenant_only_fleet_workers_search(manager, monkeypatch, assignment, found) -> None:
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: assignment)
    key, data = manager._resolve_cmd_meta_key("c1", None)
    assert bool(data) is found
    assert key == ("globex:cmd:meta:c1" if found else "")
