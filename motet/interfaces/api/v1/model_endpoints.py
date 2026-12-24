"""
Motet - Model Endpoints API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    An organization's model endpoints: the servers of its own it calls models
    on, over Chat Completions or Responses. Its admin adds, changes and
    removes them, and sees the platform's. A sign-in is stored in the vault
    and never returned. A platform admin names another organization with
    ``tenant_id``.

Dependencies:
    - fastapi: router, auth dependency
    - motet.core.models.endpoint_store: the rules an endpoint is stored under

Usage:
    PUT /api/v1/model-endpoints/acme-gpu
    {"base_url": "https://llm.acme.example/v1", "sign_in": {"api_key": "sk-..."},
     "models": [{"name": "qwen3", "context_window_tokens": 32768}]}

Notes:
    - A change that leaves out ``sign_in`` keeps the stored one, unless the
      address changes: a sign-in is never sent somewhere it was not given for.
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Coroutine, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from motet.core.distributed.tenant_keys import normalize_tenant_id
from motet.core.models.endpoints import EndpointModel, EndpointProtocol, EndpointSignIn, ModelEndpoint
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal, require_tenant_admin



class _NoEchoRoute(APIRoute):
    """A body that does not validate is answered with what is wrong, never with what was sent: it holds a sign-in."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def answer(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                raise HTTPException(status_code=422, detail="; ".join(
                    f"{'.'.join(str(part) for part in error['loc'][1:])}: {error['msg']}" for error in exc.errors()
                )) from None

        return answer


router = APIRouter(prefix="/api/v1/model-endpoints", tags=["model-endpoints"], route_class=_NoEchoRoute)


class SignInSummary(BaseModel):
    """What a stored sign-in holds, without its secrets."""

    api_key_last_four: Optional[str] = Field(None, description="The API key's last four characters, when one is stored",
                                             json_schema_extra={"example": "f3a9"})
    username: Optional[str] = Field(None, description="The username, when the sign-in is a username and password",
                                    json_schema_extra={"example": "motet"})
    header_names: List[str] = Field(default_factory=list, description="The secret headers' names",
                                    json_schema_extra={"example": ["x-gateway-key"]})


class OwnEndpoint(BaseModel):
    """One of the organization's endpoints."""

    name: str = Field(..., description="The provider name its models are picked by",
                      json_schema_extra={"example": "acme-gpu"})
    base_url: str = Field(..., description="The server's base address",
                          json_schema_extra={"example": "https://llm.acme.example/v1"})
    protocol: EndpointProtocol = Field(..., description="chat_completions or responses")
    sign_in: SignInSummary = Field(..., description="What a call signs in with")
    models: List[EndpointModel] = Field(..., description="The models it serves")
    not_used_reason: Optional[str] = Field(None, description="Why its models are not offered; null when they are",
                                           json_schema_extra={"example": None})


class PlatformEndpoint(BaseModel):
    """One of the platform's endpoints that the organization may use."""

    name: str = Field(..., description="The provider name its models are picked by",
                      json_schema_extra={"example": "gpu"})
    models: List[EndpointModel] = Field(..., description="The models it serves")


