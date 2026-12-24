"""
Motet - Distributed Workflow Commands

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-20

Description:
    Distributed workflow execution command system for the Motet distributed framework.
    Provides unified distributed commands for executing complex workflows with dependency
    management, parallel execution, and step coordination. Uses the decorated function
    pattern with WorkflowExecutor for workflow execution.

    Issue #149: ``workflow_execution`` may return a suspended envelope when the
    graph pauses for handback/elicitation/confirmation/oauth; ``resume_workflow``
    claims the run (resume_epoch) then continues from the WorkflowCheckpoint.
    ``workflow_runs_list`` enumerates the caller's own paused runs and
    ``workflow_run_control`` pauses or cancels one of them (cooperative for
    running runs; immediate cancel when already paused).
    ``workflow_runs_list_all`` and ``workflow_run_control_any`` do the same
    for every person's runs in the project; they are internal, sent by the
    workflows API for the organization's admin.

Dependencies:
    - uuid: Unique identifier generation
    - typing: Type hints and annotations
    - Distributed command system with decorator pattern
    - Workflow orchestration
    - MotetContext for resource access

Usage:
    # Decorated function pattern
    from motet.core.commands.builtin.workflow import (
        workflow_execution, WorkflowExecutionData,
        resume_workflow, ResumeWorkflowData,
    )
    
    # Simple workflow with tool steps (smart defaults):
    workflow_data = WorkflowExecutionData(
        workflow_id="workflow_123",
        workflow_name="My Workflow",
        workflow_steps=[{"step_id": "step1", "tool_name": "web_search", "dependencies": []}]
    )
    result = motet.do(workflow_execution, data=workflow_data)
    
    # Outside decorated command (explicit params):
    command = workflow_execution(
        task_id=task_id,
        conversation_id=conversation_id,
        data=workflow_data
    )
    result = global_invoker.execute_command(command)

Notes:
    - Supports complex workflow execution with dependency management
    - Includes parallel execution optimization and step coordination
    - Uses WorkflowExecutor for workflow execution
    - Includes comprehensive workflow monitoring and progress tracking
    - Integrates with distributed worker routing
    - Smart context-aware defaults for command composition
    - Automatic context propagation through motet.do pattern
    - Refactored to use concise command composition helpers (motet.do)
"""


import structlog
from typing import Any, Dict, List, Optional

from motet import motet
from motet.core.commands.decorator import get_motet_context
from motet.core.commands.command_data_classes import (
    ResumeWorkflowData,
    WorkflowExecutionData,
    WorkflowListData,
    WorkflowRunControlData,
    WorkflowRunsListData,  # re-exported for API / callers
)
from motet.core.commands.open_to import OpenTo
from motet.core.distributed.tenant_keys import normalize_tenant_id


# Config classes have been replaced by CommandData classes in command_data_classes.py

logger = structlog.get_logger(__name__)


# ============================================================================
# DECORATED COMMANDS (New Pattern - ADR-0030)
# ============================================================================

# workflow_execution only needs TASK_SCHEDULING - steps route individually


