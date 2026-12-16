"""
Motet - Worker router tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    WorkerRouter, the routing engine: every strategy and filter, and which
    worker a command's tool name or component sends it to (a device tool
    such as ``core.device_file_read`` included). A command with no tenant
    goes to a platform worker, a tenant's command to a worker assigned to
    that tenant.

Dependencies:
    - motet.core.workers.routing.worker_router: WorkerRouter, RoutingDecision

Usage:
    pytest tests/routing/test_worker_router.py -q
"""

import pytest
from unittest.mock import Mock, patch
from typing import Dict, Any
from types import SimpleNamespace

from motet.core.workers.routing.worker_router import WorkerRouter, RoutingDecision
from motet.core.distributed.worker_readiness import WorkerState, WorkerInfo
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry


@pytest.fixture(autouse=True)
def seat_store(monkeypatch):
    """The platform's records the router trusts: an in-memory seat registry (no seats)."""
    reg = SeatRegistry(MemorySeatStore())
    monkeypatch.setattr("motet.core.distributed.seats.registry.get_seat_registry", lambda: reg)
    return reg.store


class MockReadinessService:
    """Mock readiness service for testing: three platform workers, which take work with no tenant."""
    
    def __init__(self):
        self.workers = {
            'worker-1': WorkerInfo(
                worker_id='worker-1',
                state=WorkerState.READY,
                serves=['core', 'mcp'], implements=['core', 'mcp', 'runtime'],
                active_commands=1,
                max_concurrency=5,
                tool_count=10,
                mcp_tool_count=5,
                warmup_completed=True,
                last_heartbeat=1234567890,
                startup_time=1234567800,
                assigned_tenant_id='platform'
            ),
            'worker-2': WorkerInfo(
                worker_id='worker-2',
                state=WorkerState.READY,
                serves=['core', 'mcp'], implements=['core', 'mcp', 'runtime'],
                active_commands=3,
                max_concurrency=5,
                tool_count=8,
                mcp_tool_count=3,
                warmup_completed=True,
                last_heartbeat=1234567890,
                startup_time=1234567800,
                assigned_tenant_id='platform'
            ),
            'worker-3': WorkerInfo(
                worker_id='worker-3',
                state=WorkerState.BUSY,
                serves=['core', 'mcp'], implements=['core', 'mcp', 'runtime'],
                active_commands=5,
                max_concurrency=5,
                tool_count=15,
                mcp_tool_count=8,
                warmup_completed=True,
                last_heartbeat=1234567890,
                startup_time=1234567800,
                assigned_tenant_id='platform'
            )
        }
    
    def get_all_workers(self) -> Dict[str, WorkerInfo]:
        return self.workers.copy()
    
    def get_worker_info(self, worker_id: str) -> WorkerInfo:
        return self.workers.get(worker_id)
    
    def get_readiness_stats(self) -> Dict[str, Any]:
        return {
            'total_workers': len(self.workers),
            'ready_workers': sum(1 for w in self.workers.values() if w.state == WorkerState.READY),
            'workers': {wid: {'state': w.state.value} for wid, w in self.workers.items()}
        }


@pytest.fixture
def mock_readiness_service():
    return MockReadinessService()


@pytest.fixture
def worker_router(mock_readiness_service):
    return WorkerRouter(
        readiness_service=mock_readiness_service,
        default_strategy="least_loaded",
    )


@pytest.fixture
def sample_command():
    """Create a mock command for testing (real types for RoutingContext.from_command)."""
    command = Mock()
    command.get_command_type.return_value = "core.model_inference"
    command.tenant_id = None
    command.session_id = None
    command.preferred_region = None
    command.max_cost = None
    command.require_specific_worker = False
    command.target_worker_id = None
    command.distributed_context = Mock()
    command.distributed_context.priority = 5
    command.distributed_context.tenant_id = None
    command.distributed_context.principal_id = None
    command.distributed_context.timeout_seconds = 60
    command.distributed_context.target_worker_id = None
    command.distributed_context.preferred_worker_ids = []
    command.distributed_context.worker_affinity = None
    command.distributed_context.avoid_worker_ids = []
    command.distributed_context.preferred_pool_type = None
    return command


