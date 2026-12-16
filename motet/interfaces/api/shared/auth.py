"""
Motet - Shared API Authentication

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    Shared authentication utilities for all API endpoints. Two FastAPI
    dependencies cover every route: ``get_current_principal`` (the
    authenticated principal working in the request's project; for routes
    that act inside a project) and ``get_authenticated_principal`` (the
    authenticated principal in no project; for routes that act on the
    tenant or the platform). Credentials are always checked first
    (``authenticate_connection``: 401 / 403), so no request with missing or
    bad credentials is answered with a project error. Also the two
    authority questions every API asks by name:

    - ``is_platform_admin(p)``: ``p`` holds ``motet-admin`` and its tenant is
      ``operator``, the staff's organization. Only a platform admin acts across tenants.
    - ``is_tenant_admin(p, tenant_id)``: a platform admin, or ``p`` holds
      ``tenant-admin`` and ``tenant_id`` is its own tenant.

    The tenant is the organization the request names with
    ``X-Motet-Organization`` among the memberships the verified token lists
    (one membership needs no header; several and none named is 400
    ``organization_required``, a name not listed 403
    ``organization_not_member``), chosen in ``extract_principal``. The
    header narrows; it never adds a membership.

    require_tenant_access enforces the issue #214 invariant: a
    caller-supplied tenant_id is a name, not permission; naming another
    tenant needs a platform admin. A refusal names the role it wanted, and
    says when the caller's own role was ignored (``claims["ignored_roles"]``).
    require_project_access resolves a project a request acts in: any active
    project of the tenant, else 404 ``project_not_found``.

Dependencies:
    - fastapi: Web framework for REST API
    - motet.core.security: Authentication and principal extraction
    - motet.core.config: Configuration management
    - motet.core.types: Principal type definition
    - motet.core.security.principal_directory: who each authenticated principal is, per tenant

Usage:
    from motet.interfaces.api.shared.auth import (
        get_authenticated_principal,
        get_current_principal,
        is_platform_admin,
        require_platform_admin,
        require_tenant_access,
        require_tenant_admin,
    )

    @router.get("/endpoint")   # acts inside the request's project
    async def my_endpoint(principal: Principal = Depends(get_current_principal)):
        if is_platform_admin(principal):
            ...  # serve the whole catalog
        tenant_id = require_tenant_access(principal, None)

    @router.put("/settings")   # the tenant's, not a project's
    async def update(principal: Principal = Depends(get_authenticated_principal)):
        tenant_id = require_tenant_admin(principal, None)

Notes:
    - Config is created inside the function to avoid Pydantic v2 namespace inspection
      issues with pydantic-settings BaseSettings private attributes
    - Raises HTTPException 401 if authentication is required but not provided
    - Used by all API endpoints for consistent authentication
    - Roles on the principal are already scoped to its tenant by principal
      extraction (``motet.core.security.platform_roles``); these helpers
      also check the tenant, so a hand-built principal cannot skip it
    - ``principal_from_credentials`` authenticates a bearer token or API key
      that arrived outside the headers (a browser popup's query string)
      through the same ``extract_principal`` path, so nothing decodes a
      token by hand; it chooses no project (the caller applies
      ``with_request_project``)
    - ``authenticate_connection`` (behind both dependencies) records each
      principal's display name and email in the tenant's principal directory
      (``motet.core.security.principal_directory``), off the request and at
      most every few minutes, so Manage can name the people in its records
    - ``principal_for_connection`` is ``get_current_principal`` for any
      connection: the chat WebSocket authenticates its handshake with it.
      It places the authenticated principal in the request's project
      (``shared.projects.with_request_project``: ``X-Project-Id``, else the
      token's claim, else ``default``; an active catalog project or 404)
    - A request whose credentials already failed in this request
      (``cached_auth_failure``: the HTTP middleware reads the principal
      first) is answered with that failure, never as a missing credential
    - A person signed in through an organization's identity provider holds
      the role ``limited``: ``extract_principal`` refuses every route the
      role's table does not name (403 ``access_denied``) before either
      dependency returns, so a new route is closed to them until the table
      names it (``motet.core.security.role_permissions``)
    - ``get_authenticated_principal`` reads no ``X-Project-Id`` and checks no
      catalog; ``principal.project_id`` is None, and
      ``require_project_access`` checks every project for such a principal
    - Which router takes which dependency is pinned by
      ``tests/unit/interfaces/api/test_project_check_scope.py``
"""

from typing import Any, List, Optional, cast

from fastapi import HTTPException, Request, status
from starlette.requests import HTTPConnection
import structlog

