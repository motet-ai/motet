"""
Motet - Deleting a tenant: unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A delete is refused for the platform, a missing tenant, an active one,
    and one whose published bundles other tenants run. A disabled tenant's
    delete runs its steps in order (final ingest, seats, catalog, vault,
    Valkey), keeps going past a failed seat or Valkey step and reports it,
    and leaves the Keycloak note. The seat step discards every seat,
    running or released (a workspace with its volume, any other with its
    warm snapshot), reports a discard that fails and goes on with the
    rest, leaves the tenant's own Valkey for the last step, and forgets
    only the tenant's snapshots on every host. The bucket step deletes every version the snapshot
    inventory records for the tenant that the bucket still lists (one only
    the bucket holds included), each version's objects with its manifest
    last, and nothing of another tenant's. The Valkey step removes the
    tenant's keys and the platform keys naming it, and nothing of another
    tenant's.

Dependencies:
    - motet.core.tenancy.tenant_purge
    - tests.fixtures.memory_redis.MemoryRedis; the per-test memory records (tests/unit/conftest.py)

Usage:
    pytest tests/unit/core/test_tenant_delete.py -q

Notes:
    - The catalog SQL (``purge_catalog``, ``catalog_inventory``) and the
      vault's ``delete_home`` run against Postgres in
      ``tests/integration/test_tenant_purge_postgres.py``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, Iterable, List

import pytest

from motet.core.tenancy import tenant_purge
from motet.core.tenancy.tenant_purge import TenantDeleteRefused
from tests.fixtures.memory_redis import MemoryRedis


def _tenant(memory_tenant_catalog, tid: str, status: str) -> None:
    memory_tenant_catalog.create_tenant({"id": tid, "name": tid, "status": status, "description": "",
                                         "created_at": "", "updated_at": ""})


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    done: List[str] = []
    inventory = {"service_account_refs": ["sah_1"], "schedule_ids": ["s1"], "installed_bundles": ["sales"],
                 "installs_elsewhere": []}
    monkeypatch.setattr(tenant_purge, "catalog_inventory", lambda tid: dict(inventory))
    monkeypatch.setattr(tenant_purge, "_final_ingest", lambda tid: done.append("ingest") or {"status": "success"})
    monkeypatch.setattr(tenant_purge, "discard_tenant_seats",
                        lambda tid, keep="": done.append("seats") or {"terminated": ["core_1"], "errors": []})
    monkeypatch.setattr(tenant_purge, "forget_vault_copies",
                        lambda tid, ids: done.append(f"vault_forget:{tid}:{','.join(sorted(ids))}") or 0)
    monkeypatch.setattr(tenant_purge, "purge_bucket_snapshots",
                        lambda tid: done.append("bucket") or {"deleted": ["tenant-acme-1"], "objects": 3, "errors": []})
    monkeypatch.setattr(tenant_purge, "purge_catalog",
                        lambda tid: done.append("catalog") or {"catalog.tenants": 1})
    monkeypatch.setattr(tenant_purge, "purge_valkey", lambda redis, tid, **kw: done.append("valkey") or {"tenant_keys": 3})
    monkeypatch.setattr(tenant_purge, "purge_change_log", lambda tid: done.append("change_log") or 12)
    monkeypatch.setattr(tenant_purge, "purge_artifacts", lambda tid: done.append("artifacts") or 40)
    monkeypatch.setattr(tenant_purge, "purge_seat_logs", lambda tid: done.append("seat_logs") or 7)
    return done


def test_a_delete_is_refused_unless_the_tenant_is_disabled_and_unshared(memory_tenant_catalog, steps, monkeypatch) -> None:
    for tid in ("platform", "", "nobody"):
        with pytest.raises(TenantDeleteRefused):
            tenant_purge.delete_tenant(tid, redis=MemoryRedis())
    _tenant(memory_tenant_catalog, "acme", "active")
    with pytest.raises(TenantDeleteRefused, match="disable it first"):
        tenant_purge.delete_tenant("acme", redis=MemoryRedis())
    memory_tenant_catalog.update_tenant({"id": "acme", "name": "acme", "status": "disabled", "description": "",
                                         "updated_at": "", "admin_data_access": "with_reason"})
    monkeypatch.setattr(tenant_purge, "catalog_inventory",
                        lambda tid: {"service_account_refs": [], "schedule_ids": [], "installed_bundles": [],
                                     "installs_elsewhere": ["globex:sales"]})
    with pytest.raises(TenantDeleteRefused) as refused:
        tenant_purge.delete_tenant("acme", redis=MemoryRedis())
    assert refused.value.blocking == ["globex:sales"] and steps == []


def test_a_disabled_tenant_is_deleted_in_order(memory_tenant_catalog, _memory_vault_record, steps) -> None:
    from motet.core.security.vault_record import VaultRow

    _tenant(memory_tenant_catalog, "acme", "disabled")
    _memory_vault_record.put(VaultRow(home="acme", credential_id="encryption:tenant:acme", encrypted_data="ct",
                                      metadata={}, expires_at=None))
    _memory_vault_record.put(VaultRow(home="globex", credential_id="x", encrypted_data="ct", metadata={},
                                      expires_at=None))

    report = tenant_purge.delete_tenant("acme", redis=MemoryRedis())

    # The KEK's row goes from the record and every process forgets it (a recreated tenant gets a new one).
    assert steps == ["ingest", "seats", "bucket", "catalog", "vault_forget:acme:encryption:tenant:acme", "valkey",
                     "change_log", "artifacts", "seat_logs"]
    assert report["seat_log_objects"] == 7
    assert report["bucket_snapshots"] == {"deleted": ["tenant-acme-1"], "objects": 3}
    assert report["artifact_objects"] == 40
    assert report["vault_rows"] == 1 and list(_memory_vault_record.rows) == [("globex", "x")]
    assert report["note"] == tenant_purge.KEYCLOAK_NOTE and report["errors"] == []


def test_a_failed_seat_step_is_reported_and_the_delete_goes_on(memory_tenant_catalog, steps, monkeypatch) -> None:
    _tenant(memory_tenant_catalog, "acme", "disabled")

    def _down(tid: str, keep: str = "") -> Dict[str, Any]:
        raise ConnectionError("host unreachable")

    monkeypatch.setattr(tenant_purge, "discard_tenant_seats", _down)
    report = tenant_purge.delete_tenant("acme", redis=MemoryRedis())
    assert report["errors"] == ["seats: host unreachable"] and "catalog" in steps and "valkey" in steps


def test_a_delete_that_failed_part_way_runs_again_after_its_catalog_rows_are_gone(
        memory_tenant_catalog, steps, monkeypatch) -> None:
    _tenant(memory_tenant_catalog, "acme", "disabled")
    redis = MemoryRedis()

    def _down(tid: str, keep: str = "") -> Dict[str, Any]:
        raise ConnectionError("host unreachable")

    def _catalog(tid: str) -> Dict[str, int]:
        steps.append("catalog")
        memory_tenant_catalog.delete_tenant(tid)
        return {"catalog.tenants": 1}

    monkeypatch.setattr(tenant_purge, "discard_tenant_seats", _down)
    monkeypatch.setattr(tenant_purge, "purge_catalog", _catalog)
    first = tenant_purge.delete_tenant("acme", redis=redis)
    assert first["errors"] == ["seats: host unreachable"] and "run the delete again" in first["note"]
    assert redis.get(tenant_purge.deleting_key("acme")) is not None

    # The catalog no longer knows acme; the marker carries what the first run read from it.
    monkeypatch.setattr(tenant_purge, "discard_tenant_seats",
                        lambda tid, keep="": steps.append("seats") or {"terminated": [], "errors": []})
    seen: List[Dict[str, Any]] = []
    monkeypatch.setattr(tenant_purge, "purge_valkey", lambda redis, tid, **kw: seen.append(kw) or {})
    monkeypatch.setattr(tenant_purge, "catalog_inventory", lambda tid: pytest.fail("the catalog is not read again"))
    second = tenant_purge.delete_tenant("acme", redis=redis)
    assert second["errors"] == [] and seen == [{"service_account_refs": ["sah_1"], "schedule_ids": ["s1"]}]
    assert redis.get(tenant_purge.deleting_key("acme")) is None
    with pytest.raises(TenantDeleteRefused, match="does not exist"):
        tenant_purge.delete_tenant("acme", redis=redis)


class _Host:
    def __init__(self, snapshots: List[Dict[str, str]]) -> None:
        self.snapshots = snapshots
        self.forgotten: List[str] = []

    def shelf_status(self) -> Dict[str, Any]:
        return {"snapshots": self.snapshots}

    def forget_snapshot(self, snapshot_id: str) -> Dict[str, Any]:
        self.forgotten.append(snapshot_id)
        return {"success": True}


class _DiscardingBackend:
    """A lifecycle backend that records the delete's discards; ``refuse`` names seats whose discard fails."""

    def __init__(self, hosts: Dict[str, "_Host"], refuse: Iterable[str] = (), raise_on: Iterable[str] = ()) -> None:
        from motet.core.distributed.seats.backends import Capability

        self.hosts = hosts
        self.capabilities = frozenset({Capability.MULTI_HOST})
        self.refuse, self.raise_on = set(refuse), set(raise_on)
        self.discarded: List[str] = []

    def backends(self) -> Dict[str, "_Host"]:
        return self.hosts

    def _answer(self, seat_id: str) -> Dict[str, Any]:
        if seat_id in self.raise_on:
            raise RuntimeError("host unreachable")
        return {"success": False, "error": "volume is in use"} if seat_id in self.refuse else {"success": True}

    def discard_seat(self, seat_id: str, volume_id: str = "") -> Dict[str, Any]:
        assert not volume_id, "the backend reads a seat's volume from its record"
        self.discarded.append(seat_id)
        return self._answer(seat_id)

    def stop_seat(self, seat_id: str, timeout_seconds: int = 30, **_: Any) -> Dict[str, Any]:
        pytest.fail(f"the delete discards seats; it never only stops one ({seat_id})")


