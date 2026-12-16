"""
Motet - A tenant's surfaces: the record and its projection

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-14

Description:
    The system of record for a tenant's surface catalog and its agents'
    surface allow-list overrides: ``catalog.surfaces`` (a surface the
    tenant's admin created, ``source`` ``tenant``, or one an installed
    bundle declares, ``source`` ``bundle:<id>``) and
    ``catalog.surface_overrides`` (an agent's allow-list; NULL allows every
    surface). Every write moves the tenant's ``surfaces`` revision in the
    same transaction.

    The projection is three keys under the tenant, read-only for seats:
    ``{tenant}:surfaces:catalog`` (surface id → its row as JSON),
    ``{tenant}:surfaces:allow`` (agent id → its allow-list as JSON, ``*``
    for every surface) and ``{tenant}:surfaces:rev``.
    ``reconcile_surfaces_projection`` (``imf.catalog.project``) rebuilds
    what Valkey lost.

Dependencies:
    - motet.core.records: the catalog pool, revisions, ``project``, ``reconcile_projection``
    - motet.core.distributed.tenant_keys: the tenant's keys

Usage:
    from motet.core.surfaces.record import SurfaceRow, get_surface_record, project_surfaces

    record = get_surface_record()
    record.create_surface(SurfaceRow(tenant_id="acme", surface_id="partner_portal",
                                     display_name="Partner Portal", source="tenant"), actor="admin@acme")
    project_surfaces(redis, record, "acme")

Notes:
    - The built-in surfaces are code (``motet.core.surfaces.registry``), never rows.
    - ``replace_bundle_surfaces`` sets one bundle's rows in a tenant to
      exactly what its installed version declares, in one transaction, and
      moves the revision only when something changed.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Tuple

import structlog

from motet.core.distributed.tenant_keys import product_key, tenant_key
from motet.core.records.slot import RecordSlot

logger = structlog.get_logger(__name__)

FAMILY = "surfaces"
SENTINEL_KEY = product_key("catalog:projected:surfaces")
SOURCE_TENANT = "tenant"
BUNDLE_SOURCE_PREFIX = "bundle:"
ALLOW_ALL = "*"


def bundle_source(bundle_id: str) -> str:
    """The ``source`` of a surface bundle ``bundle_id`` declares."""
    return f"{BUNDLE_SOURCE_PREFIX}{bundle_id}"


@dataclass(frozen=True)
class SurfaceRow:
    """One surface in a tenant's catalog."""

    tenant_id: str
    surface_id: str
    display_name: str
    source: str
    description: str = ""
    created_by: str = ""
    created_at: str = ""
    updated_at: str = ""

    @property
    def bundle_id(self) -> Optional[str]:
        return self.source[len(BUNDLE_SOURCE_PREFIX):] if self.source.startswith(BUNDLE_SOURCE_PREFIX) else None

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> "SurfaceRow":
        return cls(**json.loads(text))


# An agent's override: None allows every surface; a list allows those.
Override = Optional[List[str]]


class SurfaceCatalogRecord:
    """What the surfaces API, bundle installs and the projection need from the record."""

    def surfaces(self, tenant_id: str) -> List[SurfaceRow]: raise NotImplementedError
    def create_surface(self, row: SurfaceRow, *, actor: str) -> bool: raise NotImplementedError
    def update_surface(self, row: SurfaceRow) -> bool: raise NotImplementedError
    def delete_surface(self, tenant_id: str, surface_id: str) -> bool: raise NotImplementedError
    def replace_bundle_surfaces(self, tenant_id: str, bundle_id: str, rows: List[SurfaceRow], *,
                                actor: str) -> Dict[str, int]: raise NotImplementedError
    def overrides(self, tenant_id: str) -> Dict[str, Override]: raise NotImplementedError
    def set_override(self, tenant_id: str, agent_id: str, surface_ids: Override, *, actor: str) -> None:
        raise NotImplementedError
    def clear_override(self, tenant_id: str, agent_id: str) -> bool: raise NotImplementedError
    def revision(self, tenant_id: str) -> int: raise NotImplementedError
    def revisions(self) -> List[Tuple[str, int]]: raise NotImplementedError


_ROW_COLUMNS = "tenant_id, surface_id, display_name, description, source, created_by, created_at, updated_at"


def _row(values: Tuple[Any, ...]) -> SurfaceRow:
    tenant_id, surface_id, display_name, description, source, created_by, created_at, updated_at = values
    return SurfaceRow(tenant_id=str(tenant_id), surface_id=str(surface_id), display_name=str(display_name),
                      description=str(description or ""), source=str(source), created_by=str(created_by or ""),
                      created_at=created_at.isoformat() if created_at else "",
                      updated_at=updated_at.isoformat() if updated_at else "")


