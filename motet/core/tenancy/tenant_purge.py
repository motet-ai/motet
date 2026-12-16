"""
Motet - Tenant delete: removing a disabled tenant everywhere

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    ``delete_tenant`` is the final, irreversible step after a tenant has
    been disabled. It runs on the platform worker (``core.delete_tenant``),
    which holds the catalog and vault logins, and in order:

    1. Refuses unless the tenant exists and is disabled, is not the
       platform, and no other tenant runs a bundle it published (each such
       install is listed; withdraw or uninstall them first).
    2. Wakes its own Valkey if it sleeps (the steps up to 6 read it), then
       ingests what is still in the tenant's audit and cost streams, so
       its history reaches the record before its keys go.
    3. Discards every seat the registry has for it (workers,
       MCP server, media, device broker, workspace and bundle seats),
       running or released, but its own Valkey: the VM or container goes
       with its warm snapshot, and a workspace's volume (with its bucket
       copy) goes too. On Docker the container is removed, not only
       stopped, with a bundle seat's second container. Then it forgets
       every other snapshot each host's shelf holds for it (which also
       deletes them from the bucket), and deletes from the runtime bucket
       every other version the snapshot inventory records for it
       (versions no host holds any more).
    4. Deletes its catalog rows in one transaction: service accounts,
       schedules, budgets, provider and memory policy, its surfaces and agent
       surface overrides, its principal directory (names
       and emails), its bundle registry and what it published, compute
       domain, the tenant (its projects with it) and its revisions.
    5. Deletes its vault rows, its encryption key among them: anything
       still encrypted under that key can no longer be read. Each row's
       Valkey copy goes and ``vault.credential_changed`` is published for
       it, so no process keeps the key in memory (a tenant created again
       under the same id gets a new key that every process uses).
    6. Clears Valkey: first the platform keys that name it (tenant index
       and disabled set, seat registry indexes, due schedules, every bundle
       install index and the install, publisher and image-owner sets, the
       tenant's place in the reindex set, its service accounts' copies, and
       vault and device locators), then discards its own Valkey
       (``discard_tenant_valkey``: the seat, its warm snapshots and its
       volume, so every ``{tenant}:*`` key and search index goes with it),
       then its map entry, its Valkey password and its sleep markers. On a
       test stack, where every tenant shares one instance, its keys and
       indexes are deleted one by one instead. The platform's keys are
       cleared even when the discard fails (the delete reports it, and the
       map entry stays for the next run).
    7. Deletes its change-log rows (``records.kv``): its conversations,
       memories, vectors and bundle state; its activity record
       (``audit.activity_entries``) and machine check outcomes
       (``audit.check_outcomes``).
    8. Deletes its artifact objects on S3 (payloads and their metadata
       sidecars), so a later tenant of the same id rebuilds nothing of it,
       and its seat logs (both channels).

    The audit record and spend history are kept until their retention
    drops them. The tenant's organization in the identity provider is
    deleted last, as the platform workers' account; its people's accounts
    are kept (``remove_identity_organization``). A stack without that
    account leaves the organization, and the result says so.

Dependencies:
    - motet.core.records.catalog: the catalog pool
    - motet.core.security.vault_record: the vault record (``delete_home``)
    - motet.core.distributed.seats: the registry and the lifecycle backend
    - motet.core.audit.ingest: the final ingest
    - motet.core.artifacts.s3_artifact_store: the tenant's S3 objects

Usage:
    from motet.core.tenancy.tenant_purge import delete_tenant
    report = delete_tenant("acme")

Notes:
    - Every step is idempotent: a delete that fails part way can be run
      again; what is already gone is skipped. Before the catalog step the
      delete writes a platform marker (``motet:tenant:deleting:{T}``)
      holding what the catalog said it must clear; a delete run again after
      the catalog rows are gone reads it instead of refusing an unknown
      tenant. The marker goes when a run ends with no errors.
    - Steps 2, 3, 6 and 8 report their failures and the delete goes on
      (a bucket version that could not be deleted keeps its inventory row
      until the catalog step, and the reconcile lists it again from the
      bucket's manifests);
      steps 4 and 5 raise, so the record never claims a delete it did not do.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, Iterable, List, Optional, Tuple

import structlog

from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID, product_key, normalize_tenant_id
from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

KEYCLOAK_NOTE = "The tenant's Keycloak organization and its users are not removed; remove them in Keycloak."
IDENTITY_NOTE = "Its people's accounts in the identity provider are kept."

# (table, column naming the tenant), deleted in this order in one transaction.
CATALOG_TABLES: Tuple[Tuple[str, str], ...] = (
    ("catalog.service_accounts", "tenant_id"),
    ("catalog.schedules", "tenant_id"),
    ("catalog.budgets", "tenant_id"),
    ("catalog.provider_policies", "tenant_id"),
    ("catalog.memory_policies", "tenant_id"),
    ("catalog.surfaces", "tenant_id"),
    ("catalog.surface_overrides", "tenant_id"),
    ("catalog.principals", "tenant_id"),
    ("catalog.people_invitations", "tenant_id"),
    ("catalog.tenant_services", "tenant_id"),
    ("catalog.bundle_installs", "owner"),
    ("catalog.bundle_history", "owner"),
    ("catalog.bundle_packages", "owner"),
    ("catalog.bundle_images", "owner"),
    ("catalog.bundle_names", "owner"),
    ("catalog.bundle_publishers", "owner"),
    ("catalog.bundle_withdrawn", "publisher"),
    ("catalog.bundle_claims", "publisher"),
    ("catalog.seat_snapshots", "tenant_id"),
    ("catalog.tenant_domains", "tenant_id"),
    ("catalog.data_migration_pending", "tenant_id"),
    ("catalog.tenants", "tenant_id"),
    ("catalog.revisions", "owner"),
)

# Platform keys holding a tenant id as their string value.
LOCATOR_PREFIXES: Tuple[str, ...] = (
    product_key("vault:locate:"),
    product_key("auth:service_account:"),
    product_key("device_registry:"),
)


def platform_revision_keys(tenant_id: str) -> Tuple[str, ...]:
    """The platform keys recording the revision a tenant's projections reached; a recreated tenant starts at 1."""
    from motet.core.bundles.bundle_projection import platform_revision_key as bundle_revision_key
    from motet.core.tenancy.tenant_projection import platform_revision_key as tenant_revision_key

    return (tenant_revision_key(tenant_id), bundle_revision_key(tenant_id))


