"""
Motet - Agentic Loop Skills / Artifact Sidecar Helpers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-28

Description:
    Skills activation and media sidecar helpers for the agentic loop.
    Attachment-tool pin names, the one media sidecar builder (a tool
    result's images shown to the model's next step: ``staged_media``, a
    ``media`` list, or an image tool's offloaded pixels), eviction of
    stale sidecar images, recording the skills ``core.activate_skill``
    loads in the turn's active skill ids, and pinning the skill workspace
    tools (the shell and the file tools) after an activation.

Dependencies:
    - structlog: Structured logging for distributed tracing
    - AgenticLoopData: tool_filter_metadata / tools mutation after skill activation
    - loop_discovery: ensure_tool_filter_required_tools, tool_schema_name
    - Message / TextPart / MediaPart: canonical sidecar message construction
    - ToolSchemaExporter: export the skill workspace tools' schemas after activation

Usage:
    from motet.core.reasoning.react.loop_skills import (
        StepImages,
        build_media_sidecar,
        evict_stale_media_sidecars,
        expose_activated_skill_tools,
        record_activated_skills,
    )

    sidecar = build_media_sidecar(
        [StepImages(tool_call_id="call_1", tool_name="core.skill_file_read", media=refs,
                    label="/scratch/skills/pptx/slide-01.jpg")],
        current_iteration=1, visible=True,
    )

Notes:
    - This module is the home of these symbols: import and patch them here.
      agentic_loop calls the attachment-pin and skill-exposure helpers;
      build_media_sidecar is called from loop_execution.
    - Naming: helpers crossing a module boundary are public; the sidecar kind and
      max-age constants stay module-private. A leading underscore on a
      cross-module name makes Pyright report the definition as unaccessed and
      the importer as reportPrivateUsage.
    - A media sidecar is a synthetic user message (content_kind
      ``observation_media_sidecar``) carrying artifact-backed MediaParts:
      one per step, after the step's last tool result, each call's images
      under a heading naming the file and the tool call. A sidecar between
      a step's results would make the history sanitizer drop the step (its
      calls and results), and the model would ask for the images again.
      For a model without vision it carries only text saying the images
      were not shown. Stale image parts are evicted after
      ``_SIDECAR_MAX_AGE_ITERATIONS`` while text breadcrumbs remain.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

import structlog

from ...skills.turn_skills import ACTIVATE_SKILL_TOOL, SKILL_SHELL_TOOL, SKILL_WORKSPACE_TOOLS, mark_skill_active
from ...types import AGENT_SKILL_CONTENT_KIND, MediaPart, Message, TextPart, tool_schema_name
from .agentic_loop_data import AgenticLoopData
from .loop_discovery import ensure_tool_filter_required_tools

logger = structlog.get_logger(__name__)


def _activation_payload(result: Any) -> Optional[Dict[str, Any]]:
    """A tool's payload inside a loop tool result, unwrapped from its envelopes."""
    payload = result
    if isinstance(payload, dict) and isinstance(payload.get("result"), dict):
        payload = payload["result"]
    if isinstance(payload, dict) and payload.get("status") == "success" and isinstance(payload.get("result"), dict):
        payload = payload["result"]
    return payload if isinstance(payload, dict) else None


def _activation_execution_tool(result: Any) -> str:
    """The shell tool a core.activate_skill result names for the skill's commands (``execution.tool``), or ""."""
    payload = _activation_payload(result)
    execution = payload.get("execution") if payload is not None else None
    return str(execution.get("tool") or "").strip() if isinstance(execution, dict) else ""


ATTACHMENT_TOOL_NAMES = (
    "core.artifact_read",
    "core.search_artifacts",
    "core.artifact_view",
)
_MEDIA_SIDECAR_KIND = "observation_media_sidecar"
_SIDECAR_MAX_AGE_ITERATIONS = 2


def conversation_has_attachments(history: List[Any]) -> bool:
    for msg in reversed(history):
        role = getattr(msg, "role", None) if not isinstance(msg, dict) else msg.get("role")
        if role != "user":
            continue
        attachments = getattr(msg, "attachments", None) if not isinstance(msg, dict) else msg.get("attachments")
        return bool(attachments)
    return False


def evict_stale_media_sidecars(
    history: List[Any],
    *,
    current_iteration: int,
    max_age_iterations: int = _SIDECAR_MAX_AGE_ITERATIONS,
) -> None:
    """Drop image parts from old media sidecars while keeping their text breadcrumbs."""

    for msg in history:
        metadata = getattr(msg, "metadata", None) or {}
        if metadata.get("content_kind") != _MEDIA_SIDECAR_KIND:
            continue
        created_iteration = int(metadata.get("iteration") or 0)
        if current_iteration - created_iteration < max_age_iterations:
            continue
        parts = list(getattr(msg, "content_parts", None) or [])
        text_parts = [part for part in parts if getattr(part, "type", None) == "text"]
        if text_parts:
            msg.content_parts = text_parts  # type: ignore[attr-defined]
        elif getattr(msg, "content", None):
            msg.content_parts = [TextPart(text=str(msg.content))]  # type: ignore[attr-defined]


@dataclass(frozen=True)
class StepImages:
    """One tool call's images in a step: what the step's media sidecar shows for it.

    ``label`` is what the images are (the file a read opened, the tool's
    filename), so the model can tell several apart; ``source_artifact_id``
    is the artifact the images came from when that is not the first image
    (a video's keyframes).
    """

    tool_call_id: str
    tool_name: str
    media: List[Dict[str, Any]]
    label: str = ""
    source_artifact_id: str = ""

    def artifact_ids(self) -> List[str]:
        ids = [str(item.get("artifact_id") or "").strip() for item in self.media if isinstance(item, dict)]
        return [artifact_id for artifact_id in ids if artifact_id]


