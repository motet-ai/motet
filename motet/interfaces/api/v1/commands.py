"""
Motet - Commands API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    REST API for inspecting and invoking registered distributed commands.

    Provides:
    - GET  /api/v1/commands            — list all registered command types
    - GET  /api/v1/commands/{type}     — inspect a specific command (schema, metadata),
      core or bundle
    - POST /api/v1/commands/{type}/execute — run a command as the caller and return its result

Dependencies:
    - fastapi: Web framework
    - motet.core.commands.command_type_registry: Command introspection
    - motet.core.workers: global_invoker for command execution
    - interfaces.api.shared.auth: Principal authentication
    - motet.core.bundles.bundle_catalog: bundle catalog (command names and descriptors)
    - motet.core.commands.api_exposure: which core commands a member may run here
    - interfaces.api.shared.task_start: starting without waiting, or as a stream

Usage:
    from motet.interfaces.api.v1.commands import router
    app.include_router(router)

Notes:
    - The execute endpoint answers when the command finishes, or at once
      with ``wait: false`` (202: task id, stream and result URLs) or
      ``Accept: text/event-stream`` (the task's stream; ``shared.task_start``).
      Leaving the stream does not cancel the command.
    - Who runs a core command here is ``api_exposure``: a member runs the
      member commands, a platform admin any; a platform command or a
      runtime step is 403 for anyone else, and so is a core command not yet
      classified. Detail rows carry ``api_access`` (member, platform,
      runtime). A bundle command is decided by its targeting.
    - Command schema is derived from the data_class Pydantic model (if registered).
    - List/detail payloads include ``description`` from CommandRegistration
      (discovery/help prose) when present. Catalog-only bundle rows take
      ``description`` and ``data_schema`` from the command's descriptor in
      the catalog's ``hosted_descriptors`` (what the bundle's describe
      reported at publish).
    - Bundle deployment is handled by /api/v1/deploy.
    - GET list accepts optional ``tenant_id`` / ``project_id`` (Manage header
      selector). A request tenant is a name; authorize_manage_app_scope
      enforces permission. Omitted fields mean All Tenants / All projects.
    - GET detail finds what the list shows: the local registry, then the
      bundle catalog rows visible under the same tenant_id / project_id
      selector (bare names resolve when one visible bundle owns them).
      An invisible or unknown type is 404 ``command_not_found``; an
      unreadable catalog is 503 ``unavailable``.
    - Bundle execute resolves a type missing from the local registry in the
      bundle catalog; a catalog that cannot be read there is 503
      ``unavailable``, never 404 "not found".
    - Bundle execute checks the command's targeting before dispatch; a
      catalog that cannot be read for that check is 503 ``unavailable``,
      never "untargeted".
    - Bundle execute sends the command by its namespaced type; the router
      takes it to the bundle's seat (``bundle:<id>``).
    - Execute allocates a conversation_id (``api-exec-<uuid>``) when the client
      omits one, so cost tracking and child workflow steps stay correlated.
    - A command that raised answers with its own error: ``code``
      ``command_failed``, ``error_type`` and ``detail`` ``"<Type>: <message>"``
      (422 for ValueError / ValidationError / TypeError / KeyError, else 500),
      plus the usual ``command_type`` / ``task_id`` / ``result``. A dispatch
      that returned no result answers 503 / 504 with a code and retry hint,
      or 404 ``command_not_found`` when the worker has no such command type.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, Dict, List, Optional

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..shared.auth import get_current_principal, is_platform_admin
from ..shared.errors import public_http_error, raise_for_dispatch_failure
from ....core.commands.public_errors import (
    PublicErrorCode,
    command_failed_error,
    envelope_error,
    public_error,
)
from ..shared.scope import (
    ManageAppScope,
    authorize_manage_app_scope,
    get_manage_app_scope,
    targeting_allows_scope,
)
from ....core.types import Principal

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/commands", tags=["commands"])


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------


class ExecuteCommandRequest(BaseModel):
    """Request body for POST /api/v1/commands/{command_type}/execute."""

    data: Dict[str, Any] = Field(
        default_factory=dict,
        description="Command data payload matching the command's data_class schema",
        json_schema_extra={"example": {"query": "What is the weather?"}},
    )
    conversation_id: Optional[str] = Field(
        None,
        description=(
            "Conversation ID to associate with the execution. "
            "When omitted or empty, the API allocates ``api-exec-<uuid>`` so "
            "cost events and child commands share a correlation id."
        ),
        json_schema_extra={"example": "conv-abc123"},
    )
    timeout_seconds: int = Field(
        default=60,
        description="Execution timeout in seconds",
        json_schema_extra={"example": 60},
    )
    wait: bool = Field(
        default=True,
        description=(
            "True (default): answer with the result when the command finishes. False: answer 202 at once with "
            "the task id, its stream URL and its result URL; the command runs on. A request with "
            "Accept: text/event-stream gets the task's stream instead, whatever this says."
        ),
        json_schema_extra={"example": False},
    )


from ..shared.task_start import start_without_waiting, wants_event_stream  # noqa: E402


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------


def _resolve_execute_conversation_id(req: ExecuteCommandRequest) -> str:
    """Use the client conversation_id when present; otherwise allocate one."""
    cid = (req.conversation_id or "").strip()
    if cid:
        return cid
    allocated = f"api-exec-{uuid.uuid4()}"
    logger.info(
        "execute_conversation_id_allocated",
        conversation_id=allocated,
    )
    return allocated


def _registration_to_dict(reg: Any) -> Dict[str, Any]:
    """Convert a CommandRegistration to a JSON-serialisable dict."""
    schema: Optional[Dict[str, Any]] = None
    if reg.data_class is not None:
        try:
            schema = reg.data_class.model_json_schema()
        except Exception:
            schema = None

    from ....core.commands.api_exposure import api_access

    description = str(getattr(reg, "description", "") or "").strip()
    command_type = str(reg.command_type)
    return {
        "command_type": command_type,
        # Who runs it through the execute route: member, platform or runtime (core commands);
        # a bundle's command is its targeting's to decide.
        "api_access": api_access(command_type) or ("member" if not command_type.startswith("core.") else "platform"),
        "implementation_type": (
            reg.implementation_type.value
            if hasattr(reg.implementation_type, "value")
            else str(reg.implementation_type)
        ),
        "version": reg.version,
        "bundle_id": reg.bundle_id,
        "description": description or None,
        "metadata": reg.metadata or {},
        "data_schema": schema,
    }


# ---------------------------------------------------------------------------
# Request-time targeting (ADR-0071 §5)
# ---------------------------------------------------------------------------


def _targeting_allows_context(
    targeting: Optional[Dict[str, Any]],
    project_id: Optional[str],
    tenant_id: Optional[str],
) -> bool:
    """Whether bundle targeting allows the request's tenant and project (empty targeting is global)."""
    from motet.core.bundles.registry_views import targeting_allows

    return targeting_allows(targeting, tenant_id=tenant_id, project_id=project_id)


