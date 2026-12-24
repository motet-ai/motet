"""
Motet - Seat Registry Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    One record per seat whatever its role; a lease only where the role has
    vault access or serves its own stream link (an MCP server seat); the
    owner cascade; sliding and hard expiry, the
    reconcile keeping a running seat's live lease alive, and the leases
    due for renewal (dead or near the cap); hibernate
    keeps the record and kills the lease; reserve-before-start; generation
    based supersede; cached host observations with a freshness rule; and
    reconcile in report-only and acting modes (retire what the host does
    not run past the grace, name orphans, drop hibernated records whose
    snapshot the shelf no longer has); and every record write as a
    compare-and-swap: a competing write between a read and its write-back
    is reapplied over the fresh record, a lease slide that lands after a
    stop never brings the record back, and a stop never deletes a record a
    restart replaced.

Dependencies:
    - motet.core.distributed.seats.registry: SeatRegistry over
      MemorySeatStore, SeatHost, SeatRegistryError
    - motet.core.distributed.seats.registry_hooks.SeatRegistryHooks: one
      test drives _registry_start with a stub registry and backend
    - monkeypatch on registry time.time for expiry and grace

Usage:
    pytest tests/unit/distributed/test_seat_registry.py -q

Notes:
    - MemorySeatStore isolates each test; no Redis.
    - Lease TTLs come from MOTET_SEAT_LEASE_IDLE_TTL_SECONDS and
      MOTET_SEAT_LEASE_HARD_TTL_SECONDS (renewal margin:
      MOTET_SEAT_LEASE_RENEW_MARGIN_SECONDS); a lease token is never stored,
      only its hash.
    - RECONCILE_GRACE_SECONDS is set to 0 where a test needs the acting
      reconcile to fire; OBSERVATION_FRESH_SECONDS governs observed_state.
    - The link secret a backend receives never reaches the record.
"""

from __future__ import annotations

from typing import Any

import pytest

from motet.core.distributed.seats import registry as sr
from motet.core.distributed.seats.registry import (
    MemorySeatStore,
    SeatHost,
    SeatRegistry,
    SeatRegistryConflict,
    SeatRegistryError,
)


@pytest.fixture()
def registry() -> SeatRegistry:
    return SeatRegistry(MemorySeatStore())


def _tenant_seats(registry: SeatRegistry) -> None:
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="h1", slots=100, snapshot_id="blank-1")
    registry.record_start("core_z1", role="worker", tenant_id="acme", host_id="h1")
    # A workspace seat, owned by the worker seat that dispatches into it.
    registry.record_start(
        "workspace_1", role="workspace", tenant_id="acme", host_id="h1", owner="core_z1",
        service_id="python-minimal", instance_key="conv:c1", link={"host": "10.77.4.2", "port": 7788},
    )


def test_every_seat_is_a_record_whatever_its_role(registry: SeatRegistry) -> None:
    _tenant_seats(registry)
    registry.record_start("core_w2", role="worker", tenant_id="globex", host_id="h2")
    assert {r.seat_id for r in registry.list(tenant_id="acme")} == {"core_w1", "core_z1", "workspace_1"}
    assert [r.seat_id for r in registry.list(role="workspace")] == ["workspace_1"]
    assert [r.seat_id for r in registry.list(host_id="h2")] == ["core_w2"]
    worker = registry.get("core_w1")
    assert (worker.slots, worker.snapshot_host, worker.snapshot_id) == (100, "h1", "blank-1")  # a snapshot is (host, id)
    owned = registry.get("workspace_1")
    assert owned.owner == "core_z1" and owned.link == {"host": "10.77.4.2", "port": 7788}
    assert "lease_hash" not in owned.public_dict() and owned.public_dict()["has_lease"] is False


def test_a_lease_follows_the_roles_vault_access_not_its_name(registry: SeatRegistry) -> None:
    _tenant_seats(registry)
    registry.record_start("media_1", role="media", tenant_id="acme", host_id="h1")
    for seat_id, role in (("core_w1", "worker"), ("media_1", "media")):
        token = registry.issue_lease(seat_id)
        assert token.startswith("sl_") and token not in repr(registry.get(seat_id))  # only the hash is stored
        session = registry.verify_lease(token)
        assert (session.seat_id, session.role, session.tenant_id, session.host_id) == (seat_id, role, "acme", "h1")
    with pytest.raises(SeatRegistryError, match="no vault access"):
        registry.issue_lease("workspace_1")
    with pytest.raises(SeatRegistryError, match="no running seat"):
        registry.issue_lease("core_nope")
    assert registry.verify_lease("sl_made-up") is None
    assert registry.verify_lease("ld_a-device-token") is None  # not a lease at all


def test_a_new_lease_kills_the_old_one(registry: SeatRegistry) -> None:
    _tenant_seats(registry)
    first = registry.issue_lease("core_w1")
    second = registry.issue_lease("core_w1")
    assert registry.verify_lease(first) is None and registry.verify_lease(second) is not None


def test_stop_kills_the_lease_and_hands_back_what_the_seat_owned(registry: SeatRegistry) -> None:
    _tenant_seats(registry)
    token = registry.issue_lease("core_z1")
    # Terminating the owner: its record goes, its lease dies, the seats it owned are the caller's to release.
    assert registry.record_discard("core_z1") == ["workspace_1"]
    assert registry.verify_lease(token) is None and registry.get("core_z1") is None
    assert registry.record_discard("workspace_1") == []
    assert registry.owned_by("core_z1") == []
    assert registry.record_discard("core_gone") == []


