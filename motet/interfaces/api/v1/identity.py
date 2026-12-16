"""
Motet - Identity API

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    Identity API for the Motet distributed framework.
    Provides REST API endpoints for retrieving authenticated principal and tenant information,
    and the caller's own approver and reviewer grants.

Dependencies:
    - fastapi: Web framework for REST API
    - motet.core.security: Principal extraction and authentication
    - motet.core.privacy.grants: the grant record (approver and reviewer assignments)

Usage:
    from motet.interfaces.api.v1.identity import router
    
    # Include in FastAPI app
    app.include_router(router)

Notes:
    - Provides endpoints for current user identity and tenant context
    - Integrates with JWT, service account, and header-based authentication
    - ``/me`` reports what the principal may do (``is_platform_admin``,
      ``is_tenant_admin``) and the roles it holds that have no effect
      (``ignored_roles``, with a reason each), so clients gate on these
      flags instead of matching role strings
    - ``/organizations`` lists every organization the caller's sign-in serves
      (the verified token's memberships, named from Motet's tenant catalog);
      ``/me``'s ``organization_name`` comes from the catalog too. It needs
      no ``X-Motet-Organization``, so a person in several reads it first
    - ``/grants`` lists the caller's own open approver and reviewer grants
      in its organization (where each applies: a project, an agent, or the
      whole organization). Manage reads it at sign-in to let in a person
      who approves or reviews without the admin role; it changes nothing
      any other API lets them read
"""

import asyncio
from datetime import datetime
from typing import Dict, Any, Optional, List
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
import structlog

from ..shared.auth import authenticate_connection, get_authenticated_principal, is_platform_admin, is_tenant_admin
from ....core.security.platform_roles import ignored_role_reasons
from ....core.types import Principal

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/identity", tags=["identity"])


class PrincipalResponse(BaseModel):
    """Response model for principal information."""
    id: Optional[str] = Field(None, description="Principal ID", json_schema_extra={"example": "user-123"})
    roles: List[str] = Field(default_factory=list, description="Roles that apply to the principal in its tenant", json_schema_extra={"example": ["tenant-admin"]})
    is_platform_admin: bool = Field(False, description="Holds motet-admin in the operator organization: acts across every tenant", json_schema_extra={"example": False})
    is_tenant_admin: bool = Field(False, description="Administers its own tenant (tenant-admin, or a platform admin)", json_schema_extra={"example": True})
    ignored_roles: List[Dict[str, str]] = Field(
        default_factory=list,
        description="Roles the principal holds that have no effect here, each with the reason",
        json_schema_extra={"example": [{"role": "motet-admin", "reason": "'motet-admin' is a platform role and applies only in the 'operator' organization; you are signed in to 'acme'"}]},
    )
    tenant_id: Optional[str] = Field(None, description="Tenant ID", json_schema_extra={"example": "acme-corp"})
    display_name: Optional[str] = Field(None, description="Display name", json_schema_extra={"example": "John Doe"})
    email: Optional[str] = Field(None, description="Email address", json_schema_extra={"example": "john@example.com"})
    organization_name: Optional[str] = Field(None, description="The organization's name in Motet's tenant catalog", json_schema_extra={"example": "Demo Org"})
    claims: Optional[Dict[str, Any]] = Field(None, description="Full JWT claims dictionary", json_schema_extra={"example": {"name": "John Doe", "email": "john@example.com"}})


class OwnGrant(BaseModel):
    """One approver or reviewer assignment the caller holds."""

    grant_id: str = Field(..., description="The assignment", json_schema_extra={"example": "grant-7f3a"})
    kind: str = Field(..., description="approver (decides approval requests) or reviewer (reads the action record "
                                        "and check flags)", json_schema_extra={"example": "approver"})
    project_id: Optional[str] = Field(None, description="The project it covers; null for every project",
                                      json_schema_extra={"example": "research"})
    agent_id: Optional[str] = Field(None, description="The agent it covers; null for every agent",
                                    json_schema_extra={"example": None})
    starts_at: datetime = Field(..., description="When it began", json_schema_extra={"example": "2026-10-27T09:00:00Z"})
    ends_at: Optional[datetime] = Field(None, description="When it ends; null while it stays open",
                                        json_schema_extra={"example": None})


class OwnGrantList(BaseModel):
    """The caller's own open approver and reviewer assignments in its organization."""

    tenant_id: Optional[str] = Field(None, description="The caller's organization", json_schema_extra={"example": "acme"})
    grants: List[OwnGrant] = Field(default_factory=list, description="Open assignments, oldest first")


