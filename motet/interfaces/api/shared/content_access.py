"""
Motet - The API's read of a person's content through the one check

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    ``authorize_content_read`` is how an API route asks whether the caller
    may read an item of a person's content (a file, a person's facts). It
    builds the reader (a tenant admin of the item's organization or a
    platform admin is an admin), answers the owner's and a project share's
    reads without touching the catalog, and otherwise loads the
    organization's ``admin_data_access`` and the caller's open grants and
    runs ``motet.core.privacy.access.content_access``. Every read but the
    owner's writes its access row before the route returns anything.

Dependencies:
    - motet.core.privacy.access: the check and the access row
    - motet.core.privacy.grants: the caller's grants
    - motet.core.tenancy.tenant_registry: the organization's setting
    - ..shared.auth: whether the caller is an admin

Usage:
    from motet.interfaces.api.shared.content_access import authorize_content_read

    access = await authorize_content_read(principal, item, action="api.memory_view", reason=body.reason)

Notes:
    - A refusal answers 404 to someone with no standing (as if the item did
      not exist) and 403 to an admin with a code (``reason_needed`` or
      ``admin_access_off``) and a message naming why; an access row that cannot
      be written, or a setting or grants that cannot be read, answers 503
      and nothing is read.
"""

from __future__ import annotations

import asyncio
from typing import Optional

import structlog
from fastapi import HTTPException

from motet.core.privacy.access import (
    Access, AccessRefused, Item, Reader, RefusalWhy, content_access, ordinary_access, record_access,
)
from motet.core.commands.public_errors import PublicErrorCode, public_error
from motet.core.types import Principal

from .auth import is_tenant_admin
from .errors import PublicHTTPException

logger = structlog.get_logger(__name__)


def content_reader(principal: Principal, item: Item, *, project_id: Optional[str]) -> Reader:
    """The caller as a reader of ``item``, acting in ``project_id``."""
    return Reader(principal_id=principal.id, project_id=project_id, admin=is_tenant_admin(principal, item.tenant_id))


_REFUSAL_CODES = {RefusalWhy.ADMIN_ACCESS_OFF: PublicErrorCode.ADMIN_ACCESS_OFF,
                  RefusalWhy.REASON_NEEDED: PublicErrorCode.REASON_NEEDED}


def refusal_http(refused: AccessRefused) -> HTTPException:
    """The answer to a refused read: 404 for no standing, 403 with its code (``admin_access_off`` or
    ``reason_needed``) for an admin."""
    if refused.why is RefusalWhy.NOT_YOURS:
        return HTTPException(status_code=404, detail=refused.message)
    return PublicHTTPException(public_error(_REFUSAL_CODES[refused.why], refused.message))


def admin_access_off_http(message: str) -> HTTPException:
    """403 ``admin_access_off`` for an admin action the organization's setting refuses."""
    return PublicHTTPException(public_error(PublicErrorCode.ADMIN_ACCESS_OFF, message))


def _decide(reader: Reader, item: Item, reason: Optional[str]) -> Access:
    from motet.core.privacy.grants import get_grant_record
    from motet.core.tenancy.tenant_registry import TenantRegistry

    setting = TenantRegistry().get_tenant(item.tenant_id).admin_data_access
    grants = get_grant_record().active_for(item.tenant_id, reader.principal_id)
    return content_access(reader, item, setting=setting, grants=grants, reason=reason)


async def authorize_content_read(principal: Principal, item: Item, *, action: str, project_id: Optional[str] = None,
                                 reason: Optional[str] = None) -> Access:
    """The basis on which the caller reads ``item``, its access row written; raises HTTPException otherwise.

    ``project_id`` is the project the caller is acting in (default: the
    item's); ``action`` names the access row (``api.file_view``, ...).
    """
    reader = content_reader(principal, item, project_id=project_id if project_id is not None else item.project_id)
    access = ordinary_access(reader, item)
    try:
        if access is None:
            access = await asyncio.to_thread(_decide, reader, item, reason)
    except AccessRefused as refused:
        raise refusal_http(refused)
    except Exception as exc:
        logger.error("content_access_unavailable", action=action, tenant_id=item.tenant_id, item_ref=item.ref,
                     error=str(exc), error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="Access to this data cannot be checked right now")
    if not access.recorded:
        return access
    try:
        await asyncio.to_thread(record_access, access, reader, item, action=action)
    except Exception as exc:
        logger.error("content_access_unrecorded", action=action, tenant_id=item.tenant_id, item_ref=item.ref,
                     error=str(exc), error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The Audit record cannot be written; nothing was read")
    return access


__all__ = ["admin_access_off_http", "authorize_content_read", "content_reader", "refusal_http"]