@motet.command(
    open_to=OpenTo.MEMBERS,
    description="Start and run a workflow by id with inputs: multi-step command graph execution with parallelism and templating.",
    # Parent workflow can run for a long time (e.g. app-builder implement_cycle
    # with foreach agent_turn chunks). The default worker time limit is overridden
    # per send_task from this value (see WorkerCommunicator).
    timeout_seconds=7200,
    resumable=True,
    # A core command; each step routes on its own component via motet.do()
)
def workflow_execution(data: WorkflowExecutionData) -> Dict[str, Any]:
    """
    Execute a workflow through the distributed system (ADR-0049: Unified Workflow Architecture).
    
    Supports:
    - Tool sequences (previous ToolWorkflow)
    - Model/memory/reasoning operations (previous Workflow)
    - Mixed workflows (any combination of commands)
    - Sub-workflow composition (workflows calling workflows)
    
    Automatically handles:
    - Context propagation (task_id, conversation_id, etc. from parent motet)
    - Dependency graph building and execution ordering
    - Error handling and retries
    
    Routing:
    - The workflow is core work; each step routes on its own command's component
    
    Args:
        data: WorkflowExecutionData with workflow definition
        motet: MotetContext for resource access (injected by decorator)
    
    Returns:
        Dict with workflow execution results
    """
    motet = get_motet_context()

    import time
    time.time()
    stream_key = getattr(motet, "stream_key", None)
    
    try:
        # Convert WorkflowExecutionData to Workflow object using helper method
        from motet.core.workflow import Workflow, WorkflowExecutor, WorkflowRegistry
        from motet.core.workflow.user_catalog import (
            assert_user_workflow_invokable,
            caller_of,
            is_user_workflow_id,
        )

        # The original definition keeps input_parameters, and gives the step count for logging when
        # workflow_steps is None: a saved workflow from the tenant's catalog, only when the caller may run it.
        if is_user_workflow_id(str(data.workflow_id or "")):
            original_workflow = assert_user_workflow_invokable(data.workflow_id, caller_of(motet))
        else:
            original_workflow = WorkflowRegistry.get(data.workflow_id)

        # Determine step count for logging (use provided steps or lookup from registry)
        step_count = len(data.workflow_steps) if data.workflow_steps else (
            len(original_workflow.steps) if original_workflow else 0
        )
        
        logger.info(
            f"🚀 Starting workflow execution: {data.workflow_name or (original_workflow.name if original_workflow else 'Unknown')} ({data.workflow_id}) "
            f"with {step_count} steps"
        )
        
        try:
            motet.stream_event(
                "tool_use",
                kind="workflow",
                tool_name=data.workflow_id,
                tool_call_id=None,
                status="started",
                stream_key=stream_key,
            )
        except Exception:
            pass  # stream event best-effort; must not crash execution

        # Use Workflow.from_execution_data to convert, preserving metadata from original
        workflow = Workflow.from_execution_data(data, original_workflow=original_workflow)
        
        # Execute via WorkflowExecutor
        executor = WorkflowExecutor()
        result = executor.execute_workflow(workflow, motet)

        if isinstance(result, dict) and result.get("suspended"):
            logger.info(
                "workflow_execution_suspended",
                workflow_id=data.workflow_id,
                workflow_run_id=result.get("workflow_run_id"),
                suspend_reason=result.get("suspend_reason"),
            )
            try:
                motet.stream_event(
                    "tool_use",
                    kind="workflow",
                    tool_name=data.workflow_id,
                    tool_call_id=None,
                    status="suspended",
                    stream_key=stream_key,
                    workflow_run_id=result.get("workflow_run_id"),
                    suspend_reason=result.get("suspend_reason"),
                )
            except Exception:
                pass
            return result

        logger.info(
            f"✅ Workflow execution completed: {data.workflow_id} "
            f"in {result.get('execution_time_ms')}ms"
        )
        
        # Return in ADR-0029 format (decorator will wrap it)
        try:
            motet.stream_event(
                "tool_use",
                kind="workflow",
                tool_name=data.workflow_id,
                tool_call_id=None,
                status="success",
                stream_key=stream_key,
            )
        except Exception:
            pass  # stream event best-effort; must not crash execution

        return result
            
    except Exception as e:
        logger.error(f"❌ Workflow execution failed: {e}")
        try:
            motet.stream_event(
                "tool_use",
                kind="workflow",
                tool_name=data.workflow_id,
                tool_call_id=None,
                status="error",
                stream_key=stream_key,
            )
        except Exception:
            pass  # stream event best-effort; must not crash error path
        raise


