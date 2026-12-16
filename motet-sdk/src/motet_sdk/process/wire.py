"""
Motet SDK - Bundle process wire: frames, JSON-RPC messages, named errors.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    The session between a bundle seat's runtime and its bundle process is
    JSON-RPC 2.0 over a Unix socket, both directions on one connection. Each
    side numbers its own requests. A message with ``method`` is a request (it
    has ``id``) or a notification (it has none); a message with ``result`` or
    ``error`` is a reply.

    **Frame.** A frame is an 8-byte header (two unsigned 32-bit big-endian
    lengths: the JSON's, then the attachments'), the UTF-8 JSON, then the
    attachments. A ``bytes`` value anywhere in a message travels as an
    attachment: the JSON holds ``{"$bytes": [offset, length]}`` in its place and
    the bytes sit at that offset of the attachment section, so a payload never
    crosses the socket as base64 or inside a string. A frame is at most
    ``MAX_FRAME_BYTES``.

    **Streamed replies.** A reply with ``"more": true`` is one part of a
    streamed answer; more replies with the same ``id`` follow, and the last one
    carries no ``more``. The receiver acknowledges parts with the ``more.ack``
    notification (``{"id": <the request id>, "received": n}``) every
    ``ACK_EVERY`` parts; the sender keeps at most ``STREAM_WINDOW`` parts
    unacknowledged and drops what would exceed it, reporting ``dropped`` in the
    last part.

    **Errors.** ``error.code`` is stable and ``error.data.name`` is the named
    error (``motet.bundle.PermissionRefused`` and the others in ``ERRORS``);
    ``error.data`` also carries a ``traceback`` (text) when there is one and
    ``details`` for the error's own fields. Each SDK maps names to its own types
    (``motet_sdk.process.errors`` for Python).
"""

from __future__ import annotations

import json
import struct
from typing import Any, Dict, List, Optional, Tuple

PROTOCOL_NAME = "motet.bundle"
PROTOCOL_VERSION = 1
JSONRPC = "2.0"

MAX_FRAME_BYTES = 64 * 1024 * 1024
HEADER = struct.Struct(">II")
STREAM_WINDOW = 64
ACK_EVERY = 16
BYTES_MARKER = "$bytes"

# Named errors: name -> (code, meaning). Codes below -32000 are the protocol's own.
ERRORS: Dict[str, Tuple[int, str]] = {
    "motet.bundle.Protocol": (-32000, "a frame, method, version or parameter the receiver does not accept"),
    "motet.bundle.PermissionRefused": (-32001, "the bundle's manifest does not let its code reach this"),
    "motet.bundle.Cancelled": (-32002, "the call this upcall belongs to was cancelled or has ended"),
    "motet.bundle.Timeout": (-32003, "the call ran past its deadline"),
    "motet.bundle.ProcessGone": (-32004, "the bundle process exited or the session closed"),
    "motet.bundle.CommandFailed": (-32010, "a command sent by do / join / apply / run failed (CommandExecutionError)"),
    "motet.bundle.Suspended": (-32011, "the body suspended a resumable wait; the slice ends and re-enters later"),
    "motet.bundle.HelperError": (-32020, "a context helper raised (ValueError, RuntimeError, ...)"),
    "motet.bundle.CallFailed": (-32030, "the bundle's function raised"),
    "motet.bundle.NotFound": (-32031, "no command or tool of that name in the bundle process"),
}
CODES: Dict[int, str] = {code: name for name, (code, _) in ERRORS.items()}
# JSON-RPC's own codes for a malformed request, mapped to the Protocol name.
STANDARD_CODES = {-32700: "parse error", -32600: "invalid request", -32601: "method not found", -32602: "invalid params"}

E_PROTOCOL = "motet.bundle.Protocol"
E_PERMISSION = "motet.bundle.PermissionRefused"
E_CANCELLED = "motet.bundle.Cancelled"
E_TIMEOUT = "motet.bundle.Timeout"
E_PROCESS_GONE = "motet.bundle.ProcessGone"
E_COMMAND_FAILED = "motet.bundle.CommandFailed"
E_SUSPENDED = "motet.bundle.Suspended"
E_HELPER = "motet.bundle.HelperError"
E_CALL_FAILED = "motet.bundle.CallFailed"
E_NOT_FOUND = "motet.bundle.NotFound"


class FrameError(ValueError):
    """A frame that cannot be read: too large, truncated, or not JSON."""


# --- attachments ---


