"""
Motet - Lockbox use records: what a person allowed to use each of their entries

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    Each thing that uses a person's lockbox entry asks once. A use record
    says the person allowed one consumer (an MCP server, ``mcp:{server}``,
    or a bundle, ``bundle:{bundle_id}``: a tools bundle's code or a skills
    bundle's scripts) to use one entry in
    one project. The agent's own code in a workspace is three more kinds
    of consumer: one chat's workspace (``conversation:{id}``), one of the
    person's own workspaces (``workspace:{id}``) and every chat of theirs
    in the project (``conversations``). A use by one of those carries an
    access level, ``read`` or ``write``, which the workspace's proxy
    enforces (``motet_sdk.entry_rules``); it starts at ``read``. The use
    for all the person's chats is ``read`` only (``access_of`` reads it so
    whatever its record says, and ``set_use`` refuses ``write`` for it): one
    chat is given ``write`` on its own use, which wins over it. A use by
    a skills bundle carries two levels: ``access``, what the person
    allowed, and ``asked``, what the bundle's installed version declared
    when the person answered. The level in force is the lower of what the
    installed version declares now and ``access`` (``level_in_force``);
    a version that declares more than ``asked`` asks the person again
    (``asks_again``). A version that declares less (``asks_less``) lowers
    ``asked`` when the person switches the use on, and a row shows the
    lower level from the start. A tools bundle's record carries neither. A schedule
    is a consumer too (``schedule:{schedule_id}``): the person approves
    one schedule to use the entry in its fires, where the agent's own
    code and a skill's scripts otherwise use no account. Its record
    carries a level and ``target``, the digest of what the schedule ran
    when the person approved it; ``schedule_use`` answers the level only
    for a fire of that same target, and ``approval_changed`` says a record
    was given for something else than what the schedule runs now, which
    a screen shows as needing approval again. Records live in the organization's
    Valkey, beside the index of connections that need reconnecting:
    ``{tenant}:lockbox:uses``, a hash with one field per entry, project,
    person and consumer and, as its value, ``allowed``, ``on`` and
    ``since``.

    A use of an organization's own service (an ``org_`` id) also carries
    ``service_generation`` and ``service_revision``, the definition the
    person allowed it at; one given at any other is no consent for where
    the service sends the credential now (the Lockbox judges it, and
    ``schedule_use`` answers None). Only an answer (``answer``, or the
    first allowance of a use) takes the definition's stamp; a switch keeps
    the one the record has. ``forget_entry`` deletes every record of an
    entry, for a service that is gone.

    A use is allowed project by project: allowing a tool in one project
    says nothing about another. A record that is switched off (``on``
    false) is kept, so the lockbox can show the tool with its switch.

Dependencies:
    - motet.core.distributed.redis_manager: the portal-aware client
    - motet.core.distributed.tenant_keys: the organization's key

Usage:
    from motet.core.security import lockbox_uses as uses

    uses.set_use("acme", "github", "research", "ada", "mcp:github", on=True)
    uses.allowed("acme", "github", "research", "ada", "mcp:github")    # True
    uses.record("acme", "github", "research", "ada", "mcp:github")     # {"allowed", "on", "since"} or None
    uses.uses_of("acme", "github", "ada")   # [{"consumer", "project_id", "allowed", "on", "since"}]
    uses.bundle_consumer("crm-tools")       # "bundle:crm-tools"; consumer_bundle(...) reads the bundle back
    uses.set_use("acme", "github", "research", "ada", "conversation:c1", access="write")   # the agent's own code
    uses.workspace_use("acme", "github", "research", "ada", conversation_id="c1")   # {"consumer", "access"} or None
    uses.set_use("acme", "github", "research", "ada", "bundle:gh-skills", access="read", asked="write")
    uses.level_in_force(uses.record("acme", "github", "research", "ada", "bundle:gh-skills"), "write")   # "read"
    uses.forget_consumers("acme", ["conversation:c1"])       # a deleted chat's uses, everyone's
    uses.set_use("acme", "github", "research", "ada", "schedule:s1", access="read", target="9f2c")   # one schedule
    uses.schedule_use("acme", "github", "research", "ada", "s1", "9f2c")             # "read"; None for another target
    uses.approval_changed(uses.record("acme", "github", "research", "ada", "schedule:s1"), "77aa")   # True
    uses.forget("acme", "github", "ada", projects=["research"])

Notes:
    - Valkey only. A lost record means the person is asked again, never
      that something acts without consent: ``allowed`` answers False for a
      record that is absent, switched off or unreadable.
    - Reads and writes raise when Valkey cannot be reached, so a caller
      never tells a person a use was allowed when it was not stored, and
      never treats an outage as an answer.
    - The API writes records, for the person who allows the use. Nothing
      that runs a tool writes one.
    - A record names the project the tool runs in, never
      ``lockbox.ALL_PROJECTS``: an entry that serves every project is still
      allowed one project at a time.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Iterable, List, Mapping, Optional

import structlog
from motet_sdk.entry_rules import ACCESS_LEVELS, ACCESS_READ, ACCESS_WRITE

from motet.core.distributed.tenant_keys import normalize_tenant_id, tenant_key

from . import lockbox_services as _services

logger = structlog.get_logger(__name__)

LOGICAL_KEY = "lockbox:uses"
CLIENT_ID = "lockbox_uses"
#: The separator of the parts of a Lockbox store's field (uses, shares): no part may hold it.
FIELD_SEP = "\x1f"
_SEP = FIELD_SEP
#: The project a record names when its caller names none.
DEFAULT_PROJECT = "default"

#: A consumer that is an MCP server: ``mcp:{server_id}``.
MCP_CONSUMER_PREFIX = "mcp:"


def mcp_consumer(server_id: str) -> str:
    """The consumer id of an MCP server."""
    return f"{MCP_CONSUMER_PREFIX}{(server_id or '').strip()}"


#: A consumer that is a bundle, ``bundle:{bundle_id}``: a tools bundle's code, or a skills bundle's scripts.
BUNDLE_CONSUMER_PREFIX = "bundle:"


def bundle_consumer(bundle_id: str) -> str:
    """The consumer id of a bundle: a tools bundle's code, or a skills bundle's scripts."""
    return f"{BUNDLE_CONSUMER_PREFIX}{(bundle_id or '').strip().lower()}"


def consumer_bundle(consumer: str) -> str:
    """The bundle a consumer id names; "" for any other consumer."""
    text = (consumer or "").strip()
    return text[len(BUNDLE_CONSUMER_PREFIX):] if text.startswith(BUNDLE_CONSUMER_PREFIX) else ""


#: The agent's own code in one chat's own workspace: ``conversation:{conversation_id}``.
CONVERSATION_CONSUMER_PREFIX = "conversation:"
#: The agent's own code in one of the person's own workspaces: ``workspace:{workspace_id}``.
WORKSPACE_CONSUMER_PREFIX = "workspace:"
#: The agent's own code in every chat of the person's in the project: the default one chat's own use overrides.
ALL_CONVERSATIONS_CONSUMER = "conversations"


def conversation_consumer(conversation_id: str) -> str:
    """The consumer id of the agent's own code in one chat's own workspace."""
    return f"{CONVERSATION_CONSUMER_PREFIX}{(conversation_id or '').strip()}"


def workspace_consumer(workspace_id: str) -> str:
    """The consumer id of the agent's own code in one of the person's own workspaces."""
    return f"{WORKSPACE_CONSUMER_PREFIX}{(workspace_id or '').strip()}"


def consumer_conversation(consumer: str) -> str:
    """The conversation a consumer id names; "" for any other consumer."""
    text = (consumer or "").strip()
    return text[len(CONVERSATION_CONSUMER_PREFIX):] if text.startswith(CONVERSATION_CONSUMER_PREFIX) else ""


def consumer_workspace(consumer: str) -> str:
    """The person's own workspace a consumer id names; "" for any other consumer."""
    text = (consumer or "").strip()
    return text[len(WORKSPACE_CONSUMER_PREFIX):] if text.startswith(WORKSPACE_CONSUMER_PREFIX) else ""


