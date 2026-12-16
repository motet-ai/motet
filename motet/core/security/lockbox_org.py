"""
Motet - The organization's lockbox: entries an admin makes, used as the organization or as a service principal

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    An organization entry is a person's entry with a different owner. The
    organization owns it; a tenant admin makes it from a service's
    definition (``lockbox_services.service_definition``: a platform
    template or a token service of the organization's own), for every
    project or for one. It is a token in this release, one per service and
    one more per project, and it acts as the account the definition's
    check names (a bot or team account, "acme-bot"). Its value is returned
    to no one, the admin included. The three rules of every entry hold:
    it is used only where it says, only by the principals an admin shared
    it with through the consumers an admin allowed, and nobody gets its
    value back.

    Two records decide a use, and they are kept apart. A **use** says a
    consumer (an MCP server, ``mcp:{server}``) may use the entry in one
    project; it is a use record (``lockbox_uses``) whose principal is the
    organization (``ORGANIZATION_PRINCIPAL``). A **share** says a service
    principal may have the entry used as them in one project
    (``lockbox_shares``); only a name an installed bundle declares under
    ``run_as`` can be given one. ``use`` hands the value over as the
    organization (a server installed to act as the organization) or as a
    service principal the entry is shared with, never as a person: a
    person's own call uses their own entry or asks them, and never falls
    back to this one.

    Every value handed over is an audit row first (``record_entry_use``
    with ``owner`` ``organization``: the entry, the principal it was used
    as and the consumer). Replacing or removing an entry records the
    seats-end moment for every server installed to act as the organization
    with it, so the platform's idle pass discards the seats started with
    the old value.

    A server whose key is its own vault row (``mcp_server:{id}:key``, no
    ``auth.entry``) reads that row. ``server_keys`` describes each
    such row as an organization entry used by that one server, from the
    vault's row ids alone: no value is read to list it.

Dependencies:
    - motet.core.security.lockbox: the person's lockbox's parts this one shares (the check request, ids, states)
    - motet.core.security.lockbox_services: each service's definition, its stamp, and the organization's own ids
    - motet.core.security.lockbox_uses / lockbox_shares: the use and share records
    - motet.core.security.lockbox_revisions: an entry's revision, minted with each saved token
    - motet.core.security.vault_mcp_integration: the installed servers that ask for an entry, and how
    - motet.core.mcp.server_control: the seats-end moment of a server
    - motet.core.audit.events: the audit row of a use

Usage:
    from motet.core.security.lockbox_org import ORGANIZATION_PRINCIPAL, get_organization_lockbox

    box = get_organization_lockbox()
    await box.save_token("github", "acme", "ada", pasted)                 # for every project, checked first
    box.set_use("github", "acme", "default", "mcp:github", on=True)       # a server may use it in default
    box.set_share("github", "acme", "default", "triage/bot", by="ada")    # runs as triage/bot use it
    used = await box.use("github", "acme", "default", "mcp:github", principal="triage/bot")
    (await box.describe("github", "acme", "default")).to_dict()          # never the value
    await box.remove("github", "acme", "ada")

Notes:
    - Ids. ``lockbox:org:{entry}:{tenant}:{project|_all}``, a tenant-scoped
      vault row (``CredentialScope.TENANT``) owned by
      ``ORGANIZATION_PRINCIPAL``. The raw vault routes refuse the prefix on
      every JWT route and to every seat, so this module is the only way to
      make, describe, replace or remove one. A row holds ``value``,
      ``account``, ``last4``, ``expires_at``, ``checked_at``, ``revision``,
      ``made_by``, ``made_at`` and, after a check the provider refused,
      ``needs_reconnect``; an organization's own service's row also keeps
      the definition it was saved for. An organization's own sign-in keeps
      its OAuth client's secret at ``lockbox:org:{entry}:{tenant}:_client``
      (``sign_in_client_vault_id``): no project is named ``_client``, so no
      listing, use or seat read of an entry reaches it, and only the API's
      OAuth manager reads it (``sign_in_client_secret``), to send it to the
      sign-in's token address. Nobody gets it back, the admin included. It
      is kept for one client at one token address and read only for that
      pair (``rebind_sign_in_client`` keeps it for a changed one).
    - A dead entry (refused by its check, past its expiry, or saved for a
      service since removed and made again) answers ``needs_reconnect``;
      a new token clears it. The mark is on the row, not in the people's
      reconnect index.
    - The use record and the share are both needed for a service
      principal: the share names who, the use names through what, and each
      is the admin's own answer. Sharing allows no server. A share holds
      only for the bundle that declared the principal when it was made
      (``bundle`` on the share); uninstalling that bundle forgets its shares
      (``lockbox_shares.forget_bundle``).
    - Removing the entry for every project forgets the uses and shares of
      every project with no entry of its own; removing a project's own
      forgets that project's. The admin is asked again before anything uses
      a new entry.
    - A use whose record was given at another definition of an
      organization's own service answers ``needs_consent`` with
      ``organization_changed_service``, as a person's does; the vault's
      resolve and the idle pass (``shared_use_allowed``) judge it by the
      same ``_use_on``. A switch keeps the definition the use was allowed
      at: only ``approve_changed`` allows it again (``use_changed``,
      ``service_changed`` on each described use).
    - A service principal's call that no share allows is answered
      ``needs_consent`` with ``REASON_NOT_SHARED`` and, off a seat, kept for
      the admin's "Needs you" (``lockbox_shares.record_refusal``).
    - Every use needs the admin's use record for the server in the
      project: a person admin's install of a server that acts as the
      organization writes it in their name, in their project, and any other
      install writes none. A service principal's use also needs work marked
      as the bundle's in its grant (``run_as_bundle``, the grant's
      ``runas``), never its name alone; its read is made as that principal,
      so a seat's read carries its command's grant. ``consent_refusal`` is
      what the vault's resolve asks before it hands a seat the row, and
      ``shared_use_allowed`` what the idle pass asks of such a seat.
    - Writes are refused on a seat. ``use`` and ``state`` run anywhere; a
      seat reads the row through the API's resolve route.
    - Every vault, Valkey and audit call runs on a worker thread
      (``asyncio.to_thread``), never on the caller's event loop.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx
import structlog
from motet_sdk.vault_ids import ORGANIZATION_ENTRY_CREDENTIAL_PREFIX

from motet.core.distributed.tenant_keys import is_platform_tenant_id, normalize_tenant_id

from . import lockbox_revisions as revisions
from . import lockbox_shares as shares
from . import lockbox_uses as uses
from .lockbox import (
    ALL_PROJECTS,
    SERVICE_CHANGED_CHECK_WORDS,
    SERVICE_CHANGED_USE_WORDS,
    CHECK_INCONCLUSIVE,
    CHECK_NONE,
    CHECK_OK,
    CHECK_REFUSED,
    CHECK_AFTER_SECONDS,
    STATE_CONNECTED,
    STATE_NEEDS_CONNECTION,
    STATE_NEEDS_CONSENT,
    STATE_NEEDS_RECONNECT,
    STATE_NOT_A_PERSON,
    CheckResult,
    CheckUnavailable,
    EntryState,
    EntryUse,
    LockboxError,
    ORGANIZATION_PRINCIPAL as _ORGANIZATION_PRINCIPAL,
    ServiceChanged,
    TokenRefused,
    _entry_id,
    _expired,
    _last4,
    _publish,
    _template,
    _title,
    in_project,
    project_segment,
    run_check,
)
from .lockbox_services import (
    REASON_NOT_PROJECTED,
    REASON_SERVICE_CHANGED,
    PLATFORM_STAMP,
    changed_since,
    current_stamp,
    generation_changed,
    is_organization_id,
    service_changed_words,
)
from .lockbox_templates import KIND_TOKEN, check_is_due, utc_now_iso
from .record_errors import RecordUnreadable
from .seat_vault_client import LOCKBOX_CONSUMER as _LOCKBOX_CONSUMER
from .system_principals import SYSTEM_PROJECT_ID

logger = structlog.get_logger(__name__)

#: The principal part of the organization's own use records and rows (``lockbox.person_refusal`` names it).
ORGANIZATION_PRINCIPAL = _ORGANIZATION_PRINCIPAL
#: Whose an organization entry is, in its audit row.
OWNER_ORGANIZATION = "organization"
ORGANIZATION_ENTRY_PREFIX = ORGANIZATION_ENTRY_CREDENTIAL_PREFIX

SCOPE_ORGANIZATION = "organization"
SCOPE_PROJECT = "project"

#: A service principal's call for an entry no admin shared with it.
REASON_NOT_SHARED = "not_shared"
#: A service principal that no installed bundle declares any more, or another bundle than the share's does.
REASON_NOT_DECLARED = "not_declared"
#: Work whose grant does not mark it as the bundle's service-principal work.
REASON_NOT_SERVICE_WORK = "not_service_work"
#: A use asked for under no organization's tenant, or the platform's.
REASON_PLATFORM = "platform"
#: A principal that is neither the organization nor a service principal: a person, a seat, a service account.
REASON_NOT_A_SERVICE_PRINCIPAL = "not_a_service_principal"
#: No admin switched the server's use on in the project.
REASON_USE_OFF = "use_off"
#: A service principal's read that names no installed server acting as each caller with the entry.
REASON_NOT_A_CALLER_SERVER = "not_a_caller_server"
#: The key of a read's context metadata that names the server it is for (``mcp:{server}``); a seat sends it.
LOCKBOX_CONSUMER = _LOCKBOX_CONSUMER
#: A server's key row (``mcp_server:{id}:key``) described as an organization entry.
KIND_SERVER_KEY = "server_key"
#: Why an entry is dead: its check was refused, its expiry passed, its row does not open.
REASON_CHECK_FAILED = "check_failed"
REASON_EXPIRED = "expired"
REASON_UNREADABLE = "unreadable"


def is_organization_entry_credential(credential_id: Optional[str]) -> bool:
    """True for an organization's own entry's vault id (``lockbox:org:…``)."""
    return (credential_id or "").strip().startswith(ORGANIZATION_ENTRY_PREFIX)


def org_entry_vault_id(entry: str, tenant_id: Optional[str], project: Optional[str] = None) -> str:
    """The vault id of an organization's entry: the one for every project when ``project`` is None, else that
    project's own. Raises ``ValueError`` for no tenant or a platform tenant."""
    tenant = _organization(tenant_id)
    return f"{ORGANIZATION_ENTRY_PREFIX}{_entry_id(entry)}:{tenant}:{project_segment(project)}"


