"""
Motet - Platform and Tenant Admin Roles

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    The one definition of which roles carry authority, and where. Two roles
    are special. ``motet-admin`` is the platform role: it makes a principal
    a platform admin only when the principal's tenant is ``operator``, the
    staff's organization. ``platform`` holds the platform's own state and no
    people.
    ``tenant-admin`` administers the principal's own tenant. Every other
    role name is a plain name that grants nothing by itself.

    A person signed in through the identity provider holds roles per
    organization: role ``R`` in organization ``O`` when they are in ``O``'s
    own group ``roles/R``. The token's membership claim names it:
    ``{"O": {"groups": ["/roles/R"]}}``, paths relative to the organization.
    Their realm roles carry only ``motet-admin``; any other realm role
    grants nothing and is reported as ignored
    (``identity_provider_roles``). An admin of one organization is
    therefore a plain member of another.

    ``admin``, ``operator`` and ``motet_admin`` are reserved: they grant
    nothing, anywhere, and are never stored on a service account, so a
    tenant cannot hold a role that looks like a platform role. A reserved
    name, or ``motet-admin`` outside ``operator``, is an ignored role:
    ``scope_roles`` drops it from the roles a principal carries and reports
    it, so sign-in can say why it has no effect.

    ``limited`` is the role an organization's own identity provider gives
    the people it signs in (``motet.core.security.role_permissions`` says
    what it may reach). Only that sign-in gives it: an organization cannot
    give it to a person (``role_problem``), and a sign-in token, service
    account or header that names it has it ignored
    (``provider_role_reasons``).

    HTTP authorization uses the principal helpers in
    ``motet.interfaces.api.shared.auth``; worker-side gates (the admin agent,
    admin tools) call ``is_platform_admin_roles`` with the command's verified
    roles and stamped tenant.

Dependencies:
    - motet.core.distributed.tenant_keys: OPERATOR_TENANT_ID, the staff's organization
    - structlog: one warning per principal and ignored role per process

Usage:
    from motet.core.security.platform_roles import (
        PLATFORM_ADMIN_ROLE, TENANT_ADMIN_ROLE, is_platform_admin_roles, scope_roles,
    )

    kept, ignored = scope_roles(["motet-admin", "ci"], "acme")
    # kept == ["ci"], ignored == ["motet-admin"]
    is_platform_admin_roles(["motet-admin"], "operator")  # True

    roles, realm_ignored = identity_provider_roles(
        ["tenant-admin", "offline_access"],
        {"acme": {}, "demo-org": {"groups": ["/roles/tenant-admin"]}},
        "acme",
    )
    # roles == [], realm_ignored == {"tenant-admin": "..."}: an admin of demo-org only

Notes:
    - ``scope_roles`` is idempotent: scoping kept roles again ignores nothing.
    - Principal extraction (``motet.core.security.auth``) applies it to every
      JWT, service-account, API-key and header principal before caching, and
      records the ignored roles in ``claims["ignored_roles"]``. A realm role
      a JWT carried is ignored for its source, not its name, so its reason
      is kept in ``claims["ignored_role_reasons"]``; read both through
      ``ignored_role_reasons``.
    - Service accounts and API keys belong to one tenant, so their stored
      roles are that tenant's; only identity-provider principals read groups.
    - Keycloak keeps an organization's groups to its members, so a role group
      cannot name someone outside the organization.
    - A person removed from an organization stays its member in the identity
      provider, in its ``removed`` group; ``removed_from`` says so, and such
      a membership is no membership.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple

import structlog

from motet.core.distributed.tenant_keys import OPERATOR_TENANT_ID, normalize_tenant_id

logger = structlog.get_logger(__name__)

PLATFORM_ADMIN_ROLE = "motet-admin"
TENANT_ADMIN_ROLE = "tenant-admin"
RESERVED_ROLE_NAMES = frozenset({"admin", "operator", "motet_admin"})
# The role an organization's own identity provider gives its people; no other source may carry it.
LIMITED_ROLE = "limited"
PROVIDER_GIVEN_ROLES = frozenset({LIMITED_ROLE})
IGNORED_ROLES_CLAIM = "ignored_roles"
IGNORED_ROLE_REASONS_CLAIM = "ignored_role_reasons"
# An organization's group that holds its role groups: ``roles/<role>``.
ROLE_GROUPS_PARENT = "roles"
# The key of an organization's group paths inside the membership claim.
ORGANIZATION_GROUPS_KEY = "groups"
# An organization's group holding the people removed from it, until their membership is dropped.
REMOVED_GROUP = "removed"
# Realm roles Keycloak gives everyone; they are not Motet roles and are not reported.
_IDENTITY_PROVIDER_DEFAULT_ROLES = frozenset({"offline_access", "uma_authorization"})
_IDENTITY_PROVIDER_DEFAULT_ROLE_PREFIX = "default-roles-"

_warned: Set[Tuple[str, str, str]] = set()
_WARNED_LIMIT = 4096


def is_operator_tenant(tenant_id: Optional[str]) -> bool:
    """True only for ``operator``, the organization staff sign in to."""
    return normalize_tenant_id(tenant_id) == OPERATOR_TENANT_ID


def ignored_role_reason(role: str, tenant_id: Optional[str]) -> Optional[str]:
    """Why ``role`` has no effect for a principal of ``tenant_id``, or None when it applies."""
    if role in RESERVED_ROLE_NAMES:
        return f"'{role}' is a reserved role name and grants nothing; use '{PLATFORM_ADMIN_ROLE}' or '{TENANT_ADMIN_ROLE}'"
    if role == PLATFORM_ADMIN_ROLE and not is_operator_tenant(tenant_id):
        return (
            f"'{PLATFORM_ADMIN_ROLE}' is a platform role and applies only in the "
            f"'{OPERATOR_TENANT_ID}' organization; you are signed in to '{tenant_id or '(none)'}'"
        )
    return None


def scope_roles(roles: Iterable[str], tenant_id: Optional[str]) -> Tuple[List[str], List[str]]:
    """(roles that apply, roles ignored) for a principal of ``tenant_id``, each deduplicated in order."""
    kept: List[str] = []
    ignored: List[str] = []
    for role in dict.fromkeys(str(r).strip() for r in (roles or []) if str(r).strip()):
        (ignored if ignored_role_reason(role, tenant_id) else kept).append(role)
    return kept, ignored


def organization_group_roles(
    memberships: Any, tenant_id: Optional[str], aliases: Optional[Iterable[str]] = None,
) -> List[str]:
    """Roles ``tenant_id`` gives: one per group path ``/roles/{role}`` of that organization, deduplicated in order.

    ``memberships`` is the token's membership claim. Only its mapping form
    names groups (``{"acme": {"groups": ["/roles/tenant-admin"]}}``); a
    bare list of organizations gives no role. ``aliases`` are the claim's
    names for ``tenant_id`` when they differ from it (a mapped tenant id).
    """
    tenant = normalize_tenant_id(tenant_id)
    if not tenant or not isinstance(memberships, Mapping):
        return []
    names = {tenant} | {normalize_tenant_id(alias) for alias in (aliases or [])}
    roles: List[str] = []
    for alias, entry in memberships.items():
        if normalize_tenant_id(str(alias)) not in names or not isinstance(entry, Mapping):
            continue
        paths = entry.get(ORGANIZATION_GROUPS_KEY)
        for raw in paths if isinstance(paths, (list, tuple)) else []:
            parts = [part.strip() for part in str(raw).split("/") if part.strip()]
            if len(parts) == 2 and parts[0] == ROLE_GROUPS_PARENT:
                roles.append(parts[1])
    return list(dict.fromkeys(roles))


# A role is a group name in the identity provider and a word agents and tools check.
ROLE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def role_problem(role: Any) -> Optional[str]:
    """Why an organization cannot give ``role`` to a person, or None when it can.

    ``tenant-admin`` or any plain name can be given. A reserved name grants
    nothing, and the platform role is not an organization's to give.
    """
    name = str(role or "").strip()
    if not ROLE_NAME.fullmatch(name):
        return "A role is 1 to 64 letters, digits, '-', '_' or '.', starting with a letter or digit"
    if name in RESERVED_ROLE_NAMES:
        return f"'{name}' is a reserved role name and grants nothing"
    if name == PLATFORM_ADMIN_ROLE:
        return f"'{name}' is the platform role; it is not an organization's to give"
    if name in PROVIDER_GIVEN_ROLES:
        return f"'{name}' is the role an identity provider's people hold; it cannot be given to a person"
    return None


def provider_role_reasons(roles: Iterable[str]) -> Dict[str, str]:
    """Why each provider-given role among ``roles`` is ignored when anything but an identity provider names it."""
    return {
        role: f"'{role}' is the role an organization's identity provider gives its people; nothing else can carry it"
        for role in dict.fromkeys(str(r).strip() for r in (roles or [])) if role in PROVIDER_GIVEN_ROLES
    }


def removed_from(memberships: Any, alias: Any) -> bool:
    """True when the membership claim puts the person in ``alias``'s ``removed`` group."""
    if not isinstance(memberships, Mapping):
        return False
    wanted = normalize_tenant_id(str(alias))
    for name, entry in memberships.items():
        if normalize_tenant_id(str(name)) != wanted or not isinstance(entry, Mapping):
            continue
        paths = entry.get(ORGANIZATION_GROUPS_KEY)
        for raw in paths if isinstance(paths, (list, tuple)) else []:
            if [part.strip() for part in str(raw).split("/") if part.strip()] == [REMOVED_GROUP]:
                return True
    return False


