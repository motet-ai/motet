"""
Motet - Artifact RAG evaluation, layer 1 (retrieval, no model)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Indexes the evaluation corpus the way ``core.prepare_artifact_index``
    does (the real preparation selector and chunker, the stack's embedding
    model, ``ArtifactChunkRepository.upsert_chunks``) into fresh tenants on
    the Docker test stack's Valkey, then asks every question of
    ``queries.yaml`` through ``ArtifactRagRetriever.retrieve`` with the
    production settings (top 5, hybrid on, the configured weights and
    candidate multiplier, the token budget) and again vector-only, and
    scores what came back. Distractor documents make the project's corpus
    larger than a handful of documents, so the lexical half has to find the
    answering chunk among many.

    The report (``results/layer1-latest.json``) carries the run's settings,
    the headline metrics, each category's numbers and every question's
    ranked chunks for both paths, and what embedded them (the server's
    model, CPU architecture and text backbone); it is compared with the
    baseline recorded on the same architecture and backbone
    (``baseline_layer1.<machine>-<text_backbone>.json``).

Dependencies:
    - motet.core.artifacts.preparation: ArtifactPrepSelector, ArtifactPrepExecutor, ArtifactPrepContext
    - motet.core.rag: ArtifactChunkRepository, ArtifactRagRetriever, ArtifactRetrievalScope
    - motet.core.embedding.client: HttpEmbeddingServiceClient (the sibling embedding server)
    - tests.evaluation.artifact_rag.corpus / scoring, tests.evaluation.common
    - tests.evaluation.memory.layer1: the embedding server check and its health answer (one definition)

Usage:
    # Docker test stack; the embedding server runs in the workers profile
    docker-compose -f tests/docker-compose.test.yml --profile workers up -d embedding-server
    docker-compose -f tests/docker-compose.test.yml run --rm --no-deps \\
        -e MOTET_VAULT_DATABASE_URL= -e MOTET_EVAL_COMMIT=$(git rev-parse --short HEAD) \\
        test-runner python -m tests.evaluation.artifact_rag.layer1

    # one question, keep the run's chunks for inspection
    ... python -m tests.evaluation.artifact_rag.layer1 --query kw_error_code --keep

    # a larger corpus; accept today's results as the baseline
    ... python -m tests.evaluation.artifact_rag.layer1 --distractors 200 --write-baseline

Notes:
    - The tenant's chunk index is created here as the platform creates it
      (``_create_index``); a seat never does.
    - Scope follows the repository's filter: a project-scoped question sees
      every principal's artifacts in the project (the ``other_principal``
      document included), a principal-scoped one sees its own, and nothing
      sees another project's or another tenant's.
    - A question's expected chunks are the chunks the real chunker produced
      whose text contains the expected phrase; a phrase split across a chunk
      boundary is an error on that question.
    - Latency is ``retrieve``'s wall time in this process (embed the
      question, the KNN query, the term index, scoring), after one warm-up call;
      measured in the Docker runner, not on a seat.
    - A run deletes the tenants it created (index and keys) unless ``--keep``.
    - Platform records (the tenant keys the chunks are sealed under) are in
      memory for the run (``tests/fixtures/record_families.memory_records``),
      so the shared Postgres is never written.
    - One baseline per embedding platform. The text backbone runs int8, and
      int8 arithmetic differs by quantized engine (``int8-x86`` on x86 hosts,
      ``int8-qnnpack`` on ARM), so the same corpus ranks differently on each:
      a run is compared with the baseline its own server's ``/healthz`` names,
      and a run on a platform with no baseline fails. Runs on one platform
      repeat exactly.
    - The gate is on recall at 5 against the baseline, with a tolerance
      (``RECALL_TOLERANCE``), not per question: a dependency upgrade can move
      a question near the edge of the top 5 with no change to the code.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence

from motet.core.artifacts.preparation.models import embedding_text
from motet.core.rag.retriever import LEXICAL_CANDIDATES_PER_RESULT
from tests.evaluation.artifact_rag.corpus import (
    DEFAULT_SEED,
    Document,
    Query,
    Suite,
    distractor_documents,
    load_suite,
)
from tests.evaluation.artifact_rag.scoring import (
    TOP_K,
    ChunkKey,
    QueryResult,
    by_category,
    score_query,
    summarize,
)
from tests.evaluation.common import (
    compare_to_baseline,
    diff_lines,
    fmt,
    load_report,
    markdown_table,
    run_identity,
    write_report,
)
from tests.evaluation.memory.layer1 import (
    EmbeddingUnavailable,
    check_embedding_server,
    embedding_endpoint,
    embedding_server_health,
)

HERE = Path(__file__).resolve().parent
BASELINE_PREFIX = "baseline_layer1."
LATEST_PATH = HERE / "results" / "layer1-latest.json"
DEFAULT_DISTRACTORS = 40

# The production retrieval settings (Config.artifact_rag_*), fixed here so a run is comparable with its baseline.
SETTINGS: Dict[str, Any] = {
    "top_k": TOP_K,
    "similarity_threshold": 0.0,
    "token_budget": 4000,
    "vector_weight": 0.5,
    "lexical_weight": 0.5,
    "candidate_multiplier": 10,
    "chunk_size": 2000,
    "chunk_overlap": 300,
}

ROLE = "user"


@dataclass(frozen=True)
class Place:
    """Where a document is indexed and a question is asked from."""
    tenant_id: str
    project_id: str
    principal_id: str


class World:
    """One repository and retriever on the test stack's Valkey and embedding server, with the run's places."""

    def __init__(self, endpoint: str, run_id: str) -> None:
        from motet.core.distributed.redis_manager import get_redis_manager
        from motet.core.embedding.backends import DEFAULT_EMBEDDING_MODEL
        from motet.core.embedding.client import HttpEmbeddingServiceClient
        from motet.core.rag import ArtifactChunkRepository, ArtifactRagRetriever

        # The stack's text model (the server loads whatever model a request names, so the client must name it).
        self.embedder = HttpEmbeddingServiceClient(
            endpoint=endpoint, default_model=os.environ.get("MOTET_EMBEDDING_MODEL") or DEFAULT_EMBEDDING_MODEL)
        # The server's model decides the dimension (a known model answers from the table, any other is asked).
        self.embedding_dim = int(self.embedder.get_embedding_dimension())
        self.redis = get_redis_manager().get_sync_binary_client("artifact_rag_valkey")
        self.repository = ArtifactChunkRepository(redis_client=self.redis, embedding_dim=self.embedding_dim)
        # The retriever embeds questions as queries; chunks are embedded as documents when written.
        self.retriever = ArtifactRagRetriever(repository=self.repository, embedding_fn=self._embed_query)
        home_tenant = f"rageval-{run_id}"
        self.home = Place(home_tenant, "default", "reader")
        self.places = {
            "project": self.home,
            "other_project": Place(home_tenant, "other", "reader"),
            "other_principal": Place(home_tenant, "default", "someone-else"),
            "other_tenant": Place(f"rageval-{run_id}-x", "default", "reader"),
        }
        self.tenants: List[str] = []
        self.chunks_total = 0


    def _embed_query(self, text: str) -> List[float]:
        return self.embedder.embed(text, kind="query")

    def add_tenant(self, tenant_id: str) -> None:
        if tenant_id in self.tenants:
            return
        self.repository._create_index(tenant_id=tenant_id, index_name=self.repository.index_name(tenant_id))
        self.tenants.append(tenant_id)

    def index(self, doc: Document) -> List[Any]:
        """Index ``doc`` as ``core.prepare_artifact_index`` would: select, prepare, embed, upsert. Returns its chunks."""
        from motet.core.artifacts.preparation import (
            ArtifactPayloadInfo,
            ArtifactPrepContext,
            ArtifactPrepExecutor,
            ArtifactPrepSelector,
        )

        place = self.places[doc.scope]
        self.add_tenant(place.tenant_id)
        payload = doc.text.encode("utf-8")
        artifact = SimpleNamespace(
            id=doc.id, kind="source", created_at=time.time(), expires_at=None, metadata={}, source_artifact_id=None,
        )
        context = ArtifactPrepContext(
            artifact=artifact,
            payload=doc.text,
            payload_info=ArtifactPayloadInfo(
                content_type="text/markdown", extension=".md", bytes=len(payload),
                content_hash=hashlib.sha256(payload).hexdigest(), filename=doc.file or f"{doc.id}.md",
            ),
            source_artifact_id=doc.id,
            tenant_id=place.tenant_id, principal_id=place.principal_id, project_id=place.project_id,
            conversation_id="", role=ROLE,
            config={"chunk_size": SETTINGS["chunk_size"], "chunk_overlap": SETTINGS["chunk_overlap"]},
        )
        selection = ArtifactPrepSelector().select(context)
        result = ArtifactPrepExecutor().execute(strategy=selection.strategy, plan=selection.plan, context=context)
        if not result.chunks:
            raise RuntimeError(f"{doc.id}: the {selection.plan.strategy_id} strategy produced no chunks")
        embeddings = self.embedder.embed_batch([embedding_text(chunk) for chunk in result.chunks])
        self.repository.upsert_chunks(result.chunks, embeddings, replace_source=True)
        if doc.scope == "project":
            self.chunks_total += len(result.chunks)
        return result.chunks

    def retrieve(self, query: Query, *, hybrid: bool) -> List[ChunkKey]:
        """The chunks ``retrieve`` returns for ``query``, in rank order, as (document, chunk index)."""
        from motet.core.rag import ArtifactRetrievalScope

        selection = self.retriever.retrieve(
            query_text=query.ask,
            tenant_id=self.home.tenant_id, project_id=self.home.project_id, principal_id=self.home.principal_id,
            role=ROLE, conversation_id=None,
            scope=ArtifactRetrievalScope.PRINCIPAL if query.scope == "principal" else ArtifactRetrievalScope.PROJECT,
            top_k=SETTINGS["top_k"], similarity_threshold=SETTINGS["similarity_threshold"],
            token_budget=SETTINGS["token_budget"], hybrid_enabled=hybrid,
            vector_weight=SETTINGS["vector_weight"], lexical_weight=SETTINGS["lexical_weight"],
            candidate_multiplier=SETTINGS["candidate_multiplier"],
        )
        return [(chunk.source_artifact_id, int(chunk.chunk_index)) for chunk in selection.chunks]

    def warm_up(self) -> None:
        """One embed and one search, so the first timed question pays no connection setup."""
        self.retrieve(Query(id="warmup", category="semantic", ask="warm up"), hybrid=True)

    def cleanup(self) -> int:
        """Drop the run's tenant indexes and delete their keys. Returns keys deleted."""
        deleted = 0
        for tenant in self.tenants:
            try:
                self.redis.execute_command("FT.DROPINDEX", self.repository.index_name(tenant))
            except Exception:  # noqa: BLE001 - an index already gone is fine
                pass
            for pattern in (f"{tenant}:*",):  # every key of a tenant starts with it
                batch = list(self.redis.scan_iter(match=pattern, count=500))
                if batch:
                    deleted += int(self.redis.delete(*batch) or 0)
        return deleted


