"""
Motet - Platform Caller Check

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-17

Description:
    The checks a platform operation makes on its caller.

    ``require_platform_caller``: the command's envelope runs as the platform
    tenant and the entry was not stamped by the Valkey gateway (a platform
    process connects to Valkey directly). The HTTP API stamps the caller's
    own tenant on every envelope and a product-tenant principal can never
    obtain a platform-tenant one, so a schedule, chat turn or API call from
    tenant ``acme`` cannot provision domains, move seats, list every
    tenant, or deploy bundles: those envelopes say ``acme``.

    ``require_platform_or_seat_of``: the same, or tenant ``T`` asking for
    its own seats (a wake, an MCP server seat, a workspace seat). The
    envelope must name ``T``, the tenant the request is for; when the
    gateway stamped the entry, the stamp names ``T`` too (checked when the
    entry is received) and, where the operation says so, the stamp's role
    or seat id must be the one the request claims.

    ``require_operator_admin``: a platform admin's own request, from a turn
    in ``operator`` (the staff's organization): the envelope, and the
    gateway's stamp when there is one, name ``operator``, and the command's
    user grant, verified again here whatever the tenant's grant mode, signs
    ``motet-admin``. The roles a seat writes on a command are never read.

    ``require_platform_process``: an unstamped entry under the platform
    tenant or the tenant the operation is for: a command the platform
    worker sends a seat on a tenant's behalf (a claim), which no seat may
    send another.

Dependencies:
    - motet.core.workers.routing.filters.tenant: is_platform_tenant_id
    - motet.core.distributed.dispatch_stamp: the gateway's stamp
    - motet.core.security.user_grant_check: the signed roles of a request

Usage:
    from motet.core.tenancy.caller import is_platform_caller, require_platform_caller, require_platform_or_seat_of

    @motet.command(...)
    def deploy_bundle(data: DeployBundleData, motet: MotetContext) -> Dict[str, Any]:
        require_platform_caller(motet, "core.deploy_bundle")

    stamp = require_platform_or_seat_of(motet, "core.ensure_workspace_seat", data.tenant_id)

Notes:
    - Raise PermissionError, which the command decorator returns as the
      command's error.
    - Without a stamp (a host with no gateway) a tenant request is checked
      on the envelope alone: the platform runs it for the envelope's tenant
      and no other.
"""

from __future__ import annotations

from typing import Any, Optional

from motet.core.distributed.dispatch_stamp import DispatchStamp, current_stamp
from motet.core.distributed.tenant_keys import normalize_tenant_id


def _envelope_tenant(motet: Any) -> str:
    return normalize_tenant_id(getattr(motet, "tenant_id", ""))


def _is_platform(tenant: str) -> bool:
    from motet.core.distributed.tenant_keys import is_platform_tenant_id

    return bool(tenant) and is_platform_tenant_id(tenant)


def is_platform_caller(motet: Any) -> bool:
    """The command runs under the platform tenant and was sent by a platform process (no stamp)."""
    return _is_platform(_envelope_tenant(motet)) and current_stamp() is None


def require_platform_caller(motet: Any, command: str) -> None:
    """Refuse unless the command runs under the platform tenant, sent by a platform process."""
    if is_platform_caller(motet):
        return
    tenant = _envelope_tenant(motet)
    stamp = current_stamp()
    if stamp is not None:
        raise PermissionError(f"{command} is a platform operation; seat {stamp.seat_id!r} cannot invoke it")
    raise PermissionError(
        f"{command} is a platform operation; it was invoked under tenant "
        f"{tenant or '(none)'!r}"
    )


def require_platform_or_seat_of(
    motet: Any, command: str, tenant_id: str, *, role: Optional[str] = None, seat_id: Optional[str] = None,
) -> Optional[DispatchStamp]:
    """A platform caller (returns None), or tenant ``tenant_id`` asking for itself (returns its stamp, if any)."""
    if is_platform_caller(motet):
        return None
    envelope = _envelope_tenant(motet)
    stamp = current_stamp()
    tid = normalize_tenant_id(tenant_id)
    if not tid or _is_platform(tid) or envelope != tid:
        raise PermissionError(
            f"{command} for tenant {tid or '(none)'!r} was invoked under tenant {envelope or '(none)'!r}"
        )
    if stamp is not None:
        if stamp.tenant_id != tid:
            raise PermissionError(f"{command}: seat {stamp.seat_id!r} serves {stamp.tenant_id!r}, not {tid!r}")
        if role and stamp.role != role:
            raise PermissionError(f"{command} is for a {role} seat; {stamp.seat_id!r} is a {stamp.role or 'seat'}")
        if seat_id is not None and stamp.seat_id != seat_id:
            raise PermissionError(f"{command}: seat {stamp.seat_id!r} cannot act for seat {seat_id!r}")
    return stamp


def require_operator_admin(motet: Any, command: str) -> None:
    """Refuse unless a platform admin's turn in ``operator`` sent it, with a grant that signs ``motet-admin``."""
    from motet.core.distributed.tenant_keys import OPERATOR_TENANT_ID
    from motet.core.security.platform_roles import is_platform_admin_roles
    from motet.core.security.user_grant_check import verified_grant_roles

    envelope = _envelope_tenant(motet)
    stamp = current_stamp()
    if envelope != OPERATOR_TENANT_ID or (stamp is not None and stamp.tenant_id != OPERATOR_TENANT_ID):
        sender = f"seat {stamp.seat_id!r} of {stamp.tenant_id!r}" if stamp is not None else f"tenant {envelope or '(none)'!r}"
        raise PermissionError(f"{command} is for platform admins in {OPERATOR_TENANT_ID!r}; {sender} sent it")
    source = getattr(motet, "_command", None)
    if source is None:
        raise PermissionError(f"{command}: no command to check the caller's grant on")
    roles = verified_grant_roles(source)
    if not is_platform_admin_roles(roles, envelope):
        raise PermissionError(f"{command} needs the platform role; the caller's grant does not sign it")


def require_platform_process(motet: Any, command: str, tenant_id: str) -> None:
    """An unstamped entry under the platform tenant or ``tenant_id``: the platform acting for that tenant."""
    stamp = current_stamp()
    if stamp is not None:
        raise PermissionError(f"{command} is sent by the platform; seat {stamp.seat_id!r} cannot send it")
    envelope = _envelope_tenant(motet)
    tid = normalize_tenant_id(tenant_id)
    if _is_platform(envelope) or (tid and envelope == tid):
        return
    raise PermissionError(
        f"{command} for tenant {tid or '(none)'!r} was invoked under tenant {envelope or '(none)'!r}"
    )


__all__ = [
    "is_platform_caller", "require_operator_admin", "require_platform_caller", "require_platform_or_seat_of",
    "require_platform_process",
]
