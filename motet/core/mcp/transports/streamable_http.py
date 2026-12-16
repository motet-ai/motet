"""
Motet - Streamable HTTP MCP Client

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    The client side of MCP's Streamable HTTP transport, which the remote
    server bridge (``motet.core.mcp.remote_bridge``) speaks: JSON-RPC requests and
    notifications by POST, the ``initialize`` handshake once per MCP session
    (``mcp-session-id``), responses read as JSON or as a text/event-stream,
    the GET event stream as a fallback for a ``202``/``204`` answer, and the
    standing GET event stream that carries ``notifications/tools/list_changed``.

    A class mixes it in beside its own lifecycle and supplies the HTTP
    session and the attributes listed below. Three hooks let a caller tighten
    it without a second client: headers added to every request
    (``_extra_request_headers``), a cap on any one message's bytes
    (``_max_message_bytes``) and whether a redirect is followed
    (``_follow_redirects``).

Dependencies:
    - aiohttp: the HTTP session the mixing class owns
    - asyncio: the initialize lock, timeouts and the notification listener task

Usage:
    from motet.core.mcp.transports.streamable_http import StreamableHTTPClientMixin

    class MyClient(StreamableHTTPClientMixin):
        def __init__(self, url: str, session: aiohttp.ClientSession):
            self.init_streamable_http_state()
            self.session, self.base_url, self.service_id = session, url, "linear"
            self.streamable_http_sse, self.protocol_version = True, "2025-11-25"
            self.logger = structlog.get_logger(__name__)

    result = await client._post_jsonrpc("tools/list", {}, timeout_seconds=30)

Notes:
    - The mixing class sets ``session``, ``base_url``, ``service_id``,
      ``logger``, ``streamable_http_sse`` and ``protocol_version``, and calls
      ``init_streamable_http_state`` (or sets the same state) before a request.
    - ``initialize`` is retried on a reset or refused connection (0.25, 0.5,
      1 s apart), since a server that has just started may refuse the first
      connection; other requests are not retried here.
    - A redirect the client does not follow fails the request with
      ``MCPRedirectRefused`` naming the target; a message over the byte cap
      fails it with ``MCPMessageTooLarge``.
    - A server notification inside a POST's event stream, or on the
      standing GET stream, reaches ``_on_server_notification``; a
      ``tools/list_changed`` there calls ``on_tools_list_changed`` when the
      mixing class sets one.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Tuple

import aiohttp
from motet.log_safety import content_shape


class MCPRedirectRefused(RuntimeError):
    """The server answered with a redirect the client does not follow."""


class MCPMessageTooLarge(RuntimeError):
    """One message from the server was larger than the client's cap."""


