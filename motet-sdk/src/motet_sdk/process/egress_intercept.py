"""
Motet SDK - The egress proxy's intercept path: a workspace's request leaves with a person's credential

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-18

Description:
    Code in a workspace never holds a person's credential. For the hosts
    a held credential's proxy part names (``motet_sdk.entry_rules``), the
    workspace's egress proxy ends the TLS itself and is the client of the
    real host: it reads each HTTP/1.1 request, checks the use's access
    level, drops whatever the client put in the credential's header, sets
    the real one and sends the request on. Every other host is the proxy's
    plain tunnel, which it never opens.

    This module is that path, behind one seam. ``parse_intercepts`` turns
    what the owning worker sends with a command (each credential's value,
    its access level, its proxy part and a leaf certificate per rule host)
    into ``Intercepts``; ``EgressProxy`` asks ``Intercepts.match`` for a
    ``CONNECT`` and hands a matched connection, already wrapped in the
    leaf's TLS, to ``serve_intercepted``.

    ``serve_intercepted`` carries requests one at a time on a kept-alive
    connection:

    - a ``Content-Length`` or chunked body is relayed as it arrives, never
      held whole, so a clone or a push of any size passes;
    - ``Expect: 100-continue`` is answered here, after the level check, so
      a refused upload is never sent;
    - a request whose level is decided by its GraphQL body is held whole
      (at most 1 MiB) and checked before anything is sent;
    - a request that would carry the credential names the host it was
      connected to: its target is a path and its ``Host`` header is that
      host, so a front end shared by many sites cannot be asked to hand
      the credential to another one. ``TRACE`` and ``TRACK``, which answer
      with the request itself, are refused, and a head with a bare line
      ending closes the connection;
    - a refusal is a 403 with a JSON body that says why in words an agent
      can repeat, and ``X-Motet-Refused`` naming the reason
      (``access_level``, ``credential_not_set``, ``credential_expired``,
      ``request_form``);
      a refusal for the level ends on the credential's ``level_note``,
      the worker's sentence on who can raise the level and where;
    - an ``Upgrade`` is refused with a 501 and the reason ``upgrade``:
      only HTTP/1.1 requests are carried.

    One line is logged per request through the proxy's logger: the
    credential's name, the use it was read as (``consumer``) and its
    access level (``access``), the method, the host, the port and the path
    without its query, the status and the byte counts. Never
    a header and never a value. A 401 from the host on a request that
    carried the credential adds ``credential_rejected``, which the worker
    reads to have the entry checked.

Dependencies:
    - socket, ssl, json, tempfile, time (stdlib): TLS on both sides and HTTP/1.1 framing by hand
    - motet_sdk.entry_rules: the proxy part, the header format and the level check
      (``_entry_rules`` when the files are copied flat into a Docker workspace's gate)

Usage:
    held = parse_intercepts(rows, key_dir="/run/motet/gate")     # rows: what the worker sent
    found = held.match("api.github.com")                          # (credential, rule, ssl context) or None
    client = found[2].wrap_socket(conn, server_side=True)
    serve_intercepted(client, "api.github.com", found[0], found[1], connect=dial, release=done, log=log)

Notes:
    - HTTP/1.1 only: the leaf's TLS offers no other protocol. A client
      that speaks only HTTP/2, or that pins the host's certificate, fails
      closed on an intercepted host.
    - A leaf's key is written to ``key_dir`` only for the moment
      ``ssl`` loads it (the standard library loads a certificate chain
      from a path) and removed at once; ``key_dir`` must be a place the
      workspace's code cannot read.
    - ``repr(HeldCredential)`` hides the value, and no exception here
      carries one.
    - A request to a kept-alive upstream that closed while idle is sent
      once more on a new connection, only when nothing was streamed from
      the client for it.
"""

from __future__ import annotations

import json
import os
import socket
import ssl
import tempfile
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

try:
    from motet_sdk.entry_rules import (
        ACCESS_LEVELS, ACCESS_READ, MAX_GRAPHQL_BYTES, ON_PLACEHOLDER, PLACEHOLDER_PREFIX, EntryRule, ProxyPart,
        classify_graphql, host_matches, level_refusal,
    )
