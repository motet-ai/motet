"""
Motet - Stored-data migration 0009: the paused-run index lives under its tenant

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    A tenant's paused workflow runs are enumerated from one sorted set per
    project. The set is ``{tenant}:workflow_checkpoint:paused:{project}``,
    under the tenant prefix like the checkpoints it names, so a checkpoint's
    change-log entry can carry its membership and a rebuild after a Valkey
    loss restores the set with the run. This migration moves each set stored
    at ``workflow_checkpoint:paused:{tenant}:{project}`` to that key: the
    members and scores are added where the new set lacks them, then the old
    key is deleted. A set of a run without a tenant (``global``) stays.

Dependencies:
    - motet.core.distributed.tenant_keys: ``tenant_key``, ``is_usable_tenant_id``

Usage:
    python -m motet.core.data_migrations plan --only 0009_paused_runs_under_tenant
    python -m motet.core.data_migrations apply

Notes:
    - Report rows name the key, the tenant, the project and how many runs
      moved; never a run's content. A second run finds no old key and
      reports nothing.
    - A paused run older than the checkpoint TTL (a day) is gone either way;
      the move keeps the scores (the runs' last write) so the listing's
      order holds.
    - The old sets are platform keys, read and deleted on the platform's
      own client (``platform_client``): routed by plane, the pattern's
      first segment ``workflow_checkpoint`` would read as a tenant id. The
      moved set is written through the routing client, to its tenant's
      Valkey.
"""

from __future__ import annotations

from typing import Any, List

from motet.core.data_migrations.base import DataMigration, MigrationContext, Report

MIGRATION_ID = "0009_paused_runs_under_tenant"
OLD_PREFIX = "workflow_checkpoint:paused:"


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def platform_client(redis: Any) -> Any:
    """The platform's own client behind a routing client (``RoutingClient.router.platform``), else ``redis``."""
    router = getattr(redis, "router", None)
    return getattr(router, "platform", None) or redis


def old_paused_keys(redis: Any) -> List[str]:
    """The paused-run sets still stored at ``workflow_checkpoint:paused:{tenant}:{project}`` (platform keys)."""
    return sorted(_text(key) for key in platform_client(redis).scan_iter(match=f"{OLD_PREFIX}*", count=500))


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """One row per old set (only ``ctx.tenants`` when given); each is moved under its tenant when ``apply``."""
    from motet.core.distributed.tenant_keys import is_usable_tenant_id, tenant_key

    reports: List[Report] = []
    platform = platform_client(ctx.redis)
    for key in old_paused_keys(ctx.redis):
        tenant_id, _, project_id = key[len(OLD_PREFIX):].partition(":")
        project_id = project_id or "default"
        if tenant_id == "global" or not is_usable_tenant_id(tenant_id):
            continue  # a run without a tenant keeps its Valkey-only set
        if ctx.tenants is not None and tenant_id not in ctx.tenants:
            continue
        members = platform.zrange(key, 0, -1, withscores=True) or []
        new_key = tenant_key(tenant_id, f"workflow_checkpoint:paused:{project_id}")
        row: Report = {"store": "valkey", "key": key, "tenant_id": tenant_id, "project_id": project_id,
                       "runs": len(members), "new_key": new_key}
        if apply:
            if members:
                ctx.redis.zadd(new_key, {_text(member): float(score) for member, score in members}, nx=True)
            platform.delete(key)
            row["status"] = "moved"
        else:
            row["status"] = "would_move"
        reports.append(row)
    return reports


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Move each tenant's paused-run index under its tenant prefix",
    run=run,
)
