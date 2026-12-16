"""
Motet - Valkey gateway: the RESP framers' Python reference

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    The reply-end finder and the command parser in plain Python, as the
    gateway ran them before they were compiled (``motet-resp``). Only the
    parity test uses them: every stream it builds goes through these and
    through ``motet_resp``, and the two must agree on every reply, command
    and error.

Dependencies:
    - motet.core.valkey_gateway.resp: ProtocolError, the error both raise

Usage:
    parser = ReplyParser()
    parser.feed(data)
    list(parser.replies())

Notes:
    - The protocol lives in ``motet-resp/src/motet_resp/_parser.c``; a change
      there that changes what is accepted changes this file in the same commit.
"""

from __future__ import annotations

from typing import Iterator, List, Optional, Tuple

from motet.core.valkey_gateway.resp import ProtocolError

MAX_BULK_BYTES = 512 * 1024 * 1024
MAX_AGGREGATE_ITEMS = 1024 * 1024
_AGGREGATES = {ord("*"), ord("%"), ord("~"), ord(">"), ord("|")}
_LINE_TYPES = {ord("+"), ord("-"), ord(":"), ord(","), ord("#"), ord("_"), ord("(")}
_BULK_TYPES = {ord("$"), ord("="), ord("!")}


class _Incomplete(Exception):
    """Not enough bytes yet."""


def _line(buf: bytearray, pos: int) -> Tuple[bytes, int]:
    end = buf.find(b"\r\n", pos)
    if end < 0:
        if len(buf) - pos > 64 * 1024:
            raise ProtocolError("line too long")
        raise _Incomplete
    return bytes(buf[pos:end]), end + 2


def _int(raw: bytes) -> int:
    try:
        return int(raw)
    except ValueError as exc:
        raise ProtocolError(f"bad length {raw[:20]!r}") from exc


def _skip_value(buf: bytearray, pos: int) -> int:
    """The position just past one RESP value starting at ``pos``."""
    if pos >= len(buf):
        raise _Incomplete
    kind = buf[pos]
    header, nxt = _line(buf, pos + 1)
    if kind in _LINE_TYPES:
        return nxt
    if kind in _BULK_TYPES:
        size = _int(header)
        if size < 0:
            return nxt
        if size > MAX_BULK_BYTES:
            raise ProtocolError("bulk too large")
        end = nxt + size + 2
        if end > len(buf):
            raise _Incomplete
        return end
    if kind in _AGGREGATES:
        count = _int(header)
        if count < 0:
            return nxt
        if kind == ord("%") or kind == ord("|"):
            count *= 2
        if count > MAX_AGGREGATE_ITEMS:
            raise ProtocolError("aggregate too large")
        for _ in range(count):
            nxt = _skip_value(buf, nxt)
        return nxt
    raise ProtocolError(f"unknown RESP type byte {kind!r}")


class ReplyParser:
    """Splits the upstream stream into whole replies."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> None:
        self._buf.extend(data)

    def replies(self) -> Iterator[Tuple[bytes, bool]]:
        """Each complete reply as (raw bytes, is_push)."""
        while self._buf:
            try:
                end = _skip_value(self._buf, 0)
            except _Incomplete:
                return
            raw = bytes(self._buf[:end])
            del self._buf[:end]
            yield raw, raw[:1] == b">"


class CommandParser:
    """Splits the client stream into commands (lists of byte-string arguments)."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> None:
        self._buf.extend(data)

    def _one(self) -> Optional[List[bytes]]:
        buf = self._buf
        if buf[:1] != b"*":
            # Inline command: space-separated words on one line.
            line, nxt = _line(buf, 0)
            del buf[:nxt]
            return [w for w in line.split(b" ") if w]
        header, pos = _line(buf, 1)
        count = _int(header)
        if count <= 0:
            del buf[:pos]
            return []
        if count > MAX_AGGREGATE_ITEMS:
            raise ProtocolError("too many arguments")
        args: List[bytes] = []
        for _ in range(count):
            if pos >= len(buf):
                raise _Incomplete
            if buf[pos] != ord("$"):
                raise ProtocolError("command arguments must be bulk strings")
            size_raw, pos = _line(buf, pos + 1)
            size = _int(size_raw)
            if size < 0 or size > MAX_BULK_BYTES:
                raise ProtocolError("bad argument length")
            end = pos + size
            if end + 2 > len(buf):
                raise _Incomplete
            args.append(bytes(buf[pos:end]))
            pos = end + 2
        del buf[:pos]
        return args

    def commands(self) -> Iterator[List[bytes]]:
        while self._buf:
            try:
                args = self._one()
            except _Incomplete:
                return
            if args:
                yield args
