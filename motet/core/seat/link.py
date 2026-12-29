"""
Motet - Seat link: both ends' proof and the seat's end of an owner's link, shared by the linked roles

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    A linked seat role is one an owner dials into: the owner holds the
    seat's ``{host, port, secret, proof}`` for one life of the seat and
    connects to ``SEAT_LINK_PORT`` behind the host's DNAT. The ``workspace``
    role listens this way (an MCP server seat serves its link from Valkey
    streams and opens no port). This module owns the proof on both ends,
    and the seat's end from the accept to the first header and the
    listener's lifecycle:

    - **the proof first.** A seat with a secret speaks TLS 1.3 keyed on it
      as an external pre-shared key (``LINK_PROOF``; ``server_context``,
      ``client_context``): each end proves it holds this life's secret in
      the handshake, before the owner sends a byte, and everything after
      is encrypted. A connection whose handshake fails (a wrong secret, a
      plaintext owner, a stall) is refused before the role sees it and
      logged with the role's refusal label. The secret never crosses the
      wire and the header carries none. The owner's context loads no
      certificate authority and requires a certificate, so a listener that
      ignores the key and presents any certificate fails as well
      (``open_owner_link``). The key is not the secret itself but derived
      from it (``psk_key``: HKDF-SHA256 with the link's label);
    - one owner at a time, unless the role takes its own turns
      (``queue_owners``, the workspace seat): it then holds every proven
      connection and decides what each request waits for (``await_turn``,
      which serves waiters of one lock in arrival order and sends each
      ``{"type": "waiting"}`` every ``LINK_WAIT_NOTICE_S`` so its read does
      not time out). Any other role answers a second connection ``busy``;
    - the first header line within ``MAX_HEADER_BYTES`` (``bad header``
      otherwise);
    - one listening socket for the seat's whole run: bound at the first
      wake and kept bound across every quiesce and snapshot, so no other
      process in the guest can take the port between lives. A quiesce stops
      admitting and drops every connection (the current owner's, the
      waiting ones and those still in their handshake); a connection that
      finishes its handshake after it is dropped and never dispatched. A
      wake admits again with the new life's secret. A port that cannot be
      bound fails the seat (``listen`` raises before the serving line).

    What travels after the header is the role's: a subclass implements
    ``dispatch``. The workspace seat answers ``exec``, ``handle`` and
    ``read`` with file frames (``motet.core.seat.workspace_server``).

    **Stdlib only.** On a Docker workspace seat this file is copied into a
    container made from the bundle exec image, which has no ``motet``
    package, as ``_seat_link.py`` beside ``_workspace_server.py``.

Dependencies:
    - asyncio: the listener and the connection streams (``StreamWriter.start_tls`` for the seat's handshake)
    - ssl: TLS 1.3 with an external pre-shared key (``set_psk_*_callback``, Python 3.13 and later)
    - hmac, hashlib: HKDF-SHA256 of the key from the secret

Usage:
    class MyLinkServer(LinkServer):
        refusal_label = "MY_ROLE_LINK_REFUSED"

        async def dispatch(self, kind, header, reader, writer):
            writer.write(b'{"type":"ready"}\\n')

    server = MyLinkServer(log=print)
    server.secret = resume["link_secret"]
    await server.listen()          # prints the serving line, with proof=tls-psk
    suffix = await server.quiesce()

    # the owner's end: the proof, then the header line
    sock = open_owner_link(socket.create_connection((host, port), 3.0), secret)
    sock.sendall(encode_header({"type": "exec", ...}))

Notes:
    - ``MOTET_SEAT_LINK_PORT`` (default 7788) is the port; the host's
      ``SEAT_LINK_PORT`` in ``hosting/firecracker`` must equal it, and its
      ``LINK_PROOF`` this module's (a test keeps them equal).
    - The serving line names the proof (``proof=tls-psk``): a Firecracker
      host reads it from the marker and answers it in the seat's link, and
      an owner dials only a link that names it. Neither end falls back to
      plaintext.
    - A seat whose ``ssl`` has no pre-shared key support does not listen
      with a secret (``listen`` raises ``LinkProofUnavailable``), and a role
      that sets ``require_secret`` (the Firecracker workspace seat) does
      not listen without one.
    - An empty secret leaves the link in plaintext and open: a gated Docker
      workspace's Unix socket, which only its gate reaches (the gate holds
      the secret and speaks the proof on the bridge), and tests.
    - ``quiesce`` returns a suffix for the role's quiesce marker ("" by
      default); the golden cycle in ``motet.core.seat.entry`` prints the
      marker after its guest TCP flush.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import hmac
import json
import os
import socket
import ssl
from typing import Any, Callable, Dict, Optional, Set, Tuple

SEAT_LINK_PORT = int(os.environ.get("MOTET_SEAT_LINK_PORT", "7788"))
# One header frame from the owner (a warm handle carries its module and
# params in it).
MAX_HEADER_BYTES = 1 << 20
# The stream reader's line limit: a header up to MAX_HEADER_BYTES plus room
# for framing. asyncio's default is 64 KiB, which refused a larger header.
STREAM_LIMIT = MAX_HEADER_BYTES + (64 << 10)
# How often a queued owner hears it is still waiting for the link: well
# under the owner's own read timeout (the workspace client's shortest is 30 s).
LINK_WAIT_NOTICE_S = 10.0
# How long ``close_link`` waits for the listener's connections to finish
# closing before it drops the ones left.
LINK_CLOSE_WAIT_S = 2.0
# The protocol a seat with a secret speaks: its serving line and its link
# answer name it, and an owner dials only a link that does.
LINK_PROOF = "tls-psk"
# The pre-shared key's identity: a constant, and the one thing a listener
# without the secret learns.
PSK_IDENTITY = "motet-seat-link"
# HKDF-SHA256's salt and info for the pre-shared key: the key is the link's own, never the bare secret.
PSK_SALT = b"motet seat link"
PSK_INFO = b"tls-psk v1"
# How long the seat waits for an owner's handshake, and for a TLS close.
HANDSHAKE_TIMEOUT_S = 10.0
TLS_SHUTDOWN_TIMEOUT_S = 5.0

Log = Callable[[str], None]


class LinkProofUnavailable(RuntimeError):
    """This Python's ``ssl`` cannot speak the link's proof (no TLS 1.3 pre-shared keys)."""


class LinkNotServed(RuntimeError):
    """The link cannot serve: no secret where one is required, or its port is taken. The seat fails."""


def psk_key(secret: str) -> bytes:
    """The link's 32-byte pre-shared key from this life's secret: HKDF-SHA256 (RFC 5869) with the link's salt and info."""
    prk = hmac.new(PSK_SALT, secret.encode("utf-8"), hashlib.sha256).digest()
    return hmac.new(prk, PSK_INFO + b"\x01", hashlib.sha256).digest()


