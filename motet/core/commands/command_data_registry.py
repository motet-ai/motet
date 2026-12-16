"""
Motet - Command Data Registry

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    Thread-safe registry for command data classes in the Motet distributed framework.
    Provides centralized registration and retrieval of command data classes using a
    self-registration pattern to avoid circular imports, with duplicate
    registration detection.

Dependencies:
    - pydantic: Data validation and model definitions
    - structlog: Structured logging
    - typing: Type hints and annotations
    - motet.core.registry: ScopedRegistry and scope metadata primitives
    - motet.core.workers.concurrency_primitives: WorkerRLock so a duplicate check and its register are atomic

Usage:
    from motet.core.commands.command_data_registry import command_data_registry
    
    # Register command data class
    command_data_registry.register("tool_execution", ToolExecutionData)
    
    # Get command data class
    data_class = command_data_registry.get("tool_execution")
    
    # Create data instance
    data_instance = data_class(field="value")

Notes:
    - Provides thread-safe registry for command data classes
    - Supports self-registration pattern to avoid circular imports
    - Provides duplicate registration detection and error handling
    - Supports comprehensive command data class management
    - Integrates with distributed command system
    - Includes clear error messages for missing registrations
"""


from typing import Any, Dict, List, Optional, Type
from pydantic import BaseModel
import structlog
from ..registry import ScopedRegistry, RegistryScope, scope_from_qualified_name
from ..workers.concurrency_primitives import WorkerRLock

logger = structlog.get_logger(__name__)

# Type alias for command data classes
CommandDataClass = Type[BaseModel]


