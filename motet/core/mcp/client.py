"""
Motet - Motet MCP Client

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-17

Description:
    The synchronous MCP client Taskiq workers call a server with: tool
    calls, tool listings, resources and prompts. Each MCP server instance
    runs in its own seat, which serves a stream link. A request ensures
    that seat (``motet.core.mcp.stream_link_client.ensure_stream_link``),
    is written to the seat's request stream and answered on its response
    stream. This client is sync-only by design (no async public API in
    this class).

Dependencies:
    - motet.core.mcp.protocol: instance keys, stream names and messages
    - motet.core.mcp.stream_encryption: every stream entry is sealed
    - motet.core.mcp.stream_link_client: the seat and link a request goes to
    - motet.core.workers.sync_portal: await stream I/O on a command portal

Usage:
    from motet.core.mcp.client import get_motet_mcp_client

    client = get_motet_mcp_client()
    tools = client.list_tools("weather", tenant_id="acme")
    result = client.call_tool("weather", "get_weather", {"location": "NYC"}, tenant_id="acme")

Notes:
    - Streams are keyed on the id of the seat that serves the instance.
    - A wait ends early when the seat stops reading its link: a seat that
      is gone will not answer, and the call says it may not have run.
    - Stream XADD / XREADGROUP / XACK / XGROUP / EXPIRE await the Taskiq loop
      on a command portal (same pattern as local inference). Off-portal
      callers keep the sync Redis client.
    - A request's response consumer group is created once, before publishing
      (_prepare_response_group), and destroyed afterwards by a background
      reaper: neither round trip sits between the caller and its answer.
    - Request XADD trims approximately to ``STREAM_MAXLEN[StreamType.REQUESTS]``
      entries, the same cap the proxy applies to the streams it writes.
    - A call to a server the worker's tenant has not installed raises
      ``ServerNotInstalled`` before anything is sent (its scope is read from
      the tenant's installed servers); ``tool_execution`` answers it.
    - A response for this request that does not decrypt raises
      ``RecordUnreadable`` at once (one sealed under another KEK also purges
      that seat's streams); another request's unreadable entry is
      skipped. A KEK that could not be fetched raises as itself. Neither
      waits out the timeout.
"""

import atexit
import os
import queue
import threading
import time
import uuid
import structlog
from typing import Any, Callable, Dict, Optional, cast
from ..workers.concurrency_primitives import worker_sleep

from motet.core.security.encryption_service import EncryptionError
from motet.core.security.record_errors import RecordUnreadable
from motet.core.mcp.stream_encryption import (
    decode_mcp_stream_fields,
    encode_mcp_stream_fields,
    is_kek_mismatch,
)

from motet.core.mcp.protocol import (
    STREAM_MAXLEN,
    MCPRequestMessage,
    MCPResponseMessage,
    StreamType,
    Visibility,
    LifecycleDuration,
    generate_instance_key,
    generate_stream_name,
    routing_prefix_from_stream_name,
    mcp_io_stream_scan_patterns,
    resolve_visibility_and_lifecycle,
)

logger = structlog.get_logger(__name__)


class MCPToolError(RuntimeError):
    """The MCP server answered the request with a JSON-RPC error (or an invalid response)."""


class ServerNotInstalled(KeyError):
    """The worker's tenant has not installed the MCP server a call names; nothing was sent."""

    def __init__(self, service_id: str) -> None:
        super().__init__(f"MCP server {service_id} is not installed for this worker's tenant")
        self.service_id = service_id

    def __str__(self) -> str:
        return str(self.args[0])



# How long a request waits before it starts asking whether its seat still reads.
SEAT_SILENCE_CHECK_AFTER_S = 6.0


def _purge_worker_mcp_streams(redis_client: Any, worker_id: Optional[str], reason: str) -> int:
    """Purge the MCP streams under one routing prefix (a seat's id) after a KEK mismatch."""
    if not worker_id:
        return 0
    deleted = 0
    seen: set[str] = set()
    from motet.core.mcp.server_config import mcp_bus_tenant

    for pattern in mcp_io_stream_scan_patterns(mcp_bus_tenant(), worker_id):
        cursor = 0
        while True:
            cursor, keys = redis_client.scan(cursor=cursor, match=pattern, count=500)
            if keys:
                new_keys = [key for key in keys if key not in seen]
                if new_keys:
                    deleted += redis_client.delete(*new_keys)
                    seen.update(new_keys)
            if cursor == 0:
                break
    logger.warning(
        "mcp_streams_purged_on_kek_mismatch",
        worker_id=worker_id,
        deleted_streams=deleted,
        reason=reason,
    )
    return deleted


#: A per-request consumer group is spent the moment its response arrives, but
#: destroying it is another Redis round trip — measured at ~5 ms of a ~31 ms
#: call, paid after the caller already has its answer. The reaper takes that
#: trip off the caller's path: one lazily started daemon thread with a bounded
#: queue. Cleanup stays best-effort exactly as it was when it ran inline: a
#: full queue runs the destroy inline, and a process that exits with work
#: queued drains it at exit (measured on dev — six calls from six short-lived
#: processes left five groups behind before that was added).
_REAPER_QUEUE_MAX = 512
_REAPER_IDLE_SECONDS = 30.0


