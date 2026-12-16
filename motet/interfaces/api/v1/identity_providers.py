"""
Motet - Identity Providers API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    REST API for the identity providers an organization trusts. A provider
    is another sign-in (the organization's own application, or the service
    it signs its customers in with) whose tokens Motet accepts for that
    organization: a person who presents one works in the provider's one
    project, on its surfaces, with the ``limited`` role.

    The organization's admin lists, adds, changes, disables and deletes
    providers here. Each change is one row in the organization's Audit.

Dependencies:
    - fastapi: Router and HTTP exceptions
    - motet.core.security.identity_provider_admin: the changes and their checks
    - motet.core.security.identity_providers: the record
    - motet.interfaces.api.shared.auth: require_tenant_admin
    - motet.interfaces.api.shared.scope: the manage-app tenant selector (``tenant_id`` query)

Usage:
    from motet.interfaces.api.v1.identity_providers import router

Notes:
    - Every route needs the organization's admin; the tenant is the
      ``tenant_id`` query, or the caller's own
    - A provider is created with ``jwks_url``, with ``public_keys``, or
      with neither: then its key endpoint is read from the issuer's OpenID
      configuration
    - Deleting needs the provider disabled first
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from pydantic.config import JsonDict
import structlog

from ..shared.auth import get_authenticated_principal, require_tenant_admin
from ..shared.scope import ManageAppScope, get_manage_app_scope
from ....core.security.identity_provider_admin import (
    IdentityProviderNotFound,
    change_provider,
    create_provider,
    delete_provider,
)
from ....core.security.identity_providers import (
    IdentityProvider,
    IdentityProviderConflict,
    IdentityProviderInvalid,
    get_identity_provider_record,
)
from ....core.types import Principal

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/identity-providers", tags=["identity-providers"])

_KEY_EXAMPLE: JsonDict = {"kty": "OKP", "crv": "Ed25519", "kid": "2026-12", "x": "11qYAYKxCrfVS_7TyWQHOg7hcvPapiMlrwIaaPcHURo"}


class _ProviderFields(BaseModel):
    """The fields an admin sets on a provider."""

    issuer: Optional[str] = Field(
        None,
        description="The token's `iss` claim, compared exactly",
        json_schema_extra={"example": "https://login.acme.example"},
    )
    audiences: Optional[List[str]] = Field(
        None,
        description="The audiences accepted (1 to 5); a token must carry one of them",
        json_schema_extra={"example": ["acme-portal"]},
    )
    audience_claim: Optional[str] = Field(
        None,
        description="The claim that holds the audience: aud (the default), azp or client_id",
        json_schema_extra={"example": "aud"},
    )
    jwks_url: Optional[str] = Field(
        None,
        description=(
            "The https key endpoint (a JWKS document) on a public address. Give this, public_keys, "
            "or neither: with neither, the endpoint is read from the issuer's OpenID configuration"
        ),
        json_schema_extra={"example": "https://login.acme.example/.well-known/jwks.json"},
    )
    public_keys: Optional[List[Dict[str, Any]]] = Field(
        None,
        description=(
            "Up to 5 public keys as JWKs (RSA of 2048 bits or more, P-256 or Ed25519), for an "
            "application that signs its own tokens. Never a private key"
        ),
        json_schema_extra={"example": [_KEY_EXAMPLE]},
    )
    project_id: Optional[str] = Field(
        None,
        description="The one project this provider's people work in",
        json_schema_extra={"example": "support"},
    )
    surfaces: Optional[List[str]] = Field(
        None,
        description=(
            "The conversation surfaces its people may use (1 to 5). The first is the one a chat "
            "request gets when it names none; the agents they reach are the agents allowed on these"
        ),
        json_schema_extra={"example": ["partner_portal"]},
    )
    origins: Optional[List[str]] = Field(
        None,
        description=(
            "Up to 10 browser origins the application runs on (https, or http://localhost for "
            "development). A request that carries an Origin header must come from one of them"
        ),
        json_schema_extra={"example": ["https://portal.acme.example"]},
    )
    max_token_seconds: Optional[int] = Field(
        None,
        description="The longest token lifetime accepted, 60 to 86,400 seconds (3,600 when not given)",
        json_schema_extra={"example": 3600},
    )
    name_claim: Optional[str] = Field(
        None,
        description="The claim shown as the person's name (`name` when not given); `none` keeps no name",
        json_schema_extra={"example": "name"},
    )
    daily_limit_usd: Optional[float] = Field(
        None,
        description="What all of this provider's people together may spend in a day, in US dollars",
        json_schema_extra={"example": 25.0},
    )
    monthly_limit_usd: Optional[float] = Field(
        None,
        description="What all of this provider's people together may spend in a month, in US dollars",
        json_schema_extra={"example": 300.0},
    )


class IdentityProviderCreateRequest(_ProviderFields):
    """Add an identity provider to the organization."""

    provider_id: str = Field(
        ...,
        description="The provider's name in this organization: 1 to 40 characters of a-z, 0-9 and '-'",
        json_schema_extra={"example": "portal"},
    )


class IdentityProviderUpdateRequest(_ProviderFields):
    """Change a provider: only the fields given change."""

    disabled: Optional[bool] = Field(
        None,
        description="True stops accepting the provider's tokens; false accepts them again",
        json_schema_extra={"example": True},
    )


class IdentityProviderResponse(BaseModel):
    """One identity provider an organization trusts."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    provider_id: str = Field(..., description="The provider's name", json_schema_extra={"example": "portal"})
    issuer: str = Field(..., description="The `iss` its tokens carry",
                        json_schema_extra={"example": "https://login.acme.example"})
    audiences: List[str] = Field(..., description="The audiences accepted",
                                 json_schema_extra={"example": ["acme-portal"]})
    audience_claim: str = Field(..., description="The claim that holds the audience",
                                json_schema_extra={"example": "aud"})
    jwks_url: str = Field(..., description="The key endpoint, or empty when public_keys are stored",
                          json_schema_extra={"example": "https://login.acme.example/.well-known/jwks.json"})
    public_keys: List[Dict[str, Any]] = Field(..., description="The stored public keys, or empty",
                                              json_schema_extra={"example": []})
    project_id: str = Field(..., description="The project its people work in",
                            json_schema_extra={"example": "support"})
    surfaces: List[str] = Field(..., description="The surfaces its people may use",
                                json_schema_extra={"example": ["partner_portal"]})
    origins: List[str] = Field(..., description="The browser origins the application runs on",
                               json_schema_extra={"example": ["https://portal.acme.example"]})
    max_token_seconds: int = Field(..., description="The longest token lifetime accepted, in seconds",
                                   json_schema_extra={"example": 3600})
    name_claim: str = Field(..., description="The claim shown as the person's name",
                            json_schema_extra={"example": "name"})
    daily_limit_usd: Optional[float] = Field(None, description="The provider's daily spend limit, if any",
                                             json_schema_extra={"example": 25.0})
    monthly_limit_usd: Optional[float] = Field(None, description="The provider's monthly spend limit, if any",
                                               json_schema_extra={"example": 300.0})
    disabled_at: Optional[str] = Field(None, description="When it was disabled; absent while it is enabled",
                                       json_schema_extra={"example": None})
    created_by: str = Field(..., description="Who added it", json_schema_extra={"example": "user-1"})
    created_at: str = Field(..., description="ISO creation timestamp",
                            json_schema_extra={"example": "2026-12-07T12:00:00+00:00"})
    updated_at: str = Field(..., description="ISO update timestamp",
                            json_schema_extra={"example": "2026-12-07T12:00:00+00:00"})


