"""
Motet - Seat usage metering tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    The seat registry appends a usage entry to the run's tenant's stream
    when a run opens (a start, a blank's claim, a reservation the reconcile
    promotes) and when it closes (hibernated, terminated, claimed,
    restarted, orphaned); a reservation that never ran and a hibernated
    record that is retired append nothing; a blank no tenant has claimed
    runs under the platform. ``close_lost_runs`` closes open runs no stop
    reached and leaves the seat's current run open. The Firecracker hooks
    carry the host's size, memory and warm flag into the start entry.

Dependencies:
    - pytest
    - motet.core.distributed.seats.registry / usage
    - motet.core.cost.seat_usage_record

Usage:
    pytest tests/unit/distributed/test_seat_usage.py -q

Notes:
    - The registry's memory store keeps appended entries in ``streams``.
    - ``_Conn`` answers the open-run query and records the closing updates;
      the SQL itself is covered by the Docker integration test.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Dict, List

from motet.core.cost import seat_usage_record as sur
from motet.core.distributed.seats import usage
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry


def _entries(registry: SeatRegistry, tenant: str) -> List[Dict[str, str]]:
    """The platform's one usage stream, filtered to the runs metered to ``tenant``."""
    return [e for e in registry.store.streams.get(usage.usage_stream_key(), []) if e.get("tenant_id") == tenant]


def _kinds(registry: SeatRegistry, tenant: str) -> List[str]:
    return [e.get("stop") or f"start:{e.get('wake', '')}" for e in _entries(registry, tenant)]


def _past_grace(registry: SeatRegistry, seat_id: str) -> None:
    """Age a record past the reconcile's grace (``_put`` would stamp it now)."""
    record = registry.get(seat_id)
    record.updated_at -= registry.RECONCILE_GRACE_SECONDS + 1
    registry.store.set(f"motet:seats:rec:{seat_id}", json.dumps(asdict(record)))


def test_a_run_opens_at_the_start_and_closes_at_the_stop() -> None:
    registry = SeatRegistry(MemorySeatStore())
    record = registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="fc-host-1",
                                   size_class="large", mem_mib=2048, wake=usage.WAKE_WARM, wake_seconds=1.6449)
    registry.record_release("core_w1", "hibernated", snapshot_id="tenant-acme-1791400000")
    start, stop = _entries(registry, "acme")
    assert start == {"seat_id": "core_w1", "tenant_id": "acme", "role": "worker", "host_id": "fc-host-1",
                     "size_class": "large", "mem_mib": "2048", "package": "",
                     "started_at": repr(record.run_started_at), "wake": "warm", "wake_seconds": "1.645"}
    assert stop["started_at"] == start["started_at"] and stop["stop"] == "hibernated"
    assert float(stop["stopped_at"]) >= record.run_started_at
    # Retiring the hibernated record is not a run ending.
    registry.record_discard("core_w1")
    assert len(_entries(registry, "acme")) == 2


def test_every_run_is_on_the_platforms_one_stream_naming_its_tenant() -> None:
    """A tenant Valkey's too: its stop is recorded once it sleeps, and the stream never waits on a tenant's Valkey."""
    registry = SeatRegistry(MemorySeatStore())
    registry.record_start("valkey_ab12", role="valkey", tenant_id="acme", host_id="fc-host-1", size_class="small")
    registry.record_start("core_g1", role="worker", tenant_id="globex", host_id="fc-host-2")
    registry.record_release("valkey_ab12", "hibernated", snapshot_id="valkey-valkey_ab12-1")
    assert list(registry.store.streams) == ["platform:seats:usage:platform"]
    assert _kinds(registry, "acme") == ["start:", "hibernated"] and _kinds(registry, "globex") == ["start:"]


def test_a_reservation_that_never_ran_appends_nothing_and_a_promoted_one_opens_a_run() -> None:
    registry = SeatRegistry(MemorySeatStore())
    registry.reserve("core_w1", role="worker", tenant_id="acme", host_id="fc-host-1")
    registry.record_discard("core_w1")
    assert _entries(registry, "acme") == []
    registry.reserve("core_w2", role="worker", tenant_id="acme", host_id="fc-host-1")
    _past_grace(registry, "core_w2")
    report = registry.reconcile("fc-host-1", ["core_w2"], act=True)
    assert report["starting_promoted"] == ["core_w2"] and _kinds(registry, "acme") == ["start:"]


def test_a_blank_runs_under_the_platform_until_a_tenant_claims_it() -> None:
    registry = SeatRegistry(MemorySeatStore())
    registry.record_start("core_blank", role="worker", tenant_id="", host_id="fc-host-1", wake=usage.WAKE_COLD)
    assert registry.get("core_blank").wake == "cold"  # the record says how its run began, too
    registry.set_tenant("core_blank", "Acme")
    assert registry.get("core_blank").wake == "claim"
    registry.record_discard("core_blank")
    (blank_start, claimed) = _entries(registry, "platform")
    assert (blank_start["tenant_id"], blank_start["wake"], claimed["stop"]) == ("platform", "cold", "claimed")
    acme_start, terminated = _entries(registry, "acme")
    assert acme_start["wake"] == "claim" and acme_start["started_at"] == claimed["stopped_at"]
    assert terminated["stop"] == "terminated" and terminated["started_at"] == acme_start["started_at"]


