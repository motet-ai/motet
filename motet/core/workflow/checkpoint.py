"""
Motet - Workflow Checkpoint Store

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    Redis-backed checkpoint store for paused workflow runs.
    When the workflow executor hits a step that needs an external party (client
    handback tool, elicitation, confirmation, or OAuth), it persists graph cursor,
    step results, and pending interactions here, sets WorkflowStatus.PAUSED, and
    returns from the worker task. resume_workflow later loads the checkpoint,
    validates the resume payload against recorded interaction ids, and continues
    on (possibly) a different worker.

    Owns graph truth; when nested under an agent turn, TurnCheckpoint stores only
    a workflow_run_id pointer. Reuses
    invariants: recorded pending ids, principal re-auth, TTL, non-consuming reads,
    no held workers.

    Run lifecycle (added 2026-08-06): a checkpoint carries ``status`` plus a
    monotonic ``resume_epoch``. ``claim_workflow_run_for_resume`` performs the
    paused → running transition under a distributed lock, so a replayed resume
    payload cannot re-run side-effecting steps a second time; the executor then
    persists progress per completed level and a terminal ``completed`` /
    ``failed`` / ``cancelled`` record. Paused runs are indexed in a per-tenant
    sorted set so operators (and the workflows API) can enumerate what is
    waiting without knowing run ids.

    Operator pause/cancel: ``request_workflow_run_control`` writes
    ``workflow_control:{tenant}:{motet}:{run_id}`` for running runs (honored
    between levels) or immediately marks paused runs ``cancelled``. Operator
    pause uses ``suspend_reason=operator``; resume with ``kind=operator``.

    sticky control also LPUSH-wakes per-waiter cancel lists
    (same hash-tagged ``{tenant}:wake:{waiter}:cancel`` as task cancel) so mid-level
    ``WorkerCommunicator`` waits unwind on workflow-only cancel. Cancel also
    writes the shared ``task:control:{workflow_run_id}`` scope key so honor
    points check one variadic EXISTS. A ``{tenant}:workflow_runs:by_task:{task_id}``
    index supports task cancel → durable workflow cancel+wake bridging.

    Durability: a checkpoint, its interaction index entries, its paused-set
    membership and its by-task membership are written in one Valkey
    transaction with a change-log entry each (``motet.core.records.change_log``,
    family ``workflow``), so the platform's record holds every paused run and
    a Valkey loss rebuilds it, with the paused index, from the record. A run
    without a usable tenant (local, tests) is Valkey-only. The operator
    control signal (``workflow_control``) is a short-lived request and stays
    Valkey-only.

Dependencies:
    - motet.core.distributed.redis_manager: Centralized Redis operations and
      DistributedLock for the resume claim (paused → running is read-check-write)
    - motet.core.records.change_log: the change a checkpoint write appends beside it
    - motet.core.security.record_errors: RecordUnreadable for a stored blob
      that is present but is not a readable checkpoint
    - pydantic: WorkflowCheckpoint model validation/serialization
    - structlog: Structured logging

Usage:
    from motet.core.workflow.checkpoint import (
        WorkflowCheckpoint, WorkflowSuspendReason, PendingInteraction,
        store_workflow_checkpoint, load_workflow_checkpoint,
        claim_workflow_run_for_resume, list_paused_workflow_runs,
    )

    cp = WorkflowCheckpoint(
        workflow_id="demo", tenant_id="t1", principal_id="u1",
        completed_step_ids=["a"], context={"a": {...}},
        suspend_reason=WorkflowSuspendReason.HANDBACK_TOOLS,
        pending_interactions=[PendingInteraction(...)],
    )
    store_workflow_checkpoint(cp)

    # Resume path: claim first so a duplicate payload cannot double-execute.
    claimed = claim_workflow_run_for_resume(
        tenant_id="t1", project_id="default", workflow_run_id=cp.workflow_run_id
    )

Notes:
    - Reads are non-consuming (retry-safe); the *claim* is what makes resume
      single-shot, so callers must claim before applying a resume payload.
    - Stored blobs are nested (``schema_version`` 1 with ``identity`` /
      ``run_state`` / ``pending`` / ``lifecycle``). A missing or expired run
      loads as None; a present blob in any other shape raises RecordUnreadable.
      ``list_paused_workflow_runs`` skips such a run (the error is logged).
    - Keys are scoped by tenant/project; principal re-authorization is in resume_workflow.
    - store_workflow_checkpoint raises on failure — a pause without a durable
      checkpoint cannot be resumed. store_workflow_progress is best-effort by
      design: a bookkeeping write must not fail an otherwise healthy run.
    - Interaction index entries exist only while a run is paused; they are dropped
      on claim so an answered tool_call_id cannot resolve to a run again.
    - Checkpoint saves, index reconciles, and cancel-control probes use the
      portal-aware client facade (``get_portal_redis_client``): on a command
      portal they await the async client; off-portal they use the sync
      client. Operator listing (``list_paused_workflow_runs``) is API-side
      and stays sync.
    - ``fired_by`` is the mark of the schedule's fire the run belongs to
      (None for a person's own run), read from the command that writes the
      checkpoint; ``resume_workflow`` puts the fire's scope on the resuming
      command, so a run a schedule started stays that schedule's across a
      pause.
    - ``oversight_agent_id`` is the agent whose oversight settings the run
      is held to (the agent whose turn started it; None for a run no
      agent's turn started), read from the command that writes the
      checkpoint; ``resume_workflow`` puts it on the resuming command.
"""

from __future__ import annotations

import time
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple, cast
from uuid import uuid4

import structlog
from pydantic import BaseModel, ConfigDict, Field

from motet.core.checkpoints.checkpoint import MADE_IN_COMMAND_FIELDS, current_fire
from motet.core.oversight.oversight_agent import current_oversight_agent
from motet.core.checkpoints.redis_store import (
    from_nested_blob,
    load_json_blob,
    load_sealed_blob,
    lookup_id_index,
    queue_id_index,
    queue_sealed_blob,
    scoped_key,
    store_json_blob,
    to_nested_blob,
)
from motet.core.security.encryption_contexts import EncryptionContext
from motet.core.security.record_errors import RecordUnreadable, unreadable_record
from motet.core.utils.env import env_int
from motet.core.utils.redis_decode import redis_text
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)

_SERVICE = "workflow_checkpoint"
#: The change-log family of a run's checkpoint, its index entries and its by-task membership.
CHANGE_FAMILY = "workflow"

