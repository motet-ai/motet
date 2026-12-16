"""
Motet - Worker Lifecycle Stamp Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-16

Description:
    Registration preserves lifecycle seat stamps across re-register, and
    update_worker_lifecycle_stamp writes the backend/shelf/snapshot/slot
    fields. Guest env (MOTET_SEAT_LIFECYCLE_*) wins over a stale row.

Dependencies:
    - pytest
    - motet.core.distributed.worker_readiness

Usage:
    pytest tests/unit/distributed/test_worker_lifecycle_stamp.py -q

Notes:
    - WorkerReadinessService is built with __new__ and get_worker_info,
      _store_worker_info and _cleanup_stale_worker_entries are mocked, so
      no Redis is reached; _info builds a WorkerInfo with a Firecracker stamp.
    - The guest-env test sets MOTET_SEAT_LIFECYCLE_BACKEND / SHELF /
      SNAPSHOT_ID / SLOT; the preserve test clears them.
    - SeatLifecycleService takes a Mock backend with _stamp_lifecycle mocked:
      start_worker on a READY Firecracker guest neither re-registers it nor
      changes its state.
    - normalize_lifecycle_backend collapses docker_start / docker_restart to
      "docker"; from_dict coerces a Redis "None" slot.
"""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from motet.core.distributed.seats.backends import SeatStart
from motet.core.distributed.seats.lifecycle import SeatLifecycleService
from motet.core.distributed.worker_readiness import (
    WorkerInfo,
    WorkerReadinessService,
    WorkerState,
    normalize_lifecycle_backend,
)


def _info(**overrides):
    payload = dict(
        worker_id="core_fc_acme_1",
        state=WorkerState.READY,
        serves=['core', 'mcp'], implements=['core', 'mcp', 'runtime'],
        last_heartbeat=1.0,
        warmup_completed=True,
        lifecycle_backend="firecracker",
        lifecycle_shelf="blank",
        lifecycle_snapshot_id="blank",
        lifecycle_slot=2,
    )
    payload.update(overrides)
    return WorkerInfo(**payload)



def test_normalize_lifecycle_backend_collapses_docker_methods() -> None:
    assert normalize_lifecycle_backend("docker_start") == "docker"
    assert normalize_lifecycle_backend("docker_restart") == "docker"
    assert normalize_lifecycle_backend("firecracker") == "firecracker"
    assert normalize_lifecycle_backend("") is None


def test_register_worker_preserves_existing_stamp(monkeypatch: pytest.MonkeyPatch) -> None:
    service = WorkerReadinessService.__new__(WorkerReadinessService)
    existing = _info()
    service._read_registration = Mock(return_value=existing)  # type: ignore[method-assign]
    stored: list[WorkerInfo] = []
    service._store_worker_info = Mock(side_effect=lambda info, **_k: stored.append(info))  # type: ignore[method-assign]
    service._cleanup_stale_worker_entries = Mock()  # type: ignore[method-assign]
    monkeypatch.delenv("MOTET_SEAT_LIFECYCLE_BACKEND", raising=False)
    monkeypatch.delenv("MOTET_SEAT_LIFECYCLE_SHELF", raising=False)
    monkeypatch.delenv("MOTET_SEAT_LIFECYCLE_SNAPSHOT_ID", raising=False)
    monkeypatch.delenv("MOTET_SEAT_LIFECYCLE_SLOT", raising=False)
    monkeypatch.setattr(
        "motet.core.workers.worker_assignment.get_worker_assignment",
        lambda: "unassigned",
    )

    service.register_worker("core_fc_acme_1", ["core", "mcp"], ["runtime", "core", "mcp"], skip_stale_cleanup=True)

    assert stored
    assert stored[0].lifecycle_backend == "firecracker"
    assert stored[0].lifecycle_shelf == "blank"
    assert stored[0].lifecycle_snapshot_id == "blank"
    assert stored[0].lifecycle_slot == 2


