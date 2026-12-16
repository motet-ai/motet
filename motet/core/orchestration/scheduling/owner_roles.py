"""
Motet - A schedule owner's current roles, read from the identity provider at each fire

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A scheduled run carries the roles its owner holds when it fires, never
    roles stored with the schedule. ``owner_roles`` reads them from the
    identity provider through the platform workers' Keycloak client: the
    owner's role groups in the schedule's organization, and ``motet-admin``
    where it applies (``platform_roles.scope_roles`` keeps it only in
    ``operator``), as a sign-in would give them.

    A principal that is no person (a seat, a service principal, a service
    account, the platform) holds no roles in the identity provider: its
    runs carry none. A person the organization does not have as an enabled
    member raises ``NotAMember``. An identity provider that cannot be read
    (or a worker without its client) raises ``RolesUnreadable``: the fire
    is tried again later and never runs on stale roles.

Dependencies:
    - motet.core.security.keycloak_organizations: ``platform_client`` (member, realm roles)
    - motet.core.security.platform_roles: ``scope_roles`` and ``PLATFORM_ADMIN_ROLE``
    - motet.core.security.lockbox: ``person_refusal``, which principals are no person

Usage:
    from motet.core.orchestration.scheduling.owner_roles import NotAMember, RolesUnreadable, owner_roles

    try:
        roles = owner_roles("acme", "4f1c...")   # ["approver"]
    except RolesUnreadable:
        ...  # try the fire again later
    except NotAMember:
        ...  # the fire does not run

Notes:
    - Called by the schedule fire on the platform worker
      (``motet.core.workers.schedule_tasks``), which sets the roles on the
      target before its user grant is minted, so the grant signs them.
    - Every fire reads the identity provider (three requests; an
      organization's id is cached for the life of the process).
"""

from __future__ import annotations

from typing import List, Optional

import structlog

logger = structlog.get_logger(__name__)


class RolesUnreadable(RuntimeError):
    """The owner's roles could not be read now (the identity provider, or its client, is not there)."""


class NotAMember(PermissionError):
    """The owner is not an enabled member of the schedule's organization."""


def owner_roles(tenant_id: Optional[str], principal_id: Optional[str]) -> List[str]:
    """The roles ``principal_id`` holds in ``tenant_id`` now (module notes); [] for a principal that is no person."""
    import httpx

    from motet.core.security.keycloak_organizations import (
        KeycloakNotFound, KeycloakNotMember, KeycloakPeopleError, platform_client,
    )
    from motet.core.security.lockbox import person_refusal
    from motet.core.security.platform_roles import PLATFORM_ADMIN_ROLE, scope_roles

    tenant, person = str(tenant_id or ""), str(principal_id or "")
    if person_refusal(tenant, person):
        return []
    client = platform_client()
    if client is None:
        raise RolesUnreadable("the identity provider's client is not configured on this worker")
    try:
        member = client.member(client.organization_id(tenant), person)
        realm = client.realm_roles(person)
    except (KeycloakNotMember, KeycloakNotFound) as exc:
        raise NotAMember(f"{person} is not a member of {tenant}: {exc}") from exc
    except (KeycloakPeopleError, httpx.HTTPError) as exc:
        logger.warning("schedule_owner_roles_unreadable", tenant_id=tenant, principal_id=person, error=str(exc),
                       error_type=type(exc).__name__)
        raise RolesUnreadable(f"the identity provider could not be read: {exc}") from exc
    if not member.enabled:
        raise NotAMember(f"{person}'s account is disabled")
    held = [*member.roles, *([PLATFORM_ADMIN_ROLE] if PLATFORM_ADMIN_ROLE in realm else [])]
    return scope_roles(held, tenant)[0]


__all__ = ["NotAMember", "RolesUnreadable", "owner_roles"]
