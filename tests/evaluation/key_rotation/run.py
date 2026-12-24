"""
Motet - Key rotation evaluation: search before and after an organization's key is rotated

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Seeds two organizations (one holds the files, one the memory) on the Docker test stack (real Valkey Search, the
    real embedding server, the stack's Postgres as the record) with what
    an emergency rotation moves:

    - files: the artifact RAG corpus and its distractors, chunked, embedded
      and indexed as ``core.prepare_artifact_index`` does
    - facts: one person's generated facts (``scale.profile``), each with its
      vector and its term postings
    - conversations: the person's generated history, one exchange per
      conversation; every other conversation gets a search summary and is
      shelved (its exchanges leave Valkey and live in ``records.kv``, the
      vectors searched in Postgres)

    It asks every question (each file question hybrid and vector-only, the
    fact questions of the scale scenarios and a sample of fact texts through
    ``hybrid_retrieve``, a sample of live and shelved exchanges through
    ``search_conversations`` with the detailed search), then rotates the
    key with ``rotate_tenant_key``: routine once, then emergency twice (the
    second moves search from a version that is itself a kept one). After
    each rotation it asks every question again and compares with the first
    answers: the same results in the same order, the scores within
    ``SCORE_TOLERANCE``. It then restores shelved conversations and asks
    for them from Valkey.

    The vector transform is orthogonal, so a re-key moves a vector to
    exactly where the new key puts it; any difference is a failure.

Dependencies:
    - tests.evaluation.artifact_rag.layer1: World (files), the corpus
    - tests.evaluation.memory.layer1: World and Surfaces (facts, exchanges, summaries)
    - tests.evaluation.memory.scale: the generated person and history
    - motet.core.security.tenant_key_rotation: rotate_tenant_key
    - motet.core.records.conversation_shelf: shelving, restore, the platform's detailed search
    - motet.core.audit.ingest: drain_tenant (the change stream into ``records.kv``)

Usage:
    # Docker test stack with the embedding server (tests/docker-compose.test.yml, profile workers)
    docker-compose -f tests/docker-compose.test.yml run --rm --no-deps -e MOTET_VAULT_DATABASE_URL= \\
        test-runner python -m tests.evaluation.key_rotation.run --facts 1000 --exchanges 300

Notes:
    - The platform records (vault rows holding the key) are in memory for
      the run; Valkey keys and ``records.kv`` rows of the run's tenants are
      deleted at the end (``--keep`` leaves them).
    - The seat's calls to the platform for shelved rows run the platform's
      functions in this process on the stack's Postgres, and every
      conversation counts as idle (the shelving period is 0 for the run).
    - Exit status 1 when any answer differs or a rotation fails.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
import uuid
from contextlib import ExitStack, nullcontext
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from unittest.mock import patch

SCORE_TOLERANCE = 1e-3
PROJECT = "default"
PERSON = "ada"
Answer = List[Tuple[str, Optional[float]]]


# --- comparing answers -----------------------------------------------------------


def compare(before: Dict[str, Answer], after: Dict[str, Answer]) -> Dict[str, Any]:
    """Per question: ``same`` (ids in order and scores within tolerance), ``order`` (same ids, other order),
    ``scores`` (same order, a score past tolerance) or ``differs`` (other ids); the worst change in an id's score."""
    out: Dict[str, Any] = {"questions": len(before), "same": 0, "order": [], "scores": [], "differs": [],
                           "max_score_delta": 0.0}
    for qid, first in before.items():
        second = after.get(qid, [])
        ids_a, ids_b = [i for i, _ in first], [i for i, _ in second]
        scores_b = dict(second)
        deltas = [abs(a - scores_b[i]) for i, a in first if a is not None and scores_b.get(i) is not None]
        delta = max(deltas, default=0.0)
        out["max_score_delta"] = max(out["max_score_delta"], delta)
        if ids_a == ids_b:
            if delta <= SCORE_TOLERANCE:
                out["same"] += 1
            else:
                out["scores"].append({"q": qid, "delta": round(delta, 6)})
        elif sorted(ids_a) == sorted(ids_b):
            out["order"].append({"q": qid, "before": ids_a, "after": ids_b})
        else:
            out["differs"].append({"q": qid, "before": ids_a, "after": ids_b})
    out["max_score_delta"] = round(out["max_score_delta"], 6)
    return out


def clean(result: Dict[str, Any]) -> bool:
    return not (result["order"] or result["scores"] or result["differs"])


ANSWERED_SHARE = 0.9
UNSEEDED = "unseeded-"  # a question about nothing this run stored: compared, but not expected to find anything


