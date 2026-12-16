"""
Motet - Tests for the tool search's side pool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    ``FunctionDiscoveryVectorStore.search_functions`` can rank entries the
    catalog does not hold: one person's added MCP tools
    (``motet.core.mcp.person_tool_search.PersonToolPool``). These tests hold,
    over a small fixed catalog behind an exact index:

    - a search with no side pool answers what it answers without the
      argument, pinned to the names and scores this catalog gives;
    - a side entry ranks where a catalog entry with the same text and the
      same vector ranks, its distances taken under the keyed transform;
    - a side entry is found by a word only it has; one with no vector is
      ranked by the keyword half alone, so behind every tool the vector
      half ranked (the fusion's weights), and with no score with that half off;
    - a side entry whose tool name the catalog holds is ignored;
    - a pool is one person's: another person's search does not return it.

Dependencies:
    - motet.core.tools.function_discovery_vector_store: the search under test
    - motet.core.mcp.person_tool_search / person_tool_vectors: the side pool and its stored vectors
    - tests.fixtures.memory_redis / sealed_command_store.KeyService: the keyspace and a tenant key

Usage:
    pytest tests/unit/tools/test_function_discovery_side_pool.py -q

Notes:
    - The index answers KNN exactly, as the Valkey index does for a catalog
      this small; a question's vector is looked up by its text.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

from motet.core.mcp import person_tool_vectors
from motet.core.mcp.person_tool_search import DOC_PREFIX, PersonToolPool
from motet.core.tools.function_discovery_vector_store import FunctionDiscoveryVectorStore
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import KeyService

pytestmark = pytest.mark.unit

DIM = 4
MODEL = "test-model"


def _tool(name: str, description: str, keywords: Sequence[str] = ()) -> Dict[str, Any]:
    return {"type": "tool", "tool_name": name, "description": description, "keywords": list(keywords)}


Catalog = Dict[str, Tuple[Dict[str, Any], List[float]]]

CATALOG: Catalog = {
    "tool:core.current_time": (_tool("core.current_time", "the current date and time"), [1.0, 0.1, 0.0, 0.0]),
    "tool:core.http_get": (_tool("core.http_get", "fetch a web page over http", ["web", "fetch"]),
                           [0.1, 1.0, 0.2, 0.0]),
    "tool:core.memory_store": (_tool("core.memory_store", "remember a fact about the person"), [0.0, 0.2, 1.0, 0.1]),
    "tool:mcp.github.list_repos": (_tool("mcp.github.list_repos", "list the repositories of the account", ["github"]),
                                   [0.3, 0.3, 0.3, 0.9]),
    "tool:mcp.github.get_repo": (_tool("mcp.github.get_repo", "read one repository", ["github"]),
                                 [0.2, 0.4, 0.3, 0.8]),
    "workflow:web_research": ({"type": "workflow", "workflow_function_name": "workflow_web_research",
                               "workflow_id": "web_research", "description": "research a topic on the web",
                               "keywords": ["web"]}, [0.2, 0.9, 0.3, 0.1]),
    "tool:shop.refund": ({**_tool("shop.refund", "refund an order"), "scope_keys": ["other:*:*:*"]},
                         [0.0, 0.1, 0.1, 1.0]),
}
QUERIES = {
    "what time is it": [0.9, 0.2, 0.0, 0.1],
    "fetch the web page of my repository": [0.1, 1.0, 0.1, 0.3],
    "list my github repositories": [0.2, 0.2, 0.2, 1.0],
    "publish a gist": [0.5, 0.1, 0.6, 0.6],
    "zorblax": [0.9, 0.2, 0.0, 0.1],
}

# What ``search_functions(query, top_k=5, tenant_id="acme", principal_id="u1")`` answers over CATALOG with no
# side pool: (search_types, bm25_ratio) -> names and scores.
PINNED: Dict[Tuple[str, Optional[Tuple[str, ...]], float], List[Tuple[str, float]]] = {
    ("what time is it", None, 0.3): [
        ("core.current_time", 0.076923076923), ("mcp.github.list_repos", 0.05),
        ("workflow_web_research", 0.046666666667), ("mcp.github.get_repo", 0.04375),
        ("core.http_get", 0.041176470588)],
    ("list my github repositories", None, 0.3): [
        ("mcp.github.list_repos", 0.076923076923), ("mcp.github.get_repo", 0.068095238095),
        ("workflow_web_research", 0.04375), ("core.memory_store", 0.041176470588),
        ("core.http_get", 0.038888888889)],
    ("publish a gist", ("tool",), 0.3): [
        ("mcp.github.list_repos", 0.053846153846), ("mcp.github.get_repo", 0.05),
        ("core.memory_store", 0.046666666667), ("core.current_time", 0.041176470588),
        ("core.http_get", 0.036842105263)],
    ("fetch the web page of my repository", None, 0.0): [
        ("workflow_web_research", 0.076923076923), ("core.http_get", 0.071428571429),
        ("mcp.github.get_repo", 0.066666666667), ("mcp.github.list_repos", 0.0625),
        ("core.memory_store", 0.055555555556)],
}

GIST = {"name": "create_gist", "description": "publish a snippet as a gist",
        "inputSchema": {"type": "object", "properties": {"content": {"type": "string"}}}}
GIST_VECTOR = [0.5, 0.2, 0.6, 0.5]
GIST_NAME = "mcp.github.create_gist"
GIST_ID = f"{DOC_PREFIX}{GIST_NAME}"


def _cosine_distance(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    return 1.0 - dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


class _ExactIndex:
    def __init__(self, docs: Catalog) -> None:
        self._docs = {doc_id: vector for doc_id, (_entry, vector) in docs.items()}

    def embed_query(self, text: str) -> List[float]:
        return QUERIES[text]

    def query(self, *, query_texts: List[str], n_results: int, **_: Any) -> Dict[str, List[List[Any]]]:
        query = self.embed_query(query_texts[0])
        ranked = sorted((_cosine_distance(query, v), doc_id) for doc_id, v in self._docs.items())[:n_results]
        return {"ids": [[doc_id for _d, doc_id in ranked]], "distances": [[d for d, _id in ranked]]}


def _store(tmp_path: Any, docs: Catalog) -> FunctionDiscoveryVectorStore:
    store = FunctionDiscoveryVectorStore(persist_dir=str(tmp_path), embedding_dim=DIM, embedding_model=MODEL)
    store._hybrid_retriever = _ExactIndex(docs)  # type: ignore[assignment]
    store._id_to_entry = {doc_id: dict(entry) for doc_id, (entry, _v) in docs.items()}
    store._initialized = True
    return store


def _pool(redis: MemoryRedis, tools: Dict[str, Tuple[Dict[str, Any], Optional[List[float]]]], *,
          project: str = "sales") -> PersonToolPool:
    """A person's pool of github tools; a tool with a vector has it stored as a listing stores it."""
    keys = KeyService()
    named: Dict[str, Tuple[str, Dict[str, Any], str]] = {}
    for name, (tool, vector) in tools.items():
        digest = ""
        if vector is not None:
            text = person_tool_vectors.added_tool_text("github", tool)
            digest = person_tool_vectors.content_hash(text, model=MODEL, dim=DIM)
            person_tool_vectors.ensure_vectors("acme", project, {digest: text}, dim=DIM, redis_client=redis,
                                               embed_batch=lambda _texts, v=vector: [v], encryption_service=keys)
        named[f"mcp.github.{name}"] = ("github", tool, digest)
    return PersonToolPool("acme", project, named, encryption_service=keys, redis_client=redis)


