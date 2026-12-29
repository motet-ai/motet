"""
Motet - Seat Link Layer Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    The link layer the linked seat roles share: the proof first (TLS 1.3
    keyed on the per-life secret: a wrong secret or a plaintext owner is
    refused at the handshake, logged with the role's label, and the owner
    sends nothing; a listener without the secret, or one that shows a
    certificate, gets no header and learns no secret), one owner at a time
    (``busy``), the header within its limit (``bad header``), the slot
    released on every path, and the role's ``dispatch`` reached only after
    all three. A seat that cannot speak the proof does not listen. A queue role (the workspace seat) admits later owners in
    arrival order once their request is read, telling them they wait, and
    frees the slot for an owner that went. Quiesce closes the owner's
    connection before it awaits the listener, and bounds that wait. The layer and the workspace link server import flat with no
    ``motet`` package, as a Docker workspace container runs them. The port
    equals the host's. The golden cycle flushes the guest's outbound TCP
    before it prints the quiesce marker with the role's suffix.

Dependencies:
    - motet.core.seat.link: LinkServer, the proof's contexts and ``open_owner_link``, encode_header, SEAT_LINK_PORT
    - cryptography: a throwaway certificate for a listener that ignores the key
    - motet.core.seat.entry: flush_guest_tcp, run_golden_cycle
    - subprocess (python -S from a flat directory), asyncio on 127.0.0.1:0

Usage:
    pytest tests/unit/seat/test_seat_link.py -q
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.seat import entry
from motet.core.seat import link as link_mod
from motet.core.seat.roles import MCP_SERVER, WORKSPACE

ROOT = Path(__file__).resolve().parents[3]


class _EchoServer(link_mod.LinkServer):
    """A trivial role: answers with what it was dispatched."""

    refusal_label = "TEST_LINK_REFUSED"

    def __init__(self) -> None:
        self.lines: List[str] = []
        super().__init__(port=0, log=self.lines.append)
        self.dispatched: List[Dict[str, Any]] = []
        self.unlinked = 0
        self.hold = asyncio.Event()

    def refusal_context(self) -> str:
        return " seat=t1"

    def on_unlinked(self) -> None:
        self.unlinked += 1

    async def dispatch(self, kind, header, reader, writer) -> None:
        self.dispatched.append(header)
        await link_mod.answer(writer, {"type": "ok", "kind": kind})
        if header.get("hold"):
            await self.hold.wait()


async def _talk(port: int, raw: bytes, secret: str = "") -> Dict[str, Any]:
    tls = link_mod.client_context(secret) if secret else None
    reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=tls)
    writer.write(raw)
    await writer.drain()
    answer = json.loads(await asyncio.wait_for(reader.readline(), 5))
    writer.close()
    return answer


@pytest.mark.asyncio
async def test_admission_proof_busy_bad_header_then_dispatch() -> None:
    server = _EchoServer()
    server.secret = "s3cret"
    await server.listen()
    port = server.server.sockets[0].getsockname()[1]
    try:
        assert server.lines == [f"LINK_SERVING port={server.port} proof=tls-psk"]
        # A wrong secret fails the handshake: refused and logged, never dispatched, never admitted.
        with pytest.raises((ssl.SSLError, ConnectionError)):  # the seat ends the handshake
            await _talk(port, link_mod.encode_header({"type": "x"}), secret="wrong")
        await asyncio.sleep(0.05)
        assert server.lines[-1] == "TEST_LINK_REFUSED seat=t1 mode=handshake reason=BINDER_DOES_NOT_VERIFY"
        # A plaintext owner (an old one, or one with no secret): its header is no handshake, and nothing answers it.
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(json.dumps({"type": "x", "secret": "s3cret"}).encode() + b"\n")
        await writer.drain()
        assert await asyncio.wait_for(reader.read(), 5) == b""
        writer.close()
        await asyncio.sleep(0.05)
        assert server.lines[-1] == "TEST_LINK_REFUSED seat=t1 mode=handshake reason=WRONG_VERSION_NUMBER"
        assert server.dispatched == [] and server.unlinked == 0
        # Too long, or not JSON, inside the proven link: a reason, not a closed link.
        bad = await _talk(port, b"not json\n", secret="s3cret")
        assert bad["type"] == "error" and bad["message"].startswith("bad header")
        huge = await _talk(port, b'{"type": "x", "pad": "' + b"y" * (link_mod.STREAM_LIMIT + 1024) + b'"}\n',
                           secret="s3cret")
        assert huge["type"] == "error" and "bad header" in huge["message"]
        assert server.dispatched == [] and server.link is None
        # Proven: dispatched with the header; a secret an old header still names goes no further.
        assert await _talk(port, link_mod.encode_header({"type": "x", "n": 1, "secret": "s3cret"}),
                           secret="s3cret") == {"type": "ok", "kind": "x"}
        assert server.dispatched == [{"type": "x", "n": 1}]
        # One owner at a time: a second connection is busy while the first is held.
        reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=link_mod.client_context("s3cret"))
        writer.write(link_mod.encode_header({"type": "x", "hold": True}))
        await writer.drain()
        await asyncio.wait_for(reader.readline(), 5)
        assert await _talk(port, link_mod.encode_header({"type": "x"}), secret="s3cret") == {"type": "busy"}
        server.hold.set()
        writer.close()
        await asyncio.sleep(0.1)
        # The slot is released after every admitted connection, whatever happened on it.
        assert server.link is None and server.unlinked == 4
        # A quiesce keeps the listener bound (no other process may take the port) and admits no one.
        bound = server.server
        assert await server.quiesce() == "" and server.server is bound and not server.admitting
    finally:
        if server.server is not None:
            server.server.close()


def _owner_dial(port: int, secret: str, header: Dict[str, Any]) -> str:
    """The owner's end as the workspace client runs it: the proof, then the header; what happened."""
    plain = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        tls = link_mod.open_owner_link(plain, secret)
    except OSError as exc:  # ssl.SSLError is one
        return f"refused: {getattr(exc, 'reason', None) or exc!r}"
    with tls:
        tls.sendall(link_mod.encode_header(header))
        return "sent"


