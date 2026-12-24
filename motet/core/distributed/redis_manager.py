"""
Motet - Unified Redis Manager

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Centralized Redis connection manager for all distributed services in the Motet.
    Provides unified Redis operations with connection pooling, automatic reconnection,
    and both synchronous and asynchronous client support. Includes structured data
    storage, distributed locks, and comprehensive error handling.

Dependencies:
    - redis.asyncio: Asynchronous Redis client (pubsub + fallback)
    - redis: Synchronous Redis client (sync fallback)
    - valkey-glide / valkey-glide-sync: optional application client
    - pydantic: Data validation and configuration models
    - asyncio: Asynchronous I/O operations
    - typing: Type hints and annotations

Usage:
    from motet.core.distributed.redis_manager import UnifiedRedisManager, store_structured_data
    
    # Create manager
    manager = UnifiedRedisManager()
    
    # Store structured data
    await store_structured_data("service_name", "key", data, format_type="hash")
    
    # Get distributed lock
    lock = await acquire_distributed_lock("service_name", "lock_key", ttl_seconds=90)

    # Portal-aware client facade for sync command bodies
    client = get_portal_redis_client("service_name")
    client.hgetall("key")           # awaits the async client on a portal
    pipe = client.pipeline()        # buffers; one round trip on execute()
    pipe.sadd("s", "m").expire("s", 60)
    pipe.execute()

Notes:
    - Provides connection pooling for both sync and async operations
    - Includes event loop safe initialization and resource cleanup
    - Supports structured data storage with multiple format types (hash, json_string)
    - Includes distributed lock management with TTL and renewal; a renew is
      one script that extends the lock only while the caller still holds it
    - Provides centralized Redis operations to prevent data type inconsistencies
    - Supports automatic reconnection and comprehensive error handling
    - Integrates with distributed architecture for state management
    - Application get/set/hash/zset/BLPOP use redis-py unless
      MOTET_VALKEY_CLIENT=glide. Pub/Sub objects and pipelines stay on
      redis-py.
    - Sync GLIDE is one process-wide client. Adapter close / health-check
      eviction must not close it; a closed client is recreated on next use.
    - ``*_sync`` store/retrieve and lock helpers await the async client
      when a command portal is open. ``get_sync_client()`` stays redis-py
      for threads, boot, and tests.
    - Every pool gets an explicit read timeout (``REDIS_SOCKET_TIMEOUT``
      default, ``MOTET_REDIS_SOCKET_TIMEOUT`` override). redis-py 8 defaults
      socket_timeout to 5s at the connection level — below the 15s BLPOP
      park chunk and a Valkey BGSAVE pause.
    - ``get_portal_redis_client(client_id)`` returns a redis-py-shaped facade
      whose every op is portal-aware — the preferred way to write command-path
      Redis in sync code. Its ``pipeline()`` buffers commands and replays them
      as one round trip on ``execute()`` (MULTI/EXEC; ``pipeline(transaction=False)``
      for a plain pipeline). Pubsub, ``*scan_iter`` iterators,
      and WATCH/MULTI are not supported on the facade (use the async client
      directly or ``run_blocking_io``).
    - ``portal_redis_call(op, ...)`` is the one-op dual-path primitive the
      facade is built on: the operation runs as ``lambda client: ...`` on the
      async client (awaited on the Taskiq loop) under a portal and on the
      sync client otherwise.
    - ``disconnect_sockets`` closes live TCP without dropping pool objects
      or client wrappers so a quiesced process can reconnect in place.
    - When tenants' keys live apart from the platform's Valkey (each
      tenant's own Valkey, or a test instance that is not the platform's) or
      strict planes are on, every client handed out is a
      ``plane_router.RoutingClient`` over this manager's client and, per
      other URL, a manager of its own, dropped once nothing has used that
      URL for ten minutes (``idle_addresses``); when the test instance is the
      platform's Valkey the plain clients are handed out unchanged.
    - ``health_check_sync`` asks this manager's own Valkey only: a routing
      client's ``PING`` is the platform's, and a tenant's Valkey says nothing
      about this process.
"""


import asyncio
import os
import ssl
import weakref

from motet.core.constants import (
    DEFAULT_REDIS_URL,
    REDIS_MAX_CONNECTIONS,
    REDIS_PARK_HEADROOM,
    REDIS_PUBSUB_MAX_CONNECTIONS,
    REDIS_SOCKET_CONNECT_TIMEOUT,
    REDIS_SOCKET_TIMEOUT,
)
from motet.core.utils.env import env_float, env_int
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar, cast
import redis.asyncio as async_redis
import redis as sync_redis
import structlog
from motet.core.utils.redis_decode import decode_bytes

logger = structlog.get_logger(__name__)

from pydantic import BaseModel, Field


# A client the manager hands out: plain, or the routing client standing in for it.
_Client = TypeVar("_Client")


class RedisConfig(BaseModel):
    """Redis connection configuration."""
    url: str
    max_connections: int = REDIS_MAX_CONNECTIONS  # ≥ worker concurrency + short-op headroom
    pubsub_max_connections: int = REDIS_PUBSUB_MAX_CONNECTIONS
    retry_on_timeout: bool = True
    decode_responses: bool = True  # Fixed: Default to True to avoid bytes serialization issues
    socket_keepalive: bool = True
    socket_keepalive_options: Optional[Dict[str, Any]] = Field(default_factory=dict)