class PostgresSurfaceCatalogRecord(SurfaceCatalogRecord):
    """``catalog.surfaces`` and ``catalog.surface_overrides`` through the catalog login."""

    def __init__(self, pool: Any = None) -> None:
        self._pool = pool

    @property
    def pool(self) -> Any:
        from motet.core.records.catalog import catalog_pool

        return self._pool or catalog_pool()

    def surfaces(self, tenant_id: str) -> List[SurfaceRow]:
        def _fn(cur: Any) -> List[SurfaceRow]:
            cur.execute(f"SELECT {_ROW_COLUMNS} FROM catalog.surfaces WHERE tenant_id = %s ORDER BY surface_id",
                        (tenant_id,))
            return [_row(values) for values in cur.fetchall()]

        return self.pool.run("surfaces_list", _fn)

    def create_surface(self, row: SurfaceRow, *, actor: str) -> bool:
        from motet.core.records.catalog import bump_revision

        def _fn(cur: Any) -> bool:
            with cur.connection.transaction():
                cur.execute(
                    "INSERT INTO catalog.surfaces (tenant_id, surface_id, display_name, description, source, "
                    "created_by) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (tenant_id, surface_id) DO NOTHING",
                    (row.tenant_id, row.surface_id, row.display_name, row.description, row.source, actor or ""))
                if cur.rowcount == 0:
                    return False
                bump_revision(cur, FAMILY, row.tenant_id)
                return True

        return bool(self.pool.run("surfaces_create", _fn))

    def update_surface(self, row: SurfaceRow) -> bool:
        from motet.core.records.catalog import bump_revision

        def _fn(cur: Any) -> bool:
            with cur.connection.transaction():
                cur.execute(
                    "UPDATE catalog.surfaces SET display_name = %s, description = %s, updated_at = now() "
                    "WHERE tenant_id = %s AND surface_id = %s AND source = %s",
                    (row.display_name, row.description, row.tenant_id, row.surface_id, row.source))
                if cur.rowcount == 0:
                    return False
                bump_revision(cur, FAMILY, row.tenant_id)
                return True

        return bool(self.pool.run("surfaces_update", _fn))

    def delete_surface(self, tenant_id: str, surface_id: str) -> bool:
        from motet.core.records.catalog import bump_revision

        def _fn(cur: Any) -> bool:
            with cur.connection.transaction():
                cur.execute("DELETE FROM catalog.surfaces WHERE tenant_id = %s AND surface_id = %s",
                            (tenant_id, surface_id))
                if cur.rowcount == 0:
                    return False
                bump_revision(cur, FAMILY, tenant_id)
                return True

        return bool(self.pool.run("surfaces_delete", _fn))

    def replace_bundle_surfaces(self, tenant_id: str, bundle_id: str, rows: List[SurfaceRow], *,
                                actor: str) -> Dict[str, int]:
        from motet.core.records.catalog import bump_revision

        source = bundle_source(bundle_id)

        def _fn(cur: Any) -> Dict[str, int]:
            with cur.connection.transaction():
                cur.execute("SELECT surface_id, display_name, description FROM catalog.surfaces "
                            "WHERE tenant_id = %s AND source = %s", (tenant_id, source))
                held = {str(sid): (str(name), str(desc or "")) for sid, name, desc in cur.fetchall()}
                wanted = {row.surface_id: row for row in rows}
                counts = {"created": 0, "updated": 0, "removed": 0, "unchanged": 0}
                for sid in sorted(set(held) - set(wanted)):
                    cur.execute("DELETE FROM catalog.surfaces WHERE tenant_id = %s AND surface_id = %s",
                                (tenant_id, sid))
                    counts["removed"] += 1
                for sid, row in sorted(wanted.items()):
                    if sid not in held:
                        cur.execute(
                            "INSERT INTO catalog.surfaces (tenant_id, surface_id, display_name, description, "
                            "source, created_by) VALUES (%s, %s, %s, %s, %s, %s)",
                            (tenant_id, sid, row.display_name, row.description, source, actor or ""))
                        counts["created"] += 1
                    elif held[sid] != (row.display_name, row.description):
                        cur.execute("UPDATE catalog.surfaces SET display_name = %s, description = %s, "
                                    "updated_at = now() WHERE tenant_id = %s AND surface_id = %s",
                                    (row.display_name, row.description, tenant_id, sid))
                        counts["updated"] += 1
                    else:
                        counts["unchanged"] += 1
                if counts["created"] or counts["updated"] or counts["removed"]:
                    bump_revision(cur, FAMILY, tenant_id)
                return counts

        return self.pool.run("surfaces_replace_bundle", _fn)

    def overrides(self, tenant_id: str) -> Dict[str, Override]:
        def _fn(cur: Any) -> Dict[str, Override]:
            cur.execute("SELECT agent_id, surface_ids FROM catalog.surface_overrides WHERE tenant_id = %s",
                        (tenant_id,))
            out: Dict[str, Override] = {}
            for agent_id, surface_ids in cur.fetchall():
                ids = json.loads(surface_ids) if isinstance(surface_ids, str) else surface_ids
                out[str(agent_id)] = [str(s) for s in ids] if ids is not None else None
            return out

        return self.pool.run("surface_overrides_list", _fn)

    def set_override(self, tenant_id: str, agent_id: str, surface_ids: Override, *, actor: str) -> None:
        from motet.core.records.catalog import bump_revision
        from motet.core.records.postgres import jsonb

        def _fn(cur: Any) -> None:
            with cur.connection.transaction():
                cur.execute(
                    "INSERT INTO catalog.surface_overrides (tenant_id, agent_id, surface_ids, updated_by) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT (tenant_id, agent_id) DO UPDATE SET "
                    "surface_ids = EXCLUDED.surface_ids, updated_by = EXCLUDED.updated_by, updated_at = now()",
                    (tenant_id, agent_id, jsonb(surface_ids) if surface_ids is not None else None, actor or ""))
                bump_revision(cur, FAMILY, tenant_id)

        self.pool.run("surface_override_set", _fn)

    def clear_override(self, tenant_id: str, agent_id: str) -> bool:
        from motet.core.records.catalog import bump_revision

        def _fn(cur: Any) -> bool:
            with cur.connection.transaction():
                cur.execute("DELETE FROM catalog.surface_overrides WHERE tenant_id = %s AND agent_id = %s",
                            (tenant_id, agent_id))
                if cur.rowcount == 0:
                    return False
                bump_revision(cur, FAMILY, tenant_id)
                return True

        return bool(self.pool.run("surface_override_clear", _fn))

    def revision(self, tenant_id: str) -> int:
        def _fn(cur: Any) -> int:
            cur.execute("SELECT rev FROM catalog.revisions WHERE family = %s AND owner = %s", (FAMILY, tenant_id))
            found = cur.fetchone()
            return int(found[0]) if found else 0

        return self.pool.run("surfaces_revision", _fn)

    def revisions(self) -> List[Tuple[str, int]]:
        from motet.core.records.catalog import family_revisions

        return family_revisions(self.pool, FAMILY)