@motet.command(
    open_to=OpenTo.AUTHORS,
    description="Resume a paused workflow from its checkpoint after elicitation, approval, or operator continue.",
    # Resume may run remaining Motet steps for a long time.
    timeout_seconds=7200,
    resumable=True,
)
def resume_workflow(data: ResumeWorkflowData) -> Dict[str, Any]:
    """
    Resume a paused workflow from its WorkflowCheckpoint (issue #149).

    Claims the run under a distributed lock (paused → running, epoch++) so a
    replayed payload cannot re-execute Motet side effects. A later slice of
    the same command (re-entered after a step's wait) uses that claim: the
    run is running under this task. Tagged payload union
    mirrors resume_turn: kind selects validation. Principal must match; forged
    interaction ids are rejected. Malformed payloads release the run back to
    paused (epoch stays bumped so the bad payload cannot retry).
    """
    motet = get_motet_context()
    from motet.core.checkpoints.redis_store import (
        assert_checkpoint_principal,
        bind_resume_conversation,
    )
    from motet.core.workflow.checkpoint import (
        WorkflowResumeConflict,
        claim_workflow_run_for_resume,
        find_workflow_run_id_by_interaction,
        load_workflow_checkpoint,
        release_workflow_run_to_paused,
    )
    from motet.core.workflow.executor import WorkflowExecutor

    tenant_id = getattr(motet, "tenant_id", None)
    project_id = getattr(motet, "project_id", None) or "default"

    workflow_run_id = (data.workflow_run_id or "").strip()
    if not workflow_run_id and data.interaction_id:
        workflow_run_id = (
            find_workflow_run_id_by_interaction(
                tenant_id=tenant_id,
                project_id=project_id,
                interaction_id=str(data.interaction_id).strip(),
            )
            or ""
        )
    if not workflow_run_id:
        raise ValueError(
            "resume_workflow: supply workflow_run_id or a recorded interaction_id "
            "(checkpoints expire after their TTL)"
        )

    # Peek for principal check before claim (claim loads again under lock).
    peek = load_workflow_checkpoint(
        tenant_id=tenant_id,
        project_id=project_id,
        workflow_run_id=workflow_run_id,
    )
    if peek is None:
        raise ValueError(
            f"resume_workflow: checkpoint '{workflow_run_id}' not found or expired"
        )
    assert_checkpoint_principal(
        peek.principal_id,
        getattr(motet, "principal_id", None),
        resource_label="resume_workflow",
        resource_id=workflow_run_id,
    )
    bind_resume_conversation(
        motet,
        peek.conversation_id,
        log_context={"workflow_run_id": workflow_run_id},
    )
    # A resume is a new root command. A run a schedule fired stays that schedule's: the commands this resume
    # dispatches inherit the fire's scope, and the run's checkpoint keeps it when it is written again.
    # The run's steps are held to the same agent's oversight settings as before the pause.
    from motet.core.distributed.task_control import carry_schedule_fire
    from motet.core.oversight.oversight_agent import carry_oversight_agent

    resumed_context = getattr(getattr(motet, "_command", None), "distributed_context", None)
    carry_schedule_fire(resumed_context, peek.fired_by)
    carry_oversight_agent(resumed_context, peek.oversight_agent_id)

    expected_epoch = data.resume_epoch
    checkpoint: Optional[Any]
    if getattr(motet, "replaying", False) is True:
        # A later slice of this command (a step's wait suspended it): the first slice claimed the
        # run for this task, so the run is ours and running; claiming again would refuse it.
        checkpoint = peek
        if str(getattr(checkpoint, "task_id", "") or "") != str(getattr(motet, "task_id", "") or ""):
            raise WorkflowResumeConflict(
                f"workflow run '{workflow_run_id}' was claimed by another task while this resume waited"
            )
    else:
        checkpoint = claim_workflow_run_for_resume(
            tenant_id=tenant_id,
            project_id=project_id,
            workflow_run_id=workflow_run_id,
            expected_epoch=expected_epoch,
            task_id=getattr(motet, "task_id", None),  # the run's task is now this one
        )
    if checkpoint is None:
        # In-process hand-built checkpoint path is unused for the command; treat
        # as missing if claim returned None after a successful peek race.
        raise ValueError(
            f"resume_workflow: checkpoint '{workflow_run_id}' not found or expired"
        )

    logger.info(
        "resume_workflow_resuming",
        workflow_run_id=workflow_run_id,
        workflow_id=checkpoint.workflow_id,
        kind=data.kind,
        resume_epoch=checkpoint.resume_epoch,
    )
    executor = WorkflowExecutor()
    try:
        result = executor.resume_from_checkpoint(
            checkpoint,
            motet,
            kind=(data.kind or "handback_tools").strip(),
            observations=list(data.observations or []),
            answers=data.answers,
            decision=data.decision,
            edited_parameters=data.edited_parameters,
            auth_status=data.auth_status,
        )
    except ValueError:
        # Malformed payload: interactions still outstanding — release to paused.
        release_workflow_run_to_paused(checkpoint)
        raise
    if isinstance(result, dict):
        result["resumed_from_workflow_run_id"] = workflow_run_id
        result["resume_epoch"] = checkpoint.resume_epoch
    return result


