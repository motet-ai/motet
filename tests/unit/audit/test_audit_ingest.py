"""
Motet - Command Audit Ingest Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    The platform consumer folds a tenant's audit stream into Postgres:
    it writes the batch, then acknowledges and deletes those entries. An
    event whose tenant does not match its stream is dropped. A batch the
    database refuses is not acknowledged and is read again (pending first)
    on the next run, and a batch a dead run left pending under another
    consumer is taken over by the next run. Without an audit database URL a
    run does nothing.
    The cost stream drains the same way into priced-call rows keyed by
    their entry id, and a tenant's after-drain step (the budget counters'
    rebuild) runs only once both of its streams drained. The seat usage
    stream drains into run rows keyed by (seat, run start). The platform's
    stream of rows for sleeping tenants writes each row as its own tenant's.
    A pass checks every stream's length in one pipelined round trip per Valkey and
    drains only the non-empty ones: an idle pass opens no connection and
    publishes nothing; a pass that writes an organization's rows publishes
    one records_changed message naming them (runs with their task ids).
    The rebuilds (after_tenant) run on a housekeeping pass, at most once
    per gate interval. A stream still holding an old entry after a pass
    raises ingest_lagging. Entries acknowledged but not deleted are
    trimmed. A scheduled pass is skipped while the previous one runs. Each
    pass's time is exported for /metrics.
    A visit reads a tenant's busy streams in one round trip and
    acknowledges and deletes in one more (three on a stream's first visit),
    with the lag check in the last; a stream the database refuses stays
    pending while the tenant's other streams are acknowledged; a full batch
    is read again up to the visit's limit. Tenants are drained side by
    side, each worker on a connection of its own and in the pass's context:
    a tenant whose rows are refused or whose Valkey does not answer fails
    alone, a worker that cannot connect leaves the list to the others, and
    a pass none could connect for fails with every entry left. A month's
    partition is asked for once, and again after a refused write. Many
    Valkeys have their lengths checked side by side, one round trip each.

Dependencies:
    - motet.core.audit.ingest: drain_tenant, ingest_once
    - motet.core.audit.events: dispatched_event for realistic fields
    - motet.core.cost.usage_record: the cost row and its insert

Usage:
    pytest tests/unit/audit/test_audit_ingest.py -q

Notes:
    - _Streams is a minimal consumer-group stream fake (xgroup_create,
      xreadgroup with "0" and ">" per consumer and NOGROUP for a stream
      with no group, xautoclaim of entries marked stale, xack, xdel, xlen,
      xinfo_stream and xinfo_groups without a read count,
      a pipeline that answers an error in place when asked not to raise,
      the SET NX gate, publish, hset); _Counted counts its round trips;
      _Conn records upserts and refuses on request (every batch, one
      tenant's rows, or one table's). The visit against a real Valkey is
      test_audit_ingest_valkey.py.
      Postgres merge semantics are covered by the Docker integration test.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Dict, List, Tuple

import pytest

from motet.core.audit import ingest
from motet.core.audit.events import dispatched_event

@pytest.fixture(autouse=True)
def _fresh_pass_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts without a cached tenant list or a repeat-log memory."""
    monkeypatch.setattr(ingest, "_tenant_cache", (0.0, []))
    monkeypatch.setattr(ingest, "_last_logged", {})


ENVELOPE = {"command_id": "cmd-1", "command_type": "core.agent_turn", "tenant_id": "acme",
            "principal_id": "user-1", "created_at": "2026-09-25T12:00:00"}


class _Streams:
    def __init__(self) -> None:
        self.entries: Dict[str, List[Tuple[str, Dict[str, str]]]] = {}
        self.delivered: Dict[str, set] = {}
        self.pending: Dict[str, List[str]] = {}
        self.deleted: List[str] = []
        self.owner: Dict[str, str] = {}  # entry id -> the consumer it was delivered to
        self.stale: set = set()  # entries idle past the reclaim time
        self._n = 0

    def add(self, key: str, fields: Dict[str, str]) -> None:
        self._n += 1
        self.entries.setdefault(key, []).append((f"{self._n}-0", fields))

    def xgroup_create(self, key: str, group: str, id: str = "0", mkstream: bool = False) -> None:
        if key in self.delivered:
            raise RuntimeError("BUSYGROUP Consumer Group name already exists")
        self.delivered[key] = set()
        self.pending[key] = []
        self.entries.setdefault(key, [])

    def xreadgroup(self, group: str, consumer: str, streams: Dict[str, str], count: int = 10) -> List[Any]:
        ((key, start),) = streams.items()
        if key not in self.delivered:
            raise RuntimeError(f"NOGROUP No such key '{key}' or consumer group '{group}'")
        if start == "0":
            items = [(i, f) for i, f in self.entries[key]
                     if i in self.pending[key] and self.owner.get(i, consumer) == consumer][:count]
        else:
            items = [(i, f) for i, f in self.entries[key] if i not in self.delivered[key]][:count]
            for entry_id, _ in items:
                self.delivered[key].add(entry_id)
                self.pending[key].append(entry_id)
                self.owner[entry_id] = consumer
        return [(key, items)] if items else []

    def xautoclaim(self, key: str, group: str, consumer: str, *, min_idle_time: int, start_id: str = "0-0",
                   count: int = 100, justid: bool = False) -> List[Any]:
        taken = [i for i in self.pending.get(key, []) if i in self.stale and self.owner.get(i) != consumer][:count]
        for entry_id in taken:
            self.owner[entry_id] = consumer
            self.stale.discard(entry_id)
        if justid:
            return taken  # redis-py answers the ids alone for JUSTID
        held = dict(self.entries.get(key, []))
        return ["0-0", [(i, held[i]) for i in taken if i in held], []]  # cursor, entries, deleted ids

    def xack(self, key: str, group: str, *ids: str) -> None:
        self.pending[key] = [i for i in self.pending[key] if i not in ids]

    def xdel(self, key: str, *ids: str) -> None:
        self.entries[key] = [(i, f) for i, f in self.entries[key] if i not in ids]
        self.deleted.extend(ids)

    # What a pass needs beyond the drain: the length check, the gate, the publish, the pass record.
    def xlen(self, key: str) -> int:
        return len(self.entries.get(key, []))

    def xrange(self, key: str, start: str = "-", end: str = "+", count: Any = None) -> List[Any]:
        items = list(self.entries.get(key, []))
        if end != "+":
            items = [(i, f) for i, f in items if int(i.split("-")[0]) <= int(end.split("-")[0])]
        return items[:count] if count else items

    def xinfo_groups(self, key: str) -> List[Dict[str, Any]]:
        if key not in self.delivered:
            return []
        last = max((int(i.split("-")[0]) for i in self.delivered[key]), default=0)
        # No read count (a server answers None while it has none): this fake never tells a lost entry.
        return [{"name": ingest.GROUP, "pending": len(self.pending[key]), "last-delivered-id": f"{last}-0",
                 "entries-read": None}]

    def xinfo_stream(self, key: str) -> Dict[str, Any]:
        if key not in self.entries:
            raise RuntimeError("ERR no such key")
        items = self.entries[key]
        return {"length": len(items), "recorded-first-entry-id": items[0][0] if items else "0-0"}

    def set(self, key: str, value: str, nx: bool = False, ex: Any = None) -> Any:
        kv = self.__dict__.setdefault("kv", {})
        if nx and key in kv:
            return None
        kv[key] = value
        return True

    def publish(self, channel: str, message: str) -> int:
        self.__dict__.setdefault("published", []).append((channel, message))
        return 0

    def hset(self, key: str, field: str, value: str) -> int:
        self.__dict__.setdefault("hashes", {}).setdefault(key, {})[field] = value
        return 1

    def hgetall(self, key: str) -> Dict[str, str]:
        return dict(self.__dict__.get("hashes", {}).get(key, {}))

    def pipeline(self, transaction: bool = True) -> "_Pipeline":
        self.__dict__["round_trips"] = self.__dict__.get("round_trips", 0)
        return _Pipeline(self)


