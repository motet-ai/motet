"""
Motet - Lockbox API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    The signed-in person's lockbox: the accounts and tokens agents and
    tools use for them. An entry is a sign-in (made through the sign-in
    flow of ``/api/v1/oauth``) or a token the person pastes here. The
    routes list the services a person can have an entry for and each
    entry's state, show one entry, save a token (checked with its provider
    first), remove an entry, and allow or switch off one tool's use of an
    entry in the request's project. A person also allows the agent's own
    code to use an entry, in one chat, in one of their own workspaces or
    in all their chats, at an access level, where the project lets its
    members do that. A skills bundle whose installed version names the
    entry is allowed the same way as a server, at the level it declares
    or below. A person approves one of their own schedules the same
    way (``schedule:{id}``), at an access level: code in that schedule's
    runs then uses the entry, for what the schedule runs now. An approval
    given for something else than the schedule runs now reads ``stale``
    and is approved again only by a request that says so. No route
    returns a value: not a token, not a sign-in's tokens.

Dependencies:
    - motet.core.security.lockbox: the store, the check and the use records
    - motet.core.security.lockbox_services: the services a person can make an entry for (their definitions and
      proxy parts) and the organization's narrowing of each
    - motet.core.security.lockbox.entry_askers: the servers and bundles that ask for each entry
    - motet.core.security.principal_directory.principal_kind: who is a person
    - motet.core.tenancy.agent_accounts: the project's setting for the agent's own code, as projected
    - ..shared.ownership, motet.core.distributed.seats.own_workspaces: the chat or workspace is the caller's
    - motet.core.orchestration.scheduling: the schedule is the caller's, and the digest of what it runs
    - motet.interfaces.api.shared.auth: the caller

Usage:
    from motet.interfaces.api.v1.lockbox import router

    app.include_router(router)

    GET    /api/v1/lockbox/entries
    GET    /api/v1/lockbox/entries/github
    PUT    /api/v1/lockbox/entries/github              {"token": "...", "every_project": true}
    DELETE /api/v1/lockbox/entries/github
    PUT    /api/v1/lockbox/entries/github/uses/mcp:github   {"on": true}
    PUT    /api/v1/lockbox/entries/github/uses/conversation:conv_1   {"on": true, "access": "read"}
    PUT    /api/v1/lockbox/entries/github/uses/conversations         {"on": true}
    PUT    /api/v1/lockbox/entries/github/uses/bundle:gh-skills      {"on": true, "access": "read"}
    PUT    /api/v1/lockbox/entries/github/uses/schedule:6f1c...      {"on": true, "access": "read"}
    PUT    /api/v1/lockbox/entries/github/uses/schedule:6f1c...      {"on": true, "approve_changed": true}
    DELETE /api/v1/lockbox/entries/github/uses/mcp:linear

Notes:
    - A row of a service the organization defined names the organization
      (``added_by``), the hosts a token for it is sent to (``sent_to``)
      and, for a sign-in the organization defined with its own client, the
      host a person signs in at (``signs_in_at``) and the one its codes and
      refresh tokens go to (``tokens_at``); a use of it given before the organization
      changed where it sends the credential says ``service_changed``.
    - Every route takes a signed-in person, acting as themselves: a
      service account, an API key, a header identity, a seat and the
      platform are answered 403 (``principal_kind`` is not ``person``, or
      ``lockbox.person_refusal`` names the id).
    - The list is for the request's project: each row says which entry
      that project uses (its own, or the one for every project) and what
      uses it. Services are those with a definition (the platform's
      templates, a token's and a sign-in's) and the organization's own
      remote servers that sign in (``lockbox.entry_services``); a service
      with a definition is its definition's alone. A row's ``source`` says
      whose it is.
    - A row's ``narrowed`` is the organization's narrowing of the service
      (``lockbox_services.Narrowing``). A service the organization does
      not offer is left out of the list unless the person has an entry for
      it or something installed asks for it, and no token is saved for it
      then (403). Allowing the agent's own code, a schedule or a skills
      bundle that the narrowing refuses is answered 403 with the reason in
      words, and so is giving one of them ``write`` while the organization
      holds the service to read.
    - A row's ``asked_by`` names the MCP servers the organization installed
      that ask for the entry, and the tools bundles whose installed
      version names it and declares its hosts (with the bundle's publisher
      and those hosts), and the skills bundles whose installed version
      has a credential that names it (``bundle_type`` ``skills``, with the
      hosts the credential is sent to and ``access``, the level the version
      declares): the only things a person can allow to use it.
      ``replaces`` describes the person's entry for every project when
      the request's project uses its own in its place.
    - ``GET /entries/{entry}`` asks a sign-in's provider whether the token
      still works where the provider can say (the token check its
      service's template names), and marks the entry when it does not; a provider that cannot
      be asked leaves the entry as stored (``validated`` false).
    - ``PUT /entries/{entry}`` saves a token for every project
      (``every_project``, the default) or for the request's project only.
      The provider answering 401 is 400 and nothing is stored; a provider
      that cannot be asked is 503 and nothing is stored. ``allow`` names a
      consumer to allow in the request's project in the same call.
    - ``DELETE /entries/{entry}`` removes the entry the request's project
      uses, or the one ``scope`` names (``project`` or ``organization``). A
      sign-in is revoked at its provider when it can be.
    - A use names a consumer, ``mcp:{server}`` or ``bundle:{bundle}``, and
      is allowed in the request's project only. A bundle is allowed only
      while its installed version may read the entry
      (``lockbox_bundles.asking_bundle``); switching a use off is never
      refused.
    - A skills bundle's use carries two levels: ``access``, what the
      person allowed, and ``asked``, what the bundle declared when they
      answered. ``access`` on the uses route is at or below the level the
      installed version declares (400 above it) and is the person's
      answer; left out, a new use starts at the declared level and a
      switch keeps ``access``. The level in force is the lower of the
      declared level and ``access``; a version that declares more than
      ``asked`` waits for the person again. A row shows ``asked`` at the
      installed version's level when that is lower, and switching the use
      on stores it. A tools bundle's use takes no ``access`` (400).
    - The agent's own code is three more consumers: one chat
      (``conversation:{id}``), one of the person's own workspaces
      (``workspace:{id}``) and all the person's chats in the project
      (``conversations``; a chat's own use, switched off, wins over it).
      The chat or the workspace must be the caller's in the request's
      project (404). Allowing one is 403 while the project's
      ``agent_accounts`` setting is off, and 400 for an entry no
      workspace proxy can add to a request (it has no proxy part).
      ``access`` is ``read`` or ``write``; a new use starts at ``read``
      and a switch keeps the level. The list's ``agent_accounts`` says
      whether the project allows it, and each entry's ``code_reaches``
      what the agent's own code would reach with it.
    - A schedule's use holds for what the schedule ran when the person
      approved it. A use of one of the caller's schedules that was given
      for something else than the schedule runs now is listed with
      ``stale`` true: its runs use no account, whatever ``on`` says.
      Switching it on or changing its level is 409 unless the body says
      ``approve_changed``, which approves what the schedule runs now,
      read only unless ``access`` names a level; switching it off is
      never refused and approves nothing. Saving a token with ``allow``
      is held to the same rule before anything is stored.
    - A schedule is approved only by its creator, in its project
      (``requests.own_schedule``): 404 for anyone else, an admin of the
      organization included, and for a schedule with no creator.
      Approving it (the uses route or a token saved with ``allow``)
      clears the record of its runs that were refused that entry
      (``scheduling.accounts``).
    - A sign-in is stored by the sign-in flow of ``/api/v1/oauth``: for
      every project, or the request's project's own.
    - A template's sign-in is offered (``kinds`` has ``sign_in``) only where
      the platform's OAuth client for it is stored, for a service that also
      takes a token (``_offered``): with no GitHub App, GitHub is a pasted
      token only. A client that cannot be read offers no sign-in. A
      service that only signs in keeps its kinds.
    - A service whose sign-in is an app's (GitHub's) answers
      ``sign_in_reach`` and ``install_url`` (from the platform client's
      slug), and a connected sign-in's row answers ``installations``: where
      it reaches now, asked of the provider for that answer
      (``Lockbox.installations``); no answer is null and never fails the
      list.
    - The list also names each installed MCP server that acts as the
      organization, whoever calls it (``organization_servers``), with the
      account the organization's entry acts as in the request's project:
      whose name that server's actions carry. Never a last four or a value.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Dict, List, Literal, Mapping, Optional, Sequence, Tuple

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, SecretStr


from ....core.security.lockbox_services import proxy_part
from ....core.types import Principal
from ..shared.auth import get_current_principal
from ..shared.identity import get_principal_context
from ..shared.provider_people import entry_every_project

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/lockbox", tags=["lockbox"])

SCOPE_PROJECT = "project"
SCOPE_ORGANIZATION = "organization"


class LockboxUse(BaseModel):
    """One tool's use of an entry in one project."""

    consumer: str = Field(..., description="What uses the entry: an MCP server (mcp:{server}), a bundle "
                          "(bundle:{bundle}: a tools bundle's code or a skills bundle's scripts), or the agent's own "
                          "code in one chat (conversation:{id}), in "
                          "one of the person's own workspaces (workspace:{id}) or in all their chats (conversations), "
                          "or one of the person's schedules (schedule:{id}), whose runs may then use it",
                          json_schema_extra={"example": "mcp:github"})
    project_id: str = Field(..., description="The project the use is allowed in", json_schema_extra={"example": "default"})
    allowed: bool = Field(..., description="True once the person allowed it", json_schema_extra={"example": True})
    on: bool = Field(..., description="False when the person switched it off", json_schema_extra={"example": True})
    since: float = Field(default=0.0, description="When it was first allowed (epoch seconds); 0 for a use the sign-in "
                         "itself allows", json_schema_extra={"example": 1794000000.0})
    implied: bool = Field(default=False, description="True for a sign-in's own server, allowed by the sign-in itself",
                          json_schema_extra={"example": False})
    access: str = Field(default="", description="read or write: what the agent's own code, a skills bundle, or "
                        "code in a schedule's runs may do with the entry, as the person allowed it. Empty for a "
                        "server or a tools bundle",
                        json_schema_extra={"example": ""})
    asked: str = Field(default="", description="For a skills bundle: the level (read or write) its installed version "
                       "declared when the person answered, or what it declares now when that is lower. A version "
                       "that declares more waits for the person again. Empty for any other use",
                       json_schema_extra={"example": ""})
    stale: bool = Field(default=False, description="For one of the person's schedules: true when what the schedule "
                        "runs is no longer what the person approved. Its runs use no account, whatever on says, "
                        "until the person approves it again", json_schema_extra={"example": False})
    service_changed: bool = Field(default=False, description="For an organization's own service: true when the "
                                  "person allowed this use before the organization changed where the service sends "
                                  "the credential. It uses nothing, whatever on says, until the person allows it "
                                  "again", json_schema_extra={"example": False})
    in_force: Optional[str] = Field(default=None, description="For a use with a level (the agent's own code, a "
                                    "skills bundle, a schedule): the level it is used at now, read or write, after "
                                    "what the installed version declares, the organization's narrowing and a changed "
                                    "service or schedule. Empty when it is not used now, and for a server or a tools "
                                    "bundle. Null in the answer to a switch, which does not judge it: the entry's row "
                                    "says it", json_schema_extra={"example": "read"})


