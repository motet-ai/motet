"""
Motet - Core MotetStack Implementation

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    Core MotetStack class that provides the main interface for the distributed AI framework.
    Handles memory management, tool registry, vector stores, and orchestration coordination.

Dependencies:
    - Orchestration and agent modules
    - Memory management (Redis, in-memory, vector stores)
    - Tool registry
    - Embedding service when vector memory is enabled

Usage:
    from motet.core.stack import MotetStack
    
    stack = MotetStack()
    response = await stack.chat(messages)

Notes:
    - Supports multiple memory backends (Redis, in-memory, vector stores)
    - When ``enable_vector_memory`` is true, pass ``embedding_fn`` (rows, as documents),
      ``query_embedding_fn`` (questions, under the model's query prompt) and
      ``embedding_dim`` from the worker embedding service so Valkey LTM does not load
      SentenceTransformer locally. If omitted, MotetStack builds an EmbeddingService from config
      (sibling topology when MOTET_EMBEDDING_ENDPOINT is set).
    - ``build_memory_vector_store`` is the one constructor of that store;
      worker seats call it on each wake (``motet.core.seat.entry``).
    - Integrates with distributed orchestration system
    - Redis memory backend always constructs RedisStore. A missing process
      tenant uses a template prefix; MemoryManager re-scopes per command.
    - A memory or vector store that is on but fails to build is broken, not
      off: the attribute stays None and ``memory_error`` / ``vector_error``
      says why (logged ``memory_init_failed`` / ``vector_init_failed``).
      The memory manager raises on a long-term write or recall while
      ``vector_error`` is set; with vector memory off (no error) facts are
      stored in KV only.
    - Includes turn counter for conversation tracking
"""

from __future__ import annotations

from motet.core.distributed.tenant_keys import normalize_tenant_id
from typing import Any, Callable, List, Optional

from .config import Config, own_config
from .memory import store_registry
from .memory.manager import MemoryManager
from .types import Message, Response
from .orchestration.orchestrator import DistributedOrchestrator, OrchestrationConfig
from .tools import registry as _tool_registry
from .constants import DEFAULT_REDIS_URL

# Process-level RedisStore is a client + encryption template. Workers do not
# carry a product tenant on Config (assignment is routing). MemoryManager
# rebuilds the key prefix from MotetContext.tenant_id on each operation.
_STACK_MEMORY_TEMPLATE_TENANT = "_stack"


def build_memory_vector_store(
    config: Config,
    *,
    embedding_fn: Callable[..., Any],
    embedding_dim: Optional[int],
    query_embedding_fn: Optional[Callable[..., Any]] = None,
) -> Any:
    """The long-term memory vector store (Valkey Search) for ``config``.

    ``MotetStack`` builds it at construction; a worker seat builds it on each
    wake, once it has the wake's Valkey and embedding endpoints.
    """
    return store_registry.build(
        "vector",
        "valkey",
        index_name=getattr(config, "memory_vector_valkey_index", None),
        key_prefix=getattr(config, "memory_vector_valkey_prefix", None),
        redis_client_id=getattr(config, "memory_vector_redis_client_id", "memory_vector_valkey"),
        enable_embedding_cache=getattr(config, "enable_embedding_cache", True),
        enable_result_cache=getattr(config, "enable_result_cache", False),
        embedding_fn=embedding_fn,
        query_embedding_fn=query_embedding_fn,
        embedding_dim=embedding_dim,
    )


def _log_store_init_failed(event: str, exc: Exception) -> None:
    """Log a memory or vector store that failed to start (an error: the store is on but missing)."""
    import structlog

    structlog.get_logger(__name__).error(event, error=str(exc), error_type=type(exc).__name__, exc_info=True)


