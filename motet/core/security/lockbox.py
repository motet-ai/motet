"""
Motet - The Lockbox: a person's entries, used only as their owner

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    A lockbox holds entries: credentials that agents and tools use for a
    person. An entry is a sign-in (the person signed in to the service) or
    a token (the person pasted one). Three rules hold for every entry: it
    is used only where it says, it is used only by what its owner allowed,
    and nobody gets its value back. The vault is the store beneath; this
    module is the one place that reads an entry for use.

    An entry is the person's across the organization, or one project's
    own. ``Lockbox.use`` takes the project's own entry when there is one,
    else the one for every project, and answers its value or a state:
    ``needs_connection`` (no entry), ``needs_reconnect`` (the entry is
    dead), ``needs_consent`` (the person has not allowed this consumer in
    this project) or, for a bundle, ``needs_scopes`` (the person's
    sign-in does not hold a scope the bundle's installed version needs).
    It reads only as the principal the work runs as, and
    answers ``not_a_person`` to a seat, a service principal and the
    platform, and to work someone else made for the person (a schedule a
    platform admin made for them, whose grant names its ``maker``:
    ``made_by_another``). Every value it hands over is an audit row first.

    The agent's own code in a workspace is a consumer too: one chat
    (``conversation:{id}``), one of the person's own workspaces
    (``workspace:{id}``), or the person's default for all their chats in
    the project (``conversations``). Its use carries an access level
    (``read`` or ``write``), which ``use`` and ``state`` answer, and it
    needs the project's setting (``tenancy.agent_accounts``): with the
    setting off, or not readable, such a consumer is answered
    ``needs_consent`` with the reason ``project_setting_off`` whatever
    the person allowed.

    The organization may narrow a platform service
    (``lockbox_services.Narrowing``), and the narrowing is read each time
    a use is judged, before anything the person allowed: not offered, or
    not for the agent's own code, answers the agent's own code and a
    schedule's use ``needs_consent`` with the reason
    ``organization_not_offered`` or ``organization_not_for_code``; not
    offered, or not for skills bundles, answers a skills bundle the same
    with ``organization_not_offered`` or ``organization_not_for_skills``;
    held to read lowers the level in force of either to ``read``. No
    value is read for a narrowed use. While the organization's services
    are not projected yet (after a Valkey flush, until the next catalog
    reconcile) those uses answer ``needs_consent`` with the reason
    ``organization_services_unknown``: the switches are never assumed off.
    An MCP server and a tools bundle are never narrowed here.

    ``describe`` answers what a list shows and never the value, and
    ``state`` answers only whether a consumer could use the entry now.
    ``use`` and ``state`` also answer the entry's revision
    (``lockbox_revisions``): a random id written with the value each time
    a token is saved or a sign-in is made or refreshed, so that whatever
    was started with the value can tell when it is no longer the entry.
    ``entry_services`` names every service a person of an organization
    can have an entry for, and ``listed`` says which of them a person's
    lockbox lists. ``save_token`` checks a pasted token with its
    template's request and stores it with the account it acts as;
    ``remove`` deletes an entry and ``remove_in_use`` the one a project
    uses;
    ``set_use`` records what the person allowed; a schedule's approval
    that was given for something else than the schedule runs now is
    switched on or given a level only by a call that says the person
    approves what it runs now (``ScheduleChanged`` otherwise). ``check`` runs the
    template's request on a stored token: 200 records the account and the
    expiry, 401 marks the entry as needing reconnect, anything else
    changes nothing. ``held_services`` answers, for the organization's
    admin, which services each person has an entry for and whether it
    needs reconnecting, from the vault's row ids and the reconnect index
    alone: no row is read, so no value, last four, account or expiry.

Dependencies:
    - motet.core.security.vault_client: the store (a seat's is ``HttpVaultClient``)
    - motet.core.security.oauth_manager: a sign-in's tokens and their refresh
    - motet.core.security.lockbox_services: each service's definition (its kinds, check and sign-in) and the
      organization's narrowing of it
    - motet.core.security.lockbox_templates: the template models and expiry parsing
    - motet.core.security.lockbox_uses: what a person allowed to use an entry
    - motet.core.security.lockbox_bundles / vault_mcp_integration: the installed bundles and servers that ask for an entry
    - motet.core.security.lockbox_revisions: an entry's revision, minted with each write of its secret
    - motet.core.security.connection_health: the index of entries that need reconnecting
    - motet.core.audit.events: the audit row of a use
    - httpx: the check request

Usage:
    from motet.core.security.lockbox import get_lockbox, STATE_CONNECTED

    lockbox = get_lockbox()
    used = await lockbox.use("github", "acme", "research", "ada", "mcp:github")
    if used.state == STATE_CONNECTED:
        token = used.value
    await lockbox.save_token("github", "acme", "ada", pasted)             # for every project
    await lockbox.save_token("github", "acme", "ada", pasted, project="research")
    lockbox.set_use("github", "acme", "research", "ada", "mcp:github", on=True)
    lockbox.forget_use("github", "acme", "research", "ada", "mcp:linear")   # a use of a server that is gone
    (await lockbox.describe("github", "acme", "research", "ada")).to_dict()   # never the value
    entry_askers("acme")   # {"github": [{"consumer": "mcp:github", ...}, {"consumer": "bundle:gh-skills", ...}]}

Notes:
    - A sign-in of an organization's service is checked (``check``) only
      while it stands for the definition: one made at another definition,
      with another token address than the definition's (``_token_url``), or
      already dead sends its access token to no check address and answers
      ``not_checked``; one with another token address is dead.
    - An organization's own service (an ``org_`` id) is judged by its
      definition's revision too: a use record, a code grant or a sign-in
      given at an older revision answers ``needs_consent`` (a sign-in
      ``needs_reconnect``) with ``organization_changed_service``; a token
      saved at an older revision is not sent to its check address until it
      is saved again; its check is held to the endpoint rule and sent through
      a pinned session. ``remove_service`` removes one its admin removes, in
      one order: the definition, people's entries, the organization's own
      entries (with their shares and seats), then every use record.
    - Ids. A token entry's vault id is
      ``lockbox:entry:{entry}:{tenant}:{project}:{principal}`` and a
      sign-in's is the OAuth token key,
      ``oauth:tokens:{entry}:{tenant}:{project}:{principal}``. An entry for
      every project has ``ALL_PROJECTS`` (``_all``) where a project's own
      entry has its project. A project id is a lowercase slug that starts
      with a letter or a digit (``tenant_keys.TENANT_ID_PATTERN``), so no
      project can be named ``_all``; ``project_segment`` refuses any
      project that is not such a slug. A sign-in stored with a project in
      its id is that project's own entry.
    - Rows. Both kinds are the person's own vault rows
      (``CredentialScope.PRINCIPAL``), which the vault gives only to their
      owner, whatever project the request is in. A token row holds
      ``value``, ``account``, ``last4``, ``expires_at``, ``checked_at`` and,
      after a check the provider answered 401, ``needs_reconnect``.
    - Kinds. A service with a template takes the kinds the template lists;
      any other service is a sign-in. An entry is one kind at one place:
      ``save_token`` replaces a sign-in at the same place once the token
      is accepted (revoked as ``remove`` revokes it), and a completed
      sign-in replaces a pasted token there (``drop_token_row``, called by
      the OAuth manager). The use records stay.
    - A service principal (a name an installed bundle declares under
      ``run_as``) has no entry of its own. When a call to an MCP server
      finds none and the command's grant marks the work as that bundle's
      (``runas``: ``run_as_bundle``, which the API passes verified; a worker
      reads its own command's grant), ``use`` and ``state`` answer for the
      organization's entry an admin shared with it (``lockbox_org``): the
      share and the server's use must both hold, or the answer is
      ``needs_consent``. A person's grant carries no ``runas``, so a
      person's call never reaches that, whatever their id.
    - Who. ``person_refusal`` names what is not a person by its id: no
      tenant or the platform's, no principal, ``system`` and ``system:…``,
      ``seat:…``, ``service:…``, ``service-account:…`` and the
      organization's own principal ``_org`` (its entries are
      ``lockbox_org``'s). A bundle's
      ``run_as`` principal has an ordinary name; it has no entry and none
      can be made for it, so it is answered ``needs_connection``.
    - Order. ``use`` answers ``needs_reconnect`` before ``needs_consent``:
      reconnecting from a tool's prompt allows that tool in the same step.
      A sign-in is refreshed only after consent.
    - A stored row that does not decrypt answers ``needs_reconnect``
      (``unreadable``) from ``use`` and ``state``: the new entry replaces it.
    - A use after ``expires_at`` answers ``needs_reconnect`` and marks the
      entry (``expired``). A sign-in whose refresh the provider refuses is
      marked by the OAuth manager and answered the same way.
    - Audit. Only a value handed over is a use. The row is written first
      and a failed append raises ``LockboxError``; a state is logged, not
      audited. ``describe`` and ``check`` record nothing.
    - A sign-in is consent for its own server. A sign-in that is a
      project's own entry counts as allowed for the server of the same id
      (``mcp:{entry}``) in that project when no use record says otherwise;
      a record that switches that use off is obeyed. So nobody is asked to
      allow the server they signed in to, and a sign-in stored with no
      record is used as before. After a lost Valkey a switched-off use of
      that one server is on again. Every other consumer, and every entry
      that serves every project, needs a record.
    - Use records are kept when a token is replaced. Removing a project's
      own entry forgets that project's records; removing the entry for
      every project forgets the records of every project that has no entry
      of its own. The person is then asked again, since a different
      account may answer next. The person's tool views of the MCP servers
      that read the entry in those projects go with the records
      (``mcp.tool_lists.clear_person_views_sync``).
    - A chat with no use record of its own uses the person's default for
      all their chats (``lockbox_uses.workspace_use``); a chat's own
      record decides for that chat, switched off included.
    - A skills bundle (``bundle:{id}`` whose installed version is of type
      ``skills``) uses an entry at the lower of the level its version
      declares for it and the level the person allowed
      (``lockbox_uses.level_in_force``). It answers ``needs_consent`` when
      the version declares more than the person answered for
      (``bundle_asks_more``) or names no credential for the entry
      (``bundle_not_asking``). ``set_use`` takes ``access`` for it, at or
      below the declared level. A tools bundle's use has no level and is
      judged by its record, and by ``lockbox_bundles.asking_bundle``
      where its value is served.
    - A bundle the person allowed whose installed version names
      ``scopes_needed`` (a skills bundle's credential, or a tools bundle's
      ``permissions.entries`` mapping) is answered ``needs_scopes`` with no value and no
      audit row until the stored sign-in records every one of them, by
      exact name (``missing_scopes`` lists the rest). The check reads the
      row's ``scope`` and asks no provider. A sign-in that records none,
      and a token, which has none, are answered ``needs_scopes`` with the
      reason ``scopes_not_recorded``. A refresh can narrow what a sign-in
      holds, so ``use`` checks the refreshed row again. Consent comes
      first: nobody is asked to widen a sign-in for a bundle they have not
      allowed.
    - Events. Saving or removing a token and setting an MCP server's use
      publish ``mcp.auth_updated`` or ``mcp.auth_revoked`` with the entry,
      the person and the project (``None`` for every project). A use by a
      bundle's code or by the agent's own code publishes nothing: its next
      read asks again, and nothing holds a value on its behalf. The vault
      publishes ``vault.credential_changed`` for the row. A publish that
      fails is logged and the write stands.
    - A seat holds no vault key and reaches no provider: its ``check``
      asks the API (``HttpVaultClient.check_entry``), and ``save_token``
      and ``remove`` are refused there. A worker seat asks the API to
      describe the entry of the person whose command it runs
      (``describe``, ``HttpVaultClient.describe_entry``) and to remove the
      one their project uses (``remove_in_use``,
      ``HttpVaultClient.remove_entry``), each under that command's user
      grant: how the agent's own lockbox tools answer without a token
      ever reaching the seat.
    - ``check(..., min_interval_seconds=N)`` runs at most one check of an
      entry in N seconds, whatever the outcome, and answers ``not_checked``
      in between (a marker at ``{T}:lockbox:checked:…`` that expires). The
      seat route passes ``CHECK_FLOOR_SECONDS``, so a seat cannot spend a
      person's rate limit with the provider.
    - The check request is built only from the template, follows no
      redirect, and never logs the token or the provider's body.
    - ``check`` on a sign-in whose template has a check (GitHub's) runs
      it on the access token, refreshed first when due: 401 marks the
      sign-in (``check_failed``), 200 changes nothing.
    - ``reach`` is what an agent is told about an app's sign-in: its
      ``installations`` and the app's install link. A worker seat asks the
      API for it (``HttpVaultClient.entry_reach``).
    - ``installations`` says where an app's sign-in reaches (its
      template's ``sign_in.app``): the accounts the app is installed on
      that the sign-in can use, asked of the provider with the sign-in's
      own token (``list_installations``). None for no verdict; no audit
      row, as nothing is handed over; never on a seat.
    - ``use(..., check_after_seconds=N)`` checks a token entry whose last
      check is older than N seconds before handing its value over (the MCP
      manager passes a day): a 401 answers ``needs_reconnect``, anything
      else decides nothing and the value is used.
    - ``state`` is what ``use`` would answer, with no value, no refresh and
      no audit row. A seat asks the API for it
      (``HttpVaultClient.entry_state``), so a worker seat learns whether to
      prompt without ever receiving a token.
    - Every vault, Valkey and audit call made while reading an entry runs
      on a worker thread (``asyncio.to_thread``), never on the caller's
      event loop: a worker reading one person's entry keeps
      serving its other commands, and the API's loop stays free.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import httpx
import structlog

from motet.core.distributed.tenant_keys import (
    PLATFORM_OWN_TENANTS,
    TENANT_ID_PATTERN,
    is_platform_tenant_id,
    normalize_tenant_id,
)

from motet_sdk.vault_ids import LOCKBOX_ENTRY_CREDENTIAL_PREFIX, PERSON_SIGN_IN_CREDENTIAL_PREFIX

from . import connection_health as health
from . import lockbox_revisions as revisions
from . import lockbox_uses as uses
from .record_errors import RecordUnreadable
from .lockbox_services import (
    REASON_NOT_PROJECTED,
    REASON_SERVICE_CHANGED,
    PLATFORM_STAMP,
    Narrowing,
    NarrowingUnknown,
    changed_since,
    current_stamp,
    generation_changed,
    is_organization_id,
    narrowing_of,
    own_server,
    service_changed_words,
    service_definition,
)
from .lockbox_templates import (
    check_is_due,
    KIND_SIGN_IN,
    KIND_TOKEN,
    LockboxTemplate,
    parse_expiry,
    utc_now_iso,
)
from .system_principals import SYSTEM_PROJECT_ID, is_reserved_system_principal_id

if TYPE_CHECKING:
    from .lockbox_org import OrganizationLockbox

logger = structlog.get_logger(__name__)

#: The project part of an entry that serves every project. No project can have this id.
ALL_PROJECTS = "_all"
#: The principal part of the organization's own rows and use records (``lockbox_org``); no person has it.
ORGANIZATION_PRINCIPAL = "_org"
# One copy with the SDK's policy (``motet_sdk.vault_ids``), which refuses both to command and bundle code.
TOKEN_ENTRY_PREFIX = LOCKBOX_ENTRY_CREDENTIAL_PREFIX
SIGN_IN_PREFIX = PERSON_SIGN_IN_CREDENTIAL_PREFIX

SCOPE_ORGANIZATION = "organization"
SCOPE_PROJECT = "project"

STATE_CONNECTED = "connected"
STATE_NEEDS_CONNECTION = "needs_connection"
STATE_NEEDS_CONSENT = "needs_consent"
STATE_NEEDS_RECONNECT = "needs_reconnect"
#: The person's sign-in does not hold every scope a skills bundle's installed version needs.
STATE_NEEDS_SCOPES = "needs_scopes"
#: The work does not run as a person, so it has no entry to use.
STATE_NOT_A_PERSON = "not_a_person"

CHECK_OK = "ok"
CHECK_REFUSED = "refused"
CHECK_INCONCLUSIVE = "inconclusive"
#: The entry has no check to run (a sign-in, or a template without one).
CHECK_NONE = "not_checked"

#: The least time between two checks of one entry that a seat may ask for.
CHECK_FLOOR_SECONDS = 300
_CHECKED_KEY = "lockbox:checked"

#: Why an entry whose stored row does not decrypt needs reconnecting.
REASON_UNREADABLE = "unreadable"
#: ``not_a_person``: the work was made for the person by someone else (its grant's ``maker``).
REASON_MADE_BY_ANOTHER = "made_by_another"
#: What a person or an agent is told when the project's setting for the agent's own code is off.
PROJECT_SETTING_OFF_WORDS = "This project does not let its members give agents' own code their accounts"
#: Why the agent's own code is not allowed whatever the person chose: the project's setting is off.
REASON_PROJECT_SETTING_OFF = "project_setting_off"
#: ``needs_consent`` for a skills bundle whose installed version declares more than the person answered for.
REASON_BUNDLE_ASKS_MORE = "bundle_asks_more"
#: ``needs_consent`` for a skills bundle whose installed version names no credential for the entry: nothing the
#: person allows changes it.
REASON_BUNDLE_NOT_ASKING = "bundle_not_asking"
#: ``needs_scopes`` for a sign-in that records its scopes and lacks some of the ones needed.
REASON_SCOPES_MISSING = "scopes_missing"
#: ``needs_scopes`` for an entry that records no scopes to check: a sign-in with none on its row, or a token.
REASON_SCOPES_NOT_RECORDED = "scopes_not_recorded"

#: Why an organization's token is not checked: it was saved before the organization changed where it goes.
SERVICE_CHANGED_CHECK_WORDS = ("your organization changed where this service's token is sent or checked; save the "
                               "token again to check it")

SIGN_IN_NOT_CHECKED_WORDS = ("this sign-in no longer stands for where your organization's service goes, or it "
                             "stopped working; sign in again to check it")


def _token_address_moved(row: Mapping[str, Any], entry: str, tenant: str) -> bool:
    """Whether an organization's sign-in's row was made with another token address (``_token_url``) than its
    definition's now. Every such sign-in records the address at its callback, so a row that names none is held to
    no address and counts as moved: the person signs in again."""
    made_at = str(row.get("_token_url") or "")
    if not made_at:
        return True
    found = service_definition(entry, tenant)
    return found is None or found.sign_in is None or found.sign_in.token_url != made_at


#: A token entry is checked again at an instance build when its last check is older than this.
CHECK_AFTER_SECONDS = 86400

#: A token shorter than this shows no last four characters.
_LAST4_MIN_LENGTH = 12
_NOT_A_PERSON_PREFIXES = (("seat:", "seat"), ("service:", "service_principal"),
                          ("service-account:", "service_principal"))


class LockboxError(Exception):
    """A lockbox write or use that could not be carried out; the message says why and never holds a value."""


class TokenRefused(LockboxError):
    """The provider answered 401 to a token a person tried to save."""


class ScheduleChanged(LockboxError):
    """What a schedule runs is no longer what its person approved, and the call did not say it approves that."""


class ServiceChanged(LockboxError):
    """The organization changed where its own service sends the credential since the use was allowed, and the call
    did not say it allows the use again (``approve_changed``): a switch is not an answer."""


class CheckUnavailable(LockboxError):
    """A token could not be checked (the provider unreachable or answering neither 200 nor 401), so it was not saved."""


#: What a person is told when a schedule they allowed runs something else now and is switched on or given a
#: level without their saying they approve that.
SCHEDULE_CHANGED_WORDS = ("What this schedule runs has changed since you allowed it to use {entry}, so its runs "
                          "do not use it. Allow it again for what it runs now.")
#: Why switching on a use the organization's change left waiting is refused: only allowing it again approves it.
SERVICE_CHANGED_USE_WORDS = "{changed} since this use was allowed, so it uses nothing until it is allowed again."


def is_lockbox_entry_credential(credential_id: Optional[str]) -> bool:
    """True for a lockbox token entry's vault id (``lockbox:entry:…``)."""
    return (credential_id or "").strip().startswith(TOKEN_ENTRY_PREFIX)


