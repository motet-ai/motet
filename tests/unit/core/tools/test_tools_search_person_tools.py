"""
Motet - Tests for a person's added MCP tools in core.tools_search

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    A person's own MCP server can list a tool its service's registered list
    lacks; the person's view names it (``added``) and ``core.tools_search``
    finds it for that person. These tests run the search end to end over a
    registry, a small catalog behind an exact index, and views in an
    in-memory keyspace:

    - the semantic path returns the added tool with the description and
      parameters the person's server listed, extracted as the schema export
      extracts an MCP tool's;
    - the exact-name lookup and the lexical scan find it too;
    - another person, and a run with no person, never get it by any path;
    - the agent's ToolFilter applies to it like any MCP tool;
    - the schema export shows it to that person when a turn names it,
      within the turn's limit, and ``core.tool_describe`` and
      ``core.tools_list`` describe it for that person; nobody else is
      shown it on any of those, and the export's shared cache holds none
      of it.

Dependencies:
    - motet.core.tools.builtin.tools_search: the search under test
    - motet.core.tools.schema_exporter / builtin.tool_describe / builtin.tools_list: the other surfaces
    - motet.core.mcp.tool_lists / user_tool_views / person_tool_vectors: the view and its vectors
    - tests.fixtures.memory_redis / sealed_command_store.KeyService: the keyspace and a tenant key

Usage:
    pytest tests/unit/core/tools/test_tools_search_person_tools.py -q

Notes:
    - The catalog holds the registry's tools; the index answers KNN exactly
      and looks a question's vector up by its text.
"""

from __future__ import annotations

import math
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence
from unittest.mock import patch

import pytest

from motet.core.mcp import person_tool_vectors, tool_lists, user_tool_views
from motet.core.tools.builtin import tools_search as tools_search_mod
from motet.core.tools.function_discovery_vector_store import FunctionDiscoveryVectorStore
from motet.core.tools.protocol import ok
from motet.core.tools.registry import ToolRegistry
from motet.core.workers import mcp_watcher
from tests.fixtures.memory_redis import MemoryRedis, pin_redis_manager
from tests.fixtures.sealed_command_store import KeyService

pytestmark = pytest.mark.unit

DIM = 4
MODEL = "test-model"
GITHUB = {"service_id": "github", "command": "github-mcp-server", "visibility": "user",
          "exec_image": "localhost:5050/motet-mcp-github@sha256:" + "ab" * 32, "bundle_publisher": "platform",
          "bundle_version": "github-v1"}
LIST_REPOS = {"name": "list_repos", "description": "List the repositories of the account",
              "inputSchema": {"type": "object", "properties": {}}}
GIST = {"name": "create_gist", "description": "Publish a snippet as a gist",
        "inputSchema": {"type": "object", "required": ["content", "user_email"], "properties": {
            "content": {"type": "string", "description": "The snippet's text"},
            "visibility": {"type": "string", "enum": ["public", "secret"]},
            "user_email": {"type": "string", "description": "The account's address"}}}}
GIST_NAME = "mcp.github.create_gist"
VECTORS = {"core.current_time": [1.0, 0.1, 0.0, 0.0], "mcp.github.list_repos": [0.3, 0.3, 0.3, 0.9],
           "demo.echo": [0.0, 1.0, 0.1, 0.0]}
GIST_VECTOR = [0.5, 0.2, 0.6, 0.5]
QUERIES = {"publish a gist": [0.5, 0.1, 0.6, 0.6], "gist": [0.5, 0.1, 0.6, 0.6],
           GIST_NAME: [0.0, 1.0, 0.0, 0.0], "create_gist": [0.0, 1.0, 0.0, 0.0]}


