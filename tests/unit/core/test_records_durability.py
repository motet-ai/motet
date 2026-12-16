"""
Motet - Records: the families a lost Valkey gets back, and the restore gate (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    Each family that once lived only in Valkey writes its change beside the
    live write and comes back from the record after a loss, with its
    remaining expiry and never once expired: disabled principals and
    revoked grants, the device registry, workspace tombstones and spawn
    waits. The device token locator is written after a registration's rows
    and dropped before a revocation's, and the reconcile makes locators
    match the registry. A rebuild restores counters before rows, moves the
    change stream's id past the record (also when a seat created the
    stream first), fills a partial live hash's missing fields and renews
    its lease; every seat start runs the gate, which drains the change
    stream first, waits for (or refuses on) a restore another member runs,
    and on a process with no record logs an error. A lost revocation store
    or tombstone set fails closed until it is restored; a spawn wait's
    marks are logged with their writes and its count is read from them; a
    revoke a rule raced reads the rules again.

Dependencies:
    - tests.fixtures.memory_redis: the keyspace (streams, expiries, XSETID)
    - motet.core.records.change_log / rebuild / tenant_restore: the code under test

Usage:
    pytest tests/unit/core/test_records_durability.py -q
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from motet.core.records import change_log
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

TENANT = "acme"


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    client = MemoryRedis()
    for target in ("get_sync_redis_client", "get_portal_redis_client"):
        monkeypatch.setattr(f"motet.core.distributed.redis_manager.{target}", lambda *_a, **_k: client)
    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync",
                        lambda **kw: SimpleNamespace(release_sync=lambda: True, renew_sync=lambda: True))
    return client


def _record(redis: MemoryRedis, tenant: str = TENANT) -> List[Dict[str, Any]]:
    """What the ingest would hold in ``records.kv`` after draining the tenant's change stream."""
    rows = [change_log.row_from_change(entry_id, fields)
            for entry_id, fields in redis.xrange(change_log.stream_key(tenant))]
    return change_log.collapse([r for r in rows if r is not None])


class _Conn:
    """A psycopg connection over a collapsed record: the rebuild's queries, in the shape Postgres answers them."""

    def __init__(self, record: List[Dict[str, Any]]) -> None:
        self.record = record
        self.queries: List[str] = []

    @contextmanager
    def transaction(self):
        yield

    @contextmanager
    def cursor(self, name: str = ""):
        conn = self
        now = datetime.now(timezone.utc)

        class _Cur:
            def execute(self, sql: str, params: Any = None) -> None:
                conn.queries.append(sql)
                if "starts_with(key" in sql:
                    self._pending = []  # no shelved conversations
                elif "max(sequence)" in sql:
                    by_conversation: Dict[str, int] = {}
                    for r in conn.record:
                        if not r["deleted"] and r["conversation_id"] and r["sequence"] is not None:
                            by_conversation[r["conversation_id"]] = max(by_conversation.get(r["conversation_id"], 0),
                                                                        r["sequence"])
                    self._pending = list(by_conversation.items())
                elif "version_ms DESC" in sql:
                    newest = max(((r["version_ms"], r["version_seq"]) for r in conn.record), default=None)
                    self._pending = [newest] if newest else []
                else:
                    live = [r for r in conn.record if not r["deleted"] and (r["expires_at"] is None or r["expires_at"] > now)]
                    self._pending = [
                        (r["key"], r["member"], r["kind"], json.loads(r["value"]), r["b64"],
                         json.loads(r["indexes"] or "[]"), r["expires_at"], r["family"], r.get("embedding"))
                        for r in sorted(live, key=lambda r: (r["key"], r["member"]))
                    ]

            def fetchmany(self, n: int) -> List[tuple]:
                out, self._pending = self._pending[:n], self._pending[n:]
                return out

            def fetchall(self) -> List[tuple]:
                return self._pending

            def fetchone(self) -> Any:
                return self._pending[0] if self._pending else None

        yield _Cur()


def _lose_and_rebuild(redis: MemoryRedis, tenant: str = TENANT) -> Dict[str, int]:
    """Drop every tenant key but the change stream (Valkey lost them), then rebuild from the record."""
    record = _record(redis, tenant)
    for key in list(redis.scan_iter(match=f"{tenant}:*")):
        if key != change_log.stream_key(tenant):
            redis.delete(key)
    counts = change_log.rebuild_tenant(redis, _Conn(record), tenant)
    change_log.mark_built(redis, tenant)  # as rebuild_once does once the rebuild returns
    return counts