class ModelEndpointsResponse(BaseModel):
    """An organization's model endpoints and the platform's."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    own_endpoints_allowed: bool = Field(..., description="Whether the provider policy lets it use endpoints of its own")
    endpoints: List[OwnEndpoint] = Field(default_factory=list, description="The organization's endpoints")
    platform_endpoints: List[PlatformEndpoint] = Field(default_factory=list,
                                                       description="The platform's, as far as the organization may use them")


class SaveEndpointRequest(BaseModel):
    """An endpoint to add or change."""

    model_config = ConfigDict(extra="forbid")

    base_url: str = Field(..., description="The server's base address: https, on the public internet",
                          json_schema_extra={"example": "https://llm.acme.example/v1"})
    protocol: EndpointProtocol = Field(EndpointProtocol.CHAT_COMPLETIONS, description="chat_completions or responses")
    sign_in: Optional[EndpointSignIn] = Field(
        None, description="What a call signs in with; {} for nothing. Left out, the stored sign-in is kept")
    models: List[EndpointModel] = Field(..., min_length=1, description="The models it serves")


_RESPONSES: Dict[int | str, Dict[str, Any]] = {
    401: {"description": "Missing or invalid token"},
    403: {"description": "Not the tenant's admin (tenant-admin), or another tenant named by a tenant's admin"},
}
_TENANT = Query(None, description="The organization; a platform admin may name any")


def _scope(principal: Principal, tenant_id: Optional[str]) -> str:
    return require_tenant_admin(principal, normalize_tenant_id(tenant_id) or None)


def _vault() -> Any:
    from .vault import get_vault_service

    return get_vault_service()


def _summary(sign_in: EndpointSignIn) -> SignInSummary:
    return SignInSummary(api_key_last_four=sign_in.api_key[-4:] if sign_in.api_key else None,
                         username=sign_in.username, header_names=sorted(sign_in.headers))


def _overview(tenant_id: str) -> ModelEndpointsResponse:
    from motet.core.models import endpoint_store
    from motet.core.models.provider_policy import effective_policy

    policy = effective_policy(tenant_id)
    platform = endpoint_store.operator_endpoints().endpoints
    taken = {endpoint.name for endpoint in platform}
    endpoint_store.forget_cached_endpoints()
    own = []
    for endpoint in endpoint_store.organization_endpoints(tenant_id, vault_client=_vault()):
        reason = None
        if not policy.own_endpoints:
            reason = "The platform's provider policy does not let this organization use its own endpoints."
        elif endpoint.name in taken:
            reason = (f"The platform has an endpoint named {endpoint.name!r}, which is the one used. "
                      "Save this one under another name.")
        own.append(OwnEndpoint(name=endpoint.name, base_url=endpoint.base_url, protocol=endpoint.protocol,
                               sign_in=_summary(endpoint.sign_in), models=list(endpoint.models),
                               not_used_reason=reason))
    return ModelEndpointsResponse(
        tenant_id=tenant_id, own_endpoints_allowed=policy.own_endpoints, endpoints=own,
        platform_endpoints=[PlatformEndpoint(name=e.name, models=list(e.models))
                            for e in platform if policy.allows(e.name)],
    )


@router.get("", response_model=ModelEndpointsResponse,
            responses={200: {"description": "The organization's and the platform's endpoints"}, **_RESPONSES})
async def list_model_endpoints(
    tenant_id: Optional[str] = _TENANT,
    principal: Principal = Depends(get_authenticated_principal),
) -> ModelEndpointsResponse:
    """The organization's model endpoints, whether each is used, and the platform's it may use."""
    return await asyncio.to_thread(_overview, _scope(principal, tenant_id))


@router.put("/{name}", response_model=ModelEndpointsResponse,
            responses={200: {"description": "Saved; every endpoint after"},
                       400: {"description": "The endpoint cannot be stored, and why"}, **_RESPONSES})
async def save_model_endpoint(
    name: str,
    body: SaveEndpointRequest,
    tenant_id: Optional[str] = _TENANT,
    principal: Principal = Depends(get_authenticated_principal),
) -> ModelEndpointsResponse:
    """Add or replace one of the organization's endpoints."""
    from motet.core.models.endpoint_store import save_organization_endpoint

    scope = _scope(principal, tenant_id)
    try:
        endpoint = ModelEndpoint(name=name, base_url=body.base_url, protocol=body.protocol,
                                 sign_in=body.sign_in or EndpointSignIn(), models=list(body.models))
        await asyncio.to_thread(save_organization_endpoint, scope, endpoint,
                                keep_sign_in=body.sign_in is None and await asyncio.to_thread(_stored, scope, name),
                                vault=_vault(), actor=principal.id)
    except ValidationError as exc:
        # Messages only: the errors' inputs hold the sign-in.
        raise HTTPException(status_code=400, detail="; ".join(e["msg"] for e in exc.errors())) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return await asyncio.to_thread(_overview, scope)


def _stored(tenant_id: str, name: str) -> bool:
    from motet.core.models import endpoint_store

    endpoint_store.forget_cached_endpoints()
    return any(e.name == name for e in endpoint_store.organization_endpoints(tenant_id, vault_client=_vault()))


@router.delete("/{name}", response_model=ModelEndpointsResponse,
               responses={200: {"description": "Removed; every endpoint after"},
                          404: {"description": "The organization has no endpoint by that name"}, **_RESPONSES})
async def remove_model_endpoint(
    name: str,
    tenant_id: Optional[str] = _TENANT,
    principal: Principal = Depends(get_authenticated_principal),
) -> ModelEndpointsResponse:
    """Remove one of the organization's endpoints and its sign-in."""
    from motet.core.models.endpoint_store import remove_organization_endpoint

    scope = _scope(principal, tenant_id)
    if not await asyncio.to_thread(remove_organization_endpoint, scope, name, vault=_vault(), actor=principal.id):
        raise HTTPException(status_code=404, detail=f"This organization has no model endpoint named {name!r}.")
    return await asyncio.to_thread(_overview, scope)
