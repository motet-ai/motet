"""
Motet - The routing client sends each call to its plane's Valkey (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Two in-memory Valkeys, the platform's and a tenant Valkey, behind one
    ``RoutingClient`` in strict mode: a command round trip (wake keys,
    the outcome, the cancel registry), a tenant projection, a roster
    publish, a vault fill and invalidation and a scan across tenants each
    run end to end, and every key they wrote is on its plane's Valkey.
    Every unit of work that spans planes is refused (``CrossPlaneOperation``):
    one command, a pipeline, MULTI/EXEC, a script, a SCAN pattern. A stack
    whose planes share one URL gets plain clients and one pool. The Taskiq
    kick picks the instance of the stream it adds to.

Dependencies:
    - motet.core.distributed.plane_router: the client under test
    - tests.fixtures.memory_redis: the two Valkeys

Usage:
    pytest tests/unit/distributed/test_plane_router.py -q
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any, Dict, Tuple

import pytest

from motet.core.distributed.plane_router import CrossPlaneOperation, RoutingClient, UnroutableCommand, call_planes
from motet.core.valkey_gateway.planes import PLATFORM, TENANT, Plane, pattern_plane, plane_of
from tests.fixtures.memory_redis import MemoryRedis, mark_records_whole, pin_redis_manager

pytestmark = pytest.mark.unit

PLATFORM_URL, TENANT_URL = "redis://platform:6379/0", "redis://tenant-valkey:6379/0"


def _router(platform: Any, tenant: Any, *, strict: bool = True) -> RoutingClient:
    return RoutingClient(platform, lambda url: tenant, is_async=False, platform_url=PLATFORM_URL,
                         url_for_tenant=lambda _tenant_id: TENANT_URL, strict=strict)


@pytest.fixture
def planes(monkeypatch) -> Tuple[MemoryRedis, MemoryRedis, RoutingClient]:
    platform, tenant = MemoryRedis(), MemoryRedis()
    routed = _router(platform, tenant)
    pin_redis_manager(monkeypatch, routed)
    mark_records_whole(routed)
    return platform, tenant, routed


def _assert_on_their_planes(platform: MemoryRedis, tenant: MemoryRedis) -> None:
    for key in platform.scan_iter("*"):
        assert plane_of(key).name == PLATFORM, f"{key} is on the platform's Valkey"
    for key in tenant.scan_iter("*"):
        assert plane_of(key).name == TENANT, f"{key} is on the tenant Valkey"


ACME, GLOBEX, PLAT = Plane(TENANT, "acme"), Plane(TENANT, "globex"), Plane(PLATFORM)


def test_what_a_call_touches_is_the_line_redis_py_would_send() -> None:
    assert call_planes("hset", ("acme:mem:m1", "f", "v"), {}) == ("keyed", [ACME])
    assert call_planes("hset", ("acme:mem:m1",), {"mapping": {"f": "v"}}) == ("keyed", [ACME])
    assert call_planes("delete", ("acme:mem:a", "motet:seats:b"), {}) == ("keyed", [ACME, PLAT])
    assert call_planes("mget", (["acme:mem:a", "acme:mem:b"],), {}) == ("keyed", [ACME, ACME])
    assert call_planes("eval", ("return 1", 2, "acme:mem:a", "motet:seats:b", "arg"), {}) == ("keyed", [ACME, PLAT])
    assert call_planes("xreadgroup", ("g", "c", {"acme:worker.core_1": ">"}), {}) == ("keyed", [ACME])
    assert call_planes("xautoclaim", (), {"name": "acme:worker.core_1", "groupname": "g", "consumername": "c",
                                          "min_idle_time": 1}) == ("keyed", [ACME])
    assert call_planes("ping", (), {}) == ("keyless", [])
    assert call_planes("publish", ("acme:events:channel", "x"), {}) == ("channel", [ACME])
    assert call_planes("scan_iter", (), {"match": "acme:mem:*"}) == ("pattern", [ACME])
    assert call_planes("script_load", ("return 1",), {}) == ("every", [])
    assert call_planes("xpending_range", ("acme:worker.core_1", "g"), {"min": "-", "max": "+", "count": 5}) == (
        "keyed", [ACME])
    for scan in ("hscan_iter", "sscan_iter", "zscan_iter"):
        assert call_planes(scan, ("acme:mem:a",), {"match": "x*"}) == ("keyed", [ACME])
    assert call_planes("bitfield_ro", ("acme:mem:a", "u8", 0), {}) == ("keyed", [ACME])
    assert call_planes("memory_usage", ("acme:mem:a",), {}) == ("keyed", [ACME])
    assert call_planes("xinfo_stream", ("acme:worker.core_1",), {}) == ("keyed", [ACME])


@pytest.mark.parametrize("name,args,kwargs,planes", [
    # Read-only command variants (their names keep the underscore).
    ("eval_ro", ("return 1", 1, "acme:mem:a"), {}, [ACME]),
    ("evalsha_ro", ("abc", 1, "acme:mem:a"), {}, [ACME]),
    ("fcall_ro", ("f", 1, "acme:mem:a"), {}, [ACME]),
    ("sort_ro", ("acme:mem:a",), {}, [ACME]),
    ("georadius_ro" if hasattr(__import__("redis").Redis, "georadius_ro") else "georadius",
     ("acme:mem:a", 1, 2, 3), {}, [ACME]),
    # Keys carried by keyword arguments.
    ("blpop", ("acme:mem:a",), {"timeout": 5}, [ACME]),
    ("blpop", (["acme:mem:a", "motet:seats:b"],), {"timeout": 5}, [ACME, PLAT]),
    ("bzpopmin", (["acme:mem:a"],), {"timeout": 1}, [ACME]),
    ("copy", ("acme:mem:a",), {"destination": "motet:seats:b"}, [ACME, PLAT]),
    ("sort", ("acme:mem:a",), {"store": "motet:seats:b"}, [ACME, PLAT]),
    ("georadius", ("acme:mem:a", 1, 2, 3), {"store": "motet:seats:b"}, [ACME, PLAT]),
    ("migrate", ("h", 6379, ["acme:mem:a", "motet:seats:b"], 0, 1000), {}, [ACME, PLAT]),
    ("spublish", (), {"shard_channel": "acme:events:channel", "message": "x"}, [ACME]),
    # Multi-key commands with and without a destination.
    ("zunion", (["acme:mem:a", "motet:seats:b"],), {}, [ACME, PLAT]),
    ("zinter", (["acme:mem:a", "acme:mem:b"],), {}, [ACME, ACME]),
    ("zdiff", (["acme:mem:a", "acme:mem:b"],), {}, [ACME, ACME]),
    ("zunionstore", (), {"dest": "acme:mem:c", "keys": ["acme:mem:a", "motet:seats:b"]}, [ACME, ACME, PLAT]),
    ("zinterstore", ("acme:mem:c", {"acme:mem:a": 1, "acme:mem:b": 2}), {}, [ACME, ACME, ACME]),
])
def test_every_key_a_call_names_is_read(name: str, args: Any, kwargs: Dict[str, Any], planes: list) -> None:
    kind, found = call_planes(name, args, kwargs)
    assert kind in ("keyed", "channel") and found == planes


def test_a_call_whose_keys_cannot_be_read_is_refused_not_sent_to_the_platform() -> None:
    with pytest.raises(UnroutableCommand):
        call_planes("json", (), {})
    with pytest.raises(AttributeError):
        _router(MemoryRedis(), MemoryRedis()).no_such_command("acme:mem:a")


def test_a_large_value_is_not_read_as_a_key() -> None:
    started = time.perf_counter()
    assert call_planes("xadd", ("acme:worker.core_1", {"data": b"x" * 1_000_000}), {}) == ("keyed", [ACME])
    assert call_planes("set", ("acme:mem:a", b"x" * 1_000_000), {}) == ("keyed", [ACME])
    assert time.perf_counter() - started < 0.01


def test_a_wake_blpop_reads_both_of_its_keys(planes) -> None:
    _platform, tenant, routed = planes
    tenant.rpush("acme:wake:{w}:result", "result")
    assert routed.blpop(["acme:wake:{w}:cancel", "acme:wake:{w}:result"], timeout=1) is not None
    with pytest.raises(CrossPlaneOperation):
        routed.blpop(["acme:wake:{w}:cancel", "motet:seats:b"], timeout=1)


def test_a_scan_pattern_names_one_plane_or_is_refused() -> None:
    assert pattern_plane("acme:mem:*") == Plane(TENANT, "acme")
    assert pattern_plane("motet:seats:rec:*") == Plane(PLATFORM)
    assert pattern_plane("worker.*") == Plane(PLATFORM)
    for spanning in ("*", "*:mem:*", "ac*"):
        with pytest.raises(CrossPlaneOperation):
            pattern_plane(spanning)


def test_each_call_runs_on_its_planes_valkey(planes) -> None:
    platform, tenant, routed = planes
    routed.hset("acme:mem:m1", "text", "x")
    routed.sadd("motet:tenant:index", "acme")
    assert tenant.hget("acme:mem:m1", "text") == "x" and not platform.exists("acme:mem:m1")
    assert platform.smembers("motet:tenant:index") == {"acme"} and not tenant.exists("motet:tenant:index")
    pipe = routed.pipeline()
    pipe.set("acme:mem:k1", "1").expire("acme:mem:k1", 60)
    assert pipe.execute() == [True, True]
    assert tenant.get("acme:mem:k1") == "1"


@pytest.mark.parametrize("unit", ["command", "pipeline", "transaction", "script", "pattern"])
def test_a_unit_of_work_spanning_planes_is_refused(planes, unit: str) -> None:
    _platform, _tenant, routed = planes
    with pytest.raises(CrossPlaneOperation):
        if unit == "command":
            routed.delete("acme:mem:a", "motet:seats:b")
        elif unit == "pipeline":
            routed.pipeline(transaction=False).set("acme:mem:a", "1").set("motet:seats:b", "1")
        elif unit == "transaction":
            pipe = routed.pipeline()
            pipe.multi()
            pipe.set("acme:mem:a", "1").set("motet:seats:b", "1")
        elif unit == "script":
            routed.eval("return 1", 2, "acme:mem:a", "motet:seats:b")
        else:
            list(routed.scan_iter(match="*:mem:*"))


def test_one_instance_spans_planes_only_outside_strict_mode() -> None:
    one = MemoryRedis()
    loose = _router(one, one, strict=False)
    loose.router.url_of = lambda plane: PLATFORM_URL  # both planes on one Valkey
    loose.pipeline(transaction=False).set("acme:mem:a", "1").set("motet:seats:b", "1").execute()
    strict = _router(one, one, strict=True)
    strict.router.url_of = lambda plane: PLATFORM_URL
    with pytest.raises(CrossPlaneOperation):
        strict.pipeline(transaction=False).set("acme:mem:a", "1").set("motet:seats:b", "1")


def test_a_command_round_trip_keeps_to_its_tenants_valkey(planes) -> None:
    from motet.core.distributed import task_control as tc

    platform, tenant, routed = planes
    tc.register_command_waiter("task-1", "waiter-1", tenant_id="acme")
    tc.signal_command_result("waiter-1", "acme")
    assert tc.wait_for_command_outcome("task-1", "waiter-1", timeout_seconds=1, tenant_id="acme").outcome == "completed"
    tc.request_task_cancel("task-1", reason="stop", tenant_id="acme")
    assert tc.is_task_cancelled("task-1", tenant_id="acme") is True
    assert any(k.startswith("acme:task:") for k in tenant.scan_iter("*"))
    _assert_on_their_planes(platform, tenant)


def test_a_tenant_projection_writes_each_plane_on_its_own_valkey(planes) -> None:
    from motet.core.tenancy.tenant_projection import TENANT_INDEX_KEY, project_tenant
    from tests.fixtures.memory_catalog import MemoryTenantCatalogRecord

    platform, tenant, routed = planes
    record = MemoryTenantCatalogRecord()
    record.seed("acme")
    record.put_domain("acme", {"tenant_id": "acme"})
    assert project_tenant(routed, record, "acme")
    assert "acme" in platform.smembers(TENANT_INDEX_KEY)
    assert tenant.exists("acme:tenant:domain")
    _assert_on_their_planes(platform, tenant)


def test_a_roster_publish_puts_each_tenants_roster_and_platform_copy_in_its_valkey(planes, monkeypatch) -> None:
    from motet.core.distributed import tenant_roster
    from motet.core.distributed import worker_readiness as wr
    from motet.core.distributed.seats.registry import SeatRegistry
    from motet.core.distributed.worker_readiness import WorkerInfo, WorkerState
    from motet.core.distributed.seats.registry import MemorySeatStore

    platform, tenant, routed = planes
    monkeypatch.setattr(wr, "_SEAT_STATE", {"reader": None, "own_worker_id": None, "fleet": None})
    registry = SeatRegistry(MemorySeatStore())
    registry.record_start("core_acme_1", role="worker", tenant_id="acme", host_id="h")
    monkeypatch.setattr("motet.core.distributed.seats.registry.get_seat_registry", lambda: registry)
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "platform")

    def _info(worker_id: str, assigned: str) -> WorkerInfo:
        return WorkerInfo(worker_id=worker_id, state=WorkerState.READY, serves=["core"], implements=["core"],
                          assigned_tenant_id=assigned, last_heartbeat=0.0, warmup_completed=True, tools=[])

    fleet = SimpleNamespace(get_all_workers=lambda unread: {"core_acme_1": _info("core_acme_1", "acme"),
                                                            "platform_a": _info("platform_a", "platform")},
                            get_ready_workers=lambda unread: ["core_acme_1", "platform_a"])
    tenant_roster.publish_rosters(routed, fleet)
    assert tenant.exists("acme:roster") and tenant.exists("acme:roster:platform")
    assert platform.exists("motet:roster:_platform")
    _assert_on_their_planes(platform, tenant)


def test_a_vault_fill_and_invalidation_keep_the_copy_and_the_locator_apart(monkeypatch) -> None:
    from motet.core.security.vault_service import CredentialScope, CredentialType
    from motet.core.workers import events as events_module
    from tests.fixtures.memory_vault import memory_vault

    monkeypatch.setattr(events_module.global_bus, "publish", lambda event: None)
    vault, store = memory_vault(monkeypatch)
    platform, tenant = MemoryRedis(), store
    routed = _router(platform, tenant)
    vault.redis = routed
    stored = dict(credential_id="zoom_oauth", credential_type=CredentialType.CUSTOM, scope=CredentialScope.PRINCIPAL,
                  principal_id="alice", tenant_id="acme")
    assert vault.store_credential(credential_data={"token": "a"}, **stored)
    routed.set("motet:vault:locate:zoom_oauth", "acme")
    assert vault.store_credential(credential_data={"token": "b"}, **stored)
    assert platform.get("motet:vault:locate:zoom_oauth") is None
    assert any(k.startswith("acme:vault:") for k in tenant.scan_iter("*"))


def test_a_scan_across_tenants_reads_each_tenant_in_its_valkey(planes) -> None:
    from motet.core.tenancy.tenant_projection import TENANT_INDEX_KEY, scan_each_tenant

    platform, tenant, routed = planes
    routed.sadd(TENANT_INDEX_KEY, "acme", "globex")
    routed.set("acme:mem:m1", "1")
    routed.set("globex:mem:m2", "1")
    assert sorted(scan_each_tenant(routed, "mem:*")) == ["acme:mem:m1", "globex:mem:m2"]
    assert not platform.exists("acme:mem:m1")


def test_script_load_reaches_every_instance(planes) -> None:
    _platform, _tenant, routed = planes
    loaded: Dict[str, int] = {}
    routed.router.every_url = lambda: ["platform", "tenant"]
    routed.router.client_for_url = lambda url: SimpleNamespace(
        script_load=lambda _script: loaded.update({url: 1}) or "sha")
    assert routed.script_load("return 1") == "sha"
    assert loaded == {"platform": 1, "tenant": 1}


def test_one_url_hands_out_plain_clients_and_one_pool(monkeypatch) -> None:
    from motet.core.distributed.redis_manager import RedisConfig, UnifiedRedisManager

    monkeypatch.delenv("MOTET_VALKEY_PLANES_STRICT", raising=False)
    monkeypatch.setenv("MOTET_REDIS_URL", PLATFORM_URL)
    # Only a test stack whose test instance is the platform's own Valkey (the unit tests) has no router.
    monkeypatch.setenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", PLATFORM_URL)
    manager = UnifiedRedisManager(RedisConfig(url=PLATFORM_URL))
    assert not isinstance(manager.get_sync_client("x"), RoutingClient)
    assert manager._instance_managers == {}
    monkeypatch.delenv("MOTET_TENANT_VALKEY_TEST_INSTANCE")  # a real stack: every tenant has its own
    assert isinstance(UnifiedRedisManager(RedisConfig(url=PLATFORM_URL)).get_sync_client("x"), RoutingClient)
    monkeypatch.setenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", TENANT_URL)
    manager = UnifiedRedisManager(RedisConfig(url=PLATFORM_URL))
    routed = manager.get_sync_client("x")
    assert isinstance(routed, RoutingClient)
    router = routed.router
    assert router.client_for_url(router.url_of(ACME)) is not router.client_for_url(router.url_of(PLAT))
    assert list(manager._instance_managers) == [TENANT_URL]


@pytest.fixture
def split_broker(monkeypatch):
    """The process's broker with its routing decided afresh, on a stack with two Valkeys."""
    from motet.core.workers.taskiq_app import broker

    monkeypatch.setenv("MOTET_REDIS_URL", PLATFORM_URL)
    monkeypatch.setenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", TENANT_URL)
    if broker.connection_pool is None:
        # A test earlier in this process ran the snapshot resets, which drop the broker's pool.
        from redis.asyncio import BlockingConnectionPool

        monkeypatch.setattr(broker, "connection_pool", BlockingConnectionPool.from_url(PLATFORM_URL, max_connections=8))
    for attribute in ("_routes", "_other_pools", "_addresses"):
        monkeypatch.setattr(broker, attribute, None)
    monkeypatch.setattr(broker, "queue_name", broker.queue_name)
    monkeypatch.setattr(broker, "additional_streams", {})
    return broker


