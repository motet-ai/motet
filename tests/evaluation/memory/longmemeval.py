"""
Motet - Memory evaluation on LongMemEval-S: conversation search retrieval

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    Measures conversation search on LongMemEval-S, a public benchmark of
    500 questions, each asked after its own history of about 48 chat
    sessions (about 115k tokens). For each question the person's history is
    written as transcript records, one per user message and the reply that
    follows it, the way ``core.memory_index_exchange`` writes a finished
    turn; each session is its own conversation, dated as the benchmark
    dates it. The question is then asked through the search
    ``core.conversation_search`` runs (``MemoryManager.search_conversations``,
    limit 5, from a new conversation), and the sessions of the five results
    are scored against the question's answer sessions:

    - ``recall_all_at_5``: every answer session is among them;
    - ``any_hit_at_5``: at least one is;
    - ``fractional_recall_at_5``: the share of answer sessions found.

    The same search runs a second time with the sealed term index offering
    no candidates (``vector_only``), to separate the embedding from the
    keyword path. Then the search's own scoring
    (``conversation_search.score_candidates``) gives every record it could
    return with the scores it gave them, and each rule in ``VARIANTS``
    ranks that pool: the search's own rule (``current``, which must
    reproduce ``hybrid``: date phrases rank unless the question asks when
    something was said, records near the best match are kept, one record
    per conversation), each of those alone, the strict rule (date phrases
    filter, the floor alone, records of one conversation side by side) and
    a wider margin. Each search also reports how many sessions it returned
    and what share of them answer (precision). No model is called: this is retrieval only, not answer
    accuracy. Abstention questions (ids ending ``_abs``) have no answer to
    retrieve and are left out unless ``--include-abstention``.

    Each question runs as a fresh tenant and person and is cleaned up
    before the next. Results are appended to a JSON-lines file as each
    question finishes, so a long run can be stopped and resumed
    (``--resume``) and is reported from whatever it holds.

Dependencies:
    - tests.evaluation.memory.layer1: World (the test stack's Valkey and embedding server), Surfaces
    - tests.evaluation.common: report helpers
    - The dataset ``longmemeval_s_cleaned.json`` from the Hugging Face
      dataset ``xiaowu0162/longmemeval-cleaned`` (MIT), downloaded on first
      use into ``results/longmemeval/`` (ignored, about 280 MB)

Usage:
    # Docker test stack, embedding server up (as layer 1); a stratified sample of 50 answerable questions
    docker-compose -f tests/docker-compose.test.yml run --rm --no-deps -e MOTET_VAULT_DATABASE_URL= \\
        -e MOTET_EVAL_COMMIT=$(git rev-parse --short HEAD) test-runner \\
        python -m tests.evaluation.memory.longmemeval --sample 50

    # continue a stopped run, or report it without running more
    ... python -m tests.evaluation.memory.longmemeval --resume results/longmemeval/run-<tag>.jsonl
    ... python -m tests.evaluation.memory.longmemeval --resume results/longmemeval/run-<tag>.jsonl --limit 0

Notes:
    - A question's history is about 240 transcript records. Each is
      embedded once when written; at about 1.4 s a record on an ARM Mac's
      embedding server, a question takes about six minutes and the full
      set days. ``MOTET_MEMORY_EVAL_EMBEDDING_ENDPOINT`` points the run at
      a faster server.
    - The history keeps the benchmark's dates and the question is asked at
      its own date: the search reads its date phrases ("last Thursday",
      "in December") against the question's date, not the clock. Nothing
      in the run deletes records by age.
    - The five results are transcript records, so they may come from
      fewer than five sessions: stricter than a benchmark that ranks whole
      sessions.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
import urllib.request
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple
from unittest.mock import patch

from motet.core.memory.conversation_search import SEARCH_NEAR_BEST
from tests.evaluation.common import fmt, markdown_table, percentile, run_identity, write_report

HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / "results" / "longmemeval"
DATA_PATH = DATA_DIR / "longmemeval_s_cleaned.json"
DATA_URL = "https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/resolve/main/longmemeval_s_cleaned.json"
LATEST_PATH = DATA_DIR / "longmemeval-latest.json"
DATE_FORMAT = "%Y/%m/%d (%a) %H:%M"
DEFAULT_SEED = 20261101
TOP_K = 5
METRICS = ("recall_all_at_5", "any_hit_at_5", "fractional_recall_at_5")


# ---------------------------------------------------------------------------
# The dataset (pure: unit tested)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Exchange:
    """One transcript record: what the person said and the reply that followed, at a time."""

    session_id: str
    index: int
    user: str
    agent: str
    at: float


def is_abstention(question: Dict[str, Any]) -> bool:
    """An abstention question asks about something the history never says."""
    return str(question["question_id"]).endswith("_abs")


def parse_date(raw: str) -> float:
    """A LongMemEval date (``2023/05/20 (Sat) 02:21``, UTC) as epoch seconds."""
    return datetime.strptime(raw.strip(), DATE_FORMAT).replace(tzinfo=timezone.utc).timestamp()


def session_exchanges(session_id: str, turns: Sequence[Dict[str, Any]], start: float) -> List[Exchange]:
    """A session's turns as transcript records: each run of user messages with the assistant message after it.

    Records are one second apart from ``start``, in order. A run of user
    messages with no reply after it is a record with an empty reply; an
    assistant message with no user message before it is left out, as a
    turn always starts with the person.
    """
    out: List[Exchange] = []
    pending: List[str] = []
    for turn in turns:
        role, text = turn.get("role"), str(turn.get("content") or "")
        if role == "user":
            if text.strip():
                pending.append(text)
        elif role == "assistant" and pending:
            out.append(Exchange(session_id, len(out), "\n".join(pending), text, start + len(out)))
            pending = []
    if pending:
        out.append(Exchange(session_id, len(out), "\n".join(pending), "", start + len(out)))
    return out


def history(question: Dict[str, Any], now: float) -> List[Exchange]:
    """Every transcript record of a question's history, shifted so the question is asked at ``now``."""
    offset = now - parse_date(question["question_date"])
    out: List[Exchange] = []
    for session_id, raw_date, turns in zip(question["haystack_session_ids"], question["haystack_dates"],
                                           question["haystack_sessions"]):
        out.extend(session_exchanges(str(session_id), turns, parse_date(raw_date) + offset))
    return out


