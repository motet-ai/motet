"""
Motet - Artifact Read Tool Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    Unit tests for the core.artifact_read built-in tool: derived-text
    resolution, a stored tool result read from its own payload as the loop
    rendered it, and reads by page and by section.

Dependencies:
    - types.SimpleNamespace for lightweight artifact store stubs
    - motet.core.tools.builtin.artifact_read for tool behavior

Usage:
    pytest tests/unit/core/tools/test_artifact_read.py
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Optional

from motet.core.artifacts import ArtifactKind
from motet.core.tools.builtin import artifact_read as artifact_read_module


class _ArtifactMeta:
    def __init__(
        self,
        *,
        artifact_id: str,
        kind: str,
        source_artifact_id: Optional[str] = None,
        content_type: str = "text/plain",
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        self.id = artifact_id
        self.kind = kind
        self.source_artifact_id = source_artifact_id
        self.content_type = content_type
        self.metadata = metadata or {}


class _ArtifactStoreStub:
    def __init__(self) -> None:
        self._meta: dict[str, _ArtifactMeta] = {
            "source-1": _ArtifactMeta(
                artifact_id="source-1",
                kind=ArtifactKind.USER_UPLOAD.value,
                content_type="application/pdf",
                metadata={"filename": "notes.pdf"},
            ),
            "derived-1": _ArtifactMeta(
                artifact_id="derived-1",
                kind=ArtifactKind.DERIVED_TEXT.value,
                source_artifact_id="source-1",
            ),
        }
        self._payloads: dict[str, Any] = {
            "derived-1": "alpha beta gamma",
        }

    def get_metadata(self, artifact_id: str) -> Optional[_ArtifactMeta]:
        return self._meta.get(artifact_id)

    def find_derived(self, *, source_artifact_id: str, kind: Any) -> Optional[_ArtifactMeta]:
        for meta in self._meta.values():
            if meta.source_artifact_id == source_artifact_id and meta.kind == kind.value:
                return meta
        return None

    def get(self, artifact_id: str) -> Any:
        return self._payloads.get(artifact_id)


def test_artifact_read_resolves_source_to_derived_text(monkeypatch: Any) -> None:
    store = _ArtifactStoreStub()
    motet = SimpleNamespace(artifact_store=store)
    monkeypatch.setattr(artifact_read_module, "get_motet_context_optional", lambda: motet)

    result = artifact_read_module.run({"artifact_id": "source-1"})

    assert result["status"] == "ok"
    assert result["source_artifact_id"] == "source-1"
    assert result["derived_artifact_id"] == "derived-1"
    assert "alpha beta gamma" in result["text"]
    assert "read_source" not in result


def test_artifact_read_windowed_read(monkeypatch: Any) -> None:
    store = _ArtifactStoreStub()
    motet = SimpleNamespace(artifact_store=store)
    monkeypatch.setattr(artifact_read_module, "get_motet_context_optional", lambda: motet)

    result = artifact_read_module.run(
        {"artifact_id": "derived-1", "offset_chars": 6, "max_chars": 4}
    )

    assert result["status"] == "ok"
    assert result["offset_chars"] == 6
    assert result["returned_chars"] == 4 and result["next_offset_chars"] == 10
    assert result["text"].splitlines()[0] == "beta"


def test_artifact_read_returns_not_ready_when_derivation_missing(monkeypatch: Any) -> None:
    store = _ArtifactStoreStub()
    store._meta["video-1"] = _ArtifactMeta(
        artifact_id="video-1",
        kind=ArtifactKind.USER_UPLOAD.value,
        content_type="video/mp4",
    )
    motet = SimpleNamespace(artifact_store=store)
    monkeypatch.setattr(artifact_read_module, "get_motet_context_optional", lambda: motet)

    result = artifact_read_module.run({"artifact_id": "video-1"})

    assert result["status"] == "not_ready"
    assert result["source_artifact_id"] == "video-1"


def test_artifact_read_falls_back_to_raw_tool_artifact_payload(monkeypatch: Any) -> None:
    """Oversized tool offloads skip derivation; artifact_read must return raw JSON."""
    store = _ArtifactStoreStub()
    raw = b'{"content":[{"type":"text","text":"CNN homepage headlines..."}]}'
    store._meta["tool-1"] = _ArtifactMeta(
        artifact_id="tool-1",
        kind=ArtifactKind.TOOL_ARTIFACT.value,
        content_type="application/json",
        metadata={"filename": "mcp_playwright_browser_snapshot.json", "tool_name": "mcp.playwright.browser_snapshot"},
    )
    store._payloads["tool-1"] = raw
    motet = SimpleNamespace(artifact_store=store)
    monkeypatch.setattr(artifact_read_module, "get_motet_context_optional", lambda: motet)

    result = artifact_read_module.run({"artifact_id": "tool-1"})

    assert result["status"] == "ok"
    assert result["read_source"] == "raw_payload"
    assert result["derived_artifact_id"] is None
    assert result["source_artifact_id"] == "tool-1"
    assert "CNN homepage headlines" in result["text"]


def test_a_stored_tool_result_reads_as_the_loop_showed_it(monkeypatch: Any) -> None:
    """Its JSON is rendered as the observation was, even when a derived text exists, so offsets line up."""
    import json

    from motet.core.tools.result_formatting import extract_text_from_mcp_result

    store = _ArtifactStoreStub()
    page = "".join(f"line {n}\n" for n in range(1000))
    stored = {"status": 200, "headers": {"server": "x"}, "text": page}
    store._meta["tool-3"] = _ArtifactMeta(artifact_id="tool-3", kind=ArtifactKind.TOOL_ARTIFACT.value,
                                          content_type="application/json", metadata={"stored_as": "tool_result"})
    store._meta["tool-3-text"] = _ArtifactMeta(artifact_id="tool-3-text", kind=ArtifactKind.DERIVED_TEXT.value,
                                               source_artifact_id="tool-3")
    store._payloads["tool-3"] = json.dumps(stored).encode()
    store._payloads["tool-3-text"] = "status: 200\nheaders: ...\n" + page
    monkeypatch.setattr(artifact_read_module, "get_motet_context_optional", lambda: SimpleNamespace(artifact_store=store))

    result = artifact_read_module.run({"artifact_id": "tool-3", "offset_chars": 4000, "max_chars": 100})

    assert extract_text_from_mcp_result(stored) == page
    assert result["text"].startswith(page[4000:4100])
    assert result["read_source"] == "raw_payload"


def test_a_file_a_tool_wrote_reads_as_written_not_as_a_tool_result(monkeypatch: Any) -> None:
    """Only the copy core.tool_execution stored is rendered as an observation; other tool artifacts are files."""
    store = _ArtifactStoreStub()
    written = b'{"result": "ok", "rows": [{"a": 1}, {"a": 2}]}'
    cleared = b'{"text": "the page", "status": 200}\nsecond line of the cleared output'
    store._meta["file-1"] = _ArtifactMeta(artifact_id="file-1", kind=ArtifactKind.TOOL_ARTIFACT.value,
                                          content_type="application/json", metadata={"path": "outputs/rows.json"})
    store._meta["cleared-1"] = _ArtifactMeta(artifact_id="cleared-1", kind=ArtifactKind.TOOL_ARTIFACT.value,
                                             content_type="text/plain", metadata={"saved_when": "cleared"})
    store._payloads["file-1"] = written
    store._payloads["cleared-1"] = cleared
    monkeypatch.setattr(artifact_read_module, "get_motet_context_optional", lambda: SimpleNamespace(artifact_store=store))

    assert artifact_read_module.run({"artifact_id": "file-1"})["text"] == written.decode()
    assert artifact_read_module.run({"artifact_id": "cleared-1"})["text"] == cleared.decode()


def test_artifact_read_raw_fallback_supports_windowing(monkeypatch: Any) -> None:
    store = _ArtifactStoreStub()
    store._meta["tool-2"] = _ArtifactMeta(
        artifact_id="tool-2",
        kind=ArtifactKind.TOOL_ARTIFACT.value,
        content_type="application/json",
    )
    store._payloads["tool-2"] = b"abcdefghij"
    motet = SimpleNamespace(artifact_store=store)
    monkeypatch.setattr(artifact_read_module, "get_motet_context_optional", lambda: motet)

    result = artifact_read_module.run(
        {"artifact_id": "tool-2", "offset_chars": 2, "max_chars": 4}
    )

    assert result["status"] == "ok"
    assert result["read_source"] == "raw_payload"
    assert result["text"].splitlines()[0] == "cdef"
    assert result["truncated"] is True


def test_artifact_read_observation_includes_text() -> None:
    text = "# Amazon RDS pricing\n\nOn-demand db.t3.medium is $0.072/hr."
    observation = artifact_read_module._format_observation(
        {
            "status": "ok",
            "text": text,
            "returned_chars": len(text),
            "total_chars": len(text),
        }
    )
    assert "On-demand db.t3.medium" in observation
    assert "artifact_read(status=" not in observation


def test_artifact_read_text_ends_with_the_next_window(monkeypatch: Any) -> None:
    """The loop shows the model ``text``: the window, then where the next one starts."""
    store = _ArtifactStoreStub()
    motet = SimpleNamespace(artifact_store=store)
    monkeypatch.setattr(artifact_read_module, "get_motet_context_optional", lambda: motet)

    result = artifact_read_module.run({"artifact_id": "derived-1", "offset_chars": 6, "max_chars": 4})

    assert result["text"] == (
        "beta\n[artifact_read window: chars 6-10 of 16; continue with offset_chars=10]"
    )
    assert artifact_read_module._format_observation(result) == result["text"]


def test_artifact_read_observation_has_no_footer_when_complete() -> None:
    observation = artifact_read_module._format_observation(
        {
            "status": "ok",
            "text": "alpha",
            "offset_chars": 0,
            "returned_chars": 5,
            "total_chars": 5,
            "truncated": False,
        }
    )
    assert observation == "alpha"


def test_artifact_read_schema_states_the_cap() -> None:
    props = artifact_read_module.ArtifactReadParams.model_json_schema()["properties"]
    max_chars = props["max_chars"]
    assert str(artifact_read_module.WINDOW_MAX_CHARS) in max_chars["description"]
    assert str(artifact_read_module._DEFAULT_MAX_CHARS) in max_chars["description"]
    assert any(
        option.get("maximum") == artifact_read_module.WINDOW_MAX_CHARS
        for option in max_chars.get("anyOf", [max_chars])
    )
    assert "total_chars" in props["offset_chars"]["description"]


def test_the_loop_shows_the_model_the_footer(monkeypatch: Any) -> None:
    """Through the loop's own extraction and clip, not the registry formatter."""
    from motet.core.reasoning.react.loop_observations import (
        clip_observation,
        extract_text_from_mcp_result,
        observation_clip_from_presentation,
        observation_limit_from_presentation,
    )
    from motet.core.tools.registry import ToolRegistry

    store = _ArtifactStoreStub()
    motet = SimpleNamespace(artifact_store=store)
    monkeypatch.setattr(artifact_read_module, "get_motet_context_optional", lambda: motet)
    registry = ToolRegistry()
    artifact_read_module.register(registry)
    presentation = registry.get("core.artifact_read").presentation

    raw_result = artifact_read_module.run({"artifact_id": "derived-1", "max_chars": 5})
    seen = clip_observation(
        extract_text_from_mcp_result(raw_result),
        limit=observation_limit_from_presentation(presentation),
        observation_clip=observation_clip_from_presentation(presentation),
    )
    assert seen == "alpha\n[artifact_read window: chars 0-5 of 16; continue with offset_chars=5]"


