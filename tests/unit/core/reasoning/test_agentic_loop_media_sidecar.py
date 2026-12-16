"""
Motet - Agentic Loop Media Sidecar Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    The one media sidecar builder (``loop_skills.build_media_sidecar``):
    a step's staged images become MediaParts on one synthetic user message,
    each call's images under a heading naming the file and the call, with
    correlation metadata; a model without vision gets only a note that they
    were not shown; stale images are evicted while the text stays. A step
    that reads several images writes all its tool results first and the
    one image message after them, so the provider-boundary sanitizer keeps
    the step (dev-ovh 2026-10-28: an image message between results dropped
    the step and the reviewers read the same slides again). Also attachment
    detection and required-tool pinning.

Dependencies:
    - motet.core.reasoning.react.loop_skills helpers
    - motet.core.reasoning.react.loop_execution: execute_tools_and_append_results, the step images helpers
    - motet.core.models.adapters.providers.message_history_sanitizer: sanitize_orphan_tool_call_messages
    - motet.core.reasoning.react.loop_discovery helpers
    - motet.core.types Message/TextPart/MediaPart canonical parts

Usage:
    pytest tests/unit/core/reasoning/test_agentic_loop_media_sidecar.py
"""

from __future__ import annotations

from motet.core.reasoning.react.loop_discovery import (
    ensure_tool_filter_required_tools,
)
from motet.core.reasoning.react.loop_skills import (
    _MEDIA_SIDECAR_KIND,
    StepImages,
    build_media_sidecar,
    conversation_has_attachments,
    evict_stale_media_sidecars,
)
from motet.core.tools.observation_media import media_part_dict
from motet.core.types import MediaPart, TextPart

FRAMES = [media_part_dict("kf-0", "image/jpeg"), media_part_dict("kf-1", "image/jpeg")]


def test_a_sidecar_carries_the_images_and_correlation_metadata() -> None:
    call = StepImages(tool_call_id="call-7", tool_name="core.artifact_view", media=FRAMES, source_artifact_id="video-1")

    sidecar = build_media_sidecar([call], current_iteration=3)

    assert sidecar is not None and sidecar.role == "user"
    assert sidecar.metadata == {"content_kind": _MEDIA_SIDECAR_KIND, "tool_call_ids": ["call-7"],
                                "artifact_ids": ["kf-0", "kf-1"], "iteration": 3}
    assert [p.artifact_id for p in sidecar.content_parts if isinstance(p, MediaPart)] == ["kf-0", "kf-1"]
    intro, heading = [p.text for p in sidecar.content_parts if isinstance(p, TextPart)]
    assert "not a new user message" in intro
    assert "call-7" in heading and "video-1" in heading


def test_a_step_with_several_calls_is_one_message_each_image_under_its_heading() -> None:
    calls = [
        StepImages(tool_call_id=f"c{i}", tool_name="core.skill_file_read", label=f"/scratch/skills/pptx/slide-0{i}.jpg",
                   media=[media_part_dict(f"img-{i}", "image/jpeg")])
        for i in (5, 6, 7)
    ]

    sidecar = build_media_sidecar(calls, current_iteration=2)

    assert sidecar is not None and sidecar.metadata["tool_call_ids"] == ["c5", "c6", "c7"]
    order = [(type(p).__name__, p.text if isinstance(p, TextPart) else p.artifact_id) for p in sidecar.content_parts]
    assert [kind for kind, _v in order] == ["TextPart", "TextPart", "MediaPart", "TextPart", "MediaPart",
                                            "TextPart", "MediaPart"]
    for i, n in enumerate((5, 6, 7)):
        heading, image = order[1 + 2 * i][1], order[2 + 2 * i][1]
        assert heading.startswith(f"/scratch/skills/pptx/slide-0{n}.jpg") and f"c{n}" in heading
        assert image == f"img-{n}"


def test_a_model_without_vision_is_told_the_images_were_not_shown() -> None:
    call = StepImages(tool_call_id="call-9", tool_name="core.skill_file_read", label="/scratch/a.png",
                      media=[media_part_dict("img-1", "image/png")])

    sidecar = build_media_sidecar([call], current_iteration=1, visible=False)

    assert sidecar is not None
    assert not any(isinstance(p, MediaPart) for p in sidecar.content_parts)
    assert "cannot see images" in sidecar.content and "/scratch/a.png" in sidecar.content
    assert "core.skill_file_read" in sidecar.content
    assert sidecar.metadata["content_kind"] == _MEDIA_SIDECAR_KIND


