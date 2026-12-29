"""
Motet - Service Accounts API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Service Accounts API for the Motet distributed framework.
    Provides REST API endpoints for creating, listing, and revoking service account tokens.
    Service accounts are long-lived tokens for CLI/automation use cases, including
    OpenAI-compatible facade policy (mode, allowlist, force_thinking).

Dependencies:
    - fastapi: Web framework for REST API
    - motet.core.security.service_accounts: ServiceAccountManager
    - motet.core.distributed.redis_manager: Redis client

Usage:
    from motet.interfaces.api.v1.service_accounts import router
    
    # Include in FastAPI app
    app.include_router(router)

Notes:
    - Service accounts are stored in the catalog record (not in vault)
    - Each account has one scope: ``deploy`` (the default) reaches only the
      deploy routes and ``/api/v1/identity/me``; ``api`` reaches every route
      its roles allow; ``cost`` only the cost reads and ``erase`` only the
      route that deletes all of a person's data (an ``erase`` account must
      carry ``tenant-admin``, 400 otherwise). A token lives
      ``expires_days`` (90 by default, 1 to 365)
    - A token (``sa_*``) is returned once, by create. Listings, logs and
      the ``id`` field carry its reference (``sah_*``), which cannot
      authenticate; revoke accepts either.
    - Create, list and revoke need ``require_tenant_admin`` for the
      account's tenant: a platform admin (``motet-admin`` in ``operator``)
      in any tenant, a tenant admin (``tenant-admin``) in its own. Anyone
      else gets 403.
    - Roles: reserved names (``admin``, ``operator``, ``motet_admin``) are
      refused for everyone; ``motet-admin`` only on an account of the
      ``operator`` tenant, by a platform admin; a tenant admin grants only
      roles it holds.
    - tenant_id / project_id on create are names, not permission. List
      without tenant_id covers every tenant for a platform admin and the
      caller's own tenant for a tenant admin; revoke checks the token's
      tenant.
"""

from motet.core.distributed.tenant_keys import normalize_tenant_id
from typing import Any, Dict, List, Literal, Optional
from fastapi import APIRouter, HTTPException, Depends, Query, status
from pydantic import BaseModel, Field
import structlog

from ....core.security.platform_roles import RESERVED_ROLE_NAMES
from ..shared.auth import (
    PLATFORM_ADMIN_ROLE,
    get_current_principal,
    is_platform_admin,
    require_project_access,
    require_platform_admin,
    require_tenant_admin,
)
from ....core.security.platform_roles import is_operator_tenant
from ....core.types import Principal
from ....core.distributed.redis_manager import get_sync_redis_client
from ....core.security.service_accounts import ServiceAccountManager, token_ref

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/service-accounts", tags=["service-accounts"])


def get_service_account_manager() -> ServiceAccountManager:
    """Get ServiceAccountManager instance."""
    redis_client = get_sync_redis_client("service_accounts")
    return ServiceAccountManager(redis_client)


def _require_grantable(principal: Principal, roles: List[str], tenant_id: str) -> None:
    """403 unless the caller may put every role on an account of ``tenant_id``."""
    reserved = sorted(set(roles) & RESERVED_ROLE_NAMES)
    if reserved:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Cannot grant {reserved}: reserved role names grant nothing",
        )
    if PLATFORM_ADMIN_ROLE in roles and not (is_operator_tenant(tenant_id) and is_platform_admin(principal)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"Cannot grant '{PLATFORM_ADMIN_ROLE}': a platform admin grants it, "
                "on an account of the 'operator' tenant only"
            ),
        )
    if is_platform_admin(principal):
        return
    refused = sorted({r for r in roles if r not in set(principal.roles or [])})
    if refused:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Cannot grant {refused}: a tenant admin grants only roles it holds",
        )


