"""
Motet - Tests: a conversation shelved into Postgres and put back

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    Shelving removes a conversation's transcript rows, tool calls,
    exchanges, their vectors and its earlier-turns summary from the
    tenant's Valkey, with their index entries, only where Valkey holds
    exactly what ``records.kv`` holds; the conversation's record, its search
    summary and that summary's vector, and rows outside conversation scope
    stay. A conversation with no search summary keeps its exchanges. A turn
    that holds the active key stops it. Putting it back gives Valkey back
    exactly. A rebuild of a lost Valkey leaves shelved rows in the record.
    A shelved conversation's pages and its nearest exchanges are read from
    the record; its old exchanges are pruned there; the job picks the
    conversations with no turn for the period.

Dependencies:
    - tests.fixtures.memory_redis: the tenant's Valkey
    - tests.fixtures.records_kv: records.kv over its change stream
    - motet.core.records.conversation_shelf, motet.core.conversations.shelf: under test

Usage:
    pytest tests/unit/core/test_conversation_shelf.py -q
"""

from __future__ import annotations

import json
import struct
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest

from motet.core.conversations import shelf
from motet.core.distributed.tenant_keys import tenant_key
from motet.core.memory.redis_store import TRANSCRIPT_TYPE, RedisStore
from motet.core.memory.summaries import summary_id
from motet.core.records import change_log, conversation_shelf
from motet.core.types import MemoryItem, MemoryScopeType
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.records_kv import RecordsKV, stamp
from tests.fixtures.sealed_command_store import KeyService

pytestmark = pytest.mark.unit

TENANT, PROJECT, CID, OTHER = "acme", "default", "c1", "c2"
DAY = 86400.0


class _Seal:
    def seal_json(self, *, key: str, payload: Any, isolation: Any, context: str) -> Dict[str, str]:
        return {"_envelope": json.dumps(payload, sort_keys=True), "tenant_id": isolation.tenant_id,
                "project_id": isolation.project_id or ""}

    def decrypt_json(self, *, key: str, data: Dict[Any, Any], isolation: Any, context: str) -> Any:
        raw = data["_envelope"] if "_envelope" in data else data[b"_envelope"]
        return json.loads(raw.decode() if isinstance(raw, bytes) else raw)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync",
                        lambda *_a, **_k: SimpleNamespace(release_sync=lambda: True))
    return client


def _store(redis: MemoryRedis) -> RedisStore:
    store = RedisStore(redis, project_id=PROJECT, tenant_id=TENANT, encryption_service=KeyService())
    store._r = redis
    store._encrypted_store = _Seal()
    return store


def _vec(*values: float) -> bytes:
    return struct.pack(f"<{len(values)}f", *values)


def _vector_row(redis: MemoryRedis, memory_id: str, kind: str, conversation_id: str, embedding: bytes, *,
                principal: str = "ada", age_days: float = 40.0, vt: str = "1") -> None:
    mapping = {"memory_id": memory_id.encode(), "memory_type": kind.encode(), "project_id": PROJECT.encode(),
               "conversation_id": conversation_id.encode(), "principal_id": principal.encode(),
               "at": f"{stamp(age_days * DAY):.3f}".encode(), "vt": vt.encode(), "embedding": embedding}
    pipe = redis.pipeline()
    pipe.hset(tenant_key(TENANT, f"memvec:{memory_id}"), mapping=mapping)
    change_log.put_hash(pipe, TENANT, f"memvec:{memory_id}", mapping, family="vector", conversation_id=conversation_id)
    pipe.execute()


def _row(store: RedisStore, item_id: str, kind: str, *, conversation_id: str = CID, sequence: Optional[int] = None,
         scope: str = MemoryScopeType.CONVERSATION.value, age_days: float = 40.0, content: str = "x") -> None:
    metadata: Dict[str, Any] = {"conversation_id": conversation_id}
    if sequence is not None:
        metadata["sequence"] = sequence
    store.upsert(MemoryItem(id=item_id, content=content, type=kind, tenant_id=TENANT, project_id=PROJECT,
                            principal_id="ada", conversation_id=conversation_id, scope_type=scope,
                            created_at=datetime.fromtimestamp(stamp(age_days * DAY), tz=timezone.utc),
                            metadata=metadata))


