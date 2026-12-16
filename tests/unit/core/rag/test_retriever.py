"""
Motet - Artifact RAG Retriever Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    Unit tests for ADR-0063 artifact RAG retrieval selection, including
    application-layer hybrid vector/keyword fusion that works without native
    Valkey TEXT fields.

Dependencies:
    - motet.core.rag.retriever for scoring and retrieval selection
    - motet.core.rag.types for structured chunk results and scopes

Usage:
    pytest tests/unit/core/rag/test_retriever.py

Notes:
    - Repository and embedding behavior are faked so the tests remain local and
      deterministic.
"""

from __future__ import annotations

from motet.core.rag.retriever import ArtifactRagRetriever
from motet.core.rag.types import ArtifactChunkSearchResult, ArtifactRetrievalScope
from motet.core.artifacts.preparation import TextCoord


def _chunk(
    *,
    source_artifact_id: str,
    chunk_index: int,
    content_text: str,
    similarity: float,
    filename: str = "sample.txt",
) -> ArtifactChunkSearchResult:
    return ArtifactChunkSearchResult(
        source_artifact_id=source_artifact_id,
        derived_artifact_id=f"derived-{source_artifact_id}",
        chunk_index=chunk_index,
        chunk_kind="text",
        content_text=content_text,
        content_hash=f"hash-{source_artifact_id}-{chunk_index}",
        coordinates=TextCoord(byte_start=0, byte_end=len(content_text.encode("utf-8"))),
        modality="text",
        prep_strategy_id="text_default",
        prep_strategy_version="1.0.0",
        content_type="text/plain",
        filename=filename,
        tenant_id="tenant-1",
        principal_id="principal-1",
        project_id="motet-1",
        role="user",
        conversation_id="conv-1",
        created_at=1.0,
        vector_distance=max(0.0, 1.0 - similarity),
        similarity=similarity,
    )


class _RepoStub:
    def __init__(self) -> None:
        self.vector_top_k = 0

    def search(self, **kwargs):  # noqa: ANN001
        self.vector_top_k = kwargs["top_k"]
        return [
            _chunk(
                source_artifact_id="semantic",
                chunk_index=0,
                content_text="General mission overview with semantically related planning notes.",
                similarity=0.92,
            )
        ]

    def lexical_candidates(self, **kwargs):  # noqa: ANN001
        return [
            _chunk(
                source_artifact_id="lexical",
                chunk_index=0,
                content_text="The Neptune launch budget is 42 million credits.",
                similarity=0.0,
                filename="neptune-launch.txt",
            )
        ]


class _AccountRepoStub:
    def __init__(self) -> None:
        self.vector_top_k = 0
        self._chunks = [
            _chunk(
                source_artifact_id="terms",
                chunk_index=5,
                content_text=(
                    "Payments and billing\n"
                    "Your account may be charged when subscription payments renew."
                ),
                similarity=0.26,
            ),
            _chunk(
                source_artifact_id="terms",
                chunk_index=3,
                content_text=(
                    "6.1 Your Account\n"
                    "Account registration requires accurate information and you are responsible "
                    "for activity under your account."
                ),
                similarity=0.34,
            ),
        ]

    def search(self, **kwargs):  # noqa: ANN001
        self.vector_top_k = kwargs["top_k"]
        return list(self._chunks)

    def lexical_candidates(self, **kwargs):  # noqa: ANN001
        return list(self._chunks)


def test_hybrid_retrieval_promotes_keyword_exact_match() -> None:
    repo = _RepoStub()
    retriever = ArtifactRagRetriever(repository=repo, embedding_fn=lambda _text: [0.1, 0.2, 0.3])

    selection = retriever.retrieve(
        query_text="What is the Neptune launch budget?",
        tenant_id="tenant-1",
        project_id="motet-1",
        principal_id="principal-1",
        role="user",
        conversation_id="conv-1",
        scope=ArtifactRetrievalScope.CONVERSATION,
        top_k=1,
        vector_weight=0.4,
        lexical_weight=0.6,
        candidate_multiplier=3,
    )

    assert repo.vector_top_k == 3
    assert selection.chunks[0].source_artifact_id == "lexical"
    assert selection.chunks[0].lexical_score > 0.0
    assert selection.chunks[0].hybrid_score > 0.0
    assert "Neptune launch budget" in selection.chunks[0].content_text


def test_hybrid_rerank_ignores_generic_stopwords_and_boosts_section_headings() -> None:
    repo = _AccountRepoStub()
    retriever = ArtifactRagRetriever(repository=repo, embedding_fn=lambda _text: [0.1, 0.2, 0.3])

    selection = retriever.retrieve(
        query_text="What about my account?",
        tenant_id="tenant-1",
        project_id="motet-1",
        principal_id="principal-1",
        role="user",
        conversation_id="conv-1",
        scope=ArtifactRetrievalScope.CONVERSATION,
        top_k=1,
        vector_weight=0.7,
        lexical_weight=0.3,
        candidate_multiplier=2,
    )

    assert ArtifactRagRetriever._meaningful_query_terms("What about my account?") == ["account"]
    assert selection.chunks[0].chunk_index == 3
    assert ArtifactRagRetriever.rerank_boost("What about my account?", selection.chunks[0]) > 0.0
    assert "6.1 Your Account" in selection.chunks[0].content_text


