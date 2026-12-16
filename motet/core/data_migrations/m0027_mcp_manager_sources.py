"""
Motet - Stored-data migration 0027: MCP managers' catalog sources tombstoned

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-31

Description:
    An MCP server's tools reach a discovery catalog from its installed
    ``mcp`` bundle version (the ``bundle:<server>`` source the install
    publishes). MCP managers publish no sources of their own, so a stored
    ``mcp:<server>`` source a manager wrote is stale: it would keep a
    server's tools in a catalog after the tenant removed the server. This
    migration tombstones every live ``mcp:*`` source intent in every
    tenant's catalog and the platform's, and applies the tombstone, which
    takes out the documents still tagged with that source (a document the
    bundle's source has published since is the bundle's and stays).

Dependencies:
    - motet.core.tools.catalog_publisher: stored source intents, the tombstone and its apply
    - motet.core.tenancy.tenant_domains: the provisioned tenants

Usage:
    python -m motet.core.data_migrations plan --only 0027_mcp_manager_sources
    python -m motet.core.data_migrations apply

Notes:
    - Report rows: one per stale source (``tombstoned``, with the apply's
      status). A tombstone whose apply did not finish stays stored, and a
      catalog rebuild leaves the source out. A second run finds every
      catalog current.
    - Runs in the expand phase: the previous build's managers already
      publish nothing for an installed server.
"""

from __future__ import annotations

from typing import Iterable, List, Optional

import structlog

from motet.core.data_migrations.base import CURRENT, DataMigration, MigrationContext, Report

logger = structlog.get_logger(__name__)

MIGRATION_ID = "0027_mcp_manager_sources"
#: The prefix an MCP manager's own catalog source carried.
_MANAGER_SOURCE_PREFIX = "mcp:"


def _catalogs(tenants: Optional[Iterable[str]]) -> List[Optional[str]]:
    """The catalogs to look in: the named tenants, else every provisioned tenant and the platform's (None)."""
    if tenants:
        return [t for t in tenants if t]
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry

    return [None, *sorted(d.tenant_id for d in TenantDomainRegistry().list_domains() if d.tenant_id)]


def tombstone_manager_sources(redis: object, *, tenants: Optional[Iterable[str]] = None, apply: bool) -> List[Report]:
    """Every live ``mcp:*`` source tombstoned (and applied) when ``apply``; one report row per source, or per catalog."""
    from motet.core.tools.catalog_publisher import (
        apply_source_intent,
        load_source_intent,
        persist_source_intent,
        stored_source_ids,
    )

    reports: List[Report] = []
    for tenant_id in _catalogs(tenants):
        catalog = tenant_id or "platform"
        stale = [sid for sid in stored_source_ids(tenant_id, redis_client=redis)
                 if sid.startswith(_MANAGER_SOURCE_PREFIX) and not load_source_intent(tenant_id, sid).get("tombstone")]
        if not stale:
            reports.append({"store": "discovery_sources", "key": catalog, "status": CURRENT})
            continue
        for source_id in stale:
            row: Report = {"store": "discovery_sources", "key": f"{catalog}/{source_id}",
                           "status": "tombstoned" if apply else "would_tombstone"}
            if apply:
                persist_source_intent(tenant_id=tenant_id, source_id=source_id, descriptors=[], tombstone=True)
                try:
                    row["applied"] = apply_source_intent(tenant_id=tenant_id, source_id=source_id).get("status")
                except Exception as exc:  # the stored tombstone still keeps the source out of a rebuild
                    logger.warning("mcp_manager_source_tombstone_apply_failed", catalog=catalog,
                                   source_id=source_id, error=str(exc))
                    row["applied"] = f"pending: {type(exc).__name__}: {exc}"
            reports.append(row)
    return reports


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Every catalog (or ``ctx.tenants``); its MCP managers' sources tombstoned when ``apply``."""
    return tombstone_manager_sources(ctx.redis, tenants=ctx.tenants, apply=apply)


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Tombstone the MCP managers' own catalog sources (mcp:*): a server's tools come from its mcp bundle",
    run=run,
)
