"""
Motet - Base Routing Strategy Interface

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    Base routing strategy interface for the Motet distributed framework.
    Defines core interfaces for all routing strategies in the system.

Dependencies:
    - abc: Abstract base classes
    - pydantic: Data validation and serialization
    - enum: Enumeration types
    - typing: Type hints and annotations

Usage:
    from motet.core.workers.routing.strategies.base import RoutingStrategy, RoutingContext
    
    # Create custom strategy
    class MyStrategy(RoutingStrategy):
        async def route(self, context: RoutingContext) -> List[WorkerScore]:
            # Implementation
            pass

Notes:
    - Provides abstract base classes for routing strategies
    - Includes routing context and worker scoring
    - Supports pluggable routing algorithms
    - Integrates with distributed architecture
"""

from abc import ABC, abstractmethod
from pydantic import BaseModel, Field
from typing import Dict, List, Optional, Any
from enum import Enum


class RoutingPriority(Enum):
    """Priority levels for routing decisions"""
    LOW = 1
    NORMAL = 5
    HIGH = 8
    CRITICAL = 10


class WorkerScore(BaseModel):
    """Score assigned to a worker by a routing strategy"""
    worker_id: str
    score: float  # Higher is better
    reasoning: str
    metadata: Dict[str, Any] = Field(default_factory=dict)


class RoutingContext(BaseModel):
    """Context information for routing decisions"""
    command_type: str
    # The component the command belongs to (``motet.core.workers.components.component_of``).
    component: str
    priority: RoutingPriority
    timeout_seconds: int
    tenant_id: Optional[str] = None
    principal_id: Optional[str] = None
    session_id: Optional[str] = None
    preferred_region: Optional[str] = None
    max_cost: Optional[float] = None
    require_specific_worker: bool = False
    target_worker_id: Optional[str] = None
    
    # Worker targeting fields (ADR-0025)
    preferred_worker_ids: List[str] = Field(default_factory=list)  # Preferred workers in order
    worker_affinity: Optional[str] = None  # Affinity key for consistent worker selection
    avoid_worker_ids: List[str] = Field(default_factory=list)  # Workers to avoid
    
    # Pool type preference (ADR-0033)
    preferred_pool_type: Optional[str] = None  # "high_concurrency", "process", or None
    
    @classmethod
    def from_command(cls, command: Any) -> 'RoutingContext':
        """Create routing context from a distributed command"""
        from motet.core.workers.components import component_of

        tenant_id = getattr(command, 'tenant_id', None) or getattr(
            getattr(command, 'distributed_context', None), 'tenant_id', None
        )
        return cls(
            command_type=command.get_command_type(),
            component=component_of(command.get_command_type(), getattr(command, "data", None), tenant_id=tenant_id),
            priority=RoutingPriority(getattr(command.distributed_context, 'priority', 5)),
            timeout_seconds=getattr(command.distributed_context, 'timeout_seconds', 60),
            tenant_id=tenant_id,
            principal_id=getattr(
                getattr(command, 'distributed_context', None), 'principal_id', None
            ),
            session_id=getattr(command, 'session_id', None),
            preferred_region=getattr(command, 'preferred_region', None),
            max_cost=getattr(command, 'max_cost', None),
            require_specific_worker=getattr(command, 'require_specific_worker', False),
            target_worker_id=getattr(command.distributed_context, 'target_worker_id', None),
            # Worker targeting fields (ADR-0025)
            preferred_worker_ids=getattr(command.distributed_context, 'preferred_worker_ids', []),
            worker_affinity=getattr(command.distributed_context, 'worker_affinity', None),
            avoid_worker_ids=getattr(command.distributed_context, 'avoid_worker_ids', []),
            # Pool type preference (ADR-0033)
            preferred_pool_type=getattr(command.distributed_context, 'preferred_pool_type', None),
        )


class RoutingStrategy(ABC):
    """
    Base interface for all routing strategies.
    
    All routing algorithms must implement this interface to be pluggable
    into the WorkerRouter system.
    """
    
    @abstractmethod
    def select_worker(self, 
                     workers: List[Dict[str, Any]], 
                     context: RoutingContext) -> Optional[Dict[str, Any]]:
        """
        Select the optimal worker from available workers.
        
        Args:
            workers: List of available workers with their metadata
            context: Routing context with command requirements
            
        Returns:
            Selected worker dict or None if no suitable worker found
        """
        pass
    
    @abstractmethod
    def get_strategy_name(self) -> str:
        """Get human-readable name for this strategy"""
        pass
    
    def score_workers(self, 
                     workers: List[Dict[str, Any]], 
                     context: RoutingContext) -> List[WorkerScore]:
        """
        Score all workers for the given context.
        
        Default implementation calls select_worker and returns binary scores.
        Strategies can override this for more sophisticated scoring.
        
        Args:
            workers: List of available workers
            context: Routing context
            
        Returns:
            List of WorkerScore objects
        """
        scores = []
        selected_worker = self.select_worker(workers, context)
        
        for worker in workers:
            if selected_worker and worker.get('worker_id') == selected_worker.get('worker_id'):
                score = WorkerScore(
                    worker_id=worker.get('worker_id', 'unknown'),
                    score=1.0,
                    reasoning=f"Selected by {self.get_strategy_name()}",
                    metadata={'selected': True}
                )
            else:
                score = WorkerScore(
                    worker_id=worker.get('worker_id', 'unknown'),
                    score=0.0,
                    reasoning=f"Not selected by {self.get_strategy_name()}",
                    metadata={'selected': False}
                )
            scores.append(score)
        
        return scores
    
    def supports_context(self, context: RoutingContext) -> bool:
        """
        Check if this strategy can handle the given routing context.
        
        Default implementation returns True (all strategies support all contexts).
        Specialized strategies can override this.
        
        Args:
            context: Routing context to check
            
        Returns:
            True if strategy can handle this context
        """
        return True
    
    def get_strategy_metadata(self) -> Dict[str, Any]:
        """
        Get metadata about this strategy.
        
        Returns:
            Dictionary with strategy metadata
        """
        return {
            'name': self.get_strategy_name(),
            'type': self.__class__.__name__,
            'supports_scoring': hasattr(self, 'score_workers'),
            'supports_context_filtering': hasattr(self, 'supports_context'),
        }


# Utility functions for common routing operations

def calculate_load_score(worker: Dict[str, Any]) -> float:
    """Calculate load-based score for a worker (higher is better)"""
    current_load = worker.get('current_load', 1.0)
    return max(0.0, 1.0 - current_load)  # Invert load (lower load = higher score)
