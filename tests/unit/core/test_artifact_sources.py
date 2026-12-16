"""
Motet - Artifact source tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    Where a person's artifact came from (``motet.core.artifacts.sources``):
    uploads, generated images, screenshots (an image from a tool whose name
    or recorded source names a screenshot), other tool results; what "From
    your chats" lists (images and files tools wrote, never a stored tool-call
    result or a spawned agent's results); and every tool image stored with no
    expiry (it is kept as long as its conversation).

Dependencies:
    - pytest; motet.core.artifacts.sources, motet.core.tools.observation_media

Usage:
    pytest tests/unit/core/test_artifact_sources.py -q
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from motet.core.artifacts.sources import artifact_source, from_chats, is_screenshot
from motet.core.artifacts.types import ArtifactKind, ArtifactMetadata


def _meta(kind: ArtifactKind, content_type: str = "application/json", **metadata: Any) -> ArtifactMetadata:
    return ArtifactMetadata(id="a-1", kind=kind, content_type=content_type, bytes=1, checksum_sha256="x",
                            created_at=1.0, metadata=metadata)


PLAYWRIGHT = _meta(ArtifactKind.TOOL_ARTIFACT, "image/png", tool_name="mcp.playwright.browser_take_screenshot")
BROWSE = _meta(ArtifactKind.TOOL_ARTIFACT, "image/png", tool_name="core.http_get_browser",
               source="http_get_browser.screenshot")
CLIPBOARD = _meta(ArtifactKind.TOOL_ARTIFACT, "image/png", tool_name="core.device_clipboard_read", source="device_clipboard_read")
OFFLOAD = _meta(ArtifactKind.TOOL_ARTIFACT, tool_name="core.search_artifacts", tool_call_id="call-1")
SPAWN = _meta(ArtifactKind.TOOL_ARTIFACT, source="core.spawn_agents")
WORKSPACE = _meta(ArtifactKind.TOOL_ARTIFACT, "text/csv", tool_name="core.skill_shell", path="/w/out.csv")


@pytest.mark.parametrize("meta,source,listed", [
    (_meta(ArtifactKind.USER_UPLOAD, "application/pdf"), "upload", False),
    (_meta(ArtifactKind.GENERATED_IMAGE, "image/png", prompt="p"), "generated_image", True),
    (PLAYWRIGHT, "screenshot", True),
    (BROWSE, "screenshot", True),
    (CLIPBOARD, "tool_result", True),
    (OFFLOAD, "tool_result", False),
    (SPAWN, "tool_result", False),
    (WORKSPACE, "tool_result", True),
    (_meta(ArtifactKind.DERIVED_IMAGE_THUMB, "image/png"), None, False),
])
def test_where_an_artifact_came_from_and_whether_the_person_sees_it_from_their_chats(
        meta: ArtifactMetadata, source: Any, listed: bool) -> None:
    assert artifact_source(meta) == source
    assert from_chats(meta) is listed


def test_a_screenshot_is_named_by_its_tool_or_its_source() -> None:
    assert is_screenshot("mcp.playwright.browser_take_screenshot")
    assert is_screenshot("core.http_get_browser", "http_get_browser.screenshot")
    assert not is_screenshot("core.device_clipboard_read", "device_clipboard_read")


def test_every_tool_image_is_kept_with_its_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.tools import observation_media

    stored: Dict[str, Any] = {}

    class _Motet:
        tenant_id, principal_id, conversation_id, task_id = "acme", "ada", "c-1", "t-1"

        def do(self, command: Any, data: Any) -> Dict[str, str]:
            stored[data.metadata["source"]] = data.ttl_seconds
            return {"artifact_id": "art-1"}

    monkeypatch.setattr("motet.core.commands.decorator.get_motet_context", lambda: _Motet())
    observation_media.store_observation_image_bytes(b"png", "image/png", source="http_get_browser.screenshot",
                                                    tool_name="core.http_get_browser")
    observation_media.store_observation_image_bytes(b"png", "image/png", source="device_clipboard_read",
                                                    tool_name="core.device_clipboard_read")
    assert stored == {"http_get_browser.screenshot": None, "device_clipboard_read": None}
