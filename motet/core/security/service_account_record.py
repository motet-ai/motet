"""
Motet - Service account record: service accounts in Postgres

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-10

Description:
    The system of record for service accounts: ``catalog.service_accounts``,
    one row per token reference (``sah_*``; the token itself is never
    stored), holding the account's fields exactly as its Valkey hash holds
    them plus the tenant, project, expiry and, once revoked, ``revoked_at``.
    ``ServiceAccountManager`` writes here and keeps a read-through copy in
    Valkey for verification.

Dependencies:
    - motet.core.records.catalog: the catalog database pool
    - motet.core.records.postgres: ``jsonb``, ``RecordError``

Usage:
    from motet.core.security.service_account_record import ServiceAccountRow, get_service_account_record
    record = get_service_account_record()
    record.insert(ServiceAccountRow(ref=..., tenant_id="acme", project_id="prod", name="ci",
                                    fields={...}, created_at=now, expires_at=later))
    row = record.get(ref)

Notes:
    - ``get`` returns a row whatever its state (revoked, expired); the
      manager decides what a revoked or expired row means.
    - ``list_active`` returns rows neither revoked nor expired.
    - Only processes with ``MOTET_CATALOG_DATABASE_URL`` use it (the API).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from motet.core.records.catalog import CatalogTable
from motet.core.records.postgres import jsonb, string_fields
from motet.core.records.slot import RecordSlot

TABLE = "catalog.service_accounts"


@dataclass(frozen=True)
class ServiceAccountRow:
    """One service account: its Valkey hash fields plus what queries need."""

    ref: str
    tenant_id: str
    project_id: Optional[str]
    name: str
    fields: Dict[str, str]
    created_at: datetime
    expires_at: datetime
    revoked_at: Optional[datetime] = None

    def live(self, now: Optional[datetime] = None) -> bool:
        current = now or datetime.now(timezone.utc)
        return self.revoked_at is None and _aware(self.expires_at) > current


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


class ServiceAccountRecord:
    """What ``ServiceAccountManager`` needs from the record."""

    def get(self, ref: str) -> Optional[ServiceAccountRow]:
        raise NotImplementedError

    def insert(self, row: ServiceAccountRow) -> None:
        raise NotImplementedError

    def revoke(self, ref: str, at: datetime) -> bool:
        raise NotImplementedError

    def list_active(self, tenant_id: Optional[str] = None, project_id: Optional[str] = None) -> List[ServiceAccountRow]:
        raise NotImplementedError


_COLUMNS = "ref, tenant_id, project_id, name, fields, created_at, expires_at, revoked_at"


def _row(values: Any) -> ServiceAccountRow:
    ref, tenant_id, project_id, name, fields, created_at, expires_at, revoked_at = values
    return ServiceAccountRow(ref=ref, tenant_id=tenant_id, project_id=project_id, name=name,
                             fields=string_fields(fields) or {},
                             created_at=created_at, expires_at=expires_at, revoked_at=revoked_at)


class PostgresServiceAccountRecord(CatalogTable, ServiceAccountRecord):
    """``catalog.service_accounts`` through the catalog login."""

    def get(self, ref: str) -> Optional[ServiceAccountRow]:
        def _fn(cur: Any) -> Optional[ServiceAccountRow]:
            cur.execute(f"SELECT {_COLUMNS} FROM {TABLE} WHERE ref = %s", (ref,))
            found = cur.fetchone()
            return _row(found) if found else None

        return self.pool.run("service_account_get", _fn)

    def insert(self, row: ServiceAccountRow) -> None:
        def _fn(cur: Any) -> None:
            cur.execute(
                f"INSERT INTO {TABLE} ({_COLUMNS}) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (row.ref, row.tenant_id, row.project_id, row.name, jsonb(row.fields), _aware(row.created_at),
                 _aware(row.expires_at), row.revoked_at),
            )

        self.pool.run("service_account_insert", _fn)

    def revoke(self, ref: str, at: datetime) -> bool:
        def _fn(cur: Any) -> bool:
            cur.execute(f"UPDATE {TABLE} SET revoked_at = %s, updated_at = now() WHERE ref = %s AND revoked_at IS NULL",
                        (_aware(at), ref))
            return cur.rowcount == 1

        return bool(self.pool.run("service_account_revoke", _fn))

    def list_active(self, tenant_id: Optional[str] = None, project_id: Optional[str] = None) -> List[ServiceAccountRow]:
        def _fn(cur: Any) -> List[ServiceAccountRow]:
            clauses = ["revoked_at IS NULL", "expires_at > now()"]
            params: List[Any] = []
            if tenant_id is not None:
                clauses.append("tenant_id = %s")
                params.append(tenant_id)
            if project_id is not None:
                clauses.append("project_id = %s")
                params.append(project_id)
            cur.execute(f"SELECT {_COLUMNS} FROM {TABLE} WHERE {' AND '.join(clauses)} ORDER BY created_at", params)
            return [_row(values) for values in cur.fetchall()]

        return self.pool.run("service_account_list", _fn)


record_slot: RecordSlot[ServiceAccountRecord] = RecordSlot(PostgresServiceAccountRecord)
get_service_account_record = record_slot.get
set_service_account_record = record_slot.set


__all__ = [
    "PostgresServiceAccountRecord",
    "ServiceAccountRecord",
    "ServiceAccountRow",
    "TABLE",
    "get_service_account_record",
    "record_slot",
    "set_service_account_record",
]
