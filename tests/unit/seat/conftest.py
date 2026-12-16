"""
Motet - Seat runtime test isolation

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    The seat runtime under test writes the guest's identity into
    ``os.environ`` (``MOTET_WORKER_ID``, ``MOTET_WORKER_BLANK_POOL``,
    Redis URLs ...), as it does in a real guest. This autouse fixture
    restores the environment after each test and resets the cached worker
    assignment, so later tests in the same process do not run as a seat.
    A quiesce freezes the heap and the worker runtime registers a collector
    callback; both are undone here too. The workspace launcher writes its
    calls' seccomp filter to a file of the guest's; here it goes to the
    test's own temporary folder, and the guest's arch is one the filter is
    built for.

Dependencies:
    - pytest; motet.core.workers.worker_assignment; motet.core.seat.heap

Usage:
    Applies to every test under tests/unit/seat/.
"""

from __future__ import annotations

import gc
import os

import pytest


@pytest.fixture(autouse=True)
def _restore_seat_environment():
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)
    from motet.core.workers import worker_assignment

    worker_assignment._assignment = worker_assignment._UNRESOLVED
    from motet.core.seat import heap

    heap.disarm_gc_pause_log()
    gc.unfreeze()


@pytest.fixture(autouse=True)
def _calls_seccomp_filter_in_tmp(tmp_path, monkeypatch):
    from motet.core.seat import workspace

    monkeypatch.setattr(workspace, "CALL_SECCOMP_PATH", str(tmp_path / "call-seccomp.bpf"))
    # A workspace guest is x86_64 or aarch64 (the filter's arches); a test host may be another (macOS's arm64).
    monkeypatch.setattr(workspace, "_guest_machine", lambda: "x86_64")
