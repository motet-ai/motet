"""
Motet - Commands List Tool

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    Commands list tool for the Motet distributed framework.
    Provides the ability to list and query available command types with
    descriptions, metadata, and example data structures. Enables LLMs to
    discover what commands can be scheduled or executed.

Dependencies:
    - pydantic: Data validation and model definitions
    - typing: Type hints and annotations
    - Tool registry and runtime stack
    - Command type registry
    - Command data registry
    - motet.core.tools.command_examples: the example payload for a command's data model

Usage:
    from motet.core.tools.builtin.commands_list import run

    # List all commands
    result = run({})
    
    # List commands with filtering
    result = run({
        "name_contains": "reasoning",
        "include_schema": True,
        "limit": 20
    })

Notes:
    - Lists available command types from command_type_registry
    - Bundle commands are registered in the worker's in-memory registry by the
      bundle sync (sync_installs), so they appear here automatically
    - Includes command metadata (timeout, priority, streaming)
    - Shows data class schema information
    - Supports filtering by name, implementation type, bundle
    - Returns example command_data structures
    - Integrates with command type and data registries
    - Includes comprehensive error handling
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from pydantic import BaseModel, Field

from ..command_examples import example_command_data
from ..registry import ToolRegistry
from ..windowing import budget_page
from ..protocol import ok, err


class CommandsListParams(BaseModel):
    """Parameters for listing commands."""
    name_contains: Optional[str] = Field(default=None, description="Filter commands by name containing this string")
    implementation_type: Optional[str] = Field(default=None, description="Filter by implementation type: 'class' or 'decorator'")
    bundle_id: Optional[str] = Field(default=None, description="Filter by bundle ID (manifest name)")
    include_schema: bool = Field(default=False, description="Include JSON schema for command data classes")
    include_metadata: bool = Field(default=True, description="Include command metadata (timeout, priority, streaming)")
    include_example: bool = Field(default=True, description="Include example command_data structure")
    limit: Optional[int] = Field(default=100, ge=1, le=500, description="Maximum number of commands to return")
    offset: int = Field(default=0, ge=0, description="Number of commands to skip")


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """
    List available command types (synchronous for Taskiq workers).

    Queries command_type_registry to retrieve all registered command types
    with their metadata, schemas, and example data structures.
    """
    try:
        # Parse parameters
        parsed = CommandsListParams(**(params or {}))
    except Exception as exc:
        return err(f"validation error: {exc}")
    
    try:
        # Import here to avoid circular dependencies at module level
        from motet.core.commands.command_type_registry import (
            command_type_registry, CommandImplementationType
        )
        from motet.core.commands.command_data_registry import command_data_registry
        
        # Get all command registrations
        all_registrations = command_type_registry.get_all_registrations()
        
        # Filter commands
        filtered_commands = []
        name_filter = (parsed.name_contains or "").lower().strip()
        
        for command_type, registration in all_registrations.items():
            # Filter by name
            if name_filter and name_filter not in command_type.lower():
                continue
            
            # Filter by implementation type
            if parsed.implementation_type:
                impl_type = parsed.implementation_type.lower()
                if impl_type == "class" and registration.implementation_type != CommandImplementationType.CLASS_BASED:
                    continue
                elif impl_type == "decorator" and registration.implementation_type != CommandImplementationType.DECORATOR_BASED:
                    continue
            
            # Filter by bundle_id
            if parsed.bundle_id and registration.bundle_id != parsed.bundle_id:
                continue
            
            # Build command info
            command_info: Dict[str, Any] = {
                "command_type": command_type,
                "implementation_type": registration.implementation_type.value,
                "version": registration.version,
            }
            
            # Add metadata if requested
            if parsed.include_metadata:
                command_info["metadata"] = registration.metadata or {}
                if registration.bundle_id:
                    command_info["bundle_id"] = registration.bundle_id
                if registration.hot_loadable:
                    command_info["hot_loadable"] = True
            
            # Get data class if available
            data_class = registration.data_class
            if not data_class:
                # Try to get from data registry
                data_class = command_data_registry.get(command_type)
            
            if data_class:
                # Get description from docstring
                if hasattr(data_class, '__doc__') and data_class.__doc__:
                    command_info["description"] = data_class.__doc__.strip().split('\n')[0]
                
                # Include schema if requested
                if parsed.include_schema:
                    try:
                        if hasattr(data_class, 'model_json_schema'):
                            command_info["schema"] = data_class.model_json_schema()
                        elif hasattr(data_class, 'schema'):
                            command_info["schema"] = data_class.schema()
                    except Exception:
                        pass  # Schema extraction failed, skip it
                
                # Include example if requested
                if parsed.include_example:
                    example = example_command_data(data_class)
                    if example:
                        command_info["example_data"] = example
            
            filtered_commands.append(command_info)

        # Sort by command_type
        filtered_commands.sort(key=lambda x: x["command_type"])
        
        # One page, sized so it fits the observation whole
        total = len(filtered_commands)
        start = min(parsed.offset, total)
        paginated_commands, next_offset = budget_page(
            filtered_commands, offset=start, limit=parsed.limit
        )
        
        result = {
            "total": total,
            "commands": paginated_commands,
            "limit": parsed.limit,
            "offset": parsed.offset,
            "filters": {
                "name_contains": parsed.name_contains,
                "implementation_type": parsed.implementation_type,
                "bundle_id": parsed.bundle_id,
            }
        }
        
        result["next_offset"] = next_offset
        if next_offset is not None:
            result["pagination_note"] = (
                f"Showing commands {start}-{next_offset} of {total}. Call again with "
                f"offset={next_offset} for the next page. Only use command names from a response."
            )
        
        return ok(result)
        
    except Exception as exc:
        return err(f"failed to list commands: {str(exc)}")


def _fmt(res: Dict[str, Any]) -> str:
    """Format result for observation."""
    if "error" in res:
        return f"commands_list(error={res['error']})"
    
    total = res.get("total", 0)
    return f"commands_list(count={total})"


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.commands_list",
        description="List available command types with descriptions, schemas, and examples. Use this to discover what commands can be scheduled or executed. Similar to core.tools_list but for distributed commands. "
        "Returns one page: the result carries total and next_offset; for the complete list, call again with "
        "offset=next_offset until next_offset is null. Filter with name_contains or bundle_id to narrow it. "
        "NEVER hallucinate or invent command names - only return commands that are actually in the response.",
        func=run,
        tool_schema=CommandsListParams,
        triggers=["commands:", "commands_list:", "list_commands:", "command_types:"],
        priority=5,
        observation_formatter=_fmt,
        category="system",
        # A page of the registry is not an artifact.
        presentation={"activity": "Listing commands", "offload_result": False},
        default_timeout_seconds=5.0,
        suggested_max_calls=5,
        cost_class="low",
    )


__all__ = ["register"]
