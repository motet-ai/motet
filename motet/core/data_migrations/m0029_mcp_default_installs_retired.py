"""
Motet - Stored-data migration 0029: the operator's default MCP installs and its workflow bundles retired

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    Every MCP server an organization runs is installed by its admin
    through a review; the platform installs none for every tenant. A
    stack whose platform holds a shared install of ``playwright`` and
    ``google_workspace`` (each tenant's copy following the platform's
    newest version) and the operator's workflow bundles
    (``playwright-workflows``, ``google-workspace-workflows``) is brought
    to that by this migration:

    - pins each tenant's copy of those two servers to the version it runs,
      so its current tools (all on, no new rules) are its review and the
      publisher's next version waits for its admin;
    - removes the platform's shared install of them, so a new tenant is not
      given them; the platform's package versions stay, so both are in
      every tenant's gallery at once (the next operator publish installs
      them for the operator tenant);
    - undeploys the two workflow bundles everywhere (``core.undeploy_bundle``
      on the platform worker), which takes out their installs, packages,
      discovery entries and workers' copies.

Dependencies:
    - motet.core.bundles.bundle_registry: installs, the platform's shared generation
    - motet.core.bundles.deploy: core.undeploy_bundle, run on the platform worker
    - motet.core.workers.command_invoker: run_on_platform, dispatching it from the platform container

Usage:
    python -m motet.core.data_migrations plan --only 0029_mcp_default_installs_retired
    python -m motet.core.data_migrations apply --phase contract

Notes:
    - Runs in the contract phase: the previous build installs shared bundles
      for new tenants and publishes the workflow bundles; ``finish-deploy``
      runs it once no seat runs that build, before the operator publish.
    - Report rows: one per tenant copy (``pinned``), per platform shared
      install (``unshared``) and per workflow bundle (``undeployed``, with
      the command's status). A failed undeploy fails the migration, so the
      next run tries it again. A second run finds each ``current``.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

import structlog

from motet.core.data_migrations.base import CURRENT, PHASE_CONTRACT, DataMigration, MigrationContext, Report

logger = structlog.get_logger(__name__)

MIGRATION_ID = "0029_mcp_default_installs_retired"
#: The servers the platform installed for every tenant.
_DEFAULT_SERVERS = ("playwright", "google_workspace")
#: The operator's workflow bundles published beside them.
_WORKFLOW_BUNDLES = ("playwright-workflows", "google-workspace-workflows")
_BY = "migration:" + MIGRATION_ID


def _undeploy_everywhere(bundle_id: str) -> str:
    """``core.undeploy_bundle`` for every owner of ``bundle_id``, on the platform worker; its deploy status."""
    import uuid

    from motet.core.bundles.deploy import undeploy_bundle
    from motet.core.bundles.deploy_models import UndeployBundleData
    from motet.core.workers.command_invoker import run_on_platform
    from motet.core.workers.worker_utils import PLATFORM_TARGET

    cmd = undeploy_bundle(task_id=str(uuid.uuid4()), conversation_id=f"{MIGRATION_ID}-{bundle_id}",
                          tenant_id="platform", data=UndeployBundleData(bundle_id=bundle_id, publisher="platform"),
                          target_worker_id=PLATFORM_TARGET, timeout_seconds=600)
    return str(run_on_platform(cmd).get("deploy_status") or "success")


def retire(redis: Any, *, apply: bool, tenants: Optional[List[str]] = None,
           undeploy: Callable[[str], str] = _undeploy_everywhere) -> List[Report]:
    """Pin the tenants' copies, drop the platform's shared installs and undeploy the workflow bundles (``apply``)."""
    from motet.core.bundles import bundle_registry as registry
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID

    reports: List[Report] = []
    unshared = False
    for name in _DEFAULT_SERVERS:
        owners = sorted(registry.installed_tenants(redis, name))
        for owner in [o for o in owners if o != PLATFORM_TENANT_ID and (not tenants or o in tenants)]:
            install = registry.get_install(redis, owner, name)
            row: Report = {"store": "bundle_installs", "key": f"{owner}/{name}", "status": CURRENT}
            if install is not None and install.publisher == PLATFORM_TENANT_ID and install.follow != "pin":
                row.update(status="pinned" if apply else "would_pin", version=install.bundle_version)
                if apply:
                    registry.write_install(redis, owner, install.model_copy(update={"follow": "pin"}), event="pin")
            reports.append(row)
        held = registry.get_install(redis, PLATFORM_TENANT_ID, name)
        row = {"store": "bundle_installs", "key": f"platform/{name}", "status": CURRENT}
        if held is not None and held.shared:
            row["status"] = "unshared" if apply else "would_unshare"
            if apply:
                registry.remove_install(redis, PLATFORM_TENANT_ID, name, removed_by=_BY, keep_packages=True)
                unshared = True
        reports.append(row)
    if unshared:
        registry.bump_shared_generation(redis)
    for bundle_id in _WORKFLOW_BUNDLES:
        row = {"store": "bundle_installs", "key": f"*/{bundle_id}", "status": CURRENT}
        if registry.installed_tenants(redis, bundle_id) or registry.list_versions(redis, PLATFORM_TENANT_ID, bundle_id):
            row["status"] = "would_undeploy"
            if apply:
                try:
                    row.update(status="undeployed", deploy_status=undeploy(bundle_id))
                except Exception as exc:
                    logger.error("mcp_workflow_bundle_undeploy_failed", bundle_id=bundle_id, error=str(exc),
                                 exc_info=True)
                    raise RuntimeError(f"undeploying {bundle_id} failed: {exc}") from exc
        reports.append(row)
    return reports


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """The default installs pinned and unshared, the workflow bundles undeployed, when ``apply``."""
    extra: Dict[str, Any] = dict(ctx.extra or {})
    undeploy = extra.get("undeploy") or _undeploy_everywhere
    return retire(ctx.redis, apply=apply, tenants=ctx.tenants, undeploy=undeploy)


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Pin each tenant's playwright and google_workspace, drop the platform's shared installs of them, "
                "and undeploy the operator's workflow bundles",
    run=run,
    phase=PHASE_CONTRACT,
)