def expected_keys(query: Query, chunks_by_doc: Dict[str, List[Any]]) -> List[ChunkKey]:
    """The chunks whose text holds an expected phrase. Raises when a phrase is in no chunk."""
    keys: List[ChunkKey] = []
    for expect in query.expect:
        hits = [(expect.doc, int(c.chunk_index)) for c in chunks_by_doc.get(expect.doc, []) if expect.phrase in c.content_text]
        if not hits:
            raise ValueError(f"phrase {expect.phrase!r} is in no chunk of {expect.doc} (split across a boundary?)")
        keys.extend(hits)
    return sorted(set(keys))


def run_layer1(
    *,
    distractors: int = DEFAULT_DISTRACTORS,
    seed: int = DEFAULT_SEED,
    query_ids: Optional[Sequence[str]] = None,
    keep: bool = False,
    suite: Optional[Suite] = None,
) -> Dict[str, Any]:
    """Index the corpus, ask every question both ways, and return the report."""
    endpoint = embedding_endpoint()
    check_embedding_server(endpoint)
    health = embedding_server_health(endpoint)
    suite = suite or load_suite()
    from tests.fixtures.record_families import memory_records

    run_id = uuid.uuid4().hex[:8]
    world = World(endpoint, run_id)
    documents = list(suite.documents) + distractor_documents(distractors, seed)
    # A project-wide question sees every principal's artifacts in the project; a principal-scoped one sees its own.
    in_scope = {
        "project": {d.id for d in documents if d.scope in ("project", "other_principal")},
        "principal": {d.id for d in documents if d.scope == "project"},
    }
    results: List[QueryResult] = []
    # In-memory platform records (the tenant keys the chunks are sealed under): the run touches no shared Postgres.
    with memory_records():
        try:
            chunks_by_doc: Dict[str, List[Any]] = {}
            for doc in documents:
                chunks_by_doc[doc.id] = world.index(doc)
            world.warm_up()
            queries = [q for q in suite.queries if not query_ids or q.id in set(query_ids)]
            for query in queries:
                error: Optional[str] = None
                expected: List[ChunkKey] = []
                ranked_hybrid: List[ChunkKey] = []
                ranked_vector: List[ChunkKey] = []
                latency: Optional[float] = None
                try:
                    expected = expected_keys(query, chunks_by_doc)
                    t0 = time.perf_counter()
                    ranked_hybrid = world.retrieve(query, hybrid=True)
                    latency = (time.perf_counter() - t0) * 1000.0
                    ranked_vector = world.retrieve(query, hybrid=False)
                except Exception as exc:  # noqa: BLE001 - the question's error is its result
                    error = f"{type(exc).__name__}: {exc}"
                results.append(score_query(
                    query_id=query.id, category=query.category, ask=query.ask, scope=query.scope,
                    expected=expected, forbidden_docs=query.forbidden, in_scope_docs=in_scope[query.scope],
                    ranked_hybrid=ranked_hybrid, ranked_vector=ranked_vector, latency_ms=latency, error=error,
                ))
            report = {
                **run_identity(),
                "settings": {
                    **SETTINGS,
                    "distractors": distractors, "seed": seed,
                    "documents": len([d for d in documents if d.scope == "project"]),
                    "chunks_total": world.chunks_total,
                    "vector_candidates": SETTINGS["top_k"] * SETTINGS["candidate_multiplier"],
                    "lexical_candidates": SETTINGS["top_k"] * LEXICAL_CANDIDATES_PER_RESULT,
                    "embedding_dim": world.embedding_dim,
                    "embedding_model": health["model"],
                    "embedding_platform": embedding_platform(health),
                },
                "metrics": summarize(results),
                "categories": by_category(results),
                "cases": {r.id: r.to_case() for r in results},
            }
        finally:
            if keep:
                print(f"kept tenants {world.tenants}", file=sys.stderr)
            else:
                world.cleanup()
    return report


