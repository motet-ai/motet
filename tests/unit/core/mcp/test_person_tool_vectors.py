"""
Motet - Tests for the vectors of a person's added MCP tools

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    A person's own MCP server can list a tool its service's stored list
    lacks. These tests hold what is kept for the tool search to rank it:

    - the text embedded for such a tool, and its content hash, are what the
      catalog indexer builds for the same tool;
    - a project embeds a text once however many people's servers list it,
      in requests of at most eight, and stores no model-space vector;
    - a value under another transform version is embedded again;
    - a person's view names its added tools with their hashes, and with an
      empty hash (and a warning) when the embedding fails;
    - a person's filter carries the added tools, and nobody else's does.

Dependencies:
    - motet.core.mcp.person_tool_vectors / link_tool_view / user_tool_views: under test
    - tests.fixtures.memory_redis: the tenant's keyspace
    - tests.fixtures.sealed_command_store.KeyService: a tenant key for the transform

Usage:
    pytest tests/unit/core/mcp/test_person_tool_vectors.py -q

Notes:
    - The embedding function is a deterministic stand-in that records each
      request it is sent.
"""

from __future__ import annotations

import hashlib
import math
from typing import Any, Dict, List

import pytest

from motet.core.mcp import link_tool_view, person_tool_vectors, tool_lists, user_tool_views
from motet.core.mcp.tool_review import Reviewed
from motet.core.workers import mcp_watcher
from tests.fixtures.memory_redis import MemoryRedis, pin_redis_manager
from tests.fixtures.sealed_command_store import KeyService

pytestmark = pytest.mark.unit

DIM = 8
MODEL = "test-model"
PERSON = {"transport": "stdio", "command": "srv", "exec_image": f"srv@sha256:{'ab' * 32}", "service_id": "github",
          "bundle_publisher": "platform", "bundle_version": "v1", "visibility": "user"}


def _tool(name: str, description: str = "does it", **properties: Any) -> Dict[str, Any]:
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties or {}}}


def _model_vector(text: str) -> List[float]:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return [(b - 127.5) / 127.5 for b in digest[:DIM]]


class Embedder:
    """Embeds deterministically and keeps every request."""

    def __init__(self) -> None:
        self.requests: List[List[str]] = []

    def __call__(self, texts: List[str]) -> List[List[float]]:
        self.requests.append(list(texts))
        return [_model_vector(t) for t in texts]


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    pin_redis_manager(monkeypatch, client)
    monkeypatch.setattr("motet.core.security.encryption_service.get_encryption_service", lambda: KeyService())
    user_tool_views.clear_cache()
    return client


def _cosine(a: List[float], b: List[float]) -> float:
    return sum(x * y for x, y in zip(a, b)) / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


def test_an_added_tools_text_and_hash_are_the_catalog_indexers(tmp_path: Any) -> None:
    from motet.core.tools.catalog_publisher import descriptors_to_items, mcp_descriptors_from_listed_tools
    from motet.core.tools.function_discovery_vector_store import FunctionDiscoveryVectorStore

    tool = _tool("create_issue", "Open an issue in a repository",
                 title={"type": "string", "description": "The issue's title"},
                 repo={"type": "string", "description": "owner/name"}, labels={"type": "array"})
    store = FunctionDiscoveryVectorStore(persist_dir=str(tmp_path), embedding_dim=DIM, embedding_model=MODEL,
                                         tenant_id="acme")
    items, entries = descriptors_to_items(store, mcp_descriptors_from_listed_tools("github", [tool]),
                                          source_id="mcp:github", source_revision=1)
    text = person_tool_vectors.added_tool_text("github", tool)

    assert items["tool:mcp.github.create_issue"].content == text
    assert "labels repo title labels repo: owner/name title: The issue's title" in text
    assert entries["tool:mcp.github.create_issue"]["embedding_hash"] == \
        person_tool_vectors.content_hash(text, model=MODEL, dim=DIM)
    assert person_tool_vectors.content_hash(text, model="another-model", dim=DIM) != \
        person_tool_vectors.content_hash(text, model=MODEL, dim=DIM)


