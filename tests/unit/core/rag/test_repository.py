"""
Motet - Artifact RAG Repository Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    Unit tests for the artifact chunk repository: Valkey Search command
    construction, fail-closed retrieval filters, deterministic keys, the
    index schema (vectors and filter fields, never text), sealed chunk
    content (a write carries an envelope and no clear text; a KNN reply
    and a scanned row are opened under the asker's isolation; a row that
    does not open raises ``RecordUnreadable``), response parsing, and that
    chunk rows are written and deleted outside MULTI/EXEC, each row the
    last command of its round trip, after its postings.

Dependencies:
    - unittest.mock for fake Redis clients
    - pytest for failure assertions
    - tests.fixtures.sealed_command_store.KeyService: a key service that wraps a DEK as itself
    - motet.core.rag.repository for repository behavior

Usage:
    pytest tests/unit/core/rag/test_repository.py

Notes:
    - Redis/Valkey is mocked; no integration services are required.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from motet.core.rag.repository import SEALED_FIELDS, ArtifactChunkRepository
from motet.core.rag.types import ArtifactRetrievalScope
from motet.core.security.encrypted_payload_store import IsolationContext
from motet.core.security.record_errors import RecordUnreadable
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService


def _repo(redis_client=None, **kw) -> ArtifactChunkRepository:
    return ArtifactChunkRepository(redis_client=redis_client or MagicMock(), embedding_dim=3,
                                   encryption_service=KeyService(), **kw)


def _sealed(repo: ArtifactChunkRepository, key: str, *, text: str, structured=None, tenant="tenant-1",
            project="motet-1", principal="principal-1") -> dict:
    return repo.seal_content(key=key, content_text=text, structured_payload=structured,
                             tenant_id=tenant, project_id=project, principal_id=principal)


def test_chunk_key_is_deterministic() -> None:
    key = ArtifactChunkRepository.chunk_key(
        tenant_id="tenant-1",
        source_artifact_id="source-1",
        chunk_index=3,
    )

    assert key == "tenant-1:artifact_chunk:tenant-1:source-1:text_default:3"


def test_build_search_command_enforces_conversation_scope() -> None:
    repo = _repo()

    command = repo.build_search_command(
        query_embedding=[0.1, 0.2, 0.3],
        tenant_id="tenant-1",
        project_id="motet-1",
        principal_id="principal-1",
        role="user",
        conversation_id="conv-1",
        scope=ArtifactRetrievalScope.CONVERSATION,
        artifact_ids=["source-1"],
        artifact_tags=["contracts", "project:alpha"],
        top_k=4,
    )

    assert command[0] == "FT.SEARCH"
    assert command[1] == "artifact_chunks:tenant-1"
    query = command[2]
    assert "@tenant_id:{tenant-1}" in query
    assert "@principal_id:{principal-1}" in query
    assert "@project_id:{motet-1}" in query
    assert "@role:{user}" in query
    assert "@conversation_id:{conv-1}" in query
    assert "@source_artifact_id:{source-1}" in query
    assert "@artifact_tags:{contracts}" in query
    assert "@artifact_tags:{project:alpha}" in query
    assert "KNN 4" in query


def test_build_search_command_fails_closed_without_conversation() -> None:
    repo = _repo()

    with pytest.raises(ValueError, match="conversation_id is required"):
        repo.build_search_command(
            query_embedding=[0.1, 0.2, 0.3],
            tenant_id="tenant-1",
            project_id="motet-1",
            principal_id="principal-1",
            role="user",
            conversation_id="",
            scope=ArtifactRetrievalScope.CONVERSATION,
        )


def test_the_index_holds_vectors_and_filter_fields_never_text() -> None:
    redis_client = MagicMock()
    redis_client.execute_command.side_effect = [RuntimeError("no such index"), "OK"]
    repo = _repo(redis_client)

    repo.ensure_index(tenant_id="tenant-1")

    create = redis_client.execute_command.call_args_list[-1].args
    assert "TEXT" not in create and "content_text" not in create and "structured_payload" not in create
    assert "embedding" in create and "principal_id" in create


def test_ensure_index_leaves_an_existing_index_alone() -> None:
    redis_client = MagicMock()
    redis_client.execute_command.return_value = ["attributes", []]
    repo = _repo(redis_client)

    repo.ensure_index(tenant_id="tenant-1")

    redis_client.execute_command.assert_called_once_with("FT.INFO", "artifact_chunks:tenant-1")


def test_the_index_covers_only_the_tenant_prefixed_chunk_keys() -> None:
    redis_client = MagicMock()
    redis_client.execute_command.side_effect = [RuntimeError("no such index"), "OK"]
    repo = _repo(redis_client)

    repo.ensure_index(tenant_id="tenant-1")

    create = redis_client.execute_command.call_args_list[1].args
    assert create[0] == "FT.CREATE"
    at = create.index("PREFIX")
    assert create[at + 1: at + 3] == ("1", "tenant-1:artifact_chunk:tenant-1:")


def _search_row(repo: ArtifactChunkRepository, *, text: str = "Relevant text", principal: str = "principal-1",
                shared: bytes = b"0") -> list:
    key = ArtifactChunkRepository.chunk_key(tenant_id="tenant-1", source_artifact_id="source-1", chunk_index=0)
    sealed = _sealed(repo, key, text=text, structured={"kind": "table"}, principal=principal)
    return [
        1,
        key.encode(),
        [
            b"source_artifact_id",
            b"source-1",
            b"derived_artifact_id",
            b"derived-1",
            b"chunk_index",
            b"0",
            b"chunk_kind",
            b"text",
            b"_envelope",
            sealed["_envelope"].encode(),
            b"coordinates",
            b'{"byte_end":13,"byte_start":0,"kind":"text","page_number":2}',
            b"prep_strategy_id",
            b"text_default",
            b"prep_strategy_version",
            b"1.0.0",
            b"modality",
            b"text",
            b"confidence",
            b"1.0",
            b"prep_state",
            b"prep_complete",
            b"index_state",
            b"index_complete",
            b"chunk_cache_key",
            b"cache",
            b"content_hash",
            b"hash",
            b"byte_range_start",
            b"0",
            b"byte_range_end",
            b"13",
            b"page_number",
            b"2",
            b"content_type",
            b"application/pdf",
            b"artifact_tags",
            b"contracts,project:alpha",
            b"filename",
            b"sample.pdf",
            b"tenant_id",
            b"tenant-1",
            b"principal_id",
            principal.encode(),
            b"project_id",
            b"motet-1",
            b"role",
            b"user",
            b"shared",
            shared,
            b"conversation_id",
            b"conv-1",
            b"created_at",
            b"10",
            b"expires_at",
            b"20",
            b"vector_distance",
            b"0.25",
        ],
    ]


def test_parse_search_response_opens_the_sealed_content() -> None:
    repo = _repo()
    isolation = IsolationContext(tenant_id="tenant-1", project_id="motet-1", principal_id="principal-1")

    results = repo._parse_search_response(_search_row(repo), isolation=isolation)

    assert len(results) == 1
    assert results[0].source_artifact_id == "source-1"
    assert results[0].derived_artifact_id == "derived-1"
    assert results[0].content_text == "Relevant text"
    assert results[0].structured_payload == {"kind": "table"}
    assert results[0].artifact_tags == ["contracts", "project:alpha"]
    assert getattr(results[0].coordinates, "page_number", None) == 2
    assert results[0].similarity == 0.75


def test_a_project_scoped_read_opens_another_persons_chunk_and_a_principal_scoped_one_refuses_it() -> None:
    repo = _repo()
    row = _search_row(repo, principal="someone-else")
    project_wide = ArtifactChunkRepository.read_isolation(
        scope=ArtifactRetrievalScope.PROJECT, tenant_id="tenant-1", project_id="motet-1", principal_id="principal-1")
    assert repo._parse_search_response(row, isolation=project_wide)[0].content_text == "Relevant text"
    own = ArtifactChunkRepository.read_isolation(
        scope=ArtifactRetrievalScope.PRINCIPAL, tenant_id="tenant-1", project_id="motet-1", principal_id="principal-1")
    with pytest.raises(PermissionError, match="principal_id mismatch"):
        repo._parse_search_response(row, isolation=own)


def test_a_principal_read_opens_another_persons_row_only_when_it_is_shared_with_the_project() -> None:
    repo = _repo()
    own = ArtifactChunkRepository.read_isolation(
        scope=ArtifactRetrievalScope.PRINCIPAL, tenant_id="tenant-1", project_id="motet-1", principal_id="principal-1")

    shared = repo._parse_search_response(_search_row(repo, principal="someone-else", shared=b"1"), isolation=own)

    assert shared[0].content_text == "Relevant text" and shared[0].shared is True
    with pytest.raises(PermissionError, match="principal_id mismatch"):
        repo._parse_search_response(_search_row(repo, principal="someone-else", shared=b"0"), isolation=own)


def test_the_principal_filter_is_mine_or_shared_and_the_conversation_filter_is_mine() -> None:
    repo = _repo()
    base = dict(query_embedding=[0.1, 0.2, 0.3], tenant_id="tenant-1", project_id="motet-1",
                principal_id="principal-1", role="user", conversation_id="conv-1")

    principal = repo.build_search_command(scope=ArtifactRetrievalScope.PRINCIPAL, **base)[2]
    conversation = repo.build_search_command(scope=ArtifactRetrievalScope.CONVERSATION, **base)[2]

    assert "(@principal_id:{principal-1} | @shared:{1})" in principal
    assert "@shared" not in conversation and "@principal_id:{principal-1}" in conversation


def test_a_chunk_that_does_not_open_is_unreadable_never_empty() -> None:
    repo = _repo()
    isolation = IsolationContext(tenant_id="tenant-1", project_id="motet-1")
    row = _search_row(repo)
    fields = row[2]
    fields[fields.index(b"_envelope") + 1] = b'{"not": "an envelope"}'
    with pytest.raises(RecordUnreadable):
        repo._parse_search_response(row, isolation=isolation)
    del fields[fields.index(b"_envelope"):fields.index(b"_envelope") + 2]
    with pytest.raises(RecordUnreadable):
        repo._parse_search_response(row, isolation=isolation)


def _indexed(repo: ArtifactChunkRepository, text: str, *, source: str, principal: str = "principal-1",
             conversation: str = "conv-1", filename: str = "doc.txt", expires_at=None) -> list:
    from motet.core.artifacts.preparation.strategies.text import chunk_text_to_prepared_chunks

    chunks = chunk_text_to_prepared_chunks(
        text, source_artifact_id=source, derived_artifact_id=None, tenant_id="tenant-1", principal_id=principal,
        project_id="motet-1", conversation_id=conversation, filename=filename,
    )
    for chunk in chunks:
        chunk.expires_at = expires_at
    assert repo.upsert_chunks(chunks, [[0.1, 0.2, 0.3]] * len(chunks)) == len(chunks)
    return chunks


def _memory_repo() -> tuple[ArtifactChunkRepository, MemoryRedis]:
    redis = MemoryRedis()
    repo = _repo(redis)
    repo.ensure_index = lambda **_kw: None  # type: ignore[method-assign]  # the platform created it
    return repo, redis


def test_upsert_writes_the_envelope_and_no_clear_text() -> None:
    repo, redis = _memory_repo()

    _indexed(repo, "Project Apollo budget is 42.", source="source-1", filename="apollo.txt")

    key = ArtifactChunkRepository.chunk_key(tenant_id="tenant-1", source_artifact_id="source-1", chunk_index=0)
    mapping = redis.hgetall(key)
    assert "_envelope" in mapping and not any(field in mapping for field in SEALED_FIELDS)
    assert "Apollo" not in str({k: v for k, v in mapping.items() if k != "embedding"})
    assert mapping["tenant_id"] == "tenant-1" and mapping["principal_id"] == "principal-1" and mapping["project_id"] == "motet-1"
    opened = repo.open_content(key=key, row=mapping, isolation=IsolationContext(tenant_id="tenant-1", project_id="motet-1"))
    assert opened == {"content_text": "Project Apollo budget is 42.", "structured_payload": None}
    # The row's postings went in the same round trip, under the project's term index, and hold no term.
    index_keys = [k for k in redis.scan_iter(match="tenant-1:tidx:motet-1:chunk:*")]
    assert redis.zcard("tenant-1:tidx:motet-1:chunk:docs") == 1 and len(index_keys) > 3
    everything = " ".join(index_keys + [m for k in index_keys for m in (redis.zrange(k, 0, -1) or [])]).lower()
    assert "apollo" not in everything and "budget" not in everything and "42" not in everything.replace("motet-1", "")


class _PipelineLog(MemoryRedis):
    """A MemoryRedis recording each pipeline's ``transaction`` flag and its commands (name, first argument)."""

    def __init__(self) -> None:
        super().__init__()
        self.pipelines: list = []

    def pipeline(self, transaction: bool = True):
        pipe, ops = super().pipeline(transaction), []
        self.pipelines.append((transaction, ops))

        class _Logged:
            def __getattr__(self, name: str):
                def _queue(*args, **kwargs):
                    ops.append((name, args[0] if args else None))
                    getattr(pipe, name)(*args, **kwargs)
                    return self

                return _queue

            def execute(self):
                return pipe.execute()

        return _Logged()


