import pytest
"""
Motet - Catalog Publisher Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Source-owned function-discovery catalog publication.
    publish_source_snapshot writes new documents before removing stale
    ones, skips unchanged hashes, rejects a stale source revision and
    removes only its own source's rows; adopt_published_catalog loads the
    index without embedding; inferred_source_id backfills a source id from
    a doc id; MCP
    descriptors use canonical mcp.server_id.tool_name names and take the
    server's title as the row label unless the service config names one;
    descriptors_to_items builds command items without a local registry;
    open_discovery_store uses the sibling embedding client.

Dependencies:
    - motet.core.tools.catalog_publisher: descriptor_hash,
      embedding_input_hash, mcp_descriptors_from_listed_tools,
      descriptors_to_items, open_discovery_store
    - motet.core.tools.function_discovery_vector_store
      .FunctionDiscoveryVectorStore, built with __new__ over a
      _DummyHybridRetriever that records add / remove batches
    - motet.core.types.MemoryItem

Usage:
    pytest tests/unit/tools/test_catalog_publisher.py -q

Notes:
    - _store bypasses the constructor: no embedding model, no disk, manifest
      saves are no-ops; _id_to_entry is the catalog state under test.
    - The sibling-client test sets MOTET_EMBEDDING_TOPOLOGY and
      MOTET_EMBEDDING_ENDPOINT and patches the store class to capture the
      kwargs open_discovery_store builds it with.
"""

from typing import Any, Dict, Optional

from pydantic import BaseModel, ConfigDict, Field

from motet.core.tools.catalog_publisher import (
    descriptor_hash,
    embedding_input_hash,
    mcp_descriptors_from_listed_tools,
)
from motet.core.tools.function_discovery_vector_store import FunctionDiscoveryVectorStore
from motet.core.types import MemoryItem


class _ListedToolModel(BaseModel):
    """A tool as a pydantic model with MCP's camelCase alias: what ``model_dump(by_alias=True)`` callers hand over."""

    model_config = ConfigDict(populate_by_name=True)

    name: str
    description: str = ""
    input_schema: Dict[str, Any] = Field(default_factory=dict, alias="inputSchema")
    title: Optional[str] = None


class _DummyHybridRetriever:
    def __init__(self):
        self.removed_batches = []
        self.added_batches = []

    def remove_documents_batch(self, doc_ids):
        self.removed_batches.append(list(doc_ids))

    def add_documents_batch(self, documents, *, doc_ids, mode):
        self.added_batches.append({"documents": list(documents), "doc_ids": list(doc_ids)})


def _store(*, tenant_id="acme"):
    store = FunctionDiscoveryVectorStore.__new__(FunctionDiscoveryVectorStore)
    store.tenant_id = tenant_id
    store._initialized = True
    store._index_version = 0
    store._id_to_entry = {}
    store._removed_doc_ids = set()
    store._hybrid_retriever = _DummyHybridRetriever()
    store.embedding_model = "test-model"
    store._embedding_dim = 8
    store._save_manifest = lambda *args, **kwargs: None  # type: ignore[method-assign]
    return store


def _item(doc_id: str, content: str) -> MemoryItem:
    return MemoryItem(
        id=doc_id,
        type="function_discovery",
        content=content,
        tags=[],
        metadata={"type": "tool", "tool_name": doc_id.split(":", 1)[-1]},
    )


def test_publish_source_snapshot_writes_before_remove_and_skips_same_hashes():
    store = _store()
    doc = "tool:mcp.weather.get"
    item = _item(doc, "weather get forecast")
    entry = {
        "origin": "tenant",
        "source_id": "bundle:weather",
        "source_revision": 1,
        "descriptor_hash": "d1",
        "embedding_hash": "e1",
    }
    stats = store.publish_source_snapshot(
        source_id="bundle:weather",
        revision=1,
        items={doc: item},
        entries={doc: entry},
    )
    assert stats["added"] == 1
    assert store._hybrid_retriever.added_batches
    assert store._id_to_entry[doc]["source_id"] == "bundle:weather"

    store._hybrid_retriever.added_batches.clear()
    stats = store.publish_source_snapshot(
        source_id="bundle:weather",
        revision=2,
        items={doc: item},
        entries={doc: {**entry, "source_revision": 2}},
    )
    assert stats["unchanged"] == 1
    assert store._hybrid_retriever.added_batches == []
    assert store._id_to_entry[doc]["source_revision"] == 2


def test_publish_source_snapshot_rejects_stale_revision():
    store = _store()
    doc = "tool:mcp.weather.get"
    store._id_to_entry[doc] = {
        "origin": "tenant",
        "source_id": "bundle:weather",
        "source_revision": 5,
        "descriptor_hash": "d1",
        "embedding_hash": "e1",
    }
    stats = store.publish_source_snapshot(
        source_id="bundle:weather",
        revision=3,
        items={},
        entries={},
    )
    assert stats["rejected"] == 1
    assert doc in store._id_to_entry


