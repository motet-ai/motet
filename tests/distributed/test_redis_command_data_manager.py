"""
Motet - Redis Command Data Manager Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    Unit tests for RedisCommandDataManager, which stores command payloads
    and results in Redis outside the task message: key layout, TTLs derived
    from the command timeout, MsgPack serialization, and error handling.

Dependencies:
    - pytest: test framework
    - msgpack: payload encoding the manager writes
    - unittest.mock: the Redis client stand-in

Usage:
    pytest tests/distributed/test_redis_command_data_manager.py -q

Notes:
    - Every test uses a MagicMock Redis client; no Redis is needed.
"""

import pytest
import msgpack
from unittest.mock import MagicMock
from datetime import datetime

from motet.core.distributed.redis_command_data_manager import RedisCommandDataManager


class TestRedisCommandDataManager:
    """Test cases for RedisCommandDataManager."""
    
    @pytest.fixture
    def mock_redis(self):
        """Create a mock Redis client (synchronous)."""
        redis_mock = MagicMock()
        redis_mock.setex = MagicMock(return_value=True)
        redis_mock.get = MagicMock(return_value=None)
        redis_mock.exists = MagicMock(return_value=False)
        redis_mock.ttl = MagicMock(return_value=-1)
        redis_mock.delete = MagicMock(return_value=1)
        redis_mock.scan_iter = MagicMock(return_value=iter([]))
        return redis_mock
    
    @pytest.fixture
    def manager(self, mock_redis):
        """Create a RedisCommandDataManager instance with mock Redis (encryption off for unit tests)."""
        return RedisCommandDataManager(redis_client=mock_redis, ttl_seconds=3600, enable_encryption=False)
    
    def test_calculate_redis_ttl_with_timeout(self, manager):
        """Test TTL calculation with command timeout."""
        # Test with command timeout (120s * 2 = 240s, but minimum is 300s)
        ttl = manager.calculate_redis_ttl(120)  # 2 minutes
        assert ttl == 300  # Minimum 5 minutes (240 < 300)
        
        # Test with short timeout (should use minimum)
        ttl = manager.calculate_redis_ttl(60)  # 1 minute
        assert ttl == 300  # Minimum 5 minutes (120 < 300)
        
        # Test with longer timeout (should use 2x timeout)
        ttl = manager.calculate_redis_ttl(200)  # 200 seconds
        assert ttl == 400  # 2x timeout = 400 seconds (400 > 300)
        
        # Test with no timeout (should use default)
        ttl = manager.calculate_redis_ttl(None)
        assert ttl == 3600  # Default TTL
    
    def test_calculate_redis_ttl_edge_cases(self, manager):
        """Test TTL calculation edge cases."""
        # Test with zero timeout (0 * 2 = 0, but minimum is 300)
        ttl = manager.calculate_redis_ttl(0)
        assert ttl == 300  # Minimum 5 minutes
        
        # Test with very long timeout
        ttl = manager.calculate_redis_ttl(3600)  # 1 hour
        assert ttl == 7200  # 2x timeout = 2 hours
    
    def test_resolve_cmd_meta_key_finds_tenant_prefixed_hash(self, manager, mock_redis):
        """Completion updates must find {tenant}:cmd:meta:{id} without tenant_id."""
        prefixed = "motet-global:cmd:meta:cmd-1"
        payload = {"status": "executing", "tenant_id": "motet-global"}

        def hgetall(key):
            return payload if key == prefixed else {}

        mock_redis.hgetall.side_effect = hgetall
        mock_redis.smembers.return_value = {b"motet-global"}  # the tenant index: each tenant's key in turn

        class _Pipe:
            """Each tenant's key read in one round trip."""

            def __init__(self) -> None:
                self.keys = []

            def hgetall(self, key):
                self.keys.append(key)

            def execute(self, raise_on_error=True):
                return [hgetall(k) for k in self.keys]

        mock_redis.pipeline.side_effect = lambda transaction=True: _Pipe()

        key, existing = manager._resolve_cmd_meta_key("cmd-1")
        assert key == prefixed
        assert existing == payload

    def test_resolve_cmd_meta_key_uses_tenant_hint_without_scan(self, manager, mock_redis):
        prefixed = "acme:cmd:meta:cmd-2"
        payload = {"status": "executing", "tenant_id": "acme"}

        def hgetall(key):
            return payload if key == prefixed else {}

        mock_redis.hgetall.side_effect = hgetall
        mock_redis.scan_iter.return_value = iter([])

        key, existing = manager._resolve_cmd_meta_key("cmd-2", tenant_id="acme")
        assert key == prefixed
        assert existing == payload
        mock_redis.scan_iter.assert_not_called()
    
    def test_store_command_data_success(self, manager):
        """Test successful command data storage."""
        command_id = "test-command-123"
        data = {"test": "data", "nested": {"key": "value"}}
        command_type = "reasoning"
        
        result_key = manager.store_command_data(
            command_id, data, command_timeout_seconds=120, command_type=command_type
        )
        
        # Verify key format
        assert result_key == f"platform:cmd:data:{command_id}"  # no tenant: the platform tenant's
        
        # Verify Redis setex was called
        manager.redis.setex.assert_called_once()
        call_args = manager.redis.setex.call_args
        
        # Verify key
        assert call_args[0][0] == result_key
        
        # Verify TTL (2x timeout = 240 seconds, but minimum is 300)
        assert call_args[0][1] == 300
        
        # Verify serialized data
        serialized_data = call_args[0][2]
        deserialized = msgpack.unpackb(serialized_data, raw=False)
        
        assert deserialized["data"] == data
        assert deserialized["metadata"]["command_type"] == command_type
        assert deserialized["metadata"]["command_id"] == command_id
        assert deserialized["metadata"]["ttl_seconds"] == 300
    
    def test_store_command_data_redis_error(self, manager):
        """Test command data storage with Redis error."""
        command_id = "test-command-123"
        data = {"test": "data"}
        
        # Mock Redis error
        manager.redis.setex = MagicMock(side_effect=Exception("Redis connection failed"))
        
        with pytest.raises(RuntimeError, match="Failed to store command data"):
            manager.store_command_data(command_id, data)
    
    def test_retrieve_command_data_success(self, manager):
        """Test successful command data retrieval."""
        key = "cmd:data:test-command-123"
        original_data = {"test": "data", "nested": {"key": "value"}}
        
        # Mock storage data
        storage_data = {
            "data": original_data,
            "metadata": {
                "command_type": "reasoning",
                "stored_at": datetime.utcnow().isoformat(),
                "command_id": "test-command-123"
            }
        }
        serialized_data = msgpack.packb(storage_data, use_bin_type=True)
        
        # Mock Redis get
        manager.redis.get = MagicMock(return_value=serialized_data)
        
        result = manager.retrieve_command_data(key, tenant_id=None, project_id=None)
        
        # Verify data retrieval
        assert result == original_data
        
        # Verify Redis get was called
        manager.redis.get.assert_called_once_with(f"platform:{key}")  # no tenant: the platform tenant's
    
    def test_retrieve_command_data_not_found(self, manager):
        """Test command data retrieval when data not found."""
        key = "cmd:data:nonexistent"
        
        # Mock Redis get returning None
        manager.redis.get = MagicMock(return_value=None)
        
        with pytest.raises(ValueError, match="Command data not found or expired"):
            manager.retrieve_command_data(key, tenant_id=None, project_id=None)
    
    def test_retrieve_command_data_redis_error(self, manager):
        """A Redis error is an outage: it propagates as itself, never as "not found"."""
        key = "cmd:data:test-command-123"
        
        # Mock Redis error
        manager.redis.get = MagicMock(side_effect=ConnectionError("Redis connection failed"))
        
        with pytest.raises(ConnectionError, match="Redis connection failed"):
            manager.retrieve_command_data(key, tenant_id=None, project_id=None)
    
    def test_store_command_result_success(self, manager):
        """Test successful command result storage."""
        command_id = "test-command-123"
        result = {"status": "success", "data": "result data"}
        
        result_key = manager.store_command_result(
            command_id, result, command_timeout_seconds=120
        )
        
        # Verify key format
        assert result_key == f"platform:cmd:result:{command_id}"
        
        # Verify Redis setex was called
        manager.redis.setex.assert_called_once()
        call_args = manager.redis.setex.call_args
        
        # Verify key and TTL
        assert call_args[0][0] == result_key
        assert call_args[0][1] == 300  # 2x timeout (240) but minimum is 300
        
        # Verify serialized data
        serialized_data = call_args[0][2]
        deserialized = msgpack.unpackb(serialized_data, raw=False)
        
        assert deserialized["result"] == result
        assert deserialized["metadata"]["command_id"] == command_id
        assert deserialized["metadata"]["result_type"] == "dict"

    def test_store_command_wait_outcome_uses_outcome_key(self, manager):
        command_id = "test-command-wait"
        envelope = {
            "status": "completed",
            "command_id": command_id,
            "command_type": "core.tool_execution",
            "result": {"ok": True},
        }

        result_key = manager.store_command_wait_outcome(
            command_id, envelope, tenant_id="acme", project_id="default"
        )

        assert result_key == f"acme:cmd:outcome:{command_id}"
        manager.redis.setex.assert_called_once()
        assert manager.redis.setex.call_args[0][0] == result_key

    def _pack_stored_payload(self, payload, command_id: str) -> bytes:
        return msgpack.packb(
            {
                "result": payload,
                "metadata": {
                    "command_id": command_id,
                    "result_type": "dict",
                    "stored_at": datetime.utcnow().isoformat(),
                },
            },
            use_bin_type=True,
        )

    def test_retrieve_command_wait_outcome_inline_result_unchanged(self, manager):
        command_id = "cmd-inline"
        envelope = {
            "status": "completed",
            "command_id": command_id,
            "result": {"status": "success", "data": {"v": 1}, "metadata": {}},
        }
        manager.redis.get = MagicMock(
            return_value=self._pack_stored_payload(envelope, command_id)
        )

        loaded = manager.retrieve_command_wait_outcome(command_id, tenant_id=None, project_id=None)

        assert loaded == envelope
        manager.redis.get.assert_called_once()

    def test_retrieve_command_result_success(self, manager):
        """Test successful command result retrieval."""
        key = "cmd:result:test-command-123"
        original_result = {"status": "success", "data": "result data"}
        
        # Mock storage data
        storage_data = {
            "result": original_result,
            "metadata": {
                "command_id": "test-command-123",
                "stored_at": datetime.utcnow().isoformat(),
                "result_type": "dict"
            }
        }
        serialized_data = msgpack.packb(storage_data, use_bin_type=True)
        
        # Mock Redis get
        manager.redis.get = MagicMock(return_value=serialized_data)
        
        result = manager.retrieve_command_result(key, tenant_id=None, project_id=None)
        
        # Verify result retrieval
        assert result == original_result
        
        # Verify Redis get was called
        manager.redis.get.assert_called_once_with(f"platform:{key}")  # no tenant: the platform tenant's
    
    def test_retrieve_command_result_not_found(self, manager):
        """Test command result retrieval when result not found."""
        key = "cmd:result:nonexistent"
        
        # Mock Redis get returning None
        manager.redis.get = MagicMock(return_value=None)
        
        with pytest.raises(ValueError, match="Command result not found or expired"):
            manager.retrieve_command_result(key, tenant_id=None, project_id=None)
    

