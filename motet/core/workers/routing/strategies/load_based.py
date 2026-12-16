"""
Motet - Load-Based Routing Strategy

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-01

Description:
    The least_loaded routing strategy, the WorkerRouter's default. It picks
    the worker with the lowest current_load and can score every worker by
    spare capacity.

Dependencies:
    - strategies.base: RoutingStrategy, RoutingContext, WorkerScore and
      calculate_load_score

Usage:
    from motet.core.workers.routing.strategies.load_based import LeastLoadedStrategy

    strategy = LeastLoadedStrategy()
    worker = strategy.select_worker(workers, context)
    scores = strategy.score_workers(workers, context)

Notes:
    - Registered in STRATEGY_REGISTRY as least_loaded.
    - Workers without current_load count as fully loaded (1.0).
"""

from typing import Dict, List, Optional, Any
from .base import RoutingStrategy, RoutingContext, WorkerScore, calculate_load_score


class LeastLoadedStrategy(RoutingStrategy):
    """
    Route to the worker with the lowest current load.
    
    This is the most common load balancing strategy, ensuring even
    distribution of work across available workers.
    """
    
    def select_worker(self, 
                     workers: List[Dict[str, Any]], 
                     context: RoutingContext) -> Optional[Dict[str, Any]]:
        """Select worker with lowest current load"""
        if not workers:
            return None
        
        # Sort by current load (ascending)
        sorted_workers = sorted(workers, key=lambda w: w.get('current_load', 1.0))
        selected = sorted_workers[0]
        
        # Add selection metadata
        selected = selected.copy()
        selected['selection_reason'] = f"Least loaded (load: {selected.get('current_load', 'unknown')})"
        selected['load_rank'] = 1
        
        return selected
    
    def score_workers(self, 
                     workers: List[Dict[str, Any]], 
                     context: RoutingContext) -> List[WorkerScore]:
        """Score workers based on load (lower load = higher score)"""
        scores = []
        
        for worker in workers:
            load_score = calculate_load_score(worker)
            current_load = worker.get('current_load', 1.0)
            
            score = WorkerScore(
                worker_id=worker.get('worker_id', 'unknown'),
                score=load_score,
                reasoning=f"Load-based score: {load_score:.2f} (current load: {current_load:.2f})",
                metadata={
                    'current_load': current_load,
                    'load_score': load_score,
                    'active_commands': worker.get('active_commands', 0),
                    'max_concurrency': worker.get('max_concurrency', 1)
                }
            )
            scores.append(score)
        
        return scores
    
    def get_strategy_name(self) -> str:
        return "Least Loaded"