def test_hibernate_keeps_the_record_with_its_host_and_snapshot(registry: SeatRegistry) -> None:
    _tenant_seats(registry)
    token = registry.issue_lease("core_w1")
    registry.record_release("core_w1", "hibernated", snapshot_id="tenant-acme-17")
    record = registry.get("core_w1")
    assert (record.state, record.snapshot_host, record.snapshot_id) == ("hibernated", "h1", "tenant-acme-17")
    assert registry.verify_lease(token) is None  # a lease never survives into a snapshot's lifetime
    with pytest.raises(SeatRegistryError):
        registry.issue_lease("core_w1")  # not running
    # Waking it again is a start: same creation time, fresh state, no lease until one is issued.
    created = record.created_at
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="h1", snapshot_id="tenant-acme-17")
    assert registry.get("core_w1").created_at == created and registry.get("core_w1").state == "running"


def test_lease_expiry_slides_with_use_under_a_hard_cap(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_SEAT_LEASE_IDLE_TTL_SECONDS", "100")
    monkeypatch.setenv("MOTET_SEAT_LEASE_HARD_TTL_SECONDS", "250")
    now = [1000.0]
    monkeypatch.setattr(sr.time, "time", lambda: now[0])
    _tenant_seats(registry)
    token = registry.issue_lease("core_w1")
    now[0] = 1030.0  # early in the window: valid, no write
    assert registry.verify_lease(token) and registry.get("core_w1").lease_expires_at == 1100.0
    now[0] = 1060.0  # past half: slides
    assert registry.verify_lease(token) and registry.get("core_w1").lease_expires_at == 1160.0
    now[0] = 1150.0
    assert registry.verify_lease(token) and registry.get("core_w1").lease_expires_at == 1250.0  # capped at the hard expiry
    now[0] = 1251.0
    assert registry.verify_lease(token) is None  # used or not, the cap holds
    # Unused past the idle window: dead before the cap.
    other = registry.issue_lease("core_z1")
    now[0] += 101.0
    assert registry.verify_lease(other) is None


def test_the_reconcile_keeps_a_running_seats_lease_alive_under_the_cap(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    """An always-warm tenant's idle seat must not lose its lease an hour in: the host running it is enough."""
    monkeypatch.setenv("MOTET_SEAT_LEASE_IDLE_TTL_SECONDS", "100")
    monkeypatch.setenv("MOTET_SEAT_LEASE_HARD_TTL_SECONDS", "250")
    now = [1000.0]
    monkeypatch.setattr(sr.time, "time", lambda: now[0])
    _tenant_seats(registry)
    worker = registry.issue_lease("core_w1")
    second = registry.issue_lease("core_z1")
    now[0] = 1030.0  # early in the window: nothing to write
    assert "leases_extended" not in registry.reconcile("h1", ["core_w1", "core_z1"])
    now[0] = 1080.0  # past half: the observed seats slide; upkeep is not drift
    report = registry.reconcile("h1", ["core_w1", "core_z1"])
    assert report["leases_extended"] == ["core_w1", "core_z1"]
    assert registry.get("core_w1").lease_expires_at == 1180.0
    now[0] = 1170.0  # never used, yet alive past the first idle window
    assert registry.verify_lease(worker) is not None and registry.verify_lease(second) is not None
    now[0] = 1240.0
    registry.reconcile("h1", ["core_w1", "core_z1"])
    assert registry.get("core_w1").lease_expires_at == 1250.0  # capped at the hard expiry
    now[0] = 1251.0
    assert registry.verify_lease(worker) is None  # the cap holds


def test_the_reconcile_does_not_revive_a_lapsed_lease_or_slide_an_unobserved_one(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_SEAT_LEASE_IDLE_TTL_SECONDS", "100")
    now = [1000.0]
    monkeypatch.setattr(sr.time, "time", lambda: now[0])
    _tenant_seats(registry)
    lapsed = registry.issue_lease("core_w1")
    registry.issue_lease("core_z1")
    now[0] = 1101.0
    report = registry.reconcile("h1", ["core_w1"])  # the other worker is not observed
    assert "leases_extended" not in report
    assert registry.verify_lease(lapsed) is None and registry.get("core_w1").lease_expires_at == 1100.0


def test_lease_renewal_due_names_dead_and_expiring_leases_of_running_seats(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_SEAT_LEASE_IDLE_TTL_SECONDS", "3600")
    monkeypatch.setenv("MOTET_SEAT_LEASE_HARD_TTL_SECONDS", "86400")
    monkeypatch.delenv("MOTET_SEAT_LEASE_RENEW_MARGIN_SECONDS", raising=False)
    now = [1000.0]
    monkeypatch.setattr(sr.time, "time", lambda: now[0])
    _tenant_seats(registry)
    registry.issue_lease("core_w1")
    registry.issue_lease("core_z1")
    assert registry.lease_renewal_due("acme", now=2000.0) == {"dead": [], "expiring": []}
    # Unused past the idle window: dead while it runs (the workspace seat has no lease to judge).
    assert registry.lease_renewal_due("acme", now=4601.0) == {"dead": ["core_w1", "core_z1"], "expiring": []}
    # Kept alive by use or the reconcile, within the margin of the cap: expiring.
    for seat_id in ("core_w1", "core_z1"):
        raw, record = registry._load(seat_id)
        record.lease_expires_at = record.lease_hard_expires_at
        assert registry._put(record, expected=raw)
    assert registry.lease_renewal_due("acme", now=1000.0 + 86400 - 3000) == {"dead": [], "expiring": ["core_w1", "core_z1"]}
    assert registry.lease_renewal_due("acme", now=1000.0 + 86400) == {"dead": ["core_w1", "core_z1"], "expiring": []}
    # A hibernated seat has no lease to renew.
    registry.record_release("core_w1", "hibernated", snapshot_id="tenant-acme-2")
    assert registry.lease_renewal_due("acme", now=1000.0 + 86400)["dead"] == ["core_z1"]


class _CountingStore:
    """A seat store that records each call the registry makes on it (not the calls a store makes on itself)."""

    def __init__(self, store: Any) -> None:
        self._store, self.calls = store, []

    def __getattr__(self, name: str) -> Any:
        real = getattr(self._store, name)
        if not callable(real):
            return real

        def call(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            return real(*args, **kwargs)

        return call


def test_listing_hosts_is_two_reads_whatever_the_number_of_hosts(registry: SeatRegistry) -> None:
    """Every placement lists the hosts; a read a host made a seat start's cost grow with the fleet."""
    for n in range(1, 13):
        registry.upsert_host(SeatHost(host_id=f"fc-host-{n:02d}", agent_url=f"http://h{n}:9400"))
    registry.store = counting = _CountingStore(registry.store)

    hosts = registry.list_hosts()

    assert [h.host_id for h in hosts] == [f"fc-host-{n:02d}" for n in range(1, 13)]
    assert counting.calls == ["smembers", "mget"]


def test_hosts_are_a_table_even_with_one_row(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_LIFECYCLE_FC_BASE_URL", raising=False)
    assert registry.ensure_configured_hosts() == []  # Firecracker not configured
    monkeypatch.setenv("MOTET_LIFECYCLE_FC_BASE_URL", "http://172.17.0.1:9400")
    [host] = registry.ensure_configured_hosts()
    assert host == SeatHost(host_id="fc-host-1", agent_url="http://172.17.0.1:9400")
    registry.upsert_host(SeatHost(host_id="fc-host-2", agent_url="http://10.0.0.7:9400", capacity={"mem_mib": 65536}))
    assert [h.host_id for h in registry.list_hosts()] == ["fc-host-1", "fc-host-2"]
    assert registry.get_host("fc-host-2").capacity == {"mem_mib": 65536}


def test_reconcile_reports_drift_and_changes_no_record(registry: SeatRegistry) -> None:
    _tenant_seats(registry)
    report = registry.reconcile("h1", ["core_w1", "workspace_1", "core_stray"])
    assert report == {"missing_on_host": ["core_z1"], "unknown_to_registry": ["core_stray"], "leases_revoked": []}
    assert registry.get("core_z1") is not None  # records are only reported on
    registry.record_release("core_w1", "hibernated")
    assert registry.reconcile("h1", ["core_z1", "workspace_1"]) == {
        "missing_on_host": [], "unknown_to_registry": [], "leases_revoked": [],
    }


def test_reconcile_revokes_the_lease_of_a_seat_the_host_does_not_run(registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    """An agent restart kills every seat without telling the control plane (dev-ec2); their
    leases must not stand until the idle expiry. A record just written may only be ahead of
    the host's report, so it gets a grace period."""
    now = [1000.0]
    monkeypatch.setattr(sr.time, "time", lambda: now[0])
    _tenant_seats(registry)
    dead = registry.issue_lease("core_w1")
    alive = registry.issue_lease("core_z1")
    assert registry.reconcile("h1", ["core_z1"])["leases_revoked"] == []  # inside the grace period
    assert registry.verify_lease(dead) is not None
    now[0] += SeatRegistry.RECONCILE_GRACE_SECONDS + 1
    report = registry.reconcile("h1", ["core_z1"])
    assert report["leases_revoked"] == ["core_w1"] and "core_w1" in report["missing_on_host"]
    assert registry.verify_lease(dead) is None and registry.verify_lease(alive) is not None
    assert registry.get("core_w1") is not None  # the record stands for an operator (or a later policy) to act on
    assert registry.reconcile("h1", ["core_z1"], revoke_leases=False)["leases_revoked"] == []


def test_no_seat_is_reserved_for_the_platform_tenant(registry: SeatRegistry) -> None:
    with pytest.raises(ValueError, match="platform"):
        registry.reserve("core_p9", role="worker", tenant_id="platform", host_id="h1")
    assert registry.get("core_p9") is None


def test_a_lease_exists_before_the_seat_does_and_survives_the_confirming_start(registry: SeatRegistry) -> None:
    """The guest reads its tenant KEK with the lease while waking, before the start call returns."""
    token = registry.reserve("core_w9", role="worker", tenant_id="acme", host_id="h1")
    assert registry.get("core_w9").state == "starting"
    assert registry.verify_lease(token).tenant_id == "acme"  # live during the wake
    registry.record_start("core_w9", role="worker", tenant_id="acme", host_id="h1", slots=100, snapshot_id="blank-1")
    record = registry.get("core_w9")
    assert record.state == "running" and record.slots == 100
    assert registry.verify_lease(token) is not None  # the confirming start keeps the reserved lease
    # A later re-start without a reservation drops it, as before.
    registry.record_start("core_w9", role="worker", tenant_id="acme", host_id="h1")
    assert registry.verify_lease(token) is None


def test_a_failed_start_leaves_no_record_and_no_lease(registry: SeatRegistry) -> None:
    token = registry.reserve("core_w9", role="worker", tenant_id="acme", host_id="h1")
    registry.record_discard("core_w9")
    assert registry.get("core_w9") is None and registry.verify_lease(token) is None


def test_an_mcp_server_seat_gets_a_lease_though_it_has_no_vault_access(registry: SeatRegistry) -> None:
    """It serves its own stream link: a lease the Valkey gateway alone accepts."""
    from motet.core.distributed.seats.registry import role_gets_lease, role_has_vault_access

    _tenant_seats(registry)
    registry.record_start("mcp_1", role="mcp_server", tenant_id="acme", host_id="h1",
                          service_id="github", instance_key="github:acme:default:u1")
    assert role_gets_lease("mcp_server") and not role_has_vault_access("mcp_server")
    assert not role_gets_lease("workspace")  # a role that serves no stream link gets none
    assert not role_gets_lease("manager")  # a role with no guest runtime gets none
    token = registry.issue_lease("mcp_1")
    session = registry.verify_lease(token)
    assert (session.seat_id, session.role, session.tenant_id) == ("mcp_1", "mcp_server", "acme")
    # A reserve still hands out no lease by itself: the one who starts the seat asks for it.
    assert registry.reserve("mcp_8", role="mcp_server", tenant_id="acme", host_id="h1") is None


def test_reserving_an_mcp_server_seat_gives_a_record_and_no_lease(registry: SeatRegistry) -> None:
    assert registry.reserve("mcp_9", role="mcp_server", tenant_id="acme", host_id="h1") is None
    assert registry.get("mcp_9").state == "starting" and not registry.get("mcp_9").lease_hash
    # A starting seat is not yet "missing on the host": reconcile only weighs running ones.
    assert registry.reconcile("h1", []) == {"missing_on_host": [], "unknown_to_registry": [], "leases_revoked": []}



def test_a_release_superseded_by_a_newer_ensure_is_recognised(registry: SeatRegistry) -> None:
    """A release may queue behind the host's hibernate gate and arrive after a newer ensure of the seat:
    it must not hibernate the seat under the workers that now use it."""
    registry.record_start("mcp_1", role="mcp_server", tenant_id="acme", host_id="h1")
    first = registry.get("mcp_1").generation
    assert first == 1 and registry.superseded("mcp_1", first) is False  # the release of this very ensure
    assert registry.touch("mcp_1") == 2  # an idempotent ensure: already running
    assert registry.superseded("mcp_1", first) is True
    assert registry.superseded("mcp_1", 2) is False
    assert registry.superseded("mcp_1", 0) is False  # a caller that does not know its generation
    registry.record_start("mcp_1", role="mcp_server", tenant_id="acme", host_id="h1")  # a real re-start
    assert registry.get("mcp_1").generation == 3
    # Nothing to protect once the seat is not running.
    registry.record_release("mcp_1", "hibernated", snapshot_id="mcp-server-github-i-1-5")
    assert registry.superseded("mcp_1", first) is False
    assert registry.superseded("core_gone", 1) is False and registry.touch("core_gone") == 0


def test_host_observation_is_cached_and_read_back_with_a_freshness_rule() -> None:
    """ADR-0154 §10: the reconcile caches the shelf summary; observed_state trusts it only while fresh."""
    registry = SeatRegistry(MemorySeatStore())
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="h1")
    registry.record_start("core_w2", role="worker", tenant_id="acme", host_id="h1")
    record = registry.get("core_w1")
    assert registry.observed_state(record) == "unknown"  # nothing cached yet
    stored = registry.record_observation("h1", {"running_seat_ids": ["core_w1"], "observed_at": 1000.0})
    assert stored["host_id"] == "h1" and registry.host_observation("h1")["running_seat_ids"] == ["core_w1"]
    assert registry.observed_state(record, now=1030.0) == "running"
    assert registry.observed_state(registry.get("core_w2"), now=1030.0) == "missing"
    assert registry.observed_state(record, now=1000.0 + registry.OBSERVATION_FRESH_SECONDS + 1) == "unknown"
    registry.record_release("core_w2", "hibernated", snapshot_id="tenant-acme-1")
    assert registry.observed_state(registry.get("core_w2"), now=1030.0) == "hibernated"
    # An observation from another host says nothing about this seat.
    registry.record_observation("h2", {"running_seat_ids": ["core_w1"], "observed_at": 1000.0})
    assert registry.observed_state(record, registry.host_observation("h2"), now=1030.0) == "unknown"


def test_the_registry_never_stores_a_seats_link_secret(monkeypatch) -> None:
    from types import SimpleNamespace

    from motet.core.distributed.seats.registry_hooks import SeatRegistryHooks

    stored: dict = {}

    class _Reg:
        def get(self, seat_id):
            return None

        def record_start(self, seat_id, **fields):
            stored.update(fields)

    class _Backend(SeatRegistryHooks):
        registry_host_id = "fc-host-1"

        def _registry(self):
            return _Reg()

        def _registry_host(self, registry):
            return SimpleNamespace(host_id="fc-host-1")

    _Backend()._registry_start(
        "mcp_1", {"success": True, "link": {"host": "10.77.4.2", "port": 7788, "secret": "s3"}, "snapshot_id": "mcp-server-weather-1"},
        role="mcp_server", tenant_id="acme", snapshot_id="mcp-server-weather-1",
    )
    assert stored["link"] == {"host": "10.77.4.2", "port": 7788}


def test_an_acting_reconcile_retires_what_the_host_does_not_run_and_names_the_orphans(registry: SeatRegistry, monkeypatch) -> None:
    """ADR-0154 §4: the registry owns intent; a record the host does not run, past the grace, is not intent."""
    _tenant_seats(registry)
    registry.record_start("core_w2", role="worker", tenant_id="acme", host_id="h1")
    registry.record_release("core_w2", "hibernated", snapshot_id="tenant-acme-1")  # not intent to run: untouched
    # Nothing is retired inside the grace: a seat may be starting.
    report = registry.reconcile("h1", ["workspace_1"], act=True)
    assert report["retired"] == [] and report["orphans"] == [] and report["missing_on_host"] == ["core_w1", "core_z1"]
    monkeypatch.setattr(SeatRegistry, "RECONCILE_GRACE_SECONDS", 0.0)
    report = registry.reconcile("h1", ["workspace_1"], act=True)
    # Both workers are gone; the workspace seat one of them owned still runs with no owner.
    assert report["retired"] == ["core_w1", "core_z1"] and report["orphans"] == ["workspace_1"]
    assert registry.get("core_w1") is None and registry.get("core_z1") is None
    assert registry.get("core_w2").state == "hibernated"  # a hibernated record is left alone
    assert registry.get("workspace_1") is not None  # the caller terminates orphans; the registry only names them
    # Report-only stays report-only.
    registry.record_start("core_w3", role="worker", tenant_id="acme", host_id="h1")
    assert "retired" not in registry.reconcile("h1", [], act=False) and registry.get("core_w3") is not None


def test_an_mcp_server_seat_recorded_with_an_owner_is_an_ordinary_mcp_server_seat(registry: SeatRegistry, monkeypatch) -> None:
    """An MCP server seat has no owner seat. A record that names one all the same is not an orphan for
    lack of it: it stays a running MCP server seat, which the sweep, the idle pass and the roll release."""
    monkeypatch.setattr(SeatRegistry, "RECONCILE_GRACE_SECONDS", 0.0)
    registry.record_start("mcp_1", role="mcp_server", tenant_id="acme", host_id="h1", owner="gone_seat",
                          service_id="weather")
    report = registry.reconcile("h1", ["mcp_1"], act=True)
    assert report["orphans"] == [] and report["retired"] == []
    kept = registry.get("mcp_1")
    assert kept is not None and kept.state == "running" and kept.role == "mcp_server"
    assert [r.seat_id for r in registry.list(tenant_id="acme", role="mcp_server")] == ["mcp_1"]


def test_observed_running_ids_is_the_union_of_fresh_observations_or_unknown(registry: SeatRegistry) -> None:
    import time as _t

    assert registry.observed_running_ids() is None  # no host observed: unknown, never empty
    registry.upsert_host(sr.SeatHost(host_id="h1", agent_url="http://h1"))
    registry.upsert_host(sr.SeatHost(host_id="h2", agent_url="http://h2"))
    registry.record_observation("h1", {"running_seat_ids": ["core_a", "core_b"]})
    registry.record_observation("h2", {"running_seat_ids": ["core_c"], "observed_at": _t.time() - 3600})  # stale
    assert registry.observed_running_ids() == {"core_a", "core_b"}
    registry.record_observation("h2", {"running_seat_ids": ["core_c"]})
    assert registry.observed_running_ids() == {"core_a", "core_b", "core_c"}


def test_a_seat_started_after_its_hosts_observation_is_not_a_ghost_yet(registry: SeatRegistry) -> None:
    """dev-ec2 2026-09-26: routing dropped a just-woken seat until the next observation listed it."""
    import time as _t

    registry.upsert_host(sr.SeatHost(host_id="h1", agent_url="http://h1"))
    registry.record_start("core_old", role="worker", tenant_id="acme", host_id="h1")
    registry.record_start("core_dead", role="worker", tenant_id="acme", host_id="h1")
    registry.record_observation("h1", {"running_seat_ids": ["core_old"], "observed_at": _t.time() + 1})
    # Recorded before the observation and not in it: gone.
    assert registry.observed_running_ids() == {"core_old"}
    registry.record_observation("h1", {"running_seat_ids": ["core_old"], "observed_at": _t.time() - 1})
    registry.record_start("core_new", role="worker", tenant_id="acme", host_id="h1")
    registry.reserve("core_waking", role="worker", tenant_id="acme", host_id="h1")
    # Started or reserved after it: running until the next observation says otherwise.
    assert registry.observed_running_ids() >= {"core_old", "core_new", "core_waking"}


def test_an_observation_older_than_the_fresh_window_is_unknown(registry: SeatRegistry) -> None:
    import time as _t

    registry.upsert_host(sr.SeatHost(host_id="h1", agent_url="http://h1"))
    registry.record_observation("h1", {"running_seat_ids": ["core_a"], "observed_at": _t.time() - SeatRegistry.OBSERVATION_FRESH_SECONDS - 1})
    assert registry.observed_running_ids() is None  # the observer stopped: trust the roster, never "nothing runs"
    # Hosts are observed every few seconds: a dead seat leaves routing within the window, not ten minutes.
    assert SeatRegistry.OBSERVATION_FRESH_SECONDS <= 30


def test_an_acting_reconcile_retires_hibernated_records_whose_snapshot_the_shelf_no_longer_has(registry: SeatRegistry, monkeypatch) -> None:
    """Every release leaves the previous hibernated record naming a snapshot the host has since
    replaced (thirteen for one tenant on dev after a day); the newest stays."""
    for n, sid in enumerate(("tenant-acme-1", "tenant-acme-2", "tenant-acme-3")):
        registry.record_start(f"core_w{n}", role="worker", tenant_id="acme", host_id="h1")
        registry.record_release(f"core_w{n}", "hibernated", snapshot_id=sid)
    monkeypatch.setattr(SeatRegistry, "RECONCILE_GRACE_SECONDS", 0.0)
    # No shelf listing: unknown, nothing retired.
    assert "hibernated_retired" not in registry.reconcile("h1", [], act=True)
    report = registry.reconcile("h1", [], act=True, snapshot_ids=["tenant-acme-3", "blank-9"])
    assert report["hibernated_retired"] == ["core_w0", "core_w1"]
    assert registry.get("core_w2").state == "hibernated" and registry.get("core_w0") is None


def test_a_hibernated_workspace_survives_the_recut_of_the_golden_its_record_names(registry: SeatRegistry, monkeypatch) -> None:
    """dev-ovh 2026-10-28: a deploy recut the workspace golden, the reconcile retired two hibernated
    workspaces whose records named the old one, and their volumes (in the bucket) were orphaned:
    the conversation's delete found no record, so the deleted chat's files stayed."""
    registry.record_start("workspace_ab12", role="workspace", tenant_id="acme", host_id="h1",
                          fields={"conversation_id": "c1", "volume_id": "ws-acme-ab12"})
    registry.record_release("workspace_ab12", "hibernated", snapshot_id="workspace-1793220455")
    registry.record_start("core_w0", role="worker", tenant_id="acme", host_id="h1")
    registry.record_release("core_w0", "hibernated", snapshot_id="tenant-acme-1")
    monkeypatch.setattr(SeatRegistry, "RECONCILE_GRACE_SECONDS", 0.0)

    report = registry.reconcile("h1", [], act=True, snapshot_ids=["workspace-1793227750", "blank-9"])

    # The worker's own version is gone, so its record goes; the workspace's state is its volume.
    assert report["hibernated_retired"] == ["core_w0"]
    kept = registry.get("workspace_ab12")
    assert kept is not None and kept.state == "hibernated" and kept.fields["volume_id"] == "ws-acme-ab12"


def test_a_version_in_the_bucket_is_marked_can_be_rehomed_and_survives_a_reconcile_on_its_new_host(registry: SeatRegistry, monkeypatch) -> None:
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="h1")
    registry.record_release("core_w1", "hibernated", snapshot_id="tenant-acme-1726400200")
    registry.record_start("core_w2", role="worker", tenant_id="acme", host_id="h1")
    registry.record_release("core_w2", "hibernated", snapshot_id="tenant-acme-1726400300")
    assert registry.get("core_w2").snapshot_pushed is False
    # The host's shelf reports the newer version pushed; the reconcile marks its record.
    report = registry.reconcile("h1", [], act=False, pushed_snapshot_ids=["tenant-acme-1726400300"])
    assert report["snapshots_pushed"] == ["core_w2"] and registry.get("core_w2").snapshot_pushed is True
    assert registry.rehome("core_w1", "h2") is not None and registry.rehome("nobody", "h2") is None
    registry.record_start("core_w3", role="worker", tenant_id="acme", host_id="h1")
    assert registry.rehome("core_w3", "h2") is None  # a running seat is where it runs
    moved = registry.rehome("core_w2", "h2", pushed=True)
    assert (moved.host_id, moved.snapshot_host, moved.snapshot_pushed) == ("h2", "h2", True)
    assert [r.seat_id for r in registry.list(host_id="h2", state="hibernated")] == ["core_w1", "core_w2"]
    assert "core_w2" not in [r.seat_id for r in registry.list(host_id="h1")]
    monkeypatch.setattr(SeatRegistry, "RECONCILE_GRACE_SECONDS", 0.0)
    # h2 has neither version yet. The pushed newest record stays (it will pull); the older, unpushed one goes.
    report = registry.reconcile("h2", [], act=True, snapshot_ids=["blank-1"])
    assert report["hibernated_retired"] == ["core_w1"] and registry.get("core_w2").state == "hibernated"
    # A newer version recorded for the alias makes the pushed one the bucket's discard: it goes on the next pass.
    registry.record_start("core_w4", role="worker", tenant_id="acme", host_id="h2")
    registry.record_release("core_w4", "hibernated", snapshot_id="tenant-acme-1726400400")
    report = registry.reconcile("h2", [], act=True, snapshot_ids=["tenant-acme-1726400400"])
    assert report["hibernated_retired"] == ["core_w2"]
    # A re-hibernate that writes a new version starts unpushed again.
    registry.record_start("core_w4", role="worker", tenant_id="acme", host_id="h2")
    registry.mark_snapshots_pushed("h2", ["tenant-acme-1726400400"])
    registry.record_release("core_w4", "hibernated", snapshot_id="tenant-acme-1726400500")
    assert registry.get("core_w4").snapshot_pushed is False


def test_a_lost_host_retires_its_running_seats_keeps_its_hibernated_ones_and_is_fenced_until_lifted(registry: SeatRegistry) -> None:
    from motet.core.distributed.seats.registry import SeatHost

    registry.upsert_host(SeatHost(host_id="h2", agent_url="http://b:9400"))
    registry.upsert_host(SeatHost(host_id="h1", agent_url="http://a:9400"))
    assert registry.note_host_silent("h2", now=100.0).silent_since == 100.0
    assert registry.note_host_silent("h2", now=200.0).silent_since == 100.0  # the clock keeps its start
    assert registry.note_host_answered("h2").silent_since == 0.0
    registry.record_start("core_mgr", role="worker", tenant_id="acme", host_id="h2")
    registry.record_start("mcp_x", role="workspace", tenant_id="acme", host_id="h1", owner="core_mgr")
    registry.record_start("core_w", role="worker", tenant_id="acme", host_id="h2")
    registry.record_start("core_old", role="worker", tenant_id="acme", host_id="h2")
    registry.record_release("core_old", "hibernated", snapshot_id="tenant-acme-1726400300")
    assert registry.lose_host("h2") == {"retired": ["core_mgr", "core_w"], "owned_elsewhere": ["mcp_x"]}
    host = registry.get_host("h2")
    assert (host.state, host.fence) == ("lost", True)
    assert registry.get("core_w") is None and registry.get("core_old").state == "hibernated"
    # An operator setting the state keeps the fence; only the reconcile lifts it.
    assert registry.set_host_state("h2", "active").fence is True
    lifted = registry.unfence_host("h2")
    assert (lifted.state, lifted.fence) == ("active", False)
    assert registry.lose_host("nobody") == {"retired": [], "owned_elsewhere": []}



def test_a_backend_observes_its_host_and_leaves_the_last_observation_when_it_cannot(registry: SeatRegistry, monkeypatch) -> None:
    from motet.core.distributed.seats.registry_hooks import SeatRegistryHooks

    monkeypatch.setattr(sr, "get_seat_registry", lambda: registry)

    class _Host(SeatRegistryHooks):
        registry_host_id = "h1"
        registry_agent_url = "http://h1:9400"
        answer = {"running_seat_ids": ["core_a"]}

        def _registry(self):
            return registry

        def observe_host(self):
            return self.answer

    published: list = []
    lost: list = []
    monkeypatch.setattr("motet.core.distributed.tenant_roster.publish_now", lambda reason: published.append(reason))
    monkeypatch.setattr("motet.core.distributed.command_reclaim.fail_delivered_commands",
                        lambda seat_id, **_k: lost.append(seat_id) or [])
    host = _Host()
    assert host.observe_seat_hosts() == {"h1": True}
    assert registry.host_observation("h1")["running_seat_ids"] == ["core_a"]
    host.answer = None  # the agent did not answer: "cannot tell", the last observation ages out on its own
    assert host.observe_seat_hosts() == {"h1": False}
    assert registry.host_observation("h1")["running_seat_ids"] == ["core_a"]
    assert published == []
    host.answer = {"running_seat_ids": []}  # core_a died: the seats' rosters drop it now
    assert host.observe_seat_hosts() == {"h1": True}
    assert published == ["seat_host_observation"]
    assert lost == ["core_a"]  # what it was delivered and never finished fails now (worker lost)


def test_a_retired_seats_leftovers_fail_and_a_gone_seats_delivered_ones_fail_at_once(monkeypatch) -> None:
    from motet.core.distributed.seats import registry_hooks

    calls: list = []
    monkeypatch.setattr("motet.core.distributed.command_reclaim.fail_delivered_commands",
                        lambda seat_id, **_k: calls.append(("delivered", seat_id)) or [])
    monkeypatch.setattr("motet.core.distributed.command_reclaim.fail_worker_commands",
                        lambda seat_id, **_k: calls.append(("all", seat_id)) or {})
    registry_hooks._fail_lost_commands({"core_b", "core_a"}, delivered_only=True)
    registry_hooks._fail_lost_commands(["core_c"], delivered_only=False)
    assert calls == [("delivered", "core_a"), ("delivered", "core_b"), ("all", "core_c")]

    def _boom(seat_id, **_k):
        raise ConnectionError("down")

    monkeypatch.setattr("motet.core.distributed.command_reclaim.fail_worker_commands", _boom)
    registry_hooks._fail_lost_commands(["core_d"], delivered_only=False)  # logged, the reconcile goes on


# --- every write is a compare-and-swap -------------------------------------------


class _RacingStore(MemorySeatStore):
    """A store that runs a competing write just before one of its own compare-and-swaps."""

    def __init__(self) -> None:
        super().__init__()
        self.before_cas: list = []  # callables run once, in order, before the next cas/cad
        self.conflicts = 0

    def _race(self) -> None:
        if self.before_cas:
            self.before_cas.pop(0)()

    def cas(self, key, expected, value, ttl_seconds=None):
        self._race()
        ok = super().cas(key, expected, value, ttl_seconds)
        self.conflicts += 0 if ok else 1
        return ok

    def extend_lease(self, key, token_hash, now, until):
        self._race()
        live = super().extend_lease(key, token_hash, now, until)
        self.conflicts += 0 if live else 1
        return live

    def cad(self, key, expected):
        self._race()
        ok = super().cad(key, expected)
        self.conflicts += 0 if ok else 1
        return ok


def test_a_lease_slide_landing_after_a_stop_never_brings_the_record_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_SEAT_LEASE_IDLE_TTL_SECONDS", "3600")
    store = _RacingStore()
    registry = SeatRegistry(store)
    now = [1000.0]
    monkeypatch.setattr(sr.time, "time", lambda: now[0])
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="h1")
    token = registry.issue_lease("core_w1")
    now[0] = 1000.0 + 2000.0  # past half the idle window: the verify wants to slide
    # The platform terminates the seat between the verify's read and its slide.
    store.before_cas.append(lambda: registry.record_discard("core_w1"))
    assert registry.verify_lease(token) is None
    assert registry.get("core_w1") is None
    assert store.conflicts == 1


def test_a_lease_slide_changes_the_expiry_alone_and_never_past_the_hard_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """The slide is one narrow write: a claim landing first keeps its tenant, and the cap holds."""
    monkeypatch.setenv("MOTET_SEAT_LEASE_IDLE_TTL_SECONDS", "3600")
    monkeypatch.setenv("MOTET_SEAT_LEASE_HARD_TTL_SECONDS", "5000")
    store = _RacingStore()
    registry = SeatRegistry(store)
    now = [1000.0]
    monkeypatch.setattr(sr.time, "time", lambda: now[0])
    registry.record_start("core_w1", role="worker", tenant_id="", host_id="h1")
    token = registry.issue_lease("core_w1")
    hard = registry.get("core_w1").lease_hard_expires_at
    now[0] += 2000.0  # half the idle window gone: the check slides, to past the hard cap
    store.before_cas.append(lambda: registry.set_tenant("core_w1", "acme"))
    assert registry.verify_lease(token) is not None
    record = registry.get("core_w1")
    assert record.tenant_id == "acme" and record.lease_expires_at == hard == 6000.0


def test_the_lease_script_slides_only_the_expiry() -> None:
    import json

    record = {"seat_id": "s", "state": "running", "lease_hash": "h", "link": {"lease_expires_at": 5},
              "lease_expires_at": 1100.0, "lease_hard_expires_at": 1500.0, "fields": {"lease_expires_at": "x"}}
    raw = json.dumps(record)
    assert sr.extend_lease_locally(raw, "other", 1000.0, 1400.0) == (False, None)
    live, slid = sr.extend_lease_locally(raw, "h", 1000.0, 1600.0)
    assert live and json.loads(slid) == {**record, "lease_expires_at": 1500.0}
    assert sr.extend_lease_locally(raw, "h", 1200.0, 1600.0) == (False, None)  # lapsed


def test_a_competing_write_is_reapplied_over_the_fresh_record(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _RacingStore()
    registry = SeatRegistry(store)
    registry.record_start("core_w1", role="worker", tenant_id="", host_id="h1")
    generation = registry.get("core_w1").generation
    # A claim lands between touch's read and its write: both changes survive.
    store.before_cas.append(lambda: registry.set_tenant("core_w1", "acme"))
    assert registry.touch("core_w1") == generation + 1
    record = registry.get("core_w1")
    assert (record.tenant_id, record.generation) == ("acme", generation + 1)
    assert store.conflicts == 1
    assert "core_w1" in store.smembers(sr._key("tenant", "acme"))
    assert "core_w1" not in store.smembers(sr._key("tenant", "-"))


def test_a_stop_never_deletes_the_record_a_restart_replaced() -> None:
    store = _RacingStore()
    registry = SeatRegistry(store)
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="h1")
    # The seat restarts between the stop's read and its delete: the stop retries, sees the new run, and stops that
    # (a stop is what the caller asked for); what it never does is delete a record it did not read.
    store.before_cas.append(lambda: registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="h1"))
    registry.record_discard("core_w1")
    assert store.conflicts == 1
    assert registry.get("core_w1") is None
    assert "core_w1" not in store.smembers(sr._key("all"))


def test_a_write_that_keeps_losing_the_race_is_a_conflict() -> None:
    store = _RacingStore()
    registry = SeatRegistry(store)
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="h1")

    def competing_touch() -> None:  # a write straight to the store: no compare, no race hook of its own
        import json

        raw, record = registry._load("core_w1")
        record.generation += 1
        MemorySeatStore.set(store, sr._key("rec", "core_w1"), json.dumps(sr.asdict(record)))

    store.before_cas.extend([competing_touch] * sr.CAS_ATTEMPTS)
    with pytest.raises(SeatRegistryConflict):
        registry.set_link("core_w1", {"host": "10.0.0.1", "port": 1})
    assert registry.get("core_w1").link is None


def test_a_restore_never_overwrites_a_live_record() -> None:
    registry = SeatRegistry(MemorySeatStore())
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="h1")
    from dataclasses import replace

    stale = replace(registry.get("core_w1"), snapshot_id="old-version")
    restored = registry.restore_hibernated(stale)
    assert restored.state == sr.STATE_RUNNING and restored.snapshot_id == ""
    registry.record_discard("core_w1")
    assert registry.restore_hibernated(stale).state == sr.STATE_HIBERNATED


def test_the_lease_script_on_valkey_moves_only_the_records_own_expiry() -> None:
    """The Lua script itself, where a Valkey answers (the unit job's): a lookalike nested field stays as it was."""
    import json
    import os
    from dataclasses import asdict

    import redis

    client = redis.Redis.from_url(os.environ.get("MOTET_REDIS_URL") or "redis://localhost:6379/15", decode_responses=True,
                                  socket_connect_timeout=1)
    try:
        client.ping()
    except redis.ConnectionError:
        pytest.skip("no Valkey to run the script on")
    store = sr.RedisSeatStore.__new__(sr.RedisSeatStore)
    store._client = lambda: client
    rec = sr.SeatRecord(seat_id="s", role="worker", tenant_id="acme", host_id="h1", link={"lease_expires_at": 5},
                        lease_hash="ab12", lease_expires_at=1100.5, lease_hard_expires_at=1500.5,
                        fields={"lease_expires_at": "x"})
    key = "test:seat_registry:lease_script"
    client.set(key, json.dumps(asdict(rec)))
    try:
        assert not store.extend_lease(key, "cd34", 1000.0, 1400.0)
        assert store.extend_lease(key, "ab12", 1000.0, 1400.25)
        assert json.loads(client.get(key)) == {**asdict(rec), "lease_expires_at": 1400.25}
        assert store.extend_lease(key, "ab12", 1000.0, 9999.0) and json.loads(client.get(key))["lease_expires_at"] == 1500.5
        assert not store.extend_lease(key, "ab12", 1600.0, 9999.0)
    finally:
        client.delete(key)


def test_a_seat_that_ends_without_a_release_keeps_its_record_when_its_state_is_a_volume(registry: SeatRegistry) -> None:
    from motet.core.distributed.seats.registry import SeatHost

    registry.upsert_host(SeatHost(host_id="h1", agent_url="http://a:9400"))
    registry.record_start("workspace_1", role="workspace", tenant_id="acme", host_id="h1", fields={"volume_id": "ws-1"})
    registry.record_start("valkey_acme", role="valkey", tenant_id="acme", host_id="h1", fields={"volume_id": "valkey_acme"})
    registry.record_start("core_w", role="worker", tenant_id="acme", host_id="h1")
    assert registry.lose_host("h1")["retired"] == ["core_w", "valkey_acme", "workspace_1"]
    for seat_id in ("workspace_1", "valkey_acme"):
        record = registry.get(seat_id)
        assert (record.state, record.host_id, record.lease_hash) == ("stopped", "h1", "")
    assert registry.get("core_w") is None