class TestRedisCommandDataManagerIntegration:
    """Integration tests for RedisCommandDataManager."""
    
    def test_full_command_lifecycle(self):
        """Test complete command data lifecycle."""
        mock_redis = MagicMock()
        manager = RedisCommandDataManager(redis_client=mock_redis, enable_encryption=False)
        
        command_id = "test-command-123"
        command_data = {
            "messages": [{"role": "user", "content": "Test message"}],
            "context": {"mode": "auto"},
            "conversation_history": [{"role": "assistant", "content": "Previous response"}]
        }
        command_result = {"status": "success", "response": "Test response"}
        
        # Store command data
        data_key = manager.store_command_data(
            command_id, command_data, command_timeout_seconds=120, command_type="agent_turn"
        )
        assert data_key == f"platform:cmd:data:{command_id}"
        
        # Store command result
        result_key = manager.store_command_result(
            command_id, command_result, command_timeout_seconds=120
        )
        assert result_key == f"platform:cmd:result:{command_id}"
        
        # Mock retrieval
        storage_data = {
            "data": command_data,
            "metadata": {"command_type": "reasoning", "stored_at": datetime.utcnow().isoformat()}
        }
        result_storage_data = {
            "result": command_result,
            "metadata": {"command_id": command_id, "stored_at": datetime.utcnow().isoformat()}
        }
        
        mock_redis.get.side_effect = [
            msgpack.packb(storage_data, use_bin_type=True),
            msgpack.packb(result_storage_data, use_bin_type=True)
        ]
        
        # Retrieve command data
        retrieved_data = manager.retrieve_command_data(data_key, tenant_id=None, project_id=None)
        assert retrieved_data == command_data
        
        # Retrieve command result
        retrieved_result = manager.retrieve_command_result(result_key, tenant_id=None, project_id=None)
        assert retrieved_result == command_result
    
    def test_large_data_handling(self):
        """Test handling of large command data."""
        mock_redis = MagicMock()
        manager = RedisCommandDataManager(redis_client=mock_redis, enable_encryption=False)
        
        # Create large data
        large_data = {
            "messages": [{"role": "user", "content": "x" * 10000}] * 100,  # Large message array
            "conversation_history": [{"role": "assistant", "content": "y" * 5000}] * 50,
            "metadata": {"large_field": "z" * 20000}
        }
        
        command_id = "large-command-123"
        
        # Store large data
        manager.store_command_data(
            command_id, large_data, command_timeout_seconds=300, command_type="model_inference"
        )
        
        # Verify storage was called
        mock_redis.setex.assert_called_once()
        call_args = mock_redis.setex.call_args
        
        # Verify TTL (2x timeout = 600 seconds)
        assert call_args[0][1] == 600
        
        # Verify data was serialized with MsgPack
        serialized_data = call_args[0][2]
        deserialized = msgpack.unpackb(serialized_data, raw=False)
        assert deserialized["data"] == large_data
        assert deserialized["metadata"]["command_type"] == "model_inference"


