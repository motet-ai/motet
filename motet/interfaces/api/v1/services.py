"""
Motet - Services API: the organization's Lockbox services, for its admin

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    Which services the organization's people can connect in their Lockbox,
    and what reaches each one, for the organization's admin (Manage's
    Credentials › Services). One row per service: whose it is (the
    platform's, or the organization's own, a remote MCP server's sign-in
    among them), what it takes on this platform (a token, or a sign-in
    where the platform's client for it is configured), the hosts a
    workspace's proxy sends it to, what asks for it (MCP servers, skills
    bundles, tools bundles), how many people connected it and how many of
    them need to reconnect, and the organization's narrowing of it. Nothing
    here reads a person's entry: never a value, an account name or a
    token's last characters.

    The organization's admin adds, changes and removes a token service of
    the organization's own (``org_<id>``, ``lockbox_services.TokenService``):
    exact hosts, at most five, one header format, read as GET and HEAD, an
    optional check on one of its hosts. Each change writes its Audit row
    first (``api.service_defined``, ``api.service_changed``,
    ``api.service_removed``). A change to where a token goes raises the
    definition's revision, and each use a person allowed waits for them
    again. Removing one removes every person's entry for it first; the
    request names the count of people the admin was shown.

    The organization's admin adds and changes a sign-in of the
    organization's own with its OAuth client (``POST
    /api/v1/services/sign-ins``, ``PUT /api/v1/services/{service}/sign-in``,
    ``lockbox_services.SignInService``): exact https addresses, the scopes,
    parameters from a short list, the client id, and the hosts and header
    of a token service. The client secret is kept in the organization's
    lockbox and never returned; the row says whether one is stored and
    the callback to register with the provider. A change to an address,
    the scopes, the parameters, the client id or the hosts raises the
    revision, so each person signs in again. Removing one revokes each
    person's sign-in at the revocation address the definition names (when
    it names one), deletes it, then the client secret.

    The organization narrows a platform service, or a service of its
    own, with four switches, each off by default: not offered in this organization, held to read, not
    for the agent's own code, not for skills bundles. A change is the
    organization's record (``catalog.tenant_services``), written after its
    Audit row (``api.service_narrowing_set``), and every use is judged by
    it from then on (``Lockbox.state`` and ``use``).

Dependencies:
    - motet.core.security.lockbox: the services a person can have an entry for, what asks for each, and each
      person's held services with their state (metadata only)
    - motet.core.security.lockbox_services: each service's definition and the organization's narrowing
    - motet.core.tenancy.tenant_registry: the organization's service records (read and write)
    - motet.core.audit.events: the Audit row of a change
    - motet.core.security.lockbox (remove_service, entry_places): what removing a service takes, in its one order
    - motet.core.security.lockbox_org: a sign-in's client secret, kept in the organization's lockbox
    - motet.core.security.oauth_manager: revoking each person's sign-in when one is removed
    - motet.interfaces.api.shared.auth / scope: the organization's admin, and the organization in scope

Usage:
    from motet.interfaces.api.v1.services import router

    GET /api/v1/services
    POST /api/v1/services   {"title": "Acme CRM", "hosts": ["api.crm.example"], "header_format": "named",
                             "header_name": "X-API-Key", "help": "Settings › API tokens"}
    POST /api/v1/services/sign-ins   {"title": "Acme CRM", "auth_url": "https://login.crm.example/authorize",
                                      "token_url": "https://login.crm.example/token", "scopes": ["contacts.read"],
                                      "client_id": "motet-acme", "client_secret": "...", "hosts": ["api.crm.example"]}
    PUT /api/v1/services/org_acme_crm/sign-in   (the whole form again; an empty client_secret keeps the stored one)
    PUT /api/v1/services/org_acme_crm   (the whole form again)
    POST /api/v1/services/org_acme_crm/preview   (the form; answers asks_again, nothing saved; /sign-in/preview too)
    GET /api/v1/services/org_acme_crm/removal   then   DELETE /api/v1/services/org_acme_crm?people=3
    PUT /api/v1/services/github/narrowing   {"not_offered": false, "read_only": true,
                                             "not_for_agent_code": false, "not_for_skills_bundles": false}

Notes:
    - The organization's admin reads and changes their own organization; a
      platform admin names any organization through the request's scope.
      Organization-wide, so no project is read.
    - A platform service and the organization's own token service can be
      narrowed (400 for any other: a remote MCP server's sign-in is narrowed
      by turning its server off). An MCP server or a tools bundle the
      organization installed is not narrowed here: not installing it, or
      turning it off, is how that is done.
    - Removing a token service writes its Audit row, then removes its
      definition (no token is saved and no use allowed for it after), then
      the entries counted for the admin, then every use record of it.
    - A token service's hosts and check address are resolved when it is
      saved; one that reaches a private address is refused unless the stack
      allows private addresses (``MOTET_MCP_REMOTE_ALLOW_PRIVATE``).
    - The counts read the vault's row ids and the reconnect index, never a
      row (``lockbox.held_services``). When what asks, the counts or the
      marks cannot be read, the row says so (``askers_known``,
      ``people_known``, ``reconnect_known``) and shows none.
    - A change writes its Audit row first; if the row cannot be written,
      nothing changes (503). A save that changes no switch writes nothing.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from ....core.types import Principal
from ..shared.auth import get_authenticated_principal, require_tenant_admin
from ..shared.public_url import public_base_url
from ..shared.scope import ManageAppScope, get_manage_app_scope

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/services", tags=["services"])

#: The Audit row's command type for a change of a service's narrowing.
SERVICE_NARROWING_SET = "api.service_narrowing_set"
#: The Audit rows' command types for an organization's own token service: added, changed, removed.
SERVICE_DEFINED = "api.service_defined"
SERVICE_CHANGED = "api.service_changed"
SERVICE_REMOVED = "api.service_removed"

ASKER_MCP_SERVER = "mcp_server"
ASKER_SKILLS_BUNDLE = "skills_bundle"
ASKER_TOOLS_BUNDLE = "tools_bundle"


class ServiceNarrowing(BaseModel):
    """The organization's four switches for a platform service. Each only narrows; all off is the service as
    the platform defines it."""

    model_config = ConfigDict(extra="forbid")

    not_offered: bool = Field(default=False, description="Not offered in this organization: the agent's own code, "
                              "schedules and skills may not use it, and nobody can add it unless an installed MCP "
                              "server or bundle asks for it", json_schema_extra={"example": False})
    read_only: bool = Field(default=False, description="The agent's own code, schedules and skills use it at read "
                            "only, whatever a person allowed", json_schema_extra={"example": True})
    not_for_agent_code: bool = Field(default=False, description="The agent's own code and schedules may not use it",
                                     json_schema_extra={"example": False})
    not_for_skills_bundles: bool = Field(default=False, description="Skills bundles may not use it",
                                         json_schema_extra={"example": False})


class TokenServiceForm(BaseModel):
    """What an organization's admin says of a token service the organization adds: a title and help, the hosts a
    person's token is sent to (exact names, at most five), one header format, and an optional check address."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(default="", description="The service's id after org_: 2 to 31 lower-case letters, digits and "
                    "underscores. Left empty, it is made from the title. Ignored when changing a service",
                    json_schema_extra={"example": "acme_crm"})
    title: str = Field(..., description="The service's name for people (at most 60 characters)",
                       json_schema_extra={"example": "Acme CRM"})
    description: str = Field(default="", description="One line on what it is for (at most 200 characters)",
                             json_schema_extra={"example": "Customer records"})
    help: str = Field(default="", description="How a person makes a token for it, shown beside the token field",
                      json_schema_extra={"example": "In Acme CRM, open Settings › API tokens and create a token."})
    hosts: List[str] = Field(..., description="The exact hosts a person's token is sent to, and nowhere else: names, "
                             "not patterns or addresses, at most five", json_schema_extra={"example": ["api.crm.example"]})
    header_format: str = Field(default="bearer", description="bearer (Authorization: Bearer <token>) or named (the "
                               "header named in header_name, with the raw token)", json_schema_extra={"example": "bearer"})
    header_name: str = Field(default="", description="For header_format named: the header the token goes in",
                             json_schema_extra={"example": "X-API-Key"})
    check_url: str = Field(default="", description="Optional: an https GET on one of the hosts that answers 200 for "
                           "a good token and 401 for a bad one", json_schema_extra={"example": "https://api.crm.example/me"})
    account_field: str = Field(default="", description="Optional: the field of the check's JSON answer that names "
                               "the account", json_schema_extra={"example": "email"})

    def service(self) -> Any:
        """The form as ``lockbox_services.TokenService``."""
        from ....core.security.lockbox_services import TokenService

        return TokenService(title=self.title.strip(), hosts=tuple(h.strip() for h in self.hosts if h.strip()),
                            description=self.description.strip(), help=self.help.strip(),
                            header_format=self.header_format.strip(), header_name=self.header_name.strip(),
                            check_url=self.check_url.strip(), account_field=self.account_field.strip())


