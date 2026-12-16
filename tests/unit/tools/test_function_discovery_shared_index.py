"""
Motet - Function discovery shared index coordination tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    Guards how workers share the function discovery manifest (#156). Workers
    share no filesystem, so the manifest lives in Redis next to the index it
    describes and the file under ``persist_dir`` is a cache.

    These tests pin:
    - the manifest is published to and read from Redis, with the file as cache
    - incremental publishes merge, so one worker cannot evict another's entries
    - removals still take effect through a merge
    - a worker adopts a published catalog, and re-adopting an unchanged one is cheap

Dependencies:
    - motet.core.tools.function_discovery_vector_store: store under test
    - pytest: test runner

Usage:
    pytest tests/unit/tools/test_function_discovery_shared_index.py -v

Notes:
    - `_FakeSharedRedis` implements only GET/SET plus the WATCH/MULTI/EXEC
      subset the publisher uses, and raises on a concurrent write to a watched
      key so the optimistic retry path is exercised for real.
    - No Valkey, embedding service, or Taskiq worker is required.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from motet.core.tools.function_discovery_vector_store import FunctionDiscoveryVectorStore

MANIFEST_KEY = "motet:function_discovery:manifest"
INDEX_NAME = "imf_function_discovery_idx"
MODEL = "google/embeddinggemma-2"


class _WatchError(Exception):
    """Stands in for redis.exceptions.WatchError."""


class _FakePipeline:
    def __init__(self, redis: "_FakeSharedRedis") -> None:
        self._redis = redis
        self._watched: Dict[str, Any] = {}
        self._queued: List[Any] = []
        self._buffering = False

    def __enter__(self) -> "_FakePipeline":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def watch(self, key: str) -> None:
        self._watched[key] = self._redis.store.get(key)

    def get(self, key: str) -> Any:
        return self._redis.store.get(key)

    def multi(self) -> None:
        self._buffering = True

    def set(self, key: str, value: Any) -> None:
        self._queued.append((key, value))

    def execute(self) -> List[Any]:
        for key, snapshot in self._watched.items():
            if self._redis.store.get(key) != snapshot:
                raise _WatchError("watched key changed")
        for key, value in self._queued:
            self._redis.store[key] = value
            self._redis.set_calls += 1
        return [True] * len(self._queued)


class _FakeSharedRedis:
    """GET/SET plus the WATCH/MULTI/EXEC subset the manifest publisher uses."""

    def __init__(self) -> None:
        self.store: Dict[str, Any] = {}
        self.set_calls = 0
        # Invoked once, immediately after WATCH, to simulate another worker
        # writing the key mid-transaction.
        self.interleave_once: Optional[Any] = None

    def get(self, key: str) -> Any:
        return self.store.get(key)

    def set(self, key: str, value: Any) -> Any:
        self.store[key] = value
        self.set_calls += 1
        return True

    def pipeline(self) -> _FakePipeline:
        pipe = _FakePipeline(self)
        if self.interleave_once is not None:
            interleave, self.interleave_once = self.interleave_once, None
            original_watch = pipe.watch

            def _watch_then_interleave(key: str) -> None:
                original_watch(key)
                interleave()

            pipe.watch = _watch_then_interleave  # type: ignore[method-assign]
        return pipe


def _tool(description: str) -> SimpleNamespace:
    return SimpleNamespace(
        description=description, category="general", keywords=[], tool_schema=None
    )


def _store(redis: Optional[_FakeSharedRedis], *, tmp_path: Any = None) -> FunctionDiscoveryVectorStore:
    """A store wired to a fake Redis, with no Valkey retriever or embedding service."""
    store = FunctionDiscoveryVectorStore.__new__(FunctionDiscoveryVectorStore)
    store._initialized = False
    store._index_version = 0
    store._id_to_entry = {}
    store._removed_doc_ids = set()
    store._keyword_index_cache = None
    store._adopted_manifest_digest = None
    store.tenant_id = None
    store.embedding_model = MODEL
    store.persist_dir = str(tmp_path) if tmp_path else "/nonexistent"
    store._manifest_path = str(tmp_path / "manifest.json") if tmp_path else ""
    store._redis_client = redis
    store._valkey_index_name = INDEX_NAME
    store._shared_manifest_key = MANIFEST_KEY
    store._initialize_hybrid_retriever = lambda: None  # type: ignore[method-assign]
    return store


def _with_entries(store: FunctionDiscoveryVectorStore, names: List[str]) -> None:
    for name in names:
        store._build_tool_item(name, _tool(f"does {name}"))


def _published(redis: _FakeSharedRedis) -> Dict[str, Any]:
    payload = FunctionDiscoveryVectorStore._decode_manifest(redis.store.get(MANIFEST_KEY))
    assert payload is not None
    return payload


def _published_tools(redis: _FakeSharedRedis) -> set:
    return {
        entry["tool_name"]
        for entry in _published(redis)["id_to_entry"].values()
        if entry.get("type") == "tool"
    }


class TestSharedManifestRoundTrip:
    def test_encode_decode_round_trip(self) -> None:
        payload = {"embedding_model": MODEL, "id_to_entry": {"tool:a": {"tool_name": "a"}}}
        assert FunctionDiscoveryVectorStore._decode_manifest(
            FunctionDiscoveryVectorStore._encode_manifest(payload)
        ) == payload

    def test_encoded_manifest_is_ascii_text(self) -> None:
        """The shared Redis client decodes responses to str, so the value must be text."""
        blob = FunctionDiscoveryVectorStore._encode_manifest({"id_to_entry": {}})
        assert isinstance(blob, str)
        blob.encode("ascii")

    def test_encoding_compresses(self) -> None:
        entries = {f"tool:t{i}": {"tool_name": f"t{i}", "description": "x" * 500} for i in range(100)}
        payload = {"embedding_model": MODEL, "id_to_entry": entries}
        raw = len(json.dumps(payload))
        assert len(FunctionDiscoveryVectorStore._encode_manifest(payload)) < raw / 2

    def test_decode_tolerates_garbage(self) -> None:
        assert FunctionDiscoveryVectorStore._decode_manifest("not-base64!!") is None
        assert FunctionDiscoveryVectorStore._decode_manifest(None) is None


class TestPublishSemantics:
    def test_full_reindex_publish_replaces(self) -> None:
        redis = _FakeSharedRedis()
        first = _store(redis)
        _with_entries(first, ["core.a", "core.b"])
        first._save_manifest(authoritative=True)

        second = _store(redis)
        _with_entries(second, ["core.c"])
        second._save_manifest(authoritative=True)

        assert _published_tools(redis) == {"core.c"}

    def test_incremental_publish_merges_instead_of_replacing(self) -> None:
        """
        The reported symptom: a worker publishing its own view wipes the others.

        Worker A rebuilds with the built-ins, then A and B each register their
        own MCP server. All three sets must survive.
        """
        redis = _FakeSharedRedis()
        worker_a = _store(redis)
        _with_entries(worker_a, ["core.one", "core.two"])
        worker_a._save_manifest(authoritative=True)

        worker_b = _store(redis)
        assert worker_b._load_existing_index() is True

        _with_entries(worker_a, ["mcp.alpha.run"])
        worker_a._save_manifest()
        _with_entries(worker_b, ["mcp.beta.run"])
        worker_b._save_manifest()

        assert _published_tools(redis) == {
            "core.one",
            "core.two",
            "mcp.alpha.run",
            "mcp.beta.run",
        }

    def test_merge_is_adopted_locally(self) -> None:
        """A merging worker takes on the union, so its keyword ranking sees other workers' tools."""
        redis = _FakeSharedRedis()
        worker_a = _store(redis)
        _with_entries(worker_a, ["mcp.alpha.run"])
        worker_a._save_manifest(authoritative=True)

        worker_b = _store(redis)
        _with_entries(worker_b, ["mcp.beta.run"])
        worker_b._save_manifest()

        assert "tool:mcp.alpha.run" in worker_b._id_to_entry
        assert worker_b._index_version == 2

    def test_removals_are_not_resurrected_by_the_merge(self) -> None:
        redis = _FakeSharedRedis()
        store = _store(redis)
        _with_entries(store, ["core.a", "mcp.gone.run"])
        store._save_manifest(authoritative=True)

        store._id_to_entry.pop("tool:mcp.gone.run")
        store._removed_doc_ids.add("tool:mcp.gone.run")
        store._save_manifest()

        assert _published_tools(redis) == {"core.a"}

    def test_concurrent_publish_retries_and_preserves_both(self) -> None:
        """A racing write to the watched key must retry, not clobber."""
        redis = _FakeSharedRedis()
        seed = _store(redis)
        _with_entries(seed, ["core.seed"])
        seed._save_manifest(authoritative=True)

        interloper = _store(redis)
        _with_entries(interloper, ["core.seed", "mcp.racer.run"])
        redis.interleave_once = lambda: interloper._save_manifest(authoritative=True)

        worker = _store(redis)
        _with_entries(worker, ["mcp.slow.run"])
        worker._save_manifest()

        assert _published_tools(redis) == {"core.seed", "mcp.racer.run", "mcp.slow.run"}

    def test_publish_survives_redis_outage(self, tmp_path) -> None:
        """Losing Redis must not raise into the indexing path; the file copy still lands."""

        class _BrokenRedis(_FakeSharedRedis):
            def set(self, key: str, value: Any) -> Any:
                raise RuntimeError("redis down")

            def pipeline(self) -> Any:
                raise RuntimeError("redis down")

        store = _store(_BrokenRedis(), tmp_path=tmp_path)
        _with_entries(store, ["core.a"])
        store._save_manifest(authoritative=True)

        with open(store._manifest_path, encoding="utf-8") as fh:
            assert "core.a" in json.load(fh)["id_to_entry"]["tool:core.a"]["tool_name"]


