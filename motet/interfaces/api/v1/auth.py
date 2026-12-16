"""
Motet - User Authentication API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-15

Description:
    User authentication API for OAuth flows with Keycloak.
    Provides endpoints for initiating OAuth login and handling callbacks.
    Separate from MCP OAuth (which is in oauth.py).

Dependencies:
    - fastapi: Web framework for REST API
    - httpx: the identity provider's token and logout endpoints
    - motet.core.config: Configuration
    - motet.core.security.auth: JWT verification and the person a token names
    - motet.core.security.sign_in_sessions: the refresh handle a browser or
      the CLI holds, its rotation and the end of a reused one
    - motet.core.security.platform_seal: the one-time CLI code's contents
    - secrets: CSRF protection

Usage:
    from motet.interfaces.api.v1.auth import router
    
    # Include in FastAPI app
    app.include_router(router)

Notes:
    - Uses Keycloak for OAuth provider
    - Implements PKCE flow for security
    - Stores OAuth state in Redis for CSRF protection (single use, ten
      minutes). A callback whose state is unknown or expired is never
      exchanged; it redirects (303) to ``/api/v1/auth/login`` with the
      redirect and storage prefix the login stored (kept a day), so a
      sign-in page left open restarts where it began. A second bad state
      within two minutes (``motet_login_restart`` cookie) shows the error
      page instead of looping
    - Login accepts only a same-origin ``redirect_uri`` (a path, or an
      absolute URL on this server's origin reduced to its path); any other
      value is 400 ``invalid_redirect_uri``, so the callback page never
      redirects (or hands a CLI token) to another origin
    - The callback page stores tokens in localStorage only under a storage
      prefix: ``storage_prefix`` when given, else ``motet``, the one sign-in
      Chat Explorer and Manage share, when the ``redirect_uri`` lands on
      either (no ``redirect_uri`` lands on Chat Explorer). A sign-in for any
      other redirect stores no browser tokens
    - Login asks the identity provider for every organization the person
      belongs to (scope ``organization:*``), so one sign-in serves every
      organization and each request names its own (``X-Motet-Organization``)
    - Optional ``prompt=login`` forces the IdP form (re-authentication)
    - A sign-in for Chat Explorer or Manage (a storage prefix) or for the
      CLI starts a sign-in session (``sign_in_sessions``): the identity
      provider's refresh token stays on the server, sealed, for as long as
      the provider says it lives (``refresh_expires_in``), and the client
      gets a refresh handle. A browser gets it as the ``motet_refresh``
      cookie (HttpOnly, Secure, ``SameSite=Strict``, path
      ``/api/v1/auth/refresh``, so no other route is sent it); the CLI
      gets it from ``/cli-token``. A sign-in for another page gets none
    - ``POST /refresh`` reads only the handle (the cookie, or the CLI's
      ``refresh_handle`` in the body), never an access token. Each renewal
      replaces the handle; the replaced one works for a few seconds (a lost
      answer), and after that presenting it ends the sign-in: every session
      of that identity-provider ``sid`` here, and the provider's own. A
      provider that refuses the refresh ends the session (401); one that
      fails answers 502 and keeps it. A stored session that does not open
      answers 500 ``record_unreadable`` and stays
    - Login, callback, and check use the sync Redis client so ASGI tests
      are not bound to a previous event loop
    - Callback, refresh and logout act on the sign-in, not an organization:
      the callback and logout verify the token and read the person with
      ``person_from_claims`` (subject and at least one organization), so
      none needs ``X-Motet-Organization``. A token that does not verify or
      has no subject or organization fails the login
    - Logout needs a live access token and ends that ``sid``'s sessions
      only (another browser keeps its own); its answer clears the cookie
    - Refresh returns ``access_token``, ``id_token``, ``expires_in`` and,
      to the CLI only, the next ``refresh_handle``
    - ``motet auth login`` passes ``cli_port`` and ``cli_code_challenge``
      (base64url SHA-256 of a verifier only the CLI holds). The callback
      then writes no token to the page: it seals the token under a one-time
      code (two minutes, single use, bound to the challenge) with the
      CLI's refresh handle and answers 303 to
      ``http://127.0.0.1:<cli_port>/callback?code=...``. The CLI redeems the
      code with its verifier at ``POST /cli-token`` for both. The loopback
      address is fixed; ``redirect_uri`` stays same-origin
    - ``motet auth login --device`` (a machine without a browser, a coding
      agent) uses the identity provider's device authorization:
      ``POST /device`` starts it with the CLI's PKCE challenge and answers
      the code a person enters at the provider's page, ``POST /device/token``
      is polled with the device code and the CLI's verifier until they have,
      then starts the CLI's sign-in session and answers the access token and
      refresh handle. The provider checks the verifier; nothing is kept here
      between the two, so a device code alone signs no one in
"""

from motet.core.utils.env import debug_mode
from motet.core.utils.redis_decode import decode_bytes
import asyncio
import json
import re
import secrets
import time
import hashlib
import base64
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode, urlsplit
from fastapi import APIRouter, HTTPException, Query, Request, Depends, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
import structlog
import httpx

from ..shared.auth import get_authenticated_principal
from ..shared.errors import PublicHTTPException
from ..shared.public_url import public_base_url
from ....core.commands.public_errors import PublicErrorCode, public_error
from ....core.types import Principal
from ....core.config import Config, get_config
from ....core.distributed.redis_manager import get_sync_redis_client
from ....core.distributed.tenant_keys import product_key
from ....core.security.auth import _verify_jwt_token, person_from_claims
from ....core.security import sign_in_sessions
from ....core.security.platform_seal import SealError, open_sealed, seal

logger = structlog.get_logger(__name__)

# Initialize templates
_templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent.parent / "templates"))

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

# OAuth state is single-use and lives ten minutes. The redirect and storage
# prefix stored with it live a day, so a callback whose state has expired
# restarts sign-in where it began.
OAUTH_STATE_TTL_SECONDS = 600
OAUTH_RESTART_TTL_SECONDS = 86400
# Set when a callback restarts sign-in; a second bad state while it is set
# shows the error page, so a broken state store cannot loop the browser.
LOGIN_RESTART_COOKIE = "motet_login_restart"
LOGIN_RESTART_COOKIE_PATH = "/api/v1/auth"
LOGIN_RESTART_GUARD_SECONDS = 120
# motet sign-in: the callback sends the browser to the CLI's listener on
# 127.0.0.1 with a one-time code; the CLI redeems it at /cli-token with the
# verifier whose SHA-256 it sent to /login. The code lives two minutes.
CLI_CODE_TTL_SECONDS = 120
CLI_CODE_PURPOSE = "auth.cli_code"
CLI_LOOPBACK_HOST = "127.0.0.1"
_CLI_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_CLI_VERIFIER_RE = re.compile(r"^[A-Za-z0-9_-]{43,128}$")

_STORAGE_PREFIX_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_ALLOWED_LOGIN_PROMPTS = frozenset({"login", "select_account"})
# Where a sign-in without ``redirect_uri`` lands.
DEFAULT_LOGIN_REDIRECT = "/chat"
# The localStorage prefix of the one sign-in the bundled UIs share, and their base paths.
SHARED_UI_STORAGE_PREFIX = "motet"
_APP_STORAGE_PREFIXES = {
    "/chat": SHARED_UI_STORAGE_PREFIX,
    "/manage": SHARED_UI_STORAGE_PREFIX,
}