class OwnOrganization(BaseModel):
    """One organization the caller belongs to."""

    id: str = Field(..., description="The organization (tenant) id; send it as X-Motet-Organization",
                    json_schema_extra={"example": "acme"})
    name: Optional[str] = Field(None, description="Its name in Motet's tenant catalog; null for an organization Motet has no tenant for",
                                json_schema_extra={"example": "Acme"})


class OwnOrganizationList(BaseModel):
    """Every organization the caller's sign-in serves."""

    organizations: List[OwnOrganization] = Field(default_factory=list,
                                                 description="The caller's organizations, in the token's order")


class TenantResponse(BaseModel):
    """Response model for tenant information."""
    tenant_id: Optional[str] = Field(None, description="Current tenant ID", json_schema_extra={"example": "acme-corp"})


@router.get(
    "/me",
    summary="Get current principal information",
    description="Get information about the currently authenticated principal",
    response_model=PrincipalResponse,
    response_description="Principal information including ID, roles, and tenant"
)
async def get_current_principal_info(
    principal: Principal = Depends(get_authenticated_principal)
) -> PrincipalResponse:
    """
    Get current principal information.
    
    Returns information about the authenticated principal including:
    - Principal ID
    - Roles
    - Tenant ID
    - Display name (extracted from JWT claims: 'name', 'given_name'/'family_name', or 'preferred_username')
    - Email (extracted from JWT claims)
    - Organization name (extracted from JWT 'organization' claim, keyed by tenant_id)
    - Full JWT claims dictionary (for access to all claim data)
    
    The principal is extracted from JWT tokens, service account tokens,
    or development headers (if enabled).
    
    Display name extraction priority:
    1. Principal.display_name (if already set)
    2. JWT claim 'name'
    3. Constructed from 'given_name' + 'family_name'
    4. JWT claim 'preferred_username'
    
    Args:
        principal: Authenticated principal (from JWT, service account, or headers)
        
    Returns:
        PrincipalResponse with principal information including extracted display_name and full claims
        
    Raises:
        HTTPException: 401 if authentication fails
    """
    try:
        # Extract display_name from claims if not already set on Principal
        display_name = principal.display_name
        if not display_name and principal.claims:
            # Try 'name' claim first (most common)
            display_name = principal.claims.get("name")
            # Fallback to constructing from given_name + family_name
            if not display_name:
                given_name = principal.claims.get("given_name", "")
                family_name = principal.claims.get("family_name", "")
                if given_name or family_name:
                    display_name = f"{given_name} {family_name}".strip()
            # Fallback to preferred_username if nothing else
            if not display_name:
                display_name = principal.claims.get("preferred_username")
        
        # Extract email from claims if not already set on Principal
        email = principal.email
        if not email and principal.claims:
            email = principal.claims.get("email")
        
        # Extract organization name from claims
        # Organization claim structure: { "<tenant_id>": { "displayName": ["Org Name"], ... } }
        organization_name = None
        if principal.tenant_id:
            names = await asyncio.to_thread(_organization_names, [principal.tenant_id])
            organization_name = names.get(principal.tenant_id)

        ignored = [
            {"role": role, "reason": reason}
            for role, reason in ignored_role_reasons(principal.claims, principal.tenant_id)
        ]
        return PrincipalResponse(
            id=principal.id,
            roles=list(principal.roles or []),
            is_platform_admin=is_platform_admin(principal),
            is_tenant_admin=is_tenant_admin(principal, principal.tenant_id),
            ignored_roles=ignored,
            tenant_id=principal.tenant_id,
            display_name=display_name,
            email=email,
            organization_name=organization_name,
            claims=principal.claims if principal.claims else None
        )
    except Exception as e:
        logger.error("Failed to get principal info", error=str(e), exc_info=True)
        # Return minimal response on error
        return PrincipalResponse(
            id=principal.id if principal else None,
            roles=list(principal.roles or []) if principal else [],
            is_platform_admin=False,
            is_tenant_admin=False,
            tenant_id=principal.tenant_id if principal else None,
            display_name=None,
            email=None,
            organization_name=None,
            claims=None,
        )


