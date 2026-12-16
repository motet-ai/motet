"""
Motet - Worker Boot

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    Worker process startup: Redis cleanup, parent coordination (heartbeat /
    health), and worker context (tools, served components, MCP watcher). Called
    from the Taskiq ``WORKER_STARTUP`` event. Single-process asyncio workers
    initialize parent coordination and context here.

Dependencies:
    - motet.core.workers.worker_utils: worker id and pool type
    - motet.core.workers.parent_coordinator: heartbeat and readiness
    - motet.core.workers.worker_initialization: tool registry and served components

Usage:
    from motet.core.workers.worker_boot import (
        cleanup_redis_on_worker_startup,
        initialize_worker_unified,
    )
    cleanup_redis_on_worker_startup()
    initialize_worker_unified()

Notes:
    - Pool ``asyncio`` is treated as a single-process pool
    - ``initialize_worker_unified`` and ``warm_worker_unified`` first refuse
      a worker with no assignment (``require_worker_assignment``: a worker is
      the platform's, a tenant's seat or a blank seat), then
      ``initialize_worker_unified`` refuses a production stack with
      ``MOTET_DEBUG_MODE`` on (``enforce_stack_policy``)
    - A fork child builds its context lazily on its first command
      (``worker_initialization.initialize_worker_context``)
    - Startup Redis cleanup only drops this worker's ready/utilization keys.
      Registration with its served components happens in parent coordination.
    - ``initialize_worker_unified`` is idempotent in one process so in-process
      listen can skip a second boot after a pre-listen warm.
    - ``warm_worker_unified`` is the golden seat's boot: the worker context
      built and cached with no Valkey traffic (no registration, groups or
      threads); the seat publishes readiness from it after the wake.
    - Redis cleanup is skipped when unified init already ran so a quiesced
      snapshot restore does not drop a ready registration.
"""

from __future__ import annotations

import os

import structlog

logger = structlog.get_logger(__name__)

_unified_initialized = False


def cleanup_redis_on_worker_startup() -> None:
    """Drop this worker's stale ready/utilization keys. Do not register empty."""
    if _unified_initialized:
        logger.info("worker_startup_redis_cleanup_skipped_already_initialized")
        return
    try:
        from motet.core.distributed.redis_manager import get_redis_manager
        from motet.core.workers.worker_utils import get_worker_id

        worker_id = get_worker_id()
        logger.info("worker_startup_redis_cleanup_start", worker_id=worker_id)

        from motet.core.distributed.tenant_keys import seat_key, worker_utilization_key
        from motet.core.workers.worker_assignment import get_worker_assignment

        redis_manager = get_redis_manager()
        redis_client = redis_manager.get_sync_client()
        cleanup_count = 0
        # This worker's own keys, under its tenant once it serves one.
        scope = get_worker_assignment()

        ready_workers_key = seat_key(scope, "worker:ready")
        if redis_client.sismember(ready_workers_key, worker_id):
            redis_client.srem(ready_workers_key, worker_id)
            cleanup_count += 1

        if redis_client.delete(worker_utilization_key(scope, worker_id)):
            cleanup_count += 1

        logger.info(
            "worker_startup_redis_cleanup_complete",
            worker_id=worker_id,
            cleanup_count=cleanup_count,
        )
    except Exception as e:
        logger.warning(
            "worker_startup_redis_cleanup_failed_continuing",
            error=str(e),
            exc_info=True,
        )


def initialize_worker_unified() -> None:
    """Parent coordination + worker context for the Taskiq / single-process pool."""
    global _unified_initialized
    if _unified_initialized:
        logger.info("worker_unified_already_initialized")
        return
    from motet.core.utils.env import enforce_stack_policy
    from motet.core.workers.worker_assignment import require_worker_assignment

    require_worker_assignment()  # platform, a tenant's seat, or a blank seat waiting for its claim
    enforce_stack_policy("worker")  # a production stack never runs in debug mode
    _initialize_worker_unified_body()
    _unified_initialized = True


