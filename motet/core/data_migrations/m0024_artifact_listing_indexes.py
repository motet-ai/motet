"""
Motet - Stored-data migration 0024: artifacts in their person, project and conversation listing sets

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    Both artifact stores list from sorted sets of ids
    (``{T}:idx:art:tenant:{T}{suffix}``, ``motet.core.artifacts.indexes``),
    and a listing reads the narrowest set its filters name: one person's
    artifacts in a project, a project's artifacts of a kind, a
    conversation's. This migration puts every stored artifact into every
    set it belongs to, read from the plaintext fields of its metadata hash
    (``{T}:meta:art:{id}`` on the S3 store, ``{T}:art:{id}`` on the Redis
    store): its owner, project, kind, source and, where the hash names it,
    its conversation. Nothing is decrypted.

    It also clears any expiry on a listing set. A set never carries one:
    expiring, it would take files kept until deleted out of every listing.

Dependencies:
    - motet.core.artifacts.indexes: the sets an artifact is in
    - motet.core.distributed.tenant_keys: tenant key prefixes

Usage:
    python -m motet.core.data_migrations plan --only 0024_artifact_listing_indexes
    python -m motet.core.data_migrations apply

Notes:
    - Report rows: one per tenant (``artifact_index``: how many artifacts
      were missing from a set and how many entries were added) and one per
      listing set that had an expiry (``artifact_index_expiry``). A second
      run reports every tenant current.
    - A hash without a kind or creation time is reported unreadable and
      left out of the sets.
    - Runs in the expand phase: the previous build reads only the tenant,
      kind, source and conversation sets, which stay as they are.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Optional

from motet.core.data_migrations.base import CURRENT, UNREADABLE, DataMigration, MigrationContext, Report
from motet.core.utils.redis_decode import redis_text
from motet.core.tenancy.tenant_projection import scan_each_tenant

MIGRATION_ID = "0024_artifact_listing_indexes"
_FIELDS = ("kind", "created_at", "principal_id", "project_id", "source_artifact_id", "conversation_id", "metadata")


def _artifact_of(key: str) -> Optional[tuple]:
    """(tenant, artifact id) of an artifact metadata hash key, or None for any other key."""
    parts = key.split(":")
    if len(parts) == 3 and parts[1] == "art":
        return parts[0], parts[2]
    if len(parts) == 4 and parts[1] == "meta" and parts[2] == "art":
        return parts[0], parts[3]
    return None


def _is_listing_set(key: str) -> bool:
    parts = key.split(":", 3)
    return len(parts) >= 3 and parts[1] == "idx" and parts[2] == "art"


def _conversation(fields: Dict[str, str]) -> Optional[str]:
    if fields.get("conversation_id"):
        return fields["conversation_id"]
    try:
        bag = json.loads(fields.get("metadata") or "{}")
    except ValueError:
        return None
    if not isinstance(bag, dict):
        return None
    return str(bag.get("conversation_id") or "") or None


def index_artifacts(redis: Any, *, tenants: Optional[Iterable[str]] = None, apply: bool) -> List[Report]:
    """Every artifact in every set it belongs to, and no listing set with an expiry; report rows per tenant."""
    from motet.core.artifacts.indexes import index_suffixes
    from motet.core.distributed.tenant_keys import tenant_key

    wanted = set(tenants) if tenants else None
    missing_artifacts: Dict[str, int] = {}
    added: Dict[str, int] = {}
    reports: List[Report] = []
    for raw in scan_each_tenant(redis, "*art:*", platform=True, count=1000):
        key = redis_text(raw)
        tenant = key.split(":", 1)[0]
        if wanted is not None and tenant not in wanted:
            continue
        if _is_listing_set(key):
            if int(redis.ttl(key) or -1) > 0:
                if apply:
                    redis.persist(key)
                reports.append({"store": "artifact_index_expiry", "key": key,
                                "status": "persisted" if apply else "would_persist"})
            continue
        owner = _artifact_of(key)
        if owner is None or redis_text(redis.type(key)) != "hash":
            continue
        tenant_id, artifact_id = owner
        missing_artifacts.setdefault(tenant_id, 0)
        added.setdefault(tenant_id, 0)
        # A Redis-store hash written before its fields defaulted to "" holds an absent one as "None".
        fields = {name: "" if value is None or redis_text(value) == "None" else redis_text(value)
                  for name, value in zip(_FIELDS, redis.hmget(key, list(_FIELDS)))}
        if not fields["kind"] or not fields["created_at"]:
            reports.append({"store": "artifact_index", "key": key, "status": UNREADABLE,
                            "reason": "no kind or creation time"})
            continue
        sets = [tenant_key(tenant_id, f"idx:art:tenant:{tenant_id}{suffix}") for suffix in index_suffixes(
            kind=fields["kind"], source_artifact_id=fields["source_artifact_id"] or None,
            conversation_id=_conversation(fields), principal_id=fields["principal_id"] or None,
            project_id=fields["project_id"] or None)]
        absent = [s for s in sets if redis.zscore(s, artifact_id) is None]
        if not absent:
            continue
        missing_artifacts[tenant_id] += 1
        added[tenant_id] += len(absent)
        if apply:
            created_at = float(fields["created_at"])
            pipe = redis.pipeline(transaction=False)
            for s in absent:
                pipe.zadd(s, {artifact_id: created_at})
            pipe.execute()
    for tenant_id in sorted(missing_artifacts):
        if not missing_artifacts[tenant_id]:
            reports.append({"store": "artifact_index", "key": tenant_id, "status": CURRENT})
            continue
        reports.append({"store": "artifact_index", "key": tenant_id, "status": "indexed" if apply else "would_index",
                        "artifacts": missing_artifacts[tenant_id], "entries": added[tenant_id]})
    return reports


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Every artifact of every tenant (or ``ctx.tenants``) in its listing sets when ``apply``."""
    return index_artifacts(ctx.redis, tenants=ctx.tenants, apply=apply)


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Put every artifact in its person, project and conversation listing sets; listing sets never expire",
    run=run,
)