def stratified_sample(questions: Sequence[Dict[str, Any]], n: int, seed: int = DEFAULT_SEED) -> List[Dict[str, Any]]:
    """``n`` questions in proportion to their types (largest remainder), chosen at random within each type.

    The same questions, seed and ``n`` give the same sample, in dataset order.
    """
    if n >= len(questions):
        return list(questions)
    by_type: Dict[str, List[int]] = {}
    for i, q in enumerate(questions):
        by_type.setdefault(str(q["question_type"]), []).append(i)
    total = len(questions)
    quotas = {t: n * len(ids) / total for t, ids in by_type.items()}
    counts = {t: int(q) for t, q in quotas.items()}
    left = n - sum(counts.values())
    for t in sorted(quotas, key=lambda t: (-(quotas[t] - counts[t]), t))[:left]:
        counts[t] += 1
    rng = random.Random(seed)
    chosen: List[int] = []
    for t in sorted(by_type):
        chosen.extend(rng.sample(by_type[t], counts[t]))
    return [questions[i] for i in sorted(chosen)]


def score(answer_sessions: Iterable[str], retrieved_sessions: Sequence[str]) -> Dict[str, float]:
    """The question's scores from the sessions of its top results (in rank order, repeats allowed)."""
    answers = set(str(s) for s in answer_sessions)
    found = answers & set(str(s) for s in retrieved_sessions[:TOP_K])
    if not answers:
        raise ValueError("a scored question needs at least one answer session")
    return {"recall_all_at_5": 1.0 if found == answers else 0.0,
            "any_hit_at_5": 1.0 if found else 0.0,
            "fractional_recall_at_5": len(found) / len(answers)}


@dataclass(frozen=True)
class Candidate:
    """One transcript record the search could return, with what the search made of it."""

    memory_id: str
    session_id: str
    at: float
    fused: float
    inside: bool  # inside the question's window (no window: inside)
    clears: bool  # clears one of the search's floors on its own


#: The rules measured on the search's candidates. ``current`` is the search's own and must reproduce ``hybrid``;
#: ``strict`` is the rule before it. ``dates``: ``hard`` keeps only records inside the question's window; ``soft``
#: ranks them first and fills from outside, unless the question asks when something was said. ``relative``: once a
#: record clears the floor, records within this much of the best fused score are kept too. ``per_conversation``:
#: one record (the best) per conversation.
VARIANTS: Dict[str, Dict[str, Any]] = {
    "current": {"dates": "soft", "relative": SEARCH_NEAR_BEST, "per_conversation": True},
    "strict": {"dates": "hard", "relative": None, "per_conversation": False},
    "soft_dates": {"dates": "soft", "relative": None, "per_conversation": False},
    "per_conversation": {"dates": "hard", "relative": None, "per_conversation": True},
    "relative_0.10": {"dates": "hard", "relative": 0.10, "per_conversation": False},
    "combined_0.10": {"dates": "soft", "relative": 0.10, "per_conversation": True},
}


