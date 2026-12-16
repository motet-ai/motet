"""
Motet - Idle Release Scheduled Task Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-04

Description:
    The periodic caller of the tenant idle policy: pinned to the lifecycle
    worker's queue every minute, returns the sweep's report, and never
    lets a sweep failure escape the scheduler. The reconcile task, run
    from the same module, acts on what the backend finds.

Dependencies:
    - motet.core.workers.schedule_tasks: release_idle_tenants and
      reconcile_seat_registry (scheduled Taskiq tasks; original_func runs
      the body without the broker)
    - motet.core.workers.worker_utils.PLATFORM_TARGET: the queue (the platform role's control stream)
      label the tasks are pinned to
    - monkeypatch: sweep_idle_tenants and get_lifecycle_service are
      replaced with lambdas or SimpleNamespace backends

Usage:
    pytest tests/unit/core/workers/test_idle_release_task.py -q

Notes:
    - labels["schedule"] holds the Taskiq schedule entry; the tests read its
      interval and queue_name.
    - A sweep that raises yields a report with status "error", not an
      exception.
    - The reconcile task calls the backend with act=True.
"""

from __future__ import annotations

from motet.core.workers import schedule_tasks as st
from motet.core.workers.worker_utils import PLATFORM_TARGET


def test_the_sweep_is_pinned_to_the_lifecycle_workers_queue_every_minute() -> None:
    (entry,) = st.release_idle_tenants.labels["schedule"]
    assert entry["labels"] == {"queue_name": f"worker.{PLATFORM_TARGET}"}
    assert entry["interval"].total_seconds() == 60


def test_it_returns_the_sweeps_report(monkeypatch) -> None:
    report = {"status": "success", "checked": 2, "released": [{"tenant_id": "acme"}], "idle": {}, "skipped": {}}
    monkeypatch.setattr("motet.core.distributed.tenant_idle.sweep_idle_tenants", lambda: report)
    assert st.release_idle_tenants.original_func() == report


def test_a_failing_sweep_is_reported_not_raised(monkeypatch) -> None:
    def _boom() -> dict:
        raise RuntimeError("redis down")

    monkeypatch.setattr("motet.core.distributed.tenant_idle.sweep_idle_tenants", _boom)
    assert st.release_idle_tenants.original_func()["status"] == "error"


def test_the_reconcile_task_acts(monkeypatch) -> None:
    from types import SimpleNamespace

    calls: list = []
    from motet.core.distributed.seats.backends import Capability

    backend = SimpleNamespace(capabilities=frozenset({Capability.HOST_OBSERVATION}),
                              reconcile_seat_registry=lambda **kw: (calls.append(kw), {"host_id": "fc-host-1", "retired": []})[1])
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: SimpleNamespace(_backend=backend))
    assert st.reconcile_seat_registry.original_func()["status"] == "success"
    assert calls == [{"act": True}]