from motet.core.security.auth import cached_auth_failure, extract_principal
from motet.core.security.principal_directory import note_seen
from motet.core.security.platform_roles import (
    PLATFORM_ADMIN_ROLE,
    TENANT_ADMIN_ROLE,
    ignored_role_reasons,
    is_platform_admin_roles,
    is_tenant_admin_roles,
)
from motet.core.distributed.tenant_keys import normalize_tenant_id
from motet.core.types import Principal
from motet.core.config import get_config

logger = structlog.get_logger(__name__)



def _ignored_hint(principal: Principal) -> str:
    """`` (...)`` naming the caller's ignored roles, or ``""``."""
    reasons = [reason for _, reason in ignored_role_reasons(principal.claims, principal.tenant_id) if reason]
    return f" ({'; '.join(reasons)})" if reasons else ""


def is_platform_admin(principal: Principal) -> bool:
    """True when the principal holds ``motet-admin`` and its tenant is ``operator``."""
    return is_platform_admin_roles(principal.roles or [], principal.tenant_id)


def is_tenant_admin(principal: Principal, tenant_id: Optional[str]) -> bool:
    """True for a platform admin, or ``tenant-admin`` acting in its own tenant ``tenant_id``."""
    return is_tenant_admin_roles(principal.roles or [], principal.tenant_id, tenant_id)


def require_platform_admin(principal: Principal, detail: str = "Needs the platform role") -> None:
    """Raise HTTP 403 unless the principal is a platform admin."""
    if not is_platform_admin(principal):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"{detail}: '{PLATFORM_ADMIN_ROLE}' in the 'operator' organization{_ignored_hint(principal)}",
        )


def require_tenant_admin(principal: Principal, requested_tenant_id: Optional[str]) -> str:
    """The tenant the caller administers, or HTTP 403.

    An omitted tenant is the caller's own. A platform admin names any
    tenant; a tenant admin only its own.
    """
    tenant_id = require_tenant_access(principal, requested_tenant_id)
    if not is_tenant_admin(principal, tenant_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Needs '{TENANT_ADMIN_ROLE}' of '{tenant_id}'{_ignored_hint(principal)}",
        )
    return tenant_id


def verified_principal_roles(principal: Principal, requested_role: Optional[str] = None) -> List[str]:
    """The roles a request carries into commands: the authenticated principal's, deduplicated.

    ``requested_role`` (the ``X-Role`` header) can only select a role the
    principal already holds; any other value is ignored and logged, so a
    header can never add a role (``X-Role: admin`` from a regular user
    must not reach admin tools or admin-only agents).
    """
    roles = list(dict.fromkeys(r for r in (principal.roles or []) if r))
    requested = (requested_role or "").strip()
    if requested and requested not in roles:
        logger.warning("requested_role_not_held_ignored", principal_id=principal.id, requested_role=requested)
    return roles


def held_role(principal: Principal, requested_role: Optional[str]) -> Optional[str]:
    """``requested_role`` when the principal holds it, else None."""
    requested = (requested_role or "").strip()
    return requested if requested and requested in (principal.roles or []) else None


def require_tenant_access(
    principal: Principal,
    requested_tenant_id: Optional[str],
    *,
    fallback: Optional[str] = None,
) -> str:
    """Return the tenant the caller may query, or raise HTTP 403.

    Copy this helper onto every new endpoint that accepts ``tenant_id``.
    The HTTP API is the tenant security boundary; workers trust the
    tenant stamped on the command. Invariant (issue #214):

    1. Identity comes from the principal, not the body or query.
    2. A request ``tenant_id`` / ``project_id`` / ``conversation_id`` is a
       name, not permission.
    3. Cross-tenant access requires ``is_platform_admin``; otherwise
       raise 403. Do not silently substitute the caller's tenant.

    An omitted or matching tenant is allowed and resolves to the
    caller's tenant. A different explicit tenant requires a platform admin.
    This decides which tenant; whether the caller may act there as an
    admin is ``require_tenant_admin``. A foreign tenant admitted here is
    noted for the request: a write that succeeds puts an
    ``api.platform_action`` row on that tenant's audit record
    (``platform_actions``).

    Args:
        principal: Authenticated principal
        requested_tenant_id: Caller-supplied tenant id, if any
        fallback: Tenant to use when the request omits one (defaults to
            ``principal.tenant_id``)

    Returns:
        The tenant id the request is authorized to use
    """
    resolved_fallback = normalize_tenant_id(fallback or principal.tenant_id) or None
    requested_tenant_id = normalize_tenant_id(requested_tenant_id) or None
    if not requested_tenant_id:
        if not resolved_fallback:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authenticated identity missing tenant",
            )
        return resolved_fallback
    if requested_tenant_id == resolved_fallback:
        return requested_tenant_id
    if not is_platform_admin(principal):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Not authorized to access another tenant{_ignored_hint(principal)}",
        )
    from .platform_actions import note_platform_action

    note_platform_action(principal, requested_tenant_id)
    return requested_tenant_id


