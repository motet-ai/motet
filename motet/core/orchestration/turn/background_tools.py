"""
Motet - Tool calls that run in the background

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    ``core.tool_call`` with ``wait: false`` starts its target and returns a
    call id at once. The call is an item of the loop's work record
    (``.background_work``), named by that id, and runs as
    ``core.background_call``: a command that runs the tool or workflow,
    waits for it without a worker, and gives its result to the loop.

    The model reads the result as a notice that names the call and says it
    is data and not the person's words, with the text a waiting call's
    observation has. The loop takes in the rest: the call's row, its images
    and media, and what it cost. A result that asks the person to sign in
    to a service is kept, and the turn ends with the sign-in card once the
    loop has replied and nothing else is at work.

    A workflow that pauses for an approval says so in the record; the
    decision runs ``core.background_call`` again, which resumes the run and
    reports what it came to.

Dependencies:
    - .background_work: the loop, its work record and how a result reaches it
    - motet.core.reasoning.react.loop_execution: reading a call's result as the loop does
    - motet.core.commands.builtin: tool_execution, workflow_execution, resume_workflow

Usage:
    outcome, call_id = start_call(motet, loop, "core.web_search", {"query": "..."})   # core.tool_call

Notes:
    - A loop may have ``MAX_CALLS_AT_ONCE`` calls out, beside its sub-agents
    - The same call made while the first is out starts nothing
    - The loop ends a call's row in the client's stream when that stream has
      not: a workflow has no frames of its own, a lost call never sent one,
      and a turn resumed after an approval has a new stream
    - The call's row is ``no_result`` when it starts (``loop_results``), and the
      result replaces it, so a turn that ends first keeps that row
    - Stop reaches a call that has not started. A tool that is running
      finishes, and its result is dropped
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict
from typing import Any, Dict, List, Mapping, Optional, Tuple

import structlog
from pydantic import Field

from motet import motet
from motet.core.commands.base_command_data import BaseCommandData
from motet.core.commands.command_data_classes import ResumeWorkflowData, WorkflowExecutionData
from motet.core.commands.open_to import OpenTo
from motet.core.conversations.inbox import ConversationInbox, Owner
from motet.core.orchestration.turn.background_work import (
    KIND_CALL, Loop, notice, owner_in, owner_of, post_result, start_work, waits_for_approval, works_again,
)
from motet.core.tools.presentation import is_workflow_tool_name, workflow_activity_label

logger = structlog.get_logger(__name__)

#: How many calls of one loop may be out at once.
MAX_CALLS_AT_ONCE = 4
#: What the command that runs a call may take on top of the call's own time limit, to report its failure.
REPORT_SECONDS = 30

_SIGN_IN_NOTICE = ("The person gets the prompt for this when your turn ends. Do not call this tool again in this turn; "
                   "finish what does not need it.")


def _seconds(tool_name: str) -> int:
    """How long the command that runs the call may take: the time limit the call has when it is waited for."""
    from motet.core.commands.builtin.tool import tool_execution
    from motet.core.commands.builtin.workflow import workflow_execution
    from motet.core.commands.command_type_registry import command_type_registry

    command: Any = workflow_execution if is_workflow_tool_name(tool_name) else tool_execution
    registration = command_type_registry.get(command.__command_type__)
    if registration is None:
        raise RuntimeError(f"{command.__command_type__} is not registered")
    return int(registration.metadata["timeout_seconds"]) + REPORT_SECONDS


def start_call(motet: Any, loop: Loop, tool_name: str, parameters: Dict[str, Any],
               workflow: Optional[WorkflowExecutionData] = None) -> Tuple[str, str]:
    """Start a checked call: ``("ok", call id)``, ``("same", the id of the one out)``, ``("full", "")`` or
    ``("lost", "")`` (the turn is ending)."""
    command_id = str(getattr(motet, "command_id", None) or "") or uuid.uuid4().hex
    call_id = f"call_{command_id.replace('-', '')}"  # the same when the starting command is delivered again
    same = hashlib.sha256(json.dumps([loop.work_id, tool_name, parameters], sort_keys=True, default=str).encode())
    to = {"conversation_id": loop.box.conversation_id, "work_id": loop.work_id, "call_id": call_id}
    data = BackgroundCallData(reports_to=to, tool_name=tool_name, parameters=parameters, workflow=workflow, decided=None)
    outcome, item = start_work(
        motet, loop, {call_id: (background_call, data)},
        {call_id: {"tool_name": tool_name, "same": same.hexdigest()[:32]}},
        kind=KIND_CALL, limit=MAX_CALLS_AT_ONCE, seconds=_seconds(tool_name),
        failed=lambda item, why: _post_failure(loop.box, loop.work_id, item, owner_of(motet), tool_name, why))
    return outcome, call_id if outcome == "ok" else item


class BackgroundCallData(BaseCommandData):
    """A tool or workflow to run for a loop that does not wait for it."""

    reports_to: Dict[str, str] = Field(..., description="The conversation, work record and call id the result is for")
    tool_name: str = Field(..., description="The tool or workflow to run, by canonical name")
    parameters: Dict[str, Any] = Field(default_factory=dict, description="The tool's arguments, already checked")
    workflow: Optional[WorkflowExecutionData] = Field(None, description="The workflow run to start, for a workflow")
    decided: Optional[ResumeWorkflowData] = Field(
        None, description="An approver's decision on the workflow run this call waited with; it resumes the run")


@motet.command(
    open_to=OpenTo.INTERNAL,
    description="Run a tool or workflow an agent does not wait for, and give its result to the agent's loop.",
    timeout_seconds=300 + REPORT_SECONDS,
    streaming_enabled=True,
    resumable=True,
)
def background_call(data: BackgroundCallData) -> Dict[str, Any]:
    """Run the call, waiting for it without a worker, and report what it came to."""
    from motet.core.commands.builtin.tool import tool_execution
    from motet.core.commands.builtin.workflow import resume_workflow, workflow_execution
    from motet.core.commands.command_data_classes import ToolExecutionData
    from motet.core.commands.decorator import get_motet_context
    from motet.core.commands.response_models import CommandExecutionError
    from motet.core.commands.suspend_policy import suspend_turn_waits
    from motet.core.execution.workspace_seat_client import BACKGROUND_CALL_KEY

    ctx, to = get_motet_context(), data.reports_to
    ctx.metadata[BACKGROUND_CALL_KEY] = to["call_id"]  # its commands take their turns apart from the agent's own
    call_id, begins = to["call_id"], getattr(ctx, "replaying", False) is not True
    command: Any
    child: Any
    if data.decided is not None:
        if not works_again(ctx, to, call_id, seconds=_seconds(data.tool_name), begins=begins):
            return {"call_id": call_id, "dropped": True}
        command, child = resume_workflow, data.decided
    elif data.workflow is not None:
        command, child = workflow_execution, data.workflow
        if begins:
            _row_frame(ctx, "tool_execution_started", data.tool_name, call_id, background=True,
                       label=workflow_activity_label(data.tool_name))
    else:
        command, child = tool_execution, ToolExecutionData(
            tool_name=data.tool_name, parameters=data.parameters, tool_call_id=call_id, background=True)
    try:
        payload = ctx.do(command, data=child, suspend=suspend_turn_waits(ctx))
    except CommandExecutionError as exc:
        payload = {"_error": True, "message": exc.message or str(exc), "details": exc.details}
    except Exception as exc:
        logger.error("background_call_failed", call_id=call_id, tool_name=data.tool_name, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        payload = {"_error": True, "message": str(exc) or type(exc).__name__}
    _report(ctx, data, payload)
    return {"call_id": call_id}


def resume_call(identity: Mapping[str, Any], to: Mapping[str, str], *, run_id: str, decision: str,
                edited: Optional[Dict[str, Any]]) -> Any:
    """The command that takes an approver's decision to the workflow run a call waits with, and reports what it came to."""
    return background_call(**identity, data=BackgroundCallData(
        reports_to={key: to[key] for key in ("conversation_id", "work_id", "call_id")}, tool_name=to["tool_name"],
        workflow=None,
        decided=ResumeWorkflowData(workflow_run_id=run_id, kind="confirmation", decision=decision,
                                   edited_parameters=edited)))