def test_no_sidecar_without_an_artifact_id() -> None:
    assert build_media_sidecar([], current_iteration=1) is None
    no_ids = StepImages(tool_call_id="call-1", tool_name="t", media=[{"mime_type": "image/jpeg"}])
    assert build_media_sidecar([no_ids], current_iteration=1) is None


def test_evict_stale_sidecars_drops_images_keeps_breadcrumb() -> None:
    sidecar = build_media_sidecar([StepImages(tool_call_id="call-2", tool_name="t", media=FRAMES[:1])],
                                  current_iteration=1)
    assert sidecar is not None
    history = [sidecar]

    # Within max age: untouched.
    evict_stale_media_sidecars(history, current_iteration=2)
    assert any(isinstance(p, MediaPart) for p in sidecar.content_parts)

    # Beyond max age: images evicted, text breadcrumbs retained.
    evict_stale_media_sidecars(history, current_iteration=3)
    assert not any(isinstance(p, MediaPart) for p in sidecar.content_parts)
    assert any(isinstance(p, TextPart) for p in sidecar.content_parts)


def test_conversation_has_attachments_checks_latest_user_message() -> None:
    history_with = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi", "attachments": [{"artifact_id": "a1"}]},
        {"role": "assistant", "content": "hello"},
    ]
    history_without = [
        {"role": "user", "content": "hi", "attachments": [{"artifact_id": "a1"}]},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "thanks"},
    ]

    assert conversation_has_attachments(history_with) is True
    # Only the latest user message counts.
    assert conversation_has_attachments(history_without) is False
    assert conversation_has_attachments([]) is False


def test_ensure_tool_filter_required_tools_appends_without_duplicates() -> None:
    metadata = {"required_tools": ["core.search_artifacts"], "other": "x"}

    out = ensure_tool_filter_required_tools(metadata, ["core.artifact_read", "core.search_artifacts"])

    assert out["required_tools"] == ["core.search_artifacts", "core.artifact_read"]
    assert out["other"] == "x"
    # Original metadata is not mutated.
    assert metadata["required_tools"] == ["core.search_artifacts"]


def test_the_loop_attaches_images_or_the_note_by_the_models_vision(monkeypatch) -> None:
    from types import SimpleNamespace

    from motet.core.reasoning.react import loop_execution
    from motet.core.reasoning.react.agentic_loop_data import AgenticLoopData
    from motet.core.tools.protocol import ok

    viewed = ok({"path": "/scratch/slide-1.png"}, staged_media=[media_part_dict("img-1", "image/png")])
    monkeypatch.setattr(loop_execution, "_get_presentation_for_tool", lambda motet, name: {})
    for vision, has_image in ((True, True), (False, False)):
        data = AgenticLoopData(input="x", conversation_history=[])
        monkeypatch.setattr(loop_execution, "_model_supports_vision", lambda d, v=vision: v)
        images = loop_execution._step_images(SimpleNamespace(), {"tool_call_id": "c1"}, "core.code_file_read", viewed,
                                             target_name="core.code_file_read")
        assert images is not None and images.label == "/scratch/slide-1.png"
        held = [images]
        loop_execution._append_step_images(data, held, current_iteration=1)
        [sidecar] = data.conversation_history
        assert held == []
        assert any(isinstance(p, MediaPart) for p in sidecar.content_parts) is has_image
        assert ("cannot see images" in sidecar.content) is not has_image


