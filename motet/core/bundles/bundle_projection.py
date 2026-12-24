"""
Motet - Bundle projection: the bundle registries in Valkey

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    The write-through projection of an owner's bundle record into the
    Valkey keys every reader uses (workers and seats included): the owner's
    ``{owner}:bundle_registry:*`` keys (package records and versions,
    installs, the newest history, withdrawals, the image index, declined
    names, source claims) and its fields and members in the
    platform's indexes (``motet:bundle_installs:{name}`` and its
    ``:publisher`` hash, ``motet:bundle_installs:_tenants``,
    ``motet:bundle_publishers``, ``motet:bundle_image_owners``).

    ``project_owner`` replaces the owner's projection, only when the record
    revision is newer: the owner's keys in one Lua script under
    ``{owner}:bundle_registry:catalog_rev``, then (a tenant owner) its fields
    and members in the platform's indexes in a second under
    ``motet:catalog:rev:bundle:{owner}``, each refusing an older revision on
    its own; keys the record no longer holds are deleted. The keys a projection wrote
    are listed in ``{owner}:bundle_registry:catalog_keys``, so the next one
    knows what to delete without scanning the keyspace (it scans the owner's
    prefix only when that list is missing: the first projection, a flush). ``reconcile_bundle_projection``
    (the platform worker's ``imf.catalog.project``) re-projects every owner
    whose Valkey revision is missing or behind and then moves that owner's
    generation, so its workers converge on the rebuilt registry.

Dependencies:
    - motet.core.records.cache: ``ProjectionOp``, ``project``, ``reconcile_projection``
    - motet.core.bundles.bundle_registry: key names and record models
    - motet.core.bundles.bundle_record: the record and ``OwnerState``

Usage:
    from motet.core.bundles.bundle_projection import project_owner, reconcile_bundle_projection
    project_owner(redis, "acme", rev, state)              # after a write
    reconcile_bundle_projection(redis, get_bundle_record())

Notes:
    - The generation (``gen``), the shared generation and what each owner
      has seen of it (``shared_gen``, ``shared_seen``) and the workers'
      reports (``loaded:{worker}``) are Valkey working state: a projection
      never touches them.
    - A projection that fails after a write is logged, not raised: the
      record holds the write, and the reconcile repairs Valkey.
    - A full pass also writes every owner's name index
      (``{owner}:bundle_names``), so the index seats read is rebuilt after
      a flush and is never older than one pass.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Set

import structlog

from motet.core.bundles import bundle_registry as registry
from motet.core.bundles.bundle_record import BundleRecord, OwnerState
from motet.core.distributed.tenant_keys import product_key
from motet.core.records.cache import ProjectionOp, project, reconcile_projection
from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

SENTINEL_KEY = product_key("catalog:projected:bundle")
# Valkey working state under an owner's registry prefix: never projected, never deleted by one.
WORKING_SUFFIXES = ("gen", "shared_gen", "shared_seen", "catalog_rev")
WORKING_PREFIXES = ("loaded:",)


def revision_key(owner: str) -> str:
    """Under ``{owner}:bundle_registry:``, which the Valkey gateway makes read-only for seats."""
    return registry.registry_key(owner, "catalog_rev")


def platform_revision_key(owner: str) -> str:
    """The revision of a tenant owner's fields and members in the platform's bundle indexes."""
    return product_key(f"catalog:rev:bundle:{owner}")


def manifest_key(owner: str) -> str:
    """The set of keys the owner's last projection wrote, so the next one deletes what the record dropped."""
    return registry.registry_key(owner, "catalog_keys")


def _entry_text(entry: Dict[str, Any]) -> str:
    return json.dumps(entry, sort_keys=True)


def _is_working(owner: str, key: str) -> bool:
    suffix = key[len(registry.registry_key(owner, "")):]
    return suffix in WORKING_SUFFIXES or suffix.startswith(WORKING_PREFIXES)