def require_project_access(
    principal: Principal,
    requested_project_id: Optional[str],
    *,
    tenant_id: Optional[str] = None,
    fallback: Optional[str] = None,
) -> str:
    """Return the project a request acts in, or raise HTTP 404 ``project_not_found``.

    Any principal of an organization may use any of its active projects.
    The project is the one named, else ``fallback``, else the principal's
    (the request's project). It must be an active project of ``tenant_id``
    (an already-authorized tenant; defaults to the principal's), else 404.
    The principal's own project in its own tenant was checked when the
    request was placed in it and is not read again; a principal in no
    project (``get_authenticated_principal``) has every project checked.

    Args:
        principal: Authenticated principal
        requested_project_id: Caller-supplied project id, if any
        tenant_id: The tenant the request acts in, after ``require_tenant_access``
        fallback: Project to use when the request omits one (defaults to
            ``principal.project_id`` or ``default``)

    Returns:
        The project id the request acts in
    """
    from .projects import DEFAULT_PROJECT_ID, require_active_project

    placed = (principal.project_id or "").strip().lower()
    project = ((requested_project_id or "").strip() or fallback or placed or DEFAULT_PROJECT_ID).strip().lower()
    tenant = normalize_tenant_id(tenant_id or principal.tenant_id)
    if not tenant or (placed and project == placed and tenant == principal.tenant_id):
        return project
    return require_active_project(tenant, project)


async def get_current_principal(
    request: Request
) -> Principal:
    """The authenticated principal, working in the request's project (a FastAPI dependency).

    The dependency of every route that acts inside a project. Credentials
    are checked first (401 / 403); only an authenticated principal is then
    placed in its project (404 ``project_not_found`` when that project is
    not active in its tenant).
    """
    return await principal_for_connection(request)


async def get_authenticated_principal(request: Request) -> Principal:
    """The authenticated principal, in no project (a FastAPI dependency).

    For routes that act on the tenant or the platform rather than inside a
    project (sign-in, identity, the catalog, compute, code, keys, budgets,
    audit). ``X-Project-Id`` is not read and nothing is checked against the
    project catalog; ``principal.project_id`` is None.

    Raises:
        HTTPException: 401 if no principal is found, 403 if it lacks a
            subject or tenant
    """
    principal = authenticate_connection(request)
    return principal.model_copy(update={"project_id": None})


async def principal_for_connection(conn: HTTPConnection) -> Principal:
    """The authenticated principal of an HTTP request or a WebSocket handshake, in the request's project.

    ``authenticate_connection``, then ``with_request_project``
    (``X-Project-Id``, else the token's claim, else ``default``).

    Raises:
        HTTPException: 401 / 403 from authentication; 404
            ``project_not_found``, 403 ``access_denied`` or 503
            ``unavailable`` from the project check
    """
    from .projects import PROJECT_HEADER, with_request_project

    principal = authenticate_connection(conn)
    return with_request_project(principal, conn.headers.get(PROJECT_HEADER))


def authenticate_connection(conn: HTTPConnection) -> Principal:
    """The principal the connection's credentials authenticate, before any project is chosen.

    Credentials are read from the connection's headers exactly as for a
    request (JWT, ``sa_*`` service account, the configured API key).
    ``principal.project_id`` is the token's project claim or
    ``MOTET_PROJECT_ID``, not yet checked.

    Raises:
        HTTPException: 401 if no principal is found, 403 if it lacks a
            subject or tenant
    """
    # extract_principal reads headers, state and app, which every connection has.
    request = cast(Request, conn)
    # Create Config instance directly (reads from environment variables)
    # This avoids using Depends(Config) which triggers Pydantic v2 namespace inspection
    # that sees Config's private attributes from pydantic-settings BaseSettings
    cfg = get_config()
    principal = extract_principal(cfg, request)
    if not principal:
        failure = cached_auth_failure(request)
        if failure is not None:
            raise failure
        # If JWT auth is configured, provide a more specific 401 error when the token
        # is missing or invalid (e.g., issuer/audience mismatch, JWKS fetch failure).
        if getattr(cfg, "jwt_public_key_pem", None) or getattr(cfg, "jwt_jwks_url", None):
            try:
                from motet.core.security.auth import require_jwt_if_configured

                cache = None
                try:
                    if hasattr(request, "app") and hasattr(request.app.state, "_jwks_cache_obj"):
                        cache = request.app.state._jwks_cache_obj
                except Exception:
                    cache = None

                require_jwt_if_configured(cfg, request, cache=cache)
            except HTTPException:
                raise
            except Exception as e:
                logger.error("principal_extraction_failed", error=str(e), error_type=type(e).__name__, exc_info=True)
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Authentication required"
                )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required"
        )
    if not principal.id:
        logger.warning("principal_missing_sub_claim")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Authenticated identity missing subject claim"
        )
    if not principal.tenant_id:
        if getattr(cfg, "allow_insecure_principal_headers", False):
            logger.warning("principal_missing_tenant_claim_dev_mode", principal_id=principal.id)
        else:
            logger.error("principal_missing_tenant_claim", principal_id=principal.id)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Authenticated identity missing tenant claim"
            )
    note_seen(principal)
    return principal


