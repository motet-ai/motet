"""
Motet - Stop MCP Watcher Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-03

Description:
    Unit tests for ``stop_mcp_watcher``: it clears the process started
    flag, sets the stop, and waits for the watcher thread to end; the
    thread closes its own pubsub, so the stop never touches it.

Dependencies:
    - motet.core.workers.mcp_watcher: watcher start/stop state

Usage:
    pytest tests/unit/workers/test_stop_mcp_watcher.py -q

Notes:
    - Does not start a real watcher or Redis client; the pubsub ownership
      against a real Valkey is ``test_mcp_watcher_pubsub_ownership.py``.
"""

from __future__ import annotations

import threading

from motet.core.workers import mcp_watcher as mcp


def test_stop_clears_pid_and_waits_for_the_thread(monkeypatch) -> None:
    ended = []

    def _watcher() -> None:
        mcp._mcp_watcher_stop.wait(5)
        ended.append(True)

    mcp._mcp_watcher_stop.clear()
    thread = threading.Thread(target=_watcher, daemon=True)
    monkeypatch.setattr(mcp, "_mcp_watcher_started_pid", 12345)
    monkeypatch.setattr(mcp, "_mcp_watcher_thread", thread)
    thread.start()

    mcp.stop_mcp_watcher()

    assert ended == [True]
    assert not thread.is_alive()
    assert mcp._mcp_watcher_started_pid is None
    assert mcp._mcp_watcher_thread is None
    assert mcp._mcp_watcher_stop.is_set()


def test_stop_gives_up_on_a_busy_thread_after_its_wait(monkeypatch) -> None:
    release = threading.Event()
    thread = threading.Thread(target=release.wait, args=(5,), daemon=True)
    monkeypatch.setattr(mcp, "_mcp_watcher_thread", thread)
    monkeypatch.setattr(mcp, "_STOP_WAIT_SECONDS", 0.05)
    thread.start()
    try:
        mcp.stop_mcp_watcher()
        assert thread.is_alive()
        assert mcp._mcp_watcher_thread is None
    finally:
        release.set()
        thread.join(1)


def test_stop_without_a_thread() -> None:
    mcp._mcp_watcher_started_pid = 99
    mcp._mcp_watcher_thread = None
    mcp._mcp_watcher_stop.clear()
    mcp.stop_mcp_watcher()
    assert mcp._mcp_watcher_started_pid is None
    assert mcp._mcp_watcher_stop.is_set()
