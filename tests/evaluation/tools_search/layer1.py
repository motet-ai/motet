"""
Motet - Tool search evaluation, layer 1 (retrieval, no model)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Publishes the evaluation catalog (``catalog.py``: the shipped builtins
    and the evaluation's MCP tools) into a fresh tenant's discovery index on
    the Docker test stack the way a real publish does
    (``descriptors_to_items`` and ``publish_source_snapshot`` on the store
    ``open_discovery_store`` opens, the catalog's embedding model on the
    sibling embedding server), then asks every query of ``queries.yaml``
    through ``FunctionDiscoveryVectorStore.search_functions`` the way
    ``core.tools_search`` does (tools only, the default keyword-and-vector
    fusion) and again vector-only (no keyword half), and scores what came back: whether a tool that answers the
    query is in the top 5, and where.

    Then it publishes the evaluation's skills (``skills.py``: the vendor
    fixtures, skills-demo and the distractors) into the same index as a
    bundle publish writes them, and asks every query again the way
    ``core.tools_search`` assembles its answer: tools, then the skill group
    (``search_types=["skill"]``, cut and capped by ``assemble_typed_results``).
    That scores skill recall (the expected skill in the skill group, hybrid
    and vector-only) and displacement (a tool in the top 5 before the skills
    were published and not after, since the skills share the vector pool).
    From the same hits it sweeps the skill floor (``SKILL_FLOOR_SWEEP``):
    skill recall against the skills shown on questions no skill answers.

    Between the two it runs the per-person case (``person_tools.py``): two
    people whose own MCP servers list tools the catalog lacks. Their tools
    are embedded as a worker's listing embeds them (under the keyed vector
    transform), each person's side pool rides their searches
    (``search_functions(side_pool=...)``), and the run scores whether a
    person finds their own added tool, that the other person never does
    (a leak fails the run), and that the catalog's questions keep their
    recall with a side pool beside the catalog.

    The report (``results/layer1-latest.json``) carries the run's settings
    (the model and its dimension among them), the headline metrics, each
    category's numbers and every query's ranked tools on both paths; it is
    compared with ``baseline_layer1.json``.

Dependencies:
    - motet.core.tools.catalog_publisher: open_discovery_store, descriptors_to_items (the real publish path)
    - motet.core.tools.function_discovery_vector_store: the store ``core.tools_search`` searches
    - motet.core.embedding.client: HttpEmbeddingServiceClient (the sibling embedding server)
    - tests.evaluation.tools_search.catalog, skills, tests.evaluation.common
    - motet.core.tools.builtin.tools_search: assemble_typed_results (the skill group's cut and cap)
    - motet.core.mcp.person_tool_vectors / person_tool_search: a person's added tools (vectors, side pool)
    - tests.evaluation.memory.layer1: the embedding server check (one definition)

Usage:
    # Docker test stack; the embedding server runs in the workers profile
    docker-compose -f tests/docker-compose.test.yml run --rm --no-deps \\
        -e MOTET_VAULT_DATABASE_URL= -e MOTET_EVAL_COMMIT=$(git rev-parse --short HEAD) \\
        test-runner python -m tests.evaluation.tools_search.layer1
    # the same catalog under another embedding model
    ... -e MOTET_EVAL_TOOL_MODEL=google/embeddinggemma-2 test-runner python -m tests.evaluation.tools_search.layer1
    # one query, keep the run's catalog for inspection; accept today's results as the baseline
    ... python -m tests.evaluation.tools_search.layer1 --query intent_bug_report --keep
    ... python -m tests.evaluation.tools_search.layer1 --write-baseline

Notes:
    - The model is ``MOTET_EVAL_TOOL_MODEL``, else the stack's catalog model
      (``Config.embedding_model``). Questions embed under the model's query
      prompt and catalog entries as documents, as the runtime's store does.
    - ``MOTET_EVAL_TOOL_BM25`` overrides the hybrid search's keyword ratio
      for a sweep; the baseline is the store's default.
    - Latency is ``search_functions``'s wall time in this process (embed the
      query, the KNN, the keyword fusion, boosting) after one warm-up call;
      measured in the Docker runner, not on a seat.
    - A run drops the tenant's index and keys it created unless ``--keep``.
    - ``recall_at_5`` and the other tool metrics are the tools-only pass, so
      they compare with baselines recorded before skills were indexed;
      ``recall_at_5_with_skills`` is the same ranking after the skills are.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from tests.evaluation.common import (
    compare_to_baseline,
    diff_lines,
    fmt,
    load_report,
    markdown_table,
    percentile,
    run_identity,
    write_report,
)
from tests.evaluation.memory.layer1 import EmbeddingUnavailable, check_embedding_server, embedding_endpoint
from motet.core.tools.function_discovery_vector_store import DEFAULT_BM25_RATIO
from tests.evaluation.tools_search.catalog import EVAL_SOURCE_ID, descriptors
from tests.evaluation.tools_search.person_tools import (
    PEOPLE,
    PERSON_QUERIES,
    EvalKeys,
    other_people,
    score_person_query,
    summarize_person_case,
)
from tests.evaluation.tools_search.skills import SKILL_SOURCE_ID, skill_descriptors

HERE = Path(__file__).resolve().parent
QUERIES_PATH = HERE / "queries.yaml"
BASELINE_PATH = HERE / "baseline_layer1.json"
LATEST_PATH = HERE / "results" / "layer1-latest.json"

CATEGORIES = ("intent", "name", "builtin", "multilingual", "skill", "mixed")
TOP_K = 5

# ``core.tools_search``'s search: the store's default keyword ratio (``MOTET_EVAL_TOOL_BM25`` overrides it for a
# sweep; the baseline is the store's own).
HYBRID = {"bm25_ratio": float(os.environ.get("MOTET_EVAL_TOOL_BM25") or DEFAULT_BM25_RATIO)}
VECTOR_ONLY = {"bm25_ratio": 0.0}
KEYWORD_ONLY = {"bm25_ratio": 1.0}
# The project the evaluation searches in (a person's added tools are one project's).
PROJECT = "default"


# --- the suite ------------------------------------------------------------------------------------------------


class Query(BaseModel):
    """One question for ``core.tools_search`` and the tools or skills that answer it."""

    model_config = ConfigDict(extra="forbid")

    id: str
    category: str
    query: str
    expect: List[str] = Field(default_factory=list, description="Tools that answer; any in the top 5 is a hit")
    expect_skill: List[str] = Field(default_factory=list,
                                    description="Skill names that answer; any in the skill group is a hit")

    @field_validator("category")
    @classmethod
    def _known(cls, value: str) -> str:
        if value not in CATEGORIES:
            raise ValueError(f"unknown category {value!r}; one of {CATEGORIES}")
        return value

    @model_validator(mode="after")
    def _answers_fit_the_category(self) -> "Query":
        wants_tool = self.category != "skill"
        wants_skill = self.category in ("skill", "mixed")
        if bool(self.expect) != wants_tool or bool(self.expect_skill) != wants_skill:
            raise ValueError(f"query {self.id}: a {self.category} query names "
                             + {"skill": "skills only", "mixed": "tools and skills"}.get(self.category, "tools only"))
        return self


class Suite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    queries: List[Query]

    @field_validator("queries")
    @classmethod
    def _unique(cls, value: List[Query]) -> List[Query]:
        ids = [q.id for q in value]
        if len(ids) != len(set(ids)):
            raise ValueError("query ids must be unique")
        return value


def load_suite(path: Path = QUERIES_PATH) -> Suite:
    suite = Suite.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    names = {d["name"] for d in descriptors()}
    skills = {d["title"] for d in skill_descriptors()}
    for query in suite.queries:
        missing = [n for n in query.expect if n not in names] + [n for n in query.expect_skill if n not in skills]
        if missing:
            raise ValueError(f"query {query.id}: expected tool(s) or skill(s) not in the catalog: {missing}")
    return suite


def catalog_model() -> str:
    from motet.core.config import Config

    return os.environ.get("MOTET_EVAL_TOOL_MODEL") or Config().embedding_model


# --- the world ------------------------------------------------------------------------------------------------


class World:
    """One tenant's discovery catalog on the test stack's Valkey and embedding server."""

    def __init__(self, endpoint: str, run_id: str) -> None:
        from motet.core.distributed.redis_manager import get_redis_manager
        from motet.core.embedding.client import HttpEmbeddingServiceClient
        from motet.core.tools.catalog_publisher import open_discovery_store

        self.model = catalog_model()
        self.embedder = HttpEmbeddingServiceClient(endpoint=endpoint, default_model=self.model)
        self.embedding_dim = int(self.embedder.get_embedding_dimension())
        self.tenant = f"tooleval-{run_id}"
        self.redis = get_redis_manager().get_sync_client("tools_search_eval")
        os.environ.setdefault("MOTET_FUNCTION_DISCOVERY_PERSIST_DIR", tempfile.mkdtemp(prefix="tooleval-"))
        self.store = open_discovery_store(self.tenant, embedding_fn=self.embedder.embed,
                                          query_embedding_fn=self._embed_query,
                                          embedding_dim=self.embedding_dim, embedding_model=self.model)
        self.tools = 0
        self.skills = 0
        self.keys = EvalKeys()
        self.person_tools_embedded = 0

    def embed_person_tools(self) -> int:
        """Each person's added tools embedded where the project lacks them, as a worker's listing does."""
        from motet.core.mcp.person_tool_vectors import added_tool_text, content_hash, ensure_vectors

        for servers in PEOPLE.values():
            texts = {}
            for server, tools in servers.items():
                for tool in tools:
                    text = added_tool_text(server, tool)
                    texts[content_hash(text, model=self.model, dim=self.embedding_dim)] = text
            self.person_tools_embedded += ensure_vectors(
                self.tenant, PROJECT, texts, dim=self.embedding_dim, encryption_service=self.keys,
                redis_client=self.redis, embed_batch=lambda batch: self.embedder.embed_batch(batch, kind="document"))
        return self.person_tools_embedded

    def person_pool(self, person: str) -> Any:
        """One person's side pool: their added tools, each with the hash its vector is kept under."""
        from motet.core.mcp.person_tool_search import PersonToolPool
        from motet.core.mcp.person_tool_vectors import added_tool_text, content_hash

        tools = {f"mcp.{server}.{tool['name']}": (
                     server, tool, content_hash(added_tool_text(server, tool), model=self.model, dim=self.embedding_dim))
                 for server, listed in PEOPLE[person].items() for tool in listed}
        return PersonToolPool(self.tenant, PROJECT, tools, encryption_service=self.keys, redis_client=self.redis)

    def search_as(self, query: str, person: str, knobs: Dict[str, float], *, top_k: int = TOP_K) -> List[str]:
        """Ranked tool names for ``person``, their side pool beside the catalog."""
        hits = self.store.search_functions(
            query, top_k=top_k, search_types=["tool"], tenant_id=self.tenant, project_id=PROJECT,
            principal_id=person, side_pool=self.person_pool(person), **knobs)
        return [str(h.get("name")) for h in hits][:top_k]

    def _embed_query(self, text: str) -> List[float]:
        return self.embedder.embed(text, kind="query")

    def _publish(self, source_id: str, catalog: List[Dict[str, Any]]) -> int:
        """``catalog`` into the tenant's index as one source's snapshot (the real publish path)."""
        from motet.core.tools.catalog_publisher import descriptors_to_items

        items, entries = descriptors_to_items(self.store, catalog, source_id=source_id, source_revision=1)
        self.store.publish_source_snapshot(source_id=source_id, revision=1, items=items, entries=entries)
        return len(items)

    def publish(self, catalog: List[Dict[str, Any]]) -> int:
        self.tools = self._publish(EVAL_SOURCE_ID, catalog)
        return self.tools

    def publish_skills(self, catalog: List[Dict[str, Any]]) -> int:
        self.skills = self._publish(SKILL_SOURCE_ID, catalog)
        return self.skills

    def _hits(self, query: str, kind: str, top_k: int, hybrid: bool) -> List[Dict[str, Any]]:
        knobs = HYBRID if hybrid else VECTOR_ONLY
        hits: List[Dict[str, Any]] = self.store.search_functions(
            query, top_k=top_k, search_types=[kind], tenant_id=self.tenant, project_id=PROJECT,
            principal_id="eval", **knobs)
        return hits

    def search(self, query: str, *, hybrid: bool) -> List[str]:
        """Ranked tool names, as ``core.tools_search`` would rank them (tools only, top 5)."""
        return [str(h.get("name")) for h in self._hits(query, "tool", TOP_K, hybrid)][:TOP_K]

    def ranked(self, query: str, *, hybrid: bool,
               visible: Optional[Sequence[str]] = None) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """The tool and skill hits ``core.tools_search`` assembles, as ``{"type", "name", "similarity_score"}``.

        A skill's name is its SKILL.md name. ``visible`` stands in for the
        turn's skill list (every published skill when None).
        """
        from motet.core.tools.builtin.tools_search import DEFAULT_LIMIT, SKILL_SEARCH_POOL, tool_search_pool

        tools = [{"type": "tool", "name": h["name"], "similarity_score": h.get("similarity_score")}
                 for h in self._hits(query, "tool", tool_search_pool(DEFAULT_LIMIT), hybrid)]
        listed = set(visible) if visible is not None else None
        skills = [{"type": "skill", "name": h["metadata"]["skill_name"], "skill_id": h["skill_id"],
                   "similarity_score": h.get("similarity_score")}
                  for h in self._hits(query, "skill", SKILL_SEARCH_POOL, hybrid)
                  if listed is None or h["metadata"]["skill_name"] in listed]
        return tools, skills

    def observation(self, query: str, *, hybrid: bool, visible: Optional[Sequence[str]] = None,
                    skill_floor: Optional[float] = None) -> List[Dict[str, Any]]:
        """``core.tools_search``'s answer: the tools, then the skill group (at ``skill_floor``, else the runtime's)."""
        return assemble(*self.ranked(query, hybrid=hybrid, visible=visible), skill_floor=skill_floor)

    def warm_up(self) -> None:
        self.search("warm up", hybrid=True)

    def cleanup(self) -> None:
        from motet.core.tools.tenant_catalog import tenant_index_name

        try:
            self.redis.execute_command("FT.DROPINDEX", tenant_index_name(self.tenant))
        except Exception as exc:  # noqa: BLE001 - an index that is already gone is not a failed cleanup
            print(f"index drop: {type(exc).__name__}: {exc}", file=sys.stderr)
        keys = list(self.redis.scan_iter(match=f"{self.tenant}:*", count=1000))
        if keys:
            self.redis.delete(*keys)


