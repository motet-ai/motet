"""
Motet - Worker heartbeat writes only its own fields (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    A heartbeat, and every other updater of a worker's roster row, writes
    only the fields it owns: a claim that sets the row's
    ``assigned_tenant_id`` between an updater's read and its write keeps its
    value.

Dependencies:
    - motet.core.distributed.worker_readiness: WorkerReadinessService.worker_heartbeat and the row updaters
    - tests.fixtures.memory_redis: the row

Usage:
    pytest tests/unit/distributed/test_worker_heartbeat_fields.py -q
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from motet.core.distributed import worker_readiness as wr
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


def test_a_claim_between_the_heartbeats_read_and_write_survives(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    service = wr.WorkerReadinessService.__new__(wr.WorkerReadinessService)
    service.WORKERS_KEY_PREFIX = "worker:registration:"
    service.READY_WORKERS_SET = "worker:ready"
    service.WORKER_HEARTBEAT_TTL = 120
    key = f"{service.WORKERS_KEY_PREFIX}core_1234abcd"
    redis.hset(key, mapping={"worker_id": "core_1234abcd", "assigned_tenant_id": "unassigned", "state": "ready",
                             "max_concurrency": "100", "last_heartbeat": "1.0"})

    def _read_then_claim(_client: str, read_key: str, format_type: str = "hash") -> dict:
        row = dict(redis.hgetall(read_key))
        redis.hset(read_key, mapping={"assigned_tenant_id": "wb-020"})  # the claim lands after the read
        return row

    monkeypatch.setattr("motet.core.distributed.redis_manager.retrieve_structured_data_sync", _read_then_claim)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_redis_manager",
                        lambda: SimpleNamespace(health_check_sync=lambda *_a: True, get_sync_client=lambda *_a, **_k: redis))
    monkeypatch.setattr(service, "_read_active_commands", lambda *_a: 0, raising=False)
    monkeypatch.setattr(service, "_mark_registered", lambda *_a: None, raising=False)

    assert service.worker_heartbeat("core_1234abcd") is True
    row = redis.hgetall(key)
    assert row["assigned_tenant_id"] == "wb-020"
    assert float(row["last_heartbeat"]) > 1.0 and row["state"] == "ready"


def _service_on(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> "wr.WorkerReadinessService":
    service = wr.WorkerReadinessService.__new__(wr.WorkerReadinessService)
    service.WORKERS_KEY_PREFIX = "worker:registration:"
    service.READY_WORKERS_SET = "worker:ready"
    service.WORKER_HEARTBEAT_TTL = 120
    service.redis_client = redis
    for name in ("_mark_registered", "_own_row_changed", "_roster_changed", "_store_worker_tools"):
        monkeypatch.setattr(service, name, lambda *_a, **_k: None, raising=False)

    def _store(_client: str, key: str, data: dict, format_type: str = "hash") -> None:
        redis.hset(key, mapping={k: str(v) for k, v in data.items()})

    monkeypatch.setattr("motet.core.distributed.redis_manager.store_structured_data_sync", _store)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    return service


@pytest.mark.parametrize(
    "update",
    [
        lambda s: s.update_worker_state("core_1234abcd", wr.WorkerState.ACCEPTING),
        lambda s: s.update_worker_tools("core_1234abcd", [], tool_count=63, mcp_tool_count=4),
        lambda s: s.update_worker_capacity("core_1234abcd", 50),
        lambda s: s.update_worker_local_inference_manager_binding("core_1234abcd", "local-inference-default"),
        lambda s: s.update_worker_lifecycle_stamp("core_1234abcd", lifecycle_backend="firecracker", lifecycle_slot=3),
    ],
    ids=["state", "tools", "capacity", "local_inference_binding", "lifecycle_stamp"],
)
def test_a_claim_between_an_updaters_read_and_write_survives(update, monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    service = _service_on(redis, monkeypatch)
    key = f"{service.WORKERS_KEY_PREFIX}core_1234abcd"
    info = wr.WorkerInfo(
        worker_id="core_1234abcd", state=wr.WorkerState.READY, serves=['core', 'mcp'], implements=['core', 'mcp', 'runtime'],
        last_heartbeat=1.0, warmup_completed=True, assigned_tenant_id="unassigned", max_concurrency=100,
    )
    redis.hset(key, mapping={k: str(v) for k, v in info.to_dict().items()})

    def _read_then_claim(_worker_id: str) -> "wr.WorkerInfo":
        read = info.model_copy()
        redis.hset(key, mapping={"assigned_tenant_id": "wb-020"})  # the claim lands after the read
        return read

    monkeypatch.setattr(service, "_locate", lambda worker_id, tenant_id=None: ("", _read_then_claim(worker_id)))

    update(service)
    assert redis.hgetall(key)["assigned_tenant_id"] == "wb-020"
