"""
Motet - Tool Presentation Helpers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-20

Description:
    Readers and appliers for RegisteredTool.presentation keys that are not
    clip or media. drop_arguments removes caller-only parameters from the
    LLM-visible JSON schema and from last-mile execution params so the
    model cannot send an argument Motet must not forward (for example
    Playwright browser_take_screenshot filename, which writes a file and
    omits in-band image content). TAIL_PRESENTATION is the clip side a tool
    whose verdict comes last declares; every other tool is clipped from the
    head. offload_result=False tells tool_execution
    never to store the tool's result as a tool_artifact: a window over an
    artifact that already exists (core.artifact_read) or a page of the
    registry (core.tools_list) is not a new artifact, and a pointer to a
    copy of it would only send the model back to what it just read.
    dispatch_target_name names the tool whose policy governs a call made
    through the core.tool_call dispatcher: the target, never the dispatcher.
    is_workflow_tool_name and workflow_id_from_tool_name read a workflow's
    tool name (``workflow_<id>``).
    normalize_tool_name turns a tool name a model wrote as an argument (the
    wire form from its tool list, or with a ``functions.`` prefix) into the
    canonical registry name. activity_label_from_presentation reads the
    plain-word label (``activity``) a tool's row shows in a client's activity
    rail in place of its name; a label that breaks the label rule is dropped.
    tool_activity_label looks that label up for a registered tool by name, for
    the live ``tool_execution_started`` frame and the stored tool summary row
    alike, so a reloaded chat shows the words the live one did. A workflow,
    called directly or through core.tool_call, reads by its title
    (``Running the Bing Search workflow``, workflow_activity_label).

Dependencies:
    - typing: Type hints
    - motet_sdk.tool_description: ``normalize_tool_name`` and
      ``DISPATCH_TOOL_NAME``, one copy with the bundle permission policy
    - motet_sdk.streams: ``activity_label_problem``, the label rule bundle
      commands and tools are held to

Usage:
    from motet.core.tools.presentation import (
        activity_label_from_presentation,
        apply_drop_arguments,
        apply_drop_arguments_to_schema,
        dispatch_target_name,
        drop_arguments_from_presentation,
        normalize_tool_name,
        offload_result_from_presentation,
        tool_activity_label,
    )

    names = drop_arguments_from_presentation(tool.presentation)
    schema = apply_drop_arguments_to_schema(schema, names)
    params = apply_drop_arguments(params, names)
    may_store = offload_result_from_presentation(tool.presentation)  # False: never a tool_artifact
    subject = dispatch_target_name("core.tool_call", {"tool_name": "core.http_get"})  # core.http_get
    label = activity_label_from_presentation({"activity": "Searching your files"})  # or None
    label = tool_activity_label(motet.tools, "core.file_search")  # the registered tool's, or None

Notes:
    - Helpers take a merged presentation dict; only tool_activity_label reads a registry.
    - MCP YAML and @motet.tool / register() share the same keys.
    - Schema apply handles a flat JSON Schema or an MCP inputSchema wrapper.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from motet_sdk.streams import activity_label_problem
from motet_sdk.tool_description import DISPATCH_TOOL_NAME, normalize_tool_name

_DROP_ARGUMENTS_KEY = "drop_arguments"


#: Presentation for a tool whose verdict comes last (the shells, process
#: control): the loop keeps the end of its output. Every other
#: tool is clipped from the head by default.
TAIL_PRESENTATION: Dict[str, Any] = {"observation_clip": "tail"}

def dispatch_target_name(tool_name: Optional[str], parameters: Any) -> str:
    """The tool whose policy governs this call.

    A call through ``core.tool_call`` returns the target's result verbatim,
    so the target's presentation and name decide how that result is clipped
    and whether it may be stored. Any other tool is its own subject, as is a
    dispatcher call that names no target.
    """
    name = (tool_name or "").strip()
    if name != DISPATCH_TOOL_NAME or not isinstance(parameters, Mapping):
        return name
    target = parameters.get("tool_name")
    if not isinstance(target, str):
        return name
    return normalize_tool_name(target) or name


def activity_label_from_presentation(presentation: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The tool's row label (``presentation.activity``), stripped; ``None`` when absent or breaking the label rule."""
    if not isinstance(presentation, Mapping):
        return None
    label = presentation.get("activity")
    if label is None or activity_label_problem(label):
        return None
    return str(label).strip()


#: A workflow's tool name is ``workflow_<id>`` (one level, no dots to convert).
WORKFLOW_TOOL_PREFIX = "workflow_"


def is_workflow_tool_name(name: Optional[str]) -> bool:
    """Whether a tool name is a workflow's (``workflow_<id>``)."""
    return (name or "").startswith(WORKFLOW_TOOL_PREFIX)


