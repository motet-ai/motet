"""
Motet - Workflows API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-20

Description:
    Workflow management API for the Motet distributed framework.
    Provides REST API endpoints for validating and registering LLM/API-authored
    workflow definitions, executing and listing registered workflows,
    enumerating paused runs, resuming checkpoints (issue #149), and operator
    pause/cancel of running or paused runs.

Dependencies:
    - fastapi: Web framework for REST API
    - motet.core.workflow: Workflow execution and registry
    - motet.core.workflow.builder: Shared validate/register/share/unregister pipeline
    - motet.core.tenancy.tenant_registry: a project's workflow_sharing setting
    - motet.core.commands.builtin.workflow: distributed resume / list / control

Usage:
    from motet.interfaces.api.v1.workflows import router

    # Include in FastAPI app
    app.include_router(router)

Notes:
    - GET /api/v1/workflows accepts optional tenant_id / project_id (Manage
      selector) and stamps that tenant on core.workflow_list. Omitted means
      All Tenants / All projects; the API then also merges every targeted
      bundle-catalog workflow. A foreign tenant requires global access.
    - GET /api/v1/workflows?mine=true lists only the user.* workflows the
      caller authored in its tenant (Chat Explorer's Automations view), each
      with its project and whether it is shared, the ones DELETE
      /{workflow_id} and POST /{workflow_id}/share let it act on
    - POST /validate and /register share the core.workflow_builder pipeline;
      a registered workflow is the caller's own (``user.<handle>.<name>``)
      and personal until shared. Every builder route (validate, register, export, unregister,
      share) runs the builder in a worker thread: it reads and writes the
      tenant's catalog and discovery source with blocking Valkey calls
    - POST /{workflow_id}/share shares it with the project it was registered
      in, or stops, under that project's ``workflow_sharing`` (from the
      catalog), with the audit row first
    - DELETE /{workflow_id} unregisters user.* definitions only: the
      author's own, or anyone's for a tenant admin
    - GET /api/v1/workflows/runs lists the caller's own paused runs. The
      organization's admin lists, reads, watches, pauses and cancels any
      person's run in the project (the admin's requests go out as the
      internal ``core.workflow_runs_list_all`` and
      ``core.workflow_run_control_any``); only a run's own person resumes it
    - Resume uses the same tagged payload as resume_workflow (kind union)
    - POST.../pause and.../cancel are cooperative for running runs
    - POST /execute runs the body's ``steps``: each has a YAML step's fields
      (``WorkflowStep.from_dict``; ``command_type`` required), and a step that
      names an unknown command is refused with 400 before a task exists.
    - POST /execute takes ``wait: false`` (202 with the task id and its
      stream and result URLs) or ``Accept: text/event-stream`` (the task's
      stream: task_created, workflow_step frames, task_end); see
      ``shared.task_start``
    - GET /runs/{id}/events follows a run across its tasks (frame ids
      ``{task_id}:{entry_id}``; ``follow=true`` waits through a pause for
      the resume's task); see ``shared.task_stream_sse.workflow_run_frames``
    - Part of Phase 2: API Organization and URL Standardization
"""

from motet.core.distributed.tenant_keys import normalize_tenant_id
from typing import Any, Dict, List, Optional, TypedDict

import asyncio
import uuid

import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Body, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..shared.auth import get_current_principal, is_tenant_admin, require_tenant_access
from ..shared.identity import get_principal_context
from ..shared.scope import (
    ManageAppScope,
    authorize_manage_app_scope,
    get_manage_app_scope,
    targeting_allows_scope,
)
from ....core.types import Principal

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/workflows", tags=["workflows"])


def _steps_from_request(raw_steps: List[Dict[str, Any]]) -> List[Any]:
    """The request's steps as ``WorkflowStep``s; 400 when one is not a step or names a command no step may run.

    A step has the fields of a YAML step (``WorkflowStep.from_dict``), so the
    same definition runs from a file, the builder or this route. The check
    runs here, before the task exists, so a watcher never sees a run whose
    only event is a step that could never start.
    """
    from ....core.commands.public_errors import PublicErrorCode, public_error
    from ....core.workflow import WorkflowStep
    from ....core.workflow.utils import step_command
    from ..shared.errors import PublicHTTPException

    def refuse(message: str) -> PublicHTTPException:
        return PublicHTTPException(public_error(PublicErrorCode.INVALID_REQUEST, message=message))

    steps: List[WorkflowStep] = []
    for index, step_data in enumerate(raw_steps):
        if not isinstance(step_data, dict):
            raise refuse(f"steps[{index}] must be an object with command_type and command_data.")
        step_id = str(step_data.get("step_id") or f"step{index + 1}")
        command_type = str(step_data.get("command_type") or "").strip()
        if not command_type:
            raise refuse(f"Step '{step_id}' has no command_type.")
        try:
            step_command(command_type)
        except ValueError as exc:
            raise refuse(f"Step '{step_id}': {exc}") from exc
        try:
            steps.append(WorkflowStep.from_dict({**step_data, "step_id": step_id, "name": step_data.get("name") or step_id}))
        except (TypeError, ValueError) as exc:
            raise refuse(f"Step '{step_id}' is not a valid step: {exc}") from exc
    return steps