class CreateServiceAccountRequest(BaseModel):
    """Request model for creating a service account."""
    name: str = Field(..., description="Service account name", json_schema_extra={"example": "ci-pipeline"})
    tenant_id: Optional[str] = Field(
        None,
        description=(
            "Tenant ID. Omitted uses the authenticated principal's tenant. "
            "A different tenant requires a platform admin; otherwise 403."
        ),
        json_schema_extra={"example": "acme-corp"},
    )
    project_id: Optional[str] = Field(
        None,
        description=(
            "The project inside the organization the account works in; a request with the "
            "account's token runs only there. Omitted uses the request's project. It must be "
            "an active project of the tenant; otherwise 404 project_not_found."
        ),
        json_schema_extra={"example": "default"},
    )
    roles: List[str] = Field(
        default_factory=list,
        description=(
            "Roles the account carries. A tenant admin grants only roles it holds; motet-admin only on an "
            "operator-tenant account, by a platform admin; admin, operator and motet_admin never (403). "
            "Empty is an ordinary tenant member."
        ),
        json_schema_extra={"example": ["ci"]},
    )
    scope: Literal["deploy", "api", "cost", "erase"] = Field(
        default="deploy",
        description=(
            "What the token reaches: deploy (only the deploy routes and identity/me, what `motet deploy` "
            "needs; the default), api (every route its roles allow, chat included), cost (only the cost "
            "reads, GET under /api/v1/cost) or erase (only POST /api/v1/privacy/people/{id}/delete-all; the "
            "account needs the tenant-admin role, which that route requires, or the request is refused 400)."
        ),
        json_schema_extra={"example": "deploy"},
    )
    expires_days: int = Field(
        default=90, ge=1, le=365,
        description="Lifetime in days: 90 by default, 365 at most.",
        json_schema_extra={"example": 90},
    )
    facade_mode: Optional[str] = Field(
        None,
        description=(
            "OpenAI-compatible facade mode bound to this token: passthrough, hosted_tools, "
            "or agent. Omit to use the configured default."
        ),
        json_schema_extra={"example": "passthrough"},
    )
    allowed_models: List[str] = Field(
        default_factory=list,
        description=(
            "OpenAI-compatible facade model allowlist as 'provider/model' ids. Empty falls back "
            "to the configured default, which denies all models unless set."
        ),
        json_schema_extra={"example": ["openai/gpt-4o-mini", "anthropic/claude-sonnet-4"]},
    )
    force_thinking: Optional[bool] = Field(
        None,
        description=(
            "When true, enable Motet thinking for CAP_REASONING models even without client "
            "reasoning opt-in. Omit to use MOTET_OPENAI_COMPAT_FORCE_THINKING."
        ),
        json_schema_extra={"example": True},
    )
    force_thinking_effort: Optional[str] = Field(
        None,
        description=(
            "Default reasoning effort when force_thinking applies and the client omits effort. "
            "Omit to use MOTET_OPENAI_COMPAT_FORCE_THINKING_EFFORT."
        ),
        json_schema_extra={"example": "medium"},
    )
    agent_id: Optional[str] = Field(
        None,
        description=(
            "Default Motet agent id for facade agent mode when the client omits "
            "motet_agent_id (e.g. cursor.backend). Omit to use "
            "MOTET_OPENAI_COMPAT_DEFAULT_AGENT_ID."
        ),
        json_schema_extra={"example": "cursor.backend"},
    )


class CreateServiceAccountResponse(BaseModel):
    """Response model for service account creation."""
    token: str = Field(..., description="Service account token (save this - it won't be shown again)", json_schema_extra={"example": "sa_20251122_abc123_ci-pipeline"})
    id: str = Field(..., description="Token reference: names this token in listings and revoke; cannot authenticate", json_schema_extra={"example": "sah_51e4ed78638dd0bc080603dc47f3607a"})
    name: str = Field(..., description="Service account name", json_schema_extra={"example": "ci-pipeline"})
    principal_id: str = Field(..., description="Principal ID", json_schema_extra={"example": "service-account:ci-pipeline"})
    tenant_id: Optional[str] = Field(None, description="Tenant ID", json_schema_extra={"example": "acme-corp"})
    project_id: Optional[str] = Field(None, description="The project inside the organization the account works in", json_schema_extra={"example": "default"})
    roles: List[str] = Field(..., description="Roles the account carries", json_schema_extra={"example": ["ci"]})
    scope: str = Field(..., description="What the token reaches: deploy, api, cost or erase", json_schema_extra={"example": "deploy"})
    created_at: str = Field(..., description="Creation timestamp", json_schema_extra={"example": "2025-11-24T10:00:00Z"})
    expires_at: str = Field(..., description="Expiration timestamp", json_schema_extra={"example": "2026-02-22T10:00:00Z"})