def assemble(tools: List[Dict[str, Any]], skills: List[Dict[str, Any]], *,
             skill_floor: Optional[float] = None) -> List[Dict[str, Any]]:
    """``assemble_typed_results`` as ``core.tools_search`` calls it, with the floor overridable for a sweep
    (the evaluation has no workflows, so the group floor is the skill floor)."""
    from motet.core.tools.builtin.tools_search import DEFAULT_LIMIT, GROUP_SCORE_FLOOR_RATIO, assemble_typed_results

    floor = GROUP_SCORE_FLOOR_RATIO if skill_floor is None else skill_floor
    return assemble_typed_results(tools, [], skills, limit=DEFAULT_LIMIT, score_floor_ratio=floor)


# Skill floors the report sweeps: skill recall against the skills shown where no skill answers.
SKILL_FLOOR_SWEEP = (0.5, 0.6, 0.7, 0.75, 0.8, 0.9, 1.0)


def skill_floor_sweep(suite: Sequence[Query], hits: Dict[str, Any]) -> Dict[str, Dict[str, Optional[float]]]:
    """Each floor's skill recall and noise, from the hybrid tool and skill hits of each query (``hits[id]``)."""
    out: Dict[str, Dict[str, Optional[float]]] = {}
    for floor in SKILL_FLOOR_SWEEP:
        found: List[bool] = []
        noise: List[int] = []
        for query in suite:
            if query.id not in hits:
                continue
            group = skill_group(assemble(*hits[query.id], skill_floor=floor))
            if query.expect_skill:
                found.append(any(name in query.expect_skill for name in group))
            else:
                noise.append(len(group))
        out[f"{floor:.2f}"] = {"skill_recall": _ratio(sum(found), len(found)),
                               "skills_shown_without_a_skill_answer": round(sum(noise) / len(noise), 2) if noise else None}
    return out


