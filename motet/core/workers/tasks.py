"""
Motet - Tasks

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    Worker context construction and function-discovery catalog adoption.
    Taskiq task modules register from here so one import loads the worker
    surface. Boot refuses a worker with no assignment, so a worker context
    is the platform's, a tenant seat's or a blank seat's. A tenant seat
    opens a tenant-scoped discovery store over the materialized {tenant}:fd:
    catalog and adopts it without writing (``ensure_tenant_index``).
    Blank-pool workers skip discovery until claimed
    (activate_tenant_discovery_store installs the store).

Dependencies:
    - typing: Type hints and annotations
    - Base interfaces and implementations
    - motet.core.commands.distributed: eager built-in command registration
      before the tenant catalog is adopted

Usage:
    from motet.core.workers.tasks import reconcile_function_discovery

    reconcile_function_discovery(worker_id)   # adopt the published discovery catalog

Notes:
    - Provides core functionality
    - Integrates with distributed architecture
    - What a worker serves and implements comes from its image target and
      kind (``components.this_worker_components``), never from probes
    - The platform (lifecycle) worker registers every built-in command at
      boot and checks the platform command set
      (``platform_commands.check_platform_commands``), so the modules its
      first command imports are loaded with the rest of its code. It builds
      no discovery store; it publishes the built-in tools, workflows and
      commands as the platform catalog's source ``builtin:core`` in the
      background (``builtin_catalog``), which tenant catalogs copy. Its boot
      then, on a background thread, starts each lost tenant Valkey again
      (``tenant_valkeys.restart_lost_here``), ensures the operator's and
      the seeded tenants' domains, and ensures tenant search indexes
    - Built-in command types are registered before the tenant catalog is
      adopted, so the seat's command registry matches the catalog's commands.
    - Workers never add or delete discovery documents incrementally; source
      publishers own them. ``reconcile_function_discovery`` runs from worker
      initialization after bundle catch-up and adopts the published catalog.
    - ``adopt_prewarmed_worker_graph`` lets the same process reuse a MotetStack
      built before Taskiq listen (no second construct, no embedding-dimension
      HTTP). Redis readiness and context assembly still run at listen.
"""


from __future__ import annotations

import os
import time
import socket
from typing import Any, Dict, Optional
import structlog

from motet.core.utils.env import env_flag
from motet.core.constants import DEFAULT_FUNCTION_DISCOVERY_PERSIST_DIR

# Structured logger
logger = structlog.get_logger(__name__)

# Debug gating for high-volume worker startup logs.
DEBUG_WORKER_STARTUP = env_flag("MOTET_DEBUG_WORKER_STARTUP")


def _startup_log(message: str, **kwargs: Any) -> None:
    """
    Log worker-startup diagnostics without spamming production logs.

    When MOTET_DEBUG_WORKER_STARTUP=true, logs at INFO; otherwise logs at DEBUG.
    """
    if DEBUG_WORKER_STARTUP:
        logger.info(message, **kwargs)
    else:
        logger.debug(message, **kwargs)

# Process-aware worker context cache - each process gets its own cached context
# This avoids expensive re-initialization of MotetStack, MCP servers, and tool registry on every command
_worker_context_cache = {}  # PID -> context mapping

# Optional graph built before Taskiq listen (Firecracker golden image). Context
# init still runs Redis/readiness work; it reuses this stack instead of
# constructing MotetStack and probing the embedding sibling for dimension.
_prewarmed_stack: Any = None
_prewarmed_embedding_service: Any = None


def adopt_prewarmed_worker_graph(
    stack: Any,
    *,
    embedding_service: Any = None,
) -> None:
    """Reuse a MotetStack built in-process before the worker listen loop."""
    global _prewarmed_stack, _prewarmed_embedding_service
    _prewarmed_stack = stack
    _prewarmed_embedding_service = embedding_service