class UnifiedRedisManager:
    """
    Centralized Redis connection manager for all distributed services.
    
    Features:
    - Connection pooling for performance (both sync and async)
    - Event loop safe initialization
    - Consistent error handling
    - Automatic reconnection
    - Resource cleanup
    - Support for both synchronous and asynchronous clients
    """
    
    def __init__(self, config: Optional[RedisConfig] = None, *, route_planes: bool = True):
        from motet.core.workers.concurrency_primitives import WorkerLock

        from .idle_addresses import IdleAddresses
        from .plane_router import routing_enabled

        self.config = config or self._get_default_config()
        # Whether this manager's clients route by plane (``plane_router``), decided once: the
        # per-instance managers it opens for other planes never do, nor does a one-instance stack.
        self._route_planes = route_planes and routing_enabled()
        self._planes_lock = WorkerLock()
        self._routed: Dict[Tuple[str, str, int], Any] = {}
        self._instance_managers: Dict[str, "UnifiedRedisManager"] = {}
        # Every routing client handed out and still held, those dropped from ``_routed`` too.
        self._routers: "weakref.WeakSet[Any]" = weakref.WeakSet()
        self._addresses = IdleAddresses(self._drop_instance)
        self._async_connection_pool: Optional[async_redis.ConnectionPool] = None
        self._sync_connection_pool: Optional[sync_redis.ConnectionPool] = None
        self._pubsub_connection_pool: Optional[async_redis.ConnectionPool] = None
        self._async_clients: Dict[str, Any] = {}
        self._sync_clients: Dict[str, Any] = {}
        self._pubsub_clients: Dict[str, async_redis.Redis] = {}
        self._initialized = False
        self._valkey_backend = "redis"
        self._shared_sync_glide: Any = None
    
    @staticmethod
    def _resolve_max_connections(default: int = REDIS_MAX_CONNECTIONS) -> int:
        """Resolve command-pool size from MOTET_REDIS_MAX_CONNECTIONS."""
        return max(1, env_int("MOTET_REDIS_MAX_CONNECTIONS", default))

    @staticmethod
    def _resolve_pubsub_max_connections(default: int = REDIS_PUBSUB_MAX_CONNECTIONS) -> int:
        """Resolve pub/sub pool size from MOTET_REDIS_PUBSUB_MAX_CONNECTIONS."""
        return max(1, env_int("MOTET_REDIS_PUBSUB_MAX_CONNECTIONS", default))

    def _get_default_config(self) -> RedisConfig:
        """Get default Redis configuration from environment."""
        redis_url = os.getenv('MOTET_REDIS_URL', DEFAULT_REDIS_URL)
        return RedisConfig(
            url=redis_url,
            max_connections=self._resolve_max_connections(),
            pubsub_max_connections=self._resolve_pubsub_max_connections(),
            retry_on_timeout=True,
            decode_responses=True,  # Decode responses to strings for easier handling
            socket_keepalive=False,  # Disable keepalive to avoid socket option issues
            socket_keepalive_options={}
        )

    def _build_connection_kwargs(self, *, max_connections: int, decode_responses: bool) -> Dict[str, Any]:
        """Build shared redis-py pool kwargs."""
        ssl_params = self._get_ssl_params()
        connection_kwargs: Dict[str, Any] = {
            "max_connections": max_connections,
            "retry_on_timeout": self.config.retry_on_timeout,
            "decode_responses": decode_responses,
            "socket_keepalive": self.config.socket_keepalive,
            "socket_keepalive_options": self.config.socket_keepalive_options,
            "health_check_interval": 30,
        }
        # redis-py 8 defaults socket_timeout to 5s at the connection level
        # (even when the pool passes None). That is shorter than the 15s
        # task-control BLPOP park and a Valkey BGSAVE fork pause, so every
        # parked wait or stall-window read raises TimeoutError. Always set
        # an explicit read timeout above both.
        timeout_s = env_float("MOTET_REDIS_SOCKET_TIMEOUT", REDIS_SOCKET_TIMEOUT)
        connection_kwargs["socket_timeout"] = timeout_s
        connection_kwargs["socket_connect_timeout"] = env_float(
            "MOTET_REDIS_SOCKET_CONNECT_TIMEOUT", min(timeout_s, REDIS_SOCKET_CONNECT_TIMEOUT)
        )
        connection_kwargs.update(ssl_params)
        return connection_kwargs

    def _get_ssl_params(self) -> Dict[str, Any]:
        """TLS params for this manager's pools: from its own URL (another plane's Valkey may be plain ``redis://``)."""
        redis_url = self.config.url
        ssl_params = redis_ssl_params(redis_url)
        if ssl_params:
            logger.debug("SSL params for Redis", ssl_params=ssl_params, redis_url=redacted_url(redis_url))
        return ssl_params
    
    def initialize(self) -> None:
        """
        Initialize Redis connection pools (synchronous, event-loop safe).
        
        This method is synchronous and can be called from any context,
        including during module import or class construction.
        Creates both async and sync connection pools.
        """
        if self._initialized:
            return
            
        try:
            connection_kwargs = self._build_connection_kwargs(
                max_connections=self.config.max_connections,
                decode_responses=self.config.decode_responses,
            )
            pubsub_connection_kwargs = self._build_connection_kwargs(
                max_connections=self.config.pubsub_max_connections,
                decode_responses=self.config.decode_responses,
            )
            
            # Create async connection pool
            self._async_connection_pool = async_redis.ConnectionPool.from_url(
                self.config.url,
                **connection_kwargs
            )
            
            # Create sync connection pool
            self._sync_connection_pool = sync_redis.ConnectionPool.from_url(
                self.config.url,
                **connection_kwargs
            )

            # Dedicated async pool for long-lived pub/sub listeners (SSE, observers)
            self._pubsub_connection_pool = async_redis.ConnectionPool.from_url(
                self.config.url,
                **pubsub_connection_kwargs
            )
            
            from .glide_backend import resolve_valkey_client_backend

            self._valkey_backend = resolve_valkey_client_backend()
            self._initialized = True
            logger.info(
                "Redis connection pools initialized (async + sync + pubsub)",
                url=redacted_url(self.config.url),
                max_connections=self.config.max_connections,
                pubsub_max_connections=self.config.pubsub_max_connections,
                valkey_client=self._valkey_backend,
            )
            
        except Exception as e:
            logger.error("Redis connection pool initialization failed", error=str(e))
            raise
    
    def _routed_client(self, getter: str, client_id: str, plain: _Client, *, is_async: bool) -> _Client:
        """``plain`` itself on a one-instance stack; else a client that routes each call by plane."""
        if not self._route_planes:
            return plain
        from .plane_router import RoutingClient

        # Keyed by the plain client too: an async client rebuilt on a new event loop gets a new router.
        key = (getter, client_id, id(plain))
        routed = self._routed.get(key)
        if routed is None:
            with self._planes_lock:
                routed = self._routed.get(key)
                if routed is None:
                    routed = self._routed[key] = RoutingClient(
                        plain,
                        lambda url: getattr(self._instance_manager(url), getter)(client_id),
                        is_async=is_async,
                        platform_url=self.config.url,
                        on_use=lambda url: self._addresses.use(url, is_async=is_async),
                    )
                    self._routers.add(routed)
        return cast(_Client, routed)

    def reset_async_clients(self) -> None:
        """Drop the async clients and pools (this manager's and every other plane's): they are bound to one event loop."""
        for manager in (self, *list(self._instance_managers.values())):
            manager._async_clients.clear()
            manager._pubsub_clients.clear()
            manager._async_connection_pool = None
            manager._pubsub_connection_pool = None
            manager._initialized = False
        self._routed.clear()

    def _instance_manager(self, url: str) -> "UnifiedRedisManager":
        """The pools of another plane's Valkey at ``url`` (sized and configured as this manager's)."""
        manager = self._instance_managers.get(url)
        if manager is None:
            with self._planes_lock:
                manager = self._instance_managers.get(url)
                if manager is None:
                    manager = UnifiedRedisManager(self.config.model_copy(update={"url": url}), route_planes=False)
                    self._instance_managers[url] = manager
        manager.initialize()
        return manager

    def get_client(self, client_id: str = "default") -> async_redis.Redis:
        """
        Get an async Redis client instance (synchronous, event-loop safe).
        
        Args:
            client_id: Unique identifier for this client instance
            
        Returns:
            Async Redis client ready for async operations
        """
        if not self._initialized:
            self.initialize()
        
        if client_id not in self._async_clients:
            redis_client = async_redis.Redis(connection_pool=self._async_connection_pool)
            if self._valkey_backend == "glide":
                from .glide_backend import create_async_glide_adapter

                self._async_clients[client_id] = create_async_glide_adapter(
                    self.config.url,
                    decode_responses=True,
                    fallback=redis_client,
                )
            else:
                self._async_clients[client_id] = redis_client
        
        return self._routed_client("get_client", client_id, self._async_clients[client_id], is_async=True)
    
    def get_pubsub_client(self, client_id: str = "pubsub_default") -> async_redis.Redis:
        """
        Get an async Redis client backed by the dedicated pub/sub pool.

        Long-lived pub/sub listeners (SSE streams, event observers) must use this
        pool so they do not exhaust the command connection pool used by auth,
        command dispatch, and other short-lived operations.
        """
        if not self._initialized:
            self.initialize()

        if client_id not in self._pubsub_clients:
            if self._pubsub_connection_pool is None:
                raise RuntimeError("Pub/sub Redis connection pool is not initialized")
            self._pubsub_clients[client_id] = async_redis.Redis(
                connection_pool=self._pubsub_connection_pool
            )

        return self._routed_client("get_pubsub_client", client_id, self._pubsub_clients[client_id], is_async=True)
    
    def get_sync_client(self, client_id: str = "default") -> sync_redis.Redis:
        """
        Get a synchronous Redis client instance.
        
        Args:
            client_id: Unique identifier for this client instance
            
        Returns:
            Sync Redis client ready for synchronous operations
        """
        if not self._initialized:
            self.initialize()
        
        if client_id not in self._sync_clients:
            redis_client = sync_redis.Redis(connection_pool=self._sync_connection_pool)
            if self._valkey_backend == "glide":
                from .glide_backend import SyncGlideRedisAdapter

                self._sync_clients[client_id] = SyncGlideRedisAdapter(
                    self._ensure_shared_sync_glide(),
                    decode_responses=True,
                    fallback=redis_client,
                )
            else:
                self._sync_clients[client_id] = redis_client
        
        return self._routed_client("get_sync_client", client_id, self._sync_clients[client_id], is_async=False)
    
    def get_binary_client(self, client_id: str = "binary_default") -> async_redis.Redis:
        """
        Get an async Redis client instance configured for binary data.
        
        This client has decode_responses=False to handle binary data like MsgPack.
        
        Args:
            client_id: Unique identifier for this client instance
            
        Returns:
            Async Redis client configured for binary data operations
        """
        if not self._initialized:
            self.initialize()
        
        # Use a different key prefix to avoid conflicts with regular clients
        binary_client_id = f"binary_{client_id}"
        
        if binary_client_id not in self._async_clients:
            pool_kwargs = self._build_connection_kwargs(
                max_connections=self.config.max_connections,
                decode_responses=False,
            )
            binary_pool = async_redis.ConnectionPool.from_url(
                self.config.url,
                **pool_kwargs
            )
            
            redis_client = async_redis.Redis(connection_pool=binary_pool)
            if self._valkey_backend == "glide":
                from .glide_backend import create_async_glide_adapter

                self._async_clients[binary_client_id] = create_async_glide_adapter(
                    self.config.url,
                    decode_responses=False,
                    fallback=redis_client,
                )
            else:
                self._async_clients[binary_client_id] = redis_client
        
        return self._routed_client("get_binary_client", client_id, self._async_clients[binary_client_id], is_async=True)
    
    def get_sync_binary_client(self, client_id: str = "binary_default") -> sync_redis.Redis:
        """
        Get a synchronous Redis client instance configured for binary data.
        
        This client has decode_responses=False to handle binary data like MsgPack.
        
        Args:
            client_id: Unique identifier for this client instance
            
        Returns:
            Sync Redis client configured for binary data operations
        """
        if not self._initialized:
            self.initialize()
        
        # Use a different key prefix to avoid conflicts with regular clients
        binary_client_id = f"sync_binary_{client_id}"
        
        if binary_client_id not in self._sync_clients:
            pool_kwargs = self._build_connection_kwargs(
                max_connections=self.config.max_connections,
                decode_responses=False,
            )
            binary_pool = sync_redis.ConnectionPool.from_url(
                self.config.url,
                **pool_kwargs
            )
            
            redis_client = sync_redis.Redis(connection_pool=binary_pool)
            if self._valkey_backend == "glide":
                from .glide_backend import SyncGlideRedisAdapter

                self._sync_clients[binary_client_id] = SyncGlideRedisAdapter(
                    self._ensure_shared_sync_glide(),
                    decode_responses=False,
                    fallback=redis_client,
                )
            else:
                self._sync_clients[binary_client_id] = redis_client
        
        return self._routed_client("get_sync_binary_client", client_id, self._sync_clients[binary_client_id],
                                   is_async=False)

    def _evict_sync_glide_adapters(self) -> None:
        """Drop adapter wrappers after the shared GLIDE client is closed or replaced."""
        from .glide_backend import SyncGlideRedisAdapter

        for client_id in list(self._sync_clients.keys()):
            adapter = self._sync_clients[client_id]
            if isinstance(adapter, SyncGlideRedisAdapter):
                try:
                    adapter.close()
                except Exception as exc:
                    logger.warning("redis_glide_adapter_close_failed", client_id=client_id, error=str(exc))
                del self._sync_clients[client_id]
                self._forget_routers(client_id)
        for manager in list(self._instance_managers.values()):
            manager._evict_sync_glide_adapters()

    def _drop_instance(self, url: str, loop: Optional[asyncio.AbstractEventLoop]) -> None:
        """Drop the pools of another plane's Valkey at ``url`` and every router's client on them."""
        from .idle_addresses import close_pools

        with self._planes_lock:
            manager = self._instance_managers.pop(url, None)
            routers = list(self._routers)
        for client in routers:
            client.router.forget(url)
        if manager is None:
            return
        logger.info("valkey_address_dropped_idle", url=redacted_url(url))
        close_pools(
            [manager._sync_connection_pool, *(c.connection_pool for c in list(manager._sync_clients.values()))],
            [manager._async_connection_pool, manager._pubsub_connection_pool,
             *(c.connection_pool for c in list(manager._async_clients.values()))],
            loop,
        )

    def _forget_routers(self, client_id: str) -> None:
        """Drop the routers of ``client_id``'s sync client: a router of an evicted client would keep it."""
        with self._planes_lock:
            for stale in [k for k in self._routed if k[:2] in (("get_sync_client", client_id),
                                                               ("get_sync_binary_client", client_id))]:
                del self._routed[stale]

    def _ensure_shared_sync_glide(self) -> Any:
        """Return the process-wide sync GLIDE client, recreating it if closed."""
        from .glide_backend import create_sync_glide_client, glide_client_is_closed

        if self._shared_sync_glide is not None and not glide_client_is_closed(
            self._shared_sync_glide
        ):
            return self._shared_sync_glide
        if self._shared_sync_glide is not None:
            logger.warning("shared_sync_glide_closed_recreating")
            self._evict_sync_glide_adapters()
        self._shared_sync_glide = create_sync_glide_client(self.config.url)
        return self._shared_sync_glide
    
    async def health_check(self, client_id: str = "default") -> bool:
        """Check if Redis connection is healthy."""
        try:
            client = self.get_client(client_id)
            await client.ping()
            return True
        except Exception as e:
            logger.warning("Redis health check failed", client_id=client_id, error=str(e))
            return False
    
    def health_check_sync(self, client_id: str = "default") -> bool:
        """Check if synchronous Redis connection is healthy."""
        try:
            client = self.get_sync_client(client_id)
            client.ping()  # a routing client's reaches the platform's Valkey, and no tenant's
            return True
        except Exception as e:
            from motet.core.distributed.tenant_valkey_sleep import is_asleep_error

            if is_asleep_error(e):
                return True  # a gateway answering for a tenant Valkey that sleeps is up
            logger.warning("Redis sync health check failed", client_id=client_id, error=str(e))
            # Evict this adapter wrapper only. SyncGlideRedisAdapter.close()
            # must not close the process-wide GLIDE client.
            if client_id in self._sync_clients:
                try:
                    self._sync_clients[client_id].close()
                except Exception as exc:
                    logger.warning("redis_sync_client_close_failed", client_id=client_id, error=str(exc))
                del self._sync_clients[client_id]
                self._forget_routers(client_id)
            if self._valkey_backend == "glide":
                from .glide_backend import glide_client_is_closed

                if glide_client_is_closed(self._shared_sync_glide):
                    self._shared_sync_glide = None
                    self._evict_sync_glide_adapters()
            return False
    
    async def disconnect_sockets(self) -> None:
        """Close live TCP. Keep pools, clients, and ``_initialized``."""
        if self._async_connection_pool is not None:
            try:
                await self._async_connection_pool.disconnect()
            except Exception as e:
                logger.warning(
                    "redis_async_pool_disconnect_failed",
                    error=str(e),
                    error_type=type(e).__name__,
                )
        if self._pubsub_connection_pool is not None:
            try:
                await self._pubsub_connection_pool.disconnect()
            except Exception as e:
                logger.warning(
                    "redis_pubsub_pool_disconnect_failed",
                    error=str(e),
                    error_type=type(e).__name__,
                )
        if self._sync_connection_pool is not None:
            try:
                self._sync_connection_pool.disconnect()
            except Exception as e:
                logger.warning(
                    "redis_sync_pool_disconnect_failed",
                    error=str(e),
                    error_type=type(e).__name__,
                )
        for manager in list(self._instance_managers.values()):
            await manager.disconnect_sockets()
    
    async def scan_keys(self, pattern: str, client_id: str = "default", limit: Optional[int] = None) -> List[str]:
        """
        Scan Redis keys matching a pattern.
        
        Args:
            pattern: Redis key pattern to match (e.g., "cmd:meta:*")
            client_id: Redis client ID to use
            limit: Maximum number of keys to return (optional)
            
        Returns:
            List of matching keys
        """
        try:
            client = self.get_client(client_id)
            keys = []
            
            async for key in client.scan_iter(match=pattern, count=1000):
                keys.append(key)
                if limit and len(keys) >= limit:
                    break
            
            return keys
            
        except Exception as e:
            logger.warning("Redis key scan failed", pattern=pattern, error=str(e))
            return []
    
    def get_stats(self) -> Dict[str, Any]:
        """Get connection pool statistics."""
        if not self._async_connection_pool:
            return {"status": "not_initialized"}
        
        return {
            "status": "initialized",
            "max_connections": self.config.max_connections,
            "pubsub_max_connections": self.config.pubsub_max_connections,
            "active_clients": len(self._async_clients),
            "active_pubsub_clients": len(self._pubsub_clients),
            "client_ids": list(self._async_clients.keys()),
            "pubsub_client_ids": list(self._pubsub_clients.keys()),
            "redis_url": redacted_url(self.config.url),
            "valkey_client": self._valkey_backend,
        }


