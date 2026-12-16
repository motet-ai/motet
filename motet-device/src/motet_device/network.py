"""
Motet - Device network proxy: the only way out for a sandboxed command, to the hosts the person lists

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    A sandboxed command has no network. When the person lists hosts in
    ``exec_network_hosts``, the device runs a proxy for the call and the
    sandbox lets the command reach only that proxy (``motet_device.sandbox``
    points ``HTTP_PROXY``, ``HTTPS_PROXY`` and ``ALL_PROXY`` at it). One
    listener speaks both HTTP (``CONNECT`` tunnels, and plain ``http://``
    requests) and SOCKS5 (``CONNECT``), told apart by the first byte.

    The proxy decides on the host name the client asks for (the ``CONNECT``
    or SOCKS target, or the URL's host):

    - **the host must be listed:** ``github.com`` matches itself;
      ``*.github.com`` matches its subdomains, not ``github.com``; an IP
      address matches itself (``motet_sdk.link.device_home.host_allowed``);
    - **its addresses must be public:** the proxy resolves the name itself
      and refuses it when any address is loopback, link-local (cloud
      metadata at ``169.254.169.254``), private, shared (CGNAT), multicast
      or reserved, also inside an IPv4-mapped, 6to4 or NAT64 IPv6 address
      (``motet_sdk.process.egress_proxy.refused_address``, the bundle
      egress proxy's rule too). ``exec_network_local`` lifts this check;
    - it then connects to an address it checked, never resolving again, so
      a name cannot change its answer between the check and the connection.

    It never decrypts: a tunnel carries the client's bytes both ways
    unchanged. A refusal answers ``403`` (HTTP) or "not allowed by ruleset"
    (SOCKS5) with the reason, and is logged.

Dependencies:
    - motet_device.config: ``DeviceConfig`` (the hosts and the local switch) and ``Refused``
    - motet_sdk.link.device_home: ``host_allowed`` / ``canonical_host``, the listed-host rule
    - motet_sdk.process.egress_proxy: ``refused_address`` (public addresses) and ``parse_request`` (an HTTP
      request's target, sent upstream in origin form with ``Connection: close``)
    - asyncio / ipaddress / socket (stdlib): the listener, IP literals, name resolution
    - structlog: the device runtime's log

Usage:
    from motet_device.network import serving

    async with serving(config, unix=False) as proxy:   # TCP on 127.0.0.1 (proxy.port); unix=True: proxy.unix_socket
        env = {"HTTPS_PROXY": f"http://127.0.0.1:{proxy.port}"}
        ...

Notes:
    - One proxy per call, closed with the call: its listener stops and
      every connection through it is cut.
    - A request head is capped by asyncio's stream limit (64 KiB); a target
      that is an IP address is not resolved.
    - A TLS client's SNI is not read: every connection names its target
      first, the proxy connects to that target's checked address, and a
      different SNI only reaches the same server.
    - On macOS the proxy listens on TCP ``127.0.0.1`` and the Seatbelt
      profile allows only its port; on Linux it listens on a Unix socket
      the sandbox bind-mounts, since the command's network namespace has no
      route to the device's.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import shutil
import socket
import struct
import tempfile
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import AsyncIterator, List, Optional, Set, Tuple

import structlog

from motet_device.config import DeviceConfig, Refused
from motet_sdk.link.device_home import canonical_host, host_allowed
from motet_sdk.process.egress_proxy import EgressRefused, parse_request, refused_address

logger = structlog.get_logger(__name__)

# The client's request and the connection to its target, together; each address tried gets CONNECT_TIMEOUT_SECONDS.
HANDSHAKE_TIMEOUT_SECONDS = 30.0
CONNECT_TIMEOUT_SECONDS = 10.0
_CHUNK = 64 * 1024
_SOCKS = 0x05
# SOCKS5 replies (RFC 1928).
_SOCKS_OK, _SOCKS_NOT_ALLOWED, _SOCKS_UNREACHABLE, _SOCKS_NO_COMMAND = 0, 2, 4, 7

Upstream = Tuple[asyncio.StreamReader, asyncio.StreamWriter]


class Denied(Exception):
    """The proxy will not connect to this target (``refused``: by policy; otherwise it could not be reached)."""

    def __init__(self, reason: str, *, refused: bool = True) -> None:
        super().__init__(reason)
        self.refused = refused


@dataclass(frozen=True)
class Proxy:
    """Where a call's proxy listens: a TCP port on 127.0.0.1, or a Unix socket."""

    port: Optional[int] = None
    unix_socket: Optional[str] = None


