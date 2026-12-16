"""
Motet - Tenant Seat Ensure Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-18

Description:
    Unit tests for scale-from-zero seat orchestration: already-seated
    short-circuit, Firecracker blank restore + claim, tenant-snapshot
    restore without a second claim, optional hibernate-on-claim, Docker
    claiming a running blank, the per-tenant ensure lock, ghost roster rows the host is not
    running, desired_workers scale-out, release with keep, tier CPU
    weights, and the fallback when a tenant's snapshot is gone.

Dependencies:
    - pytest
    - motet.core.distributed.seats.tenant
    - tests.fixtures.memory_redis.MemoryRedis: backs the seat registry's Redis store

Usage:
    pytest tests/unit/distributed/test_tenant_seat.py -q

Notes:
    - Autouse fixtures grant the per-tenant ensure lock (Redis SET NX is
      mocked) and back every sync Redis client with a fresh MemoryRedis (the
      seat registry writes records on the claim path).
    - _FakeFirecracker carries the seat capabilities the ensure path looks
      for; _as_firecracker asserts the fake still matches the real backend's
      surface, so a renamed method fails here before it fails on a host.
    - Readiness rows are _Info objects; worker_sleep and portal_run_many are
      patched so waits and gathers run inline; _patch_mint pins the minted
      seat id to core_deadbeef.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, Optional
from unittest.mock import Mock

import pytest

from motet.core.distributed.seats.backends import Capability, SeatStart
from motet.core.distributed.seats.tenant import (
    ensure_tenant_seat,
    mint_tenant_seat_id,
)
from motet.core.distributed.worker_readiness import WorkerState
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.readiness_listings import fleet_readiness


class _Domain:
    tenant_id = "acme"
    manager_id = "mcp-tenant-acme"
    fc_snapshot_id = ""


class _Info:
    def __init__(
        self,
        worker_id: str,
        assigned: Optional[str],
        state: WorkerState = WorkerState.READY,
    ) -> None:
        self.worker_id = worker_id
        self.assigned_tenant_id = assigned
        self.state = state


@pytest.fixture(autouse=True)
def _seat_lock_free(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """The per-tenant ensure lock is Redis SET NX; grant it in unit tests."""
    lock = Mock()
    monkeypatch.setattr(
        "motet.core.distributed.seats.tenant._acquire_seat_lock",
        lambda _tid, _ttl: lock,
    )
    return lock


@pytest.fixture(autouse=True)
def _memory_redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    """The seat registry's Redis store; no test reaches a real server."""
    redis = MemoryRedis()
    monkeypatch.setattr(
        "motet.core.distributed.redis_manager.get_sync_redis_client",
        lambda *_a, **_k: redis,
    )
    return redis


def _patch_domain(monkeypatch: pytest.MonkeyPatch, domain: Any = _Domain()) -> None:
    monkeypatch.setattr(
        "motet.core.tenancy.tenant_domains.TenantDomainRegistry.get_domain",
        lambda self, _tid: domain,
    )
    monkeypatch.setattr(
        "motet.core.tenancy.tenant_domains.TenantDomainRegistry.__init__",
        lambda self, *a, **k: None,
    )


def test_mint_tenant_seat_id_is_core_uuid8() -> None:
    minted = mint_tenant_seat_id()
    assert minted.startswith("core_")
    suffix = minted[len("core_") :]
    assert len(suffix) == 8
    int(suffix, 16)


def test_a_new_seat_id_is_one_the_seat_registry_has_no_record_of(monkeypatch: pytest.MonkeyPatch) -> None:
    """One registry read a candidate, where a start used to list every awake tenant's workers to rule out a clash."""
    from motet.core.distributed.seats import registry as sr

    registry = sr.SeatRegistry(sr.MemorySeatStore())
    registry.record_start("core_aaaaaaaa", role="worker", tenant_id="globex", host_id="h1")
    registry.record_release("core_aaaaaaaa", "hibernated", snapshot_id="tenant-globex-1")  # released: still its id
    monkeypatch.setattr(sr, "get_seat_registry", lambda: registry)
    values = iter(SimpleNamespace(hex=h + ("0" * 24)) for h in ("aaaaaaaa", "bbbbbbbb", "cccccccc"))
    monkeypatch.setattr("motet.core.distributed.seats.tenant.uuid.uuid4", lambda: next(values))

    # Another tenant's seat has the first id, the caller is about to use the second: the third is free.
    assert mint_tenant_seat_id(["core_bbbbbbbb"]) == "core_cccccccc"

    # A registry that cannot be read does not stop a start: the candidate stands.
    class _Down:
        def get(self, seat_id: str) -> None:
            raise ConnectionError("platform Valkey down")

    monkeypatch.setattr(sr, "get_seat_registry", lambda: _Down())
    monkeypatch.setattr("motet.core.distributed.seats.tenant.uuid.uuid4", lambda: SimpleNamespace(hex="d" * 32))
    assert mint_tenant_seat_id() == "core_dddddddd"


def test_mint_tenant_seat_id_skips_roster_collision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    values = iter(
        [
            SimpleNamespace(hex="aaaaaaaa" + ("0" * 24)),
            SimpleNamespace(hex="bbbbbbbb" + ("0" * 24)),
        ]
    )
    monkeypatch.setattr(
        "motet.core.distributed.seats.tenant.uuid.uuid4",
        lambda: next(values),
    )
    assert mint_tenant_seat_id(["core_aaaaaaaa"]) == "core_bbbbbbbb"


def test_already_seated_skips_start(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_domain(monkeypatch)
    existing = _Info("core_aaaaaaaa", "acme")
    readiness = fleet_readiness()
    readiness.get_worker_info.return_value = existing
    readiness.get_all_workers.return_value = {"core_aaaaaaaa": existing}
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service",
        lambda: readiness,
    )
    lifecycle = Mock()
    lifecycle._backend = _plain_backend()
    monkeypatch.setattr(
        "motet.core.distributed.seats.lifecycle.get_lifecycle_service",
        lambda: lifecycle,
    )

    result = ensure_tenant_seat(tenant_id="acme", claim_blank=Mock())
    assert result["path"] == "already_seated"
    assert result["worker_id"] == "core_aaaaaaaa"
    assert result["claimed"] is False
    lifecycle.start_worker.assert_not_called()


def test_a_seat_start_lists_and_publishes_its_own_tenant_not_the_fleet(monkeypatch: pytest.MonkeyPatch) -> None:
    """A start's cost does not grow with the fleet: it reads its tenant's workers and publishes its tenant's roster.

    A burst of starts each listing every awake tenant's workers and
    rewriting every roster held the platform workers' loops (measured on
    dev-ovh on 2026-11-18: the two were 59% and 29% of the blocked time).
    """
    from motet.core.distributed.seats import tenant as seat_tenant

    _patch_domain(monkeypatch)
    existing = _Info("core_aaaaaaaa", "acme")
    readiness = Mock()
    readiness.get_worker_info.return_value = existing
    readiness.get_tenant_workers.side_effect = lambda tenant: {"core_aaaaaaaa": existing} if tenant == "acme" else {}
    readiness.get_all_workers.side_effect = AssertionError("a seat start listed the whole fleet")
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: readiness)
    lifecycle = Mock()
    lifecycle._backend = _plain_backend()
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: lifecycle)
    published = []
    monkeypatch.setattr(seat_tenant, "publish_now", lambda reason, **kw: published.append((reason, kw)))

    assert ensure_tenant_seat(tenant_id="acme", claim_blank=Mock())["path"] == "already_seated"

    assert published == [("ensure_tenant_seat", {"tenant_id": "acme"})]
    assert {call.args for call in readiness.get_tenant_workers.call_args_list} == {("acme",)}


