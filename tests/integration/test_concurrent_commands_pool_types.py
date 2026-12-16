"""
Motet - Concurrent commands on live workers and on each pool type

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    Fan-out against the Docker test stack's Taskiq workers, plus the
    concurrency primitives on whichever pool type runs the tests.

    - Live fan-out: a ``core.gather`` of ``core.test_decorator_command``
      children and a ``core.map`` over inputs run through the invoker on
      the ``workers`` profile's ``test-tenant`` workers; every child's own result
      comes back, in order.
    - Live wake: a platform gather whose child belongs to a tenant with a
      provisioned compute domain and no seat. Routing finds no worker for
      that child, so the gather's worker runs the invoker's wake
      (``core.ensure_tenant_seat`` on the platform's wake lane) while the
      sibling runs. The test stack's platform member cannot start a seat
      (Docker seats run in lease mode and are cloned from a reference
      container through the Docker socket, which it does not have), so the
      ensure answers an error and the child alone fails with
      ``tenant_wake_failed`` carrying that error. A wake that brings a
      seat up and routes the child there is checked on a stack with a seat
      backend (dev-ovh).
    - Construction and primitives: GatherCommand / MapCommand build their
      data, and WorkerLock / WorkerEvent / WorkerThread work on the current
      pool type (asyncio, threads or fork, ``MOTET_WORKER_POOL``).

Dependencies:
    - tests/integration/conftest.py: ``ready_workers`` (skips without a
      ready worker; reads the stack's ``MOTET_REDIS_URL``) and
      ``catalog_test_tenants``
    - motet.core.commands.concurrency: GatherCommand, MapCommand
    - tests.fixtures.commands.decorator_echo: the child command
    - motet.core.tenancy.tenant_domains.seed_product_domain: the wake
      test's tenant domain

Usage:
    docker compose -f tests/docker-compose.test.yml --profile workers \\
        up -d --no-deps worker-1 worker-2 deployer-worker
    docker compose -f tests/docker-compose.test.yml run --rm --no-deps test-runner \\
        pytest tests/integration/test_concurrent_commands_pool_types.py -v

Notes:
    - The live tests skip when no worker is ready; the wake test also
      needs the platform member (``deployer-worker``, ``platform_a``).
    - The wake test's tenant is fresh per run (``g87-wake-<hex>``): its
      domain and catalog row stay behind, as a provisioned tenant's would.
"""

import os
import uuid
from typing import Any, Dict, List

import pytest

from tests.fixtures.commands import decorator_echo as echo
from motet.core.commands.command_data_classes import GatherCommandData
from motet.core.commands.concurrency import GatherCommand, MapCommand
from motet.core.commands.distributed import DistributedCommand

WORKER_TENANT = "test-tenant"  # worker-1 / worker-2 serve it


# ============================================================================
# Helpers
# ============================================================================

def get_pool_type_from_env() -> str:
    """Get pool type from environment variable."""
    return os.environ.get('MOTET_WORKER_POOL', 'asyncio')


def echo_child(message: str, *, tenant_id: str = WORKER_TENANT) -> DistributedCommand:
    """One ``core.test_decorator_command`` child that echoes ``message``."""
    return echo.test_decorator_command(
        data=echo.TestDecoratorData(message=message, count=1, test_motet_call=False),
        task_id=f"fan-out-{uuid.uuid4().hex[:8]}",
        conversation_id="fan-out-it",
        tenant_id=tenant_id,
    )


def create_simple_child_commands(count: int) -> List[DistributedCommand]:
    """Echo children for construction tests."""
    return [echo_child(f"test_{i}") for i in range(count)]


@pytest.fixture
def invoker(ready_workers: List[str], catalog_test_tenants: Any) -> Any:
    from motet.core.workers.command_invoker import new_global_invoker

    new_global_invoker.initialize()
    return new_global_invoker


def _envelope(invoker: Any, command: DistributedCommand) -> Dict[str, Any]:
    """The command's own response envelope, as the worker stored it."""
    outcome = invoker.execute_command(command)
    assert outcome["status"] == "completed", outcome
    return outcome["result"]


def _echoed(child: Dict[str, Any]) -> str:
    assert child["status"] == "success", child
    return child["data"]["repeated_message"]


# ============================================================================
# Live fan-out (workers profile)
# ============================================================================

