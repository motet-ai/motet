"""
Motet - The organization's lockbox API, for its admins

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    The organization's own Lockbox entries, for its admins (Manage's
    Organization lockbox, ``motet lockbox org``). An organization entry is
    a token a tenant admin saves for the organization, from a service's
    definition, for every project or for one project. It acts as the
    account the service's check names (a bot or team account), and its
    value is returned to no one, the admin included.

    Each entry lists what may use it: "Used by" (each installed MCP server
    that reads it, with the admin's switch for the request's project) and
    "Shared with" (each service principal an installed bundle declares
    under ``run_as`` that it is used as; ``service_changed`` on a share
    made for an earlier version of the organization's own service, or for
    none, which gives nothing until it is shared again). "Needs you" lists entries that
    need a new token and the calls a service principal made that no share
    allowed. A server whose key is its own vault row is listed beside them
    as an organization entry used by that one server.

    Every change writes its Audit row first (``api.organization_entry_saved``,
    ``api.organization_entry_removed``, ``api.organization_entry_use_set``,
    ``api.organization_entry_shared``, ``api.organization_entry_unshared``,
    ``api.organization_entry_checked``);
    if the row cannot be written nothing changes (503).

Dependencies:
    - motet.core.security.lockbox_org: the organization's entries, uses, shares, check and server keys
    - motet.core.security.lockbox_shares: shares, the refused calls, and which principals the installed bundles
      declare
    - motet.core.bundles.run_as: the service principals the installed bundles declare
    - motet.core.audit.events: the Audit row of a change
    - motet.interfaces.api.shared.auth / scope: the organization's admin, and the organization in scope

Usage:
    from motet.interfaces.api.v1.lockbox_organization import router

    GET    /api/v1/lockbox/organization
    PUT    /api/v1/lockbox/organization/entries/github             {"token": "...", "every_project": true}
    POST   /api/v1/lockbox/organization/entries/github/check
    DELETE /api/v1/lockbox/organization/entries/github?scope=organization
    PUT    /api/v1/lockbox/organization/entries/github/uses/mcp:github    {"on": true}
    PUT    /api/v1/lockbox/organization/entries/github/shares             {"principal": "triage/bot", "shared": true}

Notes:
    - The organization's admin manages their own organization; a platform
      admin names any organization through the request's scope. Uses and
      shares are for the request's project.
    - No route returns a value. A row carries the account the entry acts
      as and the token's last four: the entry is the organization's own.
    - A share names a service principal an installed bundle declares under
      ``run_as``; any other name is 400. Sharing needs an entry the project
      uses (409) and allows no server: each server's use is the admin's own
      switch. A check rewrites the stored row, so it writes an Audit row
      first too.
    - Replacing or removing an entry, and switching off a server that acts
      as the organization, ends that server's seats, so none keeps the old
      value.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, SecretStr

from ....core.types import Principal
from ..shared.auth import get_current_principal, require_tenant_admin
from ..shared.identity import get_principal_context
from ..shared.scope import ManageAppScope, get_manage_app_scope

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/lockbox/organization", tags=["lockbox"])

ENTRY_SAVED = "api.organization_entry_saved"
ENTRY_REMOVED = "api.organization_entry_removed"
ENTRY_USE_SET = "api.organization_entry_use_set"
ENTRY_SHARED = "api.organization_entry_shared"
ENTRY_UNSHARED = "api.organization_entry_unshared"
ENTRY_CHECKED = "api.organization_entry_checked"

SCOPE_PROJECT = "project"
SCOPE_ORGANIZATION = "organization"


class OrgEntryUse(BaseModel):
    """An installed MCP server that can use the organization's entry, and the admin's switch for it in the
    request's project."""

    consumer: str = Field(..., description="The server, mcp:{server}", json_schema_extra={"example": "mcp:github"})
    server_id: str = Field(..., description="The server's id", json_schema_extra={"example": "github"})
    title: str = Field(..., description="The server's name", json_schema_extra={"example": "GitHub"})
    acts_as: str = Field(..., description="organization: the server acts as the organization and reads the entry "
                         "itself; caller: the server acts as each caller and uses the entry only for a service "
                         "principal it is shared with", json_schema_extra={"example": "caller"})
    on: bool = Field(..., description="True when the admin allowed it in the request's project",
                     json_schema_extra={"example": True})
    recorded: bool = Field(..., description="False when no admin has answered for it in this project yet",
                           json_schema_extra={"example": True})
    by: str = Field(default="", description="The admin who last switched it in this project",
                    json_schema_extra={"example": "ada"})
    service_changed: bool = Field(default=False, description="True when the admin allowed it before the "
                                  "organization changed where its own service sends the credential: it uses "
                                  "nothing until an admin allows it again (approve_changed)",
                                  json_schema_extra={"example": False})