WORKFLOW_CHECKPOINT_TTL_SECONDS = env_int("MOTET_WORKFLOW_CHECKPOINT_TTL_SECONDS", 24 * 3600)

WORKFLOW_CHECKPOINT_SCHEMA_VERSION = 1
WORKFLOW_CANCELLED_CODE = "workflow_cancelled"
_BY_TASK_MEMBER_SEP = "\x1f"

_IDENTITY_FIELDS = (
    "project_id",
    "tenant_id",
    "principal_id",
    "task_id",
    "conversation_id",
    "workflow_id",
    "workflow_name",
    "fired_by",
    "oversight_agent_id",
)
_RUN_STATE_FIELDS = (
    "completed_step_ids",
    "start_step_ids",
    "pending_step_ids",
    "context",
    "step_results",
    "workflow_steps",
    "execution_order",
    "handback_tools",
    "required_inputs",
    "input_parameters",
    "output_field",
    "presentation",
    "use_for",
    "description",
)
_PENDING_FIELDS = (
    "suspend_reason",
    "pending_interactions",
)
_LIFECYCLE_FIELDS = (
    "status",
    "resume_epoch",
    "updated_at",
    "last_error",
    "child_workflow_run_id",
    "blocked_step_id",
    "parent_workflow_run_id",
)

_STORAGE_SECTIONS = (
    (_IDENTITY_FIELDS, "identity"),
    (_RUN_STATE_FIELDS, "run_state"),
    (_PENDING_FIELDS, "pending"),
    (_LIFECYCLE_FIELDS, "lifecycle"),
)

WORKFLOW_RESUME_LOCK_TTL_SECONDS = env_int("MOTET_WORKFLOW_RESUME_LOCK_TTL_SECONDS", 60)

WORKFLOW_MAX_NESTING_DEPTH = env_int("MOTET_WORKFLOW_MAX_NESTING_DEPTH", 5)

def allocate_workflow_run_id_once(
    motet: Any,
    *,
    once_id: Optional[str] = None,
) -> str:
    """Return a stable ``wfrun-*`` id for this command across resume slices.

    A resumable ``workflow_execution`` body re-enters from the top; a bare
    ``uuid4`` there would mint a second run and double-write progress. The
    first allocation is cached under the command id and returned
    unchanged on every re-entry. Omit ``once_id`` or ``motet.redis``
    to mint a fresh id (unit tests / non-resumable callers).
    """
    from motet.core.commands.once import get_or_set_once_text

    if not isinstance(once_id, str) or not once_id.strip():
        return f"wfrun-{uuid4().hex}"
    redis_client = getattr(motet, "redis", None)
    if not callable(getattr(redis_client, "get", None)):
        return f"wfrun-{uuid4().hex}"
    tid = normalize_tenant_id(getattr(motet, "tenant_id", None)) or None
    return get_or_set_once_text(
        redis_client,
        f"cmd:wf_run:{once_id.strip()}",
        lambda: f"wfrun-{uuid4().hex}",
        tid,
        error_label="workflow_run_id_once",
    )


class WorkflowSuspendReason(str, Enum):
    """Why a workflow run paused (orthogonal to step ownership)."""

    NONE = "none"
    HANDBACK_TOOLS = "handback_tools"
    ELICITATION = "elicitation"
    CONFIRMATION = "confirmation"
    OAUTH = "oauth"
    OPERATOR = "operator"  # Operator pause of a running run (no pending interaction)


class WorkflowRunStatus(str, Enum):
    """Lifecycle of a checkpointed workflow run."""

    PAUSED = "paused"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_WORKFLOW_RUN_STATUSES = (
    WorkflowRunStatus.COMPLETED,
    WorkflowRunStatus.FAILED,
    WorkflowRunStatus.CANCELLED,
)


class WorkflowControlAction(str, Enum):
    """Operator control signal for a running workflow run."""

    PAUSE = "pause"
    CANCEL = "cancel"


class WorkflowResumeConflict(RuntimeError):
    """A resume was attempted against a run that is not waiting for one.

    Raised when the stored run is already running (another worker claimed it),
    already terminal (the payload is a replay), or at a different resume epoch.
    Callers should treat this as "the work is done or in flight", not as a
    transient failure to retry — re-running the tail would duplicate side effects.
    """


class WorkflowRunControlConflict(RuntimeError):
    """Operator pause/cancel rejected because the run is already terminal."""


class WorkflowSuspendNotConsumable(RuntimeError):
    """A workflow paused for a reason the calling surface cannot satisfy.

    The agent path can only carry ``handback_tools`` suspends, because those map
    onto tool calls the client already declared. Elicitation, confirmation, and
    OAuth pauses need a surface that can render a form, an approve/reject card,
    or an auth redirect; when no such consumer declared itself, the turn fails
    with this error and the run stays resumable through ``resume_workflow``.
    """


class PendingInteraction(BaseModel):
    """One recorded external interaction the resume payload must satisfy."""

    model_config = ConfigDict(populate_by_name=True)

    interaction_id: str = Field(
        ...,
        description="Stable id (tool_call_id for handback; generated for other kinds).",
    )
    kind: WorkflowSuspendReason = Field(
        default=WorkflowSuspendReason.HANDBACK_TOOLS,
        description="Suspend reason for this interaction.",
    )
    step_id: str = Field(..., description="Workflow step awaiting this interaction.")
    tool_name: Optional[str] = Field(
        default=None,
        description="Client/Motet tool name when kind is handback_tools or confirmation.",
    )
    parameters: Dict[str, Any] = Field(
        default_factory=dict,
        description="Tool parameters or staged action payload.",
    )
    interaction_schema: Optional[Dict[str, Any]] = Field(
        default=None,
        description="JSON schema for elicitation answers.",
        validation_alias="schema",
        serialization_alias="schema",
    )
    prompt: Optional[str] = Field(
        default=None,
        description="Human-readable prompt for elicitation/confirmation.",
    )
    auth_challenge: Optional[Dict[str, Any]] = Field(
        default=None,
        description="The step's auth_required answer: the service, the message, the lockbox entry's state and kind, "
                    "the one action that fixes it and the endpoints.",
    )