def realm_role_reason(role: str, tenant_id: Optional[str]) -> str:
    """Why a realm role other than ``motet-admin`` grants nothing."""
    org = tenant_id or "<organization>"
    return (
        f"'{role}' is an identity-provider realm role and grants nothing; roles are per organization: "
        f"in '{org}' it comes from that organization's group {ROLE_GROUPS_PARENT}/{role}"
    )


def identity_provider_roles(
    realm_roles: Iterable[Any], memberships: Any, tenant_id: Optional[str],
    aliases: Optional[Iterable[str]] = None,
) -> Tuple[List[str], Dict[str, str]]:
    """(roles, {ignored realm role: reason}) for a person signed in to ``tenant_id``.

    Realm roles keep only ``motet-admin`` (``scope_roles`` then keeps it only
    in ``operator``); the rest come from the person's role groups in
    ``tenant_id`` (``organization_group_roles``, the membership claim).
    Keycloak's default realm roles are dropped without a report.
    """
    roles: List[str] = []
    ignored: Dict[str, str] = {}
    for role in dict.fromkeys(str(r).strip() for r in (realm_roles or []) if str(r).strip()):
        if role == PLATFORM_ADMIN_ROLE:
            roles.append(role)
        elif role in _IDENTITY_PROVIDER_DEFAULT_ROLES or role.startswith(_IDENTITY_PROVIDER_DEFAULT_ROLE_PREFIX):
            continue
        else:
            ignored[role] = realm_role_reason(role, tenant_id)
    roles.extend(r for r in organization_group_roles(memberships, tenant_id, aliases) if r not in roles)
    # A realm role the person also holds through this organization's group is not ignored.
    return roles, {role: reason for role, reason in ignored.items() if role not in roles}


