"""
Motet - Tenant Valkey sleep tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Inside ``sweeping()`` a fleet process logs in as ``fleet-nowake:<T>``.
    A quiet tenant's Valkey sleeps only when sleep is on, it runs, the
    tenant has no hold, its gateway's activity key has expired and its
    buffers are drained; a gateway whose clients use it keeps it up
    (``busy``). A wake starts it at its class, and a worker runs one wake
    per tenant at a time. The idle sweep skips a tenant whose Valkey sleeps
    and puts a quiet one's to sleep, unless its plan keeps it awake, a
    tenant whose idle TTL is "never" included (its running seats are still
    never released by idleness, and with sleep off it is skipped as before). A
    pass over every tenant inside a sweep leaves out the tenants in the
    asleep set; a pass with its own list drops them with ``awake_only`` and
    takes an ASLEEP answer as a skip (``skipped_tenant``). Each sleep is counted
    in the Valkey and on the platform; a wake on an older copy discards it.
    The asleep set is rebuilt from the Valkey seats' records. ``sleep_now``
    skips the sleep grace but keeps every other check, and leaves a Valkey
    up while another seat of its tenant runs. Every wake is logged with its
    cause (a pool's threads keep the caller's), and a log that cannot be
    written does not fail the wake. The strict asleep read counts a tenant
    the set or its seat record names, and raises when it cannot read. The
    rebuild keeps the mark of a sleep whose sleep is in flight (its falling asleep
    key), and a sleep or wake between the rebuild's read and its write
    aborts the write (WATCH), so neither is undone.

Dependencies:
    - motet.core.distributed.tenant_valkey_sleep / tenant_valkeys / tenant_idle
    - tests.fixtures.memory_redis.MemoryRedis (the platform Valkey)
    - motet.core.distributed.seats.registry: SeatRegistry over MemorySeatStore

Usage:
    pytest tests/unit/distributed/test_tenant_valkey_sleep.py -q
"""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.distributed import tenant_valkey_sleep as sleep
from motet.core.distributed.seats.backends import Capability
from motet.core.distributed import tenant_valkeys as tv
from motet.core.distributed.seats.registry import MemorySeatStore, SeatHost, SeatRegistry, set_seat_registry
from motet.core.distributed.seats.roles import valkey_seat_id
from tests.fixtures.memory_redis import MemoryRedis, _Pipeline

from tests.unit.distributed.test_tenant_valkey_map import _Seal

pytestmark = pytest.mark.unit


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    redis = MemoryRedis()
    monkeypatch.setattr(tv, "_platform", lambda: redis)
    monkeypatch.setattr(tv, "_seal", lambda: _Seal())
    monkeypatch.delenv("MOTET_TENANT_VALKEY_TEST_INSTANCE", raising=False)
    monkeypatch.setenv("MOTET_TENANT_VALKEY_SLEEP", "1")
    tv._URLS.clear()
    sleep._ASLEEP["at"] = -1e9  # each test reads its own asleep set
    return redis


@pytest.fixture
def registry() -> SeatRegistry:
    reg = SeatRegistry(MemorySeatStore())
    reg.upsert_host(SeatHost(host_id="h1", agent_url="http://h1:9400"))
    set_seat_registry(reg)
    yield reg
    set_seat_registry(None)


def _map(tid: str = "acme") -> None:
    """``tid``'s map entry, and its Valkey seat's record where the map reads it (the platform Valkey)."""
    from dataclasses import asdict

    from motet.core.distributed.seats.registry import SeatRecord, record_key
    from motet.core.distributed.seats.roles import valkey_seat_id

    tv.write_entry(tv.TenantValkey(tenant_id=tid, seat_id=valkey_seat_id(tid), size_class="small",
                                   password_sealed="sealed:pw"))
    record = SeatRecord(seat_id=valkey_seat_id(tid), role="valkey", tenant_id=tid, host_id="h1",
                        fields={"service_host": "10.77.6.2", "service_port": "6379", "gateway_host": "10.99.0.1",
                                "gateway_port": "6390"})
    tv._platform().set(record_key(record.seat_id), json.dumps(asdict(record)))


def test_only_a_tenants_own_work_logs_in_to_wake_it(platform: MemoryRedis) -> None:
    """Not waking is the default, and tenant work wakes only its own tenant: a pass over other tenants run inside
    it (a platform command's publish, a relay request) keeps them asleep."""
    _map()
    _map("globex")
    nowake, wake = "redis://fleet-nowake%3Aacme:pw@10.99.0.1:6390/0", "redis://fleet%3Aacme:pw@10.99.0.1:6390/0"
    globex_nowake = "redis://fleet-nowake%3Aglobex:pw@10.99.0.1:6390/0"
    assert tv.tenant_valkey_url("acme") == nowake and sleep.in_sweep()
    with sleep.waking("acme"):
        assert tv.tenant_valkey_url("acme") == wake and not sleep.in_sweep()
        assert tv.tenant_valkey_url("globex") == globex_nowake  # another tenant: never woken by acme's work
        with sleep.sweeping():  # a read across tenants inside a request
            assert tv.tenant_valkey_url("acme") == nowake
        with sleep.waking("globex"):  # work for another tenant inside acme's replaces the scope
            assert tv.tenant_valkey_url("acme") == nowake
        assert tv.tenant_valkey_url("acme") == wake
    with sleep.waking():  # the platform's own work: no tenant's
        assert tv.tenant_valkey_url("acme") == nowake and sleep.in_sweep()
    with sleep.waking("Acme", "", None):
        assert sleep.waking_scope() == frozenset({"acme"}) and sleep.wakes_for("ACME")
    assert sleep.is_asleep_error(Exception("ASLEEP tenant 'acme''s Valkey is asleep"))
    assert not sleep.is_asleep_error(Exception("NOPERM"))
    # redis-py names a pipeline's command before the server's answer
    assert sleep.is_asleep_error(Exception("Command # 2 (RESTORE acme:x 0 ...) of pipeline caused error: ASLEEP tenant"))
    assert not sleep.is_asleep_error(Exception("Command # 2 (SET k v) of pipeline caused error: NOPERM"))


