"""
Motet - A person's Lockbox entries in a workspace: what the worker reads and sends

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    The agent's own code never holds a person's credential. When a person
    lets a chat (or one of their own workspaces, or all their chats in a
    project) use an entry, the workspace's egress proxy adds the entry's
    header to requests for the entry's hosts
    (``motet_sdk.process.egress_intercept``). This module is the owning
    worker's part of that, in two steps:

    - ``granted_entries`` answers which entries the call's person lets
      this workspace's code use, with each use's access level. It reads
      the project's setting and the use records and no secret, so every
      call that resolves a conversation workspace can ask it
      (``workspace_exec.resolve_workspace``): a workspace with a grant runs
      behind the proxy (``OPEN_PROXIED``) for all of its calls.
    - ``held_entries`` reads each granted entry now, through
      ``Lockbox.use`` as the chat or the workspace with the call's person
      (an audit row each), and builds what one ``exec`` or process
      ``start`` sends the seat: each credential's value, level and proxy
      part, a leaf certificate per credentialed host, and the certificate
      of the workspace's authority (``workspace_ca``, derived from the
      derivation version of the tenant's key). It also words one line per entry for the agent
      ("`gh` and `git` to github.com act as you, read only").

    In a schedule's fire an entry is read only when the person approved
    that schedule to use it (``lockbox_uses.schedule_use``: the
    schedule's own use record, for the target this fire runs). The level
    is then the lower of the workspace's and the schedule's. With no
    approval nothing is read: the workspace keeps its network and its
    proxy is sent the credential with no value, so a request for the
    entry's hosts is refused by name, and the agent's line says why.
    The refused run is recorded for the schedule's row under Automations
    (``scheduling.accounts.record_refused_run``), which offers its
    creator the same approval as the thread's card, and the agent's line
    says that this schedule's runs are what waits and that the person
    allows them on that row (``scheduled_line``); the hold names the
    schedule and those entries (``schedule_id``, ``schedule_waits``) for
    the shell's note. A fire the approval lets ask records which use
    asked (``record_fire_use``), so the row judges the organization's
    narrowing for that use.

    A credential held at ``read`` is sent with ``level_note``, one
    sentence on who can raise that level and where (``level_note``): the
    workspace's code in the Workspace view, a skill's bundle or a
    schedule in the Lockbox, both when a fire's two levels are ``read``,
    and nobody when ``read`` is all the bundle asks for. The proxy prints
    it in a request it refuses for the level, and the shell tool's note
    repeats it (``HeldEntries.level_notes``). The entries held at ``read``
    by the agent's own code in a person's own turn are ``raisable``: the
    shell's note then tells the agent how to ask for the card that lets the
    person raise them (``core.lockbox_ask`` with ``access`` ``write``).

    A skill's workspace is given a person's entry the same way, for the
    credentials of its bundle's installed version that name one
    (``motet_sdk.exec_config.EntryCredential``). ``skill_entries`` reads
    each as the bundle (``bundle:{bundle_id}``) with the call's person:
    the person allows the bundle once, and the Lockbox answers the level
    in force, the lower of what the version declares and what the person
    allowed. The proxy part is the one the version recorded at publish,
    and the row is named as the bundle's author named the credential. A
    kept skill workspace is read for only in a conversation that is the
    person's own, and the schedule rule above holds for a skill's scripts
    as for the agent's own code.

    ``skill_entry_states`` answers, with no read, whether each such
    credential can be served for the call's person now (``ready``, or the
    Lockbox's state, with the scopes a ``needs_scopes`` credential lacks),
    which a skill's activation tells the agent.

    Each hold names itself (``hold`` in its intercepts, a new id per
    request) and keeps how to read it again (``HeldEntries.origin``,
    ``HoldOrigin``). ``refresh_entries`` reads it again with no command,
    as the command that made it did, for the platform's renewal of a
    kept-awake workspace (``seats.keep_awake_renewal``), which names the
    keep-awake on each audit row (``keep_awake``); the seat takes that
    only while the hold is still the one it holds. ``HoldOrigin.as_dict``
    / ``from_dict`` keep an origin as JSON (the credentials' proxy parts,
    never a value), for a kept-awake workspace's record
    (``seats.keep_awake``).

    ``check_rejected`` has an entry checked after a host answered 401 to
    it, so the Lockbox says it needs reconnecting. ``accounts_needed``
    names the entries a failed command's output points at and the
    workspace was not given, so the shell tool can tell the agent to ask.

Dependencies:
    - motet.core.security.lockbox, lockbox_uses: the one reader of an entry, and the use records
    - motet.core.security.lockbox_services: the proxy parts (which entries a conversation workspace's proxy can
      add), the scopes a service's sign-in offers and the organization's narrowing words; motet_sdk.entry_rules:
      a part's form
    - motet_sdk.exec_config: ``EntryCredential``, a skill's credential that names a person's entry
    - motet.core.execution.workspace_ca: the workspace's authority and its leaves
    - motet.core.security.encryption_service: the derivation version of the tenant's key (``derivation_key``), which the authority is derived from
    - motet.core.conversations.ownership: the conversation is the person's own
    - motet.core.commands.context: the call's person, project and command
    - motet.core.distributed.task_control: whether the call's command belongs to a schedule's fire
    - motet.core.execution.workspace_refresh: ``expect``, told of each hold with a sign-in's expiry, which the
      worker keeps for a kept-awake workspace

Usage:
    from motet.core.execution import workspace_entries as entries

    granted = entries.granted_entries("acme", conversation_id="c1", workspace_id="", principal_id="ada")
    # (("github", "read"),)
    held = entries.held_entries("acme", conversation_id="c1", workspace_id="", granted=granted)
    held.intercepts     # {"authority": "-----BEGIN CERTIFICATE-----...", "credentials": [...]} for the link request
    held.lines          # ("`gh` and `git` to github.com act as you, read only",)
    held.level_notes    # (("github", "The person can change that in the Workspace view."),)
    skill = entries.skill_entries("acme", bundle_id="reviews", workspace="skill:c1:reviews:triage",
                                  credentials=workspace.credentials, conversation_id="c1", version="1.2.0")

Notes:
    - A use is read as the conversation the workspace belongs to (its
      parent's, for a spawn child) or as the attached workspace, never as
      anything the model names, and only for the person the command runs
      as. A conversation that is not that person's holds nothing.
    - An entry that is granted and cannot be used now (removed, or it
      needs reconnecting) is still sent, with no value: the proxy answers
      a request for its hosts 403 naming the credential, and the line
      says what the person has to do.
    - A fire is known by the scope its commands inherit
      (``task_control.fire_of``: the mark among the command's cancel
      scopes), never by anything a model or a caller names; its mark names
      the schedule and the digest of what the fire runs. An MCP server
      and a tools bundle's own code still use their person's entry in a
      fire; this module is the agent's own code and a skill's scripts.
    - A workspace's proxy holds what the latest request brought, so what
      a person's own turn brought is still held when a fire next touches
      the workspace. Every request of a fire that can make the
      workspace's code act (a command, a process start, input to a
      running process, a file written) therefore brings the fire's own
      hold (``workspace_exec``), which replaces it.
    - ``repr(HeldEntries)`` shows no value, and nothing here logs one, a
      leaf key or an account name.
    - The authority is derived once per process and workspace (the
      newest ``_AUTHORITIES_KEPT`` are kept); a leaf is minted once a day
      (``LeafCache``).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any, Collection, Dict, Iterable, List, Optional, Sequence, Tuple

import structlog
from motet_sdk.entry_rules import ACCESS_READ, ProxyPart

from motet.core.workers.concurrency_primitives import WorkerLock

from .workspace_ca import LeafCache, WorkspaceAuthority, derive_authority

logger = structlog.get_logger(__name__)

#: The hold a request's ``intercepts`` make, and the mark of one that renews it with no command
#: (``motet.core.seat.workspace_server.HOLD_KEY`` and ``REFRESH_KEY``, which the seat reads; a test holds them equal).
HOLD_KEY = "hold"
REFRESH_KEY = "refresh"
#: The network a workspace that holds a grant is ensured with and runs in: any public host, through its proxy.
OPEN_PROXIED: Dict[str, Any] = {"mode": "open", "proxied": True}
#: Derive an authority again when its certificate has less than this left.
_AUTHORITY_RENEW_S = 30 * 86400.0
#: How many workspaces' authorities one process keeps; an older one is derived again when it is next needed.
_AUTHORITIES_KEPT = 1024

Granted = Tuple[Tuple[str, str], ...]

_leaves = LeafCache()
_authorities: Dict[Tuple[str, str, int], WorkspaceAuthority] = {}
_authorities_lock = WorkerLock()


@dataclass(frozen=True)
class HoldOrigin:
    """Who and what one hold was read for, so the platform can read it again with no command for a kept-awake
    workspace (``refresh_entries``): the same person, consumer, credentials and fire."""

    tenant_id: str
    person: str
    project: str
    consumer: str
    #: The workspace's authority, by name.
    workspace: str
    wanted: Tuple["_Wanted", ...]
    #: ``(schedule_id, target)`` of the fire the hold was read in; ``("", "")`` for the person's own turn.
    fire: Tuple[str, str]
    #: The conversation whose owner the read is for ("" for a fresh skill workspace); the audit row's too.
    conversation_id: str
    #: The person's own workspace the grant is on ("" for the chat's own); the agent's own code only.
    workspace_id: str
    #: A skill's credentials, read as its bundle; otherwise the agent's own code, read as its grant.
    skill: bool
    version: str = ""
    task_id: str = ""
    command_id: str = ""

    def as_dict(self) -> Dict[str, Any]:
        """The origin as JSON can hold it, for a record kept beyond this process (a kept-awake workspace's): who
        and what to read, each credential's proxy part, never a value."""
        return {
            "tenant_id": self.tenant_id, "person": self.person, "project": self.project, "consumer": self.consumer,
            "workspace": self.workspace,
            "wanted": [{"name": want.name, "entry": want.entry, "part": want.part.as_dict(), "access": want.access}
                       for want in self.wanted],
            "fire": list(self.fire), "conversation_id": self.conversation_id, "workspace_id": self.workspace_id,
            "skill": self.skill, "version": self.version, "task_id": self.task_id, "command_id": self.command_id,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "HoldOrigin":
        """An origin as ``as_dict`` wrote it; ``ValueError`` with the cause for anything else."""
        if not isinstance(raw, dict):
            raise ValueError("a hold's origin is a mapping")
        try:
            wanted = tuple(_Wanted(name=str(want["name"]), entry=str(want["entry"]),
                                   part=ProxyPart.from_dict(want["part"]), access=str(want["access"]))
                           for want in raw.get("wanted") or ())
            fire = tuple(str(part) for part in raw.get("fire") or ("", ""))
            if len(fire) != 2:
                raise ValueError("a hold's fire is a schedule and a target")
            return cls(
                tenant_id=str(raw["tenant_id"]), person=str(raw.get("person") or ""),
                project=str(raw.get("project") or ""), consumer=str(raw["consumer"]),
                workspace=str(raw["workspace"]), wanted=wanted, fire=(fire[0], fire[1]),
                conversation_id=str(raw.get("conversation_id") or ""),
                workspace_id=str(raw.get("workspace_id") or ""), skill=bool(raw.get("skill")),
                version=str(raw.get("version") or ""), task_id=str(raw.get("task_id") or ""),
                command_id=str(raw.get("command_id") or ""),
            )
        except (KeyError, TypeError) as exc:
            raise ValueError(f"a hold's origin lacks {exc}") from exc


@dataclass(frozen=True)
class HeldEntries:
    """What one request sends its seat for the entries a person lets the workspace use, and what the agent is told."""

    #: ``{"authority", "credentials", "hold"}`` for the link request's ``intercepts``; the credentials carry values.
    intercepts: Dict[str, Any] = field(default_factory=lambda: {"authority": "", "credentials": []}, repr=False)
    #: One line per entry, in the agent's words; no value and no account name.
    lines: Tuple[str, ...] = ()
    #: ``(name, level_note)`` for each credential held at ``read``: who can raise the level, and where.
    level_notes: Tuple[Tuple[str, str], ...] = ()
    #: The entries held at ``read`` by the agent's own code in a person's turn: the card the agent asks for with
    #: ``core.lockbox_ask`` (``for_code``, ``access`` ``write``) lets the person raise them.
    raisable: Tuple[str, ...] = ()
    #: In a fire of a schedule its person has not approved for some entries: that schedule, and those entries
    #: (the shell's note then says the schedule is what waits, and how the person allows it).
    schedule_id: str = ""
    schedule_waits: Tuple[str, ...] = ()
    #: How to read this hold again with no command (``refresh_entries``); None for a hold with nothing read.
    origin: Optional[HoldOrigin] = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class _Wanted:
    """One credential a workspace's proxy may add: the name a call knows it by, the entry, where it goes, a level."""

    name: str
    entry: str
    part: ProxyPart
    #: The level when the Lockbox names none: the workspace use's, or what the bundle's version declares.
    access: str


def proxy_parts(tenant_id: Optional[str]) -> Dict[str, ProxyPart]:
    """The proxy part of every service ``tenant_id`` has that has one, by entry id (``lockbox_services``)."""
    from motet.core.security.lockbox_services import proxy_parts as service_parts

    return service_parts(tenant_id)


def _identity() -> Tuple[str, str, Any]:
    """The call's (principal, project) and its command context; empty strings when there is none."""
    from motet.core.commands.context import get_motet_context_optional

    motet = get_motet_context_optional()
    if motet is None:
        return "", "", None
    return str(getattr(motet, "principal_id", "") or ""), str(getattr(motet, "project_id", "") or ""), motet


def _fired_by(motet: Any) -> Tuple[str, str]:
    """``(schedule_id, target)`` of the fire the call's command belongs to; ``("", "")`` for a person's own turn."""
    from motet.core.distributed.task_control import fire_of, fire_parts

    return fire_parts(fire_of(motet))


def in_a_fire() -> bool:
    """Whether the call's command belongs to a schedule's fire (its cancel scopes carry the fire's mark)."""
    _person, _project, motet = _identity()
    return bool(_fired_by(motet)[0])


def _owns(tenant_id: str, project_id: str, principal_id: str, conversation_id: str) -> bool:
    """Whether the conversation is the person's own; a conversation nobody has claimed is nobody's."""
    from motet.core.conversations.ownership import ConversationAccessDenied, authorize_conversation_access_sync

    try:
        authorize_conversation_access_sync(project_id=project_id, tenant_id=tenant_id, principal_id=principal_id,
                                           conversation_id=conversation_id, bind_if_unclaimed=False)
    except (ConversationAccessDenied, ValueError):
        return False
    return True


def _someone_elses(tenant_id: str, project_id: str, principal_id: str, conversation_id: str,
                   entries: Sequence[str], **named: str) -> bool:
    """Whether the conversation is not the person's own (``_owns``), logged with the entries it would have used."""
    if _owns(tenant_id, project_id, principal_id, conversation_id):
        return False
    logger.warning("workspace_entries_not_the_owner", tenant_id=tenant_id, conversation_id=conversation_id,
                   principal_id=principal_id, entries=list(entries), **named)
    return True


def granted_entries(tenant_id: str, *, conversation_id: str, workspace_id: str = "",
                    principal_id: Optional[str] = None) -> Granted:
    """``(entry, access)`` for each entry the call's person lets this workspace's code use; ``()`` for none.

    Reads the project's setting, the use records and the conversation's
    owner; no secret. ``principal_id`` must be the person the command runs
    as (a call with no command context, or for anyone else, holds
    nothing). Raises what an unreachable Valkey raises: a grant that
    cannot be read is not answered as none.
    """
    person, project, _motet = _identity()
    if not person or not project or (principal_id or "") != person or not (conversation_id or workspace_id):
        return ()
    return _granted(tenant_id, person, project, conversation_id=conversation_id, workspace_id=workspace_id)


def _granted(tenant_id: str, person: str, project: str, *, conversation_id: str, workspace_id: str) -> Granted:
    """``granted_entries`` for a named person and project: the setting, the uses and the chat's owner."""
    from motet.core.security import lockbox_uses as uses
    from motet.core.security.lockbox import get_lockbox, person_refusal

    parts = proxy_parts(tenant_id)
    if person_refusal(tenant_id, person) or not parts:
        return ()
    if not get_lockbox().project_allows_code(tenant_id, project):
        return ()
    found: List[Tuple[str, str]] = []
    for entry in sorted(parts):
        use = uses.workspace_use(tenant_id, entry, project, person, conversation_id=conversation_id,
                                 workspace_id=workspace_id)
        if use is not None:
            found.append((entry, use["access"]))
    # An attached workspace's owner was checked when it was resolved; a chat's is checked here.
    if found and not workspace_id and _someone_elses(tenant_id, project, person, conversation_id,
                                                     [entry for entry, _level in found]):
        return ()
    return tuple(found)


def accounts_needed(granted: Granted, output: str, tenant_id: Optional[str] = None) -> Tuple[str, ...]:
    """The entries a failed command seems to have needed and its workspace's code was not given.

    Read from the command's own output and nothing else: it names one of
    an entry's exact hosts, or a variable that entry's command-line
    program reads for a token (``gh`` says "populate the GH_TOKEN
    environment variable"). A ``*.`` host is not looked for: many programs
    download from under ``googleapis.com`` with no account at all. The
    shell tool tells the agent, which then asks the person with a card
    instead of asking for a token.
    """
    have = {entry for entry, _access in granted}
    text = (output or "").lower()
    if not text.strip():
        return ()
    return tuple(
        entry for entry, part in sorted(proxy_parts(tenant_id).items())
        if entry not in have and (any(host.lower() in text for host in part.hosts if not host.startswith("*."))
                                  or any(name.lower() in text for name, _placeholder in part.env)))


def _authority(tenant_id: str, name: str) -> WorkspaceAuthority:
    """The workspace's authority, derived from the derivation version of the tenant's key (``derivation_key``):
    once per process and version, again near its expiry. A routine rotation keeps it; an emergency one moves it."""
    from motet.core.security.encryption_service import get_encryption_service

    version, tenant_secret = get_encryption_service().derivation_key(tenant_id)
    key = (tenant_id, name, version)
    with _authorities_lock:
        known = _authorities.get(key)
    if known is not None and not known.expires_within(_AUTHORITY_RENEW_S):
        return known
    derived = derive_authority(tenant_secret, tenant_id, name)
    with _authorities_lock:
        _authorities.pop(key, None)
        _authorities[key] = derived
        while len(_authorities) > _AUTHORITIES_KEPT:
            _authorities.pop(next(iter(_authorities)))  # the oldest: a fresh workspace's is needed once
    return derived


def reaches(part: ProxyPart) -> str:
    """What an entry's part reaches from a workspace, in words: "`gh` and `git` to github.com"."""
    return part.reaches or f"requests to {', '.join(rule.host for rule in part.rules)}"


def acts_line(part: ProxyPart, access: str, who: str = "you") -> str:
    """The sentence that says what acts as the person and at which level."""
    from motet.core.security.lockbox_uses import level_words

    return f"{reaches(part)} act as {who}, {level_words(access)}"


def _scopes_line(part: ProxyPart, missing: Sequence[str], tenant_id: Optional[str]) -> str:
    """What the agent is told about an entry whose sign-in does not hold the scopes a skill needs."""
    from motet.core.security.lockbox_services import scopes_on_offer

    offered, absent = scopes_on_offer(part.entry, missing, tenant_id)
    todo = [f"the person has to reconnect {part.entry} to grant {', '.join(offered)}"] if offered else []
    if absent:
        todo.append(f"the {part.entry} sign-in does not offer {', '.join(absent)}")
    return f"{reaches(part)} have no account now: {'; '.join(todo)}"


def _line(part: ProxyPart, access: str, state: str, consumer: str, missing: Sequence[str] = (), *,
          reason: str = "", tenant_id: Optional[str] = None) -> str:
    """What the agent is told about one entry: what acts as the person, or what the person has to do."""
    from motet.core.security import lockbox
    from motet.core.security.lockbox_services import narrowing_words
    from motet.core.security.lockbox_uses import code_place, consumer_bundle

    if state == lockbox.STATE_CONNECTED:
        return acts_line(part, access)
    if state == lockbox.STATE_NOT_A_PERSON:
        return nobody_line(part)
    if state == lockbox.STATE_NEEDS_SCOPES:
        return _scopes_line(part, missing, tenant_id)
    narrowed = narrowing_words(reason, part.entry)
    if narrowed:
        # Nothing the person does changes it: say so, and ask for nothing.
        return f"{reaches(part)} have no account now: {narrowed}. Do not ask the person for it"
    bundle = consumer_bundle(consumer)
    allow = (f"allow the {bundle} bundle to use their {part.entry} entry in the Lockbox" if bundle
             else f"give {code_place(consumer)}'s code access in the Workspace view, under Credentials")
    todo = {lockbox.STATE_NEEDS_CONNECTION: f"connect {part.entry} in the Lockbox",
            lockbox.STATE_NEEDS_RECONNECT: f"reconnect {part.entry} in the Lockbox"}.get(state, allow)
    return f"{reaches(part)} have no account now: the person has to {todo}"


def level_note(consumer: str, *, declared: str, own: str, approved: Optional[str] = None) -> str:
    """Who can raise a credential's ``read`` level, and where: one sentence the proxy's refusal and the agent's
    note both end on.

    ``own`` is the level the consumer's own use is at, ``declared`` what
    a skills bundle's version asks for, and ``approved`` the level a
    fire's schedule was approved at (None outside a fire). The level in
    force is the lowest of them, so the person raises it wherever
    ``read`` is set: for the agent's own code in the Workspace view, for
    a skills bundle or a schedule in the Lockbox, and in both places when
    both are ``read``. A bundle that asks for ``read`` cannot be raised.
    """
    from motet.core.security.lockbox_uses import code_place, consumer_bundle

    bundle = consumer_bundle(consumer)
    if bundle and declared == ACCESS_READ:
        return f"That is the level the {bundle} bundle asks for, so it cannot be raised."
    schedule = approved == ACCESS_READ
    if not schedule:
        return f"The person can change that in the {'Lockbox' if bundle else 'Workspace view'}."
    if own != ACCESS_READ:
        return "The person can change that for this schedule in the Lockbox."
    if bundle:
        return (f"The person can change that in the Lockbox, for this schedule and for the {bundle} bundle: both "
                "hold it to read.")
    return (f"The person can change that for this schedule in the Lockbox and for {code_place(consumer)}'s code in "
            "the Workspace view: both hold it to read.")


def nobody_line(part: ProxyPart) -> str:
    """What the agent is told about an entry in a run that is no person's own, or in a conversation that is not
    the person's."""
    return f"{reaches(part)} have no account in this run: it does not run as a person in their own conversation"


def scheduled_line(part: ProxyPart, schedule_id: str = "") -> str:
    """What the agent is told about a granted entry in a fire of a schedule its person has not approved for it.

    It says that the schedule is what waits, not the skill or the
    connection, and where the person allows it: on the schedule's row
    under Automations, or on the card the agent asks for with
    ``for_schedule``.
    """
    row = f"the row of schedule {schedule_id}" if schedule_id else "this schedule's row"
    return (f"{reaches(part)} have no account in this scheduled run: this schedule's runs are not allowed to use the "
            f"person's {part.entry} account. The person allows it on {row} under Automations")


def held_entries(tenant_id: str, *, conversation_id: str, workspace_id: str = "", granted: Granted = ()) -> HeldEntries:
    """The granted entries read now for one request: the seat's ``intercepts`` and the agent's lines.

    With nothing granted the answer still names an empty hold, which
    drops what the workspace's proxy held for an earlier request. In a
    schedule's fire an entry is read only when the person approved that
    schedule for it, at the lower of the two levels; any other granted
    credential is sent with no value, which also drops what the proxy
    held. Raises
    ``RuntimeError`` or ``ValueError`` with the cause when an entry, the
    tenant's key or the use's audit row cannot be read or written.
    """
    from motet.core.security.lockbox_uses import code_consumer

    person, project, motet = _identity()
    if not granted or not person or not project:
        return HeldEntries()
    consumer = code_consumer(conversation_id=conversation_id, workspace_id=workspace_id)
    parts = proxy_parts(tenant_id)
    wanted = [_Wanted(entry, entry, parts[entry], access) for entry, access in granted if entry in parts]
    fire = _fired_by(motet)
    held = _hold(tenant_id, wanted, consumer=consumer, workspace=consumer, person=person, project=project,
                 motet=motet, fire=fire)
    return _with_origin(held, HoldOrigin(
        tenant_id=tenant_id, person=person, project=project, consumer=consumer, workspace=consumer,
        wanted=tuple(wanted), fire=fire, conversation_id=conversation_id, workspace_id=workspace_id, skill=False,
        **_audit(motet)))


def skill_entries(tenant_id: str, *, bundle_id: str, workspace: str, credentials: Iterable[Any],
                  conversation_id: str = "", version: str = "") -> HeldEntries:
    """A skill's credentials that name a person's entry, read now for one request of its workspace.

    ``credentials`` are the bundle's installed version's; the ones that
    name no entry are the bundle's own secrets and are not read here.
    ``workspace`` names the workspace, for its authority.
    ``conversation_id`` is the conversation a kept workspace belongs to
    ("" for a fresh one, which is its call's alone): its entries are read
    only when the conversation is the person's own. ``version`` is the
    installed version, for the audit row.

    Each is read as the bundle with the call's person, at the level the
    Lockbox answers. A call that runs as no person, or in someone else's
    conversation, is sent every credential with no value. With none that
    names an entry the answer is an empty hold. The schedule rule and
    what is raised are ``held_entries``'s.
    """
    from motet_sdk.exec_config import EntryCredential

    from motet.core.security.lockbox_uses import bundle_consumer

    wanted = [_Wanted(c.name, c.entry, c.part, c.access) for c in credentials if isinstance(c, EntryCredential)]
    if not wanted:
        return HeldEntries()
    person, project, motet = _identity()
    consumer = bundle_consumer(bundle_id)
    if person and project and conversation_id and _someone_elses(
            tenant_id, project, person, conversation_id, [want.entry for want in wanted], consumer=consumer):
        person = ""
    fire = _fired_by(motet)
    held = _hold(tenant_id, wanted, consumer=consumer, workspace=workspace, person=person, project=project,
                 motet=motet, version=version, fire=fire)
    return _with_origin(held, HoldOrigin(
        tenant_id=tenant_id, person=person, project=project, consumer=consumer, workspace=workspace,
        wanted=tuple(wanted), fire=fire, conversation_id=conversation_id, workspace_id="", skill=True,
        version=version, **_audit(motet)))


def _audit(motet: Any) -> Dict[str, str]:
    """The command a hold was read for, as its audit rows name it."""
    return {"task_id": str(getattr(motet, "task_id", "") or ""),
            "command_id": str(getattr(motet, "command_id", "") or "")}


def _with_origin(held: HeldEntries, origin: HoldOrigin) -> HeldEntries:
    """The hold with how to read it again; one whose credentials carry a sign-in's expiry is expected
    (``workspace_refresh.expect``), so the seat's taking it keeps it for a kept-awake workspace's renewal."""
    from .workspace_refresh import expect

    held = replace(held, origin=origin)
    expect(held)
    return held


def refresh_entries(origin: HoldOrigin, hold_id: str, *, keep_awake: str = "",
                    keep_awake_by: str = "") -> HeldEntries:
    """The hold ``hold_id`` read again now, with no command, for a refresh of the values a seat holds.

    Read as the command that made it read them: the same person,
    consumer, credentials and fire, through ``Lockbox.use`` (an audit row
    each, naming the command ``origin`` names and, with ``keep_awake``, the
    kept-awake workspace seat the read renews for and ``keep_awake_by``, whose
    keep-awake it is; the platform's renewal passes an origin that names no
    command), so consent, the project's setting, the
    organization's narrowing of the service (switches not read yet
    included) and the use still decide: an answer with no value drops what
    the proxy holds. A conversation that is no longer the person's sends
    every credential with no value. For the agent's own code a credential
    whose grant is gone (removed, switched off, the setting off) is sent
    with no value and not read; one still granted is read at its level
    now. A fire's is read only while the person's approval of that
    schedule, for that target, stands. The intercepts carry ``hold_id``
    and ``refresh``, so the seat takes them only while that hold is the
    one it holds. Raises as ``held_entries`` does.
    """
    person, project = origin.person, origin.project
    wanted = list(origin.wanted)
    dropped: List[str] = []
    if person and project and origin.conversation_id and _someone_elses(
            origin.tenant_id, project, person, origin.conversation_id, [want.entry for want in wanted],
            consumer=origin.consumer):
        person = ""
    if person and project and not origin.skill:
        granted = dict(_granted(origin.tenant_id, person, project, conversation_id=origin.conversation_id,
                                workspace_id=origin.workspace_id))
        dropped = [want.name for want in wanted if want.entry not in granted]
        wanted = [replace(want, access=granted[want.entry]) if want.entry in granted else want for want in wanted]
    motet = SimpleNamespace(task_id=origin.task_id, conversation_id=origin.conversation_id,
                            command_id=origin.command_id)
    held = _hold(origin.tenant_id, wanted, consumer=origin.consumer, workspace=origin.workspace, person=person,
                 project=project, motet=motet, version=origin.version, fire=origin.fire, hold_id=hold_id,
                 refresh=True, dropped=dropped, keep_awake=keep_awake, keep_awake_by=keep_awake_by)
    return replace(held, origin=origin)


#: A credential the person's entry can serve now.
STATE_READY = "ready"
#: A credential whose state could not be asked.
STATE_UNKNOWN = "unknown"


@dataclass(frozen=True)
class SkillEntryState:
    """Whether one of a skill's credentials can be served for the call's person now."""

    state: str
    #: With ``needs_scopes``: the scopes the credential needs that the person's sign-in does not hold.
    missing_scopes: Tuple[str, ...] = ()
    #: Why it is not ready, as the Lockbox answered (an organization's narrowing names its own reason).
    reason: str = ""


def skill_entry_states(tenant_id: str, bundle_id: str, credentials: Iterable[Any]) -> Dict[str, SkillEntryState]:
    """``{credential name: its state}`` for a skill's credentials that name a person's entry, for the call's person.

    ``ready``, or the Lockbox's own state (``needs_connection``,
    ``needs_consent``, ``needs_reconnect``, ``needs_scopes``,
    ``not_a_person``), asked as the bundle with ``Lockbox.state``: no
    value is read and no use is recorded. A state that cannot be asked is
    ``unknown``, logged; the skill is still activated and its command says
    what the proxy refused.
    """
    from motet_sdk.exec_config import EntryCredential

    from motet.core.security.lockbox import STATE_CONNECTED, STATE_NOT_A_PERSON, get_lockbox
    from motet.core.security.lockbox_uses import bundle_consumer
    from motet.core.utils.async_helpers import run_async_safe

    named = [c for c in credentials if isinstance(c, EntryCredential)]
    if not named:
        return {}
    person, project, _motet = _identity()
    consumer = bundle_consumer(bundle_id)
    states: Dict[str, SkillEntryState] = {}
    for credential in named:
        if not person or not project:
            states[credential.name] = SkillEntryState(STATE_NOT_A_PERSON)
            continue
        try:
            asked = run_async_safe(get_lockbox().state(credential.entry, tenant_id, project, person, consumer))
        except Exception as exc:
            logger.warning("skill_entry_state_unknown", tenant_id=tenant_id, entry=credential.entry,
                           consumer=consumer, error=str(exc), error_type=type(exc).__name__, exc_info=True)
            states[credential.name] = SkillEntryState(STATE_UNKNOWN)
            continue
        states[credential.name] = SkillEntryState(STATE_READY if asked.state == STATE_CONNECTED else asked.state,
                                                  tuple(asked.missing_scopes), asked.reason)
    return states


def _note_fire(tenant_id: str, schedule_id: str, entry: str, *, refused: bool, consumer: str, target: str,
               project: str, person: str, motet: Any) -> None:
    """Record a fire's ask for an entry for the schedule's row (``scheduling.accounts``): refused for want of
    approval, or let ask by the approval, as ``consumer``. A failure is logged and the run goes on as it would
    anyway."""
    from motet.core.orchestration.scheduling import accounts

    record = accounts.record_refused_run if refused else accounts.record_fire_use
    try:
        record(tenant_id, schedule_id, entry, consumer=consumer, target=target, project_id=project,
               principal_id=person, task_id=str(getattr(motet, "task_id", "") or ""))
    except Exception as exc:
        logger.warning("workspace_entry_fire_not_recorded", tenant_id=tenant_id, entry=entry,
                       schedule_id=schedule_id, principal_id=person, refused=refused, error=str(exc),
                       error_type=type(exc).__name__, exc_info=True)


def _hold(tenant_id: str, wanted: Sequence[_Wanted], *, consumer: str, workspace: str, person: str, project: str,
          motet: Any, version: str = "", fire: Optional[Tuple[str, str]] = None, hold_id: str = "",
          refresh: bool = False, dropped: Collection[str] = (), keep_awake: str = "",
          keep_awake_by: str = "") -> HeldEntries:
    """Read each wanted credential now as ``consumer`` and build what the request sends its seat.

    A credential that is not read (no person, a fire its person has not
    approved, or one ``dropped`` because its grant is gone) and one the
    Lockbox answers no value for are still sent, with no value: the proxy
    answers a request for its hosts 403 naming it. ``fire`` is the fire
    the read is for (the call's own when None). The hold is named by
    ``hold_id``, a new one when empty; ``refresh`` marks a read again with
    no command, which records no refused run. ``keep_awake`` names the
    kept-awake workspace seat a platform renewal reads for, and
    ``keep_awake_by`` its person, on each audit row.
    """
    from motet.core.security import lockbox_uses as uses
    from motet.core.security.lockbox import CHECK_AFTER_SECONDS, get_lockbox
    from motet.core.utils.async_helpers import run_async_safe

    authority = _authority(tenant_id, workspace)
    schedule_id, target = fire if fire is not None else _fired_by(motet)
    rows: List[Dict[str, Any]] = []
    lines: List[str] = []
    notes: List[Tuple[str, str]] = []
    raisable: List[str] = []
    waits: List[str] = []
    for want in wanted:
        part = want.part
        row: Dict[str, Any] = {
            "name": want.name, "entry": want.entry, "consumer": consumer, "access": want.access, "value": "",
            "level_note": "", "expires_at": None, "part": part.as_dict(),
            "leaves": _leaves.leaves(authority, [rule.host for rule in part.rules])}
        if not person or not project:
            rows.append(row)
            lines.append(nobody_line(part))
            logger.info("workspace_entry_not_read_for_nobody", tenant_id=tenant_id, entry=want.entry,
                        consumer=consumer)
            continue
        if want.name in dropped:
            # Its grant is gone: nothing is read, and the value the seat holds is dropped with this hold.
            rows.append(row)
            lines.append(f"{reaches(part)} have no account now")
            logger.info("workspace_entry_not_read_grant_gone", tenant_id=tenant_id, entry=want.entry,
                        consumer=consumer, principal_id=person)
            continue
        approved = (uses.schedule_use(tenant_id, want.entry, project, person, schedule_id, target)
                    if schedule_id else None)
        if schedule_id and approved is None:
            # Not read, so no value leaves the Lockbox and no use is recorded for a run nobody approved.
            rows.append(row)
            lines.append(scheduled_line(part, schedule_id))
            waits.append(want.entry)
            logger.info("workspace_entry_not_read_in_a_fire", tenant_id=tenant_id, entry=want.entry,
                        consumer=consumer, schedule_id=schedule_id, principal_id=person, refresh=refresh)
            if not refresh:
                _note_fire(tenant_id, schedule_id, want.entry, refused=True, consumer=consumer, target=target,
                           project=project, person=person, motet=motet)
            continue
        if schedule_id and not refresh:
            # Which use the runs ask through, so the schedule's row judges the organization's narrowing for it.
            _note_fire(tenant_id, schedule_id, want.entry, refused=False, consumer=consumer, target=target,
                       project=project, person=person, motet=motet)
        used = run_async_safe(get_lockbox().use(
            want.entry, tenant_id, project, person, consumer, task_id=str(getattr(motet, "task_id", "") or ""),
            conversation_id=str(getattr(motet, "conversation_id", "") or ""),
            parent_command_id=str(getattr(motet, "command_id", "") or ""), check_after_seconds=CHECK_AFTER_SECONDS,
            consumer_version=version, schedule_id=schedule_id,
            **({"keep_awake": keep_awake, "keep_awake_by": keep_awake_by} if keep_awake else {})))
        # A use the Lockbox answers with no level is held to read: never to the level a bundle's version declares.
        own = used.access or (ACCESS_READ if used.ok else want.access)
        # The schedule's approval never raises the level in force.
        level = own if approved is None else uses.lower_level(own, approved)
        note = (level_note(consumer, declared=want.access, own=own, approved=approved)
                if used.ok and level == ACCESS_READ else "")
        if note:
            notes.append((want.name, note))
            if not schedule_id and uses.is_workspace_code(consumer):
                raisable.append(want.entry)
        rows.append({**row, "access": level, "value": used.value if used.ok else "", "level_note": note,
                     "expires_at": used.expires_at if used.ok else None})
        lines.append(_line(part, level, used.state, consumer, used.missing_scopes, reason=used.reason,
                           tenant_id=tenant_id))
        logger.info("workspace_entry_read", tenant_id=tenant_id, entry=want.entry, consumer=consumer,
                    state=used.state, access=level, principal_id=person, schedule_id=schedule_id, refresh=refresh)
    intercepts: Dict[str, Any] = {"authority": authority.certificate_pem, "credentials": rows,
                                  HOLD_KEY: hold_id or uuid.uuid4().hex}
    if refresh:
        intercepts[REFRESH_KEY] = True
    return HeldEntries(intercepts=intercepts, lines=tuple(lines), level_notes=tuple(notes), raisable=tuple(raisable),
                       schedule_id=schedule_id if waits else "", schedule_waits=tuple(waits))


def check_rejected(tenant_id: str, names: List[str]) -> List[str]:
    """Have each entry a host answered 401 to checked, as the call's person; the entries the check refused.

    A refused check marks the entry as needing reconnect, which the
    Lockbox and the next read answer. A check that cannot run is logged
    and changes nothing: the command's own answer already carries the 401.
    """
    from motet.core.security.lockbox import CHECK_REFUSED, get_lockbox
    from motet.core.utils.async_helpers import run_async_safe

    person, project, _motet = _identity()
    refused: List[str] = []
    parts = proxy_parts(tenant_id)
    for entry in dict.fromkeys(name for name in names if name in parts):
        if not person or not project:
            break
        try:
            checked = run_async_safe(get_lockbox().check(entry, tenant_id, project, person, min_interval_seconds=60))
        except Exception as exc:
            logger.warning("workspace_entry_check_failed", tenant_id=tenant_id, entry=entry, principal_id=person,
                           error=str(exc), error_type=type(exc).__name__, exc_info=True)
            continue
        if checked.outcome == CHECK_REFUSED:
            refused.append(entry)
        logger.info("workspace_entry_rejected", tenant_id=tenant_id, entry=entry, principal_id=person,
                    outcome=checked.outcome)
    return refused


__all__ = ["Granted", "HOLD_KEY", "HeldEntries", "HoldOrigin", "OPEN_PROXIED", "REFRESH_KEY", "STATE_READY",
           "STATE_UNKNOWN", "SkillEntryState", "accounts_needed", "acts_line", "check_rejected", "granted_entries",
           "held_entries", "in_a_fire", "level_note", "nobody_line", "reaches", "refresh_entries", "scheduled_line",
           "skill_entries", "skill_entry_states"]
