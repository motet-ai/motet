"""
Motet - Platform worker lanes (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-04

Description:
    The platform role's lanes: a wake command addressed to the role goes on
    the role's wake stream and nothing else does; a member reads the role's
    two streams beside its own; the gateway and the command reclaim treat
    the wake stream as the role's; the two lanes split the receiver's slots; a lane is read only
    while it has a free slot, entries beyond it wait in the lane's backlog,
    and ``LaneReceiver`` hands the slot back whatever the callback does; a
    member keeps what it runs claimed, and an entry reclaimed from a lost
    member runs again only when its command is ``rerun_safe``.

Dependencies:
    - motet.core.workers.platform_lanes
    - motet.core.valkey_gateway.rules: the dispatch rule for the wake stream
    - taskiq: InMemoryBroker for the receiver's construction

Usage:
    pytest tests/unit/workers/test_platform_lanes.py -q
"""

from __future__ import annotations

import asyncio
import json

import pytest

from motet.core.workers import platform_lanes as lanes

pytestmark = pytest.mark.unit

PLATFORM = "platform"  # the role's address
MEMBER = "platform_a"  # a platform member's own worker id


def _command(command_type: str) -> str:
    return json.dumps({"envelope": {"command_type": command_type, "command_id": "c1"}})


@pytest.fixture(autouse=True)
def _platform_id(monkeypatch):
    monkeypatch.delenv("MOTET_PLATFORM_WAKE_SLOTS", raising=False)


@pytest.mark.parametrize("command_type", sorted(lanes.WAKE_LANE_COMMANDS))
def test_a_wake_command_to_the_platform_takes_the_wake_lane(command_type: str) -> None:
    assert lanes.lane_queue(f"worker.{PLATFORM}", _command(command_type)) == f"worker.{PLATFORM}:wake"


def test_everything_else_keeps_its_queue() -> None:
    assert lanes.lane_queue(f"worker.{PLATFORM}", _command("core.release_tenant_seats")) == f"worker.{PLATFORM}"
    assert lanes.lane_queue(f"worker.{PLATFORM}", _command("core.publish_bundle")) == f"worker.{PLATFORM}"
    # A wake command for another worker (a seat) is not the platform's to lane.
    assert lanes.lane_queue("worker.core_1234abcd", _command("core.ensure_tenant_seat")) == "worker.core_1234abcd"
    assert lanes.lane_queue("command_processing", _command("core.ensure_tenant_seat")) == "command_processing"
    assert lanes.lane_queue(f"worker.{PLATFORM}", "not json") == f"worker.{PLATFORM}"


def test_only_the_platform_role_has_a_wake_stream() -> None:
    assert lanes.worker_streams(PLATFORM) == [f"worker.{PLATFORM}", f"worker.{PLATFORM}:wake"]
    assert lanes.role_streams() == [f"worker.{PLATFORM}", f"worker.{PLATFORM}:wake"]
    # A member is a worker like any other: its own stream only.
    assert lanes.worker_streams(MEMBER) == [f"worker.{MEMBER}"]
    assert lanes.lane_queue(f"worker.{MEMBER}", _command("core.ensure_tenant_seat")) == f"worker.{MEMBER}"
    assert lanes.worker_streams("core_1234abcd") == ["worker.core_1234abcd"]
    assert lanes.dispatch_target(f"{PLATFORM}:wake") == PLATFORM
    # Another worker's ":wake" is not a lane: it names no worker the rules know.
    assert lanes.dispatch_target("core_1234abcd:wake") == "core_1234abcd:wake"


def test_the_gateway_lets_a_seat_dispatch_to_the_platform_wake_lane_only() -> None:
    from motet.core.valkey_gateway.rules import Identity, RuleEngine

    asked = []

    def may_dispatch_to(tenant: str, worker: str) -> bool:
        asked.append(worker)
        return worker == PLATFORM

    engine = RuleEngine(script_allowlist=set(), may_dispatch_to=may_dispatch_to)
    seat = Identity(seat_id="core_1234abcd", tenant_id="acme", role="worker", source="lease")
    assert engine.key_decision(seat, f"worker.{PLATFORM}:wake", "write", "xadd").allowed
    assert not engine.key_decision(seat, "acme:worker.core_feedbeef:wake", "write", "xadd").allowed
    # An unprefixed stream is the platform's: only the role's, never asked about another worker.
    assert not engine.key_decision(seat, "worker.core_feedbeef:wake", "write", "xadd").allowed
    assert asked == [PLATFORM, "core_feedbeef:wake"]


def test_the_lanes_split_the_receivers_slots(monkeypatch) -> None:
    assert lanes.lane_budgets(192) == {"wake": 128, "control": 64}
    monkeypatch.setenv("MOTET_PLATFORM_WAKE_SLOTS", "8")
    assert lanes.lane_budgets(12) == {"wake": 8, "control": 4}
    with pytest.raises(RuntimeError, match="both the wake and the control lane"):
        lanes.lane_budgets(8)


