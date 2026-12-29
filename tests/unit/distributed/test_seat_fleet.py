"""
Motet - Firecracker Seat Fleet Tests

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    The fleet is one backend over one Firecracker backend per host row: an
    action on a seat goes to the host its record names, a start to the host
    holding what it restores from or else the default active host, the
    reconcile runs per host and refreshes each row from its shelf. A wake on
    its version's host reads no shelf; the other hosts are ranked by load
    only when that host passes the start on. The
    registry's host table takes its rows from the environment and the API
    and keeps a row's state and stamp across re-addressing. A registry read
    placement needs that fails raises ``SeatPlacementUnavailable`` and sends
    no start; a start reads the seat's record and a workspace's owner once.
    An MCP server seat has no owner: it is placed by its own snapshot, else
    by load, and its link is handed on as its host answered it. A workspace
    is offered its own saved memory and no other workspace's. A fenced
    host's workspace or tenant Valkey with no record keeps its volume for
    its next wake; one whose replacement runs elsewhere is a fork, stopped
    without a hold or a push.

Dependencies:
    - motet.core.distributed.seats.backends_fleet: FirecrackerSeatFleet
    - motet.core.distributed.seats.registry: SeatRegistry over MemorySeatStore

Usage:
    pytest tests/unit/distributed/test_seat_fleet.py -q

Notes:
    - Per-host backends are replaced by recorders; no HTTP is made.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from tests.fixtures.memory_redis import MemoryRedis

from motet.core.distributed.seats import backends_fleet as fleet_mod
from motet.core.distributed.seats.registry import (
    DOCKER_HOST_URL,
    HOST_STATE_DRAINING,
    MemorySeatStore,
    SeatHost,
    SeatRegistry,
    configured_hosts,
    set_seat_registry,
)
from motet.core.distributed.seats.backends import Capability, SeatStart


class _Recorder:
    """Stands in for a per-host FirecrackerSeatBackend.

    Records every call as ``(name, args, kwargs)``. A ``start_seat`` is
    recorded by the kind of start it is (``start_tenant_seat`` for a worker
    from the tenant shelf, ``start_worker`` for a blank, ``start_media_seat``,
    ``start_bundle_seat``, ...) with the seat, the tenant and the sizing and
    hint the fleet gave it, which is what the placement tests read; a
    ``hibernate_seat`` by the role of the seat (its id prefix).
    """

    _STARTS = {"worker": "start_tenant_seat", "bundle": "start_bundle_seat", "media": "start_media_seat",
               "device_broker": "start_device_broker_seat",
               "mcp_server": "start_mcp_server_seat", "workspace": "start_workspace_seat", "valkey": "start_valkey_seat"}
    _SHELVES = {"core_": "hibernate_worker", "mcp_": "hibernate_mcp_server_seat",
                "workspace_": "hibernate_workspace_seat", "bundle_": "hibernate_bundle_seat", "media_": "hibernate_media_seat",
                "broker_": "hibernate_device_broker_seat"}
    capabilities = frozenset({Capability.HIBERNATE, Capability.HOST_OBSERVATION, Capability.SEAT_LOGS, Capability.BUNDLE_DISK})

    def seat_capabilities(self, seat_id):
        return frozenset(self.capabilities)

    def __init__(self, host: SeatHost) -> None:
        self.host = host
        self.base_url = host.agent_url
        self.registry_host_id = host.host_id
        self.registry_agent_url = host.agent_url
        self.calls: List[tuple] = []
        self.observation: Dict[str, Any] = {"running_seat_ids": [], "stamp": {"rootfs": {"worker": host.host_id + "-rootfs"}}, "admission": {"committed_ratio": 1.0}}
        self.admission: Dict[str, Any] = {"committed_ratio": 1.0, "seats": 1, "gate": {"busy": 0, "waiting": 0}}
        self.full = False
        self.unreachable = False
        self.push_fails = False
        self.slow_pushes: set = set()  # versions or volumes whose push is still queued when the wait ends
        self.refuses_handoff = False  # its gateway takes no tenant Valkey hand-off
        self.valkey_handoffs: List[str] = []  # the tenants its gateway knows
        self.silent = False
        self.slow = False
        self.running: List[str] = [f"{host.host_id}-seat"]

    def start_seat(self, start: SeatStart) -> Dict[str, Any]:
        name = "start_worker" if start.blank else self._STARTS[start.role]
        args: tuple
        kwargs: Dict[str, Any]
        if start.role in ("mcp_server", "workspace"):
            args, kwargs = (start.seat_id,), {"tenant_id": start.tenant_id, **start.options}
        elif start.blank:
            args, kwargs = (start.seat_id,), {"concurrency": start.concurrency, "tenant_id": start.tenant_id, "cpu_weight": start.cpu_weight}
        elif start.role == "worker":
            args, kwargs = (start.seat_id, start.tenant_id), {"concurrency": start.concurrency, "cpu_weight": start.cpu_weight}
        elif start.role == "device_broker":
            args, kwargs = (start.seat_id, start.tenant_id), {}
        else:
            args, kwargs = (start.seat_id, start.tenant_id), {**start.options, **({"concurrency": start.concurrency} if start.concurrency else {})}
        if start.snapshot_hint:
            kwargs["snapshot_hint"] = start.snapshot_hint
        return self._call(name, args, kwargs)

    def hibernate_seat(self, seat_id: str, tenant_id: str, *, force: bool = False) -> Dict[str, Any]:
        name = next((n for prefix, n in self._SHELVES.items() if seat_id.startswith(prefix)), "hibernate_worker")
        return {**self._call(name, (seat_id, tenant_id), {}), "outcome": "hibernated"}

    def stop_seat(self, seat_id: str, timeout_seconds: int = 30, *, tenant_id: str = "", force: bool = False) -> Dict[str, Any]:
        return self._call("stop_worker", (seat_id,), {})

    def restart_seat(self, seat_id: str) -> Dict[str, Any]:
        return self._call("restart_worker", (seat_id,), {})

    def discard_seat(self, seat_id: str, volume_id: str = "", *, keep_volume_history: bool = False) -> Dict[str, Any]:
        return self._call("discard_seat", (seat_id, volume_id), {"keep_volume_history": keep_volume_history})

    def _call(self, name: str, args: tuple, kwargs: Dict[str, Any]) -> Any:
        self.calls.append((name, args, kwargs))
        if name.startswith("start_") and self.unreachable:
            return {"success": False, "note": "host_unreachable", "error": "connect failed"}
        if name.startswith("start_") and self.slow:
            return {"success": False, "note": "timed_out", "error": "read timeout"}
        if name.startswith("start_") and self.full:
            return {"success": False, "note": "no_capacity", "error": "host full"}
        if name in ("start_mcp_server_seat", "start_workspace_seat"):
            address = {"fc-host-1": "172.31.86.53", "fc-host-2": "172.31.83.56"}.get(self.host.host_id, "172.31.0.9")
            return {"success": True, "host": self.host.host_id, "link": {
                "host": "10.77.4.2", "port": 7788, "secret": "s3cret", "http_port": 3301,
                "routable": {"host": address, "port": 21008, "http_port": 21009},
            }}
        return {"success": True, "host": self.host.host_id}

    def __getattr__(self, name: str):
        def _call(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((name, args, kwargs))
            if name == "tenant_snapshot_id":
                return None
            if name == "running_seat_ids":
                return list(self.running)
            if name == "shelf_status":
                return {"admission": self.admission}
            if name == "push_snapshot":
                if self.push_fails or {args[0] if args else "", kwargs.get("volume_id", "")} & self.slow_pushes:
                    return {"success": True, "pushed": False, "volume_pushed": False, "note": "still_pushing"}
                return {"success": True, "pushed": bool(args[0]) if args else False, "volume_pushed": bool(kwargs.get("volume_id"))}
            if name == "drop_left_volumes":
                return {"success": True, "removed": sorted(args[0]), "set_aside": [], "kept": [], "versions_deleted": []}
            if name == "hand_off_tenant_valkey":
                if self.refuses_handoff:
                    return {"success": False, "note": "running", "error": "it runs here"}
                address = {"fc-host-1": "10.99.0.1", "fc-host-2": "10.99.0.2"}.get(self.host.host_id, "10.99.0.9")
                return {"success": True, "gateway": {"host": address, "port": 6390, "db": 0}}
            if name == "observe_seat_hosts":
                if self.silent:
                    return {self.host.host_id: False}
                fleet_mod.get_seat_registry().record_observation(
                    self.host.host_id, {"running_seat_ids": list(self.running), "valkey_handoffs": list(self.valkey_handoffs)})
                return {self.host.host_id: True}
            if name == "reconcile_seat_registry" and self.silent:
                return None
            if name == "reconcile_seat_registry":
                registry = fleet_mod.get_seat_registry()
                registry.record_observation(self.host.host_id, self.observation)
                return {"host_id": self.host.host_id, "running_on_host": 1, "missing_on_host": [], "orphans_terminated": []}
            return {"success": True, "host": self.host.host_id}
        return _call


@pytest.fixture(autouse=True)
def valkey(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    """The sent-start sets and the placement lock every fleet (platform member) shares."""
    redis = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    return redis


@pytest.fixture()
def registry(monkeypatch: pytest.MonkeyPatch) -> SeatRegistry:
    monkeypatch.delenv("MOTET_LIFECYCLE_FC_BASE_URL", raising=False)
    monkeypatch.delenv("MOTET_LIFECYCLE_FC_HOSTS", raising=False)
    reg = SeatRegistry(MemorySeatStore())
    set_seat_registry(reg)
    yield reg
    set_seat_registry(None)


def _fleet(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> fleet_mod.FirecrackerSeatFleet:
    fleet = fleet_mod.FirecrackerSeatFleet(timeout_seconds=30, token="t")
    monkeypatch.setattr(fleet, "backend_for", lambda host: fleet._backends.setdefault(host.host_id, _Recorder(host)))
    return fleet


def test_the_environment_names_hosts_and_rows_keep_their_state_and_stamp(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_BASE_URL", "http://a:9400/")
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-2=http://b:9400, fc-host-3=http://c:9400;bad-entry")
    assert configured_hosts() == [("fc-host-1", "http://a:9400"), ("fc-host-2", "http://b:9400"), ("fc-host-3", "http://c:9400")]
    rows = registry.ensure_configured_hosts()
    assert [h.host_id for h in rows] == ["fc-host-1", "fc-host-2", "fc-host-3"]
    # An operator drains one and its shelf stamps it; re-addressing keeps both.
    assert registry.set_host_state("fc-host-2", HOST_STATE_DRAINING).state == "draining"
    registry.refresh_host("fc-host-2", stamp={"kernel": "vmlinux-6.1"}, capacity={"committed_ratio": 0.4})
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-2=http://b2:9400")
    row = registry.ensure_configured_hosts()[1]
    assert (row.agent_url, row.state, row.stamp, row.capacity["committed_ratio"]) == ("http://b2:9400", "draining", {"kernel": "vmlinux-6.1"}, 0.4)
    assert [h.host_id for h in registry.list_hosts() if h.state == "active"] == ["fc-host-1", "fc-host-3"]
    with pytest.raises(ValueError):
        registry.set_host_state("fc-host-1", "gone")
    assert registry.set_host_state("nobody", "active") is None and registry.refresh_host("nobody") is None


def test_listing_hosts_is_a_read_unless_a_configured_row_is_missing_or_readdressed(
        monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """A seat start lists the hosts many times; each used to read every configured row again (dev-ovh, 2026-11-19:
    about 400 host-row reads a start). The rows just listed say whether the environment's hosts are all there."""
    from motet.core.distributed.seats.registry import _key
    from tests.unit.distributed.test_seat_registry import _CountingStore

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    ensured: List[int] = []
    real = registry.ensure_configured_hosts
    monkeypatch.setattr(registry, "ensure_configured_hosts", lambda: ensured.append(1) or real())

    # The first listing finds no row and writes the environment's.
    assert [h.host_id for h in fleet.hosts()] == ["fc-host-1", "fc-host-2"] and len(ensured) == 1

    # From then on a listing is two round trips and writes nothing.
    plain = registry.store
    registry.store = counting = _CountingStore(plain)
    for _ in range(5):
        fleet.hosts()
    assert len(ensured) == 1 and counting.calls == ["smembers", "mget"] * 5
    registry.store = plain

    # An operator's change to a row is not a reason to write: its state and stamp are the row's own.
    registry.set_host_state("fc-host-2", HOST_STATE_DRAINING)
    assert [h.state for h in fleet.hosts()] == ["active", "draining"] and len(ensured) == 1

    # The environment names another host, or another address: written at the next listing.
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b2:9400,fc-host-3=http://c:9400")
    hosts = fleet.hosts()
    assert [(h.host_id, h.agent_url) for h in hosts] == [
        ("fc-host-1", "http://a:9400"), ("fc-host-2", "http://b2:9400"), ("fc-host-3", "http://c:9400")]
    assert hosts[1].state == "draining" and len(ensured) == 2

    # A configured row that was removed is back at the next listing.
    registry.store.delete(_key("host", "fc-host-3"))
    registry.store.srem(_key("hosts"), "fc-host-3")
    assert [h.host_id for h in fleet.hosts()] == ["fc-host-1", "fc-host-2", "fc-host-3"] and len(ensured) == 3