class WorkflowExecuteRequest(BaseModel):
    """Request model for executing a workflow."""
    workflow_id: str = Field(
        ...,
        description="Workflow ID to execute",
        json_schema_extra={"example": "wf-123456"}
    )
    workflow_name: str = Field(
        ...,
        description="Workflow name",
        json_schema_extra={"example": "Data Processing Workflow"}
    )
    steps: List[Dict[str, Any]] = Field(
        ...,
        description=(
            "The workflow's steps, each with the fields of a YAML step: `command_type` (required; a core command "
            "such as `core.tool_execution` or a bundle command), `command_data`, and optionally `step_id`, `name`, "
            "`dependencies`, `execution_context` (its one key is `timeout_seconds`), `continue_on_failure`, `fallback_step_id`, `skip_condition`, "
            "`step_retry_attempts`, `foreach` and the other step controls. A step naming a command that does not "
            "exist, or one only Motet itself sends, is refused with 400 before anything runs."
        ),
        json_schema_extra={"example": [
            {
                "step_id": "time",
                "name": "Current time",
                "command_type": "core.tool_execution",
                "command_data": {"tool_name": "core.current_time", "parameters": {"timezone": "UTC"}},
                "dependencies": []
            }
        ]}
    )
    context: Optional[Dict[str, Any]] = Field(
        None,
        description="Optional execution context data",
        json_schema_extra={"example": {"user_id": "user123", "session_id": "session456"}}
    )
    wait: bool = Field(
        default=True,
        description=(
            "True (default): answer with the result when the workflow finishes. False: answer 202 at once with "
            "the task id, its stream URL and its result URL; the workflow runs on. A request with "
            "Accept: text/event-stream gets the task's stream instead, whatever this says."
        ),
        json_schema_extra={"example": False},
    )


class WorkflowResumeRequest(BaseModel):
    """Tagged resume payload mirroring ResumeWorkflowData."""

    kind: str = Field(
        default="handback_tools",
        description=(
            "Resume kind: handback_tools | elicitation | confirmation | oauth | operator."
        ),
        json_schema_extra={"example": "handback_tools"},
    )
    resume_epoch: Optional[int] = Field(
        default=None,
        description="Optional expected resume_epoch for idempotent clients.",
        json_schema_extra={"example": 0},
    )
    observations: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="Handback observations: [{tool_call_id, content}, ...].",
    )
    answers: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Elicitation answers for kind=elicitation.",
    )
    decision: Optional[str] = Field(
        default=None,
        description="approve | reject for kind=confirmation.",
    )
    edited_parameters: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Optional edited tool parameters when confirming with edits.",
    )
    auth_status: Optional[str] = Field(
        default=None,
        description="completed | failed for kind=oauth.",
    )


class WorkflowRunControlRequest(BaseModel):
    """Optional body for operator pause/cancel."""

    reason: Optional[str] = Field(
        default=None,
        description="Optional operator reason for the pause or cancel.",
        json_schema_extra={"example": "user requested stop"},
    )


class WorkflowDefinitionRequest(BaseModel):
    """YAML or structured workflow document for validate/register."""

    yaml: Optional[str] = Field(
        default=None,
        description="Workflow document in bundle workflows/*.yaml shape",
        json_schema_extra={
            "example": (
                "workflow_id: competitor_brief\n"
                "name: Competitor brief\n"
                "required_inputs: [topic]\n"
                "steps:\n"
                "  search:\n"
                "    step_id: search\n"
                "    command_type: core.tool_execution\n"
                "    command_data:\n"
                "      tool_name: core.math_eval\n"
                "      parameters: {expression: '1+1'}\n"
                "    dependencies: []\n"
            )
        },
    )
    workflow: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Structured workflow object matching Workflow.from_dict",
    )
    workflow_id: Optional[str] = Field(
        default=None,
        description="Optional id override (rewritten to user.<owner>.<local>)",
        json_schema_extra={"example": "competitor_brief"},
    )
    replace: bool = Field(
        default=False,
        description="Allow overwrite of an existing user.* workflow on register",
        json_schema_extra={"example": False},
    )


