"""
Motet - Valkey gateway: which plane a key belongs to

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    Every key the runtime uses has one home: the platform Valkey (seat
    placement, platform lanes, cross-tenant indexes, locators, the blank
    pool) or the Valkey of one tenant (everything that tenant's work
    touches). ``plane_of`` reads a key's home from the key-family
    inventory: a key whose first segment is a tenant id and whose rest is
    one of the inventory's tenant families is that tenant's; a key that
    matches one of its platform families is the platform's; anything else
    is unclassified and raises, so a new family cannot route by accident.
    Search indexes and pub/sub channels follow the same first-segment rule
    (``plane_of_index``, ``plane_of_channel``), and so does a SCAN
    pattern's literal prefix (``pattern_plane``).

    ``wire_planes`` reads one wire command line (the words a client sends)
    and says what it touches and on which planes: its keys (read with the
    command table), its search index, its channels, its SCAN pattern, no
    key at all, or every instance (``SCRIPT LOAD``, ``FT._LIST``). The
    routing client and the gateway both classify with it and apply their
    own policy to the answer.

Dependencies:
    - motet.core.valkey_gateway.inventory: FAMILIES, the one declaration of key families
    - motet.core.valkey_gateway.commands: CommandTable, the keys of a command line
    - motet.core.distributed.tenant_keys: tenant-id rules (reserved ids, the platform tenant)
    - motet.core.constants: the platform discovery index's name

Usage:
    from motet.core.valkey_gateway.planes import KEYED, PLATFORM, TENANT, plane_of, wire_planes

    plane_of("acme:mem:m1")                  # Plane(name="tenant", tenant_id="acme")
    plane_of("motet:seats:rec:core_1")       # Plane(name="platform", tenant_id="")
    plane_of_index("artifact_chunks:acme")   # Plane(name="tenant", tenant_id="acme")
    plane_of_channel("motet:events:channel") # Plane(name="platform", tenant_id="")
    wire_planes(CommandTable.recorded(), [b"HSET", b"acme:mem:m1", b"f", b"v"])
    # ("keyed", [Plane(name="tenant", tenant_id="acme")])

Notes:
    - The platform tenant's own keys (``platform:*``) are platform plane: the
      platform tenant has no tenant Valkey.
    - A platform family's first segment is never a tenant id a catalog row
      may take (``RESERVED_TENANT_IDS``); the inventory test holds every
      family to that, so a tenant key and a platform key cannot collide.
    - The families' globs are compiled into one pattern per plane, so a key
      is placed with two regular-expression matches at most.
    - A command whose keys the table cannot place (an unknown command, a key
      spec it does not understand) raises ``UnroutableCommand``; it is never
      read as keyless.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, List, Optional, Pattern, Sequence, Tuple

from motet.core.constants import DEFAULT_FUNCTION_DISCOVERY_INDEX
from motet.core.distributed.tenant_keys import (
    PLATFORM_OWN_TENANTS, PLATFORM_TENANT_ID, TENANT_ID_PATTERN, is_usable_tenant_id,
)
from motet.core.utils.redis_decode import redis_text

from .commands import CommandTable
from .inventory import FAMILIES, glob

PLATFORM = "platform"
TENANT = "tenant"

# What a command line touches (``wire_planes``).
KEYED, KEYLESS, EVERY, INDEX, CHANNEL, PATTERN = "keyed", "keyless", "every", "index", "channel", "pattern"


@dataclass(frozen=True)
class Plane:
    """Where a key lives: the platform Valkey, or the Valkey of ``tenant_id``."""

    name: str
    tenant_id: str = ""


PLATFORM_PLANE = Plane(PLATFORM)


class UnclassifiedKey(ValueError):
    """A key no inventory family covers: it has no declared home."""


class UnroutableCommand(UnclassifiedKey):
    """A command whose keys cannot be read (unknown to the command table, or a key spec it does not understand)."""


class CrossPlaneOperation(RuntimeError):
    """A unit of work (one command, a pipeline, a transaction, a script, a SCAN pattern) whose keys live on two planes."""


def _compiled(globs: Sequence[str]) -> Pattern[str]:
    return re.compile("|".join(f"(?:{fnmatch.translate(g)})" for g in globs) or r"(?!)")


@lru_cache(maxsize=1)
def _matchers() -> Tuple[Pattern[str], Pattern[str]]:
    """One pattern over the tenant families' globs (without their ``{T}:`` segment), one over the platform's."""
    tenant = [glob(f)[len("*:"):] for f in FAMILIES if f.plane == TENANT]
    platform = [glob(f) for f in FAMILIES if f.plane == PLATFORM]
    return _compiled(tenant), _compiled(platform)


def tenant_segment(first: str) -> str:
    """``first`` when a key's first segment names a tenant with a Valkey of its own, else ``""``.

    The platform tenant and the shared MCP discovery identity
    (``PLATFORM_OWN_TENANTS``) are the platform's own: their keys are on the
    platform plane.
    """
    if first in PLATFORM_OWN_TENANTS:
        return ""
    if not TENANT_ID_PATTERN.match(first) or not is_usable_tenant_id(first):
        return ""
    return first


def plane_of(key: Any) -> Plane:
    """The plane ``key`` lives on; ``UnclassifiedKey`` when no inventory family covers it."""
    text = redis_text(key)
    tenant_family, platform_family = _matchers()
    first, sep, rest = text.partition(":")
    tenant = tenant_segment(first) if sep else ""
    if tenant and tenant_family.match(rest):
        return Plane(TENANT, tenant)
    if platform_family.match(text):
        return PLATFORM_PLANE
    raise UnclassifiedKey(f"no key family covers {text!r}")


def plane_of_index(name: Any) -> Plane:
    """A search index's plane: ``artifact_chunks:{T}``, ``imf_memory_vectors_idx:{T}``, ``{discovery index}_{T}``."""
    text = redis_text(name)
    if text == DEFAULT_FUNCTION_DISCOVERY_INDEX:
        return PLATFORM_PLANE
    for prefix in ("artifact_chunks:", "imf_memory_vectors_idx:", f"{DEFAULT_FUNCTION_DISCOVERY_INDEX}_"):
        tenant = tenant_segment(text[len(prefix):]) if text.startswith(prefix) else ""
        if tenant:
            return Plane(TENANT, tenant)
    raise UnclassifiedKey(f"no search index family covers {text!r}")