def test_chunk_rows_are_written_and_deleted_outside_multi_with_the_row_after_its_postings() -> None:
    """A chunk row is indexed: inside MULTI/EXEC Valkey Search would queue it until the next search of the index,
    and an AOF load of that queue aborts the next save (and a search during the fork then wedges Valkey)."""
    redis = _PipelineLog()
    repo = _repo(redis)
    repo.ensure_index = lambda **_kw: None  # type: ignore[method-assign]

    _indexed(repo, "Asset AST-30417 is in bay four.", source="assets", expires_at=2_000_000_000.0)
    key = ArtifactChunkRepository.chunk_key(tenant_id="tenant-1", source_artifact_id="assets", chunk_index=0)
    assert redis.ttl(key) > 0, "the expiry is set, in a call of its own"
    assert repo.delete_source_chunks(tenant_id="tenant-1", source_artifact_id="assets") == 1

    writes = [(t, ops) for t, ops in redis.pipelines if any(op in ("hset", "delete") for op, _ in ops)]
    assert writes and all(transaction is False for transaction, _ in writes)
    upsert = next(ops for _, ops in writes if ("hset", key) in ops)
    assert upsert[-1] == ("hset", key), "postings first, the row last: nothing follows a write that blocks"
    assert "zadd" in [op for op, _ in upsert]
    delete = next(ops for _, ops in writes if ("delete", key) in ops)
    assert delete[-1] == ("delete", key), "the rows go last, after their postings"


