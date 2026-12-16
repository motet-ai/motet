"""
media-probe tools: ``derive_probe_tool`` is ``derive_probe`` as a tool, for
``core.tool_call``: it stores the video (or takes a video artifact already
stored), runs ``core.derive_video_visuals`` by name and reports where it ran.
"""
from __future__ import annotations

import base64
from typing import Any, Dict

from pydantic import BaseModel, Field

from motet_sdk import get_motet_context, motet


class DeriveProbeParams(BaseModel):
    """The video to store and derive."""

    video_b64: str = Field(default="", description="The video, base64-encoded mp4, to store first")
    source_artifact_id: str = Field(default="", description="A video artifact already stored; skips the upload")


@motet.tool(
    description=(
        "Test tool: store a video and derive its frames, then say which worker ran the derivation. "
        "Use only to check media routing; do not use it for real uploads. Returns artifact_id, the "
        "derivation's keys, worker_id and component."
    ),
    name="derive_probe_tool",
    schema=DeriveProbeParams,
    category="media-probe",
    cost_class="low",
)
def derive_probe_tool(params: Dict[str, Any]) -> Dict[str, Any]:
    """Store the video, derive its frames and say where the derivation ran."""
    parsed = DeriveProbeParams(**(params or {}))
    ctx = get_motet_context()
    artifact_id = parsed.source_artifact_id or ctx.artifact_store.put(
        base64.b64decode(parsed.video_b64), content_type="video/mp4", kind="user_upload",
        metadata={"filename": "media-probe.mp4"},
    )
    result = ctx.commands.run("core.derive_video_visuals", {"source_artifact_id": artifact_id, "max_keyframes": 3})
    meta = ctx.last_metadata
    return {
        "artifact_id": artifact_id,
        "derived": sorted(result.keys()) if isinstance(result, dict) else str(type(result)),
        "worker_id": getattr(meta, "worker_id", None),
        "component": getattr(meta, "component", None),
    }