def _seat_step_world(monkeypatch, records: List[Any], backend: Any) -> None:
    from motet.core.distributed.seats import lifecycle, registry as seat_registry

    def _record_discard(seat_id: str, **_: Any) -> List[str]:
        pytest.fail(f"the backend's discard drops the record; the delete does not ({seat_id})")

    fake_registry = SimpleNamespace(list=lambda tenant_id: records, record_discard=_record_discard, clear_idle=lambda tid: None)
    monkeypatch.setattr(seat_registry, "get_seat_registry", lambda: fake_registry)
    monkeypatch.setattr(lifecycle, "get_lifecycle_service", lambda: SimpleNamespace(_backend=backend))


def test_the_seat_step_discards_every_seat_running_or_released_and_forgets_only_the_tenants(monkeypatch) -> None:
    """Every seat goes with ``discard_seat``, whatever its state; the backend reads a workspace's volume from its record."""
    records = [SimpleNamespace(seat_id="core_1", state="running", fields={}),
               SimpleNamespace(seat_id="core_2", state="hibernated", fields={}),
               SimpleNamespace(seat_id="bundle_b1", state="hibernated", fields={"bundle_id": "reports"}),
               SimpleNamespace(seat_id="workspace_k1", state="hibernated", fields={"volume_id": "ws-acme-k1"}),
               SimpleNamespace(seat_id="workspace_k2", state="running", fields={"volume_id": "ws-acme-k2"})]
    hosts = {"a": _Host([{"snapshot_id": "tenant-acme-1", "tenant_id": "acme"},
                         {"snapshot_id": "tenant-globex-1", "tenant_id": "globex"}]),
             "b": _Host([{"snapshot_id": "manager-acme", "tenant_id": "acme"}, {"snapshot_id": "blank", "tenant_id": ""}])}
    backend = _DiscardingBackend(hosts)
    _seat_step_world(monkeypatch, records, backend)

    report = tenant_purge.discard_tenant_seats("acme")

    assert backend.discarded == ["core_1", "core_2", "bundle_b1", "workspace_k1", "workspace_k2"]
    assert report["discarded"] == ["core_1", "core_2", "bundle_b1", "workspace_k1", "workspace_k2"]
    assert report["errors"] == [] and "terminated" not in report and "retired" not in report
    assert hosts["a"].forgotten == ["tenant-acme-1"] and hosts["b"].forgotten == ["manager-acme"]


