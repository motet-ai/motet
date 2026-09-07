"""
Motet - Process Health Monitor Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-02

Description:
    Unit tests for worker process discovery. Asyncio workers are one
    process; fork discovery returns children or the current pid.

Dependencies:
    - pytest: test runner
    - motet.core.workers.process_health_monitor: unit under test

Usage:
    pytest tests/unit/workers/test_process_health_monitor.py

Notes:
    - No Redis or Docker required
"""

from __future__ import annotations

import os

from motet.core.workers.process_health_monitor import (
    ProcessHealthMetrics,
    ProcessHealthMonitor,
    ProcessHealthStatus,
)


def test_asyncio_pool_discovers_this_process() -> None:
    monitor = ProcessHealthMonitor(worker_id="cloud_worker1", pool_type="asyncio")
    assert monitor.discover_worker_processes() == [os.getpid()]


def test_fork_pool_falls_back_to_this_process_when_no_children() -> None:
    monitor = ProcessHealthMonitor(worker_id="cloud_worker1", pool_type="fork")
    pids = monitor.discover_worker_processes()
    assert os.getpid() in pids


def _one_healthy_process() -> ProcessHealthMetrics:
    return ProcessHealthMetrics(
        pid=os.getpid(),
        cpu_percent=1.0,
        memory_mb=64.0,
        memory_percent=1.0,
        num_threads=1,
        status="running",
        create_time=0.0,
        last_check=0.0,
        health_status=ProcessHealthStatus.HEALTHY,
    )


def test_asyncio_utilization_uses_slot_ceiling() -> None:
    monitor = ProcessHealthMonitor(
        worker_id="cloud_worker1",
        pool_type="asyncio",
        worker_concurrency=1000,
    )
    summary = monitor.calculate_worker_utilization([_one_healthy_process()])
    assert summary.total_processes == 1000


def test_fork_utilization_uses_process_count() -> None:
    monitor = ProcessHealthMonitor(
        worker_id="cloud_worker1",
        pool_type="fork",
        worker_concurrency=1000,
    )
    summary = monitor.calculate_worker_utilization([_one_healthy_process()])
    assert summary.total_processes == 1
