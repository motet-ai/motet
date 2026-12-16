"""
Motet - Valkey gateway tests: an append-only stream is only appended to

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-01

Description:
    A seat may send ``XADD`` and nothing else to its tenant's audit, cost,
    activity, approval, check, change and event streams, to another worker
    of its tenant and to the platform role's lanes. ``XADD`` itself can trim
    (``MAXLEN`` / ``MINID``) and can set the entry id, and an id at the
    maximum refuses every later append. These tests hold the gateway to
    reading both: on those streams the id is ``*``, ``MINID`` is refused,
    and ``MAXLEN`` is no shorter than the cap the stream's own writer
    passes (none at all on a worker's stream, whose writer passes none).
    The seat's own stream and the tenant's working set are not limited.

Dependencies:
    - motet.core.valkey_gateway.commands: CommandTable.recorded()
    - motet.core.valkey_gateway.rules: RuleEngine, WORKER_RULES, append_cap
    - motet.core.distributed.dispatch_stamp: xadd_shape, xadd_field_start, carries_stamp
    - The writers whose caps the table repeats: audit, activity, approvals,
      checks, cost, the change log and the event stream

Usage:
    pytest tests/unit/core/valkey_gateway/test_gateway_append_only.py -q
"""

from __future__ import annotations

import pytest

from motet.core.distributed.dispatch_stamp import carries_stamp, xadd_field_start, xadd_shape
from motet.core.valkey_gateway.commands import CommandTable
from motet.core.valkey_gateway.rules import WORKER_RULES, Identity, RuleEngine, append_cap

pytestmark = pytest.mark.unit

SEAT = Identity(seat_id="core_ab12cd34", tenant_id="acme", role="worker")
BUNDLE = Identity(seat_id="bundle_shop_1", tenant_id="acme", role="bundle", bundle_id="shop", namespace="shop")
MAX_ID = "18446744073709551615-18446744073709551615"

APPEND_ONLY = [
    "acme:audit:events", "acme:activity:entries", "acme:approvals:requests", "acme:checks:outcomes",
    "acme:cost:model_usage:acme", "acme:changes:acme", "acme:events:stream",
]
# Streams a seat dispatches to: another worker of its tenant, and the platform role's lanes (every tenant's).
DISPATCH = ["acme:worker.acme_other", "worker.platform", "worker.platform:wake"]


@pytest.fixture(scope="module")
def table() -> CommandTable:
    return CommandTable.recorded()


def _decide(table: CommandTable, ident: Identity, *words: str):
    engine = RuleEngine(may_dispatch_to=lambda tenant, worker: worker.startswith(tenant) or worker == "platform")
    args = [w.encode() for w in words]
    return engine.decide(ident, args, table.lookup(args))


def _cap(key: str) -> int:
    rule = RuleEngine().matching_rule(SEAT, key)
    assert rule is not None
    cap = append_cap(rule)
    assert cap is not None, key
    return cap


# --- what XADD says besides its fields ---

@pytest.mark.parametrize("words, entry_id, trims, start", [
    ("XADD k * a b", b"*", (), 3),
    ("XADD k NOMKSTREAM MAXLEN ~ 100 LIMIT 5 * a b", b"*", ((b"MAXLEN", b"100"),), 9),
    ("XADD k maxlen = 7 1-1 a b", b"1-1", ((b"MAXLEN", b"7"),), 6),
    ("XADD k MINID 5-0 * a b", b"*", ((b"MINID", b"5-0"),), 5),
    # A second trim (the server refuses it) is reported like the first.
    ("XADD k MAXLEN 100000 MAXLEN 0 * a b", b"*", ((b"MAXLEN", b"100000"), (b"MAXLEN", b"0")), 7),
    # LIMIT is an option of its own, wherever it stands.
    ("XADD k LIMIT 5 MAXLEN ~ 9 * a b", b"*", ((b"MAXLEN", b"9"),), 8),
    # A word that is no option is the entry id.
    ("XADD k KEEPREF * a", b"KEEPREF", (), 3),
])
def test_xadd_is_read_as_the_server_reads_it(words, entry_id, trims, start) -> None:
    shape = xadd_shape([w.encode() for w in words.split()])
    assert shape is not None
    assert (shape.entry_id, shape.trims, shape.field_start) == (entry_id, trims, start)


def test_the_stamp_field_is_found_behind_any_options() -> None:
    args = [w.encode() for w in "XADD k LIMIT 5 MAXLEN ~ 9 * motet_stamp x".split()]
    assert xadd_field_start(args) == 8 and carries_stamp(args)
    assert xadd_field_start([b"XADD", b"k", b"*", b"a"]) is None  # a field with no value
    assert xadd_field_start([b"XADD", b"k"]) is None


