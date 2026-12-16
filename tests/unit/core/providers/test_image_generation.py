"""
Motet - Image Generation Tests (ADR-0113)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-09

Description:
    Unit tests for image generation (ADR-0113): the mock and OpenAI adapter
    `generate_images()` implementations (text to image, and editing source images
    through `images.edit`), the canonical capability flag, the `image_generation`
    distributed command (capability gating, artifact storage, source images) and
    the `core.image_generation` tool's source-image parameter.

Dependencies:
    - pytest: Test framework
    - motet.core.types: Canonical image-generation request/response types
    - motet.core.models.adapters.providers: Adapter implementations

Usage:
    pytest tests/unit/core/providers/test_image_generation.py

Notes:
    - The command test fakes MotetContext and adapter selection to stay pure-unit
      (no Redis / distributed stack).
"""

from __future__ import annotations

import base64
from typing import Any, Dict, List, Optional

import pytest

from motet.core.artifacts.types import ArtifactKind
from motet.core.models.adapters.base import CapabilityDescriptor
from motet.core.models.adapters.providers.mock import MockAdapter
from motet.core.models.adapters.providers.openai_responses import OpenAIResponsesAdapter
from motet.core.types import (
    GeneratedImage,
    ImageGenerationRequest,
    ImageGenerationResponse,
    MediaPart,
    RequestContext,
)


# ------------------------------------------------------------------------------------------------
# Mock adapter
# ------------------------------------------------------------------------------------------------


def test_mock_adapter_advertises_image_generation() -> None:
    adapter = MockAdapter(provider="mock", adapter_name="mock")
    caps = adapter.capabilities(model="mock")
    assert caps.supports_image_generation is True


def test_mock_adapter_generate_images_returns_n_pngs() -> None:
    adapter = MockAdapter(provider="mock", adapter_name="mock")
    resp = adapter.generate_images(ImageGenerationRequest(prompt="a fox", n=3))
    assert isinstance(resp, ImageGenerationResponse)
    assert len(resp.images) == 3
    for img in resp.images:
        assert img.mime_type == "image/png"
        # Decodes to a valid (1x1) PNG starting with the PNG magic bytes.
        raw = base64.b64decode(img.base64_data or "")
        assert raw[:8] == b"\x89PNG\r\n\x1a\n"


# ------------------------------------------------------------------------------------------------
# OpenAI adapter (stubbed client)
# ------------------------------------------------------------------------------------------------


class _FakeImageItem:
    def __init__(self, b64: Optional[str] = None, url: Optional[str] = None, revised: Optional[str] = None) -> None:
        self.b64_json = b64
        self.url = url
        self.revised_prompt = revised


class _FakeImagesResult:
    def __init__(self, items: List[_FakeImageItem]) -> None:
        self.data = items
        self.usage = None


class _FakeImagesNamespace:
    def __init__(self) -> None:
        self.captured: Dict[str, Any] = {}

    def generate(self, **kwargs: Any) -> _FakeImagesResult:
        self.captured = kwargs
        self.called = "generate"
        return _FakeImagesResult([_FakeImageItem(b64="QUJD", revised="a revised prompt")])

    def edit(self, **kwargs: Any) -> _FakeImagesResult:
        self.captured = kwargs
        self.called = "edit"
        return _FakeImagesResult([_FakeImageItem(b64="RURJVA==")])


class _FakeOpenAIClient:
    def __init__(self) -> None:
        self.images = _FakeImagesNamespace()