def is_sign_in_credential(credential_id: Optional[str]) -> bool:
    """True for a person's sign-in row (the OAuth token key, ``oauth:tokens:…``)."""
    return (credential_id or "").strip().startswith(SIGN_IN_PREFIX)


def person_refusal(tenant_id: Optional[str], principal_id: Optional[str]) -> Optional[str]:
    """Why ``principal_id`` is not a person who can own or use an entry (``platform``, ``seat``,
    ``service_principal``), or None for a person."""
    tenant = normalize_tenant_id(tenant_id)
    principal = (principal_id or "").strip()
    if not tenant or is_platform_tenant_id(tenant) or tenant in PLATFORM_OWN_TENANTS:
        return "platform"
    if not principal or principal == "system" or is_reserved_system_principal_id(principal):
        return "platform"
    if principal == ORGANIZATION_PRINCIPAL:
        # The organization's own entries are its admins' to make (``lockbox_org``), never a person's.
        return "organization"
    for prefix, what in _NOT_A_PERSON_PREFIXES:
        if principal.startswith(prefix):
            return what
    return None


def made_by_another(principal_id: Optional[str], maker: Optional[str] = None) -> Optional[str]:
    """``made_by_another`` when the running work was made for ``principal_id`` by someone else, else None.

    ``maker`` is the verified grant's (the API passes it); None reads the running command's own grant.
    """
    if maker is None:
        from .lockbox_org import grant_maker

        maker = grant_maker()
    found = (maker or "").strip()
    return REASON_MADE_BY_ANOTHER if found and found != (principal_id or "").strip() else None


def entry_services(tenant_id: str) -> Dict[str, Dict[str, Any]]:
    """Every service a person of ``tenant_id`` can have an entry for, by id: its title, kinds, and help text.

    Every service with a definition (``lockbox_services.service_definitions``:
    the platform's templates and the organization's own, a token's and a
    sign-in's alike, whether or not a server that uses one is installed).
    A remote MCP server's sign-in is the organization's definition.
    ``source`` is ``platform`` or ``organization``;
    ``revision`` is the definition's (0 for the platform's), ``hosts``
    where a workspace's proxy sends an entry for it, and ``signs_in_at``
    the host a person signs in at for a sign-in the organization's admin
    defined, and ``tokens_at`` the host its codes and refresh tokens go to
    ("" for any other).
    """
    from urllib.parse import urlsplit

    from .lockbox_services import is_own_sign_in, service_definitions

    return {service_id: {"title": found.title, "kinds": list(found.kinds), "help": found.help,
                         "description": found.description,
                         "source": found.source, "revision": found.revision, "generation": found.generation,
                         "hosts": list(found.proxy.hosts) if found.proxy is not None else [],
                         # A sign-in its admin defined: the host a person is sent to sign in at, and the one its
                         # codes and refresh tokens go to.
                         "signs_in_at": (urlsplit(found.sign_in.auth_url).hostname or "").lower()
                         if is_own_sign_in(found) and found.sign_in is not None else "",
                         "tokens_at": (urlsplit(found.sign_in.token_url).hostname or "").lower()
                         if is_own_sign_in(found) and found.sign_in is not None else ""}
            for service_id, found in service_definitions(tenant_id).items()}


def listed(described: "EntryDescription", asking: Sequence[Any]) -> bool:
    """Whether a person's lockbox lists a service: they have an entry for it (working or not), or something the
    organization installed asks for it (``asking``). Any other service is one they can add."""
    return bool(asking) or described.state != STATE_NEEDS_CONNECTION


def entry_askers(tenant_id: str) -> Dict[str, List[Dict[str, Any]]]:
    """What the organization installed that asks for each entry, MCP servers first: ``{entry: [asker, ...]}``.

    A server is ``{"consumer", "server_id", "title"}``. A bundle is
    ``{"consumer", "title", "bundle_id", "bundle_type", "access", "publisher", "hosts"}``, for each installed
    bundle that may ask (``lockbox_bundles.bundles_asking``). The Lockbox API and the agent's list both answer
    from this, on the API and on a worker seat. A registry that cannot be read raises.
    """
    from motet.core.distributed.redis_manager import get_sync_redis_client

    from .lockbox_bundles import bundles_asking
    from .vault_mcp_integration import person_entry_servers

    askers: Dict[str, List[Dict[str, Any]]] = {}
    for entry, servers in person_entry_servers(tenant_id).items():
        askers.setdefault(entry, []).extend({"consumer": uses.mcp_consumer(s["server_id"]), **s} for s in servers)
    for entry, bundles in bundles_asking(get_sync_redis_client("lockbox_askers"), tenant_id).items():
        askers.setdefault(entry, []).extend(
            {"consumer": uses.bundle_consumer(b.bundle_id), "title": b.bundle_id, "bundle_id": b.bundle_id,
             "bundle_type": b.kind, "access": b.access, "publisher": b.publisher, "hosts": list(b.hosts)}
            for b in bundles)
    return askers