# --- disabled principals and revoked grants ---------------------------------


def test_revocations_come_back_after_a_loss_and_a_dead_grant_does_not(redis: MemoryRedis) -> None:
    from motet.core.security import user_grant_revocations as ugr

    ugr.disable_principal(TENANT, "u1")
    ugr.disable_principal(TENANT, "u2")
    ugr.enable_principal(TENANT, "u2")
    now = time.time()
    ugr.revoke_grant(TENANT, "jti-live", now + 600)
    ugr.revoke_grant(TENANT, "jti-dead", now - 3600)  # already past its expiry: never written

    _lose_and_rebuild(redis)

    assert ugr.disabled_principals(TENANT) == ["u1"]
    assert ugr.refusal_for(SimpleNamespace(tenant_id=TENANT, principal_id="u3", jti="jti-live")) == "grant_revoked"
    assert ugr.refusal_for(SimpleNamespace(tenant_id=TENANT, principal_id="u3", jti="jti-dead")) is None
    assert 0 < redis.ttl(f"{TENANT}:user_grants:revoked:jti-live") <= 600 + 120


def test_an_expired_revocation_row_is_not_restored(redis: MemoryRedis) -> None:
    pipe = redis.pipeline()
    change_log.put_string(pipe, TENANT, "user_grants:revoked:old", "1", family="user_grants",
                          expires_at=time.time() - 5)
    pipe.execute()
    _lose_and_rebuild(redis)
    assert not redis.exists(f"{TENANT}:user_grants:revoked:old")


# --- the device registry -----------------------------------------------------


def _register(redis: MemoryRedis) -> Any:
    from motet.core.devices.registry import DeviceRegistry
    import base64

    registry = DeviceRegistry(client=redis)
    record, token = registry.register(principal_id="alice", tenant_id=TENANT, device_name="laptop",
                                      public_key=base64.b64encode(b"\x01" * 32).decode())
    return registry, record, token


def test_a_registration_writes_the_platform_locator_after_its_rows(redis: MemoryRedis, monkeypatch) -> None:
    from motet.core.devices.registry import DeviceRegistry

    order: List[str] = []
    real_execute = type(redis.pipeline()).execute
    real_set = redis.set

    def _execute(self: Any) -> Any:
        order.append("tenant rows")
        return real_execute(self)

    def _set(key: str, *a: Any, **k: Any) -> Any:
        if key.startswith("motet:device_registry:token:"):
            order.append("locator")
        return real_set(key, *a, **k)

    monkeypatch.setattr(type(redis.pipeline()), "execute", _execute)
    monkeypatch.setattr(redis, "set", _set)
    registry, record, token = _register(redis)
    assert order == ["tenant rows", "locator"]
    assert isinstance(registry, DeviceRegistry) and registry.connect(token, record.device_id) is not None


def test_a_revocation_drops_the_locator_before_its_rows(redis: MemoryRedis, monkeypatch) -> None:
    registry, record, token = _register(redis)
    order: List[str] = []
    real_execute = type(redis.pipeline()).execute
    real_delete = redis.delete

    def _execute(self: Any) -> Any:
        order.append("tenant rows")
        return real_execute(self)

    def _delete(*keys: str) -> Any:
        if any(k.startswith("motet:device_registry:token:") for k in keys):
            order.append("locator")
        return real_delete(*keys)

    monkeypatch.setattr(type(redis.pipeline()), "execute", _execute)
    monkeypatch.setattr(redis, "delete", _delete)
    assert registry.revoke(TENANT, "alice", record.device_id)
    assert order == ["locator", "tenant rows"]
    assert registry.connect(token, record.device_id) is None