class WorkflowCheckpoint(BaseModel):
    """Graph cursor + pending interactions for a paused workflow run."""

    schema_version: int = Field(default=WORKFLOW_CHECKPOINT_SCHEMA_VERSION)
    workflow_run_id: str = Field(default_factory=lambda: f"wfrun-{uuid4().hex}")
    created_at: float = Field(default_factory=time.time)

    project_id: str = Field(default="default")
    tenant_id: Optional[str] = None
    principal_id: Optional[str] = None
    task_id: Optional[str] = None
    conversation_id: Optional[str] = None
    # The schedule's fire the run belongs to, None for a person's own run. Read from the command that writes
    # the checkpoint, so no place that builds one can leave it out; a resume, which is a new root command,
    # carries it on before anything of the run is written again (``resume_workflow``).
    fired_by: Optional[str] = Field(default_factory=current_fire)
    # The agent whose oversight settings the run is held to (the agent whose turn started it), None for a run
    # no agent's turn started. Read and carried on like ``fired_by``.
    oversight_agent_id: Optional[str] = Field(default_factory=lambda: current_oversight_agent())

    workflow_id: str = ""
    workflow_name: str = ""
    description: str = ""
    required_inputs: Optional[List[str]] = None
    input_parameters: Optional[Dict[str, Dict[str, Any]]] = None
    output_field: Optional[str] = None
    presentation: Optional[Dict[str, Any]] = None
    use_for: Optional[List[str]] = None
    handback_tools: Optional[List[Dict[str, Any]]] = None

    # Graph definition snapshot so resume works even if registry changed.
    workflow_steps: List[Dict[str, Any]] = Field(default_factory=list)
    execution_order: List[List[str]] = Field(default_factory=list)

    completed_step_ids: List[str] = Field(default_factory=list)
    start_step_ids: Optional[List[str]] = Field(
        default=None,
        description=(
            "Steps already complete when the command running this run started it. "
            "A later slice of that command starts from these, so the step calls it "
            "replays line up with the ones it recorded. Empty for a run that started "
            "from its first step; unset until the command first writes the run."
        ),
    )
    pending_step_ids: List[str] = Field(
        default_factory=list,
        description="Steps in the current level awaiting external interaction or Motet run after resume.",
    )
    context: Dict[str, Any] = Field(default_factory=dict)
    step_results: Dict[str, Any] = Field(default_factory=dict)

    suspend_reason: WorkflowSuspendReason = WorkflowSuspendReason.NONE
    pending_interactions: List[PendingInteraction] = Field(default_factory=list)

    status: WorkflowRunStatus = Field(
        default=WorkflowRunStatus.PAUSED,
        description=(
            "Run lifecycle: paused (awaiting resume), running, completed, "
            "failed, cancelled."
        ),
    )
    resume_epoch: int = Field(
        default=0,
        description="Incremented on each successful resume claim; guards replayed payloads.",
    )
    updated_at: float = Field(
        default_factory=time.time,
        description="Last write time — also the paused-run index score.",
    )
    last_error: Optional[str] = Field(
        default=None,
        description="Failure message when status is failed.",
    )
    # Nested workflow stack (issue #189): parent waits on child frame.
    child_workflow_run_id: Optional[str] = Field(
        default=None,
        description="When paused awaiting a nested child, the child's workflow_run_id.",
    )
    blocked_step_id: Optional[str] = Field(
        default=None,
        description="Parent step id blocked on child_workflow_run_id.",
    )
    parent_workflow_run_id: Optional[str] = Field(
        default=None,
        description="When this run is a nested child, the parent's workflow_run_id.",
    )

    model_config = ConfigDict(arbitrary_types_allowed=True)

    @classmethod
    def from_storage_dict(cls, data: Any) -> "WorkflowCheckpoint":
        """Parse a stored nested blob; raise ``ValueError`` for any other shape."""
        return cls.model_validate(
            from_nested_blob(
                data,
                sections=_STORAGE_SECTIONS,
                id_field="workflow_run_id",
                schema_version=WORKFLOW_CHECKPOINT_SCHEMA_VERSION,
                keep_none=MADE_IN_COMMAND_FIELDS,
            )
        )

    def to_storage_dict(self) -> Dict[str, Any]:
        flat = self.model_dump(mode="json")
        return to_nested_blob(
            flat,
            sections=_STORAGE_SECTIONS,
            id_field="workflow_run_id",
            schema_version=WORKFLOW_CHECKPOINT_SCHEMA_VERSION,
        )

    def is_terminal(self) -> bool:
        """True when the run finished and must not be resumed again."""
        return self.status in TERMINAL_WORKFLOW_RUN_STATUSES

    def interaction_ids(self) -> List[str]:
        """Recorded pending interaction ids (index keys for this run)."""
        return [
            str(item.interaction_id)
            for item in self.pending_interactions
            if item.interaction_id
        ]

    def summary(self) -> Dict[str, Any]:
        """Operator-facing view: what is waiting, on which step, and why.

        Excludes ``context`` / ``step_results`` — those carry full step payloads
        (agent transcripts, research text) and would make a list endpoint huge.
        """
        return {
            "workflow_run_id": self.workflow_run_id,
            "workflow_id": self.workflow_id,
            "workflow_name": self.workflow_name,
            "status": self.status.value
            if isinstance(self.status, WorkflowRunStatus)
            else str(self.status),
            "suspend_reason": self.suspend_reason.value
            if isinstance(self.suspend_reason, WorkflowSuspendReason)
            else str(self.suspend_reason),
            "resume_epoch": self.resume_epoch,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "conversation_id": self.conversation_id,
            "task_id": self.task_id,
            "principal_id": self.principal_id,
            "completed_step_ids": list(self.completed_step_ids),
            "pending_step_ids": list(self.pending_step_ids),
            "last_error": self.last_error,
            "pending_interactions": [
                item.model_dump(mode="json", by_alias=True)
                for item in self.pending_interactions
            ],
            "child_workflow_run_id": self.child_workflow_run_id,
            "blocked_step_id": self.blocked_step_id,
            "parent_workflow_run_id": self.parent_workflow_run_id,
        }

    def pending_tool_calls(self) -> List[Dict[str, Any]]:
        """OpenAI-shaped pending tool_calls for handback_tools suspends."""
        calls: List[Dict[str, Any]] = []
        for item in self.pending_interactions:
            if item.kind != WorkflowSuspendReason.HANDBACK_TOOLS:
                continue
            calls.append(
                {
                    "tool_call_id": item.interaction_id,
                    "tool_name": item.tool_name or "",
                    "parameters": dict(item.parameters or {}),
                }
            )
        return calls