def _paused_runs(data: WorkflowRunsListData, *, everyone: bool) -> Dict[str, Any]:
    """The project's paused runs: the caller's own, or with ``everyone`` every person's."""
    motet = get_motet_context()
    from motet.core.workflow.checkpoint import list_paused_workflow_runs

    status = (data.status or "paused").strip().lower()
    if status != "paused":
        raise ValueError(
            f"workflow_runs_list: status '{status}' is not supported; use 'paused'"
        )
    owner = str(getattr(motet, "principal_id", None) or "").strip()
    if not everyone and not owner:
        raise PermissionError("workflow_runs_list: the caller's own runs need a caller")
    runs = list_paused_workflow_runs(
        tenant_id=getattr(motet, "tenant_id", None),
        project_id=getattr(motet, "project_id", None) or "default",
        limit=int(data.limit or 50),
        offset=int(data.offset or 0),
        principal_id=None if everyone else owner,
    )
    return {"runs": runs, "count": len(runs), "status": status}


def _control_run(data: WorkflowRunControlData, *, command: str, any_owner: bool) -> Dict[str, Any]:
    """Pause or cancel a run of the caller's project: the caller's own, or with ``any_owner`` any person's."""
    motet = get_motet_context()
    from motet.core.checkpoints.redis_store import assert_checkpoint_principal
    from motet.core.workflow.checkpoint import (
        load_workflow_checkpoint,
        request_workflow_run_control,
    )

    workflow_run_id = (data.workflow_run_id or "").strip()
    if not workflow_run_id:
        raise ValueError(f"{command}: workflow_run_id is required")
    tenant_id = getattr(motet, "tenant_id", None)
    project_id = getattr(motet, "project_id", None) or "default"
    peek = load_workflow_checkpoint(
        tenant_id=tenant_id,
        project_id=project_id,
        workflow_run_id=workflow_run_id,
    )
    if peek is None:
        raise ValueError(
            f"{command}: run '{workflow_run_id}' not found or expired"
        )
    if not any_owner:
        assert_checkpoint_principal(
            peek.principal_id,
            getattr(motet, "principal_id", None),
            resource_label=command,
            resource_id=workflow_run_id,
        )
    return request_workflow_run_control(
        tenant_id=tenant_id,
        project_id=project_id,
        workflow_run_id=workflow_run_id,
        action=data.action,
        principal_id=getattr(motet, "principal_id", None),
        reason=data.reason,
    )


@motet.command(
    open_to=OpenTo.MEMBERS,
    description="List the caller's own paused workflow runs in the current project, newest first, for resume.",
    timeout_seconds=30,
)
def workflow_runs_list(data: WorkflowRunsListData) -> Dict[str, Any]:
    """The caller's own paused workflow runs in the current project."""
    return _paused_runs(data, everyone=False)


@motet.command(
    description="List every person's paused workflow runs in the current project, for the organization's admin.",
    timeout_seconds=30,
)
def workflow_runs_list_all(data: WorkflowRunsListData) -> Dict[str, Any]:
    """Every person's paused workflow runs in the current project.

    Internal: the workflows API sends it once it has checked that the caller
    is the organization's admin.
    """
    return _paused_runs(data, everyone=True)


@motet.command(
    open_to=OpenTo.AUTHORS,
    description="Pause or cancel one of the caller's own checkpointed workflow runs.",
    timeout_seconds=30,
)
def workflow_run_control(data: WorkflowRunControlData) -> Dict[str, Any]:
    """Pause or cancel one of the caller's own checkpointed workflow runs."""
    return _control_run(data, command="workflow_run_control", any_owner=False)


@motet.command(
    description="Pause or cancel any person's checkpointed workflow run in the current project, for the organization's admin.",
    timeout_seconds=30,
)
def workflow_run_control_any(data: WorkflowRunControlData) -> Dict[str, Any]:
    """Pause or cancel any person's checkpointed workflow run in the current project.

    Internal: the workflows API sends it once it has checked that the caller
    is the organization's admin. The run records the admin as who asked.
    """
    return _control_run(data, command="workflow_run_control_any", any_owner=True)


