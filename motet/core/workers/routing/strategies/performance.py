"""
Motet - Performance-Based Routing Strategy

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    The fastest_response routing strategy. The WorkerRouter selects it for
    critical-priority commands. It picks the worker with the lowest estimated
    response time, estimated from the worker's current_load
    (1000 ms + current_load * 5000 ms).

Dependencies:
    - strategies.base: RoutingStrategy and RoutingContext

Usage:
    from motet.core.workers.routing.strategies.performance import FastestResponseStrategy

    worker = FastestResponseStrategy().select_worker(workers, context)

Notes:
    - Registered in STRATEGY_REGISTRY as fastest_response.
    - No execution times are recorded; the estimate is the only input.
"""

from typing import Any, Dict, List, Optional

from .base import RoutingContext, RoutingStrategy


class FastestResponseStrategy(RoutingStrategy):
    """Route to the worker with the lowest estimated response time."""

    def select_worker(self,
                      workers: List[Dict[str, Any]],
                      context: RoutingContext) -> Optional[Dict[str, Any]]:
        """Select the worker whose current load gives the lowest estimated response time."""
        if not workers:
            return None

        def _estimated_ms(worker: Dict[str, Any]) -> float:
            return 1000 + (worker.get('current_load', 1.0) * 5000)

        best = min(workers, key=_estimated_ms)
        selected = best.copy()
        estimate = _estimated_ms(best)
        selected['selection_reason'] = f"Fastest response (estimated {estimate:.0f}ms from load)"
        selected['performance_score'] = 1000.0 / estimate
        return selected

    def get_strategy_name(self) -> str:
        return "Fastest Response"