except ImportError:  # a Docker workspace's gate: the files are copied flat
    from _entry_rules import (  # type: ignore[no-redef]
        ACCESS_LEVELS, ACCESS_READ, MAX_GRAPHQL_BYTES, ON_PLACEHOLDER, PLACEHOLDER_PREFIX, EntryRule, ProxyPart,
        classify_graphql, host_matches, level_refusal,
    )

HEAD_LIMIT = 64 * 1024
LINE_LIMIT = 8 * 1024
COPY_BYTES = 64 * 1024
#: A kept-alive upstream connection is reused only this soon after its last answer.
UPSTREAM_REUSE_S = 4.0
#: How much of a body a refused client may still send before the connection is closed on it.
DRAIN_BYTES = 256 * 1024
#: The most of a credential's ``level_note`` a refusal repeats.
LEVEL_NOTE_CHARS = 400
#: The most credentials one workspace holds at once.
MAX_HELD = 16
# Headers that describe one hop and are not passed on. Transfer-Encoding and
# Content-Length stay: a body is relayed in the framing it arrived in.
HOP_BY_HOP = frozenset({"connection", "proxy-connection", "proxy-authorization", "proxy-authenticate",
                        "keep-alive", "te", "trailer", "upgrade", "expect"})

REFUSED_ACCESS_LEVEL = "access_level"
REFUSED_NOT_SET = "credential_not_set"
REFUSED_EXPIRED = "credential_expired"
REFUSED_UPGRADE = "upgrade"
REFUSED_REQUEST_FORM = "request_form"

#: Methods a server answers with the request it read, headers included.
_ECHOING_METHODS = frozenset({"TRACE", "TRACK"})

Send = Callable[[bytes], Any]
Log = Callable[..., None]


class InterceptError(Exception):
    """The peer sent something this path does not carry, or closed early."""


class HeldCredential:
    """One credential a workspace's proxy holds: its value, its access level and where it may go.

    The value never shows in a repr.
    """

    __slots__ = ("name", "entry", "consumer", "access", "value", "expires_at", "part", "level_note")

    def __init__(self, name: str, entry: str, consumer: str, access: str, value: str, part: ProxyPart,
                 expires_at: Optional[str] = None, level_note: str = "") -> None:
        self.name, self.entry, self.consumer, self.access = name, entry, consumer, access
        self.value, self.part, self.expires_at = value, part, expires_at
        #: Who can raise a ``read`` level and where, in the worker's words; "" when it sent none.
        self.level_note = level_note

    def __repr__(self) -> str:
        return (f"HeldCredential(name={self.name!r}, entry={self.entry!r}, consumer={self.consumer!r}, "
                f"access={self.access!r}, value={'<set>' if self.value else '<not set>'})")

    def expired(self, now: Optional[float] = None) -> bool:
        """Whether the value's own expiry has passed (a sign-in's access token); never for a value with none."""
        if not self.expires_at:
            return False
        try:
            when = datetime.fromisoformat(str(self.expires_at).replace("Z", "+00:00"))
        except ValueError:
            return True  # an expiry that does not read is not one to trust the value past
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return when.timestamp() <= (time.time() if now is None else now)


class Intercepts:
    """What a workspace's proxy intercepts: for each rule host, its held credential and its leaf's TLS context."""

    def __init__(self, held: Optional[List[Tuple[HeldCredential, EntryRule, ssl.SSLContext]]] = None) -> None:
        self._held = list(held or [])

    def __bool__(self) -> bool:
        return bool(self._held)

    def match(self, host: str) -> Optional[Tuple[HeldCredential, EntryRule, ssl.SSLContext]]:
        """The credential, rule and TLS context for a ``CONNECT`` to ``host``; None for a host that is tunneled."""
        return next((found for found in self._held if host_matches(found[1].host, host)), None)


