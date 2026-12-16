"""
Motet - Tenant catalog record: tenants, projects and compute domains in Postgres

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    The system of record for the tenant catalog: ``catalog.tenants``,
    ``catalog.projects`` (one row per tenant environment, deleted with its
    tenant), ``catalog.tenant_domains`` (each tenant's compute domain,
    its fields as the Valkey projection holds them) and
    ``catalog.tenant_services`` (the organization's record of each Lockbox
    service it narrows or defines, as JSON; deleted with its tenant). Every write also moves
    the tenant's revision in ``catalog.revisions`` (family ``tenant``) in
    the same transaction, so the write-through projection of the domain and
    the tenant index can be applied in order and rebuilt.

    ``TenantRegistry`` and ``TenantDomainRegistry`` write here. Tenants and
    projects are read here directly (only processes with the catalog login
    read them); the compute domain is read from its Valkey projection.

Dependencies:
    - motet.core.records.catalog: the catalog database pool
    - motet.core.records.postgres: ``jsonb``

Usage:
    from motet.core.tenancy.tenant_catalog_record import get_tenant_catalog_record
    record = get_tenant_catalog_record()
    record.create_tenant({"id": "acme", "name": "Acme", "status": "active", ...})
    rev, domain_fields, status, file_sharing, workflow_sharing, agent_accounts, services = record.snapshot("acme")   # status None: no row
    record.put_service("acme", "github", '{"narrowing": {"read_only": true}, ...}', "ada")

Notes:
    - A tenant, project or domain row is a dict of string fields, as the
      Valkey hashes held them (``description`` "" when unset).
    - ``snapshot`` reads the revision, the domain, whether the tenant row
      exists, each project's settings and each service record in one
      statement, so a projection never pairs a revision with older data.
    - A write that changed nothing (a create that found the row, a delete
      that found none) does not move the revision.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from motet.core.records.catalog import CatalogTable, bump_revision, family_revisions
from motet.core.records.postgres import jsonb, string_fields
from motet.core.records.slot import RecordSlot
from motet.core.tenancy.agent_accounts import AGENT_ACCOUNTS_OFF
from motet.core.tenancy.project_sharing import DEFAULT_SHARING

FAMILY = "tenant"

TenantRow = Dict[str, str]
# (revision, domain fields, tenant status, each project's file sharing, each project's workflow sharing,
#  each project's agent accounts setting,
#  each service record as JSON text by service id)
Snapshot = Tuple[int, Optional[Dict[str, str]], Optional[str], Dict[str, str], Dict[str, str], Dict[str, str],
                 Dict[str, str]]


class TenantCatalogRecord:
    """What the tenant and domain registries need from the record."""

    # tenants
    def get_tenant(self, tenant_id: str) -> Optional[TenantRow]: raise NotImplementedError
    def create_tenant(self, row: TenantRow) -> bool: raise NotImplementedError
    def update_tenant(self, row: TenantRow) -> None: raise NotImplementedError
    def delete_tenant(self, tenant_id: str) -> None: raise NotImplementedError
    def list_tenants(self) -> List[TenantRow]: raise NotImplementedError

    # projects
    def get_project(self, tenant_id: str, project_id: str) -> Optional[TenantRow]: raise NotImplementedError
    def create_project(self, row: TenantRow) -> bool: raise NotImplementedError
    def update_project(self, row: TenantRow) -> None: raise NotImplementedError
    def delete_project(self, tenant_id: str, project_id: str) -> bool: raise NotImplementedError
    def list_projects(self, tenant_id: str) -> List[TenantRow]: raise NotImplementedError

    # compute domains
    def get_domain(self, tenant_id: str) -> Optional[Dict[str, str]]: raise NotImplementedError
    def put_domain(self, tenant_id: str, fields: Dict[str, str]) -> None: raise NotImplementedError
    def update_domain(self, tenant_id: str, changes: Dict[str, str]) -> bool: raise NotImplementedError
    def delete_domain(self, tenant_id: str) -> bool: raise NotImplementedError

    # the organization's Lockbox services (record: JSON text)
    def list_services(self, tenant_id: str) -> Dict[str, str]: raise NotImplementedError
    def put_service(self, tenant_id: str, service_id: str, record: str, updated_by: str) -> None:
        raise NotImplementedError
    def delete_service(self, tenant_id: str, service_id: str) -> bool: raise NotImplementedError

    # projection
    def snapshot(self, tenant_id: str) -> Snapshot: raise NotImplementedError
    def revisions(self) -> List[Tuple[str, int]]: raise NotImplementedError
    def indexed_ids(self) -> List[str]: raise NotImplementedError


_TENANT_COLUMNS = ("id", "name", "status", "description", "created_at", "updated_at", "admin_data_access")
_MOTET_COLUMNS = ("tenant_id", "id", "name", "status", "description", "created_at", "updated_at", "file_sharing",
                  "workflow_sharing", "agent_accounts")
# What a project's row holds when a column is not given: the catalog's own defaults.
_PROJECT_DEFAULTS = {"file_sharing": DEFAULT_SHARING.value, "workflow_sharing": DEFAULT_SHARING.value,
                     "agent_accounts": AGENT_ACCOUNTS_OFF}
_PROJECT_SELECT = ("SELECT tenant_id, project_id, name, status, description, created_at, updated_at, file_sharing, "
                   "workflow_sharing, agent_accounts FROM catalog.projects ")

_SNAPSHOT_SELECT = (
    "SELECT r.owner, r.rev, d.fields, (SELECT t.status FROM catalog.tenants t WHERE t.tenant_id = r.owner), "
    "(SELECT jsonb_object_agg(p.project_id, p.file_sharing) FROM catalog.projects p WHERE p.tenant_id = r.owner), "
    "(SELECT jsonb_object_agg(p.project_id, p.workflow_sharing) FROM catalog.projects p WHERE p.tenant_id = r.owner), "
    "(SELECT jsonb_object_agg(p.project_id, p.agent_accounts) FROM catalog.projects p WHERE p.tenant_id = r.owner), "
    "(SELECT jsonb_object_agg(s.service_id, s.record::text) FROM catalog.tenant_services s "
    "WHERE s.tenant_id = r.owner) "
    "FROM catalog.revisions r LEFT JOIN catalog.tenant_domains d ON d.tenant_id = r.owner "
    "WHERE r.family = %s"
)


def _tenant_row(values: Any) -> TenantRow:
    return {name: ("" if value is None else str(value)) for name, value in zip(_TENANT_COLUMNS, values)}


def _project_row(values: Any) -> TenantRow:
    return {name: ("" if value is None else str(value)) for name, value in zip(_MOTET_COLUMNS, values)}


class PostgresTenantCatalogRecord(CatalogTable, TenantCatalogRecord):
    """The tenant catalog through the catalog login."""

    def _write(self, op: str, tenant_id: str, fn: Any) -> Any:
        """``fn(cur)`` and the tenant's revision bump in one transaction; a write that changed nothing (False) does not bump."""

        def _txn(cur: Any) -> Any:
            with cur.connection.transaction():
                result = fn(cur)
                if result is not False:
                    bump_revision(cur, FAMILY, tenant_id)
                return result

        return self.pool.run(op, _txn)

    # --- tenants ---

    def get_tenant(self, tenant_id: str) -> Optional[TenantRow]:
        def _fn(cur: Any) -> Optional[TenantRow]:
            cur.execute("SELECT tenant_id, name, status, description, created_at, updated_at, admin_data_access "
                        "FROM catalog.tenants WHERE tenant_id = %s", (tenant_id,))
            found = cur.fetchone()
            return _tenant_row(found) if found else None

        return self.pool.run("tenant_get", _fn)

    def create_tenant(self, row: TenantRow) -> bool:
        def _fn(cur: Any) -> bool:
            cur.execute("INSERT INTO catalog.tenants "
                        "(tenant_id, name, status, description, created_at, updated_at, admin_data_access) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (tenant_id) DO NOTHING",
                        tuple(row[c] for c in _TENANT_COLUMNS))
            return bool(cur.rowcount == 1)

        return bool(self._write("tenant_create", row["id"], _fn))

    def update_tenant(self, row: TenantRow) -> None:
        def _fn(cur: Any) -> None:
            cur.execute("UPDATE catalog.tenants SET name = %s, status = %s, description = %s, updated_at = %s, "
                        "admin_data_access = %s WHERE tenant_id = %s",
                        (row["name"], row["status"], row["description"], row["updated_at"],
                         row["admin_data_access"], row["id"]))

        self._write("tenant_update", row["id"], _fn)

    def delete_tenant(self, tenant_id: str) -> None:
        self._write("tenant_delete", tenant_id,
                    lambda cur: cur.execute("DELETE FROM catalog.tenants WHERE tenant_id = %s", (tenant_id,)))

    def list_tenants(self) -> List[TenantRow]:
        def _fn(cur: Any) -> List[TenantRow]:
            cur.execute("SELECT tenant_id, name, status, description, created_at, updated_at, admin_data_access "
                        "FROM catalog.tenants ORDER BY tenant_id")
            return [_tenant_row(values) for values in cur.fetchall()]

        return self.pool.run("tenant_list", _fn)

    # --- projects ---

    def get_project(self, tenant_id: str, project_id: str) -> Optional[TenantRow]:
        def _fn(cur: Any) -> Optional[TenantRow]:
            cur.execute(_PROJECT_SELECT + "WHERE tenant_id = %s AND project_id = %s", (tenant_id, project_id))
            found = cur.fetchone()
            return _project_row(found) if found else None

        return self.pool.run("project_get", _fn)

    def create_project(self, row: TenantRow) -> bool:
        def _fn(cur: Any) -> bool:
            cur.execute("INSERT INTO catalog.projects (tenant_id, project_id, name, status, description, created_at, "
                        "updated_at, file_sharing, workflow_sharing, agent_accounts) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                        "ON CONFLICT (tenant_id, project_id) DO NOTHING",
                        tuple(row.get(c) or _PROJECT_DEFAULTS[c] if c in _PROJECT_DEFAULTS else row[c]
                              for c in _MOTET_COLUMNS))
            return bool(cur.rowcount == 1)

        return bool(self._write("project_create", row["tenant_id"], _fn))

    def update_project(self, row: TenantRow) -> None:
        def _fn(cur: Any) -> None:
            cur.execute("UPDATE catalog.projects SET name = %s, status = %s, description = %s, updated_at = %s, "
                        "file_sharing = %s, workflow_sharing = %s, agent_accounts = %s "
                        "WHERE tenant_id = %s AND project_id = %s",
                        (row["name"], row["status"], row["description"], row["updated_at"],
                         row.get("file_sharing") or _PROJECT_DEFAULTS["file_sharing"],
                         row.get("workflow_sharing") or _PROJECT_DEFAULTS["workflow_sharing"],
                         row.get("agent_accounts") or _PROJECT_DEFAULTS["agent_accounts"],
                         row["tenant_id"], row["id"]))

        self._write("project_update", row["tenant_id"], _fn)

    def delete_project(self, tenant_id: str, project_id: str) -> bool:
        def _fn(cur: Any) -> bool:
            cur.execute("DELETE FROM catalog.projects WHERE tenant_id = %s AND project_id = %s", (tenant_id, project_id))
            return bool(cur.rowcount > 0)

        return bool(self._write("project_delete", tenant_id, _fn))

    def list_projects(self, tenant_id: str) -> List[TenantRow]:
        def _fn(cur: Any) -> List[TenantRow]:
            cur.execute(_PROJECT_SELECT + "WHERE tenant_id = %s ORDER BY project_id", (tenant_id,))
            return [_project_row(values) for values in cur.fetchall()]

        return self.pool.run("project_list", _fn)

    # --- compute domains ---

    def get_domain(self, tenant_id: str) -> Optional[Dict[str, str]]:
        def _fn(cur: Any) -> Optional[Dict[str, str]]:
            cur.execute("SELECT fields FROM catalog.tenant_domains WHERE tenant_id = %s", (tenant_id,))
            found = cur.fetchone()
            return string_fields(found[0]) if found else None

        return self.pool.run("domain_get", _fn)

    def put_domain(self, tenant_id: str, fields: Dict[str, str]) -> None:
        self._write("domain_put", tenant_id, lambda cur: cur.execute(
            "INSERT INTO catalog.tenant_domains (tenant_id, fields) VALUES (%s, %s) "
            "ON CONFLICT (tenant_id) DO UPDATE SET fields = EXCLUDED.fields, updated_at = now()",
            (tenant_id, jsonb(fields))))

    def update_domain(self, tenant_id: str, changes: Dict[str, str]) -> bool:
        def _fn(cur: Any) -> bool:
            cur.execute("UPDATE catalog.tenant_domains SET fields = fields || %s, updated_at = now() "
                        "WHERE tenant_id = %s", (jsonb(changes), tenant_id))
            return bool(cur.rowcount == 1)

        return bool(self._write("domain_update", tenant_id, _fn))

    def delete_domain(self, tenant_id: str) -> bool:
        def _fn(cur: Any) -> bool:
            cur.execute("DELETE FROM catalog.tenant_domains WHERE tenant_id = %s", (tenant_id,))
            return bool(cur.rowcount > 0)

        return bool(self._write("domain_delete", tenant_id, _fn))

    # --- the organization's Lockbox services ---

    def list_services(self, tenant_id: str) -> Dict[str, str]:
        def _fn(cur: Any) -> Dict[str, str]:
            cur.execute("SELECT service_id, record::text FROM catalog.tenant_services WHERE tenant_id = %s "
                        "ORDER BY service_id", (tenant_id,))
            return {str(service_id): str(record) for service_id, record in cur.fetchall()}

        return self.pool.run("tenant_services_list", _fn)

    def put_service(self, tenant_id: str, service_id: str, record: str, updated_by: str) -> None:
        self._write("tenant_service_put", tenant_id, lambda cur: cur.execute(
            "INSERT INTO catalog.tenant_services (tenant_id, service_id, record, updated_by, updated_at) "
            "VALUES (%s, %s, %s::jsonb, %s, now()) ON CONFLICT (tenant_id, service_id) DO UPDATE SET "
            "record = EXCLUDED.record, updated_by = EXCLUDED.updated_by, updated_at = now()",
            (tenant_id, service_id, record, updated_by)))

    def delete_service(self, tenant_id: str, service_id: str) -> bool:
        def _fn(cur: Any) -> bool:
            cur.execute("DELETE FROM catalog.tenant_services WHERE tenant_id = %s AND service_id = %s",
                        (tenant_id, service_id))
            return bool(cur.rowcount > 0)

        return bool(self._write("tenant_service_delete", tenant_id, _fn))

    # --- projection ---

    def snapshot(self, tenant_id: str) -> Snapshot:
        def _fn(cur: Any) -> Snapshot:
            cur.execute(_SNAPSHOT_SELECT + " AND r.owner = %s", (FAMILY, tenant_id))
            found = cur.fetchone()
            if found is None:
                return 0, None, None, {}, {}, {}, {}
            return (int(found[1]), string_fields(found[2]), (str(found[3]) if found[3] is not None else None),
                    string_fields(found[4]) or {}, string_fields(found[5]) or {}, string_fields(found[6]) or {},
                    string_fields(found[7]) or {})

        return self.pool.run("tenant_snapshot", _fn)

    def revisions(self) -> List[Tuple[str, int]]:
        return family_revisions(self.pool, FAMILY)

    def indexed_ids(self) -> List[str]:
        def _fn(cur: Any) -> List[str]:
            cur.execute("SELECT tenant_id FROM catalog.tenants UNION SELECT tenant_id FROM catalog.tenant_domains")
            return sorted(str(t) for (t,) in cur.fetchall())

        return self.pool.run("tenant_indexed_ids", _fn)


record_slot: RecordSlot[TenantCatalogRecord] = RecordSlot(PostgresTenantCatalogRecord)
get_tenant_catalog_record = record_slot.get


__all__ = [
    "FAMILY",
    "PostgresTenantCatalogRecord",
    "TenantCatalogRecord",
    "get_tenant_catalog_record",
    "record_slot",
]