class OrgEntryShare(BaseModel):
    """A service principal the organization's entry is used as, in one project."""

    principal: str = Field(..., description="The service principal", json_schema_extra={"example": "triage/bot"})
    project_id: str = Field(..., description="The project the share holds in", json_schema_extra={"example": "default"})
    bundle: str = Field(..., description="The installed bundle that declares it under run_as now; empty when none "
                        "does any more (the share then gives nothing)", json_schema_extra={"example": "triage"})
    by: str = Field(..., description="The admin who shared it", json_schema_extra={"example": "ada"})
    since: float = Field(..., description="When it was shared (epoch seconds)",
                         json_schema_extra={"example": 1794000000.0})
    service_changed: bool = Field(default=False, description="True when the organization's own service was made "
                                  "again, or the share names no version of it: the share gives nothing until an "
                                  "admin shares it again", json_schema_extra={"example": False})


class OrgEntryRow(BaseModel):
    """One organization entry as its admin sees it: never the value."""

    entry: str = Field(..., description="The service's id", json_schema_extra={"example": "github"})
    title: str = Field(..., description="The service's name", json_schema_extra={"example": "GitHub"})
    source: str = Field(default="platform", description="platform or organization: whose definition the service is",
                        json_schema_extra={"example": "platform"})
    state: str = Field(..., description="connected, needs_connection (no entry) or needs_reconnect",
                       json_schema_extra={"example": "connected"})
    kind: str = Field(default="", description="token, or empty with no entry", json_schema_extra={"example": "token"})
    scope: str = Field(default="", description="organization (every project) or project (this project's own)",
                       json_schema_extra={"example": "organization"})
    project_id: Optional[str] = Field(default=None, description="The project a project's own entry belongs to",
                                      json_schema_extra={"example": None})
    account: str = Field(default="", description="The account the entry acts as, from the service's check",
                         json_schema_extra={"example": "acme-bot"})
    last4: str = Field(default="", description="The token's last four characters", json_schema_extra={"example": "4f2a"})
    expires_at: Optional[str] = Field(default=None, description="When the token expires, where the service says",
                                      json_schema_extra={"example": None})
    checked_at: Optional[str] = Field(default=None, description="When the token was last checked",
                                      json_schema_extra={"example": "2026-11-20T09:00:00Z"})
    reconnect_reason: str = Field(default="", description="Why the entry needs a new token: check_failed, expired, "
                                  "unreadable or organization_changed_service", json_schema_extra={"example": ""})
    made_by: str = Field(default="", description="The admin who saved the token", json_schema_extra={"example": "ada"})
    made_at: Optional[str] = Field(default=None, description="When the token was saved",
                                   json_schema_extra={"example": "2026-11-20T09:00:00Z"})
    used_by: List[OrgEntryUse] = Field(default_factory=list, description="The installed servers that can use it")
    shared_with: List[OrgEntryShare] = Field(default_factory=list, description="The service principals it is used "
                                             "as, in the request's project")
    replaces: Optional[Dict[str, Any]] = Field(default=None, description="The entry for every project, when this "
                                               "project uses its own in its place: its account, last four and "
                                               "state", json_schema_extra={"example": None})


class ServerKeyRow(BaseModel):
    """A server whose key is its own vault row, listed as an organization entry used by that one server."""

    entry: str = Field(..., description="The key's vault id", json_schema_extra={"example": "mcp_server:linear:key"})
    server_id: str = Field(..., description="The server", json_schema_extra={"example": "linear"})
    title: str = Field(..., description="The server's name", json_schema_extra={"example": "Linear"})
    used_by: List[str] = Field(..., description="What reads it: the server alone",
                               json_schema_extra={"example": ["mcp:linear"]})