# How far a recall metric may fall below the baseline before the run fails. A question near the
# edge of the top 5 can pass in one run and fail in the next without any change to the code, so a
# per-question regression gate would fail on noise. The floor is wide enough for two questions out
# of 46 and narrow enough to catch a change that loses the lexical half or the vector half.
RECALL_TOLERANCE = 0.07
GATED_METRICS = ("recall_at_5", "vector_only_recall_at_5")


UNREPORTED_PLATFORM = "unreported"


def embedding_platform(health: Dict[str, Any]) -> str:
    """What computed a server's vectors, as the name its baseline is filed under: ``x86_64-int8-x86``;
    ``unreported`` for a server whose ``/healthz`` names no ``machine`` or ``text_backbone`` (a build older than
    those fields), under which no baseline is ever filed."""
    machine, backbone = health.get("machine"), health.get("text_backbone")
    return f"{machine}-{backbone}" if machine and backbone else UNREPORTED_PLATFORM


def baseline_path(report: Dict[str, Any]) -> Path:
    """The baseline a report is compared with: the one recorded on the same embedding platform."""
    return HERE / f"{BASELINE_PREFIX}{report['settings']['embedding_platform']}.json"


def baseline_paths() -> List[Path]:
    """Every recorded baseline."""
    return sorted(HERE.glob(f"{BASELINE_PREFIX}*.json"))


