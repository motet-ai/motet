"""
Motet - Tenant Compute Domain Commands

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Control-plane commands for tenant compute domains:

    - ``provision_tenant`` creates the tenant's catalog record and ``prod``
      motet when absent (which mints the tenant's encryption key), writes
      the domain record (tier, worker
      sizing, request budget), gets the tenant's
      function-discovery catalog ready (its index, its own manifest and its
      copy of the platform catalog blob), creates its artifact and memory
      search indexes, and marks the domain ready. Runs on the lifecycle management
      worker.
    - ``claim_tenant_worker`` converts the executing blank checkout-pool
      worker into a tenant worker (one-way): re-registers readiness with the
      tenant assignment, narrows event subscriptions, registers the
      tenant's MCP servers' tools, adopts the tenant discovery catalog, and
      loads the tenant's bundles. The caller targets a specific blank worker.
    - ``delete_tenant`` runs on a platform worker: deletes a disabled
      tenant everywhere (``motet.core.tenancy.tenant_purge``): seats and
      snapshots, catalog and vault rows, Valkey keys. Seat wakes and
      claims refuse a disabled tenant.
    - ``delete_project`` runs on a platform worker: deletes a disabled
      project and everything it holds
      (``motet.core.tenancy.project_purge``), its catalog row last.
    - ``ensure_tenant_seat`` runs on the lifecycle worker: wakes a
      Firecracker seat or claims a running blank, then
      returns the listening worker id. The platform, or the tenant's own
      seat (wake on demand) under its own tenant, may ask for it.
    - ``ensure_bundle_seat`` runs on the lifecycle worker: starts or wakes
      the tenant's one seat for a hosted bundle from the bundle's pinned
      worker image. Publish and wake on demand ask for it.
    - ``ensure_media_seat`` runs on the lifecycle worker: starts or wakes
      the tenant's media seats (the ``core.media`` component, the ``media``
      image). Wake on demand asks for it.
    - An MCP server seat's ensure and a workspace seat's ensure and
      release run on the lifecycle worker for the platform or for one of
      the tenant's own worker seats (for a workspace seat, the worker seat
      that owns it). A tenant releases only seats recorded as its own. An
      MCP server seat's release is the platform's alone.
    - ``announce_mcp_tools_changed`` runs on a platform worker for one of
      the tenant's own worker seats (or the platform): it publishes
      ``service_ready`` for a server the tenant has installed on the
      tenant's signal channel, where a worker's seat cannot publish, and
      then writes the server's entries in the tenant's tool search again
      from what its workers now register (``mcp_discovery.sync_server``).
      A sync that fails is logged and answered (``discovery``); the next
      announcement or publish of the server writes them.
    - ``discard_workspace_seat`` stops a workspace seat and forgets its
      volume (a fresh workspace after its call); a tenant discards only
      its own workspaces, and one already gone is a success.
    - ``discard_conversation_workspaces`` discards every workspace of
      deleted conversations (a conversation delete's), after writing their
      tombstones; a discard that fails is the idle pass's to retry. It
      also discards the MCP server seats of instances scoped to those
      conversations, running or hibernated, with their warm snapshots.
    - ``release_seat`` runs on a platform worker for the platform only:
      releases one seat with its role's usual outcome under its tenant's
      seat lock (``tenant_idle.release_seat``), or puts the tenant's own
      Valkey to sleep; a refusal and an unknown seat are answers
      (``status``), a failure raises.
    - ``tenant_domain_list`` returns every provisioned domain (platform callers
      only, like every command here that names another tenant), optionally with
      the live worker ids currently assigned to each tenant.

Dependencies:
    - motet.core.tenancy.caller: who may invoke each command (platform, or the tenant's own seat)
    - motet.core.tenancy.tenant_domains: domain catalog registry
    - motet.core.tools.tenant_catalog: discovery catalog materialization
    - motet.core.tenancy.search_indexes: the tenant's search indexes
    - motet.core.workers.worker_assignment: warm-pool claim orchestration
    - motet.core.commands.command_data_classes: data payload models

Usage:
    from motet.core.commands.builtin.tenancy import provision_tenant, ProvisionTenantData

    result = motet.do(provision_tenant, data=ProvisionTenantData(tenant_id="acme"))
    # {'tenant_id': 'acme', 'status': 'ready', 'tier': 'standard', ...}

Notes:
    - provision_tenant is idempotent: re-running refreshes the discovery
      catalog copy and updates sizing fields without touching tenant extras;
      an existing catalog record (its name included) is left as it is.
    - claim_tenant_worker must be dispatched with target_worker_id set to a
      blank pool worker; it fails loudly when the executing worker is not
      blank (checkout is one-way, so a claimed worker can never be reclaimed).
      It runs under the platform tenant or the tenant claimed, and only from
      a platform process (never an entry the Valkey gateway stamped).
    - Seat requests run under the requesting tenant, so their payloads and
      answers are encrypted under that tenant's key, not the platform's.
"""