class TenantDeleteRefused(Exception):
    """The tenant cannot be deleted as it stands; ``blocking`` lists what stands in the way."""

    def __init__(self, message: str, blocking: Optional[List[str]] = None) -> None:
        super().__init__(message)
        self.blocking = blocking or []


# --- what the record holds for the tenant -----------------------------------


def catalog_inventory(tenant_id: str, pool: Any = None) -> Dict[str, Any]:
    """The tenant's service-account refs, schedule ids, installed bundle names, and other tenants' installs of its bundles."""
    from motet.core.records.catalog import catalog_pool

    def _fn(cur: Any) -> Dict[str, Any]:
        cur.execute("SELECT ref FROM catalog.service_accounts WHERE tenant_id = %s", (tenant_id,))
        refs = [str(r) for (r,) in cur.fetchall()]
        cur.execute("SELECT schedule_id FROM catalog.schedules WHERE tenant_id = %s", (tenant_id,))
        schedules = [str(s) for (s,) in cur.fetchall()]
        cur.execute("SELECT name FROM catalog.bundle_installs WHERE owner = %s", (tenant_id,))
        installs = [str(n) for (n,) in cur.fetchall()]
        cur.execute("SELECT owner, name FROM catalog.bundle_installs WHERE owner <> %s AND record->>'publisher' = %s "
                    "ORDER BY owner, name", (tenant_id, tenant_id))
        elsewhere = [f"{owner}:{name}" for owner, name in cur.fetchall()]
        return {"service_account_refs": refs, "schedule_ids": schedules, "installed_bundles": installs,
                "installs_elsewhere": elsewhere}

    return (pool or catalog_pool()).run("tenant_inventory", _fn)


def purge_catalog(tenant_id: str, pool: Any = None) -> Dict[str, int]:
    """Delete the tenant's catalog rows in one transaction; rows deleted per table."""
    from motet.core.records.catalog import catalog_pool

    def _fn(cur: Any) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        with cur.connection.transaction():
            for table, column in CATALOG_TABLES:
                cur.execute(f"DELETE FROM {table} WHERE {column} = %s", (tenant_id,))
                counts[table] = max(cur.rowcount, 0)
        return counts

    return (pool or catalog_pool()).run("tenant_purge", _fn)


