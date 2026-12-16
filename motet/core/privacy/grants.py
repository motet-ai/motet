"""
Motet - Access grants: every standing a reader has to another person's content

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    A grant (``catalog.access_grants``) is why someone other than the owner
    may read a person's content, beyond a project share: a case's access or
    diagnostics part, an approver or reviewer role, or a support share the
    person made. It has a holder, who granted it and why, a scope (the
    organization, a project, an agent, named people; for a share, its
    items), when it starts and ends (a role has no end), and when it was
    ended early. ``Grant.covers`` says whether one applies to an item now;
    ``GrantRecord`` reads a holder's grants for the check
    (``motet.core.privacy.access``), lists a tenant's grants of a kind,
    writes new ones and moves or ends an open one's end (cases,
    ``motet.core.privacy.cases``).

Dependencies:
    - motet.core.records.catalog: the catalog pool (``CatalogTable``)
    - motet.core.records.slot: the process's one record (a test sets an in-memory one)
    - psycopg (through the pool): ``catalog.access_grants``

Usage:
    from motet.core.privacy.grants import get_grant_record

    grants = get_grant_record().active_for("acme", admin_id)
    reviews = open_grants("acme", person_id, GrantKind.REVIEWER)

Notes:
    - Nothing deletes a grant: an ended grant keeps its row for the record.
    - The API reads grants from the catalog; no seat reads them, so they
      are not projected.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Any, List, Optional, Sequence, Tuple

from motet.core.records.catalog import CatalogTable
from motet.core.records.slot import RecordSlot

if TYPE_CHECKING:
    from motet.core.privacy.access import Item


class GrantKind(str, Enum):
    """What a grant is."""

    CASE_ACCESS = "case_access"
    CASE_DIAGNOSTICS = "case_diagnostics"
    APPROVER = "approver"
    REVIEWER = "reviewer"
    SUPPORT_SHARE = "support_share"


@dataclass(frozen=True)
class Grant:
    """One grant. An empty ``people`` covers everyone in its scope; an empty ``items`` every item."""

    grant_id: str
    tenant_id: str
    kind: GrantKind
    holder_id: str
    granted_by: str
    starts_at: datetime
    ends_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    case_id: Optional[str] = None
    name: str = ""
    reason: str = ""
    project_id: Optional[str] = None
    agent_id: Optional[str] = None
    people: Tuple[str, ...] = ()
    #: Item refs (``<kind>:<id>``) a support share covers.
    items: Tuple[str, ...] = field(default=())

    def active(self, now: datetime) -> bool:
        if self.ended_at is not None or self.starts_at > now:
            return False
        return self.ends_at is None or self.ends_at > now

    def covers(self, item: "Item", *, now: datetime) -> bool:
        """Whether this grant is open now and its scope takes in ``item``."""
        return (
            self.active(now)
            and self.tenant_id == item.tenant_id
            and (self.project_id is None or self.project_id == item.project_id)
            and (self.agent_id is None or self.agent_id == item.agent_id)
            and (not self.people or item.owner_id in self.people)
            and (not self.items or item.ref in self.items)
        )


_COLUMNS = ("grant_id", "tenant_id", "kind", "holder_id", "granted_by", "starts_at", "ends_at", "ended_at",
            "case_id", "name", "reason", "project_id", "agent_id", "people", "items")


def _grant(values: Sequence[Any]) -> Grant:
    row = dict(zip(_COLUMNS, values))
    items = row["items"]
    return Grant(
        grant_id=row["grant_id"], tenant_id=row["tenant_id"], kind=GrantKind(row["kind"]),
        holder_id=row["holder_id"], granted_by=row["granted_by"], starts_at=row["starts_at"],
        ends_at=row["ends_at"], ended_at=row["ended_at"], case_id=row["case_id"], name=row["name"] or "",
        reason=row["reason"] or "", project_id=row["project_id"], agent_id=row["agent_id"],
        people=tuple(row["people"] or ()), items=tuple(json.loads(items) if isinstance(items, str) else items or ()),
    )


class GrantRecord:
    """What the check and the grants API need from the record."""

    def active_for(self, tenant_id: str, holder_id: str, *, now: Optional[datetime] = None) -> List[Grant]:
        raise NotImplementedError

    def create(self, grant: Grant) -> None: raise NotImplementedError

    def get(self, tenant_id: str, grant_id: str) -> Optional[Grant]: raise NotImplementedError

    def list_kind(self, tenant_id: str, kind: GrantKind, *, ended_since: Optional[datetime] = None,
                  limit: int = 200) -> List[Grant]:
        """The tenant's grants of ``kind``, newest first: open ones, and those ended after ``ended_since``."""
        raise NotImplementedError

    def by_case(self, tenant_id: str, case_id: str) -> List[Grant]:
        """Every part of a case (its access and diagnostics grants), open or ended."""
        raise NotImplementedError

    def set_holder(self, tenant_id: str, grant_id: str, holder_id: str) -> bool:
        """Give an open grant that has no holder yet to ``holder_id``; False when it is not open or already held."""
        raise NotImplementedError

    def set_end(self, tenant_id: str, grant_id: str, ends_at: datetime) -> bool:
        """Move an open grant's end; False when it is not open."""
        raise NotImplementedError

    def end(self, tenant_id: str, grant_id: str, ended_at: datetime) -> bool:
        """End an open grant early; False when it is not open."""
        raise NotImplementedError


