"""
Motet - Stored-data migration 0004: memory vector rows hold no tags

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    A memory vector row (``{T}:memvec:{id}``) carries the embedding and the
    retrieval fields recall filters on (tenant, principal, project,
    conversation, scope, type, agent, fact state, kind and source). It holds
    no tags: a row's tags are sealed in its KV row, and nothing searches the
    index by tag. This migration deletes the ``user_tags`` field from every
    tenant's memory vector rows and writes each changed row to the tenant's
    change log as it now stands, so the Postgres record (newest change wins)
    keeps no tags either. The index check that runs after the migrations
    then rebuilds each memory index without the ``user_tags`` attribute.

Dependencies:
    - motet.core.data_migrations.m0002_fact_record: the vector row rewrite
      (HDEL plus the change-log entry) and the key helpers
    - motet.core.utils.redis_decode: key decoding

Usage:
    python -m motet.core.data_migrations plan --only 0004_vector_user_tags
    python -m motet.core.data_migrations apply

Notes:
    - Report rows name the key only, never the tags.
    - A second run finds no row with the field and reports nothing.
    - The embedding and every other field are kept; nothing is re-embedded.
"""

from __future__ import annotations

from typing import Any, Iterable, List, Optional

from motet.core.data_migrations.base import DataMigration, MigrationContext, Report
from motet.core.data_migrations.m0002_fact_record import (
    _as_bytes_map,
    _rewrite_vector_row,
    _tenant_and_logical,
    _vector_prefix,
)
from motet.core.utils.redis_decode import redis_text
from motet.core.tenancy.tenant_projection import scan_each_tenant

MIGRATION_ID = "0004_vector_user_tags"

_TAG_FIELD = b"user_tags"


def strip_vector_tags(redis: Any, binary: Any, *, vector_prefix: str, tenants: Optional[Iterable[str]] = None,
                      apply: bool) -> List[Report]:
    """Every memory vector row still holding ``user_tags`` loses it, change logged without it."""
    wanted_tenants = set(tenants) if tenants else None
    reports: List[Report] = []
    for raw in scan_each_tenant(redis, f"{vector_prefix}*", platform=True, count=1000):
        key = redis_text(raw)
        tenant_id, logical = _tenant_and_logical(key)
        if wanted_tenants is not None and tenant_id not in wanted_tenants:
            continue
        if redis_text(redis.type(key)) != "hash":
            continue
        stored = _as_bytes_map(binary.hgetall(key) or {})
        if _TAG_FIELD not in stored:
            continue
        if apply:
            _rewrite_vector_row(binary, tenant_id, logical, stored, {}, [_TAG_FIELD])
        reports.append({"store": "memory_vector", "key": key, "status": "updated" if apply else "would_update",
                        "removed_tags": True})
    return reports


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Every memory vector row in every tenant (or ``ctx.tenants``) that holds tags; one report row each."""
    binary = ctx.redis_binary if ctx.redis_binary is not None else ctx.redis
    return strip_vector_tags(ctx.redis, binary, vector_prefix=_vector_prefix(), tenants=ctx.tenants, apply=apply)


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Remove the user_tags field from memory vector rows (tags stay sealed in the KV row)",
    run=run,
)
