"""
Motet - Event delivery tests: the stream, matching, batches, retries, dead letter, invocation

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-01

Description:
    Bundle event handlers end to end on the platform's side, against
    ``MemoryRedis``. A triggerable event a worker publishes lands on the
    tenant's stream (internal traffic does not); handlers derive from
    installs and leave out handlers whose permissions do not cover them;
    the match pass queues what matches (kinds, ``where``, scope, never an
    event older than the handler) on the queue for the event's project,
    and dispatch takes the project queues in turn, a batch holding one
    project's events and running, settling, dead-lettering and replaying
    in that project, queues a stream entry re-read after a
    crash once, takes over the entries a dead member left unacknowledged
    (counted from the ids ``XAUTOCLAIM ... JUSTID`` answers, on MemoryRedis
    and on the unit job's Valkey), drops events past the depth cap
    and holds a bundle past its publish rate; dispatch respects
    ``batch`` / ``window_seconds``, ``concurrency``, the invocation rate
    and pause; a batch is sent without waiting and settled on a later pass
    from its command's stored outcome: success counts its events, a failure
    retries with backoff and lands in the dead letter after its last try,
    no outcome past the deadline is a lost try, an outcome that does not
    decrypt (wrong AAD, wrong key) is dead-lettered at once and never sent
    again, and an outage reading outcomes fails the tenant's pass with every
    batch still in flight; replay puts the batch back;
    a batch whose seat is waking waits on the retry set with the same try
    and asks for one wake; the send mints a grant and never waits; a declared event that does not fit
    its schema is dead-lettered at match time; ``core.event_handler_invoke``
    sends the batch to the bundle's process on this worker as the bundle's
    code, with the depth in its metadata, and a worker without that process
    refuses it. A handler that leaves the tenant is marked removed, its
    queue, retries and batches in flight are deleted after the grace (a
    sent batch's deadline) and its counters, dead letter and control after
    the retention, unless it comes back first. The views show why a
    handler's batches waited (seat waking, invocation rate) and the
    removed handlers still kept. What a seat may do to the stream and the
    delivery state is the key inventory's test (``events:stream``,
    ``handlers:*``).

Dependencies:
    - motet.core.event_handlers: keys, handlers, delivery, views
    - motet.interfaces.api.v1.handlers: the list model
    - motet.core.bundles.event_handlers: run_handler, the send to a bundle process
    - tests.fixtures.memory_redis: MemoryRedis
    - redis (redis-py) and the Valkey the unit tests use (``MOTET_REDIS_URL``), for the one test of a
      server's own reply; skipped where none answers

Usage:
    pytest tests/unit/core/test_event_delivery.py -q
"""

from __future__ import annotations

import json
import os
import time
import uuid
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.event_handlers import delivery, keys
from motet.core.event_handlers.installed import InstalledHandler, controls, set_paused, handlers_of
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.sealed_command_store import SealedCommandStore

pytestmark = pytest.mark.unit

# The real outcome read, before the autouse fixture replaces it.
_READ_STORED_OUTCOME = delivery._stored_outcome

TENANT = "acme"


def _event(kind: str = "core.tool_execution_completed", *, depth: int = 0, publisher: str = "core", project: str = "",
           **data: Any) -> Dict[str, Any]:
    from motet_sdk.events import new_event_id

    provenance: Dict[str, Any] = {"publisher": publisher, "tenant_id": TENANT, "depth": depth}
    if project:
        provenance["project_id"] = project
    return {"kind": kind, "event_id": new_event_id(), "source": "worker",
            "data": {"tenant_id": TENANT, "command_id": "c1", "command_type": kind.rsplit("_", 1)[0], "status": "success",
                     **data},
            "provenance": provenance}


def _default_queue(tenant_id: str, handler_id: str) -> str:
    """The handler's queue for the ``default`` project, where an event that names no project waits."""
    return keys.queue_key(tenant_id, handler_id, "default")


def _append(redis: MemoryRedis, event: Dict[str, Any], tenant: str = TENANT) -> None:
    redis.xadd(keys.stream_key(TENANT), {"tenant_id": tenant, "event": json.dumps(event)})


def _sub(**kw: Any) -> InstalledHandler:
    base = dict(id="shop:review", tenant_id=TENANT, bundle_id="shop", namespace="shop", handler="review",
                kinds=["core.tool_execution_completed"], scope="tenant", batch=10, run_as="shop")
    base.update(kw)
    return InstalledHandler(**base)


@pytest.fixture()
def redis() -> MemoryRedis:
    return MemoryRedis()


@pytest.fixture(autouse=True)
def _no_outcomes(monkeypatch: pytest.MonkeyPatch) -> None:
    """No command has stored an outcome unless a test says so."""
    monkeypatch.setattr(delivery, "_stored_outcome", lambda c, t, p: None)


def _pass(redis: MemoryRedis, subs: List[InstalledHandler], monkeypatch: pytest.MonkeyPatch, now: float = 1000.0
          ) -> List[Any]:
    started: List[Any] = []
    monkeypatch.setattr(delivery, "tenant_handlers", lambda r, t: list(subs))
    delivery.match_once(redis=redis, tenants=[TENANT], consumer="p1", now=now,
                        send=lambda sub, batch: started.append((TENANT, sub.id, batch["batch_id"])) or delivery.SENT)
    return started


def _sender(sent: List[Any]):
    return lambda sub, batch: sent.append(batch["batch_id"]) or delivery.SENT


# --- the stream ---


def test_a_triggerable_event_goes_on_the_tenants_stream_and_internal_traffic_does_not(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers.events import EventBus

    redis = MemoryRedis()
    published: List[str] = []
    redis.publish = lambda channel, payload: published.append(channel) or 1  # type: ignore[attr-defined]
    monkeypatch.setattr("motet.core.workers.events.portal_redis_call", lambda op, **kw: op(kw["sync_client"]))
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: None)
    bus = EventBus()
    bus._redis = redis

    bus.publish(_event())
    bus.publish({"kind": "reasoning_step", "data": {"tenant_id": TENANT}})
    bus.publish(_event("shop.order_placed", publisher="shop"))
    bus.publish(_event("crm.order_placed", publisher="shop"))  # not in its publisher's namespace
    bus.publish({"kind": "core.event_handler_invoke_completed", "data": {"tenant_id": TENANT,
                 "command_type": "core.event_handler_invoke"}})

    entries = redis.xrange(keys.stream_key(TENANT))
    assert [json.loads(f["event"])["kind"] for _, f in entries] == ["core.tool_execution_completed", "shop.order_placed"]
    assert {f["tenant_id"] for _, f in entries} == {TENANT}
    assert len(published) == 5


# --- handlers ---


def _catalog(**kw: Any) -> Dict[str, Any]:
    base = {"handlers": [{"name": "shop.review", "kinds": ["core.tool_execution_completed"], "batch": 5}],
            "permissions": {"events": {"publish": True, "observe": ["core.*"], "observe_scope": "tenant"}},
            "depends_on": [], "run_as": ["shop/*"], "namespace": "shop"}
    base.update(kw)
    return base


