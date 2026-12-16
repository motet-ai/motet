"""
Motet - MCP stream link: the key and messages both ends of a stream-carried seat link share

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-17

Description:
    A stream link is a seat link carried on Valkey streams: the owner (a
    worker) writes requests to the instance's streams and the MCP server
    seat that runs the server reads them itself. This module is what both
    ends agree on: the key every entry of the link is sealed under, the
    process's table of the links it holds, the ``spawn`` message that
    hands the seat its server's command and environment, and the events a
    seat appends about its server: their kinds, their limits, and what a
    progress report (``progress_event``, ``progress_line``) and a
    server's question to the person (``ask_event``) carry.

    The key is derived from the seat's per-life link secret, which the
    seat's start hands to the seat (in its wake) and to the worker that
    ensured it (in the ensure's answer). The seat's lease is one the Valkey
    gateway alone accepts, and it holds no organization key, so
    an entry of a stream link is sealed under this key alone, bound to the
    same associated data as every MCP stream entry (stream, message type,
    request id, tenant, project, service).

Dependencies:
    - cryptography: HKDF-SHA256 for the key, AES-256-GCM for each entry
    - pydantic: the ``spawn`` message's model
    - motet.core.mcp.protocol: the routing prefix a stream name carries

Usage:
    key = derive_link_key(secret, instance_key)
    hold_link_key(routing_prefix, key)            # both ends, once per link
    envelope = seal_link_entry(key, aad, payload)  # motet.core.mcp.stream_encryption calls these
    payload = open_link_entry(key, aad, envelope)

Notes:
    - A link is addressed by its routing prefix, the segment of a stream
      name that names who serves it: the seat's id. One seat serves one instance,
      so one prefix names one key.
    - ``motet.core.mcp.stream_encryption`` seals and opens with a held key
      and never falls back to the organization's key for a link's streams.
    - The seat's key changes with each life (each start and each restore
      from a snapshot). The state stream holds one entry naming the life
      that serves and whether it reads; an owner checks it before it uses
      a link it kept, and ensures the seat again when it names another
      life or ``closed``. A seat that died without closing is noticed by
      its silence: Valkey records when the seat last asked for its link's
      entries (about once a second while it serves), and where that
      cannot be read, by the age of the state entry, which a serving seat
      writes again every few seconds. The entry is not sealed: it carries no content.
    - Every MCP server runs on a stream link.
"""

from __future__ import annotations

import base64
import json
import math
import os
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

LINK_ALG = "link-a256gcm"
SPAWN_METHOD = "motet/link.spawn"
_KEY_SALT = b"motet-mcp-stream-link-v1"
# The state stream's one entry: ``{"life": <id of the seat's serving life>, "state": STATE_OPEN | STATE_CLOSED}``,
# with ``"tools": <when the server last said its tools changed, Unix milliseconds>`` once it has.
STATE_OPEN = "open"
STATE_CLOSED = "closed"
# A serving seat writes its ``open`` entry again this often; an owner takes one older than
# ``STATE_STALE_SECONDS`` for a seat that stopped without saying so (it crashed, or was discarded).
STATE_BEAT_SECONDS = 10.0
STATE_STALE_SECONDS = 35.0
# A serving seat asks Valkey for its link's entries about once a second, and Valkey records when each
# reader of a group last asked. A reader silent for longer than this is a seat that is gone.
READER_SILENT_SECONDS = 5.0
# The state entry's field that marks the server's last ``notifications/tools/list_changed``. The seat writes it
# at once, and at most once every ``TOOLS_MARK_MIN_SECONDS`` however often the server announces.
STATE_TOOLS_FIELD = "tools"
TOOLS_MARK_MIN_SECONDS = 1.0
# The event a seat appends to its instance's event stream after it wrote a tools mark: what wakes the workers
# that wait on that stream.
EVENT_TOOLS_CHANGED = "tools_changed"
# The event a seat appends when its server reports how far a running ``tools/call`` is
# (``notifications/progress``): ``{"request_id", "progress", "total", "message"}``. The seat asks for progress
# with the call's request id as the token, passes on at most one report per call every
# ``PROGRESS_MIN_SECONDS``, and keeps ``PROGRESS_MESSAGE_MAX`` characters of the server's words.
EVENT_PROGRESS = "progress"
PROGRESS_MIN_SECONDS = 1.0
PROGRESS_MESSAGE_MAX = 200
# An event entry names its kind in this plain field too (the sealed body has it as well), so a reader can pass
# over the kinds it has no use for without opening them.
EVENT_KIND_FIELD = "event_type"
# An event about one running call (its progress, a question asked through it) names the call's request id in
# this plain field: on an instance many calls share, each call's worker opens only its own.
EVENT_CALL_FIELD = "call"
# A server's question to the person (``elicitation/create``) during a ``tools/call``: the seat appends an
# ``elicitation`` event (``{"ask_id", "request_id", "message", "schema"}``, ``request_id`` the call's) and the
# call's worker sends the person's answer back on the link stream with ``ANSWER_METHOD``
# (``{"ask_id", "action", "content"}``). The seat answers the server ``cancel`` when none came in
# ``ASK_WAIT_SECONDS``.
EVENT_ASK = "elicitation"
EVENT_ASK_ANSWERED = "elicitation_answered"
# These kinds say nothing about a server's tools: a worker that follows the stream for tool changes passes them.
EVENTS_NOT_ABOUT_TOOLS = frozenset({EVENT_PROGRESS, "health_check", EVENT_ASK, EVENT_ASK_ANSWERED})
ANSWER_METHOD = "motet/link.answer"
ASK_ACTIONS = frozenset({"accept", "decline", "cancel"})
ASK_WAIT_SECONDS = 120.0
ASK_MESSAGE_MAX = 1000
ASK_SCHEMA_MAX_BYTES = 8192
ASK_FIELDS_MAX = 12
ASK_FIELD_TYPES = frozenset({"string", "number", "integer", "boolean"})