def test_a_discard_that_fails_is_reported_and_the_other_seats_still_go(monkeypatch) -> None:
    """The record stays with the backend, so the delete run again finishes it; the rest are not held up."""
    records = [SimpleNamespace(seat_id="workspace_k1", state="hibernated", fields={"volume_id": "ws-acme-k1"}),
               SimpleNamespace(seat_id="core_1", state="running", fields={}),
               SimpleNamespace(seat_id="media_m1", state="running", fields=None)]
    backend = _DiscardingBackend({"a": _Host([])}, refuse=["workspace_k1"], raise_on=["core_1"])
    _seat_step_world(monkeypatch, records, backend)

    report = tenant_purge.discard_tenant_seats("acme")

    assert report["discarded"] == ["media_m1"]
    assert report["errors"] == ["seat workspace_k1: volume is in use", "seat core_1: host unreachable"]


def test_the_seat_step_leaves_the_tenants_own_valkey_for_the_last_step(monkeypatch) -> None:
    """The steps after it read the tenant's Valkey: its seat and its snapshots stay until it is discarded."""
    records = [SimpleNamespace(seat_id="core_1", state="running", fields={}),
               SimpleNamespace(seat_id="valkey_ab", state="running", fields={})]
    host = _Host([{"snapshot_id": "tenant-acme-1", "tenant_id": "acme"},
                  {"snapshot_id": "valkey-valkey_ab-1", "tenant_id": "acme", "alias": "valkey-valkey_ab"}])
    backend = _DiscardingBackend({"a": host})
    _seat_step_world(monkeypatch, records, backend)

    tenant_purge.discard_tenant_seats("acme", keep="valkey_ab")
    assert backend.discarded == ["core_1"] and host.forgotten == ["tenant-acme-1"]