class IdentityProviderListResponse(BaseModel):
    """An organization's identity providers."""

    providers: List[IdentityProviderResponse] = Field(default_factory=list, description="Providers sorted by id")
    total: int = Field(..., description="Number of providers returned", json_schema_extra={"example": 1})
    tenant_id: str = Field(..., description="The organization whose providers these are",
                           json_schema_extra={"example": "acme"})


def _response(provider: IdentityProvider) -> IdentityProviderResponse:
    return IdentityProviderResponse(**provider.to_dict())


def _given(body: BaseModel) -> Dict[str, Any]:
    """The fields the caller sent (a field left out changes nothing)."""
    return body.model_dump(exclude_unset=True)


async def _run(action: str, tenant_id: str, fn: Callable[[], Any]) -> Any:
    """Run a record call off the loop and turn its refusals into this API's statuses."""
    try:
        return await asyncio.to_thread(fn)
    except IdentityProviderNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such identity provider") from exc
    except IdentityProviderInvalid as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except IdentityProviderConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("identity_provider_request_failed", action=action, tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="The identity provider record is unavailable") from exc


@router.get(
    "",
    summary="List identity providers",
    description="List the identity providers the organization trusts, disabled ones included (organization admin).",
    response_model=IdentityProviderListResponse,
    responses={
        200: {"description": "The organization's providers"},
        401: {"description": "Authentication required"},
        403: {"description": "Organization admin required"},
    },
)
async def list_identity_providers(
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> IdentityProviderListResponse:
    """Return every identity provider of the organization."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    providers = await _run("list", tenant_id, lambda: get_identity_provider_record().providers(tenant_id))
    return IdentityProviderListResponse(providers=[_response(p) for p in providers], total=len(providers),
                                        tenant_id=tenant_id)


@router.post(
    "",
    summary="Add an identity provider",
    description=(
        "Trust another sign-in for this organization (organization admin). Its keys are read once "
        "before it is stored, so a provider whose keys cannot be read is refused."
    ),
    response_model=IdentityProviderResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Provider added"},
        400: {"description": "A field breaks a rule, or the provider's keys cannot be read"},
        403: {"description": "Organization admin required"},
        409: {"description": "The id or issuer is taken, or the organization has 10 providers"},
    },
)
async def create_identity_provider(
    body: IdentityProviderCreateRequest,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> IdentityProviderResponse:
    """Add one identity provider to the organization."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    provider = await _run("create", tenant_id,
                          lambda: create_provider(tenant_id, _given(body), actor=str(principal.id)))
    return _response(provider)


