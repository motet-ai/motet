"""
Motet - Distributed Commands Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-16

Description:
    Unit tests for distributed command classes, serialization, and execution.

Dependencies:
    - pytest: test framework
    - motet.core.commands.distributed: core distributed types

Usage:
    pytest tests/integration/test_distributed_commands.py

Notes:
    - Runs without Redis or workers: commands are built and serialized in
      process, never dispatched.
"""

import pytest
from typing import Optional

from motet.core.commands.distributed import (
    DistributedCommand, DistributedCommandContext,
)
from motet.core.workers.components import CORE, component_of
# CommandSerializer removed - now using self-serializing commands


class MockDistributedCommand(DistributedCommand):
    """Mock distributed command for testing. Supports legacy test signature (command_id, task_id, test_data, context) and (command_id, context)."""

    def __init__(
        self,
        command_id: str,
        task_id=None,
        test_data: str = "test",
        context: Optional[DistributedCommandContext] = None,
    ):
        # Support legacy (command_id, context) where second arg is DistributedCommandContext
        if isinstance(task_id, DistributedCommandContext):
            context = task_id
            task_id = None
        # Support legacy (command_id, task_id, test_data, context) and (command_id, task_id, context)
        if context is not None and task_id is None:
            task_id = getattr(context, "task_id", "test-task-123")
        task_id = task_id or "test-task-123"
        from types import SimpleNamespace

        data = SimpleNamespace(test_data=test_data)
        kwargs = {}
        if context is not None:
            kwargs = dict(
                conversation_id=getattr(context, "conversation_id", "") or "",
                tenant_id=getattr(context, "tenant_id", "") or "default",
                principal_id=getattr(context, "principal_id", "") or "",
                project_id=getattr(context, "project_id", "") or "default",
            )
        super().__init__(task_id, data, command_id=command_id, **kwargs)
        self.test_data = test_data

    def _do_execute(self, worker_context):
        return {"result": f"mock_execution_{self.test_data}"}

    def get_command_type(self) -> str:
        return "mock_command"


@pytest.fixture
def sample_context():
    """Create a sample distributed command context"""
    return DistributedCommandContext(
        task_id="test-task-123",
        conversation_id="conv-456",
        tenant_id="tenant-789",
        principal_id="user-abc",
        timeout_seconds=60,
        priority=5,
        trace_id="trace-xyz"
    )


class TestDistributedCommandContext:
    """Test cases for DistributedCommandContext"""
    
    def test_context_creation_with_defaults(self):
        """Test context creation with default values"""
        context = DistributedCommandContext(task_id="test-123")
        
        assert context.task_id == "test-123"
        assert context.conversation_id == ""
        assert context.tenant_id == ""
        assert context.principal_id == ""
        assert not hasattr(context, "required_capabilities")
        assert context.timeout_seconds == 60
        assert context.priority == 5
        assert context.max_retries == 3
        assert context.tenant_isolation_required is True
    
    def test_context_creation_with_custom_values(self):
        """Test context creation with custom values"""
        context = DistributedCommandContext(
            task_id="custom-task",
            conversation_id="conv-123",
            tenant_id="tenant-456",
            principal_id="user-789",
            timeout_seconds=120,
            priority=8,
            max_retries=5,
            tenant_isolation_required=False,
        )
        
        assert context.task_id == "custom-task"
        assert context.conversation_id == "conv-123"
        assert context.tenant_id == "tenant-456"
        assert context.principal_id == "user-789"
        assert context.timeout_seconds == 120
        assert context.priority == 8
        assert context.max_retries == 5
        assert context.tenant_isolation_required is False


class TestDistributedCommand:
    """Test cases for DistributedCommand base class"""
    
    def test_command_creation(self, sample_context):
        """Test distributed command creation"""
        command = MockDistributedCommand("cmd-123", "test-task-123", "test_data", context=sample_context)
        
        assert command.command_id == "cmd-123"
        assert command.distributed_context.task_id == "test-task-123"
        assert command.test_data == "test_data"
        assert command.get_command_type() == "mock_command"
    
    def test_component(self, sample_context):
        """A command names no routing requirement; its component routes it (``core`` for a type no table names)"""
        command = MockDistributedCommand("cmd-123", "test-task-123", context=sample_context)

        assert not hasattr(command.distributed_context, "required_capabilities")
        assert component_of(command.get_command_type(), command.data) == CORE