from __future__ import annotations

from typing import Any, Dict

import structlog

from motet import motet
from motet.core.commands.command_data_classes import (
    ClaimTenantWorkerData,
    DiscardConversationWorkspacesData,
    DiscardWorkspaceSeatData,
    AnnounceMcpToolsChangedData,
    EnsureMcpServerSeatData,
    EnsureWorkspaceSeatData,
    ReleaseWorkspaceSeatData,
    EnsureBundleSeatData,
    EnsureDeviceBrokerSeatData,
    EnsureMediaSeatData,
    EnsureTenantSeatData,
    MoveTenantSeatsData,
    ProvisionTenantData,
    ReleaseMcpServerSeatData,
    DeleteProjectData,
    DeleteTenantData,
    ReleaseSeatData,
    ReleaseTenantSeatsData,
    RotateTenantKeyData,
    TenantDomainListData,
)
from motet.core.commands.decorator import MotetContext
from motet.core.tenancy.caller import (
    is_platform_caller,
    require_platform_caller,
    require_platform_or_seat_of,
    require_platform_process,
)
from motet.core.tenancy.tenant_status import require_tenant_enabled
from motet.core.distributed.tenant_keys import is_platform_tenant_id, normalize_tenant_id

logger = structlog.get_logger(__name__)


def _require_platform_worker(command: str) -> None:
    """Refuse unless this process is a platform worker: seat lifecycle runs only where the hosts are reached."""
    from motet.core.workers.worker_assignment import is_platform_worker

    if not is_platform_worker():
        raise RuntimeError(f"{command} must run on a platform worker.")


def _require_seat_of_tenant(seat_id: str, tenant_id: str, command: str) -> None:
    """A tenant releases only seats the registry records for it."""
    from motet.core.distributed.seats.registry import get_seat_registry

    record = get_seat_registry().get(seat_id)
    owner = normalize_tenant_id(getattr(record, "tenant_id", "")) if record is not None else ""
    if owner != normalize_tenant_id(tenant_id):
        raise PermissionError(f"{command}: seat {seat_id!r} is not tenant {tenant_id!r}'s")


