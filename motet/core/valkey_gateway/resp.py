"""
Motet - Valkey gateway: RESP framing

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    RESP2/RESP3 framing for the gateway and the seats that speak RESP. The
    gateway needs two things from the byte stream and nothing more:

    - from a client, each command as a list of byte-string arguments
      (multibulk arrays, and the inline form a person types into
      ``redis-cli``): ``command_parser()``;
    - from the upstream, where each reply ends, so replies can be matched
      to the commands that caused them and local refusals slotted in
      between: ``reply_parser()``. Reply payloads are passed through as the
      original bytes; only a push (RESP3 ``>``) is flagged, because it
      answers no command.

    Both framers are compiled (the ``motet-resp`` package, C): they run on
    every byte the gateway carries. The encoders and ``parse_value`` (which
    decodes the few small replies the gateway and the seats inspect) are
    plain Python here.

Dependencies:
    - motet_resp: the compiled framers, imported when a framer is first made,
      so a process that only encodes or calls ``parse_value`` (the routing
      client in every image) does not need it

Usage:
    parser = command_parser()
    parser.feed(data)
    for args in parser.commands(): ...

    replies = reply_parser()
    replies.feed(data)
    for raw, is_push in replies.replies(): ...

Notes:
    - Limits guard memory: a bulk string over 512 MiB, an aggregate or a
      command over 1,048,576 items, or a line over 64 KiB with no end yet
      raises ``ProtocolError`` and the gateway closes the connection.
    - A framer is its own iterator: iteration stops at the first value not
      yet whole and goes on after the next ``feed``. A reply that arrives in
      pieces is resumed where the last piece ended.
    - The images that run the gateway or the seats (``worker-base`` and the
      images built on it, ``seat-runtime``, the test runner) build and
      install ``motet-resp``; ``tests/unit/core/valkey_gateway/test_resp_parity.py``
      holds it to a Python reference.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, List, Optional, Tuple

if TYPE_CHECKING:
    from motet_resp import CommandParser, ReplyParser

_AGGREGATES = {ord("*"), ord("%"), ord("~"), ord(">"), ord("|")}
_BULK_TYPES = {ord("$"), ord("="), ord("!")}


class ProtocolError(ValueError):
    """The peer sent something that is not RESP (or exceeds a limit)."""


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


def reply_parser() -> "ReplyParser":
    """A framer that splits the upstream stream into whole replies, each as ``(raw bytes, is_push)``."""
    from motet_resp import ReplyParser

    return ReplyParser(ProtocolError)


def command_parser() -> "CommandParser":
    """A framer that splits the client stream into commands (lists of byte-string arguments)."""
    from motet_resp import CommandParser

    return CommandParser(ProtocolError)


def encode_command(args: List[bytes]) -> bytes:
    """A command as a RESP array of bulk strings."""
    out = [b"*%d\r\n" % len(args)]
    for arg in args:
        out.append(b"$%d\r\n%s\r\n" % (len(arg), arg))
    return b"".join(out)


def simple(text: str) -> bytes:
    return b"+" + text.encode() + b"\r\n"


def error(text: str) -> bytes:
    return b"-" + text.replace("\r", " ").replace("\n", " ").encode() + b"\r\n"


def bulk(value: Optional[bytes]) -> bytes:
    if value is None:
        return b"$-1\r\n"
    return b"$%d\r\n%s\r\n" % (len(value), value)


def array(items: List[bytes]) -> bytes:
    """An array whose items are already-encoded RESP values."""
    return b"*%d\r\n" % len(items) + b"".join(items)


def integer(value: int) -> bytes:
    return b":%d\r\n" % value


def parse_value(raw: bytes):
    """Decode one complete RESP value (used for small replies the gateway inspects)."""
    value, _ = _decode(bytearray(raw), 0)
    return value


def _decode(buf: bytearray, pos: int):
    kind = buf[pos]
    header, nxt = _line(buf, pos + 1)
    if kind in (ord("+"), ord("("), ord(",")):
        return header, nxt
    if kind == ord("-"):
        return ProtocolError(header.decode(errors="replace")), nxt
    if kind == ord(":"):
        return int(header), nxt
    if kind == ord("#"):
        return header == b"t", nxt
    if kind == ord("_"):
        return None, nxt
    if kind in _BULK_TYPES:
        size = _int(header)
        if size < 0:
            return None, nxt
        return bytes(buf[nxt:nxt + size]), nxt + size + 2
    if kind in _AGGREGATES:
        count = _int(header)
        if count < 0:
            return None, nxt
        if kind in (ord("%"), ord("|")):
            items = []
            for _ in range(count * 2):
                item, nxt = _decode(buf, nxt)
                items.append(item)
            return dict(zip(items[::2], items[1::2])), nxt
        out = []
        for _ in range(count):
            item, nxt = _decode(buf, nxt)
            out.append(item)
        return out, nxt
    raise ProtocolError(f"unknown RESP type byte {kind!r}")


__all__ = [
    "ProtocolError", "array", "bulk", "command_parser", "encode_command", "error", "integer",
    "parse_value", "reply_parser", "simple",
]
