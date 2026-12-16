"""
Motet - Distributed Infrastructure Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    Unit tests for the distributed infrastructure: warm state type
    definitions and their registry, the ephemeral state registry, and
    DistributedCommand context and worker id resolution.

Dependencies:
    - pytest: test framework
    - unittest.mock: Redis client stand-in for the state registry
    - motet.core.distributed.state_registry: state types and registry
    - motet.core.commands.distributed: DistributedCommand and its context

Usage:
    pytest tests/unit/core/test_distributed.py -q

Notes:
    - No test reaches Redis or a worker.
"""
import pytest
from unittest.mock import MagicMock
from typing import Dict, Any

from motet.core.distributed.state_registry import (
    EphemeralStateRegistry,
    WorkerState,
    StateStatus,
    StateTypeDefinition,
    WarmStateTypeRegistry
)
from motet.core.commands.distributed import (
    DistributedCommand,
    DistributedCommandContext
)


class TestStateTypeDefinition:
    """Test state type definitions for warm state management."""

    @pytest.mark.unit
    def test_state_type_creation(self):
        """Test creating a state type definition."""
        state_type = StateTypeDefinition(
            name="test_state",
            default_ttl_seconds=300,
            reproduction_cost_ms=100,
            routing_weight=0.8
        )
        
        assert state_type.name == "test_state"
        assert state_type.default_ttl_seconds == 300
        assert state_type.reproduction_cost_ms == 100
        assert state_type.routing_weight == 0.8

    @pytest.mark.unit
    def test_state_type_serialization(self):
        """Test state type serialization."""
        state_type = StateTypeDefinition(
            name="mcp_connection",
            default_ttl_seconds=300,
            reproduction_cost_ms=150,
            routing_weight=0.9
        )
        
        serialized = state_type.to_dict()
        assert serialized["name"] == "mcp_connection"
        assert serialized["default_ttl_seconds"] == 300
        
        # Test deserialization (Pydantic v2)
        deserialized = StateTypeDefinition.model_validate(serialized)
        assert deserialized.name == state_type.name
        assert deserialized.routing_weight == state_type.routing_weight


class TestWorkerState:
    """Test worker state management."""

    @pytest.mark.unit
    def test_worker_state_creation(self):
        """Test creating worker state."""
        from datetime import datetime, timedelta
        state = WorkerState(
            worker_id="worker-1",
            worker_pid=12345,
            state_type="mcp_connection",
            status=StateStatus.ACTIVE,
            expires_at=datetime.utcnow() + timedelta(seconds=300),
            metadata={"server": "weather"}
        )
        
        assert state.worker_id == "worker-1"
        assert state.state_type == "mcp_connection"
        assert state.status == StateStatus.ACTIVE
        assert state.metadata["server"] == "weather"

    @pytest.mark.unit
    def test_worker_state_expiry(self):
        """Test worker state expiry logic."""
        from datetime import datetime, timedelta
        
        # Create expired state
        expired_state = WorkerState(
            worker_id="worker-1",
            worker_pid=1,
            state_type="test",
            status=StateStatus.ACTIVE,
            expires_at=datetime.utcnow() - timedelta(seconds=100)
        )
        
        assert expired_state.is_expired  # property, not method
        
        # Create active state
        active_state = WorkerState(
            worker_id="worker-2",
            worker_pid=2,
            state_type="test",
            status=StateStatus.ACTIVE,
            expires_at=datetime.utcnow() + timedelta(seconds=300)
        )
        
        assert not active_state.is_expired


class TestWarmStateTypeRegistry:
    """Test warm state type registry."""

    @pytest.mark.unit
    def test_built_in_state_types(self):
        """Test that built-in state types are registered."""
        registry = WarmStateTypeRegistry()
        
        type_names = list(registry.state_types)
        assert "mcp_connection" in type_names
        assert "model_cache" in type_names
        assert "database_pool" in type_names
        
        mcp_type = registry.get_state_type("mcp_connection")
        assert mcp_type is not None
        assert mcp_type.default_ttl_seconds == 300
        assert mcp_type.reproduction_cost_ms == 150

    @pytest.mark.unit
    def test_custom_state_type_registration(self):
        """Test registering custom state types."""
        registry = WarmStateTypeRegistry()
        
        custom_type = StateTypeDefinition(
            name="custom_cache",
            default_ttl_seconds=600,
            reproduction_cost_ms=50,
            routing_weight=0.7
        )
        
        registry.register_state_type(custom_type)
        
        retrieved = registry.get_state_type("custom_cache")
        assert retrieved is not None
        assert retrieved.name == "custom_cache"
        assert retrieved.default_ttl_seconds == 600


