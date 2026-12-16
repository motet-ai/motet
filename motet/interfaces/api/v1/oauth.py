"""
Motet - OAuth API

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    The sign-in flow for MCP servers and other external services: a popup
    ticket, the browser and API ways to start a sign-in, the callbacks that
    exchange the code and store the person's tokens, a refresh, and the
    stack's client metadata document. A stored sign-in is an entry of the
    person's lockbox; ``/api/v1/lockbox`` lists, shows and removes it.

    The callback page tells the popup's opener the outcome (postMessage)
    and closes; storing the tokens announces mcp.auth_updated. The
    callback also records that the person allowed the server they signed
    in to in that project (a lockbox use record).

Dependencies:
    - fastapi: Web framework for REST API
    - fastapi.responses: HTMLResponse for OAuth callback pages
    - motet.core.security.oauth_manager: OAuth flow management
    - motet.core.workers.events: Event bus for auth_updated events

Usage:
    from motet.interfaces.api.v1.oauth import router
    
    # Include in FastAPI app
    app.include_router(router)

Notes:
    - Provides OAuth flows for MCP servers (e.g., google_workspace, github)
    - OAuth tokens are stored securely in the vault, in the request's project
    - The browser ``initiate`` authenticates first (its ticket, else
      headers, else the development query parameters) and then places the
      caller in its project: bad credentials are 401, a refused project
      404 ``project_not_found``
    - The popup ticket (``motet:auth:oauth_popup_ticket:{ticket}``) is a
      platform Valkey key: the popup that redeems it has no tenant yet
    - A tenant's remote MCP server signs in through the same routes
      (popup ticket, initiate, refresh) under its sign-in's entry id
      (``org_`` and the server's id), the organization's definition. It returns to
      the one callback ``GET /callback``, which reads the server, tenant,
      project and principal from the state; a Lockbox template's
      sign-in, and a sign-in an organization's admin defined with the
      organization's own client, returns to its own ``/{provider}/callback``
    - A callback is refused, with words that say to sign in again, when the
      service's definition, token address or client changed since the
      sign-in started (``oauth_manager.SignInChanged``); a provider's
      ``error`` is shown on the same page
    - An organization's own sign-in returns to
      ``/organizations/{tenant}/{provider}/callback``, refused for a state
      started in another organization
    - Every sign-in is tied to the browser that started it: ``initiate``
      sets an HttpOnly, SameSite=Lax cookie with a binder the state keeps the
      hash of, and the callback exchanges the code only with it. Another
      browser gets ``oauth_confirm.html``, whose ``POST /confirm`` exchanges
      it only for the signed-in person who started it
    - A popup ticket is tied to the page that minted it by a verifier:
      the page keeps a random verifier and sends its SHA-256 with
      ``popup-ticket``; the ticket stores the hash and the request's
      ``Origin``. ``GET initiate?ticket=`` answers ``oauth_popup.html``,
      which asks its opener for the verifier (``postMessage``, to and from
      that origin only) and sends it with the ticket to ``popup-start``,
      where the ticket is used up and the sign-in starts. No cookie ties
      the ticket, so an application on another origin uses the same flow
    - A person an identity provider signed in gets a sign-in that is their
      project's own (``every_project=true`` answers 400)
    - A sign-in is a lockbox entry for every project of the organization
      or the request's project's own (``every_project`` on ``initiate``;
      omitted, a project that has its own sign-in replaces it and any other
      signs in for every project). A refresh renews the one the request's
      project uses
    - ``add_scopes`` on the browser ``initiate`` is a reconnect that adds
      those scopes to what the sign-in holds, each on the service's list;
      a scope off the list answers 400
    - The callback writes the use record ``mcp:{server}`` for the project
      the sign-in was made from (``lockbox_uses.set_use``), for a sign-in
      that has a server of its own (``lockbox_services.own_server``; an
      organization's own sign-in has none, so each consumer asks); a record that
      cannot be written is logged and the sign-in stands, since a
      project's own sign-in is consent for its own server
    - ``GET /client-metadata.json`` is the stack's client ID metadata
      document: authorization servers that take one fetch it, and its URL
      is the client id
    - Callback URLs are built from the request's public base URL
      (``X-Forwarded-Proto`` / ``X-Forwarded-Host``), as sign-in's are;
      the code exchange repeats the redirect URI its state holds
"""

import re

from motet.core.distributed.tenant_keys import normalize_tenant_id
from typing import Any, Dict, List, Optional
from pathlib import Path
from fastapi import APIRouter, HTTPException, Request, Query, Depends, BackgroundTasks
from fastapi import Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
import structlog

from ..shared.auth import get_current_principal
from ..shared.provider_people import entry_every_project
from ..shared.public_url import public_base_url
from ....core.types import Principal
from ....core.security.system_principals import (
    SYSTEM_PRINCIPAL_OAUTH_API,
    SYSTEM_TENANT_ID,
    SYSTEM_PROJECT_ID,
)

logger = structlog.get_logger(__name__)

# Initialize templates
_templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent.parent / "templates"))

router = APIRouter(prefix="/api/v1/oauth", tags=["oauth"])