class ServiceAccountInfo(BaseModel):
    """Service account information model."""
    id: str = Field(..., description="Token reference (not the token); pass it to revoke", json_schema_extra={"example": "sah_51e4ed78638dd0bc080603dc47f3607a"})
    name: str = Field(..., description="Service account name", json_schema_extra={"example": "ci-pipeline"})
    principal_id: str = Field(..., description="Principal ID", json_schema_extra={"example": "service-account:ci-pipeline"})
    tenant_id: Optional[str] = Field(None, description="Tenant ID", json_schema_extra={"example": "acme-corp"})
    project_id: Optional[str] = Field(None, description="The project inside the organization the account works in", json_schema_extra={"example": "default"})
    roles: List[str] = Field(..., description="Roles the account carries", json_schema_extra={"example": ["ci"]})
    scope: str = Field(..., description="What the token reaches: deploy, api, cost or erase", json_schema_extra={"example": "deploy"})
    created_at: str = Field(..., description="Creation timestamp", json_schema_extra={"example": "2025-11-24T10:00:00Z"})
    expires_at: str = Field(..., description="Expiration timestamp", json_schema_extra={"example": "2026-02-22T10:00:00Z"})
    last_used_at: Optional[str] = Field(None, description="Last usage timestamp", json_schema_extra={"example": "2025-11-24T12:00:00Z"})
    revoked_at: Optional[str] = Field(None, description="Revocation timestamp if revoked", json_schema_extra={"example": None})
    facade_mode: Optional[str] = Field(
        None,
        description="OpenAI-compatible facade mode bound to this token",
        json_schema_extra={"example": "passthrough"},
    )
    allowed_models: List[str] = Field(
        default_factory=list,
        description="OpenAI-compatible facade model allowlist",
        json_schema_extra={"example": ["openai/gpt-4o-mini"]},
    )
    force_thinking: Optional[bool] = Field(
        None,
        description="Facade force-thinking policy bound to this token",
        json_schema_extra={"example": True},
    )
    force_thinking_effort: Optional[str] = Field(
        None,
        description="Default effort when force_thinking applies",
        json_schema_extra={"example": "medium"},
    )
    agent_id: Optional[str] = Field(
        None,
        description="Default Motet agent id for facade agent mode",
        json_schema_extra={"example": "cursor.backend"},
    )


class ListServiceAccountsResponse(BaseModel):
    """Response model for listing service accounts."""
    service_accounts: List[ServiceAccountInfo] = Field(..., description="List of service accounts")