def test_a_package_declares_its_handlers_and_refused_ones_are_left_out() -> None:
    subs = handlers_of(TENANT, "shop", _catalog(handlers=[
        {"name": "review", "kinds": ["core.tool_execution_completed"], "batch": 5, "run_as": "shop/reviewer"},
        {"name": "not_observed", "kinds": ["core.agent_turn_completed"], "run_as": "shop"},
        {"name": "foreign_run_as", "kinds": ["core.tool_execution_started"], "run_as": "someone"},
        {"name": "other_bundle", "kinds": ["crm.order_placed"]},
    ], permissions={"events": {"observe": ["core.tool_execution_*", "crm.order_placed"], "observe_scope": "own"}}))
    assert [(s.id, s.batch, s.run_as, s.scope) for s in subs] == [("shop:review", 5, "shop/reviewer", "own")]

    with_dep = handlers_of(TENANT, "shop", _catalog(
        handlers=[{"name": "on_order", "kinds": ["crm.order_placed"]}], depends_on=["crm"],
        permissions={"events": {"observe": ["crm.*"]}}),
        dependency_catalogs={"crm": {"namespace": "crm", "permissions": {"events": {"publishes": [
            {"kind": "order_placed", "schema": {"type": "object", "required": ["id"]}}]}}}})
    assert [s.id for s in with_dep] == ["shop:on_order"]
    assert with_dep[0].declared == {"crm": ["order_placed"]} and "crm.order_placed" in with_dep[0].schemas


def test_pause_is_durable_through_the_change_log(redis: MemoryRedis) -> None:
    set_paused(redis, TENANT, "shop:review", True, by="admin")
    assert controls(redis, TENANT)["shop:review"]["paused"] is True
    changes = redis.xrange(f"{TENANT}:changes:{TENANT}")
    assert changes and changes[-1][1]["family"] == "handlers" and changes[-1][1]["member"] == "shop:review"


# --- matching ---


