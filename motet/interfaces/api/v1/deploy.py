"""
Motet - Bundle Deploy API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    REST API for bundle-based deployment. Replaces the single-command
    hot-deploy surface with a unified /api/v1/deploy endpoint family that covers
    the full bundle lifecycle: deploy, validate (SSE), status poll, propagate,
    rollback, undeploy, and deployment conversation history.

    All mutating operations invoke distributed commands routed to the dedicated
    platform worker (the platform component) via global_invoker. The API
    itself never dials individual workers directly.

    Deployment conversation_id (prefix 'deploy:<uuid>') is created here for
    interactive callers and passed as the command execution context so the
    framework propagates it automatically to all child commands.

Dependencies:
    - fastapi: Web framework
    - motet.core.bundles.deploy: the deploy commands
    - motet.core.bundles.deploy_models: Deploy command data models
    - motet.core.bundles.bundle_registry_ops: installs, install entries and history
    - motet.core.bundles.bundle_catalog: catalogs and worker state
    - motet.core.workers: global_invoker for distributed command dispatch
    - interfaces.api.shared.auth: Principal authentication
    - redis: Task stream polling for SSE (validate endpoint)

Usage:
    from motet.interfaces.api.v1.deploy import router
    app.include_router(router)

Notes:
    - POST /api/v1/deploy             — deploy bundle (202 + deploy_job_id); this,
      upload, hot deploy and skills import answer ``missing_dependencies``
      (by tenant: the names the version depends on that it does not run,
      since a publish installs without the dependency check)
    - GET  /api/v1/deploy             — list deployed bundles (tenant/project
      visibility from the principal; foreign filter 403 unless global scope).
      Each catalog carries ``permissions`` (the manifest's declared reach),
      ``secrets`` (the values an admin sets on it; ``needs_setup`` and
      ``missing_secrets`` on the entry say whether the tenant has set them)
      and ``depends_on`` with ``depends_on_versions`` (the version of each
      dependency its publisher held at publish, None when not recorded), as
      does GET /packages per version and /status.
      A skills bundle's also carries ``network`` (``mode``, ``hosts``,
      ``text``): what its skills may reach for that tenant, and
      ``workspace`` (``size_class``, ``text``): the workspace its skills run in.
      A tools bundle that declares the hosts its code reaches carries
      ``network`` too, with ``subject`` ``code`` (a skills bundle's says
      ``skills``).
      A tools bundle's carries ``runtime`` (``python3.14``): the runtime its
      bundle process runs on, with ``sdk_version`` and ``interface_version``:
      the SDK and bundle interface version that process speaks, as publish
      recorded them; each is None for a bundle without code or a version
      that did not record it.
      Each install, here and in /status, has ``state`` (installed,
      starting, failed) and ``state_error``; ``worker_state`` (the workers
      that hold it) is filled for a platform admin only
    - GET  /api/v1/deploy/{id}/status — poll deploy job status
    - POST /api/v1/deploy/validate    — validate-only SSE stream (git; lint events);
      a stream entry that does not decrypt ends it with ``lint_complete``
      ``passed: false``, ``code: record_unreadable``
    - POST /api/v1/deploy/hot        — dev-only hot deploy from shared local path
    - POST /api/v1/deploy/validate-upload — validate-only SSE stream (uploaded zip)
    - POST /api/v1/deploy/skills-import/preview — Agent Skills folders from a git
      repository or a zip archive as a skills bundle: the preview, lint
      findings and ``source_digest``, nothing stored
    - POST /api/v1/deploy/skills-import — publish what a preview showed (the
      same ``source_digest``), as an upload publishes
    - GET  /api/v1/deploy/packages    — the packages a tenant may install, from every publisher
    - GET  /api/v1/deploy/namespaces  — the namespaces a tenant's installed bundles use
    - GET  /api/v1/deploy/{id}/package — a seat fetches its tenant's package
      (404 when there is none; 500 ``record_unreadable`` when it is stored
      but does not decrypt, so the seat fails instead of trying another owner;
      ``bundle_registry.served_package`` reads the record every time and keeps
      the checked bytes in memory for a while)
    - POST /api/v1/deploy/{id}/install — install a publisher's version for a tenant, with its seats' size
      class and count when given
    - GET/PUT /api/v1/deploy/{id}/seats — the size class and seat count a package runs on for the
      organization, within the version's minimum and the plan's caps
    - POST /api/v1/deploy/{id}/withdraw — the platform withdraws a package version
    - GET/PUT /api/v1/deploy/{id}/schedules — an app package's declared schedules for the organization:
      its project and overrides (timing, paused)
    - POST /api/v1/deploy/{id}/propagate — retry failed/skipped workers
    - POST /api/v1/deploy/{id}/rollback  — re-deploy a prior bundle_version
    - DELETE /api/v1/deploy/{id}      — undeploy bundle
    - GET  /api/v1/deploy/{id}/history — deploy history for a bundle, with the names of the people it names
    - POST /api/v1/deploy and /upload answer 202 only for a publish that
      named its bundle (``_publish_outcome``): a refusal the deploy command
      raised itself (``BundleDeployError``) is 422 with the reason, any other
      failure or an answer naming no bundle is 500 with the reason.
    - Who may deploy is checked here (``_deploy_scope``); which registry a
      publish writes into is ``_publisher_scope``: a tenant's admin its own,
      the platform's any. Withdrawal is the platform's alone.
    - A git deploy or validate a tenant's admin or service account asks for
      carries ``caller_tenant``: its repository URL must be a public https
      address (checked here first for a 422, and again by the command, which
      pins the addresses for git), and ``repo_creds_path`` is read from that
      tenant's own vault (``_caller_tenant_for_repo``, ``bundle_git``).
    - A platform admin's deploy that names a tenant (scope, targeting or
      publisher) is noted for that tenant's audit record
      (``note_platform_action``).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any, Dict, List, Optional

import structlog
import base64 as b64_module

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from ..shared.auth import (
    get_current_principal,
    get_seat_lease_principal,
    is_platform_admin,
    is_tenant_admin,
    lease_bundle_id,
    require_tenant_access,
)
from ..shared.errors import public_http_error
from ..shared.platform_actions import ALL_TENANTS, note_platform_action
from motet.core.commands.public_errors import PublicErrorCode, public_error
from motet.core.security.record_errors import RecordUnreadable
from ....core.types import Principal
from motet.core.utils.redis_decode import stream_field_text
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/deploy", tags=["deploy"])

# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------


class BundleTargetingRequest(BaseModel):
    """Targeting selector for a deploy request; an unknown selector is refused (422), never ignored."""

    model_config = ConfigDict(extra="forbid")

    worker_ids: List[str] = Field(default_factory=list, description="Specific worker IDs to target", json_schema_extra={"example": []})
    project_ids: List[str] = Field(default_factory=list, description="Restrict bundle visibility to these projects", json_schema_extra={"example": ["sales"]})
    tenant_ids: List[str] = Field(
        default_factory=list,
        description=("The tenants the bundle is installed for; '*' alone for every tenant. A platform admin must name "
                     "one or the other; a tenant's admin publishes for its own tenant and may leave it out"),
        json_schema_extra={"example": ["acme"]},
    )


class DeployRequest(BaseModel):
    """Request body for POST /api/v1/deploy."""

    repo_url: str = Field(..., description="Git repository URL", json_schema_extra={"example": "https://github.com/org/repo"})
    branch: str = Field(..., description="Branch, tag, or commit SHA to deploy", json_schema_extra={"example": "main"})
    path: str = Field(..., description="Path within repo conforming to worker install format", json_schema_extra={"example": "extensions/sales"})
    targeting: Optional[BundleTargetingRequest] = Field(
        None, description="Who the bundle is installed for (tenant_ids; required of a platform admin), and worker and project selectors")
    repo_creds_path: Optional[str] = Field(None, description="Vault credential key for a private repo (`vault://` prefix optional), read from the caller's own vault: the platform's for a platform admin, the tenant's for its admin or service account (a row the tenant shares, or the asker's own); its `token`, `access_token`, `api_key` or `key` field is the token git sends to an https:// repo_url", json_schema_extra={"example": "vault://deploy/github-token"})
    interactive: bool = Field(
        default=False,
        description=(
            "When true the API creates a deployment conversation_id (prefix 'deploy:') and returns it. "
            "The deployer persona activates and emits narration events alongside structured events. "
            "CI/CD callers should leave this false."
        ),
        json_schema_extra={"example": False},
    )
    publisher: Optional[str] = Field(
        None,
        description=(
            "The registry the package is published into. A platform admin names any tenant, or leaves it for "
            "the platform's; a tenant's admin publishes into its own"
        ),
        json_schema_extra={"example": None},
    )
    available_to: List[str] = Field(
        default_factory=list,
        description="Tenants that may install the version besides those it is installed for; '*' opens it to every tenant",
        json_schema_extra={"example": ["globex"]},
    )


class ValidateRequest(BaseModel):
    """Request body for POST /api/v1/deploy/validate."""

    repo_url: str = Field(..., description="Git repository URL")
    branch: str = Field(..., description="Branch, tag, or commit SHA")
    path: str = Field(..., description="Path within repo")
    targeting: Optional[BundleTargetingRequest] = Field(None, description="Worker targeting constraints for deployment")
    repo_creds_path: Optional[str] = Field(None, description="Vault credential key for a private repo (`vault://` prefix optional), read from the caller's own vault: the platform's for a platform admin, the tenant's for its admin or service account (a row the tenant shares, or the asker's own); its `token`, `access_token`, `api_key` or `key` field is the token git sends to an https:// repo_url", json_schema_extra={"example": "vault://deploy/github-token"})
    publisher: Optional[str] = Field(
        None, description="The publisher whose name claim the source is checked against", json_schema_extra={"example": None},
    )


class HotDeployRequest(BaseModel):
    """Request body for POST /api/v1/deploy/hot (dev-only)."""

    bundle_path: str = Field(
        ...,
        description="Shared local path to bundle root as seen by workers",
        json_schema_extra={"example": "/app/motet-sdk/examples/bundles/hello-world"},
    )
    targeting: Optional[BundleTargetingRequest] = Field(
        None, description="Who the bundle is installed for (tenant_ids; required of a platform admin), and worker and project selectors")
    lint: bool = Field(
        default=False,
        description="Run lint before hot reload (default false for speed)",
        json_schema_extra={"example": False},
    )
    publisher: Optional[str] = Field(
        None, description="The registry the hot install is recorded in (see POST /api/v1/deploy)",
        json_schema_extra={"example": None},
    )
    available_to: List[str] = Field(
        default_factory=list,
        description="Tenants that may install the version besides those it is installed for; '*' opens it to every tenant",
        json_schema_extra={"example": []},
    )


class RollbackRequest(BaseModel):
    """Request body for POST /api/v1/deploy/{bundle_id}/rollback."""

    bundle_version: str = Field(..., description="The content version to restore", json_schema_extra={"example": "a1b2c3d4e5f6"})
    publisher: str = Field(
        default="",
        description="The publisher whose package version to restore; empty takes the one the tenant runs",
        json_schema_extra={"example": ""},
    )


class InstallRequest(BaseModel):
    """Request body for POST /api/v1/deploy/{bundle_id}/install."""

    bundle_version: str = Field(
        default="",
        description="The content version to install; empty installs the publisher's newest version offered to the tenant",
        json_schema_extra={"example": ""},
    )
    publisher: str = Field(
        default="",
        description=(
            "The publisher whose package to install; empty takes the one the tenant already runs, else the one "
            "publisher that offers the name to it (two offering it is refused: name one)"
        ),
        json_schema_extra={"example": ""},
    )
    size_class: Optional[str] = Field(
        default=None,
        description=("The size class the package's seats run in, at or above the version's min_size and within the "
                     "plan; kept when omitted, empty for the platform's choice"),
        json_schema_extra={"example": "large"},
    )
    seat_count: Optional[int] = Field(
        default=None, ge=1,
        description="A tools package's seats, up to its max_seats and the plan's most; kept when omitted",
        json_schema_extra={"example": 2},
    )
    with_dependencies: bool = Field(
        default=False,
        description=("Also install, first, the packages its depends_on names that the tenant does not run; without it "
                     "a missing dependency refuses the install (422, naming each and the version it would install)"),
        json_schema_extra={"example": False},
    )


class BundleSeatsRequest(BaseModel):
    """Request body for PUT /api/v1/deploy/{bundle_id}/seats: the organization's whole seat choice for a package."""

    size_class: str = Field(default="", description="The class its seats run in, at or above the version's min_size "
                            "and within the plan; empty for the platform's choice", json_schema_extra={"example": "large"})
    count: Optional[int] = Field(default=None, ge=1, description="A tools package's seats, up to its max_seats and "
                                 "the plan's most; none for one", json_schema_extra={"example": 2})