def _store_oauth_login_memory(
    conversation_content: str,
    conversation_id: str,
    task_id: Optional[str],
    principal_id: Optional[str],
    tenant_id: str,
    project_id: str,
    provider: str,
    display_name: str
) -> None:
    """
    Store OAuth login success as conversation memory (background task).
    
    This ensures prepare_context includes the login success in conversation history,
    so the LLM knows the user is logged in even if login happened via popup.
    """
    try:
        import time
        from uuid import uuid4
        from ....core.memory.constants import CONVERSATION_SCOPE_TAG_PREFIX
        from motet.core.commands.builtin.memory import memory_store, MemoryStoreData
        from ....core.workers import global_invoker
        from ....core.workers.observers import EventPriority
        
        # Create memory store command with context parameters
        # The decorated function returns a DistributedCommand instance
        store_cmd = memory_store(
            data=MemoryStoreData(
                content=conversation_content,
                type="conversation_turn",
                tags=[f"{CONVERSATION_SCOPE_TAG_PREFIX}{conversation_id}", "oauth_login", provider],
                metadata={
                    "task_id": task_id,
                    "conversation_id": conversation_id,
                    "timestamp": time.time(),
                    "oauth_provider": provider,
                    "oauth_display_name": display_name
                }
            ),
            task_id=task_id or f"oauth-{uuid4().hex[:12]}",
            conversation_id=conversation_id,
            principal_id=principal_id,
            tenant_id=tenant_id,
            project_id=project_id,
            priority=EventPriority.NORMAL.value if hasattr(EventPriority.NORMAL, 'value') else EventPriority.NORMAL
        )
        
        # Execute command synchronously (background task runs in thread pool)
        result = global_invoker.execute_command(store_cmd)
        
        # Check if memory was stored successfully
        # Decorated commands return status: "completed" for success, or status: "error" for failure
        result_status = result.get("status") if isinstance(result, dict) else None
        result_error = result.get("error") if isinstance(result, dict) else None
        memory_stored = (
            isinstance(result, dict) and 
            (result_status == "success" or result_status == "completed") and 
            result_error is None
        )
        
        logger.info(
            "OAuth login success memory stored",
            provider=provider,
            conversation_id=conversation_id,
            task_id=task_id,
            principal_id=principal_id,
            tenant_id=tenant_id,
            project_id=project_id,
            memory_stored=memory_stored,
            result_status=result_status,
            result_error=result_error
        )
    except Exception as e:
        # Don't fail the OAuth callback if memory storage fails
        logger.warning(
            "Failed to store OAuth login success in conversation memory",
            provider=provider,
            conversation_id=conversation_id,
            task_id=task_id,
            principal_id=principal_id,
            tenant_id=tenant_id,
            project_id=project_id,
            error=str(e),
            error_type=type(e).__name__,
            exc_info=True
        )


class OAuthInitiateResponse(BaseModel):
    """Response model for OAuth initiation."""
    authorization_url: str = Field(..., description="URL to visit for OAuth authorization", json_schema_extra={"example": "https://accounts.google.com/o/oauth2/v2/auth?..."})
    state: str = Field(..., description="CSRF protection state parameter", json_schema_extra={"example": "abc123..."})
    instructions: str = Field(..., description="Instructions for completing OAuth flow", json_schema_extra={"example": "Visit the URL above to authorize..."})


class OAuthRefreshResponse(BaseModel):
    """Response model for OAuth token refresh."""
    success: bool = Field(..., description="Whether refresh was successful", json_schema_extra={"example": True})
    expires_at: Optional[str] = Field(None, description="New token expiration timestamp", json_schema_extra={"example": "2025-11-15T10:00:00Z"})
    message: str = Field(..., description="Refresh result message", json_schema_extra={"example": "Tokens refreshed successfully"})


# ============================================
# OAuth Initiate Endpoints
# ============================================
# Two separate endpoints for different use cases:
#
# GET  /{provider}/initiate - Browser/Popup Flow (ADR-0057)
#   - Used by chat UI popup when user clicks "Authorize" button
#   - Redirects directly to OAuth provider (302)
#   - Safe because: authentication required, no sensitive data in URL,
#     user must still consent at OAuth provider
#
# POST /{provider}/initiate - API/Programmatic Flow
#   - Used by backend services, CLI tools, or custom integrations
#   - Returns JSON with authorization URL for client to handle
#   - More RESTful for programmatic access
# ============================================


POPUP_TICKET_TTL_SECONDS = 60

_EVERY_PROJECT = ("true: the sign-in serves every project of the organization. false: it is this project's own, used "
                  "here in place of the other. Omitted: this project's own when it has one (it is replaced), else "
                  "for every project")


def _secure_cookie(request: Request) -> bool:
    """Whether the browser reaches this stack over https (a cookie is then marked Secure)."""
    return public_base_url(request).startswith("https://")


def _set_browser_cookie(response: Any, request: Request, name: str, value: str, max_age: int) -> None:
    """A cookie only this stack's sign-in routes read: HttpOnly, SameSite=Lax (sent on the provider's redirect back,
    a top-level GET), Secure over https, scoped to ``/api/v1/oauth``."""
    from ....core.security.oauth_manager import BINDER_COOKIE_PATH

    response.set_cookie(name, value, max_age=max_age, path=BINDER_COOKIE_PATH, httponly=True, samesite="lax",
                        secure=_secure_cookie(request))


def _bind_sign_in(response: Any, request: Request, state: str, binder: str) -> None:
    """Set the browser's binder for one sign-in (``oauth_manager.binder_cookie_name``)."""
    from ....core.security.oauth_manager import binder_cookie_name

    _set_browser_cookie(response, request, binder_cookie_name(state), binder, 600)


#: A web page's origin: scheme, host and an optional port, nothing else.
_PAGE_ORIGIN = re.compile(r"^https?://[a-z0-9.-]+(:[0-9]{1,5})?$|^https?://\[[0-9a-f:]+\](:[0-9]{1,5})?$")


def _popup_ticket_key(ticket: str) -> str:
    """``motet:auth:oauth_popup_ticket:{ticket}``: the platform's, as the unauthenticated popup redeems it."""
    return f"motet:auth:oauth_popup_ticket:{ticket}"


class PopupTicketRequest(BaseModel):
    """What the opening page sends for a popup ticket."""

    verifier_hash: str = Field(
        ...,
        min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]{43}$",
        description="The SHA-256 of a random verifier the page keeps, base64url without padding. The popup "
                    "asks the page for the verifier itself before the sign-in starts",
        json_schema_extra={"example": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"},
    )