def ignored_role_reasons(claims: Optional[Mapping[str, Any]], tenant_id: Optional[str]) -> List[Tuple[str, str]]:
    """(role, reason) for each role recorded as ignored on a principal's claims."""
    claims = claims or {}
    stored = claims.get(IGNORED_ROLE_REASONS_CLAIM) or {}
    return [
        (role, str(stored.get(role) or ignored_role_reason(role, tenant_id) or ""))
        for role in (claims.get(IGNORED_ROLES_CLAIM) or [])
    ]


def warn_ignored_roles(
    principal_id: str, tenant_id: Optional[str], ignored: Iterable[str], *, source: str,
    reasons: Optional[Mapping[str, str]] = None,
) -> None:
    """Log ``platform_role_ignored`` once per principal, tenant and role in this process."""
    for role in ignored:
        key = (principal_id, tenant_id or "", role)
        if key in _warned:
            continue
        if len(_warned) >= _WARNED_LIMIT:
            _warned.clear()
        _warned.add(key)
        logger.warning(
            "platform_role_ignored", principal_id=principal_id, tenant_id=tenant_id, role=role,
            source=source, reason=(reasons or {}).get(role) or ignored_role_reason(role, tenant_id),
        )


def is_platform_admin_roles(roles: Iterable[str], tenant_id: Optional[str]) -> bool:
    """True when ``roles`` hold ``motet-admin`` and the tenant is ``operator``."""
    return is_operator_tenant(tenant_id) and PLATFORM_ADMIN_ROLE in set(roles or [])


def is_tenant_admin_roles(roles: Iterable[str], own_tenant_id: Optional[str], tenant_id: Optional[str]) -> bool:
    """True for a platform admin, or ``tenant-admin`` when ``tenant_id`` is the principal's own tenant."""
    held = set(roles or [])
    if is_platform_admin_roles(held, own_tenant_id):
        return True
    own = normalize_tenant_id(own_tenant_id)
    return bool(own) and TENANT_ADMIN_ROLE in held and own == normalize_tenant_id(tenant_id)


__all__ = [
    "IGNORED_ROLE_REASONS_CLAIM",
    "LIMITED_ROLE",
    "PROVIDER_GIVEN_ROLES",
    "IGNORED_ROLES_CLAIM",
    "ORGANIZATION_GROUPS_KEY",
    "PLATFORM_ADMIN_ROLE",
    "REMOVED_GROUP",
    "RESERVED_ROLE_NAMES",
    "provider_role_reasons",
    "ROLE_GROUPS_PARENT",
    "TENANT_ADMIN_ROLE",
    "identity_provider_roles",
    "ignored_role_reason",
    "ignored_role_reasons",
    "is_operator_tenant",
    "organization_group_roles",
    "removed_from",
    "role_problem",
    "realm_role_reason",
    "is_platform_admin_roles",
    "is_tenant_admin_roles",
    "scope_roles",
    "warn_ignored_roles",
]