def _registry(redis: MemoryRedis, conversation_id: str, idle_days: float) -> None:
    logical = f"conv:{PROJECT}:ada"
    value = json.dumps({"id": conversation_id, "created_at": stamp(400 * DAY), "updated_at": stamp(idle_days * DAY)})
    pipe = redis.pipeline()
    pipe.hset(tenant_key(TENANT, logical), conversation_id, value)
    change_log.put_field(pipe, TENANT, logical, conversation_id, value, family="conversation")
    pipe.execute()


def _conversation(redis: MemoryRedis, store: RedisStore, cid: str = CID, *, summary: bool = True,
                  age_days: float = 40.0) -> None:
    _registry(redis, cid, idle_days=age_days)
    for n in range(1, 7):
        _row(store, f"{cid}-turn-{n}", TRANSCRIPT_TYPE, conversation_id=cid, sequence=n, age_days=age_days,
             content=f"turn {n}")
    for n in range(3):
        _row(store, f"{cid}-tool-{n}", "tool_invocation", conversation_id=cid, age_days=age_days)
    for n in range(3):
        _row(store, f"{cid}-ex-{n}", "exchange", conversation_id=cid, age_days=age_days, content=f"exchange {n}")
        _vector_row(redis, f"{cid}-ex-{n}", "exchange", cid, _vec(1.0, float(n), 0.0), age_days=age_days + n)
    _row(store, f"{cid}-earlier", "earlier_turns_summary", conversation_id=cid, age_days=age_days)
    _row(store, f"{cid}-note", "note", conversation_id=cid, scope=MemoryScopeType.PRINCIPAL.value, age_days=age_days)
    if summary:
        _row(store, summary_id(cid), "summary", conversation_id=cid, age_days=age_days)
        _vector_row(redis, summary_id(cid), "summary", cid, _vec(0.0, 0.0, 1.0))


def _valkey(redis: MemoryRedis) -> Dict[str, Any]:
    """Every tenant key but the change stream and the shelving keys, as its type and value."""
    out: Dict[str, Any] = {}
    for key in sorted(redis.scan_iter(match=f"{TENANT}:*")):
        if key == change_log.stream_key(TENANT) or ":conv:shelved:" in key or ":conv:active:" in key:
            continue
        kind = redis.type(key)
        if kind == "hash":
            out[key] = {k: (v if isinstance(v, bytes) else str(v).encode()) for k, v in redis.hgetall(key).items()}
        elif kind == "zset":
            out[key] = sorted(redis.zrange(key, 0, -1, withscores=True))
        else:
            out[key] = (kind, redis.get(key) if kind == "string" else None)
    return out


def _shelved(redis: MemoryRedis, cid: str = CID) -> bool:
    return shelf.is_shelved(redis, TENANT, PROJECT, cid)


def test_shelving_takes_the_working_rows_out_and_putting_back_gives_valkey_back_exactly(redis: MemoryRedis) -> None:
    store = _store(redis)
    _conversation(redis, store)
    before = _valkey(redis)
    record = RecordsKV()
    record.ingest(redis, TENANT)

    counts = conversation_shelf.shelve_conversation(redis, record, TENANT, PROJECT, CID)
    # 6 turns, 3 tool calls, 3 exchanges and their 3 vectors, the earlier-turns summary.
    assert counts == {"removed": 16, "differs": 0}
    assert _shelved(redis)
    left = _valkey(redis)
    gone = [k for k in before if k not in left]
    assert all(f":mem:{PROJECT}:{CID}-turn-" in k or f":{CID}-tool-" in k or f"{CID}-ex-" in k or f"{CID}-earlier" in k
               or k.endswith(f":conversation:{CID}:turns") or ":tidx:" in k for k in gone), gone
    for kept in (f"conv:{PROJECT}:ada", f"mem:{PROJECT}:{summary_id(CID)}", f"memvec:{summary_id(CID)}",
                 f"mem:{PROJECT}:{CID}-note"):
        assert tenant_key(TENANT, kept) in left, kept
    assert [m for m, _s in left[tenant_key(TENANT, f"mem:{PROJECT}:conversation:{CID}:idx")]] == sorted(
        [f"{CID}-note", summary_id(CID)])

    record.ingest(redis, TENANT)
    restored = conversation_shelf.restore_conversation(redis, record, TENANT, PROJECT, CID)
    assert restored["restored"] == 16
    assert not _shelved(redis)
    assert _valkey(redis) == before


