"""
Motet - Seat page cache drop at quiesce tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Unit tests for the guest's page cache drop before a quiesce marker: with
    the flag on the guest syncs, writes 1 to drop_caches and logs what it
    freed; a guest that cannot drop logs the failure and still quiesces;
    without the flag the cache is kept; and the worker's tenant quiesce
    calls the drop before its marker.

Dependencies:
    - pytest
    - motet.core.seat.entry
    - motet.core.seat.worker

Usage:
    pytest tests/unit/seat/test_seat_page_cache.py -q

Notes:
    - /proc is not touched: the drop_caches path and the meminfo read are
      pointed at the test's own file and values.
"""

from __future__ import annotations

from pathlib import Path
from typing import List

import pytest

from motet.core.seat import entry


@pytest.fixture
def logged(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    lines: List[str] = []
    monkeypatch.setattr(entry, "_log", lines.append)
    monkeypatch.setattr(entry.os, "sync", lambda: None)
    monkeypatch.setenv("MOTET_FC_DROP_CACHE_AT_QUIESCE", "1")
    return lines


def test_the_quiesce_drops_the_page_cache_and_says_what_it_freed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, logged: List[str]
) -> None:
    target = tmp_path / "drop_caches"
    monkeypatch.setattr(entry, "_DROP_CACHES_PATH", str(target))
    cached = iter([135, 9])
    monkeypatch.setattr(entry, "_meminfo_mib", lambda field: next(cached))

    assert entry.drop_page_cache_for_snapshot() == 126
    assert target.read_text() == "1\n"
    assert logged and logged[0].startswith("PAGE_CACHE_DROPPED cached_mib_before=135 cached_mib_after=9")


def test_a_guest_that_cannot_drop_says_so_and_carries_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, logged: List[str]
) -> None:
    monkeypatch.setattr(entry, "_DROP_CACHES_PATH", str(tmp_path / "missing" / "drop_caches"))
    monkeypatch.setattr(entry, "_meminfo_mib", lambda field: 135)

    assert entry.drop_page_cache_for_snapshot() == -1
    assert logged and logged[0].startswith("PAGE_CACHE_DROP_FAILED")


def test_the_cache_is_kept_unless_the_flag_asks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, logged: List[str]) -> None:
    target = tmp_path / "drop_caches"
    monkeypatch.setattr(entry, "_DROP_CACHES_PATH", str(target))
    monkeypatch.delenv("MOTET_FC_DROP_CACHE_AT_QUIESCE", raising=False)

    assert entry.drop_page_cache_for_snapshot() == 0
    assert not target.exists() and logged == []


def test_the_tenant_quiesce_drops_the_cache_before_its_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.seat import worker

    calls: List[str] = []
    for name in (
        "_reconnect_after_resume", "_wake_bundles", "_advertise_assignment",
        "_fail_abandoned_commands", "_stop_mcp_for_snapshot", "_retire_seat", "_quiesce_sockets",
        "_scrub_wake_secrets", "_wait_resume",
    ):
        monkeypatch.setattr(worker, name, lambda *_a, _n=name, **_k: calls.append(_n))
    monkeypatch.setattr(worker, "_listen_until_hibernate", lambda **_k: calls.append("listen"))
    monkeypatch.setattr(worker, "_run_bundle_hooks", lambda hook: calls.append(f"hooks:{hook}"))
    monkeypatch.setattr(worker, "drop_page_cache_for_snapshot", lambda: calls.append("drop"))
    monkeypatch.setattr(worker, "_quiesce_summary", lambda: "cached_mib=9")
    monkeypatch.setattr(worker, "_mark", lambda line, **_: calls.append(f"mark:{line}"))

    worker._listen_cycle()

    assert calls.index("drop") == calls.index("mark:TENANT_QUIESCED sockets_closed cached_mib=9") - 1