class LockboxAsker(BaseModel):
    """Something the organization installed that asks for an entry, which a person can allow to use it: an MCP
    server, a tools bundle whose code uses the entry, or a skills bundle whose scripts act with it and never
    hold it."""

    consumer: str = Field(..., description="The use's name: mcp:{server} or bundle:{bundle}",
                          json_schema_extra={"example": "mcp:github"})
    server_id: str = Field(default="", description="An MCP server's id; empty for a bundle",
                           json_schema_extra={"example": "github"})
    title: str = Field(..., description="The server's name for people, or the bundle's name",
                       json_schema_extra={"example": "GitHub"})
    bundle_id: str = Field(default="", description="A bundle's name; empty for an MCP server",
                           json_schema_extra={"example": ""})
    bundle_type: str = Field(default="", description="tools for a bundle whose code receives the entry's value, "
                             "skills for one whose scripts never hold it (the workspace's network adds it); empty "
                             "for an MCP server", json_schema_extra={"example": ""})
    access: str = Field(default="", description="For a skills bundle: the level its installed version declares, "
                        "read or write. A person allows it at that level or below. Empty for any other asker",
                        json_schema_extra={"example": ""})
    publisher: str = Field(default="", description="The organization that published the bundle",
                           json_schema_extra={"example": ""})
    hosts: List[str] = Field(default_factory=list, description="The hosts a tools bundle's code may reach: where "
                             "it can send the entry's value. For a skills bundle, the hosts the entry is sent to "
                             "for it. Empty for an MCP server, and for a tools bundle with no network",
                             json_schema_extra={"example": []})


class LockboxInstallation(BaseModel):
    """One account or organization an app's sign-in reaches."""

    account: str = Field(..., description="The account or organization the app is installed on",
                         json_schema_extra={"example": "acme-corp"})
    repositories: str = Field(default="", description="all: every repository there; selected: the ones chosen when "
                              "the app was installed; empty when the provider does not say",
                              json_schema_extra={"example": "selected"})


class LockboxReplacedEntry(BaseModel):
    """The person's entry for every project, when the request's project uses its own in its place. It holds no value."""

    state: str = Field(..., description="connected or needs_reconnect", json_schema_extra={"example": "connected"})
    kind: str = Field(..., description="sign_in or token", json_schema_extra={"example": "token"})
    account: str = Field(default="", description="The account it acts as, where the provider names one",
                         json_schema_extra={"example": "ada-lovelace"})
    last4: str = Field(default="", description="The last four characters of a token", json_schema_extra={"example": "9c1d"})
    expires_at: Optional[str] = Field(default=None, description="When it expires (ISO, UTC)",
                                      json_schema_extra={"example": None})
    reconnect_reason: str = Field(default="", description="Why it needs reconnecting", json_schema_extra={"example": ""})


class LockboxNarrowing(BaseModel):
    """What the organization does not allow with a platform service. Each switch only narrows; all off is the
    service as the platform defines it."""

    not_offered: bool = Field(default=False, description="The organization does not offer the service: the agent's "
                              "own code, schedules and skills may not use it, and nobody can add it unless something "
                              "the organization installed asks for it", json_schema_extra={"example": False})
    read_only: bool = Field(default=False, description="The agent's own code, schedules and skills use it at read "
                            "only, whatever a person allowed", json_schema_extra={"example": False})
    not_for_agent_code: bool = Field(default=False, description="The agent's own code and schedules may not use "
                                     "it", json_schema_extra={"example": False})
    not_for_skills_bundles: bool = Field(default=False, description="Skills bundles may not use it",
                                         json_schema_extra={"example": False})