# --- seats and snapshots ------------------------------------------------------


def _hosts(backend: Any) -> List[Any]:
    from motet.core.distributed.seats.backends import Capability

    return list(backend.backends().values()) if Capability.MULTI_HOST in backend.capabilities else [backend]


def discard_tenant_seats(tenant_id: str, *, keep: str = "") -> Dict[str, Any]:
    """Discard every seat the registry has for the tenant, running or released, then forget its snapshots on every host.

    Each goes with ``discard_seat``: its warm snapshots, and the volume its
    record names (a workspace's) with that volume's bucket copy. On Docker
    it removes the container, its bundle pair and its run volume. A seat
    already gone counts as discarded. A discard that fails keeps the seat's record and is
    reported, so the delete run again finishes it.

    ``keep`` names a seat left as it is, with its snapshots: the tenant's own
    Valkey, which the later steps still read and ``discard_tenant_valkey``
    removes last.
    """
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service
    from motet.core.distributed.seats.registry import get_seat_registry

    registry = get_seat_registry()
    backend = get_lifecycle_service()._backend
    report: Dict[str, Any] = {"discarded": [], "snapshots_forgotten": [], "errors": []}
    for record in registry.list(tenant_id=tenant_id):
        if keep and record.seat_id == keep:
            continue
        try:
            answer: Dict[str, Any] = backend.discard_seat(record.seat_id)
        except Exception as exc:
            logger.error("tenant_seat_discard_failed", tenant_id=tenant_id, seat_id=record.seat_id,
                         error=str(exc), error_type=type(exc).__name__, exc_info=True)
            report["errors"].append(f"seat {record.seat_id}: {exc}")
            continue
        if answer.get("success"):
            report["discarded"].append(record.seat_id)
        else:
            report["errors"].append(f"seat {record.seat_id}: {answer.get('error') or answer.get('note') or answer}")
    registry.clear_idle(tenant_id)
    _forget_shelf_snapshots(backend, tenant_id, report, skip=keep)
    return report


def _forget_shelf_snapshots(backend: Any, tenant_id: str, report: Dict[str, Any], *, skip: str = "",
                            only: str = "") -> None:
    """Forget the tenant's snapshots on every host's shelf: all but ``skip``'s, or only ``only``'s (a seat id)."""
    for host in _hosts(backend):
        shelf = host.shelf_status()
        for snapshot in (shelf or {}).get("snapshots") or []:
            if str(snapshot.get("tenant_id") or "") != tenant_id or not snapshot.get("snapshot_id"):
                continue
            of_seat = _snapshot_seat(snapshot)
            if (skip and of_seat == skip) or (only and of_seat != only):
                continue
            answer = host.forget_snapshot(str(snapshot["snapshot_id"]))
            if answer.get("success"):
                report["snapshots_forgotten"].append(str(snapshot["snapshot_id"]))
            else:
                report["errors"].append(f"snapshot {snapshot['snapshot_id']}: {answer.get('error')}")


def _snapshot_seat(snapshot: Dict[str, Any]) -> str:
    """The seat a shelf snapshot is of: its ``seat_id``, else the seat its alias names (``<role>-<seat id>``)."""
    seat = str(snapshot.get("seat_id") or "")
    if seat:
        return seat
    alias = str(snapshot.get("alias") or "")
    return alias.split("-", 1)[1] if "-" in alias else ""


