"""
Motet - Reindexing what a lost Valkey took: unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-25

Description:
    Only restored artifacts whose metadata says they were indexed (and
    whose indexing is on) are queued. A pass takes a few artifacts of a few
    tenants, skips a disabled tenant, forgets an empty one, removes an
    artifact once its reindex ran and keeps a failed one until its third
    failure. A reindex runs ``core.prepare_artifact_index`` as the
    artifact's owner on its current derived text with ``force_reindex``.
    A tenant whose Valkey sleeps, or falls asleep during the pass, is
    skipped with its hint kept, and the pass goes on to the next tenant.

Dependencies:
    - motet.core.rag.reindex_queue
    - tests.fixtures.memory_redis.MemoryRedis

Usage:
    pytest tests/unit/core/rag/test_reindex_queue.py -q
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.rag import reindex_queue as rq
from tests.fixtures.memory_redis import MemoryRedis


def _sidecar(artifact_id: str, states: Dict[str, str], **metadata: Any) -> Dict[str, Any]:
    return {"id": artifact_id, "principal_id": "u1", "project_id": "default", "kind": "user_upload",
            "metadata": json.dumps({"prep_state_by_strategy": states, **metadata})}


def test_only_indexed_artifacts_with_indexing_on_are_queued() -> None:
    redis = MemoryRedis()
    sidecars = [
        _sidecar("a", {"docx": "prep_complete"}),
        _sidecar("b", {"text": "prep_partial"}),
        _sidecar("c", {"text": "prep_failed"}),
        _sidecar("d", {}),
        _sidecar("e", {"text": "prep_complete"}, indexing_enabled=False),
    ]
    assert rq.queue_indexed(redis, "acme", sidecars) == 2
    assert set(redis.hgetall(rq.queue_key("acme"))) == {"a", "b"}
    assert redis.sismember(rq.TENANTS_KEY, "acme")
    assert json.loads(redis.hget(rq.queue_key("acme"), "a")) == {"principal_id": "u1", "project_id": "default",
                                                                 "attempts": 0}
    assert rq.queue_indexed(redis, "globex", [_sidecar("x", {})]) == 0
    assert not redis.sismember(rq.TENANTS_KEY, "globex")


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> List[tuple]:
    calls: List[tuple] = []

    def _reindex(tenant_id: str, artifact_id: str, owner: Dict[str, Any]) -> Dict[str, Any]:
        calls.append((tenant_id, artifact_id))
        if artifact_id.startswith("bad"):
            raise RuntimeError("seat unreachable")
        return {"skipped": True} if artifact_id.startswith("gone") else {"chunks_indexed": 3}

    monkeypatch.setattr(rq, "reindex_one", _reindex)
    monkeypatch.setattr("motet.core.tenancy.tenant_status.tenant_disabled", lambda tid: tid == "off")
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.asleep_not_woken", lambda: frozenset())
    return calls


def test_a_pass_takes_a_few_artifacts_of_a_few_tenants(ran: List[tuple]) -> None:
    redis = MemoryRedis()
    for tenant in ("acme", "globex", "initech", "off"):
        rq.queue_indexed(redis, tenant, [_sidecar(f"{tenant}-{n}", {"t": "prep_complete"}) for n in range(6)])
    rq.queue_indexed(redis, "acme", [_sidecar("gone-1", {"t": "prep_complete"})])

    report = rq.drain_once(redis)

    tenants = {t for t, _ in ran}
    assert tenants == {"acme", "globex"} and len(ran) == 2 * rq.PER_TENANT_PER_PASS
    assert report["reindexed"] + report["skipped"] == len(ran) and report["remaining"] == {"acme": 3, "globex": 2}
    assert redis.hlen(rq.queue_key("off")) == 6  # a disabled tenant waits


def test_a_failed_reindex_stays_until_its_third_failure_and_an_empty_tenant_is_forgotten(ran: List[tuple]) -> None:
    redis = MemoryRedis()
    rq.queue_indexed(redis, "acme", [_sidecar("bad-1", {"t": "prep_complete"})])
    for attempt in (1, 2):
        assert rq.drain_once(redis)["failed"] == 1
        assert json.loads(redis.hget(rq.queue_key("acme"), "bad-1"))["attempts"] == attempt
    assert rq.drain_once(redis)["dropped"] == 1
    assert redis.hlen(rq.queue_key("acme")) == 0 and redis.sismember(rq.TENANTS_KEY, "acme")
    rq.drain_once(redis)
    assert not redis.sismember(rq.TENANTS_KEY, "acme")


def test_a_reindex_runs_the_index_command_as_the_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.artifacts.types import ArtifactKind, ArtifactMetadata

    source = ArtifactMetadata(id="src", kind=ArtifactKind.USER_UPLOAD, content_type="application/pdf", bytes=10,
                              checksum_sha256="0" * 64, created_at=1.0,
                              tenant_id="acme", principal_id="u1", project_id="default",
                              metadata={"conversation_id": "c9"})
    derived = ArtifactMetadata(id="txt", kind=ArtifactKind.DERIVED_TEXT, content_type="text/plain", bytes=5,
                               checksum_sha256="1" * 64, created_at=2.0,
                               source_artifact_id="src", tenant_id="acme", principal_id="u1", project_id="default")
    seen: Dict[str, Any] = {}

    class _Store:
        def get_metadata(self, artifact_id: str, **scope: Any) -> Any:
            seen["scope"] = scope
            return {"src": source, "txt": derived}.get(artifact_id)

        def list(self, **_kw: Any) -> List[Any]:
            return [derived]

    def _execute(command: Any) -> Dict[str, Any]:
        seen["command"] = command
        envelope = {"status": "success", "data": {"chunks_indexed": 4}, "error": None,
                    "metadata": {"command_id": command.command_id, "command_type": "core.prepare_artifact_index",
                                 "execution_time_ms": 3.0}}
        return {"command_id": command.command_id, "result": envelope}

    monkeypatch.setattr("motet.core.artifacts.get_artifact_store", lambda: _Store())
    monkeypatch.setattr("motet.core.workers.global_invoker", SimpleNamespace(execute_command=_execute))

    assert rq.reindex_one("acme", "src", {"principal_id": "u1", "project_id": "default"}) == {"chunks_indexed": 4}
    command = seen["command"]
    ctx = command.distributed_context
    assert (ctx.tenant_id, ctx.principal_id, ctx.project_id, ctx.conversation_id) == ("acme", "u1", "default", "c9")
    assert (command.data.source_artifact_id, command.data.derived_artifact_id, command.data.force_reindex) == (
        "src", "txt", True)
    assert seen["scope"] == {"tenant_id": "acme", "principal_id": "u1", "project_id": "default"}
    assert rq.reindex_one("acme", "missing", {"principal_id": "u1"}) == {"skipped": True, "reason": "artifact_gone"}


def test_a_failed_index_command_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.artifacts.types import ArtifactKind, ArtifactMetadata

    meta = ArtifactMetadata(id="src", kind=ArtifactKind.USER_UPLOAD, content_type="text/plain", bytes=1,
                            checksum_sha256="0" * 64, created_at=1.0, tenant_id="acme", principal_id="u1")

    class _Store:
        def get_metadata(self, *_a: Any, **_k: Any) -> Any:
            return meta

        def list(self, **_kw: Any) -> List[Any]:
            return []

    def _execute(command: Any) -> Dict[str, Any]:
        return {"result": {"status": "error", "data": None,
                           "error": {"type": "ValueError", "message": "no embedding seat", "details": {}},
                           "metadata": {"command_id": "c", "command_type": "core.prepare_artifact_index",
                                        "execution_time_ms": 1.0}}}

    monkeypatch.setattr("motet.core.artifacts.get_artifact_store", lambda: _Store())
    monkeypatch.setattr("motet.core.workers.global_invoker", SimpleNamespace(execute_command=_execute))
    with pytest.raises(RuntimeError, match="no embedding seat"):
        rq.reindex_one("acme", "src", {"principal_id": "u1"})


def test_queue_artifacts_queues_the_named_owners_once() -> None:
    from motet.core.rag.reindex_queue import queue_artifacts, queue_key
    from tests.fixtures.memory_redis import MemoryRedis

    redis = MemoryRedis()
    assert queue_artifacts(redis, "acme", [("a1", "ada", "default"), ("a1", "ada", "default"), ("", "x", "y")]) == 1
    assert json.loads(redis.hget(queue_key("acme"), "a1")) == {"principal_id": "ada", "project_id": "default", "attempts": 0}
    assert queue_artifacts(redis, "acme", []) == 0


class _SleepingRedis(MemoryRedis):
    """A tenant's keys answer ASLEEP for the tenants named (the gateway's answer for a sleeping Valkey)."""

    def __init__(self, asleep: set) -> None:
        super().__init__()
        self.asleep = asleep

    def _check(self, key: Any) -> None:
        tenant = str(key).split(":", 1)[0]
        if tenant in self.asleep:
            raise RuntimeError(f"ASLEEP tenant '{tenant}''s Valkey is asleep")

    def hgetall(self, key: Any) -> Any:
        self._check(key)
        return super().hgetall(key)

    def hlen(self, key: Any) -> Any:
        self._check(key)
        return super().hlen(key)


def test_a_sleeping_tenant_is_skipped_with_its_hint_kept_and_the_pass_goes_on(
        ran: List[tuple], monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _SleepingRedis(set())
    for tenant in ("acme", "globex", "initech"):
        rq.queue_indexed(redis, tenant, [_sidecar(f"{tenant}-1", {"t": "prep_complete"})])
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.asleep_not_woken", lambda: frozenset({"acme"}))
    redis.asleep = {"acme", "globex"}  # acme sleeps; globex fell asleep after the asleep set was read

    report = rq.drain_once(redis)

    assert {t for t, _ in ran} == {"initech"} and report["reindexed"] == 1 and report["waiting_asleep"] == 1
    assert redis.sismember(rq.TENANTS_KEY, "acme") and redis.sismember(rq.TENANTS_KEY, "globex")
    redis.asleep = set()
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.asleep_not_woken", lambda: frozenset())
    rq.drain_once(redis)  # both woke: their queues drain
    assert {t for t, _ in ran} == {"acme", "globex", "initech"}


def test_the_rehint_skips_a_sleeping_tenants_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _SleepingRedis({"acme"})
    redis.hset(rq.queue_key("globex"), "g1", json.dumps({"principal_id": "u1", "project_id": "", "attempts": 0}))
    monkeypatch.setattr("motet.core.tenancy.tenant_projection.for_each_tenant",
                        lambda r, platform=True: ["acme", "globex"])
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.asleep_not_woken", lambda: frozenset())
    assert rq.rehint(redis) == ["globex"]  # acme answered ASLEEP: skipped, not a failed pass
