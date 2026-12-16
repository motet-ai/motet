"""
Motet - Workflow Executor Steps Mixin

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-14

Description:
    Step and level execution for WorkflowExecutor: parallel/sequential levels,
    single-step dispatch, sequential foreach / until loops, skip conditions,
    workflow_step events, and model-metadata stamping for nested tools.

Dependencies:
    - motet.core.workers.sync_portal: portal_run_many for a level of a run with no journal
    - motet.core.workers.concurrency_primitives: worker_sleep
    - motet.core.conversations.lineage: isolated conversation minting
    - motet.core.workflow.utils: substitute_parameters, command lookup
    - structlog via self.logger on WorkflowExecutor

Usage:
    class WorkflowExecutor(WorkflowSuspendMixin, WorkflowResumeMixin, WorkflowStepsMixin):
        ...

Notes:
    - Nesting-depth violations re-raise from level helpers so the run fails
      loudly instead of marking a step failed and continuing (#189).
    - Foreach iterations are fail-fast; continue_on_failure applies to the
      whole step after retries.
    - A parallel level of a resumable run (one with a continuation journal)
      is one ``motet.join``: the journal takes each wait's index in call
      order, which steps on their own threads would break. The join
      suspends when MOTET_WORKFLOW_SUSPEND_WAITS is on (the worker slot is
      released for the barrier) and parks otherwise. A run with no journal
      runs a level's steps side by side with ``portal_run_many``.
    - A step that cannot be prepared (unknown command, bad step data) emits a
      failed ``workflow_step`` before raising, so a watcher sees it; a stream
      write that fails is logged as a warning, never swallowed.
    - A failed step's ``workflow_step`` frame carries ``code``, a fixed
      ``error`` message, ``retryable`` and ``error_ref`` (the failing
      command's id); the error text is logged as ``workflow_step_failed``.
    - A step's command carries the step in its metadata
      (``WORKFLOW_STEP_META_KEY``); ``step_of_workflow`` answers only for that
      command, so ``core.tool_execution`` can mark its frames as the step's.
    - A step's ``completed`` time is its command's own execution time, not
      the clock across a suspended wait: ``last_metadata`` for a single step,
      each child's ``last_join_metadata`` for steps run side by side, and the
      iterations' times added up for a foreach step.
    - A step whose agent turn ends with ``stop_reason: "error"`` fails like a
      step whose command raised (retries, fallback and continue_on_failure
      apply). A step skipped because a required dependency did not succeed
      records ``cause: dependency`` and its dependents skip too; one skipped
      by its own ``skip_condition`` records ``cause: condition`` and its
      dependents run. ``required_step_failures`` names the steps that keep a
      run from completing.
    - Isolated conversation mint is allocated once so journal re-entry
      reuses the same child ids. ``conversation_scope=run`` mints one
      child for the whole run; step ``conversation_scope=step`` still wins.
"""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, cast

from ..conversations.lineage import IsolatedConversation, mint_isolated_conversation
from ..workers.concurrency_primitives import worker_sleep
from .utils import substitute_parameters

if TYPE_CHECKING:
    import structlog


#: Command metadata naming the workflow step a command runs for (``step_of_workflow``).
WORKFLOW_STEP_META_KEY = "workflow_step"

#: Why a step was skipped: a required dependency did not succeed (the skip
#: carries to its dependents), or its own ``skip_condition`` held (a branch
#: not taken; dependents still run).
SKIP_CAUSE_DEPENDENCY = "dependency"
SKIP_CAUSE_CONDITION = "condition"

#: The stop reason an agent turn reports when its model call failed.
_TURN_ERROR_STOP_REASON = "error"


class StepTurnFailed(RuntimeError):
    """A step's agent turn ended in a model error rather than an answer."""


class WorkflowStepsFailed(RuntimeError):
    """A run finished with required steps that failed or were skipped for them.

    ``step_results`` holds every step's result, the failed ones included.
    """

    def __init__(self, message: str, step_results: Dict[str, Any]) -> None:
        super().__init__(message)
        self.step_results = step_results


def step_turn_error(result: Any) -> Optional[str]:
    """The error of a step whose agent turn ended in a model error, else None.

    ``core.agent_turn`` returns normally when its model call fails, with
    ``stop_reason: "error"`` and the error text as ``final_response``; a
    workflow counts that step as failed, so its dependents do not read the
    error as an answer.
    """
    if not isinstance(result, dict) or result.get("stop_reason") != _TURN_ERROR_STOP_REASON:
        return None
    text = str(result.get("final_response") or "").strip()
    return text or "the agent's turn ended with a model error"


def required_step_failures(workflow: Any, results: Dict[str, Any]) -> List[str]:
    """One line per step that keeps the run from completing.

    A step counts when it failed (or errored) and is not ``continue_on_failure``,
    or when it was skipped because a required dependency did not succeed.
    A step skipped by its own ``skip_condition`` does not count.
    """
    lines: List[str] = []
    for step_id, result in results.items():
        if not isinstance(result, dict):
            continue
        status = result.get("status")
        step = workflow.steps.get(step_id)
        if status in ("failed", "error"):
            if step is not None and getattr(step, "continue_on_failure", False):
                continue
            error = str(result.get("error") or status)
            lines.append(f"{step_id} failed: {error[:300]}")
        elif status == "skipped" and result.get("cause") == SKIP_CAUSE_DEPENDENCY:
            lines.append(f"{step_id} skipped: {result.get('reason')}")
    return lines


