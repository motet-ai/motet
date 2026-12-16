"""
Motet - Seat Views Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    The read side of the seat surfaces: the registry joined with the
    cached host observation. ``observed`` is running / missing / unknown
    for a seat the registry says is up, hibernated for one on the shelf; a
    stale or absent observation is unknown, never missing. The tenant view
    carries the idle marker against the effective TTL, and the host view
    says how fresh its observation is. Each row carries its Manage label
    and its readiness row joined by seat id; a device broker's lists the
    organization's online devices; a tenant admin's redacted view drops
    hosts, snapshots, links, leases and the domain record.

Dependencies:
    - motet.core.distributed.seats.views: list_seats, seat_view,
      tenant_seats_view, hosts_view
    - motet.core.distributed.seats.registry: SeatRegistry over
      MemorySeatStore, SeatHost, set_seat_registry
    - motet.core.tenancy.tenant_domains.TenantDomainRecord, with
      TenantDomainRegistry and tenant_ready_seats monkeypatched

Usage:
    pytest tests/unit/distributed/test_seat_views.py -q

Notes:
    - The registry fixture seeds one host, a worker, a media seat and an MCP server
      seat for acme, and a hibernated globex worker.
    - _observe writes a host observation at NOW - 10 unless told otherwise;
      every view takes an explicit now so freshness is deterministic.
    - "No observation" is modelled by deleting the observation key from the
      store.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from motet.core.distributed.seats import views as sv
from motet.core.distributed.seats.registry import MemorySeatStore, SeatHost, SeatRegistry, set_seat_registry
from motet.core.tenancy.tenant_domains import TenantDomainRecord

NOW = 1_000_000.0


@pytest.fixture()
def registry(monkeypatch: pytest.MonkeyPatch) -> SeatRegistry:
    reg = SeatRegistry(MemorySeatStore())
    set_seat_registry(reg)
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_BASE_URL", "http://fc:9400")
    reg.upsert_host(SeatHost(host_id="fc-host-1", agent_url="http://fc:9400"))
    reg.record_start("core_w1", role="worker", tenant_id="acme", host_id="fc-host-1", snapshot_id="tenant-acme-1")
    reg.record_start("media_acme", role="media", tenant_id="acme", host_id="fc-host-1", snapshot_id="media-media_acme-1")
    reg.record_start("mcp_1", role="mcp_server", tenant_id="acme", host_id="fc-host-1", owner="media_acme", service_id="weather")
    reg.record_start("core_w9", role="worker", tenant_id="globex", host_id="fc-host-1")
    reg.record_release("core_w9", "hibernated", snapshot_id="tenant-globex-1")
    monkeypatch.setattr(sv, "_live_rows", lambda: {})
    yield reg
    set_seat_registry(None)


def _observe(reg: SeatRegistry, *running: str, at: float = NOW - 10) -> None:
    reg.record_observation("fc-host-1", {"running_seat_ids": sorted(running), "vault_mode": "lease", "admission": {"committed_ratio": 1.2}, "observed_at": at})


def test_observed_is_running_missing_unknown_or_hibernated(registry: SeatRegistry) -> None:
    _observe(registry, "core_w1", "media_acme")
    rows = {r["seat_id"]: r for r in sv.list_seats(registry=registry, now=NOW)}
    assert rows["core_w1"]["observed"] == "running"
    assert rows["mcp_1"]["observed"] == "missing"  # the registry says running; the host does not list it
    assert rows["core_w9"]["observed"] == "hibernated"
    assert "lease_hash" not in rows["core_w1"] and rows["core_w1"]["has_lease"] is False

    # A stale observation is "unknown", never "missing".
    _observe(registry, "core_w1", at=NOW - 3600)
    assert {r["seat_id"]: r["observed"] for r in sv.list_seats(tenant_id="acme", registry=registry, now=NOW)}["mcp_1"] == "unknown"
    # No observation at all: also unknown.
    registry.store.delete("motet:seats:host:fc-host-1:observation")
    assert all(r["observed"] == "unknown" for r in sv.list_seats(tenant_id="acme", registry=registry, now=NOW))


def test_filters_and_the_owned_view(registry: SeatRegistry) -> None:
    _observe(registry, "core_w1", "media_acme", "mcp_1")
    assert [r["seat_id"] for r in sv.list_seats(role="mcp_server", registry=registry, now=NOW)] == ["mcp_1"]
    assert [r["seat_id"] for r in sv.list_seats(state="hibernated", registry=registry, now=NOW)] == ["core_w9"]
    assert [r["seat_id"] for r in sv.list_seats(tenant_id="Globex", registry=registry, now=NOW)] == ["core_w9"]
    owner = sv.seat_view("media_acme", registry=registry, now=NOW)
    assert owner["observed"] == "running" and [o["seat_id"] for o in owner["owned"]] == ["mcp_1"]
    assert sv.seat_view("nope", registry=registry) is None


def test_the_tenant_view_reports_idle_against_the_ttl_and_desired_workers(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    domain = TenantDomainRecord(tenant_id="acme", status="ready", desired_workers=2, idle_ttl_seconds=300)
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.TenantDomainRegistry", lambda: SimpleNamespace(get_domain=lambda tid: domain if tid == "acme" else None))
    monkeypatch.setattr("motet.core.distributed.seats.tenant.tenant_ready_seats", lambda tid: ["core_w1"])
    registry.mark_idle("acme", NOW - 120)
    _observe(registry, "core_w1", "media_acme", "mcp_1")
    view = sv.tenant_seats_view("acme", registry=registry, now=NOW)
    assert view["idle_ttl_seconds"] == 300 and view["idle_for_seconds"] == 120
    assert view["desired_workers"] == 2 and view["ready_workers"] == ["core_w1"]
    assert sorted(view["by_role"]) == ["mcp_server", "media", "worker"]
    assert view["domain"]["idle_ttl_seconds"] == 300

    # No domain and no seats: the caller decides that is a 404.
    empty = sv.tenant_seats_view("nobody", registry=registry, now=NOW)
    assert empty["domain"] is None and empty["seats"] == [] and empty["idle_ttl_seconds"] is None


def test_the_hosts_view_says_how_fresh_the_observation_is(registry: SeatRegistry) -> None:
    hosts = sv.hosts_view(registry=registry, now=NOW)
    (host,) = hosts
    assert host["host_id"] == "fc-host-1" and host["intended_running"] == 3
    assert host["observation"] is None and host["observation_fresh"] is False and host["observation_age_seconds"] is None
    _observe(registry, "core_w1", at=NOW - 20)  # hosts are observed every few seconds; 30 s is fresh
    (host,) = sv.hosts_view(registry=registry, now=NOW)
    assert host["observation_fresh"] is True and host["observation_age_seconds"] == 20
    assert host["observation"]["vault_mode"] == "lease" and host["observation"]["admission"] == {"committed_ratio": 1.2}


def test_labels_the_live_join_and_the_brokers_devices(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    registry.record_start("core_op1", role="worker", tenant_id="operator", host_id="fc-host-1")
    registry.record_start("core_db_acme", role="device_broker", tenant_id="acme", host_id="fc-host-1")
    live = SimpleNamespace(state=SimpleNamespace(value="busy"), active_commands=3, max_concurrency=8, serves=["core"],
                           last_heartbeat=NOW - 2, motet_version="0.5.0")
    monkeypatch.setattr("motet.core.devices.presence.online_in_tenant", lambda tid, now=None: {"alice": ["dev_1"]} if tid == "acme" else {})
    monkeypatch.setattr("motet.core.devices.registry.DeviceRegistry",
                        lambda: SimpleNamespace(get=lambda tid, did: SimpleNamespace(device_name="laptop")))
    rows = {r["seat_id"]: r for r in sv.list_seats(registry=registry, now=NOW, live={"core_w1": live})}
    assert {sid: rows[sid]["label"] for sid in ("core_w1", "core_op1", "media_acme", "mcp_1", "core_db_acme")} == {
        "core_w1": "Core", "core_op1": "Operator", "media_acme": "Media", "mcp_1": "MCP server",
        "core_db_acme": "Device broker"}
    assert rows["core_w1"]["live"] == {"state": "busy", "active_commands": 3, "max_concurrency": 8, "serves": ["core"],
                                        "heartbeat_age_seconds": 2.0, "motet_version": "0.5.0"}
    assert rows["core_op1"]["live"] is None
    assert rows["core_db_acme"]["devices"] == [{"device_id": "dev_1", "principal_id": "alice", "device_name": "laptop"}]
    assert "devices" not in rows["core_w1"]


def test_a_tenant_admins_view_leaves_out_the_platforms_detail(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> None:
    domain = TenantDomainRecord(tenant_id="acme", status="ready", desired_workers=1)
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.TenantDomainRegistry", lambda: SimpleNamespace(get_domain=lambda tid: domain))
    monkeypatch.setattr("motet.core.distributed.seats.tenant.tenant_ready_seats", lambda tid: ["core_w1"])
    view = sv.redact_for_tenant(sv.tenant_seats_view("acme", registry=registry, now=NOW))
    assert view["domain"] is None and view["desired_workers"] == 1
    for row in view["seats"]:
        assert (row["host_id"], row["snapshot_id"], row["link"], row["has_lease"], row["generation"]) == ("", "", None, False, 0)
    assert {r["seat_id"] for r in view["by_role"]["worker"]} == {"core_w1"}