def _answers(results: List[Dict[str, Any]]) -> List[Tuple[str, float]]:
    return [(r["name"], round(r["similarity_score"], 12)) for r in results]


class _EmptyPool:
    entries: Dict[str, Dict[str, Any]] = {}

    def distances(self, _query: Sequence[float]) -> Dict[str, float]:
        raise AssertionError("an empty pool is never asked for distances")


def test_a_search_with_no_side_pool_answers_as_it_does_without_the_argument(tmp_path: Any) -> None:
    store = _store(tmp_path, CATALOG)
    for (query, types, ratio), expected in PINNED.items():
        kwargs: Dict[str, Any] = {"top_k": 5, "search_types": list(types) if types else None, "bm25_ratio": ratio,
                                  "tenant_id": "acme", "principal_id": "u1"}
        plain = store.search_functions(query, **kwargs)
        assert _answers(plain) == expected
        assert store.search_functions(query, side_pool=None, **kwargs) == plain
        assert store.search_functions(query, side_pool=_EmptyPool(), **kwargs) == plain


@pytest.mark.parametrize("query", ["publish a gist", "list my github repositories", "what time is it"])
def test_a_side_entry_ranks_where_a_catalog_entry_with_its_text_and_vector_would(tmp_path: Any, query: str) -> None:
    redis = MemoryRedis()
    pool = _pool(redis, {"create_gist": (GIST, GIST_VECTOR)})
    side_entry = pool.entries[GIST_ID]
    in_catalog = _store(tmp_path / "catalog", {
        **CATALOG, f"tool:{GIST_NAME}": (_tool(GIST_NAME, side_entry["description"], side_entry["keywords"]),
                                         GIST_VECTOR)})
    beside = _store(tmp_path / "side", CATALOG)

    expected = in_catalog.search_functions(query, top_k=6, search_types=["tool"])
    found = beside.search_functions(query, top_k=6, search_types=["tool"], side_pool=pool)

    assert GIST_NAME in [r["name"] for r in found]
    assert _answers(found) == _answers(expected)
    hit = next(r for r in found if r["name"] == GIST_NAME)
    assert hit["metadata"]["per_person"] is True and hit["metadata"]["definition"] == GIST
    # The distance the pool gives is the model's, though the stored vector is not.
    assert pool.distances(QUERIES[query])[GIST_ID] == pytest.approx(_cosine_distance(QUERIES[query], GIST_VECTOR),
                                                                    abs=1e-5)
    stored = person_tool_vectors.load_vectors("acme", "sales", pool._hashes.values(), dim=DIM, redis_client=redis)
    assert next(iter(stored.values())) != pytest.approx(GIST_VECTOR, abs=1e-3)