def test_lexical_candidates_name_the_chunk_that_holds_an_identifier_the_same_way_every_time() -> None:
    repo, redis = _memory_repo()
    _indexed(repo, "The replacement controller cabinet is asset AST-30417, serial number KX7-004418-B.", source="assets")
    _indexed(repo, "Travel by the cheapest reasonable means; book rail through the travel desk.", source="travel")
    _indexed(repo, "The spare motor on the shelf is AST-30433 and must not be lent out.", source="assets-2")
    scope = dict(tenant_id="tenant-1", project_id="motet-1", principal_id="principal-1", role="user",
                 conversation_id="conv-1", scope=ArtifactRetrievalScope.PROJECT)

    first = repo.lexical_candidates(query_text="KX7-004418-B", **scope)
    again = repo.lexical_candidates(query_text="KX7-004418-B", **scope)

    assert [c.source_artifact_id for c in first] == ["assets"] and first[0].content_text.startswith("The replacement")
    assert [(c.source_artifact_id, c.chunk_index) for c in again] == [(c.source_artifact_id, c.chunk_index) for c in first]
    # A shared term ranks both asset chunks, the one with more of the question's terms first.
    ranked = repo.lexical_candidates(query_text="asset AST-30433 spare", **scope)
    assert [c.source_artifact_id for c in ranked] == ["assets-2", "assets"]
    assert repo.lexical_candidates(query_text="the of and", **scope) == []
    # The listing by artifact id still serves position-ordered reads; a whole-project listing is refused.
    assert [c.source_artifact_id for c in repo.list_scoped_chunks(artifact_ids=["travel"], **scope)] == ["travel"]
    with pytest.raises(ValueError, match="artifact_ids"):
        repo.list_scoped_chunks(**scope)