_PAGED = "\n".join(
    f"--- Page {n} ({'OCR' if n == 2 else 'Text Layer'}) ---\nPage {n} says clause {n}.\n" for n in range(1, 6)
)


def _paged_motet(monkeypatch: Any) -> Any:
    store = _ArtifactStoreStub()
    store._payloads["derived-1"] = _PAGED
    motet = SimpleNamespace(artifact_store=store, tenant_id="acme", project_id="default", principal_id="ada",
                            conversation_id="c1")
    monkeypatch.setattr(artifact_read_module, "get_motet_context_optional", lambda: motet)
    return motet


def test_a_page_read_returns_whole_pages_with_their_labels(monkeypatch: Any) -> None:
    _paged_motet(monkeypatch)

    result = artifact_read_module.run({"artifact_id": "source-1", "page": 2, "page_count": 2})

    assert result["status"] == "ok" and result["selection"] == "pages 2-3 of 5" and result["page"] == 2
    assert result["text"].startswith("[notes.pdf, pages 2-3 of 5]")
    assert "--- Page 2 (OCR) ---" in result["text"] and "clause 3" in result["text"]
    assert "clause 1" not in result["text"] and "clause 4" not in result["text"]


def test_a_page_past_the_end_says_which_pages_there_are(monkeypatch: Any) -> None:
    _paged_motet(monkeypatch)

    result = artifact_read_module.run({"artifact_id": "source-1", "page": 9})

    assert result["status"] == "not_found" and "pages 1 to 5" in result["message"]