#: A schedule the person approved to use the entry in its fires: ``schedule:{schedule_id}``.
SCHEDULE_CONSUMER_PREFIX = "schedule:"


def schedule_consumer(schedule_id: str) -> str:
    """The consumer id of one schedule's fires."""
    return f"{SCHEDULE_CONSUMER_PREFIX}{(schedule_id or '').strip()}"


def consumer_schedule(consumer: str) -> str:
    """The schedule a consumer id names; "" for any other consumer."""
    text = (consumer or "").strip()
    return text[len(SCHEDULE_CONSUMER_PREFIX):] if text.startswith(SCHEDULE_CONSUMER_PREFIX) else ""


def is_workspace_code(consumer: str) -> bool:
    """Whether a consumer is the agent's own code in a workspace: one chat, one own workspace, or all chats."""
    text = (consumer or "").strip()
    return text == ALL_CONVERSATIONS_CONSUMER or bool(consumer_conversation(text) or consumer_workspace(text))


def code_consumer(*, conversation_id: str = "", workspace_id: str = "") -> str:
    """The consumer id of the agent's own code in one conversation workspace.

    One of the person's own workspaces attached to the chat is its own
    consumer, whatever chat it is used from; a chat's own workspace is the
    chat's.
    """
    return workspace_consumer(workspace_id) if (workspace_id or "").strip() else conversation_consumer(conversation_id)