def test_every_listing_and_publish_in_the_seat_module_is_one_tenants() -> None:
    """A start, release, retire or roll here is one tenant's: none lists or republishes the fleet.

    The fleet's listing and the full publish each cost a round trip to
    every awake tenant, so one written back into a per-tenant path makes a
    burst of them cost the fleet squared. A new seat's id is checked
    against the seat registry's record of it, not a listing of workers.
    """
    import ast
    import inspect

    from motet.core.distributed.seats import tenant as seat_tenant

    fleet_listings: Dict[str, int] = {}
    fleet_publishes = []
    for func in ast.walk(ast.parse(inspect.getsource(seat_tenant))):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(func):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name == "get_all_workers":
                fleet_listings[func.name] = fleet_listings.get(func.name, 0) + 1
            if name == "publish_now" and "tenant_id" not in {k.arg for k in node.keywords}:
                fleet_publishes.append((func.name, node.lineno))
    assert fleet_listings == {}
    assert fleet_publishes == []


class _FakeFirecracker:
    """Stand-in with a Firecracker host's capabilities (a shelf).

    ``start_seat`` records every ``SeatStart`` and forwards it to a Mock per
    kind of start (a worker from the tenant shelf, a blank) in
    the shape the tests assert on: the seat, the tenant and the sizing that
    reached the backend. ``hibernate_seat`` is the ``hibernate_worker`` Mock.
    """

    registry_host_id = "fc-host-1"

    def __init__(self) -> None:
        self.capabilities = frozenset({Capability.HIBERNATE, Capability.HOST_OBSERVATION})
        self.tenant_snapshot_id = Mock(return_value=None)
        self.start_tenant_seat = Mock(return_value={"success": True, "shelf": "tenant"})
        self.start_worker = Mock(return_value={"success": True, "shelf": "blank"})
        self.hibernate_worker = Mock(
            return_value={"success": True, "snapshot_id": "tenant-acme"}
        )
        self.starts: list = []

    def vault_mode(self) -> str:
        return "master_key"

    def seat_capabilities(self, seat_id: str) -> frozenset:
        return self.capabilities

    def running_seat_ids(self) -> Optional[set]:
        return None

    def start_seat(self, start: SeatStart) -> Dict[str, Any]:
        self.starts.append(start)
        sizing = {k: v for k, v in (("concurrency", start.concurrency), ("cpu_weight", start.cpu_weight)) if v}
        assert start.role == "worker", f"a tenant ensure starts worker seats only, not a {start.role} seat"
        if start.blank:
            return self.start_worker(start.seat_id, tenant_id=start.tenant_id, **sizing)
        return self.start_tenant_seat(start.seat_id, start.tenant_id, **sizing)

    def hibernate_seat(self, seat_id: str, tenant_id: str, *, force: bool = False) -> Dict[str, Any]:
        # The MCP server seat tests give the fake a ``hibernate_mcp_server_seat`` Mock; every other seat is a worker's.
        mock = getattr(self, "hibernate_mcp_server_seat", None) if seat_id.startswith("mcp_") else None
        return {**(mock or self.hibernate_worker)(seat_id, tenant_id), "outcome": "hibernated"}

    def forget_tenant_snapshot(self, tenant_id: str) -> None:
        return None


def _plain_backend() -> SimpleNamespace:
    """A backend with no shelf and nothing to say (Docker-shaped), for paths that never start a seat."""
    return SimpleNamespace(capabilities=frozenset(), seat_capabilities=lambda seat_id: frozenset(),
                           vault_mode=lambda: "master_key", running_seat_ids=lambda: None,
                           registry_host_id="docker-local",
                           start_seat=lambda start: {"success": False, "error": f"no {start.role} seat here"})


def _as_firecracker(backend: _FakeFirecracker, monkeypatch: pytest.MonkeyPatch) -> None:
    """Assert the fake keeps the contract the seat paths use: it shelves, and starts any role."""
    assert Capability.HIBERNATE in backend.capabilities and callable(backend.start_seat) and callable(backend.hibernate_seat)


def _patch_mint(monkeypatch: pytest.MonkeyPatch, seat_id: str = "core_deadbeef") -> str:
    monkeypatch.setattr(
        "motet.core.distributed.seats.tenant.mint_tenant_seat_id",
        lambda _existing=None: seat_id,
    )
    return seat_id


def test_firecracker_blank_restores_and_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_domain(monkeypatch)
    _patch_mint(monkeypatch)
    backend = _FakeFirecracker()
    backend.tenant_snapshot_id.return_value = None
    _as_firecracker(backend, monkeypatch)
    lifecycle = Mock()
    lifecycle._backend = backend
    lifecycle.start_worker.return_value = {
        "success": True,
        "method": "firecracker",
        "shelf": "blank",
        "snapshot_id": "blank",
        "slot": 1,
    }
    lifecycle._stamp_lifecycle = Mock()
    monkeypatch.setattr(
        "motet.core.distributed.seats.lifecycle.get_lifecycle_service",
        lambda: lifecycle,
    )

    blank = _Info("core_deadbeef", "unassigned", WorkerState.READY)
    claimed = _Info("core_deadbeef", "acme")
    claims: list[tuple[str, str]] = []

    def _get_info(worker_id: str) -> Optional[_Info]:
        if worker_id != "core_deadbeef":
            return None
        return claimed if claims else blank

    readiness = fleet_readiness()
    readiness.get_worker_info.side_effect = _get_info
    readiness.get_all_workers.return_value = {}
    readiness.register_worker = Mock()
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service",
        lambda: readiness,
    )
    monkeypatch.setattr(
        "motet.core.distributed.seats.tenant.worker_sleep",
        lambda _s: None,
    )

    def _claim(worker_id: str, tenant_id: str) -> Dict[str, Any]:
        claims.append((worker_id, tenant_id))
        return {"worker_id": worker_id, "claimed": True}

    result = ensure_tenant_seat(tenant_id="acme", claim_blank=_claim)
    assert result["path"] == "restore_blank_and_claim"
    assert set(result["timings"]) == {"start_s", "stamp_s", "wait_unassigned_s", "wait_ready_s", "claim_s", "wait_assigned_s"}
    assert result["worker_id"] == "core_deadbeef"
    assert result["claimed"] is True
    assert claims == [("core_deadbeef", "acme")]
    lifecycle.start_worker.assert_called_once_with("core_deadbeef", tenant_id="acme", cpu_weight=100)
    # A worker seat and nothing else: the tenant's MCP servers start their seats on their first call.
    assert backend.starts == [] and "manager" not in result