def test_vector_only_retrieval_preserves_similarity_ranking() -> None:
    repo = _RepoStub()
    retriever = ArtifactRagRetriever(repository=repo, embedding_fn=lambda _text: [0.1, 0.2, 0.3])

    selection = retriever.retrieve(
        query_text="mission planning",
        tenant_id="tenant-1",
        project_id="motet-1",
        principal_id="principal-1",
        role="user",
        conversation_id="conv-1",
        scope=ArtifactRetrievalScope.CONVERSATION,
        top_k=1,
        hybrid_enabled=False,
    )

    assert repo.vector_top_k == 1
    assert selection.chunks[0].source_artifact_id == "semantic"
    assert selection.chunks[0].hybrid_score == selection.chunks[0].similarity


def test_a_lexical_hit_competes_with_the_weakest_vector_hit_whatever_the_models_cosine_floor() -> None:
    """A model whose cosines all sit high (0.80 to 0.86) must not bury the chunk only the term index found."""

    class _HighFloorRepo:
        def search(self, **kwargs):  # noqa: ANN001
            return [_chunk(source_artifact_id=f"near-{i}", chunk_index=0, similarity=0.86 - i * 0.002,
                           content_text="General notes about depots, drivers and the autumn schedule.") for i in range(30)]

        def lexical_candidates(self, **kwargs):  # noqa: ANN001
            return [_chunk(source_artifact_id="register", chunk_index=0, similarity=0.0,
                           content_text="The sorter controller cabinet is asset AST-30417, serial KX7-004418-B.")]

    retriever = ArtifactRagRetriever(repository=_HighFloorRepo(), embedding_fn=lambda _text: [0.1, 0.2, 0.3])
    selection = retriever.retrieve(
        query_text="AST-30417", tenant_id="tenant-1", project_id="motet-1", principal_id="principal-1", role="user",
        conversation_id="conv-1", scope=ArtifactRetrievalScope.PROJECT, top_k=5, candidate_multiplier=6,
    )

    assert selection.chunks[0].source_artifact_id == "register"
    # The vector hits keep their order among themselves, read relative to each other: the best at 1, the weakest at 0.
    near = [c for c in selection.chunks if c.source_artifact_id.startswith("near-")]
    assert [c.source_artifact_id for c in near] == [f"near-{i}" for i in range(len(near))]


class _TwoConversationsRepoStub:
    """Two passages, the first-ranked from another conversation: equal, or (far_better) that one clearly better."""

    def __init__(self, *, far_better: bool = False) -> None:
        other = _chunk(source_artifact_id="other", chunk_index=0, similarity=0.80,
                       content_text="The notice period for termination is ninety days.")
        other.conversation_id = "conv-0"
        here = _chunk(source_artifact_id="here", chunk_index=0, similarity=0.79,
                      content_text="The notice period for termination is ninety days.")
        self._vector = [other, here]
        if far_better:
            # This conversation's passage only half answers it; the other conversation's passage answers it.
            here.content_text = "Termination is covered in section nine."
            self._vector = [other, here]

    def search(self, **kwargs):  # noqa: ANN001
        return [c.model_copy() for c in self._vector]

    def lexical_candidates(self, **kwargs):  # noqa: ANN001
        return [c.model_copy() for c in self._vector]


def _retrieve(repo, scope):  # noqa: ANN001
    retriever = ArtifactRagRetriever(repository=repo, embedding_fn=lambda _text: [0.1, 0.2, 0.3])
    return retriever.retrieve(query_text="What is the notice period for termination?", tenant_id="tenant-1",
                              project_id="motet-1", principal_id="principal-1", role="user",
                              conversation_id="conv-1", scope=scope, top_k=3)


def test_outside_conversation_scope_this_conversations_file_comes_first_among_close_matches() -> None:
    assert _retrieve(_TwoConversationsRepoStub(), ArtifactRetrievalScope.PRINCIPAL).chunks[0].source_artifact_id \
        == "here"
    # Conversation scope already holds only this conversation's chunks; nothing is boosted.
    assert _retrieve(_TwoConversationsRepoStub(), ArtifactRetrievalScope.CONVERSATION).chunks[0].source_artifact_id \
        == "other"


def test_the_conversation_boost_never_beats_a_clearly_better_passage() -> None:
    selection = _retrieve(_TwoConversationsRepoStub(far_better=True), ArtifactRetrievalScope.PRINCIPAL)
    assert selection.chunks[0].source_artifact_id == "other"


def test_identical_text_from_copies_of_a_file_is_one_passage() -> None:
    class _Copies:
        def search(self, **_k):  # noqa: ANN001
            out = []
            for copy in ("a", "b", "c"):
                same = _chunk(source_artifact_id=copy, chunk_index=0, similarity=0.8,
                              content_text="The notice period for termination is ninety days.")
                same.content_hash = "h-same"
                out.append(same)
            other = _chunk(source_artifact_id="a", chunk_index=1, similarity=0.7, content_text="Liability is capped.")
            out.append(other)
            return out

        def lexical_candidates(self, **_k):  # noqa: ANN001
            return []

    selection = _retrieve(_Copies(), ArtifactRetrievalScope.PRINCIPAL)
    assert [c.content_text for c in selection.chunks] == ["The notice period for termination is ninety days.",
                                                         "Liability is capped."]