def test_actions_go_to_the_seats_host_and_starts_to_the_snapshots_host(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    assert sorted(hosts) == ["fc-host-1", "fc-host-2"]
    # A seat the registry places on host 2: its hibernate goes there.
    registry.record_start("core_w2", role="worker", tenant_id="acme", host_id="fc-host-2", snapshot_id="tenant-acme-1")
    fleet.hibernate_seat("core_w2", "acme")
    assert hosts["fc-host-2"].calls[-1][0] == "hibernate_worker" and not hosts["fc-host-1"].calls
    # A start for that tenant's worker goes to the host holding its newest hibernated snapshot.
    registry.record_release("core_w2", "hibernated", snapshot_id="tenant-acme-2")
    fleet.start_seat(SeatStart(role="worker", seat_id="core_new", tenant_id="acme"))
    # ...and carries the version as a hint, so the host restores that one (pulling it if its shelf lost it).
    assert hosts["fc-host-2"].calls[-1] == ("start_tenant_seat", ("core_new", "acme"), {"concurrency": 0, "cpu_weight": 0, "snapshot_hint": "tenant-acme-2"})
    # A tenant with nothing on the shelf goes to the least loaded active host; a draining host is never a candidate.
    hosts["fc-host-1"].admission = {"committed_ratio": 0.4, "seats": 2, "gate": {"busy": 0, "waiting": 0}}
    hosts["fc-host-2"].admission = {"committed_ratio": 0.2, "seats": 1, "gate": {"busy": 1, "waiting": 2}}  # a release in flight
    fleet.start_seat(SeatStart(role="media", seat_id="media_globex", tenant_id="globex"))
    assert hosts["fc-host-1"].calls[-1][0] == "start_media_seat"  # host 2 has three writes on its gate
    hosts["fc-host-2"].admission["gate"] = {"busy": 0, "waiting": 0}
    fleet.start_seat(SeatStart(role="media", seat_id="media_initech", tenant_id="initech"))
    assert hosts["fc-host-2"].calls[-1][0] == "start_media_seat"  # now the lower committed ratio wins
    registry.set_host_state("fc-host-2", HOST_STATE_DRAINING)
    fleet.start_seat(SeatStart(role="worker", seat_id="core_blank", blank=True, tenant_id="initech"))
    assert hosts["fc-host-1"].calls[-1][0] == "start_worker"
    registry.set_host_state("fc-host-2", "active")
    # A host that refuses for capacity passes the start to the next; a refusal by every host is the last answer.
    hosts["fc-host-2"].full = True
    assert fleet.start_seat(SeatStart(role="worker", seat_id="core_blank2", blank=True, tenant_id="umbrella"))["success"] is True
    assert hosts["fc-host-2"].calls[-1][0] == "start_worker" and hosts["fc-host-1"].calls[-1][0] == "start_worker"
    hosts["fc-host-1"].full = True
    assert fleet.start_seat(SeatStart(role="worker", seat_id="core_blank3", blank=True, tenant_id="umbrella"))["note"] == "no_capacity"
    hosts["fc-host-1"].full = hosts["fc-host-2"].full = False
    # A host whose shelf does not answer is ranked by its row's last report.
    monkeypatch.setattr(hosts["fc-host-2"], "shelf_status", lambda: (_ for _ in ()).throw(RuntimeError("down")), raising=False)
    registry.refresh_host("fc-host-2", capacity={"committed_ratio": 9.0, "seats": 40})
    fleet.start_seat(SeatStart(role="media", seat_id="media_wayne", tenant_id="wayne"))
    assert hosts["fc-host-1"].calls[-1][0] == "start_media_seat"
    # An MCP server seat restores beside its own instance's snapshot.
    registry.record_start("mcp_1", role="mcp_server", tenant_id="acme", host_id="fc-host-1", instance_key="github:acme:default", snapshot_id="mcp-server-github-i-1-1")
    registry.record_release("mcp_1", "hibernated", snapshot_id="mcp-server-github-i-1-2")
    fleet.start_seat(SeatStart(role="mcp_server", seat_id="mcp_new", tenant_id="acme", options={"service_id": "github", "instance_key": "github:acme:default"}))
    assert hosts["fc-host-1"].calls[-1][0] == "start_mcp_server_seat"
    # An MCP server seat with no snapshot has no owner to sit beside (it is reached through Valkey): placed by
    # load, whichever host the tenant's worker runs on (core_w2's record is on host 2, whose row reports it loaded).
    hosts["fc-host-1"].admission = {"committed_ratio": 0.0, "seats": 0, "gate": {"busy": 0, "waiting": 0}}
    before = len(hosts["fc-host-2"].calls)
    fleet.start_seat(SeatStart(role="mcp_server", seat_id="mcp_fresh", tenant_id="acme", options={"service_id": "weather", "instance_key": "weather:acme:new"}))
    assert hosts["fc-host-1"].calls[-1][:2] == ("start_mcp_server_seat", ("mcp_fresh",))
    assert not [c for c in hosts["fc-host-2"].calls[before:] if c[0].startswith("start_")]
    # A hibernated snapshot the host reports stale does not pull a start to that host: the blank is placed by load.
    registry.record_start("core_w_old", role="worker", tenant_id="acme", host_id="fc-host-2", snapshot_id="tenant-acme-9")
    registry.record_release("core_w_old", "hibernated", snapshot_id="tenant-acme-9")
    registry.record_observation("fc-host-2", {"running_seat_ids": [], "stale_snapshot_ids": ["tenant-acme-9", "tenant-acme-2"]})
    hosts["fc-host-2"].admission = {"committed_ratio": 0.9, "seats": 9, "gate": {"busy": 0, "waiting": 0}}
    fleet.start_seat(SeatStart(role="worker", seat_id="core_w_new", tenant_id="acme"))
    assert hosts["fc-host-1"].calls[-1][0] == "start_tenant_seat"
    registry.record_observation("fc-host-2", {"running_seat_ids": [], "stale_snapshot_ids": []})
    fleet.start_seat(SeatStart(role="worker", seat_id="core_w_new2", tenant_id="acme"))
    assert hosts["fc-host-2"].calls[-1][0] == "start_tenant_seat"  # fresh again: locality
    fleet.start_seat(SeatStart(role="workspace", seat_id="workspace_fresh", tenant_id="acme", options={"image_stack": "py", "volume_id": "v", "workspace_key": "k", "owner_seat_id": "core_w2"}))
    assert hosts["fc-host-2"].calls[-1][0] == "start_workspace_seat"  # core_w2's record is on host 2
    # Fleet-wide answers.
    assert sorted(fleet.running_seat_ids()) == ["fc-host-1-seat", "fc-host-2-seat"]
    assert fleet.registry_host_id == ""


def test_no_active_host_is_an_error_not_a_guess(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    fleet = _fleet(registry, monkeypatch)
    with pytest.raises(fleet_mod.NoSeatHostError):
        fleet.start_seat(SeatStart(role="worker", seat_id="mcp_x", blank=True))


def test_reconcile_runs_per_host_and_refreshes_each_row_from_its_shelf(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    report = fleet.reconcile_seat_registry(act=True)
    assert report["host_count"] == 2 and report["running_on_host"] == 2 and report["unanswered"] == []
    assert sorted(report["hosts"]) == ["fc-host-1", "fc-host-2"] and report["orphans_terminated"] == []
    rows = {h.host_id: h for h in registry.list_hosts()}
    assert rows["fc-host-1"].stamp == {"rootfs": {"worker": "fc-host-1-rootfs"}} and rows["fc-host-2"].capacity == {"committed_ratio": 1.0}
    assert rows["fc-host-1"].updated_at > 0
    # A host that does not answer is reported, not guessed about.
    fleet._backends["fc-host-2"].__class__ = type("Silent", (_Recorder,), {"__getattr__": lambda self, name: (lambda *a, **k: None) if name == "reconcile_seat_registry" else _Recorder.__getattr__(self, name)})
    report = fleet.reconcile_seat_registry(act=False)
    assert report["unanswered"] == ["fc-host-2"] and report["host_count"] == 1


def test_the_fleet_report_sums_each_hosts_removed_roster_rows(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """Hosts report ``rows_removed``; the fleet report carries the same key, merged over every host."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)

    class _Removing(_Recorder):
        def reconcile_seat_registry(self, *, act: bool = True) -> Dict[str, Any]:
            fleet_mod.get_seat_registry().record_observation(self.host.host_id, {"running_seat_ids": []})
            return {"host_id": self.host.host_id, "running_on_host": 0, "rows_removed": [f"core_{self.host.host_id}"]}

    monkeypatch.setattr(fleet, "backend_for", lambda host: fleet._backends.setdefault(host.host_id, _Removing(host)))
    fleet._backends.clear()
    report = fleet.reconcile_seat_registry(act=True)
    assert sorted(report["rows_removed"]) == ["core_fc-host-1", "core_fc-host-2"]
    assert "roster_rows_removed" not in report


def test_the_reconcile_retires_a_hibernated_record_whose_version_left_every_shelf_and_the_bucket(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry,
) -> None:
    """The bucket is listed once a pass, for the inventory and for the records; no listing, no judgement."""
    from motet.core.distributed.seats import snapshot_record as sr

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)

    class _Shelf(_Recorder):
        def reconcile_seat_registry(self, *, act: bool = True) -> Dict[str, Any]:
            fleet_mod.get_seat_registry().record_observation(self.host.host_id, {"snapshot_ids": ["blank-1"], "running_seat_ids": []})
            return {"host_id": self.host.host_id, "running_on_host": 0, "warm_snapshots": []}

    monkeypatch.setattr(fleet, "backend_for", lambda host: fleet._backends.setdefault(host.host_id, _Shelf(host)))
    registry.record_start("mcp_1", role="mcp_server", tenant_id="acme", host_id="fc-host-1", service_id="playwright",
                          instance_key="playwright:conversation:c1")
    registry.record_release("mcp_1", "hibernated", snapshot_id="mcp-server-playwright-i-aaaa-1726400300")
    registry.mark_snapshots_pushed("fc-host-1", ["mcp-server-playwright-i-aaaa-1726400300"])
    monkeypatch.setattr(registry, "RECONCILE_GRACE_SECONDS", 0.0)
    listings: List[Any] = [None, {}]
    monkeypatch.setattr(sr, "bucket_manifests", lambda: listings.pop(0))

    # The bucket could not be listed: the record stays.
    assert "hibernated_without_copy" not in fleet.reconcile_seat_registry(act=True)
    assert registry.get("mcp_1") is not None
    # Listed, and neither a shelf nor the bucket has the version: the record goes.
    assert fleet.reconcile_seat_registry(act=True)["hibernated_without_copy"] == ["mcp_1"]
    assert registry.get("mcp_1") is None and listings == []


def test_a_hosts_reconcile_removes_only_its_own_seats_roster_rows(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """On a fleet, judging every roster row against one host's running set retired the other host's seats (dev-ec2)."""
    from motet.core.distributed.seats.registry_hooks import SeatRegistryHooks

    class _Info:
        def __init__(self, worker_id: str) -> None:
            self.worker_id, self.lifecycle_backend = worker_id, "firecracker"

    rows = {"core_on_1": _Info("core_on_1"), "core_on_2": _Info("core_on_2"), "core_unrecorded": _Info("core_unrecorded"), "core_gone": _Info("core_gone")}
    removed: List[str] = []

    class _Readiness:
        def all_workers_by_scope(self):
            return {"acme": dict(rows)}

        def remove_worker_in_scope(self, worker_id: str, scope: str) -> None:
            removed.append(worker_id); rows.pop(worker_id, None)

    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: _Readiness())
    monkeypatch.setattr("motet.core.distributed.seats.tenant._running_seat_ids", lambda: None)
    registry.record_start("core_on_1", role="worker", tenant_id="acme", host_id="fc-host-1")
    registry.record_start("core_on_2", role="worker", tenant_id="acme", host_id="fc-host-2")
    registry.record_start("core_gone", role="worker", tenant_id="acme", host_id="fc-host-1")
    registry.RECONCILE_GRACE_SECONDS = -1.0  # every record is past the grace
    registry.record_observation("fc-host-2", {"running_seat_ids": ["core_on_2", "core_unrecorded"]})
    hooks = SeatRegistryHooks(); hooks.registry_host_id = "fc-host-1"
    # Host 1 runs core_on_1 only: core_gone (its own, absent) goes; core_on_2 (host 2's) and
    # core_unrecorded (no record, but a fresh observation lists it) stay.
    assert hooks._remove_ghost_rows(registry, {"core_on_1"}, host_id="fc-host-1") == ["core_gone"]
    assert sorted(rows) == ["core_on_1", "core_on_2", "core_unrecorded"]


def test_a_ghost_row_is_removed_from_the_tenant_scope_it_is_listed_in(monkeypatch: pytest.MonkeyPatch,
                                                                     registry: SeatRegistry) -> None:
    """A seat whose record is gone has no tenant to find its row by: the sweep removes it where it was listed."""
    from motet.core.distributed.seats.registry_hooks import SeatRegistryHooks

    class _Info:
        def __init__(self, worker_id: str) -> None:
            self.worker_id, self.lifecycle_backend, self.assigned_tenant_id = worker_id, "docker", "acme"

    scopes = {"": {"core_live": _Info("core_live")}, "acme": {"core_live": _Info("core_live"), "core_gone": _Info("core_gone")}}
    removed: List[tuple] = []

    class _Readiness:
        def all_workers_by_scope(self):
            return {scope: dict(rows) for scope, rows in scopes.items()}

        def remove_worker_in_scope(self, worker_id: str, scope: str) -> None:
            removed.append((worker_id, scope)); scopes[scope].pop(worker_id, None)

        def remove_worker(self, worker_id: str) -> None:  # the removal by id alone, which looks in the wrong scope
            raise AssertionError("a ghost row is removed in the scope it was listed in")

    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: _Readiness())
    registry.RECONCILE_GRACE_SECONDS = -1.0
    monkeypatch.setattr(registry, "observed_running_ids", lambda: {"core_live"})  # a fresh observation lists only it
    hooks = SeatRegistryHooks(); hooks.registry_host_id = "docker-local"
    assert hooks._remove_ghost_rows(registry, {"core_live"}, host_id="docker-local") == ["core_gone"]
    assert removed == [("core_gone", "acme")] and "core_gone" not in scopes["acme"]


def test_the_running_union_is_unknown_when_any_host_cannot_answer(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    assert sorted(fleet.running_seat_ids()) == ["fc-host-1-seat", "fc-host-2-seat"]
    monkeypatch.setattr(hosts["fc-host-2"], "running_seat_ids", lambda: None, raising=False)
    assert fleet.running_seat_ids() is None  # never "nothing runs"


def test_a_version_in_the_bucket_lets_a_wake_fall_back_to_another_host_with_the_hint(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400,fc-host-3=http://c:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    registry.record_start("core_w2", role="worker", tenant_id="acme", host_id="fc-host-2")
    registry.record_release("core_w2", "hibernated", snapshot_id="tenant-acme-2")
    # Not in the bucket: the snapshot's host is the only candidate, even when it does not answer.
    hosts["fc-host-2"].unreachable = True
    assert fleet.start_seat(SeatStart(role="worker", seat_id="core_w2", tenant_id="acme"))["note"] == "host_unreachable"
    assert [c[0] for c in hosts["fc-host-1"].calls if c[0].startswith("start_")] == []
    # In the bucket (the host's shelf said so at a reconcile): every other active host follows, by load, with the hint.
    assert registry.mark_snapshots_pushed("fc-host-2", ["tenant-acme-2"]) == ["core_w2"]
    hosts["fc-host-1"].admission = {"committed_ratio": 0.6, "seats": 3, "gate": {"busy": 0, "waiting": 0}}
    hosts["fc-host-3"].admission = {"committed_ratio": 0.2, "seats": 1, "gate": {"busy": 0, "waiting": 0}}
    result = fleet.start_seat(SeatStart(role="worker", seat_id="core_w2", tenant_id="acme"))
    assert result["success"] is True and result["host"] == "fc-host-3"
    assert hosts["fc-host-3"].calls[-1] == ("start_tenant_seat", ("core_w2", "acme"), {"concurrency": 0, "cpu_weight": 0, "snapshot_hint": "tenant-acme-2"})
    assert not [c for c in hosts["fc-host-1"].calls if c[0].startswith("start_")]  # host 3 answered first
    # A draining home host is skipped once the bucket has the version: its seats drain to the others as they wake.
    hosts["fc-host-2"].unreachable = False
    fleet._unreachable.clear()  # the minute a silent host is tried last has passed
    registry.set_host_state("fc-host-2", HOST_STATE_DRAINING)
    fleet.start_seat(SeatStart(role="worker", seat_id="core_w2", tenant_id="acme"))
    assert hosts["fc-host-2"].calls[-1][0] != "start_tenant_seat" or hosts["fc-host-3"].calls[-1][0] == "start_tenant_seat"
    assert hosts["fc-host-3"].calls[-1][2]["snapshot_hint"] == "tenant-acme-2"
    # The tenant's next seat (a new id) follows the same record and hint.
    registry.set_host_state("fc-host-2", "active")
    fleet.start_seat(SeatStart(role="worker", seat_id="core_w9", tenant_id="acme"))
    assert hosts["fc-host-2"].calls[-1] == ("start_tenant_seat", ("core_w9", "acme"), {"concurrency": 0, "cpu_weight": 0, "snapshot_hint": "tenant-acme-2"})
    # Two hibernated records of one alias: the newest version is the hint, whichever record was touched last.
    registry.record_start("core_w3", role="worker", tenant_id="acme", host_id="fc-host-2")
    registry.record_release("core_w3", "hibernated", snapshot_id="tenant-acme-1726400400")
    registry.record_start("core_w4", role="worker", tenant_id="acme", host_id="fc-host-2")
    registry.record_release("core_w4", "hibernated", snapshot_id="tenant-acme-1726400300")  # older version, newer record
    fleet.start_seat(SeatStart(role="worker", seat_id="core_w10", tenant_id="acme"))
    assert hosts["fc-host-2"].calls[-1][2]["snapshot_hint"] == "tenant-acme-1726400400"


def test_a_wake_on_its_versions_host_reads_no_shelf_and_ranks_the_others_only_when_it_passes(
        monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """dev-ovh 2026-10-15: every wake of a 30-tenant burst ranked both hosts (a shelf read each) for fallbacks it never used."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400,fc-host-3=http://c:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    registry.record_start("core_w2", role="worker", tenant_id="acme", host_id="fc-host-2")
    registry.record_release("core_w2", "hibernated", snapshot_id="tenant-acme-2")
    registry.mark_snapshots_pushed("fc-host-2", ["tenant-acme-2"])
    shelf_reads = lambda: sum(1 for h in hosts.values() for c in h.calls if c[0] == "shelf_status")

    before = shelf_reads()
    assert fleet.start_seat(SeatStart(role="worker", seat_id="core_w2", tenant_id="acme"))["host"] == "fc-host-2"
    assert shelf_reads() == before  # the version's host took it: nothing ranked

    hosts["fc-host-2"].full = True
    hosts["fc-host-1"].admission = {"committed_ratio": 0.6, "seats": 3, "gate": {"busy": 0, "waiting": 0}}
    hosts["fc-host-3"].admission = {"committed_ratio": 0.2, "seats": 1, "gate": {"busy": 0, "waiting": 0}}
    result = fleet.start_seat(SeatStart(role="worker", seat_id="core_w2", tenant_id="acme"))
    assert result["host"] == "fc-host-3"  # passed on, then the others by load, with the hint
    assert hosts["fc-host-3"].calls[-1][2]["snapshot_hint"] == "tenant-acme-2"
    assert shelf_reads() > before
    assert fleet._candidates("core_w2", role="worker", tenant_id="acme").then is not None


def test_move_tenant_has_each_host_push_then_rehomes_the_records(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="fc-host-1")
    registry.record_release("core_w1", "hibernated", snapshot_id="tenant-acme-1726400300")
    registry.record_start("media_acme", role="media", tenant_id="acme", host_id="fc-host-1")
    registry.record_release("media_acme", "hibernated", snapshot_id="media-media_acme-1726400301")
    registry.record_start("workspace_1", role="workspace", tenant_id="acme", host_id="fc-host-1", owner="core_w1", fields={"volume_id": "ws-acme-1"})
    registry.record_release("workspace_1", "hibernated", snapshot_id="workspace-1726400000")  # a released workspace names the golden
    registry.record_start("core_w2", role="worker", tenant_id="acme", host_id="fc-host-2")
    registry.record_release("core_w2", "hibernated", snapshot_id="tenant-acme-1726400200")
    registry.record_start("mcp_1", role="mcp_server", tenant_id="acme", host_id="fc-host-1", owner="media_acme")
    with pytest.raises(fleet_mod.NoSeatHostError):
        fleet.move_tenant("acme", "fc-host-9")
    # A seat still running keeps the whole tenant put (G555): nothing is pushed or re-homed.
    refused = fleet.move_tenant("acme", "fc-host-2", wait_seconds=5.0)
    assert refused["note"] == "not_moved" and refused["moved"] == [] and refused["running"] == ["mcp_1"]
    assert list(refused["errors"]) == ["mcp_1"] and "a move takes a released tenant" in refused["errors"]["mcp_1"]
    assert not [c for c in hosts["fc-host-1"].calls if c[0] == "push_snapshot"] and registry.get("core_w1").host_id == "fc-host-1"
    registry.record_discard("mcp_1")  # an MCP server seat's release discards it
    report = fleet.move_tenant("acme", "fc-host-2", wait_seconds=5.0)
    assert report["target"] == "fc-host-2" and report["running"] == [] and report["stayed"] == ["core_w2"] and report["errors"] == {}
    assert sorted(report["moved"]) == ["core_w1", "media_acme", "workspace_1"]
    pushes = [c for c in hosts["fc-host-1"].calls if c[0] == "push_snapshot"]
    assert sorted((c[1][0], c[2].get("volume_id", ""), c[2]["wait_seconds"]) for c in pushes) == [
        ("", "ws-acme-1", 5.0),  # the golden is on every host; the volume moves
        ("media-media_acme-1726400301", "", 5.0),
        ("tenant-acme-1726400300", "", 5.0),
    ]
    moved = registry.get("core_w1")
    assert (moved.host_id, moved.snapshot_host, moved.snapshot_id, moved.snapshot_pushed) == ("fc-host-2", "fc-host-2", "tenant-acme-1726400300", True)
    # Moving back: versions the bucket has are re-homed without asking any host (the old host may lack them now).
    hosts["fc-host-2"].calls.clear()
    back = fleet.move_tenant("acme", "fc-host-1", wait_seconds=5.0)
    assert sorted(back["moved"]) == ["core_w1", "core_w2", "media_acme", "workspace_1"] and back["errors"] == {}
    pushed_back = [c for c in hosts["fc-host-2"].calls if c[0] == "push_snapshot"]
    # Each push names the record whose shelf key it is sealed under; they run at once, in no set order.
    pushed_back.sort(key=lambda c: c[2]["record"].seat_id)
    assert [c[2]["record"].seat_id for c in pushed_back] == ["core_w2", "workspace_1"]
    assert [(c[0], c[1], {k: v for k, v in c[2].items() if k != "record"}) for c in pushed_back] == [
        ("push_snapshot", ("tenant-acme-1726400200",), {"volume_id": "", "wait_seconds": 5.0}),  # never pushed: it stayed last time
        ("push_snapshot", ("",), {"volume_id": "ws-acme-1", "wait_seconds": 5.0}),  # a released workspace's volume, wherever the bucket has it
    ]
    assert registry.get("core_w1").host_id == "fc-host-1"
    for seat_id in ("core_w1", "workspace_1", "media_acme", "core_w2"):
        registry.rehome(seat_id, "fc-host-2")  # back where the first move put them, for the checks below
    assert registry.get("workspace_1").host_id == "fc-host-2" and registry.get("workspace_1").snapshot_pushed is False
    assert [r.seat_id for r in registry.list(host_id="fc-host-1", state="hibernated")] == []
    # The next wake goes to the target with the hint; the target pulls the version.
    fleet.start_seat(SeatStart(role="worker", seat_id="core_w1", tenant_id="acme"))
    assert hosts["fc-host-2"].calls[-1] == ("start_tenant_seat", ("core_w1", "acme"), {"concurrency": 0, "cpu_weight": 0, "snapshot_hint": "tenant-acme-1726400300"})
    # A push that does not finish in time leaves the record where it is, and says so.
    registry.record_start("core_w3", role="worker", tenant_id="globex", host_id="fc-host-1")
    registry.record_release("core_w3", "hibernated", snapshot_id="tenant-globex-1726400400")
    hosts["fc-host-1"].push_fails = True
    slow = fleet.move_tenant("globex", wait_seconds=1.0)  # no host named: the least loaded active host
    assert slow["target"] in ("fc-host-1", "fc-host-2") and (
        slow["stayed"] == ["core_w3"] or ("still_pushing" in slow["errors"]["core_w3"] and slow["note"] == "not_moved"))


def test_a_move_whose_push_is_not_in_the_bucket_in_time_moves_no_seat(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """G552: the drill's move left each worker on the new host and its Valkey on the old one, its upload still queued."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="fc-host-1")
    registry.record_release("core_w1", "hibernated", snapshot_id="tenant-acme-1726400300")
    registry.record_start("workspace_1", role="workspace", tenant_id="acme", host_id="fc-host-1", owner="core_w1",
                          fields={"volume_id": "ws-acme-1"})
    registry.record_release("workspace_1", "hibernated", snapshot_id="workspace-1726400000")
    hosts["fc-host-1"].slow_pushes = {"ws-acme-1"}  # the volume's upload is still queued on the host
    report = fleet.move_tenant("acme", "fc-host-2", wait_seconds=1.0)
    assert report["note"] == "not_moved" and report["moved"] == []
    assert sorted(report["not_moved"]) == ["core_w1", "workspace_1"]
    assert list(report["errors"]) == ["workspace_1"] and "not in the bucket yet" in report["errors"]["workspace_1"]
    assert registry.get("core_w1").host_id == "fc-host-1" and registry.get("workspace_1").host_id == "fc-host-1"
    # Both were asked at once, each with the move's wait.
    asked = sorted((c[1][0], c[2]["volume_id"], c[2]["wait_seconds"]) for c in hosts["fc-host-1"].calls if c[0] == "push_snapshot")
    assert asked == [("", "ws-acme-1", 1.0), ("tenant-acme-1726400300", "", 1.0)]
    # Run again once the upload landed, the move takes both.
    hosts["fc-host-1"].slow_pushes = set()
    again = fleet.move_tenant("acme", "fc-host-2", wait_seconds=1.0)
    assert sorted(again["moved"]) == ["core_w1", "workspace_1"] and again["errors"] == {} and "note" not in again
    assert registry.get("core_w1").host_id == "fc-host-2" and registry.get("workspace_1").host_id == "fc-host-2"


def test_a_move_with_a_seat_on_an_unregistered_host_moves_none(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="fc-host-1")
    registry.record_release("core_w1", "hibernated", snapshot_id="tenant-acme-1726400300")
    registry.record_start("core_w2", role="worker", tenant_id="acme", host_id="fc-host-7")
    registry.record_release("core_w2", "hibernated", snapshot_id="tenant-acme-1726400200")
    report = fleet.move_tenant("acme", "fc-host-2", wait_seconds=1.0)
    assert report["note"] == "not_moved" and report["moved"] == [] and list(report["errors"]) == ["core_w2"]
    assert report["not_moved"] == ["core_w1"]  # the one that could have moved; nothing is pushed for it either
    assert not [c for c in hosts["fc-host-1"].calls if c[0] == "push_snapshot"]
    assert registry.get("core_w1").host_id == "fc-host-1"


def test_a_host_that_did_not_answer_is_tried_last_and_not_read_for_load_for_a_minute(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    for seat_id, sid in (("core_w1", "tenant-acme-1726400300"), ("media_m1", "media-media_m1-1726400301")):
        role = "worker" if seat_id == "core_w1" else "media"
        registry.record_start(seat_id, role=role, tenant_id="acme", host_id="fc-host-2")
        registry.record_release(seat_id, "hibernated", snapshot_id=sid)
    registry.mark_snapshots_pushed("fc-host-2", ["tenant-acme-1726400300", "media-media_m1-1726400301"])
    hosts["fc-host-2"].unreachable = True
    assert fleet.start_seat(SeatStart(role="worker", seat_id="core_w1", tenant_id="acme"))["host"] == "fc-host-1"
    tried = lambda h: [c[0] for c in hosts[h].calls if c[0].startswith("start_")]
    assert tried("fc-host-2") == ["start_tenant_seat"]
    # The next start of the same wake goes to the answering host first; the dead one is not asked again.
    assert fleet.start_seat(SeatStart(role="media", seat_id="media_m1", tenant_id="acme"))["host"] == "fc-host-1"
    assert tried("fc-host-2") == ["start_tenant_seat"]
    shelf_reads = sum(1 for c in hosts["fc-host-2"].calls if c[0] == "shelf_status")
    fleet.start_seat(SeatStart(role="worker", seat_id="core_blank", blank=True, tenant_id="globex"))
    assert sum(1 for c in hosts["fc-host-2"].calls if c[0] == "shelf_status") == shelf_reads  # no load read either
    # After the minute it is asked again, and an answer clears the mark.
    monkeypatch.setattr(fleet_mod.time, "monotonic", lambda: 10**9)
    hosts["fc-host-2"].unreachable = False
    assert fleet.start_seat(SeatStart(role="worker", seat_id="core_w1", tenant_id="acme"))["host"] == "fc-host-2" and not fleet._unreachable


def test_a_workspace_spills_to_another_host_only_when_both_route_links_and_its_owner_gets_the_host_address(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="fc-host-1")
    start = lambda seat: fleet.start_seat(SeatStart(role="workspace", seat_id=seat, tenant_id="acme", options={"image_stack": "py", "volume_id": f"v-{seat}", "workspace_key": f"k-{seat}", "owner_seat_id": "core_w1"}))
    # Same host as the owning worker: the slot address, and routable is not handed on.
    same = start("workspace_1")
    assert same["host"] == "fc-host-1" and same["link"] == {"host": "10.77.4.2", "port": 7788, "secret": "s3cret", "http_port": 3301}
    # The owner's host is full and links are host-local: no spill, the refusal is the answer.
    hosts["fc-host-1"].full = True
    assert start("workspace_2")["note"] == "no_capacity" and not [c for c in hosts["fc-host-2"].calls if c[0].startswith("start_")]
    # Both hosts route links: the seat spills to host 2 and the owner is handed host 2's address.
    for host_id in ("fc-host-1", "fc-host-2"):
        registry.record_observation(host_id, {"running_seat_ids": [], "links": {"routable": True}})
    registry.reserve("workspace_3", role="workspace", tenant_id="acme", host_id="fc-host-2", owner="core_w1")  # the per-host backend records the start
    spilled = start("workspace_3")
    assert spilled["host"] == "fc-host-2"
    assert spilled["link"] == {"host": "172.31.83.56", "port": 21008, "http_port": 21009, "secret": "s3cret"}
    record = registry.get("workspace_3")
    assert record.link == {"host": "172.31.83.56", "port": 21008, "http_port": 21009}  # never the secret
    # Only one side routes: the spill is refused again.
    registry.record_observation("fc-host-2", {"running_seat_ids": [], "links": {"routable": False}})
    assert start("workspace_4")["note"] == "no_capacity"


def _workspace_start(key: str) -> SeatStart:
    return SeatStart(role="workspace", seat_id=f"workspace_{key}", tenant_id="acme",
                     options={"image_stack": "py", "volume_id": f"ws-acme-{key}", "workspace_key": key, "owner_seat_id": "core_w1"})


@pytest.mark.parametrize("asleep_on", ["fc-host-1", "fc-host-2"])
@pytest.mark.parametrize("in_bucket", [False, True])
def test_a_workspace_is_offered_its_own_saved_memory_and_never_another_workspaces(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry, asleep_on: str, in_bucket: bool,
) -> None:
    """One workspace sleeps with its memory kept. Another starts on its owner's host with no version to look for;
    the sleeping one wakes from its own."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="fc-host-1")
    for host_id in hosts:
        registry.record_observation(host_id, {"running_seat_ids": [], "links": {"routable": True}})
    version = "workspace-ws-acme-asleep-1726400000"
    registry.record_start("workspace_asleep", role="workspace", tenant_id="acme", host_id=asleep_on, owner="core_w1",
                          instance_key="asleep", fields={"volume_id": "ws-acme-asleep"})
    registry.record_release("workspace_asleep", "hibernated", snapshot_id=version)
    if in_bucket:
        registry.mark_snapshots_pushed(asleep_on, [version])

    assert fleet.start_seat(_workspace_start("new"))["host"] == "fc-host-1"  # its owner's host, not the sleeper's
    name, args, options = hosts["fc-host-1"].calls[-1]
    assert (name, args) == ("start_workspace_seat", ("workspace_new",)) and "snapshot_hint" not in options

    assert fleet.start_seat(_workspace_start("asleep"))["host"] == asleep_on
    name, args, options = hosts[asleep_on].calls[-1]
    assert (name, args) == ("start_workspace_seat", ("workspace_asleep",)) and options["snapshot_hint"] == version


def test_an_mcp_server_seat_spills_by_load_and_its_link_is_handed_on_as_answered(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """It serves its own stream link through Valkey: no owner's host holds it, whether or not links route between hosts."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="fc-host-1")
    monkeypatch.setattr(fleet, "_owner_host", lambda *a, **k: pytest.fail("an MCP server seat has no owner to look up"))
    hosts["fc-host-1"].full = True
    answer = fleet.start_seat(SeatStart(role="mcp_server", seat_id="mcp_1", tenant_id="acme",
                                        options={"service_id": "weather", "instance_key": "k-1"}))
    assert answer["success"] and answer["host"] == "fc-host-2"
    assert answer["link"]["secret"] == "s3cret" and answer["link"]["host"] == "10.77.4.2"  # not rewritten for an owner


def test_a_host_silent_past_the_threshold_is_lost_its_tenants_wake_elsewhere_and_it_is_fenced_when_it_returns(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    removed_rows: List[str] = []
    rows = {"core_w2": object(), "core_other": object()}
    monkeypatch.setattr(
        "motet.core.distributed.worker_readiness.get_readiness_service",
        lambda: type("R", (), {"get_all_workers": lambda self: dict(rows), "remove_worker": lambda self, w: removed_rows.append(w)})(),
    )
    # acme runs on host 2: a worker and a media seat; the media seat's record owns an MCP server seat on host 1.
    registry.record_start("core_w2", role="worker", tenant_id="acme", host_id="fc-host-2")
    registry.record_start("media_acme", role="media", tenant_id="acme", host_id="fc-host-2")
    registry.record_start("mcp_1", role="mcp_server", tenant_id="acme", host_id="fc-host-1", owner="media_acme")
    # An earlier worker's version is in the bucket; another tenant's is only on host 2's disk.
    registry.record_start("core_w0", role="worker", tenant_id="acme", host_id="fc-host-2")
    registry.record_release("core_w0", "hibernated", snapshot_id="tenant-acme-1726400300")
    registry.mark_snapshots_pushed("fc-host-2", ["tenant-acme-1726400300"])
    registry.record_start("core_g0", role="worker", tenant_id="globex", host_id="fc-host-2")
    registry.record_release("core_g0", "hibernated", snapshot_id="tenant-globex-1726400300")
    hosts["fc-host-2"].silent = True
    # First silent pass: the clock starts, nothing is retired.
    fleet.reconcile_seat_registry(act=True)
    assert registry.get_host("fc-host-2").silent_since > 0 and registry.get("core_w2").state == "running"
    # Past the threshold, but host 1 is draining (no active host answered): still left alone.
    from dataclasses import replace as _replace
    registry.upsert_host(_replace(registry.get_host("fc-host-2"), silent_since=registry.get_host("fc-host-2").silent_since - 1000))
    registry.set_host_state("fc-host-1", HOST_STATE_DRAINING)
    assert "lost" not in (fleet.reconcile_seat_registry(act=True) or {})
    assert registry.get_host("fc-host-2").state == "active"
    # With an active host answering, host 2 is lost.
    registry.set_host_state("fc-host-1", "active")
    report = fleet.reconcile_seat_registry(act=True)
    lost = report["lost"]["fc-host-2"]
    assert lost["retired"] == ["core_w2", "media_acme"] and lost["rows_removed"] == ["core_w2"] and removed_rows == ["core_w2"]
    assert lost["owned_elsewhere"] == ["mcp_1"] and lost["owned_stopped"] == ["mcp_1"]
    assert ("stop_worker", ("mcp_1",), {}) in hosts["fc-host-1"].calls
    host2 = registry.get_host("fc-host-2")
    assert (host2.state, host2.fence) == ("lost", True)
    assert registry.get("core_w2") is None and registry.get("core_w0").state == "hibernated"
    # A seat the lost host still runs (a partition) is not running as far as routing and wakes can tell.
    hosts["fc-host-2"].running = ["core_w2"]
    assert "core_w2" not in (fleet.running_seat_ids() or [])
    registry.record_observation("fc-host-2", {"running_seat_ids": ["core_w2"]})
    registry.record_observation("fc-host-1", {"running_seat_ids": ["fc-host-1-seat"]})
    assert registry.observed_running_ids() == {"fc-host-1-seat"}
    # The tenant's next wake: the pushed version restores on host 1 with the hint; nothing goes to host 2.
    assert fleet.tenant_snapshot_id("acme") == "tenant-acme-1726400300"
    fleet.start_seat(SeatStart(role="worker", seat_id="core_w0", tenant_id="acme"))
    assert hosts["fc-host-1"].calls[-1] == ("start_tenant_seat", ("core_w0", "acme"), {"concurrency": 0, "cpu_weight": 0, "snapshot_hint": "tenant-acme-1726400300"})
    # A tenant whose version never left host 2 wakes from a blank: no snapshot to restore, and never on the lost host.
    assert fleet.tenant_snapshot_id("globex") is None
    fleet.start_seat(SeatStart(role="worker", seat_id="core_gnew", blank=True, tenant_id="globex"))
    assert not [c for c in hosts["fc-host-2"].calls if c[0].startswith("start_")]
    # Host 2 comes back still running what it ran: the fence stops those, then it takes seats again.
    # (The media seat's id now names its replacement on host 1; the fence's stop goes to host 2.)
    registry.record_start("media_acme", role="media", tenant_id="acme", host_id="fc-host-1")
    hosts["fc-host-2"].silent = False
    hosts["fc-host-2"].running = ["core_w2", "media_acme"]
    report = fleet.reconcile_seat_registry(act=True)
    assert report["hosts"]["fc-host-2"]["fenced"] == {"stopped": ["core_w2", "media_acme"], "failed": [], "kept": [], "forked": [],
                                                      "lifted": True}
    host2 = registry.get_host("fc-host-2")
    assert (host2.state, host2.fence, host2.silent_since) == ("active", False, 0.0)


def test_the_docker_host_is_removed_once_no_seat_record_names_it(
        monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry, memory_records: Dict[str, Any]) -> None:
    """A stack installed with Docker seats and switched to Firecracker kept `docker-local` as a lost host for good
    (dev-ovh, 2026-12-16). Its running seats go when it is lost; a released one keeps it, its data is there."""
    from dataclasses import replace as _replace

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service",
                        lambda: type("R", (), {"get_all_workers": lambda self: {}})())
    record = memory_records["seat_hosts"]
    fleet = _fleet(registry, monkeypatch)
    registry.upsert_host(SeatHost(host_id="docker-local", agent_url=DOCKER_HOST_URL))
    registry.record_start("core_d1", role="worker", tenant_id="acme", host_id="docker-local")
    registry.record_start("valkey_d1", role="valkey", tenant_id="acme", host_id="docker-local")
    registry.record_release("valkey_d1", "stopped")
    hosts = fleet.backends()
    hosts["docker-local"].silent = hosts["fc-host-2"].silent = True

    # A running seat: kept, and its silence clock starts.
    fleet.reconcile_seat_registry(act=True)
    docker = registry.get_host("docker-local")
    assert docker.state == "active" and docker.silent_since > 0

    # Lost: the running seat is retired, the stopped Valkey keeps the host listed.
    for host_id in ("docker-local", "fc-host-2"):
        host = registry.get_host(host_id)
        registry.upsert_host(_replace(host, silent_since=host.silent_since - 1000))
    fleet.reconcile_seat_registry(act=True)
    assert registry.get("core_d1") is None and registry.get_host("docker-local").state == "lost"

    # Nothing names it: a report-only pass leaves it, the next one removes it, here and in the durable record.
    registry.record_discard("valkey_d1")
    fleet.reconcile_seat_registry(act=False)
    assert registry.get_host("docker-local") is not None
    fleet.reconcile_seat_registry(act=True)
    assert [h.host_id for h in registry.list_hosts()] == ["fc-host-1", "fc-host-2"]
    assert record.get("docker-local") is None and "docker-local" not in fleet.backends()
    # A lost Firecracker host with no seats is a real host that may come back: it stays.
    assert registry.get_host("fc-host-2").state == "lost" and record.get("fc-host-2") is not None


def test_idle_hosts_spread_tenant_versions_by_vcpu_not_by_name(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """Idle, every load ties but versions held: a tenant wakes where its version is, so versions spread per vCPU.

    dev-ec2, 2026-10-05: a setup that woke and released 30 tenants one by one
    put 36 of 56 versions on the 4-vCPU host, whose id sorts first; the next
    burst woke them there and the host ran out of room.
    """
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "dev-seat-2=http://a:9400,fc-host-1=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    idle = {"committed_ratio": 0.0, "seats": 0, "gate": {"busy": 0, "waiting": 0}}
    hosts["dev-seat-2"].admission = {**idle, "host_cpus": 4, "tenant_versions": 3}
    hosts["fc-host-1"].admission = {**idle, "host_cpus": 8, "tenant_versions": 10}
    fleet.start_seat(SeatStart(role="worker", seat_id="core_idle_1", blank=True, tenant_id="t1"))
    assert hosts["dev-seat-2"].calls[-1][0] == "start_worker"  # 0.75 versions per vCPU against 1.25
    hosts["dev-seat-2"].admission["tenant_versions"] = 6  # 1.5 per vCPU: the larger host now
    fleet.start_seat(SeatStart(role="worker", seat_id="core_idle_2", blank=True, tenant_id="t2"))
    assert hosts["fc-host-1"].calls[-1][0] == "start_worker"
    # The larger host runs a tenant's long-lived seats; the smaller one holds more versions per core.
    # Running seats alone would send every new version to the idle small host (dev-ec2: all 10 did).
    hosts["dev-seat-2"].admission = {**idle, "host_cpus": 4, "tenant_versions": 21}
    hosts["fc-host-1"].admission = {**idle, "seats": 8, "host_cpus": 8, "tenant_versions": 21}
    fleet.start_seat(SeatStart(role="worker", seat_id="core_idle_3", blank=True, tenant_id="t3"))
    assert hosts["fc-host-1"].calls[-1][0] == "start_worker"  # (8 + 21) / 8 = 3.6 against (0 + 21) / 4 = 5.25


def test_a_blank_placed_by_load_ignores_the_host_of_the_tenants_version(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "dev-seat-2=http://a:9400,fc-host-1=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    registry.record_start("core_w_old", role="worker", tenant_id="acme", host_id="dev-seat-2", snapshot_id="tenant-acme-1790000001")
    registry.record_release("core_w_old", "hibernated", snapshot_id="tenant-acme-1790000001")
    hosts["dev-seat-2"].admission = {"committed_ratio": 2.4, "seats": 19, "host_cpus": 4, "gate": {"busy": 0, "waiting": 0}}
    hosts["fc-host-1"].admission = {"committed_ratio": 0.5, "seats": 6, "host_cpus": 8, "gate": {"busy": 0, "waiting": 0}}
    fleet.start_seat(SeatStart(role="worker", seat_id="core_blank_x", blank=True, tenant_id="acme"))
    assert hosts["dev-seat-2"].calls[-1][0] == "start_worker"  # a blank for acme goes beside its version
    fleet.start_seat(SeatStart(role="worker", seat_id="core_blank_y", blank=True, tenant_id="acme", by_load=True))
    last = hosts["fc-host-1"].calls[-1]
    assert last[0] == "start_worker" and last[2].get("tenant_id") == "acme"  # by load, still woken for acme


def test_a_host_with_fewer_seats_per_vcpu_is_preferred_over_a_lower_committed_ratio(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """Wakes are CPU-bound: a 4-vCPU host with as much memory as an 8-vCPU one takes half its share."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    hosts["fc-host-1"].admission = {"committed_ratio": 0.5, "seats": 6, "host_cpus": 8, "gate": {"busy": 0, "waiting": 0}}
    hosts["fc-host-2"].admission = {"committed_ratio": 0.4, "seats": 4, "host_cpus": 4, "gate": {"busy": 0, "waiting": 0}}
    fleet.start_seat(SeatStart(role="worker", seat_id="core_blank_cpu", blank=True, tenant_id="umbrella"))
    assert hosts["fc-host-1"].calls[-1][0] == "start_worker"  # 0.75 per vCPU against 1.0
    assert "start_worker" not in [c[0] for c in hosts["fc-host-2"].calls]
    hosts["fc-host-1"].admission["seats"] = 9  # 1.125 per vCPU: now the smaller host has room per core
    fleet.start_seat(SeatStart(role="worker", seat_id="core_blank_cpu2", blank=True, tenant_id="umbrella"))
    assert hosts["fc-host-2"].calls[-1][0] == "start_worker"


def test_a_burst_spreads_by_vcpu_before_any_host_lists_its_seats(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """Every seat of a burst is placed before the first reaches a host: the fleet counts the starts it sent."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    hosts["fc-host-1"].admission = {"committed_ratio": 0.0, "seats": 0, "host_cpus": 8, "gate": {"busy": 0, "waiting": 0}}
    hosts["fc-host-2"].admission = {"committed_ratio": 0.0, "seats": 0, "host_cpus": 4, "gate": {"busy": 0, "waiting": 0}}
    placed = [fleet._candidates(f"core_burst_{i}", role="worker", tenant_id=f"t{i}").first[0][0].registry_host_id for i in range(12)]
    assert (placed.count("fc-host-1"), placed.count("fc-host-2")) == (8, 4)
    # A start that answered is the host's to count: its reservation goes.
    fleet.start_seat(SeatStart(role="worker", seat_id="core_burst_0", blank=True, tenant_id="t0"))
    assert "core_burst_0" not in fleet._sent.on("fc-host-1") | fleet._sent.on("fc-host-2")
    # A seat the shelf lists is not counted twice.
    hosts["fc-host-2"].admission["seats"] = 1
    monkeypatch.setattr(hosts["fc-host-2"], "shelf_status", lambda: {"admission": hosts["fc-host-2"].admission, "seats": [{"seat_id": "core_burst_3"}]}, raising=False)
    assert fleet._load(fleet.hosts()[1])[3] == 4  # the seat count, with the one the shelf lists counted once


def test_two_platform_members_placing_one_burst_see_each_others_starts(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """The sent-start count lives in Valkey: what one member sent counts in the other's ranking."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    member_a, member_b = _fleet(registry, monkeypatch), _fleet(registry, monkeypatch)
    for fleet in (member_a, member_b):
        hosts = fleet.backends()
        hosts["fc-host-1"].admission = {"committed_ratio": 0.0, "seats": 0, "host_cpus": 8, "gate": {"busy": 0, "waiting": 0}}
        hosts["fc-host-2"].admission = {"committed_ratio": 0.0, "seats": 0, "host_cpus": 4, "gate": {"busy": 0, "waiting": 0}}
    placed = []
    for i in range(12):
        member = member_a if i % 2 == 0 else member_b  # the burst's ensures alternate between the members
        placed.append(member._candidates(f"core_pair_{i}", role="worker", tenant_id=f"t{i}").first[0][0].registry_host_id)
    assert (placed.count("fc-host-1"), placed.count("fc-host-2")) == (8, 4)
    # A start answered on one member leaves the shared count.
    member_b.start_seat(SeatStart(role="worker", seat_id="core_pair_1", blank=True, tenant_id="t1"))
    assert "core_pair_1" not in member_a._sent.on("fc-host-1") | member_a._sent.on("fc-host-2")


def test_a_placement_holds_no_thread_lock_across_valkey(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry, valkey: MemoryRedis) -> None:
    """Command bodies share the loop's thread through the portal: a Valkey call can run another placement on the same thread.

    dev-ec2, 2026-10-04: an in-process lock held across the placement lock's
    Valkey calls froze the platform's event loop for good.
    """
    import threading

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    for host in fleet.backends().values():
        host.admission = {"committed_ratio": 0.0, "seats": 0, "host_cpus": 4, "gate": {"busy": 0, "waiting": 0}}
    nested: list = []
    real_zadd = valkey.zadd

    def _zadd(key, mapping, **kw):
        if not nested:
            nested.append("in")  # the portal runs another command's placement here, on this thread
            nested.append(fleet._candidates("core_nested", role="worker", tenant_id="t2").first[0][0].registry_host_id)
        return real_zadd(key, mapping, **kw)

    monkeypatch.setattr(valkey, "zadd", _zadd)
    done = threading.Event()

    def _place() -> None:
        fleet.start_seat(SeatStart(role="worker", seat_id="core_outer", blank=True, tenant_id="t1"))
        done.set()

    worker = threading.Thread(target=_place, daemon=True)
    worker.start()
    assert done.wait(5), "a placement blocked inside another on the same thread"
    assert len(nested) == 2


def test_an_ensure_of_a_running_seat_goes_to_the_host_it_runs_on_whatever_the_load(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    registry.record_start("media_acme", role="media", tenant_id="acme", host_id="fc-host-2")
    hosts["fc-host-1"].admission = {"committed_ratio": 0.1, "seats": 0, "gate": {"busy": 0, "waiting": 0}}
    hosts["fc-host-2"].admission = {"committed_ratio": 2.0, "seats": 9, "gate": {"busy": 2, "waiting": 3}}
    fleet.start_seat(SeatStart(role="media", seat_id="media_acme", tenant_id="acme"))
    assert hosts["fc-host-2"].calls[-1][0] == "start_media_seat"
    assert not [c for c in hosts["fc-host-1"].calls if c[0].startswith("start_")]  # never a second one elsewhere


def test_a_timed_out_start_is_never_passed_to_another_host(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    registry.record_start("core_w0", role="worker", tenant_id="acme", host_id="fc-host-1")
    registry.record_release("core_w0", "hibernated", snapshot_id="tenant-acme-1726400300")
    registry.mark_snapshots_pushed("fc-host-1", ["tenant-acme-1726400300"])  # host 2 would be a fallback
    hosts["fc-host-1"].slow = True
    assert fleet.start_seat(SeatStart(role="worker", seat_id="core_w0", tenant_id="acme"))["note"] == "timed_out"
    assert not [c for c in hosts["fc-host-2"].calls if c[0].startswith("start_")]


def test_a_seat_that_woke_during_a_move_is_reported_not_moved(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="fc-host-1")
    registry.record_release("core_w1", "hibernated", snapshot_id="tenant-acme-1726400300")
    real_rehome = registry.rehome

    def _woke_first(seat_id, host_id, **kw):
        registry.record_start(seat_id, role="worker", tenant_id="acme", host_id="fc-host-1")  # a wake landed mid-push
        return real_rehome(seat_id, host_id, **kw)

    monkeypatch.setattr(registry, "rehome", _woke_first)
    report = fleet.move_tenant("acme", "fc-host-2", wait_seconds=1.0)
    assert report["moved"] == [] and "no longer hibernated" in report["errors"]["core_w1"]
    assert registry.get("core_w1").host_id == "fc-host-1"


@pytest.mark.parametrize("role, moves", [("worker", True), ("valkey", False)])
def test_a_record_retired_while_a_moves_pushes_ran_holds_back_only_a_valkeys_move(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry, role: str, moves: bool) -> None:
    """The reconcile retires a worker's record once a later version replaced the one it names; the rest still moves."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    for seat_id, seat_role, sid in (("gone", role, f"{'valkey-gone' if role == 'valkey' else 'tenant-acme'}-1726400200"),
                                    ("core_w2", "worker", "tenant-acme-1726400300")):
        registry.record_start(seat_id, role=seat_role, tenant_id="acme", host_id="fc-host-1")
        registry.record_release(seat_id, "hibernated", snapshot_id=sid)
    real_push = fleet._push

    def _retired_meanwhile(push, record, **kw):
        registry.record_discard("gone")
        return real_push(push, record, **kw)

    monkeypatch.setattr(fleet, "_push", _retired_meanwhile)
    monkeypatch.setattr(fleet, "_hand_off_valkey", lambda *a, **kw: {"success": True, "gateway": {}})
    report = fleet.move_tenant("acme", "fc-host-2", wait_seconds=1.0)
    assert report["moved"] == (["core_w2"] if moves else []) and bool(report["errors"]) is not moves
    assert registry.get("core_w2").host_id == ("fc-host-2" if moves else "fc-host-1")


def test_a_seat_that_woke_late_in_a_move_puts_the_ones_already_rehomed_back(monkeypatch: pytest.MonkeyPatch,
                                                                           registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    for seat_id, sid in (("core_w1", "tenant-acme-1726400300"), ("core_w2", "tenant-acme-1726400200")):
        registry.record_start(seat_id, role="worker", tenant_id="acme", host_id="fc-host-1")
        registry.record_release(seat_id, "hibernated", snapshot_id=sid)
    real_rehome = registry.rehome
    rehomed: List[str] = []

    def _second_woke(seat_id, host_id, **kw):
        if rehomed and host_id == "fc-host-2":
            registry.record_start(seat_id, role="worker", tenant_id="acme", host_id="fc-host-1")
        rehomed.append(seat_id)
        return real_rehome(seat_id, host_id, **kw)

    monkeypatch.setattr(registry, "rehome", _second_woke)
    report = fleet.move_tenant("acme", "fc-host-2", wait_seconds=1.0)
    assert report["note"] == "not_moved" and report["moved"] == [] and len(report["errors"]) == 1
    first = rehomed[0]
    back = registry.get(first)
    assert (back.host_id, back.snapshot_host, back.snapshot_pushed) == ("fc-host-1", "fc-host-1", True)
    assert rehomed == [first, rehomed[1], first]  # moved, the wake refused the second, the first put back



def test_observing_records_every_answering_hosts_seats_and_skips_lost_hosts(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """Routing skips a dead seat within one observe interval; a lost host is not asked."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400,fc-host-3=http://c:9400")
    fleet = _fleet(registry, monkeypatch)
    registry.ensure_configured_hosts()
    registry.lose_host("fc-host-3")
    fleet.backend_for(registry.get_host("fc-host-2")).silent = True
    assert fleet.observe_seat_hosts() == {"fc-host-1": True, "fc-host-2": False}
    assert registry.host_observation("fc-host-1")["running_seat_ids"] == ["fc-host-1-seat"]
    assert registry.host_observation("fc-host-2") is None and registry.host_observation("fc-host-3") is None
    assert registry.observed_running_ids() == {"fc-host-1-seat"}


def test_bundle_disks_are_exported_on_the_platforms_own_host(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """The build registry is the main instance's localhost:5050; a seat host cannot pull from it (dev, 2026-09-28)."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_BASE_URL", "http://main:9400")
    registry.ensure_configured_hosts()
    registry.upsert_host(SeatHost(host_id="dev-seat-2", agent_url="http://seat:9400"))
    fleet = _fleet(registry, monkeypatch)
    assert fleet._default().registry_host_id == "dev-seat-2"  # sorts first: not where disks are built
    fleet.build_bundle_disk("reg/img@sha256:" + "a" * 64, packages_only=True)
    main = fleet._backends["fc-host-1"]
    assert main.calls == [("build_bundle_disk", ("reg/img@sha256:" + "a" * 64,), {"size_class": "", "packages_only": True})]


def test_a_bundle_seat_is_retired_on_the_host_its_record_names(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """An undeploy on a fleet left the seat running: the fleet had no retire (dev, 2026-09-29)."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    registry.record_start("bundle_sales", role="bundle", tenant_id="acme", host_id="fc-host-2", instance_key="bundle_sales")
    assert fleet.discard_seat("bundle_sales")["host"] == "fc-host-2"
    assert hosts["fc-host-2"].calls == [("discard_seat", ("bundle_sales", ""), {"keep_volume_history": False})]
    assert not hosts["fc-host-1"].calls


def test_a_workspace_is_discarded_on_the_host_its_record_names(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    registry.record_start("workspace_k1", role="workspace", tenant_id="acme", host_id="fc-host-2", fields={"volume_id": "ws-acme-k1"})
    assert fleet.discard_seat("workspace_k1", "ws-acme-k1")["host"] == "fc-host-2"
    assert hosts["fc-host-2"].calls == [("discard_seat", ("workspace_k1", "ws-acme-k1"), {"keep_volume_history": False})]
    assert not hosts["fc-host-1"].calls


def test_a_device_broker_seat_wakes_where_its_own_version_is_and_hibernates_on_its_host(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry
) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    registry.record_start("broker_acme", role="device_broker", tenant_id="acme", host_id="fc-host-2",
                          instance_key="broker_acme")
    fleet.hibernate_seat("broker_acme", "acme")
    assert hosts["fc-host-2"].calls[-1][0] == "hibernate_device_broker_seat" and not hosts["fc-host-1"].calls
    registry.record_release("broker_acme", "hibernated", snapshot_id="device_broker-broker_acme-1")
    hosts["fc-host-1"].admission = {"committed_ratio": 0.0, "seats": 0, "gate": {"busy": 0, "waiting": 0}}
    fleet.start_seat(SeatStart(role="device_broker", seat_id="broker_acme", tenant_id="acme"))
    assert hosts["fc-host-2"].calls[-1] == ("start_device_broker_seat", ("broker_acme", "acme"),
                                            {"snapshot_hint": "device_broker-broker_acme-1"})


def test_the_fleet_keeps_the_whole_backend_contract() -> None:
    """A fleet is a backend: every method the contract declares, and a host's capabilities plus placement and many hosts."""
    from motet.core.distributed.seats.backends import check_backend
    from motet.core.distributed.seats.backends_firecracker import FirecrackerSeatBackend

    fleet = fleet_mod.FirecrackerSeatFleet()
    assert check_backend(fleet) is fleet
    assert fleet.capabilities == FirecrackerSeatBackend.capabilities | {Capability.PLACE_BY_LOAD, Capability.MULTI_HOST}

def test_a_role_is_placed_only_on_a_host_that_offers_what_it_needs(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """A mixed fleet: a host says what it offers, a role what it needs, and placement matches them."""
    import dataclasses

    from motet.core.distributed.seats import roles as roles_mod

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,gpu-host=http://g:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    registry.refresh_host("gpu-host", offers=["gpu"], substrate="firecracker")
    hosts["gpu-host"].admission = {"committed_ratio": 2.0, "seats": 9, "gate": {"busy": 2, "waiting": 2}}  # the busier host
    monkeypatch.setitem(roles_mod.SEAT_ROLES, "media", dataclasses.replace(roles_mod.MEDIA, needs=frozenset({"gpu"})))

    fleet.start_seat(SeatStart(role="media", seat_id="media_1", tenant_id="acme"))
    assert hosts["gpu-host"].calls[-1][0] == "start_media_seat"
    assert not [c for c in hosts["fc-host-1"].calls if c[0].startswith("start_")]  # never a GPU role on a plain host
    fleet.start_seat(SeatStart(role="worker", seat_id="core_blank", blank=True, tenant_id="acme"))
    assert hosts["fc-host-1"].calls[-1][0] == "start_worker"  # a role with no needs goes by load, as before

    registry.refresh_host("gpu-host", offers=[])
    with pytest.raises(fleet_mod.NoSeatHostError, match="what a media seat needs \\(gpu\\)"):
        fleet.start_seat(SeatStart(role="media", seat_id="media_2", tenant_id="acme"))


def test_a_hosts_backend_is_built_by_its_substrate(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    from motet.core.distributed.seats.backends_firecracker import FirecrackerSeatBackend

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400")
    fleet = fleet_mod.FirecrackerSeatFleet(timeout_seconds=30, token="t")
    (host,) = fleet.hosts()
    assert host.substrate == "firecracker" and isinstance(fleet.backend_for(host), FirecrackerSeatBackend)
    assert fleet.backend_for(host) is fleet.backend_for(host)  # built once per host and url
    registry.refresh_host("fc-host-1", substrate="qemu")
    with pytest.raises(fleet_mod.NoSeatHostError, match="runs its seats on 'qemu', which this platform has no backend for"):
        fleet.backends()
    built: List[str] = []
    monkeypatch.setitem(fleet_mod.HOST_BACKENDS, "qemu", lambda h, **kw: built.append(h.host_id) or _Recorder(h))
    assert "fc-host-1" in fleet.backends() and built == ["fc-host-1"]


def test_a_tenant_with_its_own_valkey_starts_every_seat_on_that_valkeys_host(monkeypatch: pytest.MonkeyPatch,
                                                                             registry: SeatRegistry) -> None:
    """Its seats reach its Valkey only through their host's gateway: a blank by load included, never elsewhere."""
    from motet.core.distributed import tenant_valkeys

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "dev-seat-2=http://a:9400,fc-host-1=http://b:9400")
    entry = tenant_valkeys.TenantValkey(tenant_id="acme", seat_id="valkey_1", size_class="xsmall",
                                        password_sealed="sealed:pw", host_id="dev-seat-2", local_host="10.77.1.2",
                                        local_port=6379)
    monkeypatch.setattr(tenant_valkeys, "read_entry", lambda tid: entry if tid == "acme" else None)
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    hosts["dev-seat-2"].admission = {"committed_ratio": 2.4, "seats": 19, "host_cpus": 4, "gate": {"busy": 0, "waiting": 0}}
    hosts["fc-host-1"].admission = {"committed_ratio": 0.5, "seats": 6, "host_cpus": 8, "gate": {"busy": 0, "waiting": 0}}
    fleet.start_seat(SeatStart(role="worker", seat_id="core_blank_y", blank=True, tenant_id="acme", by_load=True))
    assert hosts["dev-seat-2"].calls[-1][0] == "start_worker"
    assert not [c for c in hosts["fc-host-1"].calls if c[0].startswith("start_")]
    fleet.start_seat(SeatStart(role="media", seat_id="media_1", tenant_id="acme"))
    assert hosts["dev-seat-2"].calls[-1][0] == "start_media_seat"
    # A tenant the map does not name is placed by load as before.
    fleet.start_seat(SeatStart(role="worker", seat_id="core_blank_z", blank=True, tenant_id="globex", by_load=True))
    assert hosts["fc-host-1"].calls[-1][0] == "start_worker"
    # A seat that already runs elsewhere keeps its host.
    registry.record_start("core_run", role="worker", tenant_id="acme", host_id="fc-host-1")
    assert fleet._candidates("core_run", role="worker", tenant_id="acme").first[0][0].registry_host_id == "fc-host-1"


# --- placement reads fail closed: a registry read placement needs that fails sends no start ---


def _failing(name: str) -> Any:
    def _raise(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError(f"valkey down ({name})")
    return _raise


def _starts(hosts: Dict[str, Any]) -> List[tuple]:
    return [c for h in hosts.values() for c in h.calls if c[0].startswith("start_")]


def test_a_seat_record_that_cannot_be_read_sends_no_start_and_reserves_nothing(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry, valkey: MemoryRedis,
) -> None:
    """A running seat read as "no record" would be placed by load: a second copy of the seat on another host."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    registry.record_start("media_acme", role="media", tenant_id="acme", host_id="fc-host-2")
    monkeypatch.setattr(registry, "get", _failing("get"))
    with pytest.raises(fleet_mod.SeatPlacementUnavailable, match="the seat's record.*retry the wake"):
        fleet.start_seat(SeatStart(role="media", seat_id="media_acme", tenant_id="acme"))
    assert _starts(hosts) == []
    assert all(not valkey.zrangebyscore(f"motet:seats:inflight:{h}", 0, "+inf") for h in hosts)
    assert fleet._sent._local == {}


def test_a_hibernated_list_or_observation_that_cannot_be_read_wakes_nothing_blank(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry,
) -> None:
    """The tenant's version is not "absent" because the lookup failed: a blank start would replace its warm state."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    registry.record_start("core_w0", role="worker", tenant_id="acme", host_id="fc-host-2")
    registry.record_release("core_w0", "hibernated", snapshot_id="tenant-acme-1726400300")
    real_list = registry.list
    monkeypatch.setattr(registry, "list", _failing("list"))
    with pytest.raises(fleet_mod.SeatPlacementUnavailable, match="hibernated records"):
        fleet.start_seat(SeatStart(role="worker", seat_id="core_new", tenant_id="acme"))
    monkeypatch.setattr(registry, "list", real_list)
    monkeypatch.setattr(registry, "host_observation", _failing("host_observation"))
    with pytest.raises(fleet_mod.SeatPlacementUnavailable, match="observation"):
        fleet.start_seat(SeatStart(role="worker", seat_id="core_new", tenant_id="acme"))
    assert _starts(hosts) == []


def test_an_owner_that_cannot_be_read_sends_no_workspace_start(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """A workspace placed by load, away from its owner, is a seat nobody can talk to."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="fc-host-2")
    real_get = registry.get
    monkeypatch.setattr(registry, "get", lambda seat_id: _failing("get")() if seat_id == "core_w1" else real_get(seat_id))
    with pytest.raises(fleet_mod.SeatPlacementUnavailable, match="owner"):
        fleet.start_seat(SeatStart(role="workspace", seat_id="workspace_x", tenant_id="acme",
                                   options={"image_stack": "py", "volume_id": "v", "workspace_key": "k", "owner_seat_id": "core_w1"}))
    assert _starts(hosts) == []


def test_a_lost_hosts_pushed_version_that_cannot_be_read_is_an_error_not_no_snapshot(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry,
) -> None:
    from dataclasses import replace as _replace

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    fleet.backends()
    registry.record_start("core_w0", role="worker", tenant_id="acme", host_id="fc-host-2")
    registry.record_release("core_w0", "hibernated", snapshot_id="tenant-acme-1726400300")
    registry.mark_snapshots_pushed("fc-host-2", ["tenant-acme-1726400300"])
    registry.upsert_host(_replace(registry.get_host("fc-host-2"), state="lost"))
    assert fleet.tenant_snapshot_id("acme") == "tenant-acme-1726400300"
    monkeypatch.setattr(registry, "list", _failing("list"))
    with pytest.raises(fleet_mod.SeatPlacementUnavailable, match="hibernated records"):
        fleet.tenant_snapshot_id("acme")


def test_a_start_reads_the_seat_record_and_the_owner_once(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """The happy path: one record read for both placement decisions, one owner read for a workspace's placement and link."""
    from motet.core.distributed import tenant_valkeys

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "dev-seat-2=http://a:9400,fc-host-1=http://b:9400")
    entry = tenant_valkeys.TenantValkey(tenant_id="acme", seat_id="valkey_1", size_class="xsmall",
                                        password_sealed="sealed:pw", host_id="dev-seat-2", local_host="10.77.1.2",
                                        local_port=6379)
    monkeypatch.setattr(tenant_valkeys, "read_entry", lambda tid: entry if tid == "acme" else None)
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    gets: List[str] = []
    lists: List[Dict[str, Any]] = []
    real_get, real_list = registry.get, registry.list
    monkeypatch.setattr(registry, "get", lambda seat_id: gets.append(seat_id) or real_get(seat_id))
    monkeypatch.setattr(registry, "list", lambda **kw: lists.append(kw) or real_list(**kw))
    # A tenant seat pinned to its Valkey's host: its record is read once.
    assert fleet.start_seat(SeatStart(role="worker", seat_id="core_y", tenant_id="acme"))["host"] == "dev-seat-2"
    assert gets.count("core_y") == 1
    # A seat that runs keeps its host on that one read.
    registry.record_start("core_run", role="worker", tenant_id="acme", host_id="fc-host-1")
    gets.clear()
    assert fleet._candidates("core_run", role="worker", tenant_id="acme").first[0][0].registry_host_id == "fc-host-1"
    assert gets == ["core_run"]
    # A workspace: its owner's record is read once, and the link uses that answer.
    gets.clear()
    answer = fleet.start_seat(SeatStart(role="workspace", seat_id="workspace_y", tenant_id="acme",
                                        options={"image_stack": "py", "volume_id": "v", "workspace_key": "k", "owner_seat_id": "core_y"}))
    assert answer["host"] == "dev-seat-2"
    assert gets.count("core_y") == 1 and gets.count("workspace_y") == 1
    # An MCP server seat: its own record once, no owner looked up, held to its tenant Valkey's host.
    gets.clear()
    lists.clear()
    answer = fleet.start_seat(SeatStart(role="mcp_server", seat_id="mcp_y", tenant_id="acme",
                                        options={"service_id": "weather", "instance_key": "k-y"}))
    assert answer["host"] == "dev-seat-2" and gets.count("mcp_y") == 1
    assert not [kw for kw in lists if kw.get("role") == "manager"]
    assert [c[0] for c in hosts["fc-host-1"].calls if c[0].startswith("start_")] == []


def test_a_stopped_workspace_moves_with_its_volume_and_wakes_on_its_volumes_host(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """A stopped record has no version: a move pushes its volume and re-homes it; its wake goes to the host that holds it."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    registry.record_start("workspace_1", role="workspace", tenant_id="acme", host_id="fc-host-1", fields={"volume_id": "ws-acme-1"})

    def stopped(record: Any) -> bool:
        record.state, record.snapshot_id, record.lease_hash = "stopped", "", ""
        return True

    registry._update("workspace_1", stopped)
    assert fleet._from_record(registry.get("workspace_1")).empty() is False
    report = fleet.move_tenant("acme", "fc-host-2", wait_seconds=5.0)
    assert report["moved"] == ["workspace_1"] and report["errors"] == {} and report["running"] == []
    pushes = [c for c in hosts["fc-host-1"].calls if c[0] == "push_snapshot"]
    assert [(c[1][0], c[2].get("volume_id", "")) for c in pushes] == [("", "ws-acme-1")]
    moved = registry.get("workspace_1")
    assert (moved.host_id, moved.state, moved.snapshot_id) == ("fc-host-2", "stopped", "")


def _released_valkey_tenant(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """acme's worker and Valkey released on fc-host-1, the Valkey reached at fc-host-1's gateway; the URLs this process forgets."""
    from motet.core.distributed import tenant_valkeys

    monkeypatch.setattr(tenant_valkeys, "read_password", lambda tid, vault=None: "pw-" + tid)
    forgotten: List[str] = []
    monkeypatch.setattr(tenant_valkeys, "forget_tenant_valkey_url", forgotten.append)
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="fc-host-1")
    registry.record_release("core_w1", "hibernated", snapshot_id="tenant-acme-1726400300")
    registry.record_start("valkey_acme", role="valkey", tenant_id="acme", host_id="fc-host-1",
                          fields={"volume_id": "valkey_acme", "service_host": "10.77.3.2", "service_port": "6379",
                                  "gateway_host": "10.99.0.1", "gateway_port": "6390", "gateway_db": "0"})
    registry.record_release("valkey_acme", "hibernated", snapshot_id="valkey-valkey_acme-1726400500")
    return forgotten


def test_a_moved_valkey_is_reached_at_its_new_hosts_gateway_and_its_old_host_lets_it_go(
        monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """G556: after a move the first wake waited 30 s on the old host's gateway, which still held the Valkey as asleep."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    forgotten = _released_valkey_tenant(registry, monkeypatch)
    report = fleet.move_tenant("acme", "fc-host-2", wait_seconds=1.0)
    assert sorted(report["moved"]) == ["core_w1", "valkey_acme"] and report["errors"] == {}
    handoffs = {h: [c[2] for c in hosts[h].calls if c[0] == "hand_off_tenant_valkey"] for h in hosts}
    assert handoffs == {"fc-host-2": [{"asleep": True, "password": "pw-acme"}],  # held and woken there from now
                        "fc-host-1": [{"asleep": False, "password": ""}]}  # refused there at once
    fields = registry.get("valkey_acme").fields
    assert (fields["gateway_host"], fields["gateway_port"], fields["service_host"]) == ("10.99.0.2", "6390", "10.77.3.2")
    assert forgotten == ["acme"]


def test_a_moves_target_fetches_the_valkeys_files_after_the_pushes_and_before_the_hand_off(
        monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """G606: a login held at the target's gateway waited for the download, and failed when that took over 30 s."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    _released_valkey_tenant(registry, monkeypatch)
    pushed_when_asked: List[int] = []
    target = hosts["fc-host-2"]

    def pull_ahead(snapshot_id: str, **kwargs: Any) -> Dict[str, Any]:
        target.calls.append(("pull_ahead", (snapshot_id,), kwargs))
        pushed_when_asked.append(len([c for c in hosts["fc-host-1"].calls if c[0] == "push_snapshot"]))
        return {"success": True, "version": "here", "volume": "present"}

    monkeypatch.setattr(target, "pull_ahead", pull_ahead, raising=False)
    report = fleet.move_tenant("acme", "fc-host-2", wait_seconds=1.0)
    assert pushed_when_asked == [2]  # the worker's and the Valkey's
    assert [c[0] for c in target.calls if c[0] in ("pull_ahead", "hand_off_tenant_valkey")] == ["pull_ahead", "hand_off_tenant_valkey"]
    [asked] = [c for c in target.calls if c[0] == "pull_ahead"]  # the Valkey's only: no login waits for a worker's files
    assert asked[1] == ("valkey-valkey_acme-1726400500",) and asked[2]["volume_id"] == "valkey_acme"
    assert report["valkey_pull"]["success"] and sorted(report["moved"]) == ["core_w1", "valkey_acme"]
    # Back, with a host that cannot fetch: the move goes on, and says so.
    monkeypatch.setattr(hosts["fc-host-1"], "pull_ahead", lambda *a, **k: {"success": False, "note": "timed_out", "error": "slow"},
                        raising=False)
    back = fleet.move_tenant("acme", "fc-host-1", wait_seconds=1.0)
    assert sorted(back["moved"]) == ["core_w1", "valkey_acme"] and back["errors"] == {}
    assert back["valkey_pull"]["note"] == "timed_out" and not back["valkey_pull"]["success"]


def test_a_move_whose_target_takes_no_valkey_hand_off_moves_no_seat(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    _released_valkey_tenant(registry, monkeypatch)
    hosts["fc-host-2"].refuses_handoff = True
    report = fleet.move_tenant("acme", "fc-host-2", wait_seconds=1.0)
    assert report["note"] == "not_moved" and "took no hand-off" in report["errors"]["valkey_acme"]
    assert registry.get("core_w1").host_id == "fc-host-1" and registry.get("valkey_acme").fields["gateway_host"] == "10.99.0.1"
    assert not [c for c in hosts["fc-host-1"].calls if c[0] == "hand_off_tenant_valkey"]
    # One that took it, then a seat that woke meanwhile: the records go back and so does the hand-off.
    hosts["fc-host-2"].refuses_handoff = False
    real_rehome = registry.rehome
    monkeypatch.setattr(registry, "rehome", lambda seat_id, *a, **kw: None if seat_id == "valkey_acme" else real_rehome(seat_id, *a, **kw))
    again = fleet.move_tenant("acme", "fc-host-2", wait_seconds=1.0)
    assert again["note"] == "not_moved" and registry.get("core_w1").host_id == "fc-host-1"
    # The refused hand-off, then the one taken and taken back.
    assert [c[2]["asleep"] for c in hosts["fc-host-2"].calls if c[0] == "hand_off_tenant_valkey"] == [True, True, False]


def _valkey_start() -> SeatStart:
    return SeatStart(role="valkey", seat_id="valkey_acme", tenant_id="acme",
                     options={"volume_id": "valkey_acme", "valkey_password": "pw-acme"})


def test_a_valkey_woken_on_another_host_is_let_go_by_the_host_it_slept_on(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    forgotten = _released_valkey_tenant(registry, monkeypatch)
    monkeypatch.setattr(fleet, "_candidates", lambda seat_id, **kw: fleet_mod.Placement([(hosts["fc-host-2"], "")]))
    assert fleet.start_seat(_valkey_start())["host"] == "fc-host-2"
    assert [c[2] for c in hosts["fc-host-1"].calls if c[0] == "hand_off_tenant_valkey"] == [{"asleep": False, "password": ""}]
    assert forgotten == ["acme"]
    # Woken where it slept: no host is told anything.
    hosts["fc-host-1"].calls.clear()
    monkeypatch.setattr(fleet, "_candidates", lambda seat_id, **kw: fleet_mod.Placement([(hosts["fc-host-1"], "")]))
    fleet.start_seat(_valkey_start())
    assert not [c for c in hosts["fc-host-1"].calls if c[0] == "hand_off_tenant_valkey"]


# --- seats no record names (strays) ---


def _observing(fleet: fleet_mod.FirecrackerSeatFleet, host_id: str, running: List[str]) -> None:
    """Have ``host_id``'s reconcile report ``running`` as what it observed this pass (as the real hook does)."""
    backend = fleet.backends()[host_id]
    backend.reconcile_seat_registry = lambda act=True: {
        "host_id": host_id, "running_on_host": len(running), "running_seat_ids": list(running),
        "missing_on_host": [], "orphans_terminated": [],
    }


def _age_sightings(valkey: MemoryRedis, host_id: str, seconds: float) -> None:
    key = fleet_mod.STRAYS_KEY.format(host=host_id)
    for seat_id, first in valkey.hgetall(key).items():
        valkey.hset(key, seat_id, str(float(first) - seconds))


def _strays(fleet: fleet_mod.FirecrackerSeatFleet, host_id: str = "fc-host-1") -> Dict[str, Any]:
    return (fleet.reconcile_seat_registry(act=True) or {})["hosts"][host_id].get("strays") or {}


def _stray_stops(host: Any) -> List[str]:
    return [c[1][0] for c in host.calls if c[0] == "stop_stray"]


def _known(registry: SeatRegistry, count: int, host_id: str = "fc-host-1") -> List[str]:
    ids = [f"core_known{i}" for i in range(count)]
    for seat_id in ids:
        registry.record_start(seat_id, role="worker", tenant_id="acme", host_id=host_id)
    return ids


def test_a_seat_no_record_names_is_stopped_by_its_host_alone_a_grace_after_it_was_first_seen(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry, valkey: MemoryRedis,
) -> None:
    """Seats a host runs that no record names: a new worker would start beside the old one. The reconcile stops
    them through the host alone; a workspace and a tenant Valkey with no record are stopped with their volume held
    and uploaded (``kept``). A start in flight is not a stray."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400")
    fleet = _fleet(registry, monkeypatch)
    host = fleet.backends()["fc-host-1"]
    known = _known(registry, 6)
    fleet._sent.add("core_starting", "fc-host-1")
    _observing(fleet, "fc-host-1", known + ["core_old", "mcp_old", "workspace_old", "valkey_old", "core_starting"])

    first = _strays(fleet)
    assert first == {"seen": ["core_old", "mcp_old", "valkey_old", "workspace_old"], "unknown_role": [],
                     "stopped": [], "kept": [], "forked": [], "taken_back": [], "failed": []}
    assert _stray_stops(host) == []

    _age_sightings(valkey, "fc-host-1", fleet_mod.SeatRegistry.RECONCILE_GRACE_SECONDS + 1)
    second = _strays(fleet)
    assert second["stopped"] == ["core_old", "mcp_old", "valkey_old", "workspace_old"]
    assert second["kept"] == ["valkey_old", "workspace_old"] and second["forked"] == []
    assert _stray_stops(host) == ["core_old", "mcp_old", "valkey_old", "workspace_old"]
    held = {c[1][0]: c[2].get("keep_volume") for c in host.calls if c[0] == "stop_stray"}
    assert held == {"core_old": None, "mcp_old": None, "valkey_old": True, "workspace_old": True}
    assert not [c for c in host.calls if c[0] in ("stop_worker", "remove_worker")]
    assert valkey.hgetall(fleet_mod.STRAYS_KEY.format(host="fc-host-1")) == {}


def test_a_strays_record_under_its_id_is_left_as_it_is(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry, valkey: MemoryRedis,
) -> None:
    """A version rebuilt as hibernated under the stray's id, or a replacement on another host, is not this VM's:
    stopping the VM must not settle a stop on that record (a discard would lose the version's hint)."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    host = fleet.backends()["fc-host-1"]
    known = _known(registry, 6)
    registry.record_start("mcp_x", role="mcp_server", tenant_id="acme", host_id="fc-host-1")
    registry.record_release("mcp_x", "hibernated", snapshot_id="mcp-acme-i-x-1726400300")
    registry.record_start("bundle_y", role="bundle", tenant_id="acme", host_id="fc-host-2")
    _observing(fleet, "fc-host-1", known + ["mcp_x", "bundle_y"])
    _observing(fleet, "fc-host-2", ["bundle_y"])
    assert _strays(fleet)["seen"] == ["bundle_y", "mcp_x"]
    _age_sightings(valkey, "fc-host-1", 10_000)
    assert _strays(fleet)["stopped"] == ["bundle_y", "mcp_x"]
    assert _stray_stops(host) == ["bundle_y", "mcp_x"]
    assert registry.get("mcp_x").state == "hibernated" and registry.get("mcp_x").snapshot_id == "mcp-acme-i-x-1726400300"
    assert registry.get("bundle_y").state == "running" and registry.get("bundle_y").host_id == "fc-host-2"
    assert _stray_stops(fleet.backends()["fc-host-2"]) == []


def test_a_seat_whose_record_names_it_here_is_never_stopped_even_when_the_host_index_lags(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry, valkey: MemoryRedis,
) -> None:
    """The host index is a set beside the records; a discard removes an id from it after the record. A seat whose
    record names it running here is read again before the stop and kept."""
    from motet.core.distributed.seats.registry import _key

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400")
    fleet = _fleet(registry, monkeypatch)
    host = fleet.backends()["fc-host-1"]
    known = _known(registry, 6)
    registry.record_start("mcp_live", role="mcp_server", tenant_id="acme", host_id="fc-host-1")
    registry.store.srem(_key("host", "fc-host-1", "seats"), "mcp_live")
    _observing(fleet, "fc-host-1", known + ["mcp_live"])
    assert _strays(fleet)["seen"] == ["mcp_live"]
    _age_sightings(valkey, "fc-host-1", 10_000)
    assert _strays(fleet)["stopped"] == []
    assert _stray_stops(host) == [] and registry.get("mcp_live").state == "running"


def test_a_stray_that_leaves_before_its_grace_is_forgotten(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry, valkey: MemoryRedis,
) -> None:
    """A seat released between the observation and the registry read looks unknown once; it is gone by the next
    pass, so its sighting is dropped and a later sighting starts the grace again."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400")
    fleet = _fleet(registry, monkeypatch)
    host = fleet.backends()["fc-host-1"]
    known = _known(registry, 4)
    _observing(fleet, "fc-host-1", known + ["core_leaving"])
    assert _strays(fleet)["seen"] == ["core_leaving"]
    _observing(fleet, "fc-host-1", known)
    assert _strays(fleet) == {}
    assert valkey.hgetall(fleet_mod.STRAYS_KEY.format(host="fc-host-1")) == {}
    _observing(fleet, "fc-host-1", known + ["core_leaving"])
    assert _strays(fleet)["stopped"] == []
    assert _stray_stops(host) == []


def test_strays_that_are_most_of_a_host_are_held_for_an_operator_and_stops_are_capped(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry, valkey: MemoryRedis,
) -> None:
    """A lost platform Valkey and a process reading the wrong one look the same from the reconcile: when most of
    a host has no record, nothing is stopped. Otherwise a pass stops a few strays at most."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400")
    fleet = _fleet(registry, monkeypatch)
    host = fleet.backends()["fc-host-1"]
    strays = [f"core_stray{i}" for i in range(6)]
    _observing(fleet, "fc-host-1", strays)
    _strays(fleet)
    _age_sightings(valkey, "fc-host-1", 10_000)
    held = _strays(fleet)
    assert held["held"] is True and held["stopped"] == [] and _stray_stops(host) == []

    known = _known(registry, 14)
    _observing(fleet, "fc-host-1", known + strays)
    capped = _strays(fleet)
    assert capped["stopped"] == strays[:fleet_mod.STRAYS_STOPS_PER_PASS]
    _observing(fleet, "fc-host-1", known + strays[fleet_mod.STRAYS_STOPS_PER_PASS:])
    assert _strays(fleet)["stopped"] == strays[fleet_mod.STRAYS_STOPS_PER_PASS:]


def test_a_failed_stray_stop_is_tried_again_and_a_fenced_host_has_no_stray_pass(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry, valkey: MemoryRedis,
) -> None:
    from dataclasses import replace as _replace

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    host = fleet.backends()["fc-host-1"]
    known = _known(registry, 6)
    _observing(fleet, "fc-host-1", known + ["core_old"])
    _strays(fleet)
    _age_sightings(valkey, "fc-host-1", 10_000)
    host.stop_stray = lambda seat_id: {"success": False, "error": "busy"}
    assert _strays(fleet)["failed"] == ["core_old"]
    del host.stop_stray
    assert _strays(fleet)["stopped"] == ["core_old"]

    registry.upsert_host(_replace(registry.get_host("fc-host-2"), fence=True))
    _observing(fleet, "fc-host-2", ["core_elsewhere"])
    fleet.backends()["fc-host-2"].running = ["core_elsewhere"]
    report = fleet.reconcile_seat_registry(act=True)["hosts"]["fc-host-2"]
    assert "strays" not in report and report["fenced"]["stopped"] == ["core_elsewhere"]


def test_strays_that_cannot_be_read_stop_nothing(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry, valkey: MemoryRedis,
) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400")
    fleet = _fleet(registry, monkeypatch)
    host = fleet.backends()["fc-host-1"]
    known = _known(registry, 6)
    _observing(fleet, "fc-host-1", known + ["core_old"])
    _strays(fleet)
    _age_sightings(valkey, "fc-host-1", 10_000)

    def _down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("valkey down")

    for name in ("hgetall", "zrangebyscore"):
        readable = getattr(valkey, name)
        setattr(valkey, name, _down)
        assert _strays(fleet).get("stopped", []) == []
        setattr(valkey, name, readable)
    listed = registry.list
    monkeypatch.setattr(registry, "list", lambda *a, **k: _down() if k.get("host_id") == "fc-host-1" and not k.get("state") else listed(*a, **k))
    assert _strays(fleet) == {}
    assert _stray_stops(host) == []


def test_a_role_that_keeps_state_is_told_by_its_id_and_an_unknown_role_is_never_stopped(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry, valkey: MemoryRedis,
) -> None:
    assert fleet_mod._keeps_state("workspace_ab12") and fleet_mod._keeps_state("valkey_ab12")
    assert fleet_mod._keeps_state("something_else") and fleet_mod._role_of("something_else") is None
    assert not any(fleet_mod._keeps_state(s) for s in ("core_ab", "mcp_ab", "bundle_ab", "media_ab", "broker_ab"))

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400")
    fleet = _fleet(registry, monkeypatch)
    host = fleet.backends()["fc-host-1"]
    _observing(fleet, "fc-host-1", _known(registry, 4) + ["something_else"])
    _strays(fleet)
    _age_sightings(valkey, "fc-host-1", 10_000)
    report = _strays(fleet)
    assert report["unknown_role"] == ["something_else"] and report["seen"] == [] and _stray_stops(host) == []


def _stray_volume_host(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch, running: List[str]) -> tuple:
    """A fleet whose host 1 is a real host backend with captured agent requests, answering as ``_fenced_host``."""
    from motet.core.distributed.seats.backends_firecracker import FirecrackerSeatBackend

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    fleet.backends()
    backend = FirecrackerSeatBackend(base_url="http://a:9400", timeout_seconds=30, token="t")
    backend.registry_host_id = "fc-host-1"
    fleet._backends["fc-host-1"] = backend
    sent: List[Dict[str, Any]] = []

    def _agent(payload: Dict[str, Any]) -> Dict[str, Any]:
        sent.append(dict(payload))
        if payload["action"] == "describe":
            if payload["seat_id"] not in running:
                return {"success": False, "note": "not_running", "error": "does not run on this host"}
            return {"success": True, "note": "already_running", "snapshot_id": "valkey.small-1797000000", "slot": 4,
                    "service": {"host": "10.77.0.18", "port": 6379, "gateway": {"host": "10.40.0.1", "port": 6390}}}
        if payload.get("keep_volume"):
            return {"success": True, "outcome": "stopped", "volume_id": payload["seat_id"],
                    "volume_push": {"state": "queued", "volume_id": payload["seat_id"], "gen": 13}}
        return {"success": True}

    backend._request = _agent  # type: ignore[method-assign]
    backend.reconcile_seat_registry = lambda act=True: {  # type: ignore[method-assign]
        "host_id": "fc-host-1", "running_on_host": len(running), "running_seat_ids": list(running),
        "missing_on_host": [], "orphans_terminated": [],
    }
    return fleet, sent


def test_a_tenant_valkey_running_under_a_record_released_here_is_taken_back_and_others_are_settled(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry, valkey: MemoryRedis,
) -> None:
    """G543: a start whose answer the platform never recorded (its process killed mid-start) left a tenant Valkey
    running under a hibernated record. It took its tenant's writes on that host alone, and the stray pass left it
    running for days: no idle release, no upload, nothing above info in the log. It is now taken back: recorded
    running from the host's ``describe`` (which never starts a seat), so its idle release hibernates it with
    memory matched to its volume. One with no record is stopped with its volume kept and uploaded; one whose
    record is on another host is a fork, stopped without a hold or an upload."""
    from motet.core.distributed.seats.shelf_keys import volume_seal_state

    known = _known(registry, 6)
    registry.record_start("valkey_wb8", role="valkey", tenant_id="wb-008", host_id="fc-host-1",
                          fields={"volume_id": "valkey_wb8", "size_class": "small", "service_host": "10.77.0.2"})
    registry.record_release("valkey_wb8", "hibernated", snapshot_id="valkey-valkey_wb8-1797523928")
    registry.record_start("valkey_wb5", role="valkey", tenant_id="wb-005", host_id="fc-host-2",
                          fields={"volume_id": "valkey_wb5"})
    fleet, sent = _stray_volume_host(registry, monkeypatch, known + ["valkey_wb8", "valkey_wb5", "valkey_lost"])
    assert _strays(fleet)["seen"] == ["valkey_lost", "valkey_wb5", "valkey_wb8"] and sent == []
    _age_sightings(valkey, "fc-host-1", 10_000)
    report = _strays(fleet)
    assert report["taken_back"] == ["valkey_wb8"]
    assert report["stopped"] == ["valkey_lost", "valkey_wb5"]
    assert report["kept"] == ["valkey_lost"] and report["forked"] == ["valkey_wb5"] and report["failed"] == []
    by_seat = {p["seat_id"]: p for p in sent}
    assert by_seat["valkey_wb8"] == {"seat_id": "valkey_wb8", "action": "describe"}  # never stopped, never started
    assert by_seat["valkey_lost"].get("keep_volume") is True and "keep_volume" not in by_seat["valkey_wb5"]
    back = registry.get("valkey_wb8")
    assert (back.state, back.host_id, back.tenant_id, back.size_class) == ("running", "fc-host-1", "wb-008", "small")
    assert back.fields["volume_id"] == "valkey_wb8" and back.fields["service_host"] == "10.77.0.18"
    assert back.fields["gateway_port"] == "6390"
    assert volume_seal_state(registry, "valkey_lost") == (0, 13) and volume_seal_state(registry, "valkey_wb5") == (0, 0)
    assert (registry.get("valkey_wb5").state, registry.get("valkey_wb5").host_id) == ("running", "fc-host-2")
    # Taken back, it is a known seat: the next pass finds no stray.
    assert _strays(fleet).get("seen", []) == ["valkey_lost", "valkey_wb5"]


def test_a_stray_that_stopped_before_it_was_taken_back_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry, valkey: MemoryRedis,
) -> None:
    known = _known(registry, 6)
    registry.record_start("valkey_wb8", role="valkey", tenant_id="wb-008", host_id="fc-host-1",
                          fields={"volume_id": "valkey_wb8"})
    registry.record_release("valkey_wb8", "hibernated", snapshot_id="valkey-valkey_wb8-1797523928")
    fleet, sent = _stray_volume_host(registry, monkeypatch, known + ["valkey_wb8"])
    _strays(fleet)
    _age_sightings(valkey, "fc-host-1", 10_000)
    fleet._backends["fc-host-1"].reconcile_seat_registry = lambda act=True: {  # type: ignore[method-assign]
        "host_id": "fc-host-1", "running_on_host": 7, "running_seat_ids": known + ["valkey_wb8"],
        "missing_on_host": [], "orphans_terminated": [],
    }
    original = fleet._backends["fc-host-1"]._request
    fleet._backends["fc-host-1"]._request = lambda payload: (  # type: ignore[method-assign]
        sent.append(dict(payload)) or {"success": False, "note": "not_running", "error": "gone"})
    report = _strays(fleet)
    assert report["taken_back"] == [] and report["failed"] == [] and report["stopped"] == []
    assert registry.get("valkey_wb8").state == "hibernated"
    fleet._backends["fc-host-1"]._request = original  # type: ignore[method-assign]



def test_a_hosts_stray_stop_asks_the_host_only_and_writes_no_record(registry: SeatRegistry) -> None:
    """``stop_seat`` would settle on the record under the id (a discard of a rebuilt hibernated record); the stray
    stop sends the host's stop and nothing else."""
    from motet.core.distributed.seats.backends_firecracker import FirecrackerSeatBackend

    registry.record_start("mcp_x", role="mcp_server", tenant_id="acme", host_id="fc-host-1")
    registry.record_release("mcp_x", "hibernated", snapshot_id="mcp-acme-i-x-1726400300")
    backend = FirecrackerSeatBackend(base_url="http://a:9400", timeout_seconds=30, token="t")
    backend.registry_host_id = "fc-host-1"
    sent: List[Dict[str, Any]] = []
    backend._request = lambda payload: sent.append(payload) or {"success": True, "outcome": "discarded"}  # type: ignore[method-assign]
    assert backend.stop_stray("mcp_x")["success"] is True
    assert sent == [{"seat_id": "mcp_x", "action": "stop", "timeout_seconds": 30}]
    assert registry.get("mcp_x").state == "hibernated"
    # The settled stop is what the stray stop avoids: it discards the rebuilt record.
    backend.stop_seat("mcp_x")
    assert registry.get("mcp_x") is None


def _fenced_host(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch, running: List[str]) -> tuple:
    """A fleet whose host 2 is lost and fenced, with a real host backend there whose agent requests are captured.

    The captured agent answers a stop as the host does: with ``keep_volume`` it holds the seat's volume and queues
    its push (``outcome: stopped``); without it the seat is terminated and its volume is the gc's.
    """
    from dataclasses import replace as _replace

    from motet.core.distributed.seats.backends_firecracker import FirecrackerSeatBackend

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    fleet.backends()
    backend = FirecrackerSeatBackend(base_url="http://b:9400", timeout_seconds=30, token="t")
    backend.registry_host_id = "fc-host-2"
    fleet._backends["fc-host-2"] = backend
    sent: List[Dict[str, Any]] = []
    volumes = {"workspace_ws1": "ws-1", "valkey_acme": "valkey_acme"}

    def _agent(payload: Dict[str, Any]) -> Dict[str, Any]:
        sent.append(dict(payload))
        volume = volumes.get(payload["seat_id"], "")
        if payload.get("keep_volume") and volume:
            return {"success": True, "outcome": "stopped", "volume_id": volume,
                    "volume_push": {"state": "queued", "volume_id": volume, "gen": 4}}
        return {"success": True}

    backend._request = _agent  # type: ignore[method-assign]
    backend.running_seat_ids = lambda: set(running)  # type: ignore[method-assign]
    registry.upsert_host(_replace(registry.get_host("fc-host-2"), state="lost", fence=True))
    return fleet, backend, sent


def test_a_fenced_hosts_workspace_and_tenant_valkey_with_no_record_keep_their_volumes_for_the_next_wake(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry,
) -> None:
    """The loss discarded their records; nothing woke them since, so the fenced host's copy is the newest one.

    A stop without ``keep_volume`` would leave the volume unheld and unpushed: the host's volume gc drops it,
    and the run's writes since the last push are gone. The fence keeps it and notes the push, so the next wake
    (here or on another host) opens this copy. A stateless seat is stopped as before.
    """
    from motet.core.distributed.seats.shelf_keys import volume_seal_state

    fleet, backend, sent = _fenced_host(registry, monkeypatch, ["core_w2", "valkey_acme", "workspace_ws1"])
    fenced = fleet._fence("fc-host-2", backend)
    stops = {p["seat_id"]: p for p in sent}
    assert stops["workspace_ws1"].get("keep_volume") is True
    assert stops["valkey_acme"].get("keep_volume") is True
    assert "keep_volume" not in stops["core_w2"]
    assert fenced == {"stopped": ["core_w2", "valkey_acme", "workspace_ws1"], "failed": [],
                      "kept": ["valkey_acme", "workspace_ws1"], "forked": [], "lifted": True}
    assert volume_seal_state(registry, "ws-1") == (0, 4) and volume_seal_state(registry, "valkey_acme") == (0, 4)
    assert registry.get("workspace_ws1") is None and registry.get("valkey_acme") is None  # the fence writes no record
    assert registry.get_host("fc-host-2").fence is False


def test_a_fenced_hosts_workspace_whose_replacement_runs_elsewhere_is_stopped_without_holding_or_pushing_its_copy(
    monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry,
) -> None:
    """A replacement woke on host 1 from the bucket's copy and owns the volume. The fenced copy is a fork: a held
    copy could be opened by a later wake here, and its push could take the generation the replacement's release
    pushes at. It is stopped plainly and reported as ``forked``; the replacement's record is left as it is."""
    from motet.core.distributed.seats.shelf_keys import volume_seal_state

    fields = {"volume_id": "ws-1", "image_stack": "base", "workspace_key": "k", "owner_seat_id": "core_w1"}
    registry.record_start("workspace_ws1", role="workspace", tenant_id="acme", host_id="fc-host-1", fields=fields)
    fleet, backend, sent = _fenced_host(registry, monkeypatch, ["workspace_ws1"])
    fenced = fleet._fence("fc-host-2", backend)
    assert sent == [{"seat_id": "workspace_ws1", "action": "stop", "timeout_seconds": 30}]
    assert fenced["stopped"] == ["workspace_ws1"] and fenced["forked"] == ["workspace_ws1"] and fenced["kept"] == []
    assert volume_seal_state(registry, "ws-1") == (0, 0)
    replacement = registry.get("workspace_ws1")
    assert (replacement.state, replacement.host_id) == ("running", "fc-host-1")


@pytest.mark.parametrize("released_on, newest_on, kept", [("fc-host-1", "fc-host-2", True), ("fc-host-2", "fc-host-1", False)])
def test_a_seat_with_a_released_record_is_kept_where_its_volumes_newest_copy_is(
        monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry, valkey: MemoryRedis,
        released_on: str, newest_on: str, kept: bool) -> None:
    """A start whose answer was lost moved the volume to another host than the record's: the volume's own entry says so."""
    from motet.core.distributed.seats.shelf_keys import claim_volume

    registry.record_start("valkey_acme", role="valkey", tenant_id="acme", host_id=released_on, fields={"volume_id": "valkey_acme"})
    registry.record_release("valkey_acme", "stopped")
    claim_volume(registry, "valkey_acme", newest_on)
    # A host that was given up on and answers again.
    fleet, backend, sent = _fenced_host(registry, monkeypatch, ["valkey_acme"])
    fenced = fleet._fence("fc-host-2", backend)
    assert (fenced["kept"], fenced["forked"]) == ((["valkey_acme"], []) if kept else ([], ["valkey_acme"]))
    assert bool(sent[0].get("keep_volume")) is kept
    # A host that answered all along: the seat is recorded running there, or stopped as a fork.
    claim_volume(registry, "valkey_acme", {"fc-host-2": "fc-host-1", "fc-host-1": "fc-host-2"}[newest_on])
    fleet, sent = _stray_volume_host(registry, monkeypatch, [*_known(registry, 6), "valkey_acme"])
    _strays(fleet)
    _age_sightings(valkey, "fc-host-1", 10_000)
    report = _strays(fleet)
    assert (report["taken_back"], report["forked"]) == ((["valkey_acme"], []) if kept else ([], ["valkey_acme"]))
    record = registry.get("valkey_acme")
    assert (record.state, record.host_id) == (("running", "fc-host-1") if kept else ("stopped", released_on))


# --- a volume whose newest copy is on another host ---


def _workspace_released_on_host_1(registry: SeatRegistry) -> SeatStart:
    from motet.core.distributed.seats.shelf_keys import claim_volume

    registry.record_start("workspace_1", role="workspace", tenant_id="acme", host_id="fc-host-1", fields={"volume_id": "ws-1"})
    registry.record_release("workspace_1", "stopped")
    claim_volume(registry, "ws-1", "fc-host-1")
    return SeatStart(role="workspace", seat_id="workspace_1", tenant_id="acme",
                     options={"image_stack": "py", "volume_id": "ws-1", "workspace_key": "k", "owner_seat_id": "core_w1"})


def test_a_start_elsewhere_waits_for_the_newest_copys_upload_once_then_asks_again(
        monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    start = _workspace_released_on_host_1(registry)
    answers = [{"success": False, "note": "volume_elsewhere", "volume_host": "fc-host-1", "error": "not in the bucket yet"}] * 2
    real = hosts["fc-host-2"].start_seat
    monkeypatch.setattr(hosts["fc-host-2"], "start_seat", lambda s: answers.pop() if answers else real(s))
    monkeypatch.setattr(fleet, "_candidates", lambda *a, **k: fleet_mod.Placement([(hosts["fc-host-2"], ""), (hosts["fc-host-1"], "")]))

    def waits() -> List[tuple]:
        return [(c[2]["volume_id"], c[2]["wait_seconds"]) for c in hosts["fc-host-1"].calls if c[0] == "push_snapshot"]

    # Still not there after the wait: the host that has the copy is the next candidate, and takes the start.
    assert fleet.start_seat(start)["host"] == "fc-host-1"
    assert waits() == [("ws-1", fleet_mod.VOLUME_WAIT_S)]
    # Uploaded in time: the same host runs it.
    answers.append({"success": False, "note": "volume_elsewhere", "volume_host": "fc-host-1", "error": "not in the bucket yet"})
    assert fleet.start_seat(start)["host"] == "fc-host-2" and len(waits()) == 2


def test_the_volume_of_a_seat_that_died_is_uploaded_by_its_host(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """Its host rebooted: no release planned a push, so the pass over the host asks for one."""
    from motet.core.distributed.seats.shelf_keys import claim_volume, note_volume_push

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    host = fleet.backends()["fc-host-1"]
    _workspace_released_on_host_1(registry)
    # Not asked for: one that released (its push is planned), one that runs, one made for one call.
    for seat_id, volume_id, fields in (("workspace_2", "ws-2", {}), ("workspace_3", "ws-3", {}), ("workspace_4", "ws-4", {"call_id": "c1"})):
        registry.record_start(seat_id, role="workspace", tenant_id="acme", host_id="fc-host-1", fields={"volume_id": volume_id, **fields})
        claim_volume(registry, volume_id, "fc-host-1")
        if seat_id != "workspace_3":
            registry.record_release(seat_id, "stopped")
    note_volume_push(registry, "ws-2", "queued", 1, host_id="fc-host-1")
    assert "workspace_1" in fleet._push_unreleased("fc-host-1", ["workspace_3"])
    pushed = [c[2]["volume_id"] for c in host.calls if c[0] == "push_snapshot"]
    assert "ws-1" in pushed and not {"ws-2", "ws-3"} & set(pushed)
    host.calls.clear()
    assert fleet._push_unreleased("fc-host-1", ["workspace_1", "workspace_3", "workspace_4"]) == []  # it is being started


def test_a_host_drops_its_copies_of_volumes_that_live_elsewhere(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    from motet.core.distributed.seats.shelf_keys import claim_volume, confirm_volume_seal

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    host = fleet.backends()["fc-host-1"]
    homes = {"ws-moved": "fc-host-2", "ws-home": "fc-host-1", "ws-newest-here": "fc-host-2", "ws-starting": "fc-host-2",
             "ws-not-uploaded": "fc-host-2"}
    for n, (volume_id, home) in enumerate(homes.items()):
        registry.record_start(f"workspace_{n}", role="workspace", tenant_id="acme", host_id=home, fields={"volume_id": volume_id})
        claim_volume(registry, volume_id, "fc-host-1" if volume_id == "ws-newest-here" else home)
        if volume_id != "ws-not-uploaded":
            confirm_volume_seal(registry, volume_id, 3)
    monkeypatch.setattr(fleet._sent, "read", lambda host_id: {"workspace_3"})
    # ``ws-unknown`` has no entry: nothing says a newer copy exists, so nothing is asked.
    registry.record_observation("fc-host-1", {"volume_bytes": {v: 1 for v in [*homes, "ws-unknown", "ws-moved.aside-17"]}})
    assert fleet._drop_left_copies("fc-host-1", host) == ["ws-moved"]
    assert [c[1] for c in host.calls if c[0] == "drop_left_volumes"] == [({"ws-moved": 3},)]


def _asked_to_let_go(host: _Recorder) -> List[bool]:
    return [c[2]["asleep"] for c in host.calls if c[0] == "hand_off_tenant_valkey"]


def test_a_valkey_move_cut_off_before_the_old_host_is_told_is_finished_by_the_next_move_or_wake(
        monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    _released_valkey_tenant(registry, monkeypatch)
    real = fleet._finish_valkey_move
    monkeypatch.setattr(fleet, "_finish_valkey_move", lambda *a: (_ for _ in ()).throw(ConnectionError("the process died here")))
    with pytest.raises(ConnectionError):
        fleet.move_tenant("acme", "fc-host-2", wait_seconds=1.0)
    # The record went over with its address in one write, and says which host is still to be told.
    record = registry.get("valkey_acme")
    assert (record.host_id, record.fields["gateway_host"], record.fields["left_host"]) == ("fc-host-2", "10.99.0.2", "fc-host-1")
    assert _asked_to_let_go(hosts["fc-host-1"]) == []
    monkeypatch.setattr(fleet, "_candidates", lambda *a, **k: fleet_mod.Placement([(hosts["fc-host-2"], "")]))
    assert fleet.start_seat(_valkey_start())["success"] and _asked_to_let_go(hosts["fc-host-1"]) == [False]
    hosts["fc-host-1"].calls.clear()
    monkeypatch.setattr(fleet, "_finish_valkey_move", real)
    again = fleet.move_tenant("acme", "fc-host-2", wait_seconds=1.0)
    assert again["errors"] == {} and _asked_to_let_go(hosts["fc-host-1"]) == [False]
    assert registry.get("valkey_acme").fields["left_host"] == "fc-host-2"


def _rebooted_host(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> tuple:
    """fc-host-1, where acme's and globex's Valkeys sleep and initech's runs, its gateway having known all three."""
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    hosts = fleet.backends()
    _released_valkey_tenant(registry, monkeypatch)
    for tenant_id, host_id in (("globex", "fc-host-1"), ("initech", "fc-host-1"), ("umbrella", "fc-host-2")):
        registry.record_start(f"valkey_{tenant_id}", role="valkey", tenant_id=tenant_id, host_id=host_id,
                              fields={"volume_id": f"valkey_{tenant_id}"})
        if tenant_id != "initech":
            registry.record_release(f"valkey_{tenant_id}", "stopped")
    host = hosts["fc-host-1"]
    host.valkey_handoffs, hosts["fc-host-2"].valkey_handoffs = ["acme", "globex", "initech"], ["umbrella"]
    fleet.observe_seat_hosts()
    return fleet, hosts


def _handed_off(host: _Recorder) -> Dict[str, Dict[str, Any]]:
    return {c[1][0]: c[2] for c in host.calls if c[0] == "hand_off_tenant_valkey"}


ASLEEP_AGAIN = {t: {"asleep": True, "password": "pw-" + t} for t in ("acme", "globex")}


def test_a_rebooted_host_is_told_again_who_sleeps_there(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    """G520: a reboot empties the hand-offs, and the gateway refused every sleeping organization until something woke it."""
    fleet, hosts = _rebooted_host(registry, monkeypatch)
    host = hosts["fc-host-1"]
    assert _handed_off(host) == {}  # its gateway knows them all
    host.valkey_handoffs = []
    assert fleet.observe_seat_hosts() == {"fc-host-1": True, "fc-host-2": True}
    # The sleeping ones; a running one is left to the answer check, which finds it by its refusal.
    assert _handed_off(host) == ASLEEP_AGAIN and _handed_off(hosts["fc-host-2"]) == {}
    # Nothing shrank since: the pass every few seconds reads no records and tells nobody.
    host.calls.clear()
    fleet.observe_seat_hosts()
    assert _handed_off(host) == {}


def test_the_reconcile_hands_off_a_sleeping_valkey_its_hosts_gateway_does_not_know(
        monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    fleet, hosts = _rebooted_host(registry, monkeypatch)
    host = hosts["fc-host-1"]
    host.observation = {"running_seat_ids": ["fc-host-1-seat"], "valkey_handoffs": ["acme"]}
    report = fleet.reconcile_seat_registry(act=True)
    assert _handed_off(host) == {"globex": ASLEEP_AGAIN["globex"]}
    assert report["hosts"]["fc-host-1"]["valkey_handoffs_restored"] == ["globex"]
    # A host that says nothing of hand-offs is told nothing, and a report without acting changes nothing.
    host.calls.clear()
    host.observation = {"running_seat_ids": ["fc-host-1-seat"], "valkey_handoffs": []}
    fleet.reconcile_seat_registry(act=False)
    host.observation = {"running_seat_ids": ["fc-host-1-seat"]}
    fleet.reconcile_seat_registry(act=True)
    assert _handed_off(host) == {}


def test_one_hand_off_that_cannot_be_written_again_does_not_stop_the_others(
        monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    from motet.core.distributed import tenant_valkeys

    fleet, hosts = _rebooted_host(registry, monkeypatch)
    host = hosts["fc-host-1"]

    def _password(tenant_id: str, vault: Any = None) -> str:
        if tenant_id == "acme":
            raise RuntimeError("its row does not open")
        return "pw-" + tenant_id

    monkeypatch.setattr(tenant_valkeys, "read_password", _password)
    host.valkey_handoffs = []
    assert fleet.observe_seat_hosts()["fc-host-1"] is True
    assert _handed_off(host) == {"globex": ASLEEP_AGAIN["globex"]}
    # A host that does not answer is asked once, not once an organization.
    monkeypatch.setattr(tenant_valkeys, "read_password", lambda tid, vault=None: "pw-" + tid)
    asked: List[str] = []
    silent = lambda tid, **_kw: asked.append(tid) or {"success": False, "error": "connect failed"}
    monkeypatch.setattr(host, "hand_off_tenant_valkey", silent, raising=False)
    assert fleet._restore_hand_offs("fc-host-1", host) == [] and len(asked) == 1


def test_a_valkey_that_woke_or_moved_meanwhile_is_not_marked_asleep(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    fleet, hosts = _rebooted_host(registry, monkeypatch)
    host = hosts["fc-host-1"]
    host.valkey_handoffs = []
    listed = registry.list(host_id="fc-host-1", role="valkey")
    monkeypatch.setattr(registry, "list", lambda **kw: listed)
    registry.record_start("valkey_acme", role="valkey", tenant_id="acme", host_id="fc-host-1", fields={"volume_id": "valkey_acme"})
    registry.rehome("valkey_globex", "fc-host-2")
    fleet.observe_seat_hosts()
    assert _handed_off(host) == {}


def test_a_move_whose_valkey_password_cannot_be_read_moves_nothing(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    from motet.core.distributed import tenant_valkeys

    monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", "fc-host-1=http://a:9400,fc-host-2=http://b:9400")
    fleet = _fleet(registry, monkeypatch)
    _released_valkey_tenant(registry, monkeypatch)
    monkeypatch.setattr(tenant_valkeys, "read_password", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("vault down")))
    report = fleet.move_tenant("acme", "fc-host-2", wait_seconds=1.0)
    assert report["note"] == "not_moved" and "vault down" in report["errors"]["valkey_acme"]
    assert {registry.get(s).host_id for s in ("core_w1", "valkey_acme")} == {"fc-host-1"}