def test_publish_source_snapshot_removes_only_that_source():
    store = _store()
    store._id_to_entry = {
        "tool:mcp.weather.get": {"origin": "tenant", "source_id": "bundle:weather", "source_revision": 1},
        "tool:mcp.slack.post": {"origin": "tenant", "source_id": "bundle:slack", "source_revision": 1},
        "tool:core.help": {"origin": "platform"},
    }
    stats = store.publish_source_snapshot(
        source_id="bundle:weather",
        revision=2,
        items={},
        entries={},
    )
    assert stats["removed"] == 1
    assert "tool:mcp.weather.get" not in store._id_to_entry
    assert "tool:mcp.slack.post" in store._id_to_entry
    assert "tool:core.help" in store._id_to_entry


def test_adopt_published_catalog_does_not_embed(monkeypatch):
    store = _store()
    called = {"n": 0}

    def _load(**kwargs):  # the loader takes the shared payload it was handed
        called["n"] += 1
        store._initialized = True
        return True

    monkeypatch.setattr(store, "_load_existing_index", _load)
    assert store.adopt_published_catalog() == "adopted"
    assert called["n"] == 1
    assert store._hybrid_retriever.added_batches == []


def test_inferred_source_id_backfill():
    assert FunctionDiscoveryVectorStore.inferred_source_id("tool:mcp.playwright.navigate", tenant_id="acme") == "bundle:playwright"
    assert FunctionDiscoveryVectorStore.inferred_source_id("tool:calc.add", tenant_id="acme") == "bundle:calc"
    assert FunctionDiscoveryVectorStore.inferred_source_id("workflow:acme:user.mine", tenant_id="acme") == "user_workflow:user.mine"
    assert FunctionDiscoveryVectorStore.inferred_source_id("tool:core.help", tenant_id="acme") == "platform"
    assert FunctionDiscoveryVectorStore.inferred_source_id("tool:motet_admin.get_worker_summary", tenant_id="acme") == "platform"
    assert FunctionDiscoveryVectorStore.inferred_source_id("tool:calc.brief.run", tenant_id="acme") == "bundle:calc"
    assert FunctionDiscoveryVectorStore.inferred_source_id("command:sales.lookup", tenant_id="acme") == "bundle:sales"
    assert FunctionDiscoveryVectorStore.inferred_source_id("workflow:research", tenant_id="acme") == "platform"
    assert FunctionDiscoveryVectorStore.inferred_source_id("skill:calc.pdf", tenant_id="acme") == "bundle:calc"
    assert FunctionDiscoveryVectorStore.inferred_source_id("tool:bare", tenant_id="acme") is None


def test_a_bundle_docs_source_is_the_bundle_serving_it_in_the_stores_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    """The platform publishes every tenant's sources: a name is looked up in that tenant's catalog."""
    from motet.core.bundles import bundle_names

    monkeypatch.setattr(bundle_names, "_read", lambda tenant_id: {"calc.add": "calc-tools"} if tenant_id == "acme" else {})
    bundle_names.invalidate()

    assert FunctionDiscoveryVectorStore.inferred_source_id("tool:calc.add", tenant_id="acme") == "bundle:calc-tools"
    assert FunctionDiscoveryVectorStore.inferred_source_id("tool:calc.add", tenant_id="globex") is None


def test_mcp_descriptors_use_canonical_names():
    tools = [{"name": "browser_navigate", "description": "Go", "inputSchema": {"type": "object"}}]
    out = mcp_descriptors_from_listed_tools("playwright", tools)
    assert out[0]["name"] == "mcp.playwright.browser_navigate"
    assert out[0]["kind"] == "tool"
    assert descriptor_hash(out[0]) == descriptor_hash(dict(out[0]))
    assert embedding_input_hash("text", model="m", dim=8) != embedding_input_hash("text", model="m", dim=16)


def test_descriptors_to_items_builds_command_without_local_registry():
    from motet.core.tools.catalog_publisher import descriptors_to_items

    store = _store()
    items, entries = descriptors_to_items(
        store,
        [
            {
                "kind": "command",
                "name": "hello-world.hello_world",
                "description": "Return a greeting message.",
                "schema": {
                    "properties": {
                        "name": {"description": "Name to greet"},
                        "shout": {"description": "Uppercase the greeting if true"},
                    }
                },
                "scope_keys": ["*:*:*:*"],
            }
        ],
        source_id="bundle:hello-world",
        source_revision=1,
    )
    doc_id = "command:hello-world.hello_world"
    assert doc_id in items
    assert "greeting" in items[doc_id].content
    assert "name: Name to greet" in items[doc_id].content
    assert entries[doc_id]["source_id"] == "bundle:hello-world"
    assert entries[doc_id]["type"] == "command"


