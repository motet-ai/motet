"""
Motet - Search index schema drift tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    Unit tests for ``motet.core.data_migrations.search_index_schema``: the
    current schema is read from the code's FT.CREATE arguments (memory
    vector index included); a live index whose attributes differ (the old
    ``motet_id`` field, a missing field) is reported in a dry run and, on
    apply, dropped without its documents and created again with the current
    schema at its own vector dimension; a current index and other indexes
    are left alone; boot logs drift without changing anything.

Dependencies:
    - pytest, structlog.testing.capture_logs
    - motet.core.data_migrations.search_index_schema: system under test
    - motet.core.memory.valkey_vector_store: the memory index's create arguments

Usage:
    pytest tests/unit/core/data_migrations/test_search_index_schema.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from structlog.testing import capture_logs

from motet.core.data_migrations import search_index_schema as schema

pytestmark = pytest.mark.unit

BASES = ("imf_memory_vectors_idx", "artifact_chunks")


def _create_args(name: str, fields: Dict[str, str], dim: int) -> List[Any]:
    args: List[Any] = ["FT.CREATE", name, "ON", "HASH", "PREFIX", "1", f"{name.split(':')[1]}:memvec:", "SCHEMA"]
    for field, kind in fields.items():
        args += [field, kind]
    return args + ["embedding", "VECTOR", "HNSW", "6", "TYPE", "FLOAT32", "DIM", str(dim), "DISTANCE_METRIC",
                   "COSINE"]


CURRENT = {"memory_id": "TAG", "tenant_id": "TAG", "project_id": "TAG"}


def _definition(base: str, tenant: str, dim: int) -> List[Any]:
    return _create_args(f"{base}:{tenant}", CURRENT, dim)


class SearchRedis:
    """FT._LIST / FT.INFO / FT.DROPINDEX / FT.CREATE over a dict of index name -> (fields, dim)."""

    def __init__(self, indexes: Dict[str, Any]) -> None:
        self.indexes = indexes
        self.commands: List[tuple] = []

    def execute_command(self, *args: Any) -> Any:
        self.commands.append(args)
        if args[0] == "FT._LIST":
            return [name.encode() for name in self.indexes]
        if args[0] == "FT.INFO":
            fields, dim = self.indexes[args[1]]
            attributes = [[b"identifier", f.encode(), b"attribute", f.encode(), b"type", k.encode()]
                          for f, k in fields.items()]
            attributes.append([b"identifier", b"embedding", b"attribute", b"embedding", b"type", b"VECTOR",
                               b"index", [b"capacity", 10240, b"dimensions", dim]])
            return [b"index_name", args[1].encode(), b"attributes", attributes]
        if args[0] == "FT.DROPINDEX":
            assert len(args) == 2, "documents are kept: no DD"
            self.indexes.pop(args[1])
            return b"OK"
        if args[0] == "FT.CREATE":
            parsed = schema.schema_of_create_args(list(args))
            dim = int(args[list(args).index("DIM") + 1])
            self.indexes[args[1]] = ({k: v for k, v in parsed.items() if v != "VECTOR"}, dim)
            return b"OK"
        raise AssertionError(args)


def test_the_memory_index_schema_is_read_from_its_create_arguments() -> None:
    from motet.core.memory.valkey_vector_store import ValkeyVectorStore

    store = object.__new__(ValkeyVectorStore)
    store._dim, store._index_name, store._key_prefix = 384, "imf_memory_vectors_idx", "memvec:"
    parsed = schema.schema_of_create_args(store.tenant_index_create_args("acme"))
    assert parsed["project_id"] == "TAG" and parsed["embedding"] == "VECTOR" and "motet_id" not in parsed
    assert schema.schema_of_create_args(
        ["FT.CREATE", "i", "SCHEMA", "a", "TAG", "SEPARATOR", ",", "b", "NUMERIC", "SORTABLE", "c", "TEXT"]
    ) == {"a": "TAG", "b": "NUMERIC", "c": "TEXT"}


def test_a_drifted_index_is_reported_then_rebuilt_at_its_own_dimension() -> None:
    redis = SearchRedis({
        "imf_memory_vectors_idx:acme": ({"memory_id": "TAG", "tenant_id": "TAG", "motet_id": "TAG"}, 768),
        "imf_memory_vectors_idx:globex": (dict(CURRENT), 384),
        "artifact_chunks:acme": ({"memory_id": "TAG", "tenant_id": "TAG"}, 384),
        "some_other_index:acme": ({"x": "TAG"}, 384),
    })
    kw = dict(bases=BASES, definition=_definition)

    dry = {r["key"]: r for r in schema.check_search_indexes(redis, apply=False, **kw)}
    assert dry["imf_memory_vectors_idx:acme"]["status"] == "would_rebuild"
    assert dry["imf_memory_vectors_idx:acme"]["missing"] == "project_id"
    assert dry["imf_memory_vectors_idx:acme"]["extra"] == "motet_id"
    assert dry["artifact_chunks:acme"] == {"store": "search_index", "key": "artifact_chunks:acme",
                                           "status": "would_rebuild", "missing": "project_id"}
    assert dry["imf_memory_vectors_idx:globex"]["status"] == "current"
    assert "some_other_index:acme" not in dry
    assert not [c for c in redis.commands if c[0] in ("FT.DROPINDEX", "FT.CREATE")]

    applied = {r["key"]: r["status"] for r in schema.check_search_indexes(redis, apply=True, **kw)}
    assert applied == {"artifact_chunks:acme": "rebuilt", "imf_memory_vectors_idx:acme": "rebuilt",
                       "imf_memory_vectors_idx:globex": "current"}
    assert redis.indexes["imf_memory_vectors_idx:acme"] == (CURRENT, 768)
    again = {r["status"] for r in schema.check_search_indexes(redis, apply=True, **kw)}
    assert again == {"current"}


def test_a_tenant_filter_limits_the_check() -> None:
    redis = SearchRedis({"imf_memory_vectors_idx:acme": ({"motet_id": "TAG"}, 384),
                         "imf_memory_vectors_idx:globex": ({"motet_id": "TAG"}, 384)})
    rows = schema.check_search_indexes(redis, apply=False, tenants=["globex"], bases=BASES, definition=_definition)
    assert [r["key"] for r in rows] == ["imf_memory_vectors_idx:globex"]


def test_a_tenant_list_lists_only_those_tenants_valkeys() -> None:
    """A routing client lists each named tenant's own Valkey, never a bare FT._LIST over every one it reached."""
    acme = SearchRedis({"imf_memory_vectors_idx:acme": (dict(CURRENT), 384)})
    globex = SearchRedis({"imf_memory_vectors_idx:globex": (dict(CURRENT), 384)})

    platform = SearchRedis({"imf_memory_vectors_idx:platform": (dict(CURRENT), 384)})

    class _Router:
        def client_for(self, what: str, kind: str, planes: List[Any]) -> Any:
            return {"acme": acme, "globex": globex, "": platform}[planes[0].tenant_id]

    class _Routing(SearchRedis):
        _router = _Router()

        def execute_command(self, *args: Any) -> Any:
            assert args[0] != "FT._LIST", "a tenant list never lists every instance"
            return acme.execute_command(*args)

    rows = schema.check_search_indexes(_Routing({}), apply=False, tenants=["acme"], bases=BASES,
                                       definition=_definition)
    assert [r["key"] for r in rows] == ["imf_memory_vectors_idx:acme"]
    assert not [c for c in globex.commands]
    # The platform's own tenants are listed on the platform's Valkey.
    listed = schema._index_names(_Routing({}), {"acme", "platform", "discovery-tenant"}, BASES)
    assert listed == ["imf_memory_vectors_idx:acme", "imf_memory_vectors_idx:platform"]


def test_the_schema_fingerprint_follows_the_code_schemas() -> None:
    first = schema.schema_fingerprint(bases=BASES, definition=_definition)
    assert first == schema.schema_fingerprint(bases=BASES, definition=_definition)

    def _more(base: str, tenant: str, dim: int) -> List[Any]:
        return _create_args(f"{base}:{tenant}", {**CURRENT, "added": "TAG"}, dim)

    assert schema.schema_fingerprint(bases=BASES, definition=_more) != first


def test_boot_logs_drift_and_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(schema, "index_bases", lambda: BASES)
    monkeypatch.setattr(schema, "current_definition", lambda *_a: _definition)
    redis = SearchRedis({"imf_memory_vectors_idx:acme": ({"motet_id": "TAG"}, 384)})
    with capture_logs() as logs:
        schema.log_drift(redis, ["acme"])
    (line,) = [e for e in logs if e["event"] == "search_index_schema_drift"]
    assert line["log_level"] == "error" and line["index"] == "imf_memory_vectors_idx:acme"
    assert redis.indexes["imf_memory_vectors_idx:acme"] == ({"motet_id": "TAG"}, 384)