@router.post(
    "",
    summary="Create service account",
    description=(
        "Create a service account token for automation/CLI use. Needs tenant-admin of the account's "
        "tenant (roles it holds) or the platform role (any tenant)."
    ),
    response_model=CreateServiceAccountResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Service account created successfully"},
        400: {"description": "Invalid request"},
        401: {"description": "Authentication required"},
        403: {"description": "Not an admin, a foreign tenant_id or project_id, or a role the caller may not grant"},
        500: {"description": "Internal server error"}
    }
)
async def create_service_account(
    request: CreateServiceAccountRequest,
    principal: Principal = Depends(get_current_principal)
) -> CreateServiceAccountResponse:
    """
    Create a new service account token.
    
    Service accounts are long-lived tokens for CLI/automation use cases.
    They are self-managed in Redis and do not require an external identity provider.
    
    A platform admin creates accounts in any tenant; motet-admin goes only
    on an operator-tenant account. A tenant admin creates them in its own
    tenant with roles it holds. Reserved role names are refused. Anyone
    else gets 403.

    **Important:** The token is only returned once. Save it securely.
    
    Args:
        request: Service account creation request
        principal: Authenticated principal (from JWT or service account)
        
    Returns:
        Service account token and metadata
        
    Raises:
        HTTPException: If creation fails
    """
    try:
        tenant_id = require_tenant_admin(principal, request.tenant_id)
        _require_grantable(principal, request.roles, tenant_id)
        if request.scope == "erase" and "tenant-admin" not in request.roles:
            # A scope narrows what the roles allow and grants nothing: without the role the token could call nothing.
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="An erase account needs the tenant-admin role: deleting a person's data is an admin's act, "
                       "and the scope limits the account to it",
            )
        sa_manager = get_service_account_manager()
        project_id = require_project_access(principal, request.project_id, tenant_id=tenant_id)
        
        if request.facade_mode:
            from ....core.security.facade_policy import FACADE_MODE_VALUES

            if request.facade_mode not in FACADE_MODE_VALUES:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"facade_mode must be one of {sorted(FACADE_MODE_VALUES)}",
                )

        token = sa_manager.create_service_account(
            name=request.name,
            tenant_id=tenant_id,
            project_id=project_id,
            roles=request.roles,
            created_by=principal.id,
            scope=request.scope,
            expires_days=request.expires_days,
            facade_mode=request.facade_mode,
            allowed_models=request.allowed_models,
            force_thinking=request.force_thinking,
            force_thinking_effort=request.force_thinking_effort,
            agent_id=request.agent_id,
        )
        
        # Retrieve the created token to get full metadata. A create that cannot be read back is
        # undone: the caller gets no token, so its row must not stay live in the record.
        try:
            token_meta = sa_manager.verify_service_account(token)
        except Exception:
            sa_manager.discard_created(token)
            raise
        if not token_meta:
            sa_manager.discard_created(token)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to retrieve created service account"
            )
        
        logger.info(
            "Service account created via API",
            token_ref=token_meta.id,
            name=request.name,
            tenant_id=tenant_id,
            project_id=project_id,
            roles=token_meta.roles,
            created_by=principal.id
        )
        
        return CreateServiceAccountResponse(
            token=token,
            id=token_meta.id,
            name=token_meta.name,
            principal_id=token_meta.principal_id,
            tenant_id=token_meta.tenant_id,
            project_id=token_meta.project_id,
            roles=token_meta.roles,
            scope=token_meta.scope,
            created_at=token_meta.created_at.isoformat(),
            expires_at=token_meta.expires_at.isoformat(),
        )
        
    except HTTPException:
        raise
    except ValueError as e:
        logger.warning("Invalid service account creation request", error=str(e), principal_id=principal.id)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )
    except Exception as e:
        logger.error("Failed to create service account", error=str(e), exc_info=True, principal_id=principal.id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create service account: {str(e)}"
        )