def code_place(consumer: str) -> str:
    """What the screens and the agent call where a use of the agent's own code holds: "this workspace" for one of
    the person's own workspaces, "this chat" for a chat's."""
    return "this workspace" if consumer_workspace(consumer) else "this chat"


def level_words(access: str) -> str:
    """An access level in words: "read only" or "read and write"."""
    return "read and write" if access == ACCESS_WRITE else "read only"


def _key(tenant_id: str) -> str:
    return tenant_key(tenant_id, LOGICAL_KEY)


def _field(entry: str, project_id: Optional[str], principal_id: str, consumer: str) -> str:
    return _SEP.join((entry, project_id or DEFAULT_PROJECT, principal_id, consumer))


def store_client(redis: Optional[Any], client_id: str = CLIENT_ID) -> Any:
    """The client a Lockbox record store (uses, shares) reads and writes with: ``redis`` when given, else the
    portal-aware client for the organization's Valkey."""
    if redis is not None:
        return redis
    from motet.core.distributed.redis_manager import get_portal_redis_client

    return get_portal_redis_client(client_id)


def _client(redis: Optional[Any]) -> Any:
    return store_client(redis)


def _named(tenant_id: Optional[str], entry: str, principal_id: Optional[str], consumer: str = "x") -> str:
    """The normalized tenant; ``ValueError`` when the record's name is incomplete."""
    tenant = normalize_tenant_id(tenant_id)
    for value, what in ((tenant, "tenant_id"), (entry, "entry"), (principal_id, "principal_id"), (consumer, "consumer")):
        text = value or ""
        if not text.strip():
            raise ValueError(f"{what} is required for a use record")
        if _SEP in text:
            raise ValueError(f"{what} is not a valid part of a use record")
    return tenant