class TestWorkerRouter:
    """Test the WorkerRouter core functionality (route_command and helpers are sync)."""

    def test_basic_routing(self, worker_router, sample_command):
        """Test basic command routing"""
        result = worker_router.route_command(sample_command)

        assert isinstance(result, RoutingDecision)
        assert result.selected_worker is not None
        assert result.strategy_used == "least_loaded"
        assert result.available_workers == 3
        assert result.filtered_workers == 2  # Only READY workers
        assert result.error is None

    def test_specific_worker_routing(self, worker_router, sample_command):
        """Test routing to a specific worker"""
        result = worker_router.route_command(
            sample_command,
            target_worker_id="worker-1"
        )

        assert result.selected_worker is not None
        assert result.selected_worker['worker_id'] == "worker-1"
        assert result.strategy_used == "specific_worker"

    def test_strategy_override(self, worker_router, sample_command):
        """Test strategy override functionality"""
        result = worker_router.route_command(
            sample_command,
            strategy_override="fastest_response"
        )

        assert result.strategy_used == "fastest_response"
        assert result.selected_worker is not None

    def test_tenant_routing(self, worker_router, sample_command):
        """Test tenant-based routing"""
        sample_command.tenant_id = "test-tenant"
        sample_command.distributed_context.tenant_id = "test-tenant"
        # A tenant's command goes only to a worker assigned to that tenant.
        for worker in worker_router.readiness_service.workers.values():
            worker.assigned_tenant_id = "test-tenant"

        result = worker_router.route_command(sample_command)

        # A tenant's work is spread over its seats
        assert result.strategy_used == "seat_spread"
        assert result.selected_worker is not None

    def test_component_filtering(self, worker_router, sample_command):
        """Only a worker that serves the command's component is a candidate"""
        sample_command.get_command_type.return_value = "core.derive_video_visuals"  # core.media
        worker_router.readiness_service.workers["worker-3"].serves.append("core.media")

        result = worker_router.route_command(sample_command)

        # Should filter to only worker-3, but it's BUSY, so should fail
        assert result.selected_worker is None
        assert "No workers passed filtering" in result.error

    @staticmethod
    def _device_broker() -> WorkerInfo:
        return WorkerInfo(
            worker_id="broker_device_broker_acme",
            state=WorkerState.READY,
            serves=['core.device'], implements=['core', 'core.device', 'mcp', 'runtime'],
            active_commands=0,
            max_concurrency=5,
            tool_count=5,
            mcp_tool_count=0,
            warmup_completed=True,
            last_heartbeat=1234567890,
            startup_time=1234567800,
            assigned_tenant_id="acme",
        )

    def test_a_device_tool_routes_only_to_a_device_broker(self, worker_router, sample_command):
        """A ``core.device`` tool goes to the tenant's device broker seat, which serves it."""
        sample_command.get_command_type.return_value = "core.tool_execution"
        sample_command.data = SimpleNamespace(tool_name="core.device_clipboard_write")
        sample_command.distributed_context.tenant_id = "acme"
        sample_command.distributed_context.principal_id = "user_1"
        worker_router.readiness_service.workers["broker_device_broker_acme"] = self._device_broker()

        result = worker_router.route_command(sample_command)

        assert result.selected_worker is not None
        assert result.selected_worker["worker_id"] == "broker_device_broker_acme"

    def test_a_device_tool_fails_without_a_device_broker(self, worker_router, sample_command):
        """No worker serves ``core.device``: the cloud workers never take it."""
        sample_command.get_command_type.return_value = "core.tool_execution"
        sample_command.data = SimpleNamespace(tool_name="core.device_clipboard_write")
        sample_command.distributed_context.tenant_id = None
        sample_command.distributed_context.principal_id = None

        result = worker_router.route_command(sample_command)

        assert result.selected_worker is None
        assert result.error is not None
        assert "No workers passed filtering" in result.error

    def test_a_device_broker_never_takes_core_work(self, worker_router, sample_command):
        """A device broker seat serves ``core.device`` only, so a core command goes to another worker."""
        sample_command.distributed_context.tenant_id = "acme"
        sample_command.distributed_context.principal_id = "user_1"
        worker_router.readiness_service.workers = {"broker_device_broker_acme": self._device_broker()}

        result = worker_router.route_command(sample_command)

        assert result.selected_worker is None
        assert "No workers passed filtering" in result.error

    def test_no_workers_available(self, worker_router, sample_command):
        """Test behavior when no workers are available"""
        # Mock empty worker list
        worker_router.readiness_service.workers = {}

        result = worker_router.route_command(sample_command)

        assert result.selected_worker is None
        assert result.error == "No workers available"
        assert result.available_workers == 0

    def test_get_available_workers(self, worker_router):
        """Test getting available workers"""
        workers = worker_router.get_available_workers()

        assert len(workers) == 2  # Only READY workers
        worker_ids = [w['worker_id'] for w in workers]
        assert 'worker-1' in worker_ids
        assert 'worker-2' in worker_ids
        assert 'worker-3' not in worker_ids  # BUSY worker filtered out

    def test_get_routing_stats(self, worker_router):
        """Test routing statistics"""
        sample_command = Mock()
        sample_command.get_command_type.return_value = "TestCommand"
        sample_command.tenant_id = None
        sample_command.session_id = None
        sample_command.preferred_region = None
        sample_command.max_cost = None
        sample_command.require_specific_worker = False
        sample_command.target_worker_id = None
        sample_command.distributed_context = Mock()
        sample_command.distributed_context.priority = 5
        sample_command.distributed_context.tenant_id = None
        sample_command.distributed_context.principal_id = None
        sample_command.distributed_context.timeout_seconds = 60
        sample_command.distributed_context.target_worker_id = None
        sample_command.distributed_context.preferred_worker_ids = []
        sample_command.distributed_context.worker_affinity = None
        sample_command.distributed_context.avoid_worker_ids = []
        sample_command.distributed_context.preferred_pool_type = None

        worker_router.route_command(sample_command)

        stats = worker_router.get_routing_stats()

        assert 'total_requests' in stats
        assert 'successful_routes' in stats
        assert 'strategy_usage' in stats
        assert 'readiness_stats' in stats

    def test_tenant_routing_info(self, worker_router):
        """Test tenant-specific routing information"""
        tenant_info = worker_router.get_tenant_routing_info("test-tenant")

        assert 'tenant_id' in tenant_info
        assert 'available_workers' in tenant_info
        assert 'worker_details' in tenant_info
        assert tenant_info['tenant_id'] == "test-tenant"