# --- scoring --------------------------------------------------------------------------------------------------


def skill_group(observation: Sequence[Dict[str, Any]]) -> List[str]:
    """The skill names in a ``core.tools_search`` observation, in order."""
    return [str(it["name"]) for it in observation if it.get("type") == "skill"]


def tool_ranking(observation: Sequence[Dict[str, Any]]) -> List[str]:
    """The tool names in a ``core.tools_search`` observation, in the order the model reads them."""
    return [str(it["name"]) for it in observation if it.get("type") == "tool"]


@dataclass
class QueryResult:
    id: str
    category: str
    query: str
    expected: List[str]
    ranked_hybrid: List[str]
    ranked_vector: List[str]
    latency_ms: Optional[float]
    error: Optional[str] = None
    failures: List[str] = field(default_factory=list)
    expected_skills: List[str] = field(default_factory=list)
    # After the skills are published: the tools-only ranking again (None when not measured), and the skill group.
    ranked_hybrid_with_skills: Optional[List[str]] = None
    skills_hybrid: List[str] = field(default_factory=list)
    skills_vector: List[str] = field(default_factory=list)

    @staticmethod
    def _rank(ranked: Sequence[str], expected: Sequence[str]) -> Optional[int]:
        for pos, name in enumerate(ranked, start=1):
            if name in expected:
                return pos
        return None

    @property
    def rank_hybrid(self) -> Optional[int]:
        return self._rank(self.ranked_hybrid, self.expected)

    @property
    def rank_vector(self) -> Optional[int]:
        return self._rank(self.ranked_vector, self.expected)

    @property
    def rank_hybrid_with_skills(self) -> Optional[int]:
        return self._rank((self.ranked_hybrid_with_skills or [])[:TOP_K], self.expected)

    @property
    def skill_rank_hybrid(self) -> Optional[int]:
        return self._rank(self.skills_hybrid, self.expected_skills)

    @property
    def skill_rank_vector(self) -> Optional[int]:
        return self._rank(self.skills_vector, self.expected_skills)

    @property
    def displaced(self) -> bool:
        """A tool in the top 5 before the skills were published, and not after."""
        return (self.ranked_hybrid_with_skills is not None and self.rank_hybrid is not None
                and self.rank_hybrid_with_skills is None)

    @property
    def passed(self) -> bool:
        tool_ok = not self.expected or self.rank_hybrid is not None
        skill_ok = not self.expected_skills or self.skill_rank_hybrid is not None
        return self.error is None and tool_ok and skill_ok and not self.displaced

    def to_case(self) -> Dict[str, Any]:
        return {"passed": self.passed, "category": self.category, "query": self.query, "expected": self.expected,
                "ranked_hybrid": self.ranked_hybrid, "ranked_vector": self.ranked_vector,
                "rank_hybrid": self.rank_hybrid, "rank_vector": self.rank_vector, "latency_ms": self.latency_ms,
                "expected_skills": self.expected_skills, "ranked_hybrid_with_skills": self.ranked_hybrid_with_skills,
                "rank_hybrid_with_skills": self.rank_hybrid_with_skills, "skills_hybrid": self.skills_hybrid,
                "skills_vector": self.skills_vector, "skill_rank_hybrid": self.skill_rank_hybrid,
                "skill_rank_vector": self.skill_rank_vector, "error": self.error, "failures": self.failures}


