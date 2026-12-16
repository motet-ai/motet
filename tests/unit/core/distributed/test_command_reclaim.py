"""
Motet - Command Reclaim Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    No command waits on a worker that will never read it
    (motet.core.distributed.command_reclaim): a caller learns its worker
    left routing (no row, terminating, stopped, unhealthy, or a seat the
    host no longer runs) and pulls its undelivered command back; the
    platform fails what a dead seat was delivered and, when it retires the
    seat, whatever is still on its stream; a hibernating seat fails what its
    drain gave up on. Acknowledged entries (finished commands) are never
    failed.

Dependencies:
    - pytest: test runner
    - a stream stand-in answering XINFO GROUPS / XPENDING / XRANGE / XACK as Valkey does

Usage:
    pytest tests/unit/core/distributed/test_command_reclaim.py -q

Notes:
    - The Lua script itself runs against real Valkey in
      tests/integration/test_command_reclaim.py.
    - The failed-outcome writer is recorded, not run.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from motet.core.distributed import command_reclaim as cr
from motet.core.distributed.worker_readiness import WorkerState


def _msg(waiter: str) -> Dict[bytes, bytes]:
    envelope = {"envelope": {"command_id": f"c-{waiter}", "command_type": "x", "tenant_id": "acme"}}
    return {b"data": json.dumps({"task_id": waiter, "args": [json.dumps(envelope)]}).encode()}


class _Stream:
    """One worker stream with the ``motet`` group: entries, delivered (pending) and acknowledged ids."""

    def __init__(self, waiters: List[str], *, delivered: int = 0, acked: int = 0, group: bool = True) -> None:
        self.entries = [(f"{i + 1}-0", _msg(w)) for i, w in enumerate(waiters)]
        self.group = group
        self.last = f"{delivered}-0" if delivered else "0-0"
        self.pending = {f"{i + 1}-0" for i in range(acked, delivered)}
        self.acks: List[str] = []
        self.deleted = False

    def exists(self, key: str) -> int:
        return 1 if self.entries and not self.deleted else 0

    def xinfo_groups(self, key: str) -> List[Dict[str, Any]]:
        return [{"name": b"motet", "last-delivered-id": self.last.encode()}] if self.group else []

    def xpending_range(self, key, group, min, max, count, consumername=None):
        return [{"message_id": i.encode(), "consumer": b"c"} for i in sorted(self.pending)]

    def xrange(self, key, min="-", max="+", count=None):
        if min == max:
            return [e for e in self.entries if e[0] == min]
        return list(self.entries)

    def xack(self, key, group, *ids):
        self.acks.extend(ids)
        self.pending -= set(ids)

    def delete(self, key):
        self.deleted = True


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> List[tuple]:
    out: List[tuple] = []
    monkeypatch.setattr("motet.core.workers.command_tasks._persist_missing_wait_outcome",
                        lambda identity, waiter_id, state=None, error=None: out.append((identity["command_id"], waiter_id, error)))
    return out


def test_the_platform_fails_what_a_dead_seat_was_delivered_and_acknowledges_it(written) -> None:
    stream = _Stream(["done", "running", "queued"], delivered=2, acked=1)
    assert cr.fail_delivered_commands("core_s1", redis_client=stream) == ["c-running"]
    assert stream.acks == ["2-0"]
    assert written == [("c-running", "running", "worker core_s1 was lost before the command finished")]


def test_retiring_a_seat_fails_what_is_left_and_never_a_finished_command(written) -> None:
    stream = _Stream(["done", "running", "queued"], delivered=2, acked=1)
    out = cr.fail_worker_commands("core_s1", redis_client=stream)
    assert out == {"failed": ["c-running", "c-queued"]} and stream.deleted
    # A stream no group ever read: every entry is open.
    written.clear()
    assert cr.fail_worker_commands("core_s2", redis_client=_Stream(["a", "b"], group=False)) == {"failed": ["c-a", "c-b"]}


def test_retiring_a_seat_with_no_stream_fails_nothing_and_does_not_raise() -> None:
    """A workspace seat takes no commands: it has no worker stream, and XINFO refuses a missing key."""

    class _NoStream:
        def xrange(self, key, **kw):
            return []

        def xinfo_groups(self, key):
            raise AssertionError("XINFO on a missing key (Valkey: 'no such key')")

        def delete(self, key):
            raise AssertionError("nothing to delete")

    assert cr.fail_worker_commands("workspace_1", redis_client=_NoStream()) == {"failed": []}


def test_a_hibernating_seat_fails_only_its_own_consumers_leftovers(written) -> None:
    stream = _Stream(["late"], delivered=1)
    seen: Dict[str, Any] = {}
    real = stream.xpending_range
    stream.xpending_range = lambda *a, **k: seen.update(k) or real(*a, **k)
    failed = cr.fail_delivered_commands("core_s1", consumer_name="seat-consumer", redis_client=stream,
                                        reason=cr.HIBERNATED_ERROR)
    assert failed == ["c-late"] and seen["consumername"] == "seat-consumer"
    assert "hibernated" in written[0][2]


def test_reclaim_sends_the_script_the_stream_group_and_waiter() -> None:
    calls: List[tuple] = []
    client = SimpleNamespace(eval=lambda script, n, *args: calls.append((script, n, args)) or 1)
    assert cr.reclaim_undelivered("core_s1", "waiter-1", client) is True
    assert calls == [(cr.RECLAIM_UNDELIVERED_SCRIPT, 1, ("worker.core_s1", "motet", "waiter-1"))]
    down = SimpleNamespace(eval=lambda *a: (_ for _ in ()).throw(ConnectionError("down")))
    assert cr.reclaim_undelivered("core_s1", "waiter-1", down) is False


def test_a_pull_back_from_the_platform_worker_tries_its_wake_lane_too(monkeypatch) -> None:
    tried: List[str] = []
    client = SimpleNamespace(eval=lambda script, n, key, *args: tried.append(key) or (1 if key.endswith(":wake") else 0))
    assert cr.reclaim_undelivered("platform", "waiter-1", client) is True
    assert tried == ["worker.platform", "worker.platform:wake"]


def _info(state: WorkerState, backend: Optional[str] = None) -> Any:
    return SimpleNamespace(state=state, lifecycle_backend=backend)


@pytest.mark.parametrize("info,expected", [
    (None, True),
    (_info(WorkerState.TERMINATING), True),
    (_info(WorkerState.STOPPED), True),
    (_info(WorkerState.UNHEALTHY), True),
    (_info(WorkerState.READY), False),
    (_info(WorkerState.BUSY), False),
    (_info(WorkerState.STARTING), False),  # a waking seat has not left
])
def test_what_counts_as_a_worker_that_left_routing(monkeypatch, info, expected) -> None:
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service",
                        lambda: SimpleNamespace(get_worker_info=lambda wid: info))
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: False)
    assert cr.target_unroutable("core_s1") is expected


def test_a_fleet_process_counts_a_seat_the_host_no_longer_runs(monkeypatch) -> None:
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service",
                        lambda: SimpleNamespace(get_worker_info=lambda wid: _info(WorkerState.READY, "firecracker")))
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: True)
    monkeypatch.setattr("motet.core.distributed.tenant_roster.observed_running_ids_of", lambda rows: {"other"})
    assert cr.target_unroutable("core_s1") is True
    monkeypatch.setattr("motet.core.distributed.tenant_roster.observed_running_ids_of", lambda rows: {"core_s1"})
    assert cr.target_unroutable("core_s1") is False
