"""
Motet - Remote MCP Server Bridge

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    The process that connects a tenant's remote MCP server (an ``https``
    URL speaking Streamable HTTP) to Motet. The server's MCP server seat
    runs it as an ordinary stdio server (the internet, nothing of the
    platform), and the seat's proxy speaks to it. It is
    the only code that talks to the URL, and it holds every rule for that
    connection:

    - the URL is checked before the first connect (``remote_url_refusal``:
      public ``https`` only, the operator's host lists; a query is allowed
      unless a parameter name reads as a credential), and every connect
      dials only addresses its resolver checked (``pinned_session``), so a
      rebinding answer is never used;
    - redirects are refused, naming the target, since a ``307`` on a POST
      would carry the credential elsewhere;
    - one message from the server is at most 8 MiB, a listing at most 500
      tools; ``tool_fit_problem`` names a tool too large to offer (a
      description over 4,000 characters, a schema over 32 KiB), which a
      review marks ``unfit``.

    On the seat's side it answers ``initialize`` itself (the server's
    name and version, Motet's own capabilities), ``ping``, ``tools/list``
    (every page of the server's listing, as one answer) and ``tools/call``;
    anything else is "method not found". A server's ``tools/list_changed``
    notification is passed on. The seat's proxy holds what it answers to the
    server's review, as it does for every installed server (``tool_review``).

Dependencies:
    - motet.core.mcp.transports.streamable_http: the Streamable HTTP client
    - motet.core.security.endpoint_urls: the URL rule and the pinned-address session
    - motet.core.security.egress: the operator's allow and deny host lists
    - motet.core.config: those lists and the local-only private-address setting
    - aiohttp, structlog (to stderr: stdout carries the protocol)

Usage:
    MOTET_REMOTE_MCP_URL=https://mcp.linear.app/mcp \\
    MOTET_REMOTE_MCP_CREDENTIAL=<token> \\
    python -m motet.core.mcp.remote_bridge

    bridge = RemoteBridge(RemoteMCPClient(url, credential=token, session=pinned_session()))
    reply = await bridge.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})

Notes:
    - The credential goes in ``Authorization: Bearer <credential>``, or as
      the raw value of ``MOTET_REMOTE_MCP_KEY_HEADER`` when that names
      another header. No credential sends no header.
    - Timeouts: connect 10 s, ``initialize`` 15 s, a listing 30 s, a call
      ``MOTET_REMOTE_MCP_CALL_TIMEOUT_SECONDS`` (default 30, at most 300).
    - Beyond its tools, a server's resources and prompts requests
      (``PASSED_THROUGH``) are passed to it as sent, each only when the
      server's ``initialize`` declared that capability; the bridge's own
      ``initialize`` answer names the same ones.
    - The bridge keeps nothing between calls but its MCP session. A server
      that answers ``404`` to a request on an expired session gets a new
      session and the request once more; a connection error on a listing
      is retried once on a new session, on a call it is reported and the
      next request starts a new session.
    - A URL refused at start leaves the bridge answering every request
      with the refusal, so each caller is told the reason.
    - ``allow_private`` is the one read of the local-only private-address
      setting (``MOTET_MCP_REMOTE_ALLOW_PRIVATE``) for every remote MCP,
      sign-in and image-registry fetch; ``RemoteBridge.list_tools`` and
      ``failure_reason`` are what an admin's review listing uses too.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any, Callable, Dict, List, Optional, Set

import aiohttp
import structlog

if __name__ == "__main__":
    # stdout carries the protocol: every log line, those Motet's imports write included, goes to stderr.
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=sys.stderr))

from motet.core.mcp.transports.streamable_http import StreamableHTTPClientMixin  # noqa: E402

logger = structlog.get_logger(__name__)

ENV_URL = "MOTET_REMOTE_MCP_URL"
ENV_CREDENTIAL = "MOTET_REMOTE_MCP_CREDENTIAL"
ENV_KEY_HEADER = "MOTET_REMOTE_MCP_KEY_HEADER"
ENV_CALL_TIMEOUT = "MOTET_REMOTE_MCP_CALL_TIMEOUT_SECONDS"
ENV_SERVER_ID = "MOTET_REMOTE_MCP_SERVER_ID"

MAX_MESSAGE_BYTES = 8 * 1024 * 1024
MAX_TOOLS = 500
MAX_DESCRIPTION_CHARS = 4000
MAX_SCHEMA_BYTES = 32 * 1024
CONNECT_TIMEOUT_SECONDS = 10.0
INITIALIZE_TIMEOUT_SECONDS = 15
LIST_TIMEOUT_SECONDS = 30
DEFAULT_CALL_TIMEOUT_SECONDS = 30
MAX_CALL_TIMEOUT_SECONDS = 300
MAX_LIST_PAGES = 50
PROTOCOL_VERSION = "2025-11-25"

# JSON-RPC error codes the bridge answers with.
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
SERVER_ERROR = -32000
# What a server is asked beyond its tools, passed to it as sent: method -> the capability that offers it.
PASSED_THROUGH: Dict[str, str] = {
    "resources/list": "resources", "resources/read": "resources", "resources/templates/list": "resources",
    "prompts/list": "prompts", "prompts/get": "prompts",
}


def allow_private(config: Any = None) -> bool:
    """Whether remote MCP and sign-in endpoints may be private addresses or plain ``http`` (a local stack only):
    ``MOTET_MCP_REMOTE_ALLOW_PRIVATE``, read from ``config`` when given."""
    if config is None:
        from motet.core.config import get_config
        config = get_config()
    return bool(config.mcp_remote_allow_private)


def remote_url_refusal(url: str, *, config: Any = None, resolve: bool = True,
                       resolver: Optional[Callable[..., Any]] = None) -> Optional[str]:
    """Why a remote MCP server's URL is refused, or None: the endpoint rule (a query allowed) and the operator's host
    lists."""
    from motet.core.security.egress import is_host_allowed
    from motet.core.security.endpoint_urls import endpoint_url_refusal

    if config is None:
        from motet.core.config import get_config
        config = get_config()
    # The bridge posts to the URL as given, so a query is the server's own settings (credential names refused).
    kwargs: Dict[str, Any] = {"allow_private": allow_private(config), "allow_query": True,
                              "resolve": resolve}
    if resolver is not None:
        kwargs["resolver"] = resolver
    why = endpoint_url_refusal(url, **kwargs)
    if why:
        return why
    if not is_host_allowed(url, config.mcp_remote_allow_domains, config.mcp_remote_deny_domains):
        return "the operator's host list does not allow this server"
    return None


def tool_fit_problem(tool: Dict[str, Any]) -> Optional[str]:
    """Why a listed tool cannot be offered (too large, or no name), or None."""
    name = tool.get("name")
    if not isinstance(name, str) or not name:
        return "the tool has no name"
    description = tool.get("description") or ""
    if len(str(description)) > MAX_DESCRIPTION_CHARS:
        return f"its description is longer than {MAX_DESCRIPTION_CHARS} characters"
    schema = tool.get("inputSchema") or {}
    if len(json.dumps(schema, separators=(",", ":"))) > MAX_SCHEMA_BYTES:
        return f"its input schema is larger than {MAX_SCHEMA_BYTES // 1024} KiB"
    return None


def call_timeout_seconds(environ: Optional[Dict[str, str]] = None) -> int:
    """The per-call timeout from the environment, held to 1 through 300 seconds."""
    raw = (environ if environ is not None else os.environ).get(ENV_CALL_TIMEOUT, "")
    try:
        value = int(raw) if raw.strip() else DEFAULT_CALL_TIMEOUT_SECONDS
    except ValueError:
        value = DEFAULT_CALL_TIMEOUT_SECONDS
    return max(1, min(value, MAX_CALL_TIMEOUT_SECONDS))


class BridgeError(Exception):
    """A request the bridge answers with a JSON-RPC error."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class RemoteMCPClient(StreamableHTTPClientMixin):
    """The Streamable HTTP client for one remote server: its credential, no redirects, capped messages."""

    def __init__(self, url: str, *, session: aiohttp.ClientSession, credential: str = "",
                 key_header: str = "", service_id: str = "remote") -> None:
        self.init_streamable_http_state()
        self.session = session
        self.base_url = url
        self.service_id = service_id
        self.logger = logger.bind(service_id=service_id)
        self.streamable_http_sse = True
        self.protocol_version = PROTOCOL_VERSION
        self.on_tools_list_changed = None
        self._credential = credential
        self._key_header = key_header.strip() or "Authorization"

    def _extra_request_headers(self) -> Dict[str, str]:
        if not self._credential:
            return {}
        if self._key_header.lower() == "authorization":
            return {"Authorization": f"Bearer {self._credential}"}
        return {self._key_header: self._credential}

    def _max_message_bytes(self) -> Optional[int]:
        return MAX_MESSAGE_BYTES

    def _follow_redirects(self) -> bool:
        return False

    async def request(self, method: str, params: Dict[str, Any], *, timeout_seconds: int,
                      retry_on_connection_error: bool) -> Dict[str, Any]:
        """One request on the current MCP session, starting a new one where the old one is gone."""
        try:
            await self._ensure_initialized(timeout_seconds=INITIALIZE_TIMEOUT_SECONDS)
            return await self._post_jsonrpc(method, params, timeout_seconds=timeout_seconds)
        except aiohttp.ClientResponseError as exc:
            # 404 on a request that named a session: the server ended it before reading the request.
            if exc.status != 404 or not self._mcp_session_id:
                raise
            self.logger.info("remote_mcp_session_expired", method=method)
        except (aiohttp.ClientConnectionError, ConnectionError):
            self.reset_mcp_session()
            if not retry_on_connection_error:
                raise
            self.logger.info("remote_mcp_connection_retry", method=method)
        self.reset_mcp_session()
        await self._ensure_initialized(timeout_seconds=INITIALIZE_TIMEOUT_SECONDS)
        return await self._post_jsonrpc(method, params, timeout_seconds=timeout_seconds)

    async def close(self) -> None:
        await self._stop_notification_listener()
        if self.session is not None and not self.session.closed:
            await self.session.close()