def score_query(query: Query, *, ranked_hybrid: List[str], ranked_vector: List[str], latency_ms: Optional[float],
                error: Optional[str], with_skills_hybrid: Optional[Sequence[Dict[str, Any]]] = None,
                with_skills_vector: Sequence[Dict[str, Any]] = ()) -> QueryResult:
    """Score one query: the tools-only rankings, and the observations after the skills were published."""
    result = QueryResult(id=query.id, category=query.category, query=query.query, expected=list(query.expect),
                         ranked_hybrid=ranked_hybrid, ranked_vector=ranked_vector, latency_ms=latency_ms, error=error,
                         expected_skills=list(query.expect_skill),
                         ranked_hybrid_with_skills=tool_ranking(with_skills_hybrid) if with_skills_hybrid is not None else None,
                         skills_hybrid=skill_group(with_skills_hybrid or []), skills_vector=skill_group(with_skills_vector))
    if error:
        result.failures.append(f"search failed: {error}")
        return result
    if query.expect and result.rank_hybrid is None:
        result.failures.append(f"none of {query.expect} in the top {TOP_K}: {ranked_hybrid}")
    if query.expect_skill and result.skill_rank_hybrid is None:
        result.failures.append(f"none of {query.expect_skill} in the skill group: {result.skills_hybrid}")
    if result.displaced:
        result.failures.append(f"{query.expect} left the top {TOP_K} once skills were indexed: "
                               f"{(result.ranked_hybrid_with_skills or [])[:TOP_K]}")
    return result


