"""
Motet - A Bundle's Source in the Function-Discovery Catalog

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Writes and withdraws a bundle's source (``bundle:<id>``) in a tenant's
    or the platform's function-discovery catalog: the command, tool and
    workflow descriptors that ``core.tools_search`` ranks and a bundle
    worker's proxies for the tenant's other bundles read
    (``tenant_proxies``).

    The platform is the one writer, through ``publish_version``. The deploy
    path (``deploy._publish_bundle_discovery``) publishes a version's
    descriptors, built from the version's catalog and files
    (``catalog_descriptors``), in every installing owner's catalog, and
    withdraws the source on undeploy. An MCP server's source in an
    organization's own catalog holds the tools that organization's workers
    register for it (``mcp_discovery.tenant_entries``: without the tools
    its review turned off, and following its view of the running server);
    ``mcp_discovery.sync_server`` writes it again when that view changes.

    One marker per catalog records what each bundle's source holds:
    ``{T}:function_discovery:bundle_versions`` (``motet:`` for the
    platform's), a hash of bundle id to the version, or for an
    organization's own entries of an MCP server the version with a digest
    of them, so publishing what the catalog already holds does nothing. Writes for one bundle in one
    catalog are serialized by ``{T}:lock:bundle_discovery:<id>``; under it
    the writer checks that the catalog's owner still has that version
    installed, so an older version's publish never overwrites a newer
    install's entries, and a version that was uninstalled is never written
    back. A withdrawal clears the marker and writes the tombstone under the
    same lock.

    A worker adopts the catalog into its discovery store on the deploy's
    ``discovery`` registry notice (``schedule_adopt``).

Dependencies:
    - motet.core.tools.catalog_publisher: source intents and their apply
    - motet.core.bundles.bundle_registry: the install a catalog's owner holds
    - motet.core.bundles.mcp_discovery: an organization's entries for an MCP server it installed
    - motet.core.workers.tasks: the worker's active discovery store (adopt)
    - motet.core.distributed.redis_manager: the lock release script

Usage:
    from motet.core.bundles.bundle_discovery import publish_version, schedule_adopt, withdraw

    publish_version(redis, "acme", "sales", version, descriptors, wait_seconds=190.0)   # deploy
    withdraw(redis, "acme", "sales")                                                     # undeploy
    schedule_adopt("acme", "deploy")                                                     # worker, on the notice

Notes:
    - Catalog scope ``None`` is the platform's catalog (``motet:``); its
      owner in the bundle registry is the platform. A tenant that follows
      the platform's shared install holds its own install record, so the
      deploy publishes the bundle into the tenant's catalog too.
    - A publish whose apply did not complete (the catalog writer lock held
      through its retries, the embedding service failed) leaves the marker
      unset, so the next publish or propagate tries again.
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Dict, List, Optional

import structlog

from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID, normalize_tenant_id, scoped_lock_key
from motet.core.utils.redis_decode import redis_text
from motet.core.workers.concurrency_primitives import WorkerThread, worker_sleep

logger = structlog.get_logger(__name__)

SOURCE_PREFIX = "bundle:"
VERSIONS_SUFFIX = "function_discovery:bundle_versions"
PLATFORM_SCOPE_PREFIX = "motet"
REDIS_CLIENT_ID = "bundle_discovery"

# A publish embeds the bundle's new documents; the lock outlives a slow one.
LOCK_TTL_SECONDS = 180
# A deploy waits out another deploy's publish (or its expired lock) rather than skip.
DEPLOY_LOCK_WAIT_SECONDS = 190.0
LOCK_POLL_SECONDS = 0.5
# The catalog writer lock is shared with every source's publisher.
APPLY_ATTEMPTS = 5
APPLY_RETRY_SECONDS = 2.0
APPLIED = frozenset({"applied", "unchanged"})

# What one publish or withdrawal did.
PUBLISHED = "published"
PRESENT = "present"  # the catalog already holds this version
SUPERSEDED = "superseded"  # the owner runs another version, or none
BUSY = "busy"  # another writer holds the bundle's lock
FAILED = "failed"  # the apply did not complete; the marker stays unset
WITHDRAWN = "withdrawn"


def source_id(bundle_id: str) -> str:
    return f"{SOURCE_PREFIX}{bundle_id}"


def scope_of_owner(owner: Optional[str]) -> Optional[str]:
    """The catalog a registry owner's installs are published in: the tenant's, or None for the platform's."""
    tenant = normalize_tenant_id(owner)
    return None if not tenant or tenant == PLATFORM_TENANT_ID else tenant