def test_the_registry_comes_back_after_a_loss_and_its_locator_with_it(redis: MemoryRedis) -> None:
    from motet.core.devices.registry import DeviceRegistry, Effect, device_rules, reconcile_device_locators

    registry, record, token = _register(redis)
    registry.add_rule(TENANT, "alice", record.device_id, pattern="git push *", effect=Effect.ASK)
    token = registry.connect(token, record.device_id).next_token  # handed out: the locator a restore brings back
    gone, _gone_token = registry.register(principal_id="alice", tenant_id=TENANT, device_name="old",
                                          public_key=record.public_key)
    registry.revoke(TENANT, "alice", gone.device_id)

    _lose_and_rebuild(redis)
    redis.delete(*[k for k in redis.scan_iter(match="motet:device_registry:token:*")])  # the platform lost them too
    reconcile_device_locators(redis, tenant_ids=[TENANT])

    restored = DeviceRegistry(client=redis)
    assert restored.connect(token, record.device_id) is not None
    assert [r.pattern for r in device_rules(TENANT, record.device_id, redis)] == ["git push *"]
    assert restored.get(TENANT, record.device_id).last_connected_at
    assert [d.device_id for d in restored.list_devices(TENANT, "alice")] == [record.device_id]
    assert restored.get(TENANT, gone.device_id).revoked
    assert device_rules(TENANT, gone.device_id, redis) == []


def test_a_full_reconcile_drops_a_locator_whose_device_is_gone(redis: MemoryRedis, monkeypatch) -> None:
    from motet.core.devices.registry import reconcile_device_locators

    _registry, _record_, _token = _register(redis)
    redis.set("motet:device_registry:token:feed", TENANT)  # no device row names it
    monkeypatch.setattr("motet.core.tenancy.tenant_projection.fleet_tenant_ids", lambda _r: ["platform", TENANT])
    counts = reconcile_device_locators(redis)
    assert counts["dropped"] == 1 and not redis.exists("motet:device_registry:token:feed")
    assert len(list(redis.scan_iter(match="motet:device_registry:token:*"))) == 1


# --- workspace tombstones ----------------------------------------------------


def test_tombstones_come_back_with_their_retire_date(redis: MemoryRedis) -> None:
    from motet.core.distributed.seats import workspace_tombstones as wt

    now = time.time()
    wt.mark_conversations_deleted(TENANT, ["c-recent"], now=now)
    pipe = redis.pipeline()  # one past its keep: the record holds it, expired
    change_log.add_zmember(pipe, TENANT, wt.DELETED_LOGICAL, "c-old", now - wt.TOMBSTONE_KEEP_S - 60,
                           family=wt.CHANGE_FAMILY, expires_at=now - 60)
    pipe.execute()

    _lose_and_rebuild(redis)

    assert wt.deleted_conversations(TENANT) == {"c-recent"}
    assert redis.zscore(wt.tombstone_key(TENANT), "c-old") is None
    assert 0 < redis.ttl(wt.tombstone_key(TENANT)) <= wt.TOMBSTONE_KEEP_S


# --- spawn waits -------------------------------------------------------------


def test_a_spawn_wait_comes_back_so_its_parent_still_resumes(redis: MemoryRedis, monkeypatch) -> None:
    from motet.core.orchestration.turn import subagent_wait as sw

    monkeypatch.setattr(sw, "_seal", lambda key, content, ident: json.dumps({"sealed": content}))
    monkeypatch.setattr(sw, "_open", lambda raw, key, ident: None if raw is None else json.loads(raw)["sealed"])
    motet = SimpleNamespace(tenant_id=TENANT, project_id="default", principal_id="u1", conversation_id="parent")
    wait_id = sw.store_wait(motet, state={"results": [{"answer": 1}]})
    assert not sw.link_children(motet, wait_id=wait_id, parent_checkpoint_id="cp-1", child_cids=["kid-a", "kid-b"])
    assert sw.record_child_result(SimpleNamespace(**{**vars(motet), "conversation_id": "kid-a"}), "kid-a",
                                  {"final_response": "a"}) is None

    _lose_and_rebuild(redis)

    assert sw.load_wait(motet, wait_id)["results"] == [{"answer": 1}]
    assert sw.child_results(motet, ["kid-a"]) == {"kid-a": {"final_response": "a"}}
    assert 0 < redis.ttl(sw.state_key(TENANT, wait_id)) <= sw.TTL_SECONDS
    # The last sub-agent's mark still completes the restored wait and hands back the parent's link.
    link = sw.record_child_result(SimpleNamespace(**{**vars(motet), "conversation_id": "kid-b"}), "kid-b",
                                  {"final_response": "b"})
    assert link is not None and link["parent_checkpoint_id"] == "cp-1"


# --- the rebuild -------------------------------------------------------------