record_slot: RecordSlot[SurfaceCatalogRecord] = RecordSlot(PostgresSurfaceCatalogRecord)
get_surface_record = record_slot.get


# ---------------------------------------------------------------------------
# Projection
# ---------------------------------------------------------------------------


def catalog_key(tenant_id: str) -> str:
    """``{tenant}:surfaces:catalog``: surface id → its row as JSON."""
    return tenant_key(tenant_id, "surfaces:catalog")


def allow_key(tenant_id: str) -> str:
    """``{tenant}:surfaces:allow``: agent id → its allow-list as JSON, ``*`` for every surface."""
    return tenant_key(tenant_id, "surfaces:allow")


def revision_key(tenant_id: str) -> str:
    return tenant_key(tenant_id, "surfaces:rev")


def encode_override(surface_ids: Override) -> str:
    return ALLOW_ALL if surface_ids is None else json.dumps(list(surface_ids))


def decode_override(text: str) -> Override:
    return None if text == ALLOW_ALL else [str(s) for s in json.loads(text)]


def project_surfaces(redis: Any, record: SurfaceCatalogRecord, tenant_id: str) -> bool:
    """Project a tenant's surfaces and overrides at its revision; True when Valkey took it. Never raises."""
    from motet.core.records.cache import ProjectionOp, project

    try:
        revision = record.revision(tenant_id)
        if revision <= 0:
            return False
        rows = {row.surface_id: row.to_json() for row in record.surfaces(tenant_id)}
        allow = {agent: encode_override(ids) for agent, ids in record.overrides(tenant_id).items()}
        return project(redis, revision_key(tenant_id), revision,
                       [ProjectionOp.hash(catalog_key(tenant_id), rows),
                        ProjectionOp.hash(allow_key(tenant_id), allow)])
    except Exception as exc:
        logger.error("surfaces_projection_failed", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return False


def reconcile_surfaces_projection(redis: Any, record: SurfaceCatalogRecord, *, force: bool = False) -> Dict[str, Any]:
    """Project every tenant's surfaces that Valkey lost or holds behind the record."""
    from motet.core.records.cache import reconcile_projection

    return reconcile_projection(
        redis, label=FAMILY, sentinel_key=SENTINEL_KEY, revisions=record.revisions, revision_key=revision_key,
        rebuild=lambda tenant_id: project_surfaces(redis, record, tenant_id), force=force,
    )


__all__ = [
    "ALLOW_ALL", "FAMILY", "Override", "PostgresSurfaceCatalogRecord", "SOURCE_TENANT", "SurfaceCatalogRecord", "SurfaceRow",
    "allow_key", "bundle_source", "catalog_key", "decode_override", "encode_override", "get_surface_record",
    "project_surfaces", "reconcile_surfaces_projection", "record_slot", "revision_key",
]
