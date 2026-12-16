"""
Motet - Valkey Search Plumbing Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    Pins the shared Valkey Search shapes the three vector indexes use
    (function discovery, artifact chunks, memory): float32 vectors, the HNSW
    field and HASH ``FT.CREATE``, the KNN ``FT.SEARCH`` with its ``LIMIT``
    (Valkey returns 10 rows without one), the reply parser, and that each
    index's KNN asks for as many rows as it wants. The memory index's
    schema and returned fields hold no text. Indexed rows are written on a
    plain pipeline (``row_pipeline``, through the portal facade too), and
    ``drain_multi_queues`` runs one empty TAG search per index only while no
    fork child is alive.

Dependencies:
    - motet.core.distributed.valkey_search: the helpers under test
    - the three index classes, built without a server

Usage:
    pytest tests/unit/core/distributed/test_valkey_search.py -q

Notes:
    - No Valkey: the shapes are compared as argument lists.
"""

from __future__ import annotations

from array import array
from unittest.mock import MagicMock, patch

from typing import Any, Dict, List

from motet.core.distributed.valkey_search import (
    drain_multi_queues,
    escape_tag_value,
    float32_bytes,
    fork_in_progress,
    hash_index_create_args,
    knn_search_args,
    parse_search_rows,
    row_distance,
    row_pipeline,
)


def test_float32_bytes_round_trip() -> None:
    raw = float32_bytes([0.5, -1.0, 2])
    assert list(array("f", raw)) == [0.5, -1.0, 2.0]


def test_create_args_put_the_hnsw_field_after_the_schema() -> None:
    args = hash_index_create_args("idx", "acme:p:", ["doc_id", "TAG"], dim=384)
    assert args[:9] == ["FT.CREATE", "idx", "ON", "HASH", "PREFIX", "1", "acme:p:", "SCHEMA", "doc_id"]
    assert args[args.index("embedding"):] == [
        "embedding", "VECTOR", "HNSW", "10", "TYPE", "FLOAT32", "DIM", "384",
        "DISTANCE_METRIC", "COSINE", "M", "16", "EF_CONSTRUCTION", "200",
    ]


def test_a_knn_search_asks_for_as_many_rows_as_its_k() -> None:
    args = knn_search_args("idx", vec_bytes=b"v", k=24, filter_expr="@tenant_id:{acme}",
                           return_fields=["memory_id", "vector_distance"])
    assert args[2] == "(@tenant_id:{acme})=>[KNN 24 @embedding $vec EF_RUNTIME 200 AS vector_distance]"
    assert args[args.index("LIMIT"):args.index("LIMIT") + 3] == ["LIMIT", "0", "24"]
    assert args[args.index("RETURN") + 1] == "2" and args[-2:] == ["DIALECT", "2"]
    assert knn_search_args("idx", vec_bytes=b"v", k=0, return_fields=["doc_id"])[2].startswith("*=>[KNN 1 ")


def test_parse_search_rows_and_distance() -> None:
    reply = [2, b"k1", [b"doc_id", b"a", b"vector_distance", b"0.25"], b"k2", [b"doc_id", b"b"], b"k3"]
    rows = parse_search_rows(reply)
    assert rows == [{"doc_id": b"a", "vector_distance": b"0.25"}, {"doc_id": b"b"}]
    assert row_distance(rows[0]) == 0.25 and row_distance(rows[1]) == 1.0
    assert parse_search_rows([0]) == [] and parse_search_rows(None) == []


def test_escape_tag_value_keeps_id_separators() -> None:
    assert escape_tag_value("agent:core.default-1") == "agent:core.default-1"
    assert escape_tag_value("{acme}") == "\\{acme\\}"


def test_every_index_sends_its_k_as_the_limit() -> None:
    from motet.core.memory.valkey_vector_store import ValkeyVectorStore
    from motet.core.rag.repository import ArtifactChunkRepository
    from motet.core.tools.fd_vector_retriever import _ValkeyVectorRetriever

    def limit(args: list) -> str:
        return args[args.index("LIMIT") + 2]

    with patch("motet.core.distributed.redis_manager.get_redis_manager"):
        memory = ValkeyVectorStore(embedding_fn=lambda _t: [0.0] * 4, embedding_dim=4)
    mem_args = memory._build_knn_query(top_k=24, vec_bytes=b"v", tenant_id="acme", index_name="idx")
    assert limit(mem_args) == "24"
    assert "content" not in mem_args and "text" not in mem_args
    assert "TEXT" not in memory._hash_index_create_args("i", "p:")

    rag = ArtifactChunkRepository(redis_client=MagicMock(), embedding_dim=3)
    rag_args = rag.build_search_command(query_embedding=[0.1, 0.2, 0.3], tenant_id="acme", project_id="default",
                                        principal_id="p", role="user", conversation_id="c", top_k=12)
    assert limit(rag_args) == "12"

    fd = _ValkeyVectorRetriever.__new__(_ValkeyVectorRetriever)
    fd._index_name = "fd_acme"
    assert limit(fd._build_knn_search_command(n_results=60, vec_bytes=b"v")) == "60"