class LockboxEntry(BaseModel):
    """A service the person can have an entry for, and the entry the request's project uses. It holds no value."""

    entry: str = Field(..., description="The entry's id (the service's)", json_schema_extra={"example": "github"})
    title: str = Field(..., description="The service's name for people", json_schema_extra={"example": "GitHub"})
    description: str = Field(default="", description="What the service is, or a remote server's URL",
                             json_schema_extra={"example": ""})
    source: str = Field(default="platform", description="Whose service it is: platform (the platform's), "
                        "organization (one the organization defined, a remote MCP server's sign-in among them)",
                        json_schema_extra={"example": "platform"})
    narrowed: LockboxNarrowing = Field(default_factory=LockboxNarrowing, description="What the organization does "
                                       "not allow with the service")
    added_by: str = Field(default="", description="For a service the organization defined: the organization that "
                          "added it. Empty for a platform service", json_schema_extra={"example": "acme"})
    sent_to: List[str] = Field(default_factory=list, description="For a service the organization defined: the "
                               "hosts a person's token or access token for it is sent to, and nowhere else",
                               json_schema_extra={"example": ["api.crm.example"]})
    signs_in_at: str = Field(default="", description="For a sign-in the organization defined with its own client: "
                             "the host a person is sent to sign in at", json_schema_extra={"example": "login.crm.example"})
    tokens_at: str = Field(default="", description="For a sign-in the organization defined with its own client: the "
                           "host its codes and refresh tokens are sent to", json_schema_extra={"example": "login.crm.example"})
    kinds: List[str] = Field(..., description="How an entry is made for it: sign_in, token",
                             json_schema_extra={"example": ["token"]})
    help: str = Field(default="", description="How to make a token, for a service that takes one",
                      json_schema_extra={"example": "Create a personal access token ..."})
    state: str = Field(..., description="connected, needs_connection (no entry) or needs_reconnect (the entry is dead)",
                       json_schema_extra={"example": "connected"})
    kind: str = Field(default="", description="The stored entry's kind: sign_in or token; empty with no entry",
                      json_schema_extra={"example": "token"})
    scope: str = Field(default="", description="organization (it serves every project) or project (this project's own)",
                       json_schema_extra={"example": "organization"})
    project_id: Optional[str] = Field(default=None, description="The project a project's own entry belongs to",
                                      json_schema_extra={"example": None})
    account: str = Field(default="", description="The account the entry acts as, where the provider names one",
                         json_schema_extra={"example": "ada-lovelace"})
    last4: str = Field(default="", description="The last four characters of a token", json_schema_extra={"example": "4f2a"})
    expires_at: Optional[str] = Field(default=None, description="When the token expires (ISO, UTC)",
                                      json_schema_extra={"example": "2026-12-31T00:00:00"})
    checked_at: Optional[str] = Field(default=None, description="When the provider last accepted a token (ISO, UTC)",
                                      json_schema_extra={"example": "2026-11-12T18:00:00"})
    reconnect_reason: str = Field(default="", description="Why it needs reconnecting: refresh_refused, "
                                  "validation_failed, check_failed or expired", json_schema_extra={"example": ""})
    uses: List[LockboxUse] = Field(default_factory=list, description="What the person allowed to use it, in each project")
    asked_by: List[LockboxAsker] = Field(default_factory=list, description="The MCP servers, tools bundles and "
                                         "skills bundles in the organization that ask for this entry; only these "
                                         "can be allowed to use it")
    replaces: Optional[LockboxReplacedEntry] = Field(default=None, description="The person's entry for every project, "
                                                     "when the request's project uses its own in its place")
    listed: bool = Field(default=True, description="Whether the person's lockbox lists the service: they have an "
                         "entry for it, or something the organization installed asks for it. Any other service is "
                         "one they can add", json_schema_extra={"example": True})
    code_reaches: str = Field(default="", description="What the agent's own code in a workspace reaches as the "
                              "person with this entry; empty when it cannot use the entry",
                              json_schema_extra={"example": "`gh` and `git` to github.com"})
    sign_in_reach: str = Field(default="", description="For a service whose sign-in is an app's (GitHub's): what a "
                               "sign-in reaches, said before and after signing in. Empty for any other service",
                               json_schema_extra={"example": "A sign-in reaches only the accounts and "
                                                  "organizations where this platform's GitHub app is installed"})
    install_url: str = Field(default="", description="Where the person installs that app on another account or "
                             "organization; empty when the service has no app or the platform names none",
                             json_schema_extra={"example": "https://github.com/apps/motet/installations/new"})
    installations: Optional[List[LockboxInstallation]] = Field(
        default=None, description="Where the person's sign-in reaches now: each account or organization the app is "
        "installed on that their sign-in can use, asked of the provider for this answer. Null when the entry is no "
        "app's sign-in or the provider gave no answer; empty when it reaches none",
        json_schema_extra={"example": [{"account": "ada-lovelace", "repositories": "all"}]})


class OrganizationServer(BaseModel):
    """An installed MCP server that acts as the organization, whoever calls it, and the account it acts as."""

    server_id: str = Field(..., description="The server", json_schema_extra={"example": "deepl"})
    title: str = Field(..., description="The server's name", json_schema_extra={"example": "DeepL"})
    entry: str = Field(..., description="The service of the organization's entry it reads",
                       json_schema_extra={"example": "deepl"})
    service_title: str = Field(..., description="That service's name", json_schema_extra={"example": "DeepL"})
    account: str = Field(default="", description="The account the organization's entry acts as in this project; "
                         "empty while the organization has no working entry for it",
                         json_schema_extra={"example": "acme-bot"})


class LockboxEntriesResponse(BaseModel):
    """Every service the person can have an entry for, in the organization and project they are working in."""

    project_id: str = Field(..., description="The project the list is for", json_schema_extra={"example": "default"})
    agent_accounts: bool = Field(default=False, description="Whether this project lets its members give the agent's "
                                 "own code their accounts", json_schema_extra={"example": False})
    entries: List[LockboxEntry] = Field(default_factory=list, description="Each service, by id")
    organization_servers: List[OrganizationServer] = Field(
        default_factory=list, description="The installed MCP servers that act as the organization, whoever calls "
        "them, each with the account the organization's entry acts as: whose name their actions carry")


class LockboxEntryDetail(LockboxEntry):
    """One entry, with what a sign-in's provider says about it."""

    scopes: List[str] = Field(default_factory=list, description="A sign-in's scopes",
                              json_schema_extra={"example": ["https://www.googleapis.com/auth/calendar.readonly"]})
    has_refresh_token: Optional[bool] = Field(default=None, description="Whether a sign-in can be refreshed",
                                              json_schema_extra={"example": True})
    validated: bool = Field(default=False, description="True when the provider confirmed a sign-in's token just now",
                            json_schema_extra={"example": False})


class SaveTokenRequest(BaseModel):
    """A token the person pastes for one service."""

    token: SecretStr = Field(..., description="The token. It is checked with the provider, stored, and never returned",
                             json_schema_extra={"example": "<your token>"})
    every_project: bool = Field(default=True, description="True: the entry serves every project of the organization. "
                                "False: it is the request's project's own, used there in place of the other",
                                json_schema_extra={"example": True})
    allow: Optional[str] = Field(default=None, description="A consumer (mcp:{server}, bundle:{bundle}, the agent's own code: conversation:{id}, workspace:{id}, conversations, or one of the person's schedules: schedule:{id}) to allow in the request's project "
                                 "in the same call, as saving from a tool's prompt does",
                                 json_schema_extra={"example": "mcp:github"})
    approve_changed: bool = Field(default=False, description="True says the person allows the use again for what "
                                  "it is now: what the named schedule runs now, or where the organization's own "
                                  "service sends the credential now. Required when either changed since they "
                                  "allowed it (409 without it)",
                                  json_schema_extra={"example": False})


class SetUseRequest(BaseModel):
    """Allow a tool to use an entry in the request's project, or switch that use on or off."""

    on: bool = Field(default=True, description="True allows the use or switches it on; false switches it off",
                     json_schema_extra={"example": True})
    access: Optional[Literal["read", "write"]] = Field(
        default=None, description="For the agent's own code, a skills bundle and a schedule: read (it may read at "
        "the service) or write (it may also change things there). Left out, the use keeps its level; a new one by "
        "the agent's own code or for a schedule starts at read, a new one by a skills bundle at the level the "
        "bundle declares, which is also the most it can be given. The use for all the person's chats "
        "(conversations) is read only: one chat is given write on its own",
        json_schema_extra={"example": "read"})
    approve_changed: bool = Field(
        default=False, description="True says the person allows the use again for what it is now: what one of their "
        "schedules runs now (that approval is read only unless access names a level), or where the organization's "
        "own service sends the credential now. Required to switch on, or change the level of, a use given for "
        "another (409 without it). A switch without it never allows a changed use again",
        json_schema_extra={"example": False})


