"""
Motet - Authentication Security

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Authentication security module for the Motet distributed framework.
    Provides comprehensive authentication capabilities including API key validation,
    JWT token handling with Keycloak support, service account tokens, and OAuth integration.
    Includes principal management, token caching, and distributed security coordination.

Dependencies:
    - fastapi: HTTP exception handling and request processing
    - typing: Type hints and annotations
    - Principal types and security definitions
    - redis: Service account token storage
    - jwt: JWT token verification

Usage:
    from motet.core.security.auth import require_api_key, extract_principal

    # Require API key
    require_api_key(config, request.headers.get("X-API-Key"))

    # Extract principal (supports JWT, service accounts, headers)
    principal = extract_principal(config, request)

Notes:
    - Provides comprehensive authentication capabilities
    - Includes API key validation and JWT token handling with signature verification
    - Supports Keycloak JWKS for public key discovery
    - Supports service account tokens for CLI/automation
    - Every principal's roles are scoped to its tenant (``platform_roles.scope_roles``)
      before caching: reserved names and ``motet-admin`` outside ``operator`` are
      dropped and recorded in ``claims["ignored_roles"]``; a ``tenant_scope``
      claim from the token is dropped
    - A JWT's roles are per organization (``platform_roles.identity_provider_roles``):
      ``motet-admin`` from the realm roles claim (``MOTET_JWT_ROLES_CLAIM``,
      default ``roles``), every other role from the tenant's own role groups
      in the membership claim (``{"acme": {"groups": ["/roles/{role}"]}}``).
      Any other realm role is ignored, with its reason in
      ``claims["ignored_role_reasons"]``
    - A JWT's membership claim (``MOTET_JWT_ORGANIZATION_CLAIM``, default
      ``organization``) lists every organization the person belongs to. The
      request names the one it acts in with ``X-Motet-Organization``
      (``ORGANIZATION_HEADER``): it becomes the tenant when the token lists
      it, else 403 ``organization_not_member``. A token with one membership
      needs no header; several and none named is 400
      ``organization_required`` (``OrganizationRefused``, never a default).
      The header only narrows among memberships the verified token proves.
      A service account or API key belongs to one tenant: a header naming
      another is 403. A tenant claim, or an organization or ``orgs`` group
      claim other than the membership claim, naming more than one
      organization is refused (403), never taken from claim order
    - The principal's ``project_id`` is the token's project claim (the first
      of ``MOTET_JWT_PROJECT_CLAIMS``, default ``project_id,project``), a
      service account's stored project, else ``MOTET_PROJECT_ID``
      (``default``). The API then applies ``X-Project-Id`` and checks the
      project against the catalog (``motet.interfaces.api.shared.projects``)
    - JWKS and static-key (``MOTET_JWT_PUBLIC_KEY_PEM``) verification both
      check ``MOTET_JWT_ISSUER`` and ``MOTET_JWT_AUDIENCE`` when set; a token
      without the configured audience is refused
    - A JWT that fails verification and is not an expired token is a failed
      authentication, counted per client IP and token by the failed-
      authentication limiter (``auth_failure_limit_per_minute``; 429 past
      it). A JWT whose signature, issuer and audience verify, that names a
      subject and has only expired, is 401 ``token expired`` with
      ``WWW-Authenticate: Bearer error="invalid_token"`` and is not counted:
      it cannot be forged, and the client's answer is a refresh
    - A seat lease (``sl_``) is not verified as a JWT and is not a failed
      authentication: the routes that accept one authenticate it themselves
      (``POST /api/v1/vault/resolve`` and the other seat-lease routes), so
      ``extract_principal`` returns no principal for it and records no
      failure. Sent to a route that wants a JWT it answers 401 ``seat lease
      not accepted here``, also not counted
    - A bearer JWT whose issuer is not the stack's own (``MOTET_JWT_ISSUER``,
      which must be set for this path) is an organization's identity
      provider's (``_provider_principal``). The request names the
      organization with ``X-Motet-Organization`` (none named is 400
      ``organization_required``); the token is verified with that
      provider's keys (``identity_provider_tokens``) and the person is
      ``idp:{provider_id}:{sub}`` with the role ``limited`` and the claim
      ``provider``. A request with an ``Origin`` the provider does not list
      is 403 ``access_denied``. A token no enabled provider of the
      organization verifies is a failed authentication, counted like any
      other; an expired one and unreadable keys (503) are not counted
    - A principal whose token verified is then checked against its
      organization's cut-off record (``_cut_off_failure``,
      ``principal_cutoffs``), whichever of the three issued the token: the
      stack's own sign-in, an organization's identity provider or a
      service account. 403 while the principal is disabled; 401 ``token
      revoked`` for a token issued before the principal was signed out
      everywhere or last enabled; 503 when the record cannot be read. None
      is counted as a failed authentication. The API key and the
      development headers are not checked: neither is a person's credential
    - ``limited`` comes only from that path: a sign-in token or a
      development header that names it has it dropped
      (``platform_roles.provider_role_reasons``)
    - A role that is a permission set (``role_permissions``) reaches only
      the routes its table names: ``extract_principal`` answers any other
      matched route, and a request with no matched route, 403
      ``access_denied`` (``AuthRefused``). ``labels_only=True`` skips that
      check for a caller that only labels the request (the HTTP
      middleware's log context); it authorizes nothing
    - Includes token caching and distributed security coordination
    - Supports comprehensive error handling and logging
    - Integrates with FastAPI and security system
    - Includes comprehensive observability and monitoring
"""

from __future__ import annotations

from typing import Optional, Any, Dict, List, cast
from urllib.parse import urlparse
import hashlib
import os
import time

from fastapi import HTTPException, Request
from starlette.requests import HTTPConnection
from ..commands.public_errors import PublicError, PublicErrorCode, public_error
from ..distributed.tenant_keys import normalize_tenant_id
from ..types import Principal
from .platform_roles import (
    IGNORED_ROLE_REASONS_CLAIM,
    IGNORED_ROLES_CLAIM,
    identity_provider_roles,
    provider_role_reasons,
    removed_from,
    scope_roles,
    warn_ignored_roles,
)
from .tenant_mapping import resolve_tenant_id
from .system_principals import is_reserved_system_principal_id
from .ratelimit import RateLimiter

import hmac
import structlog

logger = structlog.get_logger(__name__)

# Default claim keys for tenant extraction (used by both extract_principal and extract_principal_from_claims)
# These are checked in order; the first present value is used
DEFAULT_TENANT_CLAIMS = "tenant_id,tid,org_id,org,tenant"
DEFAULT_PROJECT_CLAIMS = "project_id,project"
AUTH_CACHE_ATTR = "_motet_auth_cache"
LOCAL_DEVELOPMENT_ENVIRONMENTS = {"local", "development", "dev", "test", "testing"}


def _resolve_project_id(cfg) -> str:
    """Return the server's default project from config or env, defaulting to 'default'."""
    return getattr(cfg, "project_id", None) or os.getenv("MOTET_PROJECT_ID", "default")


def _is_local_development_environment(cfg) -> bool:
    environment = str(
        getattr(cfg, "deployment_environment", "development") or "development"
    ).strip().lower()
    return environment in LOCAL_DEVELOPMENT_ENVIRONMENTS


