"""
Motet - Seat Registry Reconcile Task Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-04

Description:
    The periodic caller of the seat registry's reconcile: pinned to the
    lifecycle worker's queue every two minutes, a no-op anywhere without
    the Firecracker backend, and "the host did not answer" is never
    "nothing is running".

Dependencies:
    - motet.core.workers.schedule_tasks.reconcile_seat_registry: the
      scheduled task; original_func runs the body without the broker
    - motet.core.workers.worker_utils.PLATFORM_TARGET: the queue (the platform role's control stream)
      label the task is pinned to
    - SimpleNamespace backends standing in for the lifecycle service's
      _backend (with or without reconcile_seat_registry)

Usage:
    pytest tests/unit/core/workers/test_seat_reconcile_task.py -q

Notes:
    - A backend without reconcile_seat_registry answers "skipped" (a
      Compose worker or a seat); None from the backend answers "unknown";
      an exception answers "error".
    - The task calls the backend with act=True and merges its report into
      the success envelope.
"""

from __future__ import annotations

from types import SimpleNamespace

from motet.core.distributed.seats.backends import Capability
from motet.core.workers import schedule_tasks as st
from motet.core.workers.worker_utils import PLATFORM_TARGET


def _observing(**methods) -> SimpleNamespace:
    """A backend that observes its host, with the reconcile the test gives it."""
    return SimpleNamespace(capabilities=frozenset({Capability.HOST_OBSERVATION}), **methods)


def _run(monkeypatch, backend) -> dict:
    monkeypatch.setattr(
        "motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: SimpleNamespace(_backend=backend)
    )
    return st.reconcile_seat_registry.original_func()


def test_the_reconcile_is_pinned_to_the_lifecycle_workers_queue() -> None:
    (entry,) = st.reconcile_seat_registry.labels["schedule"]
    assert entry["labels"] == {"queue_name": f"worker.{PLATFORM_TARGET}"}
    assert entry["interval"].total_seconds() == 120


def test_it_is_a_noop_without_the_firecracker_backend(monkeypatch) -> None:
    assert _run(monkeypatch, SimpleNamespace(capabilities=frozenset()))["status"] == "skipped"  # a backend that observes no host


def test_it_reports_what_the_backend_found_and_never_reads_silence_as_empty(monkeypatch) -> None:
    report = {"host_id": "fc-host-1", "running_on_host": 3, "missing_on_host": [], "unknown_to_registry": [], "leases_revoked": ["core_w1"]}
    seen: list = []
    assert _run(monkeypatch, _observing(reconcile_seat_registry=lambda **kw: seen.append(kw) or report)) == {"status": "success", **report}
    assert seen == [{"act": True}]  # the scheduled reconcile acts on what it finds (ADR-0154 §4)
    assert _run(monkeypatch, _observing(reconcile_seat_registry=lambda **kw: None))["status"] == "unknown"

    def _boom():
        raise RuntimeError("agent 500")

    assert _run(monkeypatch, _observing(reconcile_seat_registry=_boom))["status"] == "error"
