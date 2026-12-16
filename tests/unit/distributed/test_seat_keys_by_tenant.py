"""
Motet - A tenant's seat's keys carry its tenant (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-18

Description:
    A tenant's seat registers, joins its sets and listens under its tenant
    (``{tenant}:worker:registration:{id}``, ``{tenant}:worker:ready``,
    ``{tenant}:worker.{id}``); a blank-pool or platform worker
    keeps the unprefixed names. A sender names another worker's keys from
    the roster group it read the worker from, else from where its
    registration is. A claimed blank moves its rows and its unread commands
    under the tenant.

Dependencies:
    - motet.core.distributed.tenant_keys: seat_scope, seat_key, worker_stream_name, parse_worker_stream
    - motet.core.distributed.worker_readiness: the service, worker_scope, worker_stream_for
    - motet.core.workers.taskiq_app: autoclaim_lock_key, move_listen_stream, retire_blank_stream
    - tests.fixtures.memory_redis: the keyspace

Usage:
    pytest tests/unit/distributed/test_seat_keys_by_tenant.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.distributed import worker_readiness as wr
from motet.core.distributed.tenant_keys import parse_worker_stream, seat_key, seat_scope, worker_stream_name
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


def test_a_seats_scope_is_its_product_tenant_and_nothing_else() -> None:
    assert seat_scope("Acme") == "acme"
    for platform_side in (None, "", "platform", "unassigned"):
        assert seat_scope(platform_side) == ""
    assert seat_key("acme", "worker:ready") == "acme:worker:ready"
    assert seat_key("unassigned", "worker:ready") == "worker:ready"
    assert worker_stream_name("acme", "core_1") == "acme:worker.core_1"
    assert worker_stream_name("platform", "platform") == "worker.platform"


def test_a_worker_stream_names_its_tenant_and_suffix() -> None:
    assert parse_worker_stream("acme:worker.core_1") == ("acme", "core_1")
    assert parse_worker_stream("worker.platform:wake") == ("", "platform:wake")
    assert parse_worker_stream("acme:task:t1:response") is None
    assert parse_worker_stream("command_processing") is None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """A fleet process (the platform) over one MemoryRedis, with the seat registry's tenants settable."""
    redis = MemoryRedis()
    records: Dict[str, str] = {}

    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr(wr, "get_sync_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr("motet.core.distributed.worker_tenancy._record_tenants",
                        lambda ids, store=None: {w: records[w] for w in ids if w in records})
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: True)
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "platform")
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "platform_a")
    monkeypatch.setattr(wr, "_SEAT_STATE", {"reader": None, "own_worker_id": None, "fleet": None})
    svc = wr.WorkerReadinessService()
    svc.redis_client = redis
    monkeypatch.setattr(svc, "_roster_changed", lambda: None)
    return {"redis": redis, "records": records, "svc": svc}


def _register(world: Dict[str, Any], worker_id: str, tenant: str) -> None:
    world["svc"].register_worker(worker_id, serves=["core"], implements=["core"], skip_stale_cleanup=True,
                                 tenant_id=tenant)


def test_a_tenants_seat_registers_under_its_tenant_and_a_blank_unprefixed(world: Dict[str, Any]) -> None:
    redis, svc = world["redis"], world["svc"]
    _register(world, "core_acme_1", "acme")
    _register(world, "core_blank_1", "unassigned")
    assert redis.exists("acme:worker:registration:core_acme_1")
    assert redis.sismember("acme:worker:registered", "core_acme_1")
    assert redis.exists("worker:registration:core_blank_1") and redis.sismember("worker:registered", "core_blank_1")
    redis.sadd("motet:tenant:index", "acme")
    assert sorted(svc.get_all_workers()) == ["core_acme_1", "core_blank_1"]