def warn_if_redis_pool_below_concurrency(
    *,
    max_connections: int,
    concurrency: int,
) -> bool:
    """Warn when the Redis pool cannot cover parked BLPOP plus short ops.

    Each parked waiter holds one connection from the shared async pool
    (command portal) or the sync pool (off-portal) for up to 15s BLPOP
    chunks. Those waiters can fill ``--max-async-tasks`` slots, so the
    pool must be ``concurrency + REDIS_PARK_HEADROOM`` (cancel EXISTS,
    result-done, sticky writes, hydrates). Returns True when undersized.
    Does not raise — sizing is a deploy concern.
    """
    if concurrency <= 0:
        return False
    needed = concurrency + REDIS_PARK_HEADROOM
    if max_connections >= needed:
        return False
    logger.warning(
        "redis_pool_undersized_for_worker_concurrency",
        max_connections=max_connections,
        worker_concurrency=concurrency,
        park_headroom=REDIS_PARK_HEADROOM,
        needed=needed,
        hint=(
            "Set MOTET_REDIS_MAX_CONNECTIONS to at least "
            f"--max-async-tasks + {REDIS_PARK_HEADROOM} so parked BLPOP "
            "waiters on the async pool do not starve cancel/result probes"
        ),
    )
    return True


# Global Redis manager instance
_redis_manager: Optional[UnifiedRedisManager] = None


