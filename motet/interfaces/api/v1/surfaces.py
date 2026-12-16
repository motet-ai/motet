"""
Motet - Surfaces Catalog API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-14

Description:
    REST API for a tenant's catalog of conversation surfaces. Powers Chat
    Explorer surface pickers and the manage-app Surfaces page. A tenant's
    catalog is the built-in surfaces, the surfaces its admin created, and
    those its installed bundles declare (``<bundle>.<id>``). Surfaces are
    created explicitly (POST); chat requests do not add catalog entries.

Dependencies:
    - fastapi: Router and HTTP exceptions
    - motet.core.surfaces: SurfaceRegistry
    - motet.interfaces.api.shared.auth: require_tenant_access, require_tenant_admin, is_tenant_admin
    - motet.interfaces.api.shared.scope: the manage-app tenant selector (``tenant_id`` query)

Usage:
    from motet.interfaces.api.v1.surfaces import router

Notes:
    - The tenant is the ``tenant_id`` query, or the caller's own; another
      tenant's catalog needs the platform role
    - Listing and reading need a member of the tenant; creating, editing
      and deleting need the tenant's admin
    - Built-in and bundle surfaces are read-only here (a bundle's follow
      its install)
"""

from __future__ import annotations

import asyncio
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
import structlog

from ..shared.auth import (
    get_authenticated_principal,
    is_tenant_admin,
    require_tenant_access,
    require_tenant_admin,
)
from ..shared.scope import ManageAppScope, get_manage_app_scope
from ....core.surfaces import (
    SurfaceConflictError,
    SurfaceNotFoundError,
    SurfaceReadOnlyError,
    SurfaceRecord,
    SurfaceRegistry,
    SurfaceRegistryError,
    SurfaceValidationError,
)
from ....core.types import Principal

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/surfaces", tags=["surfaces"])


def _registry(tenant_id: str) -> SurfaceRegistry:
    return SurfaceRegistry(tenant_id)


class SurfaceCreateRequest(BaseModel):
    """Create a surface in the catalog."""

    id: str = Field(
        ...,
        description=(
            "Stable surface id slug (lowercase; letters, digits, underscores, "
            "hyphens; 2-63 chars). Not a built-in's id; no dot (a dotted id is a bundle's)"
        ),
        json_schema_extra={"example": "partner_portal"},
    )
    display_name: Optional[str] = Field(
        None,
        description="Human-readable name (defaults to id)",
        json_schema_extra={"example": "Partner Portal"},
    )
    description: Optional[str] = Field(
        None,
        description="Optional description",
        json_schema_extra={"example": "Partner-facing chat channel"},
    )


class SurfaceUpdateRequest(BaseModel):
    """Update mutable surface fields."""

    display_name: Optional[str] = Field(
        None,
        description="Human-readable name",
        json_schema_extra={"example": "Partner Portal"},
    )
    description: Optional[str] = Field(
        None,
        description="Optional description",
        json_schema_extra={"example": "Updated description"},
    )


class SurfaceResponse(BaseModel):
    """Surface catalog entry."""

    id: str = Field(..., description="Surface id", json_schema_extra={"example": "demo_chat"})
    display_name: str = Field(
        ...,
        description="Human-readable name",
        json_schema_extra={"example": "Demo Chat"},
    )
    description: Optional[str] = Field(
        None,
        description="Optional description",
        json_schema_extra={"example": "Chat Explorer default surface"},
    )
    builtin: bool = Field(
        ...,
        description="True for the built-in surfaces every tenant has; they cannot be changed",
        json_schema_extra={"example": True},
    )
    source: str = Field(
        ...,
        description="Where the surface comes from: builtin, tenant (its admin created it) or bundle:<id>",
        json_schema_extra={"example": "tenant"},
    )
    bundle_id: Optional[str] = Field(
        None,
        description="The bundle that declares it, for a bundle's surface (changed only by its install)",
        json_schema_extra={"example": "cursor"},
    )
    created_at: str = Field(
        ...,
        description="ISO creation timestamp",
        json_schema_extra={"example": "2026-08-07T12:00:00+00:00"},
    )
    updated_at: str = Field(
        ...,
        description="ISO update timestamp",
        json_schema_extra={"example": "2026-08-07T12:00:00+00:00"},
    )
    created_by: Optional[str] = Field(
        None,
        description="Principal, bundle install or system that created the entry",
        json_schema_extra={"example": "system"},
    )


class SurfaceListResponse(BaseModel):
    """List of surfaces."""

    surfaces: List[SurfaceResponse] = Field(
        default_factory=list,
        description="Catalog entries sorted by id",
    )
    total: int = Field(
        ...,
        description="Number of surfaces returned",
        json_schema_extra={"example": 4},
    )
    tenant_id: str = Field(..., description="The tenant whose catalog this is", json_schema_extra={"example": "acme"})
    can_manage: bool = Field(
        ...,
        description="True when the caller may create, update and delete the tenant's own surfaces",
    )