def _builder_http_result(result: Any, *, success_status: int = 200) -> Any:
    """Map BuilderResult to a FastAPI response or HTTPException."""
    from fastapi.responses import JSONResponse

    payload = result.to_dict()
    if result.ok:
        if success_status == 200:
            return payload
        return JSONResponse(status_code=success_status, content=payload)

    codes = {e.code for e in result.errors}
    if "not_found" in codes:
        status = 404
    elif codes & {
        "unregister_denied",
        "replace_denied",
        "ownership_denied",
        "share_denied",
    }:
        status = 403
    elif codes & {"already_exists", "no_project"}:
        status = 409
    elif "setting_unknown" in codes:
        status = 503
    else:
        status = 400
    raise HTTPException(status_code=status, detail=payload)


class _CallerIds(TypedDict):
    """The builder's keyword arguments that name its caller."""

    principal_id: str
    tenant_id: str
    project_id: str


def _caller_ids(principal: Principal) -> _CallerIds:
    """The builder's caller: the principal, its tenant and the project the request acts in."""
    project_id, tenant_id, principal_id = get_principal_context(principal)
    return {"principal_id": principal_id, "tenant_id": tenant_id, "project_id": project_id}


@router.post(
    "/validate",
    summary="Validate a workflow definition",
    description=(
        "Parse a YAML/JSON workflow document with the shared workflow builder "
        "pipeline (allowlist, and the caller's own user.<handle>. namespace). Does not register or execute."
    ),
    response_description="Normalized workflow summary or structured errors",
    responses={
        200: {"description": "Definition is valid"},
        400: {"description": "Validation failed"},
        401: {"description": "Unauthorized"},
    },
)
async def validate_workflow_definition(
    req: WorkflowDefinitionRequest = Body(...),
    principal: Principal = Depends(get_current_principal),
):
    """Dry-run parse and allowlist checks for an authored workflow."""
    from ....core.workflow.builder import run_workflow_builder

    result = await asyncio.to_thread(
        run_workflow_builder,
        mode="validate",
        yaml_text=req.yaml,
        workflow_dict=req.workflow,
        workflow_id=req.workflow_id,
        motet=None,
        **_caller_ids(principal),
    )
    return _builder_http_result(result)


@router.post(
    "/register",
    summary="Register a workflow definition",
    description=(
        "Validate and register a workflow as the caller's own user.<handle>.<name> definition, callable "
        "as workflow_<id>. It is personal: only its author lists, finds and runs it, in any project, until "
        "they share it with the project it was registered in (POST /{workflow_id}/share). Persists to the "
        "tenant's workflow catalog, where every worker reads it."
    ),
    response_description="Registered workflow id and tool_name",
    responses={
        200: {"description": "Workflow registered"},
        400: {"description": "Validation failed"},
        401: {"description": "Unauthorized"},
        403: {"description": "An id naming another author, or a replace of another's or of a shared workflow"},
        409: {"description": "Workflow id already exists"},
    },
)
async def register_workflow_definition(
    req: WorkflowDefinitionRequest = Body(...),
    principal: Principal = Depends(get_current_principal),
):
    """Register the caller's own user.* workflow from YAML or JSON, personal until shared."""
    from ....core.workflow.builder import run_workflow_builder

    result = await asyncio.to_thread(
        run_workflow_builder,
        mode="register",
        yaml_text=req.yaml,
        workflow_dict=req.workflow,
        workflow_id=req.workflow_id,
        replace=bool(req.replace),
        motet=None,
        side="api",
        **_caller_ids(principal),
    )
    return _builder_http_result(result)


@router.get(
    "/{workflow_id}/export",
    summary="Export a user.* workflow as bundle YAML",
    description="Promote-friendly YAML for copying into a bundle workflows/ directory.",
    responses={
        200: {"description": "Bundle-shaped YAML"},
        403: {"description": "Ownership denied"},
        404: {"description": "Workflow not found"},
    },
)
async def export_workflow_definition(
    workflow_id: str,
    principal: Principal = Depends(get_current_principal),
):
    """Export a registered user workflow as bundle-authoring YAML."""
    from ....core.workflow.builder import run_workflow_builder

    result = await asyncio.to_thread(
        run_workflow_builder,
        mode="export",
        workflow_id=workflow_id,
        motet=None,
        **_caller_ids(principal),
    )
    return _builder_http_result(result)