class NeedsYouRow(BaseModel):
    """Something only an admin can fix: an entry that needs a new token, or a call no share allowed."""

    what: str = Field(..., description="reconnect (the entry needs a new token) or share (a service principal "
                      "called for the entry and none is shared with it)", json_schema_extra={"example": "share"})
    entry: str = Field(..., description="The service", json_schema_extra={"example": "github"})
    title: str = Field(..., description="The service's name", json_schema_extra={"example": "GitHub"})
    principal: str = Field(default="", description="The service principal that called",
                           json_schema_extra={"example": "triage/bot"})
    bundle: str = Field(default="", description="The installed bundle that declares it",
                        json_schema_extra={"example": "triage"})
    consumer: str = Field(default="", description="The server it called", json_schema_extra={"example": "mcp:github"})
    project_id: str = Field(default="", description="The project it ran in", json_schema_extra={"example": "default"})
    at: float = Field(default=0.0, description="When (epoch seconds)", json_schema_extra={"example": 1794000000.0})
    reason: str = Field(default="", description="For reconnect: why", json_schema_extra={"example": ""})


class ServicePrincipalRow(BaseModel):
    """A service principal an installed bundle declares under run_as: one an entry can be shared with."""

    principal: str = Field(..., description="The name, or a pattern the bundle declares",
                           json_schema_extra={"example": "triage/bot"})
    bundle: str = Field(..., description="The installed bundle that declares it", json_schema_extra={"example": "triage"})


class AddableService(BaseModel):
    """A service the organization can add an entry for: one whose definition takes a token."""

    entry: str = Field(..., description="The service's id", json_schema_extra={"example": "github"})
    title: str = Field(..., description="The service's name", json_schema_extra={"example": "GitHub"})
    help: str = Field(default="", description="How to make a token", json_schema_extra={"example": ""})
    source: str = Field(default="platform", description="platform or organization", json_schema_extra={"example": "platform"})


class OrganizationLockboxResponse(BaseModel):
    """The organization's lockbox for the request's project."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    project_id: str = Field(..., description="The project uses and shares are shown for",
                            json_schema_extra={"example": "default"})
    entries: List[OrgEntryRow] = Field(default_factory=list, description="Each service the organization has an "
                                       "entry for, or that an installed server acting as the organization asks for")
    server_keys: List[ServerKeyRow] = Field(default_factory=list, description="Servers whose key is their own row")
    needs_you: List[NeedsYouRow] = Field(default_factory=list, description="What only an admin can fix")
    service_principals: List[ServicePrincipalRow] = Field(default_factory=list, description="What an entry can be "
                                                          "shared with")
    services: List[AddableService] = Field(default_factory=list, description="Services an entry can be added for")


class SaveOrgTokenRequest(BaseModel):
    """A token for the organization's entry."""

    token: SecretStr = Field(..., description="The token. Checked with the service first; never returned",
                             json_schema_extra={"example": "ghp_..."})
    every_project: bool = Field(default=True, description="True: for every project; false: the request's project's "
                                "own, used there in place of the one for every project",
                                json_schema_extra={"example": True})


class OrgUseRequest(BaseModel):
    """The admin's switch for one server's use of the organization's entry in the request's project."""

    on: bool = Field(..., description="True allows the server to use the entry in this project",
                     json_schema_extra={"example": True})
    approve_changed: bool = Field(default=False, description="True says the admin allows the use again for where "
                                  "the organization's own service sends the credential now. Required to switch on "
                                  "a use allowed before the organization changed it (409 without it)",
                                  json_schema_extra={"example": False})


class OrgShareRequest(BaseModel):
    """Share the organization's entry with a service principal in the request's project, or stop."""

    principal: str = Field(..., description="A service principal an installed bundle declares under run_as",
                           json_schema_extra={"example": "triage/bot"})
    shared: bool = Field(default=True, description="False stops sharing", json_schema_extra={"example": True})


class OrgShareResponse(BaseModel):
    """What sharing changed."""

    entry: str = Field(..., description="The service", json_schema_extra={"example": "github"})
    principal: str = Field(..., description="The service principal", json_schema_extra={"example": "triage/bot"})
    shared: bool = Field(..., description="Whether the entry is now used as it here", json_schema_extra={"example": True})


