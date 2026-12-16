"""
Motet - MCP server seat: an HTTP server behind a stream link

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    An MCP server that speaks Streamable HTTP inside its seat, shaped like
    a stdio child so the stream proxy that runs beside it
    (``motet.core.seat.mcp_stream_link``) needs to know nothing of HTTP.
    ``HttpChildProcess`` holds the server's own process and a bridge to
    the URL it listens on, on the seat's loopback: a line written to its
    ``stdin`` is one MCP message, answered from the server over HTTP, and
    the answer is one line on its ``stdout``. Nothing leaves the seat: no
    port is exposed and no owner dials it.

    The bridge is the one a remote server's seat runs as its child
    (``motet.core.mcp.remote_bridge``), used here in process: it answers
    ``initialize`` (with the server's own capabilities), ``ping``,
    ``tools/list`` (every page as one answer) and ``tools/call``, passes
    the resources and prompts requests the server offers through,
    passes on its ``tools/list_changed``, and starts a new MCP session
    when the server has ended the one it held.

Dependencies:
    - motet.core.mcp.remote_bridge: ``RemoteBridge`` and its Streamable HTTP client
    - aiohttp: the client session to the seat's loopback

Usage:
    child = await start_stdio_child(env, command)            # the HTTP server itself
    process = await HttpChildProcess.open(child, "http://127.0.0.1:3301/mcp", service_id="everything")
    process.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\\n')
    line = await process.stdout.readline()

Notes:
    - ``loopback_url_refusal`` names what is wrong with a URL that is not
      plain ``http`` on the seat's own loopback; such a spawn is refused.
    - ``returncode``, ``pid``, ``terminate``, ``kill`` and ``wait`` are the
      server process's; ``stderr`` is its pipe.
    - What the bridge does not answer (a server's own requests to its
      client: elicitation, sampling) is not carried.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

import structlog

logger = structlog.get_logger(__name__)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def loopback_url_refusal(url: str) -> str:
    """Why ``url`` is not an in-seat server's address; "" when it is (plain http on the loopback, with a port)."""
    try:
        parts = urlsplit(str(url or ""))
        port = parts.port
    except ValueError as exc:
        return f"the server's URL does not parse: {exc}"
    if parts.scheme != "http":
        return "an in-seat HTTP server is reached over plain http on the seat's loopback"
    if (parts.hostname or "") not in _LOOPBACK_HOSTS:
        return f"an in-seat HTTP server listens on the seat's loopback, not {parts.hostname or '(no host)'}"
    if not port:
        return "the server's URL names no port"
    return ""


def loopback_port(url: str) -> int:
    """The port an accepted loopback URL names."""
    return int(urlsplit(url).port or 0)


def _in_seat_bridge(client: Any, *, call_timeout: int, notify: Any) -> Any:
    """The remote bridge for a server in this seat: its own name and every capability it declares."""
    from motet.core.mcp.remote_bridge import INITIALIZE_TIMEOUT_SECONDS, PROTOCOL_VERSION, RemoteBridge

    class InSeatBridge(RemoteBridge):
        async def _initialize(self, params: Dict[str, Any]) -> Dict[str, Any]:
            server = self._require_client()
            await server._ensure_initialized(timeout_seconds=INITIALIZE_TIMEOUT_SECONDS)
            told = server._server_initialize_result
            capabilities = told.get("capabilities") if isinstance(told.get("capabilities"), dict) else {}
            info = told.get("serverInfo") if isinstance(told.get("serverInfo"), dict) else {}
            return {"protocolVersion": str(params.get("protocolVersion") or PROTOCOL_VERSION),
                    "capabilities": {**capabilities, "tools": {"listChanged": True}},
                    "serverInfo": {"name": str(info.get("name") or "server")[:200],
                                   "version": str(info.get("version") or "")[:100]}}

    return InSeatBridge(client, call_timeout=call_timeout, notify=notify)