@router.delete(
    "/{workflow_id}",
    summary="Unregister a user.* workflow definition",
    description=(
        "Remove a registered user.* workflow from the tenant's catalog. Its author "
        "removes their own; a tenant admin removes anyone's. Core and bundle ids are refused."
    ),
    responses={
        200: {"description": "Workflow unregistered"},
        403: {"description": "Not a user.* workflow, or another member's shared workflow"},
        404: {"description": "Workflow not found, or another member's personal workflow"},
        401: {"description": "Unauthorized"},
    },
)
async def unregister_workflow_definition(
    workflow_id: str,
    principal: Principal = Depends(get_current_principal),
):
    """Unregister a user.* workflow definition (not a run cancel)."""
    from ....core.workflow.builder import run_workflow_builder

    result = await asyncio.to_thread(
        run_workflow_builder,
        mode="unregister",
        workflow_id=workflow_id,
        motet=None,
        is_admin=is_tenant_admin(principal, principal.tenant_id),
        **_caller_ids(principal),
    )
    return _builder_http_result(result)


class WorkflowShareRequest(BaseModel):
    """Share an authored workflow with its project, or stop sharing it."""

    shared: bool = Field(..., description="True shares the workflow with the project it was registered in; "
                                          "false stops sharing it", json_schema_extra={"example": True})


class WorkflowShareResponse(BaseModel):
    """An authored workflow's share state after the request."""

    workflow_id: str = Field(..., description="The workflow", json_schema_extra={"example": "user.k3x9q2a1.brief"})
    shared: bool = Field(..., description="Whether everyone working in the project can now list, find and run it",
                         json_schema_extra={"example": True})
    project_id: str = Field(..., description="The project it is shared with (the one it was registered in)",
                            json_schema_extra={"example": "default"})
    changed: bool = Field(..., description="False when it was already in that state (nothing was recorded)",
                          json_schema_extra={"example": True})


@router.post(
    "/{workflow_id}/share",
    response_model=WorkflowShareResponse,
    summary="Share an authored workflow with its project, or stop sharing it",
    responses={
        200: {"description": "The workflow's share state"},
        403: {"description": "The project's workflow sharing setting does not let the caller share, or the "
                             "workflow is another member's"},
        404: {"description": "No such workflow the caller can see"},
        409: {"description": "The workflow names no project to share with"},
        503: {"description": "The project's setting could not be read; try again"},
    },
)
async def share_workflow_definition(
    workflow_id: str,
    req: WorkflowShareRequest,
    principal: Principal = Depends(get_current_principal),
) -> WorkflowShareResponse:
    """Share the caller's workflow with the project it was registered in, or stop sharing it.

    Everyone working in that project can then list, find and run it; tool
    search and its description say who shared it. The author shares it when
    the project's ``workflow_sharing`` is ``members``, or when it is
    ``admins`` and they are a tenant admin; nobody shares when it is ``off``.
    The author or a tenant admin may stop sharing it whatever the setting.
    Each change is recorded in the audit log before it is made.
    """
    from ....core.security.principal_directory import principal_label
    from ....core.tenancy.tenant_registry import TenantRegistry
    from ....core.workflow.builder import run_workflow_builder

    labels = principal_label(principal)

    def _share() -> Any:
        return run_workflow_builder(
            mode="share",
            workflow_id=workflow_id,
            shared=req.shared,
            motet=None,
            sharer_name=labels[0] or labels[1] or None,
            is_admin=is_tenant_admin(principal, principal.tenant_id),
            sharing_for=lambda tenant, project: TenantRegistry().get_project(tenant, project).workflow_sharing,
            side="api",
            **_caller_ids(principal),
        )

    payload = _builder_http_result(await asyncio.to_thread(_share))
    return WorkflowShareResponse(workflow_id=payload["workflow_id"], shared=payload["shared"],
                                 project_id=payload["project_id"], changed=payload["changed"])