class LockboxUseResponse(BaseModel):
    """A use as stored."""

    entry: str = Field(..., description="The entry's id", json_schema_extra={"example": "github"})
    use: LockboxUse = Field(..., description="The use in the request's project")


class LockboxForgetResponse(BaseModel):
    """What forgetting a use did."""

    entry: str = Field(..., description="The entry's id", json_schema_extra={"example": "github"})
    consumer: str = Field(..., description="The use forgotten", json_schema_extra={"example": "mcp:linear"})
    forgotten: bool = Field(..., description="True when the person had a use record for it in the request's project",
                            json_schema_extra={"example": True})


class LockboxRemoveResponse(BaseModel):
    """What a removal did."""

    entry: str = Field(..., description="The entry's id", json_schema_extra={"example": "github"})
    removed: bool = Field(..., description="True when an entry was removed", json_schema_extra={"example": True})
    scope: str = Field(..., description="Which entry: organization or project", json_schema_extra={"example": "organization"})


_ERRORS: Dict[int | str, Dict[str, Any]] = {
    401: {"description": "Not signed in"},
    403: {"description": "The caller is not a signed-in person"},
}
_ENTRY_ERRORS: Dict[int | str, Dict[str, Any]] = {**_ERRORS, 404: {"description": "No such service in this organization"}}


def _person(principal: Principal) -> Tuple[str, str, str]:
    """(project, tenant, principal) of a signed-in person; 403 for any other caller."""
    from ....core.security.lockbox import person_refusal
    from ....core.security.principal_directory import PERSON, principal_kind

    try:
        project_id, tenant_id, principal_id = get_principal_context(principal)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="The lockbox is a signed-in person's") from exc
    kind = principal_kind(principal)
    refusal = person_refusal(tenant_id, principal_id)
    if kind != PERSON or refusal:
        logger.warning("lockbox_caller_not_a_person", principal_id=principal_id, tenant_id=tenant_id, kind=kind,
                       reason=refusal or kind)
        raise HTTPException(status_code=403, detail="The lockbox is a signed-in person's: sign in as yourself")
    return project_id, tenant_id, principal_id


def lockbox_services(tenant_id: str) -> Dict[str, Dict[str, Any]]:
    """Every service a person of ``tenant_id`` can have an entry for, by id (``lockbox.entry_services``), with the
    ways the platform offers to connect it now (``_offered``). A blocking vault read."""
    from ....core.security.lockbox import entry_services

    return {entry: _offered(entry, service, tenant_id) for entry, service in entry_services(tenant_id).items()}


def _offered(entry: str, service: Dict[str, Any], tenant_id: str) -> Dict[str, Any]:
    """``service`` as the screens may offer it: a template's sign-in only where the platform's client for it is
    stored, when the service also takes a token, and an app's sign-in with what it reaches and where it is
    installed (``sign_in_reach``, ``install_url``)."""
    from ....core.security.lockbox_services import SOURCE_PLATFORM, service_definition
    from ....core.security.lockbox_templates import KIND_SIGN_IN, KIND_TOKEN
    from ....core.security.oauth_manager import get_oauth_manager

    found = service_definition(entry, tenant_id)
    # Only a platform service signs in through the platform's client.
    template = found.template if found is not None and found.source == SOURCE_PLATFORM else None
    if template is None or template.sign_in is None or KIND_SIGN_IN not in service["kinds"]:
        return service
    try:
        client = get_oauth_manager().platform_client(entry)
    except Exception as exc:
        # Not knowing is not offered: a sign-in that could not start is never shown as one that can.
        logger.error("lockbox_platform_client_unreadable", entry=entry, error=str(exc)[:200],
                     error_type=type(exc).__name__, exc_info=True)
        client = None
    if client is None and KIND_TOKEN in service["kinds"]:
        return {**service, "kinds": [kind for kind in service["kinds"] if kind != KIND_SIGN_IN]}
    app = template.sign_in.app
    if app is None:
        return service
    return {**service, "sign_in_reach": app.reach,
            "install_url": app.install_link(str((client or {}).get("slug") or ""))}


async def _service(tenant_id: str, entry: str) -> Dict[str, Any]:
    found = (await asyncio.to_thread(lockbox_services, tenant_id)).get((entry or "").strip())
    if found is None:
        raise HTTPException(status_code=404, detail=f"No service '{entry}' to connect in this organization")
    return found


def _uses(described: Any, targets: Dict[str, str], asking: Sequence[Mapping[str, Any]] = (),
          stamp: Any = None, narrowing: Any = None) -> List[Dict[str, Any]]:
    """The entry's uses as a row shows them. A schedule's says ``stale`` in place of the digest it was approved
    for: true when the schedule runs something else now (``targets``, by schedule id). A skills bundle's ``asked``
    is what its installed version declares (``asking``) when that is lower than the level on its record. A use of
    an organization's service says ``service_changed`` in place of the definition it was given at: true when it is
    not ``stamp``, the service's now. A use with a level says ``in_force``, the level it is used at now
    (``_in_force``), so no screen works it out again."""
    from ....core.security.lockbox_services import USE_GENERATION_FIELD, USE_REVISION_FIELD, changed_since
    from ....core.security.lockbox_uses import approval_changed, asks_less, consumer_schedule

    declared = {str(asker.get("consumer") or ""): str(asker.get("access") or "") for asker in asking}
    skills = {str(asker.get("consumer") or "") for asker in asking if asker.get("bundle_type") == "skills"}
    shown: List[Dict[str, Any]] = []
    for use in described.uses:
        row = {name: value for name, value in use.items()
               if name not in ("target", USE_REVISION_FIELD, USE_GENERATION_FIELD)}
        if stamp is not None and not use.get("implied"):
            row["service_changed"] = changed_since(use, stamp)
        consumer = str(use.get("consumer") or "")
        schedule_id = consumer_schedule(consumer)
        if schedule_id in targets:
            row["stale"] = approval_changed(use, targets[schedule_id])
        level = declared.get(consumer, "")
        if asks_less(use, level):
            row["asked"] = level
        # A schedule this listing does not know runs nothing it approved: no level is in force for it.
        known = not schedule_id or schedule_id in targets
        row["in_force"] = _in_force(use, row, level if consumer in skills else None, narrowing) if known else ""
        shown.append(row)
    return shown


def _in_force(use: Mapping[str, Any], row: Mapping[str, Any], declared: Optional[str], narrowing: Any) -> str:
    """The level a use with a level is used at now, by the rules a use is judged by (``Lockbox._resolve``): the
    record, in use; a skills bundle's at the level in force for what its installed version declares
    (``declared``); not for a changed service or schedule, nor one the narrowing refuses; capped at read when the
    organization holds the service to read. "" for a use that is not used now, and for one with no level."""
    from ....core.security import lockbox_uses as uses

    consumer = str(use.get("consumer") or "")
    code = uses.is_workspace_code(consumer) or bool(uses.consumer_schedule(consumer))
    if not code and declared is None:
        return ""
    if row.get("service_changed") or row.get("stale"):
        return ""
    if narrowing is not None and narrowing.refusal(consumer, skills=declared is not None):
        return ""
    level = (uses.level_in_force(dict(use), declared) if declared is not None
             else (uses.access_of(dict(use), consumer) if uses.in_use(use) else None))
    if level and narrowing is not None and narrowing.level_cap:
        level = uses.lower_level(level, narrowing.level_cap)
    return level or ""