def test_firecracker_tenant_snapshot_skips_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_domain(monkeypatch)
    _patch_mint(monkeypatch)
    backend = _FakeFirecracker()
    backend.tenant_snapshot_id.return_value = "tenant-acme"
    backend.start_tenant_seat.return_value = {
        "success": True,
        "method": "firecracker",
        "shelf": "tenant",
        "snapshot_id": "tenant-acme",
        "slot": 3,
    }
    _as_firecracker(backend, monkeypatch)
    lifecycle = Mock()
    lifecycle._backend = backend
    lifecycle._stamp_lifecycle = Mock()
    monkeypatch.setattr(
        "motet.core.distributed.seats.lifecycle.get_lifecycle_service",
        lambda: lifecycle,
    )
    seated = _Info("core_deadbeef", "acme")
    readiness = fleet_readiness()
    readiness.get_worker_info.side_effect = lambda wid: seated if wid == "core_deadbeef" else None
    readiness.get_all_workers.return_value = {}
    readiness.register_worker = Mock()
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service",
        lambda: readiness,
    )
    monkeypatch.setattr(
        "motet.core.distributed.seats.tenant.worker_sleep",
        lambda _s: None,
    )
    claim = Mock()

    result = ensure_tenant_seat(tenant_id="acme", claim_blank=claim)
    assert result["path"] == "restore_tenant"
    assert set(result["timings"]) == {"start_s", "stamp_s", "wait_assigned_s"}
    assert result["claimed"] is False
    claim.assert_not_called()
    backend.start_tenant_seat.assert_called_once_with("core_deadbeef", "acme", cpu_weight=100)
    lifecycle.start_worker.assert_not_called()


def test_firecracker_reuses_running_blank(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_domain(monkeypatch)
    backend = _FakeFirecracker()
    _as_firecracker(backend, monkeypatch)
    lifecycle = Mock()
    lifecycle._backend = backend
    monkeypatch.setattr(
        "motet.core.distributed.seats.lifecycle.get_lifecycle_service",
        lambda: lifecycle,
    )
    blank = _Info("core_7140fd62", "unassigned")
    claimed = _Info("core_7140fd62", "acme")
    claims: list[tuple[str, str]] = []

    def _get_info(worker_id: str) -> Optional[_Info]:
        if worker_id != "core_7140fd62":
            return None
        return claimed if claims else blank

    readiness = fleet_readiness()
    readiness.get_worker_info.side_effect = _get_info
    readiness.get_all_workers.return_value = {"core_7140fd62": blank}
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service",
        lambda: readiness,
    )
    monkeypatch.setattr(
        "motet.core.distributed.seats.tenant.worker_sleep",
        lambda _s: None,
    )

    def _claim(worker_id: str, tenant_id: str) -> Dict[str, Any]:
        claims.append((worker_id, tenant_id))
        return {"worker_id": worker_id, "claimed": True}

    result = ensure_tenant_seat(tenant_id="acme", claim_blank=_claim)
    assert result["path"] == "claim_running_blank"
    assert result["worker_id"] == "core_7140fd62"
    assert claims == [("core_7140fd62", "acme")]
    lifecycle.start_worker.assert_not_called()
    assert backend.starts == [] and "manager" not in result


def test_docker_claims_running_blank(monkeypatch: pytest.MonkeyPatch) -> None:
    """A running blank is claimed, never minted over: the ensure waits for its row, claims it and waits for the assignment."""
    _patch_domain(monkeypatch)
    blank = _Info("core_worker1", "unassigned")
    readiness = fleet_readiness()
    readiness.get_worker_info.side_effect = lambda wid: blank if wid == "core_worker1" else None
    readiness.get_all_workers.return_value = {"core_worker1": blank}
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service",
        lambda: readiness,
    )
    lifecycle = Mock()
    lifecycle._backend = _plain_backend()  # no shelf: Docker-shaped
    monkeypatch.setattr(
        "motet.core.distributed.seats.lifecycle.get_lifecycle_service",
        lambda: lifecycle,
    )
    claim = Mock(side_effect=lambda wid, tid: setattr(blank, "assigned_tenant_id", tid) or {"ok": True})

    result = ensure_tenant_seat(tenant_id="acme", claim_blank=claim, wait_timeout_seconds=2)
    assert result["path"] == "claim_running_blank"
    assert result["worker_id"] == "core_worker1"
    claim.assert_called_once_with("core_worker1", "acme")
    lifecycle._backend.start_seat = Mock()
    assert not lifecycle.start_worker.called


def _seated_firecracker(monkeypatch: pytest.MonkeyPatch) -> _FakeFirecracker:
    """Already-seated tenant on the Firecracker backend (nothing is left to start)."""
    _patch_domain(monkeypatch)
    backend = _FakeFirecracker()
    _as_firecracker(backend, monkeypatch)
    existing = _Info("core_aaaaaaaa", "acme")
    readiness = fleet_readiness()
    readiness.get_worker_info.return_value = existing
    readiness.get_all_workers.return_value = {"core_aaaaaaaa": existing}
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service",
        lambda: readiness,
    )
    lifecycle = Mock()
    lifecycle._backend = backend
    monkeypatch.setattr(
        "motet.core.distributed.seats.lifecycle.get_lifecycle_service",
        lambda: lifecycle,
    )
    return backend


def test_ensure_is_serialized_per_tenant(
    monkeypatch: pytest.MonkeyPatch, _seat_lock_free: Mock
) -> None:
    keys: list = []

    def _acquire(tid: str, ttl: int):
        keys.append((tid, ttl))
        return _seat_lock_free

    monkeypatch.setattr("motet.core.distributed.seats.tenant._acquire_seat_lock", _acquire)
    _seated_firecracker(monkeypatch)
    ensure_tenant_seat(tenant_id="ACME", claim_blank=Mock(), wait_timeout_seconds=90.0)
    assert keys == [("acme", 330)]
    _seat_lock_free.release_sync.assert_called_once()


def test_ensure_waits_then_fails_when_tenant_is_locked_elsewhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts: list = []
    monkeypatch.setattr(
        "motet.core.distributed.seats.tenant._acquire_seat_lock",
        lambda tid, ttl: attempts.append(tid) or None,
    )
    monkeypatch.setattr("motet.core.distributed.seats.tenant.worker_sleep", lambda _s: None)
    clock = iter([0.0, 0.0, 0.4, 0.9, 1.5])
    monkeypatch.setattr("motet.core.distributed.seats.tenant.time.monotonic", lambda: next(clock))
    backend = _seated_firecracker(monkeypatch)
    with pytest.raises(RuntimeError, match="already in progress"):
        ensure_tenant_seat(tenant_id="acme", claim_blank=Mock(), wait_timeout_seconds=1.0)
    assert len(attempts) >= 2
    assert backend.starts == []


def test_an_already_seated_tenant_starts_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _seated_firecracker(monkeypatch)
    result = ensure_tenant_seat(tenant_id="acme", claim_blank=Mock())
    assert result["path"] == "already_seated" and "manager" not in result
    assert backend.starts == []


