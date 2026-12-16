"""
Motet - Webhooks API: a tenant's webhook sources

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    A tenant admin registers the senders whose webhooks the tenant
    receives. Each source has a name, a kind (``github``, ``stripe``,
    ``generic``: whose signature scheme its requests carry), a project (an
    active project of the tenant, ``default`` unless named: the handlers
    that receive its deliveries run there) and a signing secret; its URL is ``POST /api/v1/events/{source}?tenant_id={tenant}``,
    and what it receives reaches the bundles' event handlers as
    ``webhook.{source}.{type}``.

    GET    /api/v1/webhooks                      the tenant's sources, their URLs and counters
    POST   /api/v1/webhooks                      register one ({name, kind, project_id?, description?, secret?})
    POST   /api/v1/webhooks/{name}/rotate        set a new signing secret ({secret?})
    PATCH  /api/v1/webhooks/{name}               enable or disable it ({"enabled": bool})
    DELETE /api/v1/webhooks/{name}               remove it and its secret

    A secret the platform generates is in the answer to the call that set
    it, and never again; a supplied one (Stripe issues its own) is never
    returned. The tenant is the Manage scope's; a tenant admin manages
    their own tenant's sources, a platform admin any tenant's.

Dependencies:
    - ....core.event_handlers.webhooks: records, secrets, receiving
    - ..shared.auth / ..shared.scope: the caller and the Manage scope

Usage:
    curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
        -d '{"name": "github", "kind": "github"}' "https://motet.example/api/v1/webhooks?tenant_id=acme"

Notes:
    - Consumers: Manage's Handlers page (Webhooks), ``motet webhooks``.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
import structlog

from ....core.event_handlers.webhooks import source_project
from ....core.types import Principal
from ..shared.auth import get_authenticated_principal, is_tenant_admin
from ..shared.scope import ManageAppScope, authorize_manage_app_scope, get_manage_app_scope

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/webhooks", tags=["webhooks"])



class WebhookSource(BaseModel):
    """A tenant's webhook source: who sends, how its requests are signed, where they go."""

    name: str = Field(..., description="The source's name, the middle segment of its event kinds",
                      json_schema_extra={"example": "github"})
    kind: str = Field(..., description="Its signature scheme: github, stripe or generic", json_schema_extra={"example": "github"})
    project_id: str = Field("default", description="The project its deliveries belong to, where the handlers that "
                                                   "receive them run", json_schema_extra={"example": "default"})
    description: str = Field("", description="What the source is for")
    enabled: bool = Field(True, description="A disabled source answers 404 to its sender")
    url: str = Field(..., description="Where the sender posts",
                     json_schema_extra={"example": "https://motet.example/api/v1/events/github?tenant_id=acme"})
    event_kinds: str = Field(..., description="The kinds its deliveries are appended as",
                             json_schema_extra={"example": "webhook.github.<type>"})
    created_at: Optional[float] = Field(None, description="When it was registered (epoch seconds)")
    created_by: str = Field("", description="Who registered it")
    secret_set_at: Optional[float] = Field(None, description="When its signing secret was last set (epoch seconds)")
    accepted: int = Field(0, description="Deliveries appended to the event stream")
    refused: int = Field(0, description="Requests refused (signature, size, rate)")
    duplicates: int = Field(0, description="Deliveries received again and dropped")
    last_received_at: Optional[float] = Field(None, description="When it last accepted a delivery (epoch seconds)")
    last_type: Optional[str] = Field(None, description="The last accepted delivery's event type")
    last_refusal: Optional[str] = Field(None, description="Why the last refused request was refused")


class WebhookSourceWithSecret(WebhookSource):
    """A source just registered or rotated; ``secret`` is present only when the platform generated it."""

    secret: Optional[str] = Field(None, description="The generated signing secret: shown once, never returned again")


class WebhookSourceList(BaseModel):
    """A tenant's webhook sources."""

    tenant_id: str = Field(..., description="The tenant", json_schema_extra={"example": "acme"})
    sources: List[WebhookSource] = Field(default_factory=list, description="Its sources, by name")


class CreateWebhookSource(BaseModel):
    """Register a webhook source."""

    name: str = Field(..., description="1 to 40 of a-z, 0-9 and -", json_schema_extra={"example": "github"})
    kind: str = Field(..., description="github, stripe or generic", json_schema_extra={"example": "github"})
    project_id: str = Field("default", description="An active project of the tenant: its deliveries' handlers run "
                                                   "there", json_schema_extra={"example": "default"})
    description: str = Field("", description="What the source is for", json_schema_extra={"example": "Org repos"})
    secret: Optional[str] = Field(None, description="The sender's signing secret (Stripe's whsec_...); generated when omitted")


class RotateWebhookSecret(BaseModel):
    """Set a new signing secret."""

    secret: Optional[str] = Field(None, description="The new secret; generated when omitted")


class EnableWebhookSource(BaseModel):
    """Enable or disable a source."""

    enabled: bool = Field(..., description="false: the source answers 404 to its sender", json_schema_extra={"example": False})


def _tenant(principal: Principal, scope: ManageAppScope) -> str:
    authorized = authorize_manage_app_scope(principal, scope)
    if not authorized.tenant_id:
        raise HTTPException(status_code=400, detail="Select a tenant: webhook sources belong to one tenant")
    if not is_tenant_admin(principal, authorized.tenant_id):
        raise HTTPException(status_code=403, detail="Webhook sources are for a tenant admin or a platform admin")
    return authorized.tenant_id


