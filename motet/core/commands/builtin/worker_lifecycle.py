"""
Motet - Worker Lifecycle Commands

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
    Last Modified: 2026-10-16

Description:
    Distributed command for worker lifecycle actions (start/stop/restart) executed
    on a platform worker (the ``platform`` role). This isolates platform
    execution (Docker or the Firecracker host agent) from the public HTTP interface
    while keeping lifecycle actions within the distributed command framework.

Dependencies:
    - structlog: Structured logging for lifecycle actions
    - motet.core.distributed.seats.lifecycle: SeatLifecycleService (pluggable backend)
    - motet.core.workers.worker_utils: Canonical worker ID resolution
    - motet.core.commands.decorator: Distributed command wrapper
    - motet.core.commands.command_data_classes: BaseCommandData model

Usage:
    from motet.core.commands.builtin.worker_lifecycle import (
        worker_lifecycle, WorkerLifecycleData, WorkerLifecycleAction
    )

    cmd = worker_lifecycle(
        task_id="task-123",
        conversation_id="",
        data=WorkerLifecycleData(
            worker_id="core_worker1",
            action=WorkerLifecycleAction.RESTART,
            requested_by="admin-user"
        )
    )

Notes:
    - Runs on a platform worker only. A platform process may act on any
      worker; an API caller under a product tenant only on a worker serving
      that tenant; a seat never (its entries are refused).
    - SeatLifecycleService uses the Docker or Firecracker backend from MOTET_LIFECYCLE_BACKEND.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

import structlog
from motet import motet
from motet.core.commands.decorator import get_motet_context
from motet.core.commands.command_data_classes import (
    WorkerLifecycleAction,
    WorkerLifecycleData,
)
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)


def lifecycle_result_dict(result: Any) -> Optional[Dict[str, Any]]:
    """A lifecycle action's result as a dict: a dict as is, a JSON object string parsed, otherwise None."""
    if isinstance(result, dict):
        return result
    if isinstance(result, str):
        try:
            parsed = json.loads(result)
        except ValueError:
            return None
        if isinstance(parsed, dict):
            return parsed
    return None


def _normalize_lifecycle_result(result: Any) -> Dict[str, Any]:
    parsed = lifecycle_result_dict(result)
    if parsed is not None:
        return parsed
    if isinstance(result, str):
        logger.warning(
            "worker_lifecycle_action_unparseable_result",
            result_preview=result[:500],
        )
        return {"success": False, "error": result}
    return {"success": False, "error": f"Unexpected result type: {type(result).__name__}"}


def _require_lifecycle_caller(motet: Any, worker_id: str) -> None:
    """A platform process acting for the platform, or for the tenant the worker serves.

    A seat never sends this (refused for any stamped entry); an API caller
    under a product tenant may act only on that tenant's own workers.
    """
    from motet.core.tenancy.caller import is_platform_caller, require_platform_process

    if is_platform_caller(motet):
        return
    tenant = normalize_tenant_id(getattr(motet, "tenant_id", ""))
    require_platform_process(motet, "core.worker_lifecycle", tenant)
    from motet.core.distributed.worker_tenancy import product_tenants

    served = product_tenants([worker_id]).get(worker_id)
    if not tenant or served != tenant:
        raise PermissionError(
            f"core.worker_lifecycle: worker {worker_id!r} does not serve tenant {tenant or '(none)'!r}"
        )


@motet.command(
    description="Start, stop or restart one worker-role seat by id; runs on the platform worker (ADR-0154 §3).",
    timeout_seconds=360,
)
def worker_lifecycle(
    data: WorkerLifecycleData,
) -> Dict[str, Any]:
    """
    Run one lifecycle action on a worker-role seat, on the platform worker.

    Args:
        data: WorkerLifecycleData with worker ID and action.

    Returns:
        Dict containing lifecycle action results.
    """
    _require_lifecycle_caller(get_motet_context(), data.worker_id)
    try:
        from motet.core.distributed.seats.lifecycle import get_lifecycle_service

        from motet.core.workers.worker_assignment import is_platform_worker
        from motet.core.workers.worker_utils import get_worker_id

        if not is_platform_worker():
            logger.error(
                "worker_lifecycle_wrong_worker",
                worker_id=data.worker_id,
                action=data.action.value,
                current_worker_id=get_worker_id(),
            )
            raise RuntimeError(
                "Worker lifecycle commands must run on a platform worker."
            )

        logger.info(
            "worker_lifecycle_action_requested",
            worker_id=data.worker_id,
            action=data.action.value,
            requested_by=data.requested_by,
        )

        lifecycle_service = get_lifecycle_service()
        # A seat that serves a tenant changes under that tenant's seat lock,
        # as its ensures and releases do.
        from contextlib import nullcontext

        from motet.core.distributed.seats.tenant import _TenantSeatLock
        from motet.core.distributed.worker_tenancy import product_tenants

        served = product_tenants([data.worker_id]).get(data.worker_id)
        guard = (_TenantSeatLock(served, wait_seconds=60.0, ttl_seconds=420) if served else nullcontext())
        with guard:
            if data.action == WorkerLifecycleAction.START:
                result = lifecycle_service.start_worker(data.worker_id)
            elif data.action == WorkerLifecycleAction.STOP:
                result = lifecycle_service.stop_worker(
                    data.worker_id,
                    timeout_seconds=data.timeout_seconds,
                )
            elif data.action == WorkerLifecycleAction.RESTART:
                result = lifecycle_service.restart_worker(data.worker_id)
            else:
                raise ValueError(f"Unsupported worker lifecycle action: {data.action}")

        normalized = _normalize_lifecycle_result(result)
        if not normalized.get("success", False):
            error_message = normalized.get("error", "Worker lifecycle action failed")
            logger.error(
                "worker_lifecycle_action_failed",
                worker_id=data.worker_id,
                action=data.action.value,
                error=error_message,
            )
            raise RuntimeError(error_message)

        logger.info(
            "worker_lifecycle_action_completed",
            worker_id=data.worker_id,
            action=data.action.value,
        )

        return {
            "worker_id": data.worker_id,
            "action": data.action.value,
            "result": normalized,
        }
    except Exception as exc:
        logger.error(
            "worker_lifecycle_action_exception",
            worker_id=data.worker_id,
            action=data.action.value,
            error=str(exc),
            exc_info=True,
        )
        raise RuntimeError(f"Worker lifecycle command failed: {exc}") from exc
