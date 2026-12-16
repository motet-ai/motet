"""
Motet - Stored-data migration 0026: shared files in their project's shared set

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    A project's shared files are listed from one sorted set
    (``{T}:idx:art:tenant:{T}:project:{P}:shared``,
    ``motet.core.artifacts.indexes.shared_suffix``), which the stores'
    ``set_project_share`` keeps in step with each file's ``project_share``
    mark. This migration puts every file already shared into its project's
    set: it reads each project's uploads, tool results and generated
    images from their project listing sets and opens each one's metadata
    through the artifact store (the mark is inside the sealed metadata on
    the Valkey store), adding the shared ones, scored by creation time.

Dependencies:
    - motet.core.artifacts.indexes: the project listing and shared sets
    - motet.core.artifacts.project_files: share_of (the mark)
    - motet.core.distributed.tenant_keys: tenant key prefixes

Usage:
    python -m motet.core.data_migrations plan --only 0026_project_shared_files_index
    python -m motet.core.data_migrations apply

Notes:
    - Report rows: one per project with shared files (``shared_files``:
      how many were missing from the set), and one per file whose metadata
      does not open (``unreadable``, left out). A second run reports every
      project current.
    - Runs in the expand phase: the previous build never reads the set.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

import structlog

from motet.core.data_migrations.base import CURRENT, UNREADABLE, DataMigration, MigrationContext, Report
from motet.core.utils.redis_decode import redis_text
from motet.core.tenancy.tenant_projection import scan_each_tenant

logger = structlog.get_logger(__name__)

MIGRATION_ID = "0026_project_shared_files_index"
#: The kinds a shared file can be: an upload, or a file a chat made.
_KINDS = ("user_upload", "tool_artifact", "generated_image")


def _project_kind_set(key: str) -> Optional[Tuple[str, str]]:
    """(tenant, project) of a project's listing set of one of ``_KINDS``, or None for any other key."""
    head, sep, rest = key.partition(":idx:art:tenant:")
    if not sep or ":project:" not in rest:
        return None
    tenant_part, _, tail = rest.partition(":project:")
    project_id, sep, kind = tail.rpartition(":kind:")
    if not sep or kind not in _KINDS or ":" in project_id or tenant_part != head:
        return None
    return head, project_id


def index_shared_files(redis: Any, store: Any, *, tenants: Optional[Iterable[str]] = None,
                       apply: bool) -> List[Report]:
    """Every shared file in its project's shared set; one report row per project with shared files."""
    from motet.core.artifacts.indexes import shared_suffix
    from motet.core.artifacts.project_files import share_of
    from motet.core.distributed.tenant_keys import decode_redis_id, tenant_key

    wanted = set(tenants) if tenants else None
    shared: Dict[Tuple[str, str], int] = {}
    missing: Dict[Tuple[str, str], int] = {}
    reports: List[Report] = []
    for raw in scan_each_tenant(redis, "idx:art:tenant:*:project:*:kind:*", platform=True, count=1000):
        key = redis_text(raw)
        found = _project_kind_set(key)
        if found is None or (wanted is not None and found[0] not in wanted):
            continue
        tenant_id, project_id = found
        shared_key = tenant_key(tenant_id, f"idx:art:tenant:{tenant_id}{shared_suffix(project_id)}")
        for member, score in redis.zrange(key, 0, -1, withscores=True) or []:
            artifact_id = str(decode_redis_id(member))
            try:
                meta = store.get_metadata(artifact_id, tenant_id, None, project_id)
            except Exception as e:  # a row that does not open is reported, not fatal
                logger.warning("shared_file_metadata_unreadable", tenant_id=tenant_id, artifact_id=artifact_id,
                               error=str(e), error_type=type(e).__name__)
                reports.append({"store": "shared_files", "key": f"{tenant_id}/{artifact_id}", "status": UNREADABLE,
                                "reason": type(e).__name__})
                continue
            if share_of(meta) is None:
                continue
            shared[found] = shared.get(found, 0) + 1
            if redis.zscore(shared_key, artifact_id) is not None:
                continue
            missing[found] = missing.get(found, 0) + 1
            if apply:
                redis.zadd(shared_key, {artifact_id: float(score)})
    for tenant_id, project_id in sorted(shared):
        count = missing.get((tenant_id, project_id), 0)
        row: Report = {"store": "shared_files", "key": f"{tenant_id}/{project_id}"}
        if count:
            row.update(status="indexed" if apply else "would_index", files=count)
        else:
            row.update(status=CURRENT)
        reports.append(row)
    return reports


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Every shared file of every tenant (or ``ctx.tenants``) in its project's shared set when ``apply``."""
    if ctx.artifact_store is None:
        raise RuntimeError("0026_project_shared_files_index needs the artifact store")
    return index_shared_files(ctx.redis, ctx.artifact_store, tenants=ctx.tenants, apply=apply)


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Put every file shared with a project into the project's shared set",
    run=run,
)
