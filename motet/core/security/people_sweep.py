"""
Motet - People Sweep

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    The platform workers' periodic pass over every organization's members
    in the identity provider. It does the membership work that needs the
    right to manage users, which the API is never given:

    - A person who registered through an invitation is a *managed* member,
      and Keycloak deletes a managed member's account when their membership
      ends. The sweep makes every managed member unmanaged, so within one
      interval of joining, nothing that ends a membership can delete an
      account.
    - A person invited with roles gets them once they have joined: the
      roles wait in ``catalog.people_invitations``, because a role cannot
      be given to someone who is not a member yet. The row goes when the
      roles are given, and when its invitation is gone with no one joined.
    - Where a stack asks for it (``MOTET_PEOPLE_SWEEP_DROP_REMOVED``), it
      ends the membership of everyone an admin removed (the organization's
      ``removed`` group). Off by default: a removed person stays a member,
      marked removed, so a restore is one call.

    One organization's failure is reported and the pass goes on to the next.

Dependencies:
    - motet.core.security.keycloak_organizations: ``platform_client`` and the calls the pass makes
    - motet.core.config: ``get_config`` (whether to drop removed memberships)
    - motet.core.security.people_invitations: the roles invited people are to be given
    - motet.core.audit.events: the Audit row of a role given on joining

Usage:
    from motet.core.security.people_sweep import run_people_sweep

    run_people_sweep()
    # {"status": "ok", "organizations": 3, "unmanaged": 1, "roles_given": 2, "dropped": 0, "errors": []}

Notes:
    - ``imf.people.sweep`` (``motet/core/workers/schedule_tasks.py``) runs it
      every five minutes on the platform workers, one run at a time.
    - Without the platform service account's secret
      (``MOTET_KEYCLOAK_PLATFORM_CLIENT_SECRET``) the pass is skipped and
      says so.
    - A member is never dropped while managed: one whose type could not be
      changed in this pass is left for the next.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import structlog

from motet.core.config import get_config
from motet.core.security.keycloak_organizations import (
    KeycloakNotFound, KeycloakNotMember, KeycloakOrganizations, KeycloakPeopleError, platform_client,
)

from motet.core.security.platform_roles import role_problem

logger = structlog.get_logger(__name__)

ROLE_GRANTED = "people.role_granted"
# A row with no invitation and no member is stale only after this long: the row is written just before
# the invitation is sent, and a pass must not delete it in between.
STALE_AFTER = timedelta(hours=1)


def give_invited_roles(client: KeycloakOrganizations, org_id: str, alias: str) -> int:
    """Give the roles kept for the organization's invited people who have joined; how many roles were given.

    The organization's alias is its tenant id. A person marked removed is
    given nothing. Each role's Audit row is written first, under the admin
    who invited them; a role whose row cannot be written waits for the next
    pass.
    """
    from motet.core.audit.events import record_api_action
    from motet.core.security.people_invitations import get_invitation_record

    record = get_invitation_record()
    waiting = record.pending(alias)
    if not waiting:
        return 0
    members = {m.email.lower(): m for m in client.members(org_id) if m.email}
    removed = set(client.removed_members(org_id))
    invited = {i.email.lower() for i in client.invitations(org_id)}
    now = datetime.now(timezone.utc)
    given = 0
    for row in waiting:
        member = members.get(row.email)
        if member is None:
            if row.email not in invited and (row.invited_at is None or now - row.invited_at > STALE_AFTER):
                record.remove(alias, row.email)
                logger.info("people_sweep_invited_roles_dropped", organization=alias, reason="no invitation, no member")
            continue
        if member.id in removed:
            record.remove(alias, row.email)
            continue
        done = True
        for role in row.roles:
            if role_problem(role):
                logger.warning("people_sweep_invited_role_refused", organization=alias, role=role,
                               reason=role_problem(role))
                continue
            try:
                record_api_action({
                    "command_id": str(uuid.uuid4()), "command_type": ROLE_GRANTED, "tenant_id": alias,
                    "principal_id": row.invited_by or "system:people-sweep",
                    "created_at": now.replace(tzinfo=None).isoformat(), "subject_id": member.id,
                    "item_ref": f"role:{role}", "detail": f"gave role {role} on joining, as invited",
                }, strict=True)
            except Exception as exc:
                logger.error("people_sweep_invited_role_unrecorded", organization=alias, person_id=member.id,
                             role=role, error=str(exc), error_type=type(exc).__name__, exc_info=True)
                done = False
                continue
            client.give_role(org_id, member.id, role)
            given += 1
            logger.info("people_sweep_invited_role_given", organization=alias, person_id=member.id, role=role)
        if done:
            record.remove(alias, row.email)
    return given


def sweep_organization(client: KeycloakOrganizations, org_id: str, alias: str, *, drop_removed: bool) -> Dict[str, int]:
    """One organization's pass: members made unmanaged, invited roles given, removed memberships ended."""
    still_managed = set()
    unmanaged = 0
    for member in client.members(org_id):
        if not member.managed:
            continue
        try:
            client.make_unmanaged(org_id, member.id)
        except (KeycloakNotFound, KeycloakNotMember):
            continue  # left the organization since the list was read
        except KeycloakPeopleError as exc:
            still_managed.add(member.id)
            logger.warning("people_sweep_unmanage_failed", organization=alias, person_id=member.id, error=str(exc),
                           status=exc.status)
            continue
        unmanaged += 1
        logger.info("people_sweep_member_unmanaged", organization=alias, person_id=member.id)
    try:
        roles_given = give_invited_roles(client, org_id, alias)
    except KeycloakPeopleError:
        raise
    except Exception as exc:
        # The catalog could not be read or written: the roles wait for the next pass.
        logger.error("people_sweep_invited_roles_failed", organization=alias, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        roles_given = 0
    dropped = 0
    if drop_removed:
        for person_id in client.removed_members(org_id):
            if person_id in still_managed:
                continue  # ending a managed membership deletes the account
            try:
                if client.member(org_id, person_id).managed:
                    continue
                client.end_membership(org_id, alias, person_id)
            except (KeycloakNotFound, KeycloakNotMember):
                continue
            dropped += 1
            logger.info("people_sweep_membership_ended", organization=alias, person_id=person_id)
    return {"unmanaged": unmanaged, "roles_given": roles_given, "dropped": dropped}


def sweep_people(client: KeycloakOrganizations, *, drop_removed: bool = False) -> Dict[str, Any]:
    """Every organization's pass. An organization that fails is in ``errors`` and the rest still run."""
    report: Dict[str, Any] = {"organizations": 0, "unmanaged": 0, "roles_given": 0, "dropped": 0, "errors": []}
    errors: List[Dict[str, str]] = report["errors"]
    for org_id, alias in client.organizations():
        try:
            counts = sweep_organization(client, org_id, alias, drop_removed=drop_removed)
        except KeycloakPeopleError as exc:
            logger.warning("people_sweep_organization_failed", organization=alias, error=str(exc), status=exc.status)
            errors.append({"organization": alias, "error": str(exc)})
            continue
        report["organizations"] += 1
        report["unmanaged"] += counts["unmanaged"]
        report["roles_given"] += counts["roles_given"]
        report["dropped"] += counts["dropped"]
    report["status"] = "partial" if errors else "ok"
    return report


def run_people_sweep(client: Optional[KeycloakOrganizations] = None) -> Dict[str, Any]:
    """The scheduled pass: skipped without the platform service account, else ``sweep_people``."""
    client = client or platform_client()
    if client is None:
        return {"status": "skipped", "reason": "the platform service account is not configured"}
    drop_removed = bool(getattr(get_config(), "people_sweep_drop_removed", False))
    try:
        return sweep_people(client, drop_removed=drop_removed)
    except KeycloakPeopleError as exc:
        logger.error("people_sweep_failed", error=str(exc), status=exc.status, exc_info=True)
        return {"status": "error", "error": str(exc)}


__all__ = ["run_people_sweep", "sweep_organization", "sweep_people"]