def _get_targeting_for_command(
    command_type: str,
    redis_client: Any,
    command_type_registry: Any,
) -> Optional[Dict[str, Any]]:
    """
    Return targeting dict for a command (from local registry metadata or bundle catalog).

    An unreadable catalog raises 503 ``unavailable``: it is never read as
    "untargeted", which would let a targeted bundle command run anywhere.
    """
    reg = command_type_registry.get(command_type)
    if reg and (reg.metadata or {}).get("targeting") is not None:
        return reg.metadata.get("targeting")
    from motet.core.bundles.bundle_catalog import _list_all_catalogs
    try:
        catalogs = _list_all_catalogs(redis_client)
    except Exception as e:
        logger.error("command_targeting_catalog_unreadable", command_type=command_type, error=str(e),
                     error_type=type(e).__name__, exc_info=True)
        raise public_http_error(public_error(PublicErrorCode.UNAVAILABLE)) from e
    for catalog in catalogs.values():
        if command_type in catalog.get("commands", []):
            return catalog.get("targeting") or None
    return None


# ---------------------------------------------------------------------------
# Bundle catalog helpers
# ---------------------------------------------------------------------------


def _find_in_catalogs(redis_client: Any, command_type: str) -> Optional[str]:
    """
    Search bundle catalogs (bundle:catalog:*) for command_type.

    Tries exact match first (user passed the namespaced form, e.g. 'hello-world.hello_world').
    Falls back to suffix match so bare names (e.g. 'hello_world') still resolve when
    exactly one bundle owns that command name.

    Returns the resolved namespaced command type, or None if not found. A
    catalog read error raises (the caller answers 503), never "not found".
    """
    from motet.core.bundles.bundle_catalog import _list_all_catalogs

    catalogs = _list_all_catalogs(redis_client)

    # Exact match
    for catalog in catalogs.values():
        if command_type in catalog.get("commands", []):
            return command_type

    # Suffix match — bare name lookup
    matches = [
        ct
        for catalog in catalogs.values()
        for ct in catalog.get("commands", [])
        if ct == command_type or ct.endswith(f".{command_type}")
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        logger.warning(
            "bundle_command_ambiguous",
            command_type=command_type,
            matches=matches,
        )
        return matches[0]  # prefer first alphabetically (already sorted in catalog)
    return None


def _get_bundle_catalog_commands(
    redis_client: Any,
    project_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    scope: Optional[ManageAppScope] = None,
) -> List[Dict[str, Any]]:
    """
    Return a list of command-info dicts for all bundle-contributed commands,
    sourced from bundle:catalog:* keys in Redis.
    If ``scope`` is provided, targeting uses the Manage selector (omitted
    fields do not constrain that axis). Otherwise project_id/tenant_id apply
    the strict execute-time filter.
    """
    from motet.core.bundles.bundle_catalog import _list_all_catalogs

    catalogs = _list_all_catalogs(redis_client)
    items = []
    for bundle_id, catalog in sorted(catalogs.items()):
        targeting = catalog.get("targeting") or {}
        if scope is not None:
            if not targeting_allows_scope(targeting if isinstance(targeting, dict) else {}, scope):
                continue
        elif not _targeting_allows_context(targeting, project_id, tenant_id):
            continue
        for ct in catalog.get("commands", []):
            items.append(_catalog_command_row(bundle_id, catalog, ct))
    return items


def _catalog_command_row(bundle_id: str, catalog: Dict[str, Any], command_type: str) -> Dict[str, Any]:
    """The list/describe row for one bundle command from its catalog's descriptor (``hosted_descriptors``)."""
    from motet.core.bundles.hosting import HOSTED_DESCRIPTORS_KEY

    descriptor = next((d for d in catalog.get(HOSTED_DESCRIPTORS_KEY) or []
                       if isinstance(d, dict) and d.get("kind") == "command" and d.get("name") == command_type), {})
    raw_desc = descriptor.get("description")
    description = raw_desc.strip() if isinstance(raw_desc, str) and raw_desc.strip() else None
    raw_schema = descriptor.get("schema")
    return {
        "command_type": command_type,
        "implementation_type": "BUNDLE",
        "version": catalog.get("bundle_version", ""),
        "bundle_id": bundle_id,
        "description": description,
        "metadata": {
            "bundle_id": bundle_id,
            "source": "bundle_catalog",
            "targeting": catalog.get("targeting") or {},
        },
        "data_schema": raw_schema if isinstance(raw_schema, dict) else None,
    }


def _describe_bundle_command(
    redis_client: Any,
    command_type: str,
    scope: ManageAppScope,
) -> Optional[Dict[str, Any]]:
    """The catalog row for ``command_type`` visible under ``scope``, or None.

    Same rows ``GET /api/v1/commands`` lists. The namespaced form matches
    exactly; a bare name resolves when one visible bundle owns it, as
    execute resolves it.
    """
    rows = _get_bundle_catalog_commands(redis_client, scope=scope)
    for row in rows:
        if row["command_type"] == command_type:
            return row
    matches = [row for row in rows if row["command_type"].endswith(f".{command_type}")]
    if len(matches) > 1:
        logger.warning(
            "bundle_command_ambiguous",
            command_type=command_type,
            matches=[row["command_type"] for row in matches],
        )
    return matches[0] if matches else None


def _execute_response(command_type: str, task_id: str, conversation_id: str, result: Any) -> JSONResponse:
    """200 with the result, or the command's own error (type and message) with its status."""
    body: Dict[str, Any] = {
        "command_type": command_type,
        "task_id": task_id,
        "conversation_id": conversation_id,
        "result": result,
    }
    failed = envelope_error(result)
    if failed is None:
        return JSONResponse(body)
    error = command_failed_error(*failed)
    logger.info("execute_command_raised", command_type=command_type, task_id=task_id,
                error_type=error.error_type, error=error.message)
    return JSONResponse({**error.http_body(), **body}, status_code=error.http_status,
                        headers=error.http_headers() or None)


async def _dispatch_bundle_command(
    resolved_command_type: str,
    req: "ExecuteCommandRequest",
    principal: "Principal",
    global_invoker: Any,
    request: Optional[Request] = None,
) -> Any:
    """
    Dispatch a bundle command by its namespaced type to workers via global_invoker.

    The command is registered on workers under its namespaced type (e.g.
    'hello-world.hello_world'). We build a minimal DistributedCommand subclass
    whose get_command_type() returns that type so Taskiq routing and worker
    registry lookup both use the correct namespaced key.

    The router sends it to the bundle's seat (``bundle:<id>``), so it
    carries no capabilities of its own.
    """
    from motet.core.commands.distributed import DistributedCommand
    from motet.core.commands.base_command_data import BaseCommandData
    # EventPriority.NORMAL = 5 (avoid circular import via motet.core.events)
    _EVENT_PRIORITY_NORMAL = 5

    task_id = str(uuid.uuid4())
    conversation_id = _resolve_execute_conversation_id(req)

    class _RawData(BaseCommandData):
        model_config = {"extra": "allow"}

    # Capture the resolved type in a closure-safe way
    _resolved_type = resolved_command_type
    _timeout = req.timeout_seconds

    class _BundleDispatch(DistributedCommand):
        """Transient command class for dispatching a bundle command from the API tier."""

        @classmethod
        def _get_data_class(cls):
            return _RawData

        def get_command_type(self) -> str:
            return _resolved_type

        def _get_default_timeout(self) -> int:
            return _timeout

        def _get_default_priority(self) -> int:
            return _EVENT_PRIORITY_NORMAL

        def _do_execute(self, worker_context: Dict[str, Any]) -> Dict[str, Any]:
            # Never runs in the API process — executes on the worker
            raise NotImplementedError

    try:
        data_instance = _RawData.model_validate(req.data)
    except Exception as ve:
        raise HTTPException(status_code=422, detail=f"Invalid data payload: {ve}")

    command = _BundleDispatch(
        task_id=task_id,
        conversation_id=conversation_id,
        tenant_id=getattr(principal, "tenant_id", "") or "",
        principal_id=getattr(principal, "id", "") or "",
        data=data_instance,
    )
    if request is not None and (not req.wait or wants_event_stream(request)):
        return await start_without_waiting(command, global_invoker, request, stream=wants_event_stream(request))

    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(global_invoker.execute_command, command),
            timeout=float(req.timeout_seconds),
        )
    except asyncio.TimeoutError:
        try:
            from motet.core.distributed.task_control import request_task_cancel

            request_task_cancel(
                task_id,
                reason=f"API timeout after {req.timeout_seconds}s",
                principal_id=getattr(principal, "id", None),
                source="api_timeout",
                tenant_id=getattr(principal, "tenant_id", None),
            )
        except Exception as cancel_err:
            logger.warning(
                "bundle_command_timeout_cancel_failed",
                task_id=task_id,
                error=str(cancel_err),
            )
        raise HTTPException(
            status_code=408,
            detail=f"Bundle command '{resolved_command_type}' timed out after {req.timeout_seconds}s",
        )
    except Exception as e:
        raise_for_dispatch_failure(e, operation="execute_command", default=PublicErrorCode.INTERNAL_ERROR,
                                   command_type=resolved_command_type, task_id=task_id)

    return _execute_response(resolved_command_type, task_id, conversation_id, result)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get(
    "",
    summary="List registered command types",
    description=(
        "Returns command types registered in this process plus bundle catalog "
        "rows visible under the optional tenant_id / project_id selector. "
        "Omitted selector fields mean All Tenants / All projects. A foreign "
        "tenant requires global tenant access."
    ),
    responses={
        200: {"description": "List of registered command types"},
        401: {"description": "Unauthorized"},
        403: {"description": "Foreign tenant_id or project_id without global scope"},
    },
)
async def list_commands(
    implementation_type: Optional[str] = Query(
        None,
        description="Filter by implementation type: CLASS_BASED, DECORATOR_BASED, or BUNDLE",
        json_schema_extra={"example": "DECORATOR_BASED"},
    ),
    bundle_id: Optional[str] = Query(None, description="Filter by bundle_id (manifest name)"),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """
    List all command types registered in the command type registry.

    Includes both core commands (registered in this process) and bundle-contributed
    commands sourced from the bundle content catalog in Redis.

    Useful for discovering available commands, verifying bundle deployments
    loaded the expected command types, and generating test payloads.
    """
    try:
        from motet.core.commands.command_type_registry import (
            command_type_registry,
            CommandImplementationType,
        )

        filter_type: Optional[CommandImplementationType] = None
        want_bundle_only = False
        if implementation_type:
            if implementation_type.upper() == "BUNDLE":
                want_bundle_only = True
            else:
                try:
                    filter_type = CommandImplementationType[implementation_type.upper()]
                except KeyError:
                    raise HTTPException(
                        status_code=422,
                        detail=f"Unknown implementation_type '{implementation_type}'. Use CLASS_BASED, DECORATOR_BASED, or BUNDLE.",
                    )

        authorized = authorize_manage_app_scope(principal, scope)
        commands: List[Dict[str, Any]] = []

        if not want_bundle_only:
            types = command_type_registry.get_command_types(filter_type=filter_type, bundle_id=bundle_id)
            for ct in sorted(types):
                reg = command_type_registry.get(ct)
                if reg:
                    targeting = (reg.metadata or {}).get("targeting")
                    if not targeting_allows_scope(
                        targeting if isinstance(targeting, dict) else {},
                        authorized,
                    ):
                        continue
                    commands.append(_registration_to_dict(reg))
                else:
                    commands.append({"command_type": ct})

        # Merge bundle-contributed commands from the content catalog (request-time filter applied)
        if filter_type is None or want_bundle_only:
            try:
                from ....core.distributed.redis_manager import get_sync_redis_client
                redis_client = get_sync_redis_client()
                bundle_commands = _get_bundle_catalog_commands(
                    redis_client, scope=authorized
                )
                if bundle_id:
                    bundle_commands = [c for c in bundle_commands if c.get("bundle_id") == bundle_id]
                # Deduplicate: skip catalog entries for types already in local registry
                local_types = {c["command_type"] for c in commands}
                for bc in bundle_commands:
                    if bc["command_type"] not in local_types:
                        commands.append(bc)
            except Exception as catalog_err:
                logger.warning("list_commands_catalog_fetch_failed", error=str(catalog_err))

        return JSONResponse({"commands": commands, "total": len(commands)})

    except HTTPException:
        raise
    except Exception as e:
        logger.error("list_commands_failed", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to list commands: {e}")


@router.get(
    "/{command_type}",
    summary="Get command details",
    description=(
        "Returns full metadata and data schema for a command type: one registered in this "
        "process, or a bundle command from the bundle catalog. Finds every command "
        "GET /api/v1/commands lists under the same tenant_id / project_id selector, and a "
        "bundle command's bare name when one visible bundle owns it. "
        "The data_schema field is the JSON Schema of the command's data and can be used "
        "to construct a valid execute payload (null when a bundle command's schema is not known yet)."
    ),
    responses={
        200: {"description": "Command registration details"},
        401: {"description": "Unauthorized"},
        403: {"description": "Foreign tenant_id or project_id without global scope"},
        404: {"description": "No command of that type is visible to the caller (code command_not_found)"},
        503: {"description": "The bundle catalog could not be read (code unavailable); retry after Retry-After seconds"},
    },
)
async def get_command(
    command_type: str,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """
    Inspect a specific command type — metadata, version, and data schema.

    Looks in this process's command registry first, then in the bundle
    catalogs, with the same tenant scoping as the list: a caller sees the
    commands of bundles installed for its tenant and shared installs; a
    platform admin sees every tenant's unless ``tenant_id`` narrows it.
    The `data_schema` JSON Schema field shows the exact payload shape expected
    by POST /api/v1/commands/{command_type}/execute.
    """
    from motet.core.commands.command_type_registry import command_type_registry
    from ....core.distributed.redis_manager import get_sync_redis_client

    authorized = authorize_manage_app_scope(principal, scope)
    not_found = public_http_error(
        public_error(PublicErrorCode.COMMAND_NOT_FOUND, message=f"Command type '{command_type}' not found.")
    )

    reg = command_type_registry.get(command_type)
    if reg:
        targeting = (reg.metadata or {}).get("targeting")
        if not targeting_allows_scope(targeting if isinstance(targeting, dict) else {}, authorized):
            raise not_found
        return JSONResponse(_registration_to_dict(reg))

    try:
        row = _describe_bundle_command(get_sync_redis_client(), command_type, authorized)
    except Exception as e:
        logger.error("get_command_catalog_failed", command_type=command_type, error=str(e), exc_info=True)
        raise public_http_error(public_error(PublicErrorCode.UNAVAILABLE)) from e
    if row is None:
        raise not_found
    return JSONResponse(row)


@router.post(
    "/{command_type}/execute",
    summary="Execute a command",
    description=(
        "Run a command by type as the caller. By default it answers with the result when the command finishes; "
        "with wait: false it answers 202 at once with the task id and its stream and result URLs; with "
        "Accept: text/event-stream it answers with the task's stream (task_created, the command's frames, end). "
        "A member runs the model, tool, memory, conversation, artifact, agent and workflow commands "
        "and the commands of bundles installed for its organization; platform commands (seats, tenants, "
        "schedules, bundle deployment) and the runtime's own steps need the platform role here "
        "(the command's `api_access` on GET /api/v1/commands/{command_type})."
    ),
    responses={
        200: {"description": "Command result; with Accept: text/event-stream, the task's stream (task_created first, end last)",
              "content": {"text/event-stream": {}}},
        202: {"description": "wait: false — started; task_id, command_id, stream_url and result_url"},
        401: {"description": "Unauthorized"},
        403: {"description": "The command is not open to the caller here (platform command, runtime step, or not available in this project/tenant)"},
        404: {"description": "Command type not found"},
        408: {"description": "Execution timed out"},
        422: {"description": "Invalid data payload, or the command raised a ValueError / ValidationError (code command_failed)"},
        500: {"description": "The command raised (code command_failed, with error_type and its message)"},
        503: {"description": "No worker can run it now (tenant waking, no worker, recovering), or the bundle catalog "
                             "cannot be read (code unavailable); retry after Retry-After seconds"},
        504: {"description": "The command timed out on its worker"},
    },
)
async def execute_command(
    command_type: str,
    req: ExecuteCommandRequest,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> Any:
    """
    Execute a command and return its result synchronously.

    Use GET /api/v1/commands/{command_type} first to retrieve the `data_schema`
    so you know the exact shape of the `data` payload.

    Bundle commands (loaded on workers via POST /api/v1/deploy) are resolved via
    the bundle content catalog in Redis. The catalog maps the
    namespaced command type (e.g. 'hello-world.hello_world') to its bundle and
    the bare name also resolves when exactly one bundle owns it.
    """
    try:
        from motet.core.commands.command_type_registry import command_type_registry
        from ....core.workers import global_invoker
        from ....core.distributed.redis_manager import get_sync_redis_client

        project_id = getattr(principal, "project_id", None) or ""
        tenant_id = getattr(principal, "tenant_id", None) or ""

        reg = command_type_registry.get(command_type)
        if not reg:
            # Fall back to bundle catalog lookup — the command may be registered
            # on workers but not in this API process's local registry.
            # An unreadable catalog is 503 `unavailable`, never 404 for an outage.
            try:
                redis_client = get_sync_redis_client()
                resolved_type = _find_in_catalogs(redis_client, command_type)
            except Exception as e:
                logger.error("command_catalog_unreadable", command_type=command_type, error=str(e),
                             error_type=type(e).__name__, exc_info=True)
                raise public_http_error(public_error(PublicErrorCode.UNAVAILABLE)) from e

            if not resolved_type:
                raise HTTPException(
                    status_code=404,
                    detail=(
                        f"Command type '{command_type}' not found in local registry or bundle catalog. "
                        "If this is a bundle command, use the namespaced form (e.g. 'bundle-id.command_name') "
                        "or deploy the bundle first."
                    ),
                )
            # Dispatch guard: check targeting allows this context (ADR-0071 §5)
            redis_client = get_sync_redis_client()
            targeting = _get_targeting_for_command(resolved_type, redis_client, command_type_registry)
            if not _targeting_allows_context(targeting, project_id, tenant_id):
                raise HTTPException(
                    status_code=403,
                    detail="Command not available in this project/tenant context.",
                )
            return await _dispatch_bundle_command(resolved_type, req, principal, global_invoker, request)

        # Who may run it here: members run the member commands, a platform admin any.
        from ....core.commands.api_exposure import execute_refusal

        refusal = execute_refusal(reg.command_type, platform_admin=is_platform_admin(principal))
        if refusal:
            logger.warning("execute_command_refused", command_type=reg.command_type,
                           principal_id=getattr(principal, "id", ""), tenant_id=tenant_id)
            raise HTTPException(status_code=403, detail=refusal)

        # Dispatch guard for locally registered command (ADR-0071 §5)
        targeting = (reg.metadata or {}).get("targeting")
        if not _targeting_allows_context(targeting, project_id, tenant_id):
            raise HTTPException(
                status_code=403,
                detail="Command not available in this project/tenant context.",
            )

        data_instance: Any
        if reg.data_class is not None:
            try:
                data_instance = reg.data_class.model_validate(req.data)
            except Exception as ve:
                raise HTTPException(status_code=422, detail=f"Invalid data payload: {ve}")
        else:
            data_instance = req.data

        task_id = str(uuid.uuid4())
        conversation_id = _resolve_execute_conversation_id(req)
        tenant_id = getattr(principal, "tenant_id", "") or ""
        principal_id = getattr(principal, "id", "") or ""

        impl = reg.implementation
        try:
            command = impl(
                task_id=task_id,
                conversation_id=conversation_id,
                tenant_id=tenant_id,
                principal_id=principal_id,
                data=data_instance,
            )
        except TypeError:
            try:
                command = impl(task_id=task_id, conversation_id=conversation_id, data=data_instance)
            except Exception as ce:
                raise HTTPException(status_code=500, detail=f"Failed to construct command: {ce}")

        if not req.wait or wants_event_stream(request):
            return await start_without_waiting(command, global_invoker, request, stream=wants_event_stream(request))

        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(global_invoker.execute_command, command),
                timeout=float(req.timeout_seconds),
            )
        except asyncio.TimeoutError:
            try:
                from motet.core.distributed.task_control import request_task_cancel

                request_task_cancel(
                    task_id,
                    reason=f"API timeout after {req.timeout_seconds}s",
                    principal_id=principal_id,
                    source="api_timeout",
                    tenant_id=tenant_id,
                )
            except Exception as cancel_err:
                logger.warning(
                    "command_timeout_cancel_failed",
                    task_id=task_id,
                    error=str(cancel_err),
                )
            raise HTTPException(
                status_code=408,
                detail=f"Command '{command_type}' timed out after {req.timeout_seconds}s",
            )
        except Exception as e:
            raise_for_dispatch_failure(e, operation="execute_command", default=PublicErrorCode.INTERNAL_ERROR,
                                       command_type=command_type, task_id=task_id)

        return _execute_response(command_type, task_id, conversation_id, result)

    except HTTPException:
        raise
    except Exception as e:
        logger.error("execute_command_failed", command_type=command_type, error=str(e), exc_info=True)
        raise_for_dispatch_failure(e, operation="execute_command", default=PublicErrorCode.INTERNAL_ERROR,
                                   command_type=command_type)
