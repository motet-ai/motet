"""
Motet - Shared API principal names

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-08

Description:
    Resolves principal ids on an API page to names and emails from the
    principal directory, scoped to the tenants the caller is reading, and
    searches the directory for a person by name, email or id. Used by the
    audit and cost APIs so Manage shows people rather than ids.

Dependencies:
    - motet.core.security.principal_directory: the directory (catalog database)
    - ..shared.models.PrincipalLabel: the response model

Usage:
    from motet.interfaces.api.shared.principals import resolve_principals
    names = await resolve_principals(["acme"], {row["principal_id"] for row in rows})
    # {"2e42ed13-…": PrincipalLabel(display_name="Acme Admin", email="admin@acme.localhost", ...)}

Notes:
    - ``tenant_ids`` None reads every tenant (a platform admin's all-tenants
      view); an empty list resolves nothing.
    - A directory that cannot be read leaves the ids unresolved (logged);
      the rows still load and the page shows the ids.
"""

from __future__ import annotations

import asyncio
from typing import Dict, Iterable, List, Optional, Sequence

import structlog

from .models import PrincipalLabel

logger = structlog.get_logger(__name__)


def _label(entry: object) -> PrincipalLabel:
    return PrincipalLabel(
        principal_id=str(getattr(entry, "principal_id")),
        display_name=getattr(entry, "display_name", "") or None,
        email=getattr(entry, "email", "") or None,
        last_seen_at=getattr(entry, "last_seen_at", None),
    )


async def resolve_principals(tenant_ids: Optional[Sequence[str]],
                             principal_ids: Iterable[Optional[str]]) -> Dict[str, PrincipalLabel]:
    """Names for the ids the directory knows in ``tenant_ids``; {} when it cannot be read."""
    from ....core.security.principal_directory import directory_enabled, get_principal_directory

    ids = {str(i) for i in principal_ids if i}
    if not ids or not directory_enabled():
        return {}
    try:
        found = await asyncio.to_thread(get_principal_directory().lookup, tenant_ids, ids)
    except Exception as exc:
        logger.error("principal_names_unavailable", tenant_ids=list(tenant_ids or []) or None, count=len(ids),
                     error=str(exc), error_type=type(exc).__name__)
        return {}
    return {pid: _label(entry) for pid, entry in found.items()}


async def search_principals(tenant_ids: Optional[Sequence[str]], query: str, *, limit: int) -> List[PrincipalLabel]:
    """People in ``tenant_ids`` whose name or email contains ``query``, or whose id it is; most recent first."""
    from ....core.security.principal_directory import directory_enabled, get_principal_directory

    if not directory_enabled():
        return []
    found = await asyncio.to_thread(get_principal_directory().search, tenant_ids, query, limit=limit)
    return [_label(entry) for entry in found]