def _row_frame(motet: Any, frame: str, tool_name: str, call_id: str, **fields: Any) -> None:
    """A frame of the call's row, for a workflow (``core.tool_execution`` sends a tool's own)."""
    row = {"tool_name": tool_name, "tool_call_id": call_id, **{k: v for k, v in fields.items() if v is not None}}
    motet.stream_event(frame, data=json.dumps(row))


def _report(motet: Any, data: BackgroundCallData, payload: Any) -> None:
    """Give the call's result to its loop, or say that its workflow waits for an approval."""
    from motet.core.commands.builtin.auth_handler import check_auth_required, handle_auth_required
    from motet.core.reasoning.react.loop_execution import (
        observe_failure, observe_result, paused_workflow_result, show_result_notices,
    )

    to, tool_name = data.reports_to, data.tool_name
    call = {"tool_call_id": to["call_id"], "tool_name": tool_name, "parameters": data.parameters}
    failed = isinstance(payload, dict) and bool(payload.get("_error"))
    paused = None if failed else paused_workflow_result(tool_name, payload)
    if paused and paused.get("suspend_reason") == "confirmation" and isinstance(paused.get("approval"), dict):
        waits_for_approval(motet, {**to, "tool_name": tool_name}, to["call_id"],
                           waits_on=str(paused["workflow_run_id"]), approval=paused["approval"])
        return
    show_result_notices(motet, call, payload)
    meta: Dict[str, Any] = {}
    if not failed and check_auth_required(payload):
        card = handle_auth_required(payload, tool_name, to["call_id"], motet, emit_events=False)
        meta["sign_in"] = card.fields
        entry, text = {**call, "result": card.to_dict(), "status": "auth_required"}, f"{card.to_user_message()}\n\n{_SIGN_IN_NOTICE}"
    else:
        seen = observe_failure(call, payload) if failed else observe_result(motet, call, payload)
        entry, text = seen.entry, seen.text
        if seen.images is not None:
            meta["images"] = asdict(seen.images)
        result = entry.get("result")
        if isinstance(result, dict) and isinstance(result.get("media"), list):
            meta["media"] = result["media"]
    row = _row(motet, call, entry)
    if not is_workflow_tool_name(tool_name):
        meta["shown_in"] = str(motet.task_id)  # the stream core.tool_execution ended the row in
    box = ConversationInbox(str(getattr(motet, "tenant_id", None) or ""), to["conversation_id"])
    post_result(box, to["work_id"], to["call_id"], owner_of(motet), kind=KIND_CALL, status=row["status"],
                text=_notice(to["call_id"], tool_name, row["status"], text), meta={**meta, "row": row},
                cost_usd=motet.spend_usd)