def _server_context(leaf_pem: str, key_dir: str) -> ssl.SSLContext:
    """The TLS server context of one leaf (its certificate and key in one PEM), offering HTTP/1.1 only."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.set_alpn_protocols(["http/1.1"])
    os.makedirs(key_dir, mode=0o700, exist_ok=True)
    # The standard library loads a chain from a path: the key is on disk only for this call.
    handle, path = tempfile.mkstemp(prefix="leaf-", suffix=".pem", dir=key_dir)
    try:
        with os.fdopen(handle, "w", encoding="ascii") as out:
            out.write(leaf_pem)
        context.load_cert_chain(path)
    finally:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
    return context


def parse_intercepts(rows: Any, *, key_dir: str) -> Intercepts:
    """What the owning worker sent with a command, as ``Intercepts``; ``ValueError`` with the cause otherwise.

    Each row is one credential: ``name``, ``entry``, ``consumer`` (the
    use it was read as), ``access`` (its level), ``value``, an optional
    ``expires_at``, an optional ``level_note`` (who can raise a ``read``
    level and where, repeated in a refusal for the level), its ``part``
    (``ProxyPart.as_dict``) and ``leaves``, a PEM (certificate then key)
    for each rule host. A row with an empty
    value is kept: its hosts answer 403 naming the credential, never a
    request without it. No message names a value.
    """
    if rows is None:
        return Intercepts()
    if not isinstance(rows, (list, tuple)) or len(rows) > MAX_HELD:
        raise ValueError(f"the intercepted credentials are a list of at most {MAX_HELD}")
    held: List[Tuple[HeldCredential, EntryRule, ssl.SSLContext]] = []
    hosts: Dict[str, str] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("an intercepted credential is a mapping")
        name = str(row.get("name") or "").strip()
        if not name:
            raise ValueError("an intercepted credential has no name")
        access = str(row.get("access") or ACCESS_READ)
        if access not in ACCESS_LEVELS:
            raise ValueError(f"the credential {name} names an access level that is not one of {', '.join(ACCESS_LEVELS)}")
        value = row.get("value")
        if value is not None and not isinstance(value, str):
            raise ValueError(f"the credential {name} has a value that is not text")
        try:
            part = ProxyPart.from_dict(row.get("part"))
        except ValueError as exc:
            raise ValueError(f"the credential {name}: {exc}") from None
        leaves = row.get("leaves")
        if not isinstance(leaves, Mapping):
            raise ValueError(f"the credential {name} came with no leaf certificates")
        credential = HeldCredential(name, str(row.get("entry") or part.entry), str(row.get("consumer") or ""), access,
                                    value or "", part, str(row["expires_at"]) if row.get("expires_at") else None,
                                    level_note=" ".join(str(row.get("level_note") or "").split())[:LEVEL_NOTE_CHARS])
        for rule in part.rules:
            if rule.host in hosts:
                raise ValueError(f"the credentials {hosts[rule.host]} and {name} both name the host {rule.host}")
            leaf = leaves.get(rule.host)
            if not isinstance(leaf, str) or "PRIVATE KEY" not in leaf or "CERTIFICATE" not in leaf:
                raise ValueError(f"the credential {name} came with no leaf certificate for {rule.host}")
            try:
                context = _server_context(leaf, key_dir)
            except (ssl.SSLError, OSError) as exc:
                raise ValueError(f"the leaf certificate for {rule.host} does not load ({type(exc).__name__})") from None
            hosts[rule.host] = name
            held.append((credential, rule, context))
    return Intercepts(held)


class _Reader:
    """Buffered reads off one socket: a head, a line, a counted body, a chunked body."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.buf = bytearray()

    def _fill(self) -> bool:
        data = self.sock.recv(COPY_BYTES)
        if not data:
            return False
        self.buf += data
        return True

    def read_head(self) -> Optional[bytes]:
        """The next message head with its blank line, or None when the peer closed before one began."""
        while True:
            end = self.buf.find(b"\r\n\r\n")
            if end >= 0:
                head = bytes(self.buf[:end + 4])
                del self.buf[:end + 4]
                return head
            if len(self.buf) > HEAD_LIMIT:
                raise InterceptError("a message head is too long")
            if not self._fill():
                if self.buf:
                    raise InterceptError("the peer closed inside a message head")
                return None

    def read_line(self) -> bytes:
        while True:
            end = self.buf.find(b"\r\n")
            if end >= 0:
                line = bytes(self.buf[:end + 2])
                del self.buf[:end + 2]
                return line
            if len(self.buf) > LINE_LIMIT:
                raise InterceptError("a chunk line is too long")
            if not self._fill():
                raise InterceptError("the peer closed inside a chunked body")

    def read_exact(self, count: int) -> bytes:
        while len(self.buf) < count:
            if not self._fill():
                raise InterceptError("the peer closed inside a body")
        data = bytes(self.buf[:count])
        del self.buf[:count]
        return data

    def copy_exact(self, count: int, send: Send) -> int:
        """Relay ``count`` body bytes to ``send`` as they arrive."""
        left = count
        while left:
            if not self.buf and not self._fill():
                raise InterceptError("the peer closed inside a body")
            piece = bytes(self.buf[:left])
            del self.buf[:len(piece)]
            send(piece)
            left -= len(piece)
        return count

    def copy_to_eof(self, send: Send) -> int:
        total = 0
        while self.buf or self._fill():
            piece = bytes(self.buf)
            self.buf.clear()
            send(piece)
            total += len(piece)
        return total

    def copy_chunked(self, send: Send) -> int:
        """Relay a chunked body in its own framing, trailers included; the count is of body bytes."""
        total = 0
        while True:
            line = self.read_line()
            send(line)
            size = _chunk_size(line)
            if size == 0:
                while True:
                    trailer = self.read_line()
                    send(trailer)
                    if trailer == b"\r\n":
                        return total
            self.copy_exact(size + 2, send)
            total += size

    def read_chunked(self, limit: int) -> bytes:
        """A whole chunked body, decoded; refused past ``limit`` bytes."""
        body = bytearray()
        while True:
            size = _chunk_size(self.read_line())
            if size == 0:
                while self.read_line() != b"\r\n":
                    pass
                return bytes(body)
            if len(body) + size > limit:
                raise InterceptError("a body this path must hold whole is too large")
            body += self.read_exact(size + 2)[:size]