#: Where an organization's own sign-in keeps its OAuth client's secret, in place of a project: no project is named
#: so (a project id starts with a letter or a digit), so no project's read and no entry listing ever reaches it.
CLIENT_SEGMENT = "_client"


def sign_in_client_vault_id(entry: str, tenant_id: Optional[str]) -> str:
    """The vault id of the client secret of the organization's own sign-in ``entry``."""
    return f"{ORGANIZATION_ENTRY_PREFIX}{_entry_id(entry)}:{_organization(tenant_id)}:{CLIENT_SEGMENT}"


def is_sign_in_client_credential(credential_id: Optional[str]) -> bool:
    """True for the vault id of an organization's own sign-in's client secret."""
    text = (credential_id or "").strip()
    return is_organization_entry_credential(text) and text.endswith(f":{CLIENT_SEGMENT}")


def _organization(tenant_id: Optional[str]) -> str:
    tenant = normalize_tenant_id(tenant_id)
    if not tenant or is_platform_tenant_id(tenant):
        raise ValueError("an organization entry needs an organization's tenant")
    return tenant


@dataclass(frozen=True)
class OrgEntryDescription:
    """What the organization's lockbox shows for one entry in one project. It has no field for the value."""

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
    made_by: str = ""
    made_at: Optional[str] = None
    uses: List[Dict[str, Any]] = field(default_factory=list)
    shares: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class _Found:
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
        return str(self.row.get("revision") or "")


def organization_entry_servers(tenant_id: str) -> Dict[str, List[Dict[str, str]]]:
    """The installed servers that act as the organization, by the entry they read: ``{entry: [{server_id,
    title}]}``. A server installed so (``auth.from: organization``) uses the entry once its use is on."""
    from .vault_mcp_integration import organization_entry_servers as servers

    return servers(tenant_id)


def entry_users(tenant_id: str) -> Dict[str, List[Dict[str, str]]]:
    """Every installed server that can use an organization's entry, by entry: the ones that act as the
    organization (``as`` ``organization``) and the ones that act as each caller, which a service principal the
    entry is shared with calls (``as`` ``caller``)."""
    from .vault_mcp_integration import person_entry_servers

    found: Dict[str, List[Dict[str, str]]] = {}
    for entry, servers in organization_entry_servers(tenant_id).items():
        found.setdefault(entry, []).extend({**s, "as": "organization"} for s in servers)
    for entry, servers in person_entry_servers(tenant_id).items():
        found.setdefault(entry, []).extend({**s, "as": "caller"} for s in servers)
    return found


