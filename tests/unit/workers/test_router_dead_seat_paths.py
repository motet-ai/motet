"""
Motet - Dead Seat Rows on the Router's Unchecked Paths Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    What keeps a command off a minted seat that is no longer running. The
    roster publisher leaves out a minted seat no fresh host observation
    lists, so a router reading published groups never sees it. Two paths
    read rows the publisher did not filter: a fleet process routing from
    the full roster before anything is published, and a pinned target's
    row read live. The router has no ghost check of its own (one would read
    the seat registry on every route), so both paths can route a command to
    a dead seat's row; the waiting caller's watch (``target_unroutable``,
    host observations, every ``MOTET_COMMAND_TARGET_CHECK_SECONDS``) pulls
    the undelivered command back. These tests hold all three facts.

Dependencies:
    - motet.core.workers.routing.worker_router: WorkerRouter with its own filters
    - motet.core.distributed.command_reclaim: target_unroutable
    - motet.core.distributed.tenant_roster: observed_running_ids_of, is_ghost_row

Usage:
    pytest tests/unit/workers/test_router_dead_seat_paths.py -q

Notes:
    - The seat registry is a stand-in whose fresh observations list only
      ``core_live``; ``core_dead`` carries the Firecracker stamp.
    - The router runs its real filters; the trusted-identity read is
      patched to keep each row's own assignment.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Dict

import pytest

from motet.core.distributed.worker_readiness import WorkerInfo, WorkerState
from motet.core.workers.routing import worker_router as wr
from motet.core.workers.routing.strategies.base import RoutingContext, RoutingPriority


def _info(worker_id: str, *, stamp: str = "firecracker") -> WorkerInfo:
    return WorkerInfo(worker_id=worker_id, state=WorkerState.READY, serves=["core"], implements=["runtime", "core"],
                      assigned_tenant_id="acme", last_heartbeat=0.0, warmup_completed=True, max_concurrency=4,
                      lifecycle_backend=stamp)


@pytest.fixture()
def observed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fresh host observations list core_live only: core_dead's VM is gone."""
    registry = SimpleNamespace(observed_running_ids=lambda **_: {"core_live"})
    monkeypatch.setattr("motet.core.distributed.seats.registry.get_seat_registry", lambda: registry)
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: True)
    monkeypatch.setattr("motet.core.distributed.worker_tenancy.apply_trusted_identity", lambda workers, **_k: None)


def _router(monkeypatch: pytest.MonkeyPatch, rows: Dict[str, WorkerInfo], *, published: bool) -> wr.WorkerRouter:
    readiness = SimpleNamespace(routing_workers=lambda tenant_id: (dict(rows), published),
                                get_worker_info=lambda wid: rows.get(wid))
    router = wr.WorkerRouter(readiness)
    context = RoutingContext(command_type="core.agent_turn", component="core", priority=RoutingPriority.NORMAL,
                             timeout_seconds=60, tenant_id="acme")
    monkeypatch.setattr(wr.RoutingContext, "from_command", staticmethod(lambda command: context.model_copy()))
    return router


def test_the_publisher_leaves_out_a_dead_seat_the_router_never_drops_one(observed) -> None:
    from motet.core.distributed.tenant_roster import is_ghost_row, observed_running_ids_of

    rows = [{"worker_id": "core_dead", "lifecycle_backend": "firecracker"},
            {"worker_id": "core_live", "lifecycle_backend": "firecracker"},
            {"worker_id": "compose_1", "lifecycle_backend": None}]
    running = observed_running_ids_of(rows)
    assert [r["worker_id"] for r in rows if not is_ghost_row(r, running)] == ["core_live", "compose_1"]
    # The router's rows carry no lifecycle stamp, so a check there could never fire.
    router_rows = wr.WorkerRouter(SimpleNamespace())._rows({"core_dead": _info("core_dead")}, trusted=True)
    assert "lifecycle_backend" not in router_rows[0]


def test_the_full_roster_before_a_publish_can_route_to_a_dead_seat(observed, monkeypatch) -> None:
    router = _router(monkeypatch, {"core_dead": _info("core_dead")}, published=False)
    decision = router.route_command(SimpleNamespace())
    assert decision.selected_worker["worker_id"] == "core_dead"


def test_a_pinned_command_can_route_to_a_dead_seat(observed, monkeypatch) -> None:
    rows = {"core_live": _info("core_live"), "core_dead": _info("core_dead")}
    router = _router(monkeypatch, rows, published=True)
    decision = router.route_command(SimpleNamespace(), target_worker_id="core_dead")
    assert decision.selected_worker["worker_id"] == "core_dead"


def test_the_waiting_callers_watch_finds_the_dead_seat(observed, monkeypatch) -> None:
    from motet.core.distributed import command_reclaim

    rows = {"core_live": _info("core_live"), "core_dead": _info("core_dead")}
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service",
                        lambda: SimpleNamespace(get_worker_info=lambda wid: rows.get(wid)))
    assert command_reclaim.target_unroutable("core_dead") is True
    assert command_reclaim.target_unroutable("core_live") is False
