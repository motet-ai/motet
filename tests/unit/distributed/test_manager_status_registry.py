"""
Motet - ManagerStatusRegistry unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Tests ManagerStatusRegistry publish and list against the
    per-tenant ``{tenant}:manager:registered`` sets, including manager_id values
    that contain colons.

Dependencies:
    - pytest
    - unittest.mock

Usage:
    pytest tests/unit/distributed/test_manager_status_registry.py
"""

from __future__ import annotations

import json
from typing import Any, Dict
from unittest.mock import MagicMock, patch

from motet.core.distributed.manager_status import ManagerStatus, ManagerStatusRegistry, ManagerType


class _RecordingPipeline:
    """Minimal redis-py pipeline that executes queued HGETALLs against the mock."""

    def __init__(self, redis):
        self._redis = redis
        self._keys = []

    def hgetall(self, key):
        self._keys.append(key)
        return self

    def execute(self, raise_on_error=True):
        return [self._redis.hgetall(key) for key in self._keys]


def _status_hash(status: ManagerStatus) -> Dict[str, Any]:
    return {
        k: json.dumps(v) if isinstance(v, (dict, list)) else str(v)
        for k, v in status.to_dict().items()
    }


def _registry() -> ManagerStatusRegistry:
    reg = ManagerStatusRegistry.__new__(ManagerStatusRegistry)
    reg.STATUS_TTL = ManagerStatusRegistry.STATUS_TTL
    reg.redis = MagicMock()
    reg.redis.smembers.return_value = set()
    reg.redis.hgetall.return_value = {}
    reg.redis.keys = MagicMock(return_value=[])
    reg.redis.pipeline = lambda transaction=False: _RecordingPipeline(reg.redis)
    return reg


def test_get_all_statuses_reads_membership_set_not_keys() -> None:
    """Listing uses SMEMBERS of full status keys; manager_id may contain ':'."""
    reg = _registry()
    key = "acme:manager:my:complex:manager:id:status:local_inference"
    sample = ManagerStatus(
        worker_id="bootstrap-worker",
        manager_type=ManagerType.LOCAL_INFERENCE,
        status="running",
        last_update=1.0,
        manager_id="my:complex:manager:id",
    )
    reg.redis.smembers.return_value = {key.encode()}
    reg.redis.hgetall.return_value = _status_hash(sample)

    with patch("motet.core.tenancy.tenant_projection.fleet_tenant_ids", return_value=["acme"]):
        rows = ManagerStatusRegistry.get_all_statuses(reg)

    reg.redis.smembers.assert_called_once_with("acme:manager:registered")
    reg.redis.keys.assert_not_called()
    assert len(rows) == 1
    assert rows[0].manager_id == "my:complex:manager:id"
    assert rows[0].manager_type == ManagerType.LOCAL_INFERENCE


def test_get_all_statuses_skips_missing_hashes() -> None:
    """Expired TTL leaves set members; empty hashes are dropped."""
    reg = _registry()
    live_key = "platform:manager:li-local-default:status:local_inference"
    ghost_key = "platform:manager:expired:status:local_inference"
    sample = ManagerStatus(
        worker_id="local-inference",
        manager_type=ManagerType.LOCAL_INFERENCE,
        status="running",
        last_update=1.0,
        manager_id="li-local-default",
    )

    def _hgetall(key):
        if key == live_key:
            return _status_hash(sample)
        return {}

    reg.redis.smembers.side_effect = lambda key: {live_key, ghost_key} if key == "platform:manager:registered" else set()
    reg.redis.hgetall.side_effect = _hgetall

    # Every tenant's: the platform tenant first, then the tenant index.
    rows = ManagerStatusRegistry.get_all_statuses(reg)

    assert [row.manager_id for row in rows] == ["li-local-default"]
    reg.redis.srem.assert_called_once_with("platform:manager:registered", ghost_key)
    reg.redis.keys.assert_not_called()


def _two_tenants(reg: ManagerStatusRegistry) -> Dict[str, str]:
    """acme and globex each with one registered manager; the key of each by tenant."""
    keys = {t: f"{t}:manager:li-tenant-{t}:status:local_inference" for t in ("acme", "globex")}
    reg.redis.smembers.side_effect = lambda key: {keys[key.split(":")[0]]} if key.split(":")[0] in keys else set()
    reg.redis.hgetall.side_effect = lambda key: _status_hash(ManagerStatus(
        worker_id=f"manager_{key.split(':')[0]}", manager_type=ManagerType.LOCAL_INFERENCE, status="running", last_update=1.0,
        manager_id=f"li-tenant-{key.split(':')[0]}"))
    return keys


def test_get_all_statuses_reads_each_tenants_hashes_in_its_own_pipeline(monkeypatch) -> None:
    """Two tenants with a manager each: no pipeline holds both tenants' keys."""
    reg = _registry()
    _two_tenants(reg)
    pipelines = []

    def _pipeline(transaction=False):
        pipelines.append(_RecordingPipeline(reg.redis))
        return pipelines[-1]

    reg.redis.pipeline = _pipeline
    # Each tenant on a Valkey of its own, as on a stack where the map names them.
    monkeypatch.setattr("motet.core.distributed.plane_router.plane_url", lambda plane: f"valkey://{plane.tenant_id}")
    with patch("motet.core.tenancy.tenant_projection.fleet_tenant_ids", return_value=["platform", "acme", "globex"]):
        rows = ManagerStatusRegistry.get_all_statuses(reg)

    assert sorted(row.manager_id for row in rows) == ["li-tenant-acme", "li-tenant-globex"]
    assert sorted(p._keys for p in pipelines) == [["acme:manager:li-tenant-acme:status:local_inference"],
                                                  ["globex:manager:li-tenant-globex:status:local_inference"]]