def _checkpoint_key(tenant_id: Optional[str], project_id: Optional[str], workflow_run_id: str) -> str:
    return scoped_key("workflow_checkpoint", tenant_id, project_id, workflow_run_id)


def _interaction_index_key(
    tenant_id: Optional[str], project_id: Optional[str], interaction_id: str
) -> str:
    return scoped_key("workflow_checkpoint:index", tenant_id, project_id, interaction_id)


def _change_tenant(tenant_id: Optional[str]) -> Optional[str]:
    """The tenant whose change log a write joins; None for a run without a usable tenant (Valkey-only)."""
    from motet.core.distributed.tenant_keys import is_usable_tenant_id

    tid = normalize_tenant_id(tenant_id)
    return tid if tid and is_usable_tenant_id(tid) else None


def _logical(tenant_id: str, key: str) -> str:
    """``key`` without its ``{tenant}:`` prefix: how the change log names it."""
    prefix = f"{tenant_id}:"
    return key[len(prefix):] if key.startswith(prefix) else key


def _paused_index_key(tenant_id: Optional[str], project_id: Optional[str]) -> str:
    """``{tenant}:workflow_checkpoint:paused:{project}``, the tenant's paused runs by their last write (no tenant: the platform's)."""
    from motet.core.distributed.tenant_keys import tenant_or_platform_key

    return tenant_or_platform_key(_change_tenant(tenant_id), f"workflow_checkpoint:paused:{project_id or 'default'}")


def _resume_lock_key(tenant_id: Optional[str], workflow_run_id: str) -> str:
    """The lease one resume (or cancel) of a run holds; in the tenant's ``{T}:lock:*``, which seats may take."""
    from motet.core.distributed.tenant_keys import scoped_lock_key

    return scoped_lock_key(tenant_id, f"workflow_resume:{workflow_run_id}")


def _control_key(
    tenant_id: Optional[str], project_id: Optional[str], workflow_run_id: str
) -> str:
    return scoped_key("workflow_control", tenant_id, project_id, workflow_run_id)


def _by_task_index_key(tenant_id: Optional[str], task_id: str) -> str:
    """``{tenant}:workflow_runs:by_task:{task_id}``: a task's workflow runs, under its tenant."""
    from motet.core.distributed.tenant_keys import is_usable_tenant_id, tenant_key

    tid = normalize_tenant_id(tenant_id)
    if not is_usable_tenant_id(tid):
        raise ValueError(f"the workflow-runs-by-task index needs a tenant (got {tenant_id!r})")
    return tenant_key(tid, f"workflow_runs:by_task:{task_id}")


def _encode_by_task_member(
    tenant_id: Optional[str], project_id: Optional[str], workflow_run_id: str
) -> str:
    tenant = normalize_tenant_id(tenant_id) or "global"
    project = (project_id or "").strip() or "default"
    return f"{tenant}{_BY_TASK_MEMBER_SEP}{project}{_BY_TASK_MEMBER_SEP}{workflow_run_id}"


def _decode_by_task_member(
    raw: Any,
) -> Optional[Tuple[Optional[str], str, str]]:
    text = redis_text(raw)
    parts = text.split(_BY_TASK_MEMBER_SEP)
    if len(parts) != 3 or not parts[2]:
        return None
    tenant = None if parts[0] in ("", "global") else parts[0]
    project = parts[1] or "default"
    return tenant, project, parts[2]


def _status_value(checkpoint: WorkflowCheckpoint) -> str:
    return (
        checkpoint.status.value
        if isinstance(checkpoint.status, WorkflowRunStatus)
        else str(checkpoint.status)
    )


def store_workflow_checkpoint(checkpoint: WorkflowCheckpoint) -> str:
    """Persist a workflow run checkpoint and reconcile its indexes, in one transaction with its change-log entries.

    The checkpoint is a sealed hash (``_envelope`` under the tenant's key,
    context ``workflow_checkpoint``); a run without a tenant is refused.
    Index entries and the paused-run set track ``status``: a paused run is
    discoverable by interaction id and enumerable per tenant, while a running or
    terminal run is neither (an answered interaction id must not resolve to a run
    that already consumed it). The checkpoint (its sealed mapping), each
    interaction index entry and the by-task membership each append a change
    (family ``workflow``), the checkpoint's carrying its paused-set entry, so
    the record rebuilds them as stored.
    """
    from motet.core.distributed.redis_manager import get_portal_redis_client

    now = time.time()
    checkpoint.updated_at = now
    is_paused = _status_value(checkpoint) == WorkflowRunStatus.PAUSED.value
    run_id = checkpoint.workflow_run_id
    key = _checkpoint_key(checkpoint.tenant_id, checkpoint.project_id, run_id)
    paused_key = _paused_index_key(checkpoint.tenant_id, checkpoint.project_id)
    tenant = _change_tenant(checkpoint.tenant_id)
    if not tenant:
        raise ValueError(f"workflow checkpoint {run_id}: a run needs a tenant; its checkpoint is sealed under the tenant's key")
    ttl = WORKFLOW_CHECKPOINT_TTL_SECONDS
    expires_at = now + ttl
    try:
        pipe = get_portal_redis_client(_SERVICE).pipeline()
        queue_sealed_blob(
            pipe, _SERVICE, key, checkpoint.to_storage_dict(), ttl,
            context=EncryptionContext.WORKFLOW_CHECKPOINT.value, tenant_id=checkpoint.tenant_id,
            project_id=checkpoint.project_id, principal_id=checkpoint.principal_id, change_family=CHANGE_FAMILY,
            change_indexes=[(_logical(tenant, paused_key), run_id, checkpoint.updated_at)] if is_paused else (),
        )
        if is_paused:
            for interaction_id in checkpoint.interaction_ids():
                queue_id_index(
                    pipe, _interaction_index_key(checkpoint.tenant_id, checkpoint.project_id, interaction_id),
                    target_field="workflow_run_id", target_id=run_id, ttl_seconds=ttl,
                    tenant_id=tenant, change_family=CHANGE_FAMILY,
                )
            pipe.zadd(paused_key, {run_id: checkpoint.updated_at})
        else:
            pipe.zrem(paused_key, run_id)
        _queue_by_task_index(pipe, checkpoint, tenant, expires_at)
        pipe.execute()
    except Exception as e:
        logger.error(
            "workflow_checkpoint_store_failed",
            workflow_run_id=run_id,
            workflow_id=checkpoint.workflow_id,
            status=_status_value(checkpoint),
            error=str(e),
            error_type=type(e).__name__,
            exc_info=True,
        )
        raise RuntimeError(f"failed to persist workflow_checkpoint: {e}") from e

    logger.info(
        "workflow_checkpoint_stored",
        workflow_run_id=run_id,
        workflow_id=checkpoint.workflow_id,
        status=_status_value(checkpoint),
        resume_epoch=checkpoint.resume_epoch,
        suspend_reason=checkpoint.suspend_reason.value
        if isinstance(checkpoint.suspend_reason, WorkflowSuspendReason)
        else checkpoint.suspend_reason,
        pending_count=len(checkpoint.pending_interactions),
        completed_count=len(checkpoint.completed_step_ids),
        ttl_seconds=ttl,
        change_logged=bool(tenant),
    )
    return run_id


