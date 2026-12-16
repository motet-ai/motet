"""
Motet - Motet MCP Proxy

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    Main Motet MCP proxy component for the Motet distributed framework.
    Bridges Motet Streams and MCP server stdio communication, translating
    Motet Stream messages to JSON-RPC over stdio. Stdio responses are
    NDJSON; stdout is read in chunks (not StreamReader.readline) so a
    multi-megabyte screenshot line is not dropped by the 1 MiB line cap.

Dependencies:
    - asyncio: Asynchronous communication and subprocess management
    - json: JSON-RPC protocol handling
    - subprocess: MCP server process management
    - structlog: Structured logging and observability
    - pydantic: Data validation and model definitions
    - MCP protocol and stream bridge
    - ndjson_stdout: chunked NDJSON stdout (screenshot-sized JSON-RPC lines)
    - child_env: the allowlisted environment an MCP server starts with

Usage:
    from motet.core.mcp.proxy.proxy import MotetMCPProxy

    # Create proxy
    proxy = MotetMCPProxy(
        service_id="weather",
        context_id="user123",
        command_context=context
    )

    # Start proxy
    await proxy.start()

    # Execute tool
    result = await proxy.execute_tool("get_weather", {"location": "NYC"})

Notes:
    - An MCP server starts with ``mcp_child_env(server_config.env)``: an
      allowlisted base plus the service's own environment, never its
      owner's process environment.
    - In an MCP server seat the proxy runs beside its server: the seat
      sets ``start_child``, which starts the server and returns its
      process.
    - Provides main Motet MCP proxy for distributed framework
    - Includes comprehensive protocol translation (Motet ↔ JSON-RPC)
    - Supports MCP server process management and lifecycle
    - Includes connection management and error handling
    - Supports tool execution and result processing
    - Integrates with Motet Streams and MCP protocol
    - Stdio stdout uses one NdjsonLineReader per pipe so handshake leftovers
      stay available to the live loop, and image JSON-RPC lines can exceed
      StreamReader.limit without a 30s client timeout
    - An installed server is held to its version's review
      (``server_config.review``, ``tool_review.ToolHold``): a ``tools/call``
      outside the offered tools is answered with an error and never written
      to the server, and every ``tools/list`` answer keeps only the offered
      tools that kept their shape, with what changed in its ``_meta``.
      A review that changes while the server runs replaces the hold in
      place (``set_review``); the server and its session stay
    - Every ``tools/call`` asks its server for progress with the request's id
      as the token; a report becomes a ``progress`` event, at most one per
      call every ``PROGRESS_MIN_SECONDS``
    - A server's ``elicitation/create`` during the one ``tools/call`` it
      waits on becomes an ``elicitation`` event when the seat can carry the
      answer back (``carries_asks``) and the question is a form
      (``stream_link.ask_event``); ``answer_ask`` hands the server the
      person's answer. Any other question is declined for the person
    - A server that does not start, or stops and is not restarted, is told
      on the event stream as an ``error`` event
    - What the proxy waits on is one record per request (``_Pending``:
      when it was written, whether it is a ``tools/call``, when its last
      progress event went out). A record goes when the answer comes, when
      the write to the server fails, and when the server is restarted; a
      question asked through a call ends with its record
    - A request entry that did not open (``decode_error`` from the bridge) is
      answered at once with a JSON-RPC error (``RecordUnreadable: ...`` or
      the key outage's text) and acknowledged
"""

import asyncio
import json
import os
import time
import uuid
from dataclasses import dataclass
import structlog
from collections import deque
from typing import Any, Deque, Dict, List, Optional

from pydantic import BaseModel

from motet.core.mcp.protocol import (
    infer_scope_from_instance_key,
    MCPRequestMessage,
    MCPResponseMessage,
    MCPEventMessage,
    StreamType,
    STREAM_TTL_SECONDS,
    generate_stream_name,
)
from motet.core.mcp.proxy.stream_bridge import MotetMCPStreamBridge
from motet.core.mcp.stream_link import (
    ASK_ACTIONS, ASK_WAIT_SECONDS, EVENT_ASK, EVENT_ASK_ANSWERED, EVENT_ERROR, EVENT_PROGRESS, EVENT_RESTARTED,
    EVENT_STARTED, PROGRESS_MIN_SECONDS, ask_event, progress_event,
)
from motet.core.mcp.proxy.ndjson_stdout import NdjsonLineReader, NdjsonLineTooLong
from motet.core.mcp.tool_review import ToolHold, refused_call_answer
from motet.core.utils.env import env_float
from motet.log_safety import content_shape

logger = structlog.get_logger(__name__)


def _mcp_initialize_handshake_read_timeout_seconds() -> float:
    """
    Max seconds to wait for each stdout line while completing the MCP initialize
    handshake after sending ``initialize``. Heavy servers (e.g. Playwright MCP after
    ``npx``) may need well over 30s.

    Env: MOTET_MCP_INITIALIZE_TIMEOUT_SECONDS (5–600; default 120).
    """
    return max(5.0, min(env_float("MOTET_MCP_INITIALIZE_TIMEOUT_SECONDS", 120.0), 600.0))


# MCP protocol version for stdio initialization (ADR-0076). Aligns with latest spec.
# See https://spec.modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle/
MCP_PROTOCOL_VERSION = "2025-11-25"


class MCPServerConfig(BaseModel):
    """Configuration for an MCP server instance."""
    server_id: str
    command: str
    args: List[str] = []
    env: Dict[str, str] = {}
    working_dir: Optional[str] = None
    timeout_seconds: int = 30
    max_restarts: int = 3
    restart_delay_seconds: int = 5
    exec_image: Optional[str] = None
    # The installed version's review (``x-review``); None runs the server unheld.
    review: Optional[Dict[str, Any]] = None


class ProxyStats(BaseModel):
    """Statistics for the MCP proxy."""
    proxy_id: str
    server_config: MCPServerConfig
    instance_key: str  # ADR-0058: Full instance key
    status: str
    start_time: float
    requests_processed: int = 0
    responses_sent: int = 0
    errors: int = 0
    last_activity: Optional[float] = None
    last_error: Optional[str] = None
    process_pid: Optional[int] = None
    restart_count: int = 0


def _asking_for_progress(request: Dict[str, Any]) -> Dict[str, Any]:
    """A ``tools/call`` with the request's id as its progress token (one the sender set is kept); others unchanged."""
    if request.get("method") != "tools/call" or request.get("id") is None:
        return request
    told = request.get("params")
    params: Dict[str, Any] = told if isinstance(told, dict) else {}
    carried = params.get("_meta")
    meta: Dict[str, Any] = carried if isinstance(carried, dict) else {}
    if "progressToken" in meta:
        return request
    return {**request, "params": {**params, "_meta": {**meta, "progressToken": str(request["id"])}}}


@dataclass
class _Pending:
    """One request the proxy wrote to its server and waits on."""

    started: float  # time.time() when it was written, for the answer's processing time
    is_call: bool = False  # a tools/call: the only kind a server's question can belong to
    progress_at: float = 0.0  # time.monotonic() of the last progress event written for it