def test_lexical_candidates_keep_the_scope_and_heal_a_missing_row() -> None:
    repo, redis = _memory_repo()
    _indexed(repo, "Performance note PRN-88: review score 3 of 5.", source="note", principal="someone-else")
    _indexed(repo, "Mine mentions PRN-88 too, in passing.", source="mine", principal="principal-1")
    base = dict(tenant_id="tenant-1", project_id="motet-1", role="user", conversation_id="conv-1")

    project_wide = repo.lexical_candidates(query_text="PRN-88", principal_id="principal-1",
                                           scope=ArtifactRetrievalScope.PROJECT, **base)
    own_only = repo.lexical_candidates(query_text="PRN-88", principal_id="principal-1",
                                       scope=ArtifactRetrievalScope.PRINCIPAL, **base)
    assert {c.source_artifact_id for c in project_wide} == {"note", "mine"}
    assert [c.source_artifact_id for c in own_only] == ["mine"]  # the other person's row is never opened

    # A row that is gone (an expired chunk) is dropped and its postings removed.
    redis.delete(ArtifactChunkRepository.chunk_key(tenant_id="tenant-1", source_artifact_id="note", chunk_index=0))
    assert redis.zcard("tenant-1:tidx:motet-1:chunk:docs") == 2
    healed = repo.lexical_candidates(query_text="PRN-88", principal_id="principal-1",
                                     scope=ArtifactRetrievalScope.PROJECT, **base)
    assert [c.source_artifact_id for c in healed] == ["mine"]
    assert redis.zcard("tenant-1:tidx:motet-1:chunk:docs") == 1