# --- the rule ---

@pytest.mark.parametrize("key", APPEND_ONLY)
def test_a_seat_cannot_empty_an_append_only_stream(table, key) -> None:
    for ident in (SEAT, BUNDLE):
        assert _decide(table, ident, "XADD", key, "*", "a", "b").allowed
        for trim in (("MAXLEN", "0"), ("MAXLEN", "=", "0"), ("MAXLEN", "~", "1"), ("MINID", "9999999999999-0"),
                     ("MINID", "~", "9999999999999-0"), ("MAXLEN", str(_cap(key)), "MAXLEN", "0"),
                     ("MAXLEN", "~", str(_cap(key) - 1)), ("MAXLEN", "many")):
            decision = _decide(table, ident, "XADD", key, *trim, "*", "a", "b")
            assert not decision.allowed, (key, trim)


@pytest.mark.parametrize("key", APPEND_ONLY)
def test_the_runtimes_own_cap_passes(table, key) -> None:
    cap = str(_cap(key))
    assert _decide(table, SEAT, "XADD", key, "MAXLEN", "~", cap, "*", "a", "b").allowed
    assert _decide(table, SEAT, "XADD", key, "MAXLEN", cap, "*", "a", "b").allowed
    assert _decide(table, SEAT, "XADD", key, "NOMKSTREAM", "MAXLEN", "~", cap, "LIMIT", "100", "*", "a", "b").allowed


@pytest.mark.parametrize("key", APPEND_ONLY + DISPATCH)
def test_a_seat_cannot_set_the_entry_id(table, key) -> None:
    """An id at the maximum would refuse every later append; any id but ``*`` is refused."""
    for entry_id in (MAX_ID, "1-1", "9999999999999-*"):
        assert not _decide(table, SEAT, "XADD", key, entry_id, "a", "b").allowed, (key, entry_id)


@pytest.mark.parametrize("key", DISPATCH)
def test_a_seat_cannot_trim_a_stream_it_dispatches_to(table, key) -> None:
    assert _decide(table, SEAT, "XADD", key, "*", "d", "1").allowed
    for trim in (("MAXLEN", "0"), ("MAXLEN", "~", "1000000"), ("MINID", "0-1")):
        assert not _decide(table, SEAT, "XADD", key, *trim, "*", "d", "1").allowed, (key, trim)


def test_the_seats_own_stream_and_working_set_are_not_limited(table) -> None:
    own = "acme:worker.core_ab12cd34"
    assert _decide(table, SEAT, "XADD", own, "MAXLEN", "0", "*", "d", "1").allowed
    assert _decide(table, SEAT, "XADD", own, "5-1", "d", "1").allowed
    assert _decide(table, SEAT, "XADD", "acme:task:stream:t1", "MAXLEN", "10000", "*", "d", "1").allowed
    assert _decide(table, SEAT, "XADD", "acme:task:stream:t1", "NOMKSTREAM", "MAXLEN", "10000", "*", "d", "1").allowed


# --- the caps are the writers' own ---

def test_every_append_only_row_names_its_writers_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.activity import record as activity
    from motet.core.audit import events as audit
    from motet.core.cost import cost_tracking_service as cost
    from motet.core.event_handlers import keys as event_keys
    from motet.core.oversight import approvals, checks
    from motet.core.records import change_log

    writers = {
        "{T}:audit:events": audit.stream_maxlen,
        "{T}:activity:entries": lambda: activity.STREAM_MAXLEN,
        "{T}:approvals:requests": lambda: approvals.STREAM_MAXLEN,
        "{T}:checks:outcomes": lambda: checks.STREAM_MAXLEN,
        "{T}:cost:model_usage:{T}": lambda: cost.STREAM_MAXLEN,
        "{T}:changes:{T}": lambda: change_log.STREAM_MAXLEN,
        "{T}:events:stream": event_keys.stream_maxlen,
    }
    rows = {rule.pattern: rule for rule in WORKER_RULES if rule.commands == ("xadd",)}
    assert set(rows) == set(writers)
    for pattern, writer in writers.items():
        assert append_cap(rows[pattern]) == writer(), pattern
    # The two caps an operator sets follow the setting, in the gateway as in the writer.
    monkeypatch.setenv("MOTET_AUDIT_STREAM_MAXLEN", "2000")
    monkeypatch.setenv("MOTET_EVENT_STREAM_MAXLEN", "500")
    assert append_cap(rows["{T}:audit:events"]) == audit.stream_maxlen() == 2000
    assert append_cap(rows["{T}:events:stream"]) == event_keys.stream_maxlen() == 500
