"""
Motet - Memory Retention Tests: transcript records and facts

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-15

Description:
    The retention pass deletes a project's transcript records (stored type
    ``exchange``) older than its ``search_retention_days``, with their
    vectors, through the memory store (a tombstone in the change log), and
    leaves the newer ones, the conversation's summary and its facts alone;
    a project whose retention is unset or 0 is skipped; a row that does
    not open is counted and left; the policy resolves the platform
    default and a project's own value. The same pass deletes facts stored
    longer ago than ``retention_days`` through the manager's admin forget,
    keeps standing instructions whatever their age (as the read filter
    does), deletes every fact superseded 30 days ago or more whatever the
    retention (keep forever included), reads past facts that stay so they
    never hold up the batch, and fails a project loudly when it has facts
    to delete but no memory manager; a failed forget fails that project
    and the rest go on. Old transcript turns the pass keeps, more than it
    deletes in a pass, never hold up a record behind them: a pass reads a
    bounded number of rows and the next goes on after the last one read.
    On a platform worker, which runs no stack's memory manager, the job
    builds one over a delete-only vector store: it deletes an expired fact
    with its vector and summary sentence, and the kept summary is indexed
    again on the tenant's worker as the tenant's service principal; a
    re-index that fails waits in the project's pending set for the next
    pass, and the deleted facts stay deleted.

Dependencies:
    - motet.core.memory.retention: ``prune_memory_records``, ``prune_project``, ``prune_project_facts``
    - motet.core.memory.redis_store: ``RedisStore`` over MemoryRedis with a readable seal
    - motet.core.memory.policy: ``_search_retention``, ``default_search_retention_days``
    - motet.core.workers.schedule_tasks: ``prune_memory_records_task`` (the job body, no worker context)

Usage:
    pytest tests/unit/core/memory/test_search_retention.py -q
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

import pytest

from motet.core.memory import retention
from motet.core.memory.facts import new_fact_record, within_retention
from motet.core.memory.conversation_search import EXCHANGE_TYPE
from motet.core.memory.redis_store import RedisStore
from motet.core.memory.summaries import SUMMARY_TYPE
from motet.core.records import change_log
from motet.core.types import MemoryItem, MemoryScopeType
from tests.fixtures.sealed_command_store import KeyService
from tests.fixtures.memory_redis import MemoryRedis

TENANT, PROJECT = "acme", "default"
NOW = 1_800_000_000.0


class _Seal:
    def seal_json(self, *, key: str, payload: Any, isolation: Any, context: str) -> Dict[str, str]:
        return {"_envelope": json.dumps(payload, sort_keys=True), "tenant_id": isolation.tenant_id,
                "project_id": isolation.project_id or ""}

    def decrypt_json(self, *, key: str, data: Dict[Any, Any], isolation: Any, context: str) -> Any:
        from motet.core.security.record_errors import RecordUnreadable

        try:
            return json.loads(data["_envelope"])
        except (KeyError, ValueError) as exc:
            raise RecordUnreadable("memory", key, isolation.tenant_id, str(exc)) from exc


class _Vectors:
    def __init__(self) -> None:
        self.deleted: List[Any] = []

    def delete_ids(self, ids: List[str], **scope: Any) -> int:
        self.deleted.append((list(ids), scope))
        return len(ids)


def _store(redis: MemoryRedis) -> RedisStore:
    store = RedisStore(redis, project_id=PROJECT, tenant_id=TENANT, encryption_service=KeyService())
    store._r = redis
    store._encrypted_store = _Seal()
    return store


def _row(store: RedisStore, item_id: str, kind: str, *, days_ago: float, conversation: str = "c1") -> None:
    created = datetime.fromtimestamp(NOW, tz=timezone.utc) - timedelta(days=days_ago)
    store.upsert(MemoryItem(id=item_id, content=f"You: {item_id}\nAgent: ok", type=kind, tenant_id=TENANT,
                            project_id=PROJECT, principal_id="ada", conversation_id=conversation,
                            scope_type=MemoryScopeType.CONVERSATION.value, created_at=created, metadata={"at": created.timestamp()}))


def test_old_transcript_records_go_and_everything_else_stays() -> None:
    redis = MemoryRedis()
    store = _store(redis)
    _row(store, "old-1", EXCHANGE_TYPE, days_ago=400)
    _row(store, "old-2", EXCHANGE_TYPE, days_ago=366)
    _row(store, "fresh", EXCHANGE_TYPE, days_ago=10)
    _row(store, "summary", SUMMARY_TYPE, days_ago=400)
    vectors = _Vectors()
    before = len([f for _id, f in redis.xrange(change_log.stream_key(TENANT))])

    counts = retention.prune_project(redis, TENANT, PROJECT, days=365, now=NOW, vector_store=vectors, store=store)

    assert counts == {"candidates": 3, "deleted": 2, "unreadable": 0}
    assert store.get("old-1") is None and store.get("old-2") is None
    assert store.get("fresh") is not None and store.get("summary") is not None
    assert vectors.deleted == [(["old-1", "old-2"], {"tenant_id": TENANT, "project_id": PROJECT})]
    tombstones = [f for _id, f in redis.xrange(change_log.stream_key(TENANT))][before:]
    assert sorted(f["key"] for f in tombstones if f["op"] == "delete") == ["mem:default:old-1", "mem:default:old-2"]
    assert redis.zcard(store._index_key("conversation")) == 2


def test_a_row_that_does_not_open_is_counted_and_left() -> None:
    redis = MemoryRedis()
    store = _store(redis)
    _row(store, "old", EXCHANGE_TYPE, days_ago=400)
    redis.hset(store._key("old"), mapping={"_envelope": "not json"})
    counts = retention.prune_project(redis, TENANT, PROJECT, days=365, now=NOW, store=store)
    assert counts == {"candidates": 1, "deleted": 0, "unreadable": 1}
    assert redis.exists(store._key("old"))


def test_the_pass_reads_each_projects_retention_and_prunes_records_only_where_set(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    store = _store(redis)
    _row(store, "old", EXCHANGE_TYPE, days_ago=400)
    monkeypatch.setattr("motet.core.tenancy.tenant_status.tenant_disabled", lambda t: t == "sleepy")
    monkeypatch.setattr(retention, "_store", lambda r, t, p: store)
    asked: List[Any] = []

    def days_for(tenant_id: str, project_id: str) -> Any:
        asked.append((tenant_id, project_id))
        return {"default": (None, None), "research": (365, None)}[project_id]

    report = retention.prune_memory_records(
        redis, ["acme", "sleepy"], now=NOW, retention_for=days_for, project_ids=lambda t: ["default", "research"])
    assert asked == [("acme", "default"), ("acme", "research")]
    # Both projects are checked (superseded facts age out everywhere); only research's records had a period.
    assert (report["status"], report["projects"], report["deleted"]) == ("success", 2, 1)
    assert store.get("old") is None


def test_a_failing_project_does_not_stop_the_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("motet.core.tenancy.tenant_status.tenant_disabled", lambda t: False)

    def boom(redis: Any, tenant_id: str, project_id: str) -> Any:
        raise RuntimeError("valkey away")

    monkeypatch.setattr(retention, "_store", boom)
    report = retention.prune_memory_records(MemoryRedis(), ["acme"], now=NOW, retention_for=lambda t, p: (30, None),
                                            project_ids=lambda t: ["default"])
    assert report["status"] == "partial" and "acme/default" in report["failed"]


def test_a_sleeping_tenant_is_left_for_the_pass_after_it_wakes(monkeypatch: pytest.MonkeyPatch) -> None:
    """In the asleep set: not visited. Fallen asleep since: its ASLEEP answer is a skip, not a failure."""
    from motet.core.distributed import tenant_valkey_sleep

    monkeypatch.setattr("motet.core.tenancy.tenant_status.tenant_disabled", lambda t: False)
    monkeypatch.setattr(tenant_valkey_sleep, "asleep_tenants", lambda: frozenset({"globex"}))
    visited: List[str] = []

    def store(redis: Any, tenant_id: str, project_id: str) -> Any:
        visited.append(tenant_id)
        raise RuntimeError(f"ASLEEP tenant '{tenant_id}''s Valkey is asleep")

    monkeypatch.setattr(retention, "_store", store)
    report = retention.prune_memory_records(MemoryRedis(), ["acme", "globex"], now=NOW,
                                            retention_for=lambda t, p: (30, 30), project_ids=lambda t: ["default", "x"])
    assert visited == ["acme"] and report["status"] == "success" and report["failed"] == {}


def test_the_policy_resolves_the_platform_default_and_a_projects_own_value(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.memory import policy

    monkeypatch.delenv("MOTET_MEMORY_SEARCH_RETENTION_DAYS", raising=False)
    assert policy._search_retention(None) == policy.DEFAULT_SEARCH_RETENTION_DAYS == 365
    assert policy._search_retention(0) is None
    assert policy._search_retention(30) == 30
    monkeypatch.setenv("MOTET_MEMORY_SEARCH_RETENTION_DAYS", "0")
    assert policy._search_retention(None) is None
    assert policy.MemoryScopePolicy(search_retention_days=0).search_retention_days == 0
    with pytest.raises(ValueError):
        policy.MemoryScopePolicy(search_retention_days=-1)
    assert time.time() > 0  # the pass's clock is injectable; nothing here depends on it


def _fact(store: RedisStore, item_id: str, *, days_ago: float, kind: str = "preference",
          principal: str = "ada", superseded_days_ago: Any = None) -> MemoryItem:
    moment = datetime.fromtimestamp(NOW, tz=timezone.utc)
    created = moment - timedelta(days=days_ago)
    record = new_fact_record(source="user_stated", kind=kind, created_by="test")
    if superseded_days_ago is not None:
        record.superseded_by = "newer"
        record.valid_to = moment - timedelta(days=superseded_days_ago)
    item = MemoryItem(id=item_id, content=f"You like {item_id}", type="fact", tenant_id=TENANT, project_id=PROJECT,
                      principal_id=principal, scope_type=MemoryScopeType.PRINCIPAL.value, created_at=created,
                      fact=record)
    store.upsert(item)
    return item


def test_old_facts_go_through_the_forget_and_standing_instructions_stay() -> None:
    redis = MemoryRedis()
    store = _store(redis)
    _fact(store, "old-tea", days_ago=200)
    _fact(store, "old-rule", days_ago=400, kind="instruction")
    _fact(store, "fresh", days_ago=10)
    _row(store, "old-exchange", EXCHANGE_TYPE, days_ago=400)
    forgotten: List[List[str]] = []

    def forget(ids: List[str]) -> int:
        forgotten.append(list(ids))
        return len(ids) + 1  # the cascade to a superseded fact counts too

    counts = retention.prune_project_facts(redis, TENANT, PROJECT, days=90, now=NOW, forget=forget, store=store)
    assert forgotten == [["old-tea"]]
    assert counts == {"candidates": 2, "deleted": 2, "unreadable": 0, "kept": 1}


def test_a_young_project_has_nothing_to_forget_and_a_row_that_does_not_open_is_counted() -> None:
    redis = MemoryRedis()
    store = _store(redis)
    _fact(store, "fresh", days_ago=10)
    calls: List[Any] = []
    assert retention.prune_project_facts(redis, TENANT, PROJECT, days=90, now=NOW, forget=calls.append,
                                         store=store)["candidates"] == 0
    _fact(store, "old", days_ago=200)
    redis.hset(store._key("old"), mapping={"_envelope": "not json"})
    counts = retention.prune_project_facts(redis, TENANT, PROJECT, days=90, now=NOW, forget=calls.append, store=store)
    assert calls == [] and counts["unreadable"] == 1 and redis.exists(store._key("old"))


def test_the_read_filter_and_the_pass_share_one_rule() -> None:
    store = _store(MemoryRedis())
    moment = datetime.fromtimestamp(NOW, tz=timezone.utc)
    old = _fact(store, "old", days_ago=100)
    rule = _fact(store, "rule", days_ago=1000, kind="instruction")
    assert not within_retention(old, 90, now=moment) and within_retention(old, 120, now=moment)
    assert within_retention(old, None, now=moment) and within_retention(old, 0, now=moment)
    assert within_retention(rule, 30, now=moment)


def test_the_pass_forgets_facts_through_the_manager_as_the_project(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    store = _store(redis)
    _fact(store, "old", days_ago=200)
    monkeypatch.setattr("motet.core.tenancy.tenant_status.tenant_disabled", lambda t: False)
    monkeypatch.setattr(retention, "_store", lambda r, t, p: store)

    class _Manager:
        def __init__(self) -> None:
            self.calls: List[Any] = []

        def operator_forget(self, *, memory_ids: List[str], motet_context: Any) -> Dict[str, Any]:
            self.calls.append((memory_ids, motet_context.tenant_id, motet_context.project_id))
            return {"deleted": len(memory_ids)}

    manager = _Manager()
    report = retention.prune_memory_records(redis, ["acme"], manager=manager, now=NOW,
                                            retention_for=lambda t, p: (None, 90), project_ids=lambda t: ["default"])
    assert manager.calls == [(["old"], "acme", "default")]
    assert (report["status"], report["projects"], report["facts_deleted"], report["deleted"]) == ("success", 1, 1, 0)


def test_fact_retention_without_a_manager_or_with_a_failing_forget_fails_that_project_only(
        monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    store = _store(redis)
    _fact(store, "old", days_ago=200)
    _row(store, "old-exchange", EXCHANGE_TYPE, days_ago=400)
    monkeypatch.setattr("motet.core.tenancy.tenant_status.tenant_disabled", lambda t: False)
    monkeypatch.setattr(retention, "_store", lambda r, t, p: store)
    report = retention.prune_memory_records(redis, ["acme"], manager=None, now=NOW,
                                            retention_for=lambda t, p: (365, 90), project_ids=lambda t: ["default"])
    assert report["status"] == "partial" and "no memory manager" in report["failed"]["acme/default"]
    assert report["deleted"] == 1  # the transcript records before it still went

    class _Broken:
        def operator_forget(self, **_kw: Any) -> Dict[str, Any]:
            raise RuntimeError("vector index away")

    _fact(store, "old-2", days_ago=200)
    report = retention.prune_memory_records(redis, ["acme", "globex"], manager=_Broken(), now=NOW,
                                            retention_for=lambda t, p: (None, 90),
                                            project_ids=lambda t: ["default"] if t == "acme" else [])
    assert report["status"] == "partial" and list(report["failed"]) == ["acme/default"]
    assert store.get("old-2") is not None


def test_superseded_facts_go_thirty_days_after_they_were_replaced_whatever_the_retention() -> None:
    redis = MemoryRedis()
    store = _store(redis)
    _fact(store, "old-home", days_ago=400, superseded_days_ago=31)
    _fact(store, "recent-home", days_ago=400, superseded_days_ago=10)
    _fact(store, "old-rule", days_ago=400, kind="instruction", superseded_days_ago=60)
    _fact(store, "current", days_ago=400)
    forgotten: List[List[str]] = []
    counts = retention.prune_project_facts(redis, TENANT, PROJECT, days=None, now=NOW,
                                           forget=lambda ids: forgotten.append(list(ids)) or len(ids), store=store)
    assert sorted(forgotten[0]) == ["old-home", "old-rule"]  # keep forever keeps current facts, not old history
    assert (counts["deleted"], counts["kept"]) == (2, 2)


def test_facts_that_stay_never_hold_up_the_ones_behind_them() -> None:
    redis = MemoryRedis()
    store = _store(redis)
    for n in range(5):
        _fact(store, f"rule-{n}", days_ago=500 - n, kind="instruction")
    _fact(store, "old-tea", days_ago=200)
    forgotten: List[str] = []
    counts = retention.prune_project_facts(redis, TENANT, PROJECT, days=90, now=NOW, store=store, limit=2,
                                           forget=lambda ids: forgotten.extend(ids) or len(ids))
    assert forgotten == ["old-tea"] and counts["kept"] == 5


def test_a_project_with_nothing_to_delete_needs_no_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MemoryRedis()
    store = _store(redis)
    _fact(store, "current", days_ago=400)
    monkeypatch.setattr("motet.core.tenancy.tenant_status.tenant_disabled", lambda t: False)
    monkeypatch.setattr(retention, "_store", lambda r, t, p: store)
    report = retention.prune_memory_records(redis, ["acme"], manager=None, now=NOW,
                                            retention_for=lambda t, p: (None, None), project_ids=lambda t: ["default"])
    assert (report["status"], report["projects"], report["facts_deleted"]) == ("success", 1, 0)


def _transcript_rows(store: RedisStore, count: int, *, days_ago: float) -> None:
    """``count`` transcript rows (kept whatever their age), each a second younger than the last."""
    from motet.core.memory.redis_store import TRANSCRIPT_TYPE

    start = datetime.fromtimestamp(NOW, tz=timezone.utc) - timedelta(days=days_ago)
    for n in range(count):
        created = start + timedelta(seconds=n)
        store.upsert(MemoryItem(id=f"turn-{n:05d}", content=f"turn {n}", type=TRANSCRIPT_TYPE, tenant_id=TENANT,
                                project_id=PROJECT, principal_id="ada", conversation_id="c1",
                                scope_type=MemoryScopeType.CONVERSATION.value, created_at=created,
                                metadata={"sequence": n}))


def test_old_rows_the_pass_keeps_never_hold_up_a_transcript_record_behind_them(monkeypatch: pytest.MonkeyPatch) -> None:
    """More kept rows than a pass deletes, all older than an exchange past retention: the exchange still goes."""
    redis = MemoryRedis()
    store = _store(redis)
    _transcript_rows(store, retention.PER_PROJECT_PER_PASS + 50, days_ago=500)
    _row(store, "old", EXCHANGE_TYPE, days_ago=400)
    monkeypatch.setattr("motet.core.tenancy.tenant_status.tenant_disabled", lambda t: False)
    monkeypatch.setattr(retention, "_store", lambda r, t, p: store)

    report = retention.prune_memory_records(redis, ["acme"], now=NOW, retention_for=lambda t, p: (365, None),
                                            project_ids=lambda t: ["default"])

    assert (report["status"], report["deleted"]) == ("success", 1)
    assert store.get("old") is None and store.get("turn-00000") is not None


def test_a_pass_reads_a_bounded_number_of_rows_and_the_next_one_goes_on_after_them() -> None:
    """Reads past what a pass keeps stop at ``max_reads``; the next pass starts after the last row read, and
    after the last row old enough it starts again at the oldest."""
    redis = MemoryRedis()
    store = _store(redis)
    _transcript_rows(store, 5, days_ago=500)
    _row(store, "old-1", EXCHANGE_TYPE, days_ago=400)
    _row(store, "old-2", EXCHANGE_TYPE, days_ago=399)
    _row(store, "fresh", EXCHANGE_TYPE, days_ago=10)

    def one_pass() -> Dict[str, int]:
        return retention.prune_project(redis, TENANT, PROJECT, days=365, now=NOW, store=store, limit=2, max_reads=4)

    assert one_pass() == {"candidates": 4, "deleted": 0, "unreadable": 0}
    assert one_pass() == {"candidates": 3, "deleted": 2, "unreadable": 0}  # turn-4, old-1, old-2: the end
    assert store.get("old-1") is None and store.get("old-2") is None and store.get("fresh") is not None
    _row(store, "older", EXCHANGE_TYPE, days_ago=600)  # older than every row read so far
    assert one_pass() == {"candidates": 4, "deleted": 1, "unreadable": 0}  # back at the oldest
    assert store.get("older") is None


def test_a_platform_worker_forgets_expired_facts_with_the_manager_it_builds(monkeypatch: pytest.MonkeyPatch) -> None:
    """No stack manager on the platform worker: the pass's own manager deletes the fact, its vector and its summary
    sentence, and the kept summary is indexed again on the tenant's worker as the tenant's service principal."""
    from motet.core.commands.response_models import child_command_envelope
    from motet.core.memory.summaries import summary_id
    from motet.core.types import FactEvidence
    from motet.core.workers import global_invoker

    redis = MemoryRedis()
    store = RedisStore(redis, project_id=PROJECT, tenant_id=TENANT, encryption_service=KeyService())
    old = _fact(store, "old-tea", days_ago=200)
    old.fact.evidence = FactEvidence(conversation_id="conv-a")
    store.upsert(old)
    _fact(store, "fresh", days_ago=10)
    store.upsert(MemoryItem(
        id=summary_id("conv-a"), type=SUMMARY_TYPE, content="You like old-tea. You planned a weekend in Porto.",
        tenant_id=TENANT, project_id=PROJECT, principal_id="ada", conversation_id="conv-a",
        scope_type=MemoryScopeType.CONVERSATION.value,
        metadata={"summary_sentences": [{"text": "You like old-tea.", "facts": ["old-tea"]},
                                        {"text": "You planned a weekend in Porto.", "facts": []}]}))
    sent: List[Any] = []

    def execute_command(command: Any) -> Dict[str, Any]:
        sent.append((command.get_command_type(), command.data.memory_id, command.distributed_context.principal_id,
                     command.distributed_context.tenant_id, command.distributed_context.project_id))
        return child_command_envelope(command_id="c1", command_type=command.get_command_type(), data={"indexed": True})

    monkeypatch.setattr(global_invoker, "execute_command", execute_command)
    monkeypatch.setattr("motet.core.tenancy.tenant_status.tenant_disabled", lambda t: False)
    monkeypatch.setattr(retention, "_store", lambda r, t, p: store)
    vectors = _Vectors()
    manager = retention.platform_memory_manager(redis, vectors, encryption_service=KeyService())

    report = retention.prune_memory_records(redis, [TENANT], manager=manager, now=NOW, vector_store=vectors,
                                            retention_for=lambda t, p: (None, 90), project_ids=lambda t: [PROJECT])

    assert (report["status"], report["facts_deleted"], report["reindexed"], report["failed"]) == ("success", 1, 1, {})
    assert store.get("old-tea") is None and store.get("fresh") is not None
    assert vectors.deleted == [(["old-tea"], {"tenant_id": TENANT, "principal_id": None, "project_id": PROJECT})]
    assert store.get(summary_id("conv-a")).content == "You planned a weekend in Porto."
    assert sent == [("core.memory_vector_index", summary_id("conv-a"), f"service:{TENANT}", TENANT, PROJECT)]
    assert not redis.smembers(f"{store._prefix}{retention.REINDEX_NAME}")


def test_a_summary_re_index_that_fails_waits_for_the_next_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """The embedding server still starting after a deploy: the facts stay deleted, the project is counted failed,
    and the next pass indexes the summary again (with no facts left to delete)."""
    from motet.core.memory.summaries import summary_id
    from motet.core.types import FactEvidence

    redis = MemoryRedis()
    store = RedisStore(redis, project_id=PROJECT, tenant_id=TENANT, encryption_service=KeyService())
    old = _fact(store, "old-tea", days_ago=200)
    old.fact.evidence = FactEvidence(conversation_id="conv-a")
    store.upsert(old)
    store.upsert(MemoryItem(
        id=summary_id("conv-a"), type=SUMMARY_TYPE, content="You like old-tea. You planned a weekend in Porto.",
        tenant_id=TENANT, project_id=PROJECT, principal_id="ada", conversation_id="conv-a",
        scope_type=MemoryScopeType.CONVERSATION.value,
        metadata={"summary_sentences": [{"text": "You like old-tea.", "facts": ["old-tea"]},
                                        {"text": "You planned a weekend in Porto.", "facts": []}]}))
    monkeypatch.setattr("motet.core.tenancy.tenant_status.tenant_disabled", lambda t: False)
    monkeypatch.setattr(retention, "_store", lambda r, t, p: store)
    manager = retention.platform_memory_manager(redis, _Vectors(), encryption_service=KeyService())
    pending = f"{store._prefix}{retention.REINDEX_NAME}"
    runs: List[Any] = []

    def embedding_server_starting(tenant_id: str, project_id: str, memory_id: str) -> None:
        runs.append(memory_id)
        raise RuntimeError("Embedding server embed_text request failed: All connection attempts failed")

    def args(reindex: Any) -> Dict[str, Any]:
        return {"manager": manager, "now": NOW, "retention_for": lambda t, p: (None, 90),
                "project_ids": lambda t: [PROJECT], "reindex": reindex}

    report = retention.prune_memory_records(redis, [TENANT], **args(embedding_server_starting))
    assert report["status"] == "partial" and "wait for the next pass" in report["failed"][f"{TENANT}/{PROJECT}"]
    assert report["facts_deleted"] == 1 and store.get("old-tea") is None
    assert store.get(summary_id("conv-a")).content == "You planned a weekend in Porto."
    assert redis_set(redis, pending) == {summary_id("conv-a")}

    report = retention.prune_memory_records(redis, [TENANT], **args(lambda t, p, m: runs.append(m)))
    assert (report["status"], report["facts_deleted"], report["reindexed"]) == ("success", 0, 1)
    assert runs == [summary_id("conv-a")] * 2 and not redis_set(redis, pending)


def redis_set(redis: MemoryRedis, key: str) -> set:
    from motet.core.utils.redis_decode import redis_text

    return {redis_text(m) for m in redis.smembers(key)}


def test_the_retention_job_builds_its_manager_and_vector_store_without_a_worker_context(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from motet.core.memory.manager import MemoryManager
    from motet.core.workers import schedule_tasks
    from motet.core.workers.invoker_context import get_worker_context

    assert get_worker_context() is None  # a platform job runs with none
    binary, text, deletes_only = MemoryRedis(), MemoryRedis(), _Vectors()
    seen: Dict[str, Any] = {}
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_redis_manager",
                        lambda: SimpleNamespace(get_sync_binary_client=lambda _name: binary))
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda _name: text)
    monkeypatch.setattr("motet.core.memory.valkey_vector_store.delete_only_store", lambda: deletes_only)
    registry = SimpleNamespace(list_tenants=lambda: [SimpleNamespace(id="acme"), SimpleNamespace(id="platform")])
    monkeypatch.setattr("motet.core.tenancy.tenant_registry.TenantRegistry", lambda: registry)
    monkeypatch.setattr(schedule_tasks, "_record_connect", lambda: None)

    def prune(redis: Any, tenants: List[str], **kw: Any) -> Dict[str, Any]:
        seen.update(redis=redis, tenants=tenants, **kw)
        return {"status": "success"}

    monkeypatch.setattr(retention, "prune_memory_records", prune)

    body = schedule_tasks.prune_memory_records_task.original_func.__wrapped__
    assert body() == {"status": "success"}
    assert seen["redis"] is text and seen["tenants"] == ["acme"]
    assert isinstance(seen["manager"], MemoryManager) and seen["vector_store"] is deletes_only
    assert seen["manager"]._vector_store("t") is deletes_only and seen["manager"]._stack.memory._r is not None