class MotetMCPProxy:
    """
    Main proxy component that bridges Motet Streams and MCP server stdio.
    
    This class sits between Motet Streams and MCP server processes, translating
    messages bidirectionally:
    - Motet Stream requests → JSON-RPC over stdin
    - JSON-RPC responses from stdout → Motet Stream responses  
    - stderr logs → Motet Stream logs
    
    Key features:
    - Three-stream protocol handling (stdin/stdout/stderr)
    - Message correlation and routing
    - Health monitoring and automatic restart
    - Clean separation of JSON-RPC data from diagnostic logs
    - State preservation during proxy restarts
    """
    def _resolve_scope(
        self,
        *,
        service_id: str,
        explicit_context_id: Optional[str],
    ):
        # ADR-0058 strictness: stream naming must be config-authoritative and based on the
        # instance key its owner generated. Do NOT infer lifecycle from the
        # presence of conversation_id/task_id here (that can silently create per-conversation
        # streams for services configured as idle_timeout).
        if not explicit_context_id:
            raise ValueError(
                "MotetMCPProxy requires explicit_context_id (ADR-0058 instance_key) for stream scoping. "
                "Construct it with the instance key of the instance it serves."
            )
        if not isinstance(explicit_context_id, str) or not explicit_context_id.startswith(f"{service_id}:"):
            raise ValueError(
                f"MotetMCPProxy explicit_context_id must be an ADR-0058 instance_key starting with '{service_id}:'. "
                f"Got: {explicit_context_id!r}"
            )

        instance_key = explicit_context_id
        visibility, lifecycle = infer_scope_from_instance_key(service_id, instance_key)

        context_id = explicit_context_id
        return instance_key, visibility, lifecycle, context_id
    
    def __init__(self, config: MCPServerConfig, 
                 context_id: Optional[str] = None,
                 conversation_id: Optional[str] = None,
                 task_id: Optional[str] = None,
                 tenant_id: Optional[str] = None,
                 principal_id: Optional[str] = None,
                 project_id: Optional[str] = None,
                 worker_id: Optional[str] = None):
        """
        Initialize the Motet MCP Proxy.
        
        Args:
            config: Configuration for the MCP server
            context_id: Optional explicit context identifier (takes precedence)
            conversation_id: Optional conversation identifier for context scoping
            task_id: Optional task identifier for context scoping
            tenant_id: Optional tenant identifier for context scoping
            principal_id: Optional principal (user) identifier for context scoping
            project_id: Optional project for context scoping
            worker_id: Optional worker identifier for worker-affinity routing
        """
        self.server_config = config
        self.proxy_id = f"proxy-{config.server_id}-{str(uuid.uuid4())[:8]}"
        self.worker_id = worker_id
        self.project_id = project_id or os.getenv("MOTET_PROJECT_ID", "default")
        
        # Debug-only: constructor runs frequently under load.
        logger.debug(
            "mcp_proxy_init",
            context_id=context_id,
            conversation_id=conversation_id,
            task_id=task_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            project_id=self.project_id,
            worker_id=worker_id,
        )
        
        # Determine visibility/lifecycle and instance key
        self.instance_key, self.visibility, self.lifecycle, self.context_id = self._resolve_scope(
            service_id=config.server_id,
            explicit_context_id=context_id,
        )
        logger.debug(
            "mcp_proxy_scope_resolved",
            visibility=self.visibility.value,
            lifecycle=self.lifecycle.value,
            instance_key=self.instance_key,
        )
        
        # Initialize stream bridge
        self.stream_bridge = MotetMCPStreamBridge(f"{self.proxy_id}_bridge")
        
        # Stream names carry the routing prefix (the seat's id)
        self.request_stream = generate_stream_name(
            service_id=config.server_id,
            visibility=self.visibility,
            instance_key=self.instance_key,
            stream_type=StreamType.REQUESTS,
            routing_prefix=worker_id,
        )
        self.response_stream = generate_stream_name(
            service_id=config.server_id,
            visibility=self.visibility,
            instance_key=self.instance_key,
            stream_type=StreamType.RESPONSES,
            routing_prefix=worker_id,
        )
        self.event_stream = generate_stream_name(
            service_id=config.server_id,
            visibility=self.visibility,
            instance_key=self.instance_key,
            stream_type=StreamType.EVENTS,
            routing_prefix=worker_id,
        )
        
        # MCP server process management (direct subprocess - Option 3.5)
        self.mcp_process: Optional[Any] = None
        self._request_task: Optional[asyncio.Task[None]] = None
        self._health_task: Optional[asyncio.Task[None]] = None
        self._stdout_lines: Optional[NdjsonLineReader] = None
        self._stdout_source: Any = None
        self.consumer_name = f"consumer-{self.proxy_id}"
        self.group_name = f"group-{config.server_id}-{self.instance_key}"
        
        # State tracking
        self.stats = ProxyStats(
            proxy_id=self.proxy_id,
            server_config=config,
            instance_key=self.instance_key,
            status="initialized",
            start_time=time.time()
        )
        
        # Request correlation
        self._pending_requests: Dict[str, _Pending] = {}  # the requests it wrote to the server and waits on
        # A question the server asked and a worker was handed: ask id -> (the call's id, the answer awaited).
        self._asks: Dict[str, Any] = {}
        self._asking: set = set()  # the tasks that wait for those answers
        # Set by the proxy's owner when it can carry a server's question to the call's worker.
        self.carries_asks = False
        self._hold = ToolHold.of(config.review)
        # tools/list request id -> whether it asked for the first page (a whole listing unless it pages on).
        self._pending_listings: Dict[str, bool] = {}
        self._running = False
        # The server's last stderr lines, for the exit summary's exception type; never logged.
        self._stderr_tail: Deque[str] = deque(maxlen=40)
        self._shutdown_event = asyncio.Event()
        # Warm snapshot support (ADR-0152): streams pause while the child
        # keeps running; one child restart is budgeted after each resume for
        # a server whose pipes or outbound sockets went stale in the freeze.
        self._streams_paused = False
        self._resumed_at: Optional[float] = None
        self._restart_after_resume_budget = 0
        # Set by the proxy's owner: called when the server announces notifications/tools/list_changed.
        self.on_tools_list_changed = None
        # Set where the proxy runs beside its child (an MCP server seat serving its stream link):
        # starts the child and returns its process, in place of a host subprocess.
        self.start_child: Optional[Any] = None
        
    async def start(self) -> None:
        """Start the proxy and begin processing messages."""
        start_time = time.time()
        try:
            logger.info("Starting Motet MCP Proxy",
                       proxy_id=self.proxy_id,
                       server_id=self.server_config.server_id,
                       instance_key=self.instance_key,
                       visibility=self.visibility.value,
                       lifecycle=self.lifecycle.value)
            
            # Initialize stream bridge
            await self.stream_bridge.initialize()
            
            # Start MCP server process
            await self._start_mcp_server()
            
            # Create consumer groups for streams
            await self._setup_consumer_groups()
            await self._refresh_stream_ttls()
            
            # Start message processing tasks
            self._running = True
            self.stats.status = "running"
            
            # Publish startup event
            await self._publish_event(EVENT_STARTED, {
                "proxy_id": self.proxy_id,
                "server_id": self.server_config.server_id,
                "instance_key": self.instance_key,
                "process_pid": self.mcp_process.pid if self.mcp_process else None
            })
            
            # Start processing loops in background
            self._request_task = asyncio.create_task(self._process_requests())
            self._start_child_readers()
            self._health_task = asyncio.create_task(self._health_monitor())

            total_elapsed = (time.time() - start_time) * 1000
            logger.info("mcp_proxy_started_successfully",
                       proxy_id=self.proxy_id,
                       server_id=self.server_config.server_id,
                       instance_key=self.instance_key,
                       total_startup_ms=int(total_elapsed),
                       process_pid=self.mcp_process.pid if self.mcp_process else None,
                       request_stream=self.request_stream,
                       response_stream=self.response_stream,
                       group_name=self.group_name,
                       consumer_name=self.consumer_name)
            
        except Exception as e:
            self.stats.errors += 1
            self.stats.last_error = str(e)
            self.stats.status = "error"
            
            logger.error("Failed to start Motet MCP Proxy",
                        proxy_id=self.proxy_id,
                        error=str(e))
            
            await self._publish_event(EVENT_ERROR, {
                "error": str(e),
                "status": "startup_failed"
            })
            
            raise
    
    async def _start_mcp_server(self) -> None:
        """
        Start the MCP server process using Python subprocess (Option 3.5 - No tmux).
        
        This proxy owns and manages the MCP server subprocess directly using
        asyncio subprocess management for clean 1:1 relationship.
        """
        try:
            logger.info("Starting MCP server subprocess",
                       proxy_id=self.proxy_id,
                       server_id=self.server_config.server_id,
                       command=self.server_config.command,
                       args=self.server_config.args)
            
            # An allowlisted base plus the service's own environment; never
            # this process's (it may hold platform secrets).
            from motet.core.mcp.proxy.child_env import mcp_child_env

            env = mcp_child_env(self.server_config.env)
            
            # Prepare command
            cmd = [self.server_config.command] + self.server_config.args

            subprocess_start = time.time()
            if self.start_child is not None:
                self.mcp_process = await self.start_child()
            else:
                # Launch the MCP server subprocess
                # Set large buffer limit for JSON-RPC responses
                is_openapi_adapter = any("openapi_adapter" in str(arg) for arg in cmd)
                buffer_limit = (
                    10 * 1024 * 1024 if is_openapi_adapter else 1024 * 1024
                )
                self.mcp_process = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                    cwd=self.server_config.working_dir,
                    limit=buffer_limit,
                )
            subprocess_elapsed = (time.time() - subprocess_start) * 1000
            logger.debug(
                "mcp_server_process_created",
                proxy_id=self.proxy_id,
                server_id=self.server_config.server_id,
                elapsed_ms=int(subprocess_elapsed),
                backend="start_child" if self.start_child is not None else "subprocess",
            )
            
            # Check if process started successfully
            proc_boot = self.mcp_process
            if proc_boot is None:
                raise RuntimeError("MCP subprocess was not created")
            stderr_boot = proc_boot.stderr
            if stderr_boot is None:
                raise RuntimeError("MCP subprocess stderr pipe missing")
            if proc_boot.returncode is not None:
                stderr_output = await stderr_boot.read()
                raise RuntimeError(
                    f"MCP server process exited immediately with code {proc_boot.returncode}: "
                    f"{stderr_output.decode('utf-8', errors='replace')}"
                )
            
            # Send MCP protocol initialization handshake
            init_start = time.time()
            if getattr(proc_boot, "attached", False):
                # An MCP server seat's child that survived a warm snapshot was
                # initialized by the proxy that spawned it; servers refuse a
                # second `initialize` ("duplicate", github-mcp-server). The
                # next request validates the child is answering.
                logger.info("mcp_server_seat_attached_handshake_skipped",
                            proxy_id=self.proxy_id,
                            server_id=self.server_config.server_id)
            else:
                await self._send_mcp_initialization()
            init_elapsed = (time.time() - init_start) * 1000
            logger.debug("MCP initialization handshake complete",
                        proxy_id=self.proxy_id,
                        server_id=self.server_config.server_id,
                        elapsed_ms=int(init_elapsed))
            
            self.stats.process_pid = proc_boot.pid
            
            logger.info("MCP server subprocess started successfully",
                       proxy_id=self.proxy_id,
                       server_id=self.server_config.server_id,
                       pid=proc_boot.pid)
            
        except Exception as e:
            logger.error("Failed to start MCP server subprocess",
                        proxy_id=self.proxy_id,
                        server_id=self.server_config.server_id,
                        error=str(e),
                        exc_info=True)
            raise
    
    async def _send_mcp_initialization(self) -> None:
        """
        Send MCP protocol initialization handshake to the server.
        
        According to MCP spec, clients must:
        1. Send `initialize` request with client info
        2. Wait for server's `initialize` response
        3. Send `initialized` notification
        
        This must be done before any other requests like `tools/list`.
        """
        try:
            proc = self.mcp_process
            if proc is None:
                raise RuntimeError("MCP subprocess not started")
            stdin_w, stdout_r, stderr_r = proc.stdin, proc.stdout, proc.stderr
            if stdin_w is None or stdout_r is None or stderr_r is None:
                raise RuntimeError("MCP subprocess missing stdio pipes")

            logger.info("Sending MCP initialization handshake",
                       proxy_id=self.proxy_id,
                       server_id=self.server_config.server_id)
            
            # 1. Send initialize request
            initialize_request = {
                "jsonrpc": "2.0",
                "id": f"init-{uuid.uuid4()}",
                "method": "initialize",
                "params": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    # Only what this client serves: a server's ``roots/list`` (none: a seat holds no
                    # folders of the person's) and ``elicitation/create``. No ``sampling``: a server
                    # that reads it declared would ask and be refused in the middle of a call.
                    "capabilities": {
                        "roots": {},
                        "elicitation": self._build_elicitation_capabilities(),
                    },
                    "clientInfo": {
                        "name": "Motet",
                        "version": "1.0.0"
                    }
                }
            }
            
            # Write to stdin (MCP spec: MUST be UTF-8, ADR-0076)
            request_json = json.dumps(initialize_request) + "\n"
            stdin_w.write(request_json.encode("utf-8"))
            await stdin_w.drain()
            
            logger.debug("Sent initialize request", request=initialize_request)
            
            # 2. Wait for initialize response (read from stdout)
            # Set a timeout in case server doesn't respond
            # Skip empty lines (some servers output to stderr first)
            read_timeout = _mcp_initialize_handshake_read_timeout_seconds()
            try:
                max_attempts = 10
                attempt = 0
                response_data = None
                
                stdout_lines = self._stdout_ndjson(stdout_r)
                while attempt < max_attempts:
                    response_line = await asyncio.wait_for(
                        stdout_lines.readline(),
                        timeout=read_timeout,
                    )
                    
                    # Check if line is empty
                    if not response_line:
                        # EOF - process may have terminated
                        if proc.returncode is not None:
                            # Try to read stderr for error details
                            stderr_output = b""
                            try:
                                # Avoid hanging forever on live servers that keep stderr open.
                                stderr_output = await asyncio.wait_for(stderr_r.read(4096), timeout=0.5)
                            except Exception:
                                pass  # best-effort stderr snippet
                            
                            stderr_str = stderr_output.decode('utf-8', errors='replace')[:500] if stderr_output else "No stderr output"
                            raise RuntimeError(
                                f"MCP server process terminated during initialization "
                                f"(exit code: {proc.returncode})\n"
                                f"STDERR: {stderr_str}"
                            )
                        
                        # Empty line, try next line
                        attempt += 1
                        continue
                    
                    # Try to parse as JSON
                    response_str = response_line.decode('utf-8', errors='replace').strip()
                    if not response_str:
                        # Empty string after decode, try next line
                        attempt += 1
                        continue
                    
                    try:
                        response_data = json.loads(response_str)
                        break  # Successfully parsed JSON
                    except json.JSONDecodeError as e:
                        # Not valid JSON, might be diagnostic output
                        logger.debug("Skipping non-JSON line during initialization",
                                   proxy_id=self.proxy_id,
                                   line=content_shape(response_str),
                                   error=str(e))
                        attempt += 1
                        continue
                
                if response_data is None:
                    # Try to read stderr for error details
                    stderr_output = b""
                    try:
                        # Avoid hanging forever on live servers that keep stderr open.
                        stderr_output = await asyncio.wait_for(stderr_r.read(4096), timeout=0.5)
                    except Exception:
                        pass  # best-effort stderr snippet

                    stderr_str = stderr_output.decode('utf-8', errors='replace')[:500] if stderr_output else "No stderr output"
                    raise RuntimeError(
                        f"Failed to get valid JSON response from MCP server after {max_attempts} attempts\n"
                        f"STDERR: {stderr_str}"
                    )
                
                if "error" in response_data:
                    raise RuntimeError(f"MCP initialization failed: {response_data['error']}")
                
                logger.info("Received initialize response",
                           server_capabilities=response_data.get("result", {}).get("capabilities", {}))
                
            except asyncio.TimeoutError:
                # Try to read stderr for error details
                stderr_output = b""
                try:
                    # Avoid hanging forever on live servers that keep stderr open.
                    stderr_output = await asyncio.wait_for(stderr_r.read(4096), timeout=0.5)
                except Exception:
                    pass  # best-effort stderr snippet

                stderr_str = stderr_output.decode('utf-8', errors='replace')[:500] if stderr_output else "No stderr output"
                raise RuntimeError(
                    f"MCP server did not respond to initialize request within {read_timeout} seconds\n"
                    f"STDERR: {stderr_str}"
                )
            
            # 3. Send initialized notification
            initialized_notification = {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
                "params": {}
            }
            
            notification_json = json.dumps(initialized_notification) + "\n"
            stdin_w.write(notification_json.encode("utf-8"))
            await stdin_w.drain()
            
            logger.info("MCP initialization handshake completed successfully",
                       proxy_id=self.proxy_id,
                       server_id=self.server_config.server_id)
            
        except Exception as e:
            logger.error("Failed to complete MCP initialization handshake",
                        proxy_id=self.proxy_id,
                        server_id=self.server_config.server_id,
                        error=str(e),
                        exc_info=True)
            raise
    
    async def stop(self) -> None:
        """
        Stop the proxy and terminate the MCP server subprocess.
        
        This gracefully shuts down the proxy and its owned MCP server process.
        """
        try:
            logger.info("Stopping Motet MCP Proxy",
                       proxy_id=self.proxy_id,
                       server_id=self.server_config.server_id)
            
            # Set shutdown flag
            self._running = False
            for asking in list(self._asking):
                asking.cancel()  # a question nobody will answer now
            self._shutdown_event.set()
            self.stats.status = "stopping"
            
            # Cancel background tasks
            for task_name, task in [
                ("request", getattr(self, '_request_task', None)),
                ("stdout", getattr(self, '_stdout_task', None)),
                ("stderr", getattr(self, '_stderr_task', None)),
                ("health", getattr(self, '_health_task', None))
            ]:
                if task and not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            
            # Publish shutdown event
            try:
                await self._publish_event("stopping", {
                    "proxy_id": self.proxy_id,
                    "server_id": self.server_config.server_id
                })
            except Exception as e:
                logger.warning("Failed to publish stop event", error=str(e))
            
            # Terminate the MCP server process (never block the event loop forever)
            if self.mcp_process and self.mcp_process.returncode is None:
                try:
                    loop = asyncio.get_running_loop()
                    await loop.run_in_executor(None, self.mcp_process.terminate)
                    try:
                        await asyncio.wait_for(self.mcp_process.wait(), timeout=5.0)
                        logger.info("MCP server process terminated gracefully",
                                   proxy_id=self.proxy_id)
                    except asyncio.TimeoutError:
                        await loop.run_in_executor(None, self.mcp_process.kill)
                        try:
                            await asyncio.wait_for(self.mcp_process.wait(), timeout=5.0)
                        except asyncio.TimeoutError:
                            logger.warning(
                                "MCP server process wait timed out after kill",
                                proxy_id=self.proxy_id,
                            )
                        else:
                            logger.warning("MCP server process killed after timeout",
                                          proxy_id=self.proxy_id)
                        
                except Exception as e:
                    logger.error("Error terminating MCP server process",
                                proxy_id=self.proxy_id,
                                error=str(e))
            
            # Leave the streams to expire; a recreated instance lifts the TTL again
            await self.stream_bridge.retire_streams(self._instance_streams())

            # Close stream bridge
            try:
                await self.stream_bridge.shutdown()
            except Exception as e:
                logger.warning("Error closing stream bridge", error=str(e))
            
            self.stats.status = "stopped"
            
            logger.info("Motet MCP Proxy stopped",
                       proxy_id=self.proxy_id,
                       server_id=self.server_config.server_id)
            
        except Exception as e:
            logger.error("Error stopping proxy",
                        proxy_id=self.proxy_id,
                        error=str(e),
                        exc_info=True)
            self.stats.status = "error"
            raise
    
    # --- Warm snapshot: pause / resume Redis streams, keep the child ---

    async def pause_streams(self) -> None:
        """Stop consuming Redis streams; keep the MCP child and its pipes.

        Used before a snapshot of the seat that runs this proxy: the
        child process, its stdio pipes and the stdout/stderr readers stay
        (they are guest-local), while every Redis-facing task ends so the
        snapshot holds no live TCP socket.
        """
        if self._streams_paused:
            return
        self._streams_paused = True
        for task in (
            getattr(self, "_request_task", None),
            getattr(self, "_health_task", None),
        ):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._request_task = None
        self._health_task = None
        try:
            await self.stream_bridge.shutdown()
        except Exception as e:
            logger.warning("mcp_proxy_pause_bridge_shutdown_failed",
                           proxy_id=self.proxy_id, error=str(e))
        self.stats.status = "paused"
        logger.info("mcp_proxy_streams_paused",
                    proxy_id=self.proxy_id,
                    server_id=self.server_config.server_id,
                    process_pid=self.mcp_process.pid if self.mcp_process else None)

    async def resume_streams(self) -> None:
        """Rebuild the stream bridge on the current Redis and consume again.

        Restarts the child right away when it did not survive the freeze;
        otherwise budgets one restart for the first transport error after
        this resume (``_handle_request_message``).
        """
        if not self._streams_paused:
            return
        self.stream_bridge = MotetMCPStreamBridge(self.stream_bridge.client_id)
        await self.stream_bridge.initialize()
        await self._setup_consumer_groups()
        await self._refresh_stream_ttls()
        self._resumed_at = time.time()
        self._restart_after_resume_budget = 1
        if self.mcp_process is not None and self.mcp_process.returncode is not None:
            logger.warning("mcp_proxy_child_dead_after_resume",
                           proxy_id=self.proxy_id,
                           server_id=self.server_config.server_id,
                           return_code=self.mcp_process.returncode)
            self._restart_after_resume_budget = 0
            await self._restart_mcp_server()
        self._streams_paused = False
        self._running = True
        self.stats.status = "running"
        self._request_task = asyncio.create_task(self._process_requests())
        self._health_task = asyncio.create_task(self._health_monitor())
        logger.info("mcp_proxy_streams_resumed",
                    proxy_id=self.proxy_id,
                    server_id=self.server_config.server_id,
                    process_pid=self.mcp_process.pid if self.mcp_process else None)

    @staticmethod
    def _is_child_transport_error(exc: BaseException) -> bool:
        """True for a broken pipe / dead process surfaced while forwarding a request."""
        if isinstance(exc, (BrokenPipeError, ConnectionError)):
            return True
        text = str(exc)
        return isinstance(exc, RuntimeError) and (
            "stdin closed" in text or "process not available" in text
        )

    async def _maybe_restart_child_after_resume(self, exc: BaseException) -> bool:
        """Backstop after a warm restore: restart the child once on the first transport error."""
        if self._restart_after_resume_budget <= 0 or not self._is_child_transport_error(exc):
            return False
        self._restart_after_resume_budget = 0
        logger.warning("mcp_proxy_child_restart_after_resume",
                       proxy_id=self.proxy_id,
                       server_id=self.server_config.server_id,
                       resumed_at=self._resumed_at,
                       error=str(exc))
        await self._restart_mcp_server()
        return True

    def _instance_streams(self) -> Dict[str, StreamType]:
        """The Redis streams this proxy owns, by type."""
        return {
            self.request_stream: StreamType.REQUESTS,
            self.response_stream: StreamType.RESPONSES,
            self.event_stream: StreamType.EVENTS,
        }

    async def _refresh_stream_ttls(self) -> None:
        """Hold this instance's streams for its lifecycle's TTL (none for permanent)."""
        await self.stream_bridge.refresh_stream_ttls(
            list(self._instance_streams()), STREAM_TTL_SECONDS.get(self.lifecycle)
        )

    async def _setup_consumer_groups(self) -> None:
        """Set up the consumer group on the request stream."""
        for stream_name in [self.request_stream]:
            await self.stream_bridge.create_consumer_group(
                stream_name, self.group_name, "0"
            )
    
    async def _process_requests(self) -> None:
        """Process incoming request messages from Motet Streams."""
        # Debug-only: avoids startup log noise when many proxies are created.
        logger.debug(
            "mcp_proxy_started_consuming_requests",
            proxy_id=self.proxy_id,
            server_id=self.server_config.server_id,
            request_stream=self.request_stream,
            group_name=self.group_name,
            consumer_name=self.consumer_name,
        )
        
        while self._running:
            try:
                messages = await self.stream_bridge.consume_messages(
                    self.request_stream,
                    self.group_name,
                    self.consumer_name,
                    count=10,
                    block_ms=1000
                )
                
                if messages:
                    logger.debug("mcp_proxy_received_messages",
                               proxy_id=self.proxy_id,
                               message_count=len(messages),
                               request_stream=self.request_stream)
                
                for msg_data in messages:
                    await self._handle_request_message(msg_data)
                    
            except Exception as e:
                self.stats.errors += 1
                self.stats.last_error = str(e)
                logger.error("mcp_proxy_error_processing_requests",
                           proxy_id=self.proxy_id,
                           server_id=self.server_config.server_id,
                           request_stream=self.request_stream,
                           error=str(e),
                           error_type=type(e).__name__,
                           exc_info=True)
                await asyncio.sleep(1)  # Brief pause before retry
    
    async def _answer_undecodable_request(self, msg_data: Dict[str, Any]) -> None:
        """Answer a request entry that did not open with a JSON-RPC error, then acknowledge it.

        The requester gets an answer now instead of waiting out its timeout:
        ``RecordUnreadable: ...`` for a request that is there but does not
        decrypt, the outage's text for a key that could not be fetched.
        """
        error = msg_data.get("decode_error") or {}
        request_id = str(msg_data.get("request_id") or "")
        self.stats.errors += 1
        self.stats.last_error = str(error.get("reason") or "")
        logger.error("mcp_proxy_request_undecodable", proxy_id=self.proxy_id,
                     server_id=self.server_config.server_id, message_id=msg_data.get("message_id"),
                     request_id=request_id or "unknown", code=error.get("code"), reason=error.get("reason"))
        if request_id:
            if error.get("code") == "record_unreadable":
                message = f"RecordUnreadable: the MCP request could not be read ({error.get('reason')})"
            else:
                message = f"The MCP request could not be opened: {error.get('reason')}"
            await self._handle_jsonrpc_response(
                {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": message}}
            )
        await self.stream_bridge.acknowledge_message(self.request_stream, self.group_name,
                                                     msg_data.get("message_id", "unknown"))

    async def _handle_request_message(self, msg_data: Dict[str, Any]) -> None:
        """Handle a single request message."""
        request_msg: Optional[MCPRequestMessage] = None
        if msg_data.get("decode_error"):
            await self._answer_undecodable_request(msg_data)
            return
        try:
            # Parse the request message
            message_data = msg_data["message_data"]
            request_msg = MCPRequestMessage(**message_data)
            message_id = msg_data.get("message_id", "unknown")
            
            logger.info("mcp_proxy_handling_request",
                       proxy_id=self.proxy_id,
                       server_id=self.server_config.server_id,
                       request_id=request_msg.id,
                       message_id=message_id,
                       method=request_msg.jsonrpc_request.get("method"),
                       tool_name=request_msg.jsonrpc_request.get("params", {}).get("name") if request_msg.jsonrpc_request.get("method") == "tools/call" else None)
            
            # Track the request
            self._pending_requests[request_msg.id] = _Pending(
                started=time.time(), is_call=request_msg.jsonrpc_request.get("method") == "tools/call")
            self.stats.requests_processed += 1
            self.stats.last_activity = time.time()
            if await self._held_request(request_msg, message_id):
                return
            
            # Send JSON-RPC request to MCP server stdin
            jsonrpc_request = json.dumps(_asking_for_progress(request_msg.jsonrpc_request)) + "\n"
            
            if self.mcp_process and self.mcp_process.stdin:
                if self.mcp_process.returncode is not None:
                    raise RuntimeError(
                        f"MCP server process not available (status: dead, "
                        f"exit={self.mcp_process.returncode})"
                    )
                try:
                    self.mcp_process.stdin.write(jsonrpc_request.encode('utf-8'))
                    await self.mcp_process.stdin.drain()
                except (BrokenPipeError, ConnectionError, OSError) as e:
                    raise RuntimeError(f"MCP server stdin closed: {e}") from e
                
                logger.info("mcp_proxy_sent_request_to_server",
                           proxy_id=self.proxy_id,
                           server_id=self.server_config.server_id,
                           request_id=request_msg.id,
                           method=request_msg.jsonrpc_request.get("method"),
                           tool_name=request_msg.jsonrpc_request.get("params", {}).get("name") if request_msg.jsonrpc_request.get("method") == "tools/call" else None,
                           process_pid=self.mcp_process.pid if self.mcp_process else None,
                           process_alive=self.mcp_process.returncode is None if self.mcp_process else False)
            else:
                process_status = "none" if not self.mcp_process else ("dead" if self.mcp_process.returncode is not None else "alive")
                raise RuntimeError(f"MCP server process not available (status: {process_status})")
            
            # Acknowledge the message
            await self.stream_bridge.acknowledge_message(
                self.request_stream,
                self.group_name,
                message_id
            )
            
            logger.debug("mcp_proxy_acknowledged_request",
                        proxy_id=self.proxy_id,
                        request_id=request_msg.id,
                        message_id=message_id)
            
        except Exception as e:
            self.stats.errors += 1
            self.stats.last_error = str(e)
            if request_msg is not None:
                self._forget_request(request_msg.id)  # the server never took it: it is not a running call
            logger.error("mcp_proxy_failed_to_handle_request",
                        proxy_id=self.proxy_id,
                        server_id=self.server_config.server_id,
                        message_id=msg_data.get("message_id"),
                        request_id=request_msg.id if request_msg is not None else "unknown",
                        error=str(e),
                        error_type=type(e).__name__,
                        has_mcp_process=self.mcp_process is not None,
                        process_pid=self.mcp_process.pid if self.mcp_process else None,
                        process_returncode=self.mcp_process.returncode if self.mcp_process else None,
                        exc_info=True)
            try:
                await self._maybe_restart_child_after_resume(e)
            except Exception as restart_exc:
                logger.error("mcp_proxy_child_restart_after_resume_failed",
                             proxy_id=self.proxy_id,
                             error=str(restart_exc))
    
    def set_review(self, review: Optional[Dict[str, Any]]) -> None:
        """Hold the running server to another review, from the next request this proxy reads.

        The server and its session stay. The new hold keeps what the old one knew of the server's last listing
        (``ToolHold.taking_over``), so a reviewed tool whose listed shape is not the reviewed one stays held.
        """
        hold = ToolHold.of(review)
        self._hold = hold.taking_over(self._hold) if hold is not None else None
        self.server_config.review = review
        logger.info("mcp_proxy_review_replaced", proxy_id=self.proxy_id, server_id=self.server_config.server_id,
                    held=bool(hold), trust=hold.reviewed.trust if hold is not None else None)

    async def _held_request(self, request_msg: MCPRequestMessage, message_id: str) -> bool:
        """Answer a call the review refuses here, and note a listing to hold; True when the request is answered."""
        hold = self._hold
        if hold is None:
            return False
        request = request_msg.jsonrpc_request or {}
        raw_params = request.get("params")
        params: Dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        method = request.get("method")
        if method == "tools/list":
            self._pending_listings[str(request.get("id", request_msg.id))] = not params.get("cursor")
            return False
        if method != "tools/call":
            return False
        refusal = hold.call_refusal(params.get("name"))
        if refusal is None:
            return False
        logger.info("mcp_proxy_call_refused_by_review", proxy_id=self.proxy_id,
                    server_id=self.server_config.server_id, tool_name=params.get("name"))
        await self._handle_jsonrpc_response(refused_call_answer(request.get("id", request_msg.id), refusal))
        await self.stream_bridge.acknowledge_message(self.request_stream, self.group_name, message_id)
        return True

    def _start_child_readers(self) -> None:
        """Start the stdout/stderr readers of the current child."""
        self._stdout_task = asyncio.create_task(self._process_stdout())
        self._stderr_task = asyncio.create_task(self._process_stderr())

    async def _cancel_child_readers(self) -> None:
        """End the readers of the previous child before a new one starts.

        Both loops leave on EOF of the old pipe. One that is still blocked on
        it would turn to the new child's stdout on its next pass and read it
        next to the MCP handshake.
        """
        for name in ("_stdout_task", "_stderr_task"):
            task = getattr(self, name, None)
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            setattr(self, name, None)

    def _stdout_ndjson(self, stdout: Any) -> NdjsonLineReader:
        """One NDJSON reader per stdout pipe so handshake leftovers stay available."""
        if self._stdout_lines is None or self._stdout_source is not stdout:
            self._stdout_lines = NdjsonLineReader(stdout)
            self._stdout_source = stdout
        return self._stdout_lines

    async def _process_stdout(self) -> None:
        """Process stdout from MCP server and publish responses."""
        while self._running:
            try:
                if not self.mcp_process or not self.mcp_process.stdout:
                    await asyncio.sleep(1)
                    continue
                stdout_lines = self._stdout_ndjson(self.mcp_process.stdout)

                line_bytes = await stdout_lines.readline()
                
                if not line_bytes:
                    # EOF: attach/process is gone. Do not spin — a tight continue
                    # with returncode still None starves the event loop
                    # (ADR-0135: one child death must not wedge /health).
                    logger.warning(
                        "MCP server stdout EOF",
                        proxy_id=self.proxy_id,
                        return_code=self.mcp_process.returncode,
                    )
                    break
                
                line = line_bytes.decode('utf-8', errors='replace').strip()
                if not line:
                    continue
                
                # Try to parse as JSON-RPC response
                try:
                    response_data = json.loads(line)
                    if (
                        isinstance(response_data, dict)
                        and "method" in response_data
                        and "id" in response_data
                        and "result" not in response_data
                        and "error" not in response_data
                    ):
                        await self._handle_server_request(response_data)
                    else:
                        await self._handle_jsonrpc_response(response_data)
                    
                except json.JSONDecodeError:
                    # Not JSON-RPC: the server's own output, content for the tenant's seat log only.
                    from motet.core.seat import tenant_log

                    tenant_log.emit(line, source="mcp", stream="stdout")

            except NdjsonLineTooLong as e:
                self.stats.errors += 1
                self.stats.last_error = str(e)
                logger.error(
                    "mcp_stdio_ndjson_line_too_long",
                    proxy_id=self.proxy_id,
                    size_bytes=e.size_bytes,
                    max_line_bytes=e.max_line_bytes,
                )
            except Exception as e:
                self.stats.errors += 1
                self.stats.last_error = str(e)
                logger.error("Error processing stdout",
                           proxy_id=self.proxy_id,
                           error=str(e))
                await asyncio.sleep(1)
    
    async def _handle_jsonrpc_response(self, response_data: Dict[str, Any]) -> None:
        """Handle a JSON-RPC response from the MCP server."""
        try:
            request_id = response_data.get("id")
            if request_id is None:
                # This is a notification, not a response (an id of 0 is a response)
                await self._publish_notification(response_data)
                return
            request_id = str(request_id)  # pending keys and the response message use strings
            first_page = self._pending_listings.pop(request_id, None)
            if self._hold is not None and first_page is not None and isinstance(response_data.get("result"), dict):
                result = response_data["result"]
                whole = first_page and not result.get("nextCursor")
                response_data = {**response_data, "result": self._hold.hold_listing(result, whole=whole)}
            
            # Calculate processing time
            processing_time_ms = None
            pending = self._forget_request(request_id)
            if pending is not None:
                processing_time_ms = int((time.time() - pending.started) * 1000)
            
            # Create response message
            response_msg = MCPResponseMessage(
                service_id=self.server_config.server_id,
                instance_key=self.instance_key,
                request_id=request_id,
                processing_time_ms=processing_time_ms,
                jsonrpc_response=response_data
            )
            
            # Publish to response stream
            await self.stream_bridge.publish_message(self.response_stream, response_msg)
            
            self.stats.responses_sent += 1
            self.stats.last_activity = time.time()
            
            logger.debug("Published response to stream",
                        proxy_id=self.proxy_id,
                        request_id=request_id,
                        processing_time_ms=processing_time_ms)
            
        except Exception as e:
            self.stats.errors += 1
            self.stats.last_error = str(e)
            logger.error("Failed to handle JSON-RPC response",
                        proxy_id=self.proxy_id,
                        response_data=content_shape(response_data),
                        error=str(e))
    
    async def _process_stderr(self) -> None:
        """Process stderr from MCP server and publish log messages."""
        while self._running:
            try:
                if not self.mcp_process or not self.mcp_process.stderr:
                    await asyncio.sleep(1)
                    continue
                
                # Read line from stderr (asyncio StreamReader)
                line_bytes = await self.mcp_process.stderr.readline()
                
                if not line_bytes:
                    logger.warning(
                        "MCP server stderr EOF",
                        proxy_id=self.proxy_id,
                        return_code=self.mcp_process.returncode,
                    )
                    break
                
                line = line_bytes.decode('utf-8', errors='replace').strip()
                if not line:
                    continue

                # The server's stderr is its callers' content: the tenant's seat log only (a no-op outside a seat).
                from motet.core.seat import tenant_log

                self._stderr_tail.append(line)
                tenant_log.emit(line, source="mcp", stream="stderr")
                
            except Exception as e:
                self.stats.errors += 1
                self.stats.last_error = str(e)
                logger.error("Error processing stderr",
                           proxy_id=self.proxy_id,
                           error=str(e))
                await asyncio.sleep(1)
    
    async def _health_monitor(self) -> None:
        """Monitor proxy and MCP server health."""
        while self._running:
            try:
                await asyncio.sleep(30)  # Health check every 30 seconds
                
                # Check if MCP server process is still running
                if self.mcp_process and self.mcp_process.returncode is not None:
                    summary = ""
                    if not getattr(self.mcp_process, "runs_on_seat", False):
                        # A child on an MCP server seat has its summary written by that seat.
                        from motet.core.seat import tenant_log

                        summary = tenant_log.emit_process_exit(
                            f"MCP server {self.server_config.server_id}", self.mcp_process.returncode,
                            self._stderr_tail)
                        self._stderr_tail.clear()
                    logger.warning("MCP server process died, attempting restart",
                                 proxy_id=self.proxy_id,
                                 return_code=self.mcp_process.returncode, summary=summary)
                    
                    if self.stats.restart_count < self.server_config.max_restarts:
                        await self._restart_mcp_server()
                    else:
                        logger.error("Max restarts exceeded, stopping proxy",
                                   proxy_id=self.proxy_id,
                                   restart_count=self.stats.restart_count)
                        self.stats.status = "failed"
                        await self._publish_event(EVENT_ERROR, {
                            "error": f"the server stopped and was not restarted after "
                                     f"{self.stats.restart_count} restarts: {summary}",
                            "status": "failed"})
                        break
                
                # Streams live while their proxy does (and expire if it dies unstopped)
                await self._refresh_stream_ttls()

                # Publish health status
                await self._publish_event("health_check", {
                    "status": self.stats.status,
                    "process_pid": self.mcp_process.pid if self.mcp_process else None,
                    "requests_processed": self.stats.requests_processed,
                    "responses_sent": self.stats.responses_sent,
                    "errors": self.stats.errors,
                    "restart_count": self.stats.restart_count
                })
                
            except Exception as e:
                self.stats.errors += 1
                self.stats.last_error = str(e)
                logger.error("Error in health monitor",
                           proxy_id=self.proxy_id,
                           error=str(e))
    
    async def _restart_mcp_server(self) -> None:
        """Restart the MCP server process."""
        try:
            # Stop current process
            if self.mcp_process:
                try:
                    self.mcp_process.terminate()
                    await asyncio.sleep(2)
                    if self.mcp_process.returncode is None:
                        self.mcp_process.kill()
                except Exception:
                    pass  # best-effort process cleanup before restart

            # Wait before restart
            await asyncio.sleep(self.server_config.restart_delay_seconds)

            await self._cancel_child_readers()

            # The old server took its requests with it: none of them is answered now.
            for request_id in list(self._pending_requests):
                self._forget_request(request_id)

            # Start new process
            await self._start_mcp_server()

            # The readers of the old child ended with its pipes; without new
            # ones the restarted server takes requests and is never heard.
            if self._running:
                self._start_child_readers()

            self.stats.restart_count += 1
            self.stats.status = "running"
            
            await self._publish_event(EVENT_RESTARTED, {
                "restart_count": self.stats.restart_count,
                "new_process_pid": self.mcp_process.pid if self.mcp_process else None
            })
            
            logger.info("Successfully restarted MCP server",
                       proxy_id=self.proxy_id,
                       restart_count=self.stats.restart_count)
            
        except Exception as e:
            self.stats.errors += 1
            self.stats.last_error = str(e)
            self.stats.status = "error"
            logger.error("Failed to restart MCP server",
                        proxy_id=self.proxy_id,
                        error=str(e))
            await self._publish_event(EVENT_ERROR, {"error": str(e), "status": "restart_failed"})
    
    async def publish_event(self, event_type: str, event_data: Dict[str, Any]) -> None:
        """Append an event to this instance's event stream (sealed like its other entries); a failure is logged."""
        await self._publish_event(event_type, event_data)

    async def _publish_event(self, event_type: str, event_data: Dict[str, Any]) -> None:
        """Publish an event to the event stream."""
        try:
            event_msg = MCPEventMessage(
                service_id=self.server_config.server_id,
                instance_key=self.instance_key,
                event_type=event_type,
                event_data=event_data
            )
            
            await self.stream_bridge.publish_message(self.event_stream, event_msg)
            
        except Exception as e:
            logger.error("Failed to publish event",
                        proxy_id=self.proxy_id,
                        event_type=event_type,
                        error=str(e))
    
    async def _publish_notification(self, notification_data: Dict[str, Any]) -> None:
        """A server notification: a new tool list calls ``on_tools_list_changed``, a running call's progress
        becomes a ``progress`` event; the rest are logged."""
        if notification_data.get("method") == "notifications/progress":
            await self._publish_progress(notification_data.get("params"))
            return
        logger.info("Received MCP notification",
                   proxy_id=self.proxy_id,
                   notification=notification_data)
        if notification_data.get("method") == "notifications/tools/list_changed":
            callback = getattr(self, "on_tools_list_changed", None)
            if callable(callback):
                try:
                    callback()
                except Exception as exc:
                    logger.warning("mcp_tools_list_changed_callback_failed", proxy_id=self.proxy_id, error=str(exc))

    async def _publish_progress(self, params: Any) -> None:
        """A running call's progress onto the event stream: at most one event per call every ``PROGRESS_MIN_SECONDS``."""
        event = progress_event(params)
        pending = self._pending_requests.get(event["request_id"]) if event is not None else None
        if event is None or pending is None:
            return  # not a report, or about no call this proxy waits on
        now = time.monotonic()
        if now - pending.progress_at < PROGRESS_MIN_SECONDS:
            return
        pending.progress_at = now
        await self._publish_event(EVENT_PROGRESS, event)

    def _build_elicitation_capabilities(self) -> Dict[str, Dict[str, Any]]:
        """The elicitation modes the server is told it may use: ``form``, the one a person is asked through."""
        return {"form": {}}

    async def _answer_server(self, payload: Dict[str, Any]) -> None:
        """Write the answer to a request the server made; a server that is gone is logged, not an error."""
        if not (self.mcp_process and self.mcp_process.stdin) or self.mcp_process.returncode is not None:
            return
        try:
            self.mcp_process.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
            await self.mcp_process.stdin.drain()
        except (BrokenPipeError, ConnectionError, OSError) as e:
            logger.warning("MCP server stdin closed while answering server request", proxy_id=self.proxy_id,
                           error=str(e))

    async def _handle_server_request(self, request_data: Dict[str, Any]) -> None:
        """A request the server made of its client.

        ``roots/list`` is answered with none. ``elicitation/create`` is
        handed to the worker whose call it belongs to and answered when the
        person does (``_ask_then_answer``, a task of its own: this reader
        goes on reading the server meanwhile). Anything else is not served.
        """
        method = request_data.get("method")
        request_id = request_data.get("id")
        logger.info("Handling server-initiated MCP request", proxy_id=self.proxy_id,
                    server_id=self.server_config.server_id, method=method, request_id=request_id)
        if method == "elicitation/create":
            task = asyncio.create_task(self._ask_then_answer(request_data))
            self._asking.add(task)
            task.add_done_callback(self._asking.discard)
            return
        if method == "roots/list":
            await self._answer_server({"jsonrpc": "2.0", "id": request_id, "result": {"roots": []}})
            return
        await self._answer_server({"jsonrpc": "2.0", "id": request_id,
                                   "error": {"code": -32601, "message": f"Method not found: {method}"}})

    def _asked_call(self) -> Optional[str]:
        """The one ``tools/call`` this proxy waits on, or None when there is none or more than one.

        A server's question does not name the call it belongs to. With one
        call running it is that call's; with several (a shared instance,
        people calling at once) nobody can say whose it is.
        """
        calls = [request_id for request_id, pending in self._pending_requests.items() if pending.is_call]
        return calls[0] if len(calls) == 1 else None

    def _forget_request(self, request_id: str) -> Optional["_Pending"]:
        """Stop waiting on a request (it was answered, never reached the server, or its server is gone); its
        record, or None when it was not waited on. A question asked through a call ends with the call."""
        pending = self._pending_requests.pop(request_id, None)
        if pending is not None and pending.is_call:
            self._cancel_asks_of(request_id)
        return pending

    async def _ask_then_answer(self, request_data: Dict[str, Any]) -> None:
        """Hand one ``elicitation/create`` to the running call's worker and answer the server with what comes back.

        Declined at once when nobody can be asked: no ``carries_asks`` (nothing
        carries the question), a mode other than ``form``, a question too
        large to show, or no single running call. Cancelled when no answer
        arrives within ``ASK_WAIT_SECONDS`` or the call ends first.
        """
        request_id = request_data.get("id")
        asked = ask_event(request_data.get("params"))
        call_id = self._asked_call()
        action: Dict[str, Any] = {"action": "decline"}
        why = ""
        if asked is None:
            why = "not a form question that can be shown"
        elif call_id is None:
            why = "no single running call to ask through"
        elif not self.carries_asks:
            why = "nothing carries questions to a person"
        else:
            ask_id = uuid.uuid4().hex
            waiting: "asyncio.Future[Dict[str, Any]]" = asyncio.get_running_loop().create_future()
            self._asks[ask_id] = (call_id, waiting)
            try:
                await self._publish_event(EVENT_ASK, {**asked, "ask_id": ask_id, "request_id": call_id})
                action = await asyncio.wait_for(waiting, timeout=ASK_WAIT_SECONDS)
            except asyncio.TimeoutError:
                action, why = {"action": "cancel"}, "nobody answered in time"
            finally:
                self._asks.pop(ask_id, None)
        if why:
            logger.info("mcp_server_question_not_asked", proxy_id=self.proxy_id,
                        server_id=self.server_config.server_id, reason=why)
        await self._answer_server({"jsonrpc": "2.0", "id": request_id, "result": action})
        await self._publish_event(EVENT_ASK_ANSWERED, {"request_id": call_id, "action": action.get("action"),
                                                       "reason": why})

    def answer_ask(self, ask_id: str, action: str, content: Optional[Dict[str, Any]] = None) -> bool:
        """The person's answer to a question this proxy passed on; False when it no longer waits for one."""
        held = self._asks.get(ask_id)
        if held is None or held[1].done():
            return False
        result: Dict[str, Any] = {"action": action if action in ASK_ACTIONS else "cancel"}
        if result["action"] == "accept":
            result["content"] = dict(content or {})
        held[1].set_result(result)
        return True

    def _cancel_asks_of(self, call_id: str) -> None:
        """A call ended: a question asked through it has nobody left to answer it."""
        for _ask_id, (asked_call, waiting) in list(self._asks.items()):
            if asked_call == call_id and not waiting.done():
                waiting.set_result({"action": "cancel"})

    async def shutdown(self) -> None:
        """Gracefully shutdown the proxy."""
        try:
            logger.info("Shutting down Motet MCP Proxy", proxy_id=self.proxy_id)
            
            self._running = False
            self.stats.status = "stopping"
            
            # Publish shutdown event
            await self._publish_event("stopping", {
                "proxy_id": self.proxy_id,
                "final_stats": self.stats.dict()
            })
            
            # Stop MCP server process
            if self.mcp_process:
                try:
                    self.mcp_process.terminate()
                    await asyncio.sleep(2)
                    if self.mcp_process.returncode is None:
                        self.mcp_process.kill()
                        await asyncio.sleep(1)
                except Exception:
                    pass  # best-effort process cleanup during shutdown

            # Shutdown stream bridge
            await self.stream_bridge.shutdown()
            
            self.stats.status = "stopped"
            
            # Publish final shutdown event
            await self._publish_event("stopped", {
                "proxy_id": self.proxy_id,
                "shutdown_time": time.time()
            })
            
            logger.info("Motet MCP Proxy shutdown completed", proxy_id=self.proxy_id)
            
        except Exception as e:
            logger.error("Error during proxy shutdown",
                        proxy_id=self.proxy_id,
                        error=str(e))
    
    def get_stats(self) -> ProxyStats:
        """Get current proxy statistics."""
        return self.stats
    
    @property
    def is_running(self) -> bool:
        """Check if the proxy is running."""
        return self._running


# Export the main class
__all__ = [
    "MotetMCPProxy",
    "MCPServerConfig",
    "ProxyStats"
]
