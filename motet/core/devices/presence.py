"""
Motet - Device presence: which of a person's devices are connected, and what they offer

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    A device tool is shown to the model only when the person the turn runs
    for has a connected device that offers it. Two records answer that,
    both in the tenant's keys:

    - ``{T}:devices:online:{principal}``: a sorted set of the person's
      device ids, scored by when a relay last saw each. The relay adds a
      device when it connects, refreshes every connected device each ping
      round and removes it when it goes; an entry older than
      ``ONLINE_FRESH_SECONDS`` is ignored, so a relay that died leaves
      nothing visible for long.
    - ``{T}:devices:offers:{device_id}``: what a device said at its last
      ``describe``, written by the tenant's device broker
      (``write_described``): the device tools it offers, how it runs
      commands (``shell``: sandboxed, escalation, its own deny list) and
      when it linked.
    - ``{T}:devices:refused:{device_id}``: why the broker refused the
      device's last link (its ``device_v1`` interface version is not the
      broker's). ``write_refusal`` also empties its offers, so no turn shows
      a tool it cannot run; its next ``describe`` clears it.
    - ``{T}:devices:last:{conversation_id}``: the device a conversation's
      last device call ran on (``note_used``, by the broker; kept
      ``LAST_USED_TTL_SECONDS``).

    ``choose_device`` is the one order a device call's device is picked in
    (the device it names, else the conversation's last, else the newest
    linked), used by the broker over its links and by a turn over this
    record (``motet.core.devices.shell_policy.for_call``), so a turn holds
    a command to the rules of the device that will run it.

    ``online_devices`` reads the first (the broker waits for one of them
    to link after it wakes); ``online_in_tenant`` reads it for every person
    of an organization (Manage lists them under its device broker seat); ``visible_device_tools`` is their union for one person: the tools of
    the person's online devices, or every device tool for an online device
    the broker has not described yet (the broker is parked; a call wakes
    it and the device answers for itself). ``drop_unoffered`` takes device
    tools the person cannot use out of a list of tool names or schemas;
    ``drop_unoffered_for`` does it for the person a command context runs
    for. ``note_unoffered`` is the same for search results: the first
    device tool taken out stays as its name and a note (no description or
    schema) that says no device is connected and how the person connects
    one, or that their device does not share it, so the model can tell
    the person instead of saying no such tool exists.

Dependencies:
    - motet.core.distributed.redis_manager: the Valkey client
    - motet.core.distributed.tenant_keys: tenant key prefixes
    - motet_sdk.link.device: the device tools' leaves and names

Usage:
    await asyncio.to_thread(mark_online, identities, True)       # relay
    write_described("acme", "dev_1", ["device_file_read", "device_shell"], shell={...}, linked_at=time.time())
    write_refusal("acme", "dev_1", "its motet-device 0.4 speaks device interface 2 ...")   # broker, at a refused ready
    names = drop_unoffered(names, tenant_id="acme", principal_id="alice")  # a turn's tool list
    schemas = drop_unoffered_for(motet, schemas, name_of=tool_schema_name)  # the context's person
    results = note_unoffered(results, tenant_id="acme", principal_id="alice")  # core.tools_search

Notes:
    - The relay's ping interval must stay well under
      ``ONLINE_FRESH_SECONDS`` (its default, 30 s, is a quarter of it).
    - Revoking a device (``DeviceRegistry.revoke``) deletes its offers and
      refusal and takes it out of its owner's online set.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple, TypeVar

import structlog

from motet.core.utils.redis_decode import redis_text

from motet_sdk.link.device import DEVICE_TOOL_NAMES, device_tool_name

logger = structlog.get_logger(__name__)

ONLINE_FRESH_SECONDS = 120.0

#: What a search result says in place of a device tool when the person has no device connected.
NOT_CONNECTED_NOTE = (
    "This tool acts on the person's own computer, and no device of theirs is connected, so it cannot run. "
    "If that is what they want, tell them they can connect their computer with one command of the Motet command "
    "line, `motet device connect` (it asks what to share; or pass --share <folder>, --exec, --clipboard or "
    "--processes for what agents may use)."
)
#: The same when a device is connected and does not share what the tool needs.
NOT_SHARED_NOTE = (
    "This tool acts on the person's own computer, and their connected device does not share what it needs, so it "
    "cannot run. If that is what they want, tell them they can turn it on with `motet device configure` "
    "(--share <folder>, --exec, --clipboard or --processes); the running device restarts with the change."
)
LAST_USED_TTL_SECONDS = 7 * 24 * 3600
_T = TypeVar("_T")


@dataclass(frozen=True)
class Described:
    """What a device said at its last ``describe``: its tools (leaf names), how it runs commands, when it linked."""

    device_id: str
    tools: Tuple[str, ...] = ()
    shell: Dict[str, Any] = field(default_factory=dict)
    linked_at: float = 0.0



def _client() -> Any:
    from motet.core.distributed.redis_manager import get_sync_redis_client

    return get_sync_redis_client("devices")


def online_key(tenant_id: str, principal_id: str) -> str:
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(tenant_id, f"devices:online:{principal_id}")


def offers_key(tenant_id: str, device_id: str) -> str:
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(tenant_id, f"devices:offers:{device_id}")


def last_key(tenant_id: str, conversation_id: str) -> str:
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(tenant_id, f"devices:last:{conversation_id}")


def refused_key(tenant_id: str, device_id: str) -> str:
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(tenant_id, f"devices:refused:{device_id}")


def mark_online(identities: Iterable[Any], online: bool, *, now: Optional[float] = None) -> None:
    """The relay: these devices are connected now (``online``), or have gone. Each has device_id, tenant_id, principal_id."""
    from motet.core.distributed.tenant_valkey_sleep import waking

    stamp = time.time() if now is None else now
    listed = list(identities)
    # Each device's tenant's use: those tenants' Valkeys wake, no other's.
    with waking(*{identity.tenant_id for identity in listed}):
        pipe = _client().pipeline(transaction=False)
        count = 0
        for identity in listed:
            key = online_key(identity.tenant_id, identity.principal_id)
            if online:
                pipe.zadd(key, {identity.device_id: stamp})
                pipe.zremrangebyscore(key, "-inf", stamp - ONLINE_FRESH_SECONDS)
            else:
                pipe.zrem(key, identity.device_id)
            count += 1
        if count:
            pipe.execute()


def write_described(tenant_id: str, device_id: str, tools: List[str], *, shell: Optional[Dict[str, Any]] = None,
                    linked_at: float = 0.0) -> None:
    """The broker: what ``device_id`` said at its last describe (leaf names, e.g. ``device_file_read``; ``shell``)."""
    pipe = _client().pipeline(transaction=True)
    pipe.set(offers_key(tenant_id, device_id),
             json.dumps({"tools": sorted(tools), "shell": dict(shell or {}), "linked_at": linked_at}))
    pipe.delete(refused_key(tenant_id, device_id))
    pipe.execute()


def described(tenant_id: str, device_ids: List[str]) -> Dict[str, Optional[Described]]:
    """What each of ``device_ids`` said at its last describe; None for one not described yet."""
    if not device_ids:
        return {}
    raw = _client().mget([offers_key(tenant_id, d) for d in device_ids])
    return {device_id: described_from(device_id, r) for device_id, r in zip(device_ids, raw)}


def described_from(device_id: str, raw: Any) -> Optional[Described]:
    """``device_id``'s offers record as read from Valkey; None when it has not been described."""
    if raw is None:
        return None
    record = json.loads(redis_text(raw))
    return Described(device_id=device_id, tools=tuple(record.get("tools") or ()),
                     shell=dict(record.get("shell") or {}), linked_at=float(record.get("linked_at") or 0))