async def _schedule_targets(tenant_id: str, described: List[Any]) -> Dict[str, str]:
    """The digest of what each schedule a use names runs now, by schedule id; a schedule that is gone has none.

    Read from the stored schedules, once for a whole list. Raises when they cannot be read, so an approval is
    never shown as standing on a guess.
    """
    from ....core.orchestration.scheduling.manager import ScheduledCommandManager
    from ....core.orchestration.scheduling.models import schedule_target_digest
    from ....core.security.lockbox_uses import consumer_schedule

    wanted = sorted({consumer_schedule(str(use.get("consumer") or "")) for row in described for use in row.uses}
                    - {""})
    if not wanted:
        return {}

    def read() -> Dict[str, str]:
        manager = ScheduledCommandManager()
        found = ((schedule_id, manager.get_schedule(schedule_id, tenant_id)) for schedule_id in wanted)
        return {schedule_id: schedule_target_digest(schedule) for schedule_id, schedule in found
                if schedule is not None}

    return await asyncio.to_thread(read)


def _row(service: Dict[str, Any], described: Any, asking: List[Dict[str, str]],
         replaced: Any = None, targets: Optional[Dict[str, str]] = None, *, tenant_id: str = "",
         narrowing: Any = None) -> Dict[str, Any]:
    """A response row: the service's facts, the entry's description, the servers and bundles that ask for it,
    and the entry for every project when ``described`` is the project's own in its place. ``targets`` is what
    each schedule a use names runs now (``_schedule_targets``); ``narrowing`` the organization's narrowing of the
    service (``lockbox_services.Narrowing``), none when not given."""
    from ....core.security.lockbox import listed

    from ....core.security.lockbox_services import SOURCE_ORGANIZATION, ServiceStamp

    facts: Dict[str, Any] = dict(described.to_dict())
    stamp = (ServiceStamp(generation=str(service.get("generation") or ""), revision=int(service.get("revision") or 0))
             if service.get("source") == SOURCE_ORGANIZATION else None)
    facts["uses"] = _uses(described, targets or {}, asking, stamp, narrowing)
    own = service.get("source") == SOURCE_ORGANIZATION
    facts.update(title=service["title"], description=service["description"],
                 kinds=service["kinds"], help=service["help"], sign_in_reach=service.get("sign_in_reach", ""),
                 install_url=service.get("install_url", ""), source=service.get("source") or "platform",
                 narrowed=narrowing.to_dict() if narrowing is not None else {},
                 # An organization's own service names who added it and where a token for it goes (ADR-0215).
                 added_by=tenant_id if own else "", sent_to=list(service.get("hosts") or []) if own else [],
                 signs_in_at=str(service.get("signs_in_at") or "") if own else "",
                 tokens_at=str(service.get("tokens_at") or "") if own else "")
    facts["asked_by"] = [dict(asker) for asker in asking]
    # A service nothing asks for and the person has no entry for is one they can add, not one their lockbox lists.
    # (A project's own entry that replaces another is an entry, so ``replaced`` adds nothing to the rule.)
    facts["listed"] = listed(described, asking)
    part = proxy_part(described.entry, tenant_id)
    facts["code_reaches"] = part.reaches if part is not None else ""
    if replaced is not None:
        facts["replaces"] = {"state": replaced.state, "kind": replaced.kind, "account": replaced.account,
                             "last4": replaced.last4, "expires_at": replaced.expires_at,
                             "reconnect_reason": replaced.reconnect_reason}
    return facts


async def _described_row(lockbox: Any, service: Dict[str, Any], described: Any, asking: Dict[str, List[Dict[str, str]]],
                         tenant_id: str, principal_id: str,
                         targets: Optional[Dict[str, str]] = None, narrowing: Any = None) -> Dict[str, Any]:
    """``_row`` for the entry a project uses, with the entry for every project when the project's own replaces it.

    ``targets`` is what the schedules its uses name run now, when the caller read them for a whole list; left
    out, they are read for this entry. ``narrowing`` is the organization's narrowing of the service, when the
    caller read every service's for a whole list; left out, it is read for this entry.
    """
    replaced = None
    if described.scope == SCOPE_PROJECT:
        replaced = await lockbox.organization_entry(described.entry, tenant_id, principal_id)
    if targets is None:
        targets = await _schedule_targets(tenant_id, [described])
    if narrowing is None:
        narrowing = await _narrowing(tenant_id, described.entry)
    return _row(service, described, asking.get(described.entry, []), replaced, targets, tenant_id=tenant_id,
                narrowing=narrowing)


async def _narrowing(tenant_id: str, entry: str, *, judging: bool = False) -> Any:
    """The organization's narrowing of one service, read off the event loop. Raises when it cannot be read.

    While the organization's services are not projected yet, a row shows
    no switch on and adding an entry is not refused (neither is a use);
    ``judging`` (allowing a use the switches govern) answers 503 instead,
    so a use is never allowed past switches that were not read.
    """
    from ....core.security.lockbox_services import (
        REASON_NOT_PROJECTED, Narrowing, NarrowingUnknown, narrowing_of, narrowing_words, service_definition,
    )

    try:
        return await asyncio.to_thread(narrowing_of, tenant_id, entry)
    except NarrowingUnknown as exc:
        if judging:
            found = service_definition(entry, tenant_id)
            raise HTTPException(status_code=503, detail=f"{narrowing_words(REASON_NOT_PROJECTED, found.title if found else entry)}.") from exc
        return Narrowing()


async def _narrowings(tenant_id: str) -> Dict[str, Any]:
    """Every service's narrowing the organization keeps, by service id, read once for a whole list."""
    from ....core.security.lockbox_services import organization_records

    records = await asyncio.to_thread(organization_records, tenant_id)
    return {service_id: record.narrowing for service_id, record in records.items()}


async def _installations(lockbox: Any, service: Dict[str, Any], described: Any, tenant_id: str, project_id: str,
                         principal_id: str) -> Optional[List[LockboxInstallation]]:
    """Where a connected app's sign-in reaches now (``Lockbox.installations``), for a row that offers an app; None
    for any other row, and when the provider gives no answer. Never fails the answer it is part of."""
    from ....core.security.lockbox import STATE_CONNECTED
    from ....core.security.lockbox_templates import KIND_SIGN_IN

    if not service.get("sign_in_reach") or described.kind != KIND_SIGN_IN or described.state != STATE_CONNECTED:
        return None
    try:
        found = await lockbox.installations(described.entry, tenant_id, project_id, principal_id)
    except Exception as exc:
        logger.warning("lockbox_installations_unavailable", entry=described.entry, tenant_id=tenant_id,
                       principal_id=principal_id, error=str(exc)[:200], error_type=type(exc).__name__)
        return None
    return None if found is None else [LockboxInstallation(**item.to_dict()) for item in found]


async def _asking(tenant_id: str) -> Dict[str, List[Dict[str, Any]]]:
    """The organization's servers and bundles that ask for each entry (``lockbox.entry_askers``), read off the
    event loop."""
    from ....core.security.lockbox import entry_askers

    return await asyncio.to_thread(entry_askers, tenant_id)


_BUNDLE_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")


#: A conversation's or an own workspace's id inside a consumer name: no separator of a use record's field.
_SCHEDULE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_CODE_TARGET = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def _consumer(consumer: str) -> str:
    """The use's name as stored: ``mcp:{server}``, ``bundle:{bundle}``, the agent's own code
    (``conversation:{id}``, ``workspace:{id}``, ``conversations``), or one of the person's schedules
    (``schedule:{id}``); 400 for anything else."""
    from ....core.security.lockbox_uses import (
        ALL_CONVERSATIONS_CONSUMER, MCP_CONSUMER_PREFIX, consumer_bundle, consumer_conversation, consumer_schedule,
        consumer_workspace,
    )

    name = (consumer or "").strip()
    if _BUNDLE_NAME.match(consumer_bundle(name)):
        return name
    if name == ALL_CONVERSATIONS_CONSUMER or _CODE_TARGET.match(consumer_conversation(name) or consumer_workspace(name)):
        return name
    if _SCHEDULE_ID.match(consumer_schedule(name)):
        return name
    if not name.startswith(MCP_CONSUMER_PREFIX) or len(name) == len(MCP_CONSUMER_PREFIX) or ":" in name[4:]:
        raise HTTPException(status_code=400, detail="A use names an MCP server (mcp:{server}), a tools or "
                                                    "skills bundle (bundle:{bundle}), the agent's own code: one chat "
                                                    "(conversation:{id}), one of your workspaces (workspace:{id}) "
                                                    "or all your chats (conversations), or one of your schedules "
                                                    "(schedule:{id})")
    return name


