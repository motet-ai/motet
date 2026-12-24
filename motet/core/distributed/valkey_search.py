"""
Motet - Valkey Search Vector Plumbing

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    The Valkey Search plumbing every vector index shares: function
    discovery (``tools/fd_vector_retriever``), artifact chunks
    (``rag/repository``) and long-term memory
    (``memory/valkey_vector_store``). One portal-aware client call, one
    float32 vector encoding, one HNSW ``embedding`` field and ``FT.CREATE``
    shape, one KNN ``FT.SEARCH`` shape, one reply parser and one TAG
    escape. Each index keeps its own schema fields, filters, return fields
    and row mapping: what goes into a row (and what never does, such as a
    memory's text) stays the caller's decision. Writes to indexed rows go
    through ``row_pipeline`` (never MULTI/EXEC), and ``drain_multi_queues``
    clears any change an index still holds from MULTI/EXEC.

Dependencies:
    - array: float32 vector bytes
    - structlog: a drain failure per index
    - motet.core.distributed.redis_manager.portal_redis_call: client
      operations awaited on the Taskiq loop on a command portal
    - motet.core.utils.redis_decode.redis_text: reply field names
    - motet.core.workers.worker_assignment.serves_whole_fleet: who creates
      indexes
    - motet.core.workers.concurrency_primitives.worker_sleep: the drain's
      wait for a fork child to exit

Usage:
    from motet.core.distributed.valkey_search import (
        ValkeySearchClient, float32_bytes, hash_index_create_args,
        knn_search_args, parse_search_rows,
    )

    search = ValkeySearchClient(redis_client, client_id="memory_vector_valkey", binary=True)
    search.execute(*hash_index_create_args("idx:acme", "acme:memvec:", ["memory_id", "TAG"], dim=384))
    reply = search.execute(*knn_search_args(
        "idx:acme", vec_bytes=float32_bytes(vector), k=5,
        filter_expr="@tenant_id:{acme}", return_fields=["memory_id", "vector_distance"],
    ))
    for row in parse_search_rows(reply):
        row["memory_id"], row["vector_distance"]

    pipe = row_pipeline(redis_client)      # an indexed row and its side writes, one round trip
    pipe.hset("acme:memvec:m1", mapping=row)
    pipe.execute()

    drain_multi_queues(redis_client)       # {"idx:acme": "drained", ...}

Notes:
    - ``knn_search_args`` always sends ``LIMIT 0 k``: ``FT.SEARCH`` returns
      10 rows by default, so a KNN of more than 10 would be cut to 10.
    - ``parse_search_rows`` decodes field names and leaves values as the
      client returned them (bytes on a binary client).
    - Only a process that serves the whole fleet (the platform) creates an
      index (``creates_indexes``); a seat reads what the platform made.
    - valkey-search 1.2 queues a MULTI/EXEC change to an indexed key until
      the next ``FT.SEARCH`` on its index; a reload from the AOF then leaves
      a queue the next save aborts on, and a search during any fork waits
      forever (``row_pipeline``). Outside MULTI the write blocks its client,
      and Valkey before 9.1.2 strands a command that arrives in part during
      that block, so a row pipeline ends with its one indexed write (the
      stacks run valkey-bundle 9.1.3, core 9.1.2, which resumes it; the
      order costs nothing and keeps an older image safe).
"""

from __future__ import annotations

import re
from array import array
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

import structlog

from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

# TAG query special characters (RediSearch dialect 2). Hyphen, colon and dot
# are left alone so UUIDs, tenant ids and namespaced tags still match.
_TAG_QUERY_SPECIAL_RE = re.compile(r'([,<>{}\[\]";!@#$%^&*()+=~\\])')

VECTOR_FIELD = "embedding"
DISTANCE_FIELD = "vector_distance"


class ValkeySearchClient:
    """One Valkey client used portal-aware: an async client on a command portal, else the sync one."""

    def __init__(self, sync_client: Any, *, client_id: str, binary: bool) -> None:
        self.sync_client = sync_client
        self.client_id = client_id
        self.binary = binary

    def call(self, op: Callable[[Any], Any]) -> Any:
        """Run one client operation."""
        from motet.core.distributed.redis_manager import portal_redis_call

        return portal_redis_call(op, client_id=self.client_id, binary=self.binary, sync_client=self.sync_client)

    def execute(self, *command: Any) -> Any:
        """Run one raw command (``FT.*``)."""
        return self.call(lambda client, cmd=command: client.execute_command(*cmd))


