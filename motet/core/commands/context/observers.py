"""
Motet - MotetContext Temporary Observer

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-03

Description:
        TemporaryObserver context manager used by MotetContext.observe_events.
    Registers an inline observer on entry and unregisters on exit.

Dependencies:
    - structlog: observer lifecycle logs
    - Event / EventFilter / Observer / EventPriority: worker event bus

Usage:
    from motet.core.commands.motet_context import MotetContext, get_motet_context
    from motet.core.commands.decorator import MotetContext, get_motet_context

Notes:
    - Must not import decorator at module level (avoids circular imports).
    - Builtin command imports stay lazy inside Motet*Helper methods.
    - Package split of the former single-file MotetContext runtime.
"""

from __future__ import annotations

from typing import Any, Callable, Optional, Set

import structlog

from motet.core.workers.observers import Event, EventFilter, EventPriority, Observer

logger = structlog.get_logger(__name__)

class TemporaryObserver:
    """
    Context manager for temporary event observation.
    
    Automatically registers an observer on entry and unregisters on exit,
    ensuring clean lifecycle management.
    
    ADR-0030: Decorator-Based Command Pattern - Phase 2
    """
    
    def __init__(
        self,
        observer_manager: Any,
        event_types: Set[str],
        callback: Callable[[Event], None],
        priority: int,
        custom_filter: Optional[Callable[[Event], bool]],
        command_id: str
    ):
        """
        Initialize temporary observer.
        
        Args:
            observer_manager: EventObserverManager instance
            event_types: Set of event types to observe
            callback: Function to call when events match
            priority: Minimum priority level
            custom_filter: Optional additional filter
            command_id: Command ID for observer naming
        """
        self.observer_manager = observer_manager
        self.event_types = event_types
        self.callback = callback
        self.priority = priority
        self.custom_filter = custom_filter
        self.command_id = command_id
        self.observer = None
    
    def __enter__(self):
        """Register observer on context entry."""
        if not self.observer_manager:
            logger.warning(
                "temporary_observer_no_manager",
                message="No observer_manager available, events will not be captured",
            )
            return self
        
        # Create inline observer class
        class InlineObserver(Observer):
            """Inline observer for temporary event capture."""
            
            def __init__(self, name: str, callback: Callable, event_types: Set[str], priority: int, custom_filter: Optional[Callable]):
                super().__init__(name)
                self._callback = callback
                self._event_types = event_types
                self._priority = priority
                self._custom_filter = custom_filter

            def get_event_filter(self) -> EventFilter:
                """Return event filter for this observer."""
                return EventFilter(
                    event_types=self._event_types,
                    min_priority=self._priority if isinstance(self._priority, EventPriority) else EventPriority(self._priority),
                    custom_filter=self._custom_filter
                )

            def on_event(self, event: Event) -> None:
                """Handle matching event."""
                try:
                    self._callback(event)
                except Exception as e:
                    logger.error(
                        "temporary_observer_callback_error",
                        error=str(e),
                        exc_info=True,
                    )
        
        # Create and register observer
        observer_name = f"temp_observer_{self.command_id[:8]}"
        self.observer = InlineObserver(
            name=observer_name,
            callback=self.callback,
            event_types=self.event_types,
            priority=self.priority,
            custom_filter=self.custom_filter
        )
        
        self.observer_manager.register_observer(self.observer)
        logger.debug(
            "temporary_observer_registered",
            event_types=list(self.event_types),
            command_id=self.command_id[:8],
        )
        
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        """Unregister observer on context exit."""
        if self.observer and self.observer_manager:
            self.observer_manager.unregister_observer(self.observer)
            logger.debug("temporary_observer_unregistered", command_id=self.command_id[:8])
        
        # Don't suppress exceptions
        return False
