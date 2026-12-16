"""
Motet - Valkey gateway: the subscriptions a connection holds on its tenant's Valkey, live or parked

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    A listener does not keep a tenant's Valkey awake. A fleet connection
    that holds only subscriptions on its tenant link is parked when the
    Valkey goes to sleep: the gateway closes the link, keeps the client's
    connection, and remembers what it was subscribed to. On wake the
    gateway subscribes it again before any other connection reaches the
    Valkey, so the first message published after a wake is delivered.

    ``Subscriptions`` is that memory: the channels, patterns and shard
    channels of one connection's tenant link. ``apply`` records a
    (un)subscribe and returns the confirmations a Valkey would send for
    it, so the same call tracks a live link and answers a parked one.
    ``commands`` is what restores it. ``local_reply`` and ``pong`` encode
    what the gateway writes to a parked client itself.

Dependencies:
    - motet.core.valkey_gateway.resp: the wire encoding

Usage:
    subs = Subscriptions()
    subs.apply("subscribe", [b"acme:events:channel"])       # live: recorded
    reply = local_reply(subs, "unsubscribe", [], resp3=False)  # parked: answered here
    for command in subs.commands(): ...                     # on wake: sent upstream

Notes:
    - A confirmation's count is the connection's channels plus patterns;
      shard channels are counted on their own, as a Valkey counts them.
    - An unsubscribe that names nothing leaves every name of its family
      and is confirmed once per name, or once with no name when there was
      none.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple

from . import resp

CHANNELS, PATTERNS, SHARDS = "subscribe", "psubscribe", "ssubscribe"
_FAMILY = {
    "subscribe": CHANNELS, "unsubscribe": CHANNELS,
    "psubscribe": PATTERNS, "punsubscribe": PATTERNS,
    "ssubscribe": SHARDS, "sunsubscribe": SHARDS,
}

Confirmation = Tuple[bytes, Optional[bytes], int]


class Subscriptions:
    """What one connection is subscribed to on its tenant link."""

    def __init__(self) -> None:
        # Insertion-ordered sets: a restore subscribes in the order the client did.
        self._names: Dict[str, Dict[bytes, None]] = {CHANNELS: {}, PATTERNS: {}, SHARDS: {}}

    def __bool__(self) -> bool:
        return any(self._names.values())

    def count(self, family: str) -> int:
        """The count a confirmation of ``family`` carries."""
        if family == SHARDS:
            return len(self._names[SHARDS])
        return len(self._names[CHANNELS]) + len(self._names[PATTERNS])

    def total(self) -> int:
        return sum(len(names) for names in self._names.values())

    def apply(self, name: str, items: Sequence[bytes]) -> List[Confirmation]:
        """Record the (un)subscribe ``name`` of ``items``; the confirmations a Valkey sends for it."""
        family = _FAMILY[name]
        names = self._names[family]
        kind = name.encode()
        confirmations: List[Confirmation] = []
        if name == family:
            for item in items:
                names[item] = None
                confirmations.append((kind, item, self.count(family)))
            return confirmations
        targets = list(items) or list(names)
        if not targets:
            return [(kind, None, self.count(family))]
        for item in targets:
            names.pop(item, None)
            confirmations.append((kind, item, self.count(family)))
        return confirmations

    def commands(self) -> List[List[bytes]]:
        """The subscribes that put a fresh upstream connection where this one was."""
        return [[family.upper().encode(), *names] for family, names in self._names.items() if names]

    def clear(self) -> None:
        for names in self._names.values():
            names.clear()


def encode_confirmation(prefix: bytes, kind: bytes, channel: Optional[bytes], count: int) -> bytes:
    """A (un)subscribe confirmation with ``count`` (``prefix`` is ``*`` for RESP2, ``>`` for a RESP3 push)."""
    null = b"_\r\n" if prefix == b">" else b"$-1\r\n"
    return prefix + b"3\r\n" + resp.bulk(kind) + (null if channel is None else resp.bulk(channel)) + resp.integer(count)


def local_reply(subs: Subscriptions, name: str, items: Sequence[bytes], *, resp3: bool) -> bytes:
    """Record a parked connection's (un)subscribe and encode the confirmations it is owed."""
    prefix = b">" if resp3 else b"*"
    return b"".join(encode_confirmation(prefix, kind, item, count) for kind, item, count in subs.apply(name, items))


def pong(argument: Optional[bytes], *, subscribed: bool) -> bytes:
    """A PING's answer: the pub/sub form on a RESP2 connection in subscribed mode, the plain one otherwise."""
    if subscribed:
        return resp.array([resp.bulk(b"pong"), resp.bulk(argument or b"")])
    return resp.simple("PONG") if argument is None else resp.bulk(argument)


__all__ = ["CHANNELS", "PATTERNS", "SHARDS", "Subscriptions", "encode_confirmation", "local_reply", "pong"]