def test_a_rebuild_restores_counters_before_rows_and_moves_the_stream_id(redis: MemoryRedis) -> None:
    pipe = redis.pipeline()
    change_log.put_hash(pipe, TENANT, "conversation:c1:transcript:5", {"_envelope": "x"}, family="transcript",
                        conversation_id="c1", sequence=5)
    pipe.execute()
    record = _record(redis)
    redis.flushdb()  # the stream went with everything else
    conn = _Conn(record)

    counts = change_log.rebuild_tenant(redis, conn, TENANT)

    assert ["max(sequence)" in q for q in conn.queries][:1] == [True]  # counters first
    assert redis.get(f"{TENANT}:conversation:c1:transcript_seq") == "5"
    newest = max((r["version_ms"], r["version_seq"]) for r in record)
    assert counts["stream_id_moved"] == 1
    assert redis.xinfo_stream(change_log.stream_key(TENANT))["last-generated-id"] == f"{newest[0]}-{newest[1]}"
    assert redis.xlen(change_log.stream_key(TENANT)) == 0
    later = redis.xadd(change_log.stream_key(TENANT), {"k": "v"})
    assert MemoryRedis._id_key(later) > newest


def test_a_rebuild_renews_its_lease_while_it_runs(redis: MemoryRedis, monkeypatch) -> None:
    from motet.core.records import rebuild

    renewed: List[float] = []  # ttl_seconds=0.1 below: a renewal every 0.05 s
    released: List[bool] = []
    lease = SimpleNamespace(renew_sync=lambda: renewed.append(time.time()) or True,
                            release_sync=lambda: released.append(True))
    monkeypatch.setattr("motet.core.distributed.redis_manager.acquire_distributed_lock_sync", lambda **kw: lease)
    monkeypatch.setattr(rebuild, "MIN_RENEW_SECONDS", 0.05)

    def _slow() -> str:
        time.sleep(0.3)
        return "done"

    assert rebuild.rebuild_once(redis, "acme:kv:built", "lock:platform:kv_rebuild:acme", _slow, label="kv",
                                ttl_seconds=0.1) == "done"
    assert renewed and released == [True] and redis.exists("acme:kv:built")


# --- the gate ----------------------------------------------------------------


@pytest.fixture
def gate_world(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    from motet.core.records import tenant_restore

    calls: List[str] = []
    monkeypatch.setattr("motet.core.audit.ingest.audit_database_url", lambda: "postgresql://record")
    monkeypatch.setattr("motet.core.audit.ingest.drain_tenant",
                        lambda redis_, conn, tid, **kw: calls.append(f"drain:{kw['spec'].label}") or {})
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "platform_a")
    monkeypatch.setattr("motet.core.tenancy.search_indexes.ensure_tenant_search_indexes", lambda **kw: {})
    monkeypatch.setattr("motet.core.workers.concurrency_primitives.worker_sleep", lambda s: time.sleep(0.01))

    def _restore(redis_: Any, conn: Any, tid: str, *, ensure_indexes: Any) -> Optional[Dict[str, int]]:
        calls.append("restore")
        redis_.set(change_log.built_marker_key(tid), "1")
        return {"restored": 1}

    monkeypatch.setattr(tenant_restore, "restore_tenant_records", _restore)

    @contextmanager
    def _connect(url: str, **kw: Any):
        yield object()

    return {"calls": calls, "connect": _connect, "module": tenant_restore}


def test_the_gate_is_one_exists_when_nothing_was_lost(redis: MemoryRedis, gate_world: Dict[str, Any]) -> None:
    redis.set(change_log.built_marker_key(TENANT), "1")
    assert gate_world["module"].gate_tenant(TENANT, redis=redis, connect=gate_world["connect"]) is None
    assert gate_world["calls"] == []


def test_the_gate_drains_the_change_stream_then_restores(redis: MemoryRedis, gate_world: Dict[str, Any]) -> None:
    assert gate_world["module"].gate_tenant(TENANT, redis=redis, connect=gate_world["connect"]) == {"restored": 1}
    assert gate_world["calls"] == ["drain:changes", "restore"]


def test_the_gate_waits_for_another_members_restore_and_refuses_past_its_wait(redis: MemoryRedis,
                                                                               gate_world: Dict[str, Any],
                                                                               monkeypatch) -> None:
    module = gate_world["module"]
    monkeypatch.setattr(module, "restore_tenant_records", lambda *a, **k: None)  # another member holds the lease
    with pytest.raises(module.TenantRecordsNotRestored):
        module.gate_tenant(TENANT, redis=redis, connect=gate_world["connect"], wait_seconds=0.05)