class _Pipeline:
    def __init__(self, target: "_Streams") -> None:
        self.target, self.calls = target, []

    def __getattr__(self, name: str) -> Any:
        return lambda *a, **k: self.calls.append((name, a, k))

    def execute(self, raise_on_error: bool = True) -> List[Any]:
        self.target.round_trips += 1
        replies: List[Any] = []
        for name, a, k in self.calls:
            try:
                replies.append(getattr(self.target, name)(*a, **k))
            except Exception as exc:
                if raise_on_error:
                    raise
                replies.append(exc)
        return replies


class _Conn:
    def __init__(self, fail: bool = False, fail_tenant: str = "", fail_sql: str = "") -> None:
        self.fail = fail
        self.fail_tenant, self.fail_sql = fail_tenant, fail_sql  # refuse one tenant's rows, or one table's
        self.upserts: List[Dict[str, Any]] = []
        self.statements: List[str] = []

    @contextmanager
    def transaction(self):
        yield

    @contextmanager
    def cursor(self):
        conn = self

        class _Cur:
            def execute(self, sql: str, params: Any = None) -> None:
                conn.statements.append(str(sql))
                if "ensure_month_partition" in str(sql):
                    self._one = ("command_events_y2026m09",)

            def fetchone(self) -> Any:
                return getattr(self, "_one", (None,))

            def executemany(self, sql: str, rows: List[Dict[str, Any]]) -> None:
                refused = conn.fail or (conn.fail_sql and conn.fail_sql in str(sql)) or (
                    conn.fail_tenant and any(r.get("tenant_id") == conn.fail_tenant for r in rows))
                if refused:
                    raise RuntimeError("database unavailable")
                conn.upserts.extend(rows)

        yield _Cur()

    def __enter__(self) -> "_Conn":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


def _event(**overrides: Any) -> Dict[str, str]:
    return dispatched_event({**ENVELOPE, **overrides}, queue_name="worker.w1")


def test_a_batch_is_written_then_acknowledged_and_deleted() -> None:
    streams, conn = _Streams(), _Conn()
    streams.add("acme:audit:events", _event())
    streams.add("acme:audit:events", _event(command_id="cmd-2"))
    counts = ingest.drain_tenant(streams, conn, "acme", consumer="platform")
    assert (counts["written"], counts["dropped"]) == (2, 0)
    assert [r["command_id"] for r in conn.upserts] == ["cmd-1", "cmd-2"]
    assert streams.entries["acme:audit:events"] == [] and streams.pending["acme:audit:events"] == []


def test_an_event_for_another_tenant_is_dropped_not_written() -> None:
    streams, conn = _Streams(), _Conn()
    streams.add("acme:audit:events", _event(tenant_id="globex"))
    counts = ingest.drain_tenant(streams, conn, "acme", consumer="platform")
    assert (counts["written"], counts["dropped"]) == (0, 1) and conn.upserts == []
    assert streams.entries["acme:audit:events"] == []  # acknowledged: it can never be written


def test_the_platforms_seat_usage_stream_meters_each_row_to_its_tenant() -> None:
    """One stream for every tenant's seat runs, read for the platform alone; each named tenant's pages refresh."""
    streams, conn = _Streams(), _Conn()
    key = ingest.SEAT_USAGE.key("platform")
    assert key == "platform:seats:usage:platform"
    streams.add(key, {"seat_id": "valkey_ab12", "tenant_id": "acme", "role": "valkey", "host_id": "fc-host-1",
                      "size_class": "small", "mem_mib": "512", "started_at": "1793000000.0"})
    counts = ingest.drain_tenant(streams, conn, "platform", consumer="platform", spec=ingest.SEAT_USAGE)
    assert (counts["written"], counts["dropped"], counts["for_tenants"]) == (1, 0, ["acme"])
    # Only the platform's pass reads it: no tenant has a seat usage stream of its own.
    pairs = [(tid, spec.label) for tid, spec in
             [(t, s) for t in ("platform", "acme") for s in ingest.STREAMS if not s.platform_only or t == "platform"]]
    assert ("acme", "seat_usage") not in pairs and ("platform", "seat_usage") in pairs