def test_the_kick_adds_to_the_stream_on_its_planes_valkey(split_broker, monkeypatch) -> None:
    broker = split_broker
    tenant_pool = broker._pool_for("acme:worker.core_acme_1")
    assert tenant_pool is not broker.connection_pool
    assert tenant_pool.connection_kwargs["host"] == "tenant-valkey"
    assert broker._pool_for("acme:worker.core_acme_2") is tenant_pool  # one pool per instance
    assert broker._pool_for("worker.platform") is broker.connection_pool
    assert broker._pool_for("command_processing") is broker.connection_pool
    # Routing is decided once; a broker on a one-instance stack always uses its own pool.
    monkeypatch.setattr(broker, "_routes", None)
    monkeypatch.setenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", PLATFORM_URL)
    assert broker._pool_for("acme:worker.core_acme_1") is broker.connection_pool


def test_a_direct_listen_reads_and_acks_on_its_queues_valkey(split_broker, monkeypatch) -> None:
    import asyncio

    from motet.core.workers import taskiq_app

    broker = split_broker
    monkeypatch.setattr(broker, "queue_name", "acme:worker.core_acme_1")
    tenant_pool = broker._pool_for(broker.queue_name)
    assert broker._listen_pool() is tenant_pool
    used: list = []

    class _Conn:
        def __init__(self, connection_pool: Any) -> None:
            self.pool = connection_pool

        async def __aenter__(self) -> "_Conn":
            return self

        async def __aexit__(self, *exc: Any) -> None:
            return None

        async def xack(self, stream: Any, group: Any, entry: Any) -> None:
            used.append(("xack", stream, self.pool))

        async def xgroup_create(self, stream: Any, group: Any, **kwargs: Any) -> None:
            used.append(("xgroup", stream, self.pool))

    monkeypatch.setattr(taskiq_app, "Redis", _Conn)
    asyncio.run(broker._ack_generator(id="1-0", queue_name="acme:worker.core_acme_1")())
    asyncio.run(broker._declare_consumer_group())
    assert used == [("xack", "acme:worker.core_acme_1", tenant_pool), ("xgroup", "acme:worker.core_acme_1", tenant_pool)]
    monkeypatch.setattr(broker, "additional_streams", {"command_processing": ">"})
    with pytest.raises(RuntimeError, match="different Valkeys"):
        broker._listen_pool()