def test_a_tenants_valkey_is_asked_to_wake_before_the_seat_start_first_reads_it(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The domain record is the seat start's first read of the tenant's own Valkey, and the shared-bundles check
    its second. The wake is asked for before either, and the domain is read with the portal-aware client, so the
    wait for a sleeping Valkey is not the worker's loop's."""
    from motet.core.distributed.redis_manager import PortalRedisClient
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry

    order: list = []
    clients: list = []
    _seated_firecracker(monkeypatch)
    domain = TenantDomainRegistry.get_domain  # the stand-in the fixture set: a class attribute taking (self, tid)

    def _get_domain(self: Any, tid: str) -> Any:
        order.append(("domain", tid))
        return domain(self, tid)

    monkeypatch.setattr("motet.core.tenancy.tenant_domains.TenantDomainRegistry.get_domain", _get_domain)
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.TenantDomainRegistry.__init__",
                        lambda self, *a, **k: clients.append(a[0] if a else k.get("redis_client")))
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.request_wake_if_asleep",
                        lambda tid: order.append(("wake", tid)) or True)
    monkeypatch.setattr("motet.core.distributed.seats.tenant._ensure_shared_bundles",
                        lambda tid: order.append(("shared_bundles", tid)))
    ensure_tenant_seat(tenant_id="acme", claim_blank=Mock())
    assert order == [("wake", "acme"), ("domain", "acme"), ("shared_bundles", "acme")]
    # The registry that read the domain was handed the portal-aware client, not left to its blocking one.
    assert isinstance(clients[0], PortalRedisClient)


def test_every_seat_start_in_the_module_reads_its_tenants_domain_off_the_loop() -> None:
    """A tenant's, a bundle's, a media and a device seat's start, and a released seat's start again, all read the
    domain through ``_tenant_domain``. A registry built with no client anywhere else in the module would read the
    tenant's Valkey on its blocking client and hold the worker's loop while a sleeping one wakes."""
    import ast
    import inspect

    from motet.core.distributed.seats import tenant as seat_tenant

    tree = ast.parse(inspect.getsource(seat_tenant))
    built = {}
    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(function):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "TenantDomainRegistry":
                built.setdefault(function.name, []).append(len(node.args) + len(node.keywords))
    # One place builds the registry, and it hands it a client.
    assert built == {"_tenant_domain": [1]}
    readers = {function.name for function in ast.walk(tree)
               if isinstance(function, ast.FunctionDef)
               for node in ast.walk(function)
               if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_tenant_domain"}
    assert readers == {"ensure_tenant_seat", "ensure_bundle_seat", "_rewake_bundle_seat", "_ensure_side_seats",
                       "_rewake_on_demand_seat"}


def test_hibernate_on_claim_after_blank_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOTET_FC_HIBERNATE_ON_CLAIM", "1")
    _patch_domain(monkeypatch)
    _patch_mint(monkeypatch)
    backend = _FakeFirecracker()
    _as_firecracker(backend, monkeypatch)
    lifecycle = Mock()
    lifecycle._backend = backend
    lifecycle.start_worker.return_value = {
        "success": True,
        "method": "firecracker",
        "shelf": "blank",
        "snapshot_id": "blank",
        "slot": 1,
    }
    lifecycle._stamp_lifecycle = Mock()
    monkeypatch.setattr(
        "motet.core.distributed.seats.lifecycle.get_lifecycle_service",
        lambda: lifecycle,
    )
    blank = _Info("core_deadbeef", "unassigned", WorkerState.READY)
    claimed = _Info("core_deadbeef", "acme")
    claims: list[tuple[str, str]] = []

    def _get_info(worker_id: str) -> Optional[_Info]:
        if worker_id != "core_deadbeef":
            return None
        return claimed if claims else blank

    readiness = fleet_readiness()
    readiness.get_worker_info.side_effect = _get_info
    readiness.get_all_workers.return_value = {}
    readiness.register_worker = Mock()
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service",
        lambda: readiness,
    )
    monkeypatch.setattr(
        "motet.core.distributed.seats.tenant.worker_sleep",
        lambda _s: None,
    )

    def _claim(worker_id: str, tenant_id: str) -> Dict[str, Any]:
        claims.append((worker_id, tenant_id))
        return {"worker_id": worker_id, "claimed": True}

    result = ensure_tenant_seat(tenant_id="acme", claim_blank=_claim)
    assert result["path"] == "claim_and_hibernate"
    assert result["shelf"] == "tenant"
    assert result["snapshot_id"] == "tenant-acme"
    assert result["hibernate"]["success"] is True
    backend.hibernate_worker.assert_called_once_with("core_deadbeef", "acme")


def test_hibernate_on_claim_after_running_blank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOTET_FC_HIBERNATE_ON_CLAIM", "1")
    _patch_domain(monkeypatch)
    backend = _FakeFirecracker()
    _as_firecracker(backend, monkeypatch)
    lifecycle = Mock()
    lifecycle._backend = backend
    monkeypatch.setattr(
        "motet.core.distributed.seats.lifecycle.get_lifecycle_service",
        lambda: lifecycle,
    )
    blank = _Info("core_7140fd62", "unassigned")
    claimed = _Info("core_7140fd62", "acme")
    claims: list[tuple[str, str]] = []

    def _get_info(worker_id: str) -> Optional[_Info]:
        if worker_id != "core_7140fd62":
            return None
        return claimed if claims else blank

    readiness = fleet_readiness()
    readiness.get_worker_info.side_effect = _get_info
    readiness.get_all_workers.return_value = {"core_7140fd62": blank}
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service",
        lambda: readiness,
    )
    monkeypatch.setattr(
        "motet.core.distributed.seats.tenant.worker_sleep",
        lambda _s: None,
    )

    def _claim(worker_id: str, tenant_id: str) -> Dict[str, Any]:
        claims.append((worker_id, tenant_id))
        return {"worker_id": worker_id, "claimed": True}

    result = ensure_tenant_seat(tenant_id="acme", claim_blank=_claim)
    assert result["path"] == "claim_and_hibernate"
    assert result["snapshot_id"] == "tenant-acme"
    backend.hibernate_worker.assert_called_once_with("core_7140fd62", "acme")


def test_hibernate_on_claim_skipped_for_tenant_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOTET_FC_HIBERNATE_ON_CLAIM", "1")
    _patch_domain(monkeypatch)
    _patch_mint(monkeypatch)
    backend = _FakeFirecracker()
    backend.tenant_snapshot_id.return_value = "tenant-acme"
    backend.start_tenant_seat.return_value = {
        "success": True,
        "method": "firecracker",
        "shelf": "tenant",
        "snapshot_id": "tenant-acme",
        "slot": 3,
    }
    _as_firecracker(backend, monkeypatch)
    lifecycle = Mock()
    lifecycle._backend = backend
    lifecycle._stamp_lifecycle = Mock()
    monkeypatch.setattr(
        "motet.core.distributed.seats.lifecycle.get_lifecycle_service",
        lambda: lifecycle,
    )
    seated = _Info("core_deadbeef", "acme")
    readiness = fleet_readiness()
    readiness.get_worker_info.side_effect = (
        lambda wid: seated if wid == "core_deadbeef" else None
    )
    readiness.get_all_workers.return_value = {}
    readiness.register_worker = Mock()
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service",
        lambda: readiness,
    )
    monkeypatch.setattr(
        "motet.core.distributed.seats.tenant.worker_sleep",
        lambda _s: None,
    )

    result = ensure_tenant_seat(tenant_id="acme", claim_blank=Mock())
    assert result["path"] == "restore_tenant"
    backend.hibernate_worker.assert_not_called()


def _ghost_setup(monkeypatch: pytest.MonkeyPatch, running):
    from motet.core.distributed.seats import tenant as tenant_seat
    backend = _FakeFirecracker()
    backend.running_seat_ids = Mock(return_value=running)
    _as_firecracker(backend, monkeypatch)
    lifecycle = Mock()
    lifecycle._backend = backend
    monkeypatch.setattr(
        "motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: lifecycle
    )
    row = _Info("core_aaaaaaaa", "acme")
    row.lifecycle_backend = "firecracker"
    return tenant_seat, row


def test_ghost_seat_is_a_firecracker_row_the_host_is_not_running(monkeypatch: pytest.MonkeyPatch) -> None:
    """An agent restart kills its VMs; their roster rows must not read as seated."""
    tenant_seat, row = _ghost_setup(monkeypatch, running={"core_other"})
    assert tenant_seat._is_ghost_seat(row) is True


def test_running_or_unknown_host_state_keeps_the_row(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant_seat, row = _ghost_setup(monkeypatch, running={"core_aaaaaaaa"})
    assert tenant_seat._is_ghost_seat(row) is False
    tenant_seat, row = _ghost_setup(monkeypatch, running=None)  # agent unreachable
    assert tenant_seat._is_ghost_seat(row) is False
    row.lifecycle_backend = "docker"
    assert tenant_seat._is_ghost_seat(row) is False


def test_already_seated_on_a_ghost_row_removes_it_and_reseats(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_domain(monkeypatch)
    tenant_seat, ghost = _ghost_setup(monkeypatch, running=set())
    readiness = fleet_readiness()
    readiness.get_worker_info.return_value = ghost
    readiness.get_all_workers.return_value = {"core_aaaaaaaa": ghost}
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service", lambda: readiness
    )

    class _Reseat(Exception):
        pass

    def _past_the_guard(*_a, **_k):
        raise _Reseat()

    # Anything after the already-seated branch proves the ghost was not trusted.
    monkeypatch.setattr(tenant_seat, "_find_blank_to_claim", _past_the_guard)
    with pytest.raises(_Reseat):
        ensure_tenant_seat(tenant_id="acme", claim_blank=Mock())
    readiness.remove_worker.assert_called_once_with("core_aaaaaaaa")


def test_blank_picker_skips_and_removes_ghost_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stopped test seat's unassigned row must not be claimed: the claim waits 8 minutes."""
    tenant_seat, _row = _ghost_setup(monkeypatch, running={"core_live"})
    ghost = _Info("core_fc_test_2", "unassigned")
    ghost.lifecycle_backend = "firecracker"
    live = _Info("core_live", "unassigned")
    live.lifecycle_backend = "firecracker"
    docker_row = _Info("core_docker", "acme")
    readiness = fleet_readiness()
    readiness.get_all_workers.return_value = {
        "core_fc_test_2": ghost, "core_docker": docker_row, "core_live": live,
    }
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service", lambda: readiness
    )
    assert tenant_seat._find_blank_to_claim(None) == "core_live"
    readiness.remove_worker.assert_called_once_with("core_fc_test_2")
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service

    assert get_lifecycle_service()._backend.running_seat_ids.call_count == 1


