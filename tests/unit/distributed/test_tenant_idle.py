"""
Motet - Tenant Idle Policy Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    The release side of the tenant idle policy: a tenant is quiet when no
    worker seat has a command in flight; the sweep remembers when it first
    saw that, releases workers then the tenant's MCP server seats once the
    TTL has passed (the worker hibernate and the extra workers' stops
    together, the MCP server seats as soon as every leaving worker drained
    or stopped, kept when one failed),
    skips tenants that are busy, empty, always-warm or mid-wake, parks on
    a backend that cannot hibernate, and is a no-op on one that can do
    neither. The operator release with keep > 0 scales the workers and
    leaves the MCP server seats up. A tenant whose seat lease died is released at
    once, whatever its TTL; one whose lease nears its hard cap is released
    when quiet. A tenant's worker seats the seat registry records running
    and the host runs, but whose roster rows lost the tenant's claim, count
    as activity and are terminated (never hibernated) by a release to zero,
    on either substrate; a stale record or a host that cannot say leaves
    them alone, and a release that keeps seats does not touch them.
    A workspace its person keeps awake is not the tenant running: the
    release releases the workers and the other workspaces and leaves it
    running, a tenant with only it runs nothing, and its Valkey's sleep
    leaves it out; an expired keep-awake spares nothing, the sweep ends one
    whose workspace ran no program, and while the tenant's Valkey sleeps
    (the listing of domains leaves the tenant out, as the real one does) a
    keep-awake that reached its end time ends with its Audit row and the
    chat's line, without waking the Valkey, and its workspace is released
    after the TTL of the domain's stored record; one still in force is left
    alone, and a sleeping tenant with nothing running costs no read.

Dependencies:
    - motet.core.distributed.tenant_idle: tenant_activity,
      sweep_idle_tenants and the release path under test
    - motet.core.distributed.seats.registry: SeatRegistry over
      MemorySeatStore for records and the idle marker
    - fakes: _Info (readiness rows), _Backend (Firecracker-shaped:
      hibernates workers), _DockerBackend (discards), _mcp_seat (a running
      MCP server seat whose release is logged on the backend),
      _Lifecycle; TenantDomainRecord for the TTLs

Usage:
    pytest tests/unit/distributed/test_tenant_idle.py -q

Notes:
    - _wire monkeypatches the readiness service, the lifecycle service, the
      domain registry (``_Domains``: a listing without sleeping tenants and
      the stored records), _running_seat_ids, the per-tenant seat lock
      (lock_held models a wake in progress) and worker_sleep.
    - MOTET_TENANT_IDLE_TTL_SECONDS is cleared so the domain TTL decides.
    - backend.log records the order of calls: workers before the MCP server seats.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from motet.core.distributed import tenant_idle as ti
from motet.core.distributed.seats.backends import Capability
from motet.core.distributed.seats.roles import valkey_seat_id
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry
from motet.core.distributed.worker_readiness import WorkerState
from motet.core.tenancy.tenant_domains import TenantDomainRecord
from tests.fixtures.readiness_listings import listings


class _Info:
    def __init__(self, worker_id: str, assigned: Optional[str], active: int = 0, state: WorkerState = WorkerState.READY,
                 last_command_at: float = 0.0) -> None:
        self.worker_id = worker_id
        self.assigned_tenant_id = assigned
        self.active_commands = active
        self.state = state
        self.lifecycle_backend = "firecracker"
        self.last_command_at = last_command_at


class _Backend:
    """Firecracker-shaped: shelves workers onto warm snapshots."""

    registry_host_id = "fc-host-1"
    capabilities = frozenset({Capability.HIBERNATE, Capability.HOST_OBSERVATION})

    def seat_capabilities(self, seat_id):
        return frozenset(self.capabilities)

    def __init__(self, running: Optional[set]) -> None:
        self.running = running
        self.log: List[tuple] = []

    def hibernate_worker(self, worker_id: str, tenant_id: str) -> Dict[str, Any]:
        self.log.append(("hibernate_worker", worker_id))
        return {"success": True, "snapshot_id": f"tenant-{tenant_id}-1"}

    def hibernate_seat(self, seat_id: str, tenant_id: str, *, force: bool = False) -> Dict[str, Any]:
        return {**self.hibernate_worker(seat_id, tenant_id), "outcome": "hibernated"}

    def stop_seat(self, worker_id: str, timeout_seconds: int = 30, *, tenant_id: str = "", force: bool = False) -> Dict[str, Any]:
        self.log.append(("stop_worker", worker_id))
        return {"success": True, "outcome": "discarded"}

    def running_seat_ids(self) -> Optional[set]:
        return self.running


class _DockerBackend:
    """Docker-shaped: no hibernate, so a release of a worker is a discard."""

    registry_host_id = "docker-local"
    capabilities = frozenset({Capability.HOST_OBSERVATION})

    def seat_capabilities(self, seat_id):
        return frozenset(self.capabilities)

    def __init__(self) -> None:
        self.log: List[tuple] = []

    def stop_seat(self, worker_id: str, timeout_seconds: int = 30, *, tenant_id: str = "", force: bool = False) -> Dict[str, Any]:
        self.log.append(("discard", worker_id))
        return {"success": True, "outcome": "discarded"}

    def running_seat_ids(self) -> Optional[set]:
        return None


class _Lifecycle:
    def __init__(self, backend: Any) -> None:
        self._backend = backend

    def stop_worker(self, worker_id: str) -> Dict[str, Any]:
        return self._backend.stop_seat(worker_id)


@pytest.fixture()
def registry() -> SeatRegistry:
    reg = SeatRegistry(MemorySeatStore())
    set_seat_registry(reg)
    yield reg
    set_seat_registry(None)


class _Domains:
    """The domain registry as the sweep reads it: the listing leaves out a tenant whose Valkey sleeps (its projection
    is there), the stored record (``stored_domains``) has every tenant. ``stored_reads`` is each tenant read so."""

    def __init__(self, domains: List[TenantDomainRecord]) -> None:
        self.domains = domains
        self.stored_reads: List[str] = []

    def list_domains(self) -> List[TenantDomainRecord]:
        from motet.core.distributed.tenant_valkey_sleep import asleep_not_woken

        asleep = asleep_not_woken()
        return [d for d in self.domains if d.tenant_id not in asleep]

    def stored_domains(self, tenant_ids: List[str]) -> Dict[str, TenantDomainRecord]:
        self.stored_reads.extend(tenant_ids)
        return {d.tenant_id: d for d in self.domains if d.tenant_id in tenant_ids}


def _wire(monkeypatch: pytest.MonkeyPatch, *, backend: Any, infos: List[_Info], domains: List[TenantDomainRecord],
          lock_held: bool = False) -> _Domains:
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service",
        lambda: SimpleNamespace(**listings(lambda: {i.worker_id: i for i in infos})),
    )
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: _Lifecycle(backend))
    registry = _Domains(domains)
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.TenantDomainRegistry", lambda: registry)
    running = backend.running_seat_ids()
    monkeypatch.setattr(ti, "_running_seat_ids", lambda: running)
    monkeypatch.setattr("motet.core.distributed.seats.tenant._running_seat_ids", lambda: running)
    monkeypatch.setattr(
        "motet.core.distributed.seats.tenant._acquire_seat_lock",
        lambda _tid, _ttl: None if lock_held else SimpleNamespace(release_sync=lambda: None),
    )
    monkeypatch.setattr("motet.core.distributed.seats.tenant.worker_sleep", lambda _s: None)
    monkeypatch.delenv("MOTET_TENANT_IDLE_TTL_SECONDS", raising=False)
    return registry


def _acme(ttl: int = 600) -> TenantDomainRecord:
    return TenantDomainRecord(tenant_id="acme", status="ready", idle_ttl_seconds=ttl)


def _mcp_seat(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry, backend: Any, seat_id: str = "mcp_1",
              on_release: Any = None) -> None:
    """A running MCP server seat of acme whose release is logged on ``backend`` as ``("release_mcp_server", id)``."""
    registry.record_start(seat_id, role="mcp_server", tenant_id="acme", host_id="fc-host-1",
                          instance_key=f"weather:acme:{seat_id}", service_id="weather")

    def _release(*, seat_id: str, tenant_id: str, keep_memory: bool, generation: int) -> Dict[str, Any]:
        if on_release is not None:
            on_release()
        backend.log.append(("release_mcp_server", seat_id))
        return {"success": True}

    monkeypatch.setattr("motet.core.distributed.seats.tenant.release_mcp_server_seat", _release)


def test_activity_counts_the_tenants_ready_seats(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    backend = _Backend(running={"core_w1", "core_w2"})
    infos = [_Info("core_w1", "acme", active=2), _Info("core_w2", "acme"), _Info("core_ghost", "acme"), _Info("core_g1", "globex", active=9)]
    _wire(monkeypatch, backend=backend, infos=infos, domains=[])
    act = ti.tenant_activity("acme", running=backend.running, registry=registry)
    assert act["seats"] == ["core_w1", "core_w2"]  # the ghost's row is not a seat
    assert act["active_commands"] == 2 and "manager_running" not in act and "manager_seat_id" not in act


def test_a_busy_tenant_is_never_idle_and_its_marker_is_cleared(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    backend = _Backend(running={"core_w1"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme", active=1)], domains=[_acme()])
    registry.mark_idle("acme", 1000.0)
    report = ti.sweep_idle_tenants(now=5000.0)
    assert report["skipped"]["acme"].startswith("busy") and registry.idle_since("acme") is None
    assert backend.log == []


def test_a_quiet_tenant_waits_out_its_ttl_then_is_released_workers_first(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    backend = _Backend(running={"core_w1", "core_w2", "mcp_1"})
    infos = [_Info("core_w1", "acme"), _Info("core_w2", "acme")]
    _wire(monkeypatch, backend=backend, infos=infos, domains=[_acme(ttl=600)])
    _mcp_seat(monkeypatch, registry, backend)
    monkeypatch.setattr(ti, "sweep_stream_link_seats", lambda **_: {"ended": []})

    first = ti.sweep_idle_tenants(now=1000.0)
    assert first["idle"] == {"acme": 0} and registry.idle_since("acme") == 1000.0 and backend.log == []
    second = ti.sweep_idle_tenants(now=1300.0)
    assert second["idle"] == {"acme": 300} and registry.idle_since("acme") == 1000.0  # the marker keeps its start

    third = ti.sweep_idle_tenants(now=1601.0)
    (released,) = third["released"]
    assert released["tenant_id"] == "acme" and released["idle_for"] == 601 and released["ttl"] == 600
    assert released["hibernated"] == "core_w1" and released["discarded"] == ["core_w2"]
    assert released["mcp_servers_released"] == ["mcp_1"] and "manager" not in released
    # Workers leave together, before the MCP server seats go; the marker is gone once released.
    assert sorted(backend.log[:2]) == [("hibernate_worker", "core_w1"), ("stop_worker", "core_w2")]
    assert backend.log[2:] == [("release_mcp_server", "mcp_1")]
    assert set(released.get("timings") or {}) >= {"workspaces", "bundles", "workers", "mcp_servers", "total"}
    assert not {"manager", "manager_start"} & set(released["timings"])
    assert registry.idle_since("acme") is None


def test_a_command_between_two_sweeps_restarts_the_quiet(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """No sweep saw it in flight, but it started and finished after the tenant was first seen quiet: the quiet is
    counted from then, so a person sending short turns is not released mid-session."""
    backend = _Backend(running={"core_w1"})
    worker = _Info("core_w1", "acme")
    _wire(monkeypatch, backend=backend, infos=[worker], domains=[_acme(ttl=600)])
    monkeypatch.setattr(ti, "sweep_stream_link_seats", lambda **_: {"ended": []})

    assert ti.sweep_idle_tenants(now=1000.0)["idle"] == {"acme": 0}
    worker.last_command_at = 1500.0  # a three-second turn at 1500, between sweeps
    assert ti.sweep_idle_tenants(now=1601.0)["idle"] == {"acme": 101} and backend.log == []
    assert registry.idle_since("acme") == 1000.0  # the marker keeps its start; the command moves the quiet
    (released,) = ti.sweep_idle_tenants(now=2101.0)["released"]
    assert released["idle_for"] == 601


def test_quiet_counts_from_the_later_of_the_marker_and_the_last_command() -> None:
    assert ti.quiet_for(1000.0, 0.0, 1300.0) == 300.0
    assert ti.quiet_for(1000.0, 1200.0, 1300.0) == 100.0
    assert ti.quiet_for(1000.0, 900.0, 1300.0) == 300.0
    assert ti.quiet_for(1000.0, 1400.0, 1300.0) == 0.0


def test_the_mcp_server_seats_go_once_the_hibernating_worker_has_drained(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """The worker's memory write is still going when its row is gone: the MCP server seats' release starts beside it."""
    import threading

    backend = _Backend(running={"core_w1", "core_w2", "mcp_1"})
    mcp_started = threading.Event()
    hibernate = backend.hibernate_worker

    def _slow_hibernate(worker_id: str, tenant_id: str) -> Dict[str, Any]:
        rows.discard(worker_id)  # the guest drained and retired its row; the write follows
        assert mcp_started.wait(5), "the MCP server seats waited for the worker's write"
        return hibernate(worker_id, tenant_id)

    backend.hibernate_worker = _slow_hibernate  # type: ignore[method-assign]
    infos = [_Info("core_w1", "acme"), _Info("core_w2", "acme")]
    rows = {"core_w1", "core_w2"}
    _wire(monkeypatch, backend=backend, infos=infos, domains=[_acme(ttl=600)])
    _mcp_seat(monkeypatch, registry, backend, on_release=mcp_started.set)
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service",
        lambda: SimpleNamespace(**listings(lambda: {i.worker_id: i for i in infos}),
                                get_worker_info=lambda wid: wid if wid in rows else None,
                                update_worker_state=lambda *_a: None),
    )
    report = ti.release_tenant("acme", reason="test")
    assert report["mcp_servers"]["released"] == ["mcp_1"] and report["workers"]["hibernated"] == "core_w1"
    assert "manager" not in report
    assert backend.log.index(("release_mcp_server", "mcp_1")) < backend.log.index(("hibernate_worker", "core_w1"))


def test_a_worker_that_does_not_leave_keeps_the_mcp_server_seats(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    backend = _Backend(running={"core_w1", "core_w2", "mcp_1"})
    backend.stop_seat = lambda worker_id, timeout_seconds=30: {"success": False, "error": "host refused"}  # type: ignore[method-assign]
    infos = [_Info("core_w1", "acme"), _Info("core_w2", "acme")]
    _wire(monkeypatch, backend=backend, infos=infos, domains=[_acme(ttl=600)])
    _mcp_seat(monkeypatch, registry, backend)
    report = ti.release_tenant("acme", reason="test")
    assert report["workers"]["errors"] == {"core_w2": "host refused"}
    assert report["mcp_servers"]["note"] == "kept: a worker did not release"
    assert ("release_mcp_server", "mcp_1") not in backend.log


def test_an_always_warm_tenant_and_the_platform_pool_are_never_swept(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    backend = _Backend(running={"core_w1"})
    domains = [_acme(ttl=-1), TenantDomainRecord(tenant_id="platform", status="ready")]
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme")], domains=domains)
    registry.mark_idle("acme", 1.0)
    report = ti.sweep_idle_tenants(now=99999.0)
    assert report["checked"] == 1 and report["skipped"] == {"acme": "never"} and registry.idle_since("acme") is None
    assert backend.log == []


def test_a_tenant_with_nothing_running_is_not_idle(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    backend = _Backend(running=set())
    _wire(monkeypatch, backend=backend, infos=[], domains=[_acme()])
    registry.mark_idle("acme", 1.0)
    report = ti.sweep_idle_tenants(now=99999.0)
    assert report["skipped"] == {"acme": "nothing running"} and registry.idle_since("acme") is None


def test_a_held_tenant_is_not_released_until_its_hold_goes(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """A publish listing a version in the operator's tenant holds it: no worker command counts that work."""
    backend = _Backend(running={"core_w1"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme")], domains=[_acme(ttl=60)])
    registry.mark_idle("acme", 0.0)
    registry.hold_tenant("acme", "mcp_listing:r1", ttl_seconds=600)
    report = ti.sweep_idle_tenants(now=100.0)
    assert report["skipped"]["acme"] == "held: mcp_listing:r1" and backend.log == []
    assert registry.idle_since("acme") is None
    with pytest.raises(RuntimeError, match="is held"):
        ti.release_tenant("acme", require_idle=True)
    registry.release_hold("acme", "mcp_listing:r1")
    assert registry.holds("acme") == []
    ti.sweep_idle_tenants(now=200.0)
    assert [r["tenant_id"] for r in ti.sweep_idle_tenants(now=261.0)["released"]] == ["acme"]


def test_a_hold_lapses_at_its_ttl(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    import time as _time

    registry.hold_tenant("acme", "mcp_listing:r1", ttl_seconds=5)
    assert registry.holds("acme") == ["mcp_listing:r1"]
    later = _time.time() + 6
    monkeypatch.setattr(_time, "time", lambda: later)
    assert registry.holds("acme") == []  # a publish that died holds nothing for long


def test_a_tenant_mid_wake_is_left_alone_this_round(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    backend = _Backend(running={"core_w1"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme")], domains=[_acme(ttl=10)], lock_held=True)
    registry.mark_idle("acme", 0.0)
    report = ti.sweep_idle_tenants(now=100.0)
    assert report["skipped"]["acme"].startswith("release:") and backend.log == []
    assert registry.idle_since("acme") == 0.0  # still idle; next round tries again


def test_docker_discards_every_seat(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    backend = _DockerBackend()
    infos = [_Info("core_w1", "acme"), _Info("core_w2", "acme")]
    for info in infos:
        info.lifecycle_backend = "docker"
    _wire(monkeypatch, backend=backend, infos=infos, domains=[_acme(ttl=0)])
    retired: List[str] = []
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service",
        lambda: SimpleNamespace(**listings(lambda: {i.worker_id: i for i in infos}), remove_worker=retired.append),
    )
    monkeypatch.setenv("MOTET_TENANT_IDLE_TTL_SECONDS", "30")
    ti.sweep_idle_tenants(now=0.0)
    report = ti.sweep_idle_tenants(now=31.0)
    (released,) = report["released"]
    assert released["discarded"] == ["core_w1", "core_w2"] and released["hibernated"] is None
    assert backend.log == [("discard", "core_w1"), ("discard", "core_w2")]
    # A removed container cannot retire its own roster row; the release does, or the router keeps using it.
    assert retired == ["core_w1", "core_w2"]


def test_release_with_keep_scales_the_workers_and_leaves_the_mcp_server_seats_up(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """The operator verb (ADR-0154 §10): keep > 0 releases no MCP server seat, since the remaining workers may call it."""
    backend = _Backend(running={"core_w1", "core_w2", "mcp_1"})
    infos = [_Info("core_w1", "acme"), _Info("core_w2", "acme")]
    _wire(monkeypatch, backend=backend, infos=infos, domains=[_acme()])
    _mcp_seat(monkeypatch, registry, backend)
    registry.mark_idle("acme", 5.0)
    report = ti.release_tenant("acme", reason="maintenance", keep=1)
    assert report["keep"] == 1 and report["workers"]["kept"] == ["core_w1"] and report["workers"]["discarded"] == ["core_w2"]
    assert report["mcp_servers"] == {"released": [], "errors": {}} and backend.log == [("stop_worker", "core_w2")]
    assert registry.idle_since("acme") == 5.0  # the marker is the sweep's; an operator scale-down leaves it


def test_a_move_releases_the_tenant_then_has_the_fleet_rehome_it(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    class _Fleet(_Backend):
        capabilities = _Backend.capabilities | {Capability.MULTI_HOST}

        def seat_capabilities(self, seat_id):
            return frozenset(self.capabilities)

        def move_tenant(self, tenant_id: str, host_id: str = "", *, wait_seconds: float = 120.0) -> Dict[str, Any]:
            self.log.append(("move_tenant", tenant_id, host_id, wait_seconds))
            return {"tenant_id": tenant_id, "target": host_id or "fc-host-2", "moved": ["core_w1"], "errors": {}}

    backend = _Fleet(running={"core_w1"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme")], domains=[_acme()])
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="fc-host-1")
    report = ti.move_tenant("acme", "fc-host-2", reason="rebalance", push_wait_seconds=30.0)
    assert report["target"] == "fc-host-2" and report["moved"] == ["core_w1"] and report["released"]["reason"] == "move (rebalance)"
    assert backend.log == [("hibernate_worker", "core_w1"), ("move_tenant", "acme", "fc-host-2", 30.0)]
    # An idle tenant (every record hibernated) is not released again: a second
    # hibernate would answer not_running for every seat.
    registry.record_release("core_w1", "hibernated", snapshot_id="tenant-acme-2")
    backend.log.clear()
    idle = ti.move_tenant("acme", "fc-host-2")
    assert idle["released"] == {"note": "nothing running"} and backend.log == [("move_tenant", "acme", "fc-host-2", 120.0)]
    plain = _Backend(running={"core_w1"})
    _wire(monkeypatch, backend=plain, infos=[_Info("core_w1", "acme")], domains=[_acme()])
    with pytest.raises(RuntimeError, match="fleet"):
        ti.move_tenant("acme")


def test_a_move_sleeps_the_tenants_valkey_first_or_moves_nothing(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """G555: a move with the Valkey up re-homed the workers alone; the next wake started a new worker beside the Valkey."""
    class _Fleet(_Backend):
        capabilities = _Backend.capabilities | {Capability.MULTI_HOST}

        def seat_capabilities(self, seat_id):
            return frozenset(self.capabilities)

        def move_tenant(self, tenant_id: str, host_id: str = "", *, wait_seconds: float = 120.0) -> Dict[str, Any]:
            self.log.append(("move_tenant", tenant_id, registry.get(valkey_seat_id(tenant_id)).state))
            return {"tenant_id": tenant_id, "target": host_id, "moved": ["core_w1", valkey_seat_id(tenant_id)], "errors": {}}

    backend = _Fleet(running={"core_w1"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme")], domains=[_acme()])
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="fc-host-1")
    registry.record_start(valkey_seat_id("acme"), role="valkey", tenant_id="acme", host_id="fc-host-1")
    asked: list = []

    def _sleeps(tid, _backend, *, wait_seconds=0.0, registry=None):
        asked.append((tid, wait_seconds))
        registry.record_release(valkey_seat_id(tid), "stopped")
        return {"status": "asleep", "outcome": "stopped", "changed": True, "waited_s": 2.0}

    monkeypatch.setattr(ti, "sleep_tenant_valkey", _sleeps)
    report = ti.move_tenant("acme", "fc-host-2", push_wait_seconds=30.0)
    assert asked == [("acme", ti.MOVE_VALKEY_WAIT_S)] and report["valkey"]["status"] == "asleep"
    assert backend.log[-1] == ("move_tenant", "acme", "stopped")  # the fleet saw it asleep
    # A Valkey already asleep is not asked again.
    asked.clear()
    ti.move_tenant("acme", "fc-host-2")
    assert asked == [] and backend.log[-1][0] == "move_tenant"
    # One that will not sleep moves nothing; the fleet is not asked.
    registry.record_start(valkey_seat_id("acme"), role="valkey", tenant_id="acme", host_id="fc-host-1")
    monkeypatch.setattr(ti, "sleep_tenant_valkey", lambda *_a, **_kw: {"status": "refused", "reason": "kept awake by its plan"})
    backend.log.clear()
    refused = ti.move_tenant("acme", "fc-host-2")
    assert refused["note"] == "not_moved" and refused["moved"] == [] and not [e for e in backend.log if e[0] == "move_tenant"]
    assert refused["errors"] == {valkey_seat_id("acme"): "its Valkey did not sleep: kept awake by its plan"}
    assert sorted(refused["not_moved"]) == sorted(["core_w1", valkey_seat_id("acme")])


def test_work_that_needs_every_seat_released_does_not_run_when_one_is_left(
        monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """An emergency key rotation writes nothing while a seat that still reads and writes search is up."""
    backend = _Backend(running={"core_w1"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme")], domains=[_acme()])
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="fc-host-1")
    ran: list = []
    stuck = {"workers": {"hibernated": [], "errors": {"core_w1": "hibernate timed out"}}, "reason": "x"}
    monkeypatch.setattr(ti, "_release_locked", lambda *a, **kw: stuck)

    assert ti.release_errors(stuck) == {"core_w1": "hibernate timed out"}
    with pytest.raises(ti.SeatsNotReleased, match="core_w1") as refused:
        ti.release_and_run("acme", lambda: ran.append("work"), reason="key rotation", all_released=True)
    assert ran == [] and refused.value.errors == {"core_w1": "hibernate timed out"}
    # Without it the work runs on whatever the release reported (a move rehomes what it could release).
    report, _ = ti.release_and_run("acme", lambda: ran.append("work"), reason="move")
    assert ran == ["work"] and report is stuck


def test_a_move_holds_the_tenant_lock_once_across_the_release_and_the_rehoming(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """Review item 16: the release dropped the lock before the fleet re-homed the records, so a
    wake in between could start a seat on the old host."""
    held: list = []

    class _Fleet(_Backend):
        capabilities = _Backend.capabilities | {Capability.MULTI_HOST}

        def seat_capabilities(self, seat_id):
            return frozenset(self.capabilities)

        def move_tenant(self, tenant_id: str, host_id: str = "", *, wait_seconds: float = 120.0):
            self.log.append(("move_tenant", "lock held" if held and held[-1] == "held" else "no lock"))
            return {"tenant_id": tenant_id, "target": "fc-host-2", "moved": [], "errors": {}}

    backend = _Fleet(running={"core_w1"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme")], domains=[_acme()])
    ttls: list = []

    def _lock(_tid, ttl):
        ttls.append(ttl)
        held.append("held")
        return SimpleNamespace(release_sync=lambda: held.append("released"))

    monkeypatch.setattr("motet.core.distributed.seats.tenant._acquire_seat_lock", _lock)
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="fc-host-1")
    ti.move_tenant("acme", "fc-host-2", push_wait_seconds=30.0)
    assert len(ttls) == 1 and ttls[0] >= 630  # one lock, long enough for the pushes
    assert backend.log[-1] == ("move_tenant", "lock held") and held[-1] == "released"



def test_a_tenant_that_turns_busy_before_the_lock_is_not_released(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """Review item 17: activity was read before the lock and not checked again."""
    backend = _Backend(running={"core_w1"})
    infos = [_Info("core_w1", "acme")]
    _wire(monkeypatch, backend=backend, infos=infos, domains=[_acme(ttl=600)])

    def _lock_while_a_command_lands(_tid, _ttl):
        infos[0].active_commands = 1  # a command arrived between the sweep's read and the lock
        return SimpleNamespace(release_sync=lambda: None)

    monkeypatch.setattr("motet.core.distributed.seats.tenant._acquire_seat_lock", _lock_while_a_command_lands)
    ti.sweep_idle_tenants(now=1000.0)
    report = ti.sweep_idle_tenants(now=1700.0)
    assert report["released"] == [] and "turned busy" in report["skipped"]["acme"] and backend.log == []


def test_the_mcp_server_seats_stay_up_when_a_worker_did_not_release(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """A worker whose hibernate failed may still call an MCP server: its tenant's MCP server seats are kept."""
    class _Failing(_Backend):
        def hibernate_worker(self, worker_id, tenant_id):
            self.log.append(("hibernate_worker", worker_id))
            return {"success": False, "error": "quiesce timeout"}

    backend = _Failing(running={"core_w1", "mcp_1"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme")], domains=[_acme(ttl=600)])
    _mcp_seat(monkeypatch, registry, backend)
    report = ti.release_tenant("acme", reason="test")
    assert ("release_mcp_server", "mcp_1") not in backend.log
    assert report["mcp_servers"]["note"] == "kept: a worker did not release"
    assert report["mcp_servers"]["worker_errors"] == {"core_w1": "quiesce timeout"}


def test_a_running_workspace_is_activity(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """Review item 18: a workspace that failed to park was invisible, so the sweep said nothing ran."""
    backend = _Backend(running=set())
    _wire(monkeypatch, backend=backend, infos=[], domains=[_acme(ttl=600)])
    registry.record_start("workspace_1", role="workspace", tenant_id="acme", host_id="fc-host-1", owner="core_w1")
    assert ti.tenant_activity("acme", running=set(), registry=registry)["workspaces"] == ["workspace_1"]
    report = ti.sweep_idle_tenants(now=1000.0)
    assert report["skipped"].get("acme") != "nothing running" and report["idle"] == {"acme": 0}


def test_docker_takes_a_seat_out_of_routing_before_stopping_it(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """A stopping container's row drew work during docker stop; a removed row is re-registered by its heartbeat.

    The seat is marked terminating (out of routing, its heartbeat keeps the
    state) before the stop, and its row goes after.
    """
    order: List[str] = []

    class _Ordered(_DockerBackend):
        def stop_seat(self, worker_id: str, timeout_seconds: int = 30, **kwargs: Any):
            order.append(f"stop {worker_id}")
            return super().stop_seat(worker_id, timeout_seconds, **kwargs)

    backend = _Ordered()
    infos = [_Info("core_w1", "acme")]
    infos[0].lifecycle_backend = "docker"
    _wire(monkeypatch, backend=backend, infos=infos, domains=[_acme()])
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service",
        lambda: SimpleNamespace(**listings(lambda: {i.worker_id: i for i in infos}),
                                update_worker_state=lambda w, state: order.append(f"{state.value} {w}"),
                                remove_worker=lambda w: order.append(f"row {w}")),
    )
    monkeypatch.setattr("motet.core.distributed.seats.tenant.publish_now", lambda reason, **_kw: order.append("publish"))
    ti.release_tenant("acme", reason="test")
    assert order[:4] == ["terminating core_w1", "publish", "stop core_w1", "row core_w1"]


def _leased(registry: SeatRegistry, *seat_ids: str) -> float:
    """Running records with live leases for acme's seats; returns the hard cap."""
    for seat_id in seat_ids:
        registry.record_start(seat_id, role="worker", tenant_id="acme", host_id="h1")
        registry.issue_lease(seat_id)
    return registry.get(seat_ids[0]).lease_hard_expires_at


def test_an_always_warm_tenant_whose_lease_died_is_cycled_even_busy(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """A seat on a dead lease runs commands but cannot seal their results: it is released now, TTL or not."""
    monkeypatch.delenv("MOTET_SEAT_LEASE_IDLE_TTL_SECONDS", raising=False)
    backend = _Backend(running={"core_w1"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme", active=3)], domains=[_acme(ttl=-1)])
    _leased(registry, "core_w1")
    lapsed = registry.get("core_w1").lease_expires_at + 1
    report = ti.sweep_idle_tenants(now=lapsed)
    (released,) = report["released"]
    assert released["tenant_id"] == "acme" and released["lease"] == "dead"
    assert backend.log == [("hibernate_worker", "core_w1")]


def test_a_lease_near_its_cap_cycles_a_quiet_tenant_and_waits_for_a_busy_one(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.delenv("MOTET_SEAT_LEASE_RENEW_MARGIN_SECONDS", raising=False)
    backend = _Backend(running={"core_w1"})
    busy = _Info("core_w1", "acme", active=1)
    _wire(monkeypatch, backend=backend, infos=[busy], domains=[_acme(ttl=-1)])
    cap = _leased(registry, "core_w1")
    for seat_id in ("core_w1",):  # kept alive by the reconcile up to the cap
        raw, record = registry._load(seat_id)
        record.lease_expires_at = cap
        assert registry._put(record, expected=raw)
    first = ti.sweep_idle_tenants(now=cap - 600)
    assert first["released"] == [] and first["skipped"]["acme"].startswith("lease renewal: tenant acme turned busy")
    assert backend.log == []
    busy.active_commands = 0
    second = ti.sweep_idle_tenants(now=cap - 540)
    assert [(r["tenant_id"], r["lease"]) for r in second["released"]] == [("acme", "expiring")]
    assert backend.log == [("hibernate_worker", "core_w1")]


def _running_record(registry: SeatRegistry, seat_id: str, tenant_id: str = "acme") -> None:
    registry.record_start(seat_id, role="worker", tenant_id=tenant_id, host_id="h1")


def test_a_release_to_zero_terminates_the_running_seats_the_roster_lost(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """dev 2026-10-03: a heartbeat put ``unassigned`` back over two claimed seats' rows. The release went by
    the roster, reported success, and the seats ran for six hours. The registry and the host still knew them."""
    from structlog.testing import capture_logs

    backend = _Backend(running={"core_w1", "core_lost", "mcp_1"})
    infos = [_Info("core_w1", "acme"), _Info("core_lost", "unassigned")]
    _wire(monkeypatch, backend=backend, infos=infos, domains=[_acme()])
    _mcp_seat(monkeypatch, registry, backend)
    _running_record(registry, "core_w1")
    _running_record(registry, "core_lost")
    with capture_logs() as logs:
        report = ti.release_tenant("acme", reason="test")
    workers = report["workers"]
    # The listed seat is the snapshot; the lost one is terminated, never hibernated.
    assert workers["hibernated"] == "core_w1" and workers["discarded"] == ["core_lost"]
    assert workers["unlisted"] == ["core_lost"] and workers["errors"] == {}
    assert ("stop_worker", "core_lost") in backend.log and ("hibernate_worker", "core_lost") not in backend.log
    # The MCP server seats waited for it too: a running worker may call one.
    assert backend.log[-1] == ("release_mcp_server", "mcp_1")
    (warned,) = [e for e in logs if e["event"] == "tenant_seat_release_unlisted_seats"]
    assert warned["seat_ids"] == ["core_lost"] and warned["log_level"] == "warning"


def test_a_tenant_whose_every_seat_lost_its_row_is_terminated_with_no_snapshot(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    backend = _Backend(running={"core_a", "core_b"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_a", "unassigned"), _Info("core_b", "unassigned")], domains=[_acme()])
    _running_record(registry, "core_a")
    _running_record(registry, "core_b")
    workers = ti.release_tenant("acme", reason="test")["workers"]
    assert workers["hibernated"] is None and workers["discarded"] == ["core_a", "core_b"]
    assert not any(step == "hibernate_worker" for step, _ in backend.log)


@pytest.mark.parametrize("running", [None, {"core_new", "core_old"}])
def test_a_leaving_workers_commands_are_the_tenants(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry,
                                                    running: Optional[set]) -> None:
    """dev-ovh 2026-12-26: the roll asked without the host's list, a leaving worker's command was not counted, and
    the workspace it ran in was stopped under it. Counted once when the host's list names the seat too."""
    _wire(monkeypatch, backend=_Backend(running=running), domains=[], infos=[
        _Info("core_new", "acme"), _Info("core_old", "acme", active=2, state=WorkerState.TERMINATING)])
    _running_record(registry, "core_new")
    _running_record(registry, "core_old")
    activity = ti.tenant_activity("acme", running=running, registry=registry)
    assert activity["active_commands"] == 2 and activity["seats"] == ["core_new"]

    from motet.core.distributed.seats.roll import _quiet

    assert _quiet("acme", registry) is False


def test_a_leaving_worker_the_host_no_longer_runs_counts_for_nothing(monkeypatch: pytest.MonkeyPatch,
                                                                     registry: SeatRegistry) -> None:
    _wire(monkeypatch, backend=_Backend(running=set()), domains=[], infos=[
        _Info("core_old", "acme", active=2, state=WorkerState.TERMINATING)])
    assert ti.tenant_activity("acme", running=set(), registry=registry)["active_commands"] == 0


def test_unlisted_seats_need_the_host_to_run_them(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """A record alone may be stale: a seat the host does not run, or a host that cannot say, is left alone."""
    from motet.core.distributed.seats import tenant as ts

    backend = _Backend(running={"core_w1"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme")], domains=[])
    _running_record(registry, "core_w1")
    _running_record(registry, "core_stale")
    _running_record(registry, "core_other", tenant_id="globex")
    registry.record_start("mcp_1", role="mcp_server", tenant_id="acme", host_id="h1")  # not a worker seat
    assert ts.unlisted_tenant_seats("acme", ["core_w1"], running={"core_w1", "core_other", "mcp_1"}) == []
    assert ts.unlisted_tenant_seats("acme", [], running={"core_w1", "core_stale"}) == ["core_stale", "core_w1"]
    assert ts.unlisted_tenant_seats("acme", [], running=None) == []
    workers = ts.release_tenant_seats(tenant_id="acme")
    assert workers["unlisted"] == [] and workers["hibernated"] == "core_w1" and workers["discarded"] == []


def test_a_release_that_keeps_seats_leaves_unlisted_ones_alone(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    from motet.core.distributed.seats import tenant as ts

    backend = _Backend(running={"core_w1", "core_w2", "core_lost"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme"), _Info("core_w2", "acme"), _Info("core_lost", "unassigned")], domains=[])
    for seat_id in ("core_w1", "core_w2", "core_lost"):
        _running_record(registry, seat_id)
    workers = ts.release_tenant_seats(tenant_id="acme", keep=1)
    assert workers["kept"] == ["core_w1"] and workers["discarded"] == ["core_w2"] and workers["unlisted"] == []
    assert backend.log == [("stop_worker", "core_w2")]


def test_a_backend_that_cannot_hibernate_discards_listed_and_unlisted_seats(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    from motet.core.distributed.seats import tenant as ts

    class _RunningDocker(_DockerBackend):
        def running_seat_ids(self) -> Optional[set]:
            return {"docker_w1", "docker_lost"}

    backend = _RunningDocker()
    _wire(monkeypatch, backend=backend, infos=[_Info("docker_w1", "acme"), _Info("docker_lost", "unassigned")], domains=[])
    _running_record(registry, "docker_w1")
    _running_record(registry, "docker_lost")
    workers = ts.release_tenant_seats(tenant_id="acme")
    assert workers["discarded"] == ["docker_w1", "docker_lost"] and workers["unlisted"] == ["docker_lost"]
    assert backend.log == [("discard", "docker_w1"), ("discard", "docker_lost")]


def test_the_sweep_sees_and_releases_a_tenant_whose_only_seat_lost_its_row(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """Going by the roster's own claim, the sweep found "nothing running" and never released the seat."""
    backend = _Backend(running={"core_lost"})
    lost = _Info("core_lost", "unassigned", active=1)
    _wire(monkeypatch, backend=backend, infos=[lost], domains=[_acme(ttl=60)])
    _running_record(registry, "core_lost")
    activity = ti.tenant_activity("acme", running=backend.running, registry=registry)
    assert activity["seats"] == [] and activity["unlisted"] == ["core_lost"] and activity["active_commands"] == 1
    assert ti.sweep_idle_tenants(now=0.0)["skipped"]["acme"].startswith("busy")  # its row's command counts
    lost.active_commands = 0
    assert ti.sweep_idle_tenants(now=1.0)["idle"] == {"acme": 0}
    (released,) = ti.sweep_idle_tenants(now=62.0)["released"]
    assert released["discarded"] == ["core_lost"] and released["unlisted"] == ["core_lost"] and released["hibernated"] is None
    assert backend.log[0] == ("stop_worker", "core_lost")


class _ComposeDockerBackend(_DockerBackend):
    """Docker-shaped and able to list its seat containers; Compose workers are not among them."""

    def __init__(self, running: set, refuse: Optional[set] = None) -> None:
        super().__init__()
        self.running = running
        self.refuse = refuse or set()

    def stop_seat(self, worker_id: str, timeout_seconds: int = 30, **kwargs: Any) -> Dict[str, Any]:
        if worker_id in self.refuse:
            self.log.append(("discard refused", worker_id))
            return {"success": False, "error": "docker rm failed"}
        return super().stop_seat(worker_id, timeout_seconds, **kwargs)

    def running_seat_ids(self) -> Optional[set]:
        return self.running


def _compose_worker(worker_id: str) -> _Info:
    info = _Info(worker_id, "acme")
    info.lifecycle_backend = None  # a Compose worker carries no minted-seat stamp
    return info


def _recording_readiness(monkeypatch: pytest.MonkeyPatch, infos: List[_Info], order: List[str]) -> None:
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service",
        lambda: SimpleNamespace(**listings(lambda: {i.worker_id: i for i in infos}),
                                update_worker_state=lambda w, state: order.append(f"{state.value} {w}"),
                                remove_worker=lambda w: order.append(f"row {w}")),
    )


def test_compose_workers_are_not_released_and_keep_the_mcp_server_seats(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """motet_dev 2026-10-10: the release marked acme's Compose workers terminating, could not stop them, and left them out of routing."""
    backend = _ComposeDockerBackend(running={"core_s1", "mcp_1"})
    seat = _Info("core_s1", "acme")
    seat.lifecycle_backend = "docker_run"
    infos = [_compose_worker("core_worker1"), _compose_worker("core_worker2"), seat]
    _wire(monkeypatch, backend=backend, infos=infos, domains=[_acme(ttl=0)])
    _mcp_seat(monkeypatch, registry, backend)
    order: List[str] = []
    _recording_readiness(monkeypatch, infos, order)

    report = ti.release_tenant("acme", reason="test")

    assert report["workers"]["static"] == ["core_worker1", "core_worker2"]
    assert report["workers"]["discarded"] == ["core_s1"] and not report["workers"]["errors"]
    assert not any("core_worker" in entry for entry in order)  # never marked terminating
    assert ("discard", "core_worker1") not in backend.log and ("release_mcp_server", "mcp_1") not in backend.log
    assert report["mcp_servers"]["note"] == "kept: a worker did not release"
    assert set(report["mcp_servers"]["worker_errors"]) == {"core_worker1", "core_worker2"}


def test_the_sweep_skips_a_tenant_that_compose_workers_serve(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    backend = _ComposeDockerBackend(running=set())
    _wire(monkeypatch, backend=backend, infos=[_compose_worker("core_worker1")], domains=[_acme(ttl=0)])
    monkeypatch.setenv("MOTET_TENANT_IDLE_TTL_SECONDS", "30")
    registry.mark_idle("acme", 1.0)

    report = ti.sweep_idle_tenants(now=99999.0)

    assert report["skipped"] == {"acme": "Compose workers serve it: core_worker1"}
    assert report["released"] == [] and backend.log == []
    assert registry.idle_since("acme") is None


def test_a_seat_whose_discard_failed_and_still_runs_goes_back_to_routing(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    backend = _ComposeDockerBackend(running={"core_s1"}, refuse={"core_s1"})
    seat = _Info("core_s1", "acme")
    seat.lifecycle_backend = "docker_run"
    _wire(monkeypatch, backend=backend, infos=[seat], domains=[_acme(ttl=0)])
    order: List[str] = []
    _recording_readiness(monkeypatch, [seat], order)

    report = ti.release_tenant("acme", reason="test")

    assert report["workers"]["errors"] == {"core_s1": "docker rm failed"}
    assert report["workers"]["returned"] == ["core_s1"]
    assert order.index("terminating core_s1") < order.index("ready core_s1")
    assert report["mcp_servers"]["note"] == "kept: a worker did not release"


def test_a_failed_seat_the_host_no_longer_runs_stays_out_of_routing(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    backend = _ComposeDockerBackend(running={"core_s1"}, refuse={"core_s1"})
    seat = _Info("core_s1", "acme")
    seat.lifecycle_backend = "docker_run"
    _wire(monkeypatch, backend=backend, infos=[seat], domains=[_acme(ttl=0)])
    order: List[str] = []
    _recording_readiness(monkeypatch, [seat], order)
    # The container went away during the failed discard: the host's next answer no longer lists it.
    answers = iter([{"core_s1"}, set()])
    monkeypatch.setattr("motet.core.distributed.seats.tenant._running_seat_ids", lambda: next(answers))

    report = ti.release_tenant("acme", reason="test")

    assert report["workers"]["returned"] == []
    assert "ready core_s1" not in order


def test_the_idle_pass_discards_an_mcp_server_seat_hibernated_past_its_ttl(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry,
) -> None:
    """A browser seat of a conversation nobody reopened: snapshot and record go; a workspace and a worker are not its business."""
    from motet.core.distributed.seats import tenant as ts

    discarded: List[str] = []

    class _Discarding(_Backend):
        def discard_seat(self, seat_id: str, volume_id: str = "") -> Dict[str, Any]:
            discarded.append(seat_id)
            registry.record_discard(seat_id)
            return {"success": True, "outcome": "discarded", "snapshot_forgotten": True}

    _wire(monkeypatch, backend=_Discarding(running=set()), infos=[], domains=[])
    held: Dict[str, str] = {}
    monkeypatch.setattr(ts, "_acquire_one_seat_lock", lambda seat_id, ttl: (
        None if seat_id in held else SimpleNamespace(release_sync=lambda: None)))
    for seat_id, role, snapshot in (
        ("mcp_old", "mcp_server", "mcp-server-playwright-i-aaaa-1726400000"),
        ("mcp_busy", "mcp_server", "mcp-server-playwright-i-bbbb-1726400000"),
        ("core_w1", "worker", "tenant-acme-1726400000"),
        ("ws_1", "workspace", "workspace-v1-1726400000"),
    ):
        registry.record_start(seat_id, role=role, tenant_id="acme", host_id="fc-host-1", instance_key=f"k:{seat_id}")
        registry.record_release(seat_id, "hibernated", snapshot_id=snapshot)
    since = registry.get("mcp_old").updated_at
    week = 7 * 86400
    monkeypatch.delenv("MOTET_MCP_SERVER_SNAPSHOT_TTL_S", raising=False)
    assert ti.mcp_server_snapshot_ttl_seconds() == week

    assert ti.retire_idle_mcp_server_seats(now=since + week - 60)["retired"] == []  # inside the week: kept
    held["mcp_busy"] = "an ensure waking it"
    report = ti.retire_idle_mcp_server_seats(now=since + week + 60)
    assert report["retired"] == ["mcp_old"] and "busy" in report["errors"]["mcp_busy"]
    assert discarded == ["mcp_old"] and registry.get("mcp_old") is None
    assert {r.seat_id for r in registry.list()} == {"mcp_busy", "core_w1", "ws_1"}  # other roles keep theirs
    # A seat that woke and hibernated again since the pass read it is on another version: left alone.
    held.clear()
    answer = ts.discard_mcp_server_seat(seat_id="mcp_busy", tenant_id="acme", hibernated_on="mcp-server-playwright-i-bbbb-1")
    assert answer["note"] == "moved_on" and discarded == ["mcp_old"]
    # 0 keeps every snapshot, and the sweep reports the pass.
    monkeypatch.setenv("MOTET_MCP_SERVER_SNAPSHOT_TTL_S", "0")
    assert ti.retire_idle_mcp_server_seats(now=since + 10 * week) == {"retired": [], "errors": {}, "ttl": 0}
    monkeypatch.setenv("MOTET_MCP_SERVER_SNAPSHOT_TTL_S", str(week))
    monkeypatch.setattr(ti, "retire_idle_workspaces", lambda **_: {"retired": []})
    monkeypatch.setattr(ti, "drop_memory_files", lambda **_: {"dropped": []})
    assert ti.sweep_idle_tenants(now=since + week + 60)["mcp_server_seats_retired"] == ["mcp_busy"]


def test_a_release_to_zero_lets_go_of_the_tenants_mcp_server_seats(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry,
) -> None:
    """The tenant's release lets its running MCP server seats go, each by its server's warm."""
    from motet.core.distributed.seats import tenant as ts

    registry.record_start("mcp_link", role="mcp_server", tenant_id="acme", host_id="h", instance_key="github:acme")
    registry.record_start("mcp_cold", role="mcp_server", tenant_id="acme", host_id="h", instance_key="files:acme",
                          fields={"warm": "false"})
    registry.record_start("mcp_other", role="mcp_server", tenant_id="globex", host_id="h", instance_key="github:globex")
    calls: List[Any] = []

    def _release(*, seat_id: str, tenant_id: str, keep_memory: bool, generation: int) -> Dict[str, Any]:
        calls.append((seat_id, tenant_id, keep_memory))
        return {"success": seat_id != "mcp_cold", "error": "host said no"}

    monkeypatch.setattr(ts, "release_mcp_server_seat", _release)

    report = ti._release_mcp_server_seats("acme")

    assert sorted(calls) == [("mcp_cold", "acme", False), ("mcp_link", "acme", True)]
    assert report == {"released": ["mcp_link"], "errors": {"mcp_cold": "host said no"}}


# --- MCP server seats: what the idle pass ends ---

_LINK_ENTRY = {"config": {"transport": "stdio", "command": "srv", "exec_image": "img@sha256:" + "ab" * 32,
                          "bundle_version": "v1", "instance_timeout": 600}}


def _link_record(**kw: Any) -> SimpleNamespace:
    base = dict(seat_id="mcp_1", tenant_id="acme", service_id="weather", instance_key="weather:acme:default",
                state="running", created_at=1000.0, run_started_at=1000.0, owner="", generation=1, fields={})
    return SimpleNamespace(**{**base, **kw})


@pytest.mark.parametrize("kwargs, record, verdict", [
    (dict(entry=_LINK_ENTRY, last_used=1500.0), {}, ""),                       # in use
    (dict(entry=None), {}, "uninstalled"),
    (dict(entry=_LINK_ENTRY, ended_at=1200.0), {}, "ended"),                    # restarted since it started
    (dict(entry=_LINK_ENTRY, ended_at=900.0, last_used=1500.0), {}, ""),        # restarted before it started
    (dict(entry=_LINK_ENTRY, use_allowed=False), {}, "revoked"),
    (dict(entry=_LINK_ENTRY, use_allowed=True, last_used=1500.0), {}, ""),
    (dict(entry=_LINK_ENTRY, last_used=1100.0), {}, "idle"),                    # 600 s unused at now=1800
    (dict(entry=_LINK_ENTRY, last_used=1100.0), {"state": "hibernated"}, ""),  # already asleep: nothing to release
    (dict(entry=None), {"instance_key": "weather:discovery-tenant:publish-v1", "run_started_at": 1700.0}, ""),
    (dict(entry=None), {"instance_key": "weather:discovery-tenant:publish-v1", "run_started_at": 100.0}, "listing_left"),
])
def test_what_the_idle_pass_ends_of_the_mcp_server_seats(kwargs, record, verdict) -> None:
    assert ti.stream_link_seat_verdict(_link_record(**record), now=1800.0, **kwargs) == verdict


def test_the_sweep_releases_an_idle_seat_discards_the_others_and_wakes_no_sleeping_tenant(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry,
) -> None:
    from motet.core.distributed import tenant_valkey_sleep

    for seat_id, tenant, service in (("mcp_idle", "acme", "weather"), ("mcp_gone", "acme", "files"),
                                     ("mcp_asleep", "globex", "weather"), ("mcp_used", "acme", "search")):
        registry.record_start(seat_id, role="mcp_server", tenant_id=tenant, host_id="h",
                              instance_key=f"{service}:{tenant}:default", service_id=service)
    read: List[str] = []
    monkeypatch.setattr("motet.core.bundles.mcp_installs.installed_mcp_service",
                        lambda tenant, service: read.append(tenant) or (None if service == "files" else _LINK_ENTRY))
    monkeypatch.setattr(ti, "_link_seat_facts", lambda record, entry, client: (
        {"last_used": 0.0} if record.seat_id == "mcp_idle" else {"last_used": 10 ** 12}))
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: object())
    monkeypatch.setattr(tenant_valkey_sleep, "sleep_enabled", lambda: True)
    monkeypatch.setattr(tenant_valkey_sleep, "valkey_asleep", lambda tenant: tenant == "globex")
    acts: List[Any] = []
    monkeypatch.setattr("motet.core.distributed.seats.tenant.release_mcp_server_seat",
                        lambda **kw: acts.append(("release", kw["seat_id"], kw["keep_memory"])) or {"success": True})
    monkeypatch.setattr(ti, "discard_mcp_server_seat",
                        lambda **kw: acts.append(("discard", kw["seat_id"])) or {"success": True})

    report = ti.sweep_stream_link_seats(now=time.time() + 10 ** 6)

    assert sorted(acts) == [("discard", "mcp_gone"), ("release", "mcp_idle", True)]
    assert report["reasons"] == {"mcp_idle": "idle", "mcp_gone": "uninstalled"}
    assert "globex" not in read  # a sleeping tenant's working set is not read


# --- a workspace its person keeps awake ---


def _workspace(registry: SeatRegistry, seat_id: str, *, kept_until: float = 0.0) -> None:
    """A running workspace of acme; kept awake until ``kept_until`` (the platform's mark) when given."""
    registry.record_start(seat_id, role="workspace", tenant_id="acme", host_id="fc-host-1", owner="core_w1",
                          fields={"conversation_id": "c1", "volume_id": f"ws-acme-{seat_id}"})
    if kept_until:
        registry.keep_awake(seat_id, kept_until, now=0.0, conversation_id="c1", choice="1h", by="u1")


def _workspace_releases(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """The workspaces a release releases, in order; the tenant's Valkey (usage reports) on an in-memory Redis."""
    from motet.core.distributed.seats import keep_awake, workspace_usage
    from tests.fixtures.memory_redis import MemoryRedis

    released: List[str] = []

    def _release(*, seat_id: str, tenant_id: str, keep_memory: bool, generation: int) -> Dict[str, Any]:
        released.append(seat_id)
        return {"success": True, "outcome": "hibernated"}

    monkeypatch.setattr(ti, "release_workspace_seat", _release)
    redis = MemoryRedis()
    monkeypatch.setattr(workspace_usage, "_client", lambda: redis)
    monkeypatch.setattr(keep_awake, "_client", lambda: redis)
    monkeypatch.setattr(ti, "sweep_stream_link_seats", lambda **_: {"ended": []})
    monkeypatch.setattr(ti, "retire_idle_workspaces", lambda **_: {"retired": []})
    return released


def test_a_kept_awake_workspace_survives_a_release_while_the_workers_go(
        monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    backend = _Backend(running={"core_w1"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme")], domains=[_acme(ttl=600)])
    released = _workspace_releases(monkeypatch)
    _workspace(registry, "workspace_kept", kept_until=time.time() + 3600)
    _workspace(registry, "workspace_other")

    activity = ti.tenant_activity("acme", running={"core_w1"}, registry=registry, now=1000.0)
    assert activity["workspaces"] == ["workspace_other"] and activity["kept_awake"] == ["workspace_kept"]
    assert ti.sweep_idle_tenants(now=1000.0)["idle"] == {"acme": 0}
    (entry,) = ti.sweep_idle_tenants(now=1601.0)["released"]
    assert entry["hibernated"] == "core_w1"  # the workers go
    assert entry["workspaces_released"] == ["workspace_other"] and entry["workspaces_kept_awake"] == ["workspace_kept"]
    assert released == ["workspace_other"]  # the kept-awake workspace is never released


def test_work_without_workspace_memory_stops_every_workspace_and_drops_kept_memory(
        monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """An emergency key rotation: no managed process may resume holding the old workspace authority."""
    backend = _Backend(running={"core_w1"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme")], domains=[_acme()])
    _workspace_releases(monkeypatch)
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="fc-host-1")
    _workspace(registry, "workspace_kept", kept_until=time.time() + 3600)
    _workspace(registry, "workspace_warm")
    registry.record_release("workspace_warm", "hibernated", snapshot_id="workspace-ws-acme-workspace_warm-1")
    kept_memory: Dict[str, bool] = {}

    def _release(*, seat_id: str, tenant_id: str, keep_memory: bool, generation: int) -> Dict[str, Any]:
        kept_memory[seat_id] = keep_memory
        return {"success": True, "outcome": "stopped"}

    dropped: List[str] = []
    answers = {"workspace_warm": {"success": True, "snapshot_id": "workspace-ws-acme-workspace_warm-1"}}
    monkeypatch.setattr(ti, "release_workspace_seat", _release)
    monkeypatch.setattr(ti, "holds_memory_file", lambda record: record.seat_id == "workspace_warm")
    monkeypatch.setattr(ti, "drop_memory_file",
                        lambda *, seat_id, tenant_id, wait_seconds: dropped.append(seat_id) or answers[seat_id])
    ran: list = []

    report, _ = ti.release_and_run("acme", lambda: ran.append("work"), reason="key rotation", all_released=True,
                                   workspace_memory=False)
    assert kept_memory == {"workspace_kept": False}  # stopped, not hibernated, the kept-awake one too
    assert dropped == ["workspace_warm"] and report["workspace_memory_files"]["dropped"] == ["workspace_warm"]
    assert ran == ["work"]

    # A memory file that is not dropped leaves a process to resume: the work does not run.
    answers["workspace_warm"] = {"success": False, "error": "host unreachable"}
    with pytest.raises(ti.SeatsNotReleased, match="workspace_warm") as refused:
        ti.release_and_run("acme", lambda: ran.append("again"), reason="key rotation", all_released=True,
                           workspace_memory=False)
    assert ran == ["work"] and refused.value.errors == {"workspace_warm": "host unreachable"}


def test_an_expired_keep_awake_does_not_spare_its_workspace(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    backend = _Backend(running={"core_w1"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme")], domains=[_acme(ttl=600)])
    released = _workspace_releases(monkeypatch)
    monkeypatch.setattr("motet.core.audit.events.record_api_action", lambda *_a, **_k: None)  # its end's row
    _workspace(registry, "workspace_kept", kept_until=1200.0)  # ends between the two passes

    assert ti.tenant_activity("acme", running={"core_w1"}, registry=registry, now=1000.0)["kept_awake"] == ["workspace_kept"]
    ti.sweep_idle_tenants(now=1000.0)
    (entry,) = ti.sweep_idle_tenants(now=1601.0)["released"]
    assert entry["workspaces_released"] == ["workspace_kept"] and entry["workspaces_kept_awake"] == []
    assert released == ["workspace_kept"]


def test_a_tenant_whose_only_running_seat_is_a_kept_awake_workspace_runs_nothing(
        monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    backend = _Backend(running=set())
    _wire(monkeypatch, backend=backend, infos=[], domains=[_acme(ttl=600)])
    released = _workspace_releases(monkeypatch)
    _workspace(registry, "workspace_kept", kept_until=time.time() + 3600)

    report = ti.sweep_idle_tenants(now=1000.0)
    assert report["skipped"]["acme"] == "workspaces kept awake: workspace_kept; nothing running"
    assert report["idle"] == {} and registry.idle_since("acme") is None and released == []


def test_the_sweep_ends_a_keep_awake_whose_workspace_ran_no_program_then_releases_it_as_any_other(
        monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    from motet.core.distributed.seats import workspace_usage

    backend = _Backend(running={"core_w1"})
    _wire(monkeypatch, backend=backend, infos=[_Info("core_w1", "acme")], domains=[_acme(ttl=600)])
    released = _workspace_releases(monkeypatch)
    monkeypatch.setattr("motet.core.audit.events.record_api_action", lambda *_a, **_k: None)
    _workspace(registry, "workspace_kept", kept_until=time.time() + 3600)
    workspace_usage.note_usage("acme", "workspace_kept", {"used_bytes": 1, "total_bytes": 2}, running=[])

    first = ti.sweep_idle_tenants(now=1000.0)
    assert first["keep_awake_ended"] == ["workspace_kept"] and registry.kept_awake_until(["workspace_kept"]) == {}
    (entry,) = ti.sweep_idle_tenants(now=1601.0)["released"]
    assert entry["workspaces_released"] == ["workspace_kept"] and released == ["workspace_kept"]


def _valkey_asleep(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry, tenant: str = "acme") -> List[str]:
    """``tenant``'s Valkey sleeps as the platform records it: in the asleep set and its seat's record hibernated.
    Its own Valkey is never reached: every read of it is recorded in the list returned, and answered ASLEEP."""
    from motet.core.distributed import tenant_valkey_sleep
    from motet.core.distributed.seats import keep_awake, workspace_usage
    from motet.core.distributed.seats.roles import valkey_seat_id

    monkeypatch.setattr(tenant_valkey_sleep, "sleep_enabled", lambda: True)
    monkeypatch.setattr(tenant_valkey_sleep, "asleep_tenants", lambda **_: frozenset({tenant}))
    registry.record_start(valkey_seat_id(tenant), role="valkey", tenant_id=tenant, host_id="fc-host-1")
    registry.record_release(valkey_seat_id(tenant), "hibernated", snapshot_id="snap-valkey")
    woken: List[str] = []

    def _asleep() -> Any:
        woken.append(tenant)
        raise AssertionError("a sweep never wakes the tenant's Valkey")

    monkeypatch.setattr(keep_awake, "_client", _asleep)
    monkeypatch.setattr(workspace_usage, "_client", _asleep)
    return woken


def test_while_the_tenants_valkey_sleeps_a_keep_awake_at_its_end_time_ends_and_its_workspace_goes_after_the_ttl(
        monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    from motet.core.distributed.seats import keep_awake

    backend = _Backend(running=set())
    domains = _wire(monkeypatch, backend=backend, infos=[], domains=[_acme(ttl=600)])
    released = _workspace_releases(monkeypatch)
    rows: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action", lambda envelope, **_k: rows.append(envelope))
    woken = _valkey_asleep(monkeypatch, registry)
    _workspace(registry, "workspace_kept", kept_until=time.time() + 3600)
    _workspace(registry, "workspace_lapsed", kept_until=900.0)
    assert domains.list_domains() == []  # the listing the sweep walks leaves acme out

    first = ti.sweep_idle_tenants(now=1000.0)
    assert first["keep_awake_ended"] == ["workspace_lapsed"]
    assert registry.keep_awake_marks(["workspace_lapsed"]) == {}
    (row,) = rows
    assert row["tenant_id"] == "acme" and row["principal_id"] == "platform"
    assert row["detail"] == f"workspace_lapsed: {keep_awake.LAPSED}" and row["conversation_id"] == "c1"
    ending = keep_awake.endings(["workspace_lapsed"], registry=registry)["workspace_lapsed"]
    assert ending.kind == "time_chosen" and ending.ended_at == 900.0 and ending.conversation_id == "c1"
    # Counted toward its TTL, so reported idle, not skipped.
    assert "acme" not in first["skipped"] and first["idle"] == {"acme": 0} and released == []

    # The TTL is the domain's stored record (600 s, not the platform's 1800 s).
    assert ti.sweep_idle_tenants(now=1599.0)["idle"] == {"acme": 599} and released == []
    second = ti.sweep_idle_tenants(now=1601.0)
    assert second["lapsed_workspaces_released"] == ["workspace_lapsed"] and released == ["workspace_lapsed"]
    assert registry.idle_since("acme") is None
    assert set(domains.stored_reads) == {"acme"} and woken == []


def test_while_the_tenants_valkey_sleeps_a_keep_awake_in_force_is_left_alone(
        monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    backend = _Backend(running=set())
    domains = _wire(monkeypatch, backend=backend, infos=[], domains=[_acme(ttl=600)])
    released = _workspace_releases(monkeypatch)
    rows: List[Any] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action", lambda envelope, **_k: rows.append(envelope))
    woken = _valkey_asleep(monkeypatch, registry)
    _workspace(registry, "workspace_kept", kept_until=time.time() + 3600)

    for now in (1000.0, 5000.0):
        report = ti.sweep_idle_tenants(now=now)
        assert report["skipped"]["acme"] == "its Valkey sleeps" and "keep_awake_ended" not in report
        assert report["idle"] == {} and "lapsed_workspaces_released" not in report
    assert registry.kept_awake_until(["workspace_kept"]) and registry.idle_since("acme") is None
    assert released == [] and rows == [] and domains.stored_reads == [] and woken == []


def test_a_sleeping_tenant_with_nothing_running_costs_no_tenant_read(
        monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    backend = _Backend(running=set())
    domains = _wire(monkeypatch, backend=backend, infos=[], domains=[_acme(ttl=600)])
    released = _workspace_releases(monkeypatch)
    woken = _valkey_asleep(monkeypatch, registry)
    _workspace(registry, "workspace_hibernated")
    registry.record_release("workspace_hibernated", "stopped")
    from motet.core.distributed import tenant_valkey_sleep

    asked: List[str] = []
    real = tenant_valkey_sleep.valkey_asleep
    monkeypatch.setattr(tenant_valkey_sleep, "valkey_asleep",
                        lambda tid, reg=None: asked.append(tid) or real(tid, reg))

    report = ti.sweep_idle_tenants(now=1000.0)
    assert "acme" not in report["skipped"] and report["checked"] == 0
    assert domains.stored_reads == [] and woken == [] and released == []
    assert asked == []  # not even its Valkey seat's state is asked for


def test_a_kept_awake_workspace_does_not_keep_its_tenants_valkey_up(registry: SeatRegistry) -> None:
    from motet.core.distributed.seats.roles import valkey_seat_id
    from motet.core.distributed.tenant_valkey_sleep import _other_seats

    registry.record_start(valkey_seat_id("acme"), role="valkey", tenant_id="acme", host_id="fc-host-1")
    _workspace(registry, "workspace_kept", kept_until=time.time() + 3600)
    assert _other_seats(registry, "acme", ("running",)) == []
    _workspace(registry, "workspace_other")
    assert _other_seats(registry, "acme", ("running",)) == ["workspace_other"]