def test_the_tenants_own_valkey_is_discarded_with_its_volume_map_entry_password_and_markers(monkeypatch) -> None:
    from motet.core.distributed import tenant_valkey_sleep as sleep
    from motet.core.distributed import tenant_valkeys as tv
    from motet.core.distributed.seats import lifecycle, registry as seat_registry
    from motet.core.distributed.seats.roles import valkey_seat_id

    platform = MemoryRedis()
    monkeypatch.setattr(tv, "_platform", lambda: platform)
    seat = valkey_seat_id("acme")
    platform.set(tv.map_key("acme"), "{}")
    platform.sadd(sleep.ASLEEP_KEY, "acme", "globex")
    platform.set(sleep.fence_key("acme"), "4")
    monkeypatch.setattr(tv, "read_entry", lambda tid, client=None: object() if platform.exists(tv.map_key(tid)) else None)
    monkeypatch.setattr(seat_registry, "get_seat_registry", lambda: SimpleNamespace(get=lambda sid: None))
    discarded: List[tuple] = []
    host = _Host([{"snapshot_id": f"valkey-{seat}-9", "tenant_id": "acme", "seat_id": seat},
                  {"snapshot_id": "tenant-acme-1", "tenant_id": "acme"}])
    backend = SimpleNamespace(discard_seat=lambda sid, vol: discarded.append((sid, vol)) or {"success": True},
                              capabilities=frozenset(), shelf_status=host.shelf_status, forget_snapshot=host.forget_snapshot)
    monkeypatch.setattr(lifecycle, "get_lifecycle_service", lambda: SimpleNamespace(_backend=backend))
    deleted: List[str] = []
    monkeypatch.setattr("motet.core.security.vault_service.DistributedVaultService",
                        lambda: SimpleNamespace(delete_credential=lambda cid, principal_id, tenant_id: deleted.append(cid) or True))

    report = tenant_purge.discard_tenant_valkey("acme")
    assert discarded == [(seat, seat)]  # the volume is named after the seat
    assert host.forgotten == [f"valkey-{seat}-9"]  # its warm versions, nothing else of the tenant's
    assert not platform.exists(tv.map_key("acme")) and deleted == [tv.password_credential_id("acme")]
    assert platform.smembers(sleep.ASLEEP_KEY) == {"globex"} and not platform.exists(sleep.fence_key("acme"))
    assert report["password_deleted"] is True
    # Run again: nothing left to discard.
    assert tenant_purge.discard_tenant_valkey("acme")["note"] == "already discarded" and len(discarded) == 1

    # A discard the backend refuses keeps the map entry for the next run.
    platform.set(tv.map_key("acme"), "{}")
    backend.discard_seat = lambda sid, vol: {"success": False, "error": "host unreachable"}
    with pytest.raises(RuntimeError, match="was not discarded"):
        tenant_purge.discard_tenant_valkey("acme")
    assert platform.exists(tv.map_key("acme"))