class TestLoadPrefersSharedManifest:
    def test_redis_manifest_wins_over_local_file(self, tmp_path) -> None:
        """
        The file is a per-container cache and can describe an index nobody else has.

        Trusting it first is what let a restarting worker rebuild over a healthy
        shared index.
        """
        redis = _FakeSharedRedis()
        publisher = _store(redis)
        _with_entries(publisher, ["core.shared"])
        publisher._save_manifest(authoritative=True)

        reader = _store(redis, tmp_path=tmp_path)
        _with_entries(reader, ["core.stale_local"])
        reader._save_manifest_file()
        reader._id_to_entry = {}

        assert reader._load_existing_index() is True
        assert {e["tool_name"] for e in reader._id_to_entry.values()} == {"core.shared"}

    def test_falls_back_to_file_when_redis_has_nothing(self, tmp_path) -> None:
        redis = _FakeSharedRedis()
        store = _store(redis, tmp_path=tmp_path)
        _with_entries(store, ["core.cached"])
        store._save_manifest_file()
        store._id_to_entry = {}

        assert store._load_existing_index() is True
        assert {e["tool_name"] for e in store._id_to_entry.values()} == {"core.cached"}

    def test_no_manifest_anywhere_means_rebuild(self) -> None:
        assert _store(_FakeSharedRedis())._load_existing_index() is False

    @pytest.mark.parametrize(
        "mutation",
        [
            {"entry_schema_version": 1},
            {"embedding_model": "some-other-model"},
            {"index_name": "a_different_index"},
        ],
        ids=["stale_entry_schema", "different_embedding_model", "different_index"],
    )
    def test_incompatible_manifest_is_rejected(self, mutation: Dict[str, Any]) -> None:
        redis = _FakeSharedRedis()
        publisher = _store(redis)
        _with_entries(publisher, ["core.a"])
        payload = publisher._manifest_payload(publisher._id_to_entry)
        payload.update(mutation)
        redis.set(MANIFEST_KEY, FunctionDiscoveryVectorStore._encode_manifest(payload))

        reader = _store(redis)
        assert reader._manifest_is_current(reader._decode_manifest(reader._read_shared_manifest_raw_blocking())) is False
        assert reader._load_existing_index() is False