def ask_event(params: Any) -> Optional[Dict[str, Any]]:
    """A server's ``elicitation/create`` params as a question that can be shown, or None when it cannot.

    Only a form is shown: a flat object of at most ``ASK_FIELDS_MAX``
    string, number or boolean fields (what the protocol allows a server to
    ask for), within ``ASK_SCHEMA_MAX_BYTES``. A URL to open is not.
    """
    if not isinstance(params, dict) or str(params.get("mode") or "form").lower() != "form":
        return None
    schema = params.get("requestedSchema")
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict) or not properties or len(properties) > ASK_FIELDS_MAX:
        return None
    if any(not isinstance(field, dict) or field.get("type") not in ASK_FIELD_TYPES for field in properties.values()):
        return None
    if len(json.dumps(schema, default=str).encode("utf-8")) > ASK_SCHEMA_MAX_BYTES:
        return None
    return {"message": _printable(params.get("message"), keep="\n").strip()[:ASK_MESSAGE_MAX], "schema": schema}


# The proxy's events about whether its server serves: ``error`` (``{"error", "status"}``: it did not start, or
# stopped and was not restarted) and the two that say it serves again.
EVENT_ERROR = "error"
EVENT_STARTED = "started"
EVENT_RESTARTED = "restarted"
EVENTS_SERVING_AGAIN = frozenset({EVENT_STARTED, EVENT_RESTARTED})


def progress_event(params: Any) -> Optional[Dict[str, Any]]:
    """A server's ``notifications/progress`` params as a progress event's data, or None when they are not a report."""
    if not isinstance(params, dict):
        return None
    token, progress, total = params.get("progressToken"), params.get("progress"), params.get("total")
    if token is None or isinstance(token, bool) or not _is_amount(progress):
        return None
    message = " ".join(_printable(params.get("message")).split())
    return {"request_id": str(token), "progress": progress, "total": total if _is_amount(total) else None,
            "message": message[:PROGRESS_MESSAGE_MAX]}


def _printable(text: Any, *, keep: str = "") -> str:
    """A server's words with every character that does not print (but those in ``keep``) made a space."""
    return "".join(ch if ch.isprintable() or ch in keep else " " for ch in str(text or ""))