def validate_insecure_principal_header_policy(cfg) -> None:
    """Fail closed when insecure principal headers are enabled outside local/test."""
    if not getattr(cfg, "allow_insecure_principal_headers", False):
        return

    environment = str(
        getattr(cfg, "deployment_environment", "development") or "development"
    ).strip().lower()

    if _is_local_development_environment(cfg):
        logger.warning(
            "Insecure principal headers enabled for local environment",
            environment=environment,
        )
        return

    if getattr(cfg, "allow_insecure_principal_headers_in_non_dev", False):
        logger.warning(
            "Insecure principal headers explicitly enabled in non-development environment",
            environment=environment,
        )
        return

    logger.error(
        "Refusing insecure principal headers outside local development",
        environment=environment,
    )
    raise RuntimeError(
        "MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS is only allowed in local/test "
        "environments unless MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS_IN_NON_DEV=true"
    )


def _get_cached_auth_result(request: Request) -> Optional[Dict[str, Any]]:
    try:
        cached = getattr(request.state, AUTH_CACHE_ATTR, None)
    except Exception:
        return None
    return cached if isinstance(cached, dict) and cached.get("computed") else None


def _set_cached_auth_result(
    request: Request,
    *,
    principal: Optional[Principal],
    failure: Optional[HTTPException],
) -> None:
    try:
        setattr(
            request.state,
            AUTH_CACHE_ATTR,
            {
                "computed": True,
                "principal": principal,
                "failure": failure,
            },
        )
    except Exception as e:
        logger.warning("auth_cache_state_update_failed", error=str(e))


def _trusted_proxy_networks(cfg: Any) -> List[Any]:
    import ipaddress

    networks: List[Any] = []
    for item in str(getattr(cfg, "trusted_proxy_cidrs", "") or "").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            logger.warning("trusted_proxy_cidr_invalid", cidr=item)
    return networks


def client_ip(request: Request, cfg: Any = None) -> str:
    """The address a limiter keys on: the peer, or the first ``X-Forwarded-For`` hop when the peer is a trusted proxy.

    ``X-Forwarded-For`` is set by whoever sends it, so it is read only when
    the connection comes from a proxy in ``MOTET_TRUSTED_PROXY_CIDRS`` (nginx
    on the host or in the compose network); a direct caller cannot choose its
    own limiter key or dodge the failed-authentication limiter.
    """
    import ipaddress

    peer = ""
    try:
        if request.client and request.client.host:
            peer = str(request.client.host)
    except Exception as e:
        logger.warning("client_ip_client_host_read_failed", error=str(e))
    if not peer:
        return "unknown"
    try:
        peer_address = ipaddress.ip_address(peer)
    except ValueError:
        return peer  # a unix socket or a test client's name: no proxy to trust
    if cfg is None:
        from motet.core.config import get_config

        cfg = get_config()
    if not any(peer_address in network for network in _trusted_proxy_networks(cfg)):
        return peer
    forwarded_for = request.headers.get("X-Forwarded-For", "").strip()
    first_hop = forwarded_for.split(",", 1)[0].strip() if forwarded_for else ""
    if not first_hop:
        return peer
    try:
        ipaddress.ip_address(first_hop)
    except ValueError:
        logger.warning("client_ip_forwarded_for_invalid", value=first_hop[:64])
        return peer
    return first_hop


def _token_fingerprint(token: str) -> str:
    if not token:
        return "missing"
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _get_auth_failure_rate_limiter(cfg, request: Request) -> RateLimiter:
    try:
        cached = getattr(request.app.state, "_auth_failure_rate_limiter", None)
        if cached is not None:
            return cached
    except Exception as e:
        logger.warning("auth_rate_limiter_cache_read_failed", error=str(e))

    limiter = RateLimiter(
        backend=getattr(cfg, "rate_limit_backend", "memory"),
        redis_url=getattr(cfg, "redis_url", None),
        limit_per_minute=getattr(cfg, "auth_failure_limit_per_minute", None),
        window_seconds=int(getattr(cfg, "auth_failure_window_seconds", 60) or 60),
    )
    try:
        setattr(request.app.state, "_auth_failure_rate_limiter", limiter)
    except Exception as e:
        logger.warning("auth_rate_limiter_cache_write_failed", error=str(e))
    return limiter


def _build_auth_failure_exception(
    cfg,
    request: Request,
    *,
    auth_type: str,
    token: str,
    detail: str,
    reason: str,
) -> HTTPException:
    client_ip_value = client_ip(request, cfg)
    token_id = _token_fingerprint(token)
    key = f"auth-failure:{auth_type}:{client_ip_value}:{token_id}"
    window_seconds = int(getattr(cfg, "auth_failure_window_seconds", 60) or 60)

    try:
        limiter = _get_auth_failure_rate_limiter(cfg, request)
        limiter.check(key)
    except HTTPException:
        logger.warning(
            "Authentication throttled",
            auth_type=auth_type,
            client_ip=client_ip_value,
            token_fingerprint=token_id,
            reason=reason,
        )
        return HTTPException(
            status_code=429,
            detail="too many failed authentication attempts",
            headers={"Retry-After": str(window_seconds)},
        )

    logger.warning(
        "Authentication failed",
        auth_type=auth_type,
        client_ip=client_ip_value,
        token_fingerprint=token_id,
        reason=reason,
    )
    return HTTPException(status_code=401, detail=detail)


EXPIRED_TOKEN_DETAIL = "token expired"


def _expired_token_failure(
    cfg, token: str, cache: Optional["_JWKSCache"]
) -> Optional[HTTPException]:
    """401 ``token expired`` when ``token`` is an expired JWT this server issued to a subject, else None.

    The signature, algorithm, issuer and audience must verify; only ``exp``
    is relaxed, and it must be in the past. Such a token is a person whose
    session ended, not a guessed credential: it cannot be made without the
    identity provider's key, so it is not counted by the failed-authentication
    limiter. The client renews its sign-in at ``/api/v1/auth/refresh``
    with its refresh handle (the expired token is not sent there).
    """
    claims = _verify_jwt_token(cfg, token, cache, allow_expired=True)
    if not claims:
        return None
    sub_key = getattr(cfg, "jwt_sub_claim", "sub") or "sub"
    exp = claims.get("exp")
    if not claims.get(sub_key) or not isinstance(exp, (int, float)) or exp > time.time():
        return None
    logger.info(
        "Authentication with an expired token",
        token_fingerprint=_token_fingerprint(token),
        expired_seconds_ago=int(time.time() - exp),
    )
    return HTTPException(
        status_code=401,
        detail=EXPIRED_TOKEN_DETAIL,
        headers={"WWW-Authenticate": 'Bearer error="invalid_token", error_description="token expired"'},
    )


def _jwt_failure(cfg, request: Request, token: str, cache: Optional["_JWKSCache"]) -> HTTPException:
    """The failure for a JWT that did not verify: expired (not counted) or invalid (counted, may be 429)."""
    expired = _expired_token_failure(cfg, token, cache)
    if expired is not None:
        return expired
    return _build_auth_failure_exception(
        cfg,
        request,
        auth_type="jwt",
        token=token,
        detail="invalid token",
        reason="jwt_verification_failed",
    )


ROUTE_TOKEN_NOT_ACCEPTED_DETAIL = "seat lease not accepted here"


def _route_authenticated_bearer(token: str) -> bool:
    """True when ``token`` is a seat lease, which its own routes authenticate.

    A lease is not a JWT, so verifying one as a JWT would always fail and
    count a failed authentication for a credential the platform issued.
    """
    from motet.core.distributed.seats.registry import LEASE_TOKEN_PREFIX

    return token.startswith(LEASE_TOKEN_PREFIX)


