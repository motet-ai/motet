"""
Motet - Dispatch a control-plane command to the lifecycle worker from the API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10


Description:
    The one way an API endpoint asks the lifecycle management worker to do
    something with seats: build the registered command under the tenant it
    acts as, pin it at the lifecycle worker, await it off the loop,
    and turn the failure modes into HTTP errors. Shared by
    ``POST /api/v1/workers/ensure-seat`` and the seat endpoints so the
    envelope, the timeout handling and the audit line are written once.

Dependencies:
    - motet.core.commands.command_type_registry: resolves ``command_type``
      to its data class and implementation
    - motet.core.workers.global_invoker: synchronous execute, run in a
      thread under ``asyncio.wait_for``
    - .identity: ``get_principal_context`` for the caller's motet, tenant
      and principal ids
    - fastapi / pydantic: ``HTTPException`` mapping and ``EnsureSeatOptions``

Usage:
    payload = await run_lifecycle_command(
        "core.release_tenant_seats", {"tenant_id": "acme", "keep": 0},
        principal, timeout_seconds=600, action="tenant_release_seats",
    )

Notes:
    - Every lifecycle command is addressed to the platform role
      (``PLATFORM_TARGET``), whose lane streams the platform members read.
    - A platform admin's command runs as the platform (tenant ``platform``,
      its ``default`` project), naming the admin as its principal; a tenant
      admin's runs under its own tenant, which the platform answers only for
      that tenant. Never the target tenant's identity. ``requested_by`` is
      filled when the command's data class has it.
    - ``as_platform=True`` runs the command as the platform whoever asked:
      for a platform-only command (``require_platform_caller``) whose route
      has itself checked that the caller may do this to the tenant the
      payload names (a project delete by the organization's admin). The
      caller stays the command's principal.
    - The answer is the command's ``data``, whether the invoker returns the
      response envelope or the ``completed`` wrapper around it.
    - Errors: 403 when the principal has no context, 422 for an invalid
      payload, 408 on timeout, 500 when the command is unregistered or
      fails. Every call logs an ``admin_audit`` line with the scalar
      payload fields.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, Dict, Optional

import structlog
from fastapi import HTTPException
from pydantic import BaseModel, Field

from .auth import is_platform_admin
from .identity import get_principal_context
from ....core.distributed.tenant_keys import PLATFORM_TENANT_ID
from ....core.tenancy.catalog_seed import DEFAULT_PROJECT_ID
from ....core.types import Principal
from ....core.workers.worker_utils import PLATFORM_TARGET

logger = structlog.get_logger(__name__)



class EnsureSeatOptions(BaseModel):
    """The caller-settable part of ``core.ensure_tenant_seat``; the tenant comes from the route or the body."""

    worker_id: Optional[str] = Field(
        default=None,
        description="Seat id to wake or claim. On Firecracker, omitted ids mint core_{uuid8} when no assigned seat exists",
        json_schema_extra={"example": "core_a1b2c3d4"},
    )
    timeout_seconds: int = Field(default=360, ge=30, le=1800, description="Seconds to wait for restore plus claim", json_schema_extra={"example": 360})


def lifecycle_command_identity(principal: Principal, *, as_platform: bool = False) -> tuple[str, str, str]:
    """``(project_id, tenant_id, principal_id)`` for a lifecycle command: the platform's for a platform admin
    (and for anyone when the route asks with ``as_platform``, having authorized them itself), else the caller's own."""
    try:
        project_id, tenant_id, principal_id = get_principal_context(principal)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    if as_platform or is_platform_admin(principal):
        return DEFAULT_PROJECT_ID, PLATFORM_TENANT_ID, principal_id
    return project_id, tenant_id, principal_id


def _command_data(command_type: str, result: Any) -> Any:
    """The command's ``data``, from the response envelope or the ``completed`` wrapper around it; 500 on an error."""
    envelope = result
    if isinstance(result, dict) and result.get("status") == "completed" and isinstance(result.get("result"), dict):
        envelope = result["result"]
    if isinstance(envelope, dict) and envelope.get("status") == "error":
        error = envelope.get("error")
        message = error.get("message") if isinstance(error, dict) else error
        raise HTTPException(status_code=500,
                            detail=f"{command_type} failed: {envelope.get('message') or message or envelope}")
    return envelope.get("data", envelope) if isinstance(envelope, dict) else envelope


async def run_lifecycle_command(
    command_type: str,
    payload: Dict[str, Any],
    principal: Principal,
    *,
    timeout_seconds: int,
    action: str,
    as_platform: bool = False,
) -> Any:
    """Dispatch ``command_type`` with ``payload`` to the lifecycle worker and return its data.

    ``action`` names the audit line and the conversation. The caller's
    principal id is recorded as ``requested_by`` when the command's data
    class has that field. ``as_platform`` runs it as the platform for a
    caller who is not a platform admin: only for a route that has itself
    checked the caller against the tenant the payload names.

    Raises HTTPException: 500 when the command is not registered or fails,
    422 when the payload does not validate, 408 when it times out.
    """
    from motet.core.commands.command_type_registry import command_type_registry
    from motet.core.commands.distributed import DistributedCommand
    from ....core.workers import global_invoker

    DistributedCommand._ensure_commands_registered()
    reg = command_type_registry.get(command_type)
    if reg is None or reg.data_class is None:
        raise HTTPException(status_code=500, detail=f"{command_type} command is not registered")
    data = dict(payload)
    if "requested_by" in getattr(reg.data_class, "model_fields", {}):
        data["requested_by"] = principal.id or ""
    try:
        data_instance = reg.data_class.model_validate(data)
    except Exception as ve:
        raise HTTPException(status_code=422, detail=f"Invalid {command_type} payload: {ve}")

    project_id, tenant_id, principal_id = lifecycle_command_identity(principal, as_platform=as_platform)
    task_id = str(uuid.uuid4())
    command = reg.implementation(
        task_id=task_id,
        conversation_id=f"{action.replace('_', '-')}-{task_id}",
        tenant_id=tenant_id,
        project_id=project_id,
        principal_id=principal_id,
        data=data_instance,
        target_worker_id=PLATFORM_TARGET,
        timeout_seconds=timeout_seconds,
    )
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(global_invoker.execute_command, command, PLATFORM_TARGET),
            timeout=float(timeout_seconds),
        )
    except asyncio.TimeoutError:
        raise HTTPException(status_code=408, detail=f"{command_type} timed out after {timeout_seconds}s")
    data = _command_data(command_type, result)
    logger.info("admin_audit", action=action, principal_id=principal.id, **{k: v for k, v in payload.items() if isinstance(v, (str, int, bool))})
    return data


__all__ = ["lifecycle_command_identity", "run_lifecycle_command"]
