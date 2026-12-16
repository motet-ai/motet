"""
Motet - API: tell open pages a record changed

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    A route dependency for the writes only the API makes to a record other
    people's open pages show (tool rules, approvers, provider tools, check
    settings, the action record's settings and reviewers, budgets). Put on
    a write route, it publishes ``records_changed(tenant, {record})`` once
    the endpoint has returned without raising, so a refused or failed write
    publishes nothing. The page that made the change refreshes itself; the
    message is for everyone else watching.

Dependencies:
    - fastapi: Depends, Query (the dependency's own parameters)
    - motet.core.records.changed: records_changed
    - ..shared.auth: the caller

Usage:
    from ..shared.records_changed import publishes

    @router.post("/rules", dependencies=[Depends(publishes("policy"))], ...)
    async def add_rule(...): ...

    # A router outside a project passes its own principal dependency.
    @router.put("/budget", dependencies=[Depends(publishes("budget", get_authenticated_principal))], ...)

Notes:
    - The tenant is the one the request names (``tenant_id``, a platform
      admin acting for an organization), else the caller's own: the same
      tenant the endpoint resolved, since a write it refused never reaches
      the publish.
    - Writes that more than the API makes (approvals, schedules) publish
      where they are written, not here.
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Callable, Optional

from fastapi import Depends, Query

from ....core.distributed.tenant_keys import normalize_tenant_id
from ....core.types import Principal
from .auth import get_current_principal


def publishes(record: str, principal_dependency: Callable[..., Any] = get_current_principal) -> Callable[..., Any]:
    """A dependency that publishes ``record`` for the request's organization after the endpoint succeeds.

    ``principal_dependency`` is the one the router's endpoints use (resolved
    once per request): ``get_current_principal`` inside a project, else
    ``get_authenticated_principal``.
    """

    async def _publish_after(
        tenant_id: Optional[str] = Query(None, include_in_schema=False),
        principal: Principal = Depends(principal_dependency),
    ) -> AsyncIterator[None]:
        yield  # an endpoint that raises never comes back here
        import asyncio

        from ....core.records.changed import records_changed

        tenant = normalize_tenant_id(tenant_id) or normalize_tenant_id(principal.tenant_id)
        await asyncio.to_thread(records_changed, tenant, {record})

    return _publish_after


__all__ = ["publishes"]