class SignInServiceForm(BaseModel):
    """What an organization's admin says of a sign-in the organization adds with its own OAuth client: where a
    person signs in and where the token is exchanged, the scopes a sign-in may ask for, the extra authorization
    parameters, the client, and the exact hosts a person's access token is sent to (at most five)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(default="", description="The service's id after org_: 2 to 31 lower-case letters, digits and "
                    "underscores. Left empty, it is made from the title. Ignored when changing a service",
                    json_schema_extra={"example": "acme_crm"})
    title: str = Field(..., description="The service's name for people and on the sign-in (at most 60 characters)",
                       json_schema_extra={"example": "Acme CRM"})
    description: str = Field(default="", description="One line on what it is for (at most 200 characters)",
                             json_schema_extra={"example": "Customer records"})
    help: str = Field(default="", description="What a person should know before signing in, shown beside the "
                      "sign-in", json_schema_extra={"example": "Sign in with your Acme work account."})
    auth_url: str = Field(..., description="Where a person is sent to sign in: an https address on an exact host, "
                          "with no query", json_schema_extra={"example": "https://login.crm.example/oauth/authorize"})
    token_url: str = Field(..., description="Where a code and a refresh token are exchanged: an https address on an "
                           "exact host", json_schema_extra={"example": "https://login.crm.example/oauth/token"})
    revoke_url: str = Field(default="", description="Optional: where a token is revoked when a person removes it "
                            "(RFC 7009). Without it, a removed sign-in is deleted here and not revoked",
                            json_schema_extra={"example": ""})
    scopes: List[str] = Field(default_factory=list, description="The scopes a sign-in asks for, and the most a "
                              "reconnect may ask for", json_schema_extra={"example": ["contacts.read"]})
    params: Dict[str, str] = Field(default_factory=dict, description="Extra authorization parameters: access_type "
                                   "(online, offline), prompt (none, login, consent, select_account), "
                                   "include_granted_scopes (true, false) or audience",
                                   json_schema_extra={"example": {"access_type": "offline"}})
    client_id: str = Field(..., description="The id of the OAuth client the organization registered with the "
                           "provider", json_schema_extra={"example": "motet-acme"})
    client_secret: str = Field(default="", description="The client's secret: needed when adding the service and "
                               "when changing the client id; left empty on a change, the stored one is kept. Never "
                               "returned", json_schema_extra={"example": ""})
    client_auth: str = Field(default="client_secret_post", description="How the client authenticates at the token "
                             "address: client_secret_post or client_secret_basic",
                             json_schema_extra={"example": "client_secret_post"})
    hosts: List[str] = Field(..., description="The exact hosts a person's access token is sent to by a workspace's "
                             "proxy, and nowhere else: names, not patterns or addresses, at most five",
                             json_schema_extra={"example": ["api.crm.example"]})
    header_format: str = Field(default="bearer", description="bearer (Authorization: Bearer <token>) or named (the "
                               "header named in header_name, with the raw token)", json_schema_extra={"example": "bearer"})
    header_name: str = Field(default="", description="For header_format named: the header the token goes in",
                             json_schema_extra={"example": ""})
    check_url: str = Field(default="", description="Optional: an https GET that says whose a sign-in is, on one of "
                           "the hosts or the sign-in's own host (a userinfo address)",
                           json_schema_extra={"example": "https://login.crm.example/oauth/userinfo"})
    account_field: str = Field(default="", description="Optional: the field of the check's JSON answer that names "
                               "the account", json_schema_extra={"example": "email"})

    def service(self) -> Any:
        """The form as ``lockbox_services.SignInService`` (the secret is not part of it)."""
        from ....core.security.lockbox_services import SignInService

        return SignInService(
            title=self.title.strip(), hosts=tuple(h.strip() for h in self.hosts if h.strip()),
            auth_url=self.auth_url.strip(), token_url=self.token_url.strip(), revoke_url=self.revoke_url.strip(),
            client_id=self.client_id.strip(), client_auth=self.client_auth.strip(),
            scopes=tuple(s.strip() for s in self.scopes if s.strip()),
            params=tuple(sorted((k.strip(), str(v).strip()) for k, v in self.params.items())),
            description=self.description.strip(), help=self.help.strip(), header_format=self.header_format.strip(),
            header_name=self.header_name.strip(), check_url=self.check_url.strip(),
            account_field=self.account_field.strip())


class ServiceRemoval(BaseModel):
    """What removing an organization's service takes with it."""

    model_config = ConfigDict(extra="forbid")

    service: str = Field(..., description="The service's id", json_schema_extra={"example": "org_acme_crm"})
    title: str = Field(..., description="The service's name", json_schema_extra={"example": "Acme CRM"})
    people: int = Field(..., description="How many people lose their connection to it",
                        json_schema_extra={"example": 3})
    entries: int = Field(..., description="How many entries are removed (a person may keep one per project)",
                         json_schema_extra={"example": 4})
    late_entries: int = Field(default=0, description="On a removal: entries saved after the count the admin was "
                              "shown and before the service was gone, removed with it (they could never be used)",
                              json_schema_extra={"example": 0})


class ServiceChangePreview(BaseModel):
    """What saving a changed form would do to the organization's own service, before anything is saved."""

    model_config = ConfigDict(extra="forbid")

    service: str = Field(..., description="The service's id", json_schema_extra={"example": "org_acme_crm"})
    revision: int = Field(..., description="The revision the service is at now", json_schema_extra={"example": 1})
    next_revision: int = Field(..., description="The revision the form would be stored at",
                               json_schema_extra={"example": 2})
    asks_again: bool = Field(..., description="True when the form changes where a credential goes (the revision "
                             "rises): each person allows each use again, and a sign-in is made again, before "
                             "anything uses it", json_schema_extra={"example": True})
    connected: int = Field(..., description="How many people connected it, who would be asked again",
                           json_schema_extra={"example": 3})