def baseline(first: Dict[str, Dict[str, Answer]]) -> Dict[str, Dict[str, Any]]:
    """Per surface: how many questions about seeded data were asked before any rotation and how many found
    something. A surface that finds nothing before a rotation finds nothing after it, and "the same" would say
    nothing: ``ok`` only when it has such questions and ``ANSWERED_SHARE`` of them are answered."""
    out: Dict[str, Dict[str, Any]] = {}
    for surface, answers in first.items():
        seeded = {qid: answer for qid, answer in answers.items() if not qid.startswith(UNSEEDED)}
        answered = sum(1 for answer in seeded.values() if answer)
        out[surface] = {"questions": len(seeded), "answered": answered,
                        "ok": bool(seeded) and answered >= ANSWERED_SHARE * len(seeded)}
    return out


# --- the organization --------------------------------------------------------------


class Org:
    """One run's files tenant and memory tenant, seeded, with the questions to ask of each."""

    def __init__(self, *, facts: int, exchanges: int, distractors: int, pg: str, sample: int, seed: int) -> None:
        from tests.evaluation.artifact_rag.layer1 import World as FileWorld
        from tests.evaluation.memory.layer1 import World as MemoryWorld, embedding_endpoint

        self.run_id = uuid.uuid4().hex[:6]
        endpoint = embedding_endpoint()
        self.files = FileWorld(endpoint, self.run_id)
        self.memory = MemoryWorld(endpoint)
        self.memory_tenant = f"keyrot-{self.run_id}"
        self.n_facts, self.n_exchanges, self.n_distractors = facts, exchanges, distractors
        self.pg = pg
        self.rng = random.Random(seed)
        self.sample = sample
        self.timings: Dict[str, float] = {}
        self.counts: Dict[str, Any] = {}
        self.file_queries: List[Any] = []
        self.fact_questions: List[Tuple[str, str]] = []
        self.live_questions: List[Tuple[str, str]] = []
        self.shelved_questions: List[Tuple[str, str, str]] = []  # (qid, text, conversation)

    @property
    def tenants(self) -> List[str]:
        return [self.files.home.tenant_id, self.memory_tenant]

    def ctx(self, conversation: str = "ask") -> Any:
        return self.memory.context(tenant_id=self.memory_tenant, project_id=PROJECT, principal_id=PERSON,
                                   conversation_id=f"keyrot-{self.run_id}-{conversation}")

    def connect(self) -> Any:
        import psycopg

        return psycopg.connect(self.pg, autocommit=True)

    # seeding

    def seed_files(self) -> None:
        from tests.evaluation.artifact_rag.corpus import distractor_documents, load_suite

        suite = load_suite()
        t0 = time.perf_counter()
        docs = [d for d in list(suite.documents) + distractor_documents(self.n_distractors) if d.scope == "project"]
        for doc in docs:
            self.files.index(doc)
        self.timings["seed_files_s"] = round(time.perf_counter() - t0, 1)
        self.counts["files"] = len(docs)
        self.counts["chunks"] = self.files.chunks_total
        self.file_queries = [q for q in suite.queries if not q.forbidden and q.scope in ("project", "principal")]

    def seed_memory(self) -> None:
        from motet.core.conversations.registry import register_or_touch_conversation_sync
        from tests.evaluation.memory.layer1 import Surfaces
        from tests.evaluation.memory.scale import exchanges_for, profile, store_generated
        from tests.evaluation.memory.scale_eval import questions

        self.memory.add_tenant(self.memory_tenant)
        t0 = time.perf_counter()
        facts = profile(self.n_facts)
        store_generated(self.memory.manager, self.ctx("seed"), facts)
        self.timings["seed_facts_s"] = round(time.perf_counter() - t0, 1)
        # The scale scenarios' questions ask about facts this run does not store: they check that nothing
        # appears after a rotation that was not found before it.
        self.fact_questions = [(f"{UNSEEDED}{sid}-{i}", step.ask or "") for sid, i, step in questions()]
        self.fact_questions += [(f"fact-{f.key}", f.text) for f in self.rng.sample(facts, min(self.sample, len(facts)))]

        t0 = time.perf_counter()
        now = time.time()
        turns = exchanges_for("history", self.n_exchanges)
        shelve: List[str] = []
        for n, turn in enumerate(turns):
            ctx = self.ctx(f"c{n}")
            register_or_touch_conversation_sync(PROJECT, self.memory_tenant, PERSON, ctx.conversation_id,
                                                title=f"history {n}", agent_id="core.default")
            Surfaces.index_exchange(ctx, turn.user, turn.agent, at=now - 86400.0 * turn.days_ago,
                                    turn_id=f"keyrot-{self.run_id}-t{n}")
            if n % 2:
                Surfaces.store_summary(ctx, f"The person asked: {turn.user}")
                shelve.append(ctx.conversation_id)
                self.shelved_questions.append((f"shelved-{turn.key}", turn.user, ctx.conversation_id))
            else:
                self.live_questions.append((f"live-{turn.key}", turn.user))
        self.timings["seed_exchanges_s"] = round(time.perf_counter() - t0, 1)
        self.live_questions = self.rng.sample(self.live_questions, min(self.sample, len(self.live_questions)))
        self.shelved_questions = self.rng.sample(self.shelved_questions,
                                                 min(self.sample, len(self.shelved_questions)))

        t0 = time.perf_counter()
        self.drain()
        removed = 0
        from motet.core.records.conversation_shelf import shelve_conversation

        with self.connect() as conn:
            for conversation in shelve:
                out = shelve_conversation(self.binary(), conn, self.memory_tenant, PROJECT, conversation)
                if out.get("skipped"):
                    raise RuntimeError(f"shelving {conversation} skipped: {out['skipped']}")
                removed += int(out.get("removed") or 0)
        self.drain()  # the shelved marks reach the record, as the platform's ingest pass takes them
        self.timings["shelve_s"] = round(time.perf_counter() - t0, 1)
        self.counts.update({"facts": self.n_facts, "exchanges": len(turns), "shelved_conversations": len(shelve),
                            "shelved_rows_removed": removed})
        if not removed:
            raise RuntimeError("shelving removed no rows: the shelved half of the history is still in Valkey")

    def redis(self) -> Any:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        return get_sync_redis_client("key_rotation_eval")

    def binary(self) -> Any:
        from motet.core.distributed.redis_manager import get_redis_manager

        return get_redis_manager().get_sync_binary_client("key_rotation_eval_bin")

    def drain(self) -> int:
        """The memory tenant's change stream into ``records.kv``, until empty."""
        from motet.core.audit.ingest import CHANGES, drain_tenant

        written = 0
        with self.connect() as conn:
            for _ in range(1000):
                out = drain_tenant(self.redis(), conn, self.memory_tenant, consumer="key-rotation-eval", spec=CHANGES)
                if not int(out.get("written") or 0):
                    break
                written += int(out["written"])
        self.counts["change_rows_drained"] = self.counts.get("change_rows_drained", 0) + written
        return written

    # asking

    def ask(self) -> Dict[str, Dict[str, Answer]]:
        """Every question's answer: ids best first, with their scores where the surface gives one."""
        from motet.core.security.encryption_service import get_encryption_service

        get_encryption_service().clear_key_cache()
        cache = getattr(self.memory.vector, "_embed_cache", None)
        if cache is not None:
            cache.clear()
        # A command builds its chunk repository afresh; the run keeps one, so it drops the term indexes it holds.
        self.files.repository._term_indexes.clear()
        out: Dict[str, Dict[str, Answer]] = {"files_hybrid": {}, "files_vector": {}, "facts": {},
                                             "conversations_live": {}, "conversations_shelved": {},
                                             "shelved_vectors": {}}
        for query in self.file_queries:
            out["files_hybrid"][query.id] = [(f"{d}#{c}", None) for d, c in self.files.retrieve(query, hybrid=True)]
            out["files_vector"][query.id] = [(f"{d}#{c}", None) for d, c in self.files.retrieve(query, hybrid=False)]
        ctx = self.ctx()
        for qid, text in self.fact_questions:
            items = self.memory.manager.hybrid_retrieve(text, limit=20, motet_context=ctx)
            out["facts"][qid] = [(i.id, float(i.metadata.get("hybrid_score") or 0.0)) for i in items]
        for qid, text in self.live_questions:
            out["conversations_live"][qid] = self._search(ctx, text, include_older=False)
        for qid, text, _conversation in self.shelved_questions:
            out["conversations_shelved"][qid] = self._search(ctx, text, include_older=True)
            out["shelved_vectors"][qid] = self._older_vectors(text)
        return out

    def _older_vectors(self, text: str) -> Answer:
        """The platform's detailed search alone: shelved exchange vectors in Postgres nearest the question."""
        from motet.core.commands.builtin.conversation_shelf import OLDER_SCAN_CAP
        from motet.core.records.conversation_shelf import older_exchanges

        query = self.memory.vector.query_vector(text, tenant_id=self.memory_tenant, project_id=PROJECT)
        with self.connect() as conn:
            found = older_exchanges(conn, self.memory_tenant, PROJECT, PERSON, query, limit=10, cap=OLDER_SCAN_CAP)
        return [(str(row.get("key")), float(sim)) for row, sim in zip(found["rows"], found["similarities"])]

    def _search(self, ctx: Any, text: str, *, include_older: bool) -> Answer:
        found = self.memory.manager.search_conversations(text, limit=5, motet_context=ctx,
                                                         include_older=include_older)
        if include_older and not (found.get("older") or {}).get("searched"):
            raise RuntimeError(f"the detailed search did not run: {found.get('older')}")
        return [(str(r.get("memory_id")), float(r.get("score") or 0.0)) for r in found.get("results") or []]

    def platform_calls(self) -> ExitStack:
        """The seat's calls to the platform for shelved rows, run here on the stack's Postgres."""
        from motet.core.commands.builtin.conversation_shelf import OLDER_SCAN_CAP
        from motet.core.conversations import shelf
        from motet.core.records import conversation_shelf as platform

        def search_older(tenant_id: str, project_id: str, principal_id: str, query_vector: bytes, *, limit: int,
                         at_from: Optional[float] = None, at_to: Optional[float] = None) -> Any:
            with self.connect() as conn:
                answer = platform.older_exchanges(conn, tenant_id, project_id, principal_id, query_vector,
                                                  limit=limit, cap=OLDER_SCAN_CAP, at_from=at_from, at_to=at_to)
            scores = [float(s) for s in answer.get("similarities") or []]
            info = {name: answer.get(name) for name in ("conversations", "scanned", "skipped", "capped")}
            return [(k, m, s) for (k, m), s in zip(shelf._rows(answer), scores)], info

        def search_shelved(tenant_id: str, project_id: str, conversation_ids: Sequence[str], query_vector: bytes,
                           *, per_conversation: int, principal_id: Optional[str] = None) -> Any:
            with self.connect() as conn:
                answer = platform.shelved_exchanges(conn, tenant_id, project_id, conversation_ids, query_vector,
                                                    per_conversation=per_conversation)
            scores = [float(s) for s in answer.get("similarities") or []]
            return [(k, m, s) for (k, m), s in zip(shelf._rows(answer), scores)]

        stack = ExitStack()
        stack.enter_context(patch.object(shelf, "search_older", search_older))
        stack.enter_context(patch.object(shelf, "search_shelved", search_shelved))
        # The run asks more detailed searches than a person may in an hour.
        stack.enter_context(patch.object(shelf, "older_search_slot", lambda *a, **k: nullcontext()))
        # Every conversation counts as idle: the run's conversations were all touched minutes ago.
        stack.enter_context(patch.object(shelf, "shelve_days", lambda: 0))
        return stack

    # rotating

    def rotate(self, *, emergency: bool) -> List[Dict[str, Any]]:
        from motet.core.data_migrations.base import MigrationContext
        from motet.core.data_migrations.record import MemoryDataMigrationRecord
        from motet.core.security.encryption_service import get_encryption_service
        from motet.core.security.tenant_key_rotation import rotate_tenant_key

        service = get_encryption_service()

        def stack_context(tenants: Optional[List[str]] = None) -> MigrationContext:
            return MigrationContext(redis=self.redis(),
                                    redis_binary=self.binary(),
                                    encryption_service=service, tenants=tenants)

        results = []
        with patch("motet.core.data_migrations.runner.stack_context", stack_context):
            for tenant in self.tenants:
                result = rotate_tenant_key(tenant, emergency=emergency, reason="key rotation evaluation",
                                           encryption_service=service, record=MemoryDataMigrationRecord())
                row = result.as_dict()
                if emergency:
                    row["rekey_from_after"] = service.tenant_key_row(tenant, fresh=True).rekey_from
                results.append(row)
        return results

    def restore_and_ask(self, count: int) -> Dict[str, Any]:
        """Restore ``count`` shelved conversations and search for each from Valkey alone."""
        from motet.core.records.conversation_shelf import restore_conversation

        picked = self.shelved_questions[:count]
        found = 0
        missing: List[str] = []
        with self.connect() as conn:
            for qid, text, conversation in picked:
                restore_conversation(self.binary(), conn, self.memory_tenant, PROJECT, conversation)
        ctx = self.ctx()
        for qid, text, conversation in picked:
            results = self.memory.manager.search_conversations(text, limit=5, motet_context=ctx)["results"]
            if any(r.get("conversation_id") == conversation for r in results):
                found += 1
            else:
                missing.append(qid)
        return {"restored": len(picked), "found_in_valkey": found, "missing": missing}

    def cleanup(self) -> Dict[str, int]:
        from motet.core.records import change_log

        out = {"file_keys": self.files.cleanup(), "memory_keys": self.memory.cleanup()}
        with self.connect() as conn:
            change_log.purge_tenant(conn, self.memory_tenant)
        return out


