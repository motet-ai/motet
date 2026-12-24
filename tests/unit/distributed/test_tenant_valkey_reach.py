"""
Motet - Tests: an organization whose Valkey does not answer holds up no one else

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    ``motet.core.distributed.tenant_valkey_reach`` and the passes that go by
    it: a read of a tenant whose host or Valkey is down fails at once, a
    pass over every tenant goes on without it and removes nothing of its,
    and a question about that one tenant still fails.

Dependencies:
    - pytest; sockets of this machine stand in for gateways that answer,
      refuse or say nothing
    - tests.fixtures.memory_redis: the Valkeys the passes read

Usage:
    pytest tests/unit/distributed/test_tenant_valkey_reach.py -q
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from typing import Any, Dict, Iterator, List, Set

import pytest
import redis as redis_lib

from motet.core.distributed import plane_router, tenant_roster, tenant_valkey_reach as reach
from motet.core.distributed import tenant_valkey_sleep as sleep
from motet.core.distributed import worker_readiness as wr
from motet.core.distributed.plane_router import RoutingClient, TenantNotRead, pipelined_by_valkey
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry
from tests.fixtures.memory_redis import MemoryRedis

PLATFORM_URL = "redis://platform:6379/0"


VALKEY_URL = os.environ["MOTET_REDIS_URL"]  # the suite's: a gateway with a Valkey that answers


class _Gateway:
    """A listening socket that takes connections and says nothing: a gateway whose guest hangs."""

    def __init__(self) -> None:
        self.taken = 0
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.url = f"redis://127.0.0.1:{self.sock.getsockname()[1]}/0"
        self._held: List[socket.socket] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.taken += 1
            self._held.append(conn)

    def close(self) -> None:
        self.sock.close()
        for conn in self._held:
            conn.close()


@pytest.fixture(autouse=True)
def _by_the_map(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A platform process: it finds tenants by the map, with no verdict yet."""
    from motet.core.distributed.tenant_valkeys import ENV_SEAL_KEY

    monkeypatch.delenv(plane_router.TEST_INSTANCE_ENV, raising=False)
    monkeypatch.setenv(ENV_SEAL_KEY, "a-test-seal-key")
    monkeypatch.setattr(reach, "PROBE_TIMEOUT_S", 0.3)
    reach.forget()
    yield
    reach.forget()


@pytest.fixture
def silent() -> Iterator[_Gateway]:
    gateway = _Gateway()
    yield gateway
    gateway.close()