def psk_supported() -> bool:
    """Whether this Python's ``ssl`` has TLS 1.3 external pre-shared keys (3.13 and later, OpenSSL built with them)."""
    return bool(getattr(ssl, "HAS_PSK", False)) and hasattr(ssl.SSLContext, "set_psk_server_callback")


def _key(secret: str) -> bytes:
    if not secret:
        raise ValueError("the link's proof needs this life's secret")
    if not psk_supported():
        raise LinkProofUnavailable(
            f"this Python's ssl ({ssl.OPENSSL_VERSION}) has no TLS 1.3 pre-shared keys; the link does not serve")
    return psk_key(secret)


def server_context(secret: str) -> ssl.SSLContext:
    """The seat's TLS 1.3 context keyed on this life's secret, with no certificate: an owner without the key fails."""
    key = _key(secret)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    # Another identity gets no key, and its handshake fails.
    ctx.set_psk_server_callback(lambda identity: key if identity == PSK_IDENTITY else b"")
    return ctx


def client_context(secret: str) -> ssl.SSLContext:
    """The owner's TLS 1.3 context keyed on the seat's secret.

    No certificate authority is loaded and a certificate is required: a
    session keyed on the secret involves no certificate, so a listener
    that ignores the key and presents one fails verification instead of
    receiving the header (with ``CERT_NONE`` it would get it).
    """
    key = _key(secret)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.set_psk_client_callback(lambda hint: (PSK_IDENTITY, key))
    return ctx