@router.patch(
    "/{provider_id}",
    summary="Change an identity provider",
    description=(
        "Change a provider's fields, or disable or enable it (organization admin). Only the fields "
        "given change; a disabled provider's tokens are refused within seconds."
    ),
    response_model=IdentityProviderResponse,
    responses={
        200: {"description": "Provider changed"},
        400: {"description": "A field breaks a rule, or the provider's keys cannot be read"},
        403: {"description": "Organization admin required"},
        404: {"description": "No such provider"},
        409: {"description": "Another provider has that issuer"},
    },
)
async def update_identity_provider(
    provider_id: str,
    body: IdentityProviderUpdateRequest,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> IdentityProviderResponse:
    """Change one identity provider of the organization."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    provider = await _run("change", tenant_id,
                          lambda: change_provider(tenant_id, provider_id, _given(body), actor=str(principal.id)))
    return _response(provider)


@router.delete(
    "/{provider_id}",
    summary="Delete an identity provider",
    description=(
        "Delete a disabled provider (organization admin). What its people made stays until the "
        "organization's admin deletes it per person."
    ),
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        204: {"description": "Provider deleted"},
        400: {"description": "The provider is still enabled"},
        403: {"description": "Organization admin required"},
        404: {"description": "No such provider"},
    },
)
async def delete_identity_provider(
    provider_id: str,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> Response:
    """Delete one disabled identity provider of the organization."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    await _run("delete", tenant_id, lambda: delete_provider(tenant_id, provider_id, actor=str(principal.id)))
    return Response(status_code=status.HTTP_204_NO_CONTENT)