class TestRoutingStrategies:
    """Test various routing strategies (sync)."""

    def test_least_loaded_strategy(self, worker_router, sample_command):
        """Test least loaded strategy selects worker with lowest load"""
        result = worker_router.route_command(
            sample_command,
            strategy_override="least_loaded"
        )

        assert result.selected_worker is not None
        # worker-1 has load 0.2 (1/5), worker-2 has load 0.6 (3/5)
        assert result.selected_worker['worker_id'] == "worker-1"

class TestRoutingFilters:
    """Test routing filters (sync)."""

    def test_readiness_filter(self, worker_router, sample_command):
        """Test that readiness filter excludes BUSY workers"""
        result = worker_router.route_command(sample_command)

        assert result.filtered_workers == 2
        assert result.selected_worker['worker_id'] in ["worker-1", "worker-2"]

    def test_component_filter(self, worker_router, sample_command):
        """Test the component filter: only worker-2 serves core.media"""
        sample_command.get_command_type.return_value = "core.derive_video_visuals"
        worker_router.readiness_service.workers["worker-2"].serves.append("core.media")

        result = worker_router.route_command(sample_command)

        assert result.selected_worker is not None
        assert result.selected_worker['worker_id'] == "worker-2"


class TestErrorHandling:
    """Test error handling scenarios (sync)."""

    def test_invalid_strategy(self, worker_router, sample_command):
        """Test handling of invalid strategy"""
        result = worker_router.route_command(
            sample_command,
            strategy_override="nonexistent_strategy"
        )

        assert result.selected_worker is not None
        assert result.strategy_used == "least_loaded"

    def test_routing_exception(self, worker_router, sample_command):
        """A roster that cannot be read raises: it is an outage, never "no worker"."""
        with patch.object(worker_router, '_get_all_workers', side_effect=Exception("Test error")):
            with pytest.raises(Exception, match="Test error"):
                worker_router.route_command(sample_command)