class ServiceAsker(BaseModel):
    """Something the organization installed that asks its people for the service."""

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(..., description="mcp_server, skills_bundle or tools_bundle",
                      json_schema_extra={"example": "mcp_server"})
    id: str = Field(..., description="The server's or the bundle's id", json_schema_extra={"example": "github"})
    title: str = Field(..., description="Its name for people", json_schema_extra={"example": "GitHub"})


class ServiceRow(BaseModel):
    """One service the organization's people can connect, and what reaches it. Never a person's value, account
    or token characters."""

    model_config = ConfigDict(extra="forbid")

    service: str = Field(..., description="The service's id", json_schema_extra={"example": "github"})
    title: str = Field(..., description="The service's name", json_schema_extra={"example": "GitHub"})
    description: str = Field(default="", description="What the service is for", json_schema_extra={"example": ""})
    source: str = Field(..., description="Whose service it is: platform, or organization (one the organization "
                        "defined, a remote MCP server's sign-in among them)",
                        json_schema_extra={"example": "platform"})
    kinds: List[str] = Field(..., description="What a person can connect it with on this platform: token, "
                             "sign_in (a sign-in only where the platform's client for it is configured)",
                             json_schema_extra={"example": ["token", "sign_in"]})
    hosts: List[str] = Field(default_factory=list, description="The hosts a workspace's proxy sends a person's "
                             "credential to for it; empty when no workspace can use it",
                             json_schema_extra={"example": ["github.com", "api.github.com"]})
    reaches: str = Field(default="", description="What the agent's own code reaches with it, in words",
                         json_schema_extra={"example": "`gh` and `git` to github.com"})
    asked_by: List[ServiceAsker] = Field(default_factory=list, description="The MCP servers, skills bundles and "
                                         "tools bundles the organization installed that ask for it")
    connected: int = Field(default=0, description="How many people have connected it",
                           json_schema_extra={"example": 4})
    needs_reconnect: int = Field(default=0, description="How many of them need to reconnect it",
                                 json_schema_extra={"example": 1})
    narrowable: bool = Field(default=False, description="Whether the organization can narrow it: true for a "
                             "platform service and for a token service the organization added",
                             json_schema_extra={"example": True})
    editable: bool = Field(default=False, description="Whether the organization's admin changes and removes it here: "
                           "true for a token service the organization added. A remote MCP server's sign-in changes "
                           "with its server", json_schema_extra={"example": False})
    mcp_server: str = Field(default="", description="For a remote MCP server's sign-in: the server",
                            json_schema_extra={"example": ""})
    revision: int = Field(default=0, description="The definition's revision, raised when where it sends a credential "
                          "changes; 0 for a platform service", json_schema_extra={"example": 0})
    form: Optional[TokenServiceForm] = Field(default=None, description="For a token service the organization added: "
                                             "the form it was made from, to change it")
    sign_in_form: Optional[SignInServiceForm] = Field(default=None, description="For a sign-in the organization "
                                                      "added: the form it was made from, to change it, with no "
                                                      "client secret")
    client_secret_set: bool = Field(default=False, description="For a sign-in the organization added: whether its "
                                    "client secret is stored (it is never returned)", json_schema_extra={"example": True})
    callback_urls: List[str] = Field(default_factory=list, description="For a sign-in the organization added: the "
                                     "redirect URLs to register with the provider for its client",
                                     json_schema_extra={"example": [
                                         "https://motet.example/api/v1/oauth/organizations/acme/org_acme_crm/callback"]})
    signs_in_at: str = Field(default="", description="For a sign-in the organization added: the host a person signs "
                             "in at", json_schema_extra={"example": "login.crm.example"})
    defined_by: str = Field(default="", description="Who last changed the organization's definition",
                            json_schema_extra={"example": ""})
    narrowed: ServiceNarrowing = Field(default_factory=ServiceNarrowing, description="The organization's switches")
    narrowed_by: str = Field(default="", description="Who last changed the switches",
                             json_schema_extra={"example": ""})
    narrowed_at: str = Field(default="", description="When the switches were last changed (ISO, UTC)",
                             json_schema_extra={"example": ""})


class ServicesList(BaseModel):
    """The organization's services, by name."""

    model_config = ConfigDict(extra="forbid")

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    services: List[ServiceRow] = Field(default_factory=list, description="Each service, by name")
    askers_known: bool = Field(default=True, description="False when what is installed could not be read, so no "
                               "row lists what asks for it", json_schema_extra={"example": True})
    people_known: bool = Field(default=True, description="False when the people's connections could not be read, "
                               "so every count is 0", json_schema_extra={"example": True})
    reconnect_known: bool = Field(default=True, description="False when which connections need reconnecting could "
                                  "not be read, so every needs_reconnect is 0", json_schema_extra={"example": True})


def _askers(found: List[Dict[str, Any]]) -> List[ServiceAsker]:
    """What ``lockbox.entry_askers`` lists for one service, as the page names it."""
    rows: List[ServiceAsker] = []
    for asker in found:
        if asker.get("server_id"):
            rows.append(ServiceAsker(kind=ASKER_MCP_SERVER, id=str(asker["server_id"]),
                                     title=str(asker.get("title") or asker["server_id"])))
        elif asker.get("bundle_id"):
            kind = ASKER_SKILLS_BUNDLE if asker.get("bundle_type") == "skills" else ASKER_TOOLS_BUNDLE
            rows.append(ServiceAsker(kind=kind, id=str(asker["bundle_id"]),
                                     title=str(asker.get("title") or asker["bundle_id"])))
    return sorted(rows, key=lambda a: (a.kind, a.title.lower(), a.id))