def test_blank_picker_skips_unstamped_rows_the_host_is_not_running(monkeypatch: pytest.MonkeyPatch) -> None:
    """core_fc_golden_blank: registered by the golden boot, never stamped, never running."""
    tenant_seat, _row = _ghost_setup(monkeypatch, running={"core_live"})
    golden = _Info("core_fc_golden_blank", "unassigned")  # no lifecycle_backend stamp
    live = _Info("core_live", "unassigned")
    live.lifecycle_backend = "firecracker"
    readiness = fleet_readiness()
    readiness.get_all_workers.return_value = {"core_fc_golden_blank": golden, "core_live": live}
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service", lambda: readiness
    )
    assert tenant_seat._find_blank_to_claim(None) == "core_live"
    readiness.remove_worker.assert_not_called()  # not ours to delete


def test_blank_picker_trusts_the_roster_when_the_host_cannot_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant_seat, _row = _ghost_setup(monkeypatch, running=None)
    blank = _Info("core_any", "unassigned")
    readiness = fleet_readiness()
    readiness.get_all_workers.return_value = {"core_any": blank}
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service", lambda: readiness
    )
    assert tenant_seat._find_blank_to_claim(None) == "core_any"


@pytest.mark.parametrize("has_snapshot", [True, False])
def test_firecracker_seat_start_carries_the_tenants_slots_per_worker(
    monkeypatch: pytest.MonkeyPatch, has_snapshot: bool
) -> None:
    """ADR-0151 slots_per_worker reaches the seat with its wake on both shelves; the
    golden's identity holds one default for every tenant."""

    class _SizedDomain(_Domain):
        slots_per_worker = 200

    _patch_domain(monkeypatch, _SizedDomain())
    _patch_mint(monkeypatch)
    backend = _FakeFirecracker()
    backend.tenant_snapshot_id.return_value = "tenant-acme" if has_snapshot else None
    _as_firecracker(backend, monkeypatch)
    lifecycle = Mock()
    lifecycle._backend = backend
    lifecycle._stamp_lifecycle = Mock()
    lifecycle.start_worker.return_value = {"success": True, "shelf": "blank"}
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: lifecycle)
    blank = _Info("core_deadbeef", "unassigned", WorkerState.READY)
    claimed = _Info("core_deadbeef", "acme")
    claims: list = []

    def _get_info(worker_id: str) -> Optional[_Info]:
        if worker_id != "core_deadbeef":
            return None
        return claimed if (claims or has_snapshot) else blank

    readiness = fleet_readiness()
    readiness.get_worker_info.side_effect = _get_info
    readiness.get_all_workers.return_value = {}
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: readiness)
    monkeypatch.setattr("motet.core.distributed.seats.tenant.worker_sleep", lambda _s: None)

    def _claim(worker_id: str, tenant_id: str) -> Dict[str, Any]:
        claims.append((worker_id, tenant_id))
        return {"worker_id": worker_id, "claimed": True}

    ensure_tenant_seat(tenant_id="acme", claim_blank=_claim)
    if has_snapshot:
        backend.start_tenant_seat.assert_called_once_with("core_deadbeef", "acme", concurrency=200, cpu_weight=100)
    else:
        lifecycle.start_worker.assert_called_once_with("core_deadbeef", concurrency=200, tenant_id="acme", cpu_weight=100)


def test_a_superseded_mcp_server_seat_release_never_reaches_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed.seats import registry as sr
    from motet.core.distributed.seats import tenant as ts

    registry = sr.SeatRegistry(sr.MemorySeatStore())
    registry.record_start("mcp_1", role="mcp_server", tenant_id="acme", host_id="h1")  # generation 1
    registry.touch("mcp_1")  # ensured again: generation 2
    sr.set_seat_registry(registry)
    backend = _FakeFirecracker()
    backend.hibernate_mcp_server_seat = Mock(return_value={"success": True, "snapshot_id": "s"})
    _as_firecracker(backend, monkeypatch)
    lifecycle = Mock()
    lifecycle._backend = backend
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: lifecycle)
    try:
        stale = ts.release_mcp_server_seat(seat_id="mcp_1", tenant_id="acme", generation=1)
        assert stale["note"] == "superseded_by_a_newer_ensure"
        backend.hibernate_mcp_server_seat.assert_not_called()
        ts.release_mcp_server_seat(seat_id="mcp_1", tenant_id="acme", generation=2)  # the current one goes through
        backend.hibernate_mcp_server_seat.assert_called_once_with("mcp_1", "acme")
    finally:
        sr.set_seat_registry(None)