class _Capture:
    """A listener that keeps every byte an owner sends it; with ``cert`` it answers TLS with that certificate.

    Without one it answers what a seat from before the proof answers a
    line it cannot read (``bad header``), and closes.
    """

    def __init__(self, cert: Any = None) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]
        self.got = b""
        self.cert = cert
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        conn, _ = self.sock.accept()
        conn.settimeout(5)
        try:
            if self.cert is not None:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.load_cert_chain(*self.cert)
                ctx.set_psk_server_callback(lambda identity: b"")  # does not know the key
                conn = ctx.wrap_socket(conn, server_side=True)
                while chunk := conn.recv(65536):
                    self.got += chunk
            else:
                self.got += conn.recv(65536)
                conn.sendall(b'{"type": "error", "message": "bad header"}\n')
        except (OSError, ssl.SSLError):
            pass
        finally:
            conn.close()
            self.sock.close()


def _throwaway_cert(tmp_path: Path) -> tuple:
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "impostor")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now)
            .not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256()))
    cert_path, key_path = tmp_path / "c.pem", tmp_path / "k.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return str(cert_path), str(key_path)


SECRET = "life-secret-0123456789abcdef"
VALUES = {"type": "exec", "intercepts": {"credentials": [{"value": "PERSONS-TOKEN-VALUE"}]}}


@pytest.mark.parametrize("certificate", [False, True], ids=["plaintext_listener", "listener_with_a_certificate"])
def test_a_listener_without_the_secret_gets_no_header_and_learns_no_secret(tmp_path: Path, certificate: bool) -> None:
    """A reused address or a stand-in: the owner's handshake fails before the header, and nothing secret leaves.

    A listener that ignores the key and presents a certificate is the one
    an owner that skips certificate checks would send the header to.
    """
    capture = _Capture(_throwaway_cert(tmp_path) if certificate else None)
    outcome = _owner_dial(capture.port, SECRET, VALUES)
    capture.thread.join(5)
    assert outcome.startswith("refused")
    if certificate:
        assert "CERTIFICATE_VERIFY_FAILED" in outcome
    assert SECRET.encode() not in capture.got and b"PERSONS-TOKEN-VALUE" not in capture.got
    assert b"intercepts" not in capture.got and b'"type"' not in capture.got
    if not certificate:
        assert capture.got and link_mod.PSK_IDENTITY.encode() in capture.got  # a ClientHello, and only that


@pytest.mark.asyncio
async def test_a_wrong_secret_fails_before_any_header_is_sent_and_the_right_one_carries_it() -> None:
    server = _EchoServer()
    server.secret = SECRET
    await server.listen()
    port = server.server.sockets[0].getsockname()[1]
    loop = asyncio.get_running_loop()
    try:
        refused = await loop.run_in_executor(None, _owner_dial, port, "another-life", VALUES)
        await asyncio.sleep(0.05)
        assert refused.startswith("refused") and server.dispatched == []
        assert server.lines[-1].startswith("TEST_LINK_REFUSED seat=t1 mode=handshake")
        assert await loop.run_in_executor(None, _owner_dial, port, SECRET, VALUES) == "sent"
        await asyncio.sleep(0.1)
        assert server.dispatched == [VALUES]
    finally:
        server.server.close()


@pytest.mark.asyncio
async def test_a_seat_that_cannot_speak_the_proof_does_not_listen(monkeypatch) -> None:
    monkeypatch.setattr(link_mod, "psk_supported", lambda: False)
    server = _EchoServer()
    server.secret = SECRET
    with pytest.raises(link_mod.LinkProofUnavailable):
        await server.listen()
    assert server.server is None and server.lines == []
    with pytest.raises(link_mod.LinkProofUnavailable):
        link_mod.client_context(SECRET)


class _QueueServer(link_mod.LinkServer):
    """A queue role: reads one line of request, waits its turn, answers in turn order."""

    queue_owners = True

    def __init__(self) -> None:
        super().__init__(port=0, log=lambda _line: None)
        self.order: List[int] = []
        self.release = asyncio.Event()
        self.turn = asyncio.Lock()

    async def dispatch(self, kind, header, reader, writer) -> None:
        await reader.readline()  # the request's body, read before the turn
        if await self.await_turn(writer, self.turn) != "held":
            return
        try:
            self.running(writer)
            self.order.append(header["n"])
            if header.get("hold"):
                await self.release.wait()
            await link_mod.answer(writer, {"type": "ok", "n": header["n"]})
        finally:
            self.turn.release()


async def _open(port: int, header: Dict[str, Any]):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(link_mod.encode_header(header) + b"body\n")
    await writer.drain()
    return reader, writer


async def _lines_until_answer(reader) -> List[Dict[str, Any]]:
    lines: List[Dict[str, Any]] = []
    while True:
        line = json.loads(await asyncio.wait_for(reader.readline(), 5))
        lines.append(line)
        if line["type"] != "waiting":
            return lines


@pytest.mark.asyncio
async def test_a_queue_role_admits_waiting_owners_in_arrival_order(monkeypatch) -> None:
    monkeypatch.setattr(link_mod, "LINK_WAIT_NOTICE_S", 0.05)
    server = _QueueServer()
    await server.listen()
    port = server.server.sockets[0].getsockname()[1]
    try:
        first = await _open(port, {"type": "x", "n": 1, "hold": True})
        await asyncio.sleep(0.05)
        second = await _open(port, {"type": "x", "n": 2})
        await asyncio.sleep(0.02)
        third = await _open(port, {"type": "x", "n": 3})
        await asyncio.sleep(0.2)
        assert server.order == [1]
        server.release.set()
        got = [await _lines_until_answer(r) for r, _w in (first, second, third)]
        assert [lines[-1] for lines in got] == [{"type": "ok", "n": n} for n in (1, 2, 3)]
        # The later owners heard they were waiting; their reads never went silent.
        assert {"type": "waiting"} in got[1] and {"type": "waiting"} in got[2]
        assert server.order == [1, 2, 3]
        for _r, w in (first, second, third):
            w.close()
        await asyncio.sleep(0.05)
        assert not server.turn.locked()
    finally:
        server.server.close()