@router.get(
    "/tenant",
    summary="Get current tenant information",
    description="Get the current tenant ID from the authenticated principal",
    response_model=TenantResponse,
    response_description="Current tenant ID"
)
async def get_current_tenant(
    principal: Principal = Depends(get_authenticated_principal)
) -> TenantResponse:
    """
    Get current tenant information.
    
    Returns the tenant ID associated with the authenticated principal.
    Useful for multi-tenant applications to determine the current tenant context.
    
    Args:
        principal: Authenticated principal (from JWT, service account, or headers)
        
    Returns:
        TenantResponse with tenant_id
        
    Raises:
        HTTPException: 401 if authentication fails
    """
    return TenantResponse(tenant_id=principal.tenant_id)



def _own_oversight_grants(tenant_id: str, holder_id: str) -> List[OwnGrant]:
    from ....core.privacy.grants import GrantKind, open_grants

    return [
        OwnGrant(grant_id=g.grant_id, kind=g.kind.value, project_id=g.project_id, agent_id=g.agent_id,
                 starts_at=g.starts_at, ends_at=g.ends_at)
        for g in open_grants(tenant_id, holder_id, GrantKind.APPROVER, GrantKind.REVIEWER)
    ]


@router.get(
    "/organizations",
    summary="List your organizations",
    description="Every organization the caller's sign-in serves. Needs no X-Motet-Organization: a person in "
                "several organizations reads this list to choose the one each request names. A service account or "
                "API key lists its one organization.",
    response_model=OwnOrganizationList,
    responses={
        200: {"description": "The caller's organizations"},
        401: {"description": "Not signed in, or the sign-in names no organization"},
    },
)
async def list_own_organizations(request: Request) -> OwnOrganizationList:
    """The organizations a person may name with X-Motet-Organization, from their verified token."""
    from ....core.config import get_config
    from ....core.security.auth import person_from_claims, verified_bearer_claims

    cfg = get_config()
    claims = verified_bearer_claims(cfg, request)
    if claims is None:
        principal = authenticate_connection(request)
        return OwnOrganizationList(organizations=[OwnOrganization(id=principal.tenant_id or "", name=None)])
    try:
        _principal_id, tenants = person_from_claims(claims, cfg)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail=f"The sign-in names no organization: {exc}") from exc
    names = await asyncio.to_thread(_organization_names, tenants)
    return OwnOrganizationList(organizations=[OwnOrganization(id=t, name=names.get(t)) for t in tenants])


def _organization_names(tenant_ids: List[str]) -> Dict[str, str]:
    """``{tenant id: name}`` from Motet's tenant catalog; an organization it does not hold has no name.

    A catalog that cannot be read is logged and answers no names: the ids
    still identify each organization.
    """
    from ....core.tenancy.tenant_registry import TenantRegistry, TenantValidationError, validate_catalog_id

    wanted = set()
    for tenant_id in tenant_ids:
        try:
            wanted.add(validate_catalog_id(tenant_id, field_name="tenant_id"))
        except TenantValidationError:
            logger.info("organization_name_skipped", tenant_id=tenant_id, reason="not a catalog id")
    if not wanted:
        return {}
    try:
        return {t.id: t.name for t in TenantRegistry().list_tenants(tenant_ids=wanted) if t.name}
    except Exception as exc:
        logger.warning("organization_names_unreadable", tenant_ids=sorted(wanted), error=str(exc),
                       error_type=type(exc).__name__)
        return {}


@router.get(
    "/grants",
    summary="List your own approver and reviewer grants",
    description="The caller's own open approver and reviewer assignments in its organization",
    response_model=OwnGrantList,
    responses={
        200: {"description": "Your open assignments; empty when you hold none"},
        401: {"description": "Not signed in"},
        503: {"description": "The grant record could not be read right now"},
    },
)
async def list_own_grants(principal: Principal = Depends(get_authenticated_principal)) -> OwnGrantList:
    """Where the caller approves requests or reviews agents' actions, as Manage needs it to open their pages."""
    from ....core.distributed.tenant_keys import normalize_tenant_id

    tenant_id = normalize_tenant_id(principal.tenant_id)
    if not tenant_id or not principal.id:
        return OwnGrantList(tenant_id=tenant_id or None)
    try:
        grants = await asyncio.to_thread(_own_oversight_grants, tenant_id, principal.id)
    except Exception as exc:
        logger.error("own_grants_read_failed", tenant_id=tenant_id, principal_id=principal.id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="Your grants could not be read right now") from exc
    return OwnGrantList(tenant_id=tenant_id, grants=grants)
