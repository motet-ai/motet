"""
Motet - Stored-data migration 0008: discovery catalogs hold all their stored sources

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    A function-discovery catalog is the platform's entries (a tenant's copy)
    plus the sources stored for it (``{scope}:function_discovery:source:*``:
    bundles, MCP services, user workflows). A catalog whose manifest lacks
    documents of a stored source cannot show them to ``core.tools_search``,
    though the documents themselves may still be indexed. This migration
    finds each catalog with a stored source it lacks documents of and
    rebuilds it from its parts (``catalog_publisher.rebuild_catalog``),
    under the catalog's writer lock.

Dependencies:
    - motet.core.data_migrations.base: DataMigration, MigrationContext
    - motet.core.tools.catalog_publisher: the stored sources, the rebuild

Usage:
    python -m motet.core.data_migrations plan --only 0008_discovery_catalog_sources
    python -m motet.core.data_migrations apply

Notes:
    - One report row per catalog that lacks a source's documents, naming
      the sources and how many documents each lacks. A second run finds
      none.
    - The rebuild embeds the documents again through the embedding service
      (the platform service's ``MOTET_EMBEDDING_ENDPOINT``).
    - Caught up by the scheduled pass only (``catch_up=BACKGROUND``):
      it rebuilds and re-embeds a discovery catalog, a per-tenant cost a first message
      would feel at a wake.
"""

from __future__ import annotations

from typing import Any, List, Optional

from motet.core.data_migrations.base import BACKGROUND, DataMigration, MigrationContext, Report

MIGRATION_ID = "0008_discovery_catalog_sources"
PLATFORM_SCOPE = "motet"
SOURCE_MARK = ":function_discovery:source:"


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def catalog_scopes(redis: Any, tenants: Optional[List[str]] = None) -> List[Optional[str]]:
    """The catalogs with stored sources: tenant ids, and ``None`` for the platform's (only these ``tenants`` when given)."""
    from motet.core.tenancy.tenant_projection import for_each_tenant

    def has_sources(prefix: str) -> bool:
        return next(iter(redis.scan_iter(match=f"{prefix}{SOURCE_MARK}*", count=500)), None) is not None

    found = [t for t in for_each_tenant(redis) if has_sources(t)]
    if has_sources(PLATFORM_SCOPE):
        found.append(PLATFORM_SCOPE)
    named = [None if scope == PLATFORM_SCOPE else scope for scope in sorted(found)]
    if tenants is not None:
        named = [scope for scope in named if scope in tenants]
    return named


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """One row per catalog lacking a stored source's documents; each is rebuilt from its parts when ``apply``."""
    from motet.core.tools import catalog_publisher as publisher

    reports: List[Report] = []
    for scope in catalog_scopes(ctx.redis, ctx.tenants):
        store = publisher.open_discovery_store(scope)
        missing = publisher.sources_missing_from_catalog(scope, store=store)
        if not missing:
            continue
        row: Report = {"store": "valkey", "key": store._shared_manifest_key, "tenant_id": scope or PLATFORM_SCOPE,
                       "sources_missing": missing}
        if apply:
            outcome = publisher.rebuild_catalog_if_missing(scope, lock_owner=MIGRATION_ID)
            row["status"] = outcome["status"]
            if "sources" in outcome:
                row["sources"] = outcome["sources"]
        else:
            row["status"] = "would_rebuild"
        reports.append(row)
    return reports


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Rebuild each discovery catalog that lacks documents of a stored source",
    run=run,
    catch_up=BACKGROUND,
)