@motet.command(
    description=(
        "Provision a tenant compute domain: catalog record, discovery catalog "
        "copy, and search indexes. Runs on a platform worker."
    ),
    timeout_seconds=120,
    rerun_safe=True,
)
def provision_tenant(data: ProvisionTenantData, motet: MotetContext) -> Dict[str, Any]:
    """
    Provision (or refresh) one tenant's compute domain.

    On a stack of tenant Valkey seats it first starts the tenant's own
    Valkey and maps it, since everything after is written there. Then it
    writes the domain record, gets the tenant discovery catalog ready (its
    index, its own manifest, its copy of the platform catalog blob; no
    re-embedding), creates its artifact and memory search indexes, and marks
    the domain ready. An index that cannot be created fails the command.

    Args:
        data: ProvisionTenantData with tenant id, tier, and sizing.

    Returns:
        Dict with the domain record and catalog materialization stats.
    """
    require_platform_caller(motet, "core.provision_tenant")
    from motet.core.tenancy.tenant_domains import (
        TenantDomainRegistry,
        ensure_tenant_catalog,
    )
    from motet.core.tools.tenant_catalog import materialize_tenant_catalog
    from motet.core.distributed.plane_router import test_instance_url
    from motet.core.distributed.tenant_valkeys import provision_tenant_valkey

    # Every tenant has a Valkey of its own (on a test stack, the test instance holds every tenant).
    if not is_platform_tenant_id(data.tenant_id) and not test_instance_url():
        valkey = provision_tenant_valkey(data.tenant_id)
        logger.info("provision_tenant_valkey_ready", tenant_id=valkey.tenant_id, seat_id=valkey.seat_id,
                    host_id=valkey.host_id)
    catalog_created = ensure_tenant_catalog(data.tenant_id)
    registry = TenantDomainRegistry()

    record = registry.upsert_domain(
        tenant_id=data.tenant_id,
        status="provisioning",
        tier=data.tier,
        desired_workers=data.desired_workers,
        slots_per_worker=data.slots_per_worker,
        requests_per_minute=data.requests_per_minute,
        media_seats=int(data.media_seats),
        idle_ttl_seconds=int(getattr(data, "idle_ttl_seconds", 0) or 0),
        audit_retention_days=getattr(data, "audit_retention_days", None),
        seat_log_retention_days=int(getattr(data, "seat_log_retention_days", 0) or 0),
        user_grant_mode=getattr(data, "user_grant_mode", None),
        workspace_storage_gib=getattr(data, "workspace_storage_gib", None),
        valkey_keep_awake=getattr(data, "valkey_keep_awake", None),
        max_size_class=getattr(data, "max_size_class", None),
        max_package_seats=getattr(data, "max_package_seats", None),
        seat_budget_gib=getattr(data, "seat_budget_gib", None),
    )

    catalog_stats: Dict[str, Any] = {}
    try:
        catalog_stats = materialize_tenant_catalog(record.tenant_id)
    except Exception as e:
        logger.error(
            "provision_tenant_catalog_materialize_failed",
            tenant_id=record.tenant_id,
            error=str(e),
            error_type=type(e).__name__,
            exc_info=True,
        )
        raise RuntimeError(
            f"Tenant {record.tenant_id} discovery catalog materialization failed: {e}"
        ) from e

    # The tenant's search indexes are the platform's to create: seats only
    # read and write documents under them. Without its memory index a tenant
    # learns no fact and finds no earlier conversation.
    from motet.core.tenancy.search_indexes import create_tenant_indexes

    indexes = create_tenant_indexes([record.tenant_id])[record.tenant_id]
    catalog_stats.update(indexes)
    missing = {name: outcome for name, outcome in indexes.items() if outcome != "ready"}
    if missing:
        raise RuntimeError(f"Tenant {record.tenant_id} search indexes could not be created: {missing}")

    # Its seats read its bundle-name index (the platform's shared installs) from the first turn.
    from motet.core.bundles.bundle_names import publish_indexes
    from motet.core.distributed.redis_manager import get_sync_redis_client

    publish_indexes(get_sync_redis_client("bundle_names"), [record.tenant_id])
    # And its copy of the platform data its seats read (the platform's workflows, the preview relay).
    from motet.core.tenancy.platform_copies import seed_tenant

    seed_tenant(record.tenant_id)

    registry.set_status(record.tenant_id, "ready")
    logger.info(
        "tenant_domain_provisioned",
        tenant_id=record.tenant_id,
        tier=record.tier,
        requested_by=data.requested_by,
        catalog_record_created=catalog_created,
        **catalog_stats,
    )

    refreshed = registry.get_domain(record.tenant_id)
    return {
        "domain": (refreshed or record).to_dict(),
        "catalog": catalog_stats,
    }


@motet.command(
    description=(
        "Claim this blank checkout-pool worker for a tenant (one-way checkout). "
        "Dispatch with target_worker_id set to the blank worker."
    ),
    timeout_seconds=300,
)
def claim_tenant_worker(data: ClaimTenantWorkerData, motet: MotetContext) -> Dict[str, Any]:
    """
    Convert the executing blank checkout-pool worker into a tenant worker.

    The claim is one-way: the worker re-registers with the tenant assignment,
    narrows its event subscriptions, registers the tenant's MCP servers' tools, adopts the
    tenant discovery catalog, and loads the tenant's bundles. It can never
    return to the blank pool; recycling means terminating the process.

    Args:
        data: ClaimTenantWorkerData with the tenant to claim for.

    Returns:
        Dict with the per-step claim results.
    """
    require_platform_process(motet, "core.claim_tenant_worker", data.tenant_id)
    require_tenant_enabled(data.tenant_id, "core.claim_tenant_worker")
    from motet.core.workers.worker_assignment import claim_tenant_assignment
    from motet.core.workers.worker_utils import get_worker_id

    worker_id = get_worker_id()
    logger.info(
        "claim_tenant_worker_requested",
        worker_id=worker_id,
        tenant_id=data.tenant_id,
        requested_by=data.requested_by,
    )
    steps = claim_tenant_assignment(data.tenant_id, worker_id=worker_id)
    return {"worker_id": worker_id, **steps}