def open_owner_link(sock: socket.socket, secret: str) -> ssl.SSLSocket:
    """The owner's end of the proof on a connected socket: the handshake keyed on ``secret``, nothing sent before it.

    Raises ``ssl.SSLError`` (an ``OSError``) when the listener does not
    hold the secret, speaks plaintext or presents a certificate; the
    socket is closed then.
    """
    try:
        tls = client_context(secret).wrap_socket(sock, server_side=False)
    except BaseException:
        sock.close()
        raise
    if tls.getpeercert(binary_form=True):  # a keyed session has no certificate; never reached with no CA loaded
        tls.close()
        raise ssl.SSLError("the seat presented a certificate; its link is keyed on the secret alone")
    return tls


def encode_header(header: Dict[str, Any]) -> bytes:
    """The owner's header line: ``header`` as one JSON line, sent inside the proven link (it carries no secret)."""
    return json.dumps(header).encode("utf-8") + b"\n"


async def read_header(reader: asyncio.StreamReader) -> Dict[str, Any]:
    """One JSON line, cut at ``MAX_HEADER_BYTES``; ``{}`` for an empty line."""
    line = (await reader.readline())[:MAX_HEADER_BYTES]
    return json.loads(line or b"{}")


async def answer(writer: asyncio.StreamWriter, message: Dict[str, Any]) -> None:
    """Send one JSON line to the owner."""
    writer.write(json.dumps(message).encode("utf-8") + b"\n")
    await writer.drain()


def print_log(message: str) -> None:
    """The default log: one flushed line on stdout (a container's log, a seat's console)."""
    print(message, flush=True)


def _drop(writer: asyncio.StreamWriter, *, abort: bool = False) -> None:
    """Close an owner's connection at quiesce: a proven (TLS) one, or one still in its handshake, is aborted.

    A TLS close waits for the owner's close_notify, which an owner that is
    not reading (one still sending its frames) never sends; the quiesce
    would wait out ``LINK_CLOSE_WAIT_S`` for it. Its request is cut either
    way. A plaintext one is closed.
    """
    transport = writer.transport
    if transport is None:
        return
    if abort or writer.get_extra_info("ssl_object") is not None:
        transport.abort()
    else:
        writer.close()


def _cut_handshake(writer: asyncio.StreamWriter) -> None:
    """End a connection still in its handshake: shut its socket down, so the handshake fails as it would on a peer
    that went (aborting the transport under ``start_tls`` leaves asyncio's stream without one)."""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass  # already gone