def _reject_reserved_system_principal(
    principal_id: str,
    *,
    source: str,
) -> None:
    """Reject user-authenticated principals that spoof reserved system namespace."""
    if not is_reserved_system_principal_id(principal_id):
        return
    logger.warning(
        "Rejected reserved system principal in user auth path",
        principal_id=principal_id,
        source=source,
    )
    raise HTTPException(
        status_code=403,
        detail="Reserved principal namespace is not allowed for user-authenticated requests",
    )


def _build_host_override_headers(cfg, target_url: str) -> Optional[Dict[str, str]]:
    """
    Some IdPs require the Host header to match the public URL even when we
    connect via an internal hostname (e.g., docker network alias).
    """
    public_url = getattr(cfg, "keycloak_public_url", None)
    if not public_url:
        return None

    try:
        target_host = urlparse(target_url).hostname
        public_host = urlparse(public_url).hostname
    except ValueError:
        return None

    if not target_host or not public_host or target_host == public_host:
        return None

    return {"Host": public_host}


def require_api_key(cfg, header_value: Optional[str]) -> None:
    if cfg.api_key and not hmac.compare_digest(str(header_value or ""), str(cfg.api_key)):
        raise HTTPException(status_code=401, detail="invalid api key")


class _JWKSCache:
    def __init__(self) -> None:
        self._data: dict[str, Any] | None = None
        self._loaded: float = 0.0

    def get(self) -> Optional[dict[str, Any]]:
        return self._data

    def set(self, jwks: dict[str, Any], ts: float) -> None:
        self._data = jwks
        self._loaded = ts

    @property
    def loaded(self) -> float:
        return self._loaded


def _get_request_jwks_cache(request: Request) -> _JWKSCache:
    """Retrieve or create the per-app JWKS cache stored on request.app.state."""
    try:
        cached = getattr(request.app.state, "_jwks_cache_obj", None)
        if cached is not None:
            return cached
    except Exception as e:
        logger.warning("jwks_cache_read_failed", error=str(e))

    cache = _JWKSCache()
    try:
        setattr(request.app.state, "_jwks_cache_obj", cache)
    except Exception as e:
        logger.warning("jwks_cache_write_failed", error=str(e))
    return cache


def require_jwt_if_configured(cfg, request: Request, *, cache: Optional[_JWKSCache] = None) -> None:
    """Gate that raises HTTPException when JWT is configured but the token is missing or invalid."""
    if not (getattr(cfg, "jwt_public_key_pem", None) or getattr(cfg, "jwt_jwks_url", None)):
        return
    try:
        import jwt as _jwt  # type: ignore  # noqa: F401
    except ImportError:
        raise HTTPException(status_code=500, detail="jwt support not available")
    cached = _get_cached_auth_result(request)
    if cached:
        failure = cached.get("failure")
        principal = cached.get("principal")
        if failure is not None:
            raise failure
        if principal is not None:
            return

    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        if getattr(cfg, "allow_insecure_principal_headers", False):
            return
        failure = HTTPException(status_code=401, detail="missing bearer token")
        _set_cached_auth_result(request, principal=None, failure=failure)
        raise failure
    token = auth.split(" ", 1)[1].strip()
    if _route_authenticated_bearer(token):
        failure = HTTPException(status_code=401, detail=ROUTE_TOKEN_NOT_ACCEPTED_DETAIL)
        _set_cached_auth_result(request, principal=None, failure=failure)
        raise failure

    jwks_cache = cache or _get_request_jwks_cache(request)
    claims = _verify_jwt_token(cfg, token, jwks_cache)
    if claims is not None:
        return

    failure = _jwt_failure(cfg, request, token, jwks_cache)
    _set_cached_auth_result(request, principal=None, failure=failure)
    raise failure


def _first_present(d: Dict[str, Any], keys: List[str]) -> Optional[Any]:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def _to_list(val: Any) -> List[str]:
    if val is None:
        return []
    if isinstance(val, list):
        return [str(v) for v in val if v is not None]
    s = str(val)
    if "," in s:
        return [p.strip() for p in s.split(",") if p.strip()]
    if " " in s:
        return [p.strip() for p in s.split(" ") if p.strip()]
    return [s]


def _normalize_org_slug(value: Any) -> Optional[str]:
    """
    Normalize organization identifiers emitted by Keycloak's Organizations feature.
    Accepts strings, lists, and nested dictionaries and returns a lowercase slug.
    """
    if value is None:
        return None
    if isinstance(value, (list, tuple, set)):
        for item in value:
            slug = _normalize_org_slug(item)
            if slug:
                return slug
        return None
    if isinstance(value, dict):
        for key in ("slug", "name", "id", "identifier", "tenant", "tenant_id", "org", "org_id"):
            if key in value:
                slug = _normalize_org_slug(value[key])
                if slug:
                    return slug
        # Handle Keycloak organization mapper which returns { "<slug>": {...} }
        for key, nested in value.items():
            slug = _normalize_org_slug(key)
            if slug:
                return slug
            slug = _normalize_org_slug(nested)
            if slug:
                return slug
        return None
    slug = str(value).strip()
    if not slug:
        return None
    slug = slug.replace("\\", "/").strip("/")
    if slug.startswith("orgs/"):
        slug = slug[len("orgs/"):]
    slug = slug.replace("/", "-").replace(" ", "-")
    slug = slug.lower()
    return slug or None


_ORG_OBJECT_KEYS = ("slug", "name", "id", "identifier", "tenant", "tenant_id", "org", "org_id")