def services_list(tenant_id: str, base_url: str = "") -> ServicesList:
    """Every service the organization's people can connect, with what reaches it and how many connected it.

    Blocking: reads the definitions, the organization's records from the
    catalog, what is installed, and the vault's row ids with the reconnect
    index. Raises when the services or the records cannot be read.
    ``base_url`` is the stack's public base URL as the request sees it: a
    sign-in the organization added lists the callback to register there.
    """
    from ....core.security.lockbox import (
        STATE_NEEDS_RECONNECT, STATE_UNKNOWN, entry_askers, held_services,
    )
    from ....core.security.lockbox_services import SOURCE_PLATFORM, proxy_part
    from ....core.tenancy.tenant_registry import TenantRegistry
    from .lockbox import lockbox_services
    from .vault import get_vault_service

    # What a person can connect each with on this stack: a sign-in only where the platform's client is configured.
    services = lockbox_services(tenant_id)
    records = TenantRegistry().service_records(tenant_id)
    askers_known = True
    try:
        asking = entry_askers(tenant_id)
    except Exception as exc:
        logger.warning("services_askers_unreadable", tenant_id=tenant_id, error=str(exc),
                       error_type=type(exc).__name__)
        asking, askers_known = {}, False
    people_known, reconnect_known = True, True
    connected: Dict[str, int] = {}
    dead: Dict[str, int] = {}
    try:
        for held in held_services(tenant_id, vault_service=get_vault_service()).values():
            for one in held:
                connected[one.entry] = connected.get(one.entry, 0) + 1
                if one.state == STATE_NEEDS_RECONNECT:
                    dead[one.entry] = dead.get(one.entry, 0) + 1
                elif one.state == STATE_UNKNOWN:
                    reconnect_known = False
    except Exception as exc:
        logger.warning("services_people_unreadable", tenant_id=tenant_id, error=str(exc),
                       error_type=type(exc).__name__)
        connected, dead, people_known = {}, {}, False
    rows: List[ServiceRow] = []
    for service_id, service in services.items():
        part = proxy_part(service_id, tenant_id)
        record = records.get(service_id)
        source = str(service.get("source") or SOURCE_PLATFORM)
        own = record is not None and record.definition is not None and not record.mcp_server
        own_sign_in = own and record is not None and _is_sign_in(record.definition)
        sign_in_facts = _sign_in_facts(tenant_id, record, base_url) if own_sign_in else {}
        rows.append(ServiceRow(
            service=service_id, title=str(service["title"]), description=str(service.get("description") or ""),
            source=source, kinds=list(service["kinds"]), hosts=list(part.hosts) if part is not None else [],
            reaches=part.reaches if part is not None else "", asked_by=_askers(asking.get(service_id, [])),
            connected=connected.get(service_id, 0), needs_reconnect=dead.get(service_id, 0),
            narrowable=source == SOURCE_PLATFORM or own, editable=own,
            mcp_server=record.mcp_server if record is not None else "",
            revision=int(service.get("revision") or 0),
            form=_form_of(record.definition) if own and not own_sign_in and record is not None
            and record.definition else None, **sign_in_facts,
            defined_by=record.updated_by if record is not None and record.definition is not None else "",
            narrowed=ServiceNarrowing(**record.narrowing.to_dict()) if record is not None else ServiceNarrowing(),
            narrowed_by=record.updated_by if record is not None else "",
            narrowed_at=record.updated_at if record is not None else ""))
    rows.sort(key=lambda row: (row.title.lower(), row.service))
    return ServicesList(tenant_id=tenant_id, services=rows, askers_known=askers_known, people_known=people_known,
                        reconnect_known=reconnect_known and people_known)


def _is_sign_in(definition: Optional[Dict[str, Any]]) -> bool:
    """Whether an organization's own definition is a sign-in (its admin's, with the organization's client)."""
    from ....core.security.lockbox_templates import KIND_SIGN_IN

    return list((definition or {}).get("kinds") or []) == [KIND_SIGN_IN]


def _sign_in_facts(tenant_id: str, record: Any, base_url: str) -> Dict[str, Any]:
    """What a sign-in the organization added shows its admin: its form (no secret), whether the secret is stored,
    the callback to register with the provider and the host a person signs in at."""
    from urllib.parse import urlsplit

    from ....core.security.lockbox_org import OrganizationLockbox
    from ....core.security.lockbox_services import SignInService
    from .vault import get_vault_service

    try:
        found = SignInService.from_definition(record.definition or {})
    except (TypeError, ValueError, AttributeError):
        return {}
    try:
        stored = OrganizationLockbox(vault_service=get_vault_service()).has_sign_in_client(record.service_id,
                                                                                            tenant_id)
    except Exception as exc:
        logger.warning("services_client_unreadable", tenant_id=tenant_id, service_id=record.service_id,
                       error=str(exc), error_type=type(exc).__name__)
        stored = False
    form = SignInServiceForm(
        title=found.title, description=found.description, help=found.help, auth_url=found.auth_url,
        token_url=found.token_url, revoke_url=found.revoke_url, scopes=list(found.scopes), params=dict(found.params),
        client_id=found.client_id, client_auth=found.client_auth, hosts=list(found.hosts),
        header_format=found.header_format, header_name=found.header_name, check_url=found.check_url,
        account_field=found.account_field)
    from ....core.security.oauth_manager import organization_callback_url

    # The organization's own address: a client registered for it never sends a code to another organization's.
    callbacks = [organization_callback_url(base_url, tenant_id, record.service_id)] if base_url else []
    return {"sign_in_form": form, "client_secret_set": stored, "callback_urls": callbacks,
            "signs_in_at": (urlsplit(found.auth_url).hostname or "").lower()}


def _form_of(definition: Dict[str, Any]) -> Optional[TokenServiceForm]:
    """The form a stored token service was made from; None when it cannot be read back as one."""
    from ....core.security.lockbox_services import TokenService

    try:
        found = TokenService.from_definition(definition)
    except (TypeError, ValueError, AttributeError):
        return None
    return TokenServiceForm(title=found.title, description=found.description, help=found.help,
                            hosts=list(found.hosts), header_format=found.header_format, header_name=found.header_name,
                            check_url=found.check_url, account_field=found.account_field)


def _record_narrowing(principal: Principal, tenant_id: str, service_id: str, old: Any, new: Any) -> None:
    """The change's Audit row, written strictly before the record changes: what each switch was and is."""
    from ....core.audit.events import record_api_action

    changed = [f"{name} {'on' if value else 'off'}" for name, value in new.to_dict().items()
               if old.to_dict()[name] != value]
    record_api_action({
        "command_id": str(uuid.uuid4()), "command_type": SERVICE_NARROWING_SET, "tenant_id": tenant_id,
        "principal_id": principal.id, "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        "item_ref": f"service:{service_id}", "detail": ", ".join(changed),
    }, strict=True)


def set_narrowing(principal: Principal, tenant_id: str, service_id: str, body: ServiceNarrowing) -> ServiceRow:
    """Store the organization's narrowing of a platform service, after its Audit row; the service's row as it is now.

    Runs as the organization's work, so its sleeping Valkey wakes for the
    Audit row a platform admin's request alone would not reach.
    """
    from ....core.distributed.tenant_valkey_sleep import waking
    from ....core.security.lockbox_services import Narrowing, SOURCE_PLATFORM, service_definition
    from ....core.tenancy.tenant_registry import TenantRegistry, TenantValidationError

    registry = TenantRegistry()
    found = service_definition(service_id, None)
    if found is None or found.source != SOURCE_PLATFORM:
        record = registry.service_records(tenant_id).get((service_id or "").strip())
        if record is None or record.definition is None or record.mcp_server:
            raise HTTPException(status_code=400, detail=f"{service_id} is not a platform service or one of the "
                                                        "organization's token services, so there is nothing to narrow")
        found = service_definition(record.service_id, tenant_id)
        if found is None:
            raise HTTPException(status_code=503, detail=f"{service_id} could not be read just now")
    new = Narrowing.from_dict(body.model_dump())
    with waking(tenant_id):
        existing = registry.service_records(tenant_id).get(found.id)
        old = existing.narrowing if existing is not None else Narrowing()
        if old == new:
            # Nothing changes, so nothing is written and there is no Audit row.
            return next(row for row in services_list(tenant_id).services if row.service == found.id)
        try:
            _record_narrowing(principal, tenant_id, found.id, old, new)
        except Exception as exc:
            logger.error("service_narrowing_not_recorded", tenant_id=tenant_id, service_id=found.id,
                         error=str(exc), error_type=type(exc).__name__, exc_info=True)
            raise HTTPException(status_code=503, detail="The change could not be recorded, so nothing "
                                                        "changed") from exc
        try:
            registry.set_service_narrowing(tenant_id, found.id, new, updated_by=principal.id)
        except TenantValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("service_narrowing_set", tenant_id=tenant_id, service_id=found.id, principal_id=principal.id,
                **new.to_dict())
    return next(row for row in services_list(tenant_id).services if row.service == found.id)


