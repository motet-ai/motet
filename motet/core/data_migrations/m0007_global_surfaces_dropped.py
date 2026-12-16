"""
Motet - Stored-data migration 0007: the global surface keys are dropped

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-14

Description:
    Surfaces are each tenant's: ``catalog.surfaces`` and
    ``catalog.surface_overrides``, projected to ``{tenant}:surfaces:*``,
    with the built-ins in code. The keys one global catalog was kept in
    (``motet:surface:meta:*``, ``motet:surface:index``,
    ``motet:surface:agent_allow:*``) are read by nothing; this migration
    deletes them. A bundle's surfaces come back in its installing tenants'
    catalogs on its next publish or propagate. A surface an admin created
    in the global catalog, and an agent's global override, have no tenant
    to move to: each is named in the report so it can be made again in the
    tenant that wants it.

Dependencies:
    - motet.core.data_migrations.base: DataMigration, MigrationContext

Usage:
    python -m motet.core.data_migrations plan --only 0007_global_surfaces_dropped
    python -m motet.core.data_migrations apply

Notes:
    - A second run finds no keys and reports nothing.
    - Report rows name the key and what it held (a surface id and who
      created it, or an agent id), never a description.
"""

from __future__ import annotations

from typing import Any, Dict, List

from motet.core.data_migrations.base import DataMigration, MigrationContext, Report

MIGRATION_ID = "0007_global_surfaces_dropped"
PATTERN = "motet:surface:*"
META_PREFIX = "motet:surface:meta:"
ALLOW_PREFIX = "motet:surface:agent_allow:"
BUILTIN_IDS = frozenset({"demo_chat", "openai_compat", "ops_dashboard", "cli"})


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _describe(redis: Any, key: str) -> Dict[str, Any]:
    """What the key held, for the report."""
    if key.startswith(META_PREFIX):
        surface_id = key[len(META_PREFIX):]
        if surface_id in BUILTIN_IDS:
            return {"kind": "builtin_surface", "surface_id": surface_id}
        raw = redis.hgetall(key) or {}
        meta = {_text(k): _text(v) for k, v in raw.items()}
        return {"kind": "surface", "surface_id": surface_id, "created_by": meta.get("created_by", "")}
    if key.startswith(ALLOW_PREFIX):
        return {"kind": "agent_override", "agent_id": key[len(ALLOW_PREFIX):]}
    return {"kind": "index"}


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """One report row per global surface key; each is deleted when ``apply``."""
    redis = ctx.redis
    reports: List[Report] = []
    for raw_key in sorted(redis.scan_iter(match=PATTERN, count=500), key=_text):
        key = _text(raw_key)
        row: Report = {"store": "valkey", "key": key, **_describe(redis, key)}
        if apply:
            redis.delete(key)
        row["status"] = "deleted" if apply else "would_delete"
        reports.append(row)
    return reports


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Delete the global surface catalog keys (surfaces are each tenant's)",
    run=run,
)