def _row(motet: Any, call: Dict[str, Any], entry: Dict[str, Any]) -> Dict[str, Any]:
    from motet.core.reasoning.react.loop_results import summarize_tool_results
    from motet.core.tools.presentation import tool_activity_label

    [row] = summarize_tool_results([entry], tool_calls=[call], label_for=lambda name: tool_activity_label(
        getattr(motet, "tools", None), name))
    return {**row, "call_id": call["tool_call_id"]}


def _notice(call_id: str, tool_name: str, status: str, text: str) -> str:
    from motet.core.tools.name_hints import model_tool_name

    return notice("a call you started in the background has ended. What it returned", "background_result",
                  f'call_id="{call_id}" tool="{model_tool_name(tool_name)}"', status, text)


def _post_failure(box: ConversationInbox, work_id: str, call_id: str, owner: Owner, tool_name: str, why: str) -> bool:
    """The result of a call that never came to one."""
    row = {"tool_name": tool_name, "status": "error", "code": "tool_failed", "call_id": call_id}
    return post_result(box, work_id, call_id, owner, kind=KIND_CALL, status="error", meta={"row": row},
                       text=_notice(call_id, tool_name, "error", f"Error: the call failed: {why}."))


def fail(box: ConversationInbox, work_id: str, call_id: str, about: Mapping[str, Any], why: str) -> bool:
    """Fail a call whose worker was lost; False when it has a result."""
    return _post_failure(box, work_id, call_id, owner_in(box.tenant_id, about), str(about.get("tool_name") or ""), why)


# -- the loop's side -------------------------------------------------------------------------------------------------


def take_in(motet: Any, data: Any, results: List[Dict[str, Any]]) -> None:
    """What the loop keeps of the calls whose results it read: their rows, images and media.

    The first one that needs the person to sign in to a service is kept in ``data.sign_in`` for the loop's end.
    """
    from motet.core.commands.public_errors import tool_failed_message
    from motet.core.reasoning.react.loop_execution import append_step_images
    from motet.core.reasoning.react.loop_skills import StepImages
    from motet.core.tools.observation_media import latest_media

    images: List[StepImages] = []
    for result in results:
        meta = result["meta"]
        row = meta["row"]
        started = next((r for r in data.tool_summaries if r.get("call_id") == row["call_id"]), None)
        if started is None:
            # The turn was resumed since: its earlier rows are in the row of the turn that waited.
            data.tool_summaries.append({**row, "step": data.current_iteration})
        else:
            started.update(row)
        if meta.get("shown_in") == str(motet.task_id):
            pass
        elif row["status"] == "error":
            _row_frame(motet, "tool_execution_failed", row["tool_name"], row["call_id"], status="error",
                       code=row.get("code"), error=tool_failed_message(row["tool_name"]))
        else:
            _row_frame(motet, "tool_execution_completed", row["tool_name"], row["call_id"], status=row["status"])
        if meta.get("media"):
            data.media_accumulator = latest_media([*(data.media_accumulator or []), *meta["media"]])
        if meta.get("images"):
            images.append(StepImages(**meta["images"]))
        if meta.get("sign_in") and data.sign_in is None:
            data.sign_in = {**meta["sign_in"], "tool_name": row["tool_name"], "tool_call_id": row["call_id"]}
    append_step_images(data, images, current_iteration=data.current_iteration)


def sign_in_end(motet: Any, data: Any) -> Dict[str, Any]:
    """The loop's end with the card of the sign-in it kept (``data.sign_in``)."""
    from motet.core.commands.builtin.auth_handler import handle_auth_required
    from motet.core.reasoning.react.loop_results import loop_display_fields

    card = data.sign_in
    end = handle_auth_required({**card, "auth_required": True}, card["tool_name"], card["tool_call_id"], motet,
                               iteration=data.current_iteration, strategy_name="agentic_loop").to_reasoning_response()
    end.update({k: v for k, v in {**loop_display_fields(data), "media": data.media_accumulator}.items() if v})
    if data.usage_accumulator:
        end["usage"] = dict(data.usage_accumulator)
    return end


__all__ = [
    "MAX_CALLS_AT_ONCE", "BackgroundCallData", "background_call", "fail", "resume_call", "sign_in_end",
    "start_call", "take_in",
]