def _audit(principal: Principal, tenant_id: str, command_type: str, service_id: str, detail: str) -> None:
    """A change's Audit row, written strictly before the change: if it cannot be written, nothing changes (503)."""
    from ....core.audit.events import record_api_action

    try:
        record_api_action({
            "command_id": str(uuid.uuid4()), "command_type": command_type, "tenant_id": tenant_id,
            "principal_id": principal.id, "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            "item_ref": f"service:{service_id}", "detail": detail,
        }, strict=True)
    except Exception as exc:
        logger.error("service_change_not_recorded", tenant_id=tenant_id, service_id=service_id,
                     command_type=command_type, error=str(exc), error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The change could not be recorded, so nothing changed") from exc


def _where_words(service: Any) -> str:
    """Where a token service sends a token, for its Audit row: hosts, header and check address."""
    header = "Authorization: Bearer" if service.header_format == "bearer" else f"{service.header} (raw)"
    words = f"hosts {', '.join(service.hosts)}; header {header}"
    return f"{words}; check {service.check_url}" if service.check_url else words


def _checked_form(form: TokenServiceForm) -> Any:
    """The form as a ``TokenService`` within its limits, its hosts and check address resolving to public addresses
    unless the stack allows private ones; 400 with every refusal otherwise."""
    from ....core.mcp.remote_bridge import allow_private
    from ....core.security.lockbox_services import token_service_refusals

    service = form.service()
    refused = token_service_refusals(service, allow_private=allow_private())
    if refused:
        raise HTTPException(status_code=400, detail="; ".join(refused))
    return service


def _own_record(tenant_id: str, service_id: str) -> Any:
    """The organization's record of its own token service ``service_id``; 404 for none, 400 for a remote MCP
    server's sign-in, which changes with its server."""
    from ....core.tenancy.tenant_registry import TenantRegistry

    record = TenantRegistry().service_records(tenant_id).get((service_id or "").strip())
    if record is None or record.definition is None:
        raise HTTPException(status_code=404, detail=f"The organization has no service {service_id}")
    if record.mcp_server:
        raise HTTPException(status_code=400, detail=f"{service_id} is the sign-in of the remote MCP server "
                                                    f"{record.mcp_server}: it changes with its server")
    return record


def _row_of(tenant_id: str, service_id: str, base_url: str = "") -> ServiceRow:
    found = next((row for row in services_list(tenant_id, base_url).services if row.service == service_id), None)
    if found is None:
        raise HTTPException(status_code=503, detail=f"{service_id} was saved and could not be read back just now")
    return found


def _require_organization(tenant_id: str) -> None:
    from ....core.distributed.tenant_keys import is_platform_tenant_id

    if is_platform_tenant_id(tenant_id):
        raise HTTPException(status_code=400, detail="The platform's own tenant has no services of its own")


def define_service(principal: Principal, tenant_id: str, form: TokenServiceForm) -> ServiceRow:
    """Add the organization's own token service ``org_<id>``, after its Audit row; its row.

    The id is the form's, else one made from the title. 409 when the
    organization already has a service of that id.
    """
    from ....core.distributed.tenant_valkey_sleep import waking
    from ....core.security.lockbox_services import service_id_for, slug_from_title
    from ....core.tenancy.tenant_registry import TenantRegistry, TenantValidationError

    _require_organization(tenant_id)
    service = _checked_form(form)
    try:
        service_id = service_id_for(form.id or slug_from_title(form.title))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"{exc}; give the service an id") from exc
    registry = TenantRegistry()
    with waking(tenant_id):
        if service_id in registry.service_records(tenant_id):
            raise HTTPException(status_code=409, detail=f"The organization already has a service {service_id}")
        _audit(principal, tenant_id, SERVICE_DEFINED, service_id, f"{service.title}: {_where_words(service)}")
        try:
            registry.set_service_definition(tenant_id, service_id, service.definition(), updated_by=principal.id)
        except TenantValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("service_defined", tenant_id=tenant_id, service_id=service_id, principal_id=principal.id,
                hosts=list(service.hosts))
    return _row_of(tenant_id, service_id)


def change_service(principal: Principal, tenant_id: str, service_id: str, form: TokenServiceForm) -> ServiceRow:
    """Change the organization's own token service, after its Audit row; its row. A change to its hosts, header or
    check address raises its revision, so each person allows each use again; one to its title, description or help
    raises nothing. A save that changes nothing writes nothing."""
    from ....core.distributed.tenant_valkey_sleep import waking
    from ....core.security.lockbox_services import TokenService, next_revision
    from ....core.tenancy.tenant_registry import TenantRegistry, TenantValidationError

    service = _checked_form(form)
    registry = TenantRegistry()
    with waking(tenant_id):
        record = _own_record(tenant_id, service_id)
        if _is_sign_in(record.definition):
            raise HTTPException(status_code=400, detail=f"{record.service_id} is a sign-in; change it with PUT "
                                                        f"/api/v1/services/{record.service_id}/sign-in")
        definition = service.definition()
        if definition == record.definition:
            return _row_of(tenant_id, record.service_id)
        revision = next_revision(record, definition)
        before = TokenService.from_definition(record.definition or {})
        detail = f"{service.title}: {_where_words(service)}"
        if revision != record.revision:
            detail = (f"{detail}; was {_where_words(before)}; revision {record.revision} to {revision}: each person "
                      "allows each use again")
        _audit(principal, tenant_id, SERVICE_CHANGED, record.service_id, detail)
        try:
            registry.set_service_definition(tenant_id, record.service_id, definition, updated_by=principal.id)
        except TenantValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("service_changed", tenant_id=tenant_id, service_id=record.service_id, principal_id=principal.id,
                revision=revision, raised=revision != record.revision)
    return _row_of(tenant_id, record.service_id)


def preview_change(tenant_id: str, service_id: str, form: Any, *, sign_in: bool) -> ServiceChangePreview:
    """What saving ``form`` would do to the organization's own service: the revision it would be stored at
    (``next_revision``, the one rule the save follows) and whether that asks each person again. Nothing is saved,
    no Audit row is written and no host is resolved; a form of the other kind than the service is 400."""
    from ....core.distributed.tenant_valkey_sleep import waking
    from ....core.security.lockbox import entry_places
    from ....core.security.lockbox_services import next_revision
    from .vault import get_vault_service

    with waking(tenant_id):
        record = _own_record(tenant_id, service_id)
        if _is_sign_in(record.definition) != sign_in:
            raise HTTPException(status_code=400, detail=f"{record.service_id} is a "
                                                        f"{'sign-in' if _is_sign_in(record.definition) else 'token service'}"
                                                        "; preview it with its own form")
        try:
            definition = form.service().definition()
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        revision = next_revision(record, definition)
        people = {p for p, _ in entry_places(tenant_id, record.service_id, vault_service=get_vault_service())}
    return ServiceChangePreview(service=record.service_id, revision=record.revision, next_revision=revision,
                                asks_again=revision != record.revision, connected=len(people))