def discard_tenant_valkey(tenant_id: str) -> Dict[str, Any]:
    """Remove the tenant's own Valkey for good: its seat, warm snapshots and volume, then what names it.

    Its data and search indexes go with the volume. Then its map entry, its
    password (a platform vault row) and its sleep markers on the platform
    Valkey. A discard that fails raises and leaves the map entry, so the
    delete run again finds the Valkey and finishes it.
    """
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service
    from motet.core.distributed.seats.roles import valkey_seat_id
    from motet.core.distributed.tenant_valkey_sleep import ASLEEP_KEY, activity_key, fence_key, falling_asleep_key
    from motet.core.distributed.tenant_valkeys import _platform, drop_entry, password_credential_id
    from motet.core.security.vault_service import DistributedVaultService

    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.distributed.tenant_valkeys import read_entry

    seat = valkey_seat_id(tenant_id)
    if read_entry(tenant_id) is None and get_seat_registry().get(seat) is None:
        return {"seat": seat, "note": "already discarded"}
    backend = get_lifecycle_service()._backend
    answer = backend.discard_seat(seat, seat)  # its volume is named after the seat
    if not answer.get("success"):
        raise RuntimeError(f"tenant {tenant_id!r}'s Valkey was not discarded: {answer.get('error') or answer}")
    report: Dict[str, Any] = {"seat": seat, "snapshots_forgotten": [], "errors": []}
    _forget_shelf_snapshots(backend, tenant_id, report, only=seat)
    drop_entry(tenant_id)
    report["password_deleted"] = DistributedVaultService().delete_credential(
        password_credential_id(tenant_id), principal_id="", tenant_id=None)
    platform = _platform()
    platform.srem(ASLEEP_KEY, tenant_id)
    platform.delete(fence_key(tenant_id), activity_key(tenant_id), falling_asleep_key(tenant_id))
    return report


def purge_bucket_snapshots(tenant_id: str, *, record: Any = None, manifests: Optional[Dict[str, str]] = None,
                           transport: Any = None) -> Dict[str, Any]:
    """Delete from the runtime bucket every version the snapshot inventory records for the tenant.

    The hosts' forget covers what a shelf still holds; a version only the
    bucket has (its host collected it, or the host was rebuilt) is found
    here, by the inventory's tenant, never by its name.
    """
    from motet.core.distributed.seats.snapshot_record import (
        bucket_manifests, delete_bucket_version, get_seat_snapshot_record,
    )

    record = record or get_seat_snapshot_record()
    versions = sorted({row.snapshot_id for row in record.list(tenant_id=tenant_id, live=None)})
    listed = manifests if manifests is not None else bucket_manifests()
    if listed is None:
        return {"deleted": [], "objects": 0, "errors": ["the runtime bucket could not be listed"] if versions else []}
    report: Dict[str, Any] = {"deleted": [], "objects": 0, "errors": []}
    for snapshot_id in versions:
        key = listed.get(snapshot_id)
        if not key:
            continue
        try:
            report["objects"] += delete_bucket_version(key, transport=transport)
            report["deleted"].append(snapshot_id)
        except Exception as exc:
            report["errors"].append(f"bucket snapshot {snapshot_id}: {exc}")
    return report


# --- Valkey -------------------------------------------------------------------


def _delete_matching(redis: Any, pattern: str, batch: int = 500) -> int:
    deleted = 0
    chunk: List[str] = []
    for key in redis.scan_iter(match=pattern, count=batch):
        chunk.append(redis_text(key))
        if len(chunk) >= batch:
            deleted += int(redis.delete(*chunk) or 0)
            chunk = []
    if chunk:
        deleted += int(redis.delete(*chunk) or 0)
    return deleted


def _drop_index(redis: Any, name: str) -> bool:
    try:
        redis.execute_command("FT.DROPINDEX", name)
        return True
    except Exception as exc:
        if "unknown index" not in str(exc).lower() and "no such index" not in str(exc).lower():
            logger.warning("tenant_purge_index_drop_failed", index=name, error=str(exc))
        return False


def search_index_names(tenant_id: str) -> List[str]:
    """The tenant's Valkey Search indexes: artifact chunks, memory vectors, discovery catalog."""
    from motet.core.rag.repository import ArtifactChunkRepository
    from motet.core.tools.tenant_catalog import tenant_index_name

    memory_base = os.getenv("MOTET_MEMORY_VECTOR_VALKEY_INDEX", "imf_memory_vectors_idx")
    return [ArtifactChunkRepository.index_name(tenant_id), f"{memory_base}:{tenant_id}", tenant_index_name(tenant_id)]