def note_used(tenant_id: str, conversation_id: str, device_id: str) -> None:
    """The broker: ``conversation_id``'s last device call ran on ``device_id``."""
    _client().set(last_key(tenant_id, conversation_id), device_id, ex=LAST_USED_TTL_SECONDS)


def last_used(tenant_id: str, conversation_id: Optional[str]) -> Optional[str]:
    """The device ``conversation_id``'s last device call ran on, or None."""
    if not conversation_id:
        return None
    raw = _client().get(last_key(tenant_id, conversation_id))
    return redis_text(raw) if raw is not None else None


def choose_device(newest_first: Sequence[str], *, named: Optional[str], last: Optional[str]) -> Optional[str]:
    """The device a call runs on, of the person's devices that offer its tool (newest linked first): the one it
    names, else the conversation's last, else the newest; None when none can (a named one that is not there)."""
    if named:
        return named if named in newest_first else None
    if last and last in newest_first:
        return last
    return newest_first[0] if newest_first else None


def write_refusal(tenant_id: str, device_id: str, reason: str) -> None:
    """The broker: it refused ``device_id``'s link, and why; the device offers nothing until it links."""
    pipe = _client().pipeline(transaction=True)
    pipe.set(offers_key(tenant_id, device_id), json.dumps({"tools": []}))
    pipe.set(refused_key(tenant_id, device_id), reason)
    pipe.execute()


def refusals(tenant_id: str, device_ids: List[str]) -> Dict[str, str]:
    """Why the broker refused each of ``device_ids`` that it refused, by device id."""
    if not device_ids:
        return {}
    raw = _client().mget([refused_key(tenant_id, d) for d in device_ids])
    return {d: (r.decode() if isinstance(r, bytes) else str(r)) for d, r in zip(device_ids, raw) if r is not None}


