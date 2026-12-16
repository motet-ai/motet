"""
Motet - Bundle Sync (AI Worker Side)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    A worker converges on the bundle installs of the registries it reads.
    The deployer writes an install and bumps the owner's generation; each
    worker brings its loaded bundles to what is installed and writes one
    report row, ``{owner}:bundle_registry:loaded:{worker}``, with the
    generation it reached and what it holds. No command carries a bundle
    to a worker.

    ``sync_installs(reason)`` is the one entry point. It runs at a worker's
    start, at a claim, at a seat's resume, when a registry notice arrives
    (``bundle_registry_changed`` on the event bus; ``BundleRegistryObserver``),
    and when the poll sees a generation move or a bundle this worker failed
    to load (``start_bundle_sync``): a failed load (an unreachable API at a
    wake, for one) is tried again every poll, and a resume does not stop
    at an unchanged generation while one is failed. It:

    - loads each install this worker may load (``worker_may_load_bundle``)
      that it does not hold at that version: the tree from disk when the
      version marker matches, from the ``hot:<path>`` tree for a hot
      install, else from the package in the entry's registry, checked
      against its hash (on a leased seat the packages of one sync are
      fetched at once first); all-or-nothing per bundle, the previous tree
      put back on failure;
    - on a standard worker, takes a ``tools``, ``mcp`` or ``skills`` bundle
      from the catalog it read with the install, without the package
      (``_bring_up_from_catalog``, reported with ``source: catalog``): a
      ``tools`` bundle's commands and tools as proxies from its
      descriptors; nothing of an ``mcp`` bundle (its tools register from the tenant's
      installed servers and its server runs in its own seat); a ``skills`` bundle's skills from the
      catalog's ``skills``, whose files are fetched the first time a skill's
      files are read (``RegisteredSkill.files_ready``). A claim fetches only
      ``app`` packages;
    - loads ``tools`` bundles first, then ``mcp`` and ``skills``, then
      ``app`` bundles (by id within a type), so the commands an app
      bundle's agents name as turn hooks are registered when they load;
    - drops what it holds and is no longer installed;
    - on a bundle worker, refreshes the proxies for the tenant's other
      bundles;
    - reports each bundle as loaded (with its registered names: the ack a
      deploy reads) or failed (with the error).

    A worker never imports a bundle's code. A bundle loads in one of two
    ways (``hosting.bundle_load_mode``). Its own bundle seat loads config
    and starts the bundle process, which runs its commands and tools.
    Every other worker registers the commands and tools as proxies from the
    catalog's ``hosted_descriptors``, which publish stores from describe
    before it sends the notice; a bundle without code has none. A version
    with code whose catalog has no descriptors fails to load. On a
    Firecracker bundle seat a version pinned to another image than the
    packages disk the seat binds is refused before the tree is touched
    (``BundleLoadRefused``, logged ``bundle_sync_packages_disk_mismatch``):
    the seat keeps the version it holds and the platform re-mints it on the
    new pin.

    A deploy that wrote a bundle's discovery source sends a ``discovery``
    notice; the worker adopts the catalog into its discovery store
    (``bundle_discovery.schedule_adopt``).

Dependencies:
    - motet.core.bundles.bundle_registry / registry_views: installs, generations, reports
    - motet.core.bundles.bundle_artifact: package unpacking
    - motet.core.bundles.bundle_catalog: the catalog
    - motet.core.skills.registry: skills registered from a skills bundle's catalog
    - motet.core.commands.command_type_registry: CommandTypeRegistry
    - motet.core.tools.registry: Tool registry
    - motet.core.bundles.hosting / hosted_proxies: hosted load mode and proxies
    - motet.core.bundles.tenant_proxies: a bundle worker's proxies for the
      tenant's other bundles
    - motet.core.bundles.bundle_discovery: adopting a catalog a deploy wrote
    - motet.core.bundles.lifecycle_hooks: on_wake after a start, claim or
      resume (the bundle processes' hooks)
    - motet.core.workers.event_observer_manager / observers: the registry notice
    - motet.core.workers.concurrency_primitives: the sync thread, lock and poll

Usage:
    from motet.core.bundles.bundle_reload import sync_installs, start_bundle_sync

    sync_installs("startup")   # at worker start; "claim" / "resume" likewise
    start_bundle_sync()        # then listen for notices and poll the generation

Notes:
    - Worker must have a writable PLUGIN_ROOT (default: /tmp/imf_bundles or MOTET_PLUGIN_ROOT).
    - Commands, tools, and workflows are registered under namespaced keys: bundle_id.name.
    - One sync runs at a time; a notice that arrives during one runs another when it ends.
    - A bundle held as failed to load keeps its reason; ``load_failure_error`` turns it into the
      ``BundleLoadFailedError`` a call of the bundle's command or tool gets on this worker.
    - The poll (``MOTET_BUNDLE_SYNC_POLL_SECONDS``, default 60) reads one key per
      registry; when nothing moved it keeps the report row standing. A seat's
      snapshot quiesce pauses it (``register_snapshot_unsafe``) until the wake's sync.
    - A bundle's config/mcp.yaml is not loaded: an MCP server is an ``mcp``
      bundle of its own, and lint refuses ``services:`` there.
    - A bundle's routing/ directory is not loaded; lint refuses one.
"""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import structlog

from motet.core.bundles.hosting import LOAD_DECLARATIVE, LOAD_SEAT, BundleLoadFailedError, bundle_load_mode
from motet.core.distributed.snapshot_state import register_snapshot_unsafe
from motet.core.utils.env import env_float
from motet.core.workers.concurrency_primitives import WorkerEvent, WorkerLock, WorkerThread, worker_sleep
from motet.core.workers.observers import Event, EventFilter, Observer
from motet.core.distributed.tenant_keys import normalize_tenant_id
from motet_sdk.bundle_types import TYPE_MCP, TYPE_SKILLS, TYPE_TOOLS, declared_namespace, declared_type
logger = structlog.get_logger(__name__)

PLUGIN_ROOT = Path(os.getenv("MOTET_PLUGIN_ROOT", "/tmp/imf_bundles"))
# Which bundle registered each workflow and model profile on this worker ({kind: {name: bundle}}): those
# registries record no bundle of their own, and unload and prune go by bundle, never by name prefix.
_owners: Dict[str, Dict[str, str]] = {"workflows": {}, "models": {}}


def _owned(kind: str, bundle_id: str) -> List[str]:
    return sorted(name for name, owner in _owners[kind].items() if owner == bundle_id)


# ---------------------------------------------------------------------------
# Tenant compute domain gate (ADR-0151)
# ---------------------------------------------------------------------------


def worker_may_load_bundle(
    targeting_raw: Optional[Any],
    *,
    bundle_id: Optional[str] = None,
    worker_id: Optional[str] = None,
) -> Tuple[bool, str]:
    """
    Whether this worker process may load a bundle with the given targeting.

    Enforces the tenant compute domain contract (ADR-0151):

    - Blank warm-checkout-pool workers load no bundles at all.
    - A bundle targeted at ``tenant_ids`` loads only on workers assigned to
      one of those tenants. Platform workers never load tenant bundles. A
      fleet process that is not a worker (no assignment: the API) serves
      every tenant and loads them.
    - ``worker_ids`` targeting is honored the same way by a worker's sync
      as by the deploy.
    - A bundle worker (``MOTET_WORKER_BUNDLE_ID``) loads only its own bundle.
      Standard workers load a hosted bundle without its command and tool code.

    - A worker whose assignment cannot be read loads nothing, and a bundle
      whose targeting cannot be parsed is not loaded (both fail closed).

    Returns (allowed, reason). ``reason`` explains a refusal for logging.
    """
    from motet.core.workers.worker_assignment import (
        get_worker_assignment,
        ASSIGNMENT_PLATFORM,
        ASSIGNMENT_UNASSIGNED,
    )

    try:
        assignment = get_worker_assignment()
    except Exception as exc:
        logger.error("bundle_load_assignment_unreadable", bundle_id=bundle_id, worker_id=worker_id,
                     error=str(exc), error_type=type(exc).__name__, exc_info=True)
        return False, "worker assignment unreadable; no bundle loads"

    if assignment == ASSIGNMENT_UNASSIGNED:
        return False, "blank checkout-pool worker loads no bundles until claimed"

    from motet.core.bundles.hosting import worker_bundle_id

    own_bundle = worker_bundle_id()
    if own_bundle and bundle_id != own_bundle:
        return False, f"bundle worker for '{own_bundle}' loads only that bundle"

    targeting = None
    if targeting_raw:
        try:
            from motet.core.bundles.deploy_models import BundleTargeting

            if isinstance(targeting_raw, BundleTargeting):
                targeting = targeting_raw
            else:
                targeting = BundleTargeting(**dict(targeting_raw))
        except Exception as exc:
            logger.warning("bundle_targeting_unreadable", bundle_id=bundle_id, error=str(exc),
                           error_type=type(exc).__name__, note="not loaded (never treated as untargeted)")
            return False, "bundle targeting unreadable"

    if targeting is None:
        return True, "untargeted bundle"

    tenant_ids = [normalize_tenant_id(t) for t in (targeting.tenant_ids or []) if normalize_tenant_id(t)]
    if tenant_ids:
        if assignment == ASSIGNMENT_PLATFORM:
            return False, "platform workers never load tenant-targeted bundles"
        if assignment is not None and assignment not in tenant_ids:
            return False, (
                f"worker assigned to tenant '{assignment}' but bundle targets {tenant_ids}"
            )
        # assignment matches, or a fleet process that is not a worker.

    if targeting.worker_ids and worker_id and worker_id not in targeting.worker_ids:
        return False, f"worker '{worker_id}' not in targeted worker_ids"

    return True, "targeting satisfied"