class CommandDataRegistry(ScopedRegistry[CommandDataClass]):
    """
    Thread-safe registry for command data classes.
    
    This registry uses a self-registration pattern to avoid circular imports:
    - Data class modules register themselves on import
    - Registry never imports data class modules
    
    Features:
    - Thread-safe with RLock
    - Duplicate registration detection
    - Clear error messages for missing registrations
    
    Example:
        >>> # In data class module
        >>> class MyCommandData(BaseCommandData):
        ...     field: str
        >>> 
        >>> command_data_registry.register("my_command", MyCommandData)
        >>> 
        >>> # Later, in executor
        >>> data_class = command_data_registry.get("my_command")
        >>> data_instance = data_class(field="value")
    """
    
    def __init__(self):
        super().__init__(registry_name="command_data_registry")
        self._lock = WorkerRLock()
        
    def register(
        self,
        key: str,
        item: CommandDataClass,
        *,
        scope: Optional[RegistryScope] = None,
        metadata: Optional[Dict[str, Any]] = None,
        overwrite: bool = False,
    ) -> None:
        """
        Register a command data class.
        
        Args:
            key: Unique command type identifier (e.g., "tool_execution")
            item: Pydantic BaseModel class for this command type
            scope: Optional registry scope (computed from key when omitted)
            metadata: Optional entry metadata forwarded to ScopedRegistry
            overwrite: Allow overwriting existing registration (default: False)
            
        Raises:
            ValueError: If key already registered with different class and overwrite=False
            
        Example:
            >>> command_data_registry.register("tool_execution", ToolExecutionData)
        """
        command_type = key
        data_class = item
        with self._lock:
            existing = super().get(command_type)
            if existing is not None and not overwrite:
                if existing != data_class:
                    raise ValueError(
                        f"Command type '{command_type}' already registered "
                        f"with {existing.__name__}, cannot register {data_class.__name__}. "
                        f"Use overwrite=True to force re-registration."
                    )
                # Already registered with same class, no-op
                return
            eff_scope = scope
            if eff_scope is None:
                eff_scope = scope_from_qualified_name(command_type)
            super().register(
                command_type,
                data_class,
                scope=eff_scope,
                metadata=dict(metadata or {}),
            )
            logger.debug(
                "Registered command data class",
                command_type=command_type,
                data_class=data_class.__name__,
                overwrite=overwrite
            )
    
    def get(self, key: str) -> Optional[CommandDataClass]:
        """
        Get a command data class by type.
        
        Args:
            key: Command type identifier
            
        Returns:
            Command data class or None if not found
            
        Example:
            >>> data_class = command_data_registry.get("tool_execution")
            >>> if data_class:
            ...     instance = data_class(tool_name="test", parameters={})
        """
        command_type = key
        data_class = super().get(command_type)
        if data_class is None:
            logger.debug(
                "Command data class not found",
                command_type=command_type,
                available_types=list(self.list_items().keys())[:10]  # Show first 10
            )
        return data_class

    def get_all(self) -> Dict[str, CommandDataClass]:
        """
        Get all registered command data classes.
        
        Returns:
            Dictionary mapping command types to their data classes
            
        Example:
            >>> all_classes = command_data_registry.get_all()
            >>> print(f"Registered: {len(all_classes)} command data classes")
        """
        return self.list_items()
    
    def get_types(self) -> List[str]:
        """
        Get all registered command types.
        
        Returns:
            List of command type strings, sorted alphabetically
            
        Example:
            >>> types = command_data_registry.get_types()
            >>> print(f"Available types: {', '.join(types[:5])}")
        """
        return sorted(self.list_items().keys())
    
    def is_registered(self, command_type: str) -> bool:
        """
        Check if a command type is registered.
        
        Args:
            command_type: Command type identifier
            
        Returns:
            True if registered, False otherwise
            
        Example:
            >>> if command_data_registry.is_registered("tool_execution"):
            ...     print("Tool execution is available")
        """
        return super().get(command_type) is not None
    
    def unregister(self, key: str) -> bool:
        """
        Unregister a command type.
        
        Useful for testing and hot-reloading scenarios.
        
        Args:
            key: Command type identifier
            
        Returns:
            True if unregistered, False if not found
            
        Example:
            >>> # For testing
            >>> command_data_registry.unregister("my_test_command")
        """
        command_type = key
        removed = super().unregister(command_type)
        if removed:
            logger.debug(
                "Unregistered command data class",
                command_type=command_type
            )
        return removed
    
    def clear(self) -> None:
        """
        Clear all registrations.
        
        Use with caution! This will remove all registered command data classes.
        Primarily for testing purposes.
        
        Example:
            >>> # In test teardown
            >>> command_data_registry.clear()
        """
        with self._lock:
            count = len(self.list_items())
            for command_type in list(self.list_items().keys()):
                super().unregister(command_type)
            logger.warning(
                "Cleared command data registry",
                cleared_count=count
            )
    
    def get_stats(self) -> Dict[str, int]:
        """
        Get registry statistics.
        
        Returns:
            Dictionary with the 'registered' count
            
        Example:
            >>> stats = command_data_registry.get_stats()
            >>> print(f"Registered: {stats['registered']}")
        """
        return {"registered": len(self.list_items())}


# Global singleton registry instance
command_data_registry = CommandDataRegistry()


# Module-level convenience functions
def register_command_data(
    command_type: str, 
    data_class: CommandDataClass,
    *,
    overwrite: bool = False
) -> None:
    """
    Register a command data class (convenience function).
    
    Args:
        command_type: Unique command type identifier
        data_class: Pydantic BaseModel class
        overwrite: Allow overwriting existing registration
    """
    command_data_registry.register(command_type, data_class, overwrite=overwrite)


def get_command_data_class(command_type: str) -> Optional[CommandDataClass]:
    """
    Get a command data class (convenience function).
    
    Args:
        command_type: Command type identifier
        
    Returns:
        Command data class or None if not found
    """
    return command_data_registry.get(command_type)


def get_all_command_data_classes() -> Dict[str, CommandDataClass]:
    """Get all command data classes (convenience function)."""
    return command_data_registry.get_all()


def get_command_types() -> List[str]:
    """Get all command types (convenience function)."""
    return command_data_registry.get_types()