class OrgCheckResponse(BaseModel):
    """How a check of the organization's entry ended. Never the token."""

    outcome: str = Field(..., description="ok, refused, inconclusive or not_checked", json_schema_extra={"example": "ok"})
    account: str = Field(default="", description="The account the token acts as", json_schema_extra={"example": "acme-bot"})
    checked_at: Optional[str] = Field(default=None, description="When", json_schema_extra={"example": None})
    detail: str = Field(default="", description="Why it was not conclusive", json_schema_extra={"example": ""})


class OrgRemoveResponse(BaseModel):
    """An organization entry removed."""

    entry: str = Field(..., description="The service", json_schema_extra={"example": "github"})
    removed: bool = Field(..., description="True when there was one", json_schema_extra={"example": True})
    scope: str = Field(..., description="organization or project", json_schema_extra={"example": "organization"})


_ERRORS: Dict[int | str, Dict[str, Any]] = {
    403: {"description": "Not the organization's admin"},
    404: {"description": "No such service, or no such entry"},
    503: {"description": "The change's Audit row could not be written, or the store could not be read; nothing "
                         "changed"},
}


def _admin(principal: Principal, scope: ManageAppScope) -> Tuple[str, str]:
    """(tenant, project) the admin acts on: 403 for anyone who is not the organization's admin."""
    from ....core.distributed.tenant_keys import is_platform_tenant_id

    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    if is_platform_tenant_id(tenant_id):
        raise HTTPException(status_code=400, detail="The platform's own tenant has no organization lockbox")
    project_id = (scope.project_id or "").strip()
    if not project_id:
        try:
            project_id = get_principal_context(principal)[0]
        except ValueError:
            project_id = ""
    return tenant_id, project_id or "default"


