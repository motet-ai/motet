"""
Motet - Observation Media Helpers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-19

Description:
    Helpers for attaching tool-produced images to the next model step.
    Observations never carry in-band pixels. Bytes go to a tool artifact;
    the model sees a short text pointer plus a MediaPart sidecar when
    RegisteredTool.presentation.observation_media is ``image`` or the
    result declares ``staged_media`` (shown to the model only) or ``media``
    (handed to the user, its images shown to the model too). Every part is
    a ``MediaPart`` dict (``media_part_dict``). Do not sniff
    every ``image/*`` download — only MCP image content parts, an explicit
    screenshot field, or a tool that already returned artifact-backed media.

Dependencies:
    - base64: Decode MCP / screenshot payloads before artifact storage
    - motet.core.commands.builtin.artifacts: create_artifact for the write
    - MotetContext: identity plus motet.do when storing bytes

Usage:
    from motet.core.tools.observation_media import (
        collect_observation_media_refs,
        offload_inband_observation_images,
        redact_inband_image_payloads,
        wants_observation_media,
    )

    refs = offload_inband_observation_images(result)
    if wants_observation_media(result, observation_media="image"):
        ...
    parts = nested_media(workflow_result["step_results"])  # a workflow's steps' media

Notes:
    - Fleet clip ceilings stay on observation_clip. This module only decides
      whether an image artifact is the product of the tool.
    - A workflow's result carries its steps' ``media`` at its top level
      (``nested_media``), so a screenshot a step took reaches the reply and
      the model as it does when the agent calls the tool itself.
    - A tool image (a screenshot included) is the person's file from a
      chat: kept until they delete it, alone, with every chat file or with
      the conversation it came from.
    - store_observation_image_bytes is best-effort: missing identity skips
      the write and still strips pixels from the result dict. Bytes go
      through create_artifact (filename, conversation scope, image
      derivations), not a raw store put.
"""

from __future__ import annotations

import base64
import binascii
from typing import Any, Callable, Dict, Iterable, List, Optional

from motet.core.types import MediaPart

_IMAGE_MEDIA = "image"
_MCP_IMAGE_DATA_KEYS = ("data", "base64", "blob")


def observation_media_from_presentation(presentation: Optional[Dict[str, Any]]) -> Optional[str]:
    """Read ``presentation.observation_media``. Only ``image`` is recognized."""
    if not isinstance(presentation, dict):
        return None
    value = presentation.get("observation_media")
    if isinstance(value, str) and value.strip().lower() == _IMAGE_MEDIA:
        return _IMAGE_MEDIA
    return None