def _chunk_size(line: bytes) -> int:
    try:
        size = int(line.split(b";", 1)[0].strip(), 16)
    except ValueError:
        raise InterceptError("a chunk size is not hex") from None
    if size < 0:
        raise InterceptError("a chunk size is negative")
    return size


def _parse_head(head: bytes) -> Tuple[str, List[Tuple[str, str]]]:
    """A head's first line and its headers in order."""
    lines = head.decode("iso-8859-1").split("\r\n")
    headers: List[Tuple[str, str]] = []
    for line in lines[1:]:
        if not line:
            continue
        name, sep, value = line.partition(":")
        if not sep or not name.strip():
            raise InterceptError("a header line has no name")
        headers.append((name.strip(), value.strip()))
    return lines[0], headers


def _header(headers: List[Tuple[str, str]], name: str) -> Optional[str]:
    return next((value for key, value in headers if key.lower() == name), None)


def _length(headers: List[Tuple[str, str]]) -> int:
    raw = _header(headers, "content-length")
    if raw is None:
        return 0
    try:
        length = int(raw)
    except ValueError:
        raise InterceptError("Content-Length is not a number") from None
    if length < 0:
        raise InterceptError("Content-Length is negative")
    return length


def _status(head: bytes) -> int:
    try:
        return int(head.split(b" ", 2)[1])
    except (IndexError, ValueError):
        raise InterceptError("the upstream answered something that is not HTTP") from None


def _final_head(reader: _Reader) -> bytes:
    """The upstream's final response head; interim 1xx answers are read past."""
    while True:
        head = reader.read_head()
        if head is None:
            raise InterceptError("the upstream closed before answering")
        code = _status(head)
        if 100 <= code < 200 and code != 101:
            continue
        return head


def _answer_refusal(client: socket.socket, message: str, reason: str, status: str) -> None:
    """Answer a refusal the client can read: why, in words an agent can repeat, and the reason's name."""
    body = json.dumps({"message": message, "refused_by": "motet", "reason": reason}).encode("utf-8")
    client.sendall((f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                    f"X-Motet-Refused: {reason}\r\nConnection: close\r\n\r\n").encode("ascii") + body)


def _drain(client: socket.socket, reader: _Reader) -> None:
    """Read off a little of a body a refused client is still sending, so it gets to read the refusal."""
    seen = len(reader.buf)
    try:
        client.settimeout(1.0)
        while seen < DRAIN_BYTES:
            data = client.recv(COPY_BYTES)
            if not data:
                return
            seen += len(data)
    except OSError:  # an ssl.SSLError is one
        return  # it stopped sending or went away: the refusal is already written