@motet.command(
    open_to=OpenTo.MEMBERS,
    description="List workflows visible in the current runtime (built-in and bundle), for discovery and selection.",
    timeout_seconds=30,
)
def workflow_list(data: WorkflowListData) -> Dict[str, Any]:
    """
    List workflows visible in the current runtime context.

    Returns workflows from local WorkflowRegistry plus bundle catalog fallbacks
    (bundle:*:catalog), then applies optional filters and pagination.
    """
    motet = get_motet_context()
    project_id = (getattr(motet, "project_id", "") or "").strip()
    tenant_id = normalize_tenant_id(getattr(motet, "tenant_id", ""))

    from motet.core.bundles.registry_views import targeting_allows

    def _targeting_allows_context(targeting: Optional[Dict[str, Any]]) -> bool:
        return targeting_allows(targeting, tenant_id=tenant_id, project_id=project_id)

    try:
        entries: List[Dict[str, Any]] = []
        known_ids = set()

        from motet.core.commands.context.descriptors import workflow_descriptor
        from motet.core.workflow.user_catalog import caller_of, list_visible_workflows

        for wf in list_visible_workflows(caller_of(motet)):
            item: Dict[str, Any] = workflow_descriptor(wf)
            if data.include_steps:
                item["steps"] = {
                    sid: {
                        "step_id": step.step_id,
                        "name": step.name,
                        "command_type": step.command_type,
                        "command_data": step.command_data if hasattr(step, "command_data") else {},
                        "dependencies": step.dependencies or [],
                        "execution_context": step.run_options(),
                    }
                    for sid, step in (wf.steps or {}).items()
                }
                item["execution_order"] = wf.execution_order or []
            entries.append(item)
            known_ids.add(wf.workflow_id)

        try:
            from motet.core.distributed.redis_manager import get_sync_redis_client
            from motet.core.bundles.bundle_catalog import _list_all_catalogs

            redis_client = get_sync_redis_client()
            catalogs = _list_all_catalogs(redis_client)
            for bundle_id, catalog in sorted(catalogs.items()):
                targeting = catalog.get("targeting") or {}
                if not _targeting_allows_context(targeting):
                    continue
                for workflow_id in catalog.get("workflows", []):
                    if workflow_id in known_ids:
                        continue
                    entries.append(
                        {
                            "workflow_id": workflow_id,
                            "name": workflow_id,
                            "description": f"Bundle workflow from '{bundle_id}' (catalog)",
                            "step_count": 0,
                            "source": "catalog",
                            "bundle_id": bundle_id,
                        }
                    )
                    known_ids.add(workflow_id)
        except Exception as catalog_err:
            logger.warning("workflow_list_catalog_fetch_failed", error=str(catalog_err))

        bundle_filter = (data.bundle_id or "").strip()
        if bundle_filter:
            if bundle_filter == "core":
                entries = [it for it in entries if it.get("bundle_id") == "core"]
            else:
                entries = [it for it in entries if it.get("workflow_id", "").startswith(f"{bundle_filter}.")]

        name_filter = (data.name_contains or "").strip().lower()
        if name_filter:
            entries = [
                it
                for it in entries
                if name_filter in str(it.get("workflow_id", "")).lower()
                or name_filter in str(it.get("description", "")).lower()
            ]

        entries.sort(key=lambda x: x.get("workflow_id", ""))
        total = len(entries)
        start = data.offset
        end = start + data.limit if data.limit else None
        paged = entries[start:end] if end is not None else entries[start:]

        return {
            "total_workflows": total,
            "workflows": paged,
            "limit": data.limit,
            "offset": data.offset,
        }
    except Exception as e:
        logger.error("workflow_list_failed", error=str(e), exc_info=True)
        raise


# ============================================================================
# EXPORTS
# ============================================================================

__all__ = [
    # ADR-0049: Unified Workflow Architecture
    "workflow_list",
    "WorkflowListData",
    "workflow_runs_list",
    "workflow_runs_list_all",
    "WorkflowRunsListData",
    "workflow_run_control",
    "workflow_run_control_any",
    "WorkflowRunControlData",
    "workflow_execution",
    "WorkflowExecutionData",
    "resume_workflow",
    "ResumeWorkflowData",
]