def store_workflow_progress(checkpoint: WorkflowCheckpoint) -> bool:
    """Best-effort progress write for a running (not paused) run.

    Deliberately does not raise: progress records exist so a crashed or retried
    run can skip completed steps, and losing that bookkeeping is strictly better
    than failing a workflow whose steps all succeeded. Pause writes still go
    through ``store_workflow_checkpoint``, which does raise — a pause with no
    durable record is unresumable and must be loud.
    """
    try:
        store_workflow_checkpoint(checkpoint)
        return True
    except Exception as e:
        logger.error(
            "workflow_progress_checkpoint_failed",
            workflow_run_id=checkpoint.workflow_run_id,
            workflow_id=checkpoint.workflow_id,
            status=_status_value(checkpoint),
            completed_count=len(checkpoint.completed_step_ids),
            error=str(e),
            error_type=type(e).__name__,
        )
        return False


def clear_workflow_interaction_index(
    *,
    tenant_id: Optional[str],
    project_id: Optional[str],
    interaction_ids: List[str],
) -> None:
    """Drop index entries for interactions that have been answered."""
    from motet.core.distributed.redis_manager import get_portal_redis_client
    from motet.core.records import change_log

    ids = [str(i).strip() for i in interaction_ids if str(i or "").strip()]
    if not ids:
        return
    keys = [_interaction_index_key(tenant_id, project_id, i) for i in ids]
    tenant = _change_tenant(tenant_id)
    try:
        pipe = get_portal_redis_client(_SERVICE).pipeline()
        pipe.delete(*keys)
        if tenant:
            for index_key in keys:
                change_log.delete(pipe, tenant, _logical(tenant, index_key), family=CHANGE_FAMILY,
                                  kind=change_log.KIND_STRING)
        pipe.execute()
    except Exception as e:
        logger.warning(
            "workflow_interaction_index_clear_failed",
            key_count=len(keys),
            error=str(e),
            error_type=type(e).__name__,
        )


def claim_workflow_run_for_resume(
    *,
    tenant_id: Optional[str],
    project_id: Optional[str],
    workflow_run_id: str,
    expected_epoch: Optional[int] = None,
    task_id: Optional[str] = None,
) -> Optional[WorkflowCheckpoint]:
    """Transition a paused run to running so exactly one resume proceeds.

    ``task_id`` is the resuming task's: recorded on the checkpoint (and in
    ``{tenant}:workflow_runs:by_task``), so a reader following the run
    across its tasks finds the one that runs it now.

    Returns the freshly loaded checkpoint (status ``running``, epoch incremented)
    on success, or ``None`` when no stored record exists — an in-process executor
    call with a hand-built checkpoint is legitimate and stays unguarded. Raises
    ``WorkflowResumeConflict`` when a stored run is already running, terminal, or
    at a different epoch, which is what makes a replayed resume payload safe.

    The read-check-write runs under a DistributedLock: two clients answering the
    same handback simultaneously would otherwise both observe ``paused``.
    """
    from motet.core.distributed.redis_manager import acquire_distributed_lock_sync

    lock = acquire_distributed_lock_sync(
        _SERVICE,
        _resume_lock_key(tenant_id, workflow_run_id),
        ttl_seconds=WORKFLOW_RESUME_LOCK_TTL_SECONDS,
    )
    if not lock:
        raise WorkflowResumeConflict(
            f"workflow run '{workflow_run_id}' is being resumed by another worker"
        )
    try:
        checkpoint = load_workflow_checkpoint(
            tenant_id=tenant_id, project_id=project_id, workflow_run_id=workflow_run_id
        )
        if checkpoint is None:
            logger.debug(
                "workflow_resume_claim_no_stored_record",
                workflow_run_id=workflow_run_id,
            )
            return None

        status = _status_value(checkpoint)
        if status != WorkflowRunStatus.PAUSED.value:
            raise WorkflowResumeConflict(
                f"workflow run '{workflow_run_id}' is not awaiting resume "
                f"(status={status}); a duplicate resume payload was rejected to "
                "avoid re-running completed steps"
            )
        if expected_epoch is not None and int(expected_epoch) != int(
            checkpoint.resume_epoch
        ):
            raise WorkflowResumeConflict(
                f"workflow run '{workflow_run_id}' is at resume epoch "
                f"{checkpoint.resume_epoch}, payload targets {expected_epoch}"
            )

        answered_ids = checkpoint.interaction_ids()
        checkpoint.status = WorkflowRunStatus.RUNNING
        checkpoint.resume_epoch = int(checkpoint.resume_epoch) + 1
        if task_id:
            checkpoint.task_id = str(task_id)
        # The steps the paused command started from are not this resume's; the
        # resume records its own when it first writes the run.
        checkpoint.start_step_ids = None
        store_workflow_checkpoint(checkpoint)
        clear_workflow_interaction_index(
            tenant_id=tenant_id, project_id=project_id, interaction_ids=answered_ids
        )
        logger.info(
            "workflow_resume_claimed",
            workflow_run_id=workflow_run_id,
            workflow_id=checkpoint.workflow_id,
            resume_epoch=checkpoint.resume_epoch,
        )
        return checkpoint
    finally:
        try:
            lock.release_sync()
        except Exception as e:
            logger.warning(
                "workflow_resume_lock_release_failed",
                workflow_run_id=workflow_run_id,
                error=str(e),
                error_type=type(e).__name__,
            )