def _checked_sign_in(form: SignInServiceForm) -> Any:
    """The form as a ``SignInService`` within its limits, every host and address resolving to public addresses
    unless the stack allows private ones; 400 with every refusal otherwise."""
    from ....core.mcp.remote_bridge import allow_private
    from ....core.security.lockbox_services import sign_in_service_refusals

    service = form.service()
    refused = sign_in_service_refusals(service, allow_private=allow_private())
    if refused:
        raise HTTPException(status_code=400, detail="; ".join(refused))
    return service


def _sign_in_words(service: Any) -> str:
    """Where a sign-in goes, for its Audit row: its addresses, scopes, parameters, client and hosts."""
    words = [f"signs in at {service.auth_url}", f"tokens from {service.token_url}"]
    if service.revoke_url:
        words.append(f"revoked at {service.revoke_url}")
    words.append(f"scopes {' '.join(service.scopes) or '(none)'}")
    if service.params:
        words.append("parameters " + ", ".join(f"{k}={v}" for k, v in service.params))
    words.append(f"client {service.client_id} ({service.client_auth})")
    header = "Authorization: Bearer" if service.header_format == "bearer" else f"{service.header_name} (raw)"
    words.append(f"hosts {', '.join(service.hosts)}; header {header}")
    if service.check_url:
        words.append(f"check {service.check_url}")
    return "; ".join(words)


def _save_client(tenant_id: str, service_id: str, secret: str, principal: Principal, service: Any) -> None:
    """Keep the sign-in's client secret in the organization's lockbox for its client and token address; 400 for a
    secret that is not one, 503 when the vault does not keep it."""
    from ....core.security.lockbox import LockboxError
    from ....core.security.lockbox_org import get_organization_lockbox

    try:
        get_organization_lockbox().save_sign_in_client(service_id, tenant_id, secret, by=principal.id,
                                                       client_id=service.client_id, token_url=service.token_url)
    except LockboxError as exc:
        status = 400 if "characters" in str(exc) else 503
        raise HTTPException(status_code=status, detail=str(exc)) from exc


def _rebind_client(tenant_id: str, service_id: str, principal: Principal, service: Any) -> None:
    """Keep the stored secret for the client and token address the definition names now; 503 when it cannot be."""
    from ....core.security.lockbox import LockboxError
    from ....core.security.lockbox_org import get_organization_lockbox

    try:
        get_organization_lockbox().rebind_sign_in_client(service_id, tenant_id, client_id=service.client_id,
                                                         token_url=service.token_url, by=principal.id)
    except LockboxError as exc:
        raise HTTPException(status_code=503, detail=f"{exc}; save the client secret again") from exc


def define_sign_in(principal: Principal, tenant_id: str, form: SignInServiceForm, base_url: str = "") -> ServiceRow:
    """Add a sign-in of the organization's own ``org_<id>`` with the organization's OAuth client, after its Audit
    row: the client secret is kept in the organization's lockbox, then the definition is written. Its row, with the
    callback to register with the provider. 409 when the organization already has a service of that id."""
    from ....core.distributed.tenant_valkey_sleep import waking
    from ....core.security.lockbox_services import service_id_for, slug_from_title
    from ....core.tenancy.tenant_registry import TenantRegistry, TenantValidationError

    _require_organization(tenant_id)
    service = _checked_sign_in(form)
    if not form.client_secret.strip():
        raise HTTPException(status_code=400, detail="Enter the client's secret")
    try:
        service_id = service_id_for(form.id or slug_from_title(form.title))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"{exc}; give the service an id") from exc
    registry = TenantRegistry()
    with waking(tenant_id):
        if service_id in registry.service_records(tenant_id):
            raise HTTPException(status_code=409, detail=f"The organization already has a service {service_id}")
        _audit(principal, tenant_id, SERVICE_DEFINED, service_id, f"{service.title}: {_sign_in_words(service)}")
        if not form.client_secret.strip() or len(form.client_secret) > 4096 or any(
                ord(ch) < 0x20 for ch in form.client_secret):
            raise HTTPException(status_code=400, detail="A client secret is 1 to 4096 characters with no control "
                                                        "characters")
        _save_client(tenant_id, service_id, form.client_secret, principal, service)
        try:
            registry.set_service_definition(tenant_id, service_id, service.definition(), updated_by=principal.id)
        except TenantValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("service_sign_in_defined", tenant_id=tenant_id, service_id=service_id, principal_id=principal.id,
                hosts=list(service.hosts), auth_host=service.provider_hosts)
    return _row_of(tenant_id, service_id, base_url)


def change_sign_in(principal: Principal, tenant_id: str, service_id: str, form: SignInServiceForm,
                   base_url: str = "") -> ServiceRow:
    """Change a sign-in the organization added, after its Audit row; its row. A change to any address, the scopes,
    the parameters, the client id or the hosts raises its revision, so each person signs in again and no refresh
    token goes to a changed token address; a new title, description, help or client secret raises nothing. A new
    client id needs its secret. A save that changes nothing writes nothing."""
    from ....core.distributed.tenant_valkey_sleep import waking
    from ....core.security.lockbox_services import SignInService, next_revision
    from ....core.tenancy.tenant_registry import TenantRegistry, TenantValidationError

    service = _checked_sign_in(form)
    registry = TenantRegistry()
    with waking(tenant_id):
        record = _own_record(tenant_id, service_id)
        if not _is_sign_in(record.definition):
            raise HTTPException(status_code=400, detail=f"{record.service_id} is a token service; change it with "
                                                        f"PUT /api/v1/services/{record.service_id}")
        before = SignInService.from_definition(record.definition or {})
        secret = form.client_secret
        if service.client_id != before.client_id and not secret.strip():
            raise HTTPException(status_code=400, detail="A new client id needs its secret: enter the client's secret")
        definition = service.definition()
        if definition == record.definition and not secret.strip():
            return _row_of(tenant_id, record.service_id, base_url)
        revision = next_revision(record, definition)
        detail = f"{service.title}: {_sign_in_words(service)}"
        if secret.strip():
            detail = f"{detail}; client secret replaced"
        if revision != record.revision:
            detail = (f"{detail}; was {_sign_in_words(before)}; revision {record.revision} to {revision}: each person "
                      "signs in again")
        if secret.strip() and (len(secret) > 4096 or any(ord(ch) < 0x20 for ch in secret)):
            raise HTTPException(status_code=400, detail="A client secret is 1 to 4096 characters with no control "
                                                        "characters")
        _audit(principal, tenant_id, SERVICE_CHANGED, record.service_id, detail)
        # The definition first, then the secret for the client and token address it names: in between, the stored
        # secret is bound to the old ones, so nothing is sent with a pairing nobody saved.
        if definition != record.definition:
            try:
                registry.set_service_definition(tenant_id, record.service_id, definition, updated_by=principal.id)
            except TenantValidationError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        if secret.strip():
            _save_client(tenant_id, record.service_id, secret, principal, service)
        elif (service.client_id, service.token_url) != (before.client_id, before.token_url):
            _rebind_client(tenant_id, record.service_id, principal, service)
    logger.info("service_sign_in_changed", tenant_id=tenant_id, service_id=record.service_id,
                principal_id=principal.id, revision=revision, raised=revision != record.revision,
                secret_replaced=bool(secret.strip()))
    return _row_of(tenant_id, record.service_id, base_url)