def _is_amount(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and bool(value >= 0)


def progress_line(event_data: Dict[str, Any]) -> str:
    """One line for a call's card from a progress event: ``40% Fetching page 4`` or ``12 Fetching``."""
    progress, total = event_data.get("progress"), event_data.get("total")
    if not _is_amount(progress):
        return ""
    done = float(progress)  # type: ignore[arg-type]
    whole = float(total) if _is_amount(total) else 0.0  # type: ignore[arg-type]
    amount = f"{min(100, int(done * 100 / whole))}%" if whole > 0 else f"{done:g}"
    message = str(event_data.get("message") or "")[:PROGRESS_MESSAGE_MAX]
    return f"{amount} {message}".rstrip() + "\n"


def link_group(service_id: str, instance_key: str) -> str:
    """The consumer group a seat reads its link stream with."""
    return f"link-{service_id}-{instance_key}"

# routing prefix (the seat's id) -> the link's key, for this process.
_held: Dict[str, bytes] = {}


class LinkSpawn(BaseModel):
    """What an owner sends a seat to start its server: the parameters of ``motet/link.spawn``."""

    command: str = Field(..., description="The server's program")
    args: List[str] = Field(default_factory=list, description="Its arguments")
    working_dir: Optional[str] = Field(default=None, description="Its working directory, inside the server's root")
    env: Dict[str, str] = Field(default_factory=dict, description="The server's environment, credentials included")
    http_url: str = Field(default="", description=(
        "An HTTP server: the URL it listens on inside the seat (plain http on the loopback). "
        "Empty for a stdio server"))
    revision: str = Field(default="", description="The revision of the credential the environment was built from")
    review: Optional[Dict[str, Any]] = Field(default=None, description="The installed version's review")
    log_key: Optional[Dict[str, str]] = Field(default=None, description=(
        "The owner's data key for the server's output lines: the seat holds no key of its own, seals those "
        "lines for the tenant with this one and reads nothing else with it"))


def derive_link_key(secret: str, instance_key: str) -> bytes:
    """The 32-byte key of one link: from the seat's per-life secret, bound to the instance it serves."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    if not secret:
        raise ValueError("a stream link needs its seat's link secret")
    if not instance_key:
        raise ValueError("a stream link needs its instance key")
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=_KEY_SALT,
                info=instance_key.encode("utf-8")).derive(secret.encode("utf-8"))


def hold_link_key(routing_prefix: str, key: bytes) -> None:
    """Keep ``key`` for the link addressed by ``routing_prefix`` (replacing an earlier life's)."""
    if not routing_prefix:
        raise ValueError("a stream link needs a routing prefix")
    if len(key) != 32:
        raise ValueError("a stream link key is 32 bytes")
    _held[routing_prefix] = key


def forget_link_key(routing_prefix: str) -> None:
    _held.pop(routing_prefix, None)


def held_link_key(routing_prefix: str) -> Optional[bytes]:
    return _held.get(routing_prefix)


def link_key_for_stream(stream_name: str) -> Optional[bytes]:
    """The key this process holds for the link ``stream_name`` belongs to, or None when it is no link's."""
    if not _held:
        return None
    from motet.core.mcp.protocol import routing_prefix_from_stream_name

    try:
        prefix = routing_prefix_from_stream_name(stream_name)
    except ValueError:
        return None
    return _held.get(prefix) if prefix else None


def is_link_envelope(envelope_json: str) -> bool:
    """Whether a stream entry's envelope was sealed for a stream link."""
    try:
        return json.loads(envelope_json).get("alg") == LINK_ALG
    except (ValueError, AttributeError):
        return False


def seal_link_entry(key: bytes, aad: bytes, payload: bytes) -> str:
    """One entry's envelope: AES-256-GCM under the link's key, a fresh nonce each time."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(12)
    sealed = AESGCM(key).encrypt(nonce, payload, aad)
    return json.dumps({"alg": LINK_ALG, "n": base64.b64encode(nonce).decode("ascii"),
                       "c": base64.b64encode(sealed).decode("ascii")}, separators=(",", ":"))


def open_link_entry(key: bytes, aad: bytes, envelope_json: str) -> bytes:
    """The payload of an envelope ``seal_link_entry`` made; raises ``ValueError`` when it does not open."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        envelope = json.loads(envelope_json)
        if envelope.get("alg") != LINK_ALG:
            raise ValueError("the entry was not sealed for a stream link")
        nonce = base64.b64decode(envelope["n"])
        sealed = base64.b64decode(envelope["c"])
    except (KeyError, TypeError, AttributeError, json.JSONDecodeError) as exc:
        raise ValueError(f"malformed stream link envelope: {type(exc).__name__}") from exc
    try:
        return AESGCM(key).decrypt(nonce, sealed, aad)
    except InvalidTag as exc:
        raise ValueError("the entry does not open under this link's key") from exc


__all__ = [
    "ANSWER_METHOD", "ASK_ACTIONS", "ASK_WAIT_SECONDS", "EVENT_ASK", "EVENT_ASK_ANSWERED", "EVENT_CALL_FIELD", "EVENT_ERROR", "EVENT_KIND_FIELD", "EVENT_RESTARTED", "EVENT_STARTED", "ask_event", "EVENT_PROGRESS", "EVENTS_SERVING_AGAIN", "EVENT_TOOLS_CHANGED", "EVENTS_NOT_ABOUT_TOOLS", "LINK_ALG", "PROGRESS_MESSAGE_MAX", "PROGRESS_MIN_SECONDS", "progress_event", "progress_line", "READER_SILENT_SECONDS", "SPAWN_METHOD", "STATE_BEAT_SECONDS", "STATE_CLOSED", "STATE_OPEN", "STATE_STALE_SECONDS", "STATE_TOOLS_FIELD", "TOOLS_MARK_MIN_SECONDS", "LinkSpawn", "derive_link_key", "forget_link_key",
    "held_link_key", "hold_link_key", "is_link_envelope", "link_group", "link_key_for_stream", "open_link_entry",
    "seal_link_entry",
]
