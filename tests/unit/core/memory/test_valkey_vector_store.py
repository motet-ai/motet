"""
Motet - Valkey Memory Vector Store Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    Unit tests for the Valkey memory vector store: TAG query escaping,
    identity filters, rows and schema without memory text or tags, the
    PING health probe, index prefix matching and healing,
    FT.INFO dimension parsing, index schema validation against the
    embedder dimension, and explicit failures: a failed FT.SEARCH, row read
    or row delete raises (a missing tenant index as
    ``SearchIndexNotProvisioned``) instead of reading as "no memories".
    A row write or delete is a plain pipeline with the row's command last.

Dependencies:
    - pytest, unittest.mock: Redis and the Redis manager are mocked
    - numpy: stub embeddings
    - motet.core.memory.valkey_vector_store: store and helpers under test
    - motet.core.distributed.search_errors: missing-index classification

Usage:
    pytest tests/unit/core/memory/test_valkey_vector_store.py -q

Notes:
    - valkey_store_minimal builds a store over a MagicMock Redis with a stub
      384-dim embedder (no sentence_transformers).
    - Schema-validation tests replace the module logger with a Mock and
      assert on the logged event, so they hold whatever structlog / stdlib
      logging configuration earlier tests in the session left behind.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from motet.core.distributed.search_errors import SearchIndexNotProvisioned, is_missing_index_error
from motet.core.memory.valkey_vector_store import (
    ValkeyVectorStore,
    _build_identity_filter,
    _escape_tag_query_value,
)


def test_escape_tag_query_escapes_special_chars() -> None:
    assert "\\{" in _escape_tag_query_value("{tenant}")


def test_escape_tag_query_preserves_hyphen_for_ids() -> None:
    """Hyphenated IDs should not be escaped in TAG filters."""
    value = "motet-global-123"
    escaped = _escape_tag_query_value(value)
    assert escaped == value


def test_escape_tag_query_preserves_colon_and_dot_for_namespaced_tags() -> None:
    """Namespaced tags like agent:core.default should remain unescaped for TAG matching."""
    value = "agent:core.default"
    escaped = _escape_tag_query_value(value)
    assert escaped == value
    assert "\\:" not in escaped
    assert "\\." not in escaped


def test_build_identity_filter_empty_when_none() -> None:
    assert _build_identity_filter() == ""
    assert _build_identity_filter(tenant_id="", principal_id=None) == ""


def test_build_identity_filter_builds_tag_predicates() -> None:
    s = _build_identity_filter(tenant_id="t1", principal_id="p1", project_id="m1")
    assert "@tenant_id:{" in s
    assert "t1" in s
    assert "@principal_id:{" in s
    assert "p1" in s
    assert "@project_id:{" in s
    assert "m1" in s


def test_build_identity_filter_keeps_hyphenated_values_raw() -> None:
    s = _build_identity_filter(
        tenant_id="motet-global",
        principal_id="4944d1c6-9a19-490b-9256-1b439709135b",
    )
    assert "\\-" not in s
    assert "motet-global" in s
    assert "4944d1c6-9a19-490b-9256-1b439709135b" in s


def test_build_identity_filter_includes_agent_id() -> None:
    """When agent_id provided, filter uses dedicated @agent_id TAG field."""
    s = _build_identity_filter(tenant_id="t1", agent_id="core.default")
    assert "@tenant_id:{" in s
    assert "@agent_id:{" in s
    assert "core.default" in s
    assert "\\." not in s


@pytest.fixture
def valkey_store_minimal() -> ValkeyVectorStore:
    """ValkeyVectorStore with Redis mocked and a stub embedding_fn (no sentence_transformers)."""

    def execute_command(*args: object, **kwargs: object) -> object:
        if args and args[0] in ("FT.INFO", b"FT.INFO"):
            raise RuntimeError("no such index")
        return b"OK"

    mock_redis = MagicMock()
    mock_redis.execute_command.side_effect = execute_command

    mock_rm = MagicMock()
    mock_rm.get_sync_binary_client.return_value = mock_redis

    def stub_embed(_text: str) -> np.ndarray:
        return np.zeros(384, dtype=np.float32)

    with patch(
        "motet.core.distributed.redis_manager.get_redis_manager",
        return_value=mock_rm,
    ):
        store = ValkeyVectorStore(
            index_name="unit_test_mem_idx",
            key_prefix="unit:memvec:",
            redis_client_id="unit_test_mem",
            embedding_fn=stub_embed,
            query_embedding_fn=stub_embed,
            embedding_dim=384,
            enable_embedding_cache=False,
            enable_result_cache=False,
        )
        store._redis = mock_redis
        return store


def test_build_knn_query_without_filters_searches_everything(valkey_store_minimal: ValkeyVectorStore) -> None:
    store = valkey_store_minimal
    vec = b"\x00" * (4 * 384)
    cmd = store._build_knn_query(top_k=5, vec_bytes=vec)
    assert cmd[0] == "FT.SEARCH"
    assert cmd[1] == store._index_name
    q = cmd[2]
    assert q.startswith("*=>")


def test_build_knn_query_includes_identity_filters(valkey_store_minimal: ValkeyVectorStore) -> None:
    """ADR-0092: KNN query applies tenant/principal/conversation/agent isolation."""
    store = valkey_store_minimal
    vec = b"\x00" * (4 * 384)
    cmd = store._build_knn_query(
        top_k=3,
        vec_bytes=vec,
        tenant_id="tenant-1",
        principal_id="user-1",
        conversation_id="conv-1",
        project_id="motet-1",
        agent_id="my-agent",
    )
    q = cmd[2]
    assert "KNN" in q
    assert "@user_tags:" not in q
    assert "@tenant_id:{" in q
    assert "@principal_id:{" in q
    assert "@conversation_id:{" in q
    assert "@project_id:{" in q
    assert "@agent_id:{" in q
    assert "tenant" in q and "user" in q and "conv" in q and "motet" in q


# --- Clear / destructive operations ---


def test_clear_all_with_filters_uses_clear_by_filter(valkey_store_minimal: ValkeyVectorStore) -> None:
    """When tenant/principal/conversation/motet/agent provided, clear_all uses _clear_by_filter."""
    store = valkey_store_minimal

    def _execute_command(*args: object, **kwargs: object) -> object:
        if args and args[0] in ("FT.INFO", b"FT.INFO"):
            raise RuntimeError("no such index")
        if args and args[0] in ("FT.SEARCH", b"FT.SEARCH"):
            return [2, b"unit:memvec:m1", b"unit:memvec:m2"]
        return b"OK"

    store._redis.execute_command.side_effect = _execute_command
    n = store.clear_all(tenant_id="t1", principal_id="p1")
    assert n == 2
    calls = [c[0] for c in store._redis.execute_command.call_args_list]
    assert any("FT.SEARCH" in str(c) for c in calls)
    assert store._redis.pipeline.return_value.delete.call_count == 2
    # Filter should include tenant and principal
    search_call = next(
        c for c in store._redis.execute_command.call_args_list
        if c[0] and c[0][0] in ("FT.SEARCH", b"FT.SEARCH")
    )
    filter_arg = search_call[0][2]
    assert "t1" in str(filter_arg)
    assert "p1" in str(filter_arg)


@pytest.mark.parametrize("call", [
    lambda store: store.clear_all(),
    lambda store: store.query("hello", top_k=1),
    lambda store: store.delete_ids(["m1"]),
])
def test_memory_vectors_are_always_a_tenants(valkey_store_minimal: ValkeyVectorStore, call) -> None:
    """No shared index: every read, write and clear names a tenant."""
    with pytest.raises(ValueError, match="tenant_id is required"):
        call(valkey_store_minimal)


def test_clear_by_filter_pagination_stops_when_batch_smaller_than_page(
    valkey_store_minimal: ValkeyVectorStore,
) -> None:
    """_clear_by_filter stops when returned batch is smaller than page_size."""

    def _execute_command(*args: object, **kwargs: object) -> object:
        if args and args[0] in ("FT.INFO", b"FT.INFO"):
            raise RuntimeError("no such index")
        if args and args[0] in ("FT.SEARCH", b"FT.SEARCH"):
            return [1, b"unit:memvec:only_one"]
        return b"OK"

    store = valkey_store_minimal
    store._redis.execute_command.side_effect = _execute_command
    n = store._clear_by_filter("@tenant_id:{t1}", limit=10000, tenant_id="t1")
    assert n == 1
    assert store._redis.pipeline.return_value.delete.call_count == 1
    assert store._redis.pipeline.return_value.xadd.call_count == 1  # its tombstone in the change log


# --- Index schema validation ---


def test_extract_vector_dim_from_ft_info(valkey_store_minimal: ValkeyVectorStore) -> None:
    """_extract_vector_dim_from_ft_info finds dim in nested FT.INFO structure."""
    store = valkey_store_minimal
    assert store._extract_vector_dim_from_ft_info(None) is None
    assert store._extract_vector_dim_from_ft_info([]) is None
    # Flat list: key, value
    assert store._extract_vector_dim_from_ft_info(["dim", "384"]) == 384
    assert store._extract_vector_dim_from_ft_info(["dim", 384]) == 384
    # Nested (attributes section)
    info = ["attributes", ["identifier", "embedding", "dim", "768"]]
    assert store._extract_vector_dim_from_ft_info(info) == 768
    # Bytes values
    assert store._extract_vector_dim_from_ft_info([b"dim", b"256"]) == 256


def _logged_events(mock_logger: MagicMock) -> list:
    return [c.args[0] for c in mock_logger.warning.call_args_list if c.args]


def test_existing_tenant_index_is_left_alone_when_its_dim_matches(
    valkey_store_minimal: ValkeyVectorStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from motet.core.memory import valkey_vector_store

    mock_logger = MagicMock()
    monkeypatch.setattr(valkey_vector_store, "logger", mock_logger)
    store = valkey_store_minimal
    store._dim = 384
    calls: list = []

    def _execute(*a: object, **k: object) -> object:
        calls.append(a[0])
        return ["attributes", ["dim", "384"]] if a[0] in ("FT.INFO", b"FT.INFO") else b"OK"

    store._redis.execute_command.side_effect = _execute
    store._ensure_tenant_index("t1")
    assert calls == ["FT.INFO"]  # never dropped or recreated
    assert "valkey_index_dimension_mismatch" not in _logged_events(mock_logger)


def test_tenant_index_dim_mismatch_logs_warning(
    valkey_store_minimal: ValkeyVectorStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from motet.core.memory import valkey_vector_store

    mock_logger = MagicMock()
    monkeypatch.setattr(valkey_vector_store, "logger", mock_logger)
    store = valkey_store_minimal
    store._dim = 384
    store._redis.execute_command.side_effect = lambda *a, **k: (
        ["attributes", ["dim", "768"]] if a and a[0] in ("FT.INFO", b"FT.INFO") else b"OK"
    )
    store._ensure_tenant_index("t1")
    assert _logged_events(mock_logger) == ["valkey_index_dimension_mismatch"]
    kwargs = mock_logger.warning.call_args.kwargs
    assert (kwargs["index_dim"], kwargs["embedder_dim"]) == (768, 384)


def test_missing_tenant_index_is_created_under_the_tenant_prefix(
    valkey_store_minimal: ValkeyVectorStore,
) -> None:
    store = valkey_store_minimal
    calls: list = []

    def _execute(*args: object, **kwargs: object) -> object:
        calls.append(args)
        if args and args[0] in ("FT.INFO", b"FT.INFO"):
            raise RuntimeError("no such index")
        return b"OK"

    store._redis.execute_command.side_effect = _execute
    store._ensure_tenant_index("t1")
    create = next(args for args in calls if args[0] == "FT.CREATE")
    assert create[1] == "unit_test_mem_idx:t1"
    assert store._tenant_hash_prefix("t1") in create


# --- query() response parsing ---


def test_query_parses_ft_search_response(valkey_store_minimal: ValkeyVectorStore) -> None:
    """query() correctly parses a realistic FT.SEARCH response into MemoryItem list."""
    import json

    store = valkey_store_minimal
    store._embed_text = lambda t: [0.0] * 384  # type: ignore[assignment]

    ft_response = [
        1,  # total hits
        b"unit:memvec:mem-1",  # document key
        [
            b"memory_id", b"mem-1",
            b"tenant_id", b"tenant-a",
            b"principal_id", b"user-1",
            b"project_id", b"motet-x",
            b"conversation_id", b"conv-1",
            b"scope_type", b"conversation",
            b"memory_type", b"user_message",
            b"agent_id", b"core.default",
            b"metadata_json", json.dumps({"scope_id": "conv-1"}).encode(),
            b"created_at", b"2026-03-21T12:00:00+00:00",
            b"vector_distance", b"0.25",
        ],
    ]

    def _execute_command(*args: object, **kwargs: object) -> object:
        if args and args[0] in ("FT.SEARCH", b"FT.SEARCH"):
            return ft_response
        if args and args[0] in ("FT.INFO", b"FT.INFO"):
            raise RuntimeError("unused")
        return b"OK"

    store._redis.execute_command.side_effect = _execute_command

    results = store.query("hello", top_k=3, tenant_id="tenant-a")
    assert len(results) == 1
    item = results[0]
    assert item.id == "mem-1"
    assert item.tenant_id == "tenant-a"
    assert item.principal_id == "user-1"
    assert item.project_id == "motet-x"
    assert item.conversation_id == "conv-1"
    assert item.scope_type == "conversation"
    assert item.type == "user_message"
    assert item.tags == []
    assert item.metadata.get("agent_id") == "core.default"
    assert item.metadata.get("search_score") is not None
    assert 0.0 < item.metadata["search_score"] <= 1.0


def test_query_returns_empty_on_no_hits(valkey_store_minimal: ValkeyVectorStore) -> None:
    """query() returns empty list when FT.SEARCH returns zero hits."""
    store = valkey_store_minimal
    store._embed_text = lambda t: [0.0] * 384  # type: ignore[assignment]

    store._redis.execute_command.side_effect = (
        lambda *a, **k: [0] if a and a[0] in ("FT.SEARCH", b"FT.SEARCH") else b"OK"
    )

    results = store.query("nothing", top_k=5, tenant_id="tenant-a")
    assert results == []


def test_query_handles_none_values_in_identity_fields(valkey_store_minimal: ValkeyVectorStore) -> None:
    """Items with 'none' sentinel values for identity fields are mapped to None."""

    store = valkey_store_minimal
    store._embed_text = lambda t: [0.0] * 384  # type: ignore[assignment]

    ft_response = [
        1,
        b"unit:memvec:mem-3",
        [
            b"memory_id", b"mem-3",
            b"tenant_id", b"none",
            b"principal_id", b"none",
            b"project_id", b"none",
            b"conversation_id", b"none",
            b"scope_type", b"none",
            b"memory_type", b"note",
            b"metadata_json", b"{}",
            b"created_at", b"2026-03-21T00:00:00+00:00",
            b"vector_distance", b"0.5",
        ],
    ]

    store._redis.execute_command.side_effect = (
        lambda *a, **k: ft_response if a and a[0] in ("FT.SEARCH", b"FT.SEARCH") else b"OK"
    )

    results = store.query("test", top_k=1, tenant_id="tenant-a")
    assert len(results) == 1
    item = results[0]
    assert item.tenant_id is None
    assert item.principal_id is None
    assert item.project_id is None
    assert item.conversation_id is None


def test_query_skips_one_malformed_hit_with_a_warning(valkey_store_minimal: ValkeyVectorStore) -> None:
    """A hit that does not reconstruct is skipped and logged at warning; the other hits return."""
    from structlog.testing import capture_logs

    store = valkey_store_minimal
    store._embed_text = lambda t: [0.0] * 384  # type: ignore[assignment]

    def _hit(mid: bytes, metadata_json: bytes) -> list:
        return [
            b"memory_id", mid, b"tenant_id", b"tenant-a", b"memory_type", b"note",
            b"metadata_json", metadata_json, b"created_at", b"2026-03-21T00:00:00+00:00",
            b"vector_distance", b"0.5",
        ]

    ft_response = [
        2,
        b"unit:memvec:mem-ok", _hit(b"mem-ok", b"{}"),
        # A JSON list where an object is stored: the row does not reconstruct.
        b"unit:memvec:mem-bad", _hit(b"mem-bad", b"[1, 2]"),
    ]
    store._redis.execute_command.side_effect = (
        lambda *a, **k: ft_response if a and a[0] in ("FT.SEARCH", b"FT.SEARCH") else b"OK"
    )

    with capture_logs() as logs:
        results = store.query("test", top_k=2, tenant_id="tenant-a")
    assert [r.id for r in results] == ["mem-ok"]
    hit_events = [e for e in logs if e["event"] == "valkey_memory_item_reconstruct_failed"]
    assert hit_events and hit_events[0]["memory_id"] == "mem-bad" and hit_events[0]["log_level"] == "warning"
    dropped = [e for e in logs if e["event"] == "valkey_memory_query_hits_dropped"]
    assert dropped and dropped[0]["dropped"] == 1


@pytest.mark.parametrize("fields", [
    [b"metadata_json", b"{not json", b"created_at", b"2026-03-21T00:00:00+00:00"],
    [b"metadata_json", b'{"scope_id": "s1"}', b"created_at", b"last tuesday"],
    [b"metadata_json", b'{"scope_id": "s1"}'],
], ids=["metadata-not-json", "created-at-not-iso", "created-at-missing"])
def test_a_hit_whose_metadata_or_time_does_not_parse_is_skipped_not_guessed(
    valkey_store_minimal: ValkeyVectorStore, fields: list,
) -> None:
    """Never a hit with empty metadata (no scope_id) or a made-up fresh created_at: it is skipped and counted."""
    from structlog.testing import capture_logs

    store = valkey_store_minimal
    store._embed_text = lambda t: [0.0] * 384  # type: ignore[assignment]
    good = [b"memory_id", b"mem-ok", b"tenant_id", b"tenant-a", b"memory_type", b"note",
            b"metadata_json", b'{"scope_id": "s1"}', b"created_at", b"2026-03-21T00:00:00+00:00",
            b"vector_distance", b"0.5"]
    bad = [b"memory_id", b"mem-bad", b"tenant_id", b"tenant-a", b"memory_type", b"note",
           *fields, b"vector_distance", b"0.5"]
    ft_response = [2, b"unit:memvec:mem-ok", good, b"unit:memvec:mem-bad", bad]
    store._redis.execute_command.side_effect = (
        lambda *a, **k: ft_response if a and a[0] in ("FT.SEARCH", b"FT.SEARCH") else b"OK"
    )

    with capture_logs() as logs:
        results = store.query("test", top_k=2, tenant_id="tenant-a")
    assert [r.id for r in results] == ["mem-ok"] and results[0].scope_id == "s1"
    events = [e for e in logs if e["event"] == "valkey_memory_item_reconstruct_failed"]
    assert events and events[0]["memory_id"] == "mem-bad" and events[0]["log_level"] == "warning"


# --- Failures are explicit: a failed search never reads as "no memories" ---


def _search_fails_with(store: ValkeyVectorStore, error: Exception) -> None:
    def _execute_command(*args: object, **kwargs: object) -> object:
        if args and args[0] in ("FT.SEARCH", b"FT.SEARCH"):
            raise error
        return b"OK"

    store._redis.execute_command.side_effect = _execute_command


@pytest.mark.parametrize("message", [
    "Index with name 'unit_test_mem_idx:tenant-a' not found in database 15",
    "unit_test_mem_idx:tenant-a: no such index",
    "Unknown Index name",
])
def test_missing_index_is_recognized(message: str) -> None:
    assert is_missing_index_error(RuntimeError(message))


@pytest.mark.parametrize("message", [
    "Connection reset by peer",
    "gateway refused FT.SEARCH",
    "Vector field dimension mismatch: expected 384 got 768",
])
def test_other_search_errors_are_not_a_missing_index(message: str) -> None:
    assert not is_missing_index_error(RuntimeError(message))


def test_query_on_a_missing_index_raises_not_provisioned(valkey_store_minimal: ValkeyVectorStore) -> None:
    store = valkey_store_minimal
    _search_fails_with(store, RuntimeError("Index with name 'unit_test_mem_idx:tenant-a' not found in database 15"))
    with patch("motet.core.memory.valkey_vector_store.logger") as log:
        with pytest.raises(SearchIndexNotProvisioned, match="unit_test_mem_idx:tenant-a"):
            store.query("hello", top_k=3, tenant_id="tenant-a")
    log.error.assert_called_once()
    args, kwargs = log.error.call_args
    assert args[0] == "valkey_memory_vector_query_failed"
    assert kwargs["index"] == "unit_test_mem_idx:tenant-a"
    assert kwargs["tenant_id"] == "tenant-a"
    assert kwargs["index_missing"] is True
    assert "not found" in kwargs["error"]


@pytest.mark.parametrize("error", [
    ConnectionError("Connection reset by peer"),
    RuntimeError("gateway refused FT.SEARCH"),
    RuntimeError("Vector field dimension mismatch: expected 384 got 768"),
])
def test_query_reraises_any_other_search_failure(valkey_store_minimal: ValkeyVectorStore, error: Exception) -> None:
    store = valkey_store_minimal
    _search_fails_with(store, error)
    with patch("motet.core.memory.valkey_vector_store.logger") as log:
        with pytest.raises(type(error)) as raised:
            store.query("hello", top_k=3, tenant_id="tenant-a")
    assert raised.value is error
    assert not isinstance(raised.value, SearchIndexNotProvisioned)
    args, kwargs = log.error.call_args
    assert args[0] == "valkey_memory_vector_query_failed"
    assert kwargs["index_missing"] is False


@pytest.mark.parametrize("call", [
    lambda store: store.clear_all(tenant_id="t1"),
    lambda store: store.clear_all(tenant_id="t1", principal_id="p1"),
])
def test_clears_raise_when_the_search_fails(valkey_store_minimal: ValkeyVectorStore, call) -> None:
    """A clear whose FT.SEARCH fails is an error, not "0 cleared"."""
    _search_fails_with(valkey_store_minimal, ConnectionError("Connection reset by peer"))
    with pytest.raises(ConnectionError):
        call(valkey_store_minimal)


def test_clear_raises_when_a_row_delete_fails(valkey_store_minimal: ValkeyVectorStore) -> None:
    store = valkey_store_minimal
    store._redis.execute_command.side_effect = (
        lambda *a, **k: [1, b"t1:unit:memvec:m1"] if a and a[0] in ("FT.SEARCH", b"FT.SEARCH") else b"OK"
    )
    store._redis.pipeline.return_value.execute.side_effect = ConnectionError("Connection reset by peer")
    with pytest.raises(ConnectionError):
        store.clear_all(tenant_id="t1")


def test_row_reads_raise_instead_of_skipping(valkey_store_minimal: ValkeyVectorStore) -> None:
    """delete_ids reports a failed row read rather than counting it as absent."""
    valkey_store_minimal._redis.hgetall.side_effect = ConnectionError("Connection reset by peer")
    with pytest.raises(ConnectionError):
        valkey_store_minimal.delete_ids(["m1"], tenant_id="t1")


def test_a_turn_query_keeps_current_facts_and_widens_to_project_facts(valkey_store_minimal: ValkeyVectorStore) -> None:
    """One KNN: this principal's rows or the project's facts, current facts only."""
    cmd = valkey_store_minimal._build_knn_query(
        top_k=8, vec_bytes=b"\x00" * (4 * 384), tenant_id="acme", principal_id="ada", project_id="default",
        fact_state="current", with_project_facts=True,
    )
    q = cmd[2]
    assert "(@principal_id:{ada} | @scope_type:{global})" in q
    assert "@fact_state:{current}" in q and "@tenant_id:{acme}" in q and "@project_id:{default}" in q
    assert q.count("@principal_id:") == 1

    agent = valkey_store_minimal._build_knn_query(
        top_k=8, vec_bytes=b"\x00" * (4 * 384), tenant_id="acme", principal_id="ada", project_id="default",
        agent_id="core.default", with_project_facts=True,
    )[2]
    assert "((@principal_id:{ada} @agent_id:{core.default}) | @scope_type:{global})" in agent
    assert agent.count("@agent_id:") == 1


def test_a_fact_row_carries_its_fact_fields_and_no_row_carries_text(
    valkey_store_minimal: ValkeyVectorStore,
) -> None:
    from motet.core.types import FactKind, FactRecord, FactSource, MemoryItem

    fact = MemoryItem(id="f1", type="fact", content="The user lives in Lisbon", tenant_id="acme",
                      scope_type="principal", fact=FactRecord(source=FactSource.USER_STATED, kind=FactKind.PROFILE))
    mapping = valkey_store_minimal._memory_item_to_mapping(fact, b"v")
    assert not any(b"Lisbon" in (v if isinstance(v, bytes) else str(v).encode()) for v in mapping.values())
    assert b"text" not in mapping and b"content" not in mapping
    assert (mapping[b"fact_state"], mapping[b"fact_kind"], mapping[b"fact_source"]) == (
        b"current", b"profile", b"user_stated")
    fact.fact.superseded_by = "f2"
    assert valkey_store_minimal._memory_item_to_mapping(fact, b"v")[b"fact_state"] == b"superseded"

    note = MemoryItem(id="n1", type="summary", content="secret summary", tenant_id="acme", scope_type="conversation")
    note_map = valkey_store_minimal._memory_item_to_mapping(note, b"v")
    assert b"text" not in note_map and note_map[b"fact_state"] == b"none"

    assert b"user_tags" not in mapping and b"user_tags" not in note_map

    schema = valkey_store_minimal._hash_index_create_args("i", "p:")
    assert "TEXT" not in schema and "text" not in schema and schema[schema.index("fact_state") + 1] == "TAG"
    assert "user_tags" not in schema


def test_ping_answers_from_valkey(valkey_store_minimal: ValkeyVectorStore) -> None:
    """ping() is the API's vector health probe: PING through the search client."""
    store = valkey_store_minimal
    store._redis.execute_command.side_effect = lambda *a, **k: b"PONG" if a and a[0] == "PING" else b"OK"
    assert store.ping() is True
    store._redis.execute_command.side_effect = ConnectionError("Connection reset by peer")
    with pytest.raises(ConnectionError):
        store.ping()


def test_a_vector_row_is_written_and_deleted_outside_multi_with_the_row_last(
    valkey_store_minimal: ValkeyVectorStore,
) -> None:
    """The row is indexed: inside MULTI Valkey Search queues it until the next search (an AOF load of that queue
    aborts the next save), and outside MULTI the write blocks its client, so nothing may follow it in the round
    trip (Valkey 9.1.1 strands a command that arrives in part while the client is blocked)."""
    client = MagicMock()
    valkey_store_minimal._portal_call = lambda op: op(client)  # type: ignore[method-assign]

    valkey_store_minimal._write_row("acme", "m1", {"memory_id": "m1"})
    valkey_store_minimal._delete_key("acme:unit:memvec:m1")

    assert [c.kwargs for c in client.pipeline.call_args_list] == [{"transaction": False}, {"transaction": False}]
    queued = [name for name, _args, _kw in client.pipeline.return_value.method_calls if name != "execute"]
    write, delete = queued[: queued.index("hset") + 1], queued[queued.index("hset") + 1:]
    assert write[-1] == "hset" and delete[-1] == "delete"
