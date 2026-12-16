"""
Motet - Seat Spread Routing Strategy

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    The seat_spread routing strategy: how the WorkerRouter spreads a
    tenant's unpinned work over the tenant's seats that serve it: its Core
    worker seats (``core``, ``mcp``; up to the domain's ``desired_workers``),
    its media seats (``core.media``) and a tools package's bundle seats
    (``bundle:<id>``, up to the install's count). Each seat reads its own
    stream, so the router's choice is the only thing that spreads the work.
    The strategy picks the least loaded seat and, among seats tied at the
    lowest load, takes them in turn per (tenant, component). The roster's
    load lags a burst of short calls, which all read as idle, so the turn
    is what spreads them; a seat whose slots are filling stops tying and
    is passed over.

Dependencies:
    - strategies.base: RoutingStrategy and RoutingContext
    - motet.core.workers.concurrency_primitives: WorkerLock around the turn counters

Usage:
    from motet.core.workers.routing.strategies.spread import SeatSpreadStrategy

    strategy = SeatSpreadStrategy()
    worker = strategy.select_worker(workers, context)   # one of the tenant's seats, in turn

Notes:
    - Registered in STRATEGY_REGISTRY as ``seat_spread``; the router
      chooses it for every unpinned command that carries a tenant (and for
      a bundle's component). The tenant filters have already narrowed the
      candidates to that tenant's seats.
    - Turn counters live in the router's process; separate dispatching
      processes each keep their own turn, which still spreads.
    - With one seat it always answers that seat.
"""

from typing import Any, Dict, List, Optional, Tuple

from motet.core.workers.concurrency_primitives import WorkerLock

from .base import RoutingContext, RoutingStrategy

# Loads closer than this tie: the roster's load is a ratio of slots, so a
# real difference is at least one slot of a seat's concurrency.
LOAD_TIE = 1e-6


class SeatSpreadStrategy(RoutingStrategy):
    """Least loaded seat, ties taken in turn per (tenant, component)."""

    def __init__(self) -> None:
        self._turns: Dict[Tuple[str, str], int] = {}
        self._lock = WorkerLock()

    def select_worker(self, workers: List[Dict[str, Any]], context: RoutingContext) -> Optional[Dict[str, Any]]:
        """The least loaded worker; among those tied at the lowest load, the next in turn (by worker id)."""
        if not workers:
            return None
        lowest = min(float(w.get("current_load", 1.0) or 0.0) for w in workers)
        tied = sorted((w for w in workers if float(w.get("current_load", 1.0) or 0.0) - lowest <= LOAD_TIE),
                      key=lambda w: str(w.get("worker_id") or ""))
        key = (str(context.tenant_id or ""), str(context.component or ""))
        with self._lock:
            turn = self._turns.get(key, 0)
            self._turns[key] = turn + 1
        selected = dict(tied[turn % len(tied)])
        selected["selection_reason"] = (f"Seat spread for {context.component}: turn {turn % len(tied) + 1} of "
                                        f"{len(tied)} at load {lowest:.2f}")
        return selected

    def get_strategy_name(self) -> str:
        return "Seat Spread"


__all__ = ["LOAD_TIE", "SeatSpreadStrategy"]