class TestRedisCommandDataManagerPerformance:
    """Performance tests for RedisCommandDataManager."""
    
    def test_serialization_performance(self):
        """Test serialization performance with different data sizes."""
        import time
        mock_redis = MagicMock()
        manager = RedisCommandDataManager(redis_client=mock_redis, enable_encryption=False)
        
        # Test data of different sizes
        test_cases = [
            ("small", {"test": "data"}),
            ("medium", {"messages": [{"content": "x" * 1000}] * 10}),
            ("large", {"messages": [{"content": "x" * 1000}] * 100}),
        ]
        
        for size_name, data in test_cases:
            start_time = time.time()
            
            manager.store_command_data(
                f"test-{size_name}", data, command_type="agent_turn"
            )
            
            end_time = time.time()
            serialization_time = (end_time - start_time) * 1000  # Convert to milliseconds
            
            # Verify reasonable performance (should be much faster than current 50-200ms)
            assert serialization_time < 50, f"{size_name} data took {serialization_time}ms, expected < 50ms"
    
    def test_msgpack_vs_json_efficiency(self):
        """Test MsgPack vs JSON serialization efficiency."""
        import json
        mock_redis = MagicMock()
        manager = RedisCommandDataManager(redis_client=mock_redis, enable_encryption=False)
        
        # Test data
        data = {
            "messages": [{"role": "user", "content": "Test message"}] * 50,
            "conversation_history": [{"role": "assistant", "content": "Response"}] * 20,
            "metadata": {"key": "value", "nested": {"deep": "data"}}
        }
        
        # Serialize with MsgPack (current implementation)
        manager.store_command_data("test-msgpack", data)
        
        # Get MsgPack serialized data
        call_args = mock_redis.setex.call_args
        msgpack_data = call_args[0][2]
        msgpack_size = len(msgpack_data)
        
        # Compare with JSON
        json_data = json.dumps(data).encode('utf-8')
        json_size = len(json_data)
        
        # MsgPack should be smaller than JSON
        assert msgpack_size < json_size, f"MsgPack size: {msgpack_size}, JSON size: {json_size}"
        
        # Calculate efficiency improvement
        efficiency_improvement = (json_size - msgpack_size) / json_size * 100
        assert efficiency_improvement > 10, f"MsgPack should be at least 10% smaller, got {efficiency_improvement:.1f}%"
