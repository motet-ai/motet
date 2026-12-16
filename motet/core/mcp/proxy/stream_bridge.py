"""
Motet - Motet MCP Stream Bridge

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-17

Description:
    Technology-agnostic stream protocol handler for Redis Streams operations in the Motet
    distributed framework. Handles stream operations, consumer groups, and connection
    management for MCP proxy communication. Includes comprehensive stream lifecycle
    management and distributed coordination. An entry's body is sealed; its message
    type, and for an event its kind and the call it is about, are plain fields so a
    reader can pass over entries it has no use for without opening them.

Dependencies:
    - asyncio: Asynchronous stream operations and consumer management
    - structlog: Structured logging and observability
    - Redis manager for distributed stream operations

Usage:
    from motet.core.mcp.proxy.stream_bridge import MotetMCPStreamBridge

    # Create stream bridge
    bridge = MotetMCPStreamBridge(service_id="weather", context_id="user123")

    # Start bridge
    await bridge.start()

    # Send message
    await bridge.publish_message(stream_name, message)

    # Receive messages
    messages = await bridge.consume_messages(stream_name, group_name, consumer_name)

Notes:
    - Provides technology-agnostic stream protocol handling
    - Includes Redis Streams operations and consumer group management
    - Supports comprehensive stream lifecycle management
    - Includes connection management and error handling
    - Supports distributed coordination and message routing
    - Integrates with MCP protocol and stream operations
    - Includes comprehensive observability and logging
    - ``consume_messages`` returns every delivered entry. One that does not
      open carries ``decode_error`` (``record_unreadable``: no envelope,
      missing AAD fields, a failed tag; ``unavailable``: a KEK that could
      not be fetched) and ``message_data`` None, never dropped, so the proxy
      answers its requester; one sealed under another KEK also purges the
      streams under that routing prefix.
"""

import asyncio
import time
import structlog
from typing import Any, Dict, List, Optional, cast

from motet.core.distributed.redis_manager import get_redis_client
from motet.core.security.encryption_contexts import EncryptionContext
from motet.core.security.encryption_service import EncryptionError
from motet.core.security.record_errors import RecordUnreadable, unreadable_record
from motet.core.mcp.stream_encryption import (
    resolve_mcp_stream_scope,
    encode_mcp_stream_fields,
    decode_mcp_stream_fields,
    is_kek_mismatch,
)
from motet.core.mcp.stream_link import EVENT_CALL_FIELD, EVENT_KIND_FIELD
from motet.core.mcp.protocol import (
    MCPStreamMessage, StreamType,
    STREAM_MAXLEN,
    STREAM_RETIRE_TTL_SECONDS,
    routing_prefix_from_stream_name,
    mcp_io_stream_scan_patterns,
)
from motet.core.utils.env import env_float

logger = structlog.get_logger(__name__)


