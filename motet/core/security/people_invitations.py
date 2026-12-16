"""
Motet - People Invitations: the roles an invited person is to be given

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    The identity provider's invitation carries no roles, and a role cannot
    be given to someone before they are a member of the organization. So
    when an admin invites a person with roles, Motet keeps the roles here
    (``catalog.people_invitations``: one row per organization and email)
    and the platform workers' people sweep gives them once the person has
    joined, then deletes the row.

    A row is deleted when its invitation is cancelled, when the roles have
    been given, and by the sweep when neither an open invitation nor a
    member answers to its email any more (an invitation that expired and
    was cleared in the identity provider).

Dependencies:
    - motet.core.records.catalog: the catalog pool (``CatalogTable``)
    - motet.core.records.slot: ``RecordSlot`` (tests install an in-memory record)
    - psycopg (through the pool): ``catalog.people_invitations``

Usage:
    from motet.core.security.people_invitations import InvitedRoles, get_invitation_record

    record = get_invitation_record()
    record.put(InvitedRoles("acme", "ada@acme.example", ("approver",), invited_by="u-admin", invited_at=now))
    record.pending("acme")          # [InvitedRoles(...)]
    record.remove("acme", "ada@acme.example")

Notes:
    - Emails are stored lower-cased; ``put`` replaces the row for the same
      organization and email, so inviting someone again with other roles
      keeps the newer choice.
    - A tenant delete removes its rows (``tenant_purge.CATALOG_TABLES``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, List, Optional, Sequence, Tuple

from motet.core.records.catalog import CatalogTable
from motet.core.records.slot import RecordSlot

_COLUMNS = ("tenant_id", "email", "roles", "invited_by", "invited_at")


@dataclass(frozen=True)
class InvitedRoles:
    """The roles one invited person is to be given in one organization."""

    tenant_id: str
    email: str
    roles: Tuple[str, ...]
    invited_by: str = ""
    invited_at: Optional[datetime] = None


def _row(values: Sequence[Any]) -> InvitedRoles:
    row = dict(zip(_COLUMNS, values))
    return InvitedRoles(tenant_id=row["tenant_id"], email=row["email"], roles=tuple(row["roles"] or ()),
                        invited_by=row["invited_by"] or "", invited_at=row["invited_at"])


class InvitationRecord:
    """What the People API and the people sweep need from the record."""

    def put(self, invited: InvitedRoles) -> None: raise NotImplementedError

    def get(self, tenant_id: str, email: str) -> Optional[InvitedRoles]: raise NotImplementedError

    def pending(self, tenant_id: str) -> List[InvitedRoles]: raise NotImplementedError

    def remove(self, tenant_id: str, email: str) -> bool: raise NotImplementedError


class PostgresInvitationRecord(CatalogTable, InvitationRecord):
    """``catalog.people_invitations`` through the catalog login."""

    def put(self, invited: InvitedRoles) -> None:
        def _fn(cur: Any) -> None:
            cur.execute(
                f"INSERT INTO catalog.people_invitations ({', '.join(_COLUMNS)}) VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (tenant_id, email) DO UPDATE SET roles = EXCLUDED.roles, "
                "invited_by = EXCLUDED.invited_by, invited_at = EXCLUDED.invited_at",
                (invited.tenant_id, invited.email.lower(), list(invited.roles), invited.invited_by,
                 invited.invited_at))

        self.pool.run("people_invitation_put", _fn)

    def get(self, tenant_id: str, email: str) -> Optional[InvitedRoles]:
        def _fn(cur: Any) -> Optional[InvitedRoles]:
            cur.execute(f"SELECT {', '.join(_COLUMNS)} FROM catalog.people_invitations "
                        "WHERE tenant_id = %s AND email = %s", (tenant_id, email.lower()))
            found = cur.fetchone()
            return _row(found) if found else None

        return self.pool.run("people_invitation_get", _fn)

    def pending(self, tenant_id: str) -> List[InvitedRoles]:
        def _fn(cur: Any) -> List[InvitedRoles]:
            cur.execute(f"SELECT {', '.join(_COLUMNS)} FROM catalog.people_invitations "
                        "WHERE tenant_id = %s ORDER BY email", (tenant_id,))
            return [_row(values) for values in cur.fetchall()]

        return self.pool.run("people_invitations_pending", _fn)

    def remove(self, tenant_id: str, email: str) -> bool:
        def _fn(cur: Any) -> bool:
            cur.execute("DELETE FROM catalog.people_invitations WHERE tenant_id = %s AND email = %s",
                        (tenant_id, email.lower()))
            return bool(cur.rowcount)

        return self.pool.run("people_invitation_remove", _fn)


record_slot: RecordSlot[InvitationRecord] = RecordSlot(PostgresInvitationRecord)
get_invitation_record = record_slot.get
set_invitation_record = record_slot.set

__all__ = [
    "InvitationRecord", "InvitedRoles", "PostgresInvitationRecord", "get_invitation_record", "record_slot",
    "set_invitation_record",
]