def get_redis_manager() -> UnifiedRedisManager:
    """
    Get the global Redis manager instance.
    
    This function is synchronous and event-loop safe.
    It can be called from any context including module imports.
    """
    global _redis_manager
    
    if _redis_manager is None:
        _redis_manager = UnifiedRedisManager()
        _redis_manager.initialize()
    
    return _redis_manager


def get_redis_client(client_id: str = "default") -> async_redis.Redis:
    """
    Get an async Redis client instance (synchronous, event-loop safe).
    
    This is the main function that all services should use for async Redis access.
    
    Args:
        client_id: Unique identifier for this client (e.g., "worker_readiness", "state_registry")
        
    Returns:
        Async Redis client ready for async operations
    """
    manager = get_redis_manager()
    return manager.get_client(client_id)


def get_pubsub_redis_client(client_id: str = "pubsub_default") -> async_redis.Redis:
    """
    Get an async Redis client for long-lived pub/sub listeners.

    SSE streams and event observers should use this instead of get_redis_client()
    so command/auth traffic is not starved when many listeners are connected.
    """
    manager = get_redis_manager()
    return manager.get_pubsub_client(client_id)


def get_sync_redis_client(client_id: str = "default") -> sync_redis.Redis:
    """
    Get a synchronous Redis client instance.
    
    This is the main function that worker tasks should use for sync Redis access.
    
    Args:
        client_id: Unique identifier for this client (e.g., "worker_readiness", "state_registry")
        
    Returns:
        Sync Redis client ready for synchronous operations
    """
    manager = get_redis_manager()
    return manager.get_sync_client(client_id)