def normalize_storage_prefix(value: Optional[str]) -> str:
    """Return a safe per-app SSO storage prefix, or empty when none is valid."""
    raw = (value or "").strip()
    if not raw:
        return ""
    if not _STORAGE_PREFIX_RE.fullmatch(raw):
        logger.warning("Ignoring invalid SSO storage_prefix", storage_prefix=raw)
        return ""
    return raw


def storage_prefix_for_redirect(redirect_uri: Optional[str]) -> str:
    """Return the token storage prefix of the bundled UI a redirect lands on.

    A login link without ``storage_prefix`` that redirects to Chat Explorer or
    Manage writes the keys the two share (``motet``), so the new sign-in
    replaces the browser's one session. No redirect means Chat Explorer. Any other redirect has no
    prefix, and its callback page stores no tokens in the browser.
    """
    raw = (redirect_uri or "").strip() or DEFAULT_LOGIN_REDIRECT
    path = urlsplit(raw).path.rstrip("/")
    for app_path, prefix in _APP_STORAGE_PREFIXES.items():
        if path == app_path or path.startswith(f"{app_path}/"):
            return prefix
    return ""


def same_origin_redirect(redirect_uri: Optional[str], request_base_url: str) -> Optional[str]:
    """Return ``redirect_uri`` as a path on this server, or raise ``invalid_redirect_uri``.

    Accepts a path (``/chat/acme``, ``/manage/acme/cost?tab=x``) or an absolute
    http(s) URL whose origin is this server's public base URL; the absolute
    form is reduced to its path, query and fragment. Protocol-relative
    (``//host``), backslash, other-scheme and other-origin values are
    refused, so the callback page only ever redirects within this origin.
    Empty means the default (Chat Explorer).
    """
    raw = (redirect_uri or "").strip()
    if not raw:
        return None
    if "\\" in raw or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise _invalid_redirect(raw)
    parts = urlsplit(raw)
    if parts.scheme or parts.netloc:
        base = urlsplit(request_base_url)
        same_origin = (
            parts.scheme.lower() in {"http", "https"}
            and parts.scheme.lower() == base.scheme.lower()
            and parts.netloc.lower() == base.netloc.lower()
        )
        if not same_origin:
            raise _invalid_redirect(raw)
        path = parts.path or "/"
        query = f"?{parts.query}" if parts.query else ""
        fragment = f"#{parts.fragment}" if parts.fragment else ""
        return f"{path}{query}{fragment}"
    if not raw.startswith("/") or raw.startswith("//"):
        raise _invalid_redirect(raw)
    return raw


def _invalid_redirect(raw: str) -> PublicHTTPException:
    logger.warning("sso_login_redirect_refused", redirect_uri=raw[:200])
    return PublicHTTPException(public_error(PublicErrorCode.INVALID_REDIRECT_URI))


def normalize_login_prompt(value: Optional[str], *, storage_prefix: str = "") -> Optional[str]:
    """Return an OpenID prompt, defaulting to login when a storage prefix is set."""
    raw = (value or "").strip().lower()
    if raw in _ALLOWED_LOGIN_PROMPTS:
        return raw
    if storage_prefix:
        return "login"
    return None


# The login scope: every organization the person belongs to, no picker.
LOGIN_SCOPE = "openid profile email organization:*"


# The refresh credential a browser holds: an HttpOnly cookie that only
# POST /api/v1/auth/refresh is sent and reads.
REFRESH_COOKIE = "motet_refresh"
REFRESH_COOKIE_PATH = "/api/v1/auth/refresh"


def _set_refresh_cookie(response: Response, handle: str, ttl_seconds: int) -> None:
    """Give the browser its refresh handle: HttpOnly, Secure, SameSite=Strict, sent only to ``/refresh``."""
    response.set_cookie(
        REFRESH_COOKIE, handle, max_age=ttl_seconds, path=REFRESH_COOKIE_PATH,
        httponly=True, secure=True, samesite="strict",
    )


def _clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(REFRESH_COOKIE, path=REFRESH_COOKIE_PATH, httponly=True, secure=True, samesite="strict")


def _refresh_lifetime(token_data: Dict[str, Any]) -> int:
    """How long the identity provider's refresh token lives (``refresh_expires_in``), else 0."""
    value = token_data.get("refresh_expires_in")
    return int(value) if isinstance(value, (int, float)) and value > 0 else 0


def _start_sign_in(sync_redis: Any, principal_id: str, session_id: Optional[str],
                   token_data: Dict[str, Any]) -> Optional[tuple[str, int]]:
    """A sign-in session for the identity provider's answer: (handle, lifetime), or None without a refresh token."""
    refresh = token_data.get("refresh_token")
    ttl = _refresh_lifetime(token_data)
    if not refresh or not ttl:
        logger.warning("sign_in_without_refresh_token", has_refresh_token=bool(refresh), refresh_expires_in=ttl)
        return None
    return sign_in_sessions.start(sync_redis, principal_id, session_id, str(refresh), ttl_seconds=ttl), ttl


def _generate_pkce_pair() -> tuple[str, str]:
    """Generate PKCE code verifier and challenge."""
    # Generate random code verifier (43-128 characters)
    code_verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode('utf-8').rstrip('=')
    
    # Generate code challenge (SHA256 hash of verifier)
    code_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode('utf-8')).digest()
    ).decode('utf-8').rstrip('=')
    
    return code_verifier, code_challenge


def _resolve_keycloak_endpoints(cfg: Config) -> Dict[str, str]:
    """
    Derive browser-facing and internal Keycloak endpoints from configuration.
    
    Returns dict with keys:
        realm: Keycloak realm name
        issuer: Configured issuer (used for validation)
        browser_realm_base: Base URL for browser redirects (e.g., http://localhost:8080/realms/motet)
        internal_realm_base: Base URL for service-to-service calls (e.g., http://keycloak:8080/realms/motet)
    """
    issuer = (cfg.jwt_issuer or "http://localhost:8080/realms/motet").rstrip('/')
    if "/realms/" not in issuer:
        raise HTTPException(
            status_code=500,
            detail="JWT issuer must include /realms/<name> when using Keycloak."
        )
    
    issuer_base, realm_segment = issuer.split("/realms/", 1)
    realm = realm_segment.split("/")[0].strip()
    if not realm:
        raise HTTPException(
            status_code=500,
            detail="Unable to determine Keycloak realm name from JWT issuer."
        )
    
    browser_base = (getattr(cfg, "keycloak_public_url", None) or issuer_base).rstrip('/')
    jwks_url = cfg.jwt_jwks_url or ""
    if "/realms/" in jwks_url:
        internal_base = jwks_url.split("/realms/")[0]
    else:
        internal_base = issuer_base
    internal_base = internal_base.rstrip('/')
    
    return {
        "realm": realm,
        "issuer": issuer,
        "browser_realm_base": f"{browser_base}/realms/{realm}",
        "internal_realm_base": f"{internal_base}/realms/{realm}"
    }


def _cli_login_record(cli_port: Optional[int], cli_code_challenge: Optional[str]) -> Optional[Dict[str, Any]]:
    """The motet loopback request a login carries, or None; 400 when only half of it is given or the challenge is malformed."""
    if cli_port is None and not cli_code_challenge:
        return None
    challenge = (cli_code_challenge or "").strip()
    if cli_port is None or not _CLI_CHALLENGE_RE.fullmatch(challenge):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="cli_port and cli_code_challenge go together; the challenge is 43 base64url characters.",
        )
    return {"port": int(cli_port), "challenge": challenge}


