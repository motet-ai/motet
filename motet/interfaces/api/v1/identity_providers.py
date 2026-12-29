"""
Motet - Identity Providers API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    REST API for the identity providers an organization trusts. A provider
    is another sign-in (the organization's own application, or the service
    it signs its customers in with) whose tokens Motet accepts for that
    organization: a person who presents one works in the provider's one
    project, on its surfaces, with the ``limited`` role.

    The organization's admin lists, adds, changes, disables and deletes
    providers here. Each change is one row in the organization's Audit.
    The admin also lists the people a provider has signed in, a page at a
    time, most recently seen first.

Dependencies:
    - fastapi: Router and HTTP exceptions
    - motet.core.security.identity_provider_admin: the changes and their checks
    - motet.core.security.identity_providers: the record
    - motet.core.security.principal_directory: the people a provider signed in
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
    - A provider's people are the principals the API has authenticated with
      its tokens; someone the provider has issued a token to who has not
      called Motet is not among them. A deleted provider's people stay
      listed under its id
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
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
    PROVIDER_ID_PATTERN,
    get_identity_provider_record,
)
from ....core.security.principal_directory import MAX_PROVIDER_PEOPLE_PAGE, PrincipalEntry, get_principal_directory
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


class ProviderPerson(BaseModel):
    """One person an identity provider signed in."""

    principal_id: str = Field(..., description="Their id in Motet: idp:{provider_id}:{the token's sub}",
                              json_schema_extra={"example": "idp:portal:user-8841"})
    display_name: str = Field(default="", description="Their name, from the provider's name claim; empty when none is kept",
                              json_schema_extra={"example": "Ada Lovelace"})
    first_seen_at: Optional[str] = Field(None, description="When they first called Motet (ISO 8601)",
                                         json_schema_extra={"example": "2026-12-07T12:00:00+00:00"})
    last_seen_at: Optional[str] = Field(None, description="When they last called Motet (ISO 8601), to within 5 minutes",
                                        json_schema_extra={"example": "2026-12-28T09:30:00+00:00"})


class ProviderPeopleResponse(BaseModel):
    """A page of the people an identity provider signed in, most recently seen first."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    provider_id: str = Field(..., description="The provider", json_schema_extra={"example": "portal"})
    people: List[ProviderPerson] = Field(default_factory=list, description="This page's people")
    total: int = Field(..., description="How many people the provider has signed in",
                       json_schema_extra={"example": 1284})
    next_cursor: Optional[str] = Field(
        None, description="Pass as cursor to read the next page; absent on the last page",
        json_schema_extra={"example": "MjAyNi0xMi0yOFQwOTozMDowMCswMDowMAppZHA6cG9ydGFsOnVzZXItODg0MQ"})


def _cursor(entry: PrincipalEntry) -> Optional[str]:
    """The opaque position after ``entry``: its last-seen time and id."""
    if entry.last_seen_at is None:
        return None
    raw = f"{entry.last_seen_at.isoformat()}\n{entry.principal_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _position(cursor: Optional[str]) -> Optional[Tuple[datetime, str]]:
    """A cursor's (last seen, id), or 400 when it is not one this API gave."""
    if not cursor:
        return None
    try:
        seen, _, principal_id = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode().partition("\n")
        if not principal_id:
            raise ValueError("no id")
        return datetime.fromisoformat(seen), principal_id
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="cursor is not one this API returned") from exc


def _person(entry: PrincipalEntry) -> ProviderPerson:
    return ProviderPerson(
        principal_id=entry.principal_id, display_name=entry.display_name,
        first_seen_at=entry.first_seen_at.isoformat() if entry.first_seen_at else None,
        last_seen_at=entry.last_seen_at.isoformat() if entry.last_seen_at else None)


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


@router.get(
    "/{provider_id}/people",
    summary="List the people an identity provider signed in",
    description=(
        "The people who have called Motet with this provider's tokens, most recently seen first, a page "
        "at a time (organization admin). A person the provider has issued a token to who has not called "
        "Motet is not listed."
    ),
    response_model=ProviderPeopleResponse,
    responses={
        200: {"description": "A page of the provider's people"},
        400: {"description": "The provider id or the cursor is malformed"},
        401: {"description": "Authentication required"},
        403: {"description": "Organization admin required"},
        503: {"description": "The people directory is unavailable"},
    },
)
async def list_provider_people(
    provider_id: str,
    limit: int = Query(50, ge=1, le=MAX_PROVIDER_PEOPLE_PAGE, description="People per page",
                       json_schema_extra={"example": 50}),
    cursor: Optional[str] = Query(None, description="The next_cursor of the previous page",
                                  json_schema_extra={"example": None}),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> ProviderPeopleResponse:
    """Return one page of the people a provider signed in, and how many there are in all."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    if not PROVIDER_ID_PATTERN.fullmatch(provider_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="provider_id is 1 to 40 characters of a-z, 0-9 and '-'")
    before = _position(cursor)

    def read() -> Tuple[List[PrincipalEntry], int]:
        directory = get_principal_directory()
        # One more than the page, to know whether another page follows.
        return (directory.provider_people(tenant_id, provider_id, limit=limit + 1, before=before),
                directory.provider_people_count(tenant_id, provider_id))

    try:
        entries, total = await asyncio.to_thread(read)
    except Exception as exc:
        logger.error("identity_provider_people_read_failed", tenant_id=tenant_id, provider_id=provider_id,
                     error=str(exc), error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="The provider's people could not be read") from exc
    page = entries[:limit]
    return ProviderPeopleResponse(
        tenant_id=tenant_id, provider_id=provider_id, people=[_person(e) for e in page], total=total,
        next_cursor=_cursor(page[-1]) if len(entries) > limit and page else None)
