"""
Motet - Process Health Monitor Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    Unit tests for worker process discovery, utilization and unhealthy
    process reporting. Asyncio workers are one process; fork discovery
    returns children or the current pid. A stuck or critical process is
    logged and never terminated, including when the check runs on a
    thread without an event loop, as the parent coordinator's health
    thread does.

Dependencies:
    - pytest: test runner
    - motet.core.distributed.seats.lifecycle: patched to fail if called
    - motet.core.workers.process_health_monitor: unit under test

Usage:
    pytest tests/unit/workers/test_process_health_monitor.py

Notes:
    - No Redis or Docker required
"""

from __future__ import annotations

import os

import pytest

from motet.core.workers.process_health_monitor import (
    ProcessHealthMetrics,
    ProcessHealthMonitor,
    ProcessHealthStatus,
)


def test_asyncio_pool_discovers_this_process() -> None:
    monitor = ProcessHealthMonitor(worker_id="core_worker1", pool_type="asyncio")
    assert monitor.discover_worker_processes() == [os.getpid()]


def test_fork_pool_falls_back_to_this_process_when_no_children(monkeypatch) -> None:
    import psutil

    # Earlier tests in a run can leave children of this process alive.
    monkeypatch.setattr(psutil.Process, "children", lambda self, recursive=False: [])
    monitor = ProcessHealthMonitor(worker_id="core_worker1", pool_type="fork")
    pids = monitor.discover_worker_processes()
    assert pids == [os.getpid()]


def test_fork_pool_reports_its_running_children(monkeypatch) -> None:
    import psutil
    from types import SimpleNamespace

    children = [SimpleNamespace(pid=4242, is_running=lambda: True), SimpleNamespace(pid=4243, is_running=lambda: False)]
    monkeypatch.setattr(psutil.Process, "children", lambda self, recursive=False: children)
    monitor = ProcessHealthMonitor(worker_id="core_worker1", pool_type="fork")
    assert monitor.discover_worker_processes() == [4242]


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
        worker_id="core_worker1",
        pool_type="asyncio",
        worker_concurrency=1000,
    )
    summary = monitor.calculate_worker_utilization([_one_healthy_process()])
    assert summary.total_processes == 1000


def test_fork_utilization_uses_process_count() -> None:
    monitor = ProcessHealthMonitor(
        worker_id="core_worker1",
        pool_type="fork",
        worker_concurrency=1000,
    )
    summary = monitor.calculate_worker_utilization([_one_healthy_process()])
    assert summary.total_processes == 1


def _metrics(status: ProcessHealthStatus, failures: int = 0) -> ProcessHealthMetrics:
    return ProcessHealthMetrics(
        pid=os.getpid(),
        cpu_percent=99.0,
        memory_mb=64.0,
        memory_percent=1.0,
        num_threads=1,
        status="running",
        create_time=0.0,
        last_check=0.0,
        consecutive_failures=failures,
        health_status=status,
    )


def _run_check_on_plain_thread(monitor: ProcessHealthMonitor) -> None:
    """Run the check the way the parent coordinator's health thread does."""
    from motet.core.workers.concurrency_primitives import WorkerThread

    errors: list = []

    def target() -> None:
        try:
            monitor.perform_comprehensive_health_check()
        except BaseException as exc:  # surfaced to the test below
            errors.append(exc)

    thread = WorkerThread(target=target, daemon=True)
    thread.start()
    thread.join(timeout=10.0)
    assert not thread.is_alive()
    assert errors == []


def _stub_monitor(monkeypatch, metrics: ProcessHealthMetrics) -> ProcessHealthMonitor:
    monitor = ProcessHealthMonitor(worker_id="core_worker1", pool_type="asyncio")
    monkeypatch.setattr(monitor, "discover_worker_processes", lambda: [metrics.pid])
    monkeypatch.setattr(monitor, "check_individual_process_health", lambda pid: metrics)
    return monitor


@pytest.mark.parametrize(
    "metrics",
    [
        _metrics(ProcessHealthStatus.STUCK, failures=3),
        _metrics(ProcessHealthStatus.CRITICAL, failures=3),
    ],
)
def test_unhealthy_process_is_reported_and_never_terminated(monkeypatch, metrics) -> None:
    from unittest.mock import MagicMock

    import psutil

    from motet.core.distributed.seats import lifecycle
    from motet.core.workers import process_health_monitor as phm

    def no_termination(*args, **kwargs):
        raise AssertionError("the health monitor must not terminate anything")

    monkeypatch.setattr(lifecycle, "get_lifecycle_service", no_termination)
    monkeypatch.setattr(psutil.Process, "terminate", no_termination)
    monkeypatch.setattr(psutil.Process, "kill", no_termination)
    fake_logger = MagicMock()
    monkeypatch.setattr(phm, "logger", fake_logger)
    monitor = _stub_monitor(monkeypatch, metrics)

    _run_check_on_plain_thread(monitor)

    reports = [
        c for c in fake_logger.warning.call_args_list
        if c.args and c.args[0] == "Unhealthy process detected"
    ]
    assert len(reports) == 1
    assert reports[0].kwargs["pid"] == metrics.pid
    assert reports[0].kwargs["health_status"] == metrics.health_status.value
    assert fake_logger.error.call_args_list == []