def _cli_code_key(code: str) -> str:
    """Where a one-time CLI code is kept: under its SHA-256, so the code itself is never a key name."""
    return product_key(f"auth:cli_code:{hashlib.sha256(code.encode('utf-8')).hexdigest()}")


def _s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("utf-8")).digest()).decode("ascii").rstrip("=")


def _cli_loopback_redirect(sync_redis: Any, cli_record: Dict[str, Any], jwt_token: str,
                           refresh_handle: Optional[str]) -> Response:
    """Keep the token and refresh handle under a one-time code bound to the CLI's challenge; send the browser to the CLI's listener."""
    code = secrets.token_urlsafe(32)
    challenge = str(cli_record["challenge"])
    sealed = json.dumps({"access_token": jwt_token, "refresh_handle": refresh_handle or ""})
    record = {
        "token": seal(sealed, purpose=CLI_CODE_PURPOSE, binding=challenge),
        "challenge": challenge,
    }
    sync_redis.setex(_cli_code_key(code), CLI_CODE_TTL_SECONDS, json.dumps(record))
    target = f"http://{CLI_LOOPBACK_HOST}:{int(cli_record['port'])}/callback?{urlencode({'code': code})}"
    response = RedirectResponse(url=target, status_code=status.HTTP_303_SEE_OTHER)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.delete_cookie(LOGIN_RESTART_COOKIE, path=LOGIN_RESTART_COOKIE_PATH)
    return response


@router.get(
    "/login",
    responses={
        307: {"description": "Redirect to the identity provider's sign-in page"},
        400: {
            "description": "redirect_uri is not a path on this server (code invalid_redirect_uri), or cli_port and cli_code_challenge are not given together with a 43-character challenge",
            "content": {
                "application/json": {
                    "example": {
                        "detail": "redirect_uri must be a path on this server, such as /chat.",
                        "code": "invalid_redirect_uri",
                        "retryable": False,
                        "retry_after_seconds": None,
                    }
                }
            },
        },
        503: {"description": "JWT authentication is not configured"},
    },
)
async def initiate_login(
    request: Request,
    redirect_uri: Optional[str] = Query(
        None,
        description=f"Where to send the browser after sign-in: a path on this server (for example /chat/acme), or an absolute URL on this server's origin, which is reduced to its path. Any other origin is refused with 400 invalid_redirect_uri. Defaults to {DEFAULT_LOGIN_REDIRECT}.",
    ),
    storage_prefix: Optional[str] = Query(
        None,
        description="localStorage prefix for SSO tokens (motet for Chat Explorer and Manage, which share one sign-in). When empty, a redirect_uri under /chat or /manage (or no redirect_uri) selects motet; for any other redirect the callback page stores no tokens in the browser.",
    ),
    prompt: Optional[str] = Query(
        None,
        description="OpenID prompt sent to the identity provider. login shows the form so two same-origin apps can use different accounts. select_account is also allowed.",
    ),
    cli_port: Optional[int] = Query(
        None,
        ge=1024,
        le=65535,
        description="motet sign-in: the port of the CLI's listener on 127.0.0.1. After sign-in the browser is sent to http://127.0.0.1:<port>/callback with a one-time code instead of to redirect_uri. Requires cli_code_challenge.",
    ),
    cli_code_challenge: Optional[str] = Query(
        None,
        description="motet sign-in: base64url SHA-256 (no padding, 43 characters) of the verifier the CLI sends to POST /api/v1/auth/cli-token. Requires cli_port.",
    ),
) -> RedirectResponse:
    """
    Initiate OAuth login flow with Keycloak.
    
    Redirects user to the Keycloak authorization endpoint with PKCE.
    After authentication, Keycloak redirects to /api/v1/auth/callback.
    
    A ``redirect_uri`` must be a path on this server or an absolute URL on
    this server's origin; anything else is refused with 400
    ``invalid_redirect_uri`` before any state is stored.

    Args:
        redirect_uri: Optional same-origin path after successful login (defaults to Chat Explorer)
        storage_prefix: Optional per-app token localStorage prefix (inferred
            from redirect_uri for Chat Explorer and Manage when omitted)
        prompt: Optional OpenID prompt (login or select_account)
        cli_port: motet listener port on 127.0.0.1 (with cli_code_challenge)
        cli_code_challenge: SHA-256 of the CLI's verifier (with cli_port)
        request: FastAPI request object
        
    Returns:
        RedirectResponse to Keycloak authorization endpoint
    """
    redirect_uri = same_origin_redirect(redirect_uri, public_base_url(request))
    cli_record = _cli_login_record(cli_port, cli_code_challenge)
    try:
        cfg = get_config()
        if not cfg.jwt_jwks_url:
            raise HTTPException(
                status_code=503,
                detail="JWT authentication not configured. Please set MOTET_JWT_JWKS_URL.",
            )
        keycloak = _resolve_keycloak_endpoints(cfg)
        client_id = getattr(cfg, "keycloak_client_id", None) or "motet-ai-stack"
        base_url = public_base_url(request)
        callback_uri = f"{base_url}/api/v1/auth/callback"
        logger.info(
            "OAuth callback URL",
            base_url=base_url,
            callback_uri=callback_uri,
            x_forwarded_proto=request.headers.get("x-forwarded-proto") if request else None,
            host=request.headers.get("host") if request else None,
        )
        code_verifier, code_challenge = _generate_pkce_pair()
        state = secrets.token_urlsafe(32)
        sync_redis = get_sync_redis_client("auth")
        state_key = product_key(f"auth:oauth_state:{state}")
        sync_redis.setex(state_key, OAUTH_STATE_TTL_SECONDS, code_verifier)
        if redirect_uri:
            redirect_key = product_key(f"auth:oauth_redirect:{state}")
            sync_redis.setex(redirect_key, OAUTH_RESTART_TTL_SECONDS, redirect_uri)
        normalized_prefix = normalize_storage_prefix(storage_prefix)
        callback_prefix = normalized_prefix or storage_prefix_for_redirect(redirect_uri)
        if callback_prefix:
            prefix_key = product_key(f"auth:oauth_storage_prefix:{state}")
            sync_redis.setex(prefix_key, OAUTH_RESTART_TTL_SECONDS, callback_prefix)
        if cli_record:
            cli_key = product_key(f"auth:oauth_cli:{state}")
            sync_redis.setex(cli_key, OAUTH_STATE_TTL_SECONDS, json.dumps(cli_record))
        auth_url = f"{keycloak['browser_realm_base']}/protocol/openid-connect/auth"
        params = {
            "client_id": client_id,
            "redirect_uri": callback_uri,
            "response_type": "code",
            "scope": LOGIN_SCOPE,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        normalized_prompt = normalize_login_prompt(prompt, storage_prefix=normalized_prefix)
        if normalized_prompt:
            params["prompt"] = normalized_prompt
        auth_url_with_params = f"{auth_url}?{urlencode(params)}"
        logger.info("Initiating OAuth login", keycloak_base=keycloak["browser_realm_base"], client_id=client_id)
        return RedirectResponse(url=auth_url_with_params)
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Login initiation failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Login initiation failed: {e!s}. Check Redis (MOTET_REDIS_URL) and Keycloak config (MOTET_JWT_*, keycloak_public_url).",
        ) from e


