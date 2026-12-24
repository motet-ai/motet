"""
Motet - Generic tool / workflow dispatch (core.tool_call)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Permanently-resident meta-tool that executes any authorized registry tool
    or agent-callable workflow by canonical name without requiring that
    capability's schema in the tools array. Closes the discovery loop opened
    by ``core.tools_search``:
    search returns schemas in the observation tail; ``core.tool_call`` invokes
    without a prefix change.

    Tools dispatch via nested ``tool_execution`` (MCP-safe). Workflows
    (``workflow_<id>``) dispatch via ``workflow_execution``, matching the
    agentic-loop branch.

    Before a call runs it passes ``call_checks.check_call`` (the checks a
    chat request's ``prefilled_tool_calls`` pass too): the calling agent's
    ToolFilter metadata (exclude / prefix / category / no_workflows), a
    device that offers a device tool, the person's MCP view, tools hidden
    from agents, the target exists, and its arguments. Validation errors
    echo the target JSON schema so the model can repair arguments in the
    message tail without invalidating the tools prefix cache.

    The target's result is returned **verbatim** so a dispatched call is
    observationally identical to having that tool in this turn's tool list
    (same payload shape, same observation text). ``tool_call`` reports its
    own dispatch-phase failures — unknown name, ToolFilter denial, recursion,
    parameter validation — tagged ``meta.phase = "dispatch"``. A target that
    raised is an error with the target's message and ``meta`` naming the
    target (``tool_name``, ``kind``), never tagged ``dispatch``: the call was
    right, the tool failed. It never re-interprets the target's status, so
    soft outcomes (``ok``, ``not_ready``) and target error results reach the
    model exactly as the tool wrote them.

    With ``wait: false`` the checked call starts in the background and the
    answer is its call id (``status: "started"``). Its result reaches the
    agent by itself, in a message that names the id. Only a loop that reads
    its conversation's inbox can start one: a workflow step's agent, an
    agent another one handed over to and a direct call are refused.

Dependencies:
    - pydantic: parameter schema
    - motet.core.tools.call_checks: check_call, the checks before a call
    - motet.core.tools.meta_tool_policy: the agent's ToolFilter metadata from context
    - motet.core.commands.builtin.tool.tool_execution: nested tool dispatch
    - motet.core.commands.builtin.workflow.workflow_execution: workflow dispatch
    - WorkflowRegistry.prepare_workflow_for_execution: LLM params → WorkflowExecutionData
    - motet.core.orchestration.turn.background_tools: start_call, for wait false

Usage:
    # After tools_search returned mcp.google_workspace.list_events + schema:
    core.tool_call(
        tool_name="mcp.google_workspace.list_events",
        parameters={"calendar_id": "primary", "max_results": 10},
    )

    # After tools_search returned a workflow:
    core.tool_call(
        tool_name="workflow_web_research",
        parameters={"query": "..."},
    )

    # A slow call the agent goes on without:
    core.tool_call(tool_name="mcp.reports.build", parameters={...}, wait=False)

Notes:
    - ``tool_name`` is an argument value, so the model may write it in the
      wire form its tool list shows (``core__web_search``);
      ``normalize_tool_name`` turns it canonical before lookup.
    - An unknown name returns what a catalog search for it finds, each match
      with its schema in ``meta.matches``, so a guessed short name is repaired
      in one call; with no match it says to search with ``core.tools_search``.
    - The description and ``tool_name`` text say to pass only a name search
      returned: wording that reads as "call any tool by name" makes small
      models skip the search and guess.
    - Refuses to dispatch ``core.tool_call`` itself (recursion).
    - Nested tool execution goes through ``motet.do(tool_execution)`` so MCP
      proxy tools and invocation persistence match model-driven calls.
    - Target attribution lives on the nested ``ToolInvocation`` record, not in
      the returned payload — the payload belongs to the target tool.
    - Workflow dispatch keeps an ``ok()`` envelope: ``workflow_execution``
      returns step results, not a tool payload, and has no direct-call twin.
      The run's ``media`` is copied onto the envelope, so a step's screenshot
      reaches the reply and the model as when the agent calls the workflow
      directly.
    - Workflow dispatch requires MotetContext (no offline in-process path).
    - ``OWN_CALL_ONLY`` are the tools that change the turn that calls them, or
      have a wait of their own; each is refused with how to call it.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from pydantic import BaseModel, Field

from ..call_checks import check_call
from ..presentation import is_workflow_tool_name, normalize_tool_name, workflow_id_from_tool_name
from ..meta_tool_policy import tool_filter_metadata_from_context
from ..protocol import err, ok
from ..registry import ToolRegistry
from motet.core.commands.context import get_motet_context_optional


def _dispatch_err(message: str, **meta: Any) -> Dict[str, Any]:
    """Error raised by core.tool_call itself, before the target ever ran."""
    return err(message, meta={"phase": "dispatch", **meta})


def _target_err(exc: Exception, **meta: Any) -> Dict[str, Any]:
    """The target ran and failed: its error text, attributed to it, not a dispatch failure."""
    from motet.core.commands.response_models import CommandExecutionError

    message = (exc.message or str(exc)) if isinstance(exc, CommandExecutionError) else str(exc)
    return err(message, meta=meta)


class ToolCallParams(BaseModel):
    """The tool or workflow to run and its arguments."""

    tool_name: str = Field(
        ...,
        description=(
            "Exact name core.tools_search returned (e.g. "
            "'mcp.google_workspace.list_events', 'workflow_web_research'), "
            "never a short or guessed name. The same name in your tool list's "
            "form is accepted too."
        ),
    )
    parameters: Dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Arguments for the target tool or workflow, matching the JSON "
            "schema returned by core.tools_search or core.tool_describe."
        ),
    )
    wait: bool = Field(
        default=True,
        description=(
            "True (the default) returns the tool's result. False starts it and "
            "returns a call id at once: use it for a slow call only when you have "
            "other work to do meanwhile. The result comes to you by itself in a "
            "later message that names the id; do not call again to check on it. "
            "At most 4 at once."
        ),
    )


#: Tools ``wait: false`` does not start, and what to do instead.
OWN_CALL_ONLY = {
    "core.spawn_agents": "Call it directly with its own wait false.",
    "core.ask_agent": "Call it directly, or pass wait false in its arguments.",
    "core.handoff": "Call it directly: it hands the conversation over now.",
    "core.activate_skill": "Call it directly: its instructions are for your next step.",
}


def _fmt(res: Dict[str, Any]) -> str:
    """Summarize a dispatch. Target payloads pass through, so report their status."""
    raw_meta = res.get("meta")
    meta: Dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    if meta.get("background"):
        return f"tool_call(started, call_id={meta.get('call_id')})"
    if meta.get("phase") == "dispatch":
        return f"tool_call(dispatch_error={str(res.get('error') or '')[:160]})"
    if meta.get("kind") == "workflow":
        return f"tool_call(ok, workflow={meta.get('tool_name') or '?'})"
    status = res.get("status")
    if res.get("error"):
        return f"tool_call(target_error={str(res.get('error'))[:160]})"
    return f"tool_call(target_status={status or 'ok'})"


def _passthrough_target_result(result: Any) -> Dict[str, Any]:
    """
    The target tool's payload as-is, so the observation matches a direct call.

    The nested response's ``artifact_id`` and ``tool_outcome`` belong to that
    execution; the outer ``tool_execution`` derives its own for this call.
    """
    from motet.core.commands.builtin.tool import tool_result_payload

    payload = tool_result_payload(result)
    # Registry-executed tools always yield a dict; wrap anything else so the
    # tool contract (Dict[str, Any]) holds for non-registry paths.
    return payload if isinstance(payload, dict) else ok(payload)


def _dispatch_tool(motet: Any, tool_name: str, parameters: Dict[str, Any]) -> Dict[str, Any]:
    """Execute via nested tool_execution (MCP-safe, invocation records)."""
    from motet.core.commands.command_data_classes import ToolExecutionData
    from motet.core.commands.builtin.tool import tool_execution

    try:
        result = motet.do(
            tool_execution,
            data=ToolExecutionData(tool_name=tool_name, parameters=parameters),
        )
    except Exception as exc:
        return _target_err(exc, tool_name=tool_name, kind="tool")

    return _passthrough_target_result(result)


def _prepare_workflow(
    motet: Any, tool_name: str, parameters: Dict[str, Any]
) -> Tuple[Any, Optional[Dict[str, Any]]]:
    """The run's data, or None and the error that says why it cannot start."""
    from ...workflow import WorkflowRegistry

    workflow_id = workflow_id_from_tool_name(tool_name)
    try:
        return WorkflowRegistry.prepare_workflow_for_execution(
            workflow_id=workflow_id,
            llm_parameters=parameters,
            motet=motet,
        ), None
    except ValueError as exc:
        return None, _dispatch_err(
            str(exc), tool_name=tool_name, kind="workflow", workflow_id=workflow_id
        )
    except Exception as exc:
        return None, _dispatch_err(
            f"Error preparing workflow: {exc}",
            tool_name=tool_name,
            kind="workflow",
            workflow_id=workflow_id,
            error_type=type(exc).__name__,
        )