def get_binary_redis_client(client_id: str = "binary_default") -> async_redis.Redis:
    """
    Get an async Redis client instance configured for binary data.
    
    This client has decode_responses=False to handle binary data like MsgPack.
    Use this for services that need to store/retrieve binary data in Redis.
    
    Args:
        client_id: Unique identifier for this client (e.g., "command_data_manager", "binary_storage")
        
    Returns:
        Async Redis client configured for binary data operations
    """
    manager = get_redis_manager()
    return manager.get_binary_client(client_id)


def get_sync_binary_redis_client(client_id: str = "binary_default") -> sync_redis.Redis:
    """
    Get a synchronous Redis client instance configured for binary data.
    
    This client has decode_responses=False to handle binary data like MsgPack.
    Use this for worker tasks that need to store/retrieve binary data in Redis.
    
    Args:
        client_id: Unique identifier for this client (e.g., "command_data_manager", "binary_storage")
        
    Returns:
        Sync Redis client configured for binary data operations
    """
    manager = get_redis_manager()
    return manager.get_sync_binary_client(client_id)


def portal_redis_call(
    op: Callable[[Any], Any],
    *,
    client_id: str = "default",
    binary: bool = False,
    sync_client: Optional[Any] = None,
) -> Any:
    """Run one Redis operation, portal-aware.

    ``op`` receives a client and returns the operation result — a coroutine
    on the async client (including ``pipeline().execute()``), a plain value
    on the sync client. On a command portal ``op`` runs against the shared
    async client and is awaited on the Taskiq loop; otherwise it runs
    against ``sync_client`` (when given) or the registry sync client on
    this thread.

    Usage:
        portal_redis_call(lambda c: c.xadd(stream, fields), client_id="events")
    """
    from motet.core.workers.sync_portal import portal_call

    async def _async() -> Any:
        client = (
            get_binary_redis_client(client_id)
            if binary
            else get_redis_client(client_id)
        )
        return await op(client)

    def _sync() -> Any:
        client = sync_client
        if client is None:
            client = (
                get_sync_binary_redis_client(client_id)
                if binary
                else get_sync_redis_client(client_id)
            )
        return op(client)

    return portal_call(_async, _sync)


#: Client surfaces the portal facade cannot make portal-aware: pubsub and
#: blocking iterators hold the client across yields, and WATCH/MULTI
#: optimistic concurrency has no single-op shape (use ``run_blocking_io``).
_PORTAL_CLIENT_UNSUPPORTED = frozenset(
    {
        "pubsub",
        "scan_iter",
        "sscan_iter",
        "hscan_iter",
        "zscan_iter",
        "watch",
        "multi",
        "transaction",
        "monitor",
        "client",
        "connection_pool",
    }
)


class PortalPipeline:
    """Buffering pipeline for :class:`PortalRedisClient`.

    Commands queue locally and return ``self`` (chainable, like redis-py).
    ``execute()`` replays the queue as one portal-aware round trip: a real
    pipeline on the async client awaited on the Taskiq loop when a command
    portal is open, a sync pipeline otherwise. It is MULTI/EXEC unless
    ``transaction`` is False.
    """

    def __init__(self, client: "PortalRedisClient", *, transaction: bool = True) -> None:
        self._client = client
        self._transaction = transaction
        self._ops: List[Tuple[str, tuple, dict]] = []

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") or name in _PORTAL_CLIENT_UNSUPPORTED:
            raise AttributeError(
                f"PortalPipeline does not support '{name}'"
            )

        def _queue(*args: Any, **kwargs: Any) -> "PortalPipeline":
            self._ops.append((name, args, kwargs))
            return self

        return _queue

    def __len__(self) -> int:
        return len(self._ops)

    def execute(self, raise_on_error: bool = True) -> List[Any]:
        ops, self._ops = self._ops, []
        if not ops:
            return []

        def _op(c: Any) -> Any:
            pipe = c.pipeline() if self._transaction else c.pipeline(transaction=False)
            for name, args, kwargs in ops:
                getattr(pipe, name)(*args, **kwargs)
            return pipe.execute() if raise_on_error else pipe.execute(raise_on_error=False)

        return self._client.call(_op)