def _restart_login(request: Request, sync_redis: Any, state: str) -> Response:
    """Answer a callback whose OAuth state is unknown or expired by starting sign-in again.

    The state is never accepted: its code is not exchanged. The browser goes
    back to ``/api/v1/auth/login`` with the redirect (and storage prefix) the
    original login stored, which outlive the state, so a sign-in page left
    open lands where it started. No ``prompt`` is sent, so an identity
    provider session the person just made completes the new sign-in without
    the form. A second bad state within ``LOGIN_RESTART_GUARD_SECONDS`` (the
    ``motet_login_restart`` cookie) shows the error page instead of looping.
    """
    redirect_key = product_key(f"auth:oauth_redirect:{state}")
    prefix_key = product_key(f"auth:oauth_storage_prefix:{state}")
    stored_redirect = sync_redis.get(redirect_key)
    stored_prefix = sync_redis.get(prefix_key)
    sync_redis.delete(redirect_key, prefix_key)
    redirect_uri: Optional[str] = None
    if stored_redirect:
        try:
            redirect_uri = same_origin_redirect(decode_bytes(stored_redirect), public_base_url(request))
        except PublicHTTPException:
            redirect_uri = None
    prefix = normalize_storage_prefix(decode_bytes(stored_prefix)) if stored_prefix else ""

    if request.cookies.get(LOGIN_RESTART_COOKIE):
        logger.warning(
            "OAuth state invalid or expired again after a restart; showing the error page",
            state_known=bool(stored_redirect),
            redirect_uri=redirect_uri,
        )
        html_content = _templates.get_template("auth_error.html").render(
            request=request,
            error_message="Sign-in could not be completed. Close this page and sign in again.",
            error_details=None,
            close_delay=5000,
        )
        response: Response = HTMLResponse(content=html_content, status_code=400)
        response.delete_cookie(LOGIN_RESTART_COOKIE, path=LOGIN_RESTART_COOKIE_PATH)
        return response

    params: Dict[str, str] = {}
    if redirect_uri:
        params["redirect_uri"] = redirect_uri
    if prefix and prefix != storage_prefix_for_redirect(redirect_uri):
        params["storage_prefix"] = prefix
    login_url = "/api/v1/auth/login" + (f"?{urlencode(params)}" if params else "")
    logger.info(
        "OAuth state invalid or expired; restarting sign-in",
        state_known=bool(stored_redirect),
        redirect_uri=redirect_uri,
    )
    response = RedirectResponse(url=login_url, status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(
        LOGIN_RESTART_COOKIE,
        "1",
        max_age=LOGIN_RESTART_GUARD_SECONDS,
        path=LOGIN_RESTART_COOKIE_PATH,
        httponly=True,
        samesite="lax",
        secure=public_base_url(request).startswith("https://"),
    )
    return response


@router.get("/callback")
async def oauth_callback(
    request: Request,
    code: str = Query(..., description="Authorization code from Keycloak"),
    state: str = Query(..., description="CSRF protection state parameter"),
) -> Response:
    """
    Handle OAuth callback from Keycloak.
    
    Exchanges authorization code for JWT token and returns it to the frontend
    via JavaScript so the Chat Explorer UI can store it securely. An unknown
    or expired state is never exchanged: the browser is sent back to
    ``/api/v1/auth/login`` with the original redirect to sign in again.
    """
    cfg = get_config()
    
    # Validate state (sync client: ASGI tests must not reuse a closed event loop)
    sync_redis = get_sync_redis_client("auth")
    state_key = product_key(f"auth:oauth_state:{state}")
    code_verifier = sync_redis.get(state_key)
    
    if not code_verifier:
        return _restart_login(request, sync_redis, state)
    
    # Decode code_verifier if it's bytes
    if isinstance(code_verifier, bytes):
        code_verifier_str = code_verifier.decode('utf-8')
    else:
        code_verifier_str = code_verifier
    
    # Delete state (one-time use)
    sync_redis.delete(state_key)
    
    redirect_uri = DEFAULT_LOGIN_REDIRECT
    redirect_key = product_key(f"auth:oauth_redirect:{state}")
    stored = sync_redis.get(redirect_key)
    if stored:
        sync_redis.delete(redirect_key)
        redirect_uri = decode_bytes(stored)

    storage_prefix = ""
    prefix_key = product_key(f"auth:oauth_storage_prefix:{state}")
    stored_prefix = sync_redis.get(prefix_key)
    if stored_prefix:
        sync_redis.delete(prefix_key)
        storage_prefix = normalize_storage_prefix(
            decode_bytes(stored_prefix)
        )

    cli_record: Optional[Dict[str, Any]] = None
    cli_key = product_key(f"auth:oauth_cli:{state}")
    stored_cli = sync_redis.get(cli_key)
    if stored_cli:
        sync_redis.delete(cli_key)
        try:
            cli_record = json.loads(decode_bytes(stored_cli))
        except ValueError:
            cli_record = None
    
    keycloak = _resolve_keycloak_endpoints(cfg)
    client_id = getattr(cfg, "keycloak_client_id", None) or "motet-ai-stack"
    
    # Build callback URL (must match what was sent to Keycloak in /login)
    base_url = public_base_url(request)
    callback_uri = f"{base_url}/api/v1/auth/callback"
    
    token_url = f"{keycloak['internal_realm_base']}/protocol/openid-connect/token"
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    
    try:
        async with httpx.AsyncClient() as client:
            token_response = await client.post(
                token_url,
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": code,
                    "redirect_uri": callback_uri,
                    "code_verifier": code_verifier_str
                },
                headers=headers,
                timeout=10.0
            )
            token_response.raise_for_status()
            token_data = token_response.json()
    except httpx.HTTPStatusError as e:
        logger.error("Token exchange failed", status_code=e.response.status_code, error=e.response.text)
        html_content = _templates.get_template("auth_error.html").render(
            request=request,
            error_message="Failed to exchange authorization code for token. Please try again.",
            error_details=e.response.text,
            close_delay=5000
        )
        return HTMLResponse(content=html_content, status_code=400)
    except Exception as e:
        logger.error("Token exchange error", error=str(e), exc_info=True)
        html_content = _templates.get_template("auth_error.html").render(
            request=request,
            error_message=f"An error occurred during authentication: {str(e)}",
            error_details=None,
            close_delay=5000
        )
        return HTMLResponse(content=html_content, status_code=500)
    
    # Extract JWT tokens (prefer access token for API auth, keep ID token for UI claims)
    access_token = token_data.get("access_token")
    id_token = token_data.get("id_token")
    token_type = token_data.get("token_type")

    jwt_token = access_token or id_token
    if not jwt_token or "." not in jwt_token:
        logger.warning(
            "No usable JWT token in Keycloak response",
            has_access_token=bool(access_token),
            has_id_token=bool(id_token),
            token_type=token_type,
        )
    
    if not jwt_token:
        logger.error("No usable JWT token in response", token_data_keys=list(token_data.keys()))
        html_content = _templates.get_template("auth_error.html").render(
            request=request,
            error_message="No valid token received from Keycloak.",
            error_details=None,
            close_delay=3000
        )
        return HTMLResponse(content=html_content, status_code=400)
    
    # Read the person the way every sign-in route does. A token without a
    # usable subject or any organization cannot call the API, so the login
    # fails here instead of storing a refresh token under a guess.
    try:
        cache = getattr(getattr(getattr(request, "app", None), "state", None), "_jwks_cache_obj", None)
        decoded = _verify_jwt_token(cfg, jwt_token, cache)
        if not decoded:
            raise ValueError("Token did not verify (signature, issuer, audience or expiry)")
        principal_id, _organizations = person_from_claims(decoded, cfg)
    except Exception as e:
        logger.error("OAuth callback could not resolve principal", error=str(e), error_type=type(e).__name__)
        html_content = _templates.get_template("auth_error.html").render(
            request=request,
            error_message="Your account could not be resolved from the identity provider token (invalid token, or missing subject or tenant claim).",
            error_details=str(e),
            close_delay=5000
        )
        return HTMLResponse(content=html_content, status_code=401)

    # A sign-in session for the browser app or the CLI that asked: its
    # refresh handle is the only refresh credential that leaves the server.
    session_id = str(decoded.get("sid") or "") or None
    if cli_record:
        # motet sign-in: no token in the page, localStorage or a URL.
        started = _start_sign_in(sync_redis, principal_id, session_id, token_data)
        logger.info("OAuth callback successful; handing a one-time code to the motet CLI")
        return _cli_loopback_redirect(sync_redis, cli_record, jwt_token, started[0] if started else None)
    started = _start_sign_in(sync_redis, principal_id, session_id, token_data) if storage_prefix else None

    # Return HTML page that stores token and redirects
    html_content = _templates.get_template("auth_success.html").render(
        request=request,
        jwt_token=jwt_token,
        access_token=access_token,
        id_token=id_token,
        redirect_uri=redirect_uri,
        storage_prefix=storage_prefix,
    )
    
    logger.info("OAuth callback successful", redirect_uri=redirect_uri)
    
    response = HTMLResponse(content=html_content)
    response.delete_cookie(LOGIN_RESTART_COOKIE, path=LOGIN_RESTART_COOKIE_PATH)
    if started:
        _set_refresh_cookie(response, *started)
    return response