def _surface_response(record: SurfaceRecord) -> SurfaceResponse:
    return SurfaceResponse(**record.to_dict())


def _http_from_registry(exc: Exception) -> HTTPException:
    if isinstance(exc, SurfaceNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, SurfaceConflictError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, (SurfaceValidationError, SurfaceReadOnlyError)):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if isinstance(exc, SurfaceRegistryError):
        return HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Surface catalog error: {exc}",
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=f"Surface catalog error: {exc}",
    )


@router.get(
    "",
    summary="List surfaces",
    description="List the tenant's conversation surfaces: the built-ins, its own and its bundles'.",
    response_model=SurfaceListResponse,
    responses={
        200: {"description": "Surface catalog list"},
        401: {"description": "Authentication required"},
    },
)
async def list_surfaces(
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> SurfaceListResponse:
    """Return every surface in the tenant's catalog."""
    tenant_id = require_tenant_access(principal, scope.tenant_id)
    try:
        records = await asyncio.to_thread(lambda: _registry(tenant_id).list_surfaces())
    except Exception as e:
        logger.error("surface_list_failed", error=str(e), exc_info=True)
        raise _http_from_registry(e) from e
    return SurfaceListResponse(
        surfaces=[_surface_response(r) for r in records],
        total=len(records),
        tenant_id=tenant_id,
        can_manage=is_tenant_admin(principal, tenant_id),
    )


@router.post(
    "",
    summary="Create surface",
    description="Add a surface to the tenant's catalog (tenant admin).",
    response_model=SurfaceResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Surface created"},
        400: {"description": "Invalid surface id"},
        403: {"description": "Tenant admin required"},
        409: {"description": "Surface already exists"},
    },
)
async def create_surface(
    body: SurfaceCreateRequest,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> SurfaceResponse:
    """Create one of the tenant's own surfaces (a chat request never adds one)."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    try:
        record = await asyncio.to_thread(
            lambda: _registry(tenant_id).create(
                surface_id=body.id,
                display_name=body.display_name,
                description=body.description,
                created_by=str(principal.id),
            )
        )
    except Exception as e:
        logger.error("surface_create_failed", error=str(e), exc_info=True)
        raise _http_from_registry(e) from e
    return _surface_response(record)


@router.get(
    "/{surface_id}",
    summary="Get surface",
    description="Get one surface in the tenant's catalog.",
    response_model=SurfaceResponse,
    responses={
        200: {"description": "Surface found"},
        404: {"description": "Surface not found"},
    },
)
async def get_surface(
    surface_id: str,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> SurfaceResponse:
    """Return one surface by id."""
    tenant_id = require_tenant_access(principal, scope.tenant_id)
    try:
        record = await asyncio.to_thread(lambda: _registry(tenant_id).get(surface_id))
    except Exception as e:
        raise _http_from_registry(e) from e
    return _surface_response(record)


@router.patch(
    "/{surface_id}",
    summary="Update surface",
    description="Update one of the tenant's own surfaces' display name and description (tenant admin).",
    response_model=SurfaceResponse,
    responses={
        200: {"description": "Surface updated"},
        400: {"description": "A built-in or a bundle's surface"},
        403: {"description": "Tenant admin required"},
        404: {"description": "Surface not found"},
    },
)
async def update_surface(
    surface_id: str,
    body: SurfaceUpdateRequest,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> SurfaceResponse:
    """Update one of the tenant's own surfaces."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    try:
        record = await asyncio.to_thread(
            lambda: _registry(tenant_id).update(
                surface_id,
                display_name=body.display_name,
                description=body.description,
                actor=str(principal.id),
            )
        )
    except Exception as e:
        raise _http_from_registry(e) from e
    return _surface_response(record)


@router.delete(
    "/{surface_id}",
    summary="Delete surface",
    description="Delete one of the tenant's own surfaces (tenant admin).",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        204: {"description": "Surface deleted"},
        400: {"description": "A built-in or a bundle's surface"},
        403: {"description": "Tenant admin required"},
        404: {"description": "Surface not found"},
    },
)
async def delete_surface(
    surface_id: str,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> Response:
    """Delete one of the tenant's own surfaces (built-in and bundle surfaces are refused)."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    try:
        await asyncio.to_thread(lambda: _registry(tenant_id).delete(surface_id, actor=str(principal.id)))
    except Exception as e:
        raise _http_from_registry(e) from e
    return Response(status_code=status.HTTP_204_NO_CONTENT)