class LinkServer:
    """The seat's end of the link: the proof, admission and lifecycle; the role's protocol is ``dispatch``."""

    # Logged when a connection's proof fails (with ``mode=handshake`` and the reason).
    refusal_label = "LINK_REFUSED"
    # True: a second owner is taken too instead of being answered ``busy``; the role decides what each request
    # waits for (``await_turn``).
    queue_owners = False
    # True: the role never listens without this life's secret (the Firecracker workspace seat).
    require_secret = False

    def __init__(self, *, port: Optional[int] = None, log: Log = print_log) -> None:
        self.port = SEAT_LINK_PORT if port is None else int(port)
        self.log = log
        self.server: Optional[asyncio.AbstractServer] = None
        self.link: Optional[asyncio.StreamWriter] = None
        self._waiting: Set[asyncio.StreamWriter] = set()
        # Every connection ``serve`` holds, from its accept to its end, and the ones still in their handshake.
        self._conns: Set[asyncio.StreamWriter] = set()
        self._proving: Set[asyncio.StreamWriter] = set()
        # True between a wake's ``listen`` and the next quiesce: only then is a connection dispatched.
        self.admitting = False
        # True from a quiesce's first step to the next ``listen``: what a request was about to start is not started.
        self.paused = False
        # Minted by the host for this life of the seat and handed to the owner
        # in the ``link`` answer: the key both ends prove they hold before the
        # role sees a byte. Empty: plaintext and open (a gated workspace's Unix
        # socket, which only its gate reaches; tests).
        self.secret = ""
        self._tls: Optional[Tuple[str, ssl.SSLContext]] = None

    # --- the role's part ---

    async def dispatch(
        self, kind: Any, header: Dict[str, Any], reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Everything after the header."""
        raise NotImplementedError

    def refusal_context(self) -> str:
        """Extra ``key=value`` fields for the refusal line (a leading space each)."""
        return ""

    def on_unlinked(self) -> None:
        """Called after every admitted connection closes, whatever happened on it."""

    def announce_serving(self) -> None:
        """The serving line, once the listener is up."""
        self.log(f"LINK_SERVING port={self.port}{self.proof_suffix()}")

    def proof_suffix(self) -> str:
        """`` proof=tls-psk`` for a serving line while this life's link is keyed on a secret, else ""."""
        return f" proof={LINK_PROOF}" if self.secret else ""

    # --- the proof ---

    def tls_context(self) -> Optional[ssl.SSLContext]:
        """This life's server context (made once per secret); None when the link is plaintext (no secret)."""
        if not self.secret:
            return None
        if self._tls is None or self._tls[0] != self.secret:
            self._tls = (self.secret, server_context(self.secret))
        return self._tls[1]

    async def prove(self, writer: asyncio.StreamWriter) -> bool:
        """The seat's end of the proof: the handshake keyed on this life's secret; False (logged) when it fails.

        Nothing of the owner's is read before it, and a refused connection
        is never the role's: a wrong secret, a plaintext owner (its bytes
        are no handshake) and a stalled one all end here.
        """
        ctx = self.tls_context()
        if ctx is None:
            return True
        self._proving.add(writer)
        try:
            await writer.start_tls(ctx, ssl_handshake_timeout=HANDSHAKE_TIMEOUT_S,
                                   ssl_shutdown_timeout=TLS_SHUTDOWN_TIMEOUT_S)
        except (ssl.SSLError, OSError, asyncio.TimeoutError, EOFError) as exc:
            reason = getattr(exc, "reason", None) or type(exc).__name__
            self.log(f"{self.refusal_label}{self.refusal_context()} mode=handshake reason={reason}")
            return False
        finally:
            self._proving.discard(writer)
        return True

    # --- admission ---

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """One owner connection: the proof, the slot and the header, then the role's ``dispatch``.

        A queue role takes its turns later, in ``dispatch`` (``await_turn``),
        so a waiting owner has already sent its request. A connection is
        dispatched only while the seat admits: one accepted, or proven,
        after a quiesce began is dropped.
        """
        if not self.admitting:
            _drop(writer, abort=True)
            return
        self._conns.add(writer)
        try:
            await self._serve(reader, writer)
        finally:
            self._conns.discard(writer)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if not await self.prove(writer):
            writer.close()
            return
        if not self.admitting:  # a quiesce began during the handshake: this life is over
            _drop(writer, abort=True)
            self.log(f"{self.refusal_label}{self.refusal_context()} mode=quiesced")
            return
        if self.queue_owners:
            self._waiting.add(writer)
        elif self.link is not None:
            writer.write(b'{"type":"busy"}\n')
            await writer.drain()
            writer.close()
            return
        else:
            self.link = writer
        try:
            try:
                header = await read_header(reader)
            except (ValueError, asyncio.LimitOverrunError, asyncio.IncompleteReadError) as exc:
                # Too long, not JSON, or cut short: the owner gets a reason, not a closed link.
                await answer(writer, {"type": "error", "message": f"bad header: {exc}"[:500]})
                return
            if not isinstance(header, dict):
                await answer(writer, {"type": "error", "message": "bad header: not an object"})
                return
            header.pop("secret", None)  # the handshake is the proof; no header carries the secret on
            await self.dispatch(header.get("type"), header, reader, writer)
        finally:
            self._waiting.discard(writer)
            if self.link is writer:
                self.link = None
            writer.close()
            self.on_unlinked()

    def running(self, writer: asyncio.StreamWriter) -> None:
        """(A queue role) The request has its turns and runs: a quiesce no longer drops it with the waiting ones
        (``stop_admitting``), only with the links (``close_link``)."""
        self._waiting.discard(writer)

    async def await_turn(
        self, writer: Optional[asyncio.StreamWriter], lock: asyncio.Lock, *, until: Optional[float] = None,
    ) -> str:
        """(A queue role) Acquire ``lock`` for a connection's request: ``held``, ``late`` or ``gone``.

        ``held``: the caller holds it and releases it. ``late``: ``until``
        (the loop's clock) passed first. ``gone``: the owner went, or the
        seat stopped admitting. Waiters are served in arrival order. While one
        waits its owner is sent ``{"type": "waiting"}`` every
        ``LINK_WAIT_NOTICE_S``, so its read does not time out; a notice that
        cannot be sent means the owner went. ``writer`` None is a caller with
        no owner to tell.
        """
        loop = asyncio.get_running_loop()
        acquire = asyncio.ensure_future(lock.acquire())
        outcome = "gone"
        while True:
            left = LINK_WAIT_NOTICE_S if until is None else min(LINK_WAIT_NOTICE_S, max(0.0, until - loop.time()))
            done, _ = await asyncio.wait({acquire}, timeout=left)
            if done:
                break
            if until is not None and loop.time() >= until:
                outcome = "late"
                break
            if writer is None:
                continue
            try:
                await answer(writer, {"type": "waiting"})
            except (ConnectionError, OSError):
                break
        if not acquire.done():
            acquire.cancel()
            try:
                await acquire
            except asyncio.CancelledError:
                return outcome
            lock.release()  # granted as the wait ended
            return outcome
        if writer is not None and (writer.is_closing() or not self.admitting):
            lock.release()
            return "gone"
        return "held"

    # --- lifecycle ---

    async def listen(self) -> None:
        """Admit owners for this life; the first wake binds the port, later ones reuse the socket kept bound.

        Raises ``LinkNotServed`` before the serving line when the role needs
        a secret and has none or the port is taken (another process holds
        it), and ``LinkProofUnavailable`` when this Python cannot speak the
        proof: the seat fails rather than serve nothing, or serve in the clear.
        """
        if self.require_secret and not self.secret:
            raise LinkNotServed(f"the link on port {self.port} does not serve without this life's secret")
        self.tls_context()
        if self.server is None:
            try:
                self.server = await asyncio.start_server(self.serve, host="0.0.0.0", port=self.port,
                                                         limit=STREAM_LIMIT)
            except OSError as exc:
                if exc.errno == errno.EADDRINUSE:
                    self.log(f"LINK_PORT_TAKEN port={self.port}")
                    raise LinkNotServed(f"the link's port {self.port} is held by another process") from exc
                raise
        self.admitting, self.paused = True, False
        self.announce_serving()

    def stop_admitting(self) -> None:
        """The first step of a quiesce: no connection is dispatched from here, and those not yet running (in their
        handshake, or waiting their turn) are dropped."""
        self.admitting, self.paused = False, True
        for proving in list(self._proving):
            _cut_handshake(proving)
        for waiting in list(self._waiting):
            _drop(waiting)

    async def close_link(self) -> None:
        """Drop every connection (the owner's, the waiting ones, those in their handshake); the listener stays bound.

        The socket stays bound into the snapshot and across it, so the port
        is never free to another process in the guest. The wait for the
        connections to end is bounded: one left after ``LINK_CLOSE_WAIT_S``
        is aborted and logged.
        """
        self.stop_admitting()
        if self.link is not None:
            _drop(self.link)
            self.link = None
        conns = list(self._conns)
        for conn in conns:
            if conn not in self._proving:
                _drop(conn)
        if not conns:
            return
        closed = asyncio.gather(*(conn.wait_closed() for conn in conns), return_exceptions=True)
        try:
            await asyncio.wait_for(closed, LINK_CLOSE_WAIT_S)
        except asyncio.TimeoutError:
            for conn in conns:
                _drop(conn, abort=True)
            self.log(f"LINK_CLOSE_TIMEOUT port={self.port} waited_s={LINK_CLOSE_WAIT_S}")

    async def shutdown(self) -> None:
        """Close the link and the listener for good (a Docker container that stops; tests)."""
        await self.close_link()
        server, self.server = self.server, None
        if server is not None:
            server.close()
            server.abort_clients()

    async def quiesce(self) -> str:
        """Drop every connection for a snapshot, the listener kept bound; returns a suffix for the role's marker."""
        await self.close_link()
        return ""


__all__ = [
    "HANDSHAKE_TIMEOUT_S", "LINK_CLOSE_WAIT_S", "LINK_PROOF", "LINK_WAIT_NOTICE_S", "LinkNotServed",
    "LinkProofUnavailable", "LinkServer", "psk_key", "MAX_HEADER_BYTES", "PSK_IDENTITY", "SEAT_LINK_PORT", "STREAM_LIMIT", "answer", "client_context",
    "encode_header", "open_owner_link", "print_log", "psk_supported", "read_header", "server_context",
]