def test_register_worker_prefers_guest_env_stamp(monkeypatch: pytest.MonkeyPatch) -> None:
    service = WorkerReadinessService.__new__(WorkerReadinessService)
    service._read_registration = Mock(return_value=_info(lifecycle_shelf="blank"))  # type: ignore[method-assign]
    stored: list[WorkerInfo] = []
    service._store_worker_info = Mock(side_effect=lambda info, **_k: stored.append(info))  # type: ignore[method-assign]
    service._cleanup_stale_worker_entries = Mock()  # type: ignore[method-assign]
    monkeypatch.setenv("MOTET_SEAT_LIFECYCLE_BACKEND", "firecracker")
    monkeypatch.setenv("MOTET_SEAT_LIFECYCLE_SHELF", "tenant")
    monkeypatch.setenv("MOTET_SEAT_LIFECYCLE_SNAPSHOT_ID", "tenant-acme")
    monkeypatch.setenv("MOTET_SEAT_LIFECYCLE_SLOT", "4")
    monkeypatch.setattr(
        "motet.core.workers.worker_assignment.get_worker_assignment",
        lambda: "acme",
    )

    service.register_worker("core_fc_acme_1", ["core", "mcp"], ["runtime", "core", "mcp"], skip_stale_cleanup=True)

    assert stored[0].lifecycle_backend == "firecracker"
    assert stored[0].lifecycle_shelf == "tenant"
    assert stored[0].lifecycle_snapshot_id == "tenant-acme"
    assert stored[0].lifecycle_slot == 4


def test_worker_info_from_dict_coerces_redis_none_slot() -> None:
    info = WorkerInfo.from_dict(
        {
            "worker_id": "platform_a",
            "state": WorkerState.READY,
            "serves": ['platform'], "implements": ['platform', 'runtime'],
            "last_heartbeat": 1.0,
            "warmup_completed": True,
            "lifecycle_backend": "None",
            "lifecycle_shelf": "None",
            "lifecycle_snapshot_id": "null",
            "lifecycle_slot": "None",
        }
    )
    assert info.lifecycle_backend is None
    assert info.lifecycle_shelf is None
    assert info.lifecycle_snapshot_id is None
    assert info.lifecycle_slot is None


def test_start_worker_does_not_clobber_ready_firecracker_guest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready = _info(state=WorkerState.READY)
    readiness = Mock()
    readiness.get_worker_info.return_value = ready
    readiness.update_worker_state = Mock()
    readiness.register_worker = Mock()
    monkeypatch.setattr(
        "motet.core.distributed.seats.lifecycle.get_readiness_service",
        lambda: readiness,
    )
    backend = Mock()
    backend.start_seat.return_value = {
        "success": True,
        "method": "firecracker",
        "shelf": "blank",
        "snapshot_id": "blank",
        "slot": 1,
    }
    service = SeatLifecycleService(backend=backend)
    service._stamp_lifecycle = Mock()  # type: ignore[method-assign]

    result = service.start_worker("core_7140fd62")
    assert backend.start_seat.call_args.args[0] == SeatStart(role="worker", seat_id="core_7140fd62", blank=True)
    assert result["success"] is True
    readiness.update_worker_state.assert_not_called()
    readiness.register_worker.assert_not_called()
    service._stamp_lifecycle.assert_called_once()


def test_update_worker_lifecycle_stamp() -> None:
    service = WorkerReadinessService.__new__(WorkerReadinessService)
    current = _info(lifecycle_backend=None, lifecycle_shelf=None)
    service._locate = Mock(return_value=("", current))  # type: ignore[method-assign]
    service._store_worker_info = Mock()  # type: ignore[method-assign]

    ok = service.update_worker_lifecycle_stamp(
        "core_fc_acme_1",
        lifecycle_backend="docker_start",
        lifecycle_shelf=None,
        lifecycle_snapshot_id=None,
        lifecycle_slot=None,
    )
    assert ok is True
    assert current.lifecycle_backend == "docker"
    service._store_worker_info.assert_called_once()