def test_each_valkey_gets_its_own_connection_settings(monkeypatch) -> None:
    from motet.core.workers.taskiq_app import broker_connect_args

    monkeypatch.delenv("MOTET_TASKIQ_BROKER_URL", raising=False)
    monkeypatch.setenv("MOTET_REDIS_URL", "rediss://platform:6380/0?ssl_cert_reqs=CERT_NONE")
    platform_url, platform_kwargs = broker_connect_args()
    tenant_url, tenant_kwargs = broker_connect_args("redis://tenant-valkey:6379/0?ssl_cert_reqs=none")
    assert "ssl_cert_reqs" in platform_kwargs and "ssl_cert_reqs" not in platform_url
    assert not any(k.startswith("ssl_") for k in tenant_kwargs) and "ssl_cert_reqs" not in tenant_url


def test_routing_one_call_costs_microseconds(planes) -> None:
    _platform, _tenant, routed = planes
    keys = [f"acme:cmd:outcome:{i}" for i in range(2000)]
    started = time.perf_counter()
    for key in keys:
        routed.router.client_for("get", *call_planes("get", (key,), {}))
    per_call_us = (time.perf_counter() - started) / len(keys) * 1e6
    assert per_call_us < 200, per_call_us



class _Sub:
    def __init__(self, name: str, log: list) -> None:
        self.name, self.log = name, log

    def subscribe(self, *channels: Any) -> None:
        self.log.append((self.name, "subscribe", channels))

    def psubscribe(self, *patterns: Any) -> None:
        self.log.append((self.name, "psubscribe", patterns))

    def get_message(self, ignore_subscribe_messages: bool = False, timeout: float = 0.0) -> Any:
        return {"type": "message", "channel": f"{self.name}-channel"} if self.name == "tenant" else None


