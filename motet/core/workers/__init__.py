"""
Motet - Workers Module

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    Distributed worker system for the Motet framework.
    Provides event bus, observers, command execution, and distributed coordination.

Dependencies:
    - Event bus and messaging system
    - Observer pattern for monitoring
    - Command execution and routing
    - Distributed coordination primitives

Usage:
    from motet.core.workers import Event, global_bus, global_invoker, register_event_observer

    global_bus.publish_event(Event(event_type="task_completed", source="orchestrator"))
    register_event_observer(my_observer)
    result = global_invoker.execute_command(command)

Notes:
    - Provides distributed event bus with Redis support
    - Includes comprehensive observer system
    - Supports command execution and routing
    - Integrates with distributed coordination
"""

from .events import global_bus
from .observers import (
    Event, EventFilter, Observer,
    PerformanceObserver, WorkerObserver, CommandRoutingObserver, DistributedExecutionObserver,
)
from .event_observer_manager import (
    start_event_observers, stop_event_observers,
    register_event_observer, unregister_event_observer,
)
# Keep command_invoker imports lazy to avoid circular-import chains during early
# startup (e.g., registry modules importing concurrency primitives).
# Command routing is WorkerRouter; dispatch is Taskiq enqueue onto worker.{id}.

__all__ = [
    "global_bus",
    "Event",
    "EventFilter",
    "Observer",
    "PerformanceObserver",
    "WorkerObserver",
    "CommandRoutingObserver",
    "DistributedExecutionObserver",
    "start_event_observers",
    "stop_event_observers",
    "register_event_observer",
    "unregister_event_observer",
    "global_invoker",
]


def __getattr__(name: str):
    """
    Resolve ``global_invoker`` lazily.

    This keeps `import motet.core.workers` from pulling command
    orchestration modules while ``concurrency_primitives`` loads.
    """
    if name == "global_invoker":
        from .command_invoker import new_global_invoker
        return new_global_invoker
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
