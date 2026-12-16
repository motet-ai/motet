"""
Motet - Dispatch stamp: who sent a stream entry, as the Valkey gateway saw it

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-01

Description:
    A command envelope names its tenant, and the process that wrote it
    chose that name. When a seat dispatches through the Valkey gateway
    (``XADD worker.{id}``), the gateway appends one field to the entry,
    ``motet_stamp``, holding the tenant, seat id and role it authenticated.
    A client cannot set that field itself: the gateway refuses an XADD that
    carries it. The receiving worker's broker moves the field into the
    Taskiq message's labels (a label a sender wrote itself is removed), the
    transport middleware exposes it as ``current_stamp()``, and the command
    task refuses a stamped entry whose envelope names another tenant, or a
    stamped entry for any task but command processing.

    An entry without a stamp came from a process connected to Valkey
    directly: a platform process (API, platform worker) once seats reach
    Valkey only through the gateway, or anything on a host with no gateway.
    Platform operations a seat may ask for (``require_platform_or_seat_of``
    in ``motet.core.tenancy.caller``) use the stamp to tell the two apart.

Dependencies:
    - json / contextvars (stdlib)

Usage:
    from motet.core.distributed.dispatch_stamp import current_stamp, envelope_refusal

    stamp = current_stamp()            # None: not sent through the gateway
    reason = envelope_refusal(command_data)
    if reason:
        ...                            # refuse before decrypting or running

Notes:
    - The stamp is one JSON value (``tenant_id``, ``seat_id``, ``role``);
      an unassigned seat's tenant is empty, which matches no envelope.
    - ``xadd_shape`` reads XADD's options as the server does (``NOMKSTREAM``,
      ``MAXLEN`` / ``MINID`` with ``=``/``~``, ``LIMIT``, in any order; the
      first word that is none of them is the entry id), so the gateway
      appends the stamp after the entry id, checks the client's own field
      names (``xadd_field_start``) and sees the entry id and every trim an
      XADD asks for.
"""

from __future__ import annotations

import contextvars
import json
from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, Tuple

from motet.core.constants import PROCESS_COMMAND_TASK
from motet.core.utils.redis_decode import decode_bytes, redis_text
from motet.core.distributed.tenant_keys import normalize_tenant_id

STAMP_FIELD = b"motet_stamp"
STAMP_LABEL = "motet_stamp"
# The only task a stamped entry may run: tenant work and seat requests are commands.
STAMPED_TASKS = frozenset({PROCESS_COMMAND_TASK})


@dataclass(frozen=True)
class DispatchStamp:
    """The identity the gateway authenticated for the connection that wrote an entry."""

    tenant_id: str
    seat_id: str
    role: str

    def encode(self) -> bytes:
        return json.dumps(
            {"tenant_id": self.tenant_id, "seat_id": self.seat_id, "role": self.role}, separators=(",", ":")
        ).encode()

    @classmethod
    def decode(cls, raw: Any) -> Optional["DispatchStamp"]:
        if raw in (None, "", b""):
            return None
        try:
            data = json.loads(decode_bytes(raw))
            return cls(
                tenant_id=normalize_tenant_id(data.get("tenant_id")),
                seat_id=str(data.get("seat_id") or ""),
                role=str(data.get("role") or ""),
            )
        except (ValueError, AttributeError, TypeError):
            return None


_current: contextvars.ContextVar[Optional[DispatchStamp]] = contextvars.ContextVar("motet_dispatch_stamp", default=None)


def current_stamp() -> Optional[DispatchStamp]:
    """The stamp of the entry this task was started from (None: no gateway stamped it)."""
    return _current.get()


def set_current_stamp(stamp: Optional[DispatchStamp]) -> None:
    _current.set(stamp)


# --- gateway side ---


@dataclass(frozen=True)
class XaddShape:
    """What an XADD says besides its fields: its entry id, each trim it asks for, where its fields start."""

    entry_id: bytes
    # (b"MAXLEN" | b"MINID", threshold) for each trim option, in order.
    trims: Tuple[Tuple[bytes, bytes], ...]
    field_start: int