def get_usable_cached_worker_context(pid: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Return this process's cached context when it serves something and has no error."""
    ctx = _worker_context_cache.get(pid if pid is not None else os.getpid())
    if not ctx or ctx.get("error"):
        return None
    if not (ctx.get("serves") or []):
        return None
    return ctx


def refresh_cached_components() -> None:
    """Recompute this process's cached ``serves`` / ``implements`` after a wake changed its kind.

    A bundle seat learns its bundle, and a media seat its kind, from the
    wake payload; registration then advertises what the cached context says.
    """
    from motet.core.workers.components import this_worker_components

    ctx = _worker_context_cache.get(os.getpid())
    if isinstance(ctx, dict):
        implements, served = this_worker_components()
        ctx["serves"] = sorted(served)
        ctx["implements"] = sorted(implements)

# Active function-discovery store holder (ADR-0151). Discovery callbacks
# resolve the store through this holder so a warm-pool checkout can swap in a
# tenant-scoped store without re-registering MCP/workflow callbacks.
_active_function_discovery_store: Optional[Any] = None


def set_active_function_discovery_store(store: Optional[Any]) -> None:
    """Install the store that discovery callbacks should write to."""
    global _active_function_discovery_store
    _active_function_discovery_store = store


def get_active_function_discovery_store() -> Optional[Any]:
    """The store discovery callbacks write to (None on a blank pool worker)."""
    return _active_function_discovery_store


def reconcile_function_discovery(worker_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    Adopt the published discovery catalog. Workers do not embed or delete.

    Local registry inventories are not deletion authority. Source publishers
    own additions and removals. Returns adopt stats, or None when no store
    is active (blank checkout-pool worker).
    """
    store = get_active_function_discovery_store()
    if store is None:
        return None
    ctx = _worker_context_cache.get(os.getpid()) or {}
    outcome = store.adopt_published_catalog()
    stats = {"adopted": 1 if outcome == "adopted" else 0, "outcome": outcome}
    logger.info(
        "function_discovery_adopted",
        worker_id=worker_id or ctx.get("worker_id"),
        tenant_id=getattr(store, "tenant_id", None),
        **stats,
    )
    return stats


# Phase timing of the most recent activate_tenant_discovery_store call in
# this process; claim_tenant_assignment copies it into its step timings.
_last_discovery_activate_phase_seconds: Dict[str, float] = {}


def activate_tenant_discovery_store(tenant_id: str) -> str:
    """
    Build and install the tenant-scoped discovery store on a claimed worker.

    Called by ``worker_assignment.claim_tenant_assignment`` after a blank
    checkout-pool worker flips to a tenant. Adopts (or materializes via Redis
    COPY) the tenant catalog, swaps the active store used by discovery
    callbacks, and updates the cached worker context. Returns the
    ``ensure_tenant_index`` outcome.
    """
    ctx = _worker_context_cache.get(os.getpid())
    if not ctx:
        raise RuntimeError("activate_tenant_discovery_store: worker context not initialized")
    embedding_service = ctx.get("embedding_service")
    if embedding_service is None:
        raise RuntimeError("activate_tenant_discovery_store: embedding service unavailable")

    from ..tools.function_discovery_vector_store import FunctionDiscoveryVectorStore
    from ..workflow import WorkflowRegistry
    from ..distributed.redis_manager import acquire_distributed_lock_sync
    from motet.core.commands.distributed import DistributedCommand

    phase_seconds: Dict[str, float] = {}

    phase_started = time.monotonic()
    DistributedCommand._ensure_commands_registered()
    phase_seconds["commands_registered"] = round(time.monotonic() - phase_started, 3)

    persist_dir = (
        os.getenv("MOTET_FUNCTION_DISCOVERY_PERSIST_DIR")
        or DEFAULT_FUNCTION_DISCOVERY_PERSIST_DIR
    )
    phase_started = time.monotonic()
    embedding_dim = embedding_service.get_embedding_dimension()
    phase_seconds["embedding_dimension"] = round(time.monotonic() - phase_started, 3)

    phase_started = time.monotonic()
    from motet.core.config import get_config

    store = FunctionDiscoveryVectorStore(
        persist_dir=persist_dir,
        embedding_model=get_config().embedding_model,
        embedding_fn=embedding_service.embed,
        query_embedding_fn=embedding_service.embed_query,
        embedding_dim=embedding_dim,
        enable_embedding_cache=True,
        enable_result_cache=True,
        tenant_id=tenant_id,
    )
    phase_seconds["store_construct"] = round(time.monotonic() - phase_started, 3)

    phase_started = time.monotonic()
    outcome = store.ensure_tenant_index(
        ctx["tool_registry"],
        WorkflowRegistry,
        lock_factory=lambda: acquire_distributed_lock_sync(
            "function_discovery_startup",
            store.writer_lock_key,
            ttl_seconds=120,
        ),
    )
    phase_seconds["ensure_tenant_index"] = round(time.monotonic() - phase_started, 3)
    set_active_function_discovery_store(store)
    ctx["function_discovery_store"] = store
    global _last_discovery_activate_phase_seconds
    _last_discovery_activate_phase_seconds = dict(phase_seconds)
    logger.info(
        "tenant_discovery_store_activated",
        tenant_id=tenant_id,
        worker_id=ctx.get("worker_id"),
        index_outcome=outcome,
        phase_seconds=phase_seconds,
    )
    return outcome

# Re-export the command task for convenience
from .command_tasks import process_distributed_command


def _worker_router(worker_id: str) -> Any:
    """The worker context's router for composed children: the default strategy (``least_loaded``)."""
    from ..distributed.worker_readiness import get_readiness_service
    from .routing.worker_router import WorkerRouter

    worker_router = WorkerRouter(readiness_service=get_readiness_service())
    logger.info("Worker router initialized in context", worker_id=worker_id, strategy=worker_router.default_strategy)
    return worker_router


def _create_worker_context() -> Dict[str, Any]:
    """
    Worker context creation for Taskiq processes.
    
    Creates a cached worker context with:
    - MotetStack initialization with tool registry (built-in tools only at creation time)
    - MCP tools added by watcher thread (same path for parent and children; no blocking discovery)
    - State registry initialization
    - Distributed invoker creation for worker-to-worker calls
    
    ADR-0069: Every process (parent + fork/thread children) starts the MCP watcher
    via ensure_mcp_watcher_started(); the watcher SUBSCRIBEs to Redis and registers tools as events arrive.
    
    Returns:
        Dict containing worker context information
    """
    
    # Get current process ID for process-aware caching
    current_pid = os.getpid()
    
    # Return cached context if available for this process
    if current_pid in _worker_context_cache:
        cached_context = _worker_context_cache[current_pid]
        logger.debug("Using cached worker context", pid=current_pid, worker_id=cached_context.get('worker_id', 'unknown'))
        return cached_context
    
    logger.info("Creating fresh worker context", pid=current_pid)
    
    try:
        # Import here to avoid circular dependencies
        from ..config import own_config
        from ..stack import MotetStack
        
        # Create worker-specific configuration
        config = own_config()

        # Create unique worker ID that works across containers
        from .worker_assignment import is_platform_worker
        from .worker_utils import get_worker_id, detect_worker_pool_type
        worker_id = get_worker_id()
        is_lifecycle_worker = is_platform_worker()
        
        # Detect worker pool type for concurrency model tracking (ADR-0033)
        pool_type = detect_worker_pool_type()

        embedding_service = None
        if _prewarmed_stack is not None:
            stack = _prewarmed_stack
            embedding_service = _prewarmed_embedding_service
            logger.info(
                "Using prewarmed MotetStack",
                pid=current_pid,
                worker_id=worker_id,
                has_embedding_service=embedding_service is not None,
            )
        elif is_lifecycle_worker:
            # Lifecycle/deploy workers are control-plane workers. They should not
            # require embedding-server availability or in-process SentenceTransformer
            # to run platform commands.
            config.enable_vector_memory = False
            stack = MotetStack(config=config)
        else:
            # Embedding service must exist before MotetStack when vector memory is enabled:
            # ValkeyVectorStore otherwise falls back to SentenceTransformer, which is not
            # shipped in the worker image after ADR-0107 M3.
            from ..embedding import create_embedding_service

            embedding_service = create_embedding_service(
                default_model=config.embedding_model,
                topology=config.embedding_topology,
                endpoint=config.embedding_endpoint,
                request_timeout_seconds=config.embedding_request_timeout_seconds,
                max_attempts=config.embedding_request_max_attempts,
                retry_backoff_seconds=config.embedding_retry_backoff_seconds,
                circuit_breaker_failure_threshold=config.embedding_circuit_breaker_failure_threshold,
                circuit_breaker_recovery_timeout_seconds=config.embedding_circuit_breaker_recovery_timeout_seconds,
                max_batch_size=config.embedding_request_max_batch,
                batch_timeout_seconds=config.embedding_batch_timeout_seconds,
            )

            stack = MotetStack(
                config=config,
                embedding_fn=embedding_service.embed,
                query_embedding_fn=embedding_service.embed_query,
                embedding_dim=embedding_service.get_embedding_dimension(),
            )
        
        logger.info("Creating worker context", 
                   worker_id=worker_id, 
                   pool_type=pool_type,
                   note="ADR-0038: no monitor election")
        
        # ADR-0069: Start MCP watcher immediately so it subscribes before subprocess publishes service_ready
        try:
            from motet.core.workers.mcp_watcher import ensure_mcp_watcher_started
            ensure_mcp_watcher_started(worker_id, stack.tool_registry)
        except Exception as e:
            logger.debug("MCP watcher start skipped or failed", worker_id=worker_id, error=str(e))
        
        # NOTE: Monitor election removed (ADR-0038)
        # Parent process now owns coordination threads via parent_coordinator.py
        # All workers are equal - no monitor role needed
        
        # Get available tools (before MCP initialization)
        _startup_log("Getting initial tool list", worker_id=worker_id)
        available_tools = stack.tool_registry.list_items()
        initial_tool_count = len(available_tools)
        
        _startup_log("Initial tool count before MCP registration", tool_count=initial_tool_count, worker_id=worker_id)
        
        # ADR-0069: No blocking MCP registration; watcher thread (started below) adds tools via PUB/SUB
        available_tools = stack.tool_registry.list_items()
        _startup_log("MCP tools will be added by watcher (event-driven)", worker_id=worker_id)
        
        os.environ["MOTET_WORKER_ID"] = worker_id
        
        # Initialize state registry for state-aware routing (sync)
        try:
            from ...core.distributed.state_registry import initialize_state_registry
            from ...core.distributed.redis_manager import get_redis_client
            
            # Use unified Redis manager for state registry
            state_redis_client = get_redis_client("state_registry")
            initialize_state_registry(redis_client=state_redis_client)
            logger.info("State registry initialized", worker_id=worker_id)
            
        except Exception as e:
            logger.warning("State registry initialization failed", error=str(e), worker_id=worker_id)
            # Continue without state registry
        
        # Create distributed invoker for worker-to-worker calls (sync)
        try:
            from .command_invoker import DistributedInvokerNode
            
            distributed_invoker = DistributedInvokerNode(
                node_id=f"{worker_id}_invoker",
                enable_circuit_breakers=True,
                default_routing_strategy="least_loaded"
            )
            
            # Note: Initialization will happen lazily on first use to avoid event loop conflicts
            # The invoker will auto-initialize when execute_command is called
            logger.info("Distributed invoker created", worker_id=worker_id, note="will initialize on first use")
            
        except Exception as e:
            logger.warning("Distributed invoker creation failed", error=str(e), worker_id=worker_id)
            distributed_invoker = None
        
        # What this worker serves and implements: its image target and kind, never a probe.
        from motet.core.workers.components import this_worker_components

        implements, served = this_worker_components()
        _startup_log("Worker components resolved", serves=sorted(served), implements=sorted(implements),
                     worker_id=worker_id)
        
        # The router Gather / Dispatch / Map children route through (ADR-0023)
        worker_router = None
        try:
            worker_router = _worker_router(worker_id)
        except Exception as e:
            logger.warning(
                "worker_router_init_failed",
                error=str(e),
                worker_id=worker_id,
                exc_info=True,
            )
        
        _startup_log("About to import global_bus", worker_id=worker_id)
        # Import global_bus for event publishing
        from .events import global_bus
        _startup_log("global_bus imported", worker_id=worker_id)
        
        # Import global observer manager for event observation
        from .event_observer_manager import get_event_observer_manager
        observer_manager = get_event_observer_manager()
        
        # Initialize local inference client if local inference is enabled (ADR-0042)
        local_inference_client = None
        if _local_inference_enabled():
            try:
                from ..models.local.inference_client import LocalInferenceClient
                from ..distributed.redis_manager import UnifiedRedisManager
                
                redis_manager = UnifiedRedisManager()
                redis_client = redis_manager.get_sync_client()
                local_inference_client = LocalInferenceClient(redis_client)
                # ADR-0105: the worker runs no LocalInferenceManager of its own.
                # The client routes requests to the sibling ``local-inference`` service over
                # the shared manager_id-keyed Redis Streams. If that service isn't running,
                # inference calls will time out (not crash the worker) — surface the contract
                # here so a missing sibling manager is diagnosable from worker logs.
                logger.info(
                    "Local inference client initialized in worker context",
                    manager_id=local_inference_client.manager_id,
                    note="connects to the sibling 'local-inference' manager service (ADR-0105); "
                         "ensure it is running with a matching MOTET_LOCAL_INFERENCE_MANAGER_ID",
                )
                # ADR-0105 §R3: record which sibling LocalInferenceManager this worker
                # routes to, so the manager's served workers can be read from the roster. Best-effort:
                # never fail worker startup over an observability binding.
                try:
                    from ..distributed.worker_readiness import WorkerReadinessService
                    WorkerReadinessService().update_worker_local_inference_manager_binding(
                        worker_id=worker_id,
                        local_inference_manager_id=local_inference_client.manager_id,
                    )
                except Exception as bind_err:
                    logger.debug(
                        "local_inference_manager_binding_publish_failed",
                        error=str(bind_err),
                    )
            except Exception as e:
                logger.warning("Failed to initialize local inference client", error=str(e))
                # Continue without local inference support - worker can still do other tasks
        
        # Set runtime stack for tools (enables memory/tool operations)
        stack.tool_registry.set_runtime_stack(stack)
        logger.debug("Runtime stack set for tools", has_memory=hasattr(stack, 'memory') and stack.memory is not None)

        if is_lifecycle_worker:
            logger.info(
                "function_discovery_skipped_lifecycle_worker",
                worker_id=worker_id,
                reason="the platform worker runs platform commands only",
            )
            # Register every command now, not on the first command: a module
            # loaded at boot must match the code its first command imports,
            # and a platform command missing at boot is logged here.
            from .platform_commands import check_platform_commands

            commands_check = check_platform_commands(worker_id=worker_id)
            # It publishes the built-in tools, workflows and command types as
            # the platform catalog's source (builtin:core) in the background;
            # tenant catalogs copy it. After the commands are registered: the
            # publish reads the command registry, and one that ran first
            # published a catalog without the command types.
            from motet.core.tools.builtin_catalog import publish_builtin_catalog_in_background
            from ..workflow import WorkflowRegistry

            publish_builtin_catalog_in_background(stack.tool_registry, WorkflowRegistry)
            logger.info("platform_commands_checked", worker_id=worker_id, **commands_check)

            # The staff's organization has a domain on every stack, and so does
            # each tenant MOTET_SEED_TENANT_DOMAINS names (local Compose: acme);
            # then the platform ensures tenant search indexes (seats never create them).
            from motet.core.tenancy.operator import ensure_operator_domain_logged
            from motet.core.tenancy.search_indexes import ensure_tenant_search_indexes_in_background
            from motet.core.tenancy.tenant_domains import ensure_shared_kek_tenants_logged, seed_product_domains_logged

            def _seed_tenants() -> None:
                # A tenant Valkey whose record says running but whose seat is gone
                # (a stack down and up again) starts before anything reads its keys.
                from motet.core.distributed.tenant_valkeys import restart_lost_here

                restart_lost_here()
                ensure_operator_domain_logged()
                seed_product_domains_logged()
                ensure_shared_kek_tenants_logged()  # MCP discovery's KEK, which seats read and cannot mint

            ensure_tenant_search_indexes_in_background(before=_seed_tenants)
            _startup_log("Getting sync Redis client", worker_id=worker_id)
            from ..distributed.redis_manager import get_sync_redis_client
            redis_client = get_sync_redis_client()
            _startup_log("Sync Redis client obtained", worker_id=worker_id)

            worker_context = {
                "worker_id": worker_id,
                "pool_type": pool_type,
                "stack": stack,
                "tool_registry": stack.tool_registry,
                "redis": redis_client,
                "embedding_service": None,
                "local_inference_client": local_inference_client,
                "function_discovery_store": None,
                "memory_manager": getattr(stack, 'memory_manager', None),
                "event_bus": global_bus,
                "observer_manager": observer_manager,
                "serves": sorted(served),
                "implements": sorted(implements),
                "distributed_invoker": distributed_invoker,
                "worker_router": worker_router,
                "process_id": current_pid,
                "hostname": socket.gethostname(),
                "created_at": time.time(),
                "tool_count": len(available_tools),
            }
            _worker_context_cache[current_pid] = worker_context
            logger.info(
                "Lifecycle worker context created successfully",
                worker_id=worker_id,
                pid=current_pid,
                tools_count=len(available_tools),
                serves=sorted(served),
            )
            return worker_context
        
        # Tenant compute domain assignment (ADR-0151): a tenant-assigned worker
        # uses its tenant's discovery catalog ({tenant}:fd: + tenant manifest);
        # blank checkout-pool workers skip discovery entirely until claimed.
        # Boot refused a worker with no assignment (require_worker_assignment),
        # so a worker here is a tenant's seat or a blank seat.
        from .worker_assignment import assigned_product_tenant_id, is_blank_pool_worker

        worker_assignment_tenant: Optional[str] = assigned_product_tenant_id()
        is_blank_pool = is_blank_pool_worker()
        if not is_blank_pool and not worker_assignment_tenant:
            raise RuntimeError(f"worker {worker_id} has no tenant: a worker is the platform's, a tenant's or blank")

        if is_blank_pool:
            logger.info(
                "function_discovery_skipped_blank_pool_worker",
                worker_id=worker_id,
                reason="blank checkout-pool worker builds its tenant store on claim",
            )

        # Initialize FunctionDiscoveryVectorStore for hybrid tool discovery (ADR-0051)
        # NOTE: Hybrid search is required; failures should be loud (no fallback).
        function_discovery_store = None
        assert embedding_service is not None
        try:
            if not is_blank_pool:
                from ..tools.function_discovery_vector_store import FunctionDiscoveryVectorStore
                from ..workflow import WorkflowRegistry
            
                # ADR-0075: workers share one discovery persistence directory.
                persist_dir = (
                    getattr(config, "function_discovery_persist_dir", None)
                    or os.getenv("MOTET_FUNCTION_DISCOVERY_PERSIST_DIR")
                    or DEFAULT_FUNCTION_DISCOVERY_PERSIST_DIR
                )

                # The catalog's model (one model for the stack); questions embed under its query prompt.
                embedding_model = config.embedding_model

                # Create vector store (tenant-scoped when this worker is assigned
                # to a tenant compute domain, ADR-0151).
                function_discovery_store = FunctionDiscoveryVectorStore(
                    persist_dir=persist_dir,
                    embedding_model=embedding_model,
                    embedding_fn=embedding_service.embed,
                    query_embedding_fn=embedding_service.embed_query,
                    embedding_dim=embedding_service.get_embedding_dimension(),
                    enable_embedding_cache=True,
                    enable_result_cache=True,
                    tenant_id=worker_assignment_tenant,
                )
            
                # A tenant seat adopts (or materializes) its tenant's catalog and
                # loads the platform's as a blob; it never rebuilds the platform
                # set from its own registry (ADR-0151).
                #
                # Built-in commands register lazily via DistributedCommand; they
                # are registered before the catalog is adopted.
                from motet.core.commands.distributed import DistributedCommand

                DistributedCommand._ensure_commands_registered()
                from ..distributed.redis_manager import acquire_distributed_lock_sync
                # The tenant's writer lock, held while a platform process writes its catalog.
                lock_key = function_discovery_store.writer_lock_key
                lock_ttl = int(getattr(config, "function_discovery_writer_lock_ttl_seconds", 120) or 120)
                _startup_lock_factory = lambda: acquire_distributed_lock_sync(
                    "function_discovery_startup",
                    lock_key,
                    ttl_seconds=lock_ttl,
                )
                index_outcome = function_discovery_store.ensure_tenant_index(
                    stack.tool_registry,
                    WorkflowRegistry,
                    lock_factory=_startup_lock_factory,
                    include_commands=True,
                    wait_timeout_seconds=float(
                        getattr(config, "function_discovery_tenant_wait_seconds", 15) or 15
                    ),
                )
                logger.info(
                    "function_discovery_vector_store_initialized",
                    worker_id=worker_id,
                    tool_count=len(available_tools),
                    tenant_id=worker_assignment_tenant,
                    index_outcome=index_outcome,
                )

                set_active_function_discovery_store(function_discovery_store)

        except Exception as e:
            logger.error(
                "function_discovery_vector_store_startup_failed",
                error=str(e),
                error_type=type(e).__name__,
                worker_id=worker_id,
                note="Hybrid function discovery is required; failing worker startup",
                exc_info=True
            )
            raise
        
        # Get sync Redis client for streaming and distributed commands
        _startup_log("Getting sync Redis client", worker_id=worker_id)
        from ..distributed.redis_manager import get_sync_redis_client
        redis_client = get_sync_redis_client()
        _startup_log("Sync Redis client obtained", worker_id=worker_id)
        
        # Create worker context (ADR-0038: no monitor fields, ADR-0033: added pool_type and embedding_service, ADR-0042: added local_inference_client, ADR-0051: added function_discovery_store)
        _startup_log("Creating worker context dict", worker_id=worker_id)
        event_bus_for_context = global_bus
        worker_context = {
            "worker_id": worker_id,
            "pool_type": pool_type,  # ADR-0033: Concurrency model tracking
            "stack": stack,
            "tool_registry": stack.tool_registry,
            "redis": redis_client,  # Add Redis client for streaming and distributed operations
            "embedding_service": embedding_service,  # ADR-0033: Synchronous embedding generation
            "local_inference_client": local_inference_client,  # ADR-0042: Local inference client (pure I/O, any pool type)
            "function_discovery_store": function_discovery_store,  # ADR-0051: Semantic search for tool/workflow discovery
            "memory_manager": getattr(stack, 'memory_manager', None),  # Add memory manager for memory operations
            "event_bus": event_bus_for_context,  # Add event bus for custom event publishing (ADR-0030, ADR-0065)
            "observer_manager": observer_manager,  # Add observer manager for event observation (ADR-0030)
            "serves": sorted(served),
            "implements": sorted(implements),
            "distributed_invoker": distributed_invoker,
            "worker_router": worker_router,  # Add worker_router for intelligent routing (ADR-0023)
            "process_id": current_pid,
            "hostname": socket.gethostname(),
            "created_at": time.time(),
            "tool_count": len(available_tools)
        }
        _startup_log("Worker context dict created", worker_id=worker_id)
        
        # Cache the context for this process
        _startup_log("Caching worker context", worker_id=worker_id)
        _worker_context_cache[current_pid] = worker_context
        _startup_log("Worker context cached", worker_id=worker_id)
        
        logger.info("Worker context created successfully",
                   worker_id=worker_id,
                   pid=current_pid,
                   tools_count=len(available_tools),
                   serves=sorted(served),
                   note="Parent coordination managed by parent_coordinator.py (ADR-0038)")
        
        _startup_log("About to return worker context", worker_id=worker_id)
        return worker_context
        
    except Exception as e:
        logger.error("Failed to create worker context", error=str(e), exc_info=True)
        
        # Return minimal fallback context
        from .worker_utils import get_worker_id
        try:
            fallback_worker_id = get_worker_id()
        except Exception:
            fallback_worker_id = f"worker_fallback_{current_pid}"
        
        # Detect pool type even in fallback scenario (ADR-0033)
        from .worker_utils import detect_worker_pool_type
        try:
            fallback_pool_type = detect_worker_pool_type()
        except Exception:
            fallback_pool_type = "unknown"
        
        fallback_context = {
            "worker_id": fallback_worker_id,
            "pool_type": fallback_pool_type,  # ADR-0033: Include pool type in fallback
            "stack": None,
            "tool_registry": None,
            "agent": None,
            "memory_manager": None,  # Add memory manager to fallback context
            "event_bus": None,  # Add event bus to fallback context (ADR-0030)
            "observer_manager": None,  # Add observer manager to fallback context (ADR-0030)
            "serves": [],
            "implements": [],
            "distributed_invoker": None,
            "worker_router": None,  # Add worker_router to fallback context (ADR-0023)
            "process_id": current_pid,
            "hostname": socket.gethostname(),
            "created_at": time.time(),
            "error": str(e)
        }
        
        # Cache the fallback context
        _worker_context_cache[current_pid] = fallback_context
        return fallback_context




def _clear_worker_context_cache(pid: Optional[int] = None) -> None:
    """
    Clear worker context cache for a specific PID or all PIDs.
    
    Args:
        pid: Process ID to clear cache for. If None, clears all cached contexts.
    """
    
    if pid is not None:
        if pid in _worker_context_cache:
            del _worker_context_cache[pid]
            logger.debug("Cleared worker context cache", pid=pid)
        else:
            logger.debug("No cached context found", pid=pid)
    else:
        cleared_count = len(_worker_context_cache)
        _worker_context_cache.clear()
        logger.info("Cleared all worker context cache", entries=cleared_count)


def _local_inference_enabled() -> bool:
    """Whether local inference is turned on for this worker (``MOTET_LOCAL_INFERENCE_ENABLED``)."""
    return env_flag('MOTET_LOCAL_INFERENCE_ENABLED')


__all__ = [
    'adopt_prewarmed_worker_graph',
    'get_usable_cached_worker_context',
    '_create_worker_context',
    '_clear_worker_context_cache',
    'process_distributed_command',
]