def creates_indexes() -> bool:
    """Whether this process creates search indexes: the platform does, a seat never."""
    from motet.core.workers.worker_assignment import serves_whole_fleet

    return serves_whole_fleet()


def row_pipeline(client: Any) -> Any:
    """A pipeline for writes to keys an index covers: one round trip, never MULTI/EXEC.

    Valkey Search holds a change to an indexed key made inside MULTI/EXEC (or
    Lua) in a per-index queue that only the next ``FT.SEARCH`` on that index
    drains. While a key sits there:

    - a reload from the AOF re-queues it with no pending change behind it,
      and the next save's index section then aborts on a failed check
      (``index_schema.cc`` ``tracked_mutated_records_``), leaving a fork
      child that never exits;
    - an ``FT.SEARCH`` on that index while any fork child is alive drains the
      queue onto writer threads the fork has suspended, and Valkey's main
      thread waits on them for good.

    A plain pipeline lets the index take each change at once. A plain write
    to an indexed key blocks its client until the index takes it (during a
    fork, until the child exits), and Valkey before 9.1.2 never resumes a command
    that arrived in part while its client was blocked: the connection hangs.
    So the indexed write is the last command of its round trip (one per
    pipeline), and anything that must follow it (an expiry) is a call of
    its own. The commands are not atomic: put the indexed write after the
    writes a reader can do without (a posting with no row is dropped at read).
    """
    return client.pipeline(transaction=False)


# INFO persistence fields that are 1 while a fork child is alive.
_FORK_FIELDS = (
    "rdb_bgsave_in_progress", "aof_rewrite_in_progress", "module_fork_in_progress", "slot_migration_fork_in_progress",
)


def fork_in_progress(client: Any) -> bool:
    """Whether Valkey has a fork child alive (a save, an AOF rewrite, a module or slot-migration fork)."""
    info = client.info("persistence") or {}
    return any(str(info.get(field, 0)) not in ("0", "") for field in _FORK_FIELDS)


def _tag_field(info_reply: Any) -> Optional[str]:
    """The first TAG attribute's identifier in an ``FT.INFO`` reply."""
    flat = list(info_reply or [])
    info = {redis_text(flat[i]): flat[i + 1] for i in range(0, len(flat) - 1, 2)}
    for attribute in info.get("attributes") or []:
        pairs = list(attribute or [])
        fields = {redis_text(pairs[i]): pairs[i + 1] for i in range(0, len(pairs) - 1, 2)}
        if redis_text(fields.get("type")) == "TAG":
            return redis_text(fields.get("identifier"))
    return None


def drain_multi_queues(client: Any, *, wait_seconds: float = 60.0, poll_seconds: float = 0.5) -> Dict[str, str]:
    """Run one empty ``FT.SEARCH`` per index so none keeps changes queued from MULTI/EXEC; index -> outcome.

    Writers use ``row_pipeline``, so nothing queues there now; this clears
    what an older writer or an AOF load left. The search is a TAG filter that
    matches nothing. It runs only with no fork child alive (see
    ``row_pipeline``): the drain waits up to ``wait_seconds`` in all for one
    to exit and skips each index it reaches while one is still alive.
    Outcomes: ``drained``, ``skipped: fork in progress``, ``skipped: no TAG
    field``, ``failed: <error>``.
    """
    from motet.core.workers.concurrency_primitives import worker_sleep

    outcomes: Dict[str, str] = {}
    budget = float(wait_seconds)
    for raw in client.execute_command("FT._LIST") or []:
        name = redis_text(raw)
        try:
            field = _tag_field(client.execute_command("FT.INFO", name))
            if not field:
                outcomes[name] = "skipped: no TAG field"
                continue
            while budget > 0 and fork_in_progress(client):
                worker_sleep(poll_seconds)
                budget -= poll_seconds
            if fork_in_progress(client):
                outcomes[name] = "skipped: fork in progress"
                continue
            client.execute_command(
                "FT.SEARCH", name, f"@{field}:{{__multi_drain__}}", "NOCONTENT", "LIMIT", "0", "0", "DIALECT", "2",
            )
            outcomes[name] = "drained"
        except Exception as exc:  # one index's failure is its outcome; the rest still drain
            logger.warning("search_multi_queue_drain_index_failed", index=name, error=str(exc),
                           error_type=type(exc).__name__)
            outcomes[name] = f"failed: {type(exc).__name__}: {exc}"[:200]
    return outcomes