def xadd_shape(args: Sequence[bytes]) -> Optional[XaddShape]:
    """``XADD key [options] id field value ...`` as the server reads it (None: it has no entry id).

    Options come in any order and may repeat: ``NOMKSTREAM``, ``MAXLEN`` or
    ``MINID`` (an optional ``=`` or ``~``, then the threshold) and ``LIMIT
    count``. ``*``, or the first word that is no option, is the entry id.
    """
    i, n = 2, len(args)
    trims: List[Tuple[bytes, bytes]] = []
    while i < n:
        raw = bytes(args[i])
        word = raw.upper()
        more = n - 1 - i
        if raw == b"*":
            break
        if word in (b"MAXLEN", b"MINID") and more:
            if more >= 2 and bytes(args[i + 1]) in (b"=", b"~"):
                i += 1
            trims.append((word, bytes(args[i + 1])))
            i += 2
            continue
        if word == b"LIMIT" and more:
            i += 2
            continue
        if word == b"NOMKSTREAM":
            i += 1
            continue
        break
    if i >= n:
        return None
    return XaddShape(entry_id=bytes(args[i]), trims=tuple(trims), field_start=i + 1)


def xadd_field_start(args: Sequence[bytes]) -> Optional[int]:
    """Index of the first field name of ``XADD key [options] id field value ...`` (None: malformed)."""
    shape = xadd_shape(args)
    if shape is None:
        return None
    start, n = shape.field_start, len(args)
    if start >= n or (n - start) % 2:
        return None
    return start


def carries_stamp(args: Sequence[bytes]) -> bool:
    """Whether a client's XADD names the stamp field itself (never allowed)."""
    start = xadd_field_start(args)
    if start is None:
        return False
    return any(bytes(args[j]) == STAMP_FIELD for j in range(start, len(args), 2))


def stamp_xadd(args: Sequence[bytes], stamp: DispatchStamp) -> list:
    """``args`` with the stamp field appended (fields are last in XADD)."""
    return [*args, STAMP_FIELD, stamp.encode()]


# --- receiver side ---


def stamped_message_data(data: bytes, stamp_raw: Optional[bytes]) -> bytes:
    """The Taskiq message ``data`` with the entry's stamp as a label; a sender's own label removed."""
    if stamp_raw is None and STAMP_LABEL.encode() not in data:
        return data
    try:
        message = json.loads(data)
    except ValueError:
        return data
    if not isinstance(message, dict):
        return data
    labels = message.get("labels")
    if not isinstance(labels, dict):
        labels = {}
        message["labels"] = labels
    labels.pop(STAMP_LABEL, None)
    if stamp_raw is not None:
        labels[STAMP_LABEL] = redis_text(stamp_raw)
    return json.dumps(message).encode()


def envelope_tenant(command_data: Any) -> Optional[str]:
    """The tenant a transport payload's envelope names (None: unreadable)."""
    try:
        transport = json.loads(command_data) if isinstance(command_data, (str, bytes, bytearray)) else command_data
        envelope = transport.get("envelope") or {}
        return normalize_tenant_id(envelope.get("tenant_id"))
    except (ValueError, AttributeError, TypeError):
        return None


def envelope_refusal(command_data: Any, stamp: Optional[DispatchStamp] = None) -> Optional[str]:
    """Why a stamped command may not run here, or None (unstamped, or the envelope is the stamp's tenant)."""
    stamp = stamp if stamp is not None else current_stamp()
    if stamp is None:
        return None
    tenant = envelope_tenant(command_data)
    if tenant is None:
        return f"seat {stamp.seat_id!r} sent a command whose envelope cannot be read"
    if not stamp.tenant_id or tenant != stamp.tenant_id:
        return (
            f"seat {stamp.seat_id!r} of tenant {stamp.tenant_id or '(none)'!r} sent a command "
            f"under tenant {tenant or '(none)'!r}"
        )
    return None


__all__ = [
    "DispatchStamp", "STAMPED_TASKS", "STAMP_FIELD", "STAMP_LABEL", "XaddShape", "carries_stamp", "current_stamp",
    "envelope_refusal", "envelope_tenant", "set_current_stamp", "stamp_xadd", "stamped_message_data",
    "xadd_field_start", "xadd_shape",
]
