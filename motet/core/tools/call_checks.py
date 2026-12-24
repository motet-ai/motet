"""
Motet - Checks before a tool or workflow call

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-20

Description:
    ``check_call`` is the one set of checks a call by name passes before it
    runs, for ``core.tool_call`` (a model dispatching a catalog tool) and for
    a chat request's ``prefilled_tool_calls`` (the agent loop's first action).
    In order: the agent's ToolFilter (``tool_permitted_by_filter``: exclude,
    prefix, category, no_workflows, meta-tool recursion), a device that
    offers a device tool, the person's view of an MCP server's tools, tools
    registered hidden from agents, the target exists (a registry tool, an
    MCP tool, or a workflow the caller may run: ``find_visible_workflow``,
    which reads a saved workflow from the tenant's catalog), and the arguments against the
    tool's Pydantic schema or the workflow's required fields.

Dependencies:
    - motet.core.tools.meta_tool_policy: tool_permitted_by_filter
    - motet.core.devices.presence: drop_unoffered_for (device tools)
    - motet.core.mcp.user_tool_views: tool_offered_to_user (the person's MCP view)
    - motet.core.tools.builtin.tools_search: workflow schemas and name matches
    - motet.core.workflow.user_catalog: find_visible_workflow, whether the caller may run a workflow

Usage:
    from motet.core.tools.call_checks import check_call

    params, refusal = check_call(registry, motet, "mcp.github.list_issues", {"repo": "x"},
                                 tool_filter_metadata=filter_meta)
    if refusal is not None:
        return err(refusal.message, meta={"phase": "dispatch", **refusal.meta})

Notes:
    - ``params`` is the arguments as the tool's schema validated them
      (defaults filled), or the arguments as given when the target has no
      Pydantic schema; ``None`` when refused. ``schema_arguments`` is that
      reading on its own: an approval binds a call's arguments in the same
      form (``approvals.approval_arguments_hash``), so a call approved as the
      model wrote it matches the validated arguments ``core.tool_call``
      hands its target.
    - ``refusal.meta`` carries ``tool_name`` and, as they apply, ``denied``,
      ``kind``, ``validation_errors``, ``expected_schema`` and ``matches``.
    - An MCP tool (``mcp.<server>.<tool>``) may exist only as a proxy on the
      worker that runs ``tool_execution``, so its registry presence is not
      checked here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

from pydantic import BaseModel, ValidationError

from motet.core.devices.presence import drop_unoffered_for
from motet.core.mcp.user_tool_views import tool_offered_to_user
from .meta_tool_policy import tool_permitted_by_filter
from .name_hints import model_tool_name, tool_not_found_message
from .presentation import is_workflow_tool_name, workflow_id_from_tool_name
from .registry import ToolRegistry


@dataclass(frozen=True)
class CallRefusal:
    """Why a call by name may not run: a message the model or client can act on, and its details."""

    message: str
    meta: Dict[str, Any] = field(default_factory=dict)


def _category_for(registry: ToolRegistry, name: str) -> Optional[str]:
    if is_workflow_tool_name(name):
        return "workflow"
    reg = registry.get(name)
    cat = getattr(reg, "category", None) if reg else None
    return str(cat) if cat is not None else None


def _hidden_from_agents(registry: ToolRegistry, name: str) -> bool:
    """True when the target is registered with ``expose_to_agents=False`` (search never shows it)."""
    reg = registry.get(name)
    return reg is not None and not bool(getattr(reg, "expose_to_agents", True))


def workflow_schema_for(name: str) -> Optional[Dict[str, Any]]:
    """The JSON schema of a ``workflow_<id>`` tool name, if the workflow is agent-callable."""
    from .builtin.tools_search import workflow_entries_by_name

    entry = workflow_entries_by_name().get(name)
    return entry.get("schema") if entry is not None else None


def _workflow_exists(name: str, motet: Any) -> bool:
    """A workflow the caller may run: a core or bundle one, or a saved one read from the tenant's catalog."""
    from ..workflow.user_catalog import caller_of, find_visible_workflow

    return find_visible_workflow(workflow_id_from_tool_name(name), caller_of(motet)) is not None