@motet.command(
    description=(
        "Wake the MCP server seat (its own microVM) that serves one MCP instance and "
        "return its id and the secret of its stream link. Runs on a platform worker."
    ),
    timeout_seconds=300,
)
def ensure_mcp_server_seat(data: EnsureMcpServerSeatData, motet: MotetContext) -> Dict[str, Any]:
    """Start or wake the seat of one MCP instance, for the platform or one of the tenant's worker seats."""
    require_platform_or_seat_of(motet, "core.ensure_mcp_server_seat", data.tenant_id, role="worker")
    require_tenant_enabled(data.tenant_id, "core.ensure_mcp_server_seat")
    from motet.core.distributed.seats.tenant import ensure_mcp_server_seat as _ensure

    _require_platform_worker("ensure_mcp_server_seat")
    return _ensure(
        service_id=data.service_id, instance_key=data.instance_key, tenant_id=data.tenant_id,
        bundle_publisher=data.bundle_publisher, bundle_version=data.bundle_version, warm=data.warm,
        entry_revision=data.entry_revision,
    )


@motet.command(
    description=(
        "Tell an organization's running workers to register one installed MCP server's tools again, after a "
        "worker stored what the running server lists or the organization changed its trust in the server, and "
        "bring the server's entries in the organization's tool search in step. Runs on a platform worker."
    ),
    timeout_seconds=60,
)
def announce_mcp_tools_changed(data: AnnounceMcpToolsChangedData, motet: MotetContext) -> Dict[str, Any]:
    """Publish ``service_ready`` for one server on its organization's signal channel, for the platform or one of
    the organization's worker seats, and only for a server the organization has installed; then write the server's
    entries in the organization's discovery catalog from the list its workers register (``discovery`` in the
    answer: what that did)."""
    require_platform_or_seat_of(motet, "core.announce_mcp_tools_changed", data.tenant_id, role="worker")
    require_tenant_enabled(data.tenant_id, "core.announce_mcp_tools_changed")
    _require_platform_worker("announce_mcp_tools_changed")
    from motet.core.bundles.mcp_installs import announce_installed, installed_mcp_services

    if data.service_id not in installed_mcp_services(data.tenant_id, fresh=True):
        raise PermissionError(
            f"core.announce_mcp_tools_changed: {data.service_id!r} is not installed for {data.tenant_id!r}")
    signals = announce_installed(data.tenant_id, [data.service_id], [])
    # The workers first (what is callable), then the tool search: its new text is embedded here.
    try:
        from motet.core.bundles import mcp_discovery
        from motet.core.distributed.redis_manager import get_sync_redis_client

        discovery = mcp_discovery.sync_server(get_sync_redis_client("bundle_discovery"), data.tenant_id,
                                              data.service_id)
    except Exception as exc:
        logger.error("mcp_tools_changed_discovery_failed", tenant_id=data.tenant_id, service_id=data.service_id,
                     error=str(exc), error_type=type(exc).__name__, exc_info=True)
        discovery = f"failed: {type(exc).__name__}"
    logger.info("mcp_tools_changed_announced", tenant_id=data.tenant_id, service_id=data.service_id, signals=signals,
                discovery=discovery)
    return {"tenant_id": data.tenant_id, "service_id": data.service_id, "signals": signals, "discovery": discovery}


@motet.command(
    description=(
        "Release the MCP server seat of one MCP instance: hibernated where its host can and keep_memory asks, "
        "else discarded. A platform operation: a tenant's seats cannot send it. Runs on a platform worker."
    ),
    timeout_seconds=120,
)
def release_mcp_server_seat(data: ReleaseMcpServerSeatData, motet: MotetContext) -> Dict[str, Any]:
    """Release one MCP server seat, for the platform only: a worker starts these seats and never stops them."""
    require_platform_caller(motet, "core.release_mcp_server_seat")
    from motet.core.distributed.seats.tenant import release_mcp_server_seat as _release

    _require_platform_worker("release_mcp_server_seat")
    return _release(seat_id=data.seat_id, tenant_id=data.tenant_id, keep_memory=data.keep_memory,
                    generation=data.generation)


@motet.command(
    description=(
        "Wake the workspace seat (its own microVM with a persistent volume) for one workspace "
        "tuple and return the link its owning worker seat connects to. Runs on a platform worker."
    ),
    timeout_seconds=300,
)
def ensure_workspace_seat(data: EnsureWorkspaceSeatData, motet: MotetContext) -> Dict[str, Any]:
    """Seat-roles note §3.13: the worker never calls the host; this does."""
    # The owning worker seat itself, or the platform.
    require_platform_or_seat_of(
        motet, "core.ensure_workspace_seat", data.tenant_id, role="worker", seat_id=data.owner_seat_id,
    )
    require_tenant_enabled(data.tenant_id, "core.ensure_workspace_seat")
    from motet.core.distributed.seats.tenant import ensure_workspace_seat as _ensure

    _require_platform_worker("ensure_workspace_seat")
    return _ensure(
        tenant_id=data.tenant_id, conversation_id=data.conversation_id, bundle_id=data.bundle_id,
        skill_name=data.skill_name, image_stack=data.image_stack, owner_seat_id=data.owner_seat_id,
        oci_image_ref=data.oci_image_ref, call_id=data.call_id, network=data.network, workspace_id=data.workspace_id,
    )


