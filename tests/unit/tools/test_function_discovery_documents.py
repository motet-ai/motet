"""
Unit tests for function discovery documents and search.

Validates document building (tool and skill items, scope keys, user-workflow
doc ids), the Valkey retriever's command shape and embedding, and that search
honors scope keys and filters kinds before cutting the fused list.
"""

from types import SimpleNamespace

from motet.core.registry import RegistryScope, ScopeGrant
from motet.core.tools.function_discovery_vector_store import FunctionDiscoveryVectorStore
from motet.core.tools.fd_vector_retriever import _ValkeyVectorRetriever


class _DummyHybridRetriever:
    def __init__(self, query_result=None):
        self.removed_batches = []
        self.added_batches = []
        self.query_result = query_result or {"ids": [[]], "distances": [[]]}

    def remove_documents_batch(self, doc_ids):
        self.removed_batches.append(list(doc_ids))

    def add_documents_batch(self, documents, *, doc_ids, mode):
        self.added_batches.append(
            {
                "documents": list(documents),
                "doc_ids": list(doc_ids),
                "mode": mode,
            }
        )

    def query(self, **_kwargs):
        return self.query_result


class _DummyRedis:
    def __init__(self):
        self.commands = []
        self.hashes = {}

    def execute_command(self, *args):
        self.commands.append(args)
        if args[0] == "FT.INFO":
            return ["index_name", args[1]]
        if args[0] == "FT.SEARCH":
            return [0]
        return None

    def hset(self, key, mapping):
        self.hashes[key] = mapping

    def scan(self, cursor=0, match=None, count=None):
        return 0, []


class _DummyToolRegistry:
    def __init__(self, tools, scopes=None):
        self._tools = dict(tools)
        self._scopes = dict(scopes or {})

    def list(self):
        return self._tools

    def list_items(self):
        return self._tools

    def get_scope(self, name):
        return self._scopes.get(name)


def _build_store():
    store = FunctionDiscoveryVectorStore.__new__(FunctionDiscoveryVectorStore)
    store._initialized = True
    store._index_version = 0
    store._id_to_entry = {}
    # Removals are tracked so the shared-manifest merge does not resurrect them
    # (#156); __init__ is bypassed here, so seed it explicitly.
    store._removed_doc_ids = set()
    store._hybrid_retriever = _DummyHybridRetriever()
    return store


def _tool(name: str, description: str):
    return SimpleNamespace(
        description=description,
        category="general",
        keywords=[],
        tool_schema=None,
        name=name,
    )


def _workflow(workflow_id: str, name: str, description: str):
    return SimpleNamespace(
        workflow_id=workflow_id,
        name=name,
        description=description,
        use_for=["tool"],
        is_used_for_tool=lambda: True,
    )


def test_search_functions_filters_by_scope_keys():
    store = _build_store()
    store._hybrid_retriever = _DummyHybridRetriever(
        query_result={
            "ids": [["tool:core.allowed", "tool:core.denied"]],
            "distances": [[0.1, 0.2]],
        }
    )
    store._id_to_entry = {
        "tool:core.allowed": {
            "type": "tool",
            "tool_name": "core.allowed",
            "scope_keys": ["tenant-a:*:*:*"],
            "content_hash": "x",
        },
        "tool:core.denied": {
            "type": "tool",
            "tool_name": "core.denied",
            "scope_keys": ["tenant-b:*:*:*"],
            "content_hash": "y",
        },
    }

    results = store.search_functions(
        query="allowed tools",
        top_k=5,
        search_types=["tool"],
        tenant_id="tenant-a",
        project_id="prod",
        role="admin",
        principal_id="user-1",
    )

    assert len(results) == 1
    assert results[0]["name"] == "core.allowed"


def test_a_kind_is_filtered_before_the_fused_list_is_cut():
    """A skill ranked under many tools still comes back when the search asks for skills only."""
    tools = [f"tool:core.t{i}" for i in range(40)]
    store = _build_store()
    store._hybrid_retriever = _DummyHybridRetriever(
        query_result={"ids": [tools + ["skill:acme.pdf"]], "distances": [[0.1] * 41]}
    )
    store._id_to_entry = {doc_id: {"type": "tool", "tool_name": doc_id[5:], "content_hash": doc_id} for doc_id in tools}
    store._id_to_entry["skill:acme.pdf"] = {
        "type": "skill", "skill_id": "acme.pdf", "skill_name": "pdf", "description": "Read and fill PDF forms.",
        "content_hash": "s",
    }

    results = store.search_functions(query="zzz", top_k=3, search_types=["skill"], tenant_id="acme")

    assert [(r["type"], r["name"], r["skill_id"]) for r in results] == [("skill", "acme.pdf", "acme.pdf")]


def test_build_skill_item_embeds_the_description():
    store = _build_store()
    store.tenant_id = None
    doc_id, item, entry = store._build_skill_item(
        "acme.pdf", skill_name="pdf", description="Read and fill PDF forms.", scope_keys=["*:*:*:*"]
    )
    assert doc_id == "skill:acme.pdf" and item.content == "Read and fill PDF forms."
    assert entry["type"] == "skill" and entry["skill_name"] == "pdf" and entry["skill_id"] == "acme.pdf"
    assert "pdf" in store._entry_searchable_text(entry).split()


