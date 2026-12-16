"""
Motet - Manage-App Scope Query Helpers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    Shared tenant/project query parameters and equality matching for manage-app
    list endpoints (Tasks, Memory, Schedules, Agents, Commands, Tools,
    Workflows, MCP). Null/empty wanted values mean "all" and do not filter.
    A request tenant_id / project_id is a name; authorize_manage_app_scope
    enforces permission before a router uses the selector.

Dependencies:
    - fastapi: Query / Depends
    - dataclasses: ManageAppScope
    - shared.auth: require_tenant_access

Usage:
    from motet.interfaces.api.shared.scope import (
        ManageAppScope,
        authorize_manage_app_scope,
        get_manage_app_scope,
        matches_scope,
        targeting_allows_scope,
    )

    @router.get("/items")
    async def list_items(
        scope: ManageAppScope = Depends(get_manage_app_scope),
        principal: Principal = Depends(get_current_principal),
    ):
        authorized = authorize_manage_app_scope(principal, scope)
        if targeting_allows_scope(catalog.get("targeting"), authorized):
            ...

Notes:
    - Agent bundle targeting and memory SCAN globs stay in their routers.
    - Workspace containers remain tenant-only (no motet on the binding).
    - Omitted selector fields stay None after authorize (union / All Tenants).
"""

from __future__ import annotations

from motet.core.distributed.tenant_keys import normalize_tenant_id
from dataclasses import dataclass
from typing import Any, Dict, Optional

from fastapi import Query

from ....core.types import Principal


@dataclass(frozen=True)
class ManageAppScope:
    """Optional tenant/project filter from the manage-app selector."""

    tenant_id: Optional[str] = None
    project_id: Optional[str] = None

    @property
    def is_set(self) -> bool:
        return bool(self.tenant_id or self.project_id)


def matches_scope(
    actual_tenant: Any,
    actual_motet: Any,
    wanted_tenant: Optional[str],
    wanted_project: Optional[str],
) -> bool:
    """True when actual ids match the optional wanted tenant/project."""
    tid = normalize_tenant_id(wanted_tenant)
    mid = (wanted_project or "").strip()
    if tid and normalize_tenant_id(actual_tenant) != tid:
        return False
    if mid and str(actual_motet or "").strip() != mid:
        return False
    return True


def get_manage_app_scope(
    tenant_id: Optional[str] = Query(
        None,
        description="When set, only resources for this tenant. Omitted means all tenants.",
    ),
    project_id: Optional[str] = Query(
        None,
        description="When set, only resources of this project. Omitted means every project.",
    ),
) -> ManageAppScope:
    """FastAPI dependency that reads manage-app tenant_id / project_id query params."""
    return ManageAppScope(
        tenant_id=normalize_tenant_id(tenant_id) or None,
        project_id=(project_id or "").strip() or None,
    )


def authorize_manage_app_scope(principal: Principal, scope: ManageAppScope) -> ManageAppScope:
    """Return the selector after enforcing tenant permission.

    A platform admin keeps an omitted tenant as ``None`` (All Tenants). Any
    other caller is held to its own tenant: an omitted tenant resolves to
    the caller's, and an explicit foreign tenant is 403. The project is a
    filter inside the authorized tenant: an omitted one is ``None``, every
    project in the organization (All projects), for every caller.
    """
    from .auth import is_platform_admin, require_tenant_access

    tenant_id = scope.tenant_id
    if is_platform_admin(principal):
        if tenant_id:
            tenant_id = require_tenant_access(principal, tenant_id)
        return ManageAppScope(tenant_id=tenant_id, project_id=scope.project_id)
    tenant_id = require_tenant_access(principal, tenant_id) or None
    return ManageAppScope(tenant_id=tenant_id, project_id=scope.project_id)


def project_in_scope(principal: Principal, tenant_id: Optional[str], project_id: Optional[str]) -> tuple[str, str]:
    """(tenant, project) a request acts in: the caller's own tenant (any tenant for a platform admin) and an
    active project of it, the one named or else the caller's own (404 ``project_not_found`` otherwise)."""
    from .auth import require_project_access, require_tenant_access
    from .identity import get_principal_context

    tenant = require_tenant_access(principal, tenant_id)
    own_project, _own_tenant, _own_id = get_principal_context(principal)
    return tenant, require_project_access(principal, project_id, tenant_id=tenant, fallback=own_project)


def admin_project_scope(principal: Principal, scope: ManageAppScope) -> tuple[str, str]:
    """(tenant, project) an organization's admin acts in under the Manage scope; 403 unless an admin of it."""
    from .auth import require_tenant_admin

    return project_in_scope(principal, require_tenant_admin(principal, scope.tenant_id), scope.project_id)


def organization_admin(principal: Principal, scope: ManageAppScope) -> tuple[str, bool]:
    """(organization, platform admin) for an organization-wide admin read.

    The organization's admin reads its own; a platform admin names one. A
    platform admin on All organizations is 400 (the read is one
    organization's), anyone else 403.
    """
    from fastapi import HTTPException

    from .auth import is_platform_admin, is_tenant_admin

    tenant_id = authorize_manage_app_scope(principal, scope).tenant_id
    if not tenant_id:
        raise HTTPException(status_code=400, detail="Choose an organization")
    platform_admin = is_platform_admin(principal)
    if not platform_admin and not is_tenant_admin(principal, tenant_id):
        raise HTTPException(status_code=403, detail="Needs the organization's admin role")
    return tenant_id, platform_admin


def targeting_allows_scope(
    targeting: Optional[Dict[str, Any]],
    scope: ManageAppScope,
) -> bool:
    """True when bundle targeting is visible under the Manage selector.

    Empty targeting is global. A ``None`` selector field does not constrain
    that axis, so All Tenants shows every targeted bundle.
    """
    from motet.core.bundles.registry_views import targeting_allows

    return targeting_allows(
        targeting, tenant_id=scope.tenant_id, project_id=scope.project_id, unset_matches=True,
    )