def test_pubsub_holds_one_connection_per_instance_it_needs() -> None:
    log: list = []
    platform = SimpleNamespace(pubsub=lambda **_kw: _Sub("platform", log))
    tenant = SimpleNamespace(pubsub=lambda **_kw: _Sub("tenant", log))
    sub = _router(platform, tenant).pubsub()
    sub.subscribe("acme:events:channel", "motet:events:channel", "globex:events:channel")
    assert sorted(log) == [("platform", "subscribe", ("motet:events:channel",)),
                           ("tenant", "subscribe", ("acme:events:channel", "globex:events:channel"))]
    sub.psubscribe("*:events:channel")
    assert {entry[0] for entry in log if entry[1] == "psubscribe"} == {"platform", "tenant"}
    assert sub.get_message(timeout=0.0)["channel"] == "tenant-channel"


def test_a_pipeline_binds_to_its_first_keyed_command_and_is_free_again_after_execute(planes) -> None:
    platform, tenant, routed = planes
    pipe = routed.pipeline(transaction=False)
    assert pipe  # an empty pipeline is not falsy
    pipe.ping().set("acme:mem:a", "1")  # the keyless PING waits for the first keyed command
    assert pipe.execute() == [True, True]
    assert tenant.get("acme:mem:a") == "1"
    pipe.set("motet:seats:b", "1")  # reused for the other plane after execute
    assert pipe.execute() == [True]
    assert platform.get("motet:seats:b") == "1"
    pipe.set("acme:mem:c", "1")
    pipe.reset()
    pipe.set("motet:seats:d", "1")  # and after reset
    pipe.execute()
    assert platform.get("motet:seats:d") == "1" and not tenant.exists("acme:mem:c")
    only_keyless = routed.pipeline(transaction=False)
    only_keyless.ping()
    assert only_keyless.execute() == [True]  # runs on the platform