async def _project_agent_accounts(tenant_id: str, project_id: str) -> bool:
    """Whether the project lets members give the agent's own code their entries: the projected setting, the
    one a use is held to."""
    from ....core.security.lockbox import get_lockbox

    return await asyncio.to_thread(get_lockbox().project_allows_code, tenant_id, project_id)


async def _own_code_target(principal: Principal, consumer: str) -> None:
    """404 unless the chat or the workspace ``consumer`` names is the caller's in the request's project."""
    from ....core.distributed.seats import own_workspaces as own
    from ....core.security.lockbox_uses import consumer_conversation, consumer_workspace
    from ..shared.ownership import own_conversation

    conversation_id, workspace_id = consumer_conversation(consumer), consumer_workspace(consumer)
    if conversation_id:
        await own_conversation(principal, conversation_id)
    elif workspace_id:
        project_id, tenant_id, principal_id = get_principal_context(principal)
        found = await asyncio.to_thread(own.owned, tenant_id, workspace_id, project_id=project_id,
                                        owner_id=principal_id)
        if found is None:
            raise HTTPException(status_code=404, detail=f"No workspace {workspace_id} of yours in this project")


async def _own_schedule_target(principal: Principal, consumer: str) -> str:
    """The digest of what the schedule ``consumer`` names runs; 404 unless the schedule is the caller's own in
    the request's project.

    A schedule is approved by its creator and nobody else
    (``requests.own_schedule``): an admin who may manage every schedule of
    the organization still approves only their own, and a schedule with no
    creator cannot be approved. The 404 never says whether a schedule by that id
    exists for someone else. The digest is read from the stored schedule,
    never from a request.
    """
    from ....core.orchestration.scheduling.manager import ScheduledCommandManager
    from ....core.orchestration.scheduling.models import schedule_target_digest
    from ....core.orchestration.scheduling.requests import own_schedule
    from ....core.security.lockbox_uses import consumer_schedule

    project_id, tenant_id, principal_id = get_principal_context(principal)
    schedule_id = consumer_schedule(consumer)
    schedule = await asyncio.to_thread(own_schedule, ScheduledCommandManager(), tenant_id, project_id, principal_id,
                                       schedule_id)
    if schedule is None:
        raise HTTPException(status_code=404, detail=f"No schedule {schedule_id} of yours in this project")
    return schedule_target_digest(schedule)


async def _clear_refused_runs(tenant_id: str, consumer: str, entry: str) -> None:
    """Drop the schedule's refused runs for ``entry`` once its creator approves it: the row then shows the approval.
    A failure is logged; the approval stands."""
    from ....core.orchestration.scheduling.accounts import forget_refused_runs
    from ....core.security.lockbox_uses import consumer_schedule

    try:
        await asyncio.to_thread(forget_refused_runs, tenant_id, consumer_schedule(consumer), [entry])
    except Exception as exc:
        logger.warning("lockbox_refused_runs_not_cleared", tenant_id=tenant_id, consumer=consumer, entry=entry,
                       error=str(exc), error_type=type(exc).__name__, exc_info=True)


def _proxy_may_add(tenant_id: str, entry: str, what: str) -> None:
    """400 when no workspace proxy can add ``entry`` to a request, so ``what`` could never use it."""
    if proxy_part(entry, tenant_id) is None:
        raise HTTPException(status_code=400, detail=f"{what} cannot use {entry}: nothing says where its credential "
                                                    "may be sent")


async def _code_may_use(tenant_id: str, project_id: str, entry: str) -> None:
    """Refuse allowing the agent's own code to use ``entry``: 400 when no workspace proxy can add the entry to a
    request, 403 while the project's setting is off."""
    from ....core.security.lockbox import PROJECT_SETTING_OFF_WORDS

    _proxy_may_add(tenant_id, entry, "The agent's own code")
    if not await _project_agent_accounts(tenant_id, project_id):
        raise HTTPException(status_code=403, detail=f"{PROJECT_SETTING_OFF_WORDS}. An admin of the organization "
                                                    "can turn that on for the project.")


async def _bundle_may_ask(tenant_id: str, entry: str, consumer: str) -> Any:
    """400 when ``consumer`` is a bundle that may not use ``entry`` in the organization: nothing is allowed for
    a bundle that is not installed, does not name the entry (a tools bundle's manifest, a skills bundle's
    credentials), or is a tools bundle that declares no hosts. The bundle as it asks
    (``lockbox_bundles.AskingBundle``), or None for a consumer that is no bundle."""
    from ....core.distributed.redis_manager import get_sync_redis_client
    from ....core.security.lockbox_bundles import asking_bundle
    from ....core.security.lockbox_uses import consumer_bundle

    bundle = consumer_bundle(consumer)
    if not bundle:
        return None
    found = await asyncio.to_thread(asking_bundle, get_sync_redis_client("lockbox_api"), tenant_id, bundle, entry)
    if not found.ok:
        raise HTTPException(status_code=400, detail=f"This bundle cannot be allowed to use {entry}: {found.refusal}")
    return found


async def _offered_here(lockbox: Any, tenant_id: str, project_id: str, principal_id: str, entry: str,
                        title: str) -> None:
    """403 when the organization does not offer the service and the person could not see it to add: they have
    no entry for it and nothing the organization installed asks for it. Replacing an entry they have, and
    connecting one an installed server or bundle asks for, stay theirs to do."""
    from ....core.security.lockbox import listed
    from ....core.security.lockbox_services import REASON_NOT_OFFERED, narrowing_words

    if not (await _narrowing(tenant_id, entry)).not_offered:
        return
    described = await lockbox.describe(entry, tenant_id, project_id, principal_id)
    if not listed(described, (await _asking(tenant_id)).get(entry, [])):
        raise HTTPException(status_code=403, detail=f"{narrowing_words(REASON_NOT_OFFERED, title)}.")


async def _organization_allows(tenant_id: str, entry: str, consumer: str, *, skills: bool,
                               access: Optional[str]) -> None:
    """403 when the organization's narrowing of ``entry`` refuses ``consumer`` (the agent's own code, a schedule,
    a skills bundle), or holds the service to read and ``access`` asks for write. Raises when it cannot be read."""
    from ....core.security.lockbox_services import narrowing_words, service_definition
    from ....core.security.lockbox_uses import ACCESS_WRITE, consumer_schedule, is_workspace_code

    if not (skills or is_workspace_code(consumer) or consumer_schedule(consumer)):
        return  # An MCP server or a tools bundle the organization installed is never narrowed here.
    narrowing = await _narrowing(tenant_id, entry, judging=True)
    refused = narrowing.refusal(consumer, skills=skills)
    found = service_definition(entry, tenant_id)
    name = found.title if found is not None else entry
    if refused:
        raise HTTPException(status_code=403, detail=f"{narrowing_words(refused, name)}.")
    if access == ACCESS_WRITE and narrowing.read_only:
        raise HTTPException(status_code=403, detail=f"Your organization holds {name} to read only.")


