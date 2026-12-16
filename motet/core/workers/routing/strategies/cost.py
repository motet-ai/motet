"""
Motet - Cost-Based Routing Strategy

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-01

Description:
    The cost_optimized routing strategy. The WorkerRouter selects it when
    the routing context sets max_cost; it picks the worker with the lowest
    cost_per_hour.

Dependencies:
    - strategies.base: RoutingStrategy and RoutingContext

Usage:
    from motet.core.workers.routing.strategies.cost import CostOptimizedStrategy

    worker = CostOptimizedStrategy().select_worker(workers, context)

Notes:
    - Registered in STRATEGY_REGISTRY as cost_optimized.
    - Workers without cost_per_hour count as 1.0.
"""

from typing import Dict, List, Optional, Any
from .base import RoutingStrategy, RoutingContext


class CostOptimizedStrategy(RoutingStrategy):
    """Route to most cost-effective workers"""
    
    def select_worker(self, workers: List[Dict[str, Any]], context: RoutingContext) -> Optional[Dict[str, Any]]:
        if not workers:
            return None
        
        # Select worker with lowest cost per unit
        cheapest_worker = min(workers, key=lambda w: w.get('cost_per_hour', 1.0))
        selected = cheapest_worker.copy()
        selected['selection_reason'] = f"Cost optimized (${cheapest_worker.get('cost_per_hour', 'unknown')}/hour)"
        
        return selected
    
    def get_strategy_name(self) -> str:
        return "Cost Optimized"