def _form_refusal(method: str, target: str, headers: List[Tuple[str, str]], host: str) -> Optional[str]:
    """Why a request cannot carry a credential as it is written, or None.

    The credential is for the host the connection was opened to. A request
    that names another one, in an absolute target or in ``Host``, could be
    routed there by a front end that serves many sites.
    """
    if method.upper() in _ECHOING_METHODS:
        return f"{method.upper()} answers with the request itself, so it is not sent with a credential"
    if not target.startswith("/") and target != "*":
        return "a request that carries a credential has a path as its target"
    want = host.lower().rstrip(".")
    named = [value.partition(":")[0].strip().lower().rstrip(".") for key, value in headers if key.lower() == "host"]
    if len(named) > 1 or any(name != want for name in named):
        return f"a request that carries a credential to {want} names that host, once, in its Host header"
    return None


def _level_words(credential: HeldCredential, why: str) -> str:
    """What a client refused for its access level reads; only ``read`` refuses anything.

    Who can raise the level, and where, is the worker's to say: it knows
    whether the level is the workspace's, a skills bundle's or a
    schedule's, and sends the sentence with the credential
    (``level_note``). A row that came with none ends on who decides.
    """
    return (f"this command has read-only access to {credential.name}: {why}. "
            f"{credential.level_note or 'Only the person the workspace acts as can change that.'}")