class TestPerformance:
    """Test performance aspects of routing (sync)."""

    def test_routing_performance(self, worker_router, sample_command):
        """Test that routing decisions are made quickly"""
        import time

        start_time = time.time()
        result = worker_router.route_command(sample_command)
        end_time = time.time()

        assert (end_time - start_time) < 0.1
        assert result.decision_time_ms < 100
        assert result.selected_worker is not None

    def test_concurrent_routing(self, worker_router):
        """Test multiple routing requests (sync loop)."""
        commands = []
        for i in range(10):
            cmd = Mock()
            cmd.get_command_type.return_value = f"TestCommand{i}"
            cmd.tenant_id = f"tenant-{i % 3}"
            cmd.session_id = None
            cmd.preferred_region = None
            cmd.max_cost = None
            cmd.require_specific_worker = False
            cmd.target_worker_id = None
            cmd.distributed_context = Mock()
            cmd.distributed_context.priority = 5
            cmd.distributed_context.tenant_id = cmd.tenant_id
            cmd.distributed_context.principal_id = None
            cmd.distributed_context.timeout_seconds = 60
            cmd.distributed_context.target_worker_id = None
            cmd.distributed_context.preferred_worker_ids = []
            cmd.distributed_context.worker_affinity = None
            cmd.distributed_context.avoid_worker_ids = []
            cmd.distributed_context.preferred_pool_type = None
            commands.append(cmd)

        # Each tenant's commands go to that tenant's own worker.
        for n, worker in enumerate(worker_router.readiness_service.workers.values()):
            worker.assigned_tenant_id = f"tenant-{n}"
            worker.state = WorkerState.READY
            worker.active_commands = 0

        results = [worker_router.route_command(cmd) for cmd in commands]

        assert len(results) == 10
        for res in results:
            assert res.selected_worker is not None
            assert res.error is None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


def test_an_unregistered_default_strategy_is_refused_at_construction(mock_readiness_service) -> None:
    """A default the registry does not hold fails the router's construction, not each fallback route."""
    with pytest.raises(ValueError, match="hybrid"):
        WorkerRouter(readiness_service=mock_readiness_service, default_strategy="hybrid")


def test_the_worker_context_router_routes_a_tenantless_child_on_least_loaded(
    mock_readiness_service, sample_command, monkeypatch
) -> None:
    """The router gather / dispatch / map children use defaults to ``least_loaded``; no env var picks it."""
    from motet.core.workers import tasks

    monkeypatch.setenv("MOTET_ROUTING_STRATEGY", "hybrid")
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service", lambda: mock_readiness_service
    )
    router = tasks._worker_router("worker-1")

    decision = router.route_command(sample_command)
    assert router.default_strategy == "least_loaded"
    assert decision.error is None and decision.strategy_used == "least_loaded"
    assert decision.selected_worker["worker_id"] == "worker-1"