def test_a_turn_in_the_period_stops_the_shelving(redis: MemoryRedis) -> None:
    store = _store(redis)
    _conversation(redis, store)
    record = RecordsKV()
    record.ingest(redis, TENANT)
    assert shelf.enter_turn(redis, TENANT, PROJECT, CID) is False
    assert 0 < redis.ttl(tenant_key(TENANT, shelf.active_logical(PROJECT, CID))) <= shelf.active_seconds()
    before = _valkey(redis)

    assert conversation_shelf.shelve_conversation(redis, record, TENANT, PROJECT, CID) == {"skipped": "active"}
    assert not _shelved(redis) and _valkey(redis) == before
    record.ingest(redis, TENANT)
    with record.cursor() as cur:
        assert conversation_shelf._marks(cur, TENANT) == []  # the mark's tombstone reached the record


def test_a_turn_after_the_mark_sees_it_and_puts_the_conversation_back(redis: MemoryRedis,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store(redis)
    _conversation(redis, store)
    record = RecordsKV()
    record.ingest(redis, TENANT)
    conversation_shelf.shelve_conversation(redis, record, TENANT, PROJECT, CID)
    record.ingest(redis, TENANT)
    asked: List[Tuple[str, ...]] = []

    def unshelve(tenant_id: str, project_id: str, principal_id: Optional[str], conversation_id: str) -> Dict[str, Any]:
        asked.append((tenant_id, project_id, conversation_id))
        return conversation_shelf.restore_conversation(redis, record, tenant_id, project_id, conversation_id)

    monkeypatch.setattr(shelf, "unshelve", unshelve)
    assert shelf.open_for_turn(TENANT, PROJECT, "ada", CID, redis=redis) is True
    assert asked == [(TENANT, PROJECT, CID)]
    rows, more = store.turns_page(CID, None, 10)
    assert [r.content for r in rows] == [f"turn {n}" for n in range(1, 7)] and not more
    assert shelf.open_for_turn(TENANT, PROJECT, "ada", CID, redis=redis) is False


def test_a_row_valkey_holds_differently_from_the_record_stays(redis: MemoryRedis) -> None:
    store = _store(redis)
    _conversation(redis, store)
    record = RecordsKV()
    record.ingest(redis, TENANT)
    redis.hset(tenant_key(TENANT, f"mem:{PROJECT}:{CID}-turn-3"), "_envelope", "written after the record")

    counts = conversation_shelf.shelve_conversation(redis, record, TENANT, PROJECT, CID)
    assert counts == {"removed": 15, "differs": 1}
    assert redis.exists(tenant_key(TENANT, f"mem:{PROJECT}:{CID}-turn-3"))


def test_a_conversation_without_a_search_summary_keeps_its_exchanges(redis: MemoryRedis) -> None:
    store = _store(redis)
    _conversation(redis, store, summary=False)
    record = RecordsKV()
    record.ingest(redis, TENANT)

    assert conversation_shelf.shelve_conversation(redis, record, TENANT, PROJECT, CID)["removed"] == 10
    for n in range(3):
        assert redis.exists(tenant_key(TENANT, f"mem:{PROJECT}:{CID}-ex-{n}"))
        assert redis.exists(tenant_key(TENANT, f"memvec:{CID}-ex-{n}"))


def test_facts_and_rows_outside_conversation_scope_never_leave() -> None:
    p = f"mem:{PROJECT}:"
    own, scope = f"{p}conversation:{CID}:idx", f"{p}idx:conversation"
    heads = [
        conversation_shelf.Head(CID, f"{p}t1", "memory", (own, scope, f"{p}conversation:{CID}:turns"), ""),
        conversation_shelf.Head(CID, f"{p}fact", "memory", (own, scope, f"{p}idx:facts"), ""),
        conversation_shelf.Head(CID, f"{p}mine", "memory", (own, f"{p}idx:principal"), ""),
        conversation_shelf.Head(CID, f"{p}{summary_id(CID)}", "memory", (own, scope), ""),
        conversation_shelf.Head(CID, f"memvec:{summary_id(CID)}", "vector", (), "summary"),
        conversation_shelf.Head(OTHER, f"{p}t9", "memory", (f"{p}conversation:{OTHER}:idx", scope), ""),
    ]
    assert conversation_shelf.shelving_keys(heads, PROJECT, CID) == [f"{p}t1"]


def test_a_rebuilt_valkey_holds_the_working_set_and_the_shelved_rows_stay_in_the_record(redis: MemoryRedis) -> None:
    store = _store(redis)
    _conversation(redis, store)
    _conversation(redis, store, OTHER, age_days=2)
    record = RecordsKV()
    record.ingest(redis, TENANT)
    conversation_shelf.shelve_conversation(redis, record, TENANT, PROJECT, CID)
    record.ingest(redis, TENANT)
    shelved_valkey = _valkey(redis)
    for key in list(redis.scan_iter(match=f"{TENANT}:*")):
        if key != change_log.stream_key(TENANT):
            redis.delete(key)

    counts = change_log.rebuild_tenant(redis, record, TENANT)
    assert counts["shelved"] == 16
    assert _shelved(redis)
    # The rebuild also sets each conversation's transcript counter from the record (these rows had none).
    assert {k: v for k, v in _valkey(redis).items() if not k.endswith(":transcript_seq")} == shelved_valkey
    assert conversation_shelf.restore_conversation(redis, record, TENANT, PROJECT, CID)["restored"] == 16


def test_a_shelved_conversations_pages_are_read_from_the_record(redis: MemoryRedis,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store(redis)
    _conversation(redis, store)
    whole = [r.content for r in store.turns_page(CID, None, 10)[0]]
    record = RecordsKV()
    record.ingest(redis, TENANT)
    conversation_shelf.shelve_conversation(redis, record, TENANT, PROJECT, CID)

    def read(tenant_id: str, project_id: str, conversation_id: str, *, before: Optional[int], count: int,
             principal_id: Optional[str] = None) -> Any:
        return shelf._rows(conversation_shelf.shelved_page(record, tenant_id, project_id, conversation_id,
                                                           before=before, count=count)), \
            conversation_shelf.shelved_page(record, tenant_id, project_id, conversation_id, before=before,
                                            count=count)["more"]

    monkeypatch.setattr(shelf, "read_shelved_page", read)
    newest, more = store.turns_page(CID, None, 4)
    assert [r.content for r in newest] == whole[2:] and more
    older, more = store.turns_page(CID, 3, 4)
    assert [r.content for r in older] == whole[:2] and not more
    assert _shelved(redis)  # reading does not put it back


def test_the_nearest_exchanges_of_a_shelved_conversation_are_scored_from_the_record(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store(redis)
    _conversation(redis, store)
    _vector_row(redis, f"{CID}-ex-old-model", "exchange", CID, _vec(1.0, 2.0, 0.0, 0.0))  # another model's length
    record = RecordsKV()
    record.ingest(redis, TENANT)
    conversation_shelf.shelve_conversation(redis, record, TENANT, PROJECT, CID)

    found = conversation_shelf.shelved_exchanges(record, TENANT, PROJECT, [CID], _vec(1.0, 2.0, 0.0),
                                                 per_conversation=2)
    assert [row["key"] for row in found["rows"]] == [f"mem:{PROJECT}:{CID}-ex-2", f"mem:{PROJECT}:{CID}-ex-1"]
    assert found["similarities"][0] > found["similarities"][1]

    monkeypatch.setattr(shelf, "search_shelved", lambda tenant_id, project_id, cids, query, *, per_conversation, **_k: [
        (key, mapping, score) for (key, mapping), score in zip(shelf._rows(found), found["similarities"])])
    opened = store.shelved_exchanges([CID], _vec(1.0, 2.0, 0.0), per_conversation=2)
    assert [(item.content, round(score, 3)) for item, score in opened] == [
        ("exchange 2", round(found["similarities"][0], 3)), ("exchange 1", round(found["similarities"][1], 3))]
    assert store.shelved_conversations([CID, OTHER]) == [CID]


def test_the_detailed_search_compares_every_shelved_exchange_of_the_person(redis: MemoryRedis) -> None:
    store = _store(redis)
    _conversation(redis, store, CID, age_days=40.0)
    _conversation(redis, store, OTHER, age_days=100.0)
    _row(store, "bob-ex", "exchange", content="bob's")
    _vector_row(redis, "bob-ex", "exchange", CID, _vec(1.0, 5.0, 0.0), principal="bob")  # another person's
    _vector_row(redis, f"{CID}-ex-vt0", "exchange", CID, _vec(1.0, 5.0, 0.0), vt="0")  # another transform
    _vector_row(redis, f"{CID}-ex-len", "exchange", CID, _vec(1.0, 5.0, 0.0, 0.0))  # another model's length
    record = RecordsKV()
    record.ingest(redis, TENANT)
    for cid in (CID, OTHER):
        conversation_shelf.shelve_conversation(redis, record, TENANT, PROJECT, cid)
    record.ingest(redis, TENANT)

    found = conversation_shelf.older_exchanges(record, TENANT, PROJECT, "ada", _vec(1.0, 2.0, 0.0), limit=3,
                                               cap=100)
    # Both conversations' exchanges are compared; bob's row and the two unusable vectors are not.
    assert (found["conversations"], found["scanned"], found["skipped"], found["capped"]) == (2, 6, 2, False)
    assert [row["key"] for row in found["rows"]][0] in (f"mem:{PROJECT}:{CID}-ex-2", f"mem:{PROJECT}:{OTHER}-ex-2")
    assert len(found["rows"]) == 3 and found["similarities"] == sorted(found["similarities"], reverse=True)
    assert all(not row["key"].endswith("bob-ex") for row in found["rows"])

    # The cap reads the newest exchanges only, and says so.
    newest = conversation_shelf.older_exchanges(record, TENANT, PROJECT, "ada", _vec(1.0, 2.0, 0.0), limit=10,
                                                cap=3)
    assert newest["capped"] is True
    assert {row["key"].rsplit(":", 1)[1] for row in newest["rows"]} <= {f"{CID}-ex-0", f"{CID}-ex-1", f"{CID}-ex-2"}
    # A window keeps to its exchanges' times.
    recent = conversation_shelf.older_exchanges(record, TENANT, PROJECT, "ada", _vec(1.0, 2.0, 0.0), limit=10,
                                                cap=100, at_from=stamp(60 * DAY))
    assert {row["key"].rsplit(":", 1)[1].rsplit("-ex-", 1)[0] for row in recent["rows"]} == {CID}
    # A person with nothing shelved, or another project, reads nothing.
    assert conversation_shelf.older_exchanges(record, TENANT, "other", "ada", _vec(1.0, 2.0, 0.0), limit=3,
                                              cap=100)["rows"] == []


def test_the_detailed_search_is_limited_per_person_per_organization_and_per_hour(redis: MemoryRedis) -> None:
    now = 1_800_000_000.0
    with shelf.older_search_slot(redis, TENANT, "ada", now=now):
        with pytest.raises(shelf.OlderSearchRefused) as refused:
            with shelf.older_search_slot(redis, TENANT, "ada", now=now):
                pass
        assert refused.value.reason == "person"
        with shelf.older_search_slot(redis, TENANT, "bob", now=now):
            with shelf.older_search_slot(redis, TENANT, "cy", now=now):
                with shelf.older_search_slot(redis, TENANT, "dee", now=now):
                    with pytest.raises(shelf.OlderSearchRefused) as full:
                        with shelf.older_search_slot(redis, TENANT, "eve", now=now):
                            pass
                    assert full.value.reason == "organization"
    # Places are given back, and a place a dead seat kept lapses.
    assert redis.zrange(tenant_key(TENANT, "conv:older_search:running"), 0, -1) == []
    redis.zadd(tenant_key(TENANT, "conv:older_search:running"), {"x|ada": now - 1})
    with shelf.older_search_slot(redis, TENANT, "ada", now=now):
        pass
    # Thirty a person an hour (refusals do not count); the next hour starts again.
    for _ in range(shelf.OLDER_PER_PERSON_HOUR - 2):
        with shelf.older_search_slot(redis, TENANT, "ada", now=now):
            pass
    with pytest.raises(shelf.OlderSearchRefused) as hourly:
        with shelf.older_search_slot(redis, TENANT, "ada", now=now):
            pass
    assert hourly.value.reason == "hourly"
    with shelf.older_search_slot(redis, TENANT, "ada", now=now + 3600):
        pass


def test_any_shelved_looks_only_at_the_persons_idle_conversations(redis: MemoryRedis,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("motet.core.conversations.registry._client", lambda: redis)
    _registry(redis, CID, idle_days=40.0)
    _registry(redis, OTHER, idle_days=1.0)
    assert not shelf.any_shelved(redis, TENANT, PROJECT, "ada")
    redis.set(tenant_key(TENANT, shelf.shelved_logical(PROJECT, CID)), "{}")
    assert shelf.any_shelved(redis, TENANT, PROJECT, "ada")
    assert not shelf.any_shelved(redis, TENANT, PROJECT, "bob")


def test_a_shelved_conversations_old_exchanges_are_pruned_in_the_record(redis: MemoryRedis) -> None:
    store = _store(redis)
    _conversation(redis, store, age_days=400)
    record = RecordsKV()
    record.ingest(redis, TENANT)
    conversation_shelf.shelve_conversation(redis, record, TENANT, PROJECT, CID)
    record.ingest(redis, TENANT)

    def is_exchange(key: str, mapping: Dict[str, Any]) -> bool:
        item = store._decrypt_hash_row(key.rsplit(":", 1)[-1], tenant_key(TENANT, key), mapping)
        return item is not None and item.type == "exchange"

    counts = conversation_shelf.prune_shelved_exchanges(record, TENANT, PROJECT, days=365, now=stamp(0),
                                                        is_exchange=is_exchange)
    assert counts["deleted"] == 3
    keys = {r["key"] for r in record.live(TENANT)}
    assert not any(f"{CID}-ex-" in k for k in keys)
    assert f"mem:{PROJECT}:{CID}-turn-1" in keys
    conversation_shelf.restore_conversation(redis, record, TENANT, PROJECT, CID)
    assert not redis.exists(tenant_key(TENANT, f"mem:{PROJECT}:{CID}-ex-0"))
    assert redis.exists(tenant_key(TENANT, f"mem:{PROJECT}:{CID}-turn-1"))


def test_the_pass_shelves_the_conversations_idle_past_the_period(redis: MemoryRedis,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.awake_only", lambda tenants: list(tenants))
    monkeypatch.setattr("motet.core.tenancy.tenant_status.tenant_disabled", lambda _t: False)
    store = _store(redis)
    _conversation(redis, store, CID, age_days=45)
    _conversation(redis, store, OTHER, age_days=3)
    record = RecordsKV()
    drained: List[str] = []

    def drain(_redis: Any, conn: RecordsKV, tenant_id: str) -> None:
        drained.append(tenant_id)
        conn.ingest(redis, tenant_id)

    with record.cursor() as cur:
        record.ingest(redis, TENANT)
        assert [(p, c) for _t, p, c in conversation_shelf.idle_conversations(cur, TENANT, cutoff=stamp(30 * DAY))] \
            == [(PROJECT, CID)]
    report = conversation_shelf.shelve_idle_conversations(redis, lambda: record, [TENANT], days=30, drain=drain)
    assert report["conversations"] == 1 and report["removed"] == 16 and drained == [TENANT]
    assert _shelved(redis, CID) and not _shelved(redis, OTHER)
    record.ingest(redis, TENANT)
    again = conversation_shelf.shelve_idle_conversations(redis, lambda: record, [TENANT], days=30, drain=drain)
    assert again["conversations"] == 0  # a shelved conversation is not picked again
    assert conversation_shelf.shelve_idle_conversations(redis, lambda: record, [TENANT], days=0)["status"] == "off"


def test_the_period_is_a_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(shelf.SHELVE_DAYS_ENV, raising=False)
    assert shelf.shelve_days() == 30
    monkeypatch.setenv(shelf.SHELVE_DAYS_ENV, "0")
    assert shelf.shelve_days() == 0 and shelf.active_seconds() == 30 * 86400
    monkeypatch.setenv(shelf.SHELVE_DAYS_ENV, "14")
    assert shelf.active_seconds() == 14 * 86400