@pytest.fixture
def refused_url() -> str:
    sock = socket.create_server(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"redis://127.0.0.1:{port}/0"


# --- failing at once ---


def test_a_gateway_that_answers_is_asked_once_a_while(silent: _Gateway) -> None:
    gateway = silent
    for _ in range(20):
        reach.require("acme", gateway.url)
    reach.require("globex", gateway.url)  # one verdict for every tenant behind it
    time.sleep(0.05)
    assert gateway.taken == 1


def test_an_address_that_refuses_fails_every_tenant_behind_it_without_asking_again(
        refused_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: List[str] = []
    connects = reach._connects
    monkeypatch.setattr(reach, "_connects", lambda url: asked.append(url) or connects(url))
    for tenant in ("acme", "globex", "acme"):
        with pytest.raises(reach.TenantValkeyUnreachable):
            reach.require(tenant, refused_url)
    assert len(asked) == 1


def test_it_is_found_again_once_it_answers(refused_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reach, "SILENT_SECONDS", 0.05)
    up = [False]
    monkeypatch.setattr(reach, "_connects", lambda url: up[0])
    with pytest.raises(reach.TenantValkeyUnreachable):
        reach.require("acme", refused_url)
    up[0] = True
    time.sleep(0.1)
    reach.require("acme", refused_url)


def test_a_tenants_own_work_a_seat_and_a_test_stack_are_never_refused(
        refused_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    failed = redis_lib.exceptions.TimeoutError("Timeout reading from socket")
    monkeypatch.setattr(plane_router, "tenant_valkey_url", lambda tenant: refused_url)
    with sleep.waking("acme"):
        reach.require("acme", refused_url)
        assert not sleep.skipped_tenant(failed, what="its own command", tenant_id="acme")
        with pytest.raises(reach.TenantValkeyUnreachable):
            reach.require("globex", refused_url)
    reach.require("platform", refused_url)  # the platform's own keys
    monkeypatch.setenv(plane_router.TEST_INSTANCE_ENV, refused_url)
    reach.require("acme", refused_url)
    monkeypatch.delenv(plane_router.TEST_INSTANCE_ENV)
    plane_router.set_tenant_url_resolver(lambda tenant: refused_url)  # a gateway finds its own guests
    try:
        reach.require("acme", refused_url)
    finally:
        plane_router.set_tenant_url_resolver(None)
    from motet.core.distributed.tenant_valkeys import ENV_SEAL_KEY

    monkeypatch.delenv(ENV_SEAL_KEY)  # a seat
    reach.require("acme", refused_url)


def test_threads_wait_for_one_probe_of_an_address_that_last_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    """The address may just have died: a thread that went by its old verdict would wait out a client's timeouts."""
    probes: List[float] = []
    alive = [True]

    def _connects(url: str) -> bool:
        probes.append(time.monotonic())
        time.sleep(0.1)
        return alive[0]

    monkeypatch.setattr(reach, "_connects", _connects)
    monkeypatch.setattr(reach, "ANSWERS_SECONDS", 0.0)
    reach.require("acme", "redis://10.0.0.1:6390/0")
    alive[0] = False
    refused: List[bool] = []

    def _read() -> None:
        try:
            reach.require("acme", "redis://10.0.0.1:6390/0")
            refused.append(False)
        except reach.TenantValkeyUnreachable:
            refused.append(True)

    threads = [threading.Thread(target=_read) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert refused == [True] * 6 and len(probes) == 2


def test_an_async_client_goes_by_the_verdict_that_stands_and_never_probes(
        refused_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    reach.require("acme", refused_url, probe=False)
    with pytest.raises(reach.TenantValkeyUnreachable):
        reach.require("acme", refused_url)
    monkeypatch.setattr(reach, "_connects", lambda url: pytest.fail("probed"))
    with pytest.raises(reach.TenantValkeyUnreachable):
        reach.require("acme", refused_url, probe=False)


def test_a_valkey_that_died_behind_its_gateway_is_found_by_the_read_that_failed_and_refused_after(
        silent: _Gateway, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plane_router, "tenant_valkey_url", lambda tenant: silent.url)
    reach.require("acme", silent.url)  # the gateway answers: the read is sent
    failed = redis_lib.exceptions.TimeoutError("Timeout reading from socket")
    assert sleep.skipped_tenant(failed, what="a_pass", tenant_id="acme")
    with pytest.raises(reach.TenantValkeyUnreachable):
        reach.require("acme", silent.url)
    reach.require("globex", silent.url)  # its neighbour on that gateway is not refused
    reach._VERDICTS["tenant:acme"] = reach._Verdict(False, 0.0)  # its verdict ran out, and it answers again
    reach.require("acme", VALKEY_URL)
    assert "tenant:acme" not in reach._VERDICTS


def test_an_error_of_a_tenant_whose_valkey_answers_is_still_the_passs_failure(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plane_router, "tenant_valkey_url", lambda tenant: VALKEY_URL)
    wrong = redis_lib.exceptions.ResponseError("WRONGTYPE Operation against a key holding the wrong kind of value")
    assert not sleep.skipped_tenant(wrong, what="a_pass", tenant_id="acme")

    def _unmapped(tenant: str) -> str:
        raise plane_router.TenantValkeyUnmapped(f"tenant {tenant!r} has no Valkey")

    monkeypatch.setattr(plane_router, "tenant_valkey_url", _unmapped)
    assert not sleep.skipped_tenant(_error(_unmapped), what="a_pass", tenant_id="acme")


def _error(call: Any) -> Exception:
    try:
        call("acme")
    except Exception as exc:
        return exc
    raise AssertionError("did not raise")


# --- the passes, on real routing: acme's host is up, globex's is down ---


class _Stack:
    def __init__(self, client: Any, valkeys: Dict[str, MemoryRedis], down: Set[str]) -> None:
        self.client, self.valkeys, self.down = client, valkeys, down


@pytest.fixture
def stack(monkeypatch: pytest.MonkeyPatch) -> _Stack:
    """A routing client over the platform's Valkey and one per tenant; a tenant in ``down`` has its host down."""
    valkeys = {PLATFORM_URL: MemoryRedis(), "redis://acme:6390/0": MemoryRedis(), "redis://globex:6390/0": MemoryRedis()}
    down: Set[str] = set()

    def _url(tenant: str) -> str:
        return f"redis://{tenant}:6390/0"

    def _connects(url: str) -> bool:
        return not any(url == _url(tenant) for tenant in down)

    monkeypatch.setattr(plane_router, "tenant_valkey_url", _url)
    monkeypatch.setattr(reach, "_connects", _connects)
    monkeypatch.setattr(reach, "_pings", _connects)
    monkeypatch.setattr(reach, "ANSWERS_SECONDS", 0.0)
    monkeypatch.setattr(reach, "SILENT_SECONDS", 0.0)
    monkeypatch.setattr(reach, "SILENT_PER_PROBE", 0.0)
    client = RoutingClient(valkeys[PLATFORM_URL], lambda url: valkeys[url], is_async=False, platform_url=PLATFORM_URL)
    client.router._url_for_tenant = _url
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: client)
    return _Stack(client, valkeys, down)


@pytest.fixture
def fleet(stack: _Stack, monkeypatch: pytest.MonkeyPatch) -> wr.WorkerReadinessService:
    registry = SeatRegistry(MemorySeatStore())
    monkeypatch.setattr(wr, "_SEAT_STATE", {"reader": None, "own_worker_id": None, "fleet": None})
    monkeypatch.setattr("motet.core.distributed.seats.registry.get_seat_registry", lambda: registry)
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "platform")
    monkeypatch.setattr(wr.WorkerReadinessService, "fleet_scopes", lambda self: ["", "acme", "globex"])
    service = wr.WorkerReadinessService()
    service.redis_client = stack.client
    for tenant in ("acme", "globex"):
        worker_id = f"core_{tenant}_1"
        registry.record_start(worker_id, role="worker", tenant_id=tenant, host_id="h")
        row = wr.WorkerInfo(worker_id=worker_id, state=wr.WorkerState.READY, serves=["core"], implements=["core"],
                            assigned_tenant_id=tenant, last_heartbeat=time.time(), warmup_completed=True, tools=[])
        stack.client.sadd(service.registered_set(tenant), worker_id)
        stack.client.sadd(service.ready_set(tenant), worker_id)
        stack.client.hset(service.registration_key(worker_id, tenant), mapping={
            k: v if isinstance(v, str) else json.dumps(v, default=str)
            for k, v in {**row.to_dict(), "state": "ready"}.items() if v is not None})
    assert tenant_roster.publish_rosters(stack.client, service) == {"acme": 1, "globex": 1}
    return service


def _acme_and_globex(stack: _Stack) -> Any:
    return stack.valkeys["redis://acme:6390/0"], stack.valkeys["redis://globex:6390/0"]


def test_the_others_rosters_are_published_and_the_unread_tenants_stands(
        stack: _Stack, fleet: wr.WorkerReadinessService) -> None:
    """dev-ovh 2026-12-21: one host down stopped the roster of every organization on every other host."""
    acme, globex = _acme_and_globex(stack)
    listed = stack.client.smembers(tenant_roster.ROSTER_INDEX)
    acme.delete("acme:roster")
    stack.down.add("globex")
    assert tenant_roster.publish_rosters(stack.client, fleet) == {"acme": 1}
    assert acme.exists("acme:roster")
    assert globex.exists("globex:roster")
    assert stack.client.smembers(tenant_roster.ROSTER_INDEX) == listed


def test_routing_goes_on_with_no_roster_and_the_unread_tenant_is_not_said_to_have_no_worker(
        stack: _Stack, fleet: wr.WorkerReadinessService) -> None:
    acme, globex = _acme_and_globex(stack)
    for valkey, tenant in ((acme, "acme"), (globex, "globex")):
        valkey.delete(f"{tenant}:roster", f"{tenant}:roster:platform")
    stack.client.delete("motet:roster:_platform", tenant_roster.PUBLISHED_AT_KEY)
    stack.down.add("globex")
    assert "core_acme_1" in fleet.routing_workers("acme")[0]
    with pytest.raises(redis_lib.exceptions.ConnectionError):
        fleet.routing_workers("globex")
    with pytest.raises(reach.TenantValkeyUnreachable):
        fleet.get_tenant_workers("globex")
    with pytest.raises(reach.TenantValkeyUnreachable):
        fleet.get_tenant_ready_workers("globex")


def test_fleet_listings_name_what_they_could_not_read(stack: _Stack, fleet: wr.WorkerReadinessService) -> None:
    stack.down.add("globex")
    workers_unread: Set[str] = set()
    ready_unread: Set[str] = set()
    assert list(fleet.get_all_workers(unread=workers_unread)) == ["core_acme_1"]
    assert fleet.get_ready_workers(unread=ready_unread) == ["core_acme_1"]
    assert workers_unread == ready_unread == {"globex"}


def test_maintenance_removes_nothing_of_a_tenant_it_could_not_read(
        stack: _Stack, fleet: wr.WorkerReadinessService, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its host comes back during the pass: its workers were not listed, which does not make them stale."""
    acme, globex = _acme_and_globex(stack)
    listing = fleet._all_workers_by_scope

    def _then_it_is_back(*args: Any, **kwargs: Any) -> Any:
        stack.down.add("globex")
        rows = listing(*args, **kwargs)
        stack.down.clear()
        return rows

    monkeypatch.setattr(fleet, "_all_workers_by_scope", _then_it_is_back)
    fleet._validate_ready_workers_set()
    assert globex.smembers(fleet.ready_set("globex")) == {"core_globex_1"}
    stack.down.add("globex")
    acme.sadd(fleet.registered_set("acme"), "core_gone")
    fleet._cleanup_stale_worker_entries()
    assert "core_gone" not in acme.smembers(fleet.registered_set("acme"))  # the others are still cleaned
    assert globex.smembers(fleet.registered_set("globex")) == {"core_globex_1"}


def test_a_host_that_goes_between_the_two_reads_of_a_listing_leaves_its_rows(
        stack: _Stack, fleet: wr.WorkerReadinessService, monkeypatch: pytest.MonkeyPatch) -> None:
    _acme, globex = _acme_and_globex(stack)
    many = fleet._hgetall_many

    def _down_first(keys: List[str], **kwargs: Any) -> Any:
        stack.down.add("globex")
        return many(keys, **kwargs)

    monkeypatch.setattr(fleet, "_hgetall_many", _down_first)
    unread: Set[str] = set()
    assert list(fleet.get_all_workers(unread=unread)) == ["core_acme_1"] and unread == {"globex"}
    assert globex.smembers(fleet.registered_set("globex")) == {"core_globex_1"}


def test_a_read_across_valkeys_goes_on_only_when_it_is_a_pass(stack: _Stack) -> None:
    stack.client.set("acme:roster:ver", "1")
    stack.client.set("globex:roster:ver", "2")
    stack.down.add("globex")
    keys = ["globex:roster:ver", "acme:roster:ver", "motet:roster:changes"]
    replies = pipelined_by_valkey(stack.client, keys, lambda pipe, key: pipe.get(key), what="a_pass")
    assert isinstance(replies[0], TenantNotRead) and replies[1:] == ["1", None]
    with pytest.raises(reach.TenantValkeyUnreachable):
        pipelined_by_valkey(stack.client, keys, lambda pipe, key: pipe.get(key))


def test_a_catalog_pass_counts_what_it_could_not_read_as_current(stack: _Stack) -> None:
    """So it neither rebuilds that owner nor stops at it; the first pass that reads the tenant projects it."""
    from motet.core.records.cache import _NOT_READ_REVISION, _revisions_on_valkey

    stack.client.set("acme:roster:ver", "7")
    stack.client.set("globex:roster:ver", "3")
    stack.down.add("globex")
    assert _revisions_on_valkey(stack.client, ["acme:roster:ver", "globex:roster:ver"]) == {
        "acme:roster:ver": 7, "globex:roster:ver": _NOT_READ_REVISION}


def test_the_listing_of_domains_leaves_it_out_and_its_own_work_still_fails(
        stack: _Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from motet.core.tenancy.tenant_domains import TenantDomainRegistry

    registry = TenantDomainRegistry.__new__(TenantDomainRegistry)
    registry._r = stack.client
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.smembers_ids", lambda r, key: {"acme", "globex"})

    def _get(tenant: str) -> Any:
        stack.client.get(f"{tenant}:roster:ver")
        if tenant in stack.down:
            raise redis_lib.exceptions.TimeoutError("Timeout connecting to server")
        return SimpleNamespace(tenant_id=tenant)

    monkeypatch.setattr(registry, "get_domain", _get)
    stack.down.add("globex")
    assert [d.tenant_id for d in registry.list_domains()] == ["acme"]
    with sleep.waking("globex"), pytest.raises(redis_lib.exceptions.TimeoutError):
        registry.list_domains()


def test_event_and_summary_passes_go_on_without_it(stack: _Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.event_handlers import delivery
    from motet.core.memory import summaries

    monkeypatch.setattr(delivery, "_no_installs_trimmed_at", {})
    monkeypatch.setattr("motet.core.tenancy.tenant_status.tenant_disabled", lambda tenant: False)
    stack.down.add("globex")
    assert delivery.trim_tenants_without_installs(stack.client, ["globex", "acme"], now=1e9) == 1
    assert delivery._no_installs_trimmed_at == {"acme": 1e9}  # globex's stream is trimmed once it is back
    taken: List[str] = []

    def _take(redis: Any, tenant: str, **_kw: Any) -> List[Any]:
        redis.get(f"{tenant}:roster:ver")
        taken.append(tenant)
        return []

    monkeypatch.setattr(summaries, "take_due", _take)
    summaries.summarize_overdue(stack.client, ["globex", "acme"])
    assert taken == ["acme"]


def test_a_skip_is_logged_once_a_minute_for_each_pass_and_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    said: List[Any] = []
    monkeypatch.setattr(reach.logger, "warning", lambda event, **facts: said.append((event, facts["what"])))
    failed = reach.TenantValkeyUnreachable("down")
    for what in ("event_match", "event_match", "tenant_roster"):
        reach.log_skip(what, "acme", failed)
    assert said == [("tenant_pass_skipped_unreachable", "event_match"),
                    ("tenant_pass_skipped_unreachable", "tenant_roster")]