def step_of_workflow(motet: Any) -> Optional[Dict[str, str]]:
    """The workflow step this command runs as (``workflow_id``, ``step_id``), or None.

    Only the step's own command answers: the mark rides on metadata every
    nested command inherits, so a command whose parent is not the workflow
    (a tool an agent step calls) is not the step.
    """
    metadata = getattr(motet, "metadata", None)
    mark = metadata.get(WORKFLOW_STEP_META_KEY) if isinstance(metadata, dict) else None
    if not isinstance(mark, dict):
        return None
    parent = getattr(getattr(motet, "distributed_context", None), "parent_command_id", None)
    if not parent or parent != mark.get("workflow_command_id"):
        return None
    return {"workflow_id": str(mark.get("workflow_id") or ""), "step_id": str(mark.get("step_id") or "")}


def _ran_ms(metadata: Any) -> Optional[int]:
    """A command's own execution time from its envelope metadata (object or dict), or None."""
    ran = metadata.get("execution_time_ms") if isinstance(metadata, dict) else getattr(metadata, "execution_time_ms", None)
    if isinstance(ran, (int, float)) and not isinstance(ran, bool) and ran > 0:
        return int(ran)
    return None


def _step_duration_ms(motet: Any, started: float) -> int:
    """How long a step's command ran: its own execution time, else the time since ``started``.

    A suspended wait re-enters the workflow body and replays the child's
    saved result, so the clock here would only measure the replay.
    """
    ran = _ran_ms(getattr(motet, "last_metadata", None))
    return ran if ran is not None else int((time.time() - started) * 1000)


def _root_hint(motet: Any) -> Optional[str]:
    """Root conversation id from turn metadata, or None when unset."""
    meta = getattr(motet, "metadata", None)
    if not isinstance(meta, dict):
        return None
    root = str(meta.get("root_conversation_id") or "").strip()
    return root or None


#: Runtime metadata: IsolatedConversation pointers for conversation_scope=run.
_RUN_ISOLATE_META_KEY = "_run_isolated_conversation"


def _isolate_once_id(motet: Any, step_id: str, iteration: Optional[int] = None) -> Optional[str]:
    """Once-cache key for isolate mint so journal re-entry reuses the same id."""
    command_id = getattr(motet, "command_id", None)
    if not isinstance(command_id, str) or not command_id.strip():
        return None
    command_id = command_id.strip()
    if iteration is None:
        return f"{command_id}:{step_id}"
    return f"{command_id}:{step_id}:{iteration}"


def _step_owns_conversation(step: Any) -> bool:
    """True when the step mints its own child (conversation_scope=step)."""
    return getattr(step, "conversation_scope", "inherit") == "step"


def _run_isolated_conversation(workflow: Any) -> Optional[IsolatedConversation]:
    """Child conversation minted for conversation_scope=run, or None."""
    raw = (getattr(workflow, "metadata", None) or {}).get(_RUN_ISOLATE_META_KEY)
    if not isinstance(raw, dict):
        return None
    cid = str(raw.get("conversation_id") or "").strip()
    if not cid:
        return None
    return IsolatedConversation(
        conversation_id=cid,
        parent_conversation_id=str(raw.get("parent_conversation_id") or ""),
        root_conversation_id=str(raw.get("root_conversation_id") or ""),
    )


@dataclass
class _PreparedStep:
    """Resolved step command ready for ``motet.do`` or ``motet.join``."""

    implementation: Any
    data: Any
    execution_kwargs: Dict[str, Any]
    isolated: Optional[IsolatedConversation]
    emit_id: str
    emit_name: str