def release_workflow_run_to_paused(checkpoint: WorkflowCheckpoint) -> None:
    """Return a claimed run to ``paused`` after a rejected resume payload.

    A malformed payload (missing observation, wrong decision value) must not
    strand the run: the interactions are still outstanding, so re-publish them
    and let a corrected payload through. The epoch stays incremented, so the
    rejected payload itself cannot be replayed.
    """
    checkpoint.status = WorkflowRunStatus.PAUSED
    try:
        store_workflow_checkpoint(checkpoint)
    except Exception as e:
        logger.error(
            "workflow_resume_release_failed",
            workflow_run_id=checkpoint.workflow_run_id,
            error=str(e),
            error_type=type(e).__name__,
        )


def _queue_by_task_index(pipe: Any, checkpoint: WorkflowCheckpoint, tenant: Optional[str], expires_at: float) -> None:
    """Queue the ``{tenant}:workflow_runs:by_task:{task_id}`` upkeep (the task→workflow bridge) on ``pipe``."""
    from motet.core.records import change_log

    task_id = (checkpoint.task_id or "").strip()
    if not task_id or not checkpoint.workflow_run_id or tenant is None:
        return
    key = _by_task_index_key(checkpoint.tenant_id, task_id)
    member = _encode_by_task_member(
        checkpoint.tenant_id, checkpoint.project_id, checkpoint.workflow_run_id
    )
    status = _status_value(checkpoint)
    if status in {s.value for s in TERMINAL_WORKFLOW_RUN_STATUSES}:
        pipe.srem(key, member)
        change_log.delete(pipe, tenant, _logical(tenant, key), family=CHANGE_FAMILY, member=member,
                          kind=change_log.KIND_MEMBER)
        return
    pipe.sadd(key, member)
    pipe.expire(key, WORKFLOW_CHECKPOINT_TTL_SECONDS)
    change_log.add_member(pipe, tenant, _logical(tenant, key), member, family=CHANGE_FAMILY, expires_at=expires_at)


def list_workflow_runs_for_task(task_id: Optional[str], tenant_id: Optional[str]) -> List[Dict[str, str]]:
    """Return ``[{tenant_id, project_id, workflow_run_id}, ...]`` for a Motet task of ``tenant_id``."""
    tid = (task_id or "").strip()
    if not tid:
        return []
    key = _by_task_index_key(tenant_id, tid)
    try:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        client = get_sync_redis_client(_SERVICE)
        members = client.smembers(key) or set()
        if not isinstance(members, (set, list, tuple, frozenset)):
            return []
    except Exception as e:
        logger.warning(
            "workflow_by_task_list_failed",
            task_id=tid,
            error=str(e),
            error_type=type(e).__name__,
        )
        return []

    out: List[Dict[str, str]] = []
    for raw in members:
        decoded = _decode_by_task_member(raw)
        if decoded is None:
            continue
        tenant, project, run_id = decoded
        out.append(
            {
                "tenant_id": tenant or "",
                "project_id": project,
                "workflow_run_id": run_id,
            }
        )
    return out


def _wake_workflow_control_waiters(workflow_run_id: str, tenant_id: Optional[str]) -> int:
    """LPUSH wake onto each of the run's registered waiters' cancel lists (the run's tenant's). Returns count."""
    from motet.core.distributed.task_control import _wake_registered_cancel_waiters

    return _wake_registered_cancel_waiters(workflow_run_id, tenant_id=tenant_id)


def peek_workflow_run_control(
    *,
    tenant_id: Optional[str],
    project_id: Optional[str],
    workflow_run_id: str,
) -> Optional[Dict[str, Any]]:
    """Non-consuming read of an operator pause/cancel signal."""
    if not workflow_run_id:
        return None
    return load_json_blob(
        _SERVICE,
        _control_key(tenant_id, project_id, workflow_run_id),
        error_label="workflow_control",
    )


def clear_workflow_run_control(
    *,
    tenant_id: Optional[str],
    project_id: Optional[str],
    workflow_run_id: str,
) -> None:
    """Drop a control signal after the executor honors it (best-effort)."""
    if not workflow_run_id:
        return
    try:
        from motet.core.distributed.redis_manager import get_portal_redis_client

        get_portal_redis_client(_SERVICE).delete(
            _control_key(tenant_id, project_id, workflow_run_id)
        )
    except Exception as e:
        logger.warning(
            "workflow_control_clear_failed",
            workflow_run_id=workflow_run_id,
            error=str(e),
            error_type=type(e).__name__,
        )


def _write_workflow_run_control(
    *,
    tenant_id: Optional[str],
    project_id: Optional[str],
    workflow_run_id: str,
    action: WorkflowControlAction,
    principal_id: Optional[str],
    reason: Optional[str],
) -> Dict[str, Any]:
    """Persist a control signal. Cancel wins over a prior pause request."""
    existing = peek_workflow_run_control(
        tenant_id=tenant_id, project_id=project_id, workflow_run_id=workflow_run_id
    )
    if (
        existing
        and str(existing.get("action")) == WorkflowControlAction.CANCEL.value
        and action == WorkflowControlAction.PAUSE
    ):
        return existing

    payload: Dict[str, Any] = {
        "action": action.value,
        "requested_at": time.time(),
        "requested_by": principal_id,
        "reason": reason,
    }
    store_json_blob(
        _SERVICE,
        _control_key(tenant_id, project_id, workflow_run_id),
        payload,
        WORKFLOW_CHECKPOINT_TTL_SECONDS,
        error_label="workflow_control",
    )
    woken = _wake_workflow_control_waiters(workflow_run_id, tenant_id)
    if woken:
        logger.info(
            "workflow_control_waiters_woken",
            workflow_run_id=workflow_run_id,
            action=action.value,
            waiters_woken=woken,
        )
    if action == WorkflowControlAction.CANCEL:
        try:
            from motet.core.distributed.task_control import request_scope_cancel

            request_scope_cancel(
                workflow_run_id,
                reason=reason,
                principal_id=principal_id,
                source="workflow_control",
                tenant_id=tenant_id,
            )
        except Exception as e:
            logger.warning(
                "workflow_control_scope_cancel_failed",
                workflow_run_id=workflow_run_id,
                error=str(e),
                error_type=type(e).__name__,
            )
    return payload