class WithdrawRequest(BaseModel):
    """Request body for POST /api/v1/deploy/{bundle_id}/withdraw."""

    bundle_version: str = Field(..., description="The content version to withdraw", json_schema_extra={"example": "a1b2c3d4e5f6"})
    publisher: str = Field(
        default="",
        description="The publisher whose registry holds the version; empty for the platform's",
        json_schema_extra={"example": ""},
    )
    reason: str = Field(
        default="",
        description="Why it is withdrawn; recorded with the withdrawal and on each running install",
        json_schema_extra={"example": "GHSA-xxxx in a pinned package"},
    )


# ---------------------------------------------------------------------------
# Helper: who may deploy, and for which tenant
# ---------------------------------------------------------------------------


def _deploy_scope(principal: Principal, tenant_id: Optional[str]) -> Optional[str]:
    """The tenant a deploy action is for, or None for every owner; 403 when the caller may not act.

    A platform admin acts for the tenant named, or for every owner when
    none is. The tenant's admin (``tenant-admin``) or a service account of
    the tenant acts for its own tenant only.
    """
    asked = normalize_tenant_id(tenant_id) or None
    if is_platform_admin(principal):
        note_platform_action(principal, asked)
        return asked
    own = normalize_tenant_id(principal.tenant_id)
    if not own:
        raise HTTPException(status_code=401, detail="Authenticated identity missing tenant")
    service_account = (getattr(principal, "claims", None) or {}).get("type") == "service_account"
    if not (service_account or is_tenant_admin(principal, own)):
        raise HTTPException(
            status_code=403,
            detail=f"Deploying needs 'tenant-admin' of '{own}', the platform role, or a service account",
        )
    if asked and asked != own:
        raise HTTPException(status_code=403, detail=f"A tenant's admin deploys for its own tenant ('{own}') only")
    return own


# In ``targeting.tenant_ids``: every tenant, said out loud.
EVERY_TENANT = "*"


def _scoped_targeting(principal: Principal, targeting: Any, *, publishes: bool = True) -> Any:
    """Who a publish installs for: a tenant's admin publishes for its own tenant, a platform admin says for whom.

    A platform admin's publish that names no tenant is refused (422), so a
    bundle never reaches every tenant by omission; ``*`` alone is every
    tenant, passed on as a targeting that names none. A preview
    (``publishes`` False) installs nothing, so it need not say.
    """
    from motet.core.bundles.deploy_models import BundleTargeting

    scope = _deploy_scope(principal, None)
    asked = [str(t).strip() for t in getattr(targeting, "tenant_ids", None) or [] if str(t).strip()]
    selectors = targeting.model_dump() if targeting is not None else {}
    if scope is None:
        if not asked and not publishes:
            return targeting
        if not asked:
            raise HTTPException(
                status_code=422,
                detail=("Say which organizations the bundle is for: targeting.tenant_ids names them, or is [\"*\"] for "
                        "every organization (motet deploy: --tenant-id acme, or --tenant-id '*')"),
            )
        if EVERY_TENANT in asked:
            if len(asked) > 1:
                raise HTTPException(status_code=422, detail="targeting.tenant_ids is '*' alone or a list of tenants, not both")
            return BundleTargeting(**{**selectors, "tenant_ids": []})
        for named_tenant in asked:
            note_platform_action(principal, named_tenant)
        return targeting

    named = [normalize_tenant_id(t) for t in asked if normalize_tenant_id(t)]
    if named and named != [scope]:
        raise HTTPException(status_code=403, detail=f"A tenant's admin deploys for its own tenant ('{scope}') only")
    return BundleTargeting(**{**selectors, "tenant_ids": [scope]})


def _installed_for(targeting: Any) -> List[str]:
    """The tenants a publish was for, as its answer names them: ``*`` for every tenant."""
    return list(targeting.tenant_ids) or [EVERY_TENANT]


def _publisher_scope(principal: Principal, publisher: Optional[str]) -> str:
    """The registry a publish writes into, or an install reads from: its own for a tenant's admin, any for the platform's.

    A product tenant's admin publishes into its own registry; naming
    another is refused. One of the platform tenant names any publisher
    (a tenant acting as a vendor), or leaves it for the platform's.
    Returns the publisher's tenant id, ``platform`` for the platform's.
    """
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID

    scope = _deploy_scope(principal, None)
    asked = str(publisher or "").strip().lower()
    if scope is None:
        note_platform_action(principal, asked)
        return asked or PLATFORM_TENANT_ID
    if asked and asked != scope:
        raise HTTPException(status_code=403, detail=f"A tenant's admin publishes into its own registry ('{scope}') only")
    return scope


def _require_platform_actor(principal: Principal, action: str) -> None:
    """403 unless the caller is a platform admin: what only the platform does."""
    _deploy_scope(principal, None)
    if not is_platform_admin(principal):
        raise HTTPException(status_code=403, detail=f"{action} is the platform's to do")


async def _caller_tenant_for_repo(principal: Principal, repo_url: str) -> str:
    """The tenant whose admin or service account asks for a git deploy, or "" for a platform admin.

    A tenant's repository URL is checked here first (a public https address,
    ``bundle_git.tenant_repo_rules``), so a refused URL is a 422 before a
    command runs; the command checks it again and pins the addresses it
    checked for git.
    """
    from motet.core.bundles.bundle_git import tenant_repo_rules
    from motet.core.bundles.deploy_models import BundleDeployError

    tenant = _deploy_scope(principal, None) or ""
    if tenant:
        try:
            await asyncio.to_thread(tenant_repo_rules, repo_url, tenant)
        except BundleDeployError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
    return tenant


def _tenants_named(principal: Principal, tenant_id: Optional[str]) -> List[str]:
    """The tenants an action is limited to: the one the caller acts for, or none for every owner."""
    scope = _deploy_scope(principal, tenant_id)
    return [scope] if scope else []


def _asleep(tenant: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail=f"'{tenant}' is asleep, and looking at it does not wake it. To wake it: motet seats ensure {tenant}",
    )


def _require_awake(tenant: Optional[str]) -> None:
    """409 when ``tenant`` sleeps and this request is not its own work (a platform admin's read of another tenant).

    Its installs are in its own Valkey: a read that went on would list it
    without them, or say a bundle is not installed. Its own people's
    requests wake it and are never refused here.
    """
    from motet.core.distributed.tenant_valkey_sleep import asleep_not_woken

    if tenant and normalize_tenant_id(tenant) in asleep_not_woken():
        raise _asleep(tenant)


def _read_failed(exc: Exception, tenant: Optional[str], what: str) -> HTTPException:
    """The answer for a failed read of ``tenant``: 409 when it fell asleep meanwhile, else 500 with the reason."""
    from motet.core.distributed.tenant_valkey_sleep import is_asleep_error

    if tenant and is_asleep_error(exc):
        return _asleep(tenant)
    logger.error("deploy_read_failed", what=what, tenant=tenant, error=str(exc), error_type=type(exc).__name__,
                 exc_info=True)
    return HTTPException(status_code=500, detail=f"Failed to {what}: {exc}")


# ---------------------------------------------------------------------------
# Helper: invoke a deployer command synchronously in a thread
# ---------------------------------------------------------------------------


def _make_command(command_func: Any, data: Any, conversation_id: str, principal: Principal) -> Any:
    """Construct a deploy command: the deploy service's act, under the platform tenant, naming who asked.

    The caller's authority is checked here (``_deploy_scope``); the command
    itself runs on the platform worker and refuses any other tenant's envelope.
    """
    from ..shared.identity import get_principal_context
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID

    _project_id, _tenant_id, _principal_id = get_principal_context(principal)
    return command_func(
        task_id=str(uuid.uuid4()),
        conversation_id=conversation_id,
        tenant_id=PLATFORM_TENANT_ID,
        principal_id=_principal_id or getattr(principal, "id", "") or "",
        project_id=_project_id or "default",
        data=data,
    )


async def _invoke_async(command: Any) -> Dict[str, Any]:
    """Run global_invoker.execute_command in a thread and return the result."""
    from ....core.workers import global_invoker

    result = await asyncio.to_thread(global_invoker.execute_command, command)
    return result


def _extract_data(result: Dict[str, Any]) -> Dict[str, Any]:
    """Unwrap ADR-0029 command result envelope."""
    if isinstance(result, dict):
        if result.get("status") == "completed":
            inner = result.get("result", {})
            if isinstance(inner, dict) and inner.get("status") == "success":
                return inner.get("data") or inner
            return inner
    return result


# A failure the deploy command itself raised before anything was built or
# stored (lint, the manifest, the hosted rule, targeting, size): the request's
# to fix, so it answers 4xx with the reason.
REFUSAL_ERROR_TYPE = "BundleDeployError"
_DETAIL_LINES_MAX = 10


def _lint_errors(error: Any) -> List[Dict[str, Any]]:
    """The lint errors a deploy command's error envelope carries.

    The decorator puts the raised ``BundleDeployError``'s attributes under
    ``error.details``, so its own ``details`` (with ``lint_errors``) is
    ``error.details.details``.
    """
    details = error.get("details") if isinstance(error, dict) else None
    raised = details.get("details") if isinstance(details, dict) else None
    lint = raised.get("lint_errors") if isinstance(raised, dict) else None
    return [e for e in lint or [] if isinstance(e, dict)]


