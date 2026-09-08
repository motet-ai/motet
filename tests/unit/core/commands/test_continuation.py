"""
Motet - Command Continuation Unit Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-08

Description:
    Unit coverage for journaled re-entry: the resumable flag on decorated
    commands and the transport envelope, journal record/flush/replay and
    fail-closed mismatch, awaiting-entry hydration from stored child
    outcomes, the continuation node barrier (including the fast-child race
    and exactly-once resume claim), decorator suspend handling, and
    composition replay of journaled do() results without transport.

Dependencies:
    - pytest
    - motet.core.commands.continuation

Notes:
    - Redis is an in-file stub (``_StubRedis``) exposing only the surface the
      continuation module exercises, returning bytes like a real client. We
      intentionally do not pull in fakeredis (same policy as
      tests/unit/distributed/test_workspace_container_registry.py).
"""

from __future__ import annotations

import fnmatch
import json
from typing import Any, Dict
from unittest.mock import MagicMock, patch

import pytest
from pydantic import Field

from motet.core.commands import continuation as cont
from motet.core.commands.base_command_data import BaseCommandData
from motet.core.commands.continuation import (
    CommandSuspended,
    ContinuationJournal,
    JournalMismatchError,
)
from motet.core.commands.decorator import MotetContext, distributed_command