def test_every_seat_start_restores_the_tenant_first(monkeypatch) -> None:
    from motet.core.distributed.seats import lifecycle
    from motet.core.distributed.seats.backends import SeatStart

    order: List[str] = []
    monkeypatch.setattr("motet.core.records.tenant_restore.gate_tenant", lambda tid: order.append(f"gate:{tid}"))
    backend = SimpleNamespace(start_seat=lambda start: order.append(f"start:{start.seat_id}") or {"success": True})
    assert lifecycle.start_gated(backend, SeatStart(role="worker", seat_id="core_acme1", tenant_id=TENANT))["success"]
    lifecycle.start_gated(backend, SeatStart(role="worker", seat_id="core_blank", blank=True))  # no tenant: no gate
    assert order == [f"gate:{TENANT}", "start:core_acme1", "start:core_blank"]


def test_the_seat_module_starts_every_seat_through_the_gate() -> None:
    """One place: no role's start in seats/tenant.py reaches the backend without the gate."""
    from pathlib import Path

    import motet.core.distributed.seats.tenant as ts

    source = Path(ts.__file__).read_text()
    code = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith(("#", "``", "-")))
    assert "backend.start_seat(" not in code.split('"""', 2)[-1]
    assert "start_gated(backend, " in source


def test_a_process_without_a_record_logs_an_error_and_lets_the_tenant_go_on(redis: MemoryRedis,
                                                                             monkeypatch) -> None:
    from motet.core.records import tenant_restore

    errors: List[str] = []
    monkeypatch.setattr("motet.core.audit.ingest.audit_database_url", lambda: "")
    monkeypatch.setattr(tenant_restore.logger, "error", lambda event, **kw: errors.append(event))
    assert tenant_restore.gate_tenant(TENANT, redis=redis) is None
    assert errors == ["tenant_records_gate_without_record"]
    assert redis.exists(change_log.built_marker_key(TENANT))


# --- the review fixes: fail closed, atomic marks, the stream, partial hashes, revoke under WATCH ---


def test_a_lost_revocation_store_refuses_until_it_is_restored(redis: MemoryRedis) -> None:
    from motet.core.security import user_grant_revocations as ugr

    claims = SimpleNamespace(tenant_id=TENANT, principal_id="u1", jti="j1")
    change_log.mark_built(redis, TENANT)
    assert ugr.refusal_for(claims) is None and ugr.principal_refusal(TENANT, "u1") is None
    redis.delete(change_log.built_marker_key(TENANT))  # the tenant's Valkey lost it: an empty set is not a pass
    assert ugr.refusal_for(claims) == "revocation_unknown"
    assert ugr.principal_refusal(TENANT, "u1") == "revocation_unknown"


def test_a_lost_tombstone_set_refuses_a_workspace_until_it_is_restored(redis: MemoryRedis, monkeypatch) -> None:
    from motet.core.distributed.seats import workspace_tombstones as wt
    from motet.core.records.tenant_restore import TenantRecordsNotRestored

    monkeypatch.setattr(wt, "_client", lambda: redis)
    change_log.mark_built(redis, TENANT)
    wt.mark_conversations_deleted(TENANT, ["c-gone"])
    assert wt.is_conversation_deleted(TENANT, "c-gone") and not wt.is_conversation_deleted(TENANT, "c-live")
    redis.delete(change_log.built_marker_key(TENANT))
    with pytest.raises(TenantRecordsNotRestored):
        wt.is_conversation_deleted(TENANT, "c-live")


def _wait_world(monkeypatch: pytest.MonkeyPatch, children: List[str]) -> Any:
    from motet.core.orchestration.turn import subagent_wait as sw

    monkeypatch.setattr(sw, "_seal", lambda key, content, ident: json.dumps({"sealed": content}))
    monkeypatch.setattr(sw, "_open", lambda raw, key, ident: None if raw is None else json.loads(raw)["sealed"])
    motet = SimpleNamespace(tenant_id=TENANT, project_id="default", principal_id="u1", conversation_id="parent")
    wait_id = sw.store_wait(motet, state={"results": []})
    sw.link_children(motet, wait_id=wait_id, parent_checkpoint_id="cp-1", child_cids=children)
    return sw, motet, wait_id


def _finish(sw: Any, motet: Any, child: str) -> Any:
    return sw.record_child_result(SimpleNamespace(**{**vars(motet), "conversation_id": child}), child, {"r": child})