def redis_ssl_params(url: str) -> Dict[str, Any]:
    """redis-py's TLS options for ``url`` from the environment (``MOTET_REDIS_CA_CERT``,
    ``MOTET_REDIS_SSL_CERT_REQS``); none for a ``redis://`` URL. A direct client of the platform Valkey
    passes them so it connects as the manager's pools do (local Compose's self-signed ``redis-tls``)."""
    ssl_params: Dict[str, Any] = {}
    if not (url or "").startswith('rediss://'):
        return ssl_params
    ca_path = os.getenv('MOTET_REDIS_CA_CERT')
    if ca_path:
        ssl_params['ssl_ca_certs'] = ca_path
    cert_reqs = os.getenv('MOTET_REDIS_SSL_CERT_REQS')
    if cert_reqs:
        normalized = cert_reqs.upper()
        if normalized in {'NONE', 'OPTIONAL', 'REQUIRED'}:
            ssl_params['ssl_cert_reqs'] = getattr(ssl, f'CERT_{normalized}')
        else:
            ssl_params['ssl_cert_reqs'] = cert_reqs
    # For development with self-signed certs, disable hostname checking
    if cert_reqs and cert_reqs.upper() == 'NONE':
        ssl_params['ssl_check_hostname'] = False
    return ssl_params


def redacted_url(url: str) -> str:
    """``url`` with its password shown as ``***``.

    A platform or gateway URL carries its ElastiCache login, a seat's
    gateway URL its lease: log this, never the URL.
    """
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url or "")
    if not parts.password:
        return url or ""
    userinfo, host = parts.netloc.rsplit("@", 1)
    return urlunsplit(parts._replace(netloc=f"{userinfo.split(':', 1)[0]}:***@{host}"))


class PortalRedisClient:
    """redis-py-shaped facade whose every operation is portal-aware.

    Each method call runs through :func:`portal_redis_call`: on a Taskiq
    command portal it awaits the shared async client on the worker loop; off
    the portal it uses ``sync_client`` (when given) or the registry sync
    client for ``client_id``. Callers write ordinary redis-py code — no
    lambdas or dual-path plumbing — and helpers that accept a client
    (``hgetall_or_empty``, ``smembers_ids``, ``first_existing_key``) become
    portal-aware by being handed this client.

    ``pipeline()`` returns a :class:`PortalPipeline` that buffers commands
    and replays them as one round trip on ``execute()``.

    Not supported (raises ``AttributeError``): pubsub, ``*scan_iter``
    blocking iterators, and WATCH/MULTI transactions — those hold the client
    across control flow and must use the async client directly or
    ``run_blocking_io``.
    """

    def __init__(
        self,
        client_id: str = "default",
        *,
        binary: bool = False,
        sync_client: Optional[Any] = None,
    ) -> None:
        self._client_id = client_id
        self._binary = binary
        self._sync_client = sync_client

    def call(self, op: Callable[[Any], Any]) -> Any:
        """Run an arbitrary single-op callable portal-aware (escape hatch)."""
        return portal_redis_call(
            op,
            client_id=self._client_id,
            binary=self._binary,
            sync_client=self._sync_client,
        )

    def pipeline(self, transaction: bool = True) -> PortalPipeline:
        return PortalPipeline(self, transaction=transaction)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") or name in _PORTAL_CLIENT_UNSUPPORTED:
            raise AttributeError(
                f"PortalRedisClient does not support '{name}'"
            )

        def _method(*args: Any, **kwargs: Any) -> Any:
            return self.call(lambda c: getattr(c, name)(*args, **kwargs))

        _method.__name__ = name
        return _method


def get_portal_redis_client(
    client_id: str = "default",
    *,
    binary: bool = False,
    sync_client: Optional[Any] = None,
) -> PortalRedisClient:
    """Return a portal-aware Redis client facade for ``client_id``.

    Use this for command-path Redis in sync code: operations await the async
    client when a command portal is open and fall back to the sync client
    otherwise. ``sync_client`` pins the off-portal client (useful when a
    module holds its own client, e.g. for tests that patch it).
    """
    return PortalRedisClient(client_id, binary=binary, sync_client=sync_client)


async def redis_health_check(client_id: str = "default") -> bool:
    """Check Redis connection health."""
    manager = get_redis_manager()
    return await manager.health_check(client_id)


# Standardized Redis Data Access Patterns
# These methods enforce consistent data formats across all services

def encode_hash_fields(data: Dict[str, Any]) -> Dict[str, str]:
    """A dict as the string fields ``store_structured_data`` writes to a hash.

    ``None`` becomes ``"None"``, booleans ``"true"`` / ``"false"``, lists and
    dicts JSON, everything else ``str()``.
    """
    import json

    fields: Dict[str, str] = {}
    for k, v in data.items():
        if v is None:
            fields[k] = "None"
        elif isinstance(v, bool):
            fields[k] = "true" if v else "false"
        elif isinstance(v, (list, dict)):
            fields[k] = json.dumps(v)
        else:
            fields[k] = str(v)
    return fields


def decode_hash_fields(hash_data: Dict[Any, Any]) -> Dict[str, Any]:
    """Hash fields as ``retrieve_structured_data`` returns them: JSON, booleans and numbers parsed."""
    import json

    result: Dict[str, Any] = {}
    for k, v in hash_data.items():
        key_str = decode_bytes(k)
        val_str = decode_bytes(v)
        if val_str.startswith(('[', '{')):
            try:
                result[key_str] = json.loads(val_str)
            except json.JSONDecodeError:
                result[key_str] = val_str
        elif val_str.lower() in ('true', 'false'):
            result[key_str] = val_str.lower() == 'true'
        elif val_str.replace('.', '').replace('-', '').isdigit():
            try:
                result[key_str] = int(val_str) if '.' not in val_str else float(val_str)
            except ValueError:
                result[key_str] = val_str
        else:
            result[key_str] = val_str
    return result

async def store_structured_data(client_id: str, key: str, data: Dict[str, Any], 
                              format_type: str = "hash") -> None:
    """
    Store structured data with consistent format.
    
    Args:
        client_id: Redis client identifier
        key: Redis key
        data: Data to store
        format_type: "hash" (default) or "json_string"
    """
    import json
    
    client = get_redis_client(client_id)
    
    if format_type == "hash":
        await client.hset(key, mapping=encode_hash_fields(data))  # type: ignore[misc]
    
    elif format_type == "json_string":
        await client.set(key, json.dumps(data))  # type: ignore[misc]
    
    else:
        raise ValueError(f"Unsupported format_type: {format_type}")