@router.get("/check")
async def auth_check() -> Dict[str, Any]:
    """
    Preflight check for auth/login. No auth required.
    Returns status of JWT config, Keycloak resolution, and Redis connectivity
    so CLI/users can see why login might fail (500).
    """
    result: Dict[str, Any] = {
        "login_ready": False,
        "jwt_configured": False,
        "keycloak_resolved": False,
        "redis_ok": False,
        "errors": [],
    }
    cfg = get_config()
    result["jwt_configured"] = bool(cfg.jwt_jwks_url)
    if not cfg.jwt_jwks_url:
        result["errors"].append("MOTET_JWT_JWKS_URL is not set (required for OAuth login)")
    else:
        try:
            _resolve_keycloak_endpoints(cfg)
            result["keycloak_resolved"] = True
        except HTTPException as e:
            result["errors"].append(f"Keycloak config: {e.detail}")
        except Exception as e:
            logger.warning("auth_check_keycloak_failed", error=str(e), error_type=type(e).__name__)
            result["errors"].append(f"Keycloak config: {e!s}")
    try:
        sync_redis = get_sync_redis_client("auth")
        test_key = product_key("auth:check:ping")
        sync_redis.setex(test_key, 10, "ok")
        val = sync_redis.get(test_key)
        sync_redis.delete(test_key)
        result["redis_ok"] = val in ("ok", b"ok")
        if not result["redis_ok"]:
            result["errors"].append("Redis setex/get failed (check MOTET_REDIS_URL and that Redis is running)")
    except Exception as e:
        logger.warning("auth_check_redis_failed", error=str(e), error_type=type(e).__name__)
        result["errors"].append(f"Redis: {e!s}. Is Redis running? MOTET_REDIS_URL default: redis://localhost:6379/0")
    result["login_ready"] = result["jwt_configured"] and result["keycloak_resolved"] and result["redis_ok"]
    return result


class CliTokenRequest(BaseModel):
    """A motet sign-in code and the verifier whose SHA-256 the CLI sent to login."""

    code: str = Field(
        ...,
        min_length=16,
        max_length=128,
        description="The one-time code the sign-in callback sent to the CLI's listener on 127.0.0.1.",
        json_schema_extra={"example": "Xq3v0b6mW2kQd1Hn9sYt4rLc8pZf7uJe5aGi0oTwKyM"},
    )
    code_verifier: str = Field(
        ...,
        min_length=43,
        max_length=128,
        description="The secret whose base64url SHA-256 the CLI sent to GET /api/v1/auth/login as cli_code_challenge.",
        json_schema_extra={"example": "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk-dBjftJeZ4CVP"},
    )


class CliTokenResponse(BaseModel):
    """The access token and refresh handle for a motet sign-in."""

    access_token: str = Field(..., description="JWT access token for the API.", json_schema_extra={"example": "eyJhbGciOi..."})
    refresh_handle: Optional[str] = Field(
        default=None,
        description=("The sign-in's refresh credential: sent as ``refresh_handle`` to ``POST /api/v1/auth/refresh``, "
                     "which answers a new access token and a new handle; the one sent stops working. None when the "
                     "identity provider gave no refresh token."),
        json_schema_extra={"example": "mr_3f2a9c0e1b7d4a6f8e5c2b1a0d9f8e7c.Kx2..."},
    )
    token_type: str = Field(default="Bearer", description="Always Bearer.", json_schema_extra={"example": "Bearer"})


@router.post(
    "/cli-token",
    response_model=CliTokenResponse,
    responses={
        200: {"description": "The access token for the sign-in the code belongs to"},
        400: {
            "description": "The code is unknown, used or expired, or the verifier does not match",
            "content": {"application/json": {"example": {"detail": "Sign-in code is unknown, used or expired. Run motet auth login again."}}},
        },
    },
)
async def redeem_cli_token(body: CliTokenRequest) -> CliTokenResponse:
    """
    Redeem a motet sign-in code for its access token.

    The code is single use and lives two minutes. It is consumed by the
    first attempt, so a wrong verifier also spends it. The verifier's
    SHA-256 must equal the challenge the CLI sent to login, so only the
    process that started the sign-in can redeem it.
    """
    invalid = HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Sign-in code is unknown, used or expired. Run motet auth login again.",
    )
    if not _CLI_VERIFIER_RE.fullmatch(body.code_verifier):
        raise invalid
    sync_redis = get_sync_redis_client("auth")
    key = _cli_code_key(body.code)
    stored = sync_redis.get(key)
    # Only the caller whose delete removed the key may use it.
    if not stored or not sync_redis.delete(key):
        raise invalid
    try:
        record = json.loads(decode_bytes(stored))
        challenge = str(record["challenge"])
    except (ValueError, KeyError, TypeError):
        raise invalid
    if not secrets.compare_digest(_s256(body.code_verifier), challenge):
        logger.warning("cli_token_verifier_mismatch")
        raise invalid
    try:
        sealed = json.loads(open_sealed(str(record.get("token") or ""), purpose=CLI_CODE_PURPOSE, binding=challenge))
        token = str(sealed["access_token"])
    except (SealError, ValueError, KeyError, TypeError) as exc:
        logger.error("cli_token_unseal_failed", error_type=type(exc).__name__)
        raise invalid
    logger.info("cli_token_redeemed")
    return CliTokenResponse(access_token=token, refresh_handle=sealed.get("refresh_handle") or None)