def _org_slugs(value: Any) -> List[str]:
    """Every organization a claim value names, as slugs, deduplicated in order.

    A Keycloak membership claim is ``{"<slug>": {...}, ...}`` with one key
    per organization; a list names one per item; an object carrying
    ``slug`` / ``id`` / ... names one.
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        out: List[str] = []
        for item in value:
            out.extend(_org_slugs(item))
        return list(dict.fromkeys(out))
    if isinstance(value, dict):
        # A membership map's values are objects; an organization named "id" or "name" is still a key.
        is_membership_map = bool(value) and all(isinstance(entry, dict) for entry in value.values())
        if not is_membership_map and any(key in value for key in _ORG_OBJECT_KEYS):
            slug = _normalize_org_slug(value)
            return [slug] if slug else []
        return list(dict.fromkeys(s for s in (_normalize_org_slug(key) for key in value) if s))
    slug = _normalize_org_slug(value)
    return [slug] if slug else []


ORGANIZATION_HEADER = "X-Motet-Organization"


class AuthRefused(HTTPException):
    """A refusal authentication makes that the API renders in the public error shape (``error``)."""

    def __init__(self, code: PublicErrorCode, message: Optional[str] = None) -> None:
        error = public_error(code, message)
        super().__init__(status_code=error.http_status, detail=error.message)
        self.error: PublicError = error


class OrganizationRefused(AuthRefused):
    """The request's organization is not one the token lists, or the token lists several and none is named.

    403 ``organization_not_member`` or 400 ``organization_required``.
    """


def requested_organization(conn: HTTPConnection) -> Optional[str]:
    """The organization a request names (``X-Motet-Organization``), normalized; None when it names none."""
    return normalize_tenant_id(conn.headers.get(ORGANIZATION_HEADER)) or None


def _membership_claim(cfg) -> str:
    return (getattr(cfg, "jwt_organization_claim", "") or "").strip() or "organization"


def token_memberships(cfg, claims: Dict[str, Any]) -> List[str]:
    """Every organization the verified token's membership claim lists, as slugs, in claim order.

    An organization the person was removed from (its ``removed`` group) is
    not listed: a request naming it is refused like any other non-member's.
    """
    memberships = claims.get(_membership_claim(cfg))
    return [slug for slug in _org_slugs(memberships) if not removed_from(memberships, slug)]


def _not_member(requested: str, origin: str) -> OrganizationRefused:
    logger.warning("organization_not_member", organization=requested, origin=origin)
    return OrganizationRefused(
        PublicErrorCode.ORGANIZATION_NOT_MEMBER, f"You are not a member of the organization '{requested}'.",
    )


def _mapped_tenant(cfg, slug: str, claims: Dict[str, Any]) -> str:
    """``slug`` after ``MOTET_TENANT_ID_MAP_JSON``; ``slug`` itself, unlogged, when no mapping is set."""
    if not (getattr(cfg, "tenant_id_map_json", None) or "").strip():
        return slug
    return normalize_tenant_id(resolve_tenant_id(cfg, slug, claims))


def _choose_membership(cfg, claims: Dict[str, Any], memberships: List[str], requested: Optional[str]) -> str:
    """The membership a request acts in: the one it names, or the only one."""
    if requested:
        if requested in memberships:
            return requested
        for slug in memberships:
            if _mapped_tenant(cfg, slug, claims) == requested:
                return slug
        raise _not_member(requested, "membership_claim")
    if len(memberships) == 1:
        return memberships[0]
    logger.info("organization_required", organizations=memberships)
    raise OrganizationRefused(
        PublicErrorCode.ORGANIZATION_REQUIRED,
        f"You belong to more than one organization ({', '.join(memberships)}); "
        f"name one with {ORGANIZATION_HEADER}.",
    )


def _require_requested(cfg, claims: Dict[str, Any], candidate: str, requested: Optional[str], origin: str) -> None:
    """403 when a request names an organization other than the one a single-tenant claim gives."""
    if requested and requested != candidate and requested != _mapped_tenant(cfg, candidate, claims):
        raise _not_member(requested, origin)


def _refuse_ambiguous_organization(value: Any, origin: str) -> None:
    """403 when a claim names more than one organization: the tenant must be chosen at sign-in, not guessed."""
    slugs = _org_slugs(value)
    if len(slugs) > 1:
        logger.warning("tenant_claim_ambiguous", origin=origin, organizations=slugs)
        raise HTTPException(
            status_code=403,
            detail=f"This sign-in names more than one organization ({', '.join(slugs)}); choose one when signing in",
        )


def _extract_tenant_candidate(
    cfg, claims: Dict[str, Any], tenant_keys: List[str], organization: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """
    Determine the raw tenant identifier by checking standard tenant claims first,
    then the membership claim (the organization ``organization`` names among
    them), then other organization metadata and the group hierarchy.
    Returns (candidate_value, origin_hint). A single-tenant claim that names
    more than one organization is refused (403) rather than resolved to
    whichever comes first; ``organization`` must be the tenant found
    (``OrganizationRefused``).
    """
    # The membership claim lists organizations; it is never a single-tenant claim.
    membership_key = _membership_claim(cfg)
    candidate = _first_present(claims, [k for k in tenant_keys if k != membership_key])
    origin = "tenant_claim" if candidate else None
    if candidate:
        _refuse_ambiguous_organization(candidate, "tenant_claim")
        # Keycloak (or other IdPs) may send the full organization object in a tenant claim;
        # normalize dict/list to a slug so we never use str(dict) as tenant_id in Redis keys.
        normalized = _normalize_org_slug(candidate) or str(candidate)
        _require_requested(cfg, claims, normalized, organization, "tenant_claim")
        return normalized, origin

    memberships = token_memberships(cfg, claims)
    if memberships:
        return _choose_membership(cfg, claims, memberships, organization), f"organization_claim:{membership_key}"
    listed = _org_slugs(claims.get(membership_key))
    if listed:
        # Every organization the token lists has removed this person: no other claim makes them a member.
        raise _not_member(organization or listed[0], "membership_removed")

    org_claims: List[str] = []
    fallback_org_claims = [
        "organization",
        "organization_name",
        "organization_slug",
        "organization_id",
        "organization_domain",
        "organization_path",
        "org_slug",
        "org_domain",
    ]
    for key in fallback_org_claims:
        if key not in org_claims:
            org_claims.append(key)
    
    for key in org_claims:
        if key == membership_key:
            continue
        _refuse_ambiguous_organization(claims.get(key), f"organization_claim:{key}")
        candidate = _normalize_org_slug(claims.get(key))
        if candidate:
            origin = f"organization_claim:{key}"
            _require_requested(cfg, claims, candidate, organization, origin)
            return candidate, origin
    
    for key in ("orgs", "org_hierarchy"):
        if key == "orgs":
            _refuse_ambiguous_organization(claims.get(key), "group_path:orgs")
        candidate = _normalize_org_slug(claims.get(key))
        if candidate:
            origin = f"group_path:{key}"
            _require_requested(cfg, claims, candidate, organization, origin)
            return candidate, origin
    
    if organization:
        raise _not_member(organization, "no_tenant_claim")
    return None, None


def _extract_project_candidate(cfg, claims: Dict[str, Any], project_keys: List[str]) -> tuple[Optional[str], Optional[str]]:
    """
    Determine the project by checking the configured project claim keys.
    Returns (candidate_value, origin_hint).
    
    Args:
        cfg: Configuration object
        claims: JWT claims dictionary
        project_keys: List of claim keys to check for project_id
        
    Returns:
        Tuple of (project_id value or None, origin hint or None)
    """
    candidate = _first_present(claims, project_keys)
    origin = "project_claim" if candidate else None
    if candidate:
        # Normalize project_id (lowercase, strip whitespace)
        project_id = str(candidate).strip().lower()
        if project_id:
            return project_id, origin
    
    return None, None


def _issuer_audience_kwargs(cfg) -> Dict[str, Any]:
    """``jwt.decode`` issuer and audience checks from ``MOTET_JWT_ISSUER`` / ``MOTET_JWT_AUDIENCE``."""
    kwargs: Dict[str, Any] = {}
    if getattr(cfg, "jwt_issuer", None):
        kwargs["issuer"] = cfg.jwt_issuer
    if getattr(cfg, "jwt_audience", None):
        kwargs["audience"] = cfg.jwt_audience
    return kwargs


def _verify_jwt_token(
    cfg, token: str, cache: Optional[_JWKSCache] = None, *, allow_expired: bool = False
) -> Optional[Dict[str, Any]]:
    """
    Verify JWT token signature and return claims.
    
    Args:
        cfg: Configuration object
        token: JWT token string
        cache: Optional JWKS cache
        allow_expired: Skip only the ``exp`` check (signature, algorithm,
            issuer and audience are still verified), to tell an expired
            token from an invalid one (``_expired_token_failure``). Nothing
            accepts an expired token as a credential.
        
    Returns:
        Verified JWT claims if valid, None otherwise
    """
    try:
        import jwt  # type: ignore
        from jwt import InvalidTokenError  # type: ignore
    except Exception:
        logger.warning("JWT library not available")
        return None
    
    decode_options = {"verify_exp": False} if allow_expired else {}
    try:
        if getattr(cfg, "jwt_jwks_url", None):
            # JWKS-based verification (Keycloak, Auth0, etc.)
            import time as _t
            import requests  # type: ignore
            
            # Get or create cache
            if cache is None:
                cache = _JWKSCache()
            
            # Fetch JWKS if cache expired
            now = _t.time()
            ttl = int(getattr(cfg, "jwt_jwks_cache_ttl_seconds", 300))
            if not cache.get() or now - cache.loaded > ttl:
                try:
                    headers = _build_host_override_headers(cfg, cfg.jwt_jwks_url)
                    resp = requests.get(cfg.jwt_jwks_url, timeout=3, headers=headers or None)
                    resp.raise_for_status()
                    jwks = resp.json()
                    cache.set(jwks, now)
                    logger.debug("JWKS cache refreshed", url=cfg.jwt_jwks_url)
                except Exception as e:
                    logger.error("Failed to fetch JWKS", url=cfg.jwt_jwks_url, error=str(e))
                    # Use cached JWKS if available, even if expired
                    if not cache.get():
                        return None
            
            jwks = cache.get() or {}
            
            # Get key ID from token header
            unverified_header = jwt.get_unverified_header(token)
            kid = unverified_header.get("kid")
            
            if not kid:
                logger.warning("JWT token missing kid in header")
                return None
            
            from jwt.algorithms import RSAAlgorithm

            # Find matching key in JWKS
            key = None
            for k in jwks.get("keys", []):
                if k.get("kid") == kid:
                    try:
                        key = RSAAlgorithm.from_jwk(k)
                        break
                    except Exception as e:
                        logger.warning("Failed to parse JWK", kid=kid, error=str(e))
                        continue
            
            if not key:
                logger.warning("JWKS key not found", kid=kid)
                return None
            
            # Verify and decode token
            algs = [a.strip() for a in (getattr(cfg, "jwt_alg_allowlist", "RS256") or "RS256").split(",") if a.strip()]
            leeway = int(getattr(cfg, "jwt_leeway_seconds", 0) or 0)

            try:
                claims = jwt.decode(
                    token, key=key, algorithms=algs, leeway=leeway, options=decode_options,
                    **_issuer_audience_kwargs(cfg),
                )  # type: ignore[arg-type]
            except InvalidTokenError as e:
                logger.debug("JWT decode failed", error=str(e), issuer=getattr(cfg, "jwt_issuer", None), audience=getattr(cfg, "jwt_audience", None))
                return None

            return dict(claims) if isinstance(claims, dict) else None

        elif getattr(cfg, "jwt_public_key_pem", None):
            # Static public key verification
            algs = [a.strip() for a in (getattr(cfg, "jwt_alg_allowlist", "RS256") or "RS256").split(",") if a.strip()]
            leeway = int(getattr(cfg, "jwt_leeway_seconds", 0) or 0)

            claims = jwt.decode(
                token, cfg.jwt_public_key_pem, algorithms=algs, leeway=leeway, options=decode_options,
                **_issuer_audience_kwargs(cfg),
            )  # type: ignore[arg-type]

            return dict(claims) if isinstance(claims, dict) else None
        else:
            # JWT not configured
            return None
            
    except InvalidTokenError as e:
        logger.debug("Invalid JWT token", error=str(e))
        return None
    except Exception as e:
        logger.warning("JWT verification failed", error=str(e), exc_info=True)
        return None


def extract_principal(cfg, request: Request, *, labels_only: bool = False) -> Optional[Principal]:
    """The request's Principal (see ``_extract_principal``); 403 when its tenant is disabled, 503 when its
    tenant's status cannot be read, 403 when its role is a permission set that does not hold the route.

    ``labels_only`` is for the request middleware, which runs before a
    route is matched and uses the principal only to label the request: it
    skips the route check, which the route's own authentication makes.
    """
    principal = _extract_principal(cfg, request)
    if principal is not None:
        from motet.core.tenancy.tenant_status import (
            TenantDisabledError, TenantStatusUnreadable, require_tenant_enabled,
        )

        try:
            require_tenant_enabled(principal.tenant_id)
        except TenantDisabledError:
            logger.info("tenant_disabled_refused", principal_id=principal.id, tenant_id=principal.tenant_id)
            raise HTTPException(status_code=403, detail=f"Tenant {principal.tenant_id} is disabled")
        except TenantStatusUnreadable:
            logger.error("tenant_status_unreadable_refused", principal_id=principal.id, tenant_id=principal.tenant_id)
            raise HTTPException(status_code=503, detail="The organization's status could not be checked; try again")
        if not labels_only:
            _require_route_permission(request, principal)
    return principal


def _require_route_permission(request: Request, principal: Principal) -> None:
    """403 when the principal holds a role that is a permission set and the matched route is not in it.

    The check runs wherever a route authenticates. Credentials checked
    with no matched route (a synthetic request) are refused: such a role
    reaches only the routes its table names.
    """
    from .role_permissions import permission_roles, route_refusal

    if not permission_roles(principal.roles):
        return
    route = request.scope.get("route")
    refusal = route_refusal(principal.roles, request.scope.get("method"), str(getattr(route, "path", "") or ""))
    if refusal:
        logger.info("route_refused_for_role", principal_id=principal.id, tenant_id=principal.tenant_id,
                    roles=list(principal.roles), route=getattr(route, "path", None))
        raise AuthRefused(PublicErrorCode.ACCESS_DENIED, refusal)


def cached_auth_failure(request: Request) -> Optional[HTTPException]:
    """The failure this request's credentials already produced, if any (set by ``extract_principal``)."""
    cached = _get_cached_auth_result(request)
    return cached.get("failure") if cached else None