def test_descriptors_to_items_builds_a_skill_from_its_description():
    from motet.core.tools.catalog_publisher import descriptors_to_items

    items, entries = descriptors_to_items(
        _store(),
        [{"kind": "skill", "name": "docs.pdf", "title": "pdf", "description": "Read and fill PDF forms.",
          "scope_keys": ["*:*:*:*"]}],
        source_id="bundle:docs",
        source_revision=2,
    )
    assert items["skill:docs.pdf"].content == "Read and fill PDF forms."
    entry = entries["skill:docs.pdf"]
    assert (entry["type"], entry["skill_id"], entry["skill_name"]) == ("skill", "docs.pdf", "pdf")
    assert entry["source_id"] == "bundle:docs" and entry["source_revision"] == 2 and entry["origin"] == "tenant"


def test_open_discovery_store_uses_sibling_embedding_client(monkeypatch):
    from motet.core.embedding.client import HttpEmbeddingServiceClient
    from motet.core.tools.catalog_publisher import open_discovery_store

    monkeypatch.setenv("MOTET_EMBEDDING_TOPOLOGY", "sibling")
    monkeypatch.setenv("MOTET_EMBEDDING_ENDPOINT", "http://embedding-server:8091")
    monkeypatch.setattr(
        "motet.core.embedding.client.HttpEmbeddingServiceClient.get_embedding_dimension",
        lambda self, model=None: 384,
    )

    created: dict = {}

    class _FakeStore:
        def __init__(self, **kwargs):
            created["kwargs"] = kwargs

        def _load_existing_index(self):
            return True

    monkeypatch.setattr(
        "motet.core.tools.function_discovery_vector_store.FunctionDiscoveryVectorStore",
        _FakeStore,
    )
    store = open_discovery_store("acme")
    assert store is not None
    service = created["kwargs"]["embedding_fn"].__self__
    assert isinstance(service._backend, HttpEmbeddingServiceClient)
    assert created["kwargs"]["tenant_id"] == "acme"


def test_mcp_descriptors_from_tool_models_keep_the_input_schema_as_mcp_spells_it():
    """A tool model dumped without aliases gives input_schema, which the exporter does not read."""
    from motet.core.tools.catalog_publisher import mcp_descriptors_from_listed_tools

    tool = _ListedToolModel(name="echo", description="Echo", inputSchema={"type": "object", "properties": {"m": {}}})
    (descriptor,) = mcp_descriptors_from_listed_tools("everything_http_test", [tool])
    assert descriptor["name"] == "mcp.everything_http_test.echo"
    assert descriptor["schema"]["inputSchema"]["properties"] == {"m": {}}
    assert "input_schema" not in descriptor["schema"]


def test_mcp_descriptors_label_a_tool_with_the_server_title_unless_the_config_names_one():
    from motet.core.mcp.transports.base import mcp_tool_title
    from motet.core.tools.catalog_publisher import mcp_descriptors_from_listed_tools

    listed = [
        {"name": "get_forecast", "title": "Get weather forecast", "inputSchema": {}},
        {"name": "list_alerts", "annotations": {"title": "List weather alerts"}, "inputSchema": {}},
        {"name": "bad_title", "title": "<b>Loud</b>", "inputSchema": {}},
        {"name": "untitled", "inputSchema": {}},
        {"name": "configured", "title": "Configured tool", "inputSchema": {}},
    ]
    config = {"default": {"observation_clip": "head"}, "tools": {"configured": {"activity": "Checking the weather"}}}
    models = [_ListedToolModel(name=tool["name"], title=mcp_tool_title(tool), inputSchema=tool.get("inputSchema", {}))
              for tool in listed]
    for tools in (listed, models):
        labels = {
            d["name"].rsplit(".", 1)[1]: d["presentation"].get("activity")
            for d in mcp_descriptors_from_listed_tools("weather", tools, presentation_config=config)
        }
        assert labels == {
            "get_forecast": "Get weather forecast",
            "list_alerts": "List weather alerts",
            "bad_title": None,
            "untitled": None,
            "configured": "Checking the weather",
        }
    assert models[1].title == "List weather alerts" and models[3].title is None


@pytest.fixture(autouse=True)
def _installed_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """The installed catalog these tests route by: which bundle serves each name."""
    from tests.fixtures.bundle_names import serve_names

    serve_names(monkeypatch, {'calc.add': 'calc', 'calc.brief.run': 'calc', 'sales.lookup': 'sales', 'calc.pdf': 'calc'})