def test_lexical_candidates_admit_another_persons_row_once_its_file_is_shared() -> None:
    repo, redis = _memory_repo()
    _indexed(repo, "Handbook HB-12: carry over five days.", source="handbook", principal="someone-else")
    base = dict(tenant_id="tenant-1", project_id="motet-1", role="user", conversation_id="conv-1",
                principal_id="principal-1", scope=ArtifactRetrievalScope.PRINCIPAL)
    assert repo.lexical_candidates(query_text="HB-12", **base) == []

    key = ArtifactChunkRepository.chunk_key(tenant_id="tenant-1", source_artifact_id="handbook", chunk_index=0)
    redis.hset(key, "shared", "1")
    found = repo.lexical_candidates(query_text="HB-12", **base)

    assert [c.source_artifact_id for c in found] == ["handbook"] and found[0].shared is True


def test_set_source_shared_marks_every_row_of_the_file_outside_multi() -> None:
    redis_client = _PipelineLog()
    repo = _repo(redis_client)
    repo.ensure_index = lambda **_kw: None  # type: ignore[method-assign]
    keys = [ArtifactChunkRepository.chunk_key(tenant_id="tenant-1", source_artifact_id="doc", chunk_index=i)
            for i in range(2)]
    repo._portal_execute = lambda *args: [2, *[k.encode() for k in keys]]  # type: ignore[method-assign]

    assert repo.set_source_shared(tenant_id="tenant-1", source_artifact_id="doc", shared=True) == 2
    assert all(redis_client.hget(k, "shared") in ("1", b"1") for k in keys)
    assert repo.set_source_shared(tenant_id="tenant-1", source_artifact_id="doc", shared=False) == 2
    assert all(redis_client.hget(k, "shared") in ("0", b"0") for k in keys)
    assert [transaction for transaction, _ops in redis_client.pipelines] == [False, False]