def serve_intercepted(client: socket.socket, host: str, credential: HeldCredential, rule: EntryRule, *,
                      connect: Callable[[], socket.socket], release: Callable[[socket.socket], None], log: Log,
                      bundle_id: str = "", port: int = 443) -> Tuple[int, int]:
    """Carry the HTTP/1.1 requests on one intercepted connection to ``host``; ``(bytes out, bytes in)``.

    ``client`` is the workspace's connection, already wrapped in the
    leaf's TLS. ``connect`` opens a verified TLS connection to the real
    host and ``release`` closes one; the proxy supplies both, so its
    address rule and its quiesce apply here too. Returns when either side
    closes or asks to; raises ``OSError`` or ``InterceptError`` for a
    connection that broke, which the proxy logs.
    """
    reader = _Reader(client)
    upstream: Optional[socket.socket] = None
    up_reader: Optional[_Reader] = None
    last_used = 0.0
    out_total = in_total = 0
    try:
        while True:
            head = reader.read_head()
            if head is None:
                return out_total, in_total
            started = time.monotonic()
            if b"\r" in head.replace(b"\r\n", b"") or b"\n" in head.replace(b"\r\n", b""):
                raise InterceptError("a request head has a bare line ending")
            start, headers = _parse_head(head)
            parts = start.split(" ", 2)
            if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
                raise InterceptError("the client sent something that is not an HTTP/1 request")
            method, target, version = parts
            path, _, query = target.partition("?")
            fields: Dict[str, Any] = {"bundle_id": bundle_id, "intercepted": True, "credential": credential.name,
                                      "consumer": credential.consumer, "access": credential.access,
                                      "method": method, "host": host, "port": port, "path": path}

            def refuse(message: str, reason: str, status: str = "403 Forbidden") -> None:
                _answer_refusal(client, message, reason, status)
                log("warning", "bundle_egress_refused", **fields, status=int(status.split(" ", 1)[0]), reason=reason)
                _drain(client, reader)

            if _header(headers, "upgrade"):
                refuse("connection upgrades are not carried to a host a credential is sent to", REFUSED_UPGRADE,
                       "501 Not Implemented")
                return out_total, in_total
            # What the client put in the header the rule writes; its value is never looked at beyond the placeholder.
            sent = _header(headers, rule.header.lower())
            attach = rule.on != ON_PLACEHOLDER or (sent is not None and PLACEHOLDER_PREFIX in sent)
            chunked = "chunked" in (_header(headers, "transfer-encoding") or "").lower()
            length = 0 if chunked else _length(headers)
            body: Optional[bytes] = None
            names = [name for name, _value in headers]
            if attach:
                malformed = _form_refusal(method, target, headers, host)
                if malformed:
                    refuse(malformed, REFUSED_REQUEST_FORM)
                    return out_total, in_total
                if not credential.value:
                    refuse(f"the credential {credential.name} is not set", REFUSED_NOT_SET)
                    return out_total, in_total
                if credential.expired():
                    refuse(f"the sign-in the credential {credential.name} uses expired; any workspace command "
                           "refreshes it", REFUSED_EXPIRED)
                    return out_total, in_total
                holds_body = credential.access == ACCESS_READ and credential.part.needs_body(host, method, path, query)
                if not holds_body:
                    why = level_refusal(credential.part, credential.access, host, method, path, query, None, names)
                    if why:
                        # Before any 100 Continue: a client that waits for it never sends the body.
                        refuse(_level_words(credential, why), REFUSED_ACCESS_LEVEL)
                        return out_total, in_total
                elif length > MAX_GRAPHQL_BYTES:
                    refuse(_level_words(credential, "a GraphQL body this large is not read"), REFUSED_ACCESS_LEVEL)
                    return out_total, in_total
            else:
                holds_body = False
            if (_header(headers, "expect") or "").lower() == "100-continue":
                client.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
            if holds_body:
                body = reader.read_chunked(MAX_GRAPHQL_BYTES) if chunked else reader.read_exact(length)
                verdict = classify_graphql(body)
                fields["graphql"] = verdict.operation or "unreadable"
                why = level_refusal(credential.part, credential.access, host, method, path, query, verdict, names)
                if why:
                    refuse(_level_words(credential, why), REFUSED_ACCESS_LEVEL)
                    return out_total, in_total

            kept = [(n, v) for n, v in headers if n.lower() not in HOP_BY_HOP
                    and not (attach and n.lower() == rule.header.lower())]
            if body is not None:
                kept = [(n, v) for n, v in kept if n.lower() not in ("content-length", "transfer-encoding")]
                kept.append(("Content-Length", str(len(body))))
            if attach:
                kept.append((rule.header, rule.header_value(credential.value)))
            out_head = (f"{method} {target} HTTP/1.1\r\n" + "".join(f"{n}: {v}\r\n" for n, v in kept)
                        + "\r\n").encode("iso-8859-1")
            replayable = body is not None or (not chunked and not length)

            sent_bytes = 0
            response_head: Optional[bytes] = None
            for attempt in (1, 2):
                reused = upstream is not None
                if upstream is None or time.monotonic() - last_used > UPSTREAM_REUSE_S:
                    if upstream is not None:
                        release(upstream)
                    upstream = connect()
                    up_reader = _Reader(upstream)
                    reused = False
                assert up_reader is not None
                try:
                    upstream.sendall(out_head)
                    if body is not None:
                        upstream.sendall(body)
                        sent_bytes = len(body)
                    elif chunked:
                        sent_bytes = reader.copy_chunked(upstream.sendall)
                    elif length:
                        sent_bytes = reader.copy_exact(length, upstream.sendall)
                    response_head = _final_head(up_reader)
                    break
                except (OSError, InterceptError):
                    # A kept-alive upstream may have closed while idle: a request with nothing streamed
                    # from the client is safe to send once more on a new connection.
                    if attempt == 1 and reused and replayable:
                        release(upstream)
                        upstream = None
                        continue
                    raise
            assert response_head is not None and up_reader is not None
            response_headers = _parse_head(response_head)[1]
            code = _status(response_head)
            client.sendall(response_head)
            close_after = False
            if method.upper() == "HEAD" or code in (204, 304):
                received = 0
            elif "chunked" in (_header(response_headers, "transfer-encoding") or "").lower():
                received = up_reader.copy_chunked(client.sendall)
            elif _header(response_headers, "content-length") is not None:
                received = up_reader.copy_exact(_length(response_headers), client.sendall)
            else:
                received = up_reader.copy_to_eof(client.sendall)
                close_after = True
            last_used = time.monotonic()
            out_total += len(out_head) + sent_bytes
            in_total += len(response_head) + received
            if code == 401 and attach:
                # The host no longer accepts the value: the worker has the entry checked.
                fields["credential_rejected"] = credential.name
            log("info", "bundle_egress", **fields, status=code, credential_sent=attach, bytes_out=sent_bytes,
                bytes_in=received, seconds=round(time.monotonic() - started, 3))
            words = ((_header(headers, "connection") or "") + "," + (_header(response_headers, "connection") or "")).lower()
            if close_after or "close" in words or version == "HTTP/1.0":
                return out_total, in_total
    finally:
        if upstream is not None:
            release(upstream)


__all__ = [
    "HeldCredential", "InterceptError", "Intercepts", "MAX_HELD", "REFUSED_ACCESS_LEVEL", "REFUSED_EXPIRED",
    "REFUSED_NOT_SET", "REFUSED_REQUEST_FORM", "REFUSED_UPGRADE", "parse_intercepts", "serve_intercepted",
]