@router.get("/debug/claims", response_model=None)
async def debug_claims(
    request: Request,
    principal: Principal = Depends(get_authenticated_principal),
):
    """
    Debug endpoint to inspect JWT claims (requires MOTET_DEBUG_MODE=true and valid authentication).
    Useful for troubleshooting tenant claim extraction in development environments.
    """
    if not debug_mode():
        raise HTTPException(status_code=403, detail="Debug mode not enabled. Set MOTET_DEBUG_MODE=true.")

    try:
        import jwt  # type: ignore
    except ImportError:
        raise HTTPException(status_code=500, detail="PyJWT not installed")
    
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=400, detail="No JWT token in Authorization header.")
    
    token = auth.removeprefix("Bearer ").strip()
    
    try:
        decoded = jwt.decode(token, options={"verify_signature": False})  # type: ignore
        
        cfg = get_config()
        principal_info = {
            "id": principal.id,
            "tenant_id": principal.tenant_id,
            "roles": principal.roles,
        }
        
        tenant_keys = [k.strip() for k in (getattr(cfg, "jwt_tenant_claims", "tid,org,tenant,tenant_id,org_id,organization") or "tid").split(",") if k.strip()]
        org_claim = (getattr(cfg, "jwt_organization_claim", "") or "").strip()
        if org_claim and org_claim not in tenant_keys:
            tenant_keys.append(org_claim)
        
        tenant_claim_values = {}
        for key in tenant_keys:
            if key in decoded:
                tenant_claim_values[key] = decoded[key]
        
        tenant_candidate = None
        tenant_origin = None
        try:
            from ....core.security.auth import _extract_tenant_candidate  # type: ignore
            tenant_candidate, tenant_origin = _extract_tenant_candidate(cfg, decoded, tenant_keys)  # type: ignore[attr-defined]
        except Exception as e:
            logger.warning("debug_claims_tenant_extract_failed", error=str(e), error_type=type(e).__name__)
            tenant_origin = f"error: {e}"
        
        project_keys = [k.strip() for k in (getattr(cfg, "jwt_project_claims", "project_id,project") or "project_id").split(",") if k.strip()]
        project_claim_values = {}
        for key in project_keys:
            if key in decoded:
                project_claim_values[key] = decoded[key]
        
        return {
            "all_claim_keys": list(decoded.keys()),
            "principal_extraction": principal_info,
            "tenant_claim_values": tenant_claim_values,
            "tenant_keys_checked": tenant_keys,
            "tenant_candidate": tenant_candidate,
            "tenant_candidate_origin": tenant_origin,
            "project_claim_values": project_claim_values,
            "project_keys_checked": project_keys,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("debug_claims failed", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to decode JWT claims.")


DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
# What the identity provider answers while a device sign-in is not finished, passed on to the CLI.
_DEVICE_WAITING = frozenset({"authorization_pending", "slow_down"})


class DeviceSignInRequest(BaseModel):
    """The PKCE challenge a device sign-in starts with."""

    code_challenge: str = Field(
        ...,
        pattern=_CLI_CHALLENGE_RE.pattern,
        description=("base64url SHA-256 (no padding) of a random secret the CLI keeps. "
                     "POST /api/v1/auth/device/token needs that secret as code_verifier."),
        json_schema_extra={"example": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"},
    )


class DeviceSignInStart(BaseModel):
    """A device sign-in started: what the person enters, where, and what the CLI polls with."""

    device_code: str = Field(..., description="What the CLI polls POST /api/v1/auth/device/token with; keep it secret.",
                             json_schema_extra={"example": "a1b2c3..."})
    user_code: str = Field(..., description="The code the person enters at verification_uri.",
                           json_schema_extra={"example": "WDJB-MJHT"})
    verification_uri: str = Field(..., description="The identity provider's page where the person enters the code.",
                                  json_schema_extra={"example": "https://motet.example.com/realms/motet/device"})
    verification_uri_complete: Optional[str] = Field(
        default=None, description="The same page with the code filled in.",
        json_schema_extra={"example": "https://motet.example.com/realms/motet/device?user_code=WDJB-MJHT"},
    )
    expires_in: int = Field(..., description="Seconds the codes live.", json_schema_extra={"example": 600})
    interval: int = Field(default=5, description="Seconds to wait between polls.", json_schema_extra={"example": 5})


class DeviceTokenRequest(BaseModel):
    """The device code a device sign-in started with, and the secret behind its challenge."""

    device_code: str = Field(..., min_length=8, max_length=512,
                             description="The device_code POST /api/v1/auth/device answered.",
                             json_schema_extra={"example": "a1b2c3..."})
    code_verifier: str = Field(
        ...,
        pattern=_CLI_VERIFIER_RE.pattern,
        description="The secret whose base64url SHA-256 was sent to POST /api/v1/auth/device as code_challenge.",
        json_schema_extra={"example": "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"},
    )


def _browser_uri(uri: Optional[str], keycloak: Dict[str, str]) -> Optional[str]:
    """A provider address named by its internal base, as the person's browser reaches it."""
    if uri and uri.startswith(keycloak["internal_realm_base"]):
        return keycloak["browser_realm_base"] + uri[len(keycloak["internal_realm_base"]):]
    return uri


@router.post(
    "/device",
    response_model=DeviceSignInStart,
    responses={
        200: {"description": "The codes for a device sign-in"},
        502: {"description": "The identity provider refused or could not start a device sign-in"},
    },
)
async def start_device_sign_in(body: DeviceSignInRequest) -> DeviceSignInStart:
    """
    Start a sign-in for a machine without a browser (``motet auth login --device``).

    The person opens ``verification_uri`` on any device, enters
    ``user_code`` and signs in; the CLI polls ``POST /api/v1/auth/device/token``
    with ``device_code`` and the secret behind ``code_challenge`` meanwhile.
    Needs no authentication.
    """
    cfg = get_config()
    keycloak = _resolve_keycloak_endpoints(cfg)
    client_id = getattr(cfg, "keycloak_client_id", None) or "motet-ai-stack"
    try:
        async with httpx.AsyncClient() as client:
            answer = await client.post(
                f"{keycloak['internal_realm_base']}/protocol/openid-connect/auth/device",
                data={"client_id": client_id, "scope": LOGIN_SCOPE,
                      "code_challenge": body.code_challenge, "code_challenge_method": "S256"},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=10.0,
            )
    except httpx.HTTPError as exc:
        logger.error("device_sign_in_start_unreachable", error=str(exc), error_type=type(exc).__name__)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail="The identity provider could not be reached. Try again.") from exc
    if answer.status_code != 200:
        logger.error("device_sign_in_start_refused", status_code=answer.status_code, body=answer.text[:300])
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail="The identity provider refused to start a device sign-in.")
    started = answer.json()
    return DeviceSignInStart(
        device_code=started["device_code"],
        user_code=started["user_code"],
        verification_uri=_browser_uri(started["verification_uri"], keycloak) or "",
        verification_uri_complete=_browser_uri(started.get("verification_uri_complete"), keycloak),
        expires_in=int(started.get("expires_in") or 0),
        interval=int(started.get("interval") or 5),
    )


@router.post(
    "/device/token",
    response_model=CliTokenResponse,
    responses={
        200: {"description": "Signed in: the access token and the CLI's refresh handle"},
        400: {
            "description": ("Not yet (``authorization_pending``, ``slow_down``: poll again) or never "
                            "(``expired_token``, ``access_denied``, or ``invalid_grant`` for a wrong "
                            "``code_verifier``: start again)"),
            "content": {"application/json": {"example": {"error": "authorization_pending"}}},
        },
        401: {"description": "The sign-in names no person with an organization"},
        502: {"description": "The identity provider failed"},
    },
)
async def finish_device_sign_in(request: Request, body: DeviceTokenRequest) -> Response:
    """
    Poll a device sign-in. Once the person has signed in, start the CLI's
    sign-in session and answer its access token and refresh handle.
    """
    cfg = get_config()
    keycloak = _resolve_keycloak_endpoints(cfg)
    client_id = getattr(cfg, "keycloak_client_id", None) or "motet-ai-stack"
    try:
        async with httpx.AsyncClient() as client:
            answer = await client.post(
                f"{keycloak['internal_realm_base']}/protocol/openid-connect/token",
                data={"grant_type": DEVICE_GRANT, "client_id": client_id, "device_code": body.device_code,
                      "code_verifier": body.code_verifier},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=10.0,
            )
    except httpx.HTTPError as exc:
        logger.error("device_sign_in_poll_unreachable", error=str(exc), error_type=type(exc).__name__)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail="The identity provider could not be reached. Try again.") from exc
    if answer.status_code >= 500:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail="The identity provider failed. Try again.")
    token_data = answer.json()
    if answer.status_code != 200:
        error = str(token_data.get("error") or "access_denied")
        if error not in _DEVICE_WAITING:
            logger.info("device_sign_in_ended", error=error)
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"error": error})
    jwt_token = token_data.get("access_token")
    try:
        cache = getattr(getattr(getattr(request, "app", None), "state", None), "_jwks_cache_obj", None)
        decoded = _verify_jwt_token(cfg, jwt_token, cache) if jwt_token else None
        if not decoded:
            raise ValueError("the token did not verify")
        principal_id, _organizations = person_from_claims(decoded, cfg)
    except ValueError as exc:
        logger.warning("device_sign_in_no_person", error=str(exc))
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="This sign-in names no person with an organization.") from exc
    started = _start_sign_in(get_sync_redis_client("auth"), principal_id,
                             str(decoded.get("sid") or "") or None, token_data)
    logger.info("device_sign_in_finished", principal_id=principal_id[:8] + "...")
    answer_body = CliTokenResponse(access_token=str(jwt_token), refresh_handle=started[0] if started else None)
    response = JSONResponse(content=answer_body.model_dump(exclude_none=True))
    response.headers["Cache-Control"] = "no-store"
    return response