class _ConsumerGroupReaper:
    """Destroys spent per-request consumer groups off the caller's path."""

    def __init__(self) -> None:
        self._queue: "queue.Queue[tuple]" = queue.Queue(maxsize=_REAPER_QUEUE_MAX)
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._at_exit_registered = False

    def destroy(
        self, destroy: Callable[[Any, str, str], Any], redis_client: Any, stream: str, group: str
    ) -> None:
        """Queue one ``XGROUP DESTROY``; run it inline only if the queue is full."""
        try:
            self._queue.put_nowait((destroy, redis_client, stream, group))
        except queue.Full:
            # Back-pressure rather than unbounded memory: the caller pays, as before.
            try:
                destroy(redis_client, stream, group)
            except Exception:
                pass
            return
        self._ensure_thread()

    def flush(self, timeout: float = 2.0) -> bool:
        """Wait for the queued destroys to run. True if the queue drained in time."""
        drained = threading.Event()

        def _wait() -> None:
            self._queue.join()
            drained.set()

        threading.Thread(target=_wait, name="mcp-group-reaper-flush", daemon=True).start()
        return drained.wait(timeout)

    def _ensure_thread(self) -> None:
        with self._lock:
            if not self._at_exit_registered:
                # A long-lived worker drains as it goes, but a short-lived
                # process (a CLI, a probe, a one-shot job) can exit between
                # getting its answer and the reaper's next turn — measured on
                # dev: six calls from six processes left five groups behind.
                # Draining at exit restores what the inline destroy
                # guaranteed, without putting it back on the hot path.
                atexit.register(self.flush, 2.0)
                self._at_exit_registered = True
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, name="mcp-group-reaper", daemon=True
                )
                self._thread.start()

    def _run(self) -> None:
        while True:
            try:
                destroy, redis_client, stream, group = self._queue.get(
                    timeout=_REAPER_IDLE_SECONDS
                )
            except queue.Empty:
                # Retire while idle, but only under the lock and only with the
                # queue still empty, so a producer either sees this thread alive
                # or starts its replacement.
                with self._lock:
                    if self._queue.empty():
                        self._thread = None
                        return
                continue
            try:
                # Off a command portal by construction (a fresh thread holds no
                # greenback portal), so this runs on the sync client it was given.
                destroy(redis_client, stream, group)
            except Exception:
                pass  # best-effort: the group may already be gone
            finally:
                self._queue.task_done()


_group_reaper = _ConsumerGroupReaper()


def _installed_scope(service_id: str) -> Optional[Dict[str, Any]]:
    """Visibility and lifecycle of a server the worker's tenant installed, or None."""
    from motet.core.bundles.mcp_installs import installed_mcp_service
    from motet.core.workers.worker_assignment import assigned_product_tenant_id

    tenant = assigned_product_tenant_id()
    entry = installed_mcp_service(tenant, service_id) if tenant else None
    if entry is None:
        return None
    config = dict(entry.get("config") or {})
    try:
        return {"visibility": Visibility(config.get("visibility", "project")),
                "lifecycle": LifecycleDuration(config.get("lifecycle_duration", "permanent"))}
    except ValueError as exc:
        logger.warning("mcp_client_installed_scope_invalid", service_id=service_id, error=str(exc))
        return None


