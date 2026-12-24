"""
Motet - Workflow Builder Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Built-in tool ``core.workflow_builder`` that lets an agent author a workflow
    in bundle YAML shape, validate it, execute it ephemerally, register it as
    the person's own callable ``workflow_<id>`` tool (``user.<handle>.<local>``),
    share it with the project it was registered in or stop, or unregister or
    export one. Delegates to ``motet.core.workflow.builder``.

Dependencies:
    - pydantic: Parameter schema for the tool
    - motet.core.workflow.builder: Shared parse / allowlist / modes
    - motet.core.tools.protocol: ok/err response helpers
    - motet.core.commands.decorator.get_motet_context: MotetContext for execute

Usage:
    core.workflow_builder(
        mode="validate",
        yaml="workflow_id: brief\\nname: Brief\\nsteps:\\n  ...",
    )
    core.workflow_builder(mode="register", yaml=..., replace=False)
    core.workflow_builder(mode="share", workflow_id="user.k3x9q2a1.brief", shared=True)
    core.workflow_builder(mode="unregister", workflow_id="user.k3x9q2a1.brief")

Notes:
    - Registered workflows become discoverable as ``workflow_user.<handle>.<name>``:
      to the person only, and to everyone in its project once shared.
    - Register and share wait for the person's yes (``asks_person``, for those
      modes only); an organization tool-policy rule allowing the tool by name
      turns that off. ``describe_call`` words them for the approval card.
    - Allowlisted step command_types: core.tool_execution, core.transform,
      core.workflow_execution.
    - YAML contract and placeholders live in developer docs; call
      ``core.docs_read`` rather than stuffing the manual into this description.
    - Prefer ``core.command_describe`` / ``core.tools_search`` for deep schemas.
    - An execute run's ``media`` (a step's screenshot) is copied onto the tool
      result, so it shows under the reply.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from ...oversight.call_summary import CallSummary, SummaryLine, one_line, quoted, step_lines
from ...workflow.builder import parse_workflow_document, run_workflow_builder
from ..protocol import err, ok
from ..registry import ToolRegistry
from motet.core.commands.context import get_motet_context_optional

_YAML_TEMPLATE = """\
workflow_id: my_workflow
name: My workflow
description: Short description
required_inputs: [input_a]
input_parameters:
  input_a:
    type: string
    description: What input_a means
steps:
  step_one:
    step_id: step_one
    name: First step
    command_type: core.tool_execution
    command_data:
      tool_name: <discover with core.tools_search>
      parameters:
        some_param: "{input_a}"
    dependencies: []
  step_two:
    step_id: step_two
    name: Unwrap MCP tool text
    command_type: core.transform
    command_data:
      input: "{{step_one.result}}"
      operations:
        - type: mcp_text
          output_key: text
    dependencies: [step_one]
