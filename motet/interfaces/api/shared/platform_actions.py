"""
Motet - Platform Actions on a Tenant's Audit Record

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-12

Description:
    When a platform admin changes something in another tenant over the
    HTTP API, that tenant's own audit record gets a row saying so: type
    ``api.platform_action``, the platform admin as principal, the request's
    method and route as the task. A tenant admin reading its audit sees
    every time the platform acted in its tenant.

    ``PlatformActionAudit`` is an ASGI middleware. For each request that can
    change state (not GET, HEAD or OPTIONS) it installs a per-request record;
    ``note_platform_action`` adds a tenant to it when the caller is a
    platform admin naming a tenant other than ``platform``. When the
    response status is below 400, the middleware writes one row per tenant
    named. ``require_tenant_access`` notes every foreign tenant it admits,
    so most routes need nothing more; routes that choose a tenant another
    way (deploy targeting, the tenant catalog, seats) call
    ``note_platform_action`` themselves.

Dependencies:
    - motet.core.audit.events: ``record_api_action`` appends to the tenant's audit stream
    - motet.core.security.platform_roles: the platform-admin and platform-tenant rule

Usage:
    from motet.interfaces.api.shared.platform_actions import PlatformActionAudit, note_platform_action

    app.add_middleware(PlatformActionAudit)
    note_platform_action(principal, "acme")  # in a route that names a tenant itself

Notes:
    - The record is a mutable object held in a ContextVar: a sync route runs
      in a thread pool on a copy of the context, so it adds to the same
      object rather than setting a value the middleware would not see.
    - Reads are not recorded here; a platform admin's cross-tenant reads go
      to the platform's own record (``record_admin_read``).
    - Recording never fails or delays the response beyond one append; errors
      are logged and swallowed.
    - Each row is written as the work of the tenant it belongs to
      (``tenant_valkey_sleep.waking``), so a sleeping tenant's record still
      gets it.
"""

from __future__ import annotations

import asyncio
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Optional, Set

import structlog

from motet.core.distributed.tenant_keys import is_platform_tenant_id
from motet.core.security.platform_roles import is_platform_admin_roles
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)

PLATFORM_ACTION_TYPE = "api.platform_action"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
ALL_TENANTS = "__all__"


@dataclass
class _Acted:
    principal_id: str = ""
    tenants: Set[str] = field(default_factory=set)


_acted: ContextVar[Optional[_Acted]] = ContextVar("platform_acted", default=None)


def note_platform_action(principal: Any, tenant_id: Optional[str]) -> None:
    """Remember that a platform admin acted in ``tenant_id`` during this request (writes only)."""
    acted = _acted.get()
    if acted is None or principal is None:
        return
    tenant = normalize_tenant_id(tenant_id)
    if not tenant or tenant == ALL_TENANTS or is_platform_tenant_id(tenant):
        return
    if not is_platform_admin_roles(getattr(principal, "roles", None) or [], getattr(principal, "tenant_id", None)):
        return
    acted.principal_id = str(getattr(principal, "id", "") or "")
    acted.tenants.add(tenant)


def _record(acted: _Acted, method: str, route: str) -> None:
    from motet.core.audit.events import record_api_action
    from motet.core.distributed.tenant_valkey_sleep import waking

    created_at = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    for tenant in sorted(acted.tenants):
        # The row belongs to the tenant acted in: its sleeping Valkey wakes for it (a route that named the
        # tenant in its body, not its path or query, did not wake it).
        with waking(tenant):
            record_api_action({
                "command_id": str(uuid.uuid4()), "command_type": PLATFORM_ACTION_TYPE,
                "task_id": f"{method} {route}", "tenant_id": tenant,
                "principal_id": acted.principal_id, "created_at": created_at,
            })
        logger.info("platform_action_recorded", tenant_id=tenant, principal_id=acted.principal_id,
                    method=method, route=route)


class PlatformActionAudit:
    """ASGI middleware: one ``api.platform_action`` row per tenant a platform admin changed."""

    def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
        self.app = app

    async def __call__(self, scope: Dict[str, Any], receive: Callable[..., Any], send: Callable[..., Any]) -> None:
        method = str(scope.get("method") or "").upper()
        if scope.get("type") != "http" or method in SAFE_METHODS:
            await self.app(scope, receive, send)
            return
        acted = _Acted()
        token = _acted.set(acted)
        status: Dict[str, int] = {}

        async def _send(message: Dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                status["code"] = int(message.get("status") or 0)
            await send(message)

        try:
            await self.app(scope, receive, _send)
        finally:
            _acted.reset(token)
        if not acted.tenants or not (0 < status.get("code", 0) < 400):
            return
        route = getattr(scope.get("route"), "path", None) or str(scope.get("path") or "")
        try:
            await asyncio.to_thread(_record, acted, method, route)
        except Exception as exc:
            logger.warning("platform_action_record_failed", error=str(exc), tenants=sorted(acted.tenants))


__all__ = ["PLATFORM_ACTION_TYPE", "PlatformActionAudit", "note_platform_action"]
