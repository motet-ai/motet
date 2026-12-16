"""
Motet - Memory evaluation: embedding models and rerankers compared

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    Measures how well an embedding model (and, optionally, a cross-encoder
    reranker) separates the facts a question needs from the other facts
    the person has, on the memory evaluation's own scenarios. A
    measurement only: Motet's embedding model is chosen elsewhere.

    ``build`` turns ``scenarios.yaml`` into a retrieval set
    (``results/embedding_set.json``): for every layer 1 question with
    required facts, the candidate facts the person has at that step (the
    background facts and the scenario's earlier facts in the same scope,
    superseded and forgotten ones left out), written in the second person
    as stored, and which are required; questions that expect nothing
    (abstention); and the conversation-search questions against their
    exchanges. ``run`` scores sentence-transformers models and rerankers
    (in the embedding server's image) and ``--openai`` a provider model,
    and writes one JSON report per run; ``report`` prints them as tables.

    Metrics per model: recall@1 and recall@3 of the required facts among
    the candidates, ROC AUC over every (question, candidate) pair, the
    best F1 cut-off and its recall and precision, recall and precision
    at Motet's current recall threshold (0.30), the highest score of an
    unrelated fact for questions that expect nothing, the four indirect
    target pairs (score and rank), search recall@1, latency per text
    (single and batched) and the embedding dimension.

Dependencies:
    - build: motet.core.memory.facts (``as_person_reads``), the scenario loader
    - run: sentence-transformers and numpy (the embedding server's image), urllib for --openai

Usage:
    python -m tests.evaluation.memory.embeddings build
    docker run --rm --entrypoint python -v $PWD:/w -w /w -v <hf-cache>:/root/.cache/huggingface \\
        motet_test-embedding-server tests/evaluation/memory/embeddings.py run \\
        --model sentence-transformers/all-MiniLM-L12-v2 --model BAAI/bge-small-en-v1.5 \\
        --reranker cross-encoder/ms-marco-MiniLM-L-6-v2
    MOTET_OPENAI_API_KEY=... python tests/evaluation/memory/embeddings.py run --openai text-embedding-3-small
    python tests/evaluation/memory/embeddings.py report

Notes:
    - ``run`` imports nothing from Motet, so it runs in the embedding
      server's image with only the checkout mounted.
    - Query prefixes: bge ("Represent this sentence for searching relevant
      passages: "), e5 ("query: " / "passage: "); none for the others.
    - The indirect targets are the four layer 1 scenarios whose question
      shares no word with its fact.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
SET_PATH = HERE / "results" / "embedding_set.json"
REPORT_DIR = HERE / "results"
CURRENT_THRESHOLD = 0.30
TARGETS = ("recall_indirect_cooking", "lme_multi_session_pets", "indirect_restaurant_allergy", "indirect_pet_sitter")
QUERY_PREFIX = {"bge": "Represent this sentence for searching relevant passages: ", "e5": "query: "}
PASSAGE_PREFIX = {"e5": "passage: "}


# --- build -----------------------------------------------------------------


def build(path: Path = SET_PATH) -> Dict[str, Any]:
    """The retrieval set from ``scenarios.yaml``: questions, candidate facts, which are required."""
    sys.path.insert(0, str(HERE.parents[2]))
    from motet.core.memory.facts import as_person_reads
    from tests.evaluation.memory.scenarios import AskExpect, SearchExpect, load_scenarios

    suite = load_scenarios()
    background = {k: as_person_reads(v) for k, v in suite.background.items()}
    asks: List[Dict[str, Any]] = []
    searches: List[Dict[str, Any]] = []
    for scenario in suite.scenarios:
        facts: Dict[str, Tuple[Tuple[str, str, str], str]] = {}
        subjects: Dict[str, Optional[str]] = {}
        exchanges: Dict[str, Tuple[Tuple[str, str, str], str]] = {}
        gone: set = set()
        for step in scenario.steps:
            scope = suite.scope(step)
            if step.remember is not None:
                if step.subject:  # a later fact with the same subject supersedes the earlier one
                    gone |= {k for k, (s, _t) in facts.items() if s == scope and subjects.get(k) == step.subject}
                facts[step.remember] = (scope, as_person_reads(step.fact or ""))
                subjects[step.remember] = step.subject
            elif step.exchange is not None:
                exchanges[step.exchange] = (scope, step.stored_text or "")
            elif step.forget is not None:
                gone |= set(step.forget_keys)
            elif step.ask is not None and isinstance(step.expect, AskExpect):
                pool = {k: t for k, (s, t) in facts.items() if s == scope and k not in gone
                        and k not in step.expect.forbid}
                if scenario.background:
                    pool.update(background)
                required = [k for k in step.expect.recall if k in pool]
                if step.expect.recall and len(required) != len(step.expect.recall):
                    continue  # a required fact written by extraction: no text to embed
                if not pool or not (required or step.expect.abstain):
                    continue
                asks.append({"scenario": scenario.id, "question": step.ask, "candidates": pool,
                             "required": required, "abstain": step.expect.abstain})
            elif step.search is not None and isinstance(step.expect, SearchExpect) and step.expect.found:
                pool = {k: t for k, (s, t) in exchanges.items() if s == scope}
                searches.append({"scenario": scenario.id, "question": step.search, "candidates": pool,
                                 "required": list(step.expect.found)})
    data = {"asks": asks, "searches": searches}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))
    print(f"{len(asks)} questions ({sum(1 for a in asks if a['abstain'])} expecting nothing), "
          f"{len(searches)} search questions -> {path}")
    return data


# --- metrics ---------------------------------------------------------------


def _cos(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def auc(pos: List[float], neg: List[float]) -> Optional[float]:
    if not pos or not neg:
        return None
    wins = sum(1.0 if p > n else 0.5 if p == n else 0.0 for p in pos for n in neg)
    return round(wins / (len(pos) * len(neg)), 4)


def at_threshold(pos: List[float], neg: List[float], cut: float) -> Tuple[float, float]:
    tp = sum(1 for p in pos if p >= cut)
    fp = sum(1 for n in neg if n >= cut)
    recall = tp / len(pos) if pos else 0.0
    precision = tp / (tp + fp) if tp + fp else 0.0
    return round(recall, 3), round(precision, 3)


def best_f1(pos: List[float], neg: List[float]) -> Dict[str, float]:
    best = {"f1": 0.0, "cut": 0.0, "recall": 0.0, "precision": 0.0}
    for cut in sorted(set(pos)):
        recall, precision = at_threshold(pos, neg, cut)
        f1 = 2 * recall * precision / (recall + precision) if recall + precision else 0.0
        if f1 > best["f1"]:
            best = {"f1": round(f1, 3), "cut": round(cut, 3), "recall": recall, "precision": precision}
    return best


def score_set(data: Dict[str, Any], scorer: Any, *, name: str) -> Dict[str, Any]:
    """Every metric for one scorer: ``scorer(question, {key: text}) -> {key: score}``."""
    pos: List[float] = []
    neg: List[float] = []
    r1 = r3 = total = 0
    abstain_max: List[float] = []
    targets: Dict[str, Any] = {}
    for ask in data["asks"]:
        scores = scorer(ask["question"], ask["candidates"])
        ranked = sorted(scores, key=lambda k: scores[k], reverse=True)
        if ask["abstain"] and not ask["required"]:
            abstain_max.append(max(scores.values()))
        for key, value in scores.items():
            (pos if key in ask["required"] else neg).append(value)
        for key in ask["required"]:
            total += 1
            r1 += int(key in ranked[:1])
            r3 += int(key in ranked[:3])
        if ask["scenario"] in TARGETS:
            targets[ask["scenario"]] = [{"fact": key, "score": round(scores[key], 3), "rank": ranked.index(key) + 1,
                                         "best_other": round(max((v for k, v in scores.items()
                                                                  if k not in ask["required"]), default=0.0), 3)}
                                        for key in ask["required"]]
    s1 = s_total = 0
    for search in data["searches"]:
        scores = scorer(search["question"], search["candidates"])
        ranked = sorted(scores, key=lambda k: scores[k], reverse=True)
        for key in search["required"]:
            s_total += 1
            s1 += int(key in ranked[:len(search["required"])])
    recall, precision = at_threshold(pos, neg, CURRENT_THRESHOLD)
    return {
        "name": name,
        "recall_at_1": round(r1 / total, 3) if total else None,
        "recall_at_3": round(r3 / total, 3) if total else None,
        "auc": auc(pos, neg),
        "best_f1": best_f1(pos, neg),
        "at_0_30": {"recall": recall, "precision": precision},
        "positive_mean": round(sum(pos) / len(pos), 3) if pos else None,
        "negative_p95": round(sorted(neg)[int(0.95 * (len(neg) - 1))], 3) if neg else None,
        "abstain_max_mean": round(sum(abstain_max) / len(abstain_max), 3) if abstain_max else None,
        "search_recall": round(s1 / s_total, 3) if s_total else None,
        "targets": targets,
        "pairs": {"positive": len(pos), "negative": len(neg)},
    }


# --- scorers ---------------------------------------------------------------


def _family(model_id: str) -> str:
    lowered = model_id.lower()
    return "bge" if "bge" in lowered else "e5" if "e5" in lowered else ""


class _Embedder:
    """Embeds with a cache, so a fact shared by questions is embedded once."""

    def __init__(self, encode: Any, family: str) -> None:
        self.encode = encode
        self.family = family
        self.cache: Dict[str, List[float]] = {}

    def vec(self, text: str, *, query: bool) -> List[float]:
        prefix = (QUERY_PREFIX if query else PASSAGE_PREFIX).get(self.family, "")
        key = prefix + text
        if key not in self.cache:
            self.cache[key] = [float(x) for x in self.encode([key])[0]]
        return self.cache[key]

    def __call__(self, question: str, candidates: Dict[str, str]) -> Dict[str, float]:
        q = self.vec(question, query=True)
        return {k: _cos(q, self.vec(t, query=False)) for k, t in candidates.items()}


def _latency(encode: Any, texts: List[str]) -> Dict[str, float]:
    encode(texts[:2])  # warm up
    started = time.perf_counter()
    for text in texts[:30]:
        encode([text])
    single = (time.perf_counter() - started) * 1000 / min(30, len(texts))
    started = time.perf_counter()
    encode(texts[:64])
    batched = (time.perf_counter() - started) * 1000 / min(64, len(texts))
    return {"single_ms": round(single, 1), "batched_ms_per_text": round(batched, 2)}


def _texts(data: Dict[str, Any]) -> List[str]:
    out = [a["question"] for a in data["asks"]]
    for a in data["asks"]:
        out.extend(a["candidates"].values())
    return list(dict.fromkeys(out))


def run_sentence_transformer(data: Dict[str, Any], model_id: str) -> Dict[str, Any]:
    from sentence_transformers import SentenceTransformer

    started = time.perf_counter()
    model = SentenceTransformer(model_id, device="cpu")
    loaded = time.perf_counter() - started

    def encode(texts: List[str]) -> Any:
        return model.encode(texts, convert_to_numpy=True, normalize_embeddings=True)

    result = score_set(data, _Embedder(encode, _family(model_id)), name=model_id)
    result.update({"dimension": int(model.get_sentence_embedding_dimension() or 0),
                   "parameters_m": round(sum(p.numel() for p in model.parameters()) / 1e6, 1),
                   "load_s": round(loaded, 1), **_latency(encode, _texts(data))})
    return result


def run_reranker(data: Dict[str, Any], model_id: str) -> Dict[str, Any]:
    from sentence_transformers import CrossEncoder

    model = CrossEncoder(model_id, device="cpu")
    timings: List[float] = []

    def scorer(question: str, candidates: Dict[str, str]) -> Dict[str, float]:
        keys = list(candidates)
        started = time.perf_counter()
        raw = model.predict([(question, candidates[k]) for k in keys])
        timings.append((time.perf_counter() - started) * 1000)
        return {k: 1 / (1 + math.exp(-float(v))) for k, v in zip(keys, raw)}

    result = score_set(data, scorer, name=f"rerank:{model_id}")
    sizes = [len(a["candidates"]) for a in data["asks"]]
    result.update({"rerank_ms_per_question": round(sum(timings) / len(timings), 1),
                   "candidates_per_question": round(sum(sizes) / len(sizes), 1),
                   "parameters_m": round(sum(p.numel() for p in model.model.parameters()) / 1e6, 1)})
    return result


def run_openai(data: Dict[str, Any], model_id: str) -> Dict[str, Any]:
    key = os.environ.get("MOTET_OPENAI_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if not key:
        raise SystemExit("MOTET_OPENAI_API_KEY is not set")
    usage = {"tokens": 0}
    latencies: List[float] = []

    def encode(texts: List[str]) -> List[List[float]]:
        body = json.dumps({"model": model_id, "input": texts}).encode()
        request = urllib.request.Request("https://api.openai.com/v1/embeddings", data=body, method="POST",
                                         headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        started = time.perf_counter()
        with urllib.request.urlopen(request, timeout=60) as response:
            payload = json.loads(response.read())
        latencies.append((time.perf_counter() - started) * 1000)
        usage["tokens"] += int(payload.get("usage", {}).get("total_tokens") or 0)
        return [row["embedding"] for row in payload["data"]]

    embedder = _Embedder(encode, "")
    texts = _texts(data)
    for i in range(0, len(texts), 64):  # fill the cache in batches (one request per batch)
        for text, vec in zip(texts[i:i + 64], encode(texts[i:i + 64])):
            embedder.cache[text] = vec
    result = score_set(data, embedder, name=f"openai:{model_id}")
    one = []
    for text in texts[:10]:
        started = time.perf_counter()
        encode([text])
        one.append((time.perf_counter() - started) * 1000)
    price_per_m = {"text-embedding-3-small": 0.02, "text-embedding-3-large": 0.13}.get(model_id)
    result.update({"dimension": len(next(iter(embedder.cache.values()))), "single_ms": round(sorted(one)[len(one) // 2], 1),
                   "tokens": usage["tokens"], "price_per_million_tokens_usd": price_per_m,
                   "cost_usd": round(usage["tokens"] * (price_per_m or 0) / 1e6, 5)})
    return result


# --- report ----------------------------------------------------------------


def report() -> str:
    rows = []
    for path in sorted(REPORT_DIR.glob("embeddings-*.json")):
        rows.extend(json.loads(path.read_text()))
    lines = ["| model | r@1 | r@3 | AUC | best F1 (cut: R/P) | at 0.30: R/P | pos mean | neg p95 | abstain max | "
             "search r | dim | ms/text | targets (score, rank) |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        t = "; ".join(f"{s.split('_', 1)[1][:14]} " + ",".join(f"{x['score']}#{x['rank']}" for x in v)
                      for s, v in r["targets"].items())
        f1 = r["best_f1"]
        ms = r.get("single_ms") or r.get("rerank_ms_per_question")
        lines.append(f"| {r['name']} | {r['recall_at_1']} | {r['recall_at_3']} | {r['auc']} | {f1['f1']} "
                     f"({f1['cut']}: {f1['recall']}/{f1['precision']}) | {r['at_0_30']['recall']}/"
                     f"{r['at_0_30']['precision']} | {r['positive_mean']} | {r['negative_p95']} | "
                     f"{r['abstain_max_mean']} | {r['search_recall']} | {r.get('dimension', '-')} | {ms} | {t} |")
    text = "\n".join(lines)
    print(text)
    return text


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Memory evaluation: embedding models and rerankers")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("build")
    runner = sub.add_parser("run")
    runner.add_argument("--model", action="append", default=[], help="A sentence-transformers model id")
    runner.add_argument("--reranker", action="append", default=[], help="A cross-encoder model id")
    runner.add_argument("--openai", action="append", default=[], help="An OpenAI embedding model")
    runner.add_argument("--tag", default=str(int(time.time())), help="Report file tag")
    sub.add_parser("report")
    args = parser.parse_args(argv)
    if args.cmd == "build":
        build()
        return 0
    if args.cmd == "report":
        report()
        return 0
    data = json.loads(SET_PATH.read_text())
    results = [run_sentence_transformer(data, m) for m in args.model]
    results += [run_reranker(data, m) for m in args.reranker]
    results += [run_openai(data, m) for m in args.openai]
    out = REPORT_DIR / f"embeddings-{args.tag}.json"
    out.write_text(json.dumps(results, indent=2))
    for r in results:
        print(json.dumps({k: v for k, v in r.items() if k != "targets"}), json.dumps(r["targets"]))
    print(f"-> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
