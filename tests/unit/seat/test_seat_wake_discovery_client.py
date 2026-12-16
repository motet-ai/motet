"""
Motet - Discovery store Valkey client across a seat wake

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    A worker seat reaches Valkey through the gateway with its lease in
    ``MOTET_REDIS_URL``. A snapshot drops the Redis manager and each wake
    brings a new lease. The tenant ``FunctionDiscoveryVectorStore`` outlives
    the snapshot (it is built at claim), so it and its vector retriever must
    reach Valkey with the wake's lease, not the one they were built under.
    These tests run the real manager through the snapshot reset and the
    wake's ``_apply_wake_network`` and read the credentials off the client
    each side resolves. No socket is opened.

Dependencies:
    - pytest
    - motet.core.distributed.redis_manager: the manager and its snapshot reset
    - motet.core.seat.entry: ``_apply_wake_network`` (the wake's Redis URL)
    - motet.core.tools.function_discovery_vector_store / fd_vector_retriever

Usage:
    pytest tests/unit/seat/test_seat_wake_discovery_client.py -q

Notes:
    - ``redis_manager._redis_manager`` is reset through monkeypatch, so the
      managers built against the fake gateway never outlive the test.
    - The seat conftest restores ``os.environ`` after each test.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

GATEWAY = "redis://core_2f7a7bf9:{lease}@10.99.0.1:6390/0"


def _password(client: Any) -> str:
    return str(client.connection_pool.connection_kwargs.get("password"))


def _tenant_store(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The claimed seat's tenant store with its retriever, built without touching Valkey."""
    from motet.core.tools import fd_vector_retriever
    from motet.core.tools.function_discovery_vector_store import FunctionDiscoveryVectorStore

    monkeypatch.setattr(fd_vector_retriever._ValkeyVectorRetriever, "_ensure_index", lambda self: None)
    store = FunctionDiscoveryVectorStore.__new__(FunctionDiscoveryVectorStore)
    store.tenant_id = "acme"
    store._redis_client = None
    store._valkey_index_name = "imf_function_discovery_idx_acme"
    store._valkey_key_prefix = "acme:fd:"
    store.embedding_model = "google/embeddinggemma-2"
    store._embedding_fn = lambda _text: [0.0]
    store._query_embedding_fn = None
    store._embedding_dim = 1
    store._initialize_hybrid_retriever()
    return store


def _retriever_client(store: Any) -> Any:
    """The client the retriever's next Valkey call runs on (off a command portal: the sync one)."""
    return store._hybrid_retriever._search_client().call(lambda client: client)


def test_a_wake_rebinds_the_discovery_stores_valkey_client(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed import redis_manager
    from motet.core.seat import entry

    monkeypatch.setattr(redis_manager, "_redis_manager", None)
    monkeypatch.delenv("MOTET_VALKEY_CLIENT", raising=False)
    monkeypatch.setenv("MOTET_REDIS_URL", GATEWAY.format(lease="lease-before-hibernate"))
    monkeypatch.setattr(entry, "_log", lambda _line: None)
    monkeypatch.setattr(entry, "_warm_stack", None)

    store = _tenant_store(monkeypatch)
    before = store._valkey()
    assert _password(before) == "lease-before-hibernate"
    assert _password(_retriever_client(store)) == "lease-before-hibernate"

    # Quiesce: the registered reset drops the manager. Wake: a new lease in the gateway URL.
    assert asyncio.run(redis_manager._drop_for_snapshot()) is True
    entry._apply_wake_network({"redis_url": GATEWAY.format(lease="lease-this-wake")})

    # A client kept across the wake would still log in with the old lease (the gateway refuses it).
    assert _password(before) == "lease-before-hibernate"
    after = store._valkey()
    assert after is not before
    assert _password(after) == "lease-this-wake"
    assert _password(_retriever_client(store)) == "lease-this-wake"


def test_the_shared_manifest_read_after_a_wake_goes_to_the_wakes_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """``adopt_published_catalog`` (a deploy's discovery notice) reads with the client the manager hands out now."""
    from motet.core.distributed import redis_manager

    reads: list = []

    class _Client:
        def __init__(self, lease: str) -> None:
            self.lease = lease

        def get(self, key: str) -> None:
            reads.append((self.lease, key))
            return None

    current = {"client": _Client("lease-before-hibernate")}
    monkeypatch.setattr(redis_manager, "get_sync_redis_client", lambda client_id="default": current["client"])
    store = _tenant_store(monkeypatch)
    store._shared_manifest_key = "acme:function_discovery:manifest"

    store._read_shared_manifest_raw_blocking()
    current["client"] = _Client("lease-this-wake")
    store._read_shared_manifest_raw_blocking()

    assert reads == [
        ("lease-before-hibernate", "acme:function_discovery:manifest"),
        ("lease-this-wake", "acme:function_discovery:manifest"),
    ]
