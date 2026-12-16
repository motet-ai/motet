"""
Motet - Catalog republish: every tenant's discovery sources written again from their records

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    A repair for tenants whose discovery source intents were never
    change-logged (``catalog_source``) and so do not come back with a
    tenant restore. For every tenant the tenant record knows, the
    discovery source of each bundle the tenant installed itself is written
    again from its install record (``deploy.republish_tenant_discovery``;
    MCP servers are bundles), each user workflow's from its definition,
    then the tool catalog is rebuilt from the sources where it lacks their
    documents (``rebuild_catalog_if_missing``). It is idempotent: a source
    already at its version is left alone.

Dependencies:
    - motet.core.bundles.deploy: ``republish_tenant_discovery``
    - motet.core.workflow.user_catalog: user workflow ids and their discovery sync
    - motet.core.tools.catalog_publisher: ``rebuild_catalog_if_missing``
    - motet.core.tenancy.tenant_catalog_record: the known tenants

Usage:
    Run in the platform container, which holds the catalog login:

        python -m motet.core.tools.catalog_republish

    It prints one ``CATALOG_REPUBLISH {json}`` line: per tenant, the
    bundles republished, the user workflow count and the catalog status.

Notes:
    - Tenant work: each tenant's Valkey is woken for it (``waking``).
    - A tenant that fails is reported with its error and the others still run;
      the exit status is 1 when any failed.
"""

from __future__ import annotations

import json
import sys
from typing import Any, Dict, Optional, Sequence

import structlog

logger = structlog.get_logger(__name__)

MARKER = "CATALOG_REPUBLISH"


def republish_every_tenant(tenant_ids: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """Every known tenant's discovery sources written again from the records, then its catalog rebuilt."""
    from motet.core.bundles.deploy import republish_tenant_discovery
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.distributed.tenant_keys import is_platform_tenant_id
    from motet.core.distributed.tenant_valkey_sleep import waking
    from motet.core.tenancy.tenant_catalog_record import get_tenant_catalog_record
    from motet.core.tools.catalog_publisher import rebuild_catalog_if_missing
    from motet.core.workflow.user_catalog import list_user_workflow_ids, sync_user_workflow_discovery

    tenants = sorted(t for t in (tenant_ids or get_tenant_catalog_record().indexed_ids()) if t and not is_platform_tenant_id(t))
    routed = get_sync_redis_client("catalog_republish")  # the registry reads are on both planes
    report: Dict[str, Any] = {}
    errors: Dict[str, str] = {}
    for tenant_id in tenants:
        with waking(tenant_id):  # each tenant's own upkeep, one at a time: it wakes that tenant only
            try:
                bundles = republish_tenant_discovery(routed, tenant_id)
                workflows = list_user_workflow_ids(tenant_id)
                for workflow_id in workflows:
                    sync_user_workflow_discovery("register", workflow_id, tenant_id)
                catalog = rebuild_catalog_if_missing(tenant_id, lock_owner="catalog_republish")
                report[tenant_id] = {"bundles": bundles, "workflows": len(workflows), "catalog": catalog["status"]}
            except Exception as exc:
                logger.error("catalog_republish_failed", tenant_id=tenant_id, error=str(exc),
                             error_type=type(exc).__name__, exc_info=True)
                errors[tenant_id] = f"{type(exc).__name__}: {exc}"
    return {"republished": report, "errors": errors}


def main(argv: Sequence[str]) -> int:
    report = republish_every_tenant(list(argv) or None)
    logger.info("catalog_republish", tenants=len(report["republished"]), errors=len(report["errors"]))
    print(f"{MARKER} {json.dumps(report, default=str, sort_keys=True)}")
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))


__all__ = ["MARKER", "main", "republish_every_tenant"]
