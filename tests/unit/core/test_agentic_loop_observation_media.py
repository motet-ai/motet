"""
Motet - Agentic loop observation media tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    Unit tests for presentation.observation_media: image tools offload
    in-band pixels via create_artifact, collect artifact-backed refs,
    and attach a vision sidecar. Text http_get_browser fetches do not
    attach. Catalog fetches through core.tool_call unwrap to the target
    name.

Usage:
    pytest tests/unit/core/test_agentic_loop_observation_media.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from motet.core.reasoning.react.loop_execution import _get_presentation_for_tool
from motet.core.reasoning.react.loop_observations import dispatched_tool_name
from motet.core.tools.observation_media import observation_media_from_presentation
from motet.core.reasoning.react.loop_skills import (
    _MEDIA_SIDECAR_KIND,
    StepImages,
    build_media_sidecar,
    evict_stale_media_sidecars,
)
from motet.core.devices.tools import register as register_device_tools
from motet.core.tools.builtin.http_get_browser import register_browser
from motet.core.tools.builtin.image_generation import register as register_image_generation
from motet.core.tools.observation_media import (
    collect_observation_media_refs,
    media_part_dict,
    observation_image_filename,
    offload_inband_observation_images,
    redact_inband_image_payloads,
    wants_observation_media,
    store_observation_image_bytes,
)
from motet.core.tools.registry import ToolRegistry
from motet.core.tools.result_formatting import extract_text_from_mcp_result
from motet.core.types import MediaPart, TextPart


def test_observation_media_from_presentation() -> None:
    assert observation_media_from_presentation(None) is None
    assert observation_media_from_presentation({}) is None
    assert observation_media_from_presentation({"observation_media": "image"}) == "image"
    assert observation_media_from_presentation({"observation_media": "IMAGE"}) == "image"
    assert observation_media_from_presentation({"observation_media": "video"}) is None


def test_collect_refs_from_media_and_clipboard() -> None:
    refs = collect_observation_media_refs(
        {
            "media": [
                {"artifact_id": "gen-1", "mime_type": "image/png", "media_type": "image"},
            ]
        }
    )
    assert refs == [{"artifact_id": "gen-1", "mime_type": "image/png"}]

    clip_refs = collect_observation_media_refs(
        {"artifact_id": "clip-1", "mime": "image/jpeg", "kind": "binary"}
    )
    assert clip_refs == [{"artifact_id": "clip-1", "mime_type": "image/jpeg"}]


def test_collect_refs_skips_non_image_binary() -> None:
    assert collect_observation_media_refs(
        {"artifact_id": "bin-1", "mime": "application/octet-stream"}
    ) == []


def test_plain_http_get_browser_text_has_no_media() -> None:
    result = {"status": 200, "title": "Example", "main_content": "Hello"}
    assert collect_observation_media_refs(result) == []
    assert wants_observation_media(result, observation_media=None) is False


def test_http_get_browser_screenshot_media_attaches() -> None:
    result = {
        "status": 200,
        "main_content": "Hello",
        "media": [{"artifact_id": "shot-1", "mime_type": "image/png", "media_type": "image"}],
    }
    assert wants_observation_media(result, observation_media=None)


def test_offload_mcp_image_strips_base64() -> None:
    stored: list[tuple[bytes, str]] = []

    def store(payload: bytes, mime: str) -> str:
        stored.append((payload, mime))
        return "art-shot"

    result = {
        "content": [
            {"type": "text", "text": "Screenshot captured"},
            {"type": "image", "data": "aGVsbG8=", "mimeType": "image/png"},
        ]
    }
    parts = offload_inband_observation_images(result, store=store, tool_name="mcp.playwright.browser_take_screenshot")
    assert parts[0]["artifact_id"] == "art-shot"
    image = result["content"][1]
    assert image["artifact_id"] == "art-shot"
    assert "data" not in image
    assert result["media"][0]["artifact_id"] == "art-shot"
    text = extract_text_from_mcp_result(result)
    assert "art-shot" in text
    assert "aGVsbG8=" not in text


def test_offload_screenshot_field_strips_base64() -> None:
    def store(payload: bytes, mime: str) -> str:
        assert mime == "image/png"
        return "art-browser"

    result = {"title": "Example", "screenshot": "aGVsbG8="}
    offload_inband_observation_images(result, store=store)
    assert result["screenshot"] == {"artifact_id": "art-browser", "mime_type": "image/png"}
    dumped = extract_text_from_mcp_result(result)
    assert "aGVsbG8=" not in dumped
    assert "art-browser" in dumped


def test_redact_inband_image_payloads() -> None:
    redacted = redact_inband_image_payloads(
        {"content": [{"type": "image", "data": "AAAA" * 80, "mimeType": "image/png"}]}
    )
    assert "data" not in redacted["content"][0]


def test_sidecar_from_presentation_and_artifact() -> None:
    sidecar = build_media_sidecar(
        [StepImages(tool_call_id="call-9", tool_name="core.image_generation",
                    media=[{"artifact_id": "gen-1", "mime_type": "image/png"}])],
        current_iteration=2,
    )
    assert sidecar is not None
    assert sidecar.role == "user"
    assert sidecar.metadata["content_kind"] == _MEDIA_SIDECAR_KIND
    assert sidecar.metadata["tool_call_ids"] == ["call-9"]
    media = [part for part in sidecar.content_parts if isinstance(part, MediaPart)]
    assert [part.artifact_id for part in media] == ["gen-1"]
    text = [part for part in sidecar.content_parts if isinstance(part, TextPart)]
    assert "not a new user message" in text[0].text


def test_sidecar_eviction_drops_images_keeps_breadcrumb() -> None:
    sidecar = build_media_sidecar(
        [StepImages(tool_call_id="call-2", tool_name="mcp.playwright.browser_take_screenshot",
                    media=[{"artifact_id": "shot-1", "mime_type": "image/png"}])],
        current_iteration=1,
    )
    assert sidecar is not None
    history = [sidecar]
    evict_stale_media_sidecars(history, current_iteration=2)
    assert any(isinstance(part, MediaPart) for part in sidecar.content_parts)
    evict_stale_media_sidecars(history, current_iteration=3)
    assert not any(isinstance(part, MediaPart) for part in sidecar.content_parts)
    assert any(isinstance(part, TextPart) for part in sidecar.content_parts)


def test_loop_reads_media_after_tool_call_unwrap() -> None:
    class FakeTools:
        def get(self, name: str) -> object:
            if name == "core.image_generation":
                return SimpleNamespace(presentation={"observation_media": "image"})
            if name == "core.tool_call":
                return SimpleNamespace(presentation=None)
            return None

    motet = SimpleNamespace(tools=FakeTools())
    subject = dispatched_tool_name(
        "core.tool_call",
        tool_call={"parameters": {"tool_name": "core.image_generation"}},
    )
    media = observation_media_from_presentation(
        _get_presentation_for_tool(motet, subject)
    )
    assert subject == "core.image_generation"
    assert media == "image"
    assert wants_observation_media(
        {"media": [{"artifact_id": "gen-1", "mime_type": "image/png"}]},
        observation_media=media,
    )


def test_image_builtins_register_observation_media() -> None:
    registry = ToolRegistry()
    register_image_generation(registry)
    register_device_tools(registry)
    register_browser(registry)
    assert (
        observation_media_from_presentation(registry.get("core.image_generation").presentation)
        == "image"
    )
    assert (
        observation_media_from_presentation(registry.get("core.device_clipboard_read").presentation)
        == "image"
    )
    assert (
        observation_media_from_presentation(registry.get("core.http_get_browser").presentation)
        is None
    )


def test_observation_image_filename() -> None:
    assert (
        observation_image_filename("mcp.playwright.browser_take_screenshot", "image/png")
        == "mcp_playwright_browser_take_screenshot.png"
    )
    assert observation_image_filename("core.device_clipboard_read", "image/jpeg") == (
        "core_device_clipboard_read.jpg"
    )
    assert observation_image_filename("", "application/octet-stream") == "tool.png"


def test_store_observation_image_bytes_uses_create_artifact() -> None:
    captured: dict[str, object] = {}

    def _do(cmd: object, data: object) -> dict[str, str]:
        captured["cmd"] = cmd
        captured["data"] = data
        return {"artifact_id": "art-obs-1"}

    fake_motet = SimpleNamespace(
        tenant_id="t1",
        principal_id="p1",
        conversation_id="c1",
        task_id="task-1",
        do=_do,
    )
    with patch(
        "motet.core.commands.decorator.get_motet_context",
        return_value=fake_motet,
    ):
        artifact_id = store_observation_image_bytes(
            b"\x89PNG",
            "image/png",
            source="observation_media",
            tool_name="mcp.playwright.browser_take_screenshot",
        )
    assert artifact_id == "art-obs-1"
    from motet.core.commands.builtin.artifacts import create_artifact

    assert captured["cmd"] is create_artifact
    data = captured["data"]
    assert getattr(data, "kind") == "tool_artifact"
    assert getattr(data, "filename") == "mcp_playwright_browser_take_screenshot.png"
    assert getattr(data, "content_type") == "image/png"
    assert getattr(data, "conversation_id") == "c1"
    assert getattr(data, "trigger_derivations") is True
    assert getattr(data, "include_text_derivation_for_json") is False
    assert getattr(data, "ttl_seconds") is None  # kept as long as its conversation
    assert getattr(data, "payload") == b"\x89PNG"
    metadata = getattr(data, "metadata")
    assert metadata["source"] == "observation_media"
    assert metadata["tool_name"] == "mcp.playwright.browser_take_screenshot"
    assert metadata["conversation_id"] == "c1"
    assert metadata["task_id"] == "task-1"
    assert metadata["byte_length"] == 4


def test_store_observation_image_bytes_passes_extra_metadata_and_keeps_the_image() -> None:
    captured: dict[str, object] = {}

    def _do(cmd: object, data: object) -> dict[str, str]:
        captured["data"] = data
        return {"artifact_id": "art-clip-1"}

    fake_motet = SimpleNamespace(
        tenant_id="t1",
        principal_id="p1",
        conversation_id="c1",
        task_id="task-1",
        do=_do,
    )
    with patch(
        "motet.core.commands.decorator.get_motet_context",
        return_value=fake_motet,
    ):
        artifact_id = store_observation_image_bytes(
            b"jpeg",
            "image/jpeg",
            source="device_clipboard_read",
            tool_name="core.device_clipboard_read",
            extra_metadata={"mode": "binary", "mime": "image/jpeg"},
        )
    assert artifact_id == "art-clip-1"
    data = captured["data"]
    assert getattr(data, "filename") == "core_device_clipboard_read.jpg"
    assert getattr(data, "ttl_seconds") is None
    metadata = getattr(data, "metadata")
    assert metadata["source"] == "device_clipboard_read"
    assert metadata["mode"] == "binary"
    assert metadata["mime"] == "image/jpeg"


def test_store_observation_image_bytes_skips_without_identity() -> None:
    fake_motet = SimpleNamespace(
        tenant_id=None,
        principal_id=None,
        do=lambda *args, **kwargs: {"artifact_id": "x"},
    )
    with patch(
        "motet.core.commands.decorator.get_motet_context",
        return_value=fake_motet,
    ):
        assert (
            store_observation_image_bytes(b"x", "image/png", source="observation_media")
            is None
        )


def test_a_file_tools_staged_image_attaches_and_its_reply_media_merges() -> None:
    """``ok(staged_media=...)`` shows the model an image; ``ok(media=...)`` goes into the turn's reply."""
    from motet.core.reasoning.react.agentic_loop import _merge_tool_result_media
    from motet.core.tools.protocol import ok

    viewed = ok({"path": "/scratch/slide-1.png"}, staged_media=[media_part_dict("img-1", "image/png")])
    assert wants_observation_media(viewed)  # staged_media alone asks; vision decides images or a note
    assert "media" not in viewed and "sidecar_required" not in viewed

    deck = {"type": "media", "media_type": "file", "mime_type": "application/pdf", "artifact_id": "deck-1",
            "filename": "deck.pdf"}
    reply: list = []
    _merge_tool_result_media(reply, [{"status": "success", "result": ok({"returncode": 0}, media=[deck])}])
    assert reply == [deck]