def plane_of_channel(channel: Any) -> Plane:
    """A pub/sub channel's plane: ``{T}:…`` is the tenant's; ``motet:…`` and the platform tenant's ``platform:…`` the platform's."""
    text = redis_text(channel)
    first, sep, _rest = text.partition(":")
    tenant = tenant_segment(first) if sep else ""
    if tenant:
        return Plane(TENANT, tenant)
    if first in ("motet", PLATFORM_TENANT_ID) and sep:
        return PLATFORM_PLANE  # the platform's channels, and the platform tenant's own (``platform:events:channel``)
    raise UnclassifiedKey(f"no channel family covers {text!r}")


def _literal_prefix(pattern: str) -> str:
    cut = len(pattern)
    for ch in "*?[\\":
        at = pattern.find(ch)
        if at != -1:
            cut = min(cut, at)
    return pattern[:cut]


def pattern_plane(pattern: Any) -> Plane:
    """The plane every key a SCAN pattern can match is on, from the pattern's literal prefix.

    ``acme:mem:*`` is acme's and ``motet:seats:*`` the platform's (the first
    segment is fixed); ``worker.*`` is the platform's (no tenant id has a
    ``.``). A prefix that could still begin a tenant id (``*``, ``ac*``)
    could match keys of every plane and raises ``CrossPlaneOperation``.
    """
    text = redis_text(pattern)
    literal = _literal_prefix(text)
    first, sep, _rest = literal.partition(":")
    if sep:
        tenant = tenant_segment(first)
        return Plane(TENANT, tenant) if tenant else PLATFORM_PLANE
    if literal and not TENANT_ID_PATTERN.match(literal):
        return PLATFORM_PLANE
    raise CrossPlaneOperation(f"SCAN pattern {text!r} could match keys of every plane")


# --- One command line ---------------------------------------------------------

