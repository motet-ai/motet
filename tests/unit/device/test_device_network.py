"""
Motet - Device network proxy tests: host matching, address refusals and the proxy's two protocols

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    What ``motet_device.network`` allows and refuses, on any machine and
    without leaving it:

    - host matching: a listed name matches itself, ``*.name`` matches its
      subdomains and not the name, an IP address matches itself in any
      spelling; nothing else matches;
    - address refusals: loopback, link-local (``169.254.169.254``),
      private, CGNAT, multicast and unspecified addresses, also inside an
      IPv4-mapped, 6to4 or NAT64 IPv6 address; public addresses pass;
    - the proxy, against a server on 127.0.0.1 (``exec_network_local`` on,
      since that is local): an HTTP ``CONNECT`` tunnel and a plain
      ``http://`` request through it, a SOCKS5 ``CONNECT``; an unlisted
      host refused (403, or SOCKS5 "not allowed"); a listed local address
      refused without ``exec_network_local``; closing the call's proxy
      cuts its open tunnels;
    - ``check_exec_network_hosts``: lowercase, ``*.`` names and IP
      addresses kept, URLs and ports refused.

Dependencies:
    - motet_device.network / config
    - motet_sdk.link.device_home: check_exec_network_hosts, host_allowed
    - motet_sdk.process.egress_proxy: refused_address (shared with the bundle egress proxy)

Usage:
    pytest tests/unit/device/test_device_network.py -q

Notes:
    - The sandbox's side (Seatbelt's port rule, the bwrap socket and relay,
      the seccomp filter, the proxy variables, a sandboxed command reaching
      a listed host) is in ``test_device_sandbox.py``.
"""

from __future__ import annotations

import asyncio
import struct
from typing import AsyncIterator, Tuple

import pytest

from motet_device import network
from motet_device.config import DeviceConfig
from motet_sdk.link.device_home import check_exec_network_hosts, host_allowed
from motet_sdk.process.egress_proxy import refused_address

# --- host matching ---


@pytest.mark.parametrize("host,listed,allowed", [
    ("github.com", ("github.com",), True),
    ("GitHub.COM.", ("github.com",), True),
    ("api.github.com", ("github.com",), False),
    ("api.github.com", ("*.github.com",), True),
    ("a.b.github.com", ("*.github.com",), True),
    ("github.com", ("*.github.com",), False),
    ("evilgithub.com", ("*.github.com",), False),
    ("github.com.evil.com", ("github.com",), False),
    ("10.0.0.1", ("10.0.0.1",), True),
    ("[::1]", ("::1",), True),
    ("140.82.112.1", ("*.1",), False),  # a wildcard names hosts, never addresses
    ("0:0:0:0:0:0:0:1", ("::1",), True),
    ("example.com", (), False),
])
def test_a_host_matches_only_a_listed_name_its_wildcard_or_the_same_address(host: str, listed: Tuple[str, ...],
                                                                            allowed: bool) -> None:
    assert host_allowed(host, listed) is allowed


# --- address refusals ---


@pytest.mark.parametrize("address,why", [
    ("127.0.0.1", "loopback"),
    ("::1", "loopback"),
    ("169.254.169.254", "link-local"),
    ("fe80::1", "link-local"),
    ("10.1.2.3", "private"),
    ("172.16.0.1", "private"),
    ("192.168.1.1", "private"),
    ("fd00::1", "private"),
    ("100.64.0.1", "not a public"),
    ("224.0.0.1", "not a public"),
    ("0.0.0.0", "private"),
    ("::ffff:169.254.169.254", "link-local"),
    ("::ffff:127.0.0.1", "loopback"),
    ("2002:a9fe:a9fe::", "link-local"),  # 6to4 of 169.254.169.254
    ("64:ff9b::a9fe:a9fe", "link-local"),  # NAT64 of 169.254.169.254
])
def test_local_link_local_and_private_addresses_are_refused(address: str, why: str) -> None:
    reason = refused_address(address)
    assert reason is not None and why in reason


@pytest.mark.parametrize("address", ["140.82.112.3", "1.1.1.1", "2606:4700:4700::1111", "::ffff:140.82.112.3"])
def test_public_addresses_pass(address: str) -> None:
    assert refused_address(address) is None


def test_the_listed_hosts_are_checked_names_or_addresses() -> None:
    assert check_exec_network_hosts(["GitHub.com.", "*.npmjs.org", "[::1]", "10.0.0.1", "github.com"]) == [
        "github.com", "*.npmjs.org", "::1", "10.0.0.1"]
    for bad in ("https://github.com", "github.com:443", "*", "*.", "git hub", 7):
        with pytest.raises(ValueError, match="is not a host name"):
            check_exec_network_hosts([bad])


# --- the proxy ---