def owner_of_scope(scope: Optional[str]) -> str:
    """The registry owner whose install a catalog's bundle source must match."""
    return normalize_tenant_id(scope) or PLATFORM_TENANT_ID


def versions_key(scope: Optional[str]) -> str:
    """The marker hash: bundle id to the version the catalog's source holds."""
    return f"{normalize_tenant_id(scope) or PLATFORM_SCOPE_PREFIX}:{VERSIONS_SUFFIX}"


def lock_key(scope: Optional[str], bundle_id: str) -> str:
    """The lock that serializes writes of one bundle's source in one catalog."""
    return scoped_lock_key(scope, f"bundle_discovery:{bundle_id}")


def published_version(redis_client: Any, scope: Optional[str], bundle_id: str) -> str:
    """The version of ``bundle_id`` that ``scope``'s catalog holds, or ""."""
    raw = redis_client.hget(versions_key(scope), bundle_id)
    return redis_text(raw) if raw else ""


def _acquire(redis_client: Any, key: str, wait_seconds: float) -> Optional[str]:
    """Take ``key`` (SET NX with a TTL); wait up to ``wait_seconds``. The token, or None."""
    token = uuid.uuid4().hex
    deadline = time.monotonic() + max(wait_seconds, 0.0)
    while True:
        if redis_client.set(key, token, nx=True, ex=LOCK_TTL_SECONDS):
            return token
        if time.monotonic() >= deadline:
            return None
        worker_sleep(LOCK_POLL_SECONDS)


def _release(redis_client: Any, key: str, token: str) -> None:
    from motet.core.distributed.redis_manager import RELEASE_LOCK_SCRIPT

    try:
        redis_client.eval(RELEASE_LOCK_SCRIPT, 1, key, token)
    except Exception as exc:  # the TTL frees it
        logger.warning("bundle_discovery_lock_release_failed", lock_key=key, error=str(exc),
                       error_type=type(exc).__name__)


def _apply(scope: Optional[str], bundle_id: str, descriptors: List[Dict[str, Any]], *,
           tombstone: bool) -> Dict[str, Any]:
    """Persist the source intent and apply it, trying again while the catalog writer lock is held."""
    from motet.core.tools.catalog_publisher import apply_source_intent, persist_source_intent

    sid = source_id(bundle_id)
    try:
        persist_source_intent(tenant_id=scope, source_id=sid, descriptors=descriptors, tombstone=tombstone)
        result: Dict[str, Any] = {}
        for attempt in range(1, APPLY_ATTEMPTS + 1):
            result = apply_source_intent(tenant_id=scope, source_id=sid)
            if result.get("status") != "lock_unavailable" or attempt == APPLY_ATTEMPTS:
                return result
            worker_sleep(APPLY_RETRY_SECONDS)
        return result
    except Exception as exc:
        logger.error("bundle_discovery_apply_failed", tenant_id=scope, bundle_id=bundle_id, tombstone=tombstone,
                     error=str(exc), error_type=type(exc).__name__, exc_info=True)
        return {"status": "error", "error": str(exc)}


