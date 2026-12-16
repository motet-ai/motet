"""
Motet - Stored-data migration 0037: every stored package version carries its resources

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    A package version's catalog carries ``resources``: ``min_size``, the
    smallest size class the bundle works in, and, for a ``tools`` bundle,
    ``max_seats`` (``motet_sdk.seat_resources``). Publish writes it from
    the manifest, or from the ``x-seat.size_class`` an ``mcp`` bundle's
    ``server.yaml`` or another bundle's ``config/exec.yaml`` names. This
    migration gives every version stored before that the same, read from
    its stored catalog (the ``server``'s ``x-seat`` for ``mcp``, the
    ``exec`` block's ``size_class`` for the rest), so the platform reads a
    version's minimum from ``resources`` alone.

Dependencies:
    - motet.core.bundles.bundle_registry: owners' package versions and ``update_package_catalog``
    - motet.core.bundles.bundle_record: the owners that hold a registry
    - motet_sdk.seat_resources: the classes each type may run in

Usage:
    python -m motet.core.data_migrations plan --only 0037_bundle_resources
    python -m motet.core.data_migrations apply

Notes:
    - Expand phase: the key is additive and the previous build ignores it.
    - Report rows: one per version that gains ``resources`` (``added``,
      with its ``min_size``); a version that has it is ``current`` and not
      reported. An ``app`` version gains ``{}``.
    - A tenant that slept through it runs it when its Valkey wakes.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping

import structlog

from motet.core.data_migrations.base import DataMigration, MigrationContext, Report

logger = structlog.get_logger(__name__)

MIGRATION_ID = "0037_bundle_resources"


def stored_resources(catalog: Mapping[str, Any]) -> Dict[str, Any]:
    """The ``resources`` a version stored before publish wrote them carries, from its stored catalog."""
    from motet_sdk.seat_resources import DEFAULT_MAX_SEATS, MAX_SEATS_KEY, MIN_SIZE_KEY, TYPE_SIZE_CLASSES

    kind = str(catalog.get("type") or "")
    if kind not in TYPE_SIZE_CLASSES:
        return {}
    def _mapping(value: Any) -> Mapping[str, Any]:
        return value if isinstance(value, Mapping) else {}

    if kind == "mcp":
        size = _mapping(_mapping(catalog.get("server")).get("x-seat")).get("size_class")
    else:
        size = _mapping(catalog.get("exec")).get("size_class")
    out: Dict[str, Any] = {MIN_SIZE_KEY: size if isinstance(size, str) and size in TYPE_SIZE_CLASSES[kind] else ""}
    if kind == "tools":
        out[MAX_SEATS_KEY] = DEFAULT_MAX_SEATS
    return out


def add_resources(redis: Any, owners: List[str], *, apply: bool) -> List[Report]:
    """Every version of ``owners`` without ``resources`` gains them (``apply``); one report row per such version."""
    from motet.core.bundles import bundle_registry as registry

    reports: List[Report] = []
    for owner in owners:
        for name in registry.list_packages(redis, owner):
            for version in registry.list_versions(redis, owner, name):
                package = registry.get_package(redis, owner, name, version)
                if package is None or "resources" in (package.catalog or {}):
                    continue
                resources = stored_resources(package.catalog or {})
                reports.append({"store": "bundle_packages", "key": f"{owner}/{name}@{version}",
                                "status": "added" if apply else "would_add",
                                "min_size": resources.get("min_size", "")})
                if apply:
                    registry.update_package_catalog(redis, owner, name, version,
                                                    {**package.catalog, "resources": resources},
                                                    publisher=package.publisher)
    return reports


def _owners(ctx: MigrationContext) -> List[str]:
    """The owners that hold a bundle registry, limited to ``ctx.tenants`` when it is set."""
    from motet.core.bundles.bundle_record import get_bundle_record

    owners = sorted({owner for owner, _revision in get_bundle_record().revisions()})
    return [o for o in owners if ctx.tenants is None or o in ctx.tenants]


def run(ctx: MigrationContext, apply: bool) -> List[Report]:
    """Stored package versions without ``resources`` gain them, when ``apply``."""
    reports = add_resources(ctx.redis, _owners(ctx), apply=apply)
    if reports:
        logger.info("data_migration_bundle_resources", apply=apply, versions=len(reports))
    return reports


MIGRATION = DataMigration(
    id=MIGRATION_ID,
    description="Give every stored package version its resources (min_size, a tools bundle's max_seats)",
    run=run,
)