@pytest.mark.asyncio
async def test_a_queue_role_frees_the_turn_for_an_owner_that_went_and_quiesce_closes_waiters(monkeypatch) -> None:
    monkeypatch.setattr(link_mod, "LINK_WAIT_NOTICE_S", 0.05)
    server = _QueueServer()
    await server.listen()
    port = server.server.sockets[0].getsockname()[1]
    try:
        holder = await _open(port, {"type": "x", "n": 1, "hold": True})
        await asyncio.sleep(0.05)
        _gone_reader, gone = await _open(port, {"type": "x", "n": 2})
        await asyncio.sleep(0.05)
        gone.close()  # the owner gives up while it waits
        await asyncio.sleep(0.2)
        server.release.set()
        assert (await _lines_until_answer(holder[0]))[-1] == {"type": "ok", "n": 1}
        holder[1].close()
        await asyncio.sleep(0.1)
        assert server.order == [1] and not server.turn.locked()
        # A waiter at quiesce is closed with the link, and never runs.
        server.release.clear()
        held = await _open(port, {"type": "x", "n": 3, "hold": True})
        await asyncio.sleep(0.05)
        waiter_reader, _waiter = await _open(port, {"type": "x", "n": 4})
        await asyncio.sleep(0.05)
        assert await server.quiesce() == ""
        server.release.set()
        rest = await asyncio.wait_for(waiter_reader.read(), 5)
        assert all(json.loads(line)["type"] == "waiting" for line in rest.splitlines() if line)
        await asyncio.sleep(0.1)
        assert server.order == [1, 3]
        held[1].close()
    finally:
        if server.server is not None:
            server.server.close()


@pytest.mark.asyncio
async def test_quiesce_ends_with_the_owner_still_connected_and_bounds_its_wait_for_the_connections(monkeypatch) -> None:
    server = _EchoServer()
    await server.listen()
    port = server.server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(link_mod.encode_header({"type": "x", "hold": True}))
    assert json.loads(await asyncio.wait_for(reader.readline(), 5)) == {"type": "ok", "kind": "x"}
    # The owner's connection closes: quiesce ends, and the owner reads the end.
    assert await asyncio.wait_for(server.quiesce(), 1) == ""
    assert server.link is None
    assert await asyncio.wait_for(reader.read(), 5) == b""
    writer.close()
    assert not [line for line in server.lines if line.startswith("LINK_CLOSE_TIMEOUT")]

    # A connection that never reports closed is aborted after the wait, and logged.
    monkeypatch.setattr(link_mod, "LINK_CLOSE_WAIT_S", 0.05)
    stuck = _EchoServer()
    await stuck.listen()
    port = stuck.server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(link_mod.encode_header({"type": "x", "hold": True}))
    await asyncio.wait_for(reader.readline(), 5)
    [conn] = list(stuck._conns)
    aborted: List[bool] = []

    async def _never() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(conn, "wait_closed", _never)
    real_abort = conn.transport.abort
    monkeypatch.setattr(conn.transport, "abort", lambda: (aborted.append(True), real_abort())[1])
    assert await asyncio.wait_for(stuck.quiesce(), 1) == ""
    assert aborted
    assert [line for line in stuck.lines if line.startswith("LINK_CLOSE_TIMEOUT")] == [
        f"LINK_CLOSE_TIMEOUT port={stuck.port} waited_s=0.05"]
    writer.close()
    for done in (server, stuck):
        await done.shutdown()


@pytest.mark.asyncio
async def test_a_connection_still_in_its_handshake_at_quiesce_is_dropped_and_never_dispatched() -> None:
    """The review's probe: connect, quiesce, then finish the handshake. Nothing of that life may run after its quiesce."""
    server = _EchoServer()
    server.secret = SECRET
    await server.listen()
    port = server.server.sockets[0].getsockname()[1]
    loop = asyncio.get_running_loop()
    plain = socket.create_connection(("127.0.0.1", port), timeout=5)
    for _ in range(100):  # the seat holds it, in its handshake
        if server._proving:
            break
        await asyncio.sleep(0.01)
    assert server._proving
    assert await asyncio.wait_for(server.quiesce(), 3) == ""

    def finish() -> str:
        try:
            tls = link_mod.open_owner_link(plain, SECRET)
            tls.sendall(link_mod.encode_header({"type": "exec", "intercepts": {"credentials": []}}))
            return tls.recv(100).decode() or "closed"
        except OSError as exc:
            return f"refused: {type(exc).__name__}"

    outcome = await loop.run_in_executor(None, finish)
    await asyncio.sleep(0.05)
    assert server.dispatched == [] and "ok" not in outcome
    # A connection proven after a quiesce began (the race the abort can lose) is dropped too.
    server.admitting = True
    real_prove = server.prove

    async def slow_prove(writer):
        proven = await real_prove(writer)
        server.admitting = False  # the quiesce began while it proved
        return proven

    server.prove = slow_prove
    late = await loop.run_in_executor(None, lambda: _owner_dial(port, SECRET, {"type": "exec"}))
    await asyncio.sleep(0.05)
    assert late == "sent" and server.dispatched == []
    assert server.lines[-1] == "TEST_LINK_REFUSED seat=t1 mode=quiesced"
    await server.shutdown()