class MotetMCPStreamBridge:
    """
    Technology-agnostic stream protocol handler for Motet Streams MCP communication.
    
    This class provides a clean abstraction over Redis Streams operations,
    making it easy to swap out the underlying technology if needed.
    
    Features:
    - Stream operations (publish/consume)
    - Consumer group management
    - Connection pooling and error handling
    - Message correlation and routing
    - Health monitoring and metrics
    """
    
    def __init__(self, client_id: str = "motet_mcp_bridge"):
        self.client_id = client_id
        self.redis_client = get_redis_client(client_id)
        self._consumer_groups: Dict[str, str] = {}  # stream_name -> group_name
        self._ensured_groups: set[tuple[str, str]] = set()  # (stream, group) known to exist
        self._running = False
        self._kek_mismatch_purged: set[str] = set()
        self._health_stats = {
            "messages_published": 0,
            "messages_consumed": 0,
            "errors": 0,
            "last_error": None,
            "last_activity": time.time()
        }
    
    async def initialize(self) -> None:
        """
        Initialize the stream bridge and verify Redis connectivity.

        Retries on ``BusyLoadingError``: after a stack restart Valkey replays its
        AOF/RDB dataset and rejects commands with LOADING for a while. Treating
        that as fatal would leave a seat's server unserved, so we wait it out
        instead of failing the start.
        """
        from redis.exceptions import BusyLoadingError

        deadline = time.monotonic() + env_float("MOTET_MCP_STREAM_BRIDGE_INIT_TIMEOUT_SECONDS", 120.0)
        attempt = 0
        while True:
            attempt += 1
            try:
                await self.redis_client.ping()
                logger.info("Motet MCP Stream Bridge initialized successfully",
                           client_id=self.client_id, attempts=attempt)
                self._running = True
                return
            except BusyLoadingError as e:
                if time.monotonic() >= deadline:
                    logger.error("Redis still loading dataset after init deadline",
                                client_id=self.client_id, attempts=attempt, error=str(e))
                    self._health_stats["errors"] += 1
                    self._health_stats["last_error"] = str(e)
                    raise
                logger.warning("Redis busy loading dataset; retrying stream bridge init",
                              client_id=self.client_id, attempt=attempt)
                await asyncio.sleep(2.0)
            except Exception as e:
                logger.error("Failed to initialize Motet MCP Stream Bridge",
                            client_id=self.client_id, error=str(e))
                self._health_stats["errors"] += 1
                self._health_stats["last_error"] = str(e)
                raise
    
    async def publish_message(self, stream_name: str, message: MCPStreamMessage) -> str:
        """
        Publish a message to a Redis Stream, capped at its type's entry limit.

        The key's TTL belongs to the proxy that owns the stream
        (``refresh_stream_ttls`` / ``retire_streams``), not to each publish.
        
        Args:
            stream_name: Name of the stream to publish to
            message: Message to publish
            
        Returns:
            Message ID assigned by Redis
            
        Raises:
            Exception: If publishing fails
        """
        try:
            # Redis Streams must not store sensitive message bodies in plaintext (ADR-0056).
            # Store `message_type` (and an event's kind and call, below) plaintext for routing/ops; store the
            # JSON body encrypted in `_envelope`.
            tenant_id, project_id = resolve_mcp_stream_scope(
                stream_name=stream_name,
                message=message,
                allow_env_fallback=True,
            )

            message_data = encode_mcp_stream_fields(
                stream_name=stream_name,
                message=message,
                tenant_id=tenant_id,
                project_id=project_id,
                message_type=message.stream_type.value,
            )
            
            kind = getattr(message, "event_type", None)
            if kind:
                # An event names its kind in the open too: a reader passes over kinds it has no use for.
                message_data[EVENT_KIND_FIELD] = str(kind)
                call = (getattr(message, "event_data", None) or {}).get("request_id")
                if call:
                    # An event about one call names it too: another call's worker never opens it.
                    message_data[EVENT_CALL_FIELD] = str(call)

            # Publish to Redis Stream, trimming approximately: an uncapped
            # log or response stream grows for the life of the dataset.
            xadd_kwargs: Dict[str, Any] = {}
            maxlen = STREAM_MAXLEN.get(message.stream_type)
            if maxlen:
                xadd_kwargs = {"maxlen": maxlen, "approximate": True}
            message_id = await self.redis_client.xadd(
                stream_name, cast(Any, message_data), **xadd_kwargs
            )

            self._health_stats["messages_published"] += 1
            self._health_stats["last_activity"] = time.time()
            
            logger.debug("Published message to stream",
                        stream_name=stream_name,
                        message_id=message_id,
                        message_type=message.stream_type.value)
            
            return message_id
            
        except Exception as e:
            self._health_stats["errors"] += 1
            self._health_stats["last_error"] = str(e)
            logger.error("Failed to publish message to stream",
                        stream_name=stream_name,
                        message_type=message.stream_type.value,
                        error=str(e))
            raise
    
    async def refresh_stream_ttls(self, stream_names: List[str], ttl_seconds: Optional[int]) -> None:
        """Keep a live proxy's streams: ``EXPIRE`` each, or ``PERSIST`` when the lifecycle has no TTL.

        Called while the owning proxy is alive, so a stream whose proxy died
        without stopping still expires on its own. Never raises: a missed
        refresh is retried on the next tick.
        """
        for stream_name in stream_names:
            try:
                if ttl_seconds:
                    await self.redis_client.expire(stream_name, int(ttl_seconds))
                else:
                    await self.redis_client.persist(stream_name)
            except Exception as e:
                logger.warning("mcp_stream_ttl_refresh_failed",
                               stream_name=stream_name,
                               error=str(e))

    async def retire_streams(self, streams: Dict[str, StreamType]) -> None:
        """Leave a stopping proxy's streams to expire (``STREAM_RETIRE_TTL_SECONDS``). Never raises."""
        for stream_name, stream_type in streams.items():
            try:
                await self.redis_client.expire(
                    stream_name, STREAM_RETIRE_TTL_SECONDS.get(stream_type, 600)
                )
            except Exception as e:
                logger.warning("mcp_stream_retire_failed",
                               stream_name=stream_name,
                               error=str(e))

    async def create_consumer_group(self, stream_name: str, group_name: str, 
                                  start_id: str = "0") -> bool:
        """
        Create a consumer group for a stream.
        
        Args:
            stream_name: Name of the stream
            group_name: Name of the consumer group
            start_id: Starting message ID (default: "0" for beginning)
            
        Returns:
            True if group was created, False if it already exists
        """
        try:
            await self.redis_client.xgroup_create(
                stream_name, group_name, start_id, mkstream=True
            )
            
            self._consumer_groups[stream_name] = group_name
            
            logger.info("Created consumer group for stream",
                       stream_name=stream_name,
                       group_name=group_name,
                       start_id=start_id)
            
            return True
            
        except Exception as e:
            if "BUSYGROUP" in str(e):
                # Group already exists
                self._consumer_groups[stream_name] = group_name
                logger.debug("Consumer group already exists",
                           stream_name=stream_name,
                           group_name=group_name)
                return False
            else:
                self._health_stats["errors"] += 1
                self._health_stats["last_error"] = str(e)
                logger.error("Failed to create consumer group",
                           stream_name=stream_name,
                           group_name=group_name,
                           error=str(e))
                raise
    
    async def consume_messages(self, stream_name: str, group_name: str,
                             consumer_name: str, count: int = 1,
                             block_ms: Optional[int] = 1000) -> List[Dict[str, Any]]:
        """
        Consume messages from a stream using consumer group.
        
        Args:
            stream_name: Name of the stream
            group_name: Name of the consumer group
            consumer_name: Name of the consumer
            count: Maximum number of messages to consume
            block_ms: Milliseconds to block waiting for messages (None for no blocking)
            
        Returns:
            List of consumed messages with metadata
        """
        try:
            # Once per (stream, group), not once per poll: on an existing group
            # XGROUP CREATE is a round trip and a raised BUSYGROUP every second
            # for every proxy.
            ensured = (stream_name, group_name)
            if ensured not in self._ensured_groups:
                await self.create_consumer_group(stream_name, group_name)
                self._ensured_groups.add(ensured)

            streams_spec = cast(Any, {stream_name: ">"})
            read_kwargs: Dict[str, Any] = {"count": count}
            if block_ms is not None:
                read_kwargs["block"] = block_ms

            try:
                result = await self.redis_client.xreadgroup(
                    group_name, consumer_name, streams_spec, **read_kwargs
                )
            except Exception as e:
                if "NOGROUP" not in str(e):
                    raise
                # The stream or its group went away under us (purge, flush,
                # instance streams deleted): recreate and read again.
                logger.warning("mcp_stream_bridge_consumer_group_missing",
                               stream_name=stream_name,
                               group_name=group_name)
                await self.create_consumer_group(stream_name, group_name)
                result = await self.redis_client.xreadgroup(
                    group_name, consumer_name, streams_spec, **read_kwargs
                )

            messages = []
            if result:
                for stream, msgs in result:
                    for msg_id, fields in msgs:
                        decoded = await self._decode_entry(stream, msg_id, fields)
                        messages.append({
                            **decoded,
                            "stream_name": stream,
                            "message_id": msg_id,
                            "consumer_name": consumer_name,
                            "group_name": group_name,
                        })
            
            self._health_stats["messages_consumed"] += len(messages)
            self._health_stats["last_activity"] = time.time()
            
            if messages:
                logger.info("mcp_stream_bridge_consumed_messages",
                           stream_name=stream_name,
                           count=len(messages),
                           consumer_name=consumer_name,
                           group_name=group_name,
                           message_ids=[msg.get("message_id") for msg in messages])
            
            return messages
            
        except Exception as e:
            self._health_stats["errors"] += 1
            self._health_stats["last_error"] = str(e)
            logger.error("Failed to consume messages from stream",
                        stream_name=stream_name,
                        group_name=group_name,
                        consumer_name=consumer_name,
                        error=str(e))
            raise

    async def _decode_entry(self, stream: Any, msg_id: Any, fields: Any) -> Dict[str, Any]:
        """One delivered entry: ``message_type`` and ``message_data``, or ``decode_error`` when it does not open.

        ``decode_error`` is ``{"code", "reason"}``: ``record_unreadable`` for an
        entry that is there but does not open (no envelope, missing AAD
        fields, a failed tag, a DEK no KEK opens), ``unavailable`` for a KEK
        that could not be fetched. The entry is still returned (it was
        delivered to this consumer and is not delivered again), so the
        handler answers its requester instead of leaving it to time out.
        """
        from motet.core.utils.redis_decode import normalize_redis_mapping

        normalized_fields = normalize_redis_mapping(fields)
        message_type = str(normalized_fields.get("message_type") or "unknown")
        request_id_field = str(normalized_fields.get("request_id") or "")
        tenant_id_field = str(normalized_fields.get("tenant_id") or "")
        project_id_field = str(normalized_fields.get("project_id") or "")
        service_id_field = str(normalized_fields.get("service_id") or "")
        entry: Dict[str, Any] = {"message_type": message_type, "request_id": request_id_field,
                                 "message_data": None}
        envelope_str = normalized_fields.get("_envelope")
        try:
            if not envelope_str:
                raise unreadable_record(EncryptionContext.MCP_STREAM.value, f"{stream}#{msg_id}", tenant_id_field,
                                        ValueError("stream entry has no _envelope"))
            if not request_id_field or not tenant_id_field or not project_id_field or not service_id_field:
                raise unreadable_record(EncryptionContext.MCP_STREAM.value, f"{stream}#{msg_id}", tenant_id_field,
                                        ValueError("stream entry is missing its AAD fields"))
            entry["message_data"] = decode_mcp_stream_fields(
                stream_name=str(stream),
                envelope_json=str(envelope_str),
                message_type=message_type,
                request_id=request_id_field,
                tenant_id=tenant_id_field,
                project_id=project_id_field,
                service_id=service_id_field,
            )
            return entry
        except RecordUnreadable as e:
            self._health_stats["errors"] += 1
            self._health_stats["last_error"] = str(e)
            if is_kek_mismatch(e.reason):
                worker_id = routing_prefix_from_stream_name(str(stream))
                purge_key = f"{worker_id}:{tenant_id_field}" if worker_id else f"unknown:{tenant_id_field}"
                if purge_key not in self._kek_mismatch_purged:
                    self._kek_mismatch_purged.add(purge_key)
                    await self._purge_worker_mcp_streams(
                        worker_id=worker_id,
                        tenant_id=tenant_id_field,
                        reason="kek_mismatch",
                    )
            return {**entry, "decode_error": {"code": "record_unreadable", "reason": e.reason}}
        except EncryptionError as e:
            # The tenant's key could not be fetched: an outage, reported as one.
            self._health_stats["errors"] += 1
            self._health_stats["last_error"] = str(e)
            logger.error("mcp_stream_entry_key_unavailable", stream_name=stream, message_id=msg_id,
                         request_id=request_id_field, error=str(e))
            return {**entry, "decode_error": {"code": "unavailable", "reason": str(e)}}

    async def _purge_worker_mcp_streams(self, worker_id: Optional[str], tenant_id: str, reason: str) -> None:
        """Purge MCP streams for a worker after a KEK mismatch."""
        if not worker_id:
            logger.warning(
                "mcp_stream_purge_skipped_missing_worker_id",
                tenant_id=tenant_id,
                reason=reason,
            )
            return

        deleted = 0
        seen: set = set()
        try:
            from motet.core.mcp.server_config import mcp_bus_tenant

            for pattern in mcp_io_stream_scan_patterns(mcp_bus_tenant(), worker_id):
                cursor = 0
                while True:
                    cursor, keys = await self.redis_client.scan(cursor=cursor, match=pattern, count=500)
                    if keys:
                        new_keys = [key for key in keys if key not in seen]
                        if new_keys:
                            deleted += await self.redis_client.delete(*new_keys)
                            seen.update(new_keys)
                    if cursor == 0:
                        break

            logger.warning(
                "mcp_streams_purged_on_kek_mismatch",
                worker_id=worker_id,
                tenant_id=tenant_id,
                deleted_streams=deleted,
                reason=reason,
            )
        except Exception as exc:
            logger.error(
                "mcp_stream_purge_failed",
                worker_id=worker_id,
                tenant_id=tenant_id,
                reason=reason,
                error=str(exc),
                exc_info=True,
            )
    
    async def acknowledge_message(self, stream_name: str, group_name: str, 
                                message_id: str) -> bool:
        """
        Acknowledge processing of a message.
        
        Args:
            stream_name: Name of the stream
            group_name: Name of the consumer group
            message_id: ID of the message to acknowledge
            
        Returns:
            True if message was acknowledged
        """
        try:
            result = await self.redis_client.xack(stream_name, group_name, message_id)
            
            logger.debug("Acknowledged message",
                        stream_name=stream_name,
                        group_name=group_name,
                        message_id=message_id)
            
            return bool(result)
            
        except Exception as e:
            self._health_stats["errors"] += 1
            self._health_stats["last_error"] = str(e)
            logger.error("Failed to acknowledge message",
                        stream_name=stream_name,
                        group_name=group_name,
                        message_id=message_id,
                        error=str(e))
            raise
    
    async def health_check(self) -> Dict[str, Any]:
        """
        Perform health check and return status.
        
        Returns:
            Dictionary with health status and statistics
        """
        try:
            # Test Redis connectivity
            await self.redis_client.ping()
            
            health_status = {
                "status": "healthy" if self._running else "stopped",
                "client_id": self.client_id,
                "redis_connected": True,
                "statistics": self._health_stats.copy(),
                "consumer_groups": len(self._consumer_groups),
                "active_streams": list(self._consumer_groups.keys())
            }
            
            return health_status
            
        except Exception as e:
            self._health_stats["errors"] += 1
            self._health_stats["last_error"] = str(e)
            
            return {
                "status": "unhealthy",
                "client_id": self.client_id,
                "redis_connected": False,
                "error": str(e),
                "statistics": self._health_stats.copy()
            }
    
    async def shutdown(self) -> None:
        """Gracefully shutdown the stream bridge."""
        try:
            self._running = False
            
            # Close Redis client connections would be handled by the UnifiedRedisManager
            logger.info("Motet MCP Stream Bridge shutdown completed",
                       client_id=self.client_id)
            
        except Exception as e:
            logger.error("Error during stream bridge shutdown",
                        client_id=self.client_id,
                        error=str(e))


# Export the main class
__all__ = [
    "MotetMCPStreamBridge",
]