def _counted(tenant_id: str, service_id: str) -> Any:
    """(the organization's record of its own token service, every place a person keeps an entry for it now)."""
    from ....core.security.lockbox import entry_places
    from .vault import get_vault_service

    record = _own_record(tenant_id, service_id)
    return record, entry_places(tenant_id, record.service_id, vault_service=get_vault_service())


def _removal(record: Any, places: List[Any]) -> ServiceRemoval:
    title = str((record.definition or {}).get("title") or record.service_id)
    return ServiceRemoval(service=record.service_id, title=title, people=len({p for p, _ in places}),
                          entries=len(places))


def removal_of(tenant_id: str, service_id: str) -> ServiceRemoval:
    """What removing the organization's own token service takes with it: how many people, and entries."""
    return _removal(*_counted(tenant_id, service_id))


async def remove_service(principal: Principal, tenant_id: str, service_id: str, people: int) -> ServiceRemoval:
    """Remove the organization's own service: its Audit row, then ``lockbox.remove_service`` (the definition,
    people's entries, the organization's own entries, every use record), then a sign-in's client secret.

    ``people`` is the count the admin was shown; 409 when the entries
    counted now are not that many people's, so nobody's connection is
    removed unseen. The entries removed are the ones counted, and any saved
    in the moment between the count and the definition's removal (they can
    never be used: they name no definition there is), reported as
    ``late_entries``. A sign-in's people are revoked at the address the
    organization names now, with the revocation taken before the
    definition and the client go.
    """
    from ....core.distributed.tenant_valkey_sleep import waking
    from ....core.security.lockbox import LockboxError, remove_service as remove_with_entries
    from ....core.security.lockbox_templates import KIND_SIGN_IN, KIND_TOKEN
    from ....core.tenancy.tenant_registry import TenantRegistry, TenantValidationError
    from .vault import get_vault_service

    with waking(tenant_id):
        record, places = await asyncio.to_thread(_counted, tenant_id, service_id)
        found = _removal(record, places)
        if found.people != people:
            raise HTTPException(status_code=409, detail=f"{found.title} is connected by {found.people} "
                                                        f"{'person' if found.people == 1 else 'people'} now, not "
                                                        f"{people}; look again before removing it")
        sign_in = _is_sign_in(record.definition)
        kinds = (KIND_SIGN_IN,) if sign_in else (KIND_TOKEN,)
        await asyncio.to_thread(_audit, principal, tenant_id, SERVICE_REMOVED, found.service,
                                f"{found.title}: {found.people} people lose {found.entries} entries")
        revoker = None
        if sign_in:
            # Taken while the definition and the client are there: each person's sign-in is revoked at the address
            # the organization names now, then deleted.
            from ....core.security.oauth_manager import get_oauth_manager

            try:
                revoker = await get_oauth_manager().removal_revoker(found.service, tenant_id)
            except Exception as exc:
                logger.warning("service_removal_revoker_unavailable", tenant_id=tenant_id, service_id=found.service,
                               error=str(exc), error_type=type(exc).__name__)
        partial: Optional[LockboxError] = None
        try:
            removed = await remove_with_entries(
                tenant_id, found.service, vault_service=get_vault_service(), places=places, kinds=kinds,
                revoke=revoker,
                remove_definition=lambda: TenantRegistry().remove_service_definition(tenant_id, found.service))
        except TenantValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except LockboxError as exc:
            # The definition is gone and every later step ran; some did not finish. The client secret still goes.
            partial = exc
        if sign_in:
            from ....core.security.lockbox_org import get_organization_lockbox

            try:
                await asyncio.to_thread(get_organization_lockbox().remove_sign_in_client, found.service, tenant_id)
            except Exception as exc:
                # Nothing reads it with the definition gone; a service made again under the id replaces it.
                logger.error("service_removal_client_kept", tenant_id=tenant_id, service_id=found.service,
                             error=str(exc), error_type=type(exc).__name__, exc_info=True)
        if partial is not None:
            raise HTTPException(status_code=500, detail=str(partial)) from partial
    logger.info("service_removed", tenant_id=tenant_id, service_id=found.service, principal_id=principal.id,
                **removed)
    return ServiceRemoval(service=found.service, title=found.title, people=removed["people"],
                          entries=removed["entries"], late_entries=removed["late_entries"])


@router.get("", response_model=ServicesList, summary="List the organization's services",
            responses={200: {"description": "Each service, what asks for it and how many people connected it"},
                       403: {"description": "Not the organization's admin"},
                       503: {"description": "The organization's services could not be read"}})
async def list_services(request: Request, scope: ManageAppScope = Depends(get_manage_app_scope),
                        principal: Principal = Depends(get_authenticated_principal)) -> ServicesList:
    """
    Every service the organization's people can connect in their Lockbox: whose it is, what it takes, the
    hosts a workspace's proxy sends it to, the MCP servers, skills bundles and tools bundles that ask for it,
    how many people connected it and how many need to reconnect, and the organization's narrowing of it.
    Never a value, an account name or a token's last characters.
    """
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    try:
        return await asyncio.to_thread(services_list, tenant_id, public_base_url(request))
    except Exception as exc:
        logger.error("services_read_failed", tenant_id=tenant_id, error=str(exc), error_type=type(exc).__name__,
                     exc_info=True)
        raise HTTPException(status_code=503, detail="The organization's services could not be read") from exc


@router.put("/{service}/narrowing", response_model=ServiceRow, summary="Narrow a platform service",
            responses={200: {"description": "The service's row with its new switches"},
                       400: {"description": "Not a platform service, or a switch that is not one"},
                       403: {"description": "Not the organization's admin"},
                       503: {"description": "The change's Audit row could not be written; nothing changed"}})
async def put_narrowing(service: str, body: ServiceNarrowing, scope: ManageAppScope = Depends(get_manage_app_scope),
                        principal: Principal = Depends(get_authenticated_principal)) -> ServiceRow:
    """
    Set the organization's four switches for a platform service: not offered here, held to read, not for the
    agent's own code, not for skills bundles. Each only narrows what the platform defines. Every use is judged
    by them from the next one on; an MCP server or tools bundle the organization installed is not narrowed.
    Writes an Audit row (api.service_narrowing_set: the switches that changed) before the change.
    """
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return await asyncio.to_thread(set_narrowing, principal, tenant_id, service, body)


@router.post("", response_model=ServiceRow, status_code=201, summary="Add a token service of the organization's own",
             responses={201: {"description": "The new service's row"},
                        400: {"description": "The form breaks a limit: a host that is a pattern, an address or "
                                             "private, too many hosts, a refused header, a check address that is "
                                             "not https on one of the hosts"},
                        403: {"description": "Not the organization's admin"},
                        409: {"description": "The organization already has a service of that id"},
                        503: {"description": "The change's Audit row could not be written; nothing changed"}})
async def post_service(body: TokenServiceForm, scope: ManageAppScope = Depends(get_manage_app_scope),
                       principal: Principal = Depends(get_authenticated_principal)) -> ServiceRow:
    """
    Add a token service the organization's people can connect in their Lockbox, as org_<id>: its title and help,
    the exact hosts a person's token is sent to (at most five), Authorization: Bearer or a named header with the
    raw token, and an optional check address on one of the hosts. Read is GET and HEAD. MCP servers, skills
    bundles and tools bundles the organization publishes may name it. Writes an Audit row (api.service_defined)
    first.
    """
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return await asyncio.to_thread(define_service, principal, tenant_id, body)