def publish_version(
    redis_client: Any,
    scope: Optional[str],
    bundle_id: str,
    bundle_version: str,
    descriptors: List[Dict[str, Any]],
    *,
    wait_seconds: float = 0.0,
    writer: str = "deploy",
) -> str:
    """Write ``bundle_version``'s descriptors as ``bundle_id``'s source in ``scope``'s catalog.

    Under the bundle's lock: refuses (``superseded``) when the catalog's
    owner does not have that version installed, does nothing (``present``)
    when the marker already names it, else publishes and sets the marker
    once the apply completes. ``busy`` when the lock stayed held for
    ``wait_seconds``.

    An MCP server's source in an organization's own catalog holds that
    organization's entries for it (``mcp_discovery.tenant_entries``), under
    a marker of their own; entries that cannot be worked out are ``failed``
    and nothing is written.
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.mcp_discovery import tenant_entries

    key = lock_key(scope, bundle_id)
    token = _acquire(redis_client, key, wait_seconds)
    if token is None:
        logger.info("bundle_discovery_publish_busy", tenant_id=scope, bundle_id=bundle_id,
                    bundle_version=bundle_version, writer=writer)
        return BUSY
    try:
        install = registry.get_install(redis_client, owner_of_scope(scope), bundle_id)
        installed = install.bundle_version if install is not None else ""
        if installed != bundle_version:
            logger.info("bundle_discovery_publish_superseded", tenant_id=scope, bundle_id=bundle_id,
                        bundle_version=bundle_version, installed_version=installed or None, writer=writer)
            return SUPERSEDED
        try:
            descriptors, marker = tenant_entries(redis_client, scope, bundle_id, bundle_version, list(descriptors))
        except Exception as exc:
            logger.error("bundle_discovery_tenant_entries_failed", tenant_id=scope, bundle_id=bundle_id,
                         bundle_version=bundle_version, writer=writer, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
            return FAILED
        if published_version(redis_client, scope, bundle_id) == marker:
            return PRESENT
        started = time.monotonic()
        result = _apply(scope, bundle_id, list(descriptors), tombstone=False)
        status = str(result.get("status") or "")
        if status not in APPLIED:
            logger.warning("bundle_discovery_publish_incomplete", tenant_id=scope, bundle_id=bundle_id,
                           bundle_version=bundle_version, status=status, error=result.get("error"), writer=writer)
            return FAILED
        redis_client.hset(versions_key(scope), bundle_id, marker)
        logger.info(
            "bundle_discovery_published", tenant_id=scope, bundle_id=bundle_id, bundle_version=bundle_version,
            marker=marker, writer=writer, descriptor_count=len(descriptors), status=status,
            seconds=round(time.monotonic() - started, 3),
            **{k: result.get(k) for k in ("added", "updated", "removed", "unchanged")},
        )
        return PUBLISHED
    finally:
        _release(redis_client, key, token)


def withdraw(redis_client: Any, scope: Optional[str], bundle_id: str, *,
             wait_seconds: float = DEPLOY_LOCK_WAIT_SECONDS) -> str:
    """Tombstone ``bundle_id``'s source in ``scope``'s catalog and clear its marker.

    Waits for the bundle's lock so a publish in flight finishes first (it
    saw the install, which is gone by now, or it wrote before this). A lock still held after ``wait_seconds`` has outlived its TTL's
    purpose; the withdrawal goes ahead and says so.
    """
    key = lock_key(scope, bundle_id)
    token = _acquire(redis_client, key, wait_seconds)
    if token is None:
        logger.warning("bundle_discovery_withdraw_lock_held", tenant_id=scope, bundle_id=bundle_id,
                       waited_seconds=wait_seconds)
    try:
        redis_client.hdel(versions_key(scope), bundle_id)
        result = _apply(scope, bundle_id, [], tombstone=True)
        status = str(result.get("status") or "")
        logger.info("bundle_discovery_withdrawn", tenant_id=scope, bundle_id=bundle_id, status=status,
                    **{k: result.get(k) for k in ("removed",)})
        return WITHDRAWN if status in APPLIED else FAILED
    finally:
        if token is not None:
            _release(redis_client, key, token)


def has_source(scope: Optional[str], bundle_id: str) -> bool:
    """Whether ``scope``'s catalog has an intent (live or tombstoned) for ``bundle_id``."""
    from motet.core.tools.catalog_publisher import load_source_intent

    return bool(load_source_intent(scope, source_id(bundle_id)))


def _active_store() -> Optional[Any]:
    from motet.core.workers.tasks import get_active_function_discovery_store

    return get_active_function_discovery_store()


def adopt_published(scope: Optional[str], reason: str) -> Optional[str]:
    """Adopt ``scope``'s catalog into this worker's discovery store when that is the catalog it serves."""
    active = _active_store()
    if active is None or normalize_tenant_id(getattr(active, "tenant_id", None)) != normalize_tenant_id(scope):
        return None
    outcome = active.adopt_published_catalog()
    logger.info("bundle_discovery_adopted", tenant_id=scope, reason=reason, outcome=outcome)
    return outcome


def schedule_adopt(scope: Optional[str], reason: str) -> None:
    """Adopt ``scope``'s catalog on a thread of its own (an observer must not block on Valkey)."""

    def _adopt() -> None:
        try:
            adopt_published(scope, reason)
        except Exception as exc:
            logger.warning("bundle_discovery_adopt_failed", tenant_id=scope, reason=reason, error=str(exc),
                           error_type=type(exc).__name__)

    WorkerThread(target=_adopt, daemon=True).start()