def _b(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    return str(value).encode()


class _StubPipeline:
    """Queues stub-client calls; execute() runs them in order."""

    def __init__(self, client: "_StubRedis"):
        self._client = client
        self._ops: list = []

    def __getattr__(self, name: str):
        def _queue(*args: Any, **kwargs: Any) -> "_StubPipeline":
            self._ops.append((name, args, kwargs))
            return self

        return _queue

    def execute(self) -> list:
        return [getattr(self._client, op)(*args, **kwargs) for op, args, kwargs in self._ops]


class _StubRedis:
    """In-memory Redis with only the surface the continuation module uses.

    Values come back as bytes, matching a real (non-decoding) client. TTLs
    are recorded but never enforced — expiry is not under test here.
    """

    def __init__(self) -> None:
        self._strings: Dict[str, bytes] = {}
        self._hashes: Dict[str, Dict[bytes, bytes]] = {}
        self._lists: Dict[str, list] = {}
        self._ttls: Dict[str, int] = {}

    def _all_keys(self) -> list:
        return list(self._strings) + list(self._hashes) + list(self._lists)

    # -- strings ----------------------------------------------------------
    def set(self, key: str, value: Any, nx: bool = False, ex: Any = None):
        if nx and key in self._all_keys():
            return None
        self._strings[key] = _b(value)
        if ex is not None:
            self._ttls[key] = int(ex)
        return True

    def get(self, key: str):
        return self._strings.get(key)

    def incr(self, key: str) -> int:
        new = int(self._strings.get(key, b"0")) + 1
        self._strings[key] = _b(new)
        return new

    # -- hashes -----------------------------------------------------------
    def hset(self, key: str, field: Any = None, value: Any = None, mapping: Any = None) -> int:
        h = self._hashes.setdefault(key, {})
        added = 0
        items = dict(mapping or {})
        if field is not None:
            items[field] = value
        for f, v in items.items():
            if _b(f) not in h:
                added += 1
            h[_b(f)] = _b(v)
        return added

    def hget(self, key: str, field: str):
        return self._hashes.get(key, {}).get(_b(field))

    def hgetall(self, key: str) -> Dict[bytes, bytes]:
        return dict(self._hashes.get(key, {}))

    def hincrby(self, key: str, field: str, amount: int = 1) -> int:
        h = self._hashes.setdefault(key, {})
        new = int(h.get(_b(field), b"0")) + amount
        h[_b(field)] = _b(new)
        return new

    # -- lists ------------------------------------------------------------
    def rpush(self, key: str, *values: Any) -> int:
        lst = self._lists.setdefault(key, [])
        lst.extend(_b(v) for v in values)
        return len(lst)

    def lrange(self, key: str, start: int, end: int) -> list:
        lst = self._lists.get(key, [])
        end = len(lst) if end == -1 else end + 1
        return lst[start:end]

    def llen(self, key: str) -> int:
        return len(self._lists.get(key, []))

    def lindex(self, key: str, index: int):
        lst = self._lists.get(key, [])
        try:
            return lst[index]
        except IndexError:
            return None

    def lset(self, key: str, index: int, value: Any) -> bool:
        self._lists[key][index] = _b(value)
        return True

    # -- keys -------------------------------------------------------------
    def exists(self, *keys: str) -> int:
        return sum(1 for k in keys if k in self._all_keys())

    def delete(self, *keys: str) -> int:
        removed = 0
        for k in keys:
            for store in (self._strings, self._hashes, self._lists):
                if k in store:
                    del store[k]
                    removed += 1
            self._ttls.pop(k, None)
        return removed

    def expire(self, key: str, ttl: int) -> bool:
        if key not in self._all_keys():
            return False
        self._ttls[key] = int(ttl)
        return True

    def ttl(self, key: str) -> int:
        if key not in self._all_keys():
            return -2
        return self._ttls.get(key, -1)

    def scan_iter(self, match: str = "*", count: int = 100):
        for key in list(self._all_keys()):
            if fnmatch.fnmatch(key, match):
                yield key.encode()

    def pipeline(self) -> _StubPipeline:
        return _StubPipeline(self)


@pytest.fixture()
def fake_redis(monkeypatch):
    client = _StubRedis()
    monkeypatch.setattr(cont, "_client", lambda: client)
    monkeypatch.setattr(cont, "_scan_client", lambda: client)
    return client


class _ContData(BaseCommandData):
    value: str = Field(default="x", description="unused")


@distributed_command(resumable=True)
def _resumable_command(data: _ContData, motet: MotetContext) -> Dict[str, Any]:
    return {"ok": True}


@distributed_command()
def _plain_command(data: _ContData, motet: MotetContext) -> Dict[str, Any]:
    return {"ok": True}


@distributed_command(resumable=True)
def _suspending_command(data: _ContData, motet: MotetContext) -> Dict[str, Any]:
    raise CommandSuspended()


def _success_payload(command_type: str = "test.child", data: Any = None) -> Dict[str, Any]:
    return {
        "status": "success",
        "data": data if data is not None else {"answer": 42},
        "error": None,
        "metadata": {
            "command_id": "child-1",
            "command_type": command_type,
            "execution_time_ms": 1.0,
        },
        "warnings": [],
    }


# ---------------------------------------------------------------------------
# Flag and envelope
# ---------------------------------------------------------------------------


def test_resumable_flag_on_instance() -> None:
    cmd = _resumable_command(task_id="t1", data=_ContData())
    assert cmd._get_resumable() is True
    assert cmd.distributed_context.resumable is True

    plain = _plain_command(task_id="t1", data=_ContData())
    assert plain._get_resumable() is False
    assert plain.distributed_context.resumable is False


def test_resume_fields_roundtrip_envelope() -> None:
    cmd = _resumable_command(task_id="t1", data=_ContData())
    cmd.distributed_context.resume_epoch = 2
    cmd.distributed_context.continuation_parent_id = "parent-123"
    with patch.object(cmd, "_should_use_redis_storage", return_value=False):
        transport = cmd.serialize_for_transport()

    envelope = json.loads(transport)["envelope"]
    assert envelope["resumable"] is True
    assert envelope["resume_epoch"] == 2
    assert envelope["continuation_parent_id"] == "parent-123"

    from motet.core.commands.distributed import DistributedCommand

    restored = DistributedCommand.deserialize_from_transport(transport)
    assert restored.distributed_context.resumable is True
    assert restored.distributed_context.resume_epoch == 2
    assert restored.distributed_context.continuation_parent_id == "parent-123"


# ---------------------------------------------------------------------------
# Journal
# ---------------------------------------------------------------------------


def test_journal_flush_load_replay(fake_redis) -> None:
    journal = ContinuationJournal("cmd-1", [])
    idx = journal.next_index()
    journal.record_completed(idx, "do", "test.child", _success_payload())
    journal.flush()

    reloaded = ContinuationJournal.load("cmd-1")
    idx2 = reloaded.next_index()
    hit = reloaded.lookup(idx2, "do", "test.child")
    assert hit is not None
    assert hit["payload"]["data"] == {"answer": 42}
    # Next call is beyond the recording — live.
    assert reloaded.lookup(reloaded.next_index(), "do", "test.child") is None


def test_journal_mismatch_fails_closed(fake_redis) -> None:
    journal = ContinuationJournal("cmd-2", [])
    journal.record_completed(journal.next_index(), "do", "test.alpha", _success_payload())
    journal.flush()

    reloaded = ContinuationJournal.load("cmd-2")
    with pytest.raises(JournalMismatchError, match="call #0"):
        reloaded.lookup(reloaded.next_index(), "do", "test.beta")


def test_journal_flush_is_incremental(fake_redis) -> None:
    journal = ContinuationJournal("cmd-3", [])
    journal.record_completed(journal.next_index(), "do", "test.child", _success_payload())
    journal.flush()
    journal.record_completed(journal.next_index(), "do", "test.child", _success_payload())
    journal.flush()
    assert fake_redis.llen(cont.journal_key("cmd-3")) == 2


def test_awaiting_entry_hydrates_do_from_child_outcome(fake_redis) -> None:
    journal = ContinuationJournal("cmd-4", [])
    journal.record_awaiting(journal.next_index(), "do", "test.child", ["child-1"])
    journal.flush()

    manager = MagicMock()
    manager.retrieve_command_wait_outcome.return_value = {
        "status": "completed",
        "result": _success_payload(),
    }
    reloaded = ContinuationJournal.load("cmd-4")
    with patch(
        "motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
        return_value=manager,
    ):
        hit = reloaded.lookup(reloaded.next_index(), "do", "test.child")

    assert hit is not None and hit["status"] == "completed"
    assert hit["payload"]["data"] == {"answer": 42}
    # Finalized in place in Redis (LSET).
    stored = json.loads(fake_redis.lindex(cont.journal_key("cmd-4"), 0))
    assert stored["status"] == "completed"


def test_awaiting_entry_hydrates_join_barrier(fake_redis) -> None:
    journal = ContinuationJournal("cmd-5", [])
    journal.record_awaiting(
        journal.next_index(), "join", "core.gather", ["child-1", "child-2"]
    )
    journal.flush()

    manager = MagicMock()
    manager.retrieve_command_wait_outcome.side_effect = [
        {"status": "completed", "result": _success_payload(data={"n": 1})},
        {"status": "error", "error": "boom"},
    ]
    reloaded = ContinuationJournal.load("cmd-5")
    with patch(
        "motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
        return_value=manager,
    ):
        hit = reloaded.lookup(reloaded.next_index(), "join", "core.gather")

    payload = hit["payload"]
    assert payload["status"] == "partial_success"
    assert payload["data"]["total_commands"] == 2
    assert payload["data"]["failed_commands"] == 1
    assert payload["data"]["results"][0]["data"] == {"n": 1}
    assert payload["data"]["results"][1]["status"] == "error"
    # Validates as a BaseCommandResponse (what join's unwrap expects).
    from motet.core.commands.response_models import BaseCommandResponse

    BaseCommandResponse.model_validate(payload)


def test_awaiting_entry_missing_child_outcome_fails_closed(fake_redis) -> None:
    journal = ContinuationJournal("cmd-6", [])
    journal.record_awaiting(journal.next_index(), "do", "test.child", ["child-x"])
    journal.flush()

    manager = MagicMock()
    manager.retrieve_command_wait_outcome.return_value = None
    reloaded = ContinuationJournal.load("cmd-6")
    with patch(
        "motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
        return_value=manager,
    ):
        with pytest.raises(RuntimeError, match="outcome missing"):
            reloaded.lookup(reloaded.next_index(), "do", "test.child")


# ---------------------------------------------------------------------------
# Continuation node: barrier, finalize, claim
# ---------------------------------------------------------------------------


def test_barrier_decrement_and_claim(fake_redis) -> None:
    cont.create_provisional_node(
        "parent-1", barrier=2, child_command_ids=["c1", "c2"],
        tenant_id=None, motet_id="m", cancel_scopes=[],
    )
    must_enqueue = cont.finalize_suspension(
        "parent-1", transport_json='{"envelope": {}}', waiter_id="waiter-abc",
        resume_epoch=0,
    )
    assert must_enqueue is False  # two children still pending

    assert cont.on_child_complete("parent-1", "c1") is None  # barrier 2 -> 1
    job = cont.on_child_complete("parent-1", "c2")            # barrier 1 -> 0
    assert job is not None
    assert job["waiter_id"] == "waiter-abc"
    assert job["resume_epoch"] == 1  # node epoch 0 -> resume slice epoch 1


def test_fast_child_race_hands_enqueue_to_finalize(fake_redis) -> None:
    cont.create_provisional_node(
        "parent-2", barrier=1, child_command_ids=["c1"],
        tenant_id=None, motet_id="m", cancel_scopes=[],
    )
    # Child completes before the suspending slice finalized the node.
    assert cont.on_child_complete("parent-2", "c1") is None
    node = cont.load_node("parent-2")
    assert node["ready"] == "1"

    must_enqueue = cont.finalize_suspension(
        "parent-2", transport_json='{"envelope": {}}', waiter_id="w",
        resume_epoch=0,
    )
    assert must_enqueue is True


def test_resume_claim_is_exactly_once(fake_redis) -> None:
    cont.create_provisional_node(
        "parent-3", barrier=1, child_command_ids=["c1"],
        tenant_id=None, motet_id="m", cancel_scopes=[],
    )
    cont.finalize_suspension(
        "parent-3", transport_json='{"envelope": {}}', waiter_id="w",
        resume_epoch=0,
    )
    node = cont.load_node("parent-3")
    assert cont.claim_resume("parent-3", node) is not None
    assert cont.claim_resume("parent-3", node) is None  # second claim loses


def test_claim_drops_cancelled_command(fake_redis) -> None:
    cont.create_provisional_node(
        "parent-4", barrier=1, child_command_ids=["c1"],
        tenant_id=None, motet_id="m", cancel_scopes=["task-1"],
    )
    cont.finalize_suspension(
        "parent-4", transport_json='{"envelope": {}}', waiter_id="w",
        resume_epoch=0,
    )
    node = cont.load_node("parent-4")
    with patch("motet.core.distributed.task_control.is_cancelled", return_value=True):
        assert cont.claim_resume("parent-4", node) is None
    assert cont.load_node("parent-4")["status"] == "cancelled"


def test_missing_node_logs_and_returns_none(fake_redis) -> None:
    assert cont.on_child_complete("no-such-parent", "c1") is None


# ---------------------------------------------------------------------------
# Decorator suspend handling
# ---------------------------------------------------------------------------


def test_decorator_returns_suspended_envelope(fake_redis, monkeypatch) -> None:
    cmd = _suspending_command(task_id="t1", data=_ContData())
    # Zero pending children → the slice owns the resume enqueue; stub it so
    # the unit test does not route to whatever workers the local Redis lists.
    monkeypatch.setattr(cont, "enqueue_resume_slice", lambda job: None)
    with patch.object(cmd, "_should_use_redis_storage", return_value=False):
        result = cmd._do_execute({"worker_id": "w1"})

    assert result["status"] == "suspended"
    assert result["command_id"] == cmd.command_id
    assert result["resume_epoch"] == 0
    # Node finalized with the resume transport (tenant-prefixed key).
    tenant = cmd.distributed_context.tenant_id
    node = cont.load_node(cmd.command_id, tenant)
    assert node is not None
    assert node["status"] == "suspended"
    assert json.loads(node["transport"])["envelope"]["command_id"] == cmd.command_id


def test_decorator_clears_journal_on_completion(fake_redis) -> None:
    cmd = _resumable_command(task_id="t1", data=_ContData())
    tenant = cmd.distributed_context.tenant_id
    fake_redis.rpush(cont.journal_key(cmd.command_id, tenant), json.dumps({"index": 0}))
    result = cmd._do_execute({"worker_id": "w1"})
    assert result["status"] == "success"
    assert fake_redis.exists(cont.journal_key(cmd.command_id, tenant)) == 0


# ---------------------------------------------------------------------------
# Composition replay (journal hit path — no transport, no invoker)
# ---------------------------------------------------------------------------


def _motet_with_journal(entries) -> MotetContext:
    cmd = _resumable_command(task_id="t1", data=_ContData())
    motet = MotetContext(command_instance=cmd)
    motet._continuation_journal = ContinuationJournal(cmd.command_id, entries)
    return motet


def test_do_replays_journaled_success_without_transport() -> None:
    ctype = _plain_command.__command_type__
    entries = [{
        "index": 0, "helper": "do", "command_type": ctype,
        "status": "completed", "payload": _success_payload(ctype),
    }]
    motet = _motet_with_journal(entries)
    result = motet.do(_plain_command, data=_ContData())
    assert result == {"answer": 42}


def test_do_replays_journaled_error_at_call_site() -> None:
    from motet.core.commands.response_models import CommandExecutionError

    ctype = _plain_command.__command_type__
    entries = [{
        "index": 0, "helper": "do", "command_type": ctype,
        "status": "completed",
        "payload": {
            "status": "error",
            "data": None,
            "error": {
                "type": "RuntimeError", "message": "child exploded",
                "details": {}, "recoverable": False,
            },
            "metadata": {
                "command_id": "child-9", "command_type": ctype,
                "execution_time_ms": 1.0,
            },
            "warnings": [],
        },
    }]
    motet = _motet_with_journal(entries)
    with pytest.raises(CommandExecutionError, match="child exploded"):
        motet.do(_plain_command, data=_ContData())


def test_do_replay_mismatch_fails_closed() -> None:
    entries = [{
        "index": 0, "helper": "do", "command_type": "some.other_command",
        "status": "completed", "payload": _success_payload(),
    }]
    motet = _motet_with_journal(entries)
    with pytest.raises(JournalMismatchError):
        motet.do(_plain_command, data=_ContData())


def test_suspend_outside_resumable_raises() -> None:
    cmd = _plain_command(task_id="t1", data=_ContData())
    motet = MotetContext(command_instance=cmd)
    with pytest.raises(ValueError, match="resumable=True"):
        motet.do(_plain_command, data=_ContData(), suspend=True)


def test_maybe_replays_journaled_error_as_tuple() -> None:
    ctype = _plain_command.__command_type__
    entries = [{
        "index": 0, "helper": "do", "command_type": ctype,
        "status": "completed",
        "payload": {
            "status": "error",
            "data": None,
            "error": {
                "type": "RuntimeError", "message": "child exploded",
                "details": {}, "recoverable": False,
            },
            "metadata": {
                "command_id": "child-9", "command_type": ctype,
                "execution_time_ms": 1.0,
            },
            "warnings": [],
        },
    }]
    motet = _motet_with_journal(entries)
    value, error = motet.maybe(_plain_command, data=_ContData())
    assert value is None
    assert error is not None
    assert error["type"] == "RuntimeError"
    assert error["message"] == "child exploded"


def test_dispatch_replays_journaled_ids_without_refire() -> None:
    entries = [{
        "index": 0, "helper": "dispatch", "command_type": "core.dispatch",
        "status": "completed", "payload": {"dispatched": ["id-1", "id-2"]},
    }]
    motet = _motet_with_journal(entries)
    # No invoker patched: a live dispatch would blow up. Replay must not.
    ids = motet.dispatch([(_plain_command, _ContData())])
    assert ids == ["id-1", "id-2"]


# ---------------------------------------------------------------------------
# Tenant-prefixed keys
# ---------------------------------------------------------------------------


def test_keys_are_tenant_prefixed() -> None:
    assert cont.node_key("c-1") == "cmd:continuation:c-1"
    assert cont.node_key("c-1", "acme") == "acme:cmd:continuation:c-1"
    assert cont.journal_key("c-1", "acme") == "acme:cmd:journal:c-1"


def test_node_roundtrip_under_tenant_prefix(fake_redis) -> None:
    cont.create_provisional_node(
        "parent-t", barrier=1, child_command_ids=["c1"],
        tenant_id="acme", motet_id="m", cancel_scopes=[],
    )
    assert fake_redis.exists("acme:cmd:continuation:parent-t") == 1
    assert cont.load_node("parent-t") is None  # bare key not written
    node = cont.load_node("parent-t", "acme")
    assert node is not None and node["tenant_id"] == "acme"

    cont.finalize_suspension(
        "parent-t", transport_json='{"envelope": {}}', waiter_id="w",
        resume_epoch=0, tenant_id="acme",
    )
    job = cont.on_child_complete("parent-t", "c1", tenant_id="acme")
    assert job is not None
    assert job["tenant_id"] == "acme"


def test_journal_flush_under_tenant_prefix(fake_redis) -> None:
    journal = ContinuationJournal("cmd-t", [], tenant_id="acme")
    journal.record_completed(journal.next_index(), "do", "test.child", _success_payload())
    journal.flush()
    assert fake_redis.llen("acme:cmd:journal:cmd-t") == 1
    reloaded = ContinuationJournal.load("cmd-t", tenant_id="acme")
    assert reloaded.lookup(reloaded.next_index(), "do", "test.child") is not None


# ---------------------------------------------------------------------------
# Epoch guard (stale resume slices drop)
# ---------------------------------------------------------------------------


def _suspended_node(fake_redis, command_id: str, *, epoch: int = 1,
                    status: str = "resuming", tenant_id=None) -> None:
    cont.create_provisional_node(
        command_id, barrier=0, child_command_ids=[],
        tenant_id=tenant_id, motet_id=None, cancel_scopes=[],
    )
    fake_redis.hset(cont.node_key(command_id, tenant_id), mapping={
        "status": status, "resume_epoch": epoch,
        "transport": '{"envelope": {}}', "waiter_id": "w",
    })


def test_epoch_guard_allows_current_epoch(fake_redis) -> None:
    _suspended_node(fake_redis, "guard-1", epoch=2, status="resuming")
    assert cont.claim_resume_slice_start("guard-1", 2) is True
    assert cont.load_node("guard-1")["status"] == "executing"


def test_epoch_guard_drops_stale_epoch(fake_redis) -> None:
    _suspended_node(fake_redis, "guard-2", epoch=3, status="resuming")
    assert cont.claim_resume_slice_start("guard-2", 2) is False
    # Node untouched — the current epoch's slice still owns it.
    assert cont.load_node("guard-2")["status"] == "resuming"


def test_epoch_guard_drops_when_node_missing(fake_redis) -> None:
    assert cont.claim_resume_slice_start("guard-gone", 1) is False


def test_decorator_drops_stale_resume_slice(fake_redis) -> None:
    cmd = _resumable_command(task_id="t1", data=_ContData())
    cmd.distributed_context.resume_epoch = 1
    # Node says epoch 2 owns the resume — this slice is a stale duplicate.
    _suspended_node(fake_redis, cmd.command_id, epoch=2, status="resuming",
                    tenant_id=cmd.distributed_context.tenant_id)
    result = cmd._do_execute({"worker_id": "w1"})
    assert result["status"] == "suspended"
    assert result.get("stale") is True


# ---------------------------------------------------------------------------
# Child outcome TTL extension
# ---------------------------------------------------------------------------


def test_child_outcome_ttl_extended_on_barrier_decrement(fake_redis) -> None:
    cont.create_provisional_node(
        "parent-ttl", barrier=2, child_command_ids=["c1", "c2"],
        tenant_id=None, motet_id=None, cancel_scopes=[],
        deadline_at=__import__("time").time() + 10 * 3600,
    )
    fake_redis.set("cmd:outcome:c1", "{}", ex=60)  # short-lived envelope
    cont.on_child_complete("parent-ttl", "c1")
    assert fake_redis.ttl("cmd:outcome:c1") > 60


# ---------------------------------------------------------------------------
# Sweeper
# ---------------------------------------------------------------------------


def test_sweeper_fails_expired_node_closed(fake_redis) -> None:
    import time as _t

    cont.create_provisional_node(
        "exp-1", barrier=1, child_command_ids=["c1"],
        tenant_id="acme", motet_id="m", cancel_scopes=[],
        command_type="test.parent", deadline_at=_t.time() - 5,
    )
    cont.finalize_suspension(
        "exp-1", transport_json='{"envelope": {}}', waiter_id="waiter-exp",
        resume_epoch=0, tenant_id="acme",
    )
    fake_redis.rpush("acme:cmd:journal:exp-1", "{}")

    manager = MagicMock()
    with patch(
        "motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
        return_value=manager,
    ), patch(
        "motet.core.distributed.task_control.signal_command_result"
    ) as signal:
        stats = cont.sweep_continuations()

    assert stats["expired"] == 1
    envelope = manager.store_command_wait_outcome.call_args.kwargs["envelope"]
    assert envelope["status"] == "error"
    assert envelope["command_type"] == "test.parent"
    signal.assert_called_once_with("waiter-exp")
    assert fake_redis.exists("acme:cmd:continuation:exp-1") == 0
    assert fake_redis.exists("acme:cmd:journal:exp-1") == 0


def test_sweeper_reenqueues_stalled_resume_on_dead_worker(fake_redis, monkeypatch) -> None:
    import time as _t

    _suspended_node(fake_redis, "stall-1", epoch=1, status="resuming")
    fake_redis.hset(cont.node_key("stall-1"), mapping={
        "resume_enqueued_at": _t.time() - 600,
        "resume_worker_id": "dead-worker",
        "deadline_at": _t.time() + 3600,
    })

    monkeypatch.setattr(cont, "_worker_heartbeat_fresh", lambda wid: False)
    enqueued = []
    monkeypatch.setattr(cont, "enqueue_resume_slice",
                        lambda job: enqueued.append(job) or "waiter")

    stats = cont.sweep_continuations()
    assert stats["reenqueued"] == 1
    assert enqueued[0]["command_id"] == "stall-1"
    assert enqueued[0]["resume_epoch"] == 2  # epoch bump drops the zombie


def test_sweeper_leaves_fresh_resume_alone(fake_redis, monkeypatch) -> None:
    import time as _t

    _suspended_node(fake_redis, "fresh-1", epoch=1, status="resuming")
    fake_redis.hset(cont.node_key("fresh-1"), mapping={
        "resume_enqueued_at": _t.time() - 5,
        "resume_worker_id": "live-worker",
        "deadline_at": _t.time() + 3600,
    })
    monkeypatch.setattr(cont, "enqueue_resume_slice",
                        lambda job: pytest.fail("must not re-enqueue"))
    stats = cont.sweep_continuations()
    assert stats["reenqueued"] == 0


def test_sweeper_recovers_lost_enqueue_handoff(fake_redis, monkeypatch) -> None:
    import time as _t

    # Suspended, barrier already zero, suspended long ago: the child that
    # hit zero died before enqueueing the resume.
    _suspended_node(fake_redis, "lost-1", epoch=0, status="suspended")
    fake_redis.hset(cont.node_key("lost-1"), mapping={
        "barrier": 0,
        "suspended_at": _t.time() - 600,
        "deadline_at": _t.time() + 3600,
    })
    enqueued = []
    monkeypatch.setattr(cont, "enqueue_resume_slice",
                        lambda job: enqueued.append(job) or "waiter")
    stats = cont.sweep_continuations()
    assert stats["reenqueued"] == 1
    assert enqueued[0]["resume_epoch"] == 1


def test_sweeper_cleans_cancelled_nodes(fake_redis) -> None:
    _suspended_node(fake_redis, "canc-1", epoch=1, status="cancelled")
    fake_redis.rpush(cont.journal_key("canc-1"), "{}")
    stats = cont.sweep_continuations()
    assert stats["cleaned"] == 1
    assert fake_redis.exists(cont.node_key("canc-1")) == 0
    assert fake_redis.exists(cont.journal_key("canc-1")) == 0


def test_sweeper_ignores_claim_keys(fake_redis) -> None:
    fake_redis.set("cmd:continuation:x:resume:0", "1")
    stats = cont.sweep_continuations()
    assert stats["scanned"] == 0


def test_enqueue_marks_node_resuming_before_queue(fake_redis, monkeypatch) -> None:
    """A waiting worker must not see the prior epoch's suspended node."""
    _suspended_node(fake_redis, "ord-1", epoch=0, status="suspended")
    node = cont.load_node("ord-1")
    job = cont.claim_resume("ord-1", node)
    assert job is not None

    seen_at_enqueue: dict = {}

    def _enqueue(*_a, **_k):
        seen_at_enqueue.update(cont.load_node("ord-1") or {})
        return None

    monkeypatch.setattr(cont, "_select_resume_queue", lambda *a: ("worker.q", "w1"))
    monkeypatch.setattr(
        "motet.core.workers.taskiq_app.enqueue_process_command",
        _enqueue,
    )
    assert cont.enqueue_resume_slice(job) == "w"
    assert seen_at_enqueue.get("status") == "resuming"
    assert int(seen_at_enqueue.get("resume_epoch")) == 1


def test_failed_enqueue_releases_claim_for_retry(fake_redis, monkeypatch) -> None:
    _suspended_node(fake_redis, "retry-1", epoch=0, status="suspended")
    node = cont.load_node("retry-1")
    job = cont.claim_resume("retry-1", node)
    assert job is not None

    # Enqueue fails (no worker): claim must be released so a later sweep
    # can claim epoch 0 again instead of stranding the command.
    monkeypatch.setattr(cont, "_select_resume_queue", lambda *a: (None, None))
    assert cont.enqueue_resume_slice(job) is None
    assert fake_redis.exists("cmd:continuation:retry-1:resume:0") == 0
    assert cont.claim_resume("retry-1", cont.load_node("retry-1")) is not None


# ---------------------------------------------------------------------------
# Replay awareness (motet.replaying) and emit gating — ADR-0150 phase 5
# ---------------------------------------------------------------------------


def test_journal_replaying_tracks_loaded_prefix() -> None:
    ctype = _plain_command.__command_type__
    entries = [{
        "index": 0, "helper": "do", "command_type": ctype,
        "status": "completed", "payload": _success_payload(ctype),
    }]
    journal = ContinuationJournal("cmd-r", entries)
    assert journal.replaying is True
    journal.next_index()
    assert journal.replaying is False
    # Entries recorded live after the prefix do not re-enter replay.
    journal.record_completed(1, "do", ctype, _success_payload(ctype))
    assert journal.replaying is False


def test_context_replaying_property_flips_during_replay() -> None:
    ctype = _plain_command.__command_type__
    entries = [{
        "index": 0, "helper": "do", "command_type": ctype,
        "status": "completed", "payload": _success_payload(ctype),
    }]
    motet = _motet_with_journal(entries)
    assert motet.replaying is True
    motet.do(_plain_command, data=_ContData())
    assert motet.replaying is False

    # Non-resumable context: always False.
    plain = MotetContext(command_instance=_plain_command(task_id="t1", data=_ContData()))
    assert plain.replaying is False


def test_publish_event_skipped_during_replay(monkeypatch) -> None:
    from unittest.mock import MagicMock

    ctype = _plain_command.__command_type__
    entries = [{
        "index": 0, "helper": "do", "command_type": ctype,
        "status": "completed", "payload": _success_payload(ctype),
    }]
    motet = _motet_with_journal(entries)
    bus = MagicMock()
    monkeypatch.setattr(type(motet), "event_bus", property(lambda self: bus))

    motet.publish_event({"kind": "x"})  # replaying — must be dropped
    assert bus.publish.call_count == 0

    motet.do(_plain_command, data=_ContData())  # consume the prefix
    motet.publish_event({"kind": "x"})  # live — must publish
    assert bus.publish.call_count == 1


def test_stream_event_skipped_during_replay(monkeypatch) -> None:
    from unittest.mock import MagicMock

    ctype = _plain_command.__command_type__
    entries = [{
        "index": 0, "helper": "do", "command_type": ctype,
        "status": "completed", "payload": _success_payload(ctype),
    }]
    motet = _motet_with_journal(entries)
    motet.redis = MagicMock()
    raw = MagicMock()
    monkeypatch.setattr(type(motet), "_stream_event_raw", raw)

    motet.stream_event("turn", state="PREPARING")  # replaying — dropped
    assert raw.call_count == 0

    motet.do(_plain_command, data=_ContData())
    motet.stream_event("turn", state="PREPARING")  # live — emitted
    assert raw.call_count == 1


def test_command_suspended_punches_through_except_exception() -> None:
    """The agentic loop wraps its model call in ``except Exception``; a
    suspension must reach the decorator, not the loop's error handling."""
    with pytest.raises(cont.CommandSuspended):
        try:
            raise cont.CommandSuspended()
        except Exception:  # noqa: BLE001 — the point of the test
            pytest.fail("except Exception must not catch CommandSuspended")


# ---------------------------------------------------------------------------
# Turn suspend policy + replay-safe transcript sequence — ADR-0150 phase 5
# ---------------------------------------------------------------------------


def test_suspend_policy_requires_flag_and_journal(monkeypatch) -> None:
    from motet.core.reasoning.react.suspend_policy import (
        suspend_turn_waits,
        turn_suspend_waits_enabled,
    )

    class _Ctx:
        pass

    ctx = _Ctx()
    monkeypatch.delenv("MOTET_TURN_SUSPEND_WAITS", raising=False)
    assert turn_suspend_waits_enabled() is False
    assert suspend_turn_waits(ctx) is False

    monkeypatch.setenv("MOTET_TURN_SUSPEND_WAITS", "1")
    assert turn_suspend_waits_enabled() is True
    assert suspend_turn_waits(ctx) is False  # no journal — not resumable

    ctx._continuation_journal = ContinuationJournal("cmd-p", [])
    assert suspend_turn_waits(ctx) is True

    monkeypatch.setenv("MOTET_TURN_SUSPEND_WAITS", "off")
    assert suspend_turn_waits(ctx) is False


def test_transcript_sequence_once_is_replay_stable() -> None:
    from motet.core.conversations.transcript_storage import (
        allocate_transcript_sequence,
        allocate_transcript_sequence_once,
    )

    r = _StubRedis()
    first = allocate_transcript_sequence_once(
        "conv-1", r, owner_id="cmd-turn-1", tenant_id=None
    )
    # A journal re-entry re-runs the allocation with the same owner.
    again = allocate_transcript_sequence_once(
        "conv-1", r, owner_id="cmd-turn-1", tenant_id=None
    )
    assert again == first

    # A different owner (another turn) still advances the counter.
    other = allocate_transcript_sequence_once(
        "conv-1", r, owner_id="cmd-turn-2", tenant_id=None
    )
    assert other == first + 1

    # The raw allocator keeps its semantics.
    assert allocate_transcript_sequence("conv-1", r) == other + 1


def test_suspend_enqueue_children_one_batch() -> None:
    from types import SimpleNamespace

    from motet.core.commands.context.composition import MotetCompositionMixin

    parent = MotetCompositionMixin()
    parent.command_id = "parent-1"
    parent.tenant_id = "t"
    parent.motet_id = "m"
    parent.cancel_scopes = []
    parent._command = SimpleNamespace(
        distributed_context=SimpleNamespace(timeout_seconds=30),
        get_command_type=lambda: "core.join",
    )

    def _make_child(cid: str) -> SimpleNamespace:
        return SimpleNamespace(
            command_id=cid,
            distributed_context=SimpleNamespace(
                continuation_parent_id=None,
                target_worker_id=None,
            ),
            get_command_type=lambda: "core.child",
            serialize_for_transport=lambda: f"payload-{cid}",
        )

    children = [_make_child("c1"), _make_child("c2")]
    decision = SimpleNamespace(selected_worker={"worker_id": "w1"}, error=None)
    invoker = SimpleNamespace(
        _initialized=True,
        command_executor=SimpleNamespace(
            worker_router=SimpleNamespace(route_command=MagicMock(return_value=decision))
        ),
    )

    with (
        patch.object(cont, "create_provisional_node") as node,
        patch(
            "motet.core.workers.invoker_context.get_distributed_invoker",
            return_value=invoker,
        ),
        patch("motet.core.workers.taskiq_app.enqueue_process_commands") as batch,
    ):
        ids = parent._suspend_enqueue_children("join", children)

    assert ids == ["c1", "c2"]
    node.assert_called_once()
    batch.assert_called_once()
    jobs = batch.call_args[0][0]
    assert [job["queue_name"] for job in jobs] == ["worker.w1", "worker.w1"]
    assert [job["command_data"] for job in jobs] == ["payload-c1", "payload-c2"]
    assert all(job["task_id"] for job in jobs)
