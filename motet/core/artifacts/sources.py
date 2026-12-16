"""
Motet - Where a person's artifact came from

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    One answer to "what is this artifact, to the person whose it is":
    ``artifact_source`` names an upload, an image generated for them, a
    screenshot a tool took in their chat, or another tool result;
    ``from_chats`` says whether it belongs in their Files panel's "From your
    chats" (generated images, screenshots and other images a tool returned,
    and files a tool wrote), leaving out the JSON a large tool result is
    stored as and a spawned agent's results, which are how Motet keeps a
    turn's data, not files.

Dependencies:
    - motet.core.artifacts.types: ArtifactKind, ArtifactMetadata

Usage:
    from motet.core.artifacts.sources import artifact_source, from_chats, is_screenshot

    artifact_source(meta)   # "upload" | "tool_result" | "screenshot" | "generated_image" | None
    from_chats(meta)        # True for what the person's Files panel lists from their chats

Notes:
    - A screenshot is an image a tool whose name or recorded source names a
      screenshot returned (the browse tool's, a browser MCP server's).
    - Derived artifacts (page images, thumbnails, extracted text) and bundle
      packages have no source here: they are part of their file, or no
      person's.
"""

from __future__ import annotations

from typing import Literal, Optional

from motet.core.artifacts.types import ArtifactKind, ArtifactMetadata

ArtifactSource = Literal["upload", "tool_result", "screenshot", "generated_image"]
ARTIFACT_SOURCES: tuple = ("upload", "tool_result", "screenshot", "generated_image")
#: The kinds a person's artifact listing reads.
PERSON_ARTIFACT_KINDS = (ArtifactKind.USER_UPLOAD, ArtifactKind.TOOL_ARTIFACT, ArtifactKind.GENERATED_IMAGE)


def is_screenshot(tool_name: Optional[str], source: Optional[str] = None) -> bool:
    """Whether an image from ``tool_name`` (recorded with ``source``) is a screenshot."""
    return "screenshot" in (tool_name or "").lower() or "screenshot" in (source or "").lower()


def tool_name_of(meta: ArtifactMetadata) -> str:
    """The tool that made a tool artifact, as recorded (its name, or the source it recorded)."""
    bag = meta.metadata or {}
    return str(bag.get("tool_name") or bag.get("source") or "")


def _is_image(meta: ArtifactMetadata) -> bool:
    return str(meta.content_type or "").lower().startswith("image/")


def artifact_source(meta: ArtifactMetadata) -> Optional[ArtifactSource]:
    """Where a person's artifact came from; None for a kind that is part of a file or no person's."""
    kind = ArtifactKind(getattr(meta.kind, "value", meta.kind))
    if kind is ArtifactKind.USER_UPLOAD:
        return "upload"
    if kind is ArtifactKind.GENERATED_IMAGE:
        return "generated_image"
    if kind is ArtifactKind.TOOL_ARTIFACT:
        bag = meta.metadata or {}
        if _is_image(meta) and is_screenshot(str(bag.get("tool_name") or ""), str(bag.get("source") or "")):
            return "screenshot"
        return "tool_result"
    return None


def from_chats(meta: ArtifactMetadata) -> bool:
    """Whether the person's Files panel lists it under "From your chats"."""
    source = artifact_source(meta)
    if source in ("generated_image", "screenshot"):
        return True
    if source != "tool_result":
        return False
    bag = meta.metadata or {}
    # A file a tool wrote (it has a path), or an image a tool returned; never a stored tool-call result.
    return bool(bag.get("path")) or (_is_image(meta) and not bag.get("tool_call_id"))


__all__ = [
    "ARTIFACT_SOURCES", "ArtifactSource", "PERSON_ARTIFACT_KINDS", "artifact_source", "from_chats", "is_screenshot",
    "tool_name_of",
]