def _multi_seat_lab(monkeypatch: pytest.MonkeyPatch, desired: int, *, firecracker: bool = True):
    """A tenant with a warm snapshot, whose every started seat shows up assigned on the roster."""
    import itertools

    class _Sized(_Domain):
        desired_workers = desired

    _patch_domain(monkeypatch, _Sized())
    counter = itertools.count(1)
    monkeypatch.setattr(
        "motet.core.distributed.seats.tenant.mint_tenant_seat_id", lambda _existing=None: f"core_seat{next(counter)}"
    )
    backend = _FakeFirecracker()
    backend.tenant_snapshot_id.return_value = "tenant-acme"
    if firecracker:
        _as_firecracker(backend, monkeypatch)
    lifecycle = Mock()
    lifecycle._backend = backend
    lifecycle._stamp_lifecycle = Mock()
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: lifecycle)
    started: list = []
    backend.start_tenant_seat.side_effect = lambda wid, tid, **kw: (started.append(wid), {"success": True, "shelf": "tenant"})[1]
    readiness = fleet_readiness()
    readiness.get_worker_info.side_effect = lambda wid: _Info(wid, "acme") if wid in started else None
    readiness.get_all_workers.side_effect = lambda: {wid: _Info(wid, "acme") for wid in started}
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: readiness)
    monkeypatch.setattr("motet.core.distributed.seats.tenant.worker_sleep", lambda _s: None)
    monkeypatch.setattr("motet.core.distributed.seats.tenant._is_ghost_seat", lambda info, **k: False)
    return backend, started


def test_ensure_brings_a_firecracker_tenant_to_its_desired_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR-0151's desired_workers was stored and settable and read by nothing. Seats are
    interchangeable clones of the tenant's one snapshot: no seat index (seat-roles note §3.8)."""
    backend, started = _multi_seat_lab(monkeypatch, desired=3)
    result = ensure_tenant_seat(tenant_id="acme", claim_blank=Mock())
    # The additional ids are minted before anything starts and the three
    # ensures run together, so the order of the starts is not fixed.
    assert sorted(started) == ["core_seat1", "core_seat2", "core_seat3"]
    assert result["worker_id"] in started  # the first seat's answer is unchanged in shape for existing callers
    assert (result["desired_workers"], result["seat_count"]) == (3, 3)
    assert sorted(s["worker_id"] for s in result["seats"]) == sorted(started)
    assert sorted(c.args for c in backend.start_tenant_seat.call_args_list) == sorted((w, "acme") for w in started)
    assert {c.kwargs["cpu_weight"] for c in backend.start_tenant_seat.call_args_list} == {100}  # the tenant's tier
    # Again: already at three, nothing more is started.
    again = ensure_tenant_seat(tenant_id="acme", claim_blank=Mock())
    assert len(started) == 3 and again["path"] == "already_seated" and again["seat_count"] == 3


def test_desired_workers_is_capped_by_the_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_FC_MAX_SEATS_PER_TENANT", "2")
    _backend, started = _multi_seat_lab(monkeypatch, desired=9)
    result = ensure_tenant_seat(tenant_id="acme", claim_blank=Mock())
    assert len(started) == 2 and result["seats_wanted"] == 2 and result["seats_capped_by"] == "MOTET_FC_MAX_SEATS_PER_TENANT"


def test_a_failing_additional_seat_does_not_fail_the_ensure(monkeypatch: pytest.MonkeyPatch) -> None:
    backend, started = _multi_seat_lab(monkeypatch, desired=3)
    real = backend.start_tenant_seat.side_effect

    def _one_additional_fails(wid, tid, **kw):
        if wid == "core_seat1":  # minted first, so an additional seat; the first ensure mints its own id last
            return {"success": False, "error": "no free slot"}
        return real(wid, tid, **kw)

    backend.start_tenant_seat.side_effect = _one_additional_fails
    result = ensure_tenant_seat(tenant_id="acme", claim_blank=Mock())
    assert result["worker_id"] != "core_seat1" and result["seat_count"] == 2  # the tenant has its seats bar one
    assert "no free slot" in result["additional_seat_error"]


def test_an_explicit_worker_id_and_a_non_firecracker_backend_stay_single_seat(monkeypatch: pytest.MonkeyPatch) -> None:
    _backend, started = _multi_seat_lab(monkeypatch, desired=3)
    result = ensure_tenant_seat(tenant_id="acme", worker_id="core_mine", claim_blank=Mock())
    assert started == ["core_mine"] and "seats" not in result


def test_release_hibernates_one_seat_and_terminates_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    """One snapshot per tenant: going to zero refreshes it from one seat; the others just stop."""
    from motet.core.distributed.seats import tenant as ts

    backend, started = _multi_seat_lab(monkeypatch, desired=3)
    ensure_tenant_seat(tenant_id="acme", claim_blank=Mock())
    from motet.core.distributed.seats import lifecycle as seat_lifecycle
    lifecycle = seat_lifecycle.get_lifecycle_service()
    lifecycle.stop_worker.return_value = {"success": True}
    backend.hibernate_worker.return_value = {"success": True, "snapshot_id": "tenant-acme-9"}

    scaled = ts.release_tenant_seats(tenant_id="acme", keep=1)
    assert scaled["kept"] == ["core_seat1"] and scaled["hibernated"] is None  # the seat that stays keeps the tenant warm
    assert scaled["discarded"] == ["core_seat2", "core_seat3"]
    backend.hibernate_worker.assert_not_called()

    lifecycle.stop_worker.reset_mock()
    gone = ts.release_tenant_seats(tenant_id="acme")
    assert gone["hibernated"] == "core_seat1" and gone["snapshot_id"] == "tenant-acme-9"
    assert gone["discarded"] == ["core_seat2", "core_seat3"]  # the fake roster still lists them
    backend.hibernate_worker.assert_called_once_with("core_seat1", "acme")


def test_tier_maps_to_a_cpu_weight(monkeypatch: pytest.MonkeyPatch) -> None:
    """cgroup v2 cpu.weight is proportional and only bites under contention. Tier is a free-form
    string on the domain record, so the map is configuration, not an invented plan ladder."""
    from motet.core.distributed.seats.tenant import tier_cpu_weight

    monkeypatch.delenv("MOTET_FC_TIER_CPU_WEIGHTS", raising=False)
    assert tier_cpu_weight("standard") == 100
    assert tier_cpu_weight("a-tier-nobody-configured") == 100  # never starved by default
    assert tier_cpu_weight(None) == 100
    monkeypatch.setenv("MOTET_FC_TIER_CPU_WEIGHTS", "free=25,premium=400,broken=x")
    assert (tier_cpu_weight("free"), tier_cpu_weight("premium"), tier_cpu_weight("Premium")) == (25, 400, 400)
    assert tier_cpu_weight("standard") == 100 and tier_cpu_weight("broken") == 100



