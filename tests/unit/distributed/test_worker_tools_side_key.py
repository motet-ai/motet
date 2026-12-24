"""
Motet - Worker Tools Side-Key Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Unit tests for the worker tool-roster side key: the detailed tool list is
    stored at ``worker:tools:{worker_id}`` instead of inside the registration
    hash (which the router HGETALLs on every dispatch), unchanged rosters only
    refresh the side-key TTL, and worker removal deletes the side key. The
    roster read drops a registration fragment (fields without the row).

Dependencies:
    - motet.core.distributed.worker_readiness: WorkerReadinessService, WorkerInfo

Usage:
    pytest tests/unit/distributed/test_worker_tools_side_key.py -q

Notes:
    - Uses an in-memory fake Redis client; no network or real Redis.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional

import pytest

from motet.core.distributed import worker_readiness as wr


class FakeRedis:
    """Minimal in-memory stand-in for the sync Redis client."""

    def __init__(self) -> None:
        self.store: Dict[str, str] = {}
        self.calls: List[tuple] = []

    def set(self, key: str, value: str, ex: Optional[int] = None) -> bool:
        self.calls.append(("set", key))
        self.store[key] = value
        return True

    def get(self, key: str) -> Optional[str]:
        self.calls.append(("get", key))
        return self.store.get(key)

    def expire(self, key: str, ttl: int) -> int:
        self.calls.append(("expire", key))
        return 1 if key in self.store else 0

    def delete(self, *keys: str) -> int:
        self.calls.append(("delete",) + keys)
        removed = 0
        for key in keys:
            if self.store.pop(key, None) is not None:
                removed += 1
        return removed

    def srem(self, *args: Any) -> int:
        self.calls.append(("srem",) + args)
        return 0

    def close(self) -> None:
        pass


@pytest.fixture()
def service(monkeypatch) -> wr.WorkerReadinessService:
    fake = FakeRedis()  # one client, as the Redis manager caches per client id
    monkeypatch.setattr(wr, "get_sync_redis_client", lambda *_a, **_k: fake)
    return wr.WorkerReadinessService()


def _roster() -> List[Dict[str, Any]]:
    return [
        {"name": "core.current_time", "category": "builtin", "is_mcp": False},
        {"name": "mcp.weather.get_forecast", "category": "mcp", "is_mcp": True},
    ]


def test_store_and_read_roundtrip(service) -> None:
    service._store_worker_tools("w1", _roster(), "")
    assert service.get_worker_tools("w1") == _roster()
    assert service.get_worker_tools("missing") == []


def test_unchanged_roster_only_refreshes_ttl(service) -> None:
    fake: FakeRedis = service.redis_client
    service._store_worker_tools("w1", _roster(), "")
    service._store_worker_tools("w1", _roster(), "")

    sets = [c for c in fake.calls if c[0] == "set"]
    expires = [c for c in fake.calls if c[0] == "expire"]
    assert len(sets) == 1  # payload written once
    assert len(expires) == 1  # second call refreshed TTL only


def test_expired_key_is_rewritten_despite_fingerprint(service) -> None:
    fake: FakeRedis = service.redis_client
    service._store_worker_tools("w1", _roster(), "")
    del fake.store["worker:tools:w1"]  # simulate TTL expiry

    service._store_worker_tools("w1", _roster(), "")
    assert service.get_worker_tools("w1") == _roster()


def test_update_worker_tools_keeps_registration_hash_lean(service, monkeypatch) -> None:
    stored: Dict[str, Any] = {}

    info = wr.WorkerInfo(
        worker_id="w1",
        state=wr.WorkerState.READY,
        serves=['core', 'mcp'], implements=['core', 'mcp', 'runtime'],
        last_heartbeat=time.time(),
        warmup_completed=True,
    )
    monkeypatch.setattr(service, "_locate", lambda _wid, tenant_id=None: ("", info))
    monkeypatch.setattr(
        service, "_store_worker_info", lambda wi, **_k: stored.update(wi.to_dict())
    )

    service.update_worker_tools("w1", _roster(), tool_count=2, mcp_tool_count=1)

    assert stored["tools"] == []  # roster is NOT on the registration hash
    assert stored["tool_count"] == 2
    assert stored["mcp_tool_count"] == 1
    assert service.get_worker_tools("w1") == _roster()


def test_remove_worker_deletes_side_key(service) -> None:
    fake: FakeRedis = service.redis_client
    service._store_worker_tools("w1", _roster(), "")
    fake.store["worker:registration:w1"] = "{}"

    service.remove_worker("w1")

    assert "worker:tools:w1" not in fake.store
    assert "worker:registration:w1" not in fake.store


def test_side_key_payload_is_json_list(service) -> None:
    fake: FakeRedis = service.redis_client
    service._store_worker_tools("w1", _roster(), "")
    assert isinstance(json.loads(fake.store["worker:tools:w1"]), list)


def test_the_roster_read_drops_a_registration_fragment_and_keeps_the_workers(service, monkeypatch) -> None:
    """dev-ovh 2026-10-18: a tool-count write landed after a hibernating seat's row was retired, and every
    dispatch logged that fragment's traceback (0.4 s of platform loop per read)."""
    whole = wr.WorkerInfo(worker_id="core_a", state=wr.WorkerState.READY, serves=["core"], implements=["core"],
                          warmup_completed=True, last_heartbeat=time.time()).to_dict()
    fragment = {"last_heartbeat": str(time.time()), "tool_count": "134", "mcp_tool_count": "0", "tools": "[]"}
    rows = {"worker:registration:core_a": whole, "worker:registration:core_gone": fragment}
    monkeypatch.setattr(service, "_seat_view", lambda: None)
    monkeypatch.setattr(service, "fleet_scopes", lambda: [""])
    monkeypatch.setattr(service.redis_client, "smembers", lambda key: {"core_a", "core_gone"}, raising=False)
    monkeypatch.setattr(service, "_hgetall_many", lambda keys, what="": [rows[k] for k in keys])
    assert list(service.get_all_workers()) == ["core_a"]
    calls = service.redis_client.calls
    assert ("delete", "worker:registration:core_gone", "worker:tools:core_gone") in calls
    assert any(c[0] == "srem" and "core_gone" in c for c in calls)