class PopupTicketResponse(BaseModel):
    """A one-time code that opens the sign-in popup as the signed-in caller."""

    ticket: str = Field(description="Pass as `?ticket=` to GET /{provider}/initiate; valid once, for expires_in seconds",
                        json_schema_extra={"example": "k3Zc9xw1...43 url-safe characters"})
    expires_in: int = Field(description="Seconds the ticket stays valid", json_schema_extra={"example": 60})


class PopupStartRequest(BaseModel):
    """What the popup's page sends to start the sign-in."""

    ticket: str = Field(..., max_length=200, description="The ticket the popup was opened with",
                        json_schema_extra={"example": "k3Zc9xw1...43 url-safe characters"})
    verifier: str = Field(..., min_length=43, max_length=128, pattern=r"^[A-Za-z0-9._~-]+$",
                          description="The verifier the opening page kept; its SHA-256 is the ticket's verifier_hash",
                          json_schema_extra={"example": "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"})


class PopupStartResponse(BaseModel):
    """Where the popup goes next."""

    authorization_url: str = Field(..., description="The service's sign-in page for this sign-in",
                                   json_schema_extra={"example": "https://github.com/login/oauth/authorize?..."})


def _verifier_hash(verifier: str) -> str:
    """base64url(SHA-256(verifier)), no padding: what a ticket stores of its page's verifier."""
    import base64
    import hashlib

    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii", "replace")).digest()).rstrip(b"=").decode()