class WorkflowStepsMixin:
    """Level / step / loop execution helpers for WorkflowExecutor."""

    # Provided by WorkflowExecutor.__init__ (pyright mixin surface).
    logger: "structlog.stdlib.BoundLogger"

    def _ensure_run_isolated_conversation(self, workflow: Any, motet: Any) -> None:
        """Mint one child conversation for conversation_scope=run (replay-safe)."""
        if getattr(workflow, "conversation_scope", "inherit") != "run":
            return
        iso = mint_isolated_conversation(
            getattr(motet, "conversation_id", None),
            tenant_id=getattr(motet, "tenant_id", None),
            kind="workflow_run_isolate",
            root_conversation_id=_root_hint(motet),
            once_id=_isolate_once_id(motet, "run"),
            redis_client=getattr(motet, "redis", None),
        )
        meta = dict(getattr(workflow, "metadata", None) or {})
        meta[_RUN_ISOLATE_META_KEY] = {
            "conversation_id": iso.conversation_id,
            "parent_conversation_id": iso.parent_conversation_id,
            "root_conversation_id": iso.root_conversation_id,
        }
        workflow.metadata = meta
        self.logger.info(
            "workflow_run_conversation_isolated",
            workflow_id=getattr(workflow, "workflow_id", None),
            conversation_id=iso.conversation_id,
            parent_conversation_id=iso.parent_conversation_id,
        )

    def _emit_workflow_step_event(
        self,
        motet,
        workflow_id: str,
        workflow_name: str,
        step_id: str,
        step_name: str,
        command_type: str,
        status: str = "started",
        stream_key: Optional[str] = None,
        duration_ms: Optional[int] = None,
        error: Any = None,
        error_ref: Optional[str] = None,
    ) -> None:
        """Stream ``workflow_step`` and publish it on the event bus.

        A failed step carries a client-safe failure (``code``, a fixed
        ``error`` message, ``retryable``, ``error_ref``), never the error
        text. ``error_ref`` is the id of the command that failed (this
        workflow's own when the step's command is unknown); the full error is
        logged here under it.
        """
        import json

        from motet.core.commands.public_errors import PublicErrorCode, stream_failure

        try:
            event_data: Dict[str, Any] = {
                "workflow_id": workflow_id,
                "workflow_name": workflow_name,
                "step_id": step_id,
                "step_name": step_name,
                "command_type": command_type,
                "status": status,
            }
            if duration_ms is not None:
                event_data["duration_ms"] = duration_ms
            if error is not None:
                ref = error_ref or getattr(error, "command_id", None) or getattr(motet, "command_id", None)
                failure = stream_failure(
                    error,
                    code=PublicErrorCode.STEP_FAILED,
                    message=f"The workflow step '{step_name or step_id}' failed.",
                )
                event_data["error"] = failure.message
                event_data["code"] = failure.code.value
                event_data["retryable"] = failure.retryable
                event_data["retry_after_seconds"] = failure.retry_after_seconds
                event_data["error_ref"] = ref
                self.logger.warning(
                    "workflow_step_failed",
                    workflow_id=workflow_id,
                    step_id=step_id,
                    command_type=command_type,
                    error_ref=ref,
                    error=str(error),
                    error_type=type(error).__name__,
                )

            if motet and hasattr(motet, "stream_event"):
                try:
                    motet.stream_event("workflow_step", stream_key=stream_key, data=json.dumps(event_data))
                except Exception as stream_err:
                    # A watcher of the run loses this step: say so, do not fail the step.
                    self.logger.warning(
                        "workflow_step_stream_failed",
                        workflow_id=workflow_id,
                        step_id=step_id,
                        status=status,
                        error=str(stream_err),
                        error_type=type(stream_err).__name__,
                        exc_info=True,
                    )

            if motet and hasattr(motet, "events") and motet.events:
                bus_event_data = {
                    "kind": "workflow_step",
                    "task_id": motet.task_id,
                    "trace_id": motet.task_id,
                    "source": "workflow",
                    **event_data,
                    "timestamp": datetime.utcnow().isoformat(),
                }
                motet.publish_event(bus_event_data)
        except Exception as e:
            self.logger.warning(
                "workflow_step_event_emission_failed",
                workflow_id=workflow_id,
                step_id=step_id,
                error=str(e),
            )

    def _stamp_model_metadata_from_context(self, workflow, motet) -> None:
        """
        Copy workflow context model identity into MotetContext metadata.

        Workflow YAML often exposes ``provider`` / ``model_name`` as inputs
        (e.g. deep-research). Those land in ``workflow.context`` but not in
        ``motet.metadata``, so nested ``core.web_search`` could not use the
        LLM-native path. Stamp missing keys only — never overwrite agent/chat
        metadata already present on the parent command.
        """
        if motet is None:
            return
        ctx = getattr(workflow, "context", None) or {}
        if not isinstance(ctx, dict):
            return
        provider = str(ctx.get("model_provider") or ctx.get("provider") or "").strip()
        model_name = str(ctx.get("model_name") or "").strip()
        if not provider and not model_name:
            return

        # Prefer the live command-context dict. motet.metadata uses ``or {}``,
        # which returns a *new* empty dict when stored metadata is falsy ({}).
        meta: Optional[Dict[str, Any]] = None
        cmd = getattr(motet, "_command", None)
        dctx = getattr(cmd, "distributed_context", None) if cmd is not None else None
        if dctx is not None:
            existing = getattr(dctx, "metadata", None)
            if not isinstance(existing, dict):
                dctx.metadata = {}
                existing = dctx.metadata
            meta = existing
        else:
            fb = getattr(motet, "_metadata_fallback", None)
            if isinstance(fb, dict):
                meta = fb
            else:
                try:
                    motet._metadata_fallback = {}
                    meta = motet._metadata_fallback
                except Exception:
                    raw = getattr(motet, "metadata", None)
                    meta = raw if isinstance(raw, dict) else None

        if not isinstance(meta, dict):
            return

        stamped: Dict[str, str] = {}
        if provider and not str(meta.get("model_provider") or "").strip():
            meta["model_provider"] = provider
            stamped["model_provider"] = provider
        if model_name and not str(meta.get("model_name") or "").strip():
            meta["model_name"] = model_name
            stamped["model_name"] = model_name
        if stamped:
            self.logger.info(
                "workflow_model_metadata_stamped",
                workflow_id=getattr(workflow, "workflow_id", None),
                **stamped,
            )

    def _merge_step_result(self, workflow, step_id: str, result: Any) -> None:
        workflow.context[step_id] = result

    def _execute_level_parallel(self, workflow, level, motet):
        from motet.core.commands.suspend_policy import journal_active

        # A resumable run journals each wait at an index taken in call order. Steps
        # on their own threads would record in completion order, so a run with a
        # journal joins the level (one entry); the join suspends or parks per
        # MOTET_WORKFLOW_SUSPEND_WAITS.
        if journal_active(motet):
            return self._execute_level_joined(workflow, level, motet)

        from motet.core.workers.sync_portal import portal_run_many

        parts = portal_run_many(
            self._execute_step,
            [(workflow.steps[sid], workflow, motet) for sid in level],
        )
        results = {}
        for sid, part in zip(level, parts):
            if isinstance(part, BaseException):
                if "nesting depth" in str(part).lower():
                    raise part
                results[sid] = {"status": "failed", "error": str(part)}
            else:
                results[sid] = part
        return results

    def _execute_level_joined(self, workflow, level, motet) -> Dict[str, Any]:
        """Run an independent level of a journaled run via ``motet.join``.

        Simple siblings join as one barrier, one journal entry; the join
        suspends (the parent holds no slot while they run) when
        MOTET_WORKFLOW_SUSPEND_WAITS is on and parks otherwise. Foreach /
        until steps stay sequential (they are already a loop), and so do
        steps with ``step_retry_attempts``, on ``do``, so the retry loop
        still applies.
        """
        results: Dict[str, Any] = {}
        joinable: List[str] = []
        sequential: List[str] = []
        for sid in level:
            step = workflow.steps[sid]
            skipped = self._skip_result(step, workflow)
            if skipped is not None:
                self.logger.info(
                    "Skipping step",
                    step_id=step.step_id,
                    reason=skipped["reason"],
                    workflow_id=workflow.workflow_id,
                )
                results[sid] = skipped
                continue
            if step.foreach or step.until or int(getattr(step, "step_retry_attempts", 0) or 0) > 0:
                sequential.append(sid)
            else:
                joinable.append(sid)

        if len(joinable) == 1 and not sequential:
            sid = joinable[0]
            results[sid] = self._execute_step_once(
                workflow.steps[sid], workflow, motet, context=workflow.context
            )
        elif len(joinable) > 1:
            results.update(self._join_simple_steps(workflow, joinable, motet))
        elif len(joinable) == 1:
            sequential = joinable + sequential

        for sid in sequential:
            try:
                results[sid] = self._execute_step(workflow.steps[sid], workflow, motet)
            except Exception as e:
                if "nesting depth" in str(e).lower():
                    raise
                results[sid] = {"status": "failed", "error": str(e)}
        return results

    def _join_simple_steps(self, workflow, step_ids: List[str], motet) -> Dict[str, Any]:
        """Prepare independent single-command steps and join them suspended."""
        from motet.core.commands.response_models import GatherExecutionError
        from motet.core.commands.suspend_policy import suspend_workflow_waits

        prepared: List[Tuple[str, _PreparedStep]] = []
        stream_key = getattr(motet, "stream_key", None)
        for sid in step_ids:
            step = workflow.steps[sid]
            item = self._prepare_step_call(
                step, workflow, motet, context=workflow.context
            )
            self._emit_workflow_step_event(
                motet=motet,
                workflow_id=workflow.workflow_id,
                workflow_name=workflow.name,
                step_id=item.emit_id,
                step_name=item.emit_name,
                command_type=step.command_type,
                status="started",
                stream_key=stream_key,
            )
            prepared.append((sid, item))

        # Each step's child carries the run's context and its own metadata and
        # conversation, built as ``motet.do`` builds one; calling the command
        # function itself would construct a command with no task or tenant.
        calls = [
            motet._build_child_command(item.implementation, data=item.data, **item.execution_kwargs)
            for _sid, item in prepared
        ]
        step_start = time.time()
        try:
            joined = motet.join(
                calls,
                fail_fast=False,
                suspend=suspend_workflow_waits(motet),
            )
        except GatherExecutionError as exc:
            joined = list(exc.partial_results)
        level_ms = int((time.time() - step_start) * 1000)
        # Each step's own run, from its child's metadata; a resumed join has no clock of its own.
        child_metadata = getattr(motet, "last_join_metadata", None)
        child_metadata = list(child_metadata) if isinstance(child_metadata, (list, tuple)) else []

        results: Dict[str, Any] = {}
        for index, ((sid, item), part) in enumerate(zip(prepared, joined)):
            step = workflow.steps[sid]
            ran = _ran_ms(child_metadata[index]) if index < len(child_metadata) else None
            duration_ms = ran if ran is not None else level_ms
            turn_error = step_turn_error(part)
            if (isinstance(part, dict) and part.get("_error")) or turn_error is not None:
                error = turn_error if turn_error is not None else str(part.get("message") or part.get("error") or part)
                self._emit_workflow_step_event(
                    motet=motet,
                    workflow_id=workflow.workflow_id,
                    workflow_name=workflow.name,
                    step_id=item.emit_id,
                    step_name=item.emit_name,
                    command_type=step.command_type,
                    status="failed",
                    stream_key=stream_key,
                    duration_ms=duration_ms,
                    error=error,
                    error_ref=part.get("command_id"),
                )
                results[sid] = {"status": "failed", "error": error}
                continue
            self._emit_workflow_step_event(
                motet=motet,
                workflow_id=workflow.workflow_id,
                workflow_name=workflow.name,
                step_id=item.emit_id,
                step_name=item.emit_name,
                command_type=step.command_type,
                status="completed",
                stream_key=stream_key,
                duration_ms=duration_ms,
            )
            results[sid] = part
        return results

    def _execute_level_sequential(self, workflow, level, motet):
        results = {}
        for sid in level:
            try:
                results[sid] = self._execute_step(workflow.steps[sid], workflow, motet)
            except Exception as e:
                # Nesting-budget violations are configuration / safety rails —
                # fail the workflow instead of marking the step failed and
                # continuing dependents (issue #189).
                if "nesting depth" in str(e).lower():
                    raise
                results[sid] = {"status": "failed", "error": str(e)}
        return results

    def _execute_step(self, step, workflow, motet) -> Dict[str, Any]:
        skipped = self._skip_result(step, workflow)
        if skipped is not None:
            self.logger.info("Skipping step", step_id=step.step_id, reason=skipped["reason"], workflow_id=workflow.workflow_id)
            return skipped

        if step.foreach or step.until:
            return self._execute_loop_step(step, workflow, motet)

        return self._execute_step_once(step, workflow, motet, context=workflow.context)

    def _execute_loop_step(self, step, workflow, motet) -> Dict[str, Any]:
        """Run step.command per foreach item, or until step.until holds (sequential)."""
        step_start_time = time.time()
        stream_key = getattr(motet, "stream_key", None)

        items = self._resolve_loop_items(step, workflow)
        if len(items) > step.max_loop_iterations:
            raise ValueError(
                f"Foreach step '{step.step_id}' has {len(items)} items but "
                f"max_loop_iterations={step.max_loop_iterations}"
            )

        self._emit_workflow_step_event(
            motet=motet,
            workflow_id=workflow.workflow_id,
            workflow_name=workflow.name,
            step_id=step.step_id,
            step_name=step.name,
            command_type=step.command_type,
            status="started",
            stream_key=stream_key,
        )

        results: List[Any] = []
        # The loop's time is its iterations' own runs added up (each times its command, not a replay).
        ran_ms = 0
        iteration_started = step_start_time
        # Overwritten to "until_met" if the break condition fires; otherwise the
        # loop ran out of road, which downstream steps gate on.
        stopped_reason = "items_exhausted" if step.foreach else "max_iterations"
        loop_var = step.loop_var or "item"
        parent_cid = getattr(motet, "conversation_id", None)
        try:
            for i, item in enumerate(items):
                previous = results[-1] if results else {"final_response": ""}
                overlay = {
                    **workflow.context,
                    loop_var: item,
                    "loop": {
                        "index": i,
                        "previous": previous,
                        # Accumulated carry: iteration N sees ALL prior
                        # iteration summaries, not just N-1 (chunked agent
                        # turns need earlier decisions to stay consistent).
                        "previous_summaries": self._format_previous_summaries(results),
                        "all_previous": list(results),
                    },
                }
                iter_step_id = f"{step.step_id}[{i}]"
                iter_conversation_id: Optional[str] = None
                if _step_owns_conversation(step):
                    iso = mint_isolated_conversation(
                        parent_cid,
                        tenant_id=getattr(motet, "tenant_id", None),
                        kind="workflow_isolate",
                        root_conversation_id=_root_hint(motet),
                        once_id=_isolate_once_id(motet, step.step_id, i),
                        redis_client=getattr(motet, "redis", None),
                    )
                    iter_conversation_id = iso.conversation_id
                    overlay["isolated_conversation_id"] = iso.conversation_id
                    overlay["parent_conversation_id"] = iso.parent_conversation_id
                    overlay["root_conversation_id"] = iso.root_conversation_id
                self.logger.info(
                    "foreach_iteration_start",
                    step_id=step.step_id,
                    iteration=i,
                    total=len(items),
                    workflow_id=workflow.workflow_id,
                    conversation_scope=getattr(step, "conversation_scope", "inherit"),
                    conversation_id=iter_conversation_id or parent_cid,
                )
                iteration_started = time.time()
                iter_result = self._execute_step_once(
                    step,
                    workflow,
                    motet,
                    context=overlay,
                    event_step_id=iter_step_id,
                    event_step_name=f"{step.name}[{i}]",
                    conversation_id=iter_conversation_id,
                )
                ran_ms += _step_duration_ms(motet, iteration_started)
                unwrapped = self._unwrap_step_result(iter_result)
                results.append(unwrapped)

                # Repeat-until, not while: the body always runs at least once.
                if step.until and self._evaluate_condition(
                    step.until, {**overlay, "result": unwrapped}
                ):
                    stopped_reason = "until_met"
                    self.logger.info(
                        "loop_until_met",
                        step_id=step.step_id,
                        iteration=i,
                        iterations_run=len(results),
                        condition=step.until,
                        workflow_id=workflow.workflow_id,
                    )
                    break

            if step.until and stopped_reason != "until_met":
                self.logger.warning(
                    "loop_until_not_met",
                    step_id=step.step_id,
                    iterations_run=len(results),
                    stopped_reason=stopped_reason,
                    condition=step.until,
                    workflow_id=workflow.workflow_id,
                )

            duration_ms = ran_ms
            self._emit_workflow_step_event(
                motet=motet,
                workflow_id=workflow.workflow_id,
                workflow_name=workflow.name,
                step_id=step.step_id,
                step_name=step.name,
                command_type=step.command_type,
                status="completed",
                stream_key=stream_key,
                duration_ms=duration_ms,
            )
            # Domain payload (not an ADR-0029 envelope): templates use
            # {{step_id.count}} / {{step_id.results}}.
            return {
                "results": results,
                "count": len(results),
                "stopped_reason": stopped_reason,
            }
        except Exception as e:
            # The iterations that finished, plus the one that failed (its own time is not known).
            duration_ms = ran_ms + int((time.time() - iteration_started) * 1000)
            self._emit_workflow_step_event(
                motet=motet,
                workflow_id=workflow.workflow_id,
                workflow_name=workflow.name,
                step_id=step.step_id,
                step_name=step.name,
                command_type=step.command_type,
                status="failed",
                stream_key=stream_key,
                duration_ms=duration_ms,
                error=e,
            )
            if step.fallback_step_id:
                return self._execute_step(workflow.steps[step.fallback_step_id], workflow, motet)
            if step.continue_on_failure:
                return {
                    "status": "failed",
                    "error": str(e),
                    "results": results,
                    "count": len(results),
                    "stopped_reason": "failed",
                }
            raise

    def _resolve_loop_items(self, step, workflow) -> List[Any]:
        # `until` without `foreach` is a counted repeat: the budget is the list,
        # and loop_var binds the 0-based attempt number.
        if not step.foreach:
            return list(range(step.max_loop_iterations)) if step.until else []

        raw = self._resolve_path(step.foreach, workflow.context)
        if raw is None:
            return []
        if isinstance(raw, str):
            # Templating / JSON round-trip may leave a JSON array string.
            import json

            try:
                parsed = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                self.logger.warning(
                    "foreach_path_not_list",
                    step_id=step.step_id,
                    path=step.foreach,
                    value_type=type(raw).__name__,
                )
                return []
            if not isinstance(parsed, list):
                raise ValueError(
                    f"Foreach path '{step.foreach}' for step '{step.step_id}' "
                    f"resolved to JSON {type(parsed).__name__}, expected list"
                )
            return parsed
        if not isinstance(raw, list):
            raise ValueError(
                f"Foreach path '{step.foreach}' for step '{step.step_id}' "
                f"resolved to {type(raw).__name__}, expected list"
            )
        return raw

    @staticmethod
    def _format_previous_summaries(results: List[Any]) -> str:
        """Join all prior foreach iteration summaries into prompt-ready text.

        Prefers ``final_response`` (agent turns), falling back to ``message``
        or ``str(result)``. Empty when no prior iteration produced text.
        """
        parts: List[str] = []
        for idx, result in enumerate(results):
            if isinstance(result, dict):
                text = str(
                    result.get("final_response") or result.get("message") or ""
                ).strip()
            else:
                text = str(result or "").strip()
            if text:
                parts.append(f"[iteration {idx + 1}]\n{text}")
        return "\n\n".join(parts)

    @staticmethod
    def _unwrap_step_result(result: Any) -> Any:
        """Store unwrapped command data in foreach results for {{loop.previous.*}}."""
        if isinstance(result, dict):
            if "data" in result:
                return result["data"]
            if result.get("status") in ("completed", "success") and "result" in result:
                return result["result"]
        return result

    def _prepare_step_call(
        self,
        step,
        workflow,
        motet,
        *,
        context: Dict[str, Any],
        event_step_id: Optional[str] = None,
        event_step_name: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> _PreparedStep:
        """Resolve command, data, and kwargs for one step (no wait)."""
        emit_id = event_step_id or step.step_id
        emit_name = event_step_name or step.name

        # Non-foreach steps may also request isolation (e.g. soft reviewer).
        # Step conversation_scope=step wins over conversation_scope=run.
        effective_conversation_id = conversation_id
        isolated: Optional[IsolatedConversation] = None
        if (
            effective_conversation_id is None
            and _step_owns_conversation(step)
            and not getattr(step, "foreach", None)
        ):
            isolated = mint_isolated_conversation(
                getattr(motet, "conversation_id", None),
                tenant_id=getattr(motet, "tenant_id", None),
                kind="workflow_isolate",
                root_conversation_id=_root_hint(motet),
                once_id=_isolate_once_id(motet, step.step_id),
                redis_client=getattr(motet, "redis", None),
            )
            effective_conversation_id = isolated.conversation_id
        elif effective_conversation_id is None:
            isolated = _run_isolated_conversation(workflow)
            if isolated is not None:
                effective_conversation_id = isolated.conversation_id

        from motet.core.commands.command_type_registry import command_type_registry
        from motet.core.workflow.utils import lookup_command_registration

        registration = lookup_command_registration(step.command_type)
        if not registration:
            available = ", ".join(sorted(command_type_registry.get_command_types()))
            raise ValueError(f"Unknown command '{step.command_type}'. Available: {available}")

        data_class = registration.data_class
        if not data_class:
            impl = registration.implementation
            command_class = getattr(impl, "__command_class__", None)
            if command_class is not None:
                get_data_class = getattr(command_class, "_get_data_class", None)
                data_class = get_data_class() if get_data_class else None
            else:
                get_data_class = getattr(impl, "_get_data_class", None)
                data_class = get_data_class() if get_data_class else None
            if not data_class:
                raise ValueError(f"Command {step.command_type} has no data class")

        resolved_data = substitute_parameters(copy.deepcopy(step.command_data), context)
        data = data_class(**resolved_data)
        execution_kwargs = step.execution_context or {}
        # Preserve parent metadata but allow step-specific execution context metadata.
        # Critical for stream attribution: nested core.agent_turn steps must carry their
        # own agent identity so task-stream frames include the correct agent_id.
        # Only treat real dict metadata as metadata; unittest.Mock exposes arbitrary attrs as
        # MagicMock, which breaks dict() / .keys() merge and caused workflow tests to fail
        # before motet.do ran.
        parent_meta: Dict[str, Any] = {}
        if motet is not None:
            raw_meta = getattr(motet, "metadata", None)
            if isinstance(raw_meta, dict):
                parent_meta = dict(raw_meta)
        merged_meta: Dict[str, Any] = dict(parent_meta)
        # Preserve chat primary agent for nested agent_turn transcript ordering (turn.agent_turn).
        _primary = merged_meta.get("conversation_primary_agent_id")
        step_meta = execution_kwargs.get("metadata") if isinstance(execution_kwargs, dict) else None
        if isinstance(step_meta, dict):
            # A workflow definition sets no turn stamps (roles, surface, approvals, the handoff chain, the filter).
            from motet.core.orchestration.turn.turn_context import strip_turn_stamps

            merged_meta.update(strip_turn_stamps(step_meta, source="workflow_step"))
        if isinstance(resolved_data, dict):
            step_agent_id = resolved_data.get("agent_id")
            if isinstance(step_agent_id, str) and step_agent_id.strip():
                aid = step_agent_id.strip()
                merged_meta["agent_id"] = aid
                merged_meta["configured_agent_id"] = aid
                merged_meta["configured_agent_qualified_id"] = aid
        if _primary and not merged_meta.get("conversation_primary_agent_id"):
            merged_meta["conversation_primary_agent_id"] = _primary
        if isolated is not None:
            merged_meta["parent_conversation_id"] = isolated.parent_conversation_id
            merged_meta["root_conversation_id"] = isolated.root_conversation_id
            merged_meta["isolated_conversation"] = True
        elif effective_conversation_id:
            if context.get("root_conversation_id"):
                merged_meta["parent_conversation_id"] = context.get("parent_conversation_id")
                merged_meta["root_conversation_id"] = context.get("root_conversation_id")
            else:
                merged_meta.setdefault(
                    "parent_conversation_id", getattr(motet, "conversation_id", None)
                )
            merged_meta["isolated_conversation"] = True
        merged_meta[WORKFLOW_STEP_META_KEY] = {
            "workflow_id": workflow.workflow_id,
            "step_id": emit_id,
            "workflow_command_id": getattr(motet, "command_id", None),
        }
        execution_kwargs = {**execution_kwargs, "metadata": merged_meta}
        if effective_conversation_id:
            # motet.do merges kwargs after parent conversation_id → override wins.
            execution_kwargs["conversation_id"] = effective_conversation_id

        cmd = (step.command_type or "").strip()
        if cmd in (
            "workflow_execution",
            "core.workflow_execution",
            "full_workflow_execution",
            "core.full_workflow_execution",
        ):
            from .checkpoint import WORKFLOW_MAX_NESTING_DEPTH

            current_depth = int(merged_meta.get("workflow_nesting_depth") or 0)
            # Prefer child workflow override when present on command data.
            child_cap = getattr(data, "max_nesting_depth", None)
            parent_cap = getattr(workflow, "max_nesting_depth", None)
            max_depth = (
                int(child_cap)
                if child_cap is not None
                else int(parent_cap)
                if parent_cap is not None
                else WORKFLOW_MAX_NESTING_DEPTH
            )
            if current_depth >= max_depth:
                raise ValueError(
                    f"Workflow nesting depth {current_depth + 1} exceeds max "
                    f"{max_depth} (step '{step.step_id}'); refuse nested "
                    f"{cmd} to protect worker slots (issue #189)"
                )
            # Child frame identity: depth + parent run pointer for stack unwind.
            parent_run = merged_meta.get("workflow_run_id") or merged_meta.get(
                "current_workflow_run_id"
            )
            merged_meta["workflow_nesting_depth"] = current_depth + 1
            if parent_run:
                merged_meta["parent_workflow_run_id"] = parent_run
            execution_kwargs = {**execution_kwargs, "metadata": merged_meta}

        return _PreparedStep(
            implementation=registration.implementation,
            data=data,
            execution_kwargs=execution_kwargs,
            isolated=isolated,
            emit_id=emit_id,
            emit_name=emit_name,
        )

    def _execute_step_once(
        self,
        step,
        workflow,
        motet,
        *,
        context: Dict[str, Any],
        event_step_id: Optional[str] = None,
        event_step_name: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        from motet.core.commands.suspend_policy import suspend_workflow_waits

        step_start_time = time.time()
        stream_key = getattr(motet, "stream_key", None)
        try:
            prepared = self._prepare_step_call(
                step,
                workflow,
                motet,
                context=context,
                event_step_id=event_step_id,
                event_step_name=event_step_name,
                conversation_id=conversation_id,
            )
        except Exception as e:
            # An unknown command or bad step data: the step fails before it runs. A watcher
            # of the run still sees the step and why it failed; the caller records the failure.
            self._emit_workflow_step_event(
                motet=motet,
                workflow_id=workflow.workflow_id,
                workflow_name=workflow.name,
                step_id=event_step_id or step.step_id,
                step_name=event_step_name or step.name,
                command_type=step.command_type,
                status="failed",
                stream_key=stream_key,
                duration_ms=int((time.time() - step_start_time) * 1000),
                error=e,
            )
            raise
        emit_id = prepared.emit_id
        emit_name = prepared.emit_name

        self._emit_workflow_step_event(
            motet=motet,
            workflow_id=workflow.workflow_id,
            workflow_name=workflow.name,
            step_id=emit_id,
            step_name=emit_name,
            command_type=step.command_type,
            status="started",
            stream_key=stream_key,
        )

        for attempt in range(step.step_retry_attempts + 1):
            try:
                result = motet.do(
                    prepared.implementation,
                    data=prepared.data,
                    suspend=suspend_workflow_waits(motet),
                    **prepared.execution_kwargs,
                )
                turn_error = step_turn_error(result)
                if turn_error is not None:
                    raise StepTurnFailed(f"Step '{step.step_id}': {turn_error}")
                duration_ms = _step_duration_ms(motet, step_start_time)
                self._emit_workflow_step_event(
                    motet=motet,
                    workflow_id=workflow.workflow_id,
                    workflow_name=workflow.name,
                    step_id=emit_id,
                    step_name=emit_name,
                    command_type=step.command_type,
                    status="completed",
                    stream_key=stream_key,
                    duration_ms=duration_ms,
                )
                return cast(Dict[str, Any], result)
            except Exception as e:
                if attempt < step.step_retry_attempts:
                    worker_sleep(step.step_retry_delay_seconds * (2**attempt))
                    continue

                duration_ms = int((time.time() - step_start_time) * 1000)
                self._emit_workflow_step_event(
                    motet=motet,
                    workflow_id=workflow.workflow_id,
                    workflow_name=workflow.name,
                    step_id=emit_id,
                    step_name=emit_name,
                    command_type=step.command_type,
                    status="failed",
                    stream_key=stream_key,
                    duration_ms=duration_ms,
                    error=e,
                )

                # Fallback / continue_on_failure only for non-foreach single steps.
                # Foreach owns those decisions at the aggregate step level.
                if event_step_id is None:
                    if step.fallback_step_id:
                        # The fallback runs in the failed step's place, so its
                        # dependency on that step (which orders it after the
                        # step in the graph) does not hold it back.
                        fallback = copy.copy(workflow.steps[step.fallback_step_id])
                        fallback.dependencies = [
                            dep for dep in fallback.dependencies if dep != step.step_id
                        ]
                        return self._execute_step(fallback, workflow, motet)
                    if step.continue_on_failure:
                        return {"status": "failed", "error": str(e)}
                raise

        raise RuntimeError(
            f"Step '{step.step_id}' exhausted retries without returning a result"
        )

    def _should_skip_step(self, step, workflow) -> tuple[bool, Optional[str]]:
        skipped = self._skip_result(step, workflow)
        if skipped is None:
            return (False, None)
        return (True, skipped["reason"])

    def _skip_result(self, step, workflow) -> Optional[Dict[str, Any]]:
        """The result of a step that does not run, or None when it runs.

        ``cause`` says why: ``dependency`` when a required dependency failed,
        is missing, or was itself skipped for a dependency (the skip carries
        down the graph); ``condition`` when the step's own ``skip_condition``
        held. A step skipped by its condition is a branch not taken, so its
        dependents still run.
        """
        reason = self._dependency_skip_reason(step, workflow)
        if reason is not None:
            return {"status": "skipped", "reason": reason, "cause": SKIP_CAUSE_DEPENDENCY}
        if step.skip_condition and self._evaluate_condition(step.skip_condition, workflow.context):
            return {
                "status": "skipped",
                "reason": f"Condition met: {step.skip_condition}",
                "cause": SKIP_CAUSE_CONDITION,
            }
        return None

    def _dependency_skip_reason(self, step, workflow) -> Optional[str]:
        for dep_id in step.dependencies:
            # A dependency declared continue_on_failure is optional: its
            # failure (or absence, e.g. dispatch-level errors) must not
            # cascade into skipping dependents — that would silently disable
            # the core of a workflow because an enrichment step hiccuped.
            dep_step = workflow.steps.get(dep_id)
            dep_optional = bool(getattr(dep_step, "continue_on_failure", False))
            dep_result = workflow.context.get(dep_id)
            if not dep_result:
                if dep_optional:
                    self.logger.info(
                        "optional_dependency_missing_continuing",
                        step_id=step.step_id,
                        dependency=dep_id,
                        workflow_id=workflow.workflow_id,
                    )
                    continue
                return f"Dependency {dep_id} not found in context"
            if not isinstance(dep_result, dict):
                continue
            status = dep_result.get("status")
            cascaded = status == "skipped" and dep_result.get("cause") == SKIP_CAUSE_DEPENDENCY
            if status in ["failed", "error"] or cascaded:
                if dep_optional:
                    self.logger.info(
                        "optional_dependency_failed_continuing",
                        step_id=step.step_id,
                        dependency=dep_id,
                        dependency_status=status,
                        workflow_id=workflow.workflow_id,
                    )
                    continue
                if cascaded:
                    return f"Dependency {dep_id} was skipped: {dep_result.get('reason')}"
                return f"Dependency {dep_id} failed with status: {status}"
        return None

    def _evaluate_condition(self, condition: str, context: Dict[str, Any]) -> bool:
        parts = condition.split(":", 2)
        if len(parts) < 2:
            self.logger.warning(f"Invalid condition format: {condition}")
            return False

        condition_type = parts[0]
        if condition_type == "if_empty":
            value = self._resolve_path(parts[1], context)
            if value is None:
                return True
            if isinstance(value, (list, dict, str)) and len(value) == 0:
                return True
            return False
        if condition_type == "if_not_empty":
            value = self._resolve_path(parts[1], context)
            if value is None:
                return False
            if isinstance(value, (list, dict, str)):
                return len(value) > 0
            return True
        if condition_type == "if_equals":
            if len(parts) < 3:
                return False
            value = self._resolve_path(parts[1], context)
            return self._values_equal(value, parts[2])
        if condition_type == "if_contains":
            if len(parts) < 3:
                return False
            value = self._resolve_path(parts[1], context)
            if isinstance(value, str):
                return parts[2] in value
            if isinstance(value, (list, dict)):
                return parts[2] in value
            return False
        if condition_type == "if_failed":
            result = context.get(parts[1], {})
            if isinstance(result, dict):
                return result.get("status") in ["failed", "error"]
            return False

        self.logger.warning(f"Unknown condition type: {condition_type}")
        return False

    @staticmethod
    def _values_equal(value: Any, literal: str) -> bool:
        """Typed comparison for ``if_equals`` literals.

        Booleans match case-insensitive true/false tokens (``True``/``true``/
        ``1`` and ``False``/``false``/``0``), None matches ``None``/``null``/
        ``~``, and numbers compare numerically, so workflow YAML does not need
        to know Python's ``str()`` casing. Everything else falls back to the
        historical ``str(value) == literal`` comparison.
        """
        text = literal.strip()
        lowered = text.lower()
        if isinstance(value, bool):
            if lowered in ("true", "1", "yes"):
                return value is True
            if lowered in ("false", "0", "no"):
                return value is False
            return False
        if value is None:
            return lowered in ("none", "null", "~", "")
        if isinstance(value, (int, float)):
            try:
                return float(value) == float(text)
            except ValueError:
                return False
        return str(value) == literal

    def _resolve_path(self, path: str, context: Dict[str, Any]) -> Any:
        parts = path.split(".")
        value: Any = context
        for part in parts:
            if isinstance(value, dict):
                value = value.get(part)
                if value is None:
                    return None
            else:
                return None
        return value