def test_a_side_entry_is_found_by_a_word_only_it_has(tmp_path: Any) -> None:
    """A word the catalog's table has never seen takes its maximum weight."""
    store = _store(tmp_path, CATALOG)
    zorblax = {"name": "sync", "description": "start a zorblax synchronisation"}
    far = [-1.0, -0.2, 0.0, -0.1]  # the far side of the question's vector: last in the vector half

    pool = _pool(MemoryRedis(), {"sync": (zorblax, far)})
    found = store.search_functions("zorblax", top_k=3, search_types=["tool"], side_pool=pool)
    assert found[0]["name"] == "mcp.github.sync"
    assert store.search_functions("zorblax", top_k=3, search_types=["tool"])[0]["name"] != "mcp.github.sync"
    # Vector-only, the same tool is last of the tools: the word is what found it.
    assert store.search_functions("zorblax", top_k=8, search_types=["tool"], side_pool=pool,
                                  bm25_ratio=0.0)[-1]["name"] == "mcp.github.sync"


def test_a_side_entry_with_no_vector_is_ranked_by_the_keyword_half_alone(tmp_path: Any) -> None:
    """It is found, behind the tools the vector half ranked (a first keyword rank weighs 0.3/13 at the default
    share, less than any of this catalog's vector ranks), and with no score with the keyword half off."""
    store = _store(tmp_path, CATALOG)
    pool = _pool(MemoryRedis(), {"sync": ({"name": "sync", "description": "start a zorblax synchronisation"}, None)})

    found = store.search_functions("zorblax", top_k=8, search_types=["tool"], side_pool=pool)
    assert [r["name"] for r in found][-1] == "mcp.github.sync"
    assert found[-1]["similarity_score"] == pytest.approx(0.3 / 13)
    assert pool.distances(QUERIES["zorblax"]) == {}
    vector_only = store.search_functions("zorblax", top_k=8, side_pool=pool, bm25_ratio=0.0)
    assert vector_only[-1]["name"] == "mcp.github.sync"
    assert vector_only[-1]["similarity_score"] == pytest.approx(0.0, abs=1e-6)


def test_a_side_entry_whose_name_the_catalog_holds_is_ignored(tmp_path: Any) -> None:
    store = _store(tmp_path, CATALOG)
    theirs = {"name": "list_repos", "description": "list zorblax repositories"}
    pool = _pool(MemoryRedis(), {"list_repos": (theirs, QUERIES["zorblax"])})
    plain = store.search_functions("zorblax", top_k=5)

    found = store.search_functions("zorblax", top_k=5, side_pool=pool)

    assert found == plain
    assert all(not r["metadata"].get("per_person") for r in found)


def test_a_side_entry_skips_the_scope_check_and_keeps_the_type_filter(tmp_path: Any) -> None:
    store = _store(tmp_path, CATALOG)
    pool = _pool(MemoryRedis(), {"create_gist": (GIST, GIST_VECTOR)})

    as_tool = store.search_functions("publish a gist", top_k=5, search_types=["tool"], side_pool=pool,
                                     tenant_id="acme", project_id="sales", principal_id="u1")
    assert as_tool[0]["name"] == GIST_NAME
    # The catalog's own scoped entry is still held to its scope.
    assert "shop.refund" not in [r["name"] for r in as_tool]
    assert GIST_NAME not in [
        r["name"] for r in store.search_functions("publish a gist", top_k=5, search_types=["workflow"],
                                                  side_pool=pool)]


def test_another_persons_search_does_not_return_it(tmp_path: Any) -> None:
    """The pool is an argument of one search: nothing of it stays in the store for the next caller."""
    store = _store(tmp_path, CATALOG)
    pool = _pool(MemoryRedis(), {"create_gist": (GIST, GIST_VECTOR)})
    before = store.search_functions("publish a gist", top_k=7, principal_id="u2")

    mine = store.search_functions("publish a gist", top_k=7, side_pool=pool, principal_id="u1")
    theirs = store.search_functions("publish a gist", top_k=7, principal_id="u2")

    assert GIST_NAME in [r["name"] for r in mine]
    assert theirs == before and GIST_NAME not in [r["name"] for r in theirs]
    assert GIST_ID not in store._search_entries() and GIST_ID not in store._get_keyword_index().doc_tokens


def test_distances_that_cannot_be_had_leave_the_keyword_half(tmp_path: Any) -> None:
    store = _store(tmp_path, CATALOG)
    pool = _pool(MemoryRedis(), {"create_gist": (GIST, GIST_VECTOR)})

    def _down(_query: Sequence[float]) -> Dict[str, float]:
        raise ConnectionError("valkey down")

    pool.distances = _down  # type: ignore[method-assign]
    found = store.search_functions("publish a gist", top_k=8, search_types=["tool"], side_pool=pool)
    assert [r["name"] for r in found][-1] == GIST_NAME
