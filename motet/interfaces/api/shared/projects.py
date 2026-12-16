"""
Motet - Shared API Projects: which project a request works in

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    A project is the unit inside an organization (tenant) that separates
    data and credentials: memory, conversations, MCP OAuth tokens, bundle
    state and checkpoints are keyed by ``project_id``. Every request works
    in exactly one project, chosen here at the API boundary:

    1. The ``X-Project-Id`` header, when the request sends one.
    2. Otherwise the token's project claim (``MOTET_JWT_PROJECT_CLAIMS``).
    3. Otherwise ``default`` (``MOTET_PROJECT_ID``).

    A service account works only in the project stored on it; a request
    that names another is refused (403 ``access_denied``). The chosen
    project must be an active project of the caller's tenant in the
    catalog (``catalog.projects``); a missing or disabled one is 404
    ``project_not_found``. Any principal of the organization may use any
    of its active projects.

Dependencies:
    - motet.core.tenancy.tenant_registry: the project catalog
    - motet.core.commands.public_errors: ``project_not_found`` and ``access_denied``
    - motet.interfaces.api.shared.errors: ``PublicHTTPException``
    - motet.core.workers.concurrency_primitives: WorkerLock for the status cache
    - structlog.contextvars: the request's log context

Usage:
    from motet.interfaces.api.shared.projects import (
        PROJECT_HEADER, require_active_project, with_request_project,
    )

    principal = with_request_project(principal, request.headers.get(PROJECT_HEADER))
    require_active_project("acme", "research")   # 404 project_not_found unless active

Notes:
    - ``principal_for_connection`` (every route behind
      ``get_current_principal``, the chat WebSocket, the OAuth popup) applies
      ``with_request_project`` after the credentials are checked;
      ``principal.project_id`` is the request's project from then on.
      Routes behind ``get_authenticated_principal`` (the tenant or the
      platform, not a project) never reach it.
    - The request's log context carries ``project_id`` only from
      ``with_request_project`` on: the HTTP middleware binds the principal
      and tenant, never the token's project claim.
    - A project's status is cached in process for ``CACHE_SECONDS`` (5);
      the tenants API drops the entry when it updates or deletes a project.
    - A principal without a tenant (dev header login without
      ``X-Tenant-Id``) has no catalog to check and keeps the project named.
    - A catalog read that fails is 503 ``unavailable``: the request cannot
      be placed in a project, so it is not run.
"""

from __future__ import annotations

import time
from typing import Dict, Optional, Tuple

import structlog
from structlog.contextvars import bind_contextvars

from motet.core.commands.public_errors import PublicErrorCode, public_error
from motet.core.distributed.tenant_keys import normalize_tenant_id
from motet.core.security.provider_principals import principal_provider
from motet.core.types import Principal
from motet.core.workers.concurrency_primitives import WorkerLock

from .errors import PublicHTTPException

logger = structlog.get_logger(__name__)

PROJECT_HEADER = "X-Project-Id"
DEFAULT_PROJECT_ID = "default"
CACHE_SECONDS = 5.0
SERVICE_ACCOUNT_TYPE = "service_account"

_cache: Dict[Tuple[str, str], Tuple[float, Optional[str]]] = {}
_cache_lock = WorkerLock()


def _normalized(value: Optional[str]) -> str:
    return str(value or "").strip().lower()


def project_status(tenant_id: str, project_id: str) -> Optional[str]:
    """The project's catalog status (``active`` / ``disabled``), or None when the tenant has no such project."""
    key = (normalize_tenant_id(tenant_id), _normalized(project_id))
    now = time.monotonic()
    hit = _cache.get(key)
    if hit is not None and now - hit[0] < CACHE_SECONDS:
        return hit[1]
    from motet.core.tenancy.tenant_catalog_record import get_tenant_catalog_record

    try:
        row = get_tenant_catalog_record().get_project(*key)
    except Exception as exc:
        logger.error("project_status_read_failed", tenant_id=key[0], project_id=key[1], error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        raise PublicHTTPException(public_error(PublicErrorCode.UNAVAILABLE)) from exc
    status = (row.get("status") or "active") if row else None
    with _cache_lock:
        _cache[key] = (now, status)
    return status


def forget_project_status(tenant_id: Optional[str] = None, project_id: Optional[str] = None) -> None:
    """Drop one cached status, or all (the process that changed a project, tests)."""
    with _cache_lock:
        if tenant_id is None:
            _cache.clear()
        else:
            _cache.pop((normalize_tenant_id(tenant_id), _normalized(project_id)), None)


def require_active_project(tenant_id: str, project_id: str) -> str:
    """``project_id`` when it is an active project of ``tenant_id``; 404 ``project_not_found`` otherwise."""
    project = _normalized(project_id)
    status = project_status(tenant_id, project) if project else None
    if status != "active":
        logger.info("project_refused", tenant_id=normalize_tenant_id(tenant_id), project_id=project,
                    reason="disabled" if status else "not_found")
        raise PublicHTTPException(public_error(PublicErrorCode.PROJECT_NOT_FOUND))
    return project


def with_request_project(principal: Principal, requested: Optional[str]) -> Principal:
    """``principal`` working in the request's project, checked against the catalog.

    ``requested`` is the ``X-Project-Id`` header value, if any. A service
    account keeps its stored project and is refused another, and so is a
    person an identity provider signed in (the provider's project); anyone else
    gets the one named, else the project its token carries, else
    ``default``. The chosen project is bound to the request's log context
    (``project_id``), so every line the request logs from here names it.
    """
    named = _normalized(requested)
    current = _normalized(principal.project_id) or DEFAULT_PROJECT_ID
    claims = principal.claims or {}
    # Who works in one project only: a service account (its stored one), a provider's person (the provider's).
    pinned = ("service account" if claims.get("type") == SERVICE_ACCOUNT_TYPE
              else "sign-in" if principal_provider(principal) else None)
    if pinned and named and named != current:
        logger.info("project_refused", principal_id=principal.id, tenant_id=principal.tenant_id,
                    project_id=named, reason="pinned_project", pinned=pinned)
        raise PublicHTTPException(public_error(
            PublicErrorCode.ACCESS_DENIED,
            message=f"This {pinned} works only in project {current!r}.",
        ))
    project = named or current
    if principal.tenant_id:
        require_active_project(principal.tenant_id, project)
    bind_contextvars(project_id=project)
    if project == principal.project_id:
        return principal
    return principal.model_copy(update={"project_id": project})


__all__ = [
    "CACHE_SECONDS",
    "DEFAULT_PROJECT_ID",
    "PROJECT_HEADER",
    "forget_project_status",
    "project_status",
    "require_active_project",
    "with_request_project",
]