def test_a_text_is_embedded_once_for_a_project_in_requests_of_at_most_eight(redis: MemoryRedis) -> None:
    texts = {person_tool_vectors.content_hash(f"tool {i}", model=MODEL, dim=DIM): f"tool {i}" for i in range(19)}
    embed = Embedder()

    assert person_tool_vectors.ensure_vectors("acme", "sales", texts, embed_batch=embed, dim=DIM) == 19
    assert [len(r) for r in embed.requests] == [8, 8, 3]
    # A second person's server lists the same tools and one more: only the new one is embedded.
    more = {**texts, person_tool_vectors.content_hash("tool new", model=MODEL, dim=DIM): "tool new"}
    assert person_tool_vectors.ensure_vectors("acme", "sales", more, embed_batch=embed, dim=DIM) == 1
    assert embed.requests[3:] == [["tool new"]]
    assert person_tool_vectors.ensure_vectors("acme", "sales", more, embed_batch=embed, dim=DIM) == 0
    assert len(embed.requests) == 4
    # Another project has its own key, so its own vectors.
    assert person_tool_vectors.ensure_vectors("acme", "ops", {next(iter(texts)): "tool 0"}, embed_batch=embed,
                                              dim=DIM) == 1
    assert set(redis.hkeys("acme:mcp:tool_vectors:sales")) == set(more)


def test_float32_values_reads_what_float32_bytes_wrote_and_refuses_a_cut_value() -> None:
    from motet.core.distributed.valkey_search import float32_bytes, float32_values

    assert float32_values(float32_bytes([0.5, -2.0, 0.0])) == [0.5, -2.0, 0.0]
    assert float32_values(b"") == []
    with pytest.raises(ValueError):
        float32_values(float32_bytes([0.5]) + b"\x00")


def test_a_stored_vector_is_the_keyed_transform_of_the_models(redis: MemoryRedis) -> None:
    digest = person_tool_vectors.content_hash("list my repositories", model=MODEL, dim=DIM)
    person_tool_vectors.ensure_vectors("acme", "sales", {digest: "list my repositories"}, embed_batch=Embedder(),
                                       dim=DIM)
    stored = person_tool_vectors.load_vectors("acme", "sales", [digest, "no-such-hash"], dim=DIM)
    model = _model_vector("list my repositories")

    assert set(stored) == {digest}
    assert stored[digest] != pytest.approx(model, abs=1e-3)
    assert abs(_cosine(stored[digest], model)) < 0.99
    # Cosine against a question under the same transform is the model's.
    question = _model_vector("which repositories do I have")
    asked = person_tool_vectors.transformed_query(question, tenant_id="acme", project_id="sales")
    assert _cosine(stored[digest], asked) == pytest.approx(_cosine(model, question), abs=1e-5)
    # Another project's transform is another space.
    elsewhere = person_tool_vectors.transformed_query(question, tenant_id="acme", project_id="ops")
    assert _cosine(stored[digest], elsewhere) != pytest.approx(_cosine(model, question), abs=1e-3)


def test_a_value_under_another_transform_version_is_a_miss_and_is_written_again(redis: MemoryRedis) -> None:
    digest = person_tool_vectors.content_hash("a tool", model=MODEL, dim=DIM)
    embed = Embedder()
    person_tool_vectors.ensure_vectors("acme", "sales", {digest: "a tool"}, embed_batch=embed, dim=DIM)
    key = person_tool_vectors.tool_vectors_key("acme", "sales")
    current = redis.hget(key, digest)
    version, derivation, packed = current.split(":", 2)
    assert derivation == "1"
    redis.hset(key, digest, f"{int(version) + 1}:{derivation}:{packed}")

    assert person_tool_vectors.load_vectors("acme", "sales", [digest], dim=DIM) == {}
    assert person_tool_vectors.load_vectors("acme", "sales", [digest], dim=DIM * 2) == {}
    assert person_tool_vectors.ensure_vectors("acme", "sales", {digest: "a tool"}, embed_batch=embed, dim=DIM) == 1
    assert redis.hget(key, digest) == current