def test_a_restart_closes_the_open_run_and_the_reconcile_closes_what_a_host_lost() -> None:
    registry = SeatRegistry(MemorySeatStore())
    registry.record_start("core_mgr", role="manager", tenant_id="acme", host_id="fc-host-1")
    registry.record_start("core_mgr", role="manager", tenant_id="acme", host_id="fc-host-1")
    assert _kinds(registry, "acme") == ["start:", "restarted", "start:"]
    _past_grace(registry, "core_mgr")
    registry.reconcile("fc-host-1", [], act=True)  # the host no longer runs it
    assert _kinds(registry, "acme")[-1] == "orphaned"
    registry.record_start("core_w", role="worker", tenant_id="acme", host_id="fc-host-1")
    from motet.core.distributed.seats.registry import SeatHost

    registry.upsert_host(SeatHost(host_id="fc-host-1", agent_url="http://a:9400"))
    registry.lose_host("fc-host-1")
    assert _kinds(registry, "acme")[-1] == "orphaned"


def test_an_append_that_fails_never_fails_the_seat() -> None:
    class _Broken(MemorySeatStore):
        def xadd(self, key: str, fields: Dict[str, str], maxlen: int) -> None:
            raise RuntimeError("valkey down")

    registry = SeatRegistry(_Broken())
    registry.record_start("core_w1", role="worker", tenant_id="acme", host_id="fc-host-1")
    assert registry.record_discard("core_w1") == [] and registry.get("core_w1") is None


def test_the_firecracker_hook_records_what_the_host_restored(monkeypatch) -> None:
    from motet.core.distributed.seats.registry_hooks import SeatRegistryHooks

    registry = SeatRegistry(MemorySeatStore())

    class _Backend(SeatRegistryHooks):
        registry_host_id = "fc-host-1"
        registry_agent_url = "http://a:9400"

        def _registry(self) -> SeatRegistry:
            return registry

    result = {"success": True, "snapshot_id": "tenant-acme-1791400000", "size_class": "large", "mem_mib": 2048,
              "warm": True, "wake_seconds": 1.23}
    _Backend()._registry_start("core_w1", result, role="worker", tenant_id="acme", slots=4)
    _Backend()._registry_start("core_mgr", {**result, "warm": False, "mem_mib": 1024}, role="manager",
                               tenant_id="acme", size_class="m1024")
    worker, manager = _entries(registry, "acme")
    assert (worker["size_class"], worker["mem_mib"], worker["wake"], worker["wake_seconds"]) == ("large", "2048", "warm", "1.23")
    assert (manager["size_class"], manager["mem_mib"], manager["wake"]) == ("m1024", "1024", "cold")
    assert registry.get("core_w1").size_class == "large"


class _Conn:
    def __init__(self, open_runs: List[tuple]) -> None:
        self.open_runs = open_runs
        self.updates: List[tuple] = []
        self.queries: List[tuple] = []

    @contextmanager
    def transaction(self):
        yield

    @contextmanager
    def cursor(self):
        conn = self

        class _Cur:
            def execute(self, sql: str, params: Any = None) -> None:
                conn.queries.append((sql, params))

            def fetchall(self) -> List[tuple]:
                return conn.open_runs

            def executemany(self, sql: str, rows: List[tuple]) -> None:
                conn.updates.extend(rows)

        yield _Cur()

    def __enter__(self) -> "_Conn":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