def _command_data(result: Any, *, operation: str) -> Dict[str, Any]:
    """A deploy command's data when it succeeded; otherwise the HTTP error that says why.

    A refusal the command raised itself (``BundleDeployError``: no such
    version, not available to the tenant, another publisher's install) is
    422 with its reason (and its lint errors, when it has them). Any other
    failure is 500 with its reason. A 2xx is never sent for a command that
    failed.
    """
    data_out = _extract_data(result)
    if not isinstance(data_out, dict):
        logger.error("deploy_command_answer_unreadable", operation=operation, answer_type=type(data_out).__name__)
        raise HTTPException(status_code=500, detail=f"{operation} failed: the deploy command gave no answer")
    error = data_out.get("error")
    if data_out.get("status") == "error" or (error and not data_out.get("bundle_id")):
        error_type = str(error.get("type") or "") if isinstance(error, dict) else ""
        message = str((error.get("message") if isinstance(error, dict) else error) or "the deploy command failed")
        lint = _lint_errors(error)
        if lint:
            lines = [f"{e.get('file', '')}:{e.get('line', '')} {e.get('message', '')}" for e in lint[:_DETAIL_LINES_MAX]]
            message += ": " + "; ".join(lines) + (f" (and {len(lint) - _DETAIL_LINES_MAX} more)" if len(lint) > _DETAIL_LINES_MAX else "")
        refused = error_type == REFUSAL_ERROR_TYPE
        logger.warning("deploy_command_refused" if refused else "deploy_command_failed", operation=operation,
                       error_type=error_type, error=message)
        raise HTTPException(status_code=422 if refused else 500,
                            detail=message if refused else f"{operation} failed: {message}")
    return data_out


def _publish_outcome(result: Any, *, operation: str) -> Dict[str, Any]:
    """The publish command's data when it produced a bundle; otherwise the HTTP error that says why.

    As ``_command_data``, and an answer that names no bundle is 500: a 2xx
    always names the bundle it published.
    """
    data_out = _command_data(result, operation=operation)
    if not str(data_out.get("bundle_id") or "").strip():
        logger.error("deploy_publish_no_bundle", operation=operation, keys=sorted(data_out))
        raise HTTPException(status_code=500, detail=f"{operation} failed: the publish named no bundle")
    return data_out


