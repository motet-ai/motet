"""
Motet - Worker Context Initialization

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-16

Description:
    Worker context initialization with pool-aware strategy.
    Unified initialization module for asyncio, threads, and fork workers.
    After a successful rebuild, rewrites the readiness row's serves list so
    recovery from empty/fallback registration is visible to routing (#151).

Dependencies:
    - structlog: Structured logging
    - typing: Type hints and annotations
    - Taskiq worker pool management
    - parent_coordinator.publish_worker_readiness_from_context for Redis rewrite

Usage:
    from motet.core.workers.worker_initialization import initialize_worker_context
    
    # Initialize worker context
    context = initialize_worker_context("fork")

Notes:
    - Supports asyncio, threads, and fork
    - Gevent and eventlet raise at pool detection (worker_utils)
    - Provides unified worker context initialization
    - Reuses a usable cached context (parent coordination already built it);
      only clears and rebuilds a fallback/empty cache
    - Blank checkout-pool workers skip bundle catch-up, user-workflow
      hydrate, and discovery reconcile (claim runs those)
    - Rewrites the row's serves list after a successful rebuild; a reused
      usable cache keeps the parent registration
    - Integrates with distributed architecture
"""

from typing import Any, Dict, Literal

import structlog

logger = structlog.get_logger(__name__)