def test_openai_generate_images_maps_b64(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = OpenAIResponsesAdapter(provider="openai", adapter_name="responses", credentials={"api_key": "x"})
    fake = _FakeOpenAIClient()
    monkeypatch.setattr(adapter, "_client", lambda: fake)

    resp = adapter.generate_images(
        ImageGenerationRequest(
            prompt="a watercolor fox",
            n=1,
            size="1024x1024",
            model_settings={"model_name": "gpt-image-2"},
        )
    )
    assert len(resp.images) == 1
    assert resp.images[0].base64_data == "QUJD"
    assert resp.images[0].revised_prompt == "a revised prompt"
    assert resp.model == "gpt-image-2"
    # GPT Image models reject response_format, so the adapter never sends it.
    assert "response_format" not in fake.images.captured
    assert fake.images.captured["size"] == "1024x1024"
    assert fake.images.called == "generate"
    assert "image" not in fake.images.captured
    assert resp.raw_provider_metadata == {"adapter": "openai_responses", "operation": "generate"}


class _FakeArtifactStore:
    """Artifacts by id, readable only by their owner (tenant + principal)."""

    def __init__(self, payloads: Dict[str, bytes], owner: str = "principal") -> None:
        self.payloads = payloads
        self.owner = owner
        self.reads: List[Dict[str, Any]] = []

    def get(self, artifact_id: str, *, tenant_id: str, principal_id: Optional[str],
            project_id: Optional[str]) -> Optional[bytes]:
        self.reads.append({"artifact_id": artifact_id, "tenant_id": tenant_id, "principal_id": principal_id})
        if tenant_id != "tenant" or principal_id != self.owner:
            return None
        return self.payloads.get(artifact_id)

    def get_metadata(self, artifact_id: str, **_kw: Any) -> None:
        # Not shared with the project: no project-scope copy to fall back to.
        return None


def _png_bytes() -> bytes:
    from motet.core.models.adapters.providers.mock import _MOCK_PNG_B64

    return base64.b64decode(_MOCK_PNG_B64)


def _edit_request(*ids: str, context: Optional[RequestContext] = None) -> ImageGenerationRequest:
    return ImageGenerationRequest(
        prompt="redraw this photo as a cartoon",
        input_images=[MediaPart(media_type="image", mime_type="image/png", artifact_id=i) for i in ids],
        model_settings={"model_name": "gpt-image-2"},
        request_context=context or RequestContext(tenant_id="tenant", principal_id="principal", project_id="default"),
    )


def test_openai_edit_sends_source_images_to_images_edit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Source images go to images.edit as uploads, read as the requesting person."""
    import motet.core.artifacts as artifacts_mod

    store = _FakeArtifactStore({"photo-1": _png_bytes(), "photo-2": _png_bytes()})
    monkeypatch.setattr(artifacts_mod, "get_artifact_store", lambda: store)
    adapter = OpenAIResponsesAdapter(provider="openai", adapter_name="responses", credentials={"api_key": "x"})
    fake = _FakeOpenAIClient()
    monkeypatch.setattr(adapter, "_client", lambda: fake)

    resp = adapter.generate_images(_edit_request("photo-1", "photo-2"))

    assert fake.images.called == "edit"
    assert fake.images.captured["prompt"] == "redraw this photo as a cartoon"
    assert fake.images.captured["model"] == "gpt-image-2"
    uploads = fake.images.captured["image"]
    assert [(name, mime) for name, _raw, mime in uploads] == [("source_0.png", "image/png"),
                                                             ("source_1.png", "image/png")]
    assert all(raw[:8] == b"\x89PNG\r\n\x1a\n" for _name, raw, _mime in uploads)
    assert {r["principal_id"] for r in store.reads} == {"principal"}
    assert resp.images[0].base64_data == "RURJVA=="
    assert resp.raw_provider_metadata == {"adapter": "openai_responses", "operation": "edit"}


def test_openai_edit_sniffs_the_real_image_type(monkeypatch: pytest.MonkeyPatch) -> None:
    """A JPEG labelled image/png uploads as a .jpg with its real type."""
    import io

    from PIL import Image

    import motet.core.artifacts as artifacts_mod

    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (200, 40, 40)).save(buf, format="JPEG")
    monkeypatch.setattr(artifacts_mod, "get_artifact_store", lambda: _FakeArtifactStore({"photo": buf.getvalue()}))
    adapter = OpenAIResponsesAdapter(provider="openai", adapter_name="responses", credentials={"api_key": "x"})
    fake = _FakeOpenAIClient()
    monkeypatch.setattr(adapter, "_client", lambda: fake)

    adapter.generate_images(_edit_request("photo"))

    name, raw, mime = fake.images.captured["image"][0]
    assert (name, mime) == ("source_0.jpg", "image/jpeg")
    assert raw[:2] == b"\xff\xd8"


def test_openai_edit_without_identity_fails_before_any_call(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = OpenAIResponsesAdapter(provider="openai", adapter_name="responses", credentials={"api_key": "x"})
    fake = _FakeOpenAIClient()
    monkeypatch.setattr(adapter, "_client", lambda: fake)

    with pytest.raises(ValueError, match="requires RequestContext"):
        adapter.generate_images(_edit_request("photo", context=RequestContext(tenant_id="tenant")))
    assert not hasattr(fake.images, "called")


def test_openai_edit_of_an_image_the_person_cannot_read_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """Someone else's image is not found, and nothing reaches the provider."""
    import motet.core.artifacts as artifacts_mod

    store = _FakeArtifactStore({"theirs": _png_bytes()}, owner="someone-else")
    monkeypatch.setattr(artifacts_mod, "get_artifact_store", lambda: store)
    adapter = OpenAIResponsesAdapter(provider="openai", adapter_name="responses", credentials={"api_key": "x"})
    fake = _FakeOpenAIClient()
    monkeypatch.setattr(adapter, "_client", lambda: fake)

    with pytest.raises(ValueError, match="Image artifact not found: theirs"):
        adapter.generate_images(_edit_request("theirs"))
    assert not hasattr(fake.images, "called")


class _FailingImagesNamespace:
    def generate(self, **kwargs: Any) -> _FakeImagesResult:
        raise ValueError("provider rejected the prompt")


def test_openai_generate_images_failure_raises_provider_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A provider failure surfaces as itself, not as an error from the error metric."""
    adapter = OpenAIResponsesAdapter(provider="openai", adapter_name="responses", credentials={"api_key": "x"})
    fake = _FakeOpenAIClient()
    fake.images = _FailingImagesNamespace()  # type: ignore[assignment]
    monkeypatch.setattr(adapter, "_client", lambda: fake)

    with pytest.raises(ValueError, match="provider rejected the prompt"):
        adapter.generate_images(
            ImageGenerationRequest(prompt="a cat bird", model_settings={"model_name": "gpt-image-2"})
        )


# ------------------------------------------------------------------------------------------------
# image_generation command (faked MotetContext + adapter selection)
# ------------------------------------------------------------------------------------------------


class _FakeMotet:
    tenant_id = "tenant"
    principal_id = "principal"
    project_id = "default"
    task_id = "task-1"
    command_id = "cmd-1"
    conversation_id = "conv-1"
    metadata: Dict[str, Any] = {}
    distributed_context = None

    def __init__(self) -> None:
        self.created: List[Any] = []

    def log_fields(self, **kw: Any) -> Dict[str, Any]:
        return kw

    def do(self, cmd: Any, data: Any = None) -> Dict[str, Any]:
        # Emulate create_artifact returning a stored artifact id.
        self.created.append(data)
        return {"artifact_id": f"art-{len(self.created)}"}


class _Selection:
    adapter_name = "mock"
    provider = "mock"
    source = "test"


def _patch_command_helpers(monkeypatch: pytest.MonkeyPatch, adapter: Any) -> _FakeMotet:
    from motet.core.commands.builtin import model as model_mod
    from motet.core.models.adapters import adapter_registry

    fake = _FakeMotet()
    monkeypatch.setattr(model_mod, "get_motet_context", lambda: fake)
    monkeypatch.setattr(model_mod, "_check_budget_before_inference", lambda *a, **k: None)
    monkeypatch.setattr(model_mod, "_resolve_provider_key", lambda **k: None)
    monkeypatch.setattr(
        model_mod,
        "_select_adapter_and_effective_model_settings",
        lambda **k: (_Selection(), {"model_name": "mock"}, None, None),
    )
    monkeypatch.setattr(model_mod, "_track_inference_cost", lambda result, motet, *a, **k: result)
    monkeypatch.setattr(adapter_registry, "build", lambda *a, **k: adapter)
    return fake


def test_image_generation_command_stores_artifacts(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin import model as model_mod
    from motet.core.commands.command_data_classes import ImageGenerationData

    adapter = MockAdapter(provider="mock", adapter_name="mock")
    fake = _patch_command_helpers(monkeypatch, adapter)

    data = ImageGenerationData(
        prompt="a fox in a forest",
        n=2,
        model_settings={"provider": "mock", "model_name": "mock"},
    )
    result = model_mod.image_generation.__wrapped__(data)

    assert result["image_count"] == 2
    assert len(result["artifact_ids"]) == 2
    assert len(result["media"]) == 2
    assert result["media"][0]["media_type"] == "image"
    assert result["media"][0]["artifact_id"].startswith("art-")
    # Each stored artifact used the GENERATED_IMAGE kind.
    assert all(d.kind == ArtifactKind.GENERATED_IMAGE.value for d in fake.created)


class _NoImageGenAdapter:
    provider = "mock"
    adapter_name = "noimg"

    def capabilities(self, *, model: str) -> CapabilityDescriptor:
        return CapabilityDescriptor(provider="mock", model=model, supports_image_generation=False)

    def generate_images(self, request: ImageGenerationRequest) -> ImageGenerationResponse:  # pragma: no cover
        raise AssertionError("generate_images must not be called when capability gate fails")


def test_image_generation_command_capability_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin import model as model_mod
    from motet.core.commands.command_data_classes import ImageGenerationData

    adapter = _NoImageGenAdapter()
    _patch_command_helpers(monkeypatch, adapter)

    data = ImageGenerationData(
        prompt="a fox",
        model_settings={"provider": "mock", "model_name": "text-only"},
    )
    with pytest.raises(ValueError, match="does not support image generation"):
        model_mod.image_generation.__wrapped__(data)


def test_fetch_image_bytes_uses_portal_http(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin import model as model_mod
    from motet.core.tools.portal_http import PortalResponse

    seen: Dict[str, Any] = {}

    def _fake(method: str, url: str, **_kwargs: Any) -> PortalResponse:
        seen["method"] = method
        seen["url"] = url
        return PortalResponse(
            status_code=200,
            headers={"content-type": "image/png"},
            text="",
            content=b"PNG",
        )

    monkeypatch.setattr(model_mod, "portal_request", _fake)
    payload, ctype = model_mod._fetch_image_bytes(GeneratedImage(url="https://cdn.example/i.png"))
    assert payload == b"PNG"
    assert ctype == "image/png"
    assert seen["method"] == "GET"
    assert seen["url"] == "https://cdn.example/i.png"


class _RecordingMockAdapter(MockAdapter):
    def __init__(self) -> None:
        super().__init__(provider="mock", adapter_name="mock")
        self.requests: List[ImageGenerationRequest] = []

    def generate_images(self, request: ImageGenerationRequest) -> ImageGenerationResponse:
        self.requests.append(request)
        return super().generate_images(request)


def test_image_generation_command_passes_source_images(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin import model as model_mod
    from motet.core.commands.command_data_classes import ImageGenerationData

    adapter = _RecordingMockAdapter()
    fake = _patch_command_helpers(monkeypatch, adapter)

    result = model_mod.image_generation.__wrapped__(
        ImageGenerationData(
            prompt="redraw this photo as a cartoon",
            input_image_artifact_ids=["photo-1"],
            model_settings={"provider": "mock", "model_name": "mock"},
        )
    )

    sent = adapter.requests[0]
    assert [p.artifact_id for p in sent.input_images or []] == ["photo-1"]
    # The person's identity rides along so the adapter can read the source image.
    assert sent.request_context is not None and sent.request_context.principal_id == "principal"
    assert result["edited_from"] == ["photo-1"]
    assert fake.created[0].metadata["source_artifact_ids"] == ["photo-1"]


def test_image_generation_command_without_sources_is_text_to_image(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin import model as model_mod
    from motet.core.commands.command_data_classes import ImageGenerationData

    adapter = _RecordingMockAdapter()
    fake = _patch_command_helpers(monkeypatch, adapter)

    result = model_mod.image_generation.__wrapped__(
        ImageGenerationData(prompt="a fox", model_settings={"provider": "mock", "model_name": "mock"})
    )

    assert adapter.requests[0].input_images is None
    assert result["edited_from"] == []
    assert fake.created[0].metadata["source_artifact_ids"] is None


def test_a_request_that_names_no_quality_is_drawn_at_medium(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin import model as model_mod
    from motet.core.commands.command_data_classes import ImageGenerationData

    adapter = _RecordingMockAdapter()
    _patch_command_helpers(monkeypatch, adapter)
    settings = {"provider": "mock", "model_name": "mock"}

    model_mod.image_generation.__wrapped__(ImageGenerationData(prompt="a fox", model_settings=settings))
    model_mod.image_generation.__wrapped__(
        ImageGenerationData(prompt="a fox", quality="low", complexity="low", model_settings=settings)
    )

    assert adapter.requests[0].quality == "medium"
    assert adapter.requests[0].complexity is None
    assert (adapter.requests[1].quality, adapter.requests[1].complexity) == ("low", "low")


def test_openai_sends_complexity_in_the_body_only_when_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SDK's images methods take no complexity argument, so it rides in the request body."""
    adapter = OpenAIResponsesAdapter(provider="openai", adapter_name="responses", credentials={"api_key": "x"})
    fake = _FakeOpenAIClient()
    monkeypatch.setattr(adapter, "_client", lambda: fake)
    settings = {"model_name": "gpt-image-2.6-flare"}

    adapter.generate_images(ImageGenerationRequest(prompt="a fox", quality="medium", model_settings=settings))
    assert fake.images.captured["quality"] == "medium"
    assert "extra_body" not in fake.images.captured

    adapter.generate_images(ImageGenerationRequest(prompt="a fox", complexity="low", model_settings=settings))
    assert fake.images.captured["extra_body"] == {"complexity": "low"}


# ------------------------------------------------------------------------------------------------
# core.image_generation tool
# ------------------------------------------------------------------------------------------------


def test_tool_passes_source_images_to_the_command(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.tools.builtin import image_generation as tool_mod

    seen: Dict[str, Any] = {}

    class _ToolMotet:
        def do(self, cmd: Any, data: Any = None) -> Dict[str, Any]:
            seen["data"] = data
            return {"image_count": 1, "artifact_ids": ["art-1"], "media": [], "edited_from": ["photo-1"],
                    "provider": "openai", "model_name": "gpt-image-2"}

    monkeypatch.setattr(tool_mod, "get_motet_context_optional", lambda: _ToolMotet())

    result = tool_mod.run({"prompt": "make it a cartoon", "source_image_artifact_ids": ["photo-1"]})

    assert seen["data"].input_image_artifact_ids == ["photo-1"]
    assert result["edited_from"] == ["photo-1"]
    assert tool_mod._format_observation(result) == (
        "image_generation(status=ok, images=1, model=gpt-image-2, edited_from=1)"
    )


def test_tool_without_sources_sends_none(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.tools.builtin import image_generation as tool_mod

    seen: Dict[str, Any] = {}

    class _ToolMotet:
        def do(self, cmd: Any, data: Any = None) -> Dict[str, Any]:
            seen["data"] = data
            return {"image_count": 1, "artifact_ids": ["art-1"], "media": []}

    monkeypatch.setattr(tool_mod, "get_motet_context_optional", lambda: _ToolMotet())
    tool_mod.run({"prompt": "a fox", "source_image_artifact_ids": []})

    assert seen["data"].input_image_artifact_ids is None


def test_tool_caps_source_images_at_four() -> None:
    from pydantic import ValidationError

    from motet.core.tools.builtin.image_generation import ImageGenerationParams

    with pytest.raises(ValidationError):
        ImageGenerationParams(prompt="x", source_image_artifact_ids=["a", "b", "c", "d", "e"])