@pytest.mark.integration
class TestLiveFanOut:
    """Gather and map children run on the stack's workers and answer in order."""

    def test_gather_runs_every_child(self, invoker: Any) -> None:
        children = [echo_child(f"gather-{i}") for i in range(3)]
        gather = GatherCommand.create(commands=children, conversation_id="fan-out-it", tenant_id=WORKER_TENANT)
        envelope = _envelope(invoker, gather)
        assert envelope["status"] == "success", envelope
        data = envelope["data"]
        assert (data["total_commands"], data["successful"], data["failed"]) == (3, 3, 0)
        assert [_echoed(child) for child in data["results"]] == ["gather-0", "gather-1", "gather-2"]

    def test_map_runs_one_child_per_input(self, invoker: Any) -> None:
        mapped = MapCommand.create(
            command_type=echo.test_decorator_command.__command_type__,
            command_template={"count": 2, "test_motet_call": False},
            inputs=[{"message": f"map-{i}"} for i in range(4)],
            conversation_id="fan-out-it",
            tenant_id=WORKER_TENANT,
        )
        envelope = _envelope(invoker, mapped)
        assert envelope["status"] == "success", envelope
        data = envelope["data"]
        assert (data["total_inputs"], data["successful"], data["failed"]) == (4, 4, 0)
        assert [_echoed(child) for child in data["results"]] == [f"map-{i} map-{i}" for i in range(4)]


# ============================================================================
# Live wake: a gather child whose tenant has no seat up (G87 path)
# ============================================================================

def _platform_member_ready() -> bool:
    from motet.core.distributed.worker_readiness import WorkerReadinessService
    from motet.core.distributed.tenant_keys import is_platform_tenant_id

    service = WorkerReadinessService()
    for worker_id in service.get_ready_workers():
        info = service.get_worker_info(worker_id)
        if info is not None and is_platform_tenant_id(str(getattr(info, "assigned_tenant_id", "") or "")):
            return True
    return False


@pytest.mark.integration
class TestLiveFanOutWake:
    """A gather child whose tenant's seat is not up wakes it, once, and its sibling is untouched."""

    @pytest.mark.timeout(300)
    def test_gather_child_for_a_tenant_with_no_seat_runs_the_wake(self, invoker: Any) -> None:
        from motet.core.commands.public_errors import DispatchErrorCode
        from motet.core.tenancy.tenant_domains import invalidate_domain_cache, seed_product_domain

        if not _platform_member_ready():
            pytest.skip("No platform member is ready; start deployer-worker (platform_a)")
        tenant = f"g87-wake-{uuid.uuid4().hex[:8]}"
        seed_product_domain(tenant, desired_workers=1)
        invalidate_domain_cache(tenant)

        children = [echo_child("sibling"), echo_child("needs-a-seat", tenant_id=tenant)]
        gather = GatherCommand.create(commands=children, conversation_id="fan-out-wake-it", tenant_id="platform",
                                      timeout_seconds=300)
        envelope = _envelope(invoker, gather)
        assert envelope["status"] == "partial_success", envelope
        sibling, woken = envelope["data"]["results"]
        assert _echoed(sibling) == "sibling"

        # The ensure ran on the platform and answered an error (this stack has no seat to give):
        # only this child fails, with the ensure's own error, not a "still waking".
        assert woken["status"] == "error", woken
        error = woken["error"]
        assert error["type"] == "RoutingError"
        assert error["details"]["dispatch_error_code"] == DispatchErrorCode.TENANT_WAKE_FAILED.value
        assert f"waking tenant {tenant!r} failed: core.ensure_tenant_seat failed: " in error["message"]


# ============================================================================
# Construction
# ============================================================================

class TestGatherCommandPoolTypes:
    """Test GatherCommand on different pool types."""

    def test_gather_command_basic(self):
        """GatherCommand serializes its children."""
        child_commands = create_simple_child_commands(count=3)
        gather_cmd = GatherCommand.create(
            commands=child_commands,
            task_id="test_gather",
            conversation_id="test_conv",
            tenant_id=WORKER_TENANT,
        )
        assert len(gather_cmd.data.commands) == 3
        assert gather_cmd.get_command_type() == "core.gather"

    def test_worker_lock_and_event_no_deadlock(self):
        """WorkerLock and WorkerEvent do not deadlock on the current pool."""
        from motet.core.workers.concurrency_primitives import (
            WorkerEvent,
            WorkerLock,
            get_current_pool_type,
        )

        lock = WorkerLock()
        event = WorkerEvent()
        with lock:
            event.set()
        assert event.is_set()
        print(f"✅ WorkerLock/WorkerEvent work on {get_current_pool_type()} pool")

    def test_gather_command_timeout_behavior(self):
        """GatherCommand respects timeout settings."""
        child_commands = create_simple_child_commands(count=2)
        gather_cmd = GatherCommand.create(
            commands=child_commands,
            task_id="test_gather_timeout",
            conversation_id="test_conv",
            tenant_id=WORKER_TENANT,
        )
        gather_cmd.distributed_context.timeout_seconds = 30
        assert gather_cmd.distributed_context.timeout_seconds == 30