def initialize_worker_context(pool_type: Literal["fork", "threads", "asyncio"]) -> Dict[str, Any]:
    """
    Initialize worker context for asyncio, threads, and fork.

    This function works for:
    - Fork pool: called in each child
    - asyncio / threads: called once in the worker process
    
    Components initialized:
    1. EventObserverManager consumer (pool-aware spawning)
    2. Worker context (tools, distributed invoker, serves / implements)
    3. MCP tool registry
    4. Connection pools
    
    Args:
        pool_type: One of ``fork``, ``threads``, ``asyncio``
    
    Returns:
        Dict with initialization status and worker context:
        {
            'status': 'success' or 'error',
            'worker_id': str,
            'pool_type': str,
            'context': dict (worker context) or None,
            'error': str (if status is 'error')
        }
    
    Example:
        >>> result = initialize_worker_context(pool_type="asyncio")
        >>> if result['status'] == 'success':
        ...     print(f"Worker {result['worker_id']} initialized")
    """
    import os
    from .worker_utils import get_worker_id
    
    pid = os.getpid()
    worker_id = get_worker_id()
    
    logger.info(
        "Worker context initialization started",
        pool_type=pool_type,
        pid=pid,
        worker_id=worker_id
    )
    
    try:
        # Step 1: Start EventObserverManager consumer with pool-appropriate method
        _start_event_observer_consumer(pool_type, pid)
        
        # Step 2: Worker context. Parent coordination may already have a
        # usable cache. Only wipe and rebuild fallback/empty caches.
        from .tasks import (
            _clear_worker_context_cache,
            _create_worker_context,
            get_usable_cached_worker_context,
        )
        from .worker_assignment import is_blank_pool_worker

        existing = get_usable_cached_worker_context(pid)
        reused_context = existing is not None
        if reused_context:
            worker_context = existing
            logger.info(
                "Reusing usable worker context cache",
                worker_id=worker_id,
                pid=pid,
                tool_count=worker_context.get("tool_count", 0),
                serves=list(worker_context.get("serves") or []),
            )
        else:
            _clear_worker_context_cache(pid)
            worker_context = _create_worker_context()

        blank_pool = False
        try:
            blank_pool = is_blank_pool_worker()
        except Exception as assign_err:
            logger.warning(
                "blank_pool_check_failed",
                worker_id=worker_id,
                error=str(assign_err),
            )

        if blank_pool:
            logger.info(
                "bundle_and_catalog_skipped_blank_pool_worker",
                worker_id=worker_id,
                reason="claim runs bundle catch-up and tenant catalog hydrate",
            )
        else:
            try:
                from motet.core.bundles.bundle_reload import start_bundle_sync, sync_installs

                synced = sync_installs("startup")
                start_bundle_sync()
                logger.info("Bundle startup sync complete", worker_id=worker_id,
                            loaded=synced.get("loaded"), failed=sorted(synced.get("failed") or {}))
            except Exception as e:
                logger.warning(
                    "Failed to sync bundles on startup",
                    error=str(e),
                    worker_id=worker_id,
                    exc_info=True,
                )

            try:
                from motet.core.commands.builtin import sync_user_workflow as _sync_user_workflow  # noqa: F401
                from motet.core.workflow.user_catalog import load_user_workflows_into_registry

                user_wf_count = load_user_workflows_into_registry()
                logger.info(
                    "User workflow startup hydrate complete",
                    count=user_wf_count,
                    worker_id=worker_id,
                )
            except Exception as e:
                logger.warning(
                    "Failed to load user workflows on startup",
                    error=str(e),
                    worker_id=worker_id,
                    exc_info=True,
                )

            try:
                from .tasks import reconcile_function_discovery

                reconcile_function_discovery(worker_id)
            except Exception as e:
                logger.warning(
                    "Function discovery reconcile failed on startup",
                    error=str(e),
                    worker_id=worker_id,
                    exc_info=True,
                )

        readiness_publish: Dict[str, Any] = {
            "registered": False,
            "marked_ready": False,
        }
        if reused_context:
            readiness_publish = {
                "registered": True,
                "marked_ready": True,
                "serves": list(worker_context.get("serves") or []),
                "tool_count": int(worker_context.get("tool_count") or 0),
            }
            logger.info(
                "Worker readiness kept from parent context",
                worker_id=worker_id,
                marked_ready=True,
                serves=readiness_publish["serves"],
                tool_count=readiness_publish["tool_count"],
            )
        else:
            try:
                from .parent_coordinator import publish_worker_readiness_from_context

                readiness_publish = publish_worker_readiness_from_context(
                    worker_id, worker_context
                )
                logger.info(
                    "Worker readiness rewritten after context init",
                    worker_id=worker_id,
                    marked_ready=readiness_publish.get("marked_ready"),
                    serves=readiness_publish.get("serves") or [],
                    tool_count=readiness_publish.get("tool_count", 0),
                )
            except Exception as readiness_err:
                logger.warning(
                    "Failed to rewrite Redis readiness after context init",
                    worker_id=worker_id,
                    error=str(readiness_err),
                    error_type=type(readiness_err).__name__,
                    exc_info=True,
                )

        logger.info(
            "Worker context initialized successfully",
            pool_type=pool_type,
            worker_id=worker_id,
            tool_count=worker_context.get('tool_count', 0),
            serves=worker_context.get('serves', []),
            readiness_marked_ready=readiness_publish.get("marked_ready"),
            pid=pid
        )
        
        return {
            'status': 'success',
            'worker_id': worker_id,
            'pool_type': pool_type,
            'context': worker_context,
            'readiness_marked_ready': readiness_publish.get("marked_ready"),
        }
        
    except Exception as e:
        logger.error(
            "Worker context initialization failed",
            pool_type=pool_type,
            worker_id=worker_id,
            pid=pid,
            error=str(e),
            error_type=type(e).__name__,
            exc_info=True
        )
        
        return {
            'status': 'error',
            'worker_id': worker_id,
            'pool_type': pool_type,
            'context': None,
            'error': str(e)
        }


def _start_event_observer_consumer(pool_type: str, pid: int) -> None:
    """Start EventObserverManager consumer on a daemon thread."""
    import asyncio
    import threading

    from .event_observer_manager import start_event_observers

    logger.info(
        "Starting EventObserver consumer",
        pool_type=pool_type,
        pid=pid,
    )

    def run_consumer_thread() -> None:
        try:
            logger.debug("EventObserver consumer starting (thread)", pid=pid)
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.run_until_complete(start_event_observers())
            loop.run_forever()
        except Exception as e:
            logger.error(
                "EventObserver consumer error",
                pool_type=pool_type,
                error=str(e),
                exc_info=True,
            )

    consumer_thread = threading.Thread(
        target=run_consumer_thread,
        daemon=True,
        name=f"EventConsumer-{pid}",
    )
    consumer_thread.start()
    logger.info(
        "EventObserver consumer started (native thread)",
        pid=pid,
        pool_type=pool_type,
    )


__all__ = [
    'initialize_worker_context',
]