def test_the_platforms_stream_for_sleeping_tenants_writes_each_row_to_its_tenant() -> None:
    """Rows a platform pass wrote while a tenant slept: read for the platform alone, each written as its tenant's."""
    streams, conn = _Streams(), _Conn()
    key = ingest.TENANT_ACTIONS.key("platform")
    assert key == "platform:audit:events:tenants"
    streams.add(key, _event(command_id="act-1", tenant_id="acme"))
    streams.add(key, _event(command_id="act-2", tenant_id="globex"))
    counts = ingest.drain_tenant(streams, conn, "platform", consumer="platform", spec=ingest.TENANT_ACTIONS)
    assert (counts["written"], counts["dropped"], counts["for_tenants"]) == (2, 0, ["acme", "globex"])
    assert [(r["command_id"], r["tenant_id"]) for r in conn.upserts] == [("act-1", "acme"), ("act-2", "globex")]
    assert streams.entries[key] == []
    assert ingest.TENANT_ACTIONS in ingest.STREAMS and ingest.RECORD_NAMES["tenant_actions"] == "runs"
    pairs = [(t, s.label) for t in ("platform", "acme") for s in ingest.STREAMS if not s.platform_only or t == "platform"]
    assert ("acme", "tenant_actions") not in pairs and ("platform", "tenant_actions") in pairs


def test_a_refused_batch_stays_pending_and_is_read_first_next_time() -> None:
    streams = _Streams()
    streams.add("acme:audit:events", _event())
    with pytest.raises(RuntimeError):
        ingest.drain_tenant(streams, _Conn(fail=True), "acme", consumer="platform")
    assert streams.pending["acme:audit:events"] == ["1-0"] and streams.deleted == []
    streams.add("acme:audit:events", _event(command_id="cmd-2"))
    conn = _Conn()
    assert ingest.drain_tenant(streams, conn, "acme", consumer="platform")["written"] == 2
    assert [r["command_id"] for r in conn.upserts] == ["cmd-1", "cmd-2"]  # the pending one first


def test_a_run_without_an_audit_database_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_AUDIT_DATABASE_URL", raising=False)
    monkeypatch.setattr(ingest, "audit_database_url", lambda: "")
    assert ingest.ingest_once(redis=_Streams(), connect=lambda *a, **k: _Conn(), tenants=["acme"])["status"] == "skipped"


def test_one_failing_tenant_does_not_stop_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two tenants drained side by side, the database refusing one's rows: the other's are written and acknowledged."""
    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")
    streams = _Streams()
    for tid in ("acme", "globex"):
        streams.add(ingest.audit_stream_key(tid), _event(tenant_id=tid))
        streams.add(ingest.COST.key(tid), _cost_event(tenant_id=tid))
    conns: List[_Conn] = []

    def _connect(*a: Any, **k: Any) -> _Conn:
        conns.append(_Conn(fail_tenant="acme"))
        return conns[-1]

    report = ingest.ingest_once(redis=streams, connect=_connect, tenants=["acme", "globex"], consumer="p")
    assert len(conns) == 2  # a connection for each worker
    assert report["written"] == {"audit": 1, "cost": 1}
    assert set(report["failed"]) == {"audit:acme", "cost:acme"}
    assert sorted(r["tenant_id"] for c in conns for r in c.upserts) == ["globex", "globex"]
    # acme's entries are neither acknowledged nor deleted; globex's are gone.
    for spec in (ingest.AUDIT, ingest.COST):
        assert len(streams.entries[spec.key("acme")]) == 1 and len(streams.pending[spec.key("acme")]) == 1
        assert streams.entries[spec.key("globex")] == [] and streams.pending[spec.key("globex")] == []
    assert [channel for channel, _ in streams.published] == ["globex:records:changed"]


class _IndexedStreams(_Streams):
    """Streams plus the tenant index (``motet:tenant:index``) the tenant pass reads."""

    def __init__(self, *index: str) -> None:
        super().__init__()
        self.index = set(index)

    def smembers(self, key: str) -> set:
        return set(self.index) if key == "motet:tenant:index" else set()


def test_every_tenant_the_catalog_or_the_index_knows_is_drained(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tenant with no catalog row but a compute domain (in the index) still writes audit, cost and changes."""
    from types import SimpleNamespace

    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")
    monkeypatch.setattr(
        "motet.core.tenancy.tenant_domains.TenantDomainRegistry",
        lambda *a, **k: SimpleNamespace(list_domains=lambda: [SimpleNamespace(tenant_id="acme")]),
    )
    # The catalog knows acme and bare; indexed is only in the tenant index; stray is in neither.
    monkeypatch.setattr(
        "motet.core.tenancy.tenant_catalog_record.get_tenant_catalog_record",
        lambda: SimpleNamespace(indexed_ids=lambda: ["acme", "bare"]),
    )
    streams = _IndexedStreams("acme", "indexed")
    streams.add("acme:audit:events", _event())
    streams.add("bare:audit:events", _event(tenant_id="bare", command_id="cmd-bare"))
    streams.add("indexed:audit:events", _event(tenant_id="indexed", command_id="cmd-indexed"))
    streams.add("stray:audit:events", _event(tenant_id="stray", command_id="cmd-stray"))
    conn = _Conn()
    report = ingest.ingest_once(redis=streams, connect=lambda *a, **k: conn, consumer="p")
    # A tenant no one knows has no keys of its own to drain: no scan over every tenant's keys finds it.
    assert sorted(r["command_id"] for r in conn.upserts) == ["cmd-1", "cmd-bare", "cmd-indexed"]
    assert report["written"] == {"audit": 3}