class StreamableHTTPClientMixin:
    """MCP Streamable HTTP requests over the mixing class's ``aiohttp`` session."""

    # initialize against a server that is still coming up: 0.25, 0.5, 1 s apart.
    _INITIALIZE_ATTEMPTS = 4

    session: Optional[aiohttp.ClientSession]
    base_url: str
    service_id: str
    logger: Any
    streamable_http_sse: bool
    protocol_version: str
    _initialized: bool
    _initialize_lock: asyncio.Lock
    _mcp_session_id: Optional[str]
    _server_capabilities: Dict[str, Any]
    _notification_task: Optional[asyncio.Task]
    _server_initialize_result: Dict[str, Any]
    on_tools_list_changed: Optional[Callable[[], None]]

    def init_streamable_http_state(self) -> None:
        """A new client's session state: not initialized, no MCP session yet."""
        self._initialized = False
        self._initialize_lock = asyncio.Lock()
        self._mcp_session_id = None
        self._server_capabilities = {}
        self._server_initialize_result = {}
        self._notification_task = None

    def reset_mcp_session(self) -> None:
        """Forget the MCP session, so the next request initializes a new one."""
        self._initialized = False
        self._mcp_session_id = None
        self._server_capabilities = {}
        self._server_initialize_result = {}

    # Hooks a mixing class overrides to tighten the client.

    def _extra_request_headers(self) -> Dict[str, str]:
        """Headers added to every request (a bearer token, say); none by default."""
        return {}

    def _max_message_bytes(self) -> Optional[int]:
        """The largest message read from the server, or None for no cap."""
        return None

    def _follow_redirects(self) -> bool:
        """Whether a 3xx answer is followed; True by default."""
        return True

    def _require_session(self) -> aiohttp.ClientSession:
        session = self.session
        if session is None or getattr(session, "closed", False):
            raise RuntimeError("HTTP client session not initialized or closed")
        return session

    def _check_response(self, response: aiohttp.ClientResponse) -> None:
        """Refuse a redirect the client does not follow, then raise on an error status."""
        if 300 <= response.status < 400:
            target = response.headers.get("Location") or "(no Location)"
            raise MCPRedirectRefused(f"the server redirected to {target}; redirects are not followed")
        response.raise_for_status()

    async def _read_json(self, response: aiohttp.ClientResponse) -> Any:
        cap = self._max_message_bytes()
        if cap is None:
            return await response.json()
        body = bytearray()
        async for chunk in response.content.iter_any():
            body.extend(chunk)
            if len(body) > cap:
                raise MCPMessageTooLarge(f"a message from the server is larger than {cap} bytes")
        return json.loads(bytes(body).decode("utf-8"))

    async def _sse_events(self, response: aiohttp.ClientResponse) -> AsyncIterator[Dict[str, str]]:
        """The complete events of an event-stream body, holding at most one capped message."""
        cap = self._max_message_bytes()
        buffer = ""
        async for chunk in response.content.iter_any():
            if not chunk:
                continue
            buffer += chunk.decode("utf-8", errors="replace").replace("\r\n", "\n")
            events, buffer = self._extract_sse_events(buffer)
            for event in events:
                yield event
            if cap is not None and len(buffer) > cap:
                raise MCPMessageTooLarge(f"a message from the server is larger than {cap} bytes")

    async def _post_jsonrpc(
        self,
        method: str,
        params: Dict[str, Any],
        timeout_seconds: int = 30,
        ensure_initialized: bool = True,
    ) -> Dict[str, Any]:
        """
        Send a JSON-RPC request via POST and return the result (ADR-0076).
        When streamable_http_sse is True and response is text/event-stream,
        parses SSE and extracts the JSON-RPC response for our request id.
        """
        if ensure_initialized and method != "initialize":
            await self._ensure_initialized(timeout_seconds=timeout_seconds)

        request_id = str(uuid.uuid4())
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        }
        headers = self._get_json_request_headers()
        session = self._require_session()
        async with session.post(
            self.base_url,
            json=payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
            allow_redirects=self._follow_redirects(),
        ) as response:
            self._check_response(response)
            mcp_session_id = response.headers.get("mcp-session-id")
            if mcp_session_id:
                self._mcp_session_id = mcp_session_id
            content_type = (response.headers.get("Content-Type") or "").lower()
            if self.streamable_http_sse and "text/event-stream" in content_type:
                return await self._parse_sse_response(response, request_id, timeout_seconds)
            if self.streamable_http_sse and response.status in (202, 204):
                return await self._consume_sse_via_get(request_id, timeout_seconds)
            data = await self._read_json(response)
        if not isinstance(data, dict):
            raise RuntimeError(f"MCP response to {method} is not a JSON object")
        if "error" in data:
            raise RuntimeError(f"MCP server error: {data['error']}")
        if str(data.get("id")) not in {"", "None", request_id}:
            raise RuntimeError(
                f"MCP response id mismatch for {method}: expected {request_id}, got {data.get('id')}"
            )
        result: Dict[str, Any] = data.get("result") or {}
        return result

    async def _post_notification(
        self,
        method: str,
        params: Dict[str, Any],
        timeout_seconds: int = 30,
    ) -> None:
        """Send a JSON-RPC notification via POST (no id/result expected)."""
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        headers = self._get_json_request_headers()
        session = self._require_session()
        async with session.post(
            self.base_url,
            json=payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
            allow_redirects=self._follow_redirects(),
        ) as response:
            self._check_response(response)

    async def _ensure_initialized(self, timeout_seconds: int = 30) -> None:
        """Ensure MCP initialize handshake completes once per transport session."""
        if self._initialized:
            return
        async with self._initialize_lock:
            if self._initialized:
                return
            # A server a call has just started may reset or refuse the first
            # connection while it comes up. initialize is safe to repeat; a
            # tool call is not, so only this request is retried.
            init_result: Dict[str, Any] = {}
            for attempt in range(self._INITIALIZE_ATTEMPTS):
                try:
                    init_result = await self._post_jsonrpc(
                        "initialize",
                        {
                            "protocolVersion": self.protocol_version,
                            "capabilities": {},
                            "clientInfo": {
                                "name": "imf-http-mcp-transport",
                                "version": "1.0.0",
                            },
                        },
                        timeout_seconds=timeout_seconds,
                        ensure_initialized=False,
                    )
                    break
                except (aiohttp.ClientConnectionError, ConnectionError) as exc:
                    if attempt + 1 >= self._INITIALIZE_ATTEMPTS:
                        raise
                    delay = 0.25 * (2 ** attempt)
                    self.logger.info(
                        "http_mcp_initialize_retry",
                        service_id=self.service_id, attempt=attempt + 1, delay_seconds=delay, error=str(exc),
                    )
                    await asyncio.sleep(delay)
            await self._post_notification(
                "notifications/initialized",
                {},
                timeout_seconds=timeout_seconds,
            )
            self._initialized = True
            capabilities = init_result.get("capabilities") if isinstance(init_result, dict) else None
            self._server_capabilities = capabilities if isinstance(capabilities, dict) else {}
            self._server_initialize_result = init_result if isinstance(init_result, dict) else {}
            self.logger.info(
                "HTTP MCP session initialized",
                service_id=self.service_id,
                protocol_version=self.protocol_version,
            )
            self._start_notification_listener()

    async def _parse_sse_response(
        self,
        response: aiohttp.ClientResponse,
        request_id: str,
        timeout_seconds: int,
    ) -> Dict[str, Any]:
        """
        Parse Server-Sent Events body for JSON-RPC messages (ADR-0076).
        Returns the result of the message whose id matches request_id.
        """
        async with asyncio.timeout(timeout_seconds):
            async for event in self._sse_events(response):
                msg = self._decode_sse_event_json(event)
                if not msg:
                    continue
                if msg.get("id") is None and msg.get("method"):
                    self._on_server_notification(msg)
                    continue
                if str(msg.get("id")) != str(request_id):
                    continue
                if "error" in msg:
                    raise RuntimeError(f"MCP server error: {msg['error']}")
                found: Dict[str, Any] = msg.get("result") or {}
                return found
        raise RuntimeError("SSE stream ended without matching response")

    async def _consume_sse_via_get(
        self,
        request_id: str,
        timeout_seconds: int,
    ) -> Dict[str, Any]:
        """
        Open optional Streamable HTTP GET SSE channel and wait for request result.
        """
        headers = self._get_sse_get_headers()
        session = self._require_session()
        async with session.get(
            self.base_url,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
            allow_redirects=self._follow_redirects(),
        ) as response:
            self._check_response(response)
            content_type = (response.headers.get("Content-Type") or "").lower()
            if "text/event-stream" not in content_type:
                raise RuntimeError(
                    f"Expected text/event-stream for SSE GET, got Content-Type: {content_type}"
                )
            return await self._parse_sse_response(response, request_id, timeout_seconds)

    def _extract_sse_events(self, buffer: str) -> Tuple[List[Dict[str, str]], str]:
        """
        Extract complete SSE events from a text buffer.

        SSE events are delimited by a blank line. Returns (events, remainder).
        """
        events: List[Dict[str, str]] = []
        while "\n\n" in buffer:
            raw_event, buffer = buffer.split("\n\n", 1)
            data_lines: List[str] = []
            event: Dict[str, str] = {}
            for raw_line in raw_event.split("\n"):
                if not raw_line:
                    continue
                if raw_line.startswith(":"):
                    continue
                if ":" in raw_line:
                    field, value = raw_line.split(":", 1)
                    value = value.lstrip(" ")
                else:
                    field, value = raw_line, ""
                if field == "data":
                    data_lines.append(value)
                elif field in {"event", "id", "retry"}:
                    event[field] = value
            if data_lines:
                event["data"] = "\n".join(data_lines)
            events.append(event)
        return events, buffer

    def _decode_sse_event_json(self, event: Dict[str, str]) -> Optional[Dict[str, Any]]:
        """Decode JSON payload from an SSE event `data` field."""
        data_str = (event.get("data") or "").strip()
        if not data_str or data_str == "[DONE]":
            return None
        try:
            payload = json.loads(data_str)
            if isinstance(payload, dict):
                return payload
        except json.JSONDecodeError:
            self.logger.debug(
                "Skipping non-JSON SSE data payload",
                service_id=self.service_id,
                payload=content_shape(data_str),
            )
        return None

    def _get_json_request_headers(self) -> Dict[str, str]:
        """
        Get headers for MCP JSON-RPC POST requests (Streamable HTTP, ADR-0076).

        Includes Content-Type, Accept (to allow server streaming via SSE when supported),
        the session id and the mixing class's own headers. Use for tools/list,
        tools/call, and any other JSON-RPC over POST.
        """
        headers: Dict[str, str] = dict(self._extra_request_headers())
        headers["Content-Type"] = "application/json"
        headers["Accept"] = "application/json, text/event-stream"
        if self._mcp_session_id:
            headers["mcp-session-id"] = self._mcp_session_id
        return headers

    def _get_sse_get_headers(self) -> Dict[str, str]:
        """Get headers for optional Streamable HTTP GET SSE."""
        headers: Dict[str, str] = dict(self._extra_request_headers())
        headers["Accept"] = "text/event-stream"
        if self._mcp_session_id:
            headers["mcp-session-id"] = self._mcp_session_id
        return headers

    def _on_server_notification(self, msg: Dict[str, Any]) -> None:
        """A server notification: a new tool list is passed to the listener; the rest are logged."""
        method = str(msg.get("method") or "")
        self.logger.info("http_mcp_notification", service_id=self.service_id, method=method)
        if method != "notifications/tools/list_changed":
            return
        callback = getattr(self, "on_tools_list_changed", None)
        if callable(callback):
            try:
                callback()
            except Exception as exc:
                self.logger.warning("mcp_tools_list_changed_callback_failed", service_id=self.service_id, error=str(exc))

    def _start_notification_listener(self) -> None:
        """Open the standing GET event stream when someone listens and the server announces tool-list changes."""
        if not callable(getattr(self, "on_tools_list_changed", None)):
            return
        tools_capability = (self._server_capabilities or {}).get("tools")
        if not isinstance(tools_capability, dict) or not tools_capability.get("listChanged"):
            return
        task = self._notification_task
        if task is not None and not task.done():
            return
        self._notification_task = asyncio.create_task(self._listen_for_server_notifications())

    async def _stop_notification_listener(self) -> None:
        task = getattr(self, "_notification_task", None)
        self._notification_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                self.logger.warning("http_mcp_notification_listener_stop_failed", service_id=self.service_id,
                                    error=str(exc), error_type=type(exc).__name__)

    async def _listen_for_server_notifications(self) -> None:
        """Read the server's GET event stream for notifications, reconnecting with backoff.

        A server that offers no such stream (405, 404, or no
        ``text/event-stream``) is left alone. The listener ends when the
        session is gone (a new server initializes and starts it again).
        """
        delay = 1.0
        while self._initialized and self.session is not None and not getattr(self.session, "closed", False):
            try:
                async with self.session.get(
                    self.base_url,
                    headers=self._get_sse_get_headers(),
                    timeout=aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=None),
                    allow_redirects=self._follow_redirects(),
                ) as response:
                    content_type = (response.headers.get("Content-Type") or "").lower()
                    if response.status in (400, 404, 405) or "text/event-stream" not in content_type:
                        self.logger.info(
                            "http_mcp_notification_stream_unavailable",
                            service_id=self.service_id, status=response.status, content_type=content_type,
                        )
                        return
                    self._check_response(response)
                    delay = 1.0
                    async for event in self._sse_events(response):
                        msg = self._decode_sse_event_json(event)
                        if msg and msg.get("id") is None and msg.get("method"):
                            self._on_server_notification(msg)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.warning("http_mcp_notification_stream_dropped", service_id=self.service_id, error=str(exc),
                                    retry_seconds=delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30.0)


__all__ = ["MCPMessageTooLarge", "MCPRedirectRefused", "StreamableHTTPClientMixin"]