def _detach(value: Any, blobs: List[bytes], offset: List[int]) -> Any:
    """Replace every bytes value under ``value`` with a marker and collect the bytes."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        marker = {BYTES_MARKER: [offset[0], len(raw)]}
        blobs.append(raw)
        offset[0] += len(raw)
        return marker
    if isinstance(value, dict):
        return {str(k): _detach(v, blobs, offset) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_detach(v, blobs, offset) for v in value]
    return value


def _attach(value: Any, section: bytes) -> Any:
    """Put the attached bytes back where their markers are."""
    if isinstance(value, dict):
        if set(value) == {BYTES_MARKER} and isinstance(value[BYTES_MARKER], list) and len(value[BYTES_MARKER]) == 2:
            start, length = value[BYTES_MARKER]
            start, length = int(start), int(length)
            if start < 0 or length < 0 or start + length > len(section):
                raise FrameError("a $bytes marker points outside the frame's attachments")
            return section[start:start + length]
        return {k: _attach(v, section) for k, v in value.items()}
    if isinstance(value, list):
        return [_attach(v, section) for v in value]
    return value


def encode_frame(message: Dict[str, Any]) -> bytes:
    """One frame: header, JSON, attachments."""
    blobs: List[bytes] = []
    body = _detach(message, blobs, [0])
    encoded = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    section = b"".join(blobs)
    if len(encoded) + len(section) + HEADER.size > MAX_FRAME_BYTES:
        raise FrameError(f"frame of {len(encoded) + len(section)} bytes is over the limit of {MAX_FRAME_BYTES}")
    return HEADER.pack(len(encoded), len(section)) + encoded + section


def decode_frame(encoded: bytes, section: bytes) -> Dict[str, Any]:
    """The message of a frame whose two sections were read with ``read_frame``."""
    try:
        message = json.loads(encoded.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FrameError(f"frame is not JSON: {exc}") from exc
    if not isinstance(message, dict):
        raise FrameError("frame is not a JSON object")
    return _attach(message, section)


def read_exact(sock: Any, size: int) -> bytes:
    """Read exactly ``size`` bytes from a blocking socket; b'' at EOF before the first byte."""
    chunks: List[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = sock.recv(min(remaining, 1 << 20))
        if not chunk:
            if not chunks:
                return b""
            raise FrameError("socket closed inside a frame")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_frame(sock: Any) -> Optional[Dict[str, Any]]:
    """The next message from a blocking socket, or None at a clean EOF."""
    header = read_exact(sock, HEADER.size)
    if not header:
        return None
    json_len, blob_len = HEADER.unpack(header)
    if json_len + blob_len + HEADER.size > MAX_FRAME_BYTES:
        raise FrameError(f"incoming frame of {json_len + blob_len} bytes is over the limit of {MAX_FRAME_BYTES}")
    encoded = read_exact(sock, json_len) if json_len else b""
    if json_len and not encoded:
        raise FrameError("socket closed inside a frame")
    section = read_exact(sock, blob_len) if blob_len else b""
    if blob_len and not section:
        raise FrameError("socket closed inside a frame")
    return decode_frame(encoded, section)


# --- messages ---


def request(method: str, params: Optional[Dict[str, Any]], request_id: int) -> Dict[str, Any]:
    return {"jsonrpc": JSONRPC, "id": request_id, "method": method, "params": params or {}}


def notification(method: str, params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return {"jsonrpc": JSONRPC, "method": method, "params": params or {}}


def result_reply(request_id: Any, result: Any, *, more: bool = False) -> Dict[str, Any]:
    message: Dict[str, Any] = {"jsonrpc": JSONRPC, "id": request_id, "result": result}
    if more:
        message["more"] = True
    return message


def error_reply(
    request_id: Any,
    name: str,
    message: str,
    *,
    details: Optional[Dict[str, Any]] = None,
    traceback: Optional[str] = None,
    code: Optional[int] = None,
) -> Dict[str, Any]:
    """An error reply carrying the named error beside its stable code."""
    if code is None:
        code = ERRORS.get(name, ERRORS[E_PROTOCOL])[0]
    data: Dict[str, Any] = {"name": name}
    if details:
        data["details"] = details
    if traceback:
        data["traceback"] = traceback
    return {"jsonrpc": JSONRPC, "id": request_id, "error": {"code": code, "message": message, "data": data}}


def error_name(error: Any) -> str:
    """The named error of an ``error`` member (a Protocol error when it has none)."""
    if isinstance(error, dict):
        data = error.get("data")
        if isinstance(data, dict) and isinstance(data.get("name"), str):
            return data["name"]
        code = error.get("code")
        if isinstance(code, int) and code in CODES:
            return CODES[code]
    return E_PROTOCOL


def is_request(message: Dict[str, Any]) -> bool:
    return "method" in message and "id" in message


def is_notification(message: Dict[str, Any]) -> bool:
    return "method" in message and "id" not in message


def is_reply(message: Dict[str, Any]) -> bool:
    return "method" not in message and ("result" in message or "error" in message)


__all__ = [
    "ACK_EVERY",
    "BYTES_MARKER",
    "CODES",
    "ERRORS",
    "E_CALL_FAILED",
    "E_CANCELLED",
    "E_COMMAND_FAILED",
    "E_HELPER",
    "E_NOT_FOUND",
    "E_PERMISSION",
    "E_PROCESS_GONE",
    "E_PROTOCOL",
    "E_SUSPENDED",
    "E_TIMEOUT",
    "FrameError",
    "HEADER",
    "JSONRPC",
    "MAX_FRAME_BYTES",
    "PROTOCOL_NAME",
    "PROTOCOL_VERSION",
    "STANDARD_CODES",
    "STREAM_WINDOW",
    "decode_frame",
    "encode_frame",
    "error_name",
    "error_reply",
    "is_notification",
    "is_reply",
    "is_request",
    "notification",
    "read_exact",
    "read_frame",
    "request",
    "result_reply",
]