def test_off_a_test_stack_the_valkey_step_discards_the_tenants_own_valkey(monkeypatch) -> None:
    monkeypatch.setattr("motet.core.distributed.plane_router.test_instance_url", lambda: "")
    monkeypatch.setattr(tenant_purge, "discard_tenant_valkey", lambda tid: {"seat": f"valkey_{tid}"})
    redis = MemoryRedis()
    redis.set("acme:conv:x", "v")  # on its own Valkey it goes with the discard, not key by key
    report = tenant_purge.purge_valkey(redis, "acme")
    assert report["tenant_valkey"] == {"seat": "valkey_acme"} and "tenant_keys" not in report


def test_the_valkey_step_clears_the_tenant_and_nothing_else() -> None:
    from motet.core.bundles.bundle_registry import install_index_key, install_publisher_index_key
    from motet.core.orchestration.scheduling.due import DUE_KEY
    from motet.core.tenancy.tenant_projection import TENANT_INDEX_KEY
    from motet.core.tenancy.tenant_status import DISABLED_KEY

    redis = MemoryRedis()
    for key in ("acme:conv:x", "acme:vault:credential:k", "globex:conv:x"):
        redis.set(key, "v")
    redis.sadd(TENANT_INDEX_KEY, "acme", "globex")
    redis.sadd(DISABLED_KEY, "acme")
    redis.set("motet:vault:locate:k", "acme")
    redis.set("motet:vault:locate:other", "globex")
    redis.set("motet:auth:service_account:sah_1", "acme")
    redis.set("motet:auth:service_account_gen:sah_1", "3")
    redis.zadd(DUE_KEY, {"s1": 1.0, "s2": 2.0})
    redis.hset(install_index_key("sales"), mapping={"acme": "1.0", "globex": "1.0"})
    # An install its catalog rows no longer list: the platform's index still names it.
    redis.hset(install_publisher_index_key("crm"), mapping={"acme": "platform"})
    redis.sadd("motet:bundle_installs:_tenants", "acme", "globex")
    redis.sadd("motet:bundle_publishers", "acme")
    redis.set("motet:seats:idle_since:acme", "1")

    report = tenant_purge.purge_valkey(redis, "acme", service_account_refs=["sah_1"], schedule_ids=["s1"])

    assert report["tenant_keys"] == 2 and report["locators"] == 2
    assert sorted(redis.scan_iter(match="acme:*")) == [] and redis.get("globex:conv:x") == "v"
    assert redis.smembers(TENANT_INDEX_KEY) == {"globex"} and not redis.sismember(DISABLED_KEY, "acme")
    assert redis.get("motet:vault:locate:other") == "globex" and not redis.exists("motet:auth:service_account_gen:sah_1")
    assert redis.zscore(DUE_KEY, "s1") is None and redis.zscore(DUE_KEY, "s2") == 2.0
    assert redis.hgetall(install_index_key("sales")) == {"globex": "1.0"}
    assert not redis.hgetall(install_publisher_index_key("crm"))
    assert redis.smembers("motet:bundle_installs:_tenants") == {"globex"} and not redis.smembers("motet:bundle_publishers")
    assert not redis.exists("motet:seats:idle_since:acme")