async def retrieve_structured_data(client_id: str, key: str, 
                                 format_type: str = "hash") -> Optional[Dict[str, Any]]:
    """
    Retrieve structured data with consistent format.
    
    Args:
        client_id: Redis client identifier  
        key: Redis key
        format_type: "hash" (default) or "json_string"
        
    Returns:
        Parsed data dictionary or None if not found
    """
    import json
    
    client = get_redis_client(client_id)
    
    if format_type == "hash":
        data: Dict[str, Any] = await client.hgetall(key)  # type: ignore[assignment]
        if not data:
            return None
        return decode_hash_fields(data)
    
    elif format_type == "json_string":
        raw: Optional[str] = await client.get(key)  # type: ignore[assignment]
        if not raw:
            return None
        return json.loads(raw)
    
    else:
        raise ValueError(f"Unsupported format_type: {format_type}")


def store_structured_data_sync(client_id: str, key: str, data: Dict[str, Any], 
                              format_type: str = "hash") -> None:
    """
    Synchronous version of store_structured_data for worker tasks.
    Uses UnifiedRedisManager for consistent connection management.
    On a command portal this awaits the async client.
    """
    from motet.core.workers.sync_portal import portal_call

    def _blocking() -> None:
        _store_structured_data_blocking(client_id, key, data, format_type)

    portal_call(
        lambda: store_structured_data(client_id, key, data, format_type),
        _blocking,
    )


def _store_structured_data_blocking(
    client_id: str, key: str, data: Dict[str, Any], format_type: str
) -> None:
    import json

    sync_client = get_sync_redis_client(client_id)
    
    if format_type == "hash":
        sync_client.hset(key, mapping=encode_hash_fields(data))
    
    elif format_type == "json_string":
        sync_client.set(key, json.dumps(data))
    
    else:
        raise ValueError(f"Unsupported format_type: {format_type}")


def retrieve_structured_data_sync(client_id: str, key: str, 
                                format_type: str = "hash") -> Optional[Dict[str, Any]]:
    """
    Synchronous version of retrieve_structured_data for worker tasks.
    Uses UnifiedRedisManager for consistent connection management.
    On a command portal this awaits the async client.
    """
    from motet.core.workers.sync_portal import portal_call

    return portal_call(
        lambda: retrieve_structured_data(client_id, key, format_type),
        lambda: _retrieve_structured_data_blocking(client_id, key, format_type),
    )


def _retrieve_structured_data_blocking(
    client_id: str, key: str, format_type: str
) -> Optional[Dict[str, Any]]:
    import json

    sync_client = get_sync_redis_client(client_id)
    
    if format_type == "hash":
        hash_data: Dict[str, str] = sync_client.hgetall(key)  # type: ignore[assignment]
        if not hash_data:
            return None
        return decode_hash_fields(hash_data)
    
    elif format_type == "json_string":
        raw_val: Optional[str] = sync_client.get(key)  # type: ignore[assignment]
        if not raw_val:
            return None
        return json.loads(raw_val)
    
    else:
        raise ValueError(f"Unsupported format_type: {format_type}")


# Distributed Lock Management
# Atomic check-and-delete for DistributedLock.release. A module constant so
# the Valkey gateway can put its SHA1 on the seats' script allowlist.
RELEASE_LOCK_SCRIPT = """
            if redis.call("GET", KEYS[1]) == ARGV[1] then
                return redis.call("DEL", KEYS[1])
            else
                return 0
            end
            """

# Renew only while the caller still holds the lock, in one step: a GET then
# EXPIRE could extend a lock another holder took between the two.
RENEW_LOCK_SCRIPT = """
            if redis.call("GET", KEYS[1]) == ARGV[1] then
                return redis.call("EXPIRE", KEYS[1], ARGV[2])
            else
                return 0
            end
            """


