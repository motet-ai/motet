"""
Motet - Seat Spread Routing Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    A tenant's work is spread over its seats. The router takes
    ``seat_spread`` for every unpinned command that carries a tenant: its
    worker seats (``core``, ``mcp``), media seats and a package's bundle
    seats. The strategy picks the least loaded seat and takes seats tied
    at the lowest load in turn, per tenant and component, so a burst of
    short calls (which all read idle) still reaches every seat; a pin
    still goes to its seat.

Dependencies:
    - motet.core.workers.routing.strategies.spread: SeatSpreadStrategy
    - motet.core.workers.routing.worker_router: WorkerRouter (strategy choice and a whole route)

Usage:
    pytest tests/unit/workers/test_seat_spread_routing.py -q

Notes:
    - The router fixture disables filters, as test_pinned_routing.py does:
      these tests are about the choice among workers that passed.
"""

from __future__ import annotations

from collections import Counter
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.distributed.worker_readiness import WorkerInfo, WorkerState
from motet.core.workers.routing import worker_router as wr
from motet.core.workers.routing.strategies import STRATEGY_REGISTRY, get_strategy
from motet.core.workers.routing.strategies.base import RoutingContext, RoutingPriority
from motet.core.workers.routing.strategies.spread import SeatSpreadStrategy


def _context(component: str = "bundle:sales", tenant: str = "acme", **kw: Any) -> RoutingContext:
    return RoutingContext(command_type="sales.lookup", component=component, priority=RoutingPriority.NORMAL,
                          timeout_seconds=30, tenant_id=tenant, **kw)


def _worker(worker_id: str, load: float = 0.0) -> Dict[str, Any]:
    return {"worker_id": worker_id, "current_load": load}


def test_seats_tied_at_the_lowest_load_are_taken_in_turn() -> None:
    strategy = SeatSpreadStrategy()
    seats = [_worker("bundle_b"), _worker("bundle_a")]
    picks = [strategy.select_worker(seats, _context())["worker_id"] for _ in range(6)]
    assert picks == ["bundle_a", "bundle_b"] * 3


def test_a_less_loaded_seat_wins_over_the_turn() -> None:
    strategy = SeatSpreadStrategy()
    seats = [_worker("bundle_a", 0.5), _worker("bundle_b", 0.0), _worker("bundle_c", 0.5)]
    assert {strategy.select_worker(seats, _context())["worker_id"] for _ in range(4)} == {"bundle_b"}


def test_each_tenant_and_bundle_keeps_its_own_turn() -> None:
    strategy = SeatSpreadStrategy()
    seats = [_worker("bundle_a"), _worker("bundle_b")]
    assert strategy.select_worker(seats, _context())["worker_id"] == "bundle_a"
    assert strategy.select_worker(seats, _context(tenant="globex"))["worker_id"] == "bundle_a"
    assert strategy.select_worker(seats, _context(component="bundle:crm"))["worker_id"] == "bundle_a"
    assert strategy.select_worker(seats, _context())["worker_id"] == "bundle_b"


def test_one_seat_or_none() -> None:
    strategy = SeatSpreadStrategy()
    assert strategy.select_worker([], _context()) is None
    assert [strategy.select_worker([_worker("bundle_a")], _context())["worker_id"] for _ in range(3)] == ["bundle_a"] * 3


def test_the_strategy_is_registered() -> None:
    assert STRATEGY_REGISTRY["seat_spread"] is SeatSpreadStrategy
    assert isinstance(get_strategy("seat_spread"), SeatSpreadStrategy)


@pytest.mark.parametrize("component, tenant, pinned, expected", [
    ("bundle:sales", "acme", False, "seat_spread"),
    ("bundle:sales", "acme", True, "specific_worker"),
    ("core", "acme", False, "seat_spread"),
    ("mcp", "acme", False, "seat_spread"),
    ("core.media", "acme", False, "seat_spread"),
    ("core", "acme", True, "specific_worker"),
    ("core", None, False, "least_loaded"),
])
def test_the_router_spreads_every_unpinned_tenant_command(component: str, tenant: Any, pinned: bool,
                                                          expected: str) -> None:
    router = wr.WorkerRouter(SimpleNamespace(routing_workers=lambda tenant_id: ({}, True)))
    context = _context(component=component, tenant=tenant, target_worker_id="core_a" if pinned else None)
    assert router._determine_strategy(context) == expected


def _info(worker_id: str) -> WorkerInfo:
    return WorkerInfo(worker_id=worker_id, state=WorkerState.READY, serves=["bundle:sales"],
                      implements=["bundle:sales"], assigned_tenant_id="acme", last_heartbeat=0.0,
                      warmup_completed=True)


def test_a_bundles_calls_reach_both_of_its_seats(monkeypatch: pytest.MonkeyPatch) -> None:
    """A whole route: the same router, a dozen calls, both seats used evenly."""
    rows = {"bundle_one": _info("bundle_one"), "bundle_two": _info("bundle_two")}
    router = wr.WorkerRouter(SimpleNamespace(routing_workers=lambda tenant_id: (dict(rows), True),
                                             get_worker_info=lambda wid: rows.get(wid)))
    monkeypatch.setattr("motet.core.distributed.worker_tenancy.apply_trusted_identity", lambda workers, **_k: None)
    monkeypatch.setattr(router, "_apply_filters",
                        lambda workers, context: (list(workers), SimpleNamespace(get_killer_filter=lambda: None)))
    context = SimpleNamespace(target_worker_id=None, require_specific_worker=False, tenant_id="acme",
                              component="bundle:sales", session_id=None, avoid_worker_ids=None,
                              preferred_worker_ids=None, priority=RoutingPriority.NORMAL, preferred_region=None,
                              max_cost=None)
    monkeypatch.setattr(wr.RoutingContext, "from_command", staticmethod(lambda command: context))

    served: Counter = Counter()
    picks: List[str] = []
    for _ in range(12):
        decision = router.route_command(SimpleNamespace())
        picks.append(decision.selected_worker["worker_id"])
        served[picks[-1]] += 1
    assert served == {"bundle_one": 6, "bundle_two": 6}


def test_a_tenants_turns_reach_each_of_its_worker_seats(monkeypatch: pytest.MonkeyPatch) -> None:
    """Core work: a tenant with three worker seats gets each of them, not only the first one picked."""
    rows = {w: WorkerInfo(worker_id=w, state=WorkerState.READY, serves=["core", "mcp"], implements=["core", "mcp"],
                          assigned_tenant_id="acme", last_heartbeat=0.0, warmup_completed=True)
            for w in ("core_a", "core_b", "core_c")}
    router = wr.WorkerRouter(SimpleNamespace(routing_workers=lambda tenant_id: (dict(rows), True),
                                             get_worker_info=lambda wid: rows.get(wid)))
    monkeypatch.setattr("motet.core.distributed.worker_tenancy.apply_trusted_identity", lambda workers, **_k: None)
    monkeypatch.setattr(router, "_apply_filters",
                        lambda workers, context: (list(workers), SimpleNamespace(get_killer_filter=lambda: None)))
    context = SimpleNamespace(target_worker_id=None, require_specific_worker=False, tenant_id="acme",
                              component="core", session_id=None, avoid_worker_ids=None,
                              preferred_worker_ids=None, priority=RoutingPriority.NORMAL, preferred_region=None,
                              max_cost=None)
    monkeypatch.setattr(wr.RoutingContext, "from_command", staticmethod(lambda command: context))

    served = Counter(router.route_command(SimpleNamespace()).selected_worker["worker_id"] for _ in range(9))
    assert served == {"core_a": 3, "core_b": 3, "core_c": 3}