class OrganizationLockbox:
    """The organization's own entries: made by its admins, used as the organization or a shared service principal."""

    def __init__(self, *, vault: Optional[Any] = None, redis: Optional[Any] = None,
                 transport: Optional[httpx.AsyncBaseTransport] = None, vault_service: Optional[Any] = None,
                 registry: Optional[Any] = None) -> None:
        self._vault = vault
        self._redis = redis
        self._transport = transport
        self._vault_service = vault_service
        self._registry = registry

    # ------------------------------------------------------------------ parts

    @property
    def vault(self) -> Any:
        if self._vault is not None:
            return self._vault
        from .vault_client import get_vault_client

        return get_vault_client()

    def _on_seat(self) -> bool:
        from .seat_vault_client import HttpVaultClient

        return isinstance(self.vault, HttpVaultClient)

    @staticmethod
    def _context(tenant: str, project: Optional[str], reader: str = ORGANIZATION_PRINCIPAL,
                 consumer: str = "") -> Any:
        """The context a row is read as: the organization, or the service principal a use is for (a seat's read
        then carries that principal's command grant), naming the server it is read for (``LOCKBOX_CONSUMER``),
        which a seat's resolve sends so the vault judges that server's use."""
        from motet.core.commands.base import CommandContext

        return CommandContext(task_id="lockbox_org", principal_id=reader, tenant_id=tenant,
                              project_id=project or SYSTEM_PROJECT_ID,
                              metadata={LOCKBOX_CONSUMER: consumer} if consumer else {})

    def _row(self, entry: str, tenant: str, project: Optional[str], reader: str = ORGANIZATION_PRINCIPAL,
             asked_for: Optional[str] = None, consumer: str = "") -> Optional[Dict[str, Any]]:
        """One row at one place (``project``'s own, or every project's for None), read for the project
        ``asked_for`` and the server ``consumer``, which a seat's read names so the vault judges that use."""
        row = self.vault.get_credential(credential_key=org_entry_vault_id(entry, tenant, project),
                                        context=self._context(tenant, asked_for or project, reader, consumer))
        return dict(row) if isinstance(row, dict) and row.get("value") else None

    async def _find(self, entry: str, tenant: str, project: str,
                    reader: str = ORGANIZATION_PRINCIPAL, consumer: str = "") -> Optional[_Found]:
        """The organization's entry ``project`` uses: its own when there is one, else the one for every project."""
        for place in (project, None):
            row = await asyncio.to_thread(self._row, entry, tenant, place, reader, project, consumer)
            if row is not None:
                return _Found(project=place, row=row)
        return None

    def _reconnect_reason(self, found: _Found, entry: str, tenant: str) -> str:
        if is_organization_id(entry) and generation_changed(found.row, current_stamp(entry, tenant,
                                                                                      redis=self._redis)):
            return REASON_SERVICE_CHANGED
        if found.row.get("needs_reconnect"):
            return str(found.row["needs_reconnect"])
        if _expired(found.row.get("expires_at")):
            return REASON_EXPIRED
        return ""

    def _store(self, entry: str, tenant: str, project: Optional[str], row: Dict[str, Any]) -> None:
        from .vault_service import CredentialScope, CredentialType

        stored = self.vault.store_credential(
            credential_key=org_entry_vault_id(entry, tenant, project), credential_data=row,
            context=self._context(tenant, project), credential_type=CredentialType.BEARER_TOKEN,
            scope=CredentialScope.TENANT)
        if not stored:
            raise LockboxError(f"The vault did not store the organization's {entry} entry")

    def _require_writer(self, tenant_id: Optional[str]) -> str:
        if self._on_seat():
            raise LockboxError("An organization entry is saved and removed through the API, never from a seat")
        return _organization(tenant_id)

    def _listing(self) -> Any:
        if self._vault_service is not None:
            return self._vault_service
        service = getattr(self.vault, "vault_service", None)
        if service is None:
            raise LockboxError("The organization's entries are listed where the vault's rows can be read")
        return service

    def places(self, tenant_id: str, entry: Optional[str] = None) -> List[Tuple[str, Optional[str]]]:
        """Where the organization keeps entries: ``(entry, project)``, project None for one that serves every
        project. From the vault's row ids alone; no row is read."""
        tenant = _organization(tenant_id)
        found = []
        for credential_id in self._listing().tenant_credential_ids(tenant, ORGANIZATION_ENTRY_PREFIX):
            parts = credential_id[len(ORGANIZATION_ENTRY_PREFIX):].split(":")
            if len(parts) != 3 or parts[1] != tenant or not parts[0] or parts[2] == CLIENT_SEGMENT:
                # A sign-in's client secret is kept beside the entries and is none of them.
                continue
            if entry is not None and parts[0] != entry:
                continue
            found.append((parts[0], None if parts[2] == ALL_PROJECTS else parts[2]))
        return sorted(found, key=lambda p: (p[0], p[1] or ""))

    # ------------------------------------------------------------------ a sign-in's client secret

    def save_sign_in_client(self, entry: str, tenant_id: Optional[str], secret: str, *, by: str, client_id: str,
                            token_url: str) -> None:
        """Keep the client secret of the organization's own sign-in ``entry`` (an ``org_`` id), for the client
        ``client_id`` at ``token_url``, replacing any kept before. Only the API writes it; nothing returns it but
        ``sign_in_client_secret``, which only the OAuth manager calls to send it to that token address, with that
        client, and to no other."""
        tenant = self._require_writer(tenant_id)
        if not is_organization_id(entry):
            raise LockboxError("Only an organization's own sign-in keeps a client secret here")
        from .lockbox_services import MAX_CLIENT_SECRET

        value = secret or ""
        if not value.strip() or len(value) > MAX_CLIENT_SECRET or any(ord(ch) < 0x20 for ch in value):
            raise LockboxError(f"A client secret is 1 to {MAX_CLIENT_SECRET} characters with no control characters")
        from .vault_service import CredentialScope, CredentialType

        stored = self.vault.store_credential(
            credential_key=sign_in_client_vault_id(entry, tenant),
            credential_data={"client_secret": value, "client_id": client_id, "token_url": token_url, "made_by": by,
                             "made_at": utc_now_iso()},
            context=self._context(tenant, None), credential_type=CredentialType.CUSTOM,
            scope=CredentialScope.TENANT)
        if not stored:
            raise LockboxError(f"The vault did not store the client secret of {entry}")
        logger.info("organization_sign_in_client_saved", entry=entry, tenant_id=tenant, by=by)

    def _client_row(self, entry: str, tenant: str) -> Optional[Dict[str, Any]]:
        row = self.vault.get_credential(credential_key=sign_in_client_vault_id(entry, tenant),
                                        context=self._context(tenant, None))
        return dict(row) if isinstance(row, dict) and row.get("client_secret") else None

    def sign_in_client_secret(self, entry: str, tenant_id: Optional[str], *, client_id: str,
                              token_url: str) -> Optional[str]:
        """The client secret of the organization's own sign-in ``entry``, when it was kept for the client
        ``client_id`` at ``token_url``; None when none is kept, or it was kept for another client or token address
        (a change in progress, or a record changed outside the API): then nothing is sent. Raises
        ``VaultUnavailable`` when the vault cannot say. Refused on a seat: no seat ever holds it."""
        tenant = self._require_writer(tenant_id)
        row = self._client_row(entry, tenant)
        if row is None:
            return None
        if str(row.get("client_id") or "") != client_id or str(row.get("token_url") or "") != token_url:
            logger.warning("organization_sign_in_client_other_binding", entry=entry, tenant_id=tenant)
            return None
        return str(row["client_secret"])

    def rebind_sign_in_client(self, entry: str, tenant_id: Optional[str], *, client_id: str, token_url: str,
                              by: str) -> bool:
        """Keep the stored client secret for the client and token address the definition names now (written after
        the definition changed them); False when none is kept."""
        tenant = self._require_writer(tenant_id)
        row = self._client_row(entry, tenant)
        if row is None:
            return False
        self.save_sign_in_client(entry, tenant, str(row["client_secret"]), by=by, client_id=client_id,
                                 token_url=token_url)
        return True

    def has_sign_in_client(self, entry: str, tenant_id: Optional[str]) -> bool:
        """Whether a client secret is kept for the organization's own sign-in ``entry``, from the vault's row ids
        alone: no row is read."""
        tenant = _organization(tenant_id)
        wanted = sign_in_client_vault_id(entry, tenant)
        return wanted in set(self._listing().tenant_credential_ids(tenant, wanted))

    def remove_sign_in_client(self, entry: str, tenant_id: Optional[str]) -> bool:
        """Delete the client secret of the organization's own sign-in ``entry``; True when there was one."""
        tenant = self._require_writer(tenant_id)
        removed = bool(self.vault.delete_credential(credential_key=sign_in_client_vault_id(entry, tenant),
                                                    context=self._context(tenant, None)))
        logger.info("organization_sign_in_client_removed", entry=entry, tenant_id=tenant, removed=removed)
        return removed

    # ------------------------------------------------------------------ describe

    async def describe(self, entry: str, tenant_id: Optional[str], project_id: Optional[str]) -> OrgEntryDescription:
        """What the organization's lockbox shows for the entry ``project_id`` uses: its kind, state, account, last
        four, expiry, who made it, and its uses and shares in every project. Never the value."""
        entry = _entry_id(entry)
        tenant = _organization(tenant_id)
        project = in_project(project_id)
        template = _template(entry, tenant)
        title = template.title if template is not None else entry
        records = await asyncio.to_thread(self._uses_described, tenant, entry)
        shared = await asyncio.to_thread(self._shares_described, tenant, entry)
        try:
            found = await self._find(entry, tenant, project)
        except RecordUnreadable:
            return OrgEntryDescription(entry=entry, title=title, state=STATE_NEEDS_RECONNECT, kind=KIND_TOKEN,
                                       reconnect_reason=REASON_UNREADABLE, uses=records, shares=shared)
        if found is None:
            return OrgEntryDescription(entry=entry, title=title, state=STATE_NEEDS_CONNECTION, uses=records,
                                       shares=shared)
        return self._described(entry, title, tenant, found, records, shared)

    def _uses_described(self, tenant: str, entry: str) -> List[Dict[str, Any]]:
        """The admin's use records of the entry, each with ``service_changed``: given at another definition of the
        organization's own service than its definition now, so it uses nothing until an admin allows it again."""
        records = uses.uses_of(tenant, entry, ORGANIZATION_PRINCIPAL, redis=self._redis)
        current = current_stamp(entry, tenant, redis=self._redis) if is_organization_id(entry) else PLATFORM_STAMP
        return [{**record, "service_changed": changed_since(record, current)} for record in records]

    def _shares_described(self, tenant: str, entry: str) -> List[Dict[str, Any]]:
        """The entry's shares, each with ``service_changed``: for the organization's own service, made for another
        generation of it or for none (``_shared`` reads such a share as no share), so it gives nothing until an
        admin shares it again."""
        found = shares.shares_of(tenant, entry, redis=self._redis)
        if not is_organization_id(entry):
            return [{**share, "service_changed": False} for share in found]
        current = current_stamp(entry, tenant, redis=self._redis)
        now = current.generation if current is not None else None
        return [{**share, "service_changed": share.get("generation", "") != now} for share in found]

    def _described(self, entry: str, title: str, tenant: str, found: _Found, records: List[Dict[str, Any]],
                   shared: List[Dict[str, Any]]) -> OrgEntryDescription:
        reason = self._reconnect_reason(found, entry, tenant)
        row = found.row
        return OrgEntryDescription(
            entry=entry, title=title, state=STATE_NEEDS_RECONNECT if reason else STATE_CONNECTED, kind=KIND_TOKEN,
            scope=found.scope, project_id=found.project, account=str(row.get("account") or ""),
            last4=str(row.get("last4") or ""), expires_at=row.get("expires_at"), checked_at=row.get("checked_at"),
            reconnect_reason=reason, made_by=str(row.get("made_by") or ""), made_at=row.get("made_at"),
            uses=records, shares=shared)

    async def every_project_entry(self, entry: str, tenant_id: Optional[str]) -> Optional[OrgEntryDescription]:
        """The organization's entry for every project, described, or None; for a project that uses its own."""
        entry = _entry_id(entry)
        tenant = _organization(tenant_id)
        row = await asyncio.to_thread(self._row, entry, tenant, None)
        if row is None:
            return None
        template = _template(entry, tenant)
        return self._described(entry, template.title if template is not None else entry, tenant,
                               _Found(project=None, row=row), [], [])

    # ------------------------------------------------------------------ writes

    def _servers_on(self, tenant: str, entry: str) -> List[str]:
        """The servers installed to act as the organization with ``entry``: the ones whose seats may hold its value.

        Every one of them, whatever project the change was in: one
        project's switch off says nothing of its seats for another, and a
        seat ended for nothing only starts again at the next call.
        """
        return sorted({s["server_id"] for s in organization_entry_servers(tenant).get(entry, [])})

    def _end_seats(self, tenant: str, entry: str, project: Optional[str]) -> List[str]:
        """Record the seats-end moment of each server whose seats hold the old value; the servers named.

        The entry for every project serves each project that has none of its
        own; a project's own serves that project. Each service principal's
        seat started with the entry ends too (``lockbox_shares.end_principal_seats``,
        which the idle pass reads for such a seat). A failure is logged: the
        write stands and the sweep discards the seats when it can.
        """
        ended: List[str] = []
        # A service principal's seat of a server that acts as each caller holds the value too: one moment for them.
        shares.end_principal_seats(tenant, entry, redis=self._redis)
        try:
            servers = self._servers_on(tenant, entry)
        except Exception as exc:
            logger.error("lockbox_org_seats_end_unread", tenant_id=tenant, entry=entry, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
            return ended
        from motet.core.mcp import server_control

        for server in servers:
            try:
                server_control.end_seats(tenant, server, redis_client=self._redis)
                ended.append(server)
            except Exception as exc:
                logger.error("lockbox_org_seats_end_failed", tenant_id=tenant, entry=entry, server_id=server,
                             error=str(exc), error_type=type(exc).__name__, exc_info=True)
        return ended

    async def save_token(self, entry: str, tenant_id: Optional[str], made_by: str, value: str, *,
                         project: Optional[str] = None) -> OrgEntryDescription:
        """Check a token and store it as the organization's entry: for every project, or ``project``'s own.

        Runs the definition's check first. 200 stores the token with the
        account it acts as and its expiry; 401 raises ``TokenRefused``;
        anything else raises ``CheckUnavailable``. A service with no check
        stores the token unchecked, with no account. Every save ends the seats
        of each server that acts as the organization and uses it, and of each
        service principal's server: a replaced token, and a project's first
        own token, which takes the place of the one for every project there.
        Raises ``LockboxError`` for a service that takes no token.
        """
        entry = _entry_id(entry)
        tenant = self._require_writer(tenant_id)
        token = (value or "").strip()
        if not token:
            raise LockboxError("A token is required")
        if not (made_by or "").strip():
            raise LockboxError("An organization entry names the admin who made it")
        template = _template(entry, tenant)
        if template is None or not template.accepts(KIND_TOKEN):
            raise LockboxError(f"{entry} does not take a token")
        replacing = await asyncio.to_thread(self._row, entry, tenant, project) is not None
        row: Dict[str, Any] = {"value": token, "account": "", "last4": _last4(token), "expires_at": None,
                               "checked_at": None, "revision": revisions.new_revision(), "made_by": made_by,
                               "made_at": utc_now_iso()}
        current = await asyncio.to_thread(current_stamp, entry, tenant, redis=self._redis)
        if current is None:
            raise LockboxError(f"{entry} is not one of the organization's services")
        if current != PLATFORM_STAMP:
            row.update(current.fields())
        if template.check is not None:
            checked = await run_check(template, token, transport=self._transport)
            if checked.outcome == CHECK_REFUSED:
                raise TokenRefused(f"{template.title} did not accept the token")
            if checked.outcome != CHECK_OK:
                raise CheckUnavailable(
                    f"The token could not be checked with {template.title} ({checked.detail}); try again")
            row.update(account=checked.account, expires_at=checked.expires_at, checked_at=checked.checked_at)
        await asyncio.to_thread(self._store, entry, tenant, project, row)
        ended = await asyncio.to_thread(self._end_seats, tenant, entry, project)
        logger.info("lockbox_org_token_saved", entry=entry, tenant_id=tenant, made_by=made_by,
                    project_id=project_segment(project), replaced=replacing, seats_ended=ended,
                    has_expiry=bool(row["expires_at"]))
        _publish("mcp.auth_updated", entry, tenant, ORGANIZATION_PRINCIPAL, project, status="authorized",
                 expires_at=row["expires_at"])
        return await self.describe(entry, tenant, project or SYSTEM_PROJECT_ID)

    async def remove(self, entry: str, tenant_id: Optional[str], *, project: Optional[str] = None) -> bool:
        """Delete the organization's entry for every project, or ``project``'s own; True when there was one.

        Ends the seats of each server that acts as the organization and used
        it, and forgets the uses and shares it served: removing the entry for
        every project forgets those of every project with no entry of its own.
        """
        entry = _entry_id(entry)
        tenant = self._require_writer(tenant_id)
        if await asyncio.to_thread(self._row, entry, tenant, project) is None:
            return False
        # The row goes first, so a seat started between the two can only start without it.
        deleted = await asyncio.to_thread(self.vault.delete_credential,
                                          credential_key=org_entry_vault_id(entry, tenant, project),
                                          context=self._context(tenant, project))
        if not deleted:
            raise LockboxError(f"The vault did not delete the organization's {entry} entry")
        ended = await asyncio.to_thread(self._end_seats, tenant, entry, project)
        await asyncio.to_thread(self._forget_served, entry, tenant, project)
        logger.info("lockbox_org_entry_removed", entry=entry, tenant_id=tenant, project_id=project_segment(project),
                    seats_ended=ended)
        _publish("mcp.auth_revoked", entry, tenant, ORGANIZATION_PRINCIPAL, project, status="revoked")
        return True

    def _forget_served(self, entry: str, tenant: str, project: Optional[str]) -> None:
        if project is not None:
            projects: Optional[List[str]] = [project]
        else:
            own = {p for e, p in self.places(tenant, entry) if p is not None}
            records = {u["project_id"] for u in uses.uses_of(tenant, entry, ORGANIZATION_PRINCIPAL,
                                                             redis=self._redis)}
            records |= {s["project_id"] for s in shares.shares_of(tenant, entry, redis=self._redis)}
            projects = sorted(records - own)
        if projects:
            uses.forget(tenant, entry, ORGANIZATION_PRINCIPAL, projects=projects, redis=self._redis)
            shares.forget(tenant, entry, projects=projects, redis=self._redis)

    def set_use(self, entry: str, tenant_id: Optional[str], project_id: Optional[str], consumer: str, *,
                on: bool, by: str = "", approve_changed: bool = False) -> Dict[str, Any]:
        """Switch an installed server's use of the organization's entry in one project; the stored record.

        Only an MCP server that can use the entry (``entry_users``) is
        allowed. ``by`` is the admin who answered, kept on the record.
        Switching off a server that acts as the organization ends its seats;
        switching off one that acts as each caller ends the seats of the
        service principals it served with the entry. Raises ``ValueError``
        for any other consumer.

        A switch keeps the definition the use was allowed at. Switching on a
        use allowed before the organization changed where its own service
        sends the credential raises ``ServiceChanged`` unless
        ``approve_changed`` says the admin allows it again.
        """
        entry = _entry_id(entry)
        tenant = self._require_writer(tenant_id)
        name = (consumer or "").strip()
        server = name[len(uses.MCP_CONSUMER_PREFIX):] if name.startswith(uses.MCP_CONSUMER_PREFIX) else ""
        users = {s["server_id"]: s for s in entry_users(tenant).get(entry, [])}
        if not server or server not in users:
            raise ValueError(f"{name or 'that'} is not an installed MCP server that uses {entry}")
        project = in_project(project_id)
        if on and not approve_changed and self.use_changed(entry, tenant, project, name):
            raise ServiceChanged(SERVICE_CHANGED_USE_WORDS.format(
                changed=service_changed_words(_title(entry, tenant))))
        stored = uses.set_use(tenant, entry, project, ORGANIZATION_PRINCIPAL, name, on=on, by=by,
                              answer=approve_changed and on, redis=self._redis)
        if not on and users[server]["as"] == "caller":
            shares.end_principal_seats(tenant, entry, redis=self._redis)
        if not on and users[server]["as"] == "organization":
            from motet.core.mcp import server_control

            try:
                server_control.end_seats(tenant, server, redis_client=self._redis)
            except Exception as exc:
                logger.error("lockbox_org_seats_end_failed", tenant_id=tenant, entry=entry, server_id=server,
                             error=str(exc), error_type=type(exc).__name__, exc_info=True)
        _publish("mcp.auth_updated" if on else "mcp.auth_revoked", entry, tenant, ORGANIZATION_PRINCIPAL, project,
                 status="authorized" if on else "revoked", consumer=name)
        return stored

    def use_changed(self, entry: str, tenant_id: Optional[str], project_id: Optional[str], consumer: str) -> bool:
        """Whether the admin's use record for ``consumer`` was given at another definition of the organization's own
        service than its definition now (False with no record, and for a platform service)."""
        tenant = _organization(tenant_id)
        if not is_organization_id(entry):
            return False
        stored = uses.record(tenant, entry, in_project(project_id), ORGANIZATION_PRINCIPAL, consumer,
                             redis=self._redis)
        return bool(stored) and changed_since(stored, current_stamp(entry, tenant, redis=self._redis))

    def set_share(self, entry: str, tenant_id: Optional[str], project_id: Optional[str], principal: str, *,
                  by: str) -> Dict[str, Any]:
        """Share the organization's entry with a service principal in one project; the stored share.

        The principal must be one an installed bundle declares under
        ``run_as`` (``lockbox_shares.ShareRefused`` otherwise) and the
        organization must have an entry the project uses (``LockboxError``).
        A share names who; it allows no server. Each server's use stays the
        admin's own answer (``set_use``), so sharing never lets a server the
        admin has not allowed act as the account.
        """
        entry = _entry_id(entry)
        tenant = self._require_writer(tenant_id)
        project = in_project(project_id)
        if not self.serves(entry, tenant, project):
            raise LockboxError(f"The organization has no {entry} entry for this project; add one first")
        current = current_stamp(entry, tenant, redis=self._redis)
        if current is None:
            raise LockboxError(f"{entry} is not one of the organization's services")
        # Kept with the share: one made for a service since removed and made again under its id gives nothing.
        return shares.set_share(tenant, entry, project, principal, by=by, generation=current.generation,
                                redis=self._redis)

    def serves(self, entry: str, tenant_id: Optional[str], project_id: Optional[str]) -> bool:
        """Whether the organization has an entry ``project_id`` uses (its own, or the one for every project)."""
        entry = _entry_id(entry)
        tenant = _organization(tenant_id)
        project = in_project(project_id)
        return self._row(entry, tenant, project) is not None or self._row(entry, tenant, None) is not None

    def remove_share(self, entry: str, tenant_id: Optional[str], project_id: Optional[str], principal: str) -> bool:
        """Stop using the organization's entry as ``principal`` in one project; True when it was shared."""
        entry = _entry_id(entry)
        tenant = self._require_writer(tenant_id)
        project = in_project(project_id)
        removed = shares.remove_share(tenant, entry, project, principal, redis=self._redis)
        if removed:
            # Its seats started with the entry end at the next idle pass, not when the next call happens to come.
            shares.end_principal_seats(tenant, entry, redis=self._redis)
        return removed

    # ------------------------------------------------------------------ check

    async def check(self, entry: str, tenant_id: Optional[str], project_id: Optional[str]) -> CheckResult:
        """Run the definition's check on the organization's entry ``project_id`` uses.

        200 records the account, the expiry and when; 401 marks the row as
        needing reconnect (``check_failed``); anything else changes nothing.
        ``not_checked`` with no entry, no check, on a seat, or for an
        organization's own service changed since the token was saved.
        """
        entry = _entry_id(entry)
        tenant = _organization(tenant_id)
        project = in_project(project_id)
        if self._on_seat():
            return CheckResult(outcome=CHECK_NONE, detail="checked by the API")
        template = _template(entry, tenant)
        found = await self._find(entry, tenant, project)
        if template is None or template.check is None or found is None:
            return CheckResult(outcome=CHECK_NONE)
        if is_organization_id(entry) and changed_since(
                found.row, await asyncio.to_thread(current_stamp, entry, tenant, redis=self._redis)):
            return CheckResult(outcome=CHECK_NONE, checked_at=found.row.get("checked_at"),
                               expires_at=found.row.get("expires_at"),
                               detail=SERVICE_CHANGED_CHECK_WORDS)
        result = await run_check(template, str(found.row["value"]), transport=self._transport)
        if result.outcome == CHECK_OK:
            row = {**found.row, "account": result.account, "expires_at": result.expires_at,
                   "checked_at": result.checked_at}
            row.pop("needs_reconnect", None)
            await asyncio.to_thread(self._store, entry, tenant, found.project, row)
        elif result.outcome == CHECK_REFUSED:
            row = {**found.row, "checked_at": result.checked_at, "needs_reconnect": REASON_CHECK_FAILED}
            await asyncio.to_thread(self._store, entry, tenant, found.project, row)
        logger.info("lockbox_org_entry_checked", entry=entry, tenant_id=tenant, project_id=found.segment,
                    outcome=result.outcome, status=result.status)
        return result

    # ------------------------------------------------------------------ use

    def _shared(self, tenant: str, entry: str, project: str, principal: str,
                run_as_bundle: Optional[str] = None) -> str:
        """"" when ``entry`` is shared with ``principal`` in ``project``, the bundle that declared it then still
        declares it, and (when ``run_as_bundle`` is given) the work is marked as that bundle's; else why not."""
        found = shares.share(tenant, entry, project, principal, redis=self._redis)
        if found is None:
            return REASON_NOT_SHARED
        if is_organization_id(entry):
            current = current_stamp(entry, tenant, redis=self._redis)
            if current is None or str(found.get("generation") or "") != current.generation:
                # Shared for a service since removed and made again under its id (or one that is gone): not this.
                return REASON_NOT_SHARED
        # The share holds for the bundle that declared the principal when the admin shared it, and no other.
        declaring = shares.declaring_bundle(tenant, principal, redis=self._registry)
        if not declaring or declaring != found.get("bundle"):
            return REASON_NOT_DECLARED
        if run_as_bundle is not None and run_as_bundle != declaring:
            return REASON_NOT_SERVICE_WORK
        return ""

    def _use_on(self, tenant: str, entry: str, project: str, consumer: str, current: Any) -> str:
        """"" when the admin switched ``consumer``'s use of the entry on in ``project``, at the service's definition
        now; else why not."""
        stored = uses.record(tenant, entry, project, ORGANIZATION_PRINCIPAL, consumer, redis=self._redis)
        if not uses.in_use(stored):
            return REASON_USE_OFF
        if changed_since(stored, current):
            return REASON_SERVICE_CHANGED
        return ""

    @staticmethod
    def _caller_servers(tenant: str, entry: str) -> set:
        """The installed servers acting as each caller that can use ``entry``, as consumers (``mcp:{server}``)."""
        return {uses.mcp_consumer(s["server_id"]) for s in entry_users(tenant).get(entry, []) if s["as"] == "caller"}

    def consent_refusal(self, entry: str, tenant_id: Optional[str], project_id: Optional[str], principal: str, *,
                        run_as_bundle: Optional[str] = None, consumer: Optional[str] = None) -> str:
        """Why no use of the organization's entry stands in ``project_id`` for ``principal``, or "": the vault's
        resolve asks this before it hands a seat the row. The organization's own read needs a server installed to
        act as the organization whose use an admin switched on there. A service principal's needs its share (for
        the bundle the work is marked as) and the server it is read for (``consumer``, ``mcp:{server}``): one that
        acts as each caller, whose use an admin switched on there; a read that names another server is refused
        (``REASON_NOT_A_CALLER_SERVER``), whatever other server is on. A read that names none (a seat's guest from
        before) is served only while exactly one such server is on (``_unnamed_server_refusal``). Records only,
        never the row; a record that cannot be read raises."""
        tenant = _organization(tenant_id)
        entry = _entry_id(entry)
        project = in_project(project_id)
        current = current_stamp(entry, tenant, redis=self._redis)
        if current is None:
            return REASON_NOT_PROJECTED
        if principal == ORGANIZATION_PRINCIPAL:
            servers = [uses.mcp_consumer(s["server_id"]) for s in entry_users(tenant).get(entry, [])
                       if s["as"] == "organization"]
        else:
            why = self._shared(tenant, entry, project, principal, run_as_bundle)
            if why:
                return why
            callers = self._caller_servers(tenant, entry)
            wanted = (consumer or "").strip()
            if not wanted:
                return self._unnamed_server_refusal(tenant, entry, project, principal, sorted(callers), current)
            if wanted not in callers:
                # The read is for one server: the one this principal's call goes through, and no other's switch.
                return REASON_NOT_A_CALLER_SERVER
            servers = [wanted]
        if any(not self._use_on(tenant, entry, project, server, current) for server in servers):
            return ""
        return REASON_USE_OFF

    def _unnamed_server_refusal(self, tenant: str, entry: str, project: str, principal: str,
                                callers: Sequence[str], current: Any) -> str:
        """A service principal's read from a seat whose guest predates naming the server (it sends no
        ``consumer``): served only when exactly one server acting as each caller is switched on for the entry in the
        project, so the read can be for no other; logged at warning. Every other such read is refused.

        Removal (G271): this allowance goes once no seat started before the guest that names the server is running
        (after 2026-12-20); then a read that names no server is refused outright.
        """
        on = [server for server in callers if not self._use_on(tenant, entry, project, server, current)]
        if len(on) != 1:
            return REASON_NOT_A_CALLER_SERVER
        logger.warning("organization_entry_read_names_no_server", tenant_id=tenant, entry=entry, project_id=project,
                       principal_id=principal, server=on[0], allowance="seat_guest_before_consumer")
        return ""

    async def _resolve(self, entry: str, tenant: str, project: str, consumer: str, principal: str,
                       run_as_bundle: Optional[str] = None) -> Tuple[str, Optional[_Found], str]:
        """(state, the entry the project uses, why not ``connected``) for ``consumer`` used as ``principal``.

        Every use needs the admin's use record for the consumer in the
        project (an install by a person admin writes it for a server acting
        as the organization); a service principal's also needs its share,
        for the bundle the work is marked as (``run_as_bundle``).
        """
        if principal != ORGANIZATION_PRINCIPAL:
            why = await asyncio.to_thread(self._shared, tenant, entry, project, principal, run_as_bundle)
            if why:
                return STATE_NEEDS_CONSENT, None, why
            if consumer not in await asyncio.to_thread(self._caller_servers, tenant, entry):
                # As the vault's resolve holds it: a service principal's use goes through a server acting as each
                # caller, never one acting as the organization or one not installed.
                return STATE_NEEDS_CONSENT, None, REASON_NOT_A_CALLER_SERVER
        try:
            found = await self._find(entry, tenant, project, principal, consumer)
        except RecordUnreadable:
            return STATE_NEEDS_RECONNECT, None, REASON_UNREADABLE
        if found is None:
            return STATE_NEEDS_CONNECTION, None, ""
        reason = await asyncio.to_thread(self._reconnect_reason, found, entry, tenant)
        if reason:
            return STATE_NEEDS_RECONNECT, found, reason
        current = await asyncio.to_thread(current_stamp, entry, tenant, redis=self._redis)
        if current is None:
            return STATE_NEEDS_CONSENT, found, REASON_NOT_PROJECTED
        why = await asyncio.to_thread(self._use_on, tenant, entry, project, consumer, current)
        if why:
            return STATE_NEEDS_CONSENT, found, "" if why == REASON_USE_OFF else why
        return STATE_CONNECTED, found, ""

    def shared_use_allowed(self, entry: str, tenant_id: Optional[str], project_id: Optional[str], principal: str,
                           consumer: str) -> bool:
        """Whether work that runs as ``principal`` may have the organization's entry used through ``consumer`` in
        one project: the share, a bundle that still declares the principal, and the server's use, switched on and
        given at the service's definition now (``_use_on``, as a use and the vault's resolve judge it). Reads records
        only, never the entry: what the idle pass asks of a service principal's seat."""
        tenant = normalize_tenant_id(tenant_id)
        if not tenant or principal == ORGANIZATION_PRINCIPAL:
            return False
        project = in_project(project_id)
        if self._shared(tenant, entry, project, principal):
            return False
        current = current_stamp(entry, tenant, redis=self._redis)
        # The same rule as a use and the vault's resolve: the server's use, on, at the service's definition now.
        return current is not None and not self._use_on(tenant, entry, project, consumer, current)

    def _refused(self, tenant: str, entry: str, project: str, principal: str, consumer: str, reason: str) -> None:
        if principal == ORGANIZATION_PRINCIPAL or reason not in (REASON_NOT_SHARED, REASON_NOT_DECLARED):
            return
        if self._on_seat():
            return
        bundle = ""
        try:
            bundle = shares.declaring_bundle(tenant, principal, redis=self._registry)
        except Exception as exc:
            logger.warning("lockbox_org_refusal_bundle_unread", tenant_id=tenant, principal=principal,
                           error=str(exc), error_type=type(exc).__name__)
        shares.record_refusal(tenant, entry, project, principal, consumer, bundle=bundle, redis=self._redis)

    @staticmethod
    def _who(tenant_id: Optional[str], principal: Optional[str],
             run_as_bundle: Optional[str]) -> Tuple[Optional[str], str, str]:
        """(tenant, principal, refusal): the organization, or a service principal whose work is marked as a
        bundle's (``run_as_bundle``, from its grant); a refusal for anyone else."""
        from .lockbox import person_refusal

        name = (principal or ORGANIZATION_PRINCIPAL).strip()
        tenant = normalize_tenant_id(tenant_id)
        if not tenant or is_platform_tenant_id(tenant):
            return None, name, REASON_PLATFORM
        if name == ORGANIZATION_PRINCIPAL:
            return tenant, name, ""
        if person_refusal(tenant, name):
            # A seat, the platform, a service account: none is shared an organization's entry.
            return tenant, name, REASON_NOT_A_SERVICE_PRINCIPAL
        if not (run_as_bundle or "").strip():
            # Work is a service principal's only when its grant says so, never by its name alone.
            return tenant, name, REASON_NOT_SERVICE_WORK
        return tenant, name, ""

    async def state(self, entry: str, tenant_id: Optional[str], project_id: Optional[str], consumer: str, *,
                    principal: Optional[str] = None, run_as_bundle: Optional[str] = None) -> EntryState:
        """What ``use`` would answer, with no value and no audit row."""
        entry = _entry_id(entry)
        tenant, name, refusal = self._who(tenant_id, principal, run_as_bundle)
        if refusal or tenant is None:
            return EntryState(state=STATE_NOT_A_PERSON, reason=refusal)
        project = in_project(project_id)
        state, found, reason = await self._resolve(entry, tenant, project, consumer.strip(), name,
                                                   run_as_bundle if name != ORGANIZATION_PRINCIPAL else None)
        if state != STATE_CONNECTED:
            await asyncio.to_thread(self._refused, tenant, entry, project, name, consumer.strip(), reason)
        return EntryState(state=state, kind=KIND_TOKEN if found else "", scope=found.scope if found else "",
                          segment=found.segment if found else "", reason=reason,
                          revision=found.revision if found else "")

    async def use(self, entry: str, tenant_id: Optional[str], project_id: Optional[str], consumer: str, *,
                  principal: Optional[str] = None, parent_command_id: str = "", task_id: str = "",
                  conversation_id: str = "", check_after_seconds: Optional[float] = None,
                  schedule_id: str = "", run_as_bundle: Optional[str] = None) -> EntryUse:
        """The value of the organization's entry ``project_id`` uses, for ``consumer``, used as ``principal``.

        ``principal`` None (or ``ORGANIZATION_PRINCIPAL``) is a server
        installed to act as the organization: its use record must be on. A
        service principal also needs the entry shared with it, and a bundle
        that still declares it. Answers ``connected`` with the value, or
        ``needs_connection``, ``needs_reconnect``, ``needs_consent`` or
        ``not_a_person`` with none; a person is never given it. Every value
        handed over is an audit row first; a use that cannot be recorded
        raises ``LockboxError``.
        """
        entry = _entry_id(entry)
        consumer = (consumer or "").strip()
        if not consumer:
            raise ValueError("consumer is required to use an entry")
        tenant, name, refusal = self._who(tenant_id, principal, run_as_bundle)
        if refusal or tenant is None:
            logger.info("lockbox_org_use_refused", entry=entry, consumer=consumer, tenant_id=tenant_id,
                        principal_id=name, reason=refusal)
            return EntryUse(state=STATE_NOT_A_PERSON, reason=refusal)
        project = in_project(project_id)
        state, found, reason = await self._resolve(entry, tenant, project, consumer, name,
                                                   run_as_bundle if name != ORGANIZATION_PRINCIPAL else None)
        if state != STATE_CONNECTED or found is None:
            await asyncio.to_thread(self._refused, tenant, entry, project, name, consumer, reason)
            logger.info("lockbox_org_use_not_connected", entry=entry, consumer=consumer, tenant_id=tenant,
                        principal_id=name, project_id=project, state=state, reason=reason)
            return EntryUse(state=state, reason=reason, kind=KIND_TOKEN if found else "",
                            scope=found.scope if found else "", segment=found.segment if found else "")
        if check_after_seconds is not None and not self._on_seat() and check_is_due(
                _template(entry, tenant), found.row.get("checked_at"), check_after_seconds):
            checked = await self.check(entry, tenant, project)
            if checked.outcome == CHECK_REFUSED:
                return EntryUse(state=STATE_NEEDS_RECONNECT, reason=REASON_CHECK_FAILED, kind=KIND_TOKEN,
                                scope=found.scope, segment=found.segment)
        value = str(found.row.get("value") or "")
        from motet.core.audit.events import record_entry_use

        try:
            await asyncio.to_thread(
                record_entry_use, tenant_id=tenant, principal_id=name, project_id=project, entry=entry,
                kind=KIND_TOKEN, consumer=consumer, scope=found.scope, parent_command_id=parent_command_id,
                task_id=task_id, conversation_id=conversation_id, schedule_id=schedule_id,
                owner=OWNER_ORGANIZATION)
        except Exception as exc:
            logger.error("lockbox_org_use_not_recorded", entry=entry, consumer=consumer, tenant_id=tenant,
                         principal_id=name, error=str(exc), error_type=type(exc).__name__, exc_info=True)
            raise LockboxError(f"The use of the organization's {entry} could not be recorded, so it was not used") \
                from exc
        return EntryUse(state=STATE_CONNECTED, value=value, kind=KIND_TOKEN, scope=found.scope,
                        account=str(found.row.get("account") or ""), expires_at=found.row.get("expires_at"),
                        segment=found.segment, revision=found.revision)


def server_keys(tenant_id: str, *, vault_service: Optional[Any] = None) -> List[Dict[str, Any]]:
    """Each installed server whose key is its own vault row (``mcp_server:{id}:key``), described as an organization
    entry used by that one server: ``{"entry", "server_id", "title", "kind", "used_by"}``. From the installs and the
    vault's row ids alone: no value is read. Raises when the vault's ids cannot be listed."""
    from motet.core.bundles.mcp_installs import installed_mcp_services
    from motet.core.mcp.gallery import display_name
    from motet_sdk.vault_ids import mcp_server_key_id

    tenant = _organization(tenant_id)
    if vault_service is None:
        from .vault_client import get_vault_client

        vault_service = get_vault_client().vault_service
    stored = set(vault_service.tenant_credential_ids(tenant, "mcp_server:"))
    found = []
    for server_id, installed in sorted(installed_mcp_services(tenant).items()):
        key_id = mcp_server_key_id(server_id)
        if key_id not in stored:
            continue
        config = dict(installed.get("config") or {})
        found.append({"entry": key_id, "server_id": server_id, "title": display_name(server_id, config),
                      "kind": KIND_SERVER_KEY, "used_by": [uses.mcp_consumer(server_id)]})
    return found


def _running_grant_claim(name: str) -> str:
    """A claim of the running command's grant, or "". The worker reads its own command's grant; the vault verifies
    it again before it hands a seat a row."""
    try:
        from motet.core.security.user_grant_token import unverified_claims
        from motet.core.workers.invoker_context import get_current_user_grant

        grant = get_current_user_grant()
        return str(unverified_claims(grant).get(name) or "") if grant is not None else ""
    except Exception as exc:
        logger.warning("lockbox_org_grant_unread", claim=name, error=str(exc), error_type=type(exc).__name__)
        return ""


def grant_run_as() -> str:
    """The bundle the running command's grant marks its work as (the grant's ``runas``), or ""."""
    return _running_grant_claim("runas")


def grant_maker() -> str:
    """Who made the running command's work when that is not its person (the grant's ``maker``), or ""."""
    return _running_grant_claim("maker")


def get_organization_lockbox() -> OrganizationLockbox:
    """The organization's lockbox over this process's vault client: it keeps nothing of its own."""
    return OrganizationLockbox()


__all__ = [
    "CHECK_AFTER_SECONDS", "CHECK_INCONCLUSIVE", "KIND_SERVER_KEY", "ORGANIZATION_ENTRY_PREFIX",
    "ORGANIZATION_PRINCIPAL", "OWNER_ORGANIZATION", "OrgEntryDescription", "OrganizationLockbox",
    "REASON_NOT_A_CALLER_SERVER", "REASON_NOT_A_SERVICE_PRINCIPAL", "REASON_PLATFORM", "REASON_NOT_DECLARED", "REASON_NOT_SERVICE_WORK", "REASON_NOT_SHARED",
    "REASON_USE_OFF", "LOCKBOX_CONSUMER", "entry_users",
    "get_organization_lockbox", "grant_maker", "grant_run_as",
    "is_organization_entry_credential", "org_entry_vault_id", "organization_entry_servers", "server_keys",
    "CLIENT_SEGMENT", "is_sign_in_client_credential", "sign_in_client_vault_id",
    "STATE_NOT_A_PERSON",
]