@motet.command(
    description=(
        "Release one workspace seat: hibernated where its host can and keep_memory asks, else stopped; its volume "
        "stays. Runs on a platform worker."
    ),
    timeout_seconds=120,
)
def release_workspace_seat(data: ReleaseWorkspaceSeatData, motet: MotetContext) -> Dict[str, Any]:
    require_platform_or_seat_of(motet, "core.release_workspace_seat", data.tenant_id, role="worker")
    if not is_platform_caller(motet):
        _require_seat_of_tenant(data.seat_id, data.tenant_id, "core.release_workspace_seat")
    from motet.core.distributed.seats.tenant import release_workspace_seat as _release

    _require_platform_worker("release_workspace_seat")
    return _release(seat_id=data.seat_id, tenant_id=data.tenant_id, keep_memory=data.keep_memory,
                    generation=data.generation)


@motet.command(
    description=(
        "Stop a workspace seat and forget its volume (never a golden); its record is retired. "
        "A fresh workspace is discarded this way after its call. Runs on a platform worker."
    ),
    timeout_seconds=120,
    rerun_safe=True,
)
def discard_workspace_seat(data: DiscardWorkspaceSeatData, motet: MotetContext) -> Dict[str, Any]:
    """The owning worker seat, or the platform, discards a workspace of its tenant; one already gone is a success."""
    require_platform_or_seat_of(motet, "core.discard_workspace_seat", data.tenant_id, role="worker")
    from motet.core.distributed.seats.tenant import discard_workspace_seat as _discard

    _require_platform_worker("discard_workspace_seat")
    return _discard(seat_id=data.seat_id, tenant_id=data.tenant_id, generation=data.generation)


@motet.command(
    description=(
        "Discard every workspace of deleted conversations, seat and volume: the conversation's own, each skill's "
        "and a call's. Their tombstones are written first, so no workspace is made for them again and a discard "
        "that fails is retried by the idle pass. Also discards the MCP server seats of instances scoped to those "
        "conversations, running or hibernated, with their warm snapshots. Runs on a platform worker."
    ),
    timeout_seconds=300,
    rerun_safe=True,
)
def discard_conversation_workspaces(data: DiscardConversationWorkspacesData, motet: MotetContext) -> Dict[str, Any]:
    """A tenant's worker seat (its conversation delete), or the platform, discards that tenant's conversations' workspaces and MCP server seats."""
    require_platform_or_seat_of(motet, "core.discard_conversation_workspaces", data.tenant_id, role="worker")
    from motet.core.distributed.seats.tenant import discard_conversation_workspaces as _discard

    _require_platform_worker("discard_conversation_workspaces")
    return _discard(tenant_id=data.tenant_id, conversation_ids=list(data.conversation_ids))


@motet.command(
    description=(
        "Delete a disabled tenant everywhere: its seats and snapshots, catalog and vault rows (its encryption key "
        "among them) and Valkey keys. The audit record and spend history stay until their retention. Refused "
        "unless the tenant is disabled and no other tenant runs a bundle it published. Runs on a platform worker."
    ),
    timeout_seconds=600,
    rerun_safe=True,
)
def delete_tenant(data: DeleteTenantData, motet: MotetContext) -> Dict[str, Any]:
    require_platform_caller(motet, "core.delete_tenant")
    from motet.core.tenancy.tenant_purge import TenantDeleteRefused, delete_tenant as _delete

    _require_platform_worker("delete_tenant")
    try:
        report = _delete(data.tenant_id)
    except TenantDeleteRefused as exc:
        raise PermissionError(str(exc) + (f": {', '.join(exc.blocking)}" if exc.blocking else "")) from exc
    report["requested_by"] = data.requested_by
    return report