def _provider_issuer(cfg, token: str) -> Optional[str]:
    """The issuer of a bearer JWT that is not the stack's own sign-in's, else None.

    Read from the token before it is verified, only to choose whose keys
    verify it. A stack with no issuer configured (``MOTET_JWT_ISSUER``)
    cannot tell its own tokens by name, so it accepts no identity
    provider's.
    """
    stack_issuer = (getattr(cfg, "jwt_issuer", None) or "").strip()
    if not stack_issuer:
        return None
    from .identity_provider_tokens import unverified_issuer

    issuer = unverified_issuer(token)
    return issuer if issuer and issuer != stack_issuer else None


def _cut_off_failure(
    request: Request, principal: Principal, *, issued_at: Optional[float], token: str, auth_type: str,
) -> Optional[HTTPException]:
    """Why a principal whose credential verified is refused all the same, or None.

    The organization's cut-off record (``principal_cutoffs``) is read for
    every principal a token authenticates: 403 while the principal is
    disabled, 401 ``token revoked`` for a token issued before the
    principal was signed out everywhere or last enabled (``issued_at`` is
    the token's ``iat``; None for a credential that has none, which only a
    disabled principal is refused with). A record that cannot be read
    answers 503. None of them counts as a failed authentication: the
    credential is genuine.
    """
    if not principal.id or not principal.tenant_id:
        return None
    from .principal_cutoffs import REFUSAL_DISABLED, token_refusal

    try:
        refusal = token_refusal(str(principal.tenant_id), principal.id, issued_at=issued_at)
    except Exception as exc:
        logger.error("principal_cutoff_read_failed", tenant_id=principal.tenant_id, principal_id=principal.id,
                     auth_type=auth_type, error=str(exc), error_type=type(exc).__name__, exc_info=True)
        return HTTPException(status_code=503, detail="Whether this sign-in is still allowed could not be read; try again")
    if refusal is None:
        return None
    logger.info("principal_cut_off_refused", tenant_id=principal.tenant_id, principal_id=principal.id,
                reason=refusal, auth_type=auth_type, token_fingerprint=_token_fingerprint(token))
    if refusal == REFUSAL_DISABLED:
        return HTTPException(status_code=403, detail="This person is disabled in the organization.")
    return HTTPException(
        status_code=401, detail="token revoked",
        headers={"WWW-Authenticate": 'Bearer error="invalid_token", error_description="token revoked"'},
    )


