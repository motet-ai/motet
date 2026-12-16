"""
media-probe commands: ``derive_probe`` stores the video it is given as the
bundle's own artifact, runs ``core.derive_video_visuals`` on it by name and
reports which worker ran the derivation and the component that placed it. A
bundle seat's call to a media command must reach the tenant's media seat.
"""
from __future__ import annotations

import base64
from typing import Any, Dict

from pydantic import Field

from motet_sdk import BaseCommandData, MotetContext, motet


class DeriveProbeData(BaseCommandData):
    """The video to store and derive."""

    video_b64: str = Field(..., description="The video, base64-encoded mp4")


@motet.command(timeout_seconds=300)
def derive_probe(data: DeriveProbeData, motet: MotetContext) -> Dict[str, Any]:
    """Store the video, derive its frames and say where the derivation ran."""
    artifact_id = motet.artifact_store.put(
        base64.b64decode(data.video_b64), content_type="video/mp4", kind="user_upload",
        metadata={"filename": "media-probe.mp4"},
    )
    result = motet.commands.run("core.derive_video_visuals", {"source_artifact_id": artifact_id, "max_keyframes": 3})
    meta = motet.last_metadata
    return {
        "artifact_id": artifact_id,
        "derived": sorted(result.keys()) if isinstance(result, dict) else str(type(result)),
        "worker_id": getattr(meta, "worker_id", None),
        "component": getattr(meta, "component", None),
    }