# --- the run ----------------------------------------------------------------------


def main(argv: Optional[Sequence[str]] = None) -> int:
    from tests.evaluation.common import run_identity
    from tests.evaluation.memory.layer1 import EmbeddingUnavailable, _quiet_logs, check_embedding_server, \
        embedding_endpoint
    from tests.fixtures.record_families import memory_records

    parser = argparse.ArgumentParser(description="Search before and after an organization's key is rotated")
    parser.add_argument("--facts", type=int, default=1000)
    parser.add_argument("--exchanges", type=int, default=300)
    parser.add_argument("--distractors", type=int, default=200)
    parser.add_argument("--sample", type=int, default=40, help="Questions per sampled surface")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--seed-only", action="store_true", help="Seed and stop (with --keep, to inspect)")
    parser.add_argument("--report", type=Path, default=Path(__file__).parent / "results" / "latest.json")
    args = parser.parse_args(argv)
    _quiet_logs()
    pg = os.environ.get("MOTET_POSTGRES_URL", "")
    if not pg:
        print("key rotation evaluation cannot run: MOTET_POSTGRES_URL is not set", file=sys.stderr)
        return 2
    os.environ["MOTET_AUDIT_DATABASE_URL"] = pg  # the re-key reads and writes the record here
    try:
        check_embedding_server(embedding_endpoint())
    except EmbeddingUnavailable as exc:
        print(f"key rotation evaluation cannot run: {exc}", file=sys.stderr)
        return 2
    from motet.core.audit.migrate import upgrade

    upgrade(pg)

    report: Dict[str, Any] = {**run_identity(), "kind": "key_rotation", "phases": {}}
    failed = False
    with memory_records():
        org = Org(facts=args.facts, exchanges=args.exchanges, distractors=args.distractors, pg=pg,
                  sample=args.sample, seed=args.seed)
        try:
            with org.platform_calls():
                org.seed_files()
                org.seed_memory()
                print(f"seeded: {json.dumps(org.counts)} {json.dumps(org.timings)}", flush=True)
                print(f"tenants: {org.tenants}", flush=True)
                if args.seed_only:
                    return 0
                first = org.ask()
                report["baseline"] = baseline(first)
                print("baseline: " + " ".join(f"{s}={b['answered']}/{b['questions']}"
                                              for s, b in report["baseline"].items()), flush=True)
                if not all(b["ok"] for b in report["baseline"].values()):
                    print("a surface answers too few of its questions before any rotation: nothing to compare",
                          file=sys.stderr, flush=True)
                    failed = True
                for name, emergency in (("routine", False), ("emergency", True), ("emergency_again", True)):
                    t0 = time.perf_counter()
                    rotations = org.rotate(emergency=emergency)
                    seconds = round(time.perf_counter() - t0, 2)
                    again = org.ask()
                    surfaces = {surface: compare(first[surface], again[surface]) for surface in first}
                    ok = all(clean(s) for s in surfaces.values()) and not any(
                        r.get("rekey_unfinished") or r.get("rekey_from_after") is not None for r in rotations)
                    failed = failed or not ok
                    report["phases"][name] = {"ok": ok, "seconds": seconds, "rotations": rotations,
                                              "surfaces": surfaces}
                    print(f"{name}: ok={ok} seconds={seconds} "
                          + " ".join(f"{s}={v['same']}/{v['questions']}" for s, v in surfaces.items()), flush=True)
                    for surface, result in surfaces.items():
                        for kind in ("order", "scores", "differs"):
                            for row in result[kind][:3]:
                                print(f"  {surface} {kind}: {json.dumps(row)[:600]}", flush=True)
                    for r in rotations:
                        print(f"  {r.get('tenant_id')}: v{r.get('previous_version')}->v{r.get('version')} "
                              f"dv={r.get('derivation_version')} {r.get('seconds')} s "
                              f"ran={r.get('rekey_ran')} failure={r.get('rekey_unfinished')}", flush=True)
                restored = org.restore_and_ask(min(10, len(org.shelved_questions)))
                report["restored"] = restored
                failed = failed or restored["found_in_valkey"] != restored["restored"]
                print(f"restored: {json.dumps(restored)}", flush=True)
            report["counts"], report["timings"] = org.counts, org.timings
        finally:
            report["cleaned"] = {} if args.keep else org.cleanup()
    report["ok"] = not failed
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2, default=str))
    print(f"ok={report['ok']} report: {args.report}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