def test_the_platforms_keys_are_cleared_when_the_tenants_own_valkey_is_gone() -> None:
    """Its Valkey stopped with its seats: the tenant-plane step fails, the platform no longer names the tenant."""
    from motet.core.bundles.bundle_registry import install_index_key
    from motet.core.tenancy.tenant_projection import TENANT_INDEX_KEY

    class _Stopped(MemoryRedis):
        def scan_iter(self, match: str = "*", **kw):  # type: ignore[override]
            if match.startswith("acme:"):
                raise ConnectionError("Error 111 connecting to the tenant's Valkey")
            return super().scan_iter(match=match, **kw)

    redis = _Stopped()
    redis.sadd(TENANT_INDEX_KEY, "acme", "globex")
    redis.hset(install_index_key("sales"), mapping={"acme": "1.0", "globex": "1.0"})
    with pytest.raises(ConnectionError):
        tenant_purge.purge_valkey(redis, "acme")
    assert redis.hgetall(install_index_key("sales")) == {"globex": "1.0"}
    assert redis.smembers(TENANT_INDEX_KEY) == {"globex"}


def test_a_purged_tenant_recreated_under_its_id_projects_again() -> None:
    """The purge drops the platform revisions too: the recreated tenant's record starts again at 1."""
    from motet.core.tenancy.tenant_projection import TENANT_INDEX_KEY, project_tenant
    from tests.fixtures.memory_catalog import MemoryTenantCatalogRecord

    redis = MemoryRedis()
    first = MemoryTenantCatalogRecord()
    first.seed("acme")
    for _ in range(3):
        first.put_domain("acme", {"tenant_id": "acme"})
    assert project_tenant(redis, first, "acme")
    assert set(tenant_purge.platform_revision_keys("acme")) & set(redis.scan_iter(match="motet:catalog:rev:*"))

    tenant_purge.purge_valkey(redis, "acme")
    assert not any(redis.exists(k) for k in tenant_purge.platform_revision_keys("acme"))

    again = MemoryTenantCatalogRecord()
    again.seed("acme")
    again.put_domain("acme", {"tenant_id": "acme"})
    assert again.snapshot("acme")[0] < first.snapshot("acme")[0]  # the record restarted below the old revision
    assert project_tenant(redis, again, "acme")
    assert "acme" in redis.smembers(TENANT_INDEX_KEY)


class _Bucket:
    """The runtime bucket's objects, as the S3 transport lists and deletes them."""

    def __init__(self, keys: List[str]) -> None:
        self.keys = list(keys)
        self.deleted: List[str] = []

    def list_keys(self, prefix: str) -> List[str]:
        return [k for k in self.keys if k.startswith(prefix)]

    def delete(self, key: str) -> None:
        self.keys.remove(key)
        self.deleted.append(key)


def _version(alias: str, sid: str) -> List[str]:
    base = f"runtime/shelf/{alias}/{sid}/"
    return [base + "manifest.json", base + "mem.zst", base + "vmstate"]


def test_the_bucket_step_deletes_the_tenants_versions_only(memory_records, monkeypatch) -> None:
    from motet.core.distributed.seats.snapshot_record import BUCKET, SeatSnapshotRow

    monkeypatch.setenv("MOTET_FC_RUNTIME_S3", "s3://artifacts/runtime")
    inventory = memory_records["seat_snapshots"]
    rows = [("tenant-acme-1791400000", "fc-host-1", "tenant-acme", "acme"),        # forgotten by its host already
            ("manager-acme-1791400100", BUCKET, "manager-acme", "acme"),           # only the bucket holds it
            ("mcp-server-x-i-9f-1791400200", BUCKET, "mcp-server-x-i-9f", "acme"),  # its alias does not name the tenant
            ("tenant-globex-1791400000", BUCKET, "tenant-globex", "globex")]
    for sid, host, alias, tid in rows:
        inventory.put(SeatSnapshotRow(snapshot_id=sid, host_id=host, alias=alias, tenant_id=tid, role="worker",
                                      created_at=1791400000.0))
    bucket = _Bucket(_version("manager-acme", "manager-acme-1791400100") + _version("mcp-server-x-i-9f", "mcp-server-x-i-9f-1791400200")
                     + _version("tenant-globex", "tenant-globex-1791400000"))
    manifests = {sid: f"runtime/shelf/{alias}/{sid}/manifest.json" for sid, _h, alias, _t in rows if sid != "tenant-acme-1791400000"}
    report = tenant_purge.purge_bucket_snapshots("acme", record=inventory, manifests=manifests, transport=bucket)
    assert report == {"deleted": ["manager-acme-1791400100", "mcp-server-x-i-9f-1791400200"], "objects": 6, "errors": []}
    assert bucket.keys == _version("tenant-globex", "tenant-globex-1791400000")
    assert bucket.deleted[2].endswith("/manifest.json")  # a version's manifest goes last
    # Nothing recorded, or a bucket that cannot be listed with nothing to delete: no error.
    assert tenant_purge.purge_bucket_snapshots("initech", record=inventory, manifests=None)["errors"] == []
    assert tenant_purge.purge_bucket_snapshots("acme", record=inventory, manifests=None)["errors"] == [
        "the runtime bucket could not be listed"]


