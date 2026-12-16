"""
Motet - Records rebuild_once (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-05

Description:
    ``rebuild_once`` runs a rebuild only when the marker is missing and the
    caller wins the lease, sets the marker after the rebuild returns, and
    always releases the lease. The schedule due set rides on it.

Dependencies:
    - motet.core.records.rebuild: rebuild_once
    - motet.core.orchestration.scheduling.due: the due set's rebuild
    - tests.fixtures.memory_redis: MemoryRedis

Usage:
    pytest tests/unit/core/test_records_rebuild.py -q
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.records.rebuild import rebuild_lock_key, rebuild_once
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


def _leases(monkeypatch: pytest.MonkeyPatch, held: bool = False) -> List[Dict[str, Any]]:
    calls: List[Dict[str, Any]] = []

    def _acquire(**kw: Any) -> Any:
        calls.append(kw)
        if held:
            return None
        return SimpleNamespace(release_sync=lambda: calls.append({"released": kw["lock_key"]}))

    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync", _acquire)
    return calls


def test_a_standing_marker_costs_no_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _leases(monkeypatch)
    redis = MemoryRedis()
    redis.set("m", "1")
    assert rebuild_once(redis, "m", rebuild_lock_key("x"), lambda: 1, label="t") is None
    assert calls == []


def test_a_held_lease_skips_the_rebuild(monkeypatch: pytest.MonkeyPatch) -> None:
    _leases(monkeypatch, held=True)
    ran: List[bool] = []
    redis = MemoryRedis()
    assert rebuild_once(redis, "m", rebuild_lock_key("x"), lambda: ran.append(True), label="t") is None
    assert ran == [] and not redis.exists("m")


def test_the_winner_rebuilds_marks_and_releases(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _leases(monkeypatch)
    redis = MemoryRedis()
    assert rebuild_once(redis, "m", rebuild_lock_key("x"), lambda: 7, label="t") == 7
    assert redis.exists("m")
    assert calls[0]["lock_key"] == "lock:platform:kv_rebuild:x" and "lock_value" in calls[0]
    assert calls[-1] == {"released": "lock:platform:kv_rebuild:x"}


def test_a_failed_rebuild_leaves_the_marker_missing_and_releases(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _leases(monkeypatch)
    redis = MemoryRedis()

    def _boom() -> None:
        raise RuntimeError("record down")

    with pytest.raises(RuntimeError):
        rebuild_once(redis, "m", rebuild_lock_key("x"), _boom, label="t")
    assert not redis.exists("m")
    assert calls[-1] == {"released": "lock:platform:kv_rebuild:x"}


def test_the_due_set_is_rebuilt_once_from_the_record(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.orchestration.scheduling import due

    calls = _leases(monkeypatch)
    redis = MemoryRedis()
    now = datetime(2026, 10, 5, 12, tzinfo=timezone.utc)
    record = {"s1": now - timedelta(minutes=1), "s2": now + timedelta(hours=1), "s3": None}
    loads: List[bool] = []

    def _rebuild() -> Dict[str, Any]:
        loads.append(True)
        return record

    assert due.due_ids(redis, rebuild=_rebuild, now=now) == ["s1"]
    assert due.due_ids(redis, rebuild=_rebuild, now=now) == ["s1"]
    assert loads == [True] and redis.exists(due.BUILT_KEY)
    assert calls[0]["lock_key"] == "lock:platform:kv_rebuild:schedules:due"