def _run_step(monkeypatch, calls, results):
    """Run one loop step whose tools answer ``results`` (in call order); returns the loop data."""
    from unittest.mock import MagicMock, patch

    from motet.core.reasoning.react import loop_execution
    from motet.core.reasoning.react.agentic_loop_data import AgenticLoopData
    from motet.core.reasoning.react.loop_results import empty_usage_accumulator
    from motet.core.types import Message

    monkeypatch.setattr(loop_execution, "_get_presentation_for_tool", lambda motet, name: {})
    monkeypatch.setattr(loop_execution, "_model_supports_vision", lambda d: True)
    data = AgenticLoopData(query="review the slides", conversation_history=[
        Message(role="user", content="review the slides"),
        Message(role="assistant", content="", tool_calls_canonical=[
            {"call_id": c["tool_call_id"], "tool_name": c["tool_name"], "arguments_json": "{}"} for c in calls
        ]),
    ])
    motet = MagicMock()
    motet.metadata = {}
    motet.join.return_value = [{"result": r, "tool_outcome": {"status": "success"}} for r in results]
    with patch("motet.core.reasoning.react.loop_execution.emit_reasoning_event"):
        loop_execution.execute_tools_and_append_results(
            calls, [], data, motet, current_iteration=1, iterations_used=1,
            accumulated_usage=empty_usage_accumulator(),
            timings={"embedding_ms": 0.0, "llm_ms": 0.0, "tool_execution_ms": 0.0},
        )
    return data


def _image_read(n: int) -> dict:
    from motet.core.tools.protocol import ok

    path = f"/scratch/skills/pptx/slide-0{n}.jpg"
    return ok({"path": path, "bytes": 1000, "content_type": "image/jpeg", "artifact_id": f"img-{n}",
               "text": f"[{path}: image/jpeg, 1000 bytes; the image arrives on your next step]"},
              staged_media=[media_part_dict(f"img-{n}", "image/jpeg")])


def test_a_step_that_reads_several_images_keeps_its_calls_and_results(monkeypatch) -> None:
    """dev-ovh 2026-10-28, task fdeca45a: a sidecar per result split the step and the sanitizer dropped it."""
    from motet.core.models.adapters.providers.message_history_sanitizer import sanitize_orphan_tool_call_messages

    calls = [{"tool_call_id": f"c{n}", "tool_name": "core.skill_file_read", "parameters": {"path": f"slide-0{n}.jpg"},
              "signature": f"read-{n}"} for n in (5, 6, 7)]
    data = _run_step(monkeypatch, calls, [_image_read(n) for n in (5, 6, 7)])

    assert [m.role for m in data.conversation_history] == ["user", "assistant", "tool", "tool", "tool", "user"]
    sidecar = data.conversation_history[-1]
    assert sidecar.metadata["tool_call_ids"] == ["c5", "c6", "c7"]
    headings = [p.text for p in sidecar.content_parts if isinstance(p, TextPart)][1:]
    assert [h.split(":")[0] for h in headings] == [f"/scratch/skills/pptx/slide-0{n}.jpg" for n in (5, 6, 7)]

    kept, stats = sanitize_orphan_tool_call_messages(data.conversation_history)
    assert stats == {"removed_assistant_calls": 0, "removed_tool_messages": 0}
    assert [m.role for m in kept] == ["user", "assistant", "tool", "tool", "tool", "user"]


def test_images_follow_every_result_of_a_mixed_step(monkeypatch) -> None:
    from motet.core.tools.protocol import ok

    calls = [
        {"tool_call_id": "c5", "tool_name": "core.skill_file_read", "parameters": {}, "signature": "read-5"},
        {"tool_call_id": "c_sh", "tool_name": "core.skill_shell", "parameters": {}, "signature": "shell"},
        {"tool_call_id": "c6", "tool_name": "core.skill_file_read", "parameters": {}, "signature": "read-6"},
    ]
    data = _run_step(monkeypatch, calls, [_image_read(5), ok({"stdout": "rendered"}), _image_read(6)])

    roles = [m.role for m in data.conversation_history]
    assert roles == ["user", "assistant", "tool", "tool", "tool", "user"]
    assert data.conversation_history[-1].metadata["tool_call_ids"] == ["c5", "c6"]


def test_a_step_without_images_adds_no_message(monkeypatch) -> None:
    from motet.core.tools.protocol import ok

    calls = [{"tool_call_id": "c_sh", "tool_name": "core.skill_shell", "parameters": {}, "signature": "shell"}]
    data = _run_step(monkeypatch, calls, [ok({"stdout": "done"})])

    assert [m.role for m in data.conversation_history] == ["user", "assistant", "tool"]