# --- the tenant's organization in the identity provider ---------------------------


class _Platform:
    """The platform workers' Keycloak client: one organization with a managed and an unmanaged member."""

    def __init__(self) -> None:
        from types import SimpleNamespace

        self.members_by_org = {"org-acme": [SimpleNamespace(id="ada", managed=False),
                                            SimpleNamespace(id="newbie", managed=True)]}
        self.calls: list = []
        self.refuse_delete = False

    def organization_id(self, alias: str) -> str:
        from motet.core.security.keycloak_organizations import KeycloakNotFound

        if f"org-{alias}" not in self.members_by_org:
            raise KeycloakNotFound("no such organization", status=404)
        return f"org-{alias}"

    def members(self, org_id: str) -> list:
        return list(self.members_by_org[org_id])

    def make_unmanaged(self, org_id: str, person_id: str) -> None:
        self.calls.append(("unmanage", person_id))
        for member in self.members_by_org[org_id]:
            if member.id == person_id:
                member.managed = False

    def delete_organization(self, org_id: str) -> None:
        from motet.core.security.keycloak_organizations import KeycloakPeopleError

        if self.refuse_delete:
            raise KeycloakPeopleError("connection refused")
        assert not any(m.managed for m in self.members_by_org[org_id]), "a managed member's account would be deleted"
        self.calls.append(("delete", org_id))
        del self.members_by_org[org_id]


def test_the_tenants_organization_goes_after_its_managed_members_are_unmanaged(monkeypatch) -> None:
    from motet.core.security import keycloak_organizations as ko
    from motet.core.tenancy import tenant_purge

    platform = _Platform()
    monkeypatch.setattr(ko, "platform_client", lambda: platform)
    assert tenant_purge.remove_identity_organization("acme") == "removed"
    assert platform.calls == [("unmanage", "newbie"), ("delete", "org-acme")]
    assert tenant_purge.remove_identity_organization("acme") == "none"  # a delete run again finds nothing

    monkeypatch.setattr(ko, "platform_client", lambda: None)
    assert tenant_purge.remove_identity_organization("acme") == "not configured"


def test_a_delete_says_whether_the_organization_went(memory_tenant_catalog, steps, monkeypatch) -> None:
    from motet.core.security import keycloak_organizations as ko

    platform = _Platform()
    monkeypatch.setattr(ko, "platform_client", lambda: platform)
    _tenant(memory_tenant_catalog, "acme", "disabled")
    report = tenant_purge.delete_tenant("acme", redis=MemoryRedis())
    assert report["identity_organization"] == "removed" and report["errors"] == []
    assert report["note"] == tenant_purge.IDENTITY_NOTE


def test_an_identity_provider_that_refuses_is_reported_and_the_delete_can_run_again(
    memory_tenant_catalog, steps, monkeypatch,
) -> None:
    from motet.core.security import keycloak_organizations as ko

    platform = _Platform()
    platform.refuse_delete = True
    monkeypatch.setattr(ko, "platform_client", lambda: platform)
    _tenant(memory_tenant_catalog, "acme", "disabled")
    redis = MemoryRedis()
    report = tenant_purge.delete_tenant("acme", redis=redis)
    assert report["identity_organization"] == "kept"
    assert report["errors"] == ["identity provider: connection refused"]
    assert report["note"].startswith(tenant_purge.KEYCLOAK_NOTE) and "run the delete again" in report["note"]
    # The marker stays, so a second run finishes it.
    platform.refuse_delete = False
    again = tenant_purge.delete_tenant("acme", redis=redis)
    assert again["identity_organization"] == "removed" and again["errors"] == []