def _issued_at(claims: Dict[str, Any]) -> float:
    """A token's ``iat`` in epoch seconds; 0 when it carries none, so any revocation refuses it."""
    try:
        return float(claims.get("iat") or 0)
    except (TypeError, ValueError):
        return 0.0


def _provider_principal(cfg, request: Request, token: str, issuer: str) -> Optional[Principal]:
    """The person an organization's identity provider vouches for with ``token``.

    The request names the organization (400 ``organization_required``
    otherwise). A token that does not verify for that organization's
    provider is a failed authentication (cached on the request, None
    returned, as for the stack's own tokens); an expired one answers 401
    ``token expired`` and is not counted. A request with an ``Origin``
    must name one of the provider's origins (403).
    """
    from .identity_provider_tokens import TokenRefused, provider_sign_in

    tenant_id = requested_organization(request)
    if not tenant_id:
        logger.info("organization_required", origin="identity_provider")
        raise OrganizationRefused(
            PublicErrorCode.ORGANIZATION_REQUIRED,
            f"This token is not from Motet's own sign-in; name its organization with {ORGANIZATION_HEADER}.",
        )
    try:
        principal, provider, issued_at = provider_sign_in(
            token, issuer, tenant_id=tenant_id, leeway=int(getattr(cfg, "jwt_leeway_seconds", 0) or 0),
        )
    except TokenRefused as refused:
        if refused.counted:
            failure = _build_auth_failure_exception(
                cfg, request, auth_type="identity_provider", token=token, detail=refused.detail,
                reason=refused.reason,
            )
        else:
            logger.info("identity_provider_token_refused", tenant_id=tenant_id, reason=refused.reason,
                        token_fingerprint=_token_fingerprint(token))
            headers = ({"WWW-Authenticate": f'Bearer error="invalid_token", error_description="{refused.detail}"'}
                       if refused.status == 401 else None)
            failure = HTTPException(status_code=refused.status, detail=refused.detail, headers=headers)
        _set_cached_auth_result(request, principal=None, failure=failure)
        return None
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("identity_provider_read_failed", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        failure = HTTPException(status_code=503, detail="The organization's identity providers could not be read; try again")
        _set_cached_auth_result(request, principal=None, failure=failure)
        return None
    origin = (request.headers.get("Origin") or "").strip().lower()
    if origin and origin not in provider.origins:
        logger.warning("identity_provider_origin_refused", tenant_id=tenant_id, provider_id=provider.provider_id,
                       origin=origin)
        raise AuthRefused(PublicErrorCode.ACCESS_DENIED, "This origin is not one the identity provider lists.")
    _reject_reserved_system_principal(principal.id, source="identity_provider")
    cut_off = _cut_off_failure(request, principal, issued_at=issued_at, token=token, auth_type="identity_provider")
    if cut_off is not None:
        _set_cached_auth_result(request, principal=None, failure=cut_off)
        return None
    logger.info("identity_provider_authenticated", principal_id=principal.id, tenant_id=principal.tenant_id,
                provider_id=provider.provider_id)
    return principal


def _scoped_principal(
    principal: Principal, *, source: str, ignored_reasons: Optional[Dict[str, str]] = None,
) -> Principal:
    """``principal`` with only the roles that apply in its tenant; ignored ones go to ``claims``.

    ``ignored_reasons`` are roles already dropped for their source (a JWT's
    realm roles), with why.
    """
    claims = dict(principal.claims or {})
    claims.pop("tenant_scope", None)
    provider_given = provider_role_reasons(principal.roles)
    kept, ignored = scope_roles([r for r in principal.roles if r not in provider_given], principal.tenant_id)
    reasons = {**dict(ignored_reasons or {}), **provider_given}
    ignored = list(dict.fromkeys([*reasons, *ignored]))
    if ignored:
        warn_ignored_roles(principal.id, principal.tenant_id, ignored, source=source, reasons=reasons)
        claims[IGNORED_ROLES_CLAIM] = list(dict.fromkeys([*(claims.get(IGNORED_ROLES_CLAIM) or []), *ignored]))
        if reasons:
            claims[IGNORED_ROLE_REASONS_CLAIM] = {**(claims.get(IGNORED_ROLE_REASONS_CLAIM) or {}), **reasons}
    return principal.model_copy(update={"roles": kept, "claims": claims})


def _require_token_scope(request: Request, scope: str, token_ref: str) -> None:
    """403 when a service account's scope does not reach the route (a ``deploy`` token outside the deploy routes)."""
    from .service_accounts import SCOPE_REACH, scope_allows

    path = request.url.path
    method = str(getattr(request, "method", "") or "GET")
    if not scope_allows(scope, path, method):
        logger.warning("service_account_scope_refused", token_ref=token_ref, scope=scope, path=path, method=method)
        raise HTTPException(
            status_code=403,
            detail=f"This service account's scope is '{scope}': it can call only {SCOPE_REACH.get(scope, 'nothing')}",
        )


def _require_own_tenant(request: Request, tenant_id: Optional[str], origin: str) -> None:
    """403 when a one-tenant credential's request names another organization."""
    requested = requested_organization(request)
    if requested and requested != normalize_tenant_id(tenant_id):
        raise _not_member(requested, origin)


def _jwt_roles(
    cfg, claims: Dict[str, Any], roles_key: str, tenant_id: Optional[str],
) -> tuple[List[str], Dict[str, str]]:
    """A JWT principal's roles in ``tenant_id`` and the realm roles it ignores (``identity_provider_roles``)."""
    realm_roles = _to_list(claims.get(roles_key) or claims.get("role"))
    memberships = claims.get(_membership_claim(cfg))
    tenant = normalize_tenant_id(tenant_id)
    # The claim names organizations by alias; a mapped tenant id (MOTET_TENANT_ID_MAP_JSON) is another name for one.
    aliases = [
        str(alias) for alias in (memberships if isinstance(memberships, dict) else {})
        if _mapped_tenant(cfg, normalize_tenant_id(str(alias)), claims) == tenant
    ]
    return identity_provider_roles(realm_roles, memberships, tenant_id, aliases)


def _extract_principal(cfg, request: Request) -> Optional[Principal]:
    """
    Extract a Principal from a verified JWT, service account token, or headers.
    
    Priority order:
    1. Service account token (sa_*) - for CLI/automation
    2. JWT token (Bearer <token>) - verified with signature; a seat lease
       (sl_*) is skipped, its own route authenticates it
    3. Headers (X-Principal-Id, X-Tenant-Id) - if allow_insecure_principal_headers=True
    
    Args:
        cfg: Configuration object
        request: FastAPI Request object
        
    Returns:
        Principal if authenticated, None otherwise
    """
    cached = _get_cached_auth_result(request)
    if cached:
        return cached.get("principal")

    try:
        auth = request.headers.get("Authorization", "")

        if auth.startswith("Bearer "):
            token = auth.removeprefix("Bearer ").strip()

            # 1. Check if service account token
            if token.startswith("sa_"):
                try:
                    from .service_accounts import ServiceAccountManager
                    from ..distributed.redis_manager import get_sync_redis_client

                    redis_client = get_sync_redis_client("service_accounts")
                    sa_manager = ServiceAccountManager(redis_client)
                    sa_token = sa_manager.verify_service_account(token)

                    if sa_token:
                        # Service accounts may have project_id in their metadata
                        project_id = getattr(sa_token, "project_id", None) or _resolve_project_id(cfg)
                        logger.debug("Service account authenticated", token_fingerprint=_token_fingerprint(token), name=sa_token.name, project_id=project_id)
                        # Facade policy (ADR-0125 §4) travels on the principal so the
                        # OpenAI-compatible facade does not re-verify the token per request.
                        principal = Principal(
                            id=sa_token.principal_id,
                            tenant_id=sa_token.tenant_id,
                            project_id=str(project_id) if project_id else None,
                            roles=sa_token.roles,
                            claims={
                                "type": "service_account",
                                "name": sa_token.name,
                                "token_id": sa_token.id,
                                "facade_mode": getattr(sa_token, "facade_mode", None),
                                "allowed_models": list(getattr(sa_token, "allowed_models", None) or []),
                                "force_thinking": getattr(sa_token, "force_thinking", None),
                                "force_thinking_effort": getattr(
                                    sa_token, "force_thinking_effort", None
                                ),
                                "agent_id": getattr(sa_token, "agent_id", None),
                                "scope": sa_token.scope,
                            },
                        )
                        _require_own_tenant(request, principal.tenant_id, "service_account")
                        _require_token_scope(request, sa_token.scope, sa_token.id)
                        principal = _scoped_principal(principal, source="service_account")
                        cut_off = _cut_off_failure(request, principal, issued_at=None, token=token,
                                                   auth_type="service_account")
                        if cut_off is not None:
                            _set_cached_auth_result(request, principal=None, failure=cut_off)
                            return None
                        _set_cached_auth_result(request, principal=principal, failure=None)
                        return principal

                    failure = _build_auth_failure_exception(
                        cfg,
                        request,
                        auth_type="service_account",
                        token=token,
                        detail="invalid service account token",
                        reason="service_account_invalid_or_expired",
                    )
                    _set_cached_auth_result(request, principal=None, failure=failure)
                    return None
                except HTTPException:
                    raise
                except Exception as e:
                    logger.error("Service account verification failed", error=str(e), exc_info=True)
                    failure = _build_auth_failure_exception(
                        cfg,
                        request,
                        auth_type="service_account",
                        token=token,
                        detail="invalid service account token",
                        reason=f"service_account_verification_error:{type(e).__name__}",
                    )
                    _set_cached_auth_result(request, principal=None, failure=failure)
                    return None

            # 2. Verify as JWT (with signature verification). A seat lease is
            # not a JWT; its own route authenticates it.
            route_token = _route_authenticated_bearer(token)
            provider_issuer = None if route_token else _provider_issuer(cfg, token)
            if provider_issuer:
                vouched = _provider_principal(cfg, request, token, provider_issuer)
                if vouched is not None:
                    _set_cached_auth_result(request, principal=vouched, failure=None)
                return vouched
            claims = None if route_token else _verify_jwt_token(cfg, token, _get_request_jwks_cache(request))

            if claims:
                sub_key = getattr(cfg, "jwt_sub_claim", "sub") or "sub"
                roles_key = getattr(cfg, "jwt_roles_claim", "roles") or "roles"
                tenant_keys = [k.strip() for k in (getattr(cfg, "jwt_tenant_claims", DEFAULT_TENANT_CLAIMS) or DEFAULT_TENANT_CLAIMS).split(",") if k.strip()]
                project_keys = [k.strip() for k in (getattr(cfg, "jwt_project_claims", DEFAULT_PROJECT_CLAIMS) or DEFAULT_PROJECT_CLAIMS).split(",") if k.strip()]

                pid = str(claims.get(sub_key) or "")
                if not pid:
                    logger.warning("JWT missing required sub claim", sub_claim=sub_key, available_claims=list(claims.keys()))
                    failure = _build_auth_failure_exception(
                        cfg,
                        request,
                        auth_type="jwt",
                        token=token,
                        detail="invalid token: missing subject claim",
                        reason="jwt_missing_subject_claim",
                    )
                    _set_cached_auth_result(request, principal=None, failure=failure)
                    return None
                _reject_reserved_system_principal(pid, source="jwt")
                tenant_id, tenant_origin = _extract_tenant_candidate(
                    cfg, claims, tenant_keys, requested_organization(request),
                )
                project_id, project_origin = _extract_project_candidate(cfg, claims, project_keys)

                if not project_id:
                    project_id = _resolve_project_id(cfg)
                    project_origin = "environment_fallback"

                # Log what we found before mapping
                logger.info(
                    "JWT tenant and project claim extraction",
                    principal_id=pid,
                    raw_tenant_value=tenant_id,
                    tenant_keys_checked=tenant_keys,
                    raw_project_value=project_id,
                    project_keys_checked=project_keys,
                    available_claims=list(claims.keys()),
                    motet_tenant_claim=claims.get("motet_tenant"),
                    resource_owner=claims.get("resourceOwner"),
                    organization_claim=getattr(cfg, "jwt_organization_claim", None),
                    tenant_origin=tenant_origin,
                    project_origin=project_origin
                )

                tenant_id = resolve_tenant_id(cfg, tenant_id, claims)
                if tenant_origin:
                    claims["tenant_origin"] = tenant_origin
                if project_origin:
                    claims["project_origin"] = project_origin

                # Reject if tenant_id is missing (unless in dev mode with insecure headers allowed)
                if not tenant_id and not getattr(cfg, "allow_insecure_principal_headers", False):
                    logger.warning(
                        "Authenticated identity missing tenant claim",
                        principal_id=pid,
                        tenant_keys_checked=tenant_keys,
                        available_claims=list(claims.keys())
                    )
                    raise HTTPException(
                        status_code=403,
                        detail="Authenticated identity missing tenant claim"
                    )

                # Roles are the person's in this organization; OAuth scopes are not roles.
                roles, realm_ignored = _jwt_roles(cfg, claims, roles_key, tenant_id)
                logger.info("JWT authenticated", principal_id=pid, tenant_id=tenant_id, project_id=project_id, tenant_keys_checked=tenant_keys, project_keys_checked=project_keys)
                principal = Principal(
                    id=pid or "",
                    roles=roles,
                    tenant_id=str(tenant_id) if tenant_id is not None else None,
                    project_id=str(project_id) if project_id is not None else None,
                    claims=claims
                )
                principal = _scoped_principal(principal, source="jwt", ignored_reasons=realm_ignored)
                cut_off = _cut_off_failure(request, principal, issued_at=_issued_at(claims), token=token,
                                           auth_type="jwt")
                if cut_off is not None:
                    _set_cached_auth_result(request, principal=None, failure=cut_off)
                    return None
                _set_cached_auth_result(request, principal=principal, failure=None)
                return principal

            if route_token:
                logger.debug("Bearer is a seat lease; its route authenticates it",
                             token_fingerprint=_token_fingerprint(token))
            elif getattr(cfg, "jwt_public_key_pem", None) or getattr(cfg, "jwt_jwks_url", None):
                failure = _jwt_failure(cfg, request, token, _get_request_jwks_cache(request))
                _set_cached_auth_result(request, principal=None, failure=failure)
                return None
            else:
                logger.debug("JWT verification failed or not configured")
    
        # 3. X-API-Key: when configured, a matching key authenticates as a synthetic principal
        api_key_header = request.headers.get("X-API-Key") or request.headers.get("x-api-key")
        if getattr(cfg, "api_key", None) and hmac.compare_digest(str(api_key_header or ""), str(cfg.api_key)):
            project_id = _resolve_project_id(cfg)
            logger.debug("API key authentication", project_id=project_id)
            from motet.core.distributed.tenant_keys import OPERATOR_TENANT_ID

            # The key acts in the staff's organization, with no role: its
            # turns run on operator's seat, never under ``platform``.
            _require_own_tenant(request, OPERATOR_TENANT_ID, "api_key")
            principal = Principal(
                id="api_key",
                roles=[],
                tenant_id=OPERATOR_TENANT_ID,
                project_id=str(project_id) if project_id else None,
                claims={"type": "api_key"}
            )
            _set_cached_auth_result(request, principal=principal, failure=None)
            return principal

        # 4. Fallback to headers for dev/test
        # Policy validation happens once at startup in create_app(); no need to
        # re-check (and re-log warnings) on every request.
        if getattr(cfg, "allow_insecure_principal_headers", False):
            pid = str(request.headers.get("X-Principal-Id") or "")
            roles = _to_list(request.headers.get("X-Roles"))
            tenant_id = request.headers.get("X-Tenant-Id")
            project_id = _resolve_project_id(cfg)  # X-Project-Id is applied at the API boundary
            if pid or tenant_id:
                _reject_reserved_system_principal(str(pid or ""), source="header_dev_mode")
                logger.debug("Using header-based authentication (dev mode)", principal_id=pid, tenant_id=tenant_id, project_id=project_id)
                principal = Principal(
                    id=str(pid or ""),
                    roles=roles,
                    tenant_id=str(tenant_id) if tenant_id else None,
                    project_id=str(project_id) if project_id else None,
                    claims={"type": "header", "source": "dev_mode"}
                )
                principal = _scoped_principal(principal, source="header_dev_mode")
                _set_cached_auth_result(request, principal=principal, failure=None)
                return principal

        _set_cached_auth_result(request, principal=None, failure=None)
        return None
    except HTTPException as exc:
        _set_cached_auth_result(request, principal=None, failure=exc)
        raise


def verified_bearer_claims(cfg, conn: HTTPConnection) -> Optional[Dict[str, Any]]:
    """The claims of the connection's bearer JWT when it verifies (signature, issuer, audience, expiry); else None.

    Service-account tokens and seat leases are not JWTs and answer None.
    """
    auth = conn.headers.get("Authorization", "")
    token = auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else ""
    if not token or token.startswith("sa_") or _route_authenticated_bearer(token):
        return None
    return _verify_jwt_token(cfg, token, _get_request_jwks_cache(cast(Request, conn)))


def person_from_claims(claims: Dict[str, Any], cfg=None) -> tuple[str, List[str]]:
    """(principal id, tenant ids) a verified token proves, without choosing an organization.

    For the routes that act on the sign-in rather than in an organization
    (the callback, ``/refresh``, logout, the organization list). The tenants
    are the membership claim's organizations, else the one a single-tenant
    claim names, after ``MOTET_TENANT_ID_MAP_JSON``. ValueError when the
    token names no subject or no organization.
    """
    if cfg is None:
        from ..config import get_config
        cfg = get_config()
    sub_claim = getattr(cfg, "jwt_sub_claim", "sub") or "sub"
    principal_id = str(claims.get(sub_claim) or "")
    if not principal_id:
        raise ValueError("Unable to extract principal_id from claims")
    if is_reserved_system_principal_id(principal_id):
        raise ValueError("Reserved principal namespace is not allowed for user-authenticated claims")
    slugs = token_memberships(cfg, claims)
    if not slugs:
        tenant_claims_str = getattr(cfg, "jwt_tenant_claims", DEFAULT_TENANT_CLAIMS) or DEFAULT_TENANT_CLAIMS
        tenant_keys = [k.strip() for k in tenant_claims_str.split(",") if k.strip()]
        candidate, _origin = _extract_tenant_candidate(cfg, claims, tenant_keys)
        slugs = [candidate] if candidate else []
    tenants = [_mapped_tenant(cfg, slug, claims) for slug in slugs]
    tenants = list(dict.fromkeys(t for t in tenants if t))
    if not tenants:
        raise ValueError("Authenticated identity missing tenant claim")
    return principal_id, tenants


def extract_principal_from_claims(
    claims: Dict[str, Any], cfg=None, *, organization: Optional[str] = None,
) -> Principal:
    """
    Extract a Principal from JWT claims without requiring a request context.
    
    This is useful for OAuth popup flows where we have decoded JWT claims
    but no full request context. Uses the same tenant and project extraction 
    logic as the main auth system.
    
    Args:
        claims: Decoded JWT claims dictionary
        cfg: Optional Config object (will use default if not provided)
        organization: The organization to act in, among the token's
            memberships (needed when it lists more than one)
        
    Returns:
        Principal object with id, tenant_id, project_id, and roles extracted from claims
        
    Example:
        import jwt
        decoded = jwt.decode(token, options={"verify_signature": False})
        principal = extract_principal_from_claims(decoded)
    """
    if cfg is None:
        from ..config import get_config
        cfg = get_config()
    
    # Extract principal_id (sub claim)
    sub_claim = getattr(cfg, "jwt_sub_claim", "sub") or "sub"
    principal_id = str(claims.get(sub_claim) or claims.get("client_id") or "")
    if not principal_id:
        raise ValueError("Unable to extract principal_id from claims")
    if is_reserved_system_principal_id(principal_id):
        raise ValueError(
            "Reserved principal namespace is not allowed for user-authenticated claims"
        )
    
    # Extract tenant_id using the standard logic
    tenant_claims_str = getattr(cfg, "jwt_tenant_claims", DEFAULT_TENANT_CLAIMS) or DEFAULT_TENANT_CLAIMS
    tenant_keys = [k.strip() for k in tenant_claims_str.split(",") if k.strip()]
    tenant_id, tenant_origin = _extract_tenant_candidate(
        cfg, claims, tenant_keys, normalize_tenant_id(organization) or None,
    )
    
    # Apply tenant ID mapping if configured
    if tenant_id:
        tenant_id = resolve_tenant_id(cfg, tenant_id, claims)
    
    if not tenant_id:
        raise ValueError("Authenticated identity missing tenant claim")
    
    # Extract project_id using the standard logic
    project_claims_str = getattr(cfg, "jwt_project_claims", DEFAULT_PROJECT_CLAIMS) or DEFAULT_PROJECT_CLAIMS
    project_keys = [k.strip() for k in project_claims_str.split(",") if k.strip()]
    project_id, project_origin = _extract_project_candidate(cfg, claims, project_keys)
    
    if not project_id:
        project_id = _resolve_project_id(cfg)
    
    roles_claim = getattr(cfg, "jwt_roles_claim", "roles") or "roles"
    roles, realm_ignored = _jwt_roles(cfg, claims, roles_claim, str(tenant_id))

    return _scoped_principal(
        Principal(
            id=principal_id,
            tenant_id=str(tenant_id),
            project_id=str(project_id) if project_id else None,
            roles=roles,
            claims=claims,
        ),
        source="jwt_claims",
        ignored_reasons=realm_ignored,
    )


__all__ = [
    "ORGANIZATION_HEADER",
    "AuthRefused",
    "OrganizationRefused",
    "person_from_claims",
    "verified_bearer_claims",
    "requested_organization",
    "token_memberships",
    "require_api_key",
    "require_jwt_if_configured",
    "_JWKSCache",
    "extract_principal",
    "extract_principal_from_claims",
    "validate_insecure_principal_header_policy",
]