def decode_record(raw: Any) -> Dict[str, Any]:
    """A Lockbox store's JSON record (a use, a share); {} for one that does not parse: there, never consent."""
    from motet.core.utils.redis_decode import redis_text

    try:
        meta = json.loads(redis_text(raw))
    except (TypeError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


_decode = decode_record


def access_of(record: Optional[Dict[str, Any]], consumer: str = "") -> str:
    """The access level a use record carries: ``write`` only when it says so, ``read`` for anything else.

    The use for all the person's chats (``conversations``) is ``read``
    whatever its record says: one chat is given ``write`` on its own.
    """
    if consumer == ALL_CONVERSATIONS_CONSUMER:
        return ACCESS_READ
    return ACCESS_WRITE if (record or {}).get("access") == ACCESS_WRITE else ACCESS_READ


#: Why an ``auth_required`` answer asks for a use by the agent's own code at ``write``: a command was refused for
#: its level (the proxy's refusal reason). Only the person's click on the card it raises gives that level.
REASON_ACCESS_LEVEL = "access_level"

#: Why the use for all a person's chats cannot be raised: one chat is given ``write`` on its own. The second sentence
#: is the Lockbox's too (``ALL_CHATS_READ_ONLY`` in the web package, held equal by ``lockboxRules.json``).
ALL_CHATS_ONE_CHAT_WORDS = ("One chat is given read and write on its own, from its Workspace view or when the agent "
                            "asks there.")
ALL_CHATS_READ_ONLY_WORDS = f"The use for all your chats is read only. {ALL_CHATS_ONE_CHAT_WORDS}"


def set_use(tenant_id: Optional[str], entry: str, project_id: Optional[str], principal_id: Optional[str],
            consumer: str, *, on: bool = True, access: Optional[str] = None, asked: Optional[str] = None,
            target: Optional[str] = None, by: str = "", answer: bool = False,
            stamp: Optional[Any] = None, redis: Optional[Any] = None) -> Dict[str, Any]:
    """The person allows ``consumer`` to use ``entry`` in one project, or switches that use on or off.

    ``since`` is when the use was first allowed and is kept across
    switches. ``access`` sets the use's access level (``read`` or
    ``write``); left out, the record keeps the level it has, so switching
    a use on or off never changes what it may do. A workspace's use
    carries a level (``is_workspace_code``), and a new one starts at
    ``read``. A skills bundle's use carries ``access`` and ``asked``, the
    level its installed version declared when the person answered; the
    caller names both when the person answers, and a switch keeps both.
    A bundle's record that was never given ``asked`` carries no level (a
    tools bundle's), whatever ``access`` says. A schedule's use carries a
    level, which starts at ``read``, and ``target``, the digest of what
    the schedule ran when the person approved it; a switch keeps both,
    and only a call that names ``target`` changes what is approved.
    ``by`` names who answered, when it is not the record's principal (an
    admin, for the organization's own use); left out, a record keeps the
    one it has.

    A use of an organization's own service keeps the definition it was
    given at (``service_generation``, ``service_revision``). A switch is
    not an answer, so a record that exists keeps its stamp, on or off:
    switching never approves a definition the organization changed since,
    and switching off never reads the definition. A call that is an answer
    (``answer``: the person, or for the organization's own use its admin,
    allows the use for the definition it has now) and the first allowance
    of a use (a new record switched on) take the definition's stamp now; a
    new record switched off takes it when it can be read. Returns the
    stored record. ``stamp`` (a ``ServiceStamp``) is an answer given for a
    definition the caller already checked is the one now: a sign-in's own
    callback, whose state started at it. Raises ``ValueError`` for a level that is not one, for
    an answer about an organization's id with no definition that can be
    read, and when the record cannot be stored.
    """
    tenant = _named(tenant_id, entry, principal_id, consumer)
    for level in (access, asked):
        if level is not None and level not in ACCESS_LEVELS:
            raise ValueError(f"access is one of {', '.join(ACCESS_LEVELS)}")
    if consumer == ALL_CONVERSATIONS_CONSUMER and access == ACCESS_WRITE:
        raise ValueError(ALL_CHATS_READ_ONLY_WORDS)
    client = _client(redis)
    field = _field(entry, project_id, str(principal_id), consumer)
    existing = _decode(client.hget(_key(tenant), field))
    record: Dict[str, Any] = {"allowed": True, "on": bool(on), "since": float(existing.get("since") or time.time())}
    if is_workspace_code(consumer) or consumer_schedule(consumer):
        record["access"] = access_of({"access": access}, consumer) if access else access_of(existing, consumer)
        if consumer_schedule(consumer):
            record["target"] = (target or "").strip() or str(existing.get("target") or "")
    elif consumer_bundle(consumer) and (asked or existing.get("asked")) in ACCESS_LEVELS:
        # A skills bundle's: both levels, the ones given or the ones it has.
        record["asked"] = asked or existing["asked"]
        level = access or existing.get("access")
        if level in ACCESS_LEVELS:
            record["access"] = level
    answered_by = (by or "").strip() or str(existing.get("by") or "")
    if answered_by:
        record["by"] = answered_by
    # An organization's own service: an answer is for the definition it has now; a switch keeps what was answered.
    if stamp is not None:
        if stamp != _services.PLATFORM_STAMP:
            record.update(stamp.fields())
    elif answer or (not existing and on):
        record.update(_service_stamp(tenant, entry, client))
    elif existing:
        record.update(given_stamp(existing))
    else:
        try:
            record.update(_service_stamp(tenant, entry, client))
        except ValueError as exc:
            # A new use switched off allows nothing, so it needs no definition to hold it to.
            logger.info("lockbox_use_off_unstamped", tenant_id=tenant, entry=entry, consumer=consumer,
                        reason=str(exc))
    client.hset(_key(tenant), field, json.dumps(record))
    logger.info("lockbox_use_set", tenant_id=tenant, entry=entry, project_id=project_id or DEFAULT_PROJECT,
                principal_id=principal_id, consumer=consumer, on=bool(on), access=record.get("access", ""),
                asked=record.get("asked", ""))
    return record


#: The fields of a use record that keep the definition of an organization's service it was given at.
USE_REVISION_FIELD = _services.USE_REVISION_FIELD
USE_GENERATION_FIELD = _services.USE_GENERATION_FIELD


def _service_stamp(tenant: str, entry: str, client: Any) -> Dict[str, Any]:
    """The stamp a use given now carries: the organization's definition's generation and revision, {} for a
    platform service. ``ValueError`` for an organization's id with no definition that can be read: nothing is
    allowed for a service that is not there."""
    from motet.core.security.lockbox_services import PLATFORM_STAMP, current_stamp

    found = current_stamp(entry, tenant, redis=client)
    if found is None:
        raise ValueError(f"{entry} is not one of the organization's services")
    return {} if found == PLATFORM_STAMP else found.fields()


def given_stamp(found: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The stamp a use record carries, as stored ({} when it names none)."""
    return {name: (found or {})[name] for name in _services.STAMP_FIELDS if name in (found or {})}


def _rank(level: Any) -> int:
    """Where a level stands, narrowest first; -1 for anything that is not a level."""
    return ACCESS_LEVELS.index(level) if level in ACCESS_LEVELS else -1


def above(level: Any, other: Any) -> bool:
    """Whether ``level`` admits more than ``other``: ``write`` is above ``read``. Something that is not a level
    is above nothing."""
    return _rank(level) > _rank(other) and _rank(level) >= 0


def in_use(found: Optional[Mapping[str, Any]]) -> bool:
    """Whether a use record is in force as a record: allowed and switched on. What it is held to besides (its level,
    the definition it was given at, a schedule's target) each reader judges."""
    if not found:
        return False
    return found.get("allowed") is True and found.get("on") is True


def asks_again(found: Optional[Dict[str, Any]], declared: str) -> bool:
    """Whether a skills bundle whose installed version declares ``declared`` asks the person again: the version
    declares more than the level the bundle declared when the person answered (``asked``).

    A record with no ``asked`` was never answered for a level, so any
    declared level is above it. A person who held the bundle to ``read``
    against a declared ``write`` answered ``write`` and is not asked again.
    """
    return above(declared, (found or {}).get("asked"))


def asks_less(found: Optional[Dict[str, Any]], declared: str) -> bool:
    """Whether a skills bundle's installed version declares less than the record's ``asked``: what the bundle asks
    for is then ``declared``. A level that is not one says nothing."""
    return _rank(declared) >= 0 and above((found or {}).get("asked"), declared)


def level_in_force(found: Optional[Dict[str, Any]], declared: str) -> Optional[str]:
    """The level at which a skills bundle may use an entry: the lower of what its installed version declares and
    what the person allowed. None when it may not: no record, one not allowed or switched off, a level that is
    not one, or a version that asks the person again (``asks_again``)."""
    if not in_use(found) or _rank(declared) < 0 or asks_again(found, declared):
        return None
    allowed_at = _rank((found or {}).get("access"))
    return ACCESS_LEVELS[min(_rank(declared), allowed_at)] if allowed_at >= 0 else None


def lower_level(level: Any, other: Any) -> str:
    """The narrower of two access levels; ``read`` when either is not a level."""
    return ACCESS_LEVELS[max(0, min(_rank(level), _rank(other)))]


def approval_changed(found: Optional[Dict[str, Any]], target: str) -> bool:
    """Whether a schedule's use record approves something else than ``target``, what the schedule runs now.

    True for a record the person allowed, switched on or off, whose
    ``target`` is not this one: the approval was given for what the
    schedule ran then and holds for nothing it runs now. False with no
    record or one never allowed, where there is no approval to have
    changed.
    """
    if not found or found.get("allowed") is not True:
        return False
    return str(found.get("target") or "") != (target or "").strip()


def schedule_use(tenant_id: Optional[str], entry: str, project_id: Optional[str], principal_id: Optional[str],
                 schedule_id: str, target: str, *, redis: Optional[Any] = None) -> Optional[str]:
    """The level at which the person approved one schedule to use ``entry`` in its fires, or None.

    None when the schedule has no record, the record is not allowed or is
    switched off, or it was given for another target than the one this
    fire runs (``target``, the digest in the fire's mark): an approval
    holds only for what the schedule ran when the person gave it. A fire
    whose mark names no target is approved by nothing.
    """
    if not (schedule_id or "").strip() or not (target or "").strip():
        return None
    found = record(tenant_id, entry, project_id, principal_id, schedule_consumer(schedule_id), redis=redis)
    if not in_use(found) or approval_changed(found, target):
        return None
    from motet.core.security.lockbox_services import changed_since, current_stamp, is_organization_id

    if is_organization_id(entry):
        if changed_since(found, current_stamp(entry, tenant_id, redis=_client(redis))):
            # Approved for where the organization's service sent the credential then, or for a service that is
            # gone: not for where it sends it now.
            return None
    return access_of(found)


def record(tenant_id: Optional[str], entry: str, project_id: Optional[str], principal_id: Optional[str],
           consumer: str, *, redis: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    """The stored record for one use, or None when there is none. An unreadable record is ``{}``: there, not consent."""
    tenant = _named(tenant_id, entry, principal_id, consumer)
    raw = _client(redis).hget(_key(tenant), _field(entry, project_id, str(principal_id), consumer))
    return None if raw is None else _decode(raw)


def allowed(tenant_id: Optional[str], entry: str, project_id: Optional[str], principal_id: Optional[str],
            consumer: str, *, redis: Optional[Any] = None) -> bool:
    """Whether the person allowed ``consumer`` to use ``entry`` in this project and the use is switched on."""
    return in_use(record(tenant_id, entry, project_id, principal_id, consumer, redis=redis))


def uses_of(tenant_id: Optional[str], entry: str, principal_id: Optional[str], *,
            redis: Optional[Any] = None) -> List[Dict[str, Any]]:
    """The person's use records for one entry, in every project: oldest first.

    A schedule's record also carries ``target``, the digest it was
    approved for, so a reader that knows what the schedule runs now can
    tell an approval that no longer holds (``approval_changed``).
    """
    from motet.core.utils.redis_decode import redis_text

    tenant = _named(tenant_id, entry, principal_id)
    found: List[Dict[str, Any]] = []
    for field, value in (_client(redis).hgetall(_key(tenant)) or {}).items():
        parts = redis_text(field).split(_SEP)
        if len(parts) != 4 or parts[0] != entry or parts[2] != principal_id:
            continue
        record = _decode(value)
        found.append({"consumer": parts[3], "project_id": parts[1], "allowed": record.get("allowed") is True,
                      "on": record.get("on") is True, "since": float(record.get("since") or 0),
                      **({"by": str(record["by"])} if record.get("by") else {}),
                      **({"access": access_of(record, parts[3])}
                         if is_workspace_code(parts[3]) or consumer_schedule(parts[3])
                         else _bundle_levels(parts[3], record)),
                      **({"target": str(record.get("target") or "")} if consumer_schedule(parts[3]) else {}),
                      **given_stamp(record)})
    return sorted(found, key=lambda use: (use["since"], use["project_id"], use["consumer"]))


def _bundle_levels(consumer: str, found: Dict[str, Any]) -> Dict[str, str]:
    """The two levels a skills bundle's use record carries, as stored; {} for any other record."""
    if not consumer_bundle(consumer):
        return {}
    return {name: found[name] for name in ("access", "asked") if found.get(name) in ACCESS_LEVELS}


def workspace_use(tenant_id: Optional[str], entry: str, project_id: Optional[str], principal_id: Optional[str], *,
                  conversation_id: str = "", workspace_id: str = "",
                  redis: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    """The use that lets the agent's own code in one workspace use ``entry``, or None when none does.

    ``{"consumer", "access"}``. For one of the person's own workspaces
    (``workspace_id``) it is that workspace's own use and nothing else:
    the grant is on the workspace, in every chat it is attached to. For a
    chat's own workspace it is the chat's use when the chat has a record,
    switched on or off (a chat switched off stays off under the default),
    else the default for all the person's chats in the project.
    """
    def held(consumer: str) -> Optional[Dict[str, Any]]:
        return record(tenant_id, entry, project_id, principal_id, consumer, redis=redis)

    if (workspace_id or "").strip():
        consumer = workspace_consumer(workspace_id)
        return _grant(consumer, held(consumer))
    if not (conversation_id or "").strip():
        return None
    own = conversation_consumer(conversation_id)
    chat = held(own)
    if chat is not None:
        return _grant(own, chat)  # the chat's own record decides, off included
    return _grant(ALL_CONVERSATIONS_CONSUMER, held(ALL_CONVERSATIONS_CONSUMER))


def _grant(consumer: str, found: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """What a use record gives the agent's own code: ``{"consumer", "access"}``, or None for a record that is
    missing, not allowed or switched off."""
    if not in_use(found):
        return None
    return {"consumer": consumer, "access": access_of(found, consumer), **given_stamp(found)}


def code_access(tenant_id: Optional[str], entry: str, project_id: Optional[str], principal_id: Optional[str],
                consumer: str, *, redis: Optional[Any] = None) -> Optional[str]:
    """The access level at which the agent's own code named by ``consumer`` may use ``entry``, or None.

    A chat and one of the person's own workspaces are answered by
    ``workspace_use``; the default for all the person's chats by its own
    record.
    """
    use = code_grant(tenant_id, entry, project_id, principal_id, consumer, redis=redis)
    return use["access"] if use else None


def code_grant(tenant_id: Optional[str], entry: str, project_id: Optional[str], principal_id: Optional[str],
               consumer: str, *, redis: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    """The use that lets the agent's own code named by ``consumer`` use ``entry``: ``{"consumer", "access",
    "service_generation", "service_revision"}`` (the stamp, when it has one), or None. ``code_access`` answers its level."""
    if consumer == ALL_CONVERSATIONS_CONSUMER:
        return _grant(consumer, record(tenant_id, entry, project_id, principal_id, consumer, redis=redis))
    return workspace_use(tenant_id, entry, project_id, principal_id, redis=redis,
                         conversation_id=consumer_conversation(consumer), workspace_id=consumer_workspace(consumer))


def forget_consumers(tenant_id: Optional[str], consumers: Iterable[str], *, redis: Optional[Any] = None) -> int:
    """Delete every use record of consumers that are gone, whoever allowed them, whatever the entry and project.

    For deleted chats (``conversation:{id}``), a deleted workspace of a
    person's own (``workspace:{id}``) and a deleted schedule
    (``schedule:{id}``): their ids are never used again, so
    a record naming one serves nothing. Returns how many were deleted.
    Raises when Valkey cannot be reached.
    """
    from motet.core.utils.redis_decode import redis_text

    tenant = normalize_tenant_id(tenant_id)
    gone = {str(c).strip() for c in consumers if str(c or "").strip()}
    if not tenant:
        raise ValueError("tenant_id is required to forget use records")
    if not gone:
        return 0
    client = _client(redis)
    doomed = []
    for field in (client.hgetall(_key(tenant)) or {}):
        parts = redis_text(field).split(_SEP)
        if len(parts) == 4 and parts[3] in gone:
            doomed.append(redis_text(field))
    if doomed:
        client.hdel(_key(tenant), *doomed)
        logger.info("lockbox_consumer_uses_forgotten", tenant_id=tenant, consumers=len(gone), count=len(doomed))
    return len(doomed)


def forget_principal_consumer(tenant_id: Optional[str], principal_id: str, consumer: str, *,
                              redis: Optional[Any] = None) -> int:
    """Delete one principal's use records for ``consumer``, whatever the entry and project: the organization's own
    (``_org``) for a server that is uninstalled, so a later install of a server of that name is asked again.
    Returns how many were deleted. Raises when Valkey cannot be reached."""
    from motet.core.utils.redis_decode import redis_text

    tenant = _named(tenant_id, "x", principal_id, consumer)
    client = _client(redis)
    doomed: List[str] = []
    for field in (client.hgetall(_key(tenant)) or {}):
        parts = redis_text(field).split(_SEP)
        if len(parts) == 4 and parts[2] == principal_id and parts[3] == consumer:
            doomed.append(redis_text(field))
    if doomed:
        client.hdel(_key(tenant), *doomed)
        logger.info("lockbox_principal_consumer_uses_forgotten", tenant_id=tenant, principal_id=principal_id,
                    consumer=consumer, count=len(doomed))
    return len(doomed)


def forget_entry(tenant_id: Optional[str], entry: str, *, redis: Optional[Any] = None) -> int:
    """Delete every use record of ``entry``, whoever gave it, in every project: for a service that is gone (an
    organization's own one its admin removed). Returns how many were deleted. Raises when Valkey cannot be
    reached."""
    from motet.core.utils.redis_decode import redis_text

    tenant = normalize_tenant_id(tenant_id)
    if not tenant or not (entry or "").strip():
        raise ValueError("tenant_id and entry are required to forget an entry's uses")
    client = _client(redis)
    doomed = [redis_text(field) for field in (client.hgetall(_key(tenant)) or {})
              if redis_text(field).split(_SEP)[0] == entry]
    if doomed:
        client.hdel(_key(tenant), *doomed)
        logger.info("lockbox_entry_uses_forgotten", tenant_id=tenant, entry=entry, count=len(doomed))
    return len(doomed)


def forget(tenant_id: Optional[str], entry: str, principal_id: Optional[str], *,
           projects: Optional[Iterable[str]] = None, consumer: Optional[str] = None,
           redis: Optional[Any] = None) -> int:
    """Delete the person's use records for one entry: every one, or those of ``projects`` and ``consumer``.

    Returns how many were deleted. Raises when Valkey cannot be reached.
    """
    from motet.core.utils.redis_decode import redis_text

    tenant = _named(tenant_id, entry, principal_id)
    wanted = None if projects is None else {p or DEFAULT_PROJECT for p in projects}
    client = _client(redis)
    doomed: List[str] = []
    for field in (client.hgetall(_key(tenant)) or {}):
        parts = redis_text(field).split(_SEP)
        if len(parts) != 4 or parts[0] != entry or parts[2] != principal_id:
            continue
        if wanted is not None and parts[1] not in wanted:
            continue
        if consumer is not None and parts[3] != consumer:
            continue
        doomed.append(redis_text(field))
    if doomed:
        client.hdel(_key(tenant), *doomed)
        logger.info("lockbox_uses_forgotten", tenant_id=tenant, entry=entry, principal_id=principal_id,
                    count=len(doomed))
    return len(doomed)


__all__ = [
    "ACCESS_LEVELS", "ACCESS_READ", "ACCESS_WRITE", "ALL_CHATS_ONE_CHAT_WORDS", "ALL_CHATS_READ_ONLY_WORDS", "ALL_CONVERSATIONS_CONSUMER",
    "BUNDLE_CONSUMER_PREFIX", "CONVERSATION_CONSUMER_PREFIX", "DEFAULT_PROJECT", "LOGICAL_KEY",
    "MCP_CONSUMER_PREFIX", "REASON_ACCESS_LEVEL", "USE_GENERATION_FIELD", "USE_REVISION_FIELD", "code_grant", "decode_record", "FIELD_SEP", "given_stamp", "store_client",
    "SCHEDULE_CONSUMER_PREFIX", "WORKSPACE_CONSUMER_PREFIX", "above", "access_of", "allowed", "approval_changed",
    "asks_again", "bundle_consumer", "code_access", "code_consumer", "code_place", "consumer_bundle", "consumer_conversation",
    "consumer_schedule", "consumer_workspace", "conversation_consumer", "forget", "forget_consumers", "forget_entry", "forget_principal_consumer",
    "in_use", "is_workspace_code", "level_in_force", "level_words", "lower_level", "mcp_consumer", "record",
    "schedule_consumer", "schedule_use", "set_use", "uses_of", "workspace_consumer", "workspace_use",
]
