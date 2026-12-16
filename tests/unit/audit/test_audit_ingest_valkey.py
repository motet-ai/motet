"""
Motet - Command Audit Ingest Tests: the visit against a real Valkey

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-01

Description:
    ``drain_streams`` reads a tenant's streams in one pipelined round trip
    and acknowledges and deletes in one more. These tests run that visit
    against the unit job's Valkey, so the replies it parses are a server's
    own: a stream's first visit makes its group and reads it again; later
    visits take two round trips whatever the number of streams; a stream
    whose batch was refused keeps its entries pending while the tenant's
    other streams are acknowledged and deleted, and is read first on the
    next visit; a dead consumer's pending entries are taken over; a full
    batch is read again; entries acknowledged but never deleted are
    trimmed; and the oldest entry a stream still holds is reported for the
    lag check.

    The lost-entries alarm is read from a server's own counts and replies:
    a cap that trimmed entries the group had not read raises it once, with
    their number, and so does an ``XDEL`` of an unread entry; a refused
    batch the cap trimmed while it waited (pending) is counted too, whether
    this consumer still holds it, has held it idle for the takeover time,
    or a dead member did, through a database outage that goes on and over
    several rounds, once; a trim that took both raises one alarm for the
    two; the ingest's own deletes, a batch read in several rounds, a
    refused batch still in the stream, a group made after earlier entries
    were trimmed and a stream read to its end raise nothing.

Dependencies:
    - redis (redis-py) and the Valkey the unit tests use (``MOTET_REDIS_URL``)
    - motet.core.audit.ingest: drain_streams, StreamSpec, the group name
    - motet.core.audit.events: dispatched_event for realistic fields

Usage:
    pytest tests/unit/audit/test_audit_ingest_valkey.py -q

Notes:
    - Skipped where no Valkey answers. Each test uses a tenant id of its own
      and deletes its keys.
    - The writes are recorders, not Postgres: the merge is the Docker
      integration test's.
"""

from __future__ import annotations

import os
import uuid
from typing import Any, Dict, Iterator, List, Tuple

import pytest

from motet.core.audit import ingest
from motet.core.audit.events import audit_stream_key, dispatched_event


class _Counted:
    """A client that counts its round trips: a direct call is one, a pipeline's ``execute`` is one."""

    def __init__(self, client: Any) -> None:
        self.client, self.trips = client, 0

    def pipeline(self, transaction: bool = True) -> Any:
        pipe = self.client.pipeline(transaction=transaction)
        execute = pipe.execute

        def _execute(raise_on_error: bool = True) -> List[Any]:
            self.trips += 1
            return execute(raise_on_error=raise_on_error)

        pipe.execute = _execute
        return pipe

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self.client, name)

        def _call(*a: Any, **k: Any) -> Any:
            self.trips += 1
            return attr(*a, **k)

        return _call


@pytest.fixture
def valkey() -> Iterator[Tuple[_Counted, str]]:
    """A counted client of the unit Valkey and a tenant id no other test uses."""
    import redis

    client = redis.Redis.from_url(os.environ.get("MOTET_REDIS_URL") or "redis://localhost:6379/15",
                                  decode_responses=True, socket_connect_timeout=1)
    try:
        client.ping()
    except redis.ConnectionError:
        pytest.skip("no Valkey to run the visit on")
    tenant = f"iv{uuid.uuid4().hex[:10]}"
    try:
        yield _Counted(client), tenant
    finally:
        keys = list(client.scan_iter(match=f"{tenant}:*"))
        if keys:
            client.delete(*keys)
        client.close()


def _second_key(tenant_id: str) -> str:
    return f"{tenant_id}:audit:second"