class TestEphemeralStateRegistry:
    """Test ephemeral state registry with Redis."""

    @pytest.fixture
    def mock_redis(self):
        """Mock Redis client (synchronous)."""
        redis_mock = MagicMock()
        redis_mock.setex = MagicMock(return_value=True)
        redis_mock.get = MagicMock(return_value=None)
        redis_mock.hset = MagicMock(return_value=True)
        redis_mock.hgetall = MagicMock(return_value={})
        redis_mock.sadd = MagicMock(return_value=1)
        redis_mock.smembers = MagicMock(return_value=set())
        redis_mock.delete = MagicMock(return_value=1)
        return redis_mock

    @pytest.fixture
    def state_registry(self, mock_redis):
        """Create state registry with mocked Redis."""
        return EphemeralStateRegistry(mock_redis)

    @pytest.mark.unit
    def test_register_worker_state(self, state_registry, mock_redis):
        """Test registering worker state."""
        
        mock_redis.setex.return_value = True
        
        result = state_registry.register_worker_state(
            worker_id="worker-1",
            worker_pid=12345,
            state_type="mcp_connection",
            metadata={"server": "weather"}
        )
        
        assert result is not None
        assert result.worker_id == "worker-1"
        assert result.state_type == "mcp_connection"
        
        # Verify Redis was called correctly
        mock_redis.setex.assert_called_once()

    @pytest.mark.unit
    def test_get_workers_with_state(self, state_registry, mock_redis):
        """Test finding workers with specific state."""
        from datetime import datetime, timedelta
        import json
        
        worker_state_data = {
            "worker_id": "worker-1",
            "worker_pid": 12345,
            "state_type": "mcp_connection",
            "status": "active",
            "expires_at": (datetime.utcnow() + timedelta(seconds=300)).isoformat(),
            "metadata": {"server": "weather"}
        }
        mock_redis.get.return_value = json.dumps(worker_state_data)
        mock_redis.smembers.return_value = {b"worker-1:12345"}
        
        workers = state_registry.find_workers_with_state("mcp_connection")
        
        assert len(workers) == 1
        assert workers[0].worker_id == "worker-1"
        assert workers[0].state_type == "mcp_connection"


class TestDistributedCommand:
    """Test distributed command system."""

    @pytest.mark.unit
    def test_distributed_command_context(self):
        """Test distributed command context creation."""
        context = DistributedCommandContext(
            principal_id="user-123",
            task_id="task-456", 
            priority=7,
            timeout_seconds=60.0
        )
        
        assert context.principal_id == "user-123"
        assert context.task_id == "task-456"
        assert context.priority == 7
        assert context.timeout_seconds == 60.0

    @pytest.mark.unit
    def test_distributed_command_serialization(self):
        """Test distributed command serialization."""
        DistributedCommandContext(
            principal_id="user-123",
            task_id="task-456"
        )
        
        # Minimal test command (implements abstract methods)
        class TestCommand(DistributedCommand):
            def __init__(self, test_data: str):
                super().__init__("task-456", data=object(), principal_id="user-123")  # data non-None so to_dict() includes command data
                self.test_data = test_data

            def _do_execute(self, *args, **kwargs):
                return None

            def get_command_type(self) -> str:
                return "test_command"

            def _get_command_specific_data(self) -> Dict[str, Any]:
                return {"test_data": self.test_data}

            def _serialize_command_data(self) -> Dict[str, Any]:
                return {"test_data": self.test_data}

            @classmethod
            def _deserialize_command_data(cls, data: Dict[str, Any], context: DistributedCommandContext):
                return cls(test_data=data["test_data"])

        command = TestCommand("test_value")
        
        # Test serialization
        serialized = command.to_dict()
        assert serialized["command_type"] == "test_command"
        assert serialized["principal_id"] == "user-123"
        assert serialized["test_data"] == "test_value"

    @pytest.mark.unit
    def test_get_worker_id_prefers_explicit_instance_field(self) -> None:
        class TestCommand(DistributedCommand):
            def __init__(self) -> None:
                super().__init__("task-wid", data=object(), principal_id="user-123")

            def _do_execute(self, *args, **kwargs):
                return None

            def get_command_type(self) -> str:
                return "test_command"

            def _get_command_specific_data(self) -> Dict[str, Any]:
                return {}

            def _serialize_command_data(self) -> Dict[str, Any]:
                return {}

            @classmethod
            def _deserialize_command_data(cls, data, context):
                return cls()

        cmd = TestCommand()
        cmd._worker_id = "explicit_worker"
        assert cmd._get_worker_id() == "explicit_worker"

    @pytest.mark.unit
    def test_get_worker_id_falls_back_to_invoker_context(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class TestCommand(DistributedCommand):
            def __init__(self) -> None:
                super().__init__("task-wid2", data=object(), principal_id="user-123")

            def _do_execute(self, *args, **kwargs):
                return None

            def get_command_type(self) -> str:
                return "test_command"

            def _get_command_specific_data(self) -> Dict[str, Any]:
                return {}

            def _serialize_command_data(self) -> Dict[str, Any]:
                return {}

            @classmethod
            def _deserialize_command_data(cls, data, context):
                return cls()

        monkeypatch.setattr(
            "motet.core.workers.invoker_context.get_worker_context",
            lambda: {"worker_id": "core_from_invoker_ctx"},
        )
        cmd = TestCommand()
        assert cmd._get_worker_id() == "core_from_invoker_ctx"

    @pytest.mark.unit
    def test_get_worker_id_falls_back_to_worker_utils(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class TestCommand(DistributedCommand):
            def __init__(self) -> None:
                super().__init__("task-wid3", data=object(), principal_id="user-123")

            def _do_execute(self, *args, **kwargs):
                return None

            def get_command_type(self) -> str:
                return "test_command"

            def _get_command_specific_data(self) -> Dict[str, Any]:
                return {}

            def _serialize_command_data(self) -> Dict[str, Any]:
                return {}

            @classmethod
            def _deserialize_command_data(cls, data, context):
                return cls()

        monkeypatch.setattr(
            "motet.core.workers.invoker_context.get_worker_context",
            lambda: None,
        )
        monkeypatch.setenv("MOTET_WORKER_ID", "unit_meta_fallback")
        cmd = TestCommand()
        assert cmd._get_worker_id() == "core_unit_meta_fallback"