def online_devices(tenant_id: str, principal_id: str, *, now: Optional[float] = None) -> List[str]:
    """The ids of the person's devices a relay holds now (seen within ``ONLINE_FRESH_SECONDS``)."""
    if not tenant_id or not principal_id:
        return []
    stamp = time.time() if now is None else now
    return [d.decode() if isinstance(d, bytes) else str(d) for d in
            _client().zrangebyscore(online_key(tenant_id, principal_id), stamp - ONLINE_FRESH_SECONDS, "+inf")]


def online_in_tenant(tenant_id: str, *, now: Optional[float] = None) -> Dict[str, List[str]]:
    """Every person's devices a relay holds now in ``tenant_id``, by principal (people with none left out)."""
    if not tenant_id:
        return {}
    stamp = time.time() if now is None else now
    client = _client()
    prefix = online_key(tenant_id, "")
    out: Dict[str, List[str]] = {}
    for key in client.scan_iter(match=f"{prefix}*", count=500):
        name = key.decode() if isinstance(key, bytes) else str(key)
        ids = [d.decode() if isinstance(d, bytes) else str(d)
               for d in client.zrangebyscore(name, stamp - ONLINE_FRESH_SECONDS, "+inf")]
        if ids:
            out[name[len(prefix):]] = sorted(ids)
    return out


def visible_device_tools(tenant_id: str, principal_id: str, *, now: Optional[float] = None) -> Set[str]:
    """The device tool names (``core.device_file_read`` ...) the person's connected devices offer; empty when none is connected."""
    device_ids = online_devices(tenant_id, principal_id, now=now)
    if not device_ids:
        return set()
    visible: Set[str] = set()
    for device in described(tenant_id, device_ids).values():
        if device is None:
            return set(DEVICE_TOOL_NAMES)  # not described yet: the device answers for itself
        visible.update(device_tool_name(leaf) for leaf in device.tools)
    return visible & DEVICE_TOOL_NAMES


def drop_unoffered(items: List[_T], *, tenant_id: Optional[str], principal_id: Optional[str],
                   name_of: Callable[[_T], str] = str) -> List[_T]:
    """``items`` without the device tools the person has no connected device for (other tools pass)."""
    if not any(name_of(item) in DEVICE_TOOL_NAMES for item in items):
        return items
    try:
        visible = visible_device_tools(tenant_id or "", principal_id or "")
    except Exception as exc:  # presence unread: show no device tool rather than ones that cannot run
        logger.warning("device_presence_read_failed", tenant_id=tenant_id, error=str(exc),
                       error_type=type(exc).__name__)
        visible = set()
    return [item for item in items if name_of(item) not in DEVICE_TOOL_NAMES or name_of(item) in visible]


def note_unoffered(items: List[Dict[str, Any]], *, tenant_id: Optional[str],
                   principal_id: Optional[str]) -> List[Dict[str, Any]]:
    """``items`` (search results with a ``name``) with the unoffered device tools cut to one note.

    The first device tool the person has no connected device for keeps its
    place as ``{"name", "unavailable": True, "note"}``, with its type and
    score; the others are dropped. When presence cannot be read every device
    tool is dropped and none is noted, as ``drop_unoffered`` does.
    """
    def name_of(item: Any) -> str:
        return str(item.get("name") or "") if isinstance(item, dict) else ""

    if not any(name_of(item) in DEVICE_TOOL_NAMES for item in items):
        return items
    try:
        visible = visible_device_tools(tenant_id or "", principal_id or "")
    except Exception as exc:  # presence unread: show no device tool rather than ones that cannot run
        logger.warning("device_presence_read_failed", tenant_id=tenant_id, error=str(exc),
                       error_type=type(exc).__name__)
        return [item for item in items if name_of(item) not in DEVICE_TOOL_NAMES]
    note = NOT_SHARED_NOTE if visible else NOT_CONNECTED_NOTE
    out: List[Dict[str, Any]] = []
    noted = False
    for item in items:
        name = name_of(item)
        if name not in DEVICE_TOOL_NAMES or name in visible:
            out.append(item)
        elif not noted:
            noted = True
            out.append({**{k: item[k] for k in ("type", "similarity_score") if k in item},
                        "name": name, "unavailable": True, "note": note})
    return out


def drop_unoffered_for(motet: Any, items: List[_T], *, name_of: Callable[[_T], str] = str) -> List[_T]:
    """``drop_unoffered`` for the person a command context (``motet``) runs for, in its organization."""
    return drop_unoffered(items, tenant_id=getattr(motet, "tenant_id", None),
                          principal_id=getattr(motet, "principal_id", None), name_of=name_of)


__all__ = ["Described", "LAST_USED_TTL_SECONDS", "NOT_CONNECTED_NOTE", "NOT_SHARED_NOTE", "ONLINE_FRESH_SECONDS", "choose_device", "described", "described_from", "drop_unoffered",
           "drop_unoffered_for", "last_key", "last_used", "mark_online", "note_used", "offers_key", "online_devices",
           "online_key", "refusals", "refused_key", "visible_device_tools", "write_described",
           "write_refusal"]
