"""
Motet - Tests: a worker seat's Valkey pool follows its task slots

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    A worker seat takes its task slots from the tenant it wakes for. Its
    Valkey command pool is sized from them on the same wake
    (``motet.core.seat.entry._apply_wake_concurrency``), so a seat never
    has fewer connections than commands that may wait on Valkey at once.

Dependencies:
    - motet.core.seat.entry: the wake's environment

Usage:
    pytest tests/unit/seat/test_seat_valkey_pool.py -q

Notes:
    - A command that waits on Valkey holds one connection for the wait: a
      pool smaller than the slots fails the calls past it.
"""

import pytest

from motet.core.seat import entry


def test_the_pool_is_sized_from_the_tenants_slots_on_the_wake(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_WORKER_CONCURRENCY", "64")
    monkeypatch.setenv("MOTET_REDIS_MAX_CONNECTIONS", "96")  # what the golden's identity baked
    monkeypatch.setattr(entry, "_log", lambda line: None)

    entry._apply_wake_concurrency({"concurrency": 100})
    assert entry.os.environ["MOTET_WORKER_CONCURRENCY"] == "100"
    assert int(entry.os.environ["MOTET_REDIS_MAX_CONNECTIONS"]) == entry.valkey_pool_for(100) == 232

    # A wake that names no slots keeps the seat's own, and its pool still covers them.
    monkeypatch.setenv("MOTET_REDIS_MAX_CONNECTIONS", "96")
    entry._apply_wake_concurrency({})
    assert entry.os.environ["MOTET_WORKER_CONCURRENCY"] == "100"
    assert int(entry.os.environ["MOTET_REDIS_MAX_CONNECTIONS"]) == 232


def test_a_larger_pool_the_host_set_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_REDIS_MAX_CONNECTIONS", "2000")
    monkeypatch.setattr(entry, "_log", lambda line: None)
    entry._apply_wake_concurrency({"concurrency": 100})
    assert entry.os.environ["MOTET_REDIS_MAX_CONNECTIONS"] == "2000"


@pytest.mark.parametrize("slots", [1, 64, 100, 400, 1000])
def test_a_pool_always_has_more_connections_than_slots(slots: int) -> None:
    assert entry.valkey_pool_for(slots) >= slots * 2