async def _may_allow(principal: Principal, entry: str, consumer: str, *, on: bool = True,
                     access: Optional[str] = None) -> Optional[str]:
    """What both routes hold a use to before it is stored; the digest of what a schedule runs, None for any
    other consumer.

    The chat, workspace or schedule ``consumer`` names is the caller's
    own (404), on or off. Allowing (``on``) also needs something that may
    ask: the project lets its members give the agent's own code their
    accounts (403) and a workspace proxy can add the entry (400), for the
    agent's own code and for a schedule; a bundle may use the entry (400);
    and the organization's narrowing allows it, at ``access`` (403).
    Switching a use off is always the person's to do.
    """
    from ....core.security.lockbox_uses import consumer_schedule, is_workspace_code

    project_id, tenant_id, _principal_id = get_principal_context(principal)
    code = is_workspace_code(consumer)
    target: Optional[str] = None
    if code:
        await _own_code_target(principal, consumer)
    elif consumer_schedule(consumer):
        target = await _own_schedule_target(principal, consumer)
    if on:
        if code:
            await _code_may_use(tenant_id, project_id, entry)
        elif target is not None:
            _proxy_may_add(tenant_id, entry, "Code in a schedule's runs")
        bundle = await _bundle_may_ask(tenant_id, entry, consumer)
        await _organization_allows(tenant_id, entry, consumer, skills=bundle is not None and bundle.skills,
                                   access=access)
    return target


async def _organization_servers(tenant_id: str, project_id: str) -> List[OrganizationServer]:
    """The servers that act as the organization and the account each acts as here. A read that fails is logged and
    lists none: the person's own list never fails for it."""
    from ....core.security.lockbox import STATE_CONNECTED
    from ....core.security.lockbox_org import OrganizationLockbox, organization_entry_servers
    from ....core.security.lockbox_services import service_definition

    try:
        acting = await asyncio.to_thread(organization_entry_servers, tenant_id)
        box = OrganizationLockbox()
        found: List[OrganizationServer] = []
        for entry, servers in sorted(acting.items()):
            described = await box.describe(entry, tenant_id, project_id)
            account = described.account if described.state == STATE_CONNECTED else ""
            definition = service_definition(entry, tenant_id)
            for server in servers:
                found.append(OrganizationServer(server_id=server["server_id"], title=server["title"], entry=entry,
                                                service_title=definition.title if definition else entry,
                                                account=account))
        return found
    except Exception as exc:
        logger.warning("lockbox_organization_servers_unread", tenant_id=tenant_id, error=str(exc),
                       error_type=type(exc).__name__)
        return []


@router.get("/entries", response_model=LockboxEntriesResponse, summary="Your lockbox",
            responses={200: {"description": "The person's entries"}, **_ERRORS})
async def list_entries(principal: Principal = Depends(get_current_principal)) -> LockboxEntriesResponse:
    """
    Every service the signed-in person can have an entry for in their organization, with the entry the
    request's project uses and what uses it. A row's ``listed`` says whether their lockbox lists it (they
    have an entry, or something installed asks for it); the rest are the services they can add. A use by one
    of their schedules says ``stale`` when the schedule runs something else than they approved. Reads the
    person's own rows only; no value is returned.
    """
    from ....core.security.lockbox import get_lockbox

    from ....core.security.lockbox import listed
    from ....core.security.lockbox_services import Narrowing

    project_id, tenant_id, principal_id = _person(principal)
    lockbox = get_lockbox()
    asking = await _asking(tenant_id)
    narrowings = await _narrowings(tenant_id)
    services = sorted((await asyncio.to_thread(lockbox_services, tenant_id)).items())
    described = [await lockbox.describe(entry, tenant_id, project_id, principal_id) for entry, _ in services]
    # A service the organization does not offer is not one a person can add: only an entry they have, or one
    # something installed asks for, is listed.
    kept = [(service, row) for (entry, service), row in zip(services, described)
            if not narrowings.get(entry, Narrowing()).not_offered or listed(row, asking.get(entry, []))]
    targets = await _schedule_targets(tenant_id, [row for _, row in kept])
    entries = [LockboxEntry(**await _described_row(lockbox, service, row, asking, tenant_id, principal_id, targets,
                                                   narrowings.get(row.entry, Narrowing())),
                            installations=await _installations(lockbox, service, row, tenant_id, project_id,
                                                               principal_id))
               for service, row in kept]
    return LockboxEntriesResponse(project_id=project_id, entries=entries,
                                  agent_accounts=await _project_agent_accounts(tenant_id, project_id),
                                  organization_servers=await _organization_servers(tenant_id, project_id))


@router.get("/entries/{entry}", response_model=LockboxEntryDetail, summary="One entry",
            responses={200: {"description": "The entry the request's project uses"}, **_ENTRY_ERRORS})
async def show_entry(entry: str, principal: Principal = Depends(get_current_principal)) -> LockboxEntryDetail:
    """
    One service's entry for the signed-in person in the request's project: its state, the account it acts
    as, its expiry and what uses it. A sign-in's token is checked with its provider where the provider
    can say, after a token that is due is refreshed; no value is returned.
    """
    from ....core.security.lockbox import ALL_PROJECTS, STATE_CONNECTED, get_lockbox
    from ....core.security.lockbox_templates import KIND_SIGN_IN
    from ....core.security.oauth_manager import TokenValidationUnavailable, get_oauth_manager

    project_id, tenant_id, principal_id = _person(principal)
    service = await _service(tenant_id, entry)
    lockbox = get_lockbox()
    described = await lockbox.describe(entry, tenant_id, project_id, principal_id)
    extra: Dict[str, Any] = {}
    if described.kind == KIND_SIGN_IN:
        segment = described.project_id or ALL_PROJECTS
        try:
            # Asks the provider where it can and marks a token it rejects, as the sign-in's own status does.
            status = await get_oauth_manager().get_oauth_status(entry, principal_id, tenant_id, segment)
        except TokenValidationUnavailable as exc:
            logger.warning("lockbox_sign_in_not_validated", entry=entry, tenant_id=tenant_id,
                           principal_id=principal_id, reason=exc.reason)
            status = {}
        extra = {"scopes": [str(s) for s in status.get("scopes") or []],
                 "has_refresh_token": status.get("has_refresh_token"), "validated": bool(status.get("validated"))}
        if status and not status.get("authenticated") and described.state == STATE_CONNECTED:
            described = await lockbox.describe(entry, tenant_id, project_id, principal_id)
    row = await _described_row(lockbox, service, described, await _asking(tenant_id), tenant_id, principal_id)
    return LockboxEntryDetail(**row, **extra, installations=await _installations(
        lockbox, service, described, tenant_id, project_id, principal_id))


@router.put("/entries/{entry}", response_model=LockboxEntry, summary="Save a token",
            responses={200: {"description": "The token was accepted by its provider and stored"},
                       400: {"description": "The service takes no token, or its provider did not accept this one"},
                       409: {"description": "allow names a schedule that runs something else than the person "
                                            "approved, or a use allowed before the organization changed where "
                                            "its service sends the credential, and the request does not say "
                                            "approve_changed"},
                       503: {"description": "The token could not be checked with its provider; nothing was stored"},
                       **_ENTRY_ERRORS,
                       403: {"description": "The caller is not a signed-in person; the organization does not offer "
                                            "the service and nothing installed asks for it; or allow names a use "
                                            "the project or the organization does not allow"}})