def test_build_tool_item_indexes_core_handoff():
    """core.handoff is in the tool catalog; the handler is the grant, not a denylist."""
    store = _build_store()
    item = store._build_tool_item(
        "core.handoff",
        _tool("core.handoff", "Delegate this turn to one configured teammate agent."),
        record_entry=False,
    )
    assert item is not None
    assert item.metadata["tool_name"] == "core.handoff"


def test_build_tool_item_includes_scope_keys_from_registry():
    store = _build_store()
    tool_name = "core.scoped_tool"
    scoped_registry = _DummyToolRegistry(
        {tool_name: _tool(tool_name, "Scoped tool")},
        scopes={
            tool_name: RegistryScope(
                namespace="core",
                grants=[ScopeGrant(tenant_id="tenant-a", role="admin")],
            )
        },
    )

    item = store._build_tool_item(
        tool_name,
        scoped_registry.list_items()[tool_name],
        record_entry=False,
        scope_keys=store._resolve_tool_scope_keys(scoped_registry, tool_name),
    )
    assert item is not None
    assert item.metadata.get("scope_keys") == ["tenant-a:*:admin:*"]


def test_unscoped_tool_resolves_to_wildcard_scope():
    store = _build_store()
    registry = _DummyToolRegistry({"core.open_tool": _tool("core.open_tool", "Open tool")})
    assert store._resolve_tool_scope_keys(registry, "core.open_tool") == ["*:*:*:*"]


class _BrokenScopeRegistry(_DummyToolRegistry):
    def get_scope(self, name):
        raise RuntimeError("scope store unreadable")


def test_failed_scope_lookup_is_unresolved_not_wildcard():
    """A failed scope lookup is not read as "visible to every tenant" (fails closed)."""
    store = _build_store()
    registry = _BrokenScopeRegistry({"core.scoped_tool": _tool("core.scoped_tool", "Scoped")})
    assert store._resolve_tool_scope_keys(registry, "core.scoped_tool") is None
    assert store._resolve_workflow_scope_keys(registry, "some_workflow") is None


def test_failed_command_scope_lookup_is_unresolved(monkeypatch):
    import sys

    def _boom(_name):
        raise RuntimeError("registry broken")

    monkeypatch.setattr(sys.modules["motet.core.commands.command_type_registry"], "command_type_registry",
                        SimpleNamespace(get_scope=_boom))
    assert _build_store()._resolve_command_scope_keys("core.help") is None


def test_valkey_knn_command_shape_excludes_sortby():
    retriever = _ValkeyVectorRetriever.__new__(_ValkeyVectorRetriever)
    retriever._index_name = "imf_function_discovery_idx"
    args = retriever._build_knn_search_command(n_results=10, vec_bytes=b"abc")

    assert args[0] == "FT.SEARCH"
    assert args[1] == "imf_function_discovery_idx"
    assert "KNN 10" in args[2]
    assert "SORTBY" not in args
    assert args[-2:] == ["DIALECT", "2"]


def test_valkey_retriever_uses_injected_embedding_fn_for_indexing_and_query():
    calls = []

    def embed(text):
        calls.append(text)
        return [1.0, 2.0, 3.0]

    redis = _DummyRedis()
    retriever = _ValkeyVectorRetriever(
        redis_client=redis,
        index_name="idx",
        key_prefix="fd:",
        embedding_fn=embed,
        query_embedding_fn=embed,
        dim=3,
    )

    retriever.add_documents_batch(
        ["first doc", "second doc"],
        doc_ids=["doc-1", "doc-2"],
    )
    result = retriever.query(query_texts=["search text"], n_results=5)

    assert calls == ["first doc", "second doc", "search text"]
    assert sorted(redis.hashes) == ["fd:doc-1", "fd:doc-2"]
    assert len(redis.hashes["fd:doc-1"]["embedding"]) == 12
    assert result == {"ids": [[]], "distances": [[]]}


def test_user_workflow_discovery_doc_id_is_tenant_qualified():
    store = _build_store()
    wf_a = _workflow("user.alice.weekly_brief", "Weekly", "ops brief")
    wf_a.metadata = {"tenant_id": "acme"}
    wf_b = _workflow("user.alice.weekly_brief", "Weekly", "finance brief")
    wf_b.metadata = {"tenant_id": "beta"}

    doc_a, _item_a, entry_a = store._build_workflow_item(
        wf_a, tenant_id="acme", scope_keys=["acme:*:*:*"]
    )
    doc_b, _item_b, entry_b = store._build_workflow_item(
        wf_b, tenant_id="beta", scope_keys=["beta:*:*:*"]
    )

    assert doc_a == "workflow:acme:user.alice.weekly_brief"
    assert doc_b == "workflow:beta:user.alice.weekly_brief"
    assert doc_a != doc_b
    assert entry_a["workflow_function_name"] == "workflow_user.alice.weekly_brief"
    assert entry_b["workflow_function_name"] == "workflow_user.alice.weekly_brief"
    assert entry_a["tenant_id"] == "acme"
    assert entry_b["tenant_id"] == "beta"