def test_a_script_first_run_in_a_pipeline_queues_on_its_keys_valkey(planes) -> None:
    _platform, tenant, routed = planes
    calls: list = []

    class _Pipe:
        def __init__(self) -> None:
            self.scripts: set = set()

        def evalsha(self, sha: str, numkeys: int, *rest: Any) -> "_Pipe":
            calls.append((sha, numkeys, rest))
            return self

    tenant.pipeline = lambda transaction=True: _Pipe()  # type: ignore[method-assign]
    script = routed.register_script(b"return redis.call('GET', KEYS[1])")
    pipe = routed.pipeline()
    assert script(keys=["acme:mem:a"], args=["x"], client=pipe) is pipe
    assert calls == [(script.sha, 1, ("acme:mem:a", "x"))]
    assert script in pipe._pipe.scripts  # loaded before EXEC


def test_several_tenants_of_one_valkey_share_a_unit_but_never_with_the_platform(planes) -> None:
    _platform, tenant, routed = planes
    pipe = routed.pipeline(transaction=False)
    pipe.set("acme:mem:a", "1").set("globex:mem:b", "1")
    pipe.execute()
    assert tenant.get("globex:mem:b") == "1"
    two_valkeys = RoutingClient(MemoryRedis(), lambda url: MemoryRedis(), is_async=False, platform_url=PLATFORM_URL,
                                url_for_tenant=lambda tid: f"redis://{tid}:6379/0", strict=True)
    with pytest.raises(CrossPlaneOperation):
        two_valkeys.pipeline(transaction=False).set("acme:mem:a", "1").set("globex:mem:b", "1")