def test_delete_source_chunks_takes_the_postings_with_the_rows() -> None:
    repo, redis = _memory_repo()
    _indexed(repo, "Asset AST-30417 and its serial KX7-004418-B.", source="assets")
    _indexed(repo, "Unrelated travel policy text about hotels.", source="travel")

    assert repo.delete_source_chunks(tenant_id="tenant-1", source_artifact_id="assets") == 1

    assert redis.zcard("tenant-1:tidx:motet-1:chunk:docs") == 1
    assert not [k for k in redis.scan_iter(match="tenant-1:tidx:motet-1:chunk:d:assets:*")]
    scope = dict(tenant_id="tenant-1", project_id="motet-1", principal_id="principal-1", role="user",
                 conversation_id="conv-1", scope=ArtifactRetrievalScope.PROJECT)
    assert repo.lexical_candidates(query_text="KX7-004418-B", **scope) == []
    assert [c.source_artifact_id for c in repo.lexical_candidates(query_text="hotels", **scope)] == ["travel"]


def test_list_scoped_chunks_filters_on_the_rows_labels_then_opens_the_content() -> None:
    redis_client = MagicMock()
    redis_client.scan.side_effect = [
        (0, [b"tenant-1:artifact_chunk:tenant-1:source-1:text_default:0"]),
    ]
    repo = _repo(redis_client)
    sealed = _sealed(repo, "tenant-1:artifact_chunk:tenant-1:source-1:text_default:0", text="Relevant budget text")
    redis_client.hgetall.return_value = {
        b"source_artifact_id": b"source-1",
        b"derived_artifact_id": b"derived-1",
        b"chunk_index": b"0",
        b"chunk_kind": b"text",
        b"_envelope": sealed["_envelope"].encode(),
        b"embedding": b"\x00\x00\x80?\x00\x00\x00@\x00\x00@@",
        b"coordinates": b'{"byte_end":20,"byte_start":0,"kind":"text"}',
        b"prep_strategy_id": b"text_default",
        b"prep_strategy_version": b"1.0.0",
        b"modality": b"text",
        b"confidence": b"1.0",
        b"prep_state": b"prep_complete",
        b"index_state": b"index_complete",
        b"chunk_cache_key": b"cache",
        b"content_hash": b"hash",
        b"byte_range_start": b"0",
        b"byte_range_end": b"20",
        b"page_number": b"0",
        b"content_type": b"text/plain",
        b"artifact_tags": b"budget,project:alpha",
        b"filename": b"budget.txt",
        b"tenant_id": b"tenant-1",
        b"principal_id": b"principal-1",
        b"project_id": b"motet-1",
        b"role": b"user",
        b"conversation_id": b"conv-1",
        b"created_at": b"10",
        b"expires_at": b"",
    }

    results = repo.list_scoped_chunks(
        tenant_id="tenant-1",
        project_id="motet-1",
        principal_id="principal-1",
        role="user",
        conversation_id="conv-1",
        scope=ArtifactRetrievalScope.CONVERSATION,
        artifact_ids=["source-1"],
        artifact_tags=["project:alpha"],
    )

    assert len(results) == 1
    assert results[0].source_artifact_id == "source-1"
    assert results[0].artifact_tags == ["budget", "project:alpha"]
    assert results[0].content_text == "Relevant budget text"
    # Another person's row is filtered on its labels and never opened under principal scope.
    redis_client.scan.side_effect = [(0, [b"tenant-1:artifact_chunk:tenant-1:source-1:text_default:0"])]
    assert repo.list_scoped_chunks(
        tenant_id="tenant-1", project_id="motet-1", principal_id="someone-else", role="user",
        conversation_id="conv-1", scope=ArtifactRetrievalScope.CONVERSATION, artifact_ids=["source-1"],
    ) == []