def _ratio(hits: int, total: int) -> Optional[float]:
    return round(hits / total, 4) if total else None


def summarize(results: Sequence[QueryResult]) -> Dict[str, Any]:
    scored = [r for r in results if r.error is None]
    latencies = [r.latency_ms for r in scored if r.latency_ms is not None]

    def recall(ranks: List[Optional[int]], at: int) -> Optional[float]:
        return _ratio(sum(1 for k in ranks if k is not None and k <= at), len(ranks))

    def found(ranks: List[Optional[int]]) -> Optional[float]:
        return _ratio(sum(1 for k in ranks if k is not None), len(ranks))

    def mrr(ranks: List[Optional[int]]) -> Optional[float]:
        return round(sum((1.0 / k) for k in ranks if k is not None) / len(ranks), 4) if ranks else None

    tool_queries = [r for r in scored if r.expected]
    skill_queries = [r for r in scored if r.expected_skills]
    hybrid = [r.rank_hybrid for r in tool_queries]
    vector = [r.rank_vector for r in tool_queries]
    with_skills = [r.rank_hybrid_with_skills for r in tool_queries]
    skills_hybrid = [r.skill_rank_hybrid for r in skill_queries]
    skills_vector = [r.skill_rank_vector for r in skill_queries]
    no_skill = [r for r in scored if not r.expected_skills]
    return {
        "queries": len(results),
        "passed": sum(1 for r in results if r.passed),
        "errors": sum(1 for r in results if r.error),
        "recall_at_1": recall(hybrid, 1),
        "recall_at_5": recall(hybrid, TOP_K),
        "mrr": mrr(hybrid),
        "vector_only_recall_at_1": recall(vector, 1),
        "vector_only_recall_at_5": recall(vector, TOP_K),
        "vector_only_mrr": mrr(vector),
        "recall_at_5_with_skills": recall(with_skills, TOP_K),
        "displaced": sum(1 for r in tool_queries if r.displaced) if tool_queries else None,
        # Any place in the skill group is a hit.
        "skill_recall": found(skills_hybrid),
        "skill_recall_at_1": recall(skills_hybrid, 1),
        "vector_only_skill_recall": found(skills_vector),
        # How many skills the group shows on a question no skill answers (noise the model reads past).
        "skills_shown_without_a_skill_answer": (round(sum(len(r.skills_hybrid) for r in no_skill) / len(no_skill), 2)
                                                if no_skill else None),
        "search_p50_ms": round(percentile(latencies, 50) or 0.0, 1) if latencies else None,
        "search_p95_ms": round(percentile(latencies, 95) or 0.0, 1) if latencies else None,
    }