def _mark_run_cancelled(checkpoint: WorkflowCheckpoint) -> WorkflowCheckpoint:
    """Persist terminal cancelled status and drop indexes / control signal."""
    answered_ids = checkpoint.interaction_ids()
    checkpoint.status = WorkflowRunStatus.CANCELLED
    checkpoint.suspend_reason = WorkflowSuspendReason.NONE
    checkpoint.pending_interactions = []
    checkpoint.child_workflow_run_id = None
    checkpoint.blocked_step_id = None
    store_workflow_checkpoint(checkpoint)
    clear_workflow_interaction_index(
        tenant_id=checkpoint.tenant_id,
        project_id=checkpoint.project_id,
        interaction_ids=answered_ids,
    )
    clear_workflow_run_control(
        tenant_id=checkpoint.tenant_id,
        project_id=checkpoint.project_id,
        workflow_run_id=checkpoint.workflow_run_id,
    )
    return checkpoint


def request_workflow_run_control(
    *,
    tenant_id: Optional[str],
    project_id: Optional[str],
    workflow_run_id: str,
    action: str,
    principal_id: Optional[str] = None,
    reason: Optional[str] = None,
    _cascade_depth: int = 0,
) -> Dict[str, Any]:
    """Operator pause or cancel for a checkpointed workflow run.

    * **Paused + cancel** — terminal ``cancelled`` immediately (under the resume
      lock so it cannot race a claim).
    * **Running + cancel/pause** — Redis control signal + per-waiter LPUSH wake
      (ADR-0131); the executor honors at the next level boundary, and parked
      ``WorkerCommunicator`` waiters unwind on cancel (cooperative; in-flight
      leaf work may finish its current unit).
    * **Paused + pause** — no-op success (already paused).
    * Nesting: cancel/pause cascades to ``child_workflow_run_id``; cancel of a
      leaf also cancels a parent that is blocked on that child.
    """
    from motet.core.distributed.redis_manager import acquire_distributed_lock_sync

    if _cascade_depth > WORKFLOW_MAX_NESTING_DEPTH + 2:
        raise RuntimeError(
            f"workflow run control cascade exceeded depth for '{workflow_run_id}'"
        )

    action_norm = (action or "").strip().lower()
    try:
        control_action = WorkflowControlAction(action_norm)
    except ValueError as e:
        raise ValueError(
            f"workflow run control action must be 'pause' or 'cancel', got '{action}'"
        ) from e

    if not workflow_run_id:
        raise ValueError("workflow_run_id is required")

    checkpoint = load_workflow_checkpoint(
        tenant_id=tenant_id, project_id=project_id, workflow_run_id=workflow_run_id
    )
    if checkpoint is None:
        raise ValueError(
            f"workflow run '{workflow_run_id}' not found or expired"
        )

    status = _status_value(checkpoint)
    if status == WorkflowRunStatus.CANCELLED.value:
        return {
            "status": "cancelled",
            "workflow_run_id": workflow_run_id,
            "action": control_action.value,
            "applied": True,
            "already_terminal": True,
        }
    if status in (
        WorkflowRunStatus.COMPLETED.value,
        WorkflowRunStatus.FAILED.value,
    ):
        raise WorkflowRunControlConflict(
            f"workflow run '{workflow_run_id}' is terminal (status={status}); "
            f"cannot {control_action.value}"
        )

    # Cascade to nested child first so the leaf stops before the parent frame.
    child_id = str(getattr(checkpoint, "child_workflow_run_id", None) or "").strip()
    child_result: Optional[Dict[str, Any]] = None
    if child_id:
        try:
            child_result = request_workflow_run_control(
                tenant_id=tenant_id,
                project_id=project_id,
                workflow_run_id=child_id,
                action=control_action.value,
                principal_id=principal_id,
                reason=reason,
                _cascade_depth=_cascade_depth + 1,
            )
        except (ValueError, WorkflowRunControlConflict) as e:
            logger.info(
                "workflow_control_child_cascade_skipped",
                parent_run_id=workflow_run_id,
                child_run_id=child_id,
                error=str(e),
            )

    if control_action == WorkflowControlAction.PAUSE:
        if status == WorkflowRunStatus.PAUSED.value:
            return {
                "status": "paused",
                "workflow_run_id": workflow_run_id,
                "action": "pause",
                "applied": True,
                "already_paused": True,
                "child": child_result,
            }
        # running → cooperative pause signal
        _write_workflow_run_control(
            tenant_id=tenant_id,
            project_id=project_id,
            workflow_run_id=workflow_run_id,
            action=WorkflowControlAction.PAUSE,
            principal_id=principal_id,
            reason=reason,
        )
        logger.info(
            "workflow_pause_requested",
            workflow_run_id=workflow_run_id,
            principal_id=principal_id,
        )
        return {
            "status": "pause_requested",
            "workflow_run_id": workflow_run_id,
            "action": "pause",
            "applied": False,
            "child": child_result,
        }

    # CANCEL
    if status == WorkflowRunStatus.PAUSED.value:
        lock = acquire_distributed_lock_sync(
            _SERVICE,
            _resume_lock_key(tenant_id, workflow_run_id),
            ttl_seconds=WORKFLOW_RESUME_LOCK_TTL_SECONDS,
        )
        if not lock:
            raise WorkflowRunControlConflict(
                f"workflow run '{workflow_run_id}' is being resumed; retry cancel"
            )
        try:
            fresh = load_workflow_checkpoint(
                tenant_id=tenant_id,
                project_id=project_id,
                workflow_run_id=workflow_run_id,
            )
            if fresh is None:
                raise ValueError(
                    f"workflow run '{workflow_run_id}' not found or expired"
                )
            fresh_status = _status_value(fresh)
            if fresh_status == WorkflowRunStatus.CANCELLED.value:
                result = {
                    "status": "cancelled",
                    "workflow_run_id": workflow_run_id,
                    "action": "cancel",
                    "applied": True,
                    "already_terminal": True,
                    "child": child_result,
                }
            elif fresh_status != WorkflowRunStatus.PAUSED.value:
                # Claimed between our load and lock — fall through to signal.
                _write_workflow_run_control(
                    tenant_id=tenant_id,
                    project_id=project_id,
                    workflow_run_id=workflow_run_id,
                    action=WorkflowControlAction.CANCEL,
                    principal_id=principal_id,
                    reason=reason,
                )
                result = {
                    "status": "cancel_requested",
                    "workflow_run_id": workflow_run_id,
                    "action": "cancel",
                    "applied": False,
                    "child": child_result,
                }
            else:
                _mark_run_cancelled(fresh)
                logger.info(
                    "workflow_run_cancelled",
                    workflow_run_id=workflow_run_id,
                    principal_id=principal_id,
                    mode="immediate",
                )
                result = {
                    "status": "cancelled",
                    "workflow_run_id": workflow_run_id,
                    "action": "cancel",
                    "applied": True,
                    "child": child_result,
                }
        finally:
            try:
                lock.release_sync()
            except Exception as e:
                logger.warning(
                    "workflow_control_lock_release_failed",
                    workflow_run_id=workflow_run_id,
                    error=str(e),
                    error_type=type(e).__name__,
                )
    else:
        # running → cooperative cancel signal
        _write_workflow_run_control(
            tenant_id=tenant_id,
            project_id=project_id,
            workflow_run_id=workflow_run_id,
            action=WorkflowControlAction.CANCEL,
            principal_id=principal_id,
            reason=reason,
        )
        logger.info(
            "workflow_cancel_requested",
            workflow_run_id=workflow_run_id,
            principal_id=principal_id,
        )
        result = {
            "status": "cancel_requested",
            "workflow_run_id": workflow_run_id,
            "action": "cancel",
            "applied": False,
            "child": child_result,
        }

    # Cancel a parent that is blocked waiting on this child.
    parent_id = str(getattr(checkpoint, "parent_workflow_run_id", None) or "").strip()
    if parent_id and control_action == WorkflowControlAction.CANCEL:
        parent = load_workflow_checkpoint(
            tenant_id=tenant_id, project_id=project_id, workflow_run_id=parent_id
        )
        if (
            parent is not None
            and str(parent.child_workflow_run_id or "") == workflow_run_id
            and _status_value(parent) not in (
                WorkflowRunStatus.COMPLETED.value,
                WorkflowRunStatus.FAILED.value,
                WorkflowRunStatus.CANCELLED.value,
            )
        ):
            try:
                result["parent"] = request_workflow_run_control(
                    tenant_id=tenant_id,
                    project_id=project_id,
                    workflow_run_id=parent_id,
                    action="cancel",
                    principal_id=principal_id,
                    reason=reason,
                    _cascade_depth=_cascade_depth + 1,
                )
            except (ValueError, WorkflowRunControlConflict) as e:
                logger.info(
                    "workflow_control_parent_cascade_skipped",
                    child_run_id=workflow_run_id,
                    parent_run_id=parent_id,
                    error=str(e),
                )
    return result