def test_delete_source_chunks_scans_and_deletes_matching_source_keys() -> None:
    keys = [
        b"tenant-1:artifact_chunk:tenant-1:source-1:text_default:0",
        b"tenant-1:artifact_chunk:tenant-1:source-1:text_default:1",
    ]
    redis_client = MagicMock()
    redis_client.scan.side_effect = [(2, keys[:1]), (0, keys[1:])]
    redis_client.hmget.return_value = [b"motet-1"]
    redis_client.zrange.return_value = [b"h1"]
    repo = _repo(redis_client)

    deleted = repo.delete_source_chunks(tenant_id="tenant-1", source_artifact_id="source-1")

    assert deleted == 2
    redis_client.pipeline.assert_called_once_with(transaction=False)
    pipe = redis_client.pipeline.return_value
    pipe.delete.assert_any_call(*keys)
    assert pipe.zrem.call_count == 4  # each row: its one handle's posting and the docs entry
    assert pipe.delete.call_count == 3  # each row's d: set, then the rows
    pipe.execute.assert_called_once()
    assert {c.kwargs["match"] for c in redis_client.scan.call_args_list} == {
        "tenant-1:artifact_chunk:tenant-1:source-1:*"
    }


def test_delete_source_chunks_returns_zero_without_scope() -> None:
    redis_client = MagicMock()
    repo = _repo(redis_client)

    assert repo.delete_source_chunks(tenant_id="", source_artifact_id="source-1") == 0
    assert repo.delete_source_chunks(tenant_id="tenant-1", source_artifact_id="") == 0
    redis_client.scan.assert_not_called()


def test_a_seat_never_creates_indexes(monkeypatch) -> None:
    from motet.core.rag.repository import SearchIndexNotProvisioned

    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "acme")
    redis_client = MagicMock()
    redis_client.execute_command.side_effect = Exception("missing index")
    repo = _repo(redis_client)

    with pytest.raises(SearchIndexNotProvisioned):
        repo.ensure_index(tenant_id="acme")
    # Only FT.INFO was sent: no FT.CREATE.
    assert [c.args[0] for c in redis_client.execute_command.call_args_list] == ["FT.INFO"]


def test_drop_artifact_chunks_deletes_the_sources_chunks_and_never_raises(monkeypatch) -> None:
    from motet.core.rag import repository

    calls = []

    class _Repo:
        def delete_source_chunks(self, *, tenant_id: str, source_artifact_id: str) -> int:
            calls.append((tenant_id, source_artifact_id))
            return 3

    monkeypatch.setattr(repository, "ArtifactChunkRepository", _Repo)
    assert repository.drop_artifact_chunks("tenant-a", "art-1") == 3 and calls == [("tenant-a", "art-1")]

    class _Down:
        def delete_source_chunks(self, **_kw):
            raise ConnectionError("valkey down")

    monkeypatch.setattr(repository, "ArtifactChunkRepository", _Down)
    assert repository.drop_artifact_chunks("tenant-a", "art-1") == 0  # the delete stands; chunks expire