def test_a_file_without_pages_points_to_sections_or_offsets(monkeypatch: Any) -> None:
    store = _ArtifactStoreStub()
    monkeypatch.setattr(artifact_read_module, "get_motet_context_optional", lambda: SimpleNamespace(artifact_store=store))

    result = artifact_read_module.run({"artifact_id": "source-1", "page": 1})

    assert result["status"] == "not_found" and "no pages" in result["message"]


def _chunk(index: int, path: list[str], text: str) -> Any:
    return SimpleNamespace(chunk_index=index, content_text=text, coordinates=SimpleNamespace(heading_path=path))


class _ChunkRepo:
    def __init__(self, chunks: list[Any]) -> None:
        self.chunks, self.kwargs = chunks, {}

    def list_scoped_chunks(self, **kwargs: Any) -> list[Any]:
        self.kwargs = kwargs
        return list(reversed(self.chunks))


def test_a_section_read_joins_its_chunks_in_order_without_the_overlap(monkeypatch: Any) -> None:
    motet = _paged_motet(monkeypatch)
    repo = _ChunkRepo([
        _chunk(0, ["Payment"], "Invoices are due in 30 days."),
        _chunk(1, ["Termination", "Notice"], "Either party may end this agreement with ninety days"),
        _chunk(2, ["Termination", "Notice"], "with ninety days of written notice to the other."),
        _chunk(3, ["Liability"], "Liability is capped."),
    ])
    monkeypatch.setattr("motet.core.rag.ArtifactChunkRepository", lambda: repo)

    result = artifact_read_module.run({"artifact_id": "source-1", "section": "termination"})

    assert result["status"] == "ok" and result["selection"] == "section termination"
    assert result["section"] == "termination" and "page" not in result
    assert ("[Termination > Notice]\nEither party may end this agreement with ninety days of written notice "
            "to the other.") in result["text"]
    assert "Invoices" not in result["text"] and "capped" not in result["text"]
    assert repo.kwargs["scope"].value == "principal" and repo.kwargs["artifact_ids"] == ["source-1"]
    assert motet.principal_id == repo.kwargs["principal_id"]