@pytest.mark.asyncio
async def test_the_listener_stays_bound_across_a_quiesce_and_a_taken_port_fails_the_seat() -> None:
    """Between lives the port is never free: another process in the guest cannot listen in the seat's place."""
    server = _EchoServer()
    server.secret = SECRET
    await server.listen()
    port = server.server.sockets[0].getsockname()[1]
    await server.quiesce()
    squatter = socket.socket()
    with pytest.raises(OSError):
        squatter.bind(("0.0.0.0", port))
    squatter.close()
    # Not admitting: a connection during the pause is dropped before its handshake.
    refused = await asyncio.get_running_loop().run_in_executor(None, lambda: _owner_dial(port, SECRET, {"type": "x"}))
    assert refused.startswith("refused") and server.dispatched == []
    # The next life admits again on the same socket, under its own secret.
    bound = server.server
    server.secret = "next-life"
    await server.listen()
    assert server.server is bound
    assert await asyncio.get_running_loop().run_in_executor(None, lambda: _owner_dial(port, "next-life",
                                                                                       {"type": "x"})) == "sent"
    await asyncio.sleep(0.05)
    assert server.dispatched == [{"type": "x"}]
    await server.shutdown()

    # A port another process holds: the seat fails before its serving line, never serving nothing.
    holder = socket.socket()
    holder.bind(("0.0.0.0", 0))
    holder.listen()
    taken = _EchoServer()
    taken.port = holder.getsockname()[1]
    taken.secret = SECRET
    try:
        with pytest.raises(link_mod.LinkNotServed):
            await taken.listen()
    finally:
        holder.close()
    assert taken.lines == [f"LINK_PORT_TAKEN port={taken.port}"]


@pytest.mark.asyncio
async def test_a_role_that_requires_a_secret_never_listens_without_one() -> None:
    server = _EchoServer()
    server.require_secret = True
    with pytest.raises(link_mod.LinkNotServed):
        await server.listen()
    assert server.server is None and server.lines == []


def test_the_key_is_derived_from_the_secret_not_the_secret_itself() -> None:
    import hashlib
    import hmac

    key = link_mod.psk_key("s")
    prk = hmac.new(b"motet seat link", b"s", hashlib.sha256).digest()
    assert key == hmac.new(prk, b"tls-psk v1\x01", hashlib.sha256).digest() and len(key) == 32
    assert key != b"s" and link_mod.psk_key("t") != key


@pytest.mark.asyncio
async def test_quiesce_drops_a_proven_owner_that_is_not_reading_at_once() -> None:
    """A TLS close waits for the owner's close_notify; an owner still sending never sends one, so it is aborted."""
    server = _EchoServer()
    server.secret = SECRET
    await server.listen()
    port = server.server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=link_mod.client_context(SECRET))
    writer.write(link_mod.encode_header({"type": "x", "hold": True}))
    assert json.loads(await asyncio.wait_for(reader.readline(), 5)) == {"type": "ok", "kind": "x"}
    loop = asyncio.get_running_loop()
    started = loop.time()
    assert await asyncio.wait_for(server.quiesce(), 3) == ""  # the owner reads nothing meanwhile
    assert loop.time() - started < 1.0 and server.link is None
    assert not [line for line in server.lines if line.startswith("LINK_CLOSE_TIMEOUT")]
    writer.close()


def test_the_header_carries_no_secret_and_the_owner_needs_one() -> None:
    assert json.loads(link_mod.encode_header({"type": "x"})) == {"type": "x"}
    with pytest.raises(ValueError):
        link_mod.client_context("")
    ctx = link_mod.client_context("s")
    # No certificate authority, and one required: a certificate handshake can never stand in for the key.
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.cert_store_stats()["x509_ca"] == 0
    assert ctx.minimum_version == ctx.maximum_version == ssl.TLSVersion.TLSv1_3