def test_the_pass_queues_matches_and_starts_a_batch(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    sub = _sub(where={"tool_name": "mcp.github.*"})
    _pass(redis, [sub], monkeypatch, now=1000.0)  # first seen: older events never reach it
    for name in ("mcp.github.list_prs", "mcp.slack.post", "mcp.github.merge"):
        _append(redis, _event(tool_name=name))
    _append(redis, _event("core.agent_turn_completed"))
    started = _pass(redis, [sub], monkeypatch, now=2_000_000_000.0)

    assert len(started) == 1
    tenant, sub_id, batch_id = started[0]
    batch = json.loads(redis.hget(keys.inflight_key(TENANT, sub.id), batch_id))
    assert [e["data"]["tool_name"] for e in batch["events"]] == ["mcp.github.list_prs", "mcp.github.merge"]
    assert batch["command_id"] == delivery.batch_command_id(batch_id, 1)
    assert redis.xlen(keys.stream_key(TENANT)) == 0


def test_an_entry_re_read_after_a_crash_is_queued_once(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """Queued, then the worker dies before the ack: the next pass re-reads the entry and does not queue it again."""
    sub = _sub()
    _pass(redis, [sub], monkeypatch, now=1000.0)
    _append(redis, _event())
    real_xack = redis.xack

    def _died(*_a: Any, **_k: Any) -> None:
        raise ConnectionError("the worker died before the ack")

    monkeypatch.setattr(redis, "xack", _died)
    assert _pass(redis, [sub], monkeypatch, now=2_000_000_000.0) == []  # the tenant's pass failed after queueing
    assert redis.llen(keys.queue_key(TENANT, sub.id, "default")) == 1
    monkeypatch.setattr(redis, "xack", real_xack)
    started = _pass(redis, [sub], monkeypatch, now=2_000_000_001.0)

    assert len(started) == 1
    batch = json.loads(redis.hget(keys.inflight_key(TENANT, sub.id), started[0][2]))
    assert len(batch["events"]) == 1
    assert redis.hget(keys.stats_key(TENANT, sub.id), "duplicates") == "1"
    assert redis.xlen(keys.stream_key(TENANT)) == 0
    assert redis.zcard(keys.seen_key(TENANT, sub.id)) == 1


def test_a_dead_members_entries_are_taken_over_and_matched(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """Read by a member that died before queueing: after the idle time another member takes the entries and queues them."""
    sub = _sub()
    _pass(redis, [sub], monkeypatch, now=1000.0)
    for _ in range(5):
        _append(redis, _event())
    key = keys.stream_key(TENANT)
    assert len(redis.xreadgroup(keys.MATCH_GROUP, "dead", {key: ">"})[0][1]) == 5  # delivered, never acknowledged
    assert _pass(redis, [sub], monkeypatch, now=2_000_000_000.0) == []  # not idle long enough: left to their reader
    assert redis.xlen(key) == 5
    monkeypatch.setattr(delivery, "RECLAIM_IDLE_MS", 50)  # two minutes on
    monkeypatch.setattr(delivery, "READ_BATCH", 2)
    time.sleep(0.1)
    # Up to the count asked, a batch at a time; then the rest; then nothing is left to take.
    assert delivery._claim_stale(redis, key, "p1", 4) == 4
    assert delivery._claim_stale(redis, key, "p1", 4) == 1
    assert delivery._claim_stale(redis, key, "p1", 4) == 0
    started = _pass(redis, [sub], monkeypatch, now=2_000_000_001.0)
    assert len(started) == 1 and redis.xlen(key) == 0
    batch = json.loads(redis.hget(keys.inflight_key(TENANT, sub.id), started[0][2]))
    assert len(batch["events"]) == 5


def test_the_stale_claim_counts_the_ids_a_server_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """``XAUTOCLAIM ... JUSTID`` through redis-py is the claimed ids alone: no cursor to follow, no list to measure."""
    import redis as redis_py

    client = redis_py.Redis.from_url(os.environ.get("MOTET_REDIS_URL") or "redis://localhost:6379/15",
                                     decode_responses=True, socket_connect_timeout=1)
    try:
        client.ping()
    except redis_py.ConnectionError:
        pytest.skip("no Valkey to claim on")
    key = keys.stream_key(f"ev{uuid.uuid4().hex[:10]}")
    try:
        client.xgroup_create(key, keys.MATCH_GROUP, id="0", mkstream=True)
        ids = [client.xadd(key, {"event": "{}", "tenant_id": "x"}) for _ in range(5)]
        client.xreadgroup(keys.MATCH_GROUP, "dead", {key: ">"})
        assert delivery._claim_stale(client, key, "p1", 10) == 0  # not idle for two minutes
        monkeypatch.setattr(delivery, "RECLAIM_IDLE_MS", 50)
        monkeypatch.setattr(delivery, "READ_BATCH", 2)
        time.sleep(0.1)
        assert client.xautoclaim(key, keys.MATCH_GROUP, "p1", min_idle_time=50, start_id="0-0", count=1,
                                 justid=True) == ids[:1]
        assert delivery._claim_stale(client, key, "p1", 3) == 3  # two calls of two and one, from the oldest each time
        assert delivery._claim_stale(client, key, "p1", 10) == 1
        assert delivery._claim_stale(client, key, "p1", 10) == 0
        owned = client.xreadgroup(keys.MATCH_GROUP, "p1", {key: "0"})[0][1]
        assert [entry_id for entry_id, _ in owned] == ids
    finally:
        client.delete(key)
        client.close()


def test_events_older_than_the_handler_never_reach_it(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _append(redis, _event())
    assert _pass(redis, [_sub()], monkeypatch, now=4_000_000_000.0) == []
    assert redis.llen(keys.queue_key(TENANT, "shop:review", "default")) == 0


def test_depth_past_the_cap_is_dropped_and_counted(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    sub = _sub()
    _pass(redis, [sub], monkeypatch, now=1000.0)
    _append(redis, _event(depth=3))
    _append(redis, _event(depth=4))
    started = _pass(redis, [sub], monkeypatch, now=2_000_000_000.0)
    batch = json.loads(redis.hget(keys.inflight_key(TENANT, sub.id), started[0][2]))
    assert [e["provenance"]["depth"] for e in batch["events"]] == [3]
    assert redis.hget(keys.tenant_stats_key(TENANT), "dropped_depth") == "1"


def test_a_bundle_past_its_publish_rate_waits_in_the_stream(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_EVENT_PUBLISH_PER_MINUTE", "2")
    sub = _sub(kinds=["shop.*"], batch=100)
    _pass(redis, [sub], monkeypatch, now=1000.0)
    for n in range(4):
        _append(redis, _event("shop.order_placed", publisher="shop", n=n))
    _pass(redis, [sub], monkeypatch, now=2_000_000_000.0)
    assert redis.xlen(keys.stream_key(TENANT)) == 2  # held: read again on a later pass
    assert redis.hget(keys.tenant_stats_key(TENANT), "held_publish_rate") == "1"
    _pass(redis, [sub], monkeypatch, now=2_000_000_000.0 + 120)  # the next minute
    assert redis.xlen(keys.stream_key(TENANT)) == 0


def test_own_scope_sees_only_the_bundles_own_events(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    sub = _sub(kinds=["*_completed"], scope="own")
    _pass(redis, [sub], monkeypatch, now=1000.0)
    _append(redis, _event("core.tool_execution_completed"))
    _append(redis, _event("shop.place_order_completed", command_type="shop.place_order"))
    started = _pass(redis, [sub], monkeypatch, now=2_000_000_000.0)
    batch = json.loads(redis.hget(keys.inflight_key(TENANT, sub.id), started[0][2]))
    assert [e["kind"] for e in batch["events"]] == ["shop.place_order_completed"]


def test_a_declared_event_that_breaks_its_schema_is_dead_lettered_at_once(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    sub = _sub(kinds=["crm.order_placed"], dependencies=["crm"], declared={"crm": ["order_placed"]},
               schemas={"crm.order_placed": {"type": "object", "required": ["id"]}})
    _pass(redis, [sub], monkeypatch, now=1000.0)
    _append(redis, _event("crm.order_placed", publisher="crm", id=1))
    _append(redis, {**_event("crm.order_placed", publisher="crm", project="west"), "data": {"tenant_id": TENANT}})
    started = _pass(redis, [sub], monkeypatch, now=2_000_000_000.0)
    batch = json.loads(redis.hget(keys.inflight_key(TENANT, sub.id), started[0][2]))
    assert [e["data"].get("id") for e in batch["events"]] == [1]
    dead = delivery.dead_letters(redis, TENANT, sub.id)
    assert len(dead) == 1 and "declared schema" in dead[0]["error"] and "'id'" in dead[0]["error"]
    assert dead[0]["project_id"] == "west"  # a replay runs it in the project it came from


# --- dispatch ---


def test_window_concurrency_rate_and_pause(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    sub = _sub(batch=3, window_seconds=5)
    for n in range(2):
        delivery._queue(redis, TENANT, sub, _event(n=n), now=100.0)
    started: List[Any] = []
    enqueue = _sender(started)
    assert delivery.dispatch_tenant(redis, TENANT, [sub], {}, budget=10, send=enqueue, now=102.0) == 0
    assert delivery.dispatch_tenant(redis, TENANT, [sub], {}, budget=10, send=enqueue, now=106.0) == 1
    for n in range(6):
        delivery._queue(redis, TENANT, sub, _event(n=n), now=106.0)
    # One in flight already: concurrency 1 starts nothing more.
    assert delivery.dispatch_tenant(redis, TENANT, [sub], {}, budget=10, send=enqueue, now=107.0) == 0
    two = sub.model_copy(update={"concurrency": 3})
    assert delivery.dispatch_tenant(redis, TENANT, [two], {}, budget=10, send=enqueue, now=107.0) == 2
    paused = {sub.id: {"paused": True}}
    delivery._queue(redis, TENANT, sub, _event(), now=107.0)
    assert delivery.dispatch_tenant(redis, TENANT, [two], paused, budget=10, send=enqueue, now=200.0) == 0
    monkeypatch.setenv("MOTET_EVENT_INVOKE_PER_MINUTE", "3")
    ten = sub.model_copy(update={"concurrency": 10, "batch": 1})
    for n in range(5):
        delivery._queue(redis, TENANT, sub, _event(n=n), now=300.0)
    assert delivery.dispatch_tenant(redis, TENANT, [ten], {}, budget=10, send=enqueue, now=300.0) == 3


# --- delivery ---


def _start_one(redis: MemoryRedis, sub: InstalledHandler, now: float = 100.0, project: str = "") -> str:
    delivery._queue(redis, TENANT, sub, _event(project=project), now=now)
    ids: List[str] = []
    delivery.dispatch_tenant(redis, TENANT, [sub], {}, budget=1, send=_sender(ids), now=now)
    return ids[0]


def _outcomes(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    stored: Dict[str, Any] = {}
    monkeypatch.setattr(delivery, "_stored_outcome", lambda c, t, p: stored.get(c))
    return stored


def test_a_sent_batch_is_settled_from_its_commands_outcome(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """The pass never waits: a sent batch stays in flight until a later pass reads its stored outcome."""
    sub = _sub()
    stored = _outcomes(monkeypatch)
    batch_id = _start_one(redis, sub)
    assert delivery._settle(redis, TENANT, sub, 101.0) == 1  # nothing stored yet: still in flight
    stored[delivery.batch_command_id(batch_id, 1)] = {"status": "completed", "result": {"status": "success"}}
    assert delivery._settle(redis, TENANT, sub, 102.0) == 0
    stats = redis.hgetall(keys.stats_key(TENANT, sub.id))
    assert stats["delivered"] == "1" and stats["last_status"] == "delivered"
    assert redis.hgetall(keys.inflight_key(TENANT, sub.id)) == {}


def test_a_failing_handler_retries_with_backoff_then_goes_to_the_dead_letter_and_replays(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    sub = _sub()
    stored = _outcomes(monkeypatch)
    clock = 100.0
    batch_id = _start_one(redis, sub, now=clock)
    commands: List[str] = []
    for attempt in (1, 2, 3):
        command_id = delivery.batch_command_id(batch_id, attempt)
        commands.append(command_id)
        stored[command_id] = {"status": "error", "error": "boom"}
        delivery._settle(redis, TENANT, sub, clock)
        if attempt < 3:
            [member] = redis.zrangebyscore(keys.retry_key(TENANT, sub.id), "-inf", "+inf")
            due = redis.zscore(keys.retry_key(TENANT, sub.id), member)
            assert due == clock + (30 if attempt == 1 else 120)
            clock = due
            ids: List[str] = []
            delivery.dispatch_tenant(redis, TENANT, [sub], {}, budget=1, send=_sender(ids), now=clock)
            assert ids == [batch_id]
    assert len(set(commands)) == 3  # one command id per try
    dead = delivery.dead_letters(redis, TENANT, sub.id)
    assert [d["batch_id"] for d in dead] == [batch_id] and dead[0]["attempts"] == 3 and dead[0]["error"] == "boom"

    assert delivery.replay(redis, TENANT, sub.id, by="admin") == 1
    assert delivery.dead_letters(redis, TENANT, sub.id) == []
    assert redis.llen(keys.queue_key(TENANT, sub.id, "default")) == 1


def test_a_batch_with_no_outcome_past_its_deadline_was_lost(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    sub = _sub()
    _start_one(redis, sub, now=100.0)
    late = 100.0 + keys.handler_timeout_seconds() + delivery.LOST_SLACK_SECONDS
    assert delivery._settle(redis, TENANT, sub, late - 1) == 1  # not past its deadline yet
    assert delivery._settle(redis, TENANT, sub, late + 1) == 0
    assert redis.zcard(keys.retry_key(TENANT, sub.id)) == 1
    assert "lost" in redis.hget(keys.stats_key(TENANT, sub.id), "last_error")


@pytest.fixture()
def sealed(monkeypatch: pytest.MonkeyPatch) -> SealedCommandStore:
    """Outcomes are read for real, from a command store holding real envelopes."""
    store = SealedCommandStore()
    monkeypatch.setattr(delivery, "_stored_outcome", _READ_STORED_OUTCOME)
    monkeypatch.setattr("motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
                        lambda: store.manager)
    return store


def _spoil(sealed: SealedCommandStore, command_id: str, how: str) -> None:
    """Store an outcome for ``command_id`` that does not open."""
    if how == "wrong_aad":
        sealed.put_outcome("another-try", {"status": "completed", "result": {"status": "success"}}, tenant=TENANT)
        sealed.misplace("outcome", "another-try", command_id)
    else:
        sealed.put_outcome(command_id, {"status": "completed", "result": {"status": "success"}}, tenant=TENANT)
        sealed.rekey()


@pytest.mark.parametrize("how", ["wrong_aad", "wrong_key"])
def test_a_try_whose_outcome_does_not_open_is_dead_lettered_and_never_sent_again(
        how: str, redis: MemoryRedis, sealed: SealedCommandStore) -> None:
    sub = _sub()
    batch_id = _start_one(redis, sub)
    _spoil(sealed, delivery.batch_command_id(batch_id, 1), how)

    assert delivery._settle(redis, TENANT, sub, 101.0) == 0
    dead = delivery.dead_letters(redis, TENANT, sub.id)
    assert [d["batch_id"] for d in dead] == [batch_id] and dead[0]["attempts"] == 1
    assert "record_unreadable" in dead[0]["error"] and "wrong key or AAD" in dead[0]["error"]
    assert redis.zcard(keys.retry_key(TENANT, sub.id)) == 0
    assert redis.hgetall(keys.inflight_key(TENANT, sub.id)) == {}
    # Past its deadline nothing is "lost" and retried: it is never sent again.
    late = 101.0 + keys.handler_timeout_seconds() + delivery.LOST_SLACK_SECONDS + 1
    assert delivery.dispatch_tenant(redis, TENANT, [sub], {}, budget=5,
                                    send=lambda s, b: pytest.fail("sent twice"), now=late) == 0


def test_a_try_found_with_an_unreadable_outcome_at_start_is_not_sent(
        redis: MemoryRedis, sealed: SealedCommandStore) -> None:
    sub = _sub()
    _spoil(sealed, delivery.batch_command_id("b-fixed", 1), "wrong_aad")
    # A try due again (the send of its first dispatch failed after the enqueue).
    redis.zadd(keys.retry_key(TENANT, sub.id), {json.dumps({"batch_id": "b-fixed", "events": [_event()],
                                                            "attempt": 1}): 100.0})
    assert delivery.dispatch_tenant(redis, TENANT, [sub], {}, budget=1,
                                    send=lambda s, b: pytest.fail("sent"), now=100.0) == 1
    delivery._settle(redis, TENANT, sub, 100.5)
    assert [d["batch_id"] for d in delivery.dead_letters(redis, TENANT, sub.id)] == ["b-fixed"]


def test_a_tries_outcome_is_read_under_the_batchs_project_only(
        redis: MemoryRedis, sealed: SealedCommandStore) -> None:
    sub = _sub()
    done = {"status": "completed", "result": {"status": "success"}}
    good = _start_one(redis, sub, project="sales")
    sealed.put_outcome(delivery.batch_command_id(good, 1), done, tenant=TENANT, project="sales")
    assert delivery._settle(redis, TENANT, sub, 101.0) == 0
    assert delivery.dead_letters(redis, TENANT, sub.id) == []

    # Sealed for another project under the try's command id: not this try's outcome.
    other = _start_one(redis, sub, project="sales")
    sealed.put_outcome(delivery.batch_command_id(other, 1), done, tenant=TENANT, project="default")
    assert delivery._settle(redis, TENANT, sub, 102.0) == 0
    dead = delivery.dead_letters(redis, TENANT, sub.id)
    assert [d["batch_id"] for d in dead] == [other] and "record_unreadable" in dead[0]["error"]


def test_an_outage_reading_outcomes_fails_the_tenants_pass_and_keeps_every_batch_in_flight(
        redis: MemoryRedis, sealed: SealedCommandStore, monkeypatch: pytest.MonkeyPatch) -> None:
    sub = _sub()
    batch_id = _start_one(redis, sub)
    sealed.put_outcome(delivery.batch_command_id(batch_id, 1), {"status": "completed"}, tenant=TENANT)
    sealed.outage()
    late = 100.0 + keys.handler_timeout_seconds() + delivery.LOST_SLACK_SECONDS + 1
    monkeypatch.setattr(delivery, "tenant_handlers", lambda r, t: [sub])
    report = delivery.match_once(redis=redis, tenants=[TENANT], consumer="p1", now=late,
                                 send=lambda s, b: pytest.fail("sent during an outage"))
    assert "Failed to fetch KEK" in report["failed"][TENANT]
    # Not lost, not retried, not dead: still in flight for the next pass.
    assert batch_id in redis.hgetall(keys.inflight_key(TENANT, sub.id))
    assert redis.zcard(keys.retry_key(TENANT, sub.id)) == 0 and delivery.dead_letters(redis, TENANT, sub.id) == []


def test_a_try_whose_command_already_finished_is_not_sent_again(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    sub = _sub()
    monkeypatch.setattr(delivery, "_stored_outcome", lambda c, t, p: {"status": "completed"})
    delivery._queue(redis, TENANT, sub, _event(), now=100.0)
    sent = delivery.dispatch_tenant(redis, TENANT, [sub], {}, budget=1,
                                    send=lambda sub, batch: pytest.fail("sent twice"), now=100.0)
    assert sent == 1  # counted as in flight; the next settle records it delivered


def test_a_batch_whose_seat_is_waking_waits_on_the_retry_set_with_the_same_try(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    sub = _sub(concurrency=3, batch=1)
    for n in range(3):
        delivery._queue(redis, TENANT, sub, _event(n=n), now=100.0)
    tried: List[str] = []
    waking = lambda s, batch: tried.append(batch["batch_id"]) or delivery.WAKING  # noqa: E731

    assert delivery.dispatch_tenant(redis, TENANT, [sub], {}, budget=10, send=waking, now=100.0) == 0
    assert len(tried) == 1  # the handler is left alone for this pass after the first
    assert redis.hgetall(keys.inflight_key(TENANT, sub.id)) == {}
    [member] = redis.zrangebyscore(keys.retry_key(TENANT, sub.id), "-inf", "+inf")
    held = json.loads(member)
    assert held["batch_id"] == tried[0] and held["attempt"] == 1 and "command_id" not in held
    assert redis.hget(keys.stats_key(TENANT, sub.id), "held_waking") == "1"
    assert redis.get(keys.rate_key(TENANT, "invoke", sub.id, 1)) in (None, "0")  # the invocation was given back

    ids: List[str] = []
    assert delivery.dispatch_tenant(redis, TENANT, [sub], {}, budget=10, send=_sender(ids), now=102.0) == 3
    assert ids[0] == tried[0]  # the held batch goes first, as the same try


def _wire_send(monkeypatch: pytest.MonkeyPatch, *, routes: bool, wakeable: bool = True) -> Dict[str, List[Any]]:
    from motet.core.commands.public_errors import CommandDispatchError, DispatchErrorCode

    calls: Dict[str, List[Any]] = {"order": [], "wakes": []}

    def send(command: Any, target: Any = None) -> str:
        calls["order"].append(f"send:{command.get_command_type()}")
        if not routes:
            raise CommandDispatchError("No workers passed filtering (killer: ComponentFilter)",
                                       code=DispatchErrorCode.NO_WORKER_ROUTE.value)
        return "bundle_1"

    monkeypatch.setattr("motet.core.security.user_grant_dispatch.mint_for",
                        lambda cmd, run_as_bundle=None: calls["order"].append(
                            f"mint:{cmd.distributed_context.user_grant}:{run_as_bundle}"))
    monkeypatch.setattr("motet.core.workers.invoker_context.get_distributed_invoker",
                        lambda: SimpleNamespace(send=send))
    monkeypatch.setattr("motet.core.workers.tenant_wake.should_wake_for", lambda **kw: wakeable)
    from motet.core.workers.tenant_wake import SeatWake

    monkeypatch.setattr("motet.core.workers.tenant_wake.seat_to_wake", lambda command: SeatWake("bundle", "shop"))
    monkeypatch.setattr("motet.core.workers.tenant_wake.request_wake",
                        lambda tenant_id, *, send, seat: calls["wakes"].append((tenant_id, seat.key())) or "w1")
    return calls


def _batch(batch_id: str = "b1") -> Dict[str, Any]:
    return {"batch_id": batch_id, "events": [_event()], "attempt": 1, "command_id": delivery.batch_command_id(batch_id, 1)}


def test_send_mints_a_grant_for_the_principal_and_sends_without_waiting(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _wire_send(monkeypatch, routes=True)
    assert delivery._send(redis, _sub(), _batch()) == delivery.SENT
    assert calls["order"] == ["mint:None:shop", "send:core.event_handler_invoke"]
    assert calls["wakes"] == []


def test_send_to_a_parked_seat_asks_for_one_wake_and_holds(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _wire_send(monkeypatch, routes=False)
    assert delivery._send(redis, _sub(), _batch("b1")) == delivery.WAKING
    assert delivery._send(redis, _sub(), _batch("b2")) == delivery.WAKING
    assert calls["wakes"] == [(TENANT, "bundle:shop")]  # one ensure while the marker lives
    assert redis.get(keys.waking_key(TENANT, "bundle:shop")) is not None


def test_send_that_cannot_route_and_is_no_wake_raises(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.public_errors import CommandDispatchError

    calls = _wire_send(monkeypatch, routes=False, wakeable=False)
    with pytest.raises(CommandDispatchError):
        delivery._send(redis, _sub(), _batch())
    assert calls["wakes"] == [] and redis.get(keys.waking_key(TENANT, "bundle:shop")) is None


def test_a_failed_wake_request_drops_its_marker(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _wire_send(monkeypatch, routes=False)

    def refuse(tenant_id: str, *, send: Any, seat: Any) -> str:
        raise RuntimeError("platform busy")

    monkeypatch.setattr("motet.core.workers.tenant_wake.request_wake", refuse)
    with pytest.raises(RuntimeError):
        delivery._send(redis, _sub(), _batch())
    assert redis.get(keys.waking_key(TENANT, "bundle:shop")) is None  # the next pass asks again


# --- the invoke command ---


class _FakeBundleProcess:
    """A bundle process stand-in: records each call and who was running when it came."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def describe(self) -> Dict[str, Any]:
        return {"namespace": "shop"}

    def call(self, kind: str, name: str, payload: Dict[str, Any], motet: Any) -> Dict[str, Any]:
        from motet.core.commands.context.state import running_bundle_id

        self.calls.append({"kind": kind, "name": name, "payload": payload,
                           "bundle": running_bundle_id(motet), "depth": motet.metadata["event_depth"]})
        return {}


def test_the_invoke_command_sends_the_batch_to_the_bundles_process(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles.process import manager
    from motet.core.commands.builtin.event_handler import EventHandlerInvokeData, event_handler_invoke

    process = _FakeBundleProcess()
    monkeypatch.setitem(manager._processes, "shop", process)
    event = _event(depth=1)
    motet = SimpleNamespace(metadata={}, bundle_id=None)
    data = EventHandlerInvokeData(bundle_id="shop", handler="review", handler_id="shop:review", batch_id="b1",
                                  events=[event], event_model="CommandCompleted", depth=1, attempt=2)

    out = event_handler_invoke.__wrapped__(data, motet)

    assert out == {"handler": "shop:review", "events": 1, "where": "bundle_process"}
    assert process.calls == [{
        "kind": "handler", "name": "shop.review",
        "payload": {"events": [event], "handler_id": "shop:review", "handler": "review", "attempt": 2,
                    "event_model": "CommandCompleted"},
        "bundle": "shop", "depth": 2,
    }]


def test_a_worker_without_the_bundles_process_refuses_the_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import event_handlers
    from motet.core.bundles.process import manager
    from motet.core.commands.builtin.event_handler import EventHandlerInvokeData

    monkeypatch.delitem(manager._processes, "shop", raising=False)
    motet = SimpleNamespace(metadata={"event_depth": 1}, bundle_id=None)
    data = EventHandlerInvokeData(bundle_id="shop", handler="review", handler_id="shop:review", batch_id="b1",
                                  events=[_event()], event_model="CommandCompleted", depth=0)

    with pytest.raises(LookupError, match="no bundle process for shop on this worker to run its handler review"):
        event_handlers.run_handler(motet, data)


def test_delivery_bookkeeping_uses_only_what_the_platforms_portal_client_offers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The platform's PortalRedisClient.pipeline() takes no arguments (no transaction=)."""

    class _PortalLike(MemoryRedis):
        def pipeline(self) -> Any:  # type: ignore[override]
            return super().pipeline()

    redis = _PortalLike()
    sub = _sub()
    stored = _outcomes(monkeypatch)
    batch_id = _start_one(redis, sub)
    stored[delivery.batch_command_id(batch_id, 1)] = {"status": "completed"}
    assert delivery._settle(redis, TENANT, sub, 101.0) == 0
    assert redis.hget(keys.stats_key(TENANT, sub.id), "delivered") == "1"
    other = _start_one(redis, sub)
    for _ in range(3):
        delivery._failed(redis, TENANT, sub.id, {**json.loads(redis.hget(keys.inflight_key(TENANT, sub.id), other) or
                                                               json.dumps({"batch_id": other, "events": []})),
                                                 "attempt": 3}, "boom", 1.0)
    assert delivery.dead_letters(redis, TENANT, sub.id) and delivery.replay(redis, TENANT, sub.id) == 1
    from motet.core.event_handlers.installed import set_paused

    set_paused(redis, TENANT, sub.id, True)


# --- removed handlers ---


def _changes(redis: MemoryRedis) -> List[Dict[str, Any]]:
    return [fields for _, fields in redis.xrange(f"{TENANT}:changes:{TENANT}")]


def _state_of(redis: MemoryRedis, sub: InstalledHandler) -> None:
    """A queued event, a batch to retry (two events), one in flight, a dead batch and a delivered count."""
    delivery._queue(redis, TENANT, sub, _event(), now=1001.0)
    redis.zadd(keys.retry_key(TENANT, sub.id), {json.dumps({"batch_id": "r1", "events": [_event(), _event()],
                                                           "attempt": 2}): 5000.0})
    redis.hset(keys.inflight_key(TENANT, sub.id), "f1", json.dumps({"batch_id": "f1", "events": [_event()],
                                                                    "attempt": 1}))
    delivery._dead_letter(redis, TENANT, sub.id, {"batch_id": "d1", "events": [_event()], "attempt": 3}, "boom", 1001.0)
    redis.hincrby(keys.stats_key(TENANT, sub.id), "delivered", 9)


def test_a_removed_handlers_delivery_state_goes_after_its_grace_and_its_record_after_retention(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.event_handlers import views

    review, audit = _sub(), _sub(id="shop:audit", handler="audit")
    _pass(redis, [review, audit], monkeypatch, now=1000.0)
    _state_of(redis, review)

    _pass(redis, [audit], monkeypatch, now=1010.0)  # the bundle's new version dropped review
    assert controls(redis, TENANT)[review.id]["removed_at"] == 1010.0
    grace = delivery.removed_grace_seconds()
    assert grace == keys.handler_timeout_seconds() + delivery.LOST_SLACK_SECONDS
    _pass(redis, [audit], monkeypatch, now=1010.0 + grace - 1)  # a batch sent before the removal may still finish
    assert redis.llen(keys.queue_key(TENANT, review.id, "default")) == 1 and redis.hlen(keys.inflight_key(TENANT, review.id)) == 1

    _pass(redis, [audit], monkeypatch, now=1010.0 + grace)
    for key in (_default_queue, keys.projects_key, keys.turn_key, keys.retry_key, keys.inflight_key):
        assert not redis.exists(key(TENANT, review.id))
    stats = redis.hgetall(keys.stats_key(TENANT, review.id))
    assert stats["dropped_removed"] == "4" and stats["delivered"] == "9"  # 1 queued + 2 to retry + 1 in flight
    assert [d["batch_id"] for d in delivery.dead_letters(redis, TENANT, review.id)] == ["d1"]
    assert controls(redis, TENANT)[review.id]["delivery_dropped_at"] == 1010.0 + grace

    monkeypatch.setattr(views, "tenant_handlers", lambda r, t: [audit])
    view = views.handlers_view(redis, TENANT)
    assert [row["id"] for row in view["handlers"]] == [audit.id]
    [gone] = view["removed"]
    assert gone["id"] == review.id and gone["bundle_id"] == "shop" and gone["handler"] == "review"
    assert gone["removed_at"] == 1010.0 and gone["kept_until"] == 1010.0 + 30 * 86_400
    assert gone["dead_letter"] == 1 and gone["dropped_removed"] == 4 and gone["delivered"] == 9
    assert views.handler_detail(redis, TENANT, review.id) is None  # no detail, pause or replay while removed

    _pass(redis, [audit], monkeypatch, now=1010.0 + 30 * 86_400)
    assert review.id not in controls(redis, TENANT) and audit.id in controls(redis, TENANT)
    assert not redis.exists(keys.stats_key(TENANT, review.id)) and not redis.exists(keys.dead_key(TENANT, review.id))
    tombstones = {(c["key"], c["member"]) for c in _changes(redis) if c["op"] == "delete"}
    assert (keys.dead_logical(review.id), "d1") in tombstones and (keys.CONTROL_LOGICAL, review.id) in tombstones
    assert views.handlers_view(redis, TENANT)["removed"] == []


def test_a_handler_that_comes_back_keeps_its_pause_counters_and_dead_letter(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    review = _sub()
    _pass(redis, [review], monkeypatch, now=1000.0)
    set_paused(redis, TENANT, review.id, True)
    _state_of(redis, review)
    _pass(redis, [], monkeypatch, now=1010.0)  # uninstalled: the tenant has no handlers left
    assert controls(redis, TENANT)[review.id]["removed_at"] == 1010.0
    _pass(redis, [], monkeypatch, now=1010.0 + delivery.removed_grace_seconds())
    assert not redis.exists(keys.queue_key(TENANT, review.id, "default"))

    _pass(redis, [review], monkeypatch, now=5000.0)  # reinstalled within the retention
    control = controls(redis, TENANT)[review.id]
    assert control["paused"] is True and control["first_seen_ms"] == 1_000_000
    assert "removed_at" not in control and "delivery_dropped_at" not in control
    assert redis.hget(keys.stats_key(TENANT, review.id), "delivered") == "9"
    assert delivery.dead_letters(redis, TENANT, review.id)


def test_a_handler_back_within_the_grace_keeps_its_delivery_state(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """A registry read that briefly misses a handler marks it removed and costs nothing else."""
    review = _sub()
    _pass(redis, [review], monkeypatch, now=1000.0)
    set_paused(redis, TENANT, review.id, True)  # its queue stays put through the passes
    _state_of(redis, review)
    _pass(redis, [], monkeypatch, now=1010.0)
    _pass(redis, [review], monkeypatch, now=1012.0)
    _pass(redis, [review], monkeypatch, now=1012.0 + delivery.removed_grace_seconds())
    assert "removed_at" not in controls(redis, TENANT)[review.id]
    assert redis.llen(keys.queue_key(TENANT, review.id, "default")) == 1 and redis.zcard(keys.retry_key(TENANT, review.id)) == 1
    assert redis.hget(keys.stats_key(TENANT, review.id), "dropped_removed") is None


def test_the_retention_is_a_setting(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_EVENT_REMOVED_RETENTION_DAYS", "1")
    review = _sub()
    _pass(redis, [review], monkeypatch, now=1000.0)
    _state_of(redis, review)
    _pass(redis, [], monkeypatch, now=1010.0)
    _pass(redis, [], monkeypatch, now=1010.0 + 86_400)  # past the grace and the retention in one pass
    assert controls(redis, TENANT) == {}
    for key in (_default_queue, keys.projects_key, keys.turn_key, keys.retry_key, keys.inflight_key, keys.stats_key,
                keys.dead_key):
        assert not redis.exists(key(TENANT, review.id))


# --- projects ---


def test_each_event_waits_in_its_projects_queue_and_a_batch_holds_one_project(redis: MemoryRedis) -> None:
    sub = _sub(concurrency=3, batch=10)
    for project in ("", "sales", "sales", "west"):
        delivery._queue(redis, TENANT, sub, _event(project=project), now=100.0)
    assert delivery.queued_projects(redis, TENANT, sub.id) == ["default", "sales", "west"]
    assert redis.llen(keys.queue_key(TENANT, sub.id, "sales")) == 2 and redis.llen(_default_queue(TENANT, sub.id)) == 1

    batches: List[Dict[str, Any]] = []
    sent = delivery.dispatch_tenant(redis, TENANT, [sub], {}, budget=10,
                                    send=lambda s, b: batches.append(b) or delivery.SENT, now=100.0)
    assert sent == 3
    assert sorted((b["project_id"], len(b["events"])) for b in batches) == [("default", 1), ("sales", 2), ("west", 1)]
    for batch in batches:
        assert {delivery.event_project(e) for e in batch["events"]} == {batch["project_id"]}
    # In flight, a batch keeps its project: the settle reads its outcome there.
    inflight = [json.loads(v) for v in redis.hgetall(keys.inflight_key(TENANT, sub.id)).values()]
    assert sorted(b["project_id"] for b in inflight) == ["default", "sales", "west"]


def test_the_handlers_command_runs_in_the_batchs_project(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: List[Any] = []
    calls = _wire_send(monkeypatch, routes=True)
    real_send = __import__("motet.core.workers.invoker_context", fromlist=["x"]).get_distributed_invoker().send
    monkeypatch.setattr("motet.core.workers.invoker_context.get_distributed_invoker",
                        lambda: SimpleNamespace(send=lambda command, target=None: sent.append(command) or real_send(command)))
    assert delivery._send(redis, _sub(), {**_batch("b-sales"), "project_id": "sales"}) == delivery.SENT
    assert delivery._send(redis, _sub(), _batch("b-old")) == delivery.SENT  # a batch that names no project
    assert [c.distributed_context.project_id for c in sent] == ["sales", "default"]
    assert [c.distributed_context.principal_id for c in sent] == ["shop", "shop"]
    assert calls["order"].count("send:core.event_handler_invoke") == 2


def test_project_queues_take_turns_so_a_busy_project_does_not_hold_another_back(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    sub = _sub(concurrency=1, batch=1)
    stored = _outcomes(monkeypatch)
    for project in ("sales", "sales", "sales", "", "west"):
        delivery._queue(redis, TENANT, sub, _event(project=project), now=100.0)
    served: List[str] = []
    for n in range(5):
        batches: List[Dict[str, Any]] = []
        assert delivery.dispatch_tenant(redis, TENANT, [sub], {}, budget=1,
                                        send=lambda s, b: batches.append(b) or delivery.SENT, now=100.0 + n) == 1
        (batch,) = batches
        served.append(batch["project_id"])
        stored[batch["command_id"]] = {"status": "completed", "result": {"status": "success"}}
    # One batch each in turn; the busy project's backlog follows.
    assert served == ["default", "sales", "west", "sales", "sales"]
    assert delivery.dispatch_tenant(redis, TENANT, [sub], {}, budget=1, send=lambda s, b: pytest.fail("nothing left"),
                                    now=200.0) == 0
    assert delivery.queued_projects(redis, TENANT, sub.id) == []  # an empty queue leaves the list
    assert delivery.in_turn(["a", "b", "c"], "b") == ["c", "a", "b"] and delivery.in_turn(["a", "b"], "") == ["a", "b"]


def test_a_project_queue_not_yet_ready_lets_the_next_one_go(redis: MemoryRedis) -> None:
    sub = _sub(batch=2, window_seconds=30)
    delivery._queue(redis, TENANT, sub, _event(project="sales"), now=100.0)  # one event, inside its window
    delivery._queue(redis, TENANT, sub, _event(project="west"), now=100.0)
    delivery._queue(redis, TENANT, sub, _event(project="west"), now=100.0)  # a full batch
    batches: List[Dict[str, Any]] = []
    assert delivery.dispatch_tenant(redis, TENANT, [sub], {}, budget=5,
                                    send=lambda s, b: batches.append(b) or delivery.SENT, now=101.0) == 1
    assert [(b["project_id"], len(b["events"])) for b in batches] == [("west", 2)]
    assert redis.llen(keys.queue_key(TENANT, sub.id, "sales")) == 1


def test_a_dead_batch_keeps_its_project_and_a_replay_queues_it_there(redis: MemoryRedis) -> None:
    from motet.core.event_handlers import views

    sub = _sub()
    delivery._dead_letter(redis, TENANT, sub.id, {"batch_id": "d1", "events": [_event(project="sales")], "attempt": 3,
                                                   "project_id": "sales"}, "boom", 100.0)
    delivery._dead_letter(redis, TENANT, sub.id, {"batch_id": "d2", "events": [_event()], "attempt": 3}, "boom", 101.0)
    assert [(d["batch_id"], d["project_id"]) for d in delivery.dead_letters(redis, TENANT, sub.id)] == [
        ("d1", "sales"), ("d2", "default")]
    assert delivery.replay(redis, TENANT, sub.id) == 2
    assert redis.llen(keys.queue_key(TENANT, sub.id, "sales")) == 1 and redis.llen(_default_queue(TENANT, sub.id)) == 1
    assert delivery.queued_projects(redis, TENANT, sub.id) == ["default", "sales"]

    row = views._row(redis, TENANT, sub, {})
    assert row["queued"] == 2 and row["queued_by_project"] == {"default": 1, "sales": 1}


# --- the views ---


def test_the_view_says_why_a_handlers_batches_waited(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.event_handlers import views

    sub = _sub(concurrency=3, batch=1)
    for n in range(3):
        delivery._queue(redis, TENANT, sub, _event(n=n), now=100.0)
    delivery.dispatch_tenant(redis, TENANT, [sub], {}, budget=10, send=lambda s, b: delivery.WAKING, now=100.0)
    monkeypatch.setattr(views, "tenant_handlers", lambda r, t: [sub])
    [row] = views.handlers_view(redis, TENANT)["handlers"]
    assert row["held_waking"] == 1 and row["held_invoke_rate"] == 0
    assert row["last_held_reason"] == "waking" and row["last_held_at"] == 100.0
    assert row["queued"] == 2 and row["retrying"] == 1

    monkeypatch.setenv("MOTET_EVENT_INVOKE_PER_MINUTE", "1")
    sent: List[str] = []
    delivery.dispatch_tenant(redis, TENANT, [sub], {}, budget=10, send=_sender(sent), now=200.0)
    assert len(sent) == 1  # the held retry took the minute's one invocation
    delivery.dispatch_tenant(redis, TENANT, [sub], {}, budget=10, send=_sender(sent), now=201.0)
    row = views.handler_detail(redis, TENANT, sub.id)
    assert row is not None and row["held_waking"] == 1 and row["held_invoke_rate"] >= 1
    assert row["last_held_reason"] == "invoke_rate" and row["last_held_at"] == 201.0


def test_the_api_model_carries_the_held_counters_and_the_removed_handlers(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.event_handlers import views
    from motet.interfaces.api.v1.handlers import HandlerList

    review, audit = _sub(), _sub(id="shop:audit", handler="audit")
    _pass(redis, [review, audit], monkeypatch, now=1000.0)
    delivery._held(redis, TENANT, audit.id, delivery.HELD_WAKING, 1001.0)
    _pass(redis, [audit], monkeypatch, now=1010.0)
    monkeypatch.setattr(views, "tenant_handlers", lambda r, t: [audit])
    listed = HandlerList(**views.handlers_view(redis, TENANT))
    assert listed.handlers[0].held_waking == 1 and listed.handlers[0].last_held_reason == "waking"
    assert [r.id for r in listed.removed] == [review.id] and listed.removed[0].kept_until > 1010.0


def test_a_tenant_falling_asleep_is_skipped_not_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tenant whose Valkey went to sleep after the asleep set was read waits for its wake; the pass goes on."""
    def _handlers(redis: Any, tenant_id: str) -> List[Any]:
        if tenant_id == "sleepy":
            raise RuntimeError("ASLEEP tenant 'sleepy''s Valkey is going to sleep")
        return []

    monkeypatch.setattr(delivery, "tenant_handlers", _handlers)
    report = delivery.match_once(redis=MemoryRedis(), tenants=["sleepy", "awake"], consumer="p1", now=1000.0,
                                 send=lambda sub, batch: None)
    assert report["failed"] == {} and report["status"] == "success"


# --- tenants that own no bundle registry ---


def _fleet(monkeypatch: pytest.MonkeyPatch, *, owners: List[str], fleet: List[str], asleep: List[str]) -> None:
    from motet.core.bundles import bundle_registry
    from motet.core.distributed import tenant_valkey_sleep
    from motet.core.tenancy import tenant_projection

    monkeypatch.setattr(bundle_registry, "registry_owners", lambda r: list(owners))
    monkeypatch.setattr(tenant_projection, "fleet_tenant_ids", lambda r: ["platform", *fleet])
    monkeypatch.setattr(tenant_valkey_sleep, "asleep_not_woken", lambda: set(asleep))
    monkeypatch.setattr(delivery, "_no_installs_trimmed_at", {})
    monkeypatch.setattr(delivery, "tenant_handlers", lambda r, t: [])


def _put(redis: MemoryRedis, tenant: str) -> None:
    redis.xadd(keys.stream_key(tenant), {"tenant_id": tenant, "event": json.dumps({"kind": "core.tenant_provisioned"})})


def _sweep(redis: MemoryRedis, now: float) -> Dict[str, Any]:
    return delivery.match_once(redis=redis, consumer="p1", now=now, send=lambda sub, batch: delivery.SENT)


def test_a_tenant_that_owns_no_registry_has_its_stream_emptied_so_its_valkey_can_sleep(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _fleet(monkeypatch, owners=[], fleet=["wb-051"], asleep=[])
    _put(redis, "wb-051")
    report = _sweep(redis, 1000.0)
    assert redis.xlen(keys.stream_key("wb-051")) == 0
    assert report["trimmed_without_installs"] == 1


def test_a_tenant_without_installs_is_trimmed_at_most_every_thirty_seconds(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _fleet(monkeypatch, owners=[], fleet=["wb-051"], asleep=[])
    _sweep(redis, 1000.0)
    _put(redis, "wb-051")
    _sweep(redis, 1000.0 + delivery.NO_INSTALLS_TRIM_SECONDS - 1)
    assert redis.xlen(keys.stream_key("wb-051")) == 1
    _sweep(redis, 1000.0 + delivery.NO_INSTALLS_TRIM_SECONDS)
    assert redis.xlen(keys.stream_key("wb-051")) == 0


def test_the_pass_leaves_a_sleeping_tenants_stream_and_visits_an_owner_once(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _fleet(monkeypatch, owners=["acme"], fleet=["acme", "wb-051", "wb-052"], asleep=["wb-052"])
    for tenant in ("acme", "wb-051", "wb-052"):
        _put(redis, tenant)
    report = _sweep(redis, 1000.0)
    assert redis.xlen(keys.stream_key("acme")) == 0  # an owner without handlers, trimmed by the owner's branch
    assert redis.xlen(keys.stream_key("wb-051")) == 0
    assert redis.xlen(keys.stream_key("wb-052")) == 1  # asleep: its events wait for its wake
    assert report["trimmed_without_installs"] == 1  # wb-051 only; acme is not visited twice


def test_a_trim_that_fails_is_logged_and_the_rest_are_trimmed(
        redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _fleet(monkeypatch, owners=[], fleet=["wb-051", "wb-052"], asleep=[])
    for tenant in ("wb-051", "wb-052"):
        _put(redis, tenant)
    real = redis.xtrim

    def flaky(key: str, maxlen: int, **kw: Any) -> int:
        if key == keys.stream_key("wb-051"):
            raise ConnectionError("unreachable")
        return real(key, maxlen, **kw)

    monkeypatch.setattr(redis, "xtrim", flaky)
    warnings: List[Dict[str, Any]] = []
    monkeypatch.setattr(delivery.logger, "warning", lambda event, **kw: warnings.append({"event": event, **kw}))
    report = _sweep(redis, 1000.0)
    assert redis.xlen(keys.stream_key("wb-052")) == 0
    assert redis.xlen(keys.stream_key("wb-051")) == 1
    assert report["trimmed_without_installs"] == 1
    assert [w["event"] for w in warnings] == ["event_stream_trim_failed"]
    assert warnings[0]["tenant_id"] == "wb-051"
    # Not stamped: the next pass tries it again.
    assert "wb-051" not in delivery._no_installs_trimmed_at
