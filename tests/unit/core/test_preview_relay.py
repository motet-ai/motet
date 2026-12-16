"""
Motet - The preview relay with a workspace's dialer and an app behind it

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    A real ``PreviewRelay`` on free ports, the workspace link server's
    ``PreviewDialer`` dialing it, and a small app on ``127.0.0.1`` that
    answers HTTP with the request head it got and echoes an upgraded
    connection. Records on ``MemoryRedis``. Covered:

    - a page load with no cookie goes to Motet to open the preview, any
      other request is 401; a ticket swaps for an HttpOnly cookie on the
      preview's name once, and a spent or forged one is refused;
    - with the cookie, the app gets ``Host: localhost:<port>``, the
      preview's name as ``X-Forwarded-Host``, its own cookies and never
      the preview's; a WebSocket-style upgrade carries bytes both ways;
    - the cookie of another preview, and a session for someone other
      than the owner, are refused; nothing reaches any port but the
      preview's;
    - each request counts as activity once a period; frames do not;
    - with no workspace connected the page says the preview is asleep and
      links to Motet's wake; an ended record serves the ended page and
      refuses the workspace's dial, which forgets the preview; a stopped
      process ends the preview ``process_stopped``;
    - with the workspace connected but nothing on the port, the relay
      answers its own 502 page naming the port.
    - a workspace hello names ``PREVIEW_PROTOCOL`` or the name a workspace
      on an older guest sends, and is refused naming another.

Dependencies:
    - motet.core.preview_relay.server, motet.core.seat.workspace_server.PreviewDialer
    - tests.fixtures.memory_redis: MemoryRedis

Usage:
    pytest tests/unit/core/test_preview_relay.py -q
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, Tuple

import pytest

from motet.core.preview_relay.server import COOKIE_NAME, PreviewRelay, PreviewRelayConfig
from motet.core.previews.store import Grant, PreviewStore
from motet.core.seat.workspace_server import PreviewDialer
from tests.fixtures.memory_redis import MemoryRedis

BASE = "http://preview.localhost:8095"
MOTET = "http://localhost:8000"


async def _app() -> Tuple[asyncio.base_events.Server, int, List[str]]:
    """An app that answers each request with its head, and echoes an upgraded connection."""
    heads: List[str] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
        heads.append(head)
        if "Upgrade: websocket" in head:
            writer.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
            while data := await reader.read(1024):
                writer.write(b"echo:" + data)
                await writer.drain()
        else:
            body = head.encode("latin-1")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
                         % len(body) + body)
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1], heads


async def _request(port: int, host: str, path: str = "/", *, cookie: str = "", accept: str = "text/html",
                   extra: str = "") -> Tuple[int, Dict[str, str], bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    lines = [f"GET {path} HTTP/1.1", f"Host: {host}", f"Accept: {accept}"]
    if cookie:
        lines.append(f"Cookie: {cookie}")
    writer.write(("\r\n".join(lines) + "\r\n" + extra + "\r\n").encode("latin-1"))
    await writer.drain()
    raw = await asyncio.wait_for(reader.read(), 5)
    writer.close()
    head, _, body = raw.partition(b"\r\n\r\n")
    status_line, *header_lines = head.decode("latin-1").split("\r\n")
    headers = {}
    for line in header_lines:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return int(status_line.split(" ")[1]), headers, body


class Env:
    def __init__(self) -> None:
        self.store = PreviewStore(MemoryRedis())
        self.touched: List[str] = []
        self.dialers: List[PreviewDialer] = []
        self.relay: Optional[PreviewRelay] = None
        self.app: Any = None
        self.app_port = 0
        self.heads: List[str] = []
        self.running = True

    async def start(self) -> None:
        self.app, self.app_port, self.heads = await _app()
        self.relay = PreviewRelay(PreviewRelayConfig(listen_port=0, http_port=0, listen_host="127.0.0.1",
                                                     http_host="127.0.0.1", public_url=BASE,
                                                     dial="tcp://127.0.0.1:6395", motet_url=MOTET,
                                                     ping_interval_seconds=0.2, activity_every_seconds=60),
                                  store=self.store, touch=self.touched.append)
        await self.relay.start()

    def open(self, owner: str = "u1") -> Tuple[Any, str]:
        record, token = self.store.create(tenant_id="acme", project_id="p1", conversation_id="c1", owner_id=owner,
                                          process="web", port=self.app_port)
        return record, token

    async def dial(self, record: Any, token: str, forgotten: Optional[List[str]] = None) -> PreviewDialer:
        assert self.relay is not None
        row = {"id": record.id, "process": "web", "port": record.port, "token": token,
               "dial": f"tcp://127.0.0.1:{self.relay.listen_port}"}
        dialer = PreviewDialer(row, running=lambda: self.running,
                               forget=(forgotten.append if forgotten is not None else lambda _id: None),
                               log=lambda _m: None)
        dialer.start()
        self.dialers.append(dialer)
        for _ in range(100):  # connected, and marked live (the relay writes ``live`` in a thread after it registers)
            if record.id in self.relay._workspaces and self.store.get("acme", record.id).live:
                break
            await asyncio.sleep(0.02)
        return dialer

    def host(self, record: Any) -> str:
        return f"p-{record.id}.preview.localhost:8095"

    async def cookie(self, record: Any, principal: str = "u1") -> str:
        assert self.relay is not None
        ticket = self.store.mint_ticket("acme", record.id, principal)
        status, headers, _ = await _request(self.relay.http_port, self.host(record), f"/__motet/enter?t={ticket}&next=/a")
        assert status == 302 and headers["location"] == "/a", (status, headers)
        return headers["set-cookie"].split(";", 1)[0]

    async def stop(self) -> None:
        for dialer in self.dialers:
            await dialer.stop()
        if self.relay is not None:
            await self.relay.close()
        self.app.close()


def _run(scenario: Any) -> None:
    async def main() -> None:
        env = Env()
        await env.start()
        try:
            await scenario(env)
        finally:
            await env.stop()

    asyncio.run(main())


def test_a_ticket_swaps_once_for_a_cookie_and_the_app_gets_its_own_host_and_cookies() -> None:
    async def scenario(env: Env) -> None:
        record, token = env.open()
        await env.dial(record, token)
        port = env.relay.http_port
        status, headers, _ = await _request(port, env.host(record), "/page?x=1")
        assert status == 302
        assert headers["location"] == f"{MOTET}/chat?open_preview={record.id}&path=%2Fpage%3Fx%3D1"
        assert (await _request(port, env.host(record), accept="*/*"))[0] == 401
        ticket = env.store.mint_ticket("acme", record.id, "u1")
        status, headers, _ = await _request(port, env.host(record), f"/__motet/enter?t={ticket}&next=//evil.example")
        assert status == 302 and headers["location"] == "/"
        assert headers["set-cookie"].startswith(f"{COOKIE_NAME}=") and "HttpOnly" in headers["set-cookie"]
        assert "Domain" not in headers["set-cookie"]
        assert (await _request(port, env.host(record), f"/__motet/enter?t={ticket}"))[0] == 403
        assert (await _request(port, env.host(record), "/__motet/enter?t=acme.forged-forged-forged-x"))[0] == 403
        cookie = headers["set-cookie"].split(";", 1)[0]
        status, _, body = await _request(port, env.host(record), "/hello", cookie=f"theme=dark; {cookie}")
        assert status == 200, body
        head = body.decode("latin-1")
        assert head.startswith("GET /hello HTTP/1.1") and f"Host: localhost:{env.app_port}" in head
        assert f"X-Forwarded-Host: {env.host(record)}" in head and "X-Forwarded-Proto: http" in head
        assert "Cookie: theme=dark" in head and COOKIE_NAME not in head and "Connection: close" in head
        assert env.touched == ["acme"]
        await _request(port, env.host(record), "/again", cookie=cookie)
        assert env.touched == ["acme"]  # once a period
        assert env.store.get("acme", record.id).last_request_at > 0

    _run(scenario)


def test_an_upgrade_carries_bytes_both_ways() -> None:
    async def scenario(env: Env) -> None:
        record, token = env.open()
        await env.dial(record, token)
        cookie = await env.cookie(record)
        reader, writer = await asyncio.open_connection("127.0.0.1", env.relay.http_port)
        writer.write((f"GET /hmr HTTP/1.1\r\nHost: {env.host(record)}\r\nCookie: {cookie}\r\nUpgrade: websocket\r\n"
                      "Connection: Upgrade\r\n\r\n").encode("latin-1"))
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        assert head.startswith(b"HTTP/1.1 101")
        touched = list(env.touched)
        for word in (b"one", b"two"):
            writer.write(word)
            await writer.drain()
            assert await asyncio.wait_for(reader.readexactly(5 + len(word)), 5) == b"echo:" + word
        assert env.touched == touched  # frames are not activity
        assert "Connection: Upgrade" in env.heads[-1]
        writer.close()

    _run(scenario)


def test_another_previews_cookie_and_another_persons_session_are_refused() -> None:
    async def scenario(env: Env) -> None:
        mine, token = env.open()
        theirs, _ = env.open()
        await env.dial(mine, token)
        port = env.relay.http_port
        their_cookie = await env.cookie(theirs)
        status, headers, _ = await _request(port, env.host(mine), "/", cookie=their_cookie)
        assert status == 302 and "open_preview=" + mine.id in headers["location"]
        assert (await _request(port, env.host(mine), "/", cookie=their_cookie, accept="*/*"))[0] == 401
        other = env.store.open_session(Grant("acme", mine.id, "u2"))
        status, _, body = await _request(port, env.host(mine), "/", cookie=f"{COOKIE_NAME}={other}")
        assert status == 403 and b"Not your preview" in body
        assert (await _request(port, "localhost:8095", "/"))[0] == 404
        assert env.heads == []  # nothing reached the app

    _run(scenario)


def test_asleep_ended_and_stopped_previews() -> None:
    async def scenario(env: Env) -> None:
        record, token = env.open()
        cookie = await env.cookie(record)
        port = env.relay.http_port
        status, _, body = await _request(port, env.host(record), "/x", cookie=cookie)
        assert status == 503 and b"asleep" in body
        assert f"{MOTET}/chat?open_preview={record.id}&amp;wake=1".encode() in body
        forgotten: List[str] = []
        await env.dial(record, token, forgotten)
        assert env.store.get("acme", record.id).live is True
        env.store.end("acme", record.id, "closed")
        status, _, body = await _request(port, env.host(record), "/x", cookie=cookie)
        assert status == 410 and b"it was closed" in body
        for _ in range(100):  # the ping round refuses the ended preview's dial
            if forgotten:
                break
            await asyncio.sleep(0.05)
        assert forgotten == [record.id]

        stopped, stopped_token = env.open()
        stopped_forgotten: List[str] = []
        await env.dial(stopped, stopped_token, stopped_forgotten)
        env.running = False
        for _ in range(100):
            if stopped_forgotten:
                break
            await asyncio.sleep(0.05)
        assert stopped_forgotten == [stopped.id]
        assert env.store.get("acme", stopped.id).ended_reason == "process_stopped"

    _run(scenario)


def test_a_port_nothing_listens_on_answers_the_relays_502_page() -> None:
    async def scenario(env: Env) -> None:
        record, token = env.open()
        await env.dial(record, token)
        cookie = await env.cookie(record)
        env.app.close()
        await env.app.wait_closed()
        status, _, body = await _request(env.relay.http_port, env.host(record), "/x", cookie=cookie)
        assert status == 502 and f"port {env.app_port}".encode() in body, body

    _run(scenario)


def test_a_dial_with_another_previews_token_is_refused() -> None:
    async def scenario(env: Env) -> None:
        record, _token = env.open()
        _other, other_token = env.open()
        forgotten: List[str] = []
        await env.dial(record, other_token, forgotten)
        for _ in range(50):
            if forgotten:
                break
            await asyncio.sleep(0.02)
        assert forgotten == [record.id] and record.id not in env.relay._workspaces

    _run(scenario)


def test_a_workspace_hello_names_the_preview_protocol_or_the_one_an_older_guest_sends() -> None:
    from motet_sdk.link import relay as proto

    async def hello(env: Env, protocol: str) -> Any:
        assert env.relay is not None
        reader, writer = await asyncio.open_connection("127.0.0.1", env.relay.listen_port)
        try:
            await proto.FrameWriter(writer).send_json(proto.HELLO_PREVIEW, {"protocol": protocol, "preview_id": "x",
                                                                            "token": "not-a-token"})
            return await proto.read_frame(reader)
        finally:
            writer.close()

    async def scenario(env: Env) -> None:
        refused = await hello(env, "something-else/1")
        assert refused.kind == proto.REFUSED and "speaks" in refused.json()["reason"]
        for protocol in (proto.PREVIEW_PROTOCOL, "org.motet.preview-relay/1"):  # past the protocol, to the token
            answer = await hello(env, protocol)
            assert answer.kind == proto.REFUSED and "not open" in answer.json()["reason"], protocol

    _run(scenario)


@pytest.fixture(autouse=True)
def _fast_process_check(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.seat import workspace_server

    monkeypatch.setattr(workspace_server, "PREVIEW_PROCESS_CHECK_S", 0.05)