class _BridgeInput:
    """The ``stdin`` of an ``HttpChildProcess``: whole lines become messages for the bridge."""

    def __init__(self, process: "HttpChildProcess") -> None:
        self._process = process
        self._buffer = b""
        self._closed = False

    def write(self, data: bytes) -> None:
        if self._closed:
            raise BrokenPipeError("stdin closed")
        self._buffer += data
        while b"\n" in self._buffer:
            line, self._buffer = self._buffer.split(b"\n", 1)
            if line.strip():
                self._process._take(line)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self._closed = True

    def is_closing(self) -> bool:
        return self._closed


class HttpChildProcess:
    """An in-seat HTTP MCP server and the bridge to it, shaped like a stdio subprocess."""

    def __init__(self, child: Any, bridge: Any, client: Any, *, service_id: str) -> None:
        self._child = child
        self._bridge = bridge
        self._client = client
        self.service_id = service_id
        self.stdin = _BridgeInput(self)
        self.stdout = asyncio.StreamReader()
        self.stderr = child.stderr
        self.pid = child.pid
        self._tasks: "set[asyncio.Task[None]]" = set()
        self._loop = asyncio.get_running_loop()
        self._watch = self._loop.create_task(self._end_with_child())

    @classmethod
    async def open(cls, child: Any, url: str, *, service_id: str, call_timeout: Optional[int] = None) -> "HttpChildProcess":
        """Wrap ``child`` (already listening on ``url``) with a bridge to it."""
        import aiohttp

        from motet.core.mcp.remote_bridge import DEFAULT_CALL_TIMEOUT_SECONDS, RemoteMCPClient

        refusal = loopback_url_refusal(url)
        if refusal:
            raise ValueError(refusal)
        client = RemoteMCPClient(url, session=aiohttp.ClientSession(), service_id=service_id)
        process = cls(child, None, client, service_id=service_id)
        process._bridge = _in_seat_bridge(client, call_timeout=int(call_timeout or DEFAULT_CALL_TIMEOUT_SECONDS),
                                          notify=process._write)
        return process

    @property
    def returncode(self) -> Optional[int]:
        code: Optional[int] = self._child.returncode
        return code

    def _write(self, message: Dict[str, Any]) -> None:
        self.stdout.feed_data(json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n")

    def _take(self, line: bytes) -> None:
        task = self._loop.create_task(self._answer(line))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _answer(self, line: bytes) -> None:
        try:
            message = json.loads(line)
        except ValueError:
            logger.warning("mcp_http_child_line_not_json", service_id=self.service_id)
            return
        if not isinstance(message, dict):
            return
        reply = await self._bridge.handle(message)
        if reply is not None:
            self._write(reply)

    async def _end_with_child(self) -> None:
        """When the server exits, the bridge's output ends, so the proxy sees its child gone."""
        try:
            await self._child.wait()
        finally:
            self.stdout.feed_eof()

    async def reconnect(self) -> None:
        """After a snapshot: a new HTTP connection to the server, on the MCP session it already has.

        The guest's TCP is flushed around a snapshot, and a request on a
        connection that was reset would fail once.
        """
        import aiohttp

        old = self._client.session
        self._client.session = aiohttp.ClientSession()
        if old is not None and not old.closed:
            await old.close()

    def terminate(self) -> None:
        if self._child.returncode is None:
            self._child.terminate()

    def kill(self) -> None:
        if self._child.returncode is None:
            self._child.kill()

    def send_signal(self, sig: int) -> None:
        if self._child.returncode is None:
            self._child.send_signal(sig)

    async def wait(self) -> int:
        code = int(await self._child.wait())
        for task in list(self._tasks):
            task.cancel()
        try:
            await self._client.close()
        except Exception as exc:
            logger.warning("mcp_http_child_client_close_failed", service_id=self.service_id, error=str(exc),
                           error_type=type(exc).__name__, exc_info=True)
        return code


__all__ = ["HttpChildProcess", "loopback_port", "loopback_url_refusal"]
