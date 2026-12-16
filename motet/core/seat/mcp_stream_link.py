"""
Motet - MCP server seat: serving the seat's own link from Valkey streams

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-17

Description:
    The seat end of a stream link (``motet.core.mcp.stream_link``). An MCP
    server seat that serves its own link reads its instance's streams
    itself: the owner's ``spawn`` on the link stream starts the server, and
    from then on the MCP proxy runs here, beside the child, reading the
    request stream and writing answers to the response stream.

    ``McpStreamLinkServer`` owns the link stream. A ``spawn`` names the
    server's command, its environment (credentials included) and the
    revision of the credential it was built from. The first one starts the
    child and the proxy; one that names the same command and environment
    again is answered ``ready`` without touching the child, so every worker
    that shares the instance may send it; one that names another replaces
    the child. A ``spawn`` for the running server that carries another
    review (the organization turned trust on or off, turned a tool off or
    accepted a changed one) swaps the proxy's hold in place and is
    answered ``ready`` too: the server and whatever it holds (a browser's
    pages) stay, and the next request the proxy reads is held to the new
    review. Each ``spawn`` entry is deleted once read, so the environment
    does not rest in the stream.

    The link stream also carries a person's answer to a question the
    server asked during a call (``ANSWER_METHOD``): the seat hands it to
    the proxy, which answers the server, and tells the worker whether the
    server was still waiting.

    When the server says its tools changed
    (``notifications/tools/list_changed``, from a stdio server, an HTTP
    server in the seat or a remote one through its bridge), the seat marks
    the moment in its state entry (``STATE_TOOLS_FIELD``), where every
    worker that holds the link reads it before its next call, and then
    appends a ``tools_changed`` event to the instance's event stream (the
    proxy's, sealed like the link's other entries): the write that ends
    the blocking read of each worker that waits on it
    (``mcp.stream_link_client.keep_following``).

Dependencies:
    - motet.core.mcp.stream_link: the link's key, the ``spawn`` message
    - motet.core.mcp.proxy.proxy: the stream-to-stdio proxy, run here with
      ``start_child`` set
    - motet.core.mcp.proxy.stream_bridge: reads and writes the link's streams
    - motet.core.mcp.proxy.seat_stdio: ``ServerCommand`` and ``spawn_digest``

Usage:
    server = McpStreamLinkServer(service_id="weather", instance_key="weather:acme",
                                 routing_prefix=seat_id, secret=link_secret, start_child=spawn)
    await server.start()
    ...
    await server.stop()

Notes:
    - ``start_child(env, command)`` starts the server's child and returns
      its process (stdin, stdout and stderr as pipes). For an HTTP server
      it is called with ``http_url`` too, and returns a process-shaped
      bridge to it (``motet.core.seat.mcp_http_child``).
    - Every entry is sealed under the link's key; this process needs no
      organization key. Its lease opens the Valkey gateway to its own
      link's streams and nothing else.
    - ``pause`` and ``resume`` bracket a snapshot of the seat: the server
      and its MCP session stay, every Valkey use closes and reopens, and
      the resumed life has the key of its own wake.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any, Awaitable, Callable, Dict, Optional

import structlog

from motet.core.mcp.protocol import (
    MCPRequestMessage,
    MCPResponseMessage,
    StreamType,
    generate_stream_name,
    infer_scope_from_instance_key,
)
from motet.core.mcp.proxy.seat_stdio import ServerCommand, spawn_digest
from motet.core.mcp.stream_link import (
    ANSWER_METHOD, EVENT_TOOLS_CHANGED, SPAWN_METHOD, STATE_BEAT_SECONDS, STATE_CLOSED, STATE_OPEN, STATE_TOOLS_FIELD,
    TOOLS_MARK_MIN_SECONDS, LinkSpawn,
    link_group, derive_link_key, forget_link_key, hold_link_key,
)

logger = structlog.get_logger(__name__)

StartChild = Callable[..., Awaitable[Any]]  # (env, command, *, http_url="")


class McpStreamLinkServer:
    """One MCP server seat's stream link: the ``spawn`` handshake and the proxy it starts."""

    def __init__(self, *, service_id: str, instance_key: str, routing_prefix: str, secret: str,
                 start_child: StartChild, tenant_id: str = "", project_id: str = "") -> None:
        self.service_id = service_id
        self.instance_key = instance_key
        self.routing_prefix = routing_prefix
        self.tenant_id = tenant_id
        self.project_id = project_id
        self._start_child = start_child
        self._key = derive_link_key(secret, instance_key)
        visibility, _lifecycle = infer_scope_from_instance_key(service_id, instance_key)
        self.link_stream = generate_stream_name(service_id, visibility, instance_key, StreamType.LINK,
                                                routing_prefix=routing_prefix, bus_tenant_id=tenant_id or None)
        self.response_stream = generate_stream_name(service_id, visibility, instance_key, StreamType.RESPONSES,
                                                    routing_prefix=routing_prefix, bus_tenant_id=tenant_id or None)
        self.state_stream = generate_stream_name(service_id, visibility, instance_key, StreamType.STATE,
                                                 routing_prefix=routing_prefix, bus_tenant_id=tenant_id or None)
        # This serving life: a new one at each start and each resume, named in the state stream.
        self.life = ""
        self._announced_at = 0.0
        # When the server last said its tools changed (Unix milliseconds, "" before it has), and the write of it.
        self.tools_marker = ""
        self._tools_marked_at = 0.0
        self._tools_mark: "Optional[asyncio.Task[None]]" = None
        self._spawn_lock = asyncio.Lock()
        self._handling: "set[asyncio.Task[None]]" = set()
        self._group = link_group(service_id, instance_key)
        self._consumer = f"seat-{uuid.uuid4().hex[:8]}"
        self._bridge: Any = None
        self._task: Optional[asyncio.Task[None]] = None
        self._running = False
        self.proxy: Any = None
        self.digest = ""
        self.revision = ""
        # The review the running server's proxy holds it to (the last ``spawn``'s).
        self.review: Optional[Dict[str, Any]] = None

    async def start(self) -> None:
        """Hold the link's key and begin reading the link stream."""
        await self._open()
        logger.info("mcp_stream_link_serving", service_id=self.service_id, instance_key=self.instance_key,
                    link_stream=self.link_stream, life=self.life)

    async def _open(self) -> None:
        from motet.core.mcp.proxy.stream_bridge import MotetMCPStreamBridge

        hold_link_key(self.routing_prefix, self._key)
        self._bridge = MotetMCPStreamBridge(f"stream-link-{self.service_id}-{self._consumer}")
        await self._bridge.initialize()
        await self._bridge.create_consumer_group(self.link_stream, self._group, "0")
        if self.proxy is not None:
            reconnect = getattr(getattr(self.proxy, "mcp_process", None), "reconnect", None)
            if callable(reconnect):
                await reconnect()  # an HTTP server's bridge: its connection did not survive the snapshot
            await self.proxy.resume_streams()
        self.life = uuid.uuid4().hex
        await self._announce(STATE_OPEN)
        self._running = True
        self._task = asyncio.create_task(self._serve())

    async def _announce(self, state: str) -> None:
        """Name this life and whether it reads, as the state stream's one entry."""
        entry = {"life": self.life, "state": state}
        if self.tools_marker:
            entry[STATE_TOOLS_FIELD] = self.tools_marker
        await self._bridge.redis_client.xadd(self.state_stream, entry, maxlen=1, approximate=False)
        self._announced_at = time.monotonic()

    def tools_changed(self) -> None:
        """The server said its tools changed: mark the moment in the state entry.

        Written at once, and once more after ``TOOLS_MARK_MIN_SECONDS`` for the announcements that came in between,
        so a server that announces without pause costs one state entry a second. A seat that is paused keeps the
        mark and writes it with its next ``open``.
        """
        self.tools_marker = str(int(time.time() * 1000))
        if self._tools_mark is None or self._tools_mark.done():
            self._tools_mark = asyncio.create_task(self._mark_tools())

    async def _mark_tools(self) -> None:
        written = ""
        while self.tools_marker != written:
            wait = TOOLS_MARK_MIN_SECONDS - (time.monotonic() - self._tools_marked_at)
            if wait > 0:
                await asyncio.sleep(wait)
            if not self._running or self._bridge is None:
                return  # paused: the next life's ``open`` carries the mark
            self._tools_marked_at = time.monotonic()
            written = self.tools_marker
            logger.info("mcp_stream_link_tools_changed", service_id=self.service_id,
                        instance_key=self.instance_key, marker=written)
            try:
                await self._announce(STATE_OPEN)
            except Exception as exc:
                # The mark stays in memory: the next beat of the state entry carries it.
                logger.error("mcp_stream_link_tools_mark_failed", service_id=self.service_id, error=str(exc),
                             error_type=type(exc).__name__, exc_info=True)
                return
            if self.proxy is not None:
                # After the mark, so a worker the event wakes reads a state entry that already names it.
                await self.proxy.publish_event(EVENT_TOOLS_CHANGED, {"marker": written, "life": self.life})

    async def pause(self) -> None:
        """Before a snapshot: stop reading and close every Valkey use; the server and its session stay.

        The state stream says ``closed`` first, so an owner that kept this
        link ensures the seat again instead of writing to a stream nobody
        reads.
        """
        if not self._running:
            return
        self._running = False
        try:
            await self._announce(STATE_CLOSED)
        except Exception as exc:
            logger.error("mcp_stream_link_close_not_announced", service_id=self.service_id, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
        await self._stop_reading()
        if self.proxy is not None:
            await self.proxy.pause_streams()
        if self._bridge is not None:
            await self._bridge.shutdown()
            self._bridge = None
        forget_link_key(self.routing_prefix)
        logger.info("mcp_stream_link_paused", service_id=self.service_id, instance_key=self.instance_key,
                    child_kept=self.proxy is not None)

    async def resume(self, secret: str) -> None:
        """After a restore: this life's key, Valkey again, and the proxy reading for the server it kept."""
        self._key = derive_link_key(secret, self.instance_key)
        await self._open()
        logger.info("mcp_stream_link_resumed", service_id=self.service_id, instance_key=self.instance_key,
                    life=self.life, child_kept=self.proxy is not None)

    async def _stop_reading(self) -> None:
        for task in list(self._handling):
            # A spawn under way finishes before a pause or a stop: its answer and its discard need Valkey.
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def stop(self) -> None:
        """Stop reading, stop the server, and let the key go."""
        self._running = False
        if self._tools_mark is not None:
            self._tools_mark.cancel()
            self._tools_mark = None
        await self._stop_reading()
        if self.proxy is not None:
            await self.proxy.stop()
            self.proxy = None
        if self._bridge is not None:
            await self._bridge.shutdown()
            self._bridge = None
        forget_link_key(self.routing_prefix)

    async def _serve(self) -> None:
        while self._running:
            try:
                messages = await self._bridge.consume_messages(self.link_stream, self._group, self._consumer,
                                                               count=10, block_ms=1000)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("mcp_stream_link_read_failed", service_id=self.service_id, error=str(exc),
                             error_type=type(exc).__name__, exc_info=True)
                await asyncio.sleep(1.0)
                continue
            for entry in messages:
                # Handled beside the reading: a server slow to start must not make this seat look gone
                # (an owner reads how long ago the seat last asked for its link's entries).
                task = asyncio.create_task(self._handle_then_discard(entry))
                self._handling.add(task)
                task.add_done_callback(self._handling.discard)
            if time.monotonic() - self._announced_at >= STATE_BEAT_SECONDS:
                try:
                    await self._announce(STATE_OPEN)
                except Exception as exc:
                    logger.error("mcp_stream_link_beat_failed", service_id=self.service_id, error=str(exc),
                                 error_type=type(exc).__name__, exc_info=True)

    async def _handle_then_discard(self, entry: Dict[str, Any]) -> None:
        try:
            async with self._spawn_lock:  # one spawn at a time: each may replace the server
                await self._handle(entry)
        except Exception as exc:
            logger.error("mcp_stream_link_entry_failed", service_id=self.service_id, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
        finally:
            await self._discard(entry)

    async def _discard(self, entry: Dict[str, Any]) -> None:
        """Acknowledge and delete a link entry: a ``spawn`` carries credentials and is read once."""
        message_id = entry.get("message_id")
        if not message_id:
            return
        try:
            await self._bridge.acknowledge_message(self.link_stream, self._group, message_id)
            await self._bridge.redis_client.xdel(self.link_stream, message_id)
        except Exception as exc:
            logger.error("mcp_stream_link_discard_failed", service_id=self.service_id, message_id=str(message_id),
                         error=str(exc), error_type=type(exc).__name__, exc_info=True)

    async def _handle(self, entry: Dict[str, Any]) -> None:
        request_id = str(entry.get("request_id") or "")
        if entry.get("decode_error"):
            # Sealed under another key, or not sealed for this link: nothing of it is acted on.
            logger.warning("mcp_stream_link_entry_refused", service_id=self.service_id, request_id=request_id,
                           reason=str((entry.get("decode_error") or {}).get("code") or ""))
            if request_id:
                await self._answer(request_id, error="the link entry could not be opened")
            return
        try:
            request = MCPRequestMessage(**entry["message_data"])
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("mcp_stream_link_entry_malformed", service_id=self.service_id, request_id=request_id,
                           error_type=type(exc).__name__)
            if request_id:
                await self._answer(request_id, error="malformed link request")
            return
        method = str(request.jsonrpc_request.get("method") or "")
        params = request.jsonrpc_request.get("params") or {}
        if method == ANSWER_METHOD:
            # A person's answer to a question this seat's server asked: the proxy hands it to the server.
            taken = self.proxy is not None and self.proxy.answer_ask(
                str(params.get("ask_id") or ""), str(params.get("action") or ""),
                params.get("content") if isinstance(params.get("content"), dict) else None)
            await self._answer(request.id, result={"delivered": bool(taken)})
            return
        if method != SPAWN_METHOD:
            await self._answer(request.id, error=f"a stream link does not take {method!r}")
            return
        try:
            result = await self._spawn(LinkSpawn(**params))
        except Exception as exc:
            logger.error("mcp_stream_link_spawn_failed", service_id=self.service_id, request_id=request.id,
                         error=str(exc), error_type=type(exc).__name__, exc_info=True)
            from motet.core.commands.public_errors import SERVER_DID_NOT_START

            await self._answer(request.id, error=f"{self.service_id}{SERVER_DID_NOT_START}{exc}")
            return
        await self._answer(request.id, result=result)

    def _server_serves(self) -> bool:
        """Whether the server this seat started still answers: its proxy runs, has not given up restarting it, and
        its process has not exited. A ``spawn`` for a server that does not is a new start, never ``already``."""
        proxy = self.proxy
        if proxy is None or not proxy.is_running or proxy.stats.status == "failed":
            return False
        process = getattr(proxy, "mcp_process", None)
        return process is None or process.returncode is None

    async def _spawn(self, spawn: LinkSpawn) -> Dict[str, Any]:
        """Start the server for ``spawn``, or answer for the child already running from the same one."""
        from motet.core.mcp.proxy.proxy import MCPServerConfig, MotetMCPProxy

        command = ServerCommand(command=spawn.command, args=list(spawn.args), working_dir=spawn.working_dir)
        env = dict(spawn.env)
        if spawn.log_key:
            # The server's output lines are sealed for the tenant under the owner's data key.
            from motet.core.seat import tenant_log

            if not tenant_log.set_handed_sealer(spawn.log_key):
                logger.warning("mcp_stream_link_log_key_unusable", service_id=self.service_id)
        digest = spawn_digest({**env, "\x00http_url": spawn.http_url} if spawn.http_url else env, command)
        if self._server_serves() and digest == self.digest:
            if spawn.review != self.review:
                # The same server under another review: the hold is swapped where it stands, the child untouched.
                self.proxy.set_review(spawn.review)
                self.review = spawn.review
                logger.info("mcp_stream_link_review_replaced", service_id=self.service_id,
                            instance_key=self.instance_key, pid=self.proxy.stats.process_pid)
            return {"ready": True, "already": True, "pid": self.proxy.stats.process_pid, "revision": self.revision,
                    "life": self.life, STATE_TOOLS_FIELD: self.tools_marker}
        if self.proxy is not None:
            # Another command or environment (a credential changed): this child is replaced.
            await self.proxy.stop()
            self.proxy = None
            self.digest = ""
        config = MCPServerConfig(server_id=self.service_id, command=spawn.command, args=list(spawn.args), env=env,
                                 working_dir=spawn.working_dir, review=spawn.review)
        proxy = MotetMCPProxy(config, context_id=self.instance_key, tenant_id=self.tenant_id or None,
                              project_id=self.project_id or None, worker_id=self.routing_prefix)

        async def start_child() -> Any:
            if spawn.http_url:
                return await self._start_child(env, command, http_url=spawn.http_url)
            return await self._start_child(env, command)

        proxy.start_child = start_child
        proxy.on_tools_list_changed = self.tools_changed
        proxy.carries_asks = True  # this seat's link carries a server's question to the call's worker
        await proxy.start()
        self.proxy = proxy
        self.digest = digest
        self.revision = spawn.revision
        self.review = spawn.review
        logger.info("mcp_stream_link_spawned", service_id=self.service_id, instance_key=self.instance_key,
                    pid=proxy.stats.process_pid)
        return {"ready": True, "already": False, "pid": proxy.stats.process_pid, "revision": self.revision,
                "life": self.life, STATE_TOOLS_FIELD: self.tools_marker}

    async def _answer(self, request_id: str, *, result: Optional[Dict[str, Any]] = None, error: str = "") -> None:
        body: Dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
        if error:
            body["error"] = {"code": -32000, "message": error}
        else:
            body["result"] = result or {}
        message = MCPResponseMessage(service_id=self.service_id, instance_key=self.instance_key,
                                     request_id=request_id, jsonrpc_response=body)
        await self._bridge.publish_message(self.response_stream, message)


__all__ = ["McpStreamLinkServer", "StartChild"]