def test_get_all_statuses_of_named_tenants_reads_only_theirs() -> None:
    reg = _registry()
    _two_tenants(reg)
    with patch("motet.core.tenancy.tenant_projection.fleet_tenant_ids", return_value=["platform", "acme", "globex"]):
        rows = ManagerStatusRegistry.get_all_statuses(reg, ["acme"])
        none = ManagerStatusRegistry.get_all_statuses(reg, [])

    assert [row.manager_id for row in rows] == ["li-tenant-acme"] and none == []
    assert [call.args[0] for call in reg.redis.smembers.call_args_list] == ["acme:manager:registered"]


def test_statuses_come_with_the_tenant_whose_manager_each_is() -> None:
    reg = _registry()
    _two_tenants(reg)
    with patch("motet.core.tenancy.tenant_projection.fleet_tenant_ids", return_value=["platform", "acme", "globex"]):
        pairs = ManagerStatusRegistry.get_statuses_by_tenant(reg)

    assert sorted((tenant, status.manager_id) for tenant, status in pairs) == [
        ("acme", "li-tenant-acme"), ("globex", "li-tenant-globex")]


def test_publish_status_keys_redis_by_manager_id_not_worker_id() -> None:
    """ADR-0105 §R3 regression: two managers sharing the same observability
    ``worker_id`` (e.g. both deployments named the service ``local-inference``)
    must occupy DISTINCT Redis status keys, otherwise their heartbeats
    overwrite each other and the FE shows rows flickering on/off.
    """
    reg = _registry()

    # Two siblings with identical worker_id but different manager_id.
    ManagerStatusRegistry.publish_status(
        reg,
        worker_id="local-inference",
        manager_type=ManagerType.LOCAL_INFERENCE,
        status="running",
        manager_id="li-local-default",
    )
    ManagerStatusRegistry.publish_status(
        reg,
        worker_id="local-inference",
        manager_type=ManagerType.LOCAL_INFERENCE,
        status="running",
        manager_id="li-cloud-tenant-acme",
        tenant_id="acme",
    )

    keys_written = [call.args[0] for call in reg.redis.hset.call_args_list]
    assert keys_written == [
        "platform:manager:li-local-default:status:local_inference",
        "acme:manager:li-cloud-tenant-acme:status:local_inference",
    ], (
        "publish_status must key by manager_id; otherwise siblings sharing a "
        "worker_id observability tag overwrite each other in Redis."
    )
    sadd_calls = [call.args for call in reg.redis.sadd.call_args_list]
    assert sadd_calls == [("platform:manager:registered", keys_written[0]), ("acme:manager:registered", keys_written[1])]


def test_manager_status_defaults_for_identity_fields() -> None:
    """``manager_id`` and ``served_workers`` have safe defaults: a publisher
    that names neither still publishes a readable status.
    """
    status = ManagerStatus(
        worker_id="core_worker1",
        manager_type=ManagerType.LOCAL_INFERENCE,
        status="running",
        last_update=1.0,
    )

    assert status.manager_id == ""
    assert status.served_workers == []


def test_publish_status_synthesizes_manager_identity_when_omitted() -> None:
    """ADR-0105 §R3 back-compat — when the legacy in-worker publisher calls
    ``publish_status`` without the new ``manager_id`` / ``served_workers``
    args, the registry synthesizes ``manager_id`` from worker_id+type and
    leaves ``served_workers`` empty (the API computes the served set from
    worker bindings, ADR-0153). Once M1 + M4 land, real publishers pass these
    explicitly and the synthesis is bypassed.
    """
    reg = _registry()
    reg._get_redis_key = MagicMock(return_value="key")

    ManagerStatusRegistry.publish_status(
        reg,
        worker_id="core_worker1",
        manager_type=ManagerType.LOCAL_INFERENCE,
        status="running",
    )

    assert reg.redis.hset.called
    mapping = reg.redis.hset.call_args.kwargs["mapping"]
    assert mapping["manager_id"] == "local_inference-core_worker1"
    reg.redis.sadd.assert_called_once_with("platform:manager:registered", "key")
    assert json.loads(mapping["served_workers"]) == []


def test_publish_status_honors_explicit_manager_identity() -> None:
    """When a manager publishes, its manager id and served-workers list
    flow through unchanged.
    """
    reg = _registry()
    reg._get_redis_key = MagicMock(return_value="key")

    ManagerStatusRegistry.publish_status(
        reg,
        worker_id="bootstrap-worker",
        manager_type=ManagerType.LOCAL_INFERENCE,
        status="running",
        manager_id="li-cloud-tenant-acme",
        served_workers=["core_worker1", "core_worker2"],
    )

    mapping = reg.redis.hset.call_args.kwargs["mapping"]
    assert mapping["manager_id"] == "li-cloud-tenant-acme"
    assert json.loads(mapping["served_workers"]) == ["core_worker1", "core_worker2"]
    reg.redis.sadd.assert_called_once_with("platform:manager:registered", "key")