# ---------------------------------------------------------------------------
# Converging on the registry
# ---------------------------------------------------------------------------

REGISTRY_CHANGED_EVENT = "bundle_registry_changed"
REDIS_CLIENT_ID = "bundle_sync"
SYNC_POLL_ENV = "MOTET_BUNDLE_SYNC_POLL_SECONDS"
DEFAULT_SYNC_POLL_SECONDS = 60.0
# The reasons after which the loaded bundles are about to take work.
WAKE_REASONS = frozenset({"startup", "claim", "resume"})
LOAD_LOADED = "loaded"
LOAD_FAILED = "failed"


class BundleLoadRefused(RuntimeError):
    """A load this worker must not do: another publisher's code in this process."""


def _refuse_other_packages_disk(redis_client: Any, bundle_id: str, entry: Dict[str, Any]) -> None:
    """On a Firecracker bundle seat, raise unless ``entry``'s version is pinned to the packages disk the seat binds.

    The seat keeps the version it holds (old code on its own packages)
    and reports this one failed, so a deploy never counts it as
    converged; the platform re-mints the seat on the new pin. A seat that
    knows no disk (a Docker pair, a Compose worker) is not checked here.
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.hosting import packages_disk_refusal, seat_packages_disk

    held = seat_packages_disk()
    if not held:
        return
    bundle_version = str(entry.get("bundle_version") or "")
    owner = str(entry.get("owner") or "") or None
    package = registry.get_package(redis_client, owner, bundle_id, bundle_version)
    refusal = packages_disk_refusal(package.catalog if package is not None else None, held)
    if not refusal:
        return
    logger.error("bundle_sync_packages_disk_mismatch", bundle_id=bundle_id, bundle_version=bundle_version,
                 owner=owner, held=held, error=refusal)
    raise BundleLoadRefused(f"bundle '{bundle_id}' version '{bundle_version}': {refusal}")


_sync_lock = WorkerLock()
_state_lock = WorkerLock()
# Bundle id to the report entry of what this process holds of it.
_held: Dict[str, Dict[str, Any]] = {}
# Owner to the generation this process last converged on.
_seen_generations: Dict[str, str] = {}
_running = False
_pending = False
_started = False
# Set while the process quiesces for a snapshot: the poll opens no client until the next sync.
_paused = WorkerEvent()


def _failed_loads() -> List[str]:
    """Bundles this worker holds as failed to load: the next poll or resume tries them again."""
    with _state_lock:
        return sorted(b for b, held in _held.items() if held.get("load_status") == LOAD_FAILED)


def load_failure_error(name: str, command_type: str = "") -> Optional[BundleLoadFailedError]:
    """Why ``name`` (a bundle's command, or its tool when ``command_type`` is ``core.tool_execution``) cannot run here.

    None unless this worker holds the bundle ``name`` belongs to as failed
    to load; then the error names the version, this worker and the load's
    reason, which the caller sees in place of "Unknown command type" or
    "not found in registry".
    """
    from motet.core.bundles.hosting import bundle_of_call
    from motet.core.workers.worker_utils import get_worker_id

    bundle_id = bundle_of_call(command_type or name, {"tool_name": name} if command_type else None)
    if not bundle_id:
        return None
    with _state_lock:
        held = dict(_held.get(bundle_id) or {})
    if held.get("load_status") != LOAD_FAILED:
        return None
    return BundleLoadFailedError(name, bundle_id, str(held.get("bundle_version") or ""), get_worker_id() or "",
                                 str(held.get("error") or ""))


def poll_seconds() -> float:
    return env_float(SYNC_POLL_ENV, DEFAULT_SYNC_POLL_SECONDS)


def _sync_owners(redis_client: Any) -> List[str]:
    """The registries this process converges on: none while it sits in the blank pool."""
    from motet.core.bundles.registry_views import read_owners
    from motet.core.workers.worker_assignment import is_blank_pool_worker

    if is_blank_pool_worker():
        return []
    return read_owners(redis_client)


def _report_owner() -> str:
    """The registry a worker's report is kept in: its tenant's, or the platform's."""
    from motet.core.bundles.bundle_registry import normalize_owner
    from motet.core.bundles.registry_views import process_owner

    return normalize_owner(process_owner())


def _reads_owner(owner: str) -> bool:
    """Whether a notice about ``owner``'s registry concerns this process."""
    from motet.core.bundles.bundle_registry import normalize_owner
    from motet.core.bundles.registry_views import process_owner

    own = process_owner()
    return own is None or normalize_owner(own) == normalize_owner(owner)


def _registry_entries(redis_client: Any) -> List[Dict[str, Any]]:
    """The installs this process converges on, one entry per bundle.

    A worker that serves one tenant reads that tenant's registry; a
    bundle worker keeps only its own bundle's install; a blank seat reads
    nothing until it is claimed; a worker that serves every tenant reads
    every registry.
    """
    from motet.core.bundles.hosting import worker_bundle_id
    from motet.core.bundles.registry_views import entries, entry_of, process_owner
    from motet.core.workers.worker_assignment import is_blank_pool_worker

    if is_blank_pool_worker():
        return []
    own = worker_bundle_id()
    if not own:
        return entries(redis_client, with_catalog=True)
    entry = entry_of(redis_client, process_owner(), own, with_catalog=True)
    return [entry] if entry else []


def _wanted(entries_found: List[Dict[str, Any]], worker_id: str) -> Dict[str, Dict[str, Any]]:
    """The entries this worker may load, by bundle id; the rest are logged with the gate's reason."""
    from motet.core.bundles.deploy_models import BundleTargeting

    wanted: Dict[str, Dict[str, Any]] = {}
    for entry in entries_found:
        bundle_id = str(entry.get("bundle_id") or "")
        bundle_version = str(entry.get("bundle_version") or "")
        if not bundle_id or not bundle_version:
            continue
        targeting_raw = entry.get("targeting")
        targeting: Optional[BundleTargeting] = None
        if targeting_raw:
            try:
                targeting = BundleTargeting(**(json.loads(targeting_raw) if isinstance(targeting_raw, str) else targeting_raw))
            except Exception as exc:
                logger.warning("bundle_sync_targeting_unreadable", bundle_id=bundle_id, error=str(exc),
                               error_type=type(exc).__name__, note="not loaded (never treated as untargeted)")
                continue
        allowed, reason = worker_may_load_bundle(targeting, bundle_id=bundle_id, worker_id=worker_id)
        if not allowed:
            logger.info("bundle_sync_skipped_by_targeting", bundle_id=bundle_id, bundle_version=bundle_version,
                        reason=reason)
            continue
        wanted[bundle_id] = {**entry, "targeting": targeting.model_dump() if targeting else None}
    return wanted


def _report_entry(entry: Dict[str, Any], status: str, loaded: Optional[Dict[str, Any]] = None, *,
                  load_mode: str = "", source: str = "", seconds: float = 0.0, error: str = "") -> Dict[str, Any]:
    """One bundle's line in this worker's report: the ack a deploy reads."""
    import datetime

    loaded = loaded or {}
    return {
        "bundle_version": str(entry.get("bundle_version") or ""),
        "manifest_version": str(entry.get("manifest_version") or ""),
        "mode": str(entry.get("mode") or ""),
        "load_mode": load_mode,
        "load_status": status,
        "registered_commands": list(loaded.get("commands") or []),
        "registered_tools": list(loaded.get("tools") or []),
        "registered_workflows": list(loaded.get("workflows") or []),
        "registered_agents": list(loaded.get("agents") or []),
        "registered_skills": list(loaded.get("skills") or []),
        # The registries this version came from.
        "owners": [str(o) for o in (entry.get("tenant_ids") or [entry.get("owner")]) if o],
        "loaded_at": datetime.datetime.utcnow().isoformat() + "Z",
        "source": source,
        "seconds": round(seconds, 3),
        **({"error": error} if error else {}),
    }


def _tree_on_disk(bundle_id: str, bundle_version: str) -> bool:
    """Whether ``bundle_id``'s tree under the plugin root is already at ``bundle_version`` (its marker says so)."""
    marker = PLUGIN_ROOT / bundle_id / ".bundle_version"
    return marker.exists() and marker.read_text().strip() == bundle_version


def _prefetch(redis_client: Any, to_load: Dict[str, Dict[str, Any]]) -> Dict[Tuple[str, str], bytes]:
    """The packages of the bundles in ``to_load`` that come from their registry, fetched at once on a seat."""
    from motet.core.bundles.bundle_registry import MODE_HOT, prefetch_seat_packages

    wanted = [
        (str(entry["owner"]), bundle_id, str(entry["bundle_version"]))
        for bundle_id, entry in sorted(to_load.items())
        if entry.get("owner") and entry.get("mode") != MODE_HOT
        and not _from_catalog(entry, bundle_load_mode(bundle_id))
        and not _tree_on_disk(bundle_id, str(entry["bundle_version"]))
    ]
    if len(wanted) < 2:
        return {}
    try:
        return prefetch_seat_packages(redis_client, wanted)
    except Exception as exc:
        # Each load fetches its own package and reports its own error.
        logger.warning("bundle_sync_prefetch_failed", bundles=[name for _, name, _ in wanted], error=str(exc),
                       error_type=type(exc).__name__)
        return {}


def _bring_up(
    redis_client: Any, bundle_id: str, entry: Dict[str, Any],
    prefetched: Optional[Dict[Tuple[str, str], bytes]] = None,
) -> Dict[str, Any]:
    """Load ``entry``'s version of ``bundle_id`` on this worker; the report entry of what was registered.

    The bundle's tree comes from disk when the version marker matches (a
    restart lost only the in-memory registrations), from the ``hot:<path>``
    tree for a hot install, else from the package in the entry's registry,
    checked against its hash: the one in ``prefetched`` when the sync
    fetched it already, else fetched here. All-or-nothing: a failure puts
    the previous tree back and raises. A ``full`` load of a package the
    platform did not publish is refused before the tree is touched. A
    standard worker takes a ``tools``, ``mcp`` or ``skills`` bundle from its
    catalog instead, with no package (``_bring_up_from_catalog``).
    """
    from motet.core.bundles.bundle_registry import MODE_HOT
    from motet.core.bundles.bundle_artifact import _unpack_artifact
    from motet.core.bundles.registry_views import fetch_bytes

    bundle_version = str(entry["bundle_version"])
    owner = str(entry.get("owner") or "") or None
    load_mode = bundle_load_mode(bundle_id)
    if _from_catalog(entry, load_mode):
        return _bring_up_from_catalog(bundle_id, entry, load_mode)
    if load_mode == LOAD_SEAT:
        _refuse_other_packages_disk(redis_client, bundle_id, entry)
    bundle_dir = PLUGIN_ROOT / bundle_id
    backup_dir = PLUGIN_ROOT / f".{bundle_id}.backup"
    marker = bundle_dir / ".bundle_version"
    started = time.monotonic()
    on_disk = _tree_on_disk(bundle_id, bundle_version)
    if bundle_dir.exists() and not on_disk:
        _remove_tree_if_present(backup_dir)
        shutil.copytree(bundle_dir, backup_dir)
    try:
        if on_disk:
            source = "disk"
        elif entry.get("mode") == MODE_HOT:
            fingerprint = str(entry.get("source_fingerprint") or "")
            hot_path = Path(fingerprint[len("hot:"):]).expanduser() if fingerprint.startswith("hot:") else None
            if hot_path is not None and hot_path.is_dir():
                _remove_tree_if_present(bundle_dir)
                # An author's node_modules stays behind: a Node bundle's imports resolve to its image's packages.
                shutil.copytree(hot_path, bundle_dir, ignore=shutil.ignore_patterns("node_modules", ".git"))
                source = "hot_source"
            elif bundle_dir.exists():
                source = "plugin_root"
            else:
                raise RuntimeError(f"hot bundle '{bundle_id}' has no tree at {hot_path} and none under {PLUGIN_ROOT}")
        else:
            artifact_bytes = (prefetched or {}).pop((bundle_id, bundle_version), None) or fetch_bytes(
                redis_client, bundle_id, bundle_version, owner=owner)
            if not artifact_bytes:
                raise RuntimeError(
                    f"package not found for bundle '{bundle_id}' version '{bundle_version}' "
                    f"in the registry of '{owner or 'this worker'}'"
                )
            _remove_tree_if_present(bundle_dir)
            _unpack_artifact(artifact_bytes, bundle_dir)
            source = "artifact"
        loaded = _load_bundle(bundle_id, bundle_dir, entry.get("targeting"), bundle_version, mode=load_mode, owner=owner)
        _prune_stale_bundle_registrations(bundle_id, loaded)
        marker.write_text(bundle_version)
        _remove_tree_if_present(backup_dir)
        report = _report_entry(entry, LOAD_LOADED, loaded, load_mode=load_mode, source=source,
                               seconds=time.monotonic() - started)
        logger.info(
            "bundle_sync_loaded", bundle_id=bundle_id, bundle_version=bundle_version, owner=owner, source=source,
            load_mode=load_mode, registered_commands=loaded.get("commands", []), registered_tools=loaded.get("tools", []),
            registered_workflows=loaded.get("workflows", []), registered_agents=loaded.get("agents", []),
            registered_skills=loaded.get("skills", []), seconds=report["seconds"],
        )
        return report
    except Exception as exc:
        logger.error("bundle_sync_load_failed_rolling_back", bundle_id=bundle_id, bundle_version=bundle_version,
                     owner=owner, error=str(exc), error_type=type(exc).__name__, exc_info=True)
        _rollback_bundle_dir(bundle_id, bundle_dir, backup_dir)
        raise


# What a standard worker serves of each bundle type without its package:
# a tools bundle's commands and tools are proxies from its catalog's
# descriptors (the code runs on its bundle seat); an mcp bundle's server
# runs in an MCP server seat and its tools register from the tenant's
# installed servers, so nothing of it registers here; a skills bundle's skills register from its catalog
# and its files are fetched the first time a skill's files are read (its
# scripts run in workspaces). An app bundle's agents, workflows and config
# load from its package.
_CATALOG_TYPES = frozenset({TYPE_TOOLS, TYPE_MCP, TYPE_SKILLS})
# A sync loads the bundles that register commands, tools and skills before
# app bundles, whose agents may name another bundle's commands as turn hooks
# (checked when the agent registers): a product's app bundle and its tools
# bundle name each other in depends_on, so that cycle gives no order.
_TYPE_LOAD_RANK = {TYPE_TOOLS: 0, TYPE_MCP: 1, TYPE_SKILLS: 2}


def _load_order(item: Tuple[str, Dict[str, Any]]) -> Tuple[int, str]:
    """A sync's load order: tools, mcp and skills bundles, then app bundles (and any other); by id within a type."""
    bundle_id, entry = item
    rank = _TYPE_LOAD_RANK.get(declared_type(entry.get("catalog") or {}), len(_TYPE_LOAD_RANK))
    return rank, bundle_id


def _from_catalog(entry: Dict[str, Any], load_mode: str) -> bool:
    """Whether this worker takes ``entry`` from its catalog rather than its package."""
    from motet.core.bundles.bundle_registry import MODE_HOT

    return (load_mode == LOAD_DECLARATIVE and entry.get("mode") != MODE_HOT and bool(entry.get("owner"))
            and declared_type(entry.get("catalog") or {}) in _CATALOG_TYPES)


def _bring_up_from_catalog(bundle_id: str, entry: Dict[str, Any], load_mode: str) -> Dict[str, Any]:
    """Register what a standard worker serves of a tools, mcp or skills bundle from the catalog in ``entry``.

    Fetches no package. A tree another version left under PLUGIN_ROOT is
    removed. Raises when a tools bundle's catalog has no descriptors.
    """
    bundle_version = str(entry["bundle_version"])
    owner = str(entry["owner"])
    catalog = entry.get("catalog") or {}
    bundle_type = declared_type(catalog)
    started = time.monotonic()
    if not _tree_on_disk(bundle_id, bundle_version) and (PLUGIN_ROOT / bundle_id).exists():
        _remove_tree_if_present(PLUGIN_ROOT / bundle_id)
    targeting = _targeting(bundle_id, entry.get("targeting"))
    loaded: Dict[str, Any] = {"commands": [], "tools": [], "workflows": [], "agents": [], "skills": [], "models": []}
    try:
        if bundle_type == TYPE_TOOLS:
            commands, tools = _register_hosted_proxies(bundle_id, bundle_version, targeting, owner, catalog=catalog)
            loaded["commands"], loaded["tools"] = commands, sorted(set(tools))
        elif bundle_type == TYPE_SKILLS:
            loaded["skills"] = _register_catalog_skills(bundle_id, bundle_version, owner, catalog, targeting)
        _prune_stale_bundle_registrations(bundle_id, loaded)
    except Exception as exc:
        logger.error("bundle_sync_catalog_load_failed", bundle_id=bundle_id, bundle_version=bundle_version,
                     owner=owner, bundle_type=bundle_type, error=str(exc), error_type=type(exc).__name__,
                     exc_info=True)
        raise
    report = _report_entry(entry, LOAD_LOADED, loaded, load_mode=load_mode, source="catalog",
                           seconds=time.monotonic() - started)
    logger.info(
        "bundle_sync_loaded", bundle_id=bundle_id, bundle_version=bundle_version, owner=owner, source="catalog",
        bundle_type=bundle_type, load_mode=load_mode, registered_commands=loaded["commands"],
        registered_tools=loaded["tools"], registered_skills=loaded["skills"], seconds=report["seconds"],
    )
    return report


def _register_catalog_skills(
    bundle_id: str, bundle_version: str, owner: str, catalog: Dict[str, Any], targeting: Any,
) -> List[str]:
    """Register a skills bundle's ``skills/<dir>/SKILL.md`` entries from its catalog; their files come on first read."""
    from motet.core.skills.parser import catalog_description
    from motet.core.skills.registry import RegisteredSkill, get_skill_registry

    reg = get_skill_registry()
    root = (PLUGIN_ROOT / bundle_id).resolve()
    targeting_meta = targeting.model_dump() if targeting is not None else None

    def fetch_files() -> None:
        _fetch_tree(bundle_id, bundle_version, owner)

    registered: List[str] = []
    for skill in catalog.get("skills") or []:
        parts = str(skill.get("path") or "").strip("/").split("/")
        skill_id, name = str(skill.get("id") or ""), str(skill.get("name") or "")
        # The loader's layout: one SKILL.md in each folder directly under skills/.
        if len(parts) != 2 or parts[0] != "skills" or not skill_id or not name:
            continue
        reg.register(
            RegisteredSkill(
                skill_id=skill_id,
                bundle_id=bundle_id,
                name=name,
                description=catalog_description(str(skill.get("description") or "")),
                skill_md_path=root / "skills" / parts[1] / "SKILL.md",
                source="bundle",
                bundle_version=bundle_version,
                targeting=targeting_meta,
                fetch_files=fetch_files,
            )
        )
        registered.append(skill_id)
    return sorted(set(registered))


def _fetch_tree(bundle_id: str, bundle_version: str, owner: str) -> None:
    """Put ``bundle_version`` of ``bundle_id`` under PLUGIN_ROOT from its package, checked against its hash.

    Runs on the thread of the command that reads the files, and takes no
    lock: the fetch yields to the event loop. The package unpacks beside
    the tree and is renamed into place; a caller that finds the version
    there already keeps it. Raises when the package cannot be fetched.
    """
    if _tree_on_disk(bundle_id, bundle_version):
        return
    from motet.core.bundles.bundle_artifact import _unpack_artifact
    from motet.core.bundles.registry_views import fetch_bytes
    from motet.core.distributed.redis_manager import get_sync_redis_client

    started = time.monotonic()
    data = fetch_bytes(get_sync_redis_client(REDIS_CLIENT_ID), bundle_id, bundle_version, owner=owner)
    if not data:
        raise RuntimeError(
            f"package not found for bundle '{bundle_id}' version '{bundle_version}' in the registry of '{owner}'"
        )
    staging = PLUGIN_ROOT / f".{bundle_id}.{uuid.uuid4().hex[:8]}.fetch"
    target = PLUGIN_ROOT / bundle_id
    try:
        _unpack_artifact(data, staging)
        (staging / ".bundle_version").write_text(bundle_version)
        if not _tree_on_disk(bundle_id, bundle_version):
            if target.exists():
                _remove_tree_if_present(target)
            try:
                staging.rename(target)
            except OSError:
                if not _tree_on_disk(bundle_id, bundle_version):
                    raise
    finally:
        if staging.exists():
            _remove_tree_if_present(staging)
    logger.info("bundle_files_fetched", bundle_id=bundle_id, bundle_version=bundle_version, owner=owner,
                bytes=len(data), seconds=round(time.monotonic() - started, 3))


def _unload(bundle_id: str) -> None:
    """Drop everything ``bundle_id`` registered on this worker, and its tree (and its process on a seat)."""
    from motet.core.bundles.process.manager import stop_bundle_process

    stop_bundle_process(bundle_id)
    _unregister_bundle_commands(bundle_id)
    _unregister_bundle_tools(bundle_id)
    _unregister_bundle_workflows(bundle_id)
    _unregister_bundle_agents(bundle_id)
    _unregister_bundle_skills(bundle_id)
    _unregister_bundle_model_spec(bundle_id)
    _remove_tree_if_present(PLUGIN_ROOT / bundle_id)
    from motet.core.bundles.permissions import forget

    forget(bundle_id)
    logger.info("bundle_sync_unloaded", bundle_id=bundle_id)


def _trees_on_disk() -> Set[str]:
    """Bundles with a versioned tree under ``PLUGIN_ROOT`` (what a restart left behind)."""
    try:
        return {p.name for p in PLUGIN_ROOT.iterdir()
                if p.is_dir() and not p.name.startswith(".") and (p / ".bundle_version").exists()}
    except FileNotFoundError:
        return set()


def _write_report(redis_client: Any, worker_id: str, generations: Dict[str, str], reason: str) -> None:
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.tenant_proxies import proxied_bundles

    owner = _report_owner()
    registry.write_report(redis_client, owner, worker_id, {
        "worker_id": worker_id,
        "owner": owner,
        "generation": generations.get(owner, ""),
        "generations": dict(generations),
        "reported_at": time.time(),
        "reason": reason,
        "bundles": {bundle_id: dict(held) for bundle_id, held in sorted(_held.items())},
        "proxies": proxied_bundles(),
    })


def _run_wake_hooks() -> None:
    """The loaded bundles are about to take work: their on_wake hooks run now."""
    from motet.core.bundles.lifecycle_hooks import HOOK_WAKE, run_bundle_hooks

    run_bundle_hooks(HOOK_WAKE)


def sync_installs(reason: str, *, only_if_changed: bool = False) -> Dict[str, Any]:
    """Bring this worker's loaded bundles to its registries' installs, then report what it holds.

    Loads what is installed and not held at that version, drops what is
    held and no longer installed, refreshes a bundle worker's proxies for
    the tenant's other bundles, and writes this worker's report row with
    the generation of each registry it converged on. A bundle that could
    not load is reported as failed with its error. After a start, a claim
    or a resume the loaded bundles' ``on_wake`` hooks run.

    ``only_if_changed`` (a resume, the poll) reads one key per registry and
    stops there when no generation moved since the last sync.

    A blank seat that holds no bundle and has no bundle tree on disk does
    nothing: it reads no registry, and its claim syncs for the tenant it then
    serves (the resume of a blank golden is on the wake's path).
    """
    with _sync_lock:
        _paused.clear()
        started = time.monotonic()
        outcome: Dict[str, Any] = {"reason": reason, "loaded": [], "unloaded": [], "unchanged": [],
                                   "failed": {}, "generations": {}}
        from motet.core.workers.worker_assignment import is_blank_pool_worker

        if is_blank_pool_worker() and not _held and not _trees_on_disk():
            outcome["skipped"] = "blank seat"
            logger.info("bundle_sync_skipped", reason=reason, why="a blank seat holds no bundle")
            return outcome
        try:
            from motet.core.bundles import bundle_registry as registry
            from motet.core.distributed.redis_manager import get_sync_redis_client
            from motet.core.workers.worker_utils import get_worker_id

            redis_client = get_sync_redis_client(REDIS_CLIENT_ID)
            worker_id = get_worker_id()
            owners = _sync_owners(redis_client)
            generations = {owner: registry.generation(redis_client, owner) for owner in owners}
            if (only_if_changed and owners and not _failed_loads()
                    and all(_seen_generations.get(o) == g for o, g in generations.items())):
                outcome["unchanged"] = sorted(_held)
                outcome["generations"] = dict(generations)
                registry.touch_report(redis_client, _report_owner(), worker_id)
                if reason in WAKE_REASONS:
                    _run_wake_hooks()
                logger.info("bundle_sync_unchanged", reason=reason, generations=generations)
                return outcome
            wanted = _wanted(_registry_entries(redis_client), worker_id)
            # Installs moved: the next name lookup reads the catalogs again.
            from motet.core.bundles.bundle_names import invalidate

            invalidate()
        except Exception as exc:
            logger.warning("bundle_sync_registry_unreadable", reason=reason, error=str(exc),
                           error_type=type(exc).__name__)
            outcome["error"] = str(exc)
            if reason in WAKE_REASONS:
                _run_wake_hooks()
            return outcome

        for bundle_id in sorted((set(_held) | _trees_on_disk()) - set(wanted)):
            try:
                _unload(bundle_id)
                outcome["unloaded"].append(bundle_id)
            except Exception as exc:
                logger.error("bundle_sync_unload_failed", bundle_id=bundle_id, error=str(exc), exc_info=True)
                outcome["failed"][bundle_id] = str(exc)
            _held.pop(bundle_id, None)

        to_load: Dict[str, Dict[str, Any]] = {}
        for bundle_id, entry in sorted(wanted.items()):
            held = _held.get(bundle_id)
            if held and held.get("bundle_version") == entry["bundle_version"] and held.get("load_status") == LOAD_LOADED:
                outcome["unchanged"].append(bundle_id)
            else:
                to_load[bundle_id] = entry
        prefetched = _prefetch(redis_client, to_load)
        for bundle_id, entry in sorted(to_load.items(), key=_load_order):
            try:
                _held[bundle_id] = _bring_up(redis_client, bundle_id, entry, prefetched)
                outcome["loaded"].append(bundle_id)
            except Exception as exc:
                logger.warning("bundle_sync_load_failed", bundle_id=bundle_id, reason=reason, error=str(exc),
                               error_type=type(exc).__name__)
                _held[bundle_id] = _report_entry(entry, LOAD_FAILED, error=str(exc))
                outcome["failed"][bundle_id] = str(exc)

        # A bundle worker also holds proxies for the tenant's other bundles;
        # any notice may mean one of them changed.
        _refresh_tenant_proxies()

        _seen_generations.update(generations)
        outcome["generations"] = dict(generations)
        if owners:
            try:
                _write_report(redis_client, worker_id, generations, reason)
            except Exception as exc:
                logger.error("bundle_sync_report_failed", worker_id=worker_id, error=str(exc),
                             error_type=type(exc).__name__, exc_info=True)
                outcome["error"] = f"report: {exc}"

        if reason in WAKE_REASONS:
            _run_wake_hooks()

        logger.info(
            "bundle_sync_complete", reason=reason, loaded=outcome["loaded"], unloaded=outcome["unloaded"],
            unchanged=outcome["unchanged"], failed=sorted(outcome["failed"]),
            generations=generations, seconds=round(time.monotonic() - started, 3),
        )
        return outcome


def _sync_until_settled(reason: str) -> None:
    """Run a sync, and again while notices arrived during it."""
    global _pending, _running
    while True:
        try:
            sync_installs(reason)
        except Exception as exc:
            logger.error("bundle_sync_failed", reason=reason, error=str(exc), error_type=type(exc).__name__,
                         exc_info=True)
        reason = "notice"
        with _state_lock:
            if not _pending:
                _running = False
                return
            _pending = False


def schedule_sync(reason: str) -> bool:
    """Run a sync on its own thread; a sync already running picks the request up when it ends."""
    global _pending, _running
    with _state_lock:
        if _running:
            _pending = True
            return False
        _running = True
    WorkerThread(target=_sync_until_settled, args=(reason,), daemon=True).start()
    return True


class BundleRegistryObserver(Observer):
    """Schedules a sync when a registry this process reads changes."""

    def __init__(self) -> None:
        super().__init__("bundle_registry")

    def get_event_filter(self) -> EventFilter:
        return EventFilter(event_types={REGISTRY_CHANGED_EVENT})

    def on_event(self, event: Event) -> None:
        owner = str((event.data or {}).get("owner") or "")
        if owner and not _reads_owner(owner):
            return
        logger.info("bundle_registry_notice", owner=owner, bundle_id=(event.data or {}).get("bundle_id"),
                    generation=(event.data or {}).get("generation"), change=(event.data or {}).get("reason"))
        schedule_sync("notice")
        if (event.data or {}).get("reason") == "discovery":
            # A deploy wrote a bundle's source: this worker's discovery store adopts the catalog.
            from motet.core.bundles.bundle_discovery import schedule_adopt, scope_of_owner

            schedule_adopt(scope_of_owner(owner) if owner else None, "deploy")


def _poll_forever(interval: float) -> None:
    """Every ``interval`` seconds: sync when a registry's generation moved, else keep the report standing."""
    from motet.core.bundles import bundle_registry as registry
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.workers.worker_utils import get_worker_id

    while True:
        worker_sleep(interval)
        if _paused.is_set():
            continue
        try:
            redis_client = get_sync_redis_client(REDIS_CLIENT_ID)
            owners = _sync_owners(redis_client)
            failed = _failed_loads()
            if failed or any(registry.generation(redis_client, owner) != _seen_generations.get(owner) for owner in owners):
                if failed:
                    logger.info("bundle_sync_retrying_failed_loads", bundles=failed)
                schedule_sync("poll")
            elif owners:
                registry.touch_report(redis_client, _report_owner(), get_worker_id())
        except Exception as exc:
            logger.warning("bundle_sync_poll_failed", error=str(exc), error_type=type(exc).__name__)


def start_bundle_sync() -> bool:
    """Listen for registry notices and poll the generation; once per process. True the first time."""
    global _started
    with _state_lock:
        if _started:
            return False
        _started = True
    from motet.core.workers.event_observer_manager import register_event_observer

    register_event_observer(BundleRegistryObserver())
    WorkerThread(target=_poll_forever, args=(poll_seconds(),), daemon=True).start()
    logger.info("bundle_sync_started", poll_seconds=poll_seconds())
    return True


def _pause_for_snapshot() -> bool:
    """Keep the poll off Valkey until the wake's sync; it holds no client of its own to drop."""
    _paused.set()
    return False


register_snapshot_unsafe("bundle_sync_poll", _pause_for_snapshot)


def reset_for_tests() -> None:
    """Forget what this process holds and converged on."""
    global _running, _pending, _started
    _held.clear()
    _seen_generations.clear()
    _paused.clear()
    for owned in _owners.values():
        owned.clear()
    _running = _pending = _started = False
# ---------------------------------------------------------------------------
# Bundle loading logic
# ---------------------------------------------------------------------------


def _load_bundle_skills(
    bundle_id: str,
    bundle_dir: Path,
    targeting: Any,
    bundle_version: Optional[str],
    namespace: str,
) -> List[str]:
    """Register each ``skills/<name>/SKILL.md`` into the worker skill registry as ``<namespace>.<name>``."""
    skills_root = bundle_dir / "skills"
    if not skills_root.is_dir():
        return []

    from motet.core.skills.parser import catalog_description, parse_skill_markdown
    from motet.core.skills.registry import RegisteredSkill, get_skill_registry

    reg = get_skill_registry()
    registered: List[str] = []
    # The install's scope: the per-turn skill list checks it against each turn's tenant and project.
    targeting_meta: Optional[Dict[str, Any]] = None
    if targeting is not None:
        targeting_meta = targeting.model_dump() if hasattr(targeting, "model_dump") else dict(targeting)

    for skill_dir in sorted(skills_root.iterdir()):
        if not skill_dir.is_dir():
            continue
        md_path = skill_dir / "SKILL.md"
        if not md_path.is_file():
            continue
        try:
            doc = parse_skill_markdown(md_path)
        except Exception as e:
            logger.warning(
                "load_bundle_skill_parse_failed",
                bundle_id=bundle_id,
                path=str(md_path),
                error=str(e),
            )
            continue
        for issue in doc.issues:
            logger.warning("load_bundle_skill_frontmatter_issue", bundle_id=bundle_id, path=str(md_path), issue=issue)
        if doc.name != skill_dir.name:
            logger.warning(
                "load_bundle_skill_name_dir_mismatch",
                bundle_id=bundle_id,
                directory=skill_dir.name,
                frontmatter_name=doc.name,
            )
        skill_id = f"{namespace}.{doc.name}"
        reg.register(
            RegisteredSkill(
                skill_id=skill_id,
                bundle_id=bundle_id,
                name=doc.name,
                description=catalog_description(doc.description),
                skill_md_path=md_path.resolve(),
                source="bundle",
                bundle_version=bundle_version,
                targeting=targeting_meta,
            )
        )
        registered.append(skill_id)
        logger.info("load_bundle_skill_registered", bundle_id=bundle_id, skill_id=skill_id)

    return sorted(set(registered))


# A hosted bundle's worker runs its code: config for the bundle's own
# settings, then commands and tools. Skills and workflows stay on
# standard workers, which skip the code sections and register the commands
# and tools from the catalog descriptors instead.
_SEAT_SECTIONS = frozenset({"config", "commands", "tools"})
_CODE_SECTIONS = frozenset({"commands", "tools"})


def _has_code(bundle_dir: Path) -> bool:
    """Whether the bundle's tree ships command or tool modules (``motet_sdk.bundle_build.code_files``)."""
    from motet_sdk.bundle_build import code_files

    names = {str(p.relative_to(bundle_dir)): b"" for section in ("commands", "tools")
             for p in (bundle_dir / section).glob("*.py")} if bundle_dir.exists() else {}
    return bool(code_files(names))


def _register_hosted_proxies(
    bundle_id: str,
    bundle_version: Optional[str],
    targeting: Any,
    owner: Optional[str] = None,
    *,
    catalog: Optional[Dict[str, Any]] = None,
) -> Tuple[List[str], List[str]]:
    """Register a bundle's commands and tools from the descriptors publish stored in its catalog.

    ``catalog`` is the package's own, read with the sync's entry; without
    it the catalog of the version installed now is read. Raises when the
    catalog has none for ``bundle_version``: a version published without
    them (code is never imported here), or an install that moved on since
    this sync read the registry, which the next sync loads.
    """
    from motet.core.bundles.bundle_catalog import _get_catalog
    from motet.core.bundles.hosted_proxies import register_hosted_proxies
    from motet.core.bundles.hosting import HOSTED_DESCRIPTORS_KEY
    from motet.core.distributed.redis_manager import get_sync_redis_client

    catalog_version = str(bundle_version or "")
    if catalog is None:
        catalog = _get_catalog(get_sync_redis_client(), bundle_id, owner=owner) or {}
        catalog_version = str(catalog.get("bundle_version") or "")
    descriptors = catalog.get(HOSTED_DESCRIPTORS_KEY)
    if descriptors is None or (bundle_version and catalog_version != str(bundle_version)):
        raise RuntimeError(
            f"hosted bundle '{bundle_id}' {bundle_version or ''} has no descriptors in its catalog "
            f"(catalog version '{catalog_version or 'none'}')"
        )
    targeting_meta = targeting.model_dump() if hasattr(targeting, "model_dump") else None
    return register_hosted_proxies(bundle_id, list(descriptors), targeting_meta,
                                   namespace=declared_namespace(catalog))


def _targeting(bundle_id: str, targeting_raw: Optional[Dict[str, Any]]) -> Any:
    """An entry's targeting as ``BundleTargeting``; None when it has none or it does not parse (logged)."""
    from motet.core.bundles.deploy_models import BundleTargeting

    if not targeting_raw:
        return None
    try:
        return BundleTargeting(**targeting_raw)
    except Exception as exc:
        logger.warning("bundle_targeting_unreadable", bundle_id=bundle_id, error=str(exc),
                       error_type=type(exc).__name__, note="loaded without targeting")
        return None


def _load_bundle(
    bundle_id: str,
    bundle_dir: Path,
    targeting_raw: Optional[Dict[str, Any]],
    bundle_version: Optional[str] = None,
    mode: str = LOAD_DECLARATIVE,
    owner: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Load all bundle artifacts in the prescribed order:
    1. config/  — routing config, feature flags
    2. skills/ — SKILL.md packages (ADR-0073)
    3. config/models.yaml — merge into worker model spec (add-only)
    4. config/mcp.yaml   — not loaded: an MCP server is an mcp bundle of its own
    5. config/agents.yaml — register namespaced agent configs into AgentConfigRegistry
    6. config/surfaces.yaml — not here: the platform registers a version's surfaces at publish,
       hot deploy and propagate (a seat may not write the shared surfaces catalog)
    7. commands/, tools/ — never imported here (see ``mode``)
    8. workflows/ — register workflow YAML definitions

    ``mode`` is ``hosting.bundle_load_mode(bundle_id)`` on a live worker.
    ``seat`` (the bundle's worker) loads config here and starts the
    bundle's process for its commands and tools, registering what the
    process describes as forwarding stubs (``motet.core.bundles.process``).
    ``declarative`` (every other worker) loads everything but the command
    and tool code and registers those as proxies from the catalog's
    descriptors; a bundle without code has none.

    Returns a dict with namespaced registered names for commands/tools/workflows/agents/skills.
    """
    targeting = _targeting(bundle_id, targeting_raw)

    # Determine load order from manifest or use default
    manifest_path = bundle_dir / "manifest.yaml"
    load_order = ["config", "skills", "commands", "tools", "workflows"]
    manifest: Dict[str, Any] = {}
    if manifest_path.exists():
        try:
            import yaml  # type: ignore[import]
            manifest = yaml.safe_load(manifest_path.read_text()) or {}
            if "load_order" in manifest:
                load_order = manifest["load_order"]
        except Exception as e:
            logger.warning("load_bundle_manifest_parse_error", bundle_id=bundle_id, error=str(e))
    # Every name the bundle registers is under its namespace.
    namespace = declared_namespace(manifest)
    if not namespace:
        raise RuntimeError(f"bundle '{bundle_id}' has no namespace in {manifest_path}")

    registered_commands: List[str] = []
    registered_tools: List[str] = []
    registered_workflows: List[str] = []
    registered_agents: List[str] = []
    registered_skills: List[str] = []
    registered_models: List[str] = []
    process_registered: Optional[Dict[str, Any]] = None

    section_seconds: Dict[str, float] = {}
    for section in load_order:
        section_started = time.monotonic()
        section_dir = bundle_dir / section
        if mode == LOAD_SEAT and section not in _SEAT_SECTIONS:
            continue
        if mode == LOAD_DECLARATIVE and section in _CODE_SECTIONS:
            continue
        if section == "config":
            agents_loaded, models_loaded = _load_bundle_config(bundle_id, bundle_dir, targeting, namespace)
            registered_agents.extend(agents_loaded)
            registered_models.extend(models_loaded)
        elif mode == LOAD_SEAT and section in ("commands", "tools"):
            # The bundle's code runs in its own process: nothing of it is
            # imported here. The process describes what it registers.
            if process_registered is None:
                process_registered = _load_seat_process(bundle_id, bundle_dir, targeting)
                registered_commands.extend(process_registered["commands"])
                registered_tools.extend(process_registered["tools"])
        elif section == "skills":
            registered_skills.extend(
                _load_bundle_skills(bundle_id, bundle_dir, targeting, bundle_version, namespace)
            )
        elif section == "workflows" and section_dir.exists():
            registered_workflows.extend(_load_bundle_workflows(bundle_id, section_dir, namespace))
        elif section_dir.exists():
            logger.debug("load_bundle_unknown_section", bundle_id=bundle_id, section=section)
        section_seconds[section] = round(time.monotonic() - section_started, 3)

    logger.info(
        "load_bundle_sections_timed",
        bundle_id=bundle_id,
        mode=mode,
        section_seconds=section_seconds,
    )

    if mode == LOAD_DECLARATIVE and _has_code(bundle_dir):
        proxy_commands, proxy_tools = _register_hosted_proxies(bundle_id, bundle_version, targeting, owner)
        registered_commands.extend(proxy_commands)
        registered_tools.extend(proxy_tools)

    combined_tools = sorted(set(registered_tools))

    if registered_agents:
        from motet.core.orchestration.turn.hook_resolve import validate_bundle_agent_hooks

        validate_bundle_agent_hooks(registered_agents)

    return {
        "commands": registered_commands,
        "tools": combined_tools,
        "workflows": registered_workflows,
        "agents": sorted(set(registered_agents)),
        "skills": sorted(set(registered_skills)),
        "models": sorted(set(registered_models)),
        **({"bundle_process": process_registered["process"]} if process_registered is not None else {}),
    }


def _load_seat_process(bundle_id: str, bundle_dir: Path, targeting: Any) -> Dict[str, Any]:
    """Start (or reload) the bundle's process on this tree and register what it describes.

    Raises when the process does not start, describe or speak a protocol
    this runtime serves; the caller rolls the tree back.
    """
    from motet.core.bundles.process.manager import load_bundle_process, process_for
    from motet.core.bundles.process.registration import register_from_describe

    _unregister_bundle_commands(bundle_id)
    _unregister_bundle_tools(bundle_id)
    described = load_bundle_process(bundle_id, bundle_dir)
    targeting_meta = targeting.model_dump() if hasattr(targeting, "model_dump") else None
    registered = register_from_describe(bundle_id, described, targeting_meta)
    logger.info("load_bundle_process_registered", bundle_id=bundle_id, commands=registered["commands"],
                tools=registered["tools"], sdk=described.get("sdk"))
    return {**registered, "process": process_for(bundle_id).report()}


def _refresh_tenant_proxies() -> Dict[str, Any]:
    """On a bundle worker, register proxies for the tenant's other bundles. Never raises.

    The worker's own bundle serves without them; a lookup that misses a
    name under another bundle refreshes again.
    """
    try:
        from motet.core.bundles.tenant_proxies import refresh_tenant_proxies

        return refresh_tenant_proxies()
    except Exception as e:
        logger.error(
            "bundle_tenant_proxies_refresh_failed",
            error=str(e),
            error_type=type(e).__name__,
            exc_info=True,
        )
        return {"error": str(e)}


def _prune_stale_bundle_registrations(bundle_id: str, loaded: Dict[str, Any]) -> None:
    """
    Remove what this bundle registered before and its new load did not (a rename or a delete).

    Commands, tools, agents and skills are matched by the bundle each
    registry entry records; workflows and model profiles by the bundle that
    registered them here (``_owners``). Names are never matched by prefix:
    the bundles of one namespace share it.
    """

    def stale(kind: str, held: Iterable[str]) -> List[str]:
        expected = set(loaded.get(kind) or [])
        return sorted(n for n in held if n not in expected)

    try:
        from motet.core.commands.command_type_registry import command_type_registry

        held_commands = command_type_registry.get_command_types(bundle_id=bundle_id)
        for ct in stale("commands", held_commands):
            command_type_registry.unregister(ct)
            logger.info("prune_stale_bundle_command", bundle_id=bundle_id, command_type=ct)
    except Exception as e:
        logger.warning("prune_stale_bundle_commands_failed", bundle_id=bundle_id, error=str(e))

    try:
        from motet.core.tools import registry as tool_registry

        held_tools = [e.key for e in tool_registry.list_entries() if e.scope.bundle_id == bundle_id]
        for tool_name in stale("tools", held_tools):
            tool_registry.unregister(tool_name)
            logger.info("prune_stale_bundle_tool", bundle_id=bundle_id, tool_name=tool_name)
    except Exception as e:
        logger.warning("prune_stale_bundle_tools_failed", bundle_id=bundle_id, error=str(e))

    try:
        from motet.core.workflow import WorkflowRegistry

        for wf_id in stale("workflows", _owned("workflows", bundle_id)):
            WorkflowRegistry.unregister(wf_id)
            _owners["workflows"].pop(wf_id, None)
            logger.info("prune_stale_bundle_workflow", bundle_id=bundle_id, workflow_id=wf_id)
    except Exception as e:
        logger.warning("prune_stale_bundle_workflows_failed", bundle_id=bundle_id, error=str(e))

    try:
        from motet.core.agents import get_agent_registry

        registry = get_agent_registry()
        held_agents = [qid for qid, cfg in registry.list_items().items() if cfg.bundle_id == bundle_id]
        for qid in stale("agents", held_agents):
            registry.unregister(qid)
            logger.info("prune_stale_bundle_agent", bundle_id=bundle_id, qualified_id=qid)
    except Exception as e:
        logger.warning("prune_stale_bundle_agents_failed", bundle_id=bundle_id, error=str(e))

    # Only prune skills when the load snapshot includes a skills list (partial dicts skip).
    if "skills" in loaded:
        try:
            from motet.core.skills import get_skill_registry

            reg = get_skill_registry()
            held_skills = [rec.skill_id for rec in reg.list_all() if rec.bundle_id == bundle_id]
            for skill_id in stale("skills", held_skills):
                reg.unregister_skill(skill_id)
                logger.info("prune_stale_bundle_skill", bundle_id=bundle_id, skill_id=skill_id)
        except Exception as e:
            logger.warning("prune_stale_bundle_skills_failed", bundle_id=bundle_id, error=str(e))

    if "models" in loaded:
        _unregister_model_profiles(bundle_id, stale("models", _owned("models", bundle_id)))


def _load_bundle_config(
    bundle_id: str,
    bundle_dir: Path,
    targeting: Any,
    namespace: str,
) -> Tuple[List[str], List[str]]:
    """Load the bundle's model profiles and agents under its namespace: (agents, model profiles).

    Its surfaces are the platform's to record.
    """
    registered_agents: List[str] = []
    registered_models: List[str] = []
    for model_path in [bundle_dir / "config" / "models.yaml", bundle_dir / "models" / "models.yaml"]:
        if model_path.exists():
            registered_models = _merge_model_spec(bundle_id, model_path, namespace)
            break

    # Agent config registry merge (strict)
    for agents_path in [
        bundle_dir / "config" / "agents.yaml",
        bundle_dir / "config" / "agents.yml",
        bundle_dir / "agents" / "agents.yaml",
        bundle_dir / "agents" / "agents.yml",
    ]:
        if agents_path.exists():
            registered_agents = _merge_agents_config(bundle_id, agents_path, namespace)
            break
    return registered_agents, registered_models


def _load_bundle_workflows(bundle_id: str, workflows_dir: Path, namespace: str) -> List[str]:
    """
    Load all .yaml files from workflows/ and register them with WorkflowRegistry.

    Each workflow_id is registered as '{namespace}.{workflow_id}', so it
    cannot collide with another namespace's or a built-in workflow.

    Returns the list of namespaced workflow IDs that were successfully registered.
    """
    try:
        import yaml  # type: ignore[import]
        from motet.core.workflow import Workflow, WorkflowRegistry
    except Exception as e:
        logger.warning("load_bundle_workflows_import_failed", bundle_id=bundle_id, error=str(e))
        return []

    registered: List[str] = []

    for yaml_file in sorted(workflows_dir.glob("*.yaml")):
        if yaml_file.name.startswith("_"):
            continue
        try:
            raw = yaml.safe_load(yaml_file.read_text()) or {}

            original_id = raw.get("workflow_id") or yaml_file.stem
            namespaced_id = f"{namespace}.{original_id}"
            raw["workflow_id"] = namespaced_id

            workflow = Workflow.from_dict(raw)
            WorkflowRegistry.register(workflow)
            _owners["workflows"][namespaced_id] = bundle_id
            registered.append(namespaced_id)
            logger.info(
                "load_bundle_workflow_registered",
                bundle_id=bundle_id,
                workflow_id=namespaced_id,
                file=yaml_file.name,
            )
        except Exception as e:
            logger.warning(
                "load_bundle_workflow_failed",
                bundle_id=bundle_id,
                file=yaml_file.name,
                error=str(e),
            )

    return registered


def _merge_model_spec(bundle_id: str, model_spec_path: Path, namespace: str) -> List[str]:
    """Register the bundle's model profiles as ``<namespace>.<profile>`` (add-only); the names registered."""
    registered: List[str] = []
    try:
        import yaml  # type: ignore[import]
        spec_data = yaml.safe_load(model_spec_path.read_text()) or {}
        try:
            from motet.core.models.profile_registry import get_model_profile_registry
            registry = get_model_profile_registry()
            for profile_name, profile_data in spec_data.get("profiles", {}).items():
                namespaced = f"{namespace}.{profile_name}"
                registry.register_profile(namespaced, profile_data)
                _owners["models"][namespaced] = bundle_id
                registered.append(namespaced)
                logger.info("load_bundle_model_spec_merged", bundle_id=bundle_id, profile=namespaced)
        except Exception as e:
            logger.warning("load_bundle_model_spec_merge_failed", bundle_id=bundle_id, error=str(e))
    except Exception as e:
        logger.warning("load_bundle_model_spec_parse_failed", bundle_id=bundle_id, path=str(model_spec_path), error=str(e))
    return registered


def _merge_agents_config(bundle_id: str, agents_config_path: Path, namespace: str) -> List[str]:
    """Merge the bundle's agents into AgentConfigRegistry under its namespace."""
    try:
        import yaml  # type: ignore[import]
        from motet.core.agents import AgentConfig, get_agent_registry
        from motet.core.bundles.bundle_manifest import SURFACE_FILES, bundle_surface_ids, qualify_agent_surfaces

        bundle_dir = agents_config_path.parent.parent
        own_surfaces = bundle_surface_ids(namespace, {
            rel: (bundle_dir / rel).read_bytes() for rel in SURFACE_FILES if (bundle_dir / rel).is_file()})
        raw = yaml.safe_load(agents_config_path.read_text()) or {}
        entries = raw.get("agents") if isinstance(raw, dict) else raw
        if entries is None:
            return []
        if not isinstance(entries, list):
            raise RuntimeError(f"{agents_config_path} must define an 'agents' list or a top-level list")

        registry = get_agent_registry()
        registered: List[str] = []
        for i, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise RuntimeError(f"{agents_config_path} entry #{i} must be an object")
            payload = qualify_agent_surfaces(namespace, dict(entry), own_surfaces)
            payload["bundle_id"] = bundle_id
            payload["namespace"] = namespace
            config = AgentConfig(**payload)
            registry.register_agent(config)
            qid = f"{namespace}.{config.agent_id}"
            registered.append(qid)
            logger.info("load_bundle_agent_registered", bundle_id=bundle_id, qualified_id=qid)

        return sorted(set(registered))
    except Exception as e:
        raise RuntimeError(f"Failed to merge agents config '{agents_config_path.name}': {e}") from e


# ---------------------------------------------------------------------------
# Unload helpers
# ---------------------------------------------------------------------------


def _unregister_bundle_skills(bundle_id: str) -> None:
    """Remove all skill registry entries contributed by this bundle (ADR-0073)."""
    try:
        from motet.core.skills import get_skill_registry

        get_skill_registry().unregister_bundle(bundle_id)
        logger.info("unload_bundle_skills_unregistered", bundle_id=bundle_id)
    except Exception as e:
        logger.warning("unregister_bundle_skills_failed", bundle_id=bundle_id, error=str(e))


def _unregister_bundle_commands(bundle_id: str) -> None:
    """Remove every command the bundle registered on this worker."""
    try:
        from motet.core.commands.command_type_registry import command_type_registry

        removed = command_type_registry.unregister_bundle(bundle_id)
        for ct in removed:
            logger.info("unload_bundle_command_unregistered", command_type=ct)
    except Exception as e:
        logger.warning("unregister_bundle_commands_failed", bundle_id=bundle_id, error=str(e))


def _unregister_bundle_tools(bundle_id: str) -> None:
    """Remove every tool the bundle registered on this worker."""
    try:
        from motet.core.tools import registry as tool_registry

        for tool_name in tool_registry.unregister_bundle(bundle_id):
            logger.info("unload_bundle_tool_unregistered", tool_name=tool_name)
    except Exception as e:
        logger.warning("unregister_bundle_tools_failed", bundle_id=bundle_id, error=str(e))


def _unregister_bundle_workflows(bundle_id: str) -> None:
    """Remove the workflows the bundle registered on this worker."""
    try:
        from motet.core.workflow import WorkflowRegistry

        for wf_id in _owned("workflows", bundle_id):
            _owners["workflows"].pop(wf_id, None)
            try:
                WorkflowRegistry.unregister(wf_id)
                logger.info("unload_bundle_workflow_unregistered", workflow_id=wf_id)
            except Exception as e:
                logger.warning("unload_bundle_workflow_unregister_failed", workflow_id=wf_id, error=str(e))
    except Exception as e:
        logger.warning("unregister_bundle_workflows_failed", bundle_id=bundle_id, error=str(e))


def _unregister_model_profiles(bundle_id: str, profiles: Iterable[str]) -> None:
    try:
        from motet.core.models.profile_registry import get_model_profile_registry

        registry = get_model_profile_registry()
        for profile_name in profiles:
            _owners["models"].pop(profile_name, None)
            try:
                registry.unregister_profile(profile_name)
            except Exception as exc:
                logger.warning("unregister_bundle_model_profile_failed", bundle_id=bundle_id,
                               profile=profile_name, error=str(exc))
    except Exception as e:
        logger.warning("unregister_bundle_model_spec_failed", bundle_id=bundle_id, error=str(e))


def _unregister_bundle_model_spec(bundle_id: str) -> None:
    """Remove the model profiles the bundle registered on this worker."""
    _unregister_model_profiles(bundle_id, _owned("models", bundle_id))


def _unregister_bundle_agents(bundle_id: str) -> None:
    """Remove all agent configs contributed by this bundle from AgentConfigRegistry."""
    try:
        from motet.core.agents import get_agent_registry

        removed = get_agent_registry().unregister_bundle(bundle_id)
        for qid in removed:
            logger.info("unload_bundle_agent_unregistered", bundle_id=bundle_id, qualified_id=qid)
    except Exception as e:
        logger.warning("unregister_bundle_agents_failed", bundle_id=bundle_id, error=str(e))


# ---------------------------------------------------------------------------
# Rollback helper
# ---------------------------------------------------------------------------


def _rollback_bundle_dir(bundle_id: str, bundle_dir: Path, backup_dir: Path) -> None:
    """Restore the previous bundle dir from the backup when a load fails."""
    try:
        if bundle_dir.exists():
            _remove_tree_if_present(bundle_dir)
        if backup_dir.exists():
            shutil.copytree(backup_dir, bundle_dir)
            _remove_tree_if_present(backup_dir)
            logger.info("bundle_sync_rollback_complete", bundle_id=bundle_id)
        else:
            logger.info("bundle_sync_rollback_no_backup", bundle_id=bundle_id)
    except Exception as e:
        logger.error("bundle_sync_rollback_failed", bundle_id=bundle_id, error=str(e))


def _remove_tree_if_present(path: Path) -> None:
    """Remove a directory tree, tolerating concurrent or already-complete removal."""
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        logger.info("bundle_tree_already_removed", path=str(path))