def _dispatch_workflow(
    motet: Any, tool_name: str, parameters: Dict[str, Any]
) -> Dict[str, Any]:
    """Execute via nested workflow_execution (same path as the agentic loop)."""
    from motet.core.commands.builtin.workflow import workflow_execution

    workflow_id = workflow_id_from_tool_name(tool_name)
    workflow_data, refusal = _prepare_workflow(motet, tool_name, parameters)
    if refusal is not None:
        return refusal

    try:
        result = motet.do(workflow_execution, data=workflow_data)
    except Exception as exc:
        return _target_err(exc, tool_name=tool_name, kind="workflow", workflow_id=workflow_id)

    # The run's media (a screenshot a step took) reaches the reply and the model like a tool's.
    media = result.get("media") if isinstance(result, dict) else None
    return ok(
        result,
        meta={
            "tool_name": tool_name,
            "kind": "workflow",
            "workflow_id": workflow_id,
        },
        media=media if isinstance(media, list) else None,
    )


def _start_in_background(motet: Any, tool_name: str, parameters: Dict[str, Any]) -> Dict[str, Any]:
    """Start the checked call and answer with its id; its result comes to the loop's inbox."""
    from motet.core.orchestration.turn.background_tools import MAX_CALLS_AT_ONCE, start_call
    from motet.core.orchestration.turn.background_work import TURN_IS_ENDING, needs_a_loop, running_loop

    loop = running_loop(motet) if motet is not None else None
    if loop is None:
        return _dispatch_err(needs_a_loop("A call can run"), tool_name=tool_name)
    workflow = None
    if is_workflow_tool_name(tool_name):
        workflow, refusal = _prepare_workflow(motet, tool_name, parameters)
        if refusal is not None:
            return refusal
    outcome, call_id = start_call(motet, loop, tool_name, parameters, workflow)
    if outcome == "full":
        return _dispatch_err(
            f"At most {MAX_CALLS_AT_ONCE} calls may run in the background at once. Wait for one to finish: its result "
            "comes to you by itself. Or call it with wait true.", tool_name=tool_name)
    if outcome == "lost":
        return _dispatch_err(TURN_IS_ENDING, tool_name=tool_name)
    note = ("Its result comes to you by itself in a message that names this call id. Go on with other work, or end "
            "your reply; do not call it again to check.")
    if outcome == "same":
        note = f"This same call is running already, so nothing new was started. {note}"
    return ok({"status": "started", "call_id": call_id, "note": note},
              meta={"tool_name": tool_name, "call_id": call_id, "background": outcome})