def rank(pool: Sequence[Candidate], *, strict: bool, dates: str, relative: Optional[float],
         per_conversation: bool) -> List[str]:
    """The sessions of the top five records under one rule, best first.

    ``strict``: the search keeps this question to its window (``since`` /
    ``until``, or the question asks when something was said).
    """
    considered = [c for c in pool if c.inside] if dates == "hard" or strict else list(pool)
    kept = [c for c in considered if c.clears]
    if relative is not None and kept:
        best = max(c.fused for c in kept)
        kept = [c for c in considered if c.clears or c.fused >= best - relative]
    kept.sort(key=lambda c: (c.inside, c.fused, c.at), reverse=True)
    sessions: List[str] = []
    for c in kept:
        if per_conversation and c.session_id in sessions:
            continue
        sessions.append(c.session_id)
    return sessions[:TOP_K]


def searches_in(rows: Sequence[Dict[str, Any]]) -> List[str]:
    """The searches the rows hold: ``hybrid``, ``vector_only``, then each measured rule."""
    return [s for s in ("hybrid", "vector_only", *VARIANTS) if any(r.get(s) for r in rows)]


def aggregate(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Mean scores overall and per question type, for each search the rows hold.

    Beside the scores: ``results_mean`` (sessions returned, of at most five)
    and ``precision`` (the share of them that are answer sessions), how much
    a rule returns that does not answer.
    """
    def means(subset: Sequence[Dict[str, Any]], search: str) -> Dict[str, Optional[float]]:
        scored = [r for r in subset if r.get(search) and r[search].get("scores")]
        out: Dict[str, Optional[float]] = {
            m: (round(sum(r[search]["scores"][m] for r in scored) / len(scored), 4) if scored else None)
            for m in METRICS}
        returned = [r[search]["sessions"][:TOP_K] for r in scored]
        hits = sum(sum(1 for s in got if s in set(r["answer_sessions"])) for r, got in zip(scored, returned))
        total = sum(len(got) for got in returned)
        out["results_mean"] = round(total / len(scored), 2) if scored else None
        out["precision"] = round(hits / total, 4) if total else None
        return out | {"questions": len(scored)}

    answerable = [r for r in rows if not r["abstention"]]
    types = sorted({r["question_type"] for r in answerable})
    searches = searches_in(rows)
    return {
        "questions": len(rows),
        "answerable": len(answerable),
        "abstention": len(rows) - len(answerable),
        "errors": sum(1 for r in rows if r.get("error")),
        "searches": searches,
        "current_reproduces_hybrid": sum(1 for r in rows if r.get("current_matches_hybrid") is True),
        "current_differs_from_hybrid": sum(1 for r in rows if r.get("current_matches_hybrid") is False),
        "overall": {s: means(answerable, s) for s in searches},
        "by_type": {t: {s: means([r for r in answerable if r["question_type"] == t], s)
                        for s in searches} for t in types},
        "records_per_question_p50": percentile([r["records"] for r in rows], 50),
        "seconds_per_question_p50": percentile([r["write_seconds"] + r["search_seconds"] for r in rows], 50),
        "search_ms_p50": percentile([r["hybrid"]["latency_ms"] for r in rows if r.get("hybrid")], 50),
        "search_ms_p95": percentile([r["hybrid"]["latency_ms"] for r in rows if r.get("hybrid")], 95),
    }


def load_dataset(path: Path = DATA_PATH) -> List[Dict[str, Any]]:
    """The questions, downloading the file on first use."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        print(f"downloading {DATA_URL} (about 280 MB) to {path}", file=sys.stderr)
        partial = path.with_suffix(".part")
        urllib.request.urlretrieve(DATA_URL, partial)  # noqa: S310 - a fixed https URL
        partial.rename(path)
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# One question against the memory stack
# ---------------------------------------------------------------------------


def conversation_for(question_id: str, session_id: str) -> str:
    """The conversation id a history session is written under."""
    return f"lme-{question_id}-{session_id}"


def turn_for(question_id: str, ex: Exchange) -> str:
    """The turn id a transcript record is written under."""
    return f"lme-{question_id}-{ex.session_id}-{ex.index}"


@contextmanager
def asked_at(moment: datetime) -> Iterator[None]:
    """The search reads the question's date phrases against ``moment`` instead of the clock."""
    from motet.core.memory import conversation_search as cs

    real = cs.parse_date_range
    with patch.object(cs, "parse_date_range", lambda question, now=None: real(question, now=moment)):
        yield


def candidate_pool(world: Any, ask: Any, question: str, moment: datetime,
                   record_of: Dict[str, Exchange]) -> Tuple[List[Candidate], Any]:
    """Every record the search could return for ``question`` as it scored them, and the search's candidates."""
    from motet.core.memory import conversation_search as cs

    found = cs.score_candidates(world.manager, ask, question, exclude_conversation=ask.conversation_id, now=moment)
    pool = [Candidate(memory_id=e.row.id, session_id=record_of[e.row.id].session_id, at=record_of[e.row.id].at,
                      fused=e.fused, inside=e.inside, clears=e.clears)
            for e in found.exchanges if e.row.id in record_of]
    return pool, found


def run_question(world: Any, question: Dict[str, Any], run_tag: str, *, keep: bool = False) -> Dict[str, Any]:
    """Write one question's history, search it (today's search twice, then each rule), score, clean up.

    Never raises for a failed search.
    """
    from motet.core.memory import conversation_search as cs
    from tests.evaluation.memory.layer1 import Surfaces

    qid = str(question["question_id"])
    tenant = f"memeval-lme-{run_tag}-{qid}"[:60]
    world.tenants = []
    world.add_tenant(tenant)
    asked = parse_date(question["question_date"])
    moment = datetime.fromtimestamp(asked, timezone.utc)
    records = history(question, asked)
    record_of = {cs.exchange_id(conversation_for(qid, ex.session_id), turn_for(qid, ex)): ex for ex in records}
    session_of = {conversation_for(qid, s): s for s in question["haystack_session_ids"]}
    row: Dict[str, Any] = {"question_id": qid, "question_type": question["question_type"],
                           "abstention": is_abstention(question), "records": len(records),
                           "answer_sessions": list(question["answer_session_ids"]), "error": None}
    try:
        t0 = time.perf_counter()
        written = 0
        for ex in records:
            ctx = world.context(tenant_id=tenant, project_id="default", principal_id="person",
                                conversation_id=conversation_for(qid, ex.session_id))
            if Surfaces.index_exchange(ctx, ex.user, ex.agent, at=ex.at, turn_id=turn_for(qid, ex)):
                written += 1
        row["written"] = written
        row["write_seconds"] = round(time.perf_counter() - t0, 1)
        t1 = time.perf_counter()
        ask = world.context(tenant_id=tenant, project_id="default", principal_id="person",
                            conversation_id=f"lme-{qid}-ask-{uuid.uuid4().hex[:6]}")
        text = str(question["question"])
        scored = not row["abstention"]
        for search, vector_only in (("hybrid", False), ("vector_only", True)):
            with asked_at(moment):
                out = Surfaces.search(ask, text, vector_only=vector_only)
            sessions = [session_of.get(r.get("conversation_id"), "?") for r in out["results"]]
            row[search] = {"sessions": sessions, "via": [r.get("via") for r in out["results"]],
                           "latency_ms": round(out["latency_ms"], 1), "error": out["error"],
                           "scores": score(question["answer_session_ids"], sessions)
                           if scored and not out["error"] else None}
            if out["error"]:
                row["error"] = out["error"]
        pool, found = candidate_pool(world, ask, text, moment, record_of)
        row["window"] = cs._window_view(found.window)
        row["pool"] = len(pool)
        for name, rule in VARIANTS.items():
            sessions = rank(pool, strict=found.strict, **rule)
            row[name] = {"sessions": sessions,
                         "scores": score(question["answer_session_ids"], sessions) if scored else None}
        row["current_matches_hybrid"] = row["current"]["sessions"] == row["hybrid"]["sessions"]
        row["search_seconds"] = round(time.perf_counter() - t1, 1)
    except Exception as exc:  # noqa: BLE001 - one question's failure is reported, and the run goes on
        row["error"] = f"{type(exc).__name__}: {exc}"
        row.setdefault("write_seconds", 0.0)
        row.setdefault("search_seconds", 0.0)
        print(f"question {qid} failed: {row['error']}", file=sys.stderr)
    finally:
        if not keep:
            row["keys_cleaned"] = world.cleanup()
    return row


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def render(report: Dict[str, Any]) -> str:
    """The run as tables: each search overall, per question type, cost."""
    agg = report["aggregate"]
    searches = agg.get("searches") or ["hybrid", "vector_only"]
    lines = [f"LongMemEval-S, conversation search — {report['date']} at {report['commit']} "
             f"({agg['answerable']} answerable questions of {agg['questions']}; {agg['errors']} errors)", ""]
    rows = [[s] + [fmt(agg["overall"][s][m]) for m in METRICS]
            + [fmt(agg["overall"][s].get("results_mean")), fmt(agg["overall"][s].get("precision"))] for s in searches]
    lines += [markdown_table(["search", "recall-all@5", "any-hit@5", "fractional@5", "sessions returned",
                              "precision"], rows), ""]
    types = list(agg["by_type"])
    rows = [[s] + [fmt(agg["by_type"][t][s]["recall_all_at_5"]) for t in types] for s in searches]
    counts = ", ".join(f"{t} {agg['by_type'][t]['hybrid']['questions']}" for t in types)
    lines += [f"recall-all@5 by question type ({counts}):", "",
              markdown_table(["search"] + types, rows), ""]
    if "current" in searches:
        lines.append(f"current rule reproduces hybrid on {agg['current_reproduces_hybrid']} questions, "
                     f"differs on {agg['current_differs_from_hybrid']}")
    lines.append(f"records per question (median) {fmt(agg['records_per_question_p50'], 0)}; "
                 f"seconds per question (median) {fmt(agg['seconds_per_question_p50'], 0)}; "
                 f"search p50 {fmt(agg['search_ms_p50'], 0)} ms, p95 {fmt(agg['search_ms_p95'], 0)} ms")
    return "\n".join(lines)


def read_rows(path: Path) -> List[Dict[str, Any]]:
    """The question rows a run has written so far."""
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def main(argv: Optional[Sequence[str]] = None) -> int:
    from tests.evaluation.memory.layer1 import EmbeddingUnavailable, World, _quiet_logs, check_embedding_server, \
        embedding_endpoint

    parser = argparse.ArgumentParser(description="LongMemEval-S: conversation search retrieval (no model calls)")
    parser.add_argument("--sample", type=int, default=50, help="Questions, stratified by type (0: all)")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="Seed for the sample")
    parser.add_argument("--question", action="append", help="Run only this question id (repeatable)")
    parser.add_argument("--include-abstention", action="store_true", help="Sample abstention questions too")
    parser.add_argument("--limit", type=int, default=None, help="Run at most this many more questions (0: report only)")
    parser.add_argument("--resume", type=Path, default=None, help="Continue this run's JSON-lines file")
    parser.add_argument("--keep", action="store_true", help="Keep each question's tenant")
    parser.add_argument("--report", type=Path, default=LATEST_PATH)
    args = parser.parse_args(argv)
    _quiet_logs()

    questions = load_dataset()
    pool = [q for q in questions if args.include_abstention or not is_abstention(q)]
    if args.question:
        wanted = set(args.question)
        chosen = [q for q in questions if q["question_id"] in wanted]
    else:
        chosen = stratified_sample(pool, args.sample or len(pool), args.seed)
    run_path = args.resume or DATA_DIR / f"run-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.jsonl"
    done = {r["question_id"] for r in read_rows(run_path)}
    todo = [q for q in chosen if q["question_id"] not in done]
    if args.limit is not None:
        todo = todo[: max(args.limit, 0)]

    if todo:
        endpoint = embedding_endpoint()
        try:
            check_embedding_server(endpoint)
        except EmbeddingUnavailable as exc:
            print(f"LongMemEval evaluation cannot run: {exc}", file=sys.stderr)
            return 2
        from tests.fixtures.record_families import memory_records

        world = World(endpoint)
        run_tag = uuid.uuid4().hex[:6]
        print(f"{len(todo)} questions to run ({len(done)} already in {run_path})", file=sys.stderr)
        with memory_records():
            world.warm_up()
            world.cleanup()
            for n, question in enumerate(todo, start=1):
                row = run_question(world, question, run_tag, keep=args.keep)
                with run_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, sort_keys=True) + "\n")
                hybrid = (row.get("hybrid") or {}).get("scores") or {}
                print(f"[{n}/{len(todo)}] {row['question_id']} {row['question_type']}: "
                      f"recall-all {fmt(hybrid.get('recall_all_at_5'))}, {row['records']} records, "
                      f"{row['write_seconds'] + row['search_seconds']:.0f} s", file=sys.stderr)

    rows = read_rows(run_path)
    if not rows:
        print("no questions run", file=sys.stderr)
        return 1
    report = {**run_identity(), "kind": "memory_longmemeval_s_retrieval", "dataset": DATA_URL,
              "run": str(run_path), "sample": args.sample, "seed": args.seed, "aggregate": aggregate(rows)}
    write_report(args.report, report)
    print(render(report))
    print(f"\nreport: {args.report}\nrows: {run_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