def test_a_quiet_tenants_valkey_sleeps_only_when_nothing_uses_it(
    platform: MemoryRedis, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    _map()
    sleeps: List[Dict[str, Any]] = []
    answer: Dict[str, Any] = {"success": True, "outcome": "hibernated", "snapshot_id": "valkey-valkey_acme-1"}
    monkeypatch.setattr("motet.core.distributed.seats.tenant.sleep_tenant_valkey_seat",
                        lambda tenant_id, force=False: sleeps.append({"tenant": tenant_id, "force": force}) or answer)
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service",
                        lambda: type("L", (), {"_backend": SimpleNamespace(seat_capabilities=lambda seat_id: {Capability.HIBERNATE, Capability.VALKEY_SLEEP})})())
    undrained = {"n": 0}
    monkeypatch.setattr(sleep, "_undrained", lambda tid: undrained["n"])
    assert sleep.maybe_sleep("acme").startswith("its Valkey is not recorded")
    from motet.core.distributed.seats.roles import valkey_seat_id

    registry.record_start(valkey_seat_id("acme"), role="valkey", tenant_id="acme", host_id="h1", fields={})
    registry.hold_tenant("acme", "publish", 60)
    assert sleep.maybe_sleep("acme") == "held: publish"
    registry.release_hold("acme", "publish")
    platform.set(sleep.activity_key("acme"), "1")
    assert sleep.maybe_sleep("acme") == "in use at its gateway"
    platform.delete(sleep.activity_key("acme"))
    undrained["n"] = 3
    assert sleep.maybe_sleep("acme") == "undrained: 3 entries"
    undrained["n"] = 0
    answer.update(success=False, outcome="busy", note="front_busy", error="busy: 1 connection(s) in use")
    assert sleep.maybe_sleep("acme") == "busy at its gateway: busy: 1 connection(s) in use"
    answer.update(success=True, outcome="hibernated", error="")
    assert sleep.maybe_sleep("acme") == "asleep"
    assert sleeps[-1] == {"tenant": "acme", "force": False}
    assert sleep.maybe_sleep("globex") == "no Valkey of its own"
    monkeypatch.setenv("MOTET_TENANT_VALKEY_SLEEP", "0")
    assert sleep.maybe_sleep("acme") == "sleep off"


def test_a_sleep_now_skips_the_grace_but_no_other_check(
    platform: MemoryRedis, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    _map()
    sleeps: List[str] = []
    monkeypatch.setattr("motet.core.distributed.seats.tenant.sleep_tenant_valkey_seat",
                        lambda tenant_id, force=False: sleeps.append(tenant_id) or {"success": True, "outcome": "hibernated"})
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service",
                        lambda: type("L", (), {"_backend": SimpleNamespace(seat_capabilities=lambda seat_id: {Capability.HIBERNATE, Capability.VALKEY_SLEEP})})())
    monkeypatch.setattr(sleep, "_undrained", lambda tid: 0)
    registry.record_start(valkey_seat_id("acme"), role="valkey", tenant_id="acme", host_id="h1", fields={})
    platform.set(sleep.activity_key("acme"), "1")  # the catch-up's own use renewed it
    registry.record_start("worker_acme_1", role="worker", tenant_id="acme", host_id="h1", fields={})
    assert sleep.sleep_now("acme", registry=registry) == "a seat of the tenant runs: worker_acme_1"
    assert sleeps == []
    registry.record_discard("worker_acme_1")
    registry.hold_tenant("acme", "publish", 60)
    assert sleep.sleep_now("acme", registry=registry) == "held: publish"
    registry.release_hold("acme", "publish")
    assert sleep.maybe_sleep("acme") == "in use at its gateway"  # the sweep still waits for the grace
    assert sleep.sleep_now("acme", registry=registry) == "asleep" and sleeps == ["acme"]


def test_a_wake_starts_it_at_its_class_one_at_a_time_per_tenant(platform: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _map()
    started: List[Any] = []
    monkeypatch.setattr(tv, "provision_tenant_valkey",
                        lambda tid, size_class="", vault=None: started.append((tid, size_class)) or tv.read_entry(tid))
    assert sleep.wake("acme")["seat_id"] == valkey_seat_id("acme") and started == [("acme", "small")]
    listener = sleep.WakeListener(client=platform)
    assert listener.take("acme") and not listener.take("acme")
    listener._wake_one("acme")  # done: the next request runs again
    assert listener.take("acme")

    class _Once:
        def __init__(self) -> None:
            self.items = [("motet:tenant_valkey_wakes", "globex"), ("motet:tenant_valkey_wakes", "acme")]

        def brpop(self, key: str, timeout: int = 0) -> Any:
            if not self.items:
                listener.stopping.set()
                return None
            return self.items.pop(0)

    _map("globex")
    said: List[Any] = []
    monkeypatch.setattr(sleep.logger, "info", lambda event, **fields: said.append((event, fields)))
    listener = sleep.WakeListener(client=_Once(), max_workers=2)
    listener.run()
    assert sorted(t for t, _ in started[2:]) == ["acme", "globex"]
    # Each wake the listener takes is logged with how many it has under way, of how many it can run at once.
    taken = [fields for event, fields in said if event == "tenant_valkey_wake_taken"]
    assert sorted(f["tenant_id"] for f in taken) == ["acme", "globex"]
    assert all(1 <= f["running"] <= 2 and f["max_workers"] == 2 for f in taken)
    assert listener.running() == 0


class _Requests:
    """The platform Valkey as a wake listener uses it, with the wake requests it pops given by the test."""

    def __init__(self, platform: MemoryRedis, listener_box: Dict[str, Any], tenants: List[str]) -> None:
        self._platform, self._box, self._tenants = platform, listener_box, list(tenants)

    def brpop(self, key: str, timeout: int = 0) -> Any:
        if not self._tenants:
            self._box["listener"].stopping.set()
            return None
        return (key, self._tenants.pop(0))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._platform, name)


