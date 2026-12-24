"""
Motet - Seat snapshot inventory tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-20

Description:
    ``catalog.seat_snapshots`` beside the live registry: a hibernate records
    its version with the seat's identity; the reconcile's sync adds copies a
    shelf or the bucket holds, marks gone what an answering host or the
    bucket no longer has, marks pushed versions and deletes gone rows past
    the retention; after Valkey loses the hibernated records, the rebuild
    writes one for the newest live version of each alias, on a host that
    holds it or, for a version only the bucket has, on an active host, with
    its volume's latest seal generations, which every change sets on the
    volume's live rows.

Dependencies:
    - pytest; the unit tests' autouse in-memory records (``seat_snapshots``)
    - motet.core.distributed.seats.registry / snapshot_record

Usage:
    pytest tests/unit/distributed/test_seat_snapshot_inventory.py -q

Notes:
    - Snapshot ids follow the hosts' ``{alias}-{unix_ts}`` naming.
"""

from __future__ import annotations

import time
from typing import Any, Dict

import pytest

from motet.core.distributed.seats import snapshot_record as sr
from motet.core.distributed.seats.registry import MemorySeatStore, SeatHost, SeatRegistry
from tests.fixtures.memory_redis import MemoryRedis

NOW = 1_791_400_000.0


@pytest.fixture
def inventory(memory_records: Dict[str, Any]) -> Any:
    return memory_records["seat_snapshots"]


def _registry() -> SeatRegistry:
    registry = SeatRegistry(MemorySeatStore())
    registry.upsert_host(SeatHost(host_id="fc-host-1", agent_url="http://a:9400"))
    registry.upsert_host(SeatHost(host_id="dev-ovh-seat-2", agent_url="http://10.99.0.2:9400"))
    return registry


def _hibernate(registry: SeatRegistry, seat_id: str, *, role: str, tenant: str, host: str, snapshot: str, **kw: Any) -> None:
    registry.record_start(seat_id, role=role, tenant_id=tenant, host_id=host, size_class="small", **kw)
    registry.record_release(seat_id, "hibernated", snapshot_id=snapshot)


def _snap(snapshot_id: str, tenant: str, kind: str = "tenant", **kw: Any) -> Dict[str, Any]:
    alias = snapshot_id.rsplit("-", 1)[0]
    return {"snapshot_id": snapshot_id, "alias": alias, "kind": kind, "tenant_id": tenant, "created_at": NOW, **kw}


def test_a_hibernate_records_its_version_with_the_seats_identity(inventory: Any) -> None:
    registry = _registry()
    _hibernate(registry, "mcp_x", role="mcp_server", tenant="acme", host="dev-ovh-seat-2",
               snapshot="mcp-server-weather-i-0123456789-1791399000", owner="core_w1",
               service_id="weather", instance_key="weather:shared")
    [row] = inventory.list(live=True)
    assert (row.snapshot_id, row.host_id, row.alias, row.tenant_id, row.role) == (
        "mcp-server-weather-i-0123456789-1791399000", "dev-ovh-seat-2", "mcp-server-weather-i-0123456789", "acme", "mcp_server")
    assert (row.seat_id, row.owner, row.service_id, row.instance_key, row.size_class) == (
        "mcp_x", "core_w1", "weather", "weather:shared", "small")
    assert row.created_at == 1791399000.0 and row.pushed_at is None
    # A terminate records nothing.
    registry.record_start("core_w2", role="worker", tenant_id="acme", host_id="fc-host-1")
    registry.record_discard("core_w2")
    assert len(inventory.list(live=None)) == 1


def test_warm_snapshots_leave_out_goldens_and_the_observation_cache_leaves_out_the_list() -> None:
    shelf = {"snapshots": [_snap("tenant-acme-1791399000", "acme", size_bytes=10), {"snapshot_id": "blank-1", "tenant_id": ""}]}
    assert [s["snapshot_id"] for s in sr.warm_snapshots(shelf)] == ["tenant-acme-1791399000"]
    registry = _registry()
    stored = registry.record_observation("fc-host-1", {"running_seat_ids": [], "warm_snapshots": sr.warm_snapshots(shelf)})
    assert "warm_snapshots" not in stored and "warm_snapshots" not in registry.host_observation("fc-host-1")


