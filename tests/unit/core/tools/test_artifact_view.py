"""
Motet - Artifact View Tool Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    Unit tests for the ADR-0120 core.artifact_view built-in tool: default
    poster + keyframe staging, timestamp/index selection, max_frames capping,
    not_found / not_ready statuses, and another person's image shared with
    the project staged like the person's own (a private one stays not found).

Dependencies:
    - types.SimpleNamespace for lightweight artifact store stubs
    - motet.core.tools.builtin.artifact_view for tool behavior

Usage:
    pytest tests/unit/core/tools/test_artifact_view.py
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List, Optional

from motet.core.artifacts import ArtifactKind
from motet.core.tools.builtin import artifact_view as artifact_view_module


class _ArtifactMeta:
    def __init__(
        self,
        *,
        artifact_id: str,
        kind: str,
        source_artifact_id: Optional[str] = None,
        content_type: str = "image/jpeg",
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        self.id = artifact_id
        self.kind = kind
        self.source_artifact_id = source_artifact_id
        self.content_type = content_type
        self.metadata = metadata or {}


class _ArtifactStoreStub:
    def __init__(self, *, with_poster: bool = True, keyframe_timestamps: Optional[List[int]] = None) -> None:
        self._meta: dict[str, _ArtifactMeta] = {
            "video-1": _ArtifactMeta(
                artifact_id="video-1",
                kind=ArtifactKind.USER_UPLOAD.value,
                content_type="video/quicktime",
            )
        }
        if with_poster:
            self._meta["poster-1"] = _ArtifactMeta(
                artifact_id="poster-1",
                kind=ArtifactKind.DERIVED_VIDEO_POSTER.value,
                source_artifact_id="video-1",
            )
        for index, t_ms in enumerate(keyframe_timestamps or []):
            frame_id = f"kf-{index}"
            self._meta[frame_id] = _ArtifactMeta(
                artifact_id=frame_id,
                kind=ArtifactKind.DERIVED_VIDEO_KEYFRAME.value,
                source_artifact_id="video-1",
                metadata={"timestamp_ms": t_ms, "index": index},
            )

    def get_metadata(self, artifact_id: str) -> Optional[_ArtifactMeta]:
        return self._meta.get(artifact_id)

    def find_derived(self, *, source_artifact_id: str, kind: Any) -> Optional[_ArtifactMeta]:
        for meta in self._meta.values():
            if meta.source_artifact_id == source_artifact_id and meta.kind == kind.value:
                return meta
        return None

    def list(self, *, source_artifact_id: str, kind: Any, limit: int = 64) -> List[_ArtifactMeta]:
        matches = [
            meta
            for meta in self._meta.values()
            if meta.source_artifact_id == source_artifact_id and meta.kind == kind.value
        ]
        return matches[:limit]


def _patch_context(monkeypatch: Any, store: _ArtifactStoreStub) -> None:
    motet = SimpleNamespace(artifact_store=store)
    monkeypatch.setattr(artifact_view_module, "get_motet_context_optional", lambda: motet)


def test_artifact_view_stages_poster_and_keyframes_by_default(monkeypatch: Any) -> None:
    store = _ArtifactStoreStub(keyframe_timestamps=[1000, 3000, 5000])
    _patch_context(monkeypatch, store)

    result = artifact_view_module.run({"artifact_id": "video-1"})

    assert result["status"] == "ok"
    assert [item["artifact_id"] for item in result["staged_media"]] == ["poster-1", "kf-0", "kf-1", "kf-2"]
    assert all(item == {"type": "media", "media_type": "image", "mime_type": "image/jpeg",
                        "artifact_id": item["artifact_id"]} for item in result["staged_media"])
    assert result["timestamps_ms"] == ["0", "1000", "3000", "5000"]


def test_artifact_view_max_frames_caps_keyframes(monkeypatch: Any) -> None:
    store = _ArtifactStoreStub(keyframe_timestamps=[0, 1000, 2000, 3000, 4000])
    _patch_context(monkeypatch, store)

    result = artifact_view_module.run({"artifact_id": "video-1", "max_frames": 2})

    # The poster, then max_frames keyframes.
    assert [item["artifact_id"] for item in result["staged_media"]] == ["poster-1", "kf-0", "kf-1"]
    assert result["timestamps_ms"][1:] == ["0", "1000"]


def test_artifact_view_timestamp_selects_nearest_frame_without_poster(monkeypatch: Any) -> None:
    store = _ArtifactStoreStub(keyframe_timestamps=[1000, 3000, 5000])
    _patch_context(monkeypatch, store)

    result = artifact_view_module.run({"artifact_id": "video-1", "timestamp_ms": 2800})

    assert result["status"] == "ok"
    assert [item["artifact_id"] for item in result["staged_media"]] == ["kf-1"]
    assert result["timestamps_ms"] == ["3000"]


def test_artifact_view_keyframe_index_clamps_to_range(monkeypatch: Any) -> None:
    store = _ArtifactStoreStub(keyframe_timestamps=[1000, 3000])
    _patch_context(monkeypatch, store)

    result = artifact_view_module.run({"artifact_id": "video-1", "keyframe_index": 7})

    assert result["status"] == "ok"
    assert len(result["staged_media"]) == 1
    assert result["timestamps_ms"] == ["3000"]


def test_artifact_view_not_found_for_unknown_artifact(monkeypatch: Any) -> None:
    store = _ArtifactStoreStub()
    _patch_context(monkeypatch, store)

    result = artifact_view_module.run({"artifact_id": "missing-video"})

    assert result["status"] == "not_found"


def test_artifact_view_not_ready_when_no_frames_derived(monkeypatch: Any) -> None:
    store = _ArtifactStoreStub(with_poster=False, keyframe_timestamps=[])
    _patch_context(monkeypatch, store)

    result = artifact_view_module.run({"artifact_id": "video-1"})

    assert result["status"] == "not_ready"


def test_artifact_view_stages_an_image_artifact_as_it_is(monkeypatch: Any) -> None:
    store = _ArtifactStoreStub()
    store._meta["slide-grid"] = _ArtifactMeta(artifact_id="slide-grid", kind="tool_artifact", content_type="image/png")
    _patch_context(monkeypatch, store)

    result = artifact_view_module.run({"artifact_id": "slide-grid"})

    assert result["status"] == "ok"
    assert result["staged_media"] == [
        {"type": "media", "media_type": "image", "mime_type": "image/png", "artifact_id": "slide-grid"}]
    assert "timestamps_ms" not in result


def test_artifact_view_answers_unsupported_for_a_document(monkeypatch: Any) -> None:
    store = _ArtifactStoreStub()
    store._meta["deck"] = _ArtifactMeta(artifact_id="deck", kind="tool_artifact", content_type="application/pdf")
    _patch_context(monkeypatch, store)

    result = artifact_view_module.run({"artifact_id": "deck"})

    assert result["status"] == "unsupported" and "core.artifact_read" in result["message"]
    assert "staged_media" not in result


def test_another_persons_image_shared_with_the_project_is_staged(monkeypatch: Any) -> None:
    shared_image = _ArtifactMeta(artifact_id="chart-1", kind=ArtifactKind.GENERATED_IMAGE.value,
                                 content_type="image/png")
    project = SimpleNamespace(get_metadata=lambda aid: shared_image if aid == "chart-1" else None)
    motet = SimpleNamespace(artifact_store=SimpleNamespace(get_metadata=lambda _aid: None))
    monkeypatch.setattr(artifact_view_module, "get_motet_context_optional", lambda: motet)
    monkeypatch.setattr(artifact_view_module, "project_file_store",
                        lambda _motet, aid: project if aid == "chart-1" else None)

    result = artifact_view_module.run({"artifact_id": "chart-1"})

    assert result["status"] == "ok" and result["staged_media"][0]["artifact_id"] == "chart-1"
    assert artifact_view_module.run({"artifact_id": "private-1"})["status"] == "not_found"
