"""
Motet - Memory vector store: row time, row types and fact states in KNN (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    What conversation search needs from ``ValkeyVectorStore``: the KNN
    filter takes several row types (``@memory_type:{exchange|summary}``),
    a time window on the NUMERIC ``at`` field with open sides as
    ``-inf`` / ``+inf``, and several fact states
    (``@fact_state:{current|superseded|held}``); the index schema has
    ``at NUMERIC``; a vector row's ``at`` is ``metadata["at"]`` when set
    and its ``created_at`` otherwise; a held fact's row says ``held``; a
    KNN hit carries its ``at`` back in metadata.

Dependencies:
    - tests.unit.core.memory.test_valkey_vector_store: the store with Redis mocked
    - motet.core.memory.valkey_vector_store: system under test

Usage:
    pytest tests/unit/core/memory/test_valkey_vector_store_exchange.py -q

Notes:
    - No Valkey: the FT.SEARCH arguments are inspected and a canned reply parsed.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from motet.core.memory.valkey_vector_store import ValkeyVectorStore, row_time, vector_row_mapping
from motet.core.types import FactKind, FactRecord, FactSource, MemoryItem
from tests.unit.core.memory.test_valkey_vector_store import valkey_store_minimal  # noqa: F401 - fixture

VEC = b"\x00" * (4 * 384)


def _query(store: ValkeyVectorStore, **filters: object) -> str:
    return store._build_knn_query(top_k=50, vec_bytes=VEC, tenant_id="acme", principal_id="ada",
                                  project_id="default", **filters)[2]


def test_knn_filters_on_row_types_and_a_time_window(valkey_store_minimal: ValkeyVectorStore) -> None:  # noqa: F811
    q = _query(valkey_store_minimal, memory_types=["exchange", "summary"], at_from=1000.0, at_to=2000.5)
    assert "@memory_type:{exchange|summary}" in q
    assert "@at:[1000.000 2000.500]" in q
    assert "@tenant_id:{acme}" in q and "@principal_id:{ada}" in q and "@project_id:{default}" in q


def test_an_open_side_of_the_window_is_infinite(valkey_store_minimal: ValkeyVectorStore) -> None:  # noqa: F811
    assert "@at:[1000.000 +inf]" in _query(valkey_store_minimal, at_from=1000.0)
    assert "@at:[-inf 2000.000]" in _query(valkey_store_minimal, at_to=2000.0)
    no_window = _query(valkey_store_minimal, memory_types=["exchange"])
    assert "@at:" not in no_window and "@memory_type:{exchange}" in no_window


def test_fact_state_takes_one_state_or_several(valkey_store_minimal: ValkeyVectorStore) -> None:  # noqa: F811
    assert "@fact_state:{current}" in _query(valkey_store_minimal, fact_state="current")
    assert "@fact_state:{current|superseded|held}" in _query(
        valkey_store_minimal, fact_state=("current", "superseded", "held"))
    plain = _query(valkey_store_minimal)
    assert "@fact_state:" not in plain and "@memory_type:" not in plain


def test_the_schema_has_a_numeric_time_field(valkey_store_minimal: ValkeyVectorStore) -> None:  # noqa: F811
    schema = valkey_store_minimal._hash_index_create_args("i", "p:")
    assert schema[schema.index("at") + 1] == "NUMERIC"


def test_a_rows_time_is_its_at_else_its_creation() -> None:
    created = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
    exchange = MemoryItem(id="x1", type="exchange", content="You: zebra-quokka-7731", tenant_id="acme", created_at=created,
                          metadata={"at": 1790000000.25})
    summary = MemoryItem(id="s1", type="summary", content="secret", tenant_id="acme", created_at=created)
    naive = MemoryItem(id="s2", type="summary", content="secret", tenant_id="acme",
                       created_at=datetime(2026, 10, 1, 12))

    assert row_time(exchange) == 1790000000.25
    assert row_time(summary) == created.timestamp() == row_time(naive)  # a naive time is UTC
    assert vector_row_mapping(exchange, b"v")[b"at"] == b"1790000000.250"
    assert vector_row_mapping(summary, b"v")[b"at"] == f"{created.timestamp():.3f}".encode()
    mapping = vector_row_mapping(exchange, b"v")
    assert mapping[b"memory_type"] == b"exchange" and mapping[b"fact_state"] == b"none"
    assert not any(b"zebra-quokka" in v for v in mapping.values())  # no text in a vector row


def test_a_held_facts_row_says_held(valkey_store_minimal: ValkeyVectorStore) -> None:  # noqa: F811
    fact = MemoryItem(id="f1", type="fact", content="You eat fish", tenant_id="acme", scope_type="principal",
                      fact=FactRecord(source=FactSource.INFERRED, kind=FactKind.PREFERENCE, conflicts_with=["f0"]))
    assert valkey_store_minimal._memory_item_to_mapping(fact, b"v")[b"fact_state"] == b"held"


def test_a_hit_carries_its_time(valkey_store_minimal: ValkeyVectorStore) -> None:  # noqa: F811
    store = valkey_store_minimal
    store._embed_text = lambda t: [0.0] * 384  # type: ignore[assignment]
    reply = [1, b"unit:memvec:x1", [
        b"memory_id", b"x1", b"tenant_id", b"acme", b"principal_id", b"ada", b"project_id", b"default",
        b"conversation_id", b"conv-a", b"scope_type", b"conversation", b"memory_type", b"exchange",
        b"agent_id", b"none", b"metadata_json", json.dumps({"scope_id": None}).encode(),
        b"created_at", b"2026-10-01T12:00:00+00:00", b"at", b"1790000000.250", b"vector_distance", b"0.2",
    ]]
    sent = []

    def _execute(*args: object, **kwargs: object) -> object:
        if args and args[0] in ("FT.SEARCH", b"FT.SEARCH"):
            sent.append(args)
            return reply
        return b"OK"

    store._redis.execute_command.side_effect = _execute
    [hit] = store.query("boat", top_k=5, tenant_id="acme", principal_id="ada", memory_types=["exchange"],
                        at_from=1.0)
    assert hit.type == "exchange" and hit.metadata["at"] == 1790000000.25
    assert "@memory_type:{exchange}" in sent[0][2] and "@at:[1.000 +inf]" in sent[0][2]