class _Record:
    """Two streams of one tenant and what was written from each; ``refuse`` names the streams that fail."""

    def __init__(self) -> None:
        self.written: Dict[str, List[str]] = {"first": [], "second": []}
        self.refuse: set = set()
        self.specs = [
            ingest.StreamSpec("first", audit_stream_key, ingest._audit_row, lambda conn, rows: self._write("first", rows)),
            ingest.StreamSpec("second", _second_key, ingest._audit_row, lambda conn, rows: self._write("second", rows)),
        ]

    def _write(self, label: str, rows: List[Dict[str, Any]]) -> int:
        if label in self.refuse:
            raise RuntimeError("database unavailable")
        self.written[label].extend(r["command_id"] for r in rows)
        return len(rows)


def _add(client: Any, key: str, tenant: str, *command_ids: str, cap: Any = None) -> None:
    """Append one event for each id; with ``cap`` each append trims the stream to that many entries, as a writer's does."""
    for command_id in command_ids:
        fields = dispatched_event({"command_id": command_id, "command_type": "core.agent_turn", "tenant_id": tenant,
                                   "principal_id": "user-1", "created_at": "2026-12-01T12:00:00"},
                                  queue_name="worker.w1")
        if cap is None:
            client.xadd(key, fields)
        else:
            client.xadd(key, fields, maxlen=cap, approximate=False)


class _Raised(list):
    """Every alarm a visit raises, as (alarm, label, tenant, entries lost); ``split`` holds each one's (unread, pending)."""

    def __init__(self) -> None:
        super().__init__()
        self.split: List[Tuple[int, int]] = []


@pytest.fixture
def raised(monkeypatch: pytest.MonkeyPatch) -> _Raised:
    seen = _Raised()

    def _raise(name: str, label: str = "", **facts: Any) -> None:
        seen.append((name, label, facts["tenant_id"], facts["entries"]))
        seen.split.append((facts["unread"], facts["pending"]))

    monkeypatch.setattr("motet.core.distributed.alarms.raise_alarm", _raise)
    return seen


def test_a_first_visit_makes_the_groups_and_later_visits_take_two_round_trips(valkey: Tuple[_Counted, str]) -> None:
    redis, tenant = valkey
    record = _Record()
    first, second = audit_stream_key(tenant), _second_key(tenant)
    _add(redis.client, first, tenant, "a-1", "a-2")
    _add(redis.client, second, tenant, "b-1")
    drains = ingest.drain_streams(redis, None, tenant, record.specs, consumer="p")
    assert [d.error for d in drains] == [None, None] and [d.counts["written"] for d in drains] == [2, 1]
    assert redis.trips == 3  # read (no group yet), make the groups and read, acknowledge and delete
    assert record.written == {"first": ["a-1", "a-2"], "second": ["b-1"]}
    assert redis.client.xlen(first) == 0 and redis.client.xlen(second) == 0
    _add(redis.client, first, tenant, "a-3")
    _add(redis.client, second, tenant, "b-2", "b-3")
    redis.trips = 0
    drains = ingest.drain_streams(redis, None, tenant, record.specs, consumer="p", lag=True)
    assert redis.trips == 2 and [d.counts["written"] for d in drains] == [1, 2]
    assert [d.oldest_id for d in drains] == ["", ""]
    assert redis.client.xlen(first) == 0 and redis.client.xpending(first, ingest.GROUP)["pending"] == 0


def test_a_refused_stream_keeps_its_entries_while_the_other_is_acknowledged(valkey: Tuple[_Counted, str]) -> None:
    redis, tenant = valkey
    record = _Record()
    first, second = audit_stream_key(tenant), _second_key(tenant)
    _add(redis.client, first, tenant, "a-1")
    _add(redis.client, second, tenant, "b-1")
    record.refuse = {"second"}
    one, two = ingest.drain_streams(redis, None, tenant, record.specs, consumer="p", lag=True)
    assert one.error is None and one.counts["written"] == 1 and isinstance(two.error, RuntimeError)
    assert redis.client.xlen(first) == 0
    # Read, written nowhere: still in the stream, pending under this consumer, and the oldest it holds.
    assert redis.client.xlen(second) == 1 and redis.client.xpending(second, ingest.GROUP)["pending"] == 1
    assert two.oldest_id == redis.client.xrange(second)[0][0] and one.oldest_id == ""
    record.refuse = set()
    _add(redis.client, second, tenant, "b-2")
    one, two = ingest.drain_streams(redis, None, tenant, record.specs, consumer="p")
    assert two.error is None and record.written["second"] == ["b-1", "b-2"]  # the pending one first
    assert redis.client.xlen(second) == 0 and redis.client.xpending(second, ingest.GROUP)["pending"] == 0