def test_the_platform_refuses_to_start_without_its_lane_receiver() -> None:
    class _Broker:
        pass

    with pytest.raises(RuntimeError, match="LaneReceiver"):
        lanes.configure_platform_lanes(_Broker(), MEMBER, ["command_processing"])


def _msg(stream_lanes: lanes.StreamLanes, stream: str, entry: str) -> lanes.LaneMessage:
    return lanes.lane_message(b"{}", lambda: None, lane=stream_lanes.lane_of(stream), stream=stream, entry_id=entry)


def test_a_full_lane_is_not_read_and_its_overflow_waits_in_its_backlog() -> None:
    sl = lanes.StreamLanes(MEMBER, ["command_processing"], {"wake": 2, "control": 1})
    control, wake, own = f"worker.{PLATFORM}", f"worker.{PLATFORM}:wake", f"worker.{MEMBER}"
    # The role's two streams, the member's own stream (control) and the shared queue.
    assert sl.readable() == {control: 1, wake: 2, own: 1, "command_processing": 1}
    first = sl.admit(_msg(sl, control, "1-0"))
    assert first is not None and first.lane == "control"
    # The control lane is full: it is not read again, and an entry a multi-stream
    # read returned for it waits in the backlog.
    assert sl.readable() == {wake: 2}
    assert sl.admit(_msg(sl, "command_processing", "2-0")) is None
    assert len(sl.backlog) == 1
    # Wakes still run while control is full.
    assert sl.admit(_msg(sl, wake, "3-0")) is not None
    assert sl.admit(_msg(sl, wake, "4-0")) is not None
    assert sl.readable() == {} and sl.ready_from_backlog() is None
    # A finished control command lets the backlogged one start.
    sl.gate.give("control", control, "1-0")
    nxt = sl.ready_from_backlog()
    assert nxt is not None and nxt.entry_id == "2-0" and sl.gate.inflight == {"wake": 2, "control": 1}
    # Entries running here are not started twice by the idle reclaim.
    assert sl.gate.holds(wake, "3-0") and sl.gate.holds("command_processing", "2-0")
    assert not sl.gate.holds(control, "1-0")


def test_the_status_window_reports_the_peak_since_the_last_read() -> None:
    gate = lanes.LaneGate({"wake": 4, "control": 2})
    for _ in range(3):
        gate.take("wake")
    gate.give("wake")
    window = gate.window()
    assert window["wake"] == {"budget": 4, "inflight": 2, "peak": 3}
    assert gate.window()["wake"]["peak"] == 2


def test_the_lane_receiver_hands_the_slot_back_on_every_path() -> None:
    sl = lanes.StreamLanes(MEMBER, [], {"wake": 1, "control": 1})

    class _Broker:
        lanes = sl
        middlewares: list = []

        @staticmethod
        def add_event_handler(*_a, **_k):
            return None

    broker = _Broker()
    receiver = lanes.LaneReceiver.__new__(lanes.LaneReceiver)
    receiver.broker = broker

    async def _boom(self, message, raise_err=False):
        raise RuntimeError("callback failed")

    message = sl.admit(_msg(sl, f"worker.{PLATFORM}:wake", "9-0"))
    assert sl.gate.inflight["wake"] == 1
    from taskiq.receiver import Receiver

    original = Receiver.callback
    Receiver.callback = _boom
    try:
        with pytest.raises(RuntimeError):
            asyncio.run(receiver.callback(message))
    finally:
        Receiver.callback = original
    assert sl.gate.inflight["wake"] == 0 and sl.gate.room.is_set()


def test_the_lane_receiver_tells_the_broker_its_slots() -> None:
    from concurrent.futures import ThreadPoolExecutor

    from taskiq import InMemoryBroker

    broker = InMemoryBroker()

    with ThreadPoolExecutor(max_workers=1) as pool:
        lanes.LaneReceiver(broker, pool, max_async_tasks=192)
    assert broker.lane_slots_total == 192


def test_a_read_never_hands_a_lane_more_than_its_free_slots() -> None:
    sl = lanes.StreamLanes(MEMBER, ["command_processing", "default", "worker_management", "event_delivery"],
                           {"wake": 128, "control": 64})
    readable = sl.readable()
    assert len(readable) == 7
    count = sl.read_count(readable, 100)
    assert count == 10  # 64 control slots over its six streams
    assert count * 6 <= 64 and count <= 128
    for _ in range(62):
        sl.gate.take("control")
    assert sl.read_count(sl.readable(), 100) == 1  # two control slots left: one entry per stream at most


def _task(task_name: str, command_type: str = "") -> bytes:
    args = [json.dumps({"envelope": {"command_type": command_type, "command_id": "c1"}})] if command_type else []
    return json.dumps({"task_id": "w1", "task_name": task_name, "args": args, "kwargs": {}}).encode()


