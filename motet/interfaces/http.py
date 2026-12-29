"""
Motet - HTTP Interface

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    FastAPI-based HTTP interface for the Motet distributed framework.
    Provides REST API endpoints, WebSocket support, and web-based UI for
    interacting with the distributed AI system.

Dependencies:
    - fastapi: Web framework and API endpoints
    - websockets: Real-time communication
    - jinja2: Template rendering for UI
    - redis: Distributed state management
    - structlog: Structured logging

Usage:
    uvicorn motet.interfaces.http:app --host 127.0.0.1 --port 8000

Notes:
    - App ``version`` is the Motet product version from package metadata
    - OpenAPI license is FSL-1.1-ALv2 (not a leftover permissive name)
    - Supports both REST API and WebSocket communication
    - Includes web-based UI for system monitoring
    - Integrates with distributed orchestration system
    - Each request is its principal's tenant's work
      (``tenant_valkey_sleep.waking``). A platform admin's change (any
      method but GET, HEAD and OPTIONS) is also the work of the tenant it
      names, in a tenant route's path (``/api/v1/tenants/{tenant_id}/...``)
      or the ``tenant_id`` query parameter (``request_named_tenant``). Only
      those tenants' sleeping Valkeys wake; reads of another tenant, health
      checks and scrapes wake none
    - Cross-origin answers come from ``ProviderOriginCors``
      (``api/shared/provider_origins.py``), outside the stack's own CORS: it
      answers the origins the organizations' enabled identity providers
      list, without credentials, and leaves every other origin to the
      stack's CORS settings
    - The request middleware reads the principal only to label the log
      context and wake the tenant (``labels_only=True``); each route's own
      dependency authorizes it
    - Registers the public error handlers (``api/shared/errors.py``): API
      failures answer with a status, ``detail``, ``code`` and retry hint
    - Provides comprehensive health and metrics endpoints
    - ``GET /health`` is liveness only (cheap Redis PING + component presence),
      plus a ``platform`` status line: the freshest platform member
      heartbeat's age, ``ok`` / ``degraded`` / ``stale`` / ``down``, how
      many members are live and how many report platform commands missing
      (with the commands). A stale or missing heartbeat logs
      ``platform_heartbeat_stale``; a member missing platform commands logs
      ``platform_commands_missing``. ``/metrics`` carries
      ``motet_platform_heartbeat_age_seconds``,
      ``motet_platform_members_live`` and
      ``motet_platform_members_missing_commands`` for alarms, and each
      platform member's last audit ingest pass
      (``motet_audit_ingest_pass_ms``,
      ``motet_audit_ingest_last_pass_age_seconds``), and the fleet's model
      and tool call totals from the command audit record
      (``motet_model_calls_total``, ``motet_tool_calls_total`` and their
      errors and duration histograms).
      Docker probes this path; a Valkey FT.SEARCH here blocks the asyncio loop
      and stalls Chat Explorer SSE. Use ``GET /health/vector`` for index probes.
    - ``GET /api/v1/version`` reports Motet product versions (API, workers,
      and configured siblings) and a skew flag. Authenticated; not part of
      the liveness probe.
    - /docs and /redoc use relaxed frame headers (SAMEORIGIN, frame-ancestors 'self') so the
      ops dashboard can embed them at /manage/api-docs; other routes keep DENY / frame-ancestors 'none'.
    - /redoc also allows ``worker-src 'self' blob:`` so ReDoc search can index
      the spec (it starts a blob Web Worker). /docs and other routes do not.
    - Custom /docs and /redoc HTML force color-scheme: light and an opaque white page
      background so Swagger/ReDoc stay readable when the ops dashboard is in dark mode
      (iframe transparency would otherwise show the dark parent through light-theme text).
    - Startup registers core command types in this process so /api/v1/commands can
      resolve them on a cold API; bundle commands register only in workers and are
      resolved through the Redis bundle catalog.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Optional
import httpx

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.websockets import WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, HTMLResponse, RedirectResponse, Response, FileResponse
from pathlib import Path

from .._version import get_version
from ..core.config import Config, get_config, own_config
from ..core.stack import MotetStack
from ..core.observability.logging import setup_logging
from ..core.observability import trace_store as tracing
import structlog
from motet.core.utils.env import env_flag

logger = structlog.get_logger(__name__)


# Segments under ``/api/v1/tenants/`` that are not a tenant id (the collection's own routes).
_TENANT_COLLECTION_ROUTES = frozenset({"domains", "ensure-defaults"})


def request_path_tenant(path: str) -> str:
    """The tenant a tenant route acts on (``/api/v1/tenants/{tenant_id}/...``), or "" for any other path."""
    prefix = "/api/v1/tenants/"
    if not path.startswith(prefix):
        return ""
    tenant = path[len(prefix):].split("/", 1)[0].strip().lower()
    return "" if not tenant or tenant in _TENANT_COLLECTION_ROUTES else tenant


def request_named_tenant(method: str, path: str, query_tenant: Optional[str], principal: Any) -> str:
    """The other tenant a platform admin's change acts on, or "": the request is that tenant's work too.

    A request is its principal's tenant's work and wakes no other tenant's
    Valkey. A platform admin changing something in another tenant names it
    in a tenant route's path or in the ``tenant_id`` query parameter; that
    tenant must be reachable for the change and for its audit row, so the
    request wakes it. A read wakes no one (a sleeping tenant's reads answer
    from its stored records), and nobody but a platform admin can act in
    another tenant, so nobody else's request widens what wakes.
    """
    from motet.core.distributed.tenant_keys import is_platform_tenant_id, normalize_tenant_id
    from motet.core.security.platform_roles import is_platform_admin_roles

    from .api.shared.platform_actions import ALL_TENANTS, SAFE_METHODS

    if principal is None or method.upper() in SAFE_METHODS:
        return ""
    if not is_platform_admin_roles(getattr(principal, "roles", None) or [], getattr(principal, "tenant_id", None)):
        return ""
    tenant = request_path_tenant(path) or normalize_tenant_id(query_tenant)
    return "" if not tenant or tenant == ALL_TENANTS or is_platform_tenant_id(tenant) else tenant


def _request_is_secure(request: Request) -> bool:
    forwarded_proto = request.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower()
    return request.url.scheme == "https" or forwarded_proto == "https"


def _apply_security_headers(request: Request, response: Response, cfg: Config) -> None:
    if not getattr(cfg, "security_headers_enabled", True):
        return

    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    # FastAPI Swagger/ReDoc are embedded in iframes from /manage/api-docs (same origin).
    # DENY + frame-ancestors 'none' blocks that; SAMEORIGIN + frame-ancestors 'self' allows it.
    _path_norm = request.url.path.rstrip("/") or "/"
    _api_docs_iframe_targets = _path_norm in ("/docs", "/redoc")
    if _api_docs_iframe_targets:
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        _csp = cfg.security_headers_csp
        if "frame-ancestors 'none'" in _csp:
            _csp = _csp.replace("frame-ancestors 'none'", "frame-ancestors 'self'", 1)
        # ReDoc search indexes the spec in a blob: Web Worker. Without
        # worker-src, browsers fall back to script-src (no blob) and search
        # is a no-op. Keep this on /redoc only.
        if _path_norm == "/redoc" and "worker-src" not in _csp:
            _csp = f"{_csp.rstrip('; ')}; worker-src 'self' blob:"
        response.headers.setdefault("Content-Security-Policy", _csp)
    else:
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Content-Security-Policy", cfg.security_headers_csp)
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy",
        "accelerometer=(), camera=(), geolocation=(), gyroscope=(), microphone=(), payment=(), usb=()",
    )

    if _request_is_secure(request):
        hsts_parts = [f"max-age={int(getattr(cfg, 'security_headers_hsts_max_age_seconds', 31536000) or 31536000)}"]
        if getattr(cfg, "security_headers_hsts_include_subdomains", True):
            hsts_parts.append("includeSubDomains")
        if getattr(cfg, "security_headers_hsts_preload", False):
            hsts_parts.append("preload")
        response.headers.setdefault("Strict-Transport-Security", "; ".join(hsts_parts))









from contextlib import asynccontextmanager


@asynccontextmanager
async def _lifespan(app: FastAPI):
    """Startup and shutdown lifecycle for the FastAPI app."""
    # --- startup ---
    from ..core.utils.env import enforce_stack_policy

    enforce_stack_policy("api")  # a production stack never runs in debug mode
    # A faulty endpoints file, or a private range that would reach Motet's own servers, stops the start.
    from ..core.models.endpoint_store import check_operator_settings

    await asyncio.to_thread(check_operator_settings)
    # Register core command types in this process. Workers do the same at init
    # (worker_initialization.py); without it the API's local registry is empty on
    # a cold start and /commands endpoints 404 on core types the workers can run.
    # Bundle commands are not covered — those register only in workers, and the
    # command endpoints fall back to the Redis bundle catalog for them.
    try:
        from ..core.commands.distributed import DistributedCommand
        DistributedCommand._ensure_commands_registered()
        logger.info("Core command types registered")
    except Exception as e:
        logger.error("core_command_registration_failed", error=str(e), exc_info=True)
        raise

    from ..core.workers import start_event_observers
    await start_event_observers()
    logger.info("EventObserverManager started")

    # User grants: the API creates the signing key (a tenant can turn grants
    # on while the platform default is off); the platform worker only loads
    # it. A failure is loud but not fatal: commands then run without grants
    # and the checks count them.
    try:
        from ..core.security.user_grant_dispatch import user_grant_mode
        from ..core.security.user_grant_keys import grant_key_ring

        ring = await asyncio.to_thread(grant_key_ring, create=True)
        logger.info("user_grant_signing_key_ready", kid=ring.kid, default_mode=user_grant_mode())
    except Exception as e:
        logger.error("user_grant_signing_key_unavailable", error=str(e), exc_info=True)

    try:
        cfg = get_config()
        if bool(getattr(cfg, "seed_model_profiles_on_startup", False)):
            from ..core.models.profile_seeding import seed_model_profiles_if_configured
            result = await seed_model_profiles_if_configured(cfg)
            logger.info("model_profile_seed_startup_result", result=result)
    except Exception as e:
        logger.error("model_profile_seed_startup_failed", error=str(e), exc_info=True)
        raise

    yield

    # --- shutdown ---
    from ..core.workers import stop_event_observers
    await stop_event_observers()
    logger.info("EventObserverManager stopped")


# Swagger UI / ReDoc are light-theme UIs. Without an opaque page background they
# become unreadable when embedded in the dark-mode ops dashboard (transparent
# iframe body shows the dark parent) or when a dark color-scheme is applied.
_API_DOCS_LIGHT_SCHEME_HEAD = """
<meta name="color-scheme" content="light">
<style>
  html, body { color-scheme: light; background: #ffffff; height: 100%; margin: 0; overflow: hidden; }
  body { background: #ffffff !important; }
  redoc, .redoc-wrap { display: block; height: 100%; }
</style>
"""


def _with_light_api_docs_scheme(response: HTMLResponse) -> HTMLResponse:
    """Inject light color-scheme + opaque white background into docs HTML."""
    html = bytes(response.body).decode("utf-8")
    if "</head>" in html:
        html = html.replace("</head>", f"{_API_DOCS_LIGHT_SCHEME_HEAD}</head>", 1)
    else:
        html = f"{_API_DOCS_LIGHT_SCHEME_HEAD}{html}"
    return HTMLResponse(content=html, status_code=response.status_code, media_type=response.media_type)


def create_app() -> FastAPI:
    setup_logging()
    app = FastAPI(
        title="Motet API",
        version=get_version(),
        lifespan=_lifespan,
        # Custom /docs and /redoc below inject an opaque light background for dark-mode embeds.
        docs_url=None,
        redoc_url=None,
        description="HTTP API for the Motet runtime: commands, schedules, execution, vault, and developer tools.",
        contact={
            "name": "Motet",
            "email": "support@motet.dev",
        },
        license_info={
            "name": "Functional Source License, Version 1.1, ALv2 Future License",
            "url": "https://fsl.software/",
        },
        openapi_tags=[
            {
                "name": "commands",
                "description": "Command deployment and hot-loading management",
            },
            {
                "name": "schedules",
                "description": "Scheduled command execution",
            },
            {
                "name": "vault",
                "description": "Secure credential storage and management",
            },
            {
                "name": "bundles",
                "description": "A bundle's secrets and credential space in a tenant",
            },
            {
                "name": "providers",
                "description": "An organization's model provider keys and provider policy",
            },
            {
                "name": "model-endpoints",
                "description": "Model servers an organization adds, called over Chat Completions or Responses",
            },
            {
                "name": "debug",
                "description": "Debug and developer tools (debug mode required)",
            },
            {
                "name": "workers",
                "description": "Worker management, health monitoring, and termination",
            },
            {
                "name": "workflows",
                "description": "Workflow creation, execution, and management",
            },
            {
                "name": "tools",
                "description": "Tool discovery, loading, and execution",
            },
            {
                "name": "memories",
                "description": "Memory management and retrieval",
            },
            {
                "name": "conversations",
                "description": "Conversation session management",
            },
            {
                "name": "models",
                "description": "Language model information",
            },
            {
                "name": "chat",
                "description": "Chat completions with streaming support",
            },
            {
                "name": "agents",
                "description": "Agent discovery and metadata",
            },
            {
                "name": "service-accounts",
                "description": "Service account token management",
            },
            {
                "name": "events",
                "description": "Real-time event streaming and statistics",
            },
            {
                "name": "identity",
                "description": "Principal and tenant identity information",
            },
            {
                "name": "oauth",
                "description": "The sign-in flow for MCP servers and integrations",
            },
            {
                "name": "lockbox",
                "description": "A person's lockbox: the accounts and tokens agents use for them",
            },
            {
                "name": "artifacts",
                "description": "Artifact upload, metadata, and file management",
            },
            {
                "name": "authentication",
                "description": "Login, callback, refresh, and logout",
            },
            {
                "name": "cost",
                "description": "Usage and cost tracking by tenant and principal",
            },
        ]
    )

    from fastapi.openapi.docs import (
        get_redoc_html,
        get_swagger_ui_html,
        get_swagger_ui_oauth2_redirect_html,
    )

    # FastAPI's defaults: this app leaves both set, so neither is ever None here.
    openapi_url = app.openapi_url or "/openapi.json"
    oauth2_redirect_url = app.swagger_ui_oauth2_redirect_url or "/docs/oauth2-redirect"

    @app.get("/docs", include_in_schema=False)
    async def swagger_ui_html() -> HTMLResponse:
        return _with_light_api_docs_scheme(
            get_swagger_ui_html(
                openapi_url=openapi_url,
                title=f"{app.title} - Swagger UI",
                oauth2_redirect_url=oauth2_redirect_url,
            )
        )

    @app.get(oauth2_redirect_url, include_in_schema=False)
    async def swagger_ui_redirect() -> HTMLResponse:
        return get_swagger_ui_oauth2_redirect_html()

    @app.get("/redoc", include_in_schema=False)
    async def redoc_html() -> HTMLResponse:
        return _with_light_api_docs_scheme(
            get_redoc_html(
                openapi_url=openapi_url,
                title=f"{app.title} - ReDoc",
            )
        )


    # Serve built Vite SPAs when present (e.g. in API Docker image used by AWS install)
    # Use SPA fallback (serve index.html for non-file paths) so client-side routes work on refresh.
    # Set explicit media types for assets so JS/CSS/fonts load correctly (e.g. on EC2).
    _static_root = Path("/app/static")
    _chat_explorer = _static_root / "chat"
    _manage = _static_root / "manage"

    def _media_type_for(path: Path) -> str | None:
        suffix = (path.suffix or "").lower()
        return {
            ".js": "application/javascript",
            ".mjs": "application/javascript",
            ".css": "text/css",
            ".json": "application/json",
            ".ico": "image/x-icon",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".svg": "image/svg+xml",
            ".woff": "font/woff",
            ".woff2": "font/woff2",
            ".ttf": "font/ttf",
            ".map": "application/json",
        }.get(suffix)

    if _chat_explorer.is_dir():
        def _serve_chat_explorer_spa(path_relative: str) -> Response:
            if not path_relative or path_relative == "index.html":
                return FileResponse(_chat_explorer / "index.html", media_type="text/html")
            safe = ( _chat_explorer / path_relative ).resolve()
            if not str(safe).startswith(str(_chat_explorer.resolve())):
                return FileResponse(_chat_explorer / "index.html", media_type="text/html")
            if safe.is_file():
                mt = _media_type_for(safe)
                return FileResponse(safe, media_type=mt) if mt else FileResponse(safe)
            return FileResponse(_chat_explorer / "index.html", media_type="text/html")

        @app.get("/chat", include_in_schema=False)
        def chat_explorer_index():
            return _serve_chat_explorer_spa("")

        @app.get("/chat/", include_in_schema=False)
        def chat_explorer_index_slash():
            return _serve_chat_explorer_spa("")

        @app.get("/chat/{full_path:path}", include_in_schema=False)
        def chat_explorer_spa(full_path: str):
            return _serve_chat_explorer_spa(full_path)
    if _manage.is_dir():
        # SPA fallback: serve index.html for any /manage/* path that is not a real file
        # so client-side routing works on refresh (e.g. /manage/workers)
        def _serve_manage_spa(path_relative: str) -> Response:
            if not path_relative or path_relative == "index.html":
                return FileResponse(_manage / "index.html", media_type="text/html")
            safe = ( _manage / path_relative ).resolve()
            if not str(safe).startswith(str(_manage.resolve())):
                return FileResponse(_manage / "index.html", media_type="text/html")
            if safe.is_file():
                mt = _media_type_for(safe)
                return FileResponse(safe, media_type=mt) if mt else FileResponse(safe)
            return FileResponse(_manage / "index.html", media_type="text/html")

        @app.get("/manage", include_in_schema=False)
        def manage_index():
            return _serve_manage_spa("")

        @app.get("/manage/", include_in_schema=False)
        def manage_index_slash():
            return _serve_manage_spa("")

        @app.get("/manage/{full_path:path}", include_in_schema=False)
        def manage_spa(full_path: str):
            return _serve_manage_spa(full_path)

    # Rate limiting structures (memory or redis)
    from collections import defaultdict, deque
    defaultdict(deque)
    cfg = own_config()

    _cors_origins = [o.strip() for o in (cfg.cors_allowed_origins or "").split(",") if o.strip()]
    _cors_methods = [m.strip() for m in cfg.cors_allowed_methods.split(",") if m.strip()]
    _cors_headers = [h.strip() for h in cfg.cors_allowed_headers.split(",") if h.strip()]
    if _cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=_cors_origins,
            allow_credentials=cfg.cors_allow_credentials,
            allow_methods=_cors_methods,
            allow_headers=_cors_headers,
        )
    from .api.shared.provider_origins import ProviderOriginCors

    # An application signed in through an organization's identity provider calls from its own origin.
    app.add_middleware(ProviderOriginCors, static_origins=_cors_origins, allow_methods=_cors_methods,
                       allow_headers=_cors_headers)
    from .api.shared.platform_actions import PlatformActionAudit

    # A platform admin's successful write in another tenant goes on that tenant's audit record.
    app.add_middleware(PlatformActionAudit)
    from ..core.security.auth import client_ip as _client_ip, validate_insecure_principal_header_policy

    validate_insecure_principal_header_policy(cfg)
    # Optional OpenTelemetry setup
    try:
        from ..core.observability import setup_tracing as _setup_tracing
        _setup_tracing(cfg.otel_enabled, cfg.otel_exporter, cfg.otel_otlp_endpoint)
    except Exception as exc:
        # Tracing is optional: the API runs without it.
        logger.warning("api_tracing_setup_failed", error=str(exc), error_type=type(exc).__name__)
    stack = MotetStack(cfg)
    # Provide runtime stack to tools for store access
    try:
        from ..core.tools import registry as _tools_registry
        _tools_registry.set_runtime_stack(stack)
    except Exception as exc:
        logger.warning("api_tools_runtime_stack_failed", error=str(exc), error_type=type(exc).__name__)
    # expose for background jobs/tests
    try:
        app.state.stack = stack
    except Exception as exc:
        logger.warning("api_app_state_stack_failed", error=str(exc), error_type=type(exc).__name__)
    # Initialize state management systems for API process
    try:
        # Initialize state registry using unified Redis manager
        from ..core.distributed.state_registry import initialize_state_registry
        initialize_state_registry()

        print("✅ State registry initialized in API process")
    except Exception as e:
        print(f"⚠️  State management initialization failed: {e}")
        logger.warning("api_state_registry_init_failed", error=str(e), error_type=type(e).__name__)
        # Continue without state management - execution tracking still works

    log = structlog.get_logger()
    # Event handling now uses EventBus (Redis pub/sub) - no need for separate handlers

    # Dev-only Vite proxy for Ant Design X prototype HMR (optional)
    # Enable with MOTET_DEV_VITE_PROXY=true (defaults to http://localhost:5173)
    import os as _os  # ensure local binding for env checks
    if env_flag("MOTET_DEV_VITE_PROXY"):
        VITE_TARGET = _os.getenv("MOTET_DEV_VITE_TARGET", "http://localhost:5173")
        VITE_PATHS = ["/chat", "/@vite", "/src", "/node_modules"]
        
        # Admin Dashboard Vite Dev Server (optional, port 5174)
        ADMIN_VITE_TARGET = _os.getenv("MOTET_DEV_ADMIN_VITE_TARGET", "http://localhost:5174")

        async def proxy_http_base(request: Request):
            """Proxy handler for base paths (e.g., /chat)."""
            # Map /chat to Vite's /chat/
            path = request.url.path
            if path == "/chat" or path == "/chat/":
                vite_path = "/chat/"
            elif path.startswith("/chat/"):
                # Keep the full path for Vite (it knows about /chat/ base)
                vite_path = path
            else:
                vite_path = path
            target = f"{VITE_TARGET}{vite_path}"
            if request.url.query:
                target = f"{target}?{request.url.query}"
            headers = dict(request.headers)
            headers.pop("host", None)
            try:
                async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
                    resp = await client.request(
                        request.method,
                        target,
                        headers=headers,
                        content=await request.body(),
                    )
                    # Read the full response body to avoid StreamConsumed errors
                    body = await resp.aread()
                return Response(
                    content=body,
                    status_code=resp.status_code,
                    headers={k: v for k, v in resp.headers.items() if k.lower() not in {"content-encoding", "transfer-encoding", "connection"}},
                    media_type=resp.headers.get("content-type"),
                )
            except Exception as e:
                log.error("Vite proxy error", target=target, error=str(e), exc_info=True)
                return JSONResponse(
                    {"error": "Proxy error", "target": target, "message": str(e)},
                    status_code=502
                )

        async def proxy_http(request: Request, full_path: str):
            """Proxy handler for subpaths (e.g., /chat/...)."""
            # Keep the full path for Vite (it knows about /chat/ base)
            path = request.url.path
            if path.startswith("/chat/"):
                vite_path = path
            else:
                vite_path = path
            target = f"{VITE_TARGET}{vite_path}"
            if request.url.query:
                target = f"{target}?{request.url.query}"
            headers = dict(request.headers)
            headers.pop("host", None)
            try:
                async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
                    resp = await client.request(
                        request.method,
                        target,
                        headers=headers,
                        content=await request.body(),
                    )
                    # Read the full response body to avoid StreamConsumed errors
                    body = await resp.aread()
                return Response(
                    content=body,
                    status_code=resp.status_code,
                    headers={k: v for k, v in resp.headers.items() if k.lower() not in {"content-encoding", "transfer-encoding", "connection"}},
                    media_type=resp.headers.get("content-type"),
                )
            except Exception as e:
                log.error("Vite proxy error", target=target, error=str(e), exc_info=True)
                return JSONResponse(
                    {"error": "Proxy error", "target": target, "message": str(e)},
                    status_code=502
                )

        try:
            import websockets
        except ImportError:
            websockets = None  # type: ignore

        async def proxy_ws_base(websocket: WebSocket):
            """WebSocket proxy for base paths (e.g., /chat)."""
            await proxy_ws(websocket, "")

        async def proxy_ws(websocket: WebSocket, full_path: str = ""):
            if websockets is None:
                await websocket.close(code=1011)
                return
            path = websocket.url.path
            qs = websocket.url.query
            
            # Map paths similar to HTTP proxy - keep full path for Vite
            if path == "/chat" or path.startswith("/chat/"):
                # Keep the full path for Vite (it knows about /chat/ base)
                if path == "/chat":
                    vite_path = "/chat/"
                else:
                    vite_path = path
            elif path.startswith("/@vite") or path.startswith("/src") or path.startswith("/node_modules"):
                # HMR WebSocket connections - map directly
                vite_path = path
            else:
                vite_path = path
            
            # Convert http:// to ws:// for WebSocket target
            target = VITE_TARGET.replace("http://", "ws://").replace("https://", "wss://") + vite_path
            if qs:
                target = f"{target}?{qs}"
            
            try:
                await websocket.accept()
            except Exception as e:
                log.warning("WebSocket accept failed", path=path, error=str(e))
                return
            
            try:
                async with websockets.connect(target, ping_interval=None) as target_ws:  # type: ignore
                    async def _client_to_target():
                        try:
                            while True:
                                msg = await websocket.receive_text()
                                await target_ws.send(msg)
                        except (WebSocketDisconnect, Exception) as e:
                            if not isinstance(e, WebSocketDisconnect):
                                log.warning("vite_ws_client_to_target_failed", path=path, error=str(e),
                                            error_type=type(e).__name__)
                            try:
                                await target_ws.close()
                            except Exception as close_err:
                                # Best-effort close; the target may be gone.
                                log.warning("vite_ws_target_close_failed", path=path, error=str(close_err),
                                            error_type=type(close_err).__name__)

                    async def _target_to_client():
                        try:
                            while True:
                                msg = await target_ws.recv()
                                if isinstance(msg, bytes):
                                    await websocket.send_bytes(msg)
                                else:
                                    await websocket.send_text(msg)
                        except (WebSocketDisconnect, Exception) as e:
                            if not isinstance(e, WebSocketDisconnect):
                                log.warning("vite_ws_target_to_client_failed", path=path, error=str(e),
                                            error_type=type(e).__name__)
                            try:
                                await websocket.close()
                            except Exception as close_err:
                                # Best-effort close; the client may be gone.
                                log.warning("vite_ws_client_close_failed", path=path, error=str(close_err),
                                            error_type=type(close_err).__name__)

                    await asyncio.gather(_client_to_target(), _target_to_client(), return_exceptions=True)
            except Exception as e:
                log.warning("WebSocket proxy connection failed", path=path, target=target, error=str(e))
                try:
                    await websocket.close(code=1011)
                except Exception as close_err:
                    # Best-effort close on a proxy error.
                    log.warning("vite_ws_close_failed", path=path, error=str(close_err),
                                error_type=type(close_err).__name__)

        for prefix in VITE_PATHS:
            # Match base path exactly
            app.add_api_route(
                prefix,
                proxy_http_base,
                methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
                include_in_schema=False,
            )
            # Match any subpath
            app.add_api_route(
                f"{prefix}/{{full_path:path}}",
                proxy_http,
                methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
                include_in_schema=False,
            )
            # WebSocket routes for subpaths
            app.add_api_websocket_route(f"{prefix}/{{full_path:path}}", proxy_ws)
            # Also handle base path for WebSocket (e.g., /chat)
            if prefix == "/chat":
                app.add_api_websocket_route(prefix, proxy_ws_base)

        # Motet management app (ops-dashboard) proxy routes (ADR-0066); served at /manage
        async def proxy_manage_http_base(request: Request):
            """Proxy handler for Motet management app base path."""
            path = request.url.path
            if path == "/manage" or path == "/manage/":
                vite_path = "/manage/"
            elif path.startswith("/manage/"):
                vite_path = path
            else:
                vite_path = path
            target = f"{ADMIN_VITE_TARGET}{vite_path}"
            if request.url.query:
                target = f"{target}?{request.url.query}"
            headers = dict(request.headers)
            headers.pop("host", None)
            try:
                async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
                    resp = await client.request(
                        request.method,
                        target,
                        headers=headers,
                        content=await request.body(),
                    )
                    body = await resp.aread()
                return Response(
                    content=body,
                    status_code=resp.status_code,
                    headers={k: v for k, v in resp.headers.items() if k.lower() not in {"content-encoding", "transfer-encoding", "connection"}},
                    media_type=resp.headers.get("content-type"),
                )
            except Exception as e:
                log.error("Manage Vite proxy error", target=target, error=str(e), exc_info=True)
                return JSONResponse(
                    {"error": "Proxy error", "target": target, "message": str(e)},
                    status_code=502
                )

        async def proxy_manage_http(request: Request, full_path: str):
            """Proxy handler for Motet management app subpaths."""
            path = request.url.path
            if path.startswith("/manage/"):
                vite_path = path
            else:
                vite_path = path
            target = f"{ADMIN_VITE_TARGET}{vite_path}"
            if request.url.query:
                target = f"{target}?{request.url.query}"
            headers = dict(request.headers)
            headers.pop("host", None)
            try:
                async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
                    resp = await client.request(
                        request.method,
                        target,
                        headers=headers,
                        content=await request.body(),
                    )
                    body = await resp.aread()
                return Response(
                    content=body,
                    status_code=resp.status_code,
                    headers={k: v for k, v in resp.headers.items() if k.lower() not in {"content-encoding", "transfer-encoding", "connection"}},
                    media_type=resp.headers.get("content-type"),
                )
            except Exception as e:
                log.error("Admin Vite proxy error", target=target, error=str(e), exc_info=True)
                return JSONResponse(
                    {"error": "Proxy error", "target": target, "message": str(e)},
                    status_code=502
                )

        # Register Motet management app (ops-dashboard) proxy routes at /manage
        app.add_api_route(
            "/manage",
            proxy_manage_http_base,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
            include_in_schema=False,
        )
        app.add_api_route(
            "/manage/{full_path:path}",
            proxy_manage_http,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
            include_in_schema=False,
        )

    # A browser at the bare address goes to Chat Explorer, where this process serves it (built
    # or through the dev proxy); anything else is told which API answers.
    serves_chat = any(getattr(route, "path", None) == "/chat" for route in app.router.routes)

    @app.get("/", include_in_schema=False)
    async def root(request: Request):
        vary = {"Vary": "Accept"}
        if serves_chat and "text/html" in request.headers.get("accept", ""):
            return RedirectResponse("/chat", status_code=302, headers=vary)
        return JSONResponse({"name": "Motet API", "version": app.version}, headers=vary)

    # Signed-out help: /help goes to the documentation and /llms.txt tells a program or an AI
    # agent, which cannot read the JavaScript apps, what answers here and where to read.
    from .api.shared.agent_guide import docs_address, llms_text
    from .api.shared.public_url import public_base_url as _public_base_url

    serves_manage = any(getattr(route, "path", None) == "/manage" for route in app.router.routes)

    @app.get("/help", include_in_schema=False)
    async def help_redirect():
        return RedirectResponse(docs_address(get_config().docs_url), status_code=302)

    @app.get("/llms.txt", include_in_schema=False)
    async def llms_txt(request: Request):
        body = llms_text(
            base_url=_public_base_url(request),
            docs_url=docs_address(get_config().docs_url),
            serves_chat=serves_chat,
            serves_manage=serves_manage,
        )
        return Response(body, media_type="text/markdown; charset=utf-8")

    # API v1 endpoints (ADR-0053). Load each router individually so one failure doesn't drop all.
    _API_V1_PACKAGE = "motet.interfaces.api.v1"
    _API_V1_ROUTERS = [
        "commands", "schedules", "vault", "debug", "workers", "workflows",
        "tools", "memories", "conversations", "models", "chat",
        "service_accounts", "events", "identity", "oauth", "auth",
        "artifacts", "cost", "developer_docs", "deploy", "agents", "devices",
        "image_stacks", "workspaces", "previews", "skills", "tenants", "surfaces", "bundles", "providers", "model_endpoints",
        "tasks", "mcp", "version", "seats", "audit", "grants", "logs",
        "handlers", "webhooks", "cases", "privacy", "support", "tool_policy", "approvals",
        "action_record", "checks", "health", "people", "lockbox", "lockbox_organization", "services",
        "identity_providers",
    ]
    import importlib
    _registered = []
    _failed = []
    for _name in _API_V1_ROUTERS:
        try:
            _mod_obj = importlib.import_module(f".{_name}", package=_API_V1_PACKAGE)
            _router = getattr(_mod_obj, "router", None)
            if _router is not None:
                app.include_router(_router)
                _registered.append(_name)
            else:
                logger.warning("API v1 module has no 'router'", module=_name)
                _failed.append(_name)
        except Exception as e:
            logger.warning(
                "Failed to load API v1 router",
                router=_name,
                error=str(e),
                exc_info=True,
            )
            _failed.append(_name)
    # Use print so it appears in docker logs even if log level filters structlog
    _summary = f"API v1: {len(_registered)} routers registered"
    if _failed:
        _summary += f", {len(_failed)} failed: {','.join(_failed)}"
    print(_summary)
    logger.info(
        "API v1 routers loaded",
        registered=len(_registered),
        failed=len(_failed),
        failed_routers=_failed if _failed else None,
    )

    # OpenAI-compatible facade (ADR-0125). Mounted at a drop-in prefix outside
    # /api/v1 because OpenAI clients hard-code the path suffix; this is the
    # documented ADR-0053 exception. Off unless explicitly enabled, since it
    # exposes models (and in deeper modes, tools) to third-party clients.
    if bool(getattr(cfg, "openai_compat_enabled", False)):
        try:
            from .api.openai_compat import router as _openai_compat_router

            _openai_compat_prefix = str(getattr(cfg, "openai_compat_prefix", "/v1") or "/v1")
            app.include_router(_openai_compat_router, prefix=_openai_compat_prefix.rstrip("/"))
            print(f"OpenAI-compatible facade mounted at {_openai_compat_prefix}")
            logger.info(
                "openai_compat_facade_mounted",
                prefix=_openai_compat_prefix,
                default_mode=getattr(cfg, "openai_compat_default_mode", "passthrough"),
            )
        except Exception as e:
            logger.error(
                "openai_compat_facade_mount_failed",
                error=str(e),
                exc_info=True,
            )

    from ..core.security.auth import extract_principal as _sec_extract_principal

    from ..core.security.ratelimit import RateLimiter as _RateLimiter
    _rl = _RateLimiter(
        backend=cfg.rate_limit_backend,
        redis_url=cfg.redis_url,
        limit_per_minute=cfg.rate_limit_per_minute,
        window_seconds=cfg.rate_limit_window_seconds or 60,
    )
    def _rate_limit(client_id: str) -> None:
        _rl.check(client_id)

    # Public error contract: code, user-safe message, retry hint.
    from .api.shared.errors import register_error_handlers
    register_error_handlers(app)

    # request/trace id middleware & basic metrics
    import uuid
    from prometheus_client import Counter, Histogram, generate_latest, CONTENT_TYPE_LATEST, CollectorRegistry
    from ..core.observability.metrics import set_registry
    REGISTRY = CollectorRegistry(auto_describe=True)
    REQ_COUNTER = Counter("motet_requests_total", "Total requests", ["method", "path", "status"], registry=REGISTRY)
    LATENCY = Histogram("motet_request_latency_seconds", "Request latency", ["method", "path"], registry=REGISTRY)
    # Authentication metrics
    AUTH_ATTEMPTS = Counter("motet_auth_attempts_total", "Total authentication attempts", ["auth_type", "status"], registry=REGISTRY)
    AUTH_LATENCY = Histogram("motet_auth_latency_seconds", "Authentication latency", ["auth_type"], registry=REGISTRY)
    try:
        set_registry(REGISTRY)
    except Exception as exc:
        log.warning("metrics_registry_set_failed", error=str(exc), error_type=type(exc).__name__)

    _NOT_TENANT_WORK = ("/metrics", "/health", "/healthz", "/api/v1/health")

    @app.middleware("http")
    async def add_trace_and_metrics(request: Request, call_next):
        trace_id = request.headers.get("X-Trace-Id") or uuid.uuid4().hex
        request.state.trace_id = trace_id
        try:
            from structlog.contextvars import bind_contextvars

            bind_contextvars(trace_id=trace_id)
        except Exception as exc:
            # Trace context is optional; once per request, so no traceback.
            log.warning("request_trace_context_bind_failed", error=str(exc), error_type=type(exc).__name__)
        # start trace if enabled
        try:
            # Attach identity if present
            principal = None
            auth_type = "none"
            auth_status = "failure"
            auth_start = time.time()
            try:
                principal = _sec_extract_principal(cfg, request, labels_only=True)
                if principal:
                    auth_status = "success"
                    # Determine auth type
                    claims = getattr(principal, "claims", {}) or {}
                    if claims.get("type") == "service_account":
                        auth_type = "service_account"
                    elif "sub" in claims or getattr(principal, "id", None):
                        auth_type = "jwt"
                    else:
                        auth_type = "header"
                else:
                    auth_type = "none"
            except Exception as exc:
                log.warning("request_principal_extract_failed", path=str(request.url.path), error=str(exc), error_type=type(exc).__name__)
                auth_type = "error"
                auth_status = "failure"
                principal = None
            auth_duration = time.time() - auth_start
            # Track authentication metrics
            try:
                AUTH_ATTEMPTS.labels(auth_type=auth_type, status=auth_status).inc()
                if auth_type != "none":
                    AUTH_LATENCY.labels(auth_type=auth_type).observe(auth_duration)
            except Exception as exc:
                # Metrics are optional; they must not break the request.
                log.warning("request_auth_metrics_failed", error=str(exc), error_type=type(exc).__name__)
            try:
                request.state.principal = principal
                request.state.tenant_id = getattr(principal, "tenant_id", None) if principal else None
            except Exception as exc:
                log.warning("request_state_principal_failed", error=str(exc), error_type=type(exc).__name__)
            try:
                from structlog.contextvars import bind_contextvars as _bind
                # No project here: the request's project is chosen and checked
                # after authentication (shared.projects.with_request_project
                # binds it), and a tenant or platform route has none.
                _bind(
                    principal_id=(getattr(principal, "id", None) if principal else None),
                    tenant_id=getattr(request.state, "tenant_id", None),
                )
            except Exception as exc:
                log.warning("request_identity_context_bind_failed", error=str(exc), error_type=type(exc).__name__)
            tracing.start_trace(trace_id, {
                "path": str(request.url.path),
                "method": request.method,
                "tenant_id": getattr(request.state, "tenant_id", None),
                "principal_id": getattr(principal, "id", None) if principal else None,
            })
        except Exception as exc:
            log.warning("trace_start_failed", error=str(exc), error_type=type(exc).__name__)
        # Global rate limiting (per-principal or per-IP)
        # Skip static assets, health checks, and dev proxy paths
        _rl_path = request.url.path
        _skip_rl = (
            _rl_path == "/health"
            or _rl_path.startswith("/chat/")
            or _rl_path.startswith("/manage/")
            or _rl_path.startswith("/@vite")
            or _rl_path.startswith("/src/")
            or _rl_path.startswith("/node_modules/")
            or _rl_path == "/metrics"
            or _rl_path == "/favicon.ico"
        )
        if not _skip_rl:
            try:
                _principal = getattr(request.state, "principal", None)
                client_id = (getattr(_principal, "id", None) if _principal else None) or _client_ip(request)
                _rate_limit(client_id)
                # Tenant-aggregate budget (requests_per_minute on the tenant
                # compute-domain record): a tenant with many principals is
                # capped as a tenant, not only per principal.
                _tenant_id = getattr(_principal, "tenant_id", None) if _principal else None
                if _tenant_id:
                    _rl.check_tenant(_tenant_id)
            except HTTPException:
                raise
            except Exception as exc:
                # A rate limiter failure must not block the request.
                log.warning("request_rate_limit_check_failed", path=_rl_path, error=str(exc), error_type=type(exc).__name__)
        start = time.time()
        if request.url.path.startswith(_NOT_TENANT_WORK):
            response = await call_next(request)
        else:
            from motet.core.distributed.tenant_valkey_sleep import waking

            # A request is its principal's tenant's work: that tenant's sleeping Valkey wakes when the request
            # reaches it, and no other tenant's does (the app runs in a copy of this context), but the tenant a
            # platform admin's change names. Scrapes, health checks and unauthenticated requests are no tenant's
            # work and wake nothing.
            named = request_named_tenant(request.method, request.url.path, request.query_params.get("tenant_id"),
                                         getattr(request.state, "principal", None))
            with waking(getattr(request.state, "tenant_id", None), named):
                response = await call_next(request)
        duration = time.time() - start
        try:
            REQ_COUNTER.labels(request.method, request.url.path, str(response.status_code)).inc()
            LATENCY.labels(request.method, request.url.path).observe(duration)
        except Exception as exc:
            log.warning("metrics_record_failed", error=str(exc), error_type=type(exc).__name__)
        _apply_security_headers(request, response, cfg)
        response.headers["X-Trace-Id"] = trace_id
        try:
            tracing.end_trace(trace_id, {"status": response.status_code, "duration": duration})
        except Exception as exc:
            log.warning("trace_end_failed", error=str(exc), error_type=type(exc).__name__)
        return response




    @app.get("/health", include_in_schema=False)
    async def health():
        # Liveness only. Do not FT.SEARCH here — Docker hits this every few
        # seconds and a hung Valkey Search command blocks the asyncio loop,
        # so Chat Explorer SSE never flushes tokens.
        redis_ok = False
        try:
            from motet.core.distributed.redis_manager import get_redis_client

            redis_ok = bool(await get_redis_client().ping())
        except Exception as exc:
            # Docker polls this every few seconds: no traceback.
            log.warning("health_redis_ping_failed", error=str(exc), error_type=type(exc).__name__)
            redis_ok = False
        return JSONResponse(
            {
                "status": "ok",
                "components": {
                    "memory": bool(stack.memory),
                    "redis": redis_ok,
                    "vector": bool(getattr(stack, "vector", None)),
                    "orchestrator": bool(getattr(stack, "orchestrator", None)),
                },
                # The platform members' heartbeats: wakes, releases and
                # schedule fires stop while every member is stale or down.
                "platform": await _platform_status_line() if redis_ok else {"status": "unknown"},
            }
        )

    async def _platform_status_line() -> dict:
        import asyncio as _asyncio

        from motet.core.workers.platform_member import STALE_HEARTBEAT_S, platform_status

        try:
            status = await _asyncio.to_thread(platform_status)
        except Exception as exc:
            log.warning("health_platform_status_failed", error=str(exc), error_type=type(exc).__name__)
            return {"status": "unknown", "error": str(exc)}
        if status.get("status") in ("stale", "down"):
            log.error("platform_heartbeat_stale", status=status.get("status"),
                      heartbeat_age_seconds=status.get("heartbeat_age_seconds"), threshold_seconds=STALE_HEARTBEAT_S,
                      members_live=status.get("members_live"))
        if status.get("members_missing_commands"):
            log.error("platform_commands_missing", members_missing_commands=status.get("members_missing_commands"),
                      missing_commands=status.get("missing_commands"),
                      members=[{key: m.get(key) for key in ("worker_id", "boot_id", "registry_size", "missing_commands")}
                               for m in status.get("members") or [] if m.get("commands_ok") is False])
        return {key: status.get(key) for key in (
            "status", "heartbeat_age_seconds", "members_live", "members_missing_commands", "missing_commands",
        )}


    @app.get("/metrics", include_in_schema=False)
    async def metrics(request: Request):
        if cfg.require_auth_for_ops_endpoints:
            from .api.shared.auth import get_current_principal as _get_principal
            await _get_principal(request)
        from fastapi import Response
        
        # This process's own registry; the fleet's figures follow, from the platform Valkey.
        combined_metrics = generate_latest(REGISTRY).decode('utf-8')
        combined_metrics += await _platform_metrics()
        combined_metrics += await _alarm_metrics()
        combined_metrics += await _ingest_metrics()
        return Response(content=combined_metrics.encode('utf-8'), media_type=CONTENT_TYPE_LATEST)

    async def _ingest_metrics() -> str:
        """The audit ingest's last pass per platform member, and the fleet's model and tool call totals."""
        import asyncio as _asyncio

        from motet.core.audit import totals
        from motet.core.audit.ingest import ingest_metrics_lines
        from motet.core.distributed.redis_manager import get_sync_redis_client

        def _lines() -> str:
            client = get_sync_redis_client("audit_metrics")
            return ingest_metrics_lines(client) + totals.metrics_lines(client)

        try:
            return await _asyncio.to_thread(_lines)
        except Exception as exc:
            logger.warning("ingest_metrics_unavailable", error=str(exc), error_type=type(exc).__name__)
            return ""

    async def _alarm_metrics() -> str:
        """The alarm counters (``motet_alarm_total{alarm,label}``): conditions that lost data or stood a guard down."""
        import asyncio as _asyncio

        from motet.core.distributed.alarms import metrics_lines, read_alarms

        try:
            return metrics_lines(await _asyncio.to_thread(read_alarms))
        except Exception as exc:
            logger.warning("alarm_metrics_unavailable", error=str(exc), error_type=type(exc).__name__)
            return ""

    async def _platform_metrics() -> str:
        """The platform members' freshest heartbeat age, live count, members missing commands and lane load, for alarms."""
        import asyncio as _asyncio

        from motet.core.workers.platform_member import platform_status

        try:
            status = await _asyncio.to_thread(platform_status)
        except Exception as exc:
            logger.warning("platform_metrics_unavailable", error=str(exc), error_type=type(exc).__name__)
            return ""
        age = status.get("heartbeat_age_seconds")
        lines = [
            "# HELP motet_platform_heartbeat_age_seconds Seconds since the freshest platform member heartbeat (-1: none).",
            "# TYPE motet_platform_heartbeat_age_seconds gauge",
            f"motet_platform_heartbeat_age_seconds {-1 if age is None else age}",
            "# HELP motet_platform_members_live Platform members whose heartbeat is fresh.",
            "# TYPE motet_platform_members_live gauge",
            f"motet_platform_members_live {int(status.get('members_live') or 0)}",
            "# HELP motet_platform_members_missing_commands Live platform members missing a platform command.",
            "# TYPE motet_platform_members_missing_commands gauge",
            f"motet_platform_members_missing_commands {int(status.get('members_missing_commands') or 0)}",
        ]
        members = status.get("members") or []
        if members:
            lines += ["# HELP motet_platform_lane_inflight Commands running in a platform lane, per member.",
                      "# TYPE motet_platform_lane_inflight gauge"]
            for member in members:
                for lane, row in (member.get("lanes") or {}).items():
                    lines.append(f'motet_platform_lane_inflight{{lane="{lane}",worker_id="{member.get("worker_id", "")}"}} '
                                 f'{int(row.get("inflight") or 0)}')
        return "\n".join(lines) + "\n"

    @app.get("/health/vector", include_in_schema=False)
    async def health_vector():
        vec = getattr(stack, "vector", None)
        if not vec:
            return JSONResponse({"enabled": False, "healthy": False})
        backend = "valkey"
        details: dict[str, Any] = {}
        import time as _t
        start = _t.time()
        try:
            healthy = True
            await asyncio.wait_for(
                asyncio.to_thread(vec.ping),
                timeout=2.0,
            )
            if hasattr(vec, "_index_name"):
                details["index"] = vec._index_name  # type: ignore[attr-defined]
        except Exception as exc:
            logger.warning("health_vector_ping_failed", error=str(exc), error_type=type(exc).__name__)
            return JSONResponse({"enabled": True, "healthy": False, "error": str(exc)})
        latency = (_t.time() - start)
        return JSONResponse({"enabled": True, "healthy": healthy, "backend": backend, "latency_ms": int(latency * 1000), **details})

    # Simple event stream for plan/step/end (debug only)
    # Session list/inspect/clear


    # Outermost, so it is added last: what a deploy waits for before it stops this process.
    from .api.shared.open_requests import OpenRequests

    app.add_middleware(OpenRequests)
    return app


# Instantiate module-level app for convenience
app = create_app()


__all__ = ["create_app", "app"]