def purge_valkey(redis: Any, tenant_id: str, *, service_account_refs: Iterable[str] = (),
                 schedule_ids: Iterable[str] = ()) -> Dict[str, Any]:
    """The platform keys that name the tenant, then the tenant's own Valkey with every key and index in it.

    The platform's keys go first and on their own, so a discard that fails
    (the delete reports it) never leaves the tenant named in the platform's
    indexes, where a publish would write to it again. On a test stack every
    tenant shares one instance: there the tenant's keys and indexes are
    deleted one by one instead.
    """
    from motet.core.distributed.plane_router import test_instance_url

    report: Dict[str, Any] = purge_platform_keys(redis, tenant_id, service_account_refs=service_account_refs,
                                                 schedule_ids=schedule_ids)
    if not test_instance_url():
        # Its keys and indexes are in its own Valkey, which goes whole.
        report["tenant_valkey"] = discard_tenant_valkey(tenant_id)
        return report
    report["indexes_dropped"] = [n for n in search_index_names(tenant_id) if _drop_index(redis, n)]
    report["tenant_keys"] = _delete_matching(redis, f"{tenant_id}:*")
    return report


def _queue_forget_platform_keys(pipe: Any, service_account_refs: Iterable[str], schedule_ids: Iterable[str]) -> None:
    """Queue the removal of deleted service accounts' platform keys and deleted schedules' due entries."""
    from motet.core.orchestration.scheduling.due import DUE_KEY
    from motet.core.security.service_accounts import data_key, generation_key, locator_key, used_key

    for ref in service_account_refs:
        pipe.delete(locator_key(ref), generation_key(ref), data_key(ref), used_key(ref))
    ids = list(schedule_ids)
    if ids:
        pipe.zrem(DUE_KEY, *ids)


def forget_platform_keys_of(redis: Any, *, service_account_refs: Iterable[str] = (),
                            schedule_ids: Iterable[str] = ()) -> Dict[str, int]:
    """The platform keys of deleted service accounts and schedules (a project delete's); how many of each."""
    refs, ids = list(service_account_refs), list(schedule_ids)
    pipe = redis.pipeline()
    _queue_forget_platform_keys(pipe, refs, ids)
    pipe.execute()
    return {"service_accounts": len(refs), "schedules": len(ids)}


def purge_platform_keys(redis: Any, tenant_id: str, *, service_account_refs: Iterable[str] = (),
                        schedule_ids: Iterable[str] = ()) -> Dict[str, Any]:
    """The platform Valkey's keys that name the tenant: indexes, locators, seats, revisions, bundle installs."""
    from motet.core.bundles.bundle_registry import (
        IMAGE_OWNERS_INDEX, INSTALL_INDEX, INSTALL_INDEX_TENANTS, PUBLISHERS_INDEX,
    )
    from motet.core.rag.reindex_queue import TENANTS_KEY as REINDEX_TENANTS_KEY
    from motet.core.tenancy.tenant_projection import TENANT_INDEX_KEY
    from motet.core.tenancy.tenant_status import DISABLED_KEY

    locators = 0
    for prefix in LOCATOR_PREFIXES:
        for key in redis.scan_iter(match=f"{prefix}*", count=500):
            name = redis_text(key)
            if redis_text(redis.type(name)) == "string" and redis_text(redis.get(name)) == tenant_id:
                locators += int(redis.delete(name) or 0)
    # Every install index naming it (a bundle's version and publisher hashes), not only the installs its record had.
    install_indexes = [redis_text(k) for k in redis.scan_iter(match=product_key(f"{INSTALL_INDEX}*"), count=500)
                       if redis_text(redis.type(redis_text(k))) == "hash"]
    pipe = redis.pipeline()
    pipe.srem(TENANT_INDEX_KEY, tenant_id)
    pipe.srem(DISABLED_KEY, tenant_id)
    pipe.srem(REINDEX_TENANTS_KEY, tenant_id)  # its queue is a tenant key, gone with the rest
    _queue_forget_platform_keys(pipe, service_account_refs, schedule_ids)
    for key in install_indexes:
        pipe.hdel(key, tenant_id)
    for index in (INSTALL_INDEX_TENANTS, PUBLISHERS_INDEX, IMAGE_OWNERS_INDEX):
        pipe.srem(product_key(index), tenant_id)
    pipe.delete(product_key(f"seats:tenant:{tenant_id}"), product_key(f"seats:idle_since:{tenant_id}"),
                *platform_revision_keys(tenant_id))
    pipe.execute()
    return {"locators": locators, "install_indexes": len(install_indexes)}