_EVERY_INSTANCE = frozenset({"FLUSHDB", "FLUSHALL", "FT._LIST"})
_EVERY_SUBCOMMAND = {"SCRIPT": frozenset({"LOAD", "FLUSH"}), "FUNCTION": frozenset({"LOAD", "FLUSH", "DELETE"})}
_PUBLISH = frozenset({"PUBLISH", "SPUBLISH"})
_SUBSCRIBE = frozenset({"SUBSCRIBE", "UNSUBSCRIBE", "SSUBSCRIBE", "SUNSUBSCRIBE"})
_PATTERN_SUBSCRIBE = frozenset({"PSUBSCRIBE", "PUNSUBSCRIBE"})
# SORT's STORE key spec is not one the table can read; its keys are the sorted key and the STORE target.
_SORT = frozenset({"SORT", "SORT_RO"})


def _upper(word: Any) -> str:
    return redis_text(word).upper()


def _sort_keys(args: Sequence[Any]) -> List[Any]:
    keys = [args[1]] if len(args) > 1 else []
    for i in range(2, len(args) - 1):
        if _upper(args[i]) == "STORE":
            keys.append(args[i + 1])
    return keys


def wire_planes(table: CommandTable, args: Sequence[Any]) -> Tuple[str, List[Plane]]:
    """What one wire command line touches, and on which planes.

    ``(KEYED, planes)`` for its keys, ``(INDEX, [plane])`` for an ``FT.*``
    command's index, ``(CHANNEL, planes)`` for a publish or subscribe,
    ``(PATTERN, [plane])`` for ``SCAN MATCH`` and ``KEYS``, ``(KEYLESS, [])``
    for a command with no key (``PING``, ``EVAL`` with no keys),
    ``(EVERY, [])`` for one every instance must see. Raises
    ``UnroutableCommand`` when the keys cannot be read and
    ``CrossPlaneOperation`` for a pattern that could match every plane.
    """
    if not args:
        return KEYLESS, []
    command = _upper(args[0])
    sub: Optional[str] = _upper(args[1]) if len(args) > 1 else None
    if command in _EVERY_INSTANCE or (sub is not None and sub in _EVERY_SUBCOMMAND.get(command, ())):
        return EVERY, []
    if command in _PATTERN_SUBSCRIBE:
        return EVERY, []
    if command.startswith("FT."):
        if len(args) < 2:
            raise UnroutableCommand(f"{command} names no index")
        return INDEX, [plane_of_index(args[1])]
    if command in _PUBLISH:
        if len(args) < 2:
            raise UnroutableCommand(f"{command} names no channel")
        return CHANNEL, [plane_of_channel(args[1])]
    if command in _SUBSCRIBE:
        channels = args[1:]
        return (CHANNEL, [plane_of_channel(c) for c in channels]) if channels else (KEYLESS, [])
    if command == "SCAN":
        upper = [_upper(a) for a in args]
        pattern = args[upper.index("MATCH") + 1] if "MATCH" in upper[:-1] else "*"
        return PATTERN, [pattern_plane(pattern)]
    if command == "KEYS":
        return PATTERN, [pattern_plane(args[1] if len(args) > 1 else "*")]
    if command in _SORT:
        return KEYED, [plane_of(k) for k in _sort_keys(args)]
    words = [a if isinstance(a, bytes) else str(a).encode() for a in args]
    spec = table.lookup(words)
    if spec is None:
        raise UnroutableCommand(f"{command} is not in the command table")
    keys = spec.keys(words)
    if keys is None:
        raise UnroutableCommand(f"the keys of {command} cannot be read")
    # MIGRATE names an empty key before ``KEYS`` when it moves several.
    placed = [key for key, _access in keys if key or command != "MIGRATE"]
    return (KEYED, [plane_of(key) for key in placed]) if placed else (KEYLESS, [])


__all__ = ["CHANNEL", "CrossPlaneOperation", "EVERY", "INDEX", "KEYED", "KEYLESS", "PATTERN", "PLATFORM",
           "PLATFORM_PLANE", "Plane", "TENANT", "UnclassifiedKey", "UnroutableCommand", "pattern_plane", "plane_of",
           "plane_of_channel", "plane_of_index", "tenant_segment", "wire_planes"]