class MotetStack:
    def __init__(
        self,
        config: Config | None = None,
        *,
        embedding_fn: Optional[Callable[..., Any]] = None,
        embedding_dim: Optional[int] = None,
        query_embedding_fn: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.config = config or own_config()
        
        # Make tool registry available to reasoning strategies
        self.tool_registry = _tool_registry
        self.memory_error: Optional[str] = None
        if self.config.enable_memory:
            try:
                mem_backend = getattr(self.config, "memory_backend", "inmemory") or "inmemory"
                if mem_backend == "redis" and self.config.redis_url:
                    # Use UnifiedRedisManager for the shared connection pool
                    from .distributed.redis_manager import get_redis_manager
                    redis_manager = get_redis_manager()
                    # Use sync binary client for memory operations (decode_responses=False for manual decoding)
                    # Binary client required because RedisStore expects raw bytes (redis_store.py:73)
                    client = redis_manager.get_sync_binary_client("memory_store")
                    
                    # Multi-motet/multi-tenant isolation (ADR-0027)
                    project_id = getattr(self.config, "project_id", None) or "default"
                    tenant_id = normalize_tenant_id(getattr(self.config, "tenant_id", None))
                    self.memory = store_registry.build(
                        "memory",
                        "redis",
                        redis_client=client,
                        project_id=project_id,
                        tenant_id=tenant_id or _STACK_MEMORY_TEMPLATE_TENANT,
                    )  # type: ignore[arg-type]
                else:
                    ttl = getattr(self.config, "memory_ttl_seconds", None)
                    self.memory = store_registry.build("memory", "inmemory", ttl_seconds=ttl)
            except Exception as exc:
                # Broken, not off: no store, and every memory operation says why.
                self.memory = None
                self.memory_error = f"{type(exc).__name__}: {exc}"
                _log_store_init_failed("memory_init_failed", exc)
        else:
            self.memory = None
        # Optional vector memory (Valkey Search only - ADR-0092). None with no
        # vector_error is "off"; None with vector_error is "on but broken", and
        # the memory manager refuses long-term writes and recall then.
        self.vector = None
        self.vector_error: Optional[str] = None
        if getattr(self.config, "enable_vector_memory", False):
            try:
                # ADR-0107: never fall back to in-image SentenceTransformer when the
                # caller omitted embedding_fn (API process, ad-hoc stacks). Build the
                # shared EmbeddingService from config/env (sibling server in compose).
                if embedding_fn is None:
                    from .embedding import create_embedding_service

                    embedding_service = create_embedding_service(
                        default_model=self.config.embedding_model,
                        topology=getattr(self.config, "embedding_topology", None),
                        endpoint=getattr(self.config, "embedding_endpoint", None),
                        request_timeout_seconds=getattr(
                            self.config, "embedding_request_timeout_seconds", None
                        ),
                        max_attempts=getattr(self.config, "embedding_request_max_attempts", None),
                        retry_backoff_seconds=getattr(
                            self.config, "embedding_retry_backoff_seconds", None
                        ),
                        circuit_breaker_failure_threshold=getattr(
                            self.config,
                            "embedding_circuit_breaker_failure_threshold",
                            None,
                        ),
                        circuit_breaker_recovery_timeout_seconds=getattr(
                            self.config,
                            "embedding_circuit_breaker_recovery_timeout_seconds",
                            None,
                        ),
                        max_batch_size=getattr(self.config, "embedding_request_max_batch", None),
                        batch_timeout_seconds=getattr(self.config, "embedding_batch_timeout_seconds", None),
                    )
                    embedding_fn = embedding_service.embed
                    query_embedding_fn = embedding_service.embed_query
                    embedding_dim = embedding_service.get_embedding_dimension()

                self.vector = build_memory_vector_store(
                    self.config, embedding_fn=embedding_fn, embedding_dim=embedding_dim,
                    query_embedding_fn=query_embedding_fn,
                )
            except Exception as exc:
                self.vector = None
                self.vector_error = f"{type(exc).__name__}: {exc}"
                _log_store_init_failed("vector_init_failed", exc)
        # Orchestrator (mandatory) - Always distributed
        import os
        
        # Always use Redis URL from environment (defaults to standard Redis port)
        redis_url = os.getenv('MOTET_REDIS_URL', DEFAULT_REDIS_URL)
        
        # Create orchestrator configuration (always distributed)
        orchestrator_config = OrchestrationConfig(
            enable_observers=bool(getattr(self.config, "events_enabled", True))
        )
        
        # Initialize the unified orchestrator (always distributed)
        self.orchestrator = DistributedOrchestrator(
            redis_url=redis_url,
            config=orchestrator_config
        )
        
        # Initialize the orchestrator
        from .utils.async_helpers import run_async_safe
        try:
            run_async_safe(self.orchestrator.initialize(self))
        except Exception as e:
            import structlog

            # A stack whose orchestrator did not initialize cannot run a turn; fail here, not on the first chat.
            structlog.get_logger().error("orchestrator_init_failed", error=str(e), error_type=type(e).__name__,
                                         exc_info=True)
            raise
        
        from motet.core.distributed.redis_manager import redacted_url

        print(f"Stack initialized with Orchestrator (distributed mode, redis_url={redacted_url(redis_url)})")
        # Memory manager
        try:
            self.memory_manager = MemoryManager(self)
        except Exception:
            self.memory_manager = None
        _tool_registry.set_config(self.config)

    async def chat(self, messages: List[Message], context: Optional[dict] = None) -> Response:
        # Initialize orchestrator if not already done
        if not hasattr(self.orchestrator, '_initialized'):
            await self.orchestrator.initialize(self)
            self.orchestrator._initialized = True
        
        # Use the orchestrator's native run method with context
        return await self.orchestrator.run(self, messages, context=context)

    # removed: store_last_user_message now handled in orchestrator


__all__ = ["MotetStack"]


