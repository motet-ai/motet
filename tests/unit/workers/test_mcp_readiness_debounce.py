"""
Motet - MCP Watcher Readiness Debounce Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-12

Description:
    Unit tests for the MCP watcher's debounced readiness writes: a burst of
    ``service_ready`` events produces a leading Redis write plus one trailing
    flush instead of one full tool-roster write per service, and the trailing
    flush is dropped when the watcher has been stopped (hibernate/quiesce).

Dependencies:
    - motet.core.workers.mcp_watcher: debounce entry point and flush

Usage:
    pytest tests/unit/distributed/test_mcp_readiness_debounce.py -q

Notes:
    - Replaces ``_write_watcher_readiness`` with a recorder; no Redis client
      or watcher thread is started.
"""

from __future__ import annotations

import time

import pytest

from motet.core.workers import mcp_watcher as mcp


@pytest.fixture(autouse=True)
def _reset_debounce_state(monkeypatch):
    monkeypatch.setattr(mcp, "_readiness_last_write_monotonic", 0.0)
    monkeypatch.setattr(mcp, "_readiness_flush_pending", False)
    mcp._mcp_watcher_stop.clear()
    yield
    mcp._mcp_watcher_stop.clear()


def _wait_for(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_burst_coalesces_to_leading_plus_trailing_write(monkeypatch) -> None:
    writes = []
    monkeypatch.setattr(
        mcp, "_write_watcher_readiness", lambda worker_id, reg: writes.append(worker_id)
    )
    monkeypatch.setattr(mcp, "_READINESS_WRITE_MIN_INTERVAL_SECONDS", 0.2)

    for _ in range(10):
        mcp._update_watcher_readiness("w1", tool_registry=None)

    # Leading write is immediate; the other nine coalesce into one flush.
    assert writes == ["w1"]
    assert _wait_for(lambda: len(writes) == 2)
    assert not mcp._readiness_flush_pending


def test_calls_outside_window_write_immediately(monkeypatch) -> None:
    writes = []
    monkeypatch.setattr(
        mcp, "_write_watcher_readiness", lambda worker_id, reg: writes.append(worker_id)
    )
    monkeypatch.setattr(mcp, "_READINESS_WRITE_MIN_INTERVAL_SECONDS", 0.05)

    mcp._update_watcher_readiness("w1", tool_registry=None)
    time.sleep(0.06)
    mcp._update_watcher_readiness("w1", tool_registry=None)

    assert writes == ["w1", "w1"]


def test_trailing_flush_skipped_after_stop(monkeypatch) -> None:
    writes = []
    monkeypatch.setattr(
        mcp, "_write_watcher_readiness", lambda worker_id, reg: writes.append(worker_id)
    )
    monkeypatch.setattr(mcp, "_READINESS_WRITE_MIN_INTERVAL_SECONDS", 0.3)

    mcp._update_watcher_readiness("w1", tool_registry=None)  # leading write
    mcp._update_watcher_readiness("w1", tool_registry=None)  # schedules flush
    assert writes == ["w1"]

    mcp._mcp_watcher_stop.set()  # hibernate/quiesce path
    assert _wait_for(lambda: not mcp._readiness_flush_pending)
    time.sleep(0.05)
    # No trailing write raced the snapshot.
    assert writes == ["w1"]