def test_a_dead_consumers_pending_entries_are_taken_over(valkey: Tuple[_Counted, str], monkeypatch: pytest.MonkeyPatch) -> None:
    redis, tenant = valkey
    record = _Record()
    first = audit_stream_key(tenant)
    _add(redis.client, first, tenant, "a-1", "a-2")
    record.refuse = {"first"}
    (drain,) = ingest.drain_streams(redis, None, tenant, record.specs[:1], consumer="member_a")  # read, never written
    assert drain.error is not None
    record.refuse = set()
    (drain,) = ingest.drain_streams(redis, None, tenant, record.specs[:1], consumer="member_b")
    assert drain.counts["written"] == 0 and redis.client.xlen(first) == 2  # not idle long enough: left to member_a
    monkeypatch.setattr(ingest, "RECLAIM_IDLE_MS", 0)  # two minutes on: member_a is gone
    (drain,) = ingest.drain_streams(redis, None, tenant, record.specs[:1], consumer="member_b")
    assert drain.counts["written"] == 2 and record.written["first"] == ["a-1", "a-2"]
    assert redis.client.xlen(first) == 0 and redis.client.xpending(first, ingest.GROUP)["pending"] == 0


def test_a_full_batch_is_read_again(valkey: Tuple[_Counted, str]) -> None:
    redis, tenant = valkey
    record = _Record()
    first = audit_stream_key(tenant)
    _add(redis.client, first, tenant, *[f"a-{n}" for n in range(5)])
    (drain,) = ingest.drain_streams(redis, None, tenant, record.specs[:1], consumer="p", batch=2)
    assert drain.counts["written"] == 5 and record.written["first"] == [f"a-{n}" for n in range(5)]
    assert redis.client.xlen(first) == 0


def _visit(redis: _Counted, tenant: str, record: _Record, consumer: str = "p", **kw: Any) -> ingest.StreamDrain:
    (drain,) = ingest.drain_streams(redis, None, tenant, record.specs[:1], consumer=consumer, **kw)
    return drain


def test_a_cap_that_trimmed_unread_entries_raises_the_alarm_once(valkey: Tuple[_Counted, str],
                                                                 raised: _Raised) -> None:
    """The loss the alarm is for, from a server's own counts.

    The group's ``lag`` does not show it: after the trim it is still a number (the entries left), where an
    unknown lag would be null.
    """
    redis, tenant = valkey
    record = _Record()
    first = audit_stream_key(tenant)
    _add(redis.client, first, tenant, "a-1")
    _visit(redis, tenant, record)
    # Six more arrive while no visit runs, on a stream capped at two: a-2 to a-5 are gone unread.
    _add(redis.client, first, tenant, *[f"a-{n}" for n in range(2, 8)], cap=2)
    (group,) = redis.client.xinfo_groups(first)
    assert group["lag"] == 2 and group["entries-read"] == 1 and redis.client.xinfo_stream(first)["entries-added"] == 7
    redis.trips = 0
    drain = _visit(redis, tenant, record)
    assert redis.trips == 2  # the counts ride the visit's read: no round trip of their own
    assert drain.counts["written"] == 2 and record.written["first"] == ["a-1", "a-6", "a-7"]
    assert raised == [("ingest_entries_lost", "first", tenant, 4)]
    # The read put the group's count right: later visits, with or without new entries, are quiet.
    _visit(redis, tenant, record)
    _add(redis.client, first, tenant, "a-8", "a-9")
    _visit(redis, tenant, record)
    assert len(raised) == 1 and record.written["first"][-2:] == ["a-8", "a-9"]
    # A second trim past unread entries is a second loss.
    _add(redis.client, first, tenant, "a-10", "a-11", "a-12")
    redis.client.xtrim(first, maxlen=1, approximate=False)
    _visit(redis, tenant, record)
    assert raised[1:] == [("ingest_entries_lost", "first", tenant, 2)]