async def save_token(entry: str, body: SaveTokenRequest,
                     principal: Principal = Depends(get_current_principal)) -> LockboxEntry:
    """
    Save a token as the signed-in person's entry for a service: for every project of the organization, or
    for the request's project only. The token is checked with its provider first; one the provider does
    not accept is not stored. The answer says which account it acts as and never carries the token. With
    ``allow`` naming a schedule the person approved for something else than it runs now, nothing is stored
    unless the request says ``approve_changed``; a use allowed before the organization changed its service is
    allowed again only with it (the token is saved, 409).
    """
    from ....core.security.lockbox import (
        SCHEDULE_CHANGED_WORDS, CheckUnavailable, LockboxError, ScheduleChanged, ServiceChanged, TokenRefused,
        get_lockbox,
    )

    project_id, tenant_id, principal_id = _person(principal)
    service = await _service(tenant_id, entry)
    from ....core.security.lockbox_uses import ACCESS_READ, is_workspace_code

    allow = _consumer(body.allow) if body.allow else None
    code = bool(allow) and is_workspace_code(allow or "")
    lockbox = get_lockbox()
    await _offered_here(lockbox, tenant_id, project_id, principal_id, entry, str(service["title"]))
    # What the allow route checks, before anything is stored.
    target = await _may_allow(principal, entry, allow) if allow else None
    if allow and target is not None and not body.approve_changed and await asyncio.to_thread(
            lockbox.schedule_changed, entry, tenant_id, project_id, principal_id, allow, target):
        # Refused before the token is stored: the person has not said they approve what it runs now.
        raise HTTPException(status_code=409, detail=SCHEDULE_CHANGED_WORDS.format(entry=entry))
    # A provider's person's entry is their project's own; anyone else's serves every project unless they say.
    every_project = entry_every_project(
        principal, body.every_project if "every_project" in body.model_fields_set else None)
    if every_project is None:
        every_project = body.every_project
    try:
        await lockbox.save_token(entry, tenant_id, principal_id, body.token.get_secret_value(),
                                 project=None if every_project else project_id)
    except TokenRefused as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except CheckUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except LockboxError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if allow:
        # The agent's own code, or a schedule, allowed with a token starts read only, whatever an earlier use
        # of it held.
        try:
            lockbox.set_use(entry, tenant_id, project_id, principal_id, allow, on=True,
                            access=ACCESS_READ if code or target is not None else None, target=target,
                            approve_changed=body.approve_changed)
        except (ScheduleChanged, ServiceChanged) as exc:
            # What the use was allowed for changed and the call did not allow it again: the token is saved, the use
            # not allowed.
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if target is not None:
            await _clear_refused_runs(tenant_id, allow, entry)
    described = await lockbox.describe(entry, tenant_id, project_id, principal_id)
    logger.info("lockbox_token_saved_via_api", entry=entry, tenant_id=tenant_id, principal_id=principal_id,
                project_id=project_id, every_project=every_project, allowed=allow or "")
    return LockboxEntry(**await _described_row(lockbox, service, described, await _asking(tenant_id), tenant_id,
                                               principal_id))


@router.delete("/entries/{entry}", response_model=LockboxRemoveResponse, summary="Remove an entry",
               responses={200: {"description": "The entry was removed"},
                          400: {"description": "The entry could not be removed"}, **_ENTRY_ERRORS})
async def remove_entry(
    entry: str,
    scope: Optional[str] = Query(default=None, description="Which entry: project (this project's own) or organization "
                                 "(the one for every project). Omitted: the one this project uses",
                                 pattern="^(project|organization)$"),
    principal: Principal = Depends(get_current_principal),
) -> LockboxRemoveResponse:
    """
    Remove the signed-in person's entry for a service: the one the request's project uses, or the one
    ``scope`` names. A sign-in is revoked at its provider when it can be. What it served is asked for again.
    """
    from ....core.security.lockbox import LockboxError, get_lockbox

    project_id, tenant_id, principal_id = _person(principal)
    await _service(tenant_id, entry)
    lockbox = get_lockbox()
    if scope is None:
        described = await lockbox.describe(entry, tenant_id, project_id, principal_id)
        if not described.kind:
            raise HTTPException(status_code=404, detail=f"You have no {entry} entry here")
        scope = described.scope
    try:
        removed = await lockbox.remove(entry, tenant_id, principal_id,
                                       project=project_id if scope == SCOPE_PROJECT else None)
    except LockboxError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=404, detail=f"You have no {entry} entry there")
    logger.info("lockbox_entry_removed_via_api", entry=entry, tenant_id=tenant_id, principal_id=principal_id,
                project_id=project_id, scope=scope)
    return LockboxRemoveResponse(entry=entry, removed=True, scope=scope)


@router.put("/entries/{entry}/uses/{consumer}", response_model=LockboxUseResponse, summary="Allow or switch a use",
            responses={200: {"description": "The use as stored"},
                       400: {"description": "The consumer is not a use's name, names a bundle that may not use "
                                            "this entry, carries an access level it cannot have (a server's or a "
                                            "tools bundle's, one above what a skills bundle declares, or write for "
                                            "all the person's chats), or is "
                                            "the agent's own code or a schedule and the entry cannot be used by "
                                            "it"},
                       **_ENTRY_ERRORS,
                       403: {"description": "The caller is not a signed-in person; the project does not let its "
                                            "members give the agent's own code their accounts; or the "
                                            "organization does not allow this use, or holds the service to read "
                                            "and the request asks for write"},
                       404: {"description": "No such service in this organization, or the chat, workspace or "
                                            "schedule is not the caller's in this project"},
                       409: {"description": "The schedule runs something else than the person approved, or the "
                                            "organization changed where its service sends the credential since "
                                            "the use was allowed, and the request does not say approve_changed"}})
async def set_use(entry: str, consumer: str, body: SetUseRequest,
                  principal: Principal = Depends(get_current_principal)) -> LockboxUseResponse:
    """
    Allow one tool to use the signed-in person's entry in the request's project, or switch that use on or
    off. It says nothing about any other project. The agent's own code is allowed the same way, for one of
    the person's chats, one of their own workspaces or all their chats, with an access level; the use for all
    their chats is read only, and one chat is given read and write on its own. A skills bundle
    is allowed at the level its installed version declares, or held to read. One of the person's own schedules
    is approved the same way, with an access level: code that runs in that schedule's runs then uses the entry
    as it does in the person's chat turns, for what the schedule runs now. When the schedule runs something
    else than the person approved, switching its use on or changing its level needs ``approve_changed``; so does
    a use of the organization's own service allowed before the organization changed where it sends the credential.
    """
    from ....core.security.lockbox import LockboxError, ScheduleChanged, ServiceChanged, get_lockbox

    project_id, tenant_id, principal_id = _person(principal)
    await _service(tenant_id, entry)
    name = _consumer(consumer)
    target = await _may_allow(principal, entry, name, on=body.on, access=body.access)
    try:
        stored = get_lockbox().set_use(entry, tenant_id, project_id, principal_id, name, on=body.on,
                                       access=body.access, target=target, approve_changed=body.approve_changed)
    except (ScheduleChanged, ServiceChanged) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LockboxError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    from ....core.security.lockbox_uses import approval_changed

    shown = {key: value for key, value in stored.items() if key != "target"}
    if target is not None and body.on:
        await _clear_refused_runs(tenant_id, name, entry)
    if target is not None:
        # Switched off, a use given for something else the schedule ran stays that: only an approval renews it.
        shown["stale"] = approval_changed(stored, target)
    return LockboxUseResponse(entry=entry, use=LockboxUse(consumer=name, project_id=project_id, **shown))


@router.delete("/entries/{entry}/uses/{consumer}", response_model=LockboxForgetResponse, summary="Forget a use",
               responses={200: {"description": "The use record is gone, or there was none"},
                          400: {"description": "The consumer is not a use's name"},
                          **_ENTRY_ERRORS})
async def forget_use(entry: str, consumer: str,
                     principal: Principal = Depends(get_current_principal)) -> LockboxForgetResponse:
    """
    Forget the signed-in person's use of their entry by one consumer in the request's project, as if it was
    never given. The Lockbox offers it for a server or a bundle that is no longer installed, whose switch serves
    nothing. Anything that still asks for the entry is asked again from the start.
    """
    from ....core.security.lockbox import LockboxError, get_lockbox

    project_id, tenant_id, principal_id = _person(principal)
    await _service(tenant_id, entry)
    name = _consumer(consumer)
    try:
        count = get_lockbox().forget_use(entry, tenant_id, project_id, principal_id, name)
    except LockboxError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return LockboxForgetResponse(entry=entry, consumer=name, forgotten=count > 0)