@router.post(
    "/execute",
    summary="Execute a workflow",
    description=(
        "Run the given steps as a workflow. By default it answers with the result when the workflow finishes; "
        "with wait: false it answers 202 at once with the task id and its stream and result URLs; with "
        "Accept: text/event-stream it answers with the task's stream (task_created, workflow_step frames, end)."
    ),
    response_description="Workflow execution result",
    responses={
        200: {"description": "The workflow's result; with Accept: text/event-stream, the task's stream",
              "content": {"text/event-stream": {}}},
        202: {"description": "wait: false — started; task_id, command_id, stream_url and result_url"},
    },
)
async def execute_workflow(
    request: Request,
    req: WorkflowExecuteRequest = Body(...),
    principal: Principal = Depends(get_current_principal),
):
    """Execute a workflow using the distributed workflow system."""
    try:
        from ....core.workers import global_invoker
        from ....core.workflow import Workflow

        workflow = Workflow(
            workflow_id=req.workflow_id,
            name=req.workflow_name,
            description=f"Workflow created via API: {req.workflow_name}",
            context=req.context or {}
        )

        for step in _steps_from_request(req.steps):
            workflow.add_step(step)

        from motet.core.commands.builtin.workflow import workflow_execution, WorkflowExecutionData

        workflow_steps = [{**step.to_dict(), "step_id": step_id} for step_id, step in workflow.steps.items()]

        workflow_data = WorkflowExecutionData(
            workflow_id=workflow.workflow_id,
            workflow_name=workflow.name,
            workflow_steps=workflow_steps,
            context=workflow.context,
            description=workflow.description
        )

        tenant_id = require_tenant_access(principal, None)
        principal_id = (principal.id or "").strip()
        workflow_command = workflow_execution(
            task_id=str(uuid.uuid4()),
            conversation_id="",
            tenant_id=tenant_id,
            principal_id=principal_id,
            data=workflow_data
        )

        from ..shared.task_start import start_without_waiting, wants_event_stream

        if not req.wait or wants_event_stream(request):
            return await start_without_waiting(workflow_command, global_invoker, request,
                                               stream=wants_event_stream(request))

        result = await asyncio.to_thread(global_invoker.execute_command, workflow_command)

        if result and result.get("status") == "completed":
            return {
                "status": "completed",
                "workflow_id": result.get("workflow_id"),
                "workflow_name": result.get("workflow_name"),
                "result": result.get("result", {}),
                "workflow_status": result.get("workflow_status", "completed")
            }
        else:
            return {
                "status": "failed",
                "error": result.get("error", "Unknown error"),
                "workflow_id": req.workflow_id
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to execute workflow", workflow_id=req.workflow_id, error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to execute workflow: {str(e)}")


def _own_workflows(principal: Principal) -> List[Dict[str, Any]]:
    """The user.* workflows ``principal`` authored in its tenant, by name."""
    from ....core.commands.context.descriptors import workflow_descriptor
    from ....core.workflow.builder import check_ownership
    from ....core.workflow.user_catalog import list_user_workflows_for_tenant

    tenant_id = normalize_tenant_id(principal.tenant_id)
    rows = [
        workflow_descriptor(workflow)
        for workflow in list_user_workflows_for_tenant(tenant_id)
        if check_ownership(workflow, principal_id=principal.id, tenant_id=tenant_id)[0]
    ]
    return sorted(rows, key=lambda row: str(row.get("name") or "").lower())


@router.get(
    "",
    summary="List registered workflows",
    description=(
        "Get registered workflow templates from core.workflow_list. Optional "
        "tenant_id / project_id apply the Manage header selector. Omitted means "
        "All Tenants / All projects (catalog rows for every targeting are merged). "
        "A foreign tenant requires global tenant access. mine=true lists only the "
        "user.* workflows the caller authored in its own tenant."
    ),
    response_description="List of registered workflows",
    responses={
        200: {"description": "Registered workflow templates"},
        401: {"description": "Unauthorized"},
        403: {"description": "Foreign tenant_id or project_id without global scope"},
    },
)
async def get_active_workflows(
    mine: bool = Query(False, description="Only the user.* workflows the caller authored in its tenant"),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
):
    """Get registered workflow templates (not paused runs — see /runs), or with ``mine`` the caller's own."""
    try:
        if mine:
            return {"registered_workflows": await asyncio.to_thread(_own_workflows, principal)}
        from motet.core.commands.builtin.workflow import workflow_list, WorkflowListData
        from motet.core.bundles.bundle_catalog import _list_all_catalogs
        from motet.core.distributed.redis_manager import get_sync_redis_client
        from ....core.workers import global_invoker

        authorized = authorize_manage_app_scope(principal, scope)
        _project_id, tenant_id, principal_id = get_principal_context(principal)

        command_data = WorkflowListData(include_steps=True)
        command = workflow_list(
            task_id=str(uuid.uuid4()),
            conversation_id="",
            data=command_data,
            tenant_id=authorized.tenant_id or tenant_id,
            project_id=authorized.project_id or _project_id,
            principal_id=principal_id,
            timeout_seconds=30,
        )
        result = await asyncio.to_thread(global_invoker.execute_command, command)

        if result.get("status") == "error":
            raise HTTPException(
                status_code=500,
                detail=f"Failed to list workflows via distributed command: {result.get('error')}",
            )

        adr_response = result.get("result", {})
        response_data = adr_response.get("data", {})
        workflows = list(response_data.get("workflows", []) or [])
        known = {
            str(row.get("workflow_id") or "")
            for row in workflows
            if isinstance(row, dict)
        }
        try:
            catalogs = _list_all_catalogs(get_sync_redis_client()) or {}
        except Exception as catalog_err:
            logger.warning("list_workflows_catalog_fetch_failed", error=str(catalog_err))
            catalogs = {}
        for bundle_id, catalog in sorted(catalogs.items()):
            if not isinstance(catalog, dict):
                continue
            targeting = catalog.get("targeting") or {}
            if not targeting_allows_scope(targeting if isinstance(targeting, dict) else {}, authorized):
                continue
            for workflow_id in catalog.get("workflows") or []:
                wid = str(workflow_id or "").strip()
                if not wid or wid in known:
                    continue
                workflows.append(
                    {
                        "workflow_id": wid,
                        "name": wid,
                        "description": f"Bundle workflow from '{bundle_id}' (catalog)",
                        "step_count": 0,
                        "source": "catalog",
                        "bundle_id": bundle_id,
                    }
                )
                known.add(wid)
        return {"registered_workflows": workflows}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to list workflows", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to list workflows: {str(e)}")