def test_row_pipeline_is_never_a_multi_exec_transaction() -> None:
    client = MagicMock()
    assert row_pipeline(client) is client.pipeline.return_value
    client.pipeline.assert_called_once_with(transaction=False)


def test_the_portal_facade_replays_a_row_pipeline_without_multi() -> None:
    """On a seat the repository's client is the portal facade; its buffered pipeline must keep the flag."""
    from motet.core.distributed.redis_manager import PortalRedisClient

    sync_client = MagicMock()
    facade = PortalRedisClient("t", binary=True, sync_client=sync_client)
    with patch("motet.core.distributed.redis_manager.portal_redis_call", side_effect=lambda op, **_kw: op(sync_client)):
        pipe = row_pipeline(facade)
        pipe.hset("acme:memvec:m1", mapping={"a": "b"})
        pipe.execute()
        facade.pipeline().set("k", "v").execute()
    assert [c.kwargs for c in sync_client.pipeline.call_args_list] == [{"transaction": False}, {}]


class _SearchServer:
    """``FT._LIST`` / ``FT.INFO`` / ``FT.SEARCH`` and ``INFO persistence`` for the drain, with a fork that ends."""

    def __init__(self, info: Dict[str, List[Any]], *, fork_polls: int = 0) -> None:
        self._info = info
        self.fork_polls = fork_polls
        self.searches: List[tuple] = []

    def info(self, section: str) -> Dict[str, int]:
        assert section == "persistence"
        alive = self.fork_polls > 0
        self.fork_polls = max(self.fork_polls - 1, 0)
        return {"rdb_bgsave_in_progress": 0, "aof_rewrite_in_progress": int(alive), "module_fork_in_progress": 0}

    def execute_command(self, *args: Any) -> Any:
        if args[0] == "FT._LIST":
            return [name.encode() for name in self._info]
        if args[0] == "FT.INFO":
            return self._info[args[1]]
        if args[0] == "FT.SEARCH":
            self.searches.append(args)
            return [0]
        raise AssertionError(args)


def _ft_info(*attributes: tuple) -> List[Any]:
    return [b"index_name", b"x", b"attributes",
            [[b"identifier", name.encode(), b"attribute", name.encode(), b"type", kind.encode()]
             for name, kind in attributes]]


def test_fork_in_progress_reads_every_fork_flag() -> None:
    client = MagicMock()
    client.info.return_value = {"rdb_bgsave_in_progress": 0, "aof_rewrite_in_progress": 0}
    assert fork_in_progress(client) is False
    client.info.return_value = {"rdb_bgsave_in_progress": 0, "module_fork_in_progress": 1}
    assert fork_in_progress(client) is True


def test_the_drain_runs_one_empty_tag_search_per_index() -> None:
    server = _SearchServer({
        "artifact_chunks:acme": _ft_info(("embedding", "VECTOR"), ("tenant_id", "TAG")),
        "fd_acme": _ft_info(("embedding", "VECTOR")),
    })

    assert drain_multi_queues(server) == {"artifact_chunks:acme": "drained", "fd_acme": "skipped: no TAG field"}
    assert server.searches == [(
        "FT.SEARCH", "artifact_chunks:acme", "@tenant_id:{__multi_drain__}", "NOCONTENT", "LIMIT", "0", "0",
        "DIALECT", "2",
    )]


def test_the_drain_waits_for_a_fork_to_end_and_never_searches_during_one(monkeypatch) -> None:
    monkeypatch.setattr("motet.core.workers.concurrency_primitives.worker_sleep", lambda _s: None)
    info = _ft_info(("tenant_id", "TAG"))

    ended = _SearchServer({"a": info, "b": info}, fork_polls=3)
    assert drain_multi_queues(ended, wait_seconds=5, poll_seconds=1) == {"a": "drained", "b": "drained"}

    stuck = _SearchServer({"a": info, "b": info}, fork_polls=10_000)
    assert drain_multi_queues(stuck, wait_seconds=2, poll_seconds=1) == {
        "a": "skipped: fork in progress", "b": "skipped: fork in progress",
    }
    assert stuck.searches == []
    assert stuck.fork_polls > 10_000 - 10, "one wait budget for the whole drain, not one per index"


def test_one_index_failing_does_not_stop_the_drain() -> None:
    server = _SearchServer({"a": _ft_info(("t", "TAG")), "b": _ft_info(("t", "TAG"))})
    original = server.execute_command

    def execute(*args: Any) -> Any:
        if args[:2] == ("FT.INFO", "a"):
            raise RuntimeError("Unknown index name")
        return original(*args)

    server.execute_command = execute  # type: ignore[method-assign]
    outcomes = drain_multi_queues(server)
    assert outcomes["b"] == "drained" and outcomes["a"].startswith("failed: RuntimeError")