async def _stream_validate_sse(
    command: Any,
    stream_task_id: str,
    project_id: str,
    tenant_id: str,
    timeout_seconds: int = 120,
) -> AsyncIterator[bytes]:
    """
    Run a validate command (validate_bundle or validate_bundle_upload) and stream
    lint_file / lint_error / lint_complete as SSE. Yields bytes.
    """
    from ....core.workers import global_invoker
    from ....core.distributed.redis_manager import get_redis_client
    from ....core.security.envelope_decode_helpers import decode_command_stream_envelope

    # Send an immediate event so the client sees output right away (helps with buffering and empty stream)
    yield f"event: lint_start\ndata: {json.dumps({'message': 'Starting validation...'})}\n\n".encode()

    run_task: Optional[asyncio.Task] = None
    from motet.core.distributed.tenant_keys import task_response_stream

    stream_key = task_response_stream(tenant_id, stream_task_id)
    try:
        run_task = asyncio.create_task(
            asyncio.to_thread(global_invoker.execute_command, command)
        )
        redis_client = get_redis_client()
        last_id = "0"
        stream_ended = False
        seen_lint_complete = False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds

        while not stream_ended and loop.time() < deadline:
            streams = await redis_client.xread(
                {stream_key: last_id}, count=10, block=1000
            )
            if not streams:
                if run_task.done():
                    break
                continue

            for _stream_name, messages_list in streams:
                for message_id, fields in messages_list:
                    last_id = message_id
                    event = stream_field_text(fields, "event")
                    envelope_str = stream_field_text(fields, "_envelope")
                    command_id_norm = stream_field_text(fields, "command_id")
                    project_id_norm = stream_field_text(fields, "project_id") or "default"
                    tenant_id_norm = stream_field_text(fields, "tenant_id") or ""

                    payload: Dict[str, Any] = {}
                    if envelope_str:
                        try:
                            payload = decode_command_stream_envelope(
                                envelope_json=envelope_str,
                                stream_key=stream_key,
                                event=event,
                                task_id=stream_task_id,
                                command_id=command_id_norm,
                                tenant_id=tenant_id_norm or tenant_id,
                                project_id=project_id_norm or project_id,
                            )
                        except RecordUnreadable:
                            # Never skipped: a lost lint_complete would leave the client waiting.
                            unreadable = public_error(PublicErrorCode.RECORD_UNREADABLE)
                            yield f"event: lint_complete\ndata: {json.dumps({'passed': False, 'error': unreadable.message, 'code': unreadable.code.value})}\n\n".encode()
                            stream_ended = True
                            break

                    if event == "lint_file":
                        file_path = payload.get("file") or ""
                        yield f"event: lint_file\ndata: {json.dumps({'file': file_path})}\n\n".encode()
                    elif event == "lint_error":
                        yield f"event: lint_error\ndata: {json.dumps(payload)}\n\n".encode()
                    elif event == "lint_complete":
                        seen_lint_complete = True
                        yield f"event: lint_complete\ndata: {json.dumps(payload)}\n\n".encode()
                        stream_ended = True
                        break
                    elif event == "command_error":
                        err_msg = payload.get("error") or payload.get("message") or "Command failed"
                        yield f"event: lint_complete\ndata: {json.dumps({'passed': False, 'error': err_msg})}\n\n".encode()
                        stream_ended = True
                        break

            if stream_ended:
                break

        if run_task and not run_task.done():
            run_task.cancel()
            try:
                await run_task
            except asyncio.CancelledError:
                pass
        elif run_task and run_task.done() and not seen_lint_complete:
            try:
                result = run_task.result()
                data_out = result if isinstance(result, dict) else {}
                # Invoker returns full envelope; error may be in data_out or nested
                if data_out.get("status") == "error":
                    err_info = data_out.get("error", {}) or {}
                    if not isinstance(err_info, dict):
                        err_info = {}
                    lint_errors = _lint_errors(err_info)
                    err_msg = err_info.get("message", "Validation failed") or str(err_info)
                    for err in lint_errors:
                        yield f"event: lint_error\ndata: {json.dumps(err)}\n\n".encode()
                    yield f"event: lint_complete\ndata: {json.dumps({'passed': False, 'errors': lint_errors, 'error': err_msg})}\n\n".encode()
                else:
                    yield f"event: lint_complete\ndata: {json.dumps({'passed': False, 'error': 'Stream ended without lint_complete'})}\n\n".encode()
            except Exception as e:
                logger.error("validate_sse_stream_failed", error=str(e), exc_info=True)
                yield f"event: lint_complete\ndata: {json.dumps({'passed': False, 'error': str(e)})}\n\n".encode()

    except Exception as e:
        logger.error("validate_sse_stream_failed", error=str(e), exc_info=True)
        yield f"event: lint_complete\ndata: {json.dumps({'passed': False, 'error': str(e)})}\n\n".encode()


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post(
    "",
    summary="Deploy a bundle",
    description=(
        "Fetch a git repo path, lint the bundle, publish the artifact, and reload all targeted workers. "
        "Returns 202 with deploy_job_id, the published bundle_id and bundle_version, and the deploy status. "
        "A tenant's admin or service account deploys from a public https repository only, and its "
        "repo_creds_path names a credential in its own tenant's vault. "
        "A deploy the command refuses itself (a repository URL a tenant may not use, a bundle that must be "
        "hosted and is not, or one with code on a stack that does not host bundles) is 422 with the reason; "
        "any other failure, or a deploy that produced no bundle, is 500 with the reason."
    ),
    response_description="202 Accepted with deploy_job_id, bundle_id and status_url",
    status_code=202,
    responses={
        202: {"description": "Deployed; status says whether the bundle's workers loaded it"},
        401: {"description": "Unauthorized"},
        403: {"description": "The caller may not deploy for the tenants or registry named"},
        422: {"description": "Deploy refused before anything was published; detail says why"},
        500: {"description": "Invocation failed, the deploy failed, or it produced no bundle; detail says why"},
    },
)
async def deploy_bundle_endpoint(
    req: DeployRequest,
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """
    Submit a bundle deployment job.

    Returns immediately with a deploy_job_id. Poll
    GET /api/v1/deploy/{bundle_id}/status?job_id={deploy_job_id} for progress.
    """
    from motet.core.bundles.deploy import deploy_bundle
    from motet.core.bundles.deploy_models import DeployBundleData, BundleTargeting

    # Create deployment conversation for interactive mode
    deploy_conversation_id: Optional[str] = None
    if req.interactive:
        deploy_conversation_id = f"deploy:{uuid.uuid4()}"

    targeting = BundleTargeting(**req.targeting.model_dump()) if req.targeting else None
    targeting = _scoped_targeting(principal, targeting)
    caller_tenant = await _caller_tenant_for_repo(principal, req.repo_url)

    data = DeployBundleData(
        repo_url=req.repo_url,
        branch=req.branch,
        path=req.path,
        targeting=targeting,
        repo_creds_path=req.repo_creds_path,
        caller_tenant=caller_tenant,
        publisher=_publisher_scope(principal, req.publisher),
        available_to=list(req.available_to),
    )

    try:
        command = _make_command(
            deploy_bundle,
            data,
            conversation_id=deploy_conversation_id or "",
            principal=principal,
        )

        result = await _invoke_async(command)
        deploy_job_id = command.command_id
        data_out = _publish_outcome(result, operation="Deploy")

        bundle_id = data_out.get("bundle_id", "")

        return JSONResponse(
            status_code=202,
            content={
                "deploy_job_id": deploy_job_id,
                "bundle_id": bundle_id,
                "bundle_version": data_out.get("bundle_version", ""),
                "status": data_out.get("deploy_status", "publishing"),
                "status_url": f"/api/v1/deploy/{bundle_id}/status?job_id={deploy_job_id}",
                "deploy_conversation_id": deploy_conversation_id,
                "acked_workers": data_out.get("acked_workers", []),
                "failed_workers": data_out.get("failed_workers", []),
                "pending_workers": data_out.get("pending_workers", []),
                "skipped_workers": data_out.get("skipped_workers", []),
                # The names the version depends on that an organization it was installed for does not run.
                "missing_dependencies": data_out.get("missing_dependencies") or {},
                "installed_for": _installed_for(data.targeting),
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("deploy_bundle_endpoint_failed", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Deploy failed: {e}")


@router.post(
    "/hot",
    summary="Dev-only hot deploy from shared local path",
    description=(
        "Local Docker developer path. Reads a shared filesystem bundle path and dispatches "
        "hot reload on targeted workers without artifact publish/rollback history."
    ),
    response_description="202 Accepted with deploy_job_id and status_url",
    status_code=202,
    responses={
        202: {"description": "Hot deploy job accepted"},
        401: {"description": "Unauthorized"},
        422: {"description": "Refused by the deploy command, with its reason"},
        500: {"description": "Invocation failed"},
    },
)
async def hot_deploy_bundle_endpoint(
    req: HotDeployRequest,
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """Submit a dev-only local hot deploy job."""
    from motet.core.bundles.deploy import hot_deploy_bundle
    from motet.core.bundles.deploy_models import HotDeployBundleData, BundleTargeting

    targeting = _scoped_targeting(principal, BundleTargeting(**req.targeting.model_dump()) if req.targeting else None)
    data = HotDeployBundleData(
        bundle_path=req.bundle_path,
        targeting=targeting,
        lint=req.lint,
        publisher=_publisher_scope(principal, req.publisher),
        available_to=list(req.available_to),
    )

    try:
        command = _make_command(hot_deploy_bundle, data, conversation_id="", principal=principal)
        result = await _invoke_async(command)
        deploy_job_id = command.command_id
        data_out = _command_data(result, operation="Hot deploy")
        bundle_id = data_out.get("bundle_id", "")

        return JSONResponse(
            status_code=202,
            content={
                "deploy_job_id": deploy_job_id,
                "bundle_id": bundle_id,
                "bundle_version": data_out.get("bundle_version", ""),
                "status": data_out.get("deploy_status", "publishing"),
                "status_url": f"/api/v1/deploy/{bundle_id}/status?job_id={deploy_job_id}",
                "acked_workers": data_out.get("acked_workers", []),
                "failed_workers": data_out.get("failed_workers", []),
                "pending_workers": data_out.get("pending_workers", []),
                "skipped_workers": data_out.get("skipped_workers", []),
                # The names the version depends on that an organization it was installed for does not run.
                "missing_dependencies": data_out.get("missing_dependencies") or {},
                "installed_for": _installed_for(data.targeting),
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("hot_deploy_bundle_endpoint_failed", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Hot deploy failed: {e}")


# 100MB limit for upload (matches bundle artifact limit)
UPLOAD_MAX_BYTES = 100 * 1024 * 1024


@router.post(
    "/upload",
    summary="Deploy a bundle from an uploaded zip",
    description=(
        "Upload a zip of the bundle directory (manifest.yaml at root). "
        "No git fetch — use when the deployer worker cannot reach the repo (e.g. local dev, Docker). "
        "Returns 202 with deploy_job_id, the published bundle_id and bundle_version, and the deploy status "
        "(failed when the bundle's workers did not load it). A publish refused before anything is built or "
        "stored (lint, manifest, a package type the publisher may not publish here, or one with code on a stack "
        "that does not host bundles) is 422 "
        "with the reason; a publish that failed after that, or produced no bundle, is 500 with the reason."
    ),
    response_description="202 Accepted with deploy_job_id, bundle_id, bundle_version and status_url",
    status_code=202,
    responses={
        202: {"description": "Published; status says whether the bundle's workers loaded it"},
        400: {"description": "Invalid file or size"},
        401: {"description": "Unauthorized"},
        403: {"description": "The caller may not publish for the tenants or registry named"},
        422: {"description": "Publish refused before anything was built or stored; detail says why",
              "content": {"application/json": {"example": {
                  "detail": "Bundle 'sales' is refused: it has code, which runs only in a bundle process, and "
                            "this stack does not host bundles (MOTET_BUNDLE_HOSTING_ENABLED is off)"}}}},
        500: {"description": "Invocation failed, the publish failed, or it produced no bundle; detail says why"},
    },
)
async def deploy_upload_endpoint(
    bundle: UploadFile = File(..., description="Zip file of the bundle directory (manifest.yaml at root)"),
    targeting: Optional[str] = Form(
        None,
        description=("JSON object: { tenant_ids?, project_ids?, worker_ids? }. A platform admin names the tenants "
                     "it is installed for in tenant_ids, or ['*'] for every tenant (422 without)"),
    ),
    publisher: Optional[str] = Form(None, description="The registry the package is published into (see POST /api/v1/deploy)"),
    available_to: Optional[str] = Form(
        None,
        description="Comma-separated tenants that may install the version besides those it is installed for; '*' for every tenant",
    ),
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """
    Deploy from an uploaded zip. Zip must contain manifest.yaml (or manifest.yml / bundle.json) at root.
    """
    from motet.core.bundles.deploy import deploy_bundle_upload
    from motet.core.bundles.deploy_models import DeployBundleUploadData, BundleTargeting

    if not bundle.filename or not bundle.filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="File must be a .zip archive")

    raw = await bundle.read()
    if len(raw) > UPLOAD_MAX_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"Upload exceeds 100MB limit ({len(raw) // (1024 * 1024)} MB)",
        )

    targeting_obj = None
    if targeting and targeting.strip():
        try:
            t = json.loads(targeting)
            targeting_obj = BundleTargeting(**BundleTargetingRequest.model_validate(t).model_dump()) if t else None
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid targeting JSON: {e}") from e

    zip_b64 = b64_module.b64encode(raw).decode("ascii")
    data = DeployBundleUploadData(
        zip_b64=zip_b64, targeting=_scoped_targeting(principal, targeting_obj),
        publisher=_publisher_scope(principal, publisher),
        available_to=[t.strip() for t in (available_to or "").split(",") if t.strip()],
    )

    try:
        command = _make_command(deploy_bundle_upload, data, conversation_id="", principal=principal)
        result = await _invoke_async(command)
        deploy_job_id = command.command_id
        data_out = _publish_outcome(result, operation="Publish")
        bundle_id = data_out.get("bundle_id", "")
        return JSONResponse(
            status_code=202,
            content={
                "deploy_job_id": deploy_job_id,
                "bundle_id": bundle_id,
                "bundle_version": data_out.get("bundle_version", ""),
                "status": data_out.get("deploy_status", "publishing"),
                "status_url": f"/api/v1/deploy/{bundle_id}/status?job_id={deploy_job_id}",
                "acked_workers": data_out.get("acked_workers", []),
                "failed_workers": data_out.get("failed_workers", []),
                "pending_workers": data_out.get("pending_workers", []),
                "skipped_workers": data_out.get("skipped_workers", []),
                # The names the version depends on that an organization it was installed for does not run.
                "missing_dependencies": data_out.get("missing_dependencies") or {},
                "installed_for": _installed_for(data.targeting),
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("deploy_upload_endpoint_failed", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post(
    "/validate-upload",
    summary="Validate an uploaded zip (lint only, SSE stream)",
    description=(
        "Upload a zip of the bundle directory and run the lint gate without deploying. "
        "Returns a Server-Sent Events stream of lint_file, lint_error, and lint_complete events."
    ),
    response_description="SSE stream of lint events",
    status_code=200,
    responses={
        200: {"description": "SSE stream"},
        400: {"description": "Invalid file or size"},
        401: {"description": "Unauthorized"},
    },
)
async def validate_upload_endpoint(
    bundle: UploadFile = File(..., description="Zip file of the bundle directory (manifest.yaml at root)"),
    principal: Principal = Depends(get_current_principal),
) -> StreamingResponse:
    """
    Validate an uploaded zip without deploying — streams lint progress as SSE.
    Same event types as POST /api/v1/deploy/validate (lint_file, lint_error, lint_complete).
    """
    from motet.core.bundles.deploy import validate_bundle_upload
    from motet.core.bundles.deploy_models import ValidateBundleUploadData
    from ..shared.identity import get_principal_context

    if not bundle.filename or not bundle.filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="File must be a .zip archive")

    raw = await bundle.read()
    if len(raw) > UPLOAD_MAX_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"Upload exceeds 100MB limit ({len(raw) // (1024 * 1024)} MB)",
        )

    zip_b64 = b64_module.b64encode(raw).decode("ascii")
    data = ValidateBundleUploadData(zip_b64=zip_b64, publisher=_publisher_scope(principal, None))

    command = _make_command(validate_bundle_upload, data, conversation_id="", principal=principal)
    stream_task_id = getattr(
        getattr(command, "distributed_context", None),
        "task_id",
        None,
    )
    if not stream_task_id:
        raise HTTPException(status_code=500, detail="Command missing task_id for stream")

    project_id, tenant_id, _ = get_principal_context(principal)

    return StreamingResponse(
        _stream_validate_sse(command, stream_task_id, project_id or "default", tenant_id or ""),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


async def _skills_import_data(
    principal: Principal, *, git_url: str, ref: str, path: str, repo_creds_path: Optional[str],
    archive: Optional[UploadFile], name: str, namespace: str, version: str, network: str, description: str,
    targeting: Optional[str], publisher: Optional[str], available_to: Optional[str], preview: bool,
    source_digest: str,
) -> Any:
    """The ``core.import_skills_bundle`` data for a request: one source, the caller's scope, its tenant's rules."""
    from motet.core.bundles.deploy_models import BundleTargeting, ImportSkillsData

    if bool(git_url.strip()) == (archive is not None):
        raise HTTPException(status_code=400, detail="Name one source: git_url, or an archive (a .zip upload)")
    zip_b64, archive_name = "", ""
    if archive is not None:
        if not archive.filename or not archive.filename.lower().endswith(".zip"):
            raise HTTPException(status_code=400, detail="The archive must be a .zip file")
        raw = await archive.read()
        if len(raw) > UPLOAD_MAX_BYTES:
            raise HTTPException(status_code=400, detail=f"Upload exceeds 100MB limit ({len(raw) // (1024 * 1024)} MB)")
        zip_b64, archive_name = b64_module.b64encode(raw).decode("ascii"), archive.filename
    caller_tenant = (await _caller_tenant_for_repo(principal, git_url.strip()) if git_url.strip()
                     else _deploy_scope(principal, None) or "")
    targeting_obj = None
    if targeting and targeting.strip():
        try:
            parsed = json.loads(targeting)
            targeting_obj = BundleTargeting(**BundleTargetingRequest.model_validate(parsed).model_dump()) if parsed else None
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid targeting JSON: {e}") from e
    return ImportSkillsData(
        git_url=git_url.strip(), ref=ref.strip(), path=path.strip(), repo_creds_path=repo_creds_path or None,
        zip_b64=zip_b64, archive_name=archive_name, name=name.strip(), namespace=namespace.strip(),
        version=version.strip() or "1.0.0", network=network.strip() or "none", description=description.strip(),
        preview=preview, source_digest=source_digest.strip(), caller_tenant=caller_tenant,
        targeting=_scoped_targeting(principal, targeting_obj, publishes=not preview),
        publisher=_publisher_scope(principal, publisher),
        available_to=[t.strip() for t in (available_to or "").split(",") if t.strip()],
    )


_SKILLS_IMPORT_FORM_HELP = (
    "Multipart form. The source is a git repository (`git_url`, `ref`, optional `path`, optional `repo_creds_path` "
    "in the caller's own vault) or a `.zip` upload (`archive`, optional `path` in it). A folder with a SKILL.md "
    "is one skill; otherwise every skill below it is imported, each folder unchanged under its SKILL.md name. "
    "`name`, `namespace`, `version` and `network` (none, open or hosts:a.example.com,...; default none) shape the "
    "bundle. A tenant's admin or service account imports from a public https repository only."
)


@router.post(
    "/skills-import/preview",
    summary="Preview a skills bundle imported from git or a zip archive",
    description=(
        _SKILLS_IMPORT_FORM_HELP + " Answers what publishing would store, without storing it: the skills, the "
        "folders skipped and why, each skill's license, its scripts' packages, the programs it needs, the skills "
        "it links to, the platform's lint findings, and `source_digest`, which the publish names."
    ),
    response_description="The import's preview, lint findings and source_digest",
    responses={
        200: {"description": "What publishing would store"},
        400: {"description": "No source, two sources, or a bad form field"},
        401: {"description": "Unauthorized"},
        403: {"description": "The caller may not deploy for the tenants or registry named"},
        422: {"description": "The source or the import was refused; detail says why"},
        500: {"description": "The import failed; detail says why"},
    },
)
async def skills_import_preview_endpoint(
    git_url: str = Form("", description="The git repository the skills are in"),
    ref: str = Form("", description="The branch or tag (needed with git_url)"),
    path: str = Form("", description="A folder in the repository or archive"),
    repo_creds_path: Optional[str] = Form(None, description="Vault credential key for a private repository"),
    archive: Optional[UploadFile] = File(None, description="A .zip archive of skill folders"),
    name: str = Form("", description="The bundle's name; default from the folder, repository or archive"),
    namespace: str = Form("", description="The bundle's namespace; default its name"),
    version: str = Form("1.0.0", description="The bundle's version"),
    network: str = Form("none", description="none, open, or hosts:a.example.com,..."),
    description: str = Form("", description="The bundle's description"),
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """Preview a skills bundle made from Agent Skills folders in a git repository or a zip archive."""
    from motet.core.bundles.skills_import import import_skills_bundle

    data = await _skills_import_data(
        principal, git_url=git_url, ref=ref, path=path, repo_creds_path=repo_creds_path, archive=archive, name=name,
        namespace=namespace, version=version, network=network, description=description, targeting=None,
        publisher=None, available_to=None, preview=True, source_digest="")
    try:
        command = _make_command(import_skills_bundle, data, conversation_id="", principal=principal)
        result = await _invoke_async(command)
        return JSONResponse(status_code=200, content=_command_data(result, operation="Skills import preview"))
    except HTTPException:
        raise
    except Exception as e:
        logger.error("skills_import_preview_failed", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Skills import preview failed: {e}")


@router.post(
    "/skills-import",
    summary="Publish a skills bundle imported from git or a zip archive",
    description=(
        _SKILLS_IMPORT_FORM_HELP + " Publishes what the preview answered: `source_digest` must be the preview's, "
        "and a source that changed since (a branch that moved) is refused. Then it is published as an upload is, "
        "with `targeting`, `publisher` and `available_to` as there."
    ),
    response_description="202 Accepted with deploy_job_id, bundle_id, bundle_version and status_url",
    status_code=202,
    responses={
        202: {"description": "Published; status says whether the bundle's workers loaded it"},
        400: {"description": "No source, two sources, or a bad form field"},
        401: {"description": "Unauthorized"},
        403: {"description": "The caller may not deploy for the tenants or registry named"},
        422: {"description": "The source changed since the preview, or the import or publish was refused"},
        500: {"description": "The publish failed or produced no bundle; detail says why"},
    },
)
async def skills_import_endpoint(
    source_digest: str = Form(..., description="The source_digest the preview answered"),
    git_url: str = Form("", description="The git repository the skills are in"),
    ref: str = Form("", description="The branch or tag (needed with git_url)"),
    path: str = Form("", description="A folder in the repository or archive"),
    repo_creds_path: Optional[str] = Form(None, description="Vault credential key for a private repository"),
    archive: Optional[UploadFile] = File(None, description="The same .zip archive the preview read"),
    name: str = Form("", description="The bundle's name"),
    namespace: str = Form("", description="The bundle's namespace"),
    version: str = Form("1.0.0", description="The bundle's version"),
    network: str = Form("none", description="none, open, or hosts:a.example.com,..."),
    description: str = Form("", description="The bundle's description"),
    targeting: Optional[str] = Form(
        None,
        description=("JSON object: { tenant_ids?, project_ids?, worker_ids? }. A platform admin names the tenants "
                     "it is installed for in tenant_ids, or ['*'] for every tenant (422 without)"),
    ),
    publisher: Optional[str] = Form(None, description="The registry the package is published into"),
    available_to: Optional[str] = Form(None, description="Comma-separated tenants that may install it; '*' for all"),
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """Publish the skills bundle a preview showed, from the same git commit or archive."""
    from motet.core.bundles.skills_import import import_skills_bundle

    data = await _skills_import_data(
        principal, git_url=git_url, ref=ref, path=path, repo_creds_path=repo_creds_path, archive=archive, name=name,
        namespace=namespace, version=version, network=network, description=description, targeting=targeting,
        publisher=publisher, available_to=available_to, preview=False, source_digest=source_digest)
    try:
        command = _make_command(import_skills_bundle, data, conversation_id="", principal=principal)
        result = await _invoke_async(command)
        data_out = _publish_outcome(result, operation="Skills import")
        bundle_id = data_out.get("bundle_id", "")
        return JSONResponse(status_code=202, content={
            "deploy_job_id": command.command_id, "bundle_id": bundle_id,
            "bundle_version": data_out.get("bundle_version", ""),
            "status": data_out.get("deploy_status", "publishing"),
            "status_url": f"/api/v1/deploy/{bundle_id}/status?job_id={command.command_id}",
            "acked_workers": data_out.get("acked_workers", []), "failed_workers": data_out.get("failed_workers", []),
            "pending_workers": data_out.get("pending_workers", []),
            "skipped_workers": data_out.get("skipped_workers", []),
            # The names the version depends on that an organization it was installed for does not run.
            "missing_dependencies": data_out.get("missing_dependencies") or {},
            "installed_for": _installed_for(data.targeting),
        })
    except HTTPException:
        raise
    except Exception as e:
        logger.error("skills_import_failed", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Skills import failed: {e}")


@router.post(
    "/validate",
    summary="Validate a bundle (lint only, SSE stream)",
    description=(
        "Fetch a git repo path and run the lint gate without publishing or reloading workers. "
        "Returns a Server-Sent Events stream of lint_file, lint_error, and lint_complete events. "
        "A tenant's admin or service account validates a public https repository only (422 otherwise), "
        "with repo_creds_path naming a credential in its own tenant's vault."
    ),
    response_description="SSE stream of lint events",
    responses={
        200: {"description": "SSE stream"},
        401: {"description": "Unauthorized"},
        403: {"description": "The caller may not deploy"},
        422: {"description": "A repository URL a tenant may not use; detail says why"},
    },
)
async def validate_bundle_endpoint(
    req: ValidateRequest,
    principal: Principal = Depends(get_current_principal),
) -> StreamingResponse:
    """
    Validate a bundle without deploying — streams lint progress as SSE.

    Event types:
    - lint_file:     { file: str }
    - lint_error:    { file: str, line: int, message: str, severity: str }
    - lint_complete: { passed: bool, errors: [...] }
    """
    from motet.core.bundles.deploy import validate_bundle
    from motet.core.bundles.deploy_models import ValidateBundleData, BundleTargeting
    from ..shared.identity import get_principal_context

    targeting = BundleTargeting(**req.targeting.model_dump()) if req.targeting else None
    project_id, tenant_id, _ = get_principal_context(principal)
    caller_tenant = await _caller_tenant_for_repo(principal, req.repo_url)

    data = ValidateBundleData(
        repo_url=req.repo_url,
        branch=req.branch,
        path=req.path,
        targeting=targeting,
        repo_creds_path=req.repo_creds_path,
        caller_tenant=caller_tenant,
        publisher=_publisher_scope(principal, req.publisher),
    )

    command = _make_command(validate_bundle, data, conversation_id="", principal=principal)
    stream_task_id = getattr(
        getattr(command, "distributed_context", None),
        "task_id",
        None,
    )
    if not stream_task_id:
        raise HTTPException(status_code=500, detail="Command missing task_id for stream")

    return StreamingResponse(
        _stream_validate_sse(command, stream_task_id, project_id or "default", tenant_id or ""),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@router.get(
    "/packages",
    summary="Packages a tenant may install",
    description=(
        "The package versions every publisher holds that the tenant may install, newest first, one entry per "
        "publisher and name, with its bundle `type` and `namespace`, the version the tenant runs and, when it "
        "runs another publisher's package under the name, `blocked_by`. A tenant's admin sees its own tenant's; a platform admin names a tenant or "
        "sees every publisher's packages, with the versions each withdrew."
    ),
    responses={
        200: {"description": "Packages available to the tenant"},
        401: {"description": "Unauthorized"},
        403: {"description": "Not an admin, or another tenant named"},
        409: {"description": "The tenant named is asleep; a read does not wake it"},
    },
)
async def list_packages(
    tenant_id: Optional[str] = Query(None, description="The tenant to list for; a tenant's admin lists its own"),
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """List the package versions available to a tenant, from every publisher's registry."""
    from ....core.distributed.redis_manager import get_sync_redis_client
    from motet.core.bundles import registry_views as views

    scope = _deploy_scope(principal, tenant_id)
    redis_client = get_sync_redis_client()
    _require_awake(scope)
    try:
        packages = await asyncio.to_thread(views.package_listing, redis_client, scope)
    except Exception as e:
        raise _read_failed(e, scope, "list packages") from e
    return JSONResponse({"tenant_id": scope, "packages": packages, "total": len(packages)})


@router.get(
    "/namespaces",
    summary="Namespaces a tenant's bundles use",
    description=(
        "Each namespace the tenant's installed bundles use, with the publishers whose bundles are in it and "
        "each bundle's id, type, publisher and installed version. A tenant's admin lists its own tenant's; a "
        "platform admin names a tenant."
    ),
    responses={
        200: {"description": "The tenant's namespaces"},
        400: {"description": "No tenant named"},
        401: {"description": "Unauthorized"},
        403: {"description": "Not an admin, or another tenant named"},
        409: {"description": "The tenant named is asleep; a read does not wake it"},
    },
)
async def list_namespaces(
    tenant_id: Optional[str] = Query(None, description="The tenant to list for; a tenant's admin lists its own"),
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """List the namespaces a tenant's installed bundles use, with their bundles."""
    from ....core.distributed.redis_manager import get_sync_redis_client
    from motet.core.bundles.namespaces import namespaces_of_tenant

    scope = _deploy_scope(principal, tenant_id)
    if not scope:
        raise HTTPException(status_code=400, detail="Name a tenant: tenant_id")
    _require_awake(scope)
    try:
        namespaces = await asyncio.to_thread(namespaces_of_tenant, get_sync_redis_client(), scope)
    except Exception as e:
        raise _read_failed(e, scope, "list namespaces") from e
    return JSONResponse({"tenant_id": scope, "namespaces": namespaces, "total": len(namespaces)})


@router.post(
    "/{bundle_id}/install",
    summary="Install a published package version for a tenant",
    description=(
        "Install a package version a publisher holds, the newest when none is given, for the caller's tenant "
        "(a tenant's admin) or the tenant named (a platform admin). The publisher is the one named in the body, "
        "else the one the tenant already runs, else the one publisher that offers the name to it. The version "
        "must be one the tenant may install, and the tenant must not run another publisher's package under the "
        "name. A package its depends_on names that the tenant does not run refuses the install unless "
        "with_dependencies is true, which installs those packages first (dependencies_installed). Returns 202 "
        "with a deploy_job_id."
    ),
    status_code=202,
    responses={
        202: {"description": "Install job accepted"},
        401: {"description": "Unauthorized"},
        403: {"description": "Not an admin, or another tenant named"},
        422: {"description": "No tenant to install for, or the install refused with its reason (no such version, "
                            "not available to the tenant, another publisher's package under the name, a "
                            "dependency not installed)"},
        500: {"description": "The install failed, with its reason"},
    },
)
async def install_bundle_endpoint(
    bundle_id: str,
    req: InstallRequest,
    tenant_id: Optional[str] = Query(None, description="The tenant to install for; a tenant's admin installs for its own"),
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """Install a package version for one tenant."""
    from motet.core.bundles.deploy import install_bundle
    from motet.core.bundles.deploy_models import InstallBundleData

    scope = _deploy_scope(principal, tenant_id)
    if not scope:
        raise HTTPException(status_code=422, detail="Name the tenant to install for (tenant_id)")
    data = InstallBundleData(bundle_id=bundle_id, bundle_version=req.bundle_version, tenant_ids=[scope],
                             publisher=req.publisher, size_class=req.size_class, seat_count=req.seat_count,
                             with_dependencies=req.with_dependencies)
    try:
        command = _make_command(install_bundle, data, conversation_id="", principal=principal)
        result = await _invoke_async(command)
        data_out = _command_data(result, operation="Install")
        return JSONResponse(
            status_code=202,
            content={
                "deploy_job_id": command.command_id,
                "bundle_id": bundle_id,
                "tenant_id": scope,
                "publisher": data_out.get("publisher", req.publisher),
                "bundle_version": data_out.get("bundle_version", req.bundle_version),
                "manifest_version": data_out.get("manifest_version", ""),
                "status": data_out.get("deploy_status", "propagating"),
                "dependencies_installed": data_out.get("dependencies_installed", []),
                "acked_workers": data_out.get("acked_workers", []),
                "failed_workers": data_out.get("failed_workers", []),
                "pending_workers": data_out.get("pending_workers", []),
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("install_bundle_failed", bundle_id=bundle_id, tenant_id=scope, error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Install failed: {e}")


@router.post(
    "/{bundle_id}/withdraw",
    summary="Withdraw a package version from its publisher's registry",
    description=(
        "The platform withdraws a package version (a scanning finding): it leaves the publisher's registry and the "
        "package listing, and is not published or installed again. Tenants that run it keep running; their install's "
        "status and history say `withdrawn`, with the reason. Only an admin of the platform tenant may withdraw. "
        "Returns 202 with a deploy_job_id."
    ),
    status_code=202,
    responses={
        202: {"description": "Withdrawal done"},
        401: {"description": "Unauthorized"},
        403: {"description": "Not a platform admin"},
        404: {"description": "The publisher has no such version"},
    },
)
async def withdraw_bundle_endpoint(
    bundle_id: str,
    req: WithdrawRequest,
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """Withdraw one package version; the tenants that run it are recorded."""
    from motet.core.bundles.deploy import withdraw_bundle
    from motet.core.bundles.deploy_models import WithdrawBundleData

    _require_platform_actor(principal, "Withdrawing a package version")
    data = WithdrawBundleData(bundle_id=bundle_id, bundle_version=req.bundle_version, publisher=req.publisher,
                              reason=req.reason)
    try:
        command = _make_command(withdraw_bundle, data, conversation_id="", principal=principal)
        result = await _invoke_async(command)
        data_out = _extract_data(result)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("withdraw_bundle_failed", bundle_id=bundle_id, bundle_version=req.bundle_version,
                     publisher=req.publisher, error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Withdraw failed: {e}")
    if not data_out.get("deploy_status"):
        error = data_out.get("error")
        message = (error.get("message") if isinstance(error, dict) else None) or str(data_out)
        raise HTTPException(status_code=404 if "has no package" in message else 500, detail=f"Withdraw failed: {message}")
    return JSONResponse(
        status_code=202,
        content={
            "deploy_job_id": command.command_id,
            "bundle_id": bundle_id,
            "bundle_version": req.bundle_version,
            "manifest_version": data_out.get("manifest_version", ""),
            "publisher": data_out.get("publisher", req.publisher),
            "reason": req.reason,
            "status": data_out.get("deploy_status", "withdrawn"),
            "running": data_out.get("running", []),
            "copies_removed": data_out.get("copies_removed", []),
            "copies_kept": data_out.get("copies_kept", []),
        },
    )


def _every_listed(redis_client: Any, bundles: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The listing's rows over every organization: one per install, ``tenant_id`` naming whose it is."""
    from motet.core.bundles.dependencies import declared
    from motet.core.bundles.registry_views import bundle_state, every_worker_state
    from .bundles import needs_setup

    states = every_worker_state(redis_client, [(b["owner"], b["bundle_id"]) for b in bundles])
    installed: Dict[str, set] = {}
    for b in bundles:
        installed.setdefault(b["owner"], set()).add(b["bundle_id"])
    rows = []
    for b in bundles:
        owner, bundle_id, catalog = b["owner"], b["bundle_id"], b["catalog"]
        worker_state = states[(owner, bundle_id)]
        rows.append({
            **b,
            "tenant_id": owner,
            "catalog": _catalog_view(catalog, publisher=str(b.get("publisher") or ""), tenant=owner),
            "worker_state": worker_state,
            **bundle_state(worker_state, str(b.get("bundle_version") or "")),
            **needs_setup(owner, bundle_id, catalog),
            "seats": _listed_seats(catalog, b.get("seats")),
            "missing_dependencies": [name for name in declared(catalog) if name not in installed[owner]],
        })
    return rows


@router.get(
    "",
    summary="List deployed bundles",
    description=(
        "Returns the bundles installed for a tenant: its own installs and the platform's shared ones. A platform "
        "admin's tenant_id=__all__ returns every tenant's installs, one entry per tenant and bundle, with "
        "tenant_id naming whose it is."
    ),
    responses={
        200: {"description": "List of deployed bundles"},
        401: {"description": "Unauthorized"},
        403: {"description": "Foreign tenant_id or project_id without global scope"},
        409: {"description": "The tenant named is asleep; a read does not wake it"},
    },
)
async def list_bundles(
    project_id: Optional[str] = Query(
        None,
        description=(
            "Visibility filter by project_id, inside the tenant. Omitted means "
            "every project."
        ),
    ),
    tenant_id: Optional[str] = Query(
        None,
        description=(
            "Visibility filter by tenant_id. Omitted uses the authenticated "
            "principal's tenant. A different tenant requires global tenant access. "
            "__all__ lists every tenant's installs for a platform admin, and the "
            "caller's own for anyone else."
        ),
    ),
    worker_id: Optional[str] = Query(None, description="Filter by worker_id in targeting"),
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """
    List all deployed bundles with optional filters.

    Each bundle entry includes the content catalog (commands, tools, MCP servers,
    model IDs, skills, and the ``exec`` image-pinning block) from the package
    row in the tenant's registry, and ``state`` (installed, starting, failed)
    with ``state_error`` from the live workers' report rows; the per-worker
    rows themselves (``worker_state``) only for a platform admin. ``catalog.secrets``
    lists the secrets the manifest declares; ``needs_setup`` is true and
    ``missing_secrets`` names them when the tenant has not set a required one.
    ``seats`` is the class (and a tools package's count) its seats run on.
    ``missing_dependencies`` names the packages its version depends on that
    the tenant does not run.
    """
    authorized_tenant: Optional[str] = None
    try:
        from ....core.distributed.redis_manager import get_sync_redis_client
        from motet.core.bundles.bundle_catalog import _get_catalog
        from motet.core.bundles.bundle_registry_ops import _list_all_bundles
        from motet.core.bundles import registry_views
        from motet.core.bundles.dependencies import missing_dependencies
        from motet.core.bundles.registry_views import bundle_state, worker_states
        from .bundles import needs_setup

        redis_client = get_sync_redis_client()
        platform_admin = is_platform_admin(principal)
        authorized_project = (project_id or "").strip() or None
        if (tenant_id or "").strip() == ALL_TENANTS:
            if platform_admin:
                every = await asyncio.to_thread(registry_views.every_entry)
                listed = await asyncio.to_thread(_every_listed, redis_client, every)
                if authorized_project:  # no projects named is every project
                    listed = [b for b in listed
                              if authorized_project in (b["targeting"]["project_ids"] or [authorized_project])]
                return JSONResponse({"bundles": listed, "total": len(listed)})
            tenant_id = None  # anyone else's "every tenant" is its own
        authorized_tenant = require_tenant_access(principal, tenant_id)
        _require_awake(authorized_tenant)
        # The tenant's own installs and the platform's shared ones.
        bundles = _list_all_bundles(redis_client, tenant_id=authorized_tenant, own=True)

        # Apply visibility filters. Empty targeting still matches (global).
        def _targeting(b: Dict[str, Any]) -> Dict[str, Any]:
            t = b.get("targeting", {})
            return json.loads(t) if isinstance(t, str) else (t or {})

        def _matches_scope(target_ids: Any, scoped_id: Optional[str]) -> bool:
            """
            Scope matching for list filters.

            Empty target lists mean "global" visibility and should match all
            scope selections. Non-empty lists must explicitly include scoped_id.
            """
            if not scoped_id:
                return True
            if not isinstance(target_ids, list) or len(target_ids) == 0:
                return True
            return scoped_id in target_ids

        bundles = [
            b for b in bundles
            if _matches_scope(_targeting(b).get("project_ids", []), authorized_project)
            and _matches_scope(_targeting(b).get("tenant_ids", []), authorized_tenant)
        ]

        # Enrich each entry with catalog and worker_state (each live worker's report read once for all)
        states = worker_states(redis_client, [b.get("bundle_id", "") for b in bundles], authorized_tenant)
        enriched = []
        for b in bundles:
            bid = b.get("bundle_id", "")
            catalog = _get_catalog(redis_client, bid, owner=authorized_tenant) or {}
            worker_state = states[bid]
            # One state for the organization; the workers behind it are the operator's.
            rollup = bundle_state(worker_state, str(b.get("bundle_version") or ""))
            enriched.append({
                **b,
                "targeting": _targeting(b),
                "catalog": _catalog_view(catalog, publisher=str(b.get("publisher") or ""),
                                         tenant=authorized_tenant or ""),
                "worker_state": worker_state if platform_admin else {},
                **rollup,
                **needs_setup(authorized_tenant, bid, catalog),
                "seats": _listed_seats(catalog, b.get("seats")),
                # The names its version depends on that the tenant does not run.
                "missing_dependencies": (missing_dependencies(redis_client, authorized_tenant, catalog)
                                         if authorized_tenant else []),
            })

        return JSONResponse({"bundles": enriched, "total": len(enriched)})
    except HTTPException:
        raise
    except Exception as e:
        raise _read_failed(e, authorized_tenant, "list bundles") from e


@router.get(
    "/{bundle_id}/status",
    summary="Poll deploy job status",
    description="Returns the current status of a deploy job and per-worker ack/fail breakdown.",
    responses={
        200: {"description": "Deploy job status"},
        401: {"description": "Unauthorized"},
        404: {"description": "Bundle or job not found"},
        409: {"description": "The tenant named is asleep; a read does not wake it"},
    },
)
async def get_deploy_status(
    bundle_id: str,
    job_id: Optional[str] = Query(None, description="deploy_job_id returned from POST /api/v1/deploy"),
    tenant_id: Optional[str] = Query(
        None,
        description=(
            "The tenant whose install to read. Omitted uses the authenticated principal's tenant. "
            "A different tenant requires global tenant access."
        ),
    ),
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """
    Poll deploy job status.

    Status values: publishing | propagating | complete | no_change | degraded | failed
    """
    authorized_tenant: Optional[str] = None
    try:
        from ....core.distributed.redis_manager import get_sync_redis_client
        from motet.core.bundles.bundle_registry_ops import _get_registry_entry

        redis_client = get_sync_redis_client()
        authorized_tenant = require_tenant_access(principal, tenant_id)
        _require_awake(authorized_tenant)
        entry = _get_registry_entry(redis_client, bundle_id, tenant_id=authorized_tenant, own=True)

        if not entry:
            raise HTTPException(
                status_code=404,
                detail=f"Bundle '{bundle_id}' is not installed for tenant '{authorized_tenant}'",
            )

        # If a job_id is provided, look up the command status from the invoker's result store
        command_status: Optional[Dict[str, Any]] = None
        if job_id:
            try:
                from ....core.workers import global_invoker
                status_result = await asyncio.to_thread(
                    getattr(global_invoker, "get_command_status", lambda _: None), job_id
                )
                if status_result:
                    command_status = status_result
            except Exception:
                pass  # command status optional; proceed with cached entry

        from motet.core.bundles.bundle_catalog import _get_catalog, _get_worker_state
        from motet.core.bundles.registry_views import bundle_state
        catalog = _get_catalog(redis_client, bundle_id, owner=authorized_tenant) or {}
        worker_state = _get_worker_state(redis_client, bundle_id, tenant_id=authorized_tenant)
        rollup = bundle_state(worker_state, str(entry.get("bundle_version") or ""))
        if not is_platform_admin(principal):
            worker_state = {}  # the workers behind an install are the operator's
        targeting_raw = entry.get("targeting", {})
        targeting = json.loads(targeting_raw) if isinstance(targeting_raw, str) and targeting_raw else (targeting_raw or {})

        return JSONResponse({
            "bundle_id": bundle_id,
            "bundle_version": entry.get("bundle_version", ""),
            "bundle_ref": entry.get("bundle_ref", ""),
            "manifest_version": entry.get("manifest_version", ""),
            "tenant_id": entry.get("owner", ""),
            "publisher": entry.get("publisher", ""),
            "shared": bool(entry.get("shared")),
            "follow": entry.get("follow", ""),
            "status": entry.get("status") or "complete",
            "deployed_at": entry.get("deployed_at", ""),
            "targeting": targeting,
            "deploy_job_id": job_id or entry.get("deploy_job_id", ""),
            "command_status": command_status,
            "catalog": _catalog_view(catalog, publisher=str(entry.get("publisher") or ""),
                                     tenant=authorized_tenant or ""),
            "worker_state": worker_state,
            **rollup,
        })
    except HTTPException:
        raise
    except Exception as e:
        raise _read_failed(e, authorized_tenant, f"get the status of {bundle_id}") from e


@router.post(
    "/{bundle_id}/propagate",
    summary="Have the owners' workers converge on their installed version again",
    description=(
        "Have the live workers of the bundle's owners converge on the version each has installed again. "
        "Does not re-fetch or re-lint. Returns 202 with a new deploy_job_id."
    ),
    status_code=202,
    responses={
        202: {"description": "Propagation job accepted"},
        401: {"description": "Unauthorized"},
        404: {"description": "Bundle not found"},
        422: {"description": "Refused by the deploy command, with its reason"},
        500: {"description": "Propagation failed, with its reason"},
    },
)
async def propagate_bundle_endpoint(
    bundle_id: str,
    tenant_id: Optional[str] = Query(
        None,
        description=(
            "Act on this tenant's install only. Omitted acts on every owner that has the bundle installed. "
            "A different tenant than the caller's requires global tenant access."
        ),
    ),
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """Retry bundle reload on failed/skipped workers without re-fetching."""
    from motet.core.bundles.deploy import propagate_bundle
    from motet.core.bundles.deploy_models import PropagateBundleData

    data = PropagateBundleData(bundle_id=bundle_id, tenant_ids=_tenants_named(principal, tenant_id))
    try:
        command = _make_command(propagate_bundle, data, conversation_id="", principal=principal)
        result = await _invoke_async(command)
        data_out = _command_data(result, operation="Propagation")

        return JSONResponse(
            status_code=202,
            content={
                "deploy_job_id": command.command_id,
                "bundle_id": bundle_id,
                "status": data_out.get("deploy_status") or data_out.get("status", "propagating"),
                "acked_workers": data_out.get("acked_workers", []),
                "failed_workers": data_out.get("failed_workers", []),
                "pending_workers": data_out.get("pending_workers", []),
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("propagate_bundle_failed", bundle_id=bundle_id, error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Propagation failed: {e}")


class DeclaredSchedulesRequest(BaseModel):
    """The organization's choices for an installed app package's declared schedules."""

    project: Optional[str] = Field(default=None, description="The project they run in; kept when omitted, default "
                                   "when empty", json_schema_extra={"example": "prod"})
    overrides: Optional[Dict[str, Dict[str, Any]]] = Field(
        default=None,
        description="By schedule name: cron or interval_seconds, timezone, paused; replaces the organization's "
                    "earlier overrides, kept when omitted",
        json_schema_extra={"example": {"weekly-report": {"paused": True}}})


def _declared_schedules_view(tenant: str, bundle_id: str) -> Dict[str, Any]:
    """An installed app package's declared schedules for the organization: each as the package declares it, the
    organization's override, and its schedule's status and next run."""
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.bundle_catalog import _get_catalog
    from motet.core.bundles.declared_schedules import declared_rows
    from motet.core.distributed.redis_manager import get_sync_redis_client

    client = get_sync_redis_client()
    install = registry.get_install(client, tenant, bundle_id)
    if install is None:
        raise HTTPException(status_code=404, detail=f"{tenant!r} does not run {bundle_id!r}")
    catalog = _get_catalog(client, bundle_id, owner=tenant) or {}
    rows = declared_rows(tenant, bundle_id)
    schedules = []
    for declared in catalog.get("schedules") or []:
        row = rows.get(declared["name"])
        schedules.append({
            **declared, "override": dict(install.schedule_overrides.get(declared["name"]) or {}),
            "schedule_id": row.schedule_id if row else None,
            "status": str(getattr(row.status, "value", row.status)) if row else "missing",
            "next_run": row.next_execution_at.isoformat() if row and row.next_execution_at else None,
        })
    return {"bundle_id": bundle_id, "tenant_id": tenant, "project": install.schedules_project or "default",
            "schedules": schedules}


@router.get(
    "/{bundle_id}/schedules",
    summary="List an installed app package's declared schedules for the organization",
    responses={200: {"description": "Each declared schedule, its override and its schedule"},
               403: {"description": "Not an admin, or another tenant named"},
               404: {"description": "The organization does not run the package"}},
)
async def get_declared_schedules(
    bundle_id: str,
    tenant_id: Optional[str] = Query(None, description="The organization; a tenant's admin acts for its own"),
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """The package's schedules as it declares them, with the organization's project and overrides and each
    schedule's status and next run."""
    scope = _deploy_scope(principal, tenant_id)
    if not scope:
        raise HTTPException(status_code=422, detail="Name the organization (tenant_id)")
    return JSONResponse(await asyncio.to_thread(_declared_schedules_view, scope, bundle_id))


@router.put(
    "/{bundle_id}/schedules",
    summary="Set the organization's project and overrides for an app package's declared schedules",
    responses={200: {"description": "Saved, and the schedules made to match"},
               403: {"description": "Not an admin, or another tenant named"},
               422: {"description": "An override names a schedule the package does not declare, a field other "
                                    "than the timing or paused, or a timing that is not valid"},
               500: {"description": "The change failed, with its reason"}},
)
async def set_declared_schedules_endpoint(
    bundle_id: str,
    req: DeclaredSchedulesRequest,
    tenant_id: Optional[str] = Query(None, description="The organization; a tenant's admin acts for its own"),
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """Keep the organization's choices on its install and recreate, pause or resume its schedules to match. The
    target, data and run_as stay the publisher's."""
    from motet.core.bundles.deploy import set_declared_schedules
    from motet.core.bundles.deploy_models import DeclaredSchedulesData

    scope = _deploy_scope(principal, tenant_id)
    if not scope:
        raise HTTPException(status_code=422, detail="Name the organization (tenant_id)")
    data = DeclaredSchedulesData(bundle_id=bundle_id, tenant_id=scope, project=req.project, overrides=req.overrides)
    try:
        result = await _invoke_async(_make_command(set_declared_schedules, data, conversation_id="",
                                                   principal=principal))
        out = _command_data(result, operation="Schedules")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("set_declared_schedules_failed", bundle_id=bundle_id, tenant_id=scope, error=str(e),
                     exc_info=True)
        raise HTTPException(status_code=500, detail=f"Schedules failed: {e}")
    return JSONResponse({**await asyncio.to_thread(_declared_schedules_view, scope, bundle_id),
                         "reconciled": out.get("reconciled")})


def _catalog_view(catalog: Dict[str, Any], *, publisher: str, tenant: str) -> Dict[str, Any]:
    """An installed version's catalog as the listing and the status answer show it: its names, its ``exec`` block,
    permissions, dependencies, secrets, its network (a skills bundle's, or the hosts a tools bundle declares
    for its code) and its skills' workspace for ``tenant``."""
    from motet.core.bundles.exec_approval import permissions_view, version_network_view, version_size_class_view
    from motet.core.bundles.hosting import version_process, version_runtime

    return {
        "type": catalog.get("type", ""),
        "namespace": catalog.get("namespace", ""),
        "commands": catalog.get("commands", []),
        "tools": catalog.get("tools", []),
        "workflows": catalog.get("workflows", []),
        "agents": catalog.get("agents", []),
        "mcp_servers": catalog.get("mcp_servers", []),
        "model_ids": catalog.get("model_ids", []),
        "skills": catalog.get("skills", []),
        # The exec image pinning block (image, digest, tier, requirements hash) a deployed bundle pulls at run
        # time; an empty dict when the bundle declared no config/exec.yaml, so the shape is stable.
        "exec": catalog.get("exec", {}),
        "bundle_version": catalog.get("bundle_version", ""),
        "permissions": permissions_view(catalog.get("permissions") or {}, tenant),
        "depends_on": list(catalog.get("depends_on") or []),
        "depends_on_versions": catalog.get("depends_on_versions"),
        "secrets": list(catalog.get("secrets") or []),
        "network": version_network_view(catalog, publisher=publisher, tenant=tenant),
        "workspace": version_size_class_view(catalog),
        "runtime": version_runtime(catalog),
        **version_process(catalog),
    }


def _listed_seats(catalog: Dict[str, Any], seats: Any) -> Optional[Dict[str, Any]]:
    """What a listing row shows of a package's seats: the class and, for a tools package, the count that run; None for
    an app."""
    from motet_sdk.bundle_types import TYPE_TOOLS

    from motet.core.bundles.seat_settings import effective_seat_count, effective_seat_size

    size = effective_seat_size(catalog, seats if isinstance(seats, dict) else None)
    if not size:
        return None
    out: Dict[str, Any] = {"size_class": size}
    if str(catalog.get("type") or "") == TYPE_TOOLS:
        out["count"] = max(1, effective_seat_count(catalog, seats if isinstance(seats, dict) else None))
    return out


def _bundle_seats_view(tenant: str, bundle_id: str) -> Dict[str, Any]:
    """An installed package's seats for the organization: the class and count that run, its choice, the version's
    minimum and the plan's caps (``seat_settings.seats_view``)."""
    from motet.core.bundles.seat_settings import installed_catalog, plan_caps, seats_view
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.distributed.tenant_valkey_sleep import waking

    # The organization named, which may not be the caller's (a platform admin's): its Valkey wakes for the read.
    with waking(tenant):
        install, catalog = installed_catalog(get_sync_redis_client(), tenant, bundle_id)
    if install is None or catalog is None:
        raise HTTPException(status_code=404, detail=f"{tenant!r} does not run {bundle_id!r}")
    view = seats_view(catalog, install.seats, plan_caps(tenant))
    if view is None:
        raise HTTPException(status_code=422, detail=f"{bundle_id!r} is an app bundle: it has no seats")
    return {"bundle_id": bundle_id, "tenant_id": tenant, **view}


@router.get(
    "/{bundle_id}/seats",
    summary="Show the size class and seat count an installed package runs on for the organization",
    responses={200: {"description": "The class and count that run, the organization's choice, the minimum and the "
                                    "plan's caps"},
               403: {"description": "Not an admin, or another tenant named"},
               404: {"description": "The organization does not run the package"},
               422: {"description": "An app bundle, which has no seats"}},
)
async def get_bundle_seats(
    bundle_id: str,
    tenant_id: Optional[str] = Query(None, description="The organization; a tenant's admin acts for its own"),
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """The package's seats as they run for the organization, and what it may choose."""
    scope = _deploy_scope(principal, tenant_id)
    if not scope:
        raise HTTPException(status_code=422, detail="Name the organization (tenant_id)")
    return JSONResponse(await asyncio.to_thread(_bundle_seats_view, scope, bundle_id))


@router.put(
    "/{bundle_id}/seats",
    summary="Set the size class and seat count an installed package runs on for the organization",
    responses={200: {"description": "Saved; an MCP server's instances start over on the new class "
                                    "(instances_restarted)"},
               403: {"description": "Not an admin, or another tenant named"},
               422: {"description": "A class below the version's minimum or above the plan, or a count above its "
                                    "max_seats or the plan's most"},
               500: {"description": "The change failed, with its reason"}},
)
async def set_bundle_seats_endpoint(
    bundle_id: str,
    req: BundleSeatsRequest,
    tenant_id: Optional[str] = Query(None, description="The organization; a tenant's admin acts for its own"),
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """Keep the organization's seat choice on its install without a publish. An MCP server's running seats are
    ended and its next call starts one on the new class; a skill's workspace takes it at its next
    start."""
    from motet.core.bundles.deploy import set_bundle_seats
    from motet.core.bundles.deploy_models import BundleSeatsData

    scope = _deploy_scope(principal, tenant_id)
    if not scope:
        raise HTTPException(status_code=422, detail="Name the organization (tenant_id)")
    data = BundleSeatsData(bundle_id=bundle_id, tenant_id=scope, size_class=req.size_class, count=req.count)
    try:
        result = await _invoke_async(_make_command(set_bundle_seats, data, conversation_id="", principal=principal))
        out = _command_data(result, operation="Seats")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("set_bundle_seats_failed", bundle_id=bundle_id, tenant_id=scope, error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Seats failed: {e}")
    return JSONResponse({**await asyncio.to_thread(_bundle_seats_view, scope, bundle_id),
                         "instances_restarted": bool(out.get("instances_restarted"))})


@router.post(
    "/{bundle_id}/rollback",
    summary="Rollback a bundle to a prior version",
    description=(
        "Install a stored package version again, identified by bundle_version (its content version). "
        "Skips fetch and lint — artifact was already validated at original deploy time. "
        "Returns 202 with a new deploy_job_id."
    ),
    status_code=202,
    responses={
        202: {"description": "Rollback job accepted"},
        401: {"description": "Unauthorized"},
        404: {"description": "Bundle or version not found in artifact store"},
        422: {"description": "bundle_version required, or the rollback refused with its reason"},
        500: {"description": "Rollback failed, with its reason"},
    },
)
async def rollback_bundle_endpoint(
    bundle_id: str,
    req: RollbackRequest,
    tenant_id: Optional[str] = Query(
        None,
        description=(
            "Act on this tenant's install only. Omitted acts on every owner that has the bundle installed. "
            "A different tenant than the caller's requires global tenant access."
        ),
    ),
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """Roll back a bundle to a specific previously-deployed version."""
    from motet.core.bundles.deploy import rollback_bundle
    from motet.core.bundles.deploy_models import RollbackBundleData

    data = RollbackBundleData(bundle_id=bundle_id, bundle_version=req.bundle_version,
                              tenant_ids=_tenants_named(principal, tenant_id), publisher=req.publisher)
    try:
        command = _make_command(rollback_bundle, data, conversation_id="", principal=principal)
        result = await _invoke_async(command)
        data_out = _command_data(result, operation="Rollback")

        return JSONResponse(
            status_code=202,
            content={
                "deploy_job_id": command.command_id,
                "bundle_id": bundle_id,
                "bundle_version": req.bundle_version,
                "status": data_out.get("deploy_status") or data_out.get("status", "propagating"),
                "acked_workers": data_out.get("acked_workers", []),
                "failed_workers": data_out.get("failed_workers", []),
                "pending_workers": data_out.get("pending_workers", []),
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("rollback_bundle_failed", bundle_id=bundle_id, error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Rollback failed: {e}")


@router.delete(
    "/{bundle_id}",
    summary="Undeploy a bundle",
    description=(
        "Uninstall a bundle for one tenant, or for every owner that has it installed: unload it from "
        "their workers, remove their installs, and cancel the schedules that referenced it. An installed "
        "package that names it in depends_on refuses the uninstall (422, naming it) unless with_dependents "
        "is true, which uninstalls those packages too (removed_with). Returns 202."
    ),
    status_code=202,
    responses={
        202: {"description": "Undeploy job accepted"},
        401: {"description": "Unauthorized"},
        404: {"description": "Bundle not found"},
        422: {"description": "Refused by the deploy command, with its reason (other packages depend on it, named)"},
        500: {"description": "Undeploy failed, with its reason"},
    },
)
async def undeploy_bundle_endpoint(
    bundle_id: str,
    tenant_id: Optional[str] = Query(
        None,
        description=(
            "Act on this tenant's install only. Omitted acts on every owner that has the bundle installed. "
            "A different tenant than the caller's requires global tenant access."
        ),
    ),
    publisher: Optional[str] = Query(
        None, description="Act only on the owners that run this publisher's package under the name",
    ),
    with_dependents: bool = Query(
        False, description="Also uninstall the installed packages that depend on it, and those that depend on them",
    ),
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """Undeploy a bundle from all targeted workers."""
    from motet.core.bundles.deploy import undeploy_bundle
    from motet.core.bundles.deploy_models import UndeployBundleData

    data = UndeployBundleData(bundle_id=bundle_id, tenant_ids=_tenants_named(principal, tenant_id),
                              publisher=publisher or "", with_dependents=with_dependents)
    try:
        command = _make_command(undeploy_bundle, data, conversation_id="", principal=principal)
        result = await _invoke_async(command)
        data_out = _command_data(result, operation="Undeploy")

        return JSONResponse(
            status_code=202,
            content={
                "deploy_job_id": command.command_id,
                "bundle_id": bundle_id,
                "status": data_out.get("deploy_status") or data_out.get("status", "undeployed"),
                "removed_with": data_out.get("removed_with", []),
                "acked_workers": data_out.get("acked_workers", []),
                "failed_workers": data_out.get("failed_workers", []),
                "pending_workers": data_out.get("pending_workers", []),
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("undeploy_bundle_failed", bundle_id=bundle_id, error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Undeploy failed: {e}")


@router.get(
    "/{bundle_id}/package",
    summary="A seat fetches its tenant's package of a bundle",
    description=(
        "Returns the bytes of a package version from the registry of the seat's tenant. "
        "Authenticated by the seat's vault lease: a seat holds no object storage credentials. "
        "A bundle seat may fetch only its own bundle."
    ),
    response_class=Response,
    responses={
        200: {"description": "The package (tar.gz); X-Motet-Package-Sha256 carries its SHA-256",
              "content": {"application/gzip": {}}},
        401: {"description": "No valid seat lease"},
        403: {"description": "A bundle seat asked for another bundle"},
        404: {"description": "The seat's tenant has no such package version"},
        500: {"description": "The package is stored but does not decrypt (code record_unreadable), "
                             "or its bytes do not match the published SHA-256"},
    },
)
async def get_bundle_package(
    bundle_id: str,
    bundle_version: str = Query(..., description="The content version of the package", min_length=1, max_length=128),
    principal: Principal = Depends(get_seat_lease_principal),
) -> Response:
    """Serve a package version to a seat of the tenant whose registry holds it."""
    from ....core.distributed.redis_manager import get_sync_redis_client
    from motet.core.bundles import bundle_registry as registry

    own_bundle = lease_bundle_id(principal)
    if own_bundle is not None and own_bundle != bundle_id:
        logger.warning("bundle_package_refused", seat=principal.id, tenant_id=principal.tenant_id,
                       bundle_id=bundle_id, seat_bundle=own_bundle)
        raise HTTPException(status_code=403, detail="A bundle seat fetches only its own bundle's package")
    tenant = normalize_tenant_id(principal.tenant_id)
    if not tenant:
        raise HTTPException(status_code=403, detail="The seat's lease names no tenant")
    try:
        record, data = await asyncio.to_thread(
            registry.served_package, get_sync_redis_client(), tenant, bundle_id, bundle_version)
    except registry.BundleRegistryError as e:
        logger.error("bundle_package_fetch_failed", seat=principal.id, tenant_id=tenant, bundle_id=bundle_id,
                     bundle_version=bundle_version, error=str(e), details=e.details)
        raise HTTPException(status_code=500, detail=str(e))
    except RecordUnreadable as e:
        # The package is there and does not open: never answer 404, or the seat tries the next owner.
        logger.error("bundle_package_unreadable", seat=principal.id, tenant_id=tenant, bundle_id=bundle_id,
                     bundle_version=bundle_version, error=str(e))
        raise public_http_error(public_error(PublicErrorCode.RECORD_UNREADABLE))
    if record is None or data is None:
        raise HTTPException(
            status_code=404,
            detail=f"Tenant '{tenant}' has no package of '{bundle_id}' at version '{bundle_version}'",
        )
    logger.info("bundle_package_served", seat=principal.id, tenant_id=tenant, bundle_id=bundle_id,
                bundle_version=bundle_version, bytes=len(data))
    return Response(content=data, media_type="application/gzip",
                    headers={"X-Motet-Package-Sha256": record.artifact_sha256})


@router.get(
    "/{bundle_id}/history",
    summary="Deploy history for a bundle",
    description=(
        "Returns what happened to a bundle in a tenant's registry: installs, upgrades and uninstalls (most recent "
        "last), and ``principals``: the name and email the directory knows for each entry's ``by``."
    ),
    responses={
        200: {"description": "Deploy history, with the people its entries name"},
        401: {"description": "Unauthorized"},
        404: {"description": "Bundle not found"},
        409: {"description": "The tenant named is asleep; a read does not wake it"},
    },
)
async def get_bundle_history(
    bundle_id: str,
    tenant_id: Optional[str] = Query(
        None,
        description=(
            "The tenant whose install to read. Omitted uses the authenticated principal's tenant. "
            "A different tenant requires global tenant access."
        ),
    ),
    principal: Principal = Depends(get_current_principal),
) -> JSONResponse:
    """Return deploy history entries for a bundle, with a name for each person an entry names."""
    tenant: Optional[str] = None
    try:
        from ....core.distributed.redis_manager import get_sync_redis_client
        from motet.core.bundles.bundle_registry_ops import _get_bundle_history
        from ..shared.principals import resolve_principals

        redis_client = get_sync_redis_client()
        tenant = require_tenant_access(principal, tenant_id)
        _require_awake(tenant)
        history = _get_bundle_history(redis_client, bundle_id, tenant_id=tenant)
        names = await resolve_principals([tenant] if tenant else None, (row.get("by") for row in history))

        return JSONResponse({
            "bundle_id": bundle_id, "history": history, "total": len(history),
            "principals": {pid: label.model_dump(mode="json") for pid, label in names.items()},
        })
    except HTTPException:
        raise
    except Exception as e:
        raise _read_failed(e, tenant, f"get the history of {bundle_id}") from e