def projection_ops(state: OwnerState, existing: Set[str]) -> List[ProjectionOp]:
    """The owner's keys as the record holds them, and deletes for ``existing`` keys it no longer holds."""
    owner = state.owner
    ops: List[ProjectionOp] = []
    versions: Dict[str, Dict[str, float]] = {}
    for (name, version), (record, published_at) in sorted(state.packages.items()):
        ops.append(ProjectionOp.string(registry.package_key(owner, name, version),
                                       registry.PackageRecord(**record).model_dump_json()))
        versions.setdefault(name, {})[version] = published_at
    for name, scored in versions.items():
        ops.append(ProjectionOp.scores(registry.versions_key(owner, name), scored))
    ops.append(ProjectionOp.members(registry.packages_key(owner), versions))
    for name, record in sorted(state.installs.items()):
        ops.append(ProjectionOp.string(registry.install_key(owner, name),
                                       registry.InstallRecord(**record).model_dump_json()))
    ops.append(ProjectionOp.members(registry.installs_key(owner), state.installs))
    for name, entries in sorted(state.history.items()):
        ops.append(ProjectionOp.scores(registry.history_key(owner, name),
                                       {_entry_text(entry): at for at, entry in entries}))
    for name, by_version in sorted(state.withdrawn.items()):
        ops.append(ProjectionOp.hash(registry.withdrawn_key(owner, name),
                                     {version: _entry_text(entry) for version, entry in by_version.items()}))
    for content_key, entry in sorted(state.images.items()):
        ops.append(ProjectionOp.string(registry.image_key(owner, content_key), _entry_text(entry)))
    ops.append(ProjectionOp.members(registry.images_key(owner), state.images))
    ops.append(ProjectionOp.members(registry.declined_key(owner), state.declined))
    for name, source in sorted(state.claims.items()):
        ops.append(ProjectionOp.string(registry.claim_key(owner, name), source))
    ops.append(ProjectionOp.hash(registry.sources_key(owner),
                                 {source: name for name, source in sorted(state.claims.items()) if source}))

    projected = {op.key for op in ops} | {manifest_key(owner)}
    ops.extend(ProjectionOp(key, "d") for key in sorted(existing - projected) if not _is_working(owner, key))
    ops.append(ProjectionOp.members(manifest_key(owner), projected))

    for name in sorted(set(state.installs) | set(state.history)):
        install = state.installs.get(name)
        ops.append(ProjectionOp.field(registry.install_index_key(name), owner,
                                      str(install["bundle_version"]) if install else None))
        ops.append(ProjectionOp.field(registry.install_publisher_index_key(name), owner,
                                      str(install["publisher"]) if install else None))
    ops.append(ProjectionOp.member(product_key(registry.INSTALL_INDEX_TENANTS), owner, bool(state.history)))
    ops.append(ProjectionOp.member(product_key(registry.PUBLISHERS_INDEX), owner, state.published))
    ops.append(ProjectionOp.member(product_key(registry.IMAGE_OWNERS_INDEX), owner, bool(state.images)))
    return ops


def _existing_keys(redis_client: Any, owner: str) -> Set[str]:
    """The keys the last projection wrote; a scan of the owner's prefix when there is no manifest (first time, a flush)."""
    listed = redis_client.smembers(manifest_key(owner))
    if listed:
        return {redis_text(k) for k in listed}
    # A cursor loop, not scan_iter: the platform's portal client runs one command per call.
    keys: Set[str] = set()
    cursor: Any = 0
    while True:
        cursor, batch = redis_client.scan(cursor=cursor, match=registry.registry_key(owner, "*"), count=500)
        keys.update(redis_text(k) for k in batch)
        if int(cursor) == 0:
            return keys


def project_owner(redis_client: Any, owner: str, revision: int, state: OwnerState) -> bool:
    """Project ``owner``'s registry at ``revision``; True when Valkey took it. Never raises.

    An owner whose Valkey sleeps (and whose work this is not) answers
    ``ASLEEP``: skipped, not failed (logged at info); the catalog pass
    projects it after its wake.
    """
    from motet.core.distributed.tenant_valkey_sleep import skipped_tenant

    try:
        ops = projection_ops(state, _existing_keys(redis_client, owner))
        return project(redis_client, revision_key(owner), revision, ops,
                       platform_revision_key=platform_revision_key(owner))
    except Exception as exc:
        if skipped_tenant(exc, what="bundle_projection", tenant_id=owner):
            return False
        logger.error("bundle_projection_failed", owner=owner, revision=revision, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return False


def reconcile_bundle_projection(redis_client: Any, record: BundleRecord, *, force: bool = False) -> Dict[str, Any]:
    """Rebuild missing or stale owner projections, then move each rebuilt owner's generation.

    A full pass then writes every owner's name index (``bundle_names.publish_indexes``), the
    platform's and so every tenant's: the index seats read is never older than one pass.
    """
    from motet.core.bundles.bundle_names import publish_indexes
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID

    def _rebuild(owner: str) -> bool:
        revision, state = record.snapshot(owner)
        if not project_owner(redis_client, owner, revision, state):
            return False
        registry.bump_generation(redis_client, owner)
        return True

    def _names(owners: Set[str]) -> Dict[str, Any]:
        publish_indexes(redis_client, [PLATFORM_TENANT_ID, *sorted(owners)])
        return {}

    return reconcile_projection(
        redis_client, label="bundle", sentinel_key=SENTINEL_KEY, revisions=record.revisions,
        revision_key=revision_key, rebuild=_rebuild, after=_names, force=force,
        platform_revision_key=platform_revision_key,
    )


__all__ = [
    "SENTINEL_KEY",
    "manifest_key",
    "platform_revision_key",
    "project_owner",
    "projection_ops",
    "reconcile_bundle_projection",
    "revision_key",
]
