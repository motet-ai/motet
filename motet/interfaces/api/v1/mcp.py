"""
Motet - MCP Servers API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    Operator API for each MCP server's state and its restart, disable and
    enable. A server's record is read from what its organization has
    installed, its disabled servers and the seat registry
    (``motet.core.mcp.server_control``); a restart, a disable and an enable
    are written to the organization's own Valkey there.

    An organization's own servers (``/tenant-servers``, tenant-admin), of
    two kinds: ``remote`` (a URL) and ``image`` (a stdio server run from an
    image by digest in its own seat). Check a URL, list a server's tools
    for review (an image server by publishing a draft version, never
    installed), turn it on (an ``mcp`` bundle version the organization
    publishes and installs, with the reviewed tools and their rules), set
    its key or a remote server's sign-in, remove it (refused, naming them,
    while an installed package names it in ``depends_on``). The routes parse,
    authorize (``admin_tenant``: the organization's tenant admin), call
    ``motet.core.mcp.tenant_server_admin`` or ``motet.core.mcp.gallery``,
    which hold the rules and run every Redis and vault read off the event
    loop, and answer what those raise (``_answering_errors``).

    An OAuth server's sign-in is set up first (``/{server_id}/sign-in``:
    its authorization server and client, stored for the organization); the
    admin connects their own account through ``/api/v1/oauth/{server_id}``,
    and Review and Turn on list the server with that account. It runs one
    instance per user.

    Once a server is on, its seat holds every listing
    and call to the review: a server's entry carries what changed
    (``changes``), a review listing marks each tool's change and the tools
    no longer listed, and turning it on again publishes the new review and
    clears the report.

    The gallery (``/gallery``, tenant-admin) is the servers the organization
    may install from their publishers, the operator's first
    (``motet.core.mcp.gallery``): installing one runs the publisher's
    version as it is with the organization's review kept on its install
    (the tools turned off, the instance scope within the package's floor,
    the rules on Tool policy), pinned until a newer version is reviewed.

    An MCP server's seat class is held to the organization's plan: adding or
    changing an image server, or installing a gallery server, above the
    plan's largest class is refused, and the listings carry the classes it
    may choose (``size_classes``) and the plan's largest
    (``plan_max_size_class``).

Dependencies:
    - fastapi: REST surface
    - motet.core.mcp.tenant_server_admin: an organization's servers' listing, review rules, keys and audit
    - motet.core.mcp.gallery: the servers an organization may install from their publishers
    - motet.interfaces.api.v1.deploy: the publish, install and undeploy commands, run as for /api/v1/deploy
      (``deployer_for``: the ``Deployer`` the core functions take)
    - motet.core.mcp.server_control: a server's status, its restart, disable and enable

Usage:
    GET /api/v1/mcp/servers
    POST /api/v1/mcp/servers/{service_id}/restart?tenant_id=acme
    POST /api/v1/mcp/asks/{ask_id}                   {"action": "accept", "content": {"environment": "staging"}}
    POST /api/v1/mcp/tenant-servers/review-listing   {"server_id": "linear", "url": "https://...", "auth": "key", "key": "..."}
    PUT /api/v1/mcp/tenant-servers/linear            {"url": "https://...", "auth": "key", "tools": [...]}
    POST /api/v1/mcp/tenant-servers/review-listing   {"server_id": "crm", "kind": "image", "image": {"ref": "...@sha256:...", "command": "crm-mcp"}}
    POST /api/v1/mcp/tenant-servers/linear/sign-in   {"url": "https://mcp.linear.app/mcp"}
    GET /api/v1/mcp/gallery
    PUT /api/v1/mcp/gallery/playwright               {"tools": [...], "visibility": "user"}
    PUT /api/v1/mcp/gallery/github                   {"tools": [...], "key": "github_pat_..."}   # the org's key

Notes:
    - GET and mutations require authentication. Mutations require admin.
    - GET accepts optional tenant_id (Manage selector) and answers that
      organization's servers; a platform admin who names none gets every
      organization's whose Valkey is awake.
    - GET answers anyone but a platform admin without machine detail (the
      ids of the server's seats) and with the last error cut to its first
      line.
    - Restart, disable and enable name the organization in ``tenant_id``
      (the Manage selector) and take effect at once: a restart or a disable
      ends the server's running seats, a disable drops its tools from the
      organization's workers, an enable puts them back.
    - A refusal from the core (``TenantServerError``) answers its own status
      and reason; an image or server.json that cannot be read, 422; a failed
      deploy command, what ``/api/v1/deploy`` answers; anything else 500,
      logged as ``mcp_tenant_server_request_failed``.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional

from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID, normalize_tenant_id

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..shared.auth import get_authenticated_principal, is_platform_admin, require_platform_admin, require_tenant_admin
from ..shared.public_url import public_base_url
from ..shared.scope import (
    ManageAppScope,
    authorize_manage_app_scope,
    get_manage_app_scope,
)
from ....core.types import Principal

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/mcp", tags=["mcp"])


class MCPServerEntry(BaseModel):
    """One MCP server an organization installed or disabled, as shown to operators (no secrets)."""

    service_id: str = Field(..., description="The MCP server's id", json_schema_extra={"example": "weather"})
    tenant_id: str = Field(..., description="The organization the server is installed for",
                           json_schema_extra={"example": "acme"})
    status: str = Field(
        ..., description="running | not_started | failed | disabled. failed: no instance runs and the last start "
                         "did not succeed",
        json_schema_extra={"example": "running"})
    healthy: bool = Field(..., description="False for a disabled server and for one that failed to start",
                          json_schema_extra={"example": True})
    transport: str = Field(..., description="stdio | http | remote (a server the organization added by URL)",
                           json_schema_extra={"example": "stdio"})
    visibility: Optional[str] = Field(default=None, description="Who shares one instance of the server",
                                      json_schema_extra={"example": "project"})
    lifecycle_duration: Optional[str] = Field(default=None, description="How long an instance lives",
                                              json_schema_extra={"example": "permanent"})
    state_model: Optional[str] = Field(default=None, description="Whether an instance keeps state between calls",
                                       json_schema_extra={"example": "stateless"})
    auth_type: str = Field(default="none", description="none | oauth2 | api_key | service_account",
                           json_schema_extra={"example": "none"})
    instance_count: int = Field(..., description="The server's running seats", json_schema_extra={"example": 1})
    instance_ids: List[str] = Field(default_factory=list, description="The ids of the server's running seats")
    last_error: Optional[str] = Field(default=None,
                                      description="Why the newest instance that did not start failed, cut short")
    last_failed_at: Optional[float] = Field(default=None, description="Unix time an instance last did not start")
    failed_instances: int = Field(default=0, description="Instances whose last start did not succeed",
                                  json_schema_extra={"example": 0})
    needs_sign_in: int = Field(default=0, description="People whose sign-in to this server stopped working",
                               json_schema_extra={"example": 0})
    last_ready_at: Optional[float] = Field(default=None, description="Unix time the server last became ready")
    last_removed_at: Optional[float] = Field(default=None, description="Unix time the server was last removed")
    tool_names: List[str] = Field(default_factory=list, description="The tool names the installed version stores")
    tool_count: int = Field(default=0, description="len(tool_names)", json_schema_extra={"example": 3})
    updated_at: float = Field(..., description="Unix time this record was read")
    disabled: bool = Field(default=False, description="True when the organization's operator disabled the server")


class MCPServersResponse(BaseModel):
    """List payload for the MCP Servers dashboard page."""

    status: str = Field(..., description="success", json_schema_extra={"example": "success"})
    servers: List[MCPServerEntry] = Field(default_factory=list, description="One entry per server")
    timestamp: float = Field(..., description="Unix time of this response")


class MCPServerActionResponse(BaseModel):
    """What a restart, a disable or an enable of one MCP server did."""

    status: str = Field(..., description="done", json_schema_extra={"example": "done"})
    op: str = Field(..., description="restart | disable | enable", json_schema_extra={"example": "restart"})
    service_id: str = Field(..., description="The MCP server's id", json_schema_extra={"example": "weather"})
    tenant_id: str = Field(..., description="The organization it was done for", json_schema_extra={"example": "acme"})
    changed: bool = Field(..., description="False when the server was already in that state (a restart always changes)",
                          json_schema_extra={"example": True})


#: The longest last error an organization sees: its first line, cut here.
ORGANIZATION_ERROR_CHARS = 200


def short_error(text: Optional[str]) -> str:
    """A last error as an organization sees it: its first line, at most ``ORGANIZATION_ERROR_CHARS``."""
    lines = (text or "").strip().splitlines()
    return lines[0][:ORGANIZATION_ERROR_CHARS] if lines else ""


def _organization_view(entry: MCPServerEntry) -> MCPServerEntry:
    """What an organization sees of its server: its state and a short last error, not the machines behind it."""
    return entry.model_copy(update={"instance_ids": [], "last_error": short_error(entry.last_error) or None})


def organization_statuses(tenant_id: str) -> List[Any]:
    """The status records of ``tenant_id``'s MCP servers (``server_control.server_statuses``); none for the platform."""
    from motet.core.mcp.server_control import server_statuses

    tid = normalize_tenant_id(tenant_id)
    if not tid or tid == PLATFORM_TENANT_ID:
        return []
    return server_statuses(tid)


