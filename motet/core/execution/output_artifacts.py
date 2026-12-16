"""
Motet - Artifacts in and out of a workspace

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    The one way an execution tool moves files between the artifact store
    and a workspace. ``read_input_artifacts`` turns the artifacts a call
    names in ``input_artifacts`` into files placed under ``/scratch``
    before the command runs, each checked against what the call may read.
    ``capture_outputs`` keeps the files a run wrote: the paths the agent
    names in ``output_paths`` and the files it wrote under
    ``/scratch/outputs``, read back from the workspace, are each
    stored as a tool artifact of the caller, with its path, the tool, the
    conversation and the command in its metadata. They are listed in the
    person's "From your chats" and kept until the person deletes them.
    ``core.code_shell`` and ``core.skill_shell`` both use them.

Dependencies:
    - motet.core.artifacts: ArtifactKind
    - motet.core.execution.models: ExecutionInputFile, the file a workspace call places
    - motet.core.artifacts.range_utils: artifact_payload_to_bytes, a payload as the bytes a download serves

Usage:
    from motet.core.execution.output_artifacts import capture_outputs, read_input_artifacts

    files, placed = read_input_artifacts(motet.artifact_store, [("art_1", "/scratch/data.csv")])
    saved, errors = capture_outputs(
        motet.artifact_store, run.outputs, tool_name="core.code_shell",
        conversation_id=motet.conversation_id, command_id=motet.command_id)
    media = reply_media(item for item in saved if item["path"].startswith(OUTPUTS_DIR + "/"))

Notes:
    - A path stays under ``/scratch`` (no ``..``; a relative path is taken
      under it).
    - An input artifact the call cannot see refuses the call (ValueError,
      with the id). A file that cannot be read back or stored is an entry
      in ``errors``; the others are still saved.
    - ``OUTPUTS_DIR`` (``/scratch/outputs``) is where a model-facing call
      writes files for the user; ``reply_media`` turns the kept ones into
      the reply's media parts (an image as an image, anything else as a
      file, named by its path under the folder).
"""

from __future__ import annotations

import mimetypes
import posixpath
from typing import Any, Dict, Iterable, List, Optional, Tuple

import structlog

from motet.core.types import MediaPart

from .models import ExecutionInputFile

logger = structlog.get_logger(__name__)

SCRATCH_PREFIX = "/scratch"
#: Where a model-facing shell call writes files for the user: they are kept and go with the reply.
OUTPUTS_DIR = f"{SCRATCH_PREFIX}/outputs"
#: How much of a text output the tool result previews.
PREVIEW_MAX_BYTES = 4096

#: One output: its path, then its bytes or the reason it could not be read.
Output = Tuple[str, Optional[bytes], Optional[str]]


def normalize_scratch_path(raw: Any, *, field_name: str, base: str = SCRATCH_PREFIX) -> str:
    """``raw`` as an absolute path under ``/scratch``; a relative path is taken under ``base`` (itself under it)."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    if "\x00" in raw:
        raise ValueError(f"{field_name} must not contain null bytes")
    token = raw.strip()
    if not token.startswith("/"):
        token = posixpath.join(base, token)
    normalized = posixpath.normpath(token)
    if normalized == SCRATCH_PREFIX or not normalized.startswith(f"{SCRATCH_PREFIX}/"):
        raise ValueError(f"{field_name} must resolve under /scratch")
    return normalized


def read_input_artifacts(
    artifact_store: Any, inputs: Iterable[Tuple[str, str]],
) -> Tuple[List[ExecutionInputFile], List[Dict[str, Any]]]:
    """``(artifact_id, path)`` pairs as files to place, and what each placed; raises ValueError for one the call cannot read."""
    from motet.core.artifacts.range_utils import artifact_payload_to_bytes

    files: List[ExecutionInputFile] = []
    placed: List[Dict[str, Any]] = []
    for artifact_id, raw_path in inputs:
        dest = normalize_scratch_path(raw_path, field_name="input_artifacts[].path")
        meta = artifact_store.get_metadata(artifact_id)
        payload = artifact_store.get(artifact_id) if meta is not None else None
        if meta is None or payload is None:
            raise ValueError(f"artifact not found or not visible: {artifact_id}")
        try:
            content = artifact_payload_to_bytes(payload)
        except TypeError as exc:
            raise ValueError(f"artifact {artifact_id} cannot be placed as a file: {exc}") from exc
        files.append(ExecutionInputFile(path=dest, content=content, mode=0o600))
        placed.append({"artifact_id": artifact_id, "path": dest, "bytes": len(content),
                       "content_type": getattr(meta, "content_type", None)})
    return files, placed



def text_preview(content: bytes, content_type: str) -> Dict[str, Any]:
    """The start of a text output for the tool result; nothing for binary content."""
    text_like = (content_type.startswith("text/") or content_type in {"application/json", "application/xml"}
                 or content_type.endswith("+json") or content_type.endswith("+xml"))
    if not text_like:
        return {}
    head = content[:PREVIEW_MAX_BYTES]
    try:
        preview = head.decode("utf-8")
    except UnicodeDecodeError:
        return {}
    return {"preview": preview, "preview_truncated": len(content) > len(head)}


def capture_outputs(artifact_store: Any, outputs: Iterable[Output], *, tool_name: str,
                    conversation_id: Optional[str], command_id: Optional[str],
                    source_artifact_id: Optional[str] = None,
                    metadata: Optional[Dict[str, Any]] = None) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    """Store each readable output as the caller's tool artifact; (saved entries, errors)."""
    from motet.core.artifacts import ArtifactKind

    saved: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    for path, content, read_error in outputs:
        if read_error or content is None:
            errors.append({"path": path, "error": read_error or "empty output"})
            continue
        content_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
        bag = {**(metadata or {}), "path": path, "filename": posixpath.basename(path), "tool_name": tool_name,
               "conversation_id": conversation_id, "command_id": command_id}
        try:
            artifact_id = artifact_store.put(payload=content, content_type=content_type,
                                             kind=ArtifactKind.TOOL_ARTIFACT, source_artifact_id=source_artifact_id,
                                             metadata={k: v for k, v in bag.items() if v is not None})
        except Exception as exc:  # one file's failure (too large, store down) is reported; the others are saved
            logger.warning("output_artifact_store_failed", tool_name=tool_name, path=path,
                           error_type=type(exc).__name__, error=str(exc))
            errors.append({"path": path, "error": f"could not be saved: {type(exc).__name__}"})
            continue
        saved.append({"artifact_id": artifact_id, "path": path, "content_type": content_type,
                      "bytes": len(content), **text_preview(content, content_type)})
    return saved, errors


def reply_media(saved: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Media parts that hand kept outputs-folder files to the user with the reply.

    Each is a ``MediaPart`` named by its path under ``OUTPUTS_DIR``
    (``deck.pptx``, ``charts/q3.png``): the name the person sees, and how
    the reply keeps only the latest version of a file written again.
    """
    return [MediaPart.for_artifact(item["artifact_id"], item["content_type"],
                                   filename=posixpath.relpath(item["path"], OUTPUTS_DIR))
            .model_dump(exclude_none=True) for item in saved]


__all__ = [
    "OUTPUTS_DIR", "PREVIEW_MAX_BYTES", "SCRATCH_PREFIX", "Output", "capture_outputs", "normalize_scratch_path",
    "read_input_artifacts", "reply_media", "text_preview",
]