@pytest.fixture()
async def upstream() -> AsyncIterator[int]:
    """A server on 127.0.0.1 that answers a plain HTTP request with its request line, and echoes anything else."""

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line = await reader.readline()
        if line.startswith(b"GET "):
            await reader.readuntil(b"\r\n\r\n")
            body = line.strip()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
        else:
            writer.write(b"echo:" + line)
            while data := await reader.read(1024):
                writer.write(data)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1]
    server.close()


def _config(*hosts: str, local: bool = True) -> DeviceConfig:
    return DeviceConfig(exec=True, exec_network_hosts=hosts, exec_network_local=local)


async def _dial(proxy: network.Proxy) -> Tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    if proxy.unix_socket:
        return await asyncio.open_unix_connection(proxy.unix_socket)
    return await asyncio.open_connection("127.0.0.1", proxy.port)


@pytest.mark.parametrize("unix", [False, True])
async def test_a_connect_tunnel_to_a_listed_host_carries_bytes_both_ways(upstream: int, unix: bool) -> None:
    async with network.serving(_config("127.0.0.1"), unix=unix) as proxy:
        reader, writer = await _dial(proxy)
        writer.write(f"CONNECT 127.0.0.1:{upstream} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
        assert await reader.readuntil(b"\r\n\r\n") == b"HTTP/1.1 200 Connection established\r\n\r\n"
        writer.write(b"hello\n")
        assert await reader.readline() == b"echo:hello\n"
        writer.close()


async def test_a_plain_http_request_is_sent_to_its_host_in_origin_form(upstream: int) -> None:
    async with network.serving(_config("127.0.0.1"), unix=False) as proxy:
        reader, writer = await _dial(proxy)
        writer.write(f"GET http://127.0.0.1:{upstream}/a?b=1 HTTP/1.1\r\nHost: x\r\n"
                     f"Proxy-Connection: keep-alive\r\n\r\n".encode())
        reply = await reader.read()
        assert reply.startswith(b"HTTP/1.1 200 OK") and reply.endswith(b"GET /a?b=1 HTTP/1.1")


async def test_a_socks5_connect_to_a_listed_host_is_tunnelled(upstream: int) -> None:
    async with network.serving(_config("localhost"), unix=False) as proxy:
        reader, writer = await _dial(proxy)
        writer.write(b"\x05\x01\x00")
        assert await reader.readexactly(2) == b"\x05\x00"
        writer.write(b"\x05\x01\x00\x03" + bytes([len(b"localhost")]) + b"localhost" + struct.pack("!H", upstream))
        assert (await reader.readexactly(10))[:2] == b"\x05\x00"
        writer.write(b"hi\n")
        assert await reader.readline() == b"echo:hi\n"
        writer.close()


async def test_an_unlisted_host_is_refused_by_both_protocols(upstream: int) -> None:
    async with network.serving(_config("github.com"), unix=False) as proxy:
        reader, writer = await _dial(proxy)
        writer.write(f"CONNECT 127.0.0.1:{upstream} HTTP/1.1\r\n\r\n".encode())
        reply = await reader.read()
        assert reply.startswith(b"HTTP/1.1 403 Forbidden") and b"not in this device's exec_network_hosts" in reply

        reader, writer = await _dial(proxy)
        writer.write(b"\x05\x01\x00" + b"\x05\x01\x00\x01" + bytes([127, 0, 0, 1]) + struct.pack("!H", upstream))
        assert await reader.readexactly(2) == b"\x05\x00"
        assert (await reader.readexactly(10))[:2] == b"\x05\x02"  # connection not allowed by ruleset


async def test_a_listed_local_address_is_refused_without_exec_network_local(upstream: int) -> None:
    async with network.serving(_config("127.0.0.1", "localhost", local=False), unix=False) as proxy:
        for target in (f"127.0.0.1:{upstream}", f"localhost:{upstream}"):
            reader, writer = await _dial(proxy)
            writer.write(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
            reply = await reader.read()
            assert reply.startswith(b"HTTP/1.1 403") and b"a loopback address; exec_network_local allows it" in reply


async def test_an_oversized_request_head_is_answered_431() -> None:
    async with network.serving(_config("127.0.0.1"), unix=False) as proxy:
        reader, writer = await _dial(proxy)
        writer.write(b"GET http://127.0.0.1/ HTTP/1.1\r\nX: " + b"a" * 70_000 + b"\r\n\r\n")
        assert (await reader.read()).startswith(b"HTTP/1.1 431")


async def test_closing_the_proxy_cuts_its_open_tunnels(upstream: int) -> None:
    async with network.serving(_config("127.0.0.1"), unix=False) as proxy:
        reader, writer = await _dial(proxy)
        writer.write(f"CONNECT 127.0.0.1:{upstream} HTTP/1.1\r\n\r\n".encode())
        await reader.readuntil(b"\r\n\r\n")
    assert await asyncio.wait_for(reader.read(), 2) == b""  # the call ended: the tunnel is gone
