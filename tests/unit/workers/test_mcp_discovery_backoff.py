"""
Motet - MCP Watcher Discovery Backoff Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-12

Description:
    Unit tests for the MCP watcher's per-service discovery retry backoff:
    a ready-set service whose ``list_tools`` keeps failing is retried with
    exponential backoff instead of on every poll cycle, and a fresh
    ``service_ready`` signal clears the backoff.

Dependencies:
    - motet.core.workers.mcp_watcher: backoff state helpers

Usage:
    pytest tests/unit/distributed/test_mcp_discovery_backoff.py -q

Notes:
    - Pure state-machine tests; no Redis client or watcher thread.
"""

from __future__ import annotations

import pytest

from motet.core.workers import mcp_watcher as mcp


@pytest.fixture(autouse=True)
def _reset_backoff_state():
    mcp._reset_discovery_backoff()
    yield
    mcp._reset_discovery_backoff()


def test_failure_backs_off_and_success_clears() -> None:
    registered: set[str] = set()

    mcp._note_discovery_outcomes(["zoom"], registered)
    assert not mcp._discovery_retry_allowed("zoom")
    assert mcp._discovery_retry_failures["zoom"] == 1

    # Service finally registers: backoff state is forgotten.
    registered.add("zoom")
    mcp._note_discovery_outcomes(["zoom"], registered)
    assert mcp._discovery_retry_allowed("zoom")
    assert "zoom" not in mcp._discovery_retry_failures


def test_backoff_grows_exponentially_and_caps(monkeypatch) -> None:
    monkeypatch.setattr(mcp, "_MCP_DISCOVERY_RETRY_BACKOFF_BASE_SECONDS", 30.0)
    monkeypatch.setattr(mcp, "_MCP_DISCOVERY_RETRY_BACKOFF_MAX_SECONDS", 300.0)

    now = 1_000_000.0
    monkeypatch.setattr(mcp.time, "time", lambda: now)

    delays = []
    for _ in range(6):
        mcp._note_discovery_outcomes(["playwright"], set())
        delays.append(mcp._discovery_retry_at["playwright"] - now)

    assert delays == [30.0, 60.0, 120.0, 240.0, 300.0, 300.0]


def test_untracked_service_is_allowed() -> None:
    assert mcp._discovery_retry_allowed("never_seen")


def test_clear_discovery_backoff_resets_one_service() -> None:
    mcp._note_discovery_outcomes(["zoom", "playwright"], set())
    assert not mcp._discovery_retry_allowed("zoom")
    assert not mcp._discovery_retry_allowed("playwright")

    # Fresh service_ready signal for zoom only.
    mcp._clear_discovery_backoff("zoom")
    assert mcp._discovery_retry_allowed("zoom")
    assert not mcp._discovery_retry_allowed("playwright")