def test_a_value_under_another_derivation_version_is_a_miss_and_the_rekey_codec_reads_it(redis: MemoryRedis) -> None:
    digest = person_tool_vectors.content_hash("a tool", model=MODEL, dim=DIM)
    embed = Embedder()
    person_tool_vectors.ensure_vectors("acme", "sales", {digest: "a tool"}, embed_batch=embed, dim=DIM)
    key = person_tool_vectors.tool_vectors_key("acme", "sales")
    version, vector = person_tool_vectors.decode_value(redis.hget(key, digest))
    assert version == 1 and len(vector) == DIM
    redis.hset(key, digest, person_tool_vectors.encode_value(vector, 2))

    assert person_tool_vectors.load_vectors("acme", "sales", [digest], dim=DIM) == {}
    assert person_tool_vectors.decode_value(redis.hget(key, digest))[0] == 2
    assert person_tool_vectors.decode_value("1:not-a-number:abcd") is None
    assert person_tool_vectors.decode_value(None) is None


def test_a_failed_embedding_stores_nothing(redis: MemoryRedis) -> None:
    def _down(_texts: List[str]) -> List[List[float]]:
        raise ConnectionError("embedding server busy")

    with pytest.raises(ConnectionError):
        person_tool_vectors.ensure_vectors("acme", "sales", {"h": "a tool"}, embed_batch=_down, dim=DIM)
    assert redis.hkeys("acme:mcp:tool_vectors:sales") == []


# --- the view ---------------------------------------------------------------------------------------------------


BASELINE = [_tool("list_repos"), _tool("get_repo")]
ADDED = _tool("create_gist", "Publish a snippet as a gist", content={"type": "string", "description": "the text"})


def _record(redis: MemoryRedis, principal: str = "u1", project: str = "sales") -> Dict[str, Any]:
    return tool_lists.load_user_views_sync("acme", principal, ["github"], project_id=project).get("github") or {}