# Index entries read at a time when a list is held to one person's runs.
_PAUSED_SCAN_BATCH = 100


def list_paused_workflow_runs(
    *,
    tenant_id: Optional[str],
    project_id: Optional[str],
    limit: int = 50,
    offset: int = 0,
    principal_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Enumerate a project's paused runs, newest first: ``principal_id``'s own when it is named, else every one.

    ``offset`` and ``limit`` count the runs returned, so one person's page is
    full while they have runs left. Self-healing: members whose checkpoint
    expired or moved on are pruned from the index as they are encountered, so
    TTL expiry does not leave phantom rows.
    """
    owner = str(principal_id or "").strip()
    skip, want = max(int(offset), 0), max(int(limit), 1)
    try:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        client = get_sync_redis_client(_SERVICE)
        paused_key = _paused_index_key(tenant_id, project_id)
    except Exception as e:
        logger.warning("workflow_paused_index_read_failed", tenant_id=tenant_id, error=str(e),
                       error_type=type(e).__name__)
        return []

    runs: List[Dict[str, Any]] = []
    # Every run: the index is the list, so start at the offset. One person's: walk it from the top and count theirs.
    position = 0 if owner else skip
    to_skip = skip if owner else 0
    while len(runs) < want:
        batch = _PAUSED_SCAN_BATCH if owner else want - len(runs)
        try:
            # redis-py stubs type sync zrevrange as Awaitable in some versions.
            members = cast(Any, client.zrevrange(paused_key, position, position + batch - 1))
        except Exception as e:
            logger.warning("workflow_paused_index_read_failed", tenant_id=tenant_id, error=str(e),
                           error_type=type(e).__name__)
            return runs
        if not members:
            break
        pruned = 0
        for member in members:
            if len(runs) >= want:
                break
            run_id = redis_text(member)
            try:
                checkpoint = load_workflow_checkpoint(
                    tenant_id=tenant_id, project_id=project_id, workflow_run_id=run_id
                )
            except RecordUnreadable:
                # Logged by unreadable_record; one bad run must not hide the rest.
                continue
            if checkpoint is None or _status_value(checkpoint) != WorkflowRunStatus.PAUSED.value:
                try:
                    client.zrem(paused_key, run_id)
                    pruned += 1
                except Exception:
                    logger.debug("workflow_paused_index_prune_failed", workflow_run_id=run_id)
                continue
            if owner and str(checkpoint.principal_id or "").strip() != owner:
                continue
            if to_skip:
                to_skip -= 1
                continue
            runs.append(checkpoint.summary())
        # A pruned entry moved the ones after it up by one.
        position += len(members) - pruned
        if len(members) < batch:
            break
    return runs


def load_workflow_checkpoint(
    *,
    tenant_id: Optional[str],
    project_id: Optional[str],
    workflow_run_id: str,
) -> Optional[WorkflowCheckpoint]:
    """Load a checkpoint by run id (non-consuming).

    Returns None when no record exists (never written or expired). Raises
    ``RecordUnreadable`` when a row is stored under the key and does not open
    or is not a schema_version 1 workflow checkpoint; a Valkey outage
    propagates.
    """
    if not workflow_run_id:
        return None
    key = _checkpoint_key(tenant_id, project_id, workflow_run_id)
    data = load_sealed_blob(
        _SERVICE, key, context=EncryptionContext.WORKFLOW_CHECKPOINT.value,
        tenant_id=tenant_id, project_id=project_id, error_label="workflow_checkpoint",
    )
    if not data:
        return None
    try:
        return WorkflowCheckpoint.from_storage_dict(data)
    except ValueError as e:
        raise unreadable_record(_SERVICE, key, tenant_id, e) from e


def find_workflow_run_id_by_interaction(
    *,
    tenant_id: Optional[str],
    project_id: Optional[str],
    interaction_id: str,
) -> Optional[str]:
    """Resolve a pending interaction id to its workflow_run_id."""
    if not interaction_id:
        return None
    return lookup_id_index(
        _SERVICE,
        _interaction_index_key(tenant_id, project_id, interaction_id),
        target_field="workflow_run_id",
        error_label="workflow_checkpoint_index",
    )