def _audit(principal: Principal, tenant_id: str, command_type: str, entry: str, detail: str) -> None:
    """A change's Audit row, written strictly before the change: if it cannot be written, nothing changes (503)."""
    from ....core.audit.events import record_api_action

    try:
        record_api_action({
            "command_id": str(uuid.uuid4()), "command_type": command_type, "tenant_id": tenant_id,
            "principal_id": principal.id, "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            "item_ref": f"organization_entry:{entry}", "detail": detail,
        }, strict=True)
    except Exception as exc:
        logger.error("organization_entry_change_not_recorded", tenant_id=tenant_id, entry=entry,
                     command_type=command_type, error=str(exc), error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The change could not be recorded, so nothing changed") from exc


def _token_service(tenant_id: str, entry: str) -> Any:
    """The service's definition, when it takes a token; 404 otherwise."""
    from ....core.security.lockbox_services import service_definition
    from ....core.security.lockbox_templates import KIND_TOKEN

    found = service_definition(entry, tenant_id)
    if found is None or KIND_TOKEN not in found.kinds:
        raise HTTPException(status_code=404, detail=f"{entry} is not a service an organization entry can be made for")
    return found


def _box() -> Any:
    from ....core.security.lockbox_org import OrganizationLockbox
    from .vault import get_vault_service

    return OrganizationLockbox(vault_service=get_vault_service())


def _row(described: Any, source: str, users: List[Dict[str, Any]], project_id: str,
         replaces: Optional[Any]) -> OrgEntryRow:
    records = {(u["consumer"], u["project_id"]): u for u in described.uses}
    used_by = []
    for server in users:
        consumer = f"mcp:{server['server_id']}"
        found = records.get((consumer, project_id))
        changed = bool(found and found["allowed"] and found.get("service_changed"))
        used_by.append(OrgEntryUse(consumer=consumer, server_id=server["server_id"], title=server["title"],
                                   acts_as=server["as"], on=bool(found and found["allowed"] and found["on"]),
                                   recorded=found is not None, by=str((found or {}).get("by") or ""),
                                   service_changed=changed))
    shared = [OrgEntryShare(principal=s["principal"], project_id=s["project_id"], bundle=s["bundle"],
                            by=s["by"], since=s["since"], service_changed=bool(s.get("service_changed")))
              for s in described.shares if s["project_id"] == project_id]
    data = described.to_dict()
    data.pop("uses", None)
    data.pop("shares", None)
    return OrgEntryRow(**data, source=source, used_by=used_by, shared_with=shared,
                       replaces=None if replaces is None else {
                           "account": replaces.account, "last4": replaces.last4, "state": replaces.state})


def _declared(tenant_id: str) -> List[ServicePrincipalRow]:
    from ....core.bundles.run_as import installed_run_as

    return [ServicePrincipalRow(principal=name, bundle=bundle)
            for bundle, declared in sorted(installed_run_as(tenant_id).items()) for name in declared.entries]


async def organization_lockbox(tenant_id: str, project_id: str) -> OrganizationLockboxResponse:
    """The organization's lockbox for one project: its entries, server keys, what needs an admin, and what can be
    added."""
    from ....core.security import lockbox_shares as shares
    from ....core.security.lockbox_org import entry_users, server_keys
    from ....core.security.lockbox_services import service_definitions
    from ....core.security.lockbox_templates import KIND_TOKEN
    from .vault import get_vault_service

    box = _box()
    definitions = await asyncio.to_thread(service_definitions, tenant_id)
    users = await asyncio.to_thread(entry_users, tenant_id)
    held = {entry for entry, _ in await asyncio.to_thread(box.places, tenant_id)}
    acting = {entry for entry, servers in users.items() if any(s["as"] == "organization" for s in servers)}
    principals = await asyncio.to_thread(_declared, tenant_id)
    rows: List[OrgEntryRow] = []
    services: List[AddableService] = []
    for entry, found in sorted(definitions.items()):
        if KIND_TOKEN not in found.kinds:
            continue
        if entry not in held and entry not in acting:
            services.append(AddableService(entry=entry, title=found.title, help=found.help, source=found.source))
            continue
        described = await box.describe(entry, tenant_id, project_id)
        replaces = await box.every_project_entry(entry, tenant_id) if described.scope == SCOPE_PROJECT else None
        rows.append(_row(described, found.source, users.get(entry, []), project_id, replaces))
    needs_you = [NeedsYouRow(what="reconnect", entry=r.entry, title=r.title, reason=r.reconnect_reason,
                             project_id=r.project_id or "")
                 for r in rows if r.state == "needs_reconnect"]
    titles = {entry: found.title for entry, found in definitions.items()}
    for refused in await asyncio.to_thread(shares.refusals, tenant_id):
        needs_you.append(NeedsYouRow(what="share", entry=refused["entry"],
                                     title=titles.get(refused["entry"], refused["entry"]),
                                     principal=refused["principal"], bundle=refused["bundle"],
                                     consumer=refused["consumer"], project_id=refused["project_id"],
                                     at=refused["at"]))
    keys = [ServerKeyRow(**{k: v for k, v in key.items() if k != "kind"})
            for key in await asyncio.to_thread(server_keys, tenant_id, vault_service=get_vault_service())]
    return OrganizationLockboxResponse(tenant_id=tenant_id, project_id=project_id, entries=rows, server_keys=keys,
                                       needs_you=needs_you, service_principals=principals, services=services)


@router.get("", response_model=OrganizationLockboxResponse, summary="The organization's lockbox",
            responses={200: {"description": "The organization's entries, server keys and what needs an admin"},
                       **_ERRORS})
async def get_organization_lockbox(scope: ManageAppScope = Depends(get_manage_app_scope),
                                   principal: Principal = Depends(get_current_principal)
                                   ) -> OrganizationLockboxResponse:
    """
    The organization's own Lockbox entries for the request's project: who each acts as, the token's last four, its
    state, the servers that use it and the service principals it is shared with; servers whose key is their own row;
    and what needs an admin (an entry to reconnect, a service principal refused for want of a share). Never a value.
    """
    tenant_id, project_id = _admin(principal, scope)
    try:
        return await organization_lockbox(tenant_id, project_id)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("organization_lockbox_read_failed", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The organization's lockbox could not be read") from exc


@router.put("/entries/{entry}", response_model=OrgEntryRow, summary="Save the organization's token",
            responses={200: {"description": "The token was accepted by its service and stored"},
                       400: {"description": "The service did not accept the token, or takes none"}, **_ERRORS})
async def save_org_token(entry: str, body: SaveOrgTokenRequest, scope: ManageAppScope = Depends(get_manage_app_scope),
                         principal: Principal = Depends(get_current_principal)) -> OrgEntryRow:
    """
    Save a token as the organization's entry for a service, for every project or for the request's project only.
    The token is checked with its service first; one the service does not accept is not stored. Replacing a token
    ends the seats of each server acting as the organization with it. The answer says which account it acts as and
    never carries the token. Writes an Audit row (api.organization_entry_saved) first.
    """
    from ....core.security.lockbox import CheckUnavailable, LockboxError, TokenRefused

    tenant_id, project_id = _admin(principal, scope)
    found = _token_service(tenant_id, entry)
    place = None if body.every_project else project_id
    _audit(principal, tenant_id, ENTRY_SAVED, entry, "for every project" if place is None else f"for {place}")
    box = _box()
    try:
        described = await box.save_token(entry, tenant_id, principal.id, body.token.get_secret_value(), project=place)
    except TokenRefused as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except CheckUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except LockboxError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    from ....core.security.lockbox_org import entry_users

    described = await box.describe(entry, tenant_id, project_id)
    users = await asyncio.to_thread(entry_users, tenant_id)
    logger.info("organization_entry_saved_via_api", entry=entry, tenant_id=tenant_id, principal_id=principal.id,
                project_id=place or "_all")
    return _row(described, found.source, users.get(entry, []), project_id, None)


@router.post("/entries/{entry}/check", response_model=OrgCheckResponse, summary="Check the organization's token",
             responses={200: {"description": "How the check ended"}, **_ERRORS})
async def check_org_entry(entry: str, scope: ManageAppScope = Depends(get_manage_app_scope),
                          principal: Principal = Depends(get_current_principal)) -> OrgCheckResponse:
    """
    Ask the service whether the organization's token still works. A refusal marks the entry as needing a new token;
    a pass records the account and when. Never the token. Writes an Audit row (api.organization_entry_checked)
    first, since a check rewrites the stored row.
    """
    tenant_id, project_id = _admin(principal, scope)
    _token_service(tenant_id, entry)
    _audit(principal, tenant_id, ENTRY_CHECKED, entry, f"checked in {project_id}")
    result = await _box().check(entry, tenant_id, project_id)
    return OrgCheckResponse(outcome=result.outcome, account=result.account, checked_at=result.checked_at,
                            detail=result.detail)


@router.delete("/entries/{entry}", response_model=OrgRemoveResponse, summary="Remove the organization's entry",
               responses={200: {"description": "The entry was removed"}, **_ERRORS})
async def remove_org_entry(
    entry: str,
    which: Optional[str] = Query(default=None, alias="scope", description="project (this project's own) or "
                                 "organization (the one for every project). Omitted: the one this project uses",
                                 pattern="^(project|organization)$"),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> OrgRemoveResponse:
    """
    Remove the organization's entry for a service. The servers that used it stop at once (their seats end), and what
    it served in the projects that lose it (uses and shares) is forgotten, so an admin answers again for a new one.
    Writes an Audit row (api.organization_entry_removed) first.
    """
    from ....core.security.lockbox import LockboxError

    tenant_id, project_id = _admin(principal, scope)
    _token_service(tenant_id, entry)
    box = _box()
    if which is None:
        described = await box.describe(entry, tenant_id, project_id)
        if not described.kind:
            raise HTTPException(status_code=404, detail=f"The organization has no {entry} entry here")
        which = described.scope
    place = project_id if which == SCOPE_PROJECT else None
    _audit(principal, tenant_id, ENTRY_REMOVED, entry, "for every project" if place is None else f"for {place}")
    try:
        removed = await box.remove(entry, tenant_id, project=place)
    except LockboxError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=404, detail=f"The organization has no {entry} entry there")
    return OrgRemoveResponse(entry=entry, removed=True, scope=which)


@router.put("/entries/{entry}/uses/{consumer}", response_model=OrgEntryRow,
            summary="Allow or switch off a server's use of the organization's entry",
            responses={200: {"description": "The entry's row with the switch"},
                       400: {"description": "Not an installed MCP server that uses the entry"},
                       409: {"description": "The use was allowed before the organization changed where its service "
                                            "sends the credential, and the request does not say approve_changed"},
                       **_ERRORS})
async def set_org_use(entry: str, consumer: str, body: OrgUseRequest,
                      scope: ManageAppScope = Depends(get_manage_app_scope),
                      principal: Principal = Depends(get_current_principal)) -> OrgEntryRow:
    """
    Allow an installed MCP server to use the organization's entry in the request's project, or switch it off.
    Switching off a server that acts as the organization ends its seats. Writes an Audit row
    (api.organization_entry_use_set) first.
    """
    from ....core.security.lockbox_org import entry_users

    tenant_id, project_id = _admin(principal, scope)
    found = _token_service(tenant_id, entry)
    users = await asyncio.to_thread(entry_users, tenant_id)
    if consumer.removeprefix("mcp:") not in {s["server_id"] for s in users.get(entry, [])}:
        raise HTTPException(status_code=400, detail=f"{consumer} is not an installed MCP server that uses {entry}")
    _audit(principal, tenant_id, ENTRY_USE_SET, entry, f"{consumer} {'on' if body.on else 'off'} in {project_id}")
    box = _box()
    from ....core.security.lockbox import ServiceChanged

    try:
        await asyncio.to_thread(box.set_use, entry, tenant_id, project_id, consumer, on=body.on, by=principal.id,
                                approve_changed=body.approve_changed)
    except ServiceChanged as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    described = await box.describe(entry, tenant_id, project_id)
    return _row(described, found.source, users.get(entry, []), project_id, None)


@router.put("/entries/{entry}/shares", response_model=OrgShareResponse,
            summary="Share the organization's entry with a service principal",
            responses={200: {"description": "What changed"},
                       400: {"description": "No installed bundle declares the principal under run_as"},
                       409: {"description": "The organization has no entry this project uses"}, **_ERRORS})
async def set_org_share(entry: str, body: OrgShareRequest, scope: ManageAppScope = Depends(get_manage_app_scope),
                        principal: Principal = Depends(get_current_principal)) -> OrgShareResponse:
    """
    Let work that runs as a service principal use the organization's entry in the request's project, or stop it. The
    principal must be one an installed bundle declares under run_as. A share allows no server: each server's use
    (PUT .../uses/mcp:{server}) is the admin's own answer. Writes an Audit row (api.organization_entry_shared or
    api.organization_entry_unshared) first.
    """
    from ....core.security.lockbox import LockboxError
    from ....core.security.lockbox_shares import ShareRefused, declaring_bundle

    tenant_id, project_id = _admin(principal, scope)
    _token_service(tenant_id, entry)
    name = body.principal.strip()
    box = _box()
    if not body.shared:
        _audit(principal, tenant_id, ENTRY_UNSHARED, entry, f"{name} in {project_id}")
        removed = await asyncio.to_thread(box.remove_share, entry, tenant_id, project_id, name)
        if not removed:
            raise HTTPException(status_code=404, detail=f"{entry} is not shared with {name} in {project_id}")
        return OrgShareResponse(entry=entry, principal=name, shared=False)
    bundle = await asyncio.to_thread(declaring_bundle, tenant_id, name)
    if not bundle:
        raise HTTPException(status_code=400, detail=f"No bundle installed here declares {name!r} under run_as, so "
                                                    "nothing runs as it")
    if not await asyncio.to_thread(box.serves, entry, tenant_id, project_id):
        raise HTTPException(status_code=409, detail=f"The organization has no {entry} entry for this project; add "
                                                    "one first")
    _audit(principal, tenant_id, ENTRY_SHARED, entry, f"{name} ({bundle}) in {project_id}")
    try:
        await asyncio.to_thread(box.set_share, entry, tenant_id, project_id, name, by=principal.id)
    except ShareRefused as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LockboxError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return OrgShareResponse(entry=entry, principal=name, shared=True)


__all__ = ["ENTRY_CHECKED", "ENTRY_REMOVED", "ENTRY_SAVED", "ENTRY_SHARED", "ENTRY_UNSHARED", "ENTRY_USE_SET",
           "OrganizationLockboxResponse", "organization_lockbox", "router"]