def test_a_chunk_vector_is_stored_and_queried_under_the_projects_transform() -> None:
    """The index holds the project's transform of the model's vector, never the model's, and names the version."""
    from motet.core.distributed.valkey_search import float32_bytes
    from motet.core.retrieval.vector_transform import SURFACE_CHUNK, VT_FIELD, transform_for

    keys = KeyService()
    repo = ArtifactChunkRepository(redis_client=MemoryRedis(), embedding_dim=4, encryption_service=keys)
    model_vector = [0.5, 0.25, 0.0, 0.0]
    stored = repo.stored_vector(model_vector, tenant_id="acme", project_id="default")
    assert stored == transform_for(keys, "acme", project_id="default", surface=SURFACE_CHUNK, dim=4).apply(model_vector)
    assert stored != model_vector
    assert repo.stored_vector(model_vector, tenant_id="acme", project_id="other") != stored
    command = repo.build_search_command(query_embedding=model_vector, tenant_id="acme", project_id="default",
                                        principal_id="ada", role="user", conversation_id="c1", top_k=3)
    assert float32_bytes(stored) in command and float32_bytes(model_vector) not in command
    assert VT_FIELD == "vt"


class _AsyncOverSync:
    """A seat's shared async client, stood in by coroutines over a MemoryRedis (``redis.asyncio`` shape)."""

    def __init__(self, sync_client: MemoryRedis) -> None:
        self._sync = sync_client

    def pipeline(self, transaction: bool = True) -> "_AsyncPipeline":
        return _AsyncPipeline(self._sync.pipeline())

    def __getattr__(self, name: str):
        method = getattr(self._sync, name)

        async def _call(*args, **kwargs):
            return method(*args, **kwargs)

        return _call


class _AsyncPipeline:
    def __init__(self, pipe) -> None:
        self._pipe = pipe

    def __getattr__(self, name: str):
        def _queue(*args, **kwargs):
            getattr(self._pipe, name)(*args, **kwargs)
            return self

        return _queue

    async def execute(self):
        return self._pipe.execute()


def test_on_a_seat_the_term_index_reads_and_the_row_writes_go_through_the_portal(monkeypatch) -> None:
    """A command on a seat runs on a portal whose client is async: every read the term index makes and every
    pipeline the repository runs must be awaited there, never handed a raw client (the reindex pass on dev-ovh
    failed every chunk write with "'coroutine' object is not subscriptable")."""
    import asyncio

    from motet.core.distributed import redis_manager
    from motet.core.workers import sync_portal

    repo, redis = _memory_repo()
    shared = _AsyncOverSync(redis)
    monkeypatch.setattr(sync_portal, "has_command_portal", lambda: True)
    monkeypatch.setattr(sync_portal, "portal_await", lambda awaitable: asyncio.run(_as_coroutine(awaitable)))
    monkeypatch.setattr(redis_manager, "get_binary_redis_client", lambda client_id="binary_default": shared)
    monkeypatch.setattr(redis_manager, "get_redis_client", lambda client_id="default": shared)
    scope = dict(tenant_id="tenant-1", project_id="motet-1", principal_id="principal-1", role="user",
                 conversation_id="conv-1", scope=ArtifactRetrievalScope.PROJECT)

    _indexed(repo, "The replacement controller cabinet is asset AST-30417.", source="assets")
    assert redis.zcard("tenant-1:tidx:motet-1:chunk:docs") == 1, "the write landed through the portal"
    assert [c.source_artifact_id for c in repo.lexical_candidates(query_text="AST-30417", **scope)] == ["assets"]
    _indexed(repo, "The replacement controller cabinet is asset AST-30417, revised.", source="assets")
    assert redis.zcard("tenant-1:tidx:motet-1:chunk:docs") == 1, "a replace removed the old postings first"
    assert repo.delete_source_chunks(tenant_id="tenant-1", source_artifact_id="assets") == 1
    assert redis.zcard("tenant-1:tidx:motet-1:chunk:docs") == 0


async def _as_coroutine(awaitable):
    return await awaitable