def failure_reason(exc: BaseException) -> str:
    """A short, plain reason for a failed request, for the answer the caller reads."""
    if isinstance(exc, aiohttp.ClientConnectorError):
        cause = exc.os_error if getattr(exc, "os_error", None) else exc
        return f"cannot reach the server: {cause}"[:500]
    if isinstance(exc, aiohttp.ClientResponseError):
        return f"the server answered {exc.status} {exc.message}"[:500]
    if isinstance(exc, asyncio.TimeoutError):
        return "the server did not answer in time"
    return (str(exc) or type(exc).__name__)[:500]


class RemoteBridge:
    """Answers the seat proxy's MCP requests from the remote server."""

    def __init__(self, client: Optional[RemoteMCPClient], *,
                 call_timeout: int = DEFAULT_CALL_TIMEOUT_SECONDS, refusal: Optional[str] = None,
                 notify: Optional[Callable[[Dict[str, Any]], None]] = None) -> None:
        self._client = client
        self._call_timeout = call_timeout
        self._refusal = refusal
        self._notify = notify
        if client is not None and notify is not None:
            client.on_tools_list_changed = self._tools_list_changed

    def _tools_list_changed(self) -> None:
        if self._notify is not None:
            self._notify({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})

    def _require_client(self) -> RemoteMCPClient:
        if self._refusal or self._client is None:
            raise BridgeError(SERVER_ERROR, self._refusal or "the bridge has no server")
        return self._client

    async def handle(self, message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The reply to one message from the seat's proxy; None for a notification."""
        method = str(message.get("method") or "")
        if "id" not in message:
            return None
        request_id = message.get("id")
        raw_params = message.get("params")
        params: Dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        try:
            result = await self._dispatch(method, params)
        except BridgeError as exc:
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": exc.code, "message": exc.message}}
        except Exception as exc:
            reason = failure_reason(exc)
            logger.warning("remote_mcp_request_failed", method=method, error=reason, error_type=type(exc).__name__)
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": SERVER_ERROR, "message": reason}}
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    async def _dispatch(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if method == "initialize":
            return await self._initialize(params)
        if method == "ping":
            return {}
        if method == "tools/list":
            return await self._listing()
        if method == "tools/call":
            return await self._call_tool(params)
        if method in PASSED_THROUGH:
            return await self._pass_through(method, params)
        raise BridgeError(METHOD_NOT_FOUND, f"method not found: {method}")

    async def _offered(self) -> Dict[str, Any]:
        """The resources and prompts capabilities the server's ``initialize`` declared."""
        client = self._require_client()
        await client._ensure_initialized(timeout_seconds=INITIALIZE_TIMEOUT_SECONDS)
        told = client._server_initialize_result.get("capabilities")
        declared = told if isinstance(told, dict) else {}
        return {name: declared[name] for name in sorted(set(PASSED_THROUGH.values()))
                if isinstance(declared.get(name), dict)}

    async def _pass_through(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if PASSED_THROUGH[method] not in await self._offered():
            raise BridgeError(METHOD_NOT_FOUND, f"method not found: {method}")
        answer: Dict[str, Any] = await self._require_client().request(
            method, params, timeout_seconds=self._call_timeout, retry_on_connection_error=True)
        return answer

    async def _initialize(self, params: Dict[str, Any]) -> Dict[str, Any]:
        client = self._require_client()
        offered = await self._offered()
        info = client._server_initialize_result.get("serverInfo")
        server_info = info if isinstance(info, dict) else {}
        return {
            "protocolVersion": str(params.get("protocolVersion") or PROTOCOL_VERSION),
            "capabilities": {**offered, "tools": {"listChanged": True}},
            "serverInfo": {"name": str(server_info.get("name") or "remote")[:200],
                           "version": str(server_info.get("version") or "")[:100]},
        }

    async def _listing(self) -> Dict[str, Any]:
        """Every tool the server lists, every page, as one answer."""
        return {"tools": await self.list_tools()}

    async def list_tools(self) -> List[Dict[str, Any]]:
        """Every tool the server lists, every page."""
        client = self._require_client()
        tools: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        for _page in range(MAX_LIST_PAGES):
            params: Dict[str, Any] = {"cursor": cursor} if cursor else {}
            result = await client.request("tools/list", params, timeout_seconds=LIST_TIMEOUT_SECONDS,
                                          retry_on_connection_error=True)
            page = result.get("tools") if isinstance(result, dict) else None
            tools.extend(t for t in page or [] if isinstance(t, dict))
            if len(tools) > MAX_TOOLS:
                raise BridgeError(SERVER_ERROR, f"the server lists more than {MAX_TOOLS} tools")
            next_cursor = result.get("nextCursor") if isinstance(result, dict) else None
            if not next_cursor:
                break
            cursor = str(next_cursor)
        else:
            raise BridgeError(SERVER_ERROR, f"the server's listing runs past {MAX_LIST_PAGES} pages")
        return tools

    async def _call_tool(self, params: Dict[str, Any]) -> Dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise BridgeError(INVALID_PARAMS, "tools/call names no tool")
        client = self._require_client()
        call: Dict[str, Any] = {"name": name, "arguments": params.get("arguments") or {}}
        return await client.request("tools/call", call, timeout_seconds=self._call_timeout,
                                    retry_on_connection_error=False)


async def _stdin_reader() -> asyncio.StreamReader:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=MAX_MESSAGE_BYTES + 1024)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    return reader


def _write_stdout(message: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, separators=(",", ":")) + "\n")
    sys.stdout.flush()


async def serve_stdio(bridge: RemoteBridge, reader: asyncio.StreamReader,
                      write: Callable[[Dict[str, Any]], None]) -> None:
    """Read newline-delimited JSON-RPC from the seat's proxy and answer each request as it completes."""
    pending: Set[asyncio.Task] = set()

    async def answer(message: Dict[str, Any]) -> None:
        reply = await bridge.handle(message)
        if reply is not None:
            write(reply)

    while True:
        line = await reader.readline()
        if not line:
            break
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "not JSON"}})
            continue
        if not isinstance(message, dict):
            continue
        task = asyncio.create_task(answer(message))
        pending.add(task)
        task.add_done_callback(pending.discard)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def bridge_from_environment(environ: Optional[Dict[str, str]] = None) -> RemoteBridge:
    """The bridge the environment describes; a refused URL gives one that answers with the refusal."""
    from motet.core.security.endpoint_urls import pinned_session
    from motet.core.config import get_config

    env = environ if environ is not None else dict(os.environ)
    url = env.get(ENV_URL, "").strip()
    config = get_config()
    refusal = remote_url_refusal(url, config=config)
    if refusal:
        logger.warning("remote_mcp_url_refused", reason=refusal)
        return RemoteBridge(None, refusal=f"the server cannot be used: {refusal}",
                            notify=_write_stdout)
    session = pinned_session(allow_private=allow_private(config),
                             connect_timeout_seconds=CONNECT_TIMEOUT_SECONDS)
    client = RemoteMCPClient(url, session=session, credential=env.get(ENV_CREDENTIAL, ""),
                             key_header=env.get(ENV_KEY_HEADER, ""),
                             service_id=env.get(ENV_SERVER_ID, "") or "remote")
    return RemoteBridge(client, call_timeout=call_timeout_seconds(env), notify=_write_stdout)


__all__ = [
    "BridgeError",
    "RemoteBridge",
    "RemoteMCPClient",
    "allow_private",
    "bridge_from_environment",
    "call_timeout_seconds",
    "failure_reason",
    "remote_url_refusal",
    "serve_stdio",
    "tool_fit_problem",
]


async def _main() -> None:
    bridge = bridge_from_environment()
    try:
        await serve_stdio(bridge, await _stdin_reader(), _write_stdout)
    finally:
        if bridge._client is not None:
            await bridge._client.close()


if __name__ == "__main__":
    asyncio.run(_main())