def escape_tag_value(value: str) -> str:
    """Escape a value used inside a ``@field:{...}`` TAG filter."""
    return _TAG_QUERY_SPECIAL_RE.sub(r"\\\1", value)


def float32_bytes(values: Iterable[float]) -> bytes:
    """A vector as the FLOAT32 bytes the index stores and a KNN query sends."""
    return array("f", [float(v) for v in values]).tobytes()


def float32_values(raw: bytes) -> List[float]:
    """The vector FLOAT32 bytes hold (``float32_bytes`` read back); ``ValueError`` when they are not whole values."""
    if len(raw) % 4:
        raise ValueError(f"{len(raw)} bytes are not FLOAT32 values")
    values = array("f")
    values.frombytes(raw)
    return list(values)


def hnsw_vector_field(dim: int) -> List[str]:
    """The ``embedding`` field: HNSW, FLOAT32, cosine, M 16, EF_CONSTRUCTION 200."""
    return [
        VECTOR_FIELD, "VECTOR", "HNSW", "10",
        "TYPE", "FLOAT32",
        "DIM", str(int(dim)),
        "DISTANCE_METRIC", "COSINE",
        "M", "16",
        "EF_CONSTRUCTION", "200",
    ]


def hash_index_create_args(index_name: str, prefix: str, fields: Sequence[Any], *, dim: int) -> List[Any]:
    """``FT.CREATE`` of a HASH index on ``prefix``: ``fields`` (name, type pairs) then the vector field."""
    return [
        "FT.CREATE", index_name,
        "ON", "HASH",
        "PREFIX", "1", prefix,
        "SCHEMA", *fields, *hnsw_vector_field(dim),
    ]


# HNSW search width per KNN query (see ``knn_search_args``).
EF_RUNTIME = 200


def knn_search_args(
    index_name: str,
    *,
    vec_bytes: bytes,
    k: int,
    return_fields: Sequence[str],
    filter_expr: Optional[str] = None,
) -> List[Any]:
    """``FT.SEARCH`` of the ``k`` nearest rows to ``vec_bytes``, prefiltered by ``filter_expr`` when given.

    Each row carries ``return_fields``; name ``vector_distance`` among them to
    get the cosine distance.
    """
    knn = max(int(k), 1)
    where = f"({filter_expr})" if filter_expr else "*"
    # EF_RUNTIME: how wide HNSW searches per query. The module's default (10) is below any k this stack asks
    # for and misses true neighbours as an index grows; 200 keeps the KNN close to exact at thousands of rows.
    return [
        "FT.SEARCH", index_name,
        f"{where}=>[KNN {knn} @{VECTOR_FIELD} $vec EF_RUNTIME {EF_RUNTIME} AS {DISTANCE_FIELD}]",
        "PARAMS", "2", "vec", vec_bytes,
        "RETURN", str(len(return_fields)), *return_fields,
        "LIMIT", "0", str(knn),
        "DIALECT", "2",
    ]


def parse_search_rows(reply: Any) -> List[Dict[str, Any]]:
    """The rows of an ``FT.SEARCH`` reply (``[total, key, [field, value, ...], ...]``) as field maps."""
    rows: List[Dict[str, Any]] = []
    if not isinstance(reply, (list, tuple)) or len(reply) < 2:
        return rows
    for i in range(1, len(reply) - 1, 2):
        fields = reply[i + 1]
        if not isinstance(fields, (list, tuple)):
            continue
        rows.append({redis_text(fields[j]): fields[j + 1] for j in range(0, len(fields) - 1, 2)})
    return rows


def row_distance(row: Dict[str, Any], default: float = 1.0) -> float:
    """A row's ``vector_distance`` as a float (``default`` when absent or unreadable)."""
    raw = row.get(DISTANCE_FIELD, default)
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode()
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default