def test_a_reclaimed_entry_runs_again_only_when_its_command_is_rerun_safe() -> None:
    import motet.core.commands.builtin.tenancy  # noqa: F401  (registers the platform's commands)
    from motet.core.commands.decorator import is_rerun_safe

    for command_type in ("core.ensure_tenant_seat", "core.ensure_bundle_seat", "core.release_tenant_seats",
                         "core.provision_tenant", "core.delete_tenant"):
        assert is_rerun_safe(command_type), command_type
    assert not is_rerun_safe("core.move_tenant_seats") and not is_rerun_safe("core.ensure_mcp_server_seat")
    assert lanes.reclaimed_disposition(_task(lanes.COMMAND_TASK, "core.ensure_tenant_seat")) == "run"
    assert lanes.reclaimed_disposition(_task(lanes.COMMAND_TASK, "core.move_tenant_seats")) == "fail"
    assert lanes.reclaimed_disposition(_task(lanes.SCHEDULE_FIRE_TASK)) == "fail"  # never twice in place: refired by its due set
    assert lanes.reclaimed_disposition(_task("imf.seats.reconcile")) == "run"  # a periodic job takes its lease
    assert lanes.reclaimed_disposition(b"not json") == "ack"


def test_the_reclaim_idle_is_short_but_well_above_the_claim_refresh(monkeypatch) -> None:
    monkeypatch.delenv(lanes.RECLAIM_IDLE_ENV, raising=False)
    assert lanes.reclaim_idle_ms() == 30_000
    monkeypatch.setenv(lanes.RECLAIM_IDLE_ENV, "2")
    assert lanes.reclaim_idle_ms() == int(lanes.CLAIM_REFRESH_S * 3) * 1000


class _Pipe:
    def __init__(self, conn) -> None:
        self.conn, self.stream = conn, None

    def lock(self, *_a, **_k):
        class _L:
            async def acquire(self_inner):
                return True

            async def release(self_inner):
                return None
        return _L()

    async def xautoclaim(self, name, **_k):
        self.stream = name

    async def execute(self):
        return [True, ["0-0", self.conn.idle.get(self.stream, []), []]]


class _Conn:
    def __init__(self, idle) -> None:
        self.idle, self.claimed = idle, []

    def pipeline(self):
        return _Pipe(self)

    async def xclaim(self, stream, group, consumer, *, min_idle_time, message_ids, justid):
        self.claimed.append((stream, sorted(message_ids), min_idle_time, justid))


def _broker(sl):
    from motet.core.workers.taskiq_app import StampedStreamBroker

    broker = StampedStreamBroker.__new__(StampedStreamBroker)
    broker.lanes, broker.consumer_group_name, broker.consumer_name = sl, "motet", "platform_b"
    broker.idle_timeout, broker.unacknowledged_lock_timeout, broker.unacknowledged_batch_size = 30_000, 10, 100
    acked: list = []

    async def _received(stream, msg_id, msg):
        async def _ack(entry=msg_id):
            acked.append(entry)
        return lanes.lane_message(msg[b"data"], _ack, lane=sl.lane_of(stream), stream=stream, entry_id=msg_id)

    broker._received = _received
    return broker, acked


def test_a_member_keeps_its_entries_claimed_and_reclaims_a_lost_members(monkeypatch) -> None:
    sl = lanes.StreamLanes(MEMBER, ["command_processing"], {"wake": 4, "control": 4})
    wake = f"worker.{PLATFORM}:wake"
    assert sl.admit(_msg(sl, wake, "1-0")) is not None  # running here
    broker, acked = _broker(sl)
    failed: list = []
    monkeypatch.setattr("motet.core.distributed.command_reclaim.fail_message", lambda data, detail: failed.append(detail) or "c")
    conn = _Conn({wake: [
        ("1-0", {b"data": _task(lanes.COMMAND_TASK, "core.ensure_tenant_seat")}),   # ours: never twice
        ("2-0", {b"data": _task(lanes.COMMAND_TASK, "core.ensure_tenant_seat")}),   # a lost member's, rerun-safe
        ("3-0", {b"data": _task(lanes.COMMAND_TASK, "core.move_tenant_seats")}),    # a lost member's, not
    ]})
    import motet.core.commands.builtin.tenancy  # noqa: F401

    async def _run():
        await broker._refresh_claims(conn)
        return [m.entry_id async for m in broker._reclaim_idle(conn)]

    started = asyncio.run(_run())
    # What it runs is re-claimed with its idle reset, so no other member reclaims it.
    assert conn.claimed == [(wake, ["1-0"], 0, True)]
    assert started == ["2-0"]
    assert acked == ["3-0"] and len(failed) == 1 and "lost" in failed[0]
    assert sorted(sl.gate.held_by_stream()[wake]) == ["1-0", "2-0"]
