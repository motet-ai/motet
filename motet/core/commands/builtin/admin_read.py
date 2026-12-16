"""
Motet - Admin read command: a platform admin's read-only tool, run by the platform

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-16

Description:
    ``core.admin_read`` runs one ``motet_admin.*`` read on the platform
    worker, which holds what those reads cover: every worker and seat, every
    tenant's task history, the bundle registry, the schedule and cost
    records, the vault. A platform admin chats in ``operator``, the staff's
    organization, on that organization's own seat; the seat holds none of
    this, so each admin tool asks the platform with this command.

    The platform answers only a platform admin's own request
    (``require_operator_admin``): sent under ``operator``, with a user grant
    it verifies again that signs ``motet-admin``. The tool then runs under
    the caller's identity, so a read scoped to the caller (its vault
    metadata, its tenant's schedules and spend) is scoped to the admin.

Dependencies:
    - motet.core.tenancy.caller: require_operator_admin
    - motet.core.tools.builtin.admin_tools: the reads (``PLATFORM_READS``)

Usage:
    from motet.core.commands.builtin.admin_read import admin_read
    from motet.core.workers.platform_request import ask_platform
    answer = ask_platform(admin_read, AdminReadData(tool="motet_admin.get_worker_summary"),
                          tenant_id="operator", project_id="default", principal_id="alice")["answer"]

Notes:
    - One of ``SEAT_REQUEST_COMMANDS`` and of the ``platform`` component.
    - Returns ``{"answer": <the tool's result>}``: the tool's own success or
      error, never read as the command's.
"""

from __future__ import annotations

from typing import Any, Dict

from motet import motet
from motet.core.commands.command_data_classes import AdminReadData


@motet.command(
    description=(
        "Run one read-only motet_admin tool for a platform admin's turn in the operator organization. Runs on the "
        "platform worker, which holds the fleet's workers, tasks, schedules, cost record and vault."
    ),
    timeout_seconds=30,
)
def admin_read(data: AdminReadData, motet: Any = None) -> Dict[str, Any]:
    """The tool's result, for a caller the platform has checked."""
    from motet.core.tenancy.caller import require_operator_admin
    from motet.core.tools.builtin.admin_tools import PLATFORM_READS

    require_operator_admin(motet, "core.admin_read")
    read = PLATFORM_READS.get(data.tool)
    if read is None:
        raise ValueError(f"core.admin_read: {data.tool!r} is not an admin read")
    return {"answer": read(dict(data.params or {}))}


__all__ = ["admin_read"]