class PostgresGrantRecord(CatalogTable, GrantRecord):
    """``catalog.access_grants`` through the catalog login."""

    def active_for(self, tenant_id: str, holder_id: str, *, now: Optional[datetime] = None) -> List[Grant]:
        """The holder's grants in the tenant that are open at ``now``."""
        moment = now or datetime.now(timezone.utc)

        def _fn(cur: Any) -> List[Grant]:
            cur.execute(
                f"SELECT {', '.join(_COLUMNS)} FROM catalog.access_grants "
                "WHERE tenant_id = %s AND holder_id = %s AND ended_at IS NULL AND starts_at <= %s "
                "AND (ends_at IS NULL OR ends_at > %s) ORDER BY starts_at",
                (tenant_id, holder_id, moment, moment))
            return [_grant(values) for values in cur.fetchall()]

        return self.pool.run("access_grants_active", _fn)

    def create(self, grant: Grant) -> None:
        def _fn(cur: Any) -> None:
            cur.execute(
                f"INSERT INTO catalog.access_grants ({', '.join(_COLUMNS)}) "
                f"VALUES ({', '.join(['%s'] * len(_COLUMNS))})",
                (grant.grant_id, grant.tenant_id, grant.kind.value, grant.holder_id, grant.granted_by,
                 grant.starts_at, grant.ends_at, grant.ended_at, grant.case_id, grant.name, grant.reason,
                 grant.project_id, grant.agent_id, list(grant.people), json.dumps(list(grant.items))))

        self.pool.run("access_grant_create", _fn)

    def get(self, tenant_id: str, grant_id: str) -> Optional[Grant]:
        def _fn(cur: Any) -> Optional[Grant]:
            cur.execute(f"SELECT {', '.join(_COLUMNS)} FROM catalog.access_grants "
                        "WHERE tenant_id = %s AND grant_id = %s", (tenant_id, grant_id))
            found = cur.fetchone()
            return _grant(found) if found else None

        return self.pool.run("access_grant_get", _fn)

    def list_kind(self, tenant_id: str, kind: GrantKind, *, ended_since: Optional[datetime] = None,
                  limit: int = 200) -> List[Grant]:
        now = datetime.now(timezone.utc)
        since = ended_since or now

        def _fn(cur: Any) -> List[Grant]:
            cur.execute(
                f"SELECT {', '.join(_COLUMNS)} FROM catalog.access_grants WHERE tenant_id = %s AND kind = %s "
                "AND COALESCE(ended_at, ends_at, 'infinity'::timestamptz) >= %s ORDER BY starts_at DESC LIMIT %s",
                (tenant_id, kind.value, since, limit))
            return [_grant(values) for values in cur.fetchall()]

        return self.pool.run("access_grants_list", _fn)

    def set_holder(self, tenant_id: str, grant_id: str, holder_id: str) -> bool:
        def _fn(cur: Any) -> bool:
            cur.execute("UPDATE catalog.access_grants SET holder_id = %s WHERE tenant_id = %s AND grant_id = %s "
                        "AND holder_id = '' AND ended_at IS NULL AND (ends_at IS NULL OR ends_at > now())",
                        (holder_id, tenant_id, grant_id))
            return bool(cur.rowcount == 1)

        return bool(self.pool.run("access_grant_set_holder", _fn))

    def by_case(self, tenant_id: str, case_id: str) -> List[Grant]:
        def _fn(cur: Any) -> List[Grant]:
            cur.execute(f"SELECT {', '.join(_COLUMNS)} FROM catalog.access_grants WHERE tenant_id = %s AND case_id = %s "
                        "ORDER BY starts_at", (tenant_id, case_id))
            return [_grant(values) for values in cur.fetchall()]

        return self.pool.run("access_grants_by_case", _fn)

    def set_end(self, tenant_id: str, grant_id: str, ends_at: datetime) -> bool:
        def _fn(cur: Any) -> bool:
            cur.execute("UPDATE catalog.access_grants SET ends_at = %s WHERE tenant_id = %s AND grant_id = %s "
                        "AND ended_at IS NULL AND (ends_at IS NULL OR ends_at > now())", (ends_at, tenant_id, grant_id))
            return bool(cur.rowcount == 1)

        return bool(self.pool.run("access_grant_set_end", _fn))

    def end(self, tenant_id: str, grant_id: str, ended_at: datetime) -> bool:
        def _fn(cur: Any) -> bool:
            cur.execute("UPDATE catalog.access_grants SET ended_at = %s WHERE tenant_id = %s AND grant_id = %s "
                        "AND ended_at IS NULL AND (ends_at IS NULL OR ends_at > now())", (ended_at, tenant_id, grant_id))
            return bool(cur.rowcount == 1)

        return bool(self.pool.run("access_grant_end", _fn))


record_slot: RecordSlot[GrantRecord] = RecordSlot(PostgresGrantRecord)
get_grant_record = record_slot.get
set_grant_record = record_slot.set


def open_grants(tenant_id: str, holder_id: str, *kinds: GrantKind) -> List[Grant]:
    """The holder's grants of ``kinds`` in the tenant that are open now, oldest first."""
    now = datetime.now(timezone.utc)
    return [g for g in get_grant_record().active_for(tenant_id, holder_id, now=now) if g.kind in kinds]


__all__ = [
    "Grant", "GrantKind", "GrantRecord", "PostgresGrantRecord", "get_grant_record", "open_grants", "record_slot",
    "set_grant_record",
]