@router.post(
    "/{provider}/popup-ticket",
    response_model=PopupTicketResponse,
    summary="Mint a one-time ticket for the OAuth popup",
    description=(
        "A popup cannot send the page's Authorization header, and a token in a URL lands in proxy logs and "
        "browser history. The page keeps a random verifier, calls this with its normal credentials and the "
        "verifier's SHA-256, then opens `GET /{provider}/initiate?ticket=...`. The popup's page asks the "
        "page that opened it for the verifier before the sign-in starts, so a ticket link opened anywhere "
        "else starts nothing. The ticket is single-use and expires in 60 seconds."
    ),
    responses={
        200: {"description": "The ticket"},
        400: {"description": "The request carries no Origin (a browser page sends one)"},
        401: {"description": "Not signed in"},
    },
)
async def oauth_popup_ticket(
    provider: str,
    body: PopupTicketRequest,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> PopupTicketResponse:
    """Mint a single-use ticket for the caller, tied to the page that asked: its origin and the hash of a
    verifier only that page holds. The popup's page gets the verifier from its opener before it starts."""
    import json
    import secrets

    from ....core.distributed.redis_manager import get_sync_redis_client
    from ....core.security.provider_principals import PROVIDER_CLAIM, principal_provider

    origin = (request.headers.get("Origin") or "").strip().lower()
    if not _PAGE_ORIGIN.match(origin):
        raise HTTPException(status_code=400, detail="A popup ticket is minted for a browser page (the request "
                                                    "carries no web Origin).")
    ticket = secrets.token_urlsafe(32)
    payload = {
        "verifier_hash": body.verifier_hash,
        "origin": origin,
        "principal_id": principal.id,
        "tenant_id": principal.tenant_id,
        "project_id": principal.project_id,
        "roles": list(principal.roles or []),
        # Who vouched for the person travels with them: the sign-in is held to the same rules as the page.
        "claims": {PROVIDER_CLAIM: principal_provider(principal)} if principal_provider(principal) else {},
        "provider": provider,
    }
    get_sync_redis_client("oauth_popup").set(_popup_ticket_key(ticket), json.dumps(payload), ex=POPUP_TICKET_TTL_SECONDS)
    logger.info("oauth_popup_ticket_minted", provider=provider, principal_id=principal.id, tenant_id=principal.tenant_id)
    return PopupTicketResponse(ticket=ticket, expires_in=POPUP_TICKET_TTL_SECONDS)


def _popup_ticket(ticket: str, provider: str, *, consume: bool) -> Optional[Dict[str, Any]]:
    """What a ticket holds; None when it is unknown, used, expired or minted for another provider.

    ``consume`` deletes it first: a ticket starts one sign-in, whatever happens next.
    """
    import json

    from ....core.distributed.redis_manager import get_sync_redis_client

    redis = get_sync_redis_client("oauth_popup")
    key = _popup_ticket_key(ticket)
    raw = redis.get(key)
    if raw is None:
        return None
    if consume:
        redis.delete(key)
    data: Dict[str, Any] = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
    if str(data.get("provider") or "") != provider:
        logger.warning("oauth_popup_ticket_provider_mismatch", minted_for=data.get("provider"), presented=provider)
        return None
    return data


def _principal_from_popup_ticket(ticket: str, provider: str, verifier: str) -> Optional[Principal]:
    """The principal a ticket was minted for, consuming it; None when it is unknown, used, for another provider,
    or presented with a verifier that is not the one its page kept."""
    import hmac

    data = _popup_ticket(ticket, provider, consume=True)
    if data is None:
        return None
    if not hmac.compare_digest(_verifier_hash(verifier), str(data.get("verifier_hash") or "")):
        # A ticket link opened away from the page that minted it (forwarded to someone else) starts nothing.
        logger.warning("oauth_popup_ticket_wrong_verifier", provider=provider)
        return None
    return Principal(
        id=str(data.get("principal_id") or ""),
        tenant_id=data.get("tenant_id"),
        project_id=data.get("project_id") or None,
        roles=list(data.get("roles") or []),
        claims=dict(data.get("claims") or {}),
    )


async def _start_browser_sign_in(provider: str, request: Request, principal: Principal, *,
                                 every_project: Optional[bool], add_scopes: Optional[List[str]],
                                 conversation_id: Optional[str], task_id: Optional[str]) -> tuple:
    """Start a sign-in for ``principal`` in the request's browser: ``(authorization URL, state, binder)``.

    400 when no sign-in is set up for the provider or a scope is off its list.
    """
    from ....core.security.oauth_manager import get_oauth_manager, new_binder
    every_project = entry_every_project(principal, every_project)
    try:
        oauth_manager = get_oauth_manager()
        redirect_uri = oauth_manager.redirect_uri_for(provider, principal.tenant_id, public_base_url(request))
        binder, binder_hash = new_binder()
        auth_url, state = await oauth_manager.initiate_oauth(
            server_id=provider,
            redirect_uri=redirect_uri,
            principal_id=principal.id,
            tenant_id=principal.tenant_id,
            project_id=principal.project_id,
            conversation_id=conversation_id,
            task_id=task_id,
            every_project=every_project,
            add_scopes=add_scopes,
            binder_hash=binder_hash,
        )
    except ValueError as e:
        logger.warning("OAuth initiation failed - provider not configured", provider=provider, error=str(e))
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("OAuth initiation failed", provider=provider, error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"OAuth initiation failed: {str(e)}")
    logger.info("OAuth initiate (browser) - redirecting to provider", provider=provider,
                principal_id=principal.id, tenant_id=principal.tenant_id, conversation_id=conversation_id)
    return auth_url, state, binder


@router.post(
    "/{provider}/popup-start",
    response_model=PopupStartResponse,
    summary="Start the sign-in a popup ticket was minted for",
    description=(
        "Called by the popup's own page (`GET /{provider}/initiate?ticket=...`) once the page that opened it "
        "has handed over the verifier. The ticket and the verifier are the credentials: the ticket is used "
        "up, the sign-in starts as the person it was minted for, and the answer is the service's sign-in page."
    ),
    responses={
        200: {"description": "The service's sign-in page"},
        400: {"description": "No sign-in is set up for the provider, or add_scopes names a scope its list does not have"},
        401: {"description": "The ticket is unknown, used or expired, or the verifier is not its page's"},
    },
)
async def oauth_popup_start(
    provider: str,
    body: PopupStartRequest,
    request: Request,
    response: Response,
    every_project: Optional[bool] = Query(None, description=_EVERY_PROJECT),
    add_scopes: Optional[List[str]] = Query(None, description="Scopes this sign-in adds, each on the service's list"),
    conversation_id: Optional[str] = Query(None, description="Conversation to note the finished sign-in in"),
    task_id: Optional[str] = Query(None, description="The turn that asked for the sign-in"),
) -> PopupStartResponse:
    """Use up a popup ticket with its page's verifier and start the sign-in in this browser."""
    from ..shared.projects import with_request_project

    principal = _principal_from_popup_ticket(body.ticket.strip(), provider, body.verifier)
    if principal is None:
        logger.warning("OAuth popup ticket refused", provider=provider)
        raise HTTPException(status_code=401, detail="The OAuth popup ticket is unknown, used or expired. Try again.")
    logger.info("OAuth popup auth via ticket", principal_id=principal.id, tenant_id=principal.tenant_id)
    principal = with_request_project(principal, None)
    auth_url, state, binder = await _start_browser_sign_in(
        provider, request, principal, every_project=every_project, add_scopes=add_scopes,
        conversation_id=conversation_id, task_id=task_id)
    # The callback is tied to this browser: a link forwarded to someone else stores nothing for its starter.
    _bind_sign_in(response, request, state, binder)
    return PopupStartResponse(authorization_url=auth_url)


@router.get(
    "/{provider}/initiate",
    summary="Initiate OAuth flow (browser/popup)",
    description="Start a sign-in in the browser. Opened in a popup with the one-time `ticket` from "
                "POST /{provider}/popup-ticket, it answers a page that asks the page that opened it for the "
                "ticket's verifier and then goes to the service. Called with credentials in headers, it "
                "redirects to the service directly.",
    responses={
        200: {"description": "The popup's page, which starts the sign-in once its opener hands over the verifier"},
        302: {"description": "Redirect to OAuth provider authorization page"},
        400: {"description": "No sign-in is set up for the provider, or add_scopes names a scope its list does not have"},
        401: {"description": "No valid ticket or credentials"},
    }
)
async def oauth_initiate_browser(
    provider: str,
    request: Request,
    # Auth comes from headers (direct access) or the one-time popup ticket
    ticket: Optional[str] = Query(None, description="One-time ticket from POST /{provider}/popup-ticket (popup flow)"),
    every_project: Optional[bool] = Query(None, description=_EVERY_PROJECT),
    add_scopes: Optional[List[str]] = Query(None, description=(
        "Scopes this sign-in adds to what the person's sign-in holds, each on the service's list. Omitted, the "
        "sign-in asks for the service's whole list.")),
    principal_id: Optional[str] = Query(None, description="Principal ID (dev mode)"),
    tenant_id: Optional[str] = Query(
        None,
        description=(
            "Tenant ID for insecure-header simulation only. Used solely with "
            "principal_id when MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS=true. "
            "Cannot override tenant_id from a real JWT or service-account token."
        ),
    ),
    # Conversation context for storing login success in conversation history
    conversation_id: Optional[str] = Query(None, description="Conversation ID to store login success message"),
    task_id: Optional[str] = Query(None, description="Task ID for conversation context")
):
    """
    Start a sign-in in the browser.

    The popup flow:
    1. The page keeps a random verifier and calls POST /{provider}/popup-ticket
       with its credentials and the verifier's SHA-256.
    2. It opens this URL with ``ticket`` in a popup. No token or API key
       travels in the URL.
    3. This route answers a page that asks its opener for the verifier
       (``postMessage``, to and from the origin the ticket was minted from)
       and sends it with the ticket to POST /{provider}/popup-start.
    4. The popup goes to the service; after consent the callback page tells
       the opener the outcome and closes.

    A ticket link opened anywhere but from the page that minted it has no
    opener holding the verifier, so it starts nothing. ``principal_id`` +
    ``tenant_id`` remain for the insecure-header development mode only.

    Returns:
        The popup's page (ticket), or a 302 redirect to the service's
        authorization URL (credentials in headers, or development mode)
    """
    from fastapi.responses import RedirectResponse
    from ....core.config import get_config

    from ..shared.auth import authenticate_connection
    from ..shared.projects import PROJECT_HEADER, with_request_project

    if ticket:
        held = _popup_ticket(ticket.strip(), provider, consume=False)
        if held is None:
            logger.warning("OAuth popup ticket refused", provider=provider)
            raise HTTPException(status_code=401, detail="The OAuth popup ticket is unknown, used or expired. Try again.")
        # What the popup-start call repeats: everything this URL carried but the ticket.
        carried = [(name, value) for name, value in request.query_params.multi_items() if name != "ticket"]
        from urllib.parse import quote, urlencode

        html = _templates.get_template("oauth_popup.html").render(
            ticket=ticket.strip(),
            opener_origin=str(held.get("origin") or ""),
            start_url=f"/api/v1/oauth/{quote(provider, safe='')}/popup-start" + (f"?{urlencode(carried)}" if carried else ""),
        )
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    # Authenticate first (headers, then the development query parameters);
    # the project is chosen once the caller is known, so a refused project
    # is answered as such and never as missing credentials.
    principal = None
    try:
        principal = authenticate_connection(request)
    except HTTPException:
        pass  # No auth in headers, try query params

    if not principal and principal_id:
        cfg = get_config()
        if not cfg.allow_insecure_principal_headers:
            raise HTTPException(
                status_code=401,
                detail="principal_id query param requires MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS=true"
            )
        if not normalize_tenant_id(tenant_id):
            raise HTTPException(
                status_code=401,
                detail="tenant_id is required when using principal_id query params",
            )
        principal = Principal(id=principal_id, tenant_id=tenant_id, roles=[])
        logger.info("OAuth popup auth via dev mode query params", principal_id=principal.id)

    if not principal:
        raise HTTPException(
            status_code=401,
            detail="Authentication required: a ticket from POST /{provider}/popup-ticket (popup flow) or credentials."
        )
    principal = with_request_project(principal, request.headers.get(PROJECT_HEADER))
    auth_url, state, binder = await _start_browser_sign_in(
        provider, request, principal, every_project=every_project, add_scopes=add_scopes,
        conversation_id=conversation_id, task_id=task_id)
    redirect = RedirectResponse(url=auth_url, status_code=302)
    # The callback is tied to this browser: a link forwarded to someone else stores nothing for its starter.
    _bind_sign_in(redirect, request, state, binder)
    return redirect


@router.post(
    "/{provider}/initiate",
    summary="Initiate OAuth flow (API/programmatic)",
    description="Start OAuth flow via API. Returns authorization URL as JSON for client to handle. "
                "Used by backend services, CLI tools, or custom integrations.",
    response_model=OAuthInitiateResponse,
    response_description="OAuth authorization URL and state"
)
async def oauth_initiate_api(
    provider: str,
    request: Request,
    response: Response,
    every_project: Optional[bool] = Query(None, description=_EVERY_PROJECT),
    principal: Principal = Depends(get_current_principal)
) -> OAuthInitiateResponse:
    """
    Initiate OAuth flow for API/programmatic use case.
    
    This endpoint is designed for programmatic OAuth flows:
    - Backend services that need to orchestrate OAuth
    - CLI tools that will open the URL in user's browser
    - Custom integrations that handle the redirect themselves
    
    The client receives the authorization URL and is responsible for:
    1. Directing the user to the URL (open browser, display link, etc.)
    2. Handling the callback (if using custom redirect_uri)
    
    Args:
        provider: Provider identifier (e.g., "google_workspace", "github")
        request: FastAPI request for building callback URI
        principal: Authenticated user/service (required)
        
    Returns:
        OAuthInitiateResponse with authorization_url, state, and instructions
    """
    from ....core.security.oauth_manager import get_oauth_manager
    
    try:
        from ....core.security.oauth_manager import new_binder

        oauth_manager = get_oauth_manager()
        redirect_uri = oauth_manager.redirect_uri_for(provider, principal.tenant_id, public_base_url(request))
        binder, binder_hash = new_binder()
        auth_url, state = await oauth_manager.initiate_oauth(
            server_id=provider,
            redirect_uri=redirect_uri,
            principal_id=principal.id,
            tenant_id=principal.tenant_id,
            project_id=principal.project_id,
            every_project=entry_every_project(principal, every_project),
            binder_hash=binder_hash,
        )
        # A browser that called this keeps the binder; any other (a terminal's) confirms on the callback page.
        _bind_sign_in(response, request, state, binder)
        
        logger.info("OAuth initiate (API) - returning authorization URL",
                   provider=provider,
                   principal_id=principal.id,
                   tenant_id=principal.tenant_id)
        
        return OAuthInitiateResponse(
            authorization_url=auth_url,
            state=state,
            instructions=f"Visit the URL above to authorize {provider}. You will be redirected back to this server upon completion."
        )
        
    except ValueError as e:
        logger.warning("OAuth initiation failed - provider not configured",
                     provider=provider,
                     error=str(e))
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("OAuth initiation failed",
                    provider=provider,
                    error=str(e),
                    exc_info=True)
        raise HTTPException(status_code=500, detail=f"OAuth initiation failed: {str(e)}")


@router.get(
    "/{provider}/callback",
    summary="OAuth callback",
    description="Handle OAuth callback from provider after user authorization",
    response_description="HTML page showing success or error"
)
async def oauth_callback(
    request: Request,
    provider: str,
    code: Optional[str] = Query(None, description="Authorization code from OAuth provider"),
    state: str = Query(..., description="CSRF protection state parameter"),
    error: Optional[str] = Query(None, description="The provider's error, when the person or the provider refused"),
    error_description: Optional[str] = Query(None, description="The provider's reason"),
    background_tasks: BackgroundTasks = BackgroundTasks()
) -> HTMLResponse:
    """
    OAuth callback endpoint - handles authorization code from provider.
    
    This endpoint is called by the OAuth provider after user grants permissions.
    It exchanges the authorization code for access tokens and stores them securely
    in the vault.
    
    Note: This endpoint does not require authentication as it's called by the
    external OAuth provider. CSRF protection is handled via the state parameter.
    
    Args:
        provider: Provider identifier (e.g., "mcp/google_workspace", "slack")
        code: Authorization code from OAuth provider
        state: State parameter for CSRF validation
        request: FastAPI request object for the response page
        
    Returns:
        HTMLResponse with success or error page
        
    Raises:
        HTTPException: 400 if callback fails
    """
    if error or not code:
        logger.warning("oauth_callback_refused", provider=provider, error=(error or "")[:100],
                       error_description=(error_description or "")[:200])
        return _callback_error(request, provider,
                               f"The sign-in was not completed: {(error_description or error or 'no code')[:200]}")
    return await _complete_callback(request, provider, code, state, background_tasks)


@router.get(
    "/organizations/{tenant}/{provider}/callback",
    summary="OAuth callback for a sign-in an organization defined",
    description="Where a sign-in an organization's admin defined with its own OAuth client returns: the organization "
                "is in the address, and a state started for another organization is refused.",
    response_description="HTML page showing success or error",
    responses={200: {"description": "Signed in, or asked to confirm"}, 400: {"description": "The sign-in failed"}},
)
async def oauth_organization_callback(
    request: Request,
    tenant: str,
    provider: str,
    state: str = Query(..., description="CSRF protection state parameter"),
    code: Optional[str] = Query(None, description="Authorization code from the provider"),
    error: Optional[str] = Query(None, description="The provider's error, when the person or the provider refused"),
    error_description: Optional[str] = Query(None, description="The provider's reason"),
    background_tasks: BackgroundTasks = BackgroundTasks(),
) -> HTMLResponse:
    """Complete a sign-in an organization's admin defined: the state must have been started in ``tenant``."""
    if error or not code:
        logger.warning("oauth_organization_callback_refused", provider=provider, tenant_id=tenant,
                       error=(error or "")[:100])
        return _callback_error(request, provider,
                               f"The sign-in was not completed: {(error_description or error or 'no code')[:200]}")
    return await _complete_callback(request, provider, code, state, background_tasks, callback_tenant=tenant)


class OAuthConfirmRequest(BaseModel):
    """What the callback page sends back when its browser held no binder for the sign-in: the state and code it was
    given, confirmed with the signed-in person's own credentials."""

    state: str = Field(..., description="The sign-in's state, from the callback's address",
                       json_schema_extra={"example": "k3Zc9xw1..."})
    code: str = Field(..., description="The provider's authorization code, from the callback's address",
                      json_schema_extra={"example": "4/0Ab..."})
    provider: str = Field(default="", description="The service the callback's address named; empty for the remote "
                          "servers' callback", json_schema_extra={"example": "org_acme_crm"})
    iss: str = Field(default="", description="The issuer the callback's address named (RFC 9207). The sign-in keeps "
                     "the one the provider's redirect named, which this can neither drop nor change",
                     json_schema_extra={"example": ""})
    callback_tenant: str = Field(default="", description="The organization the callback's address named, for a "
                                 "sign-in an organization defined", json_schema_extra={"example": "acme"})


@router.post(
    "/confirm",
    summary="Finish a sign-in from a browser that did not start it",
    description="The callback page's confirmation: the signed-in person must be the one who started the sign-in, "
                "else nothing is stored. Used when the sign-in was started outside this browser (the CLI).",
    response_description="HTML page showing success or error",
    responses={200: {"description": "Signed in"}, 400: {"description": "The sign-in failed"},
               403: {"description": "Started by someone else"}},
)
async def oauth_confirm(
    request: Request,
    body: OAuthConfirmRequest,
    background_tasks: BackgroundTasks = BackgroundTasks(),
    principal: Principal = Depends(get_current_principal),
) -> HTMLResponse:
    """Exchange the code only for the person who started the sign-in, signed in to Motet in this browser."""
    return await _complete_callback(request, body.provider or None, body.code, body.state, background_tasks,
                                    issuer=body.iss or None, callback_tenant=body.callback_tenant or None,
                                    confirmed_by=(principal.id, principal.tenant_id or ""))


def _confirm_page(request: Request, provider: Optional[str], code: str, state: str, issuer: Optional[str],
                  callback_tenant: Optional[str], tenant: str) -> HTMLResponse:
    """The page that asks the person signed in to Motet in this browser to confirm the sign-in is theirs."""
    import json

    def script_json(value: Any) -> str:
        # JSON inside a <script>: no character of the address can close the element or start markup.
        return json.dumps(value).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")

    payload = {"state": state, "code": code, "provider": provider or "", "iss": issuer or "",
               "callback_tenant": callback_tenant or ""}
    html = _templates.get_template("oauth_confirm.html").render(
        request=request, payload=script_json(payload), organization=script_json(tenant or ""))
    return HTMLResponse(content=html, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


async def _complete_callback(request: Request, provider: Optional[str], code: str, state: str,
                             background_tasks: BackgroundTasks, issuer: Optional[str] = None, *,
                             callback_tenant: Optional[str] = None,
                             confirmed_by: Optional[Any] = None) -> HTMLResponse:
    """Exchange the code (with the redirect URI the state holds), store the tokens and answer the popup's page.

    The code is exchanged only for the browser that started the sign-in (its binder cookie), or once the person
    who started it confirms it from this browser (``confirmed_by``); any other browser gets the confirm page.
    """
    from ....core.security.oauth_manager import (
        SignInNotConfirmed, SignInWords, SignInWrongPerson, binder_cookie_name, get_oauth_manager,
    )

    try:
        oauth_manager = get_oauth_manager()
        
        # Exchange code for tokens - returns (tokens, state_data) tuple
        try:
            tokens, state_data = await oauth_manager.complete_oauth(
                server_id=provider,
                code=code,
                state=state,
                issuer=issuer,
                binder=request.cookies.get(binder_cookie_name(state)),
                confirmed_by=confirmed_by,
                callback_tenant=callback_tenant,
            )
        except SignInNotConfirmed as asked:
            return _confirm_page(request, provider, code, state, issuer, callback_tenant, asked.tenant_id)
        except SignInWrongPerson as refused:
            return _callback_error(request, provider or "", str(refused), status_code=403)
        provider = str(state_data.get("server_id") or provider or "")
        
        # Extract principal/tenant/project from state data for per-user token storage
        principal_id = state_data.get("principal_id")
        tenant_id = state_data.get("tenant_id")
        # The project the person signed in from; the tokens may be stored for every project.
        project_id = state_data.get("request_project_id") or state_data.get("project_id")
        conversation_id = state_data.get("conversation_id")
        task_id = state_data.get("task_id")
        
        # Log state_data extraction for debugging
        logger.debug("OAuth callback: Extracted state_data",
                    principal_id=principal_id,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    conversation_id=conversation_id,
                    task_id=task_id)
        
        # An OAuth token is one person's in one organization. A state that names no tenant (or no
        # principal) cannot be stored anywhere that belongs to someone, so the login is refused.
        if not tenant_id or not principal_id:
            raise SignInWords("This login named no organization or no user, so its tokens were not stored. "
                             "Sign in to your organization and authorize again.")
        if not project_id:
            project_id = SYSTEM_PROJECT_ID
        
        # Tokens are stored inside OAuthManager.complete_oauth() (commit point) which also emits
        # mcp.auth_updated (ADR-0057). We keep this log for request-level visibility.
        logger.info(
            "OAuth tokens stored with user scoping",
            provider=provider,
            principal_id=principal_id or SYSTEM_PRINCIPAL_OAUTH_API,
            tenant_id=tenant_id or SYSTEM_TENANT_ID,
            project_id=project_id or SYSTEM_PROJECT_ID,
            conversation_id=conversation_id,
        )
        
        _allow_own_server(provider, tenant_id, project_id, principal_id, state_data)

        # Get display name for UI (ADR-0057)
        display_name = _get_provider_display_name(provider, tenant_id)
        
        # Store conversation memory if conversation_id is present
        # This ensures prepare_context includes the login success in conversation history
        if conversation_id:
            # Create a conversation turn memory indicating successful login
            login_message = f"User successfully logged in to {display_name}. OAuth credentials have been stored and are ready to use."
            conversation_content = f"User: Login to {display_name}\nAssistant: {login_message}"
            
            # Store via background task using distributed command
            background_tasks.add_task(
                _store_oauth_login_memory,
                conversation_content=conversation_content,
                conversation_id=conversation_id,
                task_id=task_id,
                principal_id=principal_id,
                tenant_id=tenant_id or SYSTEM_TENANT_ID,
                project_id=project_id or SYSTEM_PROJECT_ID,
                provider=provider,
                display_name=display_name
            )
            
            logger.info(
                "OAuth login success memory queued for storage",
                provider=provider,
                conversation_id=conversation_id,
                task_id=task_id,
                principal_id=principal_id,
                tenant_id=tenant_id or SYSTEM_TENANT_ID,
                project_id=project_id or SYSTEM_PROJECT_ID
            )
        
        # Return success page with postMessage for popup communication (ADR-0057)
        html_content = _templates.get_template("oauth_success.html").render(
            request=request,
            provider=provider,
            display_name=display_name
        )
        done = HTMLResponse(content=html_content, background=background_tasks)
        done.delete_cookie(binder_cookie_name(state), path="/api/v1/oauth")
        return done
        
    except Exception as e:
        logger.error("OAuth callback failed",
                    provider=provider,
                    error=str(e),
                    exc_info=True)

        # The page says one sentence: a refusal this flow words for the person, else a plain one. The detail is in
        # the log line above.
        return _callback_error(request, provider or "", _page_sentence(e))


def _allow_own_server(provider: str, tenant_id: str, project_id: str, principal_id: str,
                      state_data: Optional[Dict[str, Any]] = None) -> None:
    """Record that the person allowed the server they just signed in to, in the project they signed in from.

    The lockbox's use record for ``mcp:{server}``, where the server is the
    sign-in's own (``lockbox_services.own_server``: a remote server's
    sign-in names its server). Signing in is the person's answer, for the
    definition the sign-in started at, which its callback checked is the one
    now (the state's stamp): a sign-in made again after the organization
    changed the server brings its use back. A failure is logged and the
    sign-in stands: the tokens are stored, and a project's own sign-in is
    consent for its own server with or without the record.
    """
    try:
        from ....core.security import lockbox_uses
        from ....core.security.lockbox_services import is_own_sign_in, own_server, service_definition

        if is_own_sign_in(service_definition(provider, tenant_id)):
            # A sign-in the organization's admin defined has no server of its own: each consumer asks for it.
            return
        from ....core.security.lockbox_services import ServiceStamp

        server = own_server(provider, tenant_id) or provider
        lockbox_uses.set_use(tenant_id, provider, project_id, principal_id, lockbox_uses.mcp_consumer(server),
                             stamp=ServiceStamp.exact(state_data) if state_data is not None else None,
                             answer=state_data is None)
    except Exception as exc:
        logger.error("oauth_callback_use_record_failed", provider=provider, tenant_id=tenant_id,
                     principal_id=principal_id, project_id=project_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)


#: What the sign-in page says for a failure that is not one of the flow's own refusals.
SIGN_IN_FAILED_WORDS = "The sign-in could not be completed, so nothing was saved. Close this window and try again."


def _page_sentence(error: Exception) -> str:
    """The sign-in page's words for ``error``: a refusal worded for the person (``SignInWords``, which
    ``TokenExchangeRefused`` is, ``SignInChanged`` and ``SignInWrongPerson``), else ``SIGN_IN_FAILED_WORDS``, so no
    provider answer, vault key or internal message reaches the page."""
    from ....core.security.oauth_manager import SignInChanged, SignInWords, SignInWrongPerson

    # Only an error made to be read by the person is shown; a plain ValueError (a missing client, a state field) is
    # the log's.
    worded = isinstance(error, (SignInWords, SignInChanged, SignInWrongPerson))
    return str(error) if worded and str(error) else SIGN_IN_FAILED_WORDS


def _callback_error(request: Request, provider: str, error: str, status_code: int = 400) -> HTMLResponse:
    """The popup's error page, which tells its opener and closes."""
    # The page escapes it: as HTML in the box, as JSON in the message to its opener.
    html_content = _templates.get_template("oauth_error.html").render(
        request=request,
        provider=provider,
        error=error.replace("\n", " ")
    )
    return HTMLResponse(content=html_content, status_code=status_code)


@router.get(
    "/callback",
    summary="OAuth callback for a remote MCP server",
    description="Where every remote MCP server's sign-in returns. The server, organization, project and user come "
                "from the state; the code is exchanged with PKCE and the tokens stored for that user.",
    response_description="HTML page showing success or error",
    responses={200: {"description": "Signed in"}, 400: {"description": "The sign-in failed; the page says why"}},
)
async def oauth_remote_callback(
    request: Request,
    state: str = Query(..., description="CSRF protection state parameter"),
    code: Optional[str] = Query(None, description="Authorization code from the authorization server"),
    error: Optional[str] = Query(None, description="The authorization server's error, when it refused"),
    error_description: Optional[str] = Query(None, description="The authorization server's reason"),
    iss: Optional[str] = Query(None, description="The authorization server's issuer (RFC 9207)"),
    background_tasks: BackgroundTasks = BackgroundTasks(),
) -> HTMLResponse:
    """Complete a remote MCP server's sign-in: the state names the server and the person."""
    if error or not code:
        logger.warning("oauth_remote_callback_refused", error=error, error_description=(error_description or "")[:200])
        return _callback_error(request, "", f"The sign-in was not completed: {error_description or error or 'no code'}")
    return await _complete_callback(request, None, code, state, background_tasks, issuer=iss)


@router.get(
    "/client-metadata.json",
    summary="This stack's OAuth client metadata document",
    description="The client ID metadata document authorization servers fetch when a remote MCP server signs in "
                "with it: a public client whose id is this document's URL, returning to /api/v1/oauth/callback.",
    responses={200: {"description": "The document"}},
)
async def oauth_client_metadata(request: Request) -> JSONResponse:
    """The stack's client ID metadata document."""
    from ....core.mcp.remote_oauth import client_metadata_document

    return JSONResponse(client_metadata_document(public_base_url(request)),
                        headers={"Cache-Control": "public, max-age=3600"})


@router.post(
    "/{provider}/refresh",
    summary="Refresh OAuth tokens",
    description="Manually refresh OAuth tokens for a provider",
    response_model=OAuthRefreshResponse,
    response_description="Token refresh result"
)
async def oauth_refresh(
    provider: str,
    principal: Principal = Depends(get_current_principal)
) -> OAuthRefreshResponse:
    """
    Manually refresh OAuth tokens for a provider.
    
    Tokens are not refreshed in the background: this endpoint refreshes the
    calling user's tokens with the provider's refresh token, stores them at
    the same user key, and rebuilds that user's MCP instances.
    
    Args:
        provider: Provider identifier (e.g., "mcp/google_workspace", "slack")
        principal: Authenticated principal (from JWT, service account, or headers)
        
    Returns:
        OAuthRefreshResponse with refresh result
        
    Raises:
        HTTPException: 400 if refresh fails
    """
    from ....core.security.oauth_manager import get_oauth_manager
    
    try:
        oauth_manager = get_oauth_manager()
        # The sign-in this project uses: its own, or the one for every project.
        tokens = await oauth_manager.refresh_tokens(
            server_id=provider,
            principal_id=principal.id,
            tenant_id=principal.tenant_id,
            project_id=oauth_manager.sign_in_project(provider, principal.id, principal.tenant_id,
                                                     principal.project_id),
        )
        
        return OAuthRefreshResponse(
            success=True,
            expires_at=tokens.get("expires_at"),
            message="Tokens refreshed successfully"
        )
    except Exception as e:
        logger.error("OAuth token refresh failed",
                    provider=provider,
                    principal_id=principal.id,
                    tenant_id=principal.tenant_id,
                    error=str(e),
                    exc_info=True)
        raise HTTPException(status_code=400, detail=str(e))


# ============================================
# Helper Functions for OAuth Callback (ADR-0057)
# ============================================

# Provider display names for user-friendly UI
def _get_provider_display_name(provider: str, tenant_id: Optional[str] = None) -> str:
    """The name a sign-in's pages show: the title of the service's definition, else its id title-cased."""
    from motet.core.security.lockbox_services import service_definition

    found = service_definition(provider, tenant_id)
    if found is not None:
        return found.title
    return provider.replace("_", " ").title()



