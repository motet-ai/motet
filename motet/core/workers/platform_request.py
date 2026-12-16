"""
Motet - Platform requests: run a command on the platform worker for the caller

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    ``ask_platform`` sends a command to the platform role
    (``PLATFORM_TARGET``) under the caller's identity and returns the command's data (or raises its
    error). Tools and helpers that run on a seat use it for what only the
    platform holds: schedules (``core.schedule_change``,
    ``core.schedule_list``) and a platform admin's reads
    (``core.admin_read``). The
    command must be one of the routing filter's ``SEAT_REQUEST_COMMANDS``;
    the gateway stamps the seat's tenant on it, and the platform worker
    serves that tenant only.

Dependencies:
    - motet.core.workers.command_invoker: the invoker
    - motet.core.workers.worker_utils: ``PLATFORM_TARGET``, the platform role

Usage:
    from motet.core.workers.platform_request import ask_platform
    listing = ask_platform(schedule_list, ScheduleListData(), tenant_id="acme", project_id="prod",
                           principal_id="alice")

Notes:
    - The call waits for the answer (default 30 s).
"""

from __future__ import annotations

import uuid
from typing import Any, Dict, Optional


def unwrap_command_data(result: Any) -> Dict[str, Any]:
    """A command answer's ``data``, from the response envelope or the ``completed`` wrapper around it; raises its error."""
    if not isinstance(result, dict):
        return {}
    envelope = result
    if result.get("status") == "completed" and isinstance(result.get("result"), dict):
        envelope = result["result"]
    if envelope.get("status") == "error":
        err = envelope.get("error") or {}
        raise RuntimeError(f"{err.get('type', 'error')}: {err.get('message', err)}")
    data = envelope.get("data")
    return data if isinstance(data, dict) else {}


def ask_platform(command: Any, data: Any, *, tenant_id: str, project_id: Optional[str], principal_id: Optional[str],
                 conversation_id: Optional[str] = None, timeout_seconds: int = 30) -> Dict[str, Any]:
    """Run ``command`` on the platform role for the caller and return its data (raises its error)."""
    from motet.core.workers.command_invoker import new_global_invoker
    from motet.core.workers.worker_utils import PLATFORM_TARGET

    task_id = str(uuid.uuid4())
    cmd = command(
        task_id=task_id, conversation_id=conversation_id or f"platform-request-{task_id}", tenant_id=tenant_id,
        project_id=project_id, principal_id=principal_id, data=data, target_worker_id=PLATFORM_TARGET,
        timeout_seconds=timeout_seconds,
    )
    new_global_invoker.initialize()
    return unwrap_command_data(new_global_invoker.execute_command(cmd, target_worker_id=PLATFORM_TARGET))


__all__ = ["ask_platform", "unwrap_command_data"]