def run(registry: ToolRegistry, params: Dict[str, Any]) -> Dict[str, Any]:
    """Dispatch an authorized registry tool or workflow by canonical name."""
    try:
        parsed = ToolCallParams(**(params or {}))
    except Exception as exc:
        return _dispatch_err(f"validation error: {exc}")

    tool_name = normalize_tool_name(parsed.tool_name)
    if not tool_name:
        return _dispatch_err("tool_name is required")

    motet = get_motet_context_optional()
    validated, refusal = check_call(
        registry, motet, tool_name, parsed.parameters,
        tool_filter_metadata=tool_filter_metadata_from_context(motet),
    )
    if refusal is not None:
        return _dispatch_err(refusal.message, **refusal.meta)
    assert validated is not None

    if not parsed.wait:
        if tool_name in OWN_CALL_ONLY:
            return _dispatch_err(f"{tool_name} does not run in the background this way. {OWN_CALL_ONLY[tool_name]}",
                                 tool_name=tool_name)
        return _start_in_background(motet, tool_name, validated)

    if is_workflow_tool_name(tool_name):
        if motet is None:
            return _dispatch_err(
                f"{tool_name!r} is a workflow and requires MotetContext "
                "(nested workflow_execution); cannot run offline",
                tool_name=tool_name,
                kind="workflow",
            )
        return _dispatch_workflow(motet, tool_name, validated)

    if motet is None:
        # Offline / direct registry call (unit tests): in-process path only.
        return registry._execute_tool_only(tool_name, validated)

    return _dispatch_tool(motet, tool_name, validated)


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.tool_call",
        description=(
            "Run a tool or workflow that core.tools_search (or "
            "core.tool_describe) returned, by the exact name it returned. Use "
            "after that search, with 'tool_name' set to the returned name "
            "(including workflow_<id>) and 'parameters' matching the returned "
            "schema. Do not pass a name you have not seen returned: catalog "
            "names are namespaced (mcp.<server>.<tool>), so a short or guessed "
            "name fails; search first. Do not use it for a tool already in "
            "your tool list; call that tool directly. Returns the target "
            "tool's result unchanged, so read it as that tool's schema "
            "describes; a dispatch failure (unknown name, denied, bad "
            "parameters) returns an error that says how to repair the call. "
            "With 'wait' false it returns a call id at once instead, and the "
            "result comes to you later by itself."
        ),
        func=lambda p, _r=registry: run(_r, p),
        tool_schema=ToolCallParams,
        triggers=["tool_call:"],
        observation_formatter=_fmt,
        category="system",
        default_timeout_seconds=120.0,
        suggested_max_calls=8,
        cost_class="low",
        keywords=["invoke", "dispatch", "call", "tool", "mcp", "discover", "workflow"],
        presentation={"activity": "Running a tool"},
    )


__all__ = ["register", "run", "ToolCallParams"]
