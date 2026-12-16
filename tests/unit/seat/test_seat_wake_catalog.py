"""
Motet - Seat Wake Catalog Adopt Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    A woken worker seat adopts its tenant's discovery catalog as published
    now, once it listens: a ``discovery`` notice sent while it was parked
    never reached it (dev-ovh 2026-10-18: a seat parked across a bundle
    deploy kept the catalog it snapshotted). The adopt runs on the listen
    cycle's background hook before the MCP watcher restarts, and a failure
    is logged, never raised.

Dependencies:
    - pytest: test runner
    - motet.core.seat.worker: _listen_cycle, _after_listening, _adopt_catalog_after_wake

Usage:
    pytest tests/unit/seat/test_seat_wake_catalog.py -q

Notes:
    - The cycle's other steps are recorded, not run.
"""

from __future__ import annotations

from typing import Any, List

import pytest

from motet.core.seat import worker


def test_the_listen_cycle_hands_the_background_hook_the_catalog_adopt(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "_reconnect_after_resume", "_wake_bundles", "_advertise_assignment",
        "_fail_abandoned_commands", "_stop_mcp_for_snapshot", "_retire_seat", "_quiesce_sockets",
        "_scrub_wake_secrets", "_wait_resume", "drop_page_cache_for_snapshot", "_run_bundle_hooks", "_mark",
        "_quiesce_summary",
    ):
        monkeypatch.setattr(worker, name, lambda *_a, **_k: "")
    hooks: List[Any] = []
    monkeypatch.setattr(worker, "_listen_until_hibernate", lambda on_listening=None: hooks.append(on_listening))
    worker._listen_cycle()
    assert hooks == [worker._after_listening]


def test_after_listening_adopts_the_catalog_then_restarts_the_watcher(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[str] = []
    monkeypatch.setattr("motet.core.workers.tasks.reconcile_function_discovery",
                        lambda worker_id=None: calls.append("adopt") or {"outcome": "adopted"})
    monkeypatch.setattr(worker, "_restart_mcp_after_resume", lambda: calls.append("mcp"))
    logged: List[str] = []
    monkeypatch.setattr(worker, "_log", logged.append)
    worker._after_listening()
    assert calls == ["adopt", "mcp"] and "CATALOG_ADOPTED_AFTER_WAKE outcome=adopted" in logged


def test_a_failed_adopt_is_logged_and_the_watcher_still_restarts(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(worker_id: Any = None) -> None:
        raise ConnectionError("gateway refused")

    calls: List[str] = []
    monkeypatch.setattr("motet.core.workers.tasks.reconcile_function_discovery", _fail)
    monkeypatch.setattr(worker, "_restart_mcp_after_resume", lambda: calls.append("mcp"))
    logged: List[str] = []
    monkeypatch.setattr(worker, "_log", logged.append)
    worker._after_listening()
    assert calls == ["mcp"] and any(line.startswith("CATALOG_ADOPT_WARN ConnectionError") for line in logged)
