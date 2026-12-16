"""
Motet - MotetContext Descriptors

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    What the MotetContext resource helpers report about a tool, a model and
    a workflow: plain dicts of JSON values, built from the registries'
    objects. A descriptor holds what command code may rely on (names,
    descriptions, schemas, limits) and nothing that is the worker's own (a
    tool's function, a model's adapter routing, a workflow's steps).

    - ``motet.models.list`` / ``get`` return model descriptors.
    - ``motet.workflows.get`` returns a workflow descriptor; the
      ``core.workflow_list`` command's rows are the same descriptor.
    - ``tool_descriptor`` is a tool as a descriptor. ``motet.tools.get``
      returns the registered tool itself, which has the descriptor's
      fields as attributes.

Dependencies:
    - motet.core.tools.schema_normalizer: a tool's parameters as JSON Schema
      (a Pydantic class, or an MCP tool's ``inputSchema``)
    - motet.core.bundles.bundle_names.serving_bundle: the installed bundle that serves a tool
    - motet.core.registry: a workflow id's namespace
    - motet.core.workflow.user_catalog: whether a workflow is a user's

Usage:
    from motet.core.commands.context.descriptors import (
        model_descriptor, tool_descriptor, workflow_descriptor,
    )

    row = workflow_descriptor(WorkflowRegistry.get("get-news.top_headlines"))
    row["required_inputs"]

Notes:
    - Every value is JSON-serializable: sets become sorted lists and dates
      ISO strings.
    - An agent's descriptor is ``serialize_agent_config``
      (``motet.core.agents.discovery``), which ``motet.agents.list`` rows
      and ``motet.agents.get`` share.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import structlog
from motet.core.bundles.bundle_names import serving_bundle

logger = structlog.get_logger(__name__)


def tool_json_schema(tool: Any) -> Dict[str, Any]:
    """A registered tool's parameters as JSON Schema; empty when it declares none."""
    from motet.core.tools.schema_normalizer import tool_parameter_schema

    try:
        return tool_parameter_schema(getattr(tool, "tool_schema", None))
    except Exception as exc:
        logger.warning(
            "tool_descriptor_schema_failed",
            tool=getattr(tool, "name", ""),
            error=str(exc),
            error_type=type(exc).__name__,
        )
        return {}


def tool_descriptor(tool: Any) -> Dict[str, Any]:
    """A registered tool as a descriptor."""
    name = str(getattr(tool, "name", "") or "")
    return {
        "name": name,
        "description": str(getattr(tool, "description", "") or ""),
        "category": str(getattr(tool, "category", "") or "general"),
        "keywords": [str(k) for k in (getattr(tool, "keywords", None) or [])],
        "priority": int(getattr(tool, "priority", 0) or 0),
        "json_schema": tool_json_schema(tool),
        "timeout_seconds": getattr(tool, "default_timeout_seconds", None),
        "cost_class": getattr(tool, "cost_class", None),
        "presentation": dict(getattr(tool, "presentation", None) or {}),
        "bundle_id": serving_bundle(name) or None,
    }


def model_descriptor(spec: Any) -> Dict[str, Any]:
    """A model spec as a descriptor."""
    released_at = getattr(spec, "released_at", None)
    return {
        "provider": str(getattr(spec, "provider", "") or ""),
        "name": str(getattr(spec, "name", "") or ""),
        "display_name": getattr(spec, "display_name", None),
        "capabilities": sorted(str(c) for c in (getattr(spec, "capabilities", None) or [])),
        "max_output_tokens": int(getattr(spec, "max_output_tokens", 0) or 0),
        "released_at": released_at.isoformat() if released_at is not None else None,
    }


def workflow_descriptor(workflow: Any) -> Dict[str, Any]:
    """A workflow definition as a descriptor (no steps). An authored (``user.*``) one also says the project it was
    registered in and whether it is shared with it."""
    from motet.core.registry import namespace_from_qualified_name
    from motet.core.workflow.user_catalog import is_user_workflow_id, project_of, share_of

    workflow_id = str(getattr(workflow, "workflow_id", "") or "")
    steps = getattr(workflow, "steps", None)
    authored = {"project_id": project_of(workflow) or None, "shared": share_of(workflow) is not None} \
        if is_user_workflow_id(workflow_id) else {}
    return {
        **authored,
        "workflow_id": workflow_id,
        "name": getattr(workflow, "name", None) or workflow_id,
        "description": getattr(workflow, "description", None) or "",
        "step_count": len(steps) if steps else 0,
        "source": "user_catalog" if is_user_workflow_id(workflow_id) else "registry",
        "bundle_id": namespace_from_qualified_name(workflow_id),
        "input_parameters": getattr(workflow, "input_parameters", None),
        "required_inputs": getattr(workflow, "required_inputs", None),
        "use_for": getattr(workflow, "use_for", None),
        "output_field": getattr(workflow, "output_field", None),
        "presentation": getattr(workflow, "presentation", None),
    }


def descriptors(items: Optional[List[Any]], describe: Any) -> List[Dict[str, Any]]:
    """``describe`` applied to each of ``items``."""
    return [describe(item) for item in (items or [])]


__all__ = [
    "descriptors",
    "model_descriptor",
    "tool_descriptor",
    "tool_json_schema",
    "workflow_descriptor",
]