def _at(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def test_the_reconcile_closes_runs_no_stop_reached_and_keeps_the_current_one() -> None:
    registry = SeatRegistry(MemorySeatStore())
    current = registry.record_start("core_live", role="worker", tenant_id="acme", host_id="fc-host-1")
    newer = registry.record_start("core_again", role="worker", tenant_id="acme", host_id="fc-host-1")
    slept = registry.record_start("core_slept", role="manager", tenant_id="acme", host_id="fc-host-1")
    registry.record_release("core_slept", "hibernated", snapshot_id="manager-acme-1791400000")
    slept = registry.get("core_slept")
    now = newer.run_started_at + 600
    conn = _Conn([
        ("core_live", _at(current.run_started_at)),        # the seat's current run: stays open
        ("core_again", _at(newer.run_started_at - 300)),   # an older run of a seat that started again
        ("core_slept", _at(slept.run_started_at)),         # hibernated; its stop entry not yet ingested
        ("core_gone", _at(now - 3600)),                    # Valkey lost the record
    ])
    report = sur.close_lost_runs(registry, connect=lambda *a, **k: conn, url="postgresql://x", now=now)
    assert report["open"] == 4
    closed = {seat: (stop, at.timestamp()) for at, stop, seat, _ in conn.updates}
    assert set(closed) == {"core_again", "core_slept", "core_gone"}
    # A stop time is a datetime: microseconds, not the float's last bits.
    assert closed["core_again"][0] == "orphaned" and abs(closed["core_again"][1] - newer.run_started_at) < 1e-3
    assert closed["core_slept"][0] == "hibernated" and abs(closed["core_slept"][1] - slept.updated_at) < 1e-3
    assert closed["core_gone"][0] == "orphaned" and abs(closed["core_gone"][1] - now) < 1e-3
    (sql, (cutoff, _limit)) = conn.queries[0]
    assert "stopped_at IS NULL" in sql and cutoff == _at(now - sur.OPEN_GRACE_SECONDS)


def test_a_usage_entry_without_a_seat_tenant_or_start_is_not_a_row() -> None:
    assert sur.row_from_usage_event("1-0", {"tenant_id": "acme", "started_at": "1"}) is None
    assert sur.row_from_usage_event("1-0", {"seat_id": "s", "started_at": "1"}) is None
    assert sur.row_from_usage_event("1-0", {"seat_id": "s", "tenant_id": "acme", "started_at": "x"}) is None
    row = sur.row_from_usage_event("1-0", {"seat_id": "s", "tenant_id": "acme", "started_at": "1791400000.5",
                                           "mem_mib": "bad"})
    assert row["mem_mib"] == 0 and row["stopped_at"] is None and row["wake_seconds"] is None
    assert row["package"] == "" and row["peak_mib"] is None and row["oom_kills"] is None and row["quiesce_mib"] is None


def test_a_run_names_its_package_and_its_stop_carries_what_it_used() -> None:
    registry = SeatRegistry(MemorySeatStore())
    registry.record_start("bundle_ab", role="bundle", tenant_id="acme", host_id="fc-host-1", size_class="medium",
                          mem_mib=1024, fields={"bundle_id": "acme-crm"})
    registry.record_start("mcp_cd", role="mcp_server", tenant_id="acme", host_id="fc-host-1", service_id="deepwiki")
    registry.record_release("bundle_ab", "hibernated", snapshot_id="bundle-bundle_ab-1791400000",
                            usage={"peak_mib": 610, "oom_kills": 1, "quiesce_mib": 700})
    registry.record_discard("mcp_cd", usage={})
    entries = _entries(registry, "acme")
    by_seat = {(e["seat_id"], e.get("stop", "")): e for e in entries}
    assert by_seat[("bundle_ab", "")]["package"] == "acme-crm"
    assert by_seat[("mcp_cd", "")]["package"] == "deepwiki"
    stop = by_seat[("bundle_ab", "hibernated")]
    assert (stop["package"], stop["peak_mib"], stop["oom_kills"], stop["quiesce_mib"]) == ("acme-crm", "610", "1", "700")
    assert "peak_mib" not in by_seat[("mcp_cd", "terminated")]
    row = sur.row_from_usage_event("1-0", stop)
    assert (row["package"], row["peak_mib"], row["oom_kills"], row["quiesce_mib"]) == ("acme-crm", 610, 1, 700)


def test_run_usage_reads_the_hosts_hibernate_answer() -> None:
    answer = {"guest_mem_mib": {"memtotal": 1990, "memavailable": 1200, "peak": 640}, "oom_kills": 2}
    assert usage.run_usage(answer) == {"peak_mib": 640, "oom_kills": 2, "quiesce_mib": 790}
    assert usage.run_usage({"success": True}) == {}
    assert usage.run_usage({"guest_mem_mib": {"peak": "x"}, "oom_kills": -1}) == {}


def test_the_hook_records_a_releases_usage_on_the_stop_entry() -> None:
    from motet.core.distributed.seats.registry_hooks import SeatRegistryHooks

    registry = SeatRegistry(MemorySeatStore())

    class _Backend(SeatRegistryHooks):
        registry_host_id = "fc-host-1"
        registry_agent_url = "http://a:9400"

        def _registry(self) -> SeatRegistry:
            return registry

    registry.record_start("bundle_ab", role="bundle", tenant_id="acme", host_id="fc-host-1", fields={"bundle_id": "acme-crm"})
    answer = {"success": True, "snapshot_id": "bundle-bundle_ab-1791400000", "oom_kills": 0,
              "guest_mem_mib": {"memtotal": 1024, "memavailable": 400, "peak": 512}}
    _Backend()._settle_release("bundle_ab", answer, "hibernated")
    stop = _entries(registry, "acme")[-1]
    assert (stop["stop"], stop["peak_mib"], stop["oom_kills"], stop["quiesce_mib"]) == ("hibernated", "512", "0", "624")


def test_seat_packages_reads_time_and_peak_per_package() -> None:
    conn = _Conn([("acme", "bundle", "acme-crm", 7200.0, 7200.0 * 1024, 3, 610, 1, 2, "medium")])
    with conn.cursor() as cur:
        out = sur.seat_packages(cur, ["acme"], _at(1791400000), _at(1791486400))
    assert out == [{"tenant_id": "acme", "role": "bundle", "package": "acme-crm", "size_class": "medium",
                    "seat_hours": 2.0, "seat_gib_hours": 2.0, "runs": 3, "measured_runs": 2, "peak_mib": 610,
                    "oom_kills": 1}]
    sql, params = conn.queries[-1]
    assert "package <> ''" in sql and params["tenants"] == ["acme"]