def test_a_tenant_that_fell_asleep_mid_listing_runs_no_worker(world: Dict[str, Any],
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    redis, svc = world["redis"], world["svc"]
    _register(world, "core_acme_1", "acme")
    _register(world, "core_blank_1", "unassigned")
    redis.sadd("motet:tenant:index", "acme", "globex")
    real = redis.smembers

    def smembers(key: str) -> Any:
        if str(key).startswith("globex:"):
            raise RuntimeError("ASLEEP tenant 'globex''s Valkey is asleep")
        return real(key)

    monkeypatch.setattr(redis, "smembers", smembers)
    assert sorted(svc.get_all_workers()) == ["core_acme_1", "core_blank_1"]
    assert "globex" not in "".join(svc.get_ready_workers())  # the ready listing skips it the same way


def test_one_tenants_listing_reads_its_scope_and_the_unprefixed_one_and_no_other_tenants(
        world: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """A seat start lists its tenant's workers and the platform's: two scopes, however many tenants are awake."""
    redis, svc = world["redis"], world["svc"]
    _register(world, "core_acme_1", "acme")
    _register(world, "core_globex_1", "globex")
    _register(world, "core_blank_1", "unassigned")
    _register(world, "platform_a", "platform")
    redis.sadd("motet:tenant:index", "acme", "globex")
    redis.sadd("acme:worker:ready", "core_acme_1")
    redis.sadd("globex:worker:ready", "core_globex_1")
    redis.sadd("worker:ready", "platform_a")
    listed: List[str] = []
    real = redis.smembers

    def smembers(key: str) -> Any:
        listed.append(str(key))
        return real(key)

    monkeypatch.setattr(redis, "smembers", smembers)

    assert svc.tenant_scopes("acme") == ["", "acme"]
    assert sorted(svc.get_tenant_workers("acme")) == ["core_acme_1", "core_blank_1", "platform_a"]
    assert sorted(svc.get_tenant_ready_workers("acme")) == ["core_acme_1", "platform_a"]
    # Neither listing read globex's sets, and neither read the tenant index to find the fleet's scopes.
    assert listed == ["worker:registered", "acme:worker:registered", "worker:ready", "acme:worker:ready"]
    # The rows are the fleet listing's rows for those two scopes.
    fleet = svc.get_all_workers()
    assert {w: fleet[w] for w in ("core_acme_1", "core_blank_1", "platform_a")} == svc.get_tenant_workers("acme")
    # The platform's own tenant, and no tenant, are the unprefixed scope alone.
    assert svc.tenant_scopes("platform") == [""] and svc.tenant_scopes(None) == [""]


def test_one_tenants_listing_leaves_out_a_sleeping_tenant_unless_this_is_its_work(
        world: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """As the fleet's listing does: a sleeping tenant runs no worker, and a read of it that is not its work is not made."""
    from motet.core.distributed import tenant_valkey_sleep as sleep

    svc = world["svc"]
    _register(world, "core_acme_1", "acme")
    _register(world, "platform_a", "platform")
    monkeypatch.setattr(sleep, "asleep_tenants", lambda **_k: frozenset({"acme"}))
    assert svc.tenant_scopes("acme") == [""] and sorted(svc.get_tenant_workers("acme")) == ["platform_a"]
    with sleep.waking("acme"):
        assert svc.tenant_scopes("acme") == ["", "acme"]
        assert sorted(svc.get_tenant_workers("acme")) == ["core_acme_1", "platform_a"]


def test_a_worker_routing_trusts_for_a_tenant_is_in_that_tenants_listing(world: Dict[str, Any]) -> None:
    """A row is trusted for the tenant it names, and is kept under that tenant: the one-tenant listing misses none."""
    from motet.core.distributed.worker_tenancy import routing_tenants

    redis, svc = world["redis"], world["svc"]
    _register(world, "core_acme_1", "acme")
    _register(world, "core_acme_2", "acme")
    _register(world, "core_globex_1", "globex")
    redis.sadd("motet:tenant:index", "acme", "globex")
    world["records"].update({"core_acme_1": "acme", "core_globex_1": "globex"})
    fleet = svc.get_all_workers()
    trusted = routing_tenants({wid: info.assigned_tenant_id for wid, info in fleet.items()})
    for tenant in ("acme", "globex"):
        of_tenant = {wid for wid, name in trusted.items() if name == tenant}
        assert of_tenant and of_tenant <= set(svc.get_tenant_workers(tenant))


def test_a_sender_finds_a_seat_where_its_registration_is(world: Dict[str, Any]) -> None:
    _register(world, "core_acme_1", "acme")
    _register(world, "core_blank_1", "unassigned")
    world["records"].update({"core_acme_1": "acme", "core_blank_1": "acme"})  # recorded before the claim
    assert wr.worker_scope("core_acme_1") == "acme"
    assert wr.worker_stream_for("core_acme_1") == "acme:worker.core_acme_1"
    # A blank the platform has recorded for a tenant listens unprefixed until its claim moves it.
    assert wr.worker_stream_for("core_blank_1", "acme") == "worker.core_blank_1"
    assert wr.worker_stream_for("platform") == "worker.platform"
    # No row anywhere: the tenant it is recorded for.
    world["records"]["core_gone"] = "acme"
    assert wr.worker_scope("core_gone") == "acme"


def test_a_seat_reaches_only_its_own_tenants_seats(world: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: False)
    monkeypatch.setattr("motet.core.workers.worker_assignment.roster_tenant", lambda: "acme")
    assert wr.worker_stream_for("core_acme_2") == "acme:worker.core_acme_2"
    assert wr.worker_stream_for("platform") == "worker.platform"


def test_a_routed_worker_takes_its_roster_groups_tenant_with_no_read(world: Dict[str, Any],
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    reader = SimpleNamespace(group_of=lambda worker_id: {"core_acme_1": "acme", "platform_b": "_platform"}.get(worker_id))
    monkeypatch.setitem(wr._SEAT_STATE, "reader", reader)
    monkeypatch.setattr(world["redis"], "exists", lambda *_k: pytest.fail("a routed worker needs no read"))
    assert wr.worker_scope("core_acme_1") == "acme"
    assert wr.worker_scope("platform_b") == ""


def test_a_claimed_blank_moves_its_rows_and_sets_under_its_tenant(world: Dict[str, Any]) -> None:
    redis, svc = world["redis"], world["svc"]
    _register(world, "core_blank_1", "unassigned")
    redis.sadd("worker:ready", "core_blank_1")
    redis.set("worker:tools:core_blank_1", "[]")
    redis.hset("worker:utilization:core_blank_1", mapping={"overall_health_score": "1.0"})
    redis.sadd("worker:metrics:index", "core_blank_1:motet_model_latency_seconds", "platform_a:motet_model_latency_seconds")
    assert svc.move_to_tenant("core_blank_1", "acme") is True
    assert redis.hgetall("acme:worker:registration:core_blank_1")["assigned_tenant_id"] == "acme"
    assert redis.sismember("acme:worker:ready", "core_blank_1") and redis.sismember("acme:worker:registered", "core_blank_1")
    assert redis.get("acme:worker:tools:core_blank_1") == "[]"
    assert redis.hgetall("acme:worker:utilization:core_blank_1") == {"overall_health_score": "1.0"}
    for gone in ("worker:registration:core_blank_1", "worker:tools:core_blank_1", "worker:utilization:core_blank_1"):
        assert not redis.exists(gone)
    # Its index member goes when its sample expires (the metrics read drops it), not at the claim.
    assert "core_blank_1:motet_model_latency_seconds" in redis.smembers("worker:metrics:index")
    assert not redis.sismember("worker:ready", "core_blank_1") and not redis.sismember("worker:registered", "core_blank_1")
    with pytest.raises(ValueError):
        svc.move_to_tenant("core_blank_1", "platform")


def test_a_claimed_blank_carries_over_what_its_stream_held_unread(world: Dict[str, Any], monkeypatch) -> None:
    from motet.core.workers import taskiq_app

    redis = world["redis"]
    monkeypatch.setattr(taskiq_app, "broker", SimpleNamespace(queue_name="worker.core_blank_1"))
    redis.xgroup_create("worker.core_blank_1", "motet", id="0", mkstream=True)
    redis.xadd("worker.core_blank_1", {"data": "claim"})
    redis.xreadgroup("motet", "c", {"worker.core_blank_1": ">"})  # the claim, delivered
    redis.xadd("worker.core_blank_1", {"data": "sent before the move"})
    steps: List[str] = []

    moved = taskiq_app.move_listen_stream(
        "core_blank_1", "acme", then=lambda: steps.append(taskiq_app.broker.queue_name))

    assert steps == ["acme:worker.core_blank_1"]  # listening on the tenant stream before the rows move
    assert moved == {"stream": "acme:worker.core_blank_1", "moved": 1}
    assert [f["data"] for _id, f in redis.xrange("acme:worker.core_blank_1")] == ["sent before the move"]
    assert [f["data"] for _id, f in redis.xrange("worker.core_blank_1")] == ["claim"]


def test_the_platform_retires_a_claimed_blanks_stream_and_moves_what_arrived_late(world: Dict[str, Any]) -> None:
    from motet.core.workers import taskiq_app

    redis = world["redis"]
    redis.xgroup_create("worker.core_blank_1", "motet", id="0", mkstream=True)
    redis.xadd("worker.core_blank_1", {"data": "claim"})
    redis.xreadgroup("motet", "c", {"worker.core_blank_1": ">"})  # the claim, delivered
    redis.xadd("worker.core_blank_1", {"data": "sent after the seat moved"})

    retired = taskiq_app.retire_blank_stream("core_blank_1", "acme")

    assert retired == {"stream": "acme:worker.core_blank_1", "moved": 1}
    assert [f["data"] for _id, f in redis.xrange("acme:worker.core_blank_1")] == ["sent after the seat moved"]
    assert not redis.exists("worker.core_blank_1")


def test_a_streams_reclaim_lock_is_under_its_tenant() -> None:
    from motet.core.workers.taskiq_app import autoclaim_lock_key

    assert autoclaim_lock_key("motet", "acme:worker.core_1") == "acme:autoclaim:motet:worker.core_1"
    assert autoclaim_lock_key("motet", b"worker.platform") == "autoclaim:motet:worker.platform"