# --- the change log -----------------------------------------------------------


def purge_change_log(tenant_id: str) -> int:
    """Delete the tenant's change-log rows (``records.kv``), activity record and check outcomes (the ingest login)."""
    import psycopg

    from motet.core.audit.ingest import audit_database_url
    from motet.core.records.change_log import purge_tenant

    url = audit_database_url()
    if not url:
        raise RuntimeError("no audit database URL on this process: the change log cannot be purged")
    with psycopg.connect(url, autocommit=True) as conn:
        removed = purge_tenant(conn, tenant_id)
        from motet.core.activity.store import delete_tenant as delete_activity

        removed += delete_activity(conn, tenant_id)
        with conn.transaction(), conn.cursor() as cur:
            cur.execute("DELETE FROM audit.check_outcomes WHERE tenant_id = %s", (tenant_id,))
            return removed + max(cur.rowcount or 0, 0)


def purge_artifacts(tenant_id: str) -> int:
    """Delete the tenant's artifact objects on S3; 0 when artifacts are not on S3."""
    from motet.core.artifacts.s3_artifact_store import purge_artifact_objects

    return purge_artifact_objects(tenant_id) or 0


# --- the delete ---------------------------------------------------------------


def purge_seat_logs(tenant_id: str) -> int:
    """Delete the tenant's seat logs (both channels) from S3; how many objects."""
    from motet.core.observability.seat_logs import delete_tenant_seat_logs

    return delete_tenant_seat_logs(tenant_id)


def forget_vault_copies(tenant_id: str, credential_ids: List[str]) -> int:
    """Every process drops its copy of the tenant's deleted vault rows (its KEK among them); copies not dropped."""
    from motet.core.security.vault_service import DistributedVaultService

    return DistributedVaultService().forget_deleted_rows(tenant_id, credential_ids)


def _final_ingest(tenant_id: str) -> Dict[str, Any]:
    from motet.core.audit.ingest import ingest_once

    return ingest_once(tenants=[tenant_id])


def deleting_key(tenant_id: str) -> str:
    """``motet:tenant:deleting:{T}``: what a delete in progress must still clear once its catalog rows are gone."""
    return product_key(f"tenant:deleting:{tenant_id}")


def remove_identity_organization(tenant_id: str) -> str:
    """Delete the tenant's organization in the identity provider: "removed", "none", or "not configured".

    Runs as the platform workers' account. Every managed member is made
    unmanaged first, because the identity provider deletes a managed
    member's account with their organization; the people's accounts, and
    their other organizations, stay. Raises when the identity provider
    refuses or cannot be reached, so the delete reports it and can be run
    again.
    """
    from motet.core.security.keycloak_organizations import KeycloakNotFound, KeycloakNotMember, platform_client

    client = platform_client()
    if client is None:
        return "not configured"
    try:
        org_id = client.organization_id(tenant_id)
    except KeycloakNotFound:
        return "none"
    for member in client.members(org_id):
        if member.managed:
            try:
                client.make_unmanaged(org_id, member.id)
            except (KeycloakNotFound, KeycloakNotMember):
                continue
    client.delete_organization(org_id)
    logger.warning("tenant_identity_organization_removed", tenant_id=tenant_id)
    return "removed"