def _redis() -> Any:
    from ....core.distributed.redis_manager import get_sync_redis_client

    return get_sync_redis_client("webhooks")


def _base(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}"


def _view(request: Request, tenant_id: str, record: Dict[str, Any]) -> Dict[str, Any]:
    stats = record.get("stats") or {}

    def num(name: str) -> int:
        try:
            return int(float(stats.get(name) or 0))
        except (TypeError, ValueError):
            return 0

    def when(name: str) -> Optional[float]:
        try:
            return float(stats[name]) if stats.get(name) else None
        except (TypeError, ValueError):
            return None

    return {
        **{k: record.get(k) for k in ("name", "kind", "description", "created_at", "created_by", "secret_set_at")},
        "description": record.get("description") or "", "created_by": record.get("created_by") or "",
        "project_id": source_project(record),
        "enabled": bool(record.get("enabled", True)),
        "url": f"{_base(request)}/api/v1/events/{record['name']}?tenant_id={tenant_id}",
        "event_kinds": f"webhook.{record['name']}.<type>",
        "accepted": num("accepted"), "refused": num("refused"), "duplicates": num("duplicates"),
        "last_received_at": when("last_received_at"), "last_type": stats.get("last_type") or None,
        "last_refusal": stats.get("last_refusal") or None,
    }


async def _call(fn: Any, *args: Any, **kwargs: Any) -> Any:
    from ....core.event_handlers.webhooks import WebhookSourceError

    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except WebhookSourceError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from None


@router.get("", response_model=WebhookSourceList, summary="List a tenant's webhook sources",
            responses={200: {"description": "The sources"}, 403: {"description": "Not a tenant admin or platform admin"}})
async def list_webhook_sources(
    request: Request,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> WebhookSourceList:
    """The tenant's webhook sources with their URLs and counters (never their secrets)."""
    from ....core.event_handlers.webhooks import list_sources

    tenant_id = _tenant(principal, scope)
    records = await asyncio.to_thread(list_sources, _redis(), tenant_id)
    return WebhookSourceList(tenant_id=tenant_id, sources=[WebhookSource(**_view(request, tenant_id, r)) for r in records])


@router.post("", response_model=WebhookSourceWithSecret, summary="Register a webhook source",
             responses={200: {"description": "Registered; secret present when generated"},
                        400: {"description": "Bad name, kind or secret"},
                        404: {"description": "The tenant has no active project of that id"},
                        409: {"description": "The name is taken"}})
async def create_webhook_source(
    body: CreateWebhookSource,
    request: Request,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> WebhookSourceWithSecret:
    """Register a source in one of the tenant's projects; give the sender its URL and secret."""
    from ....core.event_handlers.webhooks import create_source
    from ..shared.projects import require_active_project

    tenant_id = _tenant(principal, scope)
    project_id = await asyncio.to_thread(require_active_project, tenant_id, body.project_id or "default")
    record, secret = await _call(create_source, _redis(), tenant_id, body.name, kind=body.kind,
                                 description=body.description, secret=body.secret or "", project_id=project_id,
                                 by=str(principal.id or ""))
    return WebhookSourceWithSecret(**_view(request, tenant_id, record), secret=secret)


@router.post("/{name}/rotate", response_model=WebhookSourceWithSecret, summary="Rotate a webhook source's secret",
             responses={200: {"description": "Rotated; secret present when generated"}, 404: {"description": "No such source"}})
async def rotate_webhook_secret(
    name: str,
    body: RotateWebhookSecret,
    request: Request,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> WebhookSourceWithSecret:
    """Set a new signing secret; the old one stops verifying at once."""
    from ....core.event_handlers.webhooks import rotate_secret

    tenant_id = _tenant(principal, scope)
    record, secret = await _call(rotate_secret, _redis(), tenant_id, name, secret=body.secret or "",
                                 by=str(principal.id or ""))
    return WebhookSourceWithSecret(**_view(request, tenant_id, record), secret=secret)


@router.patch("/{name}", response_model=WebhookSource, summary="Enable or disable a webhook source",
              responses={200: {"description": "The source"}, 404: {"description": "No such source"}})
async def enable_webhook_source(
    name: str,
    body: EnableWebhookSource,
    request: Request,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> WebhookSource:
    """A disabled source answers 404 to its sender; enabling it takes deliveries again."""
    from ....core.event_handlers.webhooks import set_enabled

    tenant_id = _tenant(principal, scope)
    record = await _call(set_enabled, _redis(), tenant_id, name, body.enabled, by=str(principal.id or ""))
    return WebhookSource(**_view(request, tenant_id, record))


@router.delete("/{name}", summary="Remove a webhook source",
               responses={200: {"description": "Removed"}, 404: {"description": "No such source"}})
async def delete_webhook_source(
    name: str,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> Dict[str, Any]:
    """Remove the source and its signing secret; its sender's requests answer 404."""
    from ....core.event_handlers.webhooks import delete_source

    tenant_id = _tenant(principal, scope)
    if not await _call(delete_source, _redis(), tenant_id, name, by=str(principal.id or "")):
        raise HTTPException(status_code=404, detail=f"No webhook source {name!r} in tenant {tenant_id!r}")
    return {"deleted": name}