def test_a_wake_asked_for_twice_runs_on_one_platform_worker(platform: MemoryRedis,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """A seat start and its gateway both ask for a tenant's wake; the worker that pops the second request drops it.

    Without the shared claim it ran the wake again and held a thread for
    0.5 to 1.1 s behind the first one's lock (dev-ovh, 2026-11-19: a third
    to a half of the wake threads' time in a burst).
    """
    _map()
    woken: List[str] = []
    monkeypatch.setattr(tv, "provision_tenant_valkey",
                        lambda tid, size_class="", vault=None: woken.append(tid) or tv.read_entry(tid))
    said: List[Any] = []
    monkeypatch.setattr(sleep.logger, "info", lambda event, **fields: said.append((event, fields)))

    first = sleep.WakeListener(client=platform)
    assert first.take("acme") and first.claim("acme")   # one worker has popped the seat start's request
    assert 0 < platform.ttl(sleep.waking_key("acme")) <= sleep.WAKING_CLAIM_SECONDS

    box: Dict[str, Any] = {}
    second = box["listener"] = sleep.WakeListener(client=_Requests(platform, box, ["acme"]))
    second.run()                                         # the other pops the gateway's request for the same tenant

    assert woken == [] and second.running() == 0
    assert ("tenant_valkey_wake_already_claimed", {"tenant_id": "acme"}) in said
    assert not any(event == "tenant_valkey_wake_taken" for event, _ in said)

    first._wake_one("acme")                              # the first worker's wake runs, and gives the claim up
    assert woken == ["acme"] and not platform.exists(sleep.waking_key("acme"))

    # With the claim gone, a later request (the gateway asks again every 5 s while anyone waits) is taken.
    box = {}
    third = box["listener"] = sleep.WakeListener(client=_Requests(platform, box, ["acme"]))
    third.run()
    assert woken == ["acme", "acme"] and not platform.exists(sleep.waking_key("acme"))


def test_a_wake_that_fails_gives_its_claim_up_and_a_claim_that_cannot_be_written_does_not_stop_a_wake(
        platform: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _map()

    def _fail(tid: str, size_class: str = "", vault: Any = None) -> Any:
        raise RuntimeError("the host refused the start")

    monkeypatch.setattr(tv, "provision_tenant_valkey", _fail)
    listener = sleep.WakeListener(client=platform)
    assert listener.take("acme") and listener.claim("acme")
    listener._wake_one("acme")                           # logged, not raised
    assert not platform.exists(sleep.waking_key("acme")) and listener.running() == 0

    # Another worker's claim is not this worker's to give up.
    other = sleep.WakeListener(client=platform)
    assert other.claim("acme") and not listener.claim("acme")
    listener._drop_claim("acme")
    assert platform.exists(sleep.waking_key("acme"))

    # The platform Valkey refusing the claim: the wake is run rather than left to nobody.
    monkeypatch.setattr(platform, "set", lambda *a, **k: (_ for _ in ()).throw(ConnectionError("platform down")))
    assert sleep.WakeListener(client=platform).claim("globex") is True


def test_a_platform_workers_wake_pool_is_sized_by_its_setting(platform: MemoryRedis,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """Wakes past the pool queue for a thread, so a stack that wakes many tenants at once sets it higher."""
    started: List[Any] = []

    class _Thread:
        def __init__(self, target: Any, daemon: bool = False) -> None:
            started.append(target)

        def start(self) -> None:
            pass

    monkeypatch.setattr("motet.core.workers.concurrency_primitives.WorkerThread", _Thread)
    for setting, expected in ((None, 8), ("32", 32), ("0", 1), ("500", 64), ("many", 8)):
        monkeypatch.setitem(sleep._LISTENER, "listener", None)
        if setting is None:
            monkeypatch.delenv("MOTET_TENANT_VALKEY_WAKE_THREADS", raising=False)
        else:
            monkeypatch.setenv("MOTET_TENANT_VALKEY_WAKE_THREADS", setting)
        assert sleep.wake_threads() == expected
        listener = sleep.start_wake_listener()
        assert listener is not None and listener.max_workers == expected
    assert len(started) == 5


def test_the_idle_sweep_skips_sleeping_valkeys_and_sleeps_quiet_ones(
    platform: MemoryRedis, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    from motet.core.distributed import tenant_idle

    class _Domain:
        def __init__(self, tid: str, keep_awake: bool = False) -> None:
            self.tenant_id = tid
            self.valkey_keep_awake = keep_awake

    monkeypatch.setattr("motet.core.tenancy.tenant_domains.TenantDomainRegistry.list_domains",
                        lambda self: [_Domain("acme"), _Domain("globex"), _Domain("operator", keep_awake=True)])
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.effective_idle_ttl_seconds", lambda domain: 300)
    monkeypatch.setattr(tenant_idle, "_running_seat_ids", lambda: set())
    monkeypatch.setattr(tenant_idle, "tenant_activity", lambda tid, running=None, registry=None, now=None: {
        "seats": [], "unlisted": [], "manager_running": False, "workspaces": [], "active_commands": 0})
    slept: List[str] = []
    monkeypatch.setattr(sleep, "valkey_asleep", lambda tid, registry=None: tid == "acme")
    monkeypatch.setattr(sleep, "maybe_sleep", lambda tid, registry=None: slept.append(tid) or "asleep")
    report = tenant_idle.sweep_idle_tenants(now=1000.0)
    assert report["skipped"]["acme"] == "its Valkey sleeps"
    assert report["skipped"]["globex"] == "nothing running; its Valkey: asleep" and slept == ["globex"]
    assert report["skipped"]["operator"] == "nothing running; its Valkey: kept awake by its plan"
    assert report["valkeys_asleep"] == ["globex"]


def _never_sweep(monkeypatch: pytest.MonkeyPatch, *, keep_awake: bool = False, seats: List[str] = ()) -> List[str]:
    """One tenant, acme, whose idle TTL is "never"; returns the tenants ``maybe_sleep`` was asked about."""
    from motet.core.distributed import tenant_idle

    domain = SimpleNamespace(tenant_id="acme", valkey_keep_awake=keep_awake)
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.TenantDomainRegistry.list_domains", lambda self: [domain])
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.effective_idle_ttl_seconds", lambda domain: None)
    monkeypatch.setattr(tenant_idle, "_running_seat_ids", lambda: set(seats))
    monkeypatch.setattr(tenant_idle, "tenant_activity", lambda tid, running=None, registry=None, now=None: {
        "seats": list(seats), "unlisted": [], "manager_running": False, "workspaces": [], "active_commands": 0})

    def _no_release(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        raise AssertionError("a never-release tenant is not released by idleness")

    monkeypatch.setattr(tenant_idle, "release_tenant", _no_release)
    monkeypatch.setattr(sleep, "valkey_asleep", lambda tid, registry=None: False)
    slept: List[str] = []
    monkeypatch.setattr(sleep, "maybe_sleep", lambda tid, registry=None: slept.append(tid) or "asleep")
    return slept


def test_a_never_release_tenant_with_nothing_running_has_its_valkey_put_to_sleep(
    platform: MemoryRedis, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    from motet.core.distributed import tenant_idle

    slept = _never_sweep(monkeypatch)
    report = tenant_idle.sweep_idle_tenants(now=1000.0)
    assert slept == ["acme"] and report["valkeys_asleep"] == ["acme"]
    assert report["skipped"]["acme"] == "never; nothing running; its Valkey: asleep"
    assert report["released"] == []


def test_a_never_release_tenant_whose_plan_keeps_its_valkey_awake_stays_up(
    platform: MemoryRedis, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    from motet.core.distributed import tenant_idle

    slept = _never_sweep(monkeypatch, keep_awake=True)
    report = tenant_idle.sweep_idle_tenants(now=1000.0)
    assert slept == [] and "valkeys_asleep" not in report
    assert report["skipped"]["acme"] == "never; nothing running; its Valkey: kept awake by its plan"


def test_a_never_release_tenant_with_a_seat_running_is_left_alone(
    platform: MemoryRedis, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    from motet.core.distributed import tenant_idle

    slept = _never_sweep(monkeypatch, seats=["core_w1"])
    registry.mark_idle("acme", 1.0)
    report = tenant_idle.sweep_idle_tenants(now=99999.0)
    assert slept == [] and report["released"] == [] and report["idle"] == {}
    assert report["skipped"]["acme"] == "never" and registry.idle_since("acme") is None


def test_a_never_release_tenant_with_sleep_off_is_skipped_as_never(
    platform: MemoryRedis, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    from motet.core.distributed import tenant_idle

    monkeypatch.setenv("MOTET_TENANT_VALKEY_SLEEP", "0")
    slept = _never_sweep(monkeypatch)
    report = tenant_idle.sweep_idle_tenants(now=1000.0)
    assert slept == [] and report["skipped"]["acme"] == "never" and "valkeys_asleep" not in report


def test_a_pass_with_its_own_tenant_list_skips_the_sleeping_ones_and_never_fails_on_one(
    platform: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``awake_only`` drops a tenant in the asleep set; one that fell asleep since answers ASLEEP, a skip."""
    platform.sadd(sleep.ASLEEP_KEY, "acme")
    assert sleep.awake_only(["acme", "globex", "Initech"]) == ["globex", "Initech"]
    monkeypatch.setenv("MOTET_TENANT_VALKEY_SLEEP", "0")
    sleep._ASLEEP["at"] = -1e9
    assert sleep.awake_only(["acme", "globex"]) == ["acme", "globex"]  # sleep off: nothing sleeps
    assert sleep.skipped_tenant(Exception("ASLEEP tenant 'globex''s Valkey is going to sleep"), what="t", tenant_id="globex")
    assert not sleep.skipped_tenant(Exception("NOPERM no rule"), what="t", tenant_id="globex")


def test_a_pass_over_every_tenant_leaves_out_the_sleeping_ones_in_a_sweep(
    platform: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    from motet.core.tenancy import tenant_projection

    monkeypatch.setattr(tenant_projection, "fleet_tenant_ids", lambda redis: ["platform", "acme", "globex"])
    platform.sadd(sleep.ASLEEP_KEY, "acme")
    sleep._ASLEEP["at"] = -1e9
    with sleep.waking("globex"):  # another tenant's work leaves the sleeping one out too
        assert tenant_projection.for_each_tenant(None) == ["globex"]
    with sleep.waking("acme"):  # its own work reaches it (and wakes it)
        assert tenant_projection.for_each_tenant(None) == ["acme", "globex"]
    assert tenant_projection.for_each_tenant(None, platform=True) == ["platform", "globex"]
    sleep.mark_awake("acme")
    assert tenant_projection.for_each_tenant(None) == ["acme", "globex"]


def test_tenant_work_that_leaves_tenants_asleep_passes_over_them(monkeypatch: pytest.MonkeyPatch) -> None:
    """A migration run's waking passes leave out the sleeping tenants it records as pending."""
    from motet.core.tenancy import tenant_projection

    monkeypatch.setattr(tenant_projection, "fleet_tenant_ids", lambda redis: ["platform", "acme", "globex"])
    with sleep.waking("acme", "globex"), sleep.leaving_asleep(["globex"]):
        assert tenant_projection.for_each_tenant(None, platform=True) == ["platform", "acme"]
        assert list(tenant_projection.scan_each_tenant(_Scans(), "mem:*")) == ["acme:mem:*"]
    with sleep.waking("acme", "globex"):
        assert tenant_projection.for_each_tenant(None) == ["acme", "globex"]


class _Scans:
    def scan_iter(self, *, match: str, count: int) -> list:
        return [match]


def test_a_sweep_pipeline_passes_over_a_sleeping_tenant_and_raises_other_errors(
    platform: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    from motet.core.distributed import plane_router
    from motet.core.records import cache

    store = MemoryRedis()
    store.set("globex:mem:m1", "7")
    platform.sadd(sleep.ASLEEP_KEY, "acme")
    sleep._ASLEEP["at"] = -1e9
    monkeypatch.setattr(plane_router, "plane_url", lambda plane: "redis://one/0")
    with sleep.sweeping():
        acme, globex = plane_router.pipelined_by_valkey(store, ["acme:mem:m1", "globex:mem:m1"],
                                                       lambda pipe, key: pipe.get(key))
        assert isinstance(acme, plane_router.TenantNotRead) and globex == "7"
        seen = cache._revisions_on_valkey(store, ["acme:mem:m1", "globex:mem:m1"])
        assert seen["acme:mem:m1"] > 10**12 and seen["globex:mem:m1"] == 7  # never behind: no rebuild while asleep
    # Another tenant's work passes over it the same way; its own work reaches (and wakes) it.
    with sleep.waking("globex"):
        acme, = plane_router.pipelined_by_valkey(store, ["acme:mem:m1"], lambda pipe, key: pipe.get(key))
        assert isinstance(acme, plane_router.TenantNotRead)
    with sleep.waking("acme"):
        assert plane_router.pipelined_by_valkey(store, ["acme:mem:m1"], lambda pipe, key: pipe.get(key)) == [None]


def test_a_seat_start_asks_for_a_sleeping_valkeys_wake_first(platform: MemoryRedis,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    said: List[Any] = []
    monkeypatch.setattr(sleep.logger, "info", lambda event, **fields: said.append((event, fields)))
    assert not sleep.request_wake_if_asleep("acme") and said == []  # nothing asked, nothing logged
    platform.sadd(sleep.ASLEEP_KEY, "acme")
    sleep._ASLEEP["at"] = -1e9
    assert sleep.request_wake_if_asleep("acme") and platform.lrange(sleep.WAKES_KEY, 0, -1) == ["acme"]
    # The moment a wake is asked for is logged, to set beside when it is taken and when it is done.
    assert said == [("tenant_valkey_wake_requested", {"tenant_id": "acme"})]


def test_every_start_passes_the_fence_and_a_copy_older_than_the_last_start_is_discarded(
    platform: MemoryRedis, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counted in the Valkey, then on the platform; a start on a copy behind the count is discarded and restarted."""
    tenant = MemoryRedis()
    tenant.close = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setattr(tv, "_tenant_client", lambda tid: tenant)
    starts: List[Any] = []

    def _start(tid: str, password: str, size_class: str, *, blank: bool = False) -> "tv.TenantValkey":
        starts.append((size_class, blank))
        _map(tid)
        return tv.read_entry(tid)

    monkeypatch.setattr(tv, "_start_and_map", _start)
    monkeypatch.setattr(tv, "ensure_password", lambda tid, vault=None: "pw")
    discards: List[str] = []
    monkeypatch.setattr("motet.core.distributed.seats.tenant.discard_tenant_valkey_seat",
                        lambda tenant_id: discards.append(tenant_id) or {"success": True})
    caught_up: List[Any] = []  # every start runs the migration catch-up after its fence (test_at_wake holds it)
    monkeypatch.setattr("motet.core.data_migrations.at_wake.catch_up_at_wake",
                        lambda tid, **kw: caught_up.append((tid, kw["stack_fresh"])))
    assert tv.advance_fence("acme") == "first"
    assert tenant.get(sleep.epoch_key("acme")) == "1" and platform.get(sleep.fence_key("acme")) == "1"
    said: List[Any] = []
    monkeypatch.setattr(tv.logger, "info", lambda event, **fields: said.append((event, fields)))
    tv.provision_tenant_valkey("acme", size_class="small")
    assert tenant.get(sleep.epoch_key("acme")) == "2" and platform.get(sleep.fence_key("acme")) == "2" and not discards
    # The start says how long each of its steps took, in the order they ran.
    [steps] = [fields["steps_ms"] for event, fields in said if event == "tenant_valkey_provisioned"]
    assert list(steps) == ["password", "start", "fence", "mark_awake", "catch_up"]
    assert all(isinstance(ms, int) and ms >= 0 for ms in steps.values())
    said.clear()
    # The host was lost while it was awake: the start found the copy pushed before its last start.
    tenant.set(sleep.epoch_key("acme"), "1")
    tv.provision_tenant_valkey("acme", size_class="small")
    # The restart is on a blank volume: the bucket's copy is the one just refused.
    assert discards == ["acme"] and starts == [("small", False), ("small", False), ("small", True)]
    # A start that found a stale copy and started again says so in its steps.
    [steps] = [fields["steps_ms"] for event, fields in said if event == "tenant_valkey_provisioned"]
    assert list(steps) == ["password", "start", "fence", "restart", "mark_awake", "catch_up"]
    assert tenant.get(sleep.epoch_key("acme")) == "3" and platform.get(sleep.fence_key("acme")) == "3"
    assert platform.hgetall("motet:alarms:tenant_valkey_stale_copy") == {"acme": "1"}
    assert caught_up == [("acme", True), ("acme", True)]


def test_a_valkey_holding_event_handler_work_does_not_sleep(platform: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """A retry not yet due, a queued batch or an unmatched event would wait for the wake: they keep it up."""
    import redis as redis_module

    _map()
    tenant = MemoryRedis()
    tenant.close = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setattr(redis_module.Redis, "from_url", staticmethod(lambda url, **kw: tenant))
    assert sleep._undrained("acme") == 0
    tenant.zadd("acme:handlers:retry:shop:review", {"batch": 1.0})
    tenant.rpush("acme:handlers:queue:shop:review:default", "e1")
    tenant.xadd("acme:events:stream", {"event": "{}"})
    assert sleep._undrained("acme") == 3
    tenant.hset("acme:artifacts:reindex", "a1", "{}")  # an artifact queued for reindex waits for the platform too
    assert sleep._undrained("acme") == 4


def test_platform_work_for_a_sleeping_tenant_wakes_it_first(platform: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    woken: List[str] = []
    monkeypatch.setattr(sleep, "wake", lambda tid: woken.append(tid) or {})
    monkeypatch.setattr(sleep, "valkey_asleep", lambda tid, registry=None: tid == "acme")
    assert sleep.wake_if_asleep("acme") and not sleep.wake_if_asleep("globex") and woken == ["acme"]
    monkeypatch.setattr(sleep, "wake", lambda tid: (_ for _ in ()).throw(RuntimeError("no host has room")))
    assert sleep.wake_if_asleep("acme") is False  # the gateway's hold is the fallback


def test_a_sweeps_list_of_domains_leaves_out_a_sleeping_tenant(platform: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its domain record is in its sleeping Valkey: the idle sweep must not stop at it."""
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry

    registry = TenantDomainRegistry.__new__(TenantDomainRegistry)
    registry._r = platform
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.smembers_ids", lambda r, key: {"acme", "globex", "initech"})

    def _get(tid: str) -> Any:
        if tid == "globex":
            raise RuntimeError("ASLEEP tenant 'globex''s Valkey is asleep")
        return SimpleNamespace(tenant_id=tid)

    monkeypatch.setattr(registry, "get_domain", _get)
    platform.sadd(sleep.ASLEEP_KEY, "initech")
    with sleep.sweeping():
        assert [d.tenant_id for d in registry.list_domains()] == ["acme"]
    with sleep.waking("acme"):  # another tenant's request listing every domain leaves them out too
        assert [d.tenant_id for d in registry.list_domains()] == ["acme"]
    with sleep.waking("globex"), pytest.raises(RuntimeError):
        registry.list_domains()  # in globex's own work an ASLEEP from globex is an error like any other


def test_work_over_every_tenant_wakes_the_sleeping_ones_first(platform: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    woken: List[str] = []
    monkeypatch.setattr(sleep, "wake", lambda tid: woken.append(tid) or {})
    assert sleep.wake_asleep() == []
    platform.sadd(sleep.ASLEEP_KEY, "acme", "globex")
    assert sleep.wake_asleep(["globex", "initech"]) == ["globex"] and woken == ["globex"]
    assert sleep.wake_asleep() == ["acme", "globex"]
    monkeypatch.setattr(sleep, "wake", lambda tid: (_ for _ in ()).throw(RuntimeError("no host has room")))
    with pytest.raises(RuntimeError):
        sleep.wake_asleep()  # the migrations would fail on it: say so before they start


def test_the_asleep_hint_is_rebuilt_from_the_seat_records(platform: MemoryRedis) -> None:
    """The seat record is the truth: a tenant left in the set while it runs comes out, a sleeping one left out goes in."""
    from dataclasses import asdict

    from motet.core.distributed.seats.registry import STATE_HIBERNATED, SeatRecord, record_key

    for tid in ("acme", "globex", "initech"):
        _map(tid)
    sleeping = SeatRecord(seat_id=valkey_seat_id("globex"), role="valkey", tenant_id="globex", host_id="h1",
                          state=STATE_HIBERNATED)
    platform.set(record_key(sleeping.seat_id), json.dumps(asdict(sleeping)))
    platform.sadd(sleep.ASLEEP_KEY, "acme", "initech")  # acme runs; initech's mark outlived a sleep that failed
    platform.delete(record_key(valkey_seat_id("initech")))

    assert sleep.reconcile_asleep_hint() == {"asleep": 1, "added": ["globex"], "removed": ["acme", "initech"],
                                             "falling_asleep": [], "deferred": []}
    assert {str(m) for m in platform.smembers(sleep.ASLEEP_KEY)} == {"globex"}
    assert sleep.asleep_tenants() == frozenset({"globex"})
    assert sleep.reconcile_asleep_hint() == {"asleep": 1, "added": [], "removed": [], "falling_asleep": [], "deferred": []}


def _set_record(tid: str, state: str) -> None:
    """``tid``'s Valkey seat record on the platform Valkey (what the hint's rebuild reads) in ``state``."""
    from dataclasses import asdict

    from motet.core.distributed.seats.registry import SeatRecord, record_key

    record = SeatRecord(seat_id=valkey_seat_id(tid), role="valkey", tenant_id=tid, host_id="h1", state=state)
    tv._platform().set(record_key(record.seat_id), json.dumps(asdict(record)))


def _marked(platform: MemoryRedis) -> set:
    return {str(m) for m in platform.smembers(sleep.ASLEEP_KEY)}


def _sleep_ready(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    """acme mapped, its Valkey running, quiet and drained: ``maybe_sleep`` reaches the sleep."""
    _map()
    registry.record_start(valkey_seat_id("acme"), role="valkey", tenant_id="acme", host_id="h1", fields={})
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service",
                        lambda: type("L", (), {"_backend": SimpleNamespace(seat_capabilities=lambda seat_id: {Capability.HIBERNATE, Capability.VALKEY_SLEEP})})())
    monkeypatch.setattr(sleep, "_undrained", lambda tid: 0)


def test_the_hints_rebuild_during_a_park_keeps_the_sleeps_mark(
    platform: MemoryRedis, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bench's 12:35:26 race: the rebuild runs while the sleep still has the record at ``running``. The mark
    stays (named ``falling_asleep``), and once the sleep wrote ``hibernated`` the set and the record agree."""
    from motet.core.distributed.seats.registry import STATE_HIBERNATED

    _sleep_ready(registry, monkeypatch)
    during: List[Dict[str, Any]] = []

    def _park(tenant_id: str, force: bool = False) -> Dict[str, Any]:
        assert platform.get(sleep.falling_asleep_key("acme")) == "1" and "acme" in _marked(platform)
        during.append(sleep.reconcile_asleep_hint())  # the record still says running
        _set_record("acme", STATE_HIBERNATED)  # the sleep writes the record before it answers
        return {"success": True, "outcome": "hibernated"}

    monkeypatch.setattr("motet.core.distributed.seats.tenant.sleep_tenant_valkey_seat", _park)
    assert sleep.maybe_sleep("acme") == "asleep"
    assert during == [{"asleep": 0, "added": [], "removed": [], "falling_asleep": ["acme"], "deferred": []}]
    assert sleep.asleep_now() == frozenset({"acme"})
    assert platform.get(sleep.falling_asleep_key("acme")) is None
    assert sleep.reconcile_asleep_hint()["removed"] == []
    assert sleep.asleep_now() == frozenset({"acme"})


def test_a_sleep_that_does_not_happen_leaves_no_mark_and_no_falling_asleep_key(
    platform: MemoryRedis, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """busy: the sleep takes its mark out. A sleep that raised: its falling-asleep key goes, so the next rebuild takes the
    mark out from the record (still running)."""
    _sleep_ready(registry, monkeypatch)
    monkeypatch.setattr("motet.core.distributed.seats.tenant.sleep_tenant_valkey_seat",
                        lambda tenant_id, force=False: {"success": False, "outcome": "busy", "error": "busy"})
    assert sleep.maybe_sleep("acme").startswith("busy at its gateway")
    assert _marked(platform) == set() and platform.get(sleep.falling_asleep_key("acme")) is None

    def _raises(tenant_id: str, force: bool = False) -> Dict[str, Any]:
        raise RuntimeError("host unreachable")

    monkeypatch.setattr("motet.core.distributed.seats.tenant.sleep_tenant_valkey_seat", _raises)
    with pytest.raises(RuntimeError):
        sleep.maybe_sleep("acme")
    assert _marked(platform) == {"acme"} and platform.get(sleep.falling_asleep_key("acme")) is None
    assert sleep.reconcile_asleep_hint()["removed"] == ["acme"]
    assert _marked(platform) == set()


def test_a_falling_asleep_key_left_by_a_dead_sleep_expires(platform: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """A process that died mid-sleep leaves the key with a TTL a sleep cannot outlast; the rebuild repairs after it."""
    _map()
    platform.set(sleep.falling_asleep_key("acme"), "1", ex=sleep.FALLING_ASLEEP_TTL_SECONDS)
    platform.sadd(sleep.ASLEEP_KEY, "acme")
    assert sleep.reconcile_asleep_hint()["falling_asleep"] == ["acme"] and _marked(platform) == {"acme"}
    assert 0 < platform.ttl(sleep.falling_asleep_key("acme")) <= sleep.FALLING_ASLEEP_TTL_SECONDS
    platform.delete(sleep.falling_asleep_key("acme"))  # expired
    assert sleep.reconcile_asleep_hint()["removed"] == ["acme"] and _marked(platform) == set()


class _WatchingPipeline(_Pipeline):
    """A pipeline whose EXEC aborts, as Valkey's does, when a key it watched changed after WATCH.

    ``between`` runs at MULTI: what another client does between the rebuild's read and its write.
    """

    def __init__(self, redis: MemoryRedis, between: Any) -> None:
        super().__init__(redis)
        self._seen: Dict[str, Any] = {}
        self._between = between

    def watch(self, *keys: Any) -> None:
        self._seen = {str(k): copy.deepcopy(self._redis._data.get(str(k))) for k in keys}
        super().watch(*keys)

    def multi(self) -> None:
        self._between()
        super().multi()

    def execute(self, raise_on_error: bool = True) -> List[Any]:
        changed = [k for k, v in self._seen.items() if self._redis._data.get(k) != v]
        self._seen = {}
        if changed:
            from redis.exceptions import WatchError

            self._calls = []
            raise WatchError(f"watched keys changed: {changed}")
        return super().execute(raise_on_error)


def test_a_wake_between_the_rebuilds_read_and_its_write_is_not_undone(
    platform: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The opposite race: the rebuild reads acme's record ``hibernated`` with acme out of the set, then acme
    wakes (its record ``running``, its mark taken out) before the rebuild writes. Unwatched, the write would put
    acme back in the set while it serves; watched, the write aborts and the re-read finds nothing to change."""
    from motet.core.distributed.seats.registry import STATE_HIBERNATED, STATE_RUNNING

    _map()
    _set_record("acme", STATE_HIBERNATED)  # asleep, and the set a pass behind
    woke: List[str] = []

    def _wake() -> None:
        if not woke:
            woke.append("acme")
            _set_record("acme", STATE_RUNNING)  # provision_tenant_valkey: the start writes the record...
            sleep.mark_awake("acme")  # ...then takes the mark out

    monkeypatch.setattr(platform, "pipeline", lambda transaction=True: _WatchingPipeline(platform, _wake))
    assert sleep.reconcile_asleep_hint() == {"asleep": 1, "added": [], "removed": [], "falling_asleep": [], "deferred": []}
    assert woke == ["acme"] and _marked(platform) == set()


def test_a_rebuild_that_keeps_losing_the_race_leaves_the_set_to_its_next_pass(
    platform: MemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    from motet.core.distributed.seats.registry import STATE_HIBERNATED, STATE_RUNNING

    _map()
    _set_record("acme", STATE_HIBERNATED)
    flips = {"n": 0}

    def _flap() -> None:  # a sleep or wake lands in every try
        flips["n"] += 1
        _set_record("acme", STATE_RUNNING if flips["n"] % 2 else STATE_HIBERNATED)

    monkeypatch.setattr(platform, "pipeline", lambda transaction=True: _WatchingPipeline(platform, _flap))
    report = sleep.reconcile_asleep_hint()
    assert report["deferred"] == ["acme"] and report["added"] == [] and flips["n"] == sleep._RECONCILE_TRIES
    assert _marked(platform) == set()


def test_a_valkey_woken_for_a_seat_start_is_not_put_back_to_sleep_under_it(
    platform: MemoryRedis, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The idle sweep ran 2 s after a tenant's Valkey woke and slept it while its worker was starting (dev-ovh,
    2026-11-19): the worker waited 30 s for the Valkey and failed. A wake is a use, and a starting seat keeps it up."""
    _sleep_ready(registry, monkeypatch)
    slept: List[str] = []
    monkeypatch.setattr("motet.core.distributed.seats.tenant.sleep_tenant_valkey_seat",
                        lambda tenant_id, force=False: slept.append(tenant_id) or {"success": True, "outcome": "hibernated"})
    marked_before_start: List[Any] = []

    def _provision(tid: str, size_class: str = "", vault: Any = None) -> Any:
        marked_before_start.append(platform.get(sleep.activity_key(tid)))
        return tv.read_entry(tid)

    monkeypatch.setattr(tv, "provision_tenant_valkey", _provision)
    monkeypatch.setenv("MOTET_TENANT_VALKEY_SLEEP_GRACE_SECONDS", "120")

    sleep.WakeListener(client=platform)._wake_one("acme")  # a seat start's request, taken by a platform worker

    # The use is marked before the Valkey starts, so it has it from its first moment running, for the sleep grace.
    assert marked_before_start[0] and marked_before_start[0].endswith(" woken: wake_request")
    assert 0 < platform.ttl(sleep.activity_key("acme")) <= 120
    assert sleep.maybe_sleep("acme") == "in use at its gateway" and slept == []

    # With no mark at all (it could not be written), the seat that is starting still keeps the Valkey up.
    platform.delete(sleep.activity_key("acme"))
    registry.reserve("core_1", role="worker", tenant_id="acme", host_id="h1")
    assert sleep.maybe_sleep("acme") == "a seat of the tenant is starting: core_1" and slept == []
    assert sleep.sleep_now("acme", registry=registry) == "a seat of the tenant runs: core_1"

    # A start that failed is discarded: nothing is starting, nothing used it, and it sleeps.
    registry.record_discard("core_1")
    assert sleep.maybe_sleep("acme") == "asleep" and slept == ["acme"]


def test_a_use_mark_that_cannot_be_written_does_not_fail_the_wake(platform: MemoryRedis,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    _map()
    monkeypatch.setattr(tv, "provision_tenant_valkey", lambda tid, size_class="", vault=None: tv.read_entry(tid))
    real_set = platform.set

    def _set(key: str, *args: Any, **kwargs: Any) -> Any:
        if key == sleep.activity_key("acme"):
            raise ConnectionError("platform down")
        return real_set(key, *args, **kwargs)

    monkeypatch.setattr(platform, "set", _set)
    assert sleep.wake("acme")["seat_id"] == valkey_seat_id("acme")


def test_every_wake_is_logged_with_its_cause(platform: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """finish-deploy reads the wake log: each wake names why it happened, on a pool's threads too."""
    import time

    for tid in ("acme", "globex"):
        _map(tid)
    monkeypatch.setattr(tv, "provision_tenant_valkey", lambda tid, size_class="", vault=None: tv.read_entry(tid))
    started = time.time() - 1
    assert sleep.wake("acme")["cause"] == "unnamed"
    with sleep.wake_cause("schedule"):
        sleep.wake("acme")
    platform.sadd(sleep.ASLEEP_KEY, "globex")
    with sleep.wake_cause("base_check"):
        assert sleep.wake_asleep(["globex"]) == ["globex"]
    sleep.WakeListener(client=platform)._wake_one("acme")
    assert [(w["tenant_id"], w["cause"]) for w in sleep.wakes_since(started)] == [
        ("acme", "unnamed"), ("acme", "schedule"), ("globex", "base_check"), ("acme", "wake_request")]
    assert all(w["at"] >= started for w in sleep.wakes_since(started))
    assert sleep.wakes_since(time.time() + 60) == []  # entries before the window are not the deploy's
    assert sleep.current_wake_cause() == "unnamed"


def test_a_wake_log_that_cannot_be_written_does_not_fail_the_wake(platform: MemoryRedis,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    _map()
    monkeypatch.setattr(tv, "provision_tenant_valkey", lambda tid, size_class="", vault=None: tv.read_entry(tid))
    monkeypatch.setattr(platform, "xadd", lambda *a, **k: (_ for _ in ()).throw(ConnectionError("platform down")))
    assert sleep.wake("acme")["tenant_id"] == "acme"


def test_the_strict_asleep_read_counts_a_tenant_either_record_names_and_fails_closed(platform: MemoryRedis) -> None:
    """The deploy's migration run records sleeping tenants rather than wake them: a hint a pass behind is not enough."""
    from dataclasses import asdict

    from motet.core.distributed.seats.registry import STATE_HIBERNATED, SeatRecord, record_key

    for tid in ("acme", "globex", "initech"):
        _map(tid)
    sleeping = SeatRecord(seat_id=valkey_seat_id("globex"), role="valkey", tenant_id="globex", host_id="h1",
                          state=STATE_HIBERNATED)
    platform.set(record_key(sleeping.seat_id), json.dumps(asdict(sleeping)))  # asleep; the set lost its mark
    platform.sadd(sleep.ASLEEP_KEY, "initech")  # marked; its sleep is still running
    assert sleep.asleep_now() == frozenset({"initech"})
    assert sleep.asleep_strict() == frozenset({"globex", "initech"})

    platform.smembers = lambda key: (_ for _ in ()).throw(ConnectionError("platform down"))  # type: ignore[method-assign]
    with pytest.raises(ConnectionError):
        sleep.asleep_strict()  # unread: the run fails rather than wake anyone


def test_the_strict_asleep_read_is_empty_with_sleep_off(platform: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_TENANT_VALKEY_SLEEP", "0")
    platform.sadd(sleep.ASLEEP_KEY, "acme")
    assert sleep.asleep_strict() == frozenset()


def test_a_start_whose_count_cannot_be_checked_fails(platform: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The copy it started on could be the older one: nobody would know."""
    monkeypatch.setattr(tv, "_tenant_client", lambda tid: (_ for _ in ()).throw(ConnectionError("refused")))
    with pytest.raises(RuntimeError):
        tv.advance_fence("acme")