def _is_image_mime(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower().startswith("image/")


def _image_mime(*candidates: Any, default: str = "image/png") -> str:
    for candidate in candidates:
        if _is_image_mime(candidate):
            return str(candidate).strip()
    return default


def _decode_base64_image(raw: Any) -> Optional[bytes]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        payload = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        try:
            payload = base64.b64decode(raw)
        except (binascii.Error, ValueError):
            return None
    return payload or None


def media_part_dict(artifact_id: str, mime_type: str, *, filename: Optional[str] = None) -> Dict[str, Any]:
    """An artifact-backed ``MediaPart`` as the dict a tool result carries (``media`` or ``staged_media``)."""
    return MediaPart.for_artifact(artifact_id, mime_type or "image/png", filename=filename).model_dump(exclude_none=True)


def latest_media(parts: Iterable[Any]) -> List[Dict[str, Any]]:
    """Media parts in order, each artifact once, and of the parts naming the same ``filename`` only the last.

    A file a turn writes again (a deck rebuilt after a fix) reaches the
    reply once, as its latest version, at the place it was last written.
    Parts without a filename are kept by artifact id alone.
    """
    out: List[Dict[str, Any]] = []
    for part in parts:
        if not isinstance(part, dict) or not str(part.get("artifact_id") or "").strip():
            continue
        artifact_id, filename = str(part["artifact_id"]), part.get("filename")
        out = [kept for kept in out
               if str(kept["artifact_id"]) != artifact_id and not (filename and kept.get("filename") == filename)]
        out.append(dict(part))
    return out


def nested_media(value: Any, *, depth: int = 12) -> List[Dict[str, Any]]:
    """Every ``media`` part found anywhere under ``value``, in order, each artifact once (``latest_media``).

    A workflow's step results keep each tool's result inside the step
    (``{status, data: {..., media: [...]}}``), and a nested workflow's
    results inside its step; this gathers their media for the workflow's own
    result. ``staged_media`` (shown to the model only) is not gathered.
    """
    found: List[Any] = []

    def _walk(node: Any, left: int) -> None:
        if left <= 0:
            return
        if isinstance(node, dict):
            for key, item in node.items():
                if key == "media" and isinstance(item, list):
                    found.extend(part for part in item if isinstance(part, dict))
                elif isinstance(item, (dict, list)):
                    _walk(item, left - 1)
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    _walk(item, left - 1)

    _walk(value, depth)
    return latest_media(found)


def _merge_media_list(result: Dict[str, Any], parts: List[Dict[str, Any]]) -> None:
    existing = result.get("media")
    merged = latest_media([*(existing if isinstance(existing, list) else []), *parts])
    if merged:
        result["media"] = merged


def _add_ref(
    refs: List[Dict[str, str]],
    seen: set[str],
    artifact_id: Any,
    mime_type: Any,
    filename: Any = None,
) -> None:
    aid = str(artifact_id or "").strip()
    if not aid or aid in seen:
        return
    seen.add(aid)
    ref = {"artifact_id": aid, "mime_type": _image_mime(mime_type)}
    if isinstance(filename, str) and filename.strip():
        ref["filename"] = filename.strip()
    refs.append(ref)


def collect_observation_media_refs(result: Any) -> List[Dict[str, str]]:
    """Collect artifact-backed image refs (``artifact_id``, ``mime_type``, ``filename`` when known) from a tool result."""
    if not isinstance(result, dict):
        return []
    refs: List[Dict[str, str]] = []
    seen: set[str] = set()

    staged = result.get("staged_media")
    if isinstance(staged, list):
        for item in staged:
            if not isinstance(item, dict):
                continue
            _add_ref(refs, seen, item.get("artifact_id"), item.get("mime_type"), item.get("filename"))

    media = result.get("media")
    if isinstance(media, list):
        for item in media:
            if not isinstance(item, dict):
                continue
            if item.get("media_type") not in (None, "image"):
                continue
            mime = item.get("mime_type") or item.get("mimeType")
            if mime and not _is_image_mime(mime):
                continue
            _add_ref(refs, seen, item.get("artifact_id"), mime, item.get("filename"))

    screenshot = result.get("screenshot")
    if isinstance(screenshot, dict):
        _add_ref(
            refs,
            seen,
            screenshot.get("artifact_id"),
            screenshot.get("mime_type") or screenshot.get("mimeType"),
        )

    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            if str(item.get("type") or "").lower() != "image":
                continue
            _add_ref(
                refs,
                seen,
                item.get("artifact_id"),
                item.get("mimeType") or item.get("mime_type"),
            )

    mime = result.get("mime") or result.get("mime_type") or result.get("content_type")
    if result.get("artifact_id") and _is_image_mime(mime):
        _add_ref(refs, seen, result.get("artifact_id"), mime)

    return refs


def wants_observation_media(result: Any, *, observation_media: Optional[str] = None) -> bool:
    """True when the result's images go to the model's next step.

    A result asks with ``staged_media`` (model only) or a ``media`` list
    (the reply, its images shown to the model too); an image tool
    (``presentation.observation_media=image``) asks for the refs found in
    its result. The loop decides how: images for a model with vision, a
    note that they were not shown for one without.
    """
    if not collect_observation_media_refs(result):
        return False
    if isinstance(result, dict) and (result.get("staged_media") or result.get("media")):
        return True
    return observation_media == _IMAGE_MEDIA


def redact_inband_image_payloads(value: Any) -> Any:
    """Drop in-band image bytes so observation text never dumps pixels."""
    if isinstance(value, dict):
        is_image = str(value.get("type") or "").lower() == "image"
        out: Dict[str, Any] = {}
        for key, item in value.items():
            if is_image and key in _MCP_IMAGE_DATA_KEYS:
                continue
            if key == "screenshot" and isinstance(item, str) and len(item) > 200:
                out[key] = f"[omitted {len(item)} chars]"
                continue
            out[key] = redact_inband_image_payloads(item)
        return out
    if isinstance(value, list):
        return [redact_inband_image_payloads(item) for item in value]
    return value


_IMAGE_FILENAME_EXT = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/svg+xml": "svg",
}


def observation_image_filename(tool_name: str, mime_type: str) -> str:
    """Stable download name from canonical tool name and MIME type."""
    stem = (tool_name or "tool").replace(".", "_")
    ext = _IMAGE_FILENAME_EXT.get((mime_type or "").strip().lower(), "png")
    return f"{stem}.{ext}"