class _Server:
    """One call's proxy: its rules (the listed hosts, whether local addresses are allowed) and its connections, so
    closing the call's proxy cuts every one."""

    def __init__(self, config: DeviceConfig) -> None:
        self.config = config
        self.tasks: Set["asyncio.Task[None]"] = set()

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self.tasks.add(task)
        try:
            upstream = await asyncio.wait_for(self._handshake(reader, writer), HANDSHAKE_TIMEOUT_SECONDS)
            if upstream is not None:
                await _splice(reader, writer, *upstream)
        except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError, ValueError):
            pass  # the client hung up or spoke neither protocol: its connection just ends
        finally:
            writer.close()
            if task is not None:
                self.tasks.discard(task)

    async def _handshake(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> Optional[Upstream]:
        first = await reader.readexactly(1)
        if first[0] == _SOCKS:
            return await self._socks5(reader, writer)
        try:
            head = first + await reader.readuntil(b"\r\n\r\n")
        except asyncio.LimitOverrunError:
            writer.write(_http_reply(431, "the request head is larger than the proxy reads"))
            return None
        return await self._http(head, writer)

    async def _open(self, host: str, port: int) -> Upstream:
        """A connection to ``host:port`` when the rules allow it; Denied (logged) otherwise."""
        try:
            return await self._connect(canonical_host(host), port)
        except Denied as exc:
            logger.info("device_network_refused" if exc.refused else "device_network_unreachable",
                        host=host, port=port, reason=str(exc))
            raise

    async def _connect(self, host: str, port: int) -> Upstream:
        if not 0 < port < 65536:
            raise Denied(f"port {port} is not a port")
        if not host_allowed(host, self.config.exec_network_hosts):
            raise Denied(f"{host} is not in this device's exec_network_hosts")
        failures = []
        for address in await self._addresses(host, port):
            try:
                return await asyncio.wait_for(asyncio.open_connection(address, port), CONNECT_TIMEOUT_SECONDS)
            except (OSError, asyncio.TimeoutError) as exc:
                failures.append(f"{address}: {str(exc) or type(exc).__name__}")
        raise Denied(f"{host}:{port} did not answer ({'; '.join(failures)})", refused=False)

    async def _addresses(self, host: str, port: int) -> List[str]:
        """The addresses to connect to: ``host`` itself when it is one, else what it resolves to; Denied when one is
        local and ``exec_network_local`` is off."""
        try:
            addresses = [str(ipaddress.ip_address(host))]
        except ValueError:
            try:
                infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except socket.gaierror as exc:
                raise Denied(f"{host} does not resolve ({exc})", refused=False) from exc
            addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
        if not self.config.exec_network_local:
            for address in addresses:
                why = refused_address(address)
                if why:
                    raise Denied(f"{host} resolves to {address}, {why}; exec_network_local allows it")
        return addresses

    async def _http(self, head: bytes, writer: asyncio.StreamWriter) -> Optional[Upstream]:
        try:
            method, host, port, forward = parse_request(head)
        except EgressRefused as exc:
            writer.write(_http_reply(400, exc.reason))
            return None
        try:
            upstream = await self._open(host, port)
        except Denied as exc:
            writer.write(_http_reply(403 if exc.refused else 502, str(exc)))
            return None
        if method == "CONNECT":
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        else:
            upstream[1].write(forward)
        return upstream

    async def _socks5(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> Optional[Upstream]:
        methods = await reader.readexactly((await reader.readexactly(1))[0])
        if 0 not in methods:  # no "no authentication" offered
            writer.write(bytes([_SOCKS, 0xFF]))
            return None
        writer.write(bytes([_SOCKS, 0]))
        _, command, _, kind = await reader.readexactly(4)
        if kind == 1:
            host = str(ipaddress.IPv4Address(await reader.readexactly(4)))
        elif kind == 4:
            host = str(ipaddress.IPv6Address(await reader.readexactly(16)))
        elif kind == 3:
            host = (await reader.readexactly((await reader.readexactly(1))[0])).decode("idna")
        else:
            raise ValueError(f"SOCKS5 address type {kind}")
        (port,) = struct.unpack("!H", await reader.readexactly(2))
        if command != 1:  # only CONNECT
            writer.write(_socks_reply(_SOCKS_NO_COMMAND))
            return None
        try:
            upstream = await self._open(host, port)
        except Denied as exc:
            writer.write(_socks_reply(_SOCKS_NOT_ALLOWED if exc.refused else _SOCKS_UNREACHABLE))
            return None
        writer.write(_socks_reply(_SOCKS_OK))
        return upstream

    async def close(self) -> None:
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


def _http_reply(status: int, reason: str) -> bytes:
    phrase = {400: "Bad Request", 403: "Forbidden", 431: "Request Header Fields Too Large", 502: "Bad Gateway"}[status]
    body = f"motet-device: {reason}\n".encode("utf-8")
    return (f"HTTP/1.1 {status} {phrase}\r\nContent-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode("latin-1") + body


def _socks_reply(code: int) -> bytes:
    return bytes([_SOCKS, code, 0, 1, 0, 0, 0, 0, 0, 0])


async def _splice(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                  up_reader: asyncio.StreamReader, up_writer: asyncio.StreamWriter) -> None:
    """Carry bytes both ways, unchanged, until both sides are done."""

    async def pipe(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
        while data := await source.read(_CHUNK):
            sink.write(data)
            await sink.drain()
        if sink.can_write_eof():
            sink.write_eof()

    try:
        await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer))
    finally:
        up_writer.close()


@asynccontextmanager
async def serving(config: DeviceConfig, *, unix: bool) -> AsyncIterator[Proxy]:
    """This call's proxy for ``config``'s hosts while the call runs: on a Unix socket (``unix``) or TCP 127.0.0.1.

    Raises:
        Refused: the proxy did not start (nothing falls back to an open network).
    """
    server = _Server(config)
    folder = await asyncio.to_thread(tempfile.mkdtemp, prefix="motet-net-") if unix else None
    try:
        try:
            if folder:
                path = os.path.join(folder, "proxy.sock")
                listener = await asyncio.start_unix_server(server.serve, path)
                proxy = Proxy(unix_socket=path)
            else:
                listener = await asyncio.start_server(server.serve, "127.0.0.1", 0)
                proxy = Proxy(port=listener.sockets[0].getsockname()[1])
        except OSError as exc:
            raise Refused(f"commands are refused: the device's network proxy did not start ({exc})") from exc
        try:
            yield proxy
        finally:
            listener.close()
            await server.close()
            await listener.wait_closed()
    finally:
        if folder:
            await asyncio.to_thread(shutil.rmtree, folder, True)


__all__ = ["Denied", "Proxy", "serving"]