@motet.command(
    description=(
        "Delete a disabled project and everything it holds: its memory, conversations and their workspaces, files, "
        "MCP sign-in tokens and Lockbox entries, checkpoints, bundle state, schedules, service accounts and settings; "
        "its catalog row last. A step that fails is reported and the project stays (disabled) for the delete to be "
        "run again. Refused for the default project and one that is not disabled. Runs on a platform worker."
    ),
    timeout_seconds=600,
    rerun_safe=True,
)
def delete_project(data: DeleteProjectData, motet: MotetContext) -> Dict[str, Any]:
    require_platform_caller(motet, "core.delete_project")
    from motet.core.memory.valkey_vector_store import delete_only_store
    from motet.core.tenancy.project_purge import ProjectDeleteRefused, delete_project as _delete

    _require_platform_worker("delete_project")
    try:
        # The platform worker has no embedding service and so no memory vector store of its own.
        return _delete(data.tenant_id, data.project_id, vector_store=delete_only_store(),
                       requested_by=data.requested_by or "")
    except ProjectDeleteRefused as exc:
        raise PermissionError(str(exc)) from exc


@motet.command(
    description=(
        "Release a tenant's seats: to zero (one worker hibernated where its host keeps memory, the others "
        "discarded, then its MCP server seats) "
        "or down to `keep` workers. The operator's verb for what the idle sweep does on its own. "
        "Runs on a platform worker."
    ),
    timeout_seconds=600,
    rerun_safe=True,
)
def release_tenant_seats(data: ReleaseTenantSeatsData, motet: MotetContext) -> Dict[str, Any]:
    require_platform_caller(motet, "core.release_tenant_seats")
    from motet.core.distributed.tenant_idle import release_tenant

    _require_platform_worker("release_tenant_seats")
    reason = (data.reason or "operator").strip()
    if data.requested_by:
        reason = f"{reason} ({data.requested_by})"
    if data.include_valkey and int(data.keep or 0):
        raise ValueError("include_valkey releases to zero: keep must be 0")
    # An operator waits for a wake in progress rather than being told "busy".
    return release_tenant(data.tenant_id, reason=reason, wait_seconds=60.0, keep=int(data.keep or 0),
                          include_valkey=bool(data.include_valkey), valkey_wait_seconds=float(data.valkey_wait_seconds))


@motet.command(
    description=(
        "Rotate an organization's encryption key. Routine: a new key wraps new records, the old one is kept as "
        "a version so everything stays readable, nothing goes offline. Emergency (`emergency`): also releases "
        "every seat of the organization and moves its search and workspace authority to the new key before "
        "any seat starts again. Answers status rotated or refused (with the reason). Runs on a platform worker."
    ),
    timeout_seconds=3600,
)
def rotate_tenant_key(data: RotateTenantKeyData, motet: MotetContext) -> Dict[str, Any]:
    require_platform_caller(motet, "core.rotate_tenant_key")
    from motet.core.security.tenant_key_rotation import RotationRefused, rotate_tenant_key as rotate

    _require_platform_worker("rotate_tenant_key")
    reason = (data.reason or "operator").strip()
    if data.requested_by:
        reason = f"{reason} ({data.requested_by})"
    try:
        result = rotate(data.tenant_id, emergency=bool(data.emergency), reason=reason)
    except RotationRefused as exc:
        logger.info("tenant_key_rotation_refused", tenant_id=data.tenant_id, requested_by=data.requested_by,
                    reason=str(exc))
        return {"status": "refused", "tenant_id": normalize_tenant_id(data.tenant_id), "reason": str(exc)}
    return {"status": "rotated", **result.as_dict()}


@motet.command(
    description=(
        "Release one seat with its role's usual outcome, under its tenant's seat lock: a worker, "
        "an MCP server, workspace, bundle, media or device broker seat, or the tenant's own "
        "Valkey (put to sleep). Answers status released, refused (with the reason) or unknown. "
        "Runs on a platform worker."
    ),
    timeout_seconds=900,
)
def release_seat(data: ReleaseSeatData, motet: MotetContext) -> Dict[str, Any]:
    require_platform_caller(motet, "core.release_seat")
    from motet.core.distributed.seats.tenant import SeatLockBusy, SeatReleaseRefused
    from motet.core.distributed.tenant_idle import SeatUnknown, release_seat as release_one

    _require_platform_worker("release_seat")
    reason = (data.reason or "operator").strip()
    if data.requested_by:
        reason = f"{reason} ({data.requested_by})"
    try:
        report = release_one(data.seat_id, reason=reason, requested_by=data.requested_by or "", wait_seconds=60.0,
                             valkey_wait_seconds=float(data.valkey_wait_seconds))
    except SeatUnknown as exc:
        return {"status": "unknown", "seat_id": data.seat_id, "reason": str(exc)}
    except (SeatReleaseRefused, SeatLockBusy) as exc:
        logger.info("seat_release_refused", seat_id=data.seat_id, requested_by=data.requested_by, reason=str(exc))
        return {"status": "refused", "seat_id": data.seat_id, "reason": str(exc)}
    return {"status": "released", **report}


