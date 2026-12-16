"""
Motet - Embedding encode memory measurement

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-22

Description:
    Loads the embedding server's backend exactly as the server does (the
    stack model, its int8 text backbone, the per-pass token budget) and
    measures the process's resident memory before, after and at the peak of
    each encode: a document indexing run of requests the client's size
    (``DEFAULT_MAX_BATCH_SIZE``) whose chunks vary in length, single questions, and requests of texts at and past the
    model's context window. It fails when memory is kept from one request to
    the next or when one encode's peak passes the bound.

Dependencies:
    - motet.core.embedding.server.app: get_embedding_backend, the server's own backend
    - motet.core.embedding.client: DEFAULT_MAX_BATCH_SIZE, the texts a client sends per request
    - /proc/self/status and /proc/self/clear_refs (Linux) for resident and peak memory

Usage:
    # In the embedding-server image (it carries torch and the model); loads one model copy, about 4 GB.
    docker compose -f tests/docker-compose.test.yml run --rm --no-deps embedding-server \\
        python tests/performance/embedding_encode_memory.py

    # Tighter or looser bounds (MB):
    ... python tests/performance/embedding_encode_memory.py --max-peak-mb 2000 --max-growth-mb 400

Notes:
    - Peak is ``VmHWM`` after ``clear_refs`` resets it, so each row's peak is
      that request's own.
    - Growth is the resident memory after the last indexing request minus
      after the second; the first two settle the allocator.
    - Run it after a torch, transformers or sentence-transformers upgrade and
      after a change to the embedding backend or the server's settings.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from typing import Any, Callable, Dict, List

WORDS = (
    "the of and to in is that for it as was with be by on not this are or from at which but have an they "
    "were there would been one their all what so if will up more when about can into some could them other "
    "then only time over new also these two may first any like after document section revenue quarterly "
    "analysis report system memory network customer contract policy leave carry over balance approval"
).split()


def _status_kb() -> Dict[str, int]:
    out: Dict[str, int] = {}
    with open("/proc/self/status", encoding="utf-8") as f:
        for line in f:
            if line.startswith(("VmRSS", "VmHWM")):
                key, value = line.split(":", 1)
                out[key] = int(value.split()[0])
    return out


def _reset_peak() -> None:
    with open("/proc/self/clear_refs", "w", encoding="utf-8") as f:
        f.write("5")


def _text(chars: int, rng: random.Random) -> str:
    words: List[str] = []
    size = 0
    while size < chars:
        word = rng.choice(WORDS)
        words.append(word)
        size += len(word) + 1
    return " ".join(words)[:chars]


def _measure(label: str, fn: Callable[[], Any], rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    before = _status_kb()["VmRSS"]
    _reset_peak()
    started = time.perf_counter()
    fn()
    seconds = time.perf_counter() - started
    after = _status_kb()
    row = {
        "label": label,
        "before_mb": before // 1024,
        "peak_mb": after["VmHWM"] // 1024,
        "after_mb": after["VmRSS"] // 1024,
        "peak_over_before_mb": (after["VmHWM"] - before) // 1024,
        "kept_mb": (after["VmRSS"] - before) // 1024,
        "seconds": round(seconds, 2),
    }
    rows.append(row)
    print("{label:<22} before {before_mb:>6} peak {peak_mb:>6} after {after_mb:>6}  "
          "peak+{peak_over_before_mb:>5} kept{kept_mb:>+6}  {seconds}s".format(**row), flush=True)
    return row


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("Description:")[0])
    parser.add_argument("--requests", type=int, default=8, help="indexing requests")
    parser.add_argument("--texts", type=int, default=0, help="texts per indexing request (default: the client's)")
    parser.add_argument("--max-peak-mb", type=int, default=2000, help="bound on one encode's peak over its start")
    parser.add_argument("--max-growth-mb", type=int, default=400, help="bound on memory kept across the run")
    args = parser.parse_args()

    import torch

    from motet.core.embedding.client import DEFAULT_MAX_BATCH_SIZE
    from motet.core.embedding.server.app import get_embedding_backend

    backend = get_embedding_backend()
    model = backend._get_model(backend.default_model)
    print(json.dumps({
        "model": backend.default_model,
        "torch": torch.__version__,
        "quantized_engine": torch.backends.quantized.engine,
        "threads": torch.get_num_threads(),
        "max_seq_length": model.max_seq_length,
        "max_batch_tokens": backend.max_batch_tokens,
        "texts_per_request": args.texts or DEFAULT_MAX_BATCH_SIZE,
        "rss_after_load_mb": _status_kb()["VmRSS"] // 1024,
    }), flush=True)

    texts_per_request = args.texts or DEFAULT_MAX_BATCH_SIZE
    rng = random.Random(1)
    tokenizer = model.tokenizer
    rows: List[Dict[str, Any]] = []
    indexing: List[Dict[str, Any]] = []
    for i in range(args.requests):
        chunks = [_text(2000 - rng.randint(0, 600), rng) for _ in range(texts_per_request)]
        indexing.append(_measure(f"index-{texts_per_request}-{i}",
                                 lambda: backend.embed_batch(chunks, kind="document"), rows))
    for i in range(4):
        question = _text(rng.randint(40, 200), rng)
        _measure(f"query-{i}", lambda: backend.embed(question, kind="query"), rows)

    def _tokens(count: int) -> str:
        ids = tokenizer(_text(count * 7, rng), add_special_tokens=False, verbose=False)["input_ids"][:count]
        return tokenizer.decode(ids)

    window = model.max_seq_length
    at_window = [_tokens(window - 16) for _ in range(2)]
    _measure("window-2", lambda: backend.embed_batch(at_window, kind="document"), rows)
    past = _tokens(int(window * 1.5))
    _measure("past-window-1", lambda: backend.embed_batch([past], kind="document"), rows)

    failures: List[str] = []
    for row in rows:
        if row["peak_over_before_mb"] > args.max_peak_mb:
            failures.append(f"{row['label']}: peak {row['peak_over_before_mb']} MB over its start "
                            f"(bound {args.max_peak_mb})")
    if len(indexing) >= 3:
        growth = indexing[-1]["after_mb"] - indexing[1]["after_mb"]
        print(json.dumps({"indexing_growth_mb": growth}), flush=True)
        if growth > args.max_growth_mb:
            failures.append(f"indexing kept {growth} MB across {len(indexing) - 2} requests "
                            f"(bound {args.max_growth_mb})")
    for failure in failures:
        print(f"FAIL {failure}", file=sys.stderr)
    print("PASS" if not failures else "FAIL", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