class TestAdoptPublishedCatalog:
    def test_adopt_noops_when_blob_unchanged(self) -> None:
        """A second adopt of the same published blob must skip the reload.

        The claim path adopts during discovery_activate and again in
        discovery_reconcile; the second adopt was a duplicate manifest
        decode plus retriever re-init on the claim's critical path.
        """
        redis = _FakeSharedRedis()
        publisher = _store(redis)
        _with_entries(publisher, ["core.a"])
        publisher._save_manifest(authoritative=True)

        reader = _store(redis)
        init_calls: List[int] = []
        reader._initialize_hybrid_retriever = lambda: init_calls.append(1)  # type: ignore[method-assign]

        assert reader.adopt_published_catalog() == "adopted"
        assert len(init_calls) == 1

        assert reader.adopt_published_catalog() == "adopted"
        assert len(init_calls) == 1  # no second retriever init

    def test_adopt_reloads_when_blob_changes(self) -> None:
        redis = _FakeSharedRedis()
        publisher = _store(redis)
        _with_entries(publisher, ["core.a"])
        publisher._save_manifest(authoritative=True)

        reader = _store(redis)
        init_calls: List[int] = []
        reader._initialize_hybrid_retriever = lambda: init_calls.append(1)  # type: ignore[method-assign]
        assert reader.adopt_published_catalog() == "adopted"

        _with_entries(publisher, ["mcp.new.run"])
        publisher._save_manifest()

        assert reader.adopt_published_catalog() == "adopted"
        assert len(init_calls) == 2
        assert "tool:mcp.new.run" in reader._id_to_entry

    def test_adopt_missing_when_nothing_published(self) -> None:
        assert _store(_FakeSharedRedis()).adopt_published_catalog() == "missing"