@motet.command(
    description=(
        "Move a tenant to another seat host: release every seat and put its Valkey to sleep, have each host push the seat's "
        "version and volume to the bucket, and re-home the records to the target (the least loaded "
        "active host when none is named), which fetches the Valkey's files before it takes the Valkey and the others' "
        "on their next wakes. Every released seat "
        "moves or none does: when one push is not in the bucket in time, or the Valkey or another seat stays up, the answer says not_moved "
        "and which seats, and running the move again finishes it. "
        "Runs on a platform worker."
    ),
    timeout_seconds=900,
)
def move_tenant_seats(data: MoveTenantSeatsData, motet: MotetContext) -> Dict[str, Any]:
    require_platform_caller(motet, "core.move_tenant_seats")
    from motet.core.distributed.tenant_idle import move_tenant

    _require_platform_worker("move_tenant_seats")
    reason = (data.reason or "operator").strip()
    if data.requested_by:
        reason = f"{reason} ({data.requested_by})"
    return move_tenant(data.tenant_id, data.host_id, reason=reason, wait_seconds=60.0, push_wait_seconds=float(data.push_wait_seconds))


@motet.command(
    description=(
        "Wake or claim one worker seat for a tenant compute domain. "
        "Runs on a platform worker."
    ),
    timeout_seconds=600,
    rerun_safe=True,
)
def ensure_tenant_seat(data: EnsureTenantSeatData, motet: MotetContext) -> Dict[str, Any]:
    """
    Ensure a listening worker is assigned to the tenant.

    Firecracker: wake a worker seat. A tenant shelf snapshot restores already claimed; a blank restore is
    followed by a pinned ``claim_tenant_worker``. Docker: claim an
    already-running blank worker.

    Args:
        data: EnsureTenantSeatData with tenant id and optional seat id.
        motet: MotetContext used to pin claim at the new blank seat.

    Returns:
        Dict with worker_id, path, and start/claim details.
    """
    require_platform_or_seat_of(motet, "core.ensure_tenant_seat", data.tenant_id)
    require_tenant_enabled(data.tenant_id, "core.ensure_tenant_seat")
    if not is_platform_caller(motet) and data.worker_id:
        # A tenant asks for its tenant to be served; which seat is the platform's call.
        raise PermissionError("core.ensure_tenant_seat: worker_id is for platform callers")
    from motet.core.distributed.seats.tenant import ensure_tenant_seat as _ensure

    _require_platform_worker("ensure_tenant_seat")

    def _claim_blank(seat_id: str, tenant_id: str) -> Dict[str, Any]:
        # Under the tenant being claimed: a leased seat is refused the
        # platform's key, so it could not seal a platform-tenant answer.
        from motet.core.commands.distributed import child_for_tenant

        claimed: Dict[str, Any] = motet.do(child_for_tenant(
            motet, claim_tenant_worker, tenant_id,
            ClaimTenantWorkerData(tenant_id=tenant_id, requested_by=data.requested_by),
            target_worker_id=seat_id,
        ))
        return claimed

    wait_timeout = max(float(data.timeout_seconds) - 30.0, 30.0)
    return _ensure(
        tenant_id=data.tenant_id,
        worker_id=data.worker_id,
        requested_by=data.requested_by,
        claim_blank=_claim_blank,
        wait_timeout_seconds=wait_timeout,
    )


@motet.command(
    description=(
        "Start or wake a tenant's seat for one hosted bundle from the bundle's pinned worker image. "
        "Runs on a platform worker."
    ),
    timeout_seconds=300,
    rerun_safe=True,
)
def ensure_bundle_seat(data: EnsureBundleSeatData, motet: MotetContext) -> Dict[str, Any]:
    """
    Ensure the tenant's seat for a hosted bundle is running and takes work.

    One seat per (tenant, bundle); a seat running an older pin is re-minted.
    A tenant's own seats may ask (wake on demand) for their tenant only.

    Args:
        data: EnsureBundleSeatData with the tenant and the hosted bundle.
        motet: MotetContext identifying the caller.

    Returns:
        Dict with worker_id (the seat id), image_ref, path and start details.
    """
    require_platform_or_seat_of(motet, "core.ensure_bundle_seat", data.tenant_id)
    require_tenant_enabled(data.tenant_id, "core.ensure_bundle_seat")
    from motet.core.distributed.seats.tenant import ensure_bundle_seat as _ensure

    _require_platform_worker("ensure_bundle_seat")
    return _ensure(
        tenant_id=data.tenant_id,
        bundle_id=data.bundle_id,
        requested_by=data.requested_by,
        wait_timeout_seconds=max(float(data.timeout_seconds) - 30.0, 30.0),
    )