def no_baseline_problem(report: Dict[str, Any]) -> str:
    """What a run on an embedding platform with no baseline is told."""
    if report["settings"]["embedding_platform"] == UNREPORTED_PLATFORM:
        return ("the embedding server does not report its platform (machine and text_backbone in /healthz), so "
                "there is no baseline to compare with; run against a server built from this tree")
    recorded = ", ".join(path.name[len(BASELINE_PREFIX):-len(".json")] for path in baseline_paths()) or "none"
    return (f"no baseline for embedding platform {report['settings']['embedding_platform']} (recorded: {recorded}). "
            "If stacks ship this platform, record one with --write-baseline; if not, the embedding server is not "
            "running what ships")


def gate_problems(report: Dict[str, Any], baseline: Optional[Dict[str, Any]]) -> List[str]:
    """What fails the run: a chunk from outside the asker's scope, an errored question, or recall at 5 (hybrid or
    vector-only, overall or in any category) more than ``RECALL_TOLERANCE`` below the baseline."""
    problems = []
    metrics = report.get("metrics") or {}
    if metrics.get("isolation_violations"):
        problems.append(f"{metrics['isolation_violations']} chunk(s) returned from outside the asker's scope")
    if metrics.get("errors"):
        errored = sorted(cid for cid, case in report.get("cases", {}).items() if case.get("error"))
        problems.append("questions that errored: " + ", ".join(errored))
    if not baseline:
        return problems
    pairs = [("", metrics, baseline.get("metrics") or {})]
    pairs += [(f"{name} ", now, (baseline.get("categories") or {}).get(name) or {})
              for name, now in (report.get("categories") or {}).items()]
    for label, now, then in pairs:
        for name in GATED_METRICS:
            current, allowed = now.get(name), then.get(name)
            if isinstance(current, (int, float)) and isinstance(allowed, (int, float)) and current < allowed - RECALL_TOLERANCE:
                problems.append(f"{label}{name} fell to {current:.2f} from the baseline's {allowed:.2f}")
    return problems