def _pydantic_schema(registry: ToolRegistry, name: str) -> Optional[type[BaseModel]]:
    reg = registry.get(name)
    schema = getattr(reg, "tool_schema", None) if reg else None
    return schema if isinstance(schema, type) and issubclass(schema, BaseModel) else None


def schema_arguments(registry: ToolRegistry, name: str, parameters: Dict[str, Any]) -> Dict[str, Any]:
    """The arguments as the tool's Pydantic schema reads them (its defaults filled in), or as given when the
    tool has none. Raises ``ValidationError`` when they do not fit the schema."""
    schema = _pydantic_schema(registry, name)
    return schema(**parameters).model_dump() if schema is not None else dict(parameters)


def _check_tool_params(
    registry: ToolRegistry, name: str, parameters: Dict[str, Any]
) -> Tuple[Optional[Dict[str, Any]], Optional[CallRefusal]]:
    schema = _pydantic_schema(registry, name)
    try:
        return schema_arguments(registry, name, parameters), None
    except ValidationError as exc:
        assert schema is not None  # only a schema raises it
        return None, CallRefusal(
            f"parameters for {name!r} failed validation; see expected_schema and repair the call",
            {"tool_name": name, "kind": "tool", "validation_errors": exc.errors(),
             "expected_schema": schema.model_json_schema()},
        )


def _check_workflow_params(
    name: str, parameters: Dict[str, Any]
) -> Tuple[Optional[Dict[str, Any]], Optional[CallRefusal]]:
    schema = workflow_schema_for(name)
    required = (schema or {}).get("required") or []
    missing = [r for r in required if isinstance(r, str) and r not in parameters] if isinstance(required, list) else []
    if missing:
        return None, CallRefusal(
            f"parameters for {name!r} missing required fields {missing}; see expected_schema and repair the call",
            {"tool_name": name, "kind": "workflow", "expected_schema": schema,
             "validation_errors": [{"type": "missing", "loc": (f,), "msg": "Field required"} for f in missing]},
        )
    return dict(parameters), None


def check_call(
    registry: ToolRegistry,
    motet: Any,
    tool_name: str,
    parameters: Optional[Dict[str, Any]],
    *,
    tool_filter_metadata: Optional[Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], Optional[CallRefusal]]:
    """Run every check a call by name passes before it runs: ``(params, None)`` or ``(None, refusal)``."""
    args = dict(parameters or {})
    permitted, reason = tool_permitted_by_filter(
        tool_name, tool_filter_metadata, tool_category=_category_for(registry, tool_name)
    )
    if not permitted:
        return None, CallRefusal(reason, {"tool_name": tool_name, "denied": True})

    if not drop_unoffered_for(motet, [tool_name]):
        return None, CallRefusal(
            f"tool {tool_name!r} acts on the person's device, and none of their connected devices offers it; "
            "ask them to start their device (motet device start) or to share what it needs",
            {"tool_name": tool_name},
        )

    if not tool_offered_to_user(tool_name, motet):
        return None, CallRefusal(
            f"tool {tool_name!r} is not offered to this user by its MCP server "
            "(the user's connection lists a narrower set of tools)",
            {"tool_name": tool_name, "denied": True},
        )

    if _hidden_from_agents(registry, tool_name):
        return None, CallRefusal(
            f"tool {tool_name!r} is not exposed to agents and cannot be invoked "
            f"through {model_tool_name('core.tool_call')}",
            {"tool_name": tool_name, "denied": True},
        )

    if is_workflow_tool_name(tool_name):
        if not _workflow_exists(tool_name, motet):
            return None, CallRefusal(f"unknown workflow {tool_name!r}", {"tool_name": tool_name, "kind": "workflow"})
        return _check_workflow_params(tool_name, args)

    if not tool_name.startswith("mcp.") and registry.get(tool_name) is None:
        from .builtin.tools_search import catalog_matches_for_name

        matches = catalog_matches_for_name(registry, tool_name)
        message = tool_not_found_message(
            tool_name,
            [str(it.get("name") or "") for it in registry.describe()],
            catalog_matches=[m["name"] for m in matches],
        )
        return None, CallRefusal(
            message, {"tool_name": tool_name, "kind": "tool", **({"matches": matches} if matches else {})}
        )

    return _check_tool_params(registry, tool_name, args)


__all__ = ["CallRefusal", "check_call", "schema_arguments", "workflow_schema_for"]