def test_a_transaction_watches_runs_and_executes_on_one_valkey(planes) -> None:
    _platform, tenant, routed = planes
    tenant.set("acme:mem:n", "1")

    def _bump(pipe: Any) -> None:
        value = int(pipe.get("acme:mem:n"))
        pipe.multi()
        pipe.set("acme:mem:n", str(value + 1))

    routed.transaction(_bump, "acme:mem:n")
    assert tenant.get("acme:mem:n") == "2"


class _Messages:
    """A pub/sub connection that answers from a queue and records the waits it was asked for."""

    def __init__(self, messages: list) -> None:
        self.messages, self.waits, self.subscribed = messages, [], True

    def subscribe(self, *channels: Any, **handlers: Any) -> None:
        self.handlers = handlers

    def get_message(self, ignore_subscribe_messages: bool = False, timeout: Any = 0.0) -> Any:
        self.waits.append(timeout)
        return self.messages.pop(0) if self.messages else None


def _pubsub_over(platform_messages: list, tenant_messages: list) -> Tuple[Any, _Messages, _Messages]:
    on_platform, on_tenant = _Messages(platform_messages), _Messages(tenant_messages)
    routed = _router(SimpleNamespace(pubsub=lambda **_kw: on_platform), SimpleNamespace(pubsub=lambda **_kw: on_tenant))
    sub = routed.pubsub()
    sub.subscribe("motet:events:channel", **{"acme:events:channel": print})
    return sub, on_platform, on_tenant


def test_a_read_across_connections_takes_what_is_waiting_before_it_blocks() -> None:
    sub, on_platform, on_tenant = _pubsub_over([], [{"type": "message", "data": "x"}])
    assert on_tenant.handlers == {"acme:events:channel": print}  # handlers go to their channel's connection
    assert sub.get_message(timeout=0.5)["data"] == "x"
    assert on_platform.waits == [0.0] or on_tenant.waits[0] == 0.0  # the first pass never blocks
    sub2, on_platform2, on_tenant2 = _pubsub_over([], [])
    started = time.perf_counter()
    assert sub2.get_message(timeout=0.12) is None
    assert 0.1 < time.perf_counter() - started < 0.5
    assert all(w <= RoutingPubSubSlice for w in on_platform2.waits + on_tenant2.waits)


RoutingPubSubSlice = 0.05


def test_a_read_with_no_subscription_waits_its_timeout_instead_of_spinning(monkeypatch) -> None:
    from motet.core.distributed import plane_router

    waited: list = []
    monkeypatch.setattr("motet.core.workers.concurrency_primitives.worker_sleep", waited.append)
    sub = _router(MemoryRedis(), MemoryRedis()).pubsub()
    assert sub.get_message(timeout=0.3) is None and sub.get_message(timeout=None) is None
    assert waited == [0.3, plane_router.RoutingPubSub.UNSUBSCRIBED_WAIT_SECONDS]
    assert list(sub.listen()) == []  # nothing subscribed: listen ends