class DistributedLock:
    """
    Redis-based distributed lock with TTL and automatic renewal.
    
    This class provides a standardized way to implement distributed locks
    across the Motet system, ensuring consistent behavior and error handling.
    """
    
    def __init__(self, client_id: str, lock_key: str, ttl_seconds: int = 90):
        self.client_id = client_id
        self.lock_key = lock_key
        self.ttl_seconds = ttl_seconds
        self.lock_value = None
        self._acquired = False
    
    async def acquire(self, lock_value: Optional[str] = None) -> bool:
        """
        Acquire the distributed lock.
        
        Args:
            lock_value: Value to store in the lock (defaults to current process PID)
            
        Returns:
            True if lock was acquired, False otherwise
        """
        import os
        
        if lock_value is None:
            lock_value = str(os.getpid())
        
        self.lock_value = lock_value
        
        try:
            client = get_redis_client(self.client_id)
            
            # Try to acquire lock with TTL
            acquired = await client.set(
                self.lock_key,
                lock_value,
                nx=True,  # Only set if not exists
                ex=self.ttl_seconds  # TTL in seconds
            )
            
            self._acquired = bool(acquired)
            return self._acquired
            
        except Exception as e:
            import structlog
            logger = structlog.get_logger(__name__)
            logger.error("Failed to acquire distributed lock",
                        client_id=self.client_id,
                        lock_key=self.lock_key,
                        lock_value=lock_value,
                        error=str(e))
            return False
    
    def acquire_sync(self, lock_value: Optional[str] = None) -> bool:
        """
        Synchronous version of acquire for worker tasks.
        On a command portal this awaits the async client.
        """
        from motet.core.workers.sync_portal import portal_call

        return portal_call(
            lambda: self.acquire(lock_value),
            lambda: self._acquire_blocking(lock_value),
        )

    def _acquire_blocking(self, lock_value: Optional[str] = None) -> bool:
        import os
        
        if lock_value is None:
            lock_value = str(os.getpid())
        
        self.lock_value = lock_value
        
        try:
            sync_client = get_sync_redis_client(self.client_id)
            
            acquired = sync_client.set(
                self.lock_key,
                lock_value,
                nx=True,
                ex=self.ttl_seconds
            )
            
            self._acquired = bool(acquired)
            return self._acquired
            
        except Exception as e:
            import structlog
            logger = structlog.get_logger(__name__)
            logger.error("Failed to acquire distributed lock (sync)",
                        client_id=self.client_id,
                        lock_key=self.lock_key,
                        lock_value=lock_value,
                        error=str(e))
            return False
    
    async def renew(self) -> bool:
        """
        Renew the lock TTL if we still hold it.
        
        Returns:
            True if lock was renewed, False otherwise
        """
        if not self._acquired or not self.lock_value:
            return False
        
        try:
            client = get_redis_client(self.client_id)
            renewed = await client.eval(  # type: ignore[misc]
                RENEW_LOCK_SCRIPT, 1, self.lock_key, self.lock_value, int(self.ttl_seconds)
            )
            if renewed:
                return True
            self._acquired = False
            return False
                
        except Exception as e:
            import structlog
            logger = structlog.get_logger(__name__)
            logger.error("Failed to renew distributed lock",
                        client_id=self.client_id,
                        lock_key=self.lock_key,
                        lock_value=self.lock_value,
                        error=str(e))
            return False
    
    def renew_sync(self) -> bool:
        """Synchronous renew. On a command portal this awaits the async client."""
        from motet.core.workers.sync_portal import portal_call

        return portal_call(self.renew, self._renew_blocking)

    def _renew_blocking(self) -> bool:
        if not self._acquired or not self.lock_value:
            return False
        
        try:
            sync_client = get_sync_redis_client(self.client_id)
            renewed = sync_client.eval(RENEW_LOCK_SCRIPT, 1, self.lock_key, self.lock_value, int(self.ttl_seconds))
            if renewed:
                return True
            self._acquired = False
            return False
                
        except Exception as e:
            import structlog
            logger = structlog.get_logger(__name__)
            logger.error("Failed to renew distributed lock (sync)",
                        client_id=self.client_id,
                        lock_key=self.lock_key,
                        lock_value=self.lock_value,
                        error=str(e))
            return False
    
    async def release(self) -> bool:
        """
        Release the lock if we hold it.
        
        Returns:
            True if lock was released, False otherwise
        """
        if not self._acquired or not self.lock_value:
            return False
        
        try:
            client = get_redis_client(self.client_id)
            
            # Use Lua script for atomic check-and-delete
            lua_script = RELEASE_LOCK_SCRIPT
            
            result = await client.eval(lua_script, 1, self.lock_key, self.lock_value)  # type: ignore[misc]
            
            if result:
                self._acquired = False
                return True
            else:
                return False
                
        except Exception as e:
            import structlog
            logger = structlog.get_logger(__name__)
            logger.error("Failed to release distributed lock",
                        client_id=self.client_id,
                        lock_key=self.lock_key,
                        lock_value=self.lock_value,
                        error=str(e))
            return False
    
    def release_sync(self) -> bool:
        """
        Synchronous version of release for worker tasks.
        On a command portal this awaits the async client.
        """
        from motet.core.workers.sync_portal import portal_call

        return portal_call(self.release, self._release_blocking)

    def _release_blocking(self) -> bool:
        if not self._acquired or not self.lock_value:
            return False
        
        try:
            sync_client = get_sync_redis_client(self.client_id)
            
            lua_script = RELEASE_LOCK_SCRIPT
            
            result = sync_client.eval(lua_script, 1, self.lock_key, self.lock_value)
            
            if result:
                self._acquired = False
                return True
            else:
                return False
                
        except Exception as e:
            import structlog
            logger = structlog.get_logger(__name__)
            logger.error("Failed to release distributed lock (sync)",
                        client_id=self.client_id,
                        lock_key=self.lock_key,
                        lock_value=self.lock_value,
                        error=str(e))
            return False
    
    @property
    def is_acquired(self) -> bool:
        """Check if the lock is currently acquired by this instance."""
        return self._acquired


# Convenience functions for distributed locks
def create_distributed_lock(client_id: str, lock_key: str, ttl_seconds: int = 90) -> DistributedLock:
    """
    Create a distributed lock instance.
    
    Args:
        client_id: Redis client identifier
        lock_key: Key for the lock in Redis
        ttl_seconds: Time-to-live for the lock in seconds
        
    Returns:
        DistributedLock instance
    """
    return DistributedLock(client_id, lock_key, ttl_seconds)


async def acquire_distributed_lock(client_id: str, lock_key: str, 
                                 lock_value: Optional[str] = None, ttl_seconds: int = 90) -> Optional[DistributedLock]:
    """
    Convenience function to create and acquire a distributed lock.
    
    Args:
        client_id: Redis client identifier
        lock_key: Key for the lock in Redis
        lock_value: Value to store in the lock (defaults to current PID)
        ttl_seconds: Time-to-live for the lock in seconds
        
    Returns:
        DistributedLock instance if acquired, None if failed
    """
    lock = create_distributed_lock(client_id, lock_key, ttl_seconds)
    
    if await lock.acquire(lock_value):
        return lock
    else:
        return None


def acquire_distributed_lock_sync(client_id: str, lock_key: str, 
                                lock_value: Optional[str] = None, ttl_seconds: int = 90) -> Optional[DistributedLock]:
    """
    Synchronous convenience function to create and acquire a distributed lock.
    """
    lock = create_distributed_lock(client_id, lock_key, ttl_seconds)
    
    if lock.acquire_sync(lock_value):
        return lock
    else:
        return None


# Export the main functions
__all__ = [
    'UnifiedRedisManager',
    'RedisConfig', 
    'get_redis_manager',
    'get_redis_client',
    'get_pubsub_redis_client',
    'get_sync_redis_client',
    'get_portal_redis_client',
    'PortalRedisClient',
    'PortalPipeline',
    'redis_health_check',
    # Standardized data access patterns
    'store_structured_data',
    'retrieve_structured_data', 
    'store_structured_data_sync',
    'retrieve_structured_data_sync',
    # Distributed lock management
    'DistributedLock',
    'create_distributed_lock',
    'acquire_distributed_lock',
    'acquire_distributed_lock_sync'
]


# --- snapshot hygiene (ADR-0154 obligation 4) ---
from motet.core.distributed.snapshot_state import register_snapshot_unsafe  # noqa: E402


async def _drop_for_snapshot() -> bool:
    """Close every socket this manager holds and forget it; the next use rebuilds it."""
    global _redis_manager
    manager, _redis_manager = _redis_manager, None
    if manager is None:
        return False
    try:
        await manager.disconnect_sockets()
    except Exception as exc:
        logger.warning("redis_manager_disconnect_failed_at_snapshot", error=str(exc))
    return True


register_snapshot_unsafe("redis_manager", _drop_for_snapshot)