class MotetMCPClient:
    """
    Synchronous Motet MCP client for Taskiq workers.
    
    A thin client: it ensures the seat that serves the request's instance,
    publishes the request on the seat's stream and waits for the response.

    Key features:
    - Synchronous API suitable for Taskiq worker tasks
    - Context-aware stream naming (shared/conversation/task/tenant)

    Note:
    - This class is intentionally synchronous. Async callers should invoke these
      methods via an executor.
    """
    
    def __init__(self, client_id: Optional[str] = None):
        # This client's own id: it names its Valkey clients and its per-request consumer groups.
        self.client_id = client_id or f"mcp-client-{str(uuid.uuid4())[:8]}"
        self._request_timeout_seconds = 30
        self._pending_requests: Dict[str, Dict[str, Any]] = {}
        
        # Statistics
        self.stats = {
            "requests_processed": 0,
            "errors": 0,
            "start_time": time.time()
        }

    def _service_scope(self, service_id: str) -> Optional[Dict[str, Any]]:
        """
        A server's scope (visibility + lifecycle_duration), which names its streams (ADR-0058).

        A server is one the worker's tenant installed (an mcp bundle
        version): its scope is the installed version's definition's. A
        server the tenant did not install raises ``KeyError``: a heuristic
        scope would reintroduce stream/proxy mismatches (ADR-0058).
        """
        installed = _installed_scope(service_id)
        if installed is not None:
            return installed
        raise ServerNotInstalled(service_id)
    
    def _mcp_redis_id(self) -> str:
        return f"motet_mcp_client_{self.client_id}"

    def _stream_call(self, redis_client: Any, op: Callable[[Any], Any]) -> Any:
        """One MCP stream op, portal-aware (async client under a portal)."""
        from motet.core.distributed.redis_manager import portal_redis_call

        return portal_redis_call(
            op, client_id=self._mcp_redis_id(), sync_client=redis_client
        )

    def _xadd(self, redis_client: Any, stream: str, fields: Any) -> Any:
        # Trimming is safe only while the proxy never re-reads old entries
        # (no XAUTOCLAIM / XPENDING reclaim on request streams).
        maxlen = STREAM_MAXLEN[StreamType.REQUESTS]
        return self._stream_call(
            redis_client, lambda c: c.xadd(stream, fields, maxlen=maxlen, approximate=True)
        )

    def _xreadgroup(
        self,
        redis_client: Any,
        group_name: str,
        consumer_name: str,
        streams: Dict[str, str],
        *,
        count: int,
        block: int,
    ) -> Any:
        return self._stream_call(
            redis_client,
            lambda c: c.xreadgroup(
                group_name, consumer_name, streams, count=count, block=block
            ),
        )

    def _xack(
        self, redis_client: Any, stream: str, group_name: str, message_id: Any
    ) -> Any:
        return self._stream_call(
            redis_client, lambda c: c.xack(stream, group_name, message_id)
        )

    def _xgroup_create(
        self,
        redis_client: Any,
        stream: str,
        group_name: str,
        *,
        id: str = "$",
        mkstream: bool = True,
    ) -> Any:
        return self._stream_call(
            redis_client,
            lambda c: c.xgroup_create(stream, group_name, id=id, mkstream=mkstream),
        )

    def _xgroup_destroy(self, redis_client: Any, stream: str, group_name: str) -> Any:
        return self._stream_call(
            redis_client, lambda c: c.xgroup_destroy(stream, group_name)
        )

    @staticmethod
    def _seat_link(service_id: str, instance_key: str, *, tenant_id: str, project_id: str,
                   principal_id: Optional[str], conversation_id: Optional[str], task_id: Optional[str],
                   entry_revision: Optional[str] = None) -> Any:
        """This worker's link to the seat that serves ``instance_key``, ensured and spawned.

        A listing, and a resources or prompts request, go where a tool call
        goes: to the streams of the server's own seat.
        """
        from motet.core.mcp.stream_link_client import ensure_stream_link

        return ensure_stream_link(
            service_id=service_id, instance_key=instance_key, tenant_id=tenant_id, project_id=project_id,
            principal_id=principal_id, conversation_id=conversation_id, task_id=task_id,
            entry_revision=entry_revision,
        )

    def call_tool(self, service_id: str, tool_name: str, params: Dict[str, Any],
                  conversation_id: Optional[str] = None,
                  task_id: Optional[str] = None,
                  tenant_id: Optional[str] = None,
                  principal_id: Optional[str] = None,
                  project_id: Optional[str] = None,
                  timeout_seconds: Optional[int] = None,
                  command_context: Optional[Any] = None,
                  entry_revision: Optional[str] = None) -> Dict[str, Any]:
        """
        Call a tool on an MCP service (synchronous for Taskiq workers).
        
        Ensures the instance's seat, publishes the request on its stream and
        waits for the response. Uses synchronous Redis operations suitable
        for Taskiq worker context. ``entry_revision`` is the revision of the
        caller's lockbox entry the worker checked, for a server that acts as
        each caller: a seat whose server was started from another revision
        starts it again from this one.
        
        Args:
            service_id: ID of the service
            tool_name: Name of the tool to call
            params: Tool parameters
            conversation_id: Optional conversation context
            task_id: Optional task context
            tenant_id: Optional tenant context
            timeout_seconds: Optional timeout override
            
        Returns:
            Tool result dictionary
            
        Raises:
            ValueError: If service is not registered
            RuntimeError: If tool call fails
            TimeoutError: If request times out
        """
        from motet.core.distributed.redis_manager import get_sync_redis_client
        
        link_scope: Optional[Any] = None
        try:
            # ``worker_id`` only labels the log line with the worker that issued this call.
            try:
                from motet.core.workers.worker_utils import get_worker_id

                worker_id: Optional[str] = get_worker_id()
            except (ImportError, AttributeError):
                worker_id = None

            # Extract CommandContext fields for vault credential lookup and context routing
            context_tenant_id = None
            context_project_id = None
            
            if command_context:
                try:
                    principal_id = principal_id or getattr(command_context, 'principal_id', None)
                    context_tenant_id = getattr(command_context, 'tenant_id', None)
                    context_project_id = getattr(command_context, 'project_id', None)
                except Exception as e:
                    logger.warning("Failed to extract CommandContext fields", error=str(e))
            
            logger.info("MotetMCPClient.call_tool (sync)",
                       service_id=service_id,
                       tool_name=tool_name,
                       conversation_id=conversation_id,
                       principal_id=principal_id,
                       project_id=project_id,
                       worker_id=worker_id)
            
            # Determine scope IDs (normalize empty strings to fall back correctly)
            scope_tenant = tenant_id or context_tenant_id or os.getenv("MOTET_TENANT_ID")
            effective_project_id = project_id or context_project_id or os.getenv("MOTET_PROJECT_ID", "default")
            if not scope_tenant:
                scope_tenant = os.getenv("MOTET_TENANT_ID")
            if not effective_project_id:
                effective_project_id = os.getenv("MOTET_PROJECT_ID", "default")

            # Determine visibility/lifecycle from YAML config (ADR-0058). This prevents
            # the presence of conversation_id from implicitly switching lifecycle to CONVERSATION.
            configured_scope = self._service_scope(service_id)
            if not configured_scope:
                # ADR-0058: Scope must be config-authoritative. Heuristic fallback can
                # silently produce stream/proxy mismatches (e.g., conversation_id present
                # ⇒ CONVERSATION lifecycle) and reintroduce hard-to-debug timeouts.
                raise RuntimeError(
                    f"Missing configured visibility/lifecycle for MCP service {service_id}. "
                    "Is its mcp bundle installed for this tenant?"
                )
            else:
                effective_visibility = configured_scope["visibility"]
                effective_lifecycle = configured_scope["lifecycle"]
            
            # Generate instance key
            if effective_lifecycle == LifecycleDuration.SESSION:
                raise ValueError(
                    f"Service {service_id} is configured with SESSION lifecycle but MotetMCPClient.call_tool() "
                    f"does not receive a session_id. Configure a different lifecycle_duration or extend the client API."
                )
            instance_key = generate_instance_key(
                service_id=service_id,
                visibility=effective_visibility,
                lifecycle_duration=effective_lifecycle,
                project_id=effective_project_id,
                tenant_id=scope_tenant,
                principal_id=principal_id,
                conversation_id=conversation_id,
                task_id=task_id,
            )
            context_id = instance_key
            visibility = effective_visibility

            # The server's seat serves its own link: this worker ensures and spawns it, and the
            # request goes to the seat's streams (keyed on the seat's id).
            link_scope = (str(scope_tenant or ""), instance_key)
            link = self._seat_link(
                service_id, instance_key, tenant_id=str(scope_tenant or ""),
                project_id=str(effective_project_id or "default"), principal_id=principal_id,
                conversation_id=conversation_id, task_id=task_id, entry_revision=entry_revision or None,
            )
            routing_prefix = link.routing_prefix

            request_stream = generate_stream_name(
                service_id=service_id,
                visibility=visibility,
                instance_key=instance_key,
                stream_type=StreamType.REQUESTS,
                routing_prefix=routing_prefix,
            )
            response_stream = generate_stream_name(
                service_id=service_id,
                visibility=visibility,
                instance_key=instance_key,
                stream_type=StreamType.RESPONSES,
                routing_prefix=routing_prefix,
            )

            # Create request message
            request_id = str(uuid.uuid4())
            timeout_ms = (timeout_seconds or self._request_timeout_seconds) * 1000

            request_msg = MCPRequestMessage(
                id=request_id,
                service_id=service_id,
                instance_key=context_id,
                worker_id=self.client_id,
                timeout_ms=timeout_ms,
                principal_id=principal_id,
                task_id=task_id,
                entry_revision=entry_revision or None,
                tenant_id=scope_tenant,  # Use scope_tenant which has proper fallback (tenant_id -> context_tenant_id -> env)
                project_id=effective_project_id,  # Use effective_project_id for consistency
                jsonrpc_request={
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "tools/call",
                    "params": {
                        "name": tool_name,
                        "arguments": params
                    }
                }
            )
            
            # Track the request
            self._pending_requests[request_id] = {
                "start_time": time.time(),
                "timeout_seconds": timeout_seconds or self._request_timeout_seconds,
                "service_id": service_id,
                "tool_name": tool_name,
                "response_stream": response_stream
            }
            
            # Get sync Redis client
            redis_client = get_sync_redis_client(f"motet_mcp_client_{self.client_id}")
            
            # Publish request using sync Redis
            if not scope_tenant:
                raise ValueError("tenant_id is required for MCP stream encryption")
            if not effective_project_id:
                raise ValueError("project_id is required for MCP stream encryption")

            request_data = encode_mcp_stream_fields(
                stream_name=request_stream,
                message=request_msg,
                tenant_id=str(scope_tenant),
                project_id=str(effective_project_id),
                message_type=request_msg.stream_type.value,
            )
            
            self._prepare_response_group(request_id, response_stream, redis_client)
            message_id = self._xadd(redis_client, request_stream, cast(Any, request_data))

            
            logger.info("Published request to Motet Stream",
                       request_id=request_id,
                       stream=request_stream,
                       message_id=message_id)
            
            # Wait for response (synchronous)
            from motet.core.mcp.stream_link_client import call_watch

            watch = call_watch(link, request_id,
                               message_id.decode() if isinstance(message_id, bytes) else str(message_id))
            response = self._wait_for_response_sync(request_id, response_stream, timeout_ms, redis_client,
                                                    service_id=service_id, seat_reads=link.reads, progress=watch)
            # A question the server asked that no person answered: Motet says why beside the server's own result.
            for note in getattr(watch, "notes", None) or []:
                if isinstance(response, dict) and isinstance(response.get("content"), list):
                    response["content"].append({"type": "text", "text": note})

            self.stats["requests_processed"] += 1
            
            return response

        except ServerNotInstalled:
            # Not a failure of the call: the caller answers it (the organization has not installed the server).
            raise
        except Exception as e:
            self.stats["errors"] += 1
            if link_scope is not None:
                # The seat may be gone (released, restarted on a new secret): the next call ensures it again.
                from motet.core.mcp.stream_link_client import forget_stream_link

                forget_stream_link(*link_scope)
            logger.error("Tool call failed",
                        client_id=self.client_id,
                        service_id=service_id,
                        tool_name=tool_name,
                        error=str(e),
                        exc_info=True)
            raise

    def _send_mcp_request(
        self,
        service_id: str,
        method: str,
        params: Dict[str, Any],
        conversation_id: Optional[str] = None,
        task_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
        command_context: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Send a generic MCP JSON-RPC request and return the result (ADR-0076 Scope 3).
        Used by list_resources, read_resource, list_prompts, get_prompt.
        """
        from motet.core.distributed.redis_manager import get_sync_redis_client
        context_tenant_id = None
        context_project_id = None
        if command_context:
            try:
                principal_id = principal_id or getattr(command_context, "principal_id", None)
                context_tenant_id = getattr(command_context, "tenant_id", None)
                context_project_id = getattr(command_context, "project_id", None)
            except Exception as e:
                logger.warning("Failed to extract CommandContext fields", error=str(e))
        scope_tenant = tenant_id or context_tenant_id or os.getenv("MOTET_TENANT_ID")
        effective_project_id = project_id or context_project_id or os.getenv("MOTET_PROJECT_ID", "default")
        if not scope_tenant:
            scope_tenant = os.getenv("MOTET_TENANT_ID")
        if not effective_project_id:
            effective_project_id = os.getenv("MOTET_PROJECT_ID", "default")
        configured_scope = self._service_scope(service_id)
        if not configured_scope:
            raise RuntimeError(
                f"Missing configured visibility/lifecycle for MCP service {service_id}. "
                "Is its mcp bundle installed for this tenant?"
            )
        effective_visibility = configured_scope["visibility"]
        effective_lifecycle = configured_scope["lifecycle"]
        if effective_lifecycle == LifecycleDuration.SESSION:
            raise ValueError(
                f"Service {service_id} is configured with SESSION lifecycle but "
                "send_request does not receive session_id."
            )
        instance_key = generate_instance_key(
            service_id=service_id,
            visibility=effective_visibility,
            lifecycle_duration=effective_lifecycle,
            project_id=effective_project_id,
            tenant_id=scope_tenant,
            principal_id=principal_id,
            conversation_id=conversation_id,
            task_id=task_id,
        )
        link = self._seat_link(
            service_id, instance_key, tenant_id=str(scope_tenant or ""), project_id=str(effective_project_id or "default"),
            principal_id=principal_id, conversation_id=conversation_id, task_id=task_id,
        )
        routing_prefix = link.routing_prefix
        request_stream = generate_stream_name(
            service_id=service_id,
            visibility=effective_visibility,
            instance_key=instance_key,
            stream_type=StreamType.REQUESTS,
            routing_prefix=routing_prefix,
        )
        response_stream = generate_stream_name(
            service_id=service_id,
            visibility=effective_visibility,
            instance_key=instance_key,
            stream_type=StreamType.RESPONSES,
            routing_prefix=routing_prefix,
        )
        request_id = str(uuid.uuid4())
        timeout_ms = (timeout_seconds or self._request_timeout_seconds) * 1000
        request_msg = MCPRequestMessage(
            id=request_id,
            service_id=service_id,
            instance_key=instance_key,
            worker_id=self.client_id,
            timeout_ms=timeout_ms,
            principal_id=principal_id,
            task_id=task_id,
            tenant_id=scope_tenant,
            project_id=effective_project_id,
            jsonrpc_request={
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params,
            },
        )
        self._pending_requests[request_id] = {
            "start_time": time.time(),
            "timeout_seconds": timeout_seconds or self._request_timeout_seconds,
            "service_id": service_id,
            "method": method,
            "response_stream": response_stream,
        }
        redis_client = get_sync_redis_client(f"motet_mcp_client_{self.client_id}")
        if not scope_tenant or not effective_project_id:
            raise ValueError("tenant_id and project_id are required for MCP stream encryption")
        request_data = encode_mcp_stream_fields(
            stream_name=request_stream,
            message=request_msg,
            tenant_id=str(scope_tenant),
            project_id=str(effective_project_id),
            message_type=request_msg.stream_type.value,
        )
        self._prepare_response_group(request_id, response_stream, redis_client)
        self._xadd(redis_client, request_stream, cast(Any, request_data))
        logger.info(
            "Published MCP request to Motet Stream",
            request_id=request_id,
            method=method,
            stream=request_stream,
        )
        response = self._wait_for_response_sync(request_id, response_stream, timeout_ms, redis_client,
                                                service_id=service_id, seat_reads=link.reads)
        self._pending_requests.pop(request_id, None)
        self.stats["requests_processed"] += 1
        return response

    def _prepare_response_group(self, request_id: str, response_stream: str, redis_client) -> None:
        """Create the per-request response consumer group before publishing.

        This closes the fast-reply race where the seat can publish a response
        between request ``XADD`` and the worker's later ``XGROUP CREATE``.
        """
        group_name = f"client-{self.client_id}-{request_id}"
        try:
            self._xgroup_create(
                redis_client, response_stream, group_name, id="$", mkstream=True
            )
            logger.debug(
                "mcp_client_created_consumer_group_pre_publish",
                response_stream=response_stream,
                group_name=group_name,
                request_id=request_id,
            )
        except Exception as e:
            if "BUSYGROUP" not in str(e):
                logger.debug(
                    "mcp_client_consumer_group_note",
                    response_stream=response_stream,
                    group_name=group_name,
                    request_id=request_id,
                    error=str(e),
                )

    def _wait_for_response_sync(self, request_id: str, response_stream: str,
                                timeout_ms: int, redis_client,
                                service_id: str = "",
                                seat_reads: Optional[Callable[[], bool]] = None,
                                progress: Optional[Callable[[], float]] = None) -> Dict[str, Any]:
        """Wait for a response to a specific request (synchronous for Taskiq workers).

        ``progress`` is run each time a second passes with no answer
        (``stream_link_client.call_watch``): it shows the call's progress
        and puts a question its server asks to the person. It answers the
        Unix time until which the wait goes on past ``timeout_ms`` (a
        question that is open), and its ``done`` is run when the wait ends.
        What it has to say about a question nobody was shown or answered
        (its ``notes``) is added to the call's result by the caller.

        ``seat_reads`` says whether the request's seat still reads its link
        (``StreamLink.reads``): when it stopped, the wait ends with an
        error instead of the timeout.
        """
        start_time = time.time()
        timeout_seconds = timeout_ms / 1000
        
        # Create an isolated consumer group per request to prevent cross-request
        # response stealing when multiple consumers block on the same stream.
        group_name = f"client-{self.client_id}-{request_id}"
        consumer_name = f"consumer-{self.client_id}-{request_id}"
        
        # Debug-only: this can be high-volume under concurrent tool usage.
        logger.debug(
            "mcp_client_waiting_for_response",
            client_id=self.client_id,
            request_id=request_id,
            response_stream=response_stream,
            timeout_seconds=timeout_seconds,
        )
        
        # The group already exists: every caller runs _prepare_response_group
        # before it publishes, because a group created here would miss a
        # response that beat us to the stream. Creating it a second time only
        # bought a BUSYGROUP round trip.
        try:
            iteration = 0
            last_seat_check = 0.0
            hold_until = 0.0  # a question its server asked the person is open until then
            while time.time() - start_time < timeout_seconds or time.time() < hold_until:
                iteration += 1
                elapsed = time.time() - start_time
                if iteration % 5 == 0:  # Log every 5 seconds
                    logger.debug("mcp_client_still_waiting",
                                client_id=self.client_id,
                                request_id=request_id,
                                response_stream=response_stream,
                                elapsed_seconds=round(elapsed, 1),
                                timeout_seconds=timeout_seconds)
                # Check for response messages (blocking read with 1s timeout)
                try:
                    messages = self._xreadgroup(
                        redis_client,
                        group_name,
                        consumer_name,
                        {response_stream: ">"},
                        count=10,
                        block=1000,
                    )
                except Exception as e:
                    logger.debug(f"Error reading from stream: {e}")
                    worker_sleep(0.025)
                    continue
                
                if not messages:
                    if progress is not None:
                        hold_until = float(progress() or 0.0)
                    waited = time.time() - start_time
                    if seat_reads is not None and waited > SEAT_SILENCE_CHECK_AFTER_S and waited - last_seat_check >= 2.0:
                        # The seat asks for its link's entries about once a second while it lives.
                        # One that stopped will not answer; waiting longer changes nothing.
                        last_seat_check = waited
                        if not seat_reads():
                            self._pending_requests.pop(request_id, None)
                            raise MCPToolError(
                                f"MCP service {service_id}: its seat stopped before "
                                "it answered; the call may not have run")
                    continue
                
                for stream_name, stream_messages in messages:
                    for message_id, message_data in stream_messages:
                        try:
                            from motet.core.utils.redis_decode import normalize_redis_mapping

                            fields = normalize_redis_mapping(message_data)
                            message_type = str(fields.get("message_type") or "unknown")
                            envelope_str = fields.get("_envelope")
                            if not envelope_str:
                                raise ValueError("Encrypted MCP stream message missing _envelope")
                            
                            request_id_field = str(fields.get("request_id") or "")
                            tenant_id_field = str(fields.get("tenant_id") or "")
                            project_id_field = str(fields.get("project_id") or "")
                            service_id_field = str(fields.get("service_id") or "")
                            if not request_id_field or not tenant_id_field or not project_id_field or not service_id_field:
                                raise ValueError("Encrypted MCP stream message missing required AAD fields")
                            
                            message_data_dict = decode_mcp_stream_fields(
                                stream_name=str(stream_name),
                                envelope_json=str(envelope_str),
                                message_type=message_type,
                                request_id=request_id_field,
                                tenant_id=tenant_id_field,
                                project_id=project_id_field,
                                service_id=service_id_field,
                            )
                            
                            response_msg = MCPResponseMessage(**message_data_dict)
                            
                            if response_msg.request_id == request_id:
                                # Found our response
                                elapsed = time.time() - start_time
                                logger.info("mcp_client_received_response",
                                          client_id=self.client_id,
                                          request_id=request_id,
                                          response_stream=response_stream,
                                          elapsed_seconds=round(elapsed, 2),
                                          has_result="result" in response_msg.jsonrpc_response,
                                          has_error="error" in response_msg.jsonrpc_response)
                                
                                self._xack(
                                    redis_client, response_stream, group_name, message_id
                                )
                                
                                # Return the JSON-RPC response
                                jsonrpc_response = response_msg.jsonrpc_response
                                
                                if "result" in jsonrpc_response:
                                    return jsonrpc_response["result"]
                                elif "error" in jsonrpc_response:
                                    raise MCPToolError(f"MCP tool error: {jsonrpc_response['error']}")
                                else:
                                    raise MCPToolError(f"Invalid MCP response: {jsonrpc_response}")
                            
                            # Different request for this stream. Acknowledge for this
                            # per-request group only and keep waiting.
                            self._xack(
                                redis_client, response_stream, group_name, message_id
                            )
                            
                        except RecordUnreadable as e:
                            # Sealed under another key or AAD: never "no response yet".
                            if is_kek_mismatch(e.reason):
                                worker_id = routing_prefix_from_stream_name(str(stream_name))
                                _purge_worker_mcp_streams(
                                    redis_client=redis_client,
                                    worker_id=worker_id,
                                    reason="kek_mismatch",
                                )
                            if str(fields.get("request_id") or "") == request_id:
                                # Our response is there and does not open: fail now, not at the timeout.
                                self._xack(redis_client, response_stream, group_name, message_id)
                                raise
                            continue
                        except (MCPToolError, EncryptionError):
                            # The server answered (its error is the caller's answer), or
                            # the tenant's key could not be fetched (an outage, raised as
                            # itself): neither is a reason to wait out the timeout.
                            raise
                        except Exception as e:
                            logger.error("Error processing response message",
                                       request_id=request_id,
                                       error=str(e))
                            continue
            
            # Timeout reached
            elapsed = time.time() - start_time
            logger.warning("mcp_client_response_timeout",
                         client_id=self.client_id,
                         request_id=request_id,
                         response_stream=response_stream,
                         timeout_seconds=timeout_seconds,
                         elapsed_seconds=round(elapsed, 2),
                         note="No response received from the MCP server's seat")
            self._pending_requests.pop(request_id, None)
            raise TimeoutError(f"Request {request_id} timed out after {timeout_seconds} seconds")
            
        except Exception:
            self._pending_requests.pop(request_id, None)
            raise
        finally:
            ended = getattr(progress, "done", None)
            if callable(ended):
                ended()  # a question still open on the call's card is closed
            # Best-effort cleanup: per-request consumer group should not persist.
            # Handed to the reaper so the caller does not wait on the round trip.
            _group_reaper.destroy(
                self._xgroup_destroy, redis_client, response_stream, group_name
            )
    def list_tools(self, service_id: str,
                    conversation_id: Optional[str] = None,
                    task_id: Optional[str] = None,
                    session_id: Optional[str] = None,
                    tenant_id: Optional[str] = None,
                    project_id: Optional[str] = None,
                    principal_id: Optional[str] = None,
                    visibility: Optional[Visibility] = None,
                    lifecycle: Optional[LifecycleDuration] = None,
                    timeout_seconds: Optional[int] = None) -> Dict[str, Any]:
        """
        List available tools from a service (synchronous for Taskiq workers).
        
        Args:
            service_id: ID of the service
            conversation_id: Optional conversation context
            task_id: Optional task context
            session_id: Optional session context
            tenant_id: Optional tenant context
            project_id: Optional project for the instance key
            timeout_seconds: Optional timeout override
            
        Returns:
            Dictionary with 'tools' key containing list of tool definitions
        """
        from motet.core.distributed.redis_manager import get_sync_redis_client
        
        try:
            try:
                from motet.core.workers.worker_utils import get_worker_id

                worker_id: Optional[str] = get_worker_id()
            except (ImportError, AttributeError):
                worker_id = None

            logger.info(
                "MotetMCPClient.list_tools (sync)",
                service_id=service_id,
                conversation_id=conversation_id,
                worker_id=worker_id,
            )
            
            # Resolve encryption scope explicitly (avoid locals() hacks).
            # These are used for encrypted stream publishing for tools/list (ADR-0056).
            scope_tenant_id: str = (tenant_id or os.getenv("MOTET_TENANT_ID") or "")
            scope_project_id: str = (project_id or os.getenv("MOTET_PROJECT_ID") or "default")
            
            # Explicit identity path: if visibility is provided, honor the caller's scope directly.
            if visibility is not None:
                project_id = scope_project_id
                effective_visibility = visibility
                effective_lifecycle = lifecycle or LifecycleDuration.PERMANENT
                tenant = tenant_id
                principal = principal_id

                if effective_visibility == Visibility.PROJECT:
                    tenant = tenant or os.getenv("MOTET_TENANT_ID")
                if effective_visibility == Visibility.USER:
                    tenant = tenant or os.getenv("MOTET_TENANT_ID")
                    if not principal:
                        raise ValueError("User visibility requires principal_id")

                instance_key = generate_instance_key(
                    service_id=service_id,
                    visibility=effective_visibility,
                    lifecycle_duration=effective_lifecycle,
                    project_id=project_id,
                    tenant_id=tenant,
                    principal_id=principal,
                    conversation_id=conversation_id,
                    task_id=task_id,
                    session_id=session_id,
                )
                visibility = effective_visibility
                lifecycle = effective_lifecycle
                # For PROJECT/USER visibilities, tenant may be defaulted above; keep scope values aligned.
                scope_tenant_id = (tenant or scope_tenant_id) or ""
            else:
                # Fallback: use heuristic-based scope resolution
                effective_project_id = scope_project_id
                effective_tenant = scope_tenant_id
                
                # Use shared helper to resolve visibility and lifecycle
                effective_visibility, effective_lifecycle = resolve_visibility_and_lifecycle(
                    tenant_id=effective_tenant,
                    principal_id=principal_id,
                    project_id=effective_project_id,
                    conversation_id=conversation_id,
                    task_id=task_id,
                )
                
                # Generate instance key
                instance_key = generate_instance_key(
                    service_id=service_id,
                    visibility=effective_visibility,
                    lifecycle_duration=effective_lifecycle,
                    project_id=effective_project_id,
                    tenant_id=effective_tenant,
                    principal_id=principal_id,
                    conversation_id=conversation_id,
                    task_id=task_id,
                )
                visibility = effective_visibility
                lifecycle = effective_lifecycle
            
            link = self._seat_link(
                service_id, instance_key, tenant_id=scope_tenant_id, project_id=scope_project_id,
                principal_id=principal_id, conversation_id=conversation_id, task_id=task_id,
            )
            routing_prefix = link.routing_prefix
            request_stream = generate_stream_name(
                service_id=service_id,
                visibility=visibility,
                instance_key=instance_key,
                stream_type=StreamType.REQUESTS,
                routing_prefix=routing_prefix,
            )
            response_stream = generate_stream_name(
                service_id=service_id,
                visibility=visibility,
                instance_key=instance_key,
                stream_type=StreamType.RESPONSES,
                routing_prefix=routing_prefix,
            )
            
            # Create tools/list request message
            request_id = str(uuid.uuid4())
            timeout_ms = (timeout_seconds or 30) * 1000
            
            request_msg = MCPRequestMessage(
                id=request_id,
                service_id=service_id,
                instance_key=instance_key,
                worker_id=self.client_id,
                timeout_ms=timeout_ms,
                tenant_id=scope_tenant_id,
                principal_id=principal_id,
                task_id=task_id,
                project_id=scope_project_id,
                jsonrpc_request={
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "tools/list",
                    "params": {}
                }
            )
            
            # Track the request
            self._pending_requests[request_id] = {
                "start_time": time.time(),
                "timeout_seconds": timeout_seconds or 30,
                "service_id": service_id,
                "method": "tools/list",
                "response_stream": response_stream
            }
            
            # Get sync Redis client
            redis_client = get_sync_redis_client(f"motet_mcp_client_{self.client_id}")
            
            # Publish request using sync Redis
            # IMPORTANT (ADR-0056): MCP streams must not store message bodies in plaintext.
            # Store message_type in plaintext for routing/ops; store JSON body encrypted in `_envelope`.
            if not scope_tenant_id:
                raise ValueError("tenant_id is required for MCP stream encryption")
            if not scope_project_id:
                raise ValueError("project_id is required for MCP stream encryption")

            request_data = encode_mcp_stream_fields(
                stream_name=request_stream,
                message=request_msg,
                tenant_id=str(scope_tenant_id),
                project_id=str(scope_project_id),
                message_type=request_msg.stream_type.value,
            )
            
            self._prepare_response_group(request_id, response_stream, redis_client)
            message_id = self._xadd(redis_client, request_stream, cast(Any, request_data))

            
            logger.info("Published tools/list request to Motet Stream",
                       request_id=request_id,
                       stream=request_stream,
                       message_id=message_id)
            
            # Wait for response (synchronous)
            response = self._wait_for_response_sync(request_id, response_stream, timeout_ms, redis_client,
                                                    service_id=service_id, seat_reads=link.reads)
            
            return response
            
        except Exception as e:
            self.stats["errors"] += 1
            logger.error("List tools failed",
                        client_id=self.client_id,
                        service_id=service_id,
                        error=str(e),
                        error_type=type(e).__name__,
                        exc_info=True)
            # Return empty tools but log the error for debugging
            # This allows discovery to continue even if one service fails
            return {"tools": [], "error": str(e), "error_type": type(e).__name__}

    def list_resources(
        self,
        service_id: str,
        conversation_id: Optional[str] = None,
        task_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
        command_context: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """List resources via MCP resources/list (ADR-0076 Scope 3). Returns dict with 'resources' key."""
        return self._send_mcp_request(
            service_id, "resources/list", {},
            conversation_id=conversation_id,
            task_id=task_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            project_id=project_id,
            timeout_seconds=timeout_seconds,
            command_context=command_context,
        )

    def read_resource(
        self,
        service_id: str,
        uri: str,
        conversation_id: Optional[str] = None,
        task_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
        command_context: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Read resource via MCP resources/read (ADR-0076 Scope 3). Returns dict with 'contents' key."""
        return self._send_mcp_request(
            service_id, "resources/read", {"uri": uri},
            conversation_id=conversation_id,
            task_id=task_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            project_id=project_id,
            timeout_seconds=timeout_seconds,
            command_context=command_context,
        )

    def list_prompts(
        self,
        service_id: str,
        conversation_id: Optional[str] = None,
        task_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
        command_context: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """List prompts via MCP prompts/list (ADR-0076 Scope 3). Returns dict with 'prompts' key."""
        return self._send_mcp_request(
            service_id, "prompts/list", {},
            conversation_id=conversation_id,
            task_id=task_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            project_id=project_id,
            timeout_seconds=timeout_seconds,
            command_context=command_context,
        )

    def get_prompt(
        self,
        service_id: str,
        name: str,
        arguments: Optional[Dict[str, Any]] = None,
        conversation_id: Optional[str] = None,
        task_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
        command_context: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Get prompt via MCP prompts/get (ADR-0076 Scope 3). Returns dict with 'messages' and optional 'description'."""
        params: Dict[str, Any] = {"name": name}
        if arguments is not None:
            params["arguments"] = arguments
        return self._send_mcp_request(
            service_id, "prompts/get", params,
            conversation_id=conversation_id,
            task_id=task_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            project_id=project_id,
            timeout_seconds=timeout_seconds,
            command_context=command_context,
        )

    def get_stats(self) -> Dict[str, Any]:
        """This client's statistics."""
        return {
            **self.stats,
            "uptime_seconds": time.time() - self.stats["start_time"],
            "client_id": self.client_id
        }


_global_motet_mcp_client: Optional[MotetMCPClient] = None


def get_motet_mcp_client() -> MotetMCPClient:
    """Get the global Motet MCP client instance synchronously for worker contexts."""
    global _global_motet_mcp_client
    
    if _global_motet_mcp_client is None:
        _global_motet_mcp_client = MotetMCPClient()
        logger.info("Motet MCP Client initialized synchronously for worker context")
    
    return _global_motet_mcp_client


# Export the main classes
__all__ = [
    "MotetMCPClient",
    "ServerNotInstalled",
    "get_motet_mcp_client"
]


# --- snapshot hygiene (ADR-0154 obligation 4) ---
from motet.core.distributed.snapshot_state import register_snapshot_unsafe  # noqa: E402


def _drop_for_snapshot() -> bool:
    """The client mints its id once per process; two clones of one snapshot must not share it."""
    global _global_motet_mcp_client
    client, _global_motet_mcp_client = _global_motet_mcp_client, None
    return client is not None


register_snapshot_unsafe("mcp_client", _drop_for_snapshot)