def test_a_trim_met_part_way_through_a_long_read_is_raised_once(valkey: Tuple[_Counted, str],
                                                                raised: _Raised) -> None:
    redis, tenant = valkey
    record = _Record()
    first = audit_stream_key(tenant)
    _add(redis.client, first, tenant, "a-1")
    _visit(redis, tenant, record)
    _add(redis.client, first, tenant, *[f"a-{n}" for n in range(2, 12)], cap=6)  # a-2 to a-5 are gone
    # The visit stops at its limit with entries left; the next one reads on from a count that is right.
    drain = _visit(redis, tenant, record, batch=2, max_entries=4)
    assert drain.counts["written"] == 4 and redis.client.xlen(first) == 2
    assert raised == [("ingest_entries_lost", "first", tenant, 4)]
    _visit(redis, tenant, record, batch=2)
    assert len(raised) == 1 and record.written["first"] == ["a-1"] + [f"a-{n}" for n in range(6, 12)]


def test_an_unread_entry_deleted_raises_the_alarm(valkey: Tuple[_Counted, str],
                                                  raised: _Raised) -> None:
    redis, tenant = valkey
    record = _Record()
    first = audit_stream_key(tenant)
    _add(redis.client, first, tenant, "a-1")
    _visit(redis, tenant, record)
    _add(redis.client, first, tenant, "a-2", "a-3", "a-4")
    unread = [entry_id for entry_id, _ in redis.client.xrange(first)]
    redis.client.xdel(first, unread[1])  # a-3 is gone before the group read it
    assert redis.client.xinfo_groups(first)[0]["lag"] is None  # the one loss a server's lag does show
    drain = _visit(redis, tenant, record)
    assert drain.counts["written"] == 2 and record.written["first"] == ["a-1", "a-2", "a-4"]
    assert raised == [("ingest_entries_lost", "first", tenant, 1)]
    _add(redis.client, first, tenant, "a-5")
    _visit(redis, tenant, record)
    assert len(raised) == 1


def test_the_ingests_own_deletes_and_a_stream_read_to_its_end_raise_nothing(
        valkey: Tuple[_Counted, str], raised: _Raised) -> None:
    redis, tenant = valkey
    record = _Record()
    first = audit_stream_key(tenant)
    for round_ in range(4):
        _add(redis.client, first, tenant, *[f"a-{round_}-{n}" for n in range(5)])
        # Whole batches, batches read in several rounds, and a visit that stops at its limit.
        _visit(redis, tenant, record, batch=(500, 2, 2, 3)[round_], max_entries=(5000, 5000, 4, 5000)[round_])
        _visit(redis, tenant, record)  # read to its end, and a visit that finds nothing new
    assert len(record.written["first"]) == 20 and redis.client.xlen(first) == 0
    assert redis.client.xinfo_stream(first)["entries-added"] == 20 and raised == []