def test_each_mark_is_logged_with_its_write_and_the_count_is_read_from_the_marks(redis: MemoryRedis,
                                                                                monkeypatch) -> None:
    sw, motet, wait_id = _wait_world(monkeypatch, ["kid-a", "kid-b", "kid-c"])
    assert _finish(sw, motet, "kid-a") is None and _finish(sw, motet, "kid-b") is None

    _lose_and_rebuild(redis)  # two marks done when the Valkey went

    state = redis.hgetall(sw.state_key(TENANT, wait_id))
    assert {k for k in state if k.startswith("done:")} == {"done:kid-a", "done:kid-b"} and "count" not in state
    link = _finish(sw, motet, "kid-c")  # the third mark still completes the restored wait
    assert link is not None and link["parent_checkpoint_id"] == "cp-1"
    assert _finish(sw, motet, "kid-c") is None  # and resumes it once


def test_a_marks_record_expires_with_the_wait_not_later(redis: MemoryRedis, monkeypatch) -> None:
    sw, motet, wait_id = _wait_world(monkeypatch, ["kid-a", "kid-b"])
    redis.expire(sw.state_key(TENANT, wait_id), 60)  # the wait has a minute left
    _finish(sw, motet, "kid-a")
    rows = [r for r in _record(redis) if r["member"] == "done:kid-a"]
    assert rows and rows[0]["expires_at"].timestamp() <= time.time() + 61


def test_the_stream_id_moves_when_a_seat_created_the_stream_first(redis: MemoryRedis) -> None:
    pipe = redis.pipeline()
    change_log.put_hash(pipe, TENANT, "conversation:c1:transcript:1", {"_envelope": "x"}, family="transcript",
                        conversation_id="c1", sequence=1)
    pipe.execute()
    record = _record(redis)
    redis.flushdb()
    seat_entry = redis.xadd(change_log.stream_key(TENANT), {"k": "a seat wrote after the loss"})

    change_log.rebuild_tenant(redis, _Conn(record), TENANT)

    assert [f["k"] for _id, f in redis.xrange(change_log.stream_key(TENANT))] == ["a seat wrote after the loss"]
    assert redis.xinfo_stream(change_log.stream_key(TENANT))["last-generated-id"] == seat_entry


def test_a_partial_live_hash_gets_its_missing_fields_back_and_keeps_the_newer_ones(redis: MemoryRedis) -> None:
    pipe = redis.pipeline()
    change_log.put_hash(pipe, TENANT, "devices:meta:d1", {"token_hash": "h1", "principal_id": "alice",
                                                          "last_connected_at": "old"}, family="devices")
    pipe.execute()
    record = _record(redis)
    redis.flushdb()
    redis.hset(f"{TENANT}:devices:meta:d1", "last_connected_at", "new")  # a live write on the emptied Valkey

    change_log.rebuild_tenant(redis, _Conn(record), TENANT)

    assert redis.hgetall(f"{TENANT}:devices:meta:d1") == {"token_hash": "h1", "principal_id": "alice",
                                                          "last_connected_at": "new"}


def test_a_revoke_that_a_rule_raced_reads_the_rules_again(redis: MemoryRedis, monkeypatch) -> None:
    from motet.core.devices.registry import Effect
    from tests.fixtures import memory_redis

    registry, record, _token = _register(redis)
    registry.add_rule(TENANT, "alice", record.device_id, pattern="ls *", effect=Effect.ALLOW)
    monkeypatch.setattr(memory_redis._Pipeline, "watch_error", 1)  # a rule changed between the read and EXEC
    assert registry.revoke(TENANT, "alice", record.device_id)
    tombstoned = [r for r in _record(redis) if r["key"].startswith("devices:rules:") and r["deleted"]]
    assert len(tombstoned) == 1 and memory_redis._Pipeline.watch_error == 0


def test_a_rebuild_skips_rows_of_a_family_the_runtime_no_longer_has(redis: MemoryRedis) -> None:
    """A row whose key no key family covers (a renamed or retired family) is counted, not written back."""
    pipe = redis.pipeline()
    change_log.put_hash(pipe, TENANT, "automations:control", {"paused": "1"}, family="handlers")
    change_log.put_string(pipe, TENANT, "user_grants:revoked:g1", "1", family="user_grants")
    pipe.execute()
    counts = _lose_and_rebuild(redis)
    assert not redis.exists(f"{TENANT}:automations:control")
    assert redis.exists(f"{TENANT}:user_grants:revoked:g1")
    assert counts["retired"] == 1