def test_the_layer_and_the_workspace_server_import_flat_without_motet(tmp_path: Path) -> None:
    """A Docker workspace container has no motet package: the six files sit side by side there."""
    shutil.copyfile(ROOT / "motet/core/seat/link.py", tmp_path / "_seat_link.py")
    shutil.copyfile(ROOT / "motet/core/seat/workspace_server.py", tmp_path / "_workspace_server.py")
    shutil.copyfile(ROOT / "motet-sdk/src/motet_sdk/process/runner.py", tmp_path / "_process_runner.py")
    shutil.copyfile(ROOT / "motet-sdk/src/motet_sdk/process/managed.py", tmp_path / "_process_managed.py")
    shutil.copyfile(ROOT / "motet-sdk/src/motet_sdk/link/relay.py", tmp_path / "_link_relay.py")
    shutil.copyfile(ROOT / "motet-sdk/src/motet_sdk/process/delivered.py", tmp_path / "_process_delivered.py")
    probe = (
        "import importlib.util, sys\n"
        "assert importlib.util.find_spec('motet') is None, 'motet is importable'\n"
        "import _workspace_server as w\n"
        "assert issubclass(w.WorkspaceLinkServer, w._link.LinkServer)\n"
        "assert w.run_call.__module__ == '_process_runner'\n"
        "assert w.ManagedProcess.__module__ == '_process_managed'\n"
        "assert w._relay.__name__ == '_link_relay'\n"
        "assert w.DeliveredFiles.__module__ == '_process_delivered'\n"
        "assert w._link.psk_supported(), 'no TLS 1.3 pre-shared keys'\n"
        "w._link.server_context('s'); w._link.client_context('s')\n"
        "print(w._link.SEAT_LINK_PORT)\n"
    )
    # -E: the probe sees no PYTHONPATH, as the container has none; -S: no site packages.
    result = subprocess.run([sys.executable, "-S", "-E", "-c", probe], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "7788"


def test_the_serving_lines_name_the_proof_and_a_docker_workspace_on_the_bridge_never_serves_without_it(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    """The Firecracker host reads ``proof=`` off the serving marker; a Docker container listens only with a secret."""
    from motet.core.seat import workspace as fc_workspace
    from motet.core.seat import workspace_gate as gate_mod
    from motet.core.seat import workspace_server as server_mod

    marks: List[str] = []
    monkeypatch.setattr(fc_workspace, "_mark", lambda line, **_: marks.append(line))
    seat = fc_workspace._WorkspaceSeat.__new__(fc_workspace._WorkspaceSeat)
    seat.port, seat.secret = 7788, "life"
    seat.announce_serving()
    seat.secret = ""
    seat.announce_serving()
    assert marks == ["WORKSPACE_SERVING port=7788 proof=tls-psk", "WORKSPACE_SERVING port=7788"]

    import tempfile

    net_dir = tempfile.mkdtemp(prefix="g", dir="/tmp")  # a Unix socket's path is short (macOS: 104 bytes)

    async def gate_line() -> None:
        gate = gate_mod.WorkspaceGate({"mode": "none"}, secret="life", net_dir=net_dir, port=0)
        await gate.listen()
        await gate.close()

    try:
        asyncio.run(gate_line())
    finally:
        shutil.rmtree(net_dir, ignore_errors=True)
    assert re.search(r"^WORKSPACE_GATE_SERVING port=\d+ proof=tls-psk$", capsys.readouterr().out, re.M)

    monkeypatch.setattr(server_mod, "become_subreaper", lambda: None)
    monkeypatch.delenv(server_mod.GATED_ENV, raising=False)
    monkeypatch.delenv("MOTET_WORKSPACE_LINK_SECRET", raising=False)
    monkeypatch.setattr(server_mod.asyncio, "run", lambda *_a: pytest.fail("listened without the link's secret"))
    assert server_mod.main() == 2
    assert "WORKSPACE_LINK_NO_SECRET" in capsys.readouterr().out


def test_the_gates_files_run_flat_and_a_refused_request_reaches_the_tenants_seat_log(tmp_path: Path) -> None:
    """A Docker workspace's gate has no motet package either, and it is where the proxy's refusals are logged.

    The whole set a workspace container and its gate are given is copied
    as the backend copies it, and the gate logs one refused request: the
    line must land in the seat's inbox, as it does from a Firecracker
    guest, which holds the whole runtime.
    """
    from motet.core.distributed.seats import backends_docker

    flat = tmp_path / "link"
    flat.mkdir()
    for source in backends_docker._workspace_link_files():
        shutil.copyfile(source, flat / backends_docker._CONTAINER_FILE_NAMES[os.path.basename(source)])
    inbox, net = tmp_path / "inbox", tmp_path / "net"
    inbox.mkdir()
    net.mkdir()
    probe = (
        "import importlib.util, os\n"
        "for name in ('motet', 'motet_sdk'):\n"
        "    assert importlib.util.find_spec(name) is None, name + ' is importable'\n"
        "import _workspace_gate as g\n"
        "gate = g.WorkspaceGate({'mode': 'hosts', 'hosts': ['example.com']}, net_dir=os.environ['NET_DIR'])\n"
        "gate._log('warning', 'bundle_egress_refused', host='evil.example', port=443, method='CONNECT',\n"
        "          status=403, reason='evil.example is not allowed')\n"
        "assert g.tenant_log.flush(), g.tenant_log.stats\n"
        "assert g.tenant_log.stats['errors'] == 0, g.tenant_log.stats\n"
    )
    env = {"MOTET_TENANT_LOG_DIR": str(inbox), "NET_DIR": str(net), "PATH": os.environ.get("PATH", "")}
    result = subprocess.run([sys.executable, "-S", "-E", "-c", probe], cwd=flat, env=env, capture_output=True,
                            text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    [day_file] = list(inbox.iterdir())
    [line] = [json.loads(row) for row in day_file.read_text().splitlines()]
    assert (line["source"], line["stream"]) == ("egress", "stderr")
    assert line["line"] == "egress refused: CONNECT evil.example:443 (403 evil.example is not allowed)"
    # The same refusal is the row the workspace's server names in the call's answer.
    [row] = [json.loads(r) for r in (net / "refused.jsonl").read_text().splitlines()]
    assert (row["host"], row["port"], row["reason"]) == ("evil.example", 443, "evil.example is not allowed")


def test_the_link_port_equals_the_hosts() -> None:
    """Hosting does not import Motet, so it has its own constant; the two must agree."""
    vm = (ROOT / "hosting/firecracker/src/motet_firecracker/vm.py").read_text()
    host_port = int(re.search(r"^SEAT_LINK_PORT = (\d+)$", vm, re.M).group(1))
    assert host_port == link_mod.SEAT_LINK_PORT == 7788


def test_the_guest_tcp_flush_resets_what_is_not_to_the_host(monkeypatch) -> None:
    """A keep-alive connection frozen into the snapshot hangs the child after a
    warm restore (dev-ec2: github-mcp-server, [UNREPLIED] flow to api.github.com)."""
    runs: list = []
    lines: list = []
    monkeypatch.setattr(entry, "_log", lines.append)
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: runs.append(argv) or SimpleNamespace(
        returncode=0, stdout="ESTAB 0 0 192.168.127.2:43202 140.82.114.6:443\n", stderr=""))
    assert entry.flush_guest_tcp() == 1
    assert runs == [["ss", "-K", "-H", "-t", "-n", "state", "established", "not", "dst", "192.168.127.1/32"]]
    assert lines == ["GUEST_TCP_FLUSHED killed=1"]


def test_the_guest_tcp_flush_without_ss_is_logged_not_fatal(monkeypatch) -> None:
    lines: list = []
    monkeypatch.setattr(entry, "_log", lines.append)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("ss")))
    assert entry.flush_guest_tcp() == -1
    assert lines and lines[0].startswith("GUEST_TCP_FLUSH_FAILED")


class _Stop(Exception):
    pass