def render(report: Dict[str, Any], baseline: Optional[Dict[str, Any]]) -> str:
    """The run as text: settings, metrics against the baseline, categories, failures."""
    settings = report["settings"]
    metrics = report["metrics"]
    diff = compare_to_baseline(report, baseline)
    lines = [
        f"artifact RAG layer 1: commit {report['commit']} on {report['date']}",
        f"embedded by {settings['embedding_model']} on {settings['embedding_platform']}",
        f"{settings['documents']} documents ({settings['distractors']} distractors), {settings['chunks_total']} chunks; "
        f"{settings['vector_candidates']} vector candidates; the term index names up to {settings['lexical_candidates']} lexical candidates over the project",
        "",
    ]
    rows = []
    for name, value in metrics.items():
        delta = (diff["metrics"].get(name) or {}).get("delta")
        rows.append([name, fmt(value), fmt((diff["metrics"].get(name) or {}).get("baseline")),
                     ("" if delta is None else f"{delta:+.4f}" if isinstance(delta, float) else f"{delta:+d}")])
    lines.append(markdown_table(["metric", "now", "baseline", "delta"], rows))
    lines.append("")
    cat_rows = [[name, c["queries"], c["passed"], fmt(c["recall_at_5"]), fmt(c["mrr"]),
                 fmt(c["vector_only_recall_at_5"]), fmt(c["vector_only_mrr"])]
                for name, c in report["categories"].items()]
    lines.append(markdown_table(["category", "queries", "passed", "recall@5", "mrr", "vector-only recall@5",
                                 "vector-only mrr"], cat_rows))
    lines.append("")
    failed = [(cid, case) for cid, case in report["cases"].items() if not case["passed"]]
    if failed:
        lines.append("Failed questions:")
        for cid, case in failed:
            lines.append(f"  {cid}: " + "; ".join(case["failures"]))
        lines.append("")
    lines.append("Per question (information; the gate is on recall at 5, see RECALL_TOLERANCE):")
    lines.extend("  " + line for line in diff_lines(diff))
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Artifact RAG evaluation, layer 1 (retrieval, no model)")
    parser.add_argument("--distractors", type=int, default=DEFAULT_DISTRACTORS, help="generated documents added to the project")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="the distractors' seed")
    parser.add_argument("--query", action="append", default=[], help="run this question only (repeatable)")
    parser.add_argument("--keep", action="store_true", help="leave the run's chunks in Valkey")
    parser.add_argument("--write-baseline", action="store_true", help="accept this run as the baseline")
    args = parser.parse_args(argv)
    try:
        report = run_layer1(distractors=args.distractors, seed=args.seed, query_ids=args.query or None, keep=args.keep)
    except EmbeddingUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 2
    baseline = load_report(baseline_path(report))
    write_report(LATEST_PATH, report)
    print(render(report, baseline))
    if args.write_baseline:
        if args.query:
            print("not writing a baseline from a partial run", file=sys.stderr)
            return 1
        if report["settings"]["embedding_platform"] == UNREPORTED_PLATFORM:
            print("not writing a baseline for a server that does not report its platform", file=sys.stderr)
            return 1
        write_report(baseline_path(report), report)
        print(f"baseline written: {baseline_path(report)}")
        return 0
    problems = gate_problems(report, baseline) + ([] if baseline else [no_baseline_problem(report)])
    for problem in problems:
        print("FAIL: " + problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