def sign_in_provider(entry: str, tenant_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """Who a sign-in entry signs in with: ``{"provider", "scopes", "auth_url"}``, or None for an entry that is
    no sign-in.

    Where the sign-in is defined is the service's definition
    (``service_definition(entry, tenant_id).source``). A remote MCP server's sign-in answers no
    ``auth_url``: a person signs in through the API, which holds its client.
    """
    from .lockbox_services import sign_in

    found = sign_in(entry, tenant_id)
    if found is None:
        return None
    definition = service_definition(entry, tenant_id)
    remote = definition is not None and bool(definition.mcp_server)
    return {"provider": found.provider or entry, "scopes": list(found.scopes),
            "auth_url": "" if remote else found.auth_url}


def project_segment(project: Optional[str]) -> str:
    """The project part of an entry's id: ``ALL_PROJECTS`` for None, else the project.

    Raises ``ValueError`` for anything that is not a project id (a
    lowercase slug that starts with a letter or a digit), the empty string
    and ``ALL_PROJECTS`` itself included: only None means every project.
    """
    if project is None:
        return ALL_PROJECTS
    name = project.strip()
    if not TENANT_ID_PATTERN.match(name):
        raise ValueError(f"not a project id: {project!r} (pass None for an entry that serves every project)")
    return name


def in_project(project_id: Optional[str]) -> str:
    """The project a request names, as an entry's id part: its own, else the system project's
    (``SYSTEM_PROJECT_ID``), never every project. ``ValueError`` for one that is not a project id."""
    return project_segment((project_id or "").strip() or SYSTEM_PROJECT_ID)


def _entry_id(entry: str) -> str:
    name = (entry or "").strip()
    if not name or ":" in name or any(ch.isspace() for ch in name):
        raise ValueError(f"not an entry id: {entry!r}")
    return name


def _owner(tenant_id: Optional[str], principal_id: Optional[str]) -> Tuple[str, str]:
    tenant, principal = normalize_tenant_id(tenant_id), (principal_id or "").strip()
    if not tenant:
        raise ValueError("tenant_id is required for a lockbox entry")
    if not principal:
        raise ValueError("principal_id is required for a lockbox entry")
    return tenant, principal


def entry_vault_id(entry: str, tenant_id: Optional[str], principal_id: Optional[str],
                   project: Optional[str] = None) -> str:
    """The vault id of a person's token entry: the one for every project when ``project`` is None, else that
    project's own. Raises ``ValueError`` for an empty tenant or principal."""
    tenant, principal = _owner(tenant_id, principal_id)
    return f"{TOKEN_ENTRY_PREFIX}{_entry_id(entry)}:{tenant}:{project_segment(project)}:{principal}"


def sign_in_vault_id(entry: str, tenant_id: Optional[str], principal_id: Optional[str],
                     project: Optional[str] = None) -> str:
    """The vault id of a person's sign-in entry: the OAuth token key, with ``ALL_PROJECTS`` as its project
    for the one that serves every project."""
    from .oauth_manager import _make_oauth_tokens_key

    tenant, principal = _owner(tenant_id, principal_id)
    return _make_oauth_tokens_key(_entry_id(entry), tenant, project_segment(project), principal)


def entry_kinds(entry: str, tenant_id: Optional[str] = None) -> Tuple[str, ...]:
    """The kinds an entry of this service can be: its definition's, or a sign-in for a service with none.
    ``tenant_id`` None asks the platform's templates alone."""
    found = service_definition(entry, tenant_id)
    return found.kinds if found is not None else (KIND_SIGN_IN,)


def _template(entry: str, tenant_id: Optional[str]) -> Optional[LockboxTemplate]:
    """The template-shaped definition of the service ``entry`` names for ``tenant_id``, or None."""
    found = service_definition(entry, tenant_id)
    return found.template if found is not None else None


def _title(entry: str, tenant_id: Optional[str]) -> str:
    """The service's title, for words a person reads; its id when it has no definition."""
    found = _template(entry, tenant_id)
    return found.title if found is not None else entry


def _last4(value: str) -> str:
    return value[-4:] if len(value) >= _LAST4_MIN_LENGTH else ""


def _expired(expires_at: Optional[str]) -> bool:
    from .oauth_manager import token_due

    return token_due(expires_at, margin_seconds=0)


@dataclass(frozen=True)
class EntryUse:
    """What ``Lockbox.use`` answers: the value when ``state`` is ``connected``, else why there is none."""

    state: str
    value: Optional[str] = field(default=None, repr=False)
    kind: str = ""
    scope: str = ""
    account: str = ""
    expires_at: Optional[str] = None
    reason: str = ""
    #: The project part of the entry's id (the project of a project's own entry, ``ALL_PROJECTS`` otherwise).
    segment: str = ""
    #: The entry's revision (``lockbox_revisions``): what a holder of the value compares to learn it changed.
    revision: str = ""
    #: The use's access level (``read`` or ``write``) for the agent's own code in a workspace and for a skills
    #: bundle (the level in force); "" for any other consumer.
    access: str = ""
    #: ``needs_scopes``: the scopes the consumer needs that the entry does not hold.
    missing_scopes: Tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.state == STATE_CONNECTED and bool(self.value)


@dataclass(frozen=True)
class EntryState:
    """What ``Lockbox.state`` answers: the state ``use`` would answer for a consumer, and nothing secret."""

    state: str
    kind: str = ""
    scope: str = ""
    #: The project part of the entry's id: the project of a project's own entry, ``ALL_PROJECTS`` otherwise.
    segment: str = ""
    reason: str = ""
    #: The entry's revision: a random id minted when its secret was written, never derived from it.
    revision: str = ""
    #: The use's access level for the agent's own code in a workspace or for a skills bundle, when it is allowed;
    #: "" otherwise.
    access: str = ""
    #: ``needs_scopes``: the scopes the consumer needs that the entry does not hold.
    missing_scopes: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class EntryDescription:
    """What a list shows for one entry in one project. It has no field for the value."""

    entry: str
    title: str
    state: str
    kind: str = ""
    scope: str = ""
    project_id: Optional[str] = None
    account: str = ""
    last4: str = ""
    expires_at: Optional[str] = None
    checked_at: Optional[str] = None
    reconnect_reason: str = ""
    uses: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CheckResult:
    """How a check ended: ``ok`` (200), ``refused`` (401), ``inconclusive`` (anything else) or ``not_checked``."""

    outcome: str
    status: int = 0
    account: str = ""
    expires_at: Optional[str] = None
    checked_at: Optional[str] = None
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class _Found:
    """One stored entry: its kind, where it serves, its row, and its mark in the reconnect index."""

    kind: str
    project: Optional[str]
    row: Dict[str, Any]

    @property
    def scope(self) -> str:
        return SCOPE_ORGANIZATION if self.project is None else SCOPE_PROJECT

    @property
    def segment(self) -> str:
        return project_segment(self.project)

    @property
    def revision(self) -> str:
        """The revision stored with the value: ``revision`` in a token's row, ``_revision`` in a sign-in's."""
        return str(self.row.get("revision" if self.kind == KIND_TOKEN else "_revision") or "")


def _scope_gap(found: _Found, needed: Sequence[str]) -> Tuple[Tuple[str, ...], str]:
    """The scopes of ``needed`` the stored entry does not hold and why: ``((), "")`` when it holds them all.

    Reads what the row records and never the credential. Names are
    compared exactly: a broader scope does not stand in for a narrower one.
    An entry that records no scopes is held to have none of them.
    """
    from .oauth_manager import recorded_scopes

    if not needed:
        return (), ""
    held = recorded_scopes(found.row) if found.kind == KIND_SIGN_IN else ()
    if not held:
        return tuple(needed), REASON_SCOPES_NOT_RECORDED
    missing = tuple(scope for scope in needed if scope not in held)
    return missing, REASON_SCOPES_MISSING if missing else ""


async def run_check(template: LockboxTemplate, value: str, *,
                    transport: Optional[httpx.AsyncBaseTransport] = None) -> CheckResult:
    """Ask the provider whose token ``value`` is, with the one request the template describes.

    200 answers ``ok`` with the account and, where the provider reports
    it, the expiry; 401 answers ``refused``; a timeout, a connection error
    or any other status answers ``inconclusive``. Never raises, never
    follows a redirect, and never logs the token or the provider's body.
    """
    check = template.check
    if check is None:
        return CheckResult(outcome=CHECK_NONE)
    headers = dict(check.headers)
    headers[check.auth_header] = f"{check.auth_scheme} {value}".strip() if check.auth_scheme else value
    try:
        if is_organization_id(template.id) and transport is None:
            # An organization's admin chose this address: it is held to the endpoint rule at the connect too.
            status, answer_headers, raw = await _organization_check(check, headers)
        else:
            async with httpx.AsyncClient(timeout=check.timeout, follow_redirects=False,
                                         transport=transport) as client:
                response = await client.request(check.method, check.url, headers=headers)
            status, answer_headers, raw = response.status_code, response.headers, response.content
    except Exception as exc:
        logger.warning("lockbox_check_unreachable", entry=template.id, error_type=type(exc).__name__)
        return CheckResult(outcome=CHECK_INCONCLUSIVE, detail=f"{type(exc).__name__} reaching the service")
    now = utc_now_iso()
    if status == 401:
        return CheckResult(outcome=CHECK_REFUSED, status=401, checked_at=now)
    if status != 200:
        logger.warning("lockbox_check_inconclusive", entry=template.id, status=status)
        return CheckResult(outcome=CHECK_INCONCLUSIVE, status=status,
                           detail=f"the service answered HTTP {status}")
    account = ""
    if check.account_field:
        try:
            body = json.loads(raw or b"")
        except ValueError:
            body = None
        account = str(body.get(check.account_field) or "") if isinstance(body, dict) else ""
        if not account:
            logger.warning("lockbox_check_names_no_account", entry=template.id, field=check.account_field)
            return CheckResult(outcome=CHECK_INCONCLUSIVE, status=200, detail="the service named no account")
    expires_at: Optional[str] = None
    if template.expiry.header:
        reported = answer_headers.get(template.expiry.header)
        expires_at = parse_expiry(reported)
        if reported and expires_at is None:
            logger.warning("lockbox_check_expiry_unreadable", entry=template.id, header=template.expiry.header)
    return CheckResult(outcome=CHECK_OK, status=200, account=account, expires_at=expires_at, checked_at=now)


#: The most of an organization's check answer that is read.
MAX_ORGANIZATION_CHECK_BYTES = 64 * 1024


async def _organization_check(check: Any, headers: Dict[str, str]) -> Tuple[int, Mapping[str, str], bytes]:
    """The check request of an organization's own service: (status, headers, at most 64 KiB of the body).

    Its address is checked again with the endpoint rule
    (``security.endpoint_urls``) and dialled through a pinned session, so a
    name that resolves to a private address by now, or rebinds between the
    check and the connect, is never sent the token. A local stack that
    allows private addresses (``MOTET_MCP_REMOTE_ALLOW_PRIVATE``) allows them
    here too. No redirect is followed. Raises when it is refused or cannot
    be reached.
    """
    import aiohttp

    from motet.core.mcp.remote_bridge import allow_private

    from .endpoint_urls import endpoint_url_refusal, pinned_session

    private = allow_private()
    refused = await asyncio.to_thread(endpoint_url_refusal, check.url, allow_private=private)
    if refused:
        raise ConnectionError(f"the check address is refused: {refused}")
    async with pinned_session(allow_private=private, connect_timeout_seconds=check.timeout) as session:
        async with session.request(check.method, check.url, headers=headers, allow_redirects=False,
                                   timeout=aiohttp.ClientTimeout(total=check.timeout)) as response:
            body = await response.content.read(MAX_ORGANIZATION_CHECK_BYTES)
            return response.status, dict(response.headers), body


class Lockbox:
    """A person's entries: the one reader of an entry for use, and the writes that keep it."""

    def __init__(self, *, vault: Optional[Any] = None, oauth: Optional[Any] = None, redis: Optional[Any] = None,
                 transport: Optional[httpx.AsyncBaseTransport] = None, registry: Optional[Any] = None) -> None:
        self._vault = vault
        self._oauth = oauth
        self._redis = redis
        self._transport = transport
        self._registry = registry

    # ------------------------------------------------------------------ parts

    @property
    def vault(self) -> Any:
        """The vault client given at construction, else this process's (asked each time, never kept)."""
        if self._vault is not None:
            return self._vault
        from .vault_client import get_vault_client

        return get_vault_client()

    @property
    def oauth(self) -> Any:
        """The OAuth manager given at construction, else this process's (asked each time, never kept)."""
        if self._oauth is not None:
            return self._oauth
        from .oauth_manager import get_oauth_manager

        return get_oauth_manager()

    def _on_seat(self) -> bool:
        from .seat_vault_client import HttpVaultClient

        return isinstance(self.vault, HttpVaultClient)

    def _organization(self) -> "OrganizationLockbox":
        """The organization's lockbox over this one's vault, Valkey and transport."""
        from .lockbox_org import OrganizationLockbox

        return OrganizationLockbox(vault=self._vault, redis=self._redis, transport=self._transport,
                                   registry=self._registry)

    async def _service_principal(self, tenant: str, principal: str, consumer: str,
                                 run_as_bundle: Optional[str]) -> str:
        """The bundle whose service-principal work this call is, or "": its grant marks it so (``runas``; the
        API passes the verified claim as ``run_as_bundle``, a worker reads its own command's grant) and that bundle
        declares ``principal`` under ``run_as`` now, for a call to an MCP server. Asked only once the principal has
        no entry of its own, and never decided by the name alone."""
        if not consumer.startswith(uses.MCP_CONSUMER_PREFIX):
            return ""
        from .lockbox_org import grant_run_as
        from .lockbox_shares import declaring_bundle

        marked = (run_as_bundle if run_as_bundle is not None else grant_run_as()).strip()
        if not marked:
            return ""
        declaring = await asyncio.to_thread(declaring_bundle, tenant, principal, redis=self._registry)
        return marked if declaring == marked else ""

    def _bundle(self, tenant: str, consumer: str, entry: str) -> Optional[Any]:
        """``consumer`` as a bundle that uses ``entry`` (``lockbox_bundles.AskingBundle``), judged from the
        version the organization runs; None for a consumer that is no bundle. Raises when the bundle registry
        cannot be read."""
        bundle = uses.consumer_bundle(consumer)
        if not bundle:
            return None
        from .lockbox_bundles import asking_bundle

        registry = self._registry
        if registry is None:
            from motet.core.distributed.redis_manager import get_sync_redis_client

            registry = get_sync_redis_client("lockbox_bundles")
        return asking_bundle(registry, tenant, bundle, entry)

    def _scopes_needed(self, tenant: str, consumer: str, entry: str) -> Tuple[str, ...]:
        """The scopes ``consumer``'s installed version needs the entry to hold: a skills bundle's credential's, a
        tools bundle's ``permissions.entries`` mapping's; () for any other consumer. Raises when the bundle
        registry cannot be read."""
        found = self._bundle(tenant, consumer, entry)
        return tuple(found.scopes_needed) if found is not None and found.ok else ()

    def _skills_bundle(self, tenant: str, consumer: str, entry: str) -> Optional[Any]:
        """``consumer`` as a skills bundle that uses ``entry``; None for any other consumer, a tools bundle's
        included."""
        found = self._bundle(tenant, consumer, entry)
        return found if found is not None and found.skills else None

    @staticmethod
    def _context(tenant: str, principal: str, project: Optional[str]) -> Any:
        from motet.core.commands.base import CommandContext

        return CommandContext(task_id="lockbox", principal_id=principal, tenant_id=tenant,
                              project_id=project or SYSTEM_PROJECT_ID)

    async def _row(self, kind: str, entry: str, tenant: str, principal: str,
                   project: Optional[str]) -> Optional[Dict[str, Any]]:
        """One entry's stored row at one place (a project's own, or every project's), or None."""
        if kind == KIND_TOKEN:
            row = await asyncio.to_thread(
                self.vault.get_credential, credential_key=entry_vault_id(entry, tenant, principal, project),
                context=self._context(tenant, principal, project))
            return dict(row) if isinstance(row, dict) and row.get("value") else None
        tokens = await asyncio.to_thread(self.oauth.read_tokens, entry, principal, tenant, project_segment(project))
        return dict(tokens) if isinstance(tokens, dict) and tokens.get("access_token") else None

    async def _find(self, entry: str, tenant: str, principal: str, project: str) -> Optional[_Found]:
        """The entry ``project`` uses: its own when there is one, else the one for every project."""
        kinds = entry_kinds(entry, tenant)
        for place in (project, None):
            for kind in (KIND_TOKEN, KIND_SIGN_IN):
                if kind not in kinds:
                    continue
                row = await self._row(kind, entry, tenant, principal, place)
                if row is not None:
                    return _Found(kind=kind, project=place, row=row)
        return None

    def _reconnect_reason(self, found: _Found, entry: str, tenant: str, principal: str) -> str:
        """Why the stored entry is dead (a reason of ``connection_health``), or "" when nothing says so.

        A sign-in to an organization's service made at another definition
        (another generation or revision), or with another token address than
        the definition's now, is dead too (``REASON_SERVICE_CHANGED``): the
        person signs in again where it goes now. So is a token saved for another generation: the service it was
        given to was removed and one was made again under its id.
        """
        if is_organization_id(entry):
            current = current_stamp(entry, tenant, redis=self._redis)
            if found.kind == KIND_SIGN_IN and changed_since(found.row, current, sign_in=True):
                return REASON_SERVICE_CHANGED
            if found.kind == KIND_SIGN_IN and _token_address_moved(found.row, entry, tenant):
                # Made with another token address than the definition names now (a record changed without its
                # revision): nothing of it is used or sent anywhere.
                return REASON_SERVICE_CHANGED
            if found.kind == KIND_TOKEN and generation_changed(found.row, current):
                # A token saved for a service since removed is never used for one made again under its id.
                return REASON_SERVICE_CHANGED
        if found.kind == KIND_TOKEN and found.row.get("needs_reconnect"):
            return str(found.row["needs_reconnect"])
        if found.kind == KIND_SIGN_IN and found.row.get("_needs_reauth"):
            return health.REASON_VALIDATION_FAILED
        mark = health.marked(tenant, entry, found.segment, principal, redis=self._redis)
        if mark is not None:
            return mark["reason"] or health.REASON_VALIDATION_FAILED
        dead_at_expiry = found.kind == KIND_TOKEN or not found.row.get("refresh_token")
        if dead_at_expiry and _expired(found.row.get("expires_at")):
            health.mark_needs_reconnect(tenant, entry, found.segment, principal, reason=health.REASON_EXPIRED,
                                        redis=self._redis)
            return health.REASON_EXPIRED
        return ""

    # -------------------------------------------------------------------- use

    async def use(self, entry: str, tenant_id: Optional[str], project_id: Optional[str],
                  principal_id: Optional[str], consumer: str, *, parent_command_id: str = "", task_id: str = "",
                  conversation_id: str = "", check_after_seconds: Optional[float] = None,
                  consumer_version: str = "", schedule_id: str = "", run_as_bundle: Optional[str] = None,
                  keep_awake: str = "", keep_awake_by: str = "", maker: Optional[str] = None) -> EntryUse:
        """The value of the entry ``project_id`` uses, for ``consumer``, as the principal the work runs as.

        ``consumer_version`` is the installed version of a bundle that
        reads it, ``schedule_id`` the schedule whose fire the read is
        made in, and ``keep_awake`` the kept-awake workspace seat a platform
        renewal reads for with ``keep_awake_by`` the person whose keep-awake
        it is, all for the audit row. ``maker`` is who made the work, from
        a verified grant (``made_by_another``; None reads the running
        command's grant).

        Answers ``EntryUse``: ``connected`` with the value, or
        ``needs_connection``, ``needs_reconnect``, ``needs_consent``,
        ``needs_scopes`` or ``not_a_person`` with none. Raises ``VaultUnavailable`` when the
        vault cannot be read and ``LockboxError`` when the use could not be
        recorded; neither is ever answered as a state.
        """
        entry = _entry_id(entry)
        consumer = (consumer or "").strip()
        if not consumer:
            raise ValueError("consumer is required to use an entry")
        refusal = person_refusal(tenant_id, principal_id) or made_by_another(principal_id, maker)
        if refusal:
            logger.info("lockbox_use_not_a_person", entry=entry, consumer=consumer, tenant_id=tenant_id,
                        principal_id=principal_id, reason=refusal)
            return EntryUse(state=STATE_NOT_A_PERSON, reason=refusal)
        tenant, principal = _owner(tenant_id, principal_id)
        project = in_project(project_id)

        try:
            state, found, reason, access, missing = await self._resolve(entry, tenant, project, principal, consumer)
        except RecordUnreadable:
            # The row is there and does not open: it is useless, and a new entry replaces it.
            return self._state(STATE_NEEDS_RECONNECT, entry, tenant, project, principal, consumer,
                               reason=REASON_UNREADABLE)
        marked = await self._service_principal(tenant, principal, consumer, run_as_bundle) \
            if state == STATE_NEEDS_CONNECTION and found is None else ""
        if marked:
            # Work its grant marks as a bundle's service principal has no entry of its own: it uses the organization's
            # entry an admin shared with it, and nothing else (``lockbox_org``). A person's work is never marked.
            return await self._organization().use(
                entry, tenant, project, consumer, principal=principal, parent_command_id=parent_command_id,
                task_id=task_id, conversation_id=conversation_id, check_after_seconds=check_after_seconds,
                schedule_id=schedule_id, run_as_bundle=marked)
        if state != STATE_CONNECTED or found is None:
            return self._state(state, entry, tenant, project, principal, consumer, found, reason, missing)
        if found.kind == KIND_TOKEN and check_after_seconds is not None and check_is_due(
                _template(entry, tenant), found.row.get("checked_at"), check_after_seconds):
            checked = await self.check(entry, tenant, project, principal)
            if checked.outcome == CHECK_REFUSED:
                return self._state(STATE_NEEDS_RECONNECT, entry, tenant, project, principal, consumer, found,
                                   health.REASON_CHECK_FAILED)
        if found.kind == KIND_SIGN_IN:
            fresh = await self._refreshed(found, entry, tenant, principal)
            if fresh is None:
                return self._state(STATE_NEEDS_RECONNECT, entry, tenant, project, principal, consumer, found,
                                   health.REASON_REFRESH_REFUSED)
            if fresh is not found:
                # The provider's answer to a refresh says what the sign-in holds now, which can be less.
                missing, why = _scope_gap(fresh, await asyncio.to_thread(self._scopes_needed, tenant, consumer, entry))
                if why:
                    return self._state(STATE_NEEDS_SCOPES, entry, tenant, project, principal, consumer, fresh, why,
                                       missing)
            found = fresh
        value = str(found.row.get("value" if found.kind == KIND_TOKEN else "access_token") or "")
        if not value:
            return self._state(STATE_NEEDS_CONNECTION, entry, tenant, project, principal, consumer)

        from motet.core.audit.events import record_entry_use

        try:
            await asyncio.to_thread(
                record_entry_use, tenant_id=tenant, principal_id=principal, project_id=project, entry=entry,
                kind=found.kind, consumer=consumer, scope=found.scope, parent_command_id=parent_command_id,
                task_id=task_id, conversation_id=conversation_id, consumer_version=consumer_version,
                schedule_id=schedule_id,
                **({"keep_awake": keep_awake, "keep_awake_by": keep_awake_by} if keep_awake else {}))
        except Exception as exc:
            logger.error("lockbox_use_not_recorded", entry=entry, consumer=consumer, tenant_id=tenant,
                         principal_id=principal, error=str(exc), error_type=type(exc).__name__, exc_info=True)
            raise LockboxError(f"The use of {entry} could not be recorded, so it was not used") from exc
        return EntryUse(state=STATE_CONNECTED, value=value, kind=found.kind, scope=found.scope,
                        account=str(found.row.get("account") or ""), expires_at=found.row.get("expires_at"),
                        segment=found.segment, revision=found.revision, access=access)

    async def _resolve(self, entry: str, tenant: str, project: str, principal: str,
                       consumer: str) -> Tuple[str, Optional[_Found], str, str, Tuple[str, ...]]:
        """(state, the entry ``project`` uses, why it is not ``connected``, the access level, the scopes it lacks)
        for ``consumer``: what ``use`` decides before it refreshes, checks or records anything. The reason is ""
        for ``connected``; the access level is the use's when the consumer is the agent's own code and it is
        connected, "" otherwise.

        A skills bundle (``bundle:{id}`` whose installed version is of type ``skills``) is connected at the
        level in force: the lower of the level its installed version declares for the entry and the level the
        person allowed. It is ``needs_consent`` when the person has not allowed it, switched it off, or
        answered for a lower declared level than the version declares now, and ``needs_scopes`` when it is
        allowed and the entry does not hold every scope the version needs. A tools bundle the person allowed is
        ``needs_scopes`` on the same terms for the scopes its manifest names for the entry."""
        code = uses.is_workspace_code(consumer)
        narrowing: Optional[Narrowing] = None
        if code or uses.consumer_schedule(consumer):
            # The organization's narrowing comes first: no project setting or person's answer widens it.
            narrowing, refused = await self._narrowed(tenant, entry, consumer, skills=False)
            if refused:
                return STATE_NEEDS_CONSENT, None, refused, "", ()
        if code and not await asyncio.to_thread(self.project_allows_code, tenant, project):
            # The project's setting comes first: no entry a person connects or allows changes this answer.
            return STATE_NEEDS_CONSENT, None, REASON_PROJECT_SETTING_OFF, "", ()
        bundle = await asyncio.to_thread(self._bundle, tenant, consumer, entry)
        if bundle is not None and not bundle.kind:
            # Not installed here, or its installed version cannot be read: there is nothing to say what it may do
            # with the entry, so a use the person once allowed does not stand in for it.
            logger.info("lockbox_bundle_not_installed", entry=entry, consumer=consumer, tenant_id=tenant,
                        reason=bundle.refusal)
            return STATE_NEEDS_CONSENT, None, REASON_BUNDLE_NOT_ASKING, "", ()
        skills = bundle if bundle is not None and bundle.skills else None
        if skills is not None:
            narrowing, refused = await self._narrowed(tenant, entry, consumer, skills=True)
            if refused:
                return STATE_NEEDS_CONSENT, None, refused, "", ()
        if bundle is not None and not bundle.ok:
            # The installed version may not use the entry (it does not ask for it, its code declares no hosts, or
            # the entry is an MCP server's sign-in): no entry a person connects or allows changes this answer.
            logger.info("lockbox_bundle_not_asking", entry=entry, consumer=consumer, tenant_id=tenant,
                        reason=bundle.refusal)
            return STATE_NEEDS_CONSENT, None, REASON_BUNDLE_NOT_ASKING, "", ()
        found = await self._find(entry, tenant, principal, project)
        if found is None:
            return STATE_NEEDS_CONNECTION, None, "", "", ()
        reason = await asyncio.to_thread(self._reconnect_reason, found, entry, tenant, principal)
        if reason:
            return STATE_NEEDS_RECONNECT, found, reason, "", ()
        current = await asyncio.to_thread(current_stamp, entry, tenant, redis=self._redis)
        if current is None:
            # An organization's id with no definition that can be read: nothing is sent anywhere for it.
            return STATE_NEEDS_CONSENT, found, REASON_NOT_PROJECTED, "", ()
        if code:
            # A chat's own record, else the person's default for all chats; an own workspace's own record.
            grant = await asyncio.to_thread(uses.code_grant, tenant, entry, project, principal, consumer,
                                            redis=self._redis)
            if grant and changed_since(grant, current):
                # Given for where the organization's service sent the credential then: the person answers again.
                return STATE_NEEDS_CONSENT, found, REASON_SERVICE_CHANGED, "", ()
            access = grant["access"] if grant else None
            if access and narrowing is not None and narrowing.level_cap:
                # Held to read by the organization: whatever the person gave, the use reads only.
                access = uses.lower_level(access, narrowing.level_cap)
            return (STATE_CONNECTED, found, "", access, ()) if access else (STATE_NEEDS_CONSENT, found, "", "", ())
        if skills is not None:
            stored = await asyncio.to_thread(uses.record, tenant, entry, project, principal, consumer,
                                             redis=self._redis)
            level = uses.level_in_force(stored, skills.access)
            if level and changed_since(stored, current):
                return STATE_NEEDS_CONSENT, found, REASON_SERVICE_CHANGED, "", ()
            if level and narrowing is not None and narrowing.level_cap:
                level = uses.lower_level(level, narrowing.level_cap)
            if level:
                missing, why = _scope_gap(found, skills.scopes_needed)
                return (STATE_NEEDS_SCOPES, found, why, "", missing) if why else (STATE_CONNECTED, found, "", level, ())
            again = uses.in_use(stored) and uses.asks_again(stored, skills.access)
            return STATE_NEEDS_CONSENT, found, REASON_BUNDLE_ASKS_MORE if again else "", "", ()
        allowed, stale = await asyncio.to_thread(self._allowed, found, entry, tenant, project, principal, consumer,
                                                 current)
        if stale:
            return STATE_NEEDS_CONSENT, found, REASON_SERVICE_CHANGED, "", ()
        if not allowed:
            return STATE_NEEDS_CONSENT, found, "", "", ()
        if bundle is not None and bundle.ok:
            # A tools bundle whose manifest names scopes for the entry: held to them once the person allowed it.
            missing, why = _scope_gap(found, bundle.scopes_needed)
            if why:
                return STATE_NEEDS_SCOPES, found, why, "", missing
        return STATE_CONNECTED, found, "", "", ()

    async def _narrowed(self, tenant: str, entry: str, consumer: str, *,
                        skills: bool) -> Tuple[Optional[Narrowing], str]:
        """(the organization's narrowing of the service, why it refuses ``consumer``'s use or ""). A narrowing that
        is not projected yet refuses (``REASON_NOT_PROJECTED``): the switches are the organization's control, so the
        use waits for them."""
        try:
            narrowing = await asyncio.to_thread(self.narrowing, tenant, entry)
        except NarrowingUnknown:
            logger.warning("lockbox_use_narrowing_unknown", entry=entry, consumer=consumer, tenant_id=tenant)
            return None, REASON_NOT_PROJECTED
        refused = narrowing.refusal(consumer, skills=skills)
        if refused:
            logger.info("lockbox_use_narrowed", entry=entry, consumer=consumer, tenant_id=tenant, reason=refused)
        return narrowing, refused

    def narrowing(self, tenant: str, entry: str) -> Narrowing:
        """The organization's narrowing of the service ``entry`` names (``lockbox_services.narrowing_of``), read
        from the tenant's projection each time it is asked. Raises when it cannot be read, so a use is never
        judged on a narrowing that was not read."""
        return narrowing_of(tenant, entry, redis=self._redis)

    def project_allows_code(self, tenant: str, project: str) -> bool:
        """Whether the project lets members give agents' own code their entries: the setting the tenant's
        projection holds, which is what a use is held to. One that is not projected reads as off: a permission
        that cannot be read is not given. Raises when Valkey cannot be reached."""
        from motet.core.tenancy.agent_accounts import projected_agent_accounts

        return projected_agent_accounts(self._redis, tenant, project or uses.DEFAULT_PROJECT) is True

    async def state(self, entry: str, tenant_id: Optional[str], project_id: Optional[str],
                    principal_id: Optional[str], consumer: str, *,
                    run_as_bundle: Optional[str] = None, maker: Optional[str] = None) -> EntryState:
        """Whether ``consumer`` could use the entry ``project_id`` uses now: the state, and nothing secret.

        What ``use`` would answer before it refreshes or checks, with no
        value and no audit row. A seat asks the API. Raises what a vault or
        Valkey that cannot be read raises; an outage is never a state.
        """
        entry = _entry_id(entry)
        consumer = (consumer or "").strip()
        if not consumer:
            raise ValueError("consumer is required to ask an entry's state")
        refusal = person_refusal(tenant_id, principal_id) or made_by_another(principal_id, maker)
        if refusal:
            return EntryState(state=STATE_NOT_A_PERSON, reason=refusal)
        tenant, principal = _owner(tenant_id, principal_id)
        project = in_project(project_id)
        if self._on_seat():
            answer = await asyncio.to_thread(self.vault.entry_state, entry, consumer,
                                             self._context(tenant, principal, project))
            return EntryState(state=str(answer["state"]), kind=str(answer.get("kind") or ""),
                              scope=str(answer.get("scope") or ""), segment=str(answer.get("segment") or ""),
                              reason=str(answer.get("reason") or ""), revision=str(answer.get("revision") or ""),
                              access=str(answer.get("access") or ""),
                              missing_scopes=tuple(str(s) for s in answer.get("missing_scopes") or ()))
        try:
            state, found, reason, access, missing = await self._resolve(entry, tenant, project, principal, consumer)
        except RecordUnreadable:
            return EntryState(state=STATE_NEEDS_RECONNECT, reason=REASON_UNREADABLE)
        marked = await self._service_principal(tenant, principal, consumer, run_as_bundle) \
            if state == STATE_NEEDS_CONNECTION and found is None else ""
        if marked:
            return await self._organization().state(entry, tenant, project, consumer, principal=principal,
                                                    run_as_bundle=marked)
        return EntryState(state=state, kind=found.kind if found else "", scope=found.scope if found else "",
                          segment=found.segment if found else "", reason=reason,
                          revision=found.revision if found else "", access=access, missing_scopes=missing)

    def _allowed(self, found: _Found, entry: str, tenant: str, project: str, principal: str, consumer: str,
                 current: Any = PLATFORM_STAMP) -> Tuple[bool, bool]:
        """(whether ``consumer`` may use the entry in ``project``: its use record, or a sign-in's own server;
        whether its use record was given at another definition than ``current``, the organization's service's now)."""
        stored = uses.record(tenant, entry, project, principal, consumer, redis=self._redis)
        if stored is not None:
            allowed = uses.in_use(stored)
            return allowed, allowed and changed_since(stored, current)
        # A sign-in made at an older revision is dead before this is asked (``_reconnect_reason``).
        return _implied_use(found, own_server(entry, tenant), consumer), False

    @staticmethod
    def _state(state: str, entry: str, tenant: str, project: str, principal: str, consumer: str,
               found: Optional[_Found] = None, reason: str = "", missing: Tuple[str, ...] = ()) -> EntryUse:
        logger.info("lockbox_use_state", state=state, entry=entry, consumer=consumer, tenant_id=tenant,
                    project_id=project, principal_id=principal, reason=reason,
                    kind=found.kind if found else "", scope=found.scope if found else "")
        return EntryUse(state=state, kind=found.kind if found else "", scope=found.scope if found else "",
                        reason=reason, missing_scopes=missing)

    async def _refreshed(self, found: _Found, entry: str, tenant: str, principal: str) -> Optional[_Found]:
        """A sign-in's row, refreshed first when it is due; None when the provider refuses the refresh."""
        from .oauth_manager import refresh_due

        if not refresh_due(found.row):
            return found
        segment = found.segment
        if self._on_seat():
            # A seat reaches no token endpoint: the API refreshes, and the row is read again.
            await asyncio.to_thread(self.vault.refresh_oauth, entry, self._context(tenant, principal, segment))
            tokens = await asyncio.to_thread(self.oauth.read_tokens, entry, principal, tenant, segment)
        else:
            try:
                tokens, _ = await self.oauth.refresh_if_due(entry, principal, tenant, segment,
                                                            emit_auth_updated=False)
            except ValueError as exc:
                # The provider refused; the OAuth manager marked the sign-in.
                logger.warning("lockbox_sign_in_refresh_refused", entry=entry, tenant_id=tenant,
                               principal_id=principal, error=str(exc)[:200])
                return None
        if not isinstance(tokens, dict) or not tokens.get("access_token") or tokens.get("_needs_reauth"):
            return None
        if _expired(tokens.get("expires_at")):
            return None
        return _Found(kind=KIND_SIGN_IN, project=found.project, row=dict(tokens))

    # --------------------------------------------------------------- describe

    async def describe(self, entry: str, tenant_id: Optional[str], project_id: Optional[str],
                       principal_id: Optional[str]) -> EntryDescription:
        """What a list shows for the entry ``project_id`` uses: its kind, state, account, last four, expiry,
        when it was last checked and what uses it. Never the value; not a use, so nothing is recorded.

        A worker seat asks the API, for the person whose command it runs
        (``HttpVaultClient.describe_entry``); what the API cannot answer
        raises ``VaultUnavailable``, never "no entry".
        """
        entry = _entry_id(entry)
        tenant, principal = _owner(tenant_id, principal_id)
        project = in_project(project_id)
        if self._on_seat():
            answer = await asyncio.to_thread(self.vault.describe_entry, entry,
                                             self._context(tenant, principal, project))
            return EntryDescription(**{name: answer[name] for name in EntryDescription.__dataclass_fields__
                                       if name in answer})
        template = _template(entry, tenant)
        title = template.title if template is not None else entry
        records = await asyncio.to_thread(uses.uses_of, tenant, entry, principal, redis=self._redis)
        found = await self._find(entry, tenant, principal, project)
        if found is None:
            return EntryDescription(entry=entry, title=title, state=STATE_NEEDS_CONNECTION, uses=records)
        server = await asyncio.to_thread(own_server, entry, tenant)
        implied = uses.mcp_consumer(server) if server else ""
        if implied and _implied_use(found, server, implied) and not any(
                use["consumer"] == implied and use["project_id"] == project for use in records):
            # The sign-in's own server, allowed by the sign-in itself: shown with the records.
            records = [*records, {"consumer": implied, "project_id": project, "allowed": True, "on": True,
                                  "since": 0.0, "implied": True}]
        reason = await asyncio.to_thread(self._reconnect_reason, found, entry, tenant, principal)
        row = found.row
        return EntryDescription(
            entry=entry, title=title, state=STATE_NEEDS_RECONNECT if reason else STATE_CONNECTED, kind=found.kind,
            scope=found.scope, project_id=found.project, account=str(row.get("account") or ""),
            last4=str(row.get("last4") or "") if found.kind == KIND_TOKEN else "",
            expires_at=row.get("expires_at"), checked_at=row.get("checked_at"), reconnect_reason=reason,
            uses=records)

    async def organization_entry(self, entry: str, tenant_id: Optional[str],
                                 principal_id: Optional[str]) -> Optional[EntryDescription]:
        """The person's entry for every project, described, or None when they have none.

        For a view of a project that uses its own entry: the entry it is
        used in place of. Never the value; not a use, so nothing is recorded,
        and its uses are left out (they are listed with the entry in use).
        """
        entry = _entry_id(entry)
        tenant, principal = _owner(tenant_id, principal_id)
        template = _template(entry, tenant)
        for kind in (KIND_TOKEN, KIND_SIGN_IN):
            if kind not in entry_kinds(entry, tenant):
                continue
            row = await self._row(kind, entry, tenant, principal, None)
            if row is None:
                continue
            found = _Found(kind=kind, project=None, row=row)
            reason = await asyncio.to_thread(self._reconnect_reason, found, entry, tenant, principal)
            return EntryDescription(
                entry=entry, title=template.title if template is not None else entry,
                state=STATE_NEEDS_RECONNECT if reason else STATE_CONNECTED, kind=kind, scope=SCOPE_ORGANIZATION,
                project_id=None, account=str(row.get("account") or ""),
                last4=str(row.get("last4") or "") if kind == KIND_TOKEN else "",
                expires_at=row.get("expires_at"), checked_at=row.get("checked_at"), reconnect_reason=reason)
        return None

    # ------------------------------------------------------------------ writes

    def _require_writer(self, tenant_id: Optional[str], principal_id: Optional[str]) -> Tuple[str, str]:
        refusal = person_refusal(tenant_id, principal_id)
        if refusal:
            raise LockboxError(f"Only a person has lockbox entries ({refusal})")
        if self._on_seat():
            raise LockboxError("A lockbox entry is saved and removed through the API, never from a seat")
        return _owner(tenant_id, principal_id)

    def _store_token_row(self, entry: str, tenant: str, principal: str, project: Optional[str],
                         row: Dict[str, Any]) -> None:
        from .vault_service import CredentialScope, CredentialType

        stored = self.vault.store_credential(
            credential_key=entry_vault_id(entry, tenant, principal, project), credential_data=row,
            context=self._context(tenant, principal, project), credential_type=CredentialType.BEARER_TOKEN,
            scope=CredentialScope.PRINCIPAL)
        if not stored:
            raise LockboxError(f"The vault did not store the {entry} entry")

    async def save_token(self, entry: str, tenant_id: Optional[str], principal_id: Optional[str], value: str, *,
                         project: Optional[str] = None) -> EntryDescription:
        """Check a pasted token and store it as the person's entry: for every project, or ``project``'s own.

        Runs the template's check first. 200 stores the token with the
        account it acts as and its expiry; 401 raises ``TokenRefused``;
        anything else raises ``CheckUnavailable``. Storing clears the
        reconnect mark and publishes ``mcp.auth_updated``. A sign-in at the
        same place is replaced: it is removed once the token is accepted
        (revoked at the provider where its template can), and the use
        records stay. Raises ``LockboxError`` for a service that takes no
        token.
        """
        entry = _entry_id(entry)
        tenant, principal = self._require_writer(tenant_id, principal_id)
        segment = project_segment(project)
        token = (value or "").strip()
        if not token:
            raise LockboxError("A token is required")
        template = _template(entry, tenant)
        if template is None or not template.accepts(KIND_TOKEN):
            raise LockboxError(f"{entry} does not take a token")
        replaces_sign_in = template.accepts(KIND_SIGN_IN) and bool(
            await self._row(KIND_SIGN_IN, entry, tenant, principal, project))

        # A new revision with every saved token: an MCP instance built from the one before is then
        # known to be stale. Random, never derived from the token.
        row: Dict[str, Any] = {"value": token, "account": "", "last4": _last4(token), "expires_at": None,
                               "checked_at": None, "revision": revisions.new_revision()}
        if is_organization_id(entry):
            # Saved for where the organization's service sends and checks it now (``check`` holds a row to it).
            current = await asyncio.to_thread(current_stamp, entry, tenant, redis=self._redis)
            if current is None:
                raise LockboxError(f"{entry} is not one of the organization's services")
            row.update(current.fields())
        if template.check is not None:
            checked = await run_check(template, token, transport=self._transport)
            if checked.outcome == CHECK_REFUSED:
                raise TokenRefused(f"{template.title} did not accept the token")
            if checked.outcome != CHECK_OK:
                raise CheckUnavailable(
                    f"The token could not be checked with {template.title} ({checked.detail}); try again")
            row.update(account=checked.account, expires_at=checked.expires_at, checked_at=checked.checked_at)
        if replaces_sign_in:
            # An entry is one kind: the accepted token takes the sign-in's place.
            answer = await self.oauth.revoke_credentials(entry, principal, tenant, segment, revoke_at_provider=True)
            if not answer.get("success"):
                raise LockboxError(f"The {entry} sign-in this token replaces was not removed: {answer.get('message')}")
            logger.info("lockbox_sign_in_replaced_by_token", entry=entry, tenant_id=tenant, principal_id=principal,
                        project_id=segment)
        self._store_token_row(entry, tenant, principal, project, row)
        health.clear(tenant, entry, segment, principal, redis=self._redis)
        logger.info("lockbox_token_saved", entry=entry, tenant_id=tenant, principal_id=principal, project_id=segment,
                    has_expiry=bool(row["expires_at"]))
        _publish("mcp.auth_updated", entry, tenant, principal, project, status="authorized",
                 expires_at=row["expires_at"])
        return await self._described_at(entry, template, tenant, principal, project, row)

    async def _described_at(self, entry: str, template: LockboxTemplate, tenant: str, principal: str,
                            project: Optional[str], row: Dict[str, Any]) -> EntryDescription:
        return EntryDescription(
            entry=entry, title=template.title, state=STATE_CONNECTED, kind=KIND_TOKEN,
            scope=SCOPE_ORGANIZATION if project is None else SCOPE_PROJECT, project_id=project,
            account=str(row.get("account") or ""), last4=str(row.get("last4") or ""),
            expires_at=row.get("expires_at"), checked_at=row.get("checked_at"),
            uses=uses.uses_of(tenant, entry, principal, redis=self._redis))

    async def remove(self, entry: str, tenant_id: Optional[str], principal_id: Optional[str], *,
                     project: Optional[str] = None, kinds: Optional[Sequence[str]] = None) -> bool:
        """Delete the person's entry for every project, or ``project``'s own; True when there was one.

        A token row is deleted; a sign-in is revoked as the OAuth manager
        revokes it, at the provider too. The reconnect mark is cleared,
        ``mcp.auth_revoked`` is published, and the use records the entry
        served are forgotten.
        """
        entry = _entry_id(entry)
        tenant, principal = self._require_writer(tenant_id, principal_id)
        segment = project_segment(project)
        removed = False
        # ``kinds`` names them for a service whose definition its admin already removed.
        kinds = tuple(kinds) if kinds is not None else entry_kinds(entry, tenant)
        if KIND_TOKEN in kinds and await self._row(KIND_TOKEN, entry, tenant, principal, project):
            removed = bool(self.vault.delete_credential(
                credential_key=entry_vault_id(entry, tenant, principal, project),
                context=self._context(tenant, principal, project)))
            if not removed:
                raise LockboxError(f"The vault did not delete the {entry} entry")
            health.clear(tenant, entry, segment, principal, redis=self._redis)
            _publish("mcp.auth_revoked", entry, tenant, principal, project, status="revoked")
        elif KIND_SIGN_IN in kinds and await self._row(KIND_SIGN_IN, entry, tenant, principal, project):
            # The OAuth manager deletes the row, clears the mark and publishes mcp.auth_revoked.
            answer = await self.oauth.revoke_credentials(entry, principal, tenant, segment, revoke_at_provider=True)
            removed = bool(answer.get("success"))
            if not removed:
                raise LockboxError(f"The {entry} sign-in was not removed: {answer.get('message')}")
        if removed:
            await self._forget_uses_served(entry, tenant, principal, project)
            logger.info("lockbox_entry_removed", entry=entry, tenant_id=tenant, principal_id=principal,
                        project_id=segment)
        return removed

    async def drop_token_row(self, entry: str, tenant_id: Optional[str], principal_id: Optional[str],
                             project: Optional[str]) -> bool:
        """Delete the pasted token at one place, which a sign-in just replaced; True when there was one.

        Nothing else changes: the sign-in that replaces it cleared the
        reconnect mark and announced itself, and the use records stay.
        """
        entry = _entry_id(entry)
        tenant, principal = self._require_writer(tenant_id, principal_id)
        if not await self._row(KIND_TOKEN, entry, tenant, principal, project):
            return False
        deleted = await asyncio.to_thread(
            self.vault.delete_credential, credential_key=entry_vault_id(entry, tenant, principal, project),
            context=self._context(tenant, principal, project))
        if not deleted:
            raise LockboxError(f"The vault did not delete the {entry} token a sign-in replaced")
        logger.info("lockbox_token_replaced_by_sign_in", entry=entry, tenant_id=tenant, principal_id=principal,
                    project_id=project_segment(project))
        return True

    async def remove_in_use(self, entry: str, tenant_id: Optional[str], project_id: Optional[str],
                            principal_id: Optional[str]) -> Optional[str]:
        """Remove the entry ``project_id`` uses, as ``remove`` removes it; its scope, or None when there is none.

        The project's own entry when it has one (``project``), else the
        person's entry for every project (``organization``), which every
        project without its own then lacks. A worker seat asks the API,
        for the person whose command it runs
        (``HttpVaultClient.remove_entry``).
        """
        entry = _entry_id(entry)
        refusal = person_refusal(tenant_id, principal_id)
        if refusal:
            raise LockboxError(f"Only a person has lockbox entries ({refusal})")
        tenant, principal = _owner(tenant_id, principal_id)
        project = in_project(project_id)
        if self._on_seat():
            scope: Optional[str] = await asyncio.to_thread(self.vault.remove_entry, entry,
                                                           self._context(tenant, principal, project))
            return scope
        described = await self.describe(entry, tenant, project, principal)
        if not described.kind:
            return None
        removed = await self.remove(entry, tenant, principal,
                                    project=project if described.scope == SCOPE_PROJECT else None)
        return described.scope if removed else None

    async def _forget_uses_served(self, entry: str, tenant: str, principal: str, project: Optional[str]) -> None:
        """Forget the use records the removed entry served, so the person is asked again, and the person's views
        of the MCP servers that read it there (``tool_lists.clear_person_views_sync``)."""
        recorded = uses.uses_of(tenant, entry, principal, redis=self._redis)
        if project is not None:
            served: List[str] = [project]
        else:
            served = []
            for used_in in sorted({use["project_id"] for use in recorded}):
                own = None
                for kind in entry_kinds(entry, tenant):
                    own = own or await self._row(kind, entry, tenant, principal, used_in)
                if own is None:
                    served.append(used_in)
        if not served:
            return
        uses.forget(tenant, entry, principal, projects=served, redis=self._redis)
        wanted = {p or uses.DEFAULT_PROJECT for p in served}
        servers: Dict[str, List[str]] = {}
        for use in recorded:
            consumer = str(use.get("consumer") or "")
            if consumer.startswith(uses.MCP_CONSUMER_PREFIX) and use["project_id"] in wanted:
                servers.setdefault(consumer[len(uses.MCP_CONSUMER_PREFIX):], []).append(use["project_id"])
        await asyncio.to_thread(_drop_tool_views, tenant, principal, servers)

    def schedule_changed(self, entry: str, tenant_id: Optional[str], project_id: Optional[str],
                         principal_id: Optional[str], consumer: str, target: str) -> bool:
        """Whether the person's approval of the schedule ``consumer`` names was given for something else than
        ``target``, the digest of what the schedule runs now. False with no approval."""
        tenant, principal = _owner(tenant_id, principal_id)
        project = in_project(project_id)
        return uses.approval_changed(
            uses.record(tenant, _entry_id(entry), project, principal, consumer, redis=self._redis), target)

    def set_use(self, entry: str, tenant_id: Optional[str], project_id: Optional[str],
                principal_id: Optional[str], consumer: str, *, on: bool = True,
                access: Optional[str] = None, target: Optional[str] = None,
                approve_changed: bool = False) -> Dict[str, Any]:
        """The person allows ``consumer`` to use ``entry`` in one project, or switches that use on or off.

        ``access`` sets the access level (``read`` or ``write``) of a use
        by the agent's own code; left out, the use keeps its level, and a
        new one starts at ``read``.

        A skills bundle's use has a level too. Its installed version
        declares one for the entry; ``access`` is at or below it, and a
        level above it is refused. With ``access`` the person answers for
        the level the version declares now (the record's ``asked``), so
        the bundle is not asked for again until a version declares more.
        Left out, a new use starts at the declared level and one that
        exists keeps its levels: a switch is not an answer. Switching on
        under a version that declares less than ``asked`` lowers ``asked``
        to that level, and nothing else.

        A schedule's use (``schedule:{id}``) is the person's approval of
        that schedule: it has a level, which starts at ``read``, and
        ``target``, the digest of what the schedule runs, which the caller
        reads from the schedule and never from a request. Allowing one
        without a target is refused. An approval given for something else
        than ``target`` holds for nothing the schedule runs now
        (``lockbox_uses.approval_changed``): switching it on or changing
        its level raises ``ScheduleChanged`` unless ``approve_changed``
        says the person approves what it runs now, and that new approval
        is read only unless ``access`` names a level. Switching a
        schedule's use off keeps the target it was approved for.

        A use of an organization's own service keeps the definition it was
        allowed at. Switching a use on, or changing its level, after the
        organization changed where the service sends the credential raises
        ``ServiceChanged`` unless ``approve_changed`` says the person allows
        it again, for the definition it has now; switching it off never
        reads the definition.

        ``access`` is refused for any other consumer.

        Publishes ``mcp.auth_updated`` when the use is on and
        ``mcp.auth_revoked`` when it is off, for a consumer that is an MCP
        server. A use by a bundle or the agent's own code publishes
        nothing: its next read asks again, and nothing holds a value on
        its behalf. Returns the stored record.
        """
        entry = _entry_id(entry)
        refusal = person_refusal(tenant_id, principal_id)
        if refusal:
            raise LockboxError(f"Only a person allows a use of their entry ({refusal})")
        tenant, principal = _owner(tenant_id, principal_id)
        project = in_project(project_id)
        # Switching a use off is the person's to do whatever became of the bundle: nothing is read for it, and
        # the record keeps the levels it has.
        skills = self._skills_bundle(tenant, consumer, entry) if on or access is not None else None
        asked: Optional[str] = None
        if skills is not None and skills.ok:
            declared = skills.access
            if uses.above(access, declared):
                raise LockboxError(f"{skills.bundle_id} declares {uses.level_words(declared)} access to {entry}; "
                                   "its use is allowed at that level or below")
            stored = uses.record(tenant, entry, project, principal, consumer, redis=self._redis) or {}
            if access is not None or stored.get("access") not in uses.ACCESS_LEVELS:
                # The person answers now, for the level the installed version declares.
                access, asked = access or declared, declared
            elif uses.asks_less(stored, declared):
                # Not an answer: the record follows a version that asks for less, so a later version that asks
                # for more again asks the person. It never raises a level.
                asked = declared
        elif uses.consumer_schedule(consumer):
            if not on:
                target = None  # a switch off approves nothing: the record keeps what it was approved for
            elif not (target or "").strip():
                raise LockboxError("A schedule is approved for what it runs; its target is required")
            elif self.schedule_changed(entry, tenant, project, principal, consumer, target or ""):
                if not approve_changed:
                    logger.info("lockbox_schedule_changed_not_approved", entry=entry, tenant_id=tenant,
                                principal_id=principal, project_id=project, consumer=consumer)
                    raise ScheduleChanged(SCHEDULE_CHANGED_WORDS.format(entry=entry))
                # A new approval, for what the schedule runs now: the level given for what it ran is not kept.
                access = access or uses.ACCESS_READ
        elif access is not None and not uses.is_workspace_code(consumer):
            raise LockboxError("Only a use by the agent's own code, by a schedule or by a skills bundle has an "
                               "access level")
        if (on or access is not None) and not approve_changed:
            self._refuse_service_changed(entry, tenant, project, principal, consumer)
        try:
            record = uses.set_use(tenant, entry, project, principal, consumer, on=on, access=access,
                                  redis=self._redis, answer=approve_changed and on,
                                  **({"asked": asked} if asked is not None else {}),
                                  **({"target": target} if target and uses.consumer_schedule(consumer) else {}))
        except ValueError as exc:
            raise LockboxError(str(exc)) from exc
        if consumer.startswith(uses.MCP_CONSUMER_PREFIX):
            _publish("mcp.auth_updated" if on else "mcp.auth_revoked", entry, tenant, principal, project,
                     status="authorized" if on else "revoked", consumer=consumer)
        return record

    def forget_use(self, entry: str, tenant_id: Optional[str], project_id: Optional[str],
                   principal_id: Optional[str], consumer: str) -> int:
        """Delete the person's use record of ``entry`` for ``consumer`` in one project, as if it was never given.

        For a use whose server or bundle is no longer installed: its switch
        serves nothing, and the person clears it from their lockbox. A
        consumer that still asks is asked again from the start. Publishes
        ``mcp.auth_revoked`` when an MCP server's record was deleted.
        Returns how many records were deleted (0 or 1).
        """
        entry = _entry_id(entry)
        refusal = person_refusal(tenant_id, principal_id)
        if refusal:
            raise LockboxError(f"Only a person forgets a use of their entry ({refusal})")
        tenant, principal = _owner(tenant_id, principal_id)
        project = in_project(project_id)
        count = uses.forget(tenant, entry, principal, projects=[project], consumer=consumer, redis=self._redis)
        logger.info("lockbox_use_forgotten", entry=entry, tenant_id=tenant, principal_id=principal,
                    project_id=project, consumer=consumer, count=count)
        if count and consumer.startswith(uses.MCP_CONSUMER_PREFIX):
            _publish("mcp.auth_revoked", entry, tenant, principal, project, status="revoked", consumer=consumer)
        return count

    def _refuse_service_changed(self, entry: str, tenant: str, project: str, principal: str, consumer: str) -> None:
        """Raise ``ServiceChanged`` when the use was allowed at another definition of the organization's own service
        than its definition now: a switch or a level is not the answer that allows it again."""
        if not is_organization_id(entry):
            return
        stored = uses.record(tenant, entry, project, principal, consumer, redis=self._redis)
        if not stored:
            return  # a first allowance is the person's answer
        current = current_stamp(entry, tenant, redis=self._redis)
        if current is None:
            raise LockboxError(f"{entry} is not one of the organization's services")
        if changed_since(stored, current):
            logger.info("lockbox_use_service_changed_not_approved", entry=entry, tenant_id=tenant,
                        principal_id=principal, project_id=project, consumer=consumer)
            raise ServiceChanged(SERVICE_CHANGED_USE_WORDS.format(changed=service_changed_words(_title(entry, tenant))))

    # ------------------------------------------------------------------ check

    def _check_due(self, tenant: str, entry: str, segment: str, principal: str, seconds: float) -> bool:
        """Take the one check of this entry allowed in ``seconds``: True for the caller that may run it."""
        from motet.core.distributed.tenant_keys import tenant_key

        client = self._redis
        if client is None:
            from motet.core.distributed.redis_manager import get_portal_redis_client

            client = get_portal_redis_client("lockbox")
        key = tenant_key(tenant, f"{_CHECKED_KEY}:{entry}:{segment}:{principal}")
        return bool(client.set(key, utc_now_iso(), nx=True, ex=max(1, int(seconds))))

    async def check(self, entry: str, tenant_id: Optional[str], project_id: Optional[str],
                    principal_id: Optional[str], *, min_interval_seconds: float = 0) -> CheckResult:
        """Check the token entry ``project_id`` uses with its template's request.

        200 records the account, the expiry and when it was checked; 401
        marks the entry as needing reconnect (``check_failed``); anything
        else changes nothing and is logged. ``not_checked`` when there is
        no token entry, its template has no check, or one ran within
        ``min_interval_seconds``. A seat asks the API.
        """
        entry = _entry_id(entry)
        if person_refusal(tenant_id, principal_id):
            return CheckResult(outcome=CHECK_NONE, detail="not a person")
        tenant, principal = _owner(tenant_id, principal_id)
        project = in_project(project_id)
        if self._on_seat():
            answer = await asyncio.to_thread(self.vault.check_entry, entry, self._context(tenant, principal, project))
            return CheckResult(outcome=str(answer.get("outcome") or CHECK_INCONCLUSIVE),
                               expires_at=answer.get("expires_at"), checked_at=answer.get("checked_at"),
                               detail=str(answer.get("error_message") or ""))
        template = _template(entry, tenant)
        found = await self._find(entry, tenant, principal, project)
        if template is None or template.check is None or found is None:
            return CheckResult(outcome=CHECK_NONE)
        if min_interval_seconds > 0 and not self._check_due(tenant, entry, found.segment, principal,
                                                            min_interval_seconds):
            logger.info("lockbox_check_too_soon", entry=entry, tenant_id=tenant, principal_id=principal,
                        project_id=found.segment, min_interval_seconds=min_interval_seconds)
            return CheckResult(outcome=CHECK_NONE, checked_at=found.row.get("checked_at"),
                               expires_at=found.row.get("expires_at"), detail="checked a moment ago")
        if found.kind == KIND_SIGN_IN:
            if is_organization_id(entry):
                why = await asyncio.to_thread(self._reconnect_reason, found, entry, tenant, principal)
                if why:
                    # A sign-in the organization's service no longer stands for (moved, remade, or dead): its access
                    # token is never sent to the check address the organization names now.
                    logger.info("lockbox_check_sign_in_not_sent", entry=entry, tenant_id=tenant,
                                principal_id=principal, project_id=found.segment, reason=why)
                    return CheckResult(outcome=CHECK_NONE, checked_at=found.row.get("checked_at"),
                                       expires_at=found.row.get("expires_at"), detail=SIGN_IN_NOT_CHECKED_WORDS)
            return await self._check_sign_in(template, found, entry, tenant, principal)
        if is_organization_id(entry):
            current = await asyncio.to_thread(current_stamp, entry, tenant, redis=self._redis)
            if changed_since(found.row, current):
                # The organization changed where its service's token is checked since this one was saved: the
                # token is not sent to the new check address until its person saves it again.
                logger.info("lockbox_check_service_changed", entry=entry, tenant_id=tenant, principal_id=principal,
                            project_id=found.segment)
                return CheckResult(outcome=CHECK_NONE, checked_at=found.row.get("checked_at"),
                                   expires_at=found.row.get("expires_at"), detail=SERVICE_CHANGED_CHECK_WORDS)
        result = await run_check(template, str(found.row["value"]), transport=self._transport)
        if result.outcome == CHECK_OK:
            row = {**found.row, "account": result.account, "expires_at": result.expires_at,
                   "checked_at": result.checked_at, "last4": _last4(str(found.row["value"]))}
            self._store_token_row(entry, tenant, principal, found.project, row)
        elif result.outcome == CHECK_REFUSED:
            row = {**found.row, "checked_at": result.checked_at, "needs_reconnect": health.REASON_CHECK_FAILED}
            self._store_token_row(entry, tenant, principal, found.project, row)
            health.mark_needs_reconnect(tenant, entry, found.segment, principal, reason=health.REASON_CHECK_FAILED,
                                        redis=self._redis)
        logger.info("lockbox_entry_checked", entry=entry, tenant_id=tenant, principal_id=principal,
                    project_id=found.segment, outcome=result.outcome, status=result.status)
        return result


    async def _check_sign_in(self, template: LockboxTemplate, found: _Found, entry: str, tenant: str,
                             principal: str) -> CheckResult:
        """The template's check on a sign-in's access token, refreshed first when it is due.

        200 changes nothing (the account was recorded at sign-in); 401 marks
        the sign-in as needing reconnect (``check_failed``); a refresh the
        provider refuses is ``refused`` and was marked by the OAuth manager.
        """
        fresh = await self._refreshed(found, entry, tenant, principal)
        if fresh is None:
            return CheckResult(outcome=CHECK_REFUSED, detail="the sign-in could not be refreshed")
        result = await run_check(template, str(fresh.row.get("access_token") or ""), transport=self._transport)
        if result.outcome == CHECK_REFUSED:
            await self.oauth.store_tokens(server_id=entry, tokens=fresh.row, principal_id=principal,
                                          tenant_id=tenant, project_id=found.segment, needs_reconnect=True,
                                          reconnect_reason=health.REASON_CHECK_FAILED)
        logger.info("lockbox_entry_checked", entry=entry, tenant_id=tenant, principal_id=principal,
                    project_id=found.segment, outcome=result.outcome, status=result.status, kind=KIND_SIGN_IN)
        return CheckResult(outcome=result.outcome, status=result.status, account=result.account,
                           expires_at=fresh.row.get("expires_at"), checked_at=result.checked_at, detail=result.detail)

    # ---------------------------------------------------------- installations

    async def installations(self, entry: str, tenant_id: Optional[str], project_id: Optional[str],
                            principal_id: Optional[str]) -> Optional[List[Installation]]:
        """Where the sign-in ``project_id`` uses reaches, for a service whose sign-in is an app's: each account
        the app is installed on that the sign-in can use. None when it cannot be said (no sign-in, no app, the
        provider gave no answer); ``[]`` when it reaches none.

        Asked with the sign-in's own access token (refreshed first when it
        is due), as the template's check sends it. The answer names
        accounts only; the token and the provider's body are never logged.
        No audit row: nothing is handed over.
        """
        entry = _entry_id(entry)
        if person_refusal(tenant_id, principal_id) or self._on_seat():
            return None
        template = _template(entry, tenant_id)
        app = template.sign_in.app if template is not None and template.sign_in is not None else None
        if app is None or template is None or template.check is None:
            return None
        tenant, principal = _owner(tenant_id, principal_id)
        found = await self._find(entry, tenant, principal, project_segment((project_id or "").strip()
                                                                           or SYSTEM_PROJECT_ID))
        if found is None or found.kind != KIND_SIGN_IN or self._reconnect_reason(found, entry, tenant, principal):
            return None
        fresh = await self._refreshed(found, entry, tenant, principal)
        if fresh is None:
            return None
        return await list_installations(template, str(fresh.row.get("access_token") or ""),
                                        transport=self._transport)

    async def reach(self, entry: str, tenant_id: Optional[str], project_id: Optional[str],
                    principal_id: Optional[str]) -> Optional[SignInReach]:
        """Where the person's app sign-in reaches and where to install the app, for an agent that acts with it.

        None when there is nothing to say: a service whose sign-in is not an
        app's (decided here, with nothing asked), a token entry, no usable
        sign-in, or a provider that gave no answer. A worker seat asks the
        API, which holds the sign-in (``HttpVaultClient.entry_reach``); what
        the API cannot answer raises ``VaultUnavailable``.
        """
        entry = _entry_id(entry)
        if person_refusal(tenant_id, principal_id):
            return None
        template = _template(entry, tenant_id)
        app = template.sign_in.app if template is not None and template.sign_in is not None else None
        if app is None or template is None:
            return None
        if self._on_seat():
            tenant, principal = _owner(tenant_id, principal_id)
            answer = await asyncio.to_thread(self.vault.entry_reach, entry,
                                             self._context(tenant, principal, in_project(project_id)))
            if not answer.get("known"):
                return None
            return SignInReach(
                title=str(answer.get("title") or template.title), install_url=str(answer.get("install_url") or ""),
                installations=tuple(Installation(account=str(item.get("account") or ""),
                                                 repositories=str(item.get("repositories") or ""))
                                    for item in answer.get("installations") or [] if isinstance(item, dict)))
        found = await self.installations(entry, tenant_id, project_id, principal_id)
        if found is None:
            return None
        client = await asyncio.to_thread(self.oauth.platform_client, entry) or {}
        return SignInReach(title=template.title, installations=tuple(found),
                           install_url=app.install_link(str(client.get("slug") or "")))


#: The most installations one answer is read for.
MAX_INSTALLATIONS = 100


@dataclass(frozen=True)
class Installation:
    """One account or organization an app's sign-in reaches: its name, and whether every repository there or a
    selection (``all``, ``selected``, or "" when the provider does not say)."""

    account: str
    repositories: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SignInReach:
    """Where an app's sign-in reaches (``installations``, empty when nowhere) and where a person installs the app
    (``install_url``, "" when the platform's client names no app)."""

    title: str
    installations: Tuple[Installation, ...] = ()
    install_url: str = ""


def _dotted(value: Any, path: str) -> Any:
    for part in (path or "").split("."):
        if not part:
            continue
        value = value.get(part) if isinstance(value, dict) else None
    return value


async def list_installations(template: LockboxTemplate, value: str, *,
                             transport: Optional[httpx.AsyncBaseTransport] = None) -> Optional[List[Installation]]:
    """Ask the provider where an app's sign-in reaches (the template's ``sign_in.app.installations_url``), sending
    ``value`` as the template's check sends a token. None for no verdict (unreachable, not 200, no list); never
    raises, never follows a redirect, never logs the token or the body."""
    check = template.check
    app = template.sign_in.app if template.sign_in is not None else None
    if check is None or app is None or not value:
        return None
    headers = dict(check.headers)
    headers[check.auth_header] = f"{check.auth_scheme} {value}".strip() if check.auth_scheme else value
    try:
        async with httpx.AsyncClient(timeout=check.timeout, follow_redirects=False, transport=transport) as client:
            response = await client.get(app.installations_url, headers=headers,
                                        params={"per_page": str(MAX_INSTALLATIONS)})
    except Exception as exc:
        logger.warning("lockbox_installations_unreachable", entry=template.id, error_type=type(exc).__name__)
        return None
    if response.status_code != 200:
        logger.warning("lockbox_installations_not_listed", entry=template.id, status=response.status_code)
        return None
    try:
        body = response.json()
    except ValueError:
        body = None
    listed = _dotted(body, app.list_field) if isinstance(body, dict) else None
    if not isinstance(listed, list):
        logger.warning("lockbox_installations_answer_unreadable", entry=template.id, field=app.list_field)
        return None
    found: List[Installation] = []
    for item in listed[:MAX_INSTALLATIONS]:
        account = str(_dotted(item, app.account_field) or "").strip()
        if account:
            selection = str(_dotted(item, app.selection_field) or "") if app.selection_field else ""
            found.append(Installation(account=account, repositories=selection))
    return found


def _drop_tool_views(tenant: str, principal: str, servers: Dict[str, List[str]]) -> None:
    """Drop the person's views of ``servers`` (``{server_id: projects}``): their entry for them is gone.

    A failure is logged and leaves the views: they only hide tools, and the next listing rewrites them.
    """
    from motet.core.mcp.tool_lists import clear_person_views_sync

    for server_id, projects in servers.items():
        try:
            clear_person_views_sync(server_id, tenant_id=tenant, principal_id=principal, project_ids=projects)
        except Exception as exc:
            logger.warning("lockbox_tool_views_not_dropped", server_id=server_id, tenant_id=tenant,
                           principal_id=principal, error=str(exc), error_type=type(exc).__name__, exc_info=True)


def _implied_use(found: _Found, server: str, consumer: str) -> bool:
    """A sign-in that is a project's own entry is consent for its own server (``lockbox_services.own_server``:
    the server of the same id, or the remote server whose sign-in it is) in that project."""
    return (bool(server) and found.kind == KIND_SIGN_IN and found.project is not None
            and consumer == uses.mcp_consumer(server))


def _publish(kind: str, entry: str, tenant: str, principal: str, project: Optional[str], *, status: str,
             consumer: str = "", expires_at: Optional[str] = None) -> None:
    """Announce that an entry or a use of it changed, as an OAuth change does. A failure is logged."""
    try:
        from motet.core.workers.events import global_bus
        from motet.core.workers.observers import EventPriority

        server_id = consumer[len(uses.MCP_CONSUMER_PREFIX):] if consumer.startswith(uses.MCP_CONSUMER_PREFIX) else entry
        global_bus.publish({
            "kind": kind, "source": "lockbox", "priority": EventPriority.HIGH.value,
            "data": {"service_id": server_id, "entry": entry, "consumer": consumer, "principal_id": principal,
                     "tenant_id": tenant, "project_id": project, "status": status, "scopes": [],
                     "expires_at": expires_at},
        })
    except Exception as exc:
        logger.error("lockbox_event_publish_failed", kind=kind, entry=entry, tenant_id=tenant, principal_id=principal,
                     error=str(exc), error_type=type(exc).__name__, exc_info=True)


#: What ``held_services`` answers for a service when the reconnect index could not be read.
STATE_UNKNOWN = "unknown"


@dataclass(frozen=True)
class HeldService:
    """A service a person has an entry for, as the organization's admin sees it: its id and its state only.

    ``state`` is ``connected``, ``needs_reconnect`` (the reconnect index
    marks one of the person's entries for it) or ``unknown`` (the index
    could not be read). It has no field for a value, a last four, an
    account or an expiry, and nothing here reads a row that holds one.
    """

    entry: str
    state: str


def _held_entry(credential_id: str, tenant: str) -> Optional[Tuple[str, str, str]]:
    """``(entry, project segment, principal)`` of a person's entry row id in ``tenant``, or None for any other id."""
    for prefix in (TOKEN_ENTRY_PREFIX, SIGN_IN_PREFIX):
        if not credential_id.startswith(prefix):
            continue
        parts = credential_id[len(prefix):].split(":", 3)
        if len(parts) != 4 or not all(parts) or parts[1] != tenant:
            return None
        entry, _tenant, segment, principal = parts
        if person_refusal(tenant, principal) is not None:
            return None
        return entry, segment, principal
    return None


def held_services(tenant_id: str, *, vault_service: Any,
                  redis: Optional[Any] = None) -> Dict[str, List[HeldService]]:
    """Every person of ``tenant_id`` who has an entry, with each service they have one for: ``{principal: [...]}``.

    For the organization's admin (Manage's People). It reads two lists the
    Lockbox already keeps and no entry row: the ids of the organization's
    vault rows (``tenant_credential_ids``, metadata only, nothing
    decrypted) and the reconnect index (``connection_health``). A person
    with an entry for every project and a project's own for the same
    service has one line for it, ``needs_reconnect`` when any of those
    entries is marked. An entry is marked when a use, a check or a refresh
    finds it dead, so one whose expiry passed unused reads ``connected``
    until then. A reconnect index that cannot be read answers ``unknown``
    for every service; a vault that cannot be read raises.
    """
    tenant = normalize_tenant_id(tenant_id)
    if not tenant or is_platform_tenant_id(tenant):
        return {}
    places: Dict[Tuple[str, str], set] = {}
    for credential_id in vault_service.tenant_credential_ids(tenant, ""):
        found = _held_entry(credential_id, tenant)
        if found is not None:
            entry, segment, principal = found
            places.setdefault((principal, entry), set()).add(segment)
    if not places:
        return {}
    marked: Optional[set] = None
    try:
        marked = {(m["server_id"], m["project_id"], m["principal_id"])
                  for m in health.needs_reconnect(tenant, redis=redis)}
    except Exception as exc:
        logger.warning("lockbox_held_services_marks_unreadable", tenant_id=tenant, error=str(exc),
                       error_type=type(exc).__name__)
    held: Dict[str, List[HeldService]] = {}
    for (principal, entry), segments in sorted(places.items()):
        if marked is None:
            state = STATE_UNKNOWN
        elif any((entry, segment, principal) in marked for segment in segments):
            state = STATE_NEEDS_RECONNECT
        else:
            state = STATE_CONNECTED
        held.setdefault(principal, []).append(HeldService(entry=entry, state=state))
    return held


def entry_places(tenant_id: str, entry: str, *, vault_service: Any) -> List[Tuple[str, Optional[str]]]:
    """Every place a person of ``tenant_id`` keeps an entry for the service ``entry`` names: ``(principal,
    project)``, project None for one that serves every project. From the vault's row ids alone, as
    ``held_services``; a vault that cannot be read raises."""
    tenant = normalize_tenant_id(tenant_id)
    if not tenant or is_platform_tenant_id(tenant):
        return []
    found = set()
    for credential_id in vault_service.tenant_credential_ids(tenant, ""):
        held = _held_entry(credential_id, tenant)
        if held is not None and held[0] == entry:
            _entry, segment, principal = held
            found.add((principal, None if segment == ALL_PROJECTS else segment))
    return sorted(found, key=lambda place: (place[0], place[1] or ""))


async def remove_service(tenant_id: str, entry: str, *, remove_definition: Callable[[], Any], vault_service: Any,
                         kinds: Sequence[str], places: Optional[Sequence[Tuple[str, Optional[str]]]] = None,
                         revoke: Optional[Callable[[Dict[str, Any]], Awaitable[bool]]] = None,
                         lockbox: Optional["Lockbox"] = None, organization: Optional[Any] = None) -> Dict[str, int]:
    """Remove a service the organization defined and everything kept for it, in one order.

    1. The definition (``remove_definition``, run on a worker thread): with
       it gone no token can be saved, no sign-in completed and no use
       allowed for the service, so nothing is added while the rest goes.
    2. People's entries, as each person's own removal does (the row, its
       reconnect mark and the uses it served): the places counted
       (``places``, the ones the admin was told of; left out, every place
       the vault lists now), then any saved since the count
       (``late_entries``). ``revoke`` is the provider revocation taken while
       the definition was there (``OAuthManager.removal_revoker``): each
       sign-in is revoked with it before its row goes, and a refused or
       failed revocation still removes the row.
    3. The organization's own entries (``OrganizationLockbox.remove`` per
       place, which forgets their uses and shares and ends the seats that
       hold them), then every share of the entry left.
    4. Every use record of the entry left, whoever gave it.

    ``kinds`` are the service's kinds: the definition is gone before its
    entries are. Answers ``{"people", "entries", "late_entries",
    "revoked", "organization_entries"}``. Every step after the definition
    runs even when one before it failed, so nothing it kept is left for a
    service made again under the id; then ``LockboxError`` names each that
    failed. What is gone stays gone.
    """
    box = lockbox or get_lockbox()
    if places is None:
        places = await asyncio.to_thread(entry_places, tenant_id, entry, vault_service=vault_service)
    counted = list(places)
    await asyncio.to_thread(remove_definition)
    late = [place for place in await asyncio.to_thread(entry_places, tenant_id, entry, vault_service=vault_service)
            if place not in counted]
    if late:
        # Saved between the count and the definition's removal: it names no definition there is, so it goes too.
        logger.warning("lockbox_service_late_entries", tenant_id=tenant_id, entry=entry, entries=len(late))
    people, removed, revoked = set(), 0, 0
    failed: List[str] = []

    async def step(what: str, run: Callable[[], Awaitable[Any]]) -> Any:
        # Every step runs even when an earlier one failed: what one leaves is never left for a service made
        # again under the id. The failures are raised together at the end.
        try:
            return await run()
        except Exception as exc:
            logger.error("lockbox_service_removal_step_failed", tenant_id=tenant_id, entry=entry, step=what,
                         error=str(exc), error_type=type(exc).__name__, exc_info=True)
            failed.append(f"{what}: {exc}")
            return None

    for principal, project in [*counted, *late]:
        if revoke is not None and KIND_SIGN_IN in kinds:
            revoked += int(await _revoke_before_removal(box, revoke, entry, tenant_id, principal, project))
        gone = await step(f"{principal}'s entry", lambda p=principal, at=project: box.remove(
            entry, tenant_id, p, project=at, kinds=kinds))
        # ``people`` and ``entries`` are what the admin was told of; a late entry is counted on its own.
        if gone and (principal, project) in counted:
            removed += 1
            people.add(principal)
    from .lockbox_org import get_organization_lockbox
    from . import lockbox_shares as shares

    org = organization or get_organization_lockbox()
    own = (await step("the organization's entries", lambda: asyncio.to_thread(org.places, tenant_id, entry))
           if KIND_TOKEN in kinds else []) or []
    organization_entries = 0
    for _entry, project in own:
        organization_entries += int(bool(await step(
            "an organization entry", lambda at=project: org.remove(entry, tenant_id, project=at))))
    await step("its shares", lambda: asyncio.to_thread(shares.forget, tenant_id, entry, redis=box._redis))
    # A use record whose entry was already gone (a person with no entry) serves nothing for a removed service.
    await step("its use records", lambda: asyncio.to_thread(uses.forget_entry, tenant_id, entry, redis=box._redis))
    logger.info("lockbox_service_removed", tenant_id=tenant_id, entry=entry, people=len(people), entries=removed,
                late_entries=len(late), revoked=revoked, organization_entries=organization_entries,
                failed=len(failed))
    if failed:
        raise LockboxError(f"{entry} was removed, but not all it kept: {'; '.join(failed)}")
    return {"people": len(people), "entries": removed, "late_entries": len(late), "revoked": revoked,
            "organization_entries": organization_entries}


async def _revoke_before_removal(box: "Lockbox", revoke: Callable[[Dict[str, Any]], Awaitable[bool]], entry: str,
                                 tenant_id: str, principal: str, project: Optional[str]) -> bool:
    """Revoke one person's sign-in with ``revoke`` before its row is removed; whether the provider accepted. A
    sign-in that cannot be read or revoked is still removed."""
    try:
        tokens = await asyncio.to_thread(box.oauth.read_tokens, entry, principal, tenant_id, project_segment(project))
        return bool(tokens) and bool(await revoke(dict(tokens)))
    except Exception as exc:
        logger.warning("lockbox_service_revoke_failed", tenant_id=tenant_id, entry=entry, principal_id=principal,
                       error=str(exc), error_type=type(exc).__name__)
        return False


def get_lockbox() -> Lockbox:
    """A lockbox over this process's vault client and OAuth manager.

    It keeps nothing of its own (each call asks for the process's vault
    client and OAuth manager), so there is no instance to hold or to drop
    before a seat's snapshot.
    """
    return Lockbox()


__all__ = [
    "ALL_PROJECTS", "CHECK_AFTER_SECONDS", "CHECK_FLOOR_SECONDS", "CHECK_INCONCLUSIVE", "CHECK_NONE", "CHECK_OK",
    "CHECK_REFUSED", "CheckResult",
    "CheckUnavailable", "EntryDescription", "EntryState", "EntryUse", "HeldService", "Installation", "KIND_SIGN_IN",
    "KIND_TOKEN", "Lockbox", "LockboxError", "list_installations",
    "SCHEDULE_CHANGED_WORDS", "SERVICE_CHANGED_USE_WORDS", "ServiceChanged", "SCOPE_ORGANIZATION", "SCOPE_PROJECT", "ScheduleChanged", "STATE_CONNECTED", "STATE_NEEDS_CONNECTION", "STATE_NEEDS_CONSENT",
    "REASON_MADE_BY_ANOTHER", "STATE_NEEDS_RECONNECT", "STATE_NEEDS_SCOPES", "STATE_NOT_A_PERSON", "STATE_UNKNOWN", "TOKEN_ENTRY_PREFIX", "TokenRefused", "entry_kinds",
    "entry_askers", "entry_services", "entry_vault_id", "get_lockbox", "entry_places", "held_services", "remove_service", "is_lockbox_entry_credential", "is_sign_in_credential", "listed", "person_refusal",
    "in_project", "project_segment",
    "run_check", "sign_in_provider", "sign_in_vault_id",
]