@pytest.mark.parametrize("role,suffix", [(MCP_SERVER, ""), (WORKSPACE, "supervisor=alive")])
def test_the_golden_cycle_binds_on_wake_and_flushes_before_the_quiesce_marker(monkeypatch, role, suffix) -> None:
    """One life: golden marker, the secret and on_wake from the resume, listen, hibernate, quiesce, flush, marker."""
    events: list = []
    resumes = iter([{"link_secret": "sec", "seat_id": "mcp_1"}])

    def _poll(url, *, label):
        events.append(("poll", label))
        try:
            return next(resumes)
        except StopIteration:
            raise _Stop()

    class _Server:
        secret = ""

        async def listen(self):
            events.append(("listen", self.secret))

        async def quiesce(self):
            events.append(("quiesce",))
            return suffix

    monkeypatch.setattr(entry, "_poll_json", _poll)
    monkeypatch.setattr(entry, "_mark", lambda line, **_: events.append(("mark", line)))
    monkeypatch.setattr(entry, "_log", lambda line: events.append(("log", line)))
    armed: List[bool] = []
    monkeypatch.setattr(entry, "_arm_hibernate",
                        lambda event, loop, *, sync_first: (armed.append(sync_first), loop.call_soon(event.set), {})[-1])
    monkeypatch.setattr(entry, "flush_guest_tcp", lambda: events.append(("flush",)))
    monkeypatch.setattr(entry, "_guest_mem_summary", lambda: "cached_mib=12 memfree_mib=34")
    # The run's usage is read from /proc and the cgroup, which only Linux has: fixed here on every host.
    monkeypatch.setattr(entry, "_seat_usage_summary", lambda: "peak_mib=56 oom_kills=0")
    monkeypatch.setattr(entry, "_apply_wall_clock", lambda payload, *, source: None)
    monkeypatch.setattr(entry, "drop_page_cache_for_snapshot", lambda: events.append(("drop",)))
    with pytest.raises(_Stop):
        entry.run_golden_cycle(_Server(), role, {"seat_id": "fallback"}, on_wake=lambda r: events.append(("wake", r["seat_id"])) or " k=v")
    waiting = f"{role.quiesce_marker.split()[0]} waiting_for_resume"
    assert events == [
        ("mark", f"{role.golden_marker} waiting_for_resume"),
        ("poll", waiting),
        ("wake", "mcp_1"),
        ("log", f"SEAT_SET seat_id=mcp_1 role={role.name} k=v"),
        ("listen", "sec"),
        ("quiesce",),
        ("flush",),
        ("drop",),
        ("mark", " ".join(p for p in (role.quiesce_marker, suffix, "cached_mib=12 memfree_mib=34 peak_mib=56 oom_kills=0") if p)),
        ("poll", waiting),
    ]
    assert armed == [role.has_volume]  # a volume seat syncs as soon as the request is seen


@pytest.mark.parametrize("sync_first,order", [(True, ["sync", "quiesce_begins"]), (False, ["quiesce_begins"])])
def test_the_hibernate_watcher_syncs_before_the_quiesce_it_starts(monkeypatch, sync_first, order) -> None:
    """A quiesce that stalls never reaches its own sync, and the host then ends the VM: the watcher's thread syncs
    first, so what was written before the request is on the volume."""
    events: List[str] = []
    seen = threading.Event()

    class _Loop:
        def call_soon_threadsafe(self, set_event) -> None:
            events.append("quiesce_begins")
            seen.set()

    monkeypatch.setattr(entry.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(b'{"hibernate": true}'))
    monkeypatch.setattr(entry.os, "sync", lambda: events.append("sync"))
    monkeypatch.setattr(entry, "_log", lambda line: None)
    entry._arm_hibernate(SimpleNamespace(set=lambda: None), _Loop(), sync_first=sync_first)
    assert seen.wait(5.0)
    assert events == order


@pytest.fixture()
def slot_server(tmp_path, monkeypatch):
    """The slot's real server over a slot directory, which the guest's polls and markers go to; the directory."""
    from functools import partial

    monkeypatch.syspath_prepend(str(ROOT / "hosting" / "firecracker" / "src"))
    from motet_firecracker.identity_server import IdentityHTTPServer, _QuietHandler

    with IdentityHTTPServer(("127.0.0.1", 0), partial(_QuietHandler, directory=str(tmp_path))) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        monkeypatch.setattr(entry, "RESUME_URL", f"{base}/resume.json")
        monkeypatch.setattr(entry, "HIBERNATE_URL", f"{base}/hibernate.json")
        monkeypatch.setattr(entry, "MARKER_URL", f"{base}/marker")
        monkeypatch.setattr(entry, "HIBERNATE_POLL_S", 0.02)
        yield tmp_path
        server.shutdown()


def _serve_file(slot_dir, name: str, payload: Dict[str, Any]) -> None:
    tmp = slot_dir / f"{name}.tmp"
    tmp.write_text(json.dumps(payload))
    tmp.replace(slot_dir / name)


def _markers(slot_dir, needle: str) -> List[str]:
    path = slot_dir / "markers.log"
    return [line for line in path.read_text().splitlines() if needle in line] if path.exists() else []


def _until(check, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.01)
    return bool(check())


@pytest.mark.parametrize("role,answers", [(WORKSPACE, True), (MCP_SERVER, False)])
def test_a_guest_left_quiesced_by_a_failed_hibernate_answers_the_hosts_next_request(
        slot_server, monkeypatch, role, answers) -> None:
    """The host quiesced this guest, could not write its memory file and now stops it: a new ``hibernate.json`` and a
    wait for the marker. A volume seat syncs and marks again, once per request; the request it already answered, still
    served, is not a new one. A seat with no volume has nothing to write."""
    lives: List[str] = []
    quiesces: List[str] = []
    synced: List[int] = []
    ended: List[BaseException] = []

    class _Server:
        secret = ""

        async def listen(self):
            lives.append(self.secret)
            if self.secret == "life-2":
                raise _Stop()

        async def quiesce(self):
            quiesces.append(self.secret)
            return "processes=1"

    monkeypatch.setattr(entry, "_log", lambda line: None)
    monkeypatch.setattr(entry, "flush_guest_tcp", lambda: None)
    monkeypatch.setattr(entry, "drop_page_cache_for_snapshot", lambda: None)
    monkeypatch.setattr(entry, "_quiesce_summary", lambda: "")
    monkeypatch.setattr(entry, "_apply_wall_clock", lambda payload, *, source: None)
    monkeypatch.setattr(entry, "_apply_lifecycle_stamps", lambda payload: None)
    monkeypatch.setattr(entry.os, "sync", lambda: synced.append(len(_markers(slot_server, role.quiesce_marker))))

    def _guest() -> None:
        try:
            entry.run_golden_cycle(_Server(), role, {"seat_id": "s"})
        except _Stop as exc:
            ended.append(exc)

    _serve_file(slot_server, "resume.json", {"link_secret": "life-1", "seat_id": "s"})
    guest = threading.Thread(target=_guest, daemon=True)
    guest.start()
    assert _until(lambda: lives == ["life-1"])
    (slot_server / "resume.json").unlink()
    _serve_file(slot_server, "hibernate.json", {"hibernate": True, "unix_time": 1.0})
    assert _until(lambda: len(_markers(slot_server, role.quiesce_marker)) == 1)
    time.sleep(0.2)
    assert len(_markers(slot_server, role.quiesce_marker)) == 1  # the same request, still served

    _serve_file(slot_server, "hibernate.json", {"hibernate": True, "unix_time": 2.0})
    if answers:
        assert _until(lambda: len(_markers(slot_server, role.quiesce_marker)) == 2)
        assert synced == [0, 1]  # its disks first, each time, then the marker
        assert _markers(slot_server, role.quiesce_marker)[1].endswith("processes=1")
    time.sleep(0.2)
    assert len(_markers(slot_server, role.quiesce_marker)) == (2 if answers else 1)
    assert quiesces == ["life-1"]

    # A wake ends the watch: the next life's request is that life's own.
    (slot_server / "hibernate.json").unlink()
    _serve_file(slot_server, "resume.json", {"link_secret": "life-2", "seat_id": "s"})
    guest.join(5.0)
    assert not guest.is_alive() and len(ended) == 1 and lives == ["life-1", "life-2"]
    assert _until(lambda: not [t for t in threading.enumerate() if t.name == "fc-hibernate-again"])