@router.put("/{service}", response_model=ServiceRow, summary="Change a token service of the organization's own",
            responses={200: {"description": "The service's row as it is now"},
                       400: {"description": "The form breaks a limit, or the service is a remote MCP server's "
                                            "sign-in"},
                       403: {"description": "Not the organization's admin"},
                       404: {"description": "The organization has no such service"},
                       503: {"description": "The change's Audit row could not be written; nothing changed"}})
async def put_service(service: str, body: TokenServiceForm, scope: ManageAppScope = Depends(get_manage_app_scope),
                      principal: Principal = Depends(get_authenticated_principal)) -> ServiceRow:
    """
    Change a token service the organization added. A change to its hosts, header or check address raises its
    revision: each use a person allowed reads as needing their consent again, and a token saved before is not
    sent to a new check address until it is saved again. A change to the title, description or help raises
    nothing. Writes an Audit row (api.service_changed) first.
    """
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return await asyncio.to_thread(change_service, principal, tenant_id, service, body)


_PREVIEW_RESPONSES: Dict[Any, Any] = {
    200: {"description": "What the save would do; nothing was saved"},
    400: {"description": "The form cannot be made into a definition, or is of the other kind than the service"},
    403: {"description": "Not the organization's admin"},
    404: {"description": "The organization has no such service"}}


@router.post("/{service}/preview", response_model=ServiceChangePreview,
             summary="What changing a token service would do", responses=_PREVIEW_RESPONSES)
async def preview_service(service: str, body: TokenServiceForm,
                          scope: ManageAppScope = Depends(get_manage_app_scope),
                          principal: Principal = Depends(get_authenticated_principal)) -> ServiceChangePreview:
    """
    Whether saving this form for a token service the organization added would raise its revision, so each
    person allows each use again: the server's own rule, as the save follows it. Nothing is saved.
    """
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return await asyncio.to_thread(preview_change, tenant_id, service, body, sign_in=False)


@router.post("/{service}/sign-in/preview", response_model=ServiceChangePreview,
             summary="What changing a sign-in would do", responses=_PREVIEW_RESPONSES)
async def preview_sign_in(service: str, body: SignInServiceForm,
                          scope: ManageAppScope = Depends(get_manage_app_scope),
                          principal: Principal = Depends(get_authenticated_principal)) -> ServiceChangePreview:
    """
    Whether saving this form for a sign-in the organization added would raise its revision, so each person signs
    in again: the server's own rule, as the save follows it. Nothing is saved; the client secret is not read.
    """
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return await asyncio.to_thread(preview_change, tenant_id, service, body, sign_in=True)


@router.post("/sign-ins", response_model=ServiceRow, status_code=201,
             summary="Add a sign-in of the organization's own, with its OAuth client",
             responses={201: {"description": "The new sign-in's row, with the callback to register with the provider"},
                        400: {"description": "The form breaks a limit: an address that is not https on an exact "
                                             "public host, a parameter off the list, a host that is a pattern or "
                                             "private, too many hosts, a refused header, no client secret"},
                        403: {"description": "Not the organization's admin"},
                        409: {"description": "The organization already has a service of that id"},
                        503: {"description": "The change's Audit row, or the client secret, could not be written; "
                                             "nothing changed"}})
async def post_sign_in(body: SignInServiceForm, request: Request,
                       scope: ManageAppScope = Depends(get_manage_app_scope),
                       principal: Principal = Depends(get_authenticated_principal)) -> ServiceRow:
    """
    Add a sign-in the organization's people make from their Lockbox, as org_<id>, with the OAuth client the
    organization registered with the provider: where a person signs in and where tokens are exchanged (https, exact
    public hosts), the scopes it may ask for, extra authorization parameters from a short list, the client id and
    secret, and the exact hosts a workspace's proxy sends the access token to (at most five). Every sign-in carries
    PKCE (S256). The client secret is kept in the organization's lockbox and never returned. The row lists the
    callback to register with the provider. Writes an Audit row (api.service_defined) first.
    """
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return await asyncio.to_thread(define_sign_in, principal, tenant_id, body, public_base_url(request))


@router.put("/{service}/sign-in", response_model=ServiceRow, summary="Change a sign-in of the organization's own",
            responses={200: {"description": "The sign-in's row as it is now"},
                       400: {"description": "The form breaks a limit, the service is not a sign-in the organization "
                                            "added, or a new client id has no secret"},
                       403: {"description": "Not the organization's admin"},
                       404: {"description": "The organization has no such service"},
                       503: {"description": "The change's Audit row could not be written; nothing changed"}})
async def put_sign_in(service: str, body: SignInServiceForm, request: Request,
                      scope: ManageAppScope = Depends(get_manage_app_scope),
                      principal: Principal = Depends(get_authenticated_principal)) -> ServiceRow:
    """
    Change a sign-in the organization added. A change to any address, the scopes, the parameters, the client id or
    the hosts raises its revision: each person signs in again, and a refresh token is never sent to a changed
    token address. A new title, description, help or client secret raises nothing; an empty client secret keeps
    the stored one. Writes an Audit row (api.service_changed) first.
    """
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return await asyncio.to_thread(change_sign_in, principal, tenant_id, service, body, public_base_url(request))


@router.get("/{service}/removal", response_model=ServiceRemoval, summary="What removing a service takes with it",
            responses={200: {"description": "How many people lose their connection"},
                       403: {"description": "Not the organization's admin"},
                       404: {"description": "The organization has no such service"}})
async def get_removal(service: str, scope: ManageAppScope = Depends(get_manage_app_scope),
                      principal: Principal = Depends(get_authenticated_principal)) -> ServiceRemoval:
    """
    How many people have connected a token service the organization added, and how many entries they keep for it:
    what removing it removes. Reads the vault's row ids only, never a value.
    """
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return await asyncio.to_thread(removal_of, tenant_id, service)


@router.delete("/{service}", response_model=ServiceRemoval, summary="Remove a token service of the organization's own",
               responses={200: {"description": "What was removed"},
                          400: {"description": "A remote MCP server's sign-in, which is removed with its server"},
                          403: {"description": "Not the organization's admin"},
                          404: {"description": "The organization has no such service"},
                          409: {"description": "The number of people connected is not the one given"},
                          503: {"description": "The change's Audit row could not be written; nothing changed"}})
async def delete_service(service: str, people: int = Query(..., ge=0, description="How many people the admin was "
                                                           "told lose their connection (GET .../removal)"),
                         scope: ManageAppScope = Depends(get_manage_app_scope),
                         principal: Principal = Depends(get_authenticated_principal)) -> ServiceRemoval:
    """
    Remove a token service the organization added, with every person's entry for it and the uses they allowed.
    people must be the count GET /api/v1/services/{service}/removal answered, so a removal is never blind.
    Writes an Audit row (api.service_removed) first.
    """
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return await remove_service(principal, tenant_id, service, people)


__all__ = ["SERVICE_CHANGED", "SERVICE_DEFINED", "SERVICE_NARROWING_SET", "SERVICE_REMOVED", "ServiceRemoval",
           "SignInServiceForm", "TokenServiceForm", "change_service", "change_sign_in", "define_service",
           "define_sign_in", "removal_of", "remove_service", "ServiceNarrowing", "ServiceRow", "ServicesList",
           "router", "services_list", "set_narrowing"]
