"""
Motet - Run a command for an API route and return its data

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    ``run_command_data`` builds a decorated command for one identity (its
    tenant, project and principal), runs it on a worker through the global
    invoker and returns the command's data, or raises ``CommandRunFailed``
    with the command's error message. The memories API's searches run as
    the caller; an admin's search inside a case (the cases API) runs as each
    covered person after the access check has written its row, since a
    person's transcript records and files open only for them.

Dependencies:
    - motet.core.workers: ``global_invoker`` (dispatch and wait)

Usage:
    from motet.interfaces.api.shared.run_as import run_command_data

    data = await run_command_data(conversation_search, ConversationSearchData(query="boat"),
                                  project_id="default", tenant_id="acme", principal_id="u-1")

Notes:
    - Runs the blocking invoker in a thread; one command per call.
    - The caller decides who the command may run as; this module only runs it.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, Dict

import structlog

logger = structlog.get_logger(__name__)


class CommandRunFailed(RuntimeError):
    """A command answered with an error, or no answer; ``error`` is its error object when it had one."""

    def __init__(self, message: str, error: Any = None) -> None:
        super().__init__(message)
        self.error = error


async def run_command_data(command_fn: Any, data: Any, *, project_id: str, tenant_id: str,
                           principal_id: str) -> Dict[str, Any]:
    """Run ``command_fn`` with ``data`` as the given identity; its data, or ``CommandRunFailed``."""
    from motet.core.workers import global_invoker

    def _run() -> Any:
        global_invoker.initialize()
        command = command_fn(task_id=str(uuid.uuid4()), conversation_id="", data=data, project_id=project_id,
                             tenant_id=tenant_id, principal_id=principal_id)
        return global_invoker.execute_command(command)

    result = await asyncio.to_thread(_run)
    payload = result.get("result") if isinstance(result, dict) and result.get("status") == "completed" else result
    payload = payload if isinstance(payload, dict) else {}
    if payload.get("status") != "success":
        err = payload.get("error") or (result.get("error") if isinstance(result, dict) else None) or {}
        message = err.get("message") if isinstance(err, dict) else str(err)
        raise CommandRunFailed(message or "the command did not answer", err)
    data_out = payload.get("data")
    return data_out if isinstance(data_out, dict) else {}


__all__ = ["CommandRunFailed", "run_command_data"]
