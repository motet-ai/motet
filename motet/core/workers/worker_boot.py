"""
Motet - Worker Boot

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-02

Description:
    Worker process startup: Redis cleanup, parent coordination (heartbeat /
    health), and worker context (tools, capabilities, MCP watcher). Called
    from the Taskiq ``WORKER_STARTUP`` event. Single-process asyncio workers
    initialize parent coordination and context here.

Dependencies:
    - motet.core.workers.worker_utils: worker id and pool type
    - motet.core.workers.parent_coordinator: heartbeat and readiness
    - motet.core.workers.worker_initialization: tool registry and capabilities

Usage:
    from motet.core.workers.worker_boot import (
        cleanup_redis_on_worker_startup,
        initialize_worker_unified,
    )
    cleanup_redis_on_worker_startup()
    initialize_worker_unified()

Notes:
    - Pool ``asyncio`` is treated as a single-process pool
    - Fork child init stays in ``initialize_fork_pool_worker`` if a process
      pool is used for CPU-bound work
"""

from __future__ import annotations

import os

import structlog

logger = structlog.get_logger(__name__)


def cleanup_redis_on_worker_startup() -> None:
    """Clear this worker's stale ready/utilization keys; register STARTING."""
    try:
        from motet.core.distributed.redis_manager import get_redis_manager
        from motet.core.workers.worker_utils import get_worker_id

        worker_id = get_worker_id()
        logger.info("worker_startup_redis_cleanup_start", worker_id=worker_id)

        redis_manager = get_redis_manager()
        redis_client = redis_manager.get_sync_client()
        cleanup_count = 0

        ready_workers_key = "worker:ready"
        if redis_client.sismember(ready_workers_key, worker_id):
            redis_client.srem(ready_workers_key, worker_id)
            cleanup_count += 1

        from motet.core.distributed.worker_readiness import get_readiness_service

        readiness_service = get_readiness_service()
        readiness_service.register_worker(worker_id, capabilities=[])

        util_key = f"worker:utilization:{worker_id}"
        if redis_client.exists(util_key):
            redis_client.delete(util_key)
            cleanup_count += 1

        health_key = f"process_health:{worker_id}"
        if redis_client.exists(health_key):
            redis_client.delete(health_key)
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
        from motet.core.distributed.worker_mcp_startup import ensure_mcp_watcher_started
        from motet.core.tools import registry as _tool_registry_singleton

        ensure_mcp_watcher_started(worker_id, _tool_registry_singleton)
    except Exception as e:
        logger.warning("mcp_watcher_early_start_failed", worker_id=worker_id, error=str(e))

    try:
        from motet.core.config import Config

        cfg = Config()
        if bool(getattr(cfg, "seed_model_profiles_on_startup", False)):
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
                capabilities_count=len(
                    (result.get("context", {}) or {}).get("capabilities", [])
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