@router.get(
    "",
    summary="List service accounts",
    description=(
        "List active service accounts. A platform admin sees every tenant's unless tenant_id "
        "narrows it; a tenant admin sees its own tenant's. Anyone else gets 403."
    ),
    response_model=ListServiceAccountsResponse,
    responses={
        200: {"description": "Service accounts listed successfully"},
        401: {"description": "Authentication required"},
        403: {"description": "Not an admin, or a foreign tenant_id or project_id"},
        500: {"description": "Internal server error"}
    }
)
async def list_service_accounts(
    tenant_id: Optional[str] = Query(
        None,
        description=(
            "Only this tenant's accounts. Omitted: every tenant for a platform admin, "
            "the caller's own tenant for a tenant admin. A foreign tenant needs the platform role."
        ),
        json_schema_extra={"example": "acme"},
    ),
    project_id: Optional[str] = Query(
        None,
        description="Only accounts of this project. Omitted means every project.",
        json_schema_extra={"example": "default"},
    ),
    principal: Principal = Depends(get_current_principal)
) -> ListServiceAccountsResponse:
    """
    List active service accounts the caller administers.

    A platform admin sees every tenant's accounts, or one tenant's when
    ``tenant_id`` names it. A tenant admin sees every account of its own
    tenant, whoever created it. Anyone else gets 403.
    Only active (non-revoked, non-expired) accounts are returned.
    
    Args:
        tenant_id: Optional tenant ID filter (omitted is every tenant for a platform admin)
        project_id: Optional project filter inside the tenant (omitted is every project)
        principal: Authenticated principal (from JWT or service account)
        
    Returns:
        List of service accounts
        
    Raises:
        HTTPException: If listing fails
    """
    try:
        requested_tenant = normalize_tenant_id(tenant_id) or None
        if requested_tenant is None and is_platform_admin(principal):
            authorized_tenant: Optional[str] = None  # every tenant
        else:
            authorized_tenant = require_tenant_admin(principal, requested_tenant)
        sa_manager = get_service_account_manager()
        authorized_project = (project_id or "").strip() or None
        accounts = sa_manager.list_service_accounts(
            tenant_id=authorized_tenant, project_id=authorized_project
        )
        
        account_infos = [
            ServiceAccountInfo(
                id=acc.id,
                name=acc.name,
                principal_id=acc.principal_id,
                tenant_id=acc.tenant_id,
                project_id=acc.project_id,
                roles=acc.roles,
                scope=acc.scope,
                created_at=acc.created_at.isoformat(),
                expires_at=acc.expires_at.isoformat(),
                last_used_at=acc.last_used_at.isoformat() if acc.last_used_at else None,
                revoked_at=(
                    _ra.isoformat()
                    if (_ra := getattr(acc, "revoked_at", None)) is not None
                    else None
                ),
                facade_mode=getattr(acc, "facade_mode", None),
                allowed_models=list(getattr(acc, "allowed_models", None) or []),
                force_thinking=getattr(acc, "force_thinking", None),
                force_thinking_effort=getattr(acc, "force_thinking_effort", None),
                agent_id=getattr(acc, "agent_id", None),
            )
            for acc in accounts
        ]
        
        logger.debug(
            "Service accounts listed via API",
            count=len(account_infos),
            tenant_id=authorized_tenant,
            project_id=authorized_project,
            principal_id=principal.id
        )
        
        return ListServiceAccountsResponse(service_accounts=account_infos)
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to list service accounts", error=str(e), exc_info=True, principal_id=principal.id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to list service accounts: {str(e)}"
        )


@router.delete(
    "/{token_id}",
    summary="Revoke service account",
    description=(
        "Revoke a service account token. Needs tenant-admin of the account's tenant or the "
        "platform role."
    ),
    status_code=status.HTTP_200_OK,
    responses={
        200: {"description": "Service account revoked successfully"},
        401: {"description": "Authentication required"},
        403: {"description": "Not an admin, or the token belongs to another tenant"},
        404: {"description": "Service account not found"},
        500: {"description": "Internal server error"}
    }
)
async def revoke_service_account(
    token_id: str,
    principal: Principal = Depends(get_current_principal)
) -> Dict[str, Any]:
    """
    Revoke a service account token by its reference (``sah_*``, from the
    listing) or by the token itself.

    A tenant admin revokes any account of its own tenant; a platform admin
    revokes any account. Anyone else gets 403. Revoked tokens cannot be
    used for authentication.

    Args:
        token_id: Token reference (or the token) to revoke
        principal: Authenticated principal (from JWT or service account)
        
    Returns:
        Success message
        
    Raises:
        HTTPException: If revocation fails
    """
    try:
        sa_manager = get_service_account_manager()
        token_meta = sa_manager.get_service_account(token_id)
        if not token_meta:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Service account token not found",
            )
        if token_meta.tenant_id:
            require_tenant_admin(principal, token_meta.tenant_id)
        else:
            require_platform_admin(principal, detail="Revoking an account without a tenant needs the platform role")
        success = sa_manager.revoke_service_account(token_meta.id)

        if not success:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Service account token not found",
            )

        logger.info(
            "Service account revoked via API",
            token_ref=token_meta.id,
            principal_id=principal.id
        )

        return {"status": "success", "message": f"Service account token '{token_meta.id}' revoked successfully"}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to revoke service account", error=str(e), exc_info=True, principal_id=principal.id,
                     token_ref=token_id if token_id.startswith("sah_") else token_ref(token_id))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to revoke service account: {str(e)}"
        )