def test_a_refused_batch_still_in_the_stream_raises_nothing(valkey: Tuple[_Counted, str],
                                                            raised: _Raised) -> None:
    """Entries read and not yet written stay in the stream: nothing is lost, whatever the group's lag reads.

    The server reports the lag null here (another member's deletes reached the group's last id while the
    refused batch sits before it), though no entry is gone.
    """
    redis, tenant = valkey
    record = _Record()
    first = audit_stream_key(tenant)
    _add(redis.client, first, tenant, "a-1", "a-2")
    record.refuse = {"first"}
    assert _visit(redis, tenant, record, consumer="member_a").error is not None  # read, written nowhere
    record.refuse = set()
    _add(redis.client, first, tenant, "a-3")
    assert _visit(redis, tenant, record, consumer="member_b").counts["written"] == 1  # a-3; a-1 and a-2 are member_a's
    _add(redis.client, first, tenant, "a-4")
    assert redis.client.xinfo_groups(first)[0]["lag"] is None and redis.client.xlen(first) == 3
    _visit(redis, tenant, record, consumer="member_b")
    _visit(redis, tenant, record, consumer="member_a")
    assert raised == [] and sorted(record.written["first"]) == ["a-1", "a-2", "a-3", "a-4"]
    assert redis.client.xlen(first) == 0


def test_a_trim_that_took_a_refused_batch_and_unread_entries_raises_one_alarm_for_both(
        valkey: Tuple[_Counted, str], raised: _Raised) -> None:
    redis, tenant = valkey
    record = _Record()
    first = audit_stream_key(tenant)
    _add(redis.client, first, tenant, "a-1", "a-2")
    record.refuse = {"first"}
    _visit(redis, tenant, record)  # a-1 and a-2 are read and stay pending: the database is away
    assert raised == []
    _add(redis.client, first, tenant, "a-3", "a-4", "a-5", cap=1)  # the cap takes a-1 to a-4; a-3 and a-4 unread
    record.refuse = set()
    redis.trips = 0
    drain = _visit(redis, tenant, record)
    assert redis.trips == 2
    assert raised == [("ingest_entries_lost", "first", tenant, 4)] and raised.split == [(2, 2)]
    assert drain.counts["written"] == 1 and record.written["first"] == ["a-5"]
    _add(redis.client, first, tenant, "a-6")
    _visit(redis, tenant, record)
    assert len(raised) == 1 and redis.client.xlen(first) == 0 and redis.client.xpending(first, ingest.GROUP)["pending"] == 0


def test_a_refused_batch_the_cap_trimmed_is_counted_once_through_an_outage(valkey: Tuple[_Counted, str],
                                                                           raised: _Raised) -> None:
    """Read, written nowhere, then trimmed: the entries come back with no fields, the only sign they were ever there."""
    redis, tenant = valkey
    record = _Record()
    first = audit_stream_key(tenant)
    _add(redis.client, first, tenant, "a-1", "a-2", "a-3")
    record.refuse = {"first"}
    _visit(redis, tenant, record)  # the database is away: all three are read and stay pending
    redis.client.xtrim(first, maxlen=1, approximate=False)  # a-1 and a-2 go; nothing unread is lost
    assert redis.client.xinfo_groups(first)[0]["lag"] == 0
    # Still away. The lost ones are told and acknowledged all the same; a-3 waits on.
    drain = _visit(redis, tenant, record)
    assert drain.error is not None and (drain.lost_unread, drain.lost_pending) == (0, 2)
    assert raised == [("ingest_entries_lost", "first", tenant, 2)] and raised.split == [(0, 2)]
    assert redis.client.xpending(first, ingest.GROUP)["pending"] == 1
    _visit(redis, tenant, record)  # another pass of the outage finds nothing more gone
    record.refuse = set()
    drain = _visit(redis, tenant, record)
    assert len(raised) == 1 and drain.counts["written"] == 1 and record.written["first"] == ["a-3"]
    assert redis.client.xlen(first) == 0 and redis.client.xpending(first, ingest.GROUP)["pending"] == 0