def workflow_id_from_tool_name(name: str) -> str:
    """The workflow id in ``workflow_<id>``; any other name as it is."""
    return name[len(WORKFLOW_TOOL_PREFIX):] if is_workflow_tool_name(name) else name


def workflow_activity_label(tool_name: str) -> Optional[str]:
    """A workflow tool's row label from its title (``Running the Bing Search workflow``); ``None`` without one.

    The workflow is the one the running command's caller may run (a saved one read from the tenant's catalog).
    """
    if not is_workflow_tool_name(tool_name):
        return None
    from motet.core.workflow.user_catalog import find_visible_workflow

    workflow = find_visible_workflow(workflow_id_from_tool_name(tool_name))
    title = " ".join(str(getattr(workflow, "name", "") or "").split())
    if not title:
        return None
    label = f"Running the {title} workflow"
    return None if activity_label_problem(label) else label


def tool_activity_label(tool_registry: Any, tool_name: str, parameters: Any = None) -> Optional[str]:
    """A tool call's row label; ``None`` when it has none (a client then shows the name).

    A workflow, called directly or through ``core.tool_call`` (``parameters``
    name the target), reads by its title; any other tool by its registered
    label.
    """
    workflow_label = workflow_activity_label(dispatch_target_name(tool_name, parameters))
    if workflow_label:
        return workflow_label
    getter = getattr(tool_registry, "get", None)
    tool_info = getter(tool_name) if callable(getter) else None
    return activity_label_from_presentation(getattr(tool_info, "presentation", None))


def offload_result_from_presentation(presentation: Optional[Mapping[str, Any]]) -> bool:
    """Whether tool_execution may store this tool's result as a tool_artifact.

    Default ``True``. Only an explicit ``offload_result: false`` opts out;
    any other value keeps the allowlist / oversized policy in charge.
    """
    if not isinstance(presentation, Mapping):
        return True
    return presentation.get("offload_result") is not False


def drop_arguments_from_presentation(
    presentation: Optional[Mapping[str, Any]],
) -> Tuple[str, ...]:
    """Read ``presentation.drop_arguments`` as a de-duplicated name tuple."""
    if not isinstance(presentation, Mapping):
        return ()
    raw = presentation.get(_DROP_ARGUMENTS_KEY)
    if isinstance(raw, str):
        name = raw.strip()
        return (name,) if name else ()
    if not isinstance(raw, (list, tuple)):
        return ()
    names: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        names.append(name)
    return tuple(names)


def apply_drop_arguments(
    params: Any,
    names: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Return params without the named keys. Does not mutate ``params``."""
    if not isinstance(params, dict):
        return {}
    drop = {name for name in (names or ()) if isinstance(name, str) and name}
    if not drop or drop.isdisjoint(params):
        return params
    return {key: value for key, value in params.items() if key not in drop}


def _drop_from_object_schema(
    schema: Dict[str, Any],
    drop: Iterable[str],
) -> Dict[str, Any]:
    names = {name for name in drop if isinstance(name, str) and name}
    if not names:
        return schema
    raw_props = schema.get("properties")
    raw_required = schema.get("required")
    props: Dict[str, Any] = raw_props if isinstance(raw_props, dict) else {}
    required: List[Any] = raw_required if isinstance(raw_required, list) else []
    props_hit = bool(names.intersection(props))
    req_hit = any(item in names for item in required)
    if not props_hit and not req_hit:
        return schema
    out = dict(schema)
    if props_hit:
        out["properties"] = {
            key: value for key, value in props.items() if key not in names
        }
    if req_hit:
        out["required"] = [item for item in required if item not in names]
    return out


def apply_drop_arguments_to_schema(
    schema: Any,
    names: Optional[Sequence[str]] = None,
) -> Any:
    """Remove named properties and required entries from a JSON Schema.

    Accepts a flat object schema or an MCP tool dict with ``inputSchema``.
    Returns ``schema`` unchanged when there is nothing to drop.
    """
    if not isinstance(schema, dict):
        return schema
    drop = [name for name in (names or ()) if isinstance(name, str) and name]
    if not drop:
        return schema
    if isinstance(schema.get("inputSchema"), dict):
        inner = _drop_from_object_schema(dict(schema["inputSchema"]), drop)
        if inner is schema["inputSchema"]:
            return schema
        out = dict(schema)
        out["inputSchema"] = inner
        return out
    return _drop_from_object_schema(schema, drop)


__all__ = [
    "activity_label_from_presentation",
    "apply_drop_arguments",
    "apply_drop_arguments_to_schema",
    "drop_arguments_from_presentation",
]