def _session_identity(request: Request) -> tuple[str, Optional[str]]:
    """(principal_id, session id) of the bearer's sign-in, for logout.

    The JWT must verify, expiry included. It names the person and their
    Keycloak session (``sid``); no organization is chosen, so the request
    needs no ``X-Motet-Organization``.
    """
    auth_header = request.headers.get("Authorization") or ""
    token = auth_header.removeprefix("Bearer ").strip() if auth_header.startswith("Bearer ") else ""
    refused = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required. Please provide a valid JWT token.",
    )
    if not token or "." not in token or token.startswith("sa_"):
        raise refused
    cfg = get_config()
    try:
        cache = getattr(getattr(getattr(request, "app", None), "state", None), "_jwks_cache_obj", None)
    except (AttributeError, KeyError):
        # Request.app reads scope["app"]: a request without an app has no JWKS cache.
        cache = None
    try:
        decoded = _verify_jwt_token(cfg, token, cache)
    except Exception as e:
        logger.debug("Failed to verify the JWT for logout", error=str(e))
        raise refused from e
    if not decoded:
        raise refused
    try:
        principal_id, _organizations = person_from_claims(decoded, cfg)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token missing subject or organization claim. Please log in again."
        ) from exc
    return principal_id, (str(decoded.get("sid") or "") or None)


class RefreshRequest(BaseModel):
    """The CLI's refresh credential. A browser sends none: its handle is the ``motet_refresh`` cookie."""

    refresh_handle: Optional[str] = Field(
        default=None,
        max_length=256,
        description="The refresh handle the CLI received at sign-in or from its last refresh.",
        json_schema_extra={"example": "mr_3f2a9c0e1b7d4a6f8e5c2b1a0d9f8e7c.Kx2..."},
    )


class RefreshResponse(BaseModel):
    """A renewed sign-in."""

    access_token: Optional[str] = Field(..., description="JWT access token for the API.", json_schema_extra={"example": "eyJhbGciOi..."})
    id_token: Optional[str] = Field(default=None, description="OpenID Connect ID token (the browser keeps it for sign-out).", json_schema_extra={"example": "eyJhbGciOi..."})
    expires_in: int = Field(..., description="Seconds the access token lives.", json_schema_extra={"example": 300})
    token_type: str = Field(default="Bearer", description="Always Bearer.", json_schema_extra={"example": "Bearer"})
    refresh_handle: Optional[str] = Field(
        default=None,
        description="The next refresh handle, for a CLI that sent one in the body; a browser gets it as the cookie instead.",
        json_schema_extra={"example": "mr_3f2a9c0e1b7d4a6f8e5c2b1a0d9f8e7c.Lq9..."},
    )


SIGN_IN_ENDED_DETAIL = "Your sign-in has ended. Please sign in again."
SIGN_IN_REUSED_DETAIL = "This sign-in was ended because its refresh credential was used twice. Please sign in again."
# How long a renewal waits for another renewal of the same sign-in.
_LOCK_WAIT_SECONDS = 5.0


def _sign_in_refused(detail: str, from_cookie: bool) -> JSONResponse:
    response = JSONResponse(status_code=status.HTTP_401_UNAUTHORIZED, content={"detail": detail})
    if from_cookie:
        _clear_refresh_cookie(response)
    return response


async def _end_at_identity_provider(cfg: Config, refresh_tokens: List[str]) -> None:
    """End the identity provider's sessions those refresh tokens belong to (a reused handle)."""
    if not refresh_tokens:
        return
    keycloak = _resolve_keycloak_endpoints(cfg)
    client_id = getattr(cfg, "keycloak_client_id", None) or "motet-ai-stack"
    url = f"{keycloak['internal_realm_base']}/protocol/openid-connect/logout"
    async with httpx.AsyncClient() as client:
        for token in refresh_tokens:
            try:
                answer = await client.post(url, data={"client_id": client_id, "refresh_token": token},
                                           headers={"Content-Type": "application/x-www-form-urlencoded"},
                                           timeout=10.0)
                answer.raise_for_status()
            except Exception as exc:
                logger.warning("identity_provider_logout_failed", error=str(exc), error_type=type(exc).__name__)


