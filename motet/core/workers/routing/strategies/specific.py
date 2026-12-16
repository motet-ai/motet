"""
Motet - Specific Worker Routing Strategy

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-16

Description:
    The specific_worker routing strategy: route a command to a named
    worker. The WorkerRouter selects it when the routing context carries a
    target worker id or requires a specific worker.

Dependencies:
    - strategies.base: RoutingStrategy and RoutingContext

Usage:
    from motet.core.workers.routing.strategies.specific import SpecificWorkerStrategy

    worker = SpecificWorkerStrategy("worker-1").select_worker(workers, context)

Notes:
    - Registered in STRATEGY_REGISTRY as specific_worker. The router builds
      one instance per target worker id rather than calling get_strategy().
"""


from typing import Dict, List, Optional, Any
from .base import RoutingStrategy, RoutingContext

class SpecificWorkerStrategy(RoutingStrategy):
    """
    Route command to a specific worker by ID.
    
    This strategy provides enhanced specific worker routing with
    proper validation, fallback options, and rich error reporting.
    """
    
    def __init__(self, 
                 target_worker_id: str,
                 allow_fallback: bool = False,
                 fallback_strategy: Optional[RoutingStrategy] = None):
        """
        Initialize specific worker strategy.
        
        Args:
            target_worker_id: ID of the target worker
            allow_fallback: Allow fallback if target worker unavailable
            fallback_strategy: Strategy to use for fallback
        """
        self.target_worker_id = target_worker_id
        self.allow_fallback = allow_fallback
        self.fallback_strategy = fallback_strategy
    
    def select_worker(self, 
                     workers: List[Dict[str, Any]], 
                     context: RoutingContext) -> Optional[Dict[str, Any]]:
        """Select the specific target worker"""
        if not workers:
            return None
        
        # Look for the target worker
        for worker in workers:
            if worker.get('worker_id') == self.target_worker_id:
                # Validate worker is suitable
                if self._validate_worker(worker, context):
                    selected = worker.copy()
                    selected['selection_reason'] = f"Specific worker requested: {self.target_worker_id}"
                    selected['specific_worker_match'] = True
                    return selected
                else:
                    # Worker found but not suitable
                    if self.allow_fallback and self.fallback_strategy:
                        fallback_worker = self.fallback_strategy.select_worker(workers, context)
                        if fallback_worker:
                            fallback_worker = fallback_worker.copy()
                            fallback_worker['selection_reason'] = f"Fallback from {self.target_worker_id}: {fallback_worker.get('selection_reason', 'fallback')}"
                            fallback_worker['specific_worker_fallback'] = True
                            fallback_worker['original_target'] = self.target_worker_id
                            return fallback_worker
                    return None
        
        # Target worker not found
        if self.allow_fallback and self.fallback_strategy:
            fallback_worker = self.fallback_strategy.select_worker(workers, context)
            if fallback_worker:
                fallback_worker = fallback_worker.copy()
                fallback_worker['selection_reason'] = f"Fallback (target {self.target_worker_id} not found): {fallback_worker.get('selection_reason', 'fallback')}"
                fallback_worker['specific_worker_fallback'] = True
                fallback_worker['original_target'] = self.target_worker_id
                return fallback_worker
        
        return None
    
    def _validate_worker(self, worker: Dict[str, Any], context: RoutingContext) -> bool:
        """Validate that the worker is suitable for the command"""
        # Check readiness (state is WorkerState.value: "ready", "accepting", "busy", etc.)
        state = worker.get('state')
        if isinstance(state, str):
            state = state.upper()
        if state not in ('READY', 'ACCEPTING'):
            return False
        
        # A pinned command reaches a worker whose image implements its component.
        if context.component not in set(worker.get('implements') or []):
            return False
        
        # Check load (allow some overload for specific requests)
        current_load = worker.get('current_load', 0.0)
        if current_load > 0.95:  # 95% threshold for specific workers
            return False
        
        return True
    
    def get_strategy_name(self) -> str:
        return f"Specific Worker ({self.target_worker_id})"
    
    def supports_context(self, context: RoutingContext) -> bool:
        """This strategy only supports contexts with specific worker requirements"""
        return context.require_specific_worker or context.target_worker_id is not None