class TestMapCommandPoolTypes:
    """Test MapCommand on different pool types."""

    def test_map_command_basic(self):
        """MapCommand carries its inputs."""
        map_cmd = MapCommand.create(
            command_type="core.tool_execution",
            command_template={"tool_name": "batch_tool", "parameters": {"key": "value"}},
            inputs=[
                {"parameters": {"index": 0, "data": "first"}},
                {"parameters": {"index": 1, "data": "second"}},
                {"parameters": {"index": 2, "data": "third"}},
            ],
            task_id="test_map",
            conversation_id="test_conv",
            tenant_id=WORKER_TENANT,
        )
        assert len(map_cmd.data.inputs) == 3
        assert map_cmd.get_command_type() == "core.map"

    def test_map_command_batch_size(self):
        """MapCommand handles larger batches."""
        map_cmd = MapCommand.create(
            command_type="core.tool_execution",
            command_template={"tool_name": "test_tool", "parameters": {}},
            inputs=[{"parameters": {"index": i}} for i in range(10)],
            task_id="test_map_large",
            conversation_id="test_conv",
            tenant_id=WORKER_TENANT,
        )
        assert len(map_cmd.data.inputs) == 10


class TestConcurrentLoad:
    """Test concurrent command construction under load."""

    def test_multiple_gather_commands(self):
        """Multiple GatherCommands can be created without deadlock."""
        gather_commands = [
            GatherCommand.create(commands=create_simple_child_commands(count=3), task_id=f"test_gather_{i}",
                                 conversation_id="test_conv", tenant_id=WORKER_TENANT)
            for i in range(5)
        ]
        assert len(gather_commands) == 5

    def test_gather_with_many_children(self):
        """GatherCommand handles many child commands."""
        gather_cmd = GatherCommand.create(
            commands=create_simple_child_commands(count=20),
            task_id="test_gather_many",
            conversation_id="test_conv",
            tenant_id=WORKER_TENANT,
        )
        assert len(gather_cmd.data.commands) == 20


# ============================================================================
# Pool Type Specific Tests
# ============================================================================

class TestPoolTypeSpecific:
    """Pool type specific tests."""

    def test_current_pool_type_detected(self):
        """Current pool type is correctly detected."""
        from motet.core.workers.concurrency_primitives import get_current_pool_type

        pool_type = get_current_pool_type()
        assert pool_type in ['asyncio', 'fork', 'threads']
        print(f"✅ Detected pool type: {pool_type}")

    def test_primitives_work_on_current_pool(self):
        """Primitives work correctly on current pool type."""
        from motet.core.workers.concurrency_primitives import (
            WorkerLock,
            WorkerEvent,
            get_current_pool_type
        )

        pool_type = get_current_pool_type()
        lock = WorkerLock()
        with lock:
            assert lock.locked()
        event = WorkerEvent()
        event.set()
        assert event.is_set()
        print(f"✅ Primitives work correctly on {pool_type} pool")

    def test_worker_primitives_match_pool(self):
        """WorkerLock/WorkerEvent work on the detected pool type."""
        from motet.core.workers.concurrency_primitives import (
            WorkerEvent,
            WorkerLock,
            get_current_pool_type,
        )

        pool_type = get_current_pool_type()
        completed: dict[str, str] = {}
        lock = WorkerLock()
        event = WorkerEvent()
        with lock:
            completed["test"] = "completed"
        event.set()
        assert event.is_set()
        assert completed["test"] == "completed"
        print(f"✅ WorkerLock/WorkerEvent work on {pool_type} pool")


# ============================================================================
# Performance Tests
# ============================================================================

class TestPerformance:
    """Performance tests for concurrent commands."""

    def test_gather_command_creation_performance(self):
        """GatherCommand creation is fast."""
        import time

        children = create_simple_child_commands(count=5)
        start = time.time()
        for i in range(100):
            GatherCommand(
                task_id=f"perf_test_{i}",
                data=GatherCommandData(commands=[c.serialize_for_transport() for c in children]),
                conversation_id="test_conv",
                tenant_id=WORKER_TENANT,
            )
        elapsed = time.time() - start
        # Should create 100 GatherCommands in under 1 second
        assert elapsed < 1.0
        print(f"✅ Created 100 GatherCommands in {elapsed:.3f}s on {get_pool_type_from_env()} pool")

    def test_worker_lock_contention(self):
        """WorkerLock handles contention without deadlock."""
        from motet.core.workers.concurrency_primitives import WorkerLock, WorkerThread

        completed: dict[str, str] = {}
        lock = WorkerLock()

        def simulate_completion(cmd_id: str) -> None:
            with lock:
                completed[cmd_id] = "completed"

        threads = []
        for i in range(10):
            thread = WorkerThread(target=simulate_completion, args=(f"cmd{i}",))
            thread.start()
            threads.append(thread)

        for thread in threads:
            thread.join(timeout=2.0)

        assert len(completed) == 10
        print("✅ WorkerLock handled 10 concurrent updates without deadlock")