@router.get(
    "/runs",
    summary="List paused workflow runs",
    description=(
        "The caller's own paused workflow runs in the current project, newest first. The organization's admin "
        "gets every person's."
    ),
    response_description="Paused run summaries",
    responses={
        200: {"description": "The caller's paused runs in the project; every person's for the organization's admin"},
        401: {"description": "Unauthorized"},
    },
)
async def list_workflow_runs(
    status: str = Query(
        default="paused",
        description="Filter status (currently only 'paused' is supported)",
    ),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: Principal = Depends(get_current_principal),
):
    """List the caller's paused workflow runs in the project; every person's for the organization's admin."""
    try:
        from motet.core.commands.builtin.workflow import (
            workflow_runs_list,
            workflow_runs_list_all,
            WorkflowRunsListData,
        )
        from ....core.workers import global_invoker

        project_id, tenant_id, principal_id = get_principal_context(principal)
        list_runs = workflow_runs_list_all if is_tenant_admin(principal, tenant_id) else workflow_runs_list
        command = list_runs(
            task_id=str(uuid.uuid4()),
            conversation_id="",
            data=WorkflowRunsListData(status=status, limit=limit, offset=offset),
            tenant_id=tenant_id,
            principal_id=principal_id,
            project_id=project_id,
            timeout_seconds=30,
        )
        result = await asyncio.to_thread(global_invoker.execute_command, command)
        if result.get("status") == "error":
            raise HTTPException(
                status_code=500,
                detail=f"Failed to list workflow runs: {result.get('error')}",
            )
        adr = result.get("result") or {}
        data = adr.get("data") if isinstance(adr, dict) else {}
        return data or {"runs": [], "count": 0, "status": status}
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error("Failed to list workflow runs", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to list workflow runs: {str(e)}")


def _readable_run(principal: Principal, workflow_run_id: str) -> Any:
    """The run's checkpoint when it is the caller's own, or the caller is the organization's admin.

    404 when the project has no such run, 403 when it is another person's.
    """
    from motet.core.workflow.checkpoint import load_workflow_checkpoint

    project_id, tenant_id, principal_id = get_principal_context(principal)
    checkpoint = load_workflow_checkpoint(
        tenant_id=tenant_id,
        project_id=project_id or "default",
        workflow_run_id=workflow_run_id,
    )
    if checkpoint is None:
        raise HTTPException(status_code=404, detail=f"workflow run '{workflow_run_id}' not found")
    recorded = str(checkpoint.principal_id or "").strip()
    caller = str(principal_id or "").strip()
    if recorded and caller and recorded != caller and not is_tenant_admin(principal, tenant_id):
        raise HTTPException(status_code=403, detail="workflow run belongs to a different principal")
    return checkpoint


@router.get(
    "/runs/{workflow_run_id}",
    summary="Get a workflow run checkpoint summary",
    description="A run's summary by id: the caller's own run, or any run of the project for the organization's admin.",
    responses={
        200: {"description": "Run summary"},
        403: {"description": "The run belongs to a different principal"},
        404: {"description": "Run not found or expired"},
    },
)
async def get_workflow_run(
    workflow_run_id: str,
    principal: Principal = Depends(get_current_principal),
):
    """Return the summary of one of the caller's runs; of any run for the organization's admin."""
    return _readable_run(principal, workflow_run_id).summary()


@router.get(
    "/runs/{workflow_run_id}/events",
    summary="Watch a workflow run",
    description=(
        "Server-sent events for a workflow run across its tasks: the current task's frames to its `task_end` "
        "(status completed, failed, cancelled or paused), then, with follow=true, the resumed task's, until the run "
        "ends. Each frame's SSE id is `{task_id}:{entry_id}`; Last-Event-ID resumes on the right task. Closing the "
        "connection does not cancel the run. The caller's own run, or any run of the project for the "
        "organization's admin."
    ),
    response_class=StreamingResponse,
    responses={
        200: {"description": "text/event-stream of the run's frames", "content": {"text/event-stream": {}}},
        403: {"description": "The run belongs to a different principal"},
        404: {"description": "Run not found or expired"},
    },
)
async def workflow_run_events(
    workflow_run_id: str,
    request: Request,
    follow: bool = Query(default=False, description="After a pause, wait for the resume and stream its task too"),
    last_event_id: Optional[str] = Header(default=None, alias="Last-Event-ID"),
    principal: Principal = Depends(get_current_principal),
) -> StreamingResponse:
    """Stream a run's frames as SSE, task by task: the run's principal, or the organization's admin."""
    from ..shared.task_stream_sse import SSE_HEADERS, workflow_run_frames

    _readable_run(principal, workflow_run_id)
    project_id, tenant_id, _principal_id = get_principal_context(principal)
    return StreamingResponse(
        workflow_run_frames(workflow_run_id, tenant_id, project_id or "default", start_id=last_event_id,
                            follow=follow, is_disconnected=request.is_disconnected),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@router.post(
    "/runs/{workflow_run_id}/resume",
    summary="Resume a paused workflow run",
    description=(
        "Resume via tagged payload (same contract as resume_workflow). Only the run's own person resumes it: a "
        "resume answers for them, and the run goes on as them."
    ),
    responses={
        200: {"description": "Resume result (completed or re-suspended)"},
        403: {"description": "The run belongs to a different principal"},
        409: {"description": "Resume conflict (already running, terminal, or wrong epoch)"},
        404: {"description": "Run not found"},
    },
)
async def resume_workflow_run(
    workflow_run_id: str,
    req: WorkflowResumeRequest = Body(...),
    principal: Principal = Depends(get_current_principal),
):
    """Resume a paused workflow run through the distributed resume_workflow command."""
    try:
        from motet.core.commands.builtin.workflow import resume_workflow, ResumeWorkflowData
        from motet.core.workflow.checkpoint import WorkflowResumeConflict
        from ....core.workers import global_invoker

        project_id, tenant_id, principal_id = get_principal_context(principal)
        command = resume_workflow(
            task_id=str(uuid.uuid4()),
            conversation_id="",
            data=ResumeWorkflowData(
                workflow_run_id=workflow_run_id,
                kind=req.kind,
                resume_epoch=req.resume_epoch,
                observations=list(req.observations or []),
                answers=req.answers,
                decision=req.decision,
                edited_parameters=req.edited_parameters,
                auth_status=req.auth_status,
            ),
            tenant_id=tenant_id,
            principal_id=principal_id,
            project_id=project_id,
            timeout_seconds=7200,
        )
        result = await asyncio.to_thread(global_invoker.execute_command, command)
        if result.get("status") == "error":
            err = result.get("error") or {}
            message = err.get("message") if isinstance(err, dict) else str(err)
            lower = (message or "").lower()
            if "not found" in lower or "expired" in lower:
                raise HTTPException(status_code=404, detail=message)
            if "different principal" in lower:
                raise HTTPException(status_code=403, detail=message)
            if "not awaiting resume" in lower or "resume epoch" in lower or "being resumed" in lower:
                raise HTTPException(status_code=409, detail=message)
            raise HTTPException(status_code=500, detail=message or "resume failed")
        adr = result.get("result") or {}
        return adr.get("data") if isinstance(adr, dict) and "data" in adr else adr
    except HTTPException:
        raise
    except Exception as e:
        from motet.core.workflow.checkpoint import WorkflowResumeConflict

        if isinstance(e, WorkflowResumeConflict):
            raise HTTPException(status_code=409, detail=str(e)) from e
        logger.error(
            "Failed to resume workflow run",
            workflow_run_id=workflow_run_id,
            error=str(e),
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail=f"Failed to resume workflow: {str(e)}")


async def _invoke_workflow_run_control(
    *,
    workflow_run_id: str,
    action: str,
    reason: Optional[str],
    principal: Principal,
) -> Dict[str, Any]:
    """Shared path for POST .../pause and .../cancel: the caller's own run, or any for the organization's admin."""
    from motet.core.commands.builtin.workflow import (
        workflow_run_control,
        workflow_run_control_any,
        WorkflowRunControlData,
    )
    from ....core.workers import global_invoker

    project_id, tenant_id, principal_id = get_principal_context(principal)
    control = workflow_run_control_any if is_tenant_admin(principal, tenant_id) else workflow_run_control
    command = control(
        task_id=str(uuid.uuid4()),
        conversation_id="",
        data=WorkflowRunControlData(
            workflow_run_id=workflow_run_id,
            action=action,
            reason=reason,
        ),
        tenant_id=tenant_id,
        principal_id=principal_id,
        project_id=project_id,
        timeout_seconds=30,
    )
    result = await asyncio.to_thread(global_invoker.execute_command, command)
    if result.get("status") == "error":
        err = result.get("error") or {}
        message = err.get("message") if isinstance(err, dict) else str(err)
        lower = (message or "").lower()
        if "not found" in lower or "expired" in lower:
            raise HTTPException(status_code=404, detail=message)
        if "different principal" in lower:
            raise HTTPException(status_code=403, detail=message)
        if "terminal" in lower or "being resumed" in lower:
            raise HTTPException(status_code=409, detail=message)
        raise HTTPException(status_code=500, detail=message or f"{action} failed")
    adr = result.get("result") or {}
    return adr.get("data") if isinstance(adr, dict) and "data" in adr else adr


@router.post(
    "/runs/{workflow_run_id}/pause",
    summary="Pause a running workflow run",
    description=(
        "Request an operator pause. Already-paused runs are a no-op success. "
        "Running runs pause cooperatively at the next level boundary "
        "(suspend_reason=operator); resume with kind=operator. The caller's own run, or any run of the project "
        "for the organization's admin."
    ),
    responses={
        200: {"description": "Pause applied or requested"},
        403: {"description": "The run belongs to a different principal"},
        404: {"description": "Run not found"},
        409: {"description": "Run is terminal"},
    },
)
async def pause_workflow_run(
    workflow_run_id: str,
    req: WorkflowRunControlRequest = Body(default_factory=WorkflowRunControlRequest),
    principal: Principal = Depends(get_current_principal),
):
    """Pause a running workflow run (cooperative) or acknowledge an already-paused run."""
    try:
        return await _invoke_workflow_run_control(
            workflow_run_id=workflow_run_id,
            action="pause",
            reason=req.reason,
            principal=principal,
        )
    except HTTPException:
        raise
    except Exception as e:
        from motet.core.workflow.checkpoint import WorkflowRunControlConflict

        if isinstance(e, WorkflowRunControlConflict):
            raise HTTPException(status_code=409, detail=str(e)) from e
        logger.error(
            "Failed to pause workflow run",
            workflow_run_id=workflow_run_id,
            error=str(e),
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail=f"Failed to pause workflow: {str(e)}")


@router.post(
    "/runs/{workflow_run_id}/cancel",
    summary="Cancel a workflow run",
    description=(
        "Cancel a paused run immediately (terminal cancelled), or request cancel "
        "for a running run (honored at the next level boundary). Cascades to nested "
        "child runs and to a parent blocked on this child. The caller's own run, or any run of the project for "
        "the organization's admin."
    ),
    responses={
        200: {"description": "Cancel applied or requested"},
        403: {"description": "The run belongs to a different principal"},
        404: {"description": "Run not found"},
        409: {"description": "Run is already completed/failed"},
    },
)
async def cancel_workflow_run(
    workflow_run_id: str,
    req: WorkflowRunControlRequest = Body(default_factory=WorkflowRunControlRequest),
    principal: Principal = Depends(get_current_principal),
):
    """Cancel a paused or running workflow run."""
    try:
        return await _invoke_workflow_run_control(
            workflow_run_id=workflow_run_id,
            action="cancel",
            reason=req.reason,
            principal=principal,
        )
    except HTTPException:
        raise
    except Exception as e:
        from motet.core.workflow.checkpoint import WorkflowRunControlConflict

        if isinstance(e, WorkflowRunControlConflict):
            raise HTTPException(status_code=409, detail=str(e)) from e
        logger.error(
            "Failed to cancel workflow run",
            workflow_run_id=workflow_run_id,
            error=str(e),
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail=f"Failed to cancel workflow: {str(e)}")
