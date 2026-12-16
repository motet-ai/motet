"""
Motet - Base Command System

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    Base command system for the Motet distributed framework.
    Provides abstract base classes, command context, and status definitions.

Dependencies:
    - abc: Abstract base classes
    - datetime: Time and date handling
    - enum: Enumeration types
    - typing: Type hints and annotations

Usage:
    from motet.core.commands.base import Command, CommandContext, CommandStatus
    
    # Create custom command
    class MyCommand(Command):
        async def execute(self, context: CommandContext):
            return {"result": "success"}

Notes:
    - Provides abstract base classes for commands
    - Includes command context and status management
    - Supports command lifecycle and execution
    - Integrates with distributed architecture
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from enum import Enum
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field


class CommandStatus(str, Enum):
    PENDING = "pending"
    EXECUTING = "executing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class CommandContext(BaseModel):
    """Context information for command execution"""
    task_id: str
    conversation_id: str = ""
    tenant_id: str = ""
    principal_id: str = ""
    project_id: str = "default"  # the project inside the organization
    metadata: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=datetime.utcnow)


class Command(ABC):
    """Abstract base class for all commands"""

    def __init__(self, command_id: str, context: CommandContext):
        self.command_id = command_id
        self.context = context
        self.status = CommandStatus.PENDING
        self.result: Optional[Any] = None
        self.error: Optional[Exception] = None
        self.executed_at: Optional[datetime] = None
        self.completed_at: Optional[datetime] = None

    @abstractmethod
    async def execute(self, stack) -> Any:
        """Execute the command"""
        pass

    @abstractmethod
    def get_command_type(self) -> str:
        """Get the command type for logging"""
        pass

    def to_dict(self) -> Dict[str, Any]:
        """Serialize command for logging/storage"""
        return {
            "command_id": self.command_id,
            "command_type": self.get_command_type(),
            "status": self.status.value,
            "task_id": self.context.task_id,
            "conversation_id": self.context.conversation_id,
            "tenant_id": self.context.tenant_id,
            "principal_id": self.context.principal_id,
            "project_id": self.context.project_id,
            "created_at": self.context.created_at.isoformat(),
            "executed_at": self.executed_at.isoformat() if self.executed_at else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "has_error": self.error is not None,
            "error_message": str(self.error) if self.error else None,
            "metadata": self.context.metadata,
        }

    async def _execute_with_tracking(self, stack) -> Any:
        """Execute command with status tracking"""
        self.status = CommandStatus.EXECUTING
        self.executed_at = datetime.utcnow()

        try:
            result = await self.execute(stack)
            self.result = result
            self.status = CommandStatus.COMPLETED
            self.completed_at = datetime.utcnow()
            return result
        except Exception as e:
            self.error = e
            self.status = CommandStatus.FAILED
            self.completed_at = datetime.utcnow()
            raise


__all__ = ["Command", "CommandContext", "CommandStatus"]