"""

_TOOL_DESCRIPTION = (
    "Author a multi-step Motet workflow from YAML (same shape as bundle "
    "workflows/*.yaml). Use when the user wants a reusable pipeline saved as "
    "a workflow_* tool; for a one-off task, call the tools directly instead. "
    "Recipe: (1) mode=validate until ok, (2) mode=execute with context covering "
    "required_inputs to dry-run, (3) mode=register to save it as the person's "
    "own workflow_user.<handle>.<local>, which only they can list, find and run. "
    "mode=share (shared=true) shares a saved workflow with the project it was "
    "saved in, so everyone working there can run it; shared=false stops. "
    "Register and share wait for the person's yes. "
    "Also: unregister, export (bundle YAML). "
    "Allowed command_type: core.tool_execution, core.transform, "
    "core.workflow_execution. Discover tools with core.tools_search; "
    "call core.command_describe on core.transform for operation types "
    "(mcp_text unwraps MCP envelopes; playwright_result then json_parse "
    "for Playwright browser_evaluate reports). "
    "Each mode returns ok with its result (validation errors, dry-run step "
    "results, the registered workflow_id, the share state, or exported YAML). "
    "If validate fails, do not guess — call core.docs_read: "
    "doc_id=workflow-system section='YAML structure' (contract, "
    "placeholders, required_inputs vs input_parameters); "
    "section='Runtime-authored workflows (`user.*`)' for the register path; "
    "doc_id=building-workflows for the authoring tutorial. "
    "Omit doc_id on core.docs_read to list the catalog. "
    "Minimal template:\n" + _YAML_TEMPLATE
)


class WorkflowBuilderParams(BaseModel):
    """The workflow YAML and what to do with it."""

    mode: str = Field(
        ...,
        description=(
            "Builder mode. Recommended order when authoring: "
            "'validate' → 'execute' (with context) → 'register'. "
            "Also: 'share' (with shared), 'unregister' (remove user.*), 'export' (bundle-shaped YAML)."
        ),
    )
    yaml: Optional[str] = Field(
        default=None,
        description=(
            "Bundle-shaped workflow YAML. Required for validate/execute/register. "
            "Must include workflow_id; required_inputs as a string list; steps as a "
            "map with command_type + command_data. Read core.docs_read "
            "doc_id=workflow-system section='YAML structure' for the contract."
        ),
    )
    workflow_id: Optional[str] = Field(
        default=None,
        description=(
            "Optional id override for validate/execute/register (rewritten to "
            "user.<handle>.<local>, the handle the person's own). Required for share, "
            "unregister and export of an existing id."
        ),
    )
    context: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "Inputs for mode=execute. Keys must cover required_inputs "
            "(e.g. {\"query\": \"tesla\"})."
        ),
    )
    replace: bool = Field(
        default=False,
        description="When true, allow overwriting the person's own user.* workflow on register.",
    )
    shared: bool = Field(
        default=True,
        description="For mode=share: true shares the workflow with its project, false stops sharing it.",
    )


#: The modes that save or share a workflow for others' agents: each waits for the person's yes.
ASKING_MODES = frozenset({"register", "share"})


def asks_person(params: Dict[str, Any]) -> bool:
    """A register or a share asks the person first (``call_gate.asks_person``)."""
    return str((params or {}).get("mode") or "").strip().lower() in ASKING_MODES


def describe_call(params: Dict[str, Any]) -> Optional[CallSummary]:
    """A register or a share in words for its approval card."""
    parsed = WorkflowBuilderParams(**params)
    mode = parsed.mode.strip().lower()
    if mode == "share":
        name = quoted(str(parsed.workflow_id or "").rsplit(".", 1)[-1], 80)
        if parsed.shared:
            return CallSummary(f"Share the workflow {name}",
                               (SummaryLine("Who can run it", "Agents of everyone in this project"),))
        return CallSummary(f"Stop sharing the workflow {name}", (SummaryLine("Who can run it", "Only you"),))
    if mode != "register":
        return None
    document, _ = parse_workflow_document(yaml_text=parsed.yaml)
    if not document:
        return None
    name = quoted(document.get("name") or document.get("workflow_id") or parsed.workflow_id, 80)
    # The steps, not the definition's own description: the agent wrote that, and it can claim more than they do.
    lines: List[SummaryLine] = []
    required, optional = document.get("required_inputs"), document.get("optional_inputs")
    inputs = [str(i) for i in required] if isinstance(required, list) else []
    if inputs:
        lines.append(SummaryLine("Asks for", one_line(", ".join(i.replace("_", " ") for i in inputs))))
    lines.extend(step_lines(document.get("steps"), [*inputs, *(str(i) for i in optional or [])]))
    if not parsed.replace:
        lines.append(SummaryLine("Who can run it", "Only you, until you share it"))
    return CallSummary(f"{'Replace' if parsed.replace else 'Save'} the workflow {name}", tuple(lines))


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """Author / validate / execute / register / share / unregister / export a workflow definition."""
    try:
        parsed = WorkflowBuilderParams(**(params or {}))
    except Exception as exc:
        return err(f"validation error: {exc}")

    motet = get_motet_context_optional()
    result = run_workflow_builder(
        mode=parsed.mode,
        yaml_text=parsed.yaml,
        workflow_id=parsed.workflow_id,
        context=parsed.context,
        replace=bool(parsed.replace),
        shared=bool(parsed.shared),
        motet=motet,
        side="command",
    )
    payload = result.to_dict()
    run_result = payload.get("result") if result.ok else None
    # A test run's media (a screenshot a step took) reaches the reply like the workflow's own run.
    media = run_result.get("media") if isinstance(run_result, dict) else None
    if not result.ok:
        # Surface structured errors for LLM repair in both error + result.
        return err(
            "; ".join(e.message for e in result.errors) or "workflow builder failed",
            meta={"builder": payload},
        )
    return ok(payload, media=media if isinstance(media, list) else None)


def register(registry: ToolRegistry) -> None:
    """Register core.workflow_builder."""
    registry.register(
        name="core.workflow_builder",
        description=_TOOL_DESCRIPTION,
        func=run,
        tool_schema=WorkflowBuilderParams,
        triggers=["workflow_builder:", "build_workflow:"],
        category="system",
        default_timeout_seconds=120.0,
        suggested_max_calls=4,
        cost_class="medium",
        presentation={"activity": "Building a workflow"},
        asks_person=asks_person,
        describe_call=describe_call,
    )


__all__ = ["register", "run", "WorkflowBuilderParams"]