def test_an_unknown_section_lists_the_files_sections(monkeypatch: Any) -> None:
    _paged_motet(monkeypatch)
    repo = _ChunkRepo([_chunk(0, ["Payment"], "a"), _chunk(1, ["Termination", "Notice"], "b"),
                       _chunk(2, ["Termination", "Notice"], "c")])
    monkeypatch.setattr("motet.core.rag.ArtifactChunkRepository", lambda: repo)

    result = artifact_read_module.run({"artifact_id": "source-1", "section": "warranty"})

    assert result["status"] == "not_found"
    assert result["message"].endswith("Its sections: Payment; Termination > Notice.")


class _ProjectStore:
    """The raw store's view at tenant and project scope (another person's shared file)."""

    def __init__(self) -> None:
        self.inner = _ArtifactStoreStub()

    def get_metadata(self, artifact_id: str, tenant_id: Any = None, principal_id: Any = None,
                     project_id: Any = None) -> Any:
        return self.inner.get_metadata(artifact_id)

    def get(self, artifact_id: str, tenant_id: Any = None, principal_id: Any = None, project_id: Any = None) -> Any:
        return self.inner.get(artifact_id)

    def list(self, *args: Any, **kwargs: Any) -> list:
        return [m for m in self.inner._meta.values()
                if m.source_artifact_id == kwargs.get("source_artifact_id") and m.kind == getattr(
                    kwargs.get("kind"), "value", kwargs.get("kind"))]


class _NothingOfMine:
    def get_metadata(self, artifact_id: str) -> None:
        return None

    def find_derived(self, **_kw: Any) -> None:
        return None


def test_a_file_shared_with_the_project_is_read_and_marked_a_project_file(monkeypatch: Any) -> None:
    raw = _ProjectStore()
    motet = SimpleNamespace(artifact_store=_NothingOfMine(), tenant_id="acme", project_id="default",
                            principal_id="ada")
    monkeypatch.setattr(artifact_read_module, "get_motet_context_optional", lambda: motet)
    monkeypatch.setattr("motet.core.artifacts.get_artifact_store", lambda: raw)
    shared = {"source-1": True}
    monkeypatch.setattr("motet.core.artifacts.project_files.readable_source",
                        lambda _s, aid, **_kw: (raw.inner.get_metadata(aid), True) if shared.get(aid) else None)
    monkeypatch.setattr("motet.core.artifacts.ScopedArtifactStore.find_derived",
                        lambda self, *, source_artifact_id, kind: raw.inner.find_derived(
                            source_artifact_id=source_artifact_id, kind=kind))

    result = artifact_read_module.run({"artifact_id": "source-1"})

    assert result["status"] == "ok" and result["project_file"] is True and "alpha beta" in result["text"]
    shared["source-1"] = False
    assert artifact_read_module.run({"artifact_id": "source-1"})["status"] == "not_found"  # private: never read