def test_the_sync_follows_the_answering_shelves_and_the_bucket(inventory: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    registry = _registry()
    _hibernate(registry, "core_w1", role="worker", tenant="acme", host="fc-host-1", snapshot="tenant-acme-1791399000")
    _hibernate(registry, "media_wb", role="media", tenant="wb", host="dev-ovh-seat-2", snapshot="media-media_wb-1791399100")
    # A version on a shelf the registry does not know (Valkey lost it), and one only the bucket has.
    shelves = {
        "fc-host-1": [_snap("tenant-acme-1791399000", "acme", pushed=True, size_bytes=337_000_000),
                      _snap("tenant-globex-1791399200", "globex", size_bytes=300_000_000)],
        # dev-ovh-seat-2 answered and no longer has media-media_wb.
        "dev-ovh-seat-2": [],
    }
    manifests = {"tenant-acme-1791399000": "runtime/shelf/tenant-acme/tenant-acme-1791399000/manifest.json",
                 "tenant-initech-1791398000": "runtime/shelf/tenant-initech/tenant-initech-1791398000/manifest.json"}
    monkeypatch.setattr(sr, "_manifest_row", lambda sid, key, now: sr._row_from_shelf(
        sr.BUCKET, _snap(sid, sid.split("-")[1], pushed=True), None, now))
    report = sr.sync_inventory(shelves, registry=registry, bucket=manifests, now=NOW)
    assert sorted(report["added"]) == ["bucket:tenant-acme-1791399000", "bucket:tenant-initech-1791398000",
                                       "fc-host-1:tenant-globex-1791399200"]
    assert report["gone"] == ["dev-ovh-seat-2:media-media_wb-1791399100"]
    live = {(r.snapshot_id, r.host_id): r for r in inventory.list(live=True)}
    globex = live[("tenant-globex-1791399200", "fc-host-1")]
    assert (globex.role, globex.seat_id, globex.size_bytes) == ("worker", "", 300_000_000)
    acme = live[("tenant-acme-1791399000", "fc-host-1")]
    assert acme.pushed_at == NOW and acme.size_bytes == 337_000_000 and acme.seat_id == "core_w1"
    # The bucket drops a version: its bucket copy goes; a host that does not answer is left alone.
    report = sr.sync_inventory({"fc-host-1": shelves["fc-host-1"]}, registry=registry,
                               bucket={"tenant-acme-1791399000": manifests["tenant-acme-1791399000"]}, now=NOW + 60)
    assert report["gone"] == ["bucket:tenant-initech-1791398000"]
    # Gone rows past the retention are deleted.
    report = sr.sync_inventory({}, registry=registry, bucket=None, list_bucket=False, now=NOW + sr.retention_seconds() + 120)
    assert report["purged"] == 2 and not inventory.list(live=False)


def test_after_valkey_loses_them_the_hibernated_records_come_back_from_the_inventory(inventory: Any) -> None:
    registry = _registry()
    _hibernate(registry, "core_w_old", role="worker", tenant="acme", host="fc-host-1", snapshot="tenant-acme-1791399000")
    _hibernate(registry, "core_w_new", role="worker", tenant="acme", host="dev-ovh-seat-2", snapshot="tenant-acme-1791399500")
    # A version of a role this build starts no seat of (written by an older build): never restored.
    _hibernate(registry, "manager_acme", role="manager", tenant="acme", host="fc-host-1", snapshot="manager-acme-1791399400")
    # A version only the bucket has (its host was rebuilt).
    inventory.put(sr.SeatSnapshotRow(snapshot_id="tenant-initech-1791398000", host_id=sr.BUCKET, alias="tenant-initech",
                                     tenant_id="initech", role="worker", created_at=1791398000.0, pushed_at=NOW))
    # Valkey is rebuilt: the hosts come back (their own rebuild), the seat records do not.
    fresh = SeatRegistry(MemorySeatStore())
    for host in registry.list_hosts():
        fresh.upsert_host(host)
    redis = MemoryRedis()
    report = sr.rebuild_hibernated(redis, fresh, inventory, force=True)
    assert sorted(report["restored"]) == ["tenant-acme-1791399500", "tenant-initech-1791398000"]
    worker = fresh.get("core_w_new")
    assert (worker.state, worker.host_id, worker.snapshot_id, worker.tenant_id) == (
        "hibernated", "dev-ovh-seat-2", "tenant-acme-1791399500", "acme")
    assert fresh.get("core_w_old") is None  # only the newest version of an alias
    assert fresh.get("manager_acme") is None
    initech = [r for r in fresh.list(tenant_id="initech")]
    assert len(initech) == 1 and initech[0].snapshot_pushed and initech[0].host_id == "dev-ovh-seat-2"
    # Once per lost sentinel; a second rebuild finds every alias recorded.
    assert sr.rebuild_hibernated(redis, fresh, inventory) == {"status": "current"}
    assert sr.rebuild_hibernated(redis, fresh, inventory, force=True)["restored"] == []


def test_a_rebuilt_registry_expects_the_volume_generation_the_bucket_holds(inventory: Any) -> None:
    """dev-ovh restore drill 2026-12-19 (G542): the row was written at hibernate, before the release's push and the
    host's confirm raised the volume's generation, so every rebuilt tenant Valkey expected a copy one upload old."""
    from motet.core.distributed.seats import shelf_keys as sk

    registry = _registry()
    sk.confirm_volume_seal(registry, "vk-acme", 37)
    sk.note_volume_push(registry, "vk-acme", "queued", 38)
    registry.record_start("valkey_acme", role="valkey", tenant_id="acme", host_id="fc-host-1",
                          fields={"volume_id": "vk-acme"})
    sk.confirm_volume_seal(registry, "vk-acme", 38, seat_id="valkey_acme")
    registry.record_release("valkey_acme", "hibernated", snapshot_id="valkey-valkey_acme-1791399000")
    # The release's push makes 39 pending, then a host's observation confirms it (no seat named).
    sk.note_volume_push(registry, "vk-acme", "queued", 39, seat_id="valkey_acme")
    sk.confirm_volume_seal(registry, "vk-acme", 39)
    [row] = inventory.list(live=True)
    assert sr.seal_order(row.fields[sr.VOLUME_SEAL_FIELD]) == (39, 0)
    # The bucket's copy is added later from a record whose copy of the generations is older: the rebuild takes the
    # volume's latest across its rows.
    inventory.put(sr.SeatSnapshotRow(snapshot_id="valkey-valkey_acme-1791399000", host_id=sr.BUCKET,
                                     alias="valkey-valkey_acme", tenant_id="acme", role="valkey", seat_id="valkey_acme",
                                     fields={"volume_id": "vk-acme", sr.VOLUME_SEAL_FIELD: sk.volume_seal_field(37, 38)},
                                     created_at=1791399000.0, pushed_at=NOW))
    fresh = SeatRegistry(MemorySeatStore())
    for host in registry.list_hosts():
        fresh.upsert_host(host)
    sr.rebuild_hibernated(MemoryRedis(), fresh, inventory, force=True)
    assert sk.volume_seal_state(fresh, "vk-acme", fresh.get("valkey_acme")) == (39, 0)


def test_an_earlier_generation_never_lowers_a_rows_copy(inventory: Any) -> None:
    inventory.put(sr.SeatSnapshotRow(snapshot_id="valkey-valkey_acme-1791399000", host_id="fc-host-1",
                                     alias="valkey-valkey_acme", tenant_id="acme", role="valkey", seat_id="valkey_acme",
                                     fields={"volume_id": "vk-acme", sr.VOLUME_SEAL_FIELD: '{"gen":5}'},
                                     created_at=1791399000.0))
    assert sr.record_volume_seal("vk-acme", '{"gen":4,"pending":6}') == 0
    assert sr.record_volume_seal("vk-acme", '{"gen":5,"pending":6}') == 1
    assert sr.record_volume_seal("vk-other", '{"gen":9}') == 0
    [row] = inventory.list(live=True)
    assert sr.seal_order(row.fields[sr.VOLUME_SEAL_FIELD]) == (5, 6)
    assert sr.seal_order("not json") < sr.seal_order(None) == (0, 0)


def test_the_rebuild_skips_a_lost_hosts_copy_and_a_row_it_cannot_wake(inventory: Any) -> None:
    registry = _registry()
    registry.lose_host("dev-ovh-seat-2")
    inventory.put(sr.SeatSnapshotRow(snapshot_id="tenant-acme-1791399500", host_id="dev-ovh-seat-2", alias="tenant-acme",
                                     tenant_id="acme", role="worker", seat_id="core_w", created_at=1791399500.0))
    inventory.put(sr.SeatSnapshotRow(snapshot_id="mcp-server-x-i-1-1791399000", host_id="fc-host-1",
                                     alias="mcp-server-x-i-1", tenant_id="acme", role="mcp_server", created_at=1791399000.0))
    report = sr.rebuild_hibernated(MemoryRedis(), registry, inventory, force=True)
    assert report["restored"] == [] and report["skipped"] == ["mcp-server-x-i-1-1791399000"]


def test_of_two_copies_the_rebuild_takes_the_one_with_the_seats_identity(inventory: Any) -> None:
    """dev-ovh 2026-10-07: a bundle version pulled onto a second host was rebuilt there, not where its seat ran."""
    registry = _registry()
    sid = "bundle-bundle_1-1791399000"
    inventory.put(sr.SeatSnapshotRow(snapshot_id=sid, host_id="dev-ovh-seat-2", alias="bundle-bundle_1", tenant_id="acme",
                                     role="bundle", created_at=1791399000.0))
    inventory.put(sr.SeatSnapshotRow(snapshot_id=sid, host_id="fc-host-1", alias="bundle-bundle_1", tenant_id="acme",
                                     role="bundle", seat_id="bundle_1", created_at=1791399000.0))
    sr.rebuild_hibernated(MemoryRedis(), registry, inventory, force=True)
    assert registry.get("bundle_1").host_id == "fc-host-1"


def test_a_record_whose_version_a_host_collected_is_retired_once_no_shelf_and_not_the_bucket_holds_it(inventory: Any) -> None:
    """A host that drops a version drops the bucket's copy too: the record goes and both rows read gone."""
    registry = _registry()
    gone = "mcp-server-playwright-i-aaaa-1791399000"
    # Collected on its host and in the bucket; pushed, so the per-host reconcile alone would keep it.
    _hibernate(registry, "mcp_gone", role="mcp_server", tenant="acme", host="fc-host-1", service_id="playwright",
               instance_key="playwright:conversation:c1", snapshot=gone)
    # Still on its shelf; only in the bucket (its host lacks it, another may pull it); on a host that did not answer.
    _hibernate(registry, "mcp_here", role="mcp_server", tenant="acme", host="fc-host-1", service_id="playwright",
               instance_key="playwright:conversation:c2", snapshot="mcp-server-playwright-i-bbbb-1791399000")
    _hibernate(registry, "core_bucket", role="worker", tenant="globex", host="fc-host-1", snapshot="tenant-globex-1791399000")
    _hibernate(registry, "core_silent", role="worker", tenant="initech", host="dev-ovh-seat-2", snapshot="tenant-initech-1791399000")
    # A workspace is its volume: never judged by its snapshot.
    _hibernate(registry, "ws_1", role="workspace", tenant="acme", host="fc-host-1", snapshot="workspace-v1-1791399000",
               fields={"volume_id": "v1"})
    registry.mark_snapshots_pushed("fc-host-1", [gone, "tenant-globex-1791399000"])
    shelf = [_snap("mcp-server-playwright-i-bbbb-1791399000", "acme", kind="mcp_server"),
             _snap("workspace-v1-1791399000", "acme", kind="workspace")]
    bucket = {"tenant-globex-1791399000": "runtime/shelf/tenant-globex/tenant-globex-1791399000/manifest.json"}
    for snapshot_id in (gone, "tenant-globex-1791399000"):
        inventory.put(sr.SeatSnapshotRow(snapshot_id=snapshot_id, host_id=sr.BUCKET, alias=snapshot_id.rsplit("-", 1)[0],
                                         tenant_id="acme", role="mcp_server", created_at=NOW))
    assert {r.host_id for r in inventory.list(live=True) if r.snapshot_id == gone} == {"fc-host-1", sr.BUCKET}

    # The catalog follows the shelf and the bucket...
    report = sr.sync_inventory({"fc-host-1": shelf}, registry=registry, bucket=bucket, now=NOW)
    assert {f"bucket:{gone}", f"fc-host-1:{gone}"} <= set(report["gone"])
    assert not [r for r in inventory.list(live=True) if r.snapshot_id == gone]
    # ...and the registry: inside the grace nothing goes, after it only the record nothing can restore.
    shelves = {"fc-host-1": [s["snapshot_id"] for s in shelf if s["kind"] != "workspace"]}
    later = time.time() + 2 * registry.RECONCILE_GRACE_SECONDS
    assert registry.retire_hibernated_without_copy(shelves, bucket) == []
    assert registry.retire_hibernated_without_copy(shelves, bucket, now=later) == ["mcp_gone"]
    assert registry.get("mcp_gone") is None
    assert {r.seat_id for r in registry.list()} == {"mcp_here", "core_bucket", "core_silent", "ws_1"}
    # The rebuild never brings it back: its rows are gone.
    assert gone not in sr._rebuild(registry, inventory)["restored"]
