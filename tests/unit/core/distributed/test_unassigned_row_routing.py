"""
Motet - Unassigned row routing tests: a row with no assignment routes nowhere

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Every worker has an assignment (a worker with none refuses to boot), so
    a roster row that names none serves no command. The registration hash
    stores None as ``"None"``; read back, ``WorkerInfo`` turns it into None,
    so the publisher puts the row in no roster group (not one named
    ``none``) and a tenant command does not route to it. Runs the real
    path: register and mark ready through ``WorkerReadinessService``,
    ``publish_rosters``, then ``WorkerRouter.route_command`` reading the
    published groups.

Dependencies:
    - tests.fixtures.memory_redis.MemoryRedis: every Redis client
    - SeatRegistry over MemorySeatStore: no seat or device record for the worker
    - motet.core.distributed.worker_readiness, tenant_roster
    - motet.core.workers.routing.worker_router.WorkerRouter

Usage:
    pytest tests/unit/core/distributed/test_unassigned_row_routing.py -q
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from motet.core.distributed import tenant_roster
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry
from motet.core.distributed.worker_readiness import WorkerInfo, WorkerReadinessService, WorkerState
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


@pytest.fixture
def redis(monkeypatch) -> MemoryRedis:
    from motet.core.distributed import worker_readiness as wr

    client = MemoryRedis()
    for where in ("worker_readiness", "redis_manager"):
        monkeypatch.setattr(f"motet.core.distributed.{where}.get_sync_redis_client", lambda *_a, **_k: client)
    # Process-wide seat view state: each test starts without it.
    monkeypatch.setattr(wr, "_SEAT_STATE", {"reader": None, "own_worker_id": None, "fleet": None})
    monkeypatch.setattr("motet.core.distributed.seats.registry.get_seat_registry",
                        lambda: SeatRegistry(MemorySeatStore()))
    # The test process routes as the platform worker does (whole fleet).
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "platform")
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "platform-test")
    # acme has no compute domain: its routing miss is no wake, just no worker.
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.tenant_domain_is_enforced", lambda _t: False)
    return client


def _register_unassigned(svc: WorkerReadinessService, worker_id: str, monkeypatch) -> None:
    """A row registered by a process with no assignment (a worker with none refuses to boot)."""
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: None)
    svc.register_worker(worker_id, serves=['core', 'mcp'], implements=['core', 'mcp', 'runtime'], skip_stale_cleanup=True)
    svc.mark_worker_ready(worker_id)
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "platform")


def test_the_hash_stores_none_as_text_and_workerinfo_reads_it_back_as_none() -> None:
    info = WorkerInfo.from_dict({
        "worker_id": "worker-1", "state": WorkerState.READY, "serves": [], "implements": [],
        "last_heartbeat": 0.0, "warmup_completed": True,
        "assigned_tenant_id": "None", "local_inference_manager_id": "null",
        "motet_version": "", "pool_type": "None",
    })
    assert info.assigned_tenant_id is None
    assert info.local_inference_manager_id is None
    assert info.motet_version is None and info.pool_type is None
    kept = WorkerInfo(worker_id="w", state=WorkerState.READY, serves=[], implements=[], last_heartbeat=0.0,
                      warmup_completed=True, assigned_tenant_id="acme")
    assert kept.assigned_tenant_id == "acme"


def test_a_row_with_no_assignment_is_in_no_group_and_serves_no_command(redis, monkeypatch) -> None:
    from motet.core.workers.routing.worker_router import WorkerRouter

    svc = WorkerReadinessService()
    _register_unassigned(svc, "worker-1", monkeypatch)
    assert redis.hget("worker:registration:worker-1", "assigned_tenant_id") == "None"
    assert svc.get_all_workers()["worker-1"].assigned_tenant_id is None

    counts = tenant_roster.publish_rosters(redis, svc)
    assert counts == {}
    assert not redis.exists("motet:roster:none") and not redis.exists("motet:roster:_shared")
    assert "none" not in redis.smembers(tenant_roster.ROSTER_INDEX)

    command = SimpleNamespace(
        get_command_type=lambda: "tool_list",
        distributed_context=SimpleNamespace(tenant_id="acme", component="core"),
    )
    decision = WorkerRouter(svc).route_command(command)
    assert decision.selected_worker is None
    assert decision.error
