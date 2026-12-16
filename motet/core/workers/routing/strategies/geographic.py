"""
Motet - Geographic Routing Strategy

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-01

Description:
    The geographic_proximity routing strategy. The WorkerRouter selects it
    when the routing context names a preferred_region; it picks the least
    loaded worker in that region and falls back to the least loaded worker
    overall.

Dependencies:
    - strategies.base: RoutingStrategy and RoutingContext

Usage:
    from motet.core.workers.routing.strategies.geographic import GeographicProximityStrategy

    worker = GeographicProximityStrategy().select_worker(workers, context)

Notes:
    - Registered in STRATEGY_REGISTRY as geographic_proximity.
    - Matches on the worker's region field.
"""


from typing import Dict, List, Optional, Any
from .base import RoutingStrategy, RoutingContext


class GeographicProximityStrategy(RoutingStrategy):
    """Route to geographically closest workers"""
    
    def select_worker(self, workers: List[Dict[str, Any]], context: RoutingContext) -> Optional[Dict[str, Any]]:
        if not workers:
            return None
        
        preferred_region = context.preferred_region
        if not preferred_region:
            # No preference, use least loaded
            return min(workers, key=lambda w: w.get('current_load', 1.0))
        
        # Find workers in preferred region
        regional_workers = [w for w in workers if w.get('region') == preferred_region]
        
        if regional_workers:
            selected = min(regional_workers, key=lambda w: w.get('current_load', 1.0))
            selected = selected.copy()
            selected['selection_reason'] = f"Geographic proximity to {preferred_region}"
            return selected
        
        # No workers in preferred region, fall back to closest
        return min(workers, key=lambda w: w.get('current_load', 1.0))
    
    def get_strategy_name(self) -> str:
        return "Geographic Proximity"