def _every_organizations_statuses() -> Dict[str, List[Any]]:
    """Each provisioned organization's status records, by organization (one whose read fails is logged and left out)."""
    from motet.core.tenancy.tenant_domains import TenantDomainRegistry

    out: Dict[str, List[Any]] = {}
    for domain in TenantDomainRegistry().list_domains():
        tid = normalize_tenant_id(domain.tenant_id)
        try:
            out[tid] = organization_statuses(tid)
        except Exception as exc:
            logger.warning("mcp_servers_list_tenant_failed", tenant_id=tid, error=str(exc),
                           error_type=type(exc).__name__, exc_info=True)
    return out


@router.get(
    "/servers",
    response_model=MCPServersResponse,
    summary="List MCP servers and their state",
    responses={200: {"description": "One record per server"}},
)
async def list_mcp_servers(
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> JSONResponse:
    """Return the state of each MCP server an organization installed or disabled.

    Requires authentication. Payloads contain no vault tokens. Anyone but a
    platform admin gets each server's state, tools and a short last error,
    without the ids of the seats behind it. A platform admin who names no
    organization gets every organization's.
    """
    import time

    try:
        authorized = authorize_manage_app_scope(principal, scope)
        if authorized.tenant_id:
            by_tenant = {authorized.tenant_id: await asyncio.to_thread(organization_statuses, authorized.tenant_id)}
        else:
            by_tenant = await asyncio.to_thread(_every_organizations_statuses)
        servers = [
            MCPServerEntry(**rec.model_dump(), tenant_id=tenant, tool_count=len(rec.tool_names))
            for tenant, records in by_tenant.items() for rec in records
        ]
        if not is_platform_admin(principal):
            servers = [_organization_view(s) for s in servers]
        servers.sort(key=lambda s: (s.tenant_id, s.service_id))
        return JSONResponse(
            MCPServersResponse(
                status="success",
                servers=servers,
                timestamp=time.time(),
            ).model_dump()
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("mcp_servers_list_failed", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to list MCP servers: {e}") from e


async def _server_action(op: str, service_id: str, scope: ManageAppScope, principal: Principal) -> JSONResponse:
    """Restart, disable or enable ``service_id`` for the organization the request names (platform admins only)."""
    from motet.core.mcp import server_control

    require_platform_admin(principal, detail="MCP control actions need the platform role")
    tenant_id = normalize_tenant_id(authorize_manage_app_scope(principal, scope).tenant_id)
    if not tenant_id or tenant_id == PLATFORM_TENANT_ID:
        raise HTTPException(status_code=400, detail="tenant_id is required: name the organization the server is installed for")
    try:
        if op == "restart":
            await asyncio.to_thread(server_control.end_seats, tenant_id, service_id)
            changed = True
        else:
            changed = bool(await asyncio.to_thread(server_control.set_disabled, tenant_id, service_id, op == "disable"))
    except Exception as e:
        logger.error("mcp_server_action_failed", op=op, service_id=service_id, tenant_id=tenant_id, error=str(e),
                     error_type=type(e).__name__, exc_info=True)
        raise HTTPException(status_code=502, detail=f"Failed to {op} {service_id}: {e}") from e
    logger.info(
        "admin_audit",
        action=f"mcp_server_{op}",
        service_id=service_id,
        target_tenant_id=tenant_id,
        principal_id=principal.id,
        tenant_id=principal.tenant_id,
        changed=changed,
    )
    return JSONResponse(MCPServerActionResponse(status="done", op=op, service_id=service_id, tenant_id=tenant_id,
                                                changed=changed).model_dump())


@router.post(
    "/servers/{service_id}/restart",
    response_model=MCPServerActionResponse,
    summary="Restart one MCP server",
    responses={200: {"description": "The server's running seats are ended; its next call starts a new one"},
               400: {"description": "No organization named"},
               403: {"description": "Not a platform admin"}},
)
async def restart_mcp_server(
    service_id: str,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> JSONResponse:
    """End one server's running seats for an organization; its next call starts a new one."""
    return await _server_action("restart", service_id, scope, principal)


@router.post(
    "/servers/{service_id}/disable",
    response_model=MCPServerActionResponse,
    summary="Disable one MCP server",
    responses={200: {"description": "The server is disabled for the organization"},
               400: {"description": "No organization named"},
               403: {"description": "Not a platform admin"}},
)
async def disable_mcp_server(
    service_id: str,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> JSONResponse:
    """Disable one server for an organization: its tools leave the workers and its seats are ended."""
    return await _server_action("disable", service_id, scope, principal)


@router.post(
    "/servers/{service_id}/enable",
    response_model=MCPServerActionResponse,
    summary="Enable one MCP server",
    responses={200: {"description": "The server is enabled for the organization"},
               400: {"description": "No organization named"},
               403: {"description": "Not a platform admin"}},
)
async def enable_mcp_server(
    service_id: str,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> JSONResponse:
    """Enable a disabled server for an organization: its tools return to the workers."""
    return await _server_action("enable", service_id, scope, principal)


# ---------------------------------------------------------------------------
# A server's question to the person during a tool call
# ---------------------------------------------------------------------------


class AskAnswerRequest(BaseModel):
    """The person's answer to a question an MCP server asked while one of its tools ran."""

    action: str = Field(..., description="accept (with content) or decline",
                        json_schema_extra={"example": "accept"})
    content: Dict[str, Any] = Field(
        default_factory=dict,
        description="The answer's fields, as the question named them; empty for a decline",
        json_schema_extra={"example": {"environment": "staging"}})


class AskAnswerResponse(BaseModel):
    """What became of an answer."""

    status: str = Field(..., description="answered", json_schema_extra={"example": "answered"})
    ask_id: str = Field(..., description="The question's id", json_schema_extra={"example": "5f0c..."})
    action: str = Field(..., description="accept or decline", json_schema_extra={"example": "accept"})


_ASK_STATUS = {"not_found": 404, "not_yours": 403, "closed": 409, "invalid": 422}


@router.post(
    "/asks/{ask_id}",
    response_model=AskAnswerResponse,
    summary="Answer a question an MCP server asked during a tool call",
    responses={200: {"description": "The answer is recorded; the running call hands it to the server"},
               403: {"description": "The question belongs to another person's call"},
               404: {"description": "No such question, or it expired"},
               409: {"description": "The question was already answered"},
               422: {"description": "An action or content the question does not take"}},
)
async def answer_ask(
    ask_id: str,
    body: AskAnswerRequest,
    principal: Principal = Depends(get_authenticated_principal),
) -> JSONResponse:
    """Record the caller's answer to a question their running tool call's server asked them."""
    from ....core.mcp import asks

    from ..shared.identity import get_principal_context

    _project, tenant_id, _person = get_principal_context(principal)
    if not tenant_id:
        raise HTTPException(status_code=400, detail="No organization")
    try:
        await asyncio.to_thread(asks.answer, tenant_id, ask_id, principal_id=str(principal.id),
                                action=body.action, content=body.content)
    except asks.AskError as exc:
        raise HTTPException(status_code=_ASK_STATUS.get(exc.code, 400), detail=str(exc)) from exc
    return JSONResponse(AskAnswerResponse(status="answered", ask_id=ask_id, action=body.action).model_dump())


# ---------------------------------------------------------------------------
# Remote servers an organization adds (remote mcp bundles)
# ---------------------------------------------------------------------------


class TenantServerTool(BaseModel):
    """One tool of a remote server as reviewed: the text the model reads, whether it is on, and its rule."""

    name: str = Field(..., min_length=1, description="The tool's name as the server lists it",
                      json_schema_extra={"example": "create_issue"})
    title: Optional[str] = Field(default=None, description="The server's display title for the tool")
    description: str = Field(default="", description="The reviewed description: the text the model reads")
    inputSchema: Dict[str, Any] = Field(default_factory=dict, description="The tool's input schema as reviewed")
    annotations: Optional[Dict[str, Any]] = Field(default=None, description="The server's hints (readOnlyHint, ...)")
    state: str = Field(default="offered", pattern="^(offered|off|unfit)$",
                       description="offered (agents may use it), off, or unfit (too large to offer)")
    rule: str = Field(default="none", pattern="^(approve|none)$",
                      description="none: its calls run; approve: each call waits for approval")


class ListedTool(BaseModel):
    """A tool a remote server lists, as review shows it."""

    name: str = Field(..., description="The tool's name")
    title: Optional[str] = Field(default=None, description="The server's display title")
    description: str = Field(default="", description="The server's description, shown raw")
    inputSchema: Dict[str, Any] = Field(default_factory=dict, description="The tool's input schema")
    annotations: Optional[Dict[str, Any]] = Field(default=None, description="The server's hints")
    unfit: Optional[str] = Field(default=None, description="Why the tool cannot be offered, or null")
    change: Optional[str] = Field(default=None, description="For a server already on, what changed since its "
                                  "review: new, schema_changed or description_changed; null when nothing did",
                                  json_schema_extra={"example": "new"})


class RemoteServerProbeRequest(BaseModel):
    """A URL to look at before adding it."""

    url: str = Field(..., description="The server's https URL", json_schema_extra={"example": "https://mcp.linear.app/mcp"})


class RemoteServerSignIn(BaseModel):
    """Where an OAuth server signs in, and the client its sign-in uses."""

    issuer: str = Field(..., description="The authorization server", json_schema_extra={"example": "https://mcp.linear.app"})
    scopes: List[str] = Field(default_factory=list, description="The scopes a sign-in asks for")
    client: str = Field(..., description="metadata_document (this stack's client ID metadata document), dynamic "
                                         "(registered with the authorization server) or manual (the admin's own)",
                        json_schema_extra={"example": "dynamic"})
    revocation: bool = Field(default=False, description="True when the authorization server can revoke tokens")
    entry: str = Field(default="", description="The organization's Lockbox service the sign-in is, which each person "
                                               "connects: org_ and the server's id",
                       json_schema_extra={"example": "org_linear"})


class RemoteServerProbeResponse(BaseModel):
    """What the server asks for: no sign-in (with its tools), a key, or OAuth (and where it signs in)."""

    auth: str = Field(..., description="none | key | oauth")
    tools: List[ListedTool] = Field(default_factory=list, description="Its tools, when it needs no sign-in")
    oauth: Optional[RemoteServerSignIn] = Field(default=None, description="An OAuth server's sign-in")


class RemoteServerSignInRequest(BaseModel):
    """Set up an OAuth server's sign-in for the organization."""

    url: str = Field(..., description="The server's https URL", json_schema_extra={"example": "https://mcp.linear.app/mcp"})
    client_id: Optional[str] = Field(default=None, description="A client the admin registered with the provider; "
                                                               "needed only when the provider registers none itself")
    client_secret: Optional[str] = Field(default=None, description="That client's secret, when it has one")
    token_endpoint_auth_method: Optional[str] = Field(
        default=None, pattern="^(client_secret_basic|client_secret_post|none)$",
        description="How that client authenticates at the token endpoint; client_secret_basic with a secret, else none")
    scopes: Optional[List[str]] = Field(default=None, description="The scopes to ask for; the server's when omitted")


class TenantServerPackage(BaseModel):
    """A PyPI or npm package the platform builds the server's image from."""

    registry: str = Field(..., pattern="^(pypi|npm)$", description="pypi or npm", json_schema_extra={"example": "npm"})
    name: str = Field(..., min_length=1, description="The package's name",
                      json_schema_extra={"example": "@modelcontextprotocol/server-everything"})
    version: str = Field(..., min_length=1, description="One exact version", json_schema_extra={"example": "2.1.0"})
    bin: str = Field(default="", description="The package's executable to run; its only one, or the one named after "
                     "the package, when empty", json_schema_extra={"example": "mcp-server-everything"})


class TenantServerImage(BaseModel):
    """How a server in its own seat runs: an image by digest and the program it starts, or a PyPI or npm package
    the platform builds, with what it is given."""

    ref: str = Field(default="", description="The image by digest, on a registry this stack pulls from; empty for a "
                     "package", json_schema_extra={"example": "ghcr.io/acme/crm-mcp@sha256:" + "ab" * 32})
    package: Optional[TenantServerPackage] = Field(
        default=None, description="A PyPI or npm package to build the image from, in place of ref and command")
    signed_by: Optional[Dict[str, str]] = Field(
        default=None, description="The signer to verify: its certificate identity and OIDC issuer; the signature "
        "is recorded, not required, when omitted",
        json_schema_extra={"example": {"identity": "https://github.com/acme/crm/.github/workflows/release.yml@refs/tags/v1",
                                       "issuer": "https://token.actions.githubusercontent.com"}})
    command: str = Field(default="", description="The program the server's image runs; a package's is its "
                         "executable", json_schema_extra={"example": "crm-mcp"})
    args: List[str] = Field(default_factory=list, description="Its arguments, as given (no shell)")
    env: Dict[str, str] = Field(default_factory=dict, description="Plain environment values; a secret is the key")
    key_env: str = Field(default="", description="The environment variable the server's own key goes in; none "
                         "when empty", json_schema_extra={"example": "CRM_TOKEN"})
    size_class: str = Field(default="small", pattern="^(small|medium|large)$",
                            description="The seat it runs in: small, medium or large, up to the organization's "
                            "plan's largest")


class TenantServerListingRequest(BaseModel):
    """List a server's tools for review: a remote one with the key the admin typed (not stored), an image one by
    publishing a draft version (built, checked and listed; never installed)."""

    server_id: str = Field(..., description="The server id it will have", json_schema_extra={"example": "linear"})
    kind: str = Field(default="remote", pattern="^(remote|image)$", description="remote (a URL) or image")
    url: str = Field(default="", description="A remote server's https URL")
    image: Optional[TenantServerImage] = Field(default=None, description="An image server's image and program")
    auth: str = Field(default="none", pattern="^(none|key|oauth)$",
                      description="none, key, or oauth (listed with the admin's own connected account)")
    key: Optional[str] = Field(default=None, description="The key to list with; the stored key when omitted")
    key_header: Optional[str] = Field(default=None, description="The header the key goes in (Authorization: Bearer)")


class TenantServerListingResponse(BaseModel):
    """The server's tools, for review."""

    tools: List[ListedTool] = Field(default_factory=list, description="Every tool the server lists")
    removed: List[str] = Field(default_factory=list, description="For a server already on, the turned-on tools it "
                               "no longer lists", json_schema_extra={"example": ["delete_issue"]})


class TenantServerRequest(BaseModel):
    """Turn on or change a server: a remote one's URL and sign-in or an image one's image and program, who shares
    it and its reviewed tools."""

    kind: str = Field(default="remote", pattern="^(remote|image)$", description="remote (a URL) or image")
    url: str = Field(default="", description="A remote server's https URL",
                     json_schema_extra={"example": "https://mcp.linear.app/mcp"})
    image: Optional[TenantServerImage] = Field(default=None, description="An image server's image and program")
    auth: str = Field(default="none", pattern="^(none|key|oauth)$",
                      description="none, key, or oauth (its sign-in set up and the admin's account connected first); "
                      "an image server signs in with its key when image.key_env names one")
    key: Optional[str] = Field(default=None, description="The key, stored once a listing with it succeeds; "
                                                         "the stored key when omitted")
    key_header: Optional[str] = Field(default=None, description="The header the key goes in; Authorization (Bearer) "
                                                                "when omitted")
    visibility: str = Field(default="tenant", pattern="^(tenant|project|user)$",
                            description="Who shares an instance. tenant: the whole organization; project: each "
                                        "project; user: each person in a project. An OAuth server is always user")
    lifecycle_duration: str = Field(
        default="idle_timeout", pattern="^(idle_timeout|conversation)$",
        description="How long an instance lives. idle_timeout: shared and released when idle; conversation: one per "
                    "conversation, released as it goes idle (each active conversation runs one)")
    tools: List[TenantServerTool] = Field(..., description="Every listed tool with its state and rule")
    description: Optional[str] = Field(default=None, description="A short description shown with the server")
    trust_changes: Optional[bool] = Field(
        default=None,
        description="Whether the organization trusts this server to change its tools while it runs. true: what "
                    "the running server lists is offered without a review (a new tool at once, a changed tool as "
                    "the server describes it), except the tools this review turns off; for a server with one "
                    "instance per person each person is offered what their own server lists. A call to a tool "
                    "no review read asks an approver first unless a tool policy rule names the tool or its "
                    "server. false: the server is held to this review. Kept when omitted; a first "
                    "install is not trusted. A change writes its own Audit row and ends the server's running seats",
        json_schema_extra={"example": False})
    questions: Optional[bool] = Field(
        default=None,
        description="Whether this server may ask a person a question while one of its tools runs. true: the "
                    "person whose call it is sees the server's question on the call and may answer or decline. "
                    "false: its questions are declined for them. Kept when omitted; a first install may ask. "
                    "A change writes its own Audit row",
        json_schema_extra={"example": True})


class TenantServerImportRequest(BaseModel):
    """An MCP Registry server.json to start adding a server from."""

    server_json: Dict[str, Any] = Field(..., description="The server.json, as the MCP Registry publishes it",
                                        json_schema_extra={"example": {"name": "io.github.acme/crm-mcp",
                                                                       "description": "CRM", "version": "1.2.0"}})


class TenantServerImportChoice(BaseModel):
    """One way to add the server the file describes: a remote or an image, with what it still needs."""

    kind: str = Field(..., description="remote or image")
    label: str = Field(..., description="What the file names, e.g. 'oci ghcr.io/acme/crm-mcp:1.2.0'")
    supported: bool = Field(..., description="False when it cannot be added here (why_not says why)")
    why_not: str = Field(default="", description="Why it cannot be added, when it cannot")
    url: str = Field(default="", description="A remote's URL")
    auth: str = Field(default="none", description="A remote's sign-in: none or key (a secret header)")
    key_header: str = Field(default="", description="The header a remote's key goes in, when not Authorization")
    image: Optional[TenantServerImage] = Field(default=None, description="A server in its own seat: its image (resolved to "
                                               "its digest) or package, program, arguments, environment and key variable")
    source: Optional[Dict[str, str]] = Field(default=None, description="The package as the file names it "
                                             "(registry_type, identifier, version)")
    needs: List[str] = Field(default_factory=list, description="What the person adding it still fills in")


class TenantServerImportResponse(BaseModel):
    """The server the file describes and the ways to add it."""

    name: str = Field(..., description="The registry name; never used as the id")
    title: str = Field(default="", description="Its title")
    description: str = Field(..., description="Its description")
    version: str = Field(..., description="Its version")
    suggested_id: str = Field(default="", description="An id derived from its name, to check like any id")
    choices: List[TenantServerImportChoice] = Field(default_factory=list, description="Remotes first, then packages")


class ImageResolveRequest(BaseModel):
    """An image reference, by tag or digest, on a registry this stack pulls from."""

    ref: str = Field(..., description="The image", json_schema_extra={"example": "ghcr.io/acme/crm-mcp:1.2.0"})


class ImageResolveResponse(BaseModel):
    """The digest the reference names and the program the image declares."""

    ref: str = Field(..., description="The image by digest")
    digest: str = Field(..., description="Its digest (an index's, for a multi-platform image)")
    tag: str = Field(default="", description="The tag it was named by, if any")
    command: str = Field(default="", description="The first word of its entrypoint and command, if it declares one")
    args: List[str] = Field(default_factory=list, description="The rest of its entrypoint and command")


class TenantServerKeyRequest(BaseModel):
    """A new key for a key server."""

    key: str = Field(..., min_length=1, description="The key, stored once a listing with it succeeds")


class TenantServerEntry(BaseModel):
    """An organization's own server, remote or image: its newest reviewed version and whether it is on."""

    server_id: str = Field(..., description="The server id; its tools are mcp.<server_id>.<tool>")
    version: str = Field(..., description="Its newest reviewed version")
    kind: str = Field(default="remote", description="remote (a URL) or image")
    url: str = Field(default="", description="A remote server's URL")
    image: Optional[Dict[str, Any]] = Field(
        default=None, description="A server in its own seat: its image (ref, signed_by) or package (registry, name, "
        "version, bin), program (command, args, env), key_env, size_class, the signature an image's publish "
        "recorded (status: verified, signed, unsigned or unchecked) and a package's build (packages, findings)")
    auth: str = Field(..., description="none | key | oauth")
    key_header: str = Field(default="", description="The header its key goes in, when not Authorization")
    visibility: str = Field(..., description="Who shares an instance: tenant | project | user")
    lifecycle_duration: str = Field(default="idle_timeout",
                                    description="How long an instance lives: idle_timeout | conversation")
    tools: List[TenantServerTool] = Field(default_factory=list, description="Its reviewed tools")
    enabled: bool = Field(..., description="True when the newest version is installed")
    key_stored: bool = Field(default=False, description="True when a key server's key is stored")
    sign_in: Optional[Dict[str, Any]] = Field(default=None, description="An OAuth server's authorization server, "
                                                                        "scopes and client kind")
    connected: Optional[int] = Field(default=None, description="For an OAuth server, how many people have connected "
                                     "their own account (no names); null for other servers",
                                     json_schema_extra={"example": 4})
    trust_changes: bool = Field(
        default=False, description="True when the organization trusts the server to change its tools while it "
        "runs: what the running server lists is offered without a review, except the tools turned off",
        json_schema_extra={"example": False})
    questions: bool = Field(
        default=True, description="False when the organization keeps the server from asking people questions "
        "while one of its tools runs", json_schema_extra={"example": True})
    changes: Optional[Dict[str, List[str]]] = Field(
        default=None, description="What the server's listings changed since the installed version's review, tool "
        "names by kind. For a server held to its review: new and schema_changed are held, removed are not offered, "
        "description_changed are offered with the reviewed text. For a server trusted to change, the report is "
        "what it changed and offers. Null when nothing did. Turning it on again after a review clears it",
        json_schema_extra={"example": {"new": ["archive_issue"], "description_changed": ["create_issue"]}})
    size_classes: List[str] = Field(
        default_factory=list, description="The seat classes a server in its own seat (image.size_class) may run in for the organization, smallest first: "
        "up to its plan's largest", json_schema_extra={"example": ["small", "medium"]})
    plan_max_size_class: str = Field(default="", description="The largest seat class the organization's plan allows",
                                     json_schema_extra={"example": "medium"})


class TenantServersResponse(BaseModel):
    """The organization's own servers, and the seat classes a server it adds may run in."""

    servers: List[TenantServerEntry] = Field(default_factory=list, description="Each server, remote and image")
    size_classes: List[str] = Field(
        default_factory=list, description="The seat classes a server added in its own seat may run in for the organization, smallest first: "
        "up to its plan's largest", json_schema_extra={"example": ["small", "medium"]})
    plan_max_size_class: str = Field(default="", description="The largest seat class the organization's plan allows",
                                     json_schema_extra={"example": "medium"})


class _Deployer:
    """The deploy commands an admin's change runs, as ``/api/v1/deploy`` runs them, under the caller's name.

    Implements ``tenant_server_admin.Deployer``; a failed command raises the HTTP error ``/api/v1/deploy``
    answers with.
    """

    def __init__(self, principal: Principal) -> None:
        self.principal = principal

    async def _run(self, command: Any, data: Any, operation: str) -> Dict[str, Any]:
        from . import deploy as deploy_api

        outcome = await deploy_api._invoke_async(deploy_api._make_command(command, data, conversation_id="",
                                                                          principal=self.principal))
        if operation == "Publish":
            return deploy_api._publish_outcome(outcome, operation=operation)
        return deploy_api._command_data(outcome, operation=operation)

    async def publish(self, data: Any) -> Dict[str, Any]:
        from ....core.bundles.deploy import deploy_bundle_upload

        return await self._run(deploy_bundle_upload, data, "Publish")

    async def install(self, data: Any) -> Dict[str, Any]:
        from ....core.bundles.deploy import install_bundle

        return await self._run(install_bundle, data, "Install")

    async def undeploy(self, data: Any) -> Dict[str, Any]:
        from ....core.bundles.deploy import undeploy_bundle

        return await self._run(undeploy_bundle, data, "Undeploy")

    async def announce_tools(self, data: Any) -> Dict[str, Any]:
        from ....core.commands.builtin.tenancy import announce_mcp_tools_changed

        return await self._run(announce_mcp_tools_changed, data, "Tool search update")


def deployer_for(principal: Principal) -> _Deployer:
    """The deploy commands a change by ``principal`` runs (for ``tenant_server_admin`` and ``gallery``)."""
    return _Deployer(principal)


def admin_tenant(
    tenant_id: Optional[str] = Query(None, description="The organization; the caller's own when omitted"),
    principal: Principal = Depends(get_authenticated_principal),
) -> str:
    """The organization a tenant-server or gallery request acts on: the caller's own, or the one named when the
    caller is its tenant admin (or a platform admin); 403 otherwise."""
    return require_tenant_admin(principal, tenant_id)


def _http_error(exc: Exception) -> HTTPException:
    """The HTTP answer for a failed tenant-server or gallery request: a refusal's own status and reason (422 for an
    image or server.json that cannot be read), else 500 with the reason, logged."""
    from ....core.mcp.image_registry import ImageRegistryError
    from ....core.mcp.server_json import ServerJsonError
    from ....core.mcp.tenant_server_admin import TenantServerError

    if isinstance(exc, TenantServerError):
        return HTTPException(status_code=exc.status, detail=str(exc))
    if isinstance(exc, (ImageRegistryError, ServerJsonError)):
        return HTTPException(status_code=422, detail=str(exc))
    logger.error("mcp_tenant_server_request_failed", error=str(exc), error_type=type(exc).__name__, exc_info=True)
    return HTTPException(status_code=500, detail=f"The request failed: {exc}")


@contextmanager
def _answering_errors() -> Iterator[None]:
    """Turn what a tenant-server or gallery request raises into its HTTP answer (``_http_error``); an
    ``HTTPException`` passes as it is."""
    try:
        yield
    except HTTPException:
        raise
    except Exception as exc:
        raise _http_error(exc) from exc


def _entry(found: Dict[str, Any]) -> TenantServerEntry:
    tools = [TenantServerTool(**{k: v for k, v in t.items() if k in TenantServerTool.model_fields})
             for t in found["tools"]]
    return TenantServerEntry(**{**found, "tools": tools})


def _vault() -> Any:
    from .vault import get_vault_service

    return get_vault_service()


def _choice(body: Any) -> Any:
    """A listing or turn-on request as ``tenant_server_admin.ServerChoice``."""
    from ....core.mcp.tenant_server_admin import ServerChoice

    tools = getattr(body, "tools", None)
    return ServerChoice(
        kind=body.kind, url=body.url, image=body.image.model_dump() if body.image else None, auth=body.auth,
        key=body.key, key_header=body.key_header or "", visibility=getattr(body, "visibility", "tenant"),
        lifetime=getattr(body, "lifecycle_duration", "idle_timeout"),
        tools=[t.model_dump(exclude_none=True) for t in tools] if tools is not None else None,
        description=getattr(body, "description", None) or "",
        trust_changes=getattr(body, "trust_changes", None), questions=getattr(body, "questions", None))


@router.get(
    "/tenant-servers",
    response_model=TenantServersResponse,
    summary="List the organization's own MCP servers",
    responses={200: {"description": "Each server, remote and image"}, 403: {"description": "Needs tenant-admin"}},
)
async def list_tenant_servers(tenant: str = Depends(admin_tenant)) -> TenantServersResponse:
    """The organization's own servers: each one's newest reviewed version, how it runs and signs in, its tools and
    whether it is on; and the seat classes a server in its own seat may run in under the organization's plan."""
    from ....core.mcp import tenant_server_admin as admin

    vault = _vault()
    with _answering_errors():
        found = await asyncio.to_thread(
            lambda: [admin.sign_in_state(vault, tenant, s) for s in admin.tenant_servers(tenant)])
        sizes = await asyncio.to_thread(admin.size_choice, tenant)
        return TenantServersResponse(servers=[_entry(s) for s in found], **sizes)


@router.post(
    "/tenant-servers/probe",
    response_model=RemoteServerProbeResponse,
    summary="Look at a remote MCP server's URL",
    responses={200: {"description": "The sign-in it asks for"}, 403: {"description": "Needs tenant-admin"},
               422: {"description": "The URL is refused or the server could not be reached; detail says why"}},
)
async def probe_remote_server(
    body: RemoteServerProbeRequest,
    request: Request,
    tenant: str = Depends(admin_tenant),
) -> RemoteServerProbeResponse:
    """Check the URL and ask the server, without signing in, what it needs: nothing, a key, or OAuth."""
    from ....core.mcp import tenant_server_admin as admin

    with _answering_errors():
        found = await admin.probe(body.url, base_url=public_base_url(request))
    return RemoteServerProbeResponse(auth=found.auth, tools=[ListedTool(**t) for t in found.tools],
                                     oauth=RemoteServerSignIn(**found.oauth) if found.oauth else None)


@router.post(
    "/tenant-servers/{server_id}/sign-in",
    response_model=RemoteServerSignIn,
    summary="Set up a remote MCP server's OAuth sign-in",
    responses={200: {"description": "Stored; connect an account next"}, 403: {"description": "Needs tenant-admin"},
               409: {"description": "The provider registers no clients: enter a client id"},
               422: {"description": "The id or URL is refused, or the sign-in cannot be used; detail says why"}},
)
async def set_remote_server_sign_in(
    server_id: str,
    body: RemoteServerSignInRequest,
    request: Request,
    tenant: str = Depends(admin_tenant),
    principal: Principal = Depends(get_authenticated_principal),
) -> RemoteServerSignIn:
    """Find the server's authorization server, choose the client, store the organization's sign-in, and write it as
    the organization's Lockbox service ``org_<server_id>``."""
    from ....core.mcp import tenant_server_admin as admin

    manual = {"client_id": body.client_id, "client_secret": body.client_secret,
              "token_endpoint_auth_method": body.token_endpoint_auth_method} if body.client_id else None
    with _answering_errors():
        refusal = admin.server_id_refusal(server_id)
        if refusal:
            raise HTTPException(status_code=422, detail=refusal)
        found = await admin.prepare_sign_in(_vault(), tenant, server_id, body.url,
                                            base_url=public_base_url(request), actor=principal.id,
                                            manual_client=manual, scopes=body.scopes)
    return RemoteServerSignIn(**found)


@router.post(
    "/tenant-servers/review-listing",
    response_model=TenantServerListingResponse,
    summary="List a server's tools for review",
    responses={200: {"description": "Every tool it lists"}, 403: {"description": "Needs tenant-admin"},
               422: {"description": "The URL or an image server's seat class (above the organization's plan's "
                                    "largest) is refused, or the server could not be listed; detail says why"}},
)
async def review_listing(
    body: TenantServerListingRequest,
    tenant: str = Depends(admin_tenant),
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantServerListingResponse:
    """List the server and show each tool raw and why it cannot be offered.

    A remote server is listed with the key given (or stored); an image server by publishing a draft version, which
    copies and checks its image and lists it in a seat of the organization's own.
    """
    from ....core.mcp import tenant_server_admin as admin

    with _answering_errors():
        tools, removed = await admin.review_listing(deployer_for(principal), _vault(), tenant, body.server_id,
                                                    _choice(body), actor=principal.id,
                                                    project_id=principal.project_id)
    return TenantServerListingResponse(tools=[ListedTool(**t) for t in tools], removed=removed)


@router.post(
    "/tenant-servers/resolve-image",
    response_model=ImageResolveResponse,
    summary="Resolve an image to its digest and the program it declares",
    responses={200: {"description": "Resolved"}, 403: {"description": "Needs tenant-admin"},
               422: {"description": "The image could not be read; detail says why"}},
)
async def resolve_tenant_image(body: ImageResolveRequest, tenant: str = Depends(admin_tenant)) -> ImageResolveResponse:
    """Read the image's registry anonymously: the digest its tag names and its entrypoint and command, nothing pulled."""
    from ....core.mcp.image_registry import default_program, resolve_image
    from ....core.mcp.remote_bridge import allow_private

    with _answering_errors():
        found = await resolve_image(body.ref, allow_private=allow_private())
    command, args = default_program(found["entrypoint"], found["cmd"])
    return ImageResolveResponse(ref=found["ref"], digest=found["digest"], tag=found["tag"], command=command,
                                args=args)


@router.post(
    "/tenant-servers/import",
    response_model=TenantServerImportResponse,
    summary="Read an MCP Registry server.json into the ways to add its server",
    responses={200: {"description": "The server and its choices"}, 403: {"description": "Needs tenant-admin"},
               422: {"description": "The file is not a server.json; detail says why"}},
)
async def import_server_json(
    body: TenantServerImportRequest,
    tenant: str = Depends(admin_tenant),
) -> TenantServerImportResponse:
    """Each remote and package the file names as a choice the drawer starts from; an image's tag is resolved to its
    digest, and its own entrypoint is the default program. Nothing is added or published."""
    from ....core.mcp.image_registry import ImageRegistryError, default_program, resolve_image
    from ....core.mcp.remote_bridge import allow_private
    from ....core.mcp.server_json import read_server_json

    with _answering_errors():
        found = read_server_json(body.server_json)
    for choice in found["choices"]:
        image = choice.get("image")
        if choice["kind"] != "image" or not choice["supported"] or not image or image.get("package"):
            continue
        try:
            resolved = await resolve_image(image["ref"], allow_private=allow_private())
        except ImageRegistryError as exc:
            choice.update(supported=False, why_not=str(exc))
            continue
        # The file's package arguments take the place of the image's own command, as docker run's do.
        command, args = default_program(resolved["entrypoint"], image["args"] or resolved["cmd"])
        image.update(ref=resolved["ref"], command=command, args=args)
        if not command:
            choice["needs"].append("the program the image runs: it declares no entrypoint or command")
    return TenantServerImportResponse(**{**found, "choices": [TenantServerImportChoice(**c) for c in found["choices"]]})


@router.get(
    "/tenant-servers/{server_id}",
    response_model=TenantServerEntry,
    summary="One of the organization's own MCP servers",
    responses={200: {"description": "The server"}, 403: {"description": "Needs tenant-admin"},
               404: {"description": "No such server"}},
)
async def get_tenant_server(server_id: str, tenant: str = Depends(admin_tenant)) -> TenantServerEntry:
    """The server's newest version, URL, sign-in, reviewed tools and whether it is on."""
    from ....core.mcp import tenant_server_admin as admin

    vault = _vault()
    with _answering_errors():
        found = await asyncio.to_thread(admin.tenant_server, tenant, server_id)
        if found is None:
            raise HTTPException(status_code=404, detail=f"No server {server_id!r}")
        return _entry(await asyncio.to_thread(admin.sign_in_state, vault, tenant, found))


@router.put(
    "/tenant-servers/{server_id}",
    response_model=TenantServerEntry,
    summary="Turn on or change one of the organization's own MCP servers",
    responses={200: {"description": "Published and installed"}, 403: {"description": "Needs tenant-admin"},
               409: {"description": "The organization has as many servers of its own as it may, or an OAuth "
                                    "server's sign-in is not set up"},
               422: {"description": "The id, URL, key, review, instance scope or seat class (above the "
                                    "organization's plan's largest) is refused; detail says why"},
               500: {"description": "The publish failed; detail says why"}},
)
async def put_tenant_server(
    server_id: str,
    body: TenantServerRequest,
    tenant: str = Depends(admin_tenant),
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantServerEntry:
    """Check the reviewed tools still fit, store a new key, publish the version and set the review's rules.

    A remote server is listed again here; an image server's publish lists its version in a seat of the
    organization's own and refuses when a reviewed tool no longer fits, then its drafts are deleted. A server that signs in
    another way than before loses the old way's key, or its sign-in and members' tokens. ``trust_changes`` sets
    whether the organization trusts the server to change its tools while it runs; a change is audited and ends
    its seats.
    """
    from ....core.mcp import tenant_server_admin as admin

    vault = _vault()
    with _answering_errors():
        found = await admin.turn_on(deployer_for(principal), vault, tenant, server_id, _choice(body),
                                    actor=principal.id, project_id=principal.project_id)
        return _entry(await asyncio.to_thread(admin.sign_in_state, vault, tenant, found))


@router.post(
    "/tenant-servers/{server_id}/key",
    response_model=TenantServerEntry,
    summary="Set one of the organization's own MCP servers' key",
    responses={200: {"description": "Stored"}, 403: {"description": "Needs tenant-admin"},
               404: {"description": "No such key server"},
               422: {"description": "The server could not be listed with the key; detail says why"}},
)
async def set_tenant_server_key(
    server_id: str,
    body: TenantServerKeyRequest,
    tenant: str = Depends(admin_tenant),
    principal: Principal = Depends(get_authenticated_principal),
) -> TenantServerEntry:
    """Store the new key: a remote server's once a listing with it succeeds; an image server's at once (its next
    instance starts with it)."""
    from ....core.mcp import tenant_server_admin as admin

    vault = _vault()
    with _answering_errors():
        found = await admin.set_key(vault, tenant, server_id, body.key, actor=principal.id)
        return _entry(await asyncio.to_thread(admin.sign_in_state, vault, tenant, found))


@router.delete(
    "/tenant-servers/{server_id}",
    summary="Remove one of the organization's own MCP servers",
    responses={200: {"description": "Removed"}, 403: {"description": "Needs tenant-admin"},
               404: {"description": "No such server"},
               422: {"description": "An installed package depends on it, named"},
               500: {"description": "The removal failed"}},
)
async def delete_tenant_server(
    server_id: str,
    tenant: str = Depends(admin_tenant),
    principal: Principal = Depends(get_authenticated_principal),
) -> JSONResponse:
    """Uninstall the server, delete its versions, its key or sign-in (and every member's token), and its reviews' rules."""
    from ....core.mcp import tenant_server_admin as admin

    with _answering_errors():
        removed = await admin.remove(deployer_for(principal), _vault(), tenant, server_id, actor=principal.id)
    return JSONResponse(removed)


# --- The gallery: servers an organization installs from their publishers ---


class GalleryVersion(BaseModel):
    """One version of a publisher's MCP server as review shows it."""

    version: str = Field(..., description="The package version")
    auth: str = Field(..., description="How it signs in: oauth (each person), key or none")
    org_key: bool = Field(default=False, description="True when it signs in with the organization's own key, "
                          "which installing it asks for")
    tools: List[ListedTool] = Field(default_factory=list, description="Its tools as its publish listed them")
    floor: Dict[str, str] = Field(..., description="The widest instance scope it allows (visibility, lifecycle_duration)",
                                  json_schema_extra={"example": {"visibility": "user",
                                                                 "lifecycle_duration": "conversation"}})
    choices: List[Dict[str, str]] = Field(default_factory=list,
                                          description="Every instance scope an organization may choose, widest first")
    size_class: str = Field(default="small", description="The class an instance's seat runs in before the "
                            "organization chooses one: the version's minimum, else small",
                            json_schema_extra={"example": "small"})


class GalleryInstall(BaseModel):
    """The organization's install of a gallery server: its version and review, and any update."""

    version: str = Field(..., description="The version it runs")
    instance: Dict[str, str] = Field(default_factory=dict,
                                     description="The instance scope it chose; empty runs the package's own")
    tools_off: List[str] = Field(default_factory=list, description="The tools its review turned off")
    approve: List[str] = Field(default_factory=list, description="The tools whose calls wait for approval by its "
                                                                 "review's rule")
    trust_changes: bool = Field(
        default=False, description="True when the organization trusts the server to change its tools while it "
        "runs: what the running server lists is offered without a review, except the tools turned off",
        json_schema_extra={"example": False})
    questions: bool = Field(
        default=True, description="False when the organization keeps the server from asking people questions "
        "while one of its tools runs", json_schema_extra={"example": True})
    changes: Optional[Dict[str, List[str]]] = Field(
        default=None, description="What the server's running instances listed differently from the installed "
        "version's review, tool names by kind (new, removed, schema_changed, description_changed); null when "
        "nothing did", json_schema_extra={"example": {"new": ["browser_pdf"]}})
    follow: str = Field(..., description="pin (a newer version waits for review) or latest")
    key_stored: bool = Field(default=False, description="For a server that signs in with the organization's key, "
                             "True when it is stored")
    update: Optional[Dict[str, Any]] = Field(
        default=None, description="The publisher's newer version and what its tools changed against the review "
        "(new, removed, schema_changed, description_changed); null when it runs the newest",
        json_schema_extra={"example": {"version": "a1b2", "changes": {"new": ["browser_pdf"]}}})


class GalleryServer(BaseModel):
    """A server the organization may install from its publisher."""

    server_id: str = Field(..., description="The server id; its tools are mcp.<server_id>.<tool>")
    publisher: str = Field(..., description="The publisher; platform for the operator's servers")
    name: str = Field(..., description="Its display name")
    remote: bool = Field(default=False, description="True for a server reached at a URL")
    newest: GalleryVersion = Field(..., description="The newest version the organization may install")
    installed: Optional[GalleryInstall] = Field(default=None, description="The organization's install, or null")
    size_classes: List[str] = Field(
        default_factory=list, description="The seat classes an instance of the newest version may run in for the organization, smallest first: "
        "at or above the version's minimum, up to its plan's largest", json_schema_extra={"example": ["small", "medium"]})
    plan_max_size_class: str = Field(default="", description="The largest seat class the organization's plan allows",
                                     json_schema_extra={"example": "medium"})


class GalleryResponse(BaseModel):
    """The servers an organization may install from their publishers, the operator's first."""

    servers: List[GalleryServer] = Field(default_factory=list, description="Each server")


class GalleryInstallRequest(BaseModel):
    """Install a gallery server, or a newer version of it, with the organization's review."""

    version: str = Field(default="", description="The version reviewed; empty takes the newest")
    tools: List[TenantServerTool] = Field(..., description="Every tool of the version with its state and rule")
    visibility: Optional[str] = Field(default=None, pattern="^(tenant|project|user)$",
                                      description="Who shares an instance; the package's own when omitted")
    lifecycle_duration: Optional[str] = Field(default=None, pattern="^(permanent|idle_timeout|conversation)$",
                                              description="How long an instance lives; the package's own when omitted")
    key: Optional[str] = Field(default=None, description="The organization's key, for a server that signs in with "
                               "one; stored before the install, and kept when omitted")
    size_class: Optional[str] = Field(default=None, pattern="^(small|medium|large)?$",
                                      description="The size class each instance's seat runs in, at or above the "
                                      "server's min_size and within the plan; kept when omitted, empty for the "
                                      "server's own")
    trust_changes: Optional[bool] = Field(
        default=None,
        description="Whether the organization trusts this server to change its tools while it runs. true: what "
                    "the running server lists is offered without a review (a new tool at once, a changed tool as "
                    "the server describes it), except the tools this review turns off; for a server with one "
                    "instance per person each person is offered what their own server lists. A call to a tool "
                    "no review read asks an approver first unless a tool policy rule names the tool or its "
                    "server. false: the server is held to this review. Kept when omitted; a first "
                    "install is not trusted. A change writes its own Audit row and ends the server's running seats",
        json_schema_extra={"example": False})
    questions: Optional[bool] = Field(
        default=None,
        description="Whether this server may ask a person a question while one of its tools runs. true: the "
                    "person whose call it is sees the server's question on the call and may answer or decline. "
                    "false: its questions are declined for them. Kept when omitted; a first install may ask. "
                    "A change writes its own Audit row",
        json_schema_extra={"example": True})


@router.get(
    "/gallery",
    response_model=GalleryResponse,
    summary="List the MCP servers an organization may install from their publishers",
    responses={200: {"description": "The gallery"}, 403: {"description": "Needs tenant-admin"}},
)
async def list_gallery(tenant: str = Depends(admin_tenant)) -> GalleryResponse:
    """The operator's servers and other publishers' open to the organization, with its installs and updates."""
    from ....core.mcp import gallery

    vault = _vault()
    with _answering_errors():
        found = await asyncio.to_thread(lambda: gallery.with_key_state(vault, tenant, gallery.gallery(tenant)))
    return GalleryResponse(servers=[GalleryServer(**s) for s in found])


@router.put(
    "/gallery/{server_id}",
    response_model=GalleryServer,
    summary="Install a gallery MCP server, or its newer version, with the organization's review",
    responses={200: {"description": "Installed"}, 403: {"description": "Needs tenant-admin"},
               404: {"description": "No such server in the organization's gallery"},
               422: {"description": "The review names a tool the version does not list, a scope wider than "
                                    "the package allows, a seat class above the organization's plan's largest, "
                                    "or no key for a server that signs in with the organization's key; detail "
                                    "says why"},
               500: {"description": "The install failed; detail says why"}},
)
async def install_gallery_server(
    server_id: str,
    body: GalleryInstallRequest,
    tenant: str = Depends(admin_tenant),
    principal: Principal = Depends(get_authenticated_principal),
) -> GalleryServer:
    """Install the publisher's version as it is, with the tools the review turned on, their rules and the instance
    scope chosen; it stays on that version until a newer one is reviewed. A server that signs in with the
    organization's key needs it, given here or stored by an earlier install. ``trust_changes`` sets whether the
    organization trusts the server to change its tools while it runs; a change is audited and ends its seats."""
    from ....core.mcp import gallery

    with _answering_errors():
        installed = await gallery.install_reviewed(
            deployer_for(principal), _vault(), tenant, server_id, [t.model_dump() for t in body.tools],
            actor=principal.id, key=body.key, version=body.version, visibility=body.visibility,
            lifecycle_duration=body.lifecycle_duration, size_class=body.size_class,
            trust_changes=body.trust_changes, questions=body.questions)
    return GalleryServer(**installed)


@router.delete(
    "/gallery/{server_id}",
    summary="Remove a gallery MCP server from the organization",
    responses={200: {"description": "Removed"}, 403: {"description": "Needs tenant-admin"},
               404: {"description": "The organization does not run it"},
               422: {"description": "An installed package depends on it, named"},
               500: {"description": "The removal failed"}},
)
async def remove_gallery_server(
    server_id: str,
    tenant: str = Depends(admin_tenant),
    principal: Principal = Depends(get_authenticated_principal),
) -> JSONResponse:
    """Uninstall it for the organization (the publisher's package stays in the gallery), drop its review's rules
    and delete the organization's key for it, when it took one."""
    from ....core.mcp import gallery

    with _answering_errors():
        removed = await gallery.remove(deployer_for(principal), _vault(), tenant, server_id, actor=principal.id)
    return JSONResponse(removed)