def test_a_tenant_whose_snapshot_is_gone_is_still_seatable(monkeypatch: pytest.MonkeyPatch) -> None:
    """dev-ec2: the recorded handle named a snapshot the host no longer had, the start was refused
    outright ("is not on this host's shelf") and the tenant could not be seated at all."""
    _patch_domain(monkeypatch)
    _patch_mint(monkeypatch)
    backend = _FakeFirecracker()
    backend.tenant_snapshot_id.return_value = "tenant-acme-gone"
    backend.start_tenant_seat.return_value = {
        "success": False, "error": "snapshot 'tenant-acme-gone' is not on this host's shelf",
    }
    backend.forget_tenant_snapshot = Mock()
    _as_firecracker(backend, monkeypatch)
    lifecycle = Mock()
    lifecycle._backend = backend
    lifecycle._stamp_lifecycle = Mock()
    lifecycle.start_worker.return_value = {"success": True, "shelf": "blank"}
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: lifecycle)

    blank = _Info("core_deadbeef", "unassigned", WorkerState.READY)
    claimed = _Info("core_deadbeef", "acme")
    claims: list = []
    readiness = fleet_readiness()
    readiness.get_worker_info.side_effect = lambda wid: (claimed if claims else blank) if wid == "core_deadbeef" else None
    readiness.get_all_workers.return_value = {}
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: readiness)
    monkeypatch.setattr("motet.core.distributed.seats.tenant.worker_sleep", lambda _s: None)

    result = ensure_tenant_seat(tenant_id="acme", claim_blank=lambda w, t: claims.append(w) or {"claimed": True})
    assert result["path"] == "restore_blank_and_claim"  # a tenant that never hibernated takes this path too
    assert result["worker_id"] == "core_deadbeef" and claims == ["core_deadbeef"]
    backend.forget_tenant_snapshot.assert_called_once_with("acme")  # the stale handle goes



def test_a_tenant_whose_version_host_is_full_wakes_a_blank_placed_by_load(monkeypatch: pytest.MonkeyPatch) -> None:
    """dev-ec2, 2026-10-05: a burst refused a tenant whose version sat on a full host that had not pushed it yet.

    The wake goes to a blank wherever there is room and claims it; the version is kept.
    """
    _patch_domain(monkeypatch)
    _patch_mint(monkeypatch)
    backend = _FakeFirecracker()
    backend.capabilities = backend.capabilities | {Capability.PLACE_BY_LOAD}
    backend.tenant_snapshot_id.return_value = "tenant-acme-1790000001"
    backend.start_tenant_seat.return_value = {
        "success": False, "note": "no_capacity", "error": "no capacity on this host for 'core_deadbeef'",
    }
    backend.forget_tenant_snapshot = Mock()
    _as_firecracker(backend, monkeypatch)
    lifecycle = Mock()
    lifecycle._backend = backend
    lifecycle._stamp_lifecycle = Mock()
    lifecycle.start_worker.return_value = {"success": True, "shelf": "blank"}
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: lifecycle)

    blank = _Info("core_deadbeef", "unassigned", WorkerState.READY)
    claimed = _Info("core_deadbeef", "acme")
    claims: list = []
    readiness = fleet_readiness()
    readiness.get_worker_info.side_effect = lambda wid: (claimed if claims else blank) if wid == "core_deadbeef" else None
    readiness.get_all_workers.return_value = {}
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: readiness)
    monkeypatch.setattr("motet.core.distributed.seats.tenant.worker_sleep", lambda _s: None)

    result = ensure_tenant_seat(tenant_id="acme", claim_blank=lambda w, t: claims.append(w) or {"claimed": True})
    assert result["path"] == "restore_blank_and_claim" and claims == ["core_deadbeef"]
    assert lifecycle.start_worker.call_args.kwargs.get("by_load") is True  # not back to the full host
    backend.forget_tenant_snapshot.assert_not_called()  # the version is still there


def test_a_wake_whose_guest_died_is_started_once_more(monkeypatch: pytest.MonkeyPatch) -> None:
    """dev-seat-2, a 30-tenant burst: a restored guest's VMM exited on a KVM entry failure; one retry seats the tenant."""
    backend = _unseated_firecracker_with_tenant_snapshot(monkeypatch)
    crashed = {"success": False, "error": "the seat's VMM exited (code 1) before 'taskiq_worker_startup': KVM_EXIT_FAIL_ENTRY"}
    started = {"success": True, "method": "firecracker", "shelf": "tenant", "snapshot_id": "tenant-acme", "slot": 4}
    backend.start_tenant_seat.side_effect = [crashed, started]
    result = ensure_tenant_seat(tenant_id="acme")
    assert result["path"] == "restore_tenant" and backend.start_tenant_seat.call_count == 2


def test_a_wake_whose_seat_was_lost_during_its_claim_is_started_once_more(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.response_models import CommandExecutionError

    _patch_domain(monkeypatch)
    _patch_mint(monkeypatch)
    backend = _FakeFirecracker()
    _as_firecracker(backend, monkeypatch)
    lifecycle = Mock()
    lifecycle._backend = backend
    lifecycle._stamp_lifecycle = Mock()
    lifecycle.start_worker.return_value = {"success": True, "shelf": "blank"}
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: lifecycle)
    claims: list = []
    blank, claimed = _Info("core_deadbeef", "unassigned", WorkerState.READY), _Info("core_deadbeef", "acme")
    readiness = fleet_readiness()
    readiness.get_worker_info.side_effect = lambda wid: (claimed if len(claims) == 2 else blank) if wid == "core_deadbeef" else None
    readiness.get_all_workers.return_value = {}
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: readiness)
    monkeypatch.setattr("motet.core.distributed.seats.tenant.worker_sleep", lambda _s: None)

    def _claim(worker: str, tenant: str) -> dict:
        claims.append(worker)
        if len(claims) == 1:
            raise CommandExecutionError(
                error_type="EXECUTION_ERROR", message="Task failed: worker core_deadbeef was lost before the command finished",
                details={}, recoverable=True, command_type="core.claim_tenant_worker", command_id="c1",
            )
        return {"claimed": True}

    result = ensure_tenant_seat(tenant_id="acme", claim_blank=_claim)
    assert result["path"] == "restore_blank_and_claim" and len(claims) == 2 and lifecycle.start_worker.call_count == 2


def test_a_wake_that_failed_for_another_reason_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _unseated_firecracker_with_tenant_snapshot(monkeypatch)
    backend.start_tenant_seat.return_value = {"success": False, "error": "no capacity on this host"}
    with pytest.raises(RuntimeError, match="no capacity"):
        ensure_tenant_seat(tenant_id="acme")
    assert backend.start_tenant_seat.call_count == 1