def principal_from_credentials(*, bearer: str = "", api_key: str = "") -> Optional[Principal]:
    """The principal a bearer token (JWT or ``sa_*``) or API key authenticates, or None.

    For credentials that cannot ride a header (``window.open`` popups): they
    are placed on a synthetic request and verified by ``extract_principal``
    exactly as a header would be (JWT signature, service-account lookup,
    configured API key). Insecure principal headers are never consulted.
    None means the credentials do not authenticate. No project is chosen:
    the caller applies ``with_request_project``, whose refusal is the
    request's answer, not a credential failure.
    """
    headers = []
    if bearer:
        headers.append((b"authorization", f"Bearer {bearer}".encode("latin-1", "replace")))
    elif api_key:
        headers.append((b"x-api-key", api_key.encode("latin-1", "replace")))
    else:
        return None
    scope = {
        "type": "http", "method": "GET", "path": "/", "raw_path": b"/", "query_string": b"",
        "headers": headers, "client": ("127.0.0.1", 0), "server": ("localhost", 80), "scheme": "http",
    }
    try:
        principal = extract_principal(get_config(), Request(scope))
    except HTTPException:
        return None
    if principal is None or not principal.id or (principal.claims or {}).get("type") == "header":
        return None
    return principal


# --- Seat leases -------------------------------------------------------------

SEAT_LEASE_AUTH_TYPE = "seat_lease"


def principal_from_seat_lease(token: str) -> Optional[Principal]:
    """The seat a vault lease names, as a principal; None when ``token`` is not a lease.

    A Firecracker seat presents its lease: the seat registry says which
    seat, role and tenant the bearer is. An invalid, expired or revoked
    lease is a 401. ``claims.lease_hash`` binds a narrowed user grant to it.
    """
    from motet.core.distributed.seats.registry import LEASE_TOKEN_PREFIX, get_seat_registry
    from motet.core.security.user_grants import lease_confirmation

    if not token.startswith(LEASE_TOKEN_PREFIX):
        return None
    lease = get_seat_registry().verify_lease(token)
    if lease is None:
        raise HTTPException(status_code=401, detail="Invalid, expired or revoked seat lease")
    from motet.core.distributed.seats.registry import role_has_vault_access

    if not role_has_vault_access(lease.role):
        # A seat that serves its own stream link holds a lease for the Valkey gateway alone.
        logger.warning("seat_lease_refused_no_vault_access", seat_id=lease.seat_id, seat_role=lease.role)
        raise HTTPException(status_code=401, detail="This seat's lease is not accepted by the API")
    return Principal(
        id=f"seat:{lease.seat_id}",
        tenant_id=lease.tenant_id,
        roles=["seat", f"seat:{lease.role}"],
        claims={
            "auth_type": SEAT_LEASE_AUTH_TYPE, "seat_id": lease.seat_id, "seat_role": lease.role,
            "host_id": lease.host_id, "lease_hash": lease_confirmation(token),
        },
    )


def lease_bundle_id(principal: Any) -> Optional[str]:
    """The bundle a bundle seat's lease serves; None for any other principal.

    A bundle seat whose record names no bundle gets ``"!unknown-bundle"``,
    which no grant is narrowed to.
    """
    from motet.core.distributed.seats.registry import BUNDLE_SEAT_ROLE, get_seat_registry

    claims = getattr(principal, "claims", None) or {}
    if claims.get("auth_type") != SEAT_LEASE_AUTH_TYPE or claims.get("seat_role") != BUNDLE_SEAT_ROLE:
        return None
    record = get_seat_registry().get(str(claims.get("seat_id") or ""))
    bundle = str((record.fields or {}).get("bundle_id") or "") if record else ""
    return bundle or "!unknown-bundle"


async def get_seat_lease_principal(request: Request) -> Principal:
    """FastAPI dependency: a seat authenticated by its vault lease (Bearer); anything else is 401."""
    auth_header = request.headers.get("authorization", "")
    token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
    principal = principal_from_seat_lease(token) if token else None
    if principal is None:
        raise HTTPException(status_code=401, detail="Seat lease required")
    return principal