def store_observation_image_bytes(
    payload: bytes,
    mime_type: str,
    *,
    source: str,
    tool_name: str = "",
    extra_metadata: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Persist image bytes via create_artifact when MotetContext has identity."""
    if not payload:
        return None
    try:
        from motet.core.commands.decorator import get_motet_context

        motet = get_motet_context()
    except Exception:
        return None
    if not getattr(motet, "tenant_id", None) or not getattr(motet, "principal_id", None):
        return None
    do = getattr(motet, "do", None)
    if not callable(do):
        return None
    metadata: Dict[str, Any] = {
        "source": source,
        "tool_name": tool_name or None,
        "conversation_id": getattr(motet, "conversation_id", None),
        "task_id": getattr(motet, "task_id", None),
        "byte_length": len(payload),
    }
    if extra_metadata:
        metadata.update(extra_metadata)
    metadata = {key: value for key, value in metadata.items() if value is not None}
    content_type = mime_type or "image/png"
    try:
        from motet.core.commands.builtin.artifacts import create_artifact
        from motet.core.commands.command_data_classes import CreateArtifactData

        artifact_result = do(
            create_artifact,
            data=CreateArtifactData(
                payload=payload,
                content_type=content_type,
                kind="tool_artifact",
                filename=observation_image_filename(tool_name, content_type),
                conversation_id=getattr(motet, "conversation_id", None),
                metadata=metadata,
                trigger_derivations=True,
                include_text_derivation_for_json=False,
            ),
        )
        artifact_id = (
            str(artifact_result.get("artifact_id") or "")
            if isinstance(artifact_result, dict)
            else ""
        )
        return artifact_id or None
    except Exception:
        return None


def _offload_mcp_image_item(
    item: Dict[str, Any],
    *,
    store: Callable[[bytes, str], Optional[str]],
) -> Optional[Dict[str, Any]]:
    raw = None
    for key in _MCP_IMAGE_DATA_KEYS:
        if isinstance(item.get(key), str) and item.get(key):
            raw = item.get(key)
            break
    source = item.get("source")
    if raw is None and isinstance(source, dict):
        raw = source.get("data") or source.get("base64")
    payload = _decode_base64_image(raw)
    if payload is None:
        return None
    mime = _image_mime(
        item.get("mimeType"),
        item.get("mime_type"),
        source.get("media_type") if isinstance(source, dict) else None,
        source.get("mimeType") if isinstance(source, dict) else None,
    )
    artifact_id = store(payload, mime)
    if not artifact_id:
        return None
    return media_part_dict(artifact_id, mime)


def offload_inband_observation_images(
    result: Any,
    *,
    store: Optional[Callable[[bytes, str], Optional[str]]] = None,
    tool_name: str = "",
) -> List[Dict[str, Any]]:
    """Replace in-band screenshot / MCP image bytes with artifact ids.

    Mutates ``result`` in place. Returns the media parts that were stored.
    """
    if not isinstance(result, dict):
        return []

    def _store(payload: bytes, mime: str) -> Optional[str]:
        if store is not None:
            return store(payload, mime)
        return store_observation_image_bytes(
            payload,
            mime,
            source="observation_media",
            tool_name=tool_name,
        )

    stored: List[Dict[str, Any]] = []
    content = result.get("content")
    if isinstance(content, list):
        new_content: List[Any] = []
        for item in content:
            if isinstance(item, dict) and str(item.get("type") or "").lower() == "image":
                part = _offload_mcp_image_item(item, store=_store)
                item = {
                    key: value
                    for key, value in item.items()
                    if key not in _MCP_IMAGE_DATA_KEYS
                }
                item["type"] = "image"
                if isinstance(item.get("source"), dict):
                    src = dict(item["source"])
                    src.pop("data", None)
                    src.pop("base64", None)
                    item["source"] = src
                if part is not None:
                    stored.append(part)
                    item["artifact_id"] = part["artifact_id"]
                    item["mimeType"] = part["mime_type"]
                    item["mime_type"] = part["mime_type"]
            new_content.append(item)
        result["content"] = new_content

    screenshot = result.get("screenshot")
    if isinstance(screenshot, str) and screenshot:
        payload = _decode_base64_image(screenshot)
        if payload is not None:
            artifact_id = _store(payload, "image/png")
            if artifact_id:
                result["screenshot"] = {
                    "artifact_id": artifact_id,
                    "mime_type": "image/png",
                }
                stored.append(media_part_dict(artifact_id, "image/png"))
            else:
                result.pop("screenshot", None)
                result["screenshot_omitted"] = True

    if stored:
        _merge_media_list(result, stored)
    return stored


__all__ = [
    "collect_observation_media_refs",
    "latest_media",
    "media_part_dict",
    "observation_image_filename",
    "observation_media_from_presentation",
    "offload_inband_observation_images",
    "redact_inband_image_payloads",
    "wants_observation_media",
    "store_observation_image_bytes",
]
