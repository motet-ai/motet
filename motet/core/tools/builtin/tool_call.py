"""
Motet - Generic tool / workflow dispatch (core.tool_call)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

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

Dependencies:
    - pydantic: parameter schema
    - motet.core.tools.call_checks: check_call, the checks before a call
    - motet.core.tools.meta_tool_policy: the agent's ToolFilter metadata from context
    - motet.core.commands.builtin.tool.tool_execution: nested tool dispatch
    - motet.core.commands.builtin.workflow.workflow_execution: workflow dispatch
    - WorkflowRegistry.prepare_workflow_for_execution: LLM params → WorkflowExecutionData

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
    - Workflow dispatch requires MotetContext (no offline in-process path).
"""

from __future__ import annotations

from typing import Any, Dict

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


def _fmt(res: Dict[str, Any]) -> str:
    """Summarize a dispatch. Target payloads pass through, so report their status."""
    raw_meta = res.get("meta")
    meta: Dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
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


def _dispatch_workflow(
    motet: Any, tool_name: str, parameters: Dict[str, Any]
) -> Dict[str, Any]:
    """Execute via nested workflow_execution (same path as the agentic loop)."""
    from motet.core.commands.builtin.workflow import workflow_execution
    from ...workflow import WorkflowRegistry

    workflow_id = workflow_id_from_tool_name(tool_name)
    try:
        workflow_data = WorkflowRegistry.prepare_workflow_for_execution(
            workflow_id=workflow_id,
            llm_parameters=parameters,
            motet=motet,
        )
    except ValueError as exc:
        return _dispatch_err(
            str(exc), tool_name=tool_name, kind="workflow", workflow_id=workflow_id
        )
    except Exception as exc:
        return _dispatch_err(
            f"Error preparing workflow: {exc}",
            tool_name=tool_name,
            kind="workflow",
            workflow_id=workflow_id,
            error_type=type(exc).__name__,
        )

    try:
        result = motet.do(workflow_execution, data=workflow_data)
    except Exception as exc:
        return _target_err(exc, tool_name=tool_name, kind="workflow", workflow_id=workflow_id)

    return ok(
        result,
        meta={
            "tool_name": tool_name,
            "kind": "workflow",
            "workflow_id": workflow_id,
        },
    )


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
            "parameters) returns an error that says how to repair the call."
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