def by_category(results: Sequence[QueryResult]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for name in CATEGORIES:
        members = [r for r in results if r.category == name]
        if members:
            out[name] = summarize(members)
    return out


# --- the per-person case ----------------------------------------------------------------------------------------


def run_person_case(world: World, queries: Sequence[Query], tools_only: Dict[str, Any]) -> Dict[str, Any]:
    """Each person's added tools beside the catalog: found by their person, never by the other, catalog recall kept."""
    from motet.core.tools.builtin.tools_search import DEFAULT_LIMIT, tool_search_pool

    world.embed_person_tools()
    whole_answer = tool_search_pool(DEFAULT_LIMIT)  # everything core.tools_search would be handed
    cases: Dict[str, Dict[str, Any]] = {}
    for asked in PERSON_QUERIES:
        try:
            cases[asked.id] = score_person_query(
                asked,
                ranked_hybrid=world.search_as(asked.query, asked.person, HYBRID),
                ranked_vector=world.search_as(asked.query, asked.person, VECTOR_ONLY),
                ranked_keyword=world.search_as(asked.query, asked.person, KEYWORD_ONLY, top_k=whole_answer),
                seen_by_others={other: world.search_as(asked.query, other, HYBRID, top_k=whole_answer)
                                for other in other_people(asked.person)})
        except Exception as exc:  # noqa: BLE001 - the query's error is its result
            cases[asked.id] = {"person": asked.person, "query": asked.query, "expected": asked.expect,
                               "rank_hybrid": None, "rank_vector": None, "rank_keyword": None, "ranked_hybrid": [],
                               "leaked_to": [], "passed": False, "error": f"{type(exc).__name__}: {exc}"}
    catalog_ranks: Dict[str, Optional[int]] = {}
    with_pool: Dict[str, Dict[str, Optional[int]]] = {person: {} for person in PEOPLE}
    for query in queries:
        ranked_hybrid, _vector, _latency, error = tools_only[query.id]
        if error is not None or not query.expect:
            continue
        catalog_ranks[query.id] = QueryResult._rank(ranked_hybrid, query.expect)
        for person in PEOPLE:
            with_pool[person][query.id] = QueryResult._rank(world.search_as(query.query, person, HYBRID),
                                                            query.expect)
    return {"settings": {"people": {person: sum(len(t) for t in servers.values())
                                    for person, servers in PEOPLE.items()},
                         "embedded": world.person_tools_embedded},
            "metrics": summarize_person_case(cases, catalog_ranks=catalog_ranks, catalog_ranks_with_pool=with_pool),
            "cases": cases}


# --- the run --------------------------------------------------------------------------------------------------


def run_layer1(*, query_ids: Optional[Sequence[str]] = None, keep: bool = False,
               suite: Optional[Suite] = None) -> Dict[str, Any]:
    """Publish the catalog, ask every query both ways, and return the report."""
    endpoint = embedding_endpoint()
    check_embedding_server(endpoint)
    suite = suite or load_suite()
    world = World(endpoint, uuid.uuid4().hex[:8])
    results: List[QueryResult] = []
    queries = [q for q in suite.queries if not query_ids or q.id in set(query_ids)]
    try:
        world.publish(descriptors())
        world.warm_up()
        # Pass 1, tools only: the rankings the baseline has always measured.
        tools_only: Dict[str, Any] = {}
        for query in queries:
            try:
                t0 = time.perf_counter()
                ranked_hybrid = world.search(query.query, hybrid=True)
                latency = (time.perf_counter() - t0) * 1000.0
                tools_only[query.id] = (ranked_hybrid, world.search(query.query, hybrid=False), latency, None)
            except Exception as exc:  # noqa: BLE001 - the query's error is its result
                tools_only[query.id] = ([], [], None, f"{type(exc).__name__}: {exc}")
        # The per-person case, on the tools-only index: each person's added tools as their side pool.
        person_tools = run_person_case(world, queries, tools_only)
        # Pass 2, with the skills published: core.tools_search's observation, hybrid and vector-only.
        world.publish_skills(skill_descriptors())
        hybrid_hits: Dict[str, Any] = {}
        for query in queries:
            ranked_hybrid, ranked_vector, latency, error = tools_only[query.id]
            hybrid_obs: List[Dict[str, Any]] = []
            vector_obs: List[Dict[str, Any]] = []
            if error is None:
                try:
                    hybrid_hits[query.id] = world.ranked(query.query, hybrid=True)
                    hybrid_obs = assemble(*hybrid_hits[query.id])
                    vector_obs = world.observation(query.query, hybrid=False)
                except Exception as exc:  # noqa: BLE001 - the query's error is its result
                    error = f"{type(exc).__name__}: {exc}"
            results.append(score_query(query, ranked_hybrid=ranked_hybrid, ranked_vector=ranked_vector,
                                       latency_ms=latency, error=error, with_skills_hybrid=hybrid_obs,
                                       with_skills_vector=vector_obs))
        report = {
            **run_identity(),
            "settings": {"top_k": TOP_K, "hybrid": HYBRID, "vector_only": VECTOR_ONLY, "tools": world.tools,
                         "skills": world.skills, "embedding_model": world.model,
                         "embedding_dim": world.embedding_dim},
            "metrics": summarize(results),
            "categories": by_category(results),
            "skill_floor_sweep": skill_floor_sweep(queries, hybrid_hits),
            "person_tools": person_tools,
            "cases": {r.id: r.to_case() for r in results},
        }
    finally:
        if keep:
            print(f"kept tenant {world.tenant}", file=sys.stderr)
        else:
            world.cleanup()
    return report


# How far a recall metric may fall below the baseline before the run fails: a query near the edge of
# the top 5 can flip between runs without a change to the code; two queries of 45 is noise, a lost half is not.
RECALL_TOLERANCE = 0.07
GATED_METRICS = ("recall_at_5", "vector_only_recall_at_5", "recall_at_5_with_skills", "skill_recall")


def gate_problems(report: Dict[str, Any], baseline: Optional[Dict[str, Any]]) -> List[str]:
    """What fails the run: an errored query, or a gated recall (tools at 5 hybrid, vector-only and with skills
    indexed; skills in the group), overall or in any category, more than ``RECALL_TOLERANCE`` below the baseline.

    The per-person case fails it on its own terms, baseline or not: a person's added tool returned to another
    person, an errored person question, or the catalog's recall at 5 with a side pool more than the tolerance
    below this run's without one. A person's recall of their own added tools is held to the baseline's once the
    baseline has it.
    """
    problems: List[str] = []
    metrics = report.get("metrics") or {}
    if metrics.get("errors"):
        errored = sorted(qid for qid, case in report.get("cases", {}).items() if case.get("error"))
        problems.append("queries that errored: " + ", ".join(errored))
    problems.extend(_person_problems(report, baseline))
    if not baseline:
        return problems
    pairs = [("", metrics, baseline.get("metrics") or {})]
    pairs += [(f"{name} ", now, (baseline.get("categories") or {}).get(name) or {})
              for name, now in (report.get("categories") or {}).items()]
    for label, now, then in pairs:
        for name in GATED_METRICS:
            current, before = now.get(name), then.get(name)
            if isinstance(current, (int, float)) and isinstance(before, (int, float)) \
                    and current < before - RECALL_TOLERANCE:
                problems.append(f"{label}{name} fell from {before:.2f} to {current:.2f} (tolerance {RECALL_TOLERANCE})")
    return problems


def _person_problems(report: Dict[str, Any], baseline: Optional[Dict[str, Any]]) -> List[str]:
    person = report.get("person_tools") or {}
    now = person.get("metrics") or {}
    problems: List[str] = []
    errored = sorted(qid for qid, case in (person.get("cases") or {}).items() if case.get("error"))
    if errored:
        problems.append("person queries that errored: " + ", ".join(errored))
    if now.get("person_leaks"):
        leaked = sorted(f"{qid} to {', '.join(case['leaked_to'])}"
                        for qid, case in (person.get("cases") or {}).items() if case.get("leaked_to"))
        problems.append("a person's added tool was returned to another person: " + "; ".join(leaked))
    with_pool, without = now.get("recall_at_5_with_person_tools"), (report.get("metrics") or {}).get("recall_at_5")
    if isinstance(with_pool, (int, float)) and isinstance(without, (int, float)) \
            and with_pool < without - RECALL_TOLERANCE:
        problems.append(f"recall_at_5 fell from {without:.2f} to {with_pool:.2f} with a person's tools beside the "
                        f"catalog (tolerance {RECALL_TOLERANCE})")
    then = ((baseline or {}).get("person_tools") or {}).get("metrics") or {}
    current, before = now.get("person_recall_at_5"), then.get("person_recall_at_5")
    if isinstance(current, (int, float)) and isinstance(before, (int, float)) and current < before - RECALL_TOLERANCE:
        problems.append(f"person_recall_at_5 fell from {before:.2f} to {current:.2f} (tolerance {RECALL_TOLERANCE})")
    return problems


def render(report: Dict[str, Any], baseline: Optional[Dict[str, Any]]) -> str:
    m, s = report["metrics"], report["settings"]
    diff = compare_to_baseline(report, baseline)
    lines = [f"tool search layer 1: commit {report['commit']} on {report['date']}",
             f"{s['tools']} tools and {s.get('skills', 0)} skills in the catalog; model {s['embedding_model']} "
             f"({s['embedding_dim']} dimensions); top {s['top_k']}", ""]
    rows = []
    for name in ("queries", "passed", "errors", "recall_at_1", "recall_at_5", "mrr", "vector_only_recall_at_1",
                 "vector_only_recall_at_5", "vector_only_mrr", "recall_at_5_with_skills", "displaced",
                 "skill_recall", "skill_recall_at_1", "vector_only_skill_recall",
                 "skills_shown_without_a_skill_answer", "search_p50_ms", "search_p95_ms"):
        then = (diff["metrics"].get(name) or {}).get("baseline")
        rows.append([name, fmt(m.get(name)), fmt(then) if then is not None else "-",
                     fmt(m.get(name) - then, 4) if isinstance(m.get(name), (int, float)) and then is not None else "-"])
    lines.append(markdown_table(["metric", "now", "baseline", "delta"], rows))
    lines.append("")
    cat_rows = [[name, c["queries"], c["passed"], fmt(c["recall_at_5"]), fmt(c["mrr"]),
                 fmt(c["vector_only_recall_at_5"]), fmt(c.get("recall_at_5_with_skills")), fmt(c.get("skill_recall")),
                 fmt(c.get("vector_only_skill_recall"))]
                for name, c in report["categories"].items()]
    lines.append(markdown_table(["category", "queries", "passed", "recall@5", "mrr", "vector-only recall@5",
                                 "recall@5 with skills", "skill recall", "vector-only skill recall"], cat_rows))
    lines.append("")
    sweep = report.get("skill_floor_sweep") or {}
    if sweep:
        lines.append("Skill floor (share of the best tool's score a skill needs), hybrid:")
        lines.append(markdown_table(["floor", "skill recall", "skills shown without a skill answer"],
                                    [[floor, fmt(row["skill_recall"]), fmt(row["skills_shown_without_a_skill_answer"])]
                                     for floor, row in sweep.items()]))
        lines.append("")
    person = report.get("person_tools") or {}
    if person:
        pm = person["metrics"]
        lines.append("A person's added tools beside the catalog (side pool):")
        lines.append(markdown_table(["metric", "now"], [[name, fmt(pm.get(name))] for name in (
            "person_queries", "person_recall_at_5", "person_recall_at_1", "person_vector_only_recall_at_5",
            "person_leaks", "recall_at_5_with_person_tools")]))
        lines.append(markdown_table(
            ["person query", "person", "rank", "vector-only", "keyword-only", "returned to others"],
            [[qid, case["person"], fmt(case["rank_hybrid"]), fmt(case["rank_vector"]), fmt(case["rank_keyword"]),
              ", ".join(case["leaked_to"]) or "-"] for qid, case in person["cases"].items()]))
        if pm.get("displaced_by_person_tools"):
            lines.append("Catalog questions an added tool pushed out of the top 5: "
                         + ", ".join(pm["displaced_by_person_tools"]))
        lines.append("")
    failed = [(qid, case) for qid, case in report["cases"].items() if not case["passed"]]
    if failed:
        lines.append("Failed queries:")
        for qid, case in failed:
            lines.append(f"  {qid}: " + "; ".join(case["failures"]))
        lines.append("")
    lines.append("Per query (information; the gate is on recall at 5, see RECALL_TOLERANCE):")
    lines.extend("  " + line for line in diff_lines(diff))
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Tool search evaluation, layer 1 (retrieval, no model)")
    parser.add_argument("--query", action="append", default=[], help="run this query only (repeatable)")
    parser.add_argument("--keep", action="store_true", help="leave the run's catalog in Valkey")
    parser.add_argument("--write-baseline", action="store_true", help="accept this run as the baseline")
    parser.add_argument("--report", type=Path, default=LATEST_PATH, help="where to write the JSON report")
    args = parser.parse_args(argv)
    try:
        report = run_layer1(query_ids=args.query or None, keep=args.keep)
    except EmbeddingUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 2
    baseline = load_report(BASELINE_PATH)
    write_report(args.report, report)
    print(render(report, baseline))
    if args.write_baseline:
        if args.query:
            print("not writing a baseline from a partial run", file=sys.stderr)
            return 1
        write_report(BASELINE_PATH, report)
        print(f"baseline written: {BASELINE_PATH}")
        return 0
    problems = gate_problems(report, baseline)
    for problem in problems:
        print("FAIL: " + problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