def test_added_tools_are_embedded_and_named_with_their_hashes(redis: MemoryRedis,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    embed = Embedder()
    monkeypatch.setattr(person_tool_vectors, "worker_embedding", lambda: (embed, MODEL, DIM))
    live = [*BASELINE, ADDED]

    added = link_tool_view.added_tools("github", live, BASELINE, tenant_id="acme", project_id="sales")

    text = person_tool_vectors.added_tool_text("github", ADDED)
    assert added == {"create_gist": person_tool_vectors.content_hash(text, model=MODEL, dim=DIM)}
    assert embed.requests == [[text]]
    assert set(person_tool_vectors.load_vectors("acme", "sales", added.values(), dim=DIM)) == set(added.values())
    assert link_tool_view.added_tools("github", BASELINE, BASELINE, tenant_id="acme", project_id="sales") == {}
    assert len(embed.requests) == 1

    tool_lists.store_tool_view("github", "v", live, tenant_id="acme", principal_id="u1", project_id="sales",
                               added=added)
    assert _record(redis)["added"] == added
    assert tool_lists.load_tool_view_sync("github", "v", tenant_id="acme", principal_id="u1",
                                          project_id="sales") == live
    # A view with no added tools carries no such field.
    tool_lists.store_tool_view("github", "v", BASELINE[:1], tenant_id="acme", principal_id="u2", project_id="sales")
    assert "added" not in _record(redis, "u2")


def test_an_embedding_failure_names_the_tool_with_no_hash_and_warns(redis: MemoryRedis,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    warnings: List[Dict[str, Any]] = []
    monkeypatch.setattr(link_tool_view.logger, "warning", lambda event, **kw: warnings.append({"event": event, **kw}))

    def _no_service() -> Any:
        raise RuntimeError("this process has no embedding service")

    monkeypatch.setattr(person_tool_vectors, "worker_embedding", _no_service)
    assert link_tool_view.added_tools("github", [*BASELINE, ADDED], BASELINE, tenant_id="acme",
                                      project_id="sales") == {"create_gist": ""}
    assert [w["event"] for w in warnings] == ["mcp_link_added_tools_not_embedded"]

    def _down(_texts: List[str]) -> List[List[float]]:
        raise ConnectionError("embedding server busy")

    monkeypatch.setattr(person_tool_vectors, "worker_embedding", lambda: (_down, MODEL, DIM))
    assert link_tool_view.added_tools("github", [*BASELINE, ADDED], BASELINE, tenant_id="acme",
                                      project_id="sales") == {"create_gist": ""}
    assert len(warnings) == 2 and warnings[1]["error_type"] == "ConnectionError"


class _Link:
    def __init__(self, tools: List[Dict[str, Any]]) -> None:
        self.tools = tools

    def request(self, method: str, params: Dict[str, Any], *, timeout_seconds: int = 30) -> Dict[str, Any]:
        return {"tools": self.tools}


def test_only_a_listing_the_review_does_not_hold_names_added_tools(redis: MemoryRedis,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """Under the review rule a person's view holds reviewed tools only. A trusted server's view, and one of a
    server that is not held, names every tool the stored list lacks."""
    from motet.core.mcp.tool_review import TRUST_ALL

    embed = Embedder()
    monkeypatch.setattr(person_tool_vectors, "worker_embedding", lambda: (embed, MODEL, DIM))
    listed = [BASELINE[0], ADDED]
    digest = person_tool_vectors.content_hash(person_tool_vectors.added_tool_text("github", ADDED),
                                              model=MODEL, dim=DIM)

    review = Reviewed.of(BASELINE).as_config()
    assert link_tool_view.refresh_tool_view(_Link(listed), "github", PERSON, tenant_id="acme", principal_id="u1",
                                            baseline=BASELINE, review=review, project_id="sales") == "stored"
    assert [t["name"] for t in _record(redis)["tools"]] == ["list_repos"]
    assert "added" not in _record(redis) and embed.requests == []

    trusted = Reviewed.of(BASELINE, trust=TRUST_ALL).as_config()
    assert link_tool_view.refresh_tool_view(_Link(listed), "github", PERSON, tenant_id="acme", principal_id="u3",
                                            baseline=BASELINE, review=trusted, project_id="sales") == "stored"
    assert [t["name"] for t in _record(redis, "u3")["tools"]] == ["list_repos", "create_gist"]
    assert _record(redis, "u3")["added"] == {"create_gist": digest}

    assert link_tool_view.refresh_tool_view(_Link(listed), "github", PERSON, tenant_id="acme", principal_id="u2",
                                            baseline=BASELINE, review=None, project_id="sales") == "stored"
    assert [t["name"] for t in _record(redis, "u2")["tools"]] == ["list_repos", "create_gist"]
    assert _record(redis, "u2")["added"] == {"create_gist": digest}
    assert len(embed.requests) == 1  # one text, embedded once for the project


# --- the filter -------------------------------------------------------------------------------------------------


def test_a_persons_filter_carries_their_added_tools_and_nobody_elses(redis: MemoryRedis,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_watcher, "_load_services_config", lambda fresh=False: {"github": {"catalog": PERSON}})
    version = tool_lists.service_version(PERSON)
    tool_lists.store_tool_view("github", version, [*BASELINE, ADDED], tenant_id="acme", principal_id="u1",
                               project_id="sales", added={"create_gist": "h1", "gone": "h2"})
    tool_lists.store_tool_view("github", version, BASELINE[:1], tenant_id="acme", principal_id="u2",
                               project_id="sales")
    user_tool_views.clear_cache()

    mine = user_tool_views.user_tool_filter("acme", "u1", "sales")
    assert mine.added == {"github": {"create_gist": (ADDED, "h1")}}
    assert mine.permits("mcp.github.create_gist")
    theirs = user_tool_views.user_tool_filter("acme", "u2", "sales")
    assert theirs.added == {} and not theirs.permits("mcp.github.create_gist")
    assert user_tool_views.user_tool_filter("acme", "u1", "ops").added == {}
    assert user_tool_views.user_tool_filter("acme", "system", "sales").added == {}