def test_what_counts_as_a_seat_that_died_under_its_wake() -> None:
    from motet.core.distributed.seats.tenant import _seat_crashed

    assert _seat_crashed("the seat's VMM exited (code 1) before 'taskiq_worker_startup'")
    assert _seat_crashed("Task failed: worker core_249d6b6c was lost before the command finished")
    assert _seat_crashed("Target worker core_ecebdeb3 left routing before the command was delivered")
    assert not _seat_crashed("Worker core_1 did not advertise assigned_tenant_id='acme' within 330s")
    assert not _seat_crashed("") and not _seat_crashed(None)


def test_only_a_missing_snapshot_is_recovered_by_falling_back() -> None:
    """Any other start failure is still a failure; a tenant is not quietly re-seated blank."""
    from motet.core.distributed.seats.tenant import _snapshot_missing

    assert _snapshot_missing("snapshot 'tenant-acme-1' is not on this host's shelf") is True
    assert _snapshot_missing("No such snapshot") is True
    assert _snapshot_missing("no free slot on this host") is False
    assert _snapshot_missing("guest failed before 'taskiq_worker_startup'") is False
    assert _snapshot_missing(None) is False and _snapshot_missing("") is False



def _unseated_firecracker_with_tenant_snapshot(monkeypatch: pytest.MonkeyPatch) -> _FakeFirecracker:
    """A hibernated Firecracker tenant: the ensure restores a worker."""
    _patch_domain(monkeypatch)
    _patch_mint(monkeypatch)
    backend = _FakeFirecracker()
    backend.tenant_snapshot_id.return_value = "tenant-acme"
    backend.start_tenant_seat.return_value = {
        "success": True, "method": "firecracker", "shelf": "tenant", "snapshot_id": "tenant-acme", "slot": 3,
    }
    _as_firecracker(backend, monkeypatch)
    lifecycle = Mock()
    lifecycle._backend = backend
    lifecycle._stamp_lifecycle = Mock()
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: lifecycle)
    seated = _Info("core_deadbeef", "acme")
    readiness = fleet_readiness()
    readiness.get_worker_info.side_effect = lambda wid: seated if wid == "core_deadbeef" else None
    readiness.get_all_workers.return_value = {}
    readiness.register_worker = Mock()
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: readiness)
    monkeypatch.setattr("motet.core.distributed.seats.tenant.worker_sleep", lambda _s: None)
    return backend


def test_ensure_runs_its_seats_starts_through_the_portal_gather(monkeypatch: pytest.MonkeyPatch) -> None:
    """A seat's start blocks on the host agent; the ensure body runs on the
    Taskiq loop, so it must not join threads from there.
    ``portal_run_many`` is the loop-friendly gather."""
    backend = _unseated_firecracker_with_tenant_snapshot(monkeypatch)
    calls: list = []

    def _fake_run_many(fn, rows):
        calls.append(len(rows))
        return [fn(*row) for row in rows]

    monkeypatch.setattr("motet.core.workers.sync_portal.portal_run_many", _fake_run_many)
    result = ensure_tenant_seat(tenant_id="acme", claim_blank=Mock())
    assert result["path"] == "restore_tenant"
    assert calls == [1]
    backend.start_tenant_seat.assert_called_once()
    assert [start.role for start in backend.starts] == ["worker"]


def test_a_start_that_raises_inside_the_gather_fails_the_ensure(monkeypatch: pytest.MonkeyPatch) -> None:
    """``portal_run_many`` hands exceptions back as values; the ensure re-raises them."""
    backend = _unseated_firecracker_with_tenant_snapshot(monkeypatch)
    backend.start_tenant_seat.side_effect = RuntimeError("host agent unreachable")
    monkeypatch.setattr(
        "motet.core.workers.sync_portal.portal_run_many",
        lambda fn, rows: [_captured(fn, *row) for row in rows],
    )
    with pytest.raises(RuntimeError, match="host agent unreachable"):
        ensure_tenant_seat(tenant_id="acme", claim_blank=Mock())


def _captured(fn, *args):
    try:
        return fn(*args)
    except Exception as exc:  # noqa: BLE001 - mirrors portal_run_many's return_exceptions
        return exc


def test_a_workspace_is_ensured_only_for_its_owners_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review item 9: nothing tied owner_seat_id to data.tenant_id, so a request could name another
    tenant's workspace and receive its link and secret."""
    from motet.core.distributed.seats import tenant as ts
    from types import SimpleNamespace

    import motet.core.distributed.seats.registry as sr

    registry = sr.SeatRegistry(sr.MemorySeatStore())
    sr.set_seat_registry(registry)
    try:
        registry.record_start("core_w_acme", role="worker", tenant_id="acme", host_id="fc-host-1")
        readiness = fleet_readiness()
        readiness.get_worker_info.side_effect = lambda wid: {"worker-unassigned": SimpleNamespace(assigned_tenant_id=None),
                                                               "worker-globex": SimpleNamespace(assigned_tenant_id="globex")}.get(wid)
        monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: readiness)
        ts._require_owner_in_tenant("core_w_acme", "acme")  # its own tenant
        with pytest.raises(PermissionError, match="serves no tenant"):
            ts._require_owner_in_tenant("worker-unassigned", "acme")  # no record, no assignment
        with pytest.raises(PermissionError, match="serves tenant 'acme', not 'globex'"):
            ts._require_owner_in_tenant("core_w_acme", "globex")
        with pytest.raises(PermissionError, match="serves tenant 'globex'"):
            ts._require_owner_in_tenant("worker-globex", "acme")
    finally:
        sr.set_seat_registry(None)


def test_a_seat_whose_claim_fails_after_its_start_is_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    """dev-ovh 2026-10-15: every failed ensure left its restored blank running for the tenant (38 of them)."""
    from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry

    _patch_domain(monkeypatch)
    _patch_mint(monkeypatch)
    backend = _FakeFirecracker()
    lifecycle = Mock()
    lifecycle._backend = backend
    lifecycle.start_worker.return_value = {"success": True, "method": "firecracker", "shelf": "blank",
                                           "snapshot_id": "blank", "slot": 1}
    lifecycle.stop_worker.return_value = {"success": True}
    lifecycle._stamp_lifecycle = Mock()
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: lifecycle)
    readiness = fleet_readiness()
    started: list = []
    readiness.get_worker_info.side_effect = lambda worker_id: (
        _Info("core_deadbeef", "unassigned", WorkerState.READY) if started else None)
    readiness.get_all_workers.return_value = {}
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: readiness)
    monkeypatch.setattr("motet.core.distributed.seats.tenant.worker_sleep", lambda _s: None)
    registry = SeatRegistry(MemorySeatStore())
    set_seat_registry(registry)

    def _start(worker_id: str, **_kw: Any) -> Dict[str, Any]:
        started.append(worker_id)
        registry.record_start(worker_id, role="worker", tenant_id="acme", host_id="h1")
        return {"success": True, "method": "firecracker", "shelf": "blank", "snapshot_id": "blank", "slot": 1}

    lifecycle.start_worker.side_effect = _start

    def _claim(worker_id: str, tenant_id: str) -> Dict[str, Any]:
        raise RuntimeError("claim refused")

    try:
        with pytest.raises(RuntimeError, match="claim refused"):
            ensure_tenant_seat(tenant_id="acme", claim_blank=_claim)
        lifecycle.stop_worker.assert_called_once_with("core_deadbeef")
        assert registry.get("core_deadbeef") is None
    finally:
        set_seat_registry(None)