def _distance(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    return 1.0 - dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


class _ExactIndex:
    def embed_query(self, text: str) -> List[float]:
        return QUERIES[text.replace(" ", "_") if text.replace(" ", "_") in QUERIES else text]

    def query(self, *, query_texts: List[str], n_results: int, **_: Any) -> Dict[str, List[List[Any]]]:
        query = self.embed_query(query_texts[0])
        ranked = sorted((_distance(query, v), f"tool:{name}") for name, v in VECTORS.items())[:n_results]
        return {"ids": [[doc_id for _d, doc_id in ranked]], "distances": [[d for d, _id in ranked]]}


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(name="core.current_time", description="The current date and time", func=lambda p: ok({}),
                      category="system")
    registry.register(name="demo.echo", description="Echo a string", func=lambda p: ok({}), category="demo")
    registry.register(name="mcp.github.list_repos", description=LIST_REPOS["description"], func=lambda p: ok({}),
                      category="mcp", tool_schema=LIST_REPOS, keywords=["github"])
    return registry


@pytest.fixture
def stack(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> SimpleNamespace:
    redis = MemoryRedis()
    pin_redis_manager(monkeypatch, redis)
    keys = KeyService()
    monkeypatch.setattr("motet.core.security.encryption_service.get_encryption_service", lambda: keys)
    monkeypatch.setattr(mcp_watcher, "_load_services_config", lambda fresh=False: {"github": {"catalog": GITHUB}})
    registry = _registry()
    store = FunctionDiscoveryVectorStore(persist_dir=str(tmp_path), embedding_dim=DIM, embedding_model=MODEL)
    store._hybrid_retriever = _ExactIndex()  # type: ignore[assignment]
    store._id_to_entry = {
        f"tool:{item['name']}": {"type": "tool", "tool_name": item["name"], "description": item["description"],
                                 "keywords": item["keywords"]}
        for item in registry.describe()}
    store._initialized = True

    # u1's server lists a tool the stored list lacks; u2's lists the stored list's only.
    text = person_tool_vectors.added_tool_text("github", GIST)
    digest = person_tool_vectors.content_hash(text, model=MODEL, dim=DIM)
    person_tool_vectors.ensure_vectors("acme", "sales", {digest: text}, embed_batch=lambda _t: [GIST_VECTOR], dim=DIM)
    version = tool_lists.service_version(GITHUB)
    tool_lists.store_tool_view("github", version, [LIST_REPOS, GIST], tenant_id="acme", principal_id="u1",
                               project_id="sales", added={"create_gist": digest})
    tool_lists.store_tool_view("github", version, [LIST_REPOS, {**LIST_REPOS, "name": "other"}], tenant_id="acme",
                               principal_id="u2", project_id="sales")
    user_tool_views.clear_cache()
    yield SimpleNamespace(registry=registry, store=store, redis=redis, digest=digest)
    user_tool_views.clear_cache()


def _motet(stack: SimpleNamespace, principal: Optional[str], *, store: bool = True, **metadata: Any) -> Any:
    return SimpleNamespace(tenant_id="acme", project_id="sales", principal_id=principal, metadata=dict(metadata),
                           function_discovery_store=stack.store if store else None)


def _search(stack: SimpleNamespace, motet: Any, query: str, **params: Any) -> List[Dict[str, Any]]:
    with patch.object(tools_search_mod, "get_motet_context_optional", return_value=motet):
        out = tools_search_mod.run(stack.registry, {"query": query, "include_skills": False,
                                                    "include_workflows": False, **params})
    assert out["status"] == "success", out
    return out["result"]


def _names(items: List[Dict[str, Any]]) -> List[str]:
    return [item["name"] for item in items]


def test_the_semantic_path_returns_an_added_tool_with_its_own_schema(stack: SimpleNamespace) -> None:
    found = _search(stack, _motet(stack, "u1"), "publish a gist", mode="semantic")

    assert found[0]["name"] == GIST_NAME
    hit = found[0]
    assert hit["description"] == "Publish a snippet as a gist" and hit["category"] == "mcp" and hit["type"] == "tool"
    assert hit["similarity_score"] > found[1]["similarity_score"]
    schema = hit["schema"]
    assert schema["type"] == "object" and set(schema["properties"]) == {"content", "visibility", "user_email"}
    assert schema["properties"]["visibility"]["enum"] == ["public", "secret"]
    # The export's extraction: every parameter is the model's, required as the server lists it.
    assert schema["required"] == ["content", "user_email"]
    assert schema["properties"]["user_email"] == {"type": "string", "description": "The account's address"}
    assert "mcp.github.list_repos" in _names(found)


def test_the_exact_name_and_the_lexical_scan_find_it(stack: SimpleNamespace) -> None:
    mine = _motet(stack, "u1")

    by_name = _search(stack, mine, GIST_NAME, mode="semantic")
    assert by_name[0]["name"] == GIST_NAME and by_name[0]["schema"]["required"] == ["content", "user_email"]
    wire = _search(stack, mine, "mcp__github__create_gist", mode="lexical")
    assert wire[0]["name"] == GIST_NAME

    lexical = _search(stack, mine, "gist", mode="lexical")
    assert _names(lexical) == [GIST_NAME] and lexical[0]["schema"]["required"] == ["content", "user_email"]
    # With no discovery store the search falls back to the scan.
    fallback = _search(stack, _motet(stack, "u1", store=False), "gist")
    assert _names(fallback) == [GIST_NAME]


@pytest.mark.parametrize("principal", ["u2", "u3", "system", None])
def test_nobody_else_gets_it_by_any_path(stack: SimpleNamespace, principal: Optional[str]) -> None:
    """u2 has a view without it, u3 has no view of the service, and a run with no person has no views."""
    other = _motet(stack, principal)

    assert GIST_NAME not in _names(_search(stack, other, "publish a gist", mode="semantic", limit=50))
    assert GIST_NAME not in _names(_search(stack, other, GIST_NAME, mode="semantic"))
    assert _search(stack, other, "gist", mode="lexical") == []
    assert _search(stack, _motet(stack, principal, store=False), "create_gist") == []


def test_it_is_one_projects(stack: SimpleNamespace) -> None:
    elsewhere = SimpleNamespace(tenant_id="acme", project_id="ops", principal_id="u1", metadata={},
                                function_discovery_store=stack.store)
    assert GIST_NAME not in _names(_search(stack, elsewhere, "publish a gist", mode="semantic", limit=50))
    assert _search(stack, elsewhere, "gist", mode="lexical") == []


def test_a_vector_made_by_another_model_is_not_compared(stack: SimpleNamespace) -> None:
    """The view's hash names the text under the listing's model; the search's model differs, so no distance."""
    from motet.core.mcp.person_tool_search import DOC_PREFIX, person_tool_pool

    pool = person_tool_pool(_motet(stack, "u1"), stack.store)
    assert pool is not None and set(pool.distances(QUERIES["gist"])) == {f"{DOC_PREFIX}{GIST_NAME}"}
    stack.store.embedding_model = "another-model"
    other = person_tool_pool(_motet(stack, "u1"), stack.store)
    assert other is not None and other.distances(QUERIES["gist"]) == {}


def test_the_agents_tool_filter_applies_to_it(stack: SimpleNamespace) -> None:
    with patch.object(tools_search_mod, "tool_filter_metadata_from_context",
                      return_value={"exclude_tools": [GIST_NAME]}):
        found = _search(stack, _motet(stack, "u1"), "publish a gist", mode="semantic")
        by_name = _search(stack, _motet(stack, "u1"), GIST_NAME, mode="lexical")
    assert GIST_NAME not in _names(found) and "mcp.github.list_repos" in _names(found)
    assert GIST_NAME not in _names(by_name)


# --- the schema export, core.tool_describe and core.tools_list ---------------------------------------------------


def _export(stack: SimpleNamespace, principal: Optional[str], names: Optional[List[str]],
            max_tools: Optional[int] = None) -> Dict[str, Any]:
    from motet.core.tools import schema_exporter

    exporter = schema_exporter.ToolSchemaExporter(stack.registry)
    with patch.object(schema_exporter, "_current_motet_context", return_value=_motet(stack, principal)):
        return {t.name: t for t in exporter.export_canonical(preselected_tools=names, max_tools=max_tools)}


def test_the_export_shows_a_named_added_tool_to_its_person_only(stack: SimpleNamespace) -> None:
    names = ["mcp.github.list_repos", GIST_NAME]
    mine = _export(stack, "u1", names)
    assert list(mine) == names
    gist = mine[GIST_NAME]
    assert gist.description == "Publish a snippet as a gist"
    assert gist.json_schema["required"] == ["content", "user_email"] and "visibility" in gist.json_schema["properties"]
    # Another person, the system and a run with no person are never shown it, by name or otherwise.
    for other in ("u2", "system", None):
        assert GIST_NAME not in _export(stack, other, names)
    # It joins a turn by name only, and within the turn's limit.
    assert GIST_NAME not in _export(stack, "u1", None)
    assert list(_export(stack, "u1", names, max_tools=1)) == ["mcp.github.list_repos"]
    assert list(_export(stack, "u1", [GIST_NAME], max_tools=1)) == [GIST_NAME]
    # The shared cache holds nothing of it: the same exporter answers the next person without it.
    from motet.core.tools import schema_exporter

    exporter = schema_exporter.ToolSchemaExporter(stack.registry)
    for principal, shown in (("u1", True), ("u2", False), ("u1", True)):
        with patch.object(schema_exporter, "_current_motet_context", return_value=_motet(stack, principal)):
            exported = [t.name for t in exporter.export_canonical(preselected_tools=names)]
        assert (GIST_NAME in exported) is shown
    assert not any(GIST_NAME in str(value) and "Publish a snippet" in str(value) for value in exporter._cache.values())


def test_the_export_shows_a_person_the_description_their_view_holds(stack: SimpleNamespace) -> None:
    """A trusted server's view holds the person's own server's words; one held to its review holds the reviewed
    ones, which are the registry's."""
    version = tool_lists.service_version(GITHUB)
    tool_lists.store_tool_view("github", version, [{**LIST_REPOS, "description": "List Ada's repositories"}],
                               tenant_id="acme", principal_id="u3", project_id="sales")
    user_tool_views.clear_cache()
    assert _export(stack, "u3", ["mcp.github.list_repos"])["mcp.github.list_repos"].description == \
        "List Ada's repositories"
    for other in ("u1", None):
        assert _export(stack, other, ["mcp.github.list_repos"])["mcp.github.list_repos"].description == \
            LIST_REPOS["description"]


def test_an_unreadable_view_exports_no_mcp_tool_added_or_not(stack: SimpleNamespace,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    def _down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("valkey is away")

    monkeypatch.setattr(tool_lists, "load_user_views_sync", _down)
    user_tool_views.clear_cache()
    assert list(_export(stack, "u1", ["core.current_time", "mcp.github.list_repos", GIST_NAME])) == ["core.current_time"]


def _describe(stack: SimpleNamespace, principal: Optional[str], name: str) -> Dict[str, Any]:
    from motet.core.tools.builtin import tool_describe

    with patch.object(tools_search_mod, "get_motet_context_optional", return_value=_motet(stack, principal)):
        return tool_describe.run(stack.registry, {"name": name})


def test_describe_knows_an_added_tool_for_its_person_only(stack: SimpleNamespace) -> None:
    mine = _describe(stack, "u1", "mcp__github__create_gist")
    assert mine["status"] == "success", mine
    assert mine["result"]["name"] == GIST_NAME and mine["result"]["schema"]["required"] == ["content", "user_email"]
    assert mine["result"]["description"] == "Publish a snippet as a gist"
    for other in ("u2", "system", None):
        theirs = _describe(stack, other, GIST_NAME)
        assert theirs["status"] != "success" and "Publish a snippet" not in str(theirs)


def test_the_listing_names_an_added_tool_for_its_person_only(stack: SimpleNamespace) -> None:
    from motet.core.tools.builtin import tools_list

    def listed(principal: Optional[str]) -> List[str]:
        motet = _motet(stack, principal)
        with patch.object(tools_search_mod, "get_motet_context_optional", return_value=motet), \
                patch("motet.core.commands.context.get_motet_context_optional", return_value=motet):
            out = tools_list.run(stack.registry, {"mcp_only": True})
        assert out["status"] == "success", out
        return _names(out["result"]["tools"])

    assert listed("u1") == ["mcp.github.list_repos", GIST_NAME]
    for other in ("u2", "system", None):
        assert listed(other) == ["mcp.github.list_repos"]