def test_a_catalog_outage_falls_to_the_tenant_index(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    def _broken() -> Any:
        raise RuntimeError("catalog down")

    monkeypatch.setattr(
        "motet.core.tenancy.tenant_catalog_record.get_tenant_catalog_record",
        lambda: SimpleNamespace(indexed_ids=_broken),
    )
    assert ingest._tenants(_IndexedStreams("acme", "globex")) == ["acme", "globex", "platform"]


def test_a_tenants_audit_retention_is_its_own_or_the_default_within_the_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from motet.core.tenancy.tenant_domains import effective_audit_retention_days

    monkeypatch.delenv("MOTET_AUDIT_RETENTION_DAYS", raising=False)
    monkeypatch.delenv("MOTET_AUDIT_RETENTION_MAX_DAYS", raising=False)
    assert effective_audit_retention_days(None) == 365
    assert effective_audit_retention_days(SimpleNamespace(audit_retention_days=90)) == 90
    assert effective_audit_retention_days(SimpleNamespace(audit_retention_days=7)) == 30  # the floor
    assert effective_audit_retention_days(SimpleNamespace(audit_retention_days=5000)) == 730  # the operator maximum
    monkeypatch.setenv("MOTET_AUDIT_RETENTION_MAX_DAYS", "2555")
    assert effective_audit_retention_days(SimpleNamespace(audit_retention_days=5000)) == 2555


def _cost_event(**overrides: Any) -> Dict[str, str]:
    fields = {"tenant_id": "acme", "conversation_id": "c1", "root_conversation_id": "c1", "provider": "openai",
              "model": "gpt-4o-mini", "prompt_tokens": "10", "output_tokens": "5", "total_tokens": "15",
              "cost_usd": "0.25", "full_cost_usd": "0.3", "cache_savings_usd": "0.05", "tools_enabled": "True",
              "timestamp": "2026-10-03T12:00:00+00:00"}
    return {**fields, **overrides}


def test_the_cost_stream_drains_into_priced_call_rows() -> None:
    streams, conn = _Streams(), _Conn()
    streams.add("acme:cost:model_usage:acme", _cost_event())
    streams.add("acme:cost:model_usage:acme", _cost_event(tenant_id="globex"))
    counts = ingest.drain_tenant(streams, conn, "acme", consumer="platform", spec=ingest.COST)
    assert (counts["written"], counts["dropped"]) == (1, 1)
    (row,) = conn.upserts
    assert row["event_id"] == "1-0" and str(row["cost_usd"]) == "0.25" and row["tools_enabled"] is True
    assert any("audit.model_usage" in sql or "ensure_month_partition_of" in sql for sql in conn.statements)
    assert streams.entries["acme:cost:model_usage:acme"] == []


def test_the_seat_usage_stream_drains_into_run_rows() -> None:
    """A run's start and stop entries become rows for one (seat, start), metered to the tenant each names."""
    streams, conn = _Streams(), _Conn()
    key = "platform:seats:usage:platform"
    run = {"seat_id": "core_w1", "tenant_id": "acme", "role": "worker", "host_id": "fc-host-1",
           "size_class": "large", "mem_mib": "2048", "started_at": "1791400000.25"}
    streams.add(key, {**run, "wake": "warm", "wake_seconds": "1.64"})
    streams.add(key, {**run, "stopped_at": "1791403600.25", "stop": "hibernated"})
    streams.add(key, {**run, "tenant_id": "globex"})
    counts = ingest.drain_tenant(streams, conn, "platform", consumer="platform", spec=ingest.SEAT_USAGE)
    assert (counts["written"], counts["dropped"], counts["for_tenants"]) == (3, 0, ["acme", "globex"])
    start, stop, _globex = conn.upserts
    assert start["started_at"] == stop["started_at"] and start["stopped_at"] is None
    assert (start["wake"], start["wake_seconds"], start["mem_mib"]) == ("warm", 1.64, 2048)
    assert (stop["stop"], (stop["stopped_at"] - stop["started_at"]).total_seconds()) == ("hibernated", 3600.0)
    assert streams.entries[key] == []


def test_the_after_drain_step_waits_for_both_streams(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")
    after: List[str] = []
    streams = _Streams()
    streams.add(ingest.audit_stream_key("acme"), _event())
    streams.add(ingest.COST.key("acme"), _cost_event())
    report = ingest.ingest_once(redis=streams, connect=lambda *a, **k: _Conn(fail_sql="audit.model_usage"),
                                tenants=["acme", "globex"], consumer="p",
                                after_tenant=lambda redis, conn, tid: after.append(tid))
    # acme's audit rows were written, its cost rows refused: its rebuilds wait for a pass that drains both.
    assert after == ["globex"] and set(report["failed"]) == {"cost:acme"} and report["written"] == {"audit": 1}


def test_a_batch_a_dead_run_left_pending_is_taken_over_by_the_next_run() -> None:
    """A platform member that died mid-batch leaves its entries pending under its own consumer name."""
    redis, conn = _Streams(), _Conn(fail=True)
    key = ingest.audit_stream_key("acme")
    redis.add(key, _event())
    with pytest.raises(RuntimeError):
        ingest.drain_tenant(redis, conn, "acme", consumer="platform_a")  # read, never acknowledged
    conn.fail = False
    assert ingest.drain_tenant(redis, conn, "acme", consumer="platform_b")["written"] == 0  # not yet idle long enough
    redis.stale.update(redis.pending[key])  # two minutes on: platform_a is gone
    assert ingest.drain_tenant(redis, conn, "acme", consumer="platform_b")["written"] == 1
    assert redis.pending[key] == [] and len(conn.upserts) == 1


def test_a_tenant_with_no_valkey_of_its_own_is_left_off_the_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deleted, or not provisioned yet: it has no streams, and reaching for them would fail every tenant's pass."""
    from types import SimpleNamespace

    monkeypatch.setattr(
        "motet.core.tenancy.tenant_catalog_record.get_tenant_catalog_record",
        lambda: SimpleNamespace(indexed_ids=lambda: ["acme", "gone"]),
    )
    monkeypatch.setattr("motet.core.distributed.plane_router.tenants_with_valkeys", lambda: {"acme", "globex"})
    assert ingest._tenants(_IndexedStreams("acme", "globex")) == ["acme", "globex", "platform"]


def test_a_tenant_deleted_since_the_list_was_cached_makes_the_pass_read_it_again(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed.plane_router import TenantValkeyUnmapped

    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")
    monkeypatch.setattr(ingest, "_tenant_cache", (1e12, ["acme", "gone"]))  # cached before gone was deleted
    monkeypatch.setattr(ingest, "_tenants", lambda redis: ["acme"])
    real = ingest._streams_with_entries

    failures = [TenantValkeyUnmapped("tenant 'gone' has no Valkey of its own"),
                Exception("invalid username-password pair or user is disabled.")]  # its password went too

    def _streams(redis: Any, tenants: Any, streams: Any, unreadable: Any = None) -> Any:
        if "gone" in list(tenants):
            raise failures[0]
        return real(redis, tenants, streams, unreadable)

    monkeypatch.setattr(ingest, "_streams_with_entries", _streams)
    for failure in list(failures):
        failures[0] = failure
        monkeypatch.setattr(ingest, "_tenant_cache", (1e12, ["acme", "gone"]))
        report = _pass(_Streams())
        assert report["status"] == "success" and ingest._tenant_cache[1] == ["acme"]


def test_a_valkey_that_does_not_answer_fails_its_own_tenant_and_the_others_are_drained(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")
    monkeypatch.setattr(ingest, "_tenant_cache", (1e12, ["acme", "dead"]))
    monkeypatch.setattr(ingest, "_tenants", lambda redis: ["acme", "dead"])
    monkeypatch.setattr("motet.core.distributed.plane_router.plane_url", lambda plane: plane.tenant_id or "platform")

    def _by_valkey(client: Any, keys: Any, call: Any) -> Any:
        if any(key.startswith("dead:") for key in keys):
            raise ConnectionError("gateway cannot reach the datastore")
        return [1 if key.startswith("acme:") else 0 for key in keys]

    monkeypatch.setattr("motet.core.distributed.plane_router.pipelined_by_valkey", _by_valkey)
    unreadable: Dict[str, str] = {}
    busy = ingest._streams_with_entries(object(), ["acme", "dead"], ingest.STREAMS, unreadable)
    assert {tid for tid, _spec in busy} == {"acme"}
    assert list(unreadable) == ["dead"] and "cannot reach" in unreadable["dead"]
    with pytest.raises(ConnectionError):
        ingest._streams_with_entries(object(), ["acme", "dead"], ingest.STREAMS)


def _pass(streams: Any, conn: Any = None, **kw: Any) -> Dict[str, Any]:
    connects: List[int] = []

    def _connect(*a: Any, **k: Any) -> Any:
        connects.append(1)
        return conn or _Conn()

    report = ingest.ingest_once(redis=streams, connect=_connect, consumer="p", **kw)
    report["connects"] = len(connects)
    return report


def test_an_idle_pass_is_one_round_trip_per_valkey_with_no_connection_or_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")
    streams = _Streams()
    report = _pass(streams, tenants=["acme", "globex"])
    # Both tenants' streams are in one Valkey: one pipelined round trip.
    assert streams.round_trips == 1 and report["connects"] == 0 and report["streams"] == 0
    assert getattr(streams, "published", []) == []
    monkeypatch.setattr("motet.core.distributed.plane_router.tenant_valkey_url", lambda tid: f"redis://{tid}:6379/0")
    streams = _Streams()
    _pass(streams, tenants=["acme", "globex"])
    assert streams.round_trips == 2  # one per tenant Valkey


def test_many_valkeys_have_their_lengths_checked_side_by_side_one_round_trip_each(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers.concurrency_primitives import WorkerEvent, WorkerLock

    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")
    monkeypatch.setattr("motet.core.distributed.plane_router.tenant_valkey_url", lambda tid: f"redis://{tid}:6379/0")
    lock, together, state = WorkerLock(), WorkerEvent(), {"trips": 0, "at_once": 0, "most": 0}

    class _Slow(_Streams):
        def pipeline(self, transaction: bool = True) -> Any:
            pipe = super().pipeline(transaction)
            execute = pipe.execute

            def _execute(raise_on_error: bool = True) -> List[Any]:
                with lock:
                    state["trips"] += 1
                    state["at_once"] += 1
                    state["most"] = max(state["most"], state["at_once"])
                    if state["at_once"] >= 2:
                        together.set()
                assert together.wait(5)  # no round trip returns until two are out at once
                try:
                    return execute(raise_on_error=raise_on_error)
                finally:
                    with lock:
                        state["at_once"] -= 1

            pipe.execute = _execute
            return pipe

    tenants = [f"org{n:02d}" for n in range(20)]
    report = _pass(_Slow(), tenants=tenants)
    # One round trip for each tenant's Valkey, as when they are asked in turn; no connection for an idle pass.
    assert state["trips"] == 20 and 2 <= state["most"] <= ingest.DRAIN_WORKERS
    assert report["streams"] == 0 and report["connects"] == 0


def test_a_length_check_that_fails_on_one_valkey_fails_the_pass_as_in_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")

    def _url(tid: str) -> str:
        if tid == "org07":
            raise ConnectionError("no Valkey mapped for org07")
        return f"redis://{tid}:6379/0"

    monkeypatch.setattr("motet.core.distributed.plane_router.tenant_valkey_url", _url)
    with pytest.raises(ConnectionError):
        _pass(_Streams(), tenants=[f"org{n:02d}" for n in range(20)])


def test_a_pass_drains_only_busy_streams_and_tells_their_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")
    streams, conn = _Streams(), _Conn()
    streams.add(ingest.audit_stream_key("acme"), _event(task_id="task-1"))
    report = _pass(streams, conn, tenants=["acme", "globex"])
    assert report["written"] == {"audit": 1} and report["connects"] == 1 and report["streams"] == 1
    ((channel, message),) = streams.published
    assert channel == "acme:records:changed"
    body = json.loads(message)
    assert body["records"] == ["runs"] and body["task_ids"] == ["task-1"]


def test_a_sleeping_tenants_row_from_the_platform_stream_tells_only_that_tenants_pages(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """acme's row (and its task id) refreshes acme's pages; the platform's channel never carries acme's task ids."""
    import json

    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")
    streams, conn = _Streams(), _Conn()
    streams.add(ingest.TENANT_ACTIONS.key("platform"), _event(tenant_id="acme", task_id="task-acme"))
    report = _pass(streams, conn, tenants=["platform"])
    assert report["written"] == {"tenant_actions": 1}
    told = {channel: json.loads(message) for channel, message in streams.published}
    assert set(told) == {"acme:records:changed"} and told["acme:records:changed"]["records"] == ["runs"]
    assert "task-acme" not in json.dumps(told.get("platform:records:changed", {}))


def test_the_rebuilds_run_on_a_housekeeping_pass_at_most_once_per_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")
    streams, after = _Streams(), []
    hook = lambda redis, conn, tid: after.append(tid)  # noqa: E731
    _pass(streams, tenants=["acme", "globex"], after_tenant=hook)
    assert after == ["acme", "globex"]  # a housekeeping pass rebuilds every tenant, busy or not
    _pass(streams, tenants=["acme", "globex"], after_tenant=hook)
    assert after == ["acme", "globex"]  # the gate is held: no rebuilds, and no connection for an idle pass
    streams.kv.clear()
    _pass(streams, tenants=["acme"], after_tenant=hook)
    assert after == ["acme", "globex", "acme"]


def test_a_stream_still_holding_an_old_entry_raises_ingest_lagging(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")
    raised: List[Tuple[str, str]] = []
    monkeypatch.setattr("motet.core.distributed.alarms.raise_alarm",
                        lambda name, label="", **facts: raised.append((name, label)))
    streams = _Streams()
    streams.add(ingest.audit_stream_key("acme"), _event())  # its id is from 1970: older than the limit
    report = _pass(streams, _Conn(fail=True), tenants=["acme"])
    assert "audit:acme" in report["failed"] and raised == [("ingest_lagging", "audit")]
    _pass(streams, _Conn(fail=True), tenants=["acme"])
    assert len(raised) == 1  # repeated at most once a minute per stream


def test_the_lag_check_rides_the_visits_last_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each stream's oldest remaining entry is read with the acknowledge and delete: no round trip of its own."""
    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")
    raised: List[Tuple[str, str]] = []
    monkeypatch.setattr("motet.core.distributed.alarms.raise_alarm",
                        lambda name, label="", **facts: raised.append((facts["tenant_id"], label)))
    streams = _Streams()
    for tid in ("acme", "globex"):
        streams.xgroup_create(ingest.audit_stream_key(tid), ingest.GROUP)  # a stream the ingest has visited before
        streams.add(ingest.audit_stream_key(tid), _event(tenant_id=tid))  # ids from 1970: older than the limit
    report = ingest.ingest_once(redis=streams, connect=lambda *a, **k: _Conn(fail_tenant="acme"),
                                tenants=["acme", "globex"], consumer="p")
    assert report["written"] == {"audit": 1}
    # One length check for the pass, then a read and a finish for each tenant; only acme's stream still lags.
    assert streams.round_trips == 1 + 2 * 2 and raised == [("acme", "audit")]


def test_entries_acknowledged_but_not_deleted_are_trimmed() -> None:
    streams = _Streams()
    key = ingest.audit_stream_key("acme")
    streams.add(key, _event())
    streams.xgroup_create(key, ingest.GROUP)
    streams.delivered[key].add("1-0")  # read and acknowledged by an earlier run; its XDEL was lost
    counts = ingest.drain_tenant(streams, _Conn(), "acme", consumer="p")
    assert counts["written"] == 0 and streams.entries[key] == [] and streams.deleted == ["1-0"]


def test_a_scheduled_pass_is_skipped_while_the_previous_one_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest, "ingest_once", lambda **kw: {"status": "success"})
    assert ingest._pass_lock.acquire(blocking=False)
    try:
        assert ingest.scheduled_pass()["status"] == "skipped"
    finally:
        ingest._pass_lock.release()
    assert ingest.scheduled_pass()["status"] == "success"


def test_each_members_last_pass_is_exported(monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import time as _time

    streams = _Streams()
    streams.hset(ingest.PASSES_KEY, "platform_a", json.dumps({"ms": 3.5, "at": _time.time() - 1, "streams": 0}))
    streams.hset(ingest.PASSES_KEY, "gone", json.dumps({"ms": 9, "at": _time.time() - 3600, "streams": 0}))
    text = ingest.ingest_metrics_lines(streams)
    assert 'motet_audit_ingest_pass_ms{member="platform_a"} 3.5' in text
    assert "gone" not in text
    from prometheus_client.parser import text_string_to_metric_families

    # Each family's samples follow its own TYPE line, so the parser files them under it.
    assert {(f.name, f.type, len(f.samples)) for f in text_string_to_metric_families(text)} == {
        ("motet_audit_ingest_pass_ms", "gauge", 1), ("motet_audit_ingest_last_pass_age_seconds", "gauge", 1)}


# --- the visit: one tenant's busy streams in two round trips -----------------------------------------------


class _Counted:
    """Counts round trips to a ``_Streams``: a direct call is one, a pipeline's ``execute`` is one."""

    def __init__(self, target: _Streams) -> None:
        self.target, self.trips = target, []  # type: ignore[var-annotated]

    def pipeline(self, transaction: bool = True) -> Any:
        pipe = self.target.pipeline(transaction)
        execute = pipe.execute

        def _execute(raise_on_error: bool = True) -> List[Any]:
            self.trips.append("pipeline(" + "+".join(sorted({name for name, _a, _k in pipe.calls})) + ")")
            return execute(raise_on_error=raise_on_error)

        pipe.execute = _execute
        return pipe

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self.target, name)
        if not callable(attr):
            return attr

        def _call(*a: Any, **k: Any) -> Any:
            self.trips.append(name)
            return attr(*a, **k)

        return _call


def _change_event(**overrides: Any) -> Dict[str, str]:
    fields = {"tenant_id": "acme", "family": "conversation", "key": "conv:c1:m1", "member": "", "kind": "hash",
              "op": "put", "value": "{}", "b64": "", "indexes": "[]", "expires_at": "", "conversation_id": "c1",
              "sequence": "1"}
    return {**fields, **overrides}


def _three_busy_streams(streams: _Streams, tid: str = "acme") -> None:
    streams.add(ingest.audit_stream_key(tid), _event(tenant_id=tid, task_id=f"task-{tid}"))
    streams.add(ingest.COST.key(tid), _cost_event(tenant_id=tid))
    streams.add(ingest.CHANGES.key(tid), _change_event(tenant_id=tid))


def test_a_visit_is_two_round_trips_for_a_tenant_whatever_its_busy_streams(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read every busy stream in one round trip, acknowledge and delete in one more.

    Stream by stream the same visit took eight round trips for each stream (create the group, read its lag,
    claim, read pending, read new, acknowledge, delete, read again to find it empty): 24 here, and one more
    for the lag check after the pass.
    """
    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")
    streams, conn = _Streams(), _Conn()
    _three_busy_streams(streams)
    counted = _Counted(streams)
    report = ingest.ingest_once(redis=counted, connect=lambda *a, **k: conn, tenants=["acme"], consumer="p")
    assert report["written"] == {"audit": 1, "cost": 1, "changes": 1}
    # A stream's first visit ever is one round trip more: its group is made and it is read again.
    assert counted.trips == ["pipeline(xlen)", "pipeline(xautoclaim+xinfo_groups+xinfo_stream+xreadgroup)",
                             "pipeline(xgroup_create+xreadgroup)", "pipeline(xack+xdel+xrange)", "publish", "hset"]
    _three_busy_streams(streams)
    counted.trips.clear()
    report = ingest.ingest_once(redis=counted, connect=lambda *a, **k: conn, tenants=["acme"], consumer="p")
    assert report["written"] == {"audit": 1, "cost": 1, "changes": 1}
    assert counted.trips == ["pipeline(xlen)", "pipeline(xautoclaim+xinfo_groups+xinfo_stream+xreadgroup)",
                             "pipeline(xack+xdel+xrange)", "publish", "hset"]
    assert all(streams.entries[spec.key("acme")] == [] for spec in (ingest.AUDIT, ingest.COST, ingest.CHANGES))
    assert len(streams.published) == 2  # one message for the tenant each pass, naming every record written


def test_a_refused_stream_stays_pending_while_the_tenants_other_streams_are_acknowledged(
        monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")
    streams = _Streams()
    _three_busy_streams(streams)
    report = ingest.ingest_once(redis=streams, connect=lambda *a, **k: _Conn(fail_sql="audit.model_usage"),
                                tenants=["acme"], consumer="p")
    assert report["written"] == {"audit": 1, "changes": 1} and set(report["failed"]) == {"cost:acme"}
    cost = ingest.COST.key("acme")
    assert len(streams.entries[cost]) == 1 and len(streams.pending[cost]) == 1  # read, written nowhere, kept
    assert streams.entries[ingest.audit_stream_key("acme")] == [] and streams.entries[ingest.CHANGES.key("acme")] == []
    ((channel, message),) = streams.published
    assert channel == "acme:records:changed" and json.loads(message)["records"] == ["runs"]  # not "cost"
    # The next pass reads the refused batch first and writes it.
    conn = _Conn()
    report = ingest.ingest_once(redis=streams, connect=lambda *a, **k: conn, tenants=["acme"], consumer="p")
    assert report["written"] == {"cost": 1} and streams.entries[cost] == [] and streams.pending[cost] == []


def test_a_full_batch_is_read_again_until_the_stream_is_empty_or_the_visit_is_at_its_limit() -> None:
    streams, conn = _Streams(), _Conn()
    key = ingest.audit_stream_key("acme")
    for n in range(5):
        streams.add(key, _event(command_id=f"cmd-{n}"))
    (drain,) = ingest.drain_streams(streams, conn, "acme", [ingest.AUDIT], consumer="p", batch=2, max_entries=4)
    assert drain.counts["written"] == 4 and drain.error is None and len(streams.entries[key]) == 1  # the limit
    (drain,) = ingest.drain_streams(streams, conn, "acme", [ingest.AUDIT], consumer="p", batch=2, lag=True)
    assert drain.counts["written"] == 1 and streams.entries[key] == [] and drain.oldest_id == ""
    assert [r["command_id"] for r in conn.upserts] == [f"cmd-{n}" for n in range(5)]


# --- tenants side by side ----------------------------------------------------------------------------------


class _AwayFor(_Streams):
    """A ``_Streams`` whose reads of one tenant's streams do not answer (its Valkey is away)."""

    def __init__(self, tenant: str) -> None:
        super().__init__()
        self.away = f"{tenant}:"

    def pipeline(self, transaction: bool = True) -> Any:
        pipe = super().pipeline(transaction)
        execute, away = pipe.execute, self.away

        def _execute(raise_on_error: bool = True) -> List[Any]:
            if any(name == "xreadgroup" and next(iter(a[2])).startswith(away) for name, a, _k in pipe.calls):
                raise ConnectionError("valkey away")
            return execute(raise_on_error=raise_on_error)

        pipe.execute = _execute
        return pipe


def test_a_tenant_whose_valkey_does_not_answer_fails_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")
    streams = _AwayFor("acme")
    for tid in ("acme", "globex", "initech"):
        _three_busy_streams(streams, tid)
    after: List[str] = []
    report = ingest.ingest_once(redis=streams, connect=lambda *a, **k: _Conn(), tenants=["acme", "globex", "initech"],
                                consumer="p", housekeeping=True, after_tenant=lambda redis, conn, tid: after.append(tid))
    assert report["written"] == {"audit": 2, "cost": 2, "changes": 2}
    assert set(report["failed"]) == {"audit:acme", "cost:acme", "changes:acme"}
    assert all(len(streams.entries[spec.key("acme")]) == 1 for spec in (ingest.AUDIT, ingest.COST, ingest.CHANGES))
    assert sorted(channel for channel, _ in streams.published) == ["globex:records:changed", "initech:records:changed"]
    assert after == ["globex", "initech"]  # acme's rebuilds wait for a pass that drains it


def test_the_pass_drains_its_worker_count_at_once_each_on_a_connection_of_its_own(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers.concurrency_primitives import WorkerEvent, WorkerLock

    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")
    monkeypatch.setattr(ingest, "DRAIN_WORKERS", 3)
    streams = _Streams()
    tenants = [f"org{n}" for n in range(7)]
    for tid in tenants:
        streams.add(ingest.audit_stream_key(tid), _event(tenant_id=tid))
    lock, all_open, state = WorkerLock(), WorkerEvent(), {"open": 0, "most": 0, "connects": 0}

    class _Held(_Conn):
        def __enter__(self) -> "_Held":
            with lock:
                state["open"] += 1
                state["connects"] += 1
                state["most"] = max(state["most"], state["open"])
                if state["open"] == 3:
                    all_open.set()
            return self

        def __exit__(self, *exc: Any) -> None:
            with lock:
                state["open"] -= 1

    def _write(conn: Any, rows: List[Dict[str, Any]]) -> int:
        assert all_open.wait(5)  # no batch is written until three workers hold a connection: they run side by side
        return len(rows)

    spec = ingest.StreamSpec("audit", ingest.audit_stream_key, ingest._audit_row, _write)
    report = ingest.ingest_once(redis=streams, connect=lambda *a, **k: _Held(), tenants=tenants, consumer="p",
                                streams=(spec,))
    assert report["written"] == {"audit": 7} and report["failed"] == {}
    assert state == {"open": 0, "most": 3, "connects": 3}  # every connection closed with its worker
    assert sorted(channel for channel, _ in streams.published) == [f"{tid}:records:changed" for tid in tenants]


def test_a_worker_that_cannot_connect_leaves_the_tenants_to_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")
    streams = _Streams()
    for tid in ("acme", "globex"):
        streams.add(ingest.audit_stream_key(tid), _event(tenant_id=tid))
    attempts: List[int] = []

    def _connect(*a: Any, **k: Any) -> _Conn:
        attempts.append(1)
        if len(attempts) == 1:
            raise ConnectionError("too many connections")
        return _Conn()

    report = ingest.ingest_once(redis=streams, connect=_connect, tenants=["acme", "globex"], consumer="p")
    assert report["written"] == {"audit": 2} and report["failed"] == {}


def test_a_pass_whose_workers_cannot_connect_fails_and_leaves_every_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")
    streams = _Streams()
    for tid in ("acme", "globex"):
        streams.add(ingest.audit_stream_key(tid), _event(tenant_id=tid))

    def _connect(*a: Any, **k: Any) -> _Conn:
        raise ConnectionError("database away")

    with pytest.raises(ConnectionError):
        ingest.ingest_once(redis=streams, connect=_connect, tenants=["acme", "globex"], consumer="p")
    assert all(len(streams.entries[ingest.audit_stream_key(tid)]) == 1 for tid in ("acme", "globex"))
    assert getattr(streams, "published", []) == []


def test_each_worker_runs_in_the_passes_own_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """A worker is the same sweep as its pass (no tenant Valkey is woken) and sees what the pass's context holds."""
    import contextvars

    from motet.core.distributed.tenant_valkey_sleep import in_sweep, waking

    monkeypatch.setattr(ingest, "audit_database_url", lambda: "postgresql://x")
    marker: contextvars.ContextVar[str] = contextvars.ContextVar("ingest_test_marker", default="")
    seen: List[Tuple[bool, str]] = []

    def _write(conn: Any, rows: List[Dict[str, Any]]) -> int:
        seen.append((in_sweep(), marker.get()))
        return len(rows)

    spec = ingest.StreamSpec("audit", ingest.audit_stream_key, ingest._audit_row, _write)
    streams = _Streams()
    for tid in ("acme", "globex"):
        streams.add(ingest.audit_stream_key(tid), _event(tenant_id=tid))
    marker.set("the pass")
    with waking("acme"):  # even inside one tenant's work, the pass and its workers wake no one
        ingest.ingest_once(redis=streams, connect=lambda *a, **k: _Conn(), tenants=["acme", "globex"], consumer="p",
                           streams=(spec,))
    assert seen == [(True, "the pass"), (True, "the pass")]


def test_a_months_partition_is_asked_for_once_and_again_after_a_refused_write() -> None:
    streams, conn = _Streams(), _Conn()
    key = ingest.audit_stream_key("acme")

    def _checks() -> int:
        return sum("ensure_month_partition" in sql for sql in conn.statements)

    for n in range(2):
        streams.add(key, _event(command_id=f"cmd-{n}"))
        ingest.drain_tenant(streams, conn, "acme", consumer="p")
    assert _checks() == 1  # the second batch, in the same month, asked nothing
    conn.fail = True
    streams.add(key, _event(command_id="cmd-2"))
    with pytest.raises(RuntimeError):
        ingest.drain_tenant(streams, conn, "acme", consumer="p")
    conn.fail = False
    ingest.drain_tenant(streams, conn, "acme", consumer="p")
    assert _checks() == 2  # a refusal may be a partition that is gone: the next write asks again