def test_trimmed_entries_idle_for_the_takeover_time_are_counted_from_the_takeover(
        valkey: Tuple[_Counted, str], raised: _Raised, monkeypatch: pytest.MonkeyPatch) -> None:
    """The takeover drops a pending entry the stream no longer holds, and only its reply names it.

    That goes for this consumer's own entries once idle that long (most of a long outage's), and for a
    dead member's.
    """
    redis, tenant = valkey
    record = _Record()
    first, second = audit_stream_key(tenant), _second_key(tenant)
    _add(redis.client, first, tenant, *[f"a-{n}" for n in range(1, 8)])
    _add(redis.client, second, tenant, "b-1", "b-2", "b-3")
    record.refuse = {"first", "second"}
    ingest.drain_streams(redis, None, tenant, record.specs, consumer="member_a")  # read, written nowhere
    redis.client.xtrim(first, maxlen=1, approximate=False)  # a-1 to a-6 go
    redis.client.xtrim(second, maxlen=1, approximate=False)  # b-1 and b-2 go
    record.refuse = set()
    monkeypatch.setattr(ingest, "RECLAIM_IDLE_MS", 0)  # two minutes on
    # Its own, over several rounds of two: one alarm for the visit, and the last entry is written.
    (drain,) = ingest.drain_streams(redis, None, tenant, record.specs[:1], consumer="member_a", batch=2)
    assert raised == [("ingest_entries_lost", "first", tenant, 6)] and raised.split == [(0, 6)]
    assert drain.counts["written"] == 1 and record.written["first"] == ["a-7"]
    # A dead member's, taken over by another.
    (drain,) = ingest.drain_streams(redis, None, tenant, record.specs[1:], consumer="member_b")
    assert raised[1:] == [("ingest_entries_lost", "second", tenant, 2)] and raised.split[1:] == [(0, 2)]
    assert drain.counts["written"] == 1 and record.written["second"] == ["b-3"]
    for key in (first, second):
        assert redis.client.xlen(key) == 0 and redis.client.xpending(key, ingest.GROUP)["pending"] == 0
    ingest.drain_streams(redis, None, tenant, record.specs, consumer="member_b")
    assert len(raised) == 2


def test_a_group_made_after_entries_were_trimmed_raises_nothing(valkey: Tuple[_Counted, str],
                                                                raised: _Raised) -> None:
    """A new group has no read count: what the stream lost before its first read cannot be told, and is not guessed."""
    redis, tenant = valkey
    record = _Record()
    first = audit_stream_key(tenant)
    _add(redis.client, first, tenant, "a-1", "a-2", "a-3", "a-4", cap=2)  # a-1 and a-2 are gone before any group
    drain = _visit(redis, tenant, record)  # the stream's first visit: the group is made and reads
    assert drain.counts["written"] == 2 and raised == []
    # The same with the group in place and nothing delivered yet.
    second = _second_key(tenant)
    _add(redis.client, second, tenant, "b-1", "b-2", "b-3", cap=1)
    redis.client.xgroup_create(second, ingest.GROUP, id="0")
    assert redis.client.xinfo_groups(second)[0]["entries-read"] is None
    (drain,) = ingest.drain_streams(redis, None, tenant, record.specs[1:], consumer="p")
    assert drain.counts["written"] == 1 and raised == []
    # From its first read on the group counts, and a later trim is seen.
    _add(redis.client, second, tenant, "b-4", "b-5", "b-6", cap=1)
    ingest.drain_streams(redis, None, tenant, record.specs[1:], consumer="p")
    assert raised == [("ingest_entries_lost", "second", tenant, 2)]


def test_entries_acknowledged_but_never_deleted_are_trimmed(valkey: Tuple[_Counted, str]) -> None:
    redis, tenant = valkey
    record = _Record()
    first = audit_stream_key(tenant)
    _add(redis.client, first, tenant, "a-1")
    redis.client.xgroup_create(first, ingest.GROUP, id="0")
    ((_key, entries),) = redis.client.xreadgroup(ingest.GROUP, "earlier", {first: ">"})
    redis.client.xack(first, ingest.GROUP, entries[0][0])  # an earlier run's XDEL was lost
    (drain,) = ingest.drain_streams(redis, None, tenant, record.specs[:1], consumer="p")
    assert drain.counts["written"] == 0 and drain.error is None and redis.client.xlen(first) == 0