def delete_tenant(tenant_id: str, *, redis: Any = None) -> Dict[str, Any]:
    """Delete a disabled tenant everywhere (see the module docstring); a report of what went."""
    from motet.core.security.vault_record import get_vault_record
    from motet.core.tenancy.tenant_catalog_record import get_tenant_catalog_record
    from motet.core.tenancy.tenant_status import forget_cached_status

    tid = normalize_tenant_id(tenant_id)
    if not tid or tid == PLATFORM_TENANT_ID:
        raise TenantDeleteRefused(f"tenant {tid or '(none)'!r} cannot be deleted")
    if redis is None:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        redis = get_sync_redis_client("tenant_purge")
    marker = deleting_key(tid)
    row = get_tenant_catalog_record().get_tenant(tid)
    if row is None:
        # Its catalog rows are gone: only a delete that stopped part way leaves its marker to finish from.
        started = redis.get(marker)
        if started is None:
            raise TenantDeleteRefused(f"tenant {tid!r} does not exist")
        inventory = json.loads(redis_text(started))
        logger.warning("tenant_delete_resumed", tenant_id=tid, note="its catalog rows were deleted by an earlier run")
    else:
        if (row.get("status") or "active") != "disabled":
            raise TenantDeleteRefused(f"tenant {tid!r} is {row.get('status') or 'active'}; disable it first")
        inventory = catalog_inventory(tid)
        if inventory["installs_elsewhere"]:
            raise TenantDeleteRefused(
                f"other tenants run bundles {tid!r} published; withdraw or uninstall them first",
                blocking=inventory["installs_elsewhere"],
            )
        redis.set(marker, json.dumps(inventory))

    from motet.core.distributed.plane_router import test_instance_url
    from motet.core.distributed.seats.roles import valkey_seat_id
    from motet.core.distributed.tenant_valkey_sleep import wake_cause, wake_if_asleep

    report: Dict[str, Any] = {"tenant_id": tid, "errors": []}
    # A disabled tenant's Valkey has usually gone to sleep; the steps below read it until the last one discards it.
    with wake_cause("tenant_purge"):
        wake_if_asleep(tid)
    own_valkey = "" if test_instance_url() else valkey_seat_id(tid)
    try:
        report["ingest"] = _final_ingest(tid)
    except Exception as exc:
        report["errors"].append(f"final ingest: {exc}")
    try:
        report["seats"] = discard_tenant_seats(tid, keep=own_valkey)
        report["errors"].extend(report["seats"].pop("errors", []))
    except Exception as exc:
        report["errors"].append(f"seats: {exc}")
    try:
        report["bucket_snapshots"] = purge_bucket_snapshots(tid)
        report["errors"].extend(report["bucket_snapshots"].pop("errors", []))
    except Exception as exc:
        report["errors"].append(f"bucket snapshots: {exc}")
    report["catalog_rows"] = purge_catalog(tid)
    vault_ids = [credential_id for _home, credential_id in get_vault_record().list_ids([tid])]
    report["vault_rows"] = get_vault_record().delete_home(tid)
    try:
        if forget_vault_copies(tid, vault_ids):
            report["errors"].append("vault: some Valkey copies of its rows could not be dropped")
    except Exception as exc:
        report["errors"].append(f"vault caches: {exc}")
    try:
        report["valkey"] = purge_valkey(
            redis, tid, service_account_refs=inventory["service_account_refs"], schedule_ids=inventory["schedule_ids"],
        )
    except Exception as exc:
        report["errors"].append(f"valkey: {exc}")
    report["change_log_rows"] = purge_change_log(tid)
    try:
        report["artifact_objects"] = purge_artifacts(tid)
    except Exception as exc:
        report["errors"].append(f"artifacts: {exc}")
    try:
        report["seat_log_objects"] = purge_seat_logs(tid)
    except Exception as exc:
        report["errors"].append(f"seat logs: {exc}")
    forget_cached_status(tid)
    try:
        report["identity_organization"] = remove_identity_organization(tid)
    except Exception as exc:
        logger.error("tenant_identity_organization_not_removed", tenant_id=tid, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        report["identity_organization"] = "kept"
        report["errors"].append(f"identity provider: {exc}")
    report["note"] = IDENTITY_NOTE if report["identity_organization"] in ("removed", "none") else KEYCLOAK_NOTE
    if report["errors"]:
        report["note"] += " Some steps failed: run the delete again to finish them."
    else:
        redis.delete(marker)
    logger.warning("tenant_deleted", tenant_id=tid, catalog_rows=report["catalog_rows"],
                   vault_rows=report["vault_rows"], errors=report["errors"])
    return report


__all__ = [
    "CATALOG_TABLES", "IDENTITY_NOTE", "KEYCLOAK_NOTE", "TenantDeleteRefused", "remove_identity_organization", "catalog_inventory", "delete_tenant", "deleting_key",
    "purge_catalog",
    "purge_artifacts", "purge_bucket_snapshots", "purge_change_log", "purge_seat_logs",
    "discard_tenant_valkey", "forget_platform_keys_of", "forget_vault_copies", "purge_platform_keys", "purge_valkey", "search_index_names", "discard_tenant_seats",
]