@motet.command(
    description=(
        "Start or wake a tenant's media seats, which run the core.media component (video derivation). "
        "Runs on a platform worker."
    ),
    timeout_seconds=300,
    rerun_safe=True,
)
def ensure_media_seat(data: EnsureMediaSeatData, motet: MotetContext) -> Dict[str, Any]:
    """
    Ensure the tenant's media seats are running and take work.

    The tenant's record names how many (``media_seats``, default 1). A
    tenant's own seats may ask (wake on demand) for their tenant only.

    Args:
        data: EnsureMediaSeatData with the tenant.
        motet: MotetContext identifying the caller.

    Returns:
        Dict with the tenant, its media seat ids and each start's details.
    """
    require_platform_or_seat_of(motet, "core.ensure_media_seat", data.tenant_id)
    require_tenant_enabled(data.tenant_id, "core.ensure_media_seat")
    from motet.core.distributed.seats.tenant import ensure_media_seats as _ensure

    _require_platform_worker("ensure_media_seat")
    return _ensure(
        tenant_id=data.tenant_id,
        requested_by=data.requested_by,
        wait_timeout_seconds=max(float(data.timeout_seconds) - 30.0, 30.0),
    )


@motet.command(
    description=(
        "Start or wake a tenant's device broker seat, which holds the tenant's device links and runs the "
        "core.device component. Runs on a platform worker."
    ),
    timeout_seconds=300,
    rerun_safe=True,
)
def ensure_device_broker_seat(data: EnsureDeviceBrokerSeatData, motet: MotetContext) -> Dict[str, Any]:
    """
    Ensure the tenant's device broker seat is running and takes work.

    One per tenant. A tenant's own seats may ask (wake on demand) for their
    tenant only.

    Args:
        data: EnsureDeviceBrokerSeatData with the tenant.
        motet: MotetContext identifying the caller.

    Returns:
        Dict with the tenant, the broker's seat id and its start's details.
    """
    require_platform_or_seat_of(motet, "core.ensure_device_broker_seat", data.tenant_id)
    require_tenant_enabled(data.tenant_id, "core.ensure_device_broker_seat")
    from motet.core.distributed.seats.tenant import ensure_device_broker_seat as _ensure

    _require_platform_worker("ensure_device_broker_seat")
    return _ensure(
        tenant_id=data.tenant_id,
        requested_by=data.requested_by,
        wait_timeout_seconds=max(float(data.timeout_seconds) - 30.0, 30.0),
    )


@motet.command(
    description="List tenant compute domains with sizing, status, and assigned workers.",
    timeout_seconds=30,
)
def tenant_domain_list(data: TenantDomainListData, motet: MotetContext) -> Dict[str, Any]:
    """
    List every provisioned tenant compute domain (platform callers only).

    Args:
        data: TenantDomainListData; include_workers adds live worker ids per tenant.
        motet: MotetContext; the envelope's tenant must be the platform's.

    Returns:
        Dict with the domain records (and per-tenant assigned worker ids).
    """
    require_platform_caller(motet, "core.tenant_domain_list")
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry

    domains = [record.to_dict() for record in TenantDomainRegistry().list_domains()]

    if data.include_workers and domains:
        try:
            from motet.core.distributed.worker_readiness import get_readiness_service

            workers = get_readiness_service().get_all_workers()
            by_tenant: Dict[str, list] = {}
            blank_pool: list = []
            for wid, info in workers.items():
                assigned = getattr(info, "assigned_tenant_id", None)
                if assigned == "unassigned":
                    blank_pool.append(wid)
                elif assigned:
                    by_tenant.setdefault(assigned, []).append(wid)
            for domain in domains:
                domain["assigned_workers"] = sorted(by_tenant.get(domain["tenant_id"], []))
            return {
                "domains": domains,
                "count": len(domains),
                "blank_pool_workers": sorted(blank_pool),
            }
        except Exception as e:
            logger.warning("tenant_domain_list_workers_failed", error=str(e))

    return {"domains": domains, "count": len(domains)}