@router.post(
    "/refresh",
    response_model=RefreshResponse,
    responses={
        200: {"description": "A new access token; the refresh handle sent is replaced (cookie or ``refresh_handle``)"},
        401: {
            "description": "No live sign-in: no handle, an unknown or ended one, or a replaced one (which ends the sign-in)",
            "content": {"application/json": {"example": {"detail": SIGN_IN_ENDED_DETAIL}}},
        },
        500: {"description": "The stored sign-in does not open (``record_unreadable``) or the identity provider failed"},
    },
)
async def refresh_token(request: Request, body: Optional[RefreshRequest] = None) -> Response:
    """
    Renew a sign-in with its refresh handle.

    A browser sends none in the body: its handle is the ``motet_refresh``
    cookie (HttpOnly, sent only to this path), and the answer sets the next
    one. The CLI sends ``refresh_handle`` and gets the next one in the
    answer. An access token is not a refresh credential and is not read.
    Each handle renews once: the one it replaced still works for a few
    seconds, and any older one ends the sign-in, here and at the identity
    provider. Needs no organization: the new token lists every membership.
    """
    cfg = get_config()
    from_body = bool(body and body.refresh_handle)
    handle = body.refresh_handle if from_body and body else request.cookies.get(REFRESH_COOKIE)
    from_cookie = not from_body
    session = sign_in_sessions.session_of(handle)
    if not session:
        return _sign_in_refused(SIGN_IN_ENDED_DETAIL, from_cookie)

    sync_redis = get_sync_redis_client("auth")
    lock_token: Optional[str] = None
    deadline = time.monotonic() + _LOCK_WAIT_SECONDS
    while not (lock_token := sign_in_sessions.lock(sync_redis, session)):
        if time.monotonic() > deadline:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                                detail="Another renewal of this sign-in is in progress. Try again.")
        await asyncio.sleep(0.1)
    try:
        try:
            claim = sign_in_sessions.claim(sync_redis, handle)
        except sign_in_sessions.SignInEnded:
            return _sign_in_refused(SIGN_IN_ENDED_DETAIL, from_cookie)
        except sign_in_sessions.SignInReused as reused:
            await _end_at_identity_provider(cfg, reused.idp_refresh_tokens)
            return _sign_in_refused(SIGN_IN_REUSED_DETAIL, from_cookie)

        keycloak = _resolve_keycloak_endpoints(cfg)
        client_id = getattr(cfg, "keycloak_client_id", None) or "motet-ai-stack"
        token_url = f"{keycloak['internal_realm_base']}/protocol/openid-connect/token"
        try:
            async with httpx.AsyncClient() as client:
                token_response = await client.post(
                    token_url,
                    data={"grant_type": "refresh_token", "client_id": client_id,
                          "refresh_token": claim.idp_refresh_token},
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    timeout=10.0,
                )
        except httpx.HTTPError as e:
            logger.error("Token refresh could not reach the identity provider", error=str(e), exc_info=True)
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                                detail="The identity provider could not be reached. Try again.") from e
        if token_response.status_code >= 500:
            logger.error("Token refresh failed at the identity provider", status_code=token_response.status_code)
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                                detail="The identity provider failed to renew the sign-in. Try again.")
        if token_response.status_code != 200:
            # The identity provider ended the session (idle, maximum lifetime, sign-out elsewhere).
            logger.info("Token refresh refused by the identity provider", status_code=token_response.status_code)
            sign_in_sessions.end(sync_redis, claim.session)
            return _sign_in_refused(SIGN_IN_ENDED_DETAIL, from_cookie)
        new_token_data = token_response.json()
        new_access_token = new_token_data.get("access_token")
        new_id_token = new_token_data.get("id_token")
        if not (new_access_token or new_id_token) or not new_token_data.get("refresh_token"):
            logger.error("Refresh answer lacks a token", token_data_keys=list(new_token_data.keys()))
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                                detail="No valid token received from the identity provider.")
        ttl = _refresh_lifetime(new_token_data)
        if not ttl:
            logger.error("Refresh answer has no refresh_expires_in")
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                                detail="The identity provider's answer has no refresh lifetime.")
        next_handle = sign_in_sessions.rotate(sync_redis, claim, str(new_token_data["refresh_token"]),
                                              ttl_seconds=ttl)
    finally:
        sign_in_sessions.unlock(sync_redis, session, lock_token)

    logger.info("Token refresh successful", principal_id=claim.principal_id[:8] + "...")
    answer = RefreshResponse(
        access_token=new_access_token,
        id_token=new_id_token,
        expires_in=int(new_token_data.get("expires_in") or 0),
        token_type=new_token_data.get("token_type") or "Bearer",
        refresh_handle=next_handle if from_body else None,
    )
    response = JSONResponse(content=answer.model_dump(exclude_none=True))
    response.headers["Cache-Control"] = "no-store"
    if from_cookie:
        _set_refresh_cookie(response, next_handle, ttl)
    return response


@router.get("/identity-provider-logout")
async def identity_provider_logout_url(
    request: Request,
    post_logout_redirect_uri: Optional[str] = Query(
        None,
        description="URI to redirect to after IdP logout (e.g. app origin); must match client's post logout redirect URIs in the identity provider.",
    ),
    id_token_hint: Optional[str] = Query(
        None,
        description="ID token from the current session; required by Keycloak (and some other IdPs) when using post_logout_redirect_uri. Client should pass this before clearing tokens.",
    ),
) -> Dict[str, Any]:
    """
    Return identity provider end-session URL for full SSO logout.
    
    When using an IdP (e.g. Keycloak), the app's logout only clears the app's tokens;
    the IdP session (cookie) remains, so the next login redirects back without prompting.
    Redirecting the browser to the URL returned here logs the user out of the IdP
    and then optionally back to post_logout_redirect_uri.
    
    Keycloak requires id_token_hint when post_logout_redirect_uri is used; the client
    should pass the current id_token (e.g. from localStorage) before clearing it.
    
    Currently implemented for Keycloak (OIDC end-session endpoint).
    
    Returns:
        {"url": "<idp logout url>"} when JWT/IdP is configured, else {"url": null}.
    """
    cfg = get_config()
    if not cfg.jwt_jwks_url or "/realms/" not in (cfg.jwt_issuer or ""):
        return {"url": None}
    try:
        keycloak = _resolve_keycloak_endpoints(cfg)
    except HTTPException:
        return {"url": None}
    base = public_base_url(request)
    redirect_uri = (post_logout_redirect_uri or base).strip()
    if not redirect_uri:
        redirect_uri = base
    logout_path = f"{keycloak['browser_realm_base']}/protocol/openid-connect/logout"
    params: Dict[str, str] = {}
    if redirect_uri:
        params["post_logout_redirect_uri"] = redirect_uri
    if id_token_hint:
        params["id_token_hint"] = id_token_hint
    url = f"{logout_path}?{urlencode(params)}" if params else logout_path
    return {"url": url}


@router.get("/logout")
async def logout(request: Request) -> Response:
    """
    Logout endpoint: ends this sign-in's refresh sessions on the server.

    Ends every refresh session of the bearer's person and identity-provider
    session (``sid``): the browser's and a CLI signed in through the same
    browser session. The person's other sign-ins (other browsers) keep
    theirs. The access token must be live. Needs no organization. A service
    account or API key has no sign-in session: it is authenticated and
    nothing is cleared. The answer clears the browser's refresh cookie; the
    client then clears its tokens and goes to the identity provider's
    end-session (``GET /api/v1/auth/identity-provider-logout``).
    """
    auth_header = request.headers.get("Authorization") or ""
    bearer = auth_header.removeprefix("Bearer ").strip() if auth_header.startswith("Bearer ") else ""
    if not bearer or bearer.startswith("sa_") or "." not in bearer:
        from ..shared.auth import authenticate_connection

        principal = authenticate_connection(request)
        logger.info("Logout without a sign-in session", principal_id=principal.id)
        return JSONResponse({"status": "success", "message": "This credential has no sign-in session; nothing to clear."})
    principal_id, session_id = _session_identity(request)
    logger.info("User logout", principal_id=principal_id)
    sign_in_sessions.end_person_session(get_sync_redis_client("auth"), principal_id, session_id)
    response = JSONResponse({"status": "success", "message": "Logged out. Clear your tokens on this device."})
    _clear_refresh_cookie(response)
    return response


# Export the router
__all__ = ["router"]