def test_the_manager_builds_one_router_and_one_instance_manager_under_racing_threads(monkeypatch) -> None:
    from motet.core.distributed.redis_manager import RedisConfig, UnifiedRedisManager
    from motet.core.workers.concurrency_primitives import WorkerThread

    monkeypatch.setenv("MOTET_REDIS_URL", PLATFORM_URL)
    monkeypatch.setenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", TENANT_URL)
    manager = UnifiedRedisManager(RedisConfig(url=PLATFORM_URL))
    routed: list = []
    threads = [WorkerThread(target=lambda: routed.append(manager.get_sync_client("race"))) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len({id(r) for r in routed}) == 1
    instances = []
    threads = [WorkerThread(target=lambda: instances.append(manager._instance_manager(TENANT_URL))) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len({id(m) for m in instances}) == 1 and list(manager._instance_managers) == [TENANT_URL]


def test_loading_the_router_first_leaves_the_event_bus_its_redis_client() -> None:
    """The router loads the workers package's primitives at use, so importing it first is no import cycle."""
    import subprocess
    import sys

    code = ("import motet.core.distributed.plane_router\n"
            "import motet.core.workers.events as events\n"
            "print(events.global_bus._redis is not None)\n")
    env = {**__import__("os").environ, "MOTET_REDIS_URL": "redis://127.0.0.1:1/1",
           "MOTET_TENANT_VALKEY_TEST_INSTANCE": "redis://127.0.0.1:2/1"}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120)
    assert "circular import" not in out.stdout + out.stderr, out.stdout + out.stderr
    assert out.stdout.strip().splitlines()[-1] == "True", out.stdout + out.stderr


def test_a_read_across_planes_is_one_pipeline_per_valkey_in_key_order() -> None:
    from motet.core.distributed.plane_router import pipelined_by_valkey

    pipelines = []

    class _Pipe:
        def __init__(self):
            self.keys = []
            pipelines.append(self.keys)

        def get(self, key):
            self.keys.append(key)

        def execute(self, raise_on_error=True):
            return [f"v:{k}" for k in self.keys]

    class _Client:
        def pipeline(self, transaction=False):
            return _Pipe()

    keys = ["acme:roster:ver", "motet:roster:ver:_platform", "acme:roster:platform:ver", "motet:roster:published_at"]
    assert pipelined_by_valkey(_Client(), keys, lambda pipe, key: pipe.get(key)) == [f"v:{k}" for k in keys]
    assert sorted(pipelines) == sorted([["acme:roster:ver", "acme:roster:platform:ver"],
                                        ["motet:roster:ver:_platform", "motet:roster:published_at"]])


def test_a_tenants_valkey_is_the_maps_and_an_unmapped_tenant_has_none(monkeypatch) -> None:
    """The map decides; a tenant it does not name raises, but on a test stack it is on the test instance."""
    from motet.core.distributed import plane_router, tenant_valkeys

    monkeypatch.setenv("MOTET_REDIS_URL", "redis://platform:6379/0")
    monkeypatch.delenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", raising=False)
    monkeypatch.setattr(tenant_valkeys, "tenant_valkey_url",
                        lambda tid: "redis://fleet%3Aacme:pw@10.99.0.2:6390/0" if tid == "acme" else "")
    assert plane_router.tenant_valkey_url("acme") == "redis://fleet%3Aacme:pw@10.99.0.2:6390/0"
    with pytest.raises(plane_router.TenantValkeyUnmapped):
        plane_router.tenant_valkey_url("globex")
    assert plane_router.planes_are_split()
    monkeypatch.setenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", "redis://redis-tenant:6379/1")
    assert plane_router.tenant_valkey_url("eval-1") == plane_router.tenant_valkey_url("acme") == "redis://redis-tenant:6379/1"


def test_a_map_that_cannot_be_read_never_sends_a_tenant_elsewhere(monkeypatch) -> None:
    from motet.core.distributed import plane_router, tenant_valkeys

    monkeypatch.delenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", raising=False)

    def _down(_tid):
        raise ConnectionError("platform Valkey down")

    monkeypatch.setattr(tenant_valkeys, "tenant_valkey_url", _down)
    with pytest.raises(ConnectionError):
        plane_router.tenant_valkey_url("acme")


def test_a_process_with_its_own_resolver_uses_it_for_every_tenant(monkeypatch) -> None:
    from motet.core.distributed import plane_router

    plane_router.set_tenant_url_resolver(lambda tid: f"redis://:pw@{tid}-host:6379/0")
    try:
        assert plane_router.tenant_valkey_url("acme") == "redis://:pw@acme-host:6379/0"
        assert plane_router.tenant_valkey_url("") == plane_router.test_instance_url()
    finally:
        plane_router.set_tenant_url_resolver(None)


def test_a_seat_never_routes_and_every_platform_process_does(monkeypatch) -> None:
    """A seat holds no seal key and no resolver: its one URL is its gateway's, so it never reads the map."""
    from motet.core.distributed import plane_router

    monkeypatch.setenv("MOTET_REDIS_URL", PLATFORM_URL)
    monkeypatch.delenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", raising=False)
    monkeypatch.delenv("MOTET_TENANT_VALKEY_SEAL_KEY", raising=False)
    plane_router.set_tenant_url_resolver(None)
    assert not plane_router.planes_are_split()  # a seat
    # A seat's batches by Valkey (the parent coordinator's cleanup) put every tenant on its one URL.
    assert plane_router.tenant_valkey_url("acme") == PLATFORM_URL
    monkeypatch.setenv("MOTET_TENANT_VALKEY_SEAL_KEY", "k")
    assert plane_router.planes_are_split()  # the API, a platform worker, the scheduler, the relays
    monkeypatch.delenv("MOTET_TENANT_VALKEY_SEAL_KEY")
    plane_router.set_tenant_url_resolver(lambda tid: TENANT_URL)
    try:
        assert plane_router.planes_are_split()  # a gateway, from its hand-off
    finally:
        plane_router.set_tenant_url_resolver(None)
    monkeypatch.setenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", PLATFORM_URL)
    assert not plane_router.planes_are_split()  # the unit tests' one instance
    monkeypatch.setenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", TENANT_URL)
    assert plane_router.planes_are_split()  # the Docker test stack's redis-tenant


def test_each_valkeys_pools_take_tls_from_their_own_url(monkeypatch) -> None:
    """Local Compose's platform Valkey is TLS; a tenant Valkey behind the gateway is plain redis://."""
    from motet.core.distributed.redis_manager import RedisConfig, UnifiedRedisManager

    monkeypatch.setenv("MOTET_REDIS_URL", "rediss://redis-tls:6380/1")
    monkeypatch.setenv("MOTET_REDIS_SSL_CERT_REQS", "none")
    monkeypatch.setenv("MOTET_REDIS_CA_CERT", "/tls/ca.crt")
    tenant = UnifiedRedisManager(RedisConfig(url="redis://valkey-gateway:6390/1"), route_planes=False)
    assert tenant._get_ssl_params() == {}
    platform = UnifiedRedisManager(RedisConfig(url="rediss://redis-tls:6380/1"), route_planes=False)
    assert platform._get_ssl_params()["ssl_ca_certs"] == "/tls/ca.crt"


class _Lists:
    """One instance's ``FT._LIST``: its indexes, or what its gateway answers."""

    def __init__(self, answer: Any, is_async: bool = False) -> None:
        self.answer, self.is_async = answer, is_async

    def execute_command(self, *_args: Any) -> Any:
        async def _awaited() -> Any:
            return self._reply()

        return _awaited() if self.is_async else self._reply()

    def _reply(self) -> Any:
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _listing(answers: Dict[str, Any], *, is_async: bool = False) -> Any:
    routed = RoutingClient(_Lists(answers["platform"], is_async), lambda url: _Lists(answers[url], is_async),
                           is_async=is_async, platform_url="platform", url_for_tenant=lambda tenant: f"redis://{tenant}/0")
    for url in answers:
        if url != "platform":
            routed.router.client_for_url(url)
    return routed


ASLEEP = "ASLEEP tenant 'globex's Valkey is asleep"


@pytest.mark.parametrize("is_async", [False, True])
def test_a_listing_over_every_tenant_passes_over_a_sleeping_one(monkeypatch, is_async: bool) -> None:
    import asyncio

    import redis as redis_lib

    monkeypatch.delenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", raising=False)
    routed = _listing({"platform": ["fd"], "redis://acme/0": ["i:acme"],
                       "redis://globex/0": redis_lib.ResponseError(ASLEEP)}, is_async=is_async)
    listed = routed.execute_command("FT._LIST")
    assert sorted(asyncio.run(listed) if is_async else listed) == ["fd", "i:acme"]


def test_a_listing_still_fails_on_any_other_error_and_for_the_tenants_it_covers(monkeypatch) -> None:
    import redis as redis_lib

    from motet.core.distributed.plane_router import covering

    monkeypatch.delenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", raising=False)
    down = _listing({"platform": [], "redis://acme/0": redis_lib.ConnectionError("down")})
    with pytest.raises(redis_lib.ConnectionError):
        down.execute_command("FT._LIST")
    asleep = _listing({"platform": [], "redis://acme/0": ["i:acme"], "redis://globex/0": redis_lib.ResponseError(ASLEEP)})
    with covering("globex"), pytest.raises(redis_lib.ResponseError, match="ASLEEP"):
        asleep.execute_command("FT._LIST")
    with covering("acme"):
        assert asleep.execute_command("FT._LIST") == ["i:acme"]
