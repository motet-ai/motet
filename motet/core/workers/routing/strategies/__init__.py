"""
Motet - Routing Strategies

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Routing strategies the WorkerRouter picks between when it selects a
    worker for a command. The router chooses a strategy name from the
    routing context and instantiates it through STRATEGY_REGISTRY:
    specific_worker (a target worker id), seat_spread (an unpinned
    command that carries a tenant: spread over that tenant's seats),
    fastest_response (critical priority), geographic_proximity (a
    preferred region), cost_optimized (a max cost) and least_loaded (the
    default).

Dependencies:
    - strategies.base: RoutingStrategy, RoutingContext and WorkerScore
    - load_based, performance, geographic, cost, specific, spread: the six
      strategy implementations

Usage:
    from motet.core.workers.routing.strategies import get_strategy, list_strategies

    strategy = get_strategy("least_loaded")
    worker = strategy.select_worker(workers, context)
    names = list_strategies()

Notes:
    - WorkerRouter validates its default strategy against list_strategies()
      and falls back to the default when a strategy cannot be created.
    - specific_worker takes a target worker id, so the router builds it
      directly rather than through get_strategy().
"""

from .base import RoutingStrategy, WorkerScore
from .load_based import LeastLoadedStrategy
from .performance import FastestResponseStrategy
from .geographic import GeographicProximityStrategy
from .cost import CostOptimizedStrategy
from .specific import SpecificWorkerStrategy
from .spread import SeatSpreadStrategy

STRATEGY_REGISTRY = {
    'least_loaded': LeastLoadedStrategy,
    'fastest_response': FastestResponseStrategy,
    'geographic_proximity': GeographicProximityStrategy,
    'cost_optimized': CostOptimizedStrategy,
    'specific_worker': SpecificWorkerStrategy,
    'seat_spread': SeatSpreadStrategy,
}


def get_strategy(name: str, **kwargs) -> RoutingStrategy:
    """Get a routing strategy instance by name"""
    if name not in STRATEGY_REGISTRY:
        raise ValueError(f"Unknown routing strategy: {name}. Available: {list(STRATEGY_REGISTRY.keys())}")

    strategy_class = STRATEGY_REGISTRY[name]
    return strategy_class(**kwargs)


def list_strategies() -> list[str]:
    """Get list of available routing strategy names"""
    return list(STRATEGY_REGISTRY.keys())


__all__ = [
    'RoutingStrategy',
    'WorkerScore',
    'LeastLoadedStrategy',
    'FastestResponseStrategy',
    'GeographicProximityStrategy',
    'CostOptimizedStrategy',
    'SpecificWorkerStrategy',
    'SeatSpreadStrategy',
    'STRATEGY_REGISTRY',
    'get_strategy',
    'list_strategies',
]
