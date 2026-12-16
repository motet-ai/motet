"""
Motet - Developer Docs Meaning Index Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    Unit tests for the documentation's meaning index
    (``motet.core.developer_docs.vector_index``): its wire format, the
    similarity ranking, the platform's build pass (a few sections a pass,
    stored vectors reused, the index published when none is left) and the
    copy a seat reads.

Dependencies:
    - pytest, numpy
    - motet.core.developer_docs.vector_index, motet.core.tenancy.platform_copies
    - tests.fixtures.memory_redis: the Valkey the build writes to

Usage:
    pytest tests/unit/core/developer_docs/test_vector_index.py -q

Notes:
    - The embedding is a stand-in: a vector made from a text's words, so
      texts that share words are near each other.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import List

import pytest

from motet.core.developer_docs import vector_index as vi
from motet.core.developer_docs.sections import corpus_sections
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

DIM = 16


def fake_vector(text: str) -> List[float]:
    vector = [0.0] * DIM
    for word in text.lower().replace(":", " ").split():
        vector[int(hashlib.sha256(word.strip(".,?").encode()).hexdigest(), 16) % DIM] += 1.0
    return vector


class Embedder:
    def __init__(self) -> None:
        self.batches: List[List[str]] = []

    def __call__(self, texts: List[str]) -> List[List[float]]:
        self.batches.append(list(texts))
        return [fake_vector(text) for text in texts]

    @property
    def texts(self) -> int:
        return sum(len(batch) for batch in self.batches)


@pytest.fixture
def docs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for number in range(5):
        (tmp_path / f"page-{number}.md").write_text(
            f"# Page {number}\n\nLead of page {number}.\n\n## Topic {number}\n\nBody about topic{number} only.\n",
            encoding="utf-8",
        )
    monkeypatch.setenv("MOTET_DEVELOPER_DOCS_DIR", str(tmp_path))
    vi.forget_held_index()
    return tmp_path


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    client.sadd("motet:tenant:index", "acme")
    for target in ("motet.core.distributed.redis_manager.get_sync_redis_client",
                   "motet.core.distributed.redis_manager.get_sync_binary_redis_client",
                   "motet.core.distributed.redis_manager.get_portal_redis_client"):
        monkeypatch.setattr(target, lambda *_a, **_k: client, raising=False)
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: True)
    return client


def test_the_wire_format_round_trips() -> None:
    index = vi.DocsIndex("v1", "model", DIM, [("a", None), ("b", "Heading")],
                         vi.unit_float16(fake_vector("alpha beta"), DIM) + vi.unit_float16(fake_vector("gamma"), DIM))
    assert vi.decode_index(vi.encode_index(index)) == index
    with pytest.raises(ValueError):
        vi.decode_index(b"FDB1 not a docs index")
    with pytest.raises(ValueError):
        vi.decode_index(vi.encode_index(index)[:-2])


def test_a_vector_of_the_wrong_length_or_of_zeros_is_refused() -> None:
    with pytest.raises(ValueError):
        vi.unit_float16([1.0] * (DIM - 1), DIM)
    with pytest.raises(ValueError):
        vi.unit_float16([0.0] * DIM, DIM)


def test_nearest_ranks_sections_by_similarity() -> None:
    texts = ["invite people by email", "set a monthly budget", "connect a device"]
    index = vi.DocsIndex("v1", "model", DIM, [("people", "Invite"), ("spend", None), ("device", "Pair")],
                         b"".join(vi.unit_float16(fake_vector(text), DIM) for text in texts))
    found = index.nearest(fake_vector("monthly budget"), 2)
    assert found[0][:2] == ("spend", None) and found[0][2] > found[1][2] and len(found) == 2
    assert index.nearest([0.0] * DIM, 2) == []
    with pytest.raises(ValueError):
        index.nearest([1.0] * (DIM + 1), 2)


def test_the_build_embeds_a_few_sections_a_pass_then_publishes(docs_dir: Path, redis: MemoryRedis) -> None:
    embed = Embedder()
    sections = len(corpus_sections().sections)
    assert sections == 10

    first = vi.build_pass(embed, model="model", dim=DIM, max_sections=6, redis_client=redis, copy_to_tenants=False)
    assert (first["status"], first["embedded"], first["remaining"]) == ("building", 6, 4)
    assert redis.get(vi.PLATFORM_INDEX_CURRENT_KEY) is None

    second = vi.build_pass(embed, model="model", dim=DIM, max_sections=6, redis_client=redis, copy_to_tenants=False)
    assert (second["status"], second["embedded"], second["remaining"]) == ("published", 4, 0)
    assert embed.texts == sections and max(len(batch) for batch in embed.batches) <= vi.EMBED_BATCH
    index = vi.decode_index(redis.get(vi.PLATFORM_INDEX_KEY))
    assert index.version == second["version"] == redis.get(vi.PLATFORM_INDEX_CURRENT_KEY)
    assert index.rows == [(section.doc_id, section.heading) for section in corpus_sections().sections]

    third = vi.build_pass(embed, model="model", dim=DIM, redis_client=redis, copy_to_tenants=False)
    assert third["status"] == "current" and embed.texts == sections


def test_a_changed_page_embeds_only_its_changed_sections(docs_dir: Path, redis: MemoryRedis) -> None:
    embed = Embedder()
    before = vi.build_pass(embed, model="model", dim=DIM, redis_client=redis, copy_to_tenants=False)
    (docs_dir / "page-3.md").write_text("# Page 3\n\nLead of page 3.\n\n## Topic 3\n\nRewritten body.\n", encoding="utf-8")
    embed.batches.clear()
    after = vi.build_pass(embed, model="model", dim=DIM, redis_client=redis, copy_to_tenants=False)
    assert after["status"] == "published" and after["version"] != before["version"]
    assert embed.batches == [["Page 3: Topic 3\nTopic 3 Rewritten body."]]
    # The replaced section's vector is dropped with the publish.
    assert len(redis.hkeys(vi.PLATFORM_VECTORS_KEY)) == len(corpus_sections().sections)


def test_another_model_builds_another_index(docs_dir: Path, redis: MemoryRedis) -> None:
    embed = Embedder()
    one = vi.build_pass(embed, model="model", dim=DIM, redis_client=redis, copy_to_tenants=False)
    two = vi.build_pass(embed, model="other-model", dim=DIM, redis_client=redis, copy_to_tenants=False)
    assert two["status"] == "published" and two["version"] != one["version"] and two["embedded"] == 10


def test_a_failed_embedding_keeps_what_was_stored(docs_dir: Path, redis: MemoryRedis) -> None:
    calls = {"n": 0}

    def flaky(texts: List[str]) -> List[List[float]]:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("the embedding service did not answer")
        return [fake_vector(text) for text in texts]

    with pytest.raises(RuntimeError):
        vi.build_pass(flaky, model="model", dim=DIM, redis_client=redis, copy_to_tenants=False)
    assert len(redis.hkeys(vi.PLATFORM_VECTORS_KEY)) == vi.EMBED_BATCH
    embed = Embedder()
    done = vi.build_pass(embed, model="model", dim=DIM, redis_client=redis, copy_to_tenants=False)
    assert done["status"] == "published" and embed.texts == 10 - vi.EMBED_BATCH


def test_a_seat_reads_its_tenants_copy_and_holds_it(docs_dir: Path, redis: MemoryRedis,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.tenancy import platform_copies as pc

    assert pc.copy_key("acme", vi.PLATFORM_INDEX_KEY) == "acme:docs_index"
    assert pc.copy_key("acme", vi.PLATFORM_INDEX_CURRENT_KEY) == "acme:docs_index:version"
    assert pc.family_of(vi.PLATFORM_VECTORS_KEY) is None  # the sections' vectors stay the platform's

    report = vi.build_pass(Embedder(), model="model", dim=DIM)
    assert report["status"] == "published" and report["copies"] >= 1
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: False)
    monkeypatch.setattr("motet.core.workers.worker_assignment.assigned_product_tenant_id", lambda: "acme")
    redis.delete(vi.PLATFORM_INDEX_KEY, vi.PLATFORM_INDEX_CURRENT_KEY)  # a seat never reads the platform's keys

    index = vi.tenant_index()
    assert index is not None and index.version == report["version"] and len(index.rows) == 10
    redis.delete("acme:docs_index")
    assert vi.tenant_index() is index  # held: the copy is not read again inside a minute
    vi.forget_held_index()
    redis.delete("acme:docs_index:version")
    assert vi.tenant_index() is None