def test_a_lifes_markers_are_signed_under_its_marker_key_and_the_host_checks_the_same_formula(monkeypatch) -> None:
    """The host takes a workspace's marker only when it is signed: its processes can post to the endpoint, never sign.

    The vector is pinned on both sides (``hosting/firecracker/tests/test_running_link.py``): hosting does not import
    Motet, so the two implementations must agree on it.
    """
    import hashlib
    import hmac

    line = entry.sign_marker("WORKSPACE_SERVING port=7788 proof=tls-psk", "k", 1)
    assert line == "WORKSPACE_SERVING port=7788 proof=tls-psk n=1 mac=90d29c4cecb16d44bf17bd787a3f107d"
    assert hmac.new(b"k", b"1|WORKSPACE_SERVING port=7788 proof=tls-psk", hashlib.sha256).hexdigest()[:32] in line
    printed: list = []
    posted: list = []
    monkeypatch.setattr(entry, "_log", printed.append)

    class _Answer:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(entry.urllib.request, "urlopen", lambda req, timeout: posted.append(req.data.decode()) or _Answer())
    try:
        entry.set_marker_key("k")
        entry._mark("WORKSPACE_SERVING port=7788 proof=tls-psk")
        entry._mark("WORKSPACE_QUIESCED sockets_closed")
        entry.set_marker_key("")
        entry._mark("WORKSPACE_GOLDEN_READY waiting_for_resume")
    finally:
        entry.set_marker_key("")
    assert printed == posted  # the console and the slot channel carry the same line
    assert printed[0] == "WORKSPACE_SERVING port=7788 proof=tls-psk n=1 mac=90d29c4cecb16d44bf17bd787a3f107d"
    assert printed[1] == entry.sign_marker("WORKSPACE_QUIESCED sockets_closed", "k", 2)  # the counter moves on
    assert printed[2] == "WORKSPACE_GOLDEN_READY waiting_for_resume"  # no key: unsigned


def test_the_golden_cycle_takes_each_lifes_marker_key_from_its_wake_payload(monkeypatch) -> None:
    keys: list = []
    resumes = iter([{"link_secret": "a", "marker_key": "k1", "seat_id": "s"}, {"link_secret": "b", "seat_id": "s"}])

    def _poll(url, *, label):
        try:
            return next(resumes)
        except StopIteration:
            raise _Stop()

    class _Server:
        secret = ""

        async def listen(self):
            keys.append(entry._MARKER_KEY[0])

        async def quiesce(self):
            return ""

    monkeypatch.setattr(entry, "_poll_json", _poll)
    monkeypatch.setattr(entry, "_mark", lambda line, **_: None)
    monkeypatch.setattr(entry, "_log", lambda line: None)
    monkeypatch.setattr(entry, "_arm_hibernate", lambda event, loop, **_: loop.call_soon(event.set) and {})
    monkeypatch.setattr(entry, "flush_guest_tcp", lambda: None)
    monkeypatch.setattr(entry, "_quiesce_summary", lambda: "")
    monkeypatch.setattr(entry, "_apply_wall_clock", lambda payload, *, source: None)
    monkeypatch.setattr(entry, "drop_page_cache_for_snapshot", lambda: None)
    try:
        with pytest.raises(_Stop):
            entry.run_golden_cycle(_Server(), WORKSPACE, {"seat_id": "s"})
    finally:
        entry.set_marker_key("")
    assert keys == ["k1", ""]  # a payload with none (an older host) signs nothing


def test_a_restored_life_resets_outbound_tcp_before_the_owner_attaches(monkeypatch) -> None:
    """A child can reconnect between the flush and the snapshot; the next life flushes again
    right after the resume, before on_wake and listen, so a stale socket errors at once."""
    from motet.core.seat.roles import MCP_SERVER

    events: list = []
    resumes = iter([{"link_secret": "a", "seat_id": "s"}, {"link_secret": "b", "seat_id": "s"}])

    def _poll(url, *, label):
        try:
            return next(resumes)
        except StopIteration:
            raise _Stop()

    class _Server:
        secret = ""

        async def listen(self):
            events.append(("listen", self.secret))

        async def quiesce(self):
            return ""

    monkeypatch.setattr(entry, "_poll_json", _poll)
    monkeypatch.setattr(entry, "_mark", lambda line, **_: None)
    monkeypatch.setattr(entry, "_log", lambda line: events.append(("log", line.split()[0])))
    monkeypatch.setattr(entry, "_arm_hibernate", lambda event, loop, **_: loop.call_soon(event.set) and {})
    monkeypatch.setattr(entry, "flush_guest_tcp", lambda: events.append(("flush",)))
    monkeypatch.setattr(entry, "_guest_mem_summary", lambda: "")
    monkeypatch.setattr(entry, "drop_page_cache_for_snapshot", lambda: None)
    monkeypatch.setattr(entry, "_apply_wall_clock", lambda payload, *, source: None)
    with pytest.raises(_Stop):
        entry.run_golden_cycle(_Server(), MCP_SERVER, {"seat_id": "s"})
    second_life = events[events.index(("log", "RESUME_SEEN")):]
    assert second_life[:4] == [("log", "RESUME_SEEN"), ("flush",), ("log", "SEAT_SET"), ("listen", "b")]