def _step_image_heading(call: StepImages, ids: List[str]) -> str:
    what = call.label or (call.source_artifact_id or ids[0])
    return f"{what}: from {call.tool_name or 'tool'}, tool call {call.tool_call_id} (artifact {call.source_artifact_id or ids[0]})"


def build_media_sidecar(
    calls: Sequence[StepImages], *, current_iteration: int, visible: bool = True,
) -> Optional[Message]:
    """The one synthetic user message that shows a step's tool images to the model's next step.

    One builder for every tool (``core.artifact_view``, a workspace image
    read, screenshots, generated images) and one message per step, written
    after the step's last tool result: providers need a step's results
    right after its calls, and the history sanitizer drops a step whose
    results a user message splits. Each call's images follow a heading
    that names its label and tool call. ``visible=False`` (the model has
    no vision) sends only text saying the images were not shown, so the
    model does not describe what it never saw.
    """
    shown = [(call, call.artifact_ids()) for call in calls]
    shown = [(call, ids) for call, ids in shown if ids]
    if not shown:
        return None
    count = sum(len(ids) for _call, ids in shown)
    headings = [_step_image_heading(call, ids) for call, ids in shown]
    if visible:
        text = "Images from the tool calls above (evidence for those calls, not a new user message):"
        content_parts: List[Any] = [TextPart(text=text)]
        for (call, _ids), heading in zip(shown, headings):
            content_parts.append(TextPart(text=heading))
            for item in call.media:
                artifact_id = str(item.get("artifact_id") or "").strip() if isinstance(item, dict) else ""
                if artifact_id:
                    content_parts.append(MediaPart(
                        media_type="image",
                        mime_type=str(item.get("mime_type") or item.get("mimeType") or "image/png"),
                        artifact_id=artifact_id,
                        filename=item.get("filename") or None,
                        detail="auto",
                    ))
    else:
        text = (
            f"The tool calls above returned {count} image(s) ({'; '.join(headings)}), but this model cannot see "
            "images, so they were not shown to you. Do not describe them as seen."
        )
        content_parts = [TextPart(text=text)]
    return Message(
        role="user",
        content=text,
        content_parts=content_parts,
        metadata={
            "content_kind": _MEDIA_SIDECAR_KIND,
            "tool_call_ids": [call.tool_call_id for call, _ids in shown],
            "artifact_ids": [artifact_id for _call, ids in shown for artifact_id in ids],
            "iteration": current_iteration,
        },
    )


def record_activated_skills(tool_results: List[Dict[str, Any]], motet: Any) -> None:
    """Add each skill a tool result loaded (``content_kind: agent_skill``) to the turn's active skill ids.

    Later tool calls in the turn inherit the metadata, so a repeat answers
    "already active"; finalize stores the ids for the next turn.
    """
    for result in tool_results:
        payload = _activation_payload(result.get("result"))
        if payload is None or payload.get("content_kind") != AGENT_SKILL_CONTENT_KIND:
            continue
        skill_id = str(payload.get("skill_id") or "")
        if skill_id:
            mark_skill_active(motet.metadata, skill_id)


def expose_activated_skill_tools(
    tool_calls: List[Dict[str, Any]],
    tool_results: List[Dict[str, Any]],
    data: AgenticLoopData,
    motet: Any,
) -> List[str]:
    """Pin the tools a core.activate_skill result names, so the next iteration can work in the skill's workspace.

    A model-driven activation is how the skill workspace tools reach the
    model: a result naming ``core.skill_shell`` pins the shell and the
    skill file tools (``SKILL_WORKSPACE_TOOLS``, the set a skill active at
    turn start gets), added to the filter's required tools and, when the
    turn's schemas lack them, exported into them. Returns the pinned names.
    """
    activated_call_ids = {
        str(call.get("tool_call_id") or "")
        for call in tool_calls
        if str(call.get("tool_name") or "") == ACTIVATE_SKILL_TOOL
    }
    if not activated_call_ids:
        return []

    names: List[str] = []
    for result in tool_results:
        if str(result.get("tool_call_id") or "") not in activated_call_ids:
            continue
        name = _activation_execution_tool(result.get("result"))
        for tool in (SKILL_WORKSPACE_TOOLS if name == SKILL_SHELL_TOOL else (name,) if name else ()):
            if tool not in names:
                names.append(tool)

    if not names:
        return []

    data.tool_filter_metadata = ensure_tool_filter_required_tools(data.tool_filter_metadata, names)

    tool_registry = getattr(motet, "tools", None)
    if tool_registry is None:
        return names

    existing = {tool_schema_name(schema) for schema in (data.tools or [])}
    missing = [name for name in names if name not in existing]
    if not missing:
        return names

    try:
        from ...tools.schema_exporter import ToolSchemaExporter

        schema_exporter = ToolSchemaExporter(
            registry=tool_registry,
            function_discovery_store=getattr(motet, "function_discovery_store", None),
        )
        extra = schema_exporter.export_canonical(preselected_tools=missing, max_tools=len(missing))
    except Exception as e:
        logger.warning("agentic_loop_activate_skill_tools_schema_export_failed", tools=missing, error=str(e))
        return names

    if extra:
        data.tools = list(data.tools or []) + [
            schema for schema in extra if tool_schema_name(schema) not in existing
        ]
        logger.info("agentic_loop_activated_skill_tools_exposed", tools=names, added=len(extra))
    return names