def warm_worker_unified() -> None:
    """Build and cache the worker context, touching no Valkey (a golden seat before its cut).

    A golden holds no credential: through the Valkey gateway it could not
    authenticate. It registers nothing, declares no stream group and starts
    no coordination thread; the seat does all of that after its wake under
    its own id (``resume_parent_coordination`` publishes readiness from this
    cached context, the listen loop declares the groups and starts the
    threads). A later ``initialize_worker_unified`` in the same process is a
    no-op.
    """
    global _unified_initialized
    from motet.core.workers.tasks import _create_worker_context
    from motet.core.workers.worker_assignment import require_worker_assignment
    from motet.core.workers.worker_utils import get_worker_id

    require_worker_assignment()  # a golden boots blank
    context = _create_worker_context()
    _unified_initialized = True
    logger.info(
        "worker_context_warmed",
        worker_id=get_worker_id(),
        tool_count=context.get("tool_count", 0),
        serves=list(context.get("serves") or []),
    )


def _initialize_worker_unified_body() -> None:
    """Parent coordination + worker context for the Taskiq / single-process pool."""
    from motet.core.workers.parent_coordinator import (
        get_worker_concurrency_from_args,
        initialize_parent_coordination,
        is_worker_parent_process,
    )
    from motet.core.workers.worker_initialization import initialize_worker_context
    from motet.core.workers.worker_utils import detect_worker_pool_type, get_worker_id

    pool_type = detect_worker_pool_type()
    worker_id = get_worker_id()
    pid = os.getpid()

    logger.info("worker_ready", pool_type=pool_type, pid=pid, worker_id=worker_id)

    try:
        from motet.core.distributed.redis_manager import (
            get_redis_manager,
            warn_if_redis_pool_below_concurrency,
        )

        warn_if_redis_pool_below_concurrency(
            max_connections=get_redis_manager().config.max_connections,
            concurrency=get_worker_concurrency_from_args(),
        )
    except Exception as e:
        logger.warning(
            "redis_pool_concurrency_check_failed",
            worker_id=worker_id,
            error=str(e),
            error_type=type(e).__name__,
        )

    try:
        from motet.core.workers.mcp_watcher import ensure_mcp_watcher_started
        from motet.core.tools import registry as _tool_registry_singleton

        ensure_mcp_watcher_started(worker_id, _tool_registry_singleton)
    except Exception as e:
        logger.warning("mcp_watcher_early_start_failed", worker_id=worker_id, error=str(e))

    try:
        from motet.core.config import get_config

        cfg = get_config()
        from motet.core.workers.worker_assignment import serves_whole_fleet

        # Model profiles are platform data: only the platform worker seeds
        # them; a seat reads them.
        if bool(getattr(cfg, "seed_model_profiles_on_startup", False)) and serves_whole_fleet():
            from motet.core.models.profile_seeding import (
                seed_model_profiles_if_configured_sync,
            )

            result = seed_model_profiles_if_configured_sync(cfg)
            logger.info(
                "model_profile_seed_worker_ready_result",
                result=result,
                worker_id=worker_id,
            )
    except Exception as e:
        logger.error(
            "model_profile_seed_worker_ready_failed",
            error=str(e),
            exc_info=True,
            worker_id=worker_id,
        )

    if is_worker_parent_process():
        logger.debug("parent_coordination_init_start", worker_id=worker_id)
        result = initialize_parent_coordination(worker_id)
        if result.get("status") == "initialized":
            logger.info("parent_coordination_initialized", worker_id=worker_id)
        else:
            logger.error(
                "parent_coordination_init_failed",
                worker_id=worker_id,
                result=result,
            )
    else:
        logger.debug(
            "child_process_skipping_parent_coordination",
            worker_id=worker_id,
            pid=pid,
        )

    if pool_type in ("threads", "asyncio"):
        logger.info(
            "single_process_pool_init_worker_context",
            pool_type=pool_type,
            worker_id=worker_id,
        )
        result = initialize_worker_context(pool_type)
        if result["status"] == "success":
            logger.info(
                "worker_context_initialized",
                worker_id=result.get("worker_id"),
                pool_type=result.get("pool_type"),
                tool_count=(result.get("context", {}) or {}).get("tool_count", 0),
                serves=list(
                    (result.get("context", {}) or {}).get("serves", [])
                ),
            )
        else:
            logger.warning(
                "worker_context_init_failed_lazy_init",
                pool_type=pool_type,
                worker_id=worker_id,
                error=result.get("error"),
            )
    else:
        logger.info("fork_pool_child_init_deferred", pool_type=pool_type, worker_id=worker_id)