def test_every_life_of_a_linked_role_takes_the_lifecycle_stamps_and_the_hosts_clock(monkeypatch) -> None:
    """An MCP server or workspace seat never runs ``_apply_seat``: without the stamps its tenant
    log stayed off, and without the clock its lines read 400 s old (dev-ovh, 2026-10-07)."""
    from motet.core.seat import tenant_log

    for name in ("MOTET_SEAT_LIFECYCLE_BACKEND", "MOTET_SEAT_LIFECYCLE_SHELF", "MOTET_SEAT_LIFECYCLE_SNAPSHOT_ID",
                 "MOTET_SEAT_LIFECYCLE_SLOT", "MOTET_TENANT_LOG_URL"):
        monkeypatch.delenv(name, raising=False)
    seen: list = []
    resumes = iter([{"link_secret": "a", "seat_id": "s", "unix_time": 1791396161.5, "lifecycle_backend": "firecracker",
                     "lifecycle_shelf": "mcp_server", "lifecycle_snapshot_id": "mcp-1", "lifecycle_slot": 4}])

    def _poll(url, *, label):
        try:
            return next(resumes)
        except StopIteration:
            raise _Stop()

    class _Server:
        secret = ""

        async def listen(self):
            seen.append(tenant_log.enabled())

        async def quiesce(self):
            return ""

    monkeypatch.setattr(entry, "_poll_json", _poll)
    monkeypatch.setattr(entry, "_mark", lambda line, **_: None)
    monkeypatch.setattr(entry, "_log", lambda line: None)
    monkeypatch.setattr(entry, "_arm_hibernate", lambda event, loop, **_: loop.call_soon(event.set) and {})
    monkeypatch.setattr(entry, "flush_guest_tcp", lambda: None)
    monkeypatch.setattr(entry, "_guest_mem_summary", lambda: "")
    monkeypatch.setattr(entry, "drop_page_cache_for_snapshot", lambda: None)
    clocks: list = []
    monkeypatch.setattr(entry, "_apply_wall_clock", lambda payload, *, source: clocks.append((payload.get("unix_time"), source)))
    assert not tenant_log.enabled()
    with pytest.raises(_Stop):
        entry.run_golden_cycle(_Server(), MCP_SERVER, {"seat_id": "s"})
    import os

    assert seen == [True] and os.environ["MOTET_SEAT_LIFECYCLE_SLOT"] == "4"
    assert clocks == [(1791396161.5, "resume")]  # the guest clock is set from the host's on every life
    assert os.environ["MOTET_SEAT_LIFECYCLE_SNAPSHOT_ID"] == "mcp-1"


def test_a_one_shot_wake_comes_from_the_environment_and_is_taken_out_of_it(monkeypatch) -> None:
    """A Docker seat has no host agent: MOTET_SEAT_WAKE holds the identity and the resume, read once."""
    payload = {"identity": {"seat_id": "mcp_1", "role": "mcp_server"}, "resume": {"seat_id": "mcp_1", "link_secret": "s"}}
    monkeypatch.setenv(entry.WAKE_ENV, json.dumps(payload))
    monkeypatch.setattr(entry, "_poll_json", lambda url, *, label: pytest.fail("a one-shot seat polls no host"))
    monkeypatch.setattr(entry, "_log", lambda line: None)
    # The resume rides on the identity, which main() hands the role's loop.
    assert entry._wait_identity() == {**payload["identity"], entry.ONE_SHOT_KEY: payload["resume"]}
    assert entry.WAKE_ENV not in __import__("os").environ


@pytest.mark.parametrize("raw", ["not json", json.dumps({"identity": {}}), json.dumps([1])])
def test_a_broken_one_shot_wake_fails_the_seat(monkeypatch, raw: str) -> None:
    monkeypatch.setenv(entry.WAKE_ENV, raw)
    with pytest.raises(RuntimeError, match=entry.WAKE_ENV):
        entry._wait_identity()


def test_a_one_shot_life_listens_with_no_golden_marker_and_no_hibernate(monkeypatch) -> None:
    """No golden to snapshot and no host to ask: the resume is the wake's, and the seat serves until removed."""
    events: list = []

    class _Server:
        secret = ""

        async def listen(self):
            events.append(("listen", self.secret))
            loop = asyncio.get_running_loop()
            loop.call_later(0.05, loop.stop)  # ends the run_forever that follows the listen

        async def quiesce(self):
            pytest.fail("a one-shot seat never quiesces")

    monkeypatch.setattr(entry, "_poll_json", lambda url, *, label: pytest.fail("a one-shot seat polls no host"))
    monkeypatch.setattr(entry, "_mark", lambda line, **_: events.append(("mark", line)))
    monkeypatch.setattr(entry, "_log", lambda line: events.append(("log", line)))
    monkeypatch.setattr(entry, "_arm_hibernate", lambda event, loop: pytest.fail("a one-shot seat arms no hibernate"))
    monkeypatch.setattr(entry, "_apply_wall_clock", lambda payload, *, source: None)
    ident = {"seat_id": "mcp_1", entry.ONE_SHOT_KEY: {"seat_id": "mcp_1", "link_secret": "sec"}}
    assert entry.run_golden_cycle(_Server(), MCP_SERVER, ident, on_wake=lambda r: " k=v") == 0
    assert not any(e[0] == "mark" for e in events)
    assert ("listen", "sec") in events
    assert ("log", f"SEAT_SET seat_id=mcp_1 role={MCP_SERVER.name} k=v") in events
